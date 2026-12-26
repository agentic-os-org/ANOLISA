//! Resolve or start one same-user AW service without coupling its life to an Agent.

mod files;
mod process;
#[cfg(test)]
mod tests;

use crate::{rejected, Client, Result};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    ffi::OsString,
    fs, io,
    os::unix::fs::{FileTypeExt, MetadataExt},
    path::{Path, PathBuf},
    process::Child,
    sync::atomic::{AtomicBool, Ordering},
    time::{Duration, Instant},
};

/// Time allowed for an unready child to exit after SIGTERM.
pub const TERMINATION_GRACE: Duration = Duration::from_secs(2);

/// Validated service locations and the exact configuration revision they select.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ServicePaths {
    /// Private directory containing the service socket, journal and startup files.
    pub state_dir: PathBuf,
    /// Fixed `aw.sock` endpoint supported by the local service contract.
    pub socket: PathBuf,
    /// SHA-256 of the original bytes, including whitespace.
    pub config_revision: String,
    namespace: Option<PathBuf>,
    on_demand: bool,
}

impl ServicePaths {
    /// Whether the configuration permits starting a missing service.
    pub fn on_demand(&self) -> bool {
        self.on_demand
    }

    /// Socket path to give to Agent-side SDK and Hook clients.
    pub fn semantic_socket(&self) -> PathBuf {
        aw_config::service_paths::semantic_socket(&self.socket)
    }
}

/// A service whose protocol, generation and full configuration revision were checked.
///
/// Dropping this value never stops the daemon. Retain it until the launcher exits
/// so an already-exited child can be reaped; long-lived callers should explicitly
/// stop and [`Self::reap_started`] services they choose to retire.
pub struct EnsuredService {
    /// Reusable client pinned to the verified service generation.
    pub client: Client,
    /// Locations used by status, stop and audit tools.
    pub paths: ServicePaths,
    /// Whether this invocation created the daemon process.
    pub started: bool,
    /// PID confirmed by both the live service and, when started, the owned child.
    pub pid: u32,
    child: Option<Child>,
}

impl EnsuredService {
    /// Reap this invocation's child after separately requesting service shutdown.
    ///
    /// Does not signal a process. Reused external services have no child to reap.
    ///
    /// # Errors
    /// Reports a wait failure or a child still running at the supplied deadline.
    pub fn reap_started(&mut self, deadline: Instant) -> Result<()> {
        if let Some(child) = &mut self.child {
            process::wait(child, deadline)?;
            self.child = None;
        }
        Ok(())
    }
}

impl Drop for EnsuredService {
    fn drop(&mut self) {
        if let Some(child) = &mut self.child {
            let _ = child.try_wait();
        }
    }
}

