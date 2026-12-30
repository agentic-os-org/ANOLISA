//! Scope-owned process and cgroup discovery workers.

#[cfg(test)]
include!(concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../fixtures/policy.rs"
));

use std::collections::{BTreeMap, BTreeSet};
use std::ffi::OsString;
use std::fs;
use std::io::{self, Read};
use std::os::unix::ffi::OsStringExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use asc_daemon_core::scope_discovery::{
    ProcessFingerprint, ProcessObservation, ScopeDiscoveryState,
};
use asc_pap::{PapError, ScopeDiscoverySeed};
use asc_policy_types::identifiers::ResourceId;
use asc_policy_types::process_discovery::ProcessIdentity;
#[cfg(test)]
use asc_policy_types::scope::PreparedScope;

const SCAN_INTERVAL: Duration = Duration::from_secs(2);
const MAX_DISCOVERY_JOBS: usize = 32;

pub(super) fn resolve_cgroup(
    expected: &asc_policy_types::binding::CgroupIdentity,
) -> io::Result<Option<asc_agentsight_client::CgroupRegistration>> {
    use asc_policy_types::binding::CgroupAttributes;
    match &expected.attributes {
        CgroupAttributes::Host {} => crate::host_cgroup::resolve_current(expected),
        CgroupAttributes::Kubernetes { .. } => crate::kubernetes::resolve_current(expected),
    }
}

/// Bounded owner of discovery jobs created through Scope admission.
pub struct ScopeDiscoveryRegistry {
    // None closes admission before workers are taken out for joining.
    jobs: Mutex<Option<Vec<ScopeDiscoveryJob>>>,
    sink: Arc<dyn asc_pap::ScopeBindingSink>,
}

impl ScopeDiscoveryRegistry {
    /// Creates an empty registry; Scope creation is the only job admission path.
    pub fn new(sink: Arc<dyn asc_pap::ScopeBindingSink>) -> Self {
        Self {
            jobs: Mutex::new(Some(Vec::new())),
            sink,
        }
    }

    /// Closes creation before cancelling and joining all owned workers.
    ///
    /// # Errors
    /// Reports a poisoned registry or worker panic, after attempting every join.
    pub fn shutdown(&self) -> io::Result<()> {
        let jobs = self
            .jobs
            .lock()
            .map_err(|_| io::Error::other("scope discovery registry poisoned"))?
            .take();
        let mut failure = None;
        for mut job in jobs.into_iter().flatten() {
            if let Err(error) = job.shutdown() {
                failure = Some(error);
            }
        }
        failure.map_or(Ok(()), Err)
    }
}

impl asc_pap::ScopeDiscovery for ScopeDiscoveryRegistry {
    fn configured_container(&self) -> Result<asc_policy_types::scope::ScopeSelector, PapError> {
        crate::kubernetes::configured_container().map_err(|_| PapError::Unavailable)
    }
    fn start(&self, scope: &asc_pap::ScopeDiscoverySeed) -> Result<(), PapError> {
        let mut guard = self.jobs.lock().map_err(|_| PapError::Unavailable)?;
        let jobs = guard.as_mut().ok_or(PapError::Unavailable)?;
        // Scope IDs are immutable; restart/recovery replay must not delete an
        // assignment merely because its owned worker is already running.
        if jobs.iter().any(|job| job.scope_id == scope.scope_id) {
            return Ok(());
        }
        if jobs.len() >= MAX_DISCOVERY_JOBS {
            return Err(PapError::Unavailable);
        }
        // Each scope currently owns a worker that scans /proc. A future implementation
        // could share one scan across scopes while keeping process matching, generation
        // checks and cancellation independent for each scope.
        let job = ScopeDiscoveryJob::spawn(
            scope.clone(),
            PathBuf::from("/proc"),
            SCAN_INTERVAL,
            self.sink.clone(),
        )?;
        jobs.push(job);
        Ok(())
    }

    fn stop(&self, id: &ResourceId) -> Result<(), PapError> {
        let mut guard = self.jobs.lock().map_err(|_| PapError::Unavailable)?;
        let jobs = guard.as_mut().ok_or(PapError::Unavailable)?;
        if let Some(index) = jobs.iter().position(|job| &job.scope_id == id) {
            jobs.remove(index)
                .shutdown()
                .map_err(|_| PapError::Persistence)?;
        }
        Ok(())
    }
}

/// An owned discovery job. Dropping it cancels and joins its worker.
pub struct ScopeDiscoveryJob {
    scope_id: ResourceId,
    stop: Arc<AtomicBool>,
    state: Option<Arc<Mutex<ScopeDiscoveryState>>>,
    worker: Option<JoinHandle<()>>,
}

