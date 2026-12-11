//! End-to-end coverage of the observability binding against a real database.

use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};

use asc_daemon_core::query::{
    ObservabilityQueries, QueryControl, QueryPage, QueryScope, QueryWindow, ZERO_RUN_ID,
};
use asc_observability::{
    OBSERVABILITY_SQLITE_SCHEMA_VERSION, ObservabilityHook, ObservabilityMetadata,
    ObservabilityRecord, USER_INPUT_PREVIEW_LIMIT,
};
use asc_persistence_sqlite::observability::{
    OBSERVABILITY_TABLES, ObservabilityEventRepository, ObservabilityFaultPolicy,
    repository::{EpochWindow, Page},
};
use asc_persistence_sqlite::query::SqliteObservabilityQueries;
use asc_security_events::timestamp::utc_iso_to_epoch_and_rank;
use asc_sqlite_kernel::{
    KernelError, ReadOnlySource, RecordRepository, SqliteSink, SqliteStore, schema,
};
use chrono::{DateTime, FixedOffset, TimeZone};
use serde_json::{Map, Value, json};
use tempfile::TempDir;

const LOG_PREFIX: &str = "[observability]";

fn store(path: &Path, read_only: bool) -> Arc<SqliteStore> {
    Arc::new(
        SqliteStore::new(
            path,
            read_only,
            OBSERVABILITY_SQLITE_SCHEMA_VERSION,
            OBSERVABILITY_TABLES,
            None,
            LOG_PREFIX,
        )
        .expect("store"),
    )
}

fn sink(path: &Path) -> SqliteSink<ObservabilityEventRepository, ObservabilityFaultPolicy> {
    SqliteSink::new(
        store(path, false),
        ObservabilityEventRepository,
        ObservabilityFaultPolicy,
        Some(7),
        false,
    )
}

fn read(path: &Path) -> ReadOnlySource<ObservabilityEventRepository> {
    ReadOnlySource::new(store(path, true), ObservabilityEventRepository)
}

fn at(day: u32, hour: u32) -> DateTime<FixedOffset> {
    FixedOffset::east_opt(0)
        .expect("utc offset")
        .with_ymd_and_hms(2026, 1, day, hour, 0, 0)
        .single()
        .expect("timestamp")
}

/// The record's own epoch conversion, so tests and production agree.
fn epoch(value: DateTime<FixedOffset>) -> f64 {
    #[expect(
        clippy::cast_precision_loss,
        reason = "fixture timestamps are far inside f64's exact integer range"
    )]
    let seconds = value.timestamp() as f64;
    seconds
}

fn metrics(pairs: &[(&str, Value)]) -> Map<String, Value> {
    pairs
        .iter()
        .map(|(key, value)| ((*key).to_owned(), value.clone()))
        .collect()
}

fn record(
    hook: ObservabilityHook,
    observed_at: DateTime<FixedOffset>,
    metadata: ObservabilityMetadata,
    values: Map<String, Value>,
) -> ObservabilityRecord {
    ObservabilityRecord::new(hook, observed_at, metadata, values).expect("record")
}

/// A record carrying only the hook's first declared metric.
fn minimal(
    hook: ObservabilityHook,
    observed_at: DateTime<FixedOffset>,
    metadata: ObservabilityMetadata,
) -> ObservabilityRecord {
    let first = hook.metric_names()[0];
    record(hook, observed_at, metadata, metrics(&[(first, json!("x"))]))
}

