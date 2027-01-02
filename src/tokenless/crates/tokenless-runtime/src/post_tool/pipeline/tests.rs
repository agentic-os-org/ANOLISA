use std::sync::atomic::{AtomicUsize, Ordering};

use tokenless_ccr::StashError;
use tokenless_protocol::{OutputOptimization, PostToolCapabilities, ResultKind};

use super::*;

mod browser_snapshot;
mod embedded_html;
mod html;
mod mixed_content;
mod path_list;
mod tabular;
mod vcs_log;
mod vcs_status;

use path_list::path_list_input;
use tabular::tabular_input;

fn search_input() -> String {
    (1..30)
        .map(|line| format!("crates/long_directory/src/search_file.rs:{line}:  value  \r\n"))
        .collect()
}

#[test]
fn search_path_sharing_is_lossless_without_stash_or_recovery() {
    let input = search_input();
    let mut req = request(&input);
    req.content_origin = ContentOrigin::ApiResponse;
    req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::SearchResults));
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::SearchPathSharing]
    );
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert!(run.response.output.contains("29:  value  \r\n"));
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
}

#[test]
fn windows_drive_path_search_results_compress_losslessly() {
    let backslash_rows = (10..15)
        .map(|line| format!(r"C:\repo\long_directory_name\src\main.rs:{line}:    let x = {line};"))
        .collect::<Vec<_>>()
        .join("\n");
    let slash_rows = (20..25)
        .map(|line| {
            format!("D:/repo/long_directory_name/src/lib.rs:{line}:pub fn run_{line}() {{}}")
        })
        .collect::<Vec<_>>()
        .join("\n");
    let input = format!("{backslash_rows}\n{slash_rows}\n");
    let mut req = request(&input);
    req.tool_name = "SearchFiles".into();
    req.content_origin = ContentOrigin::ApiResponse;
    req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::SearchResults));
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::SearchPathSharing]
    );
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert!(run.response.output.len() < input.len());
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
}

#[test]
fn error_prefixed_search_matches_keep_path_sharing_route() {
    let three_rows = (1..=3)
        .map(|line| {
            format!(
                "src/configuration/production_services/long_directory_name/nested/errors.yaml:{line}:error: disabled\n"
            )
        })
        .collect::<String>();
    let thirty_rows = (1..=30)
        .map(|line| {
            format!(
                "config/services/internationalization/production/messages.yaml:{line}:  error: Unable to start service 0\n"
            )
        })
        .collect::<String>();

    for input in [three_rows, thirty_rows] {
        let mut req = request(&input);
        req.tool_name = "SearchFiles".into();
        req.content_origin = ContentOrigin::ApiResponse;
        req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.response.content_type, Some(ContentType::SearchResults));
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::SearchPathSharing]
        );
        assert_eq!(run.response.recoverability, Recoverability::Lossless);
        assert!(run.response.output.len() < input.len());
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }
}

#[test]
fn windows_go_diagnostics_keep_build_log_route_on_error() {
    let mut input = String::new();
    for line in 1..=50 {
        input.push_str(&format!(
            r"C:\repo\long_directory_name\pkg\main.go:{line}:2: undefined: value"
        ));
        input.push('\n');
    }
    for idx in 0..50 {
        input.push_str(&format!("ok  \tgithub.com/acme/pkg{idx:02}\t0.010s\n"));
    }
    input.push_str("FAIL\tgithub.com/acme/pkg\t0.100s\n");

    let mut req = request(&input);
    req.command = Some("go test ./...".into());
    req.status = ToolResultStatus::Error;
    req.exit_code = Some(1);
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::BuildLogReduction]
    );
    assert!(run.response.output.len() < input.len());
}

fn restore_search_path_sharing(view: &str) -> String {
    let mut lines = view.split_inclusive('\n');
    assert_eq!(
        lines.next(),
        Some("[Search results grouped by file; all received lines retained]\n")
    );
    let mut path = String::new();
    let mut original = String::new();
    for line in lines {
        if let Some(quoted) = line.strip_prefix("File=") {
            path = serde_json::from_str(quoted).unwrap();
        } else {
            assert!(!path.is_empty());
            original.push_str(&path);
            original.push(':');
            original.push_str(line);
        }
    }
    original
}

fn assert_api_search_path_sharing(input: &str) {
    let mut req = request(input);
    req.tool_name = "SearchFiles".into();
    req.content_origin = ContentOrigin::ApiResponse;
    req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::SearchResults));
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::SearchPathSharing]
    );
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert!(run.response.output.len() < input.len());
    assert_eq!(restore_search_path_sharing(&run.response.output), input);
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
}

#[test]
fn windows_go_column_search_results_keep_path_sharing_route() {
    let with_col = (3..=14)
        .map(|line| {
            format!(
                "C:\\repo\\long_directory_name\\pkg\\main.go:{line}:5:var needle{line:02} = 1\n"
            )
        })
        .collect::<String>();
    let without_col = (3..=14)
        .map(|line| {
            format!("C:\\repo\\long_directory_name\\pkg\\main.go:{line}:var needle{line:02} = 1\n")
        })
        .collect::<String>();
    assert_api_search_path_sharing(&with_col);
    assert_api_search_path_sharing(&without_col);
}

#[test]
fn windows_c_column_search_results_keep_path_sharing_route() {
    let with_col = (3..=14)
        .map(|line| {
            format!("C:\\repo\\long_directory_name\\src\\app.c:{line}:5:int needle{line:02} = 1;\n")
        })
        .collect::<String>();
    let without_col = (3..=14)
        .map(|line| {
            format!("C:\\repo\\long_directory_name\\src\\app.c:{line}:int needle{line:02} = 1;\n")
        })
        .collect::<String>();
    assert_api_search_path_sharing(&with_col);
    assert_api_search_path_sharing(&without_col);
}

#[test]
fn windows_clang_remarks_keep_build_log_route() {
    let input = concat!(
        "C:/repo/long_directory_name/src/remarks.c:2:25: remark: 'add1' inlined into 'foo' with cost=0 [-Rpass=inline]\n",
        "C:/repo/long_directory_name/src/remarks.c:3:25: remark: 'add1' inlined into 'bar' with cost=0 [-Rpass=inline]\n",
        "C:/repo/long_directory_name/src/remarks.c:4:25: remark: 'add1' inlined into 'baz' with cost=0 [-Rpass=inline]\n",
    );
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&request(input), &build_log_config(), Some(&store));
    assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
    assert_ne!(run.response.disposition, Disposition::Passthrough);
    assert!(
        !run.response
            .applied_operations
            .contains(&AppliedOperation::SearchPathSharing)
    );
}

#[test]
fn grep_protection_is_independent_of_the_search_switch() {
    for (input, origin, content_type) in [
        (
            tabular_input(','),
            ContentOrigin::ApiResponse,
            ContentType::Tabular,
        ),
        (
            tabular_input('\t'),
            ContentOrigin::ApiResponse,
            ContentType::Tabular,
        ),
        (
            record_array(100),
            ContentOrigin::ApiResponse,
            ContentType::Json,
        ),
        (
            build_log(),
            ContentOrigin::CommandOutput,
            ContentType::BuildLog,
        ),
    ] {
        let mut req = request(&input);
        req.tool_name = "Grep".into();
        req.content_origin = origin;
        for enabled in [false, true] {
            let mut config = build_log_config();
            config.search_path_sharing_enabled = enabled;
            for force_json in [false, true] {
                let concrete = Arc::new(CountingStore::default());
                let store: Arc<dyn StashStore> = concrete.clone();
                config.force_json = force_json;
                let run = PostToolPipeline::run(&req, &config, Some(&store));
                assert_eq!(run.response.content_type, Some(content_type));
                assert_eq!(run.response.output, input);
                assert_eq!(
                    run.response.disposition,
                    if enabled {
                        Disposition::NoSavings
                    } else {
                        Disposition::Passthrough
                    }
                );
                assert!(run.operations.is_empty());
                assert!(run.response.applied_operations.is_empty());
                assert!(run.response.stash_keys.is_empty());
                assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
            }
            let mut other_tool = req.clone();
            other_tool.tool_name = "SearchFiles".into();
            config.force_json = false;
            let store: Arc<dyn StashStore> = Arc::new(CountingStore::default());
            let run = PostToolPipeline::run(&other_tool, &config, Some(&store));
            assert_eq!(run.response.disposition, Disposition::Applied);
            assert!(!run.operations.is_empty());
        }
    }
}

#[test]
fn shell_search_uses_only_the_search_compressor_for_every_format() {
    for command in [
        "grep -n match file",
        "cd /testbed && env LANG=C timeout 30 rg match src | sort",
    ] {
        for input in [
            search_input(),
            path_list_input(),
            tabular_input(','),
            record_array(100),
            build_log(),
            "41\n".into(),
            String::new(),
            "1:single-file match\n".repeat(30),
        ] {
            let mut req = request(&input);
            req.tool_name = "Bash".into();
            req.command = Some(command.into());
            req.content_origin = ContentOrigin::CommandOutput;
            for enabled in [false, true] {
                for force_json in [false, true] {
                    let mut config = build_log_config();
                    config.search_path_sharing_enabled = enabled;
                    config.force_json = force_json;
                    let concrete = Arc::new(CountingStore::default());
                    let store: Arc<dyn StashStore> = concrete.clone();
                    let run = PostToolPipeline::run(&req, &config, Some(&store));
                    let candidate = enabled
                        .then(|| SearchResultsCompressor.compress(&input))
                        .flatten();
                    assert_eq!(
                        run.response.output,
                        candidate.clone().unwrap_or_else(|| input.clone()),
                        "{command}"
                    );
                    assert_eq!(
                        run.response.disposition,
                        if candidate.is_some() {
                            Disposition::Applied
                        } else if enabled {
                            Disposition::NoSavings
                        } else {
                            Disposition::Passthrough
                        }
                    );
                    assert!(
                        run.response
                            .applied_operations
                            .iter()
                            .all(|op| *op == AppliedOperation::SearchPathSharing)
                    );
                    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
                }
            }
        }
    }
}

#[test]
fn native_grep_path_sharing_takes_precedence_over_force_json() {
    let mut req = request(&search_input());
    req.tool_name = "Grep".into();
    req.content_origin = ContentOrigin::ApiResponse;
    let run = PostToolPipeline::run(&req, &config(Duration::from_secs(1), 32), None);
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::SearchPathSharing]
    );
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
}

#[test]
fn compound_search_preserves_output_without_segment_boundaries() {
    for (command, input) in [
        (
            "grep -n foo src/a.py && cargo build",
            format!("1:foo\n{}", build_log()),
        ),
        (
            "grep -c '' *.log; cargo test",
            format!("build.log:41\n{}", build_log()),
        ),
        ("rg -l TODO src | xargs cat", record_array(100)),
        (
            "cargo build 2>&1 | grep -E 'error|warning'",
            "warning: diagnostic from the build\n".repeat(40),
        ),
        ("grep -q needle Cargo.toml && cargo build 2>&1", build_log()),
        ("rg --quiet needle Cargo.toml; cargo test", build_log()),
    ] {
        let mut req = request(&input);
        req.command = Some(command.into());
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
        assert_eq!(run.response.output, input, "{command}");
        assert_eq!(run.response.disposition, Disposition::NoSavings);
        assert!(run.response.applied_operations.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }
}

#[test]
fn command_search_protection_requires_command_output() {
    let input = record_array(100);
    for origin in [ContentOrigin::ApiResponse, ContentOrigin::FileRead] {
        let mut req = request(&input);
        req.tool_name = "Custom".into();
        req.content_origin = origin;
        let store: Arc<dyn StashStore> = Arc::new(CountingStore::default());
        let expected = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
        assert_eq!(expected.response.disposition, Disposition::Applied);
        req.command = Some("grep match file".into());
        let actual = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
        assert_eq!(actual.response.output, expected.response.output);
        assert_eq!(actual.response.disposition, expected.response.disposition);
    }
}

#[test]
fn search_path_sharing_respects_lifecycle_gates() {
    let input = search_input();
    for mode in 0..7 {
        let mut req = request(&input);
        req.content_origin = ContentOrigin::ApiResponse;
        let mut config = build_log_config();
        match mode {
            0 => req.content_origin = ContentOrigin::FileContent,
            1 => {
                req.status = ToolResultStatus::Error;
                req.exit_code = Some(127);
            }
            2 => req.capabilities.replace_output = false,
            3 => req.capabilities.replace_with_text = false,
            4 => config.max_input_bytes = input.len() - 1,
            5 => config.min_input_chars = input.chars().count() + 1,
            6 => config.timeout = Duration::ZERO,
            _ => unreachable!(),
        }
        let run = PostToolPipeline::run(&req, &config, None);
        assert_eq!(run.response.output, input);
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
    }
}

#[test]
fn search_dry_run_measures_candidate_without_replacing_output() {
    let input = search_input();
    let mut config = build_log_config();
    config.compression_enabled = false;
    let mut req = request(&input);
    req.content_origin = ContentOrigin::ApiResponse;
    let run = PostToolPipeline::run(&req, &config, None);
    assert_eq!(run.response.disposition, Disposition::DryRun);
    assert_eq!(run.response.output, input);
    assert!(run.response.applied_operations.is_empty());
    assert_eq!(run.operations, [AppliedOperation::SearchPathSharing]);
    assert!(run.response.after_tokens < run.response.before_tokens);
    assert!(run.response.stash_keys.is_empty());
}

#[test]
fn search_rejects_no_savings_and_unparsed_suffixes() {
    for input in [
        "x.rs:1:a\nx.rs:2:b\nx.rs:3:c".to_owned(),
        format!("{}--\n", search_input()),
    ] {
        for (tool, origin, command) in [
            ("Custom", ContentOrigin::ApiResponse, None),
            ("Grep", ContentOrigin::ApiResponse, None),
            (
                "Bash",
                ContentOrigin::CommandOutput,
                Some("grep -n match file"),
            ),
        ] {
            let mut req = request(&input);
            req.tool_name = tool.into();
            req.content_origin = origin;
            req.command = command.map(str::to_owned);
            let store: Arc<dyn StashStore> = Arc::new(CountingStore::default());
            let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
            assert_eq!(run.response.output, input);
            assert_eq!(run.response.disposition, Disposition::NoSavings);
            assert!(run.response.applied_operations.is_empty());
            assert_eq!(run.stash_writes, Some(0));
            assert_eq!(run.stash_errors, Some(0));
            assert_eq!(run.stash_size, Some(0));
        }
    }
}

#[test]
fn bracket_sniffed_non_json_passes_through_instead_of_failing() {
    // Two concatenated JSON documents look like JSON to the bracket
    // sniff but do not parse. The detector delegates authority to the
    // JSON compressor, so this misroute must degrade to passthrough
    // rather than failing the whole PostTool call.
    let input = "{\"items\": [1, 2, 3]}\n{\"second\": \"document\"}\n";
    let mut req = request(input);
    req.tool_name = "WebFetch".into();
    let run = PostToolPipeline::run(&req, &build_log_config(), None);
    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.output, input);
    assert_eq!(run.response.content_type, Some(ContentType::Json));
    assert!(run.response.applied_operations.is_empty());
    assert!(run.response.stash_keys.is_empty());
}

