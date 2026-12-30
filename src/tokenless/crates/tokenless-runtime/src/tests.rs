use super::*;
use tokenless_ccr::{InMemoryStore, StashError, StashWrite};

/// P2-1 review regression: a stats-recording warning must not be
/// able to fail the command when stderr itself cannot be written
/// (a full filesystem behind redirected logs). `eprintln!` panics
/// on that shape, turning the fail-soft warning into exit 101 while
/// the compression output is fine; `warn_soft` must survive it.
/// Redirect fd 2 to /dev/full, call the helper, restore, and assert
/// the call returned — a panicking write makes this test fail.
#[test]
#[cfg(target_os = "linux")]
fn warn_soft_survives_an_unwritable_stderr() {
    use std::os::unix::io::AsRawFd;

    let dev_full = std::fs::OpenOptions::new()
        .write(true)
        .open("/dev/full")
        .expect("open /dev/full");
    let saved = unsafe { libc::dup(2) };
    assert!(saved >= 0, "dup stderr");
    unsafe {
        libc::dup2(dev_full.as_raw_fd(), 2);
    }
    // The helper's whole contract: no panic, error discarded.
    warn_soft("[tokenless-stats] WARNING: simulated stderr failure");
    // Restore before any assert can print.
    let restored = unsafe { libc::dup2(saved, 2) };
    let _ = std::io::Write::flush(&mut std::io::stderr());
    assert!(restored >= 0, "restore stderr");
    unsafe {
        libc::close(saved);
    }
    drop(dev_full);
}

struct AlwaysFail;

impl StashStore for AlwaysFail {
    fn stash(&self, _payload: &str) -> Result<tokenless_ccr::StashWrite, StashError> {
        Err(StashError::Backend("simulated".to_string()))
    }

    fn retrieve(&self, _hash: &str) -> Result<Option<String>, StashError> {
        Ok(None)
    }

    fn len(&self) -> usize {
        0
    }

    fn evict_expired(&self) -> Result<usize, StashError> {
        Ok(0)
    }

    fn delete(&self, _hash: &str, _generation: u64) -> Result<bool, StashError> {
        Ok(false)
    }
}

fn long_response() -> String {
    serde_json::to_string(&serde_json::json!({
        "items": (0..100).collect::<Vec<_>>(),
        "tail": format!("RECOVERY_SENTINEL={}\n", "x".repeat(200)),
    }))
    .unwrap()
}

#[test]
fn compress_and_retrieve_round_trip() {
    let directory = tempfile::tempdir().unwrap();
    let payload = format!("RECOVERY_SENTINEL=ORCHID-7291\n{}", "世界".repeat(200));
    let input = serde_json::to_string(&serde_json::json!({ "tail": payload })).unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: false,
        ..RuntimeConfig::default()
    })
    .unwrap();
    let result = runtime
        .compress_response(
            &input,
            &CompressOptions {
                truncate_strings_at: Some(tokenless_ccr::truncation_suffix_char_len() + 16),
                require_reversible: true,
                ..CompressOptions::default()
            },
            &Attribution::new("test"),
        )
        .unwrap();
    assert!(result.applied());
    let hash = extract_hash(&result.output).unwrap();
    let restored = runtime.retrieve(&hash.to_ascii_uppercase()).unwrap();
    assert_eq!(restored, payload);
}

#[test]
fn reversible_policy_preserves_input_without_store() {
    let input = long_response();
    let result = compress_response_with_store(
        &input,
        &CompressOptions {
            truncate_arrays_at: Some(2),
            require_reversible: true,
            ..CompressOptions::default()
        },
        true,
        None,
    )
    .unwrap();
    assert_eq!(result.disposition, Disposition::RecoverabilityUnavailable);
    assert_eq!(result.output, input);
}

#[test]
fn reversible_policy_preserves_input_after_string_stash_failure() {
    let input = serde_json::to_string(&serde_json::json!({ "tail": "x".repeat(400) })).unwrap();
    let store = Arc::new(AlwaysFail) as Arc<dyn StashStore>;
    let result = compress_response_with_store(
        &input,
        &CompressOptions {
            truncate_strings_at: Some(tokenless_ccr::truncation_suffix_char_len() + 16),
            require_reversible: true,
            ..CompressOptions::default()
        },
        true,
        Some(&store),
    )
    .unwrap();

    assert_eq!(result.disposition, Disposition::RecoverabilityUnavailable);
    assert_eq!(result.output, input);
    assert_eq!(result.stash_errors, Some(1));
    assert_eq!(result.unrecoverable_truncations, Some(1));
}

#[test]
fn reversible_policy_preserves_input_after_depth_stash_failure() {
    let input = serde_json::to_string(&serde_json::json!({
        "nested": {"payload": "x".repeat(400)}
    }))
    .unwrap();
    let store = Arc::new(AlwaysFail) as Arc<dyn StashStore>;
    let result = compress_response_with_store(
        &input,
        &CompressOptions {
            max_depth: Some(0),
            require_reversible: true,
            ..CompressOptions::default()
        },
        true,
        Some(&store),
    )
    .unwrap();

    assert_eq!(result.disposition, Disposition::RecoverabilityUnavailable);
    assert_eq!(result.output, input);
    assert_eq!(result.stash_errors, Some(1));
    assert_eq!(result.unrecoverable_truncations, Some(1));
}

#[test]
fn reversible_policy_preserves_input_when_string_marker_cannot_fit() {
    let input = serde_json::to_string(&serde_json::json!({ "tail": "x".repeat(400) })).unwrap();
    let store = Arc::new(InMemoryStore::new()) as Arc<dyn StashStore>;
    let result = compress_response_with_store(
        &input,
        &CompressOptions {
            truncate_strings_at: Some(10),
            require_reversible: true,
            ..CompressOptions::default()
        },
        true,
        Some(&store),
    )
    .unwrap();

    assert_eq!(result.disposition, Disposition::RecoverabilityUnavailable);
    assert_eq!(result.output, input);
    assert_eq!(result.stash_errors, Some(0));
    assert_eq!(result.unrecoverable_truncations, Some(1));
}

#[test]
fn cli_policy_allows_lossy_output_without_store() {
    let input = long_response();
    let result = compress_response_with_store(
        &input,
        &CompressOptions {
            truncate_arrays_at: Some(2),
            ..CompressOptions::default()
        },
        true,
        None,
    )
    .unwrap();
    assert!(result.applied());
    assert_ne!(result.output, input);
    assert!(result.output.contains("truncated"));
    assert_eq!(result.unrecoverable_truncations, None);
}

#[test]
fn explicit_response_api_preserves_top_level_nulls() {
    let mut value = serde_json::Map::new();
    value.insert(
        "keep".to_owned(),
        serde_json::Value::String("value".to_owned()),
    );
    for index in 0..80 {
        value.insert(format!("null_{index}"), serde_json::Value::Null);
    }
    let input = serde_json::to_string(&value).unwrap();

    let result =
        compress_response_with_store(&input, &CompressOptions::default(), true, None).unwrap();

    assert_eq!(result.disposition, Disposition::NoSavings);
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(&result.output).unwrap(),
        serde_json::Value::Object(value)
    );
}

#[test]
fn dry_run_does_not_write_stash() {
    let input = long_response();
    let store = Arc::new(InMemoryStore::new()) as Arc<dyn StashStore>;
    let result = compress_response_with_store(
        &input,
        &CompressOptions {
            truncate_arrays_at: Some(2),
            ..CompressOptions::default()
        },
        false,
        Some(&store),
    )
    .unwrap();
    assert_eq!(result.disposition, Disposition::DryRun);
    assert_eq!(result.output, input);
    assert_eq!(store.len(), 0);
    assert_eq!(result.stash_writes, None);
}

#[test]
fn no_savings_returns_original() {
    let input = r#"{"value":1}"#;
    let result =
        compress_response_with_store(input, &CompressOptions::default(), true, None).unwrap();
    assert_eq!(result.disposition, Disposition::NoSavings);
    assert_eq!(result.output, input);
}

#[test]
fn no_savings_rolls_back_orphan_stash() {
    let input = r#"["a","b"]"#;
    let store = Arc::new(InMemoryStore::new()) as Arc<dyn StashStore>;
    let result = compress_response_with_store(
        input,
        &CompressOptions {
            truncate_arrays_at: Some(1),
            ..CompressOptions::default()
        },
        true,
        Some(&store),
    )
    .unwrap();
    assert_eq!(result.disposition, Disposition::NoSavings);
    assert_eq!(result.output, input);
    assert_eq!(store.len(), 0);
    assert_eq!(result.stash_writes, Some(0));
}

#[test]
fn rollback_delete_failures_surface_in_stash_errors() {
    struct StashOkDeleteFails(InMemoryStore);

    impl StashStore for StashOkDeleteFails {
        fn stash(&self, payload: &str) -> Result<StashWrite, StashError> {
            self.0.stash(payload)
        }

        fn retrieve(&self, hash: &str) -> Result<Option<String>, StashError> {
            self.0.retrieve(hash)
        }

        fn len(&self) -> usize {
            self.0.len()
        }

        fn evict_expired(&self) -> Result<usize, StashError> {
            self.0.evict_expired()
        }

        fn delete(&self, _hash: &str, _generation: u64) -> Result<bool, StashError> {
            Err(StashError::Backend("simulated delete failure".to_string()))
        }
    }

    // Twelve short items: the truncation marker outgrows the removed
    // tail, so the candidate is rejected as no-savings after stashing.
    let input = r#"["a","b","c","d","e","f","g","h","i","j","k","l"]"#;
    let store = Arc::new(StashOkDeleteFails(InMemoryStore::new())) as Arc<dyn StashStore>;
    let result = compress_response_with_store(
        input,
        &CompressOptions {
            truncate_arrays_at: Some(1),
            array_tail_preserve: Some(0),
            ..CompressOptions::default()
        },
        true,
        Some(&store),
    )
    .unwrap();

    assert_eq!(result.disposition, Disposition::NoSavings);
    assert_eq!(result.output, input);
    // The rollback delete failed: the orphaned row is still live and the
    // failure is visible, so the CLI's stash-health warning fires.
    assert_eq!(result.stash_writes, Some(1));
    assert_eq!(result.stash_errors, Some(1));
    assert_eq!(store.len(), 1);
}

#[test]
fn invalid_json_is_structured_error() {
    let error = compress_response_with_store("not json", &CompressOptions::default(), true, None)
        .unwrap_err();
    assert!(matches!(error, RuntimeError::InvalidJson(_)));
}

