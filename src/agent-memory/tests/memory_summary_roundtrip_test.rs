//! Summary rankings must survive an AMA export/import round trip.

use std::collections::BTreeMap;

use agent_memory::config::AppConfig;
use agent_memory::mount::MountStrategyKind;
use agent_memory::service::MemoryService;
use agent_memory::tools::memory_export::{AmaArchive, ExportFilter, memory_export};
use agent_memory::tools::memory_import::{ImportStrategy, memory_import};
use agent_memory::tools::memory_sovereignty::memory_auto_created;
use agent_memory::tools::memory_summary_tool::{MemorySummary, memory_summary};
use agent_memory::tools::memory_task::memory_task_save;
use tempfile::{TempDir, tempdir};

fn service() -> (TempDir, MemoryService) {
    let tmp = tempdir().unwrap();
    let mut config = AppConfig::default();
    config.global.user_id = "summary-test".into();
    config.memory.paths.base_dir = tmp.path().to_string_lossy().into();
    config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into();
    config.memory.mount.strategy = MountStrategyKind::Userland;
    config.memory.index.enabled = false;
    config.memory.git.enabled = false;
    let svc = MemoryService::new(config).unwrap();
    (tmp, svc)
}

fn rankings(summary: &MemorySummary) -> (BTreeMap<String, usize>, BTreeMap<String, usize>) {
    (
        summary.top_concepts.iter().cloned().collect(),
        summary.top_files.iter().cloned().collect(),
    )
}

#[test]
fn summary_categories_follow_fact_layout_and_explicit_metadata_for_every_limit() {
    let (_tmp, svc) = service();
    memory_task_save(
        &svc,
        "Build",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        Some("build-01"),
    )
    .unwrap();
    svc.write("notes/lesson/draft.md", "draft", false).unwrap();
    svc.write("facts/lesson/one.md", "fact", false).unwrap();
    svc.write(
        "notes/status.md",
        "---\ncategory: project\n---\nupdate",
        false,
    )
    .unwrap();

    for limit in [0, 1, 4] {
        let summary = memory_summary(&svc, limit).unwrap();
        assert_eq!(summary.total_memories, 4, "recent_limit={limit}");
        assert_eq!(
            summary.by_category,
            BTreeMap::from([
                ("lesson".to_string(), 1),
                ("project".to_string(), 1),
                ("uncategorized".to_string(), 2),
            ])
            .into_iter()
            .collect(),
            "recent_limit={limit}"
        );
        assert_eq!(summary.recent_memories.len(), limit.min(4));
        assert!(summary.recent_memories.iter().all(|entry| {
            !entry.category.ends_with(".md") && !entry.category.starts_with("lesson/")
        }));
    }
}

#[test]
fn summary_category_fallback_requires_a_facts_category_directory() {
    let (_tmp, svc) = service();
    memory_task_save(
        &svc,
        "Build",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        Some("build-01"),
    )
    .unwrap();
    memory_task_save(
        &svc,
        "Test",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        Some("test-02"),
    )
    .unwrap();
    let entries = [
        ("facts/lesson/one.md", "---\ntitle: fact\n---\n"),
        ("facts/top_level.md", "---\ntitle: top-level\n---\n"),
        ("notes/lesson/draft.md", "---\ntitle: note\n---\n"),
        (
            "facts/lesson/override.md",
            "---\ntitle: override\ncategory: project\n---\n",
        ),
    ];
    for (path, content) in entries {
        svc.write(path, content, false).unwrap();
    }

    let full = memory_summary(&svc, usize::MAX).unwrap();
    assert_eq!(
        full.by_category,
        BTreeMap::from([
            ("lesson".to_string(), 1),
            ("project".to_string(), 1),
            ("uncategorized".to_string(), 4),
        ])
        .into_iter()
        .collect()
    );
    for limit in [0, 1, 2, 6] {
        let summary = memory_summary(&svc, limit).unwrap();
        assert_eq!(
            summary.by_category, full.by_category,
            "recent_limit={limit}"
        );
        assert_eq!(summary.recent_memories.len(), limit.min(6));
        for entry in &summary.recent_memories {
            let expected = match entry.path.as_str() {
                "facts/lesson/one.md" => "lesson",
                "facts/lesson/override.md" => "project",
                _ => "uncategorized",
            };
            assert_eq!(entry.category, expected, "path={}", entry.path);
        }
    }
}

