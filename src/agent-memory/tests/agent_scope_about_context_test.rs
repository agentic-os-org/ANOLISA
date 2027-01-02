//! End-to-end regression test for #15924: `memory_about` and
//! `memory_get_context` must enforce `[memory].agent_scope = "isolated"`
//! across agent restarts using the real `MCP_CLIENT_NAME` attribution path.
//!
//! Because `MCP_CLIENT_NAME` is process-global, this binary contains a single
//! test that sequences the agent sessions strictly one after another.

use tempfile::tempdir;

use agent_memory::config::AppConfig;
use agent_memory::service::MemoryService;
use agent_memory::tools::memory_sovereignty::memory_about;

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
fn memory_about_and_get_context_respect_isolated_agent_scope_across_restarts() {
    let tmp = tempdir().unwrap();

    // 1. Agent alpha observes its own note via the production attribution path.
    // SAFETY: single-test binary, mutated only while no MemoryService exists.
    unsafe { std::env::set_var("MCP_CLIENT_NAME", "alpha") };
    let alpha_path = {
        let svc = open_service(tmp.path(), "shared");
        svc.memory_observe("alpha secret codename zephyr", None, None)
            .unwrap()
    };

    // 2. Agent beta observes its own note via the production attribution path.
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

        // Regression (#15924): memory_about must hide beta's note and still return alpha's.
        let about_beta = memory_about(&svc, "quasar", 10).unwrap();
        assert!(
            about_beta.contains("no memories about 'quasar'") && !about_beta.contains(&beta_path),
            "isolated memory_about leaked beta's memory: {about_beta}"
        );
        let about_alpha = memory_about(&svc, "zephyr", 10).unwrap();
        assert!(
            about_alpha.contains(&alpha_path),
            "isolated memory_about missed alpha's own memory {alpha_path}: {about_alpha}"
        );

        // Regression (#15924): memory_get_context must hide beta's body and include alpha's.
        let ctx = svc.memory_get_context(2048).unwrap();
        assert!(
            !ctx.contains("quasar") && !ctx.contains(&beta_path),
            "isolated memory_get_context leaked beta's memory: {ctx}"
        );
        assert!(
            ctx.contains("zephyr") && ctx.contains(&alpha_path),
            "isolated memory_get_context missed alpha's own memory {alpha_path}: {ctx}"
        );
    }

    // 4. Control under filter: beta's private note stays hidden while alpha's remains visible.
    // SAFETY: previous MemoryService has shut down; single-test binary.
    unsafe { std::env::set_var("MCP_CLIENT_NAME", "alpha") };
    {
        let svc = open_service(tmp.path(), "filter");
        let about_beta = memory_about(&svc, "quasar", 10).unwrap();
        assert!(
            about_beta.contains("no memories about 'quasar'"),
            "filter memory_about leaked beta's memory: {about_beta}"
        );
        let ctx = svc.memory_get_context(2048).unwrap();
        assert!(
            !ctx.contains("quasar") && !ctx.contains(&beta_path),
            "filter memory_get_context leaked beta's memory: {ctx}"
        );
        assert!(
            ctx.contains("zephyr"),
            "filter memory_get_context missed alpha's own memory: {ctx}"
        );
    }
}
