use std::collections::BTreeMap;
use std::ops::Bound::{Excluded, Included, Unbounded};
use std::sync::Arc;

use anyhow::Context;
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use tokio::sync::RwLock;
use tracing::info;
use ws_ckpt_common::{
    encoded_size, ErrorCode, ResolveError, Response, SnapshotEntry, SnapshotListItem, SnapshotMeta,
    SnapshotSummary, MAX_FRAME_SIZE,
};

use std::path::{Path, PathBuf};

use crate::index_store;
use crate::state::{DaemonState, WorkspaceState};

/// Result of [`delete_snapshots_locked`]: per-snapshot outcome, no early bail.
pub(crate) struct CleanupOutcome {
    pub(crate) removed: Vec<String>,
    pub(crate) failed: Vec<(String, String)>,
    pub(crate) index_changed: bool,
}

/// Batch-deletes eligible snapshots while the caller holds `state.lock_wsid(ws_id)`.
///
/// The index stays unchanged during the backend call. Once every outcome is known,
/// one write-lock acquisition prunes absent ordinary records and marks absent evidence.
pub(crate) async fn delete_snapshots_locked(
    state: &DaemonState,
    arc: &Arc<RwLock<WorkspaceState>>,
    ws_id: &str,
    to_remove: &[String],
    label: &str,
) -> CleanupOutcome {
    // Recheck the plan while serialized against every workspace mutation. Pins,
    // missing markers, and prior removals may have changed since selection.
    let requested = {
        let ws = arc.read().await;
        to_remove
            .iter()
            .filter(|id| {
                ws.index
                    .snapshots
                    .get(*id)
                    .is_some_and(|meta| !meta.pinned && !meta.missing)
            })
            .cloned()
            .collect::<Vec<_>>()
    };
    if requested.is_empty() {
        return CleanupOutcome {
            removed: Vec::new(),
            failed: Vec::new(),
            index_changed: false,
        };
    }

    // Keep the workspace RwLock free while the backend performs the batch.
    let batch = state.backend.cleanup_snapshots(ws_id, &requested).await;
    let requested_set: std::collections::HashSet<String> = requested.iter().cloned().collect();
    let mut removed = Vec::new();
    let mut not_found = Vec::new();
    let mut failed = Vec::new();

    use ws_ckpt_common::backend::SnapshotDeleteOutcome as Outcome;
    match batch {
        Ok(report) => {
            let mut reported = std::collections::HashSet::with_capacity(report.len());
            for (snap_id, outcome) in report {
                if !requested_set.contains(snap_id.as_str()) {
                    tracing::warn!(
                        "{}: backend reported unrequested snapshot {}; ignoring",
                        label,
                        snap_id
                    );
                    continue;
                }
                if !reported.insert(snap_id.clone()) {
                    tracing::warn!(
                        "{}: backend reported snapshot {} more than once; ignoring duplicate",
                        label,
                        snap_id
                    );
                    continue;
                }
                match outcome {
                    Outcome::Removed => {
                        info!("{}: removed snapshot {}", label, snap_id);
                        removed.push(snap_id);
                    }
                    Outcome::NotFound => {
                        tracing::warn!(
                            "{}: backend no-op for {} (subvolume absent on disk); marking missing",
                            label,
                            snap_id,
                        );
                        not_found.push(snap_id);
                    }
                    Outcome::Failed(error) => {
                        tracing::warn!(
                            "{}: backend delete failed for {}: {}",
                            label,
                            snap_id,
                            error
                        );
                        failed.push((snap_id, error));
                    }
                }
            }
            for snap_id in requested.iter().filter(|id| !reported.contains(*id)) {
                tracing::warn!(
                    "{}: backend report is missing an entry for {}; leaving index unchanged",
                    label,
                    snap_id
                );
                failed.push((
                    snap_id.clone(),
                    "backend cleanup report did not include this snapshot".to_string(),
                ));
            }
        }
        Err(error) => {
            for snap_id in &requested {
                failed.push((snap_id.clone(), format!("{:#}", error)));
            }
            tracing::warn!(
                "{}: backend batch delete failed for {} snapshot(s): {:#}",
                label,
                requested.len(),
                error
            );
        }
    }

    let index_changed = !removed.is_empty() || !not_found.is_empty();
    if index_changed {
        let mut ws = arc.write().await;
        not_found.retain(|id| {
            if ws.index.governed_evidence.contains_key(id) {
                true
            } else {
                removed.push(id.clone());
                false
            }
        });
        let removed_set = removed.iter().cloned().collect();
        ws.index.prune_chain(&removed_set);
        for id in &removed {
            ws.remove_snapshot(id);
            ws.index.governed_evidence.remove(id);
            ws.index.recovered_orphans.remove(id);
        }
        for id in &not_found {
            if let Some(meta) = ws.index.snapshots.get_mut(id) {
                meta.missing = true;
            }
        }
    }

    CleanupOutcome {
        removed,
        failed,
        index_changed,
    }
}

/// Persists cleanup changes to `index.json` and the manifest.
///
/// Callers retain the workspace mutation mutex through this function, so no
/// newer workspace mutation can be overwritten by this index snapshot.
pub(crate) async fn persist_index_after_cleanup(
    state: &DaemonState,
    arc: &Arc<RwLock<WorkspaceState>>,
    snap_dir: &Path,
    label: &str,
) -> anyhow::Result<()> {
    let index_result = {
        let ws = arc.read().await;
        index_store::save(snap_dir, &ws.index).await
    };
    {
        let mut ws = arc.write().await;
        ws.cleanup_index_pending_persist = index_result.is_err();
    }
    let manifest_result = state.save_manifest().await;

    let mut failures = Vec::new();
    if let Err(e) = index_result {
        tracing::warn!("{}: failed to save index: {:#}", label, e);
        failures.push(format!(
            "failed to save index {}: {:#}",
            snap_dir.join(ws_ckpt_common::INDEX_FILE).display(),
            e
        ));
    }
    if let Err(e) = manifest_result {
        tracing::warn!("{}: save_manifest failed: {:#}", label, e);
        failures.push(format!("save_manifest failed: {:#}", e));
    }
    if failures.is_empty() {
        Ok(())
    } else {
        Err(anyhow::anyhow!(failures.join("; ")))
    }
}

/// Ensure `dir` exists; warn-only because every caller is in a per-ws loop
/// that should continue to the next ws on a single-dir mkdir failure.
pub async fn ensure_index_dir(dir: &PathBuf, label: &str) -> bool {
    if let Err(e) = tokio::fs::create_dir_all(dir).await {
        tracing::warn!(
            "{}: failed to create index directory {:?}: {}",
            label,
            dir,
            e
        );
        return false;
    }
    true
}

pub(crate) fn workspace_not_found(workspace: &str) -> Response {
    Response::Error {
        code: ErrorCode::WorkspaceNotFound,
        message: format!("workspace not found: {}", workspace),
    }
}

/// Returns the reply to send when a workspace cannot be shown to be free of
/// active writes, or `None` when it is safe to go on.
async fn quiescence_refusal(
    state: &DaemonState,
    ws_id: &str,
    registration_path: &Path,
) -> Option<Response> {
    let message = match state
        .check_workspace_quiescent(ws_id, Some(registration_path))
        .await
    {
        crate::state::Quiescence::Safe => return None,
        crate::state::Quiescence::Writing => {
            "Workspace has active write operations. Please wait and retry."
        }
        crate::state::Quiescence::MonitoringUnavailable => {
            "Write monitoring is unavailable (the write watcher is stale and re-arming \
             failed). Please retry after the watcher recovers."
        }
    };
    Some(Response::Error {
        code: ErrorCode::WriteLockConflict,
        message: message.to_string(),
    })
}

pub async fn checkpoint(
    state: &Arc<DaemonState>,
    workspace: &str,
    id: &str,
    message: Option<String>,
    metadata: Option<String>,
    pin: bool,
) -> anyhow::Result<Response> {
    // 1. Resolve workspace (by ID, absolute path, or relative path)
    let arc = match state.resolve_workspace(workspace).await {
        Some(a) => a,
        None => return Ok(workspace_not_found(workspace)),
    };
    let Some((_ws_id, _mutation_guard)) = state.lock_workspace_mutation_if_current(&arc).await
    else {
        return Ok(workspace_not_found(workspace));
    };

    // 1a. Detached-registration guard: refuse before snapshotting the stale subvolume.
    if let Some(resp) = state.detached_registration_error(&arc).await {
        return Ok(resp);
    }

    // 2. Acquire write lock after the mutation mutex.
    let mut ws = arc.write().await;

    // 2a. Check write-lock quiescence (inotify-based). The workspace write
    // lock is held here, so the registration path is handed to the check
    // directly instead of its opportunistic (never-runnable) heal path.
    if let Some(refusal) = quiescence_refusal(state, &ws.ws_id, &ws.path).await {
        return Ok(refusal);
    }

    // 3. Check snapshot ID uniqueness within this workspace
    // Guarded evidence permanently reserves its checkpoint ID. Allowing the
    // legacy endpoint to reuse an ID after cleanup would let historical
    // evidence falsely identify the replacement subvolume as the original.
    if ws.index.snapshots.contains_key(id) || ws.index.governed_evidence.contains_key(id) {
        return Ok(Response::Error {
            code: ErrorCode::SnapshotAlreadyExists,
            message: format!("snapshot id '{}' already exists in workspace", id),
        });
    }
    let snapshot_id = id.to_string();

    // 4. Check if workspace directory is empty
    let is_empty = {
        let mut entries = tokio::fs::read_dir(&ws.path).await?;
        entries.next_entry().await?.is_none()
    };
    if is_empty {
        info!("Workspace {} is empty, skipping snapshot", ws.ws_id);
        return Ok(Response::CheckpointSkipped {
            reason: "Empty workspace, no snapshot created.".to_string(),
        });
    }

    // 5. Disk space: the backend refuses subvolume creation under data or
    //    metadata pressure before any side effect (#7234).

    // 6. Construct paths
    let snap_dir = state.index_dir(&ws.ws_id);
    // make sure index directory exists
    tokio::fs::create_dir_all(&snap_dir).await?;

    // 7. Parse metadata BEFORE the backend creates the subvolume. A parse
    //    failure after `create_snapshot` would strand an on-disk snapshot the
    //    index never records: `list` cannot see it, `delete` answers
    //    SnapshotNotFound, a same-ID retry fails with a raw btrfs EEXIST, and
    //    only a daemon restart adopts it as a pinned recovered orphan. The
    //    guarded V2 path validates metadata first for the same reason.
    let parsed_metadata = match metadata {
        Some(ref s) => Some(serde_json::from_str(s).context("invalid metadata JSON")?),
        None => None,
    };

    // 8. Create readonly snapshot via backend
    state
        .backend
        .create_snapshot(&ws.ws_id, &snapshot_id)
        .await?;

    // 9. Build metadata
    let meta = SnapshotMeta {
        message,
        metadata: parsed_metadata,
        pinned: pin,
        created_at: chrono::Utc::now(),
        missing: false,
        parent_id: ws.index.head.clone(),
        child_ids: vec![ws_ckpt_common::LIVE_CHILD.to_string()],
    };

    // 10. Stage index update (maintain DAG bidirectional pointers)
    let mut next_index = ws.index.clone();
    if let Some(old_head) = next_index.head.clone() {
        if let Some(hm) = next_index.snapshots.get_mut(&old_head) {
            hm.child_ids.retain(|c| c != ws_ckpt_common::LIVE_CHILD);
            hm.child_ids.push(snapshot_id.clone());
        }
    }
    next_index.snapshots.insert(snapshot_id.clone(), meta);
    next_index.head = Some(snapshot_id.clone());

    // 11. Persist index before mutating live in-memory state so a save
    //     failure never leaves a phantom head or drops LIVE_CHILD.
    if let Err(save_error) = index_store::save(&snap_dir, &next_index).await {
        // This writer only returns an error before publishing the index.
        // Release the backend name while the workspace mutation is locked
        // so a retry can use the same snapshot ID.
        if let Err(cleanup_error) = state.backend.delete_snapshot(&ws.ws_id, &snapshot_id).await {
            return Err(save_error.context(format!(
                "could not remove unindexed snapshot {snapshot_id:?} after the index write failed: \
                 {cleanup_error:#}; reconcile the workspace before retrying"
            )));
        }
        return Err(save_error);
    }
    ws.replace_index(next_index);

    // 11a. Release write lock before save_manifest (try_read inside
    //      collect_workspace_entries would fail while write lock is held)
    drop(ws);

    // 11b. Save manifest
    if let Err(e) = state.save_manifest().await {
        tracing::warn!("save_manifest failed after checkpoint: {:#}", e);
    }

    // 12. Return success
    Ok(Response::CheckpointOk { snapshot_id })
}

pub async fn rollback(
    state: &Arc<DaemonState>,
    workspace: &str,
    to: Option<&str>,
    num_ancestors: Option<u32>,
) -> anyhow::Result<Response> {
    // 1. Resolve workspace
    let arc = match state.resolve_workspace(workspace).await {
        Some(a) => a,
        None => return Ok(workspace_not_found(workspace)),
    };
    let Some((_ws_id, _mutation_guard)) = state.lock_workspace_mutation_if_current(&arc).await
    else {
        return Ok(workspace_not_found(workspace));
    };

    // 1a. Detached-registration guard: without it a rollback "succeeds" on the
    // stale subvolume while the user's replacement directory never changes.
    if let Some(resp) = state.detached_registration_error(&arc).await {
        return Ok(resp);
    }

    // 2. Read lock: grab workspace path for /proc scan
    let ws_path_str = {
        let ws = arc.read().await;
        ws.index.workspace_path.to_string_lossy().to_string()
    };

    // 3. cwd guard outside lock — /proc scan may be slow
    if let Some(resp) = crate::util::guard_cwd_occupants(&ws_path_str).await {
        return Ok(resp);
    }

    // 4. Write lock: validate snapshot + execute rollback
    let mut ws = arc.write().await;

    let resolved_id = match resolve_rollback_target(&ws.index, to, num_ancestors) {
        Ok(id) => id,
        Err(resp) => return Ok(*resp),
    };

    if let Err(resp) = reject_missing_snapshot(&ws.index, &resolved_id) {
        return Ok(*resp);
    }

    // 4a. Swapping the live subvolume under an active writer strands its open
    // files on the old subvolume and loses those writes, so refuse like
    // checkpoint and guarded rollback do.
    if let Some(refusal) = quiescence_refusal(state, &ws.ws_id, &ws.path).await {
        return Ok(refusal);
    }

    // 5. Rollback via backend (includes warmup, snapshot, cleanup)
    let pause = crate::fs_watcher::WorkspaceWatcher::pause_for_rollback(&ws.path)?;
    state
        .rollback_with_watcher(&ws.ws_id, &ws.path, &resolved_id, pause)
        .await?;

    // 6. Update head + migrate LIVE_CHILD
    if let Some(old_head) = ws.index.head.clone() {
        if let Some(hm) = ws.index.snapshots.get_mut(&old_head) {
            hm.child_ids.retain(|c| c != ws_ckpt_common::LIVE_CHILD);
        }
    }
    if let Some(hm) = ws.index.snapshots.get_mut(&resolved_id) {
        if !hm
            .child_ids
            .contains(&ws_ckpt_common::LIVE_CHILD.to_string())
        {
            hm.child_ids.push(ws_ckpt_common::LIVE_CHILD.to_string());
        }
    }
    ws.index.head = Some(resolved_id.clone());
    let snap_dir = state.index_dir(&ws.ws_id);
    if let Err(e) = crate::index_store::save(&snap_dir, &ws.index).await {
        tracing::warn!(
            "rollback index save failed (in-memory state is correct): {:#}",
            e
        );
    }

    Ok(Response::RollbackOk {
        from: ws.ws_id.clone(),
        to: resolved_id,
    })
}

