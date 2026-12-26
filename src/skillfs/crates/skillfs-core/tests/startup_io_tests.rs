//! Regression tests for PID files written during mount startup.

use std::fs;
use std::io::ErrorKind;
use std::os::unix::fs::symlink;

use skillfs_core::startup_io::write_pid;

#[test]
fn pid_file_rejects_hard_links_without_truncating_target() {
    let dir = tempfile::tempdir().unwrap();
    let target = dir.path().join("SKILL.md");
    let pid_link = dir.path().join("skillfs.pid");
    fs::write(&target, "# trusted manifest\n").unwrap();
    fs::hard_link(&target, &pid_link).unwrap();

    let err = write_pid(&pid_link, 42).expect_err("hard-linked pid file must be rejected");
    assert_eq!(err.kind(), ErrorKind::PermissionDenied);
    assert!(
        err.to_string().contains("hard links"),
        "expected hard-link refusal, got: {err}"
    );
    assert_eq!(
        fs::read_to_string(&target).unwrap(),
        "# trusted manifest\n",
        "rejected hard-linked pid file must not truncate the shared inode"
    );
}

#[test]
fn pid_file_rejects_symlinks_before_creating_or_truncating_the_target() {
    let dir = tempfile::tempdir().unwrap();
    let target = dir.path().join("target");
    let link = dir.path().join("skillfs.pid");
    symlink(&target, &link).unwrap();

    fs::write(&target, "original\n").unwrap();
    let result = write_pid(&link, 42);
    assert_eq!(fs::read_to_string(&target).unwrap(), "original\n");
    assert!(result.is_err());

    fs::remove_file(&target).unwrap();
    assert!(write_pid(&link, 42).is_err());
    assert!(!target.try_exists().unwrap());
}

#[test]
fn pid_file_creates_and_replaces_regular_file_contents() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("skillfs.pid");
    write_pid(&path, 12345).unwrap();
    assert_eq!(fs::read_to_string(&path).unwrap(), "12345\n");
    write_pid(&path, 42).unwrap();
    assert_eq!(fs::read_to_string(&path).unwrap(), "42\n");
}
