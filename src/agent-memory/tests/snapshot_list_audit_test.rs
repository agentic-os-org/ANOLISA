//! `mem_snapshot_list` audits the serialized response length in bytes.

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

fn snapshot_list_audit(svc: &MemoryService) -> Vec<serde_json::Value> {
    svc.session
        .as_ref()
        .unwrap()
        .read_log()
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .filter(|entry: &serde_json::Value| entry["tool"] == "mem_snapshot_list")
        .collect()
}

#[test]
fn snapshot_list_audit_records_serialized_bytes() {
    let (_tmp, svc) = service();
    svc.mem_snapshot(Some("baseline")).unwrap();

    let listed = svc.mem_snapshot_list().unwrap();
    let expected = serde_json::to_string_pretty(&listed).unwrap().len() as u64;

    let entries = snapshot_list_audit(&svc);
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["ok"], true);
    assert_eq!(entries[0]["bytes"].as_u64(), Some(expected));
    assert!(expected > 1, "serialized snapshot list must be > one byte");
}

#[test]
fn snapshot_list_empty_audit_records_two_bytes() {
    let (_tmp, svc) = service();

    assert!(svc.mem_snapshot_list().unwrap().is_empty());

    let entries = snapshot_list_audit(&svc);
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["bytes"].as_u64(), Some(2));
}