/// Preview the file changes a rollback would apply without replacing the live workspace.
pub async fn rollback_preview(
    state: &Arc<DaemonState>,
    workspace: &str,
    to: Option<&str>,
    num_ancestors: Option<u32>,
) -> anyhow::Result<Response> {
    let arc = match state.resolve_workspace(workspace).await {
        Some(a) => a,
        None => return Ok(workspace_not_found(workspace)),
    };
    let Some((_ws_id, _mutation_guard)) = state.lock_workspace_mutation_if_current(&arc).await
    else {
        return Ok(workspace_not_found(workspace));
    };

    // Detached-registration guard: a preview of a rollback the user will never see.
    if let Some(resp) = state.detached_registration_error(&arc).await {
        return Ok(resp);
    }

    let (ws_id, resolved_id) = {
        let ws = arc.read().await;
        let id = match resolve_rollback_target(&ws.index, to, num_ancestors) {
            Ok(id) => id,
            Err(resp) => return Ok(*resp),
        };
        if let Err(resp) = reject_missing_snapshot(&ws.index, &id) {
            return Ok(*resp);
        }
        (ws.ws_id.clone(), id)
    };

    let changes = state.backend.diff(&ws_id, &resolved_id, None).await?;

    Ok(Response::RollbackPreviewOk {
        to: resolved_id,
        changes,
    })
}

fn resolve_rollback_target(
    index: &ws_ckpt_common::SnapshotIndex,
    to: Option<&str>,
    num_ancestors: Option<u32>,
) -> Result<String, Box<Response>> {
    if let Some(n) = num_ancestors {
        // The ancestor walk returns index keys verbatim: an index poisoned
        // before the id guard existed can carry a rejected id (`__live__`,
        // `..`) at its head or mid-chain, and the selected key drives the
        // same backend join as a name-resolved one — so it re-passes the
        // full id validation too.
        let (id, _) = index.ancestor(n as usize).map_err(|e| {
            Box::new(Response::Error {
                code: ErrorCode::SnapshotNotFound,
                message: e.to_string(),
            })
        })?;
        if let Err(reason) = ws_ckpt_common::validate_snapshot_id(id) {
            return Err(Box::new(Response::Error {
                code: ErrorCode::InvalidPath,
                message: format!("ancestor selection resolved to a rejected id: {reason}"),
            }));
        }
        return Ok(id.clone());
    }

    if let Some(target) = to {
        return resolve_snapshot_id(index, target)
            .map_err(|err| Box::new(snapshot_resolve_error_response(target, err)));
    }

    Err(Box::new(Response::Error {
        code: ErrorCode::SnapshotNotFound,
        message: "either --snapshot or --num-ancestors must be specified".to_string(),
    }))
}

fn reject_missing_snapshot(
    index: &ws_ckpt_common::SnapshotIndex,
    snapshot_id: &str,
) -> Result<(), Box<Response>> {
    if index.snapshots.get(snapshot_id).is_some_and(|s| s.missing) {
        return Err(Box::new(Response::Error {
            code: ErrorCode::SnapshotNotFound,
            message: format!(
                "Snapshot '{}' is unavailable: subvolume is missing",
                snapshot_id
            ),
        }));
    }

    Ok(())
}

/// Warm up snapshot metadata cache — forwards to backends::btrfs_common.
pub async fn warmup_snapshot_metadata(snap_path: &Path) {
    crate::backends::btrfs_common::warmup_snapshot_metadata(snap_path).await;
}

/// List all snapshots for a workspace, sorted by created_at ascending.
pub async fn list_snapshots(
    state: &Arc<DaemonState>,
    workspace: &str,
    orphans_only: bool,
) -> anyhow::Result<Response> {
    let arc = match state.resolve_workspace(workspace).await {
        Some(a) => a,
        None => return Ok(workspace_not_found(workspace)),
    };

    // Detached-registration guard: the listed snapshots belong to a subvolume
    // the registered path no longer exposes to the user.
    if let Some(resp) = state.detached_registration_error(&arc).await {
        return Ok(resp);
    }

    let ws = arc.read().await;
    let ws_path = ws.index.workspace_path.to_string_lossy().to_string();
    let mut snapshots: Vec<(String, SnapshotMeta)> = ws
        .index
        .snapshots
        .iter()
        .filter(|(id, _)| !orphans_only || ws.index.recovered_orphans.contains(*id))
        .map(|(id, meta)| (id.clone(), meta.clone()))
        .collect();

    // Sort by created_at ascending
    snapshots.sort_by_key(|a| a.1.created_at);

    let snapshot_entries: Vec<SnapshotEntry> = snapshots
        .into_iter()
        .map(|(id, meta)| SnapshotEntry {
            id,
            workspace: ws_path.clone(),
            meta,
        })
        .collect();

    Ok(Response::ListOk {
        snapshots: snapshot_entries,
    })
}

/// List snapshots across all registered workspaces, sorted by created_at ascending.
pub async fn list_all_snapshots(
    state: &Arc<DaemonState>,
    orphans_only: bool,
) -> anyhow::Result<Response> {
    let all_ws = state.all_workspaces();
    let mut all_entries: Vec<SnapshotEntry> = Vec::new();

    for arc in all_ws {
        let ws = arc.read().await;
        let ws_path = ws.index.workspace_path.to_string_lossy().to_string();
        for (id, meta) in &ws.index.snapshots {
            if orphans_only && !ws.index.recovered_orphans.contains(id) {
                continue;
            }
            all_entries.push(SnapshotEntry {
                id: id.clone(),
                workspace: ws_path.clone(),
                meta: meta.clone(),
            });
        }
    }

    // Sort by created_at ascending
    all_entries.sort_by_key(|a| a.meta.created_at);

    Ok(Response::ListOk {
        snapshots: all_entries,
    })
}

const LIST_CURSOR_VERSION: u8 = 1;
const REVERSE_LIST_CURSOR_VERSION: u8 = 2;
const MAX_CURSOR_LEN: usize = 16 * 1024;
const TARGET_LIST_PAGE_SIZE: u64 = 1024 * 1024;

/// Stable list order shared by runtime keys and serialized cursor bounds.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub(crate) struct ListKey {
    /// Creation time is the primary chronological ordering field.
    pub(crate) created_at: DateTime<Utc>,
    /// Workspace identity breaks creation-time ties across workspaces.
    pub(crate) workspace_id: String,
    /// Snapshot identity makes the order total within a workspace.
    pub(crate) snapshot_id: String,
}

#[derive(Debug, Serialize, Deserialize)]
struct ListCursor {
    version: u8,
    scope: Option<String>,
    orphans_only: bool,
    after: ListKey,
    // Preserve the original cursor field name. Reverse pages use a lower bound.
    #[serde(rename = "upper")]
    boundary: ListKey,
}

fn cursor_version(reverse: bool) -> u8 {
    if reverse {
        REVERSE_LIST_CURSOR_VERSION
    } else {
        LIST_CURSOR_VERSION
    }
}

fn list_precedes(left: &ListKey, right: &ListKey, reverse: bool) -> bool {
    if reverse {
        left > right
    } else {
        left < right
    }
}

fn encode_list_cursor(
    scope: Option<String>,
    after: ListKey,
    boundary: ListKey,
    orphans_only: bool,
    reverse: bool,
) -> String {
    hex::encode(
        serde_json::to_vec(&ListCursor {
            version: cursor_version(reverse),
            scope,
            orphans_only,
            after,
            boundary,
        })
        .expect("list cursor fields are serializable"),
    )
}

fn decode_list_cursor(
    raw: &str,
    scope: &Option<String>,
    orphans_only: bool,
    reverse: bool,
) -> Result<ListCursor, String> {
    if raw.len() > MAX_CURSOR_LEN {
        return Err("list cursor is too long".to_string());
    }
    let bytes = hex::decode(raw).map_err(|_| "list cursor is not valid".to_string())?;
    let cursor: ListCursor =
        serde_json::from_slice(&bytes).map_err(|_| "list cursor is not valid".to_string())?;
    if cursor.version != cursor_version(reverse) {
        return Err("list cursor version or sort direction does not match the request".to_string());
    }
    if &cursor.scope != scope || cursor.orphans_only != orphans_only {
        return Err("list cursor does not match the requested workspace scope".to_string());
    }
    if list_precedes(&cursor.boundary, &cursor.after, reverse) {
        return Err("list cursor bounds are invalid".to_string());
    }
    Ok(cursor)
}

fn list_meta_matches_key(meta: &SnapshotMeta, key: &ListKey) -> bool {
    meta.created_at == key.created_at
}

fn page_error(message: impl Into<String>) -> Response {
    Response::Error {
        code: ErrorCode::InternalError,
        message: message.into(),
    }
}

/// Read one cursor page without cloning the complete global snapshot index.
pub async fn list_snapshot_page(
    state: &Arc<DaemonState>,
    workspace: Option<&str>,
    limit: usize,
    raw_cursor: Option<&str>,
    orphans_only: bool,
    reverse: bool,
) -> anyhow::Result<Response> {
    let arcs = if let Some(workspace) = workspace {
        let Some(arc) = state.resolve_workspace(workspace).await else {
            return Ok(workspace_not_found(workspace));
        };
        if let Some(resp) = state.detached_registration_error(&arc).await {
            return Ok(resp);
        }
        vec![arc]
    } else {
        state.all_workspaces()
    };

    let scope = if workspace.is_some() {
        let ws = arcs[0].read().await;
        Some(ws.ws_id.clone())
    } else {
        None
    };
    let decoded = match raw_cursor {
        Some(raw) => match decode_list_cursor(raw, &scope, orphans_only, reverse) {
            Ok(cursor) => Some(cursor),
            Err(message) => return Ok(page_error(message)),
        },
        None => None,
    };
    let after = decoded.as_ref().map(|cursor| &cursor.after);
    let cursor_boundary = decoded.as_ref().map(|cursor| &cursor.boundary);
    let bounds = if reverse {
        (
            cursor_boundary.map_or(Unbounded, Included),
            after.map_or(Unbounded, Excluded),
        )
    } else {
        (
            after.map_or(Unbounded, Excluded),
            cursor_boundary.map_or(Unbounded, Included),
        )
    };
    // Seek directly past the cursor in each workspace's runtime order. Keep
    // only limit + 1 identities globally; metadata is cloned during assembly.
    let candidate_cap = limit.saturating_add(1);
    let mut candidates: BTreeMap<ListKey, Arc<RwLock<WorkspaceState>>> = BTreeMap::new();
    let mut observed_boundary: Option<ListKey> = None;
    for arc in arcs {
        let ws = arc.read().await;
        if orphans_only && ws.index.recovered_orphans.is_empty() {
            continue;
        }
        let eligible =
            |key: &&ListKey| !orphans_only || ws.index.recovered_orphans.contains(&key.snapshot_id);
        // Record the last key in this direction from the actual index. Wall
        // clock time cannot bound existing snapshots after a clock correction.
        if cursor_boundary.is_none() {
            let mut keys = ws.snapshot_keys().iter();
            let boundary = if reverse {
                keys.find(eligible)
            } else {
                keys.rev().find(eligible)
            };
            if let Some(key) = boundary {
                if observed_boundary
                    .as_ref()
                    .is_none_or(|current| list_precedes(current, key, reverse))
                {
                    observed_boundary = Some(key.clone());
                }
            }
        }
        let mut range = ws.snapshot_keys().range(bounds);
        for key in std::iter::from_fn(|| {
            if reverse {
                range.next_back()
            } else {
                range.next()
            }
        }) {
            if candidates.len() == candidate_cap {
                let last = if reverse {
                    candidates.first_key_value()
                } else {
                    candidates.last_key_value()
                };
                if last.is_some_and(|(last, _)| !list_precedes(key, last, reverse)) {
                    break;
                }
            }
            if orphans_only && !ws.index.recovered_orphans.contains(&key.snapshot_id) {
                continue;
            }
            candidates.insert(key.clone(), Arc::clone(&arc));
            if candidates.len() > candidate_cap {
                if reverse {
                    candidates.pop_first();
                } else {
                    candidates.pop_last();
                }
            }
        }
    }

    let Some(boundary) = cursor_boundary.cloned().or(observed_boundary) else {
        return Ok(Response::ListPageOk {
            snapshots: vec![],
            next_cursor: None,
        });
    };

    build_list_page(scope, boundary, limit, candidates, orphans_only, reverse).await
}

async fn build_list_page(
    scope: Option<String>,
    boundary: ListKey,
    limit: usize,
    candidates: BTreeMap<ListKey, Arc<RwLock<WorkspaceState>>>,
    orphans_only: bool,
    reverse: bool,
) -> anyhow::Result<Response> {
    let candidate_count = candidates.len();
    let mut snapshots = Vec::new();
    let mut serialized_items_size = 0_u64;
    let mut last_examined = None;
    let mut stopped_for_budget = false;
    let mut candidates = candidates.into_iter();
    let entries = std::iter::from_fn(|| {
        if reverse {
            candidates.next_back()
        } else {
            candidates.next()
        }
    });
    for (key, arc) in entries.take(limit) {
        let ws = arc.read().await;
        let meta = ws
            .index
            .snapshots
            .get(&key.snapshot_id)
            .filter(|meta| list_meta_matches_key(meta, &key));
        let Some(meta) = meta else {
            // A deleted/recreated candidate must not replace the cursor that
            // was budgeted with an accepted item. Empty pages still advance.
            if snapshots.is_empty() {
                last_examined = Some(key);
            }
            continue;
        };
        let workspace = ws.index.workspace_path.to_string_lossy().to_string();
        let entry = SnapshotListItem::Full(SnapshotEntry {
            id: key.snapshot_id.clone(),
            workspace: workspace.clone(),
            meta: meta.clone(),
        });
        let continuation = encode_list_cursor(
            scope.clone(),
            key.clone(),
            boundary.clone(),
            orphans_only,
            reverse,
        );
        let base_size = encoded_size(&Response::ListPageOk {
            snapshots: vec![],
            next_cursor: Some(continuation),
        })?;
        let entry_size = encoded_size(&entry)?;
        let full_size = base_size
            .checked_add(serialized_items_size)
            .and_then(|size| size.checked_add(entry_size))
            .context("list page size overflow")?;

        if !snapshots.is_empty() && full_size > TARGET_LIST_PAGE_SIZE {
            stopped_for_budget = true;
            break;
        }
        let selected = if full_size > u64::from(MAX_FRAME_SIZE) {
            let summary = SnapshotListItem::Summary(SnapshotSummary {
                id: key.snapshot_id.clone(),
                workspace,
                created_at: meta.created_at,
                pinned: meta.pinned,
                missing: meta.missing,
                omitted_fields: vec![
                    "message".to_string(),
                    "metadata".to_string(),
                    "parent_id".to_string(),
                    "child_ids".to_string(),
                ],
            });
            let summary_item_size = encoded_size(&summary)?;
            let summary_size = base_size
                .checked_add(serialized_items_size)
                .and_then(|size| size.checked_add(summary_item_size))
                .context("list summary page size overflow")?;
            if summary_size > u64::from(MAX_FRAME_SIZE) {
                return Ok(page_error(
                    "snapshot identity and continuation cursor exceed the IPC frame limit",
                ));
            }
            summary
        } else {
            entry
        };
        serialized_items_size = serialized_items_size
            .checked_add(encoded_size(&selected)?)
            .context("list page item size overflow")?;
        snapshots.push(selected);
        last_examined = Some(key);
    }

    let has_more = stopped_for_budget || candidate_count > limit;
    let next_cursor = if has_more {
        last_examined.map(|after| encode_list_cursor(scope, after, boundary, orphans_only, reverse))
    } else {
        None
    };
    let response = Response::ListPageOk {
        snapshots,
        next_cursor,
    };
    if encoded_size(&response)? > u64::from(MAX_FRAME_SIZE) {
        return Ok(page_error(
            "snapshot page and continuation cursor exceed the IPC frame limit",
        ));
    }
    Ok(response)
}