#[derive(Default)]
struct CountingStore {
    inner: InMemoryStore,
    stash_calls: AtomicUsize,
    delete_calls: AtomicUsize,
    /// When nonzero, `stash` starts failing after that many calls.
    fail_stashes_after: usize,
}

impl StashStore for CountingStore {
    fn stash(&self, payload: &str) -> Result<StashWrite, StashError> {
        let calls = self.stash_calls.fetch_add(1, Ordering::Relaxed);
        if self.fail_stashes_after != 0 && calls >= self.fail_stashes_after {
            return Err(StashError::Backend("simulated mid-run failure".to_owned()));
        }
        self.inner.stash(payload)
    }

    fn retrieve(&self, hash: &str) -> Result<Option<String>, StashError> {
        self.inner.retrieve(hash)
    }

    fn len(&self) -> usize {
        self.inner.len()
    }

    fn evict_expired(&self) -> Result<usize, StashError> {
        self.inner.evict_expired()
    }

    fn delete(&self, hash: &str, generation: u64) -> Result<bool, StashError> {
        self.delete_calls.fetch_add(1, Ordering::Relaxed);
        self.inner.delete(hash, generation)
    }
}

fn request(content: &str) -> PostToolRequest {
    PostToolRequest {
        result_kind: ResultKind::Tool,
        tool_name: "Bash".into(),
        content: content.into(),
        status: ToolResultStatus::Success,
        content_origin: ContentOrigin::CommandOutput,
        command: None,
        output_optimization: OutputOptimization::None,
        capabilities: PostToolCapabilities {
            replace_output: true,
            recovery: tokenless_protocol::RecoveryMethod::Shell,
            replace_with_text: true,
        },
        exit_code: None,
        stderr: None,
        original_command: None,
        cwd: None,
    }
}

fn config(timeout: Duration, truncate_arrays_at: usize) -> PostToolPipelineConfig {
    PostToolPipelineConfig {
        timeout,
        max_input_bytes: 1024 * 1024,
        min_input_chars: 0,
        error_min_input_chars: DEFAULT_ERROR_MIN_CHARS,
        compression_enabled: true,
        search_path_sharing_enabled: true,
        diff_compression_enabled: false,
        vcs_status_enabled: false,
        vcs_log_enabled: false,
        html_extraction_enabled: false,
        browser_snapshot_enabled: false,
        stash_enabled: true,
        require_reversibility: false,
        force_json: true,
        allow_toon: false,
        min_toon_chars: usize::MAX,
        mixed_content_enabled: false,
        json: JsonCompressionConfig {
            truncate_arrays_at,
            array_tail_preserve: 0,
            ..JsonCompressionConfig::default()
        },
    }
}

fn record_array(count: usize) -> String {
    serde_json::to_string(
        &(0..count)
            .map(|index| {
                serde_json::json!({
                    "id": index,
                    "message": format!("record-{index}-{}", "x".repeat(80)),
                    "status": "ok"
                })
            })
            .collect::<Vec<_>>(),
    )
    .unwrap()
}

#[test]
fn one_json_domain_trace_reaches_one_stash_commit() {
    let input = serde_json::to_string(&serde_json::json!({
        "debug": "diagnostic context",
        "items": (0..12)
            .map(|index| format!("item-{index}-{}", "x".repeat(80)))
            .collect::<Vec<_>>(),
    }))
    .unwrap();
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();

    let run = PostToolPipeline::run(
        &request(&input),
        &config(Duration::from_secs(1), 2),
        Some(&store),
    );

    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.operations, [AppliedOperation::JsonTruncation]);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::JsonTruncation]
    );
    let output: serde_json::Value = serde_json::from_str(&run.response.output).unwrap();
    assert_eq!(output["debug"], "diagnostic context");
    assert_eq!(run.response.stash_keys.len(), 1);
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 0);
    assert_eq!(concrete.len(), 1);
}

#[test]
fn rejected_json_candidate_is_arbitrated_and_rolled_back_once() {
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(
        &request(r#"["a","b"]"#),
        &config(Duration::from_secs(1), 1),
        Some(&store),
    );

    assert_eq!(run.response.disposition, Disposition::NoSavings);
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.len(), 0);
}

#[test]
fn a_marked_json_document_is_compressed_not_bypassed() {
    // The detector skips one leading byte-order mark, so the marked page
    // takes the JSON path; the parser must skip it too, or that routing
    // turns a passthrough into a pipeline error. Recovery keeps the
    // marked bytes exactly.
    let plain = serde_json::to_string(&serde_json::json!({
        "debug": "discarded noise",
        "items": (0..12)
            .map(|index| format!("item-{index}-{}", "x".repeat(80)))
            .collect::<Vec<_>>(),
    }))
    .unwrap();
    let input = format!("\u{feff}{plain}");
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut config = build_log_config();
    config.json.truncate_arrays_at = 2;
    let run = PostToolPipeline::run(&request(&input), &config, Some(&store));

    assert_eq!(run.response.content_type, Some(ContentType::Json));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert!(run.response.output.chars().count() < input.chars().count());
    assert!(!run.response.output.contains('\u{feff}'));
    // The JSON domain stashes the truncated tail for replay recovery;
    // the uncompressed twin takes exactly this path, mark aside.
    assert_eq!(run.response.stash_keys.len(), 1);
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 1);
}

#[test]
fn record_reduction_has_one_final_commit_and_protocol_operation() {
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(
        &request(&record_array(40)),
        &config(Duration::from_secs(1), 32),
        Some(&store),
    );

    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.operations, [AppliedOperation::JsonRecordReduction]);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::JsonRecordReduction]
    );
    assert_eq!(run.response.recoverability, Recoverability::Retrievable);
    assert_eq!(run.response.stash_keys.len(), 1);
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 0);
    assert_eq!(concrete.len(), 1);
}

#[test]
fn record_reduction_dry_run_uses_only_a_temporary_store() {
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut dry_run = config(Duration::from_secs(1), 32);
    dry_run.compression_enabled = false;
    dry_run.require_reversibility = true;

    let input = record_array(40);
    let run = PostToolPipeline::run(&request(&input), &dry_run, Some(&store));

    assert_eq!(run.response.disposition, Disposition::DryRun);
    assert_eq!(run.response.output, input);
    assert_eq!(run.operations, [AppliedOperation::JsonRecordReduction]);
    assert!(run.response.after_tokens < run.response.before_tokens);
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 0);
    assert_eq!(concrete.len(), 0);
}

#[test]
fn record_candidate_with_no_savings_rolls_back_its_single_write() {
    let input = serde_json::to_string(&vec![serde_json::json!({}); 33]).unwrap();
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let config = config(Duration::from_secs(1), 32);

    let run = PostToolPipeline::run(&request(&input), &config, Some(&store));

    assert_eq!(run.response.disposition, Disposition::NoSavings);
    assert_eq!(run.response.output, input);
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.len(), 0);
}

#[test]
fn timed_out_json_candidate_is_rolled_back_once() {
    let input = serde_json::to_string(
        &(0..12)
            .map(|index| format!("item-{index}-{}", "x".repeat(80)))
            .collect::<Vec<_>>(),
    )
    .unwrap();
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&request(&input), &config(Duration::ZERO, 2), Some(&store));

    assert_eq!(run.response.disposition, Disposition::Timeout);
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.len(), 0);
}

#[test]
fn dry_run_reports_recoverability_for_the_emitted_original() {
    let input = serde_json::to_string(
        &(0..12)
            .map(|index| format!("item-{index}-{}", "x".repeat(80)))
            .collect::<Vec<_>>(),
    )
    .unwrap();
    let mut dry_run = config(Duration::from_secs(1), 2);
    dry_run.compression_enabled = false;
    dry_run.stash_enabled = false;

    let run = PostToolPipeline::run(&request(&input), &dry_run, None);

    assert_eq!(run.response.disposition, Disposition::DryRun);
    assert_eq!(run.response.output, input);
    assert!(run.response.applied_operations.is_empty());
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert!(run.response.after_tokens < run.response.before_tokens);
}

fn build_log() -> String {
    let mut output = "$ cargo build\n".to_owned();
    for index in 0..30 {
        output.push_str(&format!(
            "Compiling package-{index:03} v0.1.{index} with extended progress output\n"
        ));
    }
    output.push_str("Finished `dev` profile [unoptimized] target(s) in 1.2s\n");
    output
}

fn go_test_log() -> String {
    (0..30)
        .map(|index| format!("ok  \tgithub.com/acme/pkg{index:02}\t0.{index:03}s\n"))
        .collect()
}

fn build_log_with_midway_diagnostic() -> String {
    // One cargo run split by a diagnostic into two reducible blocks, so
    // the compressor performs two stash writes.
    let mut output = "$ cargo build\n".to_owned();
    for index in 0..30 {
        if index == 15 {
            output.push_str("error[E0308]: mismatched types\n  --> src/main.rs:3:4\n");
        }
        output.push_str(&format!(
            "Compiling package-{index:03} v0.1.{index} with extended progress output\n"
        ));
    }
    output.push_str("Finished `dev` profile [unoptimized] target(s) in 1.2s\n");
    output
}

fn build_log_with_duplicate_blocks() -> String {
    // Two routine blocks whose omitted payloads are identical, so the
    // compressor creates then refreshes a single stash row.
    let mut output = "$ cargo build\n".to_owned();
    for group in 0..2 {
        for _ in 0..12 {
            output.push_str("Compiling package v0.1.0 with extended progress output\n");
        }
        output.push_str(&format!("phase boundary {group}\n"));
    }
    output.push_str("Finished `dev` profile [unoptimized] target(s) in 1.2s\n");
    output
}

fn build_log_config() -> PostToolPipelineConfig {
    let mut config = config(Duration::from_secs(1), 32);
    config.force_json = false;
    config.require_reversibility = true;
    config
}

fn diff_input(context_width: usize) -> String {
    format!(
        "diff --git a/f b/f\nindex 123..456 100644\n--- a/f\n+++ b/f\n@@ -1,12 +1,12 @@\n{}-old\n+new\n tail\n",
        format!(" {}\n", "x".repeat(context_width)).repeat(10)
    )
}

#[test]
fn diff_respects_disable_and_requires_recovery_and_command_text() {
    let input = diff_input(100);
    for mode in 0..11 {
        let mut req = request(&input);
        let mut config = build_log_config();
        config.diff_compression_enabled = true;
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        match mode {
            0 => config.diff_compression_enabled = false,
            1 => config.stash_enabled = false,
            2 => req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None,
            3 => req.capabilities.replace_output = false,
            4 => req.capabilities.replace_with_text = false,
            5 => req.content_origin = ContentOrigin::FileContent,
            6 => req.content_origin = ContentOrigin::ApiResponse,
            7 => req.tool_name = "Grep".into(),
            8 => {
                req.status = ToolResultStatus::Error;
                req.exit_code = Some(127);
            }
            9 => config.max_input_bytes = input.len() - 1,
            10 => {}
            _ => unreachable!(),
        }
        let run =
            PostToolPipeline::run(&req, &config, if mode == 10 { None } else { Some(&store) });
        assert_eq!(run.response.output, input, "mode {mode}");
        assert!(run.operations.is_empty(), "mode {mode}");
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }
}

#[test]
fn diff_retains_changes_and_recovers_original_with_one_stash_write() {
    let input = diff_input(100);
    for origin in [ContentOrigin::CommandOutput, ContentOrigin::FileRead] {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut config = build_log_config();
        config.diff_compression_enabled = true;
        let mut req = request(&input);
        req.content_origin = origin;
        let run = PostToolPipeline::run(&req, &config, Some(&store));

        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::DiffReduction]
        );
        assert_eq!(run.response.recoverability, Recoverability::Retrievable);
        assert!(run.response.output.contains("-old\n+new\n tail\n"));
        assert!(run.response.output.contains("@@ -9,4 +9,4 @@"));
        assert!(run.response.before_tokens - run.response.after_tokens >= 16);
        assert_eq!(run.response.stash_keys.len(), 1);
        assert_eq!(
            concrete.retrieve(&run.response.stash_keys[0]).unwrap(),
            Some(input.clone())
        );
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 1);
        assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 0);
    }
}

#[test]
fn diff_rejection_rolls_back_and_dry_run_uses_temporary_stash() {
    for mode in 0..4 {
        let input = diff_input(if mode == 0 { 1 } else { 100 });
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut config = build_log_config();
        config.diff_compression_enabled = true;
        let mut req = request(&input);
        let (disposition, writes, deletes) = match mode {
            0 => (Disposition::NoSavings, 1, 1),
            1 => {
                config.timeout = Duration::ZERO;
                (Disposition::Timeout, 1, 1)
            }
            2 => {
                config.compression_enabled = false;
                (Disposition::DryRun, 0, 0)
            }
            3 => {
                req.content.push_str("[Output truncated by host]\n");
                (Disposition::NoSavings, 0, 0)
            }
            _ => unreachable!(),
        };
        let run = PostToolPipeline::run(&req, &config, Some(&store));
        assert_eq!(run.response.disposition, disposition, "mode {mode}");
        assert_eq!(run.response.output, req.content);
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), writes);
        assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), deletes);
        assert_eq!(concrete.len(), 0);
        if mode == 2 {
            assert_eq!(run.operations, [AppliedOperation::DiffReduction]);
            assert!(run.response.before_tokens - run.response.after_tokens >= 16);
        }
    }
}

