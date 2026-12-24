use agent_memory::consolidation::{OwnedAuditEntry, extract_episodes};
use agent_memory::{config::AppConfig, service::MemoryService};

#[test]
fn rejected_promotion_persists_a_partial_episode() {
    let tmp = tempfile::tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.memory.paths.base_dir = tmp.path().join("data").to_string_lossy().into_owned();
    cfg.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into_owned();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.index.enabled = false;
    cfg.memory.git.enabled = false;
    let svc = MemoryService::new(cfg).unwrap();
    let destination = "notes/existing.md";
    svc.write(destination, "Keep the existing memory.", false)
        .unwrap();
    svc.read(destination).unwrap();
    svc.write("scratch/draft.md", "A new draft.", false)
        .unwrap();
    // Session scratch and the persistent store have separate roots. Stage the
    // draft in the actual session scratch before asking mem_promote to copy it.
    let scratch = svc
        .session
        .as_ref()
        .unwrap()
        .scratch_root()
        .join("draft.md");
    std::fs::copy(svc.mount.root.join("scratch/draft.md"), &scratch).unwrap();
    assert!(matches!(
        svc.promote("draft.md", destination),
        Err(agent_memory::error::MemoryError::AlreadyExists(_))
    ));
    assert_eq!(
        std::fs::read_to_string(svc.mount.root.join(destination)).unwrap(),
        "Keep the existing memory."
    );
    assert!(scratch.exists());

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
        .find(|episode| episode.trigger.starts_with("promote: "))
        .unwrap();
    assert_eq!(episode.error_count, 1);
    assert!(episode.to_fact().content.contains("3 steps, partial"));
    assert_eq!(episode.to_fact().confidence, 0.7);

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
                && fact["title"]
                    .as_str()
                    .unwrap()
                    .starts_with("情景: promote: ")
        })
        .unwrap();
    assert!(
        episode["content"]
            .as_str()
            .unwrap()
            .contains("3 steps, partial")
    );
    assert_eq!(episode["confidence"], 0.7);
}
