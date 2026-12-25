use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

use anyhow::{bail, Context};
use async_trait::async_trait;
use nix::unistd::{chown, Gid, Uid};
use tokio::process::Command;
use tracing::{error, info, warn};

use ws_ckpt_common::backend::*;
use ws_ckpt_common::{
    DaemonConfig, DiffEntry, WorkspaceGenerationTokenV2, WorkspaceInfo, SNAPSHOTS_DIR,
};

use super::{btrfs_common, btrfs_identity, rollback_recovery};
use btrfs_common::{recover_orphan_backup, resolve_symlink_path};

/// Deployment scenario for BtrfsBase backend.
#[derive(Debug, Clone, Copy)]
pub enum BtrfsBaseScenario {
    /// Scenario A: workspace already on btrfs partition, cp --reflink COW
    InPlace,
    /// Scenario B: workspace on non-btrfs disk, needs rsync migration to btrfs data disk
    CrossDisk,
}

pub struct BtrfsBaseBackend {
    /// Data root on the btrfs partition (e.g. <btrfs_mount>/ws-ckpt-data)
    data_root: PathBuf,
    /// Snapshot storage directory: {data_root}/snapshots
    snapshots_dir: PathBuf,
    /// Deployment scenario
    scenario: BtrfsBaseScenario,
}

impl BtrfsBaseBackend {
    pub fn new(btrfs_mount: PathBuf, scenario: BtrfsBaseScenario) -> Self {
        let data_root = btrfs_mount.join("ws-ckpt-data");
        let snapshots_dir = data_root.join(SNAPSHOTS_DIR);
        Self {
            data_root,
            snapshots_dir,
            scenario,
        }
    }

    async fn recover_interrupted_rollbacks(&self) -> anyhow::Result<()> {
        rollback_recovery::recover_interrupted_rollbacks(&self.data_root)
            .await
            .context("failed to recover interrupted BtrfsBase rollback")
    }

    /// Internal init implementation; caller wraps with cleanup-on-failure.
    /// Sets `*owned_backup` after step 3 with the pinned parent fd and verified
    /// backup identity.
    async fn do_init_storage(
        &self,
        original_path: &str,
        ws_id: &str,
        subvol_path: &Path,
        snap_dir: &Path,
        owned_backup: &mut Option<btrfs_common::PinnedInitBackup>,
        verified: Option<&ws_ckpt_common::backend::VerifiedInitTarget>,
    ) -> anyhow::Result<()> {
        self.do_init_storage_with_hooks(
            original_path,
            ws_id,
            subvol_path,
            snap_dir,
            owned_backup,
            verified,
            false,
            |_| Ok(()),
            || Ok(()),
        )
        .await
    }

