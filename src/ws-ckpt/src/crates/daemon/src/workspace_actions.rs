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
const PRUNE_PREFIX: &str = "workspace-prune-";
const DELETE_PREFIX: &str = "workspace-delete-";
type Marks = BTreeMap<String, DateTime<Utc>>;

pub(crate) async fn marks(state: &DaemonState) -> Result<Marks> {
    Ok(lineage::read(&state.state_dir.join(MARKS))
        .await?
        .unwrap_or_default())
}

/// Keep public paths reserved even after a partial removal has unregistered
/// their owners. Callers hold the lifecycle lock.
pub(crate) fn check_path(state: &DaemonState, path: &Path) -> Result<()> {
    if state.reserved_members.is_empty() {
        return Ok(());
    }
    let path = crate::state::normalize_registration_path(path)?;
    for member in &state.reserved_members {
        let reserved = member.value();
        ensure!(
            !path.starts_with(reserved) && !reserved.starts_with(&path),
            "workspace recovery pending at {reserved:?}, inspect daemon logs and restart after repair"
        );
    }
    Ok(())
}

pub(crate) async fn journaled_reserved_paths(
    state: &DaemonState,
) -> Result<Vec<(String, PathBuf)>> {
    let mut journals = vec![JOURNAL.to_owned()];
    if state.state_dir.try_exists()? {
        let mut entries = fs::read_dir(&state.state_dir).await?;
        while let Some(entry) = entries.next_entry().await? {
            let name = entry.file_name();
            if let Some(name) = name.to_str().filter(|s| {
                (s.starts_with(PRUNE_PREFIX) || s.starts_with(DELETE_PREFIX))
                    && s.ends_with(".json")
            }) {
                journals.push(name.to_owned());
            }
        }
    }
    let mut reserved = Vec::new();
    for name in journals {
        let Some(op) = lineage::read::<Operation>(&state.state_dir.join(&name)).await? else {
            continue;
        };
        ensure!(
            name == JOURNAL || name == op.journal_name(),
            "mismatched workspace journal {name}"
        );
        match op.plan.action {
            WorkspaceAction::Prune => op.validate_prune()?,
            WorkspaceAction::Delete => op.validate_delete_header()?,
            WorkspaceAction::Promote => anyhow::bail!("unexpected operation in {name}"),
        }
        for member in op.members().chain(std::iter::once(&op.plan.root)) {
            let member_path = Path::new(&member.path);
            let clean = crate::state::normalize_registration_path(member_path)
                .unwrap_or_else(|_| member_path.to_path_buf());
            reserved.push((member.ws_id.clone(), clean));
        }
    }
    Ok(reserved)
}

pub(crate) fn check_reserved_entries(
    state: &DaemonState,
    ws_id: &str,
    path: &Path,
    journaled: &[(String, PathBuf)],
) -> Result<()> {
    check_path(state, path)?;
    ensure!(
        !state.mutation_reserved(ws_id),
        "workspace recovery pending for {ws_id}, inspect daemon logs and restart after repair"
    );
    let normalized = crate::state::normalize_registration_path(path)?;
    for (reserved_id, reserved) in journaled {
        ensure!(
            reserved_id != ws_id
                && !normalized.starts_with(reserved)
                && !reserved.starts_with(&normalized),
            "workspace recovery pending at {reserved:?}, inspect daemon logs and restart after repair"
        );
    }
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
        !crate::fork_recovery::has_pending_marker(&state.index_dir(id))?,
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
    let lifecycle = state.init_lock.clone().lock_owned().await;
    let selected = state
        .resolve_workspace(workspace)
        .await
        .context("workspace not found")?;
    let id = selected.read().await.ws_id.clone();
    let mut locks = Vec::new();
    let scope = workspace_tree::family(workspace_tree::inventory(state).await?, &id, true)?;
    ensure!(
        !scope.iter().any(|node| node.recovery_pending),
        "workspace recovery pending, inspect daemon logs and restart after repair"
    );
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
    let already_pruned =
        root.target && action == WorkspaceAction::Prune && promoted(state, &id).await?;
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
        // Dispatch authorizes the selector. A prune or reconnection can also
        // mutate other registrations, so check the entire locked family.
        if uid != 0 {
            let ws = state
                .get_by_wsid(&member.ws_id)
                .context("registration changed")?;
            if ws.read().await.index.owner_uid != Some(uid) {
                return Ok(Response::Error {
                    code: ws_ckpt_common::ErrorCode::PermissionDenied,
                    message: format!("permission denied for workspace {}", member.ws_id),
                });
            }
        }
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
    } else {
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
        let journal = op.journal_name();
        ensure!(
            !state.state_dir.join(&journal).try_exists()?,
            "unfinished workspace operation"
        );
        // A disconnected client must not drop the locks between persisting the
        // plan and reserving the affected paths, or during its application.
        let daemon = Arc::clone(state);
        let commit = state.pending_writes.track(async move {
            let _locks = (lifecycle, locks);
            let persisted = lineage::write(&daemon.state_dir, &journal, &op).await;
            // A directory sync error can follow successful publication. Keep
            // reservations until restart whenever the plan may be visible.
            if persisted.is_ok() || daemon.state_dir.join(&journal).try_exists().unwrap_or(true) {
                for member in &nodes {
                    daemon.reserved_members.insert(member.ws_id.clone(), member.path.clone().into());
                }
            }
            persisted?;
            apply(&daemon, &op, &journal).await.context(
                "operation pending, repair the reported error and restart to resume the confirmed plan",
            )?;
            for member in &nodes {
                daemon.reserved_members.remove(&member.ws_id);
            }
            Ok::<_, anyhow::Error>(())
        });
        tokio::spawn(commit)
            .await
            .context("workspace operation task failed")??;
    }
    Ok(Response::WorkspacePlanOk {
        plan: Box::new(plan),
        applied: true,
    })
}