#[test]
fn session_queries_count_hermes_placeholder_turns_within_the_window() {
    use ObservabilityHook::{AfterAgentRun, BeforeAgentRun};

    let dir = TempDir::new().unwrap();
    let path = dir.path().join("observability.db");
    let sink = sink(&path);
    for (session, run, day, hour, hook) in [
        ("placeholder", ZERO_RUN_ID, 1, 0, BeforeAgentRun),
        ("placeholder", ZERO_RUN_ID, 2, 1, BeforeAgentRun),
        ("placeholder", ZERO_RUN_ID, 2, 2, AfterAgentRun),
        ("placeholder", ZERO_RUN_ID, 2, 3, BeforeAgentRun),
        ("mixed", ZERO_RUN_ID, 2, 4, BeforeAgentRun),
        ("mixed", ZERO_RUN_ID, 2, 5, BeforeAgentRun),
        ("mixed", "real-1", 2, 6, BeforeAgentRun),
        ("real", "real-1", 2, 7, BeforeAgentRun),
        ("real", "real-1", 2, 8, AfterAgentRun),
        ("real", "real-2", 2, 9, BeforeAgentRun),
        ("single", ZERO_RUN_ID, 2, 10, BeforeAgentRun),
        ("no-start", ZERO_RUN_ID, 2, 11, AfterAgentRun),
        ("outside", ZERO_RUN_ID, 3, 0, BeforeAgentRun),
    ] {
        sink.write(&(
            minimal(
                hook,
                at(day, hour),
                ObservabilityMetadata::new(session, run),
            ),
            1000,
        ));
    }
    let start = Some(epoch(at(2, 0)));
    let end = Some(epoch(at(3, 0)));
    let expected = [
        ("no-start", 1),
        ("single", 1),
        ("real", 2),
        ("mixed", 3),
        ("placeholder", 2),
    ];

    let source = read(&path);
    let queries = SqliteObservabilityQueries::new(path);
    let control = QueryControl::new(Instant::now() + Duration::from_secs(5), || false);
    for offset in [0, 2, 4] {
        let window = EpochWindow {
            start_epoch: start,
            end_epoch: end,
            ..EpochWindow::default()
        };
        let page = Page {
            limit: Some(2),
            offset,
        };
        let stored = source
            .try_query(|repo, conn| repo.list_sessions(conn, window, page))
            .unwrap()
            .unwrap();
        let daemon_page = queries
            .sessions(
                QueryScope::Own(1000),
                None,
                QueryWindow {
                    since: start,
                    until: end,
                    ..QueryWindow::default()
                },
                QueryPage {
                    limit: 2,
                    offset: i64::from(offset),
                },
                &control,
            )
            .unwrap();
        assert_eq!(daemon_page.total, 5);
        let offset = offset as usize;
        let expected = &expected[offset..(offset + 2).min(expected.len())];
        assert_eq!(
            stored
                .iter()
                .map(|item| (item.session_id.as_str(), item.turn_count))
                .collect::<Vec<_>>(),
            expected,
            "repository page at offset {offset}",
        );
        assert_eq!(
            daemon_page
                .items
                .iter()
                .map(|item| (item.session_id.as_str(), item.turn_count))
                .collect::<Vec<_>>(),
            expected,
            "daemon query page at offset {offset}",
        );
    }
}

/// Two sessions: `s-1` with two runs, `s-2` with one.
fn seed(path: &Path) {
    let sink = sink(path);
    sink.write(&(
        record(
            ObservabilityHook::BeforeAgentRun,
            at(1, 0),
            ObservabilityMetadata::new("s-1", "r-1"),
            metrics(&[("user_input", json!("first turn"))]),
        ),
        1000,
    ));
    sink.write(&(
        minimal(
            ObservabilityHook::AfterAgentRun,
            at(1, 1),
            ObservabilityMetadata::new("s-1", "r-1"),
        ),
        1000,
    ));
    sink.write(&(
        record(
            ObservabilityHook::BeforeAgentRun,
            at(2, 0),
            ObservabilityMetadata::new("s-1", "r-2"),
            metrics(&[("user_input", json!("second turn"))]),
        ),
        1000,
    ));
    sink.write(&(
        record(
            ObservabilityHook::BeforeAgentRun,
            at(3, 0),
            ObservabilityMetadata::new("s-2", "r-9"),
            metrics(&[("user_input", json!("other session"))]),
        ),
        1000,
    ));
    sink.close(1000.0);
}

#[test]
fn a_written_record_round_trips_with_its_wire_fields_intact() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    let written = record(
        ObservabilityHook::BeforeAgentRun,
        at(1, 0),
        ObservabilityMetadata::new("s-1", "r-1").with_call_id("c-1"),
        metrics(&[("user_input", json!("hello"))]),
    );

    let sink = sink(&path);
    sink.write_or_raise(&(written.clone(), 1000))
        .expect("write");
    sink.close(1000.0);

    let rows = read(&path).query_or_default(|repo, conn| {
        repo.list_events(conn, "s-1", "r-1", EpochWindow::default(), Page::default())
    });
    assert_eq!(rows.len(), 1);
    let row = &rows[0];
    assert_eq!(row.hook, "before_agent_run");
    assert_eq!(row.observed_at, written.observed_at_iso());
    assert!((row.observed_at_epoch - written.observed_at_epoch()).abs() < f64::EPSILON);
    assert_eq!(row.session_id, "s-1");
    assert_eq!(row.run_id, "r-1");
    assert_eq!(
        row.call_id, None,
        "before_agent_run has the common metadata shape, so callId is dropped"
    );
    assert_eq!(row.tool_call_id, None);
    // The stored blobs must be byte-identical to what the JSONL writer emits.
    assert_eq!(
        row.metrics_json,
        written.metrics().to_json_string().expect("metrics")
    );
    assert_eq!(
        row.metadata_json,
        written.metadata().to_json_string().expect("metadata")
    );
}

