//! A visible database rename must not retire recovery bytes before directory sync succeeds.

use super::*;
use crate::store::{MutationFailure, NoticeCode, RecoveryState};

mod workspace;

fn pending(fixture: &Fixture) -> journal::Journal {
    let mut entries = fs::entries(&fixture.paths.root.join("transactions")).unwrap();
    assert_eq!(entries.len(), 1);
    journal::read(&fixture.paths, &entries.remove(0)).unwrap()
}

fn transaction_directory(fixture: &Fixture) -> std::path::PathBuf {
    let mut entries = fs::entries(&fixture.paths.root.join("transactions")).unwrap();
    assert_eq!(entries.len(), 1);
    entries.remove(0)
}

#[test]
fn failed_database_directory_sync_retains_backups_until_recovery_confirms_commit() {
    let fixture = Fixture::new();
    let changes = fixture.changes(false);
    super::super::apply(&fixture.paths, &changes, &AtomicBool::new(false)).unwrap();
    let removal = crate::store::plan::uninstall(&fixture.paths, &fixture.prefix, &[]).unwrap();
    assert!(removal.ready(), "{:?}", removal.problems);

    let fault = fs::fail_database_sync(&fixture.paths.installed());
    let failure =
        crate::store::plan::execute(&fixture.paths, &removal, &AtomicBool::new(false)).unwrap_err();
    assert!(matches!(&failure.error, Error::Io(error) if error.raw_os_error() == Some(libc::EIO)));
    assert!(!failure.report.committed);
    assert_eq!(failure.report.recovery, RecoveryState::Incomplete);
    let entry = pending(&fixture);
    assert_eq!(
        disk::read(fixture.paths.installed()).unwrap(),
        entry.after_database
    );
    assert!(failure.report.notices.iter().any(
        |notice| notice.code == NoticeCode::BackupRetained && notice.path == entry.directory()
    ));
    let action = entry
        .actions
        .iter()
        .find(|action| action.path == "bin/tool")
        .unwrap();
    let backup = entry.workspace().join(&action.backup);
    assert_eq!(disk::read(&backup).unwrap(), b"new tool\n");
    assert!(!fixture.prefix.join("bin/tool").exists());
    assert!(matches!(
        Inventory::read(&fixture.paths, None),
        Err(Error::NeedsRecovery(_))
    ));

    for _ in 0..2 {
        let error = super::super::recover(&fixture.paths, &AtomicBool::new(false)).unwrap_err();
        assert!(matches!(error, Error::Io(error) if error.raw_os_error() == Some(libc::EIO)));
        assert!(entry.path().is_file());
        assert_eq!(disk::read(&backup).unwrap(), b"new tool\n");
    }
    drop(fault);
    let recovered = fixture.recover();
    assert_eq!((recovered.committed, recovered.rolled_back), (1, 0));
    assert!(recovered.conflicts.is_empty());
    assert!(!entry.directory().exists());
    assert!(!backup.exists());
    let inventory = Inventory::read(&fixture.paths, None).unwrap();
    assert!(inventory.installations[0].packages.is_empty());
    assert!(inventory.doctor().unwrap().healthy());
    drop(inventory);
    assert_eq!(fixture.recover().committed, 0);
}