async fn promoted(state: &DaemonState, id: &str) -> Result<bool> {
    let path = state.index_dir(id).join(PROMOTED_ORIGIN_FILE);
    let Some(history) = lineage::read::<crate::workspace_mgr::ForkOrigin>(&path).await? else {
        return Ok(false);
    };
    ensure!(
        !history.source_ws_id.is_empty()
            && history.source_ws_id != id
            && ws_ckpt_common::validate_snapshot_id(&history.source_snapshot_id).is_ok(),
        "invalid promoted provenance for {id}"
    );
    Ok(true)
}

impl Operation {
    // An unrelated tree can confirm a removal while this one awaits repair.
    fn journal_name(&self) -> String {
        let prefix = match self.plan.action {
            WorkspaceAction::Prune => PRUNE_PREFIX,
            WorkspaceAction::Delete => DELETE_PREFIX,
            WorkspaceAction::Promote => return JOURNAL.to_owned(),
        };
        format!("{prefix}{}.json", self.plan.target.ws_id)
    }

    fn members(&self) -> impl Iterator<Item = &WorkspaceTreeNode> {
        std::iter::once(&self.plan.target).chain(&self.plan.remove)
    }

    fn validate_prune(&self) -> Result<()> {
        let mut ids = std::collections::BTreeSet::new();
        let mut paths = std::collections::BTreeSet::new();
        for member in self.members() {
            ws_ckpt_common::validate_workspace_id_v2(&member.ws_id).map_err(anyhow::Error::msg)?;
            ensure!(
                ids.insert(&member.ws_id)
                    && self.storage.contains_key(&member.ws_id)
                    && Path::new(&member.path).is_absolute()
                    && paths.insert(&member.path),
                "invalid prune member {}",
                member.ws_id
            );
        }
        ensure!(
            ids.len() == self.storage.len()
                && self.members().any(|member| member == &self.plan.root),
            "inconsistent prune membership"
        );
        Ok(())
    }

    fn validate_delete_header(&self) -> Result<()> {
        let target = &self.plan.target;
        let id = &target.ws_id;
        let path = Path::new(&target.path);
        ws_ckpt_common::validate_workspace_id_v2(id).map_err(anyhow::Error::msg)?;
        let parent = target
            .source_ws_id
            .as_deref()
            .context("missing delete parent")?;
        let source = target
            .source_snapshot_id
            .as_deref()
            .context("missing delete source")?;
        ws_ckpt_common::validate_snapshot_id(source).map_err(anyhow::Error::msg)?;
        ensure!(
            target.target
                && !parent.is_empty()
                && parent != id
                && path.is_absolute()
                && crate::state::normalize_registration_path(path)? == path
                && self.plan.remove.as_slice() == std::slice::from_ref(target)
                && self.storage.len() == 1
                && self.storage.contains_key(id)
                && !self.marks.contains_key(id),
            "inconsistent delete plan for {id}"
        );
        for name in self.storage[id].snapshots.keys() {
            ws_ckpt_common::validate_snapshot_id(name).map_err(anyhow::Error::msg)?;
        }
        Ok(())
    }

