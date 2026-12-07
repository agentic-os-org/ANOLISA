//! End-to-end tests of the observability import (#6605 phase 5).
//!
//! Fixtures own their files as the requested uid when the suite runs as
//! root and as the current user otherwise, mirroring `state_migrator.rs`,
//! so the suite also passes at an unprivileged uid. Genuinely two-owner
//! scenarios express their owners through the explicit owner map
//! (production `--map-owner`) instead of `CAP_CHOWN`. Observability sources
//! are seeded with the v1 table contract (revision 1, no uid column) and
//! a `JSONL` recovery stream.

use std::fs;
use std::os::unix::fs::{MetadataExt, PermissionsExt, chown};
use std::path::{Path, PathBuf};

use asc_observability::ObservabilityRecord;
use asc_persistence_sqlite::observability::ObservabilityEventRepository;
use asc_persistence_sqlite::security_events::SecurityEventRepository;
use asc_security_events::SecurityEvent;
use asc_sqlite_kernel::RecordRepository;
use asc_sqlite_kernel::current_epoch;
use asc_state_migrator::discovery::{DiscoveryOptions, OwnerMap};
use asc_state_migrator::import::{self, ApplyOptions};
use asc_state_migrator::journal;
use rusqlite::Connection;

const DAY: f64 = 86_400.0;

/// The uid the fixtures can actually chown files to: the requested uid when
/// the suite runs as root, otherwise the current (unprivileged) user.
fn fixture_uid(wanted: u32) -> u32 {
    if is_root() { wanted } else { current_uid() }
}

fn is_root() -> bool {
    current_uid() == 0
}

fn current_uid() -> u32 {
    let probe = tempfile::tempdir().unwrap();
    let file = probe.path().join("uid-probe");
    fs::write(&file, b"uid").unwrap();
    fs::metadata(&file).unwrap().uid()
}

const OBS_V1_SCHEMA: &str = "CREATE TABLE observability_events (id INTEGER NOT NULL PRIMARY \
     KEY, hook TEXT NOT NULL, observed_at TEXT NOT NULL, observed_at_epoch FLOAT NOT NULL, \
     session_id TEXT NOT NULL, run_id TEXT NOT NULL, metrics_json TEXT NOT NULL, metadata_json \
     TEXT NOT NULL, call_id TEXT, tool_call_id TEXT)";

const SEC_V1_SCHEMA: &str = "CREATE TABLE security_events (event_id TEXT NOT NULL PRIMARY KEY, \
     event_type TEXT NOT NULL, category TEXT NOT NULL, result TEXT NOT NULL DEFAULT 'succeeded', \
     timestamp TEXT NOT NULL, timestamp_epoch FLOAT NOT NULL, trace_id TEXT NOT NULL DEFAULT '', \
     pid INTEGER NOT NULL, uid INTEGER NOT NULL, session_id TEXT, run_id TEXT, call_id TEXT, \
     tool_call_id TEXT, verdict TEXT, details TEXT NOT NULL)";

fn iso_of(epoch: f64) -> String {
    asc_security_events::timestamp::epoch_to_utc_iso(epoch).unwrap()
}

/// The `observed_at` spelling a v1 writer actually stored: pydantic's JSON
/// mode renders a zero offset as `Z`, while the security-events timestamp
/// helper renders `+00:00`. Both spell the same instant; a v1 database keeps
/// the `Z` form, so the seeds do too.
fn obs_iso_of(epoch: f64) -> String {
    iso_of(epoch).replace("+00:00", "Z")
}

/// One seeded observability row: `(hook, epoch, session, run, metrics, call_id)`.
type ObsRow = (
    &'static str,
    f64,
    &'static str,
    &'static str,
    &'static str,
    Option<&'static str>,
);

fn metadata_of(session: &str, run: &str) -> String {
    format!("{{\"sessionId\":\"{session}\",\"runId\":\"{run}\"}}")
}

fn insert_obs_row(conn: &Connection, row: &ObsRow) {
    let (hook, epoch, session, run, metrics, call_id) = *row;
    conn.execute(
        "INSERT INTO observability_events (hook, observed_at, observed_at_epoch, session_id, \
         run_id, metrics_json, metadata_json, call_id) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
        rusqlite::params![
            hook,
            obs_iso_of(epoch),
            epoch,
            session,
            run,
            metrics,
            metadata_of(session, run),
            call_id,
        ],
    )
    .unwrap();
}

/// Ages a file beyond the writer grace window.
///
/// This uses the syscall directly instead of spawning `touch`: a forked child
/// inherits the process's flock descriptors, so parallel tests that spawn
/// helpers can transiently keep another test's journal lock alive.
fn make_old(path: &Path) {
    let times = rustix::fs::Timestamps {
        last_access: rustix::fs::Timespec {
            tv_sec: 1_700_000_000,
            tv_nsec: 0,
        },
        last_modification: rustix::fs::Timespec {
            tv_sec: 1_700_000_000,
            tv_nsec: 0,
        },
    };
    rustix::fs::utimensat(rustix::fs::CWD, path, &times, rustix::fs::AtFlags::empty())
        .unwrap_or_else(|err| panic!("utimensat {} failed: {err}", path.display()));
}

/// Creates a FIFO without spawning a helper on Linux.
///
/// `mkfifoat` is a syscall wrapper there; Apple targets do not expose it, so
/// they fall back to the `mkfifo` tool.
fn make_fifo(path: &Path) {
    #[cfg(any(target_os = "linux", target_os = "android"))]
    rustix::fs::mkfifoat(
        rustix::fs::CWD,
        path,
        rustix::fs::Mode::RUSR | rustix::fs::Mode::WUSR,
    )
    .unwrap_or_else(|err| panic!("mkfifo {} failed: {err}", path.display()));
    #[cfg(not(any(target_os = "linux", target_os = "android")))]
    {
        let status = std::process::Command::new("mkfifo")
            .arg(path)
            .status()
            .expect("mkfifo runs");
        assert!(status.success(), "mkfifo {} failed", path.display());
    }
}

/// Seeds one v1 source directory owned by `uid` with observability streams.
fn seed_observability_source(
    dir: &Path,
    uid: u32,
    obs_rows: &[ObsRow],
    obs_jsonl: &str,
    with_security: bool,
) {
    fs::create_dir_all(dir).unwrap();
    let db = dir.join("observability.db");
    let conn = Connection::open(&db).unwrap();
    conn.execute_batch(OBS_V1_SCHEMA).unwrap();
    conn.pragma_update(None, "user_version", 1).unwrap();
    for row in obs_rows {
        insert_obs_row(&conn, row);
    }
    drop(conn);

    if with_security {
        // Three days old: comfortably inside the 30-day import-time retention
        // cutoff, no matter when the suite runs.
        let sec_epoch = current_epoch() - 3.0 * DAY;
        let sec = dir.join("security-events.db");
        let conn = Connection::open(&sec).unwrap();
        conn.execute_batch(SEC_V1_SCHEMA).unwrap();
        conn.pragma_update(None, "user_version", 3).unwrap();
        conn.execute(
            "INSERT INTO security_events (event_id, event_type, category, result, timestamp, \
             timestamp_epoch, trace_id, pid, uid, session_id, run_id, call_id, tool_call_id, \
             verdict, details) VALUES ('e1', 'sandbox_prehook', 'exec', 'succeeded', \
             ?1, ?2, '', 4242, ?3, NULL, NULL, NULL, NULL, NULL, '{}')",
            rusqlite::params![iso_of(sec_epoch), sec_epoch, i64::from(fixture_uid(uid))],
        )
        .unwrap();
        drop(conn);
    }

    if !obs_jsonl.is_empty() {
        fs::write(dir.join("observability.jsonl"), obs_jsonl).unwrap();
    }

    for entry in fs::read_dir(dir).unwrap().flatten() {
        let path = entry.path();
        chown(&path, Some(fixture_uid(uid)), None).unwrap();
        make_old(&path);
    }
    chown(dir, Some(fixture_uid(uid)), None).unwrap();
    make_old(dir);
}

fn discovery_for(destination: &Path, sources: &[PathBuf]) -> DiscoveryOptions {
    DiscoveryOptions {
        explicit: sources.to_vec(),
        owner_map: OwnerMap::default(),
        homes_root: None,
        tmp_root: None,
        destination_dir: destination.parent().unwrap().to_path_buf(),
    }
}

/// Discovery with an explicit owner map, mirroring production `--map-owner`:
/// the mapped uid is the verified owner, so genuinely two-owner scenarios
/// stay testable at an unprivileged uid (the fixtures cannot `chown` to a
/// foreign uid without `CAP_CHOWN`).
fn discovery_for_owners(
    destination: &Path,
    sources: &[PathBuf],
    owners: &[(&Path, u32)],
) -> DiscoveryOptions {
    let specs: Vec<String> = owners
        .iter()
        .map(|(dir, uid)| format!("{}={}", dir.display(), uid))
        .collect();
    let mut options = discovery_for(destination, sources);
    options.owner_map = OwnerMap::parse(&specs).expect("owner map");
    options
}

fn scan_all(options: &DiscoveryOptions) -> Vec<asc_state_migrator::source::SourceScan> {
    let (scans, rejected, _) = import::scan_sources(options, true, 300, current_epoch(), true);
    assert!(
        rejected.is_empty(),
        "force-scan must accept the seeded sources: {rejected:?}"
    );
    scans
}

fn apply_options(
    retention_days: Option<u32>,
    observability_retention_days: Option<u32>,
    observability_jsonl_recovery: bool,
) -> ApplyOptions {
    ApplyOptions {
        retention_days,
        jsonl_recovery: true,
        observability_retention_days,
        observability_jsonl_recovery,
        now_epoch: current_epoch(),
    }
}