#[test]
fn diff_stash_failure_degrades_to_unchanged_and_counts_one_error() {
    // The stash backend, not the diff renderer, fails here (disk full,
    // read-only state). The pipeline must degrade to the unchanged
    // candidate and surface the failure through the stash-error counter
    // — like the JSON, build-log and tabular domains — so the lifecycle
    // reports RuntimeError::StashWrite instead of failing the whole
    // PostTool call as RuntimeError::Pipeline.
    let input = diff_input(100);
    let mut config = build_log_config();
    config.diff_compression_enabled = true;
    let mut req = request(&input);
    req.content_origin = ContentOrigin::CommandOutput;
    // CountingStore with the counter pre-advanced past the threshold so
    // the very first `stash` call fails, matching the FailingStore this
    // replaces without a third copy of the double.
    let store: Arc<dyn StashStore> = Arc::new(CountingStore {
        stash_calls: AtomicUsize::new(1),
        fail_stashes_after: 1,
        ..CountingStore::default()
    });
    let run = PostToolPipeline::run(&req, &config, Some(&store));

    assert_eq!(run.response.output, input);
    assert_eq!(run.response.disposition, Disposition::NoSavings);
    assert!(run.response.applied_operations.is_empty());
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(run.stash_errors, Some(1));
    assert_eq!(run.stash_writes, Some(0));
}

#[test]
fn colored_diff_runs_stage1_lossless_without_recovery_and_uses_one_token_threshold() {
    // Only ANSI cleanup runs (no excess context to crop), saving fewer than 16
    // tokens so this also pins the 1-token threshold for Stage 1 lossless diffs.
    let input = "\x1b[1mdiff --git a/f b/f\x1b[m\n\
        \x1b[1mindex 123..456 100644\x1b[m\n\
        \x1b[1m--- a/f\x1b[m\n\
        \x1b[1m+++ b/f\x1b[m\n\
        \x1b[36m@@ -1,2 +1,2 @@\x1b[m\n \
        context\n\
        \x1b[31m-old\x1b[m\n\
        \x1b[32m+new\x1b[m\n";
    for mode in 0..3 {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut config = build_log_config();
        config.diff_compression_enabled = true;
        config.min_input_chars = 0;
        let mut req = request(input);
        match mode {
            0 => req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None,
            1 => config.stash_enabled = false,
            2 => {}
            _ => unreachable!(),
        }
        let run = PostToolPipeline::run(&req, &config, if mode == 2 { None } else { Some(&store) });
        assert_eq!(
            run.response.disposition,
            Disposition::Applied,
            "mode {mode}"
        );
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::TerminalCleanup],
            "mode {mode}"
        );
        assert_eq!(run.response.recoverability, Recoverability::Lossless);
        assert!(run.response.stash_keys.is_empty());
        assert!(!run.response.output.contains('\x1b'));
        assert!(run.response.before_tokens > run.response.after_tokens);
        assert!(run.response.before_tokens - run.response.after_tokens < 16);
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }
}

#[test]
fn diff_error_fact_guard_falls_back_to_stage1_lossless_and_rolls_back_stage2_stash() {
    // Diagnostic line sits in far-away unchanged context so Stage 2 cropping
    // omits it and triggers `fact_guard::verify`. With ANSI codes present, the
    // pipeline must roll back the Stage 2 Stash write and apply Stage 1 cleanup.
    let mut colored = String::from(
        "\x1b[1m--- old/lib.rs\x1b[0m\n\
         \x1b[1m+++ new/lib.rs\x1b[0m\n\
         \x1b[36m@@ -1,12 +1,12 @@\x1b[0m\n \
         error[E0308]: mismatched types in context line\n",
    );
    for _ in 0..9 {
        colored.push_str(&format!(" {}\n", "x".repeat(80)));
    }
    colored.push_str("\x1b[31m-old_val\x1b[0m\n\x1b[32m+new_val\x1b[0m\n tail\n");

    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut config = build_log_config();
    config.diff_compression_enabled = true;
    let mut req = request(&colored);
    req.status = ToolResultStatus::Error;
    req.exit_code = Some(1);

    let run = PostToolPipeline::run(&req, &config, Some(&store));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::TerminalCleanup]
    );
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert!(run.response.stash_keys.is_empty());
    assert!(run.fact_guard_violation.is_none());
    assert!(!run.response.output.contains('\x1b'));
    assert!(
        run.response
            .output
            .contains("error[E0308]: mismatched types in context line")
    );
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.len(), 0);
    assert_eq!(run.stash_writes, Some(0));

    // Without ANSI (no Stage 1 lossless change), the same fact_guard violation
    // rolls back Stage 2 Stash and falls back to raw input with violation recorded.
    let uncolored = tokenless_compressors::clean_terminal(&colored);
    let concrete_plain = Arc::new(CountingStore::default());
    let store_plain: Arc<dyn StashStore> = concrete_plain.clone();
    let mut req_plain = request(&uncolored);
    req_plain.status = ToolResultStatus::Error;
    req_plain.exit_code = Some(1);

    let run_plain = PostToolPipeline::run(&req_plain, &config, Some(&store_plain));
    assert_eq!(run_plain.response.disposition, Disposition::NoSavings);
    assert_eq!(run_plain.response.output, uncolored);
    assert!(run_plain.response.applied_operations.is_empty());
    assert!(run_plain.response.stash_keys.is_empty());
    assert_eq!(
        run_plain.fact_guard_violation,
        Some(super::super::FactViolation::DiagnosticCode)
    );
    assert_eq!(concrete_plain.stash_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete_plain.delete_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete_plain.len(), 0);
}

#[test]
fn bare_diff_u_exit_code_1_and_git_show_compress_through_pipeline() {
    let bare = format!(
        "--- old/app.rs\t2026-12-03 10:00:00\n\
         +++ new/app.rs\t2026-12-03 10:01:00\n\
         @@ -1,12 +1,12 @@\n{}-old\n+new\n tail\n",
        format!(" {}\n", "y".repeat(80)).repeat(10)
    );
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut config = build_log_config();
    config.diff_compression_enabled = true;
    let mut req = request(&bare);
    req.status = ToolResultStatus::Error;
    req.exit_code = Some(1);

    let run = PostToolPipeline::run(&req, &config, Some(&store));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::DiffReduction]
    );
    assert_eq!(run.response.recoverability, Recoverability::Retrievable);
    assert!(run.fact_guard_violation.is_none());
    assert_eq!(run.response.stash_keys.len(), 1);
    assert_eq!(concrete.len(), 1);

    let git_show = format!(
        "commit 585fbdb91234567890abcdef1234567890abcdef\n\
         Author: Alice <alice@example.com>\n\
         Date:   Thu Dec 3 14:00:00 2026 +0800\n\n\
             feat: update app\n\n\
         diff --git a/app.rs b/app.rs\n\
         index 123..456 100644\n\
         --- a/app.rs\n\
         +++ b/app.rs\n\
         @@ -1,12 +1,12 @@\n{}-old\n+new\n tail\n",
        format!(" {}\n", "z".repeat(80)).repeat(10)
    );
    let req_show = request(&git_show);
    let run_show = PostToolPipeline::run(&req_show, &config, Some(&store));
    assert_eq!(run_show.response.disposition, Disposition::Applied);
    assert_eq!(
        run_show.response.applied_operations,
        [AppliedOperation::DiffReduction]
    );
    assert!(run_show.response.output.contains("feat: update app"));
    assert!(run_show.response.output.contains("@@ -9,4 +9,4 @@"));
}

#[test]
fn diff_stage1_preserves_literal_sgr_bytes_in_changed_lines_without_recovery() {
    let mut config = build_log_config();
    config.diff_compression_enabled = true;
    config.min_input_chars = 0;

    // Uncolored Git `--color=never` with literal SGR stays untouched, while
    // unambiguous colored Git (`--ws-error-highlight=none` with zero residual
    // SGR) cleans losslessly to `--color=never` in Stage 1.
    let git_never_literal = concat!(
        "diff --git a/dev/null b/-\n",
        "new file mode 100644\n",
        "index 0000000..1234567\n",
        "--- /dev/null\n",
        "+++ b/-\n",
        "@@ -0,0 +1,2 @@\n",
        "+red: \x1b[31mhello\x1b[0m\n",
        "+plain\n",
    );
    let mut req_never = request(git_never_literal);
    req_never.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let run_never = PostToolPipeline::run(&req_never, &config, None);
    assert_eq!(run_never.response.output, git_never_literal);
    assert!(run_never.response.applied_operations.is_empty());

    let git_plain_never = concat!(
        "diff --git a/dev/null b/-\n",
        "new file mode 100644\n",
        "index 0000000..1234567\n",
        "--- /dev/null\n",
        "+++ b/-\n",
        "@@ -0,0 +1,2 @@\n",
        "+first\n",
        "+plain\n",
    );
    let git_plain_always = concat!(
        "\x1b[1mdiff --git a/dev/null b/-\x1b[m\n",
        "\x1b[1mnew file mode 100644\x1b[m\n",
        "\x1b[1mindex 0000000..1234567\x1b[m\n",
        "\x1b[1m--- /dev/null\x1b[m\n",
        "\x1b[1m+++ b/-\x1b[m\n",
        "\x1b[36m@@ -0,0 +1,2 @@\x1b[m\n",
        "\x1b[32m+first\x1b[m\n",
        "\x1b[32m+plain\x1b[m\n",
    );
    let mut req_always = request(git_plain_always);
    req_always.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let run_always = PostToolPipeline::run(&req_always, &config, None);
    assert_eq!(run_always.response.disposition, Disposition::Applied);
    assert_eq!(
        run_always.response.applied_operations,
        [AppliedOperation::TerminalCleanup]
    );
    assert_eq!(run_always.response.recoverability, Recoverability::Lossless);
    assert_eq!(run_always.response.output, git_plain_never);

    // Colored Git diffs that retain residual SGR after outer framing cleanup
    // (sign-split, trailing-whitespace highlight, custom `color.diff.*`, or
    // literal escapes inside payload) pass through intact without recovery.
    let git_ambiguous = concat!(
        "\x1b[1mdiff --git a/dev/null b/-\x1b[m\n",
        "\x1b[1mnew file mode 100644\x1b[m\n",
        "\x1b[1mindex 0000000..1234567\x1b[m\n",
        "\x1b[1m--- /dev/null\x1b[m\n",
        "\x1b[1m+++ b/-\x1b[m\n",
        "\x1b[36m@@ -0,0 +1,2 @@\x1b[m\n",
        "+\x1b[mnormal_color_add\x1b[m\n",
        "\x1b[32m+new \x1b[m\x1b[41m \x1b[m\n",
    );
    let mut req_ambiguous = request(git_ambiguous);
    req_ambiguous.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let run_ambiguous = PostToolPipeline::run(&req_ambiguous, &config, None);
    assert_eq!(run_ambiguous.response.disposition, Disposition::NoSavings);
    assert!(run_ambiguous.response.applied_operations.is_empty());
    assert_eq!(run_ambiguous.response.output, git_ambiguous);

    // GNU `diff -u --color=always` vs `--color=never`: trailing `\x1b[m` on
    // context lines and col-0 `\x1b[0m\x1b[32m` on `+` lines stay intact.
    let gnu_never = concat!(
        "--- a.txt\t2026-12-04 03:00:00 +0000\n",
        "+++ b.txt\t2026-12-04 03:01:00 +0000\n",
        "@@ -1,2 +1,2 @@\n",
        " ctx\x1b[m\n",
        "-old\n",
        "+\x1b[0m\x1b[32mnew\n",
    );
    let gnu_always = concat!(
        "\x1b[1m--- a.txt\t2026-12-04 03:00:00 +0000\x1b[0m\n",
        "\x1b[1m+++ b.txt\t2026-12-04 03:01:00 +0000\x1b[0m\n",
        "\x1b[36m@@ -1,2 +1,2 @@\x1b[0m\n",
        " ctx\x1b[m\n",
        "\x1b[31m-old\x1b[0m\n",
        "\x1b[32m+\x1b[0m\x1b[32mnew\x1b[0m\n",
    );
    let mut req_gnu = request(gnu_always);
    req_gnu.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let run_gnu = PostToolPipeline::run(&req_gnu, &config, None);
    assert_eq!(run_gnu.response.disposition, Disposition::Applied);
    assert_eq!(
        run_gnu.response.applied_operations,
        [AppliedOperation::TerminalCleanup]
    );
    assert_eq!(run_gnu.response.recoverability, Recoverability::Lossless);
    assert_eq!(run_gnu.response.output, gnu_never);

    // Stage 2 with Shell recovery also fails open unchanged when residual SGR
    // remains after uniform `+` sign-split cleanup (custom `color.diff.new=normal`,
    // CRLF trailing-whitespace highlights, or `--ws-error-highlight=all`).
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut base_u40 = String::from(
        "\x1b[1mdiff --git a/f.txt b/f.txt\x1b[m\n\
         \x1b[1mindex 1111111..2222222 100644\x1b[m\n\
         \x1b[1m--- a/f.txt\x1b[m\n\
         \x1b[1m+++ b/f.txt\x1b[m\n\
         \x1b[36m@@ -1,40 +1,40 @@\x1b[m\n",
    );
    for i in 1..=19 {
        base_u40.push_str(&format!(" line_{i:02}_xxxxxxxxxxxxxxxxxxxx\x1b[m\n"));
    }
    let mut normal_u40 = base_u40.clone();
    normal_u40.push_str("\x1b[31m-old\x1b[m\n+\x1b[mnew payload\x1b[m\n");
    let mut crlf_u40 = base_u40.clone();
    crlf_u40
        .push_str("\x1b[31m-old\r\x1b[m\n\x1b[32m+\x1b[m\x1b[32mnew\x1b[m\x1b[41m   \r\x1b[m\n");
    for i in 21..=40 {
        let ctx = format!(" line_{i:02}_xxxxxxxxxxxxxxxxxxxx\x1b[m\n");
        normal_u40.push_str(&ctx);
        crlf_u40.push_str(&ctx);
    }
    let mut ws_all = String::from(
        "\x1b[1mdiff --git a/w.txt b/w.txt\x1b[m\n\
         \x1b[1mindex 1111111..2222222 100644\x1b[m\n\
         \x1b[1m--- a/w.txt\x1b[m\n\
         \x1b[1m+++ b/w.txt\x1b[m\n\
         \x1b[36m@@ -1,40 +1,40 @@\x1b[m\n",
    );
    for i in 1..=19 {
        ws_all.push_str(&format!(" \x1b[mline_{i:02}_xxxxxxxxxxxxxxxxxxxx\x1b[m\n"));
    }
    ws_all.push_str("\x1b[31m-\x1b[m\x1b[31mold\x1b[m\n\x1b[32m+\x1b[m\x1b[32mnew\x1b[m\n");
    for i in 21..=40 {
        ws_all.push_str(&format!(" \x1b[mline_{i:02}_xxxxxxxxxxxxxxxxxxxx\x1b[m\n"));
    }
    for case in [&normal_u40, &crlf_u40, &ws_all] {
        let req_s2 = request(case);
        let run_s2 = PostToolPipeline::run(&req_s2, &config, Some(&store));
        assert_eq!(run_s2.response.disposition, Disposition::NoSavings);
        assert!(run_s2.response.applied_operations.is_empty());
        assert!(run_s2.response.stash_keys.is_empty());
        assert_eq!(run_s2.response.output, *case);
    }
    assert_eq!(concrete.len(), 0);
}

