//! Trusted observation of one named container in the daemon's own Pod.
use std::fs::{self, File};
use std::io::{self, BufRead, BufReader, Read};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, TryLockError, Weak};
use std::time::{Duration, Instant};

use asc_agentsight_client::CgroupRegistration;
use asc_pap::ContainerIssue;
use asc_policy_types::Validate;
use asc_policy_types::binding::{CgroupAttributes, CgroupHierarchy, CgroupIdentity};
use asc_policy_types::scope::{ScopeSelector, valid_container_name, valid_uuid};
use reqwest::blocking::Client;
use rustix::fs::{Mode, OFlags, fstatfs, open, openat};
use serde::Deserialize;

const SERVICE_ACCOUNT: &str = "/var/run/secrets/kubernetes.io/serviceaccount";
const MAX_POD_BYTES: u64 = 2 * 1024 * 1024;
const SNAPSHOT_HELPER: &str = "/usr/libexec/agent-sec/kubernetes-memory-cgroup";
const SNAPSHOT_TIMEOUT: Duration = Duration::from_secs(5);
const POLL_INTERVAL: Duration = Duration::from_millis(5);

// The sidecar observes one configured container. Only discovery workers and
// in-flight registration checks keep its client and lazy helper alive.
static SOURCE: Mutex<Weak<Source>> = Mutex::new(Weak::new());

// Only the immutable instance enters the Binding. Resolve fresh registration
// evidence at every handoff, including after a daemon restart.
#[derive(Debug, PartialEq, Eq)]
struct CgroupSnapshot {
    identity: CgroupIdentity,
    registration: CgroupRegistration,
}

// Only fixed messages may cross the administrative API. Raw I/O errors can
// carry paths or URLs, and a missing helper is not a missing target.
#[derive(Debug, thiserror::Error)]
#[error("{0}")]
struct PublicReason(&'static str);

fn invalid(reason: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, PublicReason(reason))
}

fn pending(reason: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::NotFound, PublicReason(reason))
}

fn issue(error: &io::Error, fallback: &'static str) -> ContainerIssue {
    match error
        .get_ref()
        .and_then(|e| e.downcast_ref::<PublicReason>())
    {
        Some(_) if error.kind() == io::ErrorKind::NotFound => ContainerIssue::Waiting,
        Some(reason) => ContainerIssue::Failed(reason.0),
        None => ContainerIssue::Failed(fallback),
    }
}

fn required(key: &str) -> io::Result<String> {
    std::env::var(key).map_err(|_| invalid("Kubernetes discovery configuration missing"))
}

// Planning only needs the trusted sidecar selector. CA and client failures
// belong to worker startup and must never erase the desired assignment.
pub(super) fn configured_container() -> io::Result<ScopeSelector> {
    let selector = ScopeSelector::KubernetesContainerCgroup {
        pod_uid: required("POD_UID")?,
        container_name: required("AGENT_CONTAINER_NAME")?,
    };
    selector
        .validate()
        .map_err(|_| invalid("invalid Pod or target identity"))?;
    Ok(selector)
}

pub(super) struct Source {
    namespace: String,
    pod_name: String,
    uid: String,
    name: String,
    observer: String,
    api: String,
    token_file: PathBuf,
    http: Client,
    directory: Option<PathBuf>,
    helper: PathBuf,
    probe: Mutex<Option<Probe>>,
}

impl Source {
    pub(super) fn selector(&self) -> ScopeSelector {
        ScopeSelector::KubernetesContainerCgroup {
            pod_uid: self.uid.clone(),
            container_name: self.name.clone(),
        }
    }

