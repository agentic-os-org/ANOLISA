//! Phase 6.3: snapshot create / list / restore round-trip.

use std::io::Read;
use std::os::unix::process::CommandExt;
use std::process::Command;

use tempfile::tempdir;

use agent_memory::config::AppConfig;
use agent_memory::error::MemoryError;
use agent_memory::ns::{MountPoint, Namespace};
use agent_memory::service::MemoryService;

fn setup() -> (tempfile::TempDir, MemoryService) {
    let tmp = tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "snap-tester".into();
    cfg.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    cfg.memory.session.base_dir = tmp.path().join("__sessions__").to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    let svc = MemoryService::new(cfg).unwrap();
    (tmp, svc)
}

#[test]
fn snapshot_create_writes_archive_and_sidecar() {
    let (_tmp, svc) = setup();
    svc.write("notes/a.md", "alpha", false).unwrap();
    svc.write("notes/b.md", "beta", false).unwrap();

    let info = svc.mem_snapshot(Some("baseline")).unwrap();
    assert!(info.id.starts_with("snap_"));
    assert_eq!(info.name, "baseline");
    assert_eq!(info.backend, "tar.gz");
    assert!(info.size > 0);

    let snap_dir = svc.mount.meta_dir.join("snapshots");
    assert!(snap_dir.join(format!("{}.tar.gz", info.id)).exists());
    assert!(snap_dir.join(format!("{}.json", info.id)).exists());
}

#[test]
fn snapshot_list_orders_oldest_first() {
    let (_tmp, svc) = setup();
    let a = svc.mem_snapshot(Some("first")).unwrap();
    // Force a different timestamp; ULID monotonic suffices but be safe.
    std::thread::sleep(std::time::Duration::from_millis(10));
    let b = svc.mem_snapshot(Some("second")).unwrap();

    let list = svc.mem_snapshot_list().unwrap();
    assert_eq!(list.len(), 2);
    assert_eq!(list[0].id, a.id);
    assert_eq!(list[1].id, b.id);
}

#[test]
fn snapshot_restore_round_trips_files() {
    let (_tmp, svc) = setup();
    svc.write("doc.md", "v1 contents", false).unwrap();
    let snap = svc.mem_snapshot(None).unwrap();

    // Mutate after snapshot.
    svc.write("doc.md", "v2 contents OVERWRITTEN", true)
        .unwrap();
    svc.write("scratch/draft.md", "throwaway", false).unwrap();
    assert_eq!(svc.read("doc.md").unwrap(), "v2 contents OVERWRITTEN");

    svc.mem_snapshot_restore(&snap.id).unwrap();

    // Original file is back; post-snapshot files are gone.
    assert_eq!(svc.read("doc.md").unwrap(), "v1 contents");
    assert!(matches!(
        svc.read("scratch/draft.md"),
        Err(MemoryError::NotFound(_))
    ));
}

#[test]
fn snapshot_excludes_git_metadata_and_restore_preserves_live_history() {
    let (_tmp, svc) = setup();
    let git = svc.mount.root.join(".git");
    std::fs::create_dir_all(git.join("objects")).unwrap();
    std::fs::write(git.join("HEAD"), "snapshot-head").unwrap();
    std::fs::write(git.join("objects/base"), "base-commit").unwrap();
    svc.write("doc.md", "v1 contents", false).unwrap();

    let snap = svc.mem_snapshot(None).unwrap();
    let archive_path = svc
        .mount
        .meta_dir
        .join("snapshots")
        .join(format!("{}.tar.gz", snap.id));
    let gz = flate2::read::GzDecoder::new(std::fs::File::open(&archive_path).unwrap());
    let mut archive = tar::Archive::new(gz);
    let archived_paths: Vec<_> = archive
        .entries()
        .unwrap()
        .map(|entry| entry.unwrap().path().unwrap().into_owned())
        .collect();
    assert!(
        archived_paths.iter().all(|path| path
            .components()
            .next()
            .map(|c| c.as_os_str() != std::ffi::OsStr::new(".git"))
            .unwrap_or(true)),
        "snapshot archive must exclude .git: {archived_paths:?}"
    );

    // Post-snapshot live history must survive restore untouched.
    std::fs::write(git.join("HEAD"), "live-head").unwrap();
    std::fs::write(git.join("objects/post"), "post-commit").unwrap();
    svc.write("doc.md", "v2 contents", true).unwrap();

    svc.mem_snapshot_restore(&snap.id).unwrap();
    assert_eq!(svc.read("doc.md").unwrap(), "v1 contents");
    assert_eq!(
        std::fs::read_to_string(git.join("HEAD")).unwrap(),
        "live-head"
    );
    assert_eq!(
        std::fs::read_to_string(git.join("objects/post")).unwrap(),
        "post-commit"
    );
    assert_eq!(
        std::fs::read_to_string(git.join("objects/base")).unwrap(),
        "base-commit"
    );
}

#[test]
fn legacy_git_entries_are_ignored_by_restore_and_reclaim() {
    let cases: [(&str, Vec<(tar::EntryType, &str)>); 3] = [
        (
            "duplicate .git entries",
            vec![
                (tar::EntryType::Regular, "notes.md"),
                (tar::EntryType::Directory, ".git"),
                (tar::EntryType::Regular, ".git/HEAD"),
                (tar::EntryType::Regular, ".git/HEAD"),
            ],
        ),
        (
            "symlink inside .git",
            vec![
                (tar::EntryType::Regular, "notes.md"),
                (tar::EntryType::Symlink, ".git/hooks/pre-commit"),
            ],
        ),
        (
            "regular .git ancestor",
            vec![
                (tar::EntryType::Regular, "notes.md"),
                (tar::EntryType::Regular, ".git"),
                (tar::EntryType::Regular, ".git/HEAD"),
            ],
        ),
    ];
    for (label, entries) in cases {
        let (_tmp, svc) = setup();
        let git = svc.mount.root.join(".git");
        std::fs::create_dir_all(git.join("objects")).unwrap();
        std::fs::write(git.join("HEAD"), "live-head").unwrap();
        std::fs::write(git.join("objects/live"), "live-object").unwrap();
        let dir = svc.mount.meta_dir.join("snapshots");
        std::fs::create_dir_all(&dir).unwrap();
        write_archive_with_entries(&dir, "snap_LEG", &entries);
        std::fs::write(dir.join("snap_LEG.json"), b"{\"id\": \"snap_L").unwrap();
        age_file(&dir.join("snap_LEG.tar.gz"), 2 * 24 * 3600);
        age_file(&dir.join("snap_LEG.json"), 2 * 24 * 3600);

        let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
            &svc.mount,
            std::time::Duration::from_secs(24 * 3600),
        );
        assert_eq!(
            report.sidecars_repaired, 1,
            "{label}: legacy .git shape must count as restorable"
        );
        assert_eq!(
            report.archives_removed, 0,
            "{label}: restorable legacy archive must survive reclaim"
        );
        assert_eq!(
            svc.mem_snapshot_list().unwrap().len(),
            1,
            "{label}: repaired sidecar is listed"
        );

        svc.write("notes.md", "edited after snapshot", false)
            .unwrap();
        svc.mem_snapshot_restore("snap_LEG").unwrap();
        assert_eq!(
            svc.read("notes.md").unwrap(),
            "",
            "{label}: regular archive member is restored"
        );
        assert_eq!(
            std::fs::read_to_string(git.join("HEAD")).unwrap(),
            "live-head",
            "{label}: live git HEAD must remain untouched"
        );
        assert_eq!(
            std::fs::read_to_string(git.join("objects/live")).unwrap(),
            "live-object",
            "{label}: live git objects must remain untouched"
        );
    }
}

#[test]
fn git_file_mount_keeps_versioning_and_exclude() {
    let tmp = tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "snap-tester".into();
    cfg.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    cfg.memory.session.base_dir = tmp.path().join("__sessions__").to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.git.enabled = false;
    let svc = MemoryService::new(cfg.clone()).unwrap();
    let mount_root = svc.mount.root.clone();
    svc.write("doc.md", "v1", false).unwrap();
    let snap = svc.mem_snapshot(None).unwrap();
    drop(svc);

    let linked = tmp.path().join("linked-gitdir");
    let repo = git2::Repository::init(&linked).unwrap();
    let gitdir = repo.path().to_path_buf();
    drop(repo);
    let dotgit = mount_root.join(".git");
    if dotgit.exists() {
        if dotgit.is_dir() {
            std::fs::remove_dir_all(&dotgit).unwrap();
        } else {
            std::fs::remove_file(&dotgit).unwrap();
        }
    }
    std::fs::write(&dotgit, format!("gitdir: {}\n", gitdir.display())).unwrap();

    cfg.memory.git.enabled = true;
    cfg.memory.git.auto_commit = true;
    let svc = MemoryService::new(cfg).unwrap();
    svc.mem_snapshot_restore(&snap.id).unwrap();
    assert!(
        dotgit.is_file(),
        ".git file must be preserved across restore"
    );
    let exclude = std::fs::read_to_string(gitdir.join("info/exclude")).unwrap();
    assert!(
        exclude.lines().any(|line| line.trim() == ".anolisa/"),
        "resolved gitdir's info/exclude must keep .anolisa/ ignored: {exclude:?}"
    );
    let repo = git2::Repository::open(&mount_root).unwrap();
    let tree = repo.head().unwrap().peel_to_tree().unwrap();
    assert!(
        tree.get_name(".anolisa").is_none(),
        "git-file mount must keep versioning enabled and must not track .anolisa/"
    );
}

#[test]
fn restore_without_gitignore_keeps_anolisa_untracked() {
    let tmp = tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "snap-tester".into();
    cfg.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    cfg.memory.session.base_dir = tmp.path().join("__sessions__").to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.git.enabled = false;
    let svc = MemoryService::new(cfg.clone()).unwrap();
    svc.write("doc.md", "v1", false).unwrap();
    let snap = svc.mem_snapshot(None).unwrap();
    drop(svc);

    cfg.memory.git.enabled = true;
    cfg.memory.git.auto_commit = true;
    let svc = MemoryService::new(cfg).unwrap();
    svc.mem_snapshot_restore(&snap.id).unwrap();

    assert!(
        !svc.mount.root.join(".gitignore").exists(),
        "the snapshot carried no .gitignore, so restore removes the live one"
    );
    let repo = git2::Repository::open(&svc.mount.root).unwrap();
    let tree = repo.head().unwrap().peel_to_tree().unwrap();
    assert!(
        tree.get_name(".anolisa").is_none(),
        "restore auto-commit must not track .anolisa/ metadata"
    );
    let exclude = std::fs::read_to_string(svc.mount.root.join(".git/info/exclude")).unwrap();
    assert!(
        exclude.lines().any(|line| line.trim() == ".anolisa/"),
        ".git/info/exclude must keep .anolisa/ ignored across restores: {exclude:?}"
    );
}