/// Return the lowercase SHA-256 revision of the original configuration bytes.
#[must_use]
pub fn config_revision(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

/// Resolve desired service locations without creating files or starting processes.
///
/// `runtime_dir` is the caller's `XDG_RUNTIME_DIR`; `None` selects `/tmp/aw-UID`.
/// An explicitly supplied runtime directory must already be private and owned by
/// the current user. Auto names use 24 hexadecimal revision characters to fit a
/// Unix socket path; adoption still compares all 64 revision characters.
/// An explicit endpoint must be `aw.sock`; when state is `auto`, its parent selects
/// the state directory. Two explicit paths must refer to that same endpoint.
///
/// # Errors
/// Rejects invalid configuration, nonabsolute or overlong paths and unsafe runtime
/// directories. An existing state directory is checked later, before connection.
pub fn resolve(bytes: &[u8], runtime_dir: Option<&Path>) -> Result<ServicePaths> {
    let configuration = aw_config::Validator::new()?.parse(bytes)?;
    resolve_paths(&configuration, config_revision(bytes), runtime_dir)
}

/// Resolve a deployment endpoint from the exact candidate used for its descriptor.
///
/// # Errors
/// Rejects invalid service paths and unsafe runtime directories.
pub fn resolve_candidate(
    candidate: &aw_core::admission::PolicyCandidate,
    runtime_dir: Option<&Path>,
) -> Result<ServicePaths> {
    resolve_paths(
        candidate.configuration(),
        candidate.revision().into(),
        runtime_dir,
    )
}

fn resolve_paths(
    configuration: &aw_config::Configuration,
    revision: String,
    runtime_dir: Option<&Path>,
) -> Result<ServicePaths> {
    let daemon = &configuration.as_value()["spec"]["daemon"];
    let field = |name: &str| {
        daemon[name]
            .as_str()
            .ok_or_else(|| rejected("daemon_path_invalid"))
    };
    let state = field("state_dir")?;
    let endpoint = field("endpoint")?;
    let (state_dir, namespace) = match (state, endpoint) {
        ("auto", "auto") => {
            let namespace = match runtime_dir {
                Some(directory) => {
                    absolute(directory)?;
                    files::check_private_directory(directory)?;
                    directory.join("aw")
                }
                None => PathBuf::from(format!("/tmp/aw-{}", files::uid())),
            };
            (namespace.join(&revision[..24]), Some(namespace))
        }
        (state, _) => (PathBuf::from(state), None),
    };
    let (state_dir, socket) = aw_config::service_paths::resolve(&state_dir, Path::new(endpoint))
        .map_err(|error| rejected(&error.to_string()))?;
    Ok(ServicePaths {
        state_dir,
        socket,
        config_revision: revision,
        namespace,
        on_demand: field("startup")? == "on_demand",
    })
}

/// Keep a stopped service from restarting while its connection record is moved.
///
/// Hold the returned guard through publication of the replacement identity.
/// A removed state directory or missing lock file yields no guard.
///
/// # Errors
/// Rejects an occupied or unsafe lock and any endpoint present after locking.
pub fn lock_stopped_service(socket: &Path) -> Result<Option<aw_exec::PackageLock>> {
    let state = socket
        .parent()
        .ok_or_else(|| rejected("missing_service_directory"))?;
    let guard = match crate::endpoint::recovery::lock_existing(state) {
        Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
            return Err(rejected("recorded_service_busy"));
        }
        result => result?,
    };
    match fs::symlink_metadata(socket) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(guard),
        Err(error) => Err(error.into()),
        Ok(_) => Err(rejected("recorded_service_busy")),
    }
}

/// Reuse an exact matching daemon or start the configured on-demand service.
///
/// Startup is serialized with a private per-state lock. Configuration is copied
/// from these bytes into a private immutable snapshot before spawning `aw service serve`.
/// The child reclaims private, unoccupied endpoints from a previous service. It
/// has a separate session, null stdin/stdout and a private stderr log; it survives
/// Agent and launcher exit. External mode never creates files or starts a process.
///
/// # Errors
/// Rejects unsafe paths, mismatched revisions, unavailable external services,
/// unowned stale sockets, failed child startup and the shared startup deadline.
/// Failed startup terminates and reaps only the process started by this call.
pub fn ensure_service(
    bytes: &[u8],
    executable: &Path,
    deadline: Instant,
) -> Result<EnsuredService> {
    ensure_service_cancellable(bytes, executable, deadline, &AtomicBool::new(false))
}

