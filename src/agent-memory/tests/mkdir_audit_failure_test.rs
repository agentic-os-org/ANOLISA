//! `mem_mkdir` audits both successful and failed directory creation.

use std::os::unix::fs::PermissionsExt;

use agent_memory::config::AppConfig;
use agent_memory::mount::MountStrategyKind;
use agent_memory::service::MemoryService;
use tempfile::TempDir;

fn service() -> (TempDir, MemoryService) {
    let tmp = tempfile::tempdir().unwrap();
    let mut config = AppConfig::default();
    config.memory.paths.base_dir = tmp.path().join("data").to_string_lossy().into_owned();
    config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into_owned();
    config.memory.mount.strategy = MountStrategyKind::Userland;
    config.memory.index.enabled = false;
    config.memory.git.enabled = false;
    (tmp, MemoryService::new(config).unwrap())
}

fn audit_entries(svc: &MemoryService) -> Vec<serde_json::Value> {
    svc.session
        .as_ref()
        .unwrap()
        .read_log()
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .filter(|entry: &serde_json::Value| entry["tool"] == "mem_mkdir")
        .collect()
}

#[test]
fn mkdir_success_is_audited() {
    let (_tmp, svc) = service();

    svc.mkdir("notes/subdir").unwrap();

    let entries = audit_entries(&svc);
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["ok"], true);
    assert_eq!(entries[0]["path"], "notes/subdir");
}

#[test]
fn mkdir_rejects_regular_file_with_audit() {
    let (_tmp, svc) = service();
    svc.write("notes", "not a directory", false).unwrap();

    let err = svc.mkdir("notes").unwrap_err();

    assert!(
        matches!(err, agent_memory::error::MemoryError::InvalidArgument(_)),
        "expected InvalidArgument, got {err:?}"
    );
    let entries = audit_entries(&svc);
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["ok"], false);
    assert_eq!(entries[0]["path"], "notes");
}

#[test]
fn mkdir_permission_failure_is_audited() {
    if nix::unistd::geteuid().is_root() {
        return;
    }
    let (_tmp, svc) = service();
    let original = std::fs::metadata(&svc.mount.root).unwrap().permissions();
    std::fs::set_permissions(&svc.mount.root, std::fs::Permissions::from_mode(0o555)).unwrap();

    let result = svc.mkdir("blocked");

    std::fs::set_permissions(&svc.mount.root, original).unwrap();

    assert!(result.is_err(), "mkdir must fail in a read-only mount");
    let entries = audit_entries(&svc);
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["ok"], false);
    assert_eq!(entries[0]["path"], "blocked");
    assert!(
        entries[0]["error"]
            .as_str()
            .is_some_and(|message| !message.is_empty()),
        "failure audit entry must include the error: {:?}",
        entries[0]
    );
}

#[test]
fn mkdir_reserved_path_failure_is_audited() {
    let (_tmp, svc) = service();

    let err = svc.mkdir(".git/objects").unwrap_err();

    assert!(
        matches!(err, agent_memory::error::MemoryError::TargetIsReserved(_)),
        "expected TargetIsReserved, got {err:?}"
    );
    let entries = audit_entries(&svc);
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["ok"], false);
    assert_eq!(entries[0]["path"], ".git/objects");
}

#[test]
fn mkdir_existing_directory_is_idempotent_and_audited() {
    let (_tmp, svc) = service();

    svc.mkdir("notes").unwrap();
    svc.mkdir("notes").unwrap();

    let entries = audit_entries(&svc);
    assert_eq!(entries.len(), 2);
    assert!(entries.iter().all(|entry| entry["ok"] == true));
}

#[test]
fn mkdir_invalid_paths_are_audited() {
    let (_tmp, svc) = service();

    for path in ["", "../escape", "/tmp/escape", ".git/objects"] {
        let err = svc.mkdir(path).unwrap_err();

        assert!(
            matches!(
                err,
                agent_memory::error::MemoryError::InvalidArgument(_)
                    | agent_memory::error::MemoryError::PathOutsideMount(_)
                    | agent_memory::error::MemoryError::TargetIsReserved(_)
            ),
            "unexpected error for {path:?}: {err:?}"
        );
    }

    let entries = audit_entries(&svc);
    assert_eq!(entries.len(), 4);
    assert!(entries.iter().all(|entry| entry["ok"] == false));
    assert!(entries.iter().all(|entry| {
        entry["error"]
            .as_str()
            .is_some_and(|message| !message.is_empty())
    }));
}
