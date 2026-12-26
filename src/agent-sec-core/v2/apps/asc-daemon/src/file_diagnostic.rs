//! Optional read-only socket for process file denials, independent of management.

use asc_agentsight_client::{
    AgentSightClient, AgentSightTransport, DEFAULT_AGENTSIGHT_BASE_URL, DEFAULT_AGENTSIGHT_ROUTE,
    DEFAULT_ENFORCER_SOCKET, FileDenial, ProcessFileQuery, ProcessIdentityResolver,
};
use asc_daemon_core::query::ViolationQuery;
use asc_daemon_service::ShutdownToken;
use asc_policy_repository_sqlite::SqlitePolicyRepository;
use rustix::time::{ClockId, clock_gettime};
use std::fs;
use std::io;
use std::os::unix::fs::{FileExt as _, MetadataExt as _, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{UnixListener, UnixStream};
use tokio::task::JoinHandle;

const BUDGET: Duration = Duration::from_millis(250);

#[cfg(test)]
mod tests;

/// This opt-in endpoint exposes summaries to all socket users. Management
/// authorization stays on its own socket. Failure never gates enforcement.
#[must_use]
pub(super) fn start(
    db: Arc<SqlitePolicyRepository>,
    management: &Path,
    shutdown: ShutdownToken,
) -> Option<JoinHandle<()>> {
    let directory = PathBuf::from(std::env::var_os("AGENT_SEC_PROCESS_DIAGNOSTIC_DIR")?);
    let public_file = std::env::var("AGENT_SEC_DIAGNOSTIC_PUBLIC_FILE").ok();
    let socket = std::env::var_os("AGENTSIGHT_ENFORCER_SOCKET")
        .map_or_else(|| PathBuf::from(DEFAULT_ENFORCER_SOCKET), PathBuf::from);
    let listener = bind(&directory, management, &socket)
        .map_err(|error| {
            tracing::warn!(%error, "file diagnostic socket unavailable");
        })
        .ok()?;
    Some(tokio::spawn(serve(
        listener,
        shutdown,
        move |request, deadline| {
            let client =
                AgentSightClient::new_local_diagnostics(DEFAULT_AGENTSIGHT_BASE_URL).ok()?;
            lookup_process(
                &db,
                &client,
                &socket,
                &request,
                public_file.as_deref(),
                deadline,
            )
        },
    )))
}

fn lookup_process<T: AgentSightTransport, R: ProcessIdentityResolver>(
    db: &SqlitePolicyRepository,
    client: &AgentSightClient<T, R>,
    enforcer: &Path,
    request: &ViolationQuery,
    public_file: Option<&str>,
    deadline: Instant,
) -> Option<Vec<FileDenial>> {
    let agent = client.current_process(request.pid)?;
    let lineage = client.process_lineage(&agent)?;
    let candidates = db.process_diagnostic_candidates(&lineage).ok()?;
    if candidates.is_empty() || Instant::now() >= deadline {
        return None;
    }
    let deployments = candidates.iter().flat_map(|snapshot| {
        snapshot
            .deployments
            .iter()
            .filter(|d| d.target.route == DEFAULT_AGENTSIGHT_ROUTE)
            .map(|d| (&snapshot.binding.spec, &d.target, d.revision))
    });
    // The query uses CLOCK_MONOTONIC. Normalized ViolationEvent uses
    // Unix epoch nanoseconds. Freeze the conversion before polling.
    let mono = monotonic_ns()?;
    let real = Duration::try_from(clock_gettime(ClockId::Realtime)).ok()?;
    let offset = u64::try_from(real.as_nanos()).ok()?.checked_sub(mono)?;
    let window =
        request.window.start().checked_add(offset)?..=request.window.end().checked_add(offset)?;
    let query = ProcessFileQuery {
        lineage: &lineage,
        window,
        limit: ViolationQuery::LIMIT,
        enforcer,
        deadline,
        public_file,
    };
    let hits = client.process_file_denials(&query, deployments)?;
    (db.process_diagnostic_candidates(&lineage).ok()? == candidates
        && client.process_lineage(&agent)? == lineage
        && Instant::now() < deadline)
        .then_some(hits)
}

struct Endpoint {
    listener: UnixListener,
    path: PathBuf,
}

impl Drop for Endpoint {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

fn bind(directory: &Path, management: &Path, enforcer: &Path) -> io::Result<Endpoint> {
    let path = directory.join("file-denial.sock");
    crate::runtime_path::RuntimeLease::socket_directory(&path).map_err(io::Error::other)?;
    if directory.canonicalize()? != directory
        || management.starts_with(directory)
        || enforcer.starts_with(directory)
        || fs::read_dir(directory)?.next().is_some()
    {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    let listener = UnixListener::bind(&path)?;
    let endpoint = Endpoint { listener, path };
    // Directory access controls who can read raw Sight reasons across UIDs.
    fs::set_permissions(&endpoint.path, fs::Permissions::from_mode(0o622))?;
    Ok(endpoint)
}

fn monotonic_ns() -> Option<u64> {
    monotonic_ns_from(Path::new("/proc"))
}

fn monotonic_ns_from(procfs: &Path) -> Option<u64> {
    // As in Sight, the leader, calling thread and both child time namespaces
    // must agree. Only kernels without time namespaces can omit the offset.
    let namespace = |name: &str| -> io::Result<Option<(u64, u64)>> {
        let path = procfs.join(name);
        match fs::symlink_metadata(&path) {
            Ok(_) => {
                let stat = fs::metadata(path)?;
                Ok(Some((stat.dev(), stat.ino())))
            }
            Err(err) if err.kind() == io::ErrorKind::NotFound => {
                fs::read_dir(path.parent().ok_or(io::ErrorKind::InvalidInput)?)?;
                Ok(None)
            }
            Err(err) => Err(err),
        }
    };
    let current = namespace("thread-self/ns/time").ok()?;
    for name in [
        "self/ns/time",
        "thread-self/ns/time_for_children",
        "self/ns/time_for_children",
    ] {
        if namespace(name).ok()? != current {
            return None;
        }
    }
    let path = procfs.join("self/timens_offsets");
    if current.is_some() {
        let offsets = fs::read_to_string(path).ok()?;
        let mut lines = offsets
            .lines()
            .map(str::split_whitespace)
            .filter(|line| line.clone().next() == Some("monotonic"));
        if !lines.next()?.eq(["monotonic", "0", "0"]) || lines.next().is_some() {
            return None;
        }
    } else if fs::symlink_metadata(path).err()?.kind() != io::ErrorKind::NotFound {
        return None;
    }
    let now = Duration::try_from(clock_gettime(ClockId::Monotonic)).ok()?;
    u64::try_from(now.as_nanos()).ok()
}

async fn request(stream: &mut UnixStream) -> Option<ViolationQuery> {
    let mut frame = Vec::new();
    BufReader::new(stream.take(513))
        .read_until(b'\n', &mut frame)
        .await
        .ok()?;
    ViolationQuery::parse(frame.strip_suffix(b"\n")?, monotonic_ns()?)
}

// An open procfs record stays bound to this process even if its PID is
// recycled within the same stat clock tick while the lookup is queued.
fn pinned_lookup(
    stat: &fs::File,
    lookup: impl FnOnce() -> Option<Vec<FileDenial>>,
) -> Option<Vec<FileDenial>> {
    let hits = lookup()?;
    stat.read_exact_at(&mut [0], 0).ok()?;
    Some(hits)
}

async fn serve(
    endpoint: Endpoint,
    shutdown: ShutdownToken,
    lookup: impl Fn(ViolationQuery, Instant) -> Option<Vec<FileDenial>> + Send + Sync + 'static,
) {
    let lookup = Arc::new(lookup);
    let run = async {
        while let Ok((mut stream, _)) = endpoint.listener.accept().await {
            let deadline = Instant::now() + BUDGET;
            let frame = tokio::time::timeout(Duration::from_millis(20), request(&mut stream)).await;
            if let Ok(Some(request)) = frame {
                let stat = fs::File::open(format!("/proc/{}/stat", request.pid));
                let query = lookup.clone();
                let mut job = tokio::task::spawn_blocking(move || {
                    pinned_lookup(&stat.ok()?, || query(request, deadline))
                });
                let delivered = tokio::time::timeout_at(deadline.into(), async {
                    let mut hits = (&mut job).await.ok().flatten().unwrap_or_default();
                    let truncated = hits.len() > ViolationQuery::LIMIT;
                    hits.truncate(ViolationQuery::LIMIT);
                    let mut summary = serde_json::json!({"violations": hits});
                    // A partial list cannot establish a unique match.
                    if truncated {
                        summary["truncated"] = serde_json::json!(true);
                    }
                    if Instant::now() < deadline
                        && let Ok(mut bytes) = serde_json::to_vec(&summary)
                    {
                        bytes.push(b'\n');
                        let _ = stream.write_all(&bytes).await;
                    }
                })
                .await;
                drop(stream);
                // Never queue additional blocking queries while one is stalled.
                if delivered.is_err() && !job.is_finished() {
                    let _ = job.await;
                }
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
    };
    tokio::select! {
        () = shutdown.cancelled() => {},
        () = run => tracing::warn!("private file diagnostic listener stopped"),
    }
}
