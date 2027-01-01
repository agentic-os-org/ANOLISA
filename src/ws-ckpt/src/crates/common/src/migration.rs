//! Legacy index migration: move workspace index.json files from the old
//! in-snapshot layout to state_dir/indexes/ and generate state.json.

use std::fs;
use std::io::{self, Read};
use std::path::Path;

use anyhow::Context;
use tracing::{info, warn};

use crate::backend::StorageBackend;
use crate::persist::{
    self, BackendIdentity, BackendPaths, DaemonStateFile, WorkspaceEntry, DAEMON_STATE_VERSION,
};
use crate::{SnapshotIndex, INDEXES_DIR, INDEX_FILE};

/// Atomically write and fsync a `SnapshotIndex` to `ws_dir/index.json`.
fn save_index_sync(ws_dir: &Path, index: &SnapshotIndex) -> anyhow::Result<()> {
    let content =
        serde_json::to_string_pretty(index).context("Failed to serialize SnapshotIndex")?;
    persist::atomic_write(ws_dir, INDEX_FILE, content.as_bytes(), None)
}

/// Outcome of scanning and migrating legacy v0 workspace indexes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LegacyMigrationOutcome {
    /// One or more legacy workspace indexes were migrated and `state.json` was committed.
    Migrated,
    /// No migratable legacy indexes existed; safe to proceed as a fresh start.
    NothingToMigrate,
    /// Legacy migration encountered an I/O or persistence failure and left legacy
    /// indexes intact; callers must not commit an incomplete `state.json`.
    Deferred,
}

enum LegacyIndexRead {
    Content(String),
    Skip(&'static str),
}

/// Open a legacy index without blocking on FIFOs or acquiring a controlling
/// tty, then validate `is_file()` on the opened descriptor to close TOCTOU
/// races after the caller's metadata checks.
fn read_legacy_index(path: &Path, is_symlink: bool) -> io::Result<LegacyIndexRead> {
    let mut opts = fs::OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(libc::O_NONBLOCK | libc::O_CLOEXEC | libc::O_NOCTTY);
    }
    let mut file = match opts.open(path) {
        Ok(f) => f,
        Err(e) if e.kind() == io::ErrorKind::NotFound && is_symlink => {
            return Ok(LegacyIndexRead::Skip("dangling symlink"));
        }
        #[cfg(unix)]
        Err(e)
            if matches!(e.raw_os_error(), Some(libc::ENXIO | libc::EOPNOTSUPP))
                && fs::metadata(path).is_ok_and(|m| !m.file_type().is_file()) =>
        {
            return Ok(LegacyIndexRead::Skip("non-regular file"));
        }
        Err(e) => return Err(e),
    };
    if !file.metadata()?.file_type().is_file() {
        return Ok(LegacyIndexRead::Skip("non-regular file"));
    }
    let mut content = String::new();
    file.read_to_string(&mut content)?;
    Ok(LegacyIndexRead::Content(content))
}

