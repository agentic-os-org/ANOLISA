//! Concurrent task updates: memory_task_save merges the caller's fields into
//! the stored task (read, merge, write back), so two unserialized updates of
//! one task both reported success while the later write dropped the other's
//! fields. Same for memory_task_close racing a save.

use std::sync::Barrier;

use agent_memory::config::AppConfig;
use agent_memory::service::MemoryService;
use agent_memory::tools::{memory_task_close, memory_task_resume, memory_task_save};
use tempfile::tempdir;

fn service_at(base: &std::path::Path) -> MemoryService {
    let mut cfg = AppConfig::default();
    cfg.global.user_id = "tester".into();
    cfg.memory.paths.base_dir = base.to_string_lossy().into();
    cfg.memory.session.base_dir = base.join("__sessions__").to_string_lossy().into();
    cfg.memory.mount.strategy = agent_memory::mount::MountStrategyKind::Userland;
    MemoryService::new(cfg).unwrap()
}

#[test]
fn concurrent_task_updates_keep_both_fields() {
    let tmp = tempdir().unwrap();
    let svc = service_at(tmp.path());
    // A second service on the same store opens its own lock file description;
    // separate processes are covered by file_write_concurrency_test.rs.
    let other = service_at(tmp.path());

    for (round, second) in [&svc, &other].into_iter().cycle().take(40).enumerate() {
        let id = format!("task-{round}");
        memory_task_save(
            &svc,
            "t",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            Some(&id),
        )
        .unwrap();
        let barrier = Barrier::new(2);
        let (a, b) = std::thread::scope(|s| {
            let a = s.spawn(|| {
                barrier.wait();
                let decisions = Some(vec!["decision-A".to_string()]);
                memory_task_save(
                    &svc,
                    "",
                    None,
                    None,
                    None,
                    None,
                    None,
                    decisions,
                    None,
                    Some(&id),
                )
            });
            let b = s.spawn(|| {
                barrier.wait();
                let next = Some(vec!["next-step-B".to_string()]);
                memory_task_save(
                    second,
                    "",
                    None,
                    None,
                    next,
                    None,
                    None,
                    None,
                    None,
                    Some(&id),
                )
            });
            (a.join().unwrap(), b.join().unwrap())
        });
        a.unwrap();
        b.unwrap();
        let task = memory_task_resume(&svc, &id).unwrap();
        assert!(
            task.contains("decision-A") && task.contains("next-step-B"),
            "round {round}: a reported task update was lost:\n{task}"
        );
    }
}

#[test]
fn concurrent_close_and_save_keep_both_changes() {
    let tmp = tempdir().unwrap();
    let svc = service_at(tmp.path());

    for round in 0..40 {
        let id = format!("task-{round}");
        memory_task_save(
            &svc,
            "t",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            Some(&id),
        )
        .unwrap();
        let barrier = Barrier::new(2);
        let (a, b) = std::thread::scope(|s| {
            let a = s.spawn(|| {
                barrier.wait();
                memory_task_close(&svc, &id, Some("shipped"))
            });
            let b = s.spawn(|| {
                barrier.wait();
                let decisions = Some(vec!["decision-B".to_string()]);
                memory_task_save(
                    &svc,
                    "",
                    None,
                    None,
                    None,
                    None,
                    None,
                    decisions,
                    None,
                    Some(&id),
                )
            });
            (a.join().unwrap(), b.join().unwrap())
        });
        a.unwrap();
        b.unwrap();
        let task = memory_task_resume(&svc, &id).unwrap();
        assert!(
            task.contains("done") && task.contains("decision-B"),
            "round {round}: a reported task change was lost:\n{task}"
        );
    }
}
