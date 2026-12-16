use agent_memory::consolidation::{OwnedAuditEntry, extract_episodes};
use agent_memory::{config::AppConfig, service::MemoryService, tools::grep::GrepOptions};

#[test]
fn failed_edit_remains_partial_after_successful_reread_and_consolidation() {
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

    assert!(
        !svc.grep("timeout", GrepOptions::default())
            .unwrap()
            .is_empty()
    );
    assert_eq!(svc.read(path).unwrap(), original);
    let error = svc
        .edit(path, "missing old text", "replacement")
        .unwrap_err();
    assert!(error.to_string().contains("old_str not found"));
    assert_eq!(svc.read(path).unwrap(), original);

    let entries: Vec<OwnedAuditEntry> = svc
        .session
        .as_ref()
        .unwrap()
        .read_log()
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let episodes = extract_episodes(&entries, "test-sid", 3, 10);
    let episode = episodes
        .iter()
        .find(|episode| episode.trigger.starts_with("mem_grep "))
        .unwrap();
    assert_eq!(episode.error_count, 1);
    let fact = episode.to_fact();
    assert!(
        fact.content.contains("4 steps, partial"),
        "{}",
        fact.content
    );
    assert_eq!(fact.confidence, 0.7);

    assert!(svc.consolidate() > 0);
    let persisted = std::fs::read_to_string(svc.mount.root.join("facts/facts.jsonl")).unwrap();
    let facts: Vec<serde_json::Value> = persisted
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let episode = facts
        .iter()
        .find(|fact| {
            fact["category"] == "episodic"
                && fact["content"]
                    .as_str()
                    .unwrap()
                    .starts_with("Episode (4 steps,")
        })
        .unwrap();
    assert!(
        episode["content"]
            .as_str()
            .unwrap()
            .contains("4 steps, partial")
    );
    assert_eq!(episode["confidence"], 0.7);
}
