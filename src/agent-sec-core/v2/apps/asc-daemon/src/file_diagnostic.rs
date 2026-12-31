//! Opt-in process file denial lookup for the daemon RPC dispatcher.

use asc_agentsight_client::{
    AgentSightClient, AgentSightTransport, DEFAULT_AGENTSIGHT_BASE_URL, DEFAULT_AGENTSIGHT_ROUTE,
    DEFAULT_ENFORCER_SOCKET, FileDenial, ProcessFileQuery, ProcessIdentityResolver,
};
use asc_daemon_core::query::{QueryError, ViolationQuery};
use asc_policy_repository_sqlite::SqlitePolicyRepository;
use rustix::time::{ClockId, clock_gettime};
use serde_json::{Value, json};
use std::fs;
use std::io;
use std::os::unix::fs::{FileExt as _, MetadataExt as _};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

#[cfg(test)]
mod tests;

pub(super) fn lookup(
    db: Arc<SqlitePolicyRepository>,
) -> impl Fn(Value, Instant) -> Result<Value, QueryError> {
    let public_file = std::env::var("AGENT_SEC_DIAGNOSTIC_PUBLIC_FILE").ok();
    let socket = std::env::var_os("AGENTSIGHT_ENFORCER_SOCKET")
        .map_or_else(|| PathBuf::from(DEFAULT_ENFORCER_SOCKET), PathBuf::from);
    bounded_lookup(move |request, deadline| {
        let client = AgentSightClient::new_local_diagnostics(DEFAULT_AGENTSIGHT_BASE_URL).ok()?;
        lookup_process(
            &db,
            &client,
            &socket,
            &request,
            public_file.as_deref(),
            deadline,
        )
    })
}

fn bounded_lookup(
    query: impl Fn(ViolationQuery, Instant) -> Option<Vec<FileDenial>>,
) -> impl Fn(Value, Instant) -> Result<Value, QueryError> {
    // A dispatch timeout cannot interrupt blocking backend I/O. Keep at most
    // one such lookup in flight, without queuing other RPC workers behind it.
    let next = Mutex::new(Instant::now());
    move |params, deadline| {
        let request = ViolationQuery::parse(params, monotonic_ns().ok_or(QueryError::Unavailable)?)
            .ok_or(QueryError::InvalidArgument)?;
        let stat = match fs::File::open(format!("/proc/{}/stat", request.pid)) {
            Ok(stat) => stat,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(json!({"violations": []})),
            Err(_) => return Err(QueryError::Unavailable),
        };
        let mut allowed = next.try_lock().map_err(|_| QueryError::ResourceExhausted)?;
        if *allowed >= deadline {
            return Err(QueryError::DeadlineExceeded);
        }
        std::thread::sleep(allowed.saturating_duration_since(Instant::now()));
        if Instant::now() >= deadline {
            return Err(QueryError::DeadlineExceeded);
        }
        let hits = pinned_lookup(&stat, || query(request, deadline));
        *allowed = Instant::now() + Duration::from_millis(25);
        let mut hits = hits.ok_or(QueryError::Unavailable)?;
        let truncated = hits.len() > ViolationQuery::LIMIT;
        hits.truncate(ViolationQuery::LIMIT);
        let mut summary = json!({"violations": hits});
        if truncated {
            summary["truncated"] = json!(true);
        }
        Ok(summary)
    }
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
    if candidates.is_empty() {
        return Some(Vec::new());
    }
    if Instant::now() >= deadline {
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
