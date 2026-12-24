use async_trait::async_trait;
use serde::{Deserialize, Serialize};
use std::path::PathBuf;

/// Backend type enum
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum BackendType {
    BtrfsLoop, // btrfs on a loop device (current implementation)
    BtrfsBase, // native btrfs partition / subvolume
}

impl std::fmt::Display for BackendType {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            BackendType::BtrfsLoop => write!(f, "btrfs-loop"),
            BackendType::BtrfsBase => write!(f, "btrfs-base"),
        }
    }
}

/// Cleanup result
#[derive(Debug, Default, Serialize, Deserialize)]
pub struct CleanupResult {
    pub removed: Vec<String>, // IDs of snapshots that were cleaned up
    pub kept: usize,          // number of snapshots retained
}

/// Per-snapshot outcome of a batched [`StorageBackend::cleanup_snapshots`].
///
/// The batch shape matters on a nearly-full btrfs backend: the guarded
/// delete path waits on the kernel cleaner, and paying that bounded wait
/// PER snapshot would serialize into minutes-long stalls (#3053). Backends
/// therefore delete the whole batch with ONE cleaner wait and report what
/// happened to each requested id.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum SnapshotDeleteOutcome {
    /// Subvolume deleted from the namespace. Space reclaim is best-effort:
    /// a cleaner that could not drain in time is logged by the backend as a
    /// zombie WARN with recovery guidance, but the delete itself succeeded.
    Removed,
    /// Nothing to delete — the path was already gone before the attempt.
    /// Callers treat this as an index/no-op mismatch, not a failure.
    NotFound,
    /// Delete attempted and failed; the string carries the backend error.
    Failed(String),
}

/// Deterministic diff failures that callers must distinguish from backend unavailability.
#[derive(Debug, thiserror::Error)]
pub enum DiffError {
    /// A path cannot be represented without losing filename bytes.
    #[error("{operation} {field} cannot be represented as UTF-8: {token:?}")]
    UnsupportedWorkspacePath {
        /// Dump operation containing the path.
        operation: &'static str,
        /// Path slot within the operation, such as source or destination.
        field: &'static str,
        /// Original escaped token, preserved for diagnosis without lossy decoding.
        token: String,
    },
}

/// A backend refused to create a subvolume before any side effect (#7234).
///
/// Guarded callers downcast to this to report a known-no-effect rejection
/// instead of an uncertain backend failure.
#[derive(Debug, thiserror::Error)]
#[error("{0}")]
pub struct CreateAdmissionRefused(pub String);

/// Typed authorization/identity error raised when a backend init target fails
/// peer-UID, symlink, canonical-path, or inode verification.
#[derive(Debug, thiserror::Error)]
#[error("{0}")]
pub struct InitPermissionDenied(pub String);

/// GC result (generation cleanup)
#[derive(Debug, Default, Serialize, Deserialize)]
pub struct GcResult {
    pub generations_removed: usize,
}

/// Environment check status
#[derive(Debug, Serialize, Deserialize)]
pub struct EnvironmentStatus {
    pub backend: BackendType,
    pub healthy: bool,
    pub details: Vec<String>, // descriptions of individual check items
}

/// Verified target directory identity carried from pre-dispatch peer-UID
/// authorization into [`StorageBackend::init_workspace_verified`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VerifiedInitTarget {
    pub peer_uid: u32,
    pub canonical_path: std::path::PathBuf,
    pub target_dev: u64,
    pub target_ino: u64,
    pub parent_dev: Option<u64>,
    pub parent_ino: Option<u64>,
}

/// StorageBackend trait — every storage backend must implement this
///
/// The orchestration layer (dispatcher/workspace_mgr/snapshot_mgr) invokes storage
/// operations through this trait. WS ID generation, index.json management, and
/// daemon state registration live in the orchestration layer, not in the trait.
#[async_trait]
pub trait StorageBackend: Send + Sync {
    /// Return the backend type identifier
    fn backend_type(&self) -> BackendType;

    /// Return the backend data root (parent of workspace subvolumes and snapshots)
    fn data_root(&self) -> &std::path::Path;

    /// Return the snapshot storage root
    fn snapshots_root(&self) -> &std::path::Path;

    /// Return a stable snapshot identity that changes when a name is reused.
    /// A backend without this guarantee cannot establish fork provenance.
    fn snapshot_uuid(&self, _ws_id: &str, _snapshot_id: &str) -> anyhow::Result<[u8; 16]> {
        anyhow::bail!("storage backend does not support snapshot identity")
    }

    /// Return the kernel-backed identity of the current writable workspace generation.
    ///
    /// Backends must override this only when they can bind the identity to the live
    /// storage object. The default fails closed so test and future backends cannot
    /// accidentally substitute a logical or path-derived token.
    async fn live_generation(
        &self,
        _ws_id: &str,
    ) -> anyhow::Result<crate::WorkspaceGenerationTokenV2> {
        anyhow::bail!("storage backend does not support secure live-generation identity")
    }