/// Compute diff between two snapshots.
pub async fn diff_snapshots(
    state: &Arc<DaemonState>,
    workspace: &str,
    from: &str,
    to: Option<&str>,
) -> anyhow::Result<Response> {
    let arc = match state.resolve_workspace(workspace).await {
        Some(a) => a,
        None => return Ok(workspace_not_found(workspace)),
    };
    let Some((_ws_id, _mutation_guard)) = state.lock_workspace_mutation_if_current(&arc).await
    else {
        return Ok(workspace_not_found(workspace));
    };

    // Detached-registration guard: the diff would describe a subvolume the
    // registered path no longer exposes to the user.
    if let Some(resp) = state.detached_registration_error(&arc).await {
        return Ok(resp);
    }

    let ws = arc.read().await;

    let from_id = match resolve_snapshot_id(&ws.index, from) {
        Ok(id) => id,
        Err(e) => return Ok(snapshot_resolve_error_response(from, e)),
    };
    let to_id = match to {
        Some(t) => {
            let id = match resolve_snapshot_id(&ws.index, t) {
                Ok(id) => id,
                Err(e) => return Ok(snapshot_resolve_error_response(t, e)),
            };
            Some(id)
        }
        None => None,
    };

    for id in std::iter::once(&from_id).chain(to_id.iter()) {
        if let Err(resp) = reject_missing_snapshot(&ws.index, id) {
            return Ok(*resp);
        }
    }

    let changes = state
        .backend
        .diff(&ws.ws_id, &from_id, to_id.as_deref())
        .await?;

    Ok(Response::DiffOk { changes })
}

/// Resolve a snapshot reference (ID or prefix) to its ID.
///
/// The reference is not necessarily the final id — `__live__` can be the
/// unique prefix of the valid id `__live__backup` — so the dispatcher
/// boundary only rejects shapes no valid id can contain
/// ([`ws_ckpt_common::validate_snapshot_ref`]). The resolved key is what
/// joins paths and drives backend calls, so it re-passes the full
/// [`ws_ckpt_common::validate_snapshot_id`]: a pre-poisoned index key
/// (traversal shape, `..`, reserved marker) must stay unreachable even
/// though an innocuous-looking reference prefix-matches it.
///
/// Returns `ResolveError` directly so callers can map it to a user-facing
/// `Response::Error` (`SnapshotNotFound` for lookup failures, `InvalidPath`
/// for `Unsafe`) rather than bubbling up as an opaque `InternalError` via
/// the dispatcher's anyhow fallback.
fn resolve_snapshot_id(
    index: &ws_ckpt_common::SnapshotIndex,
    reference: &str,
) -> Result<String, ResolveError> {
    let (id, _) = index.resolve_by_prefix(reference)?;
    ws_ckpt_common::validate_snapshot_id(id).map_err(ResolveError::Unsafe)?;
    Ok(id.clone())
}

/// Build an error response from a `ResolveError`.
fn snapshot_resolve_error_response(reference: &str, err: ResolveError) -> Response {
    let (code, message) = match err {
        ResolveError::NotFound => (
            ErrorCode::SnapshotNotFound,
            format!("snapshot not found: {}", reference),
        ),
        ResolveError::Ambiguous(n) => (
            ErrorCode::SnapshotNotFound,
            format!("ambiguous snapshot prefix '{}': {} matches", reference, n),
        ),
        ResolveError::Unsafe(reason) => (
            ErrorCode::InvalidPath,
            format!(
                "snapshot reference '{}' resolved to a rejected id: {}",
                reference, reason
            ),
        ),
    };
    Response::Error { code, message }
}

/// Cleanup old snapshots for a workspace, keeping the most recent `keep` unpinned ones.
pub async fn cleanup_snapshots(
    state: &Arc<DaemonState>,
    workspace: &str,
    keep: Option<u32>,
) -> anyhow::Result<Response> {
    let arc = match state.resolve_workspace(workspace).await {
        Some(a) => a,
        None => return Ok(workspace_not_found(workspace)),
    };
    let Some((ws_id, _mutation_guard)) = state.lock_workspace_mutation_if_current(&arc).await
    else {
        return Ok(workspace_not_found(workspace));
    };

    // Detached-registration guard: refuse before mutating the stale subvolume's
    // snapshot set. Auto-cleanup intentionally skips this user-facing check so
    // detached registrations do not prevent retention from reclaiming space.
    if let Some(resp) = state.detached_registration_error(&arc).await {
        return Ok(resp);
    }

    // Plan under a read lock while holding the mutation mutex.
    let (to_remove_ids, snap_dir) = {
        let ws = arc.read().await;
        let snap_dir = state.index_dir(&ws_id);

        let to_remove_ids: Vec<String> = crate::cleanup_plan::plan(&ws.index, keep)
            .remove
            .into_iter()
            .map(|(_, id)| id.to_owned())
            .collect();

        (to_remove_ids, snap_dir)
    };

    // Create the index directory without the workspace RwLock. The mutation
    // mutex remains held so recover and other snapshot operations cannot race.
    tokio::fs::create_dir_all(&snap_dir)
        .await
        .with_context(|| format!("Failed to create index dir: {:?}", snap_dir))?;

    let outcome = delete_snapshots_locked(state, &arc, &ws_id, &to_remove_ids, "cleanup").await;
    let pending_persist = arc.read().await.cleanup_index_pending_persist;
    let persist_result = if outcome.index_changed || pending_persist {
        persist_index_after_cleanup(state, &arc, &snap_dir, "cleanup").await
    } else {
        Ok(())
    };
    if !outcome.failed.is_empty() || persist_result.is_err() {
        // User-triggered → surface partial failure and persistence failures as
        // Err so the CLI exits non-zero while still reporting what happened.
        let mut message = format!(
            "cleanup_snapshots: deleted {}/{} snapshot(s) (removed: {:?})",
            outcome.removed.len(),
            to_remove_ids.len(),
            outcome.removed
        );
        if let Err(e) = persist_result {
            message.push_str(&format!("; cleanup persistence failed: {:#}", e));
        }
        if !outcome.failed.is_empty() {
            message.push_str(&format!("; failed: {:?}", outcome.failed));
        }
        anyhow::bail!(message);
    }
    Ok(Response::CleanupOk {
        removed: outcome.removed,
    })
}

