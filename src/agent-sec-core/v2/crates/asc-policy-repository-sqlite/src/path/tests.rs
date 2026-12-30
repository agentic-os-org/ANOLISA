//! Startup path selection must preserve existing Policy state across permission changes.

use super::*;
use crate::SqlitePolicyRepository;

fn fixture() -> (tempfile::TempDir, PathBuf, PathBuf) {
    let root = tempfile::Builder::new()
        .permissions(std::fs::Permissions::from_mode(0o700))
        .tempdir_in("/tmp")
        .unwrap();
    let legacy = root.path().join("log/agent-sec/policy-state.db");
    let state = root.path().join("lib/agent-sec/policy/policy-state.db");
    for path in [&legacy, &state] {
        let parent = path.parent().unwrap();
        std::fs::create_dir_all(parent).unwrap();
        std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o700)).unwrap();
    }
    for ancestor in ["log", "lib", "lib/agent-sec"] {
        std::fs::set_permissions(root.path().join(ancestor), Permissions::from_mode(0o755))
            .unwrap();
    }
    (root, legacy, state)
}

fn group_writable_ancestor(legacy: &Path) -> PathBuf {
    let log = legacy.parent().unwrap().parent().unwrap().to_path_buf();
    std::fs::set_permissions(&log, std::fs::Permissions::from_mode(0o775)).unwrap();
    log
}

#[test]
fn dproc_023_selection_checks_both_existing_databases_before_initialization() {
    for legacy_safe in [true, false] {
        for legacy_exists in [false, true] {
            for state_exists in [false, true] {
                let (_root, legacy, state) = fixture();
                for (path, exists) in [(&legacy, legacy_exists), (&state, state_exists)] {
                    if exists {
                        drop(SqlitePolicyRepository::open(path).unwrap());
                    }
                }
                if !legacy_safe {
                    group_writable_ancestor(&legacy);
                }
                let before: Vec<_> = [&legacy, &state]
                    .into_iter()
                    .map(|path| {
                        std::fs::metadata(path)
                            .ok()
                            .map(|m| (m.dev(), m.ino(), std::fs::read(path).unwrap()))
                    })
                    .collect();
                let result = select_policy_database_path(&legacy, Some(&state));
                if legacy_exists && (!legacy_safe || state_exists) {
                    let error = result.unwrap_err().to_string();
                    assert!(error.contains(&legacy.display().to_string()), "{error}");
                    assert!(error.contains(&state.display().to_string()), "{error}");
                    if state_exists {
                        assert!(error.contains("both"), "{error}");
                        assert!(!error.contains("mv "), "{error}");
                    } else {
                        for expected in [
                            "mode=0775",
                            "systemctl stop agent-sec-core.service",
                            "mv -n --",
                            "-wal",
                            "-shm",
                            "-journal",
                            "AGENT_SEC_DATA_DIR unset",
                        ] {
                            assert!(error.contains(expected), "{error}");
                        }
                    }
                } else {
                    let expected = if legacy_exists { &legacy } else { &state };
                    assert_eq!(&result.unwrap(), expected);
                }
                let after: Vec<_> = [&legacy, &state]
                    .into_iter()
                    .map(|path| {
                        std::fs::metadata(path)
                            .ok()
                            .map(|m| (m.dev(), m.ino(), std::fs::read(path).unwrap()))
                    })
                    .collect();
                assert_eq!(before, after);
            }
        }
    }
}

#[test]
fn state_database_survives_restoring_log_permissions() {
    let (_root, legacy, state) = fixture();
    let ancestor = group_writable_ancestor(&legacy);
    let selected = select_policy_database_path(&legacy, Some(&state)).unwrap();
    assert_eq!(selected, state);
    drop(SqlitePolicyRepository::open(&selected).unwrap());
    std::fs::set_permissions(&ancestor, std::fs::Permissions::from_mode(0o755)).unwrap();
    assert_eq!(
        select_policy_database_path(&legacy, Some(&state)).unwrap(),
        state
    );
    assert!(!legacy.exists());
    SqlitePolicyRepository::open(&state).unwrap();
}

