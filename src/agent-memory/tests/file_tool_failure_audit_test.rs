//! File mutation tools write failure audit entries for filesystem errors.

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

fn entries(svc: &MemoryService, tool: &str) -> Vec<serde_json::Value> {
    svc.session
        .as_ref()
        .unwrap()
        .read_log()
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .filter(|entry: &serde_json::Value| entry["tool"] == tool)
        .collect()
}

#[test]
fn write_parent_creation_failure_is_audited() {
    if nix::unistd::geteuid().is_root() {
        return;
    }
    let (_tmp, svc) = service();
    let original = std::fs::metadata(&svc.mount.root).unwrap().permissions();
    std::fs::set_permissions(&svc.mount.root, std::fs::Permissions::from_mode(0o555)).unwrap();

    let result = svc.write("blocked/file.md", "content", false);

    std::fs::set_permissions(&svc.mount.root, original).unwrap();
    assert!(result.is_err());
    let log = entries(&svc, "mem_write");
    assert_eq!(log.len(), 1);
    assert_eq!(log[0]["ok"], false);
    assert_eq!(log[0]["path"], "blocked/file.md");
}

#[test]
fn append_parent_creation_failure_is_audited() {
    if nix::unistd::geteuid().is_root() {
        return;
    }
    let (_tmp, svc) = service();
    let original = std::fs::metadata(&svc.mount.root).unwrap().permissions();
    std::fs::set_permissions(&svc.mount.root, std::fs::Permissions::from_mode(0o555)).unwrap();

    let result = svc.append("blocked/file.md", "content");

    std::fs::set_permissions(&svc.mount.root, original).unwrap();
    assert!(result.is_err());
    let log = entries(&svc, "mem_append");
    assert_eq!(log.len(), 1);
    assert_eq!(log[0]["ok"], false);
    assert_eq!(log[0]["path"], "blocked/file.md");
}

#[test]
fn edit_failure_is_audited() {
    let (_tmp, svc) = service();
    svc.write("notes/edit.md", "hello world", false).unwrap();

    let result = svc.edit("notes/edit.md", "missing", "replacement");

    assert!(result.is_err());
    let log = entries(&svc, "mem_edit");
    assert_eq!(log.len(), 1);
    assert_eq!(log[0]["ok"], false);
    assert_eq!(log[0]["path"], "notes/edit.md");
}

#[test]
fn remove_failure_is_audited() {
    if nix::unistd::geteuid().is_root() {
        return;
    }
    let (_tmp, svc) = service();
    svc.mkdir("locked").unwrap();
    svc.write("locked/file.md", "content", false).unwrap();
    let original = std::fs::metadata(svc.mount.root.join("locked"))
        .unwrap()
        .permissions();
    std::fs::set_permissions(
        svc.mount.root.join("locked"),
        std::fs::Permissions::from_mode(0o555),
    )
    .unwrap();

    let result = svc.remove("locked/file.md", false);

    std::fs::set_permissions(svc.mount.root.join("locked"), original).unwrap();
    assert!(result.is_err());
    let log = entries(&svc, "mem_remove");
    assert_eq!(log.len(), 1);
    assert_eq!(log[0]["ok"], false);
    assert_eq!(log[0]["path"], "locked/file.md");
}