/// `(hook, session, run, uid)` of every observability row, id order.
fn observability_rows(destination: &Path) -> Vec<(String, String, String, i64)> {
    let conn = Connection::open(destination).unwrap();
    conn.prepare("SELECT hook, session_id, run_id, uid FROM observability_events ORDER BY id")
        .unwrap()
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, i64>(3)?,
            ))
        })
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap()
}

fn columns_of(destination: &Path, table: &str) -> Vec<String> {
    let conn = Connection::open(destination).unwrap();
    conn.prepare(&format!("PRAGMA table_info({table})"))
        .unwrap()
        .query_map([], |row| row.get::<_, String>(1))
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap()
}

#[test]
#[allow(clippy::too_many_lines)] // One cohesive end-to-end scenario; splitting would hide the flow.
fn apply_imports_observability_under_the_verified_owner() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source_a = home.path().join("alice/.agent-sec-core");
    seed_observability_source(
        &source_a,
        1001,
        &[
            (
                "before_agent_run",
                now,
                "s-alice",
                "r-alice",
                "{\"user_input\":\"list files\"}",
                None,
            ),
            (
                "before_agent_run",
                now + 5.0,
                "s-alice",
                "r-alice",
                "{\"user_input\":\"read config\"}",
                Some("c-1"),
            ),
        ],
        "",
        true,
    );
    let source_b = home.path().join("bob/.agent-sec-core");
    seed_observability_source(
        &source_b,
        1002,
        &[(
            "before_agent_run",
            now,
            "s-bob",
            "r-bob",
            "{\"user_input\":\"list files\"}",
            None,
        )],
        "",
        false,
    );

    let options = discovery_for_owners(
        &destination,
        &[source_a.clone(), source_b.clone()],
        &[(&source_a, 1001), (&source_b, 1002)],
    );
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();

    // The security stream still imports (phase 1) and the observability
    // totals name the new stream.
    assert_eq!(report.totals.imported, 1);
    assert_eq!(report.totals.observability.imported, 3);

    // The destination is the sibling system store, with the uid column.
    assert!(observability_destination.exists());
    let columns = columns_of(&observability_destination, "observability_events");
    assert_eq!(columns.len(), 11, "the ten v1 columns plus uid");
    assert_eq!(columns.last(), Some(&"uid".to_owned()));

    // Rows land under the verified owner, content preserved.
    let rows = observability_rows(&observability_destination);
    assert_eq!(rows.len(), 3);
    for (hook, session, _run, owner) in &rows {
        let expected = if session == "s-bob" { 1002 } else { 1001 };
        assert_eq!(
            *owner, expected,
            "{hook} of {session} must carry the verified owner"
        );
    }

    // Content moves verbatim, including the optional correlation column.
    let conn = Connection::open(&observability_destination).unwrap();
    let (metrics, metadata, call_id): (String, String, Option<String>) = conn
        .query_row(
            "SELECT metrics_json, metadata_json, call_id FROM observability_events \
             WHERE session_id = 's-alice' ORDER BY id",
            [],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .unwrap();
    assert_eq!(metrics, "{\"user_input\":\"list files\"}");
    assert_eq!(
        metadata,
        "{\"sessionId\":\"s-alice\",\"runId\":\"r-alice\"}"
    );
    assert_eq!(call_id, None);

    // The journal carries destination row ids and the run verifies.
    let records = journal::load(&journal::journal_path(&destination)).unwrap();
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].observability_inserts.len(), 3);
    assert_eq!(
        records[0].sources[0]
            .observability
            .as_ref()
            .unwrap()
            .sqlite_rows_read,
        2
    );
    let verification = import::verify(&destination, None).unwrap();
    assert!(
        verification.runs.iter().all(|run| run.ok),
        "{verification:?}"
    );
    assert_eq!(verification.observability_quick_check, "ok");
}

#[test]
fn identical_content_under_different_owners_is_not_a_duplicate() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source_a = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source_a,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-shared",
            "r-shared",
            "{\"user_input\":\"same\"}",
            None,
        )],
        "",
        false,
    );
    let source_b = home.path().join("b/.agent-sec-core");
    seed_observability_source(
        &source_b,
        1002,
        &[(
            "before_agent_run",
            now,
            "s-shared",
            "r-shared",
            "{\"user_input\":\"same\"}",
            None,
        )],
        "",
        false,
    );

    let options = discovery_for_owners(
        &destination,
        &[source_a.clone(), source_b.clone()],
        &[(&source_a, 1001), (&source_b, 1002)],
    );
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(
        report.totals.observability.imported, 2,
        "the owner is part of the content identity, so both users keep their row"
    );
    assert_eq!(report.totals.observability.duplicates_cross_source, 0);

    let rows = observability_rows(&observability_destination);
    assert_eq!(rows.len(), 2);
    assert_eq!(rows[0].3, 1001);
    assert_eq!(rows[1].3, 1002);
}

#[test]
fn observability_import_is_idempotent_across_reruns_and_rolls_back_exactly() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[
            (
                "before_agent_run",
                now,
                "s-1",
                "r-1",
                "{\"user_input\":\"x\"}",
                None,
            ),
            (
                "before_agent_run",
                now + 1.0,
                "s-1",
                "r-1",
                "{\"user_input\":\"y\"}",
                None,
            ),
        ],
        "",
        true,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(first.totals.observability.imported, 2);

    // A rerun must not duplicate: there is no stable id, so rows are matched
    // by content, owner included.
    let second = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(second.totals.observability.imported, 0);
    assert_eq!(second.totals.observability.duplicates_existing, 2);
    assert_eq!(observability_rows(&observability_destination).len(), 2);

    // Rollback removes exactly what the runs imported, on both streams.
    let rollback = import::rollback(&destination, None, true).unwrap();
    assert_eq!(rollback.runs.len(), 2);
    assert_eq!(rollback.runs[0].observability_removed, 2);
    assert!(
        observability_rows(&observability_destination).is_empty(),
        "rollback must remove the imported observability rows"
    );
    assert_eq!(
        sqlite_count(&destination, "security_events"),
        0,
        "the security rows of the same runs are gone too"
    );

    // Sources are untouched, ownership unchanged.
    let db = source.join("observability.db");
    assert!(db.exists());
    assert_eq!(fs::metadata(&db).unwrap().uid(), fixture_uid(1001));
    assert_eq!(sqlite_count(&db, "observability_events"), 2);

    let verification = import::verify(&destination, None).unwrap();
    assert!(
        verification
            .runs
            .iter()
            .all(|run| run.ok && run.rolled_back),
        "{verification:?}"
    );
}

fn sqlite_count(path: &Path, table: &str) -> u64 {
    let conn = Connection::open(path).unwrap();
    let count: i64 = conn
        .query_row(&format!("SELECT COUNT(*) FROM {table}"), [], |row| {
            row.get(0)
        })
        .unwrap();
    u64::try_from(count).unwrap()
}

#[test]
fn observability_jsonl_recovery_is_explicit_and_fills_gaps() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    // The JSONL stream carries the SQLite row (dual write) plus one gap row
    // and one malformed tail line.
    let jsonl = format!(
        "{{\"hook\": \"before_agent_run\", \"observedAt\": \"{}\", \"metadata\": \
         {{\"sessionId\": \"s-1\", \"runId\": \"r-1\"}}, \"metrics\": {{\"user_input\": \"db \
         row\"}}}}\n{{\"hook\": \"before_agent_run\", \"observedAt\": \"{}\", \"metadata\": \
         {{\"sessionId\": \"s-1\", \"runId\": \"r-1\"}}, \"metrics\": {{\"user_input\": \"jsonl \
         only\"}}}}\n{{\"broken\": \n",
        iso_of(now),
        iso_of(now + 10.0),
    );
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"db row\"}",
            None,
        )],
        &jsonl,
        false,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));

    // Default: SQLite is the source; JSONL recovery is opt-in.
    let without_recovery = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(without_recovery.totals.observability.imported, 1);
    assert_eq!(
        observability_rows(&observability_destination).len(),
        1,
        "the JSONL-only row must wait for the explicit recovery pass"
    );

    // Explicit recovery fills the gap and counts the malformed tail.
    let with_recovery = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), true),
    )
    .unwrap();
    assert_eq!(
        with_recovery.totals.observability.imported, 1,
        "the gap row"
    );
    assert_eq!(with_recovery.totals.observability.duplicates_existing, 1);
    assert_eq!(with_recovery.totals.observability.malformed_jsonl, 1);
    assert_eq!(observability_rows(&observability_destination).len(), 2);

    // The recovered row carries the verified owner and the record's own
    // serialization of metrics and metadata.
    let conn = Connection::open(&observability_destination).unwrap();
    let (metrics, owner): (String, i64) = conn
        .query_row(
            "SELECT metrics_json, uid FROM observability_events \
             ORDER BY id LIMIT 1 OFFSET 1",
            [],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .unwrap();
    assert_eq!(metrics, "{\"user_input\":\"jsonl only\"}");
    assert_eq!(owner, i64::from(fixture_uid(1001)));
}

