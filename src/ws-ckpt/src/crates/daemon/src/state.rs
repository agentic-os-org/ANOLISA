use std::collections::{BTreeSet, HashMap};
use std::path::{Path, PathBuf};
use std::sync::Arc;

use anyhow::Context;
use chrono::Utc;
use dashmap::DashMap;
use tokio::sync::{Mutex, Notify, OnceCell, RwLock, Semaphore};
use tracing::{debug, error, info, warn};

use ws_ckpt_common::backend::BackendType;
use ws_ckpt_common::backend::StorageBackend;
use ws_ckpt_common::persist::{
    self, BackendIdentity, BackendPaths, DaemonStateFile, WorkspaceEntry, DAEMON_STATE_VERSION,
};
use ws_ckpt_common::{
    load_workspace_policy, load_workspace_policy_with_failsafe, DaemonConfig, ErrorCode,
    LoadPolicyOutcome, Response, SnapshotIndex, WorkspaceInfo, WorkspacePolicy, WsCkptError,
    INDEXES_DIR, INDEX_FILE,
};

use crate::fs_watcher::WorkspaceWatcher;
use crate::index_store;
use crate::snapshot_mgr::ListKey;

const HEALTH_ADVISORY_REFRESH_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(5);
const UNREGISTERED_INDEX_SUFFIX: &str = ".unregistered";

/// Keep advisory samples available when periodic health diagnostics are disabled.
pub(crate) fn effective_health_advisory_interval_secs(interval: u64) -> u64 {
    if interval == 0 {
        ws_ckpt_common::DEFAULT_HEALTH_CHECK_INTERVAL_SECS
    } else {
        interval
    }
}

/// Outcome of the workspace quiescence check.
///
/// [`Quiescence::MonitoringUnavailable`] is the fail-closed verdict for a
/// watch that is known stale (its inode is no longer behind the
/// registration path) and could not be re-armed: the retired inode's flag
/// is permanently silent, so treating it as "not writing" would assume
/// quiescence without any monitoring behind it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Quiescence {
    /// No recent writes observed by a current (or absent) watcher.
    Safe,
    /// The watcher observed writes inside the quiet period.
    Writing,
    /// The watch is known stale and re-arming failed; quiescence cannot
    /// be established.
    MonitoringUnavailable,
}

/// Validate a persisted registration anchor without following parent symlinks.
///
/// Separate from [`normalize_registration_path`] (which resolves caller aliases
/// on live lookup/init): a parent directory replaced by a symlink while the
/// daemon was down must never be canonicalized into a new target before
/// `save_manifest` or automatic symlink recovery runs.
pub(crate) fn validate_persisted_registration_path(path: &Path) -> anyhow::Result<PathBuf> {
    use std::path::Component;
    if path.as_os_str().is_empty() || !path.is_absolute() {
        anyhow::bail!("persisted workspace registration path {path:?} must be absolute");
    }
    let mut normal_count = 0usize;
    let mut clean = PathBuf::new();
    for comp in path.components() {
        match comp {
            Component::RootDir => clean.push(comp.as_os_str()),
            Component::Normal(seg) => {
                normal_count += 1;
                clean.push(seg);
            }
            _ => anyhow::bail!(
                "persisted workspace registration path {path:?} contains non-canonical component"
            ),
        }
    }
    if normal_count == 0 {
        anyhow::bail!(
            "workspace registration anchor {path:?} must be a user path outside backend storage"
        );
    }
    Ok(clean)
}

fn anchor_parent_is_nofollow_dir(path: &Path) -> bool {
    path.parent()
        .filter(|p| !p.as_os_str().is_empty())
        .is_some_and(|p| crate::backends::fd_fs::open_nofollow_dir(p).is_ok())
}

fn is_verified_canonical_anchor(path: &Path) -> bool {
    validate_persisted_registration_path(path).is_ok() && anchor_parent_is_nofollow_dir(path)
}

fn lexically_collapse_abs_path(path: &Path) -> Option<PathBuf> {
    use std::path::Component;
    if !path.is_absolute() {
        return None;
    }
    let mut out = PathBuf::new();
    for comp in path.components() {
        match comp {
            Component::RootDir => out.push(comp.as_os_str()),
            Component::CurDir => {}
            Component::Normal(seg) => out.push(seg),
            Component::ParentDir => {
                let _ = out.pop();
            }
            Component::Prefix(_) => return None,
        }
    }
    Some(out)
}

/// Resolve a legacy persisted path whose parent chain contains `..` without
/// traversing any symlink component, reusing `fd_fs::open_nofollow_dir` and
/// `fd_fs::dir_identity_from_fd` to verify every parent step and `..` hop.
fn resolve_unredirected_legacy_anchor(raw_path: &Path) -> anyhow::Result<PathBuf> {
    use std::os::fd::{AsFd, AsRawFd, OwnedFd};
    use std::path::Component;

    if raw_path.as_os_str().is_empty() || !raw_path.is_absolute() {
        anyhow::bail!("persisted workspace registration path {raw_path:?} must be absolute");
    }
    let mut comps: Vec<Component<'_>> = raw_path.components().collect();
    let Some(Component::Normal(leaf_name)) = comps.pop() else {
        anyhow::bail!(
            "persisted workspace registration path {raw_path:?} must end in a normal component"
        );
    };

    let root_fd = crate::backends::fd_fs::open_nofollow_dir(Path::new("/"))?;
    let root_id = crate::backends::fd_fs::dir_identity_from_fd(root_fd.as_fd())?;
    let mut cur = PathBuf::from("/");
    let mut stack: Vec<(crate::backends::fd_fs::DirIdentity, OwnedFd)> = Vec::new();
    for comp in comps {
        match comp {
            Component::RootDir | Component::CurDir => {}
            Component::Prefix(_) => {
                anyhow::bail!("unsupported prefix in persisted path {raw_path:?}");
            }
            Component::Normal(seg) => {
                cur.push(seg);
                let fd = crate::backends::fd_fs::open_nofollow_dir(&cur)?;
                let id = crate::backends::fd_fs::dir_identity_from_fd(fd.as_fd())?;
                stack.push((id, fd));
            }
            Component::ParentDir => {
                let cur_fd = stack
                    .last()
                    .map(|(_, fd)| fd.as_raw_fd())
                    .unwrap_or(root_fd.as_raw_fd());
                let up_st =
                    nix::sys::stat::fstatat(Some(cur_fd), "..", nix::fcntl::AtFlags::empty())
                        .with_context(|| format!("fstatat '..' in {raw_path:?}"))?;
                let _ = cur.pop();
                stack.pop();
                let exp = stack.last().map(|(id, _)| id).unwrap_or(&root_id);
                if (up_st.st_dev, up_st.st_ino) != (exp.dev, exp.ino) {
                    anyhow::bail!(
                        "parent traversal '..' in {raw_path:?} crossed a directory identity boundary"
                    );
                }
            }
        }
    }

    cur.push(leaf_name);
    let clean = validate_persisted_registration_path(&cur)?;
    if !anchor_parent_is_nofollow_dir(&clean) {
        anyhow::bail!("resolved parent of {clean:?} is not a real non-symlink directory");
    }
    Ok(clean)
}

/// Resolve parent aliases without following the final workspace symlink.
///
/// Missing anchors and parent directories remain addressable after detachment.
/// Existing ancestors are resolved before appending missing normal components;
/// unresolved `..` and broken parent symlinks are rejected as ambiguous.
pub(crate) fn normalize_registration_path(path: &Path) -> anyhow::Result<PathBuf> {
    if path.as_os_str().is_empty() {
        anyhow::bail!("workspace registration path is empty");
    }
    match path.file_name() {
        Some(name) => {
            let parent = path
                .parent()
                .filter(|parent| !parent.as_os_str().is_empty())
                .unwrap_or(Path::new("."));
            Ok(normalize_registration_parent(parent)
                .with_context(|| format!("normalize workspace parent {parent:?}"))?
                .join(name))
        }
        None => std::fs::canonicalize(path)
            .with_context(|| format!("normalize workspace registration path {path:?}")),
    }
}

fn normalize_registration_parent(path: &Path) -> std::io::Result<PathBuf> {
    let mut ancestor = path;
    let mut missing = Vec::new();
    loop {
        match std::fs::canonicalize(ancestor) {
            Ok(mut resolved) => {
                for component in missing.into_iter().rev() {
                    resolved.push(component);
                }
                return Ok(resolved);
            }
            Err(error) => {
                // A broken symlink is not a missing directory: discarding it
                // would invent an anchor unrelated to the filesystem target.
                if error.kind() != std::io::ErrorKind::NotFound
                    || !matches!(std::fs::symlink_metadata(ancestor), Err(ref err)
                        if err.kind() == std::io::ErrorKind::NotFound)
                {
                    return Err(error);
                }
                let Some(name) = ancestor.file_name() else {
                    // In particular, never cancel '..' across a missing node.
                    return Err(error);
                };
                missing.push(name);
                ancestor = ancestor
                    .parent()
                    .filter(|parent| !parent.as_os_str().is_empty())
                    .unwrap_or(Path::new("."));
            }
        }
    }
}

#[derive(Default)]
struct WorkspaceRegistry {
    workspaces: HashMap<String, Arc<RwLock<WorkspaceState>>>,
    path_to_wsid: HashMap<PathBuf, String>,
}

pub struct DaemonState {
    // Never hold this lock across an await or a workspace-state lock: lifecycle
    // publication and both lookup directions must be one atomic operation.
    registry: std::sync::RwLock<WorkspaceRegistry>,
    /// Daemon configuration (std RwLock for runtime-reloadable config)
    pub config: std::sync::RwLock<DaemonConfig>,
    /// Broadcast signal: dispatcher calls `notify_waiters()` after a successful
    /// `ReloadConfig`, and background loops use `notified().await` inside a
    /// `tokio::select!` to (a) break out of a running `sleep` and re-read the
    /// config, or (b) wake up from a disabled state (`auto_cleanup = false`
    /// / `interval_secs == 0`). This replaces the old polling-based design
    /// where loops periodically woke up to check for config changes.
    pub config_notify: Notify,
    // A retained permit ensures registry or interval changes during a sample
    // trigger another refresh after the in-flight sample completes.
    pub(crate) advisory_notify: Notify,
    /// Mount path for btrfs filesystem (convenience accessor, immutable)
    pub mount_path: PathBuf,
    /// Socket path (convenience accessor, immutable)
    pub socket_path: PathBuf,
    /// Storage backend (trait object for multi-backend support)
    pub backend: Arc<dyn StorageBackend>,
    /// Last complete daemon-side sample used by the latency-sensitive advisory request.
    advisory_cache: std::sync::RwLock<Option<HealthAdvisorySnapshot>>,
    /// Prevents concurrent refresh paths from publishing out-of-order samples.
    advisory_refresh_lock: Mutex<()>,
    /// Daemon start time for uptime calculation
    pub start_time: std::time::Instant,
    /// Lazy bootstrap guard for BtrfsLoop backend (runs at most once)
    bootstrapped: OnceCell<()>,
    /// File watchers for write-lock detection (ws_id -> watcher)
    watchers: std::sync::Mutex<HashMap<String, WorkspaceWatcher>>,
    /// State persistence directory path
    pub state_dir: PathBuf,
    /// Backend selection method: "auto-detect" | "config" | "persisted"
    selection_method: String,
    /// Per-ws-id mutation mutex serializing lifecycle and snapshot operations
    /// that race on the backend, `index_dir(ws_id)`, or `workspaces` slot.
    /// Distinct from `WorkspaceState::policy_io_mu` (which lives inside an Arc
    /// that recover may unregister). Held across `await`.
    wsid_locks: DashMap<String, Arc<Mutex<()>>>,
    /// Serializes init and recovery before a workspace ID can be resolved.
    pub(crate) init_lock: Arc<Mutex<()>>,
    /// Bound in-flight forks to one preparing and one finishing publication.
    pub(crate) fork_slots: Semaphore,
    /// Prevent writes to reserved members until a failed operation resumes.
    pub(crate) reserved_members: DashMap<String, PathBuf>,
    /// Serializes manifest snapshots and writes across different workspaces.
    manifest_save_lock: Mutex<()>,
    pub(crate) pending_writes: crate::pending_writes::WriteDrain,
    #[cfg(test)]
    pub(crate) policy_commit_ready: Notify,
}

#[derive(Clone, Copy, Debug)]
pub(crate) struct HealthAdvisorySnapshot {
    pub(crate) over_limit_workspace_count: u32,
    pub(crate) fs_total_bytes: u64,
    pub(crate) fs_used_bytes: u64,
    refreshed_at: std::time::Instant,
}

pub struct WorkspaceState {
    pub ws_id: String,
    pub path: PathBuf,
    pub index: SnapshotIndex,
    // Runtime-only order for cursor range queries. Snapshot membership and
    // created_at changes must use insert_snapshot/remove_snapshot/replace_index.
    snapshot_order: BTreeSet<ListKey>,
    /// Per-workspace policy override; `WorkspacePolicy::default()` when no
    /// `policy.toml` exists (i.e. inherit everything from global).
    pub policy: WorkspacePolicy,
    /// True iff `policy` is a synthetic fail-safe value injected at register
    /// time because `policy.toml` was unreadable. Blocks PATCH (which would
    /// silently persist the synthetic value as truth) until reload or reset.
    pub policy_failsafe: bool,
    /// Narrow per-ws serializer for PATCH/RESET on `policy.toml`. Decoupled
    /// from the ws RwLock so checkpoint/list/status are NOT blocked by a slow
    /// fsync; only competing PATCH/RESET wait. Held across spawn_blocking,
    /// hence `tokio::sync::Mutex`. The ws write lock itself is taken only to
    /// commit the in-memory result, never across the disk op.
    pub policy_io_mu: Arc<Mutex<()>>,
    /// Set when a cleanup changed the in-memory index but saving `index.json`
    /// failed, so the next cleanup retry flushes it even with no new removals.
    pub cleanup_index_pending_persist: bool,
}

impl WorkspaceState {
    /// Runtime identity order used to seek within a cursor interval.
    pub(crate) fn snapshot_keys(&self) -> &BTreeSet<ListKey> {
        &self.snapshot_order
    }

    /// Add or replace metadata together with its chronological identity key.
    #[cfg(test)]
    pub(crate) fn insert_snapshot(&mut self, id: String, meta: ws_ckpt_common::SnapshotMeta) {
        self.remove_snapshot(&id);
        self.snapshot_order.insert(ListKey {
            created_at: meta.created_at,
            workspace_id: self.ws_id.clone(),
            snapshot_id: id.clone(),
        });
        self.index.snapshots.insert(id, meta);
    }

    /// Remove metadata together with its chronological identity key.
    pub(crate) fn remove_snapshot(&mut self, id: &str) -> Option<ws_ckpt_common::SnapshotMeta> {
        let meta = self.index.snapshots.remove(id)?;
        self.snapshot_order.remove(&ListKey {
            created_at: meta.created_at,
            workspace_id: self.ws_id.clone(),
            snapshot_id: id.to_string(),
        });
        Some(meta)
    }

    /// Publish a durable index replacement without rebuilding unchanged keys.
    pub(crate) fn replace_index(&mut self, index: SnapshotIndex) {
        for (id, meta) in &self.index.snapshots {
            if index
                .snapshots
                .get(id)
                .is_none_or(|next| next.created_at != meta.created_at)
            {
                self.snapshot_order.remove(&ListKey {
                    created_at: meta.created_at,
                    workspace_id: self.ws_id.clone(),
                    snapshot_id: id.clone(),
                });
            }
        }
        for (id, meta) in &index.snapshots {
            if self
                .index
                .snapshots
                .get(id)
                .is_none_or(|old| old.created_at != meta.created_at)
            {
                self.snapshot_order.insert(ListKey {
                    created_at: meta.created_at,
                    workspace_id: self.ws_id.clone(),
                    snapshot_id: id.clone(),
                });
            }
        }
        self.index = index;
    }

    fn rebuild_snapshot_order(&mut self) {
        self.snapshot_order = self
            .index
            .snapshots
            .iter()
            .map(|(id, meta)| ListKey {
                created_at: meta.created_at,
                workspace_id: self.ws_id.clone(),
                snapshot_id: id.clone(),
            })
            .collect();
    }
}

impl DaemonState {
    pub fn new(config: DaemonConfig, backend: Arc<dyn StorageBackend>, state_dir: PathBuf) -> Self {
        let mount_path = config.mount_path.clone();
        let socket_path = config.socket_path.clone();
        let selection_method = "auto-detect".to_string();
        Self {
            registry: std::sync::RwLock::new(WorkspaceRegistry::default()),
            config: std::sync::RwLock::new(config),
            config_notify: Notify::new(),
            advisory_notify: Notify::new(),
            mount_path,
            socket_path,
            backend,
            advisory_cache: std::sync::RwLock::new(None),
            advisory_refresh_lock: Mutex::new(()),
            start_time: std::time::Instant::now(),
            bootstrapped: OnceCell::new(),
            watchers: std::sync::Mutex::new(HashMap::new()),
            state_dir,
            selection_method,
            wsid_locks: DashMap::new(),
            init_lock: Arc::new(Mutex::new(())),
            fork_slots: Semaphore::new(2),
            reserved_members: DashMap::new(),
            manifest_save_lock: Mutex::new(()),
            pending_writes: crate::pending_writes::WriteDrain::new(),
            #[cfg(test)]
            policy_commit_ready: Notify::new(),
        }
    }

    /// Returns a recent complete sample, or `None` while the cache is unavailable/stale.
    pub(crate) fn health_advisory_snapshot(&self) -> Option<HealthAdvisorySnapshot> {
        let max_age = effective_health_advisory_interval_secs(
            self.config_snapshot().health_check_interval_secs,
        )
        .saturating_mul(2);
        let cache = self
            .advisory_cache
            .read()
            .unwrap_or_else(|err| err.into_inner());
        cache
            .as_ref()
            .filter(|sample| {
                sample.refreshed_at.elapsed() <= std::time::Duration::from_secs(max_age)
            })
            .copied()
    }

    #[cfg(test)]
    pub(crate) fn seed_health_advisory_snapshot(
        &self,
        over_limit_workspace_count: u32,
        fs_total_bytes: u64,
        fs_used_bytes: u64,
        age: std::time::Duration,
    ) {
        *self
            .advisory_cache
            .write()
            .unwrap_or_else(|err| err.into_inner()) = Some(HealthAdvisorySnapshot {
            over_limit_workspace_count,
            fs_total_bytes,
            fs_used_bytes,
            refreshed_at: std::time::Instant::now() - age,
        });
    }

    /// Publishes a complete sample only after workspace and filesystem reads succeed.
    ///
    /// Failed or timed-out refreshes preserve the previous sample and its
    /// original timestamp; readers still reject it after the freshness limit.
    pub(crate) async fn refresh_health_advisory(&self) -> anyhow::Result<()> {
        self.refresh_health_advisory_with_deadline(HEALTH_ADVISORY_REFRESH_TIMEOUT)
            .await
    }

    #[cfg(test)]
    pub(crate) async fn refresh_health_advisory_with_timeout(
        &self,
        timeout: std::time::Duration,
    ) -> anyhow::Result<()> {
        self.refresh_health_advisory_with_deadline(timeout).await
    }

    async fn refresh_health_advisory_with_deadline(
        &self,
        timeout: std::time::Duration,
    ) -> anyhow::Result<()> {
        let started_at = std::time::Instant::now();
        let _refresh_guard = tokio::time::timeout(timeout, self.advisory_refresh_lock.lock())
            .await
            .map_err(|_| anyhow::anyhow!("timed out waiting for health advisory refresh slot"))?;
        let remaining = timeout.saturating_sub(started_at.elapsed());
        let result = tokio::time::timeout(
            remaining,
            crate::health_probe::scope(async {
                let mut over_limit_workspace_count = 0_u32;
                for workspace in self.all_workspaces() {
                    let state = workspace.read().await;
                    if state.index.snapshots.len() as u32 > ws_ckpt_common::ADVISORY_SNAPSHOT_LIMIT
                    {
                        over_limit_workspace_count = over_limit_workspace_count.saturating_add(1);
                    }
                }
                let (fs_total_bytes, fs_used_bytes) = self.backend.get_usage().await?;
                Ok(HealthAdvisorySnapshot {
                    over_limit_workspace_count,
                    fs_total_bytes,
                    fs_used_bytes,
                    refreshed_at: std::time::Instant::now(),
                })
            }),
        )
        .await
        .unwrap_or_else(|_| {
            Err(anyhow::anyhow!(
                "health advisory refresh timed out after {}ms",
                timeout.as_millis()
            ))
        });

        let sample = result?;
        *self
            .advisory_cache
            .write()
            .unwrap_or_else(|err| err.into_inner()) = Some(sample);
        Ok(())
    }

    /// Acquires the per-workspace mutation mutex.
    ///
    /// When both locks are needed, acquire this mutex before the workspace
    /// `RwLock`. Entries are retained because removal could split waiters for
    /// the same ID across different mutex instances.
    pub async fn lock_wsid(&self, ws_id: &str) -> tokio::sync::OwnedMutexGuard<()> {
        let mtx = self
            .wsid_locks
            .entry(ws_id.to_string())
            .or_insert_with(|| Arc::new(Mutex::new(())))
            .clone();
        mtx.lock_owned().await
    }

    /// Acquires the mutation mutex if this workspace instance remains registered.
    pub(crate) async fn lock_workspace_mutation_if_current(
        &self,
        workspace: &Arc<RwLock<WorkspaceState>>,
    ) -> Option<(String, tokio::sync::OwnedMutexGuard<()>)> {
        let ws_id = workspace.read().await.ws_id.clone();
        let guard = self.lock_wsid(&ws_id).await;
        (self.workspace_arc_is_current(&ws_id, workspace) && !self.mutation_reserved(&ws_id))
            .then_some((ws_id, guard))
    }

    /// Check under the ID lock so a confirmed removal cannot race a new write.
    pub(crate) fn mutation_reserved(&self, ws_id: &str) -> bool {
        self.reserved_members.contains_key(ws_id)
    }

    /// get the index storage directory for a workspace
    pub fn index_dir(&self, ws_id: &str) -> PathBuf {
        self.state_dir.join(INDEXES_DIR).join(ws_id)
    }

    /// Poison-safe snapshot of the current daemon config.
    ///
    /// A panic under the write lock poisons it, making `.read().unwrap()`
    /// re-panic and take down every config reader (policy IPCs, scheduler).
    /// We consume the poison and return the last-written value, which is
    /// what read-only consumers want. Prefer this over `.read().unwrap()`.
    pub fn config_snapshot(&self) -> DaemonConfig {
        let guard = match self.config.read() {
            Ok(g) => g,
            Err(poisoned) => {
                tracing::warn!(
                    "config RwLock was poisoned by a panicking writer; reading anyway \
                     to keep policy IPCs and the scheduler alive"
                );
                poisoned.into_inner()
            }
        };
        guard.clone()
    }

