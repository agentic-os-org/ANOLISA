//! Timestamp ordering accepts space/compact offsets and mem_log honors zero limits.

use agent_memory::config::AppConfig;
use agent_memory::mount::MountStrategyKind;
use agent_memory::service::MemoryService;
use agent_memory::tools::memory_summary_tool::memory_summary;
use tempfile::{TempDir, tempdir};

fn service(git_enabled: bool) -> (TempDir, MemoryService) {
    let tmp = tempdir().unwrap();
    let mut config = AppConfig::default();
    config.global.user_id = "timestamp-test".into();
    config.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into();
    config.memory.mount.strategy = MountStrategyKind::Userland;
    config.memory.index.enabled = false;
    config.memory.git.enabled = git_enabled;
    config.memory.git.auto_commit = git_enabled;
    let svc = MemoryService::new(config).unwrap();
    (tmp, svc)
}

#[test]
fn summary_orders_existing_space_colon_offset_timestamps_by_instant() {
    let (_tmp, svc) = service(false);
    svc.write(
        "facts/lesson/offset.md",
        "---\ncategory: lesson\ncreated_at: 2026-12-07 00:30:00+09:00\n---\nnewer instant",
        false,
    )
    .unwrap();
    svc.write(
        "facts/lesson/utc.md",
        "---\ncategory: lesson\ncreated_at: 2026-12-06T15:00:00Z\n---\nolder instant",
        false,
    )
    .unwrap();

    let summary = memory_summary(&svc, 2).unwrap();
    assert_eq!(summary.recent_memories[0].path, "facts/lesson/offset.md");
    assert_eq!(summary.recent_memories[1].path, "facts/lesson/utc.md");
}

#[test]
fn mem_log_zero_limit_returns_no_commits() {
    let (_tmp, svc) = service(true);
    assert!(!svc.mem_log(1, None).unwrap().is_empty());
    let entries = svc.mem_log(0, None).unwrap();
    assert!(
        entries.is_empty(),
        "limit=0 must not return commits: {entries:?}"
    );
}

#[test]
fn summary_handles_compact_offsets_and_date_only_values() {
    let (_tmp, svc) = service(false);
    for (path, created_at) in [
        ("facts/lesson/compact.md", "2026-12-07T00:30:00+0900"),
        ("facts/lesson/space_compact.md", "2026-12-07 00:30:00+0900"),
        ("facts/lesson/date.md", "2026-12-06"),
        ("facts/lesson/offsetless.md", "2026-12-06 15:00:00"),
    ] {
        svc.write(
            path,
            &format!("---\ncategory: lesson\ncreated_at: {created_at}\n---\nbody"),
            false,
        )
        .unwrap();
    }

    let summary = memory_summary(&svc, 10).unwrap();
    let paths: Vec<_> = summary
        .recent_memories
        .iter()
        .map(|entry| entry.path.as_str())
        .collect();
    assert_eq!(
        paths,
        [
            "facts/lesson/compact.md",
            "facts/lesson/space_compact.md",
            "facts/lesson/offsetless.md",
            "facts/lesson/date.md"
        ]
    );
}

#[test]
fn summary_keeps_invalid_timestamps_last() {
    let (_tmp, svc) = service(false);
    svc.write(
        "facts/lesson/undated.md",
        "---\ncategory: lesson\ncreated_at: not-a-date\n---\nbody",
        false,
    )
    .unwrap();
    svc.write(
        "facts/lesson/dated.md",
        "---\ncategory: lesson\ncreated_at: 2026-12-06T15:00:00Z\n---\nbody",
        false,
    )
    .unwrap();

    let summary = memory_summary(&svc, 10).unwrap();
    assert_eq!(summary.recent_memories[0].path, "facts/lesson/dated.md");
    assert_eq!(summary.recent_memories[1].path, "facts/lesson/undated.md");
}

#[test]
fn mem_log_zero_limit_keeps_git_disabled_error() {
    let (_tmp, svc) = service(false);
    let err = svc.mem_log(0, None).unwrap_err();
    assert!(matches!(
        err,
        agent_memory::error::MemoryError::NotImplemented(_)
    ));
}
