//! Confirm a fixed set of Btrfs identities, then resume only that set after interruption.

use std::collections::BTreeMap;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use anyhow::{ensure, Context, Result};
use chrono::{DateTime, Utc};
use nix::fcntl::{renameat2, RenameFlags};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tokio::fs;
use ws_ckpt_common::{Response, WorkspaceAction, WorkspacePlan, WorkspaceTreeNode};

use crate::backends::{btrfs_common, btrfs_identity::subvolume_lineage};
use crate::state::DaemonState;
use crate::{
    index_store, lineage,
    workspace_mgr::{FORK_ORIGIN_FILE, PROMOTED_ORIGIN_FILE},
    workspace_tree,
};

const MARKS: &str = "preferred-forks.json";
const JOURNAL: &str = "workspace-operation.json";
type Marks = BTreeMap<String, DateTime<Utc>>;

pub(crate) async fn marks(state: &DaemonState) -> Result<Marks> {
    Ok(lineage::read(&state.state_dir.join(MARKS))
        .await?
        .unwrap_or_default())
}

pub(crate) fn idle(state: &DaemonState) -> Result<()> {
    ensure!(
        !state.state_dir.join(JOURNAL).try_exists()?,
        "a confirmed workspace operation is incomplete, restart the daemon to resume"
    );
    Ok(())
}

#[derive(Serialize, Deserialize)]
struct Storage {
    live: [u8; 16],
    snapshots: BTreeMap<String, [u8; 16]>,
}

#[derive(Serialize, Deserialize)]
struct Operation {
    plan: WorkspacePlan,
    storage: BTreeMap<String, Storage>,
    marks: Marks,
}

async fn inspect(state: &DaemonState, node: &WorkspaceTreeNode, uid: u32) -> Result<Storage> {
    let id = &node.ws_id;
    let live = state.backend.data_root().join(id);
    ensure!(
        state.registration_is_live(id, Path::new(&node.path)).await,
        "detached workspace {id}"
    );
    ensure!(
        !state.index_dir(id).join("fork-pending.json").try_exists()?,
        "unfinished fork {id}"
    );
    ensure!(
        fs::read_link(&node.path).await? == live,
        "expected a direct managed link at {:?}",
        node.path
    );
    authorize(uid, &live).await?;
    authorize(
        uid,
        Path::new(&node.path).parent().context("missing parent")?,
    )
    .await?;
    if let Some(Response::Error { message, .. }) =
        crate::util::guard_cwd_occupants(&node.path).await
    {
        anyhow::bail!("{message}");
    }
    let mut snapshots = BTreeMap::new();
    let dir = state.backend.snapshots_root().join(id);
    if dir.try_exists()? {
        ensure!(
            fs::symlink_metadata(&dir).await?.is_dir(),
            "unexpected snapshot directory {dir:?}"
        );
        let mut entries = fs::read_dir(&dir).await?;
        while let Some(entry) = entries.next_entry().await? {
            let name = entry
                .file_name()
                .into_string()
                .map_err(|_| anyhow::anyhow!("invalid snapshot name"))?;
            ws_ckpt_common::validate_snapshot_id(&name).map_err(anyhow::Error::msg)?;
            snapshots.insert(name, subvolume_lineage(&entry.path())?.uuid);
        }
    }
    let ws = state.get_by_wsid(id).context("registration changed")?;
    let ws = ws.read().await;
    ensure!(
        snapshots
            .keys()
            .all(|key| ws.index.snapshots.contains_key(key)),
        "unindexed snapshots under {dir:?}, inspect before retrying"
    );
    Ok(Storage {
        live: subvolume_lineage(&live)?.uuid,
        snapshots,
    })
}

pub(crate) async fn authorize(uid: u32, path: &Path) -> Result<()> {
    let meta = fs::metadata(path).await?;
    ensure!(
        uid == 0 || (uid == meta.uid() && meta.mode() & 0o300 == 0o300),
        "caller does not own a writable directory at {path:?}"
    );
    Ok(())
}