#[test]
fn host_trimmed_bash_diffs_compress_retrievably_and_stay_strict_without_recovery() {
    let mut config = build_log_config();
    config.diff_compression_enabled = true;
    config.min_input_chars = 0;
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();

    // Plain uncolored `git diff -U10` missing its trailing `\n` compresses via
    // Stage 2 with Stash, while `recovery = None` fails open unchanged.
    let mut plain = String::from(
        "diff --git a/src/lib.rs b/src/lib.rs\n\
         index 1111111..2222222 100644\n\
         --- a/src/lib.rs\n\
         +++ b/src/lib.rs\n\
         @@ -1,13 +1,13 @@\n",
    );
    for i in 1..=10 {
        plain.push_str(&format!(" line_{i:02}_{}\n", "x".repeat(60)));
    }
    plain.push_str("-old_value\n+new_value\n tail_line_01\n tail_line_02");

    let mut req_no_recovery = request(&plain);
    req_no_recovery.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let run_no_rec = PostToolPipeline::run(&req_no_recovery, &config, Some(&store));
    assert_eq!(run_no_rec.response.disposition, Disposition::NoSavings);
    assert_eq!(run_no_rec.response.output, plain);
    assert_eq!(concrete.len(), 0);

    let run_plain = PostToolPipeline::run(&request(&plain), &config, Some(&store));
    assert_eq!(run_plain.response.disposition, Disposition::Applied);
    assert_eq!(
        run_plain.response.recoverability,
        Recoverability::Retrievable
    );
    assert_eq!(
        run_plain.response.applied_operations,
        [AppliedOperation::DiffReduction]
    );
    assert_eq!(run_plain.response.stash_keys.len(), 1);
    assert!(!run_plain.response.output.contains("[End diff]"));
    assert!(run_plain.response.output.ends_with(" tail_line_02"));

    // Host-trimmed bare `diff -u` with exit_code=1 (`ToolResultStatus::Error`)
    // also compresses retrievably through the error-path FactInvariantGuard.
    let mut bare = String::from(
        "--- a.txt\t2026-12-07 10:00:00\n\
         +++ b.txt\t2026-12-07 10:01:00\n\
         @@ -1,13 +1,13 @@\n",
    );
    for i in 1..=10 {
        bare.push_str(&format!(" ctx_{i:02}_{}\n", "y".repeat(60)));
    }
    bare.push_str("-before\n+after\n end_01\n end_02");
    let mut req_err = request(&bare);
    req_err.status = ToolResultStatus::Error;
    req_err.exit_code = Some(1);
    let run_err = PostToolPipeline::run(&req_err, &config, Some(&store));
    assert_eq!(run_err.response.disposition, Disposition::Applied);
    assert_eq!(run_err.response.recoverability, Recoverability::Retrievable);
    assert_eq!(
        run_err.response.applied_operations,
        [AppliedOperation::DiffReduction]
    );
    assert!(!run_err.response.output.contains("[End diff]"));
    assert!(run_err.response.output.ends_with(" end_02"));
}

const MAVEN_LOG: &str = include_str!(
    "../../../../tokenless-compressors/tests/fixtures/build_logs/maven/jsoup_batch.txt"
);

#[test]
fn maven_layout_routes_without_recovery_and_never_writes_stash() {
    for mode in 0..4 {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(MAVEN_LOG);
        let mut config = build_log_config();
        if mode == 0 {
            req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
        }
        if mode == 1 {
            config.stash_enabled = false;
        }
        if mode == 3 {
            req.content_origin = ContentOrigin::FileRead;
        }
        let run = PostToolPipeline::run(&req, &config, if mode == 2 { None } else { Some(&store) });
        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
        assert_eq!(run.response.recoverability, Recoverability::Lossless);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::BuildLogReduction]
        );
        assert!(run.response.after_tokens < run.response.before_tokens);
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }
}

#[test]
fn maven_obeys_existing_source_status_replacement_and_acceptance_guards() {
    for mode in 0..8 {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(MAVEN_LOG);
        let mut config = build_log_config();
        match mode {
            0 => {
                req.status = ToolResultStatus::Error;
                req.exit_code = Some(127);
            }
            1 => req.capabilities.replace_output = false,
            2 => req.content_origin = ContentOrigin::FileContent,
            3 => req.content_origin = ContentOrigin::ApiResponse,
            4 => config.min_input_chars = usize::MAX,
            5 => config.compression_enabled = false,
            6 => config.timeout = Duration::ZERO,
            _ => req.command = Some("rg needle build.log".into()),
        }
        let run = PostToolPipeline::run(&req, &config, Some(&store));
        assert_eq!(run.response.output, MAVEN_LOG, "mode {mode}");
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
        if mode == 5 {
            assert_eq!(run.response.disposition, Disposition::DryRun);
        }
        if mode == 6 {
            assert_eq!(run.response.disposition, Disposition::Timeout);
        }
    }
}

const PNPM_INSTALL: &str = include_str!(
    "../../../../tokenless-compressors/tests/fixtures/build_logs/pnpm_install_live.txt"
);

const GRADLE_LOG: &str = include_str!(
    "../../../../tokenless-compressors/tests/fixtures/build_logs/gradle/resilience4j_incremental.txt"
);

const CTEST_LOG: &str = include_str!(
    "../../../../tokenless-compressors/tests/fixtures/build_logs/ctest/brotli_serial.txt"
);

const CMAKE_BUILD_LOG: &str = include_str!(
    "../../../../tokenless-compressors/tests/fixtures/build_logs/cmake_build/brotli_ninja_cold.txt"
);

#[test]
fn cmake_build_layout_routes_without_recovery_and_never_writes_stash() {
    for mode in 0..4 {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(CMAKE_BUILD_LOG);
        let mut config = build_log_config();
        if mode == 0 {
            req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
        }
        if mode == 1 {
            config.stash_enabled = false;
        }
        if mode == 3 {
            req.content_origin = ContentOrigin::FileRead;
        }
        let run = PostToolPipeline::run(&req, &config, if mode == 2 { None } else { Some(&store) });
        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
        assert_eq!(run.response.recoverability, Recoverability::Lossless);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::BuildLogReduction]
        );
        assert!(run.response.after_tokens < run.response.before_tokens);
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }
}

#[test]
fn cmake_build_obeys_existing_source_status_replacement_and_acceptance_guards() {
    for mode in 0..8 {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(CMAKE_BUILD_LOG);
        let mut config = build_log_config();
        match mode {
            0 => {
                req.status = ToolResultStatus::Error;
                req.exit_code = Some(127);
            }
            1 => req.capabilities.replace_output = false,
            2 => req.content_origin = ContentOrigin::FileContent,
            3 => req.content_origin = ContentOrigin::ApiResponse,
            4 => config.min_input_chars = usize::MAX,
            5 => config.compression_enabled = false,
            6 => config.timeout = Duration::ZERO,
            _ => req.command = Some("rg needle build.log".into()),
        }
        let run = PostToolPipeline::run(&req, &config, Some(&store));
        assert_eq!(run.response.output, CMAKE_BUILD_LOG, "mode {mode}");
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
        if mode == 5 {
            assert_eq!(run.response.disposition, Disposition::DryRun);
        }
        if mode == 6 {
            assert_eq!(run.response.disposition, Disposition::Timeout);
        }
    }
}

const CC_COMPILE_LOG: &str = include_str!(
    "../../../../tokenless-compressors/tests/fixtures/build_logs/cc_compile/brotli_make_verbose.txt"
);

const ZSTD_COMPILE_LOG: &str = include_str!(
    "../../../../tokenless-compressors/tests/fixtures/build_logs/cc_compile/zstd_make_lib_v1_gcc.txt"
);

#[test]
fn cc_compile_layout_routes_without_recovery_and_never_writes_stash() {
    for log in [CC_COMPILE_LOG, ZSTD_COMPILE_LOG] {
        for mode in 0..4 {
            let concrete = Arc::new(CountingStore::default());
            let store: Arc<dyn StashStore> = concrete.clone();
            let mut req = request(log);
            let mut config = build_log_config();
            if mode == 0 {
                req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
            }
            if mode == 1 {
                config.stash_enabled = false;
            }
            if mode == 3 {
                req.content_origin = ContentOrigin::FileRead;
            }
            let run =
                PostToolPipeline::run(&req, &config, if mode == 2 { None } else { Some(&store) });
            assert_eq!(run.response.disposition, Disposition::Applied);
            assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
            assert_eq!(run.response.recoverability, Recoverability::Lossless);
            assert_eq!(
                run.response.applied_operations,
                [AppliedOperation::BuildLogReduction]
            );
            assert!(run.response.after_tokens < run.response.before_tokens);
            assert!(run.response.stash_keys.is_empty());
            assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
        }
    }
}

#[test]
fn cc_compile_obeys_existing_source_status_replacement_and_acceptance_guards() {
    for mode in 0..8 {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(CC_COMPILE_LOG);
        let mut config = build_log_config();
        match mode {
            0 => req.status = ToolResultStatus::Error,
            1 => req.capabilities.replace_output = false,
            2 => req.content_origin = ContentOrigin::FileContent,
            3 => req.content_origin = ContentOrigin::ApiResponse,
            4 => config.min_input_chars = usize::MAX,
            5 => config.compression_enabled = false,
            6 => config.timeout = Duration::ZERO,
            _ => req.command = Some("rg needle build.log".into()),
        }
        let run = PostToolPipeline::run(&req, &config, Some(&store));
        assert_eq!(run.response.output, CC_COMPILE_LOG, "mode {mode}");
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
        if mode == 5 {
            assert_eq!(run.response.disposition, Disposition::DryRun);
        }
        if mode == 6 {
            assert_eq!(run.response.disposition, Disposition::Timeout);
        }
    }
}

#[test]
fn ctest_layout_routes_without_recovery_and_never_writes_stash() {
    for mode in 0..4 {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(CTEST_LOG);
        let mut config = build_log_config();
        if mode == 0 {
            req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
        }
        if mode == 1 {
            config.stash_enabled = false;
        }
        if mode == 3 {
            req.content_origin = ContentOrigin::FileRead;
        }
        let run = PostToolPipeline::run(&req, &config, if mode == 2 { None } else { Some(&store) });
        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
        assert_eq!(run.response.recoverability, Recoverability::Lossless);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::BuildLogReduction]
        );
        assert!(run.response.after_tokens < run.response.before_tokens);
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }
}

#[test]
fn ctest_obeys_existing_source_status_replacement_and_acceptance_guards() {
    for mode in 0..8 {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(CTEST_LOG);
        let mut config = build_log_config();
        match mode {
            0 => {
                req.status = ToolResultStatus::Error;
                req.exit_code = Some(127);
            }
            1 => req.capabilities.replace_output = false,
            2 => req.content_origin = ContentOrigin::FileContent,
            3 => req.content_origin = ContentOrigin::ApiResponse,
            4 => config.min_input_chars = usize::MAX,
            5 => config.compression_enabled = false,
            6 => config.timeout = Duration::ZERO,
            _ => req.command = Some("rg needle ctest.log".into()),
        }
        let run = PostToolPipeline::run(&req, &config, Some(&store));
        assert_eq!(run.response.output, CTEST_LOG, "mode {mode}");
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
        if mode == 5 {
            assert_eq!(run.response.disposition, Disposition::DryRun);
        }
        if mode == 6 {
            assert_eq!(run.response.disposition, Disposition::Timeout);
        }
    }
}

#[test]
fn gradle_layout_routes_without_recovery_and_never_writes_stash() {
    for mode in 0..4 {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(GRADLE_LOG);
        let mut config = build_log_config();
        if mode == 0 {
            req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
        }
        if mode == 1 {
            config.stash_enabled = false;
        }
        if mode == 3 {
            req.content_origin = ContentOrigin::FileRead;
        }
        let run = PostToolPipeline::run(&req, &config, if mode == 2 { None } else { Some(&store) });
        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
        assert_eq!(run.response.recoverability, Recoverability::Lossless);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::BuildLogReduction]
        );
        assert!(run.response.after_tokens < run.response.before_tokens);
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }
}

#[test]
fn gradle_obeys_existing_source_status_replacement_and_acceptance_guards() {
    for mode in 0..8 {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(GRADLE_LOG);
        let mut config = build_log_config();
        match mode {
            0 => {
                req.status = ToolResultStatus::Error;
                req.exit_code = Some(127);
            }
            1 => req.capabilities.replace_output = false,
            2 => req.content_origin = ContentOrigin::FileContent,
            3 => req.content_origin = ContentOrigin::ApiResponse,
            4 => config.min_input_chars = usize::MAX,
            5 => config.compression_enabled = false,
            6 => config.timeout = Duration::ZERO,
            _ => req.command = Some("rg needle build.log".into()),
        }
        let run = PostToolPipeline::run(&req, &config, Some(&store));
        assert_eq!(run.response.output, GRADLE_LOG, "mode {mode}");
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
        if mode == 5 {
            assert_eq!(run.response.disposition, Disposition::DryRun);
        }
        if mode == 6 {
            assert_eq!(run.response.disposition, Disposition::Timeout);
        }
    }
}

