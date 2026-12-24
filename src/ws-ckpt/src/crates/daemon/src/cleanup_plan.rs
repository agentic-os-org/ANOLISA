//! Choose the snapshots that manual cleanup removes, and preview that choice.

use std::sync::Arc;

use chrono::{DateTime, Utc};
use ws_ckpt_common::{CleanupPreview, ErrorCode, Response, SnapshotIndex, SnapshotRef};

use crate::snapshot_mgr::workspace_not_found;
use crate::state::DaemonState;

const DEFAULT_KEEP: u32 = 20;

/// Bound the reply for workspaces with a long history.
const MAX_PREVIEW_ITEMS: usize = 20;

/// Every snapshot of a workspace, sorted by what manual cleanup does with it.
#[derive(Debug, PartialEq)]
pub(crate) struct CleanupPlan<'a> {
    pub(crate) keep: u32,
    /// Oldest first.
    pub(crate) remove: Vec<(DateTime<Utc>, &'a str)>,
    /// The newest eligible snapshots, oldest first.
    pub(crate) retain: Vec<(DateTime<Utc>, &'a str)>,
    pub(crate) pinned: usize,
    /// Unpinned, but the subvolume is already gone.
    pub(crate) missing: usize,
}

/// Cleanup and its preview must both use this function, so that they agree.
pub(crate) fn plan(index: &SnapshotIndex, keep: Option<u32>) -> CleanupPlan<'_> {
    let keep = keep.unwrap_or(DEFAULT_KEEP);
    let (mut pinned, mut missing) = (0, 0);
    let mut remove = Vec::new();
    for (id, meta) in &index.snapshots {
        if meta.pinned {
            pinned += 1;
        } else if meta.missing {
            // The subvolume is already gone (flagged by reconcile or by a
            // NotFound cleanup, #3053 review P2). Selecting the entry again
            // would retry and warn on every pass forever.
            missing += 1;
        } else {
            remove.push((meta.created_at, id.as_str()));
        }
    }
    // The map has no stable order, so the ID decides between equal timestamps.
    remove.sort_unstable();
    let retain = remove.split_off(remove.len().saturating_sub(keep as usize));
    CleanupPlan {
        keep,
        remove,
        retain,
        pinned,
        missing,
    }
}

fn snapshot_ref(&(created_at, id): &(DateTime<Utc>, &str)) -> SnapshotRef {
    SnapshotRef {
        id: id.to_string(),
        created_at,
    }
}

/// Report what cleanup would do now, without changing storage or daemon state.
pub(crate) async fn preview(
    state: &Arc<DaemonState>,
    workspace: &str,
    keep: Option<u32>,
) -> Response {
    let Some(arc) = state.resolve_workspace(workspace).await else {
        return workspace_not_found(workspace);
    };
    // Bootstrap can create directories and mount storage, so a preview must not
    // start it. Without it, the liveness check below would wrongly suggest recover.
    if !state.is_bootstrapped() {
        return Response::Error {
            code: ErrorCode::InternalError,
            message: "snapshot storage is not ready, and a preview does not set it up; \
                      retry after the daemon has started"
                .into(),
        };
    }
    let Some((ws_id, _mutation_guard)) = state.lock_workspace_mutation_if_current(&arc).await
    else {
        return workspace_not_found(workspace);
    };
    if let Some(resp) = state.detached_registration_error(&arc).await {
        return resp;
    }

    let ws = arc.read().await;
    let plan = plan(&ws.index, keep);
    Response::CleanupPreviewOk {
        preview: CleanupPreview {
            ws_id,
            keep: plan.keep,
            remove_count: plan.remove.len() as u64,
            remove: plan
                .remove
                .iter()
                .take(MAX_PREVIEW_ITEMS)
                .map(snapshot_ref)
                .collect(),
            retain_count: plan.retain.len() as u64,
            oldest_retained: plan.retain.first().map(snapshot_ref),
            pinned_count: plan.pinned as u64,
            missing_count: plan.missing as u64,
        },
    }
}

#[cfg(test)]
mod tests;