#[test]
fn failed_commit_sync_keeps_rollback_material_if_the_old_database_returns() {
    let fixture = Fixture::new();
    let changes = fixture.changes(true);
    let original_record = changes.marker_before.clone().unwrap();
    let fault = fs::fail_database_sync(&fixture.paths.installed());
    let failure =
        super::super::apply(&fixture.paths, &changes, &AtomicBool::new(false)).unwrap_err();
    assert!(!failure.report.committed);
    assert_eq!(failure.report.recovery, RecoveryState::Incomplete);
    let entry = pending(&fixture);
    assert_eq!(
        disk::read(fixture.paths.installed()).unwrap(),
        entry.after_database
    );
    assert!(fixture.prefix.join("bin/tool").is_file());
    assert!(serde_json::from_slice::<RegistrationPointer>(
        &disk::read(fixture.prefix.join(".local-packages/installation.json")).unwrap()
    )
    .is_ok());
    drop(fault);

    // Model the namespace reverting after power loss before the failed directory sync.
    fixture.record(
        &fixture.paths.installed(),
        entry.before_database.as_ref().unwrap(),
        0o644,
    );
    let recovered = fixture.recover();
    assert_eq!((recovered.committed, recovered.rolled_back), (0, 1));
    assert!(recovered.conflicts.is_empty());
    assert!(!fixture.prefix.join("bin/tool").exists());
    assert_eq!(
        disk::read(fixture.prefix.join("bin/existing-tool")).unwrap(),
        b"existing tool\n"
    );
    assert_eq!(
        disk::read(fixture.prefix.join(".local-packages/installation.json")).unwrap(),
        original_record
    );
    assert!(!entry.directory().exists());
    let inventory = Inventory::read(&fixture.paths, None).unwrap();
    assert_eq!(inventory.installations.len(), 1);
    assert_eq!(inventory.installations[0].packages.len(), 1);
    assert_eq!(
        inventory.installations[0].packages[0].package_id,
        "example.existing"
    );
    drop(inventory);
    assert_eq!(fixture.recover().rolled_back, 0);
}

fn is_staging(path: &std::path::Path) -> bool {
    path.file_name()
        .and_then(|name| name.to_str())
        .is_some_and(|name| name.starts_with(".aw-staging-"))
}

fn staging_failure(fixture: &Fixture, write: bool) -> MutationFailure {
    let changes = fixture.changes(false);
    let result = if write {
        let _fault = fs::fail_staging_write(&fixture.prefix);
        super::super::apply(&fixture.paths, &changes, &AtomicBool::new(false))
    } else {
        let _fault = fs::fail_staging_sync(&fixture.prefix);
        super::super::apply(&fixture.paths, &changes, &AtomicBool::new(false))
    };
    result.unwrap_err()
}

#[test]
fn staging_only_transaction_directory_without_a_journal_is_a_conflict() {
    let fixture = Fixture::new();
    super::super::apply(
        &fixture.paths,
        &fixture.changes(false),
        &AtomicBool::new(false),
    )
    .unwrap();
    let transactions = fixture.paths.root.join("transactions");
    assert!(fs::entries(&transactions).unwrap().is_empty());

    let transaction = journal::new_id().unwrap();
    let directory = transactions.join(&transaction);
    fixture.directory(&directory);
    for index in 0..2 {
        let staging = directory.join(format!(
            ".aw-staging-{transaction}-{}-{index}",
            std::process::id()
        ));
        fixture.record(&staging, b"partial payload", 0o600);
    }

    // Without a journal nothing proves these names belong to a transaction of
    // this store, so recovery keeps every one of them and reports the conflict.
    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 0));
    assert_eq!(report.conflicts, vec![directory.clone()]);
    for index in 0..2 {
        let staging = directory.join(format!(
            ".aw-staging-{transaction}-{}-{index}",
            std::process::id()
        ));
        assert_eq!(std::fs::read(&staging).unwrap(), b"partial payload");
    }
    assert!(directory.exists());
    let again = fixture.recover();
    assert_eq!(again.conflicts, report.conflicts);

    // The unresolved conflict keeps the store from accepting new transactions.
    assert!(matches!(
        Inventory::read(&fixture.paths, None),
        Err(Error::NeedsRecovery(_))
    ));
}

#[test]
fn sigkill_between_journal_staging_creation_and_publication_is_retired() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "journal-staged-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let transactions = fixture.paths.root.join("transactions");
    let directories = fs::entries(&transactions).unwrap();
    assert_eq!(directories.len(), 1);
    let entries = fs::entries(&directories[0]).unwrap();
    assert!(entries.iter().all(|path| is_staging(path)), "{entries:?}");

    // The staged journal is adopted from its contents and then rolled back, so
    // the interrupted publication is completed instead of retired.
    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 1));
    assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
    assert!(!directories[0].exists());
    let inventory = Inventory::read(&fixture.paths, None).unwrap();
    assert!(inventory.installations.is_empty());
    assert!(inventory.doctor().unwrap().healthy());
    drop(inventory);
    assert_eq!(fixture.recover().conflicts.len(), 0);
}