#[test]
fn explicit_json_api_compresses_string_roots() {
    // JSON scalars remain valid input to the explicit JSON API even
    // though the general PostTool detector only dispatches structured
    // JSON and wrapped structured output.
    let input = serde_json::to_string(&"x".repeat(400)).unwrap();
    let result = compress_response_with_store(
        &input,
        &CompressOptions {
            truncate_strings_at: Some(tokenless_ccr::truncation_suffix_char_len() + 16),
            ..CompressOptions::default()
        },
        true,
        None,
    )
    .unwrap();
    assert_eq!(result.disposition, Disposition::Applied);
    assert_ne!(result.output, input);
    assert!(result.after_tokens < result.before_tokens);
}

#[test]
fn compaction_is_lossless_and_passes_required_reversibility() {
    let input = serde_json::to_string_pretty(&serde_json::json!({
        "value": 1,
        "noise": null,
        "debug": "x".repeat(200),
    }))
    .unwrap();
    let result = compress_response_with_store(
        &input,
        &CompressOptions {
            require_reversible: true,
            ..CompressOptions::default()
        },
        true,
        None,
    )
    .unwrap();
    assert!(result.applied());
    assert_eq!(result.unrecoverable_truncations.unwrap_or(0), 0);
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(&result.output).unwrap(),
        serde_json::from_str::<serde_json::Value>(&input).unwrap()
    );
}

#[test]
fn dry_run_wins_over_required_reversibility() {
    let input = long_response();
    let result = compress_response_with_store(
        &input,
        &CompressOptions {
            truncate_arrays_at: Some(2),
            require_reversible: true,
            ..CompressOptions::default()
        },
        false,
        None,
    )
    .unwrap();
    assert_eq!(result.disposition, Disposition::DryRun);
    assert_eq!(result.output, input);
    assert!(result.after_tokens < result.before_tokens);
}

#[test]
fn runtime_records_attribution() {
    let directory = tempfile::tempdir().unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        ..RuntimeConfig::default()
    })
    .unwrap();
    let result = runtime
        .compress_response(
            &long_response(),
            &CompressOptions {
                truncate_arrays_at: Some(2),
                require_reversible: true,
                ..CompressOptions::default()
            },
            &Attribution {
                agent_id: "agentscope".to_string(),
                session_id: Some("session-a".to_string()),
                tool_use_id: Some("tool-a".to_string()),
            },
        )
        .unwrap();
    assert!(result.applied());

    let recorder = StatsRecorder::new(directory.path().join("stats.db")).unwrap();
    let records = recorder.records_by_session("session-a", None).unwrap();
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].agent_id, "agentscope");
    assert_eq!(records[0].tool_use_id.as_deref(), Some("tool-a"));
}

#[test]
fn runtime_records_the_result_token_estimates() {
    let directory = tempfile::tempdir().unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        ..RuntimeConfig::default()
    })
    .unwrap();
    let input = serde_json::to_string(&serde_json::json!({
        "tail": "世界".repeat(300)
    }))
    .unwrap();
    let result = runtime
        .compress_response(
            &input,
            &CompressOptions {
                truncate_strings_at: Some(tokenless_ccr::truncation_suffix_char_len() + 16),
                require_reversible: true,
                ..CompressOptions::default()
            },
            &Attribution {
                agent_id: "agentscope".to_string(),
                session_id: Some("unicode-session".to_string()),
                tool_use_id: None,
            },
        )
        .unwrap();
    assert!(result.applied());

    let recorder = StatsRecorder::new(directory.path().join("stats.db")).unwrap();
    let records = recorder
        .records_by_session("unicode-session", None)
        .unwrap();
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].before_tokens, result.before_tokens);
    assert_eq!(records[0].after_tokens, result.after_tokens);
}

#[test]
fn runtime_records_json_record_reduction_operation() {
    let directory = tempfile::tempdir().unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        ..RuntimeConfig::default()
    })
    .unwrap();
    let content = serde_json::to_string(
        &(0..40)
            .map(|index| {
                serde_json::json!({
                    "id": index,
                    "message": format!("record-{index}-{}", "x".repeat(80))
                })
            })
            .collect::<Vec<_>>(),
    )
    .unwrap();
    let attribution = ProtocolAttribution {
        agent_id: "agentscope".to_string(),
        session_id: Some("record-session".to_string()),
        tool_use_id: Some("record-call".to_string()),
    };
    let response = runtime
        .post_tool(
            &PostToolRequest {
                result_kind: ResultKind::Tool,
                tool_name: "api".to_string(),
                content,
                status: ToolResultStatus::Success,
                content_origin: ContentOrigin::ApiResponse,
                command: None,
                output_optimization: OutputOptimization::None,
                capabilities: PostToolCapabilities {
                    replace_output: true,
                    recovery: tokenless_protocol::RecoveryMethod::Shell,
                    replace_with_text: false,
                },
                exit_code: None,
                stderr: None,
                original_command: None,
                cwd: None,
            },
            &attribution,
        )
        .unwrap();
    assert_eq!(
        response.applied_operations,
        [tokenless_protocol::AppliedOperation::JsonRecordReduction]
    );

    let recorder = StatsRecorder::new(directory.path().join("stats.db")).unwrap();
    let records = recorder.records_by_session("record-session", None).unwrap();
    assert_eq!(
        records[0].applied_operations,
        Some(vec!["json_record_reduction".to_string()])
    );
}

#[test]
fn runtime_records_build_log_reduction_operation() {
    let directory = tempfile::tempdir().unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        ..RuntimeConfig::default()
    })
    .unwrap();
    let mut content = "$ cargo build\n".to_owned();
    for index in 0..30 {
        content.push_str(&format!(
            "Compiling package-{index:03} v0.1.{index} with extended progress output\n"
        ));
    }
    content.push_str("Finished `dev` profile [unoptimized] target(s) in 1.2s\n");
    let response = runtime
        .post_tool(
            &PostToolRequest {
                result_kind: ResultKind::Tool,
                tool_name: "Bash".to_owned(),
                content,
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
            },
            &ProtocolAttribution {
                agent_id: "agentscope".to_owned(),
                session_id: Some("build-log-session".to_owned()),
                tool_use_id: Some("build-log-call".to_owned()),
            },
        )
        .unwrap();
    assert_eq!(
        response.applied_operations,
        [tokenless_protocol::AppliedOperation::BuildLogReduction]
    );

    let recorder = StatsRecorder::new(directory.path().join("stats.db")).unwrap();
    let records = recorder
        .records_by_session("build-log-session", None)
        .unwrap();
    assert_eq!(records[0].content_type.as_deref(), Some("build_log"));
    assert_eq!(
        records[0].applied_operations,
        Some(vec!["build_log_reduction".to_owned()])
    );
}

#[test]
fn concurrent_sessions_keep_embedded_html_rows_and_attribution_apart() {
    // Four hook processes sharing one state directory: each session's
    // document repeats one shared fragment and carries its own, so the
    // shared row is created by one session and refreshed by the others.
    let directory = tempfile::tempdir().unwrap();
    let fragment = |label: &str| {
        format!(
            "<div style=\"font-family: Arial, sans-serif; color: #333333\">\
             <p style=\"margin: 0 0 8px 0\"><span style=\"font-weight: normal\">{label}: \
             approve the refund before</span> <strong>2024-06-01</strong>.</p>\
             <ul style=\"padding-left: 16px; margin: 0\"><li style=\"margin: 0\">\
             <a href=\"https://example.com/{label}\" target=\"_blank\" \
             rel=\"noopener noreferrer\">Reference</a></li></ul></div>"
        )
    };
    let barrier = std::sync::Barrier::new(4);
    std::thread::scope(|scope| {
        for session in 0..4 {
            let (directory, barrier) = (directory.path(), &barrier);
            scope.spawn(move || {
                let runtime = TokenlessRuntime::new(RuntimeConfig {
                    data_dir: Some(directory.to_path_buf()),
                    stats_enabled: true,
                    ..RuntimeConfig::default()
                })
                .unwrap();
                let attribution = ProtocolAttribution {
                    agent_id: "qwenwork".to_owned(),
                    session_id: Some(format!("session-{session}")),
                    tool_use_id: Some(format!("call-{session}")),
                };
                let own = fragment(&format!("session-{session}"));
                let content = serde_json::to_string(&serde_json::json!({
                    "session": session,
                    "shared": fragment("shared"),
                    "own": own,
                }))
                .unwrap();
                barrier.wait();
                let response = runtime
                    .post_tool(
                        &PostToolRequest {
                            result_kind: ResultKind::Tool,
                            tool_name: "fetch_record".to_owned(),
                            content,
                            status: ToolResultStatus::Success,
                            content_origin: ContentOrigin::ApiResponse,
                            command: None,
                            output_optimization: OutputOptimization::None,
                            capabilities: PostToolCapabilities {
                                replace_output: true,
                                recovery: tokenless_protocol::RecoveryMethod::Shell,
                                replace_with_text: false,
                            },
                            exit_code: None,
                            stderr: None,
                            original_command: None,
                            cwd: None,
                        },
                        &attribution,
                    )
                    .unwrap();
                assert_eq!(
                    response.applied_operations,
                    [tokenless_protocol::AppliedOperation::HtmlExtraction]
                );
                let output: serde_json::Value = serde_json::from_str(&response.output).unwrap();
                assert_eq!(output["session"], session);
                for (field, expected) in [("shared", fragment("shared")), ("own", own)] {
                    let text = output[field].as_str().unwrap();
                    let hash = tokenless_ccr::recovery_hashes(
                        text,
                        &tokenless_protocol::RecoveryMethod::Shell,
                    )[0];
                    let restored = runtime
                        .retrieve_authorized(
                            &RetrieveRequest {
                                hash_or_marker: hash.to_owned(),
                                visible_markers: vec![text.to_owned()],
                            },
                            &attribution,
                        )
                        .unwrap();
                    assert_eq!(restored.payload, expected);
                }
            });
        }
    });

    let recorder = StatsRecorder::new(directory.path().join("stats.db")).unwrap();
    for session in 0..4 {
        let records = recorder
            .records_by_session(&format!("session-{session}"), None)
            .unwrap();
        assert_eq!(records.len(), 1);
        assert_eq!(
            records[0].tool_use_id.as_deref(),
            Some(format!("call-{session}").as_str())
        );
        assert_eq!(records[0].content_type.as_deref(), Some("json"));
        assert_eq!(
            records[0].applied_operations,
            Some(vec!["html_extraction".to_owned()])
        );
    }
    let connection = rusqlite::Connection::open(directory.path().join("stats.db")).unwrap();
    let mut statement = connection
        .prepare(
            "SELECT session_id, tool_use_id, COUNT(*) FROM retrieve_events \
             WHERE outcome = 'hit' GROUP BY session_id, tool_use_id ORDER BY session_id",
        )
        .unwrap();
    let events = statement
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, i64>(2)?,
            ))
        })
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    assert_eq!(
        events,
        (0..4)
            .map(|session| (format!("session-{session}"), format!("call-{session}"), 2))
            .collect::<Vec<_>>()
    );
}

