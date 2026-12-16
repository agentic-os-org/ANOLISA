//! T1 integration coverage for the openat-based long-path fallback in
//! SkillFS FUSE callbacks.
//!
//! pjdfstest `*/03.t` files (`ftruncate`, `mkdir`, `open`, `rename`,
//! `rmdir`, `truncate`, `unlink`) all build a path of `dirgen_max` =
//! `PATH_MAX - 1` bytes relative to `cwd`. Resolved against any non-trivial
//! sandbox cwd the absolute physical path exceeds `PATH_MAX`, and any
//! daemon-side `std::fs::*` on that path returns `ENAMETOOLONG` even though
//! the kernel itself accepted the userspace syscall. T1 routes Passthrough
//! mutations / stats through `*at` family syscalls anchored at the parent
//! dir fd so the leaf component is the only string the syscall sees.
//!
//! Two layers of coverage:
//!
//!   * **Unit tests** (no FUSE) exercise the openat helpers themselves
//!     against a deep on-disk structure that pushes the leaf absolute path
//!     past `PATH_MAX`. These prove the helpers behave like POSIX `*at`
//!     calls on Linux.
//!   * **FUSE end-to-end tests** seed the source side with a deep enough
//!     structure to make the daemon's `std::fs::*(physical)` fail with
//!     `ENAMETOOLONG` while leaving the mount-side path short enough that
//!     the userspace caller can still reach the FUSE callback. The seed
//!     uses a longer source prefix or walks the mount via directory fds.

use std::ffi::{CString, OsString};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use parking_lot::RwLock;
use skillfs_core::store::SkillStore;
use skillfs_core::{ParseConfig, SharedSkillStore};
use skillfs_fuse::{MountConfig, MountHandle, MountOptions, mount_background_configured};

mod common;

// ─────────────────────────────────────────────────────────────────────────────
// Local helpers (no openat helpers are re-exported from the crate; we
// re-implement the minimum needed surface here so the unit test verifies
// the behavior we depend on rather than the function bodies). Behavior
// parity is checked by walking a deep on-disk directory tree.
// ─────────────────────────────────────────────────────────────────────────────

const PATH_MAX_LINUX: usize = 4096;

fn long_segment(byte: u8, len: usize) -> String {
    String::from_utf8(vec![byte; len]).expect("ascii payload")
}

fn open_dir_for_at(path: &Path) -> std::io::Result<std::fs::File> {
    use std::os::unix::io::FromRawFd;
    let c = CString::new(path.as_os_str().as_bytes())
        .map_err(|_| std::io::Error::from_raw_os_error(libc::EINVAL))?;
    let fd = unsafe {
        libc::open(
            c.as_ptr(),
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(unsafe { std::fs::File::from_raw_fd(fd) })
    }
}

fn mkdirat_local(dir: &std::fs::File, leaf: &str, mode: u32) -> std::io::Result<()> {
    let c = CString::new(leaf).map_err(|_| std::io::Error::from_raw_os_error(libc::EINVAL))?;
    let rc = unsafe { libc::mkdirat(dir.as_raw_fd(), c.as_ptr(), mode as libc::mode_t) };
    if rc != 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(())
    }
}