    fn new() -> io::Result<Self> {
        let namespace = required("POD_NAMESPACE")?;
        let pod_name = required("POD_NAME")?;
        let uid = required("POD_UID")?;
        let name = required("AGENT_CONTAINER_NAME")?;
        let observer =
            std::env::var("OSHARNESS_CONTAINER_NAME").unwrap_or_else(|_| "osharness".into());
        if !valid_container_name(&namespace)
            || pod_name.len() > 253
            || !pod_name.split('.').all(valid_container_name)
            || !valid_uuid(&uid)
            || !valid_container_name(&name)
            || !valid_container_name(&observer)
            || name == observer
        {
            return Err(invalid("invalid Pod or target identity"));
        }
        let pem = fs::read(Path::new(SERVICE_ACCOUNT).join("ca.crt"))
            .map_err(|_| invalid("cannot read Kubernetes service account CA"))?;
        let cert =
            reqwest::Certificate::from_pem(&pem).map_err(|_| invalid("invalid Kubernetes CA"))?;
        let http = Client::builder()
            .https_only(true)
            .tls_built_in_root_certs(false)
            .add_root_certificate(cert)
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(5))
            .build()
            .map_err(|_| invalid("cannot initialize Kubernetes client"))?;
        let directory = std::env::var_os("AGENT_SEC_POD_CGROUP_DIR").map(PathBuf::from);
        if directory.as_ref().is_some_and(|p| !p.is_absolute()) {
            return Err(invalid("Pod cgroup directory must be absolute"));
        }
        Ok(Self {
            namespace,
            pod_name,
            uid,
            name,
            observer,
            api: "https://kubernetes.default.svc".into(),
            token_file: Path::new(SERVICE_ACCOUNT).join("token"),
            http,
            directory,
            helper: SNAPSHOT_HELPER.into(),
            probe: Mutex::new(None),
        })
    }

    fn request(&self, path: &str) -> io::Result<reqwest::blocking::RequestBuilder> {
        let token = fs::read_to_string(&self.token_file)
            .map_err(|_| invalid("cannot read Kubernetes service account token"))?;
        Ok(self
            .http
            .get(format!(
                "{}/api/v1/namespaces/{}/pods{}",
                self.api, self.namespace, path
            ))
            .bearer_auth(token.trim()))
    }

    fn pod(&self) -> io::Result<Option<Pod>> {
        let response = self
            .request(&format!("/{}", self.pod_name))?
            .send()
            .map_err(|_| invalid("Pod GET unavailable"))?;
        let status = response.status();
        let mut bytes = Vec::new();
        response.take(MAX_POD_BYTES + 1).read_to_end(&mut bytes)?;
        if bytes.len() as u64 > MAX_POD_BYTES {
            return Err(invalid("oversized Pod response"));
        }
        if status == reqwest::StatusCode::NOT_FOUND {
            let value: serde_json::Value =
                serde_json::from_slice(&bytes).map_err(|_| invalid("invalid Pod status"))?;
            if value["reason"] == "NotFound"
                && value["details"]["kind"] == "pods"
                && value["details"]["name"] == self.pod_name
            {
                return Ok(None);
            }
        }
        if status == reqwest::StatusCode::FORBIDDEN {
            return Err(invalid("Kubernetes Pod GET permission denied"));
        }
        if status == reqwest::StatusCode::UNAUTHORIZED {
            return Err(invalid("Kubernetes Pod GET authentication failed"));
        }
        if !status.is_success() {
            return Err(io::Error::other(format!("Pod GET returned {status}")));
        }
        let pod: Pod =
            serde_json::from_slice(&bytes).map_err(|_| invalid("invalid Pod response"))?;
        if pod.metadata.name != self.pod_name
            || pod.metadata.namespace != self.namespace
            || !valid_uuid(&pod.metadata.uid)
            || pod.metadata.resource_version.is_empty()
        {
            return Err(invalid("unexpected Pod metadata"));
        }
        Ok(Some(pod))
    }

    /// Return true when the watch lost its cursor and existing Bindings need a recheck.
    fn watch(&self, version: &str) -> io::Result<bool> {
        #[derive(Deserialize)]
        struct Event {
            r#type: String,
        }

        // A short watch bounds shutdown and also retries a kernel observation when no event arrives.
        if version.is_empty() {
            std::thread::park_timeout(Duration::from_secs(2));
            return Ok(false);
        }
        let selector = format!("metadata.name={}", self.pod_name);
        let response = self
            .request("")?
            .query(&[
                ("watch", "true"),
                ("fieldSelector", selector.as_str()),
                ("resourceVersion", version),
                ("timeoutSeconds", "2"),
            ])
            .send()
            .map_err(|_| invalid("Pod watch unavailable"))?;
        if response.status() == reqwest::StatusCode::GONE {
            return Ok(true);
        }
        if !response.status().is_success() {
            return Err(io::Error::other(format!(
                "Pod watch returned {}",
                response.status()
            )));
        }
        // Event payloads never authorize a deployment. A normal watch timeout
        // only wakes discovery, while an ERROR event also invalidates readiness.
        let mut event = Vec::new();
        BufReader::new(response.take(MAX_POD_BYTES + 1)).read_until(b'\n', &mut event)?;
        if event.is_empty() {
            return Ok(false);
        }
        let event: Event =
            serde_json::from_slice(&event).map_err(|_| invalid("invalid Pod watch event"))?;
        Ok(event.r#type == "ERROR")
    }

    pub(super) fn run(
        &self,
        scope: &asc_policy_types::identifiers::ResourceId,
        sink: &dyn asc_pap::ScopeBindingSink,
        stop: &AtomicBool,
        interval: Duration,
        mut recheck: bool,
    ) {
        let mut interrupted = false;
        while !stop.load(Ordering::Acquire) {
            let generation = match sink.automatic_scope_generation(scope) {
                Ok(generation) => generation,
                Err(asc_pap::PapError::NotFound | asc_pap::PapError::OperationInProgress) => break,
                Err(error) => {
                    tracing::warn!(scope_id=%scope,%error,"cannot read container scope");
                    std::thread::park_timeout(interval);
                    continue;
                }
            };
            let pod = match self.pod() {
                Ok(pod) => pod,
                Err(error) => {
                    tracing::warn!(scope_id=%scope,%error,"Pod observation unavailable");
                    sink.report_container_issue(
                        scope,
                        generation,
                        issue(&error, "Kubernetes Pod GET failed"),
                    );
                    std::thread::park_timeout(interval);
                    continue;
                }
            };
            let version = pod
                .as_ref()
                .map_or("", |p| p.metadata.resource_version.as_str());
            let mut cursor = version.to_owned();
            match self.observe(pod.as_ref(), Some(stop)) {
                Ok((instance, latest)) => {
                    if stop.load(Ordering::Acquire) {
                        break;
                    }
                    cursor = latest;
                    let identity = instance.as_ref().map(|snapshot| &snapshot.identity);
                    match sink.sync_cgroup_instance(scope, identity, generation, recheck) {
                        Ok(()) => recheck = false,
                        Err(
                            asc_pap::PapError::NotFound | asc_pap::PapError::OperationInProgress,
                        ) => break,
                        Err(error) => {
                            tracing::warn!(scope_id=%scope,%error,"container admission failed");
                            sink.report_container_issue(
                                scope,
                                generation,
                                ContainerIssue::Failed(
                                    "Kubernetes container synchronization failed",
                                ),
                            );
                        }
                    }
                }
                Err(_) if stop.load(Ordering::Acquire) => break,
                Err(error) => {
                    tracing::debug!(scope_id=%scope,%error,"container observation pending");
                    sink.report_container_issue(
                        scope,
                        generation,
                        issue(&error, "Kubernetes cgroup snapshot unavailable"),
                    );
                }
            }
            if !stop.load(Ordering::Acquire) {
                let lost = self.watch(&cursor).unwrap_or_else(|error| {
                    tracing::warn!(scope_id=%scope,%error,"Pod watch unavailable");
                    sink.report_container_issue(
                        scope,
                        generation,
                        ContainerIssue::Failed("Kubernetes Pod watch failed"),
                    );
                    std::thread::park_timeout(interval);
                    true
                });
                recheck |= lost && !interrupted;
                interrupted = lost;
            }
        }
    }

    fn observe(
        &self,
        first: Option<&Pod>,
        stop: Option<&AtomicBool>,
    ) -> io::Result<(Option<CgroupSnapshot>, String)> {
        // A deleted API object alone cannot prove that its tasks stopped.
        let first = first.ok_or_else(|| invalid("Pod is no longer observable"))?;
        let version = first.metadata.resource_version.clone();
        if first.metadata.uid != self.uid {
            return Ok((None, version));
        }
        let Some(target) = first.status.target(&self.name)? else {
            return Ok((None, version));
        };
        let observer = first.status.observer(&self.observer)?;
        if target == observer {
            return Err(invalid("observer and target container IDs are identical"));
        }
        let (hierarchy, cgroup_id, registration) = if let Some(directory) = &self.directory {
            (
                CgroupHierarchy::UnifiedV2,
                unified_id(directory, &self.uid, observer, target)?,
                CgroupRegistration::Directory,
            )
        } else {
            let (hierarchy, id, root_level) = self.snapshot(observer, target, stop)?;
            (hierarchy, id, CgroupRegistration::Observed { root_level })
        };
        let identity = CgroupIdentity {
            attributes: CgroupAttributes::Kubernetes {
                pod_uid: self.uid.clone(),
                container_name: self.name.clone(),
                container_id: format!("containerd://{target}"),
            },
            boot_id: fs::read_to_string("/proc/sys/kernel/random/boot_id")?
                .trim()
                .into(),
            hierarchy,
            cgroup_id,
        };
        identity
            .validate()
            .map_err(|_| invalid("invalid observed kernel identity"))?;
        let latest = self
            .pod()?
            .ok_or_else(|| invalid("Pod disappeared during cgroup discovery"))?;
        if latest.metadata.uid != self.uid
            || latest.status.target(&self.name)? != Some(target)
            || latest.status.observer(&self.observer)? != observer
        {
            return Err(invalid("container changed during cgroup discovery"));
        }
        Ok((
            Some(CgroupSnapshot {
                identity,
                registration,
            }),
            latest.metadata.resource_version,
        ))
    }

    fn snapshot(
        &self,
        observer: &str,
        target: &str,
        stop: Option<&AtomicBool>,
    ) -> io::Result<(CgroupHierarchy, u64, u32)> {
        let deadline = Instant::now() + SNAPSHOT_TIMEOUT;
        let mut slot = loop {
            check_query(stop, deadline)?;
            match self.probe.try_lock() {
                Ok(slot) => break slot,
                Err(TryLockError::WouldBlock) => std::thread::sleep(POLL_INTERVAL),
                Err(TryLockError::Poisoned(_)) => {
                    return Err(invalid("cgroup snapshot unavailable"));
                }
            }
        };
        // A cancelled or incomplete exchange must discard the stream. A late
        // response carries no request ID and could otherwise describe another target.
        let mut probe = match slot.take().filter(|p| p.observer == observer) {
            Some(probe) => probe,
            None => Probe::start(&self.helper, &self.uid, observer)?,
        };
        let line = probe.query(target, stop, deadline)?;
        *slot = Some(probe);
        // Topology and capacity errors leave the reader healthy for the next scan.
        Probe::parse(&line)
    }
}

