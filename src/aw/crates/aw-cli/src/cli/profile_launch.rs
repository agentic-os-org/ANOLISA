//! Prepare SDK profile startup for managed and application-owned processes.

use super::{readiness, run, Exit, Result};
use aw_adapter::Readiness;
use aw_contracts::{
    deployment::{Availability, DeploymentDescriptor},
    instrumentation::Runtime,
};
use aw_core::admission::{AdmissionInput, PolicyCandidate};
use aw_exec::{CommandSpec, PackageLeases};
use aw_service::launch_service::{self, EnsuredService, ServicePaths};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, HashSet},
    ffi::OsString,
    fs::OpenOptions,
    io::Write,
    os::unix::{ffi::OsStrExt, fs::OpenOptionsExt, process::ExitStatusExt},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::atomic::AtomicBool,
    time::{Duration, Instant},
};

mod helper;

const BOOTSTRAP: &str = "AW_PROFILE_BOOTSTRAP";
const PRELOAD: &str = r#"--import="@anolisa/aw-sdk/profile-preload""#;
const STARTUP_TIMEOUT: Duration = Duration::from_secs(15);

pub(crate) struct Deployment {
    pub(crate) descriptor: DeploymentDescriptor,
    candidate: PolicyCandidate,
}

pub(crate) fn compile(input: AdmissionInput, availability: Availability) -> Result<Deployment> {
    let source = input
        .profiles()
        .source()
        .ok_or("missing instrumentation profiles")?;
    let capabilities = aw_adapter::deployment::sdk_capabilities(source)?;
    let candidate = input.preflight(capabilities)?;
    let descriptor = compile_for_service(&candidate, availability)?;
    Ok(Deployment {
        descriptor,
        candidate,
    })
}

pub(crate) fn compile_for_service(
    candidate: &PolicyCandidate,
    availability: Availability,
) -> Result<DeploymentDescriptor> {
    let paths = service_paths(candidate)?;
    Ok(aw_core::descriptor::from_candidate(
        candidate,
        availability,
        Default::default(),
        Some(&paths.socket),
    )?)
}

fn service_paths(candidate: &PolicyCandidate) -> Result<ServicePaths> {
    let runtime = std::env::var_os("XDG_RUNTIME_DIR").filter(|value| !value.is_empty());
    Ok(launch_service::resolve_candidate(
        candidate,
        runtime.as_deref().map(Path::new),
    )?)
}

const SERVICE_READY: &str = "ready\n";
const SERVICE_REJECTED: &str = "rejected: ";

#[derive(Debug)]
pub(super) struct CleanupUnconfirmed(pub(super) String);

