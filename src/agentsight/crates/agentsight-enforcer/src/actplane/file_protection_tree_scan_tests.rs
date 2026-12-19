use std::fs;
use std::os::unix::fs::{MetadataExt, symlink};
use std::path::PathBuf;

use agentsight_enforcement_protocol::FileProtectionTargetKind;
use uuid::Uuid;

use super::super::file_protection_policy::NormalizedFileProtectionExclusion;
use super::*;

struct Fixture {
    root: PathBuf,
}

impl Fixture {
    fn new() -> Self {
        let root =
            PathBuf::from("/dev/shm").join(format!("fp-tree-scan-{}", Uuid::new_v4().simple()));
        fs::create_dir_all(root.join("tree/nested/deeper")).expect("tree fixture");
        fs::create_dir(root.join("outside")).expect("outside fixture");
        fs::write(root.join("tree/nested/deeper/secret"), b"fixture").expect("secret fixture");
        Self { root }
    }

    fn tree(&self) -> PathBuf {
        self.root.join("tree")
    }

    fn target(
        &self,
        exclusions: Vec<(&str, FileProtectionExclusionKind)>,
    ) -> NormalizedFileProtectionTarget {
        let tree = self.tree();
        NormalizedFileProtectionTarget {
            path: tree.to_str().expect("UTF-8 fixture").into(),
            kind: FileProtectionTargetKind::DirectoryTree,
            delete: false,
            ordinary_write: false,
            read: true,
            exclusions: exclusions
                .into_iter()
                .map(|(relative, kind)| NormalizedFileProtectionExclusion {
                    path: tree.join(relative).to_str().expect("UTF-8 fixture").into(),
                    kind,
                })
                .collect(),
        }
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.root);
    }
}

#[test]
fn single_link_tree_and_symlinked_outside_links_are_accepted() {
    let fixture = Fixture::new();
    fs::write(fixture.root.join("outside/linked"), b"outside").expect("outside file");
    fs::hard_link(
        fixture.root.join("outside/linked"),
        fixture.root.join("outside/linked-twice"),
    )
    .expect("outside-only hard link");
    // Symlinks are not followed, so an outside multi-link file stays out of scope.
    symlink(fixture.root.join("outside"), fixture.tree().join("escape")).expect("symlink");
    let files = scan(
        &fixture.target(vec![]),
        &fixture.tree(),
        MAX_SCANNED_ENTRIES,
    )
    .expect("single-link tree must be accepted");
    let secret = fs::metadata(fixture.tree().join("nested/deeper/secret")).expect("secret");
    assert_eq!(
        files,
        [(userspace_dev_to_kernel(secret.dev()), secret.ino())].into(),
        "only in-scope regular files are recorded, never symlink targets"
    );
}

#[test]
fn excluded_entries_are_not_recorded_as_protected_identities() {
    let fixture = Fixture::new();
    fs::write(fixture.tree().join("public"), b"public").expect("excluded file");
    let files = scan(
        &fixture.target(vec![
            ("public", FileProtectionExclusionKind::ExactEntry),
            ("nested", FileProtectionExclusionKind::DirectorySubtree),
        ]),
        &fixture.tree(),
        MAX_SCANNED_ENTRIES,
    )
    .expect("tree with exclusions");
    assert!(files.is_empty(), "{files:?}");
}

#[test]
fn hard_linked_descendant_is_rejected_with_its_path() {
    let fixture = Fixture::new();
    let secret = fixture.tree().join("nested/deeper/secret");
    fs::hard_link(&secret, fixture.root.join("outside/alias")).expect("outside alias");
    let error = scan(
        &fixture.target(vec![]),
        &fixture.tree(),
        MAX_SCANNED_ENTRIES,
    )
    .expect_err("outside alias must reject apply");
    let message = error.to_string();
    assert!(message.contains("2 hard links"), "{message}");
    assert!(message.contains("nested/deeper/secret"), "{message}");
}

#[test]
fn exclusions_exempt_hard_linked_entries_with_their_scope() {
    let fixture = Fixture::new();
    let secret = fixture.tree().join("nested/deeper/secret");
    fs::hard_link(&secret, fixture.root.join("outside/alias")).expect("outside alias");
    for exclusion in [
        ("nested", FileProtectionExclusionKind::DirectorySubtree),
        (
            "nested/deeper/secret",
            FileProtectionExclusionKind::ExactEntry,
        ),
    ] {
        scan(
            &fixture.target(vec![exclusion]),
            &fixture.tree(),
            MAX_SCANNED_ENTRIES,
        )
        .expect("excluded entry is outside the read scope");
    }
    // An exact directory exclusion leaves its descendants protected.
    scan(
        &fixture.target(vec![("nested", FileProtectionExclusionKind::ExactEntry)]),
        &fixture.tree(),
        MAX_SCANNED_ENTRIES,
    )
    .expect_err("descendants of an exact directory exclusion stay in scope");
}

