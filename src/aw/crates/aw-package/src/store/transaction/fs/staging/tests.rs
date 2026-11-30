use super::super::{after_publishing_link, fail_staging_sync, fail_staging_write, fail_tmpfile};
use super::*;
use std::os::fd::AsRawFd;

fn staging_directory() -> (tempfile::TempDir, PathBuf) {
    let root = tempfile::tempdir_in("/tmp").expect("tempdir");
    let parent = root.path().join("staging");
    std::fs::create_dir_all(&parent).expect("staging directory");
    (root, parent)
}

fn entries(parent: &Path) -> Vec<PathBuf> {
    std::fs::read_dir(parent)
        .expect("list staging directory")
        .map(|entry| entry.expect("entry").path())
        .collect()
}

#[test]
fn anonymous_staging_falls_back_when_tmpfile_is_unsupported() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let staged =
        write_bytes(&parent, "txn", b"fallback payload", 0o644).expect("staging must fall back");
    assert_eq!(staged.identity.mode, 0o644);
    assert_eq!(
        staged.identity.sha256,
        format!("{:x}", Sha256::digest(b"fallback payload"))
    );
    assert_eq!(
        std::fs::read_to_string(format!("/proc/self/fd/{}", staged.file.as_raw_fd()))
            .expect("read staged bytes"),
        "fallback payload"
    );
    publish(staged, &parent.join("published")).expect("publish must move the staged file");
    assert_eq!(
        std::fs::read(parent.join("published")).expect("published bytes"),
        b"fallback payload"
    );
    assert_eq!(
        entries(&parent),
        vec![parent.join("published")],
        "staging file must leave no residue behind"
    );
}

#[test]
fn dropping_an_unpublished_staged_file_removes_the_private_name() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"payload", 0o644).expect("staging");
    assert_eq!(entries(&parent).len(), 1);
    drop(staged);
    assert!(entries(&parent).is_empty());
}

#[test]
fn a_failing_write_removes_the_named_staging_file() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let error = anonymous(&parent, "txn", 0o644, |file| {
        file.write_all(b"partial")?;
        Err(Error::Io(std::io::Error::from_raw_os_error(libc::ENOSPC)))
    })
    .expect_err("the staging write must fail");
    assert!(matches!(error, Error::Io(error) if error.raw_os_error() == Some(libc::ENOSPC)));
    assert!(
        entries(&parent).is_empty(),
        "no named staging file may remain"
    );
}

#[test]
fn an_injected_write_failure_removes_the_named_staging_file() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let _write = fail_staging_write(&parent);
    assert!(write_bytes(&parent, "txn", b"payload", 0o644).is_err());
    assert!(
        entries(&parent).is_empty(),
        "no named staging file may remain"
    );
}

#[test]
fn an_injected_sync_failure_removes_the_named_staging_file() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let _sync = fail_staging_sync(&parent);
    assert!(write_bytes(&parent, "txn", b"payload", 0o644).is_err());
    assert!(
        entries(&parent).is_empty(),
        "no named staging file may remain"
    );
}

#[test]
fn staging_name_rejects_field_spellings_the_writer_never_emits() {
    let owner = "transaction";
    let name = |rest: &str| std::ffi::OsString::from(format!("{STAGING_PREFIX}{owner}-{rest}"));
    assert!(staging_name(&name("1-0"), owner));
    assert!(staging_name(
        &name("4294967295-18446744073709551615"),
        owner
    ));
    assert!(!staging_name(&name("01-2"), owner));
    assert!(!staging_name(&name("1-02"), owner));
    assert!(!staging_name(&name("4294967296-1"), owner));
    assert!(!staging_name(&name("1-18446744073709551616"), owner));
    assert!(!staging_name(&name("+1-2"), owner));
    assert!(!staging_name(&name("-1-2"), owner));
    assert!(!staging_name(&name("1-2-3"), owner));
}

#[test]
fn staging_name_requires_the_complete_generated_format() {
    assert!(staging_name(OsStr::new(".aw-staging-txn-1-0"), "txn"));
    assert!(staging_name(OsStr::new(".aw-staging-txn-42-17"), "txn"));
    assert!(!staging_name(OsStr::new(".aw-staging-txn-notes"), "txn"));
    assert!(!staging_name(OsStr::new(".aw-staging-txn-1"), "txn"));
    assert!(!staging_name(OsStr::new(".aw-staging-txn-1-2-3"), "txn"));
    assert!(!staging_name(OsStr::new(".aw-staging-txn--1"), "txn"));
    assert!(!staging_name(OsStr::new(".aw-staging-other-1-0"), "txn"));
}