pub(super) fn source(selector: &ScopeSelector) -> io::Result<Arc<Source>> {
    let mut cached = SOURCE
        .lock()
        .map_err(|_| invalid("Kubernetes discovery unavailable"))?;
    let source = if let Some(source) = cached.upgrade() {
        source
    } else {
        let source = Arc::new(Source::new()?);
        *cached = Arc::downgrade(&source);
        source
    };
    if &source.selector() != selector {
        return Err(invalid(
            "scope differs from the configured Kubernetes container",
        ));
    }
    Ok(source)
}

pub(super) fn resolve_current(expected: &CgroupIdentity) -> io::Result<Option<CgroupRegistration>> {
    let CgroupAttributes::Kubernetes {
        pod_uid,
        container_name,
        ..
    } = &expected.attributes
    else {
        return Err(invalid("expected a Kubernetes container"));
    };
    let cfg = source(&ScopeSelector::KubernetesContainerCgroup {
        pod_uid: pod_uid.clone(),
        container_name: container_name.clone(),
    })?;
    let (snapshot, _) = cfg.observe(cfg.pod()?.as_ref(), None)?;
    Ok(snapshot
        .filter(|snapshot| &snapshot.identity == expected)
        .map(|snapshot| snapshot.registration))
}

#[derive(Deserialize)]
struct Pod {
    metadata: Metadata,
    #[serde(default)]
    status: Status,
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Metadata {
    name: String,
    namespace: String,
    uid: String,
    resource_version: String,
}
#[derive(Default, Deserialize)]
#[serde(rename_all = "camelCase")]
struct Status {
    #[serde(default)]
    container_statuses: Vec<Entry>,
    #[serde(default)]
    init_container_statuses: Vec<Entry>,
}
#[derive(Deserialize)]
struct Entry {
    name: String,
    #[serde(rename = "containerID")]
    id: Option<String>,
    state: State,
}
#[derive(Deserialize)]
struct State {
    running: Option<serde_json::Value>,
    terminated: Option<serde_json::Value>,
}
fn full_id(entry: &Entry) -> io::Result<&str> {
    entry
        .id
        .as_deref()
        .and_then(|s| s.strip_prefix("containerd://"))
        .filter(|id| {
            id.len() == 64
                && id
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        })
        .ok_or_else(|| invalid("missing full running containerd ID"))
}
impl Status {
    fn target(&self, name: &str) -> io::Result<Option<&str>> {
        let waiting = || pending("target status pending");
        let mut entries = self.container_statuses.iter().filter(|e| e.name == name);
        let entry = entries.next().ok_or_else(waiting)?;
        if entries.next().is_some() {
            return Err(invalid("ambiguous target status"));
        }
        match (
            entry.state.running.is_some(),
            entry.state.terminated.is_some(),
        ) {
            (true, false) => Ok(Some(full_id(entry)?)),
            (false, true) => Ok(None),
            (false, false) => Err(waiting()),
            (true, true) => Err(invalid("ambiguous target state")),
        }
    }
    fn observer(&self, name: &str) -> io::Result<&str> {
        let mut matches = self
            .init_container_statuses
            .iter()
            .chain(&self.container_statuses)
            .filter(|e| e.name == name);
        let entry = matches
            .next()
            .ok_or_else(|| invalid("observer status pending"))?;
        if matches.next().is_some()
            || entry.state.running.is_none()
            || entry.state.terminated.is_some()
        {
            return Err(invalid("observer is not uniquely running"));
        }
        full_id(entry)
    }
}

const CGROUP_FLAGS: OFlags = OFlags::RDONLY
    .union(OFlags::DIRECTORY)
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC);