#[test]
fn legacy_git_parent_traversal_is_skipped_without_escape() {
    let (tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();
    write_archive_with_entries(
        &dir,
        "snap_ESC",
        &[
            (tar::EntryType::Regular, "notes.md"),
            (tar::EntryType::Directory, ".git"),
            (tar::EntryType::Regular, ".git/../../escaped.md"),
        ],
    );
    std::fs::write(dir.join("snap_ESC.json"), b"{\"id\": \"snap_ESC").unwrap();
    svc.mem_snapshot_restore("snap_ESC").unwrap();
    assert!(
        !tmp.path().join("escaped.md").exists(),
        "root .git-prefixed traversal entry must not write outside the mount"
    );
    assert!(
        !svc.mount.root.join("escaped.md").exists(),
        "root .git-prefixed traversal entry must be skipped entirely"
    );
}

#[test]
fn restore_unknown_id_returns_not_found() {
    let (_tmp, svc) = setup();
    let err = svc.mem_snapshot_restore("snap_does_not_exist").unwrap_err();
    assert!(matches!(err, MemoryError::NotFound(_)));
}

#[test]
fn restore_and_reclaim_reject_non_regular_lock_paths() {
    for kind in ["symlink", "fifo", "directory"] {
        let (tmp, svc) = setup();
        svc.write("doc.md", "snapshot", false).unwrap();
        let snapshot = svc.mem_snapshot(None).unwrap();
        svc.write("doc.md", "live", true).unwrap();
        let lock_path = svc.mount.meta_dir.join(".restore.lock");
        std::fs::remove_file(&lock_path).unwrap();
        let outside = tmp.path().join("outside");
        std::fs::write(&outside, "untouched").unwrap();
        match kind {
            "symlink" => std::os::unix::fs::symlink(&outside, &lock_path).unwrap(),
            "fifo" => nix::unistd::mkfifo(&lock_path, nix::sys::stat::Mode::S_IRWXU).unwrap(),
            "directory" => std::fs::create_dir(&lock_path).unwrap(),
            _ => unreachable!(),
        }
        let staging = svc
            .mount
            .meta_dir
            .join(format!("snapshots/.{}.staging", snapshot.id));
        std::fs::create_dir(&staging).unwrap();
        std::fs::write(staging.join("active.md"), "in progress").unwrap();
        let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
            &svc.mount,
            std::time::Duration::ZERO,
        );
        assert_eq!(report.total_removed(), 0, "{kind}");
        assert!(svc.mem_snapshot_restore(&snapshot.id).is_err(), "{kind}");
        assert_eq!(svc.read("doc.md").unwrap(), "live", "{kind}");
        assert!(staging.join("active.md").exists(), "{kind}");
        assert_eq!(std::fs::read_to_string(&outside).unwrap(), "untouched");
        if kind == "directory" {
            std::fs::remove_dir(&lock_path).unwrap();
        } else {
            std::fs::remove_file(&lock_path).unwrap();
        }
        svc.mem_snapshot_restore(&snapshot.id).unwrap();
        assert_eq!(svc.read("doc.md").unwrap(), "snapshot");
    }
}

#[test]
fn restore_rejects_invalid_gzip_trailer_without_changing_live_files() {
    for truncate_trailer in [false, true] {
        let (_tmp, svc) = setup();
        svc.write("doc.md", "snapshot contents", false).unwrap();
        let snap = svc.mem_snapshot(None).unwrap();
        let archive_path = svc
            .mount
            .meta_dir
            .join("snapshots")
            .join(format!("{}.tar.gz", snap.id));
        let mut archive = std::fs::read(&archive_path).unwrap();
        if truncate_trailer {
            archive.truncate(archive.len() - 8);
        } else {
            let crc_offset = archive.len() - 8;
            archive[crc_offset] ^= 1;
        }
        std::fs::write(&archive_path, archive).unwrap();

        svc.write("doc.md", "live contents", true).unwrap();
        svc.write("new.md", "keep this file", false).unwrap();

        let result = svc.mem_snapshot_restore(&snap.id);
        assert!(
            result.is_err(),
            "restore must reject an invalid gzip trailer (truncated={truncate_trailer})"
        );
        assert_eq!(svc.read("doc.md").unwrap(), "live contents");
        assert_eq!(svc.read("new.md").unwrap(), "keep this file");
    }
}

#[test]
fn restore_rejects_corrupted_gzip_payload_without_changing_live_files() {
    use std::io::{Read, Write};

    let (_tmp, svc) = setup();
    svc.write("doc.md", "account balance: 100", false).unwrap();
    let snap = svc.mem_snapshot(None).unwrap();
    let archive_path = svc
        .mount
        .meta_dir
        .join("snapshots")
        .join(format!("{}.tar.gz", snap.id));
    let mut tar_bytes = Vec::new();
    flate2::read::GzDecoder::new(std::fs::File::open(&archive_path).unwrap())
        .read_to_end(&mut tar_bytes)
        .unwrap();

    // Stored DEFLATE blocks let us damage a payload byte without breaking
    // the stream structure; the gzip checksum must catch the corruption.
    let mut encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::none());
    encoder.write_all(&tar_bytes).unwrap();
    let mut archive = encoder.finish().unwrap();
    let marker = b"account balance: 100";
    let offset = archive
        .windows(marker.len())
        .position(|w| w == marker)
        .unwrap();
    archive[offset + marker.len() - 3] = b'9';
    std::fs::write(&archive_path, archive).unwrap();

    svc.write("doc.md", "live contents", true).unwrap();
    svc.write("new.md", "keep this file", false).unwrap();
    let result = svc.mem_snapshot_restore(&snap.id);
    assert!(
        result.is_err(),
        "corrupt restore returned {result:?}; current doc.md is {:?}",
        svc.read("doc.md")
    );
    assert_eq!(svc.read("doc.md").unwrap(), "live contents");
    assert_eq!(svc.read("new.md").unwrap(), "keep this file");
}

#[test]
fn restore_preserves_meta_dir_and_leaves_no_rollback_artefacts() {
    // Regression for B3: the old `delete all + move in` flow left the
    // mount empty for the duration of the move, and a crash there would
    // wipe user data. The new flow renames each top-level entry aside
    // under `.anolisa/.<id>.rollback.*` and retains them in trash after the
    // staging swap completes. This test verifies the happy path leaves
    // no rollback leftovers under .anolisa/.
    let (_tmp, svc) = setup();
    svc.write("doc.md", "v1", false).unwrap();
    svc.write("notes/inner.md", "deep", false).unwrap();
    // Place a marker inside .anolisa/ — restore must preserve it.
    let marker = svc.mount.meta_dir.join("audit.log");
    let marker_before = std::fs::read_to_string(&marker).unwrap_or_default();

    let snap = svc.mem_snapshot(None).unwrap();
    svc.write("doc.md", "v2", true).unwrap();
    svc.mem_snapshot_restore(&snap.id).unwrap();

    assert_eq!(svc.read("doc.md").unwrap(), "v1");
    // .anolisa/audit.log must still exist (meta dir untouched).
    let marker_after = std::fs::read_to_string(&marker).unwrap_or_default();
    assert!(
        marker_after.len() >= marker_before.len(),
        "audit.log shrank across restore"
    );

    // No `.<id>.rollback.*` leftovers under .anolisa/.
    let prefix = format!(".{}.rollback.", snap.id);
    let leftovers: Vec<_> = std::fs::read_dir(&svc.mount.meta_dir)
        .unwrap()
        .filter_map(|e| e.ok())
        .filter(|e| e.file_name().to_string_lossy().starts_with(&prefix))
        .collect();
    assert!(
        leftovers.is_empty(),
        "rollback artefacts not cleaned up: {:?}",
        leftovers.iter().map(|e| e.file_name()).collect::<Vec<_>>()
    );
}

#[test]
fn repeated_restore_preserves_every_displaced_tree() {
    let (_tmp, svc) = setup();
    svc.write("doc.md", "baseline", false).unwrap();
    svc.write("notes/a.md", "baseline", false).unwrap();
    let snapshot = svc.mem_snapshot(None).unwrap();
    let mut expected = Vec::new();

    for version in ["first", "second", "third"] {
        svc.write("doc.md", version, true).unwrap();
        svc.write("notes/a.md", version, true).unwrap();
        svc.write("new.md", version, false).unwrap();
        svc.mem_snapshot_restore(&snapshot.id).unwrap();
        assert_eq!(svc.read("doc.md").unwrap(), "baseline");
        assert_eq!(svc.read("notes/a.md").unwrap(), "baseline");
        assert!(!svc.mount.root.join("new.md").exists());

        expected.push(version.to_owned());
        let mut retained = Vec::new();
        for entry in std::fs::read_dir(svc.mount.meta_dir.join("trash")).unwrap() {
            let path = entry.unwrap().path();
            let content = std::fs::read_to_string(path.join("doc.md")).unwrap();
            assert_eq!(
                std::fs::read_to_string(path.join("notes/a.md")).unwrap(),
                content
            );
            assert_eq!(
                std::fs::read_to_string(path.join("new.md")).unwrap(),
                content
            );
            retained.push(content);
        }
        retained.sort();
        assert_eq!(retained, expected);
        let prefix = format!(".{}.rollback.", snapshot.id);
        assert!(
            std::fs::read_dir(&svc.mount.meta_dir)
                .unwrap()
                .all(|entry| {
                    !entry
                        .unwrap()
                        .file_name()
                        .to_string_lossy()
                        .starts_with(&prefix)
                })
        );
    }
}

#[test]
fn restore_preserves_legacy_rollback_files_and_directories() {
    // Each shape independently reproduces the old overwrite or ENOTEMPTY bug.
    for directory in [false, true] {
        let (_tmp, svc) = setup();
        let live_path = if directory { "notes/a.md" } else { "doc.md" };
        let leaf = if directory { "notes" } else { "doc.md" };
        svc.write(live_path, "baseline", false).unwrap();
        let snapshot = svc.mem_snapshot(None).unwrap();
        svc.write(live_path, "current", true).unwrap();
        let legacy = svc
            .mount
            .meta_dir
            .join(format!(".{}.rollback.{leaf}", snapshot.id));
        let saved_file = if directory {
            std::fs::create_dir(&legacy).unwrap();
            legacy.join("a.md")
        } else {
            legacy
        };
        std::fs::write(&saved_file, b"irreplaceable old data\0\xff").unwrap();

        let result = svc.mem_snapshot_restore(&snapshot.id);
        assert_eq!(
            std::fs::read(&saved_file).unwrap(),
            b"irreplaceable old data\0\xff",
            "legacy data changed (directory={directory})"
        );
        result.unwrap();
        assert_eq!(svc.read(live_path).unwrap(), "baseline");
        let trash = std::fs::read_dir(svc.mount.meta_dir.join("trash"))
            .unwrap()
            .next()
            .unwrap()
            .unwrap()
            .path();
        assert_eq!(
            std::fs::read_to_string(trash.join(live_path)).unwrap(),
            "current"
        );
    }
}

