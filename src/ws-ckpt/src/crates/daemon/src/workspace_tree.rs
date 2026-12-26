//! Build deterministic, read-only views of workspace and local checkpoint ancestry.

use anyhow::{ensure, Context, Result};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;
use ws_ckpt_common::{ErrorCode, Response, SnapshotTreeNode, WorkspaceTreeNode};

use crate::workspace_mgr::{FORK_INITIAL_SNAPSHOT_ID, PROMOTED_ORIGIN_FILE};
use crate::{lineage, state::DaemonState, workspace_actions};

fn matches_snapshot(
    state: &DaemonState,
    workspace: &str,
    snapshot: &str,
    recorded: Option<[u8; 16]>,
) -> bool {
    recorded.is_some_and(|expected| {
        state
            .backend
            .snapshot_uuid(workspace, snapshot)
            .is_ok_and(|actual| actual == expected)
    })
}

/// Callers hold the lifecycle lock so a planned removal cannot appear halfway through a read.
pub(crate) async fn inventory(state: &DaemonState) -> Result<BTreeMap<String, WorkspaceTreeNode>> {
    let marks = workspace_actions::marks(state).await?;
    let mut registry = BTreeMap::new();
    for workspace in state.all_workspaces() {
        let (ws_id, path, snapshot_count) = {
            let ws = workspace.read().await;
            (
                ws.ws_id.clone(),
                ws.path.display().to_string(),
                ws.index.snapshots.len(),
            )
        };
        let origin = lineage::origin(state, &ws_id).await?;
        let mut source_registered = false;
        let mut source_available = false;
        if let Some(edge) = &origin {
            if let Some(parent) = state.get_by_wsid(&edge.source_ws_id) {
                source_registered = true;
                source_available = parent
                    .read()
                    .await
                    .index
                    .snapshots
                    .get(&edge.source_snapshot_id)
                    .is_some_and(|meta| !meta.missing)
                    && matches_snapshot(
                        state,
                        &edge.source_ws_id,
                        &edge.source_snapshot_id,
                        edge.source_snapshot_uuid,
                    );
            }
        }
        let retained_at = marks.get(&ws_id).copied();
        registry.insert(
            ws_id.clone(),
            WorkspaceTreeNode {
                recovery_pending: state.mutation_reserved(&ws_id)
                    || state
                        .index_dir(&ws_id)
                        .join("fork-pending.json")
                        .try_exists()?,
                ws_id,
                path,
                snapshot_count,
                retained_at,
                depth: 0,
                target: false,
                source_available,
                source_registered,
                source_ws_id: origin.as_ref().map(|o| o.source_ws_id.clone()),
                source_snapshot_id: origin.as_ref().map(|o| o.source_snapshot_id.clone()),
                reconnected_from: origin.and_then(|o| o.reconnected_from),
            },
        );
    }
    Ok(registry)
}

// Both trees have one parent per node. Walk the entire ancestor chain even
// for a short view so a cycle outside the displayed range is diagnosed.
fn scope(
    parents: &BTreeMap<String, Option<String>>,
    target: &str,
    all: bool,
) -> Result<Vec<(String, u32)>> {
    let mut children: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
    for (id, parent) in parents {
        if let Some(parent) = parent {
            children.entry(parent).or_default().push(id);
        }
    }
    let mut root = target;
    let mut seen = BTreeSet::new();
    while let Some(parent) = parents.get(root).context("missing target")? {
        ensure!(seen.insert(root), "provenance cycle at {root}");
        if !parents.contains_key(parent) {
            break;
        }
        root = parent;
    }
    if !all {
        root = parents[target]
            .as_deref()
            .filter(|p| parents.contains_key(*p))
            .unwrap_or(target);
    }
    let mut stack = vec![(root, 0)];
    let mut nodes = Vec::new();
    while let Some((id, depth)) = stack.pop() {
        nodes.push((id.to_owned(), depth));
        if all || id == root || id == target {
            if let Some(kids) = children.get(id) {
                stack.extend(kids.iter().rev().map(|kid| (*kid, depth + 1)));
            }
        }
    }
    Ok(nodes)
}

