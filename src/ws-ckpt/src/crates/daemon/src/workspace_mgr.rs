use std::path::{Path, PathBuf};
use std::sync::Arc;

use anyhow::Context;
use sha2::{Digest, Sha256};
use tokio::process::Command;
use tracing::{error, info, warn};

use ws_ckpt_common::{
    escape_terminal_text, load_workspace_policy_with_failsafe, ErrorCode, Response, SnapshotIndex,
    SnapshotMeta, WorkspacePolicy, LIVE_CHILD,
};

use crate::state::{normalize_registration_path, DaemonState};
use crate::{fork_recovery, index_store};

/// Local checkpoint created before publishing the fork.
pub(crate) const FORK_INITIAL_SNAPSHOT_ID: &str = "fork-initial";
/// Durable record of the fork's source and local checkpoint identities.
pub(crate) const FORK_ORIGIN_FILE: &str = "fork-origin.json";
/// A promoted workspace keeps its local checkpoint identity after pruning.
pub(crate) const PROMOTED_ORIGIN_FILE: &str = "promoted-origin.json";

/// Durable provenance of a forked workspace, stored beside its snapshot index.
///
/// Kept separate from `state.json` so a manifest rewrite can never lose the
/// only record of where a workspace came from, and so `init` registration
/// (which owns the index directory) remains the one writer of `index.json`.
#[derive(serde::Serialize, serde::Deserialize, Debug, Clone, PartialEq, Eq)]
pub(crate) struct ForkOrigin {
    pub(crate) source_ws_id: String,
    pub(crate) source_snapshot_id: String,
    /// Older records cannot prove that a same-named snapshot is the original.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) source_snapshot_uuid: Option<[u8; 16]>,
    /// This local identity stays with the fork when its parent changes.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) initial_snapshot_uuid: Option<[u8; 16]>,
    pub(crate) created_at: chrono::DateTime<chrono::Utc>,
    /// The workspace this fork used to name, kept when that workspace was
    /// removed and the fork was re-pointed at its grandparent.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) reconnected_from: Option<ForkHop>,
}

pub(crate) use ws_ckpt_common::ForkHop;

// ── helpers ──

/// Persists provenance atomically: a torn `fork-origin.json` would lose the only
/// durable record of where the workspace came from.
pub(crate) async fn write_fork_origin(
    dir: &std::path::Path,
    origin: &ForkOrigin,
) -> anyhow::Result<()> {
    let json = serde_json::to_vec_pretty(origin).context("failed to serialize fork provenance")?;
    let dir = dir.to_path_buf();
    tokio::task::spawn_blocking(move || {
        ws_ckpt_common::persist::atomic_write_strict(&dir, FORK_ORIGIN_FILE, &json, None)
    })
    .await
    .context("fork provenance writer failed")?
}

fn error_resp(code: ErrorCode, msg: impl Into<String>) -> Response {
    Response::Error {
        code,
        message: msg.into(),
    }
}

/// Strip trailing slashes, preserving root "/". Empty stays empty.
fn strip_trailing_slashes(s: &str) -> &str {
    if s.is_empty() {
        return s;
    }
    let trimmed = s.trim_end_matches('/');
    if trimmed.is_empty() {
        "/"
    } else {
        trimmed
    }
}

/// Re-adopt storage only through a verified user-facing registration anchor.
async fn adopt_existing_subvol(
    state: &Arc<DaemonState>,
    ws_id: &str,
    requested_path: std::path::PathBuf,
) -> anyhow::Result<Response> {
    let _wsid_guard = state.lock_wsid(ws_id).await;
    anyhow::ensure!(
        !state.mutation_reserved(ws_id),
        "workspace recovery pending for {ws_id}"
    );
    let data_root = tokio::fs::canonicalize(state.backend.data_root()).await?;
    let live_path = tokio::fs::canonicalize(data_root.join(ws_id)).await?;
    if live_path.parent() != Some(data_root.as_path()) {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            "workspace storage must be a direct child of the data root",
        ));
    }
    let snap_dir = state.index_dir(ws_id);
    let btrfs_snap_dir = state.backend.snapshots_root().join(ws_id);
    let existing_index = match index_store::load(&snap_dir).await {
        Ok(index) => Some(index),
        Err(_) if !snap_dir.join(ws_ckpt_common::INDEX_FILE).try_exists()? => None,
        Err(error) => return Err(error).context("cannot verify workspace ownership from index"),
    };
    let registered_path = normalize_registration_path(
        existing_index
            .as_ref()
            .map_or(requested_path.as_path(), |index| {
                index.workspace_path.as_path()
            }),
    )?;
    if registered_path.starts_with(&data_root) || registered_path == std::path::Path::new("/") {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            "re-adoption requires a user registration path outside managed storage",
        ));
    }
    if tokio::fs::canonicalize(&registered_path)
        .await
        .ok()
        .as_ref()
        != Some(&live_path)
    {
        return Ok(error_resp(ErrorCode::InvalidPath, "recorded workspace owner is detached; restore its registration link before re-adoption"));
    }
    // A missing index is recoverable only with both a user link to this exact
    // live root and the snapshot bucket created by initialization.
    if !tokio::fs::metadata(&btrfs_snap_dir).await?.is_dir() {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            "workspace snapshot bucket is not a directory",
        ));
    }
    let mut index = existing_index.unwrap_or_else(|| SnapshotIndex::new(registered_path.clone()));
    index.workspace_path = registered_path.clone();
    let owner_backfilled = if index.owner_uid.is_none() {
        use std::os::unix::fs::MetadataExt;
        let meta = tokio::fs::metadata(&registered_path)
            .await
            .with_context(|| {
                format!(
                    "failed to inspect owner UID for adopted workspace {:?}",
                    registered_path
                )
            })?;
        index.owner_uid = Some(meta.uid());
        true
    } else {
        false
    };
    // Recovery is transactional: scan and persist before publishing registration.
    // A failed scan must not turn existing storage into an empty successful init.
    let reconciled = index_store::reconcile_from_fs(&btrfs_snap_dir, &mut index).await?;
    if reconciled || owner_backfilled {
        index_store::save(&snap_dir, &index)
            .await
            .context("persist reconciled index and owner_uid before workspace re-adoption")?;
    }
    // Re-adoption must honor any pre-existing per-ws policy.toml; shared
    // fail-safe helper means missing→inherit, on read error→auto_cleanup=false
    // + policy_failsafe=true (won't delete protected snapshots before next
    // reload, PATCH refused until reload/reset). See [[ws-failsafe]].
    let (policy, failsafe) = load_workspace_policy_with_failsafe(&snap_dir, ws_id, "re-adoption");
    state.register_workspace_with_policy(
        ws_id.to_string(),
        registered_path,
        index,
        policy,
        failsafe,
    )?;
    if let Err(e) = state.save_manifest().await {
        warn!("save_manifest failed after subvol re-adoption: {:#}", e);
    }
    Ok(Response::InitOk {
        ws_id: ws_id.to_string(),
    })
}

pub(crate) fn map_orphan_error(result: anyhow::Result<Response>) -> anyhow::Result<Response> {
    match result {
        Err(err) => {
            if let Some(denied) =
                err.downcast_ref::<ws_ckpt_common::backend::InitPermissionDenied>()
            {
                return Ok(error_resp(
                    ErrorCode::PermissionDenied,
                    format!("permission denied: {denied}"),
                ));
            }
            Err(err)
        }
        ok => ok,
    }
}

// Resolve the parent only: an interrupted init may have removed the final
// directory or left a dangling workspace symlink.
pub(crate) async fn orphan_workspace_path(
    workspace: &str,
    peer_uid: Option<u32>,
) -> anyhow::Result<Option<std::path::PathBuf>> {
    let trimmed = strip_trailing_slashes(workspace);
    if let Some(uid) = peer_uid {
        crate::backends::btrfs_common::authorize_unregistered_path(trimmed, uid)
            .map_err(ws_ckpt_common::backend::InitPermissionDenied)?;
    }
    let original = match normalize_registration_path(std::path::Path::new(trimmed)) {
        Ok(path) => path,
        Err(error)
            if error
                .downcast_ref::<std::io::Error>()
                .is_some_and(|e| e.kind() == std::io::ErrorKind::NotFound) =>
        {
            return Ok(None)
        }
        Err(error) => return Err(error),
    };
    if original == std::path::Path::new("/") {
        return Ok(tokio::fs::symlink_metadata("/.pre-init-bak")
            .await
            .ok()
            .map(|_| original));
    }
    let original_str = original
        .to_str()
        .context("workspace path is not valid UTF-8")?;
    Ok(
        crate::backends::btrfs_common::inspect_orphan_backup_entry(original_str, peer_uid)
            .await?
            .map(|_| original),
    )
}

// A truncated path hash is not proof of ownership. Candidates block automatic
// recovery, but are never deleted or copied over the complete original backup.
async fn orphan_storage_paths(
    state: &Arc<DaemonState>,
    original: &str,
) -> anyhow::Result<Vec<String>> {
    let base = generate_ws_id_base(original);
    let mut paths = Vec::new();
    let mut entries = match tokio::fs::read_dir(state.backend.data_root()).await {
        Ok(entries) => entries,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(paths),
        Err(e) => return Err(e.into()),
    };
    while let Some(entry) = entries.next_entry().await? {
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if name == base
            || name
                .strip_prefix(&format!("{base}-"))
                .is_some_and(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
        {
            paths.push(entry.path().display().to_string());
        }
    }
    paths.sort();
    Ok(paths)
}

// ── init ──

pub(crate) fn validate_init_workspace(workspace: &str) -> Option<Response> {
    if workspace.trim().is_empty() {
        return Some(error_resp(
            ErrorCode::InvalidPath,
            "workspace path is empty",
        ));
    }
    if !std::path::Path::new(workspace).is_absolute() {
        return Some(error_resp(
            ErrorCode::InvalidPath,
            "init requires an absolute workspace path",
        ));
    }
    None
}

/// Verified target identity captured during pre-dispatch authorization for
/// non-root unregistered `init` / auto-init requests.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct AuthorizedInitTarget {
    pub(crate) peer_uid: u32,
    pub(crate) canonical_path: PathBuf,
    pub(crate) target_dev: u64,
    pub(crate) target_ino: u64,
    pub(crate) parent_dev: Option<u64>,
    pub(crate) parent_ino: Option<u64>,
}

/// Authorization binding carried from `dispatcher` into `workspace_mgr::init_authorized`
/// so a post-check symlink or directory swap cannot redirect initialization.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum InitAuthorization {
    Pinned(AuthorizedInitTarget),
    NonRootUnseen { peer_uid: u32 },
}

impl InitAuthorization {
    pub(crate) fn peer_uid(&self) -> u32 {
        match self {
            Self::Pinned(target) => target.peer_uid,
            Self::NonRootUnseen { peer_uid } => *peer_uid,
        }
    }

    pub(crate) fn verify_target(&self, raw_workspace: &str) -> Result<(), String> {
        use std::os::unix::fs::MetadataExt;
        let trimmed = strip_trailing_slashes(raw_workspace);
        let peer_uid = self.peer_uid();
        crate::backends::btrfs_common::authorize_unregistered_path(trimmed, peer_uid)?;
        let raw_path = Path::new(trimmed);
        let raw_meta = match std::fs::symlink_metadata(raw_path) {
            Ok(m) => m,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                return match self {
                    Self::NonRootUnseen { .. } => Ok(()),
                    Self::Pinned(_) => Err(format!(
                        "workspace path {raw_workspace:?} disappeared after authorization"
                    )),
                };
            }
            Err(e) => {
                return Err(format!(
                    "cannot inspect workspace path {raw_workspace:?}: {e}"
                ))
            }
        };
        if raw_meta.file_type().is_symlink() {
            return Err(format!(
                "non-root caller uid {} may not use symlink workspace path {raw_workspace:?}",
                self.peer_uid()
            ));
        }
        let canonical = std::fs::canonicalize(raw_path)
            .map_err(|e| format!("cannot canonicalize workspace path {raw_workspace:?}: {e}"))?;
        let canon_meta = std::fs::symlink_metadata(&canonical)
            .map_err(|e| format!("cannot inspect canonical workspace {canonical:?}: {e}"))?;
        let peer_uid = self.peer_uid();
        if canon_meta.file_type().is_symlink() || canon_meta.uid() != peer_uid {
            return Err(format!(
                "caller uid {peer_uid} does not own canonical workspace {canonical:?}"
            ));
        }
        if let Some(canon_parent) = canonical
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
        {
            let parent_meta = std::fs::symlink_metadata(canon_parent).map_err(|e| {
                format!("cannot inspect canonical parent directory of {canonical:?}: {e}")
            })?;
            if parent_meta.uid() != peer_uid {
                return Err(format!(
                    "caller uid {peer_uid} does not own canonical parent directory of {canonical:?}"
                ));
            }
            if let Self::Pinned(target) = self {
                if let (Some(exp_dev), Some(exp_ino)) = (target.parent_dev, target.parent_ino) {
                    if parent_meta.dev() != exp_dev || parent_meta.ino() != exp_ino {
                        return Err(format!(
                            "parent directory of {canonical:?} changed inode after authorization"
                        ));
                    }
                }
            }
        }
        if let Self::Pinned(target) = self {
            if canonical != target.canonical_path
                || canon_meta.dev() != target.target_dev
                || canon_meta.ino() != target.target_ino
            {
                return Err(format!(
                    "workspace {raw_workspace:?} changed identity after authorization"
                ));
            }
        }
        Ok(())
    }
}

pub async fn init(state: &Arc<DaemonState>, workspace: &str) -> anyhow::Result<Response> {
    init_authorized(state, workspace, None).await
}

pub(crate) async fn init_authorized(
    state: &Arc<DaemonState>,
    workspace: &str,
    authorized: Option<&InitAuthorization>,
) -> anyhow::Result<Response> {
    if let Some(error) = validate_init_workspace(workspace) {
        return Ok(error);
    }
    let workspace = strip_trailing_slashes(workspace);
    // Lock before resolving aliases or observing the rename-to-symlink gap.
    // Init is globally serialized; use stable path identities if
    // concurrent initialization of unrelated workspaces becomes necessary.
    let init_guard = state.init_lock.lock().await;
    crate::workspace_actions::check_path(state, std::path::Path::new(workspace))?;
    if let Some(existing) = state.resolve_workspace(workspace).await {
        if let Some(error) = state.detached_registration_error(&existing).await {
            return Ok(error);
        }
        return Ok(error_resp(
            ErrorCode::AlreadyInitialized,
            format!("workspace is already registered: {workspace}"),
        ));
    }
    if let Some(auth) = authorized {
        if let Err(reason) = auth.verify_target(workspace) {
            return Ok(error_resp(
                ErrorCode::PermissionDenied,
                format!("permission denied: {reason}"),
            ));
        }
    }
    let init_peer_uid = authorized.map(InitAuthorization::peer_uid);
    let orphan = match orphan_workspace_path(workspace, init_peer_uid).await {
        Ok(path) => path,
        Err(e) => return map_orphan_error(Err(e)),
    };
    if let Some(original) = orphan {
        if state.registration_path_is_internal(&original)? || original == std::path::Path::new("/")
        {
            return Ok(error_resp(
                ErrorCode::InvalidPath,
                "cannot restore an orphan inside managed storage",
            ));
        }
        let original_str = original
            .to_str()
            .context("workspace path is not valid UTF-8")?;
        if state.get_by_path(&original).is_none() {
            let candidates = orphan_storage_paths(state, original_str).await?;
            let subvol = candidates
                .first()
                .map(std::path::PathBuf::from)
                .unwrap_or_else(|| {
                    state
                        .backend
                        .data_root()
                        .join(generate_ws_id_base(original_str))
                });
            if let Err(e) = crate::backends::btrfs_common::recover_orphan_backup(
                original_str,
                &subvol,
                init_peer_uid,
            )
            .await
            {
                return map_orphan_error(Err(e));
            }
        }
    }
    if let Ok(original) = normalize_registration_path(std::path::Path::new(workspace)) {
        crate::backends::btrfs_common::warn_about_retired_backups(&original.to_string_lossy())
            .await;
    }
    // 1. Canonicalize (resolves symlinks to real path)
    let abs_path = match tokio::fs::canonicalize(workspace).await {
        Ok(p) => p,
        Err(e) => {
            if e.kind() == std::io::ErrorKind::NotFound {
                // Resolution happens in the daemon's mount namespace, which in a
                // sidecar deployment shows only the volumes it shares with the
                // client — so a path the caller can see may still be absent here.
                return Ok(error_resp(
                    ErrorCode::InvalidPath,
                    format!(
                        "path does not exist in the daemon's mount namespace: {}. \
                         In a sidecar deployment the workspace must live on a volume \
                         shared with the daemon container.",
                        workspace
                    ),
                ));
            }
            // A different failure (symlink loop, permission, I/O) means the path
            // exists but cannot be resolved — report the real cause instead of
            // pointing at the sidecar shared-volume layout.
            return Ok(error_resp(
                ErrorCode::InvalidPath,
                format!("cannot resolve workspace path {}: {}", workspace, e),
            ));
        }
    };
    // Reject non-UTF-8: lossy survives in manifest and breaks fs ops after daemon restart.
    if abs_path.to_str().is_none() {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            format!("resolved path is not valid UTF-8: {}", abs_path.display()),
        ));
    }
    crate::workspace_actions::check_path(state, &abs_path)?;
    if abs_path.to_string_lossy() != workspace {
        info!(
            "workspace path resolved: {} -> {}",
            workspace,
            abs_path.display()
        );
    }

    // Refuse '/' as workspace: rsync would be self-referential and pull in
    // /proc, /sys, etc.; recover() would overwrite the root filesystem.
    if abs_path == std::path::Path::new("/") {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            "root '/' is not a supported workspace; use a specific subdirectory",
        ));
    }

    // 2. Pre-checks
    let meta = match tokio::fs::metadata(&abs_path).await {
        Ok(m) => m,
        Err(_) => {
            return Ok(error_resp(
                ErrorCode::InvalidPath,
                format!("cannot stat path: {}", abs_path.display()),
            ));
        }
    };
    if !meta.is_dir() {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            format!("not a directory: {}", abs_path.display()),
        ));
    }
    // BtrfsBase can use an auto-detected mount unrelated to config.mount_path.
    // Recognize only direct managed children; reject all other paths in storage.
    let canonical_data_root = tokio::fs::canonicalize(state.backend.data_root())
        .await
        .ok();
    if let Some(rest) = canonical_data_root
        .as_ref()
        .and_then(|root| abs_path.strip_prefix(root).ok())
    {
        let mut comps = rest.components();
        let single = match (comps.next(), comps.next()) {
            (Some(first), None) => Some(first.as_os_str().to_string_lossy().to_string()),
            _ => None,
        };
        if let Some(ws_id) = single {
            if state.get_by_wsid(&ws_id).is_some() {
                return Ok(error_resp(
                    ErrorCode::AlreadyInitialized,
                    format!("workspace is already registered: {workspace}"),
                ));
            }
            // Orphan subvol — re-adopt if its snapshot bucket exists
            // (created at init, proving it was a real workspace).
            if tokio::fs::metadata(state.backend.snapshots_root().join(&ws_id))
                .await
                .is_ok()
            {
                warn!(
                    "init target {} resolves to orphan subvolume {:?}; \
                     re-adopting (ws_id={})",
                    workspace, abs_path, ws_id
                );
                return adopt_existing_subvol(
                    state,
                    &ws_id,
                    normalize_registration_path(std::path::Path::new(workspace))?,
                )
                .await;
            }
        }
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            format!(
                "path is inside backend data root ({}): {}",
                state.backend.data_root().display(),
                abs_path.display()
            ),
        ));
    }
    if abs_path.starts_with(&state.mount_path) {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            format!(
                "path is inside mount_path ({}): {}",
                state.mount_path.display(),
                abs_path.display()
            ),
        ));
    }

    // Migrating this directory would make each child anchor's parent resolve
    // into backend storage, preventing the daemon from restoring its registry.
    if state.has_registered_descendant(&abs_path) {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            format!(
                "cannot initialize {}: directory contains a registered workspace",
                abs_path.display()
            ),
        ));
    }

    let abs_path_str = abs_path.to_string_lossy().to_string();

    // Every backend's init moves the original directory aside as a backup, and
    // rename(2) returns EBUSY for a directory that is itself a mount point. Any
    // filesystem qualifies (an in-place SkillFS over-mount is the common case).
    // Reject here so the operator gets an actionable message instead of the raw
    // "failed to rename original directory to backup: Device or resource busy".
    if crate::util::is_mounted(&abs_path_str).await? {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            format!(
                "workspace root is an active mount point: {}; initialize a \
                 subdirectory of the mount instead, or unmount it first and re-run",
                abs_path.display()
            ),
        ));
    }

    if let Some(resp) = crate::util::guard_cwd_occupants(&abs_path_str).await {
        return Ok(resp);
    }

    // Check rsync available
    let rsync_check = Command::new("which")
        .arg("rsync")
        .output()
        .await
        .context("failed to run 'which rsync'")?;
    if !rsync_check.status.success() {
        return Ok(error_resp(
            ErrorCode::InternalError,
            "rsync is not installed or not in PATH",
        ));
    }

    // 3. Generate and reserve a ws-id before migrating any user data. The
    // lifecycle lock closes the gap between checking every ownership source and
    // publishing the new registration.
    let (ws_id, _wsid_guard) = reserve_ws_id(state, &abs_path).await?;

    let abs_path_str = abs_path.to_string_lossy().to_string();

    if let Some(auth) = authorized {
        if let Err(reason) = auth.verify_target(&abs_path_str) {
            return Ok(error_resp(
                ErrorCode::PermissionDenied,
                format!("permission denied: {reason}"),
            ));
        }
    }

    let verified_target = match authorized {
        Some(InitAuthorization::Pinned(target)) => {
            use std::os::unix::fs::MetadataExt;
            let (parent_dev, parent_ino) = match (target.parent_dev, target.parent_ino) {
                (Some(dev), Some(ino)) => (Some(dev), Some(ino)),
                _ => target
                    .canonical_path
                    .parent()
                    .filter(|p| !p.as_os_str().is_empty())
                    .and_then(|p| std::fs::symlink_metadata(p).ok())
                    .map(|m| (Some(m.dev()), Some(m.ino())))
                    .unwrap_or((None, None)),
            };
            Some(ws_ckpt_common::backend::VerifiedInitTarget {
                peer_uid: target.peer_uid,
                canonical_path: target.canonical_path.clone(),
                target_dev: target.target_dev,
                target_ino: target.target_ino,
                parent_dev,
                parent_ino,
            })
        }
        Some(InitAuthorization::NonRootUnseen { peer_uid }) => {
            use std::os::unix::fs::MetadataExt;
            let canonical = std::fs::canonicalize(&abs_path).map_err(|e| {
                ws_ckpt_common::backend::InitPermissionDenied(format!(
                    "cannot canonicalize workspace {}: {e}",
                    abs_path.display()
                ))
            })?;
            let meta = std::fs::symlink_metadata(&canonical).map_err(|e| {
                ws_ckpt_common::backend::InitPermissionDenied(format!(
                    "cannot inspect workspace {}: {e}",
                    canonical.display()
                ))
            })?;
            let (parent_dev, parent_ino) = canonical
                .parent()
                .filter(|p| !p.as_os_str().is_empty())
                .and_then(|p| std::fs::symlink_metadata(p).ok())
                .map(|m| (Some(m.dev()), Some(m.ino())))
                .unwrap_or((None, None));
            Some(ws_ckpt_common::backend::VerifiedInitTarget {
                peer_uid: *peer_uid,
                canonical_path: canonical,
                target_dev: meta.dev(),
                target_ino: meta.ino(),
                parent_dev,
                parent_ino,
            })
        }
        None => None,
    };

    // Steps 4-11 via backend, with cleanup handled internally
    if let Err(e) = state
        .backend
        .init_workspace_verified(&abs_path_str, &ws_id, verified_target.as_ref())
        .await
    {
        if let Some(denied) = e.downcast_ref::<ws_ckpt_common::backend::InitPermissionDenied>() {
            return Ok(error_resp(ErrorCode::PermissionDenied, denied.to_string()));
        }
        error!("init failed: {:#}", e);
        return Err(e);
    }

    // 12. Create and save index
    let snap_dir = state.index_dir(&ws_id);
    tokio::fs::create_dir_all(&snap_dir)
        .await
        .context("Failed to create index dir")?;
    // Check for existing snapshot subvolumes before creating empty index
    // Note: rebuild_from_fs scans the btrfs snapshot directory (backend snapshots_root),
    //       not the index directory
    let snapshots_ws_dir = state.backend.snapshots_root().join(&ws_id);
    let mut index = if tokio::fs::try_exists(&snapshots_ws_dir).await? {
        index_store::rebuild_from_fs(&snapshots_ws_dir, abs_path.clone())
            .await
            .context("rebuild snapshot index during workspace initialization")?
    } else {
        SnapshotIndex::new(abs_path.clone())
    };
    if index.owner_uid.is_none() {
        use std::os::unix::fs::MetadataExt;
        index.owner_uid = std::fs::metadata(&abs_path).ok().map(|meta| meta.uid());
    }
    index_store::save(&snap_dir, &index).await?;

    // 12a. Pick up any pre-existing per-ws policy.toml before registering.
    // If `state.json` was lost but `policy.toml` survived, ws_id stays stable
    // (SHA256(path)), so default = "inherit global" here would silently
    // revert and let scheduler delete protected snapshots. Shared helper
    // handles missing→inherit / Err→fail-safe. See [[ws-failsafe]].
    let (policy, failsafe) = load_workspace_policy_with_failsafe(&snap_dir, &ws_id, "init");

    // 13. Register to state
    state.register_workspace_with_policy(
        ws_id.clone(),
        abs_path.clone(),
        index,
        policy,
        failsafe,
    )?;

    // 13a. Save manifest
    if let Err(e) = state.save_manifest().await {
        warn!("save_manifest failed after init: {:#}", e);
    }

    // Lifecycle window done (state + index_dir written). Watcher / warmup
    // below only read paths, so let a queued recover proceed.
    drop(_wsid_guard);
    drop(init_guard);

    // 13b. Start file watcher for write-lock detection
    match crate::fs_watcher::WorkspaceWatcher::start(&abs_path) {
        Ok(watcher) => {
            state.register_watcher(ws_id.clone(), watcher);
        }
        Err(e) => {
            warn!("Failed to start watcher for {}: {}", ws_id, e);
        }
    }

    // 13b. Warmup btrfs metadata cache for subsequent operations
    let subvol_path = state.backend.data_root().join(&ws_id);
    info!(
        "warming up btrfs metadata cache for workspace: {}",
        subvol_path.display()
    );
    crate::backends::btrfs_common::warmup_snapshot_metadata(&subvol_path).await;

    info!("workspace initialized: {}", ws_id);

    // 14. Return
    Ok(Response::InitOk { ws_id })
}