#[test]
fn unavailable_trash_preserves_separate_rollbacks_and_allows_retry() {
    let (_tmp, svc) = setup();
    svc.write("doc.md", "baseline", false).unwrap();
    svc.write("notes/a.md", "baseline", false).unwrap();
    let snapshot = svc.mem_snapshot(None).unwrap();
    let trash = svc.mount.meta_dir.join("trash");
    std::fs::write(&trash, "obstacle").unwrap();

    for version in ["first", "second"] {
        svc.write("doc.md", version, true).unwrap();
        svc.write("notes/a.md", version, true).unwrap();
        svc.mem_snapshot_restore(&snapshot.id).unwrap();
        assert_eq!(svc.read("doc.md").unwrap(), "baseline");
        assert_eq!(svc.read("notes/a.md").unwrap(), "baseline");
    }
    assert_eq!(std::fs::read_to_string(&trash).unwrap(), "obstacle");
    let prefix = format!(".{}.rollback.", snapshot.id);
    let rollbacks: Vec<_> = std::fs::read_dir(&svc.mount.meta_dir)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| {
            path.file_name()
                .unwrap()
                .to_string_lossy()
                .starts_with(&prefix)
        })
        .collect();
    assert_eq!(rollbacks.len(), 2);
    let mut saved = Vec::new();
    for path in &rollbacks {
        let content = std::fs::read(path.join("doc.md")).unwrap();
        assert_eq!(std::fs::read(path.join("notes/a.md")).unwrap(), content);
        saved.push(content);
    }
    saved.sort();
    assert_eq!(saved, [b"first".to_vec(), b"second".to_vec()]);

    std::fs::remove_file(&trash).unwrap();
    svc.write("doc.md", "third", true).unwrap();
    svc.mem_snapshot_restore(&snapshot.id).unwrap();
    assert_eq!(svc.read("doc.md").unwrap(), "baseline");
    let mut after: Vec<_> = rollbacks
        .iter()
        .map(|path| std::fs::read(path.join("doc.md")).unwrap())
        .collect();
    after.sort();
    assert_eq!(after, saved);
    let retained = std::fs::read_dir(&trash)
        .unwrap()
        .next()
        .unwrap()
        .unwrap()
        .path();
    assert_eq!(
        std::fs::read_to_string(retained.join("doc.md")).unwrap(),
        "third"
    );
}

#[test]
fn unavailable_rollback_directory_leaves_live_files_unchanged() {
    use std::os::unix::fs::PermissionsExt;
    if nix::unistd::geteuid().is_root() {
        return;
    }
    let (_tmp, svc) = setup();
    svc.write("doc.md", "baseline", false).unwrap();
    let snapshot = svc.mem_snapshot(None).unwrap();
    svc.write("doc.md", "live", true).unwrap();
    let permissions = std::fs::metadata(&svc.mount.meta_dir)
        .unwrap()
        .permissions();
    std::fs::set_permissions(&svc.mount.meta_dir, std::fs::Permissions::from_mode(0o555)).unwrap();
    let result = svc.mem_snapshot_restore(&snapshot.id);
    std::fs::set_permissions(&svc.mount.meta_dir, permissions).unwrap();
    let error = result.unwrap_err().to_string();
    assert!(error.contains("rollback"), "{error}");
    assert!(
        error.contains(svc.mount.meta_dir.to_str().unwrap()),
        "{error}"
    );
    assert_eq!(svc.read("doc.md").unwrap(), "live");
    assert!(
        !svc.mount
            .meta_dir
            .join(format!("snapshots/.{}.staging", snapshot.id))
            .exists()
    );
    svc.mem_snapshot_restore(&snapshot.id).unwrap();
    assert_eq!(svc.read("doc.md").unwrap(), "baseline");
}

#[test]
fn snapshot_excludes_meta_directory() {
    let (_tmp, svc) = setup();
    svc.write("note.md", "real", false).unwrap();
    let info = svc.mem_snapshot(None).unwrap();

    // Read the archive raw and verify .anolisa/ is not in it.
    let archive_path = svc
        .mount
        .meta_dir
        .join("snapshots")
        .join(format!("{}.tar.gz", info.id));
    let bytes = std::fs::read(&archive_path).unwrap();
    let gz = flate2::read::GzDecoder::new(std::io::Cursor::new(bytes));
    let mut tar = ::tar::Archive::new(gz);
    let entries: Vec<String> = tar
        .entries()
        .unwrap()
        .filter_map(|e| e.ok())
        .filter_map(|e| e.path().ok().map(|p| p.to_string_lossy().into_owned()))
        .collect();

    for path in &entries {
        assert!(
            !path.starts_with(".anolisa"),
            "snapshot leaked meta path: {path}"
        );
    }
}

#[test]
fn snapshot_restores_nested_readonly_directories() {
    use std::os::unix::fs::PermissionsExt;
    let (_tmp, svc) = setup();
    svc.write("reference/nested/guide.md", "saved reference", false)
        .unwrap();
    svc.mkdir("reference/empty").unwrap();
    for (dir, mode) in [
        ("reference/nested", 0o500),
        ("reference/empty", 0o555),
        ("reference", 0o555),
    ] {
        std::fs::set_permissions(
            svc.mount.root.join(dir),
            std::fs::Permissions::from_mode(mode),
        )
        .unwrap();
    }
    let snapshot = svc.mem_snapshot(Some("read-only references")).unwrap();
    std::fs::set_permissions(
        svc.mount.root.join("reference"),
        std::fs::Permissions::from_mode(0o755),
    )
    .unwrap();
    std::fs::set_permissions(
        svc.mount.root.join("reference/nested"),
        std::fs::Permissions::from_mode(0o755),
    )
    .unwrap();
    svc.write("reference/nested/guide.md", "new contents", true)
        .unwrap();
    let first = svc.mem_snapshot_restore(&snapshot.id);
    let result = first.and_then(|()| {
        svc.mem_snapshot_restore(&snapshot.id)?;
        svc.mem_snapshot_restore(&snapshot.id)
    });
    let modes: Vec<_> = ["reference", "reference/nested", "reference/empty"]
        .into_iter()
        .map(|p| {
            std::fs::metadata(svc.mount.root.join(p))
                .unwrap()
                .permissions()
                .mode()
                & 0o777
        })
        .collect();
    let content = svc.read("reference/nested/guide.md");
    // Restore write permission throughout this private fixture before checking
    // the result, so failed extractions and read-only trash can be removed.
    for entry in walkdir::WalkDir::new(_tmp.path())
        .into_iter()
        .filter_map(Result::ok)
    {
        if entry.file_type().is_dir() {
            std::fs::set_permissions(entry.path(), std::fs::Permissions::from_mode(0o755)).unwrap();
        }
    }
    assert!(result.is_ok(), "restore failed: {result:?}");
    assert_eq!(content.unwrap(), "saved reference");
    assert_eq!(modes, vec![0o555, 0o500, 0o555]);
}

#[test]
fn restore_removes_readonly_staging_left_by_an_interrupted_attempt() {
    use std::os::unix::fs::PermissionsExt;
    for mode in [0o500, 0o444, 0o644] {
        let (_tmp, svc) = setup();
        svc.write("doc.md", "saved", false).unwrap();
        let snapshot = svc.mem_snapshot(None).unwrap();
        svc.write("doc.md", "live", true).unwrap();
        let staging = svc
            .mount
            .meta_dir
            .join("snapshots")
            .join(format!(".{}.staging", snapshot.id));
        let nested = staging.join("reference/nested");
        std::fs::create_dir_all(&nested).unwrap();
        std::fs::write(nested.join("partial.md"), "interrupted").unwrap();
        for path in [&nested, &staging.join("reference")] {
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode)).unwrap();
        }
        let result = svc.mem_snapshot_restore(&snapshot.id);
        // Make a failing fixture removable before asserting, too.
        if staging.exists() {
            for path in [&staging.join("reference"), &nested] {
                std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o700)).unwrap();
            }
        }
        result.unwrap_or_else(|error| panic!("staging mode {mode:o}: {error}"));
        assert_eq!(svc.read("doc.md").unwrap(), "saved");
        assert!(!staging.exists());
    }
}

#[test]
fn failed_restore_cleans_readonly_staging_and_can_be_retried() {
    use std::os::unix::fs::PermissionsExt;
    if nix::unistd::geteuid().is_root() {
        return;
    }
    let (_tmp, svc) = setup();
    svc.write("reference/doc.md", "saved", false).unwrap();
    let reference = svc.mount.root.join("reference");
    std::fs::set_permissions(&reference, std::fs::Permissions::from_mode(0o555)).unwrap();
    let snapshot = svc.mem_snapshot(None).unwrap();
    std::fs::set_permissions(&reference, std::fs::Permissions::from_mode(0o755)).unwrap();
    svc.write("reference/doc.md", "live", true).unwrap();
    // The mount root must be writable to move live entries out of it.
    let permissions = std::fs::metadata(&svc.mount.root).unwrap().permissions();
    std::fs::set_permissions(&svc.mount.root, std::fs::Permissions::from_mode(0o555)).unwrap();
    let result = svc.mem_snapshot_restore(&snapshot.id);
    std::fs::set_permissions(&svc.mount.root, permissions).unwrap();
    assert!(result.is_err());
    assert_eq!(svc.read("reference/doc.md").unwrap(), "live");
    let staging = svc
        .mount
        .meta_dir
        .join("snapshots")
        .join(format!(".{}.staging", snapshot.id));
    assert!(
        !staging.exists(),
        "failed restore left read-only staging behind"
    );
    svc.mem_snapshot_restore(&snapshot.id).unwrap();
    let mode = std::fs::metadata(&reference).unwrap().permissions().mode() & 0o777;
    std::fs::set_permissions(&reference, std::fs::Permissions::from_mode(0o755)).unwrap();
    assert_eq!(svc.read("reference/doc.md").unwrap(), "saved");
    assert_eq!(mode, 0o555);
}

#[test]
fn corrupt_gzip_cleans_readonly_staging_before_retry() {
    use std::os::unix::fs::PermissionsExt;

    let (_tmp, svc) = setup();
    svc.write("reference/doc.md", "saved", false).unwrap();
    let reference = svc.mount.root.join("reference");
    std::fs::set_permissions(&reference, std::fs::Permissions::from_mode(0o555)).unwrap();
    let snapshot = svc.mem_snapshot(None).unwrap();
    std::fs::set_permissions(&reference, std::fs::Permissions::from_mode(0o755)).unwrap();
    svc.write("reference/doc.md", "live", true).unwrap();
    svc.write("new.md", "keep until successful restore", false)
        .unwrap();

    let snapshots = svc.mount.meta_dir.join("snapshots");
    let archive_path = snapshots.join(format!("{}.tar.gz", snapshot.id));
    let staging = snapshots.join(format!(".{}.staging", snapshot.id));
    let valid_archive = std::fs::read(&archive_path).unwrap();
    let mut damaged_archive = valid_archive.clone();
    let crc_offset = damaged_archive.len() - 8;
    damaged_archive[crc_offset] ^= 1;
    std::fs::write(&archive_path, damaged_archive).unwrap();

    let result = svc.mem_snapshot_restore(&snapshot.id);
    let staging_remained = staging.exists();
    // A broken cleanup must not leave an unremovable test fixture behind.
    for entry in walkdir::WalkDir::new(svc.mount.root.as_path())
        .into_iter()
        .filter_map(Result::ok)
    {
        if entry.file_type().is_dir() {
            std::fs::set_permissions(entry.path(), std::fs::Permissions::from_mode(0o755)).unwrap();
        }
    }
    let error = result.unwrap_err();
    assert!(
        error.to_string().contains("snapshot gzip validation"),
        "{error}"
    );
    assert!(
        !staging_remained,
        "gzip failure left read-only staging behind"
    );
    assert_eq!(svc.read("reference/doc.md").unwrap(), "live");
    assert_eq!(svc.read("new.md").unwrap(), "keep until successful restore");

    std::fs::write(&archive_path, valid_archive).unwrap();
    let result = svc.mem_snapshot_restore(&snapshot.id);
    let mode = std::fs::metadata(&reference).unwrap().permissions().mode() & 0o777;
    std::fs::set_permissions(&reference, std::fs::Permissions::from_mode(0o755)).unwrap();
    result.unwrap();
    assert_eq!(svc.read("reference/doc.md").unwrap(), "saved");
    assert_eq!(mode, 0o555);
    assert!(matches!(svc.read("new.md"), Err(MemoryError::NotFound(_))));
    assert!(!staging.exists());
}