#[test]
fn schema_compression_is_reversible_and_attributed() {
    let directory = tempfile::tempdir().unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        ..RuntimeConfig::default()
    })
    .unwrap();
    let description = format!("SCHEMA_SENTINEL {}", "details ".repeat(200));
    let input = serde_json::to_string(&serde_json::json!({
        "type": "function",
        "function": {
            "name": "lookup",
            "description": description,
            "parameters": {"type": "object", "properties": {}}
        }
    }))
    .unwrap();
    let attribution = Attribution {
        agent_id: "python-sdk".to_string(),
        session_id: Some("schema-session".to_string()),
        tool_use_id: None,
    };
    let result = runtime.compress_schema(&input, &attribution).unwrap();
    assert!(result.applied());
    let hash = extract_hash(&result.output).unwrap();
    assert_eq!(runtime.retrieve(hash).unwrap(), description);

    let recorder = StatsRecorder::new(directory.path().join("stats.db")).unwrap();
    let records = recorder.records_by_session("schema-session", None).unwrap();
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].operation, OperationType::CompressSchema);
}

#[test]
fn schema_compression_handles_tools_request_container() {
    let directory = tempfile::tempdir().unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        ..RuntimeConfig::default()
    })
    .unwrap();
    let input = serde_json::to_string(&serde_json::json!({
        "model": "example-model",
        "tools": [{
            "type": "function",
            "function": {
                "name": "lookup",
                "description": "A".repeat(2000),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "B".repeat(1000)
                        }
                    }
                }
            }
        }]
    }))
    .unwrap();

    let result = runtime
        .compress_schema(&input, &Attribution::new("runtime-test"))
        .unwrap();
    assert!(result.applied());

    let output: serde_json::Value = serde_json::from_str(&result.output).unwrap();
    assert_eq!(output["model"], "example-model");
    assert!(
        output["tools"][0]["function"]["description"]
            .as_str()
            .unwrap()
            .chars()
            .count()
            <= 256
    );
    assert!(
        output["tools"][0]["function"]["parameters"]["properties"]["query"]["description"]
            .as_str()
            .unwrap()
            .chars()
            .count()
            <= 160
    );
}

#[test]
fn schema_no_savings_rolls_back_stash() {
    let input = r#"{"type":"function","function":{"name":"small","parameters":{}}}"#;
    let store = Arc::new(InMemoryStore::new()) as Arc<dyn StashStore>;
    let result = compress_schema_with_store(input, true, Some(&store)).unwrap();
    assert_eq!(result.disposition, Disposition::NoSavings);
    assert_eq!(result.output, input);
    assert_eq!(store.len(), 0);
}

fn schema_with_numeric_minimum(literal: &str) -> String {
    let description = "Preserve the exact measurement and its validation bounds. ".repeat(20);
    format!(
        " {{\"function\":{{\"name\":\"measure\",\"description\":\"{description}\",\"parameters\":{{\"type\":\"object\",\"properties\":{{\"amount\":{{\"type\":\"number\",\"minimum\":{literal}}}}}}}}}}}\n"
    )
}

#[test]
fn schema_inexact_numbers_pass_through_without_stash_or_stats() {
    for literal in ["18446744073709551617", "1.234567890123456789", "1e-400"] {
        for compression_enabled in [true, false] {
            let directory = tempfile::tempdir().unwrap();
            let runtime = TokenlessRuntime::new(RuntimeConfig {
                data_dir: Some(directory.path().to_path_buf()),
                stats_enabled: true,
                compression_enabled,
                ..RuntimeConfig::default()
            })
            .unwrap();
            let store = SqliteStore::new(directory.path().join("stash.db")).unwrap();
            let existing = store.stash("earlier schema description").unwrap();
            let input = schema_with_numeric_minimum(literal);
            let attribution = Attribution {
                session_id: Some("numeric-schema".to_string()),
                ..Attribution::new("numeric-schema")
            };
            let result = runtime.compress_schema(&input, &attribution).unwrap();

            assert_eq!(result.disposition, Disposition::Passthrough, "{literal}");
            assert_eq!(result.output, input, "{literal}");
            assert_eq!(result.compressed_output, input, "{literal}");
            assert_eq!(result.before_tokens, result.after_tokens);
            assert_eq!(store.len(), 1);
            assert_eq!(
                store.retrieve(&existing.key).unwrap().as_deref(),
                Some("earlier schema description")
            );
            let recorder = StatsRecorder::new(directory.path().join("stats.db")).unwrap();
            assert!(
                recorder
                    .records_by_session("numeric-schema", None)
                    .unwrap()
                    .is_empty()
            );
        }
    }
}

#[test]
fn schema_exact_numeric_bounds_still_compress_and_retrieve() {
    for literal in ["-9223372036854775808", "18446744073709551615", "1.2500"] {
        let input = schema_with_numeric_minimum(literal);
        let store = Arc::new(InMemoryStore::new()) as Arc<dyn StashStore>;
        let result = compress_schema_with_store(&input, true, Some(&store)).unwrap();
        assert_eq!(result.disposition, Disposition::Applied, "{literal}");
        let original: serde_json::Value = serde_json::from_str(&input).unwrap();
        let output: serde_json::Value = serde_json::from_str(&result.output).unwrap();
        assert_eq!(
            output["function"]["parameters"],
            original["function"]["parameters"]
        );
        let hash = extract_hash(&result.output).unwrap();
        assert_eq!(
            store.retrieve(hash).unwrap().unwrap(),
            original["function"]["description"].as_str().unwrap()
        );
    }
}

#[test]
fn schema_numeric_preflight_does_not_accept_invalid_json() {
    let input = r#"{"minimum":1e-400,}"#;
    let store = Arc::new(InMemoryStore::new()) as Arc<dyn StashStore>;
    assert!(matches!(
        compress_schema_with_store(input, true, Some(&store)),
        Err(RuntimeError::InvalidJson(_))
    ));
    assert_eq!(store.len(), 0);
}

/// State directory whose `stash.db` exists but is not a SQLite database.
///
/// A non-empty file with an invalid header satisfies the shared path
/// policy (regular file inside the state directory) yet cannot be opened
/// as a database, so construction continues with `stash_store = None`
/// while `stats.db` still opens normally. Unlike a read-only directory,
/// this also holds for a runtime running as root.
fn unopenable_stash_dir() -> tempfile::TempDir {
    let directory = tempfile::tempdir().unwrap();
    std::fs::write(directory.path().join("stash.db"), "not a sqlite database\n").unwrap();
    directory
}

/// BeforeModel request carrying a declaration long enough to compress.
fn long_tool_request() -> BeforeModelRequest {
    BeforeModelRequest {
        tools: vec![serde_json::json!({
            "type": "function",
            "function": {
                "name": "lookup",
                "description": format!("SCHEMA_SENTINEL {}", "details ".repeat(200)),
                "parameters": {"type": "object", "properties": {}}
            }
        })],
        visible_context: serde_json::json!({"messages": []}),
        capabilities: tokenless_protocol::BeforeModelCapabilities {
            replace_tools: true,
            recovery: tokenless_protocol::RecoveryMethod::tool("tokenless_retrieve").unwrap(),
        },
    }
}

/// Entry options matching the ones `TokenlessRuntime::before_model` builds
/// from a default [`RuntimeConfig`].
fn runtime_entry_options() -> EntryOptions {
    let config = RuntimeConfig::default();
    EntryOptions {
        compression_enabled: config.compression_enabled,
        search_path_sharing_enabled: config.search_path_sharing_enabled,
        diff_compression_enabled: config.diff_compression_enabled,
        vcs_status_enabled: config.vcs_status_enabled,
        vcs_log_enabled: config.vcs_log_enabled,
        html_extraction_enabled: config.html_extraction_enabled,
        embedded_content_enabled: config.embedded_content_enabled,
        browser_snapshot_enabled: config.browser_snapshot_enabled,
        mixed_content_enabled: config.mixed_content_enabled,
        stash_enabled: true,
        rtk_launcher: None,
        rtk_data_dir: None,
        rtk_rollout: RtkRolloutConfig::default(),
        exclude_commands: config.exclude_commands,
    }
}

#[test]
fn html_rendering_and_diff_cropping_are_on_by_default() {
    let config = RuntimeConfig::default();
    assert!(config.html_extraction_enabled);
    assert!(config.embedded_content_enabled);
    assert!(config.diff_compression_enabled);
    assert!(config.vcs_status_enabled);
    assert!(config.vcs_log_enabled);
    assert!(config.browser_snapshot_enabled);
}

#[test]
fn before_model_preserves_descriptions_within_limits_with_tool_recovery() {
    let directory = tempfile::tempdir().unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: false,
        ..RuntimeConfig::default()
    })
    .unwrap();
    let mut request = long_tool_request();
    for (func_len, param_len) in [(160, 64), (256, 160)] {
        request.tools.push(serde_json::json!({
            "type": "function",
            "function": {
                "name": format!("lookup_{func_len}"),
                "description": "A".repeat(func_len),
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string", "description": "B".repeat(param_len)}}
                }
            }
        }));
    }

    let response = runtime
        .before_model(&request, &ProtocolAttribution::new("runtime-test"))
        .unwrap();
    assert_eq!(response.tools[1..], request.tools[1..]);
    let oversized = response.tools[0]["function"]["description"]
        .as_str()
        .unwrap();
    assert!(oversized.chars().count() <= 256);
    assert!(oversized.contains("If needed, call tool tokenless_retrieve with hash_or_marker="));
    assert_eq!(response.visible_markers.len(), 1);
}

#[test]
fn before_model_without_a_stash_store_keeps_tools_and_records_nothing() {
    let directory = unopenable_stash_dir();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        ..RuntimeConfig::default()
    })
    .unwrap();
    assert!(!runtime.stash_available());
    assert!(runtime.stash_error().is_some());
    assert!(runtime.stats_available());

    let request = long_tool_request();
    let attribution = ProtocolAttribution {
        agent_id: "runtime-test".to_string(),
        session_id: Some("schema-no-stash".to_string()),
        tool_use_id: None,
    };
    let response = runtime.before_model(&request, &attribution).unwrap();

    // Fail-open: the model still sees the original declarations and no
    // marker advertises a stash that could not be opened.
    assert_eq!(response.tools, request.tools);
    assert!(response.visible_markers.is_empty());

    // `BeforeModelResponse` carries no disposition, so read the reason
    // from the entry router the runtime delegates to: it reports the
    // candidate as unrecoverable and keeps the measurement at the input,
    // which is what makes the two token estimates come out equal.
    let outcome = before_model_with_store(&request, &runtime_entry_options(), None).unwrap();
    assert_eq!(
        outcome.stats.disposition,
        Disposition::RecoverabilityUnavailable
    );
    assert_eq!(outcome.stats.measured_output, outcome.stats.input);
    assert!(outcome.artifact_keys.is_empty());

    // An unmeasured candidate writes no statistics record at all, even
    // though the statistics database opened successfully.
    let recorder = StatsRecorder::new(directory.path().join("stats.db")).unwrap();
    assert_eq!(recorder.count().unwrap(), 0);
    assert!(
        recorder
            .records_by_session("schema-no-stash", None)
            .unwrap()
            .is_empty()
    );
}

