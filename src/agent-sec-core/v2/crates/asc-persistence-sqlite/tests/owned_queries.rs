//! Real-store acceptance for required ownership, owner isolation and query failures.

use std::{
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

use asc_daemon_core::{
    PeerCredentials,
    query::{
        ObservabilityQueries, ObservabilityQueryService, QueryControl, QueryError, QueryPage,
        QueryScope, QueryWindow,
    },
};
use asc_observability::ObservabilityRecord;
use asc_persistence_sqlite::{
    observability::ObservabilitySqliteWriter,
    query::{SqliteObservabilityQueries, SqliteSecurityQueries},
    security_events::writer::SqliteEventWriter,
};
use rusqlite::Connection;
use serde_json::json;
use tempfile::TempDir;

fn control() -> QueryControl {
    QueryControl::new(Instant::now() + Duration::from_secs(5), || false)
}
fn page(offset: i64) -> QueryPage {
    QueryPage { limit: 1, offset }
}

fn record(session: &str, hook: &str, second: u32) -> ObservabilityRecord {
    ObservabilityRecord::from_json_value(&json!({
        "hook":hook, "observedAt":format!("2030-01-01T00:00:{second:02}Z"),
        "metadata":{"sessionId":session,"runId":"shared-run","toolCallId":"shared-tool"},
        "metrics":if hook=="before_tool_call" { json!({"tool_name":"exec","parameters":{"command":"echo x"}}) } else { json!({"user_input":"hello"}) }
    })).unwrap()
}

fn seed() -> (
    TempDir,
    ObservabilityQueryService,
    SqliteObservabilityQueries,
) {
    let directory = TempDir::new().unwrap();
    let obs_path = directory.path().join("obs.db");
    let sec_path = directory.path().join("sec.db");
    let writer = ObservabilitySqliteWriter::new(&obs_path).unwrap();
    for uid in [1000, 2000] {
        writer
            .write_or_raise(&record("shared-session", "before_agent_run", 1), uid)
            .unwrap();
        writer
            .write_or_raise(&record("shared-session", "before_tool_call", 2), uid)
            .unwrap();
    }
    let security = SqliteEventWriter::new(&sec_path).unwrap();
    security.probe().unwrap();
    security.prepare_query_indexes().unwrap();
    let conn = Connection::open(sec_path.clone()).unwrap();
    for uid in [1000, 2000] {
        let event = json!({"request":{"code":"echo x"},"result":{"verdict":"deny"}});
        conn.execute("INSERT INTO security_events(event_id,event_type,category,result,timestamp,timestamp_epoch,trace_id,pid,uid,session_id,run_id,tool_call_id,details) VALUES (?1,'scan','code_scan','succeeded','2030-01-01T00:00:02Z',1893456002,'',1,?2,'shared-session','shared-run','shared-tool',?3)",rusqlite::params![format!("event-{uid}"),uid,event.to_string()]).unwrap();
        // An uncorrelated failure belongs in the report's category/result counts.
        conn.execute("INSERT INTO security_events(event_id,event_type,category,result,timestamp,timestamp_epoch,trace_id,pid,uid,session_id,run_id,details) VALUES (?1,'scan','code_scan','failed','2030-01-01T00:00:03Z',1893456003,'',1,?2,'shared-session','shared-run','{}')",rusqlite::params![format!("unmatched-{uid}"),uid]).unwrap();
    }
    let reader = SqliteObservabilityQueries::new(obs_path.clone());
    let service = ObservabilityQueryService::new(
        SqliteObservabilityQueries::new(obs_path),
        SqliteSecurityQueries::new(sec_path),
    );
    (directory, service, reader)
}

/// QRY-003/007/008: executable query-contract coverage.
#[test]
fn root_and_user_scopes_do_not_merge_colliding_sessions_or_correlations() {
    let (_directory, service, _) = seed();
    for uid in [1000, 2000] {
        let scope = QueryScope::from_peer(PeerCredentials::new(uid, uid, 1));
        let sessions = service
            .sessions(scope, None, QueryWindow::default(), page(0), &control())
            .unwrap();
        assert_eq!(sessions["total"], 1);
        assert_eq!(sessions["items"][0]["uid"], uid);
        assert_eq!(sessions["items"][0]["security_event_count"], 2);
        assert_eq!(
            sessions["items"][0]["security_by_category_result"]["code_scan"],
            json!({"failed":1,"succeeded":1})
        );
        let events = service
            .timeline(
                scope,
                "shared-session",
                "shared-run",
                QueryWindow::default(),
                page(1),
                true,
                &control(),
            )
            .unwrap();
        assert_eq!(events["total"], 2);
        assert_eq!(events["items"].as_array().unwrap().len(), 2);
        assert!(events["next_offset"].is_null());
        let security = events["items"]
            .as_array()
            .unwrap()
            .iter()
            .find(|item| item["kind"] == "security")
            .unwrap();
        assert_eq!(security["event"]["uid"], uid);
        assert_eq!(security["event"]["event_id"], format!("event-{uid}"));
        assert_eq!(security["match"]["reason"], "tool_call_id");
    }
    let root = QueryScope::from_peer(PeerCredentials::new(0, 0, 1));
    assert_eq!(root, QueryScope::All);
    let result = service
        .sessions(root, None, QueryWindow::default(), page(0), &control())
        .unwrap();
    assert_eq!(result["total"], 2);
    assert_eq!(result["next_offset"], 1);
    assert!(matches!(
        service.runs(
            root,
            "shared-session",
            QueryWindow::default(),
            page(0),
            &control()
        ),
        Err(QueryError::InvalidArgument)
    ));
    assert!(matches!(
        service.timeline(
            root,
            "shared-session",
            "shared-run",
            QueryWindow::default(),
            page(0),
            true,
            &control()
        ),
        Err(QueryError::InvalidArgument)
    ));
    assert_eq!(
        QueryScope::from_peer(PeerCredentials::new(1000, 1000, 1)),
        QueryScope::Own(1000)
    );
}

/// QRY-007: executable query-contract coverage.
#[test]
fn totals_and_half_open_time_windows_precede_pagination() {
    let (_directory, service, _) = seed();
    let scope = QueryScope::Own(1000);
    let result = service
        .timeline(
            scope,
            "shared-session",
            "shared-run",
            QueryWindow::default(),
            page(0),
            true,
            &control(),
        )
        .unwrap();
    assert_eq!(result["next_offset"], 1);
    let result = service
        .timeline(
            scope,
            "shared-session",
            "shared-run",
            QueryWindow::default(),
            page(i64::MAX),
            true,
            &control(),
        )
        .unwrap();
    assert_eq!(result["total"], 2);
    assert_eq!(result["items"], json!([]));
    let result = service
        .timeline(
            scope,
            "shared-session",
            "shared-run",
            QueryWindow {
                since: Some(1_893_456_001.0),
                until: Some(1_893_456_002.0),
                ..QueryWindow::default()
            },
            page(0),
            false,
            &control(),
        )
        .unwrap();
    assert_eq!(result["total"], 1);
    assert_eq!(result["items"][0]["hook"], "before_agent_run");
    let result = service
        .runs(
            scope,
            "shared-session",
            QueryWindow::default(),
            page(0),
            &control(),
        )
        .unwrap();
    assert_eq!(result["items"][0]["user_input_preview"], "hello");
    assert_eq!(result["items"][0]["security_event_count"], 2);
}

/// QRY-005: the owner column stays nullable for legacy rows but still rejects
/// out-of-range UIDs; every writer supplies a concrete owner.
#[test]
fn schema_allows_legacy_null_but_rejects_out_of_range_uids() {
    let (directory, _, _) = seed();
    let path = directory.path().join("obs.db");
    let conn = Connection::open(&path).unwrap();
    // A converged historical row keeps an unknown (NULL) owner.
    conn.execute("UPDATE observability_events SET uid=NULL WHERE id=1", [])
        .unwrap();
    // Out-of-range owners still violate the CHECK constraint.
    for uid in [
        rusqlite::types::Value::from(-1),
        rusqlite::types::Value::from(i64::from(u32::MAX) + 1),
    ] {
        assert!(
            conn.execute("UPDATE observability_events SET uid=?1 WHERE id=2", [uid])
                .is_err()
        );
    }
    drop(conn);
    let writer = ObservabilitySqliteWriter::new(&path).unwrap();
    writer.probe().unwrap();
    let conn = Connection::open(&path).unwrap();
    let owners = conn
        .prepare("SELECT uid FROM observability_events ORDER BY id")
        .unwrap()
        .query_map([], |r| r.get::<_, Option<u32>>(0))
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    assert_eq!(owners, [None, Some(1000), Some(2000), Some(2000)]);
}

/// QRY-010: executable query-contract coverage.
#[test]
fn missing_corrupt_unready_and_malformed_stores_are_not_empty_successes() {
    let directory = TempDir::new().unwrap();
    let path = directory.path().join("obs.db");
    let reader = SqliteObservabilityQueries::new(path.clone());
    assert!(matches!(
        reader.sessions(
            QueryScope::Own(1000),
            None,
            QueryWindow::default(),
            page(0),
            &control()
        ),
        Err(QueryError::Unavailable)
    ));
    assert!(!path.exists());
    std::fs::write(&path, b"not sqlite").unwrap();
    assert!(matches!(
        reader.sessions(
            QueryScope::All,
            None,
            QueryWindow::default(),
            page(0),
            &control()
        ),
        Err(QueryError::Internal)
    ));
    assert!(
        ObservabilitySqliteWriter::new(&path)
            .unwrap()
            .probe()
            .is_err()
    );
    assert_eq!(std::fs::read(&path).unwrap(), b"not sqlite");
    let path = directory.path().join("unready.db");
    let conn = Connection::open(&path).unwrap();
    let reader = SqliteObservabilityQueries::new(path.clone());
    assert!(matches!(
        reader.sessions(
            QueryScope::All,
            None,
            QueryWindow::default(),
            page(0),
            &control()
        ),
        Err(QueryError::Unavailable)
    ));
    assert_eq!(
        conn.pragma_query_value(None, "user_version", |r| r.get::<_, u32>(0))
            .unwrap(),
        0
    );
    ObservabilitySqliteWriter::new(&path)
        .unwrap()
        .write_or_raise(&record("s", "before_agent_run", 1), 1000)
        .unwrap();
    conn.execute(
        "UPDATE observability_events SET metrics_json='not json'",
        [],
    )
    .unwrap();
    assert!(matches!(
        reader.observations(
            QueryScope::Own(1000),
            "s",
            "shared-run",
            QueryWindow::default(),
            page(0),
            &control()
        ),
        Err(QueryError::Internal)
    ));
}

/// QRY-011: executable query-contract coverage.
#[test]
fn live_cancellation_interrupts_sql_instead_of_only_checking_ingress() {
    let (directory, _, reader) = seed();
    let conn = Connection::open(directory.path().join("obs.db")).unwrap();
    conn.execute_batch("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<200000) INSERT INTO observability_events(hook,observed_at,observed_at_epoch,session_id,run_id,metrics_json,metadata_json,uid) SELECT 'before_agent_run','2030-01-01T00:00:01Z',1893456001,printf('s-%d',x),'r','{}','{}',1000 FROM n").unwrap();
    let calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let count = calls.clone();
    let control = QueryControl::new(Instant::now() + Duration::from_secs(5), move || {
        count.fetch_add(1, Ordering::Relaxed) > 10
    });
    assert!(matches!(
        reader.sessions(
            QueryScope::All,
            None,
            QueryWindow::default(),
            page(0),
            &control
        ),
        Err(QueryError::DeadlineExceeded)
    ));
    assert!(calls.load(Ordering::Relaxed) > 10);
    let flag = Arc::new(AtomicBool::new(false));
    let signal = flag.clone();
    let control = QueryControl::new(Instant::now() + Duration::from_secs(5), move || {
        signal.load(Ordering::Acquire)
    });
    flag.store(true, Ordering::Release);
    assert!(matches!(control.check(), Err(QueryError::DeadlineExceeded)));
}

/// QRY-011: executable query-contract coverage.
#[test]
fn oversized_payloads_fail_without_partial_timeline_results() {
    let (directory, service, _) = seed();
    let conn = Connection::open(directory.path().join("obs.db")).unwrap();
    conn.execute(
        "UPDATE observability_events SET metrics_json=?1 WHERE uid=1000",
        [json!({"user_input":"x".repeat(4*1024*1024)}).to_string()],
    )
    .unwrap();
    assert!(matches!(
        service.timeline(
            QueryScope::Own(1000),
            "shared-session",
            "shared-run",
            QueryWindow::default(),
            page(0),
            true,
            &control()
        ),
        Err(QueryError::ResourceExhausted)
    ));
    // Another owner's large rows must not make this user's page fail.
    assert!(
        service
            .timeline(
                QueryScope::Own(2000),
                "shared-session",
                "shared-run",
                QueryWindow::default(),
                page(0),
                false,
                &control()
            )
            .is_ok()
    );
}

/// QRY-003/007: exact session filtering precedes grouping, totals and pagination.
#[test]
fn exact_session_filter_preserves_scope_totals_and_time_window() {
    let (directory, service, reader) = seed();
    let writer = ObservabilitySqliteWriter::new(&directory.path().join("obs.db")).unwrap();
    for index in 0..205 {
        writer
            .write_or_raise(
                &record(&format!("unrelated-{index}"), "before_agent_run", 3),
                1000,
            )
            .unwrap();
    }
    for (scope, total) in [
        (QueryScope::All, 2),
        (QueryScope::Own(1000), 1),
        (QueryScope::Own(3000), 0),
    ] {
        let result = service
            .sessions(
                scope,
                Some("shared-session"),
                QueryWindow::default(),
                page(0),
                &control(),
            )
            .unwrap();
        assert_eq!(result["total"], total);
        for row in result["items"].as_array().unwrap() {
            assert_eq!(
                row["session_id"],
                if scope == QueryScope::All {
                    format!("{}_shared-session", row["uid"])
                } else {
                    "shared-session".into()
                }
            );
        }
    }
    let second = reader
        .sessions(
            QueryScope::All,
            Some("shared-session"),
            QueryWindow::default(),
            page(1),
            &control(),
        )
        .unwrap();
    assert_eq!(second.total, 2);
    assert_eq!(second.items.len(), 1);
    assert_eq!(second.items[0].uid, Some(2000));
    for (session, window) in [
        ("missing", QueryWindow::default()),
        (
            "shared-session",
            QueryWindow {
                since: Some(1_893_456_003.0),
                until: None,
                ..QueryWindow::default()
            },
        ),
    ] {
        let result = reader
            .sessions(QueryScope::All, Some(session), window, page(0), &control())
            .unwrap();
        assert_eq!(result.total, 0);
        assert!(result.items.is_empty());
    }
}

/// QRY-004/005: a cached connection must still reject unsupported schema revisions.
#[test]
fn owned_write_rejects_future_revision_without_inserting() {
    let directory = TempDir::new().unwrap();
    let path = directory.path().join("obs.db");
    let writer = ObservabilitySqliteWriter::new(&path).unwrap();
    writer.probe().unwrap();
    let conn = Connection::open(&path).unwrap();
    conn.pragma_update(None, "user_version", 99).unwrap();
    assert!(
        writer
            .write_or_raise(&record("s", "before_agent_run", 1), 1000)
            .is_err()
    );
    assert_eq!(
        conn.query_row("SELECT COUNT(*) FROM observability_events", [], |r| r
            .get::<_, u64>(0))
            .unwrap(),
        0
    );
}

/// QRY-003: root resource labels disambiguate owners without accepting an identity parameter.
#[test]
fn root_qualified_sessions_preserve_owner_isolation() {
    let (_directory, service, _) = seed();
    for uid in [1000, 2000] {
        let id = format!("{uid}_shared-session");
        let selected = service
            .sessions(
                QueryScope::All,
                Some(&id),
                QueryWindow::default(),
                page(0),
                &control(),
            )
            .unwrap();
        assert_eq!(selected["total"], 1);
        assert_eq!(selected["items"][0]["session_id"], id);
        assert_eq!(selected["items"][0]["security_event_count"], 2);
        let runs = service
            .runs(
                QueryScope::All,
                &id,
                QueryWindow::default(),
                page(0),
                &control(),
            )
            .unwrap();
        assert_eq!(runs["uid"], uid);
        assert_eq!(runs["session_id"], id);
        let timeline = service
            .timeline(
                QueryScope::All,
                &id,
                "shared-run",
                QueryWindow::default(),
                page(1),
                true,
                &control(),
            )
            .unwrap();
        for item in timeline["items"].as_array().unwrap() {
            assert_eq!(item["uid"], uid);
            if item["kind"] == "security" {
                assert_eq!(item["event"]["uid"], uid);
            }
        }
        // A resource label cannot change the authenticated non-root scope.
        let other = service
            .runs(
                QueryScope::Own(3000),
                &id,
                QueryWindow::default(),
                page(0),
                &control(),
            )
            .unwrap();
        assert_eq!(other["total"], 0);
    }
}

/// QRY-003: ordinary IDs stay unchanged; literal/qualified name collisions fail closed.
#[test]
fn unique_sessions_keep_their_ids_and_ambiguous_qualified_names_fail() {
    let (directory, service, _) = seed();
    let writer = ObservabilitySqliteWriter::new(&directory.path().join("obs.db")).unwrap();
    let unique = "a6ee17df-a6b0-4ab2-a97f-0bfc879d2401";
    writer
        .write_or_raise(&record(unique, "before_agent_run", 3), 3000)
        .unwrap();
    let selected = service
        .sessions(
            QueryScope::All,
            Some(unique),
            QueryWindow::default(),
            page(0),
            &control(),
        )
        .unwrap();
    assert_eq!(selected["items"][0]["session_id"], unique);
    assert_eq!(
        service
            .runs(
                QueryScope::All,
                unique,
                QueryWindow::default(),
                page(0),
                &control()
            )
            .unwrap()["uid"],
        3000
    );
    // A literal ID may itself look like another row's qualified ID. Never guess.
    writer
        .write_or_raise(&record("1000_shared-session", "before_agent_run", 3), 3000)
        .unwrap();
    assert!(matches!(
        service.runs(
            QueryScope::All,
            "1000_shared-session",
            QueryWindow::default(),
            page(0),
            &control()
        ),
        Err(QueryError::InvalidArgument)
    ));
    assert!(matches!(
        service.sessions(
            QueryScope::All,
            Some("1000_shared-session"),
            QueryWindow::default(),
            page(0),
            &control()
        ),
        Err(QueryError::InvalidArgument)
    ));
}

#[test]
fn empty_session_and_run_ids_remain_queryable() {
    let directory = TempDir::new().unwrap();
    let obs_path = directory.path().join("obs.db");
    let sec_path = directory.path().join("sec.db");
    let writer = ObservabilitySqliteWriter::new(&obs_path).unwrap();
    let security = SqliteEventWriter::new(&sec_path).unwrap();
    security.probe().unwrap();
    security.prepare_query_indexes().unwrap();
    let make_record = |session: &str, run: &str, second: u32| {
        ObservabilityRecord::from_json_value(&json!({
            "hook": "before_agent_run",
            "observedAt": format!("2030-01-01T00:00:{second:02}Z"),
            "metadata": { "sessionId": session, "runId": run },
            "metrics": { "user_input": "hello" }
        }))
        .unwrap()
    };

    // Variant A: mixed non-empty and empty runId in one session.
    writer
        .write_or_raise(&make_record("mixed-session", "r1", 1), 1000)
        .unwrap();
    writer
        .write_or_raise(&make_record("mixed-session", "", 2), 1000)
        .unwrap();
    // Variant B: session with only empty runId.
    writer
        .write_or_raise(&make_record("only-empty-run", "", 3), 1000)
        .unwrap();
    // Variant C: empty sessionId with non-empty runId.
    writer
        .write_or_raise(&make_record("", "r1", 4), 1000)
        .unwrap();

    let service = ObservabilityQueryService::new(
        SqliteObservabilityQueries::new(obs_path),
        SqliteSecurityQueries::new(sec_path),
    );
    let scope = QueryScope::Own(1000);
    let full_page = QueryPage {
        limit: 10,
        offset: 0,
    };

    let all_sessions = service
        .sessions(scope, None, QueryWindow::default(), full_page, &control())
        .unwrap();
    assert_eq!(all_sessions["total"], 3);
    assert_eq!(all_sessions["items"][0]["session_id"], "");

    let mixed_runs = service
        .runs(
            scope,
            "mixed-session",
            QueryWindow::default(),
            full_page,
            &control(),
        )
        .unwrap();
    assert_eq!(mixed_runs["total"], 2);
    for run in ["r1", ""] {
        let timeline = service
            .timeline(
                scope,
                "mixed-session",
                run,
                QueryWindow::default(),
                full_page,
                false,
                &control(),
            )
            .unwrap();
        assert_eq!(timeline["total"], 1);
    }

    let only_empty_runs = service
        .runs(
            scope,
            "only-empty-run",
            QueryWindow::default(),
            full_page,
            &control(),
        )
        .unwrap();
    assert_eq!(only_empty_runs["total"], 1);
    assert_eq!(only_empty_runs["items"][0]["run_id"], "");
    let only_empty_timeline = service
        .timeline(
            scope,
            "only-empty-run",
            "",
            QueryWindow::default(),
            full_page,
            false,
            &control(),
        )
        .unwrap();
    assert_eq!(only_empty_timeline["total"], 1);

    let empty_session = service
        .sessions(
            scope,
            Some(""),
            QueryWindow::default(),
            full_page,
            &control(),
        )
        .unwrap();
    assert_eq!(empty_session["total"], 1);
    assert_eq!(empty_session["items"][0]["session_id"], "");
    let empty_session_runs = service
        .runs(scope, "", QueryWindow::default(), full_page, &control())
        .unwrap();
    assert_eq!(empty_session_runs["total"], 1);
    let empty_session_timeline = service
        .timeline(
            scope,
            "",
            "r1",
            QueryWindow::default(),
            full_page,
            false,
            &control(),
        )
        .unwrap();
    assert_eq!(empty_session_timeline["total"], 1);
}

/// QRY-008: V1 reads the first 1000 candidates without rejecting a larger match set.
#[test]
fn correlation_candidates_keep_v1_order_and_limit_without_failing_timeline() {
    use asc_daemon_core::query::SecurityQueries;

    let (directory, service, reader) = seed();
    let path = directory.path().join("sec.db");
    let conn = Connection::open(&path).unwrap();
    conn.execute_batch("WITH RECURSIVE n(x) AS (SELECT 0 UNION ALL SELECT x+1 FROM n WHERE x<999) INSERT INTO security_events(event_id,event_type,category,result,timestamp,timestamp_epoch,trace_id,pid,uid,session_id,run_id,tool_call_id,details) SELECT printf('candidate-%04d',x),'scan','code_scan','succeeded','2030-01-01T00:00:03Z',1893456003+x,'',1,1000,'shared-session','shared-run','shared-tool','{}' FROM n").unwrap();
    let record = reader
        .observations(
            QueryScope::Own(1000),
            "shared-session",
            "shared-run",
            QueryWindow::default(),
            page(1),
            &control(),
        )
        .unwrap()
        .items
        .remove(0);
    let security = SqliteSecurityQueries::new(path);
    let candidates = security
        .candidates(QueryScope::Own(1000), &record, &control())
        .unwrap();
    assert_eq!(candidates.len(), 1000);
    assert_eq!(candidates[0].event.event_id, "event-1000");
    assert_eq!(candidates.last().unwrap().event.event_id, "candidate-0998");
    let checks = std::sync::atomic::AtomicUsize::new(0);
    let cancelled = QueryControl::new(Instant::now() + Duration::from_secs(5), move || {
        checks.fetch_add(1, Ordering::Relaxed) > 10
    });
    assert!(matches!(
        security.candidates(QueryScope::Own(1000), &record, &cancelled),
        Err(QueryError::DeadlineExceeded)
    ));
    let timeline = service
        .timeline(
            QueryScope::Own(1000),
            "shared-session",
            "shared-run",
            QueryWindow::default(),
            page(1),
            true,
            &control(),
        )
        .unwrap();
    let items = timeline["items"].as_array().unwrap();
    assert_eq!(items.len(), 2);
    assert!(items.iter().any(|item| item["kind"] == "observability"));
    assert!(
        items
            .iter()
            .any(|item| item["event"]["event_id"] == "event-1000")
    );
}

/// QRY-008: bad candidates are skipped while other same-owner matches remain visible.
#[test]
fn malformed_candidates_do_not_hide_valid_correlations_or_observations() {
    let (directory, service, _) = seed();
    let conn = Connection::open(directory.path().join("sec.db")).unwrap();
    conn.execute("INSERT INTO security_events(event_id,event_type,category,result,timestamp,timestamp_epoch,trace_id,pid,uid,session_id,run_id,call_id,tool_call_id,details) SELECT 'valid-event',event_type,category,result,timestamp,timestamp_epoch,trace_id,pid,1000,session_id,run_id,call_id,tool_call_id,details FROM security_events WHERE event_id='event-2000'", []).unwrap();
    for (details, result, pid) in [
        ("not json", "succeeded", 1_i64),
        ("[]", "succeeded", 1),
        ("{}", "invalid", 1),
        ("{}", "succeeded", -1),
        ("{}", "succeeded", i64::from(u32::MAX) + 1),
    ] {
        conn.execute(
            "UPDATE security_events SET details=?1,result=?2,pid=?3 WHERE event_id='event-1000'",
            rusqlite::params![details, result, pid],
        )
        .unwrap();
        let timeline = service
            .timeline(
                QueryScope::Own(1000),
                "shared-session",
                "shared-run",
                QueryWindow::default(),
                page(1),
                true,
                &control(),
            )
            .unwrap();
        let items = timeline["items"].as_array().unwrap();
        assert_eq!(items.len(), 2);
        assert!(items.iter().any(|item| item["kind"] == "observability"));
        assert!(
            items
                .iter()
                .any(|item| item["event"]["event_id"] == "valid-event")
        );
        assert!(items.iter().all(|item| item["uid"] == 1000));
    }
}

/// A shared leap bucket is an ordering key, not a duration: the timeline and the
/// nearest-match reducer must use chronological instants, so an ordinary final
/// microsecond still precedes `:60`, and `:60.5` beats `:60` on a `.5`
/// observation instead of falling back to the event id.
#[test]
#[allow(clippy::too_many_lines)]
fn leap_bucket_order_and_correlation_use_chronological_instants() {
    let directory = TempDir::new().unwrap();
    let obs_path = directory.path().join("obs.db");
    let sec_path = directory.path().join("sec.db");

    let observations = ObservabilitySqliteWriter::new(&obs_path).unwrap();
    observations
        .write_or_raise(
            &ObservabilityRecord::from_json_value(&json!({
                "hook":"before_agent_run",
                "observedAt":"2016-12-31T23:59:60.500000Z",
                "metadata":{"sessionId":"leap-session","runId":"leap-run"},
                "metrics":{"user_input":"x"}
            }))
            .unwrap(),
            1000,
        )
        .unwrap();

    let security = SqliteEventWriter::new(&sec_path).unwrap();
    security.probe().unwrap();
    security.prepare_query_indexes().unwrap();
    let conn = Connection::open(&sec_path).unwrap();
    for (event_id, category, timestamp, stored_epoch) in [
        (
            "a-prompt-whole",
            "prompt_scan",
            "2016-12-31T23:59:60Z",
            1_483_228_800.0_f64,
        ),
        (
            "b-prompt-half",
            "prompt_scan",
            "2016-12-31T23:59:60.500000Z",
            1_483_228_800.5,
        ),
        (
            "c-pii-last",
            "pii_scan",
            "2016-12-31T23:59:59.999999Z",
            1_483_228_799.999_999,
        ),
    ] {
        conn.execute(
            "INSERT INTO security_events(event_id,event_type,category,result,timestamp,\
             timestamp_epoch,trace_id,pid,uid,session_id,run_id,tool_call_id,details) \
             VALUES (?1,'scan',?2,'succeeded',?3,?4,'',1,1000,'leap-session','leap-run',\
             'shared-tool','{}')",
            rusqlite::params![event_id, category, timestamp, stored_epoch],
        )
        .unwrap();
    }
    drop(conn);

    let service = ObservabilityQueryService::new(
        SqliteObservabilityQueries::new(obs_path),
        SqliteSecurityQueries::new(sec_path),
    );
    let timeline = service
        .timeline(
            QueryScope::Own(1000),
            "leap-session",
            "leap-run",
            QueryWindow::default(),
            QueryPage {
                limit: 10,
                offset: 0,
            },
            true,
            &control(),
        )
        .unwrap();
    let items = timeline["items"].as_array().unwrap();
    assert_eq!(
        items.len(),
        3,
        "two categories plus the observation: {timeline}"
    );
    assert_eq!(
        items[0]["timestamp"], "2016-12-31T23:59:59.999999Z",
        "the ordinary final microsecond precedes every leap instant"
    );
    assert!(
        items[1..]
            .iter()
            .all(|item| item["timestamp"] == "2016-12-31T23:59:60.500000Z"),
        "the coincident leap fraction ties with the observation, not the whole second"
    );

    let correlated = |category: &str| {
        items
            .iter()
            .find(|item| item["kind"] == "security" && item["event"]["category"] == category)
            .unwrap_or_else(|| panic!("missing {category} correlation in {timeline}"))
    };
    let prompt = correlated("prompt_scan");
    assert_eq!(
        prompt["event"]["event_id"], "b-prompt-half",
        "the coincident leap fraction must beat the whole second, not lose to id order"
    );
    assert_eq!(prompt["match"]["time_delta_seconds"], 0.0);

    let pii = correlated("pii_scan");
    assert_eq!(pii["event"]["event_id"], "c-pii-last");
    let delta = pii["match"]["time_delta_seconds"].as_f64().unwrap();
    assert!(
        (delta - (-0.500_001)).abs() < 1e-9,
        "the report must carry the real duration, got {delta}"
    );
}

/// Runs one timed (field+time) correlation scenario against a fresh store.
///
/// The observation is a `before_tool_call` record with a real run but a blank
/// tool call id, so retrieval takes the timed candidate-window branch instead
/// of exact id matching. Returns the selected security event id and its
/// reported duration.
fn timed_correlation(
    observed_at: &str,
    session: &str,
    event_at: &str,
    event_epoch: f64,
) -> Option<(String, f64)> {
    let directory = TempDir::new().unwrap();
    let obs_path = directory.path().join("obs.db");
    let sec_path = directory.path().join("sec.db");
    let observations = ObservabilitySqliteWriter::new(&obs_path).unwrap();
    observations
        .write_or_raise(
            &ObservabilityRecord::from_json_value(&json!({
                "hook":"before_tool_call",
                "observedAt":observed_at,
                "metadata":{"sessionId":session,"runId":"timed-run","toolCallId":""},
                "metrics":{"tool_name":"exec","parameters":{"command":"echo x"}}
            }))
            .unwrap(),
            1000,
        )
        .unwrap();
    let security = SqliteEventWriter::new(&sec_path).unwrap();
    security.probe().unwrap();
    security.prepare_query_indexes().unwrap();
    let conn = Connection::open(&sec_path).unwrap();
    conn.execute(
        "INSERT INTO security_events(event_id,event_type,category,result,timestamp,\
         timestamp_epoch,trace_id,pid,uid,session_id,run_id,tool_call_id,details) \
         VALUES ('candidate-inside','scan','code_scan','succeeded',?1,?2,'',1,1000,?3,\
         'timed-run',NULL,?4)",
        rusqlite::params![
            event_at,
            event_epoch,
            session,
            json!({"request":{"code":"echo x"},"result":{"verdict":"deny"}}).to_string()
        ],
    )
    .unwrap();
    drop(conn);

    let service = ObservabilityQueryService::new(
        SqliteObservabilityQueries::new(obs_path),
        SqliteSecurityQueries::new(sec_path),
    );
    let timeline = service
        .timeline(
            QueryScope::Own(1000),
            session,
            "timed-run",
            QueryWindow::default(),
            QueryPage {
                limit: 10,
                offset: 0,
            },
            true,
            &control(),
        )
        .unwrap();
    timeline["items"]
        .as_array()
        .unwrap()
        .iter()
        .find(|item| item["kind"] == "security")
        .map(|item| {
            (
                item["event"]["event_id"].as_str().unwrap().to_owned(),
                item["match"]["time_delta_seconds"].as_f64().unwrap(),
            )
        })
}

/// Timed candidate retrieval and the reducer must share one POSIX projection:
/// a leap-adjacent match 9.75 s away is reachable in both directions, the
/// declared 10 s boundary is inclusive, and just outside it is not.
#[test]
fn timed_correlation_reaches_across_the_leap_in_both_directions() {
    let leap_observation = "2016-12-31T23:59:60.500000Z";
    let (id, delta) = timed_correlation(
        leap_observation,
        "timed-forward",
        "2017-01-01T00:00:10.250000Z",
        1_483_228_810.25,
    )
    .expect("the +9.75 s candidate is inside the window");
    assert_eq!(id, "candidate-inside");
    assert!((delta - 9.75).abs() < 1e-9, "forward duration, got {delta}");

    let (_, delta) = timed_correlation(
        leap_observation,
        "timed-boundary",
        "2017-01-01T00:00:10.500000Z",
        1_483_228_810.5,
    )
    .expect("the declared 10 s boundary is inclusive");
    assert!(
        (delta - 10.0).abs() < 1e-9,
        "boundary duration, got {delta}"
    );

    assert!(
        timed_correlation(
            leap_observation,
            "timed-outside",
            "2017-01-01T00:00:10.500001Z",
            1_483_228_810.500_001,
        )
        .is_none(),
        "a candidate just outside 10 s must not correlate"
    );

    let (id, delta) = timed_correlation(
        "2017-01-01T00:00:10.250000Z",
        "timed-reverse",
        "2016-12-31T23:59:60.500000Z",
        1_483_228_799.999_999,
    )
    .expect("the -9.75 s leap candidate is inside the window");
    assert_eq!(id, "candidate-inside");
    assert!((delta + 9.75).abs() < 1e-9, "reverse duration, got {delta}");
}

/// Runs one timed correlation where a dense band of same-session rows sits
/// outside the exact window (10.5 s away) ahead of the valid candidate.
///
/// Every slack row carries `slack_details`; a 5 KB payload makes the band
/// exceed the 4 MiB budget on its own, so a query that filters after the cap
/// or the budget loses the valid row.
fn timed_correlation_past_slack(
    observed_at: &str,
    session: &str,
    slack_at: &str,
    slack_count: usize,
    slack_details: &str,
) -> Option<(String, f64)> {
    let epoch = |timestamp: &str| {
        asc_security_events::timestamp::utc_iso_to_epoch(timestamp, "timestamp").expect("epoch")
    };
    let slack_epoch = epoch(slack_at);
    let event_epoch = epoch(observed_at);
    let directory = TempDir::new().unwrap();
    let obs_path = directory.path().join("obs.db");
    let sec_path = directory.path().join("sec.db");
    let observations = ObservabilitySqliteWriter::new(&obs_path).unwrap();
    observations
        .write_or_raise(
            &ObservabilityRecord::from_json_value(&json!({
                "hook":"before_tool_call",
                "observedAt":observed_at,
                "metadata":{"sessionId":session,"runId":"timed-run","toolCallId":""},
                "metrics":{"tool_name":"exec","parameters":{"command":"echo x"}}
            }))
            .unwrap(),
            1000,
        )
        .unwrap();
    let security = SqliteEventWriter::new(&sec_path).unwrap();
    security.probe().unwrap();
    security.prepare_query_indexes().unwrap();
    let conn = Connection::open(&sec_path).unwrap();
    {
        let mut insert = conn
            .prepare(
                "INSERT INTO security_events(event_id,event_type,category,result,timestamp,\
                 timestamp_epoch,trace_id,pid,uid,session_id,run_id,tool_call_id,details) \
                 VALUES (?1,'scan','code_scan','succeeded',?2,?3,'',1,1000,?4,'timed-run',\
                 NULL,?5)",
            )
            .unwrap();
        for index in 0..slack_count {
            insert
                .execute(rusqlite::params![
                    format!("slack-{index:04}"),
                    slack_at,
                    slack_epoch,
                    session,
                    slack_details,
                ])
                .unwrap();
        }
    }
    conn.execute(
        "INSERT INTO security_events(event_id,event_type,category,result,timestamp,\
         timestamp_epoch,trace_id,pid,uid,session_id,run_id,tool_call_id,details) \
         VALUES ('candidate-inside','scan','code_scan','succeeded',?1,?2,'',1,1000,?3,\
         'timed-run',NULL,?4)",
        rusqlite::params![
            observed_at,
            event_epoch,
            session,
            json!({"request":{"code":"echo x"},"result":{"verdict":"deny"}}).to_string()
        ],
    )
    .unwrap();
    drop(conn);

    let service = ObservabilityQueryService::new(
        SqliteObservabilityQueries::new(obs_path),
        SqliteSecurityQueries::new(sec_path),
    );
    let timeline = service
        .timeline(
            QueryScope::Own(1000),
            session,
            "timed-run",
            QueryWindow::default(),
            QueryPage {
                limit: 10,
                offset: 0,
            },
            true,
            &control(),
        )
        .unwrap();
    timeline["items"]
        .as_array()
        .unwrap()
        .iter()
        .find(|item| item["kind"] == "security")
        .map(|item| {
            (
                item["event"]["event_id"].as_str().unwrap().to_owned(),
                item["match"]["time_delta_seconds"].as_f64().unwrap(),
            )
        })
}

/// A dense out-of-window band must be discarded before the candidate cap and
/// the 4 MiB payload budget, so the timed match is still correlated. The band
/// rows carry 5 KB each, exceeding the budget on their own.
#[test]
fn a_dense_out_of_window_band_does_not_hide_a_timed_match() {
    let slack = json!({"padding": "x".repeat(5000)}).to_string();
    let (id, delta) = timed_correlation_past_slack(
        "2030-01-01T00:00:00Z",
        "dense-service",
        "2029-12-31T23:59:49.500000Z",
        1000,
        &slack,
    )
    .expect("the in-window candidate must survive the dense slack band");
    assert_eq!(id, "candidate-inside");
    assert!((delta).abs() < 1e-9, "coincident duration, got {delta}");
}

/// The same crowding hazard across a leap second: the band is 10.5 s before a
/// leap observation and the valid row is a coincident leap instant.
#[test]
fn a_dense_band_beside_a_leap_does_not_hide_a_timed_match() {
    let (id, delta) = timed_correlation_past_slack(
        "2016-12-31T23:59:60.500000Z",
        "dense-leap-service",
        "2016-12-31T23:59:50.000000Z",
        1000,
        "{}",
    )
    .expect("the leap candidate must survive the dense slack band");
    assert_eq!(id, "candidate-inside");
    assert!(
        (delta).abs() < 1e-9,
        "coincident leap duration, got {delta}"
    );
}

/// QRY-008/011: optional correlation storage faults preserve the observation page.
#[test]
fn candidate_storage_failures_do_not_fail_the_observation_page() {
    for fault in [
        "missing",
        "corrupt",
        "future",
        "oversized",
        "oversized-page",
    ] {
        let (directory, service, _) = seed();
        let path = directory.path().join("sec.db");
        match fault {
            "missing" => std::fs::rename(&path, path.with_extension("backup")).unwrap(),
            "corrupt" => std::fs::write(&path, b"not sqlite").unwrap(),
            "future" => Connection::open(&path)
                .unwrap()
                .pragma_update(None, "user_version", 99)
                .unwrap(),
            "oversized" => {
                Connection::open(&path)
                    .unwrap()
                    .execute(
                        "UPDATE security_events SET details=?1 WHERE event_id='event-1000'",
                        [json!({"large":"x".repeat(4*1024*1024)}).to_string()],
                    )
                    .unwrap();
            }
            _ => {
                let conn = Connection::open(&path).unwrap();
                conn.execute(
                    "UPDATE security_events SET details=?1 WHERE event_id='event-1000'",
                    [json!({"large":"x".repeat(2*1024*1024)}).to_string()],
                )
                .unwrap();
                conn.execute("INSERT INTO security_events(event_id,event_type,category,result,timestamp,timestamp_epoch,trace_id,pid,uid,session_id,run_id,tool_call_id,details) SELECT 'another-large-event',event_type,category,result,timestamp,timestamp_epoch,trace_id,pid,uid,session_id,run_id,tool_call_id,details FROM security_events WHERE event_id='event-1000'", []).unwrap();
            }
        }
        let timeline = service
            .timeline(
                QueryScope::Own(1000),
                "shared-session",
                "shared-run",
                QueryWindow::default(),
                page(1),
                true,
                &control(),
            )
            .unwrap();
        let items = timeline["items"].as_array().unwrap();
        assert_eq!(items.len(), 1, "{fault}");
        assert_eq!(items[0]["kind"], "observability", "{fault}");
        assert_eq!(items[0]["uid"], 1000);
    }
}

/// QRY-003/011: best-effort correlation never hides authorization or cancellation errors.
#[test]
fn candidate_fault_tolerance_preserves_scope_and_deadline_errors() {
    use asc_daemon_core::query::SecurityQueries;

    let (directory, _, reader) = seed();
    let record = reader
        .observations(
            QueryScope::Own(1000),
            "shared-session",
            "shared-run",
            QueryWindow::default(),
            page(1),
            &control(),
        )
        .unwrap()
        .items
        .remove(0);
    let security = SqliteSecurityQueries::new(directory.path().join("absent.db"));
    assert!(matches!(
        security.candidates(QueryScope::Own(2000), &record, &control()),
        Err(QueryError::PermissionDenied)
    ));
    let cancelled = QueryControl::new(Instant::now() + Duration::from_secs(5), || true);
    assert!(matches!(
        security.candidates(QueryScope::Own(1000), &record, &cancelled),
        Err(QueryError::DeadlineExceeded)
    ));
}

/// Builds a genuine revision-1 store: the pre-ownership schema with no `uid`
/// column, exactly as a v1 daemon left it, so convergence must add the column.
fn legacy_v1_database(path: &Path, records: &[ObservabilityRecord]) {
    let conn = Connection::open(path).unwrap();
    conn.execute_batch(
        "CREATE TABLE observability_events (
            id INTEGER NOT NULL PRIMARY KEY,
            hook TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            observed_at_epoch FLOAT NOT NULL,
            session_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            metrics_json TEXT NOT NULL,
            metadata_json TEXT NOT NULL,
            call_id TEXT,
            tool_call_id TEXT
        );
        CREATE INDEX idx_observability_observed_at_epoch ON observability_events(observed_at_epoch);
        CREATE INDEX idx_observability_hook_observed_at_epoch ON observability_events(hook, observed_at_epoch);
        CREATE INDEX idx_observability_session_observed_at_epoch ON observability_events(session_id, observed_at_epoch);
        CREATE INDEX idx_observability_session_run_observed_at_epoch ON observability_events(session_id, run_id, observed_at_epoch);
        PRAGMA user_version=1;",
    )
    .unwrap();
    for record in records {
        let metadata = record.metadata();
        conn.execute(
            "INSERT INTO observability_events (hook, observed_at, observed_at_epoch, session_id, \
             run_id, metrics_json, metadata_json, call_id, tool_call_id) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            rusqlite::params![
                record.hook().as_str(),
                record.observed_at_iso(),
                record.observed_at_epoch(),
                metadata.session_id,
                metadata.run_id,
                record.metrics().to_json_string().unwrap(),
                metadata.to_json_string().unwrap(),
                metadata.call_id,
                metadata.tool_call_id,
            ],
        )
        .unwrap();
    }
}

