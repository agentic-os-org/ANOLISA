//! End-to-end regression test for #15923: `memory_forget` must enforce
//! `[memory].agent_scope = "isolated"` across agent restarts using
//! `MCP_CLIENT_NAME`.
//!
//! Because `MCP_CLIENT_NAME` is process-global, this binary contains a single
//! test that sequences the agent sessions strictly one after another.

use tempfile::tempdir;

use agent_memory::config::AppConfig;
use agent_memory::service::MemoryService;
use agent_memory::tools::memory_sovereignty::memory_forget;

fn open_service(base: &std::path::Path, agent_scope: &str) -> MemoryService {
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "tester".into();
    cfg.memory.paths.base_dir = base.to_string_lossy().into();
    cfg.memory.session.base_dir = base.join("__sessions__").to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    cfg.memory.git.enabled = false;
    cfg.memory.index.enabled = true;
    cfg.memory.agent_scope = agent_scope.into();
    MemoryService::new(cfg).unwrap()
}

#[test]
fn memory_forget_respects_isolated_agent_scope_across_restarts() {
    let tmp = tempdir().unwrap();

    // 1. Agent alpha observes its own memory, then stops.
    // SAFETY: single-test binary, mutated only while no MemoryService exists.
    unsafe { std::env::set_var("MCP_CLIENT_NAME", "alpha") };
    let alpha_path = {
        let svc = open_service(tmp.path(), "shared");
        svc.memory_observe("alpha secret codename zephyr", None, None)
            .unwrap()
    };

    // 2. Agent beta observes its own memory, then stops.
    // SAFETY: previous MemoryService has shut down; no other threads exist.
    unsafe { std::env::set_var("MCP_CLIENT_NAME", "beta") };
    let beta_path = {
        let svc = open_service(tmp.path(), "shared");
        svc.memory_observe("beta secret codename quasar", None, None)
            .unwrap()
    };

    // 3. Agent alpha restarts with [memory].agent_scope = "isolated".
    // SAFETY: previous MemoryService has shut down; single-test binary.
    unsafe { std::env::set_var("MCP_CLIENT_NAME", "alpha") };
    {
        let svc = open_service(tmp.path(), "isolated");

        // Control: search isolation hides beta's note.
        let search_hits = svc
            .memory_search("quasar", 5, Some("bm25"), None, None)
            .unwrap();
        assert!(
            search_hits.is_empty(),
            "control failed: isolated alpha saw beta's memory in search: {search_hits:?}"
        );

        // Regression (#15923): memory_forget preview and confirm=true must not
        // expose or delete beta's note.
        let preview = memory_forget(&svc, "quasar", false).unwrap();
        assert!(
            preview.contains("Nothing to forget"),
            "isolated alpha previewed beta's memory: {preview}"
        );
        let res = memory_forget(&svc, "quasar", true).unwrap();
        assert!(
            res.contains("Nothing to forget"),
            "isolated alpha deleted beta's memory: {res}"
        );

        // Alpha can still forget its own memory.
        let own_res = memory_forget(&svc, "zephyr", true).unwrap();
        assert!(
            own_res.contains(&alpha_path),
            "isolated alpha failed to forget its own memory {alpha_path}: {own_res}"
        );
        assert!(svc.read(&alpha_path).is_err());
    }

    // 4. Agent beta restarts and verifies its note survived intact.
    // SAFETY: previous MemoryService has shut down; single-test binary.
    unsafe { std::env::set_var("MCP_CLIENT_NAME", "beta") };
    {
        let svc = open_service(tmp.path(), "isolated");
        let content = svc
            .read(&beta_path)
            .expect("beta's memory must not be deleted by alpha");
        assert!(
            content.contains("quasar"),
            "beta's memory content was altered: {content}"
        );
    }
}