#[test]
fn observability_retention_uses_its_own_window() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[
            (
                "before_agent_run",
                now - 10.0 * DAY,
                "s-old",
                "r-old",
                "{\"user_input\":\"old\"}",
                None,
            ),
            (
                "before_agent_run",
                now,
                "s-new",
                "r-new",
                "{\"user_input\":\"new\"}",
                None,
            ),
        ],
        "",
        false,
    );

    let options = discovery_for(&destination, &[source]);

    // Default window: 7 days drops the 10-day-old observability row.
    let windowed = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(windowed.totals.observability.imported, 1);
    assert_eq!(windowed.totals.observability.retention_skipped, 1);

    // Disabling the cutoff centralizes archival rows too.
    let uncut = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), None, false),
    )
    .unwrap();
    assert_eq!(
        uncut.totals.observability.imported, 1,
        "the old row imports now"
    );
    assert_eq!(observability_rows(&observability_destination).len(), 2);
}

#[test]
fn plan_counts_observability_streams_without_writing() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "{\"hook\": \"before_agent_run\", \"observedAt\": \"2026-10-01T00:00:00Z\", \
         \"metadata\": {\"sessionId\": \"s-1\", \"runId\": \"r-1\"}, \"metrics\": \
         {\"user_input\": \"y\"}}}\n",
        false,
    );

    let options = discovery_for(&destination, &[source]);
    let report = import::plan(&options, &destination, Some(30), true, 300, true).unwrap();
    assert_eq!(report.sources.len(), 1);
    assert_eq!(report.sources[0].observability_sqlite_rows, Some(1));
    assert_eq!(report.sources[0].observability_schema, Some(1));
    assert_eq!(report.sources[0].observability_jsonl_records, Some(1));
    assert_eq!(
        report.observability_destination,
        home.path()
            .join("dest/observability.db")
            .display()
            .to_string()
    );
    assert!(
        !destination.exists() && !home.path().join("dest/observability.db").exists(),
        "plan never creates either destination"
    );
}

#[test]
fn an_untrusted_observability_file_rejects_the_source() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        true,
    );

    let db = source.join("observability.db");
    let mut perms = fs::metadata(&db).unwrap().permissions();
    perms.set_mode(0o666);
    fs::set_permissions(&db, perms).unwrap();

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let (scans, rejected, _) = import::scan_sources(&options, true, 300, current_epoch(), true);
    assert!(scans.is_empty(), "the whole source is untrusted");
    assert!(
        rejected[0].reason.contains("world-writable"),
        "{}",
        rejected[0].reason
    );
}

#[test]
fn a_source_with_only_observability_streams_migrates() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("only-obs/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        false,
    );

    let options = discovery_for(&destination, &[source]);
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(report.totals.observability.imported, 1);
    assert_eq!(report.totals.imported, 0, "no security stream to import");
    assert_eq!(observability_rows(&observability_destination).len(), 1);

    let verification = import::verify(&destination, None).unwrap();
    assert!(
        verification.runs.iter().all(|run| run.ok),
        "{verification:?}"
    );
}

#[test]
fn a_v1_shaped_observability_destination_converges_without_losing_rows() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    // A pre-existing v1-shaped system observability store (for example left
    // by an earlier deployment): revision 1, no uid column, one row.
    let observability_destination = home.path().join("dest/observability.db");
    {
        let conn = Connection::open(&observability_destination).unwrap();
        conn.execute_batch(OBS_V1_SCHEMA).unwrap();
        conn.pragma_update(None, "user_version", 1).unwrap();
        insert_obs_row(
            &conn,
            &(
                "before_agent_run",
                1_790_000_000.0,
                "s-pre",
                "r-pre",
                "{\"user_input\":\"pre\"}",
                None,
            ),
        );
        drop(conn);
    }

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        false,
    );

    let options = discovery_for(&destination, &[source]);
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(None, None, false),
    )
    .unwrap();
    assert_eq!(report.totals.observability.imported, 1);

    let conn = Connection::open(&observability_destination).unwrap();
    let version: u32 = conn
        .query_row("PRAGMA user_version", [], |row| row.get(0))
        .unwrap();
    assert_eq!(
        version,
        asc_observability::OBSERVABILITY_SQLITE_SCHEMA_VERSION
    );
    let owners: Vec<Option<i64>> = conn
        .prepare("SELECT uid FROM observability_events ORDER BY id")
        .unwrap()
        .query_map([], |row| row.get(0))
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap();
    assert_eq!(owners.len(), 2, "the pre-existing row survived convergence");
    assert_eq!(owners[0], None, "the v1 row keeps its NULL uid");
    assert_eq!(owners[1], Some(i64::from(fixture_uid(1001))));
}

fn obs_verify_cli(destination: &Path) -> asc_state_migrator::cli::Cli {
    use asc_state_migrator::cli::{Cli, Command, CommonArgs};
    Cli {
        command: Command::Verify { run_id: None },
        common: CommonArgs {
            destination: Some(destination.to_path_buf()),
            sources: Vec::new(),
            map_owner: Vec::new(),
            discover_homes: None,
            no_discover_homes: true,
            discover_tmp: None,
            no_discover_tmp: true,
            retention_days: 30,
            observability_retention_days: 7,
            no_retention_cutoff: false,
            sqlite_only: false,
            recover_observability_jsonl: false,
            force: false,
            writer_grace: 300,
            json: false,
        },
    }
}

#[test]
fn verify_needs_an_existing_observability_destination_and_creates_nothing() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"list files\"}",
            None,
        )],
        "",
        true,
    );

    let options = discovery_for(&destination, &[source]);
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert!(observability_destination.is_file());

    fs::remove_file(&observability_destination).unwrap();

    match asc_state_migrator::run(&obs_verify_cli(&destination)) {
        Err(asc_state_migrator::error::MigratorError::DestinationUnusable { path, reason }) => {
            assert!(path.ends_with("observability.db"), "got {path}");
            assert!(reason.contains("does not exist"), "got {reason}");
        }
        other => panic!("expected DestinationUnusable, got {other:?}"),
    }
    assert!(
        !observability_destination.exists(),
        "verify is read-only: the observability store must not reappear"
    );
    assert!(destination.is_file(), "the security store is untouched");
}

#[test]
fn verify_fails_the_exit_status_when_the_observability_store_is_corrupt() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"list files\"}",
            None,
        )],
        "",
        true,
    );

    let options = discovery_for(&destination, &[source]);
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();

    // A rogue table on its own page lets quick_check fail while every
    // observability_events page stays intact, so only the integrity verdict
    // can fail the command.
    let conn = Connection::open(&observability_destination).unwrap();
    conn.execute_batch("CREATE TABLE rogue_probe(t); INSERT INTO rogue_probe VALUES (1);")
        .unwrap();
    let root: i64 = conn
        .query_row(
            "SELECT rootpage FROM sqlite_schema WHERE name = 'rogue_probe'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    drop(conn);
    let page_size: usize = {
        let conn = Connection::open(&observability_destination).unwrap();
        let raw: i64 = conn
            .query_row("PRAGMA page_size", [], |row| row.get(0))
            .unwrap();
        usize::try_from(raw).unwrap()
    };
    let mut bytes = fs::read(&observability_destination).unwrap();
    let root_page = usize::try_from(root).unwrap();
    let offset = root_page.saturating_sub(1).saturating_mul(page_size);
    // An invalid b-tree page type: quick_check reports it, queries that do
    // not touch the page still succeed.
    bytes[offset] = 0;
    fs::write(&observability_destination, bytes).unwrap();

    let verification = import::verify(&destination, None).unwrap();
    assert_ne!(
        verification.observability_quick_check, "ok",
        "the corrupted observability page must be reported"
    );
    assert_eq!(
        verification.quick_check, "ok",
        "the security store is intact"
    );
    assert!(
        verification.runs.iter().all(|run| run.ok),
        "the journaled rows are still present: {:?}",
        verification.runs
    );

    match asc_state_migrator::run(&obs_verify_cli(&destination)) {
        Err(asc_state_migrator::error::MigratorError::Usage(message)) => {
            assert!(
                message.contains("integrity"),
                "the observability quick_check verdict must fail the command, got {message}"
            );
        }
        other => panic!("expected Usage error, got {other:?}"),
    }
}

#[test]
fn verify_reports_observability_sources_that_grew_in_place_after_the_run() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let jsonl = format!(
        "{{\"hook\": \"before_agent_run\", \"observedAt\": \"{}\", \"metadata\": \
         {{\"sessionId\": \"s-1\", \"runId\": \"r-1\"}}, \"metrics\": {{\"user_input\": \
         \"db row\"}}}}\n",
        iso_of(now),
    );
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"db row\"}",
            None,
        )],
        &jsonl,
        false,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();

    // An in-place append keeps dev/ino but grows the file and bumps mtime.
    let obs_jsonl = source.join("observability.jsonl");
    let before = fs::symlink_metadata(&obs_jsonl).unwrap();
    {
        use std::io::Write as _;
        let mut file = fs::OpenOptions::new()
            .append(true)
            .open(&obs_jsonl)
            .unwrap();
        file.write_all(&[0u8; 16]).unwrap();
    }
    let after = fs::symlink_metadata(&obs_jsonl).unwrap();
    assert_eq!(before.dev(), after.dev());
    assert_eq!(before.ino(), after.ino());
    assert!(after.size() > before.size());

    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(verification.runs.len(), 1);
    assert!(
        verification.runs[0].sources[0]
            .observability_jsonl_unchanged
            .is_some_and(|unchanged| !unchanged),
        "an in-place append is source drift and must be reported: {:?}",
        verification.runs[0].sources
    );
    assert!(
        verification.runs[0].ok,
        "source drift is reported, not a destination mismatch"
    );
}