fn unified_id(directory: &Path, uid: &str, observer: &str, target: &str) -> io::Result<u64> {
    let mount = open(directory, CGROUP_FLAGS, Mode::empty())?;
    if fstatfs(&mount)?.f_type != 0x6367_7270 {
        return Err(invalid("not a cgroup v2 filesystem"));
    }
    let name = directory
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or_default();
    unified_id_at(mount, name, uid, observer, target)
}

// Resolve both siblings relative to the same verified Pod or QoS mount.
fn unified_id_at(
    mount: rustix::fd::OwnedFd,
    name: &str,
    uid: &str,
    observer: &str,
    target: &str,
) -> io::Result<u64> {
    let pod = format!("pod{uid}");
    let slice = format!("pod{}.slice", uid.replace('-', "_"));
    let (parent, systemd) = match name {
        "kubepods.slice" | "kubepods-besteffort.slice" | "kubepods-burstable.slice" => {
            let prefix = name.trim_end_matches(".slice");
            (
                openat(
                    &mount,
                    format!("{prefix}-{slice}"),
                    CGROUP_FLAGS,
                    Mode::empty(),
                )?,
                true,
            )
        }
        "kubepods" | "besteffort" | "burstable" => {
            (openat(&mount, &pod, CGROUP_FLAGS, Mode::empty())?, false)
        }
        _ if name == pod => (mount, false),
        _ if ["kubepods-", "kubepods-besteffort-", "kubepods-burstable-"]
            .iter()
            .any(|p| name == format!("{p}{slice}")) =>
        {
            (mount, true)
        }
        _ => {
            return Err(invalid(
                "mount must retain the Pod or QoS cgroup directory name",
            ));
        }
    };
    let leaf = |id: &str| {
        if systemd {
            format!("cri-containerd-{id}.scope")
        } else {
            id.to_owned()
        }
    };
    let own = File::from(openat(
        &parent,
        leaf(observer),
        CGROUP_FLAGS,
        Mode::empty(),
    )?)
    .metadata()?
    .ino();
    let target = match openat(&parent, leaf(target), CGROUP_FLAGS, Mode::empty()) {
        Err(rustix::io::Errno::NOENT) => return Err(pending("container cgroup not visible yet")),
        result => result?,
    };
    let id = File::from(target).metadata()?.ino();
    if id <= 1 || id == own {
        return Err(invalid("ambiguous container cgroup"));
    }
    Ok(id)
}