/// QRY-005: a fresh daemon store is revision 2 and carries the owner column.
#[test]
fn initial_schema_is_revision_two_with_uid() {
    let (directory, _, _) = seed();
    let path = directory.path().join("obs.db");
    let writer = ObservabilitySqliteWriter::new(&path).unwrap();
    writer.probe().unwrap();
    writer.probe().unwrap();
    let conn = Connection::open(path).unwrap();
    assert_eq!(
        conn.pragma_query_value(None, "user_version", |r| r.get::<_, u32>(0))
            .unwrap(),
        2
    );
    assert_eq!(
        conn.query_row(
            "SELECT count(*) FROM pragma_table_info('observability_events') WHERE name='uid'",
            [],
            |r| r.get::<_, u32>(0)
        )
        .unwrap(),
        1
    );
    assert_eq!(
        conn.query_row(
            "SELECT count(*) FROM observability_events WHERE uid IN (1000,2000)",
            [],
            |r| r.get::<_, u32>(0)
        )
        .unwrap(),
        4
    );
}

/// QRY-005: rows forced to a NULL owner stay visible only to root and never merge.
#[test]
fn unknown_rows_stay_isolated_after_reopen() {
    let directory = TempDir::new().unwrap();
    let path = directory.path().join("obs.db");
    let writer = ObservabilitySqliteWriter::new(&path).unwrap();
    writer.probe().unwrap();
    for (session, time) in [("unknown", 1), ("known", 2), ("other-unknown", 3)] {
        writer
            .write_or_raise(&record(session, "before_agent_run", time), 1000)
            .unwrap();
    }
    let conn = Connection::open(&path).unwrap();
    conn.execute(
        "UPDATE observability_events SET uid=NULL WHERE session_id != 'known'",
        [],
    )
    .unwrap();
    drop(conn);
    drop(writer);
    ObservabilitySqliteWriter::new(&path)
        .unwrap()
        .probe()
        .unwrap();
    let reader = SqliteObservabilityQueries::new(path.clone());
    let result = reader
        .sessions(
            QueryScope::Unknown,
            None,
            QueryWindow::default(),
            QueryPage {
                limit: 100,
                offset: 0,
            },
            &control(),
        )
        .unwrap();
    assert_eq!(result.total, 2);
    assert!(result.items.iter().all(|row| row.uid.is_none()));
    assert_eq!(
        reader
            .sessions(
                QueryScope::Own(1000),
                None,
                QueryWindow::default(),
                page(0),
                &control()
            )
            .unwrap()
            .total,
        1
    );
    let service = ObservabilityQueryService::new(
        reader,
        SqliteSecurityQueries::new(directory.path().join("absent-security.db")),
    );
    let result = service
        .timeline(
            QueryScope::Unknown,
            "unknown",
            "shared-run",
            QueryWindow::default(),
            page(0),
            true,
            &control(),
        )
        .unwrap();
    assert_eq!(result["items"].as_array().unwrap().len(), 1);
    assert!(result["items"][0]["uid"].is_null());
    let conn = Connection::open(&path).unwrap();
    assert_eq!(
        conn.pragma_query_value(None, "user_version", |r| r.get::<_, u32>(0))
            .unwrap(),
        2
    );
    assert_eq!(
        conn.query_row(
            "SELECT count(*) FROM observability_events WHERE uid IS NULL",
            [],
            |r| r.get::<_, u32>(0)
        )
        .unwrap(),
        2
    );
}

