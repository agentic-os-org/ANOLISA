//! Snapshot list audit sizing covers multi-entry responses.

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

fn last_audit(svc: &MemoryService, tool: &str) -> serde_json::Value {
    svc.session
        .as_ref()
        .unwrap()
        .read_log()
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .filter(|entry: &serde_json::Value| entry["tool"] == tool)
        .next_back()
        .unwrap()
}

#[test]
fn snapshot_list_two_entries_audit_full_payload_size() {
    let (_tmp, svc) = service();
    svc.write("notes/a.md", "alpha", false).unwrap();
    svc.mem_snapshot(Some("first")).unwrap();
    svc.mem_snapshot(Some("second")).unwrap();

    let listed = svc.mem_snapshot_list().unwrap();
    let expected = serde_json::to_string_pretty(&listed).unwrap().len() as u64;
    let entry = last_audit(&svc, "mem_snapshot_list");

    assert_eq!(listed.len(), 2);
    assert!(expected > 2);
    assert_eq!(entry["bytes"].as_u64(), Some(expected));
}

#[test]
fn snapshot_list_empty_store_audits_two_bytes() {
    let (_tmp, svc) = service();

    assert!(svc.mem_snapshot_list().unwrap().is_empty());
    let entry = last_audit(&svc, "mem_snapshot_list");

    assert_eq!(entry["ok"], true);
    assert_eq!(entry["bytes"].as_u64(), Some(2));
}