#[test]
fn staging_failures_leave_no_residue_and_keep_the_database_retryable() {
    for write in [true, false] {
        let fixture = Fixture::new();
        let failure = staging_failure(&fixture, write);
        assert!(
            matches!(
                &failure.error,
                Error::Io(error)
                    if error.raw_os_error()
                        == Some(if write { libc::ENOSPC } else { libc::EIO })
            ),
            "{:?}",
            failure.error
        );
        assert!(!failure.report.committed);
        let transactions = fixture.paths.root.join("transactions");
        assert!(fs::entries(&transactions).unwrap().is_empty());
        assert!(
            !fixture.prefix.exists(),
            "rolled back prefix must disappear"
        );
        let report = fixture.recover();
        assert_eq!((report.committed, report.rolled_back), (0, 0));
        assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
        let inventory = Inventory::read(&fixture.paths, None).unwrap();
        assert!(inventory.installations.is_empty());
        assert!(inventory.doctor().unwrap().healthy());
        drop(inventory);

        // A retry planned against the rolled-back database must succeed.
        let mut retry = fixture.changes(false);
        retry.database_before = journal::current_database(&fixture.paths).unwrap();
        super::super::apply(&fixture.paths, &retry, &AtomicBool::new(false)).unwrap();
        let inventory = Inventory::read(&fixture.paths, None).unwrap();
        assert_eq!(inventory.installations[0].packages.len(), 1);
    }
}

#[test]
fn enumeration_failure_keeps_the_journal_for_a_later_recovery() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let transactions = fixture.paths.root.join("transactions");
    let directories = fs::entries(&transactions).unwrap();
    assert_eq!(directories.len(), 1);
    let entry = journal::read(&fixture.paths, &directories[0]).unwrap();
    let workspace = entry.workspace();
    let staging = fs::entries(&workspace)
        .unwrap()
        .into_iter()
        .find(|path| is_staging(path))
        .expect("staging file");

    // The aborted pass must keep the journal and the payload it cannot account
    // for: a partial entry list is not evidence that the directory is clean.
    // Fail on the readdir boundary after the staging payload was read, so the
    // error lands mid-enumeration instead of at the entrance to the call.
    let failure = fs::fail_enumeration(&workspace, 1);
    let error = super::super::recover(&fixture.paths, &AtomicBool::new(false))
        .expect_err("enumeration failure must abort recovery");
    assert!(
        matches!(error, Error::Io(ref io) if io.raw_os_error() == Some(libc::EIO)),
        "{error:?}"
    );
    drop(failure);

    assert!(
        entry.path().exists(),
        "the journal must survive the aborted pass"
    );
    assert!(staging.exists(), "the staging payload must survive");

    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 1));
    assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
    assert!(!directories[0].exists());
    assert!(!workspace.exists());
    let inventory = Inventory::read(&fixture.paths, None).unwrap();
    assert!(inventory.installations.is_empty());
    assert!(inventory.doctor().unwrap().healthy());
}

#[test]
fn extras_enumeration_failure_keeps_the_journal_for_a_later_recovery() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let transactions = fixture.paths.root.join("transactions");
    let directories = fs::entries(&transactions).unwrap();
    assert_eq!(directories.len(), 1);
    let entry = journal::read(&fixture.paths, &directories[0]).unwrap();

    // Reaching `finish` with no staging left costs several listings: `classify`
    // lists the directory, then reaps nothing, then lists it again, and `finish`
    // reaps nothing before its own `extras` listing. Skip those three and fail
    // the fourth on its readdir boundary: a partial `extras` answer must not lead
    // to journal removal.
    let failure = fs::fail_enumeration_nth(&directories[0], 1, 3);
    let error = super::super::recover(&fixture.paths, &AtomicBool::new(false))
        .expect_err("extras enumeration failure must abort recovery");
    assert!(
        matches!(error, Error::Io(ref io) if io.raw_os_error() == Some(libc::EIO)),
        "{error:?}"
    );
    drop(failure);

    assert!(
        entry.path().exists(),
        "the journal must survive the aborted extras listing"
    );
    assert!(directories[0].exists());

    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 1));
    assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
    assert!(!directories[0].exists());
    let inventory = Inventory::read(&fixture.paths, None).unwrap();
    assert!(inventory.installations.is_empty());
    assert!(inventory.doctor().unwrap().healthy());
}

