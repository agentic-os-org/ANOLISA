//! Encoded bounds use the journal serializer without creating deep payload directories.

use super::*;
use crate::store::{
    database::{InstalledDatabase, MAX_DATABASE_BYTES},
    tests::{capacity_changes, create_parents},
};
use std::{fs, path::PathBuf};

#[test]
fn existing_parents_keep_the_same_conservative_byte_reservation() {
    let root = tempfile::tempdir().unwrap();
    let (paths, changes) = capacity_changes(root.path());
    let before = encoded_bytes(&paths, &changes, false).unwrap();
    create_parents(&changes.prefix);
    assert_eq!(directories(&paths, &changes).unwrap(), 0);
    assert_eq!(encoded_bytes(&paths, &changes, false).unwrap(), before);
}

#[test]
fn locator_removal_reserves_its_existing_identity() {
    let root = tempfile::tempdir().unwrap();
    let (paths, mut changes) = capacity_changes(root.path());
    changes.marker_before = Some(b"{}".to_vec());
    changes.marker_after = None;
    let entry = bounded_journal(&paths, &changes, false).unwrap();
    let locator_actions = entry
        .actions
        .iter()
        .filter(|action| action.path == ".local-packages/installation.json")
        .collect::<Vec<_>>();
    assert_eq!(locator_actions.len(), 1);
    assert!(locator_actions[0].before.is_some());
    assert!(locator_actions[0].after.is_none());
}

#[test]
fn future_removal_reserves_maximum_snapshots_despite_current_database_growth() {
    let root = tempfile::tempdir().unwrap();
    let (paths, mut changes) = capacity_changes(root.path());
    let before = encoded_bytes(&paths, &changes, true).unwrap();
    let mut database = serde_json::to_vec(&InstalledDatabase {
        schema_version: 1,
        generation: 0,
        installations: Vec::new(),
    })
    .unwrap();
    database.extend(std::iter::repeat_n(b'\n', 4096));
    changes.database_before = Some(database);
    assert_eq!(encoded_bytes(&paths, &changes, true).unwrap(), before);
    assert!(before >= 4 * MAX_DATABASE_BYTES);
}

#[test]
fn counted_journal_matches_real_serde_and_bounds_shorter_runtime_identities() {
    let root = tempfile::tempdir().unwrap();
    let (paths, mut changes) = capacity_changes(root.path());
    let mut before = serde_json::to_vec(&InstalledDatabase {
        schema_version: 1,
        generation: 0,
        installations: Vec::new(),
    })
    .unwrap();
    before.extend_from_slice(b"\n\t");
    changes.database_before = Some(before);
    let mut entry = bounded_journal(&paths, &changes, false).unwrap();
    let bound = encoded_bytes(&paths, &changes, false).unwrap();
    assert_eq!(bound, serde_json::to_vec(&entry).unwrap().len() as u64);
    entry.transaction_id = "txn-1-2-3".into();
    for action in &mut entry.actions {
        for value in action.before.iter_mut().chain(action.after.iter_mut()) {
            value.dev = 1;
            value.ino = 2;
            value.mode = 0o755;
        }
        action.active = true;
    }
    assert!(bound > serde_json::to_vec(&entry).unwrap().len() as u64);
    assert!(!changes.prefix.exists());
    assert!(!paths.root.exists());
    assert_eq!(fs::read_dir(root.path()).unwrap().count(), 0);
}

#[test]
fn deep_parent_paths_and_locator_actions_enter_the_encoded_budget() {
    let root = tempfile::tempdir().unwrap();
    let (paths, mut changes) = capacity_changes(root.path());
    let name = format!("share/{}/quoted\"/tab\t/雪/tool", "long".repeat(40));
    let source = changes.writes.remove("bin/tool").unwrap();
    changes.writes.insert(name.clone(), source);
    changes.marker_before = Some(b"{}".to_vec());
    let entry = bounded_journal(&paths, &changes, false).unwrap();
    assert_eq!(entry.actions.len(), actions(&paths, &changes).unwrap());
    assert!(entry.directories.contains_key(".local-packages"));
    let parent = PathBuf::from(name)
        .parent()
        .unwrap()
        .to_string_lossy()
        .into_owned();
    assert!(entry.directories.contains_key(&parent));
    let with_parents = encoded_bytes(&paths, &changes, false).unwrap();
    let mut without_parents = entry;
    without_parents.directories.clear();
    assert!(with_parents > serde_json::to_vec(&without_parents).unwrap().len() as u64);
    assert_eq!(fs::read_dir(root.path()).unwrap().count(), 0);
}