#[test]
fn a_fresh_observability_wal_sidecar_marks_the_source_live() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"list files\"}",
            None,
        )],
        "",
        false,
    );
    // The v1 observability writer shares the security store's WAL-mode
    // SqliteStore: active commits land in `observability.db-wal` while the
    // main database keeps its aged timestamp.
    let wal = source.join("observability.db-wal");
    fs::write(&wal, b"fresh writer evidence").unwrap();
    // v1 writes the sidecar as the directory's owner; every stream file the
    // migrator reads is held to that same ownership contract.
    chown(&wal, Some(fixture_uid(1001)), None).unwrap();

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let (scans, rejected, _) = import::scan_sources(&options, false, 300, current_epoch(), true);
    assert!(scans.is_empty(), "the live source must not scan");
    assert_eq!(rejected.len(), 1, "{rejected:?}");
    assert!(
        rejected[0].reason.contains("stop v1 writers"),
        "grace rejection: {}",
        rejected[0].reason
    );

    // --force still reaches the data.
    let (scans, _, _) = import::scan_sources(&options, true, 300, current_epoch(), true);
    assert_eq!(scans.len(), 1);
}

#[test]
fn apply_reads_the_validated_observability_database_not_a_replacement() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"legit\"}",
            None,
        )],
        "",
        false,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let scans = scan_all(&options);

    // Between validation and the import passes the directory owner replaces
    // the validated observability database wholesale - with one that even
    // fails the per-file checks. The import must read the object that passed
    // validation, not the path's new tenant.
    let replacement = home.path().join("replacement-observability.db");
    {
        let conn = Connection::open(&replacement).unwrap();
        conn.execute_batch(OBS_V1_SCHEMA).unwrap();
        conn.pragma_update(None, "user_version", 1).unwrap();
        insert_obs_row(
            &conn,
            &(
                "before_agent_run",
                now,
                "s-swapped",
                "r-swapped",
                "{\"user_input\":\"swapped in\"}",
                None,
            ),
        );
    }
    fs::set_permissions(&replacement, fs::Permissions::from_mode(0o666)).unwrap();
    fs::rename(&replacement, source.join("observability.db")).unwrap();

    import::apply(
        &scans,
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();

    let rows = observability_rows(&home.path().join("dest/observability.db"));
    assert_eq!(
        rows,
        vec![(
            "before_agent_run".to_owned(),
            "s-1".to_owned(),
            "r-1".to_owned(),
            i64::from(fixture_uid(1001))
        )],
        "the import must read the validated database, not the replacement: {rows:?}"
    );
}

#[test]
fn observability_jsonl_recovery_reads_the_validated_log_not_a_replacement() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    let jsonl = format!(
        "{{\"hook\": \"before_agent_run\", \"observedAt\": \"{}\", \"metadata\": \
         {{\"sessionId\": \"s-1\", \"runId\": \"r-1\"}}, \"metrics\": {{\"user_input\": \
         \"legit recovery\"}}}}\n",
        iso_of(now),
    );
    seed_observability_source(&source, 1001, &[], &jsonl, false);

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let scans = scan_all(&options);

    // The recovery stream is replaced after validation, this time by a
    // symlink to another user's data, which a pathname open would follow.
    let victim = home.path().join("victim-observability.jsonl");
    fs::write(
        &victim,
        format!(
            "{{\"hook\": \"before_agent_run\", \"observedAt\": \"{}\", \"metadata\": \
             {{\"sessionId\": \"s-swapped\", \"runId\": \"r-swapped\"}}, \"metrics\": \
             {{\"user_input\": \"swapped in\"}}}}\n",
            iso_of(now + 10.0),
        ),
    )
    .unwrap();
    let log = source.join("observability.jsonl");
    fs::remove_file(&log).unwrap();
    std::os::unix::fs::symlink(&victim, &log).unwrap();

    import::apply(
        &scans,
        &[],
        &destination,
        &apply_options(Some(30), Some(7), true),
    )
    .unwrap();

    let rows = observability_rows(&home.path().join("dest/observability.db"));
    assert_eq!(
        rows,
        vec![(
            "before_agent_run".to_owned(),
            "s-1".to_owned(),
            "r-1".to_owned(),
            i64::from(fixture_uid(1001))
        )],
        "recovery must read the validated log, not the replacement: {rows:?}"
    );
}

/// `--sqlite-only` must not let a damaged observability `JSONL` log reject
/// the source either: the scan skips it, and the import uses the
/// observability `SQLite` stream.
#[test]
fn obs_sqlite_only_scans_ignore_a_damaged_observability_jsonl() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"row\"}",
            None,
        )],
        "",
        true,
    );
    let foreign = home.path().join("foreign.jsonl");
    fs::write(&foreign, "{}\n").unwrap();
    std::os::unix::fs::symlink(&foreign, source.join("observability.jsonl")).unwrap();

    let options = discovery_for(&destination, &[source]);
    let (scans, rejected, _) = import::scan_sources(&options, true, 300, current_epoch(), false);
    assert!(
        rejected.is_empty(),
        "a sqlite-only scan must skip the observability JSONL stream: {rejected:?}"
    );
    let observability = scans[0]
        .observability
        .as_ref()
        .expect("obs streams scanned");
    assert!(
        observability.jsonl.is_none(),
        "a sqlite-only scan must not open the observability JSONL stream"
    );
    assert!(observability.sqlite.is_some());

    let mut sqlite_only = apply_options(Some(30), Some(7), false);
    sqlite_only.jsonl_recovery = false;
    import::apply(&scans, &[], &destination, &sqlite_only).unwrap();
    let rows = observability_rows(&home.path().join("dest/observability.db"));
    assert_eq!(rows.len(), 1, "the observability SQLite stream imports");
}

/// A post-run writer that commits only to the observability `WAL` keeps the
/// main observability database byte-identical, so the run must journal (and
/// verify) the `WAL` identity it snapshotted.
#[test]
fn an_observability_wal_only_append_after_the_run_reports_drift() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"main\"}",
            None,
        )],
        "",
        true,
    );
    // Leave un-checkpointed frames behind so the run journals the
    // observability WAL identity alongside the main database.
    {
        let conn = Connection::open(source.join("observability.db")).unwrap();
        let mode: String = conn
            .query_row("PRAGMA journal_mode=WAL", [], |row| row.get(0))
            .unwrap();
        assert_eq!(mode, "wal");
        insert_obs_row(
            &conn,
            &(
                "after_tool_call",
                now,
                "s-1",
                "r-1",
                "{\"user_input\":\"wal-only\"}",
                None,
            ),
        );
        // No clean close: the connection never checkpoints.
        std::mem::forget(conn);
    }
    let wal = source.join("observability.db-wal");
    chown(&wal, Some(fixture_uid(1001)), None).unwrap();
    make_old(&wal);
    make_old(&source.join("observability.db"));

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();

    // Positive control before disturbing anything.
    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(
        verification.runs[0].sources[0].observability_sqlite_wal_unchanged,
        Some(true),
        "an untouched observability WAL reports unchanged: {:?}",
        verification.runs[0].sources
    );

    // WAL-only append: the main observability database keeps its bytes.
    let before = fs::metadata(source.join("observability.db")).unwrap();
    {
        use std::io::Write as _;
        let mut file = fs::OpenOptions::new().append(true).open(&wal).unwrap();
        file.write_all(&[0u8; 32]).unwrap();
    }
    let after = fs::metadata(source.join("observability.db")).unwrap();
    assert_eq!(
        (before.size(), before.mtime()),
        (after.size(), after.mtime()),
        "the fixture must only disturb the observability WAL"
    );

    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(
        verification.runs[0].sources[0].observability_sqlite_wal_unchanged,
        Some(false),
        "a WAL-only append after the run must report drift: {:?}",
        verification.runs[0].sources
    );
}

// --- Review 6145216378: recycled ids and JSON semantic identity ---

/// The destination `id` is a plain rowid alias, so a pruned row's id can be
/// handed to unrelated content. Verify must report the original row as gone,
/// and rollback must leave the recycled row alone.
#[test]
fn a_recycled_observability_id_does_not_own_other_content() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        false,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(first.totals.observability.imported, 1);
    let records = journal::load(&journal::journal_path(&destination)).unwrap();
    let insert = records[0].observability_inserts[0].clone();

    // Retention-style prune, then an unrelated commit reusing the freed id.
    let conn = Connection::open(&observability_destination).unwrap();
    conn.execute(
        "DELETE FROM observability_events WHERE id = ?1",
        rusqlite::params![insert.id],
    )
    .unwrap();
    conn.execute(
        "INSERT INTO observability_events (hook, observed_at, observed_at_epoch, session_id, \
         run_id, metrics_json, metadata_json, call_id, tool_call_id, uid) VALUES \
         ('after_agent_run', '2026-01-01T00:00:00Z', 1.0, 's-other', 'r-other', \
         '{\"user_input\":\"recycled\"}', '{\"sessionId\":\"s-other\",\"runId\":\"r-other\"}', \
         NULL, NULL, 999)",
        [],
    )
    .unwrap();
    let recycled_id = conn.last_insert_rowid();
    assert_eq!(
        recycled_id, insert.id,
        "SQLite reuses the freed maximum rowid"
    );
    drop(conn);

    let verification = import::verify(&destination, Some(&first.run_id)).unwrap();
    assert_eq!(verification.runs[0].observability_present, 0);
    assert!(!verification.runs[0].ok, "{verification:?}");

    let rollback = import::rollback(&destination, Some(&first.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].observability_removed, 0);
    assert_eq!(
        observability_rows(&observability_destination).len(),
        1,
        "the recycled row is not the run's row"
    );

    let verification = import::verify(&destination, Some(&first.run_id)).unwrap();
    assert!(verification.runs[0].rolled_back);
    assert!(verification.runs[0].ok, "{verification:?}");
}