#[test]
fn recovery_uninstall_rollback_restores_verified_files_and_retains_user_edits() {
    let fixture = Fixture::new();
    let changes = fixture.changes(true);
    super::super::apply(&fixture.paths, &changes, &AtomicBool::new(false)).unwrap();
    let kept = fixture.prefix.join("bin/existing-tool");
    disk::write(&kept, b"user changes\n").unwrap();
    let removal = crate::store::plan::uninstall_with_options(
        &fixture.paths,
        &fixture.prefix,
        &[],
        crate::store::plan::UninstallOptions { keep_changed: true },
    )
    .unwrap();
    assert!(removal.ready(), "{:?}", removal.problems);
    let fault = fs::fail_database_sync(&fixture.paths.installed());
    let failure =
        crate::store::plan::execute(&fixture.paths, &removal, &AtomicBool::new(false)).unwrap_err();
    assert_eq!(failure.report.recovery, RecoveryState::Incomplete);
    let entry = pending(&fixture);
    assert!(!fixture.prefix.join("bin/tool").exists());
    assert_eq!(disk::read(&kept).unwrap(), b"user changes\n");
    assert!(entry
        .actions
        .iter()
        .all(|action| action.path != "bin/existing-tool"));
    drop(fault);
    fixture.record(
        &fixture.paths.installed(),
        entry.before_database.as_ref().unwrap(),
        0o644,
    );
    let recovered = fixture.recover();
    assert_eq!((recovered.committed, recovered.rolled_back), (0, 1));
    assert!(recovered.conflicts.is_empty());
    assert_eq!(
        disk::read(fixture.prefix.join("bin/tool")).unwrap(),
        b"new tool\n"
    );
    assert_eq!(disk::read(&kept).unwrap(), b"user changes\n");
    assert_eq!(
        Inventory::read(&fixture.paths, None).unwrap().installations[0]
            .packages
            .len(),
        2
    );
}

#[test]
fn a_broken_record_does_not_stop_another_transaction() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let transactions = fixture.paths.root.join("transactions");
    let directories = fs::entries(&transactions).unwrap();
    let entry = journal::read(&fixture.paths, &directories[0]).unwrap();
    let workspace = entry.workspace();
    let staged = fs::entries(&workspace)
        .unwrap()
        .into_iter()
        .find(|path| is_staging(path))
        .expect("staging entry");
    // A crash between creating the record and writing the name leaves an empty
    // file behind. It is not proof of anything, so the entry stays a conflict.
    let record = workspace.join(format!(
        ".aw-conflict-{}",
        staged.file_name().unwrap().to_string_lossy()
    ));
    std::fs::write(&record, b"").expect("incomplete record");

    // A second, unrelated pending transaction must still be examined.
    let second = journal::new_id().unwrap();
    let second_directory = transactions.join(&second);
    fixture.directory(&second_directory);
    let stray = second_directory.join(format!(".aw-staging-{second}-{}-0", std::process::id()));
    fixture.record(&stray, b"partial payload", 0o600);

    let report = fixture.recover();
    assert!(
        report.conflicts.contains(&workspace),
        "{:?}",
        report.conflicts
    );
    assert!(
        report.conflicts.contains(&second_directory),
        "{:?}",
        report.conflicts
    );
    assert_eq!(std::fs::read(&stray).expect("kept"), b"partial payload");
    assert!(record.exists());
}