impl std::fmt::Display for CleanupUnconfirmed {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for CleanupUnconfirmed {}

pub(crate) fn ensure_service(
    executable: &Path,
    config: &Path,
    snapshot: &Path,
    revision: &str,
    deadline_ns: u64,
) -> Result<Exit> {
    // Leave the helper time to terminate and reap its unready child, then reply.
    let deadline = aw_service::deadline::decode(deadline_ns)?
        - launch_service::TERMINATION_GRACE
        - Duration::from_secs(1);
    let bytes = super::read_file(snapshot, aw_config::MAX_DOCUMENT_BYTES)?;
    if launch_service::config_revision(&bytes) != revision {
        return Err("profile configuration changed before service startup".into());
    }
    // Only the helper and its service need to wait for their own children.
    // SAFETY: SIG_DFL is a valid disposition and installs no callback.
    if unsafe { libc::signal(libc::SIGCHLD, libc::SIG_DFL) } == libc::SIG_ERR {
        return Err(std::io::Error::last_os_error().into());
    }
    if let Err(error) = super::connection::launch(config, &bytes, executable, false, deadline) {
        // Only a completed service rejection confirms that no new child was
        // left behind. I/O errors can also come from cleanup or record.save.
        if matches!(error.downcast_ref(), Some(aw_service::Error::Rejected(_))) {
            writeln!(std::io::stdout(), "{SERVICE_REJECTED}{error}")?;
            return Ok(Exit::Code(1));
        }
        return Err(error);
    }
    std::io::stdout().write_all(SERVICE_READY.as_bytes())?;
    Ok(Exit::Code(0))
}

fn start_service_helper(
    executable: &Path,
    config: &Path,
    snapshot: &Path,
    revision: &str,
    deadline: Instant,
) -> Result<()> {
    // Keep the caller's SIGCHLD disposition for its existing children. If the
    // kernel auto-reaps the helper, only its explicit reply confirms startup.
    let (reader, writer) = std::io::pipe()?;
    let helper = Command::new(executable)
        .args(["instance", "ensure-service"])
        .arg(config)
        .arg(snapshot)
        .arg(revision)
        .arg(aw_service::deadline::encode(deadline)?.to_string())
        .stdin(Stdio::null())
        .stdout(writer.try_clone()?)
        .stderr(writer)
        .spawn()?;
    helper::confirm(helper, reader, deadline)
}

fn current_process_is_reaper() -> Result<bool> {
    if std::process::id() == 1 {
        return Ok(true);
    }
    let mut subreaper: libc::c_int = 0;
    // SAFETY: the kernel writes one integer to this live local variable.
    if unsafe { libc::prctl(libc::PR_GET_CHILD_SUBREAPER, &mut subreaper, 0, 0, 0) } == -1 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(subreaper != 0)
}

struct ProcessStat {
    parent: u32,
    start: u64,
}

fn process_stat(pid: u32) -> Result<Option<ProcessStat>> {
    let bytes = match std::fs::read(format!("/proc/{pid}/stat")) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error.into()),
    };
    // The command name can contain spaces, parentheses and non-UTF-8 bytes.
    let stat = String::from_utf8_lossy(&bytes);
    let mut fields = stat
        .rsplit_once(')')
        .ok_or("invalid process stat for AW service ancestry")?
        .1
        .split_ascii_whitespace();
    // After comm, ppid and starttime are at indices 1 and 19.
    let parent = fields.nth(1).ok_or("missing parent PID")?.parse()?;
    let start = fields
        .nth(17)
        .ok_or("missing process start time")?
        .parse()?;
    Ok(Some(ProcessStat { parent, start }))
}

fn check_service_ancestry(pid: u32) -> Result<()> {
    const OWNED: &str = "the application cannot own the AW service process";
    let current = std::process::id();
    let proc_pid = std::fs::read_link("/proc/self").map_err(|error| {
        format!("cannot verify AW service process ancestry: /proc/self: {error}")
    })?;
    if proc_pid != Path::new(&current.to_string()) {
        return Err("cannot verify AW service process ancestry: \
            /proc does not match the current PID namespace"
            .into());
    }
    if current == 1 || pid == current {
        return Err(OWNED.into());
    }
    let service = || -> Result<ProcessStat> {
        process_stat(pid)?
            .ok_or_else(|| "AW service process is not in the current PID namespace".into())
    };
    let mut child = service()?;
    let start = child.start;
    // An intermediate parent can exit while we walk. Retry from the same
    // service if a parent disappears or its PID now identifies a newer task.
    for _ in 0..8 {
        let mut ancestors = HashSet::new();
        while child.parent != 0 {
            if child.parent == current {
                return Err(OWNED.into());
            }
            if ancestors.len() == 256 || !ancestors.insert(child.parent) {
                return Err(
                    "cannot verify AW service process ancestry: invalid parent chain".into(),
                );
            }
            let Some(parent) = process_stat(child.parent)? else {
                break;
            };
            if parent.start > child.start {
                break;
            }
            child = parent;
        }
        let latest = service()?;
        if latest.start != start {
            return Err("AW service process changed during ancestry check".into());
        }
        if latest.parent == current {
            return Err(OWNED.into());
        }
        if child.parent == 0 && (latest.parent == 0 || ancestors.contains(&latest.parent)) {
            return Ok(());
        }
        child = latest;
    }
    Err("cannot verify AW service process ancestry: parent chain changed".into())
}

