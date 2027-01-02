use super::events::PREFERENCE_WINDOW_MAX_ROWS;
use super::*;
use crate::genai::semantic::{
    GenAISemanticEvent, LLMCall, LLMRequest, LLMResponse, MessagePart, OutputMessage,
};

/// An expired event remains immediately after insertion because normal writes
/// never run lifecycle maintenance synchronously.
#[test]
fn store_event_does_not_run_synchronous_maintenance() {
    let path = std::env::temp_dir().join(format!(
        "test_genai_store_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();

    let call = LLMCall::new(
        "test-call-001".to_string(),
        1_700_000_000_000_000_000,
        "openai".to_string(),
        "gpt-4".to_string(),
        LLMRequest {
            messages: vec![],
            temperature: None,
            max_tokens: None,
            frequency_penalty: None,
            presence_penalty: None,
            top_p: None,
            top_k: None,
            seed: None,
            stop_sequences: None,
            stream: false,
            tools: None,
            raw_body: None,
        },
        1234,
        "test-agent".to_string(),
    );
    let event = GenAISemanticEvent::LLMCall(call);

    // Write via the exact code path that was modified (store_event).
    store.store_event(&event).unwrap();

    // The event has no session_id set, so list_sessions (which filters
    // session_id IS NOT NULL) won't find it — use a raw count instead.
    let conn = store.conn.lock().unwrap();
    let count: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM genai_events WHERE call_id = 'test-call-001'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(count, 1, "store_event must persist the row");

    drop(conn);
    // Verify wal_checkpoint doesn't panic
    store.wal_checkpoint().unwrap();

    let _ = std::fs::remove_file(&path);
    let _ = std::fs::remove_file(format!("{}-wal", path.display()));
    let _ = std::fs::remove_file(format!("{}-shm", path.display()));
}

/// Verify the shared lifecycle connection applies the configured busy timeout.
#[test]
fn connection_has_busy_timeout() {
    let path = std::env::temp_dir().join(format!(
        "test_bt_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    let conn = store.conn.lock().unwrap();
    // PRAGMA busy_timeout returns the current value in ms
    let timeout: i64 = conn
        .query_row("PRAGMA busy_timeout", [], |r| r.get(0))
        .unwrap();
    assert_eq!(timeout, 500, "busy_timeout must be 500ms");
    drop(conn);
    let _ = std::fs::remove_file(&path);
}

use super::pending::parse_output_messages_for_loop_detection;

#[test]
fn test_parse_output_none() {
    let (tools, text) = parse_output_messages_for_loop_detection(None);
    assert!(tools.is_empty());
    assert!(text.is_empty());
}

#[test]
fn test_parse_output_invalid_json() {
    let (tools, text) = parse_output_messages_for_loop_detection(Some("not json"));
    assert!(tools.is_empty());
    assert!(text.is_empty());
}

#[test]
fn test_parse_output_tool_calls_only() {
    let json = r#"[{"role":"assistant","parts":[{"type":"tool_call","name":"read_file"},{"type":"tool_call","name":"write_file"}]}]"#;
    let (tools, text) = parse_output_messages_for_loop_detection(Some(json));
    let names: Vec<&str> = tools.iter().map(|k| k.name.as_str()).collect();
    assert_eq!(names, vec!["read_file", "write_file"]);
    // No arguments field -> no fingerprint
    assert!(tools.iter().all(|k| k.args_fingerprint.is_none()));
    assert!(text.is_empty());
}

#[test]
fn test_parse_output_tool_call_args_fingerprint() {
    // Same tool with different arguments must yield different keys (#2691),
    // while identical arguments yield identical keys.
    let json_a = r#"[{"role":"assistant","parts":[{"type":"tool_call","name":"terminal","arguments":{"command":"pip list"}}]}]"#;
    let json_b = r#"[{"role":"assistant","parts":[{"type":"tool_call","name":"terminal","arguments":{"command":"cat foo"}}]}]"#;
    let (tools_a, _) = parse_output_messages_for_loop_detection(Some(json_a));
    let (tools_a2, _) = parse_output_messages_for_loop_detection(Some(json_a));
    let (tools_b, _) = parse_output_messages_for_loop_detection(Some(json_b));
    assert!(tools_a[0].args_fingerprint.is_some());
    assert_eq!(tools_a, tools_a2);
    assert_ne!(tools_a, tools_b);
}

#[test]
fn test_parse_output_text_only() {
    let json = r#"[{"role":"assistant","parts":[{"type":"text","content":"Hello world"}]}]"#;
    let (tools, text) = parse_output_messages_for_loop_detection(Some(json));
    assert!(tools.is_empty());
    assert_eq!(text, "Hello world");
}

#[test]
fn test_parse_output_mixed() {
    let json = r#"[{"role":"assistant","parts":[{"type":"tool_call","name":"search"},{"type":"text","content":"Found results"}]}]"#;
    let (tools, text) = parse_output_messages_for_loop_detection(Some(json));
    let names: Vec<&str> = tools.iter().map(|k| k.name.as_str()).collect();
    assert_eq!(names, vec!["search"]);
    assert_eq!(text, "Found results");
}

#[test]
fn test_parse_output_multiple_text_parts() {
    let json = r#"[{"role":"assistant","parts":[{"type":"text","content":"Part 1"},{"type":"text","content":"Part 2"}]}]"#;
    let (_tools, text) = parse_output_messages_for_loop_detection(Some(json));
    assert_eq!(text, "Part 1 Part 2");
}

#[test]
fn test_parse_output_text_truncated_at_200_chars() {
    let long_content = "a".repeat(300);
    let json = format!(
        r#"[{{"role":"assistant","parts":[{{"type":"text","content":"{long_content}"}}]}}]"#
    );
    let (_, text) = parse_output_messages_for_loop_detection(Some(&json));
    assert_eq!(text.len(), 200);
}

#[test]
fn test_parse_output_empty_parts_array() {
    let json = r#"[{"role":"assistant","parts":[]}]"#;
    let (tools, text) = parse_output_messages_for_loop_detection(Some(json));
    assert!(tools.is_empty());
    assert!(text.is_empty());
}

#[test]
fn test_parse_output_no_parts_field() {
    let json = r#"[{"role":"assistant"}]"#;
    let (tools, text) = parse_output_messages_for_loop_detection(Some(json));
    assert!(tools.is_empty());
    assert!(text.is_empty());
}

// ─── Populated test store helpers ─────────────────────────────────────────────

use rusqlite::params;

const BASE_NS: i64 = 1_700_000_000_000_000_000;
const STEP_NS: i64 = 1_000_000_000;

fn cleanup_db(path: &std::path::Path) {
    let _ = std::fs::remove_file(path);
    let _ = std::fs::remove_file(format!("{}-wal", path.display()));
    let _ = std::fs::remove_file(format!("{}-shm", path.display()));
}

/// Create a store with 6 representative rows covering multiple sessions,
/// agents, models, tool_call_ids, and a pending record.
///
/// Layout (all event_type = 'llm_call'):
///   call-1: sess-1, agent-a, gpt-4,   trace-1, conv-1, pid=100, complete, tool_call_ids
///   call-2: sess-1, agent-a, gpt-4,   trace-1, conv-1, pid=100, complete
///   call-3: sess-1, agent-a, gpt-4,   trace-2, conv-2, pid=100, complete, user_query
///   call-4: sess-2, agent-b, claude-3, trace-3, conv-3, pid=200, complete
///   call-5: sess-2, agent-b, claude-3, trace-3, conv-3, pid=200, pending
///   call-6: sess-1, agent-a, gpt-4o,  trace-1, conv-1, pid=100, complete
fn create_populated_store(suffix: &str) -> (GenAISqliteStore, std::path::PathBuf) {
    let path = std::env::temp_dir().join(format!("test_genai_{suffix}_{}.db", std::process::id()));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();

    let b = BASE_NS;
    let s = STEP_NS;
    let sql = "INSERT INTO genai_events (\
               call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
               provider, model, input_tokens, output_tokens, total_tokens,\
               session_id, trace_id, conversation_id, agent_name, pid,\
               status, tool_call_ids, event_json, process_name, user_query\
               ) VALUES (?1,'llm_call',?2,?3,?4,?5,?6,?7,?8,?9,\
               ?10,?11,?12,?13,?14,?15,?16,'{}',?17,?18)";

    {
        let conn = store.conn.lock().unwrap();
        conn.execute(
            sql,
            params![
                "call-1",
                b,
                b + s,
                s,
                "openai",
                "gpt-4",
                100_i64,
                50_i64,
                150_i64,
                "sess-1",
                "trace-1",
                "conv-1",
                "agent-a",
                100_i32,
                "complete",
                r#"["tc-1","tc-2"]"#,
                "proc-a",
                None::<&str>
            ],
        )
        .unwrap();
        conn.execute(
            sql,
            params![
                "call-2",
                b + s,
                b + 2 * s,
                s,
                "openai",
                "gpt-4",
                200_i64,
                100_i64,
                300_i64,
                "sess-1",
                "trace-1",
                "conv-1",
                "agent-a",
                100_i32,
                "complete",
                None::<&str>,
                "proc-a",
                None::<&str>
            ],
        )
        .unwrap();
        conn.execute(
            sql,
            params![
                "call-3",
                b + 2 * s,
                b + 3 * s,
                s,
                "openai",
                "gpt-4",
                150_i64,
                75_i64,
                225_i64,
                "sess-1",
                "trace-2",
                "conv-2",
                "agent-a",
                100_i32,
                "complete",
                None::<&str>,
                "proc-a",
                "what is rust"
            ],
        )
        .unwrap();
        conn.execute(
            sql,
            params![
                "call-4",
                b + 3 * s,
                b + 4 * s,
                s,
                "anthropic",
                "claude-3",
                300_i64,
                150_i64,
                450_i64,
                "sess-2",
                "trace-3",
                "conv-3",
                "agent-b",
                200_i32,
                "complete",
                None::<&str>,
                "proc-b",
                None::<&str>
            ],
        )
        .unwrap();
        conn.execute(
            sql,
            params![
                "call-5",
                b + 4 * s,
                b + 5 * s,
                s,
                "anthropic",
                "claude-3",
                250_i64,
                125_i64,
                375_i64,
                "sess-2",
                "trace-3",
                "conv-3",
                "agent-b",
                200_i32,
                "pending",
                None::<&str>,
                "proc-b",
                None::<&str>
            ],
        )
        .unwrap();
        conn.execute(
            sql,
            params![
                "call-6",
                b + 5 * s,
                b + 6 * s,
                s,
                "openai",
                "gpt-4o",
                50_i64,
                25_i64,
                75_i64,
                "sess-1",
                "trace-1",
                "conv-1",
                "agent-a",
                100_i32,
                "complete",
                None::<&str>,
                "proc-a",
                None::<&str>
            ],
        )
        .unwrap();
    }
    (store, path)
}

// ─── stats.rs tests ───────────────────────────────────────────────────────────

#[test]
fn test_get_token_timeseries_returns_buckets() {
    let (store, path) = create_populated_store("ts_buckets");
    let r = store
        .get_token_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, None, 1)
        .unwrap();
    assert_eq!(r.len(), 1);
    assert_eq!(r[0].input_tokens, 1050); // 100+200+150+300+250+50
    assert_eq!(r[0].output_tokens, 525);
    assert_eq!(r[0].total_tokens, 1575);
    cleanup_db(&path);
}

/// A row whose output_tokens is NULL (interrupted / never-recorded output)
/// still contributes its input tokens, so a bucket's total_tokens must equal
/// input_tokens + output_tokens. The unguarded SUM(input + output) dropped the
/// whole row from the total while input_tokens kept it, breaking the
/// invariant total >= input.
#[test]
fn test_token_totals_survive_null_output_tokens() {
    let path = std::env::temp_dir().join(format!(
        "test_genai_null_output_totals_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        let sql = "INSERT INTO genai_events (\
                   call_id, event_type, start_timestamp_ns, end_timestamp_ns,\
                   provider, model, input_tokens, output_tokens,\
                   agent_name, pid, status, event_json\
                   ) VALUES (?1,'llm_call',?2,?3,?4,?5,?6,?7,?8,?9,'complete','{}')";
        conn.execute(
            sql,
            params![
                "null-out",
                BASE_NS,
                BASE_NS + STEP_NS,
                "openai",
                "gpt-4",
                100_i64,
                None::<i64>,
                "agent-n",
                1_i32
            ],
        )
        .unwrap();
        conn.execute(
            sql,
            params![
                "full-row",
                BASE_NS + STEP_NS,
                BASE_NS + 2 * STEP_NS,
                "openai",
                "gpt-4",
                50_i64,
                25_i64,
                "agent-n",
                1_i32
            ],
        )
        .unwrap();
    }

    let bucket = store
        .get_token_timeseries(BASE_NS, BASE_NS + 2 * STEP_NS, None, 1)
        .unwrap()
        .pop()
        .unwrap();
    assert_eq!(bucket.input_tokens, 150, "NULL output must not hide input");
    assert_eq!(bucket.output_tokens, 25);
    assert_eq!(
        bucket.total_tokens, 175,
        "total must equal input + output, not drop NULL-output rows"
    );

    let model_bucket = store
        .get_model_timeseries(BASE_NS, BASE_NS + 2 * STEP_NS, None, 1)
        .unwrap()
        .pop()
        .unwrap();
    assert_eq!(model_bucket.total_tokens, 175);

    let summary = store.get_agent_token_summary().unwrap();
    assert_eq!(summary.len(), 1);
    assert_eq!(summary[0].input_tokens, 150);
    assert_eq!(summary[0].output_tokens, 25);
    assert_eq!(summary[0].total_tokens, 175);

    drop(store);
    cleanup_db(&path);
}

#[test]
fn test_get_token_timeseries_respects_requested_bucket_count() {
    // A span of 5 steps over 3 buckets floors bucket_ns to 5*STEP/3, and the
    // calls at offsets 0..5 land in indices 0,0,1,1,2,3 - four buckets for a
    // request of three. The width must be rounded up so the count cannot
    // exceed the parameter.
    let (store, path) = create_populated_store("ts_bucket_cap");
    let r = store
        .get_token_timeseries(BASE_NS, BASE_NS + 5 * STEP_NS, None, 3)
        .unwrap();
    assert!(
        r.len() <= 3,
        "requested 3 buckets, got {}: {:?}",
        r.len(),
        r.iter().map(|b| b.bucket_start_ns).collect::<Vec<_>>()
    );
    cleanup_db(&path);
}

#[test]
fn test_get_model_timeseries_merges_case_variant_models() {
    // Every agent-attributed view compares names case-insensitively (COLLATE
    // NOCASE filters, lowercase grouping keys, #5086/#5272), and the
    // tokenizer's model mapping lowercases before matching too: different
    // clients spell the same model with different case ("gpt-4o" and
    // "GPT-4o"), which must be one series, not two.
    let path =
        std::env::temp_dir().join(format!("test_genai_model_case_{}.db", std::process::id()));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        let sql = "INSERT INTO genai_events (\
                   call_id, event_type, start_timestamp_ns, end_timestamp_ns,\
                   provider, model, input_tokens, output_tokens,\
                   agent_name, pid, status, event_json\
                   ) VALUES (?1,'llm_call',?2,?3,?4,?5,?6,?7,?8,?9,'complete','{}')";
        for (call_id, model, out) in [("c1", "gpt-4o", 10_i64), ("c2", "GPT-4o", 25_i64)] {
            conn.execute(
                sql,
                params![
                    call_id,
                    BASE_NS,
                    BASE_NS + STEP_NS,
                    "openai",
                    model,
                    100_i64,
                    out,
                    "agent-a",
                    1_i32
                ],
            )
            .unwrap();
        }
    }
    let buckets = store
        .get_model_timeseries(BASE_NS, BASE_NS + STEP_NS, None, 1)
        .unwrap();
    assert_eq!(
        buckets.len(),
        1,
        "case variants must merge into one series, got {:?}",
        buckets.iter().map(|b| b.model.as_str()).collect::<Vec<_>>()
    );
    // Both rows carry input 100 (200) plus outputs 10 and 25 (35); the merged
    // series must hold the sum of both rows, not one of them.
    assert_eq!(buckets[0].total_tokens, 235);
    drop(store);
    cleanup_db(&path);
}

#[test]
fn test_get_model_timeseries_respects_requested_bucket_count() {
    let (store, path) = create_populated_store("mts_bucket_cap");
    let r = store
        .get_model_timeseries(BASE_NS, BASE_NS + 5 * STEP_NS, None, 3)
        .unwrap();
    let distinct: std::collections::HashSet<i64> = r.iter().map(|b| b.bucket_start_ns).collect();
    assert!(
        distinct.len() <= 3,
        "requested 3 buckets, got {}",
        distinct.len()
    );
    cleanup_db(&path);
}

#[test]
fn test_get_token_timeseries_row_at_end_ns_stays_within_bucket_count() {
    // When the range is an exact multiple of the bucket count, the ceil-based
    // width is exact, and the inclusive BETWEEN lets a row at end_ns compute
    // index == bucket_count - a phantom bucket starting at end_ns itself
    // (call-4 sits exactly at BASE+3*STEP, so buckets=3 over a 3*STEP span
    // produced four buckets on main). The index must clamp into the last
    // requested bucket.
    let (store, path) = create_populated_store("ts_end_ns_cap");
    let r = store
        .get_token_timeseries(BASE_NS, BASE_NS + 3 * STEP_NS, None, 3)
        .unwrap();
    assert!(
        r.len() <= 3,
        "requested 3 buckets, got {}: {:?}",
        r.len(),
        r.iter().map(|b| b.bucket_start_ns).collect::<Vec<_>>()
    );
    assert!(
        r.iter().all(|b| b.bucket_start_ns < BASE_NS + 3 * STEP_NS),
        "a bucket starts at or beyond end_ns: {:?}",
        r.iter().map(|b| b.bucket_start_ns).collect::<Vec<_>>()
    );
    // The end-aligned row merges into the last bucket instead of opening a
    // phantom one.
    let last = r.last().unwrap();
    assert_eq!(last.bucket_start_ns, BASE_NS + 2 * STEP_NS);
    assert_eq!(last.total_tokens, 675); // 225 (call-3) + 450 (call-4)
    cleanup_db(&path);
}

#[test]
fn test_get_model_timeseries_row_at_end_ns_stays_within_bucket_count() {
    // Model twin: the phantom bucket at end_ns inflated the distinct bucket
    // starts beyond the requested count.
    let (store, path) = create_populated_store("mts_end_ns_cap");
    let r = store
        .get_model_timeseries(BASE_NS, BASE_NS + 3 * STEP_NS, None, 3)
        .unwrap();
    let distinct: std::collections::HashSet<i64> = r.iter().map(|b| b.bucket_start_ns).collect();
    assert!(
        distinct.len() <= 3,
        "requested 3 buckets, got {}",
        distinct.len()
    );
    assert!(
        distinct.iter().all(|s| *s < BASE_NS + 3 * STEP_NS),
        "a bucket starts at or beyond end_ns: {:?}",
        distinct
    );
    cleanup_db(&path);
}

#[test]
fn test_get_token_timeseries_empty_range() {
    let (store, path) = create_populated_store("ts_empty");
    let r = store.get_token_timeseries(0, 1, None, 1).unwrap();
    assert!(r.is_empty());
    cleanup_db(&path);
}

#[test]
fn test_get_token_timeseries_with_agent_filter() {
    let (store, path) = create_populated_store("ts_agent");
    let r = store
        .get_token_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, Some("agent-a"), 1)
        .unwrap();
    assert_eq!(r.len(), 1);
    assert_eq!(r[0].total_tokens, 750); // 150+300+225+75
    cleanup_db(&path);
}

#[test]
fn test_get_token_timeseries_zero_width_range_with_buckets() {
    // start_ns == end_ns with buckets > 1 used to make bucket_ns = 0;
    // SQLite evaluates x/0 as NULL, collapsing all rows into one NULL
    // bucket whose bucket_start_ns cannot be read back as an integer.
    let (store, path) = create_populated_store("ts_zero_width");
    let r = store
        .get_token_timeseries(BASE_NS, BASE_NS, None, 30)
        .unwrap();
    assert_eq!(r.len(), 1);
    assert_eq!(r[0].bucket_start_ns, BASE_NS);
    assert_eq!(r[0].input_tokens, 100);
    assert_eq!(r[0].output_tokens, 50);
    cleanup_db(&path);
}

/// A NULL `model` and the literal `'unknown'` are one series: the select list
/// labels both `COALESCE(model, 'unknown')`, and the dashboard folds the rows
/// into a `Map` keyed by that label — overwriting, not summing
/// (`dashboard/src/utils/timeseriesBuckets.ts`). Grouping on the raw column
/// emitted two rows with the same `(bucket_start_ns, model)` key, so one of them
/// was silently discarded. Both producers are live: a pending row enriched from
/// its SSE body keeps `model = COALESCE(?2, model)` (NULL when the request
/// carried none) while carrying real token counts, and a completed call whose
/// body had no model is stored as the literal `'unknown'`.
#[test]
fn test_get_model_timeseries_merges_null_and_literal_unknown_model_rows() {
    let path = std::env::temp_dir().join(format!(
        "test_genai_mts_unknown_model_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    let sql = "INSERT INTO genai_events (\
               call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
               provider, model, input_tokens, output_tokens, total_tokens,\
               status, event_json, process_name\
               ) VALUES (?1,'llm_call',?2,?3,1000,'openai',?4,?5,?6,?7,'complete','{}','proc')";
    {
        let conn = store.conn.lock().unwrap();
        conn.execute(
            sql,
            params![
                "call-null-model",
                BASE_NS,
                BASE_NS + STEP_NS,
                None::<&str>,
                5_i64,
                2_i64,
                7_i64
            ],
        )
        .unwrap();
        conn.execute(
            sql,
            params![
                "call-unknown-model",
                BASE_NS + 1,
                BASE_NS + STEP_NS,
                "unknown",
                11_i64,
                4_i64,
                15_i64
            ],
        )
        .unwrap();
    }

    let rows = store
        .get_model_timeseries(BASE_NS, BASE_NS + STEP_NS, None, 1)
        .unwrap();
    let unknown: Vec<_> = rows.iter().filter(|row| row.model == "unknown").collect();
    assert_eq!(
        unknown.len(),
        1,
        "one row per (bucket, model); got {rows:?}"
    );
    assert_eq!(unknown[0].total_tokens, 22);
    cleanup_db(&path);
}

#[test]
fn test_get_model_timeseries_zero_width_range_with_buckets() {
    let (store, path) = create_populated_store("model_ts_zero_width");
    let r = store
        .get_model_timeseries(BASE_NS, BASE_NS, None, 30)
        .unwrap();
    assert_eq!(r.len(), 1);
    assert_eq!(r[0].model, "gpt-4");
    assert_eq!(r[0].total_tokens, 150);
    cleanup_db(&path);
}

#[test]
fn test_get_model_timeseries_returns_model_breakdown() {
    let (store, path) = create_populated_store("model_ts");
    let r = store
        .get_model_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, None, 1)
        .unwrap();
    assert_eq!(r.len(), 3);
    let gpt4 = r.iter().find(|b| b.model == "gpt-4").unwrap();
    assert_eq!(gpt4.total_tokens, 675); // 150+300+225
    let claude = r.iter().find(|b| b.model == "claude-3").unwrap();
    assert_eq!(claude.total_tokens, 825); // 450+375
    cleanup_db(&path);
}

#[test]
fn test_get_model_timeseries_with_agent_filter() {
    let (store, path) = create_populated_store("model_ts_agent");
    let r = store
        .get_model_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, Some("agent-a"), 1)
        .unwrap();
    assert_eq!(r.len(), 2); // gpt-4, gpt-4o
    cleanup_db(&path);
}

// ─── agent filter parity with latency metrics (#4394) ────────────────────────

/// Insert one llm_call row whose agent identity survives only in process_name
/// (agent_name NULL) — the shape latency metrics and agent activity already
/// attribute via COALESCE(agent_name, process_name).
fn insert_process_only_row(store: &GenAISqliteStore, call_id: &str, process_name: &str) {
    let sql = "INSERT INTO genai_events (\
               call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
               provider, model, input_tokens, output_tokens, total_tokens,\
               session_id, trace_id, conversation_id, agent_name, pid,\
               status, tool_call_ids, event_json, process_name, user_query\
               ) VALUES (?1,'llm_call',?2,?3,?4,'openai','gpt-4',?5,?6,?7,\
               ?8,?9,?10,NULL,100,'complete',NULL,'{}',?11,NULL)";
    let conn = store.conn.lock().unwrap();
    conn.execute(
        sql,
        params![
            call_id,
            BASE_NS,
            BASE_NS + STEP_NS,
            STEP_NS,
            111_i64,
            222_i64,
            333_i64,
            "sess-x",
            "trace-x",
            "conv-x",
            process_name
        ],
    )
    .unwrap();
}