impl ScopeDiscoveryJob {
    fn spawn(
        seed: ScopeDiscoverySeed,
        root: PathBuf,
        interval: Duration,
        sink: Arc<dyn asc_pap::ScopeBindingSink>,
    ) -> Result<Self, PapError> {
        use asc_policy_types::scope::ScopeSelector;
        let invalid_selector = |error: io::Error| {
            PapError::InvalidScope(asc_policy_types::ValidationError::new(
                "selector",
                error.to_string(),
            ))
        };
        match seed.selector {
            ScopeSelector::Pid { .. } | ScopeSelector::Process { .. } => {
                Self::spawn_process(seed, root, interval, sink)
            }
            ScopeSelector::CgroupId { cgroup_id } => {
                crate::host_cgroup::check_environment().map_err(invalid_selector)?;
                Self::spawn_cgroup(seed.scope.scope_id, move |scope, stop| {
                    crate::host_cgroup::run(cgroup_id, scope, sink.as_ref(), stop, interval);
                })
            }
            ScopeSelector::KubernetesContainerCgroup { .. } => {
                let source = crate::kubernetes::source(&seed.selector).map_err(invalid_selector)?;
                let recheck = seed.cgroup.is_some();
                Self::spawn_cgroup(seed.scope.scope_id, move |scope, stop| {
                    source.run(scope, sink.as_ref(), stop, interval, recheck);
                })
            }
        }
    }

    fn spawn_process(
        mut seed: ScopeDiscoverySeed,
        root: PathBuf,
        interval: Duration,
        sink: Arc<dyn asc_pap::ScopeBindingSink>,
    ) -> Result<Self, PapError> {
        let boot_id = fs::read_to_string(root.join("sys/kernel/random/boot_id"))
            .map_err(|_| PapError::Unavailable)?;
        if boot_id.trim().is_empty() {
            return Err(PapError::Unavailable);
        }
        let scope_id = seed.scope_id.clone();
        let automatic = seed.automatic_backend().is_some();
        let previous_count = seed.instances.len();
        // A reboot proves these instances exited even if their PIDs are now unreadable.
        // Retain the PID pin so a PID Scope never follows a replacement instance.
        seed.instances
            .retain(|instance| instance.boot_id == boot_id.trim());
        let retired = seed.instances.len() != previous_count;
        let state = ScopeDiscoveryState::from_seed(seed).map_err(|_| PapError::Conflict)?;
        if retired {
            let generation = if automatic {
                sink.automatic_scope_generation(&scope_id)?
            } else {
                None
            };
            sink.sync_observed_instances(
                &scope_id,
                &state.instances().cloned().collect::<Vec<_>>(),
                &BTreeMap::new(),
                generation,
            )?;
        }
        let facts = ProcessFacts {
            uid: state.requires_owner_uid(),
            arguments: state.requires_arguments(),
        };
        let state = Arc::new(Mutex::new(state));
        let stop = Arc::new(AtomicBool::new(false));
        let worker_stop = stop.clone();
        let worker_state = state.clone();
        let worker_scope_id = scope_id.clone();
        let worker = thread::Builder::new().name("scope-discovery".to_owned()).spawn(move || {
            let mut degraded = false;
            while !worker_stop.load(Ordering::Acquire) {
                let run_span = tracing::info_span!("scope_discovery.scan", scope_id = %worker_scope_id);
                let entered = run_span.enter();
                let generation=if automatic {match sink.automatic_scope_generation(&worker_scope_id) {
                    Ok(generation)=>generation,
                    Err(PapError::OperationInProgress|PapError::NotFound)=>break,
                    Err(error)=>{tracing::warn!(target:"asc_process_diagnostic",%error,"cannot read Scope before process scan");thread::park_timeout(interval);continue;}
                }} else {None};
                let scan = scan_proc(&root, boot_id.trim(), &worker_stop, facts);
                if worker_stop.load(Ordering::Acquire) { break; }
                match scan {
                    Ok(scan) => {
                        let Ok(mut state) = worker_state.lock() else {
                            tracing::error!(target: "asc_process_diagnostic", scope_id = %worker_scope_id, "scope discovery state poisoned; worker stopped");
                            break;
                        };
                        let uids = scan.observations.iter().filter_map(|observation|
                            observation.fingerprint.uid.map(|uid| (observation.identity.clone(), uid))
                        ).collect();
                        let result = state.reconcile(scan.observations, &scan.present, scan.complete);
                        if result.instances_selected > 0 {
                            tracing::info!(target: "asc_process_diagnostic", scope_id = %worker_scope_id,
                                instances_selected = result.instances_selected,
                                "process discovery selected new instances");
                        }
                        let instances: Vec<_> = state.instances().cloned().collect();
                        let submission_failed = match sink.sync_observed_instances(&worker_scope_id, &instances, &uids, generation) {
                            Ok(()) => false,
                            Err(PapError::OperationInProgress | PapError::NotFound) => break,
                            Err(error) => {
                                tracing::warn!(target: "asc_process_diagnostic", scope_id = %worker_scope_id, %error,
                                    "scope instance admission failed; retrying on next scan");
                                true
                            }
                        };
                        let current = !scan.complete || scan.unreadable > 0 || submission_failed;
                        if current != degraded {
                            tracing::warn!(target: "asc_process_diagnostic", scope_id = %worker_scope_id,
                                degraded = current, unreadable = scan.unreadable,
                                "scope discovery health changed");
                        }
                        degraded = current;
                    }
                    Err(error) => {
                        if !degraded {
                            tracing::warn!(target: "asc_process_diagnostic", scope_id = %worker_scope_id, %error,
                                "scope discovery scan failed; preserving cached processes and retrying");
                        }
                        degraded = true;
                    }
                }
                drop(entered);
                drop(run_span);
                thread::park_timeout(interval);
            }
        }).map_err(|_| PapError::Unavailable)?;
        Ok(Self {
            scope_id,
            stop,
            state: Some(state),
            worker: Some(worker),
        })
    }