    async fn delete_scope(&self, state: &DaemonState) -> Result<Vec<WorkspaceTreeNode>> {
        self.validate_delete_header()?;
        let target = &self.plan.target;
        let id = &target.ws_id;
        let path = Path::new(&target.path);

        // The manifest can already omit the target and point its children
        // at their new parent. Restore the old edge only in this view, so
        // every restart reserves the same family without expanding remove.
        let mut registry = workspace_tree::inventory(state).await?;
        if let Some(current) = registry.get(id) {
            ensure!(
                current.path == target.path
                    && current.source_ws_id == target.source_ws_id
                    && current.source_snapshot_id == target.source_snapshot_id,
                "delete registration changed for {id}"
            );
        } else {
            let retired = state.state_dir.join("retired").join(id);
            ensure!(
                fs::symlink_metadata(&retired).await?.is_dir()
                    && state.wsid_for_exact_registration_path(path).is_none()
                    && !registry
                        .values()
                        .any(|node| node.source_ws_id.as_ref() == Some(id)),
                "cannot verify retired delete target {id}"
            );
            registry.insert(id.clone(), target.clone());
        }
        let family = workspace_tree::family(registry, id, true)?;
        let root = family.first().context("missing delete root")?;
        ensure!(
            root.ws_id == self.plan.root.ws_id
                && root.path == self.plan.root.path
                && root.source_ws_id == self.plan.root.source_ws_id
                && (root.source_ws_id.is_none()
                    || !family
                        .iter()
                        .any(|node| node.source_ws_id.as_ref() == Some(id))),
            "inconsistent delete family for {id}"
        );
        Ok(family)
    }
}

pub(crate) async fn resume(state: &DaemonState) -> Result<()> {
    // Older daemons stored both actions in one shared journal.
    let mut journals = vec![JOURNAL.to_owned()];
    if state.state_dir.try_exists()? {
        let mut entries = fs::read_dir(&state.state_dir).await?;
        while let Some(entry) = entries.next_entry().await? {
            let name = entry.file_name();
            if let Some(name) = name.to_str().filter(|s| {
                (s.starts_with(PRUNE_PREFIX) || s.starts_with(DELETE_PREFIX))
                    && s.ends_with(".json")
            }) {
                journals.push(name.to_owned());
            }
        }
    }
    // Reject corrupt or overlapping plans before replay changes any family.
    let mut pending = Vec::new();
    for name in journals {
        let Some(op) = lineage::read::<Operation>(&state.state_dir.join(&name)).await? else {
            continue;
        };
        ensure!(
            name == JOURNAL || name == op.journal_name(),
            "mismatched workspace journal {name}"
        );
        let scope = match op.plan.action {
            WorkspaceAction::Prune => {
                op.validate_prune()?;
                op.members().cloned().collect()
            }
            WorkspaceAction::Delete => op.delete_scope(state).await?,
            WorkspaceAction::Promote => anyhow::bail!("unexpected operation in {name}"),
        };
        for node in &scope {
            check_path(state, Path::new(&node.path))?;
            ensure!(
                !state.mutation_reserved(&node.ws_id),
                "overlapping workspace journals"
            );
        }
        for node in &scope {
            state
                .reserved_members
                .insert(node.ws_id.clone(), node.path.clone().into());
        }
        pending.push((name, op, scope));
    }
    for (name, op, scope) in pending {
        if let Err(error) = apply(state, &op, &name).await {
            tracing::error!(
                "{:?} recovery pending for {} ({name}): {error:#}. Preserve the recorded entries, repair the conflict and restart the daemon.",
                op.plan.action, op.plan.target.ws_id
            );
        } else {
            for node in scope {
                state.reserved_members.remove(&node.ws_id);
            }
        }
    }
    Ok(())
}

pub(crate) mod entry;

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
    entry::unlink_owned(old, &former).await?;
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

async fn apply(state: &DaemonState, op: &Operation, journal: &str) -> Result<()> {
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
        if kept == &plan.root.ws_id {
            // The survivor already owns the original entry. Exchanging it
            // with itself would unlink the only remaining public path.
            ensure!(promoted(state, kept).await?, "missing survivor history");
            ensure!(
                fs::read_link(&plan.root.path).await? == data.join(kept),
                "survivor link changed"
            );
        } else {
            exchange(state, plan).await?;
        }
    }
    // An unrelated family may change preference while this journal is pending.
    let mut next = marks(state).await?;
    for node in op.members() {
        next.remove(&node.ws_id);
        if let Some(at) = op.marks.get(&node.ws_id) {
            next.insert(node.ws_id.clone(), *at);
        }
    }
    lineage::write(&state.state_dir, MARKS, &next).await?;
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
                let change = lineage::stage(state, id, lineage::MissingGrandparent::Reject).await?;
                let result = state.persist_unregister_workspace(id).await;
                change.finish(state).await?;
                result?;
            }
        }
        if !prune || id != &plan.root.ws_id {
            entry::unlink_owned(path, &live).await?;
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
    lineage::clear(&state.state_dir.join(journal)).await
}
