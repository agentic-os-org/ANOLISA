use super::*;
use crate::service::tests::{deadline, fixture};
use std::fs;
use std::os::unix::fs::{PermissionsExt as _, symlink};

fn external(root: SkillRoot, state: &Path) -> SkillRoot {
    fs::create_dir_all(state).unwrap();
    fs::set_permissions(state, fs::Permissions::from_mode(0o700)).unwrap();
    let meta = fs::metadata(&root.io_dir).unwrap();
    SkillRoot::resolved(root.identity.clone(), root.io_dir)
        .unwrap()
        .with_file_identity(meta.dev(), meta.ino())
        .unwrap()
        .with_external_state(state)
        .unwrap()
}

#[test]
fn lifecycle_preserves_source_and_xattr_and_retries_refresh_without_lock() {
    let (temp, service, direct) = fixture();
    let root = external(direct, &temp.path().join("external"));
    let original = fs::read(root.io_dir.join("SKILL.md")).unwrap();
    let first = service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    assert_eq!(first["activation"]["contractWritten"], true);
    assert_eq!(first["activation"]["activationXattr"]["written"], false);
    assert!(!root.io_dir.join(".skill-meta").exists());
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "fallback"
    );
    let lost = service
        .refresh_external(&root, deadline(), |_| Ok(false))
        .unwrap();
    assert_eq!(lost["refreshPending"], true);
    assert!(
        root.external_state_directory()
            .unwrap()
            .join(".skill-meta/refresh-pending.json")
            .exists()
    );
    let retried = service
        .refresh_external(&root, deadline(), |identity| {
            assert_eq!(identity, &root.identity);
            service.external_decision(&root, deadline())?;
            Ok(true)
        })
        .unwrap();
    assert_eq!(retried["refreshPending"], false);
    fs::write(root.io_dir.join("SKILL.md"), "# second version").unwrap();
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    service
        .decide(&root, DecisionAction::Allow, None, None, deadline())
        .unwrap();
    let rolled = service
        .rollback(&root, Some("v000001"), None, deadline())
        .unwrap();
    assert_eq!(rolled["activation"]["activeVersionId"], "v000003");
    assert_eq!(
        fs::read(
            root.external_state_directory()
                .unwrap()
                .join(".skill-meta/versions/v000003.snapshot/SKILL.md")
        )
        .unwrap(),
        original
    );
    assert_eq!(
        fs::read_to_string(root.io_dir.join("SKILL.md")).unwrap(),
        "# second version"
    );
    service
        .decide(&root, DecisionAction::Block, None, None, deadline())
        .unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    assert!(
        rustix::fs::getxattr(
            &root.io_dir,
            crate::activation::ACTIVATION_XATTR,
            &mut [0u8; 1024]
        )
        .is_err()
    );
}

#[test]
fn same_name_isolation_and_snapshot_tampering() {
    let (temp, service, direct) = fixture();
    let root = external(direct, &temp.path().join("external"));
    let other_dir = temp.path().join("other/skill");
    fs::create_dir_all(&other_dir).unwrap();
    fs::write(other_dir.join("SKILL.md"), "# other").unwrap();
    let other = external(
        SkillRoot::direct(&other_dir).unwrap(),
        &temp.path().join("external"),
    );
    assert_ne!(
        root.external_state_directory(),
        other.external_state_directory()
    );
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    service
        .certify(&other, "fixture", None, &json!([]), deadline())
        .unwrap();
    let state = root.external_state_directory().unwrap();
    fs::write(
        state.join(".skill-meta/versions/v000001.snapshot/SKILL.md"),
        "tamper",
    )
    .unwrap();
    assert!(
        service
            .select_external_version(&root, Some("v000001"), None, deadline())
            .is_err()
    );
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    assert_eq!(
        service.external_decision(&other, deadline()).unwrap()["decision"],
        "fallback"
    );
}

#[test]
fn rejects_unsafe_state_unpinned_mapping_and_symlink() {
    let (temp, _, direct) = fixture();
    let state = temp.path().join("external");
    fs::create_dir(&state).unwrap();
    assert!(direct.clone().with_external_state(&state).is_err());
    let meta = fs::metadata(&direct.io_dir).unwrap();
    let pinned = SkillRoot::resolved(direct.identity.clone(), direct.io_dir.clone())
        .unwrap()
        .with_file_identity(meta.dev(), meta.ino())
        .unwrap();
    fs::set_permissions(&state, fs::Permissions::from_mode(0o777)).unwrap();
    assert!(pinned.clone().with_external_state(&state).is_err());
    fs::set_permissions(&state, fs::Permissions::from_mode(0o700)).unwrap();
    let alias = temp.path().join("alias");
    symlink(&state, &alias).unwrap();
    assert!(pinned.clone().with_external_state(&alias).is_err());
    assert!(pinned.with_external_state(&direct.io_dir).is_err());
}