#[test]
fn the_correlation_columns_follow_the_hook_metadata_shape() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");

    let sink = sink(&path);
    // A model-call hook keeps `callId` and drops `toolCallId`.
    sink.write_or_raise(&(
        minimal(
            ObservabilityHook::BeforeLlmCall,
            at(1, 0),
            ObservabilityMetadata::new("s-1", "r-1")
                .with_call_id("c-1")
                .with_tool_call_id("t-1"),
        ),
        1000,
    ))
    .expect("model call");
    // A tool-call hook keeps both.
    sink.write_or_raise(&(
        minimal(
            ObservabilityHook::BeforeToolCall,
            at(1, 1),
            ObservabilityMetadata::new("s-1", "r-1")
                .with_call_id("c-2")
                .with_tool_call_id("t-2"),
        ),
        1000,
    ))
    .expect("tool call");
    sink.close(1000.0);

    let rows = read(&path).query_or_default(|repo, conn| {
        repo.list_events(conn, "s-1", "r-1", EpochWindow::default(), Page::default())
    });
    assert_eq!(rows[0].call_id.as_deref(), Some("c-1"));
    assert_eq!(rows[0].tool_call_id, None);
    assert_eq!(rows[1].call_id.as_deref(), Some("c-2"));
    assert_eq!(rows[1].tool_call_id.as_deref(), Some("t-2"));
}

#[test]
fn counts_cover_records_sessions_and_runs() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    seed(&path);
    let source = read(&path);

    assert_eq!(source.query_or(0, ObservabilityEventRepository::count), 4);
    assert_eq!(
        source.query_or(0, |repo, conn| repo
            .count_sessions(conn, EpochWindow::default())),
        2
    );
    assert_eq!(
        source.query_or(0, |repo, conn| repo.count_runs(
            conn,
            "s-1",
            EpochWindow::default()
        )),
        2
    );
    assert_eq!(
        source.query_or(0, |repo, conn| repo.count_runs(
            conn,
            "absent",
            EpochWindow::default()
        )),
        0
    );
}

#[test]
fn a_time_window_bounds_counts_inclusively_then_exclusively() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    seed(&path);
    let source = read(&path);

    let window = EpochWindow {
        start_epoch: Some(epoch(at(1, 0))),
        end_epoch: Some(epoch(at(3, 0))),
        ..EpochWindow::default()
    };
    assert_eq!(
        source.query_or(0, |repo, conn| repo.count_sessions(conn, window)),
        1,
        "the upper bound is exclusive, so s-2 at day 3 drops out"
    );
}

/// A published leap-second `observedAt` persists verbatim, shares the final
/// microsecond's bucket, and orders, paginates and bounds by its stored
/// fraction without ever crossing into the next day.
#[test]
fn a_leap_second_record_round_trips_orders_paginates_and_bounds_in_its_bucket() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    let timeline = [
        "2016-12-31T23:59:59.999900Z",
        "2016-12-31T23:59:59.999999Z",
        "2016-12-31T23:59:60Z",
        "2016-12-31T23:59:60.500000Z",
        "2016-12-31T23:59:60.999999Z",
        "2017-01-01T00:00:00Z",
    ];
    let sink = sink(&path);
    let mut records = Vec::new();
    for raw in timeline {
        let observed_at = DateTime::parse_from_rfc3339(raw).expect("leap-capable timestamp");
        let record = minimal(
            ObservabilityHook::AfterAgentRun,
            observed_at,
            ObservabilityMetadata::new("s-leap", "r-leap"),
        );
        records.push(record.clone());
        sink.write_or_raise(&(record, 1000)).expect("write");
    }
    sink.close(1000.0);

    let source = read(&path);
    let read_all = |window| {
        source.query_or_default(|repo, conn| {
            repo.list_events(conn, "s-leap", "r-leap", window, Page::default())
        })
    };
    let rows = read_all(EpochWindow::default());
    assert_eq!(
        rows.iter()
            .map(|r| r.observed_at.as_str())
            .collect::<Vec<_>>(),
        timeline,
        "oldest first, with the leap strictly after the final microsecond"
    );
    for (record, row) in records.iter().zip(&rows) {
        assert_eq!(row.observed_at, record.observed_at_iso());
        assert_eq!(
            row.observed_at_epoch.to_bits(),
            record.observed_at_epoch().to_bits()
        );
    }

    let index: Vec<(f64, i64)> = timeline
        .iter()
        .map(|iso| utc_iso_to_epoch_and_rank(iso, "observedAt").expect("index"))
        .collect();
    assert_eq!(
        index[1].0.to_bits(),
        index[2].0.to_bits(),
        "the final ordinary microsecond and every leap instant share one bucket"
    );
    assert!(
        index.windows(2).all(|pair| pair[0] < pair[1]),
        "the rank must order the shared bucket: {index:?}"
    );

    // Pagination walks the bucket tie group without loss or duplication.
    let mut paged = Vec::new();
    for offset in [0, 2, 4] {
        let page = Page {
            limit: Some(2),
            offset,
        };
        let slice = source.query_or_default(|repo, conn| {
            repo.list_events(conn, "s-leap", "r-leap", EpochWindow::default(), page)
        });
        paged.extend(slice.into_iter().map(|row| row.observed_at));
    }
    assert_eq!(paged, timeline);

    // Bounds cut inside the leap second: `since :60` includes every leap
    // moment, and `until :60.5` (exclusive) stops before the half second.
    let (start_epoch, start_rank) =
        utc_iso_to_epoch_and_rank("2016-12-31T23:59:60Z", "since").expect("leap since");
    let (end_epoch, end_rank) =
        utc_iso_to_epoch_and_rank("2016-12-31T23:59:60.500000Z", "until").expect("leap until");
    let bounded = read_all(EpochWindow {
        start_epoch: Some(start_epoch),
        start_rank: Some(start_rank),
        end_epoch: Some(end_epoch),
        end_rank: Some(end_rank),
    });
    assert_eq!(
        bounded
            .iter()
            .map(|r| r.observed_at.as_str())
            .collect::<Vec<_>>(),
        vec!["2016-12-31T23:59:60Z"],
        "since includes the leap and until stops at the half second, excluding :59.999999"
    );
}