    /// Rebuild runtime state from persisted file
    pub async fn rebuild_from_persisted(
        state_file: &DaemonStateFile,
        config: DaemonConfig,
        backend: Arc<dyn StorageBackend>,
        state_dir: PathBuf,
        selection_method: &str,
    ) -> anyhow::Result<Self> {
        let mut state = Self::new(config, backend, state_dir);
        state.selection_method = selection_method.to_string();

        let mut restored_workspaces = 0usize;
        let mut workspaces_without_watcher: Vec<String> = Vec::new();
        for entry in &state_file.workspaces {
            let ws_id = &entry.ws_id;
            let index_dir = state.index_dir(ws_id);
            let index_path = index_dir.join(INDEX_FILE);

            let recovered = Self::restore_interrupted_unregister(&index_dir).await?;
            let loaded_index = if let Some((index, _)) = &recovered {
                Some(index.clone())
            } else {
                match tokio::fs::read_to_string(&index_path).await {
                    Ok(content) => Some(
                        serde_json::from_str::<SnapshotIndex>(&content)
                            .with_context(|| format!("parse snapshot index {index_path:?}"))?,
                    ),
                    Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
                    Err(e) => {
                        return Err(e)
                            .with_context(|| format!("read snapshot index {index_path:?}"))
                    }
                }
            };

            let existing_index_anchor = loaded_index
                .as_ref()
                .map(|idx| idx.workspace_path.as_path());
            let workspace_path = state
                .resolve_persisted_registration_path(
                    ws_id,
                    &entry.workspace_path,
                    existing_index_anchor,
                )
                .with_context(|| {
                    format!(
                        "restore workspace {ws_id:?} at {:?}: invalid persisted anchor",
                        entry.workspace_path
                    )
                })?;

            let mut index =
                loaded_index.unwrap_or_else(|| SnapshotIndex::new(workspace_path.clone()));
            if workspace_path != entry.workspace_path
                && is_verified_canonical_anchor(&workspace_path)
                && index.workspace_path != workspace_path
            {
                index.workspace_path = workspace_path.clone();
                if tokio::fs::try_exists(&index_path).await.unwrap_or(false) {
                    let _ = index_store::save(&index_dir, &index).await;
                }
            }
            backfill_and_persist_legacy_owner_uid(&index_dir, &workspace_path, ws_id, &mut index)
                .await;

            info!(
                "Restoring workspace from persisted state: {} -> {:?}",
                ws_id, workspace_path
            );

            // Shared helper: Missing → inherit-global; Err → fail-safe
            // (auto_cleanup=false + policy_failsafe=true). See [[ws-failsafe]].
            let (policy, failsafe) = match recovered {
                Some((_, policy)) => (policy, false),
                None => load_workspace_policy_with_failsafe(&index_dir, ws_id, "rebuild"),
            };
            state
                .register_persisted_workspace_with_policy(
                    ws_id.clone(),
                    workspace_path.clone(),
                    index,
                    policy,
                    failsafe,
                )
                .with_context(|| format!("restore workspace registration {ws_id:?}"))?;
            // Start file watcher only when the saved parent chain is still a real
            // non-symlink directory; a redirected parent must remain detached.
            restored_workspaces += 1;
            if !state.start_watcher_if_unredirected(ws_id, &workspace_path) {
                workspaces_without_watcher.push(ws_id.clone());
            }
        }

        // One aggregate error beats one WARN per workspace: a fleet-scale
        // restart used to bury the degradation in hundreds of log lines
        // while nothing else exposed it (#7233).
        if !workspaces_without_watcher.is_empty() {
            error!(
                "file watchers failed to start for {} of {} restored workspaces ({}); \
                 change detection is degraded for them - check the fs.inotify \
                 max_user_instances / max_user_watches limits; `ws-ckpt status` \
                 names them in its watcher-health section",
                workspaces_without_watcher.len(),
                restored_workspaces,
                workspaces_without_watcher.join(", ")
            );
        }

        let (restored_forks, unresolved_forks) =
            crate::fork_recovery::restore_pending(&state).await?;
        crate::lineage::reconcile_with_unresolved(&state, &unresolved_forks).await?;
        crate::workspace_actions::resume(&state).await?;
        crate::fork_recovery::commit_restored(&state, restored_forks).await;

        // Reconcile both sides of a crash between backend mutation and index save.
        for ws_id in state.workspace_ids() {
            if state.mutation_reserved(&ws_id) {
                continue;
            }
            if let Some(ws_arc) = state.get_by_wsid(&ws_id) {
                let mut ws = ws_arc.write().await;
                let snapshot_dir = state.backend.snapshots_root().join(&ws_id);
                let mut changed =
                    index_store::reconcile_from_fs(&snapshot_dir, &mut ws.index).await?;
                let live_path = state.backend.data_root().join(&ws_id);
                tracing::warn_span!("reconcile_live_head", ws_id = %ws_id).in_scope(|| {
                    match index_store::reconcile_live_head(&live_path, &snapshot_dir, &mut ws.index)
                    {
                        Ok(moved) => changed |= moved,
                        Err(e) => warn!("Skipping index head check for {ws_id}: {e:#}"),
                    }
                });
                if changed {
                    ws.rebuild_snapshot_order();
                    index_store::save(&state.index_dir(&ws_id), &ws.index)
                        .await
                        .with_context(|| format!("save reconciled index for {ws_id}"))?;
                }
            }
        }

        Ok(state)
    }

    // The manifest is the unregister commit point. An archive for a still-listed
    // workspace belongs to an interrupted unregister and must remain registered.
    async fn restore_interrupted_unregister(
        index_dir: &Path,
    ) -> anyhow::Result<Option<(SnapshotIndex, WorkspacePolicy)>> {
        match tokio::fs::symlink_metadata(index_dir).await {
            Ok(_) => return Ok(None),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => return Err(e).context(format!("inspect index directory {index_dir:?}")),
        }
        let ws_id = index_dir
            .file_name()
            .context("index directory has no workspace ID")?;
        let archive = index_dir.with_file_name(format!(
            "{}{}",
            ws_id.to_string_lossy(),
            UNREGISTERED_INDEX_SUFFIX
        ));
        match tokio::fs::symlink_metadata(&archive).await {
            Ok(meta) => anyhow::ensure!(
                meta.is_dir(),
                "index archive is not a directory: {archive:?}"
            ),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e).context(format!("inspect index archive {archive:?}")),
        }

