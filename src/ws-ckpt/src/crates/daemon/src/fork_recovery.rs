//! Reconcile forks published between the last manifest save and a daemon exit.

use std::path::Path;

use anyhow::{ensure, Context};
use tokio::fs;
use tracing::{info, warn};
use ws_ckpt_common::{
    load_workspace_policy_with_failsafe,
    persist::{self, WorkspaceEntry},
    validate_workspace_id_v2, INDEXES_DIR,
};

use crate::{
    fs_watcher::WorkspaceWatcher,
    index_store,
    state::{normalize_registration_path, DaemonState},
    workspace_mgr::{ForkOrigin, FORK_ORIGIN_FILE},
};

const PENDING: &str = "fork-pending.json";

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
        persist::atomic_write_strict(&dir, PENDING, &bytes, Some(0o600))
    })
    .await
    .context("fork registration writer failed")?
}

/// A leftover record after a committed manifest is safe to replay.
pub(crate) async fn complete(dir: &Path) {
    if let Err(error) = fs::remove_file(dir.join(PENDING)).await {
        warn!("Could not clear pending fork in {dir:?}: {error}");
    }
}

/// Only consider active indexes with an explicit intent. Ordinary orphans and
/// archived registrations must never be imported by scanning the backend.
pub(crate) async fn reconcile(state: &DaemonState) -> anyhow::Result<()> {
    let root = state.state_dir.join(INDEXES_DIR);
    let mut dirs = match fs::read_dir(&root).await {
        Ok(dirs) => dirs,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error).with_context(|| format!("scan pending forks in {root:?}")),
    };
    let mut restored = Vec::new();
    while let Some(dir) = dirs.next_entry().await? {
        let id = dir.file_name();
        let Some(ws_id) = id.to_str() else { continue };
        if validate_workspace_id_v2(ws_id).is_err() || !dir.file_type().await?.is_dir() {
            continue;
        }
        let path = dir.path();
        let bytes = match fs::read(path.join(PENDING)).await {
            Ok(bytes) => bytes,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => continue,
            Err(error) => {
                warn!(
                    "Cannot read pending fork in {path:?}, preserving it for inspection: {error}"
                );
                continue;
            }
        };
        match restore(state, ws_id, &bytes).await {
            Ok(()) => restored.push(path),
            Err(error) => warn!(
                "Pending fork {ws_id} left untouched, inspect {path:?} before restarting: {error:#}"
            ),
        }
    }

    if !restored.is_empty() {
        if let Err(error) = state.save_manifest().await {
            warn!(
                "Cannot persist restored forks {restored:?}, keeping recovery records: {error:#}"
            );
            return Ok(());
        }
        for dir in restored {
            complete(&dir).await;
        }
    }
    Ok(())
}

async fn restore(state: &DaemonState, ws_id: &str, bytes: &[u8]) -> anyhow::Result<()> {
    let entry: WorkspaceEntry = serde_json::from_slice(bytes)?;
    let path = entry.workspace_path;
    ensure!(
        entry.ws_id == ws_id && entry.origin_backend == state.backend.backend_type(),
        "registration identity or backend mismatch for {path:?}"
    );
    if let Some(existing) = state.get_by_wsid(ws_id) {
        // A crash after the manifest rename can leave both records present.
        ensure!(
            existing.read().await.path == path,
            "conflicting registration for {path:?}"
        );
        return Ok(());
    }

    // An intent alone does not prove publication. In particular, never ask
    // startup's symlink repair to replace a destination claimed by someone else.
    let live = state.backend.data_root().join(ws_id);
    ensure!(
        path.is_absolute()
            && normalize_registration_path(&path)? == path
            && !path.starts_with(&state.mount_path)
            && fs::symlink_metadata(&live).await?.is_dir()
            && fs::read_link(&path)
                .await
                .with_context(|| format!("verify link {path:?}"))?
                == live,
        "expected {path:?} to point directly to {live:?}"
    );
    let dir = state.index_dir(ws_id);
    let index = index_store::load(&dir).await?;
    ensure!(
        index.workspace_path == path,
        "index disagrees with destination {path:?}"
    );
    serde_json::from_slice::<ForkOrigin>(&fs::read(dir.join(FORK_ORIGIN_FILE)).await?)
        .context("invalid fork provenance")?;
    let (policy, failsafe) = load_workspace_policy_with_failsafe(&dir, ws_id, "fork recovery");
    state.register_workspace_with_policy(
        ws_id.to_owned(),
        path.clone(),
        index,
        policy,
        failsafe,
    )?;
    match WorkspaceWatcher::start(&path) {
        Ok(watcher) => state.register_watcher(ws_id.to_owned(), watcher),
        Err(error) => warn!("Failed to start watcher for restored fork {ws_id}: {error}"),
    }
    info!("Restored published fork {ws_id} at {path:?}");
    Ok(())
}
