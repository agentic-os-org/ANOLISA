//! Small byte-limit seams exercise current operations and future complete removal.

use super::*;
use crate::store::{
    database::Scope,
    plan::Action,
    tests::{capacity_changes, create_parents},
};
use std::{fs, sync::atomic::AtomicBool};

fn fixture(root: &std::path::Path) -> (DatabasePaths, ChangeSet, PackagePlan) {
    let (paths, changes) = capacity_changes(root);
    create_parents(&changes.prefix);
    let plan = PackagePlan {
        format: 1,
        action: Action::Install,
        prefix: changes.prefix.clone(),
        scope: Scope::User,
        expected_generation: None,
        installation_id: None,
        added: Vec::new(),
        removed: Vec::new(),
        files: Vec::new(),
        preserved: Vec::new(),
        dependencies: Vec::new(),
        problems: Vec::new(),
        changes: Some(changes.clone()),
        database_root: paths.root.clone(),
        database_manager: paths.manager(),
    };
    (paths, changes, plan)
}

#[test]
fn encoded_byte_overflow_blocks_execution_before_any_database_or_payload_write() {
    let root = tempfile::tempdir().unwrap();
    let (paths, changes, mut plan) = fixture(root.path());
    let bytes = transaction::capacity::encoded_bytes(&paths, &changes, false).unwrap();
    check_byte_limit(&paths, &mut plan, &changes, false, bytes - 1).unwrap();
    assert!(plan
        .problems
        .iter()
        .any(|problem| problem.code == "transaction_limit"));
    assert!(crate::store::plan::execute(&paths, &plan, &AtomicBool::new(false)).is_err());
    assert!(!paths.root.exists());
    assert!(!changes.prefix.join("bin/tool").exists());
    assert_eq!(
        fs::read_dir(changes.prefix.join(".local-packages"))
            .unwrap()
            .count(),
        0
    );
}

#[test]
fn installation_admission_reserves_the_future_whole_removal_encoded_budget() {
    let root = tempfile::tempdir().unwrap();
    let (paths, changes, plan) = fixture(root.path());
    let current = transaction::capacity::encoded_bytes(&paths, &changes, false).unwrap();
    let mut operation_only = plan.clone();
    check_byte_limit(&paths, &mut operation_only, &changes, false, current).unwrap();
    assert!(operation_only.ready());
    let mut admission = plan;
    check_byte_limit(&paths, &mut admission, &changes, true, current).unwrap();
    assert!(admission
        .problems
        .iter()
        .any(|problem| problem.code == "installation_limit"));
    assert!(crate::store::plan::execute(&paths, &admission, &AtomicBool::new(false)).is_err());
    assert!(!paths.root.exists());
    assert!(!changes.prefix.join("bin/tool").exists());
}