#[test]
fn ama_roundtrip_keeps_summary_rankings() {
    let (_source_dir, source) = service();
    source.write(
        "facts/lesson/example.md",
        "---\ntitle: \"Imported lesson\"\nsource: manual-write\ncategory: lesson\nconcepts: [\"rust\", \"memory\"]\nfiles: [\"src/lib.rs\"]\n---\nA useful lesson.\n",
        false,
    ).unwrap();
    let before = memory_summary(&source, 10).unwrap();
    let expected = (
        BTreeMap::from([("rust".into(), 1), ("memory".into(), 1)]),
        BTreeMap::from([("src/lib.rs".into(), 1)]),
    );
    assert_eq!(rankings(&before), expected);
    let mut archive = memory_export(&source, &ExportFilter::default()).unwrap();
    for _ in 0..2 {
        let (_destination_dir, destination) = service();
        let result = memory_import(&destination, &archive, ImportStrategy::Merge, false).unwrap();
        assert!(result.contains("0 errors"), "{result}");
        let imported = destination.read("facts/lesson/example.md").unwrap();
        assert!(imported.contains("concepts:\n  - rust\n  - memory\n"));
        let after = memory_summary(&destination, 10).unwrap();
        assert_eq!(after.total_memories, 1);
        assert_eq!(after.manual_created, 1);
        assert_eq!(after.by_category, before.by_category);
        assert_eq!(after.recent_memories[0].title, "Imported lesson");
        assert_eq!(rankings(&after), expected);
        archive = memory_export(&destination, &ExportFilter::default()).unwrap();
    }
}

#[test]
fn recent_and_auto_created_memories_use_chronological_order_after_ama_import() {
    let (_source_dir, source) = service();
    let entries = [
        ("facts/lesson/offset.md", "2026-12-06T23:55:00+09:00"),
        ("facts/lesson/whole.md", "2026-12-06T15:00:00Z"),
        ("facts/lesson/fraction.md", "2026-12-06T15:00:00.250Z"),
        ("facts/lesson/date-only.md", "2026-12-07"),
        ("facts/lesson/undated.md", ""),
        ("facts/lesson/offsetless.md", "2026-12-31T23:59:59.125"),
        ("facts/lesson/space-separated.md", "2026-12-30 08:00:00"),
        (
            "facts/lesson/z-writer.md",
            "2026-12-07T14:19:03.292201267+00:00",
        ),
        (
            "facts/lesson/a-writer.md",
            "2026-12-07T14:19:03.292201267+00:00",
        ),
        ("facts/lesson/unknown-date.md", "unknown"),
    ];
    for (path, created_at) in entries {
        source
            .write(
                path,
                &format!(
                    "---\nsource: auto-capture\ncreated_at: \"{created_at}\"\n---\nA lesson.\n"
                ),
                false,
            )
            .unwrap();
    }

    let manual = ("facts/lesson/manual.md", "2026-12-31T23:59:59.500Z");
    source
        .write(
            manual.0,
            &format!(
                "---\nsource: manual-write\ncreated_at: \"{}\"\n---\nA lesson.\n",
                manual.1
            ),
            false,
        )
        .unwrap();

    let archive = memory_export(&source, &ExportFilter::default()).unwrap();
    let (_destination_dir, destination) = service();
    let result = memory_import(&destination, &archive, ImportStrategy::Merge, false).unwrap();
    assert!(result.contains("0 errors"), "{result}");

    let expected = [
        entries[5], entries[6], entries[8], entries[7], entries[3], entries[2], entries[1],
    ];
    let summary = memory_summary(&destination, expected.len() + 1).unwrap();
    assert_eq!(summary.total_memories, entries.len() + 1);
    assert_eq!(summary.recent_memories[0].path, manual.0);
    assert_eq!(summary.recent_memories[0].created_at, manual.1);
    let recent: Vec<_> = summary.recent_memories[1..]
        .iter()
        .map(|entry| (entry.path.as_str(), entry.created_at.as_str()))
        .collect();
    assert_eq!(recent, expected);

    let response = memory_auto_created(&destination, expected.len()).unwrap();
    let auto_created: Vec<serde_json::Value> = serde_json::from_str(&response).unwrap();
    let selected: Vec<_> = auto_created
        .iter()
        .map(|entry| {
            assert_eq!(entry["source"], "auto-capture");
            (
                entry["path"].as_str().unwrap(),
                entry["created_at"].as_str().unwrap(),
            )
        })
        .collect();
    assert_eq!(selected, expected);
}

