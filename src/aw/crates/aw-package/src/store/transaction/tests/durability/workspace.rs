//! Workspace ownership and cleanup recovery.

use super::*;
use std::os::unix::fs::symlink;

#[test]
fn staging_cleanup_never_deletes_unrecognized_files() {
    let fixture = Fixture::new();
    super::super::super::apply(
        &fixture.paths,
        &fixture.changes(false),
        &AtomicBool::new(false),
    )
    .unwrap();
    let transactions = fixture.paths.root.join("transactions");
    let transaction = journal::new_id().unwrap();
    let directory = transactions.join(&transaction);
    fixture.directory(&directory);
    let staging = directory.join(format!(
        ".aw-staging-{transaction}-{}-0",
        std::process::id()
    ));
    fixture.record(&staging, b"partial payload", 0o600);
    let unrelated = directory.join("unrelated");
    fixture.record(&unrelated, b"foreign bytes", 0o600);

    // Nothing in this directory identifies the staging name as ours: without a
    // journal there is no recorded identity, so every entry survives and the
    // conflict is reported instead of guessed away.
    let report = fixture.recover();
    assert!(
        report.conflicts.contains(&directory),
        "{:?}",
        report.conflicts
    );
    assert_eq!(
        std::fs::read(&staging).expect("staging file survives"),
        b"partial payload"
    );
    assert_eq!(std::fs::read(&unrelated).unwrap(), b"foreign bytes");
}

#[test]
fn sigkill_after_workspace_staging_creation_leaves_no_recovery_conflict() {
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
    let leftovers = fs::entries(&workspace).unwrap();
    assert!(
        leftovers.iter().any(|path| is_staging(path)),
        "{leftovers:?}"
    );
    assert!(matches!(
        Inventory::read(&fixture.paths, None),
        Err(Error::NeedsRecovery(_))
    ));

    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 1));
    assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
    assert!(!directories[0].exists());
    assert!(!workspace.exists());
    let inventory = Inventory::read(&fixture.paths, None).unwrap();
    assert!(inventory.installations.is_empty());
    assert!(inventory.doctor().unwrap().healthy());
    drop(inventory);
    assert_eq!(fixture.recover().rolled_back, 0);
}

#[test]
fn replacement_workspace_bytes_survive_recovery() {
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
    assert!(
        fs::entries(&workspace)
            .unwrap()
            .iter()
            .any(|path| is_staging(path)),
        "the crash must leave a staging file behind"
    );

    let recorded = fs::directory_identity(&workspace).unwrap();
    let journaled = entry.workspace_identity.clone().unwrap();
    assert_eq!((recorded.dev, recorded.ino), (journaled.dev, journaled.ino));

    // Replace the workspace with a new inode that reuses a staging basename.
    // The replacement directory is allocated while the original still exists,
    // so the filesystem cannot hand the original inode number back to it.
    // Recovery must not delete bytes it cannot attribute to this transaction.
    let replacement = workspace.with_file_name(format!(".replacement-{}", entry.transaction_id));
    std::fs::create_dir(&replacement).unwrap();
    std::fs::remove_dir_all(&workspace).unwrap();
    std::fs::rename(&replacement, &workspace).unwrap();
    let replaced = fs::directory_identity(&workspace).unwrap();
    assert_ne!(
        (recorded.dev, recorded.ino),
        (replaced.dev, replaced.ino),
        "the replacement directory must use a new inode"
    );
    let foreign = workspace.join(format!(".aw-staging-{}-4242-7", entry.transaction_id));
    std::fs::write(&foreign, b"foreign bytes\n").unwrap();

    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 0));
    assert_eq!(report.conflicts, vec![workspace.clone()]);
    assert_eq!(std::fs::read(&foreign).unwrap(), b"foreign bytes\n");
    assert!(workspace.exists());

    // Recovery is idempotent: the same bytes still conflict on the next pass.
    let report = fixture.recover();
    assert_eq!(report.conflicts, vec![workspace]);
    assert_eq!(std::fs::read(&foreign).unwrap(), b"foreign bytes\n");
}