        // Validate before renaming so a corrupt archive also fails visibly on
        // the next restart, instead of falling back to an empty active index.
        let content = tokio::fs::read_to_string(archive.join(INDEX_FILE))
            .await
            .with_context(|| format!("read interrupted unregister index in {archive:?}"))?;
        let index = serde_json::from_str(&content)
            .with_context(|| format!("parse interrupted unregister index in {archive:?}"))?;
        let policy = match load_workspace_policy(&archive)
            .with_context(|| format!("load interrupted unregister policy in {archive:?}"))?
        {
            LoadPolicyOutcome::Missing => WorkspacePolicy::default(),
            LoadPolicyOutcome::Loaded(policy) => policy,
        };
        tokio::fs::rename(&archive, index_dir)
            .await
            .with_context(|| {
                format!("restore interrupted unregister archive {archive:?} to {index_dir:?}")
            })?;
        index_store::sync_parent(index_dir).await?;
        warn!(
            "Restored index archive after interrupted unregister: {:?}",
            index_dir
        );
        Ok(Some((index, policy)))
    }

    /// Hold the real persistence boundary while a test interrupts a request.
    #[cfg(test)]
    pub(crate) async fn pause_manifest_writes(&self) -> tokio::sync::MutexGuard<'_, ()> {
        self.manifest_save_lock.lock().await
    }

    /// Rebind the survivor after the old root has been unregistered.
    pub(crate) async fn move_registration(&self, id: &str, path: &Path) -> anyhow::Result<()> {
        let ws = self.get_by_wsid(id).context("missing survivor")?;
        let mut ws = ws.write().await;
        let mut next = ws.index.clone();
        next.workspace_path = path.into();
        index_store::save_durable(&self.index_dir(id), &next).await?;
        {
            let mut registry = self.registry.write().unwrap_or_else(|err| err.into_inner());
            anyhow::ensure!(
                registry
                    .path_to_wsid
                    .get(path)
                    .is_none_or(|owner| owner == id),
                "root registration changed"
            );
            registry.path_to_wsid.remove(&ws.path);
            registry.path_to_wsid.insert(path.into(), id.to_owned());
            ws.path = path.into();
            ws.index = next;
        }
        drop(ws);
        self.save_manifest().await?;
        self.rearm_watcher(id, path);
        Ok(())
    }

    /// Save current runtime state to state.json (atomic write+rename+fsync)
    pub async fn save_manifest(&self) -> anyhow::Result<()> {
        let _save_guard = self.manifest_save_lock.lock().await;
        self.write_manifest(None).await
    }

    /// Persist removal before changing runtime registration or stopping its watcher.
    /// The caller must hold the workspace mutation lock through this operation.
    pub(crate) async fn persist_unregister_workspace(&self, ws_id: &str) -> anyhow::Result<()> {
        let _save_guard = self.manifest_save_lock.lock().await;
        self.write_manifest(Some(ws_id)).await?;
        crate::fork_recovery::complete(&self.index_dir(ws_id)).await;
        self.unregister_workspace(ws_id).await;
        Ok(())
    }

    async fn write_manifest(&self, omitted_ws_id: Option<&str>) -> anyhow::Result<()> {
        let backend_type = self.backend.backend_type();
        let backend = BackendIdentity {
            backend_type,
            selection_method: self.selection_method.clone(),
            selected_at: Utc::now(),
        };
        let paths = match backend_type {
            BackendType::BtrfsLoop => BackendPaths::BtrfsLoop {
                mount_path: self.backend.data_root().to_path_buf(),
                data_root: self.backend.data_root().to_path_buf(),
                snapshots_root: self.backend.snapshots_root().to_path_buf(),
                loop_img: self.backend.loop_img_state().await,
            },
            BackendType::BtrfsBase => BackendPaths::BtrfsBase {
                mount_path: self.backend.data_root().to_path_buf(),
                data_root: self.backend.data_root().to_path_buf(),
                snapshots_root: self.backend.snapshots_root().to_path_buf(),
            },
        };
        let state_file = DaemonStateFile::new(
            DAEMON_STATE_VERSION,
            backend,
            paths,
            self.collect_workspace_entries()
                .into_iter()
                .filter(|entry| Some(entry.ws_id.as_str()) != omitted_ws_id)
                .collect(),
        );

        // Perform sync IO in a blocking thread
        let state_dir = self.state_dir.clone();
        crate::pending_writes::spawn_blocking(move || persist::save_state(&state_dir, &state_file))
            .await
            .map_err(|e| anyhow::anyhow!("spawn_blocking failed: {}", e))??;

        Ok(())
    }

    /// Snapshot registry identities without taking workspace-state locks.
    fn collect_workspace_entries(&self) -> Vec<WorkspaceEntry> {
        let registry = self.registry.read().unwrap_or_else(|err| err.into_inner());
        registry
            .path_to_wsid
            .iter()
            .map(|(path, ws_id)| WorkspaceEntry {
                ws_id: ws_id.clone(),
                workspace_path: path.clone(),
                registered_at: Utc::now(),
                origin_backend: self.backend.backend_type(),
            })
            .collect()
    }

    fn workspace_ids(&self) -> Vec<String> {
        self.registry
            .read()
            .unwrap_or_else(|err| err.into_inner())
            .workspaces
            .keys()
            .cloned()
            .collect()
    }

    /// Idempotently call the backend's bootstrap hook (runs at most once).
    pub async fn ensure_bootstrapped(&self) -> anyhow::Result<()> {
        self.bootstrapped
            .get_or_try_init(|| async {
                let config = self.config_snapshot();
                self.backend.bootstrap(&config).await
            })
            .await?;
        Ok(())
    }

    /// Whether storage is set up, for read-only callers that must not start it.
    pub(crate) fn is_bootstrapped(&self) -> bool {
        self.bootstrapped.get().is_some()
    }

    /// Seed the OnceCell after startup already called bootstrap directly.
    pub fn mark_bootstrapped(&self) {
        if self.bootstrapped.set(()).is_err() {
            warn!("mark_bootstrapped called but OnceCell already set; likely duplicate call");
        }
    }

    pub fn get_by_wsid(&self, ws_id: &str) -> Option<Arc<RwLock<WorkspaceState>>> {
        self.registry
            .read()
            .unwrap_or_else(|err| err.into_inner())
            .workspaces
            .get(ws_id)
            .cloned()
    }

    pub fn get_by_path(&self, path: &Path) -> Option<Arc<RwLock<WorkspaceState>>> {
        {
            let registry = self.registry.read().unwrap_or_else(|err| err.into_inner());
            if let Some(ws_id) = registry.path_to_wsid.get(path) {
                return registry.workspaces.get(ws_id).cloned();
            }
        }
        let path = normalize_registration_path(path).ok()?;
        let registry = self.registry.read().unwrap_or_else(|err| err.into_inner());
        let ws_id = registry.path_to_wsid.get(&path)?;
        registry.workspaces.get(ws_id).cloned()
    }

    /// Check stored anchors, including detached ones, without following workspace links.
    pub(crate) fn has_registered_descendant(&self, directory: &Path) -> bool {
        self.registry
            .read()
            .unwrap_or_else(|err| err.into_inner())
            .path_to_wsid
            .keys()
            .any(|path| path != directory && path.starts_with(directory))
    }

    /// Returns the workspace ID for an exact normalized registration anchor.
    /// Guarded identity discovery deliberately does not resolve caller aliases.
    pub(crate) fn wsid_for_exact_registration_path(&self, path: &Path) -> Option<String> {
        self.registry
            .read()
            .unwrap_or_else(|err| err.into_inner())
            .path_to_wsid
            .get(path)
            .cloned()
    }

    /// Confirms that the workspace ID still maps to this exact allocation.
    pub(crate) fn workspace_arc_is_current(
        &self,
        ws_id: &str,
        workspace: &Arc<RwLock<WorkspaceState>>,
    ) -> bool {
        self.registry
            .read()
            .unwrap_or_else(|err| err.into_inner())
            .workspaces
            .get(ws_id)
            .is_some_and(|entry| Arc::ptr_eq(entry, workspace))
    }

    /// Confirms that both registration indexes still name the same workspace.
    pub(crate) fn exact_registration_is_current(
        &self,
        path: &Path,
        ws_id: &str,
        workspace: &Arc<RwLock<WorkspaceState>>,
    ) -> bool {
        let registry = self.registry.read().unwrap_or_else(|err| err.into_inner());
        registry
            .path_to_wsid
            .get(path)
            .is_some_and(|id| id == ws_id)
            && registry
                .workspaces
                .get(ws_id)
                .is_some_and(|entry| Arc::ptr_eq(entry, workspace))
    }

    /// Resolve a workspace by identifier: tries workspace ID first, then filesystem path.
    /// Supports absolute paths, relative paths, and workspace IDs (e.g., "ws-6d5aaa").
    pub async fn resolve_workspace(&self, workspace: &str) -> Option<Arc<RwLock<WorkspaceState>>> {
        if workspace.trim().is_empty() {
            return None;
        }
        // Normalize: strip trailing slashes so "/a/b/" and "/a/b" are equivalent.
        let workspace = {
            let t = workspace.trim_end_matches('/');
            if t.is_empty() {
                "/"
            } else {
                t
            }
        };
        // 1. Try as workspace ID
        if let Some(arc) = self.get_by_wsid(workspace) {
            return Some(arc);
        }
        // Exact registrations must win even if a managed link was retargeted;
        // mutation callers must check its own detached-registration guard.
        let path = Path::new(workspace);
        if let Some(arc) = self.get_by_path(path) {
            return Some(arc);
        }
        if let Ok(abs_path) = tokio::fs::canonicalize(workspace).await {
            if let Some(arc) = self.get_by_path(&abs_path) {
                return Some(arc);
            }
            // Aliases follow the final managed symlink to data_root/ws_id.
            // Nested directories and unregistered storage are not workspaces.
            if let Ok(data_root) = tokio::fs::canonicalize(self.backend.data_root()).await {
                if let Ok(rest) = abs_path.strip_prefix(data_root) {
                    if rest.components().count() == 1 {
                        if let Some(ws_id) = rest.to_str() {
                            return self.get_by_wsid(ws_id);
                        }
                    }
                }
            }
        }
        None
    }

    /// True iff `registration_path` still resolves to the workspace's live
    /// subvolume (`data_root/ws_id`).
    ///
    /// Canonicalize-equality rather than `read_link`-equality: registration
    /// paths may reach the subvolume through symlink chains, relative
    /// symlinks, or directly through the backend mount (init's bind-mount
    /// adoption case), and only canonicalization follows every hop. Any
    /// resolution failure (path missing, broken symlink) counts as detached.
    pub(crate) async fn registration_is_live(&self, ws_id: &str, registration_path: &Path) -> bool {
        if !anchor_parent_is_nofollow_dir(registration_path) {
            return false;
        }
        let live_path = self.backend.data_root().join(ws_id);
        match tokio::try_join!(
            tokio::fs::canonicalize(registration_path),
            tokio::fs::canonicalize(live_path)
        ) {
            Ok((registration_target, live_target)) => registration_target == live_target,
            Err(_) => false,
        }
    }

    /// V1 detached-registration guard: `Some(Error)` when the registered path
    /// no longer resolves to the workspace's live subvolume, `None` when the
    /// registration is healthy and the caller may proceed.
    ///
    /// When a workspace symlink is deleted and the path recreated as a plain
    /// directory, V1 path-addressed ops would otherwise resolve the stale
    /// registry binding and silently operate on the old subvolume while the
    /// user reads/writes the replacement directory — snapshots containing
    /// none of the user's data, "successful" rollbacks the user never sees.
    /// Guarded (V2) requests enforce the same liveness contract via
    /// [`Self::registration_is_live`]. `recover_workspace` must not use this
    /// guard: it is the repair path this error points the operator at.
    pub(crate) async fn detached_registration_error(
        &self,
        workspace: &Arc<RwLock<WorkspaceState>>,
    ) -> Option<Response> {
        // The read guard must span the liveness probe: rollback swaps the live
        // subvolume (rename to `<ws_id>.rollback-tmp`, then create the
        // replacement) while holding the workspace write lock, so probing
        // unlocked can observe the transient gap and refuse a healthy
        // workspace. Mutation-capable callers already hold `lock_wsid` but
        // invoke this guard before taking the workspace write lock, preserving
        // the canonical lock order. V2 guarded checkpoint enforces the same
        // contract by probing under its workspace lock.
        let ws = workspace.read().await;
        let ws_id = ws.ws_id.clone();
        let registration_path = ws.path.clone();
        if self.registration_is_live(&ws_id, &registration_path).await {
            return None;
        }
        drop(ws);
        warn!(
            "workspace {} registration detached at {:?}; refusing operation — \
             run 'ws-ckpt recover -w {:?}' to restore",
            ws_id, registration_path, registration_path
        );
        // Distinguish the detach states so the operator knows whether
        // recover is safe or would clobber a replacement directory.
        let (cause, hint) = match tokio::fs::symlink_metadata(&registration_path).await {
            Err(_) => ("the registered path no longer exists", ""),
            Ok(meta) if !meta.file_type().is_symlink() => (
                "the registered path is no longer a workspace symlink",
                "\n  note: path is currently a regular directory — \
                 move or rename it before running recover to avoid data loss",
            ),
            Ok(_) => (
                "the registered symlink no longer points at the live workspace subvolume",
                "",
            ),
        };
        Some(Response::Error {
            code: ErrorCode::InternalError,
            message: format!(
                "workspace registered (ws_id={}) but {}; \
                 run 'ws-ckpt recover -w {}' to restore, then re-init{}",
                ws_id,
                cause,
                registration_path.display(),
                hint
            ),
        })
    }

    /// Distinguish user registration anchors from backend-owned storage paths.
    pub(crate) fn registration_path_is_internal(&self, path: &Path) -> anyhow::Result<bool> {
        let path = normalize_registration_path(path)?;
        let root = self.backend.data_root();
        let data_root = match std::fs::canonicalize(root) {
            Ok(root) => root,
            Err(error)
                if error.kind() == std::io::ErrorKind::NotFound
                    && matches!(std::fs::symlink_metadata(root), Err(ref err)
                    if err.kind() == std::io::ErrorKind::NotFound) =>
            {
                normalize_registration_path(root)?
            }
            Err(error) => {
                return Err(error).with_context(|| format!("resolve backend data root {root:?}"))
            }
        };
        Ok(path.starts_with(data_root) || path == normalize_registration_path(root)?)
    }

    /// Atomically register a unique workspace identity and normalized anchor.
    pub fn register_workspace(
        &self,
        ws_id: String,
        path: PathBuf,
        index: SnapshotIndex,
    ) -> anyhow::Result<()> {
        self.register_workspace_with_policy(ws_id, path, index, WorkspacePolicy::default(), false)
    }

    pub(crate) fn start_watcher_if_unredirected(&self, ws_id: &str, workspace_path: &Path) -> bool {
        if !anchor_parent_is_nofollow_dir(workspace_path) {
            warn!(
                "Skipping file watcher for workspace {}: saved parent of {:?} is missing or redirected through a symlink",
                ws_id, workspace_path
            );
            return false;
        }
        match WorkspaceWatcher::start(workspace_path) {
            Ok(watcher) => {
                self.register_watcher(ws_id.to_string(), watcher);
                true
            }
            Err(e) => {
                warn!(
                    "Failed to start file watcher for workspace {}: {}",
                    ws_id, e
                );
                false
            }
        }
    }

    fn path_matches_backend_storage(&self, cand: &Path) -> bool {
        let root = self.backend.data_root();
        let canon_root = std::fs::canonicalize(root).ok();
        let norm_root = normalize_registration_path(root).ok();
        cand == Path::new("/")
            || cand.starts_with(root)
            || canon_root.as_deref().is_some_and(|r| cand.starts_with(r))
            || norm_root.as_deref().is_some_and(|r| cand.starts_with(r))
    }

    fn ensure_canonical_anchor_external(&self, clean: &Path) -> anyhow::Result<()> {
        if clean.as_os_str().is_empty() || !clean.is_absolute() {
            anyhow::bail!("persisted workspace registration path {clean:?} must be absolute");
        }
        let norm_internal = normalize_registration_path(clean)
            .ok()
            .is_some_and(|n| self.path_matches_backend_storage(&n));
        let clean_internal = self.registration_path_is_internal(clean).unwrap_or(false);
        if self.path_matches_backend_storage(clean) || norm_internal || clean_internal {
            anyhow::bail!(
                "workspace registration anchor {clean:?} must be a user path outside backend storage"
            );
        }
        Ok(())
    }

    fn ensure_persisted_anchor_external(&self, path: &Path) -> anyhow::Result<()> {
        if path.as_os_str().is_empty() || !path.is_absolute() {
            anyhow::bail!("persisted workspace registration path {path:?} must be absolute");
        }
        if let Ok(clean) = validate_persisted_registration_path(path) {
            return self.ensure_canonical_anchor_external(&clean);
        }
        let collapsed_internal = lexically_collapse_abs_path(path)
            .is_some_and(|c| self.path_matches_backend_storage(&c));
        let norm_internal = normalize_registration_path(path)
            .ok()
            .is_some_and(|n| self.path_matches_backend_storage(&n));
        if path == Path::new("/") || collapsed_internal || norm_internal {
            anyhow::bail!(
                "workspace registration anchor {path:?} must be a user path outside backend storage"
            );
        }
        Ok(())
    }

    fn insert_workspace_entry(
        &self,
        ws_id: String,
        path: PathBuf,
        index: SnapshotIndex,
        policy: WorkspacePolicy,
        failsafe: bool,
    ) -> anyhow::Result<()> {
        let mut workspace = WorkspaceState {
            ws_id: ws_id.clone(),
            path: path.clone(),
            index,
            snapshot_order: BTreeSet::new(),
            policy,
            policy_failsafe: failsafe,
            policy_io_mu: Arc::new(Mutex::new(())),
            cleanup_index_pending_persist: false,
        };
        workspace.rebuild_snapshot_order();
        let state = Arc::new(RwLock::new(workspace));
        {
            let mut registry = self.registry.write().unwrap_or_else(|err| err.into_inner());
            if registry.workspaces.contains_key(&ws_id) {
                anyhow::bail!("workspace ID {ws_id:?} is already registered");
            }
            if let Some(existing) = registry.path_to_wsid.get(&path) {
                anyhow::bail!("workspace path {path:?} is already registered as {existing:?}");
            }
            registry.workspaces.insert(ws_id.clone(), state);
            registry.path_to_wsid.insert(path, ws_id);
        }
        self.config_notify.notify_waiters();
        self.advisory_notify.notify_one();
        Ok(())
    }

    fn resolve_persisted_registration_path(
        &self,
        ws_id: &str,
        raw_path: &Path,
        existing_index_anchor: Option<&Path>,
    ) -> anyhow::Result<PathBuf> {
        if raw_path.as_os_str().is_empty() || !raw_path.is_absolute() {
            anyhow::bail!("persisted workspace registration path {raw_path:?} must be absolute");
        }
        if raw_path == Path::new("/") {
            anyhow::bail!(
                "workspace registration anchor {raw_path:?} must be a user path outside backend storage"
            );
        }
        if let Ok(clean) = validate_persisted_registration_path(raw_path) {
            self.ensure_canonical_anchor_external(&clean)?;
            if anchor_parent_is_nofollow_dir(&clean) {
                return Ok(clean);
            }
        }

        // 1. Live subvolume identity proof: migrate healthy legacy registrations
        // (including `M/shortcut/../ws-ckpt-data/project` where `M/shortcut -> /work/real/tmp`,
        // `ws-ckpt-data/../parent/project`, `parent/tmp/../project`, or `alias/project`)
        // by judging the storage boundary against the proven real canonical anchor.
        let live_subvol = self.backend.data_root().join(ws_id);
        if raw_path.file_name().is_some() {
            if let (Ok(raw_target), Ok(live_target)) = (
                std::fs::canonicalize(raw_path),
                std::fs::canonicalize(&live_subvol),
            ) {
                if raw_target == live_target {
                    if let Ok(clean_anchor) = normalize_registration_path(raw_path)
                        .and_then(|c| validate_persisted_registration_path(&c))
                    {
                        self.ensure_canonical_anchor_external(&clean_anchor)?;
                        if anchor_parent_is_nofollow_dir(&clean_anchor)
                            && std::fs::canonicalize(&clean_anchor)
                                .is_ok_and(|target| target == live_target)
                        {
                            info!(
                                "Migrated legacy persisted workspace anchor for {}: {:?} -> {:?}",
                                ws_id, raw_path, clean_anchor
                            );
                            return Ok(clean_anchor);
                        }
                    }
                }
            }
        }

        // 2. Detached leaf proof via canonical index: prefer an unredirected parent chain,
        // or a resolved parent chain that lands on the exact canonical anchor in `index.json`
        // whose own parent directory chain has no symlinks and lies outside backend storage.
        let detached_candidate = resolve_unredirected_legacy_anchor(raw_path)
            .ok()
            .or_else(|| {
                let idx_clean = existing_index_anchor
                    .and_then(|idx| validate_persisted_registration_path(idx).ok())?;
                let resolved = normalize_registration_path(raw_path)
                    .and_then(|c| validate_persisted_registration_path(&c))
                    .ok()?;
                (resolved == idx_clean && anchor_parent_is_nofollow_dir(&resolved))
                    .then_some(resolved)
            });
        if let Some(clean_anchor) = detached_candidate {
            self.ensure_canonical_anchor_external(&clean_anchor)?;
            if existing_index_anchor
                .and_then(|idx| validate_persisted_registration_path(idx).ok())
                .is_some_and(|idx_clean| idx_clean == clean_anchor)
                && std::fs::symlink_metadata(&live_subvol).is_ok()
            {
                info!(
                    "Migrated detached legacy workspace anchor via verified index for {}: {:?} -> {:?}",
                    ws_id, raw_path, clean_anchor
                );
                return Ok(clean_anchor);
            }
        }

        // 3. Unprovable entry: fall back to conservative lexical + normalized boundary check.
        self.ensure_persisted_anchor_external(raw_path)?;
        Ok(raw_path.to_path_buf())
    }

    fn register_persisted_workspace_with_policy(
        &self,
        ws_id: String,
        path: PathBuf,
        mut index: SnapshotIndex,
        policy: WorkspacePolicy,
        failsafe: bool,
    ) -> anyhow::Result<()> {
        self.ensure_persisted_anchor_external(&path)?;
        if is_verified_canonical_anchor(&path)
            || (validate_persisted_registration_path(&index.workspace_path).is_err()
                && validate_persisted_registration_path(&path).is_ok())
        {
            index.workspace_path = path.clone();
        }
        self.insert_workspace_entry(ws_id, path, index, policy, failsafe)
    }

    /// Reject duplicate IDs or anchors without modifying either registry index.
    pub fn register_workspace_with_policy(
        &self,
        ws_id: String,
        path: PathBuf,
        mut index: SnapshotIndex,
        policy: WorkspacePolicy,
        failsafe: bool,
    ) -> anyhow::Result<()> {
        let path = normalize_registration_path(&path)?;
        if path == Path::new("/") || self.registration_path_is_internal(&path)? {
            anyhow::bail!("workspace registration anchor {path:?} must be a user path outside backend storage");
        }
        index.workspace_path = path.clone();
        if index.owner_uid.is_none() {
            use std::os::unix::fs::MetadataExt;
            index.owner_uid = std::fs::metadata(&path).ok().map(|meta| meta.uid());
        }
        self.insert_workspace_entry(ws_id, path, index, policy, failsafe)
    }

    /// Reload every `policy.toml` from disk into the in-memory state.
    /// Called by `handle_reload_config` so out-of-band edits are picked up
    /// by `ws-ckpt reload` / `systemctl reload`.
    ///
    /// Three invariants, each fixing a real bug:
    /// 1. **fs-serialize via `policy_io_mu`, not the ws RwLock**: a per-ws
    ///    narrow mutex (the same one PATCH/RESET take around save+commit) is
    ///    held across the disk read; the ws RwLock is taken only for the
    ///    few-microsecond memory commit. This still excludes any concurrent
    ///    SET stomp, but lets checkpoint/list/status keep running while the
    ///    blocking pool is busy. See [[ws-lock-no-fs-loops]].
    /// 2. **Blocking I/O on a worker**: `load_workspace_policy` is sync
    ///    `std::fs`; run it on a blocking thread so N reads don't starve
    ///    concurrent CLI requests.
    /// 3. **Strict error handling**: only `Missing` collapses to default;
    ///    a transient I/O / parse error must NOT erase live policy — we
    ///    keep it and `warn!`.
    ///
    /// Per-ws tasks run concurrently (capped by semaphore) so a 500-ws fleet
    /// doesn't serialize into a multi-second reload; invariant #1 still holds
    /// per task because `policy_io_mu` is per-ws, not shared.
    pub async fn reload_all_workspace_policies(&self) -> Vec<(String, String)> {
        // Cap to avoid flooding the blocking pool during reload.
        const RELOAD_CONCURRENCY: usize = 32;
        let sem = Arc::new(Semaphore::new(RELOAD_CONCURRENCY));

        let ws_ids = self.workspace_ids();
        let mut set = tokio::task::JoinSet::new();
        let mut workspace_by_task = HashMap::new();
        for ws_id in ws_ids {
            let arc = match self.get_by_wsid(&ws_id) {
                Some(a) => a,
                None => continue, // unregistered between snapshot and now
            };
            let dir = self.index_dir(&ws_id);
            let sem = Arc::clone(&sem);
            let task_ws_id = ws_id.clone();
            let abort_handle = set.spawn(async move {
                let _permit = sem.acquire_owned().await.expect("semaphore not closed");
                let result = Self::reload_one_workspace_policy_inner(&ws_id, dir, &arc).await;
                (ws_id, result)
            });
            workspace_by_task.insert(abort_handle.id(), task_ws_id);
        }

        let mut failures = Vec::new();
        // Drain so a panicking task can't abort the reload.
        while let Some(result) = set.join_next().await {
            match result {
                Ok((_ws_id, Ok(()))) => {}
                Ok((ws_id, Err(error))) => failures.push((ws_id, error)),
                Err(error) => {
                    let ws_id = workspace_by_task
                        .remove(&error.id())
                        .unwrap_or_else(|| "unknown".to_string());
                    warn!("reload: per-ws task panicked or was cancelled for {ws_id}: {error}");
                    failures.push((ws_id, format!("policy reload task failed: {error}")));
                }
            }
        }
        failures.sort_by(|a, b| a.0.cmp(&b.0));
        failures
    }

    /// Reload a single workspace's `policy.toml`. Returns `None` if the ws is
    /// no longer registered. Same write-lock-first invariant as the bulk path.
    pub async fn reload_workspace_policy(&self, ws_id: &str) -> Option<Result<(), String>> {
        let arc = self.get_by_wsid(ws_id)?;
        let dir = self.index_dir(ws_id);
        Some(Self::reload_one_workspace_policy_inner(ws_id, dir, &arc).await)
    }

    async fn reload_one_workspace_policy_inner(
        ws_id: &str,
        dir: PathBuf,
        arc: &Arc<RwLock<WorkspaceState>>,
    ) -> Result<(), String> {
        // (1) Tiny read lock: grab the per-ws fs serializer.
        let policy_io_mu = {
            let ws = arc.read().await;
            ws.policy_io_mu.clone()
        };

        // (2) Serialize against concurrent PATCH/RESET via the narrow per-ws
        //     mutex (same one PATCH/RESET hold around save+commit). This gives
        //     us the original "no SET stomp" guarantee without blocking
        //     checkpoint/list/status on a slow disk via the ws RwLock.
        let _io_guard = policy_io_mu.lock().await;

        // (3) Disk read on a blocking worker, with NO ws RwLock held.
        let policy_path = dir.join("policy.toml");
        let outcome = tokio::task::spawn_blocking(move || load_workspace_policy(&dir)).await;

        // (4) Tiny write lock to commit the in-memory result. Disk is the
        //     source of truth; this just brings memory in sync. PATCH/RESET
        //     can't have raced here because they're behind `policy_io_mu`.
        match outcome {
            // Successful read: real on-disk truth, drop any fail-safe marker.
            Ok(Ok(LoadPolicyOutcome::Missing)) => {
                let mut ws = arc.write().await;
                ws.policy = WorkspacePolicy::default();
                ws.policy_failsafe = false;
            }
            Ok(Ok(LoadPolicyOutcome::Loaded(p))) => {
                let mut ws = arc.write().await;
                ws.policy = p;
                ws.policy_failsafe = false;
            }
            Ok(Err(error)) => {
                warn!(
                    "reload: failed to load policy for {}: {}; preserving live in-memory policy",
                    ws_id, error
                );
                let message = match &error {
                    WsCkptError::Io(_) => format!("{}: {error}", policy_path.display()),
                    _ => error.to_string(),
                };
                return Err(message);
            }
            Err(error) => {
                warn!(
                    "reload: spawn_blocking joined with error for {}: {}; preserving live policy",
                    ws_id, error
                );
                return Err(format!(
                    "failed to join policy load task for {}: {error}",
                    policy_path.display()
                ));
            }
        }
        Ok(())
    }

    /// True iff at least one workspace's effective policy (local-or-global)
    /// would do work this tick. Lets `auto_cleanup_loop` decide whether to
    /// park. Subsumes the legacy global-only short-circuits by checking the
    /// merged policy of every ws, so a per-ws override that re-enables
    /// cleanup wins over a globally-off default.
    pub async fn any_ws_has_effective_cleanup(&self) -> bool {
        let cfg_snapshot = self.config_snapshot();
        for arc in self.all_workspaces() {
            let ws = arc.read().await;
            if !ws.policy.effective_for(&cfg_snapshot).is_disabled() {
                return true;
            }
        }
        false
    }

    pub async fn unregister_workspace(&self, ws_id: &str) {
        // Stop watcher if present. Drop it only after releasing the watcher
        // table: dropping the last handle on a path synchronously re-arms
        // overlapping roots, which can walk a large tree (#7592 review).
        let removed = self
            .watchers
            .lock()
            .ok()
            .and_then(|mut watchers| watchers.remove(ws_id));
        if let Some(w) = removed {
            w.stop();
        }
        {
            let mut registry = self.registry.write().unwrap_or_else(|err| err.into_inner());
            registry.workspaces.remove(ws_id);
            registry
                .path_to_wsid
                .retain(|_, registered_id| registered_id != ws_id);
        }
        // Symmetric with register: re-park/re-evaluate the
        // scheduler when a ws goes away. No-op when no one is parked.
        self.config_notify.notify_waiters();
        self.advisory_notify.notify_one();
    }

    /// Register a file watcher for a workspace.
    pub fn register_watcher(&self, ws_id: String, watcher: WorkspaceWatcher) {
        // The replaced handle drops outside the watcher table, like in
        // `unregister_workspace`.
        let replaced = self
            .watchers
            .lock()
            .ok()
            .and_then(|mut watchers| watchers.insert(ws_id, watcher));
        drop(replaced);
    }

    /// Whether a live, covered file watcher is registered for `ws_id`.
    /// Status exposes the degraded set so watcher loss is visible instead
    /// of silent (#7233). A handle whose survivor re-arm failed is NOT
    /// covered — its route is published but no kernel watch backs it, so
    /// reporting it as watched would hide exactly the silent
    /// change-detection loss this surface exists to name (#7592 review).
    pub fn has_watcher(&self, ws_id: &str) -> bool {
        self.watchers
            .lock()
            .map(|watchers| match watchers.get(ws_id) {
                Some(watch) => !watch.is_degraded(),
                None => false,
            })
            .unwrap_or(false)
    }

    /// Re-arm the write watcher for `ws_id` after the backend swapped the
    /// live subvolume behind the registration path (rollback). inotify
    /// watches inodes, not paths, so the old watch keeps observing the
    /// retired subvolume and the quiescence guard would be permanently
    /// inert for the rest of the daemon's lifetime.
    ///
    /// Returns whether a current watch is in place afterwards: `false`
    /// means the stored watch is known stale and re-arming failed, so
    /// quiescence cannot be established from it.
    pub fn rearm_watcher(&self, ws_id: &str, registration_path: &Path) -> bool {
        match WorkspaceWatcher::start(registration_path) {
            Ok(watcher) => {
                let covered = !watcher.is_degraded();
                self.register_watcher(ws_id.to_string(), watcher);
                covered
            }
            Err(e) => {
                warn!(
                    "failed to re-arm write watcher for {} after subvolume swap: {}",
                    ws_id, e
                );
                false
            }
        }
    }

    /// Swap the live tree with its old descriptors released. The pause
    /// restores coverage on both success and failure, before callers handle
    /// the backend result or update the index.
    pub(crate) async fn rollback_with_watcher(
        &self,
        ws_id: &str,
        registration_path: &Path,
        snapshot_id: &str,
        pause: crate::fs_watcher::RollbackWatchPause,
    ) -> anyhow::Result<PathBuf> {
        let result = self.backend.rollback(ws_id, snapshot_id).await;
        drop(pause);
        // Preserve the existing opportunity to install a watcher for a
        // workspace whose initial registration failed.
        if result.is_ok()
            && self
                .watchers
                .lock()
                .is_ok_and(|watchers| !watchers.contains_key(ws_id))
        {
            self.rearm_watcher(ws_id, registration_path);
        }
        result
    }

    /// True when the stored watch targets the inode currently behind the
    /// registration path. A missing path keeps the existing watch (the
    /// detached-registration guard already refuses operations there).
    fn watcher_target_is_current(&self, ws_id: &str, registration_path: &Path) -> bool {
        use std::os::unix::fs::MetadataExt;
        let watchers = match self.watchers.lock() {
            Ok(w) => w,
            Err(_) => return true,
        };
        let Some(w) = watchers.get(ws_id) else {
            return true;
        };
        match std::fs::metadata(registration_path) {
            Ok(meta) => w.target_identity() == (meta.dev(), meta.ino()),
            Err(_) => true, // cannot disprove; keep the watch
        }
    }

    /// True when the stored watcher for `ws_id` is degraded: its route is
    /// published but its kernel coverage is gone (a survivor re-arm failed
    /// after an overlapping release). Inode identity cannot detect this —
    /// the watched root can be renamed away, fail the re-arm, and have the
    /// SAME inode moved back — so the explicit mark is the only signal.
    fn watcher_route_degraded(&self, ws_id: &str) -> bool {
        self.watchers
            .lock()
            .map(|watchers| {
                watchers
                    .get(ws_id)
                    .map(|watch| watch.is_degraded())
                    .unwrap_or(false)
            })
            .unwrap_or(false)
    }

    /// Check if a workspace is quiescent: no write-relevant event for a
    /// full [`crate::fs_watcher::QUIET_WINDOW_MS`].
    ///
    /// `registration_path` is supplied by the guarded flows, which call this
    /// check while already holding the workspace's WRITE lock — for them the
    /// workspace's own read lock is permanently unavailable, so the heal
    /// path must not depend on it. Callers without the lock pass `None` and
    /// the heal uses the workspace state opportunistically.
    ///
    /// Returns [`Quiescence::Safe`] when no watcher is registered (the
    /// long-standing contract: registration alone gates the flows). A
    /// quiet period observed across a kernel-coverage interruption (a
    /// survivor re-arm under an overlapping release) never yields `Safe`:
    /// writes to directories the re-arm has not reached yet leave no
    /// event, so the observation is void (#7592 review).
    pub async fn check_workspace_quiescent(
        &self,
        ws_id: &str,
        registration_path: Option<&Path>,
    ) -> Quiescence {
        if self.watchers.lock().is_ok_and(|watchers| {
            watchers
                .get(ws_id)
                .is_some_and(WorkspaceWatcher::rollback_paused)
        }) {
            return Quiescence::MonitoringUnavailable;
        }
        // Defense in depth: rollback re-arms the watch proactively, but any
        // other path that replaced the live subvolume (or a failed re-arm)
        // would leave the watch on a dead inode — indistinguishable from a
        // healthy one by the watermark alone, since no events ever arrive.
        // Heal it before deciding.
        let heal_path = match registration_path {
            Some(path) => Some(path.to_path_buf()),
            // Lock-free callers only: guarded flows hold the write lock, so
            // their try_read would always fail and the heal would never run.
            None => self
                .get_by_wsid(ws_id)
                .and_then(|arc| arc.try_read().ok().map(|ws| ws.path.clone())),
        };
        if let Some(path) = heal_path {
            // Heal when the stored watch went stale OR when its route lost
            // kernel coverage (a failed survivor re-arm marked it
            // degraded). Identity alone cannot prove coverage: the root can
            // be renamed away while the re-arm fails and the SAME inode
            // moved back, leaving a permanently stale watermark behind
            // (#7592 review). A re-armed watcher is born "just active"
            // (`WorkspaceWatcher::start`), so the check below observes a
            // full quiet window before an already-active writer could slip
            // through unobserved.
            if (!self.watcher_target_is_current(ws_id, &path) || self.watcher_route_degraded(ws_id))
                && !self.rearm_watcher(ws_id, &path)
            {
                // The watch is known stale or degraded and re-arming
                // failed: monitoring is unavailable, so quiescence cannot
                // be established from the retired inode's (permanently
                // stale) watermark. Report that instead of assuming
                // quiescence.
                return Quiescence::MonitoringUnavailable;
            }
        }
        // Concurrent daemon operations on the same workspace (a heal
        // re-arming the watch while a sibling check observes) can void a
        // single window with our own registrations. Re-observe once before
        // failing closed; a walk that outlasts both waits still reports
        // activity, so #8448 stays fixed.
        const ATTEMPTS: u8 = 2;
        for attempt in 0..ATTEMPTS {
            let last_attempt = attempt + 1 == ATTEMPTS;
            // Sample the watcher without holding the table across `await`.
            // The registration evidence is instance-wide: one recursive walk
            // pauses delivery for every workspace, not just the one being
            // registered (#8448).
            let sampled = {
                let watchers = match self.watchers.lock() {
                    Ok(w) => w,
                    Err(_) => return Quiescence::Safe,
                };
                match watchers.get(ws_id) {
                    Some(w) => Some((
                        w.last_activity(),
                        w.quiescence_evidence(),
                        w.is_degraded(),
                        std::sync::Arc::clone(w.shared()),
                    )),
                    None => None,
                }
            };
            let Some((activity, evidence, degraded, shared)) = sampled else {
                return Quiescence::Safe;
            };
            // Test-only: force the "barrier replies between sampling and the
            // readiness check" interleaving.
            #[cfg(test)]
            shared.run_gate_sample_hook_for_test();
            // Monitoring is unavailable: quiescence cannot be established.
            if degraded {
                return Quiescence::MonitoringUnavailable;
            }
            // A barrier that never spawned leaves its walk uncovered; re-arm
            // it here so the gate recovers without waiting for another
            // directory event (#8494 review).
            shared.cover_pending_walk();
            // A walk pauses delivery for the shared instance, so the
            // watermark may stay stale only because its events are still
            // queued. A check must not decide during one (#8448); the retry
            // above covers a walk that is our own sibling operation
            // finishing.
            if crate::fs_watcher::delivery_paused(&shared) {
                if last_attempt {
                    return Quiescence::Writing;
                }
                continue;
            }
            let still_current =
                || self.quiescence_observation_still_current(ws_id, &activity, &evidence);
            // The settle state is read at the shortcut, not from the sample:
            // a barrier that replied after we sampled must still disable the
            // idle shortcut (#9777 review).
            match crate::fs_watcher::observe_once(
                &activity,
                || shared.delivery_settling(),
                still_current,
            )
            .await
            {
                crate::fs_watcher::ObservationAttempt::Quiet => {
                    // A silent window is evidence only when the shared event
                    // loop answers a control message: under CPU starvation
                    // the forwarder can be starved for the whole window while
                    // writes queue up, and trusting that silence would report
                    // a live workspace as quiescent.
                    // Liveness alone is not drain: the proof also re-checks
                    // the watermark after its reply settles, so events that
                    // were queued behind the control message fail the window.
                    let proven = crate::fs_watcher::prove_delivery_settled(&shared, || {
                        crate::fs_watcher::quiescent_after(
                            activity.load(std::sync::atomic::Ordering::Acquire),
                            crate::fs_watcher::activity_now_ms(),
                        ) && still_current()
                    })
                    .await;
                    if proven {
                        return Quiescence::Safe;
                    }
                    if last_attempt {
                        return Quiescence::Writing;
                    }
                }
                crate::fs_watcher::ObservationAttempt::Active => return Quiescence::Writing,
                // The window overlapped a write, a registration walk, or a
                // coverage change: its silence proves nothing (#7592, #8448).
                crate::fs_watcher::ObservationAttempt::Unstable => {
                    if last_attempt {
                        return Quiescence::Writing;
                    }
                }
            }
        }
        // The loop only exits by returning; keep the type checker honest.
        Quiescence::Writing
    }

    /// Whether the observation that sampled `observed` is still valid: the
    /// watcher was not replaced or unregistered, and its coverage and the
    /// instance's delivery state did not change. `false` means the observed
    /// silence proves nothing.
    fn quiescence_observation_still_current(
        &self,
        ws_id: &str,
        observed: &std::sync::Arc<std::sync::atomic::AtomicU64>,
        evidence: &crate::fs_watcher::QuiescenceEvidence,
    ) -> bool {
        let watchers = match self.watchers.lock() {
            Ok(w) => w,
            // The watcher table is permanently unavailable: cannot prove
            // the observation stayed valid — fail closed.
            Err(_) => return false,
        };
        match watchers.get(ws_id) {
            // The watcher vanished mid-observation (unregister racing the
            // check): the observed watermark belongs to a retired handle.
            None => false,
            Some(w) => {
                // A concurrent heal replaced the watcher: the observed
                // watermark is retired, and its silence proves nothing.
                std::sync::Arc::ptr_eq(&w.last_activity(), observed)
                    && w.quiescence_evidence_is_current(*evidence)
            }
        }
    }

    pub async fn rebuild_from_disk(
        config: DaemonConfig,
        backend: Arc<dyn StorageBackend>,
        state_dir: PathBuf,
    ) -> anyhow::Result<Self> {
        let state = Self::new(config.clone(), backend, state_dir);

        // Discover workspaces from both `state_dir/indexes` (registered
        // workspaces, including ones with zero snapshots or no snapshot dir
        // yet) and `backend.snapshots_root()` (so unindexed buckets still
        // surface a warning instead of disappearing silently).
        let indexes_dir = state.state_dir.join(INDEXES_DIR);
        let snapshots_dir = state.backend.snapshots_root().to_path_buf();
        let mut ws_ids = BTreeSet::new();

        collect_workspace_dir_ids(
            &indexes_dir,
            "indexes",
            Some(UNREGISTERED_INDEX_SUFFIX),
            &mut ws_ids,
        )
        .await?;
        collect_workspace_dir_ids(&snapshots_dir, "snapshots", None, &mut ws_ids).await?;

        let journaled = crate::workspace_actions::journaled_reserved_paths(&state).await?;
        for ws_id in ws_ids {
            Self::rebuild_single_workspace(&state, &ws_id, &journaled).await?;
        }

        let (restored_forks, unresolved_forks) =
            crate::fork_recovery::restore_pending(&state).await?;
        crate::lineage::reconcile_with_unresolved(&state, &unresolved_forks).await?;
        crate::workspace_actions::resume(&state).await?;
        crate::fork_recovery::commit_restored(&state, restored_forks).await;
        Ok(state)
    }

    async fn rebuild_single_workspace(
        state: &Self,
        ws_id: &str,
        journaled: &[(String, PathBuf)],
    ) -> anyhow::Result<()> {
        let index_dir = state.index_dir(ws_id);
        let snap_dir = state.backend.snapshots_root().join(ws_id);

        let index_path = index_dir.join(INDEX_FILE);
        let index_content = match tokio::fs::read_to_string(&index_path).await {
            Ok(c) => c,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                let archive =
                    index_dir.with_file_name(format!("{ws_id}{UNREGISTERED_INDEX_SUFFIX}"));
                match tokio::fs::symlink_metadata(&archive).await {
                    Ok(meta) if meta.is_dir() => {
                        debug!(
                            "Skipping unregistered workspace {} (retained archive at {:?})",
                            ws_id, archive
                        );
                    }
                    Ok(_) => {
                        warn!("Failed to read {:?}: {}", index_path, e);
                    }
                    Err(arch_err) if arch_err.kind() == std::io::ErrorKind::NotFound => {
                        warn!("Failed to read {:?}: {}", index_path, e);
                    }
                    Err(arch_err) => {
                        return Err(anyhow::Error::new(arch_err).context(format!(
                            "Failed to inspect archive {:?} while checking missing {:?}",
                            archive, index_path
                        )));
                    }
                }
                return Ok(());
            }
            Err(e) => {
                return Err(anyhow::Error::new(e).context(format!(
                    "Failed to read index {:?} for workspace {}",
                    index_path, ws_id
                )));
            }
        };

        let mut index: SnapshotIndex = match serde_json::from_str(&index_content) {
            Ok(idx) => idx,
            Err(e) => {
                warn!("Failed to parse {:?}: {}", index_path, e);
                return Ok(());
            }
        };

        if crate::fork_recovery::has_pending_marker(&index_dir).with_context(|| {
            format!("Failed to inspect pending fork marker in {index_dir:?} for workspace {ws_id}")
        })? {
            if let Err(error) = crate::fork_recovery::verify_pending_for_rebuild(
                state,
                ws_id,
                &index.workspace_path,
                journaled,
            )
            .await
            {
                warn!(
                    "Pending fork {ws_id} left untouched, inspect {index_dir:?} before restarting: {error:#}"
                );
                return Ok(());
            }
        }

        let workspace_path = match state.resolve_persisted_registration_path(
            ws_id,
            &index.workspace_path,
            Some(index.workspace_path.as_path()),
        ) {
            Ok(path) => path,
            Err(e) => {
                warn!("Failed to rebuild workspace {}: {}", ws_id, e);
                return Ok(());
            }
        };
        if validate_persisted_registration_path(&workspace_path).is_ok()
            && index.workspace_path != workspace_path
        {
            index.workspace_path = workspace_path.clone();
        }

        // If loaded index has no snapshots, try rebuilding from filesystem
        let index = if index.snapshots.is_empty() {
            match index_store::rebuild_from_fs(&snap_dir, workspace_path.clone()).await {
                Ok(mut rebuilt) if !rebuilt.snapshots.is_empty() => {
                    // Filesystem recovery reconstructs snapshot metadata only;
                    // retained guarded receipts and owner identity must survive the rebuild.
                    rebuilt.owner_uid = index.owner_uid;
                    rebuilt.governed_evidence = index.governed_evidence.clone();
                    rebuilt.guarded_rollbacks = index.guarded_rollbacks.clone();
                    info!(
                        "Rebuilt {} snapshot(s) from filesystem for {}",
                        rebuilt.snapshots.len(),
                        ws_id
                    );
                    // Persist rebuilt index. A failed save leaves the empty
                    // on-disk index diverging from the in-memory one, so the
                    // same rebuild repeats on every restart until it
                    // succeeds — surface it instead of dropping it silently.
                    if let Err(error) = index_store::save(&index_dir, &rebuilt).await {
                        warn!(
                            "Failed to persist rebuilt index for {}: {error:#}; \
                             rebuild will repeat on next restart",
                            ws_id
                        );
                    }
                    rebuilt
                }
                Ok(_) => index,
                Err(e)
                    if io_error_kind(&e)
                        .is_some_and(|kind| kind != std::io::ErrorKind::NotFound) =>
                {
                    return Err(e.context(format!(
                        "Failed to scan snapshot directory {:?} for workspace {}",
                        snap_dir, ws_id
                    )));
                }
                Err(e) if io_error_kind(&e) == Some(std::io::ErrorKind::NotFound) => index,
                Err(e) => {
                    warn!(
                        "Failed to rebuild snapshots from {:?} for {}: {e:#}",
                        snap_dir, ws_id
                    );
                    index
                }
            }
        } else {
            index
        };
        let mut index = index;
        backfill_and_persist_legacy_owner_uid(&index_dir, &workspace_path, ws_id, &mut index).await;

        info!("Restored workspace {} -> {:?}", ws_id, workspace_path);
        // Shared fail-safe helper; same `(policy, failsafe)` semantics as
        // every other register entry. See [[ws-failsafe]].
        let (policy, failsafe) = load_workspace_policy_with_failsafe(&index_dir, ws_id, "rebuild");
        if let Err(e) = state.register_persisted_workspace_with_policy(
            ws_id.to_string(),
            workspace_path.clone(),
            index,
            policy,
            failsafe,
        ) {
            warn!("Failed to rebuild workspace {}: {}", ws_id, e);
            return Ok(());
        }
        // Start file watcher for write-lock detection only when parent has no symlink.
        let _ = state.start_watcher_if_unredirected(ws_id, &workspace_path);

        Ok(())
    }

    pub fn all_workspaces(&self) -> Vec<Arc<RwLock<WorkspaceState>>> {
        self.registry
            .read()
            .unwrap_or_else(|err| err.into_inner())
            .workspaces
            .values()
            .cloned()
            .collect()
    }

    /// Cross-workspace snapshot lookup by exact ID.
    /// Returns `(workspace_path, snapshot_id)` if exactly one match is found.
    pub async fn resolve_snapshot_globally(&self, snapshot_ref: &str) -> Option<(String, String)> {
        let mut found: Vec<(String, String)> = Vec::new();

        for workspace in self.all_workspaces() {
            let ws = workspace.read().await;
            if ws.index.snapshots.contains_key(snapshot_ref) {
                let ws_path = ws.path.to_string_lossy().to_string();
                found.push((ws_path, snapshot_ref.to_string()));
            }
        }

        if found.len() == 1 {
            Some(found.into_iter().next().unwrap())
        } else {
            None
        }
    }

    /// Collect summary information about all registered workspaces. Awaits the
    /// read lock so the result reflects real path/snapshot_count even when a
    /// ws is held under a write lock.
    pub async fn get_all_workspace_info(&self) -> Vec<WorkspaceInfo> {
        let mut out = Vec::new();
        for arc in self.all_workspaces() {
            let state = arc.read().await;
            out.push(WorkspaceInfo {
                ws_id: state.ws_id.clone(),
                path: state.path.to_string_lossy().to_string(),
                snapshot_count: state.index.snapshots.len() as u32,
            });
        }
        out
    }
}