#[test]
fn token_timeseries_agent_filter_falls_back_to_process_name() {
    let (store, path) = create_populated_store("ts_fallback");
    insert_process_only_row(&store, "call-x", "proc-x");
    let r = store
        .get_token_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, Some("proc-x"), 1)
        .unwrap();
    assert_eq!(r.len(), 1, "process-name rows must be attributable");
    assert_eq!(r[0].total_tokens, 333);
    cleanup_db(&path);
}

#[test]
fn token_timeseries_agent_filter_matches_case_insensitively() {
    let (store, path) = create_populated_store("ts_case");
    let lower = store
        .get_token_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, Some("agent-a"), 1)
        .unwrap();
    let upper = store
        .get_token_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, Some("AGENT-A"), 1)
        .unwrap();
    assert_eq!(
        upper.len(),
        lower.len(),
        "agent match must be case-insensitive"
    );
    assert_eq!(upper[0].total_tokens, lower[0].total_tokens);
    cleanup_db(&path);
}

#[test]
fn model_timeseries_agent_filter_falls_back_to_process_name() {
    let (store, path) = create_populated_store("mts_fallback");
    insert_process_only_row(&store, "call-x", "proc-x");
    let r = store
        .get_model_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, Some("proc-x"), 1)
        .unwrap();
    assert_eq!(r.len(), 1, "process-name rows must be attributable");
    assert_eq!(r[0].model, "gpt-4");
    assert_eq!(r[0].total_tokens, 333);
    cleanup_db(&path);
}

#[test]
fn model_timeseries_agent_filter_matches_case_insensitively() {
    let (store, path) = create_populated_store("mts_case");
    let lower = store
        .get_model_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, Some("agent-a"), 1)
        .unwrap();
    let upper = store
        .get_model_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, Some("AGENT-A"), 1)
        .unwrap();
    assert_eq!(
        upper.len(),
        lower.len(),
        "agent match must be case-insensitive"
    );
    cleanup_db(&path);
}

#[test]
fn savings_sessions_agent_filter_falls_back_to_process_name() {
    let (store, path) = create_populated_store("sav_fallback");
    insert_process_only_row(&store, "call-x", "proc-x");
    let r = store
        .list_sessions_for_savings(BASE_NS, BASE_NS + 6 * STEP_NS, Some("proc-x"))
        .unwrap();
    assert_eq!(r.len(), 1, "process-name rows must be attributable");
    assert_eq!(r[0].session_id, "sess-x");
    assert_eq!(r[0].request_count, 1);
    cleanup_db(&path);
}

#[test]
fn savings_sessions_report_the_resolved_agent_name() {
    // #4394 made the savings filter attribute process-only rows; the label the
    // queries return for the same rows must resolve the same way, otherwise
    // the savings page shows an empty agent for a session that latency and the
    // agent activity list attribute to proc-x.
    let (store, path) = create_populated_store("sav_label");
    insert_process_only_row(&store, "call-x", "proc-x");

    let listed = store
        .list_sessions_for_savings(BASE_NS, BASE_NS + 6 * STEP_NS, Some("proc-x"))
        .unwrap();
    assert_eq!(listed.len(), 1);
    assert_eq!(
        listed[0].agent_name.as_deref(),
        Some("proc-x"),
        "the returned label must resolve like the filter does"
    );

    let single = store
        .get_session_for_savings("sess-x")
        .unwrap()
        .expect("the session must exist");
    assert_eq!(single.agent_name.as_deref(), Some("proc-x"));

    let sessions = store
        .list_sessions(BASE_NS, BASE_NS + 6 * STEP_NS, true)
        .unwrap();
    let session = sessions
        .iter()
        .find(|s| s.session_id == "sess-x")
        .expect("the session must be listed");
    assert_eq!(session.agent_name.as_deref(), Some("proc-x"));
    cleanup_db(&path);
}

#[test]
fn agent_filters_and_labels_treat_blank_agent_name_as_process_name() {
    let (store, path) = create_populated_store("blank_agent_parity");
    {
        let conn = store.conn.lock().unwrap();
        conn.execute(
            "INSERT INTO genai_events (
                call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,
                provider, model, input_tokens, output_tokens, total_tokens,
                session_id, trace_id, conversation_id, agent_name, pid,
                status, event_json, process_name
             ) VALUES (
                'call-blank', 'llm_call', ?1, ?2, ?3,
                'openai', 'gpt-4', 111, 222, 333,
                'sess-blank', 'trace-blank', 'conv-blank', '   ', 101,
                'complete', '{}', 'proc-blank'
             )",
            params![BASE_NS, BASE_NS + STEP_NS, STEP_NS],
        )
        .unwrap();
    }

    let activities = store.list_agent_activity_summaries().unwrap();
    assert!(
        activities.iter().any(|a| a.agent_name == "proc-blank"),
        "activity summary already resolves blank agent_name to process_name"
    );

    let names = store
        .list_agent_names(BASE_NS, BASE_NS + 6 * STEP_NS, true)
        .unwrap();
    assert!(
        names.iter().any(|n| n == "proc-blank"),
        "list_agent_names must fall back to process_name when agent_name is blank: {names:?}"
    );

    let ts = store
        .get_token_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, Some("proc-blank"), 1)
        .unwrap();
    assert_eq!(ts.len(), 1, "token timeseries must match process_name");
    assert_eq!(ts[0].total_tokens, 333);

    let mts = store
        .get_model_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, Some("proc-blank"), 1)
        .unwrap();
    assert_eq!(mts.len(), 1, "model timeseries must match process_name");
    assert_eq!(mts[0].total_tokens, 333);

    let latency_all = store
        .get_latency_metrics(BASE_NS, BASE_NS + 6 * STEP_NS, None)
        .unwrap();
    assert!(
        latency_all
            .iter()
            .any(|m| m.agent_name.as_deref() == Some("proc-blank")),
        "unfiltered latency metrics must resolve blank agent_name to process_name"
    );
    let latency_filtered = store
        .get_latency_metrics(BASE_NS, BASE_NS + 6 * STEP_NS, Some("proc-blank"))
        .unwrap();
    assert_eq!(latency_filtered.len(), 1);

    let summary = store.get_agent_token_summary().unwrap();
    assert!(
        summary.iter().any(|s| s.agent_name == "proc-blank"),
        "agent token summary must resolve blank agent_name to process_name"
    );

    let savings = store
        .list_sessions_for_savings(BASE_NS, BASE_NS + 6 * STEP_NS, Some("proc-blank"))
        .unwrap();
    assert_eq!(savings.len(), 1);
    assert_eq!(savings[0].agent_name.as_deref(), Some("proc-blank"));

    let single = store
        .get_session_for_savings("sess-blank")
        .unwrap()
        .expect("sess-blank exists");
    assert_eq!(single.agent_name.as_deref(), Some("proc-blank"));

    let sessions = store
        .list_sessions(BASE_NS, BASE_NS + 6 * STEP_NS, true)
        .unwrap();
    let sess = sessions
        .iter()
        .find(|s| s.session_id == "sess-blank")
        .expect("sess-blank listed");
    assert_eq!(sess.agent_name.as_deref(), Some("proc-blank"));

    let events = store
        .get_events_in_time_range(BASE_NS, BASE_NS + 6 * STEP_NS, Some("proc-blank"))
        .unwrap();
    assert_eq!(events.len(), 1);
    assert_eq!(events[0].call_id.as_deref(), Some("call-blank"));

    cleanup_db(&path);
}

#[test]
fn savings_sessions_agent_filter_matches_case_insensitively() {
    let (store, path) = create_populated_store("sav_case");
    let lower = store
        .list_sessions_for_savings(BASE_NS, BASE_NS + 6 * STEP_NS, Some("agent-a"))
        .unwrap();
    let upper = store
        .list_sessions_for_savings(BASE_NS, BASE_NS + 6 * STEP_NS, Some("AGENT-A"))
        .unwrap();
    assert_eq!(
        upper.len(),
        lower.len(),
        "agent match must be case-insensitive"
    );
    assert_eq!(upper[0].session_id, lower[0].session_id);
    cleanup_db(&path);
}

#[test]
fn test_get_agent_token_summary() {
    let (store, path) = create_populated_store("agent_summary");
    let r = store.get_agent_token_summary().unwrap();
    assert_eq!(r.len(), 2);
    // ORDER BY total_tokens DESC
    assert_eq!(r[0].agent_name, "agent-b");
    assert_eq!(r[0].total_tokens, 825);
    assert_eq!(r[0].request_count, 2);
    assert_eq!(r[1].agent_name, "agent-a");
    assert_eq!(r[1].total_tokens, 750);
    assert_eq!(r[1].request_count, 4);
    cleanup_db(&path);
}

/// Cache accounting differs by provider, and these aggregations recompute the
/// totals in SQL instead of reading the stored `total_tokens` column. Figures
/// come from captured traffic: an Anthropic call, which reports the cache
/// counters outside `input_tokens`, and a Qoder CLI call, whose OpenAI-style
/// gateway already counts them inside `prompt_tokens`.
#[test]
fn test_token_aggregations_apply_provider_cache_rule() {
    let path =
        std::env::temp_dir().join(format!("test_genai_cache_rule_{}.db", std::process::id()));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();

    let sql = "INSERT INTO genai_events (\
               call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
               provider, model, input_tokens, output_tokens, total_tokens,\
               cache_creation_tokens, cache_read_tokens,\
               agent_name, pid, status, event_json, process_name,\
               session_id, conversation_id\
               ) VALUES (?1,'llm_call',?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,'complete','{}',?14,?15,?16)";
    {
        let conn = store.conn.lock().unwrap();
        conn.execute(
            sql,
            params![
                "anthropic-call",
                BASE_NS,
                BASE_NS + STEP_NS,
                STEP_NS,
                "anthropic",
                "claude-opus-5",
                1111_i64,
                803_i64,
                26490_i64,
                0_i64,
                24576_i64,
                "claude",
                1_i32,
                "proc-claude",
                "sess-anthropic",
                "conv-anthropic"
            ],
        )
        .unwrap();
        conn.execute(
            sql,
            params![
                "openai-call",
                BASE_NS + STEP_NS,
                BASE_NS + 2 * STEP_NS,
                STEP_NS,
                "openai",
                "gpt-4o",
                74302_i64,
                170_i64,
                74472_i64,
                0_i64,
                71552_i64,
                "qodercli",
                2_i32,
                "proc-node",
                "sess-openai",
                "conv-openai"
            ],
        )
        .unwrap();
    }

    let ts = store
        .get_token_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, None, 1)
        .unwrap();
    assert_eq!(ts.len(), 1);
    // Anthropic contributes 1111 + 24576; OpenAI contributes 74302 as reported.
    assert_eq!(ts[0].input_tokens, 99_989);
    assert_eq!(ts[0].output_tokens, 973);
    // Adding the OpenAI cache read a second time would report 172514 here.
    assert_eq!(ts[0].total_tokens, 100_962);

    let by_agent = store.get_agent_token_summary().unwrap();
    assert_eq!(by_agent.len(), 2);
    assert_eq!(by_agent[0].agent_name, "qodercli");
    assert_eq!(by_agent[0].input_tokens, 74_302);
    assert_eq!(by_agent[0].total_tokens, 74_472);
    assert_eq!(by_agent[1].agent_name, "claude");
    assert_eq!(by_agent[1].input_tokens, 25_687);
    assert_eq!(by_agent[1].total_tokens, 26_490);

    let by_model = store
        .get_model_timeseries(BASE_NS, BASE_NS + 6 * STEP_NS, None, 1)
        .unwrap();
    let gpt = by_model.iter().find(|b| b.model == "gpt-4o").unwrap();
    assert_eq!(gpt.total_tokens, 74_472);
    let claude = by_model
        .iter()
        .find(|b| b.model == "claude-opus-5")
        .unwrap();
    assert_eq!(claude.total_tokens, 26_490);

    // Session-scoped queries feed the sessions list and the Token Savings page,
    // and aggregate the same way.
    let savings = store
        .list_sessions_for_savings(BASE_NS, BASE_NS + 6 * STEP_NS, None)
        .unwrap();
    let openai_session = savings
        .iter()
        .find(|s| s.session_id == "sess-openai")
        .unwrap();
    assert_eq!(openai_session.total_input_tokens, 74_302);
    let anthropic_session = savings
        .iter()
        .find(|s| s.session_id == "sess-anthropic")
        .unwrap();
    assert_eq!(anthropic_session.total_input_tokens, 25_687);

    let single = store
        .get_session_for_savings("sess-openai")
        .unwrap()
        .expect("session should exist");
    assert_eq!(single.total_input_tokens, 74_302);

    let sessions = store
        .list_sessions(BASE_NS, BASE_NS + 6 * STEP_NS, true)
        .unwrap();
    let listed = sessions
        .iter()
        .find(|s| s.session_id == "sess-openai")
        .unwrap();
    assert_eq!(listed.total_input_tokens, 74_302);

    let traces = store
        .list_traces_by_session("sess-openai", None, None, true)
        .unwrap();
    assert_eq!(traces.len(), 1);
    assert_eq!(traces[0].total_input_tokens, 74_302);

    cleanup_db(&path);
}

#[test]
fn agent_token_summary_merges_case_variants_like_agent_activity() {
    // These summaries back the Prometheus `agent="..."` labels, and the agent
    // activity list groups the same rows case-insensitively; a case variant
    // used to expose one agent as two series with partial counts.
    let path = std::env::temp_dir().join(format!(
        "test_genai_agent_tokens_case_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    let sql = "INSERT INTO genai_events (\
               call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
               provider, model, input_tokens, output_tokens, total_tokens,\
               session_id, trace_id, conversation_id, agent_name, pid,\
               status, tool_call_ids, event_json, process_name, user_query\
               ) VALUES (?1,'llm_call',?2,?3,?4,'openai','gpt-4',?5,?6,?7,\
               ?8,?9,?10,?11,100,'complete',NULL,'{}',NULL,NULL)";
    {
        let conn = store.conn.lock().unwrap();
        for (call_id, agent, input, output) in [
            ("upper", "Qoder", 10_i64, 5_i64),
            ("lower", "qoder", 20_i64, 8_i64),
        ] {
            conn.execute(
                sql,
                params![
                    call_id,
                    BASE_NS,
                    BASE_NS + STEP_NS,
                    STEP_NS,
                    input,
                    output,
                    input + output,
                    "sess-q",
                    "trace-q",
                    "conv-q",
                    agent
                ],
            )
            .unwrap();
        }
    }

    let summaries = store.get_agent_token_summary().unwrap();
    let qoder: Vec<_> = summaries
        .iter()
        .filter(|s| s.agent_name.eq_ignore_ascii_case("qoder"))
        .collect();
    assert_eq!(
        qoder.len(),
        1,
        "one agent must not become two series: {summaries:?}"
    );
    assert_eq!(qoder[0].agent_name, "Qoder");
    assert_eq!(qoder[0].request_count, 2);
    assert_eq!(qoder[0].total_tokens, 43);
    cleanup_db(&path);
}

#[test]
fn test_get_agent_token_summary_empty() {
    let path = std::env::temp_dir().join(format!("test_genai_ats_empty_{}.db", std::process::id()));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    assert!(store.get_agent_token_summary().unwrap().is_empty());
    cleanup_db(&path);
}

// ─── session.rs tests ─────────────────────────────────────────────────────────

#[test]
fn test_list_sessions() {
    let (store, path) = create_populated_store("list_sess");
    let r = store
        .list_sessions(BASE_NS, BASE_NS + 6 * STEP_NS, true)
        .unwrap();
    assert_eq!(r.len(), 2);
    // sess-1 last_seen=base+5s > sess-2 base+4s
    assert_eq!(r[0].session_id, "sess-1");
    assert_eq!(r[0].conversation_count, 2);
    assert_eq!(r[0].total_input_tokens, 500);
    // Only call-3 in sess-1 carries a user_query, so it is both preview ends.
    assert_eq!(r[0].first_user_query.as_deref(), Some("what is rust"));
    assert_eq!(r[0].last_user_query.as_deref(), Some("what is rust"));
    assert_eq!(r[1].session_id, "sess-2");
    assert_eq!(r[1].total_input_tokens, 550);
    assert_eq!(r[1].first_user_query, None);
    assert_eq!(r[1].last_user_query, None);
    cleanup_db(&path);
}

#[test]
fn test_list_sessions_for_savings() {
    let (store, path) = create_populated_store("savings_no_agent");
    let r = store
        .list_sessions_for_savings(BASE_NS, BASE_NS + 6 * STEP_NS, None)
        .unwrap();
    assert_eq!(r.len(), 2);
    cleanup_db(&path);
}

#[test]
fn test_list_sessions_for_savings_with_agent_filter() {
    let (store, path) = create_populated_store("savings_agent");
    let r = store
        .list_sessions_for_savings(BASE_NS, BASE_NS + 6 * STEP_NS, Some("agent-b"))
        .unwrap();
    assert_eq!(r.len(), 1);
    assert_eq!(r[0].session_id, "sess-2");
    assert_eq!(r[0].request_count, 2);
    cleanup_db(&path);
}

#[test]
fn test_get_session_for_savings() {
    let (store, path) = create_populated_store("get_savings");
    let s = store.get_session_for_savings("sess-1").unwrap().unwrap();
    assert_eq!(s.session_id, "sess-1");
    assert_eq!(s.total_input_tokens, 500);
    assert_eq!(s.total_output_tokens, 250);
    assert_eq!(s.request_count, 4);
    cleanup_db(&path);
}

#[test]
fn test_get_session_for_savings_not_found() {
    let (store, path) = create_populated_store("get_savings_404");
    assert!(
        store
            .get_session_for_savings("nonexistent")
            .unwrap()
            .is_none()
    );
    cleanup_db(&path);
}

#[test]
fn test_get_call_turn_indices() {
    let (store, path) = create_populated_store("call_turns");
    let m = store.get_call_turn_indices(&["sess-1"]).unwrap();
    assert_eq!(m.len(), 4);
    assert_eq!(m["call-1"], 1);
    assert_eq!(m["call-2"], 2);
    assert_eq!(m["call-3"], 3);
    assert_eq!(m["call-6"], 4);
    cleanup_db(&path);
}

#[test]
fn test_get_tool_call_turn_indices() {
    let (store, path) = create_populated_store("tc_turns");
    let m = store.get_tool_call_turn_indices(&["sess-1"]).unwrap();
    assert_eq!(m["tc-1"].turn_index, 1);
    assert_eq!(m["tc-1"].session_id, "sess-1");
    assert_eq!(m["tc-2"].turn_index, 1);
    assert!(m.contains_key("call-1"));
    cleanup_db(&path);
}

/// A single `llm_call` row with a NULL `call_id` must not error the whole
/// turn map (which `get_token_savings` would then drop via `unwrap_or_default`
/// for EVERY session). The Rust writer always binds a non-NULL call_id, so a
/// NULL row can only come from a foreign writer of the same DB; the reader
/// must still keep all valid entries.
#[test]
fn turn_indices_survive_a_null_call_id_row() {
    let (store, path) = create_populated_store("tc_null_call_id");
    {
        // Fixture-only raw insert: simulate a foreign writer's malformed
        // pending row, timestamped after every valid sess-1 row so the
        // expected turn indices below are order-independent.
        let conn = store.conn.lock().unwrap();
        conn.execute(
            "INSERT INTO genai_events (\
             call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
             provider, model, input_tokens, output_tokens, total_tokens,\
             session_id, trace_id, conversation_id, agent_name, pid,\
             status, tool_call_ids, event_json, process_name, user_query\
             ) VALUES (NULL,'llm_call',?1,?2,?3,'openai','gpt-4',1,1,2,\
             'sess-1','trace-1','conv-1','agent-a',100,'pending',NULL,'{}','proc-a',NULL)",
            params![BASE_NS + 6 * STEP_NS, BASE_NS + 7 * STEP_NS, STEP_NS],
        )
        .unwrap();
    }

    let m = store
        .get_tool_call_turn_indices(&["sess-1", "sess-2"])
        .unwrap();

    // Valid sess-1 entries survive with their expected turns.
    assert_eq!(m["tc-1"].turn_index, 1);
    assert_eq!(m["tc-2"].turn_index, 1);
    assert_eq!(m["call-1"].turn_index, 1);
    assert_eq!(m["call-2"].turn_index, 2);
    assert_eq!(m["call-3"].turn_index, 3);
    assert_eq!(m["call-6"].turn_index, 4);
    // The malformed row must not poison other sessions either.
    assert_eq!(m["call-4"].turn_index, 1);
    assert!(m.contains_key("call-5"));
    cleanup_db(&path);
}

#[test]
fn get_tool_call_turn_indices_skips_empty_ids() {
    let (store, path) = create_populated_store("tc_empty_id");
    {
        let conn = store.conn.lock().unwrap();
        // Leading row with empty call_id and only empty tool_call_ids must neither enter
        // the map nor shift subsequent turn indices.
        conn.execute(
            "INSERT INTO genai_events (\
             call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
             provider, model, input_tokens, output_tokens, total_tokens,\
             session_id, trace_id, conversation_id, agent_name, pid,\
             status, tool_call_ids, event_json, process_name, user_query\
             ) VALUES ('','llm_call',?1,?2,?3,'openai','gpt-4',1,1,2,\
             'sess-1','trace-1','conv-1','agent-a',100,'completed','[\"\"]','{}','proc-a',NULL)",
            params![BASE_NS - STEP_NS, BASE_NS, STEP_NS],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO genai_events (\
             call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
             provider, model, input_tokens, output_tokens, total_tokens,\
             session_id, trace_id, conversation_id, agent_name, pid,\
             status, tool_call_ids, event_json, process_name, user_query\
             ) VALUES ('','llm_call',?1,?2,?3,'openai','gpt-4',1,1,2,\
             'sess-1','trace-1','conv-1','agent-a',100,'completed','[\"\",\"tc-after-empty\"]','{}','proc-a',NULL)",
            params![BASE_NS + 6 * STEP_NS, BASE_NS + 7 * STEP_NS, STEP_NS],
        )
        .unwrap();
    }

    let m = store.get_tool_call_turn_indices(&["sess-1"]).unwrap();

    assert!(
        !m.contains_key(""),
        "empty call_id / tool_call_id entries must not enter turn map"
    );
    assert!(m.contains_key("tc-after-empty"));
    assert_eq!(m["tc-1"].turn_index, 1);
    cleanup_db(&path);
}

