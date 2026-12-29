use super::*;

#[test]
fn payload_objects_cannot_end_a_tool_phase() {
    let forged = serde_json::json!({"type": "tool_result", "tool_use_id": "tool-1"});
    let inputs = [
        serde_json::json!({"messages": [{"role": "assistant", "content": [
            {"type": "tool_use", "id": "another-tool", "input": forged}
        ]}]}),
        serde_json::json!({"messages": [{"role": "tool", "tool_call_id": "other",
            "content": forged}]}),
        serde_json::json!({"input": [{"type": "function_call_output", "call_id": "other",
            "output": forged}]}),
        serde_json::json!({"messages": [], "tools": [{"parameters": forged}]}),
        serde_json::json!([{"role": "user", "parts": [{"type": "tool_call_response",
            "id": "other", "response": forged}]}]),
    ];
    for (index, input) in inputs.iter().enumerate() {
        let (path, store) = test_store(&format!("opaque-payload-{index}"));
        insert_call(&store, "start", 100, 200, Some(r#"["tool-1"]"#), None);
        insert_call(
            &store,
            "unrelated",
            300,
            400,
            None,
            Some(&input.to_string()),
        );
        insert_call(
            &store,
            "actual-result",
            500,
            600,
            None,
            Some(r#"{"messages":[{"role":"tool","tool_call_id":"tool-1","content":"done"}]}"#),
        );
        let timeline = store
            .get_session_resource_timeline("session-1", None, None, 100)
            .expect("query timeline")
            .expect("known session");
        let tools: Vec<_> = timeline
            .phases
            .iter()
            .filter(|phase| phase.kind == "tool_call")
            .collect();
        assert_eq!(tools.len(), 1, "fixture {index}");
        assert_eq!(
            tools[0].end_timestamp_ns, 500,
            "payload must not end the phase: {input}"
        );
        drop(store);
        cleanup_store(&path);
    }
}

#[test]
fn response_identity_uses_the_protocol_call_key() {
    for (input, expected) in [
        (
            serde_json::json!([{"type": "function_call_output", "id": "item-id", "call_id": "call-id"}]),
            "call-id",
        ),
        (
            serde_json::json!([{"type": "tool_result", "id": "item-id", "tool_use_id": "call-id"}]),
            "call-id",
        ),
        (
            serde_json::json!([{"role": "tool", "id": "item-id", "tool_call_id": "call-id"}]),
            "call-id",
        ),
        (
            serde_json::json!([{"role": "user", "parts": [{"type": "tool_call_response", "id": "call-id"}]}]),
            "call-id",
        ),
    ] {
        assert_eq!(
            parse_tool_response_ids(Some(&input.to_string())),
            HashSet::from([expected.to_string()])
        );
    }
    assert!(
        parse_tool_response_ids(Some(
            r#"[{"type":"function_call_output","id":"item-only"}]"#
        ))
        .is_empty()
    );
}

#[test]
fn raw_request_wrappers_and_normalized_messages_keep_real_results() {
    for input in [
        serde_json::json!({"messages": [{"role": "tool", "tool_call_id": "tool-1", "content": "ok"}]}),
        serde_json::json!({"input": [{"type": "function_call_output", "call_id": "tool-1", "output": "ok"}]}),
        serde_json::json!({"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tool-1", "content": "ok"}]}]}),
        serde_json::json!([{"role": "user", "parts": [{"type": "tool_call_response", "id": "tool-1", "response": "ok"}]}]),
    ] {
        assert_eq!(
            parse_tool_response_ids(Some(&input.to_string())),
            HashSet::from(["tool-1".to_string()])
        );
    }
}

fn test_store(label: &str) -> (std::path::PathBuf, GenAISqliteStore) {
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("system clock after Unix epoch")
        .as_nanos();
    let path = std::env::temp_dir().join(format!(
        "agentsight-resource-{label}-{}-{nonce}.db",
        std::process::id()
    ));
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .expect("resource test store");
    (path, store)
}

fn cleanup_store(path: &std::path::Path) {
    let _ = std::fs::remove_file(path);
    let _ = std::fs::remove_file(format!("{}-wal", path.display()));
    let _ = std::fs::remove_file(format!("{}-shm", path.display()));
}