/// Like [`ensure_service`], but allow cancellation while waiting to launch.
/// Once spawned, the child follows the usual startup and ownership rules.
///
/// # Errors
/// Returns the same errors as [`ensure_service`], or an interrupted I/O error
/// if cancellation is observed before spawning the child.
pub fn ensure_service_cancellable(
    bytes: &[u8],
    executable: &Path,
    deadline: Instant,
    cancelled: &AtomicBool,
) -> Result<EnsuredService> {
    check_cancelled(cancelled)?;
    let runtime = std::env::var_os("XDG_RUNTIME_DIR").filter(|value| !value.is_empty());
    let paths = resolve(bytes, runtime.as_deref().map(Path::new))?;
    process::remaining(deadline)?;
    if !paths.on_demand {
        let (client, pid) = probe_service(&paths, deadline)?;
        return Ok(reused(paths, client, pid));
    }
    if let Some(namespace) = &paths.namespace {
        files::private_directory(namespace)?;
    }
    files::check_parent(&paths.state_dir)?;
    files::private_directory(&paths.state_dir)?;
    let _lock = files::lock(&paths.state_dir, deadline, cancelled)?;
    check_cancelled(cancelled)?;
    match fs::symlink_metadata(&paths.socket) {
        Ok(_) => match connect(&paths, deadline) {
            Ok((client, pid)) => return Ok(reused(paths, client, pid)),
            Err(crate::Error::Io(error)) if error.kind() == io::ErrorKind::ConnectionRefused => {
                if !crate::endpoint::recovery::restartable(
                    &paths.state_dir,
                    &paths.socket,
                    deadline,
                )? {
                    return Err(error.into());
                }
            }
            Err(error) => return Err(error),
        },
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error.into()),
    }
    absolute(executable)?;
    let snapshot = files::snapshot(&paths, bytes)?;
    let (client, pid, child) = process::start(executable, &paths, &snapshot, deadline, cancelled)?;
    Ok(EnsuredService {
        client,
        paths,
        started: true,
        pid,
        child: Some(child),
    })
}

fn check_cancelled(cancelled: &AtomicBool) -> Result<()> {
    if cancelled.load(Ordering::Acquire) {
        return Err(io::Error::new(io::ErrorKind::Interrupted, "service startup cancelled").into());
    }
    Ok(())
}

/// Verify an existing service without creating files or starting a process.
///
/// # Errors
/// Rejects unsafe paths, an unavailable service, or a status that does not
/// match the requested deployment.
pub fn probe_service(paths: &ServicePaths, deadline: Instant) -> Result<(Client, u32)> {
    if paths.on_demand {
        if let Some(namespace) = &paths.namespace {
            files::check_private_directory(namespace)?;
        }
    }
    files::check_parent(&paths.state_dir)?;
    files::check_private_directory(&paths.state_dir)?;
    let _lock = if paths.on_demand {
        files::lock_existing(&paths.state_dir, deadline)?
    } else {
        None
    };
    connect(paths, deadline)
}

fn reused(paths: ServicePaths, client: Client, pid: u32) -> EnsuredService {
    EnsuredService {
        client,
        paths,
        started: false,
        pid,
        child: None,
    }
}

fn connect(paths: &ServicePaths, deadline: Instant) -> Result<(Client, u32)> {
    let metadata = fs::symlink_metadata(&paths.socket)?;
    if !metadata.file_type().is_socket()
        || metadata.uid() != files::uid()
        || metadata.mode() & 0o7777 != 0o600
    {
        return Err(rejected("unsafe_service_socket"));
    }
    let (client, status) = Client::connect_with_status(&paths.socket, deadline)?;
    if client.identity().config_revision != paths.config_revision {
        return Err(rejected("service_revision_mismatch"));
    }
    if status["semantic_endpoint"] != "io.sock" {
        return Err(rejected("service_semantic_endpoint_unavailable"));
    }
    let pid = status
        .get("pid")
        .and_then(Value::as_u64)
        .and_then(|pid| u32::try_from(pid).ok())
        .filter(|pid| *pid != 0)
        .ok_or_else(|| rejected("invalid_service_pid"))?;
    if status["audit_healthy"] != true {
        return Err(rejected("service_audit_unavailable"));
    }
    Ok((client, pid))
}

fn absolute(path: &Path) -> Result<()> {
    aw_config::service_paths::absolute(path).map_err(|error| rejected(&error.to_string()))
}

/// Literal `aw service serve` arguments; no shell expansion or original config path is used.
fn arguments(paths: &ServicePaths, snapshot: &Path) -> [OsString; 7] {
    [
        "service".into(),
        "serve".into(),
        "--config".into(),
        snapshot.into(),
        "--state-dir".into(),
        paths.state_dir.clone().into(),
        "--detach-on-ready".into(),
    ]
}