/// The plain call-turn reader must survive the same NULL `call_id` row its
/// sibling `get_tool_call_turn_indices` already skips (#5265): a NULL (only
/// producible by a foreign writer) must not error the whole map, and the
/// valid entries of every session must survive.
#[test]
fn call_turn_indices_survives_null_call_id_row() {
    let (store, path) = create_populated_store("call_turns_null_id");
    {
        // Fixture-only raw insert: the malformed row is timestamped after
        // every valid sess-1 row so the expected turn indices below are
        // order-independent.
        let conn = store.conn.lock().unwrap();
        conn.execute(
            "INSERT INTO genai_events (\
             call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
             provider, model, input_tokens, output_tokens, total_tokens,\
             session_id, trace_id, conversation_id, agent_name, pid,\
             status, tool_call_ids, event_json, process_name, user_query\
             ) VALUES (NULL,'llm_call',?1,?2,?3,'openai','gpt-4',1,1,2,\
             'sess-1','trace-1','conv-1','agent-a',100,'pending',NULL,'{}','proc-a',NULL)",
            params![BASE_NS + 6 * STEP_NS, BASE_NS + 7 * STEP_NS, STEP_NS],
        )
        .unwrap();
    }

    let m = store.get_call_turn_indices(&["sess-1", "sess-2"]).unwrap();

    // Valid sess-1 entries survive with their expected turns.
    assert_eq!(m["call-1"], 1);
    assert_eq!(m["call-2"], 2);
    assert_eq!(m["call-3"], 3);
    assert_eq!(m["call-6"], 4);
    // The malformed row must not poison other sessions either.
    assert_eq!(m["call-4"], 1);
    assert!(m.contains_key("call-5"));
    cleanup_db(&path);
}

/// A skipped NULL `call_id` row must not consume a turn number either. The
/// existing tests place that row last, which hides the shift: when it precedes
/// a session's calls, every later call was numbered one turn too high, and the
/// savings horizon derived from the highest turn index was inflated with it.
#[test]
fn null_call_id_row_before_calls_keeps_turn_indices() {
    let (store, path) = create_populated_store("tc_null_call_id_first");
    {
        // Fixture-only raw insert: a foreign writer's malformed row, placed
        // before every valid sess-1 row.
        let conn = store.conn.lock().unwrap();
        conn.execute(
            "INSERT INTO genai_events (\
             call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
             provider, model, input_tokens, output_tokens, total_tokens,\
             session_id, trace_id, conversation_id, agent_name, pid,\
             status, tool_call_ids, event_json, process_name, user_query\
             ) VALUES (NULL,'llm_call',?1,?2,?3,'openai','gpt-4',1,1,2,\
             'sess-1','trace-1','conv-1','agent-a',100,'pending',NULL,'{}','proc-a',NULL)",
            params![BASE_NS - STEP_NS, BASE_NS, STEP_NS],
        )
        .unwrap();
    }

    let m = store.get_call_turn_indices(&["sess-1"]).unwrap();
    assert_eq!(m["call-1"], 1);
    assert_eq!(m["call-2"], 2);
    assert_eq!(m["call-3"], 3);
    assert_eq!(m["call-6"], 4);

    let tool = store.get_tool_call_turn_indices(&["sess-1"]).unwrap();
    assert_eq!(tool["tc-1"].turn_index, 1);
    assert_eq!(tool["tc-2"].turn_index, 1);
    assert_eq!(tool["call-2"].turn_index, 2);
    assert_eq!(tool["call-6"].turn_index, 4);
    cleanup_db(&path);
}

#[test]
fn test_list_traces_by_session() {
    let (store, path) = create_populated_store("traces");
    let r = store
        .list_traces_by_session("sess-1", None, None, true)
        .unwrap();
    assert_eq!(r.len(), 2);
    let c1 = r.iter().find(|t| t.conversation_id == "conv-1").unwrap();
    assert_eq!(c1.call_count, 3);
    assert_eq!(c1.total_input_tokens, 350); // 100+200+50
    let c2 = r.iter().find(|t| t.conversation_id == "conv-2").unwrap();
    assert_eq!(c2.call_count, 1);
    assert_eq!(c2.user_query.as_deref(), Some("what is rust"));
    cleanup_db(&path);
}

#[test]
fn test_list_traces_by_session_user_query_is_the_earliest() {
    // MIN(user_query) is a lexicographic aggregate: with the conversation
    // opening on "zebra" and a later turn asking "apple" it reported "apple"
    // as the conversation's first query.
    let path = std::env::temp_dir().join(format!(
        "test_genai_trace_first_query_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();

    let sql = "INSERT INTO genai_events (\
               call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
               provider, model, input_tokens, output_tokens, total_tokens,\
               session_id, trace_id, conversation_id, agent_name, pid,\
               status, tool_call_ids, event_json, process_name, user_query\
               ) VALUES (?1,'llm_call',?2,?3,?4,?5,?6,?7,?8,?9,\
               ?10,?11,?12,?13,?14,?15,?16,'{}',?17,?18)";
    {
        let conn = store.conn.lock().unwrap();
        for (call_id, offset, query) in [
            ("call-zebra", 0_i64, "zebra"),
            ("call-apple", STEP_NS, "apple"),
        ] {
            conn.execute(
                sql,
                params![
                    call_id,
                    BASE_NS + offset,
                    BASE_NS + offset + STEP_NS,
                    STEP_NS,
                    "openai",
                    "gpt-4",
                    1_i64,
                    1_i64,
                    2_i64,
                    "sess-q",
                    "trace-q",
                    "conv-q",
                    "agent-a",
                    100_i64,
                    "complete",
                    "[]",
                    "proc",
                    query
                ],
            )
            .unwrap();
        }
    }

    let r = store
        .list_traces_by_session("sess-q", None, None, true)
        .unwrap();
    assert_eq!(r.len(), 1);
    assert_eq!(
        r[0].user_query.as_deref(),
        Some("zebra"),
        "the first query is the earliest in time, not the smallest string"
    );
    cleanup_db(&path);
}

#[test]
fn test_list_traces_by_session_with_time_range() {
    let (store, path) = create_populated_store("traces_range");
    let r = store
        .list_traces_by_session("sess-1", Some(BASE_NS), Some(BASE_NS + STEP_NS), true)
        .unwrap();
    assert_eq!(r.len(), 1); // only conv-1
    assert_eq!(r[0].call_count, 2); // call-1, call-2
    cleanup_db(&path);
}

#[test]
fn test_list_agent_names() {
    let (store, path) = create_populated_store("agent_names");
    let r = store
        .list_agent_names(BASE_NS, BASE_NS + 6 * STEP_NS, false)
        .unwrap();
    assert_eq!(r, vec!["agent-a", "agent-b"]);
    cleanup_db(&path);
}

#[test]
fn test_list_agent_names_excludes_auxiliary_by_default() {
    // The list feeds the dashboard's agent filter. Sessions whose only calls
    // are auxiliary kinds are hidden by /api/sessions by default, so offering
    // their agents in the filter produced a selectable label that matched no
    // visible session.
    let path = std::env::temp_dir().join(format!(
        "test_genai_agent_names_aux_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        for (call_id, agent, kind) in [
            ("aux-main", "main-agent", "main"),
            ("aux-search", "search-helper", "web_search"),
            // Recap can form a session on its own (#7271), so the session
            // predicate keeps it; analyzer-only background sessions stay
            // hidden.
            ("aux-recap", "recap-agent", "recap"),
            ("aux-analyzer", "bg-analyzer", "analyzer"),
        ] {
            conn.execute(
                "INSERT INTO genai_events
                 (event_type, status, call_id, start_timestamp_ns, end_timestamp_ns,
                  agent_name, process_name, provider, model, call_kind, event_json)
                 VALUES ('llm_call', 'complete', ?1, ?2, ?3, ?4, ?4, 'openai', 'gpt-4', ?5, '{}')",
                params![call_id, BASE_NS, BASE_NS + STEP_NS, agent, kind],
            )
            .unwrap();
        }
    }

    let names = store
        .list_agent_names(BASE_NS, BASE_NS + 6 * STEP_NS, false)
        .unwrap();
    assert_eq!(names, vec!["main-agent", "recap-agent"]);

    let all = store
        .list_agent_names(BASE_NS, BASE_NS + 6 * STEP_NS, true)
        .unwrap();
    assert_eq!(
        all,
        vec!["bg-analyzer", "main-agent", "recap-agent", "search-helper"]
    );
    cleanup_db(&path);
}

#[test]
fn test_list_agent_names_falls_back_to_process_name() {
    // A call recorded without an agent name is attributed to its process by
    // every other view; the filter list must offer that label too, or the
    // dashboard shows sessions under an agent that cannot be selected.
    let path = std::env::temp_dir().join(format!(
        "test_genai_agent_names_fallback_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        conn.execute(
            "INSERT INTO genai_events
             (event_type, status, call_id, start_timestamp_ns, end_timestamp_ns,
              agent_name, process_name, provider, model, event_json)
             VALUES ('llm_call', 'complete', 'c-fallback', ?1, ?2, NULL, 'fallback-agent',
                     'openai', 'gpt-4', '{}')",
            params![BASE_NS, BASE_NS + STEP_NS],
        )
        .unwrap();
    }

    let names = store
        .list_agent_names(BASE_NS, BASE_NS + 6 * STEP_NS, false)
        .unwrap();
    assert_eq!(names, vec!["fallback-agent"]);
    cleanup_db(&path);
}

#[test]
fn test_list_agent_names_merges_case_variants() {
    // The agent-names list feeds the dashboard's agent filter, and every
    // agent-filtered query matches case-insensitively, so case variants of
    // one agent must be a single entry — two spellings offered the same agent
    // twice while every other view (latency, timeseries, savings) merges it.
    let (store, path) = create_populated_store("agent_names_case");
    {
        let conn = store.conn.lock().unwrap();
        let sql = "INSERT INTO genai_events (\
                   call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
                   provider, model, input_tokens, output_tokens, total_tokens,\
                   session_id, trace_id, conversation_id, agent_name, pid,\
                   status, tool_call_ids, event_json, process_name, user_query\
                   ) VALUES (?1,'llm_call',?2,?3,?4,?5,?6,?7,?8,?9,\
                   ?10,?11,?12,?13,?14,?15,?16,'{}',?17,?18)";
        for (call_id, agent, start) in [
            ("case-1", "Qoder", BASE_NS),
            ("case-2", "qoder", BASE_NS + STEP_NS),
        ] {
            conn.execute(
                sql,
                params![
                    call_id,
                    start,
                    start + STEP_NS,
                    STEP_NS,
                    "openai",
                    "gpt-4",
                    10_i64,
                    10_i64,
                    20_i64,
                    "sess-case",
                    "trace-case",
                    "conv-case",
                    agent,
                    100_i32,
                    "complete",
                    None::<&str>,
                    "proc-case",
                    None::<&str>
                ],
            )
            .unwrap();
        }
    }
    let names = store
        .list_agent_names(BASE_NS, BASE_NS + 6 * STEP_NS, false)
        .unwrap();
    let qoder_entries: Vec<&String> = names
        .iter()
        .filter(|n| n.eq_ignore_ascii_case("qoder"))
        .collect();
    assert_eq!(
        qoder_entries.len(),
        1,
        "case variants of one agent must be a single filter entry: {names:?}"
    );
    assert_eq!(qoder_entries[0].as_str(), "Qoder", "stable MIN spelling");
    // The pre-existing rows keep their entries.
    assert!(names.contains(&"agent-a".to_string()));
    assert!(names.contains(&"agent-b".to_string()));
    cleanup_db(&path);
}

#[test]
fn test_lookup_session_for_pid() {
    let (store, path) = create_populated_store("lookup_pid");
    assert_eq!(
        store.lookup_session_for_pid(100).unwrap().as_deref(),
        Some("sess-1")
    );
    assert!(store.lookup_session_for_pid(999).unwrap().is_none());
    cleanup_db(&path);
}

#[test]
fn test_update_session_id() {
    let (store, path) = create_populated_store("update_sess");
    store.update_session_id("call-1", "sess-new").unwrap();
    let conn = store.conn.lock().unwrap();
    let sid: String = conn
        .query_row(
            "SELECT session_id FROM genai_events WHERE call_id = 'call-1'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(sid, "sess-new");
    drop(conn);
    cleanup_db(&path);
}

// ─── events.rs tests ──────────────────────────────────────────────────────────

#[test]
fn trace_event_detail_tokens_match_billed_usage() {
    let path = std::env::temp_dir().join(format!(
        "test_genai_trace_detail_tokens_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();

    // Every row has 2,000 cache creation and 50,000 cache read tokens.
    // Only legacy Anthropic input excludes those counters.
    for (id, provider, includes_cache, input, output, raw_total, expected) in [
        (
            "legacy",
            "Anthropic",
            0,
            10,
            Some(500),
            Some(510),
            (52_010, 500, 52_510),
        ),
        (
            "modern",
            "anthropic",
            1,
            52_010,
            Some(500),
            Some(52_510),
            (52_010, 500, 52_510),
        ),
        (
            "openai",
            "openai",
            0,
            60_000,
            Some(300),
            Some(60_300),
            (60_000, 300, 60_300),
        ),
        (
            "partial-legacy",
            "anthropic",
            0,
            100,
            None,
            None,
            (52_100, 0, 52_100),
        ),
        (
            "partial-openai",
            "openai",
            0,
            100,
            None,
            None,
            (100, 0, 100),
        ),
    ] {
        store
            .conn
            .lock()
            .unwrap()
            .execute(
                "INSERT INTO genai_events (
                event_type, event_json, status, trace_id, conversation_id, session_id, agent_name,
                start_timestamp_ns, provider, input_tokens_includes_cache, input_tokens,
                output_tokens, total_tokens, cache_creation_tokens, cache_read_tokens
             ) VALUES ('llm_call', '{}', ?1, ?2, ?2, ?2, ?2, ?3, ?4, ?5, ?6, ?7, ?8, 2000, 50000)",
                params![
                    if output.is_some() {
                        "complete"
                    } else {
                        "interrupted"
                    },
                    id,
                    BASE_NS,
                    provider,
                    includes_cache,
                    input,
                    output,
                    raw_total
                ],
            )
            .unwrap();

        let stats = store
            .get_token_timeseries(BASE_NS, BASE_NS, Some(id), 1)
            .unwrap();
        assert_eq!(stats.len(), 1, "{id}");
        assert_eq!(
            (
                stats[0].input_tokens,
                stats[0].output_tokens,
                stats[0].total_tokens
            ),
            expected,
            "{id} timeseries"
        );
        for (reader, rows) in [
            ("trace", store.get_trace_events(id).unwrap()),
            (
                "conversation",
                store.get_events_by_conversation(id).unwrap(),
            ),
            ("session", store.get_events_by_session(id).unwrap()),
            (
                "agent range",
                store
                    .get_events_in_time_range(BASE_NS, BASE_NS, Some(id))
                    .unwrap(),
            ),
            (
                "range",
                store
                    .get_events_in_time_range(BASE_NS, BASE_NS, None)
                    .unwrap(),
            ),
        ] {
            let event = rows
                .iter()
                .find(|row| row.trace_id.as_deref() == Some(id))
                .unwrap();
            assert_eq!(
                (event.input_tokens, event.output_tokens, event.total_tokens),
                expected,
                "{id} via {reader}"
            );
        }
    }
    cleanup_db(&path);
}

#[test]
fn test_get_trace_events() {
    let (store, path) = create_populated_store("trace_events");
    let r = store.get_trace_events("trace-1").unwrap();
    assert_eq!(r.len(), 3); // call-1, call-2, call-6
    assert_eq!(r[0].call_id.as_deref(), Some("call-1"));
    assert_eq!(r[0].input_tokens, 100);
    assert_eq!(r[2].call_id.as_deref(), Some("call-6"));
    cleanup_db(&path);
}

/// trace_id (per-call response id) and conversation_id are distinct
/// namespaces: the trace-detail query must never match a conversation id.
#[test]
fn test_get_trace_events_never_matches_conversation_id() {
    let (store, path) = create_populated_store("trace_ns_separation");
    assert!(!store.get_trace_events("trace-1").unwrap().is_empty());
    assert!(store.get_trace_events("conv-1").unwrap().is_empty());
    cleanup_db(&path);
}

#[test]
fn test_get_events_by_conversation() {
    let (store, path) = create_populated_store("conv_events");
    let r = store.get_events_by_conversation("conv-3").unwrap();
    assert_eq!(r.len(), 2);
    assert_eq!(r[0].call_id.as_deref(), Some("call-4"));
    assert_eq!(r[1].call_id.as_deref(), Some("call-5"));
    cleanup_db(&path);
}

#[test]
fn test_get_events_by_session() {
    let (store, path) = create_populated_store("sess_events");
    let r = store.get_events_by_session("sess-2").unwrap();
    assert_eq!(r.len(), 2);
    assert_eq!(r[0].model.as_deref(), Some("claude-3"));
    cleanup_db(&path);
}

#[test]
fn test_get_events_in_time_range() {
    let (store, path) = create_populated_store("range_events");
    let r = store
        .get_events_in_time_range(BASE_NS + 2 * STEP_NS, BASE_NS + 3 * STEP_NS, None)
        .unwrap();
    assert_eq!(r.len(), 2); // call-3, call-4
    cleanup_db(&path);
}

#[test]
fn test_get_events_in_time_range_with_agent_filter() {
    let (store, path) = create_populated_store("range_agent");
    let r = store
        .get_events_in_time_range(BASE_NS, BASE_NS + 6 * STEP_NS, Some("agent-b"))
        .unwrap();
    assert_eq!(r.len(), 2); // call-4, call-5
    cleanup_db(&path);
}

#[test]
fn test_get_events_in_time_range_matches_agent_case_insensitively() {
    let (store, path) = create_populated_store("range_agent_case");
    // The stored rows are `agent-b`; a filter in another case must select the
    // same rows, exactly as `get_latency_metrics` and the timeseries queries
    // already do (COALESCE(agent_name, process_name) COLLATE NOCASE).
    let r = store
        .get_events_in_time_range(BASE_NS, BASE_NS + 6 * STEP_NS, Some("AGENT-B"))
        .unwrap();
    assert_eq!(r.len(), 2); // call-4, call-5
    let latency = store
        .get_latency_metrics(BASE_NS, BASE_NS + 6 * STEP_NS, Some("AGENT-B"))
        .unwrap();
    assert_eq!(latency.len(), 1);
    assert_eq!(latency[0].call_count, 1); // call-4 (call-5 is still pending)
    cleanup_db(&path);
}

// ─── preference window tests ──────────────────────────────────────────────────

/// Insert `n` completed main-flow llm_call rows with strictly increasing
/// timestamps starting at `base`, plus optional out-of-filter rows.
fn insert_window_rows(store: &GenAISqliteStore, n: i64, base: i64, step: i64) {
    let sql = "INSERT INTO genai_events (\
               call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns,\
               provider, model, input_tokens, output_tokens, total_tokens,\
               session_id, trace_id, conversation_id, agent_name, pid,\
               status, tool_call_ids, event_json, process_name, user_query, call_kind\
               ) VALUES (?1,'llm_call',?2,?3,?4,?5,?6,?7,?8,?9,\
               ?10,?11,?12,?13,?14,?15,?16,'{}',?17,?18,?19)";
    let conn = store.conn.lock().unwrap();
    for i in 0..n {
        let ts = base + i * step;
        conn.execute(
            sql,
            params![
                format!("pw-{i}"),
                ts,
                ts + step,
                step,
                "openai",
                "gpt-4",
                10_i64,
                10_i64,
                20_i64,
                "sess-pw",
                "trace-pw",
                "conv-pw",
                "agent-a",
                1_i32,
                "complete",
                "[]",
                "proc-a",
                format!("query {i}"),
                "main"
            ],
        )
        .unwrap();
    }
}

fn window_store(suffix: &str) -> (GenAISqliteStore, std::path::PathBuf) {
    let path = std::env::temp_dir().join(format!(
        "test_genai_prefwin_{suffix}_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    (store, path)
}

#[test]
fn preference_window_keeps_newest_rows_when_capped() {
    // Over the cap the window must keep the NEWEST rows — the previous
    // ASC-first LIMIT kept the oldest, freezing every preference view on
    // the start of the window.
    let (store, path) = window_store("capped");
    let n = (PREFERENCE_WINDOW_MAX_ROWS + 40) as i64;
    let base = 1_000_000_000i64;
    let step = 1_000_000i64;
    insert_window_rows(&store, n, base, step);

    let rows = store.get_preference_window_events(0).unwrap();
    assert_eq!(rows.len(), PREFERENCE_WINDOW_MAX_ROWS);
    // The newest 300 rows: first row is event #40 (ts = base + 40*step).
    assert_eq!(rows[0].start_timestamp_ns, base + 40 * step);
    assert_eq!(rows[0].user_query.as_deref(), Some("query 40"));
    // Last row is the newest event.
    assert_eq!(
        rows[rows.len() - 1].start_timestamp_ns,
        base + (n - 1) * step
    );
    cleanup_db(&path);
}

#[test]
fn preference_window_returns_rows_in_chronological_order() {
    let (store, path) = window_store("order");
    insert_window_rows(&store, 10, 1_000_000_000, 1_000_000);
    let rows = store.get_preference_window_events(0).unwrap();
    for pair in rows.windows(2) {
        assert!(
            pair[0].start_timestamp_ns < pair[1].start_timestamp_ns,
            "rows must be chronological for consumer compatibility"
        );
    }
    cleanup_db(&path);
}

#[test]
fn preference_window_filters_status_and_call_kind() {
    let (store, path) = window_store("filter");
    insert_window_rows(&store, 3, 1_000_000_000, 1_000_000);
    {
        let conn = store.conn.lock().unwrap();
        // A pending row: excluded by status.
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, status, call_kind, session_id, event_json)              VALUES ('pw-pending','llm_call',999_000_000,'pending','main','s','{}')",
            [],
        )
        .unwrap();
        // An interrupted row: excluded by status.
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, status, call_kind, session_id, event_json)              VALUES ('pw-int','llm_call',999_000_000,'interrupted','main','s','{}')",
            [],
        )
        .unwrap();
        // A sub-call row: excluded by call_kind.
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, status, call_kind, session_id, event_json)              VALUES ('pw-sub','llm_call',999_000_000,'complete','sub','s','{}')",
            [],
        )
        .unwrap();
        // A non-llm_call row: excluded by event_type.
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, status, call_kind, session_id, event_json)              VALUES ('pw-other','tool_call',999_000_000,'complete','main','s','{}')",
            [],
        )
        .unwrap();
    }
    let rows = store.get_preference_window_events(0).unwrap();
    assert_eq!(rows.len(), 3, "only the complete main llm_call rows");
    for r in &rows {
        assert!(r.user_query.as_deref().unwrap().starts_with("query"));
    }
    cleanup_db(&path);
}