#[test]
fn generated_staging_names_are_recognised_by_the_parser() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"payload", 0o644).expect("staging");
    let names: Vec<_> = entries(&parent)
        .into_iter()
        .filter_map(|path| path.file_name().map(|name| name.to_os_string()))
        .collect();
    assert_eq!(names.len(), 1, "one staging file");
    assert!(
        staging_name(&names[0], "txn"),
        "the writer must emit a name the parser accepts: {:?}",
        names[0]
    );
    assert_eq!(staged_name("txn", 1, 2), format!("{STAGING_PREFIX}txn-1-2"));
    drop(staged);
}

#[test]
fn unreadable_staging_names_are_left_for_the_conflict_report() {
    let (_root, parent) = staging_directory();
    let owned = parent.join(format!("{STAGING_PREFIX}txn-1-0"));
    std::fs::write(&owned, b"leftover").expect("owned staging file");
    let link = parent.join(format!("{STAGING_PREFIX}txn-2-0"));
    std::os::unix::fs::symlink(&owned, &link).expect("staging link");
    let directory = std::fs::File::open(&parent).expect("staging directory");
    let removed = remove_staging(&directory, &parent, "txn")
        .expect("reclaim staging")
        .removed;
    assert_eq!(removed, vec![owned.clone()]);
    assert!(
        std::fs::symlink_metadata(&link).is_ok(),
        "a non-regular name must be left behind"
    );
    assert!(!owned.exists());
}
#[test]
fn remove_staging_reclaims_only_names_owned_by_the_transaction() {
    let (_root, parent) = staging_directory();
    let owned = parent.join(format!("{STAGING_PREFIX}txn-1-0"));
    let other = parent.join(format!("{STAGING_PREFIX}other-1-0"));
    let payload = parent.join("file-0-new");
    std::fs::write(&owned, b"leftover").expect("owned staging file");
    std::fs::write(&other, b"other").expect("other staging file");
    std::fs::write(&payload, b"payload").expect("payload file");
    let directory = std::fs::File::open(&parent).expect("staging directory");
    let removed = remove_staging(&directory, &parent, "txn")
        .expect("reclaim staging")
        .removed;
    assert_eq!(removed, vec![owned]);
    assert!(other.exists(), "unrelated staging names must stay");
    assert!(payload.exists(), "payload files must stay");
}

#[test]
fn publish_never_promotes_a_file_that_replaced_the_staging_name() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"staged bytes", 0o644).expect("staged");
    let names = entries(&parent);
    assert_eq!(names.len(), 1, "one staging name");
    // Replace the private name with a different inode; only the descriptor the
    // digest was computed from still refers to the staged file.
    let intruder = parent.join("intruder");
    std::fs::write(&intruder, b"foreign bytes").expect("intruder");
    std::fs::rename(&intruder, &names[0]).expect("replace staging name");
    let destination = parent.join("published");
    publish(staged, &destination).expect_err("must not publish a replaced name");
    assert!(!destination.exists(), "nothing is published");
    assert_eq!(
        std::fs::read(&names[0]).expect("replaced name survives"),
        b"foreign bytes"
    );
}

#[test]
fn publish_retains_a_staging_name_that_changed_hands_after_linking() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"staged bytes", 0o644).expect("staged");
    let names = entries(&parent);
    assert_eq!(names.len(), 1, "one staging name");
    let name = names[0].clone();
    let hook_parent = parent.clone();
    let hook_name = name.clone();
    let _hook = after_publishing_link(move || {
        let intruder = hook_parent.join("intruder");
        std::fs::write(&intruder, b"foreign bytes").expect("intruder");
        std::fs::rename(&intruder, &hook_name).expect("replace staging name");
    });
    let error = publish(staged, &parent.join("published")).expect_err("must report the swap");
    assert!(
        format!("{error}").contains("no longer refers to the staged file"),
        "unexpected error: {error}"
    );
    assert_eq!(
        std::fs::read(parent.join("published")).expect("published bytes"),
        b"staged bytes"
    );
    assert_eq!(
        std::fs::read(&name).expect("retained name"),
        b"foreign bytes"
    );
}