fn check_query(stop: Option<&AtomicBool>, deadline: Instant) -> io::Result<()> {
    if stop.is_some_and(|flag| flag.load(Ordering::Acquire)) {
        return Err(io::ErrorKind::Interrupted.into());
    }
    if Instant::now() >= deadline {
        return Err(io::ErrorKind::TimedOut.into());
    }
    Ok(())
}

struct Probe {
    child: Child,
    observer: String,
}
impl Probe {
    fn start(helper: &Path, uid: &str, observer: &str) -> io::Result<Self> {
        let child = Command::new(helper)
            .args([uid, observer])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?;
        let mut probe = Self {
            child,
            observer: observer.into(),
        };
        let (input, output) = probe.pipes()?;
        rustix::io::ioctl_fionbio(input, true)?;
        rustix::io::ioctl_fionbio(output, true)?;
        Ok(probe)
    }

    fn pipes(&mut self) -> io::Result<(&mut ChildStdin, &mut ChildStdout)> {
        self.child
            .stdin
            .as_mut()
            .zip(self.child.stdout.as_mut())
            .ok_or_else(|| invalid("missing snapshot pipes"))
    }

    fn query(
        &mut self,
        target: &str,
        stop: Option<&AtomicBool>,
        deadline: Instant,
    ) -> io::Result<String> {
        use std::io::Write;
        check_query(stop, deadline)?;
        let (input, output) = self.pipes()?;
        input.write_all(format!("{target}\n").as_bytes())?;
        let mut output = BufReader::with_capacity(96, output).take(96);
        let mut line = Vec::new();
        loop {
            check_query(stop, deadline)?;
            match output.read_until(b'\n', &mut line) {
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                    std::thread::sleep(POLL_INTERVAL);
                }
                Err(error) => return Err(error),
                Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
                Ok(_) if line.ends_with(b"\n") => {
                    return String::from_utf8(line)
                        .map_err(|_| invalid("invalid cgroup snapshot response"));
                }
                Ok(_) => return Err(invalid("truncated cgroup snapshot response")),
            }
        }
    }

    fn parse(line: &str) -> io::Result<(CgroupHierarchy, u64, u32)> {
        match line.strip_suffix('\n') {
            Some("capacity exceeded") => Err(invalid("Pod snapshot exceeds 64 direct children")),
            Some("target unavailable") => Err(pending("container cgroup not visible yet")),
            Some("unsupported layout") => {
                Err(invalid("unsupported or incomplete Pod cgroup topology"))
            }
            Some(record) => {
                let malformed = || invalid("invalid cgroup snapshot response");
                let mut fields = record.split(' ');
                let hierarchy = match fields.next() {
                    Some("v1_memory") => CgroupHierarchy::MemoryV1,
                    Some("v2_unified") => CgroupHierarchy::UnifiedV2,
                    _ => return Err(malformed()),
                };
                let id = fields
                    .next()
                    .and_then(|s| s.parse::<u64>().ok())
                    .filter(|id| *id > 1)
                    .ok_or_else(malformed)?;
                let level = fields
                    .next()
                    .and_then(|s| s.parse::<u32>().ok())
                    .filter(|level| (1..4096).contains(level))
                    .ok_or_else(malformed)?;
                if fields.next().is_some() {
                    return Err(malformed());
                }
                Ok((hierarchy, id, level))
            }
            None => Err(invalid("truncated cgroup snapshot response")),
        }
    }
}
impl Drop for Probe {
    fn drop(&mut self) {
        // EOF lets the helper destroy its link. A wedged helper must not
        // prevent the owning Scope from joining its worker.
        drop(self.child.stdin.take());
        drop(self.child.stdout.take());
        let deadline = Instant::now() + Duration::from_millis(100);
        while Instant::now() < deadline {
            match self.child.try_wait() {
                Ok(Some(_)) => return,
                Ok(None) => std::thread::sleep(POLL_INTERVAL),
                Err(_) => break,
            }
        }
        if let Err(error) = self.child.kill() {
            tracing::warn!(%error, "cannot terminate cgroup snapshot helper");
        }
        if let Err(error) = self.child.wait() {
            tracing::warn!(%error, "cannot reap cgroup snapshot helper");
        }
    }
}

#[cfg(test)]
mod tests;