/// Migrate old position index.json files to the new state_dir/indexes/ directory.
///
/// When state.json does not exist (upgrade scenario), scan old position and migrate.
/// Returns a structured [`LegacyMigrationOutcome`] so callers can distinguish
/// "nothing to migrate" from a transient migration failure that must block
/// partial manifest commits.
pub fn migrate_legacy_indexes_outcome(
    backend: &dyn StorageBackend,
    state_dir: &Path,
) -> LegacyMigrationOutcome {
    let snapshots_root = backend.snapshots_root().to_path_buf();

    let read_dir = match fs::read_dir(&snapshots_root) {
        Ok(rd) => rd,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            return LegacyMigrationOutcome::NothingToMigrate;
        }
        Err(e) => {
            warn!(
                "Migration: failed to read snapshots directory {:?}: {}",
                snapshots_root, e
            );
            return LegacyMigrationOutcome::Deferred;
        }
    };

    let mut migrated_any = false;
    let mut retry_needed = false;
    let mut logged_migration_start = false;
    let mut workspace_entries: Vec<WorkspaceEntry> = Vec::new();
    let mut migrated_legacy: Vec<(String, std::path::PathBuf)> = Vec::new();
    let new_indexes_root = state_dir.join(INDEXES_DIR);

    for entry in read_dir {
        let entry = match entry {
            Ok(e) => e,
            Err(e) => {
                warn!(
                    "Migration: failed to read directory entry in {:?}: {}",
                    snapshots_root, e
                );
                retry_needed = true;
                continue;
            }
        };

        let path = entry.path();
        let file_type = match entry.file_type() {
            Ok(ft) => ft,
            Err(e) => {
                warn!("Migration: failed to inspect entry {:?}: {}", path, e);
                retry_needed = true;
                continue;
            }
        };
        if !file_type.is_dir() {
            continue;
        }

        let ws_id = match path.file_name() {
            Some(name) => name.to_string_lossy().to_string(),
            None => continue,
        };

        let old_index_path = path.join(INDEX_FILE);
        let old_index_meta = match fs::symlink_metadata(&old_index_path) {
            Ok(meta) => meta,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
            Err(e) => {
                warn!(
                    "Migration: failed to inspect old index path {:?}: {}",
                    old_index_path, e
                );
                retry_needed = true;
                continue;
            }
        };
        if old_index_meta.file_type().is_symlink() {
            // Inspect the symlink target before calling open() so symlinked
            // devices, unreadable FIFOs/sockets, and writer-blocked FIFOs are
            // skipped without triggering driver open() side effects, EACCES
            // deferral, or waking a waiting FIFO writer.
            match fs::metadata(&old_index_path) {
                Ok(meta) if meta.is_dir() => {
                    warn!(
                        "Migration: skipping directory at old index path {:?}",
                        old_index_path
                    );
                    continue;
                }
                Ok(meta) if !meta.file_type().is_file() => {
                    warn!(
                        "Migration: skipping non-regular file at old index path {:?}",
                        old_index_path
                    );
                    continue;
                }
                Ok(_) => {}
                Err(e) if e.kind() == io::ErrorKind::NotFound => {
                    warn!(
                        "Migration: skipping dangling symlink at old index path {:?}",
                        old_index_path
                    );
                    continue;
                }
                Err(e) => {
                    warn!(
                        "Migration: failed to inspect old index target {:?}: {}",
                        old_index_path, e
                    );
                    retry_needed = true;
                    continue;
                }
            }
        } else if old_index_meta.is_dir() {
            warn!(
                "Migration: skipping directory at old index path {:?}",
                old_index_path
            );
            continue;
        } else if !old_index_meta.file_type().is_file() {
            warn!(
                "Migration: skipping non-regular file at old index path {:?}",
                old_index_path
            );
            continue;
        }

        // Read old index with non-blocking open and fd-level is_file() as a
        // TOCTOU backstop if the entry changes after metadata inspection.
        let content =
            match read_legacy_index(&old_index_path, old_index_meta.file_type().is_symlink()) {
                Ok(LegacyIndexRead::Content(c)) => c,
                Ok(LegacyIndexRead::Skip(reason)) => {
                    warn!(
                        "Migration: skipping {} at old index path {:?}",
                        reason, old_index_path
                    );
                    continue;
                }
                Err(e) => {
                    warn!(
                        "Migration: failed to read old index file {:?}: {}",
                        old_index_path, e
                    );
                    retry_needed = true;
                    continue;
                }
            };

        let index: SnapshotIndex = match serde_json::from_str(&content) {
            Ok(idx) => idx,
            Err(e) => {
                warn!(
                    "Migration: failed to parse old index file {:?}: {}",
                    old_index_path, e
                );
                continue;
            }
        };

        // Log migration start on first workspace with a valid legacy index.
        if !logged_migration_start {
            info!(
                "Migrating from v0 layout: moving indexes from {:?} to {:?}",
                snapshots_root, new_indexes_root
            );
            logged_migration_start = true;
        }

        // Create new position directory and write it
        let new_index_dir = state_dir.join(INDEXES_DIR).join(&ws_id);
        if let Err(e) = fs::create_dir_all(&new_index_dir) {
            warn!(
                "Migration: failed to create index directory {:?}: {}",
                new_index_dir, e
            );
            retry_needed = true;
            continue;
        }

        if let Err(e) = save_index_sync(&new_index_dir, &index) {
            warn!("Migration: failed to save index {:?}: {}", new_index_dir, e);
            retry_needed = true;
            continue;
        }

        // Defer removal until state.json is durably persisted so a mid-loop
        // crash or save failure never strands workspaces without legacy indexes.
        migrated_legacy.push((ws_id.clone(), old_index_path));
        workspace_entries.push(WorkspaceEntry {
            ws_id: ws_id.clone(),
            workspace_path: index.workspace_path.clone(),
            registered_at: chrono::Utc::now(),
            origin_backend: backend.backend_type(),
        });
        migrated_any = true;
    }

    if retry_needed {
        warn!(
            "Migration incomplete due to I/O failures; preserving legacy indexes and skipping state.json commit for retry"
        );
        return LegacyMigrationOutcome::Deferred;
    }

    if !migrated_any {
        return LegacyMigrationOutcome::NothingToMigrate;
    }

    // Construct DaemonStateFile and save it
    let state_file = DaemonStateFile {
        version: DAEMON_STATE_VERSION,
        backend: BackendIdentity {
            backend_type: backend.backend_type(),
            selection_method: "auto-detect".to_string(),
            selected_at: chrono::Utc::now(),
        },
        paths: match backend.backend_type() {
            crate::backend::BackendType::BtrfsLoop => BackendPaths::BtrfsLoop {
                mount_path: backend.data_root().to_path_buf(),
                data_root: backend.data_root().to_path_buf(),
                snapshots_root: backend.snapshots_root().to_path_buf(),
                loop_img: None,
            },
            crate::backend::BackendType::BtrfsBase => BackendPaths::BtrfsBase {
                mount_path: backend.data_root().to_path_buf(),
                data_root: backend.data_root().to_path_buf(),
                snapshots_root: backend.snapshots_root().to_path_buf(),
            },
        },
        workspaces: workspace_entries,
    };

    if let Err(e) = persist::save_state(state_dir, &state_file) {
        warn!(
            "Migration: failed to save state.json: {:#}; keeping legacy indexes for retry",
            e
        );
        return LegacyMigrationOutcome::Deferred;
    }

    info!("Migration complete, state.json generated");
    for (ws_name, old_index_path) in migrated_legacy {
        if let Err(e) = fs::remove_file(&old_index_path) {
            warn!(
                "Migration: failed to remove old index file {:?}: {}",
                old_index_path, e
            );
        } else {
            info!("Legacy index migration completed for workspace {}", ws_name);
        }
    }

    LegacyMigrationOutcome::Migrated
}