    fn spawn_cgroup(
        scope_id: ResourceId,
        run: impl FnOnce(&ResourceId, &AtomicBool) + Send + 'static,
    ) -> Result<Self, PapError> {
        let key = scope_id.clone();
        let stop = Arc::new(AtomicBool::new(false));
        let cancel = stop.clone();
        let worker = thread::Builder::new()
            .name("cgroup-discovery".into())
            .spawn(move || run(&key, &cancel))
            .map_err(|_| PapError::Unavailable)?;
        Ok(Self {
            scope_id,
            stop,
            state: None,
            worker: Some(worker),
        })
    }

    /// Copies cached selections; query PAP for admitted Bindings and their status.
    ///
    /// # Errors
    /// Returns an error if a worker panicked while holding its state lock.
    pub fn instances(&self) -> io::Result<Vec<ProcessIdentity>> {
        let Some(state) = &self.state else {
            return Ok(Vec::new());
        };
        let state = state
            .lock()
            .map_err(|_| io::Error::other("scope discovery state poisoned"))?;
        Ok(state.instances().cloned().collect())
    }

    /// Cancels and joins the worker, reporting any worker panic.
    ///
    /// # Errors
    /// Returns an error if the worker panicked.
    pub fn shutdown(&mut self) -> io::Result<()> {
        self.stop.store(true, Ordering::Release);
        if let Some(worker) = self.worker.take() {
            worker.thread().unpark();
            worker
                .join()
                .map_err(|_| io::Error::other("scope discovery worker panicked"))?;
        }
        Ok(())
    }
}

impl Drop for ScopeDiscoveryJob {
    fn drop(&mut self) {
        if let Err(error) = self.shutdown() {
            tracing::error!(target: "asc_process_diagnostic", %error, "scope discovery shutdown failed");
        }
    }
}

/// Optional per-process facts; only read when the Scope selector depends on them.
#[derive(Clone, Copy)]
struct ProcessFacts {
    uid: bool,
    arguments: bool,
}

/// Bounds the per-process cmdline read repeated on every scan.
const MAX_CMDLINE_BYTES: usize = 64 * 1024;

struct ProcScan {
    observations: Vec<ProcessObservation>,
    present: BTreeSet<u32>,
    complete: bool,
    unreadable: usize,
}

fn scan_proc(
    root: &Path,
    boot_id: &str,
    stop: &AtomicBool,
    facts: ProcessFacts,
) -> io::Result<ProcScan> {
    let mut scan = ProcScan {
        observations: Vec::new(),
        present: BTreeSet::new(),
        complete: true,
        unreadable: 0,
    };
    for entry in fs::read_dir(root)? {
        if stop.load(Ordering::Acquire) {
            scan.complete = false;
            break;
        }
        let Ok(entry) = entry else {
            scan.complete = false;
            continue;
        };
        let Some(pid) = entry
            .file_name()
            .to_str()
            .and_then(|name| name.parse::<u32>().ok())
            .filter(|pid| *pid > 0)
        else {
            continue;
        };
        scan.present.insert(pid);
        match observe(root, boot_id, pid, facts) {
            Ok(observation) => scan.observations.push(observation),
            // Zombies, kernel threads and processes exiting during enumeration
            // legitimately have no exe link. Keep their last state until absent.
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(_) => scan.unreadable += 1,
        }
    }
    Ok(scan)
}

fn observe(
    root: &Path,
    boot_id: &str,
    pid: u32,
    facts: ProcessFacts,
) -> io::Result<ProcessObservation> {
    let process = root.join(pid.to_string());
    let identity = read_identity(&process, boot_id, pid)?;
    let fingerprint = read_fingerprint(&process, facts)?;
    if identity != read_identity(&process, boot_id, pid)?
        || fingerprint != read_fingerprint(&process, facts)?
    {
        return Err(io::Error::other(
            "process changed during observation; retry next scan",
        ));
    }
    Ok(ProcessObservation {
        identity,
        fingerprint,
    })
}

