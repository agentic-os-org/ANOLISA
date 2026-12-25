//! Pre-existing untagged files scanned at startup must not be claimed by the
//! first isolated agent that enables the index.
//!
//! Uses `MCP_CLIENT_NAME` (process-global), so this integration test binary
//! contains a single test to avoid environment races with parallel tests.

use tempfile::tempdir;

use agent_memory::config::AppConfig;
use agent_memory::service::MemoryService;
use agent_memory::tools::memory_sovereignty::memory_forget;

#[test]
fn untagged_memory_is_not_claimed_by_first_isolated_agent() {
    let tmp = tempdir().unwrap();

    // Step 1: beta writes a note while indexing is disabled (no DB row, no agent tag).
    {
        // SAFETY: single-test binary, set before any service/watcher thread starts.
        unsafe { std::env::set_var("MCP_CLIENT_NAME", "beta") };
        let mut cfg = AppConfig::default();
        cfg.global.user_id = "tester".into();
        cfg.memory.paths.base_dir = tmp.path().to_string_lossy().into();
        cfg.memory.session.base_dir = tmp.path().join("__sessions__").to_string_lossy().into();
        cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
        cfg.memory.agent_scope = "shared".into();
        cfg.memory.index.enabled = false;
        cfg.memory.git.enabled = false;
        cfg.memory.consolidation.enabled = false;

        let svc = MemoryService::new(cfg).unwrap();
        svc.write("notes/beta.md", "beta secret codename quasar", true)
            .unwrap();
    }

    // Step 2: alpha starts with agent_scope = "isolated" and index enabled.
    // Startup full_scan indexes notes/beta.md, but must leave agent_id = NULL.
    // SAFETY: previous service and its threads are dropped; single-test binary.
    unsafe { std::env::set_var("MCP_CLIENT_NAME", "alpha") };
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "tester".into();
    cfg.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    cfg.memory.session.base_dir = tmp.path().join("__sessions__").to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.agent_scope = "isolated".into();
    cfg.memory.index.enabled = true;
    cfg.memory.git.enabled = false;
    cfg.memory.consolidation.enabled = false;

    let svc = MemoryService::new(cfg).unwrap();
    let index = svc.index.as_ref().expect("index enabled");
    assert!(
        index.wait_until_at_least(2, 5_000),
        "startup full_scan should index README.md and pre-existing notes/beta.md"
    );

    // Step 3: isolated alpha must neither see nor forget beta's untagged note.
    let isolated_hits = svc
        .memory_search("quasar", 5, Some("bm25"), None, None)
        .unwrap();
    assert!(
        isolated_hits.is_empty(),
        "isolated alpha must not claim untagged notes/beta.md: {isolated_hits:?}"
    );

    let forget_out = memory_forget(&svc, "quasar", true).unwrap();
    assert!(
        forget_out.contains("Nothing to forget"),
        "isolated alpha must not delete untagged notes/beta.md: {forget_out}"
    );
    assert_eq!(
        svc.read("notes/beta.md").unwrap(),
        "beta secret codename quasar"
    );

    // Control 1: the file WAS indexed as untagged (NULL), so filter:alpha sees it.
    let filter_hits = svc
        .memory_search("quasar", 5, Some("bm25"), None, Some("filter:alpha"))
        .unwrap();
    assert!(
        filter_hits.iter().any(|h| h.path == "notes/beta.md"),
        "untagged file should remain searchable under filter scope: {filter_hits:?}"
    );

    // Control 2: alpha's own live observation IS attributed to alpha under isolated scope.
    let own_path = svc
        .memory_observe("alpha own secret zephyr", None, None)
        .unwrap();
    let own_hits = svc
        .memory_search("zephyr", 5, Some("bm25"), None, None)
        .unwrap();
    assert!(
        own_hits.iter().any(|h| h.path == own_path),
        "alpha should still see its own observed note: {own_hits:?}"
    );
}