/// Migrate old position index.json files to the new state_dir/indexes/ directory.
///
/// When state.json does not exist (upgrade scenario), scan old position and migrate.
/// Returns `true` if migration completed and committed `state.json`.
pub fn migrate_legacy_indexes(backend: &dyn StorageBackend, state_dir: &Path) -> bool {
    migrate_legacy_indexes_outcome(backend, state_dir) == LegacyMigrationOutcome::Migrated
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::path::PathBuf;

    use crate::backend::{BackendType, EnvironmentStatus, GcResult, StorageBackend};
    use crate::{DiffEntry, SnapshotIndex, SnapshotMeta, WorkspaceInfo};

    struct MockBackend {
        data_root: PathBuf,
        snapshots_root: PathBuf,
    }

    #[async_trait::async_trait]
    impl StorageBackend for MockBackend {
        fn backend_type(&self) -> BackendType {
            BackendType::BtrfsBase
        }
        fn data_root(&self) -> &std::path::Path {
            &self.data_root
        }
        fn snapshots_root(&self) -> &std::path::Path {
            &self.snapshots_root
        }
        async fn init_workspace(&self, _: &str, _: &str) -> anyhow::Result<WorkspaceInfo> {
            unimplemented!()
        }
        async fn create_snapshot(&self, _: &str, _: &str) -> anyhow::Result<()> {
            unimplemented!()
        }
        async fn rollback(&self, _: &str, _: &str) -> anyhow::Result<PathBuf> {
            unimplemented!()
        }
        async fn delete_snapshot(&self, _: &str, _: &str) -> anyhow::Result<()> {
            unimplemented!()
        }
        async fn recover_workspace(&self, _: &str, _: &str) -> anyhow::Result<Vec<String>> {
            unimplemented!()
        }
        async fn diff(&self, _: &str, _: &str, _: Option<&str>) -> anyhow::Result<Vec<DiffEntry>> {
            unimplemented!()
        }
        async fn cleanup_snapshots(
            &self,
            _: &str,
            _: &[String],
        ) -> anyhow::Result<Vec<(String, crate::backend::SnapshotDeleteOutcome)>> {
            unimplemented!()
        }
        async fn fork(&self, _: &str, _: &str, _: &str) -> anyhow::Result<()> {
            unimplemented!()
        }
        async fn gc_generations(&self, _: &str) -> anyhow::Result<GcResult> {
            unimplemented!()
        }
        async fn check_environment(&self) -> anyhow::Result<EnvironmentStatus> {
            unimplemented!()
        }
        async fn get_usage(&self) -> anyhow::Result<(u64, u64)> {
            unimplemented!()
        }
    }

    fn make_index(workspace_path: &str) -> SnapshotIndex {
        SnapshotIndex {
            workspace_path: PathBuf::from(workspace_path),
            snapshots: HashMap::new(),
            head: None,
            governed_evidence: HashMap::new(),
            guarded_rollbacks: HashMap::new(),
            recovered_orphans: Default::default(),
            owner_uid: None,
        }
    }

    fn write_old_index(snapshots_root: &Path, ws_id: &str, index: &SnapshotIndex) {
        let ws_dir = snapshots_root.join(ws_id);
        fs::create_dir_all(&ws_dir).unwrap();
        let content = serde_json::to_string_pretty(index).unwrap();
        fs::write(ws_dir.join(crate::INDEX_FILE), content).unwrap();
    }

    #[test]
    fn migrate_empty_dir_returns_nothing_to_migrate() {
        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        assert_eq!(
            migrate_legacy_indexes_outcome(&backend, state_dir.path()),
            LegacyMigrationOutcome::NothingToMigrate
        );
        assert!(!migrate_legacy_indexes(&backend, state_dir.path()));
        assert!(!state_dir.path().join(crate::STATE_FILE).exists());
    }

    #[test]
    fn migrate_missing_snapshots_root_returns_nothing_to_migrate() {
        let temp = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        let backend = MockBackend {
            data_root: temp.path().to_path_buf(),
            snapshots_root: temp.path().join("does-not-exist"),
        };
        assert_eq!(
            migrate_legacy_indexes_outcome(&backend, state_dir.path()),
            LegacyMigrationOutcome::NothingToMigrate
        );
        assert!(!state_dir.path().join(crate::STATE_FILE).exists());
    }

    #[cfg(unix)]
    #[test]
    fn unreadable_snapshots_root_returns_deferred() {
        use std::os::unix::fs::PermissionsExt;

        let temp = tempfile::tempdir().unwrap();
        let snap_dir = temp.path().join("snapshots");
        let state_dir = tempfile::tempdir().unwrap();
        fs::create_dir_all(&snap_dir).unwrap();
        let orig_mode = fs::metadata(&snap_dir).unwrap().permissions();
        fs::set_permissions(&snap_dir, fs::Permissions::from_mode(0o000)).unwrap();

        // Skip under root/CAP_DAC_OVERRIDE where 0o000 remains readable.
        if fs::read_dir(&snap_dir).is_ok() {
            fs::set_permissions(&snap_dir, orig_mode).unwrap();
            return;
        }

        let backend = MockBackend {
            data_root: temp.path().to_path_buf(),
            snapshots_root: snap_dir.clone(),
        };
        let outcome = migrate_legacy_indexes_outcome(&backend, state_dir.path());
        fs::set_permissions(&snap_dir, orig_mode).unwrap();

        assert_eq!(outcome, LegacyMigrationOutcome::Deferred);
        assert!(!state_dir.path().join(crate::STATE_FILE).exists());
    }

    #[test]
    fn migrate_single_workspace() {
        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        let index = make_index("/home/user/project");
        write_old_index(snap_dir.path(), "ws-abc", &index);

        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        assert!(migrate_legacy_indexes(&backend, state_dir.path()));

        // New index exists
        let new_path = state_dir
            .path()
            .join(crate::INDEXES_DIR)
            .join("ws-abc")
            .join(crate::INDEX_FILE);
        assert!(new_path.exists());
        let loaded: SnapshotIndex =
            serde_json::from_str(&fs::read_to_string(&new_path).unwrap()).unwrap();
        assert_eq!(loaded.workspace_path, PathBuf::from("/home/user/project"));

        // Old index removed
        assert!(!snap_dir
            .path()
            .join("ws-abc")
            .join(crate::INDEX_FILE)
            .exists());

        // state.json written
        let sf = persist::load_state(state_dir.path()).unwrap().unwrap();
        assert_eq!(sf.workspaces.len(), 1);
        assert_eq!(sf.workspaces[0].ws_id, "ws-abc");
    }

    #[test]
    fn migrate_multiple_workspaces() {
        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        write_old_index(snap_dir.path(), "ws-a", &make_index("/a"));
        write_old_index(snap_dir.path(), "ws-b", &make_index("/b"));

        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        assert!(migrate_legacy_indexes(&backend, state_dir.path()));

        let sf = persist::load_state(state_dir.path()).unwrap().unwrap();
        assert_eq!(sf.workspaces.len(), 2);
    }

    #[test]
    fn migrate_skips_non_dir() {
        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        fs::write(snap_dir.path().join("regular-file"), "not a dir").unwrap();

        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        assert!(!migrate_legacy_indexes(&backend, state_dir.path()));
    }

    #[test]
    fn migrate_skips_dir_without_index() {
        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        fs::create_dir(snap_dir.path().join("ws-empty")).unwrap();

        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        assert!(!migrate_legacy_indexes(&backend, state_dir.path()));
    }

    #[test]
    fn migrate_handles_invalid_json() {
        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();

        // Bad JSON workspace
        let bad_dir = snap_dir.path().join("ws-bad");
        fs::create_dir_all(&bad_dir).unwrap();
        fs::write(bad_dir.join(crate::INDEX_FILE), "not json {{{").unwrap();

        // Good workspace
        write_old_index(snap_dir.path(), "ws-good", &make_index("/good"));

        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        assert!(migrate_legacy_indexes(&backend, state_dir.path()));

        let sf = persist::load_state(state_dir.path()).unwrap().unwrap();
        assert_eq!(sf.workspaces.len(), 1);
        assert_eq!(sf.workspaces[0].ws_id, "ws-good");
    }

    #[test]
    fn save_index_sync_round_trip() {
        let dir = tempfile::tempdir().unwrap();
        let mut index = make_index("/test");
        index.snapshots.insert(
            "snap1".to_string(),
            SnapshotMeta {
                created_at: chrono::Utc::now(),
                message: Some("test".to_string()),
                metadata: None,
                pinned: false,
                missing: false,
                parent_id: None,
                child_ids: Vec::new(),
            },
        );
        save_index_sync(dir.path(), &index).unwrap();

        let content = fs::read_to_string(dir.path().join(crate::INDEX_FILE)).unwrap();
        let loaded: SnapshotIndex = serde_json::from_str(&content).unwrap();
        assert_eq!(loaded.workspace_path, index.workspace_path);
        assert!(loaded.snapshots.contains_key("snap1"));
    }

    #[test]
    fn failed_state_save_keeps_legacy_index_for_retry() {
        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        write_old_index(snap_dir.path(), "ws-a", &make_index("/a"));

        let state_path = state_dir.path().join(crate::STATE_FILE);
        let blocker = state_path.join("non-empty");
        fs::create_dir_all(&blocker).unwrap();

        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        assert_eq!(
            migrate_legacy_indexes_outcome(&backend, state_dir.path()),
            LegacyMigrationOutcome::Deferred
        );
        assert!(state_path.is_dir());
        let legacy = snap_dir.path().join("ws-a").join(crate::INDEX_FILE);
        assert!(
            legacy.exists(),
            "legacy index must survive until state.json is committed"
        );

        fs::remove_dir(&blocker).unwrap();
        fs::remove_dir(&state_path).unwrap();
        assert_eq!(
            migrate_legacy_indexes_outcome(&backend, state_dir.path()),
            LegacyMigrationOutcome::Migrated
        );
        let sf = persist::load_state(state_dir.path()).unwrap().unwrap();
        assert_eq!(sf.workspaces.len(), 1);
        assert_eq!(sf.workspaces[0].ws_id, "ws-a");
        assert!(!legacy.exists());
    }

    #[test]
    fn partial_index_write_failure_does_not_commit_partial_state() {
        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        write_old_index(snap_dir.path(), "ws-a", &make_index("/a"));
        write_old_index(snap_dir.path(), "ws-b", &make_index("/b"));

        let indexes_dir = state_dir.path().join(crate::INDEXES_DIR);
        fs::create_dir_all(&indexes_dir).unwrap();
        let blocker = indexes_dir.join("ws-b");
        fs::write(&blocker, "not-a-dir").unwrap();

        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        assert_eq!(
            migrate_legacy_indexes_outcome(&backend, state_dir.path()),
            LegacyMigrationOutcome::Deferred
        );
        assert!(!state_dir.path().join(crate::STATE_FILE).exists());
        let legacy_a = snap_dir.path().join("ws-a").join(crate::INDEX_FILE);
        let legacy_b = snap_dir.path().join("ws-b").join(crate::INDEX_FILE);
        assert!(legacy_a.exists());
        assert!(legacy_b.exists());

        fs::remove_file(&blocker).unwrap();
        assert_eq!(
            migrate_legacy_indexes_outcome(&backend, state_dir.path()),
            LegacyMigrationOutcome::Migrated
        );
        let sf = persist::load_state(state_dir.path()).unwrap().unwrap();
        let mut ws_ids: Vec<_> = sf.workspaces.iter().map(|w| w.ws_id.as_str()).collect();
        ws_ids.sort();
        assert_eq!(ws_ids, vec!["ws-a", "ws-b"]);
        assert!(!legacy_a.exists());
        assert!(!legacy_b.exists());
    }

    #[test]
    fn malformed_json_alongside_io_failure_defers_and_recovers_on_retry() {
        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();

        let bad_dir = snap_dir.path().join("ws-bad");
        fs::create_dir_all(&bad_dir).unwrap();
        fs::write(bad_dir.join(crate::INDEX_FILE), "not json {{{").unwrap();

        write_old_index(snap_dir.path(), "ws-a", &make_index("/a"));
        write_old_index(snap_dir.path(), "ws-b", &make_index("/b"));

        let indexes_dir = state_dir.path().join(crate::INDEXES_DIR);
        fs::create_dir_all(&indexes_dir).unwrap();
        let blocker = indexes_dir.join("ws-b");
        fs::write(&blocker, "not-a-dir").unwrap();

        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        assert!(!migrate_legacy_indexes(&backend, state_dir.path()));
        assert!(!state_dir.path().join(crate::STATE_FILE).exists());
        let legacy_a = snap_dir.path().join("ws-a").join(crate::INDEX_FILE);
        let legacy_b = snap_dir.path().join("ws-b").join(crate::INDEX_FILE);
        let legacy_bad = bad_dir.join(crate::INDEX_FILE);
        assert!(legacy_a.exists());
        assert!(legacy_b.exists());
        assert!(legacy_bad.exists());

        // Even if ws-a's legacy index is updated before retry, the next
        // migration pass must atomically refresh state_dir/indexes/ws-a/.
        let mut updated_a = make_index("/a");
        updated_a.snapshots.insert(
            "snap-updated".to_string(),
            SnapshotMeta {
                created_at: chrono::Utc::now(),
                message: Some("updated".to_string()),
                metadata: None,
                pinned: false,
                missing: false,
                parent_id: None,
                child_ids: Vec::new(),
            },
        );
        write_old_index(snap_dir.path(), "ws-a", &updated_a);

        fs::remove_file(&blocker).unwrap();
        assert!(migrate_legacy_indexes(&backend, state_dir.path()));
        let sf = persist::load_state(state_dir.path()).unwrap().unwrap();
        let mut ws_ids: Vec<_> = sf.workspaces.iter().map(|w| w.ws_id.as_str()).collect();
        ws_ids.sort();
        assert_eq!(ws_ids, vec!["ws-a", "ws-b"]);
        assert!(!legacy_a.exists());
        assert!(!legacy_b.exists());
        assert!(legacy_bad.exists(), "malformed legacy file stays untouched");

        let migrated_a_path = indexes_dir.join("ws-a").join(crate::INDEX_FILE);
        let migrated_a: SnapshotIndex =
            serde_json::from_str(&fs::read_to_string(&migrated_a_path).unwrap()).unwrap();
        assert!(migrated_a.snapshots.contains_key("snap-updated"));
    }

    #[cfg(unix)]
    #[test]
    fn dangling_symlink_legacy_index_does_not_wedge_valid_workspaces() {
        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();

        let dangling_dir = snap_dir.path().join("ws-dangling");
        fs::create_dir_all(&dangling_dir).unwrap();
        let dangling_link = dangling_dir.join(crate::INDEX_FILE);
        std::os::unix::fs::symlink(snap_dir.path().join("missing/index.json"), &dangling_link)
            .unwrap();

        write_old_index(snap_dir.path(), "ws-good", &make_index("/good"));

        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        assert!(migrate_legacy_indexes(&backend, state_dir.path()));
        let sf = persist::load_state(state_dir.path()).unwrap().unwrap();
        assert_eq!(sf.workspaces.len(), 1);
        assert_eq!(sf.workspaces[0].ws_id, "ws-good");
        assert!(!snap_dir
            .path()
            .join("ws-good")
            .join(crate::INDEX_FILE)
            .exists());
        assert!(fs::symlink_metadata(&dangling_link).is_ok());
    }

    #[cfg(unix)]
    #[test]
    fn unreadable_workspace_dir_defers_commit_until_readable() {
        use std::os::unix::fs::PermissionsExt;

        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        write_old_index(snap_dir.path(), "ws-a", &make_index("/a"));
        write_old_index(snap_dir.path(), "ws-perm", &make_index("/perm"));

        let perm_dir = snap_dir.path().join("ws-perm");
        let perm_index = perm_dir.join(crate::INDEX_FILE);
        let orig_mode = fs::metadata(&perm_dir).unwrap().permissions();
        fs::set_permissions(&perm_dir, fs::Permissions::from_mode(0o000)).unwrap();

        // Skip under root/CAP_DAC_OVERRIDE where 0o000 remains searchable.
        if fs::symlink_metadata(&perm_index).is_ok() {
            fs::set_permissions(&perm_dir, orig_mode).unwrap();
            return;
        }

        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        let migrated_while_locked = migrate_legacy_indexes(&backend, state_dir.path());
        fs::set_permissions(&perm_dir, orig_mode).unwrap();

        assert!(!migrated_while_locked);
        assert!(!state_dir.path().join(crate::STATE_FILE).exists());
        assert!(snap_dir
            .path()
            .join("ws-a")
            .join(crate::INDEX_FILE)
            .exists());
        assert!(perm_index.exists());

        assert!(migrate_legacy_indexes(&backend, state_dir.path()));
        let sf = persist::load_state(state_dir.path()).unwrap().unwrap();
        let mut ws_ids: Vec<_> = sf.workspaces.iter().map(|w| w.ws_id.as_str()).collect();
        ws_ids.sort();
        assert_eq!(ws_ids, vec!["ws-a", "ws-perm"]);
        assert!(!snap_dir
            .path()
            .join("ws-a")
            .join(crate::INDEX_FILE)
            .exists());
        assert!(!perm_index.exists());
    }

    #[cfg(unix)]
    #[test]
    fn single_workspace_read_failure_preserves_legacy_index_and_retries() {
        use std::os::unix::fs::PermissionsExt;

        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        write_old_index(snap_dir.path(), "ws-only", &make_index("/only"));

        let legacy = snap_dir.path().join("ws-only").join(crate::INDEX_FILE);
        let orig_mode = fs::metadata(&legacy).unwrap().permissions();
        fs::set_permissions(&legacy, fs::Permissions::from_mode(0o000)).unwrap();

        if fs::read_to_string(&legacy).is_ok() {
            fs::set_permissions(&legacy, orig_mode).unwrap();
            return;
        }

        let backend = MockBackend {
            data_root: snap_dir.path().to_path_buf(),
            snapshots_root: snap_dir.path().to_path_buf(),
        };
        let migrated_while_unreadable = migrate_legacy_indexes(&backend, state_dir.path());
        fs::set_permissions(&legacy, orig_mode).unwrap();

        assert!(!migrated_while_unreadable);
        assert!(!state_dir.path().join(crate::STATE_FILE).exists());
        assert!(legacy.exists());

        assert!(migrate_legacy_indexes(&backend, state_dir.path()));
        let sf = persist::load_state(state_dir.path()).unwrap().unwrap();
        assert_eq!(sf.workspaces.len(), 1);
        assert_eq!(sf.workspaces[0].ws_id, "ws-only");
        assert!(!legacy.exists());
    }

    #[cfg(unix)]
    fn make_fifo(path: &Path) {
        use std::ffi::CString;
        use std::os::unix::ffi::OsStrExt;
        let c_path = CString::new(path.as_os_str().as_bytes()).unwrap();
        let rc = unsafe { libc::mkfifo(c_path.as_ptr(), 0o600) };
        assert_eq!(rc, 0, "mkfifo failed for {:?}", path);
    }

    #[cfg(unix)]
    fn run_migration_bounded(
        snapshots_root: PathBuf,
        state_dir: PathBuf,
    ) -> LegacyMigrationOutcome {
        use std::sync::mpsc;
        use std::time::Duration;

        let (tx, rx) = mpsc::channel();
        let handle = std::thread::spawn(move || {
            let backend = MockBackend {
                data_root: snapshots_root.clone(),
                snapshots_root,
            };
            let _ = tx.send(migrate_legacy_indexes_outcome(&backend, &state_dir));
        });
        match rx.recv_timeout(Duration::from_secs(5)) {
            Ok(outcome) => {
                let _ = handle.join();
                outcome
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {
                panic!("legacy index migration blocked on non-regular entries")
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                panic!("legacy index migration thread panicked")
            }
        }
    }

    #[cfg(unix)]
    #[test]
    fn non_regular_legacy_indexes_are_skipped_without_blocking() {
        use std::os::unix::fs::{symlink, PermissionsExt};
        use std::os::unix::net::UnixListener;

        let snap_dir = tempfile::tempdir().unwrap();
        let state_dir = tempfile::tempdir().unwrap();
        let external_dir = tempfile::tempdir().unwrap();

        // Direct FIFO, symlinked FIFO, and unreadable symlinked FIFO.
        let fifo_dir = snap_dir.path().join("ws-fifo");
        fs::create_dir_all(&fifo_dir).unwrap();
        let fifo_path = fifo_dir.join(crate::INDEX_FILE);
        make_fifo(&fifo_path);

        let fifo_target = external_dir.path().join("target.fifo");
        make_fifo(&fifo_target);
        let fifo_link_dir = snap_dir.path().join("ws-fifo-link");
        fs::create_dir_all(&fifo_link_dir).unwrap();
        let fifo_link = fifo_link_dir.join(crate::INDEX_FILE);
        symlink(&fifo_target, &fifo_link).unwrap();

        let fifo_000_target = external_dir.path().join("locked.fifo");
        make_fifo(&fifo_000_target);
        fs::set_permissions(&fifo_000_target, fs::Permissions::from_mode(0o000)).unwrap();
        let fifo_000_link_dir = snap_dir.path().join("ws-fifo-000-link");
        fs::create_dir_all(&fifo_000_link_dir).unwrap();
        let fifo_000_link = fifo_000_link_dir.join(crate::INDEX_FILE);
        symlink(&fifo_000_target, &fifo_000_link).unwrap();

        // Direct Unix socket and symlinked Unix socket.
        let sock_dir = snap_dir.path().join("ws-sock");
        fs::create_dir_all(&sock_dir).unwrap();
        let sock_path = sock_dir.join(crate::INDEX_FILE);
        let _listener = UnixListener::bind(&sock_path).unwrap();

        let sock_target = external_dir.path().join("target.sock");
        let _ext_listener = UnixListener::bind(&sock_target).unwrap();
        let sock_link_dir = snap_dir.path().join("ws-sock-link");
        fs::create_dir_all(&sock_link_dir).unwrap();
        let sock_link = sock_link_dir.join(crate::INDEX_FILE);
        symlink(&sock_target, &sock_link).unwrap();

        // Symlinked directory and symlinked device node.
        let dir_target = external_dir.path().join("target-dir");
        fs::create_dir_all(&dir_target).unwrap();
        let dir_link_dir = snap_dir.path().join("ws-dir-link");
        fs::create_dir_all(&dir_link_dir).unwrap();
        let dir_link = dir_link_dir.join(crate::INDEX_FILE);
        symlink(&dir_target, &dir_link).unwrap();

        let dev_link_dir = snap_dir.path().join("ws-dev-link");
        fs::create_dir_all(&dev_link_dir).unwrap();
        let dev_link = dev_link_dir.join(crate::INDEX_FILE);
        symlink(Path::new("/dev/zero"), &dev_link).unwrap();

        // Standalone scans containing only a direct FIFO or symlinked FIFO
        // must return NothingToMigrate without blocking.
        let fifo_only_root = tempfile::tempdir().unwrap();
        let fifo_only_state = tempfile::tempdir().unwrap();
        let fifo_only_ws = fifo_only_root.path().join("ws-only-fifo");
        fs::create_dir_all(&fifo_only_ws).unwrap();
        let fifo_only_path = fifo_only_ws.join(crate::INDEX_FILE);
        make_fifo(&fifo_only_path);
        assert_eq!(
            run_migration_bounded(
                fifo_only_root.path().to_path_buf(),
                fifo_only_state.path().to_path_buf(),
            ),
            LegacyMigrationOutcome::NothingToMigrate
        );
        assert!(!fifo_only_state.path().join(crate::STATE_FILE).exists());
        assert!(fs::symlink_metadata(&fifo_only_path).is_ok());

        let link_only_root = tempfile::tempdir().unwrap();
        let link_only_state = tempfile::tempdir().unwrap();
        let link_only_ws = link_only_root.path().join("ws-only-fifo-link");
        fs::create_dir_all(&link_only_ws).unwrap();
        let link_only_path = link_only_ws.join(crate::INDEX_FILE);
        symlink(&fifo_target, &link_only_path).unwrap();
        assert_eq!(
            run_migration_bounded(
                link_only_root.path().to_path_buf(),
                link_only_state.path().to_path_buf(),
            ),
            LegacyMigrationOutcome::NothingToMigrate
        );
        assert!(!link_only_state.path().join(crate::STATE_FILE).exists());

        // Mixed scan skips non-regular entries while migrating regular files
        // and symlinks to regular files.
        write_old_index(snap_dir.path(), "ws-good", &make_index("/good"));
        let target_index = external_dir.path().join("linked-index.json");
        fs::write(
            &target_index,
            serde_json::to_string_pretty(&make_index("/linked")).unwrap(),
        )
        .unwrap();
        let reg_link_dir = snap_dir.path().join("ws-reg-link");
        fs::create_dir_all(&reg_link_dir).unwrap();
        let reg_link = reg_link_dir.join(crate::INDEX_FILE);
        symlink(&target_index, &reg_link).unwrap();

        let outcome = run_migration_bounded(
            snap_dir.path().to_path_buf(),
            state_dir.path().to_path_buf(),
        );
        fs::set_permissions(&fifo_000_target, fs::Permissions::from_mode(0o600)).unwrap();
        assert_eq!(outcome, LegacyMigrationOutcome::Migrated);

        let sf = persist::load_state(state_dir.path()).unwrap().unwrap();
        let mut ws_ids: Vec<_> = sf.workspaces.iter().map(|w| w.ws_id.as_str()).collect();
        ws_ids.sort();
        assert_eq!(ws_ids, vec!["ws-good", "ws-reg-link"]);
        assert!(
            fs::symlink_metadata(snap_dir.path().join("ws-good").join(crate::INDEX_FILE)).is_err()
        );
        assert!(fs::symlink_metadata(&reg_link).is_err());
        assert!(target_index.is_file());
        for kept in [
            &fifo_path,
            &fifo_link,
            &fifo_000_link,
            &sock_path,
            &sock_link,
            &dir_link,
            &dev_link,
        ] {
            assert!(fs::symlink_metadata(kept).is_ok(), "missing {:?}", kept);
        }

        // Also exercise the TOCTOU backstop in read_legacy_index() directly.
        assert!(matches!(
            read_legacy_index(&fifo_link, true).unwrap(),
            LegacyIndexRead::Skip("non-regular file")
        ));
        assert!(matches!(
            read_legacy_index(&sock_link, true).unwrap(),
            LegacyIndexRead::Skip("non-regular file")
        ));
        assert!(matches!(
            read_legacy_index(&dev_link, true).unwrap(),
            LegacyIndexRead::Skip("non-regular file")
        ));
    }
}