pub(crate) async fn manage(
    state: &Arc<DaemonState>,
    workspace: &str,
    action: WorkspaceAction,
    confirmation: Option<String>,
    uid: Option<u32>,
) -> Result<Response> {
    let uid = uid.context("missing caller credentials")?;
    let _lifecycle = state.init_lock.lock().await;
    idle(state)?;
    let selected = state
        .resolve_workspace(workspace)
        .await
        .context("workspace not found")?;
    let id = selected.read().await.ws_id.clone();
    let mut locks = Vec::new();
    let scope = workspace_tree::family(workspace_tree::inventory(state).await?, &id, true)?;
    let mut ids: Vec<_> = scope.iter().map(|node| &node.ws_id).collect();
    ids.sort();
    for member in ids {
        locks.push(state.lock_wsid(member).await);
    }
    let nodes = workspace_tree::family(workspace_tree::inventory(state).await?, &id, true)?;
    let root = nodes.first().context("missing root")?.clone();
    let target = nodes
        .iter()
        .find(|n| n.target)
        .context("missing target")?
        .clone();
    // Removing a leaf at any depth needs neither the original root path nor
    // a new parent for surviving children. The full family is locked above.
    let independent_leaf = action == WorkspaceAction::Delete
        && target.source_ws_id.is_some()
        && !nodes
            .iter()
            .any(|node| node.source_ws_id.as_deref() == Some(id.as_str()));
    ensure!(
        root.source_ws_id.is_none() || independent_leaf,
        "missing ancestor, refusing to change the tree"
    );
    let already_pruned = root.target
        && nodes.len() == 1
        && action == WorkspaceAction::Prune
        && state
            .index_dir(&id)
            .join(PROMOTED_ORIGIN_FILE)
            .try_exists()?;
    ensure!(
        !root.target || already_pruned || independent_leaf,
        "select a fork, not the original workspace"
    );
    let previous = nodes
        .iter()
        .find(|n| n.retained_at.is_some())
        .map(|n| n.ws_id.clone());
    let remove = match action {
        WorkspaceAction::Promote => vec![],
        WorkspaceAction::Delete => vec![target.clone()],
        WorkspaceAction::Prune => nodes.iter().rev().filter(|n| !n.target).cloned().collect(),
    };
    let mut storage = BTreeMap::new();
    for member in &nodes {
        if member.target || action == WorkspaceAction::Prune {
            storage.insert(member.ws_id.clone(), inspect(state, member, uid).await?);
        } else {
            authorize(uid, &state.backend.data_root().join(&member.ws_id)).await?;
        }
    }
    if action == WorkspaceAction::Prune && !already_pruned {
        let device = fs::symlink_metadata(&target.path).await?.dev();
        ensure!(
            fs::symlink_metadata(&root.path).await?.dev() == device,
            "root and selected entries must support an atomic exchange on one filesystem"
        );
    }
    let digest = hex::encode(Sha256::digest(serde_json::to_vec(&(
        action, &nodes, &storage,
    ))?));
    let plan = WorkspacePlan {
        action,
        target,
        root,
        previous,
        remove,
        digest,
    };
    let Some(expected) = confirmation else {
        return Ok(Response::WorkspacePlanOk {
            plan: Box::new(plan),
            applied: false,
        });
    };
    ensure!(
        expected == plan.digest,
        "workspace plan changed, preview and confirm again"
    );
    let mut next = marks(state).await?;
    if action == WorkspaceAction::Delete {
        next.remove(&id);
    } else if !already_pruned {
        let first = next.get(&id).copied().unwrap_or_else(Utc::now);
        for member in &nodes {
            next.remove(&member.ws_id);
        }
        next.insert(id, first);
    }
    if plan.remove.is_empty() {
        if next != marks(state).await? {
            lineage::write(&state.state_dir, MARKS, &next).await?;
        }
    } else {
        let op = Operation {
            plan: plan.clone(),
            storage,
            marks: next,
        };
        lineage::write(&state.state_dir, JOURNAL, &op).await?;
        for member in &nodes {
            state.reserved_members.insert(member.ws_id.clone(), ());
        }
        apply(state, &op).await.context(
            "operation pending, repair the reported error and restart to resume the confirmed plan",
        )?;
    }
    for member in &nodes {
        state.reserved_members.remove(&member.ws_id);
    }
    Ok(Response::WorkspacePlanOk {
        plan: Box::new(plan),
        applied: true,
    })
}

pub(crate) async fn resume(state: &DaemonState) -> Result<()> {
    if let Some(op) = lineage::read::<Operation>(&state.state_dir.join(JOURNAL)).await? {
        apply(state, &op)
            .await
            .context("resume confirmed workspace operation")?;
    }
    Ok(())
}