#[test]
fn refresh_ack_does_not_clear_a_newer_publication() {
    let (temp, service, direct) = fixture();
    let root = external(direct, &temp.path().join("external"));
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    let outcome = service
        .refresh_external(&root, deadline(), |_| {
            service.decide(&root, DecisionAction::Block, None, None, deadline())?;
            Ok(true)
        })
        .unwrap();
    assert_eq!(outcome["refreshPending"], true);
    assert!(
        root.external_state_directory()
            .unwrap()
            .join(".skill-meta/refresh-pending.json")
            .exists()
    );
}

#[test]
fn overlapping_refresh_reports_the_durable_confirmation() {
    let (temp, service, direct) = fixture();
    let root = external(direct, &temp.path().join("external"));
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    let outcome = service
        .refresh_external(&root, deadline(), |_| {
            // Another in-flight request confirms the same publication before this one fails.
            assert_eq!(
                service.refresh_external(&root, deadline(), |_| Ok(true))?["refreshPending"],
                false
            );
            Ok(false)
        })
        .unwrap();
    assert_eq!(outcome["refreshPending"], false);
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["refreshPending"],
        false
    );
}

#[test]
fn interrupted_revocation_reconciles_after_service_restart() {
    let (temp, service, direct) = fixture();
    let root = external(direct, &temp.path().join("external"));
    let source = fs::read(root.io_dir.join("SKILL.md")).unwrap();
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    let meta = root.external_state_directory().unwrap().join(".skill-meta");
    let stale_latest = fs::read(meta.join("latest.json")).unwrap();
    let stale_activation = fs::read(meta.join("activation.json")).unwrap();
    service
        .decide(&root, DecisionAction::Block, None, None, deadline())
        .unwrap();
    // Model a crash after the signed version write, before latest and activation publication.
    fs::write(meta.join("latest.json"), stale_latest).unwrap();
    fs::write(meta.join("activation.json"), stale_activation).unwrap();
    let abandoned = meta.join(format!(".record-{}", "a".repeat(64)));
    fs::write(&abandoned, "interrupted temporary").unwrap();
    let restarted = SkillSecService::new(
        service.config().unwrap(),
        crate::scanner::ScannerRegistry::default(),
    )
    .unwrap();
    assert_eq!(
        restarted.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    assert_eq!(
        restarted.reconcile(&root, deadline()).unwrap()["repairedLatest"],
        true
    );
    assert!(!abandoned.exists());
    assert_eq!(
        restarted.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    assert_eq!(
        restarted
            .refresh_external(&root, deadline(), |_| Ok(false))
            .unwrap()["refreshPending"],
        true
    );
    assert_eq!(fs::read(root.io_dir.join("SKILL.md")).unwrap(), source);
    assert!(!root.io_dir.join(".skill-meta").exists());
}

#[test]
fn concurrent_external_decisions_keep_the_ledger_consistent() {
    let (temp, service, direct) = fixture();
    let root = external(direct, &temp.path().join("external"));
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    std::thread::scope(|scope| {
        for _ in 0..8 {
            scope.spawn(|| {
                service
                    .decide(&root, DecisionAction::Block, None, None, deadline())
                    .unwrap();
                assert_eq!(
                    service.external_decision(&root, deadline()).unwrap()["decision"],
                    "hidden"
                );
            });
        }
    });
    assert_eq!(
        service.audit(&root, true, deadline()).unwrap()["valid"],
        true
    );
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["refreshPending"],
        true
    );
}

#[test]
#[ignore = "requires ANOLISA_READONLY_SKILL on an actual Linux read-only mount"]
fn actual_readonly_mount_baseline_and_external_lifecycle() {
    let (_temp, service, _) = fixture();
    let source = std::env::var("ANOLISA_READONLY_SKILL").unwrap();
    let direct = SkillRoot::direct(&source).unwrap();
    let before = fs::read(direct.io_dir.join("SKILL.md")).unwrap();
    let error = service
        .certify(&direct, "fixture", None, &json!([]), deadline())
        .unwrap_err();
    eprintln!("BASELINE: {error}");
    assert!(
        matches!(error, SkillSecError::Io {ref source, ..} if source.raw_os_error() == Some(30))
    );
    let state = tempfile::tempdir().unwrap();
    let root = external(direct, state.path());
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    service
        .decide(&root, DecisionAction::Allow, None, None, deadline())
        .unwrap();
    service
        .rollback(&root, Some("v000001"), None, deadline())
        .unwrap();
    service
        .decide(&root, DecisionAction::Block, None, None, deadline())
        .unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    assert_eq!(fs::read(root.io_dir.join("SKILL.md")).unwrap(), before);
    assert!(!root.io_dir.join(".skill-meta").exists());
    eprintln!("EXTERNAL: approval, rollback, revocation succeeded; source unchanged");
}

#[test]
fn rejects_manifest_identity_swap_and_hardlinked_snapshot() {
    let (temp, service, direct) = fixture();
    let root = external(direct, &temp.path().join("external"));
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    let state = root.external_state_directory().unwrap();
    let snapshot = state.join(".skill-meta/versions/v000001.snapshot/SKILL.md");
    fs::hard_link(&snapshot, temp.path().join("shared")).unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    fs::remove_file(temp.path().join("shared")).unwrap();
    let manifest = state.join(".skill-meta/versions/v000001.json");
    let mut value: Value = serde_json::from_slice(&fs::read(&manifest).unwrap()).unwrap();
    value["canonicalSkillDir"] = json!("/different/package/skills/skill");
    fs::write(&manifest, serde_json::to_vec(&value).unwrap()).unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
}

#[test]
fn malformed_record_and_replaced_source_hide_only_this_skill() {
    let (temp, service, direct) = fixture();
    let root = external(direct, &temp.path().join("external"));
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    let activation = root
        .external_state_directory()
        .unwrap()
        .join(".skill-meta/activation.json");
    fs::write(&activation, r#"{"schemaVersion":1,"target":"../../other"}"#).unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    service.reconcile(&root, deadline()).unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "fallback"
    );
    fs::rename(&root.io_dir, temp.path().join("old")).unwrap();
    fs::create_dir(&root.io_dir).unwrap();
    fs::write(root.io_dir.join("SKILL.md"), "replacement").unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    assert!(service.activate(&root, deadline()).is_err());
}

#[test]
fn refresh_generation_survives_aba_publication_and_unsafe_metadata_is_not_extended() {
    let (temp, service, direct) = fixture();
    let root = external(direct, &temp.path().join("external"));
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    let outcome = service
        .refresh_external(&root, deadline(), |_| {
            service.decide(&root, DecisionAction::Block, None, None, deadline())?;
            service.clear_decision(&root, deadline())?;
            Ok(true)
        })
        .unwrap();
    assert_eq!(outcome["refreshPending"], true);
    let state = root.external_state_directory().unwrap();
    fs::remove_dir_all(state.join(".skill-meta/versions")).unwrap();
    fs::set_permissions(state.join(".skill-meta"), fs::Permissions::from_mode(0o777)).unwrap();
    assert!(service.activate(&root, deadline()).is_err());
    assert!(!state.join(".skill-meta/versions").exists());
}

#[test]
fn package_activation_metadata_and_xattr_remain_untouched_and_pending_is_hidden() {
    let (temp, service, direct) = fixture();
    fs::create_dir(direct.io_dir.join(".skill-meta")).unwrap();
    let legacy = direct.io_dir.join(".skill-meta/activation.json");
    fs::write(&legacy, "package-owned record").unwrap();
    rustix::fs::setxattr(
        &direct.io_dir,
        crate::activation::ACTIVATION_XATTR,
        b"package-owned attribute",
        rustix::fs::XattrFlags::empty(),
    )
    .unwrap();
    let root = external(direct, &temp.path().join("external"));
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    assert!(!root.external_state_directory().unwrap().exists());
    service
        .certify(
            &root,
            "fixture",
            None,
            &json!([{ "rule":"deny", "level":"deny", "message":"review" }]),
            deadline(),
        )
        .unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    assert!(
        service
            .select_external_version(&root, Some("v000001"), None, deadline())
            .is_err()
    );
    service
        .decide(&root, DecisionAction::Allow, None, None, deadline())
        .unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "fallback"
    );
    let state = root.external_state_directory().unwrap();
    fs::set_permissions(
        state.join(".skill-meta/versions/v000001.snapshot/SKILL.md"),
        fs::Permissions::from_mode(0o666),
    )
    .unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    assert_eq!(fs::read_to_string(legacy).unwrap(), "package-owned record");
    let mut attribute = [0u8; 128];
    let size = rustix::fs::getxattr(
        &root.io_dir,
        crate::activation::ACTIVATION_XATTR,
        &mut attribute,
    )
    .unwrap();
    assert_eq!(&attribute[..size], b"package-owned attribute");
}

