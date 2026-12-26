use super::*;

const A: &str = r#"workspace/very long folder/路径/quoted "name" \module.rs"#;
const B: &str = "workspace/another_very_long_directory/a-different-module.rs";

fn context_input() -> String {
    (1..=12)
        .map(|n| {
            if n == 8 {
                format!("{A}:{n}:MATCH\n")
            } else {
                format!("{A}-{n}-line {n}\n")
            }
        })
        .collect()
}

fn api(content: &str) -> PostToolRequest {
    let mut req = request(content);
    req.tool_name = "SearchFiles".into();
    req.content_origin = ContentOrigin::ApiResponse;
    req
}

#[test]
fn context_search_preserves_received_records_and_groups() {
    // Independently specified path, delimiter, number, body and group.
    let records = [
        (A, '-', "003", "  前置:5:   ", 0),
        (A, ':', "004", "match -3- and --", 0),
        (A, '-', "5", "", 0),
        (A, '-', "5", "", 0),
        (A, ':', "5", "overlap", 1),
        (A, '-', "6", "after\t", 1),
        (B, '-', "1", "before", 2),
        (B, ':', "2", "MATCH", 2),
        (A, ':', "40", "again", 3),
        (A, '-', "41", "  final  ", 3),
    ];
    for ending in ["\n", "\r\n"] {
        for last in ["", ending] {
            let mut rows = Vec::new();
            let mut group = 0;
            for (path, kind, number, body, next) in records {
                if next != group {
                    rows.push("--".to_owned());
                    group = next;
                }
                rows.push(format!("{path}{kind}{number}{kind}{body}"));
            }
            let input = rows.join(ending) + last;
            let mut req = api(&input);
            req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
            let run = PostToolPipeline::run(&req, &build_log_config(), None);
            assert_eq!(run.response.content_type, Some(ContentType::SearchResults));
            assert_eq!(
                run.response.applied_operations,
                [AppliedOperation::SearchPathSharing]
            );
            assert_eq!(run.response.recoverability, Recoverability::Lossless);
            assert!(run.response.stash_keys.is_empty());
            assert!(run.response.output.len() < input.len());
            assert!(estimate_tokens(&run.response.output) < estimate_tokens(&input));

            let mut view = run.response.output.split_inclusive('\n');
            assert!(view.next().unwrap().contains("all received rows retained"));
            let mut restored = String::new();
            let mut file = String::new();
            let mut files = Vec::new();
            for line in view {
                if let Some(name) = line.strip_prefix("File=") {
                    file = serde_json::from_str(name).unwrap();
                    files.push(file.clone());
                } else {
                    if line.trim_end() != "--" {
                        assert!(line.starts_with([':', '-']));
                        restored.push_str(&file);
                    }
                    restored.push_str(line);
                }
            }
            assert_eq!(files, [A, B, A]);
            assert_eq!(restored, input);
        }
    }
}

#[test]
fn context_search_validates_past_detection_limits() {
    let input = context_input().repeat(105);
    let mut config = build_log_config();
    config.timeout = Duration::from_secs(5);
    assert!(input.len() > 65536);
    for input in [
        input,
        format!(
            "{A}-1-before\n{A}:2:hit\n{A}-3-{}\n{}",
            "x".repeat(65536),
            context_input().repeat(10)
        ),
    ] {
        let run = PostToolPipeline::run(&api(&input), &config, None);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::SearchPathSharing]
        );
        assert!(run.response.output.ends_with("-12-line 12\n"));
        for suffix in [
            "unparsed diagnostic\n",
            "missing:line\n",
            "--\n",
            "\x1b[0m",
            "\0",
        ] {
            let invalid = format!("{input}{suffix}");
            let run = PostToolPipeline::run(&api(&invalid), &config, None);
            assert!(run.response.output == invalid);
        }
    }
}