#[test]
fn before_model_dry_run_without_a_stash_store_is_recorded() {
    let directory = unopenable_stash_dir();
    // `TOKENLESS_COMPRESSION_ENABLED=0` reaches the runtime as
    // `compression_enabled: false`.
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        compression_enabled: false,
        ..RuntimeConfig::default()
    })
    .unwrap();
    assert!(!runtime.stash_available());
    assert!(runtime.stats_available());

    let request = long_tool_request();
    let attribution = ProtocolAttribution {
        agent_id: "runtime-test".to_string(),
        session_id: Some("schema-no-stash-dry-run".to_string()),
        tool_use_id: None,
    };
    let response = runtime.before_model(&request, &attribution).unwrap();
    assert_eq!(response.tools, request.tools);

    // Dry run is measured, so the predicted savings are recorded even
    // without a stash store.
    let recorder = StatsRecorder::new(directory.path().join("stats.db")).unwrap();
    let records = recorder
        .records_by_session("schema-no-stash-dry-run", None)
        .unwrap();
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].operation, OperationType::CompressSchema);
    assert_eq!(records[0].mode, CompressionMode::DryRun);
    assert!(records[0].after_tokens < records[0].before_tokens);
}

#[test]
fn toon_uses_only_a_smaller_encoding() {
    let input = serde_json::to_string(&serde_json::json!({
        "items": (0..100)
            .map(|index| serde_json::json!({"name": "same", "value": index}))
            .collect::<Vec<_>>()
    }))
    .unwrap();
    let result = compress_toon(&input, true, MIN_TOON_CHARS).unwrap();
    assert!(result.applied());
    assert!(result.after_tokens < result.before_tokens);

    // A tiny payload never reaches the encoder now: the shared
    // minimum-length gate passes it through untouched.
    let tiny = "null";
    let result = compress_toon(tiny, true, MIN_TOON_CHARS).unwrap();
    assert_eq!(result.disposition, Disposition::Passthrough);
    assert_eq!(result.output, tiny);

    // The same tiny payload encodes when the gate is disabled.
    let result = compress_toon(tiny, true, 0).unwrap();
    assert_eq!(result.disposition, Disposition::NoSavings);
    assert_eq!(result.output, tiny);
}

#[test]
fn toon_skips_short_payloads_with_savings() {
    // Uniform rows compress well under TOON, so without the gate this
    // payload would be Applied; the minimum-length check must win.
    let input = serde_json::to_string(&serde_json::json!({
        "items": (0..10)
            .map(|index| serde_json::json!({"name": "same", "value": index}))
            .collect::<Vec<_>>()
    }))
    .unwrap();
    assert!(input.chars().count() < MIN_TOON_CHARS);
    let gated = compress_toon(&input, true, MIN_TOON_CHARS).unwrap();
    assert_eq!(gated.disposition, Disposition::Passthrough);
    assert_eq!(gated.output, input);
    assert_eq!(gated.before_tokens, gated.after_tokens);

    let forced = compress_toon(&input, true, 0).unwrap();
    assert!(forced.applied());
    assert!(forced.after_tokens < forced.before_tokens);
}

#[test]
fn toon_min_chars_boundary_is_inclusive() {
    // Build {"pad":"aaa..."} with exactly MIN_TOON_CHARS characters.
    let overhead = r#"{"pad":""}"#.chars().count();
    let padded = format!(r#"{{"pad":"{}"}}"#, "a".repeat(MIN_TOON_CHARS - overhead));
    assert_eq!(padded.chars().count(), MIN_TOON_CHARS);
    // At exactly the threshold the gate must not fire; the savings
    // comparison alone decides the disposition.
    let result = compress_toon(&padded, true, MIN_TOON_CHARS).unwrap();
    assert_ne!(result.disposition, Disposition::Passthrough);
}

#[test]
fn toon_gate_does_not_skip_json_validation() {
    // Short invalid input must fail with InvalidJson even under the
    // default gate: the gate skips TOON encoding, not JSON validation.
    let error = compress_toon("not json", true, MIN_TOON_CHARS).unwrap_err();
    assert!(matches!(error, RuntimeError::InvalidJson(_)));

    // The same contract holds with the gate disabled.
    let error = compress_toon("not json", true, 0).unwrap_err();
    assert!(matches!(error, RuntimeError::InvalidJson(_)));
}

/// 40 uniform records keyed by ID: the shape TOON spec v4.4 encodes as a
/// keyed tabular map, short enough to win the size comparison where 0.5.0
/// expanded every entry into an indented block longer than compact JSON.
fn keyed_records(ratio: &str) -> String {
    let entries = (0..40)
        .map(|index| {
            let ratio = if index == 3 { ratio } else { "0.5" };
            format!(r#""u{index}":{{"name":"user{index}","active":true,"ratio":{ratio}}}"#)
        })
        .collect::<Vec<_>>()
        .join(",");
    format!(r#"{{"users":{{{entries}}}}}"#)
}

#[test]
fn toon_declines_numbers_it_cannot_retain() {
    // The control proves this shape really does reach TOON, so every
    // rejection below is the numeric gate rather than a size accident.
    let clean = keyed_records("0.5");
    assert!(clean.chars().count() >= MIN_TOON_CHARS);
    let control = compress_toon(&clean, true, MIN_TOON_CHARS).unwrap();
    assert!(control.applied());
    assert!(control.after_tokens < control.before_tokens);

    // `1e-400` underflows, `1.234567890123456789` rounds, and the remaining
    // integer literals exceed `i64`/`u64`. In particular, `serde_json` writes
    // some out-of-range powers of ten back with the same exact decimal value
    // (`10^39` becomes `1e39`), so comparing only those values misses the
    // integer-to-float coercion. `-0.0` and `1e3` survive the scan and are
    // caught only by the decode round trip: TOON writes them as `0` and
    // `1000`, losing the sign and the float type.
    for ratio in [
        "1e-400",
        "-0",
        "-0.0",
        "1e3",
        "1.234567890123456789",
        "18446744073709551616",
        "18446744073709551617",
        "18446744073709552000",
        "100000000000000000000",
        "1000000000000000000000000000000000000000",
        "-1000000000000000000000000000000000000000",
        "-9223372036854775809",
        "-9223372036854776000",
    ] {
        let input = keyed_records(ratio);
        let result = compress_toon(&input, true, MIN_TOON_CHARS).unwrap();
        assert_eq!(
            result.disposition,
            Disposition::Passthrough,
            "ratio {ratio} must not be encoded"
        );
        assert_eq!(result.output, input, "ratio {ratio} must survive verbatim");
        assert_eq!(
            result.compressed_output, input,
            "ratio {ratio} must not report a candidate"
        );
        assert_eq!(result.before_tokens, result.after_tokens, "ratio {ratio}");
    }
}

#[test]
fn toon_declines_repeated_json_members_even_in_dry_run() {
    let clean = keyed_records("0.5");
    assert!(compress_toon(&clean, true, 0).unwrap().applied());
    let input = clean.replacen(
        r#""active":true"#,
        r#""active":false,"\u0061ctive":true"#,
        1,
    );
    for compression_enabled in [false, true] {
        let result = compress_toon(&input, compression_enabled, 0).unwrap();
        assert_eq!(result.disposition, Disposition::Passthrough);
        assert_eq!(result.output, input);
        assert_eq!(result.compressed_output, input);
        assert_eq!(result.before_tokens, result.after_tokens);
    }
    assert!(matches!(
        compress_toon(r#"{"code":1,"code":}"#, true, 0),
        Err(RuntimeError::InvalidJson(_))
    ));
}

#[test]
fn toon_retains_in_range_integer_boundaries() {
    for literal in [
        "9007199254740993",
        "18446744073709551615",
        "-9223372036854775808",
    ] {
        let input = keyed_records(literal);
        let result = compress_toon(&input, true, MIN_TOON_CHARS).unwrap();
        assert!(result.applied(), "integer {literal} should still encode");
        let decoded: serde_json::Value =
            toon_format::decode_default(&result.output).expect("valid TOON output");
        assert_eq!(
            decoded,
            serde_json::from_str::<serde_json::Value>(&input).unwrap()
        );
    }
}

#[test]
fn toon_numeric_gate_also_governs_dry_run() {
    // Dry run predicts what an enabled run would emit, so a payload the
    // gate declines must not be booked as a predicted saving either.
    let input = keyed_records("1e-400");
    let result = compress_toon(&input, false, MIN_TOON_CHARS).unwrap();
    assert_eq!(result.disposition, Disposition::Passthrough);
    assert_eq!(result.output, input);
    assert_eq!(result.compressed_output, input);
}

#[test]
fn toon_numeric_gate_ignores_the_length_override() {
    // `min_toon_chars = 0` opts out of the length gate only. A caller
    // asking for short payloads to be encoded still gets exact numbers.
    let input = r#"{"a":[1e-400,1e-400,1e-400]}"#;
    let result = compress_toon(input, true, 0).unwrap();
    assert_eq!(result.disposition, Disposition::Passthrough);
    assert_eq!(result.output, input);
}

#[test]
fn invalid_explicit_data_dir_is_rejected() {
    let error = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(PathBuf::from("relative")),
        ..RuntimeConfig::default()
    })
    .err()
    .expect("relative state directory must fail");
    assert!(matches!(error, RuntimeError::InvalidStatePath(_)));
}

#[cfg(unix)]
#[test]
fn sqlite_open_failure_remains_fail_open() {
    use std::os::unix::fs::PermissionsExt;

    let directory = tempfile::tempdir().unwrap();
    std::fs::set_permissions(directory.path(), std::fs::Permissions::from_mode(0o500)).unwrap();
    // Directory mode bits do not constrain euid 0; skip rather than
    // asserting a permission failure that cannot happen as root.
    if std::fs::File::create(directory.path().join(".probe")).is_ok() {
        std::fs::set_permissions(directory.path(), std::fs::Permissions::from_mode(0o700)).unwrap();
        return;
    }
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: false,
        ..RuntimeConfig::default()
    })
    .unwrap();
    std::fs::set_permissions(directory.path(), std::fs::Permissions::from_mode(0o700)).unwrap();
    assert!(!runtime.stash_available());
    assert!(runtime.stash_error().is_some());

    let input = long_response();
    let result = runtime
        .compress_response(
            &input,
            &CompressOptions {
                truncate_arrays_at: Some(2),
                require_reversible: true,
                ..CompressOptions::default()
            },
            &Attribution::new("test"),
        )
        .unwrap();
    assert_eq!(result.output, input);
}