/// v1 rendered `SQLite` JSON with `json.dumps` spacing while the `JSONL`
/// dual write is compact. Both spell the same event, so recovery must not
/// insert a second row from the compact copy — in the same run or on a
/// rerun.
#[test]
fn spaced_sqlite_metrics_and_compact_jsonl_are_one_event() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    let db_row = "{\"user_input\": \"db row\"}";
    let jsonl = format!(
        "{{\"hook\":\"before_agent_run\",\"observedAt\":\"{}\",\"metadata\":\
         {{\"sessionId\":\"s-1\",\"runId\":\"r-1\"}},\"metrics\":{{\"user_input\":\"db row\"}}}}\n\
         {{\"hook\":\"before_agent_run\",\"observedAt\":\"{}\",\"metadata\":\
         {{\"sessionId\":\"s-1\",\"runId\":\"r-1\"}},\"metrics\":{{\"user_input\":\"gap\"}}}}\n",
        iso_of(now),
        iso_of(now + 10.0),
    );
    seed_observability_source(
        &source,
        1001,
        &[("before_agent_run", now, "s-1", "r-1", db_row, None)],
        &jsonl,
        false,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));

    // The SQLite stream (spaced v1 JSON) lands first.
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(first.totals.observability.imported, 1);
    assert_eq!(observability_rows(&observability_destination).len(), 1);

    // Recovery's compact copy of the same event must match the stored spaced
    // JSON semantically, so only the gap row is inserted.
    let second = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), true),
    )
    .unwrap();
    assert_eq!(second.totals.observability.imported, 1, "the gap row");
    assert_eq!(
        second.totals.observability.duplicates_existing, 1,
        "the compact JSONL copy of the spaced SQLite row is the same event"
    );
    assert_eq!(observability_rows(&observability_destination).len(), 2);

    let third = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), true),
    )
    .unwrap();
    assert_eq!(third.totals.observability.imported, 0);
    assert_eq!(third.totals.observability.duplicates_existing, 2);
    assert_eq!(observability_rows(&observability_destination).len(), 2);

    let records = journal::load(&journal::journal_path(&destination)).unwrap();
    assert_eq!(records[0].observability_inserts.len(), 1);
    assert_eq!(records[1].observability_inserts.len(), 1);
    let conn = Connection::open(&observability_destination).unwrap();
    let stored: String = conn
        .query_row(
            "SELECT metrics_json FROM observability_events WHERE session_id = 's-1' \
             ORDER BY id LIMIT 1",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(stored, db_row, "the source spelling is preserved verbatim");
}

/// A planted observability FIFO must be rejected by its type check, not
/// followed or waited on.
#[test]
fn a_fifo_observability_stream_is_rejected_without_blocking() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        false,
    );
    let db = source.join("observability.db");
    fs::remove_file(&db).unwrap();
    make_fifo(&db);
    chown(&db, Some(fixture_uid(1001)), None).unwrap();
    make_old(&db);

    let options = discovery_for(&destination, &[source]);
    let (scans, rejected, _) = import::scan_sources(&options, true, 300, current_epoch(), true);
    assert!(scans.is_empty());
    assert!(
        rejected[0].reason.contains("regular file"),
        "the rejection must name the type: {rejected:?}"
    );
}

// --- Review 6163189444: transaction-bound ownership, stable capture,
// --- precision-preserving recovery ---

/// Adds one row to an already-seeded v1 observability database and re-homes
/// the streams to the fixture owner, keeping later force-scans valid.
fn add_source_obs_row(dir: &Path, owner: u32, row: &ObsRow) {
    let conn = Connection::open(dir.join("observability.db")).unwrap();
    insert_obs_row(&conn, row);
    drop(conn);
    for entry in fs::read_dir(dir).unwrap().flatten() {
        let path = entry.path();
        chown(&path, Some(fixture_uid(owner)), None).unwrap();
        make_old(&path);
    }
}

/// A batch fsynced before its observability COMMIT is prepare evidence: the
/// row a retry commits belongs to the retry, not to the crashed run.
#[test]
#[allow(clippy::too_many_lines)] // One crash-and-retry scenario; splitting would hide the flow.
fn an_uncommitted_observability_batch_does_not_own_the_retry_s_row() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"kept\"}",
            None,
        )],
        "",
        false,
    );
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    add_source_obs_row(
        &source,
        1001,
        &(
            "before_agent_run",
            now,
            "s-2",
            "r-2",
            "{\"user_input\":\"retry\"}",
            None,
        ),
    );
    let owner = u32::try_from(observability_rows(&observability_destination)[0].3).unwrap();

    let journal_path = journal::journal_path(&destination);
    let aborted = "uncommitted-obs-run";
    let metrics = "{\"user_input\":\"retry\"}";
    let observed_at = obs_iso_of(now);
    let metadata = metadata_of("s-2", "r-2");
    {
        let mut run = journal::RunJournal::begin(
            &journal_path,
            aborted,
            &iso_of(now),
            &destination.display().to_string(),
            None,
            vec![],
        )
        .unwrap();
        let conn = Connection::open(&observability_destination).unwrap();
        conn.execute_batch("BEGIN IMMEDIATE").unwrap();
        conn.execute(
            "INSERT INTO observability_events (hook, observed_at, observed_at_epoch, \
             session_id, run_id, metrics_json, metadata_json, call_id, tool_call_id, uid) \
             VALUES ('before_agent_run', ?1, ?2, 's-2', 'r-2', ?3, ?4, NULL, NULL, ?5)",
            rusqlite::params![observed_at, now, metrics, metadata, i64::from(owner)],
        )
        .unwrap();
        let id = conn.last_insert_rowid();
        conn.execute(
            "INSERT INTO migrator_observability_inserts (id, migration_run_id, owner_uid, \
             hook, observed_at, observed_at_epoch, session_id, correlation_run_id, \
             metrics_json, metadata_json, call_id, tool_call_id) \
             VALUES (?1, ?2, ?3, 'before_agent_run', ?4, ?5, 's-2', 'r-2', ?6, ?7, NULL, NULL)",
            rusqlite::params![
                id,
                aborted,
                i64::from(owner),
                observed_at,
                now,
                metrics,
                metadata
            ],
        )
        .unwrap();
        run.observability_batch(&[journal::ObservabilityInsert {
            id,
            owner_uid: owner,
            hook: "before_agent_run".to_owned(),
            observed_at,
            observed_at_epoch: now,
            session_id: "s-2".to_owned(),
            run_id: "r-2".to_owned(),
            metrics_json: metrics.to_owned(),
            metadata_json: metadata,
            call_id: None,
            tool_call_id: None,
        }])
        .unwrap();
        conn.execute_batch("ROLLBACK").unwrap();
    }

    let retry = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(retry.totals.observability.imported, 1);

    let verification = import::verify(&destination, Some(aborted)).unwrap();
    assert_eq!(verification.runs[0].observability_present, 0);
    assert!(!verification.runs[0].ok, "{verification:?}");

    let rollback = import::rollback(&destination, Some(aborted), false).unwrap();
    assert_eq!(rollback.runs[0].observability_removed, 0);
    assert_eq!(observability_rows(&observability_destination).len(), 2);

    let rollback = import::rollback(&destination, Some(&retry.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].observability_removed, 1);
    assert_eq!(observability_rows(&observability_destination).len(), 1);
}

/// A pruned observability row re-inserted by a later run from the same source
/// belongs to that later run; the earlier run's content predicate must not
/// claim it.
#[test]
fn a_pruned_observability_row_reapplied_by_a_later_run_belongs_to_that_run() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"same\"}",
            None,
        )],
        "",
        false,
    );
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(first.totals.observability.imported, 1);
    let records = journal::load(&journal::journal_path(&destination)).unwrap();
    let id = records[0].observability_inserts[0].id;

    let conn = Connection::open(&observability_destination).unwrap();
    conn.execute(
        "DELETE FROM observability_events WHERE id = ?1",
        rusqlite::params![id],
    )
    .unwrap();
    drop(conn);

    let second = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(second.totals.observability.imported, 1);

    let rollback = import::rollback(&destination, Some(&first.run_id), false).unwrap();
    assert_eq!(
        rollback.runs[0].observability_removed, 0,
        "the reinsert belongs to the later run"
    );
    assert_eq!(observability_rows(&observability_destination).len(), 1);

    let rollback = import::rollback(&destination, Some(&second.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].observability_removed, 1);
    assert!(
        observability_rows(&observability_destination).is_empty(),
        "rollback must remove the imported observability rows"
    );
}

/// A rollback that commits its observability deletes but dies before its
/// marker must not delete a row the next run committed.
#[test]
fn an_interrupted_observability_rollback_spares_a_later_run_s_row() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"same\"}",
            None,
        )],
        "",
        false,
    );
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(first.totals.observability.imported, 1);
    let records = journal::load(&journal::journal_path(&destination)).unwrap();
    let id = records[0].observability_inserts[0].id;

    let conn = Connection::open(&observability_destination).unwrap();
    conn.execute_batch("BEGIN IMMEDIATE").unwrap();
    conn.execute(
        "DELETE FROM observability_events WHERE id = ?1",
        rusqlite::params![id],
    )
    .unwrap();
    conn.execute(
        "DELETE FROM migrator_observability_inserts WHERE migration_run_id = ?1",
        rusqlite::params![first.run_id],
    )
    .unwrap();
    conn.execute_batch("COMMIT").unwrap();
    drop(conn);

    let second = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(second.totals.observability.imported, 1);

    let rollback = import::rollback(&destination, Some(&first.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].observability_removed, 0);
    assert_eq!(observability_rows(&observability_destination).len(), 1);

    let rollback = import::rollback(&destination, Some(&second.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].observability_removed, 1);
    assert!(
        observability_rows(&observability_destination).is_empty(),
        "rollback must remove the imported observability rows"
    );
}