    #[allow(clippy::too_many_arguments)]
    async fn do_init_storage_with_hooks<F1, F2>(
        &self,
        original_path: &str,
        ws_id: &str,
        subvol_path: &Path,
        snap_dir: &Path,
        owned_backup: &mut Option<btrfs_common::PinnedInitBackup>,
        verified: Option<&ws_ckpt_common::backend::VerifiedInitTarget>,
        use_plain_subvol_dir: bool,
        before_migrate: F1,
        before_publish: F2,
    ) -> anyhow::Result<()>
    where
        F1: FnOnce(&str) -> anyhow::Result<()>,
        F2: FnOnce() -> anyhow::Result<()>,
    {
        if let Some(expected) = verified {
            btrfs_common::verify_init_target_identity(Path::new(original_path), expected)?;
        }
        // Pin the workspace's parent directory without following symlinks BEFORE
        // creating storage so ancestor swaps cannot redirect init operations.
        let orig_owned = original_path.to_string();
        let pinned = std::sync::Arc::new(
            tokio::task::spawn_blocking(move || {
                btrfs_common::PinnedParent::open_for_workspace(&orig_owned)
            })
            .await
            .context("parent validation task failed")??,
        );

        // 0. Ensure data_root exists
        tokio::fs::create_dir_all(&self.data_root)
            .await
            .context("failed to create data_root directory")?;

        // 1. Create subvolume
        if use_plain_subvol_dir {
            tokio::fs::create_dir_all(subvol_path)
                .await
                .context("failed to create test subvolume directory")?;
        } else {
            btrfs_common::create_subvolume(subvol_path).await?;
        }

        // 2. Create snapshots dir for this workspace
        tokio::fs::create_dir_all(snap_dir)
            .await
            .context("failed to create snapshots directory")?;

        // 3. Record permissions and move original aside as backup (#673) via
        //    the pinned parent fd so symlinks are never followed.
        let pinned_step3 = std::sync::Arc::clone(&pinned);
        let verified_step3 = verified.cloned();
        let (orig_uid, orig_gid, backup_identity) =
            tokio::task::spawn_blocking(move || -> anyhow::Result<_> {
                let (uid, gid, backup_id) = pinned_step3.inspect_original_dir()?;
                if let Some(expected) = &verified_step3 {
                    if uid != expected.peer_uid
                        || backup_id.dev != expected.target_dev
                        || backup_id.ino != expected.target_ino
                    {
                        return Err(ws_ckpt_common::backend::InitPermissionDenied(format!(
                            "workspace {:?} changed ownership or inode before rename",
                            expected.canonical_path
                        ))
                        .into());
                    }
                }
                pinned_step3.rename_original_to_backup()?;
                Ok((uid, gid, backup_id))
            })
            .await
            .context("backup staging task failed")??;
        *owned_backup = Some(btrfs_common::PinnedInitBackup::new(
            std::sync::Arc::clone(&pinned),
            backup_identity.clone(),
        ));
        let backup_path = pinned.backup_path().to_string();

        before_migrate(&backup_path)?;

        // 4. Open the verified backup fd under the pinned parent (and verify
        //    the parent path itself has not changed) so cp/rsync reads from the
        //    exact directory we will later delete.
        let pinned_step4 = std::sync::Arc::clone(&pinned);
        let backup_id_step4 = backup_identity.clone();
        let backup_fd = tokio::task::spawn_blocking(move || -> anyhow::Result<_> {
            pinned_step4.verify_parent_path_unchanged()?;
            pinned_step4.open_verified_backup_fd(&backup_id_step4, "migrate workspace contents")
        })
        .await
        .context("backup verification task failed")??;

        if let Some(expected) = verified {
            btrfs_common::verify_moved_backup_identity(Path::new(&backup_path), expected)?;
        }
        match self.scenario {
            BtrfsBaseScenario::InPlace => {
                // Same btrfs: cp --reflink=always is O(1) COW per file and keeps
                // backup intact for crash recovery (unlike rename which is destructive).
                btrfs_common::migrate_backup_fd_reflink(backup_fd, subvol_path).await?;
            }
            BtrfsBaseScenario::CrossDisk => {
                btrfs_common::migrate_backup_fd_rsync(backup_fd, subvol_path).await?;
            }
        }

        // 4a. Flush dirty data to disk so subsequent snapshots are instant
        if !use_plain_subvol_dir {
            let sync_status = Command::new("btrfs")
                .args(["filesystem", "sync", &subvol_path.to_string_lossy()])
                .status()
                .await
                .context("failed to run btrfs filesystem sync")?;
            if !sync_status.success() {
                warn!("btrfs filesystem sync returned non-zero, falling back to sync()");
                Command::new("sync").status().await.ok();
            }
        }

        before_publish()?;

        // 5. Re-verify parent path and backup identity, then create and verify
        //    symlink relative to the pinned parent fd so an ancestor swap or
        //    parent rename/recreation during cp/rsync aborts without deleting
        //    the original backup.
        let pinned_step5 = std::sync::Arc::clone(&pinned);
        let backup_id_step5 = backup_identity.clone();
        let subvol_owned = subvol_path.to_path_buf();
        tokio::task::spawn_blocking(move || -> anyhow::Result<()> {
            pinned_step5.verify_parent_path_unchanged()?;
            pinned_step5.verify_backup_identity(&backup_id_step5)?;
            pinned_step5.symlink_original_to_subvol(&subvol_owned)?;
            chown(
                &subvol_owned,
                Some(Uid::from_raw(orig_uid)),
                Some(Gid::from_raw(orig_gid)),
            )
            .context("failed to restore subvolume ownership")?;
            pinned_step5.verify_original_symlink(&subvol_owned)
        })
        .await
        .context("symlink publication task failed")??;

        // 7. Drop only the verified backup directory relative to the pinned parent fd.
        //    A leftover .pre-init-bak blocks the next init.
        let pinned_step7 = std::sync::Arc::clone(&pinned);
        match tokio::task::spawn_blocking(move || {
            pinned_step7.remove_verified_backup_tree(&backup_identity)
        })
        .await
        {
            Ok(Ok(())) => {}
            Ok(Err(e)) => {
                error!(
                    "init ok but backup remove failed {:?}: {:#}; next init will fail until removed",
                    backup_path, e
                );
            }
            Err(e) => {
                error!(
                    "init ok but backup remove task failed {:?}: {}; next init will fail until removed",
                    backup_path, e
                );
            }
        }

        info!(
            "BtrfsBaseBackend: storage init complete for ws_id={}, subvol={}, scenario={:?}",
            ws_id,
            subvol_path.display(),
            self.scenario,
        );
        Ok(())
    }
}