#[test]
fn owned_selected_leaf_is_repaired_and_remains_selected_across_restarts() {
    for existing in [false, true] {
        for explicit in [false, true] {
            let (_root, legacy, state) = fixture();
            if existing {
                drop(SqlitePolicyRepository::open(&legacy).unwrap());
            }
            let selected = if existing || explicit {
                &legacy
            } else {
                &state
            };
            let leaf = selected.parent().unwrap();
            let ancestor = leaf.parent().unwrap();
            let ancestor_mode = std::fs::metadata(ancestor).unwrap().mode();
            std::fs::set_permissions(leaf, std::fs::Permissions::from_mode(0o755)).unwrap();
            let state_path = (!explicit).then_some(state.as_path());
            assert_eq!(
                select_policy_database_path(&legacy, state_path).unwrap(),
                *selected
            );
            assert_eq!(std::fs::metadata(leaf).unwrap().mode() & 0o777, 0o700);
            assert_eq!(std::fs::metadata(ancestor).unwrap().mode(), ancestor_mode);
            drop(SqlitePolicyRepository::open(selected).unwrap());
            let before = std::fs::read(selected).unwrap();
            let identity = std::fs::metadata(selected).unwrap().ino();
            assert_eq!(
                select_policy_database_path(&legacy, state_path).unwrap(),
                *selected
            );
            drop(SqlitePolicyRepository::open(selected).unwrap());
            assert_eq!(std::fs::metadata(selected).unwrap().ino(), identity);
            assert_eq!(std::fs::read(selected).unwrap(), before);
            assert_eq!(legacy.exists(), existing || explicit);
            assert_eq!(state.exists(), !existing && !explicit);
        }
    }
}

#[test]
fn conflicting_databases_are_rejected_before_repairing_leaf_permissions() {
    let (_root, legacy, state) = fixture();
    for path in [&legacy, &state] {
        drop(SqlitePolicyRepository::open(path).unwrap());
    }
    let leaf = legacy.parent().unwrap();
    std::fs::set_permissions(leaf, std::fs::Permissions::from_mode(0o755)).unwrap();
    assert!(select_policy_database_path(&legacy, Some(&state)).is_err());
    assert_eq!(std::fs::metadata(leaf).unwrap().mode() & 0o777, 0o755);
}

#[test]
fn foreign_owned_legacy_leaf_blocks_startup() {
    if rustix::process::geteuid().as_raw() != 0 {
        return;
    }
    let (_root, legacy, state) = fixture();
    let leaf = legacy.parent().unwrap();
    drop(SqlitePolicyRepository::open(&legacy).unwrap());
    std::os::unix::fs::chown(leaf, Some(1000), None).unwrap();
    let error = select_policy_database_path(&legacy, Some(&state))
        .unwrap_err()
        .to_string();
    assert!(error.contains(&leaf.display().to_string()), "{error}");
    assert!(error.contains("actual uid=1000"), "{error}");
    assert!(!state.exists());
}

#[test]
fn state_preflight_preserves_log_permissions_and_creates_no_directories() {
    let (_root, legacy, state) = fixture();
    let ancestor = group_writable_ancestor(&legacy);
    std::fs::remove_dir(state.parent().unwrap()).unwrap();
    assert_eq!(
        select_policy_database_path(&legacy, Some(&state)).unwrap(),
        state
    );
    assert!(!state.parent().unwrap().exists());
    assert_eq!(std::fs::metadata(&ancestor).unwrap().mode() & 0o777, 0o775);
    drop(SqlitePolicyRepository::open(&state).unwrap());
    assert_eq!(
        std::fs::metadata(state.parent().unwrap()).unwrap().mode() & 0o777,
        0o700
    );
    assert_eq!(std::fs::metadata(&state).unwrap().mode() & 0o777, 0o600);
}

#[test]
fn explicit_directory_is_strict_and_diagnostics_identify_the_unsafe_ancestor() {
    let (_root, legacy, _state) = fixture();
    let ancestor = group_writable_ancestor(&legacy);
    let error = select_policy_database_path(&legacy, None)
        .unwrap_err()
        .to_string();
    for expected in [
        ancestor.display().to_string(),
        "mode=0775".into(),
        "uid=".into(),
        "gid=".into(),
        "without group/other write".into(),
    ] {
        assert!(error.contains(&expected), "{error}");
    }
    assert!(!legacy.exists());
}

#[test]
fn unsafe_state_directory_never_initializes_a_fresh_log_database() {
    let (_root, legacy, state) = fixture();
    std::fs::set_permissions(
        state.parent().unwrap().parent().unwrap(),
        std::fs::Permissions::from_mode(0o777),
    )
    .unwrap();
    let error = select_policy_database_path(&legacy, Some(&state))
        .unwrap_err()
        .to_string();
    for expected in ["mode=0777", "without group/other write"] {
        assert!(error.contains(expected), "{error}");
    }
    assert!(!legacy.exists());
    assert!(!state.exists());
}