#[test]
fn context_search_rejects_ambiguous_or_incomplete_groups() {
    let valid = context_input();
    for input in [
        valid.replace(A, "dir/a-123-ambiguous.rs"),
        valid.replace(A, "dir/a:b.rs"),
        valid.replace("line 1\n", "line 1\r"),
        valid.replace("line 1", "\x1b[31mwarning"),
        valid.replace("line 1", "embedded\0nul"),
        format!("{valid}--\n{}", valid.replace(":8:MATCH", "-8-MATCH")),
        valid.replace("-3-line", ":3-line"),
        format!("--\n{valid}"),
        format!("{valid}--\n--\n{valid}"),
        format!("{valid}--\n{B}-3-orphan"),
        format!("{valid}{B}\n1:heading\n"),
        format!("{valid}warning: diagnostic\n"),
        format!("{valid}| foo | value |\n"),
        format!("{valid}fn main() {{}}\n"),
        format!("{A}:1:x\n{A}-2-y\n"),
        "f.x:1:a\nf.x-2-b\nf.x-3-c".into(),
    ] {
        let mut req = api(&input);
        req.tool_name = "Grep".into();
        let run = PostToolPipeline::run(&req, &build_log_config(), None);
        assert_eq!(run.response.output, input);
        assert!(run.response.applied_operations.is_empty());
    }
}

#[test]
fn context_search_preserves_numbered_hits_in_dated_paths() {
    let normal = "src/tokenless/crates/tokenless-runtime/src/post_tool/pipeline.rs";
    for dated in [
        "db/migrate/2026-12-08_add_user_index.sql",
        "fixtures/dt=2026-12-08/events.jsonl",
    ] {
        let input: String = [normal, dated]
            .into_iter()
            .flat_map(|path| (1..=5).map(move |n| format!("{path}:{n}:value {n}\n")))
            .collect();
        assert_original_search_view(&input);
    }
}

#[test]
fn context_search_keeps_hits_in_files_with_a_shared_name_prefix() {
    use std::fmt::Write as _;

    // Both are real filenames. The second also looks like context for the first.
    let file = "workspace/inventory/very_long_directory/report.rs";
    let snapshot = format!("{file}-2026-12-18_snapshot.rs");
    for paths in [[file, snapshot.as_str()], [snapshot.as_str(), file]] {
        let mut input = String::new();
        for path in paths {
            for number in 1..=6 {
                writeln!(input, "{path}:{number}:payload\r").unwrap();
            }
        }
        assert_original_search_view(&input);
    }
}

#[test]
fn context_search_does_not_attach_snapshot_hits_to_a_live_file() {
    // rg -n -C 1 --no-context-separator can put two files next to each
    // other. Restoring the bytes alone would miss a wrongly labelled hit.
    let live = format!("{B}-1-before\n{B}:2:MATCH\n{B}-3-after\n");
    let snapshot = format!("{B}-2026-copy.rs:1:MATCH\n");
    for input in [
        format!("{live}{snapshot}"),
        format!("{snapshot}{live}"),
        format!("{live}{snapshot}{live}"),
        // The filename can even look like the next line of the live file.
        format!("{live}{B}-4-copy.rs:1:MATCH\n"),
        format!("{}{B}:1:MATCH\n{snapshot}", context_input()),
        format!("{}{snapshot}", live.repeat(300)),
    ] {
        let run = PostToolPipeline::run(&api(&input), &build_log_config(), None);
        assert!(run.response.output == input);
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
    }
}

#[test]
fn context_search_rejects_context_shared_by_two_adjacent_filenames() {
    // rg -B1 or -A1 --no-context-separator. In both orders the context
    // belongs to B-2, even though it parses as line 2 of B.
    let hits: String = (1..=6).map(|n| format!("{B}:{n}:MATCH\n")).collect();
    let numbered: String = (1..=6).map(|n| format!("{B}-2:{n}:MATCH\n")).collect();
    for input in [
        format!("{hits}{B}-2-1-before\n{B}-2:2:MATCH\n"),
        format!("{numbered}{B}-2-7-after\n{hits}"),
    ] {
        let run = PostToolPipeline::run(&api(&input), &build_log_config(), None);
        assert_eq!(run.response.output, input);
        assert!(run.response.applied_operations.is_empty());
    }

    // An ordinary body cannot start a second line number.
    let input = format!("{hits}{B}-2-after\n{numbered}");
    let run = PostToolPipeline::run(&api(&input), &build_log_config(), None);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::SearchPathSharing]
    );
    assert!(run.response.output.contains("-2-after\nFile="));
}

