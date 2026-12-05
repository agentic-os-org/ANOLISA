use super::super::claim::{conflict_name, record_conflict};
use super::super::{
    after_publishing_link, fail_conflict_record, fail_marker_lookup, fail_staging_sync,
    fail_staging_write, fail_tmpfile,
};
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

/// Identities a journal would have recorded for the named staging entries.
fn recorded(names: &[&Path]) -> std::collections::BTreeSet<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;

    names
        .iter()
        .filter_map(|path| {
            let metadata = std::fs::symlink_metadata(path).ok()?;
            metadata.is_file().then(|| (metadata.dev(), metadata.ino()))
        })
        .collect()
}

fn recorded_one(identity: (u64, u64)) -> std::collections::BTreeSet<(u64, u64)> {
    std::collections::BTreeSet::from([identity])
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
    assert!(matches!(error, Error::Io(ref error) if error.raw_os_error() == Some(libc::ENOSPC)));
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
    let recorded = recorded(&[&owned]);
    let removed = remove_staging(&directory, &parent, "txn", &recorded)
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
    let recorded = recorded(&[&owned]);
    let removed = remove_staging(&directory, &parent, "txn", &recorded)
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

#[test]
fn reclaim_records_a_replacement_before_a_later_pass() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"staged bytes", 0o644).expect("staged");
    let name = entries(&parent).pop().expect("staging name");
    let intruder = parent.join("intruder");
    std::fs::write(&intruder, b"foreign bytes").expect("intruder");
    std::fs::rename(&intruder, &name).expect("replace the staging name");
    let recorded = recorded_one((staged.identity.dev, staged.identity.ino));
    drop(staged);

    let directory = std::fs::File::open(&parent).expect("staging directory");
    let first = remove_staging(&directory, &parent, "txn", &recorded).expect("first pass");
    assert_eq!(first.conflicts, vec![name.clone()]);
    assert_eq!(
        std::fs::read(&name).expect("replacement survives"),
        b"foreign bytes"
    );
    let second = remove_staging(&directory, &parent, "txn", &recorded).expect("second pass");
    assert_eq!(
        second.conflicts,
        vec![name.clone()],
        "a later pass must keep what an earlier one reported"
    );
    assert_eq!(
        std::fs::read(&name).expect("replacement survives"),
        b"foreign bytes"
    );
}

#[test]
fn replacement_keeps_its_bytes_when_the_record_cannot_be_written() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"staged bytes", 0o644).expect("staged");
    let name = entries(&parent).pop().expect("staging name");
    let expected = (staged.identity.dev, staged.identity.ino);
    let name = cstring(name.file_name().expect("staging file name")).expect("staging name");
    let intruder = parent.join("intruder");
    std::fs::write(&intruder, b"foreign bytes").expect("intruder");
    std::fs::rename(&intruder, parent.join(name.to_string_lossy().as_ref()))
        .expect("replace the staging name");
    let directory = std::fs::File::open(&parent).expect("staging directory");

    let recorded_entry = recorded_one(expected);
    let _record = fail_conflict_record(&parent);
    let error = reclaim(&directory, &parent, &name, expected)
        .expect_err("the armed fault must fire on the reclaim path");
    assert!(
        matches!(error, Error::Io(ref error) if error.raw_os_error() == Some(libc::ENOSPC)),
        "{error:?}"
    );
    drop(_record);

    // The record could not be written, so the entry stays under the move-aside
    // name whose encoded identity no longer matches the replacement.
    let scratch = scratch_name(&name, expected).expect("move-aside name");
    assert!(
        parent.join(scratch.to_string_lossy().as_ref()).exists(),
        "the replacement must stay under the move-aside name"
    );
    let cleanup = remove_staging(&directory, &parent, "txn", &recorded_entry).expect("later pass");
    assert_eq!(
        cleanup.conflicts,
        vec![parent.join(name.to_string_lossy().as_ref())]
    );
    assert_eq!(
        std::fs::read(parent.join(name.to_string_lossy().as_ref())).expect("replacement survives"),
        b"foreign bytes"
    );
}

#[test]
fn an_occupying_name_is_recorded_before_the_move_aside_stays() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"staged bytes", 0o644).expect("staged");
    let name = cstring(
        entries(&parent)
            .pop()
            .expect("staging name")
            .file_name()
            .unwrap(),
    )
    .expect("staging name");
    let expected = (staged.identity.dev, staged.identity.ino);
    let scratch = scratch_name(&name, expected).expect("move-aside name");
    std::fs::rename(
        parent.join(name.to_string_lossy().as_ref()),
        parent.join(scratch.to_string_lossy().as_ref()),
    )
    .expect("interrupted move-aside");
    std::fs::write(
        parent.join(name.to_string_lossy().as_ref()),
        b"occupant bytes",
    )
    .expect("occupant");
    let recorded = recorded_one(expected);
    drop(staged);

    let directory = std::fs::File::open(&parent).expect("staging directory");
    for pass in 0..2 {
        let cleanup = remove_staging(&directory, &parent, "txn", &recorded).expect("cleanup");
        assert!(
            cleanup
                .conflicts
                .contains(&parent.join(name.to_string_lossy().as_ref())),
            "pass {pass} must report the occupying name"
        );
        assert_eq!(
            std::fs::read(parent.join(name.to_string_lossy().as_ref())).expect("occupant"),
            b"occupant bytes",
            "pass {pass} must keep the occupant"
        );
        assert_eq!(
            std::fs::read(parent.join(scratch.to_string_lossy().as_ref())).expect("move-aside"),
            b"staged bytes",
            "pass {pass} must keep the moved-aside file"
        );
    }
}