#[test]
fn journal_directory_conflict_survives_two_recovery_passes() {
    use std::os::unix::fs::MetadataExt;

    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let entry = pending(&fixture);
    let directory = entry.directory();
    let workspace = entry.workspace();
    let staged = std::fs::read_dir(&workspace)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| is_staging(path))
        .expect("staging name in the transaction workspace");
    let staged_bytes = std::fs::read(&staged).expect("staged bytes");
    let name = directory.join(staged.file_name().unwrap());
    std::fs::rename(&staged, &name).expect("journal-directory staging entry");
    let scratch = directory.join(format!(
        ".aw-conflict-reclaim-{}-{}-{}",
        std::fs::metadata(&name).unwrap().dev(),
        std::fs::metadata(&name).unwrap().ino(),
        name.file_name().unwrap().to_string_lossy()
    ));
    std::fs::rename(&name, &scratch).expect("interrupted move-aside");
    std::fs::write(&name, b"occupant bytes").expect("occupant");

    let mut reported: Option<Vec<std::path::PathBuf>> = None;
    for pass in 0..2 {
        let report = fixture.recover();
        // Both entries are kept: one occupies the generated name, the other is
        // the interrupted move-aside, and neither is the identity the journal
        // recorded for this name.
        assert!(
            report.conflicts.contains(&name) && report.conflicts.contains(&scratch),
            "pass {pass} must report both entries: {:?}",
            report.conflicts
        );
        let mut sorted = report.conflicts.clone();
        sorted.sort();
        if let Some(earlier) = &reported {
            assert_eq!(
                &sorted, earlier,
                "pass {pass} must repeat the earlier conflicts"
            );
        }
        reported = Some(sorted);
        assert_eq!(
            std::fs::read(&name).expect("occupant survives"),
            b"occupant bytes",
            "pass {pass} must keep the occupant"
        );
        assert_eq!(
            std::fs::read(&scratch).expect("move-aside survives"),
            staged_bytes,
            "pass {pass} must keep the moved-aside bytes"
        );
    }
}

/// A crash can leave the published `journal.next` and the staging name pointing
/// at the same file. Recovery retires the redundant name once, and the next pass
/// has nothing left to do.
#[test]
fn interrupted_journal_publication_is_adopted_once_and_then_a_no_op() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "journal-staged-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let directory = transaction_directory(&fixture);
    let staged = std::fs::read_dir(&directory)
        .expect("transaction directory")
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.path())
        .find(|path| is_staging(path))
        .expect("a staged journal");
    std::fs::hard_link(&staged, directory.join("journal.next")).expect("hard link");

    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 1));
    assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
    assert!(!staged.exists(), "the redundant name must be retired");

    let again = fixture.recover();
    assert_eq!((again.committed, again.rolled_back), (0, 0));
    assert!(again.conflicts.is_empty(), "{:?}", again.conflicts);
}

/// A `journal.next` that is a different file from the staged journal is not
/// ours to overwrite: recovery reports it and leaves both names in place.
#[test]
fn a_journal_next_with_another_identity_is_reported() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "journal-staged-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let directory = transaction_directory(&fixture);
    let staged = std::fs::read_dir(&directory)
        .expect("transaction directory")
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.path())
        .find(|path| is_staging(path))
        .expect("a staged journal");
    std::fs::copy(&staged, directory.join("journal.next")).expect("distinct copy");

    let report = fixture.recover();
    assert!(
        report.conflicts.iter().any(|path| path == &staged),
        "{:?}",
        report.conflicts
    );
    assert!(staged.exists(), "the staged journal must survive");
}

/// A directory under a staging name is left for the conflict report instead of
/// failing the pass with `EISDIR`.
#[test]
fn a_directory_under_a_staging_name_does_not_abort_recovery() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "journal-staged-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let directory = transaction_directory(&fixture);
    let staged = std::fs::read_dir(&directory)
        .expect("transaction directory")
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.path())
        .find(|path| is_staging(path))
        .expect("a staged journal");
    std::fs::remove_file(&staged).expect("remove the staged journal");
    std::fs::create_dir(&staged).expect("directory in its place");

    let report = fixture.recover();
    assert!(
        report.conflicts.iter().any(|path| path == &directory),
        "{:?}",
        report.conflicts
    );
    assert!(staged.is_dir(), "the directory must survive");
}