#[test]
#[ignore = "requires isolated Linux root with CAP_SYS_ADMIN"]
fn bind_mounted_state_alias_of_source_is_rejected() {
    let (temp, service, direct) = fixture();
    let alias = temp.path().join("mounted-state");
    fs::create_dir(&alias).unwrap();
    let meta = fs::metadata(&direct.io_dir).unwrap();
    let root = SkillRoot::resolved(direct.identity, direct.io_dir.clone())
        .unwrap()
        .with_file_identity(meta.dev(), meta.ino())
        .unwrap();
    assert!(
        std::process::Command::new("mount")
            .arg("--bind")
            .arg(&direct.io_dir)
            .arg(&alias)
            .status()
            .unwrap()
            .success()
    );
    let result = root.with_external_state(&alias);
    let state = temp.path().join("separate-state");
    fs::create_dir(&state).unwrap();
    fs::set_permissions(&state, fs::Permissions::from_mode(0o700)).unwrap();
    let ambiguous = std::sync::Arc::try_unwrap(service)
        .ok()
        .unwrap()
        .with_external_activation(
            &state,
            &[
                SkillIdentity::new(&direct.io_dir).unwrap(),
                SkillIdentity::new(&alias).unwrap(),
            ],
        );
    assert!(
        std::process::Command::new("umount")
            .arg(&alias)
            .status()
            .unwrap()
            .success()
    );
    assert!(
        matches!(result, Err(SkillSecError::Invalid(message)) if message.contains("aliases a source ancestor"))
    );
    assert!(
        matches!(ambiguous, Err(SkillSecError::Invalid(message)) if message.contains("same physical directory"))
    );
}