#[test]
fn symlink_and_orphaned_sidecars_are_not_treated_as_absent_databases() {
    for symlink in [true, false] {
        let (_root, legacy, state) = fixture();
        if symlink {
            let alias = legacy.parent().unwrap().with_file_name("saved");
            std::fs::rename(legacy.parent().unwrap(), &alias).unwrap();
            std::os::unix::fs::symlink(&alias, legacy.parent().unwrap()).unwrap();
        } else {
            std::fs::write(legacy.with_file_name("policy-state.db-wal"), "retained WAL").unwrap();
        }
        let error = select_policy_database_path(&legacy, Some(&state))
            .unwrap_err()
            .to_string();
        assert!(
            error.contains(&legacy.parent().unwrap().display().to_string()),
            "{error}"
        );
        assert!(!state.exists());
    }
}

#[test]
fn explicit_path_rejects_orphaned_sidecars_before_initializing_state() {
    for sidecars in [
        &["policy-state.db-wal"][..],
        &["policy-state.db-shm"][..],
        &["policy-state.db-journal"][..],
        &["policy-state.db-wal", "policy-state.db-shm"][..],
        &["policy-state.db-wal", "policy-state.db-journal"][..],
        &["policy-state.db-shm", "policy-state.db-journal"][..],
        &[
            "policy-state.db-wal",
            "policy-state.db-shm",
            "policy-state.db-journal",
        ][..],
    ] {
        let (_root, legacy, _state) = fixture();
        for name in sidecars {
            let sidecar = legacy.with_file_name(name);
            std::fs::write(&sidecar, format!("retained {name}")).unwrap();
            std::fs::set_permissions(&sidecar, std::fs::Permissions::from_mode(0o600)).unwrap();
        }
        let snapshot = |names: &[&str]| {
            names
                .iter()
                .map(|name| {
                    let sidecar = legacy.with_file_name(name);
                    let metadata = std::fs::metadata(&sidecar).unwrap();
                    (metadata.ino(), std::fs::read(&sidecar).unwrap())
                })
                .collect::<Vec<_>>()
        };
        let before = snapshot(sidecars);
        let error = select_policy_database_path(&legacy, None)
            .unwrap_err()
            .to_string();
        assert!(
            error.contains(&legacy.with_file_name(sidecars[0]).display().to_string()),
            "{error}"
        );
        assert!(
            error.contains("SQLite sidecar exists without policy-state.db"),
            "{error}"
        );
        assert!(!legacy.exists());
        assert!(!legacy.with_file_name("policy-state.lock").exists());
        assert_eq!(snapshot(sidecars), before);
    }
}

#[test]
fn orphaned_sidecars_are_rejected_for_default_data_directory_before_preparation() {
    for name in [
        "policy-state.db-wal",
        "policy-state.db-shm",
        "policy-state.db-journal",
    ] {
        for sidecar_on_state in [false, true] {
            let (_root, legacy, state) = fixture();
            let target = if sidecar_on_state { &state } else { &legacy };
            let sidecar = target.with_file_name(name);
            std::fs::write(&sidecar, format!("retained {name}")).unwrap();
            std::fs::set_permissions(&sidecar, std::fs::Permissions::from_mode(0o600)).unwrap();
            let error = select_policy_database_path(&legacy, Some(&state))
                .unwrap_err()
                .to_string();
            assert!(error.contains(&sidecar.display().to_string()), "{error}");
            assert!(
                error.contains("SQLite sidecar exists without policy-state.db"),
                "{error}"
            );
            for path in [&legacy, &state] {
                assert!(!path.exists(), "{}", path.display());
                assert!(!path.with_file_name("policy-state.lock").exists());
            }
        }
    }
}

#[test]
fn corrupt_or_locked_legacy_database_blocks_initialization() {
    for locked in [true, false] {
        let (_root, legacy, state) = fixture();
        let repository = SqlitePolicyRepository::open(&legacy).unwrap();
        let lease = repository.lease();
        drop(repository);
        if !locked {
            drop(lease);
            std::fs::write(&legacy, "not a SQLite database").unwrap();
        }
        let selected = select_policy_database_path(&legacy, Some(&state)).unwrap();
        assert_eq!(selected, legacy);
        assert!(SqlitePolicyRepository::open(&selected).is_err());
        assert!(!state.exists());
    }
}