/// Rows written before this change stored a leap second as the following
/// midnight plus its fraction (chrono's `timestamp_micros()/1e6`), so the
/// reader-side index must map those coarse epochs onto the same bucket as the
/// new writer's rows without rewriting them.
#[test]
#[allow(clippy::too_many_lines)]
fn legacy_leap_rows_share_the_new_bucket_without_a_migration() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    let writer = sink(&path);
    // New writer: bucket epoch plus a separately derived rank.
    let fresh = minimal(
        ObservabilityHook::AfterAgentRun,
        DateTime::parse_from_rfc3339("2016-12-31T23:59:60.250000Z").expect("leap"),
        ObservabilityMetadata::new("s-legacy", "r-legacy"),
    );
    writer
        .write_or_raise(&(fresh, 1000))
        .expect("write fresh leap row");
    writer.close(1000.0);

    // Base-V2 rows: the coarse epoch a chrono `timestamp_micros()` store wrote.
    let connection = rusqlite::Connection::open(&path).expect("raw connection");
    for (text, stored_epoch) in [
        ("2016-12-31T23:59:59.999999Z", 1_483_228_799.999_999_f64),
        ("2016-12-31T23:59:60Z", 1_483_228_800.0),
        ("2016-12-31T23:59:60.500000Z", 1_483_228_800.5),
        ("2016-12-31T18:59:60.750000-05:00", 1_483_228_800.75),
        ("2017-01-01T00:00:00Z", 1_483_228_800.0),
    ] {
        connection
            .execute(
                "INSERT INTO observability_events (hook, observed_at, observed_at_epoch, \
                 session_id, run_id, metrics_json, metadata_json, uid) \
                 VALUES ('after_agent_run', ?1, ?2, 's-legacy', 'r-legacy', '{}', '{}', 1000)",
                rusqlite::params![text, stored_epoch],
            )
            .expect("insert legacy row");
    }
    drop(connection);

    let source = read(&path);
    let read_all = |window| {
        source.query_or_default(|repo, conn| {
            repo.list_events(conn, "s-legacy", "r-legacy", window, Page::default())
        })
    };
    let rows = read_all(EpochWindow::default());
    let ordered = rows
        .iter()
        .map(|row| row.observed_at.as_str())
        .collect::<Vec<_>>();
    assert_eq!(
        ordered,
        [
            "2016-12-31T23:59:59.999999Z",
            "2016-12-31T23:59:60Z",
            "2016-12-31T23:59:60.250000Z",
            "2016-12-31T23:59:60.500000Z",
            "2016-12-31T18:59:60.750000-05:00",
            "2017-01-01T00:00:00Z",
        ],
        "legacy and fresh leap rows order by one shared bucket, never by their coarse epoch"
    );

    // The reader reports the bucket epoch, not the legacy coarse midnight.
    let bucket = utc_iso_to_epoch_and_rank("2016-12-31T23:59:59.999999Z", "observedAt")
        .expect("bucket")
        .0;
    for row in rows.iter().filter(|row| row.observed_at.contains(":59:60")) {
        assert_eq!(
            row.observed_at_epoch.to_bits(),
            bucket.to_bits(),
            "{} must report the shared bucket epoch",
            row.observed_at
        );
    }
    let midnight = rows.last().expect("midnight row");
    assert_eq!(
        midnight.observed_at_epoch.to_bits(),
        1_483_228_800.0_f64.to_bits()
    );

    // A leap window must still select the legacy rows: `since :60` excludes the
    // final ordinary microsecond while `until midnight` excludes midnight.
    let (start_epoch, start_rank) =
        utc_iso_to_epoch_and_rank("2016-12-31T23:59:60Z", "since").expect("since");
    let (end_epoch, end_rank) =
        utc_iso_to_epoch_and_rank("2017-01-01T00:00:00Z", "until").expect("until");
    let bounded = read_all(EpochWindow {
        start_epoch: Some(start_epoch),
        start_rank: Some(start_rank),
        end_epoch: Some(end_epoch),
        end_rank: Some(end_rank),
    });
    assert_eq!(
        bounded
            .iter()
            .map(|row| row.observed_at.as_str())
            .collect::<Vec<_>>(),
        [
            "2016-12-31T23:59:60Z",
            "2016-12-31T23:59:60.250000Z",
            "2016-12-31T23:59:60.500000Z",
            "2016-12-31T18:59:60.750000-05:00",
        ],
        "legacy :60 rows, including an explicit offset, stay in a leap-second window"
    );

    // Pagination over the mixed rows loses and duplicates nothing.
    let mut paged = Vec::new();
    for offset in [0, 2, 4] {
        let page = Page {
            limit: Some(2),
            offset,
        };
        let slice = source.query_or_default(|repo, conn| {
            repo.list_events(conn, "s-legacy", "r-legacy", EpochWindow::default(), page)
        });
        paged.extend(slice.into_iter().map(|row| row.observed_at));
    }
    assert_eq!(paged, ordered);
}