#[test]
fn recent_limit_preserves_the_ordered_prefix_and_all_aggregates() {
    let (_root, svc) = service();
    // Newest first. Equal instants use the original timestamp, then the path.
    let notes = [
        ("new", "2026-04-01T23:00:00-02:00"),
        ("a", "2026-04-02T09:00:00+09:00"),
        ("b", "2026-04-02T09:00:00+09:00"),
        ("utc", "2026-04-02T00:00:00Z"),
        ("date", "2026-04-02"),
        ("invalid", "unknown"),
        ("undated", ""),
    ];
    for (name, stamp) in notes.iter().rev() {
        let mut text = format!("---\ntitle: {name}\nsource: manual-write\n");
        if !stamp.is_empty() {
            text.push_str(&format!("created_at: {stamp}\n"));
        }
        text.push_str("concepts: [time]\nfiles: [clock.rs]\n---\nNote.\n");
        svc.write(&format!("facts/test/{name}.md"), &text, false)
            .unwrap();
    }

    let mut expected = memory_summary(&svc, usize::MAX).unwrap();
    assert_eq!(expected.total_memories, notes.len());
    assert!(expected.total_bytes > 0);
    assert_eq!(expected.top_concepts, [("time".into(), notes.len())]);
    assert_eq!(expected.top_files, [("clock.rs".into(), notes.len())]);
    let titles: Vec<_> = expected
        .recent_memories
        .iter()
        .map(|entry| entry.title.as_str())
        .collect();
    assert_eq!(titles, notes.map(|(name, _)| name));

    for limit in (0..=notes.len() + 1).rev() {
        expected.recent_memories.truncate(limit);
        let actual = memory_summary(&svc, limit).unwrap();
        assert_eq!(
            serde_json::to_value(&actual).unwrap(),
            serde_json::to_value(&expected).unwrap(),
            "recent_limit={limit}"
        );
    }
}

#[test]
fn inline_json_lists_preserve_literal_commas_quotes_and_backslashes() {
    let (_source_dir, source) = service();
    let concepts = ["parser, writer", "quoted \"concept\"", "内存"];
    let files = ["src/a,b.rs", r"notes\memory.md", "[draft].md"];
    source
        .write(
            "notes/example.md",
            &format!(
                "---\nconcepts: {}\nfiles: {}\n---\nBody\n",
                serde_json::to_string(&concepts).unwrap(),
                serde_json::to_string(&files).unwrap()
            ),
            false,
        )
        .unwrap();
    let expected = (
        concepts
            .into_iter()
            .map(|item| (item.to_string(), 1))
            .collect(),
        files
            .into_iter()
            .map(|item| (item.to_string(), 1))
            .collect(),
    );
    assert_eq!(rankings(&memory_summary(&source, 10).unwrap()), expected);
    let archive = memory_export(&source, &ExportFilter::default()).unwrap();
    let (_destination_dir, destination) = service();
    memory_import(&destination, &archive, ImportStrategy::Merge, false).unwrap();
    assert_eq!(
        rankings(&memory_summary(&destination, 10).unwrap()),
        expected
    );
    let reexport: AmaArchive =
        serde_json::from_str(&memory_export(&destination, &ExportFilter::default()).unwrap())
            .unwrap();
    assert_eq!(
        serde_json::from_str::<Vec<String>>(
            &reexport
                .memories
                .iter()
                .find(|memory| memory.path == "notes/example.md")
                .unwrap()
                .frontmatter["concepts"]
        )
        .unwrap(),
        concepts
    );
}

#[test]
fn block_lists_count_each_literal_item_without_reading_body_lists() {
    let (_dir, svc) = service();
    svc.write(
        "notes/block.md",
        concat!(
            "---\ntitle: \"Block list\"\nconcepts:\n  - parser, writer\n  - rust\n  - \"rust\"\n",
            "files:\n  - src/a,b.rs\n  - notes\\memory.md\n",
            "---\nconcepts:\n  - body-only\n",
        ),
        false,
    )
    .unwrap();
    let summary = memory_summary(&svc, 10).unwrap();
    assert_eq!(summary.recent_memories[0].title, "Block list");
    assert_eq!(
        rankings(&summary),
        (
            BTreeMap::from([
                ("parser, writer".into(), 1),
                ("rust".into(), 1),
                ("\"rust\"".into(), 1),
            ]),
            BTreeMap::from([("src/a,b.rs".into(), 1), (r"notes\memory.md".into(), 1)]),
        )
    );
}

