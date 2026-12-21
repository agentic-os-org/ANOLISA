//! Daemon status persistence module
//!
//! Define the disk persistence format `DaemonStateFile`
//! and the atomic loading/saving functions.
//! Persistent location: `/var/lib/ws-ckpt/state.json` (managed by systemd StateDirectory).

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use anyhow::{Context, Result};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

use crate::backend::BackendType;
use crate::STATE_FILE;

/// Schema version number, used for future compatible upgrade
pub const DAEMON_STATE_VERSION: u32 = 1;

/// Disk persistence format, written to state_dir/state.json
#[derive(Serialize, Deserialize, Debug, Clone)]
#[non_exhaustive]
pub struct DaemonStateFile {
    /// Schema version number, used for future compatible upgrade
    pub version: u32,
    /// Backend identity information
    pub backend: BackendIdentity,
    /// Backend working paths
    pub paths: BackendPaths,
    /// Registered workspace list (does not contain snapshot details)
    pub workspaces: Vec<WorkspaceEntry>,
}

impl DaemonStateFile {
    /// Construct a new DaemonStateFile.
    ///
    /// Because the struct is `#[non_exhaustive]`, external crates cannot use
    /// struct-literal syntax to build it. This constructor is the only
    /// stable way to create instances from outside this crate and keeps
    /// future field additions backward compatible.
    pub fn new(
        version: u32,
        backend: BackendIdentity,
        paths: BackendPaths,
        workspaces: Vec<WorkspaceEntry>,
    ) -> Self {
        Self {
            version,
            backend,
            paths,
            workspaces,
        }
    }
}

/// Backend identity
#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct BackendIdentity {
    /// Backend type (reusing existing BackendType enum)
    pub backend_type: BackendType,
    /// Selection method: "config-override" | "persisted" | "auto-detect"
    pub selection_method: String,
    /// Selection time
    pub selected_at: DateTime<Utc>,
}

/// Backend-specific paths and runtime state.
/// Each variant carries only the fields relevant to that backend type.
/// JSON format uses internally tagged enum: {"backend": "BtrfsLoop", "mount_path": "...", ...}
#[derive(Serialize, Deserialize, Debug, Clone)]
#[serde(tag = "backend")]
pub enum BackendPaths {
    /// BtrfsLoop: loop-mounted btrfs image
    BtrfsLoop {
        /// btrfs img mount point (= data_root for this backend)
        mount_path: PathBuf,
        /// backend data root directory
        data_root: PathBuf,
        /// snapshot subvolume parent directory
        snapshots_root: PathBuf,
        /// loop img state (populated after bootstrap; None during initial save)
        #[serde(default)]
        loop_img: Option<LoopImgState>,
    },
    /// BtrfsBase: native btrfs partition
    BtrfsBase {
        /// btrfs partition mount point
        mount_path: PathBuf,
        /// backend data root directory
        data_root: PathBuf,
        /// snapshot subvolume parent directory
        snapshots_root: PathBuf,
    },
    // Future: DmThin { pool_device: PathBuf, thin_id: u32, data_root: PathBuf, snapshots_root: PathBuf }
}

/// Img state for BtrfsLoop Mode
#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct LoopImgState {
    /// Image file path
    pub img_path: PathBuf,
    /// Last bootstrap actual size (bytes)
    pub img_size_bytes: u64,
    /// Last used loop device (for diagnostic purposes, re-assigned on each restart)
    pub last_loop_device: Option<String>,
}

/// Central workspace entry
#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct WorkspaceEntry {
    /// Workspace ID
    pub ws_id: String,
    /// User original path (symlink path)
    pub workspace_path: PathBuf,
    /// Registration time
    pub registered_at: DateTime<Utc>,
    /// Origin backend type, for detecting orphan workspaces after backend type change
    pub origin_backend: BackendType,
}