#[test]
fn pnpm_layout_is_lossless_without_recovery_or_storage() {
    for mode in 0..3 {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(PNPM_INSTALL);
        let mut config = build_log_config();
        if mode == 0 {
            req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
        } else if mode == 1 {
            config.stash_enabled = false;
        }
        let run = PostToolPipeline::run(&req, &config, if mode == 2 { None } else { Some(&store) });
        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
        assert_eq!(run.response.recoverability, Recoverability::Lossless);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::BuildLogReduction]
        );
        assert_eq!(run.response.before_tokens, 332);
        assert_eq!(run.response.after_tokens, 256);
        assert_eq!(run.response.output.matches("Progress:").count(), 13);
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }
}

#[test]
fn pnpm_combines_layout_and_progress_in_one_committed_candidate() {
    for origin in [ContentOrigin::CommandOutput, ContentOrigin::FileRead] {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(PNPM_INSTALL);
        req.content_origin = origin;
        let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.response.recoverability, Recoverability::Retrievable);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::BuildLogReduction]
        );
        assert_eq!(run.response.after_tokens, 184);
        assert_eq!(run.response.stash_keys.len(), 1);
        let payload = concrete
            .retrieve(&run.response.stash_keys[0])
            .unwrap()
            .unwrap();
        assert_eq!(
            payload,
            PNPM_INSTALL
                .lines()
                .skip(12)
                .take(7)
                .map(|line| format!("{line}\n"))
                .collect::<String>()
        );
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 1);
        assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 0);
        assert_eq!(concrete.len(), 1);
    }
}

#[test]
fn pnpm_dry_run_and_timeout_do_not_leave_persistent_omissions() {
    for dry_run in [true, false] {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut config = build_log_config();
        if dry_run {
            config.compression_enabled = false;
        } else {
            config.timeout = Duration::ZERO;
        }
        let run = PostToolPipeline::run(&request(PNPM_INSTALL), &config, Some(&store));
        assert_eq!(run.response.output, PNPM_INSTALL);
        assert_eq!(
            run.response.disposition,
            if dry_run {
                Disposition::DryRun
            } else {
                Disposition::Timeout
            }
        );
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(concrete.len(), 0);
        assert_eq!(
            concrete.stash_calls.load(Ordering::Relaxed),
            usize::from(!dry_run)
        );
        assert_eq!(
            concrete.delete_calls.load(Ordering::Relaxed),
            usize::from(!dry_run)
        );
        if dry_run {
            assert_eq!(run.response.after_tokens, 184);
        }
    }
}

#[test]
fn pnpm_partial_stash_failure_retains_layout_and_rolls_back_progress() {
    let concrete = Arc::new(CountingStore {
        fail_stashes_after: 1,
        ..CountingStore::default()
    });
    let store: Arc<dyn StashStore> = concrete.clone();
    let input = PNPM_INSTALL.repeat(2);
    let run = PostToolPipeline::run(&request(&input), &build_log_config(), Some(&store));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::BuildLogReduction]
    );
    assert_eq!(run.response.output.matches("Progress:").count(), 26);
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(run.stash_errors, Some(1));
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 2);
    assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.len(), 0);
}

#[test]
fn one_build_log_domain_reaches_one_final_commit() {
    for origin in [ContentOrigin::CommandOutput, ContentOrigin::FileRead] {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(&build_log());
        req.content_origin = origin;
        let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));

        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
        assert_eq!(run.operations, [AppliedOperation::BuildLogReduction]);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::BuildLogReduction]
        );
        assert_eq!(run.response.recoverability, Recoverability::Retrievable);
        assert_eq!(run.response.stash_keys.len(), 1);
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 1);
        assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 0);
        assert_eq!(concrete.len(), 1);
    }
}

#[test]
fn partial_build_log_stash_failure_deletes_orphaned_tentative_writes() {
    // The compressor's second stash write fails mid-run: it returns the
    // lossless original plus one tentative write, and the pipeline must
    // delete that orphaned row instead of leaving an unreachable entry.
    let concrete = Arc::new(CountingStore {
        fail_stashes_after: 1,
        ..CountingStore::default()
    });
    let store: Arc<dyn StashStore> = concrete.clone();
    let input = build_log_with_midway_diagnostic();

    let run = PostToolPipeline::run(&request(&input), &build_log_config(), Some(&store));

    assert_eq!(run.response.disposition, Disposition::NoSavings);
    assert_eq!(run.response.output, input);
    assert!(run.response.applied_operations.is_empty());
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(run.stash_errors, Some(1));
    assert_eq!(run.stash_writes, Some(0));
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 2);
    assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 1);
    assert_eq!(concrete.len(), 0);
}

#[test]
fn applied_build_log_with_duplicate_payloads_commits_one_row() {
    // Two omission blocks share one payload: the compressor creates then
    // refreshes one row, both markers carry its key, and commit reports
    // the key exactly once with a single surviving row.
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let input = build_log_with_duplicate_blocks();

    let run = PostToolPipeline::run(&request(&input), &build_log_config(), Some(&store));

    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.recoverability, Recoverability::Retrievable);
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::BuildLogReduction]
    );
    assert_eq!(run.response.stash_keys.len(), 1);
    assert_eq!(run.stash_writes, Some(1));
    assert_eq!(run.stash_errors, Some(0));
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 2);
    assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 0);
    assert_eq!(concrete.len(), 1);
}

#[test]
fn native_go_test_rows_reach_build_log_reduction() {
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&request(&go_test_log()), &build_log_config(), Some(&store));

    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
    assert_eq!(run.operations, [AppliedOperation::BuildLogReduction]);
    assert_eq!(run.response.recoverability, Recoverability::Retrievable);
    assert_eq!(run.response.stash_keys.len(), 1);
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 1);
}

#[test]
fn native_go_test_jsonl_reaches_lossless_build_log_reduction() {
    let package = "example.com/tokenless/evaluation/agents/diagnostic-output/ledger";
    let start = format!("{{\"Action\":\"start\",\"Package\":\"{package}\"}}\r\n");
    let passing = start
        + &format!("{{\"Action\":\"run\",\"Package\":\"{package}\"}}\r\n").repeat(25)
        + &format!("{{\"Action\":\"pass\",\"Package\":\"{package}\"}}\r\n");
    // Go 1.26.5 emits the assertion and continuation as ordinary output.
    let failing = include_str!("fixtures/go1_26_assertion_failure.jsonl");
    let build_output = concat!(
        r#"{"ImportPath":"example.com/test/build","Action":"build-output","Output":"config.go:4: invalid value\n"}"#,
        "\n",
        r#"{"ImportPath":"example.com/test/build","Action":"build-fail"}"#,
        "\n"
    );
    let config = build_log_config();
    for (failed, prefix, events) in [
        (false, "", passing.as_str()),
        (true, "", failing),
        (true, build_output, failing),
    ] {
        let input = prefix.to_owned() + events;
        let mut req = request(&input);
        req.command = Some("go test -json ./...".into());
        req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
        if failed {
            req.status = ToolResultStatus::Error;
            req.exit_code = Some(1);
        }
        let run = PostToolPipeline::run(&req, &config, None);
        assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.operations, [AppliedOperation::BuildLogReduction]);
        assert_eq!(run.response.recoverability, Recoverability::Lossless);
        assert!(run.response.stash_keys.is_empty());
        assert!(run.response.after_tokens < run.response.before_tokens);
        assert!(run.response.output.starts_with(prefix));
        if failed {
            let expected = failing.lines().filter(|line| {
                line.contains(r#""Action":"output""#) || line.contains(r#""Action":"fail""#)
            });
            let actual = run.response.output.lines().filter(|line| {
                line.contains(r#""Action":"output""#) || line.contains(r#""Action":"fail""#)
            });
            assert!(actual.eq(expected));
        }
        req.capabilities.replace_with_text = false;
        let unchanged = PostToolPipeline::run(&req, &config, None);
        assert_eq!(unchanged.response.output, input);
        assert!(unchanged.operations.is_empty());
    }
}

#[test]
fn native_go_jsonl_keeps_testmain_failure_output_without_final_lf() {
    let package = "example.com/tokenless/evaluation/agents/diagnostic-output/setup";
    let start = format!("{{\"Action\":\"start\",\"Package\":\"{package}\"}}\n");
    let output = format!(
        "{{\"Action\":\"output\",\"Package\":\"{package}\",\"Output\":\"setup failed\\n\"}}\n"
    );
    let fail = format!("{{\"Action\":\"fail\",\"Package\":\"{package}\"}}");
    let config = build_log_config();
    for ending in ["\n", ""] {
        let input = start.clone() + &output.repeat(20) + &fail + ending;
        let mut req = request(&input);
        req.command = Some("go test -json ./...".into());
        req.status = ToolResultStatus::Error;
        req.exit_code = Some(1);
        req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;

        let run = PostToolPipeline::run(&req, &config, None);
        assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
        assert_eq!(run.response.output, input);
        assert!(run.operations.is_empty());
    }
}

#[test]
fn native_go_jsonl_preserves_interleaved_terminal_text() {
    let package = "example.com/tokenless/evaluation/agents/diagnostic-output/ledger";
    let start = format!("{{\"Action\":\"start\",\"Package\":\"{package}\"}}\n");
    let event = format!("{{\"Action\":\"run\",\"Package\":\"{package}\"}}\n");
    let text = "\x1b[31mexternal diagnostic\x1b[0m\n";
    let input = start + &event.repeat(16) + text + &event.repeat(16);
    let mut req = request(&input);
    req.command = Some("go test -json ./...".into());
    req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let config = build_log_config();

    let run = PostToolPipeline::run(&req, &config, None);
    assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.operations, [AppliedOperation::BuildLogReduction]);
    assert_eq!(run.response.recoverability, Recoverability::Lossless);
    assert!(run.response.stash_keys.is_empty());
    assert!(
        run.response
            .output
            .split_inclusive('\n')
            .any(|line| line == text)
    );

    req.content = run.response.output;
    let repeated = PostToolPipeline::run(&req, &config, None);
    assert_eq!(repeated.response.output, req.content);
    assert!(repeated.operations.is_empty());
}

#[test]
fn native_go_jsonl_preserves_pnpm_examples_and_is_idempotent() {
    let package = "example.com/tokenless/evaluation/agents/diagnostic-output/ledger";
    let start = format!("{{\"Action\":\"start\",\"Package\":\"{package}\"}}\n");
    let rows = format!("{{\"Action\":\"run\",\"Package\":\"{package}\"}}\n").repeat(16);
    let pass = format!("{{\"Action\":\"pass\",\"Package\":\"{package}\"}}\n");
    let progress = concat!(
        "\x1b[32mProgress: resolved 1, reused 0, downloaded 1, added 0\x1b[0m\n",
        "Progress: resolved 2, reused 0, downloaded 2, added 0\n",
        "Progress: resolved 3, reused 0, downloaded 3, added 1\n",
        "Packages: +3\n",
    );
    let fenced = format!("~~~text\n{progress}~~~\n");
    let colored_start = format!("\x1b[32m{}\x1b[0m\n", start.trim_end_matches('\n'));
    let config = build_log_config();
    for (label, bom, first_event, example) in [
        ("unfenced", "", start.as_str(), progress),
        ("fenced", "", start.as_str(), fenced.as_str()),
        ("leading BOM", "\u{feff}", start.as_str(), fenced.as_str()),
        ("SGR", "", colored_start.as_str(), fenced.as_str()),
    ] {
        let input = format!("{bom}{first_event}{rows}{example}{rows}{pass}");
        let mut req = request(&input);
        req.command = Some("go test -json ./...".into());
        req.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;

        let run = PostToolPipeline::run(&req, &config, None);
        assert_eq!(
            run.response.content_type,
            Some(ContentType::BuildLog),
            "{label}"
        );
        assert_eq!(
            run.operations,
            [AppliedOperation::BuildLogReduction],
            "{label}"
        );
        assert_eq!(
            run.response.recoverability,
            Recoverability::Lossless,
            "{label}"
        );
        assert!(run.response.output.contains(example), "{label}");
        assert!(run.response.output.starts_with(bom), "{label}");
        if !bom.is_empty() || first_event == colored_start {
            assert!(run.response.output.contains(first_event), "{label}");
        }
        assert!(run.response.stash_keys.is_empty(), "{label}");

        req.capabilities.replace_with_text = false;
        let unchanged = PostToolPipeline::run(&req, &config, None);
        assert_eq!(
            unchanged.response.disposition,
            Disposition::Passthrough,
            "{label}"
        );
        assert_eq!(unchanged.response.output, input, "{label}");
        assert!(unchanged.response.applied_operations.is_empty(), "{label}");
        assert!(unchanged.response.stash_keys.is_empty(), "{label}");

        req.capabilities.replace_with_text = true;
        req.content = run.response.output;
        let repeated = PostToolPipeline::run(&req, &config, None);
        assert_eq!(repeated.response.output, req.content, "{label}");
        assert!(repeated.operations.is_empty(), "{label}");
    }
}

#[test]
fn build_log_dry_run_uses_only_the_temporary_store() {
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut config = build_log_config();
    config.compression_enabled = false;
    let input = build_log();

    let run = PostToolPipeline::run(&request(&input), &config, Some(&store));

    assert_eq!(run.response.disposition, Disposition::DryRun);
    assert_eq!(run.response.output, input);
    assert_eq!(run.operations, [AppliedOperation::BuildLogReduction]);
    assert!(run.response.after_tokens < run.response.before_tokens);
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    assert_eq!(concrete.delete_calls.load(Ordering::Relaxed), 0);
}

#[test]
fn build_log_from_non_command_origin_passes_through() {
    let mut request = request(&build_log());
    request.content_origin = ContentOrigin::ApiResponse;
    let run = PostToolPipeline::run(&request, &build_log_config(), None);
    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
    assert!(run.operations.is_empty());
}