#[test]
fn workspace_replaced_after_identity_check_keeps_foreign_bytes() {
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
    let name = fs::entries(&workspace)
        .unwrap()
        .into_iter()
        .find(|path| is_staging(path))
        .and_then(|path| path.file_name().map(std::ffi::OsString::from))
        .expect("staging file");
    let replacement = workspace.with_file_name(format!(".replacement-{}", entry.transaction_id));
    std::fs::create_dir(&replacement).unwrap();
    let moved = workspace.clone();
    let foreign_name = name.clone();
    let _hook = fs::replace_workspace_after_check(move || {
        std::fs::remove_dir_all(&moved).unwrap();
        std::fs::rename(&replacement, &moved).unwrap();
        std::fs::write(moved.join(&foreign_name), b"foreign bytes\n").unwrap();
    });

    // Recovery verifies the recorded workspace, then the replacement lands in
    // that window: cleanup must stay on the verified inode and keep the bytes.
    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 0));
    assert_eq!(report.conflicts, vec![workspace.clone()]);
    assert_eq!(
        std::fs::read(workspace.join(&name)).unwrap(),
        b"foreign bytes\n"
    );

    // Repeated recovery reports the same conflict without touching the bytes.
    let report = fixture.recover();
    assert_eq!(report.conflicts, vec![workspace.clone()]);
    assert_eq!(
        std::fs::read(workspace.join(&name)).unwrap(),
        b"foreign bytes\n"
    );
}

#[test]
fn workspace_recreated_at_the_same_path_keeps_foreign_bytes() {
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
    assert!(
        entry.workspace_nonce.is_some(),
        "the journal must record the workspace nonce"
    );

    // Drop the original workspace and recreate the same path; Linux can hand the
    // inode the journal recorded straight back to this unrelated directory.
    std::fs::remove_dir_all(&workspace).unwrap();
    std::fs::create_dir(&workspace).unwrap();
    let foreign = workspace.join(format!(".aw-staging-{}-4242-7", entry.transaction_id));
    std::fs::write(&foreign, b"foreign bytes\n").unwrap();

    // A matching (dev, ino) is not proof of ownership: the marker is missing, so
    // recovery reports a conflict and leaves every byte alone.
    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 0));
    assert_eq!(report.conflicts, vec![workspace.clone()]);
    assert_eq!(std::fs::read(&foreign).unwrap(), b"foreign bytes\n");

    // Repeated recovery reaches the same verdict without deleting anything.
    let report = fixture.recover();
    assert_eq!(report.conflicts, vec![workspace]);
    assert_eq!(std::fs::read(&foreign).unwrap(), b"foreign bytes\n");
}

#[test]
fn staging_names_outside_the_generated_format_are_conflicts() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let entry = pending(&fixture);
    let workspace = entry.workspace();
    let staging = fs::entries(&workspace)
        .unwrap()
        .into_iter()
        .find(|path| is_staging(path))
        .expect("staging file");

    // The transaction owns `.aw-staging-<id>-<pid>-<sequence>` only. A neighbour
    // that merely shares the prefix is not ours to reclaim.
    let foreign = workspace.join(format!(".aw-staging-{}-notes", entry.transaction_id));
    std::fs::write(&foreign, b"unrelated bytes\n").unwrap();

    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 0));
    assert_eq!(report.conflicts, vec![workspace.clone()]);
    assert_eq!(std::fs::read(&foreign).unwrap(), b"unrelated bytes\n");
    assert!(staging.exists(), "the owned staging payload must survive");

    let report = fixture.recover();
    assert_eq!(report.conflicts, vec![workspace]);
    assert_eq!(std::fs::read(&foreign).unwrap(), b"unrelated bytes\n");
}

#[test]
fn marker_only_workspace_finishes_a_later_recovery() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let entry = pending(&fixture);
    let workspace = entry.workspace();
    for path in fs::entries(&workspace).unwrap() {
        if is_staging(&path) {
            std::fs::remove_file(&path).unwrap();
        }
    }
    assert_eq!(
        fs::entries(&workspace).unwrap().len(),
        1,
        "only the ownership marker remains"
    );

    // A crash between staging removal and marker retirement must leave enough
    // evidence for the next pass: the marker name still carries the nonce.
    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 1));
    assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
    assert!(!workspace.exists());
    assert!(!entry.directory().exists());
}