#[test]
fn restore_scratch_ignores_names_this_transaction_cannot_generate() {
    let (_root, parent) = staging_directory();
    let foreign = [
        ".aw-conflict-reclaim-junk",
        ".aw-conflict-reclaim-1-2-foreign",
        ".aw-conflict-reclaim-1-2-.aw-staging-other-1-0",
    ];
    for name in foreign {
        std::fs::write(parent.join(name), b"kept").expect("foreign name");
    }
    let directory = std::fs::File::open(&parent).expect("staging directory");
    restore_scratch(&directory, &parent, "txn").expect("restore");
    for name in foreign {
        assert!(parent.join(name).exists(), "{name} must stay as it is");
    }
}

#[test]
fn marker_lookup_error_preserves_the_entry() {
    let (_root, parent) = staging_directory();
    let name = format!("{STAGING_PREFIX}txn-1-0");
    std::fs::write(parent.join(&name), b"kept").expect("staging file");
    std::fs::write(parent.join(format!(".aw-conflict-{name}")), b"").expect("record");
    let directory = std::fs::File::open(&parent).expect("staging directory");
    let recorded = recorded(&[&parent.join(&name)]);
    let _lookup = fail_marker_lookup(&parent);
    let error = remove_staging(&directory, &parent, "txn", &recorded)
        .expect_err("an unreadable record must surface instead of deleting");
    assert!(matches!(error, Error::Io(error) if error.raw_os_error() == Some(libc::EIO)));
    assert_eq!(
        std::fs::read(parent.join(&name)).expect("entry survives"),
        b"kept"
    );
}

#[test]
fn publish_rejects_content_written_after_staging() {
    let (_root, parent) = staging_directory();
    let _fallback = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"staged bytes", 0o644).expect("staging");
    let name = entries(&parent)
        .into_iter()
        .find(|path| {
            path.file_name()
                .is_some_and(|name| staging_name(name, "txn"))
        })
        .expect("a named staging file");
    std::fs::write(&name, b"altered bytes").expect("rewrite the staging file in place");
    let error = publish(staged, &parent.join("published"))
        .expect_err("rewritten bytes must not be published");
    assert!(
        matches!(error, Error::Invalid(ref message) if message.contains("content changed")),
        "unexpected error: {error:?}"
    );
    assert!(!parent.join("published").exists());
}

#[test]
fn restoring_our_own_entry_retires_a_stale_record() {
    let (_root, parent) = staging_directory();
    let _fallback = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"payload", 0o644).expect("staging");
    let name = entries(&parent).into_iter().next().expect("staging name");
    let original = cstring(name.file_name().expect("staging file name")).expect("cstring");
    let scratch = scratch_name(&original, (staged.identity.dev, staged.identity.ino))
        .expect("move-aside name");
    let directory = directory(&parent).expect("staging directory");
    std::fs::rename(&name, parent.join(scratch.to_string_lossy().as_ref()))
        .expect("interrupted move-aside");
    record_conflict(&directory, &parent, &original).expect("record");
    let recorded = recorded_one((staged.identity.dev, staged.identity.ino));
    drop(staged);

    restore_scratch(&directory, &parent, "txn").expect("restore");

    assert!(
        name.exists(),
        "our own entry must be back under its generated name"
    );
    assert!(
        !parent.join(conflict_name(&original)).exists(),
        "a record must not outlive the occupant it described"
    );
    assert_eq!(
        remove_staging(&directory, &parent, "txn", &recorded)
            .expect("cleanup")
            .removed,
        vec![name],
        "the restored entry is ours to reclaim again"
    );
}