/// Reserve a fresh workspace ID for `workspace_path`.
///
/// The returned guard serializes competing reservations of the same ID until
/// the caller has published its storage, index and registration. IDs are never
/// reused: a suffix is chosen only when a previous lifecycle left any of the
/// four ownership sources behind.
async fn reserve_ws_id(
    state: &Arc<DaemonState>,
    workspace_path: &std::path::Path,
) -> anyhow::Result<(String, tokio::sync::OwnedMutexGuard<()>)> {
    let data_root = state.backend.data_root();
    let base_id = generate_ws_id_base(&workspace_path.to_string_lossy());
    let mut ws_id = base_id.clone();
    let mut suffix = 2u32;
    loop {
        // A hash collision with the guarded source must never re-lock its ID.
        if state.get_by_wsid(&ws_id).is_some() {
            ws_id = format!("{}-{}", base_id, suffix);
            suffix += 1;
            continue;
        }
        let guard = state.lock_wsid(&ws_id).await;
        let index_dir = state.index_dir(&ws_id);
        let occupied = state.mutation_reserved(&ws_id)
            || state.get_by_wsid(&ws_id).is_some()
            || data_root.join(&ws_id).try_exists()?
            || state.backend.snapshots_root().join(&ws_id).try_exists()?
            || state.state_dir.join("retired").join(&ws_id).try_exists()?
            || index_dir.try_exists()?
            || index_dir
                .with_file_name(format!("{}.unregistered", ws_id))
                .try_exists()?;
        if !occupied {
            return Ok((ws_id, guard));
        }
        drop(guard);
        ws_id = format!("{}-{}", base_id, suffix);
        suffix += 1;
    }
}

/// Create an independent workspace from `snapshot` of `workspace`.
///
/// Persist the initial checkpoint, index, origin and pending registration
/// before publishing the link. Once published, user writes must survive even
/// if the daemon exits before the manifest is committed.
pub async fn fork(
    state: &Arc<DaemonState>,
    workspace: &str,
    snapshot: &str,
    destination: &str,
) -> anyhow::Result<Response> {
    fork_as(
        state,
        workspace,
        snapshot,
        destination,
        Some(nix::unistd::Uid::effective().as_raw()),
    )
    .await
}

pub(crate) async fn fork_as(
    state: &Arc<DaemonState>,
    workspace: &str,
    snapshot: &str,
    destination: &str,
    uid: Option<u32>,
) -> anyhow::Result<Response> {
    if workspace.trim().is_empty() {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            "source workspace path is empty",
        ));
    }
    if destination.trim().is_empty() {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            "destination path is empty",
        ));
    }
    let destination = strip_trailing_slashes(destination);
    let destination_path = std::path::Path::new(destination);
    if !destination_path.is_absolute() {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            format!("destination must be an absolute path: {destination}"),
        ));
    }
    if destination_path.file_name().is_none() {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            format!("destination must name a new directory: {destination}"),
        ));
    }
    // The parent has to exist already: fork creates a workspace where the user
    // asked for it and never invents intermediate directories, which would
    // leave partial trees behind on a later failure.
    let parent = destination_path.parent().unwrap_or(destination_path);
    let parent = match tokio::fs::canonicalize(parent).await {
        Ok(parent) => parent,
        Err(error) => {
            return Ok(error_resp(
                ErrorCode::InvalidPath,
                format!(
                    "destination parent does not exist or cannot be resolved: {}: {}",
                    parent.display(),
                    error
                ),
            ))
        }
    };
    let destination_path = parent.join(destination_path.file_name().unwrap_or_default());
    let Some(destination_utf8) = destination_path.to_str() else {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            "resolved destination is not valid UTF-8",
        ));
    };
    if destination_path == std::path::Path::new("/") {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            "destination must not be the root directory",
        ));
    }
    if state.registration_path_is_internal(&destination_path)?
        || destination_path.starts_with(&state.mount_path)
    {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            format!(
                "destination is inside managed storage: {}",
                destination_path.display()
            ),
        ));
    }
    match tokio::fs::symlink_metadata(&destination_path).await {
        Ok(_) => {
            return Ok(error_resp(
                ErrorCode::InvalidPath,
                format!("destination already exists: {}", destination_path.display()),
            ))
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(error) => {
            return Ok(error_resp(
                ErrorCode::InvalidPath,
                format!(
                    "cannot inspect destination {}: {}",
                    destination_path.display(),
                    error
                ),
            ))
        }
    }
    if state.get_by_path(&destination_path).is_some() {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            format!(
                "destination is already registered: {}",
                destination_path.display()
            ),
        ));
    }

    let _slot = state.fork_slots.acquire().await?;
    let init_guard = state.init_lock.lock().await;
    crate::workspace_actions::check_path(state, &destination_path)?;
    anyhow::ensure!(
        !state.has_registered_descendant(&destination_path),
        "destination contains another registration"
    );
    // The checks above are a fast path that runs without the global lock, so a
    // concurrent init or fork can publish this destination while we wait. A
    // fork that lost the race must stop here: continuing would create storage
    // and then fail on the symlink, and its rollback would delete the winner's
    // registration link.
    match tokio::fs::symlink_metadata(&destination_path).await {
        Ok(_) => {
            return Ok(error_resp(
                ErrorCode::InvalidPath,
                format!("destination already exists: {}", destination_path.display()),
            ))
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(error) => {
            return Ok(error_resp(
                ErrorCode::InvalidPath,
                format!(
                    "cannot inspect destination {}: {}",
                    destination_path.display(),
                    error
                ),
            ))
        }
    }
    if state.get_by_path(&destination_path).is_some() {
        return Ok(error_resp(
            ErrorCode::InvalidPath,
            format!(
                "destination is already registered: {}",
                destination_path.display()
            ),
        ));
    }
    let source = match state.resolve_workspace(workspace).await {
        Some(source) => source,
        None => {
            return Ok(error_resp(
                ErrorCode::WorkspaceNotFound,
                format!("workspace not found: {workspace}"),
            ))
        }
    };
    if let Some(response) = state.detached_registration_error(&source).await {
        return Ok(response);
    }
    // Hold the source's mutation guard from snapshot resolution through the
    // backend clone. Releasing it earlier lets a concurrent delete or cleanup
    // remove the snapshot first, and a later checkpoint that reuses the ID
    // would make the fork copy different contents while reporting the same
    // source. The guard is released when this call returns.
    let Some((_source_ws_id, _source_guard)) =
        state.lock_workspace_mutation_if_current(&source).await
    else {
        return Ok(error_resp(
            ErrorCode::WorkspaceNotFound,
            format!("workspace not found: {workspace}"),
        ));
    };
    let (source_ws_id, source_snapshot_id, owner_uid) = {
        let source = source.read().await;
        let (id, meta) = match source.index.resolve_by_prefix(snapshot) {
            Ok(resolved) => resolved,
            Err(ws_ckpt_common::ResolveError::NotFound) => {
                return Ok(error_resp(
                    ErrorCode::SnapshotNotFound,
                    format!("snapshot not found in {}: {snapshot}", source.ws_id),
                ))
            }
            Err(ws_ckpt_common::ResolveError::Ambiguous(count)) => {
                return Ok(error_resp(
                    ErrorCode::InvalidPath,
                    format!("snapshot reference '{snapshot}' is ambiguous ({count} matches)"),
                ))
            }
            Err(ws_ckpt_common::ResolveError::Unsafe(message)) => {
                return Ok(error_resp(ErrorCode::InvalidPath, message))
            }
        };
        if meta.missing {
            return Ok(error_resp(
                ErrorCode::SnapshotNotFound,
                format!("snapshot {id} is missing from storage"),
            ));
        }
        (source.ws_id.clone(), id.clone(), source.index.owner_uid)
    };

    let data_root = state.backend.data_root().to_path_buf();
    let uid = uid.context("missing fork caller credentials")?;
    // Recheck the registration under its mutation lock after dispatch.
    if uid != 0 && owner_uid != Some(uid) {
        return Ok(error_resp(
            ErrorCode::PermissionDenied,
            "permission denied for fork source",
        ));
    }
    let pinned = crate::backends::btrfs_common::PinnedParent::open_for_workspace(
        destination_path
            .to_str()
            .context("destination is not valid UTF-8")?,
    )?;
    crate::workspace_actions::authorize(uid, &parent).await?;
    crate::workspace_actions::authorize(uid, &data_root.join(&source_ws_id)).await?;
    let source_snapshot_uuid = state
        .backend
        .snapshot_uuid(&source_ws_id, &source_snapshot_id)
        .context("identify fork source snapshot")?;
    let (ws_id, _wsid_guard) = reserve_ws_id(state, &destination_path).await?;
    let subvol_path = data_root.join(&ws_id);
    let snapshot_dir = state.backend.snapshots_root().join(&ws_id);
    let index_dir = state.index_dir(&ws_id);
    let snapshot_file = snapshot_dir.join(FORK_INITIAL_SNAPSHOT_ID);

    // Nothing links to the forked data yet, so a failure here may delete all of
    // it: no other process can have written through a destination that does not
    // exist. Preparing before publishing is what makes that rollback safe.
    let rollback_unpublished = |subvol: std::path::PathBuf,
                                snapshot: std::path::PathBuf,
                                index_dir: std::path::PathBuf| async move {
        let _ = crate::backends::btrfs_common::delete_subvolume(&snapshot).await;
        if let Some(parent) = snapshot.parent() {
            let _ = tokio::fs::remove_dir(parent).await;
        }
        let _ = crate::backends::btrfs_common::delete_subvolume(&subvol).await;
        let _ = tokio::fs::remove_dir_all(&index_dir).await;
    };

    tokio::fs::create_dir_all(&index_dir)
        .await
        .context("failed to create index directory")?;
    let storage = async {
        state
            .backend
            .fork(&source_ws_id, &source_snapshot_id, &ws_id)
            .await
            .with_context(|| {
                format!("failed to fork workspace {source_ws_id} at snapshot {source_snapshot_id}")
            })?;
        tokio::fs::create_dir_all(&snapshot_dir)
            .await
            .context("failed to create snapshot directory")?;
        state
            .backend
            .create_snapshot(&ws_id, FORK_INITIAL_SNAPSHOT_ID)
            .await
            .context("failed to create the initial checkpoint")?;
        let initial_snapshot_uuid = state
            .backend
            .snapshot_uuid(&ws_id, FORK_INITIAL_SNAPSHOT_ID)
            .context("identify fork initial checkpoint")?;
        let origin = ForkOrigin {
            source_ws_id: source_ws_id.clone(),
            source_snapshot_id: source_snapshot_id.clone(),
            source_snapshot_uuid: Some(source_snapshot_uuid),
            initial_snapshot_uuid: Some(initial_snapshot_uuid),
            created_at: chrono::Utc::now(),
            reconnected_from: None,
        };
        write_fork_origin(&index_dir, &origin)
            .await
            .context("failed to persist fork provenance")
    };
    let metadata = async {
        let mut index = SnapshotIndex::new(destination_path.clone());
        // The workspace keeps its source owner even if root publishes the fork.
        index.owner_uid = owner_uid;
        index.snapshots.insert(
            FORK_INITIAL_SNAPSHOT_ID.to_string(),
            SnapshotMeta {
                message: Some(format!(
                    "forked from {source_ws_id} at {source_snapshot_id}"
                )),
                metadata: None,
                // The fork point is the only link back to the source; pinning
                // keeps automatic retention from deleting the baseline.
                pinned: true,
                created_at: chrono::Utc::now(),
                missing: false,
                parent_id: None,
                child_ids: vec![LIVE_CHILD.to_string()],
            },
        );
        index.head = Some(FORK_INITIAL_SNAPSHOT_ID.to_string());
        // These writes have distinct destinations. Wait for every writer, even
        // on failure, so rollback cannot race a detached blocking write.
        let (saved, pending) = tokio::join!(
            index_store::save_durable(&index_dir, &index),
            fork_recovery::prepare(state, &ws_id, &destination_path),
        );
        saved?;
        pending.context("failed to persist pending fork registration")?;
        Ok::<SnapshotIndex, anyhow::Error>(index)
    };
    // One fork at a time holds the source mutation guard. Independent I/O
    // inside that critical section can overlap without relaxing admission.
    let (prepared, recorded) = tokio::join!(storage, metadata);
    let index = match prepared.and(recorded) {
        Ok(index) => index,
        Err(error) => {
            rollback_unpublished(
                subvol_path.clone(),
                snapshot_file.clone(),
                index_dir.clone(),
            )
            .await;
            return Err(error);
        }
    };

    // Publish last. The symlink is the exclusive claim on the destination, and
    // the workspace is already complete when it appears, so a reader that
    // resolves it never sees a half-prepared fork. Publishing first would let
    // another process write into the subvolume before the initial checkpoint
    // existed, and a failed checkpoint would then delete those writes with the
    // link.
    if let Err(error) = pinned
        .verify_parent_path_unchanged()
        .and_then(|()| pinned.symlink_original_to_subvol(&subvol_path))
    {
        rollback_unpublished(
            subvol_path.clone(),
            snapshot_file.clone(),
            index_dir.clone(),
        )
        .await;
        return Err(error).context(format!(
            "failed to publish workspace link {}",
            destination_path.display()
        ));
    }

    // The destination resolves from here on, so nothing below may delete it or
    // the subvolume: anything reachable is the operator's data now.
    let pending = |error: anyhow::Error| {
        error_resp(
            ErrorCode::InternalError,
            format!(
                "fork {ws_id} was published at {destination_path:?} but registration is pending: \
                 {error:#}. Keep the link and data at {subvol_path:?} intact. Resolve the error, \
                 restart the daemon and check 'ws-ckpt status -w {ws_id}' before retrying."
            ),
        )
    };
    if let Err(error) = pinned
        .verify_parent_path_unchanged()
        .and_then(|()| pinned.verify_original_symlink(&subvol_path))
    {
        return Ok(pending(error));
    }
    if let Err(error) = state.register_workspace_with_policy(
        ws_id.clone(),
        destination_path.clone(),
        index,
        WorkspacePolicy::default(),
        false,
    ) {
        return Ok(pending(error));
    }

    match crate::fs_watcher::WorkspaceWatcher::start(&destination_path) {
        Ok(watcher) => state.register_watcher(ws_id.clone(), watcher),
        Err(error) => warn!("Failed to start watcher for {}: {}", ws_id, error),
    }

    // The destination guard still excludes removal, and save_manifest
    // serializes durable snapshots. A second fork can now prepare its
    // subvolumes while the first waits for the directory sync.
    drop(_source_guard);
    drop(init_guard);
    let (link, manifest) = tokio::join!(
        index_store::sync_parent(&destination_path),
        state.save_manifest()
    );
    if let Err(error) = link {
        return Ok(pending(
            error.context("could not sync the destination directory"),
        ));
    }
    if let Err(error) = manifest {
        return Ok(pending(error.context("could not save the state manifest")));
    }
    fork_recovery::complete(&index_dir).await;
    drop(_wsid_guard);
    info!(
        "workspace forked: {} -> {} at {} (initial checkpoint {})",
        source_ws_id,
        ws_id,
        destination_path.display(),
        FORK_INITIAL_SNAPSHOT_ID
    );

    Ok(Response::ForkOk {
        ws_id,
        path: destination_utf8.to_owned(),
        source_ws_id,
        source_snapshot_id,
        initial_snapshot_id: FORK_INITIAL_SNAPSHOT_ID.to_string(),
        warnings: Vec::new(),
    })
}

/// Generate a ws-id from a workspace path. Pure logic, extracted for testability.
/// Returns the base ws-id (without collision suffix).
fn generate_ws_id_base(path: &str) -> String {
    let hash = hex::encode(&Sha256::digest(path.as_bytes())[..3]);
    format!("ws-{}", hash)
}

// ── delete ──

pub async fn delete_snapshot(
    state: &Arc<DaemonState>,
    workspace: &str,
    snapshot_id: &str,
    force: bool,
) -> anyhow::Result<Response> {
    // 1. Resolve workspace (by ID, absolute path, or relative path)
    let ws_lock = match state.resolve_workspace(workspace).await {
        Some(ws) => ws,
        None => {
            return Ok(error_resp(
                ErrorCode::WorkspaceNotFound,
                format!("workspace not found: {}", workspace),
            ));
        }
    };
    let Some((_ws_id, _mutation_guard)) = state.lock_workspace_mutation_if_current(&ws_lock).await
    else {
        return Ok(error_resp(
            ErrorCode::WorkspaceNotFound,
            format!("workspace not found: {}", workspace),
        ));
    };

    // 1a. Detached-registration guard: refuse before unlinking snapshots of a
    // subvolume the registered path no longer exposes to the user.
    if let Some(resp) = state.detached_registration_error(&ws_lock).await {
        return Ok(resp);
    }

    // 2. Write lock after the mutation mutex.
    let mut ws = ws_lock.write().await;

    // Never reinterpret a previously valid ID as a prefix after its removal.
    if !ws.index.snapshots.contains_key(snapshot_id) {
        return Ok(error_resp(
            ErrorCode::SnapshotNotFound,
            format!("snapshot not found: {snapshot_id}"),
        ));
    }
    let resolved_id = snapshot_id.to_string();

    // 3. Check pinned
    if let Some(meta) = ws.index.snapshots.get(&resolved_id) {
        if meta.pinned && !force {
            return Ok(error_resp(
                ErrorCode::ConfirmationRequired,
                "Snapshot is pinned, use --force to confirm deletion".to_string(),
            ));
        }
    }

    // Check disk as well: cleanup may have stopped before persisting a marker.
    let is_missing = !tokio::fs::try_exists(
        state
            .backend
            .snapshots_root()
            .join(&ws.ws_id)
            .join(&resolved_id),
    )
    .await
    .with_context(|| format!("inspect snapshot {resolved_id}"))?;
    if is_missing && ws.index.governed_evidence.contains_key(&resolved_id) {
        if let Some(meta) = ws.index.snapshots.get_mut(&resolved_id) {
            meta.missing = true;
        }
        index_store::save(&state.index_dir(&ws.ws_id), &ws.index).await?;
        return Ok(error_resp(
            ErrorCode::SnapshotNotFound,
            format!("snapshot subvolume is missing: {resolved_id}; guarded evidence retained"),
        ));
    }

    if !is_missing {
        state
            .backend
            .delete_snapshot(&ws.ws_id, &resolved_id)
            .await?;
    }

    // 5. Unlink from DAG, then remove from index + save
    ws.index.unlink_node(&resolved_id);
    ws.remove_snapshot(&resolved_id);
    ws.index.governed_evidence.remove(&resolved_id);
    ws.index.recovered_orphans.remove(&resolved_id);
    let snap_dir = state.index_dir(&ws.ws_id);
    tokio::fs::create_dir_all(&snap_dir)
        .await
        .with_context(|| format!("Failed to create index dir: {:?}", snap_dir))?;
    index_store::save(&snap_dir, &ws.index).await?;

    // 5a. Release write lock before save_manifest
    drop(ws);

    // 5b. Save manifest
    if let Err(e) = state.save_manifest().await {
        warn!("save_manifest failed after delete_snapshot: {:#}", e);
    }

    if is_missing {
        return Ok(error_resp(
            ErrorCode::SnapshotNotFound,
            format!("snapshot subvolume is missing: {resolved_id}; record removed"),
        ));
    }

    // 6. Return
    Ok(Response::DeleteOk {
        target: resolved_id,
    })
}

// ── recover ──

/// Remove the entire per-ws index dir (`index.json` + `policy.toml` + any
/// future siblings) recursively. NotFound is fine, other errors warn-only.
///
/// Called by `recover_workspace` after `unregister`: ws_id is SHA256(path),
/// so a future init at the same path would collide on the same dir and
/// inherit stale `index.json` *and* `policy.toml` — both would mislead
/// scheduler/PATCH about a workspace the user just tore down.
async fn wipe_index_dir(state: &Arc<DaemonState>, ws_id: &str) {
    let dir = state.index_dir(ws_id);
    match tokio::fs::remove_dir_all(&dir).await {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        Err(e) => warn!(
            "wipe index dir {:?} for ws {}: {:#} \
             (next init at this path may inherit stale metadata)",
            dir, ws_id, e
        ),
    }
}

pub async fn recover_workspace(
    state: &Arc<DaemonState>,
    workspace: &str,
    peer_uid: Option<u32>,
) -> anyhow::Result<Response> {
    map_orphan_error(recover_workspace_inner(state, workspace, None, peer_uid).await)
}

pub async fn recover_workspace_confirmed(
    state: &Arc<DaemonState>,
    preview: &ws_ckpt_common::RecoveryPreview,
    peer_uid: Option<u32>,
) -> anyhow::Result<Response> {
    let workspace = preview
        .ws_id
        .as_deref()
        .unwrap_or(&preview.registration_path);
    map_orphan_error(recover_workspace_inner(state, workspace, Some(preview), peer_uid).await)
}

async fn recover_workspace_inner(
    state: &Arc<DaemonState>,
    workspace: &str,
    expected: Option<&ws_ckpt_common::RecoveryPreview>,
    peer_uid: Option<u32>,
) -> anyhow::Result<Response> {
    let _init_guard = state.init_lock.lock().await;
    let expect_registered = expected.is_some_and(|preview| preview.ws_id.is_some());
    // 1. resolve workspace (by ID, path, or relative)
    let mut resolved = if expect_registered {
        state.get_by_wsid(workspace)
    } else {
        state.resolve_workspace(workspace).await
    };
    if resolved.is_none() && !expect_registered {
        if let Some(original) = orphan_workspace_path(workspace, peer_uid).await? {
            crate::workspace_actions::check_path(state, &original)?;
            // Parent aliases can hide a registered workspace from full-path
            // canonicalization, which follows the final managed symlink.
            resolved = state.get_by_path(&original);
            if resolved.is_none() {
                let original_str = original
                    .to_str()
                    .context("workspace path is not valid UTF-8")?;
                if state.registration_path_is_internal(&original)?
                    || original == std::path::Path::new("/")
                {
                    return Ok(error_resp(
                        ErrorCode::InvalidPath,
                        "cannot restore an orphan inside managed storage",
                    ));
                }
                if let Some(expected) = expected {
                    let current =
                        crate::recover_preview::orphan_preview(state, &original, peer_uid).await?;
                    if &current != expected {
                        return Ok(recovery_preview_changed());
                    }
                }
                let retained = orphan_storage_paths(state, original_str).await?;
                crate::backends::btrfs_common::restore_orphan_backup(original_str, peer_uid)
                    .await?;
                return Ok(Response::RecoverWithWarning {
                    workspace: original_str.to_string(),
                    warning: format!(
                        "\nRestored the pre-init backup. Potentially partial or newer storage remains at {:?}; \
                         snapshots under {:?} are also retained. Inspect these before removing them. You can run init again.",
                        retained, state.backend.snapshots_root()
                    ),
                });
            }
        }
    }
    let Some(ws_lock) = resolved else {
        return Ok(error_resp(
            ErrorCode::WorkspaceNotFound,
            format!("workspace not found: {}", workspace),
        ));
    };

    // Block every mutation of this workspace through unregister, index removal,
    // and manifest persistence.
    let Some((ws_id, _mutation_guard)) = state.lock_workspace_mutation_if_current(&ws_lock).await
    else {
        return Ok(error_resp(
            ErrorCode::WorkspaceNotFound,
            format!("workspace not found: {}", workspace),
        ));
    };
    if let Some(uid) = peer_uid {
        if crate::dispatcher::workspace_owner_uid(&ws_lock).await != Some(uid) {
            return Ok(error_resp(
                ErrorCode::PermissionDenied,
                format!(
                    "permission denied: caller uid {uid} is not authorized for workspace {workspace:?}"
                ),
            ));
        }
    }
    let ws = ws_lock.read().await;
    if let Some(expected) = expected {
        let current = crate::recover_preview::registered_preview(state, &ws).await?;
        if &current != expected {
            return Ok(recovery_preview_changed());
        }
    }
    let original_path = ws.path.to_string_lossy().to_string();
    drop(ws);

    // Intentionally no cwd guard: recover is a terminal "tear out" operation
    // gated by CLI ConfirmationRequired. The CLI prompt is the contract.

    let change =
        crate::lineage::stage(state, &ws_id, crate::lineage::MissingGrandparent::Detach).await?;

    // 3. call backend recover; the temp-snapshot paths it could not
    //    delete join the response as a cleanup warning.
    let result = state
        .backend
        .recover_workspace(&ws_id, &original_path)
        .await;
    if result.is_err() {
        change
            .finish(state)
            .await
            .context("backend recovery failed, provenance rollback pending")?;
    }
    let temp_leftovers = result?;

    // Keep the index and runtime registration until the manifest records the
    // removal. If that write fails, unregister can finish without recopying files.
    let unregister_error = state.persist_unregister_workspace(&ws_id).await.err();
    change.finish(state).await?;
    if unregister_error.is_none() {
        wipe_index_dir(state, &ws_id).await;
    }

    let backup = crate::backends::btrfs_common::backup_path_for(&original_path);
    let mut warnings: Vec<String> = Vec::new();
    if !temp_leftovers.is_empty() {
        let listed = temp_leftovers
            .iter()
            .map(|path| format!("- {}", escape_terminal_text(path)))
            .collect::<Vec<_>>()
            .join("\n");
        warnings.push(format!(
            "Workspace recovered, but the following internal temp snapshots could not \
             be deleted and may still occupy backend storage:\n{listed}\n\n\
             The workspace files were restored and these leftovers do not affect \
             usage; they are retried on the next bootstrap or diff"
        ));
    }
    match archive_recovered_backup(&backup).await {
        Ok(Some(archive)) => warnings.push(format!(
            "Pre-init backup archived at {:?}. Inspect it before removal.",
            archive
        )),
        Ok(None) => {}
        Err(error) => warnings.push(format!(
            "Workspace recovered, but pre-init backup {:?} could not be archived: {}. \
             Inspect and move this backup to another location before running init again",
            backup,
            escape_terminal_text(&format!("{error:#}"))
        )),
    }
    if let Some(error) = unregister_error {
        warnings.insert(0, format!(
            "Workspace files were restored to {:?}, but saving the registration removal failed: {}. \
             The workspace remains registered and its index was retained. Fix the state directory \
             write error, then run `ws-ckpt unregister -w {}` to finish.",
            original_path,
            escape_terminal_text(&format!("{error:#}")),
            escape_terminal_text(&ws_id),
        ));
        return Ok(error_resp(ErrorCode::InternalError, warnings.join("\n\n")));
    }
    Ok(if warnings.is_empty() {
        Response::RecoverOk {
            workspace: original_path,
        }
    } else {
        Response::RecoverWithWarning {
            workspace: original_path,
            warning: format!("\n{}", warnings.join("\n\n")),
        }
    })
}