#[test]
fn retrieve_recorded_logs_each_store_outcome() {
    let directory = tempfile::tempdir().unwrap();
    let recorder = StatsRecorder::new(directory.path().join("stats.db")).unwrap();
    let store = InMemoryStore::new();
    let write = store.stash("recorded payload").unwrap();

    let payload = retrieve_recorded(&store, &write.key, Some(&recorder), "cli").unwrap();
    assert_eq!(payload, "recorded payload");
    let miss = retrieve_recorded(&store, &"0".repeat(24), Some(&recorder), "mcp");
    assert!(matches!(miss, Err(RuntimeError::StashEntryNotFound { .. })));

    struct FailingRetrieve;
    impl StashStore for FailingRetrieve {
        fn stash(&self, _payload: &str) -> Result<tokenless_ccr::StashWrite, StashError> {
            unreachable!()
        }
        fn retrieve(&self, _hash: &str) -> Result<Option<String>, StashError> {
            Err(StashError::Backend("simulated".to_string()))
        }
        fn len(&self) -> usize {
            0
        }
        fn evict_expired(&self) -> Result<usize, StashError> {
            Ok(0)
        }
        fn delete(&self, _hash: &str, _generation: u64) -> Result<bool, StashError> {
            Ok(false)
        }
    }
    let error = retrieve_recorded(&FailingRetrieve, &write.key, Some(&recorder), "embedded");
    assert!(matches!(error, Err(RuntimeError::StashRetrieve(_))));

    // Invalid input never reaches the store: no event.
    let invalid = retrieve_recorded(&store, "not-a-hash", Some(&recorder), "cli");
    assert!(matches!(invalid, Err(RuntimeError::InvalidHash { .. })));

    let totals = recorder.retrieve_totals().unwrap();
    assert_eq!(totals.hits, 1);
    assert_eq!(totals.misses, 1);
    assert_eq!(totals.errors, 1);
    assert!(totals.retrieved_tokens > 0);
}

static RUNTIME_RETENTION_ENV_MUTEX: std::sync::Mutex<()> = std::sync::Mutex::new(());

struct RuntimeRetentionGuard {
    _lock: std::sync::MutexGuard<'static, ()>,
    _dir: tempfile::TempDir,
    config_path: PathBuf,
    prev_retention: Option<std::ffi::OsString>,
    prev_text_retention: Option<std::ffi::OsString>,
}

impl RuntimeRetentionGuard {
    fn new(
        config_json: &str,
        retention_env: Option<&str>,
        text_retention_env: Option<&str>,
    ) -> Self {
        let lock = RUNTIME_RETENTION_ENV_MUTEX
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let dir = tempfile::tempdir().unwrap();
        let config_path = dir.path().join("config.json");
        std::fs::write(&config_path, config_json).unwrap();
        TokenlessConfig::override_config_path_for_tests(Some(config_path.clone()));
        let prev_retention = std::env::var_os("TOKENLESS_STATS_RETENTION_DAYS");
        let prev_text_retention = std::env::var_os("TOKENLESS_STATS_TEXT_RETENTION_DAYS");
        unsafe {
            match retention_env {
                Some(value) => std::env::set_var("TOKENLESS_STATS_RETENTION_DAYS", value),
                None => std::env::remove_var("TOKENLESS_STATS_RETENTION_DAYS"),
            }
            match text_retention_env {
                Some(value) => std::env::set_var("TOKENLESS_STATS_TEXT_RETENTION_DAYS", value),
                None => std::env::remove_var("TOKENLESS_STATS_TEXT_RETENTION_DAYS"),
            }
        }
        Self {
            _lock: lock,
            _dir: dir,
            config_path,
            prev_retention,
            prev_text_retention,
        }
    }
}

impl Drop for RuntimeRetentionGuard {
    fn drop(&mut self) {
        TokenlessConfig::override_config_path_for_tests(None);
        unsafe {
            match &self.prev_retention {
                Some(value) => std::env::set_var("TOKENLESS_STATS_RETENTION_DAYS", value),
                None => std::env::remove_var("TOKENLESS_STATS_RETENTION_DAYS"),
            }
            match &self.prev_text_retention {
                Some(value) => std::env::set_var("TOKENLESS_STATS_TEXT_RETENTION_DAYS", value),
                None => std::env::remove_var("TOKENLESS_STATS_TEXT_RETENTION_DAYS"),
            }
        }
        let _ = &self.config_path;
    }
}

fn seed_aged_stats_rows(stats_path: &Path) -> (i64, i64) {
    let nanos_per_day: i64 = 86_400 * 1_000_000_000;
    let recorder = StatsRecorder::new(stats_path).unwrap();
    let expired_id = recorder
        .record(
            &StatsRecord::new(
                OperationType::CompressResponse,
                "seed".to_string(),
                1000,
                250,
                400,
                100,
            )
            .with_text("expired-before".to_string(), "expired-after".to_string()),
        )
        .unwrap();
    let mid_id = recorder
        .record(
            &StatsRecord::new(
                OperationType::CompressResponse,
                "seed".to_string(),
                1000,
                250,
                400,
                100,
            )
            .with_text("mid-before".to_string(), "mid-after".to_string()),
        )
        .unwrap();
    drop(recorder);

    let conn = rusqlite::Connection::open(stats_path).unwrap();
    conn.execute(
        "UPDATE stats SET timestamp_ns = timestamp_ns - ?1 WHERE id = ?2",
        rusqlite::params![45 * nanos_per_day, expired_id],
    )
    .unwrap();
    conn.execute(
        "UPDATE stats SET timestamp_ns = timestamp_ns - ?1 WHERE id = ?2",
        rusqlite::params![15 * nanos_per_day, mid_id],
    )
    .unwrap();
    (expired_id, mid_id)
}

#[test]
fn runtime_applies_default_stats_retention_on_sampled_writes() {
    let _guard = RuntimeRetentionGuard::new("{}", None, None);
    let directory = tempfile::tempdir().unwrap();
    let stats_path = directory.path().join("stats.db");
    let (expired_id, mid_id) = seed_aged_stats_rows(&stats_path);

    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        ..RuntimeConfig::default()
    })
    .unwrap();
    let input = serde_json::to_string(&serde_json::json!({
        "tail": "世界".repeat(300)
    }))
    .unwrap();
    let options = CompressOptions {
        truncate_strings_at: Some(tokenless_ccr::truncation_suffix_char_len() + 16),
        require_reversible: true,
        ..CompressOptions::default()
    };
    let total_runtime_writes = (StatsRecorder::AUTO_RETENTION_INTERVAL - 2) as usize;
    for _ in 0..total_runtime_writes {
        let result = runtime
            .compress_response(&input, &options, &Attribution::new("retention-test"))
            .unwrap();
        assert!(result.applied());
    }

    let reopened = StatsRecorder::new(&stats_path).unwrap();
    assert!(reopened.record_by_id(expired_id).unwrap().is_none());
    let mid = reopened.record_by_id(mid_id).unwrap().unwrap();
    assert!(mid.before_text.is_none());
    assert!(mid.after_text.is_none());
    assert_eq!(mid.before_tokens, 250);
    assert_eq!(mid.after_tokens, 100);
    assert_eq!(
        reopened.count().unwrap(),
        (StatsRecorder::AUTO_RETENTION_INTERVAL - 1) as usize
    );
}

#[test]
fn runtime_honors_explicitly_disabled_retention_policy() {
    for (config_json, retention_env, text_retention_env) in [
        ("{}", Some("0"), Some("0")),
        (
            r#"{"stats_retention_days":0,"stats_text_retention_days":0}"#,
            None,
            None,
        ),
    ] {
        let _guard = RuntimeRetentionGuard::new(config_json, retention_env, text_retention_env);
        let directory = tempfile::tempdir().unwrap();
        let stats_path = directory.path().join("stats.db");
        let (expired_id, mid_id) = seed_aged_stats_rows(&stats_path);

        let runtime = TokenlessRuntime::new(RuntimeConfig {
            data_dir: Some(directory.path().to_path_buf()),
            stats_enabled: true,
            ..RuntimeConfig::default()
        })
        .unwrap();
        let input = serde_json::to_string(&serde_json::json!({
            "tail": "世界".repeat(300)
        }))
        .unwrap();
        let options = CompressOptions {
            truncate_strings_at: Some(tokenless_ccr::truncation_suffix_char_len() + 16),
            require_reversible: true,
            ..CompressOptions::default()
        };
        let total_runtime_writes = (StatsRecorder::AUTO_RETENTION_INTERVAL - 2) as usize;
        for _ in 0..total_runtime_writes {
            let result = runtime
                .compress_response(
                    &input,
                    &options,
                    &Attribution::new("retention-disabled-test"),
                )
                .unwrap();
            assert!(result.applied());
        }

        let reopened = StatsRecorder::new(&stats_path).unwrap();
        let expired = reopened.record_by_id(expired_id).unwrap().unwrap();
        assert_eq!(expired.before_text.as_deref(), Some("expired-before"));
        assert_eq!(expired.after_text.as_deref(), Some("expired-after"));
        let mid = reopened.record_by_id(mid_id).unwrap().unwrap();
        assert_eq!(mid.before_text.as_deref(), Some("mid-before"));
        assert_eq!(mid.after_text.as_deref(), Some("mid-after"));
        assert_eq!(
            reopened.count().unwrap(),
            StatsRecorder::AUTO_RETENTION_INTERVAL as usize
        );
    }
}

#[test]
fn runtime_post_tool_honors_exclude_commands() {
    let directory = tempfile::tempdir().unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: false,
        exclude_commands: vec!["custom-cli".to_string(), "cargo xtask".to_string()],
        ..RuntimeConfig::default()
    })
    .unwrap();
    let payload = serde_json::to_string_pretty(
        &(0..30)
            .map(|i| serde_json::json!({"index": i, "payload": "x".repeat(40)}))
            .collect::<Vec<_>>(),
    )
    .unwrap();
    let attribution = ProtocolAttribution {
        agent_id: "runtime-test".to_string(),
        session_id: Some("exclude-session".to_string()),
        tool_use_id: Some("call-1".to_string()),
    };
    let excluded = runtime
        .post_tool(
            &PostToolRequest {
                result_kind: ResultKind::Tool,
                tool_name: "Bash".to_string(),
                content: payload.clone(),
                status: ToolResultStatus::Success,
                content_origin: ContentOrigin::CommandOutput,
                output_optimization: OutputOptimization::None,
                command: Some("timeout 10 custom-cli --json".to_string()),
                capabilities: PostToolCapabilities {
                    replace_output: true,
                    recovery: tokenless_protocol::RecoveryMethod::Shell,
                    replace_with_text: true,
                },
                exit_code: None,
                stderr: None,
                original_command: None,
                cwd: None,
            },
            &attribution,
        )
        .unwrap();
    assert_eq!(excluded.disposition, Disposition::Passthrough);
    assert_eq!(excluded.output, payload);
    assert!(excluded.applied_operations.is_empty());

    let compressed = runtime
        .post_tool(
            &PostToolRequest {
                result_kind: ResultKind::Tool,
                tool_name: "Bash".to_string(),
                content: payload.clone(),
                status: ToolResultStatus::Success,
                content_origin: ContentOrigin::CommandOutput,
                output_optimization: OutputOptimization::None,
                command: Some("other-cli --json".to_string()),
                capabilities: PostToolCapabilities {
                    replace_output: true,
                    recovery: tokenless_protocol::RecoveryMethod::Shell,
                    replace_with_text: true,
                },
                exit_code: None,
                stderr: None,
                original_command: None,
                cwd: None,
            },
            &attribution,
        )
        .unwrap();
    assert_eq!(compressed.disposition, Disposition::Applied);
    assert!(compressed.output.len() < payload.len());
}