pub(super) enum Startup<'a> {
    Cooperative,
    Direct,
    Managed(&'a Readiness),
}

impl Deployment {
    fn service(&self, configuration: &Path, bytes: &[u8]) -> Result<EnsuredService> {
        let service = super::connection::launch(
            configuration,
            bytes,
            &std::env::current_exe()?,
            false,
            Instant::now() + Duration::from_secs(30),
        )?;
        if service.paths.semantic_socket() != Path::new(self.descriptor.endpoint()) {
            return Err("selected service differs from the profile endpoint".into());
        }
        Ok(service)
    }

    pub(super) fn direct_service(
        &self,
        executable: &Path,
        config: &Path,
        bytes: &[u8],
        snapshot: &Path,
    ) -> Result<()> {
        let paths = service_paths(&self.candidate)?;
        if paths.semantic_socket() != Path::new(self.descriptor.endpoint()) {
            return Err("selected service differs from the profile endpoint".into());
        }
        let probe = || -> Result<u32> {
            let deadline = Instant::now() + Duration::from_secs(5);
            let _record = super::connection::lock_recorded(config, &paths, deadline)?;
            let (_, pid) = launch_service::probe_service(&paths, deadline)?;
            Ok(pid)
        };
        // A helper's orphan would return to us if we were the nearest reaper.
        let pid = if current_process_is_reaper()? {
            probe().map_err(|error| -> Box<dyn std::error::Error> {
                if paths.on_demand() {
                    format!(
                        "on-demand AW service requires an ancestor reaper; \
                         start aw service serve separately or run under an init process ({error})"
                    )
                    .into()
                } else {
                    error
                }
            })?
        } else if let Some(pid) = super::connection::reuse_service(
            config,
            bytes,
            &paths,
            Instant::now() + Duration::from_secs(30),
        )? {
            pid
        } else {
            let deadline = Instant::now() + Duration::from_secs(30);
            match start_service_helper(
                executable,
                config,
                snapshot,
                &paths.config_revision,
                deadline,
            ) {
                Ok(()) => probe()?,
                Err(error) if error.is::<CleanupUnconfirmed>() && Instant::now() < deadline => {
                    // The service may have detached before the helper lost its
                    // reply. Apply the same identity and record checks as reuse.
                    let until = deadline.min(Instant::now() + Duration::from_secs(5));
                    match super::connection::reuse_service(config, bytes, &paths, until) {
                        Ok(Some(pid)) if check_service_ancestry(pid).is_ok() => return Ok(()),
                        _ => return Err(error),
                    }
                }
                Err(error) => return Err(error),
            }
        };
        check_service_ancestry(pid)
    }

