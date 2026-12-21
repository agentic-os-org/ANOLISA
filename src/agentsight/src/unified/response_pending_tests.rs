//! Parser-to-storage lifecycle regressions without loading or attaching probes.

use super::*;
use crate::aggregator::{AggregatedResult, ConnectionState};
use crate::config::RuntimeLimits;
use crate::parser::Parser;
use crate::probes::sslsniff::SslEvent;
use crate::storage::sqlite::PendingOrigin;

const PID: u32 = 3_999_989;

#[test]
fn local_sqlite_completion_releases_payload_and_repairs_session() {
    let dir = super::tests::unique_tmp_dir("local-completion");
    let store = Arc::new(
        GenAISqliteStore::new_with_path(
            &dir.join("genai_events.db"),
            crate::config::PeriodicStoragePolicy::default(),
        )
        .unwrap(),
    );
    let log_path = dir.join("logtail/events.jsonl");
    let logtail = Arc::new(LogtailExporter::new_with_path_dynamic(
        log_path.to_str().unwrap(),
        None,
        true,
        false,
        true,
    ));
    let exporters: Vec<Box<dyn GenAIExporter>> =
        vec![Box::new(Arc::clone(&store)), Box::new(Arc::clone(&logtail))];
    let local_delivery = super::delivery::can_complete_locally(false, true, &exporters);
    assert!(
        local_delivery,
        "an undeployed default file sink must not retain payloads"
    );
    let mut aggregator = Aggregator::new();
    let text = "x".repeat(1024 * 1024);
    let body = serde_json::json!({"model":"fixture","messages":[{"role":"user","content":text}],"stream":true}).to_string();
    let request = format!(
        "POST /v1/chat/completions HTTP/1.1\r\nHost: api.openai.com\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    );
    assert!(feed(&mut aggregator, 1, request.as_bytes()).is_empty());
    assert!(
        feed(
            &mut aggregator,
            0,
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
        )
        .is_empty()
    );
    let response = "data: {\"id\":\"local-fixture\",\"model\":\"fixture\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"hello\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":12,\"completion_tokens\":1000,\"total_tokens\":1012}}\n\ndata: [DONE]\n\n";
    let captured = feed(&mut aggregator, 0, response.as_bytes());
    assert_eq!(captured.len(), 1);
    let mut analysis = Analyzer::new().analyze_for_delivery(&captured[0], true);
    drop(captured);
    let mut mapper = ResponseSessionMapper::new();
    let (mut output, pending) = GenAIBuilder::new().build_for_owned_delivery(
        &analysis,
        &mapper,
        &HashMap::new(),
        !local_delivery,
    );
    assert!(
        pending.is_none(),
        "local completion needs no pending-row body copies"
    );
    assert_eq!(output.pending_response_id.as_deref(), Some("local-fixture"));
    output.take_raw_bodies(&mut analysis);
    drop(analysis);
    let GenAISemanticEvent::LLMCall(call) = &output.events[0] else {
        panic!("expected captured call")
    };
    let conversation = call.metadata["conversation_id"].clone();
    let mut expected = serde_json::to_value(&output.events[0]).unwrap();
    let pid = super::delivery::complete_local_genai(&output, &store, &exporters)
        .unwrap()
        .unwrap();
    assert_eq!(pid, PID);
    assert!(
        !log_path.exists(),
        "inactive export must not create a deployment file"
    );
    {
        let rows = store.get_events_by_conversation(&conversation).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].status.as_deref(), Some("complete"));
        assert_eq!(rows[0].total_tokens, 1012);
        assert_eq!(rows[0].user_query.as_deref(), Some(text.as_str()));
        assert_eq!(
            serde_json::from_str::<serde_json::Value>(rows[0].event_json.as_deref().unwrap())
                .unwrap(),
            expected
        );
    }
    let mut fixups = lru::LruCache::new(std::num::NonZeroUsize::new(4).unwrap());
    fixups.put(
        pid,
        retro_fixup_call_ids(pid, &output.events)
            .into_iter()
            .map(|id| (id, std::time::Instant::now(), None))
            .collect(),
    );
    drop(output);
    let session = "550e8400-e29b-41d4-a716-446655440000";
    mapper.process_filewrite(&FileWriteEvent {
        timestamp_ns: 2_000_000_000,
        pid,
        tid: pid,
        uid: 0,
        write_size: 0,
        comm: "fixture".into(),
        filename: format!("{session}.jsonl"),
        cgroup_id: 0,
        buf: br#"{"responseId":"local-fixture"}"#.to_vec(),
    });
    apply_retro_session_fixup(&mut fixups, &mapper, &store, None, pid, None);
    assert!(fixups.peek(&pid).is_none());
    let rows = store.get_events_by_session(session).unwrap();
    assert_eq!(
        rows.len(),
        1,
        "late mapping repairs the persisted session column"
    );
    expected["LLMCall"]["metadata"]["session_id"] = serde_json::json!(session);
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(rows[0].event_json.as_deref().unwrap()).unwrap(),
        expected
    );
    drop(rows);
    drop(exporters);
    drop(store);
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn local_sqlite_completion_preserves_exporter_activation_and_session_wait() {
    let dir = super::tests::unique_tmp_dir("local-completion-activation");
    let store = Arc::new(
        GenAISqliteStore::new_with_path(
            &dir.join("genai_events.db"),
            crate::config::PeriodicStoragePolicy::default(),
        )
        .unwrap(),
    );
    let log_path = dir.join("logtail/events.jsonl");
    let logtail = Arc::new(LogtailExporter::new_with_path_dynamic(
        log_path.to_str().unwrap(),
        None,
        true,
        false,
        true,
    ));
    let exporters: Vec<Box<dyn GenAIExporter>> =
        vec![Box::new(Arc::clone(&store)), Box::new(Arc::clone(&logtail))];
    let mut mapper = ResponseSessionMapper::new();
    assert!(super::delivery::can_complete_locally(
        false, true, &exporters
    ));
    let (first, pending) = delivery_fixture("activation-fixture", &mapper, false);
    assert!(pending.is_none());

    // A sink becoming active after route selection must still see this call.
    std::fs::File::create(&log_path).unwrap();
    super::delivery::complete_local_genai(&first, &store, &exporters).unwrap();
    let first_record: serde_json::Value =
        serde_json::from_str(std::fs::read_to_string(&log_path).unwrap().trim()).unwrap();
    assert_eq!(first_record["gen_ai.response.id"], "activation-fixture");
    drop(first);

    // Subsequent calls use the existing queue until their session is mapped.
    let local_delivery = super::delivery::can_complete_locally(false, true, &exporters);
    assert!(!local_delivery);
    let (output, pending) = delivery_fixture("active-fixture", &mapper, !local_delivery);
    let pending = pending.unwrap();
    let call_id = pending.call_id.clone();
    store.insert_pending(&pending).unwrap();
    drop(pending);
    let mut queue = PendingGenAiQueue::default();
    queue.push(PendingGenAI {
        response_id: output.pending_response_id.unwrap(),
        events: output.events.into(),
        pid: PID,
        created_at: std::time::Instant::now(),
    });
    assert_eq!(queue.len(), 1);
    assert_eq!(
        std::fs::read_to_string(&log_path).unwrap().lines().count(),
        1
    );
    let session = "550e8400-e29b-41d4-a716-446655440000";
    mapper.process_filewrite(&FileWriteEvent {
        timestamp_ns: 2_000_000_000,
        pid: PID,
        tid: PID,
        uid: 0,
        write_size: 0,
        comm: "fixture".into(),
        filename: format!("{session}.jsonl"),
        cgroup_id: 0,
        buf: br#"{"responseId":"active-fixture"}"#.to_vec(),
    });
    for batch in queue.resolve(&mapper) {
        let events = batch.events.into_events();
        complete_deferred_genai(&events, Some(&store), &exporters, None);
    }
    assert_eq!(queue.len(), 0);
    let records: Vec<serde_json::Value> = std::fs::read_to_string(&log_path)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(records.len(), 2);
    assert_eq!(records[1]["gen_ai.response.id"], "active-fixture");
    assert_eq!(records[1]["gen_ai.session.id"], session);
    let saved = store.get_events_by_session(session).unwrap();
    assert_eq!(saved.len(), 1);
    assert_eq!(saved[0].call_id.as_deref(), Some(call_id.as_str()));
    assert_eq!(saved[0].status.as_deref(), Some("complete"));

    std::fs::remove_file(&log_path).unwrap();
    assert!(super::delivery::can_complete_locally(
        false, true, &exporters
    ));
    assert!(
        !super::delivery::can_complete_locally(true, true, &exporters),
        "FFI still needs deferred delivery"
    );
    drop(exporters);
    drop(store);
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn local_sqlite_write_failure_still_delivers_to_the_active_sink() {
    let dir = super::tests::unique_tmp_dir("local-completion-failure");
    let path = dir.join("genai_events.db");
    drop(
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap(),
    );
    let store = GenAISqliteStore::open_read_only_existing(&path).unwrap();
    let log_path = dir.join("events.jsonl");
    std::fs::File::create(&log_path).unwrap();
    let exporter = Arc::new(LogtailExporter::new_with_path_dynamic(
        log_path.to_str().unwrap(),
        None,
        true,
        false,
        true,
    ));
    let exporters: Vec<Box<dyn GenAIExporter>> = vec![Box::new(exporter)];
    assert!(!super::delivery::can_complete_locally(
        false, true, &exporters
    ));
    assert!(!super::delivery::can_complete_locally(false, false, &[]));
    let (output, pending) =
        delivery_fixture("failed-local-fixture", &ResponseSessionMapper::new(), false);
    assert!(pending.is_none());
    let error = super::delivery::complete_local_genai(&output, &store, &exporters).unwrap_err();
    assert!(error.to_string().contains("readonly"), "{error}");
    let record: serde_json::Value =
        serde_json::from_str(std::fs::read_to_string(&log_path).unwrap().trim()).unwrap();
    assert_eq!(record["gen_ai.response.id"], "failed-local-fixture");
    assert_eq!(record["gen_ai.usage.input_tokens"], "12");
    assert_eq!(record["gen_ai.usage.output_tokens"], "1");
    drop(exporters);
    drop(store);
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn busy_local_completions_survive_retry_and_deliver_each_external_record_once() {
    let dir = super::tests::unique_tmp_dir("local-write-busy");
    let path = dir.join("genai_events.db");
    let store =
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap();
    let blocker = rusqlite::Connection::open(&path).unwrap();
    blocker.execute_batch("BEGIN IMMEDIATE").unwrap();
    let log_path = dir.join("events.jsonl");
    std::fs::File::create(&log_path).unwrap();
    let exporters: Vec<Box<dyn GenAIExporter>> = vec![Box::new(Arc::new(
        LogtailExporter::new_with_path_dynamic(log_path.to_str().unwrap(), None, true, false, true),
    ))];
    let mut queue = PendingGenAiQueue::default();
    let mut mapper = ResponseSessionMapper::new();
    let limits = RuntimeLimits::default();
    let mut expected = Vec::new();
    for index in 0..5 {
        let (output, _) = delivery_fixture(&format!("busy-call-{index}"), &mapper, false);
        let error = super::delivery::complete_local_genai(&output, &store, &exporters).unwrap_err();
        assert!(super::delivery::is_retryable_sqlite_write(error.as_ref()));
        expected.push(serde_json::to_value(&output.events[0]).unwrap());
        assert!(
            queue
                .queue_local_completion(output, &store, &limits)
                .is_ok()
        );
    }
    assert_eq!(queue.len(), 5);
    assert!(queue.bytes > 0 && queue.bytes <= limits.pending_genai_max_bytes);
    let bytes = queue.bytes;
    assert!(queue.flush_for_pid(PID).is_empty());
    assert!(queue.flush_all().is_empty());
    assert_eq!(
        queue.bytes, bytes,
        "session drains must keep retry accounting"
    );
    let next_retry = queue.local_retry_after.unwrap();
    assert!(
        queue
            .retry_local_completion(
                &store,
                &mapper,
                next_retry - std::time::Duration::from_nanos(1),
                false,
            )
            .is_none()
    );
    assert_eq!(queue.local_retry_after, Some(next_retry));
    assert!(
        queue
            .retry_local_completion(&store, &mapper, std::time::Instant::now(), true)
            .is_none()
    );
    assert_eq!(
        queue.len(),
        5,
        "a second busy result must preserve the owned batch"
    );
    assert_eq!(queue.bytes, bytes);

    let session = "00000000-0000-0000-0000-000000000001";
    let session_write = FileWriteEvent {
        timestamp_ns: 2_000_000_000,
        pid: PID,
        tid: PID,
        uid: 0,
        write_size: 0,
        comm: "fixture".into(),
        filename: format!("{session}.jsonl"),
        cgroup_id: 0,
        buf: br#"{"responseId":"busy-call-0"}"#.to_vec(),
    };
    mapper.process_filewrite(&session_write);
    blocker.execute_batch("ROLLBACK").unwrap();
    for mut expected in expected {
        let (events, fixup) = queue
            .retry_local_completion(&store, &mapper, std::time::Instant::now(), true)
            .expect("completed capture survives a transient writer lock");
        assert!(
            fixup.is_none(),
            "the mapping arrived while the write was queued"
        );
        expected["LLMCall"]["metadata"]["session_id"] = serde_json::json!(session);
        assert_eq!(serde_json::to_value(&events[0]).unwrap(), expected);
        // Replayed batches remain idempotent when a previous attempt partly succeeded.
        store.complete_captured(&events[0]).unwrap();
    }
    assert_eq!(queue.len(), 0);
    assert_eq!(queue.bytes, 0);
    assert!(queue.local_retry_priority.is_none());
    let rows = store.get_events_by_session(session).unwrap();
    assert_eq!(rows.len(), 5);
    assert!(
        rows.iter()
            .all(|row| row.status.as_deref() == Some("complete") && row.total_tokens == 13)
    );
    assert_eq!(
        std::fs::read_to_string(&log_path).unwrap().lines().count(),
        5
    );
    assert!(
        queue
            .retry_local_completion(&store, &mapper, std::time::Instant::now(), true)
            .is_none()
    );
    // A SQLite-only retry already has its final session at enqueue time.
    let (resolved, _) = delivery_fixture("resolved-before-retry", &mapper, false);
    assert!(resolved.pending_response_id.is_none());
    let original = serde_json::to_value(&resolved.events[0]).unwrap();
    assert!(
        queue
            .queue_local_completion(resolved, &store, &limits)
            .is_ok()
    );
    mapper.process_filewrite(&FileWriteEvent {
        filename: "00000000-0000-0000-0000-000000000002.jsonl".into(),
        ..session_write
    });
    let (events, fixup) = queue
        .retry_local_completion(&store, &mapper, std::time::Instant::now(), true)
        .unwrap();
    assert!(fixup.is_none());
    assert_eq!(serde_json::to_value(&events[0]).unwrap(), original);
    drop(rows);
    drop(blocker);
    drop(store);
    drop(exporters);
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn local_write_retries_share_session_count_and_byte_limits() {
    let dir = super::tests::unique_tmp_dir("local-write-limits");
    let store = Arc::new(
        GenAISqliteStore::new_with_path(
            &dir.join("genai_events.db"),
            crate::config::PeriodicStoragePolicy::default(),
        )
        .unwrap(),
    );
    let mapper = ResponseSessionMapper::new();
    let mut queue = PendingGenAiQueue::default();
    let (output, _) = delivery_fixture("session-wait", &mapper, true);
    queue.push(PendingGenAI {
        response_id: output.pending_response_id.unwrap(),
        events: output.events.into(),
        pid: PID,
        created_at: std::time::Instant::now(),
    });
    let limits = RuntimeLimits {
        pending_genai_max_count: 2,
        ..Default::default()
    };
    let (output, _) = delivery_fixture("local-retry", &mapper, false);
    assert!(
        queue
            .queue_local_completion(output, &store, &limits)
            .is_ok()
    );
    let bytes = queue.bytes;
    let (output, _) = delivery_fixture("count-overflow", &mapper, false);
    assert!(
        queue
            .queue_local_completion(output, &store, &limits)
            .is_err()
    );
    let (output, _) = delivery_fixture("byte-overflow", &mapper, false);
    assert!(
        queue
            .queue_local_completion(
                output,
                &store,
                &RuntimeLimits {
                    pending_genai_max_bytes: bytes,
                    ..Default::default()
                }
            )
            .is_err()
    );
    assert_eq!(queue.len(), 2);
    assert_eq!(queue.bytes, bytes);
    queue.resync();
    assert_eq!(queue.bytes, bytes);
    assert_eq!(queue.enforce_limits(&limits).len(), 1);
    assert_eq!(queue.len(), 1);
    assert_eq!(queue.bytes, queue.local_retries[0].estimated_bytes());
    drop(queue);
    drop(store);
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn local_write_retry_does_not_loop_on_non_lock_failures() {
    let dir = super::tests::unique_tmp_dir("local-write-readonly");
    let path = dir.join("genai_events.db");
    drop(
        GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
            .unwrap(),
    );
    let store = GenAISqliteStore::open_read_only_existing(&path).unwrap();
    let mapper = ResponseSessionMapper::new();
    let (output, _) = delivery_fixture("readonly-retry", &mapper, false);
    let error = super::delivery::complete_local_genai(&output, &store, &[]).unwrap_err();
    assert!(!super::delivery::is_retryable_sqlite_write(error.as_ref()));
    let mut queue = PendingGenAiQueue::default();
    assert!(
        queue
            .queue_local_completion(output, &store, &RuntimeLimits::default())
            .is_ok()
    );
    assert!(
        queue
            .retry_local_completion(&store, &mapper, std::time::Instant::now(), true)
            .is_none()
    );
    assert_eq!(queue.len(), 0);
    assert_eq!(queue.bytes, 0);
    assert!(queue.local_retry_priority.is_none());
    drop(store);
    std::fs::remove_dir_all(dir).unwrap();
}

fn delivery_fixture(
    response_id: &str,
    mapper: &ResponseSessionMapper,
    need_pending: bool,
) -> (
    crate::genai::builder::BuildOutput,
    Option<crate::storage::sqlite::PendingCallInfo>,
) {
    let mut aggregator = fixture(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n");
    let response = serde_json::json!({"id":response_id,"model":"fixture","choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":"stop"}],"usage":{"prompt_tokens":12,"completion_tokens":1,"total_tokens":13}});
    let bytes = format!("data: {response}\n\ndata: [DONE]\n\n");
    let captured = feed(&mut aggregator, 0, bytes.as_bytes());
    assert_eq!(captured.len(), 1);
    let mut analysis = Analyzer::new().analyze_for_delivery(&captured[0], true);
    drop(captured);
    let (mut output, pending) = GenAIBuilder::new().build_for_owned_delivery(
        &analysis,
        mapper,
        &HashMap::new(),
        need_pending,
    );
    output.take_raw_bodies(&mut analysis);
    (output, pending)
}

pub(super) fn feed(aggregator: &mut Aggregator, rw: i32, bytes: &[u8]) -> Vec<AggregatedResult> {
    let event = SslEvent {
        source: 0,
        timestamp_ns: 1_000_000_000,
        delta_ns: 0,
        pid: PID,
        tid: PID,
        uid: 0,
        len: bytes.len() as u32,
        rw,
        comm: "fixture".into(),
        buf: bytes.to_vec(),
        is_handshake: false,
        ssl_ptr: 123,
    };
    aggregator.process_result(Parser::new().parse_event(Event::Ssl(event)))
}

fn fixture(prefix: &[u8]) -> Aggregator {
    let mut aggregator = Aggregator::with_limits(
        4,
        &RuntimeLimits {
            connection_idle_timeout_secs: 0,
            ..Default::default()
        },
    );
    let body = r#"{"model":"gpt-4","messages":[{"role":"user","content":"hello"}]}"#;
    let request = format!(
        "POST /v1/chat/completions HTTP/1.1\r\nHost: api.openai.com\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    );
    assert!(feed(&mut aggregator, 1, request.as_bytes()).is_empty());
    assert!(feed(&mut aggregator, 0, prefix).is_empty());
    aggregator
}

fn prefixes() -> [&'static [u8]; 3] {
    [
        b"HTTP/1.1 200 OK\r\nContent-Typ",
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{",
    ]
}

#[test]
fn crash_interruption_is_exported_once_per_inserted_event() {
    let _guard = crate::genai::logtail::tests::ENV_LOCK
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    crate::genai::logtail::set_dynamic_logtail_path("");
    let dir = super::tests::unique_tmp_dir("crash-export");
    let target = dir.join("events.jsonl");
    crate::genai::logtail::set_dynamic_logtail_path(target.to_str().unwrap());
    let interruptions = InterruptionStore::new_with_path(&dir.join("interruptions.db")).unwrap();
    let pending = vec![(
        "call-crash".to_string(),
        Some("session-crash".to_string()),
        None,
        Some("conversation-crash".to_string()),
    )];

    record_agent_crash_interruptions(
        PID,
        "fixture",
        ProcessExitStatus::decode(9),
        &pending,
        &interruptions,
        None,
    );

    let crashes = interruptions
        .list(0, i64::MAX, None, Some("agent_crash"), None, None, 100)
        .unwrap();
    assert_eq!(crashes.len(), 1);
    let crash_id = crashes[0].interruption_id.clone();
    let export_count = std::fs::read_to_string(&target)
        .unwrap()
        .lines()
        .filter_map(|line| serde_json::from_str::<serde_json::Value>(line).ok())
        .filter(|record| {
            record
                .get("agentsight.interruption.id")
                .and_then(serde_json::Value::as_str)
                == Some(crash_id.as_str())
        })
        .count();
    assert_eq!(
        export_count, 1,
        "one inserted crash must produce exactly one logtail record"
    );

    crate::genai::logtail::set_dynamic_logtail_path("");
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn response_pending_exit_and_dead_pid_preserve_crash_evidence() {
    for prefix in prefixes() {
        for dead_pid in [false, true] {
            for exit_status in [0, 9] {
                let mut aggregator = fixture(prefix);
                // Periodic eviction must not race either persistence path.
                aggregator.http_mut().evict_idle_and_oversized();
                let drained = if dead_pid {
                    assert!(!crate::utils::procfs::proc_pid(PID).exists());
                    aggregator.drain_dead_pid_connections()
                } else {
                    aggregator.drain_connections_for_pid(PID)
                };
                assert_eq!(drained.len(), 1);
                let id = &drained[0].id;
                let state = &drained[0].state;
                assert!(matches!(state, ConnectionState::ResponsePending { .. }));
                let pending = GenAIBuilder::new()
                    .build_pending_from_request(
                        state.pending_request().expect("retained request"),
                        id,
                        &ResponseSessionMapper::new(),
                        &HashMap::new(),
                    )
                    .expect("pending LLM call");
                let dir = super::tests::unique_tmp_dir("response-pending");
                let store = GenAISqliteStore::new_with_path(
                    &dir.join("genai.db"),
                    crate::config::PeriodicStoragePolicy::default(),
                )
                .unwrap();
                let interruptions =
                    InterruptionStore::new_with_path(&dir.join("interruptions.db")).unwrap();
                store.insert_pending(&pending).unwrap();
                let rows = store.list_pending_for_pids(&[PID as i32]).unwrap();
                assert_eq!(rows.len(), 1);
                record_agent_crash_interruptions(
                    PID,
                    "fixture",
                    ProcessExitStatus::decode(exit_status),
                    &rows,
                    &interruptions,
                    Some(&store),
                );
                let crashes = interruptions
                    .list(0, i64::MAX, None, Some("agent_crash"), None, None, 100)
                    .unwrap();
                assert_eq!(crashes.len(), usize::from(exit_status == 9));
                assert_eq!(
                    store.list_pending_for_pids(&[PID as i32]).unwrap().len(),
                    usize::from(exit_status == 0)
                );
                std::fs::remove_dir_all(&dir).unwrap();
            }
        }
    }
}

#[test]
fn response_pending_idle_snapshot_persists_once_and_can_resume() {
    let body = r#"{"id":"fixture","object":"chat.completion","created":0,"model":"gpt-4","choices":[{"index":0,"message":{"role":"assistant","content":"hello"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}"#;
    let response = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    );
    let sse_headers = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n";
    let sse_body = b"data: {\"id\":\"fixture\",\"object\":\"chat.completion.chunk\",\"created\":0,\"model\":\"gpt-4\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"hello\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":5,\"completion_tokens\":3,\"total_tokens\":8}}\n\ndata: [DONE]\n\n";
    for (prefix, remaining, is_sse) in [
        (&response.as_bytes()[..0], response.as_bytes(), false),
        (
            &response.as_bytes()[..26],
            &response.as_bytes()[26..],
            false,
        ),
        (
            &response.as_bytes()[..response.len() - 1],
            &response.as_bytes()[response.len() - 1..],
            false,
        ),
        (sse_headers.as_slice(), sse_body.as_slice(), true),
    ] {
        for deferred in [false, true] {
            let mut aggregator = fixture(prefix);
            aggregator.http_mut().evict_idle_and_oversized();
            let builder = GenAIBuilder::new();
            let snapshots = aggregator.snapshot_idle_connections(|id, request| {
                builder.build_pending_from_request(
                    request,
                    id,
                    &ResponseSessionMapper::new(),
                    &HashMap::new(),
                )
            });
            assert_eq!(snapshots.len(), 1);
            assert!(
                aggregator
                    .snapshot_idle_connections(|_, _| Some(()))
                    .is_empty()
            );
            let mut pending = snapshots.into_iter().next().unwrap();
            pending.pending_origin = PendingOrigin::IdleDrain;
            let dir = super::tests::unique_tmp_dir("response-pending");
            let store = GenAISqliteStore::new_with_path(
                &dir.join("genai.db"),
                crate::config::PeriodicStoragePolicy::default(),
            )
            .unwrap();
            store.insert_pending(&pending).unwrap();
            let db = rusqlite::Connection::open(dir.join("genai.db")).unwrap();
            let snapshot_id: i64 = db
                .query_row("SELECT id FROM genai_events", [], |r| r.get(0))
                .unwrap();
            let count = || {
                db.query_row("SELECT COUNT(*) FROM genai_events", [], |r| {
                    r.get::<_, i64>(0)
                })
                .unwrap()
            };
            aggregator.http_mut().evict_idle_and_oversized();
            let completed = feed(&mut aggregator, 0, remaining);
            assert_eq!(completed.len(), 1);
            let mut mapper = ResponseSessionMapper::new();
            let session = "11111111-1111-4111-8111-111111111111";
            if !deferred {
                let buf = br#"{"responseId":"fixture"}"#.to_vec();
                mapper.process_filewrite(&crate::probes::FileWriteEvent {
                    pid: PID,
                    tid: PID,
                    uid: 0,
                    timestamp_ns: 1,
                    write_size: buf.len() as u32,
                    comm: "fixture".into(),
                    filename: format!("{session}.jsonl"),
                    cgroup_id: 0,
                    buf,
                });
            }
            let analyzed = Analyzer::new().analyze_aggregated(&completed[0]);
            let (mut output, formal) =
                GenAIBuilder::new().build_with_pending(&analyzed, &mapper, &HashMap::new());
            assert_eq!(output.pending_response_id.is_some(), deferred);
            assert!(!output.events.is_empty());
            let formal = formal.unwrap();
            assert_eq!(formal.pending_match_key, pending.pending_match_key);
            // Both immediate export and deferred session resolution insert first.
            store.insert_pending(&formal).unwrap();
            store.insert_pending(&formal).unwrap();
            assert_eq!(count(), 1);
            assert_eq!(store.list_pending_for_pids(&[PID as i32]).unwrap().len(), 1);
            for event in &mut output.events {
                if let GenAISemanticEvent::LLMCall(call) = event {
                    // Simulate the session resolution that precedes deferred export.
                    call.metadata.insert("session_id".into(), session.into());
                }
                store.complete_pending(event).unwrap();
                store.insert_pending(&formal).unwrap();
                store.complete_pending(event).unwrap();
            }
            assert_eq!(count(), 1);
            let (id, call_id, status, input, output, session_id, body, streamed): (
                i64,
                String,
                String,
                i64,
                i64,
                String,
                String,
                bool,
            ) = db
                .query_row(
                    "SELECT id, call_id, status, input_tokens, output_tokens, session_id,
                     output_messages, is_sse FROM genai_events",
                    [],
                    |r| {
                        Ok((
                            r.get(0)?,
                            r.get(1)?,
                            r.get(2)?,
                            r.get(3)?,
                            r.get(4)?,
                            r.get(5)?,
                            r.get(6)?,
                            r.get(7)?,
                        ))
                    },
                )
                .unwrap();
            assert_eq!(id, snapshot_id);
            assert_eq!(call_id, formal.call_id);
            assert_eq!(status, "complete");
            assert_eq!((input, output), (5, 3));
            assert_eq!(session_id, session);
            assert!(body.contains("hello"));
            assert_eq!(streamed, is_sse);
            assert!(!aggregator.has_pending());
            drop(db);
            drop(store);
            std::fs::remove_dir_all(&dir).unwrap();
        }
    }
}

/// Minimal ChatML tokenizer (WordLevel + Whitespace) so the drain fallback's
/// chat-template path runs without the network or the real Qwen tokenizer,
/// which is not vendored in the repository.
const DRAIN_TOKENIZER_JSON: &str = r#"{
  "version": "1.0",
  "truncation": null,
  "padding": null,
  "added_tokens": [
    {"id": 0, "content": "<|im_start|>", "single_word": false, "lstrip": false, "rstrip": false, "normalized": false, "special": true},
    {"id": 1, "content": "<|im_end|>", "single_word": false, "lstrip": false, "rstrip": false, "normalized": false, "special": true},
    {"id": 2, "content": "[UNK]", "single_word": false, "lstrip": false, "rstrip": false, "normalized": false, "special": true}
  ],
  "normalizer": null,
  "pre_tokenizer": {"type": "Whitespace"},
  "post_processor": null,
  "decoder": null,
  "model": {
    "type": "WordLevel",
    "vocab": {
      "<|im_start|>": 0,
      "<|im_end|>": 1,
      "[UNK]": 2,
      "system": 3,
      "user": 4,
      "assistant": 5
    },
    "unk_token": "[UNK]"
  }
}"#;

/// ChatML template in the shape the Qwen models use; the `+` concatenation of
/// `role` and `content` fails on a non-string `content` exactly like the real
/// template does.
const DRAIN_TOKENIZER_CONFIG_JSON: &str = r#"{
  "tokenizer_class": "PreTrainedTokenizerFast",
  "chat_template": "{% if tools %}{{ '<|tools|>' + (tools | tojson) + '<|/tools|>' }}{% endif %}{% for message in messages %}{{ '<|im_start|>' + message['role'] + '\n' + message['content'] + '<|im_end|>' + '\n' }}{% endfor %}{% if add_generation_prompt %}{{ '<|im_start|>assistant\n' }}{% endif %}",
  "bos_token": "<|im_start|>",
  "eos_token": "<|im_end|>",
  "unk_token": "[UNK]",
  "model_max_length": 32768
}"#;

fn drain_fixture_tokenizer() -> LlmTokenizer {
    let dir = super::tests::unique_tmp_dir("drain-tokenizer");
    let tokenizer_path = dir.join("tokenizer.json");
    let config_path = dir.join("tokenizer_config.json");
    std::fs::write(&tokenizer_path, DRAIN_TOKENIZER_JSON).expect("write tokenizer.json");
    std::fs::write(&config_path, DRAIN_TOKENIZER_CONFIG_JSON).expect("write tokenizer config");
    LlmTokenizer::from_file(&tokenizer_path, &config_path).expect("fixture tokenizer loads")
}

/// One request on `path`, answered by an SSE stream that stops after a content
/// delta — the shape of a process that dies before the terminal usage event.
fn drain_fixture(path: &str, body: &str) -> Aggregator {
    let mut aggregator = Aggregator::with_limits(
        4,
        &RuntimeLimits {
            connection_idle_timeout_secs: 0,
            ..Default::default()
        },
    );
    let request = format!(
        "POST {path} HTTP/1.1\r\nHost: api.example.com\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    );
    assert!(feed(&mut aggregator, 1, request.as_bytes()).is_empty());
    let sse = concat!(
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n",
        "data: {\"type\":\"response.output_text.delta\",\"delta\":\"hi\"}\n\n"
    );
    assert!(feed(&mut aggregator, 0, sse.as_bytes()).is_empty());
    aggregator
}

/// A drained stream that broke before the terminal usage event must still get
/// its input tokens counted, for every request shape the capture pipeline
/// understands. The fallback used to read a private top-level `messages`
/// array, so Responses `input` and DashScope native `input.messages` requests
/// kept `input_tokens` NULL while the output side was counted from the same
/// events.
#[test]
fn drain_fallback_counts_every_request_shape() {
    let tokenizer = drain_fixture_tokenizer();
    let cases = [
        (
            "/v1/responses",
            r#"{"model":"gpt-5","instructions":"Be terse.","input":[{"type":"message","role":"user","content":"hello there"}]}"#,
        ),
        (
            "/api/v1/services/aigc/text-generation/generation",
            r#"{"model":"qwen3.5-plus","input":{"messages":[{"role":"user","content":"hello there"}]}}"#,
        ),
        (
            "/v1/chat/completions",
            r#"{"model":"gpt-4","messages":[{"role":"user","content":"hello there"}]}"#,
        ),
        // A replay that carries tool calls: `arguments` arrives as a JSON
        // string and is decoded before the template sees the messages.
        (
            "/v1/chat/completions",
            r#"{"model":"gpt-4","messages":[{"role":"user","content":"hello"},{"role":"assistant","content":null,"tool_calls":[{"id":"call_1","type":"function","function":{"name":"f","arguments":"{\"a\":1}"}}]}]}"#,
        ),
        // Gemini parallel tool parts reach the same real drain fallback.
        (
            "/v1beta/models/gemini-2.5-pro:generateContent",
            r#"{"contents":[{"role":"user","parts":[{"text":"hello"}]},{"role":"model","parts":[{"functionCall":{"name":"list_dir","args":{"path":"/tmp"}}},{"functionCall":{"name":"read_file","args":{"path":"/tmp/a"}}}]},{"role":"user","parts":[{"functionResponse":{"name":"list_dir","response":{"entries":["a","b"]}}},{"functionResponse":{"name":"read_file","response":{"content":"a body"}}}]}]}"#,
        ),
        // Typed Responses content: the chat template cannot render a block
        // array, so the raw-message count is the one that must answer.
        (
            "/v1/responses",
            r#"{"model":"gpt-5","input":[{"type":"message","role":"user","content":[{"type":"input_text","text":"hello there"}]}]}"#,
        ),
    ];
    for (path, body) in cases {
        let mut aggregator = drain_fixture(path, body);
        assert!(!crate::utils::procfs::proc_pid(PID).exists());
        let drained = aggregator.drain_dead_pid_connections();
        assert_eq!(
            drained.len(),
            1,
            "{path}: the dead-PID drain keeps the call"
        );
        let state = drained.into_iter().next().unwrap().state;
        let request_body = state.pending_request().and_then(|r| r.json_body());
        let sse_events = match state {
            ConnectionState::SseActive { sse_events, .. } => sse_events,
            _ => panic!("{path}: expected an active SSE stream to drain"),
        };
        let mut enrichment =
            GenAIBuilder::extract_sse_enrichment(&sse_events).expect("enrichment from events");
        assert!(
            enrichment.input_tokens.is_none(),
            "{path}: the truncated stream carries no usage"
        );
        // The drain path fills the missing input side from the request body.
        if enrichment.input_tokens.is_none() {
            if let Some(body) = request_body.as_ref() {
                enrichment.input_tokens = drain_request_input_tokens(body, &tokenizer);
            }
        }
        assert!(
            enrichment.input_tokens.is_some_and(|n| n > 0),
            "{path}: the drain fallback must count the request messages"
        );
    }
}

/// DashScope/Bailian native requests nest their tool definitions under
/// `parameters` (the OpenAI-compatible spelling is top level). The live
/// request parser reads both spellings; the drain fallback read only the top
/// level, so a drained native call was estimated without the tool definitions
/// the same request carries — and the chat template renders them.
#[test]
fn drain_fallback_counts_dashscope_native_parameter_tools() {
    let tokenizer = drain_fixture_tokenizer();
    let native_path = "/api/v1/services/aigc/text-generation/generation";
    let with_tools = r#"{"model":"qwen3.5-plus","input":{"messages":[{"role":"user","content":"hello there"}]},"parameters":{"result_format":"message","tools":[{"type":"function","function":{"name":"get_weather","description":"Look up the forecast for a city","parameters":{"type":"object","properties":{"city":{"type":"string"}}}}}]}}"#;

    // Walk the real drain so the fallback sees the captured request body.
    let mut aggregator = drain_fixture(native_path, with_tools);
    assert!(!crate::utils::procfs::proc_pid(PID).exists());
    let drained = aggregator.drain_dead_pid_connections();
    assert_eq!(drained.len(), 1, "the dead-PID drain keeps the call");
    let state = drained.into_iter().next().unwrap().state;
    let body = state
        .pending_request()
        .and_then(|r| r.json_body())
        .expect("the native request body survives capture");
    assert!(
        body.get("parameters")
            .and_then(|p| p.get("tools"))
            .is_some(),
        "the native tools live under parameters and must survive capture"
    );

    let counted = drain_request_input_tokens(&body, &tokenizer).expect("count");
    let without_tools: serde_json::Value = serde_json::from_str(
        r#"{"model":"qwen3.5-plus","input":{"messages":[{"role":"user","content":"hello there"}]},"parameters":{"result_format":"message"}}"#,
    )
    .unwrap();
    let baseline = drain_request_input_tokens(&without_tools, &tokenizer).expect("count");
    assert!(
        counted > baseline,
        "the native tool definitions must reach the template: {counted} vs {baseline}"
    );
}

/// A dead PID must retain provider usage from an SSE event split across reads.
#[test]
fn drain_recovers_split_event_usage() {
    let mut aggregator = Aggregator::with_limits(
        4,
        &RuntimeLimits {
            connection_idle_timeout_secs: 0,
            ..Default::default()
        },
    );
    let body = r#"{"model":"gpt-4","messages":[{"role":"user","content":"hello"}]}"#;
    let request = format!(
        "POST /v1/chat/completions HTTP/1.1\r\nHost: api.example.com\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    );
    assert!(feed(&mut aggregator, 1, request.as_bytes()).is_empty());

    let head = concat!(
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n",
        "data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\n",
    );
    assert!(feed(&mut aggregator, 0, head.as_bytes()).is_empty());
    assert!(feed(&mut aggregator, 0, b"data: {\"usage\":{\"input_tokens\":57").is_empty());
    assert!(feed(&mut aggregator, 0, b",\"output_tokens\":7}}\n\n").is_empty());

    assert!(!crate::utils::procfs::proc_pid(PID).exists());
    let drained = aggregator.drain_dead_pid_connections();
    assert_eq!(drained.len(), 1, "the dead-PID drain keeps the call");
    let removed = drained.into_iter().next().unwrap();
    let sse_events = match &removed.state {
        ConnectionState::SseActive { sse_events, .. } => sse_events,
        _ => panic!("expected an active SSE stream to drain"),
    };
    let enrichment = GenAIBuilder::extract_sse_enrichment(sse_events).expect("enrichment");
    assert_eq!(enrichment.input_tokens, Some(57));
    assert_eq!(enrichment.output_tokens, Some(7));
}

/// The drain fallback's raw-message estimate used to drop the tool
/// definitions exactly when the template render fails (a content block
/// array, the shape multimodal clients send): the Ok path renders the
/// definitions — the case above pins that — but the Err path summed only
/// the serialized messages, so a tool-carrying request whose render failed
/// was estimated without its definitions.
#[test]
fn drain_fallback_counts_tools_when_the_render_fails() {
    let tokenizer = drain_fixture_tokenizer();
    let with_tools: serde_json::Value = serde_json::from_str(
        r#"{"model":"gpt-4","messages":[{"role":"user","content":[{"type":"text","text":"hello there"}]}],"tools":[{"type":"function","function":{"name":"get_weather","description":"Look up the forecast for a city","parameters":{"type":"object","properties":{"city":{"type":"string"}}}}}]}"#,
    )
    .unwrap();
    let without_tools: serde_json::Value = serde_json::from_str(
        r#"{"model":"gpt-4","messages":[{"role":"user","content":[{"type":"text","text":"hello there"}]}]}"#,
    )
    .unwrap();

    // Sanity: the block-array content is the shape that fails the render,
    // so both bodies take the fallback, not the template.
    let fallback_without =
        drain_request_input_tokens(&without_tools, &tokenizer).expect("fallback counts");
    assert!(fallback_without > 0);

    let counted = drain_request_input_tokens(&with_tools, &tokenizer).expect("fallback counts");
    assert!(
        counted > fallback_without,
        "the tool definitions must reach the fallback estimate: {counted} vs {fallback_without}"
    );
}

/// The #7553 clean-exit completion path: a headers-only response that the
/// application never reads must land as a usable `complete` row through
/// `complete_pid_partial_responses` + `persist_drained_pending`.
#[test]
fn persist_drained_pending_completes_headers_only_response() {
    let dir = super::tests::unique_tmp_dir("persist-drained");
    let store = Arc::new(
        GenAISqliteStore::new_with_path(
            &dir.join("genai_events.db"),
            crate::config::PeriodicStoragePolicy::default(),
        )
        .unwrap(),
    );

    let mut aggregator = Aggregator::new();
    let body = serde_json::json!({
        "id": "msg_7553", "type": "message", "role": "assistant",
        "model": "claude-x",
        "content": [{"type": "text", "text": "the visible answer"}],
        "usage": {"input_tokens": 15, "output_tokens": 25}
    })
    .to_string();
    let request = format!(
        "POST /v1/messages HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
        body.len()
    );
    assert!(feed(&mut aggregator, 1, request.as_bytes()).is_empty());
    // Headers only: the application never reads the declared body.
    assert!(
        feed(
            &mut aggregator,
            0,
            b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: 74\r\n\r\n"
        )
        .is_empty()
    );

    // Clean-exit sweep completes the pair from the captured headers.
    let completed = aggregator.http_mut().complete_pid_partial_responses(PID);
    assert_eq!(completed.len(), 1, "the partial response must complete");

    let analysis = Analyzer::new().analyze_aggregated(&completed[0]);
    let (output, pending) = GenAIBuilder::new().build_with_pending(
        &analysis,
        &ResponseSessionMapper::new(),
        &HashMap::new(),
    );
    assert!(
        !output.events.is_empty(),
        "the drained pair must build events"
    );
    let mut pending = pending.expect("drained call carries pending info");

    let exporters: Vec<Box<dyn GenAIExporter>> = vec![Box::new(Arc::clone(&store))];
    super::persist_drained_genai_events(
        Some(&mut pending),
        &output.events,
        Some(store.as_ref()),
        &exporters,
        None,
    );

    let conn = rusqlite::Connection::open(dir.join("genai_events.db")).unwrap();
    let (status, in_tok, out_tok, origin): (String, i64, i64, String) = conn
        .query_row(
            "SELECT status, COALESCE(input_tokens,-1), COALESCE(output_tokens,-1), pending_origin FROM genai_events",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .unwrap();
    assert_eq!(status, "complete", "the drained call must land complete");
    assert_eq!(origin, "clean_exit_partial", "provenance must be stamped");
    // The body was never captured (the app never read it), so tokens stay 0 —
    // the regression being fixed is the row vanishing, not the token count.
    assert_eq!((in_tok, out_tok), (0, 0));
}

/// finish_partial must reject an unusable (truncated) header block so the
/// entry stays on the request-evidence path instead of emitting a broken row.
#[test]
fn finish_partial_rejects_truncated_headers() {
    let mut aggregator = Aggregator::new();
    let request = "POST /v1/messages HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\n";
    assert!(feed(&mut aggregator, 1, request.as_bytes()).is_empty());
    // Truncated header block: no terminating blank line ever arrives.
    assert!(feed(&mut aggregator, 0, b"HTTP/1.0 200 OK\r\nContent-Type: appl").is_empty());

    let completed = aggregator.http_mut().complete_pid_partial_responses(PID);
    assert!(
        completed.is_empty(),
        "a truncated header block must not produce a row"
    );
    // The entry stays on the evidence path: the dead-PID drain still sees it.
    let drained = aggregator.http_mut().drain_dead_pid_connections();
    assert_eq!(drained.len(), 1, "request evidence must be preserved");
}

/// finish_partial must accept buffered body bytes for a dead connection whose
/// framing never completed, clamping the body to the accumulated bytes.
#[test]
fn finish_partial_accepts_buffered_partial_body() {
    let mut aggregator = Aggregator::new();
    let body = "{\"id\":\"x\",\"usage\":{\"input_tokens\":7,\"output_tokens\":3}}";
    let request = format!(
        "POST /v1/messages HTTP/1.1\r\nContent-Length: {}\r\n\r\n",
        body.len()
    );
    assert!(feed(&mut aggregator, 1, request.as_bytes()).is_empty());
    // Full response in one read — completes in the live path, so instead feed
    // headers and body split with the body truncated mid-stream.
    assert!(
        feed(
            &mut aggregator,
            0,
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
        )
        .is_empty()
    );
    assert!(
        feed(
            &mut aggregator,
            0,
            format!("{:x}\r\n{}\r\n", body.len(), body).as_bytes()
        )
        .is_empty()
    );

    // Chunked without the terminal chunk: framing never completes.
    let completed = aggregator.http_mut().complete_pid_partial_responses(PID);
    assert_eq!(completed.len(), 1, "buffered body must be surfaced");
    if let AggregatedResult::HttpComplete(pair) = &completed[0] {
        let text = pair.response.body_string();
        assert!(
            text.contains("\"input_tokens\":7"),
            "buffered body bytes must be preserved: {text}"
        );
    } else {
        panic!("expected HttpComplete");
    }
}

#[test]
fn persist_drained_pending_delivers_ffi_without_sqlite_or_pending_info() {
    let mut aggregator = Aggregator::new();
    let body = r#"{"model":"claude-sonnet-4-20250514","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}"#;
    let request = format!(
        "POST /v1/messages HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    );
    assert!(feed(&mut aggregator, 1, request.as_bytes()).is_empty());
    assert!(
        feed(
            &mut aggregator,
            0,
            b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: 74\r\n\r\n"
        )
        .is_empty()
    );

    let completed = aggregator.http_mut().complete_pid_partial_responses(PID);
    assert_eq!(completed.len(), 1);
    let analysis = Analyzer::new().analyze_aggregated(&completed[0]);
    let (output, _pending) = GenAIBuilder::new().build_with_pending(
        &analysis,
        &ResponseSessionMapper::new(),
        &HashMap::new(),
    );
    assert!(
        output
            .events
            .iter()
            .any(|event| matches!(event, GenAISemanticEvent::LLMCall(_)))
    );

    let (ffi_sender, ffi_rx) = crate::ffi::FfiEventSender::test_channel();
    super::persist_drained_genai_events(None, &output.events, None, &[], Some(&ffi_sender));

    assert!(
        matches!(ffi_rx.try_recv(), Some(crate::ffi::FfiEvent::Llm(_))),
        "FFI mode without SQLite or pending_info must still receive drained CleanExitPartial LLMCalls"
    );
}