#[test]
fn ninja_verbose_build_log_ending_in_warning_flag_reaches_build_log_compression() {
    let mut input = (1..=10)
        .map(|i| {
            format!(
                "[{i}/10] /usr/bin/cc -O3 -Wall -DCOMMON -I/work/include -MD -MT obj/u_{i:02}.c.o -MF obj/u_{i:02}.c.o.d -o obj/u_{i:02}.c.o -c /work/src/u_{i:02}.c\n"
            )
        })
        .collect::<String>();
    let warning = "/work/src/u_10.c:12:5: warning: unused variable 'x' [-Wunused-variable]\n";
    input.push_str(warning);

    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&request(&input), &build_log_config(), Some(&store));

    assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.operations, [AppliedOperation::BuildLogReduction]);
    assert!(run.response.output.contains(warning));
    assert!(run.response.after_tokens < run.response.before_tokens);
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
}

#[test]
fn empty_first_json_lines_passthrough_with_mixed_enabled_and_padded_json_stay_json() {
    let mut mixed_cfg = build_log_config();
    mixed_cfg.mixed_content_enabled = true;
    mixed_cfg.allow_toon = true;
    mixed_cfg.min_toon_chars = 0;

    let array_jsonl = format!("[]\n{}\n", record_array(40));
    let object_jsonl = format!("{{}}\n{{\"items\": {}}}\n", record_array(40));
    let partial_kw_jsonl = format!(
        "[1{}]\ntrue\n[]\n",
        " ".repeat(crate::post_tool::content::MAX_SCAN_BYTES - 5)
    );
    let partial_exp_jsonl = format!(
        "[1{}]\n1e+5\n[]\n",
        " ".repeat(crate::post_tool::content::MAX_SCAN_BYTES - 7)
    );
    for input in [
        &array_jsonl,
        &object_jsonl,
        &partial_kw_jsonl,
        &partial_exp_jsonl,
    ] {
        let run = PostToolPipeline::run(&request(input), &mixed_cfg, None);
        assert_eq!(run.response.content_type, Some(ContentType::Json));
        assert_eq!(run.response.disposition, Disposition::Passthrough);
        assert_eq!(&run.response.output, input);
        assert!(run.response.applied_operations.is_empty());
        assert!(run.response.stash_keys.is_empty());
    }

    let padded = format!(
        "{{{}\"k\": 1}}",
        " ".repeat(crate::post_tool::content::MAX_SCAN_BYTES)
    );
    let padded_cfg = config(Duration::from_secs(1), 2);
    let run = PostToolPipeline::run(&request(&padded), &padded_cfg, None);
    assert_eq!(run.response.content_type, Some(ContentType::Json));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.output, "{\"k\":1}");
}

#[test]
fn quoted_json_scalar_passes_through() {
    let input = serde_json::to_string(&"x".repeat(5_000)).unwrap();
    let mut config = config(Duration::from_secs(1), 2);
    config.force_json = false;

    let run = PostToolPipeline::run(&request(&input), &config, None);

    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.output, input);
    assert!(run.operations.is_empty());
}

#[test]
fn oversized_passthrough_identifies_the_byte_estimator() {
    let input = "界".repeat(4);
    let mut config = config(Duration::from_secs(1), 2);
    config.max_input_bytes = input.len() - 1;

    let run = PostToolPipeline::run(&request(&input), &config, None);

    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.before_tokens, 3);
    assert_eq!(run.response.after_tokens, 3);
    assert_ne!(run.response.before_tokens, estimate_tokens(&input) as u64);
    assert_eq!(run.response.tokenizer_id, BYTE_ESTIMATOR_ID);
}

#[test]
fn error_ci_gate_and_level_e1_pass_through() {
    let input = build_log_with_midway_diagnostic();
    for recovery in [
        tokenless_protocol::RecoveryMethod::None,
        tokenless_protocol::RecoveryMethod::Shell,
    ] {
        let mut gate_req = request(&input);
        gate_req.status = ToolResultStatus::Error;
        gate_req.exit_code = None;
        gate_req.capabilities.recovery = recovery;
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let gated = PostToolPipeline::run(&gate_req, &build_log_config(), Some(&store));
        assert_eq!(gated.response.disposition, Disposition::Passthrough);
        assert_eq!(gated.response.output, input);
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }

    for exit_code in [126, 127, 137] {
        let mut req = request(&input);
        req.status = ToolResultStatus::Error;
        req.exit_code = Some(exit_code);
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
        assert_eq!(
            run.response.disposition,
            Disposition::Passthrough,
            "exit_code={exit_code}"
        );
        assert_eq!(concrete.stash_calls.load(Ordering::Relaxed), 0);
    }

    let mut custom_floor = build_log_config();
    custom_floor.error_min_input_chars = input.chars().count() + 1;
    let mut floored_req = request(&input);
    floored_req.status = ToolResultStatus::Error;
    floored_req.exit_code = Some(1);
    let floored_run = PostToolPipeline::run(&floored_req, &custom_floor, None);
    assert_eq!(floored_run.response.disposition, Disposition::Passthrough);
    assert_eq!(floored_run.response.output, input);

    let short_error =
        "error[E0308]: mismatched types\n  --> src/main.rs:3:4\ntest result: FAILED.\n";
    let mut short_req = request(short_error);
    short_req.status = ToolResultStatus::Error;
    short_req.exit_code = Some(101);
    let short_run = PostToolPipeline::run(&short_req, &build_log_config(), None);
    assert_eq!(short_run.response.disposition, Disposition::Passthrough);
    assert_eq!(short_run.response.output, short_error);
}

#[test]
fn level_e2_failing_cargo_pytest_and_jest_save_at_least_fifty_five_percent_and_preserve_facts() {
    let mut cargo_fail = String::from("$ cargo test\n");
    for i in 0..40 {
        cargo_fail.push_str(&format!(
            "   Compiling worker-crate-{i:02} v0.1.{i} (/workspace/packages/worker-crate-{i:02}) with extended telemetry output\n"
        ));
    }
    for i in 0..45 {
        cargo_fail.push_str(&format!(
            "test module_{i:02}::validates_extended_protocol_invariant_case_{i:02} ... ok\n"
        ));
    }
    cargo_fail.push_str(
        "test parser::rejects_invalid_token ... FAILED\n\
         failures:\n\
         ---- parser::rejects_invalid_token stdout ----\n\
         thread 'parser::rejects_invalid_token' panicked at src/parser.rs:88:13:\n\
         assertion `left == right` failed\n\
         error[E0308]: mismatched types\n\
         --> src/parser.rs:88:13\n\
         test result: FAILED. 45 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\n",
    );

    let mut pytest_fail = String::from(
        "$ pytest\n============================= test session starts ==============================\n",
    );
    for i in 0..50 {
        pytest_fail.push_str(&format!(
            "tests/suite_{i:02}/test_pipeline_contract_{i:02}.py::test_validates_stream_record PASSED [ {:>2}%]\n",
            (i * 2).min(99)
        ));
    }
    pytest_fail.push_str(
        "tests/suite_99/test_error_mode.py::test_keeps_failure FAILED [100%]\n\
         =================================== FAILURES ===================================\n\
         _____________________________ test_keeps_failure _______________________________\n\
         File \"tests/suite_99/test_error_mode.py\", line 42, in test_keeps_failure\n\
         E   AssertionError: expected compressed log to keep diagnostics\n\
         =========================== short test summary info ============================\n\
         FAILED tests/suite_99/test_error_mode.py::test_keeps_failure - AssertionError\n\
         ====== 1 failed, 50 passed in 0.84s ======\n",
    );

    let mut jest_fail = String::from("$ jest\n");
    for i in 0..45 {
        jest_fail.push_str(&format!(
            "PASS src/components/widget_{i:02}/render_and_validate_state.test.ts\n"
        ));
    }
    jest_fail.push_str(
        "FAIL src/components/critical/auth.test.ts\n\
         ● auth guard › rejects expired token\n\
           Expected: 401\n\
           Received: 200\n\
             at Object.<anonymous> (src/components/critical/auth.test.ts:19:5)\n\
         Test Suites: 1 failed, 45 passed, 46 total\n\
         Tests:       1 failed, 91 passed, 92 total\n",
    );

    for (name, input, exit_code, required) in [
        (
            "cargo_fail",
            cargo_fail,
            101,
            vec![
                "parser::rejects_invalid_token",
                "error[E0308]",
                "src/parser.rs:88",
                "test result: FAILED. 45 passed; 1 failed",
            ],
        ),
        (
            "pytest_fail",
            pytest_fail,
            1,
            vec![
                "tests/suite_99/test_error_mode.py::test_keeps_failure",
                "AssertionError",
                "File \"tests/suite_99/test_error_mode.py\", line 42",
                "====== 1 failed, 50 passed in 0.84s ======",
            ],
        ),
        (
            "jest_fail",
            jest_fail,
            1,
            vec![
                "auth guard › rejects expired token",
                "src/components/critical/auth.test.ts:19",
                "Test Suites: 1 failed, 45 passed, 46 total",
                "Tests:       1 failed, 91 passed, 92 total",
            ],
        ),
    ] {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(&input);
        req.status = ToolResultStatus::Error;
        req.exit_code = Some(exit_code);
        let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
        assert_eq!(run.response.disposition, Disposition::Applied, "{name}");
        assert_eq!(
            run.response.content_type,
            Some(ContentType::BuildLog),
            "{name}"
        );
        let savings_pct = (run.response.before_tokens - run.response.after_tokens) * 100
            / run.response.before_tokens;
        assert!(
            savings_pct >= 55,
            "{name}: expected >= 55% savings, got {savings_pct}% ({} -> {})",
            run.response.before_tokens,
            run.response.after_tokens
        );
        assert!(!run.response.stash_keys.is_empty(), "{name}");
        for marker in required {
            assert!(
                run.response.output.contains(marker),
                "{name}: missing marker `{marker}` in:\n{}",
                run.response.output
            );
        }
    }
}

#[test]
fn error_fact_guard_rolls_back_stash_when_truncation_drops_diagnostic_code() {
    let input = serde_json::to_string(&serde_json::json!([
        {"msg": format!("padding-0-{}", "x".repeat(200))},
        {"msg": format!("padding-1-{}", "x".repeat(200))},
        {"msg": format!("error[E0308] dropped tail-{}", "x".repeat(200))}
    ]))
    .unwrap();
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut cfg = config(Duration::from_secs(1), 1);
    cfg.min_input_chars = 0;
    let mut req = request(&input);
    req.status = ToolResultStatus::Error;
    req.exit_code = Some(1);
    let run = PostToolPipeline::run(&req, &cfg, Some(&store));
    assert_eq!(run.response.disposition, Disposition::NoSavings);
    assert_eq!(
        run.fact_guard_violation,
        Some(super::super::FactViolation::DiagnosticCode)
    );
    assert_eq!(run.response.output, input);
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(concrete.len(), 0);
    assert_eq!(
        concrete.stash_calls.load(Ordering::Relaxed),
        concrete.delete_calls.load(Ordering::Relaxed)
    );
}

#[test]
fn error_fact_guard_preserves_diagnostics_in_wrapped_json() {
    let padding = "x".repeat(70_000);
    let diagnostic = "ValueError: missing input";
    let tail = serde_json::json!({"log": format!("{padding}\n{diagnostic}")}).to_string();
    let separate = serde_json::json!({"log": padding, "error": diagnostic}).to_string();
    let mut cfg = config(Duration::from_secs(1), 100);
    cfg.force_json = false;
    cfg.json.truncate_strings_at = 65_536;
    for (case, input, should_apply) in [
        ("wrapped tail", serde_json::to_string(&tail).unwrap(), false),
        ("plain tail", tail, false),
        (
            "wrapped separate diagnostic",
            serde_json::to_string(&separate).unwrap(),
            true,
        ),
    ] {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(&input);
        req.command = Some("python run.py".into());
        req.capabilities.replace_with_text = false;
        req.status = ToolResultStatus::Error;
        req.exit_code = Some(1);
        let run = PostToolPipeline::run(&req, &cfg, Some(&store));
        assert!(concrete.stash_calls.load(Ordering::Relaxed) > 0, "{case}");
        if should_apply {
            assert_eq!(run.response.disposition, Disposition::Applied, "{case}");
            assert!(run.response.output.contains(diagnostic), "{case}");
            assert_eq!(run.fact_guard_violation, None, "{case}");
        } else {
            assert_eq!(run.response.disposition, Disposition::NoSavings, "{case}");
            assert_eq!(
                run.fact_guard_violation,
                Some(super::super::FactViolation::DiagnosticSignal),
                "{case}"
            );
            assert_eq!(run.response.output, input, "{case}");
            assert!(run.response.stash_keys.is_empty(), "{case}");
            assert_eq!(concrete.len(), 0, "{case}");
        }
    }
}

#[test]
fn error_fact_guard_blocks_json_record_reduction_when_failing_test_or_assertion_drops() {
    let mut records = (0..182)
        .map(|i| {
            serde_json::json!({
                "id": i,
                "status": "ok",
                "msg": format!("routine step {i:03} completed cleanly")
            })
        })
        .collect::<Vec<_>>();
    let test_fact = "test api::rejects_bad_input ... FAILED";
    let assertion_fact = "AssertionError: expected 400, received 200 for malformed request";
    records[90] = serde_json::json!({"id": 90, "status": "ok", "msg": test_fact});
    records[91] = serde_json::json!({"id": 91, "status": "ok", "msg": assertion_fact});
    let input = serde_json::to_string(&records).unwrap();

    // Even when TOON is enabled (and selected for large arrays), facts never disappear.
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut cfg = build_log_config();
    cfg.allow_toon = true;
    cfg.min_toon_chars = 0;
    let mut req = request(&input);
    req.status = ToolResultStatus::Error;
    req.exit_code = Some(1);
    let toon_run = PostToolPipeline::run(&req, &cfg, Some(&store));
    if toon_run.response.disposition == Disposition::Applied {
        assert!(toon_run.response.output.contains(test_fact));
        assert!(toon_run.response.output.contains(assertion_fact));
    } else {
        assert_eq!(toon_run.response.disposition, Disposition::NoSavings);
        assert!(toon_run.fact_guard_violation.is_some());
        assert_eq!(toon_run.response.output, input);
        assert_eq!(concrete.len(), 0);
    }

    // Without TOON, compact JSON offers zero savings so RecordReduction attempts to sample
    // the array; missing either middle diagnostic triggers fail-safe stash rollback.
    let concrete_no_toon = Arc::new(CountingStore::default());
    let store_no_toon: Arc<dyn StashStore> = concrete_no_toon.clone();
    cfg.allow_toon = false;
    let run = PostToolPipeline::run(&req, &cfg, Some(&store_no_toon));
    assert_eq!(run.response.disposition, Disposition::NoSavings);
    assert!(matches!(
        run.fact_guard_violation,
        Some(
            super::super::FactViolation::FailingTest
                | super::super::FactViolation::DiagnosticSignal
        )
    ));
    assert_eq!(run.response.output, input);
    assert!(run.response.stash_keys.is_empty());
    assert_eq!(concrete_no_toon.len(), 0);
    assert_eq!(
        concrete_no_toon.stash_calls.load(Ordering::Relaxed),
        concrete_no_toon.delete_calls.load(Ordering::Relaxed)
    );
}