#[test]
fn write_preflight_uses_held_target_not_enforcer_paths_and_honors_alias_exclusions() {
    use super::super::{file_protection_resolver::open_held, preexisting_maps};
    use std::os::fd::AsRawFd;

    let fixture = Fixture::new();
    fs::create_dir_all(fixture.tree().join("cache")).unwrap();
    fs::write(fixture.tree().join("cache/public"), vec![0; 4096]).unwrap();
    fs::write(fixture.tree().join("nested/deeper/secret"), vec![0; 4096]).unwrap();
    fs::hard_link(
        fixture.tree().join("nested/deeper/secret"),
        fixture.root.join("outside/alias"),
    )
    .unwrap();
    let root = fs::File::open(&fixture.root).unwrap();
    let held = open_held(&root, "/tree").unwrap();
    let mut target = fixture.target(vec![]);
    // 目标根不同于当前进程的根：这个路径在 enforcer 视图中不存在。
    target.path = "/tree".into();
    target.read = false;
    target.ordinary_write = true;
    target.exclusions = vec![NormalizedFileProtectionExclusion {
        path: "/tree/cache".into(),
        kind: FileProtectionExclusionKind::DirectorySubtree,
    }];
    let entries = preexisting_maps::structured_write_entries(&target, &held).unwrap();
    let pid = std::process::id() as i32;
    let excluded = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(fixture.tree().join("cache/public"))
        .unwrap();
    preexisting_maps::reject_preexisting_write_access(pid, &entries).unwrap();
    let alias = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(fixture.root.join("outside/alias"))
        .unwrap();
    assert!(matches!(
        preexisting_maps::reject_preexisting_write_access(pid, &entries),
        Err(BackendError::PreexistingWritableFd { .. })
    ));
    // SAFETY: 映射有效文件的一页；关闭 fd 后仍须由映射预检发现，并在返回前解除映射。
    let mapping = unsafe {
        libc::mmap(
            std::ptr::null_mut(),
            4096,
            libc::PROT_READ,
            libc::MAP_SHARED,
            alias.as_raw_fd(),
            0,
        )
    };
    assert_ne!(mapping, libc::MAP_FAILED);
    drop(alias);
    let result = preexisting_maps::reject_preexisting_write_access(pid, &entries);
    unsafe {
        libc::munmap(mapping, 4096);
    }
    assert!(matches!(
        result,
        Err(BackendError::PreexistingWritableMap { .. })
    ));
    drop(excluded);
    preexisting_maps::reject_preexisting_write_access(pid, &entries).unwrap();
}

#[test]
fn exact_write_preflight_distinguishes_same_path_in_two_roots() {
    use super::super::{file_protection_resolver::open_held, preexisting_maps};
    let fixture = Fixture::new();
    let other = Fixture::new();
    let mut target = fixture.target(vec![]);
    target.path = "/tree/nested/deeper/secret".into();
    target.kind = FileProtectionTargetKind::ExactFile;
    target.read = false;
    target.ordinary_write = true;
    let root = fs::File::open(&fixture.root).unwrap();
    let held = open_held(&root, &target.path).unwrap();
    let entries = preexisting_maps::structured_write_entries(&target, &held).unwrap();
    let pid = std::process::id() as i32;
    let unrelated = fs::OpenOptions::new()
        .write(true)
        .open(other.tree().join("nested/deeper/secret"))
        .unwrap();
    preexisting_maps::reject_preexisting_write_access(pid, &entries).unwrap();
    let protected = fs::OpenOptions::new()
        .write(true)
        .open(fixture.tree().join("nested/deeper/secret"))
        .unwrap();
    assert!(matches!(
        preexisting_maps::reject_preexisting_write_access(pid, &entries),
        Err(BackendError::PreexistingWritableFd { .. })
    ));
    drop(protected);
    preexisting_maps::reject_preexisting_write_access(pid, &entries).unwrap();
    drop(unrelated);
    target.ordinary_write = false;
    assert!(
        preexisting_maps::structured_write_entries(&target, &held)
            .unwrap()
            .is_empty()
    );
}

#[test]
fn oversized_tree_fails_closed() {
    let fixture = Fixture::new();
    let error = scan(&fixture.target(vec![]), &fixture.tree(), 2)
        .expect_err("scan budget must fail closed");
    assert!(error.to_string().contains("more than 2 entries"), "{error}");
}

#[test]
fn scan_rejects_symlink_root_and_skips_symlink_entries_under_held_root() {
    use super::super::file_protection_resolver::open_held;

    let fixture = Fixture::new();
    let link_root = fixture.root.join("tree-link");
    symlink(fixture.tree(), &link_root).expect("root symlink");
    let err = scan(&fixture.target(vec![]), &link_root, MAX_SCANNED_ENTRIES)
        .expect_err("symlink root must be rejected via O_NOFOLLOW");
    assert!(err.to_string().contains("cannot inspect entries"), "{err}");

    fs::write(fixture.root.join("outside/out_file"), b"out").expect("outside file");
    symlink(
        fixture.root.join("outside/out_file"),
        fixture.tree().join("nested/file_link"),
    )
    .expect("file symlink");
    symlink(
        fixture.root.join("outside"),
        fixture.tree().join("nested/dir_link"),
    )
    .expect("dir symlink");

    let root = fs::File::open(&fixture.root).expect("open fixture root");
    let held = open_held(&root, "/tree").expect("open held /tree");
    let mut target = fixture.target(vec![]);
    target.path = "/tree".into();
    let files = scan_read_tree(&target, &held).expect("held fd-relative scan");
    let secret = fs::metadata(fixture.tree().join("nested/deeper/secret")).expect("secret");
    assert_eq!(
        files,
        [(userspace_dev_to_kernel(secret.dev()), secret.ino())].into(),
        "held-fd scan must only record in-scope regular files"
    );
}