fn io_error_kind(err: &anyhow::Error) -> Option<std::io::ErrorKind> {
    err.chain()
        .find_map(|cause| cause.downcast_ref::<std::io::Error>())
        .map(std::io::Error::kind)
}

trait DirEntrySource {
    async fn next_dir_entry(&mut self) -> anyhow::Result<Option<(std::ffi::OsString, bool)>>;
}

struct ReadDirSource<'a> {
    read_dir: tokio::fs::ReadDir,
    dir: &'a Path,
    label: &'a str,
}

impl DirEntrySource for ReadDirSource<'_> {
    async fn next_dir_entry(&mut self) -> anyhow::Result<Option<(std::ffi::OsString, bool)>> {
        loop {
            let entry = match self.read_dir.next_entry().await {
                Ok(Some(entry)) => entry,
                Ok(None) => return Ok(None),
                Err(e) => {
                    return Err(anyhow::Error::new(e).context(format!(
                        "Failed to read {} directory entry in {:?}",
                        self.label, self.dir
                    )));
                }
            };
            let path = entry.path();
            let file_type = match entry.file_type().await {
                Ok(ft) => ft,
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
                Err(e) => {
                    return Err(anyhow::Error::new(e)
                        .context(format!("Failed to read file type for {:?}", path)));
                }
            };
            return Ok(Some((entry.file_name(), file_type.is_dir())));
        }
    }
}

async fn collect_workspace_dir_ids_from_source(
    dir: &Path,
    label: &str,
    skip_suffix: Option<&str>,
    ws_ids: &mut BTreeSet<String>,
    source: &mut impl DirEntrySource,
) -> anyhow::Result<()> {
    while let Some((file_name, is_dir)) = source.next_dir_entry().await? {
        if !is_dir {
            continue;
        }
        match file_name.into_string() {
            Ok(ws_id) => {
                if skip_suffix.is_some_and(|suffix| ws_id.ends_with(suffix)) {
                    debug!(
                        "Skipping archived {} directory {:?} in {:?}",
                        label, ws_id, dir
                    );
                    continue;
                }
                ws_ids.insert(ws_id);
            }
            Err(raw) => {
                warn!(
                    "Skipping non-UTF-8 workspace directory name {:?} in {:?}",
                    raw, dir
                );
            }
        }
    }
    Ok(())
}

/// Collect direct child directory names (excluding symlinks and files) from a
/// workspace root directory into `ws_ids`. Missing roots (`NotFound`) are
/// skipped; all other directory open or entry-read I/O errors fail closed so
/// startup aborts instead of committing a partial manifest.
async fn collect_workspace_dir_ids(
    dir: &Path,
    label: &str,
    skip_suffix: Option<&str>,
    ws_ids: &mut BTreeSet<String>,
) -> anyhow::Result<()> {
    let read_dir = match tokio::fs::read_dir(dir).await {
        Ok(rd) => rd,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            warn!("Could not read {} directory {:?}: {}", label, dir, e);
            return Ok(());
        }
        Err(e) => {
            return Err(anyhow::Error::new(e)
                .context(format!("Failed to read {} directory {:?}", label, dir)));
        }
    };

    let mut source = ReadDirSource {
        read_dir,
        dir,
        label,
    };
    collect_workspace_dir_ids_from_source(dir, label, skip_suffix, ws_ids, &mut source).await
}