#[test]
fn skipped_archive_directory_rejects_restore_without_replacing_live_content() {
    let (_tmp, svc) = setup();
    svc.write("doc.md", "live", false).unwrap();
    let snapshot = svc.mem_snapshot(None).unwrap();
    let archive = svc
        .mount
        .meta_dir
        .join("snapshots")
        .join(format!("{}.tar.gz", snapshot.id));
    let gz = flate2::write::GzEncoder::new(
        std::fs::File::create(archive).unwrap(),
        flate2::Compression::default(),
    );
    let mut tar = tar::Builder::new(gz);
    let mut header = tar::Header::new_gnu();
    header.set_entry_type(tar::EntryType::Directory);
    header.set_mode(0o755);
    header.set_size(0);
    // set_path rejects parent traversal, so construct the malformed archive
    // header directly. tar::Entry::unpack_in returns false for this entry.
    let path = b"discard/../reference";
    header.as_mut_bytes()[..path.len()].copy_from_slice(path);
    header.set_cksum();
    tar.append(&header, std::io::empty()).unwrap();
    tar.into_inner().unwrap().finish().unwrap();
    let error = svc.mem_snapshot_restore(&snapshot.id).unwrap_err();
    assert!(error.to_string().contains("skipped"), "{error}");
    assert_eq!(svc.read("doc.md").unwrap(), "live");
}

#[test]
fn failed_snapshot_removes_partial_archive() {
    let (_tmp, svc) = setup();
    svc.write("notes/a.md", "alpha", false).unwrap();

    // A symlink anywhere under the mount aborts `create_tarball` after the
    // partial archive has already been created, which is the error window
    // that used to leak `<id>.tar.gz.partial` on every attempt.
    let link = svc.mount.root.join("notes/escape");
    std::os::unix::fs::symlink("/etc/passwd", &link).unwrap();

    let snapshots = svc.mount.meta_dir.join("snapshots");
    let err = svc.mem_snapshot(Some("blocked")).unwrap_err();
    assert!(
        matches!(err, MemoryError::PathOutsideMount(_)),
        "unexpected error: {err:?}"
    );

    // `create_tarball` creates the directory, so a missing one here means the
    // attempt failed earlier than the window under test — and the count below
    // would assert nothing.
    assert!(
        snapshots.is_dir(),
        "the snapshot attempt should have created its directory"
    );
    assert_eq!(
        count_partials(&snapshots),
        0,
        "a failed snapshot left a .partial archive behind"
    );

    // The cleanup must not overshoot: once the cause is gone, the same store
    // still snapshots successfully and the result is listable.
    std::fs::remove_file(&link).unwrap();
    let info = svc.mem_snapshot(Some("after-fix")).unwrap();
    assert!(snapshots.join(format!("{}.tar.gz", info.id)).is_file());
    assert!(snapshots.join(format!("{}.json", info.id)).is_file());
    assert_eq!(svc.mem_snapshot_list().unwrap().len(), 1);
    assert_eq!(count_partials(&snapshots), 0);
}

fn count_partials(dir: &std::path::Path) -> usize {
    let entries = std::fs::read_dir(dir).expect("snapshots dir must be readable");
    entries
        .filter_map(|e| e.ok())
        .filter(|e| e.file_name().to_string_lossy().ends_with(".partial"))
        .count()
}

// ---- artefact reclaim (#9193) ----

use std::time::Duration;

fn age_file(path: &std::path::Path, secs_ago: i64) {
    // utimensat takes an absolute epoch timestamp; compute "now minus n"
    // so the caller's "N seconds ago" is relative to the test run, not 1970.
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    let mtime = nix::sys::time::TimeSpec::new(now - secs_ago, 0);
    nix::sys::stat::utimensat(
        None,
        path,
        &mtime,
        &mtime,
        nix::sys::stat::UtimensatFlags::NoFollowSymlink,
    )
    .unwrap();
}

fn sidecar_info(id: &str) -> agent_memory::snapshot::SnapshotInfo {
    agent_memory::snapshot::SnapshotInfo {
        id: id.to_string(),
        name: id.to_string(),
        created_at: "2026-01-01T00:00:00+00:00".into(),
        size: 1,
        backend: "tar.gz".into(),
    }
}

#[test]
fn reclaim_removes_stale_partial_and_keeps_young() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();
    let old = dir.join("snap_OLD.tar.gz.partial");
    let young = dir.join("snap_NEW.tar.gz.partial");
    std::fs::write(&old, b"junk").unwrap();
    std::fs::write(&young, b"junk").unwrap();
    age_file(&old, 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        agent_memory::snapshot::reclaim::DEFAULT_MIN_ARTIFACT_AGE,
    );
    assert_eq!(report.partials_removed, 1);
    assert_eq!(report.kept_young, 1);
    assert!(!old.exists());
    assert!(young.exists());
}

#[test]
fn reclaim_removes_sidecar_less_archive_but_not_complete_pair() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    // Complete pair: archive + parseable sidecar — must survive.
    let info = sidecar_info("snap_KEEP");
    write_valid_archive(&dir, "snap_KEEP", b"archive contents");
    std::fs::write(
        dir.join("snap_KEEP.json"),
        serde_json::to_string(&info).unwrap(),
    )
    .unwrap();
    age_file(&dir.join("snap_KEEP.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_KEEP.json"), 2 * 24 * 3600);

    // Sidecar-less archive, old — removed.
    std::fs::write(dir.join("snap_LOST.tar.gz"), b"archive").unwrap();
    age_file(&dir.join("snap_LOST.tar.gz"), 2 * 24 * 3600);

    // Sidecar-less archive, young — kept.
    std::fs::write(dir.join("snap_INFLIGHT.tar.gz"), b"archive").unwrap();

    // Orphan sidecar (no archive), old — removed.
    std::fs::write(
        dir.join("snap_GONE.json"),
        serde_json::to_string(&sidecar_info("snap_GONE")).unwrap(),
    )
    .unwrap();
    age_file(&dir.join("snap_GONE.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.archives_removed, 1);
    assert_eq!(report.sidecars_removed, 1);
    assert_eq!(report.kept_young, 1); // snap_INFLIGHT
    assert!(dir.join("snap_KEEP.tar.gz").exists());
    assert!(dir.join("snap_KEEP.json").exists());
    assert!(!dir.join("snap_LOST.tar.gz").exists());
    assert!(dir.join("snap_INFLIGHT.tar.gz").exists());
    assert!(!dir.join("snap_GONE.json").exists());
}

#[test]
fn reclaim_removes_invalid_archives_with_parseable_sidecars() {
    for kind in [
        "not_gzip",
        "zero_bytes",
        "truncated",
        "bad_crc",
        "parent_traversal",
    ] {
        let (_tmp, svc) = setup();
        svc.write("live.md", "unchanged", false).unwrap();
        let dir = svc.mount.meta_dir.join("snapshots");
        std::fs::create_dir_all(&dir).unwrap();
        let id = "snap_BAD";
        let archive = dir.join(format!("{id}.tar.gz"));
        let sidecar = dir.join(format!("{id}.json"));
        write_valid_archive(&dir, id, b"snapshot contents");
        match kind {
            "not_gzip" => std::fs::write(&archive, b"not a gzip stream").unwrap(),
            "zero_bytes" => std::fs::write(&archive, b"").unwrap(),
            "truncated" => {
                let mut bytes = std::fs::read(&archive).unwrap();
                bytes.truncate(bytes.len() - 4);
                std::fs::write(&archive, bytes).unwrap();
            }
            "bad_crc" => {
                let mut bytes = std::fs::read(&archive).unwrap();
                let crc_offset = bytes.len() - 8;
                bytes[crc_offset] ^= 0xff;
                std::fs::write(&archive, bytes).unwrap();
            }
            "parent_traversal" => {
                write_archive_with_entry(&dir, id, tar::EntryType::Regular, "../escape");
            }
            _ => unreachable!(),
        }
        std::fs::write(&sidecar, serde_json::to_vec(&sidecar_info(id)).unwrap()).unwrap();

        assert_eq!(svc.mem_snapshot_list().unwrap().len(), 1, "{kind}");
        assert!(svc.mem_snapshot_restore(id).is_err(), "{kind}");
        assert_eq!(svc.read("live.md").unwrap(), "unchanged", "{kind}");

        let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
            &svc.mount,
            Duration::from_secs(24 * 3600),
        );
        assert_eq!(report.total_removed(), 0, "{kind}: young pair survives");
        assert!(archive.exists() && sidecar.exists(), "{kind}");

        age_file(&archive, 2 * 24 * 3600);
        age_file(&sidecar, 2 * 24 * 3600);
        let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
            &svc.mount,
            Duration::from_secs(24 * 3600),
        );
        assert_eq!(report.archives_removed, 1, "{kind}");
        assert_eq!(report.invalid_archives_removed, 1, "{kind}");
        assert_eq!(report.sidecars_removed, 1, "{kind}");
        assert_eq!(report.removal_failures, 0, "{kind}");
        assert_eq!(report.sidecars_repaired, 0, "{kind}");
        assert!(!archive.exists() && !sidecar.exists(), "{kind}");
        assert!(svc.mem_snapshot_list().unwrap().is_empty(), "{kind}");
        assert_eq!(svc.read("live.md").unwrap(), "unchanged", "{kind}");

        let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
            &svc.mount,
            Duration::from_secs(24 * 3600),
        );
        assert_eq!(report, Default::default(), "{kind}: repeat sweep is idle");
    }
}

#[test]
fn reclaim_keeps_valid_pairs_including_empty_snapshots() {
    for empty in [false, true] {
        let (_tmp, svc) = setup();
        if !empty {
            svc.write("notes.md", "snapshot contents", false).unwrap();
        }
        let snapshot = svc.mem_snapshot(Some("keep this label")).unwrap();
        let dir = svc.mount.meta_dir.join("snapshots");
        let archive = dir.join(format!("{}.tar.gz", snapshot.id));
        let sidecar = dir.join(format!("{}.json", snapshot.id));
        let original_sidecar = std::fs::read(&sidecar).unwrap();
        age_file(&archive, 2 * 24 * 3600);
        age_file(&sidecar, 2 * 24 * 3600);

        let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
            &svc.mount,
            Duration::from_secs(24 * 3600),
        );
        assert_eq!(report, Default::default());
        assert_eq!(std::fs::read(&sidecar).unwrap(), original_sidecar);
        assert_eq!(svc.mem_snapshot_list().unwrap()[0].name, "keep this label");
        svc.write("after.md", "after snapshot", false).unwrap();
        svc.mem_snapshot_restore(&snapshot.id).unwrap();
        assert!(matches!(
            svc.read("after.md"),
            Err(MemoryError::NotFound(_))
        ));
        if !empty {
            assert_eq!(svc.read("notes.md").unwrap(), "snapshot contents");
        }
    }
}

