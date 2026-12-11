use agent_memory::{config::AppConfig, service::MemoryService};

/// A failed mem_edit followed by a successful re-read of the unchanged file
/// must not be consolidated as a verified change. Before the fix the session
/// produced `修改并验证: notes/config.md` at confidence 0.85, which
/// memory_session_context then served in its high-confidence block.
#[test]
fn failed_edit_then_reread_is_not_persisted_as_verified_change() {
    let tmp = tempfile::tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.memory.paths.base_dir = tmp.path().join("data").to_string_lossy().into_owned();
    cfg.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into_owned();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.index.enabled = false;
    cfg.memory.git.enabled = false;
    let svc = MemoryService::new(cfg).unwrap();
    let path = "notes/config.md";
    let original = "The configured timeout is 30 seconds.";
    svc.write(path, original, false).unwrap();
    svc.write("notes/other.md", "x", false).unwrap();
    svc.read(path).unwrap();
    let error = svc
        .edit(path, "missing old text", "60 seconds")
        .unwrap_err();
    assert!(error.to_string().contains("old_str not found"));
    assert_eq!(svc.read(path).unwrap(), original);

    assert!(svc.consolidate() > 0);
    let persisted = std::fs::read_to_string(svc.mount.root.join("facts/facts.jsonl")).unwrap();
    let changes: Vec<serde_json::Value> = persisted
        .lines()
        .map(|line| serde_json::from_str::<serde_json::Value>(line).unwrap())
        .filter(|fact| fact["category"] == "change")
        .collect();
    assert!(
        changes.is_empty(),
        "failed edit persisted as a change: {changes:?}"
    );

    let context = agent_memory::tools::session_context::memory_session_context(&svc, None).unwrap();
    assert!(!context.contains("修改并验证"), "{context}");
}