    pub(super) fn files(
        &self,
        config: &[u8],
        startup: Startup<'_>,
        mut write: impl FnMut(&'static str, &[u8]) -> Result<PathBuf>,
    ) -> Result<(Runtime, Vec<PathBuf>)> {
        let descriptor = &self.descriptor;
        let binding = descriptor
            .instrumentation_profiles()
            .ok_or("missing instrumentation binding")?;
        let mut files = vec![
            write("configuration.yaml", config)?,
            write("deployment.json", &serde_json::to_vec(descriptor)?)?,
        ];
        // Payloads are bounded independently by the profile contract and verified
        // against the descriptor before either preload installs any wrappers.
        let mut bootstrap = json!({
            "configFile": files[0],
            "descriptorFile": files[1],
            "profiles": self.candidate.profiles().documents(),
            "cooperative": matches!(startup, Startup::Cooperative),
        });
        if matches!(startup, Startup::Direct) {
            // Both preloads check the service requirement before loading the descriptor.
            bootstrap["availability"] = json!(descriptor.availability());
        }
        if let Startup::Managed(ready) = startup {
            bootstrap["ready"] =
                json!({"path": ready.path, "token": ready.token, "hooks": ready.hooks});
        }
        let encoded = serde_json::to_vec(&bootstrap)?;
        if encoded.len() > 1024 * 1024 {
            return Err("instrumentation bootstrap exceeds 1 MiB".into());
        }
        if binding.runtime == Runtime::Python {
            files.push(write(
                "sitecustomize.py",
                aw_adapter::deployment::PYTHON_PROFILE_STARTUP,
            )?);
        }
        files.push(write("profile-bootstrap.json", &encoded)?);
        Ok((binding.runtime, files))
    }
}

// Direct exec has no launcher left to check readiness. Accept a plain env
// prefix, but do not guess how a wrapper rewrites argv or the preload environment.
fn direct_python_args(command: &CommandSpec) -> Result<&[OsString]> {
    let unsupported = "Python profile startup requires python, python3, or python3.X \
                       directly or immediately after env";
    let (program, args) = if command.program.ends_with("env") {
        let (python, args) = command.args.split_first().ok_or(unsupported)?;
        if python.as_bytes().starts_with(b"-") || python.as_bytes().contains(&b'=') {
            return Err(unsupported.into());
        }
        (Path::new(python), args)
    } else {
        (command.program.as_path(), command.args.as_slice())
    };
    let name = program
        .file_name()
        .and_then(|s| s.to_str())
        .ok_or(unsupported)?;
    let versioned = name
        .strip_prefix("python3.")
        .is_some_and(|minor| !minor.is_empty() && minor.bytes().all(|b| b.is_ascii_digit()));
    if matches!(name, "python" | "python3") || versioned {
        Ok(args)
    } else {
        Err(unsupported.into())
    }
}

// Reject modes that bypass sitecustomize, but leave application arguments untouched.
pub(super) fn check_direct_preload(runtime: Runtime, command: &CommandSpec) -> Result<()> {
    if runtime != Runtime::Python {
        return Ok(());
    }
    let mut args = direct_python_args(command)?.iter();
    while let Some(arg) = args.next() {
        let bytes = arg.as_bytes();
        if matches!(bytes, b"-" | b"--") || !bytes.starts_with(b"-") {
            break;
        }
        if bytes.starts_with(b"--") {
            if bytes == b"--check-hash-based-pycs" {
                args.next();
            } else if matches!(bytes, b"--help" | b"--version") || bytes.starts_with(b"--help-") {
                break;
            }
            continue;
        }
        for (index, flag) in bytes.iter().enumerate().skip(1) {
            match flag {
                b'I' | b'E' | b'S' => {
                    return Err(
                        "Python interpreter flags -I, -E, and -S disable AW profile preload".into(),
                    );
                }
                b'c' | b'm' => return Ok(()),
                b'W' | b'X' => {
                    // The value consumes the rest of this cluster or the next argument.
                    if index + 1 == bytes.len() {
                        args.next();
                    }
                    break;
                }
                _ => {}
            }
        }
    }
    Ok(())
}

pub(super) fn environment(
    runtime: Runtime,
    bootstrap: &Path,
    inherited: &BTreeMap<OsString, OsString>,
) -> Result<BTreeMap<OsString, OsString>> {
    let mut env = BTreeMap::from([(BOOTSTRAP.into(), bootstrap.as_os_str().into())]);
    match runtime {
        Runtime::Python => {
            let path = bootstrap
                .parent()
                .ok_or("missing profile bootstrap directory")?;
            let mut paths = vec![path.to_path_buf()];
            if let Some(value) = inherited
                .get(&OsString::from("PYTHONPATH"))
                .filter(|value| !value.is_empty())
            {
                paths.extend(std::env::split_paths(value));
            }
            env.insert("PYTHONPATH".into(), std::env::join_paths(paths)?);
        }
        Runtime::Js => {
            let mut options = inherited
                .get(&OsString::from("NODE_OPTIONS"))
                .cloned()
                .unwrap_or_default();
            if !options.is_empty() {
                options.push(" ");
            }
            options.push(PRELOAD);
            env.insert("NODE_OPTIONS".into(), options);
        }
    }
    Ok(env)
}

pub(super) fn launch(
    args: &super::Arguments,
    bytes: &[u8],
    input: AdmissionInput,
    mut command: CommandSpec,
    shutdown_grace: Duration,
) -> Result<Exit> {
    args.check(&["--config", "--agent", "--binding"], true)?;
    let deployment = compile(input, Availability::Required)?;
    let descriptor = &deployment.descriptor;
    let configuration = Path::new(args.required("--config")?);
    let service = deployment.service(configuration, bytes);
    if let Some(exit) = run::interrupted() {
        return Ok(exit);
    }
    let service = service?;
    let artifacts = run::Artifacts::create(&service.paths.state_dir)?;
    let dir = artifacts.0.canonicalize()?;
    let ready = Readiness {
        path: dir.join("profile-ready.json"),
        token: std::fs::read_to_string("/proc/sys/kernel/random/uuid")?
            .trim()
            .into(),
        adapter: descriptor.profile().adapter.clone(),
        hooks: descriptor
            .instrumentation_profiles()
            .map_or(0, |binding| binding.events.len()),
        timeout: STARTUP_TIMEOUT,
    };
    let (runtime, files) = deployment.files(bytes, Startup::Managed(&ready), |name, bytes| {
        let path = dir.join(name);
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o400)
            .open(&path)?;
        file.write_all(bytes)?;
        Ok(path)
    })?;
    let bootstrap = files.last().ok_or("missing profile bootstrap")?;
    command
        .environment
        .extend(environment(runtime, bootstrap, &command.environment)?);
    let _leases = PackageLeases::acquire([&mut command])?;
    let failed = AtomicBool::new(false);
    let cleanup = Readiness {
        path: ready.path.with_extension("closed"),
        token: ready.token.clone(),
        adapter: ready.adapter.clone(),
        hooks: ready.hooks,
        timeout: ready.timeout,
    };
    let mut child_pid = None;
    let status = readiness::run(
        &command,
        &run::SIGNAL,
        &failed,
        shutdown_grace,
        false,
        Some(ready),
        |pid| {
            child_pid = Some(pid);
            !run::CANCELLED.load(std::sync::atomic::Ordering::Acquire)
        },
    )?;
    // aw-exec has reclaimed the entire process group before the files are removed.
    // Explicit process.exit, signals and forced cleanup may bypass SDK exit hooks.
    let confirmed = child_pid.is_some_and(|pid| {
        readiness::matching_receipt(&cleanup, &cleanup.path, pid).is_ok_and(|value| value.is_some())
    });
    if !confirmed {
        return Err("source_cleanup_unconfirmed".into());
    }
    artifacts.cleanup()?;
    Ok(match status.code() {
        Some(code) => Exit::Code(code),
        None => Exit::Signal(status.signal().ok_or("Agent exit has no status")?),
    })
}

pub(super) fn guidance(runtime: Runtime, files: Vec<PathBuf>) -> Result<Value> {
    let bootstrap = files.last().ok_or("missing profile bootstrap")?;
    let environment = environment(runtime, bootstrap, &std::env::vars_os().collect())?;
    let environment = environment
        .into_iter()
        .map(|(key, value)| {
            Ok((
                key.to_string_lossy().into_owned(),
                value
                    .into_string()
                    .map_err(|_| "bootstrap environment must be UTF-8")?,
            ))
        })
        .collect::<Result<BTreeMap<_, _>>>()?;
    Ok(json!({"environment":environment, "files":files}))
}

#[cfg(test)]
mod tests;