#[async_trait]
impl StorageBackend for BtrfsBaseBackend {
    fn backend_type(&self) -> BackendType {
        BackendType::BtrfsBase
    }

    fn data_root(&self) -> &Path {
        &self.data_root
    }

    fn snapshots_root(&self) -> &Path {
        &self.snapshots_dir
    }

    fn snapshot_uuid(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<[u8; 16]> {
        btrfs_common::ensure_snapshot_id_is_single_component(snapshot_id)?;
        Ok(
            btrfs_identity::subvolume_lineage(&self.snapshots_dir.join(ws_id).join(snapshot_id))?
                .uuid,
        )
    }

    async fn live_generation(&self, ws_id: &str) -> anyhow::Result<WorkspaceGenerationTokenV2> {
        btrfs_identity::live_generation(&self.data_root, ws_id)
    }

    async fn init_workspace(
        &self,
        original_path: &str,
        ws_id: &str,
    ) -> anyhow::Result<WorkspaceInfo> {
        self.init_workspace_verified(original_path, ws_id, None)
            .await
    }

    async fn init_workspace_verified(
        &self,
        original_path: &str,
        ws_id: &str,
        verified: Option<&ws_ckpt_common::backend::VerifiedInitTarget>,
    ) -> anyhow::Result<WorkspaceInfo> {
        if let Some(expected) = verified {
            btrfs_common::verify_init_target_identity(Path::new(original_path), expected)?;
        }
        let peer_uid = verified.map(|v| v.peer_uid);
        recover_orphan_backup(original_path, &self.data_root.join(ws_id), peer_uid).await?;

        // Resolve symlink to real path to avoid copying the symlink itself
        let resolved = resolve_symlink_path(original_path).await?;
        if let Some(expected) = verified {
            btrfs_common::verify_resolved_init_target(&resolved, expected)?;
        }
        let resolved_str = resolved.to_string_lossy().to_string();

        let subvol_path = self.data_root.join(ws_id);
        let snap_dir = self.snapshots_dir.join(ws_id);

        // Admit before any init side effect (#7234).
        btrfs_common::ensure_create_allowed(&self.data_root).await?;
        let mut owned_backup = None;
        if let Err(e) = self
            .do_init_storage(
                &resolved_str,
                ws_id,
                &subvol_path,
                &snap_dir,
                &mut owned_backup,
                verified,
            )
            .await
        {
            error!("init_workspace storage failed, cleaning up: {:#}", e);
            btrfs_common::cleanup_init_storage_pinned(
                &resolved_str,
                &subvol_path,
                &snap_dir,
                owned_backup,
                &self.data_root,
            )
            .await;
            return Err(e);
        }

        Ok(WorkspaceInfo {
            ws_id: ws_id.to_string(),
            path: resolved_str,
            snapshot_count: 0,
        })
    }

    async fn create_snapshot(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<()> {
        btrfs_common::ensure_snapshot_id_is_single_component(snapshot_id)?;
        let ws_subvol = self.data_root.join(ws_id);
        let snap_path = self.snapshots_dir.join(ws_id).join(snapshot_id);
        btrfs_common::ensure_create_allowed(&self.data_root).await?;
        btrfs_common::create_snapshot(&ws_subvol, &snap_path, true).await
    }

    async fn rollback(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<PathBuf> {
        btrfs_common::ensure_snapshot_id_is_single_component(snapshot_id)?;
        let ws_path = self.data_root.join(ws_id);
        let tmp_path = self.data_root.join(format!("{}.rollback-tmp", ws_id));
        let snap_path = self.snapshots_dir.join(ws_id).join(snapshot_id);

        // A cancelled live diff releases the outer workspace mutation lock
        // before its detached setup/cleanup finishes. Keep the live subvolume
        // stable until that task has released its directory lease.
        let _diff_lease =
            btrfs_common::lock_diff_tmp_dir(&btrfs_common::workspace_diff_tmp_dir(
                &self.data_root,
                ws_id,
            ))
            .await;

        // Verify ws_path is a real subvolume, not a symlink
        let metadata = tokio::fs::symlink_metadata(&ws_path)
            .await
            .context("Failed to read workspace metadata")?;
        if metadata.file_type().is_symlink() {
            bail!("workspace path {:?} is a symlink, expected btrfs subvolume; aborting rollback to prevent symlink chain corruption", ws_path);
        }

        // Warmup snapshot metadata cache
        btrfs_common::warmup_snapshot_metadata(&snap_path).await;

        // Admit the writable snapshot before moving the workspace aside (#7234).
        btrfs_common::ensure_create_allowed(&self.data_root).await?;

        // Move current workspace aside
        tokio::fs::rename(&ws_path, &tmp_path).await?;

        // Create writable snapshot from target
        match btrfs_common::create_snapshot(&snap_path, &ws_path, false).await {
            Ok(()) => {}
            Err(e) => {
                // Rollback protection: restore original workspace
                error!("rollback snapshot failed, restoring original: {}", e);
                tokio::fs::rename(&tmp_path, &ws_path).await?;
                return Err(e);
            }
        }

        // Clean up old subvolume (non-fatal). Space-aware: on a nearly-full
        // backend the async cleaner may stall (ENOSPC) and leave a DELETED
        // zombie pinning all space, so the guarded path pushes it synchronously
        // and warns loudly with recovery guidance when it cannot (#3053).
        if let Err(e) = btrfs_common::delete_subvolume_space_aware(&tmp_path, &self.data_root).await
        {
            warn!("failed to delete old subvolume (non-fatal): {}", e);
        }

        Ok(ws_path)
    }

    async fn delete_snapshot(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<()> {
        btrfs_common::ensure_snapshot_id_is_single_component(snapshot_id)?;
        let snap_path = self.snapshots_dir.join(ws_id).join(snapshot_id);
        btrfs_common::delete_subvolume_space_aware(&snap_path, &self.data_root).await
    }

    async fn recover_workspace(
        &self,
        ws_id: &str,
        original_path: &str,
    ) -> anyhow::Result<Vec<String>> {
        let subvol_path = self.data_root.join(ws_id);
        let snap_base = self.snapshots_dir.join(ws_id);
        let diff_tmp_dir = btrfs_common::workspace_diff_tmp_dir(&self.data_root, ws_id);

        // Detached live-diff cleanup can outlive the outer workspace mutation
        // lock. Serialize recovery's live-subvolume teardown with that work.
        let _diff_lease = btrfs_common::lock_diff_tmp_dir(&diff_tmp_dir).await;

        super::workspace_recovery::restore(ws_id, &subvol_path, Path::new(original_path)).await?;

        // Delete snapshots before the workspace subvolume so a partial
        // teardown remains retryable.
        btrfs_common::delete_recovery_subvolumes(
            &snap_base,
            &subvol_path,
            &self.data_root,
            original_path,
        )
        .await?;

        // Remove snapshots/{ws_id} directory
        if let Err(e) = tokio::fs::remove_dir_all(&snap_base).await {
            warn!("failed to remove snapshots dir {:?}: {}", snap_base, e);
        }

        // Recovery holds the directory lease, so sweep without reacquiring it.
        let temp_leftovers = btrfs_common::remove_workspace_diff_tmp_dir(
            &diff_tmp_dir,
            &self.data_root,
        )
        .await;

        // The backup can contain files absent from an interrupted migration.
        // Leave it intact; the manager archives it and reports the new location.

        Ok(temp_leftovers)
    }

    async fn diff(
        &self,
        ws_id: &str,
        from: &str,
        to: Option<&str>,
    ) -> anyhow::Result<Vec<DiffEntry>> {
        btrfs_common::ensure_snapshot_id_is_single_component(from)?;
        if let Some(id) = to {
            btrfs_common::ensure_snapshot_id_is_single_component(id)?;
        }
        let snap_base = self.snapshots_dir.join(ws_id);
        let snap_from = snap_base.join(from);
        match to {
            Some(id) => btrfs_common::diff_between_snapshots(&snap_from, &snap_base.join(id)).await,
            None => {
                let live = self.data_root.join(ws_id);
                let tmp_dir = self
                    .data_root
                    .join(btrfs_common::DIFF_TMP_DIR_NAME)
                    .join(ws_id);
                btrfs_common::diff_against_live(&snap_from, &live, &tmp_dir, &self.data_root).await
            }
        }
    }

    async fn cleanup_snapshots(
        &self,
        ws_id: &str,
        snapshot_ids: &[String],
    ) -> anyhow::Result<Vec<(String, SnapshotDeleteOutcome)>> {
        // Whole batch shares ONE risk assessment and, at High risk, ONE
        // bounded cleaner wait (#3053 review P1-c).
        let snap_dir = self.snapshots_dir.join(ws_id);
        Ok(btrfs_common::cleanup_snapshots_batch(&snap_dir, &self.data_root, snapshot_ids).await)
    }

    async fn fork(&self, ws_id: &str, snapshot_id: &str, new_ws_id: &str) -> anyhow::Result<()> {
        btrfs_common::ensure_snapshot_id_is_single_component(snapshot_id)?;
        let snap_path = self.snapshots_dir.join(ws_id).join(snapshot_id);
        let new_ws_path = self.data_root.join(new_ws_id);
        btrfs_common::ensure_create_allowed(&self.data_root).await?;
        btrfs_common::create_snapshot(&snap_path, &new_ws_path, false).await
    }

    async fn gc_generations(&self, _ws_id: &str) -> anyhow::Result<GcResult> {
        Ok(GcResult::default())
    }

    async fn check_environment(&self) -> anyhow::Result<EnvironmentStatus> {
        let mut details = Vec::new();
        let mut healthy = true;

        // Check btrfs-progs
        match Command::new("which").arg("btrfs").output().await {
            Ok(output) if output.status.success() => {
                details.push("btrfs-progs: installed".to_string())
            }
            _ => {
                healthy = false;
                details.push("btrfs-progs: NOT installed".to_string());
            }
        }

        // Check root privileges
        if nix::unistd::geteuid().is_root() {
            details.push("privileges: root".to_string());
        } else {
            healthy = false;
            details.push("privileges: NOT root".to_string());
        }

        // Check btrfs partition availability
        if btrfs_common::is_on_btrfs(&self.data_root).await {
            details.push(format!(
                "btrfs partition: {} available",
                self.data_root.display()
            ));
        } else {
            // data_root might not exist yet; check parent
            let parent = self.data_root.parent().unwrap_or(&self.data_root);
            if btrfs_common::is_on_btrfs(parent).await {
                details.push(format!("btrfs partition: {} available", parent.display()));
            } else {
                healthy = false;
                details.push("btrfs partition: NOT available".to_string());
            }
        }

        // Check write permission on data_root (or its parent)
        let check_path = if self.data_root.exists() {
            &self.data_root
        } else {
            self.data_root.parent().unwrap_or(&self.data_root)
        };
        match tokio::fs::metadata(check_path).await {
            Ok(meta) => {
                let mode = meta.mode();
                if mode & 0o200 != 0 {
                    details.push("write permission: ok".to_string());
                } else {
                    healthy = false;
                    details.push("write permission: DENIED".to_string());
                }
            }
            Err(_) => {
                healthy = false;
                details.push("write permission: path not accessible".to_string());
            }
        }

        Ok(EnvironmentStatus {
            backend: BackendType::BtrfsBase,
            healthy,
            details,
        })
    }

    async fn get_usage(&self) -> anyhow::Result<(u64, u64)> {
        btrfs_common::get_filesystem_usage(&self.data_root).await
    }

    async fn deleted_subvolume_ids(&self) -> anyhow::Result<Vec<u64>> {
        btrfs_common::list_deleted_subvolumes(&self.data_root).await
    }

    /// Ensure data_root and snapshots_dir exist on the already-mounted btrfs partition.
    async fn bootstrap(&self, _config: &DaemonConfig) -> anyhow::Result<()> {
        for dir in [&self.data_root, &self.snapshots_dir] {
            tokio::fs::create_dir_all(dir)
                .await
                .with_context(|| format!("Failed to ensure directory exists: {:?}", dir))?;
        }
        // Zombie sweep (#3053): a previous run may have deleted subvolumes the
        // kernel cleaner could not reclaim under ENOSPC. The daemon reuses the
        // host mount across restarts by design (#2809), so nothing else ever
        // kicks the cleaner. KickOnly: data_root lives on a host partition
        // that other tools may use, so `list -d` is filesystem-wide — the
        // sweep kicks the cleaner but never blocks startup waiting on
        // subvolumes ws-ckpt does not own (review P1-a).
        btrfs_common::sweep_zombie_subvolumes(
            &self.data_root,
            btrfs_common::ZombieSweepPolicy::KickOnly,
        )
        .await;
        // Internal diff temp storage lives at <data_root>/.diff-tmp/<ws-id>/,
        // outside snapshots/ so no recovery scan can ever index a crash
        // leftover as a phantom snapshot. Sweep leftovers from a previous
        // daemon run before any request can start a diff, and surface
        // legacy-named .diff-tmp-* snapshots for manual handling instead of
        // deleting them.
        let diff_tmp_root = self.data_root.join(btrfs_common::DIFF_TMP_DIR_NAME);
        if let Err(e) = tokio::fs::create_dir_all(&diff_tmp_root).await {
            warn!(
                "failed to create internal diff temp root {:?}: {:#}",
                diff_tmp_root, e
            );
        }
        btrfs_common::sweep_diff_tmp_root(&diff_tmp_root, &self.data_root).await;
        btrfs_common::warn_legacy_diff_tmp_snapshots(&self.snapshots_dir).await;
        // Startup awaits bootstrap before rebuilding workspace watchers.
        self.recover_interrupted_rollbacks().await?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::{btrfs_common, BtrfsBaseBackend, BtrfsBaseScenario};
    use std::path::Path;
    use ws_ckpt_common::backend::StorageBackend;
    use ws_ckpt_common::{CleanupRetention, DaemonConfig, SNAPSHOTS_DIR};

    async fn assert_waits_for_detached_diff_cleanup<F, T>(
        tmp_dir: &Path,
        sentinel: &Path,
        mutation: F,
    ) where
        F: std::future::Future<Output = anyhow::Result<T>> + Send + 'static,
        T: Send + 'static,
    {
        let lease = btrfs_common::lock_diff_tmp_dir(tmp_dir).await;
        let mut task = tokio::spawn(mutation);
        assert!(
            tokio::time::timeout(std::time::Duration::from_millis(50), &mut task)
                .await
                .is_err(),
            "live-subvolume mutation ignored the detached diff lease"
        );
        assert!(
            sentinel.exists(),
            "live subvolume was mutated before detached diff cleanup finished"
        );
        drop(lease);
        let _ = tokio::time::timeout(std::time::Duration::from_secs(5), task)
            .await
            .expect("mutation must resume after detached diff cleanup");
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn rollback_waits_for_detached_diff_cleanup() {
        let tmp = tempfile::tempdir().unwrap();
        let ws_id = "ws";
        let live = tmp.path().join("ws-ckpt-data").join(ws_id);
        std::fs::create_dir_all(&live).unwrap();
        std::fs::write(live.join("sentinel"), b"live").unwrap();
        let backend = BtrfsBaseBackend::new(tmp.path().to_path_buf(), BtrfsBaseScenario::InPlace);
        let tmp_dir = btrfs_common::workspace_diff_tmp_dir(&backend.data_root, ws_id);
        assert_waits_for_detached_diff_cleanup(
            &tmp_dir,
            &live.join("sentinel"),
            async move { backend.rollback(ws_id, "snap").await },
        )
        .await;
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn recovery_waits_for_detached_diff_cleanup() {
        let tmp = tempfile::tempdir().unwrap();
        let live = tmp.path().join("ws-ckpt-data").join("ws");
        std::fs::create_dir_all(&live).unwrap();
        std::fs::write(live.join("sentinel"), b"live").unwrap();
        let backend = BtrfsBaseBackend::new(tmp.path().to_path_buf(), BtrfsBaseScenario::InPlace);
        let tmp_dir = btrfs_common::workspace_diff_tmp_dir(&backend.data_root, "ws");
        let original = tmp.path().join("original");
        assert_waits_for_detached_diff_cleanup(
            &tmp_dir,
            &live.join("sentinel"),
            async move {
                backend
                    .recover_workspace("ws", original.to_str().unwrap())
                    .await
            },
        )
        .await;
    }

    fn dummy_config() -> DaemonConfig {
        DaemonConfig {
            mount_path: std::path::PathBuf::from("/tmp/unused"),
            socket_path: std::path::PathBuf::from("/tmp/unused.sock"),
            log_level: "info".to_string(),
            auto_cleanup: false,
            auto_cleanup_keep: CleanupRetention::Count(20),
            auto_cleanup_interval_secs: 86_400,
            health_check_interval_secs: 300,
            backend_type: "btrfs-base".to_string(),
            btrfs_mount: None,
            img_size: 1,
            img_max_percent: 1.0,
            min_free_bytes: 0,
            min_free_percent: 0.0,
        }
    }

    #[tokio::test]
    async fn bootstrap_creates_data_root_and_snapshots_dir() {
        let tmp = tempfile::tempdir().unwrap();
        let backend = BtrfsBaseBackend::new(tmp.path().to_path_buf(), BtrfsBaseScenario::InPlace);
        let data_root = tmp.path().join("ws-ckpt-data");
        let snapshots_dir = data_root.join(ws_ckpt_common::SNAPSHOTS_DIR);

        backend.bootstrap(&dummy_config()).await.unwrap();

        assert!(data_root.is_dir(), "data_root must be created");
        assert!(snapshots_dir.is_dir(), "snapshots_dir must be created");
    }

    #[tokio::test]
    async fn bootstrap_is_idempotent() {
        let tmp = tempfile::tempdir().unwrap();
        let backend = BtrfsBaseBackend::new(tmp.path().to_path_buf(), BtrfsBaseScenario::InPlace);

        backend.bootstrap(&dummy_config()).await.unwrap();
        // A second call on existing directories must succeed.
        backend.bootstrap(&dummy_config()).await.unwrap();
    }

    /// Unsafe snapshot ids are refused before any path is constructed: the
    /// legacy IPC path forwards ids without upstream validation, and
    /// `Path::join` normalizes `./` components away, so the backend must
    /// check the shape of the id itself.
    #[tokio::test]
    async fn create_snapshot_rejects_unsafe_ids() {
        let tmp = tempfile::tempdir().unwrap();
        let backend = BtrfsBaseBackend::new(tmp.path().to_path_buf(), BtrfsBaseScenario::InPlace);
        for (bad, expected) in [
            ("../escape", "single path component"),
            ("./.diff-tmp-backup", "single path component"),
            ("a/b", "single path component"),
            (".", "must not be '.' or '..'"),
        ] {
            let err = backend
                .create_snapshot("ws-abc123", bad)
                .await
                .expect_err("unsafe ids must be rejected");
            assert!(err.to_string().contains(expected), "{bad}: {err:#}");
        }
    }

    #[tokio::test]
    async fn bootstrap_recovery_scans_backend_data_root_not_config_mount_path() {
        let tmp = tempfile::tempdir().unwrap();
        let backend = BtrfsBaseBackend::new(tmp.path().to_path_buf(), BtrfsBaseScenario::InPlace);
        let data_root = tmp.path().join("ws-ckpt-data");
        tokio::fs::create_dir_all(&data_root).await.unwrap();
        let candidate = data_root.join("ws-abc123.rollback-tmp");
        tokio::fs::write(&candidate, b"foreign").await.unwrap();
        tokio::fs::create_dir_all(data_root.join(SNAPSHOTS_DIR).join("ws-abc123"))
            .await
            .unwrap();

        let error = backend.bootstrap(&dummy_config()).await.unwrap_err();

        assert!(format!("{error:#}").contains("ambiguous interrupted rollback"));
        assert!(candidate.exists(), "unsafe candidate must be preserved");
    }

    #[tokio::test]
    async fn do_init_storage_aborts_and_restores_backup_when_parent_changes_before_migration() {
        let tmp = tempfile::tempdir().unwrap();
        let backend = BtrfsBaseBackend::new(tmp.path().join("mount"), BtrfsBaseScenario::CrossDisk);
        let parent = tmp.path().join("parent");
        let moved_parent = tmp.path().join("parent-moved");
        let ws = parent.join("myws");
        std::fs::create_dir_all(&ws).unwrap();
        std::fs::write(ws.join("payload.txt"), "original-data").unwrap();

        let subvol = backend.data_root.join("ws-test1");
        let snap_dir = backend.snapshots_dir.join("ws-test1");
        std::fs::create_dir_all(&subvol).unwrap();

        let parent_for_hook = parent.clone();
        let moved_for_hook = moved_parent.clone();
        let mut owned_backup = None;
        let err = backend
            .do_init_storage_with_hooks(
                ws.to_str().unwrap(),
                "ws-test1",
                &subvol,
                &snap_dir,
                &mut owned_backup,
                None,
                true,
                move |_backup_display| {
                    std::fs::rename(&parent_for_hook, &moved_for_hook)?;
                    let decoy_bak = parent_for_hook.join("myws.pre-init-bak");
                    std::fs::create_dir_all(&decoy_bak)?;
                    std::fs::write(decoy_bak.join("decoy.txt"), "replacement-data")?;
                    Ok(())
                },
                || Ok(()),
            )
            .await
            .unwrap_err();

        assert!(
            err.to_string().contains("parent directory") && err.to_string().contains("replaced"),
            "{err:#}"
        );
        assert!(
            owned_backup.is_some(),
            "owned_backup must be populated so cleanup restores the pinned backup"
        );
        super::btrfs_common::cleanup_init_storage_pinned(
            ws.to_str().unwrap(),
            &subvol,
            &snap_dir,
            owned_backup,
            &backend.data_root,
        )
        .await;

        assert_eq!(
            std::fs::read_to_string(moved_parent.join("myws/payload.txt")).unwrap(),
            "original-data"
        );
        assert!(!moved_parent.join("myws.pre-init-bak").exists());
        assert_eq!(
            std::fs::read_to_string(parent.join("myws.pre-init-bak/decoy.txt")).unwrap(),
            "replacement-data",
            "recreated parent must not be modified by cleanup"
        );
    }

    #[tokio::test]
    async fn do_init_storage_aborts_and_restores_backup_when_parent_changes_during_migration() {
        let tmp = tempfile::tempdir().unwrap();
        let backend = BtrfsBaseBackend::new(tmp.path().join("mount"), BtrfsBaseScenario::CrossDisk);
        let parent = tmp.path().join("parent");
        let moved_parent = tmp.path().join("parent-moved");
        let ws = parent.join("myws");
        std::fs::create_dir_all(&ws).unwrap();
        std::fs::write(ws.join("payload.txt"), "original-data").unwrap();

        let subvol = backend.data_root.join("ws-test2");
        let snap_dir = backend.snapshots_dir.join("ws-test2");
        std::fs::create_dir_all(&subvol).unwrap();

        let parent_for_hook = parent.clone();
        let moved_for_hook = moved_parent.clone();
        let mut owned_backup = None;
        let err = backend
            .do_init_storage_with_hooks(
                ws.to_str().unwrap(),
                "ws-test2",
                &subvol,
                &snap_dir,
                &mut owned_backup,
                None,
                true,
                |_| Ok(()),
                move || {
                    std::fs::rename(&parent_for_hook, &moved_for_hook)?;
                    std::fs::create_dir_all(&parent_for_hook)?;
                    Ok(())
                },
            )
            .await
            .unwrap_err();

        assert!(
            err.to_string().contains("parent directory") && err.to_string().contains("replaced"),
            "{err:#}"
        );
        super::btrfs_common::cleanup_init_storage_pinned(
            ws.to_str().unwrap(),
            &subvol,
            &snap_dir,
            owned_backup,
            &backend.data_root,
        )
        .await;

        assert_eq!(
            std::fs::read_to_string(moved_parent.join("myws/payload.txt")).unwrap(),
            "original-data"
        );
        assert!(
            !std::fs::symlink_metadata(moved_parent.join("myws"))
                .unwrap()
                .is_symlink(),
            "original workspace must be restored as a real directory, not replaced by a symlink"
        );
        assert!(!moved_parent.join("myws.pre-init-bak").exists());
        assert_eq!(
            std::fs::read_dir(&parent).unwrap().count(),
            0,
            "recreated parent must remain untouched"
        );
    }
}