fn recovery_preview_changed() -> Response {
    error_resp(
        ErrorCode::ConfirmationRequired,
        "workspace or snapshots changed since recovery preview; preview and confirm again",
    )
}

// Keep historical data outside the reserved orphan name so recover -> init
// does not mistake a completed recovery for an interrupted migration.
async fn archive_recovered_backup(backup: &str) -> anyhow::Result<Option<std::path::PathBuf>> {
    let backup = std::path::PathBuf::from(backup);
    tokio::task::spawn_blocking(move || {
        match std::fs::symlink_metadata(&backup) {
            Ok(_) => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e.into()),
        }
        // Repeated recoveries retain distinct backups; bound name allocation
        // and never replace even an empty directory or a dangling symlink.
        for suffix in 0..1000 {
            let archive = if suffix == 0 {
                std::path::PathBuf::from(format!("{}.recovered", backup.display()))
            } else {
                std::path::PathBuf::from(format!("{}.recovered-{}", backup.display(), suffix))
            };
            match nix::fcntl::renameat2(
                None,
                backup.as_path(),
                None,
                archive.as_path(),
                nix::fcntl::RenameFlags::RENAME_NOREPLACE,
            ) {
                Ok(()) => return Ok(Some(archive)),
                Err(nix::errno::Errno::EEXIST) => continue,
                Err(e) => return Err(e).context("failed to archive pre-init backup"),
            }
        }
        anyhow::bail!("all 1000 backup archive names are occupied")
    })
    .await
    .context("backup archive task failed")?
}

/// Remove stale registration only after proving that the live subvolume is absent.
/// Keep snapshots and pre-init backups available for manual data recovery.
pub async fn unregister_missing_workspace(
    state: &Arc<DaemonState>,
    workspace: &str,
) -> anyhow::Result<Response> {
    let init_guard = state.init_lock.clone().lock_owned().await;
    let Some(ws_lock) = state.resolve_workspace(workspace).await else {
        return Ok(error_resp(
            ErrorCode::WorkspaceNotFound,
            format!("workspace not found: {}", workspace),
        ));
    };
    let Some((ws_id, mutation_guard)) = state.lock_workspace_mutation_if_current(&ws_lock).await
    else {
        return Ok(error_resp(
            ErrorCode::WorkspaceNotFound,
            format!("workspace not found: {}", workspace),
        ));
    };
    let original = ws_lock.read().await.path.clone();
    let subvol = state.backend.data_root().join(&ws_id);
    match tokio::fs::symlink_metadata(&subvol).await {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        Err(e) => return Err(e).context("cannot verify that the live subvolume is missing"),
        Ok(_) => {
            return Ok(error_resp(
                ErrorCode::InvalidPath,
                format!(
                    "cannot unregister: live subvolume {:?} still exists; use recover",
                    subvol
                ),
            ))
        }
    }
    // Once we start moving the index, cancellation must not separate it from
    // the manifest commit or rollback. Otherwise the final flush can recreate
    // an active index without the archived policy. Keep both locks with the
    // operation, even if the connection awaiting it is aborted.
    let daemon = Arc::clone(state);
    let commit = state.pending_writes.track(async move {
        let _locks = (init_guard, mutation_guard);
        finish_unregister(&daemon, ws_id, original, subvol).await
    });
    tokio::spawn(commit)
        .await
        .context("unregister task failed")?
}