#[test]
fn preference_window_empty_when_no_rows_in_range() {
    let (store, path) = window_store("empty");
    insert_window_rows(&store, 3, 1_000_000_000, 1_000_000);
    // All rows are older than since_ns: empty vec, not an error.
    let rows = store.get_preference_window_events(2_000_000_000).unwrap();
    assert!(rows.is_empty());
    cleanup_db(&path);
}

// ─── pending.rs tests ─────────────────────────────────────────────────────────

#[test]
fn test_insert_pending() {
    let path = std::env::temp_dir().join(format!("test_genai_ins_pend_{}.db", std::process::id()));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    let info = PendingCallInfo {
        call_id: "p-001".to_string(),
        trace_id: Some("t-p".to_string()),
        conversation_id: Some("c-p".to_string()),
        session_id: Some("s-p".to_string()),
        start_timestamp_ns: BASE_NS as u64,
        pid: 42,
        process_name: "test-proc".to_string(),
        agent_name: Some("test-agent".to_string()),
        http_method: Some("POST".to_string()),
        http_path: Some("/v1/chat".to_string()),
        input_messages: None,
        system_instructions: None,
        user_query: Some("hello".to_string()),
        is_sse: true,
        model: Some("gpt-4".to_string()),
        provider: Some("openai".to_string()),
        call_kind: "main".to_string(),
        pending_origin: PendingOrigin::RequestCapture,
        pending_match_key: None,
    };
    store.insert_pending(&info).unwrap();
    let conn = store.conn.lock().unwrap();
    let status: String = conn
        .query_row(
            "SELECT status FROM genai_events WHERE call_id = 'p-001'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(status, "pending");
    drop(conn);
    cleanup_db(&path);
}

#[test]
fn adopting_an_interrupted_idle_snapshot_restores_pending() {
    // The stale sweep flips idle snapshots to interrupted after the timeout,
    // even while their request is still in flight. When the live capture then
    // adopts the snapshot, crash correlation must see the row again: it only
    // lists pending rows for the pid.
    let path = std::env::temp_dir().join(format!(
        "test_genai_adopt_interrupted_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();

    let pending_info = |call_id: &str, origin: PendingOrigin| PendingCallInfo {
        call_id: call_id.to_string(),
        trace_id: Some("t-idle".to_string()),
        conversation_id: None,
        session_id: None,
        start_timestamp_ns: BASE_NS as u64,
        pid: 42,
        process_name: "test-proc".to_string(),
        agent_name: None,
        http_method: Some("POST".to_string()),
        http_path: Some("/v1/chat".to_string()),
        input_messages: None,
        system_instructions: None,
        user_query: None,
        is_sse: true,
        model: None,
        provider: None,
        call_kind: "main".to_string(),
        pending_origin: origin,
        pending_match_key: Some("match-1".to_string()),
    };

    store
        .insert_pending(&pending_info("idle-1", PendingOrigin::IdleDrain))
        .unwrap();
    assert_eq!(store.mark_interrupted_stale(0).unwrap(), 1);

    store
        .insert_pending(&pending_info("live-1", PendingOrigin::RequestCapture))
        .unwrap();

    {
        let conn = store.conn.lock().unwrap();
        let (status, itype): (String, Option<String>) = conn
            .query_row(
                "SELECT status, interruption_type FROM genai_events WHERE call_id = 'live-1'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(status, "pending", "the adopted row is in flight again");
        assert_eq!(itype, None, "the stale interruption type must be dropped");
    }

    let pending = store.list_pending_for_pid(42).unwrap();
    assert_eq!(pending.len(), 1);
    assert_eq!(pending[0].0, "live-1");

    cleanup_db(&path);
}

/// A finished call must not stay labelled as interrupted: the serve-mode
/// HealthChecker flips a pid's pending rows to interrupted/agent_crash on a
/// transient offline judgment, and `count_interruption_type_for_conversation`
/// has no status filter, so a stale label kept inflating the RetryStorm
/// attribution long after the call completed. The adoption branch in
/// `insert_pending` already proves the intended invariant.
#[test]
fn completing_a_pending_call_clears_the_stale_interruption_type() {
    let path = std::env::temp_dir().join(format!(
        "test_genai_complete_clears_interruption_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    let info = PendingCallInfo {
        call_id: "late-complete".to_string(),
        trace_id: None,
        conversation_id: Some("c-stale".to_string()),
        session_id: Some("s-stale".to_string()),
        start_timestamp_ns: BASE_NS as u64,
        pid: 42,
        process_name: "claude".to_string(),
        agent_name: Some("claude".to_string()),
        http_method: Some("POST".to_string()),
        http_path: Some("/v1/messages".to_string()),
        input_messages: None,
        system_instructions: None,
        user_query: Some("hello".to_string()),
        is_sse: true,
        model: Some("claude-sonnet".to_string()),
        provider: Some("anthropic".to_string()),
        call_kind: "main".to_string(),
        pending_origin: PendingOrigin::RequestCapture,
        pending_match_key: None,
    };
    store.insert_pending(&info).unwrap();
    assert_eq!(
        store
            .mark_pending_interrupted_for_pid(42, "agent_crash")
            .unwrap(),
        1
    );

    let mut call = LLMCall::new(
        "late-complete".to_string(),
        BASE_NS as u64,
        "anthropic".to_string(),
        "claude-sonnet".to_string(),
        LLMRequest {
            messages: vec![],
            temperature: None,
            max_tokens: None,
            frequency_penalty: None,
            presence_penalty: None,
            top_p: None,
            top_k: None,
            seed: None,
            stop_sequences: None,
            stream: true,
            tools: None,
            raw_body: None,
        },
        42,
        "claude".to_string(),
    );
    call.metadata
        .insert("conversation_id".to_string(), "c-stale".to_string());
    call.metadata
        .insert("call_kind".to_string(), "main".to_string());
    store
        .complete_pending(&GenAISemanticEvent::LLMCall(call))
        .unwrap();

    {
        let conn = store.conn.lock().unwrap();
        let (status, itype): (String, Option<String>) = conn
            .query_row(
                "SELECT status, interruption_type FROM genai_events WHERE call_id = 'late-complete'",
                [],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .unwrap();
        assert_eq!(status, "complete");
        assert_eq!(itype, None, "a finished call is not an interruption");
    }
    assert_eq!(
        store.count_interruption_type_for_conversation("c-stale", "agent_crash"),
        0,
        "the stale type must not count toward the RetryStorm threshold"
    );

    cleanup_db(&path);
}

#[test]
fn test_insert_pending_records_idle_origin_and_match_key() {
    let path =
        std::env::temp_dir().join(format!("test_genai_idle_origin_{}.db", std::process::id()));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    let info = PendingCallInfo {
        call_id: "idle-temp".to_string(),
        trace_id: None,
        conversation_id: Some("c-idle".to_string()),
        session_id: Some("s-idle".to_string()),
        start_timestamp_ns: BASE_NS as u64,
        pid: 42,
        process_name: "claude".to_string(),
        agent_name: Some("claude".to_string()),
        http_method: Some("POST".to_string()),
        http_path: Some("/v1/messages".to_string()),
        input_messages: None,
        system_instructions: None,
        user_query: Some("hello".to_string()),
        is_sse: true,
        model: Some("claude-sonnet".to_string()),
        provider: Some("anthropic".to_string()),
        call_kind: "main".to_string(),
        pending_origin: PendingOrigin::IdleDrain,
        pending_match_key: Some("match-idle-1".to_string()),
    };
    store.insert_pending(&info).unwrap();

    let conn = store.conn.lock().unwrap();
    let (origin, match_key): (String, String) = conn
        .query_row(
            "SELECT pending_origin, pending_match_key FROM genai_events WHERE call_id = 'idle-temp'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(origin, "idle_drain");
    assert_eq!(match_key, "match-idle-1");
    drop(conn);
    cleanup_db(&path);
}

#[test]
fn completion_memory_columns_preserve_full_and_incremental_messages() {
    let path = unique_size_test_db("completion-columns");
    let store = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
    for route in ["pending", "captured", "fallback"] {
        for incremental in [false, true] {
            let text = "雪\"\n\0".repeat(512);
            let message = |role: &str, text: String| crate::genai::InputMessage {
                role: role.into(),
                parts: vec![MessagePart::Text { content: text }],
                name: None,
            };
            let mut messages = vec![message("user", text.clone())];
            if incremental {
                messages.insert(0, message("system", "instructions".into()));
                messages.insert(1, message("user", "earlier turn".into()));
                messages.insert(2, message("assistant", "earlier reply".into()));
            }
            let request = LLMRequest {
                messages,
                temperature: None,
                max_tokens: None,
                frequency_penalty: None,
                presence_penalty: None,
                top_p: None,
                top_k: None,
                seed: None,
                stop_sequences: None,
                stream: true,
                tools: None,
                raw_body: Some(serde_json::json!({"content":text}).to_string()),
            };
            let mut call = LLMCall::new(
                format!("columns-{route}-{incremental}"),
                1000,
                "openai".into(),
                "fixture".into(),
                request,
                1,
                "fixture".into(),
            );
            call.response.messages.push(OutputMessage {
                role: "assistant".into(),
                parts: vec![MessagePart::Text {
                    content: "reply 雪\n\0".into(),
                }],
                name: None,
                finish_reason: Some("stop".into()),
            });
            call.metadata.insert("user_query".into(), text);
            let expected_match_key = format!("columns-match-{route}-{incremental}");
            call.metadata
                .insert("pending_match_key".into(), expected_match_key.clone());
            let expected_input = serde_json::to_string(
                &crate::genai::semantic::latest_round_input_messages(&call.request.messages),
            )
            .unwrap();
            let expected_output = serde_json::to_string(&call.response.messages).unwrap();
            let id = call.call_id.clone();
            let event = GenAISemanticEvent::LLMCall(call);
            let expected_event = serde_json::to_string(&event).unwrap();
            if route == "pending" {
                let conn = store.conn.lock().unwrap();
                conn.execute("INSERT INTO genai_events (event_type,status,call_id,start_timestamp_ns,event_json,pending_match_key) VALUES ('llm_call','pending',?1,1000,'{}',?2)", [&id, &expected_match_key]).unwrap();
            }
            if route == "captured" {
                store.complete_captured(&event).unwrap();
            } else {
                store.complete_pending(&event).unwrap();
            }
            let conn = store.conn.lock().unwrap();
            let saved: (String, String, String, String) = conn.query_row(
            "SELECT input_messages,output_messages,event_json,status FROM genai_events WHERE call_id = ?1", [&id],
            |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?)),
        ).unwrap();
            assert_eq!(
                saved,
                (
                    expected_input,
                    expected_output,
                    expected_event,
                    "complete".into()
                )
            );
            let (match_key, includes_cache): (String, i64) = conn
                .query_row(
                    "SELECT pending_match_key, input_tokens_includes_cache
                     FROM genai_events WHERE call_id = ?1",
                    [&id],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )
                .unwrap();
            assert_eq!(match_key, expected_match_key);
            assert_eq!(includes_cache, 1);
        }
    }
    drop(store);
    cleanup_size_test_db(&path);
}

#[test]
fn test_complete_pending_promotion_keeps_captured_request_evidence() {
    // 710a01ec0 established the contract for the call-id UPDATE: the
    // completing call's `input_messages`/`system_instructions` are `None`
    // whenever the semantic parse produced no messages, and completing must
    // not erase the request view `insert_pending` captured — "the request view
    // is the only record of what the caller sent". The match-key UPDATE that
    // promotes an idle-drain snapshot binds both columns raw, so it wiped
    // them.
    let path = std::env::temp_dir().join(format!(
        "test_genai_promote_evidence_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    let info = PendingCallInfo {
        call_id: "idle-evidence".to_string(),
        trace_id: None,
        conversation_id: Some("c-idle".to_string()),
        session_id: Some("s-idle".to_string()),
        start_timestamp_ns: BASE_NS as u64,
        pid: 42,
        process_name: "claude".to_string(),
        agent_name: Some("claude".to_string()),
        http_method: Some("POST".to_string()),
        http_path: Some("/v1/messages".to_string()),
        input_messages: Some(r#"[{"role":"user","content":"captured evidence"}]"#.to_string()),
        system_instructions: Some("captured system prompt".to_string()),
        user_query: Some("hello".to_string()),
        is_sse: true,
        model: Some("claude-sonnet".to_string()),
        provider: Some("anthropic".to_string()),
        call_kind: "main".to_string(),
        pending_origin: PendingOrigin::IdleDrain,
        pending_match_key: Some("match-evidence".to_string()),
    };
    store.insert_pending(&info).unwrap();

    // The completing call carries no parsed request messages.
    let request = LLMRequest {
        messages: vec![],
        temperature: None,
        max_tokens: None,
        frequency_penalty: None,
        presence_penalty: None,
        top_p: None,
        top_k: None,
        seed: None,
        stop_sequences: None,
        stream: true,
        tools: None,
        raw_body: None,
    };
    let mut call = LLMCall::new(
        "real-response-id".to_string(),
        BASE_NS as u64,
        "anthropic".to_string(),
        "claude-sonnet".to_string(),
        request,
        42,
        "claude".to_string(),
    );
    call.metadata.insert(
        "pending_match_key".to_string(),
        "match-evidence".to_string(),
    );
    call.metadata
        .insert("call_kind".to_string(), "main".to_string());

    store
        .complete_captured(&GenAISemanticEvent::LLMCall(call))
        .unwrap();

    let conn = store.conn.lock().unwrap();
    let (input_messages, system_instructions, session_id, conversation_id, status): (
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        String,
    ) = conn
        .query_row(
            "SELECT input_messages, system_instructions, session_id, conversation_id, status
             FROM genai_events",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
        )
        .unwrap();
    assert_eq!(status, "complete");
    assert_eq!(
        input_messages.as_deref(),
        Some(r#"[{"role":"user","content":"captured evidence"}]"#),
        "promotion must not erase the captured request view"
    );
    assert_eq!(
        system_instructions.as_deref(),
        Some("captured system prompt"),
        "promotion must not erase the captured system prompt"
    );
    assert_eq!(
        session_id.as_deref(),
        Some("s-idle"),
        "promotion must not erase the captured session attribution"
    );
    assert_eq!(
        conversation_id.as_deref(),
        Some("c-idle"),
        "promotion must not erase the captured conversation attribution"
    );
    drop(conn);
    cleanup_db(&path);
}

#[test]
fn test_complete_pending_promotes_idle_snapshot_by_match_key() {
    let path =
        std::env::temp_dir().join(format!("test_genai_idle_promote_{}.db", std::process::id()));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    let info = PendingCallInfo {
        call_id: "idle-temp".to_string(),
        trace_id: None,
        conversation_id: Some("c-idle".to_string()),
        session_id: Some("s-idle".to_string()),
        start_timestamp_ns: BASE_NS as u64,
        pid: 42,
        process_name: "claude".to_string(),
        agent_name: Some("claude".to_string()),
        http_method: Some("POST".to_string()),
        http_path: Some("/v1/messages".to_string()),
        input_messages: None,
        system_instructions: None,
        user_query: Some("hello".to_string()),
        is_sse: true,
        model: Some("claude-sonnet".to_string()),
        provider: Some("anthropic".to_string()),
        call_kind: "main".to_string(),
        pending_origin: PendingOrigin::IdleDrain,
        pending_match_key: Some("match-idle-2".to_string()),
    };
    store.insert_pending(&info).unwrap();

    let request = LLMRequest {
        messages: vec![],
        temperature: None,
        max_tokens: None,
        frequency_penalty: None,
        presence_penalty: None,
        top_p: None,
        top_k: None,
        seed: None,
        stop_sequences: None,
        stream: true,
        tools: None,
        raw_body: None,
    };
    let mut call = LLMCall::new(
        "real-response-id".to_string(),
        BASE_NS as u64,
        "anthropic".to_string(),
        "claude-sonnet".to_string(),
        request,
        42,
        "claude".to_string(),
    );
    call.set_response(
        LLMResponse {
            messages: vec![OutputMessage {
                role: "assistant".to_string(),
                parts: vec![MessagePart::Text {
                    content: "done".to_string(),
                }],
                name: None,
                finish_reason: Some("stop".to_string()),
            }],
            streamed: true,
            raw_body: None,
        },
        (BASE_NS + STEP_NS) as u64,
    );
    call.metadata
        .insert("response_id".to_string(), "real-response-id".to_string());
    call.metadata
        .insert("pending_match_key".to_string(), "match-idle-2".to_string());
    call.metadata
        .insert("conversation_id".to_string(), "c-real".to_string());
    call.metadata
        .insert("session_id".to_string(), "s-real".to_string());
    call.metadata
        .insert("status_code".to_string(), "200".to_string());
    call.metadata
        .insert("sse_event_count".to_string(), "2".to_string());
    call.metadata
        .insert("call_kind".to_string(), "main".to_string());
    call.metadata.insert(
        "first_output_timestamp_ns".to_string(),
        (BASE_NS + STEP_NS / 2).to_string(),
    );

    store
        .complete_captured(&GenAISemanticEvent::LLMCall(call))
        .unwrap();

    let conn = store.conn.lock().unwrap();
    let total: i64 = conn
        .query_row("SELECT COUNT(*) FROM genai_events", [], |r| r.get(0))
        .unwrap();
    assert_eq!(total, 1, "complete must update the idle snapshot row");

    let (status, call_id, trace_id, origin, first_output): (
        String,
        String,
        String,
        String,
        Option<i64>,
    ) = conn
        .query_row(
            "SELECT status, call_id, trace_id, pending_origin, first_output_timestamp_ns
             FROM genai_events",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
        )
        .unwrap();
    assert_eq!(status, "complete");
    assert_eq!(call_id, "real-response-id");
    assert_eq!(trace_id, "real-response-id");
    assert_eq!(origin, "idle_drain");
    assert_eq!(first_output, Some(BASE_NS + STEP_NS / 2));
    drop(conn);
    cleanup_db(&path);
}

/// Ambiguous snapshot keys must preserve each original row and its evidence.
#[test]
fn test_completion_preserves_ambiguous_idle_snapshots() {
    let path = std::env::temp_dir().join(format!(
        "test_genai_pending_evidence_match_key_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();

    let info = PendingCallInfo {
        call_id: "idle-dup-a".to_string(),
        trace_id: None,
        conversation_id: Some("c-dup".to_string()),
        session_id: Some("s-dup".to_string()),
        start_timestamp_ns: BASE_NS as u64,
        pid: 42,
        process_name: "claude".to_string(),
        agent_name: Some("claude".to_string()),
        http_method: Some("POST".to_string()),
        http_path: Some("/v1/messages".to_string()),
        input_messages: Some(
            r#"[{"role":"user","content":"what changed in the parser?"}]"#.to_string(),
        ),
        system_instructions: Some(r#"[{"role":"system","content":"be terse"}]"#.to_string()),
        user_query: Some("what changed in the parser?".to_string()),
        is_sse: true,
        model: Some("claude-sonnet".to_string()),
        provider: Some("anthropic".to_string()),
        call_kind: "main".to_string(),
        pending_origin: PendingOrigin::IdleDrain,
        pending_match_key: Some("match-dup".to_string()),
    };
    store.insert_pending(&info).unwrap();
    let second = PendingCallInfo {
        call_id: "idle-dup-b".to_string(),
        trace_id: None,
        conversation_id: Some("c-dup".to_string()),
        session_id: Some("s-dup".to_string()),
        start_timestamp_ns: (BASE_NS + 1) as u64,
        pid: 42,
        process_name: "claude".to_string(),
        agent_name: Some("claude".to_string()),
        http_method: Some("POST".to_string()),
        http_path: Some("/v1/messages".to_string()),
        input_messages: Some(
            r#"[{"role":"user","content":"what changed in the parser?"}]"#.to_string(),
        ),
        system_instructions: Some(r#"[{"role":"system","content":"be terse"}]"#.to_string()),
        user_query: Some("what changed in the parser?".to_string()),
        is_sse: true,
        model: Some("claude-sonnet".to_string()),
        provider: Some("anthropic".to_string()),
        call_kind: "main".to_string(),
        pending_origin: PendingOrigin::IdleDrain,
        pending_match_key: Some("match-dup".to_string()),
    };
    store.insert_pending(&second).unwrap();

    // The completing event carries no parsed request messages and does not
    // reuse either snapshot's call id.
    let mut call = LLMCall::new(
        "real-dup".to_string(),
        BASE_NS as u64,
        "anthropic".to_string(),
        "claude-sonnet".to_string(),
        LLMRequest {
            messages: vec![],
            temperature: None,
            max_tokens: None,
            frequency_penalty: None,
            presence_penalty: None,
            top_p: None,
            top_k: None,
            seed: None,
            stop_sequences: None,
            stream: true,
            tools: None,
            raw_body: None,
        },
        42,
        "claude".to_string(),
    );
    call.set_response(
        LLMResponse {
            messages: vec![OutputMessage {
                role: "assistant".to_string(),
                parts: vec![MessagePart::Text {
                    content: "it changed".to_string(),
                }],
                name: None,
                finish_reason: Some("stop".to_string()),
            }],
            streamed: true,
            raw_body: None,
        },
        (BASE_NS + STEP_NS) as u64,
    );
    call.metadata
        .insert("response_id".to_string(), "real-dup".to_string());
    call.metadata
        .insert("pending_match_key".to_string(), "match-dup".to_string());
    call.metadata
        .insert("status_code".to_string(), "200".to_string());
    call.metadata
        .insert("call_kind".to_string(), "main".to_string());

    store
        .complete_pending(&GenAISemanticEvent::LLMCall(call.clone()))
        .unwrap();
    call.call_id = "captured-dup".into();
    let event = GenAISemanticEvent::LLMCall(call);
    store.complete_captured(&event).unwrap();
    store.complete_captured(&event).unwrap();

    let conn = store.conn.lock().unwrap();
    for id in ["idle-dup-a", "idle-dup-b"] {
        let (status, input, system): (String, Option<String>, Option<String>) = conn.query_row(
            "SELECT status, input_messages, system_instructions FROM genai_events WHERE call_id = ?1",
            [id], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        ).unwrap();
        assert_eq!(status, "pending");
        assert_eq!(input, info.input_messages);
        assert_eq!(system, info.system_instructions);
    }
    for id in ["real-dup", "captured-dup"] {
        let status: String = conn
            .query_row(
                "SELECT status FROM genai_events WHERE call_id = ?1",
                [id],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(status, "complete");
    }
    let count: i64 = conn
        .query_row("SELECT COUNT(*) FROM genai_events", [], |r| r.get(0))
        .unwrap();
    assert_eq!(
        count, 4,
        "replayed completion must not duplicate a row or consume a snapshot"
    );
    drop(conn);
    cleanup_db(&path);
}

/// A completion whose parsed request carries no messages must not erase the
/// evidence the pending row captured: the request view is the only record of
/// what the caller sent when the semantic parse failed.
#[test]
fn test_complete_pending_keeps_captured_request_evidence() {
    let path = std::env::temp_dir().join(format!(
        "test_genai_pending_evidence_{}.db",
        std::process::id()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();

    let info = PendingCallInfo {
        call_id: "captured-1".to_string(),
        trace_id: None,
        conversation_id: Some("c-evidence".to_string()),
        session_id: Some("s-evidence".to_string()),
        start_timestamp_ns: BASE_NS as u64,
        pid: 42,
        process_name: "claude".to_string(),
        agent_name: Some("claude".to_string()),
        http_method: Some("POST".to_string()),
        http_path: Some("/v1/messages".to_string()),
        input_messages: Some(
            r#"[{"role":"user","content":"what changed in this file?"}]"#.to_string(),
        ),
        system_instructions: Some(r#"[{"role":"system","content":"be terse"}]"#.to_string()),
        user_query: Some("what changed in this file?".to_string()),
        is_sse: true,
        model: Some("claude-sonnet".to_string()),
        provider: Some("anthropic".to_string()),
        call_kind: "main".to_string(),
        pending_origin: PendingOrigin::RequestCapture,
        pending_match_key: Some("match-evidence".to_string()),
    };
    store.insert_pending(&info).unwrap();

    // The completing event carries no parsed request messages.
    let mut call = LLMCall::new(
        "captured-1".to_string(),
        BASE_NS as u64,
        "anthropic".to_string(),
        "claude-sonnet".to_string(),
        LLMRequest {
            messages: vec![],
            temperature: None,
            max_tokens: None,
            frequency_penalty: None,
            presence_penalty: None,
            top_p: None,
            top_k: None,
            seed: None,
            stop_sequences: None,
            stream: true,
            tools: None,
            raw_body: None,
        },
        42,
        "claude".to_string(),
    );
    call.set_response(
        LLMResponse {
            messages: vec![OutputMessage {
                role: "assistant".to_string(),
                parts: vec![MessagePart::Text {
                    content: "it changed".to_string(),
                }],
                name: None,
                finish_reason: Some("stop".to_string()),
            }],
            streamed: true,
            raw_body: None,
        },
        (BASE_NS + STEP_NS) as u64,
    );
    call.metadata
        .insert("response_id".to_string(), "captured-1".to_string());
    store
        .complete_pending(&GenAISemanticEvent::LLMCall(call))
        .unwrap();

    {
        let conn = store.conn.lock().unwrap();
        let (input, system, session_id, conversation_id): (
            Option<String>,
            Option<String>,
            Option<String>,
            Option<String>,
        ) = conn
            .query_row(
                "SELECT input_messages, system_instructions, session_id, conversation_id
                 FROM genai_events WHERE call_id = 'captured-1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .unwrap();
        assert!(
            input
                .as_deref()
                .is_some_and(|v| v.contains("what changed in this file?")),
            "the captured request view must survive a completion without parsed messages, got {input:?}"
        );
        assert!(
            system.as_deref().is_some_and(|v| v.contains("be terse")),
            "the captured system instructions must survive too, got {system:?}"
        );
        assert_eq!(
            session_id.as_deref(),
            Some("s-evidence"),
            "the captured session attribution must survive a completion that carries none"
        );
        assert_eq!(
            conversation_id.as_deref(),
            Some("c-evidence"),
            "the captured conversation attribution must survive a completion that carries none"
        );
    }

    // A completion that does carry messages still replaces them.
    let info = PendingCallInfo {
        call_id: "captured-2".to_string(),
        ..info
    };
    store.insert_pending(&info).unwrap();
    let mut call = LLMCall::new(
        "captured-2".to_string(),
        BASE_NS as u64,
        "anthropic".to_string(),
        "claude-sonnet".to_string(),
        LLMRequest {
            messages: vec![crate::genai::semantic::InputMessage {
                role: "system".to_string(),
                parts: vec![MessagePart::Text {
                    content: "new system".to_string(),
                }],
                name: None,
            }],
            temperature: None,
            max_tokens: None,
            frequency_penalty: None,
            presence_penalty: None,
            top_p: None,
            top_k: None,
            seed: None,
            stop_sequences: None,
            stream: true,
            tools: None,
            raw_body: None,
        },
        42,
        "claude".to_string(),
    );
    call.set_response(
        LLMResponse {
            messages: vec![OutputMessage {
                role: "assistant".to_string(),
                parts: vec![MessagePart::Text {
                    content: "done".to_string(),
                }],
                name: None,
                finish_reason: Some("stop".to_string()),
            }],
            streamed: true,
            raw_body: None,
        },
        (BASE_NS + STEP_NS) as u64,
    );
    call.metadata
        .insert("response_id".to_string(), "captured-2".to_string());
    store
        .complete_pending(&GenAISemanticEvent::LLMCall(call))
        .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        let system: Option<String> = conn
            .query_row(
                "SELECT system_instructions FROM genai_events WHERE status = 'complete' AND provider = 'anthropic' AND system_instructions LIKE '%new system%'",
                [],
                |r| r.get(0),
            )
            .ok();
        assert!(
            system.is_some(),
            "a parsed system prompt must still be written"
        );
    }

    cleanup_db(&path);
}

/// Regression: `complete_pending` must backfill `is_sse` from the observed
/// metadata value so that protocols whose streaming switch lives in request
/// headers (e.g. DashScope native `X-DashScope-SSE: enable`) instead of the
/// body `stream` field are recorded as streaming calls (#3129).
///
/// Without the fix the UPDATE leaves the request-side `is_sse=0` in place
/// while `sse_event_count` is correctly updated — the two columns contradict
/// each other and `streaming_call_count` misses the call entirely.
#[test]
fn test_complete_pending_backfills_is_sse_from_observed_metadata() {
    let path =
        std::env::temp_dir().join(format!("test_genai_sse_backfill_{}.db", std::process::id()));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    // Simulate a native DashScope streaming request: body has no "stream"
    // field so the request-side capture writes is_sse=false.
    let info = PendingCallInfo {
        call_id: "native-sse".to_string(),
        trace_id: None,
        conversation_id: Some("c-native".to_string()),
        session_id: Some("s-native".to_string()),
        start_timestamp_ns: BASE_NS as u64,
        pid: 42,
        process_name: "test-proc".to_string(),
        agent_name: Some("test-agent".to_string()),
        http_method: Some("POST".to_string()),
        http_path: Some("/api/v1/services/aigc/text-generation/generation".to_string()),
        input_messages: None,
        system_instructions: None,
        user_query: Some("hello".to_string()),
        is_sse: false,
        model: Some("qwen-flash".to_string()),
        provider: Some("dashscope".to_string()),
        call_kind: "main".to_string(),
        pending_origin: PendingOrigin::RequestCapture,
        pending_match_key: None,
    };
    store.insert_pending(&info).unwrap();

    let request = LLMRequest {
        messages: vec![],
        temperature: None,
        max_tokens: None,
        frequency_penalty: None,
        presence_penalty: None,
        top_p: None,
        top_k: None,
        seed: None,
        stop_sequences: None,
        stream: false,
        tools: None,
        raw_body: None,
    };
    let mut call = LLMCall::new(
        "native-sse".to_string(),
        BASE_NS as u64,
        "dashscope".to_string(),
        "qwen-flash".to_string(),
        request,
        42,
        "test-agent".to_string(),
    );
    call.set_response(
        LLMResponse {
            messages: vec![OutputMessage {
                role: "assistant".to_string(),
                parts: vec![MessagePart::Text {
                    content: "1, 2, 3".to_string(),
                }],
                name: None,
                finish_reason: Some("stop".to_string()),
            }],
            streamed: true,
            raw_body: None,
        },
        (BASE_NS + STEP_NS) as u64,
    );
    call.metadata
        .insert("response_id".to_string(), "native-sse".to_string());
    call.metadata
        .insert("conversation_id".to_string(), "c-native".to_string());
    call.metadata
        .insert("session_id".to_string(), "s-native".to_string());
    call.metadata
        .insert("status_code".to_string(), "200".to_string());
    call.metadata
        .insert("sse_event_count".to_string(), "6".to_string());
    call.metadata
        .insert("is_sse".to_string(), "true".to_string());
    call.metadata
        .insert("call_kind".to_string(), "main".to_string());

    store
        .complete_pending(&GenAISemanticEvent::LLMCall(call))
        .unwrap();

    let conn = store.conn.lock().unwrap();
    let (status, is_sse, sse_count): (String, i64, Option<i64>) = conn
        .query_row(
            "SELECT status, is_sse, sse_event_count FROM genai_events WHERE call_id = 'native-sse'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .unwrap();
    assert_eq!(status, "complete");
    assert_eq!(
        is_sse, 1,
        "complete_pending must backfill is_sse from observed metadata (#3129)"
    );
    assert_eq!(sse_count, Some(6));
    drop(conn);
    cleanup_db(&path);
}

#[test]
fn test_mark_interrupted_stale() {
    let (store, path) = create_populated_store("mark_stale");
    // call-5 is pending at BASE_NS + 4s, well in the past relative to now
    let updated = store.mark_interrupted_stale(1).unwrap();
    assert_eq!(updated, 1);
    let conn = store.conn.lock().unwrap();
    let status: String = conn
        .query_row(
            "SELECT status FROM genai_events WHERE call_id = 'call-5'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(status, "interrupted");
    drop(conn);
    cleanup_db(&path);
}

#[test]
fn test_list_pending_for_pid() {
    let (store, path) = create_populated_store("pend_pid");
    let r = store.list_pending_for_pid(200).unwrap();
    assert_eq!(r.len(), 1);
    assert_eq!(r[0].0, "call-5");
    cleanup_db(&path);
}

#[test]
fn test_list_pending_for_pids() {
    let (store, path) = create_populated_store("pend_pids");
    let r = store.list_pending_for_pids(&[200]).unwrap();
    assert_eq!(r.len(), 1);
    assert_eq!(r[0].0, "call-5");
    assert!(store.list_pending_for_pids(&[]).unwrap().is_empty());
    cleanup_db(&path);
}

#[test]
fn test_mark_pending_interrupted_for_pid() {
    let (store, path) = create_populated_store("mark_pid");
    let n = store
        .mark_pending_interrupted_for_pid(200, "agent_crash")
        .unwrap();
    assert_eq!(n, 1);
    let conn = store.conn.lock().unwrap();
    let (st, it): (String, String) = conn
        .query_row(
            "SELECT status, interruption_type FROM genai_events WHERE call_id = 'call-5'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(st, "interrupted");
    assert_eq!(it, "agent_crash");
    drop(conn);
    cleanup_db(&path);
}

#[test]
fn test_crash_sweep_ignores_idle_drain_pending() {
    let path =
        std::env::temp_dir().join(format!("test_genai_idle_sweep_{}.db", std::process::id()));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();

    for (call_id, origin) in [
        ("dead-drain", PendingOrigin::DeadPidDrain),
        ("idle-drain", PendingOrigin::IdleDrain),
    ] {
        let info = PendingCallInfo {
            call_id: call_id.to_string(),
            trace_id: None,
            conversation_id: Some("c-sweep".to_string()),
            session_id: Some("s-sweep".to_string()),
            start_timestamp_ns: BASE_NS as u64,
            pid: 42,
            process_name: "claude".to_string(),
            agent_name: Some("claude".to_string()),
            http_method: Some("POST".to_string()),
            http_path: Some("/v1/messages".to_string()),
            input_messages: None,
            system_instructions: None,
            user_query: Some("hello".to_string()),
            is_sse: true,
            model: Some("claude-sonnet".to_string()),
            provider: Some("anthropic".to_string()),
            call_kind: "main".to_string(),
            pending_origin: origin,
            pending_match_key: Some(format!("match-{call_id}")),
        };
        store.insert_pending(&info).unwrap();
    }

    let listed = store.list_pending_for_pid(42).unwrap();
    assert_eq!(listed.len(), 1);
    assert_eq!(listed[0].0, "dead-drain");

    let updated = store
        .mark_pending_interrupted_for_pid(42, "agent_crash")
        .unwrap();
    assert_eq!(updated, 1);

    let conn = store.conn.lock().unwrap();
    let idle_status: String = conn
        .query_row(
            "SELECT status FROM genai_events WHERE call_id = 'idle-drain'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(idle_status, "pending");
    drop(conn);
    cleanup_db(&path);
}

#[test]
fn test_enrich_pending_from_sse() {
    let (store, path) = create_populated_store("enrich_sse");
    let e = SseEnrichment {
        model: Some("gpt-4-turbo".to_string()),
        trace_id: Some("trace-enriched".to_string()),
        provider: Some("openai-e".to_string()),
        output_messages: Some(r#"[{"role":"assistant"}]"#.to_string()),
        sse_event_count: Some(42),
        input_tokens: Some(999),
        output_tokens: Some(888),
        cache_creation_tokens: None,
        cache_read_tokens: None,
    };
    store.enrich_pending_from_sse("call-5", &e).unwrap();
    let conn = store.conn.lock().unwrap();
    let (model, tid, it, ot): (String, String, i64, i64) = conn
        .query_row(
            "SELECT model, trace_id, input_tokens, output_tokens \
             FROM genai_events WHERE call_id = 'call-5'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .unwrap();
    assert_eq!(model, "gpt-4-turbo");
    assert_eq!(tid, "trace-enriched");
    assert_eq!(it, 999);
    assert_eq!(ot, 888);
    drop(conn);
    cleanup_db(&path);
}

#[test]
fn test_enrich_pending_from_sse_records_tool_call_ids() {
    // The enrichment writes the output messages the SSE chunks carried, tool
    // calls included, but the `tool_call_ids` column stayed NULL. A drained
    // call never reaches complete, so nothing else ever fills it: the tool
    // call is present in the row's messages yet invisible to every reader of
    // that column (session turn indices, token-savings attribution, the
    // session resource timeline).
    let (store, path) = create_populated_store("enrich_sse_ids");
    let e = SseEnrichment {
        model: Some("gpt-4-turbo".to_string()),
        trace_id: None,
        provider: None,
        output_messages: Some(
            r#"[{"role":"assistant","parts":[{"type":"tool_call","id":"call_1","name":"read_file","arguments":{"path":"a"}}]}]"#
                .to_string(),
        ),
        sse_event_count: Some(3),
        input_tokens: None,
        output_tokens: None,
        cache_creation_tokens: None,
        cache_read_tokens: None,
    };
    store.enrich_pending_from_sse("call-5", &e).unwrap();

    let conn = store.conn.lock().unwrap();
    let ids: Option<String> = conn
        .query_row(
            "SELECT tool_call_ids FROM genai_events WHERE call_id = 'call-5'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(
        ids.as_deref(),
        Some(r#"["call_1"]"#),
        "the enriched tool call must be recorded in the ids column"
    );
    drop(conn);
    cleanup_db(&path);
}

/// A completed call must not be enriched: `insert_pending` returns early
/// when the same call_id already exists (leaving a completed row in place),
/// so a late SSE enrichment targeting that replay must leave the row's
/// authoritative full-response values untouched.
#[test]
fn test_enrich_pending_from_sse_skips_completed_call() {
    let (store, path) = create_populated_store("enrich_sse_done");
    let e = SseEnrichment {
        model: Some("gpt-4-turbo".to_string()),
        trace_id: Some("trace-enriched".to_string()),
        provider: Some("openai-e".to_string()),
        output_messages: Some(
            r#"[{"role":"assistant","parts":[{"type":"tool_call","id":"late_call","name":"read_file","arguments":{"path":"a"}}]}]"#
                .to_string(),
        ),
        sse_event_count: Some(42),
        input_tokens: Some(999),
        output_tokens: Some(888),
        cache_creation_tokens: None,
        cache_read_tokens: None,
    };
    // call-1 is status='complete' in the fixture.
    store.enrich_pending_from_sse("call-1", &e).unwrap();
    let conn = store.conn.lock().unwrap();
    let (model, tid, it, ot): (String, String, i64, i64) = conn
        .query_row(
            "SELECT model, trace_id, input_tokens, output_tokens \
             FROM genai_events WHERE call_id = 'call-1'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .unwrap();
    assert_eq!(model, "gpt-4");
    assert_eq!(tid, "trace-1");
    assert_eq!(it, 100);
    assert_eq!(ot, 50);
    // The guard must also cover the tool_call_ids column the drain path now
    // writes (COALESCE(?9, …)): a completed row keeps the ids its own
    // completion recorded, and never adopts the replay's tool calls.
    let ids: String = conn
        .query_row(
            "SELECT tool_call_ids FROM genai_events WHERE call_id = 'call-1'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(ids, r#"["tc-1","tc-2"]"#);
    drop(conn);
    cleanup_db(&path);
}

#[test]
fn test_enrich_pending_from_sse_records_usage_cache_counters() {
    // Anthropic reports the cache counters in `message_start` usage, outside
    // `input_tokens`, and bills them on top of it; the live path writes both
    // the columns and the billed total. The drain enrichment forwarded only
    // input/output tokens, so a drained Anthropic call kept NULL cache columns
    // and a `total_tokens` that omitted the cache the provider bills:
    // `/api/traces` dropped `cache_read_tokens`, the ATIF export lost
    // `cached_tokens`, and the cache-less totals fed the timeseries and
    // session-savings aggregates for the very rows that never complete.
    let (store, path) = create_populated_store("enrich_sse_cache");
    // What `GenAIBuilder::extract_sse_enrichment` yields for a drained
    // Anthropic stream (message_start usage merged with message_delta).
    let enrichment = SseEnrichment {
        model: Some("claude-sonnet-4-5".to_string()),
        trace_id: None,
        provider: None,
        output_messages: None,
        sse_event_count: Some(2),
        input_tokens: Some(10),
        output_tokens: Some(5),
        cache_creation_tokens: Some(1234),
        cache_read_tokens: Some(24576),
    };

    store
        .enrich_pending_from_sse("call-5", &enrichment)
        .unwrap();

    let conn = store.conn.lock().unwrap();
    let (cc, cr, input, total): (Option<i64>, Option<i64>, i64, i64) = conn
        .query_row(
            "SELECT cache_creation_tokens, cache_read_tokens, input_tokens, total_tokens \
             FROM genai_events WHERE call_id = 'call-5'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .unwrap();
    assert_eq!(
        (cc, cr),
        (Some(1234), Some(24576)),
        "the drained call must keep the cache counters its stream reported"
    );
    assert_eq!(
        input,
        10 + 1234 + 24576,
        "new drained rows store semantic input including cached tokens"
    );
    let billed_input: i64 = conn
        .query_row(
            concat!(
                "SELECT ",
                billed_input_col!(),
                " FROM genai_events WHERE call_id = 'call-5'"
            ),
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(
        billed_input, input,
        "aggregation must not add cached tokens again"
    );
    assert_eq!(
        total,
        input + 5,
        "total_tokens uses semantic input plus output"
    );
    drop(conn);
    cleanup_db(&path);
}

/// A provider that already counts cached tokens inside its reported input
/// must not have them added again by the drained-call total — the same rule
/// `billed_input_col!` states for the aggregations over these rows.
#[test]
fn test_enrich_pending_from_sse_does_not_double_count_cached_input() {
    let (store, path) = create_populated_store("enrich_sse_cache_openai");
    // OpenAI-style usage: `prompt_tokens` already includes the 64 cached
    // tokens reported under `prompt_tokens_details.cached_tokens`.
    let enrichment = SseEnrichment {
        model: Some("gpt-4o".to_string()),
        trace_id: None,
        provider: None,
        output_messages: None,
        sse_event_count: Some(2),
        input_tokens: Some(100),
        output_tokens: Some(7),
        cache_creation_tokens: None,
        cache_read_tokens: Some(64),
    };

    // Enrichment only reaches calls still pending; call-1 is the fixture's
    // openai row, so mark it drained-pending first.
    store
        .conn
        .lock()
        .unwrap()
        .execute(
            "UPDATE genai_events SET status = 'pending' WHERE call_id = 'call-1'",
            [],
        )
        .unwrap();
    store
        .enrich_pending_from_sse("call-1", &enrichment)
        .unwrap();

    let conn = store.conn.lock().unwrap();
    let (cr, total): (Option<i64>, i64) = conn
        .query_row(
            "SELECT cache_read_tokens, total_tokens \
             FROM genai_events WHERE call_id = 'call-1'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(cr, Some(64), "the reported cached part is still recorded");
    assert_eq!(
        total,
        100 + 7,
        "openai-style input already counts the cached part; adding it again would inflate the total"
    );
    drop(conn);
    cleanup_db(&path);
}

// ─── schema.rs tests ──────────────────────────────────────────────────────────

#[test]
fn test_maintain_applies_age_retention_below_size_threshold() {
    let (store, path) = create_populated_store("prune_check");
    store.maintain().unwrap();
    let conn = store.conn.lock().unwrap();
    let count: i64 = conn
        .query_row("SELECT COUNT(*) FROM genai_events", [], |r| r.get(0))
        .unwrap();
    assert_eq!(count, 0);
    drop(conn);
    cleanup_db(&path);
}

#[test]
fn payload_memory_pruning_compares_json_bytes_instead_of_unicode_characters() {
    let path = unique_size_test_db("unicode-payload");
    let store = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
    {
        let conn = store.conn.lock().unwrap();
        conn.execute_batch(
            "CREATE TABLE evaluation_runs (id INTEGER PRIMARY KEY, result_json TEXT);",
        )
        .unwrap();
        conn.execute(
            "INSERT INTO genai_events (event_type, start_timestamp_ns, event_json) VALUES ('llm_call', 1, ?1)",
            ["文".repeat(1024)],
        ).unwrap();
        conn.execute(
            "INSERT INTO evaluation_runs (id, result_json) VALUES (1, ?1)",
            ["x".repeat(2048)],
        )
        .unwrap();
    }
    assert_eq!(store.prune_old_records().unwrap(), 1);
    {
        let conn = store.conn.lock().unwrap();
        let events: i64 = conn
            .query_row("SELECT COUNT(*) FROM genai_events", [], |row| row.get(0))
            .unwrap();
        let evaluations: i64 = conn
            .query_row("SELECT COUNT(*) FROM evaluation_runs", [], |row| row.get(0))
            .unwrap();
        assert_eq!(events, 0, "the Unicode JSON owns more bytes");
        assert_eq!(evaluations, 1);
    }
    drop(store);
    cleanup_size_test_db(&path);
}

#[test]
fn test_prune_old_records() {
    let (store, path) = create_populated_store("prune");
    store.prune_old_records().unwrap();
    let conn = store.conn.lock().unwrap();
    let count: i64 = conn
        .query_row("SELECT COUNT(*) FROM genai_events", [], |r| r.get(0))
        .unwrap();
    assert_eq!(count, 5); // 5% of 6 ≈ 1 record deleted
    drop(conn);
    cleanup_db(&path);
}

#[test]
fn test_wal_checkpoint_method() {
    let (store, path) = create_populated_store("wal_ckpt");
    store.wal_checkpoint().unwrap();
    cleanup_db(&path);
}

// ─── list_sessions / list_traces call_kind filter tests ──────────────────────

fn make_store_with_pending(records: &[(&str, &str, &str, &str, i64)]) -> GenAISqliteStore {
    let path = std::env::temp_dir().join(format!(
        "test_ck_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    for (call_id, sid, cid, kind, ts) in records {
        let info = PendingCallInfo {
            call_id: call_id.to_string(),
            trace_id: None,
            conversation_id: Some(cid.to_string()),
            session_id: Some(sid.to_string()),
            start_timestamp_ns: *ts as u64,
            pid: 1,
            process_name: "test".to_string(),
            agent_name: Some("test-agent".to_string()),
            http_method: None,
            http_path: None,
            input_messages: None,
            system_instructions: None,
            user_query: None,
            is_sse: false,
            model: Some("gpt-4".to_string()),
            provider: Some("openai".to_string()),
            call_kind: kind.to_string(),
            pending_origin: PendingOrigin::RequestCapture,
            pending_match_key: None,
        };
        store.insert_pending(&info).unwrap();
    }
    store
}

#[test]
fn test_list_sessions_excludes_auxiliary() {
    let store = make_store_with_pending(&[
        ("c1", "sess-a", "conv-1", "main", 1000),
        ("c2", "sess-a", "conv-2", "recap", 2000),
        ("c3", "sess-b", "conv-3", "web_search", 3000),
        ("c4", "sess-b", "conv-4", "main", 4000),
    ]);
    let sessions = store.list_sessions(0, 10000, false).unwrap();
    assert_eq!(sessions.len(), 2);
    for s in &sessions {
        assert!(s.conversation_count >= 1);
    }
    let sessions_all = store.list_sessions(0, 10000, true).unwrap();
    assert_eq!(sessions_all.len(), 2);
    let total_convs: i64 = sessions_all.iter().map(|s| s.conversation_count).sum();
    assert_eq!(total_convs, 4);
}

#[test]
fn test_list_sessions_recap_only_zero_token_contract() {
    let store = make_store_with_pending(&[
        ("c1", "sess-recap", "conv-1", "recap", 1000),
        ("c2", "sess-recap", "conv-2", "web_search", 2000),
    ]);
    // #7271: recap may form a session so a qwen headless call whose main
    // capture was missed still surfaces (zero tokens); it must not contribute
    // tokens or conversation counts.
    let sessions = store.list_sessions(0, 10000, false).unwrap();
    assert_eq!(sessions.len(), 1);
    assert_eq!(sessions[0].conversation_count, 0);
    assert_eq!(sessions[0].total_input_tokens, 0);
    assert_eq!(sessions[0].total_output_tokens, 0);
    assert_eq!(sessions[0].first_user_query, None);
    let sessions_all = store.list_sessions(0, 10000, true).unwrap();
    assert_eq!(sessions_all.len(), 1);
}

#[test]
fn test_list_sessions_recap_only_materializes_without_tokens() {
    // The exact #7271 shape: the capture path missed the main call, leaving
    // only the managed-memory recap row; the session must still be listed by
    // default.
    let store = make_store_with_pending(&[("c1", "sess-qwen", "conv-1", "recap", 1000)]);
    let sessions = store.list_sessions(0, 10000, false).unwrap();
    assert_eq!(sessions.len(), 1);
    assert_eq!(sessions[0].session_id, "sess-qwen");
    assert_eq!(sessions[0].total_input_tokens, 0);
}

#[test]
fn test_list_sessions_web_search_only_hidden() {
    // web_search rows must not form sessions even though recap now may.
    let store = make_store_with_pending(&[("c1", "sess-ws", "conv-1", "web_search", 1000)]);
    assert!(store.list_sessions(0, 10000, false).unwrap().is_empty());
    assert_eq!(store.list_sessions(0, 10000, true).unwrap().len(), 1);
}

#[test]
fn test_list_sessions_analyzer_only_hidden() {
    // #2750 / #7271 review: the cosh-ng personal analyzer is classified as
    // its own 'analyzer' kind; its standalone background session must stay
    // hidden exactly as before the recap-only relaxation.
    let store = make_store_with_pending(&[("c1", "sess-bg", "conv-1", "analyzer", 1000)]);
    assert!(store.list_sessions(0, 10000, false).unwrap().is_empty());
    assert_eq!(store.list_sessions(0, 10000, true).unwrap().len(), 1);
}

#[test]
fn test_list_sessions_recap_does_not_move_last_seen_or_model() {
    // #7271 review point 4: a recap row a few seconds after main must not
    // move a mixed session's last_seen_ns (the ORDER BY key) or flip
    // MAX(model)/MAX(agent_name) relative to the pre-#7271 behavior.
    let path = std::env::temp_dir().join(format!(
        "test_recap_last_seen_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns, model, session_id, trace_id, conversation_id, agent_name, pid, status, call_kind, event_json) \
             VALUES ('c1','llm_call',1000,2000,1000,'gpt-4','sess-m','t','conv-1','agent-a',1,'complete','main','{}')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns, model, session_id, trace_id, conversation_id, agent_name, pid, status, call_kind, event_json) \
             VALUES ('c2','llm_call',9000,9100,100,'zeta-model','sess-m','t','conv-2','agent-z',1,'complete','recap','{}')",
            [],
        )
        .unwrap();
    }
    let sessions = store.list_sessions(0, 10000, false).unwrap();
    assert_eq!(sessions.len(), 1);
    assert_eq!(
        sessions[0].last_seen_ns, 1000,
        "recap at 9000 must not move last_seen_ns"
    );
    assert_eq!(
        sessions[0].model.as_deref(),
        Some("gpt-4"),
        "recap must not flip model"
    );
    assert_eq!(sessions[0].agent_name.as_deref(), Some("agent-a"));
    // A recap-only session still gets a usable last_seen via fallback.
    let only = make_store_with_pending(&[("c1", "sess-r", "conv-1", "recap", 1000)]);
    let sessions = only.list_sessions(0, 10000, false).unwrap();
    assert_eq!(sessions[0].last_seen_ns, 1000);
    cleanup_db(&path);
}

#[test]
fn test_list_sessions_windowed_recap_fallback_ignores_out_of_window_main() {
    // "Has a main row" is a property of the session, not of the queried time
    // window: the preview subquery already checks the whole session. Using
    // the windowed rows made a session whose main rows all fall outside the
    // window look recap-only and report the recap model/agent.
    let path = std::env::temp_dir().join(format!(
        "test_recap_window_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns, model, session_id, trace_id, conversation_id, agent_name, pid, status, call_kind, event_json) \
             VALUES ('c1','llm_call',1000,1100,100,NULL,'sess-w','t','conv-main',NULL,1,'complete','main','{}')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns, model, session_id, trace_id, conversation_id, agent_name, pid, status, call_kind, event_json) \
             VALUES ('c2','llm_call',2000,2100,100,'recap-model','sess-w','t','conv-recap','recap-agent',1,'complete','recap','{}')",
            [],
        )
        .unwrap();
    }

    let sessions = store.list_sessions(1500, 2500, false).unwrap();
    assert_eq!(sessions.len(), 1);
    assert_eq!(
        sessions[0].model, None,
        "an out-of-window main row must still suppress the recap model fallback"
    );
    assert_eq!(
        sessions[0].agent_name, None,
        "an out-of-window main row must still suppress the recap agent fallback"
    );
    cleanup_db(&path);
}

#[test]
fn test_list_sessions_recap_does_not_inflate_main_session_numbers() {
    // An existing session with both main and recap keeps its token totals and
    // conversation counts identical to the pre-#7271 behavior.
    let store = make_store_with_pending(&[
        ("c1", "sess-a", "conv-1", "main", 1000),
        ("c2", "sess-a", "conv-2", "recap", 2000),
    ]);
    let sessions = store.list_sessions(0, 10000, false).unwrap();
    assert_eq!(sessions.len(), 1);
    assert_eq!(sessions[0].conversation_count, 1);
    assert_eq!(sessions[0].total_input_tokens, 0); // no usage rows in fixture
    let with_usage = make_store_with_pending(&[("c1", "sess-a", "conv-1", "main", 1000)]);
    {
        let conn = with_usage.conn.lock().unwrap();
        conn.execute(
            "UPDATE genai_events SET input_tokens = 100, output_tokens = 50 WHERE call_id = 'c1'",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns, input_tokens, output_tokens, total_tokens, session_id, trace_id, conversation_id, agent_name, pid, status, call_kind, event_json) \
             VALUES ('c2','llm_call',2000,2000,0,70,30,100,'sess-a','t','conv-2','test-agent',1,'complete','recap','{}')",
            [],
        )
        .unwrap();
    }
    let sessions = with_usage.list_sessions(0, 10000, false).unwrap();
    assert_eq!(sessions[0].total_input_tokens, 100, "recap tokens excluded");
    assert_eq!(sessions[0].total_output_tokens, 50, "recap tokens excluded");
    assert_eq!(
        sessions[0].conversation_count, 1,
        "recap conversation excluded"
    );
}

#[test]
fn test_list_sessions_preview_honors_call_kind_filter() {
    let store = make_store_with_pending(&[
        ("c1", "sess-a", "conv-1", "recap", 1000),
        ("c2", "sess-a", "conv-2", "main", 2000),
    ]);
    // Give both calls a user_query: the auxiliary one must not become the
    // preview when auxiliary calls are excluded.
    {
        let conn = store.conn.lock().unwrap();
        conn.execute(
            "UPDATE genai_events SET user_query = 'recap query' WHERE call_id = 'c1'",
            [],
        )
        .unwrap();
        conn.execute(
            "UPDATE genai_events SET user_query = 'main query' WHERE call_id = 'c2'",
            [],
        )
        .unwrap();
    }
    let sessions = store.list_sessions(0, 10000, false).unwrap();
    assert_eq!(sessions.len(), 1);
    assert_eq!(sessions[0].first_user_query.as_deref(), Some("main query"));
    assert_eq!(sessions[0].last_user_query.as_deref(), Some("main query"));

    // With auxiliary included, the earlier recap query becomes the first.
    let sessions_all = store.list_sessions(0, 10000, true).unwrap();
    assert_eq!(
        sessions_all[0].first_user_query.as_deref(),
        Some("recap query")
    );
    assert_eq!(
        sessions_all[0].last_user_query.as_deref(),
        Some("main query")
    );
}

#[test]
fn test_list_traces_by_session_excludes_auxiliary() {
    let store = make_store_with_pending(&[
        ("c1", "sess-x", "conv-main", "main", 1000),
        ("c2", "sess-x", "conv-recap", "recap", 2000),
        ("c3", "sess-x", "conv-main", "main", 3000),
    ]);
    let traces = store
        .list_traces_by_session("sess-x", None, None, false)
        .unwrap();
    assert_eq!(traces.len(), 1);
    assert_eq!(traces[0].conversation_id, "conv-main");
    assert_eq!(traces[0].call_count, 2);
    let traces_all = store
        .list_traces_by_session("sess-x", None, None, true)
        .unwrap();
    assert_eq!(traces_all.len(), 2);
}

#[test]
fn test_list_traces_recap_only_session_is_inspectable() {
    // #7271 review P1: a recap-only session now appears in /api/sessions, so
    // its drill-down must show the recap trace too — otherwise the list, the
    // trace view, and the ATIF event view tell three different stories.
    let store = make_store_with_pending(&[("c1", "sess-r", "conv-recap", "recap", 1000)]);
    let traces = store
        .list_traces_by_session("sess-r", None, None, false)
        .unwrap();
    assert_eq!(traces.len(), 1);
    assert_eq!(traces[0].conversation_id, "conv-recap");
    assert_eq!(traces[0].call_count, 1);
}

#[test]
fn test_list_sessions_recap_only_preview_is_inspectable() {
    // #7271 review P1: with no main rows, the recap row carries the session
    // preview; mixed sessions keep main-only previews.
    let store = make_store_with_pending(&[
        ("c1", "sess-mixed", "conv-1", "main", 1000),
        ("c2", "sess-mixed", "conv-2", "recap", 2000),
        ("c3", "sess-ro", "conv-3", "recap", 3000),
    ]);
    {
        let conn = store.conn.lock().unwrap();
        conn.execute(
            "UPDATE genai_events SET user_query = 'recap query' WHERE call_id = 'c2'",
            [],
        )
        .unwrap();
        conn.execute(
            "UPDATE genai_events SET user_query = 'recap-only query' WHERE call_id = 'c3'",
            [],
        )
        .unwrap();
    }
    let sessions = store.list_sessions(0, 10000, false).unwrap();
    let mixed = sessions
        .iter()
        .find(|s| s.session_id == "sess-mixed")
        .unwrap();
    assert_eq!(
        mixed.first_user_query, None,
        "mixed session keeps main-only preview"
    );
    let ro = sessions.iter().find(|s| s.session_id == "sess-ro").unwrap();
    assert_eq!(
        ro.first_user_query.as_deref(),
        Some("recap-only query"),
        "recap-only session preview falls back to the recap row"
    );
}

#[test]
fn test_list_sessions_text_fallback_only_without_main_rows() {
    // #7271 review P2: model/agent fallbacks must trigger only when the
    // session has zero main rows; main rows with NULL model/agent_name must
    // not be papered over by recap-row values.
    let path = std::env::temp_dir().join(format!(
        "test_text_fallback_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        // Mixed session: main rows with NULL model, recap row with a model.
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns, model, session_id, trace_id, conversation_id, agent_name, process_name, pid, status, call_kind, event_json) \
             VALUES ('m1','llm_call',1000,1100,100,NULL,'sess-a','t','c1',NULL,'proc-a',1,'complete','main','{}')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns, model, session_id, trace_id, conversation_id, agent_name, process_name, pid, status, call_kind, event_json) \
             VALUES ('m2','llm_call',2000,2100,100,'recap-model','sess-a','t','c2','recap-agent','proc-a',1,'complete','recap','{}')",
            [],
        )
        .unwrap();
        // Recap-only session: fallback must supply model/agent from the recap row.
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns, model, session_id, trace_id, conversation_id, agent_name, process_name, pid, status, call_kind, event_json) \
             VALUES ('m3','llm_call',3000,3100,100,'ro-model','sess-ro','t','c3','ro-agent','proc-b',1,'complete','recap','{}')",
            [],
        )
        .unwrap();
    }
    let sessions = store.list_sessions(0, 10000, false).unwrap();
    let mixed = sessions.iter().find(|s| s.session_id == "sess-a").unwrap();
    assert_eq!(mixed.model, None, "NULL-model main rows must stay NULL");
    assert_eq!(
        mixed.agent_name.as_deref(),
        Some("proc-a"),
        "falls back to process_name over main rows, not recap agent_name"
    );
    let ro = sessions.iter().find(|s| s.session_id == "sess-ro").unwrap();
    assert_eq!(ro.model.as_deref(), Some("ro-model"));
    assert_eq!(ro.agent_name.as_deref(), Some("ro-agent"));
    cleanup_db(&path);
}

#[test]
fn test_migration_reclassifies_legacy_analyzer_recap_rows() {
    // #7271 review P1: rows persisted as 'recap' by pre-split builds must be
    // reclassified to 'analyzer' on reopen, otherwise #2750's noise sessions
    // resurface on hosts with existing data.
    let path = std::env::temp_dir().join(format!(
        "test_analyzer_backfill_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    cleanup_db(&path);
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns, session_id, trace_id, conversation_id, agent_name, pid, status, call_kind, user_query, event_json) \
             VALUES ('a1','llm_call',1000,1100,100,'sess-legacy','t','c1','cosh',1,'complete','recap','Summarize only grounded work into the supplied JSON schema. List every business entity mentioned by a summary or prompt in that item''s entities field.','{}')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO genai_events (call_id, event_type, start_timestamp_ns, end_timestamp_ns, duration_ns, session_id, trace_id, conversation_id, agent_name, pid, status, call_kind, user_query, event_json) \
             VALUES ('a2','llm_call',2000,2100,100,'sess-qwen','t','c2','QwenCode',1,'complete','recap','Managed memory has TWO directories. Choose which one to write each memory into.','{}')",
            [],
        )
        .unwrap();
    }
    drop(store);
    // Reopen: the v11 backfill runs during schema setup.
    let reopened =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    let kinds: Vec<(String, String)> = {
        let conn = reopened.conn.lock().unwrap();
        let mut stmt = conn
            .prepare("SELECT call_id, call_kind FROM genai_events ORDER BY call_id")
            .unwrap();
        let rows = stmt
            .query_map([], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
            })
            .unwrap();
        rows.filter_map(|r| r.ok()).collect()
    };
    assert_eq!(
        kinds,
        vec![
            ("a1".to_string(), "analyzer".to_string()),
            ("a2".to_string(), "recap".to_string()),
        ],
        "only the analyzer-prompt row is reclassified; qwen recap stays recap"
    );
    cleanup_db(&path);
}

#[test]
fn test_list_traces_call_kind_filter_with_time_range() {
    let store = make_store_with_pending(&[
        ("c1", "sess-t", "conv-a", "main", 1000),
        ("c2", "sess-t", "conv-b", "recap", 2000),
        ("c3", "sess-t", "conv-c", "main", 5000),
    ]);
    let traces = store
        .list_traces_by_session("sess-t", Some(0), Some(3000), false)
        .unwrap();
    assert_eq!(traces.len(), 1);
    assert_eq!(traces[0].conversation_id, "conv-a");
    let traces_all = store
        .list_traces_by_session("sess-t", Some(0), Some(3000), true)
        .unwrap();
    assert_eq!(traces_all.len(), 2);
}

// ─── poison-recovery tests ─────────────────────────────────────────────────

/// After intentionally poisoning the conn mutex, methods that use
/// `unwrap_or_else(|e| e.into_inner())` should still operate correctly.
#[test]
fn poison_recovery_conn_still_operational() {
    let (store, path) = create_populated_store("poison_conn");

    // Intentionally poison the conn mutex by panicking while holding the lock
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let _guard = store.conn.lock().unwrap();
        panic!("intentional poison");
    }));
    assert!(result.is_err(), "Mutex should be poisoned");

    // Exercise the poison-recovery path: get_events_by_session locks conn
    // and should recover via unwrap_or_else(|e| e.into_inner())
    let events = store.get_events_by_session("sess-1").unwrap();
    assert!(
        !events.is_empty(),
        "Should still read after conn poison recovery"
    );

    // Also exercise a write path (schema.rs: wal_checkpoint via VACUUM)
    store.wal_checkpoint().unwrap();

    cleanup_db(&path);
}

/// After intentionally poisoning the pending and last_flush mutexes,
/// flush() should still operate correctly via poison recovery.
#[test]
fn poison_recovery_flush_still_operational() {
    let (store, path) = create_populated_store("poison_flush");

    // Insert a pending event (normal path) to populate the pending buffer
    let info = PendingCallInfo {
        call_id: "poison-flush-1".to_string(),
        trace_id: None,
        conversation_id: Some("c-pf".to_string()),
        session_id: Some("s-pf".to_string()),
        start_timestamp_ns: BASE_NS as u64,
        pid: 99,
        process_name: "test-proc".to_string(),
        agent_name: Some("test-agent".to_string()),
        http_method: None,
        http_path: None,
        input_messages: None,
        system_instructions: None,
        user_query: Some("hello".to_string()),
        is_sse: false,
        model: Some("gpt-4".to_string()),
        provider: Some("openai".to_string()),
        call_kind: "main".to_string(),
        pending_origin: PendingOrigin::RequestCapture,
        pending_match_key: None,
    };
    store.insert_pending(&info).unwrap();

    // Also add to the pending event buffer (for flush)
    {
        let mut pending = store.pending.lock().unwrap();
        use crate::genai::semantic::{GenAISemanticEvent, LLMCall, LLMRequest};
        let call = LLMCall::new(
            "poison-flush-2".to_string(),
            BASE_NS as u64,
            "openai".to_string(),
            "gpt-4".to_string(),
            LLMRequest {
                messages: vec![],
                temperature: None,
                max_tokens: None,
                frequency_penalty: None,
                presence_penalty: None,
                top_p: None,
                top_k: None,
                seed: None,
                stop_sequences: None,
                stream: false,
                tools: None,
                raw_body: None,
            },
            99,
            "test-agent".to_string(),
        );
        pending.push(GenAISemanticEvent::LLMCall(call));
    }

    // Poison both the pending and last_flush mutexes
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let _g1 = store.pending.lock().unwrap();
        let _g2 = store.last_flush.lock().unwrap();
        panic!("intentional poison");
    }));
    assert!(result.is_err(), "Mutexes should be poisoned");

    // flush() exercises:
    //   - pending.lock().unwrap_or_else(|e| e.into_inner())  (mod.rs)
    //   - last_flush.lock().unwrap_or_else(|e| e.into_inner())  (mod.rs)
    store.flush();

    cleanup_db(&path);
}

/// A flush that loses the SQLite write race must keep the drained events so a
/// later flush retries them instead of silently dropping completed LLM calls.
#[test]
fn flush_requeues_events_when_the_database_is_locked() {
    use crate::genai::exporter::GenAIExporter;

    let path = std::env::temp_dir().join(format!(
        "test_genai_busy_flush_{}_{}.db",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    cleanup_db(&path);
    let store = GenAISqliteStore::new_with_path_and_batch(
        &path,
        Some(crate::config::BatchConfig {
            max_size: 2,
            flush_ms: 100,
        }),
        crate::config::PeriodicStoragePolicy::default(),
    )
    .unwrap();

    // Hold the write lock on a second connection so the synchronous batch flush
    // fails with SQLITE_BUSY instead of persisting.
    let blocker = rusqlite::Connection::open(&path).expect("blocker should open");
    blocker
        .execute_batch("BEGIN IMMEDIATE;")
        .expect("blocker should take the write lock");

    let events: Vec<GenAISemanticEvent> = (0..2)
        .map(|index| {
            let call = LLMCall::new(
                format!("busy-flush-{index}"),
                BASE_NS as u64,
                "openai".to_string(),
                "gpt-4".to_string(),
                LLMRequest {
                    messages: vec![],
                    temperature: None,
                    max_tokens: None,
                    frequency_penalty: None,
                    presence_penalty: None,
                    top_p: None,
                    top_k: None,
                    seed: None,
                    stop_sequences: None,
                    stream: false,
                    tools: None,
                    raw_body: None,
                },
                100,
                "test-agent".to_string(),
            );
            GenAISemanticEvent::LLMCall(call)
        })
        .collect();
    store.export(&events);

    blocker
        .execute_batch("COMMIT;")
        .expect("blocker should release the write lock");
    store.flush();

    let conn = store.conn.lock().unwrap();
    for index in 0..2 {
        let call_id = format!("busy-flush-{index}");
        let count: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM genai_events WHERE call_id = ?1",
                rusqlite::params![call_id],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(count, 1, "event {call_id} must survive a busy flush retry");
    }
    drop(conn);
    drop(blocker);
    drop(store);
    cleanup_db(&path);
}

// ─── update_fallback_session_id (retroactive session fix-up, issue #2059) ─────────────

/// Read the current session_id of a call directly from the table.
fn session_id_of(store: &GenAISqliteStore, call_id: &str) -> Option<String> {
    let conn = store.conn.lock().unwrap();
    conn.query_row(
        "SELECT session_id FROM genai_events WHERE call_id = ?1",
        rusqlite::params![call_id],
        |r| r.get(0),
    )
    .unwrap()
}

#[test]
fn test_update_fallback_session_id_replaces_hash_fallback() {
    // 32-hex fallback (id_resolver shape) must be replaced by the real UUID.
    let store = make_store_with_pending(&[(
        "c1",
        "0123456789abcdef0123456789abcdef",
        "conv-1",
        "main",
        1000,
    )]);
    let uuid = "550e8400-e29b-41d4-a716-446655440000";
    let updated = store.update_fallback_session_id("c1", uuid).unwrap();
    assert_eq!(updated, 1, "hash-shaped session_id must be updated");
    assert_eq!(session_id_of(&store, "c1").as_deref(), Some(uuid));
}

#[test]
fn test_update_fallback_session_id_keeps_uuid_session() {
    // A 36-char session_id is a trusted mapper/metadata UUID — never overwrite.
    let existing = "11111111-2222-4333-8444-555555555555";
    let store = make_store_with_pending(&[("c1", existing, "conv-1", "main", 1000)]);
    let updated = store
        .update_fallback_session_id("c1", "550e8400-e29b-41d4-a716-446655440000")
        .unwrap();
    assert_eq!(
        updated, 0,
        "existing UUID session_id must not be overwritten"
    );
    assert_eq!(session_id_of(&store, "c1").as_deref(), Some(existing));
}

#[test]
fn test_update_fallback_session_id_unknown_call_id() {
    let store = make_store_with_pending(&[(
        "c1",
        "0123456789abcdef0123456789abcdef",
        "conv-1",
        "main",
        1000,
    )]);
    let updated = store
        .update_fallback_session_id("no-such-call", "550e8400-e29b-41d4-a716-446655440000")
        .unwrap();
    assert_eq!(updated, 0, "unknown call_id must update nothing");
}

#[test]
fn test_update_fallback_session_id_keeps_other_lengths() {
    // Anything that is not the 32-hex fallback shape — e.g. a 20-char custom
    // session id — must be left alone, not just 36-char UUIDs.
    let existing = "custom-session-20ch!";
    assert_eq!(existing.len(), 20);
    let store = make_store_with_pending(&[("c1", existing, "conv-1", "main", 1000)]);
    let updated = store
        .update_fallback_session_id("c1", "550e8400-e29b-41d4-a716-446655440000")
        .unwrap();
    assert_eq!(updated, 0, "non-32-char session_id must not be overwritten");
    assert_eq!(session_id_of(&store, "c1").as_deref(), Some(existing));
}

#[test]
fn test_update_fallback_session_id_keeps_non_hex_32_chars() {
    // 32 chars but not lowercase hex ('Z' and uppercase) — not a fallback
    // shape, must be left alone. Reverting the NOT GLOB guard fails this.
    for existing in [
        "Z123456789abcdef0123456789abcdef",
        "0123456789ABCDEF0123456789abcdef",
    ] {
        assert_eq!(existing.len(), 32);
        let store = make_store_with_pending(&[("c1", existing, "conv-1", "main", 1000)]);
        let updated = store
            .update_fallback_session_id("c1", "550e8400-e29b-41d4-a716-446655440000")
            .unwrap();
        assert_eq!(
            updated, 0,
            "non-hex 32-char session_id must not be overwritten"
        );
        assert_eq!(session_id_of(&store, "c1").as_deref(), Some(existing));
    }
}

// ---------------------------------------------------------------------------
// Background maintenance and emergency size pruning
// ---------------------------------------------------------------------------

/// Cap the GenAI database at 1 MiB for size-limit tests.
fn size_test_policy() -> crate::config::PeriodicStoragePolicy {
    crate::config::PeriodicStoragePolicy {
        retention_days: 0,
        max_db_size_mb: 1,
        check_interval_secs: 1,
    }
}

fn unique_size_test_db(label: &str) -> std::path::PathBuf {
    std::env::temp_dir().join(format!(
        "test_genai_size_{label}_{}_{}.db",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ))
}

fn cleanup_size_test_db(path: &std::path::Path) {
    let _ = std::fs::remove_file(path);
    let _ = std::fs::remove_file(format!("{}-wal", path.display()));
    let _ = std::fs::remove_file(format!("{}-shm", path.display()));
}

/// Insert `rows` records of roughly `payload` bytes each via direct SQL,
/// bypassing store_event's size checks so the test controls the file size.
fn grow_db(store: &GenAISqliteStore, rows: usize, payload: usize) {
    let blob = "x".repeat(payload);
    {
        let conn = store.conn.lock().unwrap();
        for i in 0..rows {
            conn.execute(
                "INSERT INTO genai_events (event_type, start_timestamp_ns, event_json)
                 VALUES ('llm_call', ?1, ?2)",
                rusqlite::params![i as i64, blob],
            )
            .unwrap();
        }
    }
    store.wal_checkpoint().unwrap();
}

fn row_count(store: &GenAISqliteStore) -> i64 {
    let conn = store.conn.lock().unwrap();
    conn.query_row("SELECT COUNT(*) FROM genai_events", [], |r| r.get(0))
        .unwrap()
}

#[test]
fn maintenance_connection_does_not_block_capture_delivery_or_loop_detection() {
    use crate::database::{
        DatabaseAccess, DatabaseCoverage, DatabaseId, DatabaseManager, DatabaseRole, DatabaseSpec,
    };
    use std::sync::{Arc, mpsc};

    let (live, path) = create_populated_store("maintenance-isolation");
    let live = Arc::new(live);
    let manager = DatabaseManager::new(
        DatabaseRole::Trace,
        [DatabaseSpec::new(
            DatabaseId::GenAi,
            &path,
            DatabaseAccess::ReadWrite,
            DatabaseCoverage::Full,
        )],
    )
    .unwrap();
    let maintenance = manager
        .open_read_write(DatabaseId::GenAi, |path| {
            GenAISqliteStore::open_maintenance_existing(path, size_test_policy(), &live)
        })
        .unwrap();
    let (ready_tx, ready_rx) = mpsc::sync_channel(1);
    let (release_tx, release_rx) = mpsc::sync_channel(1);
    let job = manager
        .maintenance_job(DatabaseId::GenAi, Duration::from_secs(3600), move || {
            let connection = maintenance.conn.lock().unwrap();
            ready_tx.send(()).unwrap();
            release_rx.recv().unwrap();
            drop(connection);
            maintenance.maintain_with_limit_mb(1).map_err(|error| {
                agentsight_sqlite_lifecycle::LifecycleError::MaintenanceJobFailed(error.to_string())
            })
        })
        .unwrap();
    manager.start_maintenance(vec![job]).unwrap();
    ready_rx.recv_timeout(Duration::from_secs(2)).unwrap();

    let (done_tx, done_rx) = mpsc::sync_channel(1);
    let writer = Arc::clone(&live);
    let capture = std::thread::spawn(move || {
        let request =
            serde_json::from_value(serde_json::json!({"messages":[],"stream":false})).unwrap();
        let mut call = LLMCall::new(
            "during-maintenance".into(),
            BASE_NS as u64,
            "openai".into(),
            "fixture".into(),
            request,
            1,
            "fixture".into(),
        );
        call.metadata
            .insert("conversation_id".into(), "live-conversation".into());
        let result = writer
            .complete_captured(&GenAISemanticEvent::LLMCall(call))
            .map(|_| {
                writer
                    .get_recent_calls_for_conversation("live-conversation", 5)
                    .map(|calls| calls.len())
            })
            .map_err(|error| error.to_string());
        done_tx.send(result).unwrap();
    });
    let completed = done_rx.recv_timeout(Duration::from_secs(2));
    release_tx.send(()).unwrap();
    manager.stop_maintenance().unwrap();
    capture.join().unwrap();
    assert_eq!(
        completed.unwrap().unwrap(),
        Some(1),
        "delivery and its follow-up query must not wait for maintenance"
    );
    drop(live);
    drop(manager);
    cleanup_size_test_db(&path);
}

#[test]
fn maintenance_yields_until_all_capture_write_guards_are_released() {
    let (capture, path) = create_populated_store("capture-priority");
    let maintenance = GenAISqliteStore::open_maintenance_existing(
        &path,
        PeriodicStoragePolicy::default(),
        &capture,
    )
    .unwrap();
    let first = capture.prioritize_capture();
    let second = capture.prioritize_capture();
    maintenance.maintain().unwrap();
    assert_eq!(row_count(&capture), 6);
    assert_eq!(
        maintenance
            .delete_maintenance_batch(super::schema::PruneTable::Events, None, 128,)
            .unwrap(),
        0
    );
    drop(first);
    maintenance.maintain().unwrap();
    assert_eq!(
        row_count(&capture),
        6,
        "one active or queued capture still has priority"
    );
    drop(second);
    maintenance.maintain().unwrap();
    assert_eq!(
        row_count(&capture),
        0,
        "retention resumes after capture makes progress"
    );
    drop(maintenance);
    drop(capture);
    cleanup_size_test_db(&path);
}

#[test]
fn maintenance_checkpoint_yields_to_a_pinned_reader() {
    let path = unique_size_test_db("passive-checkpoint");
    let live = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
    grow_db(&live, 300, 10 * 1024);
    let reader = rusqlite::Connection::open(&path).unwrap();
    reader
        .execute_batch("BEGIN; SELECT COUNT(*) FROM genai_events;")
        .unwrap();
    live.conn.lock().unwrap().execute(
        "INSERT INTO genai_events (event_type, start_timestamp_ns, event_json) VALUES ('llm_call', 301, '{}')", [],
    ).unwrap();
    let maintenance =
        GenAISqliteStore::open_maintenance_existing(&path, size_test_policy(), &live).unwrap();
    maintenance
        .conn
        .lock()
        .unwrap()
        .busy_timeout(Duration::from_secs(5))
        .unwrap();
    let started = Instant::now();
    maintenance.maintain().unwrap();
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "a pinned reader must not invoke the checkpoint busy timeout"
    );
    assert_eq!(
        row_count(&live),
        301,
        "an incomplete checkpoint must prevent capacity deletion"
    );
    reader.execute_batch("ROLLBACK").unwrap();
    maintenance.maintain().unwrap();
    assert!(row_count(&live) < 301);
    drop(maintenance);
    drop(reader);
    drop(live);
    cleanup_size_test_db(&path);
}

#[test]
fn maintenance_deletion_batches_bound_payload_and_preserve_pending() {
    use super::schema::PruneTable;

    let path = unique_size_test_db("bounded-batches");
    let live = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
    {
        let conn = live.conn.lock().unwrap();
        let payload = "x".repeat(1024 * 1024);
        for timestamp in 1..=2 {
            conn.execute(
                "INSERT INTO genai_events (event_type, start_timestamp_ns, event_json, input_messages, user_query)
                 VALUES ('llm_call', ?1, ?2, ?2, ?2)", params![timestamp, payload],
            ).unwrap();
        }
        conn.execute(
            "INSERT INTO genai_events (event_type, start_timestamp_ns, status, event_json)
             VALUES ('llm_call', 0, 'pending', ?1), ('llm_call', 3, 'complete', ?2)",
            params![payload, "x".repeat(6 * 1024 * 1024)],
        )
        .unwrap();
    }
    let maintenance =
        GenAISqliteStore::open_maintenance_existing(&path, size_test_policy(), &live).unwrap();
    for remaining in [3, 2, 1] {
        assert_eq!(
            maintenance
                .delete_maintenance_batch(PruneTable::Events, None, usize::MAX)
                .unwrap(),
            1
        );
        assert_eq!(row_count(&live), remaining);
    }
    let status: String = live
        .conn
        .lock()
        .unwrap()
        .query_row("SELECT status FROM genai_events", [], |row| row.get(0))
        .unwrap();
    assert_eq!(status, "pending");
    drop(maintenance);
    drop(live);
    cleanup_size_test_db(&path);
}

#[test]
fn maintenance_rechecks_rows_adopted_after_selection() {
    use super::schema::PruneTable;
    use std::cell::RefCell;
    use std::sync::mpsc;

    type Handoff = (mpsc::SyncSender<()>, mpsc::Receiver<()>);
    thread_local! {
        static HANDOFF: RefCell<Option<Handoff>> = const { RefCell::new(None) };
    }

    let path = unique_size_test_db("adoption-during-prune");
    let live = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
    live.conn
        .lock()
        .unwrap()
        .execute(
            "INSERT INTO genai_events (event_type, start_timestamp_ns, status, event_json)
         VALUES ('llm_call', 1, 'interrupted', '{}')",
            [],
        )
        .unwrap();
    let maintenance =
        GenAISqliteStore::open_maintenance_existing(&path, size_test_policy(), &live).unwrap();
    let blocker = rusqlite::Connection::open(&path).unwrap();
    blocker
        .execute_batch("BEGIN IMMEDIATE; UPDATE genai_events SET status = 'pending';")
        .unwrap();
    let (selected_tx, selected_rx) = mpsc::sync_channel(1);
    let (resume_tx, resume_rx) = mpsc::sync_channel(1);
    let prune = std::thread::spawn(move || {
        HANDOFF.with(|state| *state.borrow_mut() = Some((selected_tx, resume_rx)));
        maintenance
            .conn
            .lock()
            .unwrap()
            .busy_handler(Some(|attempt| {
                attempt == 0
                    && HANDOFF.with(|state| {
                        let state = state.borrow();
                        let (selected, resume) = state.as_ref().unwrap();
                        selected.send(()).is_ok() && resume.recv().is_ok()
                    })
            }))
            .unwrap();
        maintenance
            .delete_maintenance_batch(PruneTable::Events, None, 128)
            .map_err(|error| error.to_string())
    });

    // The committed row is still interrupted during selection. Its adoption
    // becomes visible only after maintenance attempts to acquire the write lock.
    let selected = selected_rx.recv_timeout(Duration::from_secs(2));
    blocker.execute_batch("COMMIT").unwrap();
    let _ = resume_tx.send(());
    let deleted = prune.join().unwrap().unwrap();
    selected.unwrap();
    assert_eq!(deleted, 0, "an adopted in-flight row must survive pruning");
    assert_eq!(row_count(&live), 1);
    drop(blocker);
    drop(live);
    cleanup_size_test_db(&path);
}

#[test]
fn maintenance_defers_a_busy_writer_then_resumes_retention() {
    let path = unique_size_test_db("defer-busy-writer");
    let policy = PeriodicStoragePolicy::new(1, 0, 1);
    let live = GenAISqliteStore::new_with_path(&path, policy).unwrap();
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos() as i64;
    live.conn
        .lock()
        .unwrap()
        .execute(
            "INSERT INTO genai_events (event_type, start_timestamp_ns, event_json)
         VALUES ('llm_call', 1, '{}'), ('llm_call', ?1, '{}')",
            [now],
        )
        .unwrap();
    let maintenance = GenAISqliteStore::open_maintenance_existing(&path, policy, &live).unwrap();
    let blocker = rusqlite::Connection::open(&path).unwrap();
    blocker.execute_batch("BEGIN IMMEDIATE").unwrap();
    maintenance.maintain().unwrap();
    assert_eq!(row_count(&live), 2);
    blocker.execute_batch("ROLLBACK").unwrap();
    maintenance.maintain().unwrap();
    assert_eq!(row_count(&live), 1);
    drop(blocker);
    drop(maintenance);
    drop(live);
    cleanup_size_test_db(&path);
}

/// Covers all three adaptive prune branches: overshoot 1-2x (10% per
/// iteration), 2-5x (25%), and 5x+ (50%). Each scenario must converge
/// below the prune threshold within the iteration bound.
#[test]
fn maintenance_converges_for_all_overshoot_levels() {
    // (label, rows x 10KB) => ~1.5MB / ~3MB / ~6MB against a 1MB cap.
    for (label, rows) in [("low", 150), ("mid", 300), ("high", 600)] {
        let path = unique_size_test_db(label);
        let store = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
        grow_db(&store, rows, 10 * 1024);
        let threshold = 1024 * 1024 * 9 / 10;
        assert!(
            store.get_total_db_size() > threshold,
            "{label}: setup must exceed the prune threshold"
        );

        store.maintain().unwrap();

        // Convergence is on logical size: the physical file keeps its peak
        // size (freed pages stay on the freelist, #2888).
        assert!(
            store.effective_db_size() < threshold,
            "{label}: logical size must drop below threshold, got {} bytes",
            store.effective_db_size()
        );
        assert!(
            row_count(&store) < rows as i64,
            "{label}: oldest records must have been deleted"
        );
        drop(store);
        cleanup_size_test_db(&path);
    }
}

/// A no-op when the database is already within the threshold.
#[test]
fn maintenance_prunes_dominant_evaluations_without_deleting_genai_events() {
    let path = unique_size_test_db("dominant-evaluations");
    let store = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
    {
        let conn = store.conn.lock().unwrap();
        conn.execute_batch(
            "CREATE TABLE evaluation_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                result_json TEXT
            );",
        )
        .unwrap();
        for index in 0..10 {
            conn.execute(
                "INSERT INTO genai_events (event_type, start_timestamp_ns, event_json)
                 VALUES ('llm_call', ?1, 'small')",
                [index],
            )
            .unwrap();
        }
        let payload = "x".repeat(32 * 1024);
        for _ in 0..100 {
            conn.execute(
                "INSERT INTO evaluation_runs (result_json) VALUES (?1)",
                [&payload],
            )
            .unwrap();
        }
    }
    store.wal_checkpoint().unwrap();

    store.maintain().unwrap();

    let conn = store.conn.lock().unwrap();
    let events: i64 = conn
        .query_row("SELECT COUNT(*) FROM genai_events", [], |row| row.get(0))
        .unwrap();
    let evaluations: i64 = conn
        .query_row("SELECT COUNT(*) FROM evaluation_runs", [], |row| row.get(0))
        .unwrap();
    assert_eq!(events, 10);
    assert!(evaluations < 100);
    drop(conn);
    drop(store);
    cleanup_size_test_db(&path);
}

#[test]
fn maintenance_prunes_a_legacy_evaluation_table() {
    // The sibling delete path already guards for an `evaluation_runs` table
    // written before the `result_json` column existed. The candidate scan did
    // not, so a store with that supported shape failed the whole maintenance
    // pass on every attempt and never enforced its size limit.
    let path = unique_size_test_db("legacy-evaluations");
    let store = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
    {
        let conn = store.conn.lock().unwrap();
        conn.execute_batch(
            "CREATE TABLE evaluation_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
             INSERT INTO evaluation_runs (created_at) VALUES ('2020-01-01 00:00:00');",
        )
        .unwrap();
    }
    grow_db(&store, 150, 10 * 1024);
    assert!(store.get_total_db_size() > 1024 * 1024 * 9 / 10);

    store
        .maintain()
        .expect("a legacy evaluation table must not fail size maintenance");

    assert!(
        store.effective_db_size() < 1024 * 1024 * 9 / 10,
        "size maintenance must still converge, got {} bytes",
        store.effective_db_size()
    );
    drop(store);
    cleanup_size_test_db(&path);
}

#[test]
fn maintenance_never_size_prunes_pending_calls() {
    let path = unique_size_test_db("pending-protected");
    let store = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
    let payload = "x".repeat(32 * 1024);
    {
        let conn = store.conn.lock().unwrap();
        for index in 0..50 {
            conn.execute(
                "INSERT INTO genai_events
                    (event_type, status, call_id, start_timestamp_ns, event_json)
                 VALUES ('llm_call', 'pending', ?1, ?2, ?3)",
                rusqlite::params![format!("pending-{index}"), index, payload],
            )
            .unwrap();
        }
    }
    store.wal_checkpoint().unwrap();

    store.maintain().unwrap();

    let pending: i64 = store
        .conn
        .lock()
        .unwrap()
        .query_row(
            "SELECT COUNT(*) FROM genai_events WHERE status = 'pending'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(pending, 50);
    drop(store);
    cleanup_size_test_db(&path);
}

/// A no-op when the database is already within the threshold.
#[test]
fn maintenance_noop_below_threshold() {
    let path = unique_size_test_db("noop");
    let store = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
    grow_db(&store, 10, 64);

    store.maintain().unwrap();

    assert_eq!(
        row_count(&store),
        10,
        "below-threshold prune must not delete"
    );
    drop(store);
    cleanup_size_test_db(&path);
}

#[test]
fn maintenance_removes_expired_evaluation_rows() {
    let path = unique_size_test_db("evaluation-retention");
    let store = GenAISqliteStore::new_with_path(
        &path,
        crate::config::PeriodicStoragePolicy {
            retention_days: 1,
            max_db_size_mb: 0,
            check_interval_secs: 1,
        },
    )
    .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        conn.execute_batch(
            "CREATE TABLE evaluation_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
             );
             INSERT INTO evaluation_runs(created_at) VALUES ('2000-01-01 00:00:00');",
        )
        .unwrap();
    }

    store.maintain().unwrap();

    let count: i64 = store
        .conn
        .lock()
        .unwrap()
        .query_row("SELECT COUNT(*) FROM evaluation_runs", [], |row| row.get(0))
        .unwrap();
    assert_eq!(count, 0);
    drop(store);
    cleanup_size_test_db(&path);
}

/// When another connection holds a read snapshot, the truncating WAL
/// checkpoint returns busy and the prune loop must stop instead of deleting
/// round after round against a size that cannot converge (only the WAL keeps
/// growing) — under the pre-fix behavior the loop deleted until the table was
/// empty.
#[test]
fn age_retention_stops_before_size_pruning_when_checkpoint_is_busy() {
    let path = unique_size_test_db("age-checkpoint-busy");
    let store = GenAISqliteStore::new_with_path(
        &path,
        crate::config::PeriodicStoragePolicy {
            retention_days: 1,
            max_db_size_mb: 1,
            check_interval_secs: 1,
        },
    )
    .unwrap();
    let payload = "x".repeat(20 * 1024);
    let now_ns = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos() as i64;
    {
        let conn = store.conn.lock().unwrap();
        for index in 0..100 {
            conn.execute(
                "INSERT INTO genai_events (event_type, start_timestamp_ns, call_id, event_json)
                 VALUES ('llm_call', 1, ?1, ?2)",
                rusqlite::params![format!("expired-{index}"), payload],
            )
            .unwrap();
        }
        conn.execute(
            "INSERT INTO genai_events (event_type, start_timestamp_ns, call_id, event_json)
             VALUES ('llm_call', ?1, 'retained', ?2)",
            rusqlite::params![now_ns, payload],
        )
        .unwrap();
    }

    let reader = rusqlite::Connection::open(&path).unwrap();
    reader
        .execute_batch("BEGIN; SELECT COUNT(*) FROM genai_events;")
        .unwrap();

    store.maintain().unwrap();

    let retained: i64 = store
        .conn
        .lock()
        .unwrap_or_else(|error| error.into_inner())
        .query_row(
            "SELECT COUNT(*) FROM genai_events WHERE call_id = 'retained'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(
        retained, 1,
        "size pruning must wait for a successful checkpoint"
    );
    drop(reader);
    drop(store);
    cleanup_size_test_db(&path);
}

#[test]
fn maintenance_stops_when_wal_checkpoint_busy() {
    let path = unique_size_test_db("busy");
    let store = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
    grow_db(&store, 300, 10 * 1024);
    store.wal_checkpoint().unwrap();

    // Hold a read snapshot on a separate connection: this blocks
    // `PRAGMA wal_checkpoint(TRUNCATE)` from completing (busy).
    let reader = rusqlite::Connection::open(&path).unwrap();
    reader
        .execute_batch("BEGIN; SELECT COUNT(*) FROM genai_events;")
        .unwrap();
    store
        .conn
        .lock()
        .unwrap()
        .execute(
            "INSERT INTO genai_events (event_type, start_timestamp_ns, event_json)
             VALUES ('llm_call', 301, ?1)",
            ["new-wal-frame"],
        )
        .unwrap();

    store.maintain().unwrap();

    let rows = row_count(&store);
    assert_eq!(
        rows, 301,
        "a busy pre-maintenance checkpoint must prevent the first deletion"
    );
    drop(reader);
    drop(store);
    cleanup_size_test_db(&path);
}

#[test]
fn reopening_does_not_run_synchronous_maintenance() {
    let path = unique_size_test_db("startup");
    {
        let store = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
        grow_db(&store, 300, 10 * 1024);
    }

    let store = GenAISqliteStore::new_with_path(&path, size_test_policy()).unwrap();
    assert_eq!(row_count(&store), 300);

    store.maintain().unwrap();
    assert!(row_count(&store) < 300);
    drop(store);
    cleanup_size_test_db(&path);
}

#[test]
fn agent_activity_summaries_group_names_and_aggregate_calls() {
    let path = unique_size_test_db("agent_activity");
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        // `provider` is set explicitly because the aggregated total depends on
        // it: Anthropic reports the cache counters outside input_tokens, so
        // they add to the total, while OpenAI-style gateways do not.
        conn.execute(
            "INSERT INTO genai_events
             (event_type, start_timestamp_ns, end_timestamp_ns, agent_name, provider,
              input_tokens, output_tokens, cache_read_tokens, event_json)
             VALUES ('llm_call', 100, 150, 'Claude', 'anthropic', 10, 5, 2, '{}')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO genai_events
             (event_type, start_timestamp_ns, end_timestamp_ns, agent_name, provider,
              input_tokens, output_tokens, cache_creation_tokens, event_json)
             VALUES ('llm_call', 200, 0, 'claude', 'anthropic', 20, 10, 3, '{}')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO genai_events
             (event_type, start_timestamp_ns, agent_name, input_tokens,
              output_tokens, event_json)
             VALUES ('tool_use', 300, 'Claude', 999, 999, '{}')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO genai_events
             (event_type, start_timestamp_ns, process_name, provider, input_tokens,
              output_tokens, event_json)
             VALUES ('llm_call', 250, 'Codex', 'openai', 7, 3, '{}')",
            [],
        )
        .unwrap();
    }

    let summaries = store.list_agent_activity_summaries().unwrap();

    assert_eq!(summaries.len(), 2);
    assert_eq!(summaries[0].agent_name, "Codex");
    assert_eq!(summaries[0].last_seen_ns, 250);
    assert_eq!(summaries[0].total_calls, 1);
    assert_eq!(summaries[0].total_tokens, 10);
    assert_eq!(summaries[1].agent_name, "Claude");
    assert_eq!(summaries[1].last_seen_ns, 200);
    assert_eq!(summaries[1].total_calls, 2);
    // Anthropic: (10 + 5 + 2) + (20 + 10 + 3).
    assert_eq!(summaries[1].total_tokens, 50);

    drop(store);
    cleanup_size_test_db(&path);
}

/// A `genai_events` table created before the `conversation_id` column existed
/// must be migrated before the index batch that references it. SQLite resolves
/// column names when it prepares `CREATE INDEX`, so with the old ordering the
/// batch aborted with "no such column: conversation_id" and the store never
/// initialized (same defect as the interruption store's issue #3314).
#[test]
fn legacy_db_without_conversation_id_is_migrated_before_index_creation() {
    let path = std::env::temp_dir().join(format!(
        "test_genai_legacy_conversation_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    {
        let conn = rusqlite::Connection::open(&path).unwrap();
        // Shape written by the release before conversation_id was added:
        // every column the first index batch references except conversation_id.
        conn.execute_batch(
            "CREATE TABLE genai_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                call_id TEXT,
                trace_id TEXT,
                session_id TEXT,
                instance TEXT,
                start_timestamp_ns INTEGER NOT NULL,
                pid INTEGER,
                model TEXT,
                provider TEXT,
                event_json TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );",
        )
        .unwrap();
    }

    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .expect("store must initialize on a pre-conversation_id database");

    let conn = store.conn.lock().unwrap();
    let columns: Vec<String> = conn
        .prepare("SELECT name FROM pragma_table_info('genai_events')")
        .unwrap()
        .query_map([], |row| row.get(0))
        .unwrap()
        .filter_map(|r| r.ok())
        .collect();
    assert!(
        columns.iter().any(|c| c == "conversation_id"),
        "migration must add conversation_id, got {columns:?}"
    );
    let indexes: Vec<String> = conn
        .prepare("SELECT name FROM sqlite_master WHERE type='index'")
        .unwrap()
        .query_map([], |row| row.get(0))
        .unwrap()
        .filter_map(|r| r.ok())
        .collect();
    assert!(
        indexes.iter().any(|i| i == "idx_genai_conversation_id"),
        "the conversation_id index must exist, got {indexes:?}"
    );
    drop(conn);
    let _ = std::fs::remove_file(&path);
}

/// Non-LLMCall events must land in `genai_events`: the INSERTs named a
/// `timestamp_ns` column that the table does not have (the column is
/// `start_timestamp_ns`, NOT NULL), so `store_event` returned Err and
/// `flush` only logged — such events were silently dropped.
#[test]
fn non_llm_events_are_persisted_with_the_schema_timestamp_column() {
    let path = std::env::temp_dir().join(format!(
        "test_genai_nonllm_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();

    store
        .store_event(&GenAISemanticEvent::ToolUse(
            crate::genai::semantic::ToolUse {
                tool_use_id: "t1".to_string(),
                timestamp_ns: 1_700_000_000_000_000_111,
                tool_name: "read".to_string(),
                arguments: serde_json::json!({}),
                result: None,
                duration_ns: None,
                success: true,
                error: None,
                parent_llm_call_id: Some("call-1".to_string()),
                pid: 42,
            },
        ))
        .expect("a ToolUse event must be persisted");
    store
        .store_event(&GenAISemanticEvent::AgentInteraction(
            crate::genai::semantic::AgentInteraction {
                interaction_id: "i1".to_string(),
                timestamp_ns: 1_700_000_000_000_000_222,
                agent_name: "claude".to_string(),
                interaction_type: "plan".to_string(),
                content: "step".to_string(),
                parent_llm_call_id: None,
                pid: 42,
            },
        ))
        .expect("an AgentInteraction event must be persisted");
    store
        .store_event(&GenAISemanticEvent::StreamChunk(
            crate::genai::semantic::StreamChunk {
                stream_id: "s1".to_string(),
                chunk_index: 0,
                timestamp_ns: 1_700_000_000_000_000_333,
                content: "tok".to_string(),
                parent_llm_call_id: "call-1".to_string(),
                pid: 42,
            },
        ))
        .expect("a StreamChunk event must be persisted");

    let conn = store.conn.lock().unwrap();
    let rows: Vec<(String, i64)> = conn
        .prepare(
            "SELECT event_type, start_timestamp_ns FROM genai_events \
             WHERE event_type IN ('tool_use', 'agent_interaction', 'stream_chunk') \
             ORDER BY start_timestamp_ns",
        )
        .unwrap()
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
        .unwrap()
        .filter_map(|r| r.ok())
        .collect();
    assert_eq!(
        rows,
        vec![
            ("tool_use".to_string(), 1_700_000_000_000_000_111),
            ("agent_interaction".to_string(), 1_700_000_000_000_000_222),
            ("stream_chunk".to_string(), 1_700_000_000_000_000_333),
        ]
    );
    drop(conn);
    let _ = std::fs::remove_file(&path);
}

/// `get_call_turn_indices` reads a nullable column as `String`, so one NULL
/// `call_id` row fails the whole map — the sibling
/// `get_tool_call_turn_indices` was hardened for exactly this shape and this
/// function was missed.
#[test]
fn call_turn_indices_survive_a_null_call_id_row() {
    let path = std::env::temp_dir().join(format!(
        "test_genai_turnidx_null_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    {
        let conn = store.conn.lock().unwrap();
        conn.execute_batch(
            "INSERT INTO genai_events (event_type, call_id, session_id, start_timestamp_ns, event_json)
             VALUES ('llm_call', 'call-a', 'sess-1', 100, '{}');
             INSERT INTO genai_events (event_type, call_id, session_id, start_timestamp_ns, event_json)
             VALUES ('llm_call', NULL, 'sess-1', 200, '{}');
             INSERT INTO genai_events (event_type, call_id, session_id, start_timestamp_ns, event_json)
             VALUES ('llm_call', 'call-b', 'sess-1', 300, '{}');",
        )
        .unwrap();
    }

    let indices = store
        .get_call_turn_indices(&["sess-1"])
        .expect("a NULL call_id row must not fail the whole map");
    assert_eq!(indices.get("call-a"), Some(&1));
    // The skipped row is not a call, so it must not consume a turn either.
    assert_eq!(indices.get("call-b"), Some(&2));
    drop(store);
    let _ = std::fs::remove_file(&path);
}

/// A failed recent-calls lookup must not be reported as an empty window.
///
/// The DeadLoop detector reads a short window as "too few repetitions to be a
/// loop", so folding a storage error into an empty list silently disabled the
/// interruption — and the auto-kill behind it — for that conversation, with no
/// log line to say so.
#[test]
fn a_failed_recent_calls_lookup_is_not_an_empty_window() {
    let dir = std::env::temp_dir().join(format!(
        "test_recent_calls_lookup_failure_{}",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    let db = dir.join("foreign.db");
    // The shape a foreign or legacy file has: the table the lookup selects
    // from exists, without any of the columns it selects.
    rusqlite::Connection::open(&db)
        .expect("fixture connection")
        .execute_batch("CREATE TABLE genai_events (id INTEGER PRIMARY KEY);")
        .expect("fixture schema");
    let store = GenAISqliteStore::open_read_only_existing(&db).expect("foreign store");

    assert!(
        store
            .get_recent_calls_for_conversation("conv-1", 10)
            .is_none(),
        "an unreadable window must be reported as unknown, not as an empty one"
    );

    drop(store);
    let _ = std::fs::remove_dir_all(&dir);
}

/// The answer the detector does consume: this conversation's calls, oldest
/// first, each with the tokens and the parsed output summary it counts
/// repetitions over.
#[test]
fn a_successful_recent_calls_lookup_returns_the_calls_oldest_first() {
    let path = std::env::temp_dir().join(format!(
        "test_recent_calls_lookup_success_{}.db",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();

    {
        let conn = store.conn.lock().unwrap();
        let sql = "INSERT INTO genai_events (\
                   call_id, event_type, start_timestamp_ns, end_timestamp_ns,\
                   conversation_id, agent_name, pid, status, input_tokens,\
                   output_tokens, output_messages, event_json\
                   ) VALUES (?1,'llm_call',?2,?3,'conv-success','agent-s',7,'complete',?4,?5,?6,'{}')";
        // Inserted newest-first on purpose: the ascending order the detector
        // replays has to come from the query, not from the insertion order.
        conn.execute(
            sql,
            params![
                "call-b",
                BASE_NS + STEP_NS,
                BASE_NS + 2 * STEP_NS,
                20_i64,
                5_i64,
                r#"[{"parts":[{"type":"tool_call","name":"read_file","arguments":{"path":"b"}}]}]"#,
            ],
        )
        .unwrap();
        conn.execute(
            sql,
            params![
                "call-a",
                BASE_NS,
                BASE_NS + STEP_NS,
                10_i64,
                2_i64,
                r#"[{"parts":[{"type":"tool_call","name":"read_file","arguments":{"path":"a"}}]}]"#,
            ],
        )
        .unwrap();
    }

    let calls = store
        .get_recent_calls_for_conversation("conv-success", 10)
        .expect("a readable window is not a failure");
    assert_eq!(
        calls
            .iter()
            .map(|call| call.call_id.as_str())
            .collect::<Vec<_>>(),
        vec!["call-a", "call-b"],
        "the window is replayed oldest-first"
    );
    assert_eq!((calls[0].input_tokens, calls[0].output_tokens), (10, 2));
    assert_eq!(
        calls[0]
            .tool_calls
            .iter()
            .map(|call| call.name.as_str())
            .collect::<Vec<_>>(),
        vec!["read_file"]
    );
    // An empty conversation is an empty window, not the failure `None` means,
    // and another conversation's calls stay out of this window.
    assert_eq!(
        store
            .get_recent_calls_for_conversation("conv-other", 10)
            .map(|calls| calls.len()),
        Some(0)
    );

    drop(store);
    let _ = std::fs::remove_file(&path);
}