/// Load DaemonStateFile from state_dir/state.json.
///
/// - File does not exist: returns `Ok(None)`
/// - File exists but format error: returns `Err`
pub fn load_state(state_dir: &Path) -> Result<Option<DaemonStateFile>> {
    let path = state_dir.join(STATE_FILE);
    match fs::read_to_string(&path) {
        Ok(content) => {
            let state: DaemonStateFile = serde_json::from_str(&content)
                .with_context(|| format!("Failed to parse state file: {}", path.display()))?;
            Ok(Some(state))
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e).with_context(|| format!("Failed to read state file: {}", path.display())),
    }
}

/// Atomically write `bytes` to `<dir>/<name>` via tmp+fsync+rename+parent-
/// fsync. Optionally create the temp file with `mode` (Unix only).
///
/// Crash semantics: after Ok the target holds the new content — never a
/// half-written file. The parent-dir fsync is best-effort: it runs *after*
/// the rename already succeeded, so propagating its error would
/// leave the file durably on disk while memory rejects the update, causing
/// memory-vs-disk drift. We log it at `warn!` instead.
///
/// Writers use a unique temp name opened with exclusive creation, so concurrent
/// saves cannot unlink or reuse one another's temp files. Existing entries at
/// the legacy fixed temp name are left untouched.
/// Requested permissions are enforced after creation so umask cannot narrow them.
pub fn atomic_write(
    dir: &Path,
    name: &str,
    bytes: &[u8],
    #[cfg_attr(not(unix), allow(unused_variables))] mode: Option<u32>,
) -> Result<()> {
    let target = atomic_write_and_rename(dir, name, bytes, mode)?;

    // Best-effort: a fsync_dir failure doesn't roll back the rename, and
    // propagating it as Err would cause the memory-vs-disk drift described
    // in the docstring above.
    if let Err(e) = fsync_dir(dir) {
        tracing::warn!(
            "atomic_write: rename of {} succeeded but parent dir fsync failed: {:#} \
             (data is in the right place; durability across a crash is best-effort on this fs)",
            target.display(),
            e
        );
    }
    Ok(())
}

/// Atomically writes a file and requires both content and directory-entry durability.
///
/// Unlike [`atomic_write`], a parent-directory fsync failure is returned to the
/// caller. Because the rename precedes that fsync, the target may already contain
/// the new bytes when this function returns an error.
pub fn atomic_write_strict(dir: &Path, name: &str, bytes: &[u8], mode: Option<u32>) -> Result<()> {
    atomic_write_strict_with_dir_sync(dir, name, bytes, mode, fsync_dir)
}

fn atomic_write_strict_with_dir_sync<F>(
    dir: &Path,
    name: &str,
    bytes: &[u8],
    mode: Option<u32>,
    sync_dir: F,
) -> Result<()>
where
    F: FnOnce(&Path) -> Result<()>,
{
    atomic_write_and_rename(dir, name, bytes, mode)?;
    sync_dir(dir)
}

fn write_and_sync_tmp(
    mut file: fs::File,
    tmp: &Path,
    bytes: &[u8],
    #[cfg_attr(not(unix), allow(unused_variables))] mode: Option<u32>,
) -> Result<()> {
    #[cfg(unix)]
    if let Some(m) = mode {
        use std::os::unix::fs::PermissionsExt;
        file.set_permissions(fs::Permissions::from_mode(m))
            .with_context(|| format!("Failed to chmod temp file: {}", tmp.display()))?;
    }
    file.write_all(bytes)
        .with_context(|| format!("Failed to write temp file: {}", tmp.display()))?;
    file.sync_all()
        .with_context(|| format!("Failed to fsync temp file: {}", tmp.display()))?;
    Ok(())
}
fn atomic_write_and_rename(
    dir: &Path,
    name: &str,
    bytes: &[u8],
    mode: Option<u32>,
) -> Result<PathBuf> {
    atomic_write_and_rename_with(dir, name, bytes, mode, rename_temp_file)
}

fn rename_temp_file(src: &Path, dst: &Path) -> std::io::Result<()> {
    #[cfg(feature = "test-support")]
    if test_support::consume_rename_failure(dst) {
        return Err(std::io::Error::other("injected atomic rename failure"));
    }
    fs::rename(src, dst)
}