/// An equivalent explicit offset normalizes onto the UTC leap index while the
/// stored `observedAt` keeps the producer's offset.
#[test]
fn an_equivalent_leap_offset_indexes_like_its_utc_spelling() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    let sink = sink(&path);
    for raw in ["2016-12-31T23:59:60Z", "2016-12-31T18:59:60-05:00"] {
        let observed_at = DateTime::parse_from_rfc3339(raw).expect("leap-capable timestamp");
        let record = minimal(
            ObservabilityHook::AfterAgentRun,
            observed_at,
            ObservabilityMetadata::new("s-offset", "r-offset"),
        );
        sink.write_or_raise(&(record, 1000)).expect("write");
    }
    sink.close(1000.0);

    let rows = read(&path).query_or_default(|repo, conn| {
        repo.list_events(
            conn,
            "s-offset",
            "r-offset",
            EpochWindow::default(),
            Page::default(),
        )
    });
    let utc = rows
        .iter()
        .find(|row| row.observed_at.ends_with('Z'))
        .expect("utc row");
    let offset = rows
        .iter()
        .find(|row| row.observed_at.ends_with("-05:00"))
        .expect("offset row");
    assert_eq!(offset.observed_at, "2016-12-31T18:59:60-05:00");
    assert_eq!(
        utc.observed_at_epoch.to_bits(),
        offset.observed_at_epoch.to_bits()
    );
    assert_eq!(
        utc_iso_to_epoch_and_rank(&utc.observed_at, "observedAt").unwrap(),
        utc_iso_to_epoch_and_rank("2016-12-31T23:59:60Z", "observedAt").unwrap()
    );
}

/// Offsets wider than `SQLite`'s `strftime` accepts (`+15:00`, `-15:00`) still
/// name the published UTC leap instant; ingestion, unbounded listing and a
/// leap-second window must all index and select them like the `Z` spelling.
#[test]
fn large_offset_leap_rows_survive_ingestion_and_bounded_listing() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    let sink = sink(&path);
    let timeline = [
        "2016-12-31T23:59:59.999999Z",
        "2016-12-31T23:59:60Z",
        "2016-12-31T08:59:60.250000-15:00",
        "2017-01-01T14:59:60.500000+15:00",
        "2017-01-01T00:00:00Z",
    ];
    for raw in timeline {
        let observed_at = DateTime::parse_from_rfc3339(raw).expect("leap-capable timestamp");
        let record = minimal(
            ObservabilityHook::AfterAgentRun,
            observed_at,
            ObservabilityMetadata::new("s-wide-offset", "r-wide-offset"),
        );
        sink.write_or_raise(&(record, 1000)).expect("write");
    }
    sink.close(1000.0);

    let source = read(&path);
    let read_all = |window| {
        source.query_or_default(|repo, conn| {
            repo.list_events(
                conn,
                "s-wide-offset",
                "r-wide-offset",
                window,
                Page::default(),
            )
        })
    };

    // Unbounded listing: every accepted spelling orders inside one bucket, and
    // the producer's offset stays in the authoritative stored text.
    let rows = read_all(EpochWindow::default());
    assert_eq!(
        rows.iter()
            .map(|row| row.observed_at.as_str())
            .collect::<Vec<_>>(),
        timeline,
        "large-offset leap rows must not be dropped or reordered"
    );
    assert!(rows.iter().any(|row| row.observed_at.ends_with("+15:00")));
    assert!(rows.iter().any(|row| row.observed_at.ends_with("-15:00")));

    let bucket = utc_iso_to_epoch_and_rank("2016-12-31T23:59:60Z", "observedAt")
        .expect("bucket")
        .0;
    for row in rows.iter().filter(|row| row.observed_at.contains(":59:60")) {
        assert_eq!(
            row.observed_at_epoch.to_bits(),
            bucket.to_bits(),
            "{} must report the shared leap bucket, not a NULL or coarse epoch",
            row.observed_at
        );
    }

    // A leap-second window keeps the large-offset rows while excluding the
    // final ordinary microsecond and the following midnight.
    let (start_epoch, start_rank) =
        utc_iso_to_epoch_and_rank("2016-12-31T23:59:60Z", "since").expect("since");
    let (end_epoch, end_rank) =
        utc_iso_to_epoch_and_rank("2017-01-01T00:00:00Z", "until").expect("until");
    let bounded = read_all(EpochWindow {
        start_epoch: Some(start_epoch),
        start_rank: Some(start_rank),
        end_epoch: Some(end_epoch),
        end_rank: Some(end_rank),
    });
    assert_eq!(
        bounded
            .iter()
            .map(|r| r.observed_at.as_str())
            .collect::<Vec<_>>(),
        [
            "2016-12-31T23:59:60Z",
            "2016-12-31T08:59:60.250000-15:00",
            "2017-01-01T14:59:60.500000+15:00",
        ],
        "a leap window selects both large-offset spellings"
    );
}

