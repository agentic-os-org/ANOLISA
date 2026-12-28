//! Reconnect children under the lifecycle lock. The manifest decides whether
//! an interrupted recover/unregister keeps the old or new edges.

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use tokio::fs;

use crate::state::DaemonState;
use crate::workspace_mgr::{write_fork_origin, ForkHop, ForkOrigin, FORK_ORIGIN_FILE};

const JOURNAL: &str = "reconnect.json";

pub(crate) async fn read<T: serde::de::DeserializeOwned>(path: &Path) -> Result<Option<T>> {
    match fs::symlink_metadata(path).await {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e).with_context(|| format!("inspect {path:?}")),
        Ok(meta) => ensure!(meta.is_file(), "expected a regular record at {path:?}"),
    }
    let bytes = fs::read(path)
        .await
        .with_context(|| format!("read {path:?}"))?;
    Ok(Some(
        serde_json::from_slice(&bytes).with_context(|| format!("parse {path:?}"))?,
    ))
}

pub(crate) async fn write<T: Serialize>(dir: &Path, name: &str, record: &T) -> Result<()> {
    let bytes = serde_json::to_vec(record)?;
    let dir = dir.to_owned();
    let name = name.to_owned();
    tokio::task::spawn_blocking(move || {
        ws_ckpt_common::persist::atomic_write_strict(&dir, &name, &bytes, Some(0o600))
    })
    .await?
}

pub(crate) async fn clear(path: &Path) -> Result<()> {
    fs::remove_file(path).await?;
    crate::index_store::sync_parent(path).await
}

pub(crate) async fn origin(state: &DaemonState, id: &str) -> Result<Option<ForkOrigin>> {
    let record: Option<ForkOrigin> = read(&state.index_dir(id).join(FORK_ORIGIN_FILE)).await?;
    if let Some(edge) = &record {
        ensure!(
            !edge.source_ws_id.is_empty()
                && edge.source_ws_id != id
                && ws_ckpt_common::validate_snapshot_id(&edge.source_snapshot_id).is_ok(),
            "invalid fork provenance for {id}"
        );
    }
    Ok(record)
}

pub(crate) async fn retire(state: &DaemonState, id: &str) -> Result<()> {
    let path = state.state_dir.join("retired").join(id);
    fs::create_dir_all(&path).await?;
    crate::index_store::sync_parent(&path).await?;
    crate::index_store::sync_parent(&state.state_dir.join("retired")).await
}

#[derive(Serialize, Deserialize)]
pub(crate) struct Change {
    removed: String,
    children: BTreeMap<String, (ForkOrigin, ForkOrigin)>,
}

impl Change {
    async fn apply(&self, state: &DaemonState, forward: bool) -> Result<()> {
        for (id, (before, after)) in &self.children {
            ensure!(
                state.get_by_wsid(id).is_some(),
                "missing child registration {id}"
            );
            let actual = origin(state, id)
                .await?
                .context("missing child provenance")?;
            let expected = if forward { after } else { before };
            if actual == *expected {
                continue;
            }
            ensure!(
                actual == *before || actual == *after,
                "provenance changed for {id}"
            );
            write_fork_origin(&state.index_dir(id), expected)
                .await
                .with_context(|| format!("rewrite child {id}"))?;
        }
        Ok(())
    }

    pub(crate) async fn finish(&self, state: &DaemonState) -> Result<()> {
        if self.children.is_empty() {
            return Ok(());
        }
        self.apply(state, state.get_by_wsid(&self.removed).is_none())
            .await
            .context(
                "reconnection incomplete, repair the reported record and restart the daemon",
            )?;
        clear(&state.state_dir.join(JOURNAL)).await
    }
}

pub(crate) async fn reconcile(state: &DaemonState) -> Result<()> {
    reconcile_with_unresolved(state, &BTreeSet::new()).await
}

pub(crate) async fn reconcile_with_unresolved(
    state: &DaemonState,
    unresolved_pending: &BTreeSet<String>,
) -> Result<()> {
    if let Some(change) = read::<Change>(&state.state_dir.join(JOURNAL)).await? {
        ensure!(
            change.children.is_empty() || !unresolved_pending.contains(&change.removed),
            "pending fork {} is unresolved, inspect {:?} before reconnecting children",
            change.removed,
            state.index_dir(&change.removed)
        );
        change.finish(state).await?;
    }
    Ok(())
}

/// Policy when a removed workspace's own recorded parent is no longer
/// registered and cannot receive reconnected children.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum MissingGrandparent {
    /// Reject removal (`workspace delete` preserves strict tree invariants).
    Reject,
    /// Leave surviving children pointing at the removed workspace as an
    /// unregistered source (`recover` and `unregister` match root removal).
    Detach,
}

async fn ancestor_chain_has_cycle(
    state: &DaemonState,
    removed: &str,
    grandparent: &str,
) -> Result<bool> {
    let mut seen = BTreeSet::from([removed.to_owned()]);
    let mut cur = grandparent.to_owned();
    while state.get_by_wsid(&cur).is_some() {
        if !seen.insert(cur.clone()) {
            return Ok(true);
        }
        let Some(edge) = origin(state, &cur).await? else {
            break;
        };
        cur = edge.source_ws_id;
    }
    Ok(cur == removed)
}

pub(crate) async fn stage(
    state: &DaemonState,
    removed: &str,
    missing_grandparent: MissingGrandparent,
) -> Result<Change> {
    reconcile(state).await?;
    let parent = origin(state, removed).await?;
    let mut ancestors_checked = false;
    let mut children = BTreeMap::new();
    for ws in state.all_workspaces() {
        let id = ws.read().await.ws_id.clone();
        if id == removed {
            continue;
        }
        let Some(edge) = origin(state, &id).await? else {
            continue;
        };
        if edge.source_ws_id != removed {
            continue;
        }
        let Some(parent) = &parent else { continue };
        ensure!(
            parent.source_ws_id != id,
            "cannot reconnect {id} to {}",
            parent.source_ws_id
        );
        if state.get_by_wsid(&parent.source_ws_id).is_none() {
            match missing_grandparent {
                MissingGrandparent::Reject => {
                    anyhow::bail!("cannot reconnect {id} to {}", parent.source_ws_id);
                }
                MissingGrandparent::Detach => continue,
            }
        }
        if !ancestors_checked {
            ensure!(
                !ancestor_chain_has_cycle(state, removed, &parent.source_ws_id).await?,
                "cannot reconnect {id} to {}: provenance cycle detected",
                parent.source_ws_id
            );
            ancestors_checked = true;
        }
        let mut next = edge.clone();
        next.reconnected_from.get_or_insert_with(|| ForkHop {
            ws_id: removed.to_owned(),
            snapshot_id: edge.source_snapshot_id.clone(),
        });
        next.source_ws_id.clone_from(&parent.source_ws_id);
        next.source_snapshot_id
            .clone_from(&parent.source_snapshot_id);
        next.source_snapshot_uuid = parent.source_snapshot_uuid;
        children.insert(id, (edge, next));
    }
    retire(state, removed).await?;
    let change = Change {
        removed: removed.to_owned(),
        children,
    };
    if !change.children.is_empty() {
        write(&state.state_dir, JOURNAL, &change).await?;
        if let Err(error) = change.apply(state, true).await {
            change
                .finish(state)
                .await
                .with_context(|| format!("reconnection failed ({error:#}), rollback pending"))?;
            return Err(error).context("forks could not be reconnected");
        }
    }
    Ok(change)
}