#[test]
fn replacement_workspace_with_another_marker_is_a_conflict() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let entry = pending(&fixture);
    let workspace = entry.workspace();
    std::fs::remove_dir_all(&workspace).unwrap();
    std::fs::create_dir(&workspace).unwrap();

    // A replacement that guesses the marker shape but carries another nonce, or
    // leaves only a half-written temporary, is not proven ours.
    let refused = workspace.join(format!(".aw-workspace-nonce.{}", "0".repeat(64)));
    std::fs::write(&refused, b"").unwrap();
    let temporary = workspace.join(".aw-workspace-nonce.tmp");
    std::fs::write(&temporary, b"n").unwrap();
    let foreign = workspace.join(format!(".aw-staging-{}-4242-7", entry.transaction_id));
    std::fs::write(&foreign, b"foreign bytes\n").unwrap();

    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 0));
    assert_eq!(report.conflicts, vec![workspace.clone()]);
    assert_eq!(std::fs::read(&foreign).unwrap(), b"foreign bytes\n");
    assert!(refused.exists());
    assert!(temporary.exists());
}

#[test]
fn sigkill_right_after_claiming_the_workspace_is_retired() {
    let fixture = Fixture::new();
    fixture.kill_with_env("workspace-claimed", false, &[]);
    let entry = pending(&fixture);
    let workspace = entry.workspace();
    let leftovers = fs::entries(&workspace).unwrap();
    assert_eq!(leftovers.len(), 1, "{leftovers:?}");
    assert!(
        leftovers[0]
            .file_name()
            .is_some_and(|name| name.to_string_lossy().starts_with(".aw-workspace-nonce.")),
        "the marker must be the only entry"
    );

    // Nothing was staged yet, so the marker alone is enough evidence: recovery
    // retires the claimed workspace and rolls the transaction back.
    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 1));
    assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
    assert!(!workspace.exists());
    assert!(!entry.directory().exists());
    let inventory = Inventory::read(&fixture.paths, None).unwrap();
    assert!(inventory.installations.is_empty());
}

#[test]
fn sigkill_after_recording_the_nonce_retires_the_empty_workspace() {
    let fixture = Fixture::new();
    fixture.kill_with_env("workspace-recorded", false, &[]);
    let entry = pending(&fixture);
    let workspace = entry.workspace();
    assert!(
        entry.workspace_nonce.is_some(),
        "the journal must already carry the nonce"
    );
    assert!(
        fs::entries(&workspace).unwrap().is_empty(),
        "the marker is not written yet"
    );

    // A crash between the journal write and the marker leaves an empty directory;
    // it holds no evidence and nothing to lose, so recovery retires it.
    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 1));
    assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
    assert!(!workspace.exists());
}

#[test]
fn staging_entry_shaped_like_a_directory_is_a_conflict() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let entry = pending(&fixture);
    let workspace = entry.workspace();
    let staged = fs::entries(&workspace)
        .unwrap()
        .into_iter()
        .find(|path| is_staging(path))
        .expect("staging file");
    let directory = workspace.join(format!(".aw-staging-{}-4242-9", entry.transaction_id));
    std::fs::create_dir(&directory).unwrap();

    // A directory that copies a canonical staging name cannot be reclaimed with
    // unlinkat; recovery reports a conflict and aborts instead of erroring out.
    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 0));
    assert_eq!(report.conflicts, vec![workspace.clone()]);
    assert!(directory.is_dir());
    assert!(staged.exists());

    // Removing the impostor by hand restores the previous state, and the next
    // pass finishes the rollback.
    std::fs::remove_dir(&directory).unwrap();
    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 1));
    assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
    assert!(!workspace.exists());
}

#[test]
fn workspace_moved_away_after_the_crash_preserves_both_directories() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let entry = pending(&fixture);
    let workspace = entry.workspace();
    let moved = workspace.with_file_name(format!(
        "{}-moved",
        workspace.file_name().unwrap().to_string_lossy()
    ));
    std::fs::rename(&workspace, &moved).unwrap();
    std::fs::create_dir(&workspace).unwrap();
    let foreign = workspace.join("foreign.bin");
    std::fs::write(&foreign, b"foreign bytes\n").unwrap();

    // The replacement at the recorded path carries no marker, so recovery refuses
    // it; the directory it cannot see any more is never touched either.
    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 0));
    assert_eq!(report.conflicts, vec![workspace]);
    assert_eq!(std::fs::read(&foreign).unwrap(), b"foreign bytes\n");
    assert!(moved.is_dir());
}