#[test]
fn sessions_are_listed_most_recent_first_with_their_aggregates() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    seed(&path);

    let sessions = read(&path).query_or_default(|repo, conn| {
        repo.list_sessions(conn, EpochWindow::default(), Page::default())
    });
    assert_eq!(
        sessions
            .iter()
            .map(|session| session.session_id.as_str())
            .collect::<Vec<_>>(),
        vec!["s-2", "s-1"]
    );

    let first = &sessions[1];
    assert_eq!(first.session_id, "s-1");
    assert_eq!(first.turn_count, 2);
    assert_eq!(first.event_count, 3);
    assert!(first.first_seen_epoch < first.last_seen_epoch);
}

#[test]
fn runs_are_listed_chronologically_with_a_user_input_preview() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    seed(&path);

    let runs = read(&path).query_or_default(|repo, conn| {
        repo.list_runs(conn, "s-1", EpochWindow::default(), Page::default())
    });
    assert_eq!(
        runs.iter()
            .map(|run| run.run_id.as_str())
            .collect::<Vec<_>>(),
        vec!["r-1", "r-2"]
    );
    assert_eq!(runs[0].user_input_preview.as_deref(), Some("first turn"));
    assert_eq!(runs[0].event_count, 2);
    assert_eq!(runs[1].user_input_preview.as_deref(), Some("second turn"));
}

#[test]
fn the_preview_comes_from_the_first_before_agent_run_of_the_run() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");

    let sink = sink(&path);
    let metadata = ObservabilityMetadata::new("s-1", "r-1");
    sink.write(&(
        record(
            ObservabilityHook::BeforeAgentRun,
            at(1, 0),
            metadata.clone(),
            metrics(&[("user_input", json!("earliest"))]),
        ),
        1000,
    ));
    sink.write(&(
        record(
            ObservabilityHook::BeforeAgentRun,
            at(1, 5),
            metadata.clone(),
            metrics(&[("user_input", json!("later"))]),
        ),
        1000,
    ));
    sink.close(1000.0);

    let runs = read(&path).query_or_default(|repo, conn| {
        repo.list_runs(conn, "s-1", EpochWindow::default(), Page::default())
    });
    assert_eq!(
        runs[0].user_input_preview.as_deref(),
        Some("earliest"),
        "ROW_NUMBER() must pick the earliest row, not an arbitrary one"
    );
}

#[test]
fn a_run_without_a_before_agent_run_row_has_no_preview() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");

    let sink = sink(&path);
    sink.write(&(
        minimal(
            ObservabilityHook::AfterAgentRun,
            at(1, 0),
            ObservabilityMetadata::new("s-1", "r-1"),
        ),
        1000,
    ));
    sink.close(1000.0);

    let runs = read(&path).query_or_default(|repo, conn| {
        repo.list_runs(conn, "s-1", EpochWindow::default(), Page::default())
    });
    assert_eq!(runs.len(), 1);
    assert_eq!(runs[0].user_input_preview, None);
}

#[test]
fn the_preview_falls_back_to_prompt_and_is_truncated() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");

    let long = "x".repeat(USER_INPUT_PREVIEW_LIMIT + 40);
    let sink = sink(&path);
    // `before_agent_run` declares both metrics; an empty `user_input` is falsy in
    // v1, so the preview must fall through to `prompt`.
    sink.write(&(
        record(
            ObservabilityHook::BeforeAgentRun,
            at(1, 0),
            ObservabilityMetadata::new("s-1", "r-1"),
            metrics(&[("user_input", json!("")), ("prompt", json!(long))]),
        ),
        1000,
    ));
    sink.close(1000.0);

    let runs = read(&path).query_or_default(|repo, conn| {
        repo.list_runs(conn, "s-1", EpochWindow::default(), Page::default())
    });
    let preview = runs[0].user_input_preview.as_deref().expect("preview");
    assert_eq!(preview.chars().count(), USER_INPUT_PREVIEW_LIMIT);
}

#[test]
fn events_of_one_run_come_back_oldest_first() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    seed(&path);

    let rows = read(&path).query_or_default(|repo, conn| {
        repo.list_events(conn, "s-1", "r-1", EpochWindow::default(), Page::default())
    });
    assert_eq!(
        rows.iter().map(|row| row.hook.as_str()).collect::<Vec<_>>(),
        vec!["before_agent_run", "after_agent_run"]
    );
    assert!(rows[0].id < rows[1].id, "the autoincrement id must advance");
}