#[test]
fn artifact_kind_maps_each_stash_producing_operation_and_skips_lossless_prefixes() {
    let stash_ops = [
        (AppliedOperation::SchemaCompression, "schema_compression"),
        (AppliedOperation::BuildLogReduction, "build_log_reduction"),
        (
            AppliedOperation::TabularRowReduction,
            "tabular_row_reduction",
        ),
        (AppliedOperation::DiffReduction, "diff_reduction"),
        (AppliedOperation::HtmlExtraction, "html_extraction"),
        (
            AppliedOperation::BrowserSnapshotReduction,
            "browser_snapshot_reduction",
        ),
        (
            AppliedOperation::JsonRecordReduction,
            "json_record_reduction",
        ),
        (AppliedOperation::JsonTruncation, "json_truncation"),
    ];
    for (operation, expected) in stash_ops {
        assert_eq!(
            artifact_kind_for_operations(&[operation]),
            expected,
            "single operation {operation:?}"
        );
    }

    assert_eq!(
        artifact_kind_for_operations(&[
            AppliedOperation::TerminalCleanup,
            AppliedOperation::BuildLogReduction,
        ]),
        "build_log_reduction"
    );
    assert_eq!(
        artifact_kind_for_operations(&[
            AppliedOperation::TabularCompaction,
            AppliedOperation::JsonTruncation,
        ]),
        "json_truncation"
    );
    assert_eq!(
        artifact_kind_for_operations(&[
            AppliedOperation::JsonCleanup,
            AppliedOperation::HtmlExtraction,
        ]),
        "html_extraction"
    );
    assert_eq!(
        artifact_kind_for_operations(&[
            AppliedOperation::JsonRecordReduction,
            AppliedOperation::JsonTruncation,
            AppliedOperation::Toon,
        ]),
        "json_record_reduction"
    );
    assert_eq!(
        artifact_kind_for_operations(&[AppliedOperation::Toon]),
        "toon"
    );
    assert!(!is_stash_producing_operation(
        AppliedOperation::VcsStatusReduction
    ));
    assert_eq!(
        artifact_kind_for_operations(&[AppliedOperation::VcsStatusReduction]),
        "vcs_status_reduction"
    );
    assert_eq!(artifact_kind_for_operations(&[]), "unknown");
}

#[test]
fn runtime_records_accurate_artifact_kind_for_each_stash_domain() {
    let directory = tempfile::tempdir().unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        ..RuntimeConfig::default()
    })
    .unwrap();

    let artifact_kinds_for_session = |session_id: &str| -> Vec<String> {
        let connection = rusqlite::Connection::open(directory.path().join("stats.db")).unwrap();
        let mut stmt = connection
            .prepare(
                "SELECT a.compressor_id
                 FROM compression_artifacts a
                 JOIN stats s ON s.id = a.stats_id
                 WHERE s.session_id = ?1
                 ORDER BY a.hash",
            )
            .unwrap();
        stmt.query_map([session_id], |row| row.get::<_, String>(0))
            .unwrap()
            .collect::<Result<Vec<_>, _>>()
            .unwrap()
    };

    // 1. BeforeModel -> schema_compression
    let schema_response = runtime
        .before_model(
            &long_tool_request(),
            &ProtocolAttribution {
                agent_id: "runtime-test".to_owned(),
                session_id: Some("artifact-schema".to_owned()),
                tool_use_id: None,
            },
        )
        .unwrap();
    assert!(!schema_response.visible_markers.is_empty());
    let schema_kinds = artifact_kinds_for_session("artifact-schema");
    assert!(!schema_kinds.is_empty());
    assert!(schema_kinds.iter().all(|kind| kind == "schema_compression"));

    // 2. BuildLog (with ANSI SGR prefix) -> build_log_reduction
    let mut build_log = String::from("\x1b[32m$ cargo build\x1b[0m\n");
    for index in 0..30 {
        build_log.push_str(&format!(
            "\x1b[32m   Compiling\x1b[0m package-{index:03} v0.1.{index} with extended progress output\n"
        ));
    }
    build_log.push_str("    Finished `dev` profile [unoptimized] target(s) in 1.2s\n");

    // 3. Diff -> diff_reduction
    let mut diff = String::from(
        "diff --git a/src/lib.rs b/src/lib.rs\n\
         index 1111111..2222222 100644\n\
         --- a/src/lib.rs\n\
         +++ b/src/lib.rs\n\
         @@ -1,41 +1,41 @@\n",
    );
    for index in 0..20 {
        diff.push_str(&format!(
            " unchanged_context_before_line_{index:02}(); // padding to exceed minimum token savings\n"
        ));
    }
    diff.push_str("-let old_value = compute_before();\n+let new_value = compute_after();\n");
    for index in 0..20 {
        diff.push_str(&format!(
            " unchanged_context_after_line_{index:02}(); // padding to exceed minimum token savings\n"
        ));
    }

    // 4. Standalone HTML page -> html_extraction
    let nav_links: String = (0..20)
        .map(|i| format!("<a href=\"/section-{i}\">Navigation section item {i}</a>"))
        .collect();
    let html_page = format!(
        "<!doctype html><html><head><title>Status Report</title>\
         <style>body {{ color: #222; font-family: sans-serif; }}</style>\
         <script>window.__BOOT__ = {{\"token\":\"ignored\"}};</script></head>\
         <body><nav>{nav_links}</nav><main><h1>Deployment Status</h1>\
         <p>All services are healthy and serving traffic normally.</p></main>\
         <footer><p>Copyright 2026 Example Corporation. All rights reserved.</p></footer></body></html>"
    );

    // 5. Embedded HTML inside JSON -> html_extraction
    let embedded_html = serde_json::to_string(&serde_json::json!({
        "id": 1,
        "body": "<div style=\"font-family: Arial, sans-serif; color: #333333\">\
                 <p style=\"margin: 0 0 8px 0\"><span style=\"font-weight: normal\">\
                 Approve the deployment before</span> <strong>2026-12-01</strong>.</p>\
                 <ul style=\"padding-left: 16px; margin: 0\"><li style=\"margin: 0\">\
                 <a href=\"https://example.com/deploy\" target=\"_blank\" \
                 rel=\"noopener noreferrer\">Reference</a></li></ul></div>"
    }))
    .unwrap();

    // 6. Browser snapshot -> browser_snapshot_reduction
    let mut snapshot_tree = String::from("- navigation [ref=e1]:\n");
    for i in 0..25 {
        snapshot_tree.push_str(&format!(
            "  - link \"Story number {i} with a reasonably long title\" [ref=e{}] [cursor=pointer]:\n    - /url: https://news.example.com/item?id={i}\n",
            i + 2
        ));
    }
    let browser_snapshot = format!(
        "### Page\n- Page URL: https://news.example.com/\n- Page Title: News\n### Snapshot\n```yaml\n{snapshot_tree}\n```"
    );

    // 7. JSON record reduction -> json_record_reduction
    let json_records = serde_json::to_string(
        &(0..40)
            .map(|index| {
                serde_json::json!({
                    "id": index,
                    "message": format!("record-{index}-{}", "x".repeat(80))
                })
            })
            .collect::<Vec<_>>(),
    )
    .unwrap();

    // 8. JSON string truncation -> json_truncation
    let json_truncation = serde_json::to_string(&serde_json::json!({
        "id": 1,
        "blob": "a".repeat(80_000)
    }))
    .unwrap();

    let cases = [
        (
            "artifact-build-log",
            "Bash",
            ContentOrigin::CommandOutput,
            true,
            build_log,
            "build_log_reduction",
        ),
        (
            "artifact-diff",
            "Bash",
            ContentOrigin::CommandOutput,
            true,
            diff,
            "diff_reduction",
        ),
        (
            "artifact-html",
            "WebFetch",
            ContentOrigin::ApiResponse,
            true,
            html_page,
            "html_extraction",
        ),
        (
            "artifact-embedded-html",
            "fetch_record",
            ContentOrigin::ApiResponse,
            false,
            embedded_html,
            "html_extraction",
        ),
        (
            "artifact-browser-snapshot",
            "browser_snapshot",
            ContentOrigin::ApiResponse,
            true,
            browser_snapshot,
            "browser_snapshot_reduction",
        ),
        (
            "artifact-json-records",
            "api",
            ContentOrigin::ApiResponse,
            false,
            json_records,
            "json_record_reduction",
        ),
        (
            "artifact-json-truncation",
            "Bash",
            ContentOrigin::CommandOutput,
            true,
            json_truncation,
            "json_truncation",
        ),
    ];

    for (session_id, tool_name, content_origin, replace_with_text, content, expected_kind) in cases
    {
        let response = runtime
            .post_tool(
                &PostToolRequest {
                    result_kind: ResultKind::Tool,
                    tool_name: tool_name.to_owned(),
                    content,
                    status: ToolResultStatus::Success,
                    content_origin,
                    command: None,
                    output_optimization: OutputOptimization::None,
                    capabilities: PostToolCapabilities {
                        replace_output: true,
                        recovery: tokenless_protocol::RecoveryMethod::Shell,
                        replace_with_text,
                    },
                    exit_code: None,
                    stderr: None,
                    original_command: None,
                    cwd: None,
                },
                &ProtocolAttribution {
                    agent_id: "runtime-test".to_owned(),
                    session_id: Some(session_id.to_owned()),
                    tool_use_id: Some(format!("call-{session_id}")),
                },
            )
            .unwrap();
        assert_eq!(
            response.disposition,
            Disposition::Applied,
            "session {session_id}"
        );
        assert!(
            !response.stash_keys.is_empty(),
            "session {session_id} should emit stash keys"
        );
        let kinds = artifact_kinds_for_session(session_id);
        assert_eq!(
            kinds.len(),
            response.stash_keys.len(),
            "session {session_id} artifact row count"
        );
        assert!(
            kinds.iter().all(|kind| kind == expected_kind),
            "session {session_id}: expected {expected_kind}, got {kinds:?}"
        );
    }
}