#[test]
fn reclaim_preserves_unreadable_archives_at_mount_open() {
    use std::os::unix::fs::PermissionsExt;

    if nix::unistd::geteuid().is_root() {
        return;
    }
    for corrupt_sidecar in [false, true] {
        let (_tmp, svc) = setup();
        svc.write("notes.md", "backup contents", false).unwrap();
        let snapshot = svc.mem_snapshot(None).unwrap();
        svc.mem_snapshot_restore(&snapshot.id).unwrap();
        let dir = svc.mount.meta_dir.join("snapshots");
        let archive = dir.join(format!("{}.tar.gz", snapshot.id));
        let sidecar = dir.join(format!("{}.json", snapshot.id));
        let archive_bytes = std::fs::read(&archive).unwrap();
        let permissions = std::fs::metadata(&archive).unwrap().permissions();
        if corrupt_sidecar {
            std::fs::write(&sidecar, b"{truncated").unwrap();
        }
        let sidecar_bytes = std::fs::read(&sidecar).unwrap();
        age_file(&archive, 2 * 24 * 3600);
        age_file(&sidecar, 2 * 24 * 3600);
        std::fs::set_permissions(&archive, std::fs::Permissions::from_mode(0o000)).unwrap();
        assert_eq!(
            std::fs::read(&archive).unwrap_err().kind(),
            std::io::ErrorKind::PermissionDenied
        );
        let config = svc.config.clone();
        drop(svc);

        let svc = MemoryService::new(config.clone()).unwrap();
        assert!(
            archive.exists(),
            "an unreadable backup must survive startup"
        );
        assert_eq!(std::fs::read(&sidecar).unwrap(), sidecar_bytes);
        let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
            &svc.mount,
            Duration::from_secs(24 * 3600),
        );
        assert_eq!(report.validation_failures, 1);
        assert_eq!(report.total_removed(), 0);
        assert_eq!(report.invalid_archives_removed, 0);
        assert_eq!(report.sidecars_repaired, 0);
        assert_eq!(report.removal_failures, 0);
        std::fs::set_permissions(&archive, permissions).unwrap();
        assert_eq!(std::fs::read(&archive).unwrap(), archive_bytes);
        drop(svc);

        let svc = MemoryService::new(config).unwrap();
        assert_eq!(svc.mem_snapshot_list().unwrap().len(), 1);
        svc.write("notes.md", "live contents", true).unwrap();
        svc.mem_snapshot_restore(&snapshot.id).unwrap();
        assert_eq!(svc.read("notes.md").unwrap(), "backup contents");
    }
}

#[test]
fn reclaim_keeps_young_sidecar_after_discarding_invalid_archive() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();
    let archive = dir.join("snap_BAD.tar.gz");
    let sidecar = dir.join("snap_BAD.json");
    std::fs::write(&archive, b"not gzip").unwrap();
    std::fs::write(
        &sidecar,
        serde_json::to_vec(&sidecar_info("snap_BAD")).unwrap(),
    )
    .unwrap();
    age_file(&archive, 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.invalid_archives_removed, 1);
    assert_eq!(report.total_removed(), 1);
    assert_eq!(report.kept_young, 1);
    assert!(sidecar.exists());
    assert!(svc.mem_snapshot_list().unwrap().is_empty());

    age_file(&sidecar, 2 * 24 * 3600);
    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.sidecars_removed, 1);
    assert!(!sidecar.exists());
}

#[test]
fn reclaim_removes_stale_sidecar_when_archive_is_a_directory() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    let archive = dir.join("snap_DIR.tar.gz");
    let sidecar = dir.join("snap_DIR.json");
    std::fs::create_dir_all(&archive).unwrap();
    std::fs::write(archive.join("unrelated.txt"), b"preserve").unwrap();
    std::fs::write(
        &sidecar,
        serde_json::to_vec(&sidecar_info("snap_DIR")).unwrap(),
    )
    .unwrap();
    age_file(&archive, 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.total_removed(), 0);
    assert!(sidecar.exists(), "the sidecar has its own age guard");

    age_file(&sidecar, 2 * 24 * 3600);
    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.sidecars_removed, 1);
    assert_eq!(report.archives_removed, 0);
    assert_eq!(report.removal_failures, 0);
    assert!(!sidecar.exists());
    assert!(svc.mem_snapshot_list().unwrap().is_empty());
    assert_eq!(
        std::fs::read(archive.join("unrelated.txt")).unwrap(),
        b"preserve"
    );
}

#[test]
fn snapshot_list_requires_the_sidecar_to_name_its_own_archive() {
    let (_tmp, svc) = setup();
    let snap = svc.mem_snapshot(Some("original")).unwrap();
    let dir = svc.mount.meta_dir.join("snapshots");
    let original = dir.join(format!("{}.json", snap.id));
    let copy = dir.join("snap_OTHER.json");
    std::fs::copy(&original, &copy).unwrap();

    let listed = svc.mem_snapshot_list().unwrap();
    assert_eq!(listed.len(), 1);
    assert_eq!(listed[0].id, snap.id);
    std::fs::remove_file(original).unwrap();
    assert!(svc.mem_snapshot_list().unwrap().is_empty());
    assert!(copy.exists(), "listing must not mutate the sidecars");
}

#[test]
fn snapshot_list_excludes_missing_or_non_regular_archives() {
    for kind in ["missing", "directory", "symlink", "fifo"] {
        let (tmp, svc) = setup();
        let dir = svc.mount.meta_dir.join("snapshots");
        std::fs::create_dir_all(&dir).unwrap();
        let archive = dir.join("snap_BAD.tar.gz");
        match kind {
            "missing" => {}
            "directory" => std::fs::create_dir(&archive).unwrap(),
            "symlink" => {
                let outside = tmp.path().join("outside.tar.gz");
                std::fs::write(&outside, b"untouched").unwrap();
                std::os::unix::fs::symlink(outside, &archive).unwrap();
            }
            "fifo" => nix::unistd::mkfifo(&archive, nix::sys::stat::Mode::S_IRWXU).unwrap(),
            _ => unreachable!(),
        }
        let sidecar = dir.join("snap_BAD.json");
        std::fs::write(
            &sidecar,
            serde_json::to_vec(&sidecar_info("snap_BAD")).unwrap(),
        )
        .unwrap();
        assert!(svc.mem_snapshot_list().unwrap().is_empty(), "{kind}");
        assert!(sidecar.exists(), "listing must not delete metadata");
    }
}

#[test]
fn reclaim_sweep_at_mount_open_does_not_block_or_delete_live_data() {
    let tmp = tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "reclaim-open-tester".into();
    cfg.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    cfg.memory.session.base_dir = tmp.path().join("__sessions__").to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    // Seed the snapshots dir before the first open: an old orphan partial,
    // an old orphan sidecar, and a complete pair. Default config has reclaim
    // enabled, so opening the service must sweep the orphans while leaving
    // the complete pair — and all user files — untouched.
    let dir = tmp
        .path()
        .join("user-reclaim-open-tester/.anolisa/snapshots");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("snap_ORPH.tar.gz.partial"), b"junk").unwrap();
    age_file(&dir.join("snap_ORPH.tar.gz.partial"), 2 * 24 * 3600);
    std::fs::write(dir.join("snap_GONE.json"), b"{}").unwrap();
    age_file(&dir.join("snap_GONE.json"), 2 * 24 * 3600);
    let stale_write = dir.with_file_name(".memory-write-crashed.tmp");
    std::fs::write(&stale_write, b"unpublished write").unwrap();
    age_file(&stale_write, 2 * 24 * 3600);
    write_valid_archive(&dir, "snap_KEEP", b"archive contents");
    std::fs::write(
        dir.join("snap_KEEP.json"),
        serde_json::to_string(&sidecar_info("snap_KEEP")).unwrap(),
    )
    .unwrap();
    age_file(&dir.join("snap_KEEP.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_KEEP.json"), 2 * 24 * 3600);
    std::fs::write(dir.join("snap_BAD.tar.gz"), b"not gzip").unwrap();
    std::fs::write(
        dir.join("snap_BAD.json"),
        serde_json::to_vec(&sidecar_info("snap_BAD")).unwrap(),
    )
    .unwrap();
    age_file(&dir.join("snap_BAD.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_BAD.json"), 2 * 24 * 3600);

    let svc = MemoryService::new(cfg).unwrap();
    svc.write("note.md", "survives", false).unwrap();
    assert_eq!(svc.read("note.md").unwrap(), "survives");
    assert!(!stale_write.exists());
    assert!(!dir.join("snap_ORPH.tar.gz.partial").exists());
    assert!(!dir.join("snap_GONE.json").exists());
    assert!(dir.join("snap_KEEP.tar.gz").exists());
    assert!(dir.join("snap_KEEP.json").exists());
    assert!(!dir.join("snap_BAD.tar.gz").exists());
    assert!(!dir.join("snap_BAD.json").exists());
    let list = svc.mem_snapshot_list().unwrap();
    assert_eq!(list.len(), 1);
    assert_eq!(list[0].id, "snap_KEEP");
}

#[test]
fn reclaim_disabled_config_leaves_artifacts() {
    let tmp = tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "reclaim-off-tester".into();
    cfg.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    cfg.memory.session.base_dir = tmp.path().join("__sessions__").to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.snapshot_reclaim.enabled = false;
    let svc = MemoryService::new(cfg).unwrap();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();
    let old = dir.join("snap_X.tar.gz.partial");
    std::fs::write(&old, b"junk").unwrap();
    age_file(&old, 2 * 24 * 3600);

    // Re-open: sweep disabled, artefact survives.
    drop(svc);
    let mut cfg2 = AppConfig::default();
    cfg2.global.user_id = "reclaim-off-tester".into();
    cfg2.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    cfg2.memory.session.base_dir = tmp.path().join("__sessions__").to_string_lossy().into();
    cfg2.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg2.memory.snapshot_reclaim.enabled = false;
    let svc2 = MemoryService::new(cfg2).unwrap();
    assert!(
        svc2.mount
            .meta_dir
            .join("snapshots")
            .join("snap_X.tar.gz.partial")
            .exists()
    );
}

#[test]
fn reclaim_repairs_truncated_sidecar_from_intact_archive() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    // Intact archive + truncated sidecar (simulating a crash mid
    // write_sidecar): the archive is a valid gzip+tar snapshot, so the
    // sweep must repair the sidecar rather than remove either file.
    write_valid_archive(&dir, "snap_FIX", b"archive contents");
    std::fs::write(dir.join("snap_FIX.json"), b"{\"id\": \"snap_").unwrap();
    age_file(&dir.join("snap_FIX.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_FIX.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.sidecars_repaired, 1);
    assert_eq!(report.archives_removed, 0);
    assert!(dir.join("snap_FIX.tar.gz").exists());

    // The repaired sidecar must parse and round-trip through list/restore.
    let list = svc.mem_snapshot_list().unwrap();
    assert_eq!(list.len(), 1);
    assert_eq!(list[0].id, "snap_FIX");
    assert_eq!(list[0].name, "snap_FIX");
    assert_eq!(list[0].backend, "tar.gz");
    assert!(list[0].size > 0);
}

#[test]
fn reclaim_keeps_truncated_sidecar_pair_below_age_guard() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("snap_YOUNG.tar.gz"), b"archive-bytes").unwrap();
    std::fs::write(dir.join("snap_YOUNG.json"), b"{\"id\": \"snap_").unwrap();

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.sidecars_repaired, 0);
    assert_eq!(report.kept_young, 1);
    assert!(dir.join("snap_YOUNG.tar.gz").exists());
    assert!(dir.join("snap_YOUNG.json").exists());
}

#[test]
fn reclaim_just_past_the_age_guard_is_reclaimed_and_just_below_is_kept() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();
    // `older_than` removes when age >= min_age. Age the two artefacts a
    // minute apart around the guard so both outcomes are stable regardless
    // of the milliseconds the test spends between aging and sweeping.
    let over = dir.join("snap_OVER.tar.gz.partial");
    let under = dir.join("snap_UNDER.tar.gz.partial");
    std::fs::write(&over, b"junk").unwrap();
    std::fs::write(&under, b"junk").unwrap();
    age_file(&over, 24 * 3600 + 60);
    age_file(&under, 24 * 3600 - 60);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.partials_removed, 1);
    assert_eq!(report.kept_young, 1);
    assert!(!over.exists());
    assert!(under.exists());
}

