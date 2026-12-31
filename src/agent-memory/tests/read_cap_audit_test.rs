//! Read-cap failures are recorded in the memory audit log.

use agent_memory::config::AppConfig;
use agent_memory::mount::MountStrategyKind;
use agent_memory::service::MemoryService;
use tempfile::TempDir;

fn service(cap: u64) -> (TempDir, MemoryService) {
    let tmp = tempfile::tempdir().unwrap();
    let mut config = AppConfig::default();
    config.memory.paths.base_dir = tmp.path().join("data").to_string_lossy().into_owned();
    config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into_owned();
    config.memory.mount.strategy = MountStrategyKind::Userland;
    config.memory.index.enabled = false;
    config.memory.git.enabled = false;
    config.memory.max_read_bytes = cap;
    (tmp, MemoryService::new(config).unwrap())
}

fn audit_entries(svc: &MemoryService, tool: &str) -> Vec<serde_json::Value> {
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
fn read_cap_failure_is_audited() {
    let (_tmp, svc) = service(5);
    svc.write("notes/over.md", "0123456789", false).unwrap();

    let err = svc.read("notes/over.md").unwrap_err();

    assert!(err.to_string().contains("exceeds read limit"));
    let entries = audit_entries(&svc, "mem_read");
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["ok"], false);
    assert_eq!(entries[0]["path"], "notes/over.md");
    assert!(
        entries[0]["error"]
            .as_str()
            .is_some_and(|message| message.contains("exceeds read limit"))
    );
}

#[test]
fn read_success_records_payload_bytes() {
    let (_tmp, svc) = service(5);
    svc.write("notes/fits.md", "12345", false).unwrap();

    svc.read("notes/fits.md").unwrap();

    let entries = audit_entries(&svc, "mem_read");
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["ok"], true);
    assert_eq!(entries[0]["bytes"], 5);
}

#[test]
fn diff_cap_failure_is_audited() {
    let (_tmp, svc) = service(5);
    svc.write("notes/small.md", "ok", false).unwrap();
    svc.write("notes/over.md", "0123456789", false).unwrap();

    let err = svc.diff("notes/small.md", "notes/over.md").unwrap_err();

    assert!(err.to_string().contains("exceeds read limit"));
    let entries = audit_entries(&svc, "mem_diff");
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["ok"], false);
    assert!(
        entries[0]["error"]
            .as_str()
            .is_some_and(|message| message.contains("exceeds read limit"))
    );
}

#[test]
fn non_utf8_read_failure_is_audited_with_utf8_wording() {
    let (_tmp, svc) = service(32);
    std::fs::create_dir_all(svc.mount.root.join("notes")).unwrap();
    std::fs::write(svc.mount.root.join("notes/bin.dat"), [0xff, 0xfe, 0x00, b'a']).unwrap();

    let err = svc.read("notes/bin.dat").unwrap_err();

    assert!(err.to_string().contains("UTF-8"));
    let entries = audit_entries(&svc, "mem_read");
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["ok"], false);
    assert_eq!(entries[0]["path"], "notes/bin.dat");
    assert!(
        entries[0]["error"]
            .as_str()
            .is_some_and(|message| message.contains("UTF-8"))
    );
}