#[test]
fn a_replacement_present_at_the_first_pass_is_kept_and_reported() {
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
    let replacement = workspace.join(".replacement");
    std::fs::write(&replacement, b"foreign bytes\n").expect("replacement");
    std::fs::rename(&replacement, &staged).expect("replacement takes the name");

    for pass in 0..2 {
        let report = fixture.recover();
        assert_eq!(report.conflicts, vec![workspace.clone()], "pass {pass}");
        assert_eq!(
            std::fs::read(&staged).expect("kept"),
            b"foreign bytes\n",
            "pass {pass} must keep a replacement it never recorded"
        );
    }
}

#[test]
fn journal_staging_name_shaped_like_a_symlink_is_a_conflict() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let transactions = fixture.paths.root.join("transactions");
    let directories = fs::entries(&transactions).unwrap();
    let entry = journal::read(&fixture.paths, &directories[0]).unwrap();
    let target = fixture.paths.root.join("target");
    fixture.record(&target, b"target bytes\n", 0o600);
    // The journal directory is cleaned through the same name pattern as the
    // workspace, so a symlink that copies a generated name must survive.
    let link = directories[0].join(format!(
        ".aw-staging-{}-{}-0",
        entry.transaction_id,
        std::process::id()
    ));
    symlink(&target, &link).unwrap();

    let report = fixture.recover();
    // The symlink is reported by its own path: the name is ours, the entry is
    // not, so it is kept and named in the conflict list.
    assert_eq!(report.conflicts, vec![link.clone()]);
    assert!(
        link.symlink_metadata().is_ok(),
        "recovery must not unlink a symlink that only shares the name"
    );
    assert_eq!(std::fs::read(&target).unwrap(), b"target bytes\n");
}

#[test]
fn empty_replacement_directory_with_a_different_identity_is_a_conflict() {
    let fixture = Fixture::new();
    fixture.kill_with_env("workspace-recorded", false, &[]);
    let transactions = fixture.paths.root.join("transactions");
    let directories = fs::entries(&transactions).unwrap();
    let entry = journal::read(&fixture.paths, &directories[0]).unwrap();
    let workspace = entry.workspace();
    assert!(fs::entries(&workspace).unwrap().is_empty());
    let recorded = entry.workspace_identity.clone().unwrap();
    // Move the original aside first so the new directory cannot reuse its inode,
    // then leave an empty replacement at the recorded path.
    let moved = workspace.with_file_name(format!(".moved-{}", entry.transaction_id));
    std::fs::rename(&workspace, &moved).unwrap();
    std::fs::create_dir(&workspace).unwrap();
    let replaced = fs::directory_identity(&workspace).unwrap();
    assert_ne!((recorded.dev, recorded.ino), (replaced.dev, replaced.ino));

    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 0));
    assert_eq!(report.conflicts, vec![workspace.clone()]);
    assert!(workspace.exists());
    assert!(moved.exists());
}

fn staging_names(workspace: &std::path::Path) -> Vec<std::path::PathBuf> {
    fs::entries(workspace)
        .expect("workspace entries")
        .into_iter()
        .filter(|path| is_staging(path))
        .collect()
}

#[test]
fn recorded_publication_conflict_survives_two_recovery_passes() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let entry = pending(&fixture);
    let workspace = entry.workspace();
    let before = staging_names(&workspace);
    let _fallback = fs::fail_tmpfile();
    let staged = fs::write_bytes(
        &workspace,
        &entry.transaction_id,
        b"replacement target",
        0o644,
    )
    .expect("staged");
    let after = staging_names(&workspace);
    let name = after
        .iter()
        .find(|path| !before.contains(path))
        .expect("new staging name")
        .clone();
    // A same-account process replaces the private name after the descriptor was
    // linked into place, so publication has to notice the swap and keep the entry.
    let hook_workspace = workspace.clone();
    let hook_name = name.clone();
    let _hook = fs::after_publishing_link(move || {
        let intruder = hook_workspace.join("intruder");
        std::fs::write(&intruder, b"foreign bytes\n").expect("intruder");
        std::fs::rename(&intruder, &hook_name).expect("replace staging name");
    });
    fs::publish(staged, &fixture.paths.root.join("published"))
        .expect_err("publication must report the swap");
    let record = workspace.join(format!(
        ".aw-conflict-{}",
        name.file_name().unwrap().to_string_lossy()
    ));
    assert!(record.exists(), "the conflict must be recorded");
    for pass in 0..2 {
        let report = fixture.recover();
        assert_eq!(report.conflicts, vec![workspace.clone()], "pass {pass}");
        assert_eq!(
            std::fs::read(&name).expect("replacement survives"),
            b"foreign bytes\n",
            "pass {pass}"
        );
    }
}