pub(crate) fn family(
    mut registry: BTreeMap<String, WorkspaceTreeNode>,
    target: &str,
    all: bool,
) -> Result<Vec<WorkspaceTreeNode>> {
    let parents = registry
        .iter()
        .map(|(id, n)| (id.clone(), n.source_ws_id.clone()))
        .collect();
    scope(&parents, target, all)?
        .into_iter()
        .map(|(id, depth)| {
            let mut node = registry.remove(&id).context("missing tree node")?;
            node.depth = depth;
            node.target = id == target;
            Ok(node)
        })
        .collect()
}

/// Show the local neighbourhood or all descendants of the registered root.
pub async fn tree(state: &Arc<DaemonState>, workspace: &str, all: bool) -> Result<Response> {
    let _guard = state.init_lock.lock().await;
    let Some(target) = state.resolve_workspace(workspace).await else {
        return Ok(Response::Error {
            code: ErrorCode::WorkspaceNotFound,
            message: format!("workspace not found: {workspace}"),
        });
    };
    let target_ws_id = target.read().await.ws_id.clone();
    let nodes = match family(inventory(state).await?, &target_ws_id, all) {
        Ok(nodes) => nodes,
        Err(error) => {
            return Ok(Response::Error {
                code: ErrorCode::InternalError,
                message: error.to_string(),
            })
        }
    };
    let root_ws_id = nodes.first().context("empty workspace tree")?.ws_id.clone();
    let warnings = nodes
        .iter()
        .filter_map(|node| {
            node.source_ws_id
                .as_ref()
                .filter(|_| !node.source_registered)
                .map(|id| format!("{}: source {id} is not registered", node.ws_id))
        })
        .collect();
    Ok(Response::WorkspaceTreeOk {
        target_ws_id,
        root_ws_id,
        nodes,
        warnings,
    })
}

pub(crate) async fn snapshots(
    state: &DaemonState,
    workspace: &str,
    snapshot: &str,
    all: bool,
) -> Result<Response> {
    let _guard = state.init_lock.lock().await;
    let target = state
        .resolve_workspace(workspace)
        .await
        .context("workspace not found")?;
    let ws = target.read().await;
    let (id, _) = ws
        .index
        .resolve_by_prefix(snapshot)
        .map_err(|reason| anyhow::anyhow!("cannot resolve snapshot {snapshot:?}: {reason:?}"))?;
    let parents = ws
        .index
        .snapshots
        .iter()
        .map(|(id, meta)| (id.clone(), meta.parent_id.clone()))
        .collect();
    let origin = match lineage::origin(state, &ws.ws_id).await? {
        Some(origin) => Some(origin),
        None => lineage::read(&state.index_dir(&ws.ws_id).join(PROMOTED_ORIGIN_FILE)).await?,
    };
    let initial_uuid = origin.and_then(|record| record.initial_snapshot_uuid);
    let nodes = scope(&parents, id, all)?
        .into_iter()
        .map(|(key, depth)| {
            let meta = &ws.index.snapshots[&key];
            SnapshotTreeNode {
                target: key == *id,
                head: ws.index.head.as_ref() == Some(&key),
                initial: key == FORK_INITIAL_SNAPSHOT_ID
                    && !meta.missing
                    && matches_snapshot(state, &ws.ws_id, &key, initial_uuid),
                available: !meta.missing,
                parent_id: meta.parent_id.clone(),
                id: key,
                depth,
            }
        })
        .collect();
    Ok(Response::SnapshotTreeOk {
        ws_id: ws.ws_id.clone(),
        nodes,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn local_scope_includes_siblings_but_excludes_cousins() {
        let parents = BTreeMap::from([
            ("a".into(), None),
            ("b".into(), Some("a".into())),
            ("c".into(), Some("b".into())),
            ("d".into(), Some("b".into())),
            ("e".into(), Some("c".into())),
            ("f".into(), Some("d".into())),
        ]);
        let ids = |all| {
            scope(&parents, "c", all)
                .unwrap()
                .into_iter()
                .map(|(id, _)| id)
                .collect::<Vec<_>>()
        };
        assert_eq!(ids(false), ["b", "c", "e", "d"]);
        assert_eq!(ids(true), ["a", "b", "c", "e", "d", "f"]);
    }
}
