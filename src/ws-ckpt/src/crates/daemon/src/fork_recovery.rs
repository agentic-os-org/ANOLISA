//! Reconcile forks published between the last manifest save and a daemon exit.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

use anyhow::{ensure, Context};
use tokio::fs;
use tracing::{info, warn};
use ws_ckpt_common::{
    load_workspace_policy_with_failsafe,
    persist::{self, WorkspaceEntry},
    validate_workspace_id_v2, INDEXES_DIR,
};

use crate::{
    index_store,
    state::{normalize_registration_path, DaemonState},
};

pub(crate) const PENDING_FILE: &str = "fork-pending.json";

pub(crate) fn has_pending_marker(dir: &Path) -> std::io::Result<bool> {
    match std::fs::symlink_metadata(dir.join(PENDING_FILE)) {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error),
    }
}

pub(crate) async fn verify_pending_for_rebuild(
    state: &DaemonState,
    ws_id: &str,
    index_workspace_path: &Path,
    journaled: &[(String, PathBuf)],
) -> anyhow::Result<()> {
    let dir = state.index_dir(ws_id);
    let entry = crate::lineage::read::<WorkspaceEntry>(&dir.join(PENDING_FILE))
        .await?
        .context("missing pending fork record")?;
    verify_published_pending(state, ws_id, &entry, Some(index_workspace_path), journaled).await
}

/// Reserve the identity durably before the destination becomes writable.
/// Keeping this with the index also takes it out of scope on unregister.
pub(crate) async fn prepare(state: &DaemonState, ws_id: &str, path: &Path) -> anyhow::Result<()> {
    let dir = state.index_dir(ws_id);
    let entry = WorkspaceEntry {
        ws_id: ws_id.to_owned(),
        workspace_path: path.to_owned(),
        registered_at: chrono::Utc::now(),
        origin_backend: state.backend.backend_type(),
    };
    let bytes = serde_json::to_vec(&entry)?;
    index_store::sync_parent(&dir).await?;
    tokio::task::spawn_blocking(move || {
        persist::atomic_write_strict(&dir, PENDING_FILE, &bytes, Some(0o600))
    })
    .await
    .context("fork registration writer failed")?
}

/// A leftover record after a committed manifest is safe to replay.
pub(crate) async fn complete(dir: &Path) {
    match fs::remove_file(dir.join(PENDING_FILE)).await {
        Ok(()) => {}
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(error) => warn!("Could not clear pending fork in {dir:?}: {error}"),
    }
}

async fn subvolume_may_still_exist(state: &DaemonState, ws_id: &str) -> bool {
    match fs::symlink_metadata(state.backend.data_root().join(ws_id)).await {
        Ok(meta) => meta.is_dir(),
        Err(error) => error.kind() != std::io::ErrorKind::NotFound,
    }
}

/// Only consider active indexes with an explicit intent. Ordinary orphans and
/// archived registrations must never be imported by scanning the backend.
pub(crate) async fn restore_pending(
    state: &DaemonState,
) -> anyhow::Result<(Vec<PathBuf>, BTreeSet<String>)> {
    let journaled = crate::workspace_actions::journaled_reserved_paths(state).await?;
    let root = state.state_dir.join(INDEXES_DIR);
    let mut dirs = match fs::read_dir(&root).await {
        Ok(dirs) => dirs,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Ok((Vec::new(), BTreeSet::new()));
        }
        Err(error) => return Err(error).with_context(|| format!("scan pending forks in {root:?}")),
    };
    let mut restored = Vec::new();
    let mut unresolved = BTreeSet::new();
    while let Some(dir) = dirs.next_entry().await? {
        let id = dir.file_name();
        let Some(ws_id) = id.to_str() else { continue };
        if validate_workspace_id_v2(ws_id).is_err() || !dir.file_type().await?.is_dir() {
            continue;
        }
        let path = dir.path();
        let entry = match crate::lineage::read::<WorkspaceEntry>(&path.join(PENDING_FILE)).await {
            Ok(Some(entry)) => entry,
            Ok(None) => continue,
            Err(error) => {
                if subvolume_may_still_exist(state, ws_id).await {
                    unresolved.insert(ws_id.to_owned());
                }
                warn!(
                    "Cannot read pending fork in {path:?}, preserving it for inspection: {error:#}"
                );
                continue;
            }
        };
        match restore(state, ws_id, entry, &journaled).await {
            Ok(()) => restored.push(path),
            Err(error) => {
                if subvolume_may_still_exist(state, ws_id).await {
                    unresolved.insert(ws_id.to_owned());
                }
                warn!(
                    "Pending fork {ws_id} left untouched, inspect {path:?} before restarting: {error:#}"
                );
            }
        }
    }
    Ok((restored, unresolved))
}