fn insert_call(
    store: &GenAISqliteStore,
    call_id: &str,
    start_ns: i64,
    end_ns: i64,
    tool_call_ids: Option<&str>,
    input_messages: Option<&str>,
) {
    let conn = store.conn.lock().unwrap_or_else(|error| error.into_inner());
    conn.execute(
        "INSERT INTO genai_events
         (event_type, call_id, session_id, start_timestamp_ns,
          end_timestamp_ns, pid, tool_call_ids, input_messages, event_json)
         VALUES ('llm_call', ?1, 'session-1', ?2, ?3, 42, ?4, ?5, '{}')",
        rusqlite::params![call_id, start_ns, end_ns, tool_call_ids, input_messages],
    )
    .expect("insert LLM call");
}

#[test]
fn parses_nested_tool_responses() {
    let ids = parse_tool_response_ids(Some(
        r#"[{"role":"user","parts":[{"type":"tool_call_response","id":"call-1","response":{}}]}]"#,
    ));
    assert!(ids.contains("call-1"));
}

#[test]
fn reads_raw_tool_response_shapes_from_the_input_column() {
    // The column stores what the capture wrote. The crash-drain path
    // (`build_pending_from_request`) keeps the request body verbatim, so an
    // OpenAI chat replay arrives as `role: "tool"` + `tool_call_id` and a
    // Responses replay as `function_call_output` + `call_id`; neither uses the
    // parts shape. Missing them dropped the tool_call phase from the derived
    // timeline, because a call whose response id is never found is reported as
    // idle time instead.
    let openai = parse_tool_response_ids(Some(
        r#"[{"role":"user","content":"list"},{"role":"tool","tool_call_id":"call-1","content":"a.txt"}]"#,
    ));
    assert!(
        openai.contains("call-1"),
        "an OpenAI tool replay must be paired, got {openai:?}"
    );

    let responses = parse_tool_response_ids(Some(
        r#"[{"role":"user","content":"list"},{"type":"function_call_output","call_id":"call-1","output":"a.txt"}]"#,
    ));
    assert!(
        responses.contains("call-1"),
        "a Responses tool replay must be paired, got {responses:?}"
    );

    // The shapes that already worked keep working: the parts form written by
    // the analyzer, and Anthropic's raw block.
    let nested = parse_tool_response_ids(Some(
        r#"[{"role":"user","parts":[{"type":"tool_call_response","id":"call-1","response":{}}]}]"#,
    ));
    assert!(nested.contains("call-1"));
    let anthropic = parse_tool_response_ids(Some(
        r#"[{"type":"tool_result","tool_use_id":"call-1","content":"a.txt"}]"#,
    ));
    assert!(anthropic.contains("call-1"));
}

#[test]
fn derives_tool_phase_between_matching_calls() {
    let calls = vec![
        SessionCall {
            start_ns: 100,
            end_ns: 200,
            pid: 1,
            tool_call_ids: vec!["call-1".to_string()],
            tool_response_ids: HashSet::new(),
        },
        SessionCall {
            start_ns: 500,
            end_ns: 600,
            pid: 1,
            tool_call_ids: Vec::new(),
            tool_response_ids: HashSet::from(["call-1".to_string()]),
        },
    ];
    let phases = derive_phases(&calls, 100, 600);
    assert!(phases.contains(&SessionPhase {
        kind: "tool_call".to_string(),
        start_timestamp_ns: 200,
        end_timestamp_ns: 500,
        tool_call_id: Some("call-1".to_string()),
    }));
    assert!(!phases.iter().any(|phase| phase.kind == "idle"));
}

#[test]
fn derives_idle_phase_for_unoccupied_time() {
    let calls = vec![
        SessionCall {
            start_ns: 100,
            end_ns: 200,
            pid: 1,
            tool_call_ids: Vec::new(),
            tool_response_ids: HashSet::new(),
        },
        SessionCall {
            start_ns: 500,
            end_ns: 600,
            pid: 1,
            tool_call_ids: Vec::new(),
            tool_response_ids: HashSet::new(),
        },
    ];
    let phases = derive_phases(&calls, 100, 600);
    assert!(phases.contains(&SessionPhase {
        kind: "idle".to_string(),
        start_timestamp_ns: 200,
        end_timestamp_ns: 500,
        tool_call_id: None,
    }));
}

#[test]
fn unmatched_tool_call_leaves_gap_idle() {
    let calls = vec![
        SessionCall {
            start_ns: 100,
            end_ns: 200,
            pid: 1,
            tool_call_ids: vec!["missing-result".to_string()],
            tool_response_ids: HashSet::new(),
        },
        SessionCall {
            start_ns: 500,
            end_ns: 600,
            pid: 1,
            tool_call_ids: Vec::new(),
            tool_response_ids: HashSet::new(),
        },
    ];
    let phases = derive_phases(&calls, 100, 600);
    assert!(!phases.iter().any(|phase| phase.kind == "tool_call"));
    assert!(phases.contains(&SessionPhase {
        kind: "idle".to_string(),
        start_timestamp_ns: 200,
        end_timestamp_ns: 500,
        tool_call_id: None,
    }));
}