/// Backfill `owner_uid` from the live workspace directory for legacy indexes
/// written before owner persistence existed, and immediately persist the
/// updated index so an abnormal exit before the next write (combined with a
/// missing live workspace on restart) does not lose the recovered owner.
async fn backfill_and_persist_legacy_owner_uid(
    index_dir: &Path,
    workspace_path: &Path,
    ws_id: &str,
    index: &mut SnapshotIndex,
) {
    if index.owner_uid.is_some() {
        return;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if let Some(uid) = std::fs::metadata(workspace_path)
            .ok()
            .map(|meta| meta.uid())
        {
            index.owner_uid = Some(uid);
            if let Err(error) = index_store::save(index_dir, index).await {
                warn!(
                    "Failed to persist backfilled owner_uid for {}: {error:#}; \
                     backfill will repeat on next restart",
                    ws_id
                );
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ws_ckpt_common::{
        save_workspace_policy, CleanupRetention, DaemonConfig, GuardedCheckpointEvidenceV2,
        GuardedCheckpointOutcomeV2, SnapshotIndex, SnapshotMeta, WorkspaceGenerationTokenV2,
    };

    fn test_backend() -> Arc<dyn StorageBackend> {
        Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            PathBuf::from("/tmp/test-mount"),
            PathBuf::from("/tmp/test.img"),
        ))
    }

    fn test_config() -> DaemonConfig {
        DaemonConfig {
            mount_path: PathBuf::from("/tmp/test-mount"),
            socket_path: PathBuf::from("/tmp/test.sock"),
            log_level: "info".to_string(),
            auto_cleanup: false,
            auto_cleanup_keep: CleanupRetention::Count(20),
            auto_cleanup_interval_secs: 86_400,
            health_check_interval_secs: 300,
            backend_type: "auto".to_string(),
            btrfs_mount: None,
            img_size: 30,
            img_max_percent: 40.0,
            min_free_bytes: 512 * 1024 * 1024,
            min_free_percent: 1.0,
        }
    }

    fn test_state_dir() -> PathBuf {
        PathBuf::from("/tmp/test-state")
    }

    #[tokio::test]
    async fn health_advisory_failures_preserve_sample_without_extending_freshness() {
        let temp = tempfile::tempdir().unwrap();
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        state
            .register_workspace(
                "ws-busy".into(),
                temp.path().to_path_buf(),
                SnapshotIndex::new(temp.path().to_path_buf()),
            )
            .unwrap();
        let workspace = state.get_by_wsid("ws-busy").unwrap();
        let write_guard = workspace.write().await;
        assert!(state
            .refresh_health_advisory_with_timeout(std::time::Duration::from_millis(20))
            .await
            .is_err());
        assert!(state.health_advisory_snapshot().is_none());

        state.seed_health_advisory_snapshot(2, 100, 95, std::time::Duration::from_secs(20));
        let original = state.advisory_cache.read().unwrap().unwrap();
        for _ in 0..2 {
            assert!(state
                .refresh_health_advisory_with_timeout(std::time::Duration::from_millis(20))
                .await
                .is_err());
            let retained = state.advisory_cache.read().unwrap().unwrap();
            assert_eq!(retained.refreshed_at, original.refreshed_at);
            assert_eq!(retained.over_limit_workspace_count, 2);
            assert_eq!((retained.fs_total_bytes, retained.fs_used_bytes), (100, 95));
            assert!(state.health_advisory_snapshot().is_some());
        }
        drop(write_guard);

        let _refresh_guard = state.advisory_refresh_lock.lock().await;
        assert!(state
            .refresh_health_advisory_with_timeout(std::time::Duration::from_millis(1))
            .await
            .is_err());
        assert_eq!(
            state.advisory_cache.read().unwrap().unwrap().refreshed_at,
            original.refreshed_at
        );

        state.seed_health_advisory_snapshot(2, 100, 95, std::time::Duration::from_secs(601));
        let expired_at = state.advisory_cache.read().unwrap().unwrap().refreshed_at;
        assert!(state
            .refresh_health_advisory_with_timeout(std::time::Duration::from_millis(1))
            .await
            .is_err());
        assert_eq!(
            state.advisory_cache.read().unwrap().unwrap().refreshed_at,
            expired_at
        );
        assert!(state.health_advisory_snapshot().is_none());
    }

    #[test]
    fn new_state_has_empty_workspaces() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        assert!(state.all_workspaces().is_empty());
    }

    #[tokio::test]
    async fn failed_survivor_rearm_is_not_reported_healthy_or_quiescent() {
        // #7592 second review: watch an outer root plus a nested root,
        // rename the nested directory away, then drop the outer handle —
        // the survivor re-arm of the nested root fails with NotFound. Its
        // route and watcher handle stay registered, so the workspace used
        // to look healthy (has_watcher) AND quiescent while its kernel
        // coverage was gone; moving the SAME inode back keeps the recorded
        // (dev, ino) identity matching, so the heal path never retried.
        let outer = tempfile::tempdir().unwrap();
        let nested = outer.path().join("nested-ws");
        std::fs::create_dir(&nested).unwrap();
        let outer_watcher = crate::fs_watcher::WorkspaceWatcher::start(outer.path()).unwrap();
        let nested_watcher = crate::fs_watcher::WorkspaceWatcher::start(&nested).unwrap();

        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        state.register_watcher("ws-nested".to_string(), nested_watcher);

        let moved = outer.path().join("moved-ws");
        std::fs::rename(&nested, &moved).unwrap();
        drop(outer_watcher); // survivor re-arm of `nested` fails: path missing

        // RED: the failed re-arm must not leave the workspace looking
        // healthy — it has no kernel coverage.
        assert!(
            !state.has_watcher("ws-nested"),
            "a watcher whose survivor re-arm failed has no kernel coverage; the health \
             surface must name it as running without a watcher"
        );

        // Move the SAME inode back: the recorded (dev, ino) still matches,
        // so only the degraded mark can force the heal to retry.
        std::fs::rename(&moved, &nested).unwrap();

        // RED: an active writer must not look quiescent through the dead
        // watch.
        let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let writer = {
            let stop = std::sync::Arc::clone(&stop);
            let path = nested.join("writer.log");
            std::thread::spawn(move || {
                use std::io::Write as _;
                let mut held = std::fs::OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(&path)
                    .unwrap();
                while !stop.load(std::sync::atomic::Ordering::Acquire) {
                    let _ = held.write_all(b"data");
                    std::thread::sleep(std::time::Duration::from_millis(10));
                }
            })
        };
        let quiescence = state
            .check_workspace_quiescent("ws-nested", Some(&nested))
            .await;
        stop.store(true, std::sync::atomic::Ordering::Release);
        writer.join().unwrap();
        assert!(
            !matches!(quiescence, Quiescence::Safe),
            "quiescence must not be established through a watch whose re-arm failed \
             (got {quiescence:?})"
        );

        // After the heal the workspace is covered again and reports healthy.
        assert!(
            state.has_watcher("ws-nested"),
            "the healed re-registration must restore watcher health"
        );
    }

    #[tokio::test]
    async fn quiescence_observed_across_a_coverage_interruption_is_void() {
        // #7592 fourth review (P1): dropping an overlapping handle
        // interrupts the survivor's kernel coverage for the whole
        // recursive re-arm. A quiescence check that entered its quiet
        // period while the route still looked healthy used to trust the
        // watermark's silence: writes to directories the re-arm had not
        // reached yet (here: the entire tree, because the re-arm of the
        // renamed-away root failed) leave no event, so the check could
        // return Safe mid-interruption. The Safe decision must account
        // for coverage changes during the observation, not just the
        // initial degraded check.
        let outer = tempfile::tempdir().unwrap();
        let nested = outer.path().join("nested-ws");
        std::fs::create_dir(&nested).unwrap();
        let outer_watcher = crate::fs_watcher::WorkspaceWatcher::start(outer.path()).unwrap();
        let nested_watcher = crate::fs_watcher::WorkspaceWatcher::start(&nested).unwrap();
        let observed = nested_watcher.last_activity();
        let armed = observed.load(std::sync::atomic::Ordering::Acquire);

        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        state.register_watcher("ws-nested".to_string(), nested_watcher);

        // An active writer makes the workspace genuinely busy, so the
        // check must run the full quiet-period observation instead of
        // taking the idle shortcut.
        let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let writer = {
            let stop = std::sync::Arc::clone(&stop);
            let path = nested.join("writer.log");
            std::thread::spawn(move || {
                use std::io::Write as _;
                let mut held = std::fs::OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(&path)
                    .unwrap();
                while !stop.load(std::sync::atomic::Ordering::Acquire) {
                    let _ = held.write_all(b"data");
                    std::thread::sleep(std::time::Duration::from_millis(10));
                }
            })
        };
        // Gate: wait until the writer is OBSERVED before starting the
        // check, so the observation is guaranteed to be in progress when
        // the interruption begins.
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
        while observed.load(std::sync::atomic::Ordering::Acquire) <= armed {
            assert!(
                std::time::Instant::now() < deadline,
                "the nested watcher never observed the writer"
            );
            std::thread::sleep(std::time::Duration::from_millis(10));
        }

        // The check runs concurrently; the interruption happens well
        // inside its quiet-period sleep: rename the nested root away, drop
        // the outer handle (survivor stamp + unwatch + failed re-arm of the
        // now-missing path), then move it back. The writer keeps writing
        // the whole time — into a tree nothing watches anymore.
        let state = std::sync::Arc::new(state);
        let check = {
            let state = std::sync::Arc::clone(&state);
            let registration_path = nested.clone();
            tokio::spawn(async move {
                state
                    .check_workspace_quiescent("ws-nested", Some(&registration_path))
                    .await
            })
        };
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        let moved = outer.path().join("moved-ws");
        std::fs::rename(&nested, &moved).unwrap();
        drop(outer_watcher); // survivor re-arm of `nested` fails: path missing
        std::fs::rename(&moved, &nested).unwrap();

        let quiescence = check.await.unwrap();
        stop.store(true, std::sync::atomic::Ordering::Release);
        writer.join().unwrap();
        assert!(
            !matches!(quiescence, Quiescence::Safe),
            "a quiet period observed across a coverage interruption proves nothing; \
             the check must not return Safe (got {quiescence:?})"
        );
    }

    #[tokio::test]
    async fn filesystem_rebuild_preserves_guarded_evidence() {
        let temp = tempfile::tempdir().unwrap();
        let workspace_path = temp.path().join("workspace");
        std::fs::create_dir(&workspace_path).unwrap();
        let state_dir = temp.path().join("state");
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            temp.path().join("mount"),
            temp.path().join("test.img"),
        ));
        let index_dir = state_dir.join(INDEXES_DIR).join("ws-abcdef");
        let snap_dir = backend.snapshots_root().join("ws-abcdef");

        let mut index = SnapshotIndex::new(workspace_path.clone());
        index.governed_evidence.insert(
            "skipped-1".to_string(),
            GuardedCheckpointEvidenceV2 {
                ws_id: "ws-abcdef".to_string(),
                registered_path: workspace_path.to_string_lossy().into_owned(),
                generation: WorkspaceGenerationTokenV2::from_bytes([1; 32]),
                checkpoint_id: "skipped-1".to_string(),
                operation_digest: [2; 32],
                caller_uid: 1000,
                outcome: GuardedCheckpointOutcomeV2::Skipped {
                    reason: "empty".to_string(),
                },
            },
        );
        crate::index_store::save(&index_dir, &index).await.unwrap();
        std::fs::create_dir_all(snap_dir.join("orphan-snapshot")).unwrap();

        let state = DaemonState::new(test_config(), backend, state_dir);
        DaemonState::rebuild_single_workspace(&state, "ws-abcdef", &[])
            .await
            .unwrap();

        let restored = state.get_by_wsid("ws-abcdef").expect("rebuilt workspace");
        let restored = restored.read().await;
        assert!(restored.index.snapshots.contains_key("orphan-snapshot"));
        assert!(restored.index.governed_evidence.contains_key("skipped-1"));
        assert!(!snap_dir.join(INDEX_FILE).exists());
    }

    #[tokio::test]
    async fn rebuild_from_disk_reads_and_persists_split_index_dir() {
        let temp = tempfile::tempdir().unwrap();
        let workspace_path = temp.path().join("workspace");
        std::fs::create_dir(&workspace_path).unwrap();
        let state_dir = temp.path().join("state");
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            temp.path().join("mount"),
            temp.path().join("test.img"),
        ));
        let ws_id = "ws-abcdef";
        let index_dir = state_dir.join(INDEXES_DIR).join(ws_id);
        let snap_dir = backend.snapshots_root().join(ws_id);
        std::fs::create_dir_all(snap_dir.join("orphan-snapshot")).unwrap();

        let mut index = SnapshotIndex::new(workspace_path.clone());
        index.governed_evidence.insert(
            "skipped-1".to_string(),
            GuardedCheckpointEvidenceV2 {
                ws_id: ws_id.to_string(),
                registered_path: workspace_path.to_string_lossy().into_owned(),
                generation: WorkspaceGenerationTokenV2::from_bytes([1; 32]),
                checkpoint_id: "skipped-1".to_string(),
                operation_digest: [2; 32],
                caller_uid: 1000,
                outcome: GuardedCheckpointOutcomeV2::Skipped {
                    reason: "empty".to_string(),
                },
            },
        );
        index.guarded_rollbacks.insert(
            "rb-1".to_string(),
            ws_ckpt_common::GuardedRollbackEvidenceV2 {
                ws_id: ws_id.to_string(),
                registered_path: workspace_path.to_string_lossy().into_owned(),
                expected_generation: WorkspaceGenerationTokenV2::from_bytes([3; 32]),
                target_snapshot_id: "orphan-snapshot".to_string(),
                expected_diff_digest: [4; 32],
                operation_id: "rb-1".to_string(),
                operation_digest: [5; 32],
                caller_uid: 1000,
                outcome: ws_ckpt_common::GuardedRollbackOutcomeV2::Started,
            },
        );
        // Leave owner_uid unset to verify legacy backfill writes to index_dir.
        index.owner_uid = None;
        crate::index_store::save(&index_dir, &index).await.unwrap();
        save_workspace_policy(
            &index_dir,
            &WorkspacePolicy {
                auto_cleanup: Some(false),
                auto_cleanup_keep: Some(CleanupRetention::Count(7)),
            },
        )
        .unwrap();

        let state = DaemonState::rebuild_from_disk(test_config(), backend, state_dir.clone())
            .await
            .unwrap();

        let restored = state.get_by_wsid(ws_id).expect("rebuilt workspace");
        let restored = restored.read().await;
        assert!(restored.index.snapshots.contains_key("orphan-snapshot"));
        assert!(restored.index.governed_evidence.contains_key("skipped-1"));
        assert!(restored.index.guarded_rollbacks.contains_key("rb-1"));
        assert_eq!(restored.policy.auto_cleanup, Some(false));
        assert_eq!(
            restored.policy.auto_cleanup_keep,
            Some(CleanupRetention::Count(7))
        );
        #[cfg(unix)]
        let expected_uid = {
            use std::os::unix::fs::MetadataExt;
            Some(std::fs::metadata(&workspace_path).unwrap().uid())
        };
        #[cfg(unix)]
        assert_eq!(restored.index.owner_uid, expected_uid);

        let persisted: SnapshotIndex =
            serde_json::from_str(&std::fs::read_to_string(index_dir.join(INDEX_FILE)).unwrap())
                .unwrap();
        assert!(persisted.snapshots.contains_key("orphan-snapshot"));
        assert!(persisted.governed_evidence.contains_key("skipped-1"));
        assert!(persisted.guarded_rollbacks.contains_key("rb-1"));
        #[cfg(unix)]
        assert_eq!(persisted.owner_uid, expected_uid);
        assert!(
            !snap_dir.join(INDEX_FILE).exists(),
            "rebuild_from_disk must never write index.json into snapshots_root"
        );
    }

    #[tokio::test]
    async fn rebuild_from_disk_preserves_workspaces_without_snapshots() {
        let temp = tempfile::tempdir().unwrap();
        let state_dir = temp.path().join("state");
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            temp.path().join("mount"),
            temp.path().join("test.img"),
        ));

        let ws_empty_dir = temp.path().join("ws-empty-path");
        let ws_absent_dir = temp.path().join("ws-absent-path");
        std::fs::create_dir(&ws_empty_dir).unwrap();
        std::fs::create_dir(&ws_absent_dir).unwrap();

        let empty_index_dir = state_dir.join(INDEXES_DIR).join("ws-empty");
        let absent_index_dir = state_dir.join(INDEXES_DIR).join("ws-absent");
        std::fs::create_dir_all(backend.snapshots_root().join("ws-empty")).unwrap();

        let mut empty_index = SnapshotIndex::new(ws_empty_dir.clone());
        empty_index.owner_uid = Some(1234);
        let mut absent_index = SnapshotIndex::new(ws_absent_dir.clone());
        absent_index.owner_uid = Some(5678);

        crate::index_store::save(&empty_index_dir, &empty_index)
            .await
            .unwrap();
        crate::index_store::save(&absent_index_dir, &absent_index)
            .await
            .unwrap();

        let state = DaemonState::rebuild_from_disk(test_config(), backend.clone(), state_dir)
            .await
            .unwrap();

        let empty = state
            .get_by_wsid("ws-empty")
            .expect("workspace with empty snapshot dir must be preserved");
        assert!(empty.read().await.index.snapshots.is_empty());
        assert_eq!(empty.read().await.index.owner_uid, Some(1234));
        assert!(!backend
            .snapshots_root()
            .join("ws-empty")
            .join(INDEX_FILE)
            .exists());

        let absent = state
            .get_by_wsid("ws-absent")
            .expect("workspace with absent snapshot dir must be preserved");
        assert!(absent.read().await.index.snapshots.is_empty());
        assert_eq!(absent.read().await.index.owner_uid, Some(5678));
    }

    #[tokio::test]
    async fn rebuild_from_disk_recovers_index_when_snapshots_root_missing() {
        let temp = tempfile::tempdir().unwrap();
        let state_dir = temp.path().join("state");
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            temp.path().join("mount"),
            temp.path().join("test.img"),
        ));
        assert!(!backend.snapshots_root().exists());

        let workspace_path = temp.path().join("workspace");
        std::fs::create_dir(&workspace_path).unwrap();
        let index_dir = state_dir.join(INDEXES_DIR).join("ws-only-index");
        let mut index = SnapshotIndex::new(workspace_path);
        index.owner_uid = Some(1000);
        crate::index_store::save(&index_dir, &index).await.unwrap();

        let state = DaemonState::rebuild_from_disk(test_config(), backend, state_dir)
            .await
            .unwrap();

        let restored = state
            .get_by_wsid("ws-only-index")
            .expect("workspace must be recovered even when snapshots_root does not exist");
        assert_eq!(restored.read().await.index.owner_uid, Some(1000));
    }

    #[tokio::test]
    async fn rebuild_from_disk_skips_unregistered_archive_and_preserves_active_workspace() {
        let temp = tempfile::tempdir().unwrap();
        let workspace_path = temp.path().join("shared-workspace");
        std::fs::create_dir(&workspace_path).unwrap();
        let state_dir = temp.path().join("state");
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            temp.path().join("mount"),
            temp.path().join("test.img"),
        ));

        let archive_dir = state_dir
            .join(INDEXES_DIR)
            .join(format!("ws-old{UNREGISTERED_INDEX_SUFFIX}"));
        let mut old_index = SnapshotIndex::new(workspace_path.clone());
        // Leave owner_uid unset to verify rebuild never rewrites archived index.json.
        old_index.owner_uid = None;
        crate::index_store::save(&archive_dir, &old_index)
            .await
            .unwrap();
        save_workspace_policy(
            &archive_dir,
            &WorkspacePolicy {
                auto_cleanup: Some(false),
                auto_cleanup_keep: Some(CleanupRetention::Count(3)),
            },
        )
        .unwrap();
        let archive_index_path = archive_dir.join(INDEX_FILE);
        let archive_index_before = std::fs::read(&archive_index_path).unwrap();
        std::fs::create_dir_all(backend.snapshots_root().join("ws-old").join("snap-old")).unwrap();

        let active_dir = state_dir.join(INDEXES_DIR).join("ws-new");
        let mut new_index = SnapshotIndex::new(workspace_path.clone());
        new_index.owner_uid = Some(1000);
        crate::index_store::save(&active_dir, &new_index)
            .await
            .unwrap();

        let state = DaemonState::rebuild_from_disk(test_config(), backend, state_dir.clone())
            .await
            .unwrap();

        assert!(state.get_by_wsid("ws-old").is_none());
        assert!(state
            .get_by_wsid(&format!("ws-old{UNREGISTERED_INDEX_SUFFIX}"))
            .is_none());
        assert!(!state_dir.join(INDEXES_DIR).join("ws-old").exists());
        assert_eq!(
            std::fs::read(&archive_index_path).unwrap(),
            archive_index_before,
            "archived index.json must not be modified by rebuild_from_disk"
        );
        assert_eq!(state.all_workspaces().len(), 1);
        let active = state
            .get_by_wsid("ws-new")
            .expect("active workspace sharing path with unregistered archive must recover");
        assert_eq!(active.read().await.index.owner_uid, Some(1000));
        assert_eq!(active.read().await.index.workspace_path, workspace_path);
    }

    #[tokio::test]
    async fn rebuild_from_disk_skips_orphan_snapshot_dir() {
        let temp = tempfile::tempdir().unwrap();
        let state_dir = temp.path().join("state");
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            temp.path().join("mount"),
            temp.path().join("test.img"),
        ));
        let orphan_snap_dir = backend.snapshots_root().join("ws-orphan");
        std::fs::create_dir_all(orphan_snap_dir.join("snap-1")).unwrap();

        let state = DaemonState::rebuild_from_disk(test_config(), backend, state_dir.clone())
            .await
            .unwrap();

        assert!(state.get_by_wsid("ws-orphan").is_none());
        assert!(state.all_workspaces().is_empty());
        assert!(!state_dir.join(INDEXES_DIR).join("ws-orphan").exists());
        assert!(!orphan_snap_dir.join(INDEX_FILE).exists());
    }

    #[tokio::test]
    async fn collect_workspace_dir_ids_fails_closed_on_mid_scan_entry_error() {
        struct FailingDirSource {
            items: std::collections::VecDeque<anyhow::Result<(std::ffi::OsString, bool)>>,
        }

        impl DirEntrySource for FailingDirSource {
            async fn next_dir_entry(
                &mut self,
            ) -> anyhow::Result<Option<(std::ffi::OsString, bool)>> {
                match self.items.pop_front() {
                    Some(Ok(item)) => Ok(Some(item)),
                    Some(Err(err)) => Err(err),
                    None => Ok(None),
                }
            }
        }

        let mut source = FailingDirSource {
            items: std::collections::VecDeque::from([
                Ok((std::ffi::OsString::from("ws-a"), true)),
                Err(anyhow::Error::new(std::io::Error::other(
                    "simulated mid-scan read_dir EIO",
                ))),
                Ok((std::ffi::OsString::from("ws-b"), true)),
            ]),
        };
        let mut ws_ids = BTreeSet::new();
        let err = collect_workspace_dir_ids_from_source(
            Path::new("/tmp/indexes"),
            "indexes",
            Some(UNREGISTERED_INDEX_SUFFIX),
            &mut ws_ids,
            &mut source,
        )
        .await
        .expect_err("mid-scan directory entry error must fail closed");
        assert!(
            err.to_string().contains("simulated mid-scan read_dir EIO"),
            "unexpected error: {err:#}"
        );
    }

    #[tokio::test]
    async fn rebuild_from_disk_fails_closed_on_unreadable_index_file_and_recovers() {
        let temp = tempfile::tempdir().unwrap();
        let state_dir = temp.path().join("state");
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            temp.path().join("mount"),
            temp.path().join("test.img"),
        ));

        let ws_a_path = temp.path().join("ws-a");
        let ws_b_path = temp.path().join("ws-b");
        std::fs::create_dir(&ws_a_path).unwrap();
        std::fs::create_dir(&ws_b_path).unwrap();

        let mut idx_a = SnapshotIndex::new(ws_a_path);
        idx_a.owner_uid = Some(1000);
        idx_a.snapshots.insert(
            "snap-a1".into(),
            ws_ckpt_common::SnapshotMeta {
                message: Some("snap-a1".into()),
                metadata: None,
                pinned: false,
                created_at: chrono::Utc::now(),
                missing: false,
                parent_id: None,
                child_ids: vec![],
            },
        );
        crate::index_store::save(&state_dir.join(INDEXES_DIR).join("ws-a"), &idx_a)
            .await
            .unwrap();

        let mut idx_b = SnapshotIndex::new(ws_b_path);
        idx_b.owner_uid = Some(1000);
        idx_b.snapshots.insert(
            "snap-b1".into(),
            ws_ckpt_common::SnapshotMeta {
                message: Some("snap-b1".into()),
                metadata: None,
                pinned: false,
                created_at: chrono::Utc::now(),
                missing: false,
                parent_id: None,
                child_ids: vec![],
            },
        );
        let ws_b_index_dir = state_dir.join(INDEXES_DIR).join("ws-b");
        crate::index_store::save(&ws_b_index_dir, &idx_b)
            .await
            .unwrap();

        // Inject a read I/O error on ws-b/index.json (PermissionDenied when non-root;
        // fall back to an EISDIR directory blocker if running as root with CAP_DAC_OVERRIDE).
        let ws_b_index_path = ws_b_index_dir.join(INDEX_FILE);
        let saved_bytes = std::fs::read(&ws_b_index_path).unwrap();
        #[cfg(unix)]
        let used_dir_blocker = {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&ws_b_index_path, std::fs::Permissions::from_mode(0o000))
                .unwrap();
            if std::fs::read_to_string(&ws_b_index_path).is_ok() {
                std::fs::set_permissions(&ws_b_index_path, std::fs::Permissions::from_mode(0o644))
                    .unwrap();
                std::fs::remove_file(&ws_b_index_path).unwrap();
                std::fs::create_dir(&ws_b_index_path).unwrap();
                true
            } else {
                false
            }
        };

        let err =
            match DaemonState::rebuild_from_disk(test_config(), backend.clone(), state_dir.clone())
                .await
            {
                Ok(_) => panic!("transient index.json I/O error must abort rebuild_from_disk"),
                Err(err) => err,
            };
        assert!(
            err.to_string().contains("ws-b"),
            "error should identify failing workspace: {err:#}"
        );

        #[cfg(unix)]
        if used_dir_blocker {
            std::fs::remove_dir(&ws_b_index_path).unwrap();
            std::fs::write(&ws_b_index_path, &saved_bytes).unwrap();
        } else {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&ws_b_index_path, std::fs::Permissions::from_mode(0o644))
                .unwrap();
        }

        let state = DaemonState::rebuild_from_disk(test_config(), backend, state_dir)
            .await
            .expect("rebuild_from_disk must recover all workspaces once I/O fault clears");
        let a = state.get_by_wsid("ws-a").expect("ws-a must be recovered");
        let b = state.get_by_wsid("ws-b").expect("ws-b must be recovered");
        assert!(a.read().await.index.snapshots.contains_key("snap-a1"));
        assert!(b.read().await.index.snapshots.contains_key("snap-b1"));
    }

    async fn unregister_restart_fixture(root: &Path) -> DaemonState {
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            root.join("mount"),
            root.join("test.img"),
        ));
        let state = DaemonState::new(test_config(), backend, root.join("state"));
        let path = root.join("missing-workspace");
        let mut index = SnapshotIndex::new(path.clone());
        index.snapshots.insert(
            "retained-snapshot".to_string(),
            SnapshotMeta {
                message: Some("keep this snapshot".to_string()),
                metadata: None,
                pinned: true,
                created_at: Utc::now(),
                missing: false,
                parent_id: None,
                child_ids: vec![],
            },
        );
        tokio::fs::create_dir_all(
            state
                .backend
                .snapshots_root()
                .join("ws-restart/retained-snapshot"),
        )
        .await
        .unwrap();
        index_store::save(&state.index_dir("ws-restart"), &index)
            .await
            .unwrap();
        save_workspace_policy(
            &state.index_dir("ws-restart"),
            &WorkspacePolicy {
                auto_cleanup: Some(false),
                auto_cleanup_keep: Some(CleanupRetention::Count(7)),
            },
        )
        .unwrap();
        state
            .register_workspace("ws-restart".to_string(), path, index)
            .unwrap();
        state.save_manifest().await.unwrap();
        state
    }

    #[tokio::test]
    async fn restart_preserves_invalid_indexes_instead_of_adopting_protected_snapshots() {
        let temp = tempfile::tempdir().unwrap();
        let state = unregister_restart_fixture(temp.path()).await;
        let manifest = persist::load_state(&state.state_dir).unwrap().unwrap();
        let path = state.index_dir("ws-restart").join(INDEX_FILE);
        // Invalid JSON and an unreadable index must both stop reconciliation.
        for contents in [b"{broken".as_slice(), b"\xff".as_slice()] {
            std::fs::write(&path, contents).unwrap();
            assert!(DaemonState::rebuild_from_persisted(
                &manifest,
                test_config(),
                state.backend.clone(),
                state.state_dir.clone(),
                "persisted",
            )
            .await
            .is_err());
            assert_eq!(std::fs::read(&path).unwrap(), contents);
            assert!(state
                .backend
                .snapshots_root()
                .join("ws-restart/retained-snapshot")
                .exists());
        }
    }

    #[tokio::test]
    async fn cancelled_unregister_drains_the_archive_and_manifest_together() {
        use std::time::Duration;

        let temp = tempfile::tempdir().unwrap();
        let state = Arc::new(unregister_restart_fixture(temp.path()).await);
        let active = state.index_dir("ws-restart");
        let archive = active.with_file_name("ws-restart.unregistered");

        // Stop the real unregister between the directory rename and manifest commit.
        let barrier = state.manifest_save_lock.lock().await;
        let caller = state.clone();
        let handler = tokio::spawn(state.pending_writes.track(async move {
            crate::workspace_mgr::unregister_missing_workspace(&caller, "ws-restart").await
        }));
        tokio::time::timeout(Duration::from_secs(5), async {
            while !tokio::fs::try_exists(&archive).await.unwrap() {
                assert!(!handler.is_finished(), "unregister exited before archiving");
            }
        })
        .await
        .unwrap();
        handler.abort();
        assert!(handler.await.unwrap_err().is_cancelled());
        assert!(state.init_lock.try_lock().is_err());
        tokio::select! {
            biased;
            _ = state.pending_writes.wait() => panic!("shutdown overtook unregister"),
            _ = std::future::ready(()) => {}
        }

        drop(barrier);
        tokio::time::timeout(Duration::from_secs(5), state.pending_writes.wait())
            .await
            .unwrap();
        let manifest = persist::load_state(&state.state_dir).unwrap().unwrap();
        assert!(manifest.workspaces.is_empty());
        assert!(state.get_by_wsid("ws-restart").is_none());
        assert!(!active.exists());
        assert!(archive.join(INDEX_FILE).exists());
        assert!(archive.join("policy.toml").exists());
    }

    #[tokio::test]
    async fn restart_rolls_back_uncommitted_unregister_archive() {
        let temp = tempfile::tempdir().unwrap();
        let state = unregister_restart_fixture(temp.path()).await;
        let active = state.index_dir("ws-restart");
        let archive = active.with_file_name("ws-restart.unregistered");
        tokio::fs::rename(&active, &archive).await.unwrap();
        // Model termination after archive rename, before manifest replacement.
        let manifest = persist::load_state(&state.state_dir).unwrap().unwrap();
        let rebuilt = DaemonState::rebuild_from_persisted(
            &manifest,
            test_config(),
            state.backend.clone(),
            state.state_dir.clone(),
            "persisted",
        )
        .await
        .unwrap();
        let ws = rebuilt.get_by_wsid("ws-restart").unwrap();
        let ws = ws.read().await;
        assert_eq!(ws.index.snapshots.len(), 1);
        let snapshot = &ws.index.snapshots["retained-snapshot"];
        assert!(snapshot.pinned);
        assert!(!snapshot.missing);
        assert_eq!(snapshot.message.as_deref(), Some("keep this snapshot"));
        assert_eq!(ws.policy.auto_cleanup, Some(false));
        assert_eq!(
            ws.policy.auto_cleanup_keep,
            Some(CleanupRetention::Count(7))
        );
        assert!(!ws.policy_failsafe);
        assert!(active.join(INDEX_FILE).exists());
        assert!(active.join("policy.toml").exists());
        assert!(!archive.exists());
    }

    #[tokio::test]
    async fn restart_keeps_committed_unregister_archived() {
        let temp = tempfile::tempdir().unwrap();
        let state = unregister_restart_fixture(temp.path()).await;
        let active = state.index_dir("ws-restart");
        let archive = active.with_file_name("ws-restart.unregistered");
        tokio::fs::rename(&active, &archive).await.unwrap();
        state
            .persist_unregister_workspace("ws-restart")
            .await
            .unwrap();
        // Model termination after manifest replacement, before link cleanup.
        let manifest = persist::load_state(&state.state_dir).unwrap().unwrap();
        let rebuilt = DaemonState::rebuild_from_persisted(
            &manifest,
            test_config(),
            state.backend.clone(),
            state.state_dir.clone(),
            "persisted",
        )
        .await
        .unwrap();
        assert!(rebuilt.all_workspaces().is_empty());
        assert!(!active.exists());
        assert!(archive.join(INDEX_FILE).exists());
        assert!(archive.join("policy.toml").exists());
    }

    #[tokio::test]
    async fn restart_rejects_corrupt_uncommitted_unregister_archive() {
        for damaged_file in [INDEX_FILE, "policy.toml"] {
            let temp = tempfile::tempdir().unwrap();
            let state = unregister_restart_fixture(temp.path()).await;
            let active = state.index_dir("ws-restart");
            let archive = active.with_file_name("ws-restart.unregistered");
            tokio::fs::rename(&active, &archive).await.unwrap();
            tokio::fs::write(archive.join(damaged_file), "invalid metadata")
                .await
                .unwrap();
            let manifest = persist::load_state(&state.state_dir).unwrap().unwrap();
            let result = DaemonState::rebuild_from_persisted(
                &manifest,
                test_config(),
                state.backend.clone(),
                state.state_dir.clone(),
                "persisted",
            )
            .await;
            let error = result.err().expect("corrupt archive must stop rebuilding");
            assert!(error.to_string().contains("interrupted unregister"));
            assert!(archive.exists());
            assert!(!active.exists());
        }
    }

    #[test]
    fn register_and_get_by_wsid() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let index = SnapshotIndex::new(PathBuf::from("/tmp/ws"));
        state
            .register_workspace("ws-abc".to_string(), PathBuf::from("/tmp/ws"), index)
            .unwrap();

        let ws = state.get_by_wsid("ws-abc");
        assert!(ws.is_some());
    }

    #[test]
    fn register_and_get_by_path() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let path = PathBuf::from("/tmp/project");
        let index = SnapshotIndex::new(path.clone());
        state
            .register_workspace("ws-001".to_string(), path.clone(), index)
            .unwrap();

        let ws = state.get_by_path(&path);
        assert!(ws.is_some());
    }

    #[tokio::test]
    async fn register_and_verify_ws_id_content() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let path = PathBuf::from("/tmp/ws2");
        let index = SnapshotIndex::new(path.clone());
        state
            .register_workspace("ws-xyz".to_string(), path.clone(), index)
            .unwrap();

        let arc = state.get_by_wsid("ws-xyz").unwrap();
        let ws = arc.read().await;
        assert_eq!(ws.ws_id, "ws-xyz");
        assert_eq!(ws.path, path);
        assert!(ws.index.snapshots.is_empty());
    }

    #[test]
    fn get_by_wsid_nonexistent_returns_none() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        assert!(state.get_by_wsid("nonexistent").is_none());
    }

    #[test]
    fn get_by_path_nonexistent_returns_none() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        assert!(state.get_by_path(&PathBuf::from("/no/such/path")).is_none());
    }

    #[tokio::test]
    async fn resolve_workspace_by_wsid() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let path = PathBuf::from("/tmp/ws");
        let index = SnapshotIndex::new(path.clone());
        state
            .register_workspace("ws-abc123".to_string(), path, index)
            .unwrap();
        assert!(state.resolve_workspace("ws-abc123").await.is_some());
    }

    #[tokio::test]
    async fn resolve_workspace_by_path() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let tmpdir = tempfile::tempdir().unwrap();
        let path = tokio::fs::canonicalize(tmpdir.path()).await.unwrap();
        let index = SnapshotIndex::new(path.clone());
        state
            .register_workspace("ws-path-test".to_string(), path, index)
            .unwrap();
        assert!(state
            .resolve_workspace(&tmpdir.path().to_string_lossy())
            .await
            .is_some());
    }

    #[tokio::test]
    async fn resolve_workspace_not_found_returns_none() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        assert!(state.resolve_workspace("nonexistent").await.is_none());
        assert!(state.resolve_workspace("/no/such/path").await.is_none());
    }

    #[test]
    fn path_to_wsid_bidirectional_mapping() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let path = PathBuf::from("/tmp/myws");
        let index = SnapshotIndex::new(path.clone());
        state
            .register_workspace("ws-map".to_string(), path.clone(), index)
            .unwrap();

        // path -> ws -> verify ws_id
        let arc = state.get_by_path(&path).unwrap();
        let ws = arc.try_read().unwrap();
        assert_eq!(ws.ws_id, "ws-map");
    }

    #[test]
    fn duplicate_register_preserves_original_mapping() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let path1 = PathBuf::from("/tmp/first");
        let path2 = PathBuf::from("/tmp/second");
        let index1 = SnapshotIndex::new(path1.clone());
        let index2 = SnapshotIndex::new(path2.clone());

        state
            .register_workspace("ws-dup".to_string(), path1.clone(), index1)
            .unwrap();
        assert!(state
            .register_workspace("ws-dup".to_string(), path2.clone(), index2)
            .is_err());

        let arc = state.get_by_wsid("ws-dup").unwrap();
        let ws = arc.try_read().unwrap();
        assert_eq!(ws.path, path1);
        assert!(state.get_by_path(&path1).is_some());
        assert!(state.get_by_path(&path2).is_none());
    }

    #[tokio::test]
    async fn unregister_workspace_removes_both_mappings() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let path = PathBuf::from("/tmp/removable");
        let index = SnapshotIndex::new(path.clone());
        state
            .register_workspace("ws-rm".to_string(), path.clone(), index)
            .unwrap();

        // Verify it exists
        assert!(state.get_by_wsid("ws-rm").is_some());
        assert!(state.get_by_path(&path).is_some());

        // Unregister
        state.unregister_workspace("ws-rm").await;

        // Verify both mappings removed
        assert!(state.get_by_wsid("ws-rm").is_none());
        assert!(state.get_by_path(&path).is_none());
    }

    #[test]
    fn all_workspaces_returns_all_registered() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        state
            .register_workspace(
                "ws-a".to_string(),
                PathBuf::from("/a"),
                SnapshotIndex::new(PathBuf::from("/a")),
            )
            .unwrap();
        state
            .register_workspace(
                "ws-b".to_string(),
                PathBuf::from("/b"),
                SnapshotIndex::new(PathBuf::from("/b")),
            )
            .unwrap();
        assert_eq!(state.all_workspaces().len(), 2);
    }

    #[tokio::test]
    async fn resolve_snapshot_globally_exact_match() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let mut index = SnapshotIndex::new(PathBuf::from("/tmp/ws"));
        index.snapshots.insert(
            "abcdef1234567890abcdef1234567890abcdef12".to_string(),
            SnapshotMeta {
                message: Some("test".to_string()),
                metadata: None,
                pinned: false,
                created_at: chrono::Utc::now(),
                missing: false,
                parent_id: None,
                child_ids: vec![],
            },
        );
        state
            .register_workspace("ws-abc".to_string(), PathBuf::from("/tmp/ws"), index)
            .unwrap();

        let result = state
            .resolve_snapshot_globally("abcdef1234567890abcdef1234567890abcdef12")
            .await;
        assert!(result.is_some());
        let (ws_path, snap_id) = result.unwrap();
        assert_eq!(ws_path, "/tmp/ws");
        assert_eq!(snap_id, "abcdef1234567890abcdef1234567890abcdef12");
    }

    #[tokio::test]
    async fn resolve_snapshot_globally_rejects_prefix() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let mut index = SnapshotIndex::new(PathBuf::from("/ws1"));
        index.snapshots.insert(
            "abcdef1234567890abcdef1234567890abcdef12".to_string(),
            SnapshotMeta {
                message: None,
                metadata: None,
                pinned: false,
                created_at: chrono::Utc::now(),
                missing: false,
                parent_id: None,
                child_ids: vec![],
            },
        );
        state
            .register_workspace("ws-1".to_string(), PathBuf::from("/ws1"), index)
            .unwrap();

        let result = state.resolve_snapshot_globally("abcdef").await;
        assert!(result.is_none());
    }

    #[tokio::test]
    async fn resolve_snapshot_globally_not_found() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        state
            .register_workspace(
                "ws-1".to_string(),
                PathBuf::from("/ws1"),
                SnapshotIndex::new(PathBuf::from("/ws1")),
            )
            .unwrap();
        let result = state.resolve_snapshot_globally("nonexistent").await;
        assert!(result.is_none());
    }

    #[tokio::test]
    async fn resolve_snapshot_globally_ambiguous_cross_workspace() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let meta = SnapshotMeta {
            message: None,
            metadata: None,
            pinned: false,
            created_at: chrono::Utc::now(),
            missing: false,
            parent_id: None,
            child_ids: vec![],
        };

        let mut idx1 = SnapshotIndex::new(PathBuf::from("/ws1"));
        idx1.snapshots.insert("same-id".to_string(), meta.clone());
        state
            .register_workspace("ws-1".to_string(), PathBuf::from("/ws1"), idx1)
            .unwrap();

        let mut idx2 = SnapshotIndex::new(PathBuf::from("/ws2"));
        idx2.snapshots.insert("same-id".to_string(), meta);
        state
            .register_workspace("ws-2".to_string(), PathBuf::from("/ws2"), idx2)
            .unwrap();

        // The exact ID exists in both workspaces
        let result = state.resolve_snapshot_globally("same-id").await;
        assert!(result.is_none());
    }

    #[tokio::test]
    async fn ensure_bootstrapped_btrfs_base_runs_default_bootstrap() {
        // BtrfsBase bootstrap just creates data_root & snapshots dirs; must succeed on a writable mount point.
        let tmp = tempfile::tempdir().unwrap();
        let backend: Arc<dyn StorageBackend> =
            Arc::new(crate::backends::btrfs_base::BtrfsBaseBackend::new(
                tmp.path().to_path_buf(),
                crate::backends::btrfs_base::BtrfsBaseScenario::InPlace,
            ));
        let state = DaemonState::new(test_config(), backend, test_state_dir());
        state.ensure_bootstrapped().await.unwrap();
    }

    #[tokio::test]
    async fn ensure_bootstrapped_btrfs_loop_only_runs_once() {
        // For BtrfsLoop backend, the OnceCell ensures bootstrap is called at most once.
        // We can't actually run bootstrap in unit tests (requires root + btrfs),
        // but we can verify the OnceCell is properly initialized.
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        assert!(state.bootstrapped.get().is_none());
    }

    #[tokio::test]
    async fn collect_workspace_entries_does_not_drop_write_locked_ws() {
        use tokio::sync::oneshot;

        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let path_a = PathBuf::from("/ws-locked");
        let path_b = PathBuf::from("/ws-free");
        state
            .register_workspace(
                "ws-a".to_string(),
                path_a.clone(),
                SnapshotIndex::new(path_a),
            )
            .unwrap();
        state
            .register_workspace(
                "ws-b".to_string(),
                path_b.clone(),
                SnapshotIndex::new(path_b),
            )
            .unwrap();

        let ws_a = state.get_by_wsid("ws-a").unwrap();
        let (acquired_tx, acquired_rx) = oneshot::channel();
        let (release_tx, release_rx) = oneshot::channel::<()>();
        let holder = tokio::spawn(async move {
            let _guard = ws_a.write().await;
            let _ = acquired_tx.send(());
            let _ = release_rx.await;
        });
        acquired_rx.await.unwrap();

        let entries = state.collect_workspace_entries();
        let ids: std::collections::HashSet<&str> =
            entries.iter().map(|e| e.ws_id.as_str()).collect();
        assert_eq!(entries.len(), 2);
        assert!(ids.contains("ws-a"));
        assert!(ids.contains("ws-b"));

        let _ = release_tx.send(());
        holder.await.unwrap();
    }

    // ── Per-workspace policy plumbing tests ──

    #[tokio::test]
    async fn register_workspace_default_policy_is_inherit_global() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let path = PathBuf::from("/tmp/inherit");
        state
            .register_workspace("ws-i".to_string(), path.clone(), SnapshotIndex::new(path))
            .unwrap();
        let arc = state.get_by_wsid("ws-i").unwrap();
        let ws = arc.read().await;
        assert!(ws.policy.is_empty(), "default register sets empty policy");
    }

    #[tokio::test]
    async fn any_ws_has_effective_cleanup_covers_global_and_local_paths() {
        // test_config() has auto_cleanup=false, so a fresh state with no
        // ws (or only inherit-default ws) should report no effective work.
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        assert!(!state.any_ws_has_effective_cleanup().await);

        // Inherit-only ws under a globally-off config → still false.
        let path_a = PathBuf::from("/tmp/a");
        state
            .register_workspace_with_policy(
                "ws-a".to_string(),
                path_a.clone(),
                SnapshotIndex::new(path_a),
                WorkspacePolicy::default(),
                false,
            )
            .unwrap();
        assert!(!state.any_ws_has_effective_cleanup().await);

        // Per-ws override re-enables on top of globally-off → true.
        let path_b = PathBuf::from("/tmp/b");
        state
            .register_workspace_with_policy(
                "ws-b".to_string(),
                path_b.clone(),
                SnapshotIndex::new(path_b),
                WorkspacePolicy {
                    auto_cleanup: Some(true),
                    auto_cleanup_keep: None,
                },
                false,
            )
            .unwrap();
        assert!(state.any_ws_has_effective_cleanup().await);

        // Per-ws auto_cleanup=Some(false) on top of globally-off → still
        // false (the ws-b override above is what keeps the aggregate true).
        let path_c = PathBuf::from("/tmp/c");
        state
            .register_workspace_with_policy(
                "ws-c".to_string(),
                path_c.clone(),
                SnapshotIndex::new(path_c),
                WorkspacePolicy {
                    auto_cleanup: Some(false),
                    auto_cleanup_keep: None,
                },
                false,
            )
            .unwrap();
        assert!(state.any_ws_has_effective_cleanup().await);
    }

    #[tokio::test]
    async fn any_ws_has_effective_cleanup_global_keep_disabled_per_ws_overrides() {
        // Globally on but global keep is disabled (Count(0)). A ws with no
        // override inherits → effective is_disabled. Aggregate must be false.
        let mut cfg = test_config();
        cfg.auto_cleanup = true;
        cfg.auto_cleanup_keep = ws_ckpt_common::CleanupRetention::Count(0);
        let state = DaemonState::new(cfg, test_backend(), test_state_dir());

        let path_a = PathBuf::from("/tmp/a");
        state
            .register_workspace_with_policy(
                "ws-a".to_string(),
                path_a.clone(),
                SnapshotIndex::new(path_a),
                WorkspacePolicy::default(),
                false,
            )
            .unwrap();
        assert!(!state.any_ws_has_effective_cleanup().await);

        // ws-b overrides keep with a real number → effective re-enabled.
        let path_b = PathBuf::from("/tmp/b");
        state
            .register_workspace_with_policy(
                "ws-b".to_string(),
                path_b.clone(),
                SnapshotIndex::new(path_b),
                WorkspacePolicy {
                    auto_cleanup: None,
                    auto_cleanup_keep: Some(ws_ckpt_common::CleanupRetention::Count(5)),
                },
                false,
            )
            .unwrap();
        assert!(state.any_ws_has_effective_cleanup().await);
    }

    #[tokio::test]
    async fn reload_all_workspace_policies_picks_up_disk_changes() {
        // Use a real state_dir so index_dir() points at writable paths.
        let tmp = tempfile::tempdir().unwrap();
        let state_dir = tmp.path().to_path_buf();
        let state = DaemonState::new(test_config(), test_backend(), state_dir.clone());

        let ws_id = "ws-reload";
        let path = PathBuf::from("/tmp/reload");
        state
            .register_workspace_with_policy(
                ws_id.to_string(),
                path.clone(),
                SnapshotIndex::new(path),
                WorkspacePolicy::default(),
                false,
            )
            .unwrap();

        // Operator hand-edits the policy file out-of-band (no IPC).
        let ws_index_dir = state.index_dir(ws_id);
        let new_policy = WorkspacePolicy {
            auto_cleanup: Some(true),
            auto_cleanup_keep: Some(CleanupRetention::Count(7)),
        };
        save_workspace_policy(&ws_index_dir, &new_policy).unwrap();

        // Before reload, in-memory state still says "inherit".
        {
            let ws = state.get_by_wsid(ws_id).unwrap();
            let g = ws.read().await;
            assert!(g.policy.is_empty());
        }

        let failures = state.reload_all_workspace_policies().await;
        assert!(failures.is_empty(), "{failures:?}");

        let ws = state.get_by_wsid(ws_id).unwrap();
        let g = ws.read().await;
        assert_eq!(g.policy, new_policy);
    }

    #[tokio::test]
    async fn reload_reports_all_policy_failures_and_preserves_live_values() {
        let tmp = tempfile::tempdir().unwrap();
        let state = DaemonState::new(test_config(), test_backend(), tmp.path().to_path_buf());
        let retained = WorkspacePolicy {
            auto_cleanup: Some(true),
            auto_cleanup_keep: Some(CleanupRetention::Count(7)),
        };
        let failsafe = WorkspacePolicy {
            auto_cleanup: Some(false),
            auto_cleanup_keep: None,
        };

        for (ws_id, policy, policy_failsafe) in [
            ("ws-bad-count", retained.clone(), false),
            ("ws-bad-bool", failsafe, true),
            ("ws-good", WorkspacePolicy::default(), false),
        ] {
            let path = PathBuf::from(format!("/tmp/{ws_id}"));
            state
                .register_workspace_with_policy(
                    ws_id.to_string(),
                    path.clone(),
                    SnapshotIndex::new(path),
                    policy,
                    policy_failsafe,
                )
                .unwrap();
            std::fs::create_dir_all(state.index_dir(ws_id)).unwrap();
        }
        std::fs::write(
            state.index_dir("ws-bad-count").join("policy.toml"),
            "auto_cleanup_keep = \"bogus\"\n",
        )
        .unwrap();
        std::fs::write(
            state.index_dir("ws-bad-bool").join("policy.toml"),
            "auto_cleanup = \"not-a-bool\"\n",
        )
        .unwrap();
        let good_policy = WorkspacePolicy {
            auto_cleanup: Some(true),
            auto_cleanup_keep: Some(CleanupRetention::Count(3)),
        };
        save_workspace_policy(&state.index_dir("ws-good"), &good_policy).unwrap();

        let failures = state.reload_all_workspace_policies().await;
        assert_eq!(failures.len(), 2, "{failures:?}");
        assert_eq!(failures[0].0, "ws-bad-bool");
        assert_eq!(failures[1].0, "ws-bad-count");
        assert!(failures
            .iter()
            .all(|(_, error)| { error.contains("policy.toml") && error.contains("auto_cleanup") }));

        let bad_count = state.get_by_wsid("ws-bad-count").unwrap();
        let bad_count = bad_count.read().await;
        assert_eq!(bad_count.policy, retained);
        assert!(!bad_count.policy_failsafe);
        drop(bad_count);
        let bad_bool = state.get_by_wsid("ws-bad-bool").unwrap();
        let bad_bool = bad_bool.read().await;
        assert!(bad_bool.policy_failsafe);
        assert_eq!(bad_bool.policy.auto_cleanup, Some(false));
        drop(bad_bool);
        let good = state.get_by_wsid("ws-good").unwrap();
        assert_eq!(good.read().await.policy, good_policy);

        save_workspace_policy(&state.index_dir("ws-bad-count"), &retained).unwrap();
        save_workspace_policy(
            &state.index_dir("ws-bad-bool"),
            &WorkspacePolicy {
                auto_cleanup: Some(true),
                auto_cleanup_keep: Some(CleanupRetention::Count(9)),
            },
        )
        .unwrap();
        assert!(state.reload_all_workspace_policies().await.is_empty());
        assert!(
            !state
                .get_by_wsid("ws-bad-bool")
                .unwrap()
                .read()
                .await
                .policy_failsafe
        );

        std::fs::remove_file(state.index_dir("ws-good").join("policy.toml")).unwrap();
        assert!(state.reload_all_workspace_policies().await.is_empty());
        assert!(state
            .get_by_wsid("ws-good")
            .unwrap()
            .read()
            .await
            .policy
            .is_empty());
    }

    #[tokio::test]
    async fn reload_keeps_unknown_policy_fields_forward_compatible() {
        let tmp = tempfile::tempdir().unwrap();
        let state = DaemonState::new(test_config(), test_backend(), tmp.path().to_path_buf());
        let ws_id = "ws-unknown-field";
        let path = PathBuf::from("/tmp/ws-unknown-field");
        state
            .register_workspace_with_policy(
                ws_id.to_string(),
                path.clone(),
                SnapshotIndex::new(path),
                WorkspacePolicy::default(),
                false,
            )
            .unwrap();
        std::fs::create_dir_all(state.index_dir(ws_id)).unwrap();
        std::fs::write(
            state.index_dir(ws_id).join("policy.toml"),
            "future_setting = \"ignored\"\nauto_cleanup_keep = 9\n",
        )
        .unwrap();

        assert!(state.reload_all_workspace_policies().await.is_empty());
        let policy = state
            .get_by_wsid(ws_id)
            .unwrap()
            .read()
            .await
            .policy
            .clone();
        assert_eq!(policy.auto_cleanup_keep, Some(CleanupRetention::Count(9)));
    }

    #[tokio::test]
    async fn reload_io_error_includes_policy_path() {
        let tmp = tempfile::tempdir().unwrap();
        let state = DaemonState::new(test_config(), test_backend(), tmp.path().to_path_buf());
        let ws_id = "ws-invalid-utf8";
        let path = PathBuf::from("/tmp/ws-invalid-utf8");
        state
            .register_workspace_with_policy(
                ws_id.to_string(),
                path.clone(),
                SnapshotIndex::new(path),
                WorkspacePolicy::default(),
                false,
            )
            .unwrap();
        std::fs::create_dir_all(state.index_dir(ws_id)).unwrap();
        let policy_path = state.index_dir(ws_id).join("policy.toml");
        std::fs::write(&policy_path, [0xff, 0xfe]).unwrap();

        let Some(Err(error)) = state.reload_workspace_policy(ws_id).await else {
            panic!("invalid UTF-8 must fail the policy reload");
        };
        assert!(
            error.contains(&policy_path.display().to_string()),
            "{error}"
        );
        assert!(error.contains("io error"), "{error}");
    }

    #[tokio::test]
    async fn reload_clears_failsafe_when_disk_read_succeeds() {
        // A ws registered as fail-safe must drop the marker once reload reads
        // the real policy.toml, so subsequent PATCH is no longer refused.
        let tmp = tempfile::tempdir().unwrap();
        let state = DaemonState::new(test_config(), test_backend(), tmp.path().to_path_buf());

        let ws_id = "ws-failsafe-reload";
        let path = PathBuf::from("/tmp/failsafe-reload");
        state
            .register_workspace_with_policy(
                ws_id.to_string(),
                path.clone(),
                SnapshotIndex::new(path),
                WorkspacePolicy {
                    auto_cleanup: Some(false),
                    auto_cleanup_keep: None,
                },
                true,
            )
            .unwrap();

        let real_policy = WorkspacePolicy {
            auto_cleanup: Some(true),
            auto_cleanup_keep: Some(CleanupRetention::Count(100)),
        };
        save_workspace_policy(&state.index_dir(ws_id), &real_policy).unwrap();

        let failures = state.reload_all_workspace_policies().await;
        assert!(failures.is_empty(), "{failures:?}");

        let ws = state.get_by_wsid(ws_id).unwrap();
        let g = ws.read().await;
        assert_eq!(g.policy, real_policy);
        assert!(
            !g.policy_failsafe,
            "successful reload must drop the fail-safe marker"
        );
    }

    // ── lock_wsid: serializes mutations on a shared ws_id ──

    #[tokio::test]
    async fn lock_wsid_serializes_same_id() {
        use std::sync::atomic::{AtomicBool, Ordering};
        use std::time::Duration;

        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let g1 = state.lock_wsid("ws-abc").await;

        let acquired = Arc::new(AtomicBool::new(false));
        let acquired_c = acquired.clone();
        let state_c = state.clone();
        let h = tokio::spawn(async move {
            let _g = state_c.lock_wsid("ws-abc").await;
            acquired_c.store(true, Ordering::SeqCst);
        });

        tokio::time::sleep(Duration::from_millis(50)).await;
        assert!(
            !acquired.load(Ordering::SeqCst),
            "second lock on same ws_id must block while first guard is held"
        );

        drop(g1);
        h.await.unwrap();
        assert!(acquired.load(Ordering::SeqCst));
    }

    #[tokio::test]
    async fn lock_wsid_independent_for_different_ids() {
        use std::time::Duration;

        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let _g1 = state.lock_wsid("ws-a").await;
        // Different ws_id must not block.
        let _g2 = tokio::time::timeout(Duration::from_millis(100), state.lock_wsid("ws-b"))
            .await
            .expect("different ws_id must not block on each other");
    }

    #[test]
    fn duplicate_path_rejects_another_workspace_id() {
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        let root = tempfile::tempdir().unwrap();
        let real = root.path().join("real");
        std::fs::create_dir(&real).unwrap();
        let alias = root.path().join("alias");
        std::os::unix::fs::symlink(&real, &alias).unwrap();
        let path = real.join("workspace");
        state
            .register_workspace(
                "ws-a".into(),
                path.clone(),
                SnapshotIndex::new(path.clone()),
            )
            .unwrap();
        let duplicate = alias.join("workspace");
        assert!(state
            .register_workspace(
                "ws-b".into(),
                duplicate.clone(),
                SnapshotIndex::new(duplicate)
            )
            .is_err());
        assert!(state.get_by_wsid("ws-b").is_none());
        assert_eq!(state.collect_workspace_entries().len(), 1);
        let original = state.get_by_wsid("ws-a").unwrap();
        assert!(Arc::ptr_eq(&original, &state.get_by_path(&path).unwrap()));
    }

    #[tokio::test]
    async fn normalized_registration_survives_detachment_and_restart() {
        let root = tempfile::tempdir().unwrap();
        let data_root = root.path().join("data");
        let live = data_root.join("ws-normalized");
        std::fs::create_dir_all(&live).unwrap();
        let real = root.path().join("real");
        std::fs::create_dir(&real).unwrap();
        std::fs::create_dir(real.join("tmp")).unwrap();
        let alias = root.path().join("alias");
        std::os::unix::fs::symlink(&real, &alias).unwrap();
        let anchor = real.join("workspace");
        std::os::unix::fs::symlink(&live, &anchor).unwrap();
        let input = alias.join("tmp/../workspace");
        let state_dir = root.path().join("state");
        let mut config = test_config();
        config.mount_path = data_root.clone();
        config.backend_type = "btrfs-base".to_string();
        config.btrfs_mount = Some(data_root.clone());
        let backend: Arc<dyn StorageBackend> =
            Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
                data_root.clone(),
                root.path().join("loop.img"),
            ));
        let state = DaemonState::new(config.clone(), backend.clone(), state_dir.clone());
        state
            .register_workspace(
                "ws-normalized".into(),
                input.clone(),
                SnapshotIndex::new(input),
            )
            .unwrap();
        let workspace = state.get_by_wsid("ws-normalized").unwrap();
        assert_eq!(workspace.read().await.path, anchor);
        assert_eq!(workspace.read().await.index.workspace_path, anchor);
        state.save_manifest().await.unwrap();
        let mut manifest = persist::load_state(&state.state_dir).unwrap().unwrap();
        // Also migrate persisted records written by the old raw-path registry
        // while the legacy alias still resolves to the managed subvolume.
        manifest.workspaces[0].workspace_path = alias.join("workspace");
        let healthy_rebuilt = DaemonState::rebuild_from_persisted(
            &manifest,
            config.clone(),
            backend.clone(),
            state_dir.clone(),
            "persisted",
        )
        .await
        .unwrap();
        assert_eq!(
            healthy_rebuilt.collect_workspace_entries()[0].workspace_path,
            anchor
        );
        assert!(healthy_rebuilt.has_watcher("ws-normalized"));
        let by_id = healthy_rebuilt.get_by_wsid("ws-normalized").unwrap();
        assert!(healthy_rebuilt
            .detached_registration_error(&by_id)
            .await
            .is_none());
        healthy_rebuilt.save_manifest().await.unwrap();
        let migrated_manifest = persist::load_state(&state_dir).unwrap().unwrap();
        assert_eq!(migrated_manifest.workspaces[0].workspace_path, anchor);

        std::fs::remove_file(&anchor).unwrap();
        for replacement_directory in [false, true] {
            if replacement_directory {
                std::fs::create_dir(&anchor).unwrap();
            }
            let rebuilt = DaemonState::rebuild_from_persisted(
                &migrated_manifest,
                config.clone(),
                backend.clone(),
                state_dir.clone(),
                "persisted",
            )
            .await
            .unwrap();
            let by_path = rebuilt.get_by_path(&anchor).unwrap();
            assert_eq!(by_path.read().await.ws_id, "ws-normalized");
            // Alias lookup continues to resolve to the saved anchor.
            let by_alias = rebuilt.get_by_path(&alias.join("workspace")).unwrap();
            assert!(Arc::ptr_eq(&by_path, &by_alias));
            assert_eq!(
                rebuilt.collect_workspace_entries()[0].workspace_path,
                anchor
            );
            assert!(rebuilt
                .detached_registration_error(&by_path)
                .await
                .is_some());
        }
    }

    #[tokio::test]
    async fn legacy_dotdot_manifest_migrates_provable_entry_and_preserves_healthy_sibling() {
        let root = tempfile::tempdir().unwrap();
        let data_root = root.path().join("data");
        for ws_id in ["ws-healthy", "ws-dotdot", "ws-unprovable"] {
            std::fs::create_dir_all(data_root.join(ws_id)).unwrap();
        }
        let state_dir = root.path().join("state");
        std::fs::create_dir_all(&state_dir).unwrap();

        let healthy_parent = root.path().join("healthy-parent");
        std::fs::create_dir_all(&healthy_parent).unwrap();
        let healthy_anchor = healthy_parent.join("project");
        std::os::unix::fs::symlink(data_root.join("ws-healthy"), &healthy_anchor).unwrap();

        let legacy_parent = root.path().join("legacy-parent");
        std::fs::create_dir_all(legacy_parent.join("tmp")).unwrap();
        let dotdot_canonical = legacy_parent.join("project");
        std::os::unix::fs::symlink(data_root.join("ws-dotdot"), &dotdot_canonical).unwrap();
        let dotdot_raw = legacy_parent.join("tmp/../project");

        // `missing` does not exist so `ws-unprovable` cannot prove identity,
        // yet it must not abort startup for `ws-healthy` or `ws-dotdot`.
        let unprovable_raw = legacy_parent.join("missing/../stale");

        let mut config = test_config();
        config.mount_path = data_root.clone();
        config.backend_type = "btrfs-base".to_string();
        config.btrfs_mount = Some(data_root.clone());
        let backend: Arc<dyn StorageBackend> =
            Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
                data_root.clone(),
                root.path().join("loop.img"),
            ));

        let initial = DaemonState::new(config.clone(), backend.clone(), state_dir.clone());
        initial
            .register_workspace(
                "ws-healthy".into(),
                healthy_anchor.clone(),
                SnapshotIndex::new(healthy_anchor.clone()),
            )
            .unwrap();
        initial.save_manifest().await.unwrap();

        let mut manifest = persist::load_state(&state_dir).unwrap().unwrap();
        let base_entry = manifest.workspaces[0].clone();
        let mut dotdot_entry = base_entry.clone();
        dotdot_entry.ws_id = "ws-dotdot".into();
        dotdot_entry.workspace_path = dotdot_raw.clone();
        manifest.workspaces.push(dotdot_entry);
        let mut unprovable_entry = base_entry;
        unprovable_entry.ws_id = "ws-unprovable".into();
        unprovable_entry.workspace_path = unprovable_raw.clone();
        manifest.workspaces.push(unprovable_entry);

        let rebuilt = DaemonState::rebuild_from_persisted(
            &manifest,
            config,
            backend,
            state_dir.clone(),
            "persisted",
        )
        .await
        .unwrap();
        rebuilt.save_manifest().await.unwrap();
        crate::util::ensure_symlinks(&rebuilt).await;

        let healthy_ws = rebuilt.get_by_wsid("ws-healthy").unwrap();
        assert!(rebuilt.has_watcher("ws-healthy"));
        assert!(rebuilt
            .detached_registration_error(&healthy_ws)
            .await
            .is_none());

        let dotdot_ws = rebuilt.get_by_wsid("ws-dotdot").unwrap();
        assert_eq!(dotdot_ws.read().await.path, dotdot_canonical);
        assert!(rebuilt.has_watcher("ws-dotdot"));
        assert!(rebuilt
            .detached_registration_error(&dotdot_ws)
            .await
            .is_none());

        let unprovable_ws = rebuilt.get_by_wsid("ws-unprovable").unwrap();
        assert_eq!(unprovable_ws.read().await.path, unprovable_raw);
        assert!(!rebuilt.has_watcher("ws-unprovable"));
        assert!(rebuilt
            .detached_registration_error(&unprovable_ws)
            .await
            .is_some());
        assert!(std::fs::symlink_metadata(legacy_parent.join("stale")).is_err());

        let saved = persist::load_state(&state_dir).unwrap().unwrap();
        let saved_by_id: std::collections::HashMap<_, _> = saved
            .workspaces
            .into_iter()
            .map(|e| (e.ws_id, e.workspace_path))
            .collect();
        assert_eq!(saved_by_id.get("ws-healthy"), Some(&healthy_anchor));
        assert_eq!(saved_by_id.get("ws-dotdot"), Some(&dotdot_canonical));
        assert_eq!(saved_by_id.get("ws-unprovable"), Some(&unprovable_raw));
    }

    #[tokio::test]
    async fn legacy_data_root_dotdot_external_anchor_migrates_with_healthy_sibling_and_rejects_internal(
    ) {
        let root = tempfile::tempdir().unwrap();
        let data_root = root.path().join("ws-ckpt-data");
        for ws_id in ["ws-healthy", "ws-escaped", "ws-shortcut"] {
            std::fs::create_dir_all(data_root.join(ws_id)).unwrap();
        }
        std::fs::create_dir_all(data_root.join("sub")).unwrap();
        let state_dir = root.path().join("state");
        std::fs::create_dir_all(&state_dir).unwrap();

        let healthy_parent = root.path().join("healthy-parent");
        std::fs::create_dir_all(&healthy_parent).unwrap();
        let healthy_anchor = healthy_parent.join("project");
        std::os::unix::fs::symlink(data_root.join("ws-healthy"), &healthy_anchor).unwrap();

        let escaped_parent = root.path().join("escaped-parent");
        std::fs::create_dir_all(&escaped_parent).unwrap();
        let escaped_canonical = escaped_parent.join("project");
        std::os::unix::fs::symlink(data_root.join("ws-escaped"), &escaped_canonical).unwrap();
        let escaped_raw = data_root.join("../escaped-parent/project");

        // Parent symlink + `..` whose lexical collapse looks internal (`M/ws-ckpt-data/project`)
        // while its real canonical anchor (`/work/real/ws-ckpt-data/project`) is outside storage.
        let external_work = root.path().join("work/real");
        std::fs::create_dir_all(external_work.join("tmp")).unwrap();
        std::fs::create_dir_all(external_work.join("ws-ckpt-data")).unwrap();
        let shortcut_canonical = external_work.join("ws-ckpt-data/project");
        std::os::unix::fs::symlink(data_root.join("ws-shortcut"), &shortcut_canonical).unwrap();
        let shortcut_link = root.path().join("shortcut");
        std::os::unix::fs::symlink(external_work.join("tmp"), &shortcut_link).unwrap();
        let shortcut_raw = shortcut_link.join("../ws-ckpt-data/project");

        let mut config = test_config();
        config.mount_path = data_root.clone();
        config.backend_type = "btrfs-base".to_string();
        config.btrfs_mount = Some(data_root.clone());
        let backend: Arc<dyn StorageBackend> =
            Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
                data_root.clone(),
                root.path().join("loop.img"),
            ));

        let initial = DaemonState::new(config.clone(), backend.clone(), state_dir.clone());
        initial
            .register_workspace(
                "ws-healthy".into(),
                healthy_anchor.clone(),
                SnapshotIndex::new(healthy_anchor.clone()),
            )
            .unwrap();
        initial.save_manifest().await.unwrap();

        // Persist legacy index + manifest entries for `ws-ckpt-data/../escaped-parent/project`
        // and `M/shortcut/../ws-ckpt-data/project`.
        let escaped_index_dir = initial.index_dir("ws-escaped");
        std::fs::create_dir_all(&escaped_index_dir).unwrap();
        index_store::save(&escaped_index_dir, &SnapshotIndex::new(escaped_raw.clone()))
            .await
            .unwrap();

        let shortcut_index_dir = initial.index_dir("ws-shortcut");
        std::fs::create_dir_all(&shortcut_index_dir).unwrap();
        index_store::save(
            &shortcut_index_dir,
            &SnapshotIndex::new(shortcut_canonical.clone()),
        )
        .await
        .unwrap();

        let mut manifest = persist::load_state(&state_dir).unwrap().unwrap();
        let mut escaped_entry = manifest.workspaces[0].clone();
        escaped_entry.ws_id = "ws-escaped".into();
        escaped_entry.workspace_path = escaped_raw.clone();
        let mut shortcut_entry = manifest.workspaces[0].clone();
        shortcut_entry.ws_id = "ws-shortcut".into();
        shortcut_entry.workspace_path = shortcut_raw.clone();
        manifest.workspaces.push(escaped_entry);
        manifest.workspaces.push(shortcut_entry);

        let rebuilt = DaemonState::rebuild_from_persisted(
            &manifest,
            config.clone(),
            backend.clone(),
            state_dir.clone(),
            "persisted",
        )
        .await
        .expect("external canonical anchor via ws-ckpt-data/.. must not abort daemon startup");
        rebuilt.save_manifest().await.unwrap();
        crate::util::ensure_symlinks(&rebuilt).await;

        let healthy_ws = rebuilt.get_by_wsid("ws-healthy").unwrap();
        assert!(rebuilt.has_watcher("ws-healthy"));
        assert!(rebuilt
            .detached_registration_error(&healthy_ws)
            .await
            .is_none());

        let escaped_ws = rebuilt.get_by_wsid("ws-escaped").unwrap();
        assert_eq!(escaped_ws.read().await.path, escaped_canonical);
        assert_eq!(
            escaped_ws.read().await.index.workspace_path,
            escaped_canonical
        );
        assert!(rebuilt.has_watcher("ws-escaped"));
        assert!(rebuilt
            .detached_registration_error(&escaped_ws)
            .await
            .is_none());

        let shortcut_ws = rebuilt.get_by_wsid("ws-shortcut").unwrap();
        assert_eq!(shortcut_ws.read().await.path, shortcut_canonical);
        assert_eq!(
            shortcut_ws.read().await.index.workspace_path,
            shortcut_canonical
        );
        assert!(rebuilt.has_watcher("ws-shortcut"));
        assert!(rebuilt
            .detached_registration_error(&shortcut_ws)
            .await
            .is_none());

        let saved_manifest = persist::load_state(&state_dir).unwrap().unwrap();
        let saved_by_id: std::collections::HashMap<_, _> = saved_manifest
            .workspaces
            .into_iter()
            .map(|e| (e.ws_id, e.workspace_path))
            .collect();
        assert_eq!(saved_by_id.get("ws-healthy"), Some(&healthy_anchor));
        assert_eq!(saved_by_id.get("ws-escaped"), Some(&escaped_canonical));
        assert_eq!(saved_by_id.get("ws-shortcut"), Some(&shortcut_canonical));

        let reloaded_index: SnapshotIndex = serde_json::from_str(
            &std::fs::read_to_string(escaped_index_dir.join(INDEX_FILE)).unwrap(),
        )
        .unwrap();
        assert_eq!(reloaded_index.workspace_path, escaped_canonical);

        // Genuine or unprovable internal storage paths (direct or via `..`) must remain rejected.
        for internal_path in [
            data_root.join("ws-evil"),
            data_root.join("sub/../ws-evil"),
            escaped_parent.join("../ws-ckpt-data/ws-evil"),
            root.path().join("missing-shortcut/../ws-ckpt-data/ws-evil"),
        ] {
            let mut bad_manifest = persist::load_state(&state_dir).unwrap().unwrap();
            let mut bad_entry = bad_manifest.workspaces[0].clone();
            bad_entry.ws_id = "ws-evil".into();
            bad_entry.workspace_path = internal_path.clone();
            bad_manifest.workspaces.push(bad_entry);

            let err = DaemonState::rebuild_from_persisted(
                &bad_manifest,
                config.clone(),
                backend.clone(),
                state_dir.clone(),
                "persisted",
            )
            .await
            .err()
            .expect("genuine internal storage path must be rejected");
            assert!(
                format!("{err:#}").contains("outside backend storage"),
                "unexpected error for {internal_path:?}: {err:#}"
            );
        }
    }

    #[tokio::test]
    async fn detached_legacy_dotdot_recovers_with_canonical_index_or_preserves_index_across_shutdown_restart(
    ) {
        let root = tempfile::tempdir().unwrap();
        let data_root = root.path().join("data");
        for ws_id in ["ws-recover", "ws-preserve", "ws-alias-preserve"] {
            std::fs::create_dir_all(data_root.join(ws_id)).unwrap();
        }
        let state_dir = root.path().join("state");
        std::fs::create_dir_all(&state_dir).unwrap();

        let mut config = test_config();
        config.mount_path = data_root.clone();
        config.backend_type = "btrfs-base".to_string();
        config.btrfs_mount = Some(data_root.clone());
        let backend: Arc<dyn StorageBackend> =
            Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
                data_root.clone(),
                root.path().join("loop.img"),
            ));

        // 1. Detached leaf symlink with real unredirected parent chain + canonical index:
        //    migrates anchor, restores leaf symlink, and starts watcher.
        let parent_ok = root.path().join("parent-ok");
        std::fs::create_dir_all(parent_ok.join("tmp")).unwrap();
        let canonical_ok = parent_ok.join("project");
        let raw_ok = parent_ok.join("tmp/../project");

        // 2. Detached leaf symlink with redirected `tmp` symlink + canonical index:
        //    must stay quarantined without clobbering canonical `index.json` across shutdown/restart,
        //    and recover cleanly once `tmp` is restored as a real directory.
        let parent_redir = root.path().join("parent-redir");
        std::fs::create_dir_all(&parent_redir).unwrap();
        let redirected_target = root.path().join("redirected-target");
        std::fs::create_dir_all(&redirected_target).unwrap();
        std::os::unix::fs::symlink(&redirected_target, parent_redir.join("tmp")).unwrap();
        let canonical_redir = parent_redir.join("project");
        let raw_redir = parent_redir.join("tmp/../project");

        // 3. Detached leaf symlink with legacy parent alias (`alias/project`) and canonical
        //    `index.json` (`real/project`) when BOTH parent alias and leaf are missing:
        //    must preserve canonical `index.json` across shutdown/restart, then migrate and
        //    recover once `alias -> real` is restored.
        let real_alias_parent = root.path().join("real-alias-parent");
        std::fs::create_dir_all(&real_alias_parent).unwrap();
        let missing_alias_parent = root.path().join("missing-alias-parent");
        let canonical_alias = real_alias_parent.join("project");
        let raw_alias = missing_alias_parent.join("project");

        // Seed a minimal state.json template and both canonical index.json files.
        let seed_parent = root.path().join("seed-parent");
        std::fs::create_dir_all(&seed_parent).unwrap();
        let seed_anchor = seed_parent.join("seed");
        std::fs::create_dir_all(data_root.join("ws-seed")).unwrap();
        std::os::unix::fs::symlink(data_root.join("ws-seed"), &seed_anchor).unwrap();
        let initial = DaemonState::new(config.clone(), backend.clone(), state_dir.clone());
        initial
            .register_workspace(
                "ws-seed".into(),
                seed_anchor.clone(),
                SnapshotIndex::new(seed_anchor),
            )
            .unwrap();
        initial.save_manifest().await.unwrap();

        let ok_index_dir = initial.index_dir("ws-recover");
        std::fs::create_dir_all(&ok_index_dir).unwrap();
        index_store::save(&ok_index_dir, &SnapshotIndex::new(canonical_ok.clone()))
            .await
            .unwrap();

        let redir_index_dir = initial.index_dir("ws-preserve");
        std::fs::create_dir_all(&redir_index_dir).unwrap();
        index_store::save(
            &redir_index_dir,
            &SnapshotIndex::new(canonical_redir.clone()),
        )
        .await
        .unwrap();

        let alias_index_dir = initial.index_dir("ws-alias-preserve");
        std::fs::create_dir_all(&alias_index_dir).unwrap();
        index_store::save(
            &alias_index_dir,
            &SnapshotIndex::new(canonical_alias.clone()),
        )
        .await
        .unwrap();

        let mut manifest = persist::load_state(&state_dir).unwrap().unwrap();
        let template = manifest.workspaces.pop().unwrap();
        let mut entry_ok = template.clone();
        entry_ok.ws_id = "ws-recover".into();
        entry_ok.workspace_path = raw_ok;
        let mut entry_redir = template.clone();
        entry_redir.ws_id = "ws-preserve".into();
        entry_redir.workspace_path = raw_redir.clone();
        let mut entry_alias = template;
        entry_alias.ws_id = "ws-alias-preserve".into();
        entry_alias.workspace_path = raw_alias.clone();
        manifest.workspaces = vec![entry_ok, entry_redir, entry_alias];

        // Startup cycle 1
        let rebuilt1 = DaemonState::rebuild_from_persisted(
            &manifest,
            config.clone(),
            backend.clone(),
            state_dir.clone(),
            "persisted",
        )
        .await
        .unwrap();
        rebuilt1.save_manifest().await.unwrap();
        crate::util::ensure_symlinks(&rebuilt1).await;

        let ok_ws = rebuilt1.get_by_wsid("ws-recover").unwrap();
        assert_eq!(ok_ws.read().await.path, canonical_ok);
        assert!(std::fs::symlink_metadata(&canonical_ok).is_ok());
        assert!(rebuilt1.has_watcher("ws-recover"));
        assert!(rebuilt1.detached_registration_error(&ok_ws).await.is_none());

        let preserve_ws = rebuilt1.get_by_wsid("ws-preserve").unwrap();
        assert_eq!(preserve_ws.read().await.path, raw_redir);
        assert_eq!(
            preserve_ws.read().await.index.workspace_path,
            canonical_redir
        );
        assert!(!rebuilt1.has_watcher("ws-preserve"));
        assert!(std::fs::symlink_metadata(&canonical_redir).is_err());
        assert!(std::fs::symlink_metadata(redirected_target.join("project")).is_err());

        let alias_preserve_ws = rebuilt1.get_by_wsid("ws-alias-preserve").unwrap();
        assert_eq!(alias_preserve_ws.read().await.path, raw_alias);
        assert_eq!(
            alias_preserve_ws.read().await.index.workspace_path,
            canonical_alias
        );
        assert!(!rebuilt1.has_watcher("ws-alias-preserve"));
        assert!(std::fs::symlink_metadata(&canonical_alias).is_err());

        // Simulate shutdown_daemon flushing every workspace index + manifest
        for ws in &rebuilt1.all_workspaces() {
            let guard = ws.read().await;
            index_store::save(&rebuilt1.index_dir(&guard.ws_id), &guard.index)
                .await
                .unwrap();
        }
        rebuilt1.save_manifest().await.unwrap();

        let redir_idx_after_shutdown: SnapshotIndex = serde_json::from_str(
            &std::fs::read_to_string(redir_index_dir.join(INDEX_FILE)).unwrap(),
        )
        .unwrap();
        assert_eq!(
            redir_idx_after_shutdown.workspace_path, canonical_redir,
            "shutdown must preserve canonical index.json instead of overwriting with raw '..' path"
        );
        let alias_idx_after_shutdown: SnapshotIndex = serde_json::from_str(
            &std::fs::read_to_string(alias_index_dir.join(INDEX_FILE)).unwrap(),
        )
        .unwrap();
        assert_eq!(
            alias_idx_after_shutdown.workspace_path, canonical_alias,
            "shutdown must preserve canonical index.json instead of overwriting with unverified alias"
        );

        // Startup cycle 2 (still redirected / alias still missing): index.json stays canonical across restart + shutdown
        let manifest2 = persist::load_state(&state_dir).unwrap().unwrap();
        let rebuilt2 = DaemonState::rebuild_from_persisted(
            &manifest2,
            config.clone(),
            backend.clone(),
            state_dir.clone(),
            "persisted",
        )
        .await
        .unwrap();
        crate::util::ensure_symlinks(&rebuilt2).await;
        assert!(!rebuilt2.has_watcher("ws-preserve"));
        assert!(!rebuilt2.has_watcher("ws-alias-preserve"));
        for ws in &rebuilt2.all_workspaces() {
            let guard = ws.read().await;
            index_store::save(&rebuilt2.index_dir(&guard.ws_id), &guard.index)
                .await
                .unwrap();
        }
        rebuilt2.save_manifest().await.unwrap();

        let redir_idx_after_cycle2: SnapshotIndex = serde_json::from_str(
            &std::fs::read_to_string(redir_index_dir.join(INDEX_FILE)).unwrap(),
        )
        .unwrap();
        assert_eq!(redir_idx_after_cycle2.workspace_path, canonical_redir);
        let alias_idx_after_cycle2: SnapshotIndex = serde_json::from_str(
            &std::fs::read_to_string(alias_index_dir.join(INDEX_FILE)).unwrap(),
        )
        .unwrap();
        assert_eq!(alias_idx_after_cycle2.workspace_path, canonical_alias);

        // Startup cycle 3: restore `parent-redir/tmp` and `missing-alias-parent -> real-alias-parent`;
        // preserved canonical indices enable full migration, symlink restoration, and watcher recovery.
        std::fs::remove_file(parent_redir.join("tmp")).unwrap();
        std::fs::create_dir(parent_redir.join("tmp")).unwrap();
        std::os::unix::fs::symlink(&real_alias_parent, &missing_alias_parent).unwrap();
        let manifest3 = persist::load_state(&state_dir).unwrap().unwrap();
        let rebuilt3 = DaemonState::rebuild_from_persisted(
            &manifest3,
            config,
            backend,
            state_dir.clone(),
            "persisted",
        )
        .await
        .unwrap();
        rebuilt3.save_manifest().await.unwrap();
        crate::util::ensure_symlinks(&rebuilt3).await;

        let recovered_ws = rebuilt3.get_by_wsid("ws-preserve").unwrap();
        assert_eq!(recovered_ws.read().await.path, canonical_redir);
        assert!(std::fs::symlink_metadata(&canonical_redir).is_ok());
        assert!(rebuilt3.has_watcher("ws-preserve"));
        assert!(rebuilt3
            .detached_registration_error(&recovered_ws)
            .await
            .is_none());

        let recovered_alias_ws = rebuilt3.get_by_wsid("ws-alias-preserve").unwrap();
        assert_eq!(recovered_alias_ws.read().await.path, canonical_alias);
        assert!(std::fs::symlink_metadata(&canonical_alias).is_ok());
        assert!(rebuilt3.has_watcher("ws-alias-preserve"));
        assert!(rebuilt3
            .detached_registration_error(&recovered_alias_ws)
            .await
            .is_none());
        let final_manifest = persist::load_state(&state_dir).unwrap().unwrap();
        let saved_alias = final_manifest
            .workspaces
            .iter()
            .find(|w| w.ws_id == "ws-alias-preserve")
            .unwrap();
        assert_eq!(saved_alias.workspace_path, canonical_alias);
    }

    #[tokio::test]
    async fn restart_with_redirected_parent_neither_creates_link_nor_rewrites_manifest() {
        let root = tempfile::tempdir().unwrap();
        let data_root = root.path().join("data");
        let ws_id = "ws-redirected";
        std::fs::create_dir_all(data_root.join(ws_id)).unwrap();
        let state_dir = root.path().join("state");
        std::fs::create_dir_all(&state_dir).unwrap();

        let real_parent = root.path().join("real-parent");
        std::fs::create_dir_all(&real_parent).unwrap();
        let anchor = real_parent.join("workspace");
        std::os::unix::fs::symlink(data_root.join(ws_id), &anchor).unwrap();

        let mut config = test_config();
        config.mount_path = data_root.clone();
        config.backend_type = "btrfs-base".to_string();
        config.btrfs_mount = Some(data_root.clone());

        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            data_root.clone(),
            data_root.join("loop.img"),
        ));
        let initial = DaemonState::new(config.clone(), backend.clone(), state_dir.clone());
        initial
            .register_workspace(
                ws_id.to_string(),
                anchor.clone(),
                SnapshotIndex::new(anchor.clone()),
            )
            .unwrap();
        initial.save_manifest().await.unwrap();

        // Simulate offline parent redirection: replace `real_parent` with a symlink
        // to `redirected` while the daemon is stopped.
        std::fs::remove_file(&anchor).unwrap();
        std::fs::remove_dir(&real_parent).unwrap();
        let redirected = root.path().join("redirected");
        std::fs::create_dir_all(&redirected).unwrap();
        std::os::unix::fs::symlink(&redirected, &real_parent).unwrap();

        // Run the real restart sequence (`rebuild_from_persisted` -> `save_manifest`
        // -> `util::ensure_symlinks`).
        let manifest = persist::load_state(&state_dir).unwrap().unwrap();
        let rebuilt = DaemonState::rebuild_from_persisted(
            &manifest,
            config,
            backend,
            state_dir.clone(),
            "persisted",
        )
        .await
        .unwrap();
        rebuilt.save_manifest().await.unwrap();
        crate::util::ensure_symlinks(&rebuilt).await;

        assert!(
            std::fs::symlink_metadata(redirected.join("workspace")).is_err(),
            "restart must not create a workspace symlink inside the redirected directory"
        );
        let saved = persist::load_state(&state_dir).unwrap().unwrap();
        assert_eq!(
            saved.workspaces[0].workspace_path, anchor,
            "restart must not rewrite state.json to the redirected parent target"
        );
        assert!(!rebuilt.has_watcher(ws_id));
        assert!(!rebuilt.registration_is_live(ws_id, &anchor).await);
    }

    #[test]
    fn missing_parent_does_not_hide_an_existing_registration() {
        let root = tempfile::tempdir().unwrap();
        let parent = root.path().join("parent");
        std::fs::create_dir(&parent).unwrap();
        let anchor = parent.join("workspace");
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        state
            .register_workspace(
                "ws-detached".into(),
                anchor.clone(),
                SnapshotIndex::new(anchor.clone()),
            )
            .unwrap();
        std::fs::remove_dir(&parent).unwrap();
        let workspace = state.get_by_path(&anchor).unwrap();
        assert!(state.exact_registration_is_current(&anchor, "ws-detached", &workspace));
        assert_eq!(
            state.wsid_for_exact_registration_path(&anchor).as_deref(),
            Some("ws-detached")
        );
        assert!(state
            .register_workspace("ws-new".into(), anchor.clone(), SnapshotIndex::new(anchor))
            .is_err());
    }

    #[tokio::test]
    async fn restart_retains_registration_when_parent_was_removed() {
        let root = tempfile::tempdir().unwrap();
        let parent = root.path().join("parent");
        std::fs::create_dir(&parent).unwrap();
        let anchor = parent.join("workspace");
        let state_dir = root.path().join("state");
        let state = DaemonState::new(test_config(), test_backend(), state_dir.clone());
        state
            .register_workspace(
                "ws-detached".into(),
                anchor.clone(),
                SnapshotIndex::new(anchor.clone()),
            )
            .unwrap();
        state.save_manifest().await.unwrap();
        let manifest = persist::load_state(&state_dir).unwrap().unwrap();
        std::fs::remove_dir(&parent).unwrap();
        let rebuilt = DaemonState::rebuild_from_persisted(
            &manifest,
            test_config(),
            test_backend(),
            state_dir,
            "persisted",
        )
        .await
        .unwrap();
        let workspace = rebuilt.get_by_path(&anchor).unwrap();
        assert_eq!(workspace.read().await.path, anchor);
        assert!(rebuilt
            .detached_registration_error(&workspace)
            .await
            .is_some());
    }

    #[test]
    fn missing_parent_normalization_rejects_ambiguous_paths() {
        let root = tempfile::tempdir().unwrap();
        let missing = root.path().join("missing");
        assert_eq!(
            normalize_registration_path(&missing.join("child/workspace")).unwrap(),
            missing.join("child/workspace")
        );
        assert!(normalize_registration_path(&missing.join("../workspace")).is_err());
        let broken = root.path().join("broken");
        std::os::unix::fs::symlink(&missing, &broken).unwrap();
        assert!(normalize_registration_path(&broken.join("workspace")).is_err());
        assert!(normalize_registration_path(&broken.join("child/workspace")).is_err());
    }

    #[tokio::test]
    async fn persisted_conflicting_registration_fails_without_choosing_an_owner() {
        let root = tempfile::tempdir().unwrap();
        let state = unregister_restart_fixture(root.path()).await;
        let mut manifest = persist::load_state(&state.state_dir).unwrap().unwrap();
        let mut conflict = manifest.workspaces[0].clone();
        conflict.ws_id = "ws-conflict".into();
        manifest.workspaces.push(conflict);
        let result = DaemonState::rebuild_from_persisted(
            &manifest,
            test_config(),
            state.backend.clone(),
            state.state_dir.clone(),
            "persisted",
        )
        .await;
        assert!(
            matches!(result, Err(error) if format!("{error:#}").contains("already registered"))
        );
    }

    #[tokio::test]
    async fn persisted_internal_registration_is_rejected() {
        let root = tempfile::tempdir().unwrap();
        let state = unregister_restart_fixture(root.path()).await;
        let mut manifest = persist::load_state(&state.state_dir).unwrap().unwrap();
        manifest.workspaces[0].workspace_path = state.backend.data_root().join("ws-restart");
        let result = DaemonState::rebuild_from_persisted(
            &manifest,
            test_config(),
            state.backend.clone(),
            state.state_dir.clone(),
            "persisted",
        )
        .await;
        assert!(
            matches!(result, Err(error) if format!("{error:#}").contains("outside backend storage"))
        );
    }

    #[test]
    fn registration_boundary_resolves_backend_root_alias() {
        let root = tempfile::tempdir().unwrap();
        let data_root = root.path().join("data");
        std::fs::create_dir(&data_root).unwrap();
        let alias = root.path().join("data-alias");
        std::os::unix::fs::symlink(&data_root, &alias).unwrap();
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            alias.clone(),
            root.path().join("test.img"),
        ));
        let state = DaemonState::new(test_config(), backend, root.path().join("state"));
        for path in [
            data_root.join("ws-a"),
            alias.join("ws-a"),
            data_root.clone(),
            alias.clone(),
            PathBuf::from("/"),
        ] {
            assert!(state
                .register_workspace("ws-a".into(), path.clone(), SnapshotIndex::new(path))
                .is_err());
        }
        let user = root.path().join("user");
        std::os::unix::fs::symlink(data_root.join("ws-a"), &user).unwrap();
        assert!(!state.registration_path_is_internal(&user).unwrap());
        state
            .register_workspace("ws-a".into(), user.clone(), SnapshotIndex::new(user))
            .unwrap();
    }

    #[test]
    fn normalization_preserves_symlink_parent_semantics() {
        let root = tempfile::tempdir().unwrap();
        let real = root.path().join("real");
        std::fs::create_dir_all(real.join("child")).unwrap();
        let alias = root.path().join("alias");
        std::os::unix::fs::symlink(real.join("child"), &alias).unwrap();
        assert_eq!(
            normalize_registration_path(&alias.join("../workspace")).unwrap(),
            real.join("workspace")
        );
        let anchor = real.join("workspace");
        std::os::unix::fs::symlink(root.path().join("other"), &anchor).unwrap();
        assert_eq!(normalize_registration_path(&anchor).unwrap(), anchor);
    }

    #[test]
    fn concurrent_registration_has_one_owner_and_atomic_reverse_index() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("workspace");
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let barrier = Arc::new(std::sync::Barrier::new(8));
        let results: Vec<_> = (0..8)
            .map(|i| {
                let state = Arc::clone(&state);
                let barrier = Arc::clone(&barrier);
                let path = path.clone();
                std::thread::spawn(move || {
                    barrier.wait();
                    state
                        .register_workspace(
                            format!("ws-{i}"),
                            path.clone(),
                            SnapshotIndex::new(path),
                        )
                        .is_ok()
                })
            })
            .collect();
        assert_eq!(
            results
                .into_iter()
                .map(|thread| thread.join().unwrap())
                .filter(|ok| *ok)
                .count(),
            1
        );
        let entries = state.collect_workspace_entries();
        assert_eq!(entries.len(), 1);
        assert_eq!(state.all_workspaces().len(), 1);
        assert!(Arc::ptr_eq(
            &state.get_by_path(&path).unwrap(),
            &state.get_by_wsid(&entries[0].ws_id).unwrap()
        ));
    }

    // ── Watcher re-arm after inode swap (rollback) ─────────────────────

    /// Registration layout with a symlink, like the daemon's own: register
    /// the anchor, watch the resolved live directory.
    fn watcher_fixture() -> (tempfile::TempDir, DaemonState, std::path::PathBuf) {
        let root = tempfile::tempdir().unwrap();
        let live = root.path().join("live");
        std::fs::create_dir(&live).unwrap();
        let anchor = root.path().join("ws");
        std::os::unix::fs::symlink(&live, &anchor).unwrap();
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        state
            .register_workspace(
                "ws".to_string(),
                anchor.clone(),
                SnapshotIndex::new(anchor.clone()),
            )
            .unwrap();
        (root, state, anchor)
    }

    fn stored_target(state: &DaemonState, ws_id: &str) -> (u64, u64) {
        state
            .watchers
            .lock()
            .unwrap()
            .get(ws_id)
            .map(|w| w.target_identity())
            .expect("watcher must be registered")
    }

    /// Swap the live directory behind the registration symlink with plain
    /// fs ops — the same shape as the btrfs rollback (rename aside, create
    /// replacement, delete old), no btrfs needed.
    fn swap_live_inode(root: &std::path::Path) {
        let live = root.join("live");
        let aside = root.join("live.rollback-tmp");
        std::fs::rename(&live, &aside).unwrap();
        std::fs::create_dir(&live).unwrap();
        std::fs::write(live.join("canary"), "new subvolume").unwrap();
        std::fs::remove_dir_all(&aside).unwrap();
    }

    #[tokio::test]
    async fn overlapping_rollback_pauses_restore_coverage_after_the_last_swap() {
        let (_root, state, parent) = watcher_fixture();
        let child = parent.join("child");
        std::fs::create_dir(&child).unwrap();
        for (id, path) in [("ws", &parent), ("child", &child)] {
            state.register_watcher(id.to_string(), WorkspaceWatcher::start(path).unwrap());
        }

        let parent_pause = WorkspaceWatcher::pause_for_rollback(&parent).unwrap();
        let child_pause = WorkspaceWatcher::pause_for_rollback(&child).unwrap();
        drop(parent_pause);
        for (id, path) in [("ws", &parent), ("child", &child)] {
            assert!(!state.has_watcher(id));
            assert_eq!(
                state.check_workspace_quiescent(id, Some(path)).await,
                Quiescence::MonitoringUnavailable
            );
        }

        drop(child_pause);
        assert!(state.has_watcher("ws"));
        assert!(state.has_watcher("child"));
    }

    #[cfg(target_os = "linux")]
    fn inotify_watch_count() -> usize {
        std::fs::read_dir("/proc/self/fdinfo")
            .unwrap()
            .filter_map(|entry| std::fs::read_to_string(entry.unwrap().path()).ok())
            .map(|info| {
                info.lines()
                    .filter(|line| line.starts_with("inotify wd:"))
                    .count()
            })
            .sum()
    }

    #[cfg(target_os = "linux")]
    async fn assert_repeated_swaps_release_watches(test_name: &str, pause_before_swap: bool) {
        use std::fs;
        use std::sync::atomic::Ordering;
        use std::time::Duration;

        // Other unit tests watch directories concurrently. Run just this
        // case in a fresh process so its fdinfo counts have an exact baseline.
        const ISOLATED_TEST: &str = "WS_CKPT_WATCH_COUNT_TEST";
        if std::env::var(ISOLATED_TEST).as_deref() != Ok(test_name) {
            let output = std::process::Command::new(std::env::current_exe().unwrap())
                .args(["--exact", test_name, "--nocapture"])
                .env(ISOLATED_TEST, test_name)
                .output()
                .unwrap();
            assert!(
                output.status.success()
                    && String::from_utf8_lossy(&output.stdout).contains("1 passed"),
                "{test_name}:\n{}\n{}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
            return;
        }

        let root = tempfile::tempdir().unwrap();
        let live = root.path().join("live");
        let child = live.join("child");
        let file = child.join("sub/data");
        let workspaces = [("ws", &live), ("child", &child)];
        let create_tree = || {
            fs::create_dir_all(file.parent().unwrap()).unwrap();
            fs::write(&file, "original").unwrap();
        };
        create_tree();
        // The shared instance owns one permanent watch for its in-band
        // delivery-proof directory; initialize it before the baseline so the
        // assertions below count only the workspace's own descriptors.
        crate::fs_watcher::ensure_shared_watcher_for_test().unwrap();
        let baseline = inotify_watch_count();
        let state = DaemonState::new(test_config(), test_backend(), test_state_dir());
        for (id, path) in workspaces {
            state
                .register_workspace(id.into(), path.clone(), SnapshotIndex::new(path.clone()))
                .unwrap();
            state.register_watcher(id.into(), WorkspaceWatcher::start(path).unwrap());
        }
        // The two registrations share the three directories' descriptors.
        assert_eq!(inotify_watch_count(), baseline + 3);

        for round in 0..4 {
            let pause =
                pause_before_swap.then(|| WorkspaceWatcher::pause_for_rollback(&live).unwrap());
            if pause.is_some() {
                assert_eq!(inotify_watch_count(), baseline, "paused round {round}");
            }
            // Keep the old trees alive so the kernel cannot free their watches
            // for us when they are deleted.
            fs::rename(&live, root.path().join(format!("retired-{round}"))).unwrap();
            create_tree();
            drop(pause);
            if !pause_before_swap {
                // A child can be the first workspace to notice the parent swap.
                assert_ne!(
                    state.check_workspace_quiescent("child", Some(&child)).await,
                    Quiescence::MonitoringUnavailable,
                    "self-heal failed in round {round}"
                );
            }
            assert_eq!(inotify_watch_count(), baseline + 3, "round {round}");

            let watermarks = workspaces.map(|(id, path)| {
                assert!(state.has_watcher(id), "{id} is uncovered in round {round}");
                assert!(state.watcher_target_is_current(id, path));
                let activity = state
                    .watchers
                    .lock()
                    .unwrap()
                    .get(id)
                    .unwrap()
                    .last_activity();
                let before = activity.load(Ordering::Acquire);
                (activity, before)
            });
            while watermarks
                .iter()
                .any(|(_, before)| crate::fs_watcher::activity_now_ms() <= *before)
            {
                tokio::time::sleep(Duration::from_millis(1)).await;
            }
            fs::write(&file, "changed").unwrap();
            tokio::time::timeout(Duration::from_secs(5), async {
                while watermarks
                    .iter()
                    .any(|(activity, before)| activity.load(Ordering::Acquire) <= *before)
                {
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            })
            .await
            .unwrap_or_else(|_| panic!("parent or child missed the write in round {round}"));
        }

        state.unregister_workspace("child").await;
        state.unregister_workspace("ws").await;
        assert_eq!(inotify_watch_count(), baseline);
    }

    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn repeated_rollback_swaps_release_watches() {
        assert_repeated_swaps_release_watches(
            "state::tests::repeated_rollback_swaps_release_watches",
            true,
        )
        .await;
    }

    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn repeated_self_heal_swaps_release_watches() {
        assert_repeated_swaps_release_watches(
            "state::tests::repeated_self_heal_swaps_release_watches",
            false,
        )
        .await;
    }

    #[tokio::test]
    async fn quiescence_check_self_heals_a_stale_watch() {
        // Swap the inode WITHOUT going through rollback (simulating any
        // other swap path or a failed proactive re-arm): the check must
        // leave a stored watch targeting the new inode.
        use std::os::unix::fs::MetadataExt;
        let (root, state, anchor) = watcher_fixture();
        let watcher =
            crate::fs_watcher::WorkspaceWatcher::start(&anchor).expect("arm initial watch");
        state.register_watcher("ws".to_string(), watcher);

        swap_live_inode(root.path());

        assert_eq!(
            state.check_workspace_quiescent("ws", None).await,
            Quiescence::Safe
        );
        let new_meta = std::fs::metadata(&anchor).unwrap();
        assert_eq!(
            stored_target(&state, "ws"),
            (new_meta.dev(), new_meta.ino()),
            "the stale watch must have been re-armed onto the replacement inode"
        );
    }

    #[tokio::test]
    async fn rearm_is_a_noop_when_the_target_is_current() {
        // Healthy path: no swap, the quiescence check must not churn the
        // watcher (pinned via the monotonic seq).
        let (_root, state, anchor) = watcher_fixture();
        let watcher =
            crate::fs_watcher::WorkspaceWatcher::start(&anchor).expect("arm initial watch");
        let seq = watcher.watch_seq();
        state.register_watcher("ws".to_string(), watcher);

        assert_eq!(
            state.check_workspace_quiescent("ws", None).await,
            Quiescence::Safe
        );
        assert_eq!(
            state
                .watchers
                .lock()
                .unwrap()
                .get("ws")
                .unwrap()
                .watch_seq(),
            seq,
            "a current watch must not be re-armed"
        );
    }

    #[tokio::test]
    async fn rearm_survives_a_missing_registration_path() {
        // Detached registration: the path cannot be resolved; the re-arm
        // fails, the old watch is retained, and the quiescence check keeps
        // today's contract (true — the detached-registration guard refuses
        // operations anyway).
        let (root, state, anchor) = watcher_fixture();
        let watcher =
            crate::fs_watcher::WorkspaceWatcher::start(&anchor).expect("arm initial watch");
        let old_target = watcher.target_identity();
        state.register_watcher("ws".to_string(), watcher);

        std::fs::remove_file(root.path().join("ws")).unwrap();
        assert!(!state.rearm_watcher("ws", &anchor));
        assert_eq!(stored_target(&state, "ws"), old_target);
        assert_eq!(
            state.check_workspace_quiescent("ws", None).await,
            Quiescence::Safe
        );
    }

    #[tokio::test]
    async fn rollback_swap_leaves_a_stale_watch_that_the_guard_detects() {
        // The hazard itself, pinned structurally: after the inode swap the
        // OLD watch (left by a rollback that did not re-arm) targets an
        // inode that is no longer behind the registration path — which is
        // exactly what `watcher_target_is_current` exists to detect.
        use std::os::unix::fs::MetadataExt;
        let (root, state, anchor) = watcher_fixture();
        let watcher =
            crate::fs_watcher::WorkspaceWatcher::start(&anchor).expect("arm initial watch");
        let stale_target = watcher.target_identity();
        state.register_watcher("ws".to_string(), watcher);

        swap_live_inode(root.path());

        let new_meta = std::fs::metadata(&anchor).unwrap();
        assert_ne!(
            stale_target,
            (new_meta.dev(), new_meta.ino()),
            "the swap must have changed the live inode"
        );
        assert!(
            !state.watcher_target_is_current("ws", &anchor),
            "a watch left on the retired inode must be detectable as stale"
        );
    }

    #[tokio::test]
    async fn quiescence_check_does_not_deadlock_under_the_write_lock() {
        // The guarded flows call check_workspace_quiescent while holding the
        // workspace's write lock; the heal path must therefore never block
        // on that lock. A regression to read().await hangs forever — this
        // test fails via timeout instead.
        let (_root, state, anchor) = watcher_fixture();
        let watcher =
            crate::fs_watcher::WorkspaceWatcher::start(&anchor).expect("arm initial watch");
        state.register_watcher("ws".to_string(), watcher);

        let arc = state.get_by_wsid("ws").expect("workspace");
        let _write_guard = arc.write().await;

        let check = state.check_workspace_quiescent("ws", Some(&anchor));
        let verdict = tokio::time::timeout(std::time::Duration::from_secs(5), check)
            .await
            .expect("must not deadlock under the write lock");
        assert_eq!(verdict, Quiescence::Safe);
    }

    #[tokio::test]
    async fn quiescence_heals_a_stale_watch_under_the_caller_held_write_lock() {
        // The reviewed gap: the guarded flows (legacy checkpoint, guarded
        // checkpoint, guarded rollback) hold the workspace write lock when
        // they call the check, so the old opportunistic try_read heal never
        // ran and a stale watch survived every guarded round — its
        // permanently silent flag kept approving snapshots of a live
        // workspace. The caller now hands the registration path to the
        // check, and the heal must run under that held lock.
        use std::os::unix::fs::MetadataExt;
        let (root, state, anchor) = watcher_fixture();
        let watcher =
            crate::fs_watcher::WorkspaceWatcher::start(&anchor).expect("arm initial watch");
        state.register_watcher("ws".to_string(), watcher);

        swap_live_inode(root.path());

        let arc = state.get_by_wsid("ws").expect("workspace");
        let _write_guard = arc.write().await;
        assert_eq!(
            state.check_workspace_quiescent("ws", Some(&anchor)).await,
            Quiescence::Safe
        );
        let new_meta = std::fs::metadata(&anchor).unwrap();
        assert_eq!(
            stored_target(&state, "ws"),
            (new_meta.dev(), new_meta.ino()),
            "the stale watch must heal even while the write lock is held"
        );
    }

    #[tokio::test]
    async fn without_the_caller_path_a_held_write_lock_still_defers_the_heal() {
        // The None path keeps its documented opportunistic contract: under
        // a held write lock it skips the heal this round (it cannot take
        // the read lock). This pins why the guarded flows must pass the
        // registration path instead.
        use std::os::unix::fs::MetadataExt;
        let (root, state, anchor) = watcher_fixture();
        let watcher =
            crate::fs_watcher::WorkspaceWatcher::start(&anchor).expect("arm initial watch");
        let stale_target = watcher.target_identity();
        state.register_watcher("ws".to_string(), watcher);

        swap_live_inode(root.path());
        let new_meta = std::fs::metadata(&anchor).unwrap();
        assert_ne!(stale_target, (new_meta.dev(), new_meta.ino()));

        let arc = state.get_by_wsid("ws").expect("workspace");
        let _write_guard = arc.write().await;
        assert_eq!(
            state.check_workspace_quiescent("ws", None).await,
            Quiescence::Safe
        );
        assert_eq!(
            stored_target(&state, "ws"),
            stale_target,
            "the opportunistic path must not heal under a held write lock"
        );
    }

    #[tokio::test]
    async fn quiescence_gate_fails_closed_while_another_workspace_registers() {
        // The daemon entry point (guarded checkpoint/rollback, regular
        // snapshots) must apply the same registration guard as the watcher
        // helper: a recursive walk on the shared instance pauses event
        // delivery for every workspace, so a silent flag is not evidence
        // (#8448).
        let (_root, state, anchor) = watcher_fixture();
        let watcher =
            crate::fs_watcher::WorkspaceWatcher::start(&anchor).expect("arm initial watch");
        state.register_watcher("ws".to_string(), watcher);

        // Another workspace's registration is walking the shared instance.
        let hold = crate::fs_watcher::TestRegistrationHold::begin();
        assert_eq!(
            state.check_workspace_quiescent("ws", Some(&anchor)).await,
            Quiescence::Writing,
            "an in-flight registration walk must void the daemon's silence evidence"
        );

        // Once the walk ends and its queued events drain, the idle workspace
        // is safe again.
        drop(hold);
        tokio::time::sleep(std::time::Duration::from_millis(400)).await;
        assert_eq!(
            state.check_workspace_quiescent("ws", Some(&anchor)).await,
            Quiescence::Safe
        );
    }

    #[tokio::test]
    async fn gate_reobserves_after_a_fast_barrier_reply() {
        use crate::fs_watcher::{activity_now_ms, quiescent_after, QUIET_WINDOW_MS};
        use std::sync::atomic::Ordering;
        use std::time::Duration;

        // #9777 review: a barrier that replies after the gate sampled its
        // quiescence inputs must still disable the idle shortcut. The hook
        // releases the held reply between the sample and the readiness check,
        // which is exactly the interleaving that used to return Safe without
        // waiting a quiet window.
        let (_root, state, anchor) = watcher_fixture();
        let watcher = crate::fs_watcher::WorkspaceWatcher::start(&anchor).expect("arm watch");
        let shared = std::sync::Arc::clone(watcher.shared());
        let activity = watcher.last_activity();
        state.register_watcher("ws".to_string(), watcher);
        // Only the fast reply should disable the idle shortcut.
        tokio::time::timeout(Duration::from_secs(3), async {
            while shared.delivery_settling()
                || !quiescent_after(activity.load(Ordering::Acquire), activity_now_ms())
            {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("watcher did not become idle");
        shared.freeze_settle_clock_for_test();

        let (release, held) = std::sync::mpsc::channel();
        shared.hold_barrier_reply_for_test(held);
        shared.stall_barrier_for_test();
        assert_eq!(
            state.check_workspace_quiescent("ws", Some(&anchor)).await,
            Quiescence::Writing,
            "a walk with no barrier must not be reported Safe"
        );

        let hook_shared = std::sync::Arc::clone(&shared);
        shared.set_gate_sample_hook_for_test(Box::new(move || {
            release.send(()).unwrap();
            hook_shared.wait_until_walk_covered_for_test();
            assert!(hook_shared.delivery_settling());
        }));
        // Only the gate's sleep advances virtual time. Scheduling delays
        // during the synchronous barrier exchange cannot count as a wait.
        tokio::time::pause();
        let start = tokio::time::Instant::now();
        assert_eq!(
            state.check_workspace_quiescent("ws", Some(&anchor)).await,
            Quiescence::Safe
        );
        assert!(
            start.elapsed() >= Duration::from_millis(QUIET_WINDOW_MS),
            "a reply after sampling must force a full quiet window"
        );
    }

    #[tokio::test]
    async fn a_stalled_delivery_loop_is_not_reported_as_quiescent() {
        // The load-only flake this gates: with the shared event loop starved,
        // the watermark stays stale while writes queue up, and the gate used
        // to report `Safe` for a live workspace. Holding the proof reply
        // simulates that stall; the gate must fail closed instead.
        let (_root, state, anchor) = watcher_fixture();
        let watcher =
            crate::fs_watcher::WorkspaceWatcher::start(&anchor).expect("arm initial watch");
        let shared = std::sync::Arc::clone(watcher.shared());
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        while crate::fs_watcher::delivery_paused(&shared) {
            assert!(
                std::time::Instant::now() < deadline,
                "registration never became quiet"
            );
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
        let (entered, release) = shared.hold_delivery_loop_for_test();
        state.register_watcher("ws".to_string(), watcher);
        // Keep `state` alive outside the task: dropping it while the loop is
        // held would block on `unwatch`'s reply.
        let state = std::sync::Arc::new(state);
        let check_state = std::sync::Arc::clone(&state);
        let check = tokio::spawn(async move {
            check_state
                .check_workspace_quiescent("ws", Some(&anchor))
                .await
        });
        tokio::task::spawn_blocking(move || {
            entered
                .recv_timeout(std::time::Duration::from_secs(5))
                .expect("the event loop must enter the hold on the proof marker")
        })
        .await
        .expect("wait task");
        let verdict = tokio::time::timeout(std::time::Duration::from_secs(10), check)
            .await
            .expect("the gate must not hang on a stalled loop")
            .expect("check task");
        let _ = release.send(());
        assert_eq!(
            verdict,
            Quiescence::Writing,
            "an unprovable delivery loop must not be reported as quiescent"
        );
    }

    #[tokio::test]
    async fn a_freshly_rearmed_watch_observes_an_already_active_writer() {
        // The reviewed gap: after the heal re-arms a stale watch mid-write,
        // the fresh watcher's flag starts false and is set asynchronously by
        // its forwarder task, so the check must not shortcut to Safe before
        // the quiet-period observation has seen an already-active writer.
        // A writer that stays active across the whole check window plays the
        // reviewer's container-reproduction role.
        let (root, state, anchor) = watcher_fixture();
        let watcher =
            crate::fs_watcher::WorkspaceWatcher::start(&anchor).expect("arm initial watch");
        state.register_watcher("ws".to_string(), watcher);
        swap_live_inode(root.path());

        let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let writer = {
            let stop = std::sync::Arc::clone(&stop);
            let live = std::fs::canonicalize(&anchor).expect("live dir");
            std::thread::spawn(move || {
                use std::io::Write as _;
                let file = std::fs::File::create(live.join("busy.log")).unwrap();
                let mut writer = std::io::BufWriter::new(file);
                // Write faster than the observation's 100 ms window can
                // elapse without an event, so a loaded runner cannot starve
                // the forwarder for the whole window.
                while !stop.load(std::sync::atomic::Ordering::Relaxed) {
                    writeln!(writer, "busy").unwrap();
                    writer.flush().unwrap();
                    std::thread::sleep(std::time::Duration::from_millis(1));
                }
            })
        };

        // The heal re-arms the stale watch while the writer is active; the
        // check must complete the quiet-period observation and report the
        // writer instead of trusting the fresh flag's initial false.
        let verdict = state.check_workspace_quiescent("ws", Some(&anchor)).await;
        stop.store(true, std::sync::atomic::Ordering::Relaxed);
        writer.join().unwrap();
        assert_eq!(
            verdict,
            Quiescence::Writing,
            "an already-active writer must be observed after the re-arm"
        );

        // Once the writer stops and the quiet period passes, the next check
        // returns to Safe on the now-current watch.
        tokio::time::sleep(std::time::Duration::from_millis(300)).await;
        assert_eq!(
            state.check_workspace_quiescent("ws", Some(&anchor)).await,
            Quiescence::Safe
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn backfill_legacy_owner_uid_persists_to_disk_before_live_loss() {
        use std::os::unix::fs::MetadataExt;

        let dir = tempfile::tempdir().unwrap();
        let index_dir = dir.path().join("index");
        let live_ws = dir.path().join("workspace");
        std::fs::create_dir_all(&index_dir).unwrap();
        std::fs::create_dir_all(&live_ws).unwrap();
        let expected_uid = std::fs::metadata(&live_ws).unwrap().uid();

        let mut legacy_index = SnapshotIndex::new(live_ws.clone());
        assert_eq!(legacy_index.owner_uid, None);
        index_store::save(&index_dir, &legacy_index).await.unwrap();

        backfill_and_persist_legacy_owner_uid(&index_dir, &live_ws, "ws-legacy", &mut legacy_index)
            .await;
        assert_eq!(legacy_index.owner_uid, Some(expected_uid));

        // Simulate an abnormal daemon exit followed by removal of the live
        // workspace: reloading index.json from disk still retains owner_uid.
        std::fs::remove_dir_all(&live_ws).unwrap();
        let on_disk = tokio::fs::read_to_string(index_dir.join(INDEX_FILE))
            .await
            .unwrap();
        let reloaded: SnapshotIndex = serde_json::from_str(&on_disk).unwrap();
        assert_eq!(reloaded.owner_uid, Some(expected_uid));
    }
}