#[test]
fn an_incomplete_record_does_not_abort_cleanup() {
    let (_root, parent) = staging_directory();
    let _fault = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"staged bytes", 0o644).expect("staged");
    let name = entries(&parent)
        .into_iter()
        .find(|path| super::staging_name(path.file_name().unwrap(), "txn"))
        .expect("staging entry");
    let recorded = recorded_one((staged.identity.dev, staged.identity.ino));
    let replacement = parent.join(".replacement");
    std::fs::write(&replacement, b"foreign bytes\n").expect("replacement");
    std::fs::rename(&replacement, &name).expect("replacement takes the name");
    // A crash between creating the record and writing the name leaves it empty:
    // not proof of anything, but also not a reason to abort the whole recovery.
    let record = parent.join(format!(
        ".aw-conflict-{}",
        name.file_name().unwrap().to_string_lossy()
    ));
    std::fs::write(&record, b"").expect("incomplete record");

    let directory = std::fs::File::open(&parent).expect("staging directory");
    let cleanup = remove_staging(&directory, &parent, "txn", &recorded).expect("cleanup continues");

    assert_eq!(cleanup.conflicts, vec![name.clone()]);
    assert_eq!(std::fs::read(&name).expect("kept"), b"foreign bytes\n");
    assert!(record.exists());
}

#[test]
fn retiring_a_record_leaves_a_name_it_did_not_write_alone() {
    let (_root, parent) = staging_directory();
    let directory = std::fs::File::open(&parent).expect("staging directory");
    let name = super::super::cstring(OsStr::new(".aw-staging-txn-1-2-0")).expect("name");
    record_conflict(&directory, &parent, &name).expect("record");
    let record = parent.join(conflict_name(&name));
    std::fs::write(&record, b"foreign bytes\n").expect("foreign record");

    // The record name now holds bytes this transaction never wrote, so retiring
    // it would delete an unrelated file.
    super::super::claim::retire_conflict(&directory, &parent, &name).expect("retire");

    assert_eq!(std::fs::read(&record).expect("kept"), b"foreign bytes\n");
}

#[test]
fn a_conflict_record_occupied_by_another_file_is_never_taken_over() {
    let (_root, parent) = staging_directory();
    let directory = std::fs::File::open(&parent).expect("directory");
    let _fallback = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"staged bytes", 0o644).expect("staged");
    let name = std::fs::read_dir(&parent)
        .expect("entries")
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.file_name())
        .find(|name| name.to_string_lossy().starts_with(".aw-staging-txn-"))
        .expect("staging name");
    let record = parent.join(format!(".aw-conflict-{}", name.to_string_lossy()));
    std::fs::write(&record, b"foreign record").expect("occupant");

    let recorded = record_conflict(
        &directory,
        &parent,
        &cstring(name.as_os_str()).expect("name"),
    )
    .expect("an occupied record must not abort recovery");
    assert!(!recorded, "a foreign record is not this entry's record");
    assert_eq!(std::fs::read(&record).expect("occupant"), b"foreign record");
    drop(staged);
}

#[test]
fn restoring_our_entry_leaves_a_foreign_conflict_record_alone() {
    let (_root, parent) = staging_directory();
    let directory = std::fs::File::open(&parent).expect("directory");
    let _fallback = fail_tmpfile();
    let staged = write_bytes(&parent, "txn", b"staged bytes", 0o644).expect("staged");
    let name = std::fs::read_dir(&parent)
        .expect("entries")
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.file_name())
        .find(|name| name.to_string_lossy().starts_with(".aw-staging-txn-"))
        .expect("staging name");
    let original = cstring(name.as_os_str()).expect("name");
    let record = parent.join(conflict_name(&original));
    std::fs::write(&record, b"foreign record").expect("occupant");
    let aside = parent.join(
        scratch_name(&original, (staged.identity.dev, staged.identity.ino))
            .expect("scratch")
            .to_string_lossy()
            .into_owned(),
    );
    std::fs::rename(parent.join(&name), &aside).expect("move aside");
    drop(staged);

    restore_scratch(&directory, &parent, "txn").expect("restore");
    assert_eq!(
        std::fs::read(parent.join(&name)).expect("restored"),
        b"staged bytes"
    );
    assert_eq!(std::fs::read(&record).expect("occupant"), b"foreign record");
}

/// A crash between moving a conflict record aside and deleting it leaves a name
/// whose original is the record itself. The next pass puts it back instead of
/// stranding the entry.
#[test]
fn an_interrupted_record_retirement_is_put_back() {
    use std::ffi::OsStr;

    let (_root, parent) = staging_directory();
    let directory = std::fs::File::open(&parent).expect("open directory");
    let entry = cstring(OsStr::new(".aw-staging-txn-1-0")).expect("staging name");
    let record = conflict_name(&entry);
    std::fs::write(parent.join(&record), entry.as_bytes()).expect("write record");
    let record_name = cstring(OsStr::new(&record)).expect("record name");
    let identity = identity_at(&directory, &record_name)
        .expect("record identity")
        .expect("record exists");
    let scratch = scratch_name(&record_name, identity).expect("scratch name");
    std::fs::rename(
        parent.join(&record),
        parent.join(scratch.to_str().expect("utf-8 scratch name")),
    )
    .expect("move aside");

    restore_scratch(&directory, &parent, "txn").expect("restore");

    assert!(
        parent.join(&record).exists(),
        "the record must come back under its own name"
    );
}