/// Rewriting the WAL in place at the same length and restoring its `mtime`
/// still changes `ctime`: the capture stamp must report the drift.
#[test]
fn a_same_size_wal_rewrite_reports_drift() {
    use std::io::{Seek as _, SeekFrom, Write as _};

    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"main\"}",
            None,
        )],
        "",
        false,
    );
    {
        let conn = Connection::open(source.join("observability.db")).unwrap();
        let mode: String = conn
            .query_row("PRAGMA journal_mode=WAL", [], |row| row.get(0))
            .unwrap();
        assert_eq!(mode, "wal");
        insert_obs_row(
            &conn,
            &(
                "after_tool_call",
                now,
                "s-1",
                "r-1",
                "{\"user_input\":\"wal-only\"}",
                None,
            ),
        );
        std::mem::forget(conn);
    }
    let wal = source.join("observability.db-wal");
    chown(&wal, Some(fixture_uid(1001)), None).unwrap();
    make_old(&wal);
    make_old(&source.join("observability.db"));

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(
        verification.runs[0].sources[0].observability_sqlite_wal_unchanged,
        Some(true),
        "positive control"
    );

    let before = fs::metadata(&wal).unwrap();
    let length = usize::try_from(before.size()).unwrap();
    let overwrite = length.clamp(1, 32);
    {
        let mut file = fs::OpenOptions::new().write(true).open(&wal).unwrap();
        file.seek(SeekFrom::Start(0)).unwrap();
        file.write_all(&vec![0u8; overwrite]).unwrap();
        file.sync_all().unwrap();
    }
    let times = rustix::fs::Timestamps {
        last_access: rustix::fs::Timespec {
            tv_sec: before.atime(),
            tv_nsec: before.atime_nsec(),
        },
        last_modification: rustix::fs::Timespec {
            tv_sec: before.mtime(),
            tv_nsec: before.mtime_nsec(),
        },
    };
    rustix::fs::utimensat(rustix::fs::CWD, &wal, &times, rustix::fs::AtFlags::empty()).unwrap();
    let after = fs::metadata(&wal).unwrap();
    assert_eq!(
        (after.size(), after.mtime(), after.mtime_nsec(), after.ino()),
        (
            before.size(),
            before.mtime(),
            before.mtime_nsec(),
            before.ino()
        ),
        "the fixture must only move ctime"
    );

    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(
        verification.runs[0].sources[0].observability_sqlite_wal_unchanged,
        Some(false),
        "a same-size WAL rewrite with a restored mtime must report drift: {:?}",
        verification.runs[0].sources
    );
}

/// Adjacent integers above `u64` are distinct V1 data: deduplication across
/// the `SQLite` stream, cross-run matching and `JSONL` recovery must all keep
/// them apart instead of folding both into one `f64`.
#[test]
fn out_of_range_integer_metrics_stay_distinct_and_recover_exactly() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let low = "{\"user_input\":18446744073709551616}";
    let high = "{\"user_input\":18446744073709551617}";
    let jsonl = format!(
        "{{\"hook\":\"before_agent_run\",\"observedAt\":\"{}\",\"metadata\":\
         {{\"sessionId\":\"s-1\",\"runId\":\"r-1\"}},\"metrics\":{{ \"user_input\" : \
         18446744073709551616 }}}}\n\
         {{\"hook\":\"before_agent_run\",\"observedAt\":\"{}\",\"metadata\":\
         {{\"sessionId\":\"s-2\",\"runId\":\"r-2\"}},\"metrics\":{{ \"user_input\" : \
         18446744073709551617 }}}}\n",
        iso_of(now),
        iso_of(now),
    );
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[
            ("before_agent_run", now, "s-1", "r-1", low, None),
            ("before_agent_run", now, "s-2", "r-2", high, None),
        ],
        &jsonl,
        false,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(
        first.totals.observability.imported, 2,
        "both out-of-range payloads are distinct"
    );
    let conn = Connection::open(&observability_destination).unwrap();
    let stored: Vec<String> = conn
        .prepare("SELECT metrics_json FROM observability_events ORDER BY id")
        .unwrap()
        .query_map([], |row| row.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    assert_eq!(stored, [low, high]);

    // Recovery's copies spell the numbers differently (spacing) but carry
    // the same integers: both must match, not insert folded duplicates.
    let second = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), true),
    )
    .unwrap();
    assert_eq!(second.totals.observability.imported, 0);
    assert_eq!(second.totals.observability.duplicates_existing, 2);
    assert_eq!(observability_rows(&observability_destination).len(), 2);

    let third = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), true),
    )
    .unwrap();
    assert_eq!(third.totals.observability.imported, 0);
    assert_eq!(third.totals.observability.duplicates_existing, 2);
}

/// A `JSONL`-only event with out-of-range integers keeps its exact spelling
/// in the destination, so nothing is lost when the `SQLite` row is gone.
#[test]
fn recovered_out_of_range_integers_keep_their_spelling() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let jsonl = format!(
        "{{\"hook\":\"before_agent_run\",\"observedAt\":\"{}\",\"metadata\":\
         {{\"sessionId\":\"s-1\",\"runId\":\"r-1\"}},\"metrics\":{{\"user_input\":\
         18446744073709551616}}}}\n",
        iso_of(now),
    );
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(&source, 1001, &[], &jsonl, false);

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), true),
    )
    .unwrap();
    assert_eq!(report.totals.observability.imported, 1);
    let conn = Connection::open(&observability_destination).unwrap();
    let stored: String = conn
        .query_row("SELECT metrics_json FROM observability_events", [], |row| {
            row.get(0)
        })
        .unwrap();
    assert_eq!(stored, "{\"user_input\":18446744073709551616}");
}

// --- Review 6164653387: provenance lifetime and lossless identity ---

/// Returns whether a table or other schema object exists in `path`.
fn table_exists(path: &Path, table: &str) -> bool {
    let conn = Connection::open(path).unwrap();
    conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE name = ?1)",
        [table],
        |row| row.get::<_, bool>(0),
    )
    .unwrap()
}

/// A prune deletes the business row, so the provenance row that proved it
/// must go in the same statement. Otherwise a live writer that reuses the
/// freed `event_id`/rowid would inherit the old run's ownership and a later
/// rollback would delete the live row.
#[test]
#[allow(clippy::too_many_lines)] // One cohesive lifecycle: import, prune, replace, roll back.
fn pruned_rows_take_their_provenance_with_them() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now - 10.0 * DAY,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        true,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(30), false),
    )
    .unwrap();
    assert_eq!(report.totals.imported, 1);
    assert_eq!(report.totals.observability.imported, 1);
    assert_eq!(
        sqlite_count(&destination, "migrator_event_inserts"),
        2,
        "the security insert and the table's instance marker are proved before the prune"
    );
    assert_eq!(
        sqlite_count(&observability_destination, "migrator_observability_inserts"),
        2,
        "the observability insert and the table's instance marker are proved before the prune"
    );
    let old_observability_id =
        journal::load(&journal::journal_path(&destination)).unwrap()[0].observability_inserts[0].id;

    // The v2 repositories prune with a plain DELETE; both the business row
    // and its ownership evidence must go.
    let conn = Connection::open(&destination).unwrap();
    let pruned = SecurityEventRepository
        .prune(&conn, 1, current_epoch())
        .unwrap();
    assert_eq!(pruned, 1);
    let observability_conn = Connection::open(&observability_destination).unwrap();
    let pruned = ObservabilityEventRepository
        .prune(&observability_conn, 1, current_epoch())
        .unwrap();
    assert_eq!(pruned, 1);
    assert_eq!(
        sqlite_count(&destination, "migrator_event_inserts"),
        1,
        "the ownership row expires with the pruned security row; the instance marker stays"
    );
    assert_eq!(
        sqlite_count(&observability_destination, "migrator_observability_inserts"),
        1,
        "the ownership row expires with the pruned observability row; the instance marker stays"
    );

    // A live writer reuses the freed identities with unrelated content.
    let mut details = serde_json::Map::new();
    details.insert(
        "marker".to_owned(),
        serde_json::Value::String("replacement".to_owned()),
    );
    let mut event = SecurityEvent::new("sandbox_prehook", "exec", details);
    event.event_id = "e1".to_owned();
    event.timestamp = iso_of(current_epoch());
    event.pid = 4242;
    event.uid = fixture_uid(1001);
    assert!(
        SecurityEventRepository
            .insert_or_raise(&conn, &event)
            .unwrap()
    );
    let record = ObservabilityRecord::from_json_value(&serde_json::json!({
        "hook": "before_agent_run",
        "observedAt": iso_of(current_epoch()),
        "metadata": {"sessionId": "s-live", "runId": "r-live"},
        "metrics": {"user_input": "live row"},
    }))
    .unwrap();
    assert!(
        ObservabilityEventRepository
            .insert_or_raise(&observability_conn, &(record, fixture_uid(1001)))
            .unwrap()
    );
    assert_eq!(
        observability_conn.last_insert_rowid(),
        old_observability_id,
        "the live writer reuses the pruned row's id"
    );
    drop((conn, observability_conn));

    let rollback = import::rollback(&destination, Some(&report.run_id), false).unwrap();
    assert_eq!(
        rollback.runs[0].removed, 0,
        "the pruned row is already gone"
    );
    assert_eq!(
        rollback.runs[0].observability_removed, 0,
        "the pruned row is already gone"
    );
    assert_eq!(
        sqlite_count(&destination, "security_events"),
        1,
        "rollback must leave the live replacement event"
    );
    let conn = Connection::open(&destination).unwrap();
    let details: String = conn
        .query_row(
            "SELECT details FROM security_events WHERE event_id = 'e1'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert!(details.contains("replacement"), "{details}");
    assert_eq!(
        sqlite_count(&observability_destination, "observability_events"),
        1,
        "rollback must leave the live replacement observability row"
    );
    let conn = Connection::open(&observability_destination).unwrap();
    let session: String = conn
        .query_row("SELECT session_id FROM observability_events", [], |row| {
            row.get(0)
        })
        .unwrap();
    assert_eq!(session, "s-live");
}

