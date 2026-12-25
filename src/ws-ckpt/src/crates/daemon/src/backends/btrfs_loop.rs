use std::fs::OpenOptions;
use std::io;
use std::os::fd::{AsRawFd, RawFd};
use std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

use anyhow::{bail, Context};
use async_trait::async_trait;
use nix::unistd::{chown, Gid, Uid};
use tokio::process::Command;
use tracing::{error, info, warn};

use ws_ckpt_common::backend::*;
use ws_ckpt_common::persist::LoopImgState;
use ws_ckpt_common::{
    DaemonConfig, DiffEntry, WorkspaceGenerationTokenV2, WorkspaceInfo, SNAPSHOTS_DIR,
};

use super::{btrfs_common, btrfs_identity, rollback_recovery};
use crate::util::{is_mounted, run_command, run_command_checked};
use btrfs_common::{recover_orphan_backup, resolve_symlink_path};

pub struct BtrfsLoopBackend {
    pub mount_path: PathBuf,
    pub img_path: PathBuf,
    pub snapshots_dir: PathBuf,
}

impl BtrfsLoopBackend {
    pub fn new(mount_path: PathBuf, img_path: PathBuf) -> Self {
        let snapshots_dir = mount_path.join(SNAPSHOTS_DIR);
        Self {
            mount_path,
            img_path,
            snapshots_dir,
        }
    }

    async fn recover_interrupted_rollbacks(&self) -> anyhow::Result<()> {
        rollback_recovery::recover_interrupted_rollbacks(&self.mount_path)
            .await
            .context("failed to recover interrupted BtrfsLoop rollback")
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

        // 1. Create subvolume
        btrfs_common::create_subvolume(subvol_path).await?;

        // 2. Create snapshots dir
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

        // 4. Open the verified backup fd under the pinned parent (and verify
        //    the parent path itself has not changed) so rsync reads from the
        //    exact directory we will later delete.
        let pinned_step4 = std::sync::Arc::clone(&pinned);
        let backup_id_step4 = backup_identity.clone();
        let backup_fd = tokio::task::spawn_blocking(move || -> anyhow::Result<_> {
            pinned_step4.verify_parent_path_unchanged()?;
            pinned_step4.open_verified_backup_fd(&backup_id_step4, "migrate workspace contents")
        })
        .await
        .context("backup verification task failed")??;
        btrfs_common::migrate_backup_fd_rsync(backup_fd, subvol_path).await?;

        // 4a. Flush dirty data to disk so subsequent snapshots are instant
        let sync_status = Command::new("btrfs")
            .args(["filesystem", "sync", &subvol_path.to_string_lossy()])
            .status()
            .await
            .context("failed to run btrfs filesystem sync")?;
        if !sync_status.success() {
            warn!("btrfs filesystem sync returned non-zero, falling back to sync()");
            Command::new("sync").status().await.ok();
        }

        // 5. Re-verify parent path and backup identity, then create and verify
        //    symlink relative to the pinned parent fd so an ancestor swap or
        //    parent rename/recreation during rsync aborts without deleting the
        //    original backup.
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
            "BtrfsLoopBackend: storage init complete for ws_id={}, subvol={}",
            ws_id,
            subvol_path.display()
        );
        Ok(())
    }
}

#[async_trait]
impl StorageBackend for BtrfsLoopBackend {
    fn backend_type(&self) -> BackendType {
        BackendType::BtrfsLoop
    }

    fn data_root(&self) -> &Path {
        &self.mount_path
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
        btrfs_identity::live_generation(&self.mount_path, ws_id)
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
        recover_orphan_backup(original_path, &self.mount_path.join(ws_id), peer_uid).await?;

        // Resolve symlink to real path to avoid copying the symlink itself
        let resolved = resolve_symlink_path(original_path).await?;
        if let Some(expected) = verified {
            btrfs_common::verify_resolved_init_target(&resolved, expected)?;
        }
        let resolved_str = resolved.to_string_lossy().to_string();

        let subvol_path = self.mount_path.join(ws_id);
        let snap_dir = self.snapshots_dir.join(ws_id);

        // Admit before any init side effect (#7234).
        btrfs_common::ensure_create_allowed(&self.mount_path).await?;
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
                &self.mount_path,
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
        let ws_subvol = self.mount_path.join(ws_id);
        let snap_path = self.snapshots_dir.join(ws_id).join(snapshot_id);
        btrfs_common::ensure_create_allowed(&self.mount_path).await?;
        btrfs_common::create_snapshot(&ws_subvol, &snap_path, true).await
    }