#[test]
fn context_search_keeps_numbered_text_next_to_a_match() {
    let input = format!(
        "{A}-8-start\n{A}-009-before:15:text\n{A}:10:MATCH\n{A}-11-after:42:text\n{A}-12-end\n"
    );
    let run = PostToolPipeline::run(&api(&input), &build_log_config(), None);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::SearchPathSharing]
    );
    assert!(
        run.response
            .output
            .ends_with("-009-before:15:text\n:10:MATCH\n-11-after:42:text\n-12-end\n")
    );
}

#[test]
fn context_search_leaves_distinct_snapshot_paths_unshared() {
    use std::fmt::Write as _;

    let file = "workspace/inventory/very_long_directory/report.rs";
    // A context view could save bytes even where the real paths never repeat.
    let mut distinct = format!("{file}:1:value\n");
    for n in 1..=12 {
        writeln!(distinct, "{file}-{n}-staging.rs:1:value").unwrap();
    }
    assert!(SearchResultsCompressor.compress(&distinct).is_none());
    let run = PostToolPipeline::run(&api(&distinct), &build_log_config(), None);
    assert_eq!(run.response.output, distinct);
    assert!(run.response.applied_operations.is_empty());
    assert!(run.response.stash_keys.is_empty());
}

#[test]
fn context_search_preserves_path_lists_with_numeric_dashes() {
    let input: String = (0..10)
        .map(|n| format!("workspace/results/very_long_folder/snapshots/case-{n}-2snap.rs\n"))
        .collect();
    assert!(SearchResultsCompressor.is_path_list(&input));
    assert_original_search_view(&input);

    // Without a numbered hit or a group separator the same bytes can be a
    // plain path list. They must never be presented as a context view.
    let unanchored = context_input().replace(":8:MATCH", "-8-MATCH");
    assert!(SearchResultsCompressor.is_path_list(&unanchored));
    assert_original_search_view(&unanchored);
}

fn assert_original_search_view(input: &str) {
    let expected = SearchResultsCompressor
        .compress(input)
        .expect("existing search view");
    let mut req = api(input);
    req.tool_name = "Grep".into();
    let run = PostToolPipeline::run(&req, &build_log_config(), None);
    assert_eq!(run.response.output, expected);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::SearchPathSharing]
    );
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert!(run.response.stash_keys.is_empty());
}

#[test]
fn context_search_does_not_override_binary_or_bom_input() {
    for input in [
        format!("\u{feff}{}", context_input()),
        format!("{}{}", context_input(), "\0".repeat(128)),
    ] {
        let run = PostToolPipeline::run(&api(&input), &build_log_config(), None);
        assert_eq!(run.response.content_type, Some(detect(&input)));
        assert_eq!(run.response.output, input);
    }
}

#[test]
fn context_search_is_api_only_and_respects_lifecycle() {
    let input = context_input();
    for mode in 0..12 {
        let mut req = api(&input);
        req.tool_name = "Grep".into();
        let mut config = build_log_config();
        match mode {
            0 => config.force_json = true,
            1 => config.search_path_sharing_enabled = false,
            2 => config.compression_enabled = false,
            3 => config.timeout = Duration::ZERO,
            4 => config.max_input_bytes = input.len() - 1,
            5 => req.capabilities.replace_with_text = false,
            6 => req.capabilities.replace_output = false,
            7 => {
                req.status = ToolResultStatus::Error;
                req.exit_code = Some(1);
            }
            8 => req.content_origin = ContentOrigin::FileRead,
            9 => req.content_origin = ContentOrigin::FileContent,
            10 | 11 => {
                req.tool_name = "Bash".into();
                req.content_origin = ContentOrigin::CommandOutput;
                req.command = Some(
                    if mode == 10 {
                        "rg -C 3 MATCH"
                    } else {
                        "grep -C 3 MATCH file"
                    }
                    .into(),
                );
            }
            _ => unreachable!(),
        }
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let run = PostToolPipeline::run(&req, &config, Some(&store));
        if mode == 1 {
            assert_eq!(run.response.content_type, Some(detect(&input)));
        }
        if mode == 0 {
            assert_eq!(
                run.response.applied_operations,
                [AppliedOperation::SearchPathSharing]
            );
            assert!(run.response.output.contains(":8:MATCH\n"));
        } else {
            assert_eq!(run.response.output, input, "mode {mode}");
        }
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }
}