/// Build directories one component at a time until the absolute path of the
/// leaf would exceed `target_abs_len` bytes, then return (deep_parent_path,
/// leaf_name) such that:
///   * `deep_parent_path` fits within `PATH_MAX - 1`
///   * `deep_parent_path / leaf_name` exceeds `PATH_MAX - 1`
fn seed_dirs_to_overflow(base: &Path, target_abs_len: usize) -> (PathBuf, String) {
    assert!(
        target_abs_len > PATH_MAX_LINUX,
        "seed target must exceed PATH_MAX",
    );
    let component = long_segment(b'a', 127);
    let mut current = base.to_path_buf();
    loop {
        let next = current.join(&component);
        // Keep extending until the next dir creation itself is at the brink
        // of PATH_MAX. We deliberately do not let a single `create_dir`
        // call exceed PATH_MAX (the kernel would reject it). The returned
        // (parent, leaf) pair joins to a path past PATH_MAX so the
        // *daemon-side* operation goes through the openat fallback while
        // the *mount-side* relative is shorter and stays reachable from
        // userspace.
        if next.as_os_str().len() + 2 >= PATH_MAX_LINUX {
            return (current, component);
        }
        std::fs::create_dir(&next).expect("seed intermediate dir");
        current = next;
        // Stop once the next leaf join would exceed our overflow target.
        if current.as_os_str().len() + 1 + component.len() > target_abs_len {
            return (current, component);
        }
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// Pure POSIX unit test: `mkdirat` / `unlinkat` on a deep tree.
//
// This exists to lock down the behavior the FUSE callbacks depend on: on
// Linux, `mkdir`/`unlink` of an absolute path longer than `PATH_MAX` fail
// with `ENAMETOOLONG`, but `mkdirat`/`unlinkat` against a parent fd + short
// leaf succeed even when the assembled absolute path would have been too
// long. This is the kernel-side primitive T1 plumbs through SkillFS.
// ─────────────────────────────────────────────────────────────────────────────

#[test]
fn openat_family_handles_paths_over_path_max() {
    let tmp = tempfile::tempdir().expect("tmpdir");
    let base = tmp.path().to_path_buf();
    // Push the absolute path one component past PATH_MAX so the direct
    // syscall returns ENAMETOOLONG.
    let target_abs_len = PATH_MAX_LINUX + 100;
    let (deep_parent, leaf) = seed_dirs_to_overflow(&base, target_abs_len);

    let leaf_abs = deep_parent.join(&leaf);
    assert!(
        leaf_abs.as_os_str().len() > PATH_MAX_LINUX - 1,
        "leaf abs path must exceed PATH_MAX-1 (got {})",
        leaf_abs.as_os_str().len()
    );

    // Sanity: direct mkdir on the leaf absolute path must fail with
    // ENAMETOOLONG. If this assertion regresses the kernel-side
    // assumption no longer holds and the openat fallback is moot.
    let direct = std::fs::create_dir(&leaf_abs);
    let direct_err = direct.expect_err("direct mkdir on overlong path must fail");
    assert_eq!(
        direct_err.raw_os_error(),
        Some(libc::ENAMETOOLONG),
        "expected ENAMETOOLONG for direct mkdir of overlong path",
    );

    // openat fallback: open the parent (well under PATH_MAX) and mkdirat
    // with the short leaf component.
    let parent_fd = open_dir_for_at(&deep_parent).expect("open parent dir");
    mkdirat_local(&parent_fd, &leaf, 0o755).expect("mkdirat fallback creates the dir");

    // Cleanup via unlinkat is not needed for the test; the tempdir handles
    // it. But verify the dir is actually visible from the parent fd, which
    // exercises the *at codepath we rely on.
    let c_leaf = CString::new(leaf.as_bytes()).unwrap();
    let mut st: libc::stat = unsafe { std::mem::zeroed() };
    let rc = unsafe { libc::fstatat(parent_fd.as_raw_fd(), c_leaf.as_ptr(), &mut st, 0) };
    assert_eq!(rc, 0, "fstatat on the created leaf should succeed");
    assert!(st.st_mode & libc::S_IFDIR != 0, "leaf must be a directory");
}

// ─────────────────────────────────────────────────────────────────────────────
// FUSE end-to-end: a mount where the source prefix is longer than the
// mountpoint prefix. This lets tests address an overlong source leaf with
// a single pathname on the mount side.
// ─────────────────────────────────────────────────────────────────────────────

struct LongSourceMount {
    _source_root: tempfile::TempDir,
    _mount_root: tempfile::TempDir,
    source: PathBuf,
    mount: PathBuf,
    handle: Option<MountHandle>,
    _mount_guard: parking_lot::MutexGuard<'static, ()>,
}

impl LongSourceMount {
    fn new() -> Option<Self> {
        if !common::fuse_available() {
            return None;
        }
        // Concurrent libfuse mounts in one process can cross their fusermount
        // communication fds. Hold the lock through unmount and fixture cleanup.
        static MOUNT_LOCK: parking_lot::Mutex<()> = parking_lot::Mutex::new(());
        let mount_guard = MOUNT_LOCK.lock();
        let source_root = tempfile::tempdir().expect("source tempdir");
        let mount_root = tempfile::tempdir().expect("mount tempdir");

        // Pad the source path with ~200 extra bytes so the daemon-side
        // physical path is meaningfully longer than the mount-side path.
        // Even after adding the long sandbox structure, the mount-side
        // path stays well within PATH_MAX so userspace can reach FUSE.
        let pad = "x".repeat(200);
        let padded_source = source_root.path().join(&pad);
        std::fs::create_dir(&padded_source).expect("padded source dir");
        let skill_dir = padded_source.join("h");
        std::fs::create_dir(&skill_dir).expect("skill dir");
        std::fs::write(
            skill_dir.join("SKILL.md"),
            b"---\nname: h\ndescription: t1 long path harness\n---\n",
        )
        .expect("seed SKILL.md");
        std::fs::create_dir(skill_dir.join("s")).expect("sandbox dir");
        // Views config so the skill appears under /skills.
        std::fs::write(
            padded_source.join("skillfs-views.toml"),
            b"[[view]]\nname = \"default\"\ndefault = true\nskills = [\"h\"]\n",
        )
        .expect("views config");

        let mut store = SkillStore::new();
        store.load_from_directory(&padded_source, &ParseConfig::default());
        let shared: SharedSkillStore = Arc::new(RwLock::new(store));

        let mount_path = mount_root.path().to_path_buf();
        let handle = mount_background_configured(
            &mount_path,
            &padded_source,
            shared,
            MountOptions::default(),
            false,
            MountConfig::default(),
        )
        .ok()?;

        std::thread::sleep(std::time::Duration::from_millis(300));

        Some(Self {
            _source_root: source_root,
            _mount_root: mount_root,
            source: padded_source,
            mount: mount_path,
            handle: Some(handle),
            _mount_guard: mount_guard,
        })
    }

    fn source_sandbox(&self) -> PathBuf {
        self.source.join("h/s")
    }

    fn mount_sandbox(&self) -> PathBuf {
        self.mount.join("skills/h/s")
    }
}

impl Drop for LongSourceMount {
    fn drop(&mut self) {
        if let Some(h) = self.handle.take() {
            drop(h);
        }
        std::thread::sleep(std::time::Duration::from_millis(150));
        let _ = std::process::Command::new("fusermount3")
            .args(["-u", self.mount.to_str().unwrap()])
            .output();
    }
}

#[test]
fn fuse_mkdir_create_unlink_via_openat_fallback() {
    skip_if_no_fuse!();
    let fx = match LongSourceMount::new() {
        Some(fx) => fx,
        None => return,
    };

    // Seed enough intermediate dirs on the SOURCE side so the daemon-side
    // physical leaf path crosses PATH_MAX while the mount-side path stays
    // accessible to userspace.
    let target_abs_len = PATH_MAX_LINUX + 30;
    let (deep_source_parent, leaf) = seed_dirs_to_overflow(&fx.source_sandbox(), target_abs_len);
    // Mirror the relative structure on the mount side.
    let relative = deep_source_parent
        .strip_prefix(fx.source_sandbox())
        .expect("relative under sandbox")
        .to_owned();

    let mount_parent = fx.mount_sandbox().join(&relative);
    // The mount-side parent must still be readable by the kernel.
    let mount_parent_meta = std::fs::metadata(&mount_parent);
    assert!(
        mount_parent_meta.is_ok(),
        "mount-side parent must exist via FUSE (got {:?})",
        mount_parent_meta.err()
    );

    // The source-side absolute path is intentionally past PATH_MAX so
    // `std::fs::*` against it returns ENAMETOOLONG. We verify state on the
    // source side via fstatat against the parent fd, which fits.
    let source_parent_fd = open_dir_for_at(&deep_source_parent).expect("open source parent fd");

    fn source_leaf_exists(parent_fd: &std::fs::File, leaf: &str) -> bool {
        let c = CString::new(leaf).unwrap();
        let mut st: libc::stat = unsafe { std::mem::zeroed() };
        let rc = unsafe {
            libc::fstatat(
                parent_fd.as_raw_fd(),
                c.as_ptr(),
                &mut st,
                libc::AT_SYMLINK_NOFOLLOW,
            )
        };
        rc == 0
    }

    // 1) mkdir of a leaf whose physical absolute path exceeds PATH_MAX.
    let mount_leaf = mount_parent.join(&leaf);
    let source_leaf_abs = deep_source_parent.join(&leaf);
    assert!(
        source_leaf_abs.as_os_str().len() > PATH_MAX_LINUX - 1,
        "source leaf must exceed PATH_MAX-1 (got {})",
        source_leaf_abs.as_os_str().len()
    );
    std::fs::create_dir(&mount_leaf)
        .expect("FUSE mkdir of long-physical-path leaf must succeed via openat fallback");
    assert!(
        source_leaf_exists(&source_parent_fd, &leaf),
        "source side must reflect the created dir (via fstatat)",
    );

    // 2) rmdir of the same leaf — exercises the rmdir openat fallback.
    std::fs::remove_dir(&mount_leaf)
        .expect("FUSE rmdir of long-physical-path leaf must succeed via openat fallback");
    assert!(
        !source_leaf_exists(&source_parent_fd, &leaf),
        "source side reflects the removal (via fstatat)",
    );

    // 3) create + unlink — exercises the create / unlink openat fallbacks.
    let file_leaf = format!("{leaf}-file");
    let mount_file = mount_parent.join(&file_leaf);
    {
        let mut f = std::fs::OpenOptions::new()
            .create(true)
            .truncate(true)
            .write(true)
            .open(&mount_file)
            .expect("FUSE create of long-physical-path file must succeed");
        use std::io::Write;
        f.write_all(b"hi").expect("write through new fd");
    }
    assert!(
        source_leaf_exists(&source_parent_fd, &file_leaf),
        "source side reflects the created file (via fstatat)",
    );
    std::fs::remove_file(&mount_file)
        .expect("FUSE unlink of long-physical-path file must succeed via openat fallback");
    assert!(
        !source_leaf_exists(&source_parent_fd, &file_leaf),
        "source side reflects the unlink (via fstatat)",
    );
}

// pjdfstest `ftruncate/03.t` and `truncate/03.t` expect a path-based
// truncate at `dirgen_max` (= PATH_MAX-1) to succeed. The over-limit
// `nxx` (= PATH_MAX) path is rejected by the kernel before reaching
// FUSE, so we only assert the legal max-length case here.
#[test]
fn fuse_truncate_via_openat_fallback_at_max_path() {
    skip_if_no_fuse!();
    let fx = match LongSourceMount::new() {
        Some(fx) => fx,
        None => return,
    };

    let target_abs_len = PATH_MAX_LINUX + 30;
    let (deep_source_parent, leaf) = seed_dirs_to_overflow(&fx.source_sandbox(), target_abs_len);
    let relative = deep_source_parent
        .strip_prefix(fx.source_sandbox())
        .expect("relative under sandbox")
        .to_owned();
    let mount_parent = fx.mount_sandbox().join(&relative);

    // Seed the file on the source side so we know we are exercising the
    // truncate-of-existing-leaf code path that pjdfstest hits via
    // `expect 0 truncate ${nx} 123`.
    let source_parent_fd = open_dir_for_at(&deep_source_parent).expect("open source parent fd");
    // Seed via openat so the source-side creation is not blocked by the
    // very same PATH_MAX boundary we want to test.
    let leaf_c = CString::new(leaf.as_bytes()).unwrap();
    let seed_fd = unsafe {
        libc::openat(
            source_parent_fd.as_raw_fd(),
            leaf_c.as_ptr(),
            libc::O_CREAT | libc::O_WRONLY | libc::O_CLOEXEC,
            0o644 as libc::c_uint,
        )
    };
    assert!(
        seed_fd >= 0,
        "openat seed failed: {}",
        std::io::Error::last_os_error()
    );
    unsafe { libc::close(seed_fd) };

    // Pre-truncate sanity: size 0.
    let mut st0: libc::stat = unsafe { std::mem::zeroed() };
    let rc = unsafe {
        libc::fstatat(
            source_parent_fd.as_raw_fd(),
            leaf_c.as_ptr(),
            &mut st0,
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    assert_eq!(rc, 0);
    assert_eq!(st0.st_size, 0, "seed file starts empty");

    // path-based truncate through FUSE. Use libc::truncate so we go
    // through the kernel's setattr-by-path route, mirroring
    // pjdfstest's `truncate ${nx}`.
    let mount_leaf = mount_parent.join(&leaf);
    let mount_leaf_c = CString::new(mount_leaf.as_os_str().as_bytes()).unwrap();
    let rc = unsafe { libc::truncate(mount_leaf_c.as_ptr(), 123) };
    assert_eq!(
        rc,
        0,
        "FUSE truncate(${{nx}}, 123) must succeed via openat fallback: {}",
        std::io::Error::last_os_error()
    );

    // Source-side size via fstatat (path-based stat would ENAMETOOLONG).
    let mut st: libc::stat = unsafe { std::mem::zeroed() };
    let rc = unsafe {
        libc::fstatat(
            source_parent_fd.as_raw_fd(),
            leaf_c.as_ptr(),
            &mut st,
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    assert_eq!(rc, 0, "fstatat after truncate succeeds");
    assert_eq!(
        st.st_size, 123,
        "source-side size reflects the FUSE truncate"
    );

    // Mount-side stat must also reflect the new size — pjdfstest's
    // `expect regular,123 stat ${nx}` runs this step after the
    // truncate. Before the setattr-final-metadata fallback landed, the
    // kernel would surface ENAMETOOLONG on the truncate AND keep a
    // stale (size=0) cached attr, so the subsequent stat reported the
    // wrong size even though the truncate had already changed the
    // on-disk size.
    let mut mount_st: libc::stat = unsafe { std::mem::zeroed() };
    let rc = unsafe { libc::stat(mount_leaf_c.as_ptr(), &mut mount_st) };
    assert_eq!(
        rc,
        0,
        "mount-side stat after truncate must succeed: {}",
        std::io::Error::last_os_error()
    );
    assert_eq!(
        mount_st.st_size, 123,
        "mount-side stat reflects the FUSE truncate"
    );
}

// `OsString` is intentionally imported but unused outside of this stub —
// future variants of `seed_dirs_to_overflow` may return it instead of a
// `String` for parity with the FUSE-side helpers.
const _: Option<OsString> = None;

// ─────────────────────────────────────────────────────────────────────────────
// no-follow setattr on a leaf whose physical path exceeds PATH_MAX: the
// daemon must type the inode through the parent-fd leaf stat and route
// lchown / lutimes through the *at syscalls. Typing failure would treat
// the link as a regular file (mutating its target); without the fallback
// the whole setattr fails with ENAMETOOLONG.
// ─────────────────────────────────────────────────────────────────────────────

fn symlinkat_local(dir: &std::fs::File, target: &str, leaf: &str) -> std::io::Result<()> {
    let c_target =
        CString::new(target).map_err(|_| std::io::Error::from_raw_os_error(libc::EINVAL))?;
    let c_leaf = CString::new(leaf).map_err(|_| std::io::Error::from_raw_os_error(libc::EINVAL))?;
    let rc = unsafe { libc::symlinkat(c_target.as_ptr(), dir.as_raw_fd(), c_leaf.as_ptr()) };
    if rc != 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn fstatat_local(dir: &std::fs::File, leaf: &str, follow: bool) -> std::io::Result<libc::stat> {
    let c = CString::new(leaf).map_err(|_| std::io::Error::from_raw_os_error(libc::EINVAL))?;
    let mut st: libc::stat = unsafe { std::mem::zeroed() };
    let flags = if follow { 0 } else { libc::AT_SYMLINK_NOFOLLOW };
    let rc = unsafe { libc::fstatat(dir.as_raw_fd(), c.as_ptr(), &mut st, flags) };
    if rc != 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(st)
    }
}

#[test]
fn fuse_nofollow_setattr_via_openat_fallback_at_max_path() {
    skip_if_no_fuse!();
    let fx = match LongSourceMount::new() {
        Some(fx) => fx,
        None => return,
    };

    let target_abs_len = PATH_MAX_LINUX + 30;
    let (deep_source_parent, leaf) = seed_dirs_to_overflow(&fx.source_sandbox(), target_abs_len);
    let relative = deep_source_parent
        .strip_prefix(fx.source_sandbox())
        .expect("relative under sandbox")
        .to_owned();
    let mount_parent = fx.mount_sandbox().join(&relative);

    // Seed a regular target and a symlink to it via *at calls so the
    // source-side creation is not blocked by the very PATH_MAX boundary
    // under test. The daemon-side physical path of BOTH leaves exceeds
    // PATH_MAX, so `symlink_metadata` on it fails with ENAMETOOLONG.
    let source_parent_fd = open_dir_for_at(&deep_source_parent).expect("open source parent fd");
    let target_leaf = long_segment(b't', 40);
    let target_c = CString::new(target_leaf.as_bytes()).unwrap();
    let seed_fd = unsafe {
        libc::openat(
            source_parent_fd.as_raw_fd(),
            target_c.as_ptr(),
            libc::O_CREAT | libc::O_WRONLY | libc::O_CLOEXEC,
            0o644 as libc::c_uint,
        )
    };
    assert!(
        seed_fd >= 0,
        "openat target seed failed: {}",
        std::io::Error::last_os_error()
    );
    unsafe { libc::close(seed_fd) };
    symlinkat_local(&source_parent_fd, &target_leaf, &leaf).expect("symlinkat link leaf");

    let target_before = fstatat_local(&source_parent_fd, &target_leaf, true).expect("stat target");

    let mount_leaf = mount_parent.join(&leaf);
    let mount_leaf_c = CString::new(mount_leaf.as_os_str().as_bytes()).unwrap();

    // lutimes: a no-follow timestamp update on the link inode must change
    // the LINK's mtime only. A daemon that mis-types the inode (or fails
    // the request with ENAMETOOLONG) fails this.
    let mtime_sec: i64 = 1_500_000_000;
    let times = [
        libc::timespec {
            tv_sec: 0,
            tv_nsec: libc::UTIME_OMIT,
        },
        libc::timespec {
            tv_sec: mtime_sec,
            tv_nsec: 0,
        },
    ];
    let rc = unsafe {
        libc::utimensat(
            libc::AT_FDCWD,
            mount_leaf_c.as_ptr(),
            times.as_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    assert_eq!(
        rc,
        0,
        "FUSE lutimes on an over-PATH_MAX link must succeed: {}",
        std::io::Error::last_os_error()
    );

    let link_after = fstatat_local(&source_parent_fd, &leaf, false).expect("lstat link");
    assert_eq!(
        link_after.st_mtime, mtime_sec,
        "the link's own mtime must be updated"
    );
    let target_after = fstatat_local(&source_parent_fd, &target_leaf, true).expect("stat target");
    assert_eq!(
        target_after.st_mtime, target_before.st_mtime,
        "the symlink target's mtime must be untouched"
    );

    // lchown through the same leaf: pre-fix this failed outright with
    // ENAMETOOLONG because chown(2) named the over-long physical path.
    let link_gid_before = fstatat_local(&source_parent_fd, &leaf, false)
        .expect("lstat link")
        .st_gid;
    let new_gid = if unsafe { libc::geteuid() } == 0 {
        // Root can move the link to a distinct group so the change is
        // observable; any gid number is valid without existing.
        link_gid_before ^ 1
    } else {
        // Unprivileged processes may only re-assert their own group; the
        // success of the call itself is still the regression signal.
        unsafe { libc::getegid() }
    };
    let rc = unsafe {
        libc::fchownat(
            libc::AT_FDCWD,
            mount_leaf_c.as_ptr(),
            u32::MAX, // (uid_t)-1: leave the owner unchanged
            new_gid as libc::gid_t,
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    assert_eq!(
        rc,
        0,
        "FUSE lchown on an over-PATH_MAX link must succeed: {}",
        std::io::Error::last_os_error()
    );
    let link_after_chown = fstatat_local(&source_parent_fd, &leaf, false).expect("lstat link");
    if unsafe { libc::geteuid() } == 0 {
        assert_eq!(
            link_after_chown.st_gid, new_gid,
            "the link's own group must be updated"
        );
        let target_after_chown =
            fstatat_local(&source_parent_fd, &target_leaf, true).expect("stat target");
        assert_eq!(
            target_after_chown.st_gid, target_before.st_gid,
            "the symlink target's group must be untouched"
        );
    }
}

#[test]
fn fuse_chmod_via_openat_fallback_at_max_path() {
    use std::os::unix::fs::PermissionsExt;

    skip_if_no_fuse!();
    let fx = LongSourceMount::new().expect("mount long-source fixture");
    let source_sandbox = fx.source_sandbox();
    let (source_parent, leaf) = seed_dirs_to_overflow(&source_sandbox, PATH_MAX_LINUX + 30);
    let source_parent_fd = open_dir_for_at(&source_parent).expect("open source parent");
    let mount_parent = fx.mount_sandbox().join(
        source_parent
            .strip_prefix(&source_sandbox)
            .expect("relative parent"),
    );

    // Seed through the backing directory fd so setup is independent of mounted chmod.
    let seed_parent = PathBuf::from(format!("/proc/self/fd/{}", source_parent_fd.as_raw_fd()));
    for (suffix, initial, requested) in [("file", 0o644, 0o600), ("dir", 0o755, 0o700)] {
        let leaf = format!("{leaf}{suffix}");
        let mount_leaf = mount_parent.join(&leaf);
        assert!(source_parent.join(&leaf).as_os_str().len() >= PATH_MAX_LINUX);
        assert!(mount_leaf.as_os_str().len() < PATH_MAX_LINUX);

        let seed = seed_parent.join(&leaf);
        if suffix == "file" {
            std::fs::File::create(&seed).expect("seed backing file");
        } else {
            std::fs::create_dir(&seed).expect("seed backing directory");
        }
        std::fs::set_permissions(&seed, std::fs::Permissions::from_mode(initial))
            .expect("set initial mode independently of umask");
        std::fs::set_permissions(&mount_leaf, std::fs::Permissions::from_mode(requested))
            .expect("chmod through mount");

        let st = fstatat_local(&source_parent_fd, &leaf, false).expect("stat backing leaf");
        assert_eq!(st.st_mode & 0o777, requested);
    }
}

#[test]
fn fuse_mutations_with_parent_beyond_path_max() {
    use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};

    skip_if_no_fuse!();
    let fx = LongSourceMount::new().expect("mount long-source fixture");
    let component = long_segment(b'd', 200);
    let mut source_dir = open_dir_for_at(&fx.source_sandbox()).expect("open backing sandbox");
    let mut mount_dir = open_dir_for_at(&fx.mount_sandbox()).expect("open mounted sandbox");
    let fd_path = |dir: &std::fs::File| PathBuf::from(format!("/proc/self/fd/{}", dir.as_raw_fd()));

    let levels = 22;
    assert!(levels * (component.len() + 1) > PATH_MAX_LINUX);
    for _ in 0..levels {
        let next_source = fd_path(&source_dir).join(&component);
        std::fs::create_dir(&next_source).expect("seed backing ancestor");
        source_dir = open_dir_for_at(&next_source).expect("open backing ancestor");
        mount_dir =
            open_dir_for_at(&fd_path(&mount_dir).join(&component)).expect("open mounted ancestor");
    }

    let file = fd_path(&source_dir).join("file");
    let dir = fd_path(&source_dir).join("dir");
    std::fs::File::create(&file).expect("seed backing file");
    std::fs::create_dir(&dir).expect("seed backing directory");
    for (leaf, initial, requested) in [("file", 0o644, 0o600), ("dir", 0o755, 0o700)] {
        let backing = fd_path(&source_dir).join(leaf);
        let mounted = fd_path(&mount_dir).join(leaf);
        std::fs::set_permissions(&backing, std::fs::Permissions::from_mode(initial))
            .expect("set initial backing permissions");
        let metadata = std::fs::metadata(&mounted).expect("stat through mount");
        assert_eq!(metadata.permissions().mode() & 0o777, initial);
        std::fs::set_permissions(&mounted, std::fs::Permissions::from_mode(requested))
            .expect("chmod through mount with an overlong backing parent");
        let st = fstatat_local(&source_dir, leaf, false).expect("stat backing leaf");
        assert_eq!(st.st_mode & 0o777, requested);
    }

    let mounted = fd_path(&mount_dir);
    let backing = fd_path(&source_dir);
    std::fs::create_dir(mounted.join("new-dir")).expect("mkdir through mount");
    assert!(backing.join("new-dir").is_dir());

    symlink("file", mounted.join("sym")).expect("symlink through mount");
    assert_eq!(
        std::fs::read_link(backing.join("sym")).unwrap(),
        Path::new("file")
    );
    assert_eq!(
        std::fs::hard_link(mounted.join("sym"), mounted.join("rejected"))
            .unwrap_err()
            .raw_os_error(),
        Some(libc::EPERM),
    );
    std::fs::hard_link(mounted.join("file"), mounted.join("alias")).expect("link through mount");
    assert_eq!(
        std::fs::metadata(backing.join("alias")).unwrap().ino(),
        std::fs::metadata(backing.join("file")).unwrap().ino(),
    );
    assert_eq!(
        std::fs::rename(mounted.join("file"), fx.mount.join("skills/new-skill"))
            .unwrap_err()
            .raw_os_error(),
        Some(libc::EROFS),
    );
    std::fs::rename(mounted.join("file"), mounted.join("alias")).expect("same-inode rename");
    assert!(mounted.join("file").is_file() && mounted.join("alias").is_file());
    std::fs::rename(mounted.join("alias"), mounted.join("new-dir/moved"))
        .expect("rename across deep parents");
    assert!(!backing.join("alias").exists() && backing.join("new-dir/moved").is_file());
    std::fs::remove_file(mounted.join("new-dir/moved")).expect("unlink through mount");
    std::fs::remove_dir(mounted.join("new-dir")).expect("rmdir through mount");
    assert!(!backing.join("new-dir").exists());
    std::fs::remove_file(mounted.join("sym")).expect("unlink symlink through mount");
    assert!(std::fs::symlink_metadata(backing.join("sym")).is_err());
    assert!(backing.join("file").is_file());
    std::fs::remove_file(mounted.join("file")).expect("unlink file through mount");
    assert!(!backing.join("file").exists());
}