#[test]
fn error_fact_guard_keeps_a_bom_prefixed_summary_in_a_json_record() {
    let mut records = (0..182)
        .map(|i| serde_json::json!({"id": i, "msg": format!("routine step {i:03} completed cleanly")}))
        .collect::<Vec<_>>();
    records[90]["msg"] = serde_json::json!("\u{feff}test result: FAILED. 0 passed; 1 failed");
    let input = serde_json::to_string(&records).unwrap();
    let mut req = request(&input);
    req.status = ToolResultStatus::Error;
    req.exit_code = Some(1);
    req.capabilities.replace_with_text = false;
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();

    let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
    assert_eq!(
        run.fact_guard_violation,
        Some(super::super::FactViolation::SummaryLine)
    );
    assert_eq!(run.response.output, input);
    assert!(run.response.stash_keys.is_empty());
    assert!(concrete.stash_calls.load(Ordering::Relaxed) > 0);
    assert_eq!(concrete.len(), 0);
}

#[test]
fn error_fact_guard_strips_sgr_inside_json_leaves_before_record_reduction() {
    let mut records = (0..180)
        .map(|i| {
            serde_json::json!({
                "id": i,
                "status": "ok",
                "msg": format!("routine step {i:03} completed cleanly")
            })
        })
        .collect::<Vec<_>>();
    let plain_err = "RuntimeError: failed to load configuration";
    records[90] = serde_json::json!({
        "id": 90,
        "status": "ok",
        "msg": format!("\u{1b}[31m{plain_err}\u{1b}[0m")
    });
    let input = serde_json::to_string(&records).unwrap();

    for allow_toon in [true, false] {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut cfg = build_log_config();
        cfg.allow_toon = allow_toon;
        cfg.min_toon_chars = 0;
        let mut req = request(&input);
        req.status = ToolResultStatus::Error;
        req.exit_code = Some(1);
        let run = PostToolPipeline::run(&req, &cfg, Some(&store));
        if run.response.disposition == Disposition::Applied {
            assert!(
                run.response.output.contains(plain_err),
                "allow_toon={allow_toon}: missing `{plain_err}`"
            );
        } else {
            assert_eq!(run.response.disposition, Disposition::NoSavings);
            assert_eq!(
                run.fact_guard_violation,
                Some(super::super::FactViolation::DiagnosticSignal)
            );
            assert_eq!(run.response.output, input);
            assert_eq!(concrete.len(), 0);
            assert_eq!(
                concrete.stash_calls.load(Ordering::Relaxed),
                concrete.delete_calls.load(Ordering::Relaxed)
            );
        }
    }
}

#[test]
fn triple_arbitration_rejects_utf8_byte_expansion_even_when_chars_and_tokens_drop() {
    let original = "abcd".repeat(4); // 16 ASCII bytes, 16 chars
    let candidate = "界".repeat(10); // 30 UTF-8 bytes, 10 chars, fewer chars/tokens
    let verdict = super::super::arbitration::decide(&super::super::arbitration::ArbitrationInput {
        original: &original,
        candidate: &candidate,
        has_operations: true,
        min_token_savings: 1,
        recoverability: tokenless_compressors::Recoverability::Lossless,
        require_reversibility: false,
        dry_run: false,
        timed_out: false,
    });
    assert_eq!(
        verdict,
        super::super::arbitration::Verdict::Reject(Disposition::NoSavings)
    );
}

fn vitest_passing_fixture() -> String {
    let mut out = String::from(" RUN  v3.2.4 /workspace/app\n\n");
    for idx in 1..=45 {
        out.push_str(&format!(
            " ✓ packages/app/src/feature_{idx:02}.test.ts ({} tests) {}ms\n",
            4 + (idx % 10),
            12 + (idx % 75)
        ));
    }
    out.push_str(
        "\n Test Files  45 passed (45)\n\
              Tests  360 passed (360)\n\
           Start at  10:14:22\n\
           Duration  2.14s (transform 280ms, setup 0ms, collect 980ms, tests 760ms, environment 0ms, prepare 340ms)\n",
    );
    out
}

fn vitest_mixed_failure_fixture() -> String {
    let mut out = String::from(concat!(
        "$ pnpm test\n",
        "> app@1.0.0 test /workspace/app\n",
        "> vitest run\n",
        "\n",
        " RUN  v3.2.4 /workspace/app\n\n",
    ));
    for idx in 1..=20 {
        out.push_str(&format!(
            " ✓ packages/app/src/feature_{idx:02}.test.ts (8 tests) {}ms\n",
            10 + idx
        ));
    }
    out.push_str(concat!(
        "stderr | src/auth/session.test.ts > session > rejects expired token\n",
        "Warning: token clock skew exceeded tolerance (42ms)\n",
        "\n",
        " ❯ src/auth/session.test.ts (5 tests | 1 failed) 34ms\n",
        "   ✓ session > accepts valid token 4ms\n",
        "   × session > rejects expired token 18ms\n",
        "     → expected 200 to be 401 // Object.is equality\n",
    ));
    for idx in 21..=40 {
        out.push_str(&format!(
            " ✓ packages/app/src/feature_{idx:02}.test.ts (8 tests) {}ms\n",
            10 + idx
        ));
    }
    out.push_str(concat!(
        "\n⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯\n",
        "\n",
        " FAIL  src/auth/session.test.ts > session > rejects expired token\n",
        "AssertionError: expected 200 to be 401 // Object.is equality\n",
        "\n",
        "- Expected\n",
        "+ Received\n",
        "\n",
        "- 401\n",
        "+ 200\n",
        "\n",
        " ❯ src/auth/session.test.ts:42:21\n",
        "     41|   expect(res.status).toBe(401)\n",
        "     42|                     ^\n",
        "    at verifyToken (src/auth/verify.ts:18:11)\n",
        "\n",
        "⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯[1/1]⎯\n",
        "\n",
        " Test Files  1 failed | 40 passed (41)\n",
        "      Tests  1 failed | 324 passed (325)\n",
        "   Start at  10:14:22\n",
        "   Duration  2.41s (transform 310ms, setup 0ms, collect 1.12s, tests 845ms, environment 0ms, prepare 420ms)\n",
    ));
    out
}

#[test]
fn vitest_post_tool_compacts_passing_run_and_recovers_from_stash() {
    let input = vitest_passing_fixture();
    for origin in [ContentOrigin::CommandOutput, ContentOrigin::FileRead] {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(&input);
        req.content_origin = origin;
        req.command = Some("pnpm test".to_owned());
        let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
        assert_eq!(run.response.disposition, Disposition::Applied);
        assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
        assert_eq!(run.response.recoverability, Recoverability::Retrievable);
        assert_eq!(
            run.response.applied_operations,
            [AppliedOperation::BuildLogReduction]
        );
        assert!(run.response.after_tokens * 2 < run.response.before_tokens);
        assert_eq!(run.response.stash_keys.len(), 1);
        assert!(
            run.response
                .output
                .contains("41 passing test lines omitted.")
        );
        assert!(run.response.output.contains("Test Files  45 passed (45)"));
        let stashed = concrete
            .retrieve(&run.response.stash_keys[0])
            .unwrap()
            .unwrap();
        assert_eq!(stashed.lines().count(), 41);
        assert_eq!(concrete.len(), 1);
    }
}

#[test]
fn vitest_post_tool_failure_passes_fact_guard_and_retains_all_diagnostics() {
    let input = vitest_mixed_failure_fixture();
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut req = request(&input);
    req.status = ToolResultStatus::Error;
    req.exit_code = Some(1);
    req.command = Some("pnpm test".to_owned());

    let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::BuildLog));
    assert_eq!(run.response.recoverability, Recoverability::Retrievable);
    assert_eq!(run.fact_guard_violation, None);
    assert!(run.response.after_tokens < run.response.before_tokens);
    assert_eq!(run.response.stash_keys.len(), 2);
    for required in [
        "stderr | src/auth/session.test.ts > session > rejects expired token",
        "Warning: token clock skew exceeded tolerance (42ms)",
        "❯ src/auth/session.test.ts (5 tests | 1 failed) 34ms",
        "× session > rejects expired token 18ms",
        "FAIL  src/auth/session.test.ts > session > rejects expired token",
        "AssertionError: expected 200 to be 401 // Object.is equality",
        "- Expected",
        "+ Received",
        "❯ src/auth/session.test.ts:42:21",
        "at verifyToken (src/auth/verify.ts:18:11)",
        "Test Files  1 failed | 40 passed (41)",
        "Duration  2.41s",
    ] {
        assert!(
            run.response.output.contains(required),
            "PostTool Vitest error output dropped diagnostic: {required}"
        );
    }

    // Without recovery or on hard execution exit (127), PostTool passes through unchanged.
    let mut no_rec = request(&input);
    no_rec.capabilities.recovery = tokenless_protocol::RecoveryMethod::None;
    let no_rec_run = PostToolPipeline::run(&no_rec, &build_log_config(), Some(&store));
    assert_eq!(no_rec_run.response.output, input);
    assert!(no_rec_run.response.stash_keys.is_empty());

    let mut hard_err = request(&input);
    hard_err.status = ToolResultStatus::Error;
    hard_err.exit_code = Some(127);
    let hard_run = PostToolPipeline::run(&hard_err, &build_log_config(), Some(&store));
    assert_eq!(hard_run.response.output, input);
    assert!(hard_run.response.stash_keys.is_empty());
}

#[test]
fn vitest_post_tool_preserves_multiline_stderr_with_blank_lines() {
    let mut stderr_block = String::from(concat!(
        "stderr | multiline.test.js > prints a test report before a failing assertion\n",
        "Nested test report:\n",
        "\n",
    ));
    for idx in 0..12 {
        stderr_block.push_str(&format!(
            " ✓ reports/child_{idx:02}.test.ts (4 tests) 12ms\n"
        ));
    }
    let failure_tail = concat!(
        "\n",
        " ❯ multiline.test.js (1 test | 1 failed) 18ms\n",
        "   × prints a test report before a failing assertion 14ms\n",
        "     → expected 1 to be 2 // Object.is equality\n",
        "\n",
        "⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯\n\n",
        " FAIL  multiline.test.js > prints a test report before a failing assertion\n",
        "AssertionError: expected 1 to be 2 // Object.is equality\n",
        "- Expected\n",
        "+ Received\n",
        "- 2\n",
        "+ 1\n",
        " ❯ multiline.test.js:6:13\n",
        "⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯[1/1]⎯\n\n",
        " Test Files  1 failed (1)\n",
        "      Tests  1 failed (1)\n",
        "   Start at  10:14:22\n",
        "   Duration  210ms\n",
    );
    let standalone = format!(" RUN  v3.2.7 /workspace/repro\n\n{stderr_block}{failure_tail}");

    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut req = request(&standalone);
    req.status = ToolResultStatus::Error;
    req.exit_code = Some(1);
    req.command = Some("vitest run".to_owned());

    let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
    assert_eq!(run.response.output, standalone);
    assert!(run.response.stash_keys.is_empty());
    for idx in 0..12 {
        assert!(
            run.response
                .output
                .contains(&format!(" ✓ reports/child_{idx:02}.test.ts (4 tests) 12ms"))
        );
    }
    assert!(!run.response.output.contains("passing test lines omitted."));

    // Even when surrounding passing files DO compact under DiagnosticFailure,
    // all 12 multiline stderr rows after the internal blank line stay verbatim.
    let mut mixed = String::from(" RUN  v3.2.7 /workspace/repro\n\n");
    for idx in 1..=12 {
        mixed.push_str(&format!(
            " ✓ packages/app/src/pre_{idx:02}.test.ts (8 tests) 12ms\n"
        ));
    }
    mixed.push_str(&stderr_block);
    mixed.push_str(
        "\n ❯ multiline.test.js (1 test | 1 failed) 18ms\n\
           × prints a test report before a failing assertion 14ms\n\
             → expected 1 to be 2 // Object.is equality\n",
    );
    for idx in 1..=12 {
        mixed.push_str(&format!(
            " ✓ packages/app/src/post_{idx:02}.test.ts (8 tests) 12ms\n"
        ));
    }
    mixed.push_str(
        "\n⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯\n\n\
         FAIL  multiline.test.js > prints a test report before a failing assertion\n\
         AssertionError: expected 1 to be 2 // Object.is equality\n\
         ⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯[1/1]⎯\n\n\
         Test Files  1 failed | 24 passed (25)\n\
              Tests  1 failed | 192 passed (193)\n",
    );

    let concrete2 = Arc::new(CountingStore::default());
    let store2: Arc<dyn StashStore> = concrete2.clone();
    let mut req2 = request(&mixed);
    req2.status = ToolResultStatus::Error;
    req2.exit_code = Some(1);
    req2.command = Some("vitest run".to_owned());

    let run2 = PostToolPipeline::run(&req2, &build_log_config(), Some(&store2));
    assert_eq!(run2.response.disposition, Disposition::Applied);
    assert_eq!(run2.fact_guard_violation, None);
    let stderr_start = run2
        .response
        .output
        .find("stderr | multiline.test.js")
        .unwrap();
    let failed_row = run2.response.output.find(" ❯ multiline.test.js").unwrap();
    assert!(
        !run2.response.output[stderr_start..failed_row].contains("passing test lines omitted.")
    );
    for idx in 0..12 {
        assert!(
            run2.response
                .output
                .contains(&format!(" ✓ reports/child_{idx:02}.test.ts (4 tests) 12ms"))
        );
    }
}