async fn unlink_owned(path: &Path, expected: &Path) -> Result<()> {
    match fs::read_link(path).await {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e).with_context(|| format!("inspect {path:?}")),
        Ok(actual) => ensure!(actual == expected, "unexpected link target at {path:?}"),
    }
    fs::remove_file(path).await?;
    index_store::sync_parent(path).await
}

async fn exchange(state: &DaemonState, plan: &WorkspacePlan) -> Result<()> {
    let root = Path::new(&plan.root.path);
    let old = Path::new(&plan.target.path);
    let live = state.backend.data_root().join(&plan.target.ws_id);
    let former = state.backend.data_root().join(&plan.root.ws_id);
    if fs::read_link(root).await? == former {
        ensure!(fs::read_link(old).await? == live, "selected link changed");
        renameat2(None, root, None, old, RenameFlags::RENAME_EXCHANGE)
            .context("exchange selected and original workspace links")?;
        index_store::sync_parent(root).await?;
        index_store::sync_parent(old).await?;
    }
    ensure!(fs::read_link(root).await? == live, "original link changed");
    unlink_owned(old, &former).await?;
    let dir = state.index_dir(&plan.target.ws_id);
    let origin = dir.join(FORK_ORIGIN_FILE);
    let history = dir.join(PROMOTED_ORIGIN_FILE);
    if origin.try_exists()? {
        ensure!(!history.try_exists()?, "conflicting promoted provenance");
        fs::rename(&origin, &history).await?;
        index_store::sync_parent(&history).await?;
    }
    ensure!(history.try_exists()?, "missing survivor history");
    Ok(())
}

async fn destroy(path: PathBuf, uuid: [u8; 16], root: &Path) -> Result<()> {
    match fs::symlink_metadata(&path).await {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e.into()),
        Ok(_) => ensure!(
            subvolume_lineage(&path)?.uuid == uuid,
            "refusing to delete replacement subvolume {path:?}"
        ),
    }
    btrfs_common::delete_subvolume_space_aware(&path, root).await
}

async fn apply(state: &DaemonState, op: &Operation) -> Result<()> {
    let plan = &op.plan;
    let prune = plan.action == WorkspaceAction::Prune;
    let data = state.backend.data_root();
    let kept = &plan.target.ws_id;
    if prune {
        let storage = op.storage.get(kept).context("missing survivor identity")?;
        ensure!(
            subvolume_lineage(&data.join(kept))?.uuid == storage.live,
            "survivor changed"
        );
        exchange(state, plan).await?;
    }
    lineage::write(&state.state_dir, MARKS, &op.marks).await?;
    for node in &plan.remove {
        let id = &node.ws_id;
        ws_ckpt_common::validate_workspace_id_v2(id).map_err(anyhow::Error::msg)?;
        let storage = op.storage.get(id).context("missing deletion identity")?;
        let live = data.join(id);
        if live.try_exists()? {
            ensure!(
                subvolume_lineage(&live)?.uuid == storage.live,
                "workspace {id} changed"
            );
        }
        let path = Path::new(&node.path);
        if let Some(ws) = state.get_by_wsid(id) {
            ensure!(
                ws.read().await.path == path,
                "registration changed for {id}"
            );
            if prune {
                ensure!(id != kept, "survivor in removal set");
                lineage::retire(state, id).await?;
                state.persist_unregister_workspace(id).await?;
            } else {
                let change = lineage::stage(state, id).await?;
                let result = state.persist_unregister_workspace(id).await;
                change.finish(state).await?;
                result?;
            }
        }
        if !prune || id != &plan.root.ws_id {
            unlink_owned(path, &live).await?;
        } else {
            state.move_registration(kept, path).await?;
        }
        let dir = state.backend.snapshots_root().join(id);
        if dir.try_exists()? {
            ensure!(
                fs::symlink_metadata(&dir).await?.is_dir(),
                "unexpected snapshot directory"
            );
            for (name, uuid) in &storage.snapshots {
                ws_ckpt_common::validate_snapshot_id(name).map_err(anyhow::Error::msg)?;
                destroy(dir.join(name), *uuid, data).await?;
            }
            fs::remove_dir(&dir).await?;
        }
        destroy(live, storage.live, data).await?;
        let index = state.index_dir(id);
        if index.try_exists()? {
            fs::remove_dir_all(&index).await?;
            index_store::sync_parent(&index).await?;
        }
    }
    lineage::clear(&state.state_dir.join(JOURNAL)).await
}