#[test]
fn interrupted_reclaim_is_finished_by_the_next_recovery() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let directory = fs::entries(&fixture.paths.root.join("transactions")).unwrap();
    let entry = journal::read(&fixture.paths, &directory[0]).unwrap();
    let workspace = entry.workspace();
    let staged = fs::entries(&workspace)
        .unwrap()
        .into_iter()
        .find(|path| is_staging(path))
        .expect("a named staging file");
    let original = staged.file_name().unwrap().to_string_lossy().into_owned();
    let identity = std::fs::metadata(&staged).unwrap();
    let scratch = workspace.join(format!(
        ".aw-conflict-reclaim-{}-{}-{original}",
        std::os::unix::fs::MetadataExt::dev(&identity),
        std::os::unix::fs::MetadataExt::ino(&identity),
    ));
    std::fs::rename(&staged, &scratch).unwrap();

    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 1));
    assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
    assert!(!workspace.exists(), "the workspace must be retired");
    assert!(!scratch.exists(), "the scratch entry must be reclaimed");
}

#[test]
fn reclaim_scratch_keeps_both_sides_when_the_original_name_is_taken() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let directory = fs::entries(&fixture.paths.root.join("transactions")).unwrap();
    let entry = journal::read(&fixture.paths, &directory[0]).unwrap();
    let workspace = entry.workspace();
    let staged = fs::entries(&workspace)
        .unwrap()
        .into_iter()
        .find(|path| is_staging(path))
        .expect("a named staging file");
    let original = staged.file_name().unwrap().to_string_lossy().into_owned();
    let identity = std::fs::metadata(&staged).unwrap();
    let scratch = workspace.join(format!(
        ".aw-conflict-reclaim-{}-{}-{original}",
        std::os::unix::fs::MetadataExt::dev(&identity),
        std::os::unix::fs::MetadataExt::ino(&identity),
    ));
    std::fs::rename(&staged, &scratch).unwrap();
    std::fs::write(&staged, b"foreign bytes\n").unwrap();

    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 0));
    assert_eq!(report.conflicts, vec![workspace.clone()]);
    assert_eq!(std::fs::read(&staged).unwrap(), b"foreign bytes\n");
    assert!(
        scratch.exists(),
        "the interrupted entry must stay for review"
    );
}

#[test]
fn empty_workspace_without_a_marker_is_retired() {
    let fixture = Fixture::new();
    fixture.kill_with_env(
        "staged-bytes-unpublished",
        false,
        &[("AW_PACKAGE_TEST_FORCE_FALLBACK", "yes")],
    );
    let directory = fs::entries(&fixture.paths.root.join("transactions")).unwrap();
    let entry = journal::read(&fixture.paths, &directory[0]).unwrap();
    let workspace = entry.workspace();
    for path in fs::entries(&workspace).unwrap() {
        std::fs::remove_file(path).unwrap();
    }

    let report = fixture.recover();
    assert_eq!((report.committed, report.rolled_back), (0, 1));
    assert!(report.conflicts.is_empty(), "{:?}", report.conflicts);
    assert!(!workspace.exists());
}

#[test]
fn empty_workspace_without_a_recorded_identity_is_a_conflict() {
    let fixture = Fixture::new();
    fixture.kill("workspace-created", false);
    let journal = pending(&fixture);
    let workspace = journal.workspace();
    assert!(workspace.is_dir(), "the crash left an empty workspace");

    let first = fixture.recover();
    assert_eq!((first.committed, first.rolled_back), (0, 0));
    assert_eq!(first.conflicts, vec![workspace.clone()]);
    assert!(workspace.is_dir(), "an unproven directory is not removed");

    let second = fixture.recover();
    assert_eq!(second.conflicts, vec![workspace.clone()]);
    assert!(workspace.is_dir());
}