/// QRY-005: a revision-1 store converges to revision 2, keeping historical rows
/// ownerless while admitting new owned writes.
#[test]
fn legacy_schema_upgrade_preserves_unknown_rows_and_admits_owned_writes() {
    let (directory, _, _) = seed();
    let path = directory.path().join("legacy.db");
    legacy_v1_database(&path, &[record("shared-session", "before_tool_call", 1)]);
    let conn = Connection::open(&path).unwrap();
    let original: String = conn
        .query_row("SELECT metrics_json FROM observability_events", [], |r| {
            r.get(0)
        })
        .unwrap();
    let reader = SqliteObservabilityQueries::new(path.clone());
    assert!(matches!(
        reader.sessions(
            QueryScope::All,
            None,
            QueryWindow::default(),
            page(0),
            &control()
        ),
        Err(QueryError::Unavailable)
    ));
    assert_eq!(
        conn.pragma_query_value(None, "user_version", |r| r.get::<_, u32>(0))
            .unwrap(),
        1
    );
    let writer = ObservabilitySqliteWriter::new(&path).unwrap();
    writer.probe().unwrap();
    writer.probe().unwrap();
    assert_eq!(
        conn.pragma_query_value(None, "user_version", |r| r.get::<_, u32>(0))
            .unwrap(),
        2
    );
    assert_eq!(
        conn.query_row(
            "SELECT uid,metrics_json FROM observability_events WHERE id=1",
            [],
            |r| Ok((r.get::<_, Option<u32>>(0)?, r.get::<_, String>(1)?))
        )
        .unwrap(),
        (None, original)
    );
    assert_eq!(conn.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name IN ('idx_observability_owner_time','idx_observability_owner_session_run_time')", [], |r| r.get::<_, u32>(0)).unwrap(), 2);
    writer
        .write_or_raise(&record("shared-session", "before_tool_call", 2), 1000)
        .unwrap();
    drop(writer);
    ObservabilitySqliteWriter::new(&path)
        .unwrap()
        .probe()
        .unwrap();
    let service = ObservabilityQueryService::new(
        reader,
        SqliteSecurityQueries::new(directory.path().join("sec.db")),
    );
    let own = service
        .sessions(
            QueryScope::Own(1000),
            None,
            QueryWindow::default(),
            page(0),
            &control(),
        )
        .unwrap();
    assert_eq!(own["total"], 1);
    assert_eq!(own["items"][0]["observability_event_count"], 1);
    let historical = service
        .timeline(
            QueryScope::All,
            "unknown_shared-session",
            "shared-run",
            QueryWindow::default(),
            page(0),
            true,
            &control(),
        )
        .unwrap();
    assert_eq!(historical["items"].as_array().unwrap().len(), 1);
    assert!(historical["items"][0]["uid"].is_null());
    assert_eq!(historical["items"][0]["kind"], "observability");
    assert_eq!(
        conn.query_row("SELECT COUNT(*) FROM observability_events", [], |r| r
            .get::<_, u32>(0))
            .unwrap(),
        2
    );
}

/// QRY-005: revision-1 databases that already carry UIDs must retain them unchanged.
#[test]
fn upgrading_owned_revision_one_preserves_existing_owners() {
    let (directory, _, _) = seed();
    let path = directory.path().join("obs.db");
    let conn = Connection::open(&path).unwrap();
    conn.execute_batch("UPDATE observability_events SET uid=0 WHERE id=1; UPDATE observability_events SET uid=NULL WHERE id=2; PRAGMA user_version=1").unwrap();
    let owners = || {
        conn.prepare("SELECT uid FROM observability_events ORDER BY id")
            .unwrap()
            .query_map([], |row| row.get::<_, Option<u32>>(0))
            .unwrap()
            .collect::<Result<Vec<_>, _>>()
            .unwrap()
    };
    let original = owners();
    let writer = ObservabilitySqliteWriter::new(&path).unwrap();
    writer.probe().unwrap();
    writer.probe().unwrap();
    assert_eq!(owners(), original);
    assert_eq!(
        conn.pragma_query_value(None, "user_version", |r| r.get::<_, u32>(0))
            .unwrap(),
        2
    );
}

/// QRY-005: failed index creation rolls back the column and version, then allows retry.
#[test]
fn legacy_schema_upgrade_failure_rolls_back_and_can_be_retried() {
    let directory = TempDir::new().unwrap();
    let path = directory.path().join("obs.db");
    legacy_v1_database(&path, &[record("s", "before_agent_run", 1)]);
    let conn = Connection::open(&path).unwrap();
    conn.execute_batch("CREATE TABLE idx_observability_owner_time (id INTEGER)")
        .unwrap();
    let writer = ObservabilitySqliteWriter::new(&path).unwrap();
    assert!(writer.probe().is_err());
    assert_eq!(
        conn.pragma_query_value(None, "user_version", |r| r.get::<_, u32>(0))
            .unwrap(),
        1
    );
    assert_eq!(
        conn.query_row(
            "SELECT COUNT(*) FROM pragma_table_info('observability_events') WHERE name='uid'",
            [],
            |r| r.get::<_, u32>(0)
        )
        .unwrap(),
        0
    );
    assert_eq!(
        conn.query_row("SELECT COUNT(*) FROM observability_events", [], |r| r
            .get::<_, u32>(0))
            .unwrap(),
        1
    );
    conn.execute_batch("DROP TABLE idx_observability_owner_time")
        .unwrap();
    writer.probe().unwrap();
    writer
        .write_or_raise(&record("s", "before_agent_run", 2), 1000)
        .unwrap();
    assert_eq!(
        conn.pragma_query_value(None, "user_version", |r| r.get::<_, u32>(0))
            .unwrap(),
        2
    );
    assert_eq!(
        conn.query_row(
            "SELECT COUNT(*) FROM observability_events WHERE uid IS NULL",
            [],
            |r| r.get::<_, u32>(0)
        )
        .unwrap(),
        1
    );
    assert_eq!(
        conn.query_row(
            "SELECT COUNT(*) FROM observability_events WHERE uid=1000",
            [],
            |r| r.get::<_, u32>(0)
        )
        .unwrap(),
        1
    );
}