    /// Initialize a workspace
    /// - ws_id is generated by the orchestration layer (`ws-{SHA256(path)[:6]}`)
    /// - btrfs-base: scenario A mv + subvol + symlink / scenario B rsync + subvol + symlink
    /// - btrfs-loop: rsync + create img + mkfs + losetup + mount + subvol + symlink
    async fn init_workspace(
        &self,
        original_path: &str,
        ws_id: &str,
    ) -> anyhow::Result<crate::WorkspaceInfo>;

    /// Initialize a workspace while enforcing a pre-verified target identity
    /// (`peer_uid`, `(dev, ino)`, and parent `(dev, ino)`) across the backend's
    /// path resolution, rename, and migration boundary.
    async fn init_workspace_verified(
        &self,
        original_path: &str,
        ws_id: &str,
        _verified: Option<&VerifiedInitTarget>,
    ) -> anyhow::Result<crate::WorkspaceInfo> {
        self.init_workspace(original_path, ws_id).await
    }

    /// Create a snapshot
    /// - btrfs: btrfs subvolume snapshot -r
    async fn create_snapshot(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<()>;

    /// Roll back to a specific snapshot
    /// - all btrfs backends: create a writable subvolume + atomic symlink swap (ln -s + mv -T)
    async fn rollback(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<PathBuf>;

    /// Delete a snapshot subvolume
    async fn delete_snapshot(&self, ws_id: &str, snapshot_id: &str) -> anyhow::Result<()>;

    /// Recover the workspace back to a plain directory (undo init)
    /// - btrfs-base: rsync restore + remove symlink + delete subvolume (no umount loop)
    /// - btrfs-loop: rsync restore + remove symlink + delete subvolume + umount + losetup -d + remove img
    ///
    /// Returns the internal diff-temp paths that could not be deleted during
    /// recovery (empty when fully cleaned) so callers can surface them as a
    /// warning; the entries themselves are already logged and stay for the
    /// next bootstrap or diff to retry.
    async fn recover_workspace(
        &self,
        ws_id: &str,
        original_path: &str,
    ) -> anyhow::Result<Vec<String>>;

    /// Compute diff between two snapshots, or between a snapshot and the live workspace.
    /// Returns [`DiffError::UnsupportedWorkspacePath`] when a diff path cannot be
    /// represented as UTF-8; retrying without correcting the path cannot succeed.
    async fn diff(
        &self,
        ws_id: &str,
        from: &str,
        to: Option<&str>,
    ) -> anyhow::Result<Vec<crate::DiffEntry>>;

    /// Delete a batch of snapshots, reporting one outcome per requested id.
    ///
    /// Backends SHOULD treat the slice as a single batch: on a nearly-full
    /// btrfs backend the whole batch shares ONE bounded kernel-cleaner wait
    /// instead of paying it per snapshot (#3053). Per-item delete failures
    /// are reported as [`SnapshotDeleteOutcome::Failed`] entries — reserve
    /// the outer `Err` for catastrophic whole-batch failures so partial
    /// success survives (callers roll back index detaches per item).
    async fn cleanup_snapshots(
        &self,
        ws_id: &str,
        snapshot_ids: &[String],
    ) -> anyhow::Result<Vec<(String, SnapshotDeleteOutcome)>>;

    /// Fork an independent workspace from a snapshot (reserved)
    async fn fork(&self, ws_id: &str, snapshot_id: &str, new_ws_id: &str) -> anyhow::Result<()>;

    /// Clean up old generations (reserved)
    async fn gc_generations(&self, ws_id: &str) -> anyhow::Result<GcResult>;

    /// Environment check
    async fn check_environment(&self) -> anyhow::Result<EnvironmentStatus>;

    /// Get filesystem usage (total, used) in bytes
    async fn get_usage(&self) -> anyhow::Result<(u64, u64)>;

    /// IDs of subvolumes that were deleted but not yet reclaimed by the
    /// btrfs cleaner ("zombie" subvolumes). They keep pinning backend space
    /// until drained — under ENOSPC the cleaner stalls and even daemon
    /// restarts do not free them, because the mount is reused by design
    /// (#2809, #3053). Backends without this failure mode return empty.
    async fn deleted_subvolume_ids(&self) -> anyhow::Result<Vec<u64>> {
        Ok(Vec::new())
    }

    /// Prepare the backend for workspace operations.
    async fn bootstrap(&self, _config: &crate::DaemonConfig) -> anyhow::Result<()> {
        Ok(())
    }

    /// Optional hook: BtrfsLoop reports its on-disk image state for state.json.
    async fn loop_img_state(&self) -> Option<crate::persist::LoopImgState> {
        None
    }
}