#[cfg(test)]
mod pagination_tests;

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::{Duration, Utc};
    use std::path::PathBuf;
    use ws_ckpt_common::backend::StorageBackend;
    use ws_ckpt_common::{
        CleanupRetention, DaemonConfig, ErrorCode, GuardedCheckpointEvidenceV2,
        GuardedCheckpointOutcomeV2, Response, SnapshotIndex, SnapshotMeta,
        WorkspaceGenerationTokenV2,
    };

    #[test]
    fn list_candidate_rejects_reused_snapshot_id_with_new_key() {
        let created_at = Utc::now();
        let key = ListKey {
            created_at,
            workspace_id: "ws".into(),
            snapshot_id: "snapshot".into(),
        };
        let replacement = SnapshotMeta {
            message: Some("replacement".into()),
            metadata: None,
            created_at: created_at + Duration::seconds(1),
            parent_id: None,
            child_ids: Vec::new(),
            pinned: false,
            missing: false,
        };

        assert!(!list_meta_matches_key(&replacement, &key));
    }

    #[tokio::test]
    async fn list_page_orphan_filter_is_bound_to_cursor() {
        for workspace in [Some("ws-test"), None] {
            let fx = GuardFixture::new("ws-test");
            let arc = fx.state.get_by_wsid("ws-test").unwrap();
            {
                let mut ws = arc.write().await;
                let created_at = Utc::now();
                for id in ["a", "b", "c"] {
                    ws.insert_snapshot(id.into(), make_snapshot_meta_at(false, created_at));
                }
                ws.index.recovered_orphans.extend(["a".into(), "c".into()]);
            }
            let first = list_snapshot_page(&fx.state, workspace, 1, None, true, false)
                .await
                .unwrap();
            let Response::ListPageOk {
                snapshots,
                next_cursor: Some(cursor),
            } = first
            else {
                panic!("expected orphan page and cursor");
            };
            assert!(
                matches!(snapshots.as_slice(), [SnapshotListItem::Full(entry)] if entry.id == "a")
            );
            let mismatch = list_snapshot_page(&fx.state, workspace, 1, Some(&cursor), false, false)
                .await
                .unwrap();
            assert!(
                matches!(mismatch, Response::Error { message, .. } if message.contains("scope"))
            );
            let second = list_snapshot_page(&fx.state, workspace, 10, Some(&cursor), true, false)
                .await
                .unwrap();
            assert!(
                matches!(second, Response::ListPageOk { snapshots, next_cursor: None }
                if matches!(snapshots.as_slice(), [SnapshotListItem::Full(entry)] if entry.id == "c"))
            );
            let all = list_snapshot_page(&fx.state, workspace, 10, None, false, false)
                .await
                .unwrap();
            assert!(
                matches!(all, Response::ListPageOk { snapshots, next_cursor: None } if snapshots.len() == 3)
            );
            let legacy = crate::dispatcher::dispatch(
                &fx.state,
                ws_ckpt_common::Request::ListOrphans {
                    workspace: workspace.map(str::to_string),
                },
            )
            .await;
            assert!(matches!(legacy, Response::ListOk { snapshots }
                if snapshots.len() == 2 && snapshots.iter().all(|entry| entry.id != "b")));
        }
    }

    #[tokio::test]
    async fn list_page_includes_preexisting_future_timestamps() {
        for workspace in [Some("ws-test"), None] {
            let fx = GuardFixture::new("ws-test");
            let arc = fx.state.get_by_wsid("ws-test").unwrap();
            let future = Utc::now() + Duration::days(365);
            {
                let mut ws = arc.write().await;
                for (id, seconds) in [("a", 0), ("b", 1)] {
                    ws.insert_snapshot(
                        id.into(),
                        make_snapshot_meta_at(false, future + Duration::seconds(seconds)),
                    );
                }
            }
            let first = list_snapshot_page(&fx.state, workspace, 1, None, false, false)
                .await
                .unwrap();
            let Response::ListPageOk {
                snapshots,
                next_cursor: Some(cursor),
            } = first
            else {
                panic!(
                    "expected a page and cursor for preexisting future-dated snapshots: {first:?}"
                );
            };
            assert!(
                matches!(snapshots.as_slice(), [SnapshotListItem::Full(entry)] if entry.id == "a")
            );
            let scope = workspace.map(str::to_string);
            assert_eq!(
                decode_list_cursor(&cursor, &scope, false, false)
                    .unwrap()
                    .boundary
                    .snapshot_id,
                "b"
            );
            arc.write().await.insert_snapshot(
                "c".into(),
                make_snapshot_meta_at(false, future + Duration::seconds(2)),
            );
            let second = list_snapshot_page(&fx.state, workspace, 10, Some(&cursor), false, false)
                .await
                .unwrap();
            assert!(
                matches!(second, Response::ListPageOk { snapshots, next_cursor: None }
                if matches!(snapshots.as_slice(), [SnapshotListItem::Full(entry)] if entry.id == "b"))
            );
        }
    }

    #[tokio::test]
    async fn list_page_cursor_budget_survives_deleted_or_reused_candidates() {
        for replaced in [false, true] {
            let fx = GuardFixture::new("ws-test");
            let arc = fx.state.get_by_wsid("ws-test").unwrap();
            let created_at = Utc::now();
            let key = |id: String| ListKey {
                created_at,
                workspace_id: "ws-test".into(),
                snapshot_id: id,
            };
            let first = key("a".into());
            let skipped = key(format!("b{}", "x".repeat(100)));
            let upper = key("c".into());
            let scope = None;
            let cursor =
                encode_list_cursor(scope.clone(), first.clone(), upper.clone(), false, false);
            let mut entry = SnapshotEntry {
                id: first.snapshot_id.clone(),
                workspace: fx.ws_link.to_string_lossy().into_owned(),
                meta: make_snapshot_meta_at(false, created_at),
            };
            entry.meta.message = Some(String::new());
            let overhead = encoded_size(&Response::ListPageOk {
                snapshots: vec![SnapshotListItem::Full(entry.clone())],
                next_cursor: Some(cursor),
            })
            .unwrap();
            entry.meta.message =
                Some("x".repeat((u64::from(MAX_FRAME_SIZE) - overhead - 100) as usize));
            {
                let mut ws = arc.write().await;
                ws.insert_snapshot(first.snapshot_id.clone(), entry.meta);
                ws.insert_snapshot(
                    upper.snapshot_id.clone(),
                    make_snapshot_meta_at(false, created_at),
                );
                // Simulate deletion/recreation between candidate selection and page assembly.
                if replaced {
                    ws.insert_snapshot(
                        skipped.snapshot_id.clone(),
                        make_snapshot_meta_at(false, created_at + Duration::seconds(1)),
                    );
                }
            }
            let candidates = [first.clone(), skipped, upper.clone()]
                .into_iter()
                .map(|key| (key, arc.clone()))
                .collect();
            let response = build_list_page(scope.clone(), upper, 2, candidates, false, false)
                .await
                .unwrap();
            assert!(
                ws_ckpt_common::encode_frame(&response).is_ok(),
                "final cursor must fit the actual response, even after skipped candidates"
            );
            let Response::ListPageOk {
                snapshots,
                next_cursor: Some(cursor),
            } = response
            else {
                panic!("expected a usable page");
            };
            assert!(
                matches!(snapshots.as_slice(), [SnapshotListItem::Full(entry)] if entry.id == "a")
            );
            assert_eq!(
                decode_list_cursor(&cursor, &scope, false, false)
                    .unwrap()
                    .after,
                first
            );
            let next = list_snapshot_page(&fx.state, None, 2, Some(&cursor), false, false)
                .await
                .unwrap();
            assert!(
                matches!(next, Response::ListPageOk { snapshots, next_cursor: None }
                if matches!(snapshots.as_slice(), [SnapshotListItem::Full(entry)] if entry.id == "c"))
            );
        }
    }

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

    fn make_snapshot_meta(pinned: bool) -> SnapshotMeta {
        SnapshotMeta {
            message: None,
            metadata: None,
            pinned,
            created_at: chrono::Utc::now(),
            missing: false,
            parent_id: None,
            child_ids: vec![],
        }
    }

    fn make_snapshot_meta_at(pinned: bool, created_at: chrono::DateTime<Utc>) -> SnapshotMeta {
        SnapshotMeta {
            message: None,
            metadata: None,
            pinned,
            created_at,
            missing: false,
            parent_id: None,
            child_ids: vec![],
        }
    }

    // ── Detached-registration guard fixtures ──
    //
    // Real topology: a tempdir doubles as the backend data root
    // (BtrfsLoopBackend::data_root() is exactly its mount path), `<root>/ws-<id>`
    // stands in for the live subvolume, and a workspace symlink points at it.
    // Registering fake paths like `/home/user/ws` no longer works: the guard
    // (correctly) treats them as detached.

    /// How a registration got detached from its live subvolume.
    enum DetachMode {
        /// Registered path replaced by a plain directory (issue #3059 repro).
        ReplacedByDir,
        /// Registered path removed entirely.
        Missing,
        /// Registered symlink repointed at another directory.
        Repointed,
    }

    struct GuardFixture {
        _temp: tempfile::TempDir,
        state: Arc<DaemonState>,
        ws_id: String,
        ws_link: PathBuf,
    }

    impl GuardFixture {
        fn new(ws_id: &str) -> Self {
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
            state
                .register_workspace(
                    ws_id.to_string(),
                    ws_link.clone(),
                    SnapshotIndex::new(ws_link.clone()),
                )
                .unwrap();
            Self {
                _temp: temp,
                state,
                ws_id: ws_id.to_string(),
                ws_link,
            }
        }

        /// Break the registration the way an external `rm -rf $W; mkdir $W` does.
        fn detach(&self, mode: DetachMode) {
            std::fs::remove_file(&self.ws_link).unwrap();
            match mode {
                DetachMode::ReplacedByDir => {
                    std::fs::create_dir(&self.ws_link).unwrap();
                }
                DetachMode::Missing => {}
                DetachMode::Repointed => {
                    let other = self._temp.path().join("other-target");
                    std::fs::create_dir(&other).unwrap();
                    std::os::unix::fs::symlink(&other, &self.ws_link).unwrap();
                }
            }
        }

        /// Insert a snapshot record so post-guard resolution stages are meaningful.
        async fn add_snapshot(&self, snapshot_id: &str) {
            let arc = self.state.get_by_wsid(&self.ws_id).unwrap();
            arc.write()
                .await
                .insert_snapshot(snapshot_id.to_string(), make_snapshot_meta(false));
        }
    }

    /// The detach error is uniform across ops: InternalError, points at recover.
    /// The data-loss note must appear only for the replaced-by-directory case.
    fn assert_detach_error(resp: Response, op: &str, expect_dir_note: bool) {
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::InternalError, "{op}: {message}");
                assert!(message.contains("recover"), "{op}: {message}");
                assert!(message.contains("re-init"), "{op}: {message}");
                assert_eq!(
                    message.contains("regular directory"),
                    expect_dir_note,
                    "{op}: {message}"
                );
            }
            other => panic!("{op}: expected detach error, got {other:?}"),
        }
    }

    #[tokio::test]
    async fn v1_snapshot_ops_refuse_detached_registration() {
        for mode in [
            DetachMode::ReplacedByDir,
            DetachMode::Missing,
            DetachMode::Repointed,
        ] {
            let expect_dir_note = matches!(mode, DetachMode::ReplacedByDir);
            let fx = GuardFixture::new("ws-guard");
            fx.add_snapshot("snap-1").await;
            fx.detach(mode);
            let ws_ref = fx.ws_link.to_string_lossy().to_string();

            let resp = checkpoint(&fx.state, &ws_ref, "snap-1", None, None, false)
                .await
                .unwrap();
            assert_detach_error(resp, "checkpoint", expect_dir_note);

            let resp = rollback(&fx.state, &ws_ref, Some("snap-1"), None)
                .await
                .unwrap();
            assert_detach_error(resp, "rollback", expect_dir_note);

            let resp = rollback_preview(&fx.state, &ws_ref, Some("snap-1"), None)
                .await
                .unwrap();
            assert_detach_error(resp, "rollback_preview", expect_dir_note);

            let resp = list_snapshots(&fx.state, &ws_ref, false).await.unwrap();
            assert_detach_error(resp, "list_snapshots", expect_dir_note);

            let resp = diff_snapshots(&fx.state, &ws_ref, "snap-1", None)
                .await
                .unwrap();
            assert_detach_error(resp, "diff_snapshots", expect_dir_note);

            let resp = cleanup_snapshots(&fx.state, &ws_ref, None).await.unwrap();
            assert_detach_error(resp, "cleanup_snapshots", expect_dir_note);

            fx.state.mark_bootstrapped();
            let resp = crate::cleanup_plan::preview(&fx.state, &ws_ref, None).await;
            assert_detach_error(resp, "cleanup preview", expect_dir_note);
        }
    }

    #[tokio::test]
    async fn v1_snapshot_ops_proceed_past_guard_on_healthy_registration() {
        let fx = GuardFixture::new("ws-live");
        fx.add_snapshot("snap-1").await;
        let ws_ref = fx.ws_link.to_string_lossy().to_string();

        // Every op must reach a stage after the guard (or fully succeed);
        // none may return the detach error.
        match checkpoint(&fx.state, &ws_ref, "snap-1", None, None, false)
            .await
            .unwrap()
        {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::SnapshotAlreadyExists),
            other => panic!("checkpoint: {other:?}"),
        }

        match rollback(&fx.state, &ws_ref, Some("no-such"), None)
            .await
            .unwrap()
        {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::SnapshotNotFound);
                assert!(message.contains("no-such"), "{message}");
            }
            other => panic!("rollback: {other:?}"),
        }

        match rollback_preview(&fx.state, &ws_ref, Some("no-such"), None)
            .await
            .unwrap()
        {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::SnapshotNotFound);
                assert!(message.contains("no-such"), "{message}");
            }
            other => panic!("rollback_preview: {other:?}"),
        }

        assert!(matches!(
            list_snapshots(&fx.state, &ws_ref, false).await.unwrap(),
            Response::ListOk { .. }
        ));

        match diff_snapshots(&fx.state, &ws_ref, "no-such", None)
            .await
            .unwrap()
        {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::SnapshotNotFound);
                assert!(message.contains("no-such"), "{message}");
            }
            other => panic!("diff_snapshots: {other:?}"),
        }

        assert!(matches!(
            cleanup_snapshots(&fx.state, &ws_ref, Some(20))
                .await
                .unwrap(),
            Response::CleanupOk { .. }
        ));
    }

    #[tokio::test]
    async fn guard_parks_on_lock_while_writer_swaps_subvolume() {
        // The read guard held across the probe must not deadlock against a
        // writer: a guard that starts while rollback holds the write lock
        // parks on read acquisition, then probes only after the swap
        // completed — and must report the registration live.
        let fx = GuardFixture::new("ws-swap");
        let arc = fx.state.get_by_wsid(&fx.ws_id).unwrap();
        let live = fx.state.backend.data_root().join(&fx.ws_id);
        let tmp = fx
            .state
            .backend
            .data_root()
            .join(format!("{}.rollback-tmp", fx.ws_id));

        let (mid_swap, swapped) = tokio::sync::oneshot::channel::<()>();
        let writer_arc = arc.clone();
        let writer = tokio::spawn(async move {
            let _ws = writer_arc.write().await;
            std::fs::rename(&live, &tmp).unwrap();
            let _ = mid_swap.send(());
            tokio::time::sleep(std::time::Duration::from_millis(100)).await;
            std::fs::rename(&tmp, &live).unwrap();
        });
        swapped.await.unwrap(); // registered path currently resolves nowhere

        let state = fx.state.clone();
        let mut guard = tokio::spawn(async move { state.detached_registration_error(&arc).await });

        // While the writer holds the lock mid-swap the guard must be parked
        // on the read lock — it may not conclude "detached" from the
        // transiently missing path.
        match tokio::time::timeout(std::time::Duration::from_millis(50), &mut guard).await {
            Ok(Ok(resp)) => panic!("guard concluded during subvolume swap: {resp:?}"),
            Ok(Err(e)) => panic!("guard task failed: {e}"),
            Err(_) => {}
        }

        let resp = guard.await.unwrap();
        writer.await.unwrap();
        assert!(
            resp.is_none(),
            "guard must report the registration live once the swap completes: {resp:?}"
        );
    }

    #[tokio::test]
    async fn liveness_probe_spans_read_lock_across_subvolume_swap() {
        // The discriminating race from review: the probe must hold the
        // workspace read lock across its await points. A probe that released
        // the lock first would let a concurrent rollback (write lock + rename
        // of the live subvolume to `.rollback-tmp`) open its swap window
        // while the probe is still in flight, making a healthy workspace look
        // detached.
        //
        // Fixture: the backend data root is a 300-deep directory chain, so
        // the real canonicalize() inside registration_is_live walks ~300
        // components (~hundreds of microseconds). That widens the probe's
        // in-flight window enough to observe lock ownership deterministically:
        // acquiring the write lock implies the read lock was released, and
        // under the fix that can only happen after the probe finished.
        let temp = tempfile::tempdir().unwrap();
        let mut deep = temp.path().to_path_buf();
        for i in 0..300 {
            deep = deep.join(format!("d{i}"));
            std::fs::create_dir(&deep).unwrap();
        }
        let backend: Arc<dyn StorageBackend> = Arc::new(
            crate::backends::btrfs_loop::BtrfsLoopBackend::new(deep.clone(), deep.join("test.img")),
        );
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend,
            temp.path().join("state"),
        ));
        let ws_id = "ws-deep";
        let subvol = deep.join(ws_id);
        std::fs::create_dir(&subvol).unwrap();
        let ws_link = temp.path().join("ws-link");
        std::os::unix::fs::symlink(&subvol, &ws_link).unwrap();
        state
            .register_workspace(
                ws_id.to_string(),
                ws_link.clone(),
                SnapshotIndex::new(ws_link),
            )
            .unwrap();
        let arc = state.get_by_wsid(ws_id).unwrap();

        let probe_state = state.clone();
        let probe_arc = arc.clone();
        let guard =
            tokio::spawn(async move { probe_state.detached_registration_error(&probe_arc).await });
        // Run the guard to its first await: the probe is now in flight.
        tokio::task::yield_now().await;

        // Acquire the write lock as soon as the read lock frees up.
        // Buggy (probe outside the lock): this succeeds while the probe is
        // still resolving the 300-deep chain, so the rename below lands
        // inside the probe's window and the guard misjudges the workspace.
        // Fixed: the read lock spans the probe, so acquisition here implies
        // the guard already computed its verdict on the pre-swap state.
        let write = tokio::time::timeout(std::time::Duration::from_secs(5), async {
            loop {
                if let Ok(g) = arc.try_write() {
                    return g;
                }
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("write lock must become acquirable while the guard runs");

        let tmp = deep.join(format!("{ws_id}.rollback-tmp"));
        std::fs::rename(&subvol, &tmp).unwrap();
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        std::fs::rename(&tmp, &subvol).unwrap();
        drop(write);

        let resp = guard.await.unwrap();
        assert!(
            resp.is_none(),
            "guard misjudged a healthy workspace as detached across a subvolume swap: {resp:?}"
        );
    }

    #[tokio::test]
    async fn guard_applies_when_workspace_addressed_by_ws_id() {
        let fx = GuardFixture::new("ws-byid");
        fx.add_snapshot("snap-1").await;
        fx.detach(DetachMode::ReplacedByDir);

        let resp = checkpoint(&fx.state, &fx.ws_id, "snap-1", None, None, false)
            .await
            .unwrap();
        assert_detach_error(resp, "checkpoint by ws_id", true);

        let resp = rollback(&fx.state, &fx.ws_id, Some("snap-1"), None)
            .await
            .unwrap();
        assert_detach_error(resp, "rollback by ws_id", true);
    }

    // ── Duplicate snapshot ID tests ──

    #[test]
    fn snapshot_id_uniqueness_check() {
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        index
            .snapshots
            .insert("existing-id".to_string(), make_snapshot_meta(false));
        assert!(index.snapshots.contains_key("existing-id"));
        assert!(!index.snapshots.contains_key("new-id"));
    }

    // ── Rollback target resolution tests ──
    // These test the resolution logic used in rollback() by exercising SnapshotIndex directly.

    #[test]
    fn rollback_target_by_id_found() {
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        index.snapshots.insert(
            "abcdef1234567890abcdef1234567890abcdef12".to_string(),
            make_snapshot_meta(false),
        );

        // Resolve by exact ID
        assert!(index
            .resolve_by_prefix("abcdef1234567890abcdef1234567890abcdef12")
            .is_ok());
    }

    #[test]
    fn rollback_target_by_prefix_found() {
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        index.snapshots.insert(
            "abcdef1234567890abcdef1234567890abcdef12".to_string(),
            make_snapshot_meta(true),
        );

        // Resolve by prefix
        let result = index.resolve_by_prefix("abcdef");
        assert!(result.is_ok());
        let (id, _) = result.unwrap();
        assert_eq!(id, "abcdef1234567890abcdef1234567890abcdef12");
    }

    #[test]
    fn rollback_target_not_found() {
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        index.snapshots.insert(
            "abcdef1234567890abcdef1234567890abcdef12".to_string(),
            make_snapshot_meta(false),
        );

        // Target doesn't match any prefix
        assert!(index.resolve_by_prefix("zzz999").is_err());
    }

    #[test]
    fn rollback_resolution_prefers_exact_over_prefix() {
        // If target matches as exact ID, it should be preferred over prefix
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        index.snapshots.insert(
            "abcdef1234567890abcdef1234567890abcdef12".to_string(),
            make_snapshot_meta(false),
        );

        // Exact match
        let result = index.resolve_by_prefix("abcdef1234567890abcdef1234567890abcdef12");
        assert!(result.is_ok());
    }

    // ── Checkpoint duplicate detection test ──

    #[tokio::test]
    async fn checkpoint_duplicate_id_returns_already_exists() {
        let fx = GuardFixture::new("ws-dup");
        // Register a workspace with an existing snapshot
        fx.add_snapshot("existing-id").await;

        let resp = checkpoint(&fx.state, &fx.ws_id, "existing-id", None, None, false)
            .await
            .unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::SnapshotAlreadyExists);
                assert!(message.contains("existing-id"));
            }
            _ => panic!("expected SnapshotAlreadyExists error"),
        }
    }

    #[tokio::test]
    async fn checkpoint_cannot_reuse_id_reserved_by_guarded_evidence() {
        let fx = GuardFixture::new("ws-abcdef");
        let arc = fx.state.get_by_wsid(&fx.ws_id).unwrap();
        {
            let mut ws = arc.write().await;
            ws.index.governed_evidence.insert(
                "reserved-id".to_string(),
                GuardedCheckpointEvidenceV2 {
                    ws_id: fx.ws_id.clone(),
                    registered_path: fx.ws_link.to_string_lossy().into_owned(),
                    generation: WorkspaceGenerationTokenV2::from_bytes([1; 32]),
                    checkpoint_id: "reserved-id".to_string(),
                    operation_digest: [2; 32],
                    caller_uid: 1000,
                    outcome: GuardedCheckpointOutcomeV2::Created {
                        snapshot_id: "reserved-id".to_string(),
                    },
                },
            );
        }

        let response = checkpoint(&fx.state, &fx.ws_id, "reserved-id", None, None, false)
            .await
            .unwrap();
        match response {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::SnapshotAlreadyExists);
                assert!(message.contains("reserved-id"));
            }
            other => panic!("expected SnapshotAlreadyExists, got {other:?}"),
        }
    }

    // ── Checkpoint metadata validation ordering ──

    #[tokio::test]
    async fn checkpoint_invalid_metadata_creates_no_backend_snapshot() {
        // `metadata` must be parsed BEFORE the backend snapshot is created.
        // Parsing after the create strands an on-disk snapshot the index never
        // records: `list` cannot see it, `delete` answers SnapshotNotFound,
        // a same-ID retry fails with a raw btrfs EEXIST, and only the next
        // daemon restart adopts it as a pinned recovered orphan.
        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("meta-order-data");
        let backend = Arc::new(PartialFailBackend::new(
            data_root.clone(),
            std::iter::empty(),
        ));
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend.clone() as Arc<dyn StorageBackend>,
            tmp.path().join("state"),
        ));

        let ws_id = "ws-meta-order";
        let subvol = data_root.join(ws_id);
        std::fs::create_dir_all(&subvol).unwrap();
        std::fs::write(subvol.join("content"), b"non-empty").unwrap();
        let ws_path = tmp.path().join("ws-link");
        std::os::unix::fs::symlink(&subvol, &ws_path).unwrap();
        state
            .register_workspace(
                ws_id.to_string(),
                ws_path.clone(),
                SnapshotIndex::new(ws_path),
            )
            .unwrap();

        let err = checkpoint(
            &state,
            ws_id,
            "snap-1",
            None,
            Some("{not json".into()),
            false,
        )
        .await
        .expect_err("invalid metadata JSON must fail the checkpoint");

        assert_eq!(
            backend
                .create_calls
                .load(std::sync::atomic::Ordering::SeqCst),
            0,
            "backend create_snapshot must not run for invalid metadata"
        );
        assert!(
            format!("{err:#}").contains("invalid metadata JSON"),
            "error should explain the metadata failure, got: {err:#}"
        );

        // The failed attempt left the ID unrecorded, so a corrected retry
        // proceeds to the backend instead of tripping over a leftover
        // subvolume from the rejected request.
        assert!(matches!(
            checkpoint(
                &state,
                ws_id,
                "snap-1",
                None,
                Some(r#"{"k":1}"#.into()),
                false
            )
            .await
            .unwrap(),
            Response::CheckpointOk { .. }
        ));
        assert_eq!(
            backend
                .create_calls
                .load(std::sync::atomic::Ordering::SeqCst),
            1,
            "the corrected retry must reach the backend exactly once"
        );
        assert!(matches!(
            list_snapshot_page(&state, Some(ws_id), 10, None, false, false).await.unwrap(),
            Response::ListPageOk { snapshots, next_cursor: None }
                if matches!(snapshots.as_slice(), [SnapshotListItem::Full(entry)] if entry.id == "snap-1")
        ));
    }

    // ── SnapshotMeta pinned logic test ──

    #[test]
    fn snapshot_pinned_flag_logic() {
        // Pinned is now set directly via `pin` field
        let meta_pinned = make_snapshot_meta(true);
        assert!(meta_pinned.pinned);

        let meta_unpinned = make_snapshot_meta(false);
        assert!(!meta_unpinned.pinned);
    }

    // ── Non-ignored async tests (use tempdir, no btrfs needed) ──

    #[tokio::test]
    async fn checkpoint_nonexistent_path_returns_workspace_not_found() {
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let resp = checkpoint(&state, "/nonexistent/ws/12345", "snap-1", None, None, false)
            .await
            .unwrap();
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error"),
        }
    }

    #[tokio::test]
    async fn checkpoint_unregistered_workspace_returns_workspace_not_found() {
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let tmpdir = tempfile::tempdir().unwrap();
        let path = tmpdir.path().to_string_lossy().to_string();
        let resp = checkpoint(&state, &path, "snap-1", None, None, false)
            .await
            .unwrap();
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error"),
        }
    }

    #[tokio::test]
    async fn rollback_nonexistent_path_returns_workspace_not_found() {
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let resp = rollback(&state, "/nonexistent/ws/12345", Some("msg1-step0"), None)
            .await
            .unwrap();
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error"),
        }
    }

    #[tokio::test]
    async fn rollback_unregistered_workspace_returns_workspace_not_found() {
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));
        let tmpdir = tempfile::tempdir().unwrap();
        let path = tmpdir.path().to_string_lossy().to_string();
        let resp = rollback(&state, &path, Some("msg1-step0"), None)
            .await
            .unwrap();
        match resp {
            Response::Error { code, .. } => assert_eq!(code, ErrorCode::WorkspaceNotFound),
            _ => panic!("expected WorkspaceNotFound error"),
        }
    }

    // ── Additional pure logic tests ──

    #[test]
    fn snapshot_id_uniqueness_in_index() {
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        index
            .snapshots
            .insert("snap-1".to_string(), make_snapshot_meta(false));
        // Duplicate check should detect existing ID
        assert!(index.snapshots.contains_key("snap-1"));
        // New ID should not exist
        assert!(!index.snapshots.contains_key("snap-2"));
    }

    #[test]
    fn resolve_by_prefix_with_multiple_snapshots() {
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        index.snapshots.insert(
            "aaa1111111111111111111111111111111111111".to_string(),
            make_snapshot_meta(true),
        );
        index.snapshots.insert(
            "bbb2222222222222222222222222222222222222".to_string(),
            make_snapshot_meta(true),
        );
        index.snapshots.insert(
            "ccc3333333333333333333333333333333333333".to_string(),
            make_snapshot_meta(false),
        );

        let result = index.resolve_by_prefix("bbb");
        assert!(result.is_ok());
        let (id, _) = result.unwrap();
        assert_eq!(id, "bbb2222222222222222222222222222222222222");
    }

    #[test]
    fn snapshot_meta_pinned_logic() {
        let pinned = SnapshotMeta {
            message: Some("Release v1".to_string()),
            metadata: None,
            pinned: true,
            created_at: chrono::Utc::now(),
            missing: false,
            parent_id: None,
            child_ids: vec![],
        };
        assert!(pinned.pinned);

        let unpinned = SnapshotMeta {
            message: None,
            metadata: None,
            pinned: false,
            created_at: chrono::Utc::now(),
            missing: false,
            parent_id: None,
            child_ids: vec![],
        };
        assert!(!unpinned.pinned);
    }

    // ── list_snapshots sorting tests ──

    #[test]
    fn list_sorting_by_created_at() {
        let now = Utc::now();
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        index.snapshots.insert(
            "snap-b".to_string(),
            make_snapshot_meta_at(false, now - Duration::seconds(10)),
        );
        index.snapshots.insert(
            "snap-a".to_string(),
            make_snapshot_meta_at(false, now - Duration::seconds(30)),
        );
        index
            .snapshots
            .insert("snap-c".to_string(), make_snapshot_meta_at(false, now));

        let mut snapshots: Vec<(String, SnapshotMeta)> = index
            .snapshots
            .iter()
            .map(|(id, meta)| (id.clone(), meta.clone()))
            .collect();
        snapshots.sort_by_key(|a| a.1.created_at);

        assert_eq!(snapshots[0].0, "snap-a");
        assert_eq!(snapshots[1].0, "snap-b");
        assert_eq!(snapshots[2].0, "snap-c");
    }

    #[test]
    fn list_empty_index_returns_empty() {
        let index = SnapshotIndex::new(PathBuf::from("/ws"));
        let snapshots: Vec<(String, SnapshotMeta)> = index
            .snapshots
            .iter()
            .map(|(id, meta)| (id.clone(), meta.clone()))
            .collect();
        assert!(snapshots.is_empty());
    }

    // ── cleanup strategy tests ──

    #[test]
    fn cleanup_strategy_keeps_recent_unpinned() {
        let now = Utc::now();
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        // Add 5 unpinned snapshots
        for i in 0..5 {
            index.snapshots.insert(
                format!("snap{}", i),
                make_snapshot_meta_at(false, now - Duration::seconds(50 - i * 10)),
            );
        }

        let keep = 3usize;
        let mut unpinned: Vec<(String, chrono::DateTime<Utc>)> = index
            .snapshots
            .iter()
            .filter(|(_, meta)| !meta.pinned)
            .map(|(id, meta)| (id.clone(), meta.created_at))
            .collect();
        unpinned.sort_by_key(|(_, ts)| *ts);

        let to_remove = if unpinned.len() > keep {
            unpinned[..unpinned.len() - keep].to_vec()
        } else {
            vec![]
        };

        assert_eq!(to_remove.len(), 2); // 5 - 3 = 2 to remove
    }

    #[test]
    fn cleanup_strategy_pinned_snapshots_are_protected() {
        let now = Utc::now();
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        // 2 pinned (old) + 3 unpinned
        index.snapshots.insert(
            "snap-old1".to_string(),
            make_snapshot_meta_at(true, now - Duration::seconds(100)),
        );
        index.snapshots.insert(
            "snap-old2".to_string(),
            make_snapshot_meta_at(true, now - Duration::seconds(200)),
        );
        for i in 2..5 {
            index.snapshots.insert(
                format!("snap{}", i),
                make_snapshot_meta_at(false, now - Duration::seconds(50 - i * 10)),
            );
        }

        let keep = 2usize;
        let mut unpinned: Vec<(String, chrono::DateTime<Utc>)> = index
            .snapshots
            .iter()
            .filter(|(_, meta)| !meta.pinned)
            .map(|(id, meta)| (id.clone(), meta.created_at))
            .collect();
        unpinned.sort_by_key(|(_, ts)| *ts);

        let to_remove = if unpinned.len() > keep {
            unpinned[..unpinned.len() - keep].to_vec()
        } else {
            vec![]
        };

        // Only 1 unpinned should be removed (3 unpinned - 2 keep = 1)
        assert_eq!(to_remove.len(), 1);
        // Pinned snapshots should NOT appear in to_remove
        assert!(!to_remove
            .iter()
            .any(|(id, _)| id == "snap-old1" || id == "snap-old2"));
    }

    #[test]
    fn cleanup_strategy_fewer_than_keep_removes_nothing() {
        let now = Utc::now();
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        for i in 0..3 {
            index.snapshots.insert(
                format!("snap{}", i),
                make_snapshot_meta_at(false, now - Duration::seconds(i * 10)),
            );
        }

        let keep = 20usize;
        let unpinned: Vec<(String, chrono::DateTime<Utc>)> = index
            .snapshots
            .iter()
            .filter(|(_, meta)| !meta.pinned)
            .map(|(id, meta)| (id.clone(), meta.created_at))
            .collect();

        let to_remove = if unpinned.len() > keep {
            unpinned[..unpinned.len() - keep].to_vec()
        } else {
            vec![]
        };

        assert!(to_remove.is_empty());
    }

    #[test]
    fn resolve_snapshot_id_by_id() {
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        index.snapshots.insert(
            "abcdef1234567890abcdef1234567890abcdef12".to_string(),
            make_snapshot_meta(false),
        );
        let result = resolve_snapshot_id(&index, "abcdef1234567890abcdef1234567890abcdef12");
        assert_eq!(result.unwrap(), "abcdef1234567890abcdef1234567890abcdef12");
    }

    #[test]
    fn resolve_snapshot_id_by_prefix() {
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        index.snapshots.insert(
            "abcdef1234567890abcdef1234567890abcdef12".to_string(),
            make_snapshot_meta(false),
        );
        let result = resolve_snapshot_id(&index, "abcdef");
        assert_eq!(result.unwrap(), "abcdef1234567890abcdef1234567890abcdef12");
    }

    #[test]
    fn resolve_snapshot_id_not_found() {
        let index = SnapshotIndex::new(PathBuf::from("/ws"));
        let result = resolve_snapshot_id(&index, "nonexistent");
        assert_eq!(result.unwrap_err(), ResolveError::NotFound);
    }

    #[test]
    fn resolve_snapshot_id_ambiguous_prefix() {
        let mut index = SnapshotIndex::new(PathBuf::from("/ws"));
        index
            .snapshots
            .insert("abcd111".to_string(), make_snapshot_meta(false));
        index
            .snapshots
            .insert("abcd222".to_string(), make_snapshot_meta(false));
        assert_eq!(
            resolve_snapshot_id(&index, "abcd").unwrap_err(),
            ResolveError::Ambiguous(2)
        );
    }

    /// Regression: user-input errors on `diff` must surface as
    /// `SnapshotNotFound`, not as `InternalError` via the dispatcher fallback.
    #[tokio::test]
    async fn diff_snapshots_missing_id_returns_snapshot_not_found() {
        let fx = GuardFixture::new("ws-diff");
        fx.add_snapshot("real-id").await;

        let resp = diff_snapshots(&fx.state, &fx.ws_id, "does-not-exist", Some("real-id"))
            .await
            .unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::SnapshotNotFound);
                assert!(message.contains("does-not-exist"), "got: {}", message);
            }
            other => panic!("expected SnapshotNotFound, got: {:?}", other),
        }

        // Also covers the `to`-side branch.
        let resp = diff_snapshots(&fx.state, &fx.ws_id, "real-id", Some("missing-to"))
            .await
            .unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::SnapshotNotFound);
                assert!(message.contains("missing-to"), "got: {}", message);
            }
            other => panic!("expected SnapshotNotFound, got: {:?}", other),
        }
    }

    #[tokio::test]
    async fn diff_and_rollback_preview_reach_live_diff_backend() {
        use ws_ckpt_common::DiffEntry;

        struct DiffStubBackend {
            data_root: PathBuf,
        }

        #[async_trait::async_trait]
        impl StorageBackend for DiffStubBackend {
            fn backend_type(&self) -> ws_ckpt_common::backend::BackendType {
                ws_ckpt_common::backend::BackendType::BtrfsBase
            }
            fn data_root(&self) -> &std::path::Path {
                &self.data_root
            }
            fn snapshots_root(&self) -> &std::path::Path {
                std::path::Path::new("/tmp/stub-snaps")
            }
            async fn diff(
                &self,
                ws_id: &str,
                from: &str,
                to: Option<&str>,
            ) -> anyhow::Result<Vec<DiffEntry>> {
                assert_eq!(ws_id, "ws-diff-live");
                assert_eq!(from, "snap-from");
                assert!(to.is_none(), "expected to=None, got {:?}", to);
                Ok(vec![DiffEntry {
                    path: "live-change.txt".into(),
                    change_type: ws_ckpt_common::ChangeType::Added,
                    detail: None,
                }])
            }
            async fn init_workspace(
                &self,
                _: &str,
                _: &str,
            ) -> anyhow::Result<ws_ckpt_common::WorkspaceInfo> {
                unimplemented!()
            }
            async fn create_snapshot(&self, _: &str, _: &str) -> anyhow::Result<()> {
                unimplemented!()
            }
            async fn rollback(&self, _: &str, _: &str) -> anyhow::Result<PathBuf> {
                unimplemented!()
            }
            async fn delete_snapshot(&self, _: &str, _: &str) -> anyhow::Result<()> {
                unimplemented!()
            }
            async fn recover_workspace(&self, _: &str, _: &str) -> anyhow::Result<Vec<String>> {
                unimplemented!()
            }
            async fn cleanup_snapshots(
                &self,
                _: &str,
                _: &[String],
            ) -> anyhow::Result<Vec<(String, ws_ckpt_common::backend::SnapshotDeleteOutcome)>>
            {
                unimplemented!()
            }
            async fn fork(&self, _: &str, _: &str, _: &str) -> anyhow::Result<()> {
                unimplemented!()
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

        // Real registration topology: subvolume stand-in under the stub's
        // data root, workspace symlink pointing at it.
        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("stub-data");
        let subvol = data_root.join("ws-diff-live");
        std::fs::create_dir_all(&subvol).unwrap();
        let ws_link = tmp.path().join("ws-link");
        std::os::unix::fs::symlink(&subvol, &ws_link).unwrap();

        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            Arc::new(DiffStubBackend {
                data_root: data_root.clone(),
            }),
            test_state_dir(),
        ));
        let mut index = SnapshotIndex::new(ws_link.clone());
        index
            .snapshots
            .insert("snap-from".to_string(), make_snapshot_meta(false));
        state
            .register_workspace("ws-diff-live".to_string(), ws_link.clone(), index)
            .unwrap();

        let resp = diff_snapshots(&state, "ws-diff-live", "snap-from", None)
            .await
            .unwrap();
        match resp {
            Response::DiffOk { changes } => {
                assert_eq!(changes.len(), 1);
                assert_eq!(changes[0].path, "live-change.txt");
            }
            other => panic!("expected DiffOk, got: {:?}", other),
        }

        let resp = rollback_preview(&state, "ws-diff-live", Some("snap-from"), None)
            .await
            .unwrap();
        match resp {
            Response::RollbackPreviewOk { to, changes } => {
                assert_eq!(to, "snap-from");
                assert_eq!(changes.len(), 1);
                assert_eq!(changes[0].path, "live-change.txt");
            }
            other => panic!("expected RollbackPreviewOk, got: {:?}", other),
        }
    }

    #[tokio::test]
    async fn rollback_preview_workspace_not_found() {
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            test_backend(),
            test_state_dir(),
        ));

        let resp = rollback_preview(&state, "missing-workspace", Some("snap1"), None)
            .await
            .unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::WorkspaceNotFound);
                assert!(message.contains("missing-workspace"));
            }
            other => panic!("expected WorkspaceNotFound, got: {:?}", other),
        }
    }

    #[tokio::test]
    async fn rollback_preview_snapshot_not_found() {
        let fx = GuardFixture::new("ws-preview");

        let resp = rollback_preview(&fx.state, &fx.ws_id, Some("missing-snapshot"), None)
            .await
            .unwrap();
        match resp {
            Response::Error { code, message } => {
                assert_eq!(code, ErrorCode::SnapshotNotFound);
                assert!(message.contains("missing-snapshot"));
            }
            other => panic!("expected SnapshotNotFound, got: {:?}", other),
        }
    }

    // ── cleanup_snapshots partial-failure tests ──
    //
    // The backend returns one outcome per requested snapshot. Confirmed
    // removals must be reflected and persisted even when another item fails;
    // failed and missing-report entries remain untouched.

    struct PartialFailBackend {
        data_root: PathBuf,
        snapshots_root: PathBuf,
        fail_ids: std::collections::HashSet<String>,
        not_found_ids: std::collections::HashSet<String>,
        calls: std::sync::atomic::AtomicUsize,
        create_calls: std::sync::atomic::AtomicUsize,
        rollback_calls: std::sync::atomic::AtomicUsize,
        cleanup_started: Option<Arc<tokio::sync::Semaphore>>,
        cleanup_release: Option<Arc<tokio::sync::Semaphore>>,
    }

    impl PartialFailBackend {
        fn new(data_root: PathBuf, fail_ids: impl IntoIterator<Item = String>) -> Self {
            Self {
                snapshots_root: data_root.join("snapshots"),
                data_root,
                fail_ids: fail_ids.into_iter().collect(),
                not_found_ids: std::collections::HashSet::new(),
                calls: std::sync::atomic::AtomicUsize::new(0),
                create_calls: std::sync::atomic::AtomicUsize::new(0),
                rollback_calls: std::sync::atomic::AtomicUsize::new(0),
                cleanup_started: None,
                cleanup_release: None,
            }
        }

        fn with_not_found(mut self, ids: impl IntoIterator<Item = String>) -> Self {
            self.not_found_ids = ids.into_iter().collect();
            self
        }

        fn with_cleanup_gate(
            mut self,
            started: Arc<tokio::sync::Semaphore>,
            release: Arc<tokio::sync::Semaphore>,
        ) -> Self {
            self.cleanup_started = Some(started);
            self.cleanup_release = Some(release);
            self
        }

        fn call_count(&self) -> usize {
            self.calls.load(std::sync::atomic::Ordering::SeqCst)
        }
    }

    #[async_trait::async_trait]
    impl StorageBackend for PartialFailBackend {
        fn backend_type(&self) -> ws_ckpt_common::backend::BackendType {
            ws_ckpt_common::backend::BackendType::BtrfsBase
        }
        fn data_root(&self) -> &std::path::Path {
            &self.data_root
        }
        fn snapshots_root(&self) -> &std::path::Path {
            &self.snapshots_root
        }
        async fn cleanup_snapshots(
            &self,
            _ws_id: &str,
            snapshot_ids: &[String],
        ) -> anyhow::Result<Vec<(String, ws_ckpt_common::backend::SnapshotDeleteOutcome)>> {
            // Batch contract: one outcome per requested id. Ids in fail_ids
            // come back as per-item Failed, ids in not_found_ids as NotFound
            // — the batch itself succeeds, which is exactly the partial-
            // failure shape the real btrfs backends produce (#3053 P1-c/P2).
            self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            if let (Some(started), Some(release)) = (&self.cleanup_started, &self.cleanup_release) {
                started.add_permits(1);
                release.acquire().await.unwrap().forget();
            }
            use ws_ckpt_common::backend::SnapshotDeleteOutcome as Outcome;
            Ok(snapshot_ids
                .iter()
                .map(|id| {
                    if self.fail_ids.contains(id) {
                        (
                            id.clone(),
                            Outcome::Failed(format!("simulated backend failure for {}", id)),
                        )
                    } else if self.not_found_ids.contains(id) {
                        (id.clone(), Outcome::NotFound)
                    } else {
                        (id.clone(), Outcome::Removed)
                    }
                })
                .collect())
        }
        // Other methods remain unused by these cleanup-focused tests, except
        // create/rollback counters used by the serialization regression.
        async fn init_workspace(
            &self,
            _: &str,
            _: &str,
        ) -> anyhow::Result<ws_ckpt_common::WorkspaceInfo> {
            unimplemented!()
        }
        async fn create_snapshot(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<()> {
            self.create_calls
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let snapshots = self.snapshots_root.join(ws_id);
            std::fs::create_dir_all(&snapshots)?;
            std::fs::create_dir(snapshots.join(snapshot_id))?;
            Ok(())
        }
        async fn rollback(&self, ws_id: &str, _: &str) -> anyhow::Result<PathBuf> {
            self.rollback_calls
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            Ok(self.data_root.join(ws_id))
        }
        async fn delete_snapshot(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<()> {
            if self.fail_ids.contains(snapshot_id) {
                anyhow::bail!("simulated backend failure for {snapshot_id}");
            }
            std::fs::remove_dir(self.snapshots_root.join(ws_id).join(snapshot_id))?;
            Ok(())
        }
        async fn recover_workspace(&self, _: &str, _: &str) -> anyhow::Result<Vec<String>> {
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
        async fn fork(&self, _: &str, _: &str, _: &str) -> anyhow::Result<()> {
            unimplemented!()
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
    async fn rollback_waits_for_active_writes_to_stop() {
        use std::io::Write;
        use std::sync::atomic::{AtomicBool, Ordering};

        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("busy-data");
        let backend = Arc::new(PartialFailBackend::new(
            data_root.clone(),
            std::iter::empty(),
        ));
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            backend.clone() as Arc<dyn StorageBackend>,
            tmp.path().join("state"),
        ));
        let ws_id = "ws-busy";
        let subvol = data_root.join(ws_id);
        std::fs::create_dir_all(&subvol).unwrap();
        std::fs::write(subvol.join("content"), b"non-empty").unwrap();
        let ws_path = tmp.path().join("ws-link");
        std::os::unix::fs::symlink(&subvol, &ws_path).unwrap();
        state
            .register_workspace(
                ws_id.to_string(),
                ws_path.clone(),
                chain_index(&ws_path, ws_id, 2),
            )
            .unwrap();
        state.register_watcher(
            ws_id.to_string(),
            crate::fs_watcher::WorkspaceWatcher::start(&ws_path).unwrap(),
        );

        let stop = Arc::new(AtomicBool::new(false));
        let writer = std::thread::spawn({
            let stop = stop.clone();
            let mut log = std::fs::File::create(ws_path.join("build.log")).unwrap();
            move || {
                while !stop.load(Ordering::SeqCst) {
                    log.write_all(b"line\n").unwrap();
                    std::thread::sleep(std::time::Duration::from_millis(5));
                }
            }
        });
        let busy = rollback(&state, ws_id, Some("snap-2"), None).await;
        stop.store(true, Ordering::SeqCst);
        writer.join().unwrap();

        let busy = busy.unwrap();
        assert!(
            matches!(
                busy,
                Response::Error {
                    code: ErrorCode::WriteLockConflict,
                    ..
                }
            ),
            "{busy:?}"
        );
        assert_eq!(backend.rollback_calls.load(Ordering::SeqCst), 0);

        // The watcher may still be processing the writer's last events, so allow a
        // bounded number of further refusals before the workspace reads as quiet.
        let mut attempts = 0;
        let idle = loop {
            let reply = rollback(&state, ws_id, Some("snap-2"), None).await.unwrap();
            attempts += 1;
            let still_busy = matches!(
                reply,
                Response::Error {
                    code: ErrorCode::WriteLockConflict,
                    ..
                }
            );
            if !still_busy || attempts == 20 {
                break reply;
            }
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        };
        assert!(matches!(idle, Response::RollbackOk { .. }), "{idle:?}");
        assert_eq!(backend.rollback_calls.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn cleanup_blocks_same_workspace_checkpoint_and_rollback_backends() {
        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("serialized-data");
        let cleanup_started = Arc::new(tokio::sync::Semaphore::new(0));
        let cleanup_release = Arc::new(tokio::sync::Semaphore::new(0));
        let backend = Arc::new(
            PartialFailBackend::new(data_root.clone(), std::iter::empty())
                .with_cleanup_gate(cleanup_started.clone(), cleanup_release.clone()),
        );
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            backend.clone() as Arc<dyn StorageBackend>,
            tmp.path().join("state"),
        ));

        let ws_id = "ws-serialized";
        let subvol = data_root.join(ws_id);
        std::fs::create_dir_all(&subvol).unwrap();
        std::fs::write(subvol.join("content"), b"non-empty").unwrap();
        let ws_path = tmp.path().join("ws-link");
        std::os::unix::fs::symlink(&subvol, &ws_path).unwrap();
        state
            .register_workspace(
                ws_id.to_string(),
                ws_path.clone(),
                chain_index(&ws_path, ws_id, 2),
            )
            .unwrap();

        let cleanup_state = state.clone();
        let cleanup =
            tokio::spawn(async move { cleanup_snapshots(&cleanup_state, ws_id, Some(1)).await });
        tokio::time::timeout(std::time::Duration::from_secs(3), cleanup_started.acquire())
            .await
            .expect("cleanup did not reach backend")
            .unwrap()
            .forget();

        let mut checkpoint_op = Box::pin(checkpoint(&state, ws_id, "snap-new", None, None, false));
        let checkpoint_pending = std::future::poll_fn(|cx| {
            let poll = std::future::Future::poll(checkpoint_op.as_mut(), cx);
            std::task::Poll::Ready(poll.is_pending())
        })
        .await;
        let mut rollback_op = Box::pin(rollback(&state, ws_id, Some("snap-2"), None));
        let rollback_pending = std::future::poll_fn(|cx| {
            let poll = std::future::Future::poll(rollback_op.as_mut(), cx);
            std::task::Poll::Ready(poll.is_pending())
        })
        .await;
        assert!(checkpoint_pending && rollback_pending);
        assert_eq!(
            backend
                .create_calls
                .load(std::sync::atomic::Ordering::SeqCst),
            0,
            "checkpoint reached the backend while cleanup was blocked"
        );
        assert_eq!(
            backend
                .rollback_calls
                .load(std::sync::atomic::Ordering::SeqCst),
            0,
            "rollback reached the backend while cleanup was blocked"
        );

        cleanup_release.add_permits(1);
        assert!(matches!(
            cleanup.await.unwrap().unwrap(),
            Response::CleanupOk { .. }
        ));
        assert!(matches!(
            checkpoint_op.await.unwrap(),
            Response::CheckpointOk { .. }
        ));
        assert!(matches!(
            rollback_op.await.unwrap(),
            Response::RollbackOk { .. }
        ));
        assert_eq!(
            backend
                .create_calls
                .load(std::sync::atomic::Ordering::SeqCst),
            1
        );
        assert_eq!(
            backend
                .rollback_calls
                .load(std::sync::atomic::Ordering::SeqCst),
            1
        );
    }

    #[tokio::test]
    async fn cleanup_snapshots_persists_partial_success_and_bails() {
        // Five unpinned snapshots form a chain and the third deletion fails.
        // Only confirmed removals are pruned, leaving snap-3 as the consistent
        // root and head, and the partial result must still be persisted.
        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("pfb-data");
        let backend = Arc::new(PartialFailBackend::new(
            data_root.clone(),
            ["snap-3".to_string()],
        ));
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            backend as Arc<dyn StorageBackend>,
            tmp.path().to_path_buf(),
        ));

        // Real registration topology: subvolume stand-in under the stub's
        // data root, workspace symlink pointing at it, registered by that path.
        let subvol = data_root.join("ws-partial");
        std::fs::create_dir_all(&subvol).unwrap();
        let ws_path = tmp.path().join("ws-link");
        std::os::unix::fs::symlink(&subvol, &ws_path).unwrap();

        let mut idx = SnapshotIndex::new(ws_path.clone());
        let now = Utc::now();
        for (i, off) in [0i64, 1, 2, 3, 4].iter().enumerate() {
            let snapshot_id = format!("snap-{}", i + 1);
            idx.snapshots.insert(
                snapshot_id.clone(),
                make_snapshot_meta_at(false, now - Duration::seconds(*off)),
            );
            idx.governed_evidence.insert(
                snapshot_id.clone(),
                GuardedCheckpointEvidenceV2 {
                    ws_id: "ws-partial".to_string(),
                    registered_path: ws_path.to_string_lossy().into_owned(),
                    generation: WorkspaceGenerationTokenV2::from_bytes([1; 32]),
                    checkpoint_id: snapshot_id.clone(),
                    operation_digest: [i as u8; 32],
                    caller_uid: 1000,
                    outcome: GuardedCheckpointOutcomeV2::Created { snapshot_id },
                },
            );
        }
        // Real DAG chain: snap-1 <- snap-2 <- snap-3 <- snap-4 <- snap-5,
        // head at snap-5 with the LIVE_CHILD marker.
        for i in 1..=5usize {
            let id = format!("snap-{}", i);
            let meta = idx.snapshots.get_mut(&id).unwrap();
            meta.parent_id = (i > 1).then(|| format!("snap-{}", i - 1));
            meta.child_ids = if i < 5 {
                vec![format!("snap-{}", i + 1)]
            } else {
                vec![ws_ckpt_common::LIVE_CHILD.to_string()]
            };
        }
        idx.head = Some("snap-5".to_string());
        state
            .register_workspace("ws-partial".to_string(), ws_path.clone(), idx)
            .unwrap();

        // keep=0 → all 5 are removal candidates. cleanup_snapshots returns
        // Ok(Response) for routing errors (e.g. WorkspaceNotFound) but Err
        // for partial backend failure — so the user-facing CLI exits non-zero.
        let result = cleanup_snapshots(&state, "ws-partial", Some(0)).await;
        let err = result.expect_err("partial failure must bubble up as Err");
        let msg = format!("{:#}", err);
        assert!(
            msg.contains("4/5"),
            "error should report deleted/total, got: {}",
            msg
        );
        assert!(
            msg.contains("snap-3"),
            "error should name the failed id, got: {}",
            msg
        );

        // In-memory index: the failed snapshot was never removed or rewritten
        // before the backend result, and pruning the confirmed removals leaves
        // a consistent DAG.
        let arc = state
            .get_by_wsid("ws-partial")
            .expect("ws still registered");
        let ws = arc.read().await;
        assert_eq!(ws.index.snapshots.len(), 1, "only the failed snap remains");
        let m3 = ws.index.snapshots.get("snap-3").expect("snap-3 retained");
        assert_eq!(
            m3.parent_id, None,
            "ancestors snap-1/2 were deleted — parent must be None, not dangling"
        );
        assert!(
            m3.child_ids
                .contains(&ws_ckpt_common::LIVE_CHILD.to_string()),
            "snap-3 became head — LIVE_CHILD marker must move with it, got {:?}",
            m3.child_ids
        );
        assert_eq!(
            ws.index.head.as_deref(),
            Some("snap-3"),
            "head must move onto the retained snap"
        );
        assert_eq!(ws.index.governed_evidence.len(), 1);
        assert!(ws.index.governed_evidence.contains_key("snap-3"));

        // Persisted index reflects the same — earlier successes were saved
        // even though the caller bailed.
        let on_disk = crate::index_store::load(&state.index_dir("ws-partial"))
            .await
            .expect("index.json saved");
        assert_eq!(on_disk.snapshots.len(), 1);
        assert!(on_disk.snapshots.contains_key("snap-3"));
        assert_eq!(
            on_disk.head.as_deref(),
            Some("snap-3"),
            "the reconciled index must be what got persisted"
        );
        assert_eq!(on_disk.snapshots["snap-3"].parent_id, None);
        assert_eq!(on_disk.governed_evidence.len(), 1);
        assert!(on_disk.governed_evidence.contains_key("snap-3"));
        drop(ws);
        assert!(matches!(
            list_snapshot_page(&state, Some("ws-partial"), 10, None, false, false).await.unwrap(),
            Response::ListPageOk { snapshots, next_cursor: None }
                if matches!(snapshots.as_slice(), [SnapshotListItem::Full(entry)] if entry.id == "snap-3")
        ));
    }

    /// Every path below `root` with its type, mtime and file content.
    fn tree(root: &std::path::Path) -> Vec<(PathBuf, std::fs::FileType, i64, i64, Vec<u8>)> {
        use std::os::unix::fs::MetadataExt;
        let mut found = Vec::new();
        let mut pending = vec![root.to_path_buf()];
        while let Some(path) = pending.pop() {
            let meta = std::fs::symlink_metadata(&path).unwrap();
            let content = if meta.is_file() {
                std::fs::read(&path).unwrap()
            } else {
                Vec::new()
            };
            if meta.is_dir() {
                pending.extend(
                    std::fs::read_dir(&path)
                        .unwrap()
                        .map(|entry| entry.unwrap().path()),
                );
            }
            found.push((
                path,
                meta.file_type(),
                meta.mtime(),
                meta.mtime_nsec(),
                content,
            ));
        }
        found.sort_by(|a, b| a.0.cmp(&b.0));
        found
    }

    #[tokio::test]
    async fn cleanup_preview_matches_cleanup_and_writes_nothing() {
        for keep in [Some(0), Some(2), Some(25), Some(30), None] {
            let tmp = tempfile::tempdir().unwrap();
            let data_root = tmp.path().join("data");
            let backend = Arc::new(PartialFailBackend::new(data_root.clone(), []));
            let state = Arc::new(DaemonState::new(
                test_config(),
                backend.clone(),
                tmp.path().join("state"),
            ));
            state.mark_bootstrapped();
            let subvol = data_root.join("ws-preview");
            std::fs::create_dir_all(&subvol).unwrap();
            let ws_path = tmp.path().join("ws-link");
            std::os::unix::fs::symlink(&subvol, &ws_path).unwrap();

            // 25 eligible snapshots in groups of five with equal timestamps.
            let now = Utc::now();
            let mut idx = SnapshotIndex::new(ws_path.clone());
            for i in 0..25 {
                idx.snapshots.insert(
                    format!("snap-{i:02}"),
                    make_snapshot_meta_at(false, now + Duration::seconds(i / 5)),
                );
            }
            idx.snapshots
                .insert("pinned".into(), make_snapshot_meta_at(true, now));
            let mut gone = make_snapshot_meta_at(false, now);
            gone.missing = true;
            idx.snapshots.insert("gone".into(), gone);
            state
                .register_workspace("ws-preview".into(), ws_path.clone(), idx)
                .unwrap();
            let arc = state.get_by_wsid("ws-preview").unwrap();
            // A cleanup would retry this save, so a preview must leave it pending.
            arc.write().await.cleanup_index_pending_persist = true;

            let files = tree(tmp.path());
            let index = serde_json::to_value(&arc.read().await.index).unwrap();
            let ws_ref = ws_path.to_str().unwrap();
            let Response::CleanupPreviewOk { preview } =
                crate::cleanup_plan::preview(&state, ws_ref, keep).await
            else {
                panic!("expected a preview for keep {keep:?}");
            };

            assert_eq!(backend.call_count(), 0, "preview must not reach deletion");
            assert_eq!(tree(tmp.path()), files, "preview must not write files");
            assert_eq!(
                serde_json::to_value(&arc.read().await.index).unwrap(),
                index
            );
            assert!(arc.read().await.cleanup_index_pending_persist);
            assert_eq!(preview.keep, keep.unwrap_or(20));
            assert_eq!(preview.ws_id, "ws-preview");
            assert_eq!((preview.pinned_count, preview.missing_count), (1, 1));
            assert_eq!(preview.remove_count + preview.retain_count, 25);
            assert_eq!(preview.remove.len() as u64, preview.remove_count.min(20));
            assert_eq!(preview.oldest_retained.is_none(), keep == Some(0));

            let Response::CleanupOk { mut removed } =
                cleanup_snapshots(&state, ws_ref, keep).await.unwrap()
            else {
                panic!("expected cleanup to succeed for keep {keep:?}");
            };
            removed.sort();
            assert_eq!(removed.len() as u64, preview.remove_count);
            // IDs follow the creation order here, so the oldest ones come first.
            let previewed: Vec<_> = preview.remove.into_iter().map(|snap| snap.id).collect();
            assert_eq!(previewed, removed[..previewed.len()]);
            if let Some(oldest) = preview.oldest_retained {
                assert!(arc.read().await.index.snapshots.contains_key(&oldest.id));
                assert!(removed.iter().all(|id| *id < oldest.id));
            }
        }
    }

    #[tokio::test]
    async fn cleanup_preview_does_not_set_up_storage() {
        let fx = GuardFixture::new("ws-cold");
        fx.add_snapshot("snap-1").await;
        let files = tree(fx._temp.path());

        let resp =
            crate::cleanup_plan::preview(&fx.state, fx.ws_link.to_str().unwrap(), Some(0)).await;

        assert!(
            matches!(
                &resp,
                Response::Error { code: ErrorCode::InternalError, message }
                    if message.contains("snapshot storage is not ready")
            ),
            "{resp:?}"
        );
        assert!(!fx.state.is_bootstrapped());
        assert_eq!(tree(fx._temp.path()), files);
    }

    #[tokio::test]
    async fn cleanup_index_save_failure_returns_err_with_partial_progress() {
        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("cleanup-save-fail-data");
        let backend = Arc::new(PartialFailBackend::new(data_root.clone(), []));
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            backend as Arc<dyn StorageBackend>,
            tmp.path().to_path_buf(),
        ));
        let ws_id = "ws-cleanup-index-fail";
        let subvol = data_root.join(ws_id);
        std::fs::create_dir_all(&subvol).unwrap();
        let ws_path = tmp.path().join("ws-cleanup-link");
        std::os::unix::fs::symlink(&subvol, &ws_path).unwrap();

        let idx = chain_index(&ws_path, ws_id, 3);
        let snap_dir = state.index_dir(ws_id);
        std::fs::create_dir_all(&snap_dir).unwrap();
        index_store::save(&snap_dir, &idx).await.unwrap();
        state
            .register_workspace(ws_id.to_string(), ws_path.clone(), idx)
            .unwrap();

        let index_path = snap_dir.join(ws_ckpt_common::INDEX_FILE);
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(&index_path);
        let err = cleanup_snapshots(&state, ws_id, Some(1))
            .await
            .expect_err("cleanup must return Err when index save fails");
        let message = format!("{err:#}");
        assert!(message.contains("deleted 2/2"), "{message}");
        assert!(
            message.contains("snap-1") && message.contains("snap-2"),
            "{message}"
        );
        assert!(message.contains("cleanup persistence failed"), "{message}");
        assert!(message.contains("index.json"), "{message}");
        assert!(
            message.contains("injected atomic rename failure"),
            "{message}"
        );

        let arc = state
            .get_by_wsid(ws_id)
            .expect("workspace still registered");
        assert_eq!(arc.read().await.index.snapshots.len(), 1);
        assert!(arc.read().await.index.snapshots.contains_key("snap-3"));
        let on_disk = index_store::load(&snap_dir).await.unwrap();
        assert_eq!(on_disk.snapshots.len(), 3);
    }

    #[tokio::test]
    async fn cleanup_index_save_failure_keeps_backend_failure_visible() {
        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("cleanup-both-fail-data");
        let backend = Arc::new(PartialFailBackend::new(
            data_root.clone(),
            ["snap-3".to_string()],
        ));
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            backend as Arc<dyn StorageBackend>,
            tmp.path().to_path_buf(),
        ));
        let ws_id = "ws-cleanup-both-fail";
        let subvol = data_root.join(ws_id);
        std::fs::create_dir_all(&subvol).unwrap();
        let ws_path = tmp.path().join("ws-cleanup-both-link");
        std::os::unix::fs::symlink(&subvol, &ws_path).unwrap();

        let idx = chain_index(&ws_path, ws_id, 3);
        let snap_dir = state.index_dir(ws_id);
        std::fs::create_dir_all(&snap_dir).unwrap();
        index_store::save(&snap_dir, &idx).await.unwrap();
        state
            .register_workspace(ws_id.to_string(), ws_path.clone(), idx)
            .unwrap();

        let index_path = snap_dir.join(ws_ckpt_common::INDEX_FILE);
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(&index_path);
        let err = cleanup_snapshots(&state, ws_id, Some(0))
            .await
            .expect_err("cleanup must return Err when index save and deletes fail");
        let message = format!("{err:#}");
        assert!(message.contains("deleted 2/3"), "{message}");
        assert!(message.contains("cleanup persistence failed"), "{message}");
        assert!(message.contains("index.json"), "{message}");
        assert!(
            message.contains("simulated backend failure for snap-3"),
            "{message}"
        );
    }

    #[tokio::test]
    async fn cleanup_index_save_failure_retries_persistence_on_next_cleanup() {
        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("cleanup-retry-data");
        let backend = Arc::new(PartialFailBackend::new(data_root.clone(), []));
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            backend as Arc<dyn StorageBackend>,
            tmp.path().to_path_buf(),
        ));
        let ws_id = "ws-cleanup-retry";
        let subvol = data_root.join(ws_id);
        std::fs::create_dir_all(&subvol).unwrap();
        let ws_path = tmp.path().join("ws-cleanup-retry-link");
        std::os::unix::fs::symlink(&subvol, &ws_path).unwrap();

        let idx = chain_index(&ws_path, ws_id, 3);
        let snap_dir = state.index_dir(ws_id);
        std::fs::create_dir_all(&snap_dir).unwrap();
        index_store::save(&snap_dir, &idx).await.unwrap();
        state
            .register_workspace(ws_id.to_string(), ws_path.clone(), idx)
            .unwrap();

        let index_path = snap_dir.join(ws_ckpt_common::INDEX_FILE);
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(&index_path);
        let err = cleanup_snapshots(&state, ws_id, Some(1))
            .await
            .expect_err("first cleanup must return Err when index save fails");
        let message = format!("{err:#}");
        assert!(message.contains("deleted 2/2"), "{message}");
        assert!(message.contains("cleanup persistence failed"), "{message}");

        // Retry while persistence is still failing: no snapshots are removed,
        // but the stale on-disk index must still be surfaced as an error.
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(&index_path);
        let err = cleanup_snapshots(&state, ws_id, Some(1))
            .await
            .expect_err("retry must fail while index persistence still fails");
        let message = format!("{err:#}");
        assert!(message.contains("deleted 0/0"), "{message}");
        assert!(message.contains("cleanup persistence failed"), "{message}");
        assert_eq!(
            index_store::load(&snap_dir).await.unwrap().snapshots.len(),
            3
        );

        // Once persistence succeeds, the retry completes and flushes the index.
        let response = cleanup_snapshots(&state, ws_id, Some(1))
            .await
            .expect("retry must succeed once index persistence succeeds");
        assert!(matches!(
            response,
            Response::CleanupOk { ref removed } if removed.is_empty()
        ));
        let on_disk = index_store::load(&snap_dir).await.unwrap();
        assert_eq!(on_disk.snapshots.len(), 1);
        assert!(on_disk.snapshots.contains_key("snap-3"));

        // A subsequent no-op cleanup stays successful without extra work.
        let response = cleanup_snapshots(&state, ws_id, Some(1)).await.unwrap();
        assert!(matches!(
            response,
            Response::CleanupOk { ref removed } if removed.is_empty()
        ));
    }

    #[tokio::test]
    async fn cleanup_manifest_only_failure_uses_neutral_prefix_and_keeps_index_clean() {
        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("cleanup-manifest-fail-data");
        let backend = Arc::new(PartialFailBackend::new(data_root.clone(), []));
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            backend as Arc<dyn StorageBackend>,
            tmp.path().to_path_buf(),
        ));
        let ws_id = "ws-cleanup-manifest-fail";
        let subvol = data_root.join(ws_id);
        std::fs::create_dir_all(&subvol).unwrap();
        let ws_path = tmp.path().join("ws-cleanup-manifest-fail-link");
        std::os::unix::fs::symlink(&subvol, &ws_path).unwrap();

        let idx = chain_index(&ws_path, ws_id, 3);
        let snap_dir = state.index_dir(ws_id);
        std::fs::create_dir_all(&snap_dir).unwrap();
        index_store::save(&snap_dir, &idx).await.unwrap();
        state
            .register_workspace(ws_id.to_string(), ws_path.clone(), idx)
            .unwrap();

        let manifest_path = state.state_dir.join("state.json");
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(manifest_path);
        let err = cleanup_snapshots(&state, ws_id, Some(1))
            .await
            .expect_err("cleanup must return Err when manifest save fails");
        let message = format!("{err:#}");
        assert!(message.contains("cleanup persistence failed"), "{message}");
        assert!(message.contains("save_manifest failed"), "{message}");
        assert_eq!(
            index_store::load(&snap_dir).await.unwrap().snapshots.len(),
            1
        );
        let retry = cleanup_snapshots(&state, ws_id, Some(1)).await.unwrap();
        assert!(matches!(
            retry,
            Response::CleanupOk { ref removed } if removed.is_empty()
        ));
    }

    /// Chain fixture: snap-1 <- ... <- snap-`n`, head at snap-n carrying the
    /// LIVE_CHILD marker, each snap with a governed-evidence receipt.
    fn chain_index(ws_path: &Path, ws_id: &str, n: usize) -> SnapshotIndex {
        let mut idx = SnapshotIndex::new(ws_path.to_path_buf());
        let now = Utc::now();
        for i in 1..=n {
            let id = format!("snap-{}", i);
            let mut meta = make_snapshot_meta_at(false, now - Duration::seconds((n - i) as i64));
            meta.parent_id = (i > 1).then(|| format!("snap-{}", i - 1));
            meta.child_ids = if i < n {
                vec![format!("snap-{}", i + 1)]
            } else {
                vec![ws_ckpt_common::LIVE_CHILD.to_string()]
            };
            idx.snapshots.insert(id.clone(), meta);
            idx.governed_evidence.insert(
                id.clone(),
                GuardedCheckpointEvidenceV2 {
                    ws_id: ws_id.to_string(),
                    registered_path: ws_path.to_string_lossy().into_owned(),
                    generation: WorkspaceGenerationTokenV2::from_bytes([1; 32]),
                    checkpoint_id: id.clone(),
                    operation_digest: [i as u8; 32],
                    caller_uid: 1000,
                    outcome: GuardedCheckpointOutcomeV2::Created { snapshot_id: id },
                },
            );
        }
        idx.head = Some(format!("snap-{}", n));
        idx
    }

    #[tokio::test]
    async fn deleting_absent_exact_id_never_retargets_its_prefix_peer() {
        for gc_before_delete in [false, true] {
            for scoped in [false, true] {
                let fx = GuardFixture::new("ws-exact");
                fx.add_snapshot("snap-1").await;
                fx.add_snapshot("snap-10").await;
                let peer = fx
                    .state
                    .backend
                    .snapshots_root()
                    .join(&fx.ws_id)
                    .join("snap-10");
                std::fs::create_dir_all(&peer).unwrap();
                std::fs::write(peer.join("canary"), "preserved").unwrap();
                let arc = fx.state.get_by_wsid(&fx.ws_id).unwrap();
                index_store::save(&fx.state.index_dir(&fx.ws_id), &arc.read().await.index)
                    .await
                    .unwrap();
                fx.state.save_manifest().await.unwrap();
                let state = if gc_before_delete {
                    let manifest = ws_ckpt_common::persist::load_state(&fx.state.state_dir)
                        .unwrap()
                        .unwrap();
                    Arc::new(
                        DaemonState::rebuild_from_persisted(
                            &manifest,
                            test_config(),
                            fx.state.backend.clone(),
                            fx.state.state_dir.clone(),
                            "persisted",
                        )
                        .await
                        .unwrap(),
                    )
                } else {
                    fx.state.clone()
                };
                state.mark_bootstrapped();
                // Includes the first NotFound that removes a stale record and
                // identical retries, with and without force or workspace scope.
                for force in [false, false, true, true] {
                    let response = crate::dispatcher::dispatch(
                        &state,
                        ws_ckpt_common::Request::Delete {
                            workspace: scoped.then(|| fx.ws_id.clone()),
                            snapshot: "snap-1".into(),
                            force,
                        },
                    )
                    .await;
                    assert!(
                        matches!(
                            response,
                            Response::Error {
                                code: ErrorCode::SnapshotNotFound,
                                ..
                            }
                        ),
                        "{response:?}"
                    );
                    assert!(state
                        .get_by_wsid(&fx.ws_id)
                        .unwrap()
                        .read()
                        .await
                        .index
                        .snapshots
                        .contains_key("snap-10"));
                    assert_eq!(
                        std::fs::read_to_string(peer.join("canary")).unwrap(),
                        "preserved"
                    );
                }
            }
        }
    }

    #[tokio::test]
    async fn restart_reconciles_interrupted_cleanup_and_preserves_evidence() {
        let fx = GuardFixture::new("ws-reconcile");
        let arc = fx.state.get_by_wsid(&fx.ws_id).unwrap();
        let mut index = chain_index(&fx.ws_link, &fx.ws_id, 5);
        for id in ["snap-2", "snap-3", "snap-5"] {
            index.governed_evidence.remove(id);
        }
        index.snapshots.get_mut("snap-5").unwrap().pinned = true;
        index.snapshots.get_mut("snap-1").unwrap().missing = true;
        arc.write().await.replace_index(index.clone());
        index_store::save(&fx.state.index_dir(&fx.ws_id), &index)
            .await
            .unwrap();
        fx.state.save_manifest().await.unwrap();
        let manifest = ws_ckpt_common::persist::load_state(&fx.state.state_dir)
            .unwrap()
            .unwrap();
        let snapshots = fx.state.backend.snapshots_root().join(&fx.ws_id);
        // Persisted chain survives a crash after physical deletion of snap-2/3.
        // snap-4 is governed, snap-5 pinned, and an orphan has no index entry.
        for id in ["snap-1", "orphan", ".hidden", "index.json"] {
            std::fs::create_dir_all(snapshots.join(id)).unwrap();
            std::fs::write(snapshots.join(id).join("canary"), id).unwrap();
        }
        for _ in 0..2 {
            let restarted = Arc::new(
                DaemonState::rebuild_from_persisted(
                    &manifest,
                    test_config(),
                    fx.state.backend.clone(),
                    fx.state.state_dir.clone(),
                    "persisted",
                )
                .await
                .unwrap(),
            );
            let restored = index_store::load(&restarted.index_dir(&fx.ws_id))
                .await
                .unwrap();
            assert_eq!(restored.snapshots.len(), 6);
            assert!(restored.snapshots.contains_key(".hidden"));
            assert!(restored.snapshots.contains_key("index.json"));
            assert!(!restored.snapshots.contains_key("snap-2"));
            assert!(!restored.snapshots.contains_key("snap-3"));
            assert!(!restored.snapshots["snap-1"].missing);
            assert_eq!(
                restored.snapshots["snap-4"].parent_id.as_deref(),
                Some("snap-1")
            );
            assert_eq!(restored.snapshots["snap-1"].child_ids, vec!["snap-4"]);
            assert!(restored.snapshots["snap-4"].missing);
            assert!(restored.snapshots["snap-5"].missing);
            assert_eq!(restored.governed_evidence, index.governed_evidence);
            assert_eq!(restored.head.as_deref(), Some("snap-5"));
            assert!(!restored.snapshots["orphan"].missing);
            assert!(restored.snapshots["orphan"].pinned);
            assert!(restored.recovered_orphans.contains("orphan"));
            assert_eq!(restored.snapshots["orphan"].parent_id, None);
            let Response::ListOk { snapshots: listed } =
                list_snapshots(&restarted, &fx.ws_id, false).await.unwrap()
            else {
                panic!("expected list response");
            };
            assert_eq!(listed.len(), 6);
            for orphans_only in [false, true] {
                let expected_count = if orphans_only { 3 } else { 6 };
                assert!(matches!(
                    list_snapshot_page(&restarted, Some(&fx.ws_id), 10, None, orphans_only, false).await.unwrap(),
                    Response::ListPageOk { snapshots, next_cursor: None } if snapshots.len() == expected_count
                ));
            }
            for (from, to) in [("snap-4", None), ("snap-1", Some("snap-4"))] {
                assert!(matches!(
                    diff_snapshots(&restarted, &fx.ws_id, from, to)
                        .await
                        .unwrap(),
                    Response::Error {
                        code: ErrorCode::SnapshotNotFound,
                        ..
                    }
                ));
            }
            assert!(matches!(
                crate::workspace_mgr::delete_snapshot(&restarted, &fx.ws_id, "snap-4", false)
                    .await
                    .unwrap(),
                Response::Error {
                    code: ErrorCode::SnapshotNotFound,
                    ..
                }
            ));
            let restored = index_store::load(&restarted.index_dir(&fx.ws_id))
                .await
                .unwrap();
            assert_eq!(restored.governed_evidence, index.governed_evidence);
            for id in ["snap-1", "orphan", ".hidden", "index.json"] {
                assert_eq!(
                    std::fs::read_to_string(snapshots.join(id).join("canary")).unwrap(),
                    id
                );
            }
        }
    }

    #[tokio::test]
    async fn cleanup_not_found_prunes_ordinary_record_but_keeps_failed_delete() {
        let temp = tempfile::tempdir().unwrap();
        let backend = Arc::new(
            PartialFailBackend::new(temp.path().join("data"), ["snap-2".to_string()])
                .with_not_found(["snap-1".to_string()]),
        );
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend.clone(),
            temp.path().join("state"),
        ));
        let subvol = backend.data_root().join("ws-ordinary");
        std::fs::create_dir_all(&subvol).unwrap();
        let link = temp.path().join("workspace");
        std::os::unix::fs::symlink(&subvol, &link).unwrap();
        let mut index = chain_index(&link, "ws-ordinary", 2);
        index.governed_evidence.clear();
        state
            .register_workspace("ws-ordinary".into(), link, index)
            .unwrap();
        assert!(cleanup_snapshots(&state, "ws-ordinary", Some(0))
            .await
            .is_err());
        let index = index_store::load(&state.index_dir("ws-ordinary"))
            .await
            .unwrap();
        assert_eq!(index.snapshots.len(), 1);
        assert!(!index.snapshots["snap-2"].missing);
        assert_eq!(index.snapshots["snap-2"].parent_id, None);
        assert_eq!(index.head.as_deref(), Some("snap-2"));
    }

    #[tokio::test]
    async fn cleanup_not_found_marks_missing_and_stops_recleaning() {
        // A NotFound entry remains in the DAG but is marked `missing`, persisted,
        // and excluded from later cleanup passes.
        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("nf-data");
        let backend = Arc::new(
            PartialFailBackend::new(data_root.clone(), std::iter::empty())
                .with_not_found(["snap-2".to_string()]),
        );
        let state = Arc::new(crate::state::DaemonState::new(
            test_config(),
            backend.clone() as Arc<dyn StorageBackend>,
            tmp.path().to_path_buf(),
        ));

        let subvol = data_root.join("ws-nf");
        std::fs::create_dir_all(&subvol).unwrap();
        let ws_path = tmp.path().join("ws-nf-link");
        std::os::unix::fs::symlink(&subvol, &ws_path).unwrap();
        let idx = chain_index(&ws_path, "ws-nf", 3);
        state
            .register_workspace("ws-nf".to_string(), ws_path.clone(), idx)
            .unwrap();

        // keep=0 → all three selected; snap-2 comes back NotFound. NotFound
        // is not a failure → no bail, the CLI stays exit-zero.
        let resp = cleanup_snapshots(&state, "ws-nf", Some(0)).await.unwrap();
        match resp {
            Response::CleanupOk { removed } => {
                let mut r = removed;
                r.sort();
                assert_eq!(r, vec!["snap-1".to_string(), "snap-3".to_string()]);
            }
            other => panic!("expected CleanupOk, got {:?}", other),
        }
        assert_eq!(backend.call_count(), 1);

        let arc = state.get_by_wsid("ws-nf").expect("registered");
        {
            let ws = arc.read().await;
            assert_eq!(ws.index.snapshots.len(), 1);
            let m2 = ws.index.snapshots.get("snap-2").expect("retained");
            assert!(m2.missing, "NotFound entry must be flagged missing");
            assert_eq!(m2.parent_id, None, "deleted ancestors must relink");
            assert_eq!(ws.index.head.as_deref(), Some("snap-2"));
            assert!(m2
                .child_ids
                .contains(&ws_ckpt_common::LIVE_CHILD.to_string()));
        }
        let on_disk = crate::index_store::load(&state.index_dir("ws-nf"))
            .await
            .expect("NotFound marker persisted");
        assert!(on_disk.snapshots["snap-2"].missing);
        assert!(on_disk.governed_evidence.contains_key("snap-2"));

        // Second pass: the missing entry must NOT be re-selected — no
        // backend call, no churn, no repeated warnings.
        let resp = cleanup_snapshots(&state, "ws-nf", Some(0)).await.unwrap();
        match resp {
            Response::CleanupOk { removed } => assert!(removed.is_empty()),
            other => panic!("expected CleanupOk, got {:?}", other),
        }
        assert_eq!(
            backend.call_count(),
            1,
            "missing entries must not be re-cleaned on every pass"
        );
    }

    #[tokio::test]
    async fn checkpoint_index_save_failure_preserves_live_index_and_head() {
        let tmp = tempfile::tempdir().unwrap();
        let data_root = tmp.path().join("ckpt-save-fail-data");
        let backend = Arc::new(PartialFailBackend::new(
            data_root.clone(),
            ["snap-3".to_string()],
        ));
        let state = Arc::new(DaemonState::new(
            test_config(),
            backend as Arc<dyn StorageBackend>,
            tmp.path().join("state"),
        ));

        let ws_id = "ws-save-fail";
        let subvol = data_root.join(ws_id);
        std::fs::create_dir_all(&subvol).unwrap();
        std::fs::write(subvol.join("file.txt"), b"content").unwrap();
        let ws_path = tmp.path().join("ws-link");
        std::os::unix::fs::symlink(&subvol, &ws_path).unwrap();

        let initial_index = chain_index(&ws_path, ws_id, 1);
        let snap_dir = state.index_dir(ws_id);
        std::fs::create_dir_all(&snap_dir).unwrap();
        index_store::save(&snap_dir, &initial_index).await.unwrap();
        state
            .register_workspace(ws_id.to_string(), ws_path.clone(), initial_index)
            .unwrap();

        // Inject a rename failure after the new index is synced, preserving the
        // existing on-disk index while backend.create_snapshot succeeds.
        let index_path = snap_dir.join(ws_ckpt_common::INDEX_FILE);
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(&index_path);

        let err = checkpoint(&state, ws_id, "snap-2", Some("blocked".into()), None, false)
            .await
            .expect_err("checkpoint must return Err when index_store::save fails");
        assert!(
            format!("{err:#}").contains("index.json"),
            "unexpected save error: {err:#}"
        );
        let snapshot_path = state.backend.snapshots_root().join(ws_id).join("snap-2");
        assert!(!snapshot_path.exists());

        let arc = state.get_by_wsid(ws_id).expect("workspace registered");
        {
            let ws = arc.read().await;
            assert_eq!(
                ws.index.head.as_deref(),
                Some("snap-1"),
                "failed save must not advance live head"
            );
            assert_eq!(
                ws.index.snapshots.len(),
                1,
                "failed save must not insert phantom snapshot into live index"
            );
            assert!(!ws.index.snapshots.contains_key("snap-2"));
            assert_eq!(
                ws.index.snapshots["snap-1"].child_ids,
                vec![ws_ckpt_common::LIVE_CHILD.to_string()],
                "failed save must preserve LIVE_CHILD on old head"
            );
            assert_eq!(
                ws.snapshot_keys().len(),
                1,
                "failed save must not insert phantom key into snapshot_order"
            );
        }

        let on_disk = index_store::load(&snap_dir).await.unwrap();
        assert_eq!(on_disk.head.as_deref(), Some("snap-1"));
        assert_eq!(on_disk.snapshots.len(), 1);
        assert_eq!(
            on_disk.snapshots["snap-1"].child_ids,
            vec![ws_ckpt_common::LIVE_CHILD.to_string()]
        );

        // The failed save must leave the same ID available for a retry.
        let resp = checkpoint(&state, ws_id, "snap-2", Some("ok".into()), None, false)
            .await
            .unwrap();
        assert!(
            matches!(resp, Response::CheckpointOk { ref snapshot_id } if snapshot_id == "snap-2"),
            "expected CheckpointOk(snap-2), got {resp:?}"
        );

        assert!(snapshot_path.is_dir());
        let ws = arc.read().await;
        assert_eq!(ws.index.head.as_deref(), Some("snap-2"));
        assert_eq!(ws.index.snapshots.len(), 2);
        assert_eq!(
            ws.index.snapshots["snap-1"].child_ids,
            vec!["snap-2".to_string()]
        );
        assert_eq!(
            ws.index.snapshots["snap-2"].parent_id.as_deref(),
            Some("snap-1")
        );
        assert_eq!(
            ws.index.snapshots["snap-2"].child_ids,
            vec![ws_ckpt_common::LIVE_CHILD.to_string()]
        );
        assert_eq!(ws.snapshot_keys().len(), 2);
        drop(ws);

        let on_disk = index_store::load(&snap_dir).await.unwrap();
        assert_eq!(on_disk.head.as_deref(), Some("snap-2"));
        assert_eq!(on_disk.snapshots.len(), 2);

        // A failed cleanup must keep the old index and report both failures.
        ws_ckpt_common::persist::test_support::fail_next_atomic_rename(index_path);
        let err = checkpoint(&state, ws_id, "snap-3", None, None, false)
            .await
            .expect_err("a failed save and cleanup must return Err");
        let message = format!("{err:#}");
        assert!(message.contains("index.json"), "{message}");
        assert!(
            message.contains("injected atomic rename failure"),
            "{message}"
        );
        assert!(message.contains("simulated backend failure"), "{message}");
        assert!(message.contains("reconcile the workspace"), "{message}");
        assert!(state
            .backend
            .snapshots_root()
            .join(ws_id)
            .join("snap-3")
            .is_dir());
        let ws = arc.read().await;
        assert_eq!(ws.index.head.as_deref(), Some("snap-2"));
        assert!(!ws.index.snapshots.contains_key("snap-3"));
        assert_eq!(ws.snapshot_keys().len(), 2);
        assert_eq!(
            index_store::load(&snap_dir).await.unwrap().head.as_deref(),
            Some("snap-2")
        );
    }
}