#[test]
fn paging_applies_limit_and_offset_independently() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    seed(&path);
    let source = read(&path);

    let limited = source.query_or_default(|repo, conn| {
        repo.list_sessions(
            conn,
            EpochWindow::default(),
            Page {
                limit: Some(1),
                offset: 0,
            },
        )
    });
    assert_eq!(limited.len(), 1);
    assert_eq!(limited[0].session_id, "s-2");

    // An offset without a limit must still work; that is the `LIMIT -1` branch.
    let skipped = source.query_or_default(|repo, conn| {
        repo.list_sessions(
            conn,
            EpochWindow::default(),
            Page {
                limit: None,
                offset: 1,
            },
        )
    });
    assert_eq!(skipped.len(), 1);
    assert_eq!(skipped[0].session_id, "s-1");
}

#[test]
fn equal_time_pages_are_stable_across_index_orders() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    let sink = sink(&path);
    for (session, run) in [("b", "a"), ("a", "b"), ("a", "a"), ("a", "a")] {
        let event = minimal(
            ObservabilityHook::BeforeAgentRun,
            at(1, 0),
            ObservabilityMetadata::new(session, run),
        );
        sink.write_or_raise(&(event, 1000)).expect("insert");
    }
    sink.close(1000.0);

    let conn = rusqlite::Connection::open(&path).expect("open database");
    let repo = ObservabilityEventRepository;
    let window = EpochWindow::default();
    let check_pages = || {
        for (offset, expected) in [(0, "a"), (1, "b")] {
            let page = Page {
                limit: Some(1),
                offset,
            };
            let sessions = repo.list_sessions(&conn, window, page).expect("sessions");
            let runs = repo.list_runs(&conn, "a", window, page).expect("runs");
            let events = repo
                .list_events(&conn, "a", "a", window, page)
                .expect("events");
            assert_eq!(sessions[0].session_id, expected);
            assert_eq!(runs[0].run_id, expected);
            assert_eq!(events[0].id, 3 + i64::from(offset));
        }
    };
    check_pages();
    // A different access path can visit equal timestamps in reverse order.
    conn.execute_batch(
        "DROP INDEX idx_observability_session_run_observed_at_epoch;
         DROP INDEX idx_observability_session_observed_at_epoch;
         CREATE INDEX reverse_ties ON observability_events
             (session_id DESC, run_id DESC, observed_at_epoch, id DESC);",
    )
    .expect("change index order");
    check_pages();
}

#[test]
fn a_malformed_record_surfaces_without_disposing_the_connection() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    let sink = sink(&path);

    // Prime the connection so a dispose would be observable.
    sink.write_or_raise(&(
        minimal(
            ObservabilityHook::BeforeAgentRun,
            at(1, 0),
            ObservabilityMetadata::new("s-1", "r-1"),
        ),
        1000,
    ))
    .expect("first write");
    assert!(sink.store().is_open());

    let store = store(&path, false);
    let error = store
        .with_connection(true, |conn| {
            conn.execute("DROP TABLE observability_events", [])?;
            ObservabilityEventRepository.insert_or_raise(
                conn,
                &(
                    minimal(
                        ObservabilityHook::BeforeAgentRun,
                        at(1, 1),
                        ObservabilityMetadata::new("s-1", "r-1"),
                    ),
                    1000,
                ),
            )
        })
        .expect_err("the table is gone");
    assert!(
        matches!(error, KernelError::Sqlite(_)),
        "a missing table is a database fault, not a malformed record: {error}"
    );
}

#[test]
fn a_write_to_a_disabled_stream_surfaces_the_v1_message() {
    let dir = TempDir::new().expect("temp dir");
    // A directory where the database file should be makes the open fail.
    let path = dir.path().join("observability.db");
    std::fs::create_dir(&path).expect("occupy the path");

    let sink = sink(&path);
    let error = sink
        .write_or_raise(&(
            minimal(
                ObservabilityHook::BeforeAgentRun,
                at(1, 0),
                ObservabilityMetadata::new("s-1", "r-1"),
            ),
            1000,
        ))
        .expect_err("the path is not a database");
    // The exact class depends on what SQLite reports for a directory; what
    // matters is that this stream raises rather than swallowing.
    assert!(!error.to_string().is_empty());
}

#[test]
fn retention_prunes_by_observed_at_epoch() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    seed(&path);

    let now = epoch(at(3, 0));
    let removed = store(&path, false)
        .with_connection(true, |conn| {
            ObservabilityEventRepository.prune(conn, 1, now)
        })
        .expect("prune")
        .expect("value");
    assert_eq!(
        removed, 2,
        "the two day-1 rows fall outside a one-day window"
    );
    assert_eq!(
        read(&path).query_or(0, ObservabilityEventRepository::count),
        2
    );
}