/// Once a journal records an un-rolled-back transactional run, a missing
/// provenance table is lost evidence, not first use: apply and rollback must
/// refuse instead of recreating it and silently succeeding.
#[test]
fn a_lost_provenance_table_is_neither_recreated_nor_deleted_through() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        true,
    );
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();

    let conn = Connection::open(&destination).unwrap();
    conn.execute_batch("DROP TABLE migrator_event_inserts")
        .unwrap();
    drop(conn);
    let conn = Connection::open(&observability_destination).unwrap();
    conn.execute_batch("DROP TABLE migrator_observability_inserts")
        .unwrap();
    drop(conn);

    let err = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .expect_err("apply must refuse a destination that lost its provenance");
    assert!(err.to_string().contains("provenance"), "{err}");
    assert!(
        !table_exists(&destination, "migrator_event_inserts"),
        "apply must not recreate the lost table"
    );
    assert!(
        !table_exists(&observability_destination, "migrator_observability_inserts"),
        "apply must not recreate the lost table"
    );
    assert_eq!(sqlite_count(&destination, "security_events"), 1);
    assert_eq!(
        sqlite_count(&observability_destination, "observability_events"),
        1
    );
    assert_eq!(
        journal::load(&journal::journal_path(&destination))
            .unwrap()
            .len(),
        1,
        "the refused apply leaves no run of its own"
    );

    let err = import::rollback(&destination, Some(&first.run_id), false)
        .expect_err("rollback must refuse without provenance");
    assert!(err.to_string().contains("provenance"), "{err}");
    assert_eq!(
        sqlite_count(&destination, "security_events"),
        1,
        "nothing is deleted when ownership cannot be proved"
    );
    assert_eq!(
        sqlite_count(&observability_destination, "observability_events"),
        1
    );
    assert!(
        !journal::load(&journal::journal_path(&destination)).unwrap()[0].rolled_back,
        "a refused rollback must not mark the run"
    );
}

/// The v1 `SQLite` and `JSONL` writers emit the same metrics object with
/// different member orders; recovery must treat them as one event.
#[test]
fn reordered_metrics_members_are_one_event() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    let db_row = "{\"user_input\": \"list files\", \"model_id\": \"m-1\"}";
    let jsonl = format!(
        "{{\"hook\":\"before_agent_run\",\"observedAt\":\"{}\",\"metadata\":\
         {{\"sessionId\":\"s-1\",\"runId\":\"r-1\"}},\"metrics\":{{\"model_id\":\"m-1\",\
         \"user_input\":\"list files\"}}}}\n",
        iso_of(now),
    );
    seed_observability_source(
        &source,
        1001,
        &[("before_agent_run", now, "s-1", "r-1", db_row, None)],
        &jsonl,
        false,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), true),
    )
    .unwrap();
    assert_eq!(
        first.totals.observability.imported, 1,
        "the SQLite row is the only imported row"
    );
    assert_eq!(
        observability_rows(&observability_destination).len(),
        1,
        "the reordered JSONL copy must not become a second row"
    );

    let second = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), true),
    )
    .unwrap();
    assert_eq!(second.totals.observability.imported, 0);
    assert_eq!(
        observability_rows(&observability_destination).len(),
        1,
        "a rerun also sees one event"
    );
}

/// The `begin` line is written only after both stores are initialized, so a
/// failure between them leaves no run record and the first apply is simply
/// retried instead of being refused as a lost provenance generation.
#[test]
fn an_initialization_failure_leaves_the_first_apply_recoverable() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");
    // A directory where the observability store must be a database makes the
    // second store fail after the first one is already initialized.
    fs::create_dir_all(&observability_destination).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        true,
    );
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let journal_path = journal::journal_path(&destination);

    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .expect_err("the observability store cannot open");
    assert!(
        journal::load(&journal_path).unwrap().is_empty(),
        "a run that never reached its stores must not claim to have begun"
    );

    fs::remove_dir(&observability_destination).unwrap();
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .expect("the retried first apply initializes both stores");
    assert_eq!(report.totals.imported, 1);
    assert_eq!(report.totals.observability.imported, 1);
    assert_eq!(journal::load(&journal_path).unwrap().len(), 1);
}

/// The v2 writer repairs a lost business table with `CREATE TABLE IF NOT
/// EXISTS`, which leaves the independent provenance table behind but drops
/// the triggers binding it. A rebuilt table invalidates the recorded ids, so
/// rollback must refuse instead of deleting a live row that reused an id.
#[test]
fn a_rebuilt_business_table_invalidates_the_recorded_ownership() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        true,
    );
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(first.totals.imported, 1);

    // Rebuild the business table the way schema convergence does: the table
    // comes back, its triggers do not, and the provenance table survives.
    let conn = Connection::open(&destination).unwrap();
    let schema: String = conn
        .query_row(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'security_events'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    conn.execute_batch("DROP TABLE security_events").unwrap();
    conn.execute_batch(&schema).unwrap();
    let trigger_present: bool = conn
        .query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'trigger' \
             AND name = 'migrator_event_inserts_expire_delete')",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert!(
        !trigger_present,
        "rebuilding the table is what removes the trigger that preflight relies on"
    );
    let mut replacement = SecurityEvent::new("sandbox_prehook", "exec", serde_json::Map::new());
    replacement.event_id = "e1".to_owned();
    replacement.timestamp = iso_of(now);
    replacement.pid = 4242;
    replacement.uid = fixture_uid(1001);
    assert!(
        SecurityEventRepository
            .insert_or_raise(&conn, &replacement)
            .unwrap(),
        "the live writer reuses the rebuilt table"
    );
    drop(conn);

    // Verification must reach the same conclusion as rollback: the surviving
    // provenance table and a reused id cannot prove this run's ownership.
    let verified = import::verify(&destination, None).unwrap();
    assert_eq!(verified.runs.len(), 1);
    assert!(
        !verified.runs[0].provenance_verified,
        "a rebuilt table without its expiry triggers is unverified"
    );
    assert!(!verified.runs[0].ok);

    let err = import::rollback(&destination, Some(&first.run_id), false)
        .expect_err("a rebuilt table no longer proves which rows the run inserted");
    assert!(err.to_string().contains("trigger"), "{err}");
    assert_eq!(
        sqlite_count(&destination, "security_events"),
        1,
        "the live row survives the refused rollback"
    );
    assert_eq!(
        sqlite_count(&observability_destination, "observability_events"),
        1
    );
    assert!(
        !journal::load(&journal::journal_path(&destination)).unwrap()[0].rolled_back,
        "a refused rollback must not mark the run"
    );
}