fn read_identity(process: &Path, boot_id: &str, pid: u32) -> io::Result<ProcessIdentity> {
    let stat = fs::read_to_string(process.join("stat"))?;
    let end = stat
        .rfind(')')
        .ok_or_else(|| io::Error::other("invalid proc stat"))?;
    let start_time = stat[end + 1..]
        .split_whitespace()
        .nth(19)
        .and_then(|value| value.parse::<u64>().ok())
        .filter(|time| *time > 0)
        .ok_or_else(|| io::Error::other("invalid proc start time"))?;
    Ok(ProcessIdentity {
        boot_id: boot_id.to_owned(),
        pid,
        pid_namespace: fs::read_link(process.join("ns/pid"))?
            .to_string_lossy()
            .into_owned(),
        start_time,
    })
}

fn read_fingerprint(process: &Path, facts: ProcessFacts) -> io::Result<ProcessFingerprint> {
    let exe = process.join("exe");
    let metadata = fs::metadata(&exe)?;
    Ok(ProcessFingerprint {
        executable: fs::read_link(exe)?,
        process_name: fs::read_to_string(process.join("comm"))?
            .trim_end_matches('\n')
            .to_owned(),
        device: metadata.dev(),
        inode: metadata.ino(),
        uid: if facts.uid {
            read_uid(process).ok()
        } else {
            None
        },
        arguments: if facts.arguments {
            read_arguments(process)?
        } else {
            Vec::new()
        },
    })
}