#[test]
fn config_validate_rejects_sub_minute_reclaim_age() {
    let mut cfg = AppConfig::default();
    cfg.memory.snapshot_reclaim.min_artifact_age_secs = 0;
    assert!(
        cfg.validate().is_err(),
        "age guard of 0 must be rejected: it is the only protection an \
         in-flight snapshot in another process has"
    );
    cfg.memory.snapshot_reclaim.min_artifact_age_secs = 59;
    assert!(cfg.validate().is_err());
    cfg.memory.snapshot_reclaim.min_artifact_age_secs = 60;
    assert!(cfg.validate().is_ok());
}

#[test]
fn reclaim_removes_stale_staging_dir_and_keeps_young_one() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    // A stale staging dir with content (as a crashed restore leaves it),
    // a young staging dir (a restore in flight in another process), and an
    // unrelated directory that is not a snapshot artefact at all.
    let stale = dir.join(".snap_DEAD.staging");
    let young = dir.join(".snap_LIVE.staging");
    let unrelated = dir.join("not-a-staging-dir");
    std::fs::create_dir_all(stale.join("notes/inner")).unwrap();
    std::fs::write(stale.join("notes/inner/deep.md"), b"extracted").unwrap();
    std::fs::create_dir_all(&young).unwrap();
    std::fs::create_dir_all(&unrelated).unwrap();
    std::fs::write(unrelated.join("keep.md"), b"stays").unwrap();
    age_file(&stale, 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.staging_dirs_removed, 1);
    assert_eq!(report.kept_young, 1); // the young staging dir
    assert!(!stale.exists());
    assert!(young.exists());
    assert!(unrelated.join("keep.md").exists());
}

#[test]
fn reclaim_staging_dir_around_the_age_guard() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();
    let over = dir.join(".snap_OVER.staging");
    let under = dir.join(".snap_UNDER.staging");
    std::fs::create_dir_all(&over).unwrap();
    std::fs::create_dir_all(&under).unwrap();
    age_file(&over, 24 * 3600 + 60);
    age_file(&under, 24 * 3600 - 60);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.staging_dirs_removed, 1);
    assert_eq!(report.kept_young, 1);
    assert!(!over.exists());
    assert!(under.exists());
}

#[test]
fn reclaim_removes_readonly_staging_dirs() {
    use std::os::unix::fs::PermissionsExt;
    // Mirrors restore_tarball's own read-only staging shapes
    // (`restore_removes_readonly_staging_left_by_an_interrupted_attempt`):
    // a crashed extraction reproduces archived directory modes, so stale
    // staging can contain 0o500/0o444/0o555 directories whose files cannot
    // be unlinked without the staging-mode grant `remove_restore_staging`
    // performs. Each mode must come out removed, not stuck in
    // `removal_failures`.
    for mode in [0o500, 0o444, 0o555] {
        let (_tmp, svc) = setup();
        let dir = svc.mount.meta_dir.join("snapshots");
        std::fs::create_dir_all(&dir).unwrap();
        let stale = dir.join(".snap_RO.staging");
        let nested = stale.join("reference/nested");
        std::fs::create_dir_all(&nested).unwrap();
        std::fs::write(nested.join("partial.md"), b"extracted").unwrap();
        for path in [&nested, &stale.join("reference")] {
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode)).unwrap();
        }
        age_file(&stale, 2 * 24 * 3600);

        let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
            &svc.mount,
            Duration::from_secs(24 * 3600),
        );
        assert_eq!(
            report.staging_dirs_removed, 1,
            "staging mode {mode:o} must be removed"
        );
        assert_eq!(report.removal_failures, 0, "staging mode {mode:o}");
        assert!(!stale.exists());
    }
}

/// A real (gzip + tar, one regular entry) archive for repair tests: the
/// shape `create_tarball` writes, small enough to validate quickly.
fn write_valid_archive(dir: &std::path::Path, id: &str, content: &[u8]) {
    let gz = flate2::write::GzEncoder::new(
        std::fs::File::create(dir.join(format!("{id}.tar.gz"))).unwrap(),
        flate2::Compression::default(),
    );
    let mut tar = tar::Builder::new(gz);
    let mut header = tar::Header::new_gnu();
    header.set_entry_type(tar::EntryType::Regular);
    header.set_mode(0o644);
    header.set_size(content.len() as u64);
    tar.append_data(&mut header, "notes.md", content).unwrap();
    tar.into_inner().unwrap().finish().unwrap();
}

/// A well-formed gzip+tar archive whose single entry has the given type
/// and path — the shapes `restore_tarball` refuses but a structural
/// gzip/tar check alone would accept.
fn write_archive_with_entry(dir: &std::path::Path, id: &str, ty: tar::EntryType, path: &str) {
    let gz = flate2::write::GzEncoder::new(
        std::fs::File::create(dir.join(format!("{id}.tar.gz"))).unwrap(),
        flate2::Compression::default(),
    );
    let mut tar = tar::Builder::new(gz);
    let mut header = tar::Header::new_gnu();
    header.set_entry_type(ty);
    header.set_mode(0o777);
    header.set_size(0);
    if ty == tar::EntryType::Link || ty == tar::EntryType::Symlink {
        header.set_link_name("/etc/passwd").unwrap();
    }
    // set_path rejects parent traversal, so construct the malformed entry
    // name directly — same technique as
    // skipped_archive_directory_rejects_restore_without_replacing_live_content.
    let bytes = path.as_bytes();
    header.as_mut_bytes()[..bytes.len()].copy_from_slice(bytes);
    header.set_cksum();
    tar.append(&header, std::io::empty()).unwrap();
    tar.into_inner().unwrap().finish().unwrap();
}