/// Test-only failure injection for callers in other workspace crates.
#[cfg(feature = "test-support")]
pub mod test_support {
    use std::collections::BTreeSet;
    use std::path::{Path, PathBuf};
    use std::sync::Mutex;

    static RENAME_FAILURE_TARGETS: Mutex<BTreeSet<PathBuf>> = Mutex::new(BTreeSet::new());

    /// Fail the next atomic rename whose destination exactly matches `target`.
    pub fn fail_next_atomic_rename(target: impl Into<PathBuf>) {
        RENAME_FAILURE_TARGETS
            .lock()
            .expect("atomic rename test hook lock poisoned")
            .insert(target.into());
    }

    pub(super) fn consume_rename_failure(target: &Path) -> bool {
        RENAME_FAILURE_TARGETS
            .lock()
            .expect("atomic rename test hook lock poisoned")
            .remove(target)
    }

    #[test]
    fn rename_failures_are_one_shot_per_path() {
        let first = Path::new("first/index.json");
        let second = Path::new("second/index.json");
        fail_next_atomic_rename(first);
        fail_next_atomic_rename(second);

        assert!(!consume_rename_failure(Path::new("other/index.json")));
        for target in [first, second] {
            assert!(consume_rename_failure(target));
            assert!(!consume_rename_failure(target));
        }
    }
}

fn atomic_write_and_rename_with<R>(
    dir: &Path,
    name: &str,
    bytes: &[u8],
    mode: Option<u32>,
    rename_fn: R,
) -> Result<PathBuf>
where
    R: FnOnce(&Path, &Path) -> std::io::Result<()>,
{
    fs::create_dir_all(dir)
        .with_context(|| format!("Failed to create directory: {}", dir.display()))?;

    let target = dir.join(name);
    static NEXT_TEMP: AtomicU64 = AtomicU64::new(0);
    let (tmp, file) = loop {
        let sequence = NEXT_TEMP.fetch_add(1, Ordering::Relaxed);
        // A short unique basename fits even when the destination reaches NAME_MAX.
        let candidate = dir.join(format!(".ws-ckpt.{}.{:}.tmp", std::process::id(), sequence));
        if candidate.file_name() == target.file_name() {
            continue;
        }
        let mut options = fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        if let Some(mode) = mode {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(mode);
        }
        match options.open(&candidate) {
            Ok(file) => break (candidate, file),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => {
                return Err(e)
                    .with_context(|| format!("Failed to create temp file in {}", dir.display()))
            }
        }
    };
    let mut temp = TempFileGuard(tmp.clone());
    write_and_sync_tmp(file, &tmp, bytes, mode)?;
    rename_fn(&tmp, &target).with_context(|| {
        format!(
            "Failed to atomically rename: {} -> {}",
            tmp.display(),
            target.display()
        )
    })?;
    temp.disarm();
    Ok(target)
}

struct TempFileGuard(PathBuf);

impl TempFileGuard {
    fn disarm(&mut self) {
        self.0.clear();
    }
}

impl Drop for TempFileGuard {
    fn drop(&mut self) {
        if !self.0.as_os_str().is_empty() {
            if let Err(error) = fs::remove_file(&self.0) {
                if error.kind() != std::io::ErrorKind::NotFound {
                    tracing::warn!(
                        "failed to remove own atomic-write temp {}: {error}",
                        self.0.display()
                    );
                }
            }
        }
    }
}

/// fsync a directory so a `rename` / `unlink` inside it is durable across a
/// crash. Surfaces the error so the caller can decide (best-effort).
pub fn fsync_dir(dir: &Path) -> Result<()> {
    let f = fs::File::open(dir)
        .with_context(|| format!("Failed to open directory {} for fsync", dir.display()))?;
    f.sync_all()
        .with_context(|| format!("Failed to sync_all on directory {}", dir.display()))?;
    Ok(())
}