async fn finish_unregister(
    state: &DaemonState,
    ws_id: String,
    original: std::path::PathBuf,
    subvol: std::path::PathBuf,
) -> anyhow::Result<Response> {
    let index_dir = state.index_dir(&ws_id);
    // Preserve snapshot metadata outside the active index namespace.
    let retained_index = index_dir.with_file_name(format!("{}.unregistered", ws_id));
    let archive_index = index_dir.try_exists()?;
    if archive_index && retained_index.try_exists()? {
        anyhow::bail!(
            "retained index {:?} already exists; move it before unregistering",
            retained_index
        );
    }
    let change =
        crate::lineage::stage(state, &ws_id, crate::lineage::MissingGrandparent::Detach).await?;
    if archive_index {
        if let Err(error) = tokio::fs::rename(&index_dir, &retained_index).await {
            change.finish(state).await?;
            return Err(error.into());
        }
    }
    let persisted = async {
        if archive_index {
            // The archive must be durable before the manifest stops reserving
            // its active index; syncing state_dir alone does not sync indexes/.
            index_store::sync_parent(&index_dir).await?;
        }
        state.persist_unregister_workspace(&ws_id).await
    }
    .await;
    change.finish(state).await?;
    if let Err(error) = persisted {
        // save_state only returns errors before its atomic rename; runtime state
        // is unchanged, so restore the active index namespace for a safe retry.
        if archive_index {
            tokio::fs::rename(&retained_index, &index_dir).await.with_context(|| {
                format!("unregister persistence failed ({error:#}); also failed to restore archived index {:?} to {:?}", retained_index, index_dir)
            })?;
            index_store::sync_parent(&index_dir).await.with_context(|| {
                format!("unregister persistence failed ({error:#}); also failed to sync restored index {:?}", index_dir)
            })?;
        }
        return Err(error);
    }
    // Only remove our dangling link. Foreign files/directories remain untouched.
    if tokio::fs::read_link(&original)
        .await
        .is_ok_and(|target| target == subvol)
    {
        crate::workspace_actions::entry::unlink_owned(&original, &subvol).await.with_context(|| {
            format!("registration removed, but could not remove dangling symlink {:?}; remove it before reinitializing", original)
        })?;
    }

    let mut retained_paths = Vec::new();
    for path in [
        state.backend.snapshots_root().join(&ws_id),
        crate::backends::btrfs_common::backup_path_for(&original.to_string_lossy()).into(),
        retained_index,
    ] {
        match tokio::fs::symlink_metadata(&path).await {
            Ok(_) => retained_paths.push(path.display().to_string()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => {
                return Err(e).context("registration removed, but cannot inspect retained data")
            }
        }
    }
    Ok(Response::UnregisterOk {
        workspace: original.display().to_string(),
        retained_paths,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use ws_ckpt_common::backend::StorageBackend;
    use ws_ckpt_common::{CleanupRetention, DaemonConfig, ErrorCode, SnapshotIndex};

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

    // ── ws-id generation tests ──

    #[test]
    fn ws_id_format_is_workspace_dash_6hex() {
        let id = generate_ws_id_base("/home/user/project");
        assert!(id.starts_with("ws-"), "ws-id should start with 'ws-'");
        let hash_part = id.strip_prefix("ws-").unwrap();
        assert_eq!(
            hash_part.len(),
            6,
            "hash part should be 6 hex chars (3 bytes)"
        );
        assert!(
            hash_part.chars().all(|c| c.is_ascii_hexdigit()),
            "hash part should be valid hex"
        );
    }

    #[test]
    fn ws_id_same_path_produces_same_id() {
        let id1 = generate_ws_id_base("/home/user/project");
        let id2 = generate_ws_id_base("/home/user/project");
        assert_eq!(id1, id2);
    }

    #[test]
    fn ws_id_different_paths_produce_different_ids() {
        let id1 = generate_ws_id_base("/home/user/project-a");
        let id2 = generate_ws_id_base("/home/user/project-b");
        assert_ne!(id1, id2);
    }

    #[test]
    fn ws_id_hash_matches_sha256_first_3_bytes() {
        use sha2::{Digest, Sha256};
        let path = "/some/test/path";
        let expected_hash = hex::encode(&Sha256::digest(path.as_bytes())[..3]);
        let id = generate_ws_id_base(path);
        assert_eq!(id, format!("ws-{}", expected_hash));
    }

    #[test]
    fn ws_id_collision_suffix_format() {
        // Verify the collision suffix pattern ws-{hash}-2, -3, etc.
        // We can't easily test the filesystem-dependent loop, but we can verify the format
        let base = generate_ws_id_base("/some/path");
        let suffixed_2 = format!("{}-2", base);
        let suffixed_3 = format!("{}-3", base);
        assert!(suffixed_2.starts_with("ws-"));
        assert!(suffixed_2.ends_with("-2"));
        assert!(suffixed_3.ends_with("-3"));
    }

    // ── error_resp helper test ──

    #[test]
    fn error_resp_constructs_correct_response() {
        let resp = error_resp(ErrorCode::WorkspaceNotFound, "not found");
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::WorkspaceNotFound);
                assert_eq!(message, "not found");
            }
            _ => panic!("expected Error variant"),
        }
    }

    // ── ConfirmationRequired tests ──

    #[test]
    fn confirmation_required_delete_pinned_snapshot_response() {
        let resp = error_resp(
            ErrorCode::ConfirmationRequired,
            "Snapshot is pinned, use --force to confirm deletion",
        );
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::ConfirmationRequired);
                assert!(message.contains("pinned"));
                assert!(message.contains("--force"));
            }
            _ => panic!("expected ConfirmationRequired error"),
        }
    }

    // ── Integration tests that require root + btrfs ──

    // ── Non-ignored async tests (use tempdir, no btrfs needed) ──

    #[tokio::test]
    async fn init_nonexistent_path_returns_invalid_path() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let resp = init(&state, "/nonexistent/path/12345").await.unwrap();
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::InvalidPath),
            _ => panic!("expected InvalidPath error"),
        }
    }

    #[tokio::test]
    async fn dispatch_init_rejects_relative_path_before_bootstrap() {
        let tmpdir = tempfile::tempdir().unwrap();
        let state_dir = tmpdir.path().join("state");
        let backend = Arc::new(crate::backends::btrfs_base::BtrfsBaseBackend::new(
            tmpdir.path().join("btrfs-mount"),
            crate::backends::btrfs_base::BtrfsBaseScenario::InPlace,
        ));
        let data_root = backend.data_root().to_path_buf();
        let state = Arc::new(DaemonState::new(test_config(), backend, state_dir.clone()));

        for relative in ["ws-123abc", "../sibling", "./sibling"] {
            let resp = crate::dispatcher::dispatch(
                &state,
                ws_ckpt_common::Request::Init {
                    workspace: relative.to_string(),
                },
            )
            .await;
            match resp {
                Response::Error { code, message } => {
                    assert_eq!(code, ErrorCode::InvalidPath, "input {relative:?}");
                    assert!(
                        message.contains("absolute"),
                        "input {relative:?}: {message}"
                    );
                }
                other => panic!("expected InvalidPath error for {relative:?}, got {other:?}"),
            }
        }
        assert!(
            !state_dir.exists(),
            "relative init must not bootstrap daemon state"
        );
        assert!(
            !data_root.exists(),
            "relative init must not initialize backend storage"
        );
    }

    #[tokio::test]
    async fn init_symlink_loop_reports_resolution_error_not_shared_volume_hint() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        // A self-referential symlink exists on disk (so it passes any lstat-based
        // pre-check), but canonicalize cannot resolve it (ELOOP). The error must
        // report the real resolution failure, not the sidecar "path does not
        // exist in the daemon's mount namespace" hint, which would send users
        // looking at their shared-volume layout for a symlink problem.
        let tmpdir = tempfile::tempdir().unwrap();
        let loop_link = tmpdir.path().join("loop");
        tokio::fs::symlink("loop", &loop_link).await.unwrap();
        let resp = init(&state, &loop_link.to_string_lossy()).await.unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InvalidPath);
                assert!(
                    message.contains("cannot resolve"),
                    "expected a resolution error, got: {}",
                    message
                );
                assert!(
                    !message.contains("shared with the daemon container"),
                    "must not point at the sidecar shared-volume layout: {}",
                    message
                );
            }
            other => panic!("expected InvalidPath error, got {:?}", other),
        }
    }

    #[tokio::test]
    async fn init_empty_workspace_returns_invalid_path() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        for blank in ["", "   ", "\t"] {
            let resp = init(&state, blank).await.unwrap();
            match resp {
                Response::Error { code, message } => {
                    assert_eq!(code, ErrorCode::InvalidPath);
                    assert!(
                        message.contains("empty"),
                        "expected empty-path message, got: {}",
                        message
                    );
                }
                other => panic!(
                    "expected InvalidPath error for blank input, got {:?}",
                    other
                ),
            }
        }
    }

    #[tokio::test]
    async fn init_root_path_returns_invalid_path() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        // All of these canonicalize to "/" and must be rejected.
        for variant in ["/", "///", "/.", "/./"] {
            let resp = init(&state, variant).await.unwrap();
            match resp {
                Response::Error { code, message } => {
                    assert_eq!(code, ErrorCode::InvalidPath, "variant {:?}", variant);
                    assert!(
                        message.contains("root"),
                        "variant {:?}: expected root-rejection message, got: {}",
                        variant,
                        message
                    );
                }
                other => panic!(
                    "variant {:?}: expected InvalidPath error, got {:?}",
                    variant, other
                ),
            }
        }
    }

    #[test]
    fn strip_trailing_slashes_preserves_empty_and_root() {
        assert_eq!(strip_trailing_slashes(""), "");
        assert_eq!(strip_trailing_slashes("/"), "/");
        assert_eq!(strip_trailing_slashes("///"), "/");
        assert_eq!(strip_trailing_slashes("/foo/"), "/foo");
        assert_eq!(strip_trailing_slashes("/foo"), "/foo");
        assert_eq!(strip_trailing_slashes("foo/"), "foo");
    }

    #[tokio::test]
    async fn init_already_initialized_returns_already_initialized() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let data_root = state.backend.data_root().to_path_buf();
        let subvol = data_root.join("ws-exist");
        tokio::fs::create_dir_all(&subvol).await.unwrap();
        let tmpdir = tempfile::tempdir().unwrap();
        let ws_link = tmpdir.path().join("myws");
        tokio::fs::symlink(&subvol, &ws_link).await.unwrap();
        state
            .register_workspace(
                "ws-exist".to_string(),
                ws_link.clone(),
                SnapshotIndex::new(ws_link.clone()),
            )
            .unwrap();
        let resp = init(&state, &ws_link.to_string_lossy()).await.unwrap();
        assert!(tokio::fs::symlink_metadata(&ws_link)
            .await
            .unwrap()
            .file_type()
            .is_symlink());
        assert!(tokio::fs::metadata(&subvol).await.unwrap().is_dir());
        let _ = tokio::fs::remove_dir_all(&subvol).await;
        match resp {
            Response::Error {
                code: ErrorCode::AlreadyInitialized,
                message,
            } => assert!(message.contains("already registered"), "{message}"),
            other => panic!("expected AlreadyInitialized for registered workspace, got {other:?}"),
        }
        assert!(state.get_by_wsid("ws-exist").is_some());
    }

    #[tokio::test]
    async fn init_rejects_ancestor_before_migrating_a_registered_child() {
        let temp = tempfile::tempdir().unwrap();
        let outer = temp.path().join("project");
        let child = outer.join("nested/child");
        let alias = temp.path().join("alias");
        let backend = Arc::new(RecorderStubBackend {
            data_root_path: temp.path().join("data"),
            snapshots_root_path: temp.path().join("snapshots"),
            ..RecorderStubBackend::new()
        });
        let live = backend.data_root().join("ws-child");
        std::fs::create_dir_all(&live).unwrap();
        std::fs::create_dir_all(child.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink(&live, &child).unwrap();
        std::os::unix::fs::symlink(&outer, &alias).unwrap();
        let state_dir = temp.path().join("state");
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend.clone(),
            state_dir.clone(),
        ));
        state
            .register_workspace(
                "ws-child".into(),
                child.clone(),
                SnapshotIndex::new(child.clone()),
            )
            .unwrap();
        state.save_manifest().await.unwrap();
        let manifest = state_dir.join("state.json");
        let before = std::fs::read(&manifest).unwrap();

        for path in [&outer, &alias] {
            let resp = init(&state, path.to_str().unwrap()).await.unwrap();
            assert!(
                matches!(
                    resp,
                    Response::Error {
                        code: ErrorCode::InvalidPath,
                        ..
                    }
                ),
                "expected rejection before migration, got {resp:?}"
            );
        }
        assert_eq!(
            backend.init_calls.load(std::sync::atomic::Ordering::SeqCst),
            0
        );
        assert_eq!(std::fs::read(manifest).unwrap(), before);
        assert_eq!(std::fs::read_link(&child).unwrap(), live);

        // A shared filename prefix does not make one directory an ancestor.
        let sibling = temp.path().join("proj");
        std::fs::create_dir(&sibling).unwrap();
        assert!(matches!(
            init(&state, sibling.to_str().unwrap()).await.unwrap(),
            Response::InitOk { .. }
        ));
    }

    #[tokio::test]
    async fn init_skips_ws_id_reserved_only_by_registry() {
        let temp = tempfile::tempdir().unwrap();
        let workspace = temp.path().join("workspace");
        std::fs::create_dir(&workspace).unwrap();
        let backend = Arc::new(RecorderStubBackend {
            data_root_path: temp.path().join("mount/data"),
            snapshots_root_path: temp.path().join("mount/snapshots"),
            ..RecorderStubBackend::new()
        });
        let state = Arc::new(DaemonState::new(
            DaemonConfig {
                mount_path: temp.path().join("configured-mount"),
                ..test_config()
            },
            backend.clone(),
            temp.path().join("state"),
        ));
        let base_id = generate_ws_id_base(workspace.to_str().unwrap());
        let detached_owner = temp.path().join("detached-owner");
        state
            .register_workspace(
                base_id.clone(),
                detached_owner.clone(),
                SnapshotIndex::new(detached_owner.clone()),
            )
            .unwrap();

        let response = init(&state, workspace.to_str().unwrap()).await.unwrap();

        assert!(matches!(response, Response::InitOk { ws_id } if ws_id == format!("{base_id}-2")));
        let existing = state.get_by_wsid(&base_id).unwrap();
        assert_eq!(existing.read().await.path, detached_owner);
        assert_eq!(
            backend.init_calls.load(std::sync::atomic::Ordering::SeqCst),
            1
        );
    }

    #[tokio::test]
    async fn init_skips_ws_id_reserved_only_by_active_index() {
        let temp = tempfile::tempdir().unwrap();
        let workspace = temp.path().join("workspace");
        std::fs::create_dir(&workspace).unwrap();
        let backend = Arc::new(RecorderStubBackend {
            data_root_path: temp.path().join("mount/data"),
            snapshots_root_path: temp.path().join("mount/snapshots"),
            ..RecorderStubBackend::new()
        });
        let state = Arc::new(DaemonState::new(
            DaemonConfig {
                mount_path: temp.path().join("configured-mount"),
                ..test_config()
            },
            backend.clone(),
            temp.path().join("state"),
        ));
        let base_id = generate_ws_id_base(workspace.to_str().unwrap());
        let existing_index_dir = state.index_dir(&base_id);
        std::fs::create_dir_all(&existing_index_dir).unwrap();
        let existing_index = existing_index_dir.join(ws_ckpt_common::INDEX_FILE);
        std::fs::write(&existing_index, b"keep existing index").unwrap();

        let response = init(&state, workspace.to_str().unwrap()).await.unwrap();

        assert!(matches!(response, Response::InitOk { ws_id } if ws_id == format!("{base_id}-2")));
        assert_eq!(
            std::fs::read(&existing_index).unwrap(),
            b"keep existing index"
        );
        assert!(state.get_by_wsid(&base_id).is_none());
        assert_eq!(
            backend.init_calls.load(std::sync::atomic::Ordering::SeqCst),
            1
        );
    }

    #[tokio::test]
    async fn concurrent_checkpoint_waits_through_storage_migration() {
        use std::time::Duration;

        // Exercise both ordinary allocation and a pre-existing ID collision.
        for collision in [false, true] {
            let temp = tempfile::tempdir().unwrap();
            let workspace = temp.path().join("workspace");
            std::fs::create_dir(&workspace).unwrap();
            std::fs::write(workspace.join("payload"), b"keep me").unwrap();
            let alias = temp.path().join("alias");
            std::os::unix::fs::symlink(&workspace, &alias).unwrap();
            let backend = Arc::new(RecorderStubBackend {
                data_root_path: temp.path().join("mount/data"),
                snapshots_root_path: temp.path().join("mount/snapshots"),
                pause_migration: true,
                ..RecorderStubBackend::new()
            });
            let base_id = generate_ws_id_base(workspace.to_str().unwrap());
            if collision {
                std::fs::create_dir_all(backend.data_root().join(&base_id)).unwrap();
            }
            let expected_id = if collision {
                format!("{base_id}-2")
            } else {
                base_id.clone()
            };
            let config = DaemonConfig {
                mount_path: temp.path().join("configured-mount"),
                ..test_config()
            };
            let state = Arc::new(DaemonState::new(
                config,
                backend.clone(),
                temp.path().join("state"),
            ));
            let workspace_str = workspace.to_str().unwrap();
            let alias_str = alias.to_str().unwrap();
            let checkpoint_request = |path: &str, id: &str| ws_ckpt_common::Request::Checkpoint {
                workspace: path.to_string(),
                id: id.to_string(),
                message: None,
                metadata: None,
                pin: false,
            };
            let leader =
                crate::dispatcher::dispatch(&state, checkpoint_request(workspace_str, "leader"));
            tokio::pin!(leader);

            // Hold the first init after creating storage, before renaming.
            tokio::select! {
                response = &mut leader => panic!("init returned before migration: {response:?}"),
                permit = backend.init_progress.acquire() => permit.unwrap().forget(),
                _ = tokio::time::sleep(Duration::from_secs(5)) => panic!("init never reached storage"),
            }
            let follower =
                crate::dispatcher::dispatch(&state, checkpoint_request(workspace_str, "follower"));
            tokio::pin!(follower);
            assert!(
                tokio::time::timeout(Duration::from_millis(50), &mut follower)
                    .await
                    .is_err()
            );
            assert_eq!(
                backend.init_calls.load(std::sync::atomic::Ordering::SeqCst),
                1
            );

            backend.init_continue.add_permits(1);
            tokio::select! {
                response = &mut leader => panic!("init returned before symlink: {response:?}"),
                permit = backend.init_progress.acquire() => permit.unwrap().forget(),
                _ = tokio::time::sleep(Duration::from_secs(5)) => panic!("init never renamed workspace"),
            }
            assert!(!workspace.exists());
            // Both the original spelling and an alias must wait through the
            // missing-path window rather than reporting InvalidPath.
            let during_gap = crate::dispatcher::dispatch(
                &state,
                checkpoint_request(workspace_str, "during-gap"),
            );
            let via_alias =
                crate::dispatcher::dispatch(&state, checkpoint_request(alias_str, "via-alias"));
            tokio::pin!(during_gap, via_alias);
            assert!(
                tokio::time::timeout(Duration::from_millis(50), &mut during_gap)
                    .await
                    .is_err()
            );
            assert!(
                tokio::time::timeout(Duration::from_millis(50), &mut via_alias)
                    .await
                    .is_err()
            );
            backend.init_continue.add_permits(1);
            let responses = tokio::time::timeout(Duration::from_secs(5), async {
                tokio::join!(leader, follower, during_gap, via_alias)
            })
            .await
            .expect("concurrent init did not finish");
            for (response, expected_snapshot) in
                [responses.0, responses.1, responses.2, responses.3]
                    .into_iter()
                    .zip(["leader", "follower", "during-gap", "via-alias"])
            {
                assert!(
                    matches!(&response, Response::CheckpointOk { snapshot_id } if snapshot_id == expected_snapshot),
                    "{response:?}"
                );
                assert_eq!(
                    std::fs::read(
                        backend
                            .snapshots_root()
                            .join(&expected_id)
                            .join(expected_snapshot)
                            .join("payload")
                    )
                    .unwrap(),
                    b"keep me"
                );
            }
            let registered = state.get_by_wsid(&expected_id).unwrap();
            assert_eq!(registered.read().await.index.snapshots.len(), 4);
            assert_eq!(
                backend.init_calls.load(std::sync::atomic::Ordering::SeqCst),
                1
            );
            assert!(state.get_by_path(&workspace).is_some());
            assert_eq!(
                std::fs::read(workspace.join("payload")).unwrap(),
                b"keep me"
            );
            assert!(
                !std::path::Path::new(&crate::backends::btrfs_common::backup_path_for(
                    workspace_str
                ))
                .exists()
            );
            assert!(state.index_dir(&expected_id).join("index.json").is_file());
            assert!(!backend.data_root().join(format!("{base_id}-3")).exists());
        }
    }

    #[tokio::test]
    async fn init_registered_but_regular_dir_returns_detached_registration_error() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let tmpdir = tempfile::tempdir().unwrap();
        let path = tmpdir.path().to_string_lossy().to_string();
        let canon = tokio::fs::canonicalize(&path).await.unwrap();
        state
            .register_workspace(
                "ws-gone".to_string(),
                canon.clone(),
                SnapshotIndex::new(canon),
            )
            .unwrap();
        let resp = init(&state, &path).await.unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InternalError);
                assert!(
                    message.contains("no longer a workspace symlink"),
                    "detach cause missing: {message}"
                );
                assert!(
                    message.contains("ws-ckpt recover"),
                    "recovery hint missing: {message}"
                );
            }
            other => panic!(
                "expected detached registration error for registered workspace whose symlink was replaced, got {other:?}"
            ),
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn init_rejects_non_utf8_canonicalized_path() {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;

        let tmpdir = tempfile::tempdir().unwrap();
        // Real directory with a non-UTF-8 byte (\xFF) in its name.
        let raw_name = OsStr::from_bytes(b"non-utf8-\xFFdir");
        let raw_dir = tmpdir.path().join(raw_name);
        tokio::fs::create_dir(&raw_dir).await.unwrap();
        // ASCII symlink so the user-facing path is valid UTF-8 but resolves to
        // the non-UTF-8 directory after canonicalize.
        let link = tmpdir.path().join("ascii-link");
        tokio::fs::symlink(&raw_dir, &link).await.unwrap();

        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let resp = init(&state, &link.to_string_lossy()).await.unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InvalidPath);
                assert!(message.contains("not valid UTF-8"), "message: {}", message);
            }
            _ => panic!("expected InvalidPath error for non-UTF-8 canonicalized path"),
        }
    }

    #[tokio::test]
    async fn init_path_inside_mount_path_returns_invalid_path() {
        let mount_dir = tempfile::tempdir().unwrap();
        let inside_path = mount_dir.path().join("subdir");
        tokio::fs::create_dir_all(&inside_path).await.unwrap();
        let config = DaemonConfig {
            mount_path: tokio::fs::canonicalize(mount_dir.path()).await.unwrap(),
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
        };
        let state = Arc::new(DaemonState::new(config, test_backend(), test_state_dir()));
        let resp = init(&state, &inside_path.to_string_lossy()).await.unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InvalidPath);
                assert!(message.contains("inside mount_path"));
            }
            _ => panic!("expected InvalidPath error for path inside mount_path"),
        }
    }

    #[tokio::test]
    async fn init_canonical_into_registered_managed_subvol_is_rejected() {
        // User-facing path resolves (via bind mount / symlink chain) into
        // `mount_path/<ws_id>` for a workspace that's already registered.
        // Re-init must not migrate or replace the managed subvolume.
        let mount_dir = tempfile::tempdir().unwrap();
        let mount_path = tokio::fs::canonicalize(mount_dir.path()).await.unwrap();
        let ws_id = "ws-abc123";
        let subvol_path = mount_path.join(ws_id);
        tokio::fs::create_dir_all(&subvol_path).await.unwrap();

        let mut cfg = test_config();
        cfg.mount_path = mount_path.clone();
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            mount_path.clone(),
            mount_path.join("test.img"),
        ));
        let state = Arc::new(DaemonState::new(cfg, backend, test_state_dir()));
        let user_dir = tempfile::tempdir().unwrap();
        let user_path = user_dir.path().join("repo");
        std::os::unix::fs::symlink(&subvol_path, &user_path).unwrap();
        state
            .register_workspace(
                ws_id.to_string(),
                user_path.clone(),
                SnapshotIndex::new(user_path),
            )
            .unwrap();

        let resp = init(&state, &subvol_path.to_string_lossy()).await.unwrap();
        match resp {
            Response::Error {
                code: ErrorCode::AlreadyInitialized,
                message,
            } => assert!(message.contains("already registered"), "{message}"),
            other => panic!("expected AlreadyInitialized for managed subvolume, got {other:?}"),
        }
    }

    #[tokio::test]
    async fn init_btrfs_base_checks_data_root_outside_configured_mount() {
        let temp = tempfile::tempdir().unwrap();
        let backend = Arc::new(crate::backends::btrfs_base::BtrfsBaseBackend::new(
            temp.path().join("detected-mount"),
            crate::backends::btrfs_base::BtrfsBaseScenario::InPlace,
        ));
        let config = DaemonConfig {
            mount_path: temp.path().join("configured-mount"),
            ..test_config()
        };
        let state = Arc::new(DaemonState::new(
            config,
            backend.clone(),
            temp.path().join("state"),
        ));
        let subvol = backend.data_root().join("ws-existing");
        tokio::fs::create_dir_all(subvol.join("nested"))
            .await
            .unwrap();
        let workspace = temp.path().join("workspace");
        let alias = temp.path().join("alias");
        tokio::fs::symlink(&subvol, &workspace).await.unwrap();
        tokio::fs::symlink(&workspace, &alias).await.unwrap();
        state
            .register_workspace(
                "ws-existing".into(),
                workspace.clone(),
                SnapshotIndex::new(workspace.clone()),
            )
            .unwrap();
        for path in [&subvol, &alias] {
            let response = init(&state, path.to_str().unwrap()).await.unwrap();
            assert!(matches!(
                response,
                Response::Error {
                    code: ErrorCode::AlreadyInitialized,
                    ..
                }
            ));
            let resolved = state
                .resolve_workspace(path.to_str().unwrap())
                .await
                .unwrap();
            assert_eq!(resolved.read().await.ws_id, "ws-existing");
        }
        let snapshots = backend.snapshots_root().to_path_buf();
        tokio::fs::create_dir_all(&snapshots).await.unwrap();
        for path in [
            backend.data_root().to_path_buf(),
            subvol.join("nested"),
            snapshots,
        ] {
            assert!(state
                .resolve_workspace(path.to_str().unwrap())
                .await
                .is_none());
            let response = init(&state, path.to_str().unwrap()).await.unwrap();
            assert!(
                matches!(
                    response,
                    Response::Error {
                        code: ErrorCode::InvalidPath,
                        ..
                    }
                ),
                "{response:?}"
            );
        }
        // An exact registered spelling retargeted to another workspace must
        // still fail its own detach guard, never checkpoint the other one.
        let other = backend.data_root().join("ws-other");
        tokio::fs::create_dir(&other).await.unwrap();
        let other_link = temp.path().join("other-link");
        tokio::fs::symlink(&other, &other_link).await.unwrap();
        state
            .register_workspace(
                "ws-other".into(),
                other_link.clone(),
                SnapshotIndex::new(other_link),
            )
            .unwrap();
        tokio::fs::remove_file(&workspace).await.unwrap();
        tokio::fs::symlink(&other, &workspace).await.unwrap();
        let resolved = state
            .resolve_workspace(workspace.to_str().unwrap())
            .await
            .unwrap();
        assert_eq!(resolved.read().await.ws_id, "ws-existing");
        assert!(state.detached_registration_error(&resolved).await.is_some());
        tokio::fs::remove_file(&workspace).await.unwrap();
        tokio::fs::symlink(&subvol, &workspace).await.unwrap();
        // Internal storage alone cannot supply a user-facing recovery anchor.
        let orphan = backend.data_root().join("ws-orphan");
        tokio::fs::create_dir_all(&orphan).await.unwrap();
        tokio::fs::create_dir_all(backend.snapshots_root().join("ws-orphan"))
            .await
            .unwrap();
        assert!(matches!(
            init(&state, orphan.to_str().unwrap()).await.unwrap(),
            Response::Error {
                code: ErrorCode::InvalidPath,
                ..
            }
        ));
        let orphan_link = temp.path().join("orphan-link");
        tokio::fs::symlink(&orphan, &orphan_link).await.unwrap();
        assert!(
            matches!(init(&state, orphan_link.to_str().unwrap()).await.unwrap(), Response::InitOk { ws_id } if ws_id == "ws-orphan")
        );
        assert_eq!(
            state.get_by_wsid("ws-orphan").unwrap().read().await.path,
            orphan_link
        );
        assert_eq!(tokio::fs::read_link(&workspace).await.unwrap(), subvol);
    }

    #[tokio::test]
    async fn adoption_propagates_scan_errors_and_reconciles_nonempty_indexes() {
        let temp = tempfile::tempdir().unwrap();
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            temp.path().join("data"),
            temp.path().join("image"),
        ));
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend.clone(),
            temp.path().join("state"),
        ));
        let ws_id = "ws-abcdef";
        let live = backend.data_root().join(ws_id);
        std::fs::create_dir_all(&live).unwrap();
        let owner = temp.path().join("owner");
        std::os::unix::fs::symlink(&live, &owner).unwrap();
        let snapshots = backend.snapshots_root().join(ws_id);
        std::fs::create_dir_all(snapshots.join(ws_ckpt_common::LIVE_CHILD)).unwrap();
        let mut index = SnapshotIndex::new(owner.clone());
        index.snapshots.insert(
            "retained".into(),
            ws_ckpt_common::SnapshotMeta {
                message: Some("keep metadata".into()),
                metadata: None,
                pinned: true,
                created_at: chrono::Utc::now(),
                missing: false,
                parent_id: None,
                child_ids: vec![],
            },
        );
        index_store::save(&state.index_dir(ws_id), &index)
            .await
            .unwrap();
        assert!(adopt_existing_subvol(&state, ws_id, owner.clone())
            .await
            .is_err());
        assert!(state.all_workspaces().is_empty());
        let unchanged = index_store::load(&state.index_dir(ws_id)).await.unwrap();
        assert!(!unchanged.snapshots["retained"].missing);
        std::fs::remove_dir(snapshots.join(ws_ckpt_common::LIVE_CHILD)).unwrap();
        std::fs::create_dir(snapshots.join("orphan")).unwrap();
        assert!(matches!(
            adopt_existing_subvol(&state, ws_id, owner).await.unwrap(),
            Response::InitOk { .. }
        ));
        let restored = index_store::load(&state.index_dir(ws_id)).await.unwrap();
        assert!(restored.snapshots["retained"].missing);
        assert_eq!(
            restored.snapshots["retained"].message.as_deref(),
            Some("keep metadata")
        );
        assert!(restored.recovered_orphans.contains("orphan"));
        assert!(restored.snapshots["orphan"].pinned);
    }
    #[tokio::test]
    async fn adoption_refuses_publication_when_recovered_index_cannot_be_saved() {
        let temp = tempfile::tempdir().unwrap();
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            temp.path().join("data"),
            temp.path().join("image"),
        ));
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend.clone(),
            temp.path().join("state"),
        ));
        let ws_id = "ws-abcdef";
        let live = backend.data_root().join(ws_id);
        std::fs::create_dir_all(&live).unwrap();
        let owner = temp.path().join("owner");
        std::os::unix::fs::symlink(&live, &owner).unwrap();
        std::fs::create_dir_all(backend.snapshots_root().join(ws_id).join("orphan")).unwrap();
        // Block the index parent without relying on process privileges.
        std::fs::create_dir_all(&state.state_dir).unwrap();
        std::fs::write(state.state_dir.join("indexes"), b"block directory creation").unwrap();
        assert!(adopt_existing_subvol(&state, ws_id, owner).await.is_err());
        assert!(state.all_workspaces().is_empty());
        assert!(backend.snapshots_root().join(ws_id).join("orphan").is_dir());
    }

    #[tokio::test]
    async fn adoption_preserves_owner_and_rejects_nested_storage() {
        for base in [false, true] {
            let temp = tempfile::tempdir().unwrap();
            let backend: Arc<dyn StorageBackend> = if base {
                Arc::new(crate::backends::btrfs_base::BtrfsBaseBackend::new(
                    temp.path().join("detected"),
                    crate::backends::btrfs_base::BtrfsBaseScenario::InPlace,
                ))
            } else {
                Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
                    temp.path().join("storage"),
                    temp.path().join("image"),
                ))
            };
            let state = Arc::new(DaemonState::new(
                test_config(),
                backend.clone(),
                temp.path().join("state"),
            ));
            let live = backend.data_root().join("ws-owned");
            std::fs::create_dir_all(live.join("child")).unwrap();
            std::fs::create_dir_all(backend.snapshots_root().join("ws-owned")).unwrap();
            let owner = temp.path().join("repo");
            let alias = temp.path().join("alias");
            let nested = temp.path().join("nested");
            std::os::unix::fs::symlink(&live, &owner).unwrap();
            std::os::unix::fs::symlink(&owner, &alias).unwrap();
            std::os::unix::fs::symlink(live.join("child"), &nested).unwrap();
            index_store::save(
                &state.index_dir("ws-owned"),
                &SnapshotIndex::new(owner.clone()),
            )
            .await
            .unwrap();
            let response = init(&state, nested.to_str().unwrap()).await.unwrap();
            assert!(
                matches!(
                    response,
                    Response::Error {
                        code: ErrorCode::InvalidPath,
                        ..
                    }
                ),
                "{response:?}"
            );
            assert!(state.all_workspaces().is_empty());
            let response = init(&state, alias.to_str().unwrap()).await.unwrap();
            assert!(matches!(response, Response::InitOk { .. }), "{response:?}");
            let ws = state.get_by_wsid("ws-owned").unwrap();
            assert_eq!(ws.read().await.path, owner);
            assert_eq!(ws.read().await.index.workspace_path, owner);
            // Re-adoption from a direct internal path is safe only when its
            // persisted index proves a live, external registration anchor.
            state.unregister_workspace("ws-owned").await;
            assert!(matches!(
                init(&state, live.to_str().unwrap()).await.unwrap(),
                Response::InitOk { .. }
            ));
            assert_eq!(
                state.get_by_wsid("ws-owned").unwrap().read().await.path,
                owner
            );
            state.unregister_workspace("ws-owned").await;
            std::fs::remove_file(&owner).unwrap();
            std::fs::create_dir(&owner).unwrap();
            let response = init(&state, live.to_str().unwrap()).await.unwrap();
            assert!(
                matches!(
                    response,
                    Response::Error {
                        code: ErrorCode::InvalidPath,
                        ..
                    }
                ),
                "{response:?}"
            );
            assert!(state.all_workspaces().is_empty());
        }
    }

    #[tokio::test]
    async fn init_non_directory_returns_invalid_path() {
        let tmpdir = tempfile::tempdir().unwrap();
        let file_path = tmpdir.path().join("not-a-dir.txt");
        tokio::fs::write(&file_path, "hello").await.unwrap();
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let resp = init(&state, &file_path.to_string_lossy()).await.unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InvalidPath);
                assert!(message.contains("not a directory"));
            }
            _ => panic!("expected InvalidPath error for non-directory"),
        }
    }

    #[tokio::test]
    async fn delete_snapshot_unregistered_workspace_returns_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let tmpdir = tempfile::tempdir().unwrap();
        let path = tmpdir.path().to_string_lossy().to_string();
        let resp = delete_snapshot(&state, &path, "msg1-step0", false)
            .await
            .unwrap();
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error"),
        }
    }

    // ── Detached-registration guard: delete_snapshot ──

    /// Real registration topology: tempdir as backend data root,
    /// `<root>/ws-<id>` as the live-subvolume stand-in, workspace symlink at it.
    /// Returns (state, workspace symlink, tempdir to keep alive).
    fn live_topology(ws_id: &str) -> (Arc<DaemonState>, PathBuf, tempfile::TempDir) {
        let temp = tempfile::tempdir().unwrap();
        let backend: Arc<dyn StorageBackend> =
            Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
                temp.path().join("data"),
                temp.path().join("test.img"),
            ));
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend,
            temp.path().join("state"),
        ));
        let subvol = state.backend.data_root().join(ws_id);
        std::fs::create_dir_all(&subvol).unwrap();
        let ws_link = temp.path().join("ws-link");
        std::os::unix::fs::symlink(&subvol, &ws_link).unwrap();
        let mut index = SnapshotIndex::new(ws_link.clone());
        index.snapshots.insert(
            "snap-1".to_string(),
            ws_ckpt_common::SnapshotMeta {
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
            .register_workspace(ws_id.to_string(), ws_link.clone(), index)
            .unwrap();
        (state, ws_link, temp)
    }

    #[tokio::test]
    async fn delete_absent_subvolume_prunes_record_and_remains_not_found() {
        let (state, _, _temp) = live_topology("ws-del-absent");
        for _ in 0..2 {
            let response = delete_snapshot(&state, "ws-del-absent", "snap-1", false)
                .await
                .unwrap();
            assert!(matches!(
                response,
                Response::Error {
                    code: ErrorCode::SnapshotNotFound,
                    ..
                }
            ));
            let index = index_store::load(&state.index_dir("ws-del-absent"))
                .await
                .unwrap();
            assert!(index.snapshots.is_empty());
            assert!(matches!(
                crate::snapshot_mgr::list_snapshot_page(&state, Some("ws-del-absent"), 10, None, false, false).await.unwrap(),
                Response::ListPageOk { snapshots, next_cursor: None } if snapshots.is_empty()
            ));
        }
    }

    #[tokio::test]
    async fn delete_snapshot_healthy_registration_reaches_snapshot_resolution() {
        let (state, _ws_link, _temp) = live_topology("ws-del-live");
        // A healthy registration must get PAST the guard: the unknown snapshot
        // id fails at the later resolve-by-prefix stage, not the detach guard.
        let resp = delete_snapshot(&state, "ws-del-live", "no-such", false)
            .await
            .unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::SnapshotNotFound);
                assert!(message.contains("no-such"), "got: {message}");
            }
            other => panic!("expected SnapshotNotFound, got {other:?}"),
        }
    }

    #[tokio::test]
    async fn delete_snapshot_refuses_detached_registration() {
        let (state, ws_link, _temp) = live_topology("ws-del-gone");
        // Detach: replace the symlink with a plain directory (issue #3059 repro).
        std::fs::remove_file(&ws_link).unwrap();
        std::fs::create_dir(&ws_link).unwrap();

        // Addressing by registered path …
        let resp = delete_snapshot(&state, &ws_link.to_string_lossy(), "snap-1", false)
            .await
            .unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InternalError);
                assert!(message.contains("recover"), "hint missing: {message}");
                assert!(
                    message.contains("regular directory"),
                    "note missing: {message}"
                );
            }
            other => panic!("expected detach error, got {other:?}"),
        }
        // … and by ws_id: the guard checks the registered path either way.
        let resp = delete_snapshot(&state, "ws-del-gone", "snap-1", false)
            .await
            .unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InternalError);
                assert!(message.contains("recover"), "hint missing: {message}");
            }
            other => panic!("expected detach error, got {other:?}"),
        }
    }

    // ── Pure logic: ws-id edge cases ──

    #[test]
    fn ws_id_empty_path() {
        let id = generate_ws_id_base("");
        assert!(id.starts_with("ws-"));
        let hash_part = id.strip_prefix("ws-").unwrap();
        assert_eq!(hash_part.len(), 6);
    }

    #[test]
    fn ws_id_special_characters_in_path() {
        let id = generate_ws_id_base("/home/user/my project (2)/src");
        assert!(id.starts_with("ws-"));
        let hash_part = id.strip_prefix("ws-").unwrap();
        assert_eq!(hash_part.len(), 6);
        assert!(hash_part.chars().all(|c| c.is_ascii_hexdigit()));
    }

    #[test]
    fn ws_id_very_long_path() {
        let long_path = format!("/home/{}", "a".repeat(1000));
        let id = generate_ws_id_base(&long_path);
        assert!(id.starts_with("ws-"));
        let hash_part = id.strip_prefix("ws-").unwrap();
        assert_eq!(hash_part.len(), 6);
    }

    #[test]
    fn ws_id_unicode_path() {
        let id = generate_ws_id_base("/home/用户/项目");
        assert!(id.starts_with("ws-"));
        let hash_part = id.strip_prefix("ws-").unwrap();
        assert_eq!(hash_part.len(), 6);
        assert!(hash_part.chars().all(|c| c.is_ascii_hexdigit()));
    }

    #[tokio::test]
    async fn orphan_recovery_preserves_complete_backup_and_partial_storage() {
        for base_backend in [false, true] {
            let tmp = tempfile::tempdir().unwrap();
            let mount = tmp.path().join("mount");
            let backend: Arc<dyn StorageBackend> = if base_backend {
                Arc::new(crate::backends::btrfs_base::BtrfsBaseBackend::new(
                    mount.clone(),
                    crate::backends::btrfs_base::BtrfsBaseScenario::CrossDisk,
                ))
            } else {
                Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
                    mount.clone(),
                    tmp.path().join("image"),
                ))
            };
            let state = Arc::new(DaemonState::new(
                DaemonConfig {
                    mount_path: mount,
                    ..test_config()
                },
                backend,
                tmp.path().join("state"),
            ));
            let original = tmp.path().join("workspace");
            let original_str = original.to_str().unwrap();
            let backup = std::path::PathBuf::from(crate::backends::btrfs_common::backup_path_for(
                original_str,
            ));
            tokio::fs::create_dir(&backup).await.unwrap();
            tokio::fs::write(backup.join("complete"), b"complete original")
                .await
                .unwrap();
            // A suffix from a hash collision must not hide historical storage.
            let ws_id = format!("{}-2", generate_ws_id_base(original_str));
            let subvol = state.backend.data_root().join(&ws_id);
            tokio::fs::create_dir_all(&subvol).await.unwrap();
            tokio::fs::write(subvol.join("partial"), b"newer or incomplete")
                .await
                .unwrap();
            let snapshots = state.backend.snapshots_root().join(&ws_id);
            tokio::fs::create_dir_all(&snapshots).await.unwrap();
            tokio::fs::write(snapshots.join("snapshot"), b"keep")
                .await
                .unwrap();
            let error = init(&state, original_str).await.unwrap_err();
            assert!(error.to_string().contains("ws-ckpt recover"));
            // Public backend entry must reject before cleanup deletes old storage.
            assert!(state
                .backend
                .init_workspace(original_str, &ws_id)
                .await
                .is_err());
            assert!(subvol.join("partial").exists());
            let response = recover_workspace(&state, original_str, None).await.unwrap();
            match response {
                Response::RecoverWithWarning { warning, .. } => {
                    assert!(warning.contains(subvol.to_str().unwrap()))
                }
                other => panic!("expected recovery warning, got {:?}", other),
            }
            assert_eq!(
                tokio::fs::read(original.join("complete")).await.unwrap(),
                b"complete original"
            );
            assert_eq!(
                tokio::fs::read(subvol.join("partial")).await.unwrap(),
                b"newer or incomplete"
            );
            assert!(snapshots.join("snapshot").exists());
            assert!(!backup.exists());
        }
    }

    #[tokio::test]
    async fn init_restores_backup_before_canonicalizing_missing_workspace() {
        let tmp = tempfile::tempdir().unwrap();
        let original = tmp.path().join("workspace");
        let backup = tmp.path().join("workspace.pre-init-bak");
        tokio::fs::create_dir(&backup).await.unwrap();
        tokio::fs::write(backup.join("complete"), b"original")
            .await
            .unwrap();
        let backend = Arc::new(RecorderStubBackend::new());
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend,
            tmp.path().join("state"),
        ));
        let response = init(&state, original.to_str().unwrap()).await.unwrap();
        assert!(
            matches!(response, Response::InitOk { .. }),
            "{:?}",
            response
        );
        assert_eq!(
            tokio::fs::read(original.join("complete")).await.unwrap(),
            b"original"
        );
        assert!(!backup.exists());
    }

    #[tokio::test]
    async fn unregister_only_missing_storage_and_preserve_recovery_sources() {
        let tmp = tempfile::tempdir().unwrap();
        let mount = tmp.path().join("mount");
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            mount.clone(),
            tmp.path().join("image"),
        ));
        let state = Arc::new(DaemonState::new(
            DaemonConfig {
                mount_path: mount.clone(),
                ..test_config()
            },
            backend,
            tmp.path().join("state"),
        ));
        let original = tmp.path().join("workspace");
        let ws_id_owned = generate_ws_id_base(original.to_str().unwrap());
        let ws_id = ws_id_owned.as_str();
        let subvol = mount.join(ws_id);
        tokio::fs::create_dir_all(&subvol).await.unwrap();
        tokio::fs::symlink(&subvol, &original).await.unwrap();
        state
            .register_workspace(
                ws_id.to_string(),
                original.clone(),
                SnapshotIndex::new(original.clone()),
            )
            .unwrap();
        let index = state.index_dir(ws_id);
        tokio::fs::create_dir_all(&index).await.unwrap();
        tokio::fs::write(index.join("index.json"), b"metadata")
            .await
            .unwrap();
        let snapshots = state.backend.snapshots_root().join(ws_id);
        tokio::fs::create_dir_all(&snapshots).await.unwrap();
        tokio::fs::write(snapshots.join("keep"), b"snapshot")
            .await
            .unwrap();
        let response = unregister_missing_workspace(&state, ws_id).await.unwrap();
        assert!(matches!(
            response,
            Response::Error {
                code: ErrorCode::InvalidPath,
                ..
            }
        ));
        assert!(state.get_by_wsid(ws_id).is_some());
        tokio::fs::remove_dir(&subvol).await.unwrap();
        let error = recover_workspace(&state, ws_id, None).await.unwrap_err();
        assert!(format!("{error:#}").contains("ws-ckpt unregister"));
        assert!(
            tokio::fs::symlink_metadata(&original).await.is_ok(),
            "failed recover must preserve dangling symlink"
        );
        let response = unregister_missing_workspace(&state, ws_id).await.unwrap();
        assert!(matches!(response, Response::UnregisterOk { .. }));
        assert!(state.get_by_wsid(ws_id).is_none());
        assert!(tokio::fs::symlink_metadata(&original).await.is_err());
        assert!(!index.exists());
        assert_eq!(
            tokio::fs::read(
                index
                    .with_file_name(format!("{}.unregistered", ws_id))
                    .join("index.json")
            )
            .await
            .unwrap(),
            b"metadata"
        );
        assert_eq!(
            tokio::fs::read(snapshots.join("keep")).await.unwrap(),
            b"snapshot"
        );
        let manifest = tokio::fs::read_to_string(tmp.path().join("state/state.json"))
            .await
            .unwrap();
        assert!(!manifest.contains(ws_id));
        tokio::fs::create_dir(&original).await.unwrap();
        let reinit_backend = Arc::new(RecorderStubBackend {
            data_root_path: mount.clone(),
            snapshots_root_path: state.backend.snapshots_root().to_path_buf(),
            ..RecorderStubBackend::new()
        });
        let reinit_state = Arc::new(DaemonState::new(
            DaemonConfig {
                mount_path: mount,
                ..test_config()
            },
            reinit_backend,
            tmp.path().join("state"),
        ));
        let response = init(&reinit_state, original.to_str().unwrap())
            .await
            .unwrap();
        assert!(
            matches!(response, Response::InitOk { ws_id: new_id } if new_id == format!("{}-2", ws_id))
        );
        assert_eq!(
            tokio::fs::read(snapshots.join("keep")).await.unwrap(),
            b"snapshot"
        );
    }

    #[tokio::test]
    async fn unregister_manifest_failure_preserves_registration_and_allows_retry() {
        let tmp = tempfile::tempdir().unwrap();
        let original = tmp.path().join("workspace");
        let mount = tmp.path().join("mount");
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            mount.clone(),
            tmp.path().join("image"),
        ));
        let state_dir = tmp.path().join("state");
        let state = Arc::new(DaemonState::new(
            DaemonConfig {
                mount_path: mount.clone(),
                ..test_config()
            },
            backend,
            state_dir.clone(),
        ));
        let ws_id = "ws-retry";
        state
            .register_workspace(
                ws_id.to_string(),
                original.clone(),
                SnapshotIndex::new(original.clone()),
            )
            .unwrap();
        let registered = state.get_by_wsid(ws_id).unwrap();
        registered.write().await.policy_failsafe = true;
        tokio::fs::symlink(mount.join(ws_id), &original)
            .await
            .unwrap();
        let index_dir = state.index_dir(ws_id);
        tokio::fs::create_dir_all(&index_dir).await.unwrap();
        tokio::fs::write(index_dir.join("policy.toml"), b"auto_cleanup = false")
            .await
            .unwrap();
        state.save_manifest().await.unwrap();
        let manifest = tokio::fs::read(state_dir.join("state.json")).await.unwrap();
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(
            state_dir.join("state.json"),
        );
        assert!(unregister_missing_workspace(&state, ws_id).await.is_err());
        let still_registered = state.get_by_wsid(ws_id).unwrap();
        assert!(Arc::ptr_eq(&registered, &still_registered));
        assert!(still_registered.read().await.policy_failsafe);
        assert!(state.get_by_path(&original).is_some());
        assert_eq!(
            tokio::fs::read(state_dir.join("state.json")).await.unwrap(),
            manifest
        );
        assert!(index_dir.join("policy.toml").exists());
        assert!(!index_dir.with_file_name("ws-retry.unregistered").exists());
        assert!(tokio::fs::symlink_metadata(&original).await.is_ok());
        assert!(matches!(
            unregister_missing_workspace(&state, ws_id).await.unwrap(),
            Response::UnregisterOk { .. }
        ));
        assert!(state.get_by_wsid(ws_id).is_none());
        assert!(index_dir
            .with_file_name("ws-retry.unregistered")
            .join("policy.toml")
            .exists());
        assert!(!tokio::fs::read_to_string(state_dir.join("state.json"))
            .await
            .unwrap()
            .contains(ws_id));
    }

    #[tokio::test]
    async fn registered_recovery_archives_backup_and_allows_reinit_through_aliases() {
        for use_alias in [false, true] {
            let tmp = tempfile::tempdir().unwrap();
            let parent = tmp.path().join("parent");
            tokio::fs::create_dir(&parent).await.unwrap();
            let original = parent.join("workspace");
            let alias = tmp.path().join("alias");
            tokio::fs::symlink(&parent, &alias).await.unwrap();
            let backend = Arc::new(RecorderStubBackend {
                data_root_path: tmp.path().join("data"),
                snapshots_root_path: tmp.path().join("snapshots"),
                restore_live_directory: true,
                ..RecorderStubBackend::new()
            });
            let ws_id = generate_ws_id_base(original.to_str().unwrap());
            let live = backend.data_root().join(&ws_id);
            tokio::fs::create_dir_all(&live).await.unwrap();
            tokio::fs::write(live.join("payload"), b"new live data")
                .await
                .unwrap();
            tokio::fs::symlink(&live, &original).await.unwrap();
            let backup = crate::backends::btrfs_common::backup_path_for(original.to_str().unwrap());
            tokio::fs::create_dir(&backup).await.unwrap();
            tokio::fs::write(PathBuf::from(&backup).join("payload"), b"old backup")
                .await
                .unwrap();
            // Existing archives, including dangling links and empty directories,
            // must never be overwritten by a later successful recovery.
            let occupied = format!("{backup}.recovered");
            tokio::fs::symlink(tmp.path().join("missing"), &occupied)
                .await
                .unwrap();
            tokio::fs::create_dir(format!("{backup}.recovered-1"))
                .await
                .unwrap();
            let state = Arc::new(DaemonState::new(
                test_config(),
                backend.clone(),
                tmp.path().join("state"),
            ));
            state
                .register_workspace(
                    ws_id.clone(),
                    original.clone(),
                    SnapshotIndex::new(original.clone()),
                )
                .unwrap();
            let input = if use_alias {
                alias.join("workspace")
            } else {
                original.clone()
            };
            let response = recover_workspace(&state, input.to_str().unwrap(), None)
                .await
                .unwrap();
            let archive = format!("{backup}.recovered-2");
            assert!(
                matches!(response, Response::RecoverWithWarning { warning, .. } if warning.contains(&archive))
            );
            assert_eq!(
                backend.recover_call_count(),
                1,
                "aliases must use registered recovery"
            );
            assert!(state.get_by_wsid(&ws_id).is_none());
            assert_eq!(
                tokio::fs::read(original.join("payload")).await.unwrap(),
                b"new live data"
            );
            assert_eq!(
                tokio::fs::read(PathBuf::from(&archive).join("payload"))
                    .await
                    .unwrap(),
                b"old backup"
            );
            assert!(tokio::fs::read_link(&occupied).await.is_ok());
            assert!(!PathBuf::from(&backup).exists());
            assert!(matches!(
                init(&state, original.to_str().unwrap()).await.unwrap(),
                Response::InitOk { .. }
            ));
            assert_eq!(
                tokio::fs::read(original.join("payload")).await.unwrap(),
                b"new live data"
            );
        }
    }

    #[tokio::test]
    async fn unregister_reports_only_existing_recovery_material() {
        let tmp = tempfile::tempdir().unwrap();
        let original = tmp.path().join("workspace");
        let backend = Arc::new(RecorderStubBackend {
            data_root_path: tmp.path().join("data"),
            snapshots_root_path: tmp.path().join("snapshots"),
            ..RecorderStubBackend::new()
        });
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend,
            tmp.path().join("state"),
        ));
        let ws_id = "ws-no-index";
        state
            .register_workspace(
                ws_id.into(),
                original.clone(),
                SnapshotIndex::new(original.clone()),
            )
            .unwrap();
        let backup = crate::backends::btrfs_common::backup_path_for(original.to_str().unwrap());
        // A dangling backup link still occupies a retained filesystem entry.
        tokio::fs::symlink(tmp.path().join("missing"), &backup)
            .await
            .unwrap();
        let response = unregister_missing_workspace(&state, ws_id).await.unwrap();
        assert!(
            matches!(response, Response::UnregisterOk { retained_paths, .. } if retained_paths == vec![backup])
        );
        assert!(state.get_by_wsid(ws_id).is_none());
    }

    // ── recover tests ──

    #[tokio::test]
    async fn recover_unregistered_workspace_returns_not_found() {
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let resp = recover_workspace(&state, "/nonexistent/path/12345", None)
            .await
            .unwrap();
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error"),
        }
    }

    #[tokio::test]
    async fn wipe_index_dir_removes_policy_and_is_idempotent() {
        // Recover must clear per-ws metadata so a future init at the same path
        // doesn't inherit a corrupted policy.toml (which would trigger fail-safe
        // and lock out PATCH).
        let state_tmp = tempfile::tempdir().unwrap();
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            state_tmp.path().to_path_buf(),
        ));
        let ws_id = "ws-wipe-me";
        let dir = state.index_dir(ws_id);
        tokio::fs::create_dir_all(&dir).await.unwrap();
        tokio::fs::write(dir.join("policy.toml"), b"auto_cleanup = true\n")
            .await
            .unwrap();
        tokio::fs::write(dir.join("index.json"), b"{}")
            .await
            .unwrap();
        assert!(dir.exists());

        wipe_index_dir(&state, ws_id).await;
        assert!(!dir.exists(), "wipe must remove the index dir");

        // Second call on already-absent dir must not error or panic.
        wipe_index_dir(&state, ws_id).await;
        assert!(!dir.exists());
    }

    #[tokio::test]
    async fn recover_orchestration_calls_backend_then_unregisters_and_wipes_index() {
        // Happy-path orchestration: backend called, ws unregistered, index dir wiped.
        let state_tmp = tempfile::tempdir().unwrap();
        let backend = Arc::new(RecorderStubBackend::new());
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend.clone() as Arc<dyn StorageBackend>,
            state_tmp.path().to_path_buf(),
        ));
        let ws_tmp = tempfile::tempdir().unwrap();
        let canon = tokio::fs::canonicalize(ws_tmp.path()).await.unwrap();
        let ws_id = "ws-recov-orch";
        state
            .register_workspace(
                ws_id.to_string(),
                canon.clone(),
                SnapshotIndex::new(canon.clone()),
            )
            .unwrap();
        // Simulate prior PATCH: write a real policy.toml inside index_dir.
        let dir = state.index_dir(ws_id);
        tokio::fs::create_dir_all(&dir).await.unwrap();
        tokio::fs::write(dir.join("policy.toml"), b"auto_cleanup = true\n")
            .await
            .unwrap();

        let resp = recover_workspace(&state, &canon.to_string_lossy(), None)
            .await
            .unwrap();
        assert!(matches!(resp, Response::RecoverOk { .. }));
        assert_eq!(
            backend.recover_call_count(),
            1,
            "backend.recover_workspace must run once"
        );
        assert!(
            state.get_by_wsid(ws_id).is_none(),
            "ws must be unregistered"
        );
        assert!(!dir.exists(), "recover must wipe stale per-ws index dir");
    }

    #[tokio::test]
    async fn recover_manifest_failure_preserves_registration_and_allows_unregister() {
        let tmp = tempfile::tempdir().unwrap();
        let original = tmp.path().join("workspace");
        let state_dir = tmp.path().join("state");
        let backend = Arc::new(RecorderStubBackend {
            data_root_path: tmp.path().join("data"),
            snapshots_root_path: tmp.path().join("snapshots"),
            restore_live_directory: true,
            ..RecorderStubBackend::new()
        });
        let ws_id = "ws-recover-retry";
        let live = backend.data_root().join(ws_id);
        tokio::fs::create_dir_all(&live).await.unwrap();
        tokio::fs::write(live.join("payload"), b"live data")
            .await
            .unwrap();
        tokio::fs::symlink(&live, &original).await.unwrap();

        let state = Arc::new(DaemonState::new(test_config(), backend, state_dir.clone()));
        let index = SnapshotIndex::new(original.clone());
        state
            .register_workspace(ws_id.to_string(), original.clone(), index.clone())
            .unwrap();
        let index_dir = state.index_dir(ws_id);
        tokio::fs::create_dir_all(&index_dir).await.unwrap();
        index_store::save(&index_dir, &index).await.unwrap();
        tokio::fs::write(index_dir.join("policy.toml"), b"auto_cleanup = false\n")
            .await
            .unwrap();
        let index_path = index_dir.join("index.json");
        let saved_index = tokio::fs::read(&index_path).await.unwrap();
        state.save_manifest().await.unwrap();
        let manifest_path = state_dir.join("state.json");
        let manifest = tokio::fs::read(&manifest_path).await.unwrap();
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(manifest_path.clone());

        let response = recover_workspace(&state, ws_id, None).await.unwrap();
        assert!(
            matches!(response, Response::Error { code: ErrorCode::InternalError, ref message }
                if message.contains("were restored") && message.contains("ws-ckpt unregister")),
            "expected an actionable partial-recovery error, got {response:?}"
        );
        assert_eq!(
            tokio::fs::read(original.join("payload")).await.unwrap(),
            b"live data"
        );
        assert!(state.get_by_wsid(ws_id).is_some());
        assert_eq!(tokio::fs::read(&manifest_path).await.unwrap(), manifest);
        assert_eq!(tokio::fs::read(&index_path).await.unwrap(), saved_index);

        let saved = ws_ckpt_common::persist::load_state(&state_dir)
            .unwrap()
            .unwrap();
        let restarted = Arc::new(
            DaemonState::rebuild_from_persisted(
                &saved,
                test_config(),
                state.backend.clone(),
                state_dir,
                "persisted",
            )
            .await
            .unwrap(),
        );
        let registered = restarted.get_by_wsid(ws_id).unwrap();
        assert_eq!(registered.read().await.policy.auto_cleanup, Some(false));
        assert!(matches!(
            unregister_missing_workspace(&restarted, ws_id)
                .await
                .unwrap(),
            Response::UnregisterOk { .. }
        ));
        assert!(restarted.get_by_wsid(ws_id).is_none());
        assert!(!tokio::fs::read_to_string(&manifest_path)
            .await
            .unwrap()
            .contains(ws_id));
        assert_eq!(
            tokio::fs::read(original.join("payload")).await.unwrap(),
            b"live data"
        );
    }

    /// Temp snapshots the backend could not delete during recover must reach
    /// the caller: the response carries the leftover paths with the
    /// does-not-affect-usage note instead of a plain success (#6198).
    #[tokio::test]
    async fn recover_reports_temp_snapshot_leftovers_as_warning() {
        let state_tmp = tempfile::tempdir().unwrap();
        let backend = Arc::new(RecorderStubBackend {
            recover_leftovers: vec![
                "/data/.diff-tmp/ws-warn/a1b2\nc3".to_string(),
                "/data/.diff-tmp/ws-warn/deadbeef".to_string(),
            ],
            ..RecorderStubBackend::new()
        });
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend.clone() as Arc<dyn StorageBackend>,
            state_tmp.path().to_path_buf(),
        ));
        let ws_tmp = tempfile::tempdir().unwrap();
        let canon = tokio::fs::canonicalize(ws_tmp.path()).await.unwrap();
        state
            .register_workspace(
                "ws-warn".into(),
                canon.clone(),
                SnapshotIndex::new(canon.clone()),
            )
            .unwrap();

        let Response::RecoverWithWarning { warning, .. } =
            recover_workspace(&state, &canon.to_string_lossy(), None)
                .await
                .unwrap()
        else {
            panic!("leftover temp snapshots must produce a warning response");
        };
        assert!(
            warning.contains("could not be deleted"),
            "warning explains the failure: {warning}"
        );
        assert!(
            warning.starts_with('\n')
                && warning.contains(concat!(
                    "\n- /data/.diff-tmp/ws-warn/a1b2\\nc3\n",
                    "- /data/.diff-tmp/ws-warn/deadbeef\n\n"
                )),
            "warning lists every leftover path: {warning}"
        );
        assert!(
            warning.contains("do not affect usage"),
            "warning keeps the workspace usable: {warning}"
        );
        assert_eq!(
            backend.recover_call_count(),
            1,
            "backend.recover_workspace must run once"
        );
    }

    #[tokio::test]
    async fn confirmed_recovery_rechecks_deletion_scope_and_pins_identity() {
        let temp = tempfile::tempdir().unwrap();
        let backend = Arc::new(RecorderStubBackend {
            data_root_path: temp.path().join("data"),
            snapshots_root_path: temp.path().join("snapshots"),
            ..RecorderStubBackend::new()
        });
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend.clone(),
            temp.path().join("state"),
        ));
        let owner = temp.path().join("repo");
        let alias = temp.path().join("alias");
        std::fs::create_dir_all(backend.data_root().join("ws-A")).unwrap();
        std::os::unix::fs::symlink(backend.data_root().join("ws-A"), &owner).unwrap();
        std::os::unix::fs::symlink(&owner, &alias).unwrap();
        state
            .register_workspace(
                "ws-A".into(),
                owner.clone(),
                SnapshotIndex::new(owner.clone()),
            )
            .unwrap();
        let Response::RecoverPreviewOk { preview } =
            crate::recover_preview::preview(&state, alias.to_str().unwrap(), None)
                .await
                .unwrap()
        else {
            panic!("preview")
        };
        assert_eq!(preview.ws_id.as_deref(), Some("ws-A"));
        assert_eq!(preview.registration_path, owner.to_str().unwrap());
        // Recover deletes unindexed physical snapshots too: the confirmation
        // must expire if that deletion scope grows while the user is deciding.
        let physical = backend.snapshots_root().join("ws-A/unindexed");
        std::fs::create_dir_all(&physical).unwrap();
        assert!(matches!(
            recover_workspace_confirmed(&state, &preview, None)
                .await
                .unwrap(),
            Response::Error {
                code: ErrorCode::ConfirmationRequired,
                ..
            }
        ));
        assert_eq!(backend.recover_call_count(), 0);
        let Response::RecoverPreviewOk { preview } =
            crate::recover_preview::preview(&state, alias.to_str().unwrap(), None)
                .await
                .unwrap()
        else {
            panic!("preview")
        };
        assert_eq!(preview.snapshot_count, 1);
        // The user-facing alias can change; execution still names the confirmed ID.
        std::fs::create_dir_all(backend.data_root().join("ws-B")).unwrap();
        let other = temp.path().join("other");
        std::os::unix::fs::symlink(backend.data_root().join("ws-B"), &other).unwrap();
        state
            .register_workspace("ws-B".into(), other.clone(), SnapshotIndex::new(other))
            .unwrap();
        std::fs::remove_file(&alias).unwrap();
        std::os::unix::fs::symlink(backend.data_root().join("ws-B"), &alias).unwrap();
        assert!(
            matches!(recover_workspace_confirmed(&state, &preview, None).await.unwrap(), Response::RecoverOk { workspace } if workspace == owner.to_str().unwrap())
        );
        assert_eq!(backend.recover_call_count(), 1);
        assert!(state.get_by_wsid("ws-A").is_none());
        assert!(state.get_by_wsid("ws-B").is_some());
    }

    #[tokio::test]
    async fn recover_blocks_on_lock_wsid_held_by_concurrent_lifecycle_op() {
        // White-box proof that `recover_workspace` takes `state.lock_wsid(ws_id)`
        // on the same key that init/adopt take — without it, a concurrent
        // init on the same path could race recover's unregister+wipe.
        // We hold the lock externally, spawn recover, and assert it has
        // NOT reached the backend until we drop our guard.
        use std::time::Duration;

        let state_tmp = tempfile::tempdir().unwrap();
        let backend = Arc::new(RecorderStubBackend::new());
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend.clone() as Arc<dyn StorageBackend>,
            state_tmp.path().to_path_buf(),
        ));
        let ws_tmp = tempfile::tempdir().unwrap();
        let canon = tokio::fs::canonicalize(ws_tmp.path()).await.unwrap();

        // ws_id is what `init` would have computed: SHA256(canonicalize(path))[:6].
        let mut hasher = Sha256::new();
        hasher.update(canon.to_string_lossy().as_bytes());
        let ws_id = format!("ws-{}", &format!("{:x}", hasher.finalize())[..6]);
        state
            .register_workspace(
                ws_id.clone(),
                canon.clone(),
                SnapshotIndex::new(canon.clone()),
            )
            .unwrap();

        // Outside the recover, hold the per-ws_id lifecycle lock — simulates
        // a concurrent init / adopt that's mid-flight on the same ws_id.
        let held_guard = state.lock_wsid(&ws_id).await;

        let state_for_task = state.clone();
        let canon_str = canon.to_string_lossy().to_string();
        let handle = tokio::spawn(async move {
            recover_workspace(&state_for_task, &canon_str, None)
                .await
                .unwrap()
        });

        // Give the task time to reach `lock_wsid` and park on it.
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert_eq!(
            backend.recover_call_count(),
            0,
            "recover must NOT have reached backend while lock_wsid is held",
        );

        // Release the lock — recover must now proceed.
        drop(held_guard);
        let resp = tokio::time::timeout(Duration::from_secs(2), handle)
            .await
            .expect("recover did not progress after lock_wsid was released")
            .unwrap();
        assert!(matches!(resp, Response::RecoverOk { .. }));
        assert_eq!(backend.recover_call_count(), 1);
    }

    #[tokio::test]
    async fn recover_unresolvable_path_returns_not_found_no_backend_call() {
        // Unresolvable path short-circuits before reaching the backend.
        let backend = Arc::new(RecorderStubBackend::new());
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend.clone() as Arc<dyn StorageBackend>,
            tempfile::tempdir().unwrap().path().to_path_buf(),
        ));
        let resp = recover_workspace(&state, "/nonexistent/path/xyz", None)
            .await
            .unwrap();
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            other => panic!("expected WorkspaceNotFound, got {:?}", other),
        }
        assert_eq!(backend.recover_call_count(), 0);
    }

    // ── fork ────────────────────────────────────────────────────────────────

    /// Register a stub-backed source workspace with one snapshot named
    /// `snap-1` and return (state, backend, source path, destination).
    async fn fork_fixture(
        temp: &tempfile::TempDir,
    ) -> (Arc<DaemonState>, Arc<RecorderStubBackend>, PathBuf, PathBuf) {
        let backend = Arc::new(RecorderStubBackend {
            data_root_path: temp.path().join("mount/data"),
            snapshots_root_path: temp.path().join("mount/snapshots"),
            ..RecorderStubBackend::new()
        });
        let state = Arc::new(DaemonState::new(
            DaemonConfig {
                mount_path: temp.path().join("mount"),
                ..test_config()
            },
            backend.clone(),
            temp.path().join("state"),
        ));
        let source_path = temp.path().join("work/source");
        tokio::fs::create_dir_all(&source_path).await.unwrap();
        let subvol = backend.data_root().join("ws-source");
        tokio::fs::create_dir_all(&subvol).await.unwrap();
        tokio::fs::write(subvol.join("payload"), "v1")
            .await
            .unwrap();
        tokio::fs::remove_dir(&source_path).await.unwrap();
        tokio::fs::symlink(&subvol, &source_path).await.unwrap();
        let snapshot_dir = backend.snapshots_root().join("ws-source/snap-1");
        tokio::fs::create_dir_all(&snapshot_dir).await.unwrap();
        tokio::fs::write(snapshot_dir.join("payload"), "v1")
            .await
            .unwrap();
        let mut index = SnapshotIndex::new(source_path.clone());
        index.snapshots.insert(
            "snap-1".to_string(),
            SnapshotMeta {
                message: None,
                metadata: None,
                pinned: false,
                created_at: chrono::Utc::now(),
                missing: false,
                parent_id: None,
                child_ids: vec![LIVE_CHILD.to_string()],
            },
        );
        index.head = Some("snap-1".to_string());
        state
            .register_workspace("ws-source".to_string(), source_path.clone(), index)
            .unwrap();
        let destination = temp.path().join("work/forked");
        (state, backend, source_path, destination)
    }

    #[tokio::test]
    async fn fork_publishes_registers_and_seeds_initial_checkpoint() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, destination) = fork_fixture(&temp).await;

        let response = fork(
            &state,
            &source_path.to_string_lossy(),
            "snap",
            &destination.to_string_lossy(),
        )
        .await
        .unwrap();

        let (ws_id, path, source_ws, source_snapshot, initial, warnings) = match response {
            Response::ForkOk {
                ws_id,
                path,
                source_ws_id,
                source_snapshot_id,
                initial_snapshot_id,
                warnings,
            } => (
                ws_id,
                path,
                source_ws_id,
                source_snapshot_id,
                initial_snapshot_id,
                warnings,
            ),
            other => panic!("expected ForkOk, got {other:?}"),
        };
        assert_ne!(ws_id, "ws-source");
        assert_eq!(path, destination.to_string_lossy());
        assert_eq!(source_ws, "ws-source");
        assert_eq!(source_snapshot, "snap-1");
        assert_eq!(initial, FORK_INITIAL_SNAPSHOT_ID);
        assert!(
            warnings.is_empty(),
            "a clean fork must not report warnings: {warnings:?}"
        );
        assert_eq!(
            backend.fork_calls.load(std::sync::atomic::Ordering::SeqCst),
            1
        );
        assert_eq!(
            tokio::fs::read_to_string(destination.join("payload"))
                .await
                .unwrap(),
            "v1"
        );
        assert!(backend
            .snapshots_root()
            .join(&ws_id)
            .join(FORK_INITIAL_SNAPSHOT_ID)
            .is_dir());
        assert!(state.get_by_path(&destination).is_some());
        let index = index_store::load(&state.index_dir(&ws_id)).await.unwrap();
        assert_eq!(
            index.owner_uid,
            Some(nix::unistd::Uid::effective().as_raw())
        );
        assert_eq!(index.head.as_deref(), Some(FORK_INITIAL_SNAPSHOT_ID));
        assert!(index.snapshots[FORK_INITIAL_SNAPSHOT_ID].pinned);
        let origin: ForkOrigin = serde_json::from_slice(
            &tokio::fs::read(state.index_dir(&ws_id).join(FORK_ORIGIN_FILE))
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(origin.source_ws_id, "ws-source");
        assert_eq!(origin.source_snapshot_id, "snap-1");
    }

    #[tokio::test]
    async fn fork_rejects_relative_or_existing_destination() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, destination) = fork_fixture(&temp).await;
        let source = source_path.to_string_lossy().to_string();

        for bad in ["relative/path", "/", "."] {
            let response = fork(&state, &source, "snap-1", bad).await.unwrap();
            assert!(matches!(response, Response::Error { .. }), "{bad}");
        }

        tokio::fs::create_dir_all(&destination).await.unwrap();
        let response = fork(&state, &source, "snap-1", &destination.to_string_lossy())
            .await
            .unwrap();
        assert!(matches!(
            response,
            Response::Error {
                code: ErrorCode::InvalidPath,
                ..
            }
        ));
        assert_eq!(
            backend.fork_calls.load(std::sync::atomic::Ordering::SeqCst),
            0
        );
    }

    #[tokio::test]
    async fn fork_reports_unknown_workspace_snapshot_and_ambiguous_prefix() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, destination) = fork_fixture(&temp).await;

        let response = fork(
            &state,
            "/does/not/exist",
            "snap-1",
            &destination.to_string_lossy(),
        )
        .await
        .unwrap();
        assert!(matches!(
            response,
            Response::Error {
                code: ErrorCode::WorkspaceNotFound,
                ..
            }
        ));

        let response = fork(
            &state,
            &source_path.to_string_lossy(),
            "nope",
            &destination.to_string_lossy(),
        )
        .await
        .unwrap();
        assert!(matches!(
            response,
            Response::Error {
                code: ErrorCode::SnapshotNotFound,
                ..
            }
        ));

        {
            let source_workspace = state.get_by_path(&source_path).unwrap();
            let mut source = source_workspace.write().await;
            source.index.snapshots.insert(
                "snap-11".to_string(),
                SnapshotMeta {
                    message: None,
                    metadata: None,
                    pinned: false,
                    created_at: chrono::Utc::now(),
                    missing: false,
                    parent_id: None,
                    child_ids: vec![LIVE_CHILD.to_string()],
                },
            );
        }
        let response = fork(
            &state,
            &source_path.to_string_lossy(),
            "snap-",
            &destination.to_string_lossy(),
        )
        .await
        .unwrap();
        assert!(matches!(
            response,
            Response::Error {
                code: ErrorCode::InvalidPath,
                ..
            }
        ));
        assert_eq!(
            backend.fork_calls.load(std::sync::atomic::Ordering::SeqCst),
            0
        );
    }

    async fn read_dir_names(path: &std::path::Path) -> Vec<String> {
        let mut names = Vec::new();
        let mut entries = tokio::fs::read_dir(path).await.unwrap();
        while let Some(entry) = entries.next_entry().await.unwrap() {
            names.push(entry.file_name().to_string_lossy().to_string());
        }
        names.sort();
        names
    }

    #[tokio::test]
    async fn forks_from_one_snapshot_are_independent_workspaces() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, _) = fork_fixture(&temp).await;
        let source = source_path.to_string_lossy().to_string();
        let first_path = temp.path().join("work/first");
        let second_path = temp.path().join("work/second");

        let first_id = match fork(&state, &source, "snap-1", &first_path.to_string_lossy())
            .await
            .unwrap()
        {
            Response::ForkOk { ws_id, .. } => ws_id,
            other => panic!("expected ForkOk, got {other:?}"),
        };
        let second_id = match fork(&state, &source, "snap-1", &second_path.to_string_lossy())
            .await
            .unwrap()
        {
            Response::ForkOk { ws_id, .. } => ws_id,
            other => panic!("expected ForkOk, got {other:?}"),
        };
        assert_ne!(first_id, second_id);
        // Both forks start from the same snapshot contents...
        for path in [&first_path, &second_path] {
            assert_eq!(
                tokio::fs::read_to_string(path.join("payload"))
                    .await
                    .unwrap(),
                "v1"
            );
        }

        // ...and writes stay inside the writable workspace that owns them.
        tokio::fs::write(first_path.join("payload"), "first")
            .await
            .unwrap();
        tokio::fs::write(second_path.join("payload"), "second")
            .await
            .unwrap();
        assert_eq!(
            tokio::fs::read_to_string(backend.data_root().join(&first_id).join("payload"))
                .await
                .unwrap(),
            "first"
        );
        assert_eq!(
            tokio::fs::read_to_string(backend.data_root().join(&second_id).join("payload"))
                .await
                .unwrap(),
            "second"
        );
        assert_eq!(
            tokio::fs::read_to_string(source_path.join("payload"))
                .await
                .unwrap(),
            "v1"
        );
        assert_ne!(
            tokio::fs::canonicalize(&first_path).await.unwrap(),
            tokio::fs::canonicalize(&second_path).await.unwrap()
        );

        for ws_id in [&first_id, &second_id] {
            let index = index_store::load(&state.index_dir(ws_id)).await.unwrap();
            assert_eq!(index.head.as_deref(), Some(FORK_INITIAL_SNAPSHOT_ID));
            assert!(index.snapshots[FORK_INITIAL_SNAPSHOT_ID].pinned);
            let origin: ForkOrigin = serde_json::from_slice(
                &tokio::fs::read(state.index_dir(ws_id).join(FORK_ORIGIN_FILE))
                    .await
                    .unwrap(),
            )
            .unwrap();
            assert_eq!(origin.source_ws_id, "ws-source");
            assert_eq!(origin.source_snapshot_id, "snap-1");
        }
        assert_eq!(state.all_workspaces().len(), 3);
    }

    #[tokio::test]
    async fn fork_survives_restart_with_identity_and_provenance() {
        let temp = tempfile::tempdir().unwrap();
        let (state, _, source_path, destination) = fork_fixture(&temp).await;
        let source = source_path.to_string_lossy().to_string();
        let ws_id = match fork(&state, &source, "snap-1", &destination.to_string_lossy())
            .await
            .unwrap()
        {
            Response::ForkOk { ws_id, .. } => ws_id,
            other => panic!("expected ForkOk, got {other:?}"),
        };

        let manifest = ws_ckpt_common::persist::load_state(&state.state_dir)
            .unwrap()
            .unwrap();
        assert!(manifest.workspaces.iter().any(|entry| entry.ws_id == ws_id));

        let rebuilt = DaemonState::rebuild_from_persisted(
            &manifest,
            state.config_snapshot(),
            state.backend.clone(),
            state.state_dir.clone(),
            "persisted",
        )
        .await
        .unwrap();
        let workspace = rebuilt.get_by_wsid(&ws_id).unwrap();
        let workspace = workspace.read().await;
        assert_eq!(workspace.path, destination);
        assert_eq!(workspace.index.workspace_path, destination);
        assert_eq!(
            workspace.index.head.as_deref(),
            Some(FORK_INITIAL_SNAPSHOT_ID)
        );
        let initial = &workspace.index.snapshots[FORK_INITIAL_SNAPSHOT_ID];
        assert!(initial.pinned);
        assert!(!initial.missing);
        assert_eq!(
            initial.message.as_deref(),
            Some("forked from ws-source at snap-1")
        );
        drop(workspace);
        assert!(rebuilt.get_by_path(&destination).is_some());
        let origin: ForkOrigin = serde_json::from_slice(
            &tokio::fs::read(rebuilt.index_dir(&ws_id).join(FORK_ORIGIN_FILE))
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(origin.source_ws_id, "ws-source");
        assert_eq!(origin.source_snapshot_id, "snap-1");
    }

    #[tokio::test]
    async fn concurrent_forks_to_one_destination_register_exactly_one() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, destination) = fork_fixture(&temp).await;
        let source = source_path.to_string_lossy().to_string();
        let destination_arg = destination.to_string_lossy().to_string();

        let (left, right) = tokio::join!(
            fork(&state, &source, "snap-1", &destination_arg),
            fork(&state, &source, "snap-1", &destination_arg)
        );
        let left = left.unwrap();
        let right = right.unwrap();
        let responses = [&left, &right];
        let winners = responses
            .iter()
            .filter(|response| matches!(response, Response::ForkOk { .. }))
            .count();
        let losers = responses
            .iter()
            .filter(|response| {
                matches!(
                    response,
                    Response::Error {
                        code: ErrorCode::InvalidPath,
                        ..
                    }
                )
            })
            .count();
        assert_eq!((winners, losers), (1, 1), "{left:?} / {right:?}");

        // The loser must not have removed the winner's registration link.
        let target = tokio::fs::read_link(&destination).await.unwrap();
        assert!(target.starts_with(backend.data_root()));
        assert!(state.get_by_path(&destination).is_some());
        assert_eq!(state.all_workspaces().len(), 2);
        let mut expected = vec![
            "ws-source".to_string(),
            target.file_name().unwrap().to_string_lossy().to_string(),
        ];
        expected.sort();
        assert_eq!(read_dir_names(backend.data_root()).await, expected);
    }

    #[tokio::test]
    async fn fork_backend_failure_leaves_no_registration_or_destination() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, destination) = fork_fixture(&temp).await;
        backend
            .fail_fork
            .store(true, std::sync::atomic::Ordering::SeqCst);

        let error = fork(
            &state,
            &source_path.to_string_lossy(),
            "snap-1",
            &destination.to_string_lossy(),
        )
        .await
        .unwrap_err();
        assert!(format!("{error:#}").contains("injected fork failure"));
        assert!(tokio::fs::symlink_metadata(&destination).await.is_err());
        assert!(state.get_by_path(&destination).is_none());
        assert_eq!(state.all_workspaces().len(), 1);
        assert_eq!(
            read_dir_names(backend.data_root()).await,
            vec!["ws-source".to_string()]
        );
    }

    #[tokio::test]
    async fn fork_prepares_the_workspace_before_publishing_the_destination() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, destination) = fork_fixture(&temp).await;
        *backend.publish_probe.lock().unwrap() = Some(destination.clone());

        fork(
            &state,
            &source_path.to_string_lossy(),
            "snap",
            &destination.to_string_lossy(),
        )
        .await
        .unwrap();

        assert!(
            !backend
                .published_at_initial_checkpoint
                .load(std::sync::atomic::Ordering::SeqCst),
            "the destination resolved while the initial checkpoint was still being made: a \
             concurrent writer would land data in the subvolume that a later failure deletes"
        );
    }

    #[tokio::test]
    async fn fork_holds_the_source_guard_through_the_backend_clone() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, destination) = fork_fixture(&temp).await;
        backend
            .pause_fork
            .store(true, std::sync::atomic::Ordering::SeqCst);

        let forking = tokio::spawn({
            let state = state.clone();
            let source = source_path.to_string_lossy().to_string();
            let destination = destination.to_string_lossy().to_string();
            async move { fork(&state, &source, "snap", &destination).await }
        });
        // Wait until the clone is in flight, then check what it holds.
        let _ = backend.fork_progress.acquire().await.unwrap();

        let blocked = tokio::time::timeout(
            std::time::Duration::from_millis(200),
            state.lock_wsid("ws-source"),
        )
        .await;
        assert!(
            blocked.is_err(),
            "the source was mutable while its snapshot was being cloned, so a delete or \
             checkpoint could have replaced the content under the fork"
        );
        assert!(
            state.get_by_wsid("ws-source").is_some(),
            "the source must still be registered while the clone runs"
        );

        backend.fork_continue.add_permits(1);
        let response = forking.await.unwrap().unwrap();
        assert!(matches!(response, Response::ForkOk { .. }), "{response:?}");
        // The guard is released when the call returns.
        assert!(tokio::time::timeout(
            std::time::Duration::from_secs(5),
            state.lock_wsid("ws-source"),
        )
        .await
        .is_ok());
    }

    fn fork_ok_id(response: Response) -> String {
        match response {
            Response::ForkOk { ws_id, .. } => ws_id,
            other => panic!("expected ForkOk, got {other:?}"),
        }
    }

    /// Builds `source -> b -> c` and returns (source path, b path, b id, c id).
    async fn fork_chain(
        temp: &tempfile::TempDir,
        state: &Arc<DaemonState>,
        source_path: &std::path::Path,
    ) -> (String, String, String, String) {
        let source = source_path.to_string_lossy().to_string();
        let b = temp.path().join("work/fork-b");
        let b = b.to_string_lossy().to_string();
        let b_id = fork_ok_id(fork(state, &source, "snap", &b).await.unwrap());
        let c = temp.path().join("work/fork-c");
        let c = c.to_string_lossy().to_string();
        let c_id = fork_ok_id(fork(state, &b, "fork-initial", &c).await.unwrap());
        (source, b, b_id, c_id)
    }

    #[tokio::test]
    async fn recovering_an_intermediate_fork_reconnects_its_children() {
        let temp = tempfile::tempdir().unwrap();
        let (state, _backend, source_path, _) = fork_fixture(&temp).await;
        let (source, b, b_id, c_id) = fork_chain(&temp, &state, &source_path).await;

        let Response::RecoverPreviewOk { preview } =
            crate::recover_preview::preview(&state, &b, None)
                .await
                .unwrap()
        else {
            panic!("expected a recovery preview")
        };
        assert!(matches!(
            recover_workspace_confirmed(&state, &preview, None)
                .await
                .unwrap(),
            Response::RecoverOk { .. }
        ));
        assert!(
            state.get_by_wsid(&b_id).is_none(),
            "recover removes the intermediate workspace"
        );

        let origin: ForkOrigin = serde_json::from_slice(
            &tokio::fs::read(state.index_dir(&c_id).join(FORK_ORIGIN_FILE))
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(origin.source_ws_id, "ws-source");
        assert_eq!(origin.source_snapshot_id, "snap-1");
        assert_eq!(
            origin.reconnected_from,
            Some(ForkHop {
                ws_id: b_id.clone(),
                snapshot_id: "fork-initial".to_string()
            }),
            "the dropped hop must stay in the record"
        );

        let Response::WorkspaceTreeOk {
            root_ws_id,
            nodes,
            warnings,
            ..
        } = crate::workspace_tree::tree(&state, &source, true)
            .await
            .unwrap()
        else {
            panic!("expected a tree")
        };
        assert_eq!(root_ws_id, "ws-source");
        assert!(warnings.is_empty(), "{warnings:?}");
        assert!(nodes
            .iter()
            .any(|node| node.ws_id == c_id && node.source_available));
        assert!(
            nodes
                .iter()
                .any(|node| node.ws_id == c_id && node.reconnected_from == origin.reconnected_from),
            "the grandchild must stay reachable from the root: {nodes:?}"
        );
    }

    #[tokio::test]
    async fn a_reused_snapshot_name_or_legacy_record_cannot_prove_provenance() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, _) = fork_fixture(&temp).await;
        let (_, _, id, _) = fork_chain(&temp, &state, &source_path).await;
        let source = backend.snapshots_root().join("ws-source/snap-1");
        let original = source.with_file_name("old");
        let available = || async {
            crate::workspace_tree::inventory(&state).await.unwrap()[&id].source_available
        };
        assert!(available().await);
        tokio::fs::rename(&source, &original).await.unwrap();
        assert!(!available().await);
        tokio::fs::create_dir(&source).await.unwrap();
        assert!(!available().await);
        tokio::fs::remove_dir(&source).await.unwrap();
        tokio::fs::rename(&original, &source).await.unwrap();
        assert!(available().await);

        let mut legacy = crate::lineage::origin(&state, &id).await.unwrap().unwrap();
        legacy.source_snapshot_uuid = None;
        write_fork_origin(&state.index_dir(&id), &legacy)
            .await
            .unwrap();
        assert!(!available().await);
    }

    #[tokio::test]
    async fn only_the_recorded_local_snapshot_is_initial() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, _) = fork_fixture(&temp).await;
        let (_, _, id, _) = fork_chain(&temp, &state, &source_path).await;
        let initial = || async {
            let Response::SnapshotTreeOk { nodes, .. } =
                crate::workspace_tree::snapshots(&state, &id, FORK_INITIAL_SNAPSHOT_ID, true)
                    .await
                    .unwrap()
            else {
                panic!("expected a snapshot tree")
            };
            nodes[0].initial
        };
        assert!(initial().await);

        let dir = state.index_dir(&id);
        let mut origin = crate::lineage::origin(&state, &id).await.unwrap().unwrap();
        let uuid = origin.initial_snapshot_uuid.take();
        write_fork_origin(&dir, &origin).await.unwrap();
        assert!(!initial().await);
        origin.initial_snapshot_uuid = uuid;
        write_fork_origin(&dir, &origin).await.unwrap();
        tokio::fs::rename(dir.join(FORK_ORIGIN_FILE), dir.join(PROMOTED_ORIGIN_FILE))
            .await
            .unwrap();
        assert!(initial().await);

        let snapshot = backend
            .snapshots_root()
            .join(&id)
            .join(FORK_INITIAL_SNAPSHOT_ID);
        tokio::fs::rename(&snapshot, snapshot.with_file_name("old"))
            .await
            .unwrap();
        assert!(!initial().await);
        tokio::fs::create_dir(&snapshot).await.unwrap();
        assert!(!initial().await);
    }

    #[tokio::test]
    async fn second_child_or_backend_failure_restores_all_edges_after_restart() {
        for backend_failure in [false, true] {
            let temp = tempfile::tempdir().unwrap();
            let (state, backend, src, dest) = fork_fixture(&temp).await;
            let (_, b, parent, c) = fork_chain(&temp, &state, &src).await;
            let d = fork_ok_id(
                fork(&state, &b, "fork-initial", &dest.to_string_lossy())
                    .await
                    .unwrap(),
            );
            let mut children = [c, d];
            children.sort();
            if backend_failure {
                backend
                    .fail_recover
                    .store(true, std::sync::atomic::Ordering::SeqCst);
            } else {
                ws_ckpt_common::persist::test_support::fail_next_atomic_rename(
                    state.index_dir(&children[1]).join(FORK_ORIGIN_FILE),
                );
            }
            let error = recover_workspace(&state, &b, None).await.unwrap_err();
            let expected = if backend_failure {
                "backend refused"
            } else {
                "could not be reconnected"
            };
            assert!(format!("{error:#}").contains(expected), "{error:#}");
            assert_eq!(
                backend
                    .recover_calls
                    .load(std::sync::atomic::Ordering::SeqCst),
                usize::from(backend_failure)
            );
            let state = restart_from_manifest(state).await;
            assert!(state.get_by_wsid(&parent).is_some());
            for child in children {
                let edge = crate::lineage::origin(&state, &child)
                    .await
                    .unwrap()
                    .unwrap();
                assert_eq!(edge.source_ws_id, parent);
                assert!(edge.reconnected_from.is_none());
            }
        }
    }

    #[tokio::test]
    async fn restart_uses_manifest_to_finish_or_undo_reconnection() {
        for committed in [false, true] {
            let temp = tempfile::tempdir().unwrap();
            let (state, _, src, _) = fork_fixture(&temp).await;
            let (_, _, parent, child) = fork_chain(&temp, &state, &src).await;
            let _pending =
                crate::lineage::stage(&state, &parent, crate::lineage::MissingGrandparent::Detach)
                    .await
                    .unwrap();
            if committed {
                state.persist_unregister_workspace(&parent).await.unwrap();
            }
            let state = restart_from_manifest(state).await;
            let edge = crate::lineage::origin(&state, &child)
                .await
                .unwrap()
                .unwrap();
            assert_eq!(
                edge.source_ws_id,
                if committed {
                    "ws-source"
                } else {
                    parent.as_str()
                }
            );
            assert_eq!(edge.reconnected_from.is_some(), committed);
            assert!(!state.state_dir.join("reconnect.json").exists());
        }
    }

    #[tokio::test]
    async fn delete_replay_rejects_a_changed_scope_and_reserves_reconnected_children() {
        use crate::{workspace_actions, workspace_tree};
        use serde_json::json;

        let temp = tempfile::tempdir().unwrap();
        let (state, backend, src, _) = fork_fixture(&temp).await;
        let (_, path, parent, child) = fork_chain(&temp, &state, &src).await;
        let family = workspace_tree::family(
            workspace_tree::inventory(&state).await.unwrap(),
            &parent,
            true,
        )
        .unwrap();
        let journal = state.state_dir.join("workspace-operation.json");
        let mut record = json!({
            "plan": {
                "action": "delete", "root": family[0], "target": family[1],
                "previous": null, "remove": [family[2]], "digest": "legacy"
            },
            "storage": { (parent.clone()): { "live": vec![0u8; 16], "snapshots": {} } },
            "marks": {}
        });
        tokio::fs::write(&journal, record.to_string())
            .await
            .unwrap();
        let error = workspace_actions::resume(&state).await.unwrap_err();
        assert!(error.to_string().contains("inconsistent delete plan"));
        assert!(state.reserved_members.is_empty());
        assert!(!state.state_dir.join("preferred-forks.json").exists());

        // Simulate already absent storage so replay exercises the manifest
        // and link checks without requiring a Btrfs mount.
        record["plan"]["remove"] = json!([family[1]]);
        let pending = record.to_string();
        tokio::fs::write(&journal, &pending).await.unwrap();
        for root in [backend.data_root(), backend.snapshots_root()] {
            tokio::fs::remove_dir_all(root.join(&parent)).await.unwrap();
        }
        tokio::fs::remove_file(&path).await.unwrap();
        tokio::fs::write(&path, "keep").await.unwrap();
        let mut state = state;
        for _ in 0..2 {
            state = restart_from_manifest(state).await;
            assert!(state.get_by_wsid(&parent).is_none());
            for id in ["ws-source", &parent, &child] {
                assert!(state.mutation_reserved(id));
            }
            assert_eq!(tokio::fs::read_to_string(&journal).await.unwrap(), pending);
            assert_eq!(tokio::fs::read_to_string(&path).await.unwrap(), "keep");
        }
        tokio::fs::rename(&path, temp.path().join("saved"))
            .await
            .unwrap();
        let state = restart_from_manifest(state).await;
        assert!(state.reserved_members.is_empty() && !journal.exists());
        let edge = crate::lineage::origin(&state, &child)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(edge.source_ws_id, "ws-source");
        assert_eq!(edge.reconnected_from.unwrap().ws_id, parent);
    }

    #[tokio::test]
    async fn unreadable_parent_or_child_blocks_removal_and_preserves_evidence() {
        for malformed_parent in [false, true] {
            let temp = tempfile::tempdir().unwrap();
            let (state, backend, src, _) = fork_fixture(&temp).await;
            let (_, b, parent, child) = fork_chain(&temp, &state, &src).await;
            let bad = if malformed_parent { &parent } else { &child };
            let file = state.index_dir(bad).join(FORK_ORIGIN_FILE);
            tokio::fs::write(&file, b"{").await.unwrap();
            assert!(recover_workspace(&state, &b, None).await.is_err());
            assert_eq!(
                backend
                    .recover_calls
                    .load(std::sync::atomic::Ordering::SeqCst),
                0
            );
            tokio::fs::remove_dir_all(backend.data_root().join(&parent))
                .await
                .unwrap();
            assert!(unregister_missing_workspace(&state, &b).await.is_err());
            assert_eq!(tokio::fs::read(&file).await.unwrap(), b"{");
            assert!(state.get_by_wsid(&parent).is_some());
            assert!(state.get_by_wsid(&child).is_some());
        }
    }

    #[tokio::test]
    async fn unregister_refuses_when_a_child_cannot_be_reconnected() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, _) = fork_fixture(&temp).await;
        let (_source, b, b_id, c_id) = fork_chain(&temp, &state, &source_path).await;

        // Make the child's provenance unwritable: rewriting it must fail.
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(
            state.index_dir(&c_id).join(FORK_ORIGIN_FILE),
        );
        // `unregister` only applies once the live subvolume is gone.
        tokio::fs::remove_dir_all(backend.data_root().join(&b_id))
            .await
            .unwrap();

        let error = unregister_missing_workspace(&state, &b)
            .await
            .expect_err("a failed reconnection must abort the removal");
        assert!(
            format!("{error:#}").contains("could not be reconnected"),
            "{error:#}"
        );
        assert!(
            state.get_by_wsid(&b_id).is_some(),
            "the parent must stay registered when its children could not be reconnected"
        );
    }

    async fn restart_from_manifest(state: Arc<DaemonState>) -> Arc<DaemonState> {
        let config = state.config_snapshot();
        let backend = state.backend.clone();
        let state_dir = state.state_dir.clone();
        drop(state);
        let manifest = ws_ckpt_common::persist::load_state(&state_dir)
            .unwrap()
            .unwrap();
        Arc::new(
            DaemonState::rebuild_from_persisted(&manifest, config, backend, state_dir, "persisted")
                .await
                .unwrap(),
        )
    }

    #[tokio::test]
    async fn interrupted_fork_keeps_writes_and_sibling_isolated_after_restart() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, destination) = fork_fixture(&temp).await;
        let source = source_path.to_string_lossy().to_string();
        let healthy_path = temp.path().join("work/healthy");
        tokio::fs::write(source_path.join("payload"), "source-live")
            .await
            .unwrap();
        let healthy_id = fork_ok_id(
            fork(&state, &source, "snap-1", &healthy_path.to_string_lossy())
                .await
                .unwrap(),
        );
        tokio::fs::write(healthy_path.join("payload"), "healthy-write")
            .await
            .unwrap();

        // Halt the request after publication, before even a failed save can
        // return a response or run an error handler.
        let paused = state.pause_manifest_writes().await;
        let request = tokio::spawn({
            let state = state.clone();
            let dest = destination.to_string_lossy().into_owned();
            async move { fork(&state, &source, "snap-1", &dest).await }
        });
        let id = tokio::time::timeout(std::time::Duration::from_secs(5), async {
            loop {
                if let Some(id) = state.wsid_for_exact_registration_path(&destination) {
                    break id;
                }
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("fork was never published");
        assert_ne!(id, healthy_id);
        assert_eq!(
            tokio::fs::read_to_string(destination.join("payload"))
                .await
                .unwrap(),
            "v1"
        );
        tokio::fs::write(destination.join("payload"), "fork-write")
            .await
            .unwrap();
        request.abort();
        assert!(request.await.unwrap_err().is_cancelled());
        drop(paused);

        let manifest = ws_ckpt_common::persist::load_state(&state.state_dir)
            .unwrap()
            .unwrap();
        assert!(manifest
            .workspaces
            .iter()
            .any(|entry| entry.ws_id == healthy_id));
        assert!(!manifest.workspaces.iter().any(|entry| entry.ws_id == id));
        let rebuilt = restart_from_manifest(state).await;
        let saved = ws_ckpt_common::persist::load_state(&rebuilt.state_dir)
            .unwrap()
            .unwrap();
        assert_eq!(
            saved
                .workspaces
                .iter()
                .filter(|entry| entry.ws_id == id && entry.workspace_path == destination)
                .count(),
            1
        );
        let rebuilt = restart_from_manifest(rebuilt).await;
        assert_eq!(rebuilt.all_workspaces().len(), 3);
        for (ws_id, path, expected) in [
            ("ws-source", &source_path, "source-live"),
            (&healthy_id, &healthy_path, "healthy-write"),
            (&id, &destination, "fork-write"),
        ] {
            let workspace = rebuilt.get_by_wsid(ws_id).unwrap();
            assert!(rebuilt.exact_registration_is_current(path, ws_id, &workspace));
            assert_eq!(
                tokio::fs::read_to_string(path.join("payload"))
                    .await
                    .unwrap(),
                expected
            );
        }
        let workspace = rebuilt.get_by_wsid(&id).unwrap();
        let workspace = workspace.read().await;
        assert_eq!(
            workspace.index.head.as_deref(),
            Some(FORK_INITIAL_SNAPSHOT_ID)
        );
        assert!(workspace.index.snapshots[FORK_INITIAL_SNAPSHOT_ID].pinned);
        let origin: ForkOrigin = serde_json::from_slice(
            &tokio::fs::read(rebuilt.index_dir(&id).join(FORK_ORIGIN_FILE))
                .await
                .unwrap(),
        )
        .unwrap();
        assert_eq!(origin.source_ws_id, "ws-source");
        assert_eq!(origin.source_snapshot_id, "snap-1");
        assert_eq!(
            backend.fork_calls.load(std::sync::atomic::Ordering::SeqCst),
            2
        );
    }

    async fn fork_with_blocked_manifest(
        state: &Arc<DaemonState>,
        destination: &std::path::Path,
    ) -> String {
        state.save_manifest().await.unwrap();
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(
            state.state_dir.join("state.json"),
        );
        let response = fork(state, "ws-source", "snap", &destination.to_string_lossy())
            .await
            .unwrap();
        let id = state.wsid_for_exact_registration_path(destination).unwrap();
        match response {
            Response::Error {
                code: ErrorCode::InternalError,
                message,
            } => {
                assert!(message.contains("registration is pending"), "{message}");
                assert!(message.contains("state manifest"), "{message}");
                assert!(
                    message.contains(&format!("ws-ckpt status -w {id}")),
                    "{message}"
                );
            }
            other => panic!("expected incomplete registration, got {other:?}"),
        }
        id
    }

    #[tokio::test]
    async fn fork_manifest_failure_reports_pending_and_survives_repeated_restarts() {
        let temp = tempfile::tempdir().unwrap();
        let (state, _, _, destination) = fork_fixture(&temp).await;
        let id = fork_with_blocked_manifest(&state, &destination).await;
        assert_eq!(
            tokio::fs::read_to_string(destination.join("payload"))
                .await
                .unwrap(),
            "v1"
        );
        tokio::fs::write(destination.join("payload"), "pending-write")
            .await
            .unwrap();
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(
            state.state_dir.join("state.json"),
        );
        let rebuilt = restart_from_manifest(state).await;
        assert!(rebuilt.get_by_wsid(&id).is_some());
        assert!(rebuilt.index_dir(&id).join("fork-pending.json").is_file());
        let rebuilt = restart_from_manifest(rebuilt).await;
        assert!(!rebuilt.index_dir(&id).join("fork-pending.json").exists());
        let saved = ws_ckpt_common::persist::load_state(&rebuilt.state_dir)
            .unwrap()
            .unwrap();
        assert!(saved
            .workspaces
            .iter()
            .any(|entry| entry.ws_id == id && entry.workspace_path == destination));
        assert_eq!(
            tokio::fs::read_to_string(destination.join("payload"))
                .await
                .unwrap(),
            "pending-write"
        );
    }

    #[tokio::test]
    async fn fork_recovery_never_publishes_missing_or_retargeted_links() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source, destination) = fork_fixture(&temp).await;
        let id = fork_with_blocked_manifest(&state, &destination).await;
        tokio::fs::remove_file(&destination).await.unwrap();
        let rebuilt = restart_from_manifest(state).await;
        crate::util::ensure_symlinks(&rebuilt).await;
        assert!(rebuilt.get_by_wsid(&id).is_none());
        assert!(tokio::fs::symlink_metadata(&destination).await.is_err());

        tokio::fs::symlink(&source, &destination).await.unwrap();
        let rebuilt = restart_from_manifest(rebuilt).await;
        crate::util::ensure_symlinks(&rebuilt).await;
        assert!(rebuilt.get_by_path(&destination).is_none());
        assert_eq!(tokio::fs::read_link(&destination).await.unwrap(), source);
        assert!(rebuilt.index_dir(&id).join("fork-pending.json").is_file());
        assert_eq!(
            tokio::fs::read_to_string(backend.data_root().join(&id).join("payload"))
                .await
                .unwrap(),
            "v1"
        );
    }

    #[tokio::test]
    async fn fork_recovery_requires_matching_metadata_and_replays_only_once() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, _, destination) = fork_fixture(&temp).await;
        let id = fork_with_blocked_manifest(&state, &destination).await;
        let dir = state.index_dir(&id);
        let pending = dir.join("fork-pending.json");
        let record = tokio::fs::read(&pending).await.unwrap();

        let mut index = index_store::load(&dir).await.unwrap();
        index.workspace_path = temp.path().join("work/other");
        index_store::save(&dir, &index).await.unwrap();
        let state = restart_from_manifest(state).await;
        assert!(state.get_by_wsid(&id).is_none());
        assert!(pending.is_file());

        index.workspace_path = destination.clone();
        index_store::save(&dir, &index).await.unwrap();
        let origin = dir.join(FORK_ORIGIN_FILE);
        let original = tokio::fs::read(&origin).await.unwrap();
        tokio::fs::write(&origin, b"{").await.unwrap();
        let state = restart_from_manifest(state).await;
        assert!(state.get_by_wsid(&id).is_none());
        assert!(pending.is_file());
        assert_eq!(
            tokio::fs::read_link(&destination).await.unwrap(),
            backend.data_root().join(&id)
        );

        tokio::fs::write(origin, original).await.unwrap();
        let state = restart_from_manifest(state).await;
        assert!(state.get_by_wsid(&id).is_some());
        assert!(!pending.exists());

        // Simulate a crash after the manifest rename and before marker removal.
        tokio::fs::write(&pending, record).await.unwrap();
        let state = restart_from_manifest(state).await;
        assert_eq!(state.all_workspaces().len(), 2);
        assert_eq!(
            state.wsid_for_exact_registration_path(&destination),
            Some(id)
        );
        assert!(!pending.exists());
    }

    async fn restart_from_disk_without_manifest(state: Arc<DaemonState>) -> Arc<DaemonState> {
        let config = state.config_snapshot();
        let backend = state.backend.clone();
        let state_dir = state.state_dir.clone();
        drop(state);
        let _ = tokio::fs::remove_file(state_dir.join("state.json")).await;
        Arc::new(
            DaemonState::rebuild_from_disk(config, backend, state_dir)
                .await
                .unwrap(),
        )
    }

    #[tokio::test]
    async fn rebuild_from_disk_verifies_pending_forks_before_publishing() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source, destination) = fork_fixture(&temp).await;
        let id = fork_with_blocked_manifest(&state, &destination).await;

        // Unpublished destination must not be adopted or created during disk rebuild.
        tokio::fs::remove_file(&destination).await.unwrap();
        let rebuilt = restart_from_disk_without_manifest(state).await;
        crate::util::ensure_symlinks(&rebuilt).await;
        assert!(rebuilt.get_by_wsid(&id).is_none());
        assert!(tokio::fs::symlink_metadata(&destination).await.is_err());
        assert!(rebuilt
            .index_dir(&id)
            .join(crate::fork_recovery::PENDING_FILE)
            .is_file());

        // Retargeted destination claimed by another path must stay untouched.
        tokio::fs::symlink(&source, &destination).await.unwrap();
        let rebuilt = restart_from_disk_without_manifest(rebuilt).await;
        crate::util::ensure_symlinks(&rebuilt).await;
        assert!(rebuilt.get_by_wsid(&id).is_none());
        assert_eq!(tokio::fs::read_link(&destination).await.unwrap(), source);
        assert!(rebuilt
            .index_dir(&id)
            .join(crate::fork_recovery::PENDING_FILE)
            .is_file());

        // Once the destination points to the live fork subvolume, disk rebuild adopts it.
        tokio::fs::remove_file(&destination).await.unwrap();
        tokio::fs::symlink(backend.data_root().join(&id), &destination)
            .await
            .unwrap();
        let rebuilt = restart_from_disk_without_manifest(rebuilt).await;
        assert!(rebuilt.get_by_wsid(&id).is_some());
        assert!(!rebuilt
            .index_dir(&id)
            .join(crate::fork_recovery::PENDING_FILE)
            .exists());
    }

    #[tokio::test]
    async fn fork_recovery_rejects_invalid_provenance_symlinks_and_reserved_paths() {
        let temp = tempfile::tempdir().unwrap();
        let (state, _, _, destination) = fork_fixture(&temp).await;
        let id = fork_with_blocked_manifest(&state, &destination).await;
        let dir = state.index_dir(&id);
        let pending = dir.join(crate::fork_recovery::PENDING_FILE);
        let origin_path = dir.join(FORK_ORIGIN_FILE);
        let valid_origin: ForkOrigin =
            serde_json::from_slice(&tokio::fs::read(&origin_path).await.unwrap()).unwrap();

        for bad_origin in [
            ForkOrigin {
                source_ws_id: String::new(),
                ..valid_origin.clone()
            },
            ForkOrigin {
                source_ws_id: id.clone(),
                ..valid_origin.clone()
            },
            ForkOrigin {
                source_snapshot_id: "../escape".into(),
                ..valid_origin.clone()
            },
        ] {
            tokio::fs::write(&origin_path, serde_json::to_vec(&bad_origin).unwrap())
                .await
                .unwrap();
            let rebuilt = restart_from_manifest(state.clone()).await;
            assert!(rebuilt.get_by_wsid(&id).is_none());
            assert!(pending.is_file());
        }

        // Symlinked provenance or pending marker is refused without clearing the record.
        let external_origin = temp.path().join("external-origin.json");
        tokio::fs::write(&external_origin, serde_json::to_vec(&valid_origin).unwrap())
            .await
            .unwrap();
        tokio::fs::remove_file(&origin_path).await.unwrap();
        tokio::fs::symlink(&external_origin, &origin_path)
            .await
            .unwrap();
        let rebuilt = restart_from_manifest(state.clone()).await;
        assert!(rebuilt.get_by_wsid(&id).is_none());
        tokio::fs::remove_file(&origin_path).await.unwrap();
        tokio::fs::write(&origin_path, serde_json::to_vec(&valid_origin).unwrap())
            .await
            .unwrap();

        let pending_bytes = tokio::fs::read(&pending).await.unwrap();
        let external_pending = temp.path().join("external-pending.json");
        tokio::fs::write(&external_pending, &pending_bytes)
            .await
            .unwrap();
        tokio::fs::remove_file(&pending).await.unwrap();
        tokio::fs::symlink(&external_pending, &pending)
            .await
            .unwrap();
        let rebuilt = restart_from_manifest(state.clone()).await;
        assert!(rebuilt.get_by_wsid(&id).is_none());
        assert!(tokio::fs::symlink_metadata(&pending)
            .await
            .unwrap()
            .file_type()
            .is_symlink());
        tokio::fs::remove_file(&pending).await.unwrap();
        tokio::fs::write(&pending, &pending_bytes).await.unwrap();

        // Reserved workspace-action path blocks fork recovery until action repair completes.
        let fresh = Arc::new(DaemonState::new(
            state.config_snapshot(),
            state.backend.clone(),
            state.state_dir.clone(),
        ));
        fresh
            .reserved_members
            .insert("ws-reserved".into(), destination.clone());
        crate::fork_recovery::reconcile(&fresh).await.unwrap();
        assert!(fresh.get_by_wsid(&id).is_none());
        assert!(pending.is_file());
    }

    #[tokio::test]
    async fn pending_forks_preserve_lineage_snapshot_rebuild_and_fail_closed_io() {
        // 1. P1-1: Pending published parent B with staged removal retains C -> B on disk rebuild.
        let temp = tempfile::tempdir().unwrap();
        let (state, _, src, _) = fork_fixture(&temp).await;
        let (_, _, parent_b, child_c) = fork_chain(&temp, &state, &src).await;
        let b_path = state
            .get_by_wsid(&parent_b)
            .unwrap()
            .read()
            .await
            .path
            .clone();
        crate::fork_recovery::prepare(&state, &parent_b, &b_path)
            .await
            .unwrap();
        // Dangling symlink at fork-pending.json still reports recovery_pending (P2-5).
        let c_pending = state
            .index_dir(&child_c)
            .join(crate::fork_recovery::PENDING_FILE);
        tokio::fs::symlink(temp.path().join("missing-marker"), &c_pending)
            .await
            .unwrap();
        let inv = crate::workspace_tree::inventory(&state).await.unwrap();
        assert!(inv[&child_c].recovery_pending);
        tokio::fs::remove_file(&c_pending).await.unwrap();

        let _ = crate::lineage::stage(
            &state,
            &parent_b,
            crate::lineage::MissingGrandparent::Detach,
        )
        .await
        .unwrap();
        let rebuilt = restart_from_disk_without_manifest(state).await;
        assert!(rebuilt.get_by_wsid(&parent_b).is_some());
        assert!(rebuilt.get_by_wsid(&child_c).is_some());
        let c_origin = crate::lineage::origin(&rebuilt, &child_c)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(c_origin.source_ws_id, parent_b);
        assert!(!rebuilt
            .index_dir(&parent_b)
            .join(crate::fork_recovery::PENDING_FILE)
            .exists());

        // 2. P1-2 & P2-4: Pending child C with empty index reconstructs snapshots and
        //    survives parent B's reconnection journal on both persisted and disk rebuilds.
        let temp2 = tempfile::tempdir().unwrap();
        let (state2, _, src2, _) = fork_fixture(&temp2).await;
        let (_, _, b2, c2) = fork_chain(&temp2, &state2, &src2).await;
        let c2_path = state2.get_by_wsid(&c2).unwrap().read().await.path.clone();
        crate::fork_recovery::prepare(&state2, &c2, &c2_path)
            .await
            .unwrap();
        // Empty C's index.json while keeping snapshots/C/fork-initial on disk (P2-4).
        let mut empty_c_index = index_store::load(&state2.index_dir(&c2)).await.unwrap();
        empty_c_index.snapshots.clear();
        empty_c_index.head = None;
        index_store::save(&state2.index_dir(&c2), &empty_c_index)
            .await
            .unwrap();

        let _ = crate::lineage::stage(&state2, &b2, crate::lineage::MissingGrandparent::Detach)
            .await
            .unwrap();
        state2.persist_unregister_workspace(&b2).await.unwrap();
        // Rewrite state.json omitting C to simulate crash before C's manifest save.
        let mut manifest = ws_ckpt_common::persist::load_state(&state2.state_dir)
            .unwrap()
            .unwrap();
        manifest.workspaces.retain(|w| w.ws_id != c2);
        let manifest_bytes = serde_json::to_vec_pretty(&manifest).unwrap();
        tokio::fs::write(state2.state_dir.join("state.json"), manifest_bytes)
            .await
            .unwrap();

        let persisted = restart_from_manifest(state2).await;
        assert!(persisted.get_by_wsid(&c2).is_some());
        assert_eq!(
            crate::lineage::origin(&persisted, &c2)
                .await
                .unwrap()
                .unwrap()
                .source_ws_id,
            "ws-source"
        );
        assert!(persisted
            .get_by_wsid(&c2)
            .unwrap()
            .read()
            .await
            .index
            .snapshots
            .contains_key(FORK_INITIAL_SNAPSHOT_ID));

        // 3. P1-3: EISDIR I/O failure on a pending fork's index.json aborts disk rebuild.
        let temp3 = tempfile::tempdir().unwrap();
        let (state3, _, _, dest3) = fork_fixture(&temp3).await;
        let id3 = fork_with_blocked_manifest(&state3, &dest3).await;
        let idx3 = state3.index_dir(&id3).join("index.json");
        tokio::fs::remove_file(&idx3).await.unwrap();
        tokio::fs::create_dir(&idx3).await.unwrap();
        let cfg3 = state3.config_snapshot();
        let backend3 = state3.backend.clone();
        let sdir3 = state3.state_dir.clone();
        drop(state3);
        let _ = tokio::fs::remove_file(sdir3.join("state.json")).await;
        assert!(DaemonState::rebuild_from_disk(cfg3, backend3, sdir3)
            .await
            .is_err());

        // 4. Failed lineage reconciliation or malformed action journal never commits an
        //    incomplete manifest or consumes reconnect.json prematurely.
        let temp4 = tempfile::tempdir().unwrap();
        let (state4, _, src4, _) = fork_fixture(&temp4).await;
        let (_, _, b4, c4) = fork_chain(&temp4, &state4, &src4).await;
        let b4_path = state4.get_by_wsid(&b4).unwrap().read().await.path.clone();
        crate::fork_recovery::prepare(&state4, &b4, &b4_path)
            .await
            .unwrap();
        let _ = crate::lineage::stage(&state4, &b4, crate::lineage::MissingGrandparent::Detach)
            .await
            .unwrap();

        // 4a. Unrelated malformed action journal aborts before lineage::reconcile runs.
        let bad_journal = state4.state_dir.join("workspace-delete-unrelated.json");
        tokio::fs::write(&bad_journal, b"{").await.unwrap();
        let cfg4 = state4.config_snapshot();
        let backend4 = state4.backend.clone();
        let sdir4 = state4.state_dir.clone();
        drop(state4);
        let _ = tokio::fs::remove_file(sdir4.join("state.json")).await;
        assert!(
            DaemonState::rebuild_from_disk(cfg4.clone(), backend4.clone(), sdir4.clone())
                .await
                .is_err()
        );
        assert!(!sdir4.join("state.json").exists());
        assert!(sdir4.join("reconnect.json").is_file());
        tokio::fs::remove_file(&bad_journal).await.unwrap();

        // 4b. Unverified pending parent B (e.g. corrupt fork-pending.json) blocks consuming
        //     reconnect.json so C -> B is preserved once B's marker is repaired.
        let b4_pending = sdir4
            .join("indexes")
            .join(&b4)
            .join(crate::fork_recovery::PENDING_FILE);
        let b4_pending_saved = tokio::fs::read(&b4_pending).await.unwrap();
        tokio::fs::write(&b4_pending, b"{").await.unwrap();
        assert!(
            DaemonState::rebuild_from_disk(cfg4.clone(), backend4.clone(), sdir4.clone())
                .await
                .is_err()
        );
        assert!(!sdir4.join("state.json").exists());
        assert!(sdir4.join("reconnect.json").is_file());
        tokio::fs::write(&b4_pending, b4_pending_saved)
            .await
            .unwrap();

        // 4c. Unsearchable data_root (non-NotFound metadata error) also keeps B unresolved.
        if !nix::unistd::geteuid().is_root() {
            use std::os::unix::fs::PermissionsExt as _;
            std::fs::set_permissions(backend4.data_root(), std::fs::Permissions::from_mode(0o000))
                .unwrap();
            let denied =
                DaemonState::rebuild_from_disk(cfg4.clone(), backend4.clone(), sdir4.clone()).await;
            std::fs::set_permissions(backend4.data_root(), std::fs::Permissions::from_mode(0o755))
                .unwrap();
            assert!(denied.is_err());
            assert!(sdir4.join("reconnect.json").is_file());
        }

        // 4d. Temporarily missing C index fails lineage::reconcile without writing state.json.
        let c4_idx = sdir4.join("indexes").join(&c4).join("index.json");
        let c4_saved = tokio::fs::read(&c4_idx).await.unwrap();
        tokio::fs::remove_file(&c4_idx).await.unwrap();
        assert!(
            DaemonState::rebuild_from_disk(cfg4.clone(), backend4.clone(), sdir4.clone())
                .await
                .is_err()
        );
        assert!(!sdir4.join("state.json").exists());
        assert!(sdir4
            .join("indexes")
            .join(&b4)
            .join(crate::fork_recovery::PENDING_FILE)
            .is_file());

        // Restoring C's index now recovers the entire A -> B -> C chain cleanly.
        tokio::fs::write(&c4_idx, c4_saved).await.unwrap();
        let recovered = DaemonState::rebuild_from_disk(cfg4, backend4, sdir4)
            .await
            .unwrap();
        assert!(recovered.get_by_wsid(&b4).is_some());
        assert!(recovered.get_by_wsid(&c4).is_some());
        assert_eq!(
            crate::lineage::origin(&recovered, &c4)
                .await
                .unwrap()
                .unwrap()
                .source_ws_id,
            b4
        );

        // 5. Recovering parent B while B still carries a leftover fork-pending.json marker
        //    succeeds, reconnects C -> A, and restarts cleanly from state.json.
        let temp5 = tempfile::tempdir().unwrap();
        let (state5, _, _, dest_b5) = fork_fixture(&temp5).await;
        let b5 = fork_with_blocked_manifest(&state5, &dest_b5).await;
        let dest_c5 = temp5.path().canonicalize().unwrap().join("work/fork-c5");
        let resp_c5 = fork(
            &state5,
            &b5,
            FORK_INITIAL_SNAPSHOT_ID,
            &dest_c5.to_string_lossy(),
        )
        .await
        .unwrap();
        assert!(matches!(resp_c5, Response::ForkOk { .. }), "{resp_c5:?}");
        let c5 = state5.wsid_for_exact_registration_path(&dest_c5).unwrap();
        assert!(state5
            .index_dir(&b5)
            .join(crate::fork_recovery::PENDING_FILE)
            .is_file());

        let rec_resp = recover_workspace(&state5, &dest_b5.to_string_lossy(), None)
            .await
            .unwrap();
        assert!(
            matches!(rec_resp, Response::RecoverOk { .. }),
            "{rec_resp:?}"
        );
        let restarted5 = restart_from_manifest(state5).await;
        assert!(restarted5.get_by_wsid(&b5).is_none());
        assert!(restarted5.get_by_wsid(&c5).is_some());
        assert_eq!(
            crate::lineage::origin(&restarted5, &c5)
                .await
                .unwrap()
                .unwrap()
                .source_ws_id,
            "ws-source"
        );
    }

    #[tokio::test]
    async fn fork_initial_checkpoint_failure_rolls_back_publication() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, destination) = fork_fixture(&temp).await;
        backend
            .fail_initial_snapshot
            .store(true, std::sync::atomic::Ordering::SeqCst);
        *backend.publish_probe.lock().unwrap() = Some(destination.clone());

        let error = fork(
            &state,
            &source_path.to_string_lossy(),
            "snap-1",
            &destination.to_string_lossy(),
        )
        .await
        .unwrap_err();
        assert!(format!("{error:#}").contains("failed to create the initial checkpoint"));
        assert!(
            !backend
                .published_at_initial_checkpoint
                .load(std::sync::atomic::Ordering::SeqCst),
            "a failed initial checkpoint must only delete data nobody could write to yet"
        );
        // The published link and the index must not outlive the failed fork.
        assert!(tokio::fs::symlink_metadata(&destination).await.is_err());
        assert!(state.get_by_path(&destination).is_none());
        assert_eq!(state.all_workspaces().len(), 1);
        assert!(
            read_dir_names(&state.state_dir.join(ws_ckpt_common::INDEXES_DIR))
                .await
                .is_empty()
        );
    }

    #[tokio::test]
    async fn tree_shows_lineage_scope_and_rejects_cycles() {
        let temp = tempfile::tempdir().unwrap();
        let (state, _, source_path, fork_path) = fork_fixture(&temp).await;
        let source = source_path.to_string_lossy().to_string();
        let fork_id = match fork(&state, &source, "snap-1", &fork_path.to_string_lossy())
            .await
            .unwrap()
        {
            Response::ForkOk { ws_id, .. } => ws_id,
            other => panic!("expected ForkOk, got {other:?}"),
        };
        let grand_path = temp.path().join("work/grand");
        let grand_id = match fork(
            &state,
            &fork_path.to_string_lossy(),
            FORK_INITIAL_SNAPSHOT_ID,
            &grand_path.to_string_lossy(),
        )
        .await
        .unwrap()
        {
            Response::ForkOk { ws_id, .. } => ws_id,
            other => panic!("expected ForkOk, got {other:?}"),
        };

        let describe = |nodes: &[ws_ckpt_common::WorkspaceTreeNode]| {
            nodes
                .iter()
                .map(|node| (node.ws_id.clone(), node.depth, node.target))
                .collect::<Vec<_>>()
        };

        // Default scope from the grandchild: its parent and itself.
        let response = crate::workspace_tree::tree(&state, &grand_path.to_string_lossy(), false)
            .await
            .unwrap();
        let Response::WorkspaceTreeOk {
            target_ws_id,
            root_ws_id,
            nodes,
            warnings,
        } = response
        else {
            panic!("expected WorkspaceTreeOk, got {response:?}");
        };
        assert_eq!(target_ws_id, grand_id);
        assert_eq!(root_ws_id, fork_id);
        assert!(warnings.is_empty(), "{warnings:?}");
        assert_eq!(
            describe(&nodes),
            vec![(fork_id.clone(), 0, false), (grand_id.clone(), 1, true)]
        );
        assert_eq!(
            nodes[1].source_snapshot_id.as_deref(),
            Some(FORK_INITIAL_SNAPSHOT_ID)
        );
        assert!(nodes[1].source_registered);
        assert_eq!(nodes[1].path, grand_path.display().to_string());

        // Default scope one level up reaches the original root.
        let response = crate::workspace_tree::tree(&state, &fork_path.to_string_lossy(), false)
            .await
            .unwrap();
        let Response::WorkspaceTreeOk {
            nodes, warnings, ..
        } = response
        else {
            panic!("expected WorkspaceTreeOk");
        };
        assert!(warnings.is_empty(), "{warnings:?}");
        assert_eq!(
            describe(&nodes),
            vec![
                ("ws-source".to_string(), 0, false),
                (fork_id.clone(), 1, true),
                (grand_id.clone(), 2, false),
            ]
        );

        // --all walks to the registered root from any descendant.
        let response = crate::workspace_tree::tree(&state, &grand_path.to_string_lossy(), true)
            .await
            .unwrap();
        let Response::WorkspaceTreeOk {
            root_ws_id,
            nodes,
            warnings,
            ..
        } = response
        else {
            panic!("expected WorkspaceTreeOk");
        };
        assert_eq!(root_ws_id, "ws-source");
        assert!(warnings.is_empty(), "{warnings:?}");
        assert_eq!(
            describe(&nodes),
            vec![
                ("ws-source".to_string(), 0, false),
                (fork_id.clone(), 1, false),
                (grand_id.clone(), 2, true),
            ]
        );

        // A corrupted record that points back up the chain is reported, not
        // rendered as an endless tree.
        let now = chrono::Utc::now();
        let cycle = ForkOrigin {
            source_ws_id: fork_id.clone(),
            source_snapshot_id: "snap-1".to_string(),
            source_snapshot_uuid: None,
            initial_snapshot_uuid: None,
            created_at: now,
            reconnected_from: None,
        };
        tokio::fs::create_dir_all(state.index_dir("ws-source"))
            .await
            .unwrap();
        tokio::fs::write(
            state.index_dir("ws-source").join(FORK_ORIGIN_FILE),
            serde_json::to_vec(&cycle).unwrap(),
        )
        .await
        .unwrap();
        match crate::workspace_tree::tree(&state, &grand_path.to_string_lossy(), true)
            .await
            .unwrap()
        {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InternalError);
                assert!(message.contains("cycle"), "{message}");
            }
            other => panic!("expected cycle error, got {other:?}"),
        }

        match crate::workspace_tree::tree(&state, "/work/missing", false)
            .await
            .unwrap()
        {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            other => panic!("expected WorkspaceNotFound, got {other:?}"),
        }
    }

    // ── Stub backend: records recover_workspace calls; other methods panic ──
    struct RecorderStubBackend {
        data_root_path: PathBuf,
        snapshots_root_path: PathBuf,
        recover_calls: std::sync::atomic::AtomicUsize,
        init_calls: std::sync::atomic::AtomicUsize,
        fork_calls: std::sync::atomic::AtomicUsize,
        fail_recover: std::sync::atomic::AtomicBool,
        fail_fork: std::sync::atomic::AtomicBool,
        fail_initial_snapshot: std::sync::atomic::AtomicBool,
        /// Destination a test wants watched while the initial checkpoint is made.
        publish_probe: std::sync::Mutex<Option<PathBuf>>,
        /// Whether that destination already resolved at checkpoint time.
        published_at_initial_checkpoint: std::sync::atomic::AtomicBool,
        pause_migration: bool,
        restore_live_directory: bool,
        recover_leftovers: Vec<String>,
        init_progress: tokio::sync::Semaphore,
        init_continue: tokio::sync::Semaphore,
        /// Pause inside `fork` so a test can inspect what the call holds.
        pause_fork: std::sync::atomic::AtomicBool,
        fork_progress: tokio::sync::Semaphore,
        fork_continue: tokio::sync::Semaphore,
    }

    impl RecorderStubBackend {
        fn new() -> Self {
            Self {
                data_root_path: PathBuf::from("/tmp/stub-data"),
                snapshots_root_path: PathBuf::from("/tmp/stub-snapshots"),
                recover_calls: std::sync::atomic::AtomicUsize::new(0),
                init_calls: std::sync::atomic::AtomicUsize::new(0),
                fork_calls: std::sync::atomic::AtomicUsize::new(0),
                fail_recover: std::sync::atomic::AtomicBool::new(false),
                fail_fork: std::sync::atomic::AtomicBool::new(false),
                fail_initial_snapshot: std::sync::atomic::AtomicBool::new(false),
                publish_probe: std::sync::Mutex::new(None),
                published_at_initial_checkpoint: std::sync::atomic::AtomicBool::new(false),
                pause_migration: false,
                restore_live_directory: false,
                recover_leftovers: Vec::new(),
                init_progress: tokio::sync::Semaphore::new(0),
                init_continue: tokio::sync::Semaphore::new(0),
                pause_fork: std::sync::atomic::AtomicBool::new(false),
                fork_progress: tokio::sync::Semaphore::new(0),
                fork_continue: tokio::sync::Semaphore::new(0),
            }
        }
        fn recover_call_count(&self) -> usize {
            self.recover_calls.load(std::sync::atomic::Ordering::SeqCst)
        }
    }

    #[async_trait::async_trait]
    impl StorageBackend for RecorderStubBackend {
        fn backend_type(&self) -> ws_ckpt_common::backend::BackendType {
            ws_ckpt_common::backend::BackendType::BtrfsBase
        }
        fn data_root(&self) -> &std::path::Path {
            &self.data_root_path
        }
        fn snapshots_root(&self) -> &std::path::Path {
            &self.snapshots_root_path
        }
        fn snapshot_uuid(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<[u8; 16]> {
            use std::os::unix::fs::MetadataExt;
            let meta = std::fs::metadata(self.snapshots_root().join(ws_id).join(snapshot_id))?;
            Ok(u128::from(meta.ino()).to_le_bytes())
        }
        async fn recover_workspace(
            &self,
            ws_id: &str,
            original: &str,
        ) -> anyhow::Result<Vec<String>> {
            self.recover_calls
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            anyhow::ensure!(
                !self.fail_recover.load(std::sync::atomic::Ordering::SeqCst),
                "backend refused recovery"
            );
            if self.restore_live_directory {
                tokio::fs::remove_file(original).await?;
                tokio::fs::rename(self.data_root().join(ws_id), original).await?;
            }
            Ok(self.recover_leftovers.clone())
        }
        async fn init_workspace(
            &self,
            original_path: &str,
            ws_id: &str,
        ) -> anyhow::Result<ws_ckpt_common::WorkspaceInfo> {
            self.init_calls
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            assert!(std::path::Path::new(original_path).is_dir());
            if self.pause_migration {
                let subvol = self.data_root().join(ws_id);
                tokio::fs::create_dir_all(&subvol).await?;
                tokio::fs::create_dir_all(self.snapshots_root().join(ws_id)).await?;
                self.init_progress.add_permits(1);
                self.init_continue.acquire().await?.forget();
                let backup = crate::backends::btrfs_common::backup_path_for(original_path);
                tokio::fs::rename(original_path, &backup).await?;
                self.init_progress.add_permits(1);
                self.init_continue.acquire().await?.forget();
                tokio::fs::copy(
                    std::path::Path::new(&backup).join("payload"),
                    subvol.join("payload"),
                )
                .await?;
                tokio::fs::symlink(&subvol, original_path).await?;
                tokio::fs::remove_dir_all(backup).await?;
            }
            Ok(ws_ckpt_common::WorkspaceInfo {
                ws_id: ws_id.to_string(),
                path: original_path.to_string(),
                snapshot_count: 0,
            })
        }
        async fn create_snapshot(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<()> {
            if snapshot_id == FORK_INITIAL_SNAPSHOT_ID {
                // Records whether a reader could already reach the fork while
                // its initial checkpoint was still being made.
                let probe = self.publish_probe.lock().unwrap().clone();
                if let Some(probe) = probe {
                    self.published_at_initial_checkpoint.store(
                        probe.try_exists().unwrap_or(false),
                        std::sync::atomic::Ordering::SeqCst,
                    );
                }
            }
            if snapshot_id == FORK_INITIAL_SNAPSHOT_ID
                && self
                    .fail_initial_snapshot
                    .load(std::sync::atomic::Ordering::SeqCst)
            {
                anyhow::bail!("injected initial-checkpoint failure");
            }
            let snapshot = self.snapshots_root().join(ws_id).join(snapshot_id);
            tokio::fs::create_dir(&snapshot).await?;
            tokio::fs::copy(
                self.data_root().join(ws_id).join("payload"),
                snapshot.join("payload"),
            )
            .await?;
            Ok(())
        }
        async fn rollback(&self, _: &str, _: &str) -> anyhow::Result<PathBuf> {
            unimplemented!()
        }
        async fn delete_snapshot(&self, _: &str, _: &str) -> anyhow::Result<()> {
            unimplemented!()
        }
        async fn diff(
            &self,
            _: &str,
            _: &str,
            _: Option<&str>,
        ) -> anyhow::Result<Vec<ws_ckpt_common::DiffEntry>> {
            unimplemented!()
        }
        async fn cleanup_snapshots(
            &self,
            _: &str,
            _: &[String],
        ) -> anyhow::Result<Vec<(String, ws_ckpt_common::backend::SnapshotDeleteOutcome)>> {
            unimplemented!()
        }
        async fn fork(
            &self,
            ws_id: &str,
            snapshot_id: &str,
            new_ws_id: &str,
        ) -> anyhow::Result<()> {
            self.fork_calls
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            if self.fail_fork.load(std::sync::atomic::Ordering::SeqCst) {
                anyhow::bail!("injected fork failure");
            }
            if self.pause_fork.load(std::sync::atomic::Ordering::SeqCst) {
                self.fork_progress.add_permits(1);
                let _ = self.fork_continue.acquire().await;
            }
            let source = self.snapshots_root().join(ws_id).join(snapshot_id);
            assert!(source.is_dir(), "source snapshot is missing: {source:?}");
            let target = self.data_root().join(new_ws_id);
            tokio::fs::create_dir_all(&target).await?;
            tokio::fs::copy(source.join("payload"), target.join("payload")).await?;
            Ok(())
        }
        async fn gc_generations(
            &self,
            _: &str,
        ) -> anyhow::Result<ws_ckpt_common::backend::GcResult> {
            unimplemented!()
        }
        async fn check_environment(
            &self,
        ) -> anyhow::Result<ws_ckpt_common::backend::EnvironmentStatus> {
            unimplemented!()
        }
        async fn get_usage(&self) -> anyhow::Result<(u64, u64)> {
            unimplemented!()
        }
    }

    #[tokio::test]
    async fn init_authorized_rejects_post_check_target_swap() {
        use std::os::unix::fs::MetadataExt;

        let dir = tempfile::tempdir().unwrap();
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            dir.path().join("data"),
            dir.path().join("test.img"),
        ));
        let state = Arc::new(DaemonState::new(
            ws_ckpt_common::DaemonConfig::default(),
            backend,
            dir.path().join("state"),
        ));

        let parent = dir.path().join("user-home");
        let ws = parent.join("project");
        std::fs::create_dir_all(&ws).unwrap();
        let canon = std::fs::canonicalize(&ws).unwrap();
        let meta = std::fs::symlink_metadata(&canon).unwrap();
        let parent_meta = std::fs::symlink_metadata(canon.parent().unwrap()).unwrap();
        let auth = InitAuthorization::Pinned(AuthorizedInitTarget {
            peer_uid: meta.uid(),
            canonical_path: canon.clone(),
            target_dev: meta.dev(),
            target_ino: meta.ino(),
            parent_dev: Some(parent_meta.dev()),
            parent_ino: Some(parent_meta.ino()),
        });

        // Swap the directory after pre-dispatch authorization with a symlink to a different dir.
        let other = dir.path().join("other-dir");
        std::fs::create_dir_all(&other).unwrap();
        std::fs::remove_dir(&ws).unwrap();
        std::os::unix::fs::symlink(&other, &ws).unwrap();

        let resp = init_authorized(&state, &ws.to_string_lossy(), Some(&auth))
            .await
            .unwrap();
        assert!(
            matches!(
                resp,
                Response::Error {
                    code: ErrorCode::PermissionDenied,
                    ..
                }
            ),
            "post-check symlink swap must be rejected with PermissionDenied, got {resp:?}"
        );
    }

    #[tokio::test]
    async fn adopt_existing_subvol_propagates_owner_backfill_save_failure() {
        let dir = tempfile::tempdir().unwrap();
        let data_root = dir.path().join("data");
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            data_root.clone(),
            dir.path().join("test.img"),
        ));
        let state = Arc::new(DaemonState::new(
            ws_ckpt_common::DaemonConfig::default(),
            backend,
            dir.path().join("state"),
        ));

        let ws_id = "ws-adopt-fail";
        let live = state.backend.data_root().join(ws_id);
        let snap_bucket = state.backend.snapshots_root().join(ws_id);
        std::fs::create_dir_all(&live).unwrap();
        std::fs::create_dir_all(&snap_bucket).unwrap();

        let reg_link = dir.path().join("user-ws");
        std::os::unix::fs::symlink(&live, &reg_link).unwrap();

        // Block `index_store::save(&snap_dir, &index)` using the shared
        // atomic rename failure hook (works identically for root and non-root).
        let snap_dir = state.index_dir(ws_id);
        let index_path = snap_dir.join(ws_ckpt_common::INDEX_FILE);
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(&index_path);

        let err = adopt_existing_subvol(&state, ws_id, reg_link)
            .await
            .expect_err("backfill save failure must propagate instead of returning InitOk");
        assert!(
            err.to_string().contains("owner_uid"),
            "unexpected error: {err:#}"
        );
        assert!(
            state.get_by_wsid(ws_id).is_none(),
            "workspace must not be registered when owner_uid backfill fails to persist"
        );
    }

    #[tokio::test]
    async fn init_and_recover_enforce_peer_uid_under_init_lock() {
        use std::os::unix::fs::MetadataExt;

        let dir = tempfile::tempdir().unwrap();
        let state = Arc::new(DaemonState::new(
            test_config(),
            test_backend(),
            dir.path().join("state"),
        ));

        let parent = dir.path().join("victim");
        let ws = parent.join("proj");
        let bak = parent.join("proj.pre-init-bak");
        std::fs::create_dir_all(&bak).unwrap();
        std::fs::write(bak.join("secret.txt"), "keep").unwrap();
        let owner_uid = std::fs::symlink_metadata(&bak).unwrap().uid();
        let wrong_uid = if owner_uid == 65_534 { 65_533 } else { 65_534 };

        let unseen = InitAuthorization::NonRootUnseen {
            peer_uid: wrong_uid,
        };
        assert!(matches!(
            init_authorized(&state, &ws.to_string_lossy(), Some(&unseen))
                .await
                .unwrap(),
            Response::Error {
                code: ErrorCode::PermissionDenied,
                ..
            }
        ));
        assert!(bak.join("secret.txt").is_file());

        // Registered & legacy workspaces recheck owner_uid under init_lock.
        let reg_ws = dir.path().join("reg-ws");
        std::fs::create_dir(&reg_ws).unwrap();
        let mut idx = SnapshotIndex::new(reg_ws.clone());
        idx.owner_uid = None;
        state
            .register_workspace("ws-legacy".to_string(), reg_ws, idx)
            .unwrap();
        assert!(matches!(
            recover_workspace(&state, "ws-legacy", Some(wrong_uid))
                .await
                .unwrap(),
            Response::Error {
                code: ErrorCode::PermissionDenied,
                ..
            }
        ));
    }

    #[tokio::test]
    async fn recovering_intermediate_fork_after_root_recovery_detaches_children() {
        let temp = tempfile::tempdir().unwrap();
        let (state, _backend, source_path, _) = fork_fixture(&temp).await;
        let (source, b, b_id, c_id) = fork_chain(&temp, &state, &source_path).await;
        let c_path = state
            .get_by_wsid(&c_id)
            .unwrap()
            .read()
            .await
            .path
            .to_string_lossy()
            .to_string();

        // Recover root A first, leaving B pointing to an unregistered source.
        assert!(matches!(
            recover_workspace(&state, &source, None).await.unwrap(),
            Response::RecoverOk { .. }
        ));
        assert!(state.get_by_wsid("ws-source").is_none());

        // Recovering intermediate fork B must detach C rather than failing
        // with "cannot reconnect C to ws-source".
        assert!(matches!(
            recover_workspace(&state, &b, None).await.unwrap(),
            Response::RecoverOk { .. }
        ));
        assert!(state.get_by_wsid(&b_id).is_none());

        let origin = crate::lineage::origin(&state, &c_id)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(origin.source_ws_id, b_id);
        assert!(origin.reconnected_from.is_none());

        let Response::WorkspaceTreeOk {
            root_ws_id,
            nodes,
            warnings,
            ..
        } = crate::workspace_tree::tree(&state, &c_path, true)
            .await
            .unwrap()
        else {
            panic!("expected workspace tree")
        };
        assert_eq!(root_ws_id, c_id);
        assert_eq!(nodes.len(), 1);
        assert!(!nodes[0].source_registered);
        assert!(warnings
            .iter()
            .any(|w| w.contains(&format!("source {b_id} is not registered"))));

        // Completing batch teardown in worst-case root-first order [A, B, C]
        // now recovers C cleanly too.
        assert!(matches!(
            recover_workspace(&state, &c_path, None).await.unwrap(),
            Response::RecoverOk { .. }
        ));
        assert!(state.all_workspaces().is_empty());
    }

    #[tokio::test]
    async fn unregistering_detached_intermediate_fork_after_root_recovery_detaches_children() {
        let temp = tempfile::tempdir().unwrap();
        let (state, backend, source_path, _) = fork_fixture(&temp).await;
        let (source, b, b_id, c_id) = fork_chain(&temp, &state, &source_path).await;

        assert!(matches!(
            recover_workspace(&state, &source, None).await.unwrap(),
            Response::RecoverOk { .. }
        ));

        // Detach B (remove its live subvolume and symlink) so unregister is the
        // only cleanup path.
        tokio::fs::remove_dir_all(backend.data_root().join(&b_id))
            .await
            .unwrap();
        tokio::fs::remove_file(&b).await.unwrap();

        assert!(matches!(
            unregister_missing_workspace(&state, &b_id).await.unwrap(),
            Response::UnregisterOk { .. }
        ));
        assert!(state.get_by_wsid(&b_id).is_none());

        let origin = crate::lineage::origin(&state, &c_id)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(origin.source_ws_id, b_id);
        assert!(origin.reconnected_from.is_none());
    }

    #[tokio::test]
    async fn recovering_middle_of_detached_subtree_still_reconnects_to_registered_parent() {
        let temp = tempfile::tempdir().unwrap();
        let (state, _backend, source_path, _) = fork_fixture(&temp).await;
        let (source, _b, b_id, c_id) = fork_chain(&temp, &state, &source_path).await;
        let c_path = state
            .get_by_wsid(&c_id)
            .unwrap()
            .read()
            .await
            .path
            .to_string_lossy()
            .to_string();
        let d_dest = temp.path().join("fork-d");
        let d_id = fork_ok_id(
            fork(
                &state,
                &c_path,
                FORK_INITIAL_SNAPSHOT_ID,
                &d_dest.to_string_lossy(),
            )
            .await
            .unwrap(),
        );

        // Recover root A so B -> C -> D becomes a detached registered subtree.
        assert!(matches!(
            recover_workspace(&state, &source, None).await.unwrap(),
            Response::RecoverOk { .. }
        ));

        // Recovering C still has registered parent B, so D must reconnect to B.
        assert!(matches!(
            recover_workspace(&state, &c_path, None).await.unwrap(),
            Response::RecoverOk { .. }
        ));
        let d_origin = crate::lineage::origin(&state, &d_id)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(d_origin.source_ws_id, b_id);
        assert_eq!(
            d_origin.reconnected_from,
            Some(ForkHop {
                ws_id: c_id,
                snapshot_id: FORK_INITIAL_SNAPSHOT_ID.to_string(),
            })
        );
    }

    #[tokio::test]
    async fn delete_action_and_cycle_guards_still_reject_missing_grandparent_or_cycles() {
        use crate::lineage::MissingGrandparent;
        use ws_ckpt_common::WorkspaceAction;

        let temp = tempfile::tempdir().unwrap();
        let (state, _backend, source_path, _) = fork_fixture(&temp).await;
        let (source, b, b_id, c_id) = fork_chain(&temp, &state, &source_path).await;

        assert!(matches!(
            recover_workspace(&state, &source, None).await.unwrap(),
            Response::RecoverOk { .. }
        ));

        // Reject policy (used by workspace delete) still refuses missing grandparent.
        let err = crate::lineage::stage(&state, &b_id, MissingGrandparent::Reject)
            .await
            .err()
            .expect("Reject policy must fail when grandparent is unregistered");
        assert!(format!("{err:#}").contains("cannot reconnect"), "{err:#}");

        let manage_err =
            crate::workspace_actions::manage(&state, &b, WorkspaceAction::Delete, None, Some(0))
                .await
                .expect_err("workspace delete must still reject missing ancestor");
        assert!(
            format!("{manage_err:#}").contains("missing ancestor"),
            "unexpected delete error: {manage_err:#}"
        );

        // 2-cycle (B -> C -> B) fails closed under both Detach and Reject.
        let mut b_origin = crate::lineage::origin(&state, &b_id)
            .await
            .unwrap()
            .unwrap();
        b_origin.source_ws_id = c_id.clone();
        write_fork_origin(&state.index_dir(&b_id), &b_origin)
            .await
            .unwrap();
        for policy in [MissingGrandparent::Reject, MissingGrandparent::Detach] {
            let err = crate::lineage::stage(&state, &b_id, policy)
                .await
                .err()
                .expect("2-cycle must fail closed");
            assert!(format!("{err:#}").contains("cannot reconnect"), "{err:#}");
        }

        // 3-cycle (parent edges C -> B -> A -> C, all registered) fails closed under both policies.
        let temp3 = tempfile::tempdir().unwrap();
        let (state3, _backend3, src3, _) = fork_fixture(&temp3).await;
        let (_, _, b3, c3) = fork_chain(&temp3, &state3, &src3).await;
        let c3_origin = crate::lineage::origin(&state3, &c3).await.unwrap().unwrap();
        let a_cycle_origin = ForkOrigin {
            source_ws_id: c3.clone(),
            source_snapshot_id: FORK_INITIAL_SNAPSHOT_ID.to_string(),
            source_snapshot_uuid: None,
            initial_snapshot_uuid: None,
            created_at: c3_origin.created_at,
            reconnected_from: None,
        };
        write_fork_origin(&state3.index_dir("ws-source"), &a_cycle_origin)
            .await
            .unwrap();
        for policy in [MissingGrandparent::Reject, MissingGrandparent::Detach] {
            let err = crate::lineage::stage(&state3, &b3, policy)
                .await
                .err()
                .expect("3-cycle must fail closed");
            assert!(format!("{err:#}").contains("provenance cycle"), "{err:#}");
        }
        // Surviving child C's provenance and journal state stay unmodified on rejection.
        assert!(!state3.state_dir.join("reconnect.json").exists());
        assert!(!state3.state_dir.join("retired").join(&b3).exists());
        let unchanged = crate::lineage::origin(&state3, &c3).await.unwrap().unwrap();
        assert_eq!(unchanged.source_ws_id, c3_origin.source_ws_id);
        assert!(unchanged.reconnected_from.is_none());
    }
}