#[test]
fn legacy_lists_empty_lists_and_unrelated_scalar_fields_keep_their_meaning() {
    let (_dir, svc) = service();
    svc.write(
        "facts/lesson/legacy.md",
        "---\nconcepts: [rust, 'memory']\nfiles: src/lib.rs, src/main.rs\ntitle: \"Legacy title\"\nsource: auto-consolidation\ncategory: lesson\n---\nBody\n",
        false,
    ).unwrap();
    svc.write("notes/empty.md", "---\nconcepts: []\nfiles:\n---\n", false)
        .unwrap();
    svc.write("notes/plain.md", "concepts: [body-only]\n", false)
        .unwrap();
    let summary = memory_summary(&svc, 10).unwrap();
    assert_eq!(summary.total_memories, 3);
    assert_eq!(summary.auto_created, 1);
    assert_eq!(summary.unknown_source, 2);
    assert_eq!(summary.by_source["auto-consolidation"], 1);
    assert_eq!(summary.by_category["lesson"], 1);
    assert!(
        summary
            .recent_memories
            .iter()
            .any(|entry| entry.title == "Legacy title")
    );
    assert_eq!(
        rankings(&summary),
        (
            BTreeMap::from([("rust".into(), 1), ("memory".into(), 1)]),
            BTreeMap::from([("src/lib.rs".into(), 1), ("src/main.rs".into(), 1)]),
        )
    );
}

#[test]
fn import_normalized_control_characters_remain_single_summary_entries() {
    let (_source_dir, source) = service();
    source
        .write(
            "notes/controls.md",
            &format!(
                "---\nconcepts: {}\nfiles: {}\n---\nBody\n",
                serde_json::to_string(&["parser,\nwriter", "tab\tconcept"]).unwrap(),
                serde_json::to_string(&["src/a,\nb.rs"]).unwrap(),
            ),
            false,
        )
        .unwrap();
    let mut archive = memory_export(&source, &ExportFilter::default()).unwrap();
    for _ in 0..2 {
        let (_dir, destination) = service();
        memory_import(&destination, &archive, ImportStrategy::Merge, false).unwrap();
        assert_eq!(
            rankings(&memory_summary(&destination, 10).unwrap()),
            (
                BTreeMap::from([("parser, writer".into(), 1), ("tab concept".into(), 1)]),
                BTreeMap::from([("src/a, b.rs".into(), 1)]),
            )
        );
        archive = memory_export(&destination, &ExportFilter::default()).unwrap();
    }
}

#[test]
fn memory_sessions_select_recent_sessions_by_time_after_ama_import() {
    use agent_memory::tools::session_history::memory_sessions;

    let (_source_dir, source) = service();
    let entries = [
        ("older", "older", "2026-12-11T10:30:00+08:00"),
        ("whole", "whole", "2026-12-11T02:40:00Z"),
        ("fraction", "fraction", "2026-12-11T02:40:00.250Z"),
        ("tie-z", "paired", "2026-12-11T02:40:00.250Z"),
        ("tie-a", "paired", "2026-12-11T02:40:00.250Z"),
        ("date-only", "date-only", "2026-12-11"),
        ("undated", "undated", "unknown"),
    ];
    for (file, session_id, timestamp) in entries {
        source
            .write(
                &format!("facts/summary/{file}.md"),
                &format!(
                    "---\ncategory: summary\nsource: session\nsession_id: {session_id}\ncreated_at: \"{timestamp}\"\n---\nNotes for {file}.\n"
                ),
                false,
            )
            .unwrap();
    }
    let archive = memory_export(&source, &ExportFilter::default()).unwrap();
    let (_destination_dir, destination) = service();
    let result = memory_import(&destination, &archive, ImportStrategy::Merge, false).unwrap();
    assert!(result.contains("0 errors"), "{result}");

    let latest: serde_json::Value =
        serde_json::from_str(&memory_sessions(&destination, 1).unwrap()).unwrap();
    assert_eq!(latest[0]["session_id"], "fraction");
    assert_eq!(latest[0]["created_at"], "2026-12-11T02:40:00.250Z");
    assert_eq!(latest.as_array().unwrap().len(), 1);

    let all: Vec<serde_json::Value> =
        serde_json::from_str(&memory_sessions(&destination, entries.len()).unwrap()).unwrap();
    let sessions: Vec<_> = all
        .iter()
        .map(|entry| {
            (
                entry["session_id"].as_str().unwrap(),
                entry["created_at"].as_str().unwrap(),
            )
        })
        .collect();
    assert_eq!(
        sessions,
        [
            ("fraction", "2026-12-11T02:40:00.250Z"),
            ("paired", "2026-12-11T02:40:00.250Z"),
            ("paired", "2026-12-11T02:40:00.250Z"),
            ("whole", "2026-12-11T02:40:00Z"),
            ("older", "2026-12-11T10:30:00+08:00"),
            ("date-only", "2026-12-11"),
            ("undated", "unknown"),
        ]
    );
    assert_eq!(all[1]["description"], "Notes for tie-a.");
    assert_eq!(all[2]["description"], "Notes for tie-z.");

    assert_eq!(
        memory_sessions(&destination, 0).unwrap(),
        "(no historical sessions found)"
    );
    for limit in (1..=all.len() + 1).chain([usize::MAX]) {
        let prefix: Vec<serde_json::Value> =
            serde_json::from_str(&memory_sessions(&destination, limit).unwrap()).unwrap();
        assert_eq!(prefix, all[..limit.min(all.len())], "limit {limit}");
    }
}