pub(crate) async fn commit_restored(state: &DaemonState, restored: Vec<PathBuf>) {
    if !restored.is_empty() {
        if let Err(error) = state.save_manifest().await {
            warn!(
                "Cannot persist restored forks {restored:?}, keeping recovery records: {error:#}"
            );
            return;
        }
        for dir in restored {
            complete(&dir).await;
        }
    }
}

#[cfg(test)]
pub(crate) async fn reconcile(state: &DaemonState) -> anyhow::Result<()> {
    let (restored, _) = restore_pending(state).await?;
    commit_restored(state, restored).await;
    Ok(())
}

async fn verify_published_pending(
    state: &DaemonState,
    ws_id: &str,
    entry: &WorkspaceEntry,
    expected_index_path: Option<&Path>,
    journaled: &[(String, PathBuf)],
) -> anyhow::Result<()> {
    let path = &entry.workspace_path;
    ensure!(
        entry.ws_id == ws_id && entry.origin_backend == state.backend.backend_type(),
        "registration identity or backend mismatch for {path:?}"
    );
    crate::workspace_actions::check_reserved_entries(state, ws_id, path, journaled)?;
    let live = state.backend.data_root().join(ws_id);
    ensure!(
        path.is_absolute()
            && normalize_registration_path(path)? == *path
            && !path.starts_with(&state.mount_path)
            && fs::symlink_metadata(&live).await?.is_dir()
            && fs::read_link(path)
                .await
                .with_context(|| format!("verify link {path:?}"))?
                == live,
        "expected {path:?} to point directly to {live:?}"
    );
    if let Some(index_path) = expected_index_path {
        ensure!(
            index_path == path,
            "index disagrees with destination {path:?}"
        );
    }
    crate::lineage::origin(state, ws_id)
        .await?
        .context("missing fork provenance")?;
    Ok(())
}

async fn restore(
    state: &DaemonState,
    ws_id: &str,
    entry: WorkspaceEntry,
    journaled: &[(String, PathBuf)],
) -> anyhow::Result<()> {
    let path = entry.workspace_path.clone();
    ensure!(
        entry.ws_id == ws_id && entry.origin_backend == state.backend.backend_type(),
        "registration identity or backend mismatch for {path:?}"
    );
    if let Some(existing) = state.get_by_wsid(ws_id) {
        // A crash after the manifest rename or verified disk rebuild leaves both present.
        ensure!(
            existing.read().await.path == path,
            "conflicting registration for {path:?}"
        );
        return Ok(());
    }

    // An intent alone does not prove publication. In particular, never ask
    // startup's symlink repair to replace a destination claimed by someone else.
    let dir = state.index_dir(ws_id);
    let index = index_store::load(&dir).await?;
    verify_published_pending(state, ws_id, &entry, Some(&index.workspace_path), journaled).await?;
    let (policy, failsafe) = load_workspace_policy_with_failsafe(&dir, ws_id, "fork recovery");
    state.register_workspace_with_policy(
        ws_id.to_owned(),
        path.clone(),
        index,
        policy,
        failsafe,
    )?;
    state.start_watcher_if_unredirected(ws_id, &path);
    info!("Restored published fork {ws_id} at {path:?}");
    Ok(())
}