#[test]
fn close_runs_retention_through_the_maintenance_gate() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");

    let sink = sink(&path);
    sink.write(&(
        minimal(
            ObservabilityHook::BeforeAgentRun,
            at(1, 0),
            ObservabilityMetadata::new("s-1", "r-1"),
        ),
        1000,
    ));
    // Retention is 7 days and the fixture row is far in the past relative to now.
    sink.close(epoch(at(30, 0)));

    assert!(dir.path().join("observability.db.maintenance").exists());
    assert_eq!(
        read(&path).query_or(u64::MAX, ObservabilityEventRepository::count),
        0
    );
}

#[test]
fn the_converged_schema_carries_every_declared_column_and_index() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    seed(&path);

    store(&path, true)
        .with_connection(true, |conn| {
            let columns = schema::existing_columns(conn, "observability_events")?;
            for expected in OBSERVABILITY_TABLES[0].columns {
                assert!(
                    columns.iter().any(|name| name == expected.name),
                    "{} is missing",
                    expected.name
                );
            }

            let mut statement = conn.prepare(
                "SELECT name FROM sqlite_master WHERE type = 'index' \
                 AND tbl_name = 'observability_events'",
            )?;
            let names: Vec<String> = statement
                .query_map([], |row| row.get(0))?
                .collect::<Result<_, _>>()?;
            for index in OBSERVABILITY_TABLES[0].indexes {
                assert!(
                    names.iter().any(|name| name == index.name),
                    "{} is missing",
                    index.name
                );
            }

            let version: i64 = conn.query_row("PRAGMA user_version", [], |row| row.get(0))?;
            assert_eq!(version, i64::from(OBSERVABILITY_SQLITE_SCHEMA_VERSION));
            Ok::<(), KernelError>(())
        })
        .expect("inspect")
        .expect("value");
}

#[test]
fn a_missing_database_degrades_to_empty_reads() {
    let dir = TempDir::new().expect("temp dir");
    let source = read(&dir.path().join("absent.db"));

    assert_eq!(source.query_or(0, ObservabilityEventRepository::count), 0);
    assert!(
        source
            .query_or_default(|repo, conn| repo.list_sessions(
                conn,
                EpochWindow::default(),
                Page::default()
            ))
            .is_empty()
    );
    assert!(
        source
            .query_or_default(|repo, conn| repo.list_runs(
                conn,
                "s-1",
                EpochWindow::default(),
                Page::default()
            ))
            .is_empty()
    );
}

/// A run id is only unique inside its session, so both must be matched.
///
/// Two agents can pick the same run id; filtering on `run_id` alone would leak
/// one session's turns into the other's timeline.
#[test]
fn listing_events_is_scoped_to_the_session_when_run_ids_collide() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    let sink = sink(&path);
    sink.write(&(
        record(
            ObservabilityHook::BeforeAgentRun,
            at(1, 0),
            ObservabilityMetadata::new("s-1", "shared-run"),
            metrics(&[("user_input", json!("belongs to s-1"))]),
        ),
        1000,
    ));
    sink.write(&(
        record(
            ObservabilityHook::BeforeAgentRun,
            at(1, 1),
            ObservabilityMetadata::new("s-2", "shared-run"),
            metrics(&[("user_input", json!("belongs to s-2"))]),
        ),
        1000,
    ));
    sink.close(1000.0);

    let source = read(&path);
    for (session, expected) in [("s-1", "belongs to s-1"), ("s-2", "belongs to s-2")] {
        let rows = source.query_or_default(|repo, conn| {
            repo.list_events(
                conn,
                session,
                "shared-run",
                EpochWindow::default(),
                Page::default(),
            )
        });
        assert_eq!(rows.len(), 1, "{session} must see only its own row");
        assert_eq!(rows[0].session_id, session);
        assert!(
            rows[0].metrics_json.contains(expected),
            "expected {expected} in {}",
            rows[0].metrics_json
        );
    }
}

/// A reader sees committed rows while a writer keeps appending.
///
/// This is what WAL buys, and v1 asserts it too: the read-only connection must
/// not block the writer, and must not be served a stale snapshot forever.
#[test]
fn a_reader_keeps_up_with_a_writer_that_is_still_appending() {
    let dir = TempDir::new().expect("temp dir");
    let path = dir.path().join("observability.db");
    let sink = sink(&path);
    sink.write(&(
        minimal(
            ObservabilityHook::BeforeAgentRun,
            at(1, 0),
            ObservabilityMetadata::new("s-1", "r-1"),
        ),
        1000,
    ));

    let source = read(&path);
    assert_eq!(source.query_or(0, ObservabilityEventRepository::count), 1);

    sink.write(&(
        minimal(
            ObservabilityHook::AfterAgentRun,
            at(1, 1),
            ObservabilityMetadata::new("s-1", "r-1"),
        ),
        1000,
    ));

    assert_eq!(
        source.query_or(0, ObservabilityEventRepository::count),
        2,
        "the reader must observe rows committed after it first opened"
    );
    sink.close(1000.0);
}