#[test]
fn vitest_post_tool_passes_through_fenced_failing_vitest_tree() {
    let mut input = String::from(concat!(
        "# Captured Vitest example\n",
        "```text\n",
        " RUN  v3.2.7 /workspace/repro\n\n",
        " ❯ tree.test.js (13 tests | 1 failed) 18ms\n",
    ));
    for idx in 0..12 {
        input.push_str(&format!(
            "   ✓ ordinary passing test case {idx} with descriptive title 1ms\n"
        ));
    }
    input.push_str(concat!(
        "   × failing case 4ms\n",
        "     → expected true to be false\n\n",
        "⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯\n\n",
        " FAIL  tree.test.js > failing case\n",
        "AssertionError: expected true to be false\n",
        " ❯ tree.test.js:5:37\n\n",
        "⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯[1/1]⎯\n\n",
        " Test Files  1 failed (1)\n",
        "      Tests  1 failed | 12 passed (13)\n",
        "   Duration  140ms\n",
        "```\n",
    ));

    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut req = request(&input);
    req.content_origin = ContentOrigin::FileRead;
    req.status = ToolResultStatus::Success;

    let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
    assert_eq!(run.response.disposition, Disposition::Passthrough);
    assert_eq!(run.response.output, input);
    assert!(run.response.stash_keys.is_empty());
}

#[test]
fn vitest_post_tool_preserves_spaced_path_and_spaced_project_failing_trees() {
    let build_capture = |header: &str| {
        let mut out = format!(" RUN  v3.2.7 /workspace/repro\n\n{header}\n");
        for idx in 1..=14 {
            out.push_str(&format!("   ✓ suite > passing case {idx} 1ms\n"));
        }
        out.push_str(concat!(
            "   × suite > the failing case 5ms\n",
            "     → expected 1 to be 2 // Object.is equality\n\n",
            "⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯\n\n",
            " FAIL  failing case\n",
            "AssertionError: expected 1 to be 2 // Object.is equality\n",
            "- Expected\n",
            "+ Received\n",
            "- 2\n",
            "+ 1\n",
            "⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯[1/1]⎯\n\n",
            " Test Files  1 failed (1)\n",
            "      Tests  1 failed | 14 passed (15)\n",
            "   Start at  10:14:22\n",
            "   Duration  140ms\n",
        ));
        out
    };

    let spaced_path =
        build_capture(" ❯ space dir/nested/spaced.test.js (15 tests | 1 failed) 12ms");
    let spaced_project =
        build_capture(" ❯ |unit tests| proj/tagged.test.js (15 tests | 1 failed) 14ms");

    for capture in [&spaced_path, &spaced_project] {
        let concrete = Arc::new(CountingStore::default());
        let store: Arc<dyn StashStore> = concrete.clone();
        let mut req = request(capture);
        req.status = ToolResultStatus::Error;
        req.exit_code = Some(1);
        req.command = Some("vitest run".to_owned());

        let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
        assert_eq!(run.response.disposition, Disposition::NoSavings);
        assert_eq!(run.response.output, *capture);
        assert!(run.response.stash_keys.is_empty());
        assert_eq!(run.fact_guard_violation, None);
    }

    // With surrounding passing runs that DO compact, every nested row of both
    // spaced failing file trees remains verbatim and passes FactInvariantGuard.
    let mut mixed = String::from(" RUN  v3.2.7 /workspace/repro\n\n");
    for idx in 1..=12 {
        mixed.push_str(&format!(
            " ✓ space dir/nested/pre_{idx:02}.test.js (4 tests) 8ms\n"
        ));
    }
    mixed.push_str(" ❯ space dir/nested/spaced.test.js (15 tests | 1 failed) 12ms\n");
    for idx in 1..=14 {
        mixed.push_str(&format!("   ✓ spaced suite > passing case {idx} 1ms\n"));
    }
    mixed.push_str(concat!(
        "   × spaced suite > the failing case 5ms\n",
        "     → expected 1 to be 2 // Object.is equality\n",
    ));
    for idx in 1..=12 {
        mixed.push_str(&format!(
            " ✓ |unit tests| proj/post_{idx:02}.test.js (4 tests) 9ms\n"
        ));
    }
    mixed.push_str(" ❯ |unit tests| proj/tagged.test.js (15 tests | 1 failed) 14ms\n");
    for idx in 1..=14 {
        mixed.push_str(&format!("   ✓ tagged suite > passing case {idx} 1ms\n"));
    }
    mixed.push_str(concat!(
        "   × tagged suite > the failing case 5ms\n",
        "     → expected 1 to be 2 // Object.is equality\n\n",
        "⎯⎯⎯⎯⎯⎯⎯ Failed Tests 2 ⎯⎯⎯⎯⎯⎯⎯\n",
        " Test Files  2 failed | 24 passed (26)\n",
        "      Tests  2 failed | 124 passed (126)\n",
    ));

    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let mut req = request(&mixed);
    req.status = ToolResultStatus::Error;
    req.exit_code = Some(1);
    req.command = Some("vitest run".to_owned());

    let run = PostToolPipeline::run(&req, &build_log_config(), Some(&store));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.fact_guard_violation, None);
    assert_eq!(run.response.stash_keys.len(), 2);
    for idx in 1..=14 {
        assert!(
            run.response
                .output
                .contains(&format!("   ✓ spaced suite > passing case {idx} 1ms"))
        );
        assert!(
            run.response
                .output
                .contains(&format!("   ✓ tagged suite > passing case {idx} 1ms"))
        );
    }
    assert!(
        run.response
            .output
            .contains("   × spaced suite > the failing case 5ms")
    );
    assert!(
        run.response
            .output
            .contains("   × tagged suite > the failing case 5ms")
    );
}

fn diff_folding_fixtures() -> (String, String, String) {
    let mut code = String::from(
        "diff --git a/src/lib.rs b/src/lib.rs\n\
         index 1234567..89abcde 100644\n\
         --- a/src/lib.rs\n\
         +++ b/src/lib.rs\n\
         @@ -1,14 +1,14 @@ fn run()\n",
    );
    for i in 1..=12 {
        code.push_str(&format!(" let ctx_{i:02} = \"{}\";\n", "c".repeat(48)));
    }
    code.push_str("-let mode = old_mode();\n+let mode = new_mode();\n let tail = true;\n");

    let mut lock = String::from(
        "diff --git a/Cargo.lock b/Cargo.lock\n\
         index 1111111..2222222 100644\n\
         --- a/Cargo.lock\n\
         +++ b/Cargo.lock\n\
         @@ -1,20 +1,20 @@\n",
    );
    for i in 1..=20 {
        lock.push_str(&format!("-checksum_{i:02} = \"{}\"\n", "a".repeat(48)));
        lock.push_str(&format!("+checksum_{i:02} = \"{}\"\n", "b".repeat(48)));
    }

    let base85_line = format!("z{}\n", "01234".repeat(13));
    let mut binary = String::from(
        "diff --git a/assets/logo.png b/assets/logo.png\n\
         index 3333333..4444444 100644\n\
         GIT binary patch\n\
         literal 8192\n",
    );
    for _ in 0..10 {
        binary.push_str(&base85_line);
    }
    binary.push_str("\ndelta 22\nWcmX@WbAV?;3eSHy$jRSuffWFw9uDsS\n\n");

    (code, lock, binary)
}

fn diff_folding_config() -> PostToolPipelineConfig {
    let mut cfg = build_log_config();
    cfg.diff_compression_enabled = true;
    cfg
}

#[test]
fn post_tool_diff_folding_commits_multi_key_stashes_and_detects_binary_patch() {
    let (code, lock, binary) = diff_folding_fixtures();
    let cfg = diff_folding_config();

    // Standalone GIT binary patch is detected as ContentType::Diff and folded.
    let bin_store_concrete = Arc::new(CountingStore::default());
    let bin_store: Arc<dyn StashStore> = bin_store_concrete.clone();
    let bin_run = PostToolPipeline::run(&request(&binary), &cfg, Some(&bin_store));
    assert_eq!(bin_run.response.disposition, Disposition::Applied);
    assert_eq!(bin_run.response.content_type, Some(ContentType::Diff));
    assert_eq!(
        bin_run.response.applied_operations,
        [AppliedOperation::DiffReduction]
    );
    assert_eq!(bin_run.response.recoverability, Recoverability::Retrievable);
    assert_eq!(bin_run.response.stash_keys.len(), 1);
    assert_eq!(
        bin_store_concrete
            .retrieve(&bin_run.response.stash_keys[0])
            .unwrap()
            .as_deref(),
        Some(binary.as_str())
    );

    // Mixed diff commits 3 independent keys: top non-folded code, lockfile, and binary.
    let mixed = format!("{code}{lock}{binary}");
    let concrete = Arc::new(CountingStore::default());
    let store: Arc<dyn StashStore> = concrete.clone();
    let run = PostToolPipeline::run(&request(&mixed), &cfg, Some(&store));
    assert_eq!(run.response.disposition, Disposition::Applied);
    assert_eq!(run.response.content_type, Some(ContentType::Diff));
    assert_eq!(
        run.response.applied_operations,
        [AppliedOperation::DiffReduction]
    );
    assert_eq!(run.response.recoverability, Recoverability::Retrievable);
    assert_eq!(run.response.stash_keys.len(), 3);
    assert_eq!(concrete.len(), 3);
    assert_eq!(
        concrete
            .retrieve(&run.response.stash_keys[0])
            .unwrap()
            .as_deref(),
        Some(code.as_str())
    );
    assert_eq!(
        concrete
            .retrieve(&run.response.stash_keys[1])
            .unwrap()
            .as_deref(),
        Some(lock.as_str())
    );
    assert_eq!(
        concrete
            .retrieve(&run.response.stash_keys[2])
            .unwrap()
            .as_deref(),
        Some(binary.as_str())
    );

    // Dry-run rolls back all tentative multi-key writes cleanly with zero leak.
    let dry_concrete = Arc::new(CountingStore::default());
    let dry_store: Arc<dyn StashStore> = dry_concrete.clone();
    let dry_cfg = PostToolPipelineConfig {
        compression_enabled: false,
        ..diff_folding_config()
    };
    let dry_run = PostToolPipeline::run(&request(&mixed), &dry_cfg, Some(&dry_store));
    assert_eq!(dry_run.response.disposition, Disposition::DryRun);
    assert_eq!(dry_run.response.output, mixed);
    assert!(dry_run.response.stash_keys.is_empty());
    assert!(dry_run.response.after_tokens < dry_run.response.before_tokens);
    assert_eq!(dry_concrete.len(), 0);
}

#[test]
fn post_tool_diff_folding_error_fact_guard_rolls_back_all_keys_and_falls_back_to_stage1() {
    let (code, lock, binary) = diff_folding_fixtures();
    let cfg = diff_folding_config();
    // Place an explicit diagnostic anchor inside the folded Cargo.lock so
    // error-path `fact_guard` rejects the Stage 2 folded output.
    let lock_with_error = lock.replacen(
        "+checksum_10 = \"",
        "+error[E0308]: checksum_10 mismatch = \"",
        1,
    );
    let plain_mixed = format!("{code}{lock_with_error}{binary}");

    let plain_concrete = Arc::new(CountingStore::default());
    let plain_store: Arc<dyn StashStore> = plain_concrete.clone();
    let mut plain_req = request(&plain_mixed);
    plain_req.status = ToolResultStatus::Error;
    plain_req.exit_code = Some(1);
    let plain_run = PostToolPipeline::run(&plain_req, &cfg, Some(&plain_store));
    assert_eq!(plain_run.response.disposition, Disposition::NoSavings);
    assert!(plain_run.fact_guard_violation.is_some());
    assert_eq!(plain_run.response.output, plain_mixed);
    assert!(plain_run.response.stash_keys.is_empty());
    assert_eq!(plain_concrete.len(), 0);
    assert_eq!(plain_concrete.stash_calls.load(Ordering::Relaxed), 3);
    assert_eq!(plain_concrete.delete_calls.load(Ordering::Relaxed), 3);

    // Unambiguous colored variant: Stage 2 multi-key writes roll back and
    // pipeline falls back cleanly to Stage 1 lossless ANSI cleanup.
    let colored_mixed = plain_mixed
        .replace(
            "diff --git a/src/lib.rs b/src/lib.rs\n",
            "\x1b[1mdiff --git a/src/lib.rs b/src/lib.rs\x1b[m\n",
        )
        .replace(
            "diff --git a/Cargo.lock b/Cargo.lock\n",
            "\x1b[1mdiff --git a/Cargo.lock b/Cargo.lock\x1b[m\n",
        )
        .replace(
            "diff --git a/assets/logo.png b/assets/logo.png\n",
            "\x1b[1mdiff --git a/assets/logo.png b/assets/logo.png\x1b[m\n",
        );
    let col_concrete = Arc::new(CountingStore::default());
    let col_store: Arc<dyn StashStore> = col_concrete.clone();
    let mut col_req = request(&colored_mixed);
    col_req.status = ToolResultStatus::Error;
    col_req.exit_code = Some(1);
    let col_run = PostToolPipeline::run(&col_req, &cfg, Some(&col_store));
    assert_eq!(col_run.response.disposition, Disposition::Applied);
    assert_eq!(
        col_run.response.applied_operations,
        [AppliedOperation::TerminalCleanup]
    );
    assert_eq!(col_run.response.recoverability, Recoverability::Lossless);
    assert!(col_run.response.stash_keys.is_empty());
    assert_eq!(col_run.response.output, plain_mixed);
    assert!(!col_run.response.output.contains('\x1b'));
    assert_eq!(col_concrete.len(), 0);
    assert_eq!(col_concrete.stash_calls.load(Ordering::Relaxed), 3);
    assert_eq!(col_concrete.delete_calls.load(Ordering::Relaxed), 3);
}