#[test]
fn memory_sessions_preserve_filename_fallback_and_last_header_values() {
    use agent_memory::tools::session_history::memory_sessions;

    let (_dir, svc) = service();
    let summaries = svc.mount.root.join("facts/summary");
    std::fs::create_dir_all(&summaries).unwrap();
    std::fs::write(
        summaries.join("fallback.md"),
        "---\nother: value\n---\nsession_id: body only",
    )
    .unwrap();
    std::fs::write(
        summaries.join("named.md"),
        "---\nsession_id: old\ncreated_at: old\nsession_id: \"last\"\ncreated_at: \"2026-12-11\"\n---\n  note  ",
    )
    .unwrap();

    std::fs::write(
        summaries.join("empty.md"),
        "---\nsession_id: \n---\nempty id",
    )
    .unwrap();

    let all: Vec<serde_json::Value> =
        serde_json::from_str(&memory_sessions(&svc, 3).unwrap()).unwrap();
    assert_eq!(all.len(), 3);
    assert_eq!(all[0]["session_id"], "last");
    assert_eq!(all[0]["created_at"], "2026-12-11");
    assert_eq!(all[0]["description"], "note");
    assert_eq!(all[1]["session_id"], "");
    assert_eq!(all[1]["description"], "empty id");
    assert_eq!(all[2]["session_id"], "fallback");
    assert_eq!(all[2]["created_at"], "");
}

#[test]
fn memory_sessions_rank_complete_headers_and_skip_invalid_bodies() {
    use agent_memory::tools::session_history::memory_sessions;

    let (_dir, svc) = service();
    let summaries = svc.mount.root.join("facts/summary");
    std::fs::create_dir_all(&summaries).unwrap();
    std::fs::write(
        summaries.join("older.md"),
        "---\ncreated_at: 2025-01-01T00:00:00Z\n---\nold",
    )
    .unwrap();
    let padding = "x".repeat(8192);
    let late = format!(
        "---\ncreated_at: 2024-01-01T00:00:00Z\nnotes: {padding}\nsession_id: later\ncreated_at: 2026-01-01T00:00:00Z\n---\n摘要\n{padding}\n37 tool calls"
    );
    std::fs::write(summaries.join("later.md"), late).unwrap();
    let mut invalid = format!("---\ncreated_at: 2027-01-01T00:00:00Z\n---\n{padding}").into_bytes();
    invalid.push(0xff);
    std::fs::write(summaries.join("invalid.md"), invalid).unwrap();

    let result: Vec<serde_json::Value> =
        serde_json::from_str(&memory_sessions(&svc, 1).unwrap()).unwrap();
    assert_eq!(result.len(), 1);
    assert_eq!(result[0]["session_id"], "later");
    assert_eq!(result[0]["tool_calls"], 37);
    assert!(
        result[0]["description"]
            .as_str()
            .unwrap()
            .starts_with("摘要")
    );
}

#[test]
fn zero_session_limit_still_reports_an_invalid_summary_directory() {
    use agent_memory::tools::session_history::memory_sessions;

    let (_dir, svc) = service();
    let summaries = svc.mount.root.join("facts/summary");
    std::fs::create_dir_all(summaries.parent().unwrap()).unwrap();
    if summaries.is_dir() {
        std::fs::remove_dir(&summaries).unwrap();
    }
    std::fs::write(&summaries, "not a directory").unwrap();
    assert!(memory_sessions(&svc, 0).is_err());
    assert!(memory_sessions(&svc, 1).is_err());
}