/// A maintenance rename moves the expiry triggers with the business table.
/// Recreating the expected table name (the writer's schema repair) then
/// leaves the trigger names present but attached to the backup, so name-only
/// checks would trust stale provenance and delete unrelated live rows.
#[test]
#[allow(clippy::too_many_lines)] // Both streams' rename/repair evidence is checked in one scenario.
fn a_renamed_business_table_cannot_reuse_its_ownership_binding() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        true,
    );
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();
    assert_eq!(first.totals.imported, 1);
    assert_eq!(first.totals.observability.imported, 1);

    let security_conn = Connection::open(&destination).unwrap();
    let security_schema: String = security_conn
        .query_row(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'security_events'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    security_conn
        .execute_batch("ALTER TABLE security_events RENAME TO security_events_backup")
        .unwrap();
    security_conn.execute_batch(&security_schema).unwrap();

    let observability_conn = Connection::open(&observability_destination).unwrap();
    let observability_schema: String = observability_conn
        .query_row(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'observability_events'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    observability_conn
        .execute_batch("ALTER TABLE observability_events RENAME TO observability_events_backup")
        .unwrap();
    observability_conn
        .execute_batch(&observability_schema)
        .unwrap();

    for (conn, trigger, table) in [
        (
            &security_conn,
            "migrator_event_inserts_expire_delete",
            "security_events_backup",
        ),
        (
            &observability_conn,
            "migrator_observability_inserts_expire_delete",
            "observability_events_backup",
        ),
    ] {
        let attached: String = conn
            .query_row(
                "SELECT tbl_name FROM sqlite_master WHERE type = 'trigger' AND name = ?1",
                [trigger],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(attached, table, "the rename moves the trigger with it");
    }

    // The real writers repair the missing tables and insert unrelated rows
    // that reuse the imported ids.
    let mut details = serde_json::Map::new();
    details.insert(
        "marker".to_owned(),
        serde_json::Value::String("replacement".to_owned()),
    );
    let mut replacement = SecurityEvent::new("sandbox_prehook", "exec", details);
    replacement.event_id = "e1".to_owned();
    replacement.timestamp = iso_of(now);
    replacement.pid = 4242;
    replacement.uid = fixture_uid(1001);
    assert!(
        SecurityEventRepository
            .insert_or_raise(&security_conn, &replacement)
            .unwrap(),
        "the live writer reuses the repaired security table"
    );
    let record = ObservabilityRecord::from_json_value(&serde_json::json!({
        "hook": "before_agent_run",
        "observedAt": iso_of(now),
        "metadata": {"sessionId": "s-live", "runId": "r-live"},
        "metrics": {"user_input": "live row"},
    }))
    .unwrap();
    assert!(
        ObservabilityEventRepository
            .insert_or_raise(&observability_conn, &(record, fixture_uid(1001)))
            .unwrap(),
        "the live writer reuses the repaired observability table"
    );
    drop((security_conn, observability_conn));

    let verified = import::verify(&destination, None).unwrap();
    assert_eq!(verified.runs.len(), 1);
    assert!(
        !verified.runs[0].provenance_verified,
        "triggers attached to a renamed backup do not prove the live table"
    );
    assert!(!verified.runs[0].ok);

    let err = import::rollback(&destination, Some(&first.run_id), false)
        .expect_err("rename-then-repair must not make the replacement look owned");
    assert!(err.to_string().contains("trigger"), "{err}");
    assert_eq!(
        sqlite_count(&destination, "security_events"),
        1,
        "the live security replacement survives"
    );
    assert_eq!(
        sqlite_count(&observability_destination, "observability_events"),
        1,
        "the live observability replacement survives"
    );
    assert_eq!(
        sqlite_count(&destination, "security_events_backup"),
        1,
        "the imported row remains in the backup the rename created"
    );
    assert_eq!(
        sqlite_count(&observability_destination, "observability_events_backup"),
        1,
        "the imported observability row remains in the backup"
    );
    assert!(
        !journal::load(&journal::journal_path(&destination)).unwrap()[0].rolled_back,
        "a refused rollback must not mark the run"
    );
}

/// A second security database name in the same directory would share
/// `observability.db` and its provenance while getting a separate journal and
/// lock. The contract is one pair per directory, so the name is rejected.
#[test]
fn a_second_security_database_name_in_the_data_directory_is_rejected() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            now,
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        true,
    );
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .unwrap();

    let conflicting = home.path().join("dest/agent-sec.db");
    let err = import::apply(
        &scan_all(&options),
        &[],
        &conflicting,
        &apply_options(Some(30), Some(7), false),
    )
    .expect_err("a second security database name shares observability.db");
    assert!(err.to_string().contains("security-events.db"), "{err}");
    assert!(
        !conflicting.exists(),
        "the rejected destination must not be created"
    );
    assert!(!journal::journal_path(&conflicting).exists());
    assert!(
        import::rollback(&conflicting, None, true).is_err(),
        "rollback follows the same destination contract"
    );
}

/// A non-finite epoch passes the retention comparison and would serialize as
/// JSON `null`, making the whole journal unloadable. It is malformed input and
/// must be skipped before insertion, leaving earlier evidence readable.
#[test]
fn a_non_finite_observability_epoch_is_rejected_before_journaling() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(&source, 1001, &[], "", false);
    let source_db = source.join("observability.db");
    {
        let conn = Connection::open(&source_db).unwrap();
        conn.execute(
            "INSERT INTO observability_events (hook, observed_at, observed_at_epoch, \
             session_id, run_id, metrics_json, metadata_json) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            rusqlite::params![
                "before_agent_run",
                obs_iso_of(now),
                f64::INFINITY,
                "s-1",
                "r-1",
                "{\"user_input\":\"x\"}",
                metadata_of("s-1", "r-1"),
            ],
        )
        .unwrap();
    }
    make_old(&source_db);

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .expect("malformed input is reported, not fatal");
    assert_eq!(report.totals.observability.imported, 0);
    assert_eq!(report.totals.observability.malformed_sqlite, 1);
    assert_eq!(
        sqlite_count(&observability_destination, "observability_events"),
        0
    );

    let journal_path = journal::journal_path(&destination);
    let records = journal::load(&journal_path).expect("the journal stays readable");
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].observability_inserts, Vec::new());
    import::verify(&destination, None).expect("verification can read the run");
    import::rollback(&destination, Some(&report.run_id), false)
        .expect("rollback reaches an empty run");
}

/// A recovery line with a repeated member has no single meaning; it is
/// rejected as malformed instead of falling back to a typed re-serialization
/// that could change the record or lose precision.
#[test]
fn an_ambiguous_recovery_record_is_malformed_not_guessed() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    let jsonl = format!(
        "{{\"hook\":\"before_agent_run\",\"observedAt\":\"{}\",\"metadata\":\
         {{\"sessionId\":\"s-1\",\"runId\":\"r-1\"}},\"metrics\":{{\"user_input\":\"a\",\
         \"user_input\":\"b\"}}}}\n",
        iso_of(now),
    );
    seed_observability_source(&source, 1001, &[], &jsonl, false);

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), true),
    )
    .unwrap();
    assert_eq!(report.totals.observability.imported, 0);
    assert_eq!(report.totals.observability.malformed_jsonl, 1);
    assert_eq!(
        sqlite_count(&observability_destination, "observability_events"),
        0
    );
    journal::load(&journal::journal_path(&destination)).expect("the journal stays readable");
}

/// Leaves a trigger name bound to a renamed backup, the way a maintenance
/// rename followed by the writer's schema repair does. `CREATE TRIGGER IF NOT
/// EXISTS` will not touch it, so apply must validate the binding itself.
fn install_conflicting_security_triggers(conn: &Connection) {
    conn.execute_batch(
        "CREATE TABLE migrator_event_inserts (event_id TEXT PRIMARY KEY NOT NULL, \
         migration_run_id TEXT NOT NULL, owner_uid INTEGER NOT NULL) WITHOUT ROWID; \
         CREATE TABLE security_events_backup AS SELECT * FROM security_events; \
         CREATE TRIGGER migrator_event_inserts_expire_delete AFTER DELETE ON \
         security_events_backup BEGIN DELETE FROM migrator_event_inserts \
         WHERE event_id = old.event_id; END; \
         CREATE TRIGGER migrator_event_inserts_expire_update AFTER UPDATE ON \
         security_events_backup BEGIN DELETE FROM migrator_event_inserts \
         WHERE event_id = old.event_id; END;",
    )
    .unwrap();
}

fn install_conflicting_observability_triggers(conn: &Connection) {
    conn.execute_batch(
        "CREATE TABLE migrator_observability_inserts (id INTEGER PRIMARY KEY NOT NULL, \
         migration_run_id TEXT NOT NULL, owner_uid INTEGER NOT NULL, hook TEXT NOT NULL, \
         observed_at TEXT NOT NULL, observed_at_epoch REAL NOT NULL, session_id TEXT NOT NULL, \
         correlation_run_id TEXT NOT NULL, metrics_json TEXT NOT NULL, \
         metadata_json TEXT NOT NULL, call_id TEXT, tool_call_id TEXT); \
         CREATE TABLE observability_events_backup AS SELECT * FROM observability_events; \
         CREATE TRIGGER migrator_observability_inserts_expire_delete AFTER DELETE ON \
         observability_events_backup BEGIN DELETE FROM migrator_observability_inserts \
         WHERE id = old.id; END; \
         CREATE TRIGGER migrator_observability_inserts_expire_update AFTER UPDATE ON \
         observability_events_backup BEGIN DELETE FROM migrator_observability_inserts \
         WHERE id = old.id; END;",
    )
    .unwrap();
}

/// A fresh destination (no journaled run, so the read-only preflight is
/// skipped) whose trigger names already belong to a renamed backup must not
/// begin a run it could never verify or roll back.
fn assert_apply_refuses_conflicting_provenance(security: bool, observability: bool) {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let observability_destination = home.path().join("dest/observability.db");

    let security_conn = Connection::open(&destination).unwrap();
    security_conn.execute_batch(SEC_V1_SCHEMA).unwrap();
    security_conn
        .pragma_update(None, "user_version", 3)
        .unwrap();
    if security {
        install_conflicting_security_triggers(&security_conn);
    }
    drop(security_conn);

    let observability_conn = Connection::open(&observability_destination).unwrap();
    observability_conn.execute_batch(OBS_V1_SCHEMA).unwrap();
    observability_conn
        .pragma_update(None, "user_version", 1)
        .unwrap();
    if observability {
        install_conflicting_observability_triggers(&observability_conn);
    }
    drop(observability_conn);

    let source = home.path().join("a/.agent-sec-core");
    seed_observability_source(
        &source,
        1001,
        &[(
            "before_agent_run",
            current_epoch(),
            "s-1",
            "r-1",
            "{\"user_input\":\"x\"}",
            None,
        )],
        "",
        true,
    );
    let options = discovery_for(&destination, std::slice::from_ref(&source));

    let err = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30), Some(7), false),
    )
    .expect_err("a conflicting provenance trigger must refuse the apply");
    assert!(err.to_string().contains("trigger"), "{err}");
    assert!(
        journal::load(&journal::journal_path(&destination))
            .unwrap()
            .is_empty(),
        "the refused apply records no run"
    );
    assert_eq!(sqlite_count(&destination, "security_events"), 0);
    assert_eq!(
        sqlite_count(&observability_destination, "observability_events"),
        0
    );
}

#[test]
fn apply_refuses_security_triggers_bound_to_a_renamed_backup() {
    assert_apply_refuses_conflicting_provenance(true, false);
}

/// The observability store is validated independently: an intact security
/// store must not mask a conflicting observability trigger binding.
#[test]
fn apply_refuses_observability_triggers_bound_to_a_renamed_backup() {
    assert_apply_refuses_conflicting_provenance(false, true);
}