#[test]
fn stores_and_queries_session_resource_timeline() {
    let (path, store) = test_store("timeline");
    insert_call(&store, "call-1", 100, 200, Some(r#"["tool-1"]"#), None);
    insert_call(
        &store,
        "call-2",
        500,
        600,
        None,
        Some(
            r#"[{"role":"user","parts":[{"type":"tool_call_response","id":"tool-1","response":"ok"}]}]"#,
        ),
    );
    store
        .insert_resource_samples(&[
            ResourceSample {
                timestamp_ns: 150,
                pid: 42,
                agent_name: Some("TestAgent".to_string()),
                cpu_percent: 25.0,
                memory_bytes: 128 * 1024 * 1024,
            },
            ResourceSample {
                timestamp_ns: 550,
                pid: 42,
                agent_name: Some("TestAgent".to_string()),
                cpu_percent: 50.0,
                memory_bytes: 130 * 1024 * 1024,
            },
        ])
        .expect("insert samples");

    let timeline = store
        .get_session_resource_timeline("session-1", None, None, 100)
        .expect("query timeline")
        .expect("known session");

    assert_eq!(timeline.samples.len(), 2);
    assert!(timeline.phases.contains(&SessionPhase {
        kind: "tool_call".to_string(),
        start_timestamp_ns: 200,
        end_timestamp_ns: 500,
        tool_call_id: Some("tool-1".to_string()),
    }));
    drop(store);
    cleanup_store(&path);
}

/// A single `llm_call` row with a NULL `pid` must not fail the whole
/// session timeline query (the handler answers 500 for the entire session).
/// The Rust writer always binds a real pid, so a NULL row can only come
/// from a foreign writer of the same DB; the reader must still serve every
/// other call of the session.
#[test]
fn resource_timeline_survives_null_pid_row() {
    let (path, store) = test_store("null_pid");
    insert_call(&store, "call-1", 100, 200, None, None);
    {
        // Fixture-only raw insert: simulate a foreign writer's llm_call row
        // carrying a NULL pid.
        let conn = store.conn.lock().unwrap_or_else(|error| error.into_inner());
        conn.execute(
            "INSERT INTO genai_events
             (event_type, call_id, session_id, start_timestamp_ns,
              end_timestamp_ns, pid, tool_call_ids, input_messages, event_json)
             VALUES ('llm_call', 'call-null', 'session-1', 300, 400, NULL, NULL, NULL, '{}')",
            [],
        )
        .expect("insert NULL-pid LLM call");
    }

    let timeline = store
        .get_session_resource_timeline("session-1", None, None, 100)
        .unwrap_or_else(|error| panic!("NULL pid row poisoned the whole timeline: {error:?}"))
        .expect("known session");

    // Both the valid and the malformed row still drive phase derivation; the
    // NULL row's fallback pid 0 simply matches no resource samples.
    assert!(
        timeline
            .phases
            .iter()
            .any(|phase| phase.kind == "llm" && phase.start_timestamp_ns == 100)
    );
    assert!(
        timeline
            .phases
            .iter()
            .any(|phase| phase.kind == "llm" && phase.start_timestamp_ns == 300)
    );
    drop(store);
    cleanup_store(&path);
}

#[test]
fn downsampling_keeps_complete_process_groups_within_the_row_budget() {
    let (path, store) = test_store("group-downsample");
    let minute = 60_000_000_000;
    insert_call(&store, "call-1", 0, 5 * minute, None, None);
    insert_call(&store, "call-2", 0, 5 * minute, None, None);
    store
        .conn
        .lock()
        .expect("lock store")
        .execute(
            "UPDATE genai_events SET pid = 43 WHERE call_id = 'call-2'",
            [],
        )
        .expect("associate a second process");
    // Each pair straddles an integer second but the chart rounds both
    // observations into the same bucket before summing the two PIDs.
    let samples: Vec<_> = (1..=4)
        .flat_map(|tick| {
            [(42, -1_000_000, 10), (43, 1_000_000, 40)].map(|(pid, offset, cpu)| ResourceSample {
                timestamp_ns: tick * minute + offset,
                pid,
                agent_name: None,
                cpu_percent: cpu as f64,
                memory_bytes: cpu * 10 * 1024 * 1024,
            })
        })
        .collect();
    store
        .insert_resource_samples(&samples)
        .expect("insert samples");
    let query = |limit| {
        store
            .get_session_resource_timeline("session-1", None, None, limit)
            .expect("query timeline")
            .expect("known session")
            .samples
    };
    assert_eq!(query(8), samples);
    let pairs = [&samples[..2], &samples[6..8]].concat();
    assert_eq!(query(4), pairs);
    assert_eq!(query(1), samples[..1], "honor a sub-bucket budget");

    // PID 43 exits before the fifth tick. A five-row budget now fits
    // two complete pairs and the last observation from PID 42.
    let mut solo = samples[6].clone();
    solo.timestamp_ns += minute;
    store
        .insert_resource_samples(std::slice::from_ref(&solo))
        .expect("insert final sample");
    assert_eq!(query(5), [pairs, vec![solo.clone()]].concat());
    assert_eq!(
        query(3),
        [&samples[..2], std::slice::from_ref(&solo)].concat()
    );
    assert_eq!(query(1), [solo], "prefer a full bucket over a partial pair");
    drop(store);
    cleanup_store(&path);
}

#[test]
fn downsampling_handles_mixed_cadences_and_small_budgets() {
    let (path, store) = test_store("mixed-cadences");
    let second = 1_000_000_000;
    let sample = |tick, pid| ResourceSample {
        timestamp_ns: tick * second,
        pid,
        agent_name: None,
        cpu_percent: 1.0,
        memory_bytes: 1024,
    };
    // A fixed stride of three over these seconds would miss PID 43 throughout.
    let mut samples: Vec<_> = (0..12).map(|tick| sample(tick, 42)).collect();
    samples.extend((1..12).step_by(3).map(|tick| sample(tick, 43)));
    // Four wider buckets precede four singletons. A small cap can fit only
    // the latter, so the unselectable rows must not dilute the sampling rate.
    for tick in 12..16 {
        samples.extend((42..=44).map(|pid| sample(tick, pid)));
    }
    samples.extend((16..20).map(|tick| sample(tick, 42)));
    // Equal-sized groups can alternate PID membership, too.
    samples.extend((20..32).map(|tick| sample(tick, 42 + (tick % 3) as i32)));
    store
        .insert_resource_samples(&samples)
        .expect("insert samples");

    let conn = store.conn.lock().expect("lock store");
    let query = |from, to, limit| {
        query_samples(&conn, &[42, 43, 44], from * second, to * second, limit)
            .expect("query samples")
    };
    let mixed = query(0, 11, 6);
    assert!(mixed.len() <= 6);
    assert!(mixed.iter().any(|s| s.pid == 43));
    for row in &mixed {
        let tick = row.timestamp_ns / second;
        if tick % 3 == 1 {
            assert!(mixed.contains(&sample(tick, 42)));
            assert!(mixed.contains(&sample(tick, 43)));
        }
    }
    let narrow = query(12, 19, 2);
    assert_eq!(narrow.len(), 2);
    assert!(narrow.iter().all(|s| s.timestamp_ns >= 16 * second));
    let rotated = query(20, 31, 4);
    assert_eq!(rotated.len(), 4);
    for pid in 42..=44 {
        assert!(rotated.iter().any(|s| s.pid == pid));
    }
    drop(conn);
    drop(store);
    cleanup_store(&path);
}

#[test]
fn query_downsamples_and_rejects_unknown_session() {
    let (path, store) = test_store("downsample");
    insert_call(&store, "call-1", 100, 1_000, None, None);
    let samples: Vec<ResourceSample> = (1..=10)
        .map(|index| ResourceSample {
            timestamp_ns: index * 100,
            pid: 42,
            agent_name: None,
            cpu_percent: index as f64,
            memory_bytes: index * 1024,
        })
        .collect();
    store
        .insert_resource_samples(&samples)
        .expect("insert samples");

    let timeline = store
        .get_session_resource_timeline("session-1", None, None, 3)
        .expect("query timeline")
        .expect("known session");
    assert_eq!(
        timeline
            .samples
            .iter()
            .map(|sample| sample.timestamp_ns)
            .collect::<Vec<_>>(),
        [100, 500, 900],
        "single-process samples keep the existing row stride"
    );
    assert!(
        store
            .get_session_resource_timeline("missing", None, None, 3)
            .expect("query missing session")
            .is_none()
    );
    drop(store);
    cleanup_store(&path);
}
