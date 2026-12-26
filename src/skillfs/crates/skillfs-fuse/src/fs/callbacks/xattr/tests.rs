use std::ffi::{CString, OsStr};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use parking_lot::RwLock;
use skillfs_core::store::SkillStore;

use super::super::super::SkillFs;
use crate::xattr::{xattr_lget, xattr_llist, xattr_lremove, xattr_lset};

fn test_fs(source: &Path) -> SkillFs {
    SkillFs::new(
        source.join("mount"),
        source.to_path_buf(),
        Arc::new(RwLock::new(SkillStore::new())),
        false,
    )
}

fn supports_user_xattr(dir: &Path) -> bool {
    let probe = dir.join(".xattr-probe");
    if std::fs::write(&probe, b"").is_err() {
        return false;
    }
    let ok = xattr_lset(&probe, OsStr::new("user.skillfs.probe"), b"1", 0).is_ok();
    let _ = std::fs::remove_file(&probe);
    ok
}

#[test]
fn backing_xattr_rejects_intermediate_symlink_swap() {
    let source = tempfile::tempdir().expect("source tempdir");
    let outside = tempfile::tempdir().expect("outside tempdir");
    let xattr_ok = supports_user_xattr(outside.path());
    let outside_file = outside.path().join("secret.txt");
    std::fs::write(&outside_file, b"outside").expect("write outside file");
    if xattr_ok {
        xattr_lset(
            &outside_file,
            OsStr::new("user.skillfs.test"),
            b"outside-secret",
            0,
        )
        .expect("seed outside xattr");
    }

    let sub = source.path().join("alpha/sub");
    std::fs::create_dir_all(&sub).expect("create sub dir");
    std::fs::write(sub.join("secret.txt"), b"inside").expect("write inside file");
    let moved = source.path().join("alpha/sub.orig");
    std::fs::rename(&sub, &moved).expect("move sub aside");
    symlink(outside.path(), &sub).expect("replace sub with symlink");

    let fs = test_fs(source.path());
    let physical = source.path().join("alpha/sub/secret.txt");
    let name = OsStr::new("user.skillfs.test");

    for (op, err) in [
        (
            "getxattr",
            fs.with_backing_xattr_path(&physical, |p| xattr_lget(p, name, 64))
                .expect_err("getxattr must reject symlink swap"),
        ),
        (
            "listxattr",
            fs.with_backing_xattr_path(&physical, xattr_llist)
                .expect_err("listxattr must reject symlink swap"),
        ),
        (
            "setxattr",
            fs.with_backing_xattr_path(&physical, |p| xattr_lset(p, name, b"pwned", 0))
                .expect_err("setxattr must reject symlink swap"),
        ),
        (
            "removexattr",
            fs.with_backing_xattr_path(&physical, |p| xattr_lremove(p, name))
                .expect_err("removexattr must reject symlink swap"),
        ),
    ] {
        assert!(
            matches!(err, libc::ENOTDIR | libc::ELOOP),
            "{op} must fail with ENOTDIR/ELOOP on symlink swap, got {err}"
        );
    }

    if xattr_ok {
        assert_eq!(
            xattr_lget(&outside_file, name, 64).expect("outside xattr intact"),
            b"outside-secret"
        );
    }
}

#[test]
fn backing_xattr_round_trips_and_handles_overlong_path() {
    let source = tempfile::tempdir().expect("source tempdir");
    if !supports_user_xattr(source.path()) {
        eprintln!("SKIP: {:?} does not support user.* xattrs", source.path());
        return;
    }

    let mut dir = source.path().join("alpha");
    std::fs::create_dir_all(&dir).expect("create alpha dir");
    let mut cur = std::fs::File::open(&dir).expect("open alpha dir");
    let seg = "d".repeat(200);
    let c_seg = CString::new(seg.as_str()).expect("segment cstring");
    while dir.as_os_str().len() <= libc::PATH_MAX as usize {
        let rc = unsafe { libc::mkdirat(cur.as_raw_fd(), c_seg.as_ptr(), 0o755) };
        assert_eq!(rc, 0, "mkdirat failed: {}", std::io::Error::last_os_error());
        let fd = unsafe {
            libc::openat(
                cur.as_raw_fd(),
                c_seg.as_ptr(),
                libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC,
            )
        };
        assert!(
            fd >= 0,
            "openat failed: {}",
            std::io::Error::last_os_error()
        );
        cur = unsafe { std::fs::File::from_raw_fd(fd) };
        dir = dir.join(&seg);
    }
    let leaf: PathBuf = dir.join("leaf.txt");
    let alias = PathBuf::from(format!("/proc/self/fd/{}", cur.as_raw_fd())).join("leaf.txt");
    std::fs::write(&alias, b"deep").expect("write deep leaf");
    drop(cur);

    let fs = test_fs(source.path());
    let name = OsStr::new("user.skillfs.test");

    assert_eq!(
        xattr_lset(&leaf, name, b"direct", 0),
        Err(libc::ENAMETOOLONG)
    );
    fs.with_backing_xattr_path(&leaf, |p| xattr_lset(p, name, b"deep-value", 0))
        .expect("setxattr on overlong path");
    assert_eq!(
        fs.with_backing_xattr_path(&leaf, |p| xattr_lget(p, name, 64))
            .expect("getxattr on overlong path"),
        b"deep-value"
    );
    let list = fs
        .with_backing_xattr_path(&leaf, xattr_llist)
        .expect("listxattr on overlong path");
    assert!(
        list.split(|b| *b == 0)
            .any(|entry| entry == b"user.skillfs.test"),
        "missing user.skillfs.test in {list:?}"
    );
    fs.with_backing_xattr_path(&leaf, |p| xattr_lremove(p, name))
        .expect("removexattr on overlong path");
    assert_eq!(
        fs.with_backing_xattr_path(&leaf, |p| xattr_lget(p, name, 64)),
        Err(libc::ENODATA)
    );
}