    async fn rollback(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<PathBuf> {
        btrfs_common::ensure_snapshot_id_is_single_component(snapshot_id)?;
        let ws_path = self.mount_path.join(ws_id);
        let tmp_path = self.mount_path.join(format!("{}.rollback-tmp", ws_id));
        let snap_path = self.snapshots_dir.join(ws_id).join(snapshot_id);

        // A cancelled live diff releases the outer workspace mutation lock
        // before its detached setup/cleanup finishes. Keep the live subvolume
        // stable until that task has released its directory lease.
        let _diff_lease =
            btrfs_common::lock_diff_tmp_dir(&btrfs_common::workspace_diff_tmp_dir(
                &self.mount_path,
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
        btrfs_common::ensure_create_allowed(&self.mount_path).await?;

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
        if let Err(e) =
            btrfs_common::delete_subvolume_space_aware(&tmp_path, &self.mount_path).await
        {
            warn!("failed to delete old subvolume (non-fatal): {}", e);
        }

        Ok(ws_path)
    }

    async fn delete_snapshot(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<()> {
        btrfs_common::ensure_snapshot_id_is_single_component(snapshot_id)?;
        let snap_path = self.snapshots_dir.join(ws_id).join(snapshot_id);
        btrfs_common::delete_subvolume_space_aware(&snap_path, &self.mount_path).await
    }

    async fn recover_workspace(
        &self,
        ws_id: &str,
        original_path: &str,
    ) -> anyhow::Result<Vec<String>> {
        let subvol_path = self.mount_path.join(ws_id);
        let snap_base = self.snapshots_dir.join(ws_id);
        let diff_tmp_dir = btrfs_common::workspace_diff_tmp_dir(&self.mount_path, ws_id);

        // Detached live-diff cleanup can outlive the outer workspace mutation
        // lock. Serialize recovery's live-subvolume teardown with that work.
        let _diff_lease = btrfs_common::lock_diff_tmp_dir(&diff_tmp_dir).await;

        super::workspace_recovery::restore(ws_id, &subvol_path, Path::new(original_path)).await?;

        // Delete snapshots before the workspace subvolume so a partial
        // teardown remains retryable.
        btrfs_common::delete_recovery_subvolumes(
            &snap_base,
            &subvol_path,
            &self.mount_path,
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
            &self.mount_path,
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
                let live = self.data_root().join(ws_id);
                let tmp_dir = self
                    .data_root()
                    .join(btrfs_common::DIFF_TMP_DIR_NAME)
                    .join(ws_id);
                btrfs_common::diff_against_live(&snap_from, &live, &tmp_dir, &self.mount_path).await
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
        Ok(btrfs_common::cleanup_snapshots_batch(&snap_dir, &self.mount_path, snapshot_ids).await)
    }

    async fn fork(&self, ws_id: &str, snapshot_id: &str, new_ws_id: &str) -> anyhow::Result<()> {
        btrfs_common::ensure_snapshot_id_is_single_component(snapshot_id)?;
        let snap_path = self.snapshots_dir.join(ws_id).join(snapshot_id);
        let new_ws_path = self.mount_path.join(new_ws_id);
        btrfs_common::ensure_create_allowed(&self.mount_path).await?;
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

        // Check loop device availability
        match Command::new("losetup").arg("--list").output().await {
            Ok(output) if output.status.success() => {
                details.push("loop devices: available".to_string())
            }
            _ => {
                healthy = false;
                details.push("loop devices: NOT available".to_string());
            }
        }

        Ok(EnvironmentStatus {
            backend: BackendType::BtrfsLoop,
            healthy,
            details,
        })
    }

    async fn get_usage(&self) -> anyhow::Result<(u64, u64)> {
        // Any failure is treated as a real anomaly (manual umount, fs crash, etc.); attach mount path for context.
        btrfs_common::get_filesystem_usage(&self.mount_path)
            .await
            .with_context(|| {
                format!(
                    "failed to get btrfs filesystem usage at {}",
                    self.mount_path.display()
                )
            })
    }

    async fn deleted_subvolume_ids(&self) -> anyhow::Result<Vec<u64>> {
        btrfs_common::list_deleted_subvolumes(&self.mount_path).await
    }

    async fn bootstrap(&self, config: &DaemonConfig) -> anyhow::Result<()> {
        btrfs_common::ensure_btrfs_support()
            .await
            .context("btrfs kernel support is required")?;

        let img_path_str = self.img_path.to_string_lossy().to_string();
        let img_dir = derive_img_dir(&img_path_str)
            .context("Failed to derive image directory from self.img_path")?;

        tokio::fs::create_dir_all(&img_dir)
            .await
            .context("Failed to create ws-ckpt data directory")?;

        // A newly created image already matches target; only reconcile pre-existing ones.
        let img_existed_before = tokio::fs::metadata(&self.img_path).await.is_ok();
        if !img_existed_before {
            create_sparse_image(&img_path_str, config, &img_dir).await?;
        }

        tokio::fs::create_dir_all(&self.mount_path)
            .await
            .context("Failed to create mount point directory")?;

        let mount_path_str = self.mount_path.to_string_lossy().to_string();
        let mounted = is_mounted(&mount_path_str).await?;
        let needs_mount = if mounted {
            // Check if our img is already the one mounted here (inode-based).
            // A lost association (missing /dev node) must not invalidate the
            // healthy ones — reuse the mount when any active loop matches.
            let our_loops = associated_loops(&img_path_str).await.ok();
            let mounted_source = run_command("findmnt", &["-no", "SOURCE", &mount_path_str])
                .await
                .ok()
                .map(|s| last_nonempty_line(&s).to_string());
            if let Some(lost) = our_loops
                .as_ref()
                .map(|l| &l.lost)
                .filter(|l| !l.is_empty())
            {
                warn!(
                    "Image {} has lost loop associations {:?} (missing device nodes)",
                    img_path_str, lost
                );
            }
            match (&our_loops, &mounted_source) {
                (Some(ours), Some(src)) if ours.active.contains(src) => {
                    info!("Already mounted at {:?} (loop {})", self.mount_path, src);
                    false
                }
                _ => {
                    info!(
                        "{} mounted by {:?} but our img loops are {:?}; overmounting",
                        mount_path_str, mounted_source, our_loops
                    );
                    true
                }
            }
        } else {
            true
        };
        if needs_mount {
            let image = image_identity(&img_path_str).await?;
            detach_idle_image_loops(&img_path_str, image).await?;
            for attempt in 0..2 {
                let loop_device = attach_loop(&img_path_str).await?;
                match run_command_checked("mount", &[&loop_device, &mount_path_str]).await {
                    Ok(()) => {
                        info!("Mounted {} at {}", loop_device, mount_path_str);
                        break;
                    }
                    Err(e) => {
                        if let Err(cleanup_err) =
                            detach_idle_image_loops(&img_path_str, image).await
                        {
                            return Err(e).context(format!(
                                "Failed to mount btrfs image; loop cleanup incomplete: {cleanup_err:#}"
                            ));
                        }
                        if attempt == 0 {
                            warn!("Mount of {} failed: {e:#}; retrying once with a new loop association", loop_device);
                            continue;
                        }
                        return Err(e).context("Failed to mount btrfs image");
                    }
                }
            }
        }

        // Zombie sweep (#3053): a previous run may have deleted subvolumes the
        // kernel cleaner could not reclaim under ENOSPC. The daemon reuses this
        // mount across restarts by design (#2809), so no mount cycle ever kicks
        // the cleaner on its own — push it explicitly before anything else
        // (including img size reconcile) makes decisions based on used space.
        // KickThenWait: the loop image is ws-ckpt's own filesystem, so every
        // dead-list entry is ours and the sweep may block on a bounded sync
        // wait for the drain.
        let sweep_outcome = btrfs_common::sweep_zombie_subvolumes(
            &self.mount_path,
            btrfs_common::ZombieSweepPolicy::KickThenWait {
                wait_timeout: btrfs_common::BOOTSTRAP_ZOMBIE_SWEEP_TIMEOUT,
            },
        )
        .await;

        if img_existed_before {
            let outcome =
                reconcile_img_size(&img_path_str, &mount_path_str, config, sweep_outcome).await;
            handle_reconcile_outcome(outcome, &mount_path_str, || is_mounted(&mount_path_str))
                .await?;
        }

        let snapshots_dir = self.mount_path.join(SNAPSHOTS_DIR);
        tokio::fs::create_dir_all(&snapshots_dir)
            .await
            .context("Failed to create snapshots directory")?;

        // Internal diff temp storage lives at <mount>/.diff-tmp/<ws-id>/,
        // outside snapshots/ so no recovery scan can ever index a crash
        // leftover as a phantom snapshot. Sweep leftovers from a previous
        // daemon run before any request can start a diff, and surface
        // legacy-named .diff-tmp-* snapshots for manual handling instead of
        // deleting them.
        let diff_tmp_root = self.mount_path.join(btrfs_common::DIFF_TMP_DIR_NAME);
        if let Err(e) = tokio::fs::create_dir_all(&diff_tmp_root).await {
            warn!(
                "failed to create internal diff temp root {:?}: {:#}",
                diff_tmp_root, e
            );
        }
        btrfs_common::sweep_diff_tmp_root(&diff_tmp_root, &self.mount_path).await;
        btrfs_common::warn_legacy_diff_tmp_snapshots(&self.snapshots_dir).await;

        // Startup awaits bootstrap before rebuilding workspace watchers.
        self.recover_interrupted_rollbacks().await?;

        info!("BtrfsLoop bootstrap complete (img={:?})", self.img_path);
        Ok(())
    }

    async fn loop_img_state(&self) -> Option<LoopImgState> {
        let img_size_bytes = match tokio::fs::metadata(&self.img_path).await {
            Ok(m) => m.len(),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return None,
            Err(e) => {
                warn!("loop_img_state: stat {:?} failed: {:#}", self.img_path, e);
                return None;
            }
        };
        let img_path_str = self.img_path.to_string_lossy().to_string();
        let last_loop_device = find_loop_device_for(&img_path_str).await.ok();
        Some(LoopImgState {
            img_path: self.img_path.clone(),
            img_size_bytes,
            last_loop_device,
        })
    }
}

// ────────────────────────────────────────────────────────────────────────────
// Effective image path resolution & legacy migration
// ────────────────────────────────────────────────────────────────────────────

/// Decide which image file the daemon will operate on this run, performing a
/// best-effort one-shot migration from the pre-FHS legacy path to the canonical
/// path when applicable. This is invoked before `BtrfsLoopBackend::new`.
///
/// Decision tree:
///
/// 1. `mount_path` already mounted — classify via `losetup -j` (inode-based):
///    - Ours (target): return target.
///    - OursLegacy: try in-place relocation (umount → rename → remount).
///      Pre-rename failure (busy / cross-fs / cmd error) → fall back to legacy.
///      Post-rename failure (losetup/mount) → return target; bootstrap will mount.
///    - External / Stale / probe error: fall through to cold path.
/// 2. Cold path (mount not active or not ours):
///    - target exists → use target.
///    - target missing && legacy exists → attempt migration.
///      - success → use target.
///      - failure → warn and fall back to legacy; daemon serves on legacy and
///        retries migration on the next start.
///    - neither exists → use target (fresh install; bootstrap will create).
pub async fn decide_effective_img_path(
    mount_path: &Path,
    target: &Path,
    legacy: &Path,
) -> anyhow::Result<PathBuf> {
    let mount_path_str = mount_path.to_string_lossy().to_string();
    match is_mounted(&mount_path_str).await {
        Ok(true) => {
            match classify_mount(&mount_path_str, target, legacy).await {
                Ok(MountDisposition::Ours(loop_dev)) => {
                    info!("Mount at {} is ours (loop {})", mount_path_str, loop_dev);
                    return Ok(target.to_path_buf());
                }
                Ok(MountDisposition::OursLegacy(loop_dev)) => {
                    info!(
                        "Mount at {} backs legacy img; attempting live relocation",
                        mount_path_str
                    );
                    match try_relocate_active_legacy_mount(
                        &mount_path_str,
                        legacy,
                        target,
                        &loop_dev,
                    )
                    .await
                    {
                        Ok(()) => {
                            info!("Live img migration complete: {:?} -> {:?}", legacy, target);
                            return Ok(target.to_path_buf());
                        }
                        Err(e) => {
                            error!(
                                "In-place relocation from legacy {:?} -> target {:?} \
                                 aborted: {:#}. Daemon will keep serving on legacy this \
                                 run; migration will retry on next start once the mount \
                                 is idle.",
                                legacy, target, e
                            );
                            return Ok(legacy.to_path_buf());
                        }
                    }
                }
                Ok(MountDisposition::Stale(loop_dev)) => {
                    warn!(
                        "Mount at {} uses loop {} which doesn't back target or legacy; \
                         bootstrap will overmount",
                        mount_path_str, loop_dev
                    );
                    // Don't umount here — stacked mount removal can cascade via
                    // propagation and destroy our own underlying mount. Bootstrap
                    // will overmount on top of the stale layer safely.
                }
                Ok(MountDisposition::External) => {
                    info!(
                        "{} has an external (non-btrfs-loop) mount; \
                         bootstrap will overmount with our btrfs image",
                        mount_path_str
                    );
                    // Fall through to cold path.
                }
                Err(e) => {
                    warn!(
                        "classify_mount({}) failed: {:#}; falling through to cold path",
                        mount_path_str, e
                    );
                }
            }
        }
        Ok(false) => {}
        Err(e) => {
            // /proc/mounts being unreadable is a degenerate state that downstream
            // `bootstrap()` will also hit (it calls `is_mounted` with `?`), so the
            // daemon won't actually drift into a wrong-img branch — bootstrap will
            // bail before touching loop/mount. Logging here and proceeding to the
            // cold path is enough; we don't need a second loud failure.
            warn!(
                "Failed to check mount state of {}: {:#}; assuming not mounted",
                mount_path_str, e
            );
        }
    }

    let target_exists = tokio::fs::metadata(target).await.is_ok();
    let legacy_exists = tokio::fs::metadata(legacy).await.is_ok();

    if target_exists {
        if legacy_exists {
            warn!(
                "Both target {:?} and legacy {:?} exist; using target. \
                 Legacy is left in place — please remove manually after verification.",
                target, legacy
            );
        }
        return Ok(target.to_path_buf());
    }

    if legacy_exists {
        info!(
            "Target img missing, legacy img at {:?} present — attempting one-shot migration",
            legacy
        );
        match migrate_legacy_img(legacy, target).await {
            Ok(()) => {
                info!("Migrated legacy img {:?} -> {:?}", legacy, target);
                return Ok(target.to_path_buf());
            }
            Err(e) => {
                error!(
                    "Failed to migrate legacy img {:?} -> {:?}: {:#}. \
                     Daemon will serve on the legacy path and retry migration on next start. \
                     Old data is intact.",
                    legacy, target, e
                );
                return Ok(legacy.to_path_buf());
            }
        }
    }

    // Fresh install: nothing exists yet.
    Ok(target.to_path_buf())
}

/// Mount ownership classification for `mount_path`.
enum MountDisposition {
    /// External mount (non-btrfs, or btrfs on a non-loop block device).
    External,
    /// Our btrfs-loop: the loop device backing `target` is what's mounted.
    Ours(String),
    /// Our btrfs-loop backing `legacy` img (needs migration).
    OursLegacy(String),
    /// A loop-backed btrfs mount that doesn't match target or legacy (stale).
    Stale(String),
}

/// Classify the mount at `mount_path` using inode-based ownership detection.
///
/// Instead of reading BACK-FILE (which breaks across mount namespaces due to
/// kernel `d_path()` rendering), we use `losetup -j <img>` which matches by
/// st_dev+st_ino — correct regardless of which namespace the loop was created in.
async fn classify_mount(
    mount_path: &str,
    target: &Path,
    legacy: &Path,
) -> anyhow::Result<MountDisposition> {
    let raw = run_command("findmnt", &["-no", "FSTYPE,SOURCE", mount_path])
        .await
        .context("findmnt FSTYPE,SOURCE failed")?;
    let line = last_nonempty_line(&raw);
    if line.is_empty() {
        return Ok(MountDisposition::External);
    }
    let mut parts = line.splitn(2, char::is_whitespace);
    let fstype = parts.next().unwrap_or("");
    let source = parts.next().unwrap_or("").trim();

    if fstype != "btrfs" || !source.starts_with("/dev/loop") {
        return Ok(MountDisposition::External);
    }

    // source is /dev/loopN. Check ownership via inode-based losetup -j.
    let target_str = target.to_string_lossy();
    if let Ok(dev) = find_loop_device_for(&target_str).await {
        if dev == source {
            return Ok(MountDisposition::Ours(source.to_string()));
        }
    }
    let legacy_str = legacy.to_string_lossy();
    if let Ok(dev) = find_loop_device_for(&legacy_str).await {
        if dev == source {
            return Ok(MountDisposition::OursLegacy(source.to_string()));
        }
    }

    // Loop device at mount_path doesn't match target or legacy — stale.
    Ok(MountDisposition::Stale(source.to_string()))
}

/// Extract the last non-empty line from command output.
/// Stacked mounts produce multiple findmnt lines; the last is the topmost.
fn last_nonempty_line(s: &str) -> &str {
    s.lines()
        .rev()
        .find(|l| !l.trim().is_empty())
        .map(|l| l.trim())
        .unwrap_or("")
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct ImageIdentity {
    dev: u64,
    ino: u64,
}

async fn image_identity(img: &str) -> anyhow::Result<ImageIdentity> {
    let meta = tokio::fs::metadata(img).await?;
    Ok(ImageIdentity {
        dev: meta.dev(),
        ino: meta.ino(),
    })
}

/// Loop associations to one backing image. util-linux 2.40+ prints
/// "<dev> (lost)" when the association survives in the kernel but the
/// /dev node is gone; such loops cannot be opened or detached by path,
/// so they are reported separately instead of failing the whole lookup.
#[derive(Debug, Default)]
struct ImageLoopAssociations {
    active: Vec<String>,
    lost: Vec<String>,
}

async fn associated_loops(img: &str) -> anyhow::Result<ImageLoopAssociations> {
    let out = run_command(
        "losetup",
        &["--list", "--noheadings", "--output", "NAME", "-j", img],
    )
    .await?;
    let mut associations = ImageLoopAssociations::default();
    for line in out.lines().filter(|line| !line.trim().is_empty()) {
        let trimmed = line.trim();
        let (dev, lost) = match trimmed.strip_suffix(" (lost)") {
            Some(dev) => (dev, true),
            None => (trimmed, false),
        };
        let digits = dev
            .strip_prefix("/dev/loop")
            .with_context(|| format!("Invalid loop device: {dev}"))?;
        if digits.is_empty() || !digits.bytes().all(|c| c.is_ascii_digit()) {
            bail!("Invalid loop device: {dev}");
        }
        if lost {
            associations.lost.push(dev.to_string());
        } else {
            associations.active.push(dev.to_string());
        }
    }
    Ok(associations)
}

// Linux include/uapi/linux/loop.h. The unused fields are required by the ioctl ABI.
#[repr(C)]
#[allow(dead_code)]
struct LoopInfo64 {
    lo_device: u64,
    lo_inode: u64,
    lo_rdevice: u64,
    lo_offset: u64,
    lo_sizelimit: u64,
    lo_number: u32,
    lo_encrypt_type: u32,
    lo_encrypt_key_size: u32,
    lo_flags: u32,
    lo_file_name: [u8; 64],
    lo_crypt_name: [u8; 64],
    lo_encrypt_key: [u8; 32],
    lo_init: [u64; 2],
}

impl Default for LoopInfo64 {
    fn default() -> Self {
        // SAFETY: every field is an integer or integer array, so zero is a valid value.
        unsafe { std::mem::zeroed() }
    }
}

fn loop_ioctl(fd: RawFd, request: libc::c_ulong, info: *mut LoopInfo64) -> io::Result<()> {
    // SAFETY: `info` is either a valid loop_info64 pointer or null for LOOP_CLR_FD.
    let rc = unsafe { libc::ioctl(fd, request, info) };
    if rc < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

async fn detach_idle_image_loops(img: &str, expected: ImageIdentity) -> anyhow::Result<()> {
    let associations = associated_loops(img).await?;
    for dev in &associations.active {
        if !detach_owned_unused_loop(img, dev, expected).await? {
            bail!("Loop {dev} is in use or its ownership is uncertain; refusing to reattach image");
        }
        info!("Detached idle loop {dev} for btrfs image");
    }
    let remaining = associated_loops(img).await?;
    if !remaining.active.is_empty() {
        bail!(
            "Loop associations changed during cleanup ({:?}); refusing to reattach image",
            remaining.active
        );
    }
    if !remaining.lost.is_empty() {
        // Reattaching would create a second binding alongside a holder we
        // cannot inspect or detach; keep the site for manual recovery.
        bail!(
            "Lost loop associations {:?} for the image cannot be detached (missing device nodes); \
             refusing to reattach image — resolve them manually (e.g. detach by loop number or reboot) first",
            remaining.lost
        );
    }
    Ok(())
}

/// Release only an idle association to this exact image. O_EXCL guards against
/// mounts in other namespaces. A deferred AUTOCLEAR after CLR_FD means some
/// other opener still holds the device; the flag is undone to stay in charge
/// and the detach is retried briefly, which tolerates short-lived openers
/// (e.g. udev probing after the failed mount, issue #9437). A long-term holder
/// keeps the association and the caller refuses to reattach.
async fn detach_owned_unused_loop(
    img: &str,
    dev: &str,
    expected: ImageIdentity,
) -> anyhow::Result<bool> {
    if image_identity(img).await? != expected {
        return Ok(false);
    }
    let associated = associated_loops(img).await?;
    if !associated.active.iter().any(|candidate| candidate == dev) {
        return Ok(false);
    }
    let number: u32 = dev
        .strip_prefix("/dev/loop")
        .and_then(|s| s.parse().ok())
        .context("Invalid loop device name")?;
    let file = match OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_EXCL | libc::O_NOFOLLOW)
        .open(dev)
    {
        Ok(file) => file,
        Err(e) if e.raw_os_error() == Some(libc::EBUSY) => return Ok(false),
        Err(e) => return Err(e).with_context(|| format!("Cannot exclusively open {dev}")),
    };
    if !file.metadata()?.file_type().is_block_device() {
        return Ok(false);
    }
    let fd = file.as_raw_fd();
    let mut before = LoopInfo64::default();
    loop_ioctl(fd, 0x4c05, &mut before).context("Cannot inspect loop binding")?;
    const AUTOCLEAR: u32 = 4;
    if before.lo_number != number
        || before.lo_device != expected.dev
        || before.lo_inode != expected.ino
        || before.lo_offset != 0
        || before.lo_sizelimit != 0
        || before.lo_flags & AUTOCLEAR != 0
    {
        return Ok(false);
    }
    // CLR_FD only defers the detach (AUTOCLEAR) while another opener exists;
    // short-lived openers such as udev probes close within milliseconds, so a
    // brief bounded retry (at most three CLR_FD attempts in total) detaches
    // cleanly instead of failing the whole mount retry (#9437). The flag is
    // undone before every wait so a genuine holder cannot pull the association
    // out from under us, and a persistent holder still ends in the
    // conservative refuse-and-keep path below.
    const DETACH_RETRIES: usize = 2;
    const RETRY_DELAY: std::time::Duration = std::time::Duration::from_millis(100);
    // The association must still target this exact image before every CLR_FD:
    // a concurrent plain-fd holder can retarget it via LOOP_CHANGE_FD or shift
    // its geometry via LOOP_SET_STATUS64 while we wait, and detaching then
    // would release another image's association (PR #9471 review).
    let identity_matches = |info: &LoopInfo64| {
        info.lo_number == number
            && info.lo_device == expected.dev
            && info.lo_inode == expected.ino
            && info.lo_offset == 0
            && info.lo_sizelimit == 0
    };
    loop_ioctl(fd, 0x4c01, std::ptr::null_mut()).context("Cannot clear loop binding")?;
    let mut after = LoopInfo64::default();
    for retry in 0..=DETACH_RETRIES {
        match loop_ioctl(fd, 0x4c05, &mut after) {
            Err(e) if e.raw_os_error() == Some(libc::ENXIO) => return Ok(true),
            Ok(()) if identity_matches(&after) && after.lo_flags & AUTOCLEAR != 0 => {
                after.lo_flags &= !AUTOCLEAR;
                loop_ioctl(fd, 0x4c04, &mut after)
                    .context("Cannot restore busy loop's autoclear flag")?;
                let mut restored = LoopInfo64::default();
                loop_ioctl(fd, 0x4c05, &mut restored)
                    .context("Cannot verify busy loop was retained")?;
                if !identity_matches(&restored) || restored.lo_flags & AUTOCLEAR != 0 {
                    bail!("Busy loop {dev} was not restored");
                }
                if retry == DETACH_RETRIES {
                    return Ok(false);
                }
                tokio::time::sleep(RETRY_DELAY).await;
                match loop_ioctl(fd, 0x4c05, &mut after) {
                    Err(e) if e.raw_os_error() == Some(libc::ENXIO) => return Ok(true),
                    Ok(()) if identity_matches(&after) => {}
                    Ok(()) => bail!("Loop {dev} changed identity during cleanup"),
                    Err(e) => return Err(e).context("Cannot verify loop cleanup"),
                }
                loop_ioctl(fd, 0x4c01, std::ptr::null_mut())
                    .context("Cannot clear loop binding")?;
            }
            Ok(()) => bail!("Loop {dev} changed identity during cleanup"),
            Err(e) => return Err(e).context("Cannot verify loop cleanup"),
        }
    }
    unreachable!("detach retry loop always returns")
}

/// Live-mount migration legacy → target: idle-check, umount, rename, remount.
/// Aborts (without touching the live mount) when busy or cross-fs.
/// On failure after umount, best-effort remounts legacy before bubbling the error.
async fn try_relocate_active_legacy_mount(
    mount_path: &str,
    legacy: &Path,
    target: &Path,
    loop_device: &str,
) -> anyhow::Result<()> {
    if let Some(pids) = check_mount_busy(mount_path).await {
        bail!(
            "mount {} is in use by PIDs [{}]; refusing to umount during relocation",
            mount_path,
            pids
        );
    }

    if let Some(parent) = target.parent() {
        tokio::fs::create_dir_all(parent)
            .await
            .with_context(|| format!("create target parent {:?}", parent))?;
    }
    let legacy_dev = tokio::fs::metadata(legacy)
        .await
        .with_context(|| format!("stat legacy {:?}", legacy))?
        .dev();
    let target_parent = target.parent().unwrap_or_else(|| Path::new("/"));
    let target_dev = tokio::fs::metadata(target_parent)
        .await
        .with_context(|| format!("stat target parent {:?}", target_parent))?
        .dev();
    if legacy_dev != target_dev {
        bail!(
            "legacy {:?} (dev {}) and target parent {:?} (dev {}) are on different \
             filesystems; cross-fs rename is not atomic — this is unexpected since \
             both paths should live under the host root fs",
            legacy,
            legacy_dev,
            target_parent,
            target_dev
        );
    }

    let legacy_str = legacy.to_string_lossy().to_string();

    run_command_checked("umount", &[mount_path])
        .await
        .context("umount mount_path")?;
    // From here on any failure best-effort remounts legacy so the system isn't
    // left worse than before.
    if let Err(e) = run_command_checked("losetup", &["-d", loop_device]).await {
        // Loop still attached — don't rename a file the kernel still tracks as backing.
        if let Err(re) = run_command_checked("mount", &[loop_device, mount_path]).await {
            warn!(
                "losetup -d and remount both failed; mount {} is now offline: {:#}",
                mount_path, re
            );
        }
        return Err(e).context("losetup -d failed; attempted remount of legacy (may have failed)");
    }

    if let Err(e) = tokio::fs::rename(legacy, target).await {
        if let Err(remount_err) = remount_legacy(&legacy_str, mount_path).await {
            warn!(
                "rename {:?} -> {:?} failed and remount of legacy failed too: {:#}; \
                 mount {} is now offline — manual intervention required",
                legacy, target, remount_err, mount_path
            );
        }
        return Err(anyhow::Error::from(e).context(format!("rename {:?} -> {:?}", legacy, target)));
    }

    // Past rename: legacy is gone — we return Ok(()) regardless so the caller
    // uses `target`. If remount fails, bootstrap will handle it on this same run.
    let target_str = target.to_string_lossy().to_string();
    match attach_loop(&target_str).await {
        Ok(new_loop) => {
            if let Err(e) = run_command_checked("mount", &[&new_loop, mount_path]).await {
                let _ = run_command_checked("losetup", &["-d", &new_loop]).await;
                warn!(
                    "Post-rename mount failed ({:#}); bootstrap will retry for {:?}",
                    e, target
                );
            } else {
                info!(
                    "Relocated active mount {} -> backing {:?}",
                    mount_path, target
                );
            }
        }
        Err(e) => {
            warn!(
                "Post-rename losetup --find failed ({:#}); bootstrap will retry for {:?}",
                e, target
            );
        }
    }
    Ok(())
}

/// Reattach + mount `img`; used only by `try_relocate_active_legacy_mount` rollback.
/// Called after `losetup -d` succeeded, so the original loop device is gone and we
/// must allocate a fresh one via `losetup --find`.
async fn remount_legacy(img: &str, mount_path: &str) -> anyhow::Result<()> {
    let loop_dev = attach_loop(img)
        .await
        .context("reattach legacy via losetup --find")?;
    run_command_checked("mount", &[&loop_dev, mount_path])
        .await
        .context("remount legacy after relocation rollback")
}

/// Move `legacy` to `target`. Tries atomic rename first; on `EXDEV` falls back
/// to copy-to-tmp + fsync + atomic rename + unlink-legacy. Failure leaves the
/// legacy file untouched so the next bootstrap can retry.
async fn migrate_legacy_img(legacy: &Path, target: &Path) -> anyhow::Result<()> {
    if let Some(parent) = target.parent() {
        tokio::fs::create_dir_all(parent)
            .await
            .with_context(|| format!("create target parent {:?}", parent))?;
    }

    match tokio::fs::rename(legacy, target).await {
        Ok(()) => Ok(()),
        Err(e) if e.raw_os_error() == Some(libc::EXDEV) => cross_fs_migrate(legacy, target).await,
        Err(e) => {
            Err(anyhow::Error::from(e).context(format!("rename {:?} -> {:?}", legacy, target)))
        }
    }
}

/// EXDEV fallback: long-running copy is staged at `<target>.migrate-tmp` (same
/// fs as `target`), fsync'd, then atomically renamed onto `target`. The legacy
/// file is unlinked only after the new target is fully published, so an
/// interruption never leaves a half-written `target` for the next bootstrap to
/// mount as a corrupt image.
async fn cross_fs_migrate(legacy: &Path, target: &Path) -> anyhow::Result<()> {
    let tmp = {
        let mut t = target.as_os_str().to_owned();
        t.push(".migrate-tmp");
        PathBuf::from(t)
    };
    // Drop any leftover from a previous failed attempt to keep this idempotent.
    let _ = tokio::fs::remove_file(&tmp).await;

    tokio::fs::copy(legacy, &tmp)
        .await
        .with_context(|| format!("cross-fs copy {:?} -> {:?}", legacy, tmp))?;

    let f = tokio::fs::File::open(&tmp)
        .await
        .with_context(|| format!("open tmp for fsync {:?}", tmp))?;
    f.sync_all()
        .await
        .with_context(|| format!("fsync tmp {:?}", tmp))?;
    drop(f);

    tokio::fs::rename(&tmp, target)
        .await
        .with_context(|| format!("atomic publish {:?} -> {:?}", tmp, target))?;

    // Failure to unlink legacy after a successful publish is non-fatal: the
    // next bootstrap sees both files exist and just leaves legacy for manual
    // cleanup.
    if let Err(e) = tokio::fs::remove_file(legacy).await {
        warn!(
            "Migration succeeded but failed to unlink legacy {:?}: {:#}; \
             target {:?} is fully in place — please remove legacy manually.",
            legacy, e, target
        );
    }
    Ok(())
}

// ────────────────────────────────────────────────────────────────────────────
// BtrfsLoop-specific bootstrap helpers
// ────────────────────────────────────────────────────────────────────────────

/// Create a sparse image file sized by `min(img_size GB, total * img_max_percent%)`,
/// degrading to `avail * img_max_percent%` if target exceeds host avail. Then mkfs.btrfs.
async fn create_sparse_image(
    img_path: &str,
    config: &DaemonConfig,
    img_dir: &str,
) -> anyhow::Result<()> {
    // `-P` forces POSIX single-line output; long device names must not wrap.
    let df_output = run_command("df", &["-P", "-B1", img_dir])
        .await
        .context("Failed to get partition info")?;
    let total = parse_df_total(&df_output).context("Failed to parse df total")?;
    let avail = parse_df_available(&df_output).context("Failed to parse df output")?;

    let target = compute_target_size(config.img_size, config.img_max_percent, total);

    const GB: f64 = 1024.0 * 1024.0 * 1024.0;
    let img_size = if target > avail {
        let degraded = (avail as f64 * config.img_max_percent / 100.0) as u64;
        warn!(
            "Target image size {:.1} GB exceeds available {:.1} GB. Degrading to {:.1} GB ({}% of available).",
            target as f64 / GB,
            avail as f64 / GB,
            degraded as f64 / GB,
            config.img_max_percent,
        );
        degraded
    } else {
        target
    };
    info!(
        "Creating sparse image {} bytes ({:.1} GB), total {:.1} GB, avail {:.1} GB",
        img_size,
        img_size as f64 / GB,
        total as f64 / GB,
        avail as f64 / GB,
    );

    run_command_checked("truncate", &["-s", &img_size.to_string(), img_path])
        .await
        .context("Failed to create sparse image file")?;
    // If mkfs fails, drop the just-truncated (zeroed) file. Leaving it behind
    // would let the next bootstrap skip formatting (it only checks existence)
    // and then fail `mount` forever on a superblock-less image.
    if let Err(e) = run_command_checked("mkfs.btrfs", &["-f", img_path]).await {
        if let Err(rm_err) = tokio::fs::remove_file(img_path).await {
            warn!(
                "Failed to remove half-created image {} after mkfs failure: {:#}",
                img_path, rm_err
            );
        }
        return Err(e).context("Failed to format btrfs image");
    }
    Ok(())
}

/// img_path must be absolute with a non-empty parent dir.
fn derive_img_dir(img_path: &str) -> anyhow::Result<String> {
    let parent = Path::new(img_path)
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .with_context(|| {
            format!(
                "Invalid img_path {:?}: must be an absolute path containing a parent directory",
                img_path
            )
        })?;
    Ok(parent.to_string_lossy().to_string())
}

/// Smaller of: absolute cap (`img_size_gb * GiB`) and percentage cap (`total * img_max_percent%`).
fn compute_target_size(img_size_gb: u64, img_max_percent: f64, total_bytes: u64) -> u64 {
    let by_size = img_size_gb.saturating_mul(1024 * 1024 * 1024);
    let by_percent = (total_bytes as f64 * img_max_percent / 100.0) as u64;
    std::cmp::min(by_size, by_percent)
}

/// Failure from `reconcile_img_size`, distinguishing whether the btrfs loop
/// mount remained active or was unmounted before the error occurred.
#[derive(Debug)]
enum ReconcileError {
    /// Failed before unmounting (or after remounting), so the btrfs image mount
    /// should still be active and bootstrap may continue if mount state is intact.
    MountIntact(anyhow::Error),
    /// Failed after `umount` succeeded and before `mount` re-established the
    /// btrfs image; bootstrap must fail closed instead of operating on the
    /// unmounted parent filesystem.
    Unmounted(anyhow::Error),
}

/// Resolve the outcome of `reconcile_img_size` for `BtrfsLoopBackend::bootstrap`.
///
/// Pre-`umount` (or post-remount) failures warn and continue only when
/// `mount_path` is still mounted; post-`umount` failures or any missing /
/// unverifiable mount fail closed so `bootstrap` never writes `snapshots/` into
/// an unmounted host directory (or an exposed underlying stacked mount).
async fn handle_reconcile_outcome<F, Fut>(
    outcome: Result<(), ReconcileError>,
    mount_path: &str,
    check_mounted: F,
) -> anyhow::Result<()>
where
    F: FnOnce() -> Fut,
    Fut: std::future::Future<Output = anyhow::Result<bool>>,
{
    match outcome {
        Ok(()) => Ok(()),
        Err(ReconcileError::Unmounted(e)) => Err(e).with_context(|| {
            format!(
                "Btrfs image size reconcile failed after unmounting {}; \
                 refusing to continue bootstrap with unmounted storage",
                mount_path
            )
        }),
        Err(ReconcileError::MountIntact(e)) => match check_mounted().await {
            Ok(true) => {
                warn!(
                    "Failed to reconcile btrfs image size: {:#}. Continuing with current size.",
                    e
                );
                Ok(())
            }
            Ok(false) => Err(e).with_context(|| {
                format!(
                    "Btrfs image size reconcile failed and {} is no longer mounted; \
                     refusing to continue bootstrap",
                    mount_path
                )
            }),
            Err(mount_err) => Err(e).with_context(|| {
                format!(
                    "Btrfs image size reconcile failed and mount state of {} could not be \
                     verified ({:#}); refusing to continue bootstrap",
                    mount_path, mount_err
                )
            }),
        },
    }
}

/// Operations executed during the shrink-and-remount phase of `reconcile_img_size`.
#[async_trait]
trait ShrinkOps: Sync {
    async fn resize_fs(&self, mount_path: &str, target: u64) -> anyhow::Result<()>;
    async fn find_loop(&self, img_path: &str) -> anyhow::Result<String>;
    async fn umount(&self, mount_path: &str) -> anyhow::Result<()>;
    async fn detach_loop(&self, loop_device: &str) -> anyhow::Result<()>;
    async fn truncate_img(&self, img_path: &str, target: u64) -> anyhow::Result<()>;
    async fn attach_loop(&self, img_path: &str) -> anyhow::Result<String>;
    async fn mount(&self, loop_device: &str, mount_path: &str) -> anyhow::Result<()>;
}

struct RealShrinkOps;

#[async_trait]
impl ShrinkOps for RealShrinkOps {
    async fn resize_fs(&self, mount_path: &str, target: u64) -> anyhow::Result<()> {
        run_command_checked(
            "btrfs",
            &["filesystem", "resize", &target.to_string(), mount_path],
        )
        .await
    }

    async fn find_loop(&self, img_path: &str) -> anyhow::Result<String> {
        find_loop_device_for(img_path).await
    }

    async fn umount(&self, mount_path: &str) -> anyhow::Result<()> {
        run_command_checked("umount", &[mount_path]).await
    }

    async fn detach_loop(&self, loop_device: &str) -> anyhow::Result<()> {
        run_command_checked("losetup", &["-d", loop_device]).await
    }

    async fn truncate_img(&self, img_path: &str, target: u64) -> anyhow::Result<()> {
        run_command_checked("truncate", &["-s", &target.to_string(), img_path]).await
    }

    async fn attach_loop(&self, img_path: &str) -> anyhow::Result<String> {
        attach_loop(img_path).await
    }

    async fn mount(&self, loop_device: &str, mount_path: &str) -> anyhow::Result<()> {
        run_command_checked("mount", &[loop_device, mount_path]).await
    }
}

/// Execute the shrink-and-remount sequence after pre-flight guards pass.
///
/// Failures before `umount` succeeds return `ReconcileError::MountIntact`; any
/// failure after `umount` and before `mount` succeeds returns
/// `ReconcileError::Unmounted` so callers fail closed.
async fn shrink_and_remount<O: ShrinkOps>(
    ops: &O,
    img_path: &str,
    mount_path_str: &str,
    target: u64,
) -> Result<(), ReconcileError> {
    // Shrink fs first — fails cleanly if used bytes exceed target, no data loss.
    ops.resize_fs(mount_path_str, target)
        .await
        .context("Failed to shrink btrfs filesystem (data may exceed new size)")
        .map_err(ReconcileError::MountIntact)?;
    let loop_device = ops
        .find_loop(img_path)
        .await
        .context("Failed to locate loop device for image")
        .map_err(ReconcileError::MountIntact)?;
    ops.umount(mount_path_str)
        .await
        .context("Failed to unmount for image shrink")
        .map_err(ReconcileError::MountIntact)?;

    // Past `umount`: the loop btrfs mount is offline until `mount` below
    // succeeds. Any failure here must be reported as `Unmounted` so bootstrap
    // fails closed instead of writing to the parent filesystem or an exposed
    // underlying stacked mount.
    ops.detach_loop(&loop_device)
        .await
        .context("Failed to detach loop device")
        .map_err(ReconcileError::Unmounted)?;
    ops.truncate_img(img_path, target)
        .await
        .context("Failed to truncate image file")
        .map_err(ReconcileError::Unmounted)?;
    let new_loop = ops
        .attach_loop(img_path)
        .await
        .context("Failed to reattach loop device")
        .map_err(ReconcileError::Unmounted)?;
    if let Err(e) = ops.mount(&new_loop, mount_path_str).await {
        if let Err(detach_err) = ops.detach_loop(&new_loop).await {
            warn!(
                "Failed to detach loop {} after remount failure: {:#}",
                new_loop, detach_err
            );
        }
        return Err(ReconcileError::Unmounted(
            e.context("Failed to remount after image shrink"),
        ));
    }
    Ok(())
}

/// Reconcile on-disk img size against computed target.
///
/// - Equal: no-op (still runs a final `btrfs fs resize max` for self-healing).
/// - Less : grow in place via truncate + `losetup -c`, guarded by host avail.
/// - Greater: shrink via btrfs resize + unmount + truncate + remount, guarded by `fuser -m`.
async fn reconcile_img_size(
    img_path: &str,
    mount_path_str: &str,
    config: &DaemonConfig,
    sweep_outcome: btrfs_common::ZombieSweepOutcome,
) -> Result<(), ReconcileError> {
    let current = tokio::fs::metadata(img_path)
        .await
        .with_context(|| format!("Failed to stat image {}", img_path))
        .map_err(ReconcileError::MountIntact)?
        .len();

    let img_dir = derive_img_dir(img_path)
        .context("Failed to derive image directory from img_path")
        .map_err(ReconcileError::MountIntact)?;
    let df_output = run_command("df", &["-P", "-B1", &img_dir])
        .await
        .context("Failed to get host partition info for reconcile")
        .map_err(ReconcileError::MountIntact)?;
    let total = parse_df_total(&df_output)
        .context("Failed to parse df total")
        .map_err(ReconcileError::MountIntact)?;
    let avail = parse_df_available(&df_output)
        .context("Failed to parse df available")
        .map_err(ReconcileError::MountIntact)?;

    let target = compute_target_size(config.img_size, config.img_max_percent, total);

    // Track whether we actually grew; only log "grown to" after the final fs resize succeeds.
    let mut grew_to: Option<u64> = None;

    match current.cmp(&target) {
        std::cmp::Ordering::Equal => {
            info!("Btrfs image size already matches target: {} bytes", current);
        }
        std::cmp::Ordering::Less => {
            let needed = target - current;
            if needed > avail {
                warn!(
                    "Cannot grow btrfs image: need {} more bytes (target {}) but avail {}. Keeping current ({} bytes).",
                    needed, target, avail, current,
                );
                return Ok(());
            }
            info!("Growing btrfs image: {} -> {} bytes", current, target);
            run_command_checked("truncate", &["-s", &target.to_string(), img_path])
                .await
                .context("Failed to grow sparse image file")
                .map_err(ReconcileError::MountIntact)?;
            let loop_device = find_loop_device_for(img_path)
                .await
                .context("Failed to locate loop device for image")
                .map_err(ReconcileError::MountIntact)?;
            run_command_checked("losetup", &["-c", &loop_device])
                .await
                .context("Failed to refresh loop device capacity")
                .map_err(ReconcileError::MountIntact)?;
            // Final `btrfs fs resize max` runs below; on failure state is recoverable.
            grew_to = Some(target);
        }
        std::cmp::Ordering::Greater => {
            if sweep_outcome != btrfs_common::ZombieSweepOutcome::Clear {
                warn!(
                    "Cannot shrink btrfs image while deleted subvolumes may still pin space. \
                     Keeping current ({} bytes).",
                    current
                );
                return Ok(());
            }
            if btrfs_common::assess_space_risk(Path::new(mount_path_str)).await
                == btrfs_common::SpaceRisk::High
            {
                warn!(
                    "Cannot shrink btrfs image while filesystem usage is high or unverifiable. \
                     Keeping current ({} bytes).",
                    current
                );
                return Ok(());
            }
            if let Some(pids) = check_mount_busy(mount_path_str).await {
                warn!(
                    "Cannot shrink btrfs image: mount {} in use by PIDs [{}]. Keeping current ({} bytes).",
                    mount_path_str, pids, current,
                );
                return Ok(());
            }
            warn!("Shrinking btrfs image: {} -> {} bytes", current, target);
            shrink_and_remount(&RealShrinkOps, img_path, mount_path_str, target).await?;
            info!("Btrfs image shrunk to {} bytes", target);
        }
    }

    // Single exit point: syncs fs size to loop capacity. Also self-heals a previous
    // half-done grow (truncate+losetup -c succeeded but btrfs resize died).
    run_command_checked("btrfs", &["filesystem", "resize", "max", mount_path_str])
        .await
        .context("Failed to sync btrfs filesystem size to loop capacity")
        .map_err(ReconcileError::MountIntact)?;
    if let Some(t) = grew_to {
        info!("Btrfs image grown to {} bytes", t);
    }
    Ok(())
}

/// Advisory check via `fuser -m`; returns PIDs occupying the mount or None.
/// Not routed through `run_command` because fuser exits 1 on the common
/// "nothing using it" path, which `run_command` would treat as hard failure.
async fn check_mount_busy(mount_path: &str) -> Option<String> {
    let output = Command::new("fuser")
        .env("LC_ALL", "C")
        .env("LANG", "C")
        .args(["-m", mount_path])
        .output()
        .await
        .ok()?;
    let pids = String::from_utf8_lossy(&output.stdout).trim().to_string();
    if pids.is_empty() {
        None
    } else {
        Some(pids)
    }
}

/// Attach `img` to a free loop device, then enable direct-IO best-effort.
///
/// The two steps are deliberately separate: a combined
/// `losetup --find --show --direct-io=on` reports a DIO failure through its
/// exit code *after* the device is attached, which would fail bootstrap (and
/// discard the freshly attached device name) on hosts where the kernel
/// rejects DIO — tmpfs backing has no `direct_IO`, and backing devices with
/// logical blocks larger than the loop's 512 (4Kn NVMe, 4096-sector LUKS2)
/// fail the block-size check. DIO is a performance optimization, not a
/// correctness requirement, so those hosts fall back to buffered mode.
///
/// The retry loop handles a device-node race: when every registered loop
/// device is attached (e.g. leftovers from containers that exited without
/// detaching), `LOOP_CTL_GET_FREE` makes the kernel register a new loop
/// device, but udev creates its /dev node asynchronously — so the very
/// losetup that triggered the registration fails with ENOENT. `losetup
/// --find` reports the device that would be handed out next, so its node can
/// be created synchronously before retrying.
async fn attach_loop(img: &str) -> anyhow::Result<String> {
    const ATTEMPTS: u32 = 5;
    let mut last_err: Option<anyhow::Error> = None;
    for attempt in 1..=ATTEMPTS {
        match run_command("losetup", &["--find", "--show", img]).await {
            Ok(dev) => {
                let dev = dev.trim().to_string();
                if let Err(e) = run_command_checked("losetup", &["--direct-io=on", &dev]).await {
                    warn!(
                        "Could not enable direct-io on {} for {}: {:#}. Continuing in buffered mode; \
                         checkpoint latency will be higher.",
                        dev, img, e
                    );
                }
                return Ok(dev);
            }
            Err(e) => {
                warn!(
                    "losetup attach attempt {}/{} for {} failed: {:#}",
                    attempt, ATTEMPTS, img, e
                );
                last_err = Some(e);
                if let Ok(free) = run_command("losetup", &["--find"]).await {
                    ensure_loop_node(free.trim()).await;
                }
                tokio::time::sleep(std::time::Duration::from_millis(200)).await;
            }
        }
    }
    Err(last_err.unwrap_or_else(|| anyhow::Error::msg("losetup failed with no recorded error")))
        .context("Failed to setup loop device")
}

/// Normalize `losetup --find` output to the canonical `/dev/loopN` path.
///
/// util-linux >= 2.40 appends " (lost)" when the kernel device exists but
/// its /dev node is missing — precisely the state the retry path repairs.
/// Returns None for empty output or anything that is not a loop device.
fn normalize_free_loop_dev(raw: &str) -> Option<&str> {
    let path = raw.split_whitespace().next()?;
    let name = Path::new(path).file_name()?.to_str()?;
    let index = name.strip_prefix("loop")?;
    if index.is_empty() || !index.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    Some(path)
}

/// Parse the `major:minor` pair exported at `/sys/block/<dev>/dev`.
///
/// The device number must come from sysfs, never from the device name: with
/// `max_part > 0` the loop driver reserves partition minors and assigns the
/// disk a shifted minor, so `loop1` can be `7:128` rather than `7:1`.
fn parse_sysfs_dev_numbers(raw: &str) -> Option<(&str, &str)> {
    let (major, minor) = raw.trim().split_once(':')?;
    let is_number = |s: &str| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit());
    if is_number(major) && is_number(minor) {
        Some((major, minor))
    } else {
        None
    }
}

/// Arguments for creating a loop device node: block device with the same
/// restrictive mode udev applies — never world-readable, since the node
/// exposes the raw workspace image once attached.
fn loop_node_mknod_args<'a>(node: &'a str, major: &'a str, minor: &'a str) -> [&'a str; 6] {
    ["-m", "0660", node, "b", major, minor]
}

/// Create the `/dev/<free_dev>` node if it does not exist yet.
///
/// Called with the device `losetup --find` would hand out next: the kernel
/// already has the device registered (so `/sys/block/<name>/dev` carries the
/// authoritative device number), only the udev node is missing. The daemon
/// runs as root; failure is non-fatal because udev may still deliver the
/// node before the next retry.
async fn ensure_loop_node(free_dev: &str) {
    let free_dev = match normalize_free_loop_dev(free_dev) {
        Some(path) => path,
        None => return,
    };
    if Path::new(free_dev).exists() {
        return;
    }
    let dev_name = match Path::new(free_dev).file_name().and_then(|n| n.to_str()) {
        Some(name) => name,
        None => return,
    };
    let dev_str = match tokio::fs::read_to_string(format!("/sys/block/{dev_name}/dev")).await {
        Ok(s) => s,
        Err(e) => {
            warn!("Could not read /sys/block/{}/dev: {}", dev_name, e);
            return;
        }
    };
    let (major, minor) = match parse_sysfs_dev_numbers(&dev_str) {
        Some(pair) => pair,
        None => return,
    };
    let args = loop_node_mknod_args(free_dev, major, minor);
    if let Err(e) = run_command_checked("mknod", &args).await {
        warn!("Could not create loop device node {}: {:#}", free_dev, e);
        return;
    }
    // Match udev's usual ownership (root:disk) so tools expecting disk-group
    // access behave the same as with udev-created nodes. Best-effort: the
    // disk group may be absent in minimal container images.
    if let Err(e) = run_command_checked("chown", &["root:disk", free_dev]).await {
        warn!("Could not chown {} to root:disk: {:#}", free_dev, e);
    }
}

/// Parse `losetup -j <img>` and return the backing loop device.
async fn find_loop_device_for(img_path: &str) -> anyhow::Result<String> {
    let out = run_command("losetup", &["-j", img_path])
        .await
        .context("Failed to run `losetup -j`")?;
    parse_losetup_j(&out, img_path)
}

fn parse_losetup_j(out: &str, img_path: &str) -> anyhow::Result<String> {
    // Expected: "/dev/loop0: [2049]:12345 (/var/lib/ws-ckpt/btrfs-data.img)"
    let line = out
        .lines()
        .next()
        .filter(|s| !s.trim().is_empty())
        .with_context(|| format!("No loop device currently backs image {}", img_path))?;
    let device = line
        .split(':')
        .next()
        .with_context(|| format!("Cannot parse losetup output: {}", line))?;
    Ok(device.trim().to_string())
}

/// Parse `Available` column (index 3) from `df -B1` output.
fn parse_df_available(output: &str) -> anyhow::Result<u64> {
    let line = output
        .lines()
        .nth(1)
        .context("df output has no data line")?;
    let avail_str = line
        .split_whitespace()
        .nth(3)
        .context("df output missing available column")?;
    avail_str
        .parse::<u64>()
        .context("Failed to parse available size from df output")
}

/// Parse `1B-blocks` (total) column (index 1) from `df -B1` output.
fn parse_df_total(output: &str) -> anyhow::Result<u64> {
    let line = output
        .lines()
        .nth(1)
        .context("df output has no data line")?;
    let total_str = line
        .split_whitespace()
        .nth(1)
        .context("df output missing total column")?;
    total_str
        .parse::<u64>()
        .context("Failed to parse total size from df output")
}

#[cfg(test)]
mod tests {
    use super::{
        compute_target_size, derive_img_dir, handle_reconcile_outcome, loop_node_mknod_args,
        normalize_free_loop_dev, parse_df_available, parse_df_total, parse_losetup_j,
        parse_sysfs_dev_numbers, reconcile_img_size, shrink_and_remount, btrfs_common,
        BtrfsLoopBackend, ReconcileError, ShrinkOps,
    };
    use ws_ckpt_common::backend::StorageBackend;
    use ws_ckpt_common::{DaemonConfig, SNAPSHOTS_DIR};

    async fn assert_waits_for_detached_diff_cleanup<F, T>(
        tmp_dir: &std::path::Path,
        sentinel: &std::path::Path,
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
        let live = tmp.path().join(ws_id);
        std::fs::create_dir(&live).unwrap();
        std::fs::write(live.join("sentinel"), b"live").unwrap();
        let backend = BtrfsLoopBackend::new(tmp.path().to_path_buf(), tmp.path().join("img"));
        let tmp_dir = btrfs_common::workspace_diff_tmp_dir(&backend.mount_path, ws_id);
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
        let live = tmp.path().join("ws");
        std::fs::create_dir(&live).unwrap();
        std::fs::write(live.join("sentinel"), b"live").unwrap();
        let backend = BtrfsLoopBackend::new(tmp.path().to_path_buf(), tmp.path().join("img"));
        let tmp_dir = btrfs_common::workspace_diff_tmp_dir(&backend.mount_path, "ws");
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

    /// Unsafe snapshot ids are refused before any path is constructed: the
    /// legacy IPC path forwards ids without upstream validation, and
    /// `Path::join` normalizes `./` components away, so the backend must
    /// check the shape of the id itself.
    #[tokio::test]
    async fn create_snapshot_rejects_unsafe_ids() {
        use ws_ckpt_common::backend::StorageBackend;
        let tmp = tempfile::tempdir().unwrap();
        let backend = BtrfsLoopBackend::new(tmp.path().to_path_buf(), tmp.path().join("img"));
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

    const GB: u64 = 1024 * 1024 * 1024;

    #[tokio::test]
    async fn recovery_scans_loop_mount_path() {
        let tmp = tempfile::tempdir().unwrap();
        let mount_path = tmp.path().join("mount");
        tokio::fs::create_dir_all(&mount_path).await.unwrap();
        let candidate = mount_path.join("ws-abc123.rollback-tmp");
        tokio::fs::write(&candidate, b"foreign").await.unwrap();
        tokio::fs::create_dir_all(mount_path.join(SNAPSHOTS_DIR).join("ws-abc123"))
            .await
            .unwrap();
        let backend = BtrfsLoopBackend::new(mount_path, tmp.path().join("image"));

        let error = backend.recover_interrupted_rollbacks().await.unwrap_err();

        assert!(format!("{error:#}").contains("ambiguous interrupted rollback"));
        assert!(candidate.exists(), "unsafe candidate must be preserved");
    }

    #[test]
    fn parses_available_column_from_df_b1() {
        let out = "Filesystem     1B-blocks        Used   Available Use% Mounted on\n\
                   /dev/sda1    107374182400 32212254720 75161927680  30% /data\n";
        assert_eq!(parse_df_available(out).unwrap(), 75_161_927_680u64);
    }

    #[test]
    fn returns_err_on_missing_data_line() {
        let out = "Filesystem 1B-blocks Used Available Use% Mounted on\n";
        assert!(parse_df_available(out).is_err());
    }

    #[test]
    fn returns_err_on_non_numeric_available() {
        let out = "Filesystem 1B-blocks Used Available Use% Mounted on\n\
                   /dev/sda1 100 10 NaN 10% /data\n";
        assert!(parse_df_available(out).is_err());
    }

    #[test]
    fn parses_loop_device_from_losetup_j() {
        let out = "/dev/loop0: [2049]:12345 (/var/lib/ws-ckpt/btrfs-data.img)\n";
        assert_eq!(
            parse_losetup_j(out, "/var/lib/ws-ckpt/btrfs-data.img").unwrap(),
            "/dev/loop0"
        );
    }

    #[test]
    fn parse_losetup_j_returns_err_on_empty() {
        assert!(parse_losetup_j("", "/var/lib/ws-ckpt/btrfs-data.img").is_err());
        assert!(parse_losetup_j("\n", "/var/lib/ws-ckpt/btrfs-data.img").is_err());
    }

    #[test]
    fn parses_total_column_from_df_b1() {
        let out = "Filesystem     1B-blocks        Used   Available Use% Mounted on\n\
                   /dev/sda1    107374182400 32212254720 75161927680  30% /data\n";
        assert_eq!(parse_df_total(out).unwrap(), 107_374_182_400u64);
    }

    #[test]
    fn compute_target_picks_size_cap_when_smaller() {
        let got = compute_target_size(30, 50.0, 100 * GB);
        assert_eq!(got, 30 * GB);
    }

    #[test]
    fn compute_target_picks_percent_cap_when_smaller() {
        let got = compute_target_size(30, 50.0, 40 * GB);
        assert_eq!(got, 20 * GB);
    }

    #[test]
    fn compute_target_handles_equal_caps() {
        let got = compute_target_size(30, 50.0, 60 * GB);
        assert_eq!(got, 30 * GB);
    }

    #[test]
    fn compute_target_saturates_on_huge_img_size() {
        let got = compute_target_size(u64::MAX / GB, 50.0, 100 * GB);
        assert_eq!(got, 50 * GB);
    }

    #[tokio::test]
    async fn unresolved_zombies_preserve_expanded_image() {
        let dir = tempdir().unwrap();
        let image = dir.path().join("data.img");
        let file = std::fs::File::create(&image).unwrap();
        file.set_len(2 * GB).unwrap();
        let config = DaemonConfig {
            img_size: 1,
            img_max_percent: 100.0,
            ..DaemonConfig::default()
        };

        reconcile_img_size(
            image.to_str().unwrap(),
            "/not-a-btrfs-mount",
            &config,
            crate::backends::btrfs_common::ZombieSweepOutcome::Unresolved,
        )
        .await
        .unwrap();

        assert_eq!(std::fs::metadata(image).unwrap().len(), 2 * GB);
    }

    #[test]
    fn derive_img_dir_returns_parent_for_absolute_path() {
        assert_eq!(
            derive_img_dir("/var/lib/ws-ckpt/btrfs-data.img").unwrap(),
            "/var/lib/ws-ckpt"
        );
    }

    #[test]
    fn derive_img_dir_rejects_bare_filename() {
        assert!(derive_img_dir("data.img").is_err());
    }

    #[test]
    fn derive_img_dir_rejects_root_and_empty() {
        assert!(derive_img_dir("/").is_err());
        assert!(derive_img_dir("").is_err());
    }

    use super::{cross_fs_migrate, decide_effective_img_path, migrate_legacy_img};
    use std::path::PathBuf;
    use tempfile::tempdir;

    /// On the same filesystem, `migrate_legacy_img` should take the fast path
    /// (`rename`) and leave the legacy file gone, the target file populated.
    #[tokio::test]
    async fn migrate_legacy_img_same_fs_renames_atomically() {
        let dir = tempdir().unwrap();
        let legacy = dir.path().join("legacy.img");
        let target = dir.path().join("nested/target.img");
        tokio::fs::write(&legacy, b"hello-world-data")
            .await
            .unwrap();

        migrate_legacy_img(&legacy, &target).await.unwrap();

        assert!(!legacy.exists(), "legacy must be gone after migration");
        let got = tokio::fs::read(&target).await.unwrap();
        assert_eq!(got, b"hello-world-data");
        // No tmp file should leak.
        let mut tmp = target.as_os_str().to_owned();
        tmp.push(".migrate-tmp");
        assert!(!PathBuf::from(tmp).exists());
    }

    /// Direct-call test for the cross-fs path: copies, atomically publishes,
    /// unlinks legacy, and leaves no tmp behind.
    #[tokio::test]
    async fn cross_fs_migrate_publishes_and_cleans_up() {
        let dir = tempdir().unwrap();
        let legacy = dir.path().join("legacy.img");
        let target = dir.path().join("target.img");
        tokio::fs::write(&legacy, b"payload-bytes").await.unwrap();

        cross_fs_migrate(&legacy, &target).await.unwrap();

        assert!(!legacy.exists());
        let got = tokio::fs::read(&target).await.unwrap();
        assert_eq!(got, b"payload-bytes");
        let mut tmp = target.as_os_str().to_owned();
        tmp.push(".migrate-tmp");
        assert!(!PathBuf::from(tmp).exists());
    }

    /// A leftover tmp from a previously interrupted attempt must not block a
    /// fresh migration — `cross_fs_migrate` overwrites it.
    #[tokio::test]
    async fn cross_fs_migrate_clobbers_stale_tmp() {
        let dir = tempdir().unwrap();
        let legacy = dir.path().join("legacy.img");
        let target = dir.path().join("target.img");
        let mut tmp_os = target.as_os_str().to_owned();
        tmp_os.push(".migrate-tmp");
        let stale_tmp = PathBuf::from(tmp_os);

        tokio::fs::write(&legacy, b"new-data").await.unwrap();
        tokio::fs::write(&stale_tmp, b"stale-junk").await.unwrap();

        cross_fs_migrate(&legacy, &target).await.unwrap();

        assert_eq!(tokio::fs::read(&target).await.unwrap(), b"new-data");
        assert!(!legacy.exists());
        assert!(!stale_tmp.exists());
    }

    /// Both files exist (e.g. operator copied target back manually): use target
    /// and leave legacy in place untouched.
    #[tokio::test]
    async fn decide_prefers_target_when_both_exist() {
        let dir = tempdir().unwrap();
        let mount = dir.path().join("mnt-not-exist"); // unmounted
        let target = dir.path().join("target.img");
        let legacy = dir.path().join("legacy.img");
        tokio::fs::write(&target, b"t").await.unwrap();
        tokio::fs::write(&legacy, b"l").await.unwrap();

        let got = decide_effective_img_path(&mount, &target, &legacy)
            .await
            .unwrap();
        assert_eq!(got, target);
        assert!(
            legacy.exists(),
            "legacy must be left in place for manual cleanup"
        );
    }

    /// Cold path with only legacy: triggers migration; on a same-fs tempdir the
    /// migration succeeds, daemon ends up using the canonical target path.
    #[tokio::test]
    async fn decide_migrates_when_only_legacy_exists() {
        let dir = tempdir().unwrap();
        let mount = dir.path().join("mnt-not-exist");
        let target = dir.path().join("nested/target.img");
        let legacy = dir.path().join("legacy.img");
        tokio::fs::write(&legacy, b"old-data").await.unwrap();

        let got = decide_effective_img_path(&mount, &target, &legacy)
            .await
            .unwrap();
        assert_eq!(got, target);
        assert!(target.exists());
        assert!(!legacy.exists());
    }

    /// Cold path with neither file present: daemon proceeds as fresh install
    /// — return target so bootstrap can `create_sparse_image`.
    #[tokio::test]
    async fn decide_falls_through_to_target_on_fresh_install() {
        let dir = tempdir().unwrap();
        let mount = dir.path().join("mnt-not-exist");
        let target = dir.path().join("target.img");
        let legacy = dir.path().join("legacy.img");

        let got = decide_effective_img_path(&mount, &target, &legacy)
            .await
            .unwrap();
        assert_eq!(got, target);
    }

    /// Reports size; degrades `last_loop_device` to `None` when losetup is
    /// unavailable or no loop backs the file (e.g. unit tests on macOS).
    #[tokio::test]
    async fn loop_img_state_reports_size_and_tolerates_missing_losetup() {
        use ws_ckpt_common::backend::StorageBackend;

        let dir = tempdir().unwrap();
        let img = dir.path().join("data.img");
        let payload = vec![0u8; 4096];
        tokio::fs::write(&img, &payload).await.unwrap();

        let backend = super::BtrfsLoopBackend::new(dir.path().join("mnt"), img.clone());
        let st = backend.loop_img_state().await.expect("Some(state)");
        assert_eq!(st.img_path, img);
        assert_eq!(st.img_size_bytes, payload.len() as u64);
        assert!(st.last_loop_device.is_none());
    }

    /// Missing img → `None` (not yet bootstrapped).
    #[tokio::test]
    async fn loop_img_state_none_when_img_missing() {
        use ws_ckpt_common::backend::StorageBackend;

        let dir = tempdir().unwrap();
        let img = dir.path().join("never-created.img");
        let backend = super::BtrfsLoopBackend::new(dir.path().join("mnt"), img.clone());
        assert!(backend.loop_img_state().await.is_none());
    }

    #[test]
    fn normalize_free_loop_dev_accepts_plain_name() {
        assert_eq!(normalize_free_loop_dev("/dev/loop8"), Some("/dev/loop8"));
        assert_eq!(normalize_free_loop_dev("/dev/loop8\n"), Some("/dev/loop8"));
    }

    #[test]
    fn normalize_free_loop_dev_strips_lost_suffix() {
        // util-linux >= 2.40 appends " (lost)" when the node is missing.
        assert_eq!(
            normalize_free_loop_dev("/dev/loop8 (lost)"),
            Some("/dev/loop8")
        );
    }

    #[test]
    fn normalize_free_loop_dev_rejects_malformed_output() {
        for raw in [
            "",
            "   ",
            "garbage",
            "/dev/sda",
            "/dev/loop",
            "/dev/loop1p1",
        ] {
            assert_eq!(normalize_free_loop_dev(raw), None, "input: {raw:?}");
        }
    }

    #[test]
    fn parse_sysfs_dev_numbers_plain_and_shifted_minor() {
        assert_eq!(parse_sysfs_dev_numbers("7:8"), Some(("7", "8")));
        // max_part > 0 shifts the disk minor: loop1 can be 7:128, not 7:1.
        assert_eq!(parse_sysfs_dev_numbers(" 7:128 \n"), Some(("7", "128")));
    }

    #[test]
    fn parse_sysfs_dev_numbers_rejects_malformed_input() {
        for raw in ["", "7", "7:", ":8", "a:b", "7:8x"] {
            assert_eq!(parse_sysfs_dev_numbers(raw), None, "input: {raw:?}");
        }
    }

    #[test]
    fn loop_node_mknod_args_keep_restrictive_mode() {
        assert_eq!(
            loop_node_mknod_args("/dev/loop8", "7", "128"),
            ["-m", "0660", "/dev/loop8", "b", "7", "128"]
        );
    }

    #[derive(Clone, Copy, Debug, PartialEq, Eq)]
    enum ShrinkFailStep {
        None,
        ResizeFs,
        FindLoop,
        Umount,
        DetachLoop,
        TruncateImg,
        AttachLoop,
        Mount,
    }

    struct MockShrinkOps {
        fail_at: ShrinkFailStep,
        calls: std::sync::Mutex<Vec<String>>,
    }

    impl MockShrinkOps {
        fn new(fail_at: ShrinkFailStep) -> Self {
            Self {
                fail_at,
                calls: std::sync::Mutex::new(Vec::new()),
            }
        }

        fn record(&self, entry: impl Into<String>) {
            self.calls.lock().unwrap().push(entry.into());
        }

        fn recorded_calls(&self) -> Vec<String> {
            self.calls.lock().unwrap().clone()
        }
    }

    #[async_trait::async_trait]
    impl ShrinkOps for MockShrinkOps {
        async fn resize_fs(&self, _mount_path: &str, _target: u64) -> anyhow::Result<()> {
            self.record("resize_fs");
            if self.fail_at == ShrinkFailStep::ResizeFs {
                anyhow::bail!("simulated resize failure");
            }
            Ok(())
        }

        async fn find_loop(&self, _img_path: &str) -> anyhow::Result<String> {
            self.record("find_loop");
            if self.fail_at == ShrinkFailStep::FindLoop {
                anyhow::bail!("simulated find_loop failure");
            }
            Ok("/dev/loop0".to_string())
        }

        async fn umount(&self, _mount_path: &str) -> anyhow::Result<()> {
            self.record("umount");
            if self.fail_at == ShrinkFailStep::Umount {
                anyhow::bail!("simulated umount busy");
            }
            Ok(())
        }

        async fn detach_loop(&self, loop_device: &str) -> anyhow::Result<()> {
            self.record(format!("detach_loop:{loop_device}"));
            if self.fail_at == ShrinkFailStep::DetachLoop {
                anyhow::bail!("simulated losetup -d failure");
            }
            Ok(())
        }

        async fn truncate_img(&self, _img_path: &str, _target: u64) -> anyhow::Result<()> {
            self.record("truncate_img");
            if self.fail_at == ShrinkFailStep::TruncateImg {
                anyhow::bail!("simulated truncate failure");
            }
            Ok(())
        }

        async fn attach_loop(&self, _img_path: &str) -> anyhow::Result<String> {
            self.record("attach_loop");
            if self.fail_at == ShrinkFailStep::AttachLoop {
                anyhow::bail!("simulated attach_loop failure");
            }
            Ok("/dev/loop9".to_string())
        }

        async fn mount(&self, loop_device: &str, _mount_path: &str) -> anyhow::Result<()> {
            self.record(format!("mount:{loop_device}"));
            if self.fail_at == ShrinkFailStep::Mount {
                anyhow::bail!("simulated mount failure");
            }
            Ok(())
        }
    }

    #[tokio::test]
    async fn shrink_and_remount_pre_umount_failures_keep_mount_intact() {
        for (step, expected_ctx) in [
            (
                ShrinkFailStep::ResizeFs,
                "Failed to shrink btrfs filesystem",
            ),
            (ShrinkFailStep::FindLoop, "Failed to locate loop device"),
            (ShrinkFailStep::Umount, "Failed to unmount for image shrink"),
        ] {
            let ops = MockShrinkOps::new(step);
            let err = shrink_and_remount(&ops, "/var/lib/ws-ckpt/data.img", "/mnt/ws", GB)
                .await
                .expect_err("pre-umount failure must return Err");
            match err {
                ReconcileError::MountIntact(e) => {
                    assert!(
                        format!("{e:#}").contains(expected_ctx),
                        "{step:?}: unexpected error {e:#}"
                    );
                }
                ReconcileError::Unmounted(e) => {
                    panic!("{step:?} failed before umount completed, expected MountIntact, got Unmounted({e:#})");
                }
            }
            let calls = ops.recorded_calls();
            assert!(
                !calls.iter().any(|c| c.starts_with("detach_loop")),
                "{step:?} must not proceed past umount: {calls:?}"
            );
        }
    }

    #[tokio::test]
    async fn shrink_and_remount_post_umount_failures_report_unmounted() {
        for (step, expected_ctx) in [
            (ShrinkFailStep::DetachLoop, "Failed to detach loop device"),
            (ShrinkFailStep::TruncateImg, "Failed to truncate image file"),
            (ShrinkFailStep::AttachLoop, "Failed to reattach loop device"),
            (
                ShrinkFailStep::Mount,
                "Failed to remount after image shrink",
            ),
        ] {
            let ops = MockShrinkOps::new(step);
            let err = shrink_and_remount(&ops, "/var/lib/ws-ckpt/data.img", "/mnt/ws", GB)
                .await
                .expect_err("post-umount failure must return Err");
            match err {
                ReconcileError::Unmounted(e) => {
                    assert!(
                        format!("{e:#}").contains(expected_ctx),
                        "{step:?}: unexpected error {e:#}"
                    );
                }
                ReconcileError::MountIntact(e) => {
                    panic!(
                        "{step:?} failed after umount, expected Unmounted, got MountIntact({e:#})"
                    );
                }
            }
            if step == ShrinkFailStep::Mount {
                let calls = ops.recorded_calls();
                assert!(
                    calls.iter().any(|c| c == "detach_loop:/dev/loop9"),
                    "remount failure should detach newly attached loop: {calls:?}"
                );
            }
        }
    }

    #[tokio::test]
    async fn shrink_and_remount_success_executes_expected_order() {
        let ops = MockShrinkOps::new(ShrinkFailStep::None);
        shrink_and_remount(&ops, "/var/lib/ws-ckpt/data.img", "/mnt/ws", GB)
            .await
            .expect("full shrink sequence should succeed");
        assert_eq!(
            ops.recorded_calls(),
            vec![
                "resize_fs",
                "find_loop",
                "umount",
                "detach_loop:/dev/loop0",
                "truncate_img",
                "attach_loop",
                "mount:/dev/loop9",
            ]
        );
    }

    #[tokio::test]
    async fn handle_reconcile_outcome_warns_and_continues_for_pre_umount_error_while_mounted() {
        let mount_checked = std::sync::atomic::AtomicBool::new(false);
        handle_reconcile_outcome(Ok(()), "/mnt/ws", || async {
            mount_checked.store(true, std::sync::atomic::Ordering::SeqCst);
            Ok(false)
        })
        .await
        .expect("Ok outcome must succeed without querying mount");
        assert!(!mount_checked.load(std::sync::atomic::Ordering::SeqCst));

        let pre_umount_err = Err(ReconcileError::MountIntact(anyhow::anyhow!(
            "Failed to shrink btrfs filesystem"
        )));
        handle_reconcile_outcome(pre_umount_err, "/mnt/ws", || async { Ok(true) })
            .await
            .expect("pre-umount failure with intact mount should warn and continue");
    }

    #[tokio::test]
    async fn handle_reconcile_outcome_fails_closed_for_post_umount_error() {
        // Even if check_mounted would return Ok(true) (e.g. an underlying
        // stacked mount became exposed after umount), Unmounted must still fail
        // closed without trusting check_mounted.
        let probe_called = std::sync::atomic::AtomicBool::new(false);
        let outcome = Err(ReconcileError::Unmounted(anyhow::anyhow!(
            "Failed to remount after image shrink"
        )));
        let err = handle_reconcile_outcome(outcome, "/mnt/ws", || async {
            probe_called.store(true, std::sync::atomic::Ordering::SeqCst);
            Ok(true)
        })
        .await
        .expect_err("post-umount reconcile failure must fail closed");

        assert!(
            !probe_called.load(std::sync::atomic::Ordering::SeqCst),
            "Unmounted errors must fail closed unconditionally"
        );
        let chain = format!("{err:#}");
        assert!(chain.contains("after unmounting"), "{chain}");
        assert!(
            chain.contains("Failed to remount after image shrink"),
            "{chain}"
        );
    }

    #[tokio::test]
    async fn handle_reconcile_outcome_fails_closed_when_mount_lost_or_unverifiable() {
        let err = handle_reconcile_outcome(
            Err(ReconcileError::MountIntact(anyhow::anyhow!(
                "Failed to unmount for image shrink"
            ))),
            "/mnt/ws",
            || async { Ok(false) },
        )
        .await
        .expect_err("missing mount after reconcile failure must fail closed");
        assert!(format!("{err:#}").contains("is no longer mounted"));

        let err = handle_reconcile_outcome(
            Err(ReconcileError::MountIntact(anyhow::anyhow!(
                "Failed to unmount for image shrink"
            ))),
            "/mnt/ws",
            || async { Err(anyhow::anyhow!("cannot read /proc/mounts")) },
        )
        .await
        .expect_err("unverifiable mount state after reconcile failure must fail closed");
        let chain = format!("{err:#}");
        assert!(chain.contains("could not be verified"), "{chain}");
        assert!(chain.contains("cannot read /proc/mounts"), "{chain}");
    }

    #[tokio::test]
    async fn reconcile_img_size_pre_umount_failure_is_mount_intact() {
        let dir = tempdir().unwrap();
        let missing = dir.path().join("does-not-exist.img");
        let config = DaemonConfig::default();

        let err = reconcile_img_size(
            missing.to_str().unwrap(),
            "/not-a-btrfs-mount",
            &config,
            crate::backends::btrfs_common::ZombieSweepOutcome::Clear,
        )
        .await
        .expect_err("missing image should fail reconcile");

        assert!(
            matches!(err, ReconcileError::MountIntact(_)),
            "pre-umount stat failure should be MountIntact, got {err:?}"
        );
    }
}