#[test]
fn runtime_vcs_status_applies_losslessly_and_kill_switch_gates_wire_values() {
    let directory = tempfile::tempdir().unwrap();
    let enabled = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        ..RuntimeConfig::default()
    })
    .unwrap();
    let disabled = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: false,
        vcs_status_enabled: false,
        ..RuntimeConfig::default()
    })
    .unwrap();

    let status = "\
On branch main
Your branch is ahead of 'origin/main' by 1 commit.
  (use \"git push\" to publish your local commits)

Changes not staged for commit:
  (use \"git add <file>...\" to update what will be committed)
  (use \"git restore <file>...\" to discard changes in working directory)
\tmodified:   crates/tokenless-runtime/src/entry.rs
\tmodified:   crates/tokenless-runtime/src/lib.rs
\tmodified:   crates/tokenless-runtime/src/tests.rs

no changes added to commit (use \"git add\" and/or \"git commit -a\")
";
    let request = PostToolRequest {
        result_kind: ResultKind::Tool,
        tool_name: "Bash".to_owned(),
        content: status.to_owned(),
        status: ToolResultStatus::Success,
        content_origin: ContentOrigin::CommandOutput,
        command: Some("git status".to_owned()),
        output_optimization: OutputOptimization::None,
        capabilities: PostToolCapabilities {
            replace_output: true,
            recovery: tokenless_protocol::RecoveryMethod::None,
            replace_with_text: true,
        },
        exit_code: None,
        stderr: None,
        original_command: None,
        cwd: None,
    };
    let attribution = ProtocolAttribution {
        agent_id: "runtime-test".to_owned(),
        session_id: Some("vcs-status-runtime".to_owned()),
        tool_use_id: Some("call-vcs-status".to_owned()),
    };

    let applied = enabled.post_tool(&request, &attribution).unwrap();
    assert_eq!(applied.disposition, Disposition::Applied);
    assert_eq!(
        applied.content_type,
        Some(tokenless_protocol::ContentType::VcsStatus)
    );
    assert_eq!(
        applied.applied_operations,
        [AppliedOperation::VcsStatusReduction]
    );
    assert_eq!(
        applied.recoverability,
        tokenless_protocol::Recoverability::Lossless
    );
    assert!(applied.stash_keys.is_empty());
    assert!(
        applied
            .output
            .contains("M crates/tokenless-runtime/src/{entry.rs,lib.rs,tests.rs}")
    );

    let gated = disabled.post_tool(&request, &attribution).unwrap();
    assert_eq!(gated.disposition, Disposition::Passthrough);
    assert_eq!(
        gated.content_type,
        Some(tokenless_protocol::ContentType::PlainText)
    );
    assert!(gated.applied_operations.is_empty());
    assert_eq!(gated.output, status);
}

#[test]
fn runtime_vcs_log_applies_stage2_with_artifact_attribution_and_kill_switch() {
    let directory = tempfile::tempdir().unwrap();
    let enabled = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        ..RuntimeConfig::default()
    })
    .unwrap();
    let disabled = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: false,
        vcs_log_enabled: false,
        ..RuntimeConfig::default()
    })
    .unwrap();

    let log: String = (0..12)
        .map(|i| {
            format!(
                concat!(
                    "commit {i:040x}\n",
                    "Author: Alice Developer <alice@example.com>\n",
                    "Date:   Tue Dec {day} 14:51:40 2026 +0800\n",
                    "\n",
                    "    feat(tokenless): commit summary number {i}\n",
                    "    \n",
                    "    Long rationale paragraph explaining the invariants checked by this change\n",
                    "    and why callers can rely on lossless fallback when recovery is unavailable.\n",
                    "    \n",
                    "    Additional verification context covering colored output, CRLF endings,\n",
                    "    and byte-exact Stash recovery across all supported CLI and SDK adapters.\n",
                    "    \n",
                    "    Signed-off-by: Alice Developer <alice@example.com>\n",
                    "\n",
                    " crates/tokenless-compressors/src/vcs/log.rs | 40 +++++++++---\n",
                    " 1 file changed, 30 insertions(+), 10 deletions(-)\n"
                ),
                i = i,
                day = 1 + i,
            )
        })
        .collect::<Vec<_>>()
        .join("\n");

    let request = PostToolRequest {
        result_kind: ResultKind::Tool,
        tool_name: "Bash".to_owned(),
        content: log.clone(),
        status: ToolResultStatus::Success,
        content_origin: ContentOrigin::CommandOutput,
        command: Some("git log -n 12 --stat".to_owned()),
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
    };
    let attribution = ProtocolAttribution {
        agent_id: "runtime-test".to_owned(),
        session_id: Some("vcs-log-runtime".to_owned()),
        tool_use_id: Some("call-vcs-log".to_owned()),
    };

    let applied = enabled.post_tool(&request, &attribution).unwrap();
    assert_eq!(applied.disposition, Disposition::Applied);
    assert_eq!(
        applied.content_type,
        Some(tokenless_protocol::ContentType::VcsLog)
    );
    assert_eq!(
        applied.applied_operations,
        [AppliedOperation::VcsLogReduction]
    );
    assert_eq!(
        applied.recoverability,
        tokenless_protocol::Recoverability::Retrievable
    );
    assert_eq!(applied.stash_keys.len(), 1);
    assert!(
        applied
            .output
            .contains("crates/tokenless-compressors/src/vcs/log.rs (40)")
    );
    let retrieved = enabled.retrieve(&applied.stash_keys[0]).unwrap();
    assert_eq!(retrieved, log);

    let db = rusqlite::Connection::open(directory.path().join("stats.db")).unwrap();
    let kind: String = db
        .query_row(
            "SELECT compressor_id FROM compression_artifacts WHERE hash = ?1",
            [&applied.stash_keys[0]],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(kind, "vcs_log_reduction");

    let gated = disabled.post_tool(&request, &attribution).unwrap();
    assert_eq!(gated.disposition, Disposition::Passthrough);
    assert_eq!(
        gated.content_type,
        Some(tokenless_protocol::ContentType::PlainText)
    );
    assert!(gated.applied_operations.is_empty());
    assert_eq!(gated.output, log);
}

#[test]
fn concurrent_sessions_and_retrieve_bypass_cover_embedded_mixed_json() {
    let directory = tempfile::tempdir().unwrap();
    let cargo_log = |label: &str| {
        let mut log = String::new();
        for idx in 1..=32 {
            let _ = std::fmt::Write::write_fmt(
                &mut log,
                format_args!("   Compiling {label}-pkg-{idx:02} v0.3.{idx} (/work/{label})\n"),
            );
        }
        let _ = std::fmt::Write::write_fmt(
            &mut log,
            format_args!(
                "error[E0425]: cannot find value `missing_{label}` in this scope\n                 error: could not compile `{label}` (lib) due to 1 previous error\n"
            ),
        );
        log
    };
    let quoted_csv = |label: &str| {
        let mut csv = String::from("\"row_id\",\"tenant\",\"status\",\"unit\"\r\n");
        for idx in 1..=26 {
            let _ = std::fmt::Write::write_fmt(
                &mut csv,
                format_args!("\"{label}-{idx:03}\",\"prod-cluster\",\"healthy\",\"ms\"\r\n"),
            );
        }
        csv
    };
    let html_card = |label: &str| {
        format!(
            "<div style=\"font-family: Arial, sans-serif; color: #333333\">             <p style=\"margin: 0 0 8px 0\"><span style=\"font-weight: normal\">{label}:              verify build status before</span> <strong>2026-12-01</strong>.</p>             <ul style=\"padding-left: 16px; margin: 0\"><li style=\"margin: 0\">             <a href=\"https://example.com/{label}\" target=\"_blank\"              rel=\"noopener noreferrer\">Artifact</a></li></ul></div>"
        )
    };

    let barrier = std::sync::Barrier::new(4);
    std::thread::scope(|scope| {
        for session in 0..4 {
            let (directory, barrier) = (directory.path(), &barrier);
            scope.spawn(move || {
                let runtime = TokenlessRuntime::new(RuntimeConfig {
                    data_dir: Some(directory.to_path_buf()),
                    stats_enabled: true,
                    ..RuntimeConfig::default()
                })
                .unwrap();
                let tag = format!("sess-{session}");
                let attribution = ProtocolAttribution {
                    agent_id: "qwenwork".to_owned(),
                    session_id: Some(tag.clone()),
                    tool_use_id: Some(format!("call-{session}")),
                };
                let shared_log = cargo_log("shared");
                let own_csv = quoted_csv(&tag);
                let own_html = html_card(&tag);
                let own_envelope = serde_json::to_string(&serde_json::json!({
                    "csv": own_csv,
                    "html": own_html,
                }))
                .unwrap();
                let content = serde_json::to_string(&serde_json::json!({
                    "session": session,
                    "stdout": shared_log,
                    "envelope": own_envelope,
                }))
                .unwrap();

                barrier.wait();
                let response = runtime
                    .post_tool(
                        &PostToolRequest {
                            result_kind: ResultKind::Tool,
                            tool_name: "run_pipeline".to_owned(),
                            content: content.clone(),
                            status: ToolResultStatus::Success,
                            content_origin: ContentOrigin::ApiResponse,
                            command: None,
                            output_optimization: OutputOptimization::None,
                            capabilities: PostToolCapabilities {
                                replace_output: true,
                                recovery: tokenless_protocol::RecoveryMethod::Shell,
                                replace_with_text: false,
                            },
                            exit_code: None,
                            stderr: None,
                            original_command: None,
                            cwd: None,
                        },
                        &attribution,
                    )
                    .unwrap();
                assert_eq!(
                    response.applied_operations,
                    [
                        tokenless_protocol::AppliedOperation::HtmlExtraction,
                        tokenless_protocol::AppliedOperation::BuildLogReduction,
                        tokenless_protocol::AppliedOperation::TabularCompaction,
                    ]
                );
                let output: serde_json::Value = serde_json::from_str(&response.output).unwrap();
                assert!(output["envelope"].is_string());
                let inner: serde_json::Value =
                    serde_json::from_str(output["envelope"].as_str().unwrap()).unwrap();

                for (visible_text, expected) in [
                    (output["stdout"].as_str().unwrap(), shared_log),
                    (inner["csv"].as_str().unwrap(), own_csv),
                    (inner["html"].as_str().unwrap(), own_html),
                ] {
                    let hash = tokenless_ccr::recovery_hashes(
                        visible_text,
                        &tokenless_protocol::RecoveryMethod::Shell,
                    )[0];
                    assert!(response.stash_keys.contains(&hash.to_owned()));
                    let restored = runtime
                        .retrieve_authorized(
                            &RetrieveRequest {
                                hash_or_marker: hash.to_owned(),
                                visible_markers: vec![visible_text.to_owned()],
                            },
                            &attribution,
                        )
                        .unwrap();
                    assert_eq!(restored.payload, expected);

                    // Retrieved payloads passed back as `ResultKind::Retrieve` never re-compress.
                    let retrieve_pass = runtime
                        .post_tool(
                            &PostToolRequest {
                                result_kind: ResultKind::Retrieve,
                                tool_name: "Bash".to_owned(),
                                content: restored.payload.clone(),
                                status: ToolResultStatus::Success,
                                content_origin: ContentOrigin::CommandOutput,
                                command: Some(format!("tokenless retrieve {hash}")),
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
                            },
                            &attribution,
                        )
                        .unwrap();
                    assert_eq!(retrieve_pass.disposition, Disposition::Passthrough);
                    assert_eq!(retrieve_pass.output, restored.payload);
                    assert!(retrieve_pass.stash_keys.is_empty());
                }
            });
        }
    });

    let recorder = StatsRecorder::new(directory.path().join("stats.db")).unwrap();
    for session in 0..4 {
        let records = recorder
            .records_by_session(&format!("sess-{session}"), None)
            .unwrap();
        assert_eq!(records.len(), 1);
        assert_eq!(records[0].content_type.as_deref(), Some("json"));
        assert_eq!(
            records[0].applied_operations,
            Some(vec![
                "html_extraction".to_owned(),
                "build_log_reduction".to_owned(),
                "tabular_compaction".to_owned(),
            ])
        );
    }
}