fn read_arguments(process: &Path) -> io::Result<Vec<OsString>> {
    let mut bytes = Vec::new();
    fs::File::open(process.join("cmdline"))?
        .take(MAX_CMDLINE_BYTES as u64 + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() > MAX_CMDLINE_BYTES {
        // A cut argument could equal a configured path that is only its prefix.
        bytes.truncate(MAX_CMDLINE_BYTES);
        let complete = bytes
            .iter()
            .rposition(|byte| *byte == 0)
            .map_or(0, |end| end + 1);
        bytes.truncate(complete);
    }
    Ok(bytes
        .split(|byte| *byte == 0)
        .filter(|argument| !argument.is_empty())
        .map(|argument| OsString::from_vec(argument.to_vec()))
        .collect())
}

fn read_uid(process: &Path) -> io::Result<u32> {
    let status = fs::read_to_string(process.join("status"))?;
    let values = status
        .lines()
        .find_map(|line| line.strip_prefix("Uid:"))
        .ok_or_else(|| io::Error::other("missing proc UID"))?;
    let uids = values
        .split_whitespace()
        .map(str::parse::<u32>)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|_| io::Error::other("invalid proc UID"))?;
    // Real/effective/saved/filesystem credentials must agree; elevated or changing
    // processes must not inherit a user's credential injection rights.
    if uids.len() != 4 || uids.iter().any(|uid| *uid != uids[0]) {
        return Err(io::Error::other("process UID credentials differ"));
    }
    Ok(uids[0])
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::{PermissionsExt, symlink};
    use std::process::{Child, Command};
    use std::time::Instant;

    use asc_pap::{PapRepository, PapService, ScopeBindingSink};
    use asc_policy_repository_sqlite::SqlitePolicyRepository;
    use asc_policy_types::binding::BindingStatus;
    use asc_policy_types::scope::{ProcessMatcher, ScopeSelector, ScopeStatus};

    use super::*;
    use asc_policy_types::policy::PreparedPolicy;

    fn policies() -> (Arc<SqlitePolicyRepository>, PreparedPolicy) {
        let repository = Arc::new(SqlitePolicyRepository::temporary().unwrap());
        let pap = PapService::new(repository.clone());
        let policy = pap
            .create_policy("test", &file_policy(vec!["/protected".to_owned()]))
            .unwrap();
        (repository, policy)
    }

    const FACTS: ProcessFacts = ProcessFacts {
        uid: true,
        arguments: true,
    };

    fn mock_process(root: &Path) -> PathBuf {
        let process = root.join("42");
        fs::create_dir_all(process.join("ns")).unwrap();
        symlink("pid:[123]", process.join("ns/pid")).unwrap();
        symlink("/bin/sleep", process.join("exe")).unwrap();
        fs::write(
            process.join("stat"),
            "42 (agent (worker)) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 987 20",
        )
        .unwrap();
        fs::write(process.join("comm"), "agent\n").unwrap();
        fs::write(
            process.join("cmdline"),
            b"node\0/usr/local/bin/agent\0\0chat\0",
        )
        .unwrap();
        fs::write(
            process.join("status"),
            "Name:\tagent\nUid:\t1000\t1000\t1000\t1000\n",
        )
        .unwrap();
        process
    }

    struct Process(Child);
    impl Drop for Process {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }

    fn wait_for_instances(job: &ScopeDiscoveryJob, expected: usize) -> Vec<ProcessIdentity> {
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            let instances = job.instances().unwrap();
            if instances.len() == expected {
                return instances;
            }
            assert!(
                Instant::now() < deadline,
                "expected {expected} instances, got {}",
                instances.len()
            );
            thread::sleep(Duration::from_millis(10));
        }
    }

    /// Spawn a process from an executable this test binary has just copied.
    ///
    /// A fork in another test thread can inherit the copy's still-open write
    /// handle and hold it until its own `exec`, so an immediate spawn fails
    /// with `ETXTBSY` under load (#7196). The copy has returned by then, so
    /// the handle is a timing artifact of the runner rather than a property
    /// under test: retry briefly instead of failing.
    fn spawn_copied_executable(command: &mut Command) -> Child {
        let deadline = Instant::now() + Duration::from_secs(1);
        loop {
            match command.spawn() {
                Ok(child) => return child,
                Err(error)
                    if error.kind() == io::ErrorKind::ExecutableFileBusy
                        && Instant::now() < deadline =>
                {
                    thread::sleep(Duration::from_millis(20));
                }
                Err(error) => panic!("spawn copied executable: {error}"),
            }
        }
    }

    struct TestSink;
    impl asc_pap::ScopeBindingSink for TestSink {
        fn sync_instances(&self, _: &ResourceId, _: &[ProcessIdentity]) -> Result<(), PapError> {
            Ok(())
        }
    }

    #[test]
    fn host_cgroup_dispatch_checks_the_host_environment_without_a_process_scan() {
        let seed = ScopeDiscoverySeed {
            scope: PreparedScope {
                scope_id: ResourceId::new("host-cgroup").unwrap(),
                selector: ScopeSelector::CgroupId { cgroup_id: 42 },
                policy_snapshots: vec![],
                owner_uid: None,
                status: ScopeStatus::Active,
            },
            cgroup: None,
            pinned_process: None,
            instances: vec![],
        };
        let job = ScopeDiscoveryJob::spawn(
            seed,
            PathBuf::from("/missing-proc"),
            SCAN_INTERVAL,
            Arc::new(TestSink),
        );
        if crate::host_cgroup::check_environment().is_err() {
            assert!(matches!(job, Err(PapError::InvalidScope(_))));
        } else {
            let mut job = job.unwrap();
            assert!(job.state.is_none());
            job.shutdown().unwrap();
        }
    }

    #[test]
    fn recovery_retires_previous_boot_bindings_and_preserves_same_boot_instances_and_pid_pins() {
        for (reboot, pinned, boot_id, phase) in [
            (false, false, "boot-one", BindingStatus::PendingApply),
            (true, false, "boot-two", BindingStatus::PendingDelete),
            (true, true, "boot-two", BindingStatus::PendingDelete),
        ] {
            let directory = tempfile::tempdir().unwrap();
            fs::set_permissions(directory.path(), fs::Permissions::from_mode(0o700)).unwrap();
            let database = directory.path().join("policy-state.db");
            let repository = Arc::new(SqlitePolicyRepository::open(&database).unwrap());
            let pap = PapService::new(repository.clone());
            let policy = pap
                .create_policy("test", &file_policy(vec!["/protected".into()]))
                .unwrap();
            let scope = PreparedScope {
                scope_id: ResourceId::new("recovered").unwrap(),
                selector: if pinned {
                    ScopeSelector::Pid { pid: 42 }
                } else {
                    ScopeSelector::Process {
                        matcher: ProcessMatcher::Name {
                            process_name: "agent".into(),
                        },
                    }
                },
                policy_snapshots: vec![policy],
                owner_uid: None,
                status: ScopeStatus::Active,
            };
            repository.put_scope(&scope).unwrap();
            let previous = ProcessIdentity {
                boot_id: "boot-one".into(),
                pid_namespace: "pid:[123]".into(),
                pid: 42,
                start_time: 987,
            };
            pap.sync_instances(&scope.scope_id, std::slice::from_ref(&previous))
                .unwrap();
            let binding = pap.list_bindings(10, 0).unwrap().items.remove(0);
            let id = binding.spec.binding_id;
            let root = directory.path().join("proc");
            fs::create_dir_all(root.join("sys/kernel/random")).unwrap();
            fs::write(
                root.join("sys/kernel/random/boot_id"),
                format!("{boot_id}\n"),
            )
            .unwrap();
            // The PID exists, but no process identity or matching metadata is readable.
            fs::create_dir(root.join("42")).unwrap();
            fs::write(root.join("42/stat"), "malformed").unwrap();
            let mut job = ScopeDiscoveryJob::spawn(
                repository.scope_discovery_seed(&scope.scope_id).unwrap(),
                root.clone(),
                Duration::from_secs(60),
                Arc::new(pap.clone()),
            )
            .unwrap();
            assert_eq!(pap.get_binding(&id).unwrap().status, phase);
            job.shutdown().unwrap();
            if !reboot {
                assert_eq!(job.instances().unwrap(), vec![previous]);
                continue;
            }
            if pinned {
                mock_process(&root);
                let observation = observe(&root, boot_id, previous.pid, FACTS).unwrap();
                let mut state = job.state.as_ref().unwrap().lock().unwrap();
                state.reconcile(vec![observation], &BTreeSet::from([previous.pid]), true);
                assert!(state.instances().next().is_none());
                continue;
            }
            drop(job);
            drop(pap);
            drop(repository);

            let repository = Arc::new(SqlitePolicyRepository::open(&database).unwrap());
            let pap = PapService::new(repository.clone());
            assert_eq!(
                pap.get_binding(&id).unwrap().status,
                BindingStatus::PendingDelete
            );
            // Reuse every numeric identity field: only the boot ID distinguishes this process.
            mock_process(&root);
            let mut job = ScopeDiscoveryJob::spawn(
                repository.scope_discovery_seed(&scope.scope_id).unwrap(),
                root,
                Duration::from_secs(60),
                Arc::new(pap.clone()),
            )
            .unwrap();
            wait_for_instances(&job, 1);
            job.shutdown().unwrap();
            let bindings = pap.list_bindings(10, 0).unwrap().items;
            assert_eq!(bindings.len(), 2);
            let active = bindings
                .iter()
                .find(|binding| binding.status.phase == BindingStatus::PendingApply)
                .unwrap();
            assert_ne!(active.spec.binding_id, id);
            assert_eq!(
                active.spec.scope.instance.process().unwrap().boot_id,
                boot_id
            );
        }
    }

    #[test]
    fn discovery_selects_instances_and_pap_expands_policies_for_each_scope() {
        use asc_policy_types::scope::{PolicyReference, ProcessMatcher, ScopeSelector};
        let (repository, policy) = policies();
        let pap = PapService::new(repository);
        let registry = Arc::new(ScopeDiscoveryRegistry::new(Arc::new(pap.clone())));
        let pap = pap.with_scope_discovery(registry.clone());
        let second_policy = pap
            .create_policy("second", &file_policy(vec!["/other".to_owned()]))
            .unwrap();
        let refs = [policy.clone(), second_policy.clone()]
            .iter()
            .map(|policy| PolicyReference {
                policy_id: policy.policy_id.clone(),
                policy_revision: policy.revision,
            })
            .collect::<Vec<_>>();
        let directory = tempfile::tempdir().unwrap();
        let executable = directory.path().join("scope-agent");
        fs::copy("/bin/sleep", &executable).unwrap();
        let first = Process(spawn_copied_executable(Command::new(&executable).arg("30")));
        let selector = ScopeSelector::Process {
            matcher: ProcessMatcher::Executable {
                executable: executable.to_str().unwrap().to_owned(),
            },
        };
        assert!(pap.create_scope_assignment(&selector, &[], None).is_err());
        let scope = pap.create_scope_assignment(&selector, &refs, None).unwrap();
        let other = pap
            .create_scope_assignment(&selector, &refs[..1], None)
            .unwrap();
        let second = Process(spawn_copied_executable(Command::new(&executable).arg("30")));
        {
            let guard = registry.jobs.lock().unwrap();
            let jobs = guard.as_ref().unwrap();
            let instances = wait_for_instances(&jobs[0], 2);
            assert_eq!(
                instances
                    .iter()
                    .map(|instance| instance.pid)
                    .collect::<BTreeSet<_>>(),
                BTreeSet::from([first.0.id(), second.0.id()])
            );
            assert_eq!(wait_for_instances(&jobs[1], 2), instances);
            let bindings = pap.list_bindings(100, 0).unwrap().items;
            assert_eq!(bindings.len(), 6);
            for (assignment, policies) in [
                (&scope, vec![policy.clone(), second_policy.clone()]),
                (&other, vec![policy.clone()]),
            ] {
                for instance in &instances {
                    let mut found = bindings
                        .iter()
                        .filter(|binding| {
                            binding.spec.scope.scope_id == assignment.scope_id
                                && binding.spec.scope.instance.process().unwrap() == instance
                        })
                        .map(|binding| binding.spec.policy.clone())
                        .collect::<Vec<_>>();
                    let mut expected = policies.clone();
                    found.sort_by(|a, b| a.policy_id.cmp(&b.policy_id));
                    expected.sort_by(|a, b| a.policy_id.cmp(&b.policy_id));
                    assert_eq!(found, expected);
                }
            }
            thread::sleep(Duration::from_millis(100));
            assert_eq!(jobs[0].instances().unwrap(), instances);
            assert_eq!(pap.list_bindings(100, 0).unwrap().items, bindings);
        }
        pap.delete_policy_revision(&policy.policy_id, policy.revision)
            .unwrap();
        assert_eq!(
            pap.get_scope(&scope.scope_id).unwrap().policy_snapshots,
            vec![policy.clone(), second_policy.clone()]
        );
        pap.delete_scope(&scope.scope_id).unwrap();
        {
            let guard = registry.jobs.lock().unwrap();
            assert_eq!(guard.as_ref().unwrap().len(), 1);
            assert_eq!(&guard.as_ref().unwrap()[0].scope_id, &other.scope_id);
        }
        pap.delete_scope(&other.scope_id).unwrap();
        registry.shutdown().unwrap();
        assert!(matches!(
            pap.create_scope_assignment(&selector, &refs[1..], None),
            Err(PapError::Unavailable)
        ));
        assert_eq!(pap.list_scopes(100, 0).unwrap().total, 2);
    }

    #[test]
    fn djob_scope_capacity_releases_on_delete_and_shutdown_closes_admission() {
        let (repository, policy) = policies();
        let pap = PapService::new(repository);
        let registry = Arc::new(ScopeDiscoveryRegistry::new(Arc::new(pap.clone())));
        let pap = pap.with_scope_discovery(registry.clone());
        let scope: PreparedScope = serde_json::from_value(serde_json::json!({
            "scopeId":"capacity", "status":"ACTIVE",
            "selector":{"kind":"process","match":{"executable":"/no-such-scope-agent"}},
            "policySnapshots":[policy]
        }))
        .unwrap();
        let mut scopes = Vec::new();
        for _ in 0..MAX_DISCOVERY_JOBS {
            scopes.push(
                pap.create_scope_assignment(
                    &scope.selector,
                    &[asc_policy_types::scope::PolicyReference {
                        policy_id: policy.policy_id.clone(),
                        policy_revision: policy.revision,
                    }],
                    None,
                )
                .unwrap(),
            );
        }
        assert!(matches!(
            pap.create_scope_assignment(
                &scope.selector,
                &[asc_policy_types::scope::PolicyReference {
                    policy_id: policy.policy_id.clone(),
                    policy_revision: policy.revision
                }],
                None,
            ),
            Err(PapError::Unavailable)
        ));
        assert_eq!(
            pap.list_scopes(100, 0).unwrap().total,
            MAX_DISCOVERY_JOBS as u64
        );
        let removed = scopes.pop().unwrap();
        pap.delete_scope(&removed.scope_id).unwrap();
        let replacement = pap
            .create_scope_assignment(
                &scope.selector,
                &[asc_policy_types::scope::PolicyReference {
                    policy_id: policy.policy_id.clone(),
                    policy_revision: policy.revision,
                }],
                None,
            )
            .unwrap();
        assert_ne!(replacement.scope_id, removed.scope_id);
        registry.shutdown().unwrap();
        assert!(matches!(
            pap.create_scope_assignment(
                &scope.selector,
                &[asc_policy_types::scope::PolicyReference {
                    policy_id: policy.policy_id.clone(),
                    policy_revision: policy.revision
                }],
                None,
            ),
            Err(PapError::Unavailable)
        ));
    }

    #[test]
    fn djob_scope_discovers_existing_and_future_processes_and_joins_on_stop() {
        let directory = tempfile::tempdir().unwrap();
        let name = format!(
            "scope-test-{}",
            directory.path().file_name().unwrap().to_string_lossy()
        );
        let executable = directory.path().join(&name);
        fs::copy("/bin/sleep", &executable).unwrap();
        let first = Process(spawn_copied_executable(Command::new(&executable).arg("30")));
        let policy = policies().1;
        let scope: PreparedScope = serde_json::from_value(serde_json::json!({
            "scopeId":"lifecycle", "status":"ACTIVE",
            "selector":{"kind":"process","match":{"executable":executable}},
            "policySnapshots":[policy]
        }))
        .unwrap();
        let mut job = ScopeDiscoveryJob::spawn(
            ScopeDiscoverySeed {
                scope,
                cgroup: None,
                pinned_process: None,
                instances: Vec::new(),
            },
            "/proc".into(),
            Duration::from_millis(20),
            Arc::new(TestSink),
        )
        .unwrap();
        let instances = wait_for_instances(&job, 1);
        assert_eq!(instances[0].pid, first.0.id());
        assert!(instances[0].start_time > 0);
        assert!(instances[0].pid_namespace.starts_with("pid:["));
        let second = Process(spawn_copied_executable(Command::new(&executable).arg("30")));
        let instances = wait_for_instances(&job, 2);
        assert!(
            instances
                .iter()
                .any(|instance| instance.pid == second.0.id())
        );
        thread::sleep(Duration::from_millis(100));
        assert_eq!(job.instances().unwrap(), instances);
        drop(first);
        wait_for_instances(&job, 1);
        job.shutdown().unwrap();
        drop(second);
        // No scans may run after shutdown returns.
        assert_eq!(job.instances().unwrap().len(), 1);
    }

    #[test]
    fn djob_scope_proc_adapter_preserves_failed_reads_and_rejects_malformed_stat() {
        let directory = tempfile::tempdir().unwrap();
        let process = mock_process(directory.path());
        let stop = AtomicBool::new(false);
        let scan = scan_proc(directory.path(), "boot", &stop, FACTS).unwrap();
        assert_eq!(scan.observations[0].identity.start_time, 987);
        assert_eq!(scan.observations[0].fingerprint.uid, Some(1000));
        assert_eq!(
            scan.observations[0].fingerprint.arguments,
            ["node", "/usr/local/bin/agent", "chat"].map(OsString::from)
        );
        let no_facts = ProcessFacts {
            uid: false,
            arguments: false,
        };
        let skipped = observe(directory.path(), "boot", 42, no_facts).unwrap();
        assert!(skipped.fingerprint.arguments.is_empty());
        assert_eq!(skipped.fingerprint.uid, None);
        fs::write(process.join("status"), "Uid:\t1000\t0\t1000\t1000\n").unwrap();
        assert_eq!(
            observe(directory.path(), "boot", 42, FACTS)
                .unwrap()
                .fingerprint
                .uid,
            None
        );
        fs::remove_file(process.join("status")).unwrap();
        assert_eq!(
            observe(directory.path(), "boot", 42, FACTS)
                .unwrap()
                .fingerprint
                .uid,
            None
        );
        fs::write(process.join("stat"), "malformed").unwrap();
        let scan = scan_proc(directory.path(), "boot", &stop, FACTS).unwrap();
        assert!(scan.complete);
        assert_eq!(scan.present, BTreeSet::from([42]));
        assert!(scan.observations.is_empty());
        assert_eq!(scan.unreadable, 1);
        assert!(scan_proc(&directory.path().join("missing"), "boot", &stop, FACTS).is_err());
        stop.store(true, Ordering::Release);
        assert!(
            !scan_proc(directory.path(), "boot", &stop, FACTS)
                .unwrap()
                .complete
        );
    }

    #[test]
    fn djob_scope_selects_live_process_by_whole_cmdline_argument() {
        let directory = tempfile::tempdir().unwrap();
        let marker = directory.path().join("agent");
        let spawn = |argument: &Path| {
            Process(
                Command::new("/bin/sh")
                    .args(["-c", "sleep 30; true"])
                    .arg(argument)
                    .spawn()
                    .unwrap(),
            )
        };
        let selected = spawn(&marker);
        let _prefix_only = spawn(&directory.path().join("agent-other"));
        let policy = policies().1;
        let scope: PreparedScope = serde_json::from_value(serde_json::json!({
            "scopeId":"cmdline", "status":"ACTIVE",
            "selector":{"kind":"process","match":{"cmdlineArg":marker}},
            "policySnapshots":[policy]
        }))
        .unwrap();
        let mut job = ScopeDiscoveryJob::spawn(
            ScopeDiscoverySeed {
                scope,
                cgroup: None,
                pinned_process: None,
                instances: Vec::new(),
            },
            "/proc".into(),
            Duration::from_millis(20),
            Arc::new(TestSink),
        )
        .unwrap();
        let instances = wait_for_instances(&job, 1);
        assert_eq!(instances[0].pid, selected.0.id());
        thread::sleep(Duration::from_millis(100));
        assert_eq!(job.instances().unwrap(), instances);
        job.shutdown().unwrap();
    }

    #[test]
    fn cmdline_reads_are_bounded_and_drop_a_truncated_argument() {
        let directory = tempfile::tempdir().unwrap();
        let target = b"/usr/local/bin/agent";
        let mut cmdline = b"node\0".to_vec();
        cmdline.resize(MAX_CMDLINE_BYTES - target.len() - 1, b'x');
        cmdline.push(0);
        // The cut lands exactly after `target`, which is only a prefix of this argument.
        cmdline.extend_from_slice(target);
        cmdline.extend_from_slice(b"-suffix\0next\0");
        fs::write(directory.path().join("cmdline"), &cmdline).unwrap();
        let arguments = read_arguments(directory.path()).unwrap();
        assert_eq!(arguments.len(), 2);
        assert_eq!(arguments[0], "node");
        assert!(
            !arguments
                .iter()
                .any(|argument| argument.as_encoded_bytes() == target)
        );
    }
}