#[test]
fn external_block_survives_a_rescan_after_snapshot_rollback() {
    let (temp, service, direct) = fixture();
    let root = external(direct, &temp.path().join("external"));
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    fs::write(root.io_dir.join("SKILL.md"), "# v2").unwrap();
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    service
        .rollback(&root, Some("v000001"), None, deadline())
        .unwrap();
    service
        .decide(&root, DecisionAction::Block, None, None, deadline())
        .unwrap();
    service
        .certify(&root, "fixture", None, &json!([]), deadline())
        .unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "hidden"
    );
    service
        .decide(&root, DecisionAction::Allow, None, None, deadline())
        .unwrap();
    assert_eq!(
        service.external_decision(&root, deadline()).unwrap()["decision"],
        "fallback"
    );
    assert_eq!(
        fs::read_to_string(root.io_dir.join("SKILL.md")).unwrap(),
        "# v2"
    );
}

#[test]
fn configured_external_bindings_reject_unsafe_scope_without_creating_trust() {
    for case in [
        "empty",
        "too-many",
        "duplicate",
        "nested",
        "wildcard",
        "overlap",
        "writable-state",
    ] {
        let (temp, service, root) = crate::service::tests::uninitialized_fixture();
        let state = if case == "overlap" {
            root.io_dir.join("state")
        } else {
            temp.path().join("external")
        };
        fs::create_dir(&state).unwrap();
        fs::set_permissions(
            &state,
            fs::Permissions::from_mode(if case == "writable-state" {
                0o777
            } else {
                0o700
            }),
        )
        .unwrap();
        let skills = match case {
            "empty" => Vec::new(),
            "too-many" => vec![root.identity.clone(); 1025],
            "duplicate" => vec![root.identity.clone(), root.identity.clone()],
            "nested" => vec![
                root.identity.clone(),
                SkillIdentity::new(root.io_dir.join("nested")).unwrap(),
            ],
            "wildcard" => vec![SkillIdentity::new(temp.path().join("*")).unwrap()],
            _ => vec![root.identity.clone()],
        };
        let service = std::sync::Arc::try_unwrap(service).ok().unwrap();
        assert!(
            service.with_external_activation(&state, &skills).is_err(),
            "{case}"
        );
        assert!(!root.io_dir.join(".skill-meta").exists(), "{case}");
        assert!(
            !temp.path().join("state/signing-key.pk8").exists(),
            "{case}"
        );
    }
}