/// A symlinked sidecar must never be read or written through. The planted
/// link points outside the mount; an unanchored repair path would be an
/// arbitrary-file-overwrite primitive (the sweep writes attacker-chosen
/// JSON to the link target). The anchored read refuses the symlink, so
/// the archive is discarded and the link and the outside victim are
/// untouched.
#[test]
fn reclaim_does_not_follow_a_symlinked_sidecar() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    let outside = tempfile::tempdir().unwrap();
    let victim = outside.path().join("victim_authorized_keys");
    std::fs::write(&victim, b"ssh-ed25519 AAAAC3Nz the-real-key user@host\n").unwrap();

    write_valid_archive(&dir, "snap_EVIL", b"not really an archive");
    #[cfg(unix)]
    std::os::unix::fs::symlink(&victim, dir.join("snap_EVIL.json")).unwrap();
    age_file(&dir.join("snap_EVIL.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_EVIL.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );

    // The victim must be byte-identical: no repair write ever reached it.
    assert_eq!(
        std::fs::read(&victim).unwrap(),
        b"ssh-ed25519 AAAAC3Nz the-real-key user@host\n".to_vec()
    );
    // The archive is gone (its only sidecar was a link, which reads as
    // absent through the anchored probe); the link itself must survive —
    // the sweep never removes names it cannot classify as its own regular
    // artefacts.
    assert!(
        !dir.join("snap_EVIL.tar.gz").exists(),
        "an archive whose sidecar is a symlink must be treated as sidecar-less"
    );
    assert!(dir.join("snap_EVIL.json").is_symlink());
    let _ = report;
}

/// A `*.json` *directory* next to a like-named archive must not reach the
/// repair path (a plain read would fail with EISDIR and a plain write
/// would fail too); the archive is sidecar-less from the anchored view.
#[test]
fn reclaim_treats_a_directory_named_like_a_sidecar_as_absent() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(dir.join("snap_D.json")).unwrap();
    write_valid_archive(&dir, "snap_D", b"payload");
    age_file(&dir.join("snap_D.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_D.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.sidecars_repaired, 0);
    assert_eq!(report.removal_failures, 0);
    assert!(!dir.join("snap_D.tar.gz").exists());
    assert!(dir.join("snap_D.json").is_dir());
}

/// A corrupt archive with a truncated sidecar must not be "repaired" into
/// an advertised, unrestorable snapshot — that entry would be listed
/// forever, fail every restore, and be reclaimed by no rule. The
/// validator rejects it, so the archive is removed and the entry never
/// appears in the list; the truncated sidecar is then orphaned and
/// removed too.
#[test]
fn reclaim_deletes_a_corrupt_archive_instead_of_fabricating_a_sidecar() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    std::fs::write(dir.join("snap_JUNK.tar.gz"), vec![0u8; 4096]).unwrap();
    std::fs::write(dir.join("snap_JUNK.json"), b"{\"id\": \"snap_JU").unwrap();
    age_file(&dir.join("snap_JUNK.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_JUNK.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.sidecars_repaired, 0);
    assert!(!dir.join("snap_JUNK.tar.gz").exists());
    // The sweep's orphan-sidecar pass runs after the archive pass, so the
    // truncated sidecar is already orphaned within this same sweep and is
    // removed with it.
    assert!(!dir.join("snap_JUNK.json").exists());

    // A second sweep is a no-op — no immortal, advertised, unrestorable
    // entry, and nothing left to trip later.
    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.total_removed() + report.sidecars_repaired, 0);
    assert!(svc.mem_snapshot_list().unwrap().is_empty());
}

/// A valid archive with a truncated sidecar is still repaired end-to-end:
/// validation passes, the fabricated sidecar parses, restore succeeds.
#[test]
fn reclaim_repairs_only_when_the_archive_is_truly_restorable() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    write_valid_archive(&dir, "snap_OK", b"precious backup");
    std::fs::write(dir.join("snap_OK.json"), b"{\"id\": \"snap_").unwrap();
    age_file(&dir.join("snap_OK.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_OK.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.sidecars_repaired, 1);
    assert_eq!(report.removal_failures, 0);

    // The repaired sidecar must survive restore, not just list.
    let list = svc.mem_snapshot_list().unwrap();
    assert_eq!(list.len(), 1);
    assert_eq!(list[0].id, "snap_OK");
    svc.write("live.md", "live", false).unwrap();
    svc.mem_snapshot_restore("snap_OK").unwrap();
    assert_eq!(svc.read("notes.md").unwrap(), "precious backup");
}

/// A well-formed gzip+tar archive whose entries `restore_tarball` refuses
/// (symlink/hardlink types, `..` traversal paths) is structurally valid
/// but unrestorable. Repairing its truncated sidecar would advertise a
/// snapshot that lists forever and fails every restore, so the validator
/// must reject it: the archive is deleted, the sidecar is orphaned and
/// removed in the same sweep, and nothing is advertised.
#[test]
fn reclaim_deletes_a_structurally_valid_but_unrestorable_archive() {
    for (label, ty, path) in [
        ("symlink", tar::EntryType::Symlink, "notes.md"),
        ("hardlink", tar::EntryType::Link, "notes.md"),
        ("traversal", tar::EntryType::Regular, "../escape"),
    ] {
        let (_tmp, svc) = setup();
        let dir = svc.mount.meta_dir.join("snapshots");
        std::fs::create_dir_all(&dir).unwrap();

        write_archive_with_entry(&dir, "snap_LNK", ty, path);
        std::fs::write(dir.join("snap_LNK.json"), b"{\"id\": \"snap_L").unwrap();
        age_file(&dir.join("snap_LNK.tar.gz"), 2 * 24 * 3600);
        age_file(&dir.join("snap_LNK.json"), 2 * 24 * 3600);

        let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
            &svc.mount,
            Duration::from_secs(24 * 3600),
        );
        assert_eq!(
            report.sidecars_repaired, 0,
            "{label}: an unrestorable archive must not be repaired"
        );
        assert!(
            !dir.join("snap_LNK.tar.gz").exists(),
            "{label}: the archive must be deleted, not advertised"
        );
        assert!(
            !dir.join("snap_LNK.json").exists(),
            "{label}: the orphaned sidecar must go in the same sweep"
        );
        assert!(
            svc.mem_snapshot_list().unwrap().is_empty(),
            "{label}: nothing may be advertised"
        );
    }
}

/// An archive whose sidecar is a symlink is tampering, not a crash
/// leftover: the anchored probe reports the link as a path violation, so
/// the discarded pair is reported as `tampered_pairs` — an operator has
/// to be able to tell "someone planted links in my snapshots dir" from
/// an ordinary sidecar-less reclaim. It must not be folded into
/// `removal_failures`: the archive removal itself succeeded, so that
/// counter must keep meaning "an attempt failed".
#[test]
fn reclaim_counts_a_symlinked_sidecar_as_tampered() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    write_valid_archive(&dir, "snap_TAMP", b"precious backup");
    let outside = tempfile::tempdir().unwrap();
    #[cfg(unix)]
    std::os::unix::fs::symlink(outside.path().join("victim"), dir.join("snap_TAMP.json")).unwrap();
    age_file(&dir.join("snap_TAMP.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_TAMP.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.archives_removed, 1, "the pair is discarded");
    assert_eq!(
        report.tampered_pairs, 1,
        "tampering must be distinguishable from an ordinary reclaim"
    );
    assert_eq!(
        report.removal_failures, 0,
        "the archive removal succeeded; removal_failures must stay 0"
    );
    assert!(dir.join("snap_TAMP.json").is_symlink());
}

/// The repair path stages its replacement as a hidden
/// `.memory-write-*.tmp` file next to the archives; a hard kill between
/// staging and publication leaves one behind, and no user-facing listing
/// ever shows it. The sweeper must reclaim it once it ages past the
/// guard — and only those, not an unrelated `.tmp` someone else placed
/// there.
#[test]
fn reclaim_removes_orphaned_atomic_write_tempfiles_only() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    std::fs::write(dir.join(".memory-write-abc123.tmp"), b"half-written").unwrap();
    std::fs::write(dir.join("unrelated.tmp"), b"not ours").unwrap();
    age_file(&dir.join(".memory-write-abc123.tmp"), 2 * 24 * 3600);
    age_file(&dir.join("unrelated.tmp"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.partials_removed, 1, "only our own staging names");
    assert!(dir.join("unrelated.tmp").exists(), "foreign names stay");
    assert!(!dir.join(".memory-write-abc123.tmp").exists());
}

#[test]
fn reclaim_removes_stale_meta_write_tempfiles_without_snapshots() {
    let (_tmp, svc) = setup();
    let dir = &svc.mount.meta_dir;
    assert!(!dir.join("snapshots").exists());

    let stale = dir.join(".memory-write-stale.tmp");
    let recent = dir.join(".memory-write-recent.tmp");
    let unrelated = dir.join("unrelated.tmp");
    for path in [&stale, &recent, &unrelated] {
        std::fs::write(path, b"contents").unwrap();
    }
    age_file(&stale, 2 * 24 * 3600);
    age_file(&unrelated, 2 * 24 * 3600);

    let matching_dir = dir.join(".memory-write-directory.tmp");
    std::fs::create_dir(&matching_dir).unwrap();
    age_file(&matching_dir, 2 * 24 * 3600);
    let matching_link = dir.join(".memory-write-link.tmp");
    std::os::unix::fs::symlink(&unrelated, &matching_link).unwrap();

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.partials_removed, 1);
    assert_eq!(report.kept_young, 1);
    assert_eq!(report.removal_failures, 0);
    assert!(!stale.exists());
    assert!(recent.is_file());
    assert!(unrelated.is_file());
    assert!(matching_dir.is_dir());
    assert!(matching_link.is_symlink());
}

/// A gzip+tar archive with arbitrary entries (type + path per entry), for
/// shapes where a single entry is not enough — duplicates and prefix
/// collisions are pair-wise properties.
fn write_archive_with_entries(dir: &std::path::Path, id: &str, entries: &[(tar::EntryType, &str)]) {
    let gz = flate2::write::GzEncoder::new(
        std::fs::File::create(dir.join(format!("{id}.tar.gz"))).unwrap(),
        flate2::Compression::default(),
    );
    let mut tar = tar::Builder::new(gz);
    for (ty, path) in entries {
        let mut header = tar::Header::new_gnu();
        header.set_entry_type(*ty);
        // Directories need the execute bit or the extracted tree is
        // untraversable (unpack_dir applies the header mode), which fails
        // any read-back through it on a non-root run.
        header.set_mode(if *ty == tar::EntryType::Directory {
            0o755
        } else {
            0o644
        });
        header.set_size(0);
        // set_path rejects parent traversal and unusual components, so
        // construct entry names directly — same technique as
        // write_archive_with_entry.
        let bytes = path.as_bytes();
        header.as_mut_bytes()[..bytes.len()].copy_from_slice(bytes);
        header.set_cksum();
        tar.append(&header, std::io::empty()).unwrap();
    }
    tar.into_inner().unwrap().finish().unwrap();
}

/// `unpack_in` only *skips* entries whose name contains a `..` component;
/// `./notes.md` and `/notes.md` have those components dropped and are
/// re-rooted into staging, so restore accepts them. The validator must
/// accept them too — a sweep that deleted such an archive would destroy a
/// restorable backup (the destructive case the gate's strictness was
/// called out for). Repaired sidecar, archive survives.
#[test]
fn reclaim_repairs_archives_whose_entries_restore_accepts_dot_and_root_forms() {
    for (label, path) in [("curdir", "./notes.md"), ("rootdir", "/notes.md")] {
        let (_tmp, svc) = setup();
        let dir = svc.mount.meta_dir.join("snapshots");
        std::fs::create_dir_all(&dir).unwrap();

        write_archive_with_entry(&dir, "snap_DOT", tar::EntryType::Regular, path);
        std::fs::write(dir.join("snap_DOT.json"), b"{\"id\": \"snap_D").unwrap();
        age_file(&dir.join("snap_DOT.tar.gz"), 2 * 24 * 3600);
        age_file(&dir.join("snap_DOT.json"), 2 * 24 * 3600);

        let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
            &svc.mount,
            Duration::from_secs(24 * 3600),
        );
        assert_eq!(
            report.sidecars_repaired, 1,
            "{label}: restore accepts this archive, so the sidecar is repaired"
        );
        assert_eq!(
            report.archives_removed, 0,
            "{label}: a restorable archive must not be deleted"
        );
        assert!(dir.join("snap_DOT.tar.gz").exists(), "{label}: survives");
        assert_eq!(
            svc.mem_snapshot_list().unwrap().len(),
            1,
            "{label}: the repaired snapshot is advertised"
        );
    }
}

/// A zero-entry archive (what `create_tarball` writes for an empty mount)
/// whose sidecar was truncated is repaired, not deleted: the validator
/// deliberately accepts it, so deleting it would destroy a legitimate
/// backup of an empty workspace.
#[test]
fn reclaim_repairs_a_zero_entry_archive() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    let gz = flate2::write::GzEncoder::new(
        std::fs::File::create(dir.join("snap_EMPTY.tar.gz")).unwrap(),
        flate2::Compression::default(),
    );
    tar::Builder::new(gz)
        .into_inner()
        .unwrap()
        .finish()
        .unwrap();
    std::fs::write(dir.join("snap_EMPTY.json"), b"{\"id\": \"snap_E").unwrap();
    age_file(&dir.join("snap_EMPTY.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_EMPTY.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(
        report.sidecars_repaired, 1,
        "an empty archive is a valid backup of an empty mount"
    );
    assert_eq!(report.archives_removed, 0);
    assert!(dir.join("snap_EMPTY.tar.gz").exists());
    assert_eq!(svc.mem_snapshot_list().unwrap().len(), 1);
}

/// A duplicate entry name: `restore_tarball` extracts with overwrite
/// disabled, so the second extraction fails and the restore errors. The
/// shared gate must refuse such an archive so its sidecar is never
/// repaired — otherwise the snapshot would list forever and fail every
/// restore.
#[test]
fn reclaim_deletes_an_archive_with_duplicate_entry_names() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    write_archive_with_entries(
        &dir,
        "snap_DUP",
        &[
            (tar::EntryType::Regular, "notes.md"),
            (tar::EntryType::Regular, "notes.md"),
        ],
    );
    std::fs::write(dir.join("snap_DUP.json"), b"{\"id\": \"snap_D").unwrap();
    age_file(&dir.join("snap_DUP.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_DUP.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(report.sidecars_repaired, 0, "restore refuses duplicates");
    assert!(
        !dir.join("snap_DUP.tar.gz").exists(),
        "deleted, not repaired"
    );
    assert!(
        svc.mem_snapshot_list().unwrap().is_empty(),
        "nothing may be advertised"
    );
}

/// A regular file entry followed by an entry under it as a directory
/// (`a` then `a/b`): extraction fails with ENOTDIR once `a` exists as a
/// file, so restore refuses the archive and the gate must too.
#[test]
fn reclaim_deletes_an_archive_with_a_file_dir_prefix_collision() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    write_archive_with_entries(
        &dir,
        "snap_COL",
        &[
            (tar::EntryType::Regular, "a"),
            (tar::EntryType::Regular, "a/b"),
        ],
    );
    std::fs::write(dir.join("snap_COL.json"), b"{\"id\": \"snap_C").unwrap();
    age_file(&dir.join("snap_COL.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_COL.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(
        report.sidecars_repaired, 0,
        "restore fails on the file/dir collision"
    );
    assert!(
        !dir.join("snap_COL.tar.gz").exists(),
        "deleted, not repaired"
    );
    assert!(
        svc.mem_snapshot_list().unwrap().is_empty(),
        "nothing may be advertised"
    );
}

/// The same collision in the other order — a directory entry followed by
/// a path under it extracted as a regular file (`a/` then `a/b` as a
/// file) collides just as hard, and the reverse-containment check must
/// refuse it: nothing may advertise an archive whose restore dies
/// mid-extraction.
#[test]
fn reclaim_deletes_an_archive_with_a_dir_file_path_collision() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    write_archive_with_entries(
        &dir,
        "snap_REV",
        &[
            (tar::EntryType::Directory, "a"),
            (tar::EntryType::Regular, "a/b"),
            (tar::EntryType::Regular, "a"),
        ],
    );
    std::fs::write(dir.join("snap_REV.json"), b"{\"id\": \"snap_R").unwrap();
    age_file(&dir.join("snap_REV.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_REV.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(
        report.sidecars_repaired, 0,
        "the file `a` collides with dir `a`"
    );
    assert!(
        !dir.join("snap_REV.tar.gz").exists(),
        "deleted, not repaired"
    );
}

/// The populated-only refusal shape, validator side: `a/b` as a regular
/// file followed by `a` as another regular file never collides through the
/// files/dirs sets — only the populated set (check 4b) refuses it. Without
/// that set the sweep would repair and advertise a snapshot restore
/// refuses, a user-visible snapshot that can never restore.
#[test]
fn reclaim_deletes_an_archive_with_a_populated_subtree_collision() {
    let (_tmp, svc) = setup();
    let dir = svc.mount.meta_dir.join("snapshots");
    std::fs::create_dir_all(&dir).unwrap();

    write_archive_with_entries(
        &dir,
        "snap_POP",
        &[
            (tar::EntryType::Regular, "a/b"),
            (tar::EntryType::Regular, "a"),
        ],
    );
    std::fs::write(dir.join("snap_POP.json"), b"{\"id\": \"snap_P").unwrap();
    age_file(&dir.join("snap_POP.tar.gz"), 2 * 24 * 3600);
    age_file(&dir.join("snap_POP.json"), 2 * 24 * 3600);

    let report = agent_memory::snapshot::reclaim::reclaim_artifacts(
        &svc.mount,
        Duration::from_secs(24 * 3600),
    );
    assert_eq!(
        report.sidecars_repaired, 0,
        "restore refuses `a` over the extracted subtree at a/b"
    );
    assert!(
        !dir.join("snap_POP.tar.gz").exists(),
        "deleted, not repaired"
    );
    assert!(
        svc.mem_snapshot_list().unwrap().is_empty(),
        "nothing may be advertised"
    );
}

/// The restore side of the shared gate, refused shapes: each archive must
/// fail `mem_snapshot_restore` — the gate lives in restore too, and these
/// tests pin that half of the "validator and restore cannot disagree"
/// property (deleting `gate.admit` from restore's loop used to leave the
/// whole suite green).
#[test]
fn restore_refuses_the_gate_shapes_the_sweep_deletes() {
    for (label, entries) in [
        (
            "duplicate regular entries",
            vec![
                (tar::EntryType::Regular, "notes.md"),
                (tar::EntryType::Regular, "notes.md"),
            ],
        ),
        // Refusal carried solely by the populated set (check 4b): both
        // mutations of the set show up here.
        (
            "file then a path under it",
            vec![
                (tar::EntryType::Regular, "a"),
                (tar::EntryType::Regular, "a/b"),
            ],
        ),
        (
            "populated subtree then a regular at its name",
            vec![
                (tar::EntryType::Directory, "a/b"),
                (tar::EntryType::Regular, "a"),
            ],
        ),
        (
            "dir then a regular at its name",
            vec![
                (tar::EntryType::Directory, "a"),
                (tar::EntryType::Regular, "a"),
            ],
        ),
    ] {
        let (_tmp, svc) = setup();
        let dir = svc.mount.meta_dir.join("snapshots");
        std::fs::create_dir_all(&dir).unwrap();
        write_archive_with_entries(&dir, "snap_GA", &entries);
        std::fs::write(dir.join("snap_GA.json"), b"{\"id\": \"snap_G").unwrap();
        let err = svc.mem_snapshot_restore("snap_GA").unwrap_err();
        assert!(
            err.to_string().contains("duplicate entry")
                || err.to_string().contains("collides")
                || err.to_string().contains("ancestor"),
            "{label}: unexpected refusal: {err}"
        );
    }
}

/// The gate must accept exactly what extraction accepts: GNU tar's
/// child-before-parent directory order, duplicate directory entries, a
/// directory landing over an already-created subtree, a `./` entry that
/// is not first, and empty-normalised names. Each shape restores `Ok`
/// and the content reads back — the "do not delete what restore accepts"
/// property pinned from the restore side.
#[test]
fn restore_accepts_directory_orders_and_dotted_forms_extraction_tolerates() {
    let depth_first = vec![
        (tar::EntryType::Regular, "project/src/main.rs"),
        (tar::EntryType::Directory, "project/src"),
        (tar::EntryType::Regular, "project/config/app.toml"),
        (tar::EntryType::Directory, "project/config"),
        (tar::EntryType::Directory, "project"),
    ];
    let admitted: [(&str, Vec<(tar::EntryType, &str)>); 5] = [
        // Depth-first ordering: child directories before their parents —
        // the shape `find -depth | tar --no-recursion -T -` produces and
        // the deferred-directory pass deliberately supports.
        ("child dirs before parent", depth_first),
        (
            "dir over existing subtree",
            vec![
                (tar::EntryType::Regular, "a/b"),
                (tar::EntryType::Directory, "a"),
            ],
        ),
        // Duplicate directory entries and a dir entry over an existing
        // subtree: `unpack_dir` tolerates both.
        (
            "duplicate directory entries",
            vec![
                (tar::EntryType::Directory, "d"),
                (tar::EntryType::Directory, "d"),
                (tar::EntryType::Regular, "d/f.md"),
            ],
        ),
        // A `./` entry after a regular file normalises to nothing and
        // extracts nothing; it must not collide with anything.
        (
            "root entry not first",
            vec![
                (tar::EntryType::Regular, "first.md"),
                (tar::EntryType::Directory, "./"),
            ],
        ),
        (
            "dir entry under a prior dir",
            vec![
                (tar::EntryType::Directory, "a"),
                (tar::EntryType::Directory, "a/b"),
                (tar::EntryType::Regular, "a/b/c.md"),
            ],
        ),
    ];
    // Each shape's own regular-file paths, read back after restore:
    // `write_archive_with_entries` writes empty files, so a successful
    // `svc.read` of the shape's leaf files both proves the tree is
    // traversable (the M1 mode class) and pins content round-trips per
    // shape.
    let read_back: [(&str, &[&str]); 5] = [
        (
            "child dirs before parent",
            &["project/src/main.rs", "project/config/app.toml"],
        ),
        ("dir over existing subtree", &["a/b"]),
        ("duplicate directory entries", &["d/f.md"]),
        ("root entry not first", &["first.md"]),
        ("dir entry under a prior dir", &["a/b/c.md"]),
    ];
    for ((label, entries), (read_label, paths)) in admitted.iter().zip(read_back.iter()) {
        assert_eq!(label, read_label, "read-back table drifted from the shapes");
        let (_tmp, svc) = setup();
        let dir = svc.mount.meta_dir.join("snapshots");
        std::fs::create_dir_all(&dir).unwrap();
        write_archive_with_entries(&dir, "snap_ACC", entries);
        std::fs::write(dir.join("snap_ACC.json"), b"{\"id\": \"snap_A").unwrap();
        svc.write("live.md", "live", false).unwrap();
        svc.mem_snapshot_restore("snap_ACC")
            .unwrap_or_else(|e| panic!("{label}: restore must succeed: {e}"));
        for path in paths.iter() {
            assert_eq!(
                svc.read(path)
                    .unwrap_or_else(|e| panic!("{label}: read {path}: {e}")),
                "",
                "{label}: {path} must read back through the restored tree"
            );
        }
    }
}

#[test]
fn snapshot_gzip_finish_failure_is_not_published() {
    const CHILD_BASE: &str = "AGENT_MEMORY_SNAPSHOT_LIMIT_TEST_BASE";
    if let Some(base) = std::env::var_os(CHILD_BASE) {
        let mount = MountPoint::ensure(
            Namespace::user("limit-test").unwrap(),
            std::path::Path::new(&base),
        )
        .unwrap();

        let result = agent_memory::snapshot::create(&mount, Some("limited"));
        assert!(result.is_err(), "incomplete gzip was published: {result:?}");
        assert!(agent_memory::snapshot::list(&mount).unwrap().is_empty());
        assert_eq!(
            std::fs::read_dir(mount.meta_dir.join("snapshots"))
                .unwrap()
                .count(),
            0,
            "failed snapshot must not retain a partial file, archive or sidecar"
        );
        println!("snapshot-gzip-child-completed");
        return;
    }

    let tmp = tempdir().unwrap();
    let mount = MountPoint::ensure(Namespace::user("limit-test").unwrap(), tmp.path()).unwrap();
    let mut state = 0x1234_5678_u32;
    // Stay below flate2's 32 KiB buffer so the EFBIG fault lands in gzip
    // finalization, rather than an earlier tar append. The direct snapshot API
    // also avoids indexing/audit writes under this child's small file limit.
    let contents: Vec<u8> = (0..8192)
        .map(|_| {
            state ^= state << 13;
            state ^= state >> 17;
            state ^= state << 5;
            state as u8
        })
        .collect();
    std::fs::write(mount.root.join("original.bin"), &contents).unwrap();

    let mut child = Command::new(std::env::current_exe().unwrap());
    child
        .args([
            "--exact",
            "snapshot_gzip_finish_failure_is_not_published",
            "--nocapture",
        ])
        .env(CHILD_BASE, tmp.path());
    // A separate process keeps the file limit and signal disposition away
    // from concurrently running tests. SIG_IGN turns EFBIG into an IO error.
    // SAFETY: the pre-exec closure calls only non-allocating libc signal and
    // resource-limit functions, with stack-owned valid pointers, between fork
    // and exec. It never calls Rust logging or acquires a user-space lock.
    unsafe {
        child.pre_exec(|| {
            nix::libc::signal(nix::libc::SIGXFSZ, nix::libc::SIG_IGN);
            let mut previous = nix::libc::rlimit {
                rlim_cur: 0,
                rlim_max: 0,
            };
            if nix::libc::getrlimit(nix::libc::RLIMIT_FSIZE, &mut previous) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            let limit = nix::libc::rlimit {
                rlim_cur: 1024.min(previous.rlim_max),
                rlim_max: previous.rlim_max,
            };
            if nix::libc::setrlimit(nix::libc::RLIMIT_FSIZE, &limit) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let output = child.output().unwrap();
    assert!(
        String::from_utf8_lossy(&output.stdout).contains("snapshot-gzip-child-completed"),
        "regression child did not execute: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(
        output.status.success(),
        "snapshot failure regression child failed:\n{}\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        std::fs::read(mount.root.join("original.bin")).unwrap(),
        contents
    );
}

#[test]
fn snapshot_finishes_gzip_and_restores_binary_contents() {
    let (_tmp, svc) = setup();
    let contents: Vec<u8> = (0..8192).map(|i| (i % 256) as u8).collect();
    let original = svc.mount.root.join("original.bin");
    std::fs::write(&original, &contents).unwrap();
    let info = svc.mem_snapshot(Some("complete gzip")).unwrap();
    let archive = svc
        .mount
        .meta_dir
        .join("snapshots")
        .join(format!("{}.tar.gz", info.id));
    let bytes = std::fs::read(archive).unwrap();
    assert_eq!(info.size, bytes.len() as u64);
    // Reading to EOF also validates the gzip trailer; iterating tar entries
    // alone may stop at the tar end marker before consuming the trailer.
    flate2::read::GzDecoder::new(bytes.as_slice())
        .read_to_end(&mut Vec::new())
        .unwrap();
    std::fs::write(&original, b"changed").unwrap();
    svc.mem_snapshot_restore(&info.id).unwrap();
    assert_eq!(std::fs::read(original).unwrap(), contents);
}

#[test]
fn snapshot_read_failure_removes_partial_archive() {
    use std::os::unix::fs::PermissionsExt;
    if nix::unistd::geteuid().is_root() {
        return;
    }
    let (_tmp, svc) = setup();
    svc.write("unreadable.md", "keep this memory", false)
        .unwrap();
    let path = svc.mount.root.join("unreadable.md");
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o000)).unwrap();
    let result = svc.mem_snapshot(None);
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
    assert!(result.is_err());
    assert_eq!(svc.read("unreadable.md").unwrap(), "keep this memory");
    // Check all entries, not just .partial files, to catch accidental publication.
    assert_eq!(
        std::fs::read_dir(svc.mount.meta_dir.join("snapshots"))
            .unwrap()
            .count(),
        0
    );
}