#[test]
fn runtime_exclude_commands_coexists_with_embedded_content_routing() {
    let directory = tempfile::tempdir().unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: false,
        embedded_content_enabled: true,
        exclude_commands: vec!["custom-cli".to_owned(), "cat".to_owned()],
        ..RuntimeConfig::default()
    })
    .unwrap();

    let mut cargo_log = String::new();
    for idx in 1..=32 {
        let _ = std::fmt::Write::write_fmt(
            &mut cargo_log,
            format_args!(
                "   Compiling coexist-pkg-{idx:02} v0.1.{idx} (/work/coexist)
"
            ),
        );
    }
    cargo_log.push_str(
        "error[E0308]: mismatched types
  --> src/lib.rs:9:5
   |
9  |     42
   |     ^^ expected `()`, found integer
error: could not compile `coexist` (lib) due to 1 previous error
",
    );
    let payload = serde_json::json!({
        "status": "failed",
        "stdout": cargo_log,
    })
    .to_string();
    let attribution = ProtocolAttribution {
        agent_id: "runtime-test".to_owned(),
        session_id: Some("coexist-session".to_owned()),
        tool_use_id: Some("call-coexist".to_owned()),
    };
    let make_request = |origin: ContentOrigin, command: Option<&str>| PostToolRequest {
        result_kind: ResultKind::Tool,
        tool_name: "Bash".to_owned(),
        content: payload.clone(),
        status: ToolResultStatus::Success,
        content_origin: origin,
        output_optimization: OutputOptimization::None,
        command: command.map(str::to_owned),
        capabilities: PostToolCapabilities {
            replace_output: true,
            recovery: tokenless_protocol::RecoveryMethod::Shell,
            replace_with_text: false,
        },
        exit_code: None,
        stderr: None,
        original_command: None,
        cwd: None,
    };

    // Excluded CommandOutput and FileRead (both refined from CommandOutput and explicit FileRead)
    // bypass the PostTool pipeline before embedded JSON routing or Stash writes.
    for (origin, cmd) in [
        (
            ContentOrigin::CommandOutput,
            Some("timeout 10 custom-cli --json"),
        ),
        (ContentOrigin::CommandOutput, Some("cat build-report.json")),
        (ContentOrigin::FileRead, Some("cat build-report.json")),
    ] {
        let excluded = runtime
            .post_tool(&make_request(origin, cmd), &attribution)
            .unwrap();
        assert_eq!(excluded.disposition, Disposition::Passthrough);
        assert_eq!(excluded.output, payload);
        assert!(excluded.applied_operations.is_empty());
        assert!(excluded.stash_keys.is_empty());
    }

    // Non-excluded commands on CommandOutput/FileRead and ApiResponse (even with an excluded
    // command string attached) still route embedded JSON values via embedded_content_enabled.
    for (origin, cmd) in [
        (ContentOrigin::CommandOutput, Some("other-cli --json")),
        (
            ContentOrigin::FileRead,
            Some("head -n 200 build-report.json"),
        ),
        (ContentOrigin::ApiResponse, Some("custom-cli --json")),
    ] {
        let routed = runtime
            .post_tool(&make_request(origin, cmd), &attribution)
            .unwrap();
        assert_eq!(routed.disposition, Disposition::Applied);
        assert_eq!(
            routed.applied_operations,
            [tokenless_protocol::AppliedOperation::BuildLogReduction]
        );
        assert_eq!(routed.stash_keys.len(), 1);
        let parsed: serde_json::Value = serde_json::from_str(&routed.output).unwrap();
        assert!(
            parsed["stdout"]
                .as_str()
                .unwrap()
                .starts_with("[Build log reduced; ")
        );
    }
}

#[test]
fn artifact_kind_covers_embedded_tabular_and_build_log_json_operations() {
    assert_eq!(
        artifact_kind_for_operations(&[
            AppliedOperation::JsonCleanup,
            AppliedOperation::TabularCompaction,
        ]),
        "tabular_compaction"
    );
    assert_eq!(
        artifact_kind_for_operations(&[
            AppliedOperation::TerminalCleanup,
            AppliedOperation::TabularCompaction,
        ]),
        "tabular_compaction"
    );
    assert_eq!(
        artifact_kind_for_operations(&[
            AppliedOperation::TabularCompaction,
            AppliedOperation::JsonTruncation,
        ]),
        "json_truncation"
    );

    let directory = tempfile::tempdir().unwrap();
    let runtime = TokenlessRuntime::new(RuntimeConfig {
        data_dir: Some(directory.path().to_path_buf()),
        stats_enabled: true,
        ..RuntimeConfig::default()
    })
    .unwrap();

    let mut quoted_csv = String::from("\"row_id\",\"tenant\",\"status\",\"unit\"\r\n");
    for idx in 1..=26 {
        let _ = std::fmt::Write::write_fmt(
            &mut quoted_csv,
            format_args!("\"row-{idx:03}\",\"prod-cluster\",\"healthy\",\"ms\"\r\n"),
        );
    }
    let tabular_payload = serde_json::to_string_pretty(&serde_json::json!({
        "export": quoted_csv,
    }))
    .unwrap();
    let tabular_resp = runtime
        .post_tool(
            &PostToolRequest {
                result_kind: ResultKind::Tool,
                tool_name: "export_report".to_owned(),
                content: tabular_payload,
                status: ToolResultStatus::Success,
                content_origin: ContentOrigin::ApiResponse,
                command: None,
                output_optimization: OutputOptimization::None,
                capabilities: PostToolCapabilities {
                    replace_output: true,
                    recovery: tokenless_protocol::RecoveryMethod::Shell,
                    replace_with_text: false,
                },
                exit_code: None,
                stderr: None,
                original_command: None,
                cwd: None,
            },
            &ProtocolAttribution {
                agent_id: "runtime-test".to_owned(),
                session_id: Some("artifact-embedded-tabular".to_owned()),
                tool_use_id: Some("call-embedded-tabular".to_owned()),
            },
        )
        .unwrap();
    assert_eq!(tabular_resp.disposition, Disposition::Applied);
    assert_eq!(
        tabular_resp.applied_operations,
        [AppliedOperation::TabularCompaction]
    );
    assert_eq!(tabular_resp.stash_keys.len(), 1);

    let mut vitest_log = String::from(" RUN  v3.2.4 /workspace/app\n\n");
    for idx in 1..=26 {
        let _ = std::fmt::Write::write_fmt(
            &mut vitest_log,
            format_args!(" ✓ src/spec-{idx:02}.test.ts (5 tests) 12ms\n"),
        );
    }
    vitest_log.push_str(concat!(
        " ❯ src/auth.test.ts (2 tests | 1 failed) 18ms\n",
        "   × src/auth.test.ts > rejects expired token\n",
        "\n",
        "⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯\n",
        "\n",
        " FAIL  src/auth.test.ts > rejects expired token\n",
        "AssertionError: expected 401 to be 200\n",
        " ❯ src/auth.test.ts:42:17\n",
        "\n",
        " Test Files  1 failed | 26 passed (27)\n",
        "      Tests  1 failed | 131 passed (132)\n",
        "   Start at  10:00:00\n",
        "   Duration  1.58s (transform 210ms, setup 0ms, collect 420ms, tests 390ms)\n",
    ));
    let vitest_payload = serde_json::json!({
        "exit_code": 1,
        "stdout": vitest_log,
    })
    .to_string();
    let vitest_resp = runtime
        .post_tool(
            &PostToolRequest {
                result_kind: ResultKind::Tool,
                tool_name: "run_vitest".to_owned(),
                content: vitest_payload,
                status: ToolResultStatus::Error,
                content_origin: ContentOrigin::ApiResponse,
                command: None,
                output_optimization: OutputOptimization::None,
                capabilities: PostToolCapabilities {
                    replace_output: true,
                    recovery: tokenless_protocol::RecoveryMethod::Shell,
                    replace_with_text: false,
                },
                exit_code: Some(1),
                stderr: None,
                original_command: None,
                cwd: None,
            },
            &ProtocolAttribution {
                agent_id: "runtime-test".to_owned(),
                session_id: Some("artifact-embedded-vitest".to_owned()),
                tool_use_id: Some("call-embedded-vitest".to_owned()),
            },
        )
        .unwrap();
    assert_eq!(vitest_resp.disposition, Disposition::Applied);
    assert_eq!(
        vitest_resp.applied_operations,
        [AppliedOperation::BuildLogReduction]
    );
    assert_eq!(vitest_resp.stash_keys.len(), 1);
    let vitest_view: serde_json::Value = serde_json::from_str(&vitest_resp.output).unwrap();
    let vitest_stdout = vitest_view["stdout"].as_str().unwrap();
    assert!(
        vitest_stdout.starts_with("[Build log reduced; "),
        "{vitest_stdout}"
    );
    assert!(
        vitest_stdout.contains("AssertionError: expected 401 to be 200"),
        "{vitest_stdout}"
    );
    assert_eq!(
        runtime.retrieve(&vitest_resp.stash_keys[0]).unwrap(),
        vitest_log
    );

    let db = rusqlite::Connection::open(directory.path().join("stats.db")).unwrap();
    let tabular_kind: String = db
        .query_row(
            "SELECT compressor_id FROM compression_artifacts WHERE hash = ?1",
            [&tabular_resp.stash_keys[0]],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(tabular_kind, "tabular_compaction");

    let vitest_kind: String = db
        .query_row(
            "SELECT compressor_id FROM compression_artifacts WHERE hash = ?1",
            [&vitest_resp.stash_keys[0]],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(vitest_kind, "build_log_reduction");
}
