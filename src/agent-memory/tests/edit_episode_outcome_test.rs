use agent_memory::audit::diff_audit_path;
use agent_memory::consolidation::episode::EpisodeOutcome;
use agent_memory::consolidation::{OwnedAuditEntry, extract_episodes};
use agent_memory::tools::session_context::memory_session_context;
use agent_memory::{config::AppConfig, service::MemoryService, tools::grep::GrepOptions};

fn setup_service() -> (tempfile::TempDir, MemoryService) {
    let tmp = tempfile::tempdir().unwrap();
    let mut cfg = AppConfig::default();
    cfg.memory.paths.base_dir = tmp.path().join("data").to_string_lossy().into_owned();
    cfg.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into_owned();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.index.enabled = false;
    cfg.memory.git.enabled = false;
    let svc = MemoryService::new(cfg).unwrap();
    (tmp, svc)
}

fn read_audit_entries(svc: &MemoryService) -> Vec<OwnedAuditEntry> {
    svc.session
        .as_ref()
        .unwrap()
        .read_log()
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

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
    assert!(!facts.iter().any(|fact| fact["category"] == "change"));
    let context = memory_session_context(&svc, None).unwrap();
    assert!(!context.contains("修改并验证: notes/config.md"));
}

#[test]
fn successful_edit_and_reread_still_persist_a_verified_change() {
    let (_tmp, svc) = setup_service();
    let path = "notes/config.md";
    svc.write(path, "timeout=30", false).unwrap();
    svc.read(path).unwrap();
    svc.edit(path, "timeout=30", "timeout=60").unwrap();
    assert_eq!(svc.read(path).unwrap(), "timeout=60");
    assert!(svc.consolidate() > 0);

    let persisted = std::fs::read_to_string(svc.mount.root.join("facts/facts.jsonl")).unwrap();
    let change = persisted
        .lines()
        .map(|line| serde_json::from_str::<serde_json::Value>(line).unwrap())
        .find(|fact| fact["category"] == "change")
        .unwrap();
    assert_eq!(change["confidence"], 0.85);
    assert!(change["content"].as_str().unwrap().contains("1 次编辑"));
    let context = memory_session_context(&svc, None).unwrap();
    assert!(context.contains("修改并验证: notes/config.md"));
}

#[test]
fn diff_with_shared_operand_does_not_mark_failed_pair_recovered() {
    let (_tmp, svc) = setup_service();
    svc.write("notes/c.md", "gamma\n", false).unwrap();

    assert!(svc.diff("notes/a.md", "notes/b.md").is_err());
    // Simulate another session creating A without emitting audit entries here.
    std::fs::write(svc.mount.root.join("notes/a.md"), "alpha\n").unwrap();
    svc.diff("notes/a.md", "notes/c.md").unwrap();
    assert!(svc.diff("notes/a.md", "notes/b.md").is_err());

    let entries = read_audit_entries(&svc);
    let episodes = extract_episodes(&entries, "test-sid", 3, 10);
    let recovery = episodes
        .iter()
        .find(|episode| episode.trigger == "error recovery: mem_diff")
        .unwrap();
    assert_eq!(recovery.outcome, EpisodeOutcome::Partial);
    assert_eq!(recovery.to_fact().confidence, 0.7);

    assert!(svc.consolidate() > 0);
    let persisted = std::fs::read_to_string(svc.mount.root.join("facts/facts.jsonl")).unwrap();
    let facts: Vec<serde_json::Value> = persisted
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let fact = facts
        .iter()
        .find(|fact| {
            fact["category"] == "episodic"
                && fact["content"]
                    .as_str()
                    .unwrap()
                    .contains("error recovery: mem_diff")
        })
        .unwrap();
    assert!(fact["content"].as_str().unwrap().contains("partial"));
    assert_eq!(fact["confidence"], 0.7);
}

#[test]
fn diff_skips_shared_operand_pair_and_matches_actual_retry() {
    let (_tmp, svc) = setup_service();
    svc.write("notes/c.md", "gamma\n", false).unwrap();

    assert!(svc.diff("notes/a.md", "notes/b.md").is_err());
    // Simulate another session creating A, then B before the actual retry.
    std::fs::write(svc.mount.root.join("notes/a.md"), "alpha\n").unwrap();
    svc.diff("notes/a.md", "notes/c.md").unwrap();
    std::fs::write(svc.mount.root.join("notes/b.md"), "beta\n").unwrap();
    svc.diff("notes/a.md", "notes/b.md").unwrap();

    let expected_ab = diff_audit_path("notes/a.md", "notes/b.md");
    let entries = read_audit_entries(&svc);
    let episodes = extract_episodes(&entries, "test-sid", 3, 10);
    let recovery = episodes
        .iter()
        .find(|episode| episode.trigger == "error recovery: mem_diff")
        .unwrap();
    assert_eq!(recovery.outcome, EpisodeOutcome::Recovered);
    assert_eq!(recovery.to_fact().confidence, 0.9);
    assert_eq!(recovery.chain[0].input, expected_ab);
    assert_eq!(recovery.chain[1].input, expected_ab);
}

#[test]
fn diff_retry_with_delimiter_in_filename_is_recovered() {
    let (_tmp, svc) = setup_service();
    let target = "notes/original <-> final.md";
    svc.write("notes/a.md", "alpha\n", false).unwrap();

    assert!(svc.diff("notes/a.md", target).is_err());
    std::fs::write(svc.mount.root.join(target), "omega\n").unwrap();
    svc.diff("notes/a.md", target).unwrap();

    let expected = diff_audit_path("notes/a.md", target);
    let entries = read_audit_entries(&svc);
    let episodes = extract_episodes(&entries, "test-sid", 3, 10);
    let recovery = episodes
        .iter()
        .find(|episode| episode.trigger == "error recovery: mem_diff")
        .unwrap();
    assert_eq!(recovery.outcome, EpisodeOutcome::Recovered);
    assert_eq!(recovery.to_fact().confidence, 0.9);
    assert_eq!(recovery.chain[0].input, expected);
    assert_eq!(recovery.chain[1].input, expected);
}