/// Atomically write to state.json (write-tmp + fsync + rename + parent fsync).
pub fn save_state(state_dir: &Path, state: &DaemonStateFile) -> Result<()> {
    let content =
        serde_json::to_string_pretty(state).context("Failed to serialize DaemonStateFile")?;
    atomic_write(state_dir, STATE_FILE, content.as_bytes(), None)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backend::BackendType;

    /// Construct a complete test DaemonStateFile
    fn sample_state() -> DaemonStateFile {
        DaemonStateFile {
            version: DAEMON_STATE_VERSION,
            backend: BackendIdentity {
                backend_type: BackendType::BtrfsLoop,
                selection_method: "auto-detect".to_string(),
                selected_at: Utc::now(),
            },
            paths: BackendPaths::BtrfsLoop {
                mount_path: PathBuf::from("/mnt/btrfs-workspace"),
                data_root: PathBuf::from("/mnt/btrfs-workspace"),
                snapshots_root: PathBuf::from("/mnt/btrfs-workspace/snapshots"),
                loop_img: Some(LoopImgState {
                    img_path: PathBuf::from("/var/lib/ws-ckpt/btrfs-data.img"),
                    img_size_bytes: 30 * 1024 * 1024 * 1024,
                    last_loop_device: Some("/dev/loop0".to_string()),
                }),
            },
            workspaces: vec![WorkspaceEntry {
                ws_id: "ws-a3f2b1".to_string(),
                workspace_path: PathBuf::from("/home/user/project"),
                registered_at: Utc::now(),
                origin_backend: BackendType::BtrfsLoop,
            }],
        }
    }

    #[test]
    fn save_and_load_round_trip() {
        let dir = tempfile::tempdir().unwrap();
        let state = sample_state();
        save_state(dir.path(), &state).unwrap();
        let loaded = load_state(dir.path())
            .unwrap()
            .expect("Should be able to load state");
        assert_eq!(loaded.version, DAEMON_STATE_VERSION);
        assert_eq!(loaded.workspaces.len(), 1);
        assert_eq!(loaded.workspaces[0].ws_id, "ws-a3f2b1");
    }

    #[test]
    fn load_nonexistent_returns_none() {
        let dir = tempfile::tempdir().unwrap();
        let result = load_state(dir.path()).unwrap();
        assert!(result.is_none());
    }

    #[test]
    fn load_invalid_json_returns_err() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(STATE_FILE);
        fs::write(&path, "not valid json {{{").unwrap();
        let result = load_state(dir.path());
        assert!(result.is_err());
    }

    #[test]
    fn save_empty_workspaces_round_trip() {
        let dir = tempfile::tempdir().unwrap();
        let state = DaemonStateFile {
            version: DAEMON_STATE_VERSION,
            backend: BackendIdentity {
                backend_type: BackendType::BtrfsBase,
                selection_method: "config".to_string(),
                selected_at: Utc::now(),
            },
            paths: BackendPaths::BtrfsBase {
                mount_path: PathBuf::from("/mnt/btrfs"),
                data_root: PathBuf::from("/mnt/btrfs"),
                snapshots_root: PathBuf::from("/mnt/btrfs/snapshots"),
            },
            workspaces: vec![],
        };
        save_state(dir.path(), &state).unwrap();
        let loaded = load_state(dir.path())
            .unwrap()
            .expect("Should be able to load state");
        assert_eq!(loaded.version, DAEMON_STATE_VERSION);
        assert!(loaded.workspaces.is_empty());
        match &loaded.paths {
            BackendPaths::BtrfsBase { .. } => {} // OK, no loop_img field
            _ => panic!("Expected BtrfsBase variant"),
        }
    }

    #[test]
    fn overlapping_atomic_writes_keep_each_others_temp_files() {
        let dir = tempfile::tempdir().unwrap();
        atomic_write_and_rename_with(dir.path(), "concurrent.json", b"first", None, |src, dst| {
            // Force a second save after the first has synced but before rename.
            atomic_write_and_rename_with(
                dir.path(),
                "concurrent.json",
                b"second",
                None,
                |src, dst| fs::rename(src, dst),
            )
            .unwrap();
            assert_eq!(fs::read(src).unwrap(), b"first");
            fs::rename(src, dst)
        })
        .unwrap();
        assert_eq!(
            fs::read(dir.path().join("concurrent.json")).unwrap(),
            b"first"
        );
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    }

    #[test]
    fn atomic_write_no_tmp_residue() {
        let dir = tempfile::tempdir().unwrap();
        let state = sample_state();
        save_state(dir.path(), &state).unwrap();
        // Should not exist .tmp file after successful write
        let tmp_path = dir.path().join(format!("{}.tmp", STATE_FILE));
        assert!(!tmp_path.exists());
    }

    #[test]
    fn atomic_write_strict_persists_content_without_tmp_residue() {
        let dir = tempfile::tempdir().unwrap();
        atomic_write_strict(dir.path(), "evidence.json", b"durable", None).unwrap();

        assert_eq!(
            fs::read(dir.path().join("evidence.json")).unwrap(),
            b"durable"
        );
        assert!(!dir.path().join("evidence.json.tmp").exists());
    }

    #[test]
    fn atomic_write_strict_propagates_parent_fsync_error() {
        let dir = tempfile::tempdir().unwrap();
        let error = atomic_write_strict_with_dir_sync(
            dir.path(),
            "evidence.json",
            b"renamed",
            None,
            |_| anyhow::bail!("injected parent fsync failure"),
        )
        .unwrap_err();

        assert!(error.to_string().contains("injected parent fsync failure"));
        assert_eq!(
            fs::read(dir.path().join("evidence.json")).unwrap(),
            b"renamed"
        );
    }

    #[cfg(unix)]
    #[test]
    fn atomic_write_chmods_over_stale_tmp() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let name = "policy.toml";
        // Simulate a prior crashed write: stale .tmp on disk with 0o644.
        let stale_tmp = dir.path().join(format!("{}.tmp", name));
        fs::write(&stale_tmp, b"old garbage").unwrap();
        fs::set_permissions(&stale_tmp, fs::Permissions::from_mode(0o644)).unwrap();

        atomic_write(dir.path(), name, b"new content", Some(0o600)).unwrap();

        let final_mode = fs::metadata(dir.path().join(name))
            .unwrap()
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(
            final_mode, 0o600,
            "the target must receive the requested mode"
        );
    }

    #[cfg(unix)]
    #[test]
    fn atomic_write_does_not_write_through_stale_tmp_symlink() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let victim = dir.path().join("victim");
        fs::write(&victim, b"keep").unwrap();
        fs::set_permissions(&victim, fs::Permissions::from_mode(0o644)).unwrap();

        let tmp = dir.path().join(format!("{}.tmp", STATE_FILE));
        std::os::unix::fs::symlink(&victim, &tmp).unwrap();

        atomic_write(dir.path(), STATE_FILE, b"new", Some(0o600)).unwrap();

        assert_eq!(fs::read(&victim).unwrap(), b"keep");
        assert_eq!(
            fs::metadata(&victim).unwrap().permissions().mode() & 0o777,
            0o644
        );
        let target = dir.path().join(STATE_FILE);
        assert!(fs::symlink_metadata(&target).unwrap().file_type().is_file());
        assert_eq!(fs::read(&target).unwrap(), b"new");
        assert!(fs::symlink_metadata(&tmp).unwrap().file_type().is_symlink());
        fs::remove_file(&tmp).unwrap();

        // Also ensure a dangling `.tmp` symlink is ignored rather than
        // creating its target file via O_CREAT.
        let dangling_target = dir.path().join("missing-victim");
        std::os::unix::fs::symlink(&dangling_target, &tmp).unwrap();
        atomic_write(dir.path(), STATE_FILE, b"fresh", Some(0o600)).unwrap();
        assert!(!dangling_target.exists());
        assert_eq!(fs::read(&target).unwrap(), b"fresh");
        fs::remove_file(&tmp).unwrap();

        // A `.tmp` symlink pointing at a directory must also remain untouched
        // without touching the target directory.
        let dir_victim = dir.path().join("dir-victim");
        fs::create_dir(&dir_victim).unwrap();
        fs::write(dir_victim.join("inside"), b"untouched").unwrap();
        std::os::unix::fs::symlink(&dir_victim, &tmp).unwrap();
        atomic_write_strict(dir.path(), STATE_FILE, b"strict", Some(0o600)).unwrap();
        assert!(fs::symlink_metadata(&target).unwrap().file_type().is_file());
        assert_eq!(fs::read(&target).unwrap(), b"strict");
        assert_eq!(fs::read(dir_victim.join("inside")).unwrap(), b"untouched");
        assert!(fs::symlink_metadata(&tmp).is_ok());
        fs::remove_file(&tmp).unwrap();

        // Also cover `atomic_write_strict` against a live `.tmp` symlink.
        std::os::unix::fs::symlink(&victim, &tmp).unwrap();
        atomic_write_strict(dir.path(), STATE_FILE, b"strict2", Some(0o600)).unwrap();
        assert_eq!(fs::read(&victim).unwrap(), b"keep");
        assert_eq!(fs::read(&target).unwrap(), b"strict2");
        assert!(fs::symlink_metadata(&tmp).is_ok());
        fs::remove_file(&tmp).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn atomic_write_ignores_legacy_readonly_tmp_and_directory() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let name = "policy.toml";
        let target = dir.path().join(name);
        let tmp = dir.path().join(format!("{}.tmp", name));

        // Pre-existing read-only temp file must not affect target permissions.
        fs::write(&tmp, b"readonly-stale").unwrap();
        fs::set_permissions(&tmp, fs::Permissions::from_mode(0o444)).unwrap();
        atomic_write(dir.path(), name, b"fresh-policy", Some(0o600)).unwrap();
        assert_eq!(fs::read(&target).unwrap(), b"fresh-policy");
        assert_eq!(
            fs::metadata(&target).unwrap().permissions().mode() & 0o777,
            0o600
        );
        assert!(fs::symlink_metadata(&tmp).is_ok());
        fs::remove_file(&tmp).unwrap();

        // A legacy temp directory cannot block a unique-name write.
        fs::create_dir(&tmp).unwrap();
        atomic_write(dir.path(), name, b"overwrite", Some(0o600)).unwrap();
        atomic_write_strict(dir.path(), name, b"strict", Some(0o600)).unwrap();
        assert!(tmp.is_dir());
        assert_eq!(fs::read(&target).unwrap(), b"strict");
    }

    #[test]
    fn rename_failure_cleans_temp_before_retry() {
        let dir = tempfile::tempdir().unwrap();
        let target_dir = dir.path().join("occupied-dir");
        fs::create_dir(&target_dir).unwrap();

        let err = atomic_write(dir.path(), "occupied-dir", b"bytes", None).unwrap_err();
        assert!(err.to_string().contains("Failed to atomically rename"));
        assert!(target_dir.is_dir());
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);

        // Once the obstruction is removed, a fresh unique temp permits retry.
        fs::remove_dir(&target_dir).unwrap();
        atomic_write(dir.path(), "occupied-dir", b"recovered", None).unwrap();
        assert_eq!(fs::read(&target_dir).unwrap(), b"recovered");
        assert!(fs::symlink_metadata(dir.path().join("occupied-dir.tmp")).is_err());
    }

    #[test]
    fn rename_failure_cleans_only_its_own_temp_file() {
        let dir = tempfile::tempdir().unwrap();
        let unrelated = dir.path().join("other-writer.tmp");
        fs::write(&unrelated, b"other writer").unwrap();
        let err =
            atomic_write_and_rename_with(dir.path(), "state.json", b"writer-a", None, |tmp, _| {
                assert_eq!(fs::read(tmp).unwrap(), b"writer-a");
                Err(std::io::Error::other("simulated rename failure"))
            })
            .unwrap_err();
        assert!(err.to_string().contains("Failed to atomically rename"));
        assert_eq!(fs::read(&unrelated).unwrap(), b"other writer");
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    }
}
