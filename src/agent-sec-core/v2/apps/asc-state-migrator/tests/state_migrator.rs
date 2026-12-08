//! End-to-end tests of the state migrator over real source directories and a
//! real destination store.
//!
//! Fixtures own their files as the requested uid when the suite runs as root
//! and as the current user otherwise, so the suite also passes at an
//! unprivileged uid; only the two-owner scenario genuinely needs root.
//! Source databases are seeded with the v1 table contract, including an
//! older revision without the correlation columns.

use std::fs;
use std::os::unix::fs::{MetadataExt, PermissionsExt, chown};
use std::path::{Path, PathBuf};

use asc_security_events::SecurityEvent;
use asc_sqlite_kernel::current_epoch;
use asc_state_migrator::discovery::{DiscoveryOptions, OwnerMap};
use asc_state_migrator::error::MigratorError;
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

fn full_v1_schema() -> String {
    "CREATE TABLE security_events (event_id TEXT NOT NULL PRIMARY KEY, event_type TEXT NOT \
     NULL, category TEXT NOT NULL, result TEXT NOT NULL DEFAULT 'succeeded', timestamp TEXT \
     NOT NULL, timestamp_epoch FLOAT NOT NULL, trace_id TEXT NOT NULL DEFAULT '', pid INTEGER \
     NOT NULL, uid INTEGER NOT NULL, session_id TEXT, run_id TEXT, call_id TEXT, tool_call_id \
     TEXT, verdict TEXT, details TEXT NOT NULL)"
        .to_owned()
}

fn old_v1_schema() -> String {
    "CREATE TABLE security_events (event_id TEXT NOT NULL PRIMARY KEY, event_type TEXT NOT \
     NULL, category TEXT NOT NULL, result TEXT NOT NULL DEFAULT 'succeeded', timestamp TEXT \
     NOT NULL, timestamp_epoch FLOAT NOT NULL, pid INTEGER NOT NULL, uid INTEGER NOT NULL, \
     details TEXT NOT NULL)"
        .to_owned()
}

fn iso_of(epoch: f64) -> String {
    asc_security_events::timestamp::epoch_to_utc_iso(epoch).unwrap()
}

fn insert_source_row(conn: &Connection, id: &str, epoch: f64, recorded_uid: i64) {
    conn.execute(
        "INSERT INTO security_events (event_id, event_type, category, result, timestamp, \
         timestamp_epoch, trace_id, pid, uid, session_id, run_id, call_id, tool_call_id, \
         verdict, details) VALUES (?1, 'sandbox_prehook', 'exec', 'succeeded', ?2, ?3, '', \
         4242, ?4, NULL, NULL, NULL, NULL, NULL, '{\"k\": \"v\"}')",
        rusqlite::params![id, iso_of(epoch), epoch, recorded_uid],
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

/// Seeds one v1 source directory owned by `uid`.
fn seed_source(
    dir: &Path,
    uid: u32,
    db_rows: &[(&str, f64, i64)],
    jsonl_events: &[SecurityEvent],
    old_schema: bool,
) {
    let uid = fixture_uid(uid);
    fs::create_dir_all(dir).unwrap();
    let db = dir.join("security-events.db");
    let conn = Connection::open(&db).unwrap();
    let schema = if old_schema {
        old_v1_schema()
    } else {
        full_v1_schema()
    };
    conn.execute_batch(&schema).unwrap();
    conn.pragma_update(None, "user_version", if old_schema { 2 } else { 3 })
        .unwrap();
    for (id, epoch, recorded_uid) in db_rows {
        if old_schema {
            conn.execute(
                "INSERT INTO security_events (event_id, event_type, category, result, \
                 timestamp, timestamp_epoch, pid, uid, details) VALUES (?1, 'sandbox_prehook', \
                 'exec', 'succeeded', ?2, ?3, 4242, ?4, '{\"k\": \"v\"}')",
                rusqlite::params![id, iso_of(*epoch), epoch, recorded_uid],
            )
            .unwrap();
        } else {
            insert_source_row(&conn, id, *epoch, *recorded_uid);
        }
    }
    drop(conn);

    if !jsonl_events.is_empty() {
        let jsonl = dir.join("security-events.jsonl");
        let mut content = String::new();
        for event in jsonl_events {
            content.push_str(&serde_json::to_string(event).unwrap());
            content.push('\n');
        }
        fs::write(&jsonl, content).unwrap();
    }

    for entry in fs::read_dir(dir).unwrap().flatten() {
        let path = entry.path();
        chown(&path, Some(uid), None).unwrap();
        make_old(&path);
    }
    chown(dir, Some(uid), None).unwrap();
    make_old(dir);
}

fn jsonl_event(id: &str, epoch: f64, recorded_uid: u32) -> SecurityEvent {
    let mut event = SecurityEvent::new("sandbox_prehook", "exec", serde_json::Map::new());
    id.clone_into(&mut event.event_id);
    event.timestamp = iso_of(epoch);
    event.pid = 4242;
    event.uid = recorded_uid;
    event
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

/// Discovery with explicit owners, mirroring production `--map-owner`: the
/// mapped uid becomes the verified owner, so a same-id/different-owner
/// scenario stays testable at an unprivileged uid.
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

fn apply_options(retention_days: Option<u32>) -> ApplyOptions {
    ApplyOptions {
        retention_days,
        jsonl_recovery: true,
        observability_retention_days: Some(7),
        observability_jsonl_recovery: false,
        now_epoch: current_epoch(),
    }
}

fn destination_row_uids(destination: &Path) -> Vec<(String, i64)> {
    let conn = Connection::open(destination).unwrap();
    conn.prepare("SELECT event_id, uid FROM security_events ORDER BY event_id")
        .unwrap()
        .query_map([], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?))
        })
        .unwrap()
        .collect::<Result<Vec<_>, _>>()
        .unwrap()
}

/// Adds one row to an already-seeded v1 database and re-homes the streams to
/// the fixture owner, keeping later force-scans valid.
fn add_source_row(dir: &Path, owner: u32, id: &str, epoch: f64) {
    let uid = fixture_uid(owner);
    let conn = Connection::open(dir.join("security-events.db")).unwrap();
    insert_source_row(&conn, id, epoch, i64::from(uid));
    drop(conn);
    for entry in fs::read_dir(dir).unwrap().flatten() {
        let path = entry.path();
        chown(&path, Some(uid), None).unwrap();
        make_old(&path);
    }
}

/// Appends one pre-provenance run record, the format journals written before
/// tagged lines and provenance existed used.
fn append_legacy_record(destination: &Path, run_id: &str, event_id: &str) {
    let iso = iso_of(current_epoch());
    let record = serde_json::json!({
        "run_id": run_id,
        "started_at": iso,
        "finished_at": iso,
        "destination": destination.display().to_string(),
        "retention_days": null,
        "sources": [],
        "totals": {
            "imported": 1,
            "duplicates_existing": 0,
            "duplicates_cross_source": 0,
            "retention_skipped": 0,
            "uid_conflicts": 0,
            "malformed_jsonl": 0
        },
        "imported_event_ids": [event_id],
        "rolled_back": false,
        "rolled_back_at": null
    });
    let path = journal::journal_path(destination);
    let mut content = fs::read_to_string(&path).unwrap_or_default();
    content.push_str(&serde_json::to_string(&record).unwrap());
    content.push('\n');
    fs::write(&path, content).unwrap();
}

/// Appends an unfinished (no trailing newline) batch line, the shape a crash
/// mid-append leaves.
fn append_torn_tail(destination: &Path, run_id: &str) {
    let path = journal::journal_path(destination);
    let mut content = fs::read_to_string(&path).unwrap();
    content.push_str(r#"{"kind":"security_batch","run_id":""#);
    content.push_str(run_id);
    content.push_str(r#""events":[{"event_id":"x"#);
    fs::write(&path, content).unwrap();
}

#[test]
fn apply_imports_under_the_verified_owner_and_journals_the_run() {
    // This scenario needs two distinct owning uids, which only root can
    // create; at an unprivileged uid it is skipped rather than panicked.
    if !is_root() {
        eprintln!("skipped: needs two distinct owning uids, which only root can create");
        return;
    }
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source_a = home.path().join("alice/.agent-sec-core");
    seed_source(
        &source_a,
        1001,
        &[("a1", now, 1001), ("a2", now, 9999)],
        &[],
        false,
    );
    let source_b = home.path().join("bob/.agent-sec-core");
    seed_source(&source_b, 1002, &[("b1", now, 1002)], &[], false);

    let options = discovery_for(&destination, &[source_a.clone(), source_b.clone()]);
    let scans = scan_all(&options);
    assert_eq!(scans.len(), 2);

    let report = import::apply(&scans, &[], &destination, &apply_options(Some(30))).unwrap();
    assert_eq!(report.totals.imported, 3);
    assert_eq!(report.totals.uid_conflicts, 1, "a2 records uid 9999");

    let rows = destination_row_uids(&destination);
    assert_eq!(rows.len(), 3);
    for (id, uid) in &rows {
        let expected = if id.starts_with('a') { 1001 } else { 1002 };
        assert_eq!(*uid, expected, "row {id} must carry the verified owner");
    }

    // Sources are untouched and the journal verifies.
    let records = journal::load(&journal::journal_path(&destination)).unwrap();
    assert_eq!(records.len(), 1);
    assert_eq!(records[0].run_id, report.run_id);
    assert_eq!(records[0].event_inserts.len(), 3);
    let verification = import::verify(&destination, None).unwrap();
    assert!(
        verification.runs.iter().all(|run| run.ok),
        "{verification:?}"
    );
    assert_eq!(verification.quick_check, "ok");
}

#[test]
fn apply_deduplicates_by_event_id_across_sources_and_reruns() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source_a = home.path().join("a/.agent-sec-core");
    seed_source(
        &source_a,
        1001,
        &[("shared", now, 1001), ("only-a", now, 1001)],
        &[],
        false,
    );
    let source_b = home.path().join("b/.agent-sec-core");
    seed_source(
        &source_b,
        1002,
        &[("shared", now, 1002), ("only-b", now, 1002)],
        &[],
        false,
    );

    let options = discovery_for(&destination, &[source_a.clone(), source_b.clone()]);
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(first.totals.imported, 3, "three distinct ids");
    assert_eq!(
        first.totals.duplicates_cross_source, 1,
        "the second source's 'shared' is a cross-source duplicate"
    );

    let second = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(second.totals.imported, 0, "the rerun imports nothing");
    assert_eq!(second.totals.duplicates_existing, 3);

    let records = journal::load(&journal::journal_path(&destination)).unwrap();
    assert_eq!(records.len(), 2);

    let rollback = import::rollback(&destination, None, true).unwrap();
    assert_eq!(rollback.runs.len(), 2);
    assert!(
        destination_row_uids(&destination).is_empty(),
        "everything is gone"
    );
    for source in [&source_a, &source_b] {
        assert!(
            source.join("security-events.db").exists(),
            "rollback never touches sources"
        );
        let uid = fs::metadata(source.join("security-events.db"))
            .unwrap()
            .uid();
        assert!(
            uid == fixture_uid(1001) || uid == fixture_uid(1002),
            "source ownership unchanged"
        );
    }
}

#[test]
fn apply_fills_jsonl_gaps_and_tolerates_malformed_lines() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    let in_both = jsonl_event("in-both", now, 1001);
    let jsonl_only = jsonl_event("jsonl-only", now, 1001);
    seed_source(
        &source,
        1001,
        &[("in-both", now, 1001)],
        &[in_both.clone(), jsonl_only.clone()],
        false,
    );
    // A crash-truncated tail must not stop the recovery pass.
    let jsonl = source.join("security-events.jsonl");
    fs::write(
        &jsonl,
        format!(
            "{}\n{}\n{{\"broken\": \n",
            serde_json::to_string(&in_both).unwrap(),
            serde_json::to_string(&jsonl_only).unwrap()
        ),
    )
    .unwrap();
    chown(&jsonl, Some(fixture_uid(1001)), None).unwrap();
    make_old(&jsonl);

    let options = discovery_for(&destination, &[source]);
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(report.totals.imported, 2, "db row + jsonl gap");
    assert_eq!(report.totals.malformed_jsonl, 1);
    let ids: Vec<String> = destination_row_uids(&destination)
        .into_iter()
        .map(|(id, _)| id)
        .collect();
    assert!(ids.contains(&"jsonl-only".to_owned()));
}

#[test]
fn retention_cuts_at_import_time_and_can_be_disabled() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(
        &source,
        1001,
        &[("old", now - 40.0 * DAY, 1001), ("fresh", now, 1001)],
        &[],
        false,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let with_cutoff = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(with_cutoff.totals.imported, 1);
    assert_eq!(with_cutoff.totals.retention_skipped, 1);

    let without_cutoff =
        import::apply(&scan_all(&options), &[], &destination, &apply_options(None)).unwrap();
    assert_eq!(without_cutoff.totals.imported, 1, "the old row imports now");
    assert_eq!(without_cutoff.totals.retention_skipped, 0);
    assert_eq!(destination_row_uids(&destination).len(), 2);
}

#[test]
fn recent_source_writes_are_refused_without_force() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);
    // Re-write the db so its mtime is right now.
    fs::write(
        source.join("security-events.db"),
        fs::read(source.join("security-events.db")).unwrap(),
    )
    .unwrap();

    let options = discovery_for(&destination, &[source]);
    let (scans, rejected, _) = import::scan_sources(&options, false, 300, current_epoch(), true);
    assert!(scans.is_empty());
    assert_eq!(rejected.len(), 1);
    assert!(
        rejected[0].reason.contains("--force"),
        "the remedy must be in the message: {}",
        rejected[0].reason
    );

    let (forced, _, _) = import::scan_sources(&options, true, 300, current_epoch(), true);
    assert_eq!(forced.len(), 1, "--force accepts the fresh source");
}

#[test]
fn world_writable_and_hardlinked_stream_files_are_rejected() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);

    let db = source.join("security-events.db");
    let mut perms = fs::metadata(&db).unwrap().permissions();
    perms.set_mode(0o666);
    fs::set_permissions(&db, perms).unwrap();

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let (scans, rejected, _) = import::scan_sources(&options, true, 300, current_epoch(), true);
    assert!(scans.is_empty());
    assert!(rejected[0].reason.contains("world-writable"));

    // Repair the mode, then add a hard link.
    fs::set_permissions(&db, fs::Permissions::from_mode(0o600)).unwrap();
    fs::hard_link(&db, home.path().join("hardlink.db")).unwrap();

    let (scans, rejected, _) = import::scan_sources(&options, true, 300, current_epoch(), true);
    assert!(scans.is_empty());
    assert!(rejected[0].reason.contains("hard links"));
}

#[test]
fn the_destination_directory_is_never_a_source() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let options = DiscoveryOptions {
        explicit: vec![destination.parent().unwrap().to_path_buf()],
        owner_map: OwnerMap::default(),
        homes_root: Some(home.path().to_path_buf()),
        tmp_root: None,
        destination_dir: destination.parent().unwrap().to_path_buf(),
    };
    let discovery = asc_state_migrator::discovery::discover(&options);
    assert!(discovery.sources.is_empty());
    assert_eq!(
        discovery.system_owned.len(),
        1,
        "the destination is skipped"
    );
}

#[test]
fn admin_owner_mapping_overrides_directory_ownership() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);

    let options = DiscoveryOptions {
        explicit: vec![source.clone()],
        owner_map: OwnerMap::parse(&[format!("{}=2000", source.display())]).unwrap(),
        homes_root: None,
        tmp_root: None,
        destination_dir: destination.parent().unwrap().to_path_buf(),
    };
    let scans = scan_all(&options);
    assert_eq!(scans[0].owner_uid, 2000);
    assert!(scans[0].admin_mapped);

    let report = import::apply(&scans, &[], &destination, &apply_options(Some(30))).unwrap();
    assert_eq!(
        report.totals.uid_conflicts, 1,
        "recorded 1001 vs mapped 2000"
    );
    assert_eq!(destination_row_uids(&destination)[0].1, 2000);
}

#[test]
fn older_revisions_import_with_null_correlation_columns() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("rev2", now, 1001)], &[], true);

    let options = discovery_for(&destination, &[source]);
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(report.totals.imported, 1);

    let conn = Connection::open(&destination).unwrap();
    let (session_id, verdict, details): (Option<String>, Option<String>, String) = conn
        .query_row(
            "SELECT session_id, verdict, details FROM security_events WHERE event_id = 'rev2'",
            [],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .unwrap();
    assert_eq!(session_id, None);
    assert_eq!(verdict, None);
    assert_eq!(details, "{\"k\": \"v\"}", "details move verbatim");
}

#[test]
fn rollback_is_exact_once_per_run_and_reports_unknown_ids() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);

    let options = discovery_for(&destination, &[source]);
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(destination_row_uids(&destination).len(), 1);

    import::rollback(&destination, Some(&report.run_id), false).unwrap();
    assert!(
        destination_row_uids(&destination).is_empty(),
        "rollback must leave no rows behind"
    );

    match import::rollback(&destination, Some(&report.run_id), false) {
        Err(MigratorError::AlreadyRolledBack(id)) => assert_eq!(id, report.run_id),
        other => panic!("expected AlreadyRolledBack, got {other:?}"),
    }
    match import::rollback(&destination, Some("does-not-exist"), false) {
        Err(MigratorError::RunNotFound(id)) => assert_eq!(id, "does-not-exist"),
        other => panic!("expected RunNotFound, got {other:?}"),
    }
    assert!(import::rollback(&destination, None, false).is_err());
}

#[test]
fn verify_detects_rows_that_vanished_after_the_run() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(
        &source,
        1001,
        &[("e1", now, 1001), ("e2", now, 1001)],
        &[],
        false,
    );

    let options = discovery_for(&destination, &[source]);
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();

    let conn = Connection::open(&destination).unwrap();
    conn.execute("DELETE FROM security_events WHERE event_id = 'e1'", [])
        .unwrap();
    drop(conn);

    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(verification.runs.len(), 1);
    assert!(
        !verification.runs[0].ok,
        "the vanished row must be reported"
    );
    assert_eq!(verification.runs[0].present, 1);
    assert_eq!(verification.runs[0].expected_present, 2);
}

#[test]
fn plan_counts_without_touching_the_destination() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);

    let options = discovery_for(&destination, &[source]);
    let report = import::plan(&options, &destination, Some(30), true, 300, true).unwrap();
    assert_eq!(report.sources.len(), 1);
    assert_eq!(report.sources[0].sqlite_rows, Some(1));
    assert!(!destination.exists(), "plan never creates the destination");
}

#[test]
fn apply_creates_and_converges_a_missing_destination() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("brand/new/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);

    let options = discovery_for(&destination, &[source]);
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(report.totals.imported, 1);
    assert!(destination.exists());
    let dir_mode = fs::metadata(destination.parent().unwrap())
        .unwrap()
        .permissions()
        .mode()
        & 0o777;
    assert_eq!(dir_mode, 0o700, "the created destination dir is private");
}

fn verify_cli(destination: &Path) -> asc_state_migrator::cli::Cli {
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
fn verify_needs_an_existing_destination_and_creates_nothing() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    match asc_state_migrator::run(&verify_cli(&destination)) {
        Err(MigratorError::DestinationUnusable { path, reason }) => {
            assert!(path.ends_with("security-events.db"), "got {path}");
            assert!(reason.contains("does not exist"), "got {reason}");
        }
        other => panic!("expected DestinationUnusable, got {other:?}"),
    }
    assert!(
        !destination.parent().unwrap().exists(),
        "verify is read-only: neither the database nor its directory may appear"
    );
}

#[test]
fn verify_fails_the_exit_status_when_quick_check_reports_corruption() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);

    let options = discovery_for(&destination, &[source]);
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();

    // A rogue table on its own page lets quick_check fail while every
    // security_events page stays intact, so only the integrity verdict can
    // fail the command.
    let conn = Connection::open(&destination).unwrap();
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
        let conn = Connection::open(&destination).unwrap();
        let raw: i64 = conn
            .query_row("PRAGMA page_size", [], |row| row.get(0))
            .unwrap();
        usize::try_from(raw).unwrap()
    };
    let mut bytes = fs::read(&destination).unwrap();
    let root_page = usize::try_from(root).unwrap();
    let offset = root_page.saturating_sub(1).saturating_mul(page_size);
    // An invalid b-tree page type: quick_check reports it, queries that do
    // not touch the page still succeed.
    bytes[offset] = 0;
    fs::write(&destination, bytes).unwrap();

    let verification = import::verify(&destination, None).unwrap();
    assert_ne!(
        verification.quick_check, "ok",
        "the corrupted page must be reported"
    );
    assert!(
        verification.runs.iter().all(|run| run.ok),
        "the journaled rows are still present: {:?}",
        verification.runs
    );

    match asc_state_migrator::run(&verify_cli(&destination)) {
        Err(MigratorError::Usage(message)) => {
            assert!(
                message.contains("integrity"),
                "the quick_check verdict must fail the command, got {message}"
            );
        }
        other => panic!("expected Usage error, got {other:?}"),
    }
}

#[test]
fn verify_reports_sources_that_grew_in_place_after_the_run() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();

    // An in-place append keeps dev/ino but grows the file and bumps mtime.
    let source_db = source.join("security-events.db");
    let before = fs::symlink_metadata(&source_db).unwrap();
    {
        use std::io::Write as _;
        let mut file = fs::OpenOptions::new()
            .append(true)
            .open(&source_db)
            .unwrap();
        file.write_all(&[0u8; 16]).unwrap();
    }
    let after = fs::symlink_metadata(&source_db).unwrap();
    assert_eq!(before.dev(), after.dev());
    assert_eq!(before.ino(), after.ino());
    assert!(after.size() > before.size());

    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(verification.runs.len(), 1);
    assert!(
        verification.runs[0].sources[0]
            .sqlite_unchanged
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
fn bare_verify_checks_the_latest_run_only() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(
        &source,
        1001,
        &[("e1", now, 1001), ("e2", now, 1001)],
        &[],
        false,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(first.totals.imported, 2);

    // Rescan after removing e2 and adding e3: the second run's responsibility
    // set is {e1, e3} — it never covers e2.
    let conn = Connection::open(source.join("security-events.db")).unwrap();
    conn.execute("DELETE FROM security_events WHERE event_id = 'e2'", [])
        .unwrap();
    conn.execute(
        "INSERT INTO security_events (event_id, event_type, category, result, timestamp, \
         timestamp_epoch, trace_id, pid, uid, session_id, run_id, call_id, tool_call_id, \
         verdict, details) VALUES ('e3', 'sandbox_prehook', 'exec', 'succeeded', ?1, ?2, '', \
         4242, 1001, NULL, NULL, NULL, NULL, NULL, '{\"k\": \"v\"}')",
        rusqlite::params![iso_of(now), now],
    )
    .unwrap();
    drop(conn);
    make_old(&source.join("security-events.db"));

    let second = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(second.totals.imported, 1, "only e3 is new");

    // Break the first run only: e2 is absent from the second run's set.
    let conn = Connection::open(&destination).unwrap();
    conn.execute("DELETE FROM security_events WHERE event_id = 'e2'", [])
        .unwrap();
    drop(conn);

    let records = journal::load(&journal::journal_path(&destination)).unwrap();
    assert_eq!(records.len(), 2);

    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(
        verification.runs.len(),
        1,
        "a bare verify selects the most recent run"
    );
    assert_eq!(verification.runs[0].run_id, second.run_id);
    assert!(verification.runs[0].ok, "the latest run is intact");

    asc_state_migrator::run(&verify_cli(&destination)).unwrap();

    // The older run is still reachable — and still broken.
    let older = import::verify(&destination, Some(&first.run_id)).unwrap();
    assert!(!older.runs[0].ok, "run 1 lost e2");
}

#[test]
fn apply_reports_discovery_rejections_it_skipped() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let homes = home.path().join("homes");
    let alice = homes.join("alice/.agent-sec-core");
    let bob = homes.join("bob/.agent-sec-core");
    seed_source(&alice, 1001, &[("a1", now, 1001)], &[], false);
    seed_source(&bob, 1002, &[("b1", now, 1002)], &[], false);
    // bob's stream is world-writable: discovery still finds the directory,
    // validation rejects it, and neither path is in the explicit list.
    let db = bob.join("security-events.db");
    let mut mode = fs::metadata(&db).unwrap().permissions();
    mode.set_mode(0o666);
    fs::set_permissions(&db, mode).unwrap();

    let options = DiscoveryOptions {
        explicit: Vec::new(),
        owner_map: OwnerMap::default(),
        homes_root: Some(homes.clone()),
        tmp_root: None,
        destination_dir: destination.parent().unwrap().to_path_buf(),
    };
    let (scans, rejected, _) = import::scan_sources(&options, false, 300, current_epoch(), true);
    assert_eq!(scans.len(), 1, "alice scans");
    assert_eq!(rejected.len(), 1, "bob is rejected: {rejected:?}");

    let report = import::apply(&scans, &rejected, &destination, &apply_options(Some(30))).unwrap();
    assert_eq!(report.totals.imported, 1);
    assert_eq!(report.rejected.len(), 1, "the skipped source is reported");
    assert!(report.rejected[0].0.ends_with("bob/.agent-sec-core"));
    assert!(
        report.rejected[0].1.contains("world-writable"),
        "{}",
        report.rejected[0].1
    );
    let rendered = asc_state_migrator::report::render_apply(&report);
    assert!(rendered.contains("rejected"), "{rendered}");
    assert!(rendered.contains("world-writable"), "{rendered}");
}

#[test]
fn a_fresh_wal_sidecar_marks_the_source_live() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);
    // v1 commits land in `-wal`: the main database stays untouched while
    // the sidecar carries the writer's fresh timestamp.
    let wal = source.join("security-events.db-wal");
    fs::write(&wal, b"fresh writer evidence").unwrap();
    // v1 writes the sidecar as the directory's owner; the scan holds every
    // stream file it reads to that same ownership contract.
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
fn apply_reads_the_validated_database_not_a_replacement() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("legit", now, 1001)], &[], false);

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let scans = scan_all(&options);

    // Between validation and the import passes the directory owner replaces
    // the validated database wholesale. The replacement even fails the
    // per-file checks (world-writable, foreign rows) on purpose: the import
    // must read the object that passed validation, not the path's new
    // tenant.
    let replacement = home.path().join("replacement.db");
    {
        let conn = Connection::open(&replacement).unwrap();
        conn.execute_batch(&full_v1_schema()).unwrap();
        conn.pragma_update(None, "user_version", 3).unwrap();
        insert_source_row(&conn, "swapped-in", now, 4242);
    }
    fs::set_permissions(&replacement, fs::Permissions::from_mode(0o666)).unwrap();
    fs::rename(&replacement, source.join("security-events.db")).unwrap();

    let report = import::apply(&scans, &[], &destination, &apply_options(Some(30))).unwrap();
    assert_eq!(report.totals.imported, 1);

    let rows = destination_row_uids(&destination);
    assert_eq!(
        rows,
        vec![("legit".to_owned(), i64::from(fixture_uid(1001)))],
        "the import must read the validated database, not the replacement"
    );
}

#[test]
fn jsonl_recovery_reads_the_validated_log_not_a_replacement() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(
        &source,
        1001,
        &[("db-row", now, 1001)],
        &[jsonl_event("jsonl-row", now, 1001)],
        false,
    );

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let scans = scan_all(&options);

    // Same race on the recovery stream: after validation the main log is
    // replaced by a symlink to another user's data, which a pathname open
    // would follow.
    let victim = home.path().join("victim.jsonl");
    fs::write(
        &victim,
        serde_json::to_string(&jsonl_event("swapped-jsonl", now, 4242)).unwrap() + "\n",
    )
    .unwrap();
    let log = source.join("security-events.jsonl");
    fs::remove_file(&log).unwrap();
    std::os::unix::fs::symlink(&victim, &log).unwrap();

    let report = import::apply(&scans, &[], &destination, &apply_options(Some(30))).unwrap();
    assert_eq!(report.totals.imported, 2);

    let rows = destination_row_uids(&destination);
    let ids: Vec<&str> = rows.iter().map(|(id, _)| id.as_str()).collect();
    assert!(ids.contains(&"db-row"));
    assert!(ids.contains(&"jsonl-row"));
    assert!(
        !ids.contains(&"swapped-jsonl"),
        "recovery must read the validated log, not the replacement: {rows:?}"
    );
}

#[test]
fn a_symlinked_stream_is_refused_at_scan_time() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);

    // A symlink cannot be smuggled past the descriptor open: O_NOFOLLOW
    // fails the open itself instead of following the link.
    let real = home.path().join("real.db");
    fs::rename(source.join("security-events.db"), &real).unwrap();
    std::os::unix::fs::symlink(&real, source.join("security-events.db")).unwrap();

    let options = discovery_for(&destination, &[source]);
    let (scans, rejected, _) = import::scan_sources(&options, true, 300, current_epoch(), true);
    assert!(scans.is_empty());
    assert!(
        rejected[0].reason.contains("symlink"),
        "the rejection must name the symlink: {}",
        rejected[0].reason
    );
}

#[test]
fn wal_frames_of_a_crashed_writer_survive_the_snapshot() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("main", now, 1001)], &[], false);

    // A crashed v1 writer leaves un-checkpointed frames behind in `-wal`;
    // the migration must still see them through the validated snapshot.
    {
        let conn = Connection::open(source.join("security-events.db")).unwrap();
        let mode: String = conn
            .query_row("PRAGMA journal_mode=WAL", [], |row| row.get(0))
            .unwrap();
        assert_eq!(mode, "wal");
        insert_source_row(&conn, "wal-only", now, 1001);
        // No clean close: the connection never checkpoints.
        std::mem::forget(conn);
    }
    let wal = source.join("security-events.db-wal");
    assert!(wal.exists(), "the crashed writer leaves a sidecar");
    chown(&wal, Some(fixture_uid(1001)), None).unwrap();
    make_old(&wal);
    make_old(&source.join("security-events.db"));

    let options = discovery_for(&destination, &[source]);
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();

    let rows = destination_row_uids(&destination);
    let ids: Vec<&str> = rows.iter().map(|(id, _)| id.as_str()).collect();
    assert!(
        ids.contains(&"wal-only"),
        "WAL frames are import input and must survive the snapshot: {rows:?} \
         (imported {})",
        report.totals.imported
    );
}

// --- Codex re-review round 2 (commit 93eb69327): the five new findings ---

/// A pre-revision-3 source carries the verdict inside `details`; the
/// migration must backfill it instead of inserting `NULL` (the v1 schema
/// migration backfills the same way at upgrade time).
#[test]
fn a_pre_revision3_verdict_backfills_from_details() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[], &[], true);
    {
        let conn = Connection::open(source.join("security-events.db")).unwrap();
        conn.execute(
            "INSERT INTO security_events (event_id, event_type, category, result, timestamp, \
             timestamp_epoch, pid, uid, details) VALUES ('v1', 'sandbox_prehook', 'exec', \
             'succeeded', ?1, ?2, 4242, 1001, '{\"verdict\": \"deny\"}')",
            rusqlite::params![iso_of(now), now],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO security_events (event_id, event_type, category, result, timestamp, \
             timestamp_epoch, pid, uid, details) VALUES ('v2', 'sandbox_prehook', 'exec', \
             'succeeded', ?1, ?2, 4242, 1001, '{\"result\": {\"verdict\": \"allow\"}}')",
            rusqlite::params![iso_of(now), now],
        )
        .unwrap();
        drop(conn);
    }

    let options = discovery_for(&destination, &[source]);
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();

    let conn = Connection::open(&destination).unwrap();
    let verdict_of = |id: &str| {
        conn.query_row(
            "SELECT verdict FROM security_events WHERE event_id = ?1",
            [id],
            |row| row.get::<_, Option<String>>(0),
        )
        .unwrap()
    };
    assert_eq!(
        verdict_of("v1").as_deref(),
        Some("deny"),
        "a top-level details verdict must be backfilled"
    );
    assert_eq!(
        verdict_of("v2").as_deref(),
        Some("allow"),
        "a nested result.verdict must be backfilled"
    );
}

/// The journal sidecar must never be followed when it is a symlink: the
/// migrator runs as root, so a following append would write migration data
/// to an attacker-chosen target and skip the `0600` protection.
#[test]
fn a_symlinked_journal_is_refused() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();
    let target = home.path().join("attacker.log");
    fs::write(&target, "").unwrap();
    let sidecar = journal::journal_path(&destination);
    std::os::unix::fs::symlink(&target, &sidecar).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);

    let options = discovery_for(&destination, &[source]);
    let result = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    );

    match result {
        Err(MigratorError::Journal { .. }) => {}
        other => panic!("a symlinked journal must be refused, got {other:?}"),
    }
    let written = fs::read_to_string(&target).unwrap();
    assert!(
        written.is_empty(),
        "the symlink target must stay untouched: {written:?}"
    );
}

/// `--sqlite-only` must not let an unusable `JSONL` sidecar reject the whole
/// source: the scan has to skip the `JSONL` streams of the run.
#[test]
fn sqlite_only_scans_ignore_a_damaged_jsonl_stream() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);
    let foreign = home.path().join("foreign.jsonl");
    fs::write(&foreign, "{}\n").unwrap();
    std::os::unix::fs::symlink(&foreign, source.join("security-events.jsonl")).unwrap();

    let options = discovery_for(&destination, &[source]);
    let (scans, rejected, _) = import::scan_sources(&options, true, 300, current_epoch(), false);
    assert!(
        rejected.is_empty(),
        "a sqlite-only scan must skip the JSONL stream: {rejected:?}"
    );
    assert_eq!(scans.len(), 1, "the source itself stays usable");
    assert!(
        scans[0].jsonl.is_none(),
        "a sqlite-only scan must not open the JSONL stream"
    );
    assert!(scans[0].sqlite.is_some());

    let mut sqlite_only = apply_options(Some(30));
    sqlite_only.jsonl_recovery = false;
    import::apply(&scans, &[], &destination, &sqlite_only).unwrap();
    let ids: Vec<String> = destination_row_uids(&destination)
        .into_iter()
        .map(|(id, _)| id)
        .collect();
    assert_eq!(ids, ["e1"]);
}

/// Resolving the default destination must be a pure path decision: `plan`
/// and `verify` without `--destination` must not create (or chmod) the
/// daemon data directory. Driven through the real binary so the environment
/// override is set on a child process, not this one.
#[test]
fn a_default_destination_resolution_creates_nothing() {
    let home = tempfile::tempdir().unwrap();
    let data_dir = home.path().join("data-dir-must-not-exist");
    let output = std::process::Command::new(env!("CARGO_BIN_EXE_asc-state-migrator"))
        .env("AGENT_SEC_DATA_DIR", &data_dir)
        .arg("plan")
        .output()
        .expect("the migrator binary runs");

    assert!(
        !data_dir.exists(),
        "a read-only command must not create the data directory (exit {}, stderr {:?})",
        output.status,
        String::from_utf8_lossy(&output.stderr)
    );
}

/// A post-run writer that commits only to the `WAL` keeps the main database
/// byte-identical, so the run must journal (and verify) the `WAL` identity
/// it snapshotted, or the source wrongly reports as unchanged.
#[test]
fn a_wal_only_append_after_the_run_reports_drift() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("main", now, 1001)], &[], false);
    {
        let conn = Connection::open(source.join("security-events.db")).unwrap();
        let mode: String = conn
            .query_row("PRAGMA journal_mode=WAL", [], |row| row.get(0))
            .unwrap();
        assert_eq!(mode, "wal");
        insert_source_row(&conn, "wal-only", now, 1001);
        std::mem::forget(conn);
    }
    let wal = source.join("security-events.db-wal");
    chown(&wal, Some(fixture_uid(1001)), None).unwrap();
    make_old(&wal);
    make_old(&source.join("security-events.db"));

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();

    // Positive control before disturbing anything.
    let report = import::verify(&destination, None).unwrap();
    let json = serde_json::to_value(&report).unwrap();
    assert_eq!(
        json["runs"][0]["sources"][0]["sqlite_wal_unchanged"].as_bool(),
        Some(true),
        "an untouched WAL must report unchanged: {json}"
    );

    // WAL-only append: the main database keeps its size and mtime.
    let before = fs::metadata(source.join("security-events.db")).unwrap();
    {
        use std::io::Write as _;
        let mut file = fs::OpenOptions::new().append(true).open(&wal).unwrap();
        file.write_all(&[0u8; 32]).unwrap();
    }
    let after = fs::metadata(source.join("security-events.db")).unwrap();
    assert_eq!(
        (before.size(), before.mtime()),
        (after.size(), after.mtime()),
        "the fixture must only disturb the WAL"
    );

    let report = import::verify(&destination, None).unwrap();
    let json = serde_json::to_value(&report).unwrap();
    assert_eq!(
        json["runs"][0]["sources"][0]["sqlite_wal_unchanged"].as_bool(),
        Some(false),
        "a WAL-only append after the run must report drift: {json}"
    );
}

// --- Review 6145216378: provenance, crash, and descriptor-bound reads ---

/// Rollback is bound to what a run proved it inserted, never to the id alone.
/// A rerun that imported nothing owns nothing, and a row whose id was first
/// inserted by an earlier run (under another owner) survives that rerun's
/// rollback.
#[test]
fn rollback_only_removes_rows_the_run_inserted() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source_a = home.path().join("a/.agent-sec-core");
    seed_source(&source_a, 1001, &[("shared", now, 1001)], &[], false);
    let source_b = home.path().join("b/.agent-sec-core");
    seed_source(
        &source_b,
        1002,
        &[("shared", now, 1002), ("b-only", now, 1002)],
        &[],
        false,
    );
    let owners_a = discovery_for_owners(
        &destination,
        std::slice::from_ref(&source_a),
        &[(&source_a, 1001)],
    );
    let owners_b = discovery_for_owners(
        &destination,
        std::slice::from_ref(&source_b),
        &[(&source_b, 1002)],
    );

    let first = import::apply(
        &scan_all(&owners_a),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(first.totals.imported, 1);

    // Same event id, different verified owner: the id is already taken, so
    // this run imports only its own new row.
    let second = import::apply(
        &scan_all(&owners_b),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(second.totals.imported, 1, "only b-only is new");
    assert_eq!(second.totals.duplicates_existing, 1);
    assert_eq!(
        destination_row_uids(&destination),
        vec![("b-only".to_owned(), 1002), ("shared".to_owned(), 1001),]
    );

    // A third run finds everything already present and imports nothing.
    let third = import::apply(
        &scan_all(&owners_a),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(third.totals.imported, 0);
    let records = journal::load(&journal::journal_path(&destination)).unwrap();
    assert!(
        records[2].event_inserts.is_empty(),
        "the no-op run claims no inserts"
    );

    let rollback = import::rollback(&destination, Some(&third.run_id), false).unwrap();
    assert_eq!(
        rollback.runs[0].removed, 0,
        "nothing was owned by run three"
    );
    assert_eq!(
        destination_row_uids(&destination).len(),
        2,
        "pre-existing rows survive a zero-import rollback"
    );

    let rollback = import::rollback(&destination, Some(&second.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].removed, 1);
    assert_eq!(
        destination_row_uids(&destination),
        vec![("shared".to_owned(), 1001)],
        "the shared id belongs to the run that inserted it"
    );

    let rollback = import::rollback(&destination, Some(&first.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].removed, 1);
    assert!(
        destination_row_uids(&destination).is_empty(),
        "every imported row is gone"
    );
}

/// A run interrupted after a committed batch (no `end` line) still owns the
/// rows its batch evidence names: verify finds them and rollback removes
/// exactly them.
#[test]
fn an_interrupted_run_keeps_and_rolls_back_its_journaled_batches() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("kept", now, 1001)], &[], false);
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    let owner = u32::try_from(destination_row_uids(&destination)[0].1).unwrap();

    // Simulate the crash window: one destination transaction writes its row
    // and its transaction-bound provenance, fsyncs the matching
    // `security_batch` line inside that transaction, commits, and dies before
    // the `end` line.
    let journal_path = journal::journal_path(&destination);
    let aborted = "aborted-run";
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
        let conn = Connection::open(&destination).unwrap();
        conn.execute_batch("BEGIN IMMEDIATE").unwrap();
        insert_source_row(&conn, "crash-row", now, i64::from(owner));
        conn.execute(
            "INSERT INTO migrator_event_inserts (event_id, migration_run_id, owner_uid) \
             VALUES (?1, ?2, ?3)",
            rusqlite::params!["crash-row", aborted, i64::from(owner)],
        )
        .unwrap();
        run.security_batch(&[journal::EventInsert {
            event_id: "crash-row".to_owned(),
            owner_uid: owner,
        }])
        .unwrap();
        conn.execute_batch("COMMIT").unwrap();
    }

    let records = journal::load(&journal_path).unwrap();
    assert_eq!(records.len(), 2);
    assert!(!records[1].complete, "the run never reached its end line");
    assert_eq!(records[1].event_inserts.len(), 1);

    let verification = import::verify(&destination, Some(aborted)).unwrap();
    assert!(verification.runs[0].ok, "{verification:?}");
    assert_eq!(verification.runs[0].present, 1);

    let rollback = import::rollback(&destination, Some(aborted), false).unwrap();
    assert_eq!(rollback.runs[0].removed, 1);
    let ids: Vec<String> = destination_row_uids(&destination)
        .into_iter()
        .map(|(id, _)| id)
        .collect();
    assert_eq!(ids, ["kept"], "only the interrupted run's row was removed");
}

/// A batch fsynced before its destination COMMIT is prepare evidence, not
/// ownership: when that transaction rolls back, the row a retry later commits
/// belongs to the retry.
#[test]
fn a_pre_commit_interruption_does_not_own_the_row_a_retry_commits() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("kept", now, 1001)], &[], false);
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    let owner = u32::try_from(destination_row_uids(&destination)[0].1).unwrap();
    add_source_row(&source, 1001, "retry", now);

    // The crashed run writes its row, provenance and journal line inside one
    // transaction, then the transaction rolls back.
    let journal_path = journal::journal_path(&destination);
    let aborted = "uncommitted-run";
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
        let conn = Connection::open(&destination).unwrap();
        conn.execute_batch("BEGIN IMMEDIATE").unwrap();
        insert_source_row(&conn, "retry", now, i64::from(owner));
        conn.execute(
            "INSERT INTO migrator_event_inserts (event_id, migration_run_id, owner_uid) \
             VALUES (?1, ?2, ?3)",
            rusqlite::params!["retry", aborted, i64::from(owner)],
        )
        .unwrap();
        run.security_batch(&[journal::EventInsert {
            event_id: "retry".to_owned(),
            owner_uid: owner,
        }])
        .unwrap();
        conn.execute_batch("ROLLBACK").unwrap();
    }

    let retry = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(retry.totals.imported, 1, "the retry commits the row");

    let verification = import::verify(&destination, Some(aborted)).unwrap();
    assert_eq!(
        verification.runs[0].present, 0,
        "an uncommitted batch owns nothing"
    );
    assert!(!verification.runs[0].ok, "{verification:?}");

    let rollback = import::rollback(&destination, Some(aborted), false).unwrap();
    assert_eq!(rollback.runs[0].removed, 0);
    let ids: Vec<String> = destination_row_uids(&destination)
        .into_iter()
        .map(|(id, _)| id)
        .collect();
    assert_eq!(
        ids,
        ["kept", "retry"],
        "the retry's committed row survives the crashed run's rollback"
    );

    let verification = import::verify(&destination, Some(&retry.run_id)).unwrap();
    assert!(verification.runs[0].ok, "{verification:?}");
    let rollback = import::rollback(&destination, Some(&retry.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].removed, 1);
}

/// A destination row pruned after run A, then re-inserted from unchanged
/// source by run B, belongs to B: rolling A back must not delete it even
/// though A's recorded content still matches.
#[test]
fn a_pruned_row_reapplied_by_a_later_run_belongs_to_that_run() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("recycled", now, 1001)], &[], false);
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(first.totals.imported, 1);

    // Retention-style prune: the event row goes, the provenance evidence
    // stays behind until the reinsert overwrites it.
    let conn = Connection::open(&destination).unwrap();
    conn.execute(
        "DELETE FROM security_events WHERE event_id = 'recycled'",
        [],
    )
    .unwrap();
    drop(conn);

    let second = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(second.totals.imported, 1, "the pruned id is free again");

    let rollback = import::rollback(&destination, Some(&first.run_id), false).unwrap();
    assert_eq!(
        rollback.runs[0].removed, 0,
        "the reinsert belongs to the later run"
    );
    assert_eq!(destination_row_uids(&destination).len(), 1);

    let rollback = import::rollback(&destination, Some(&second.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].removed, 1);
}

/// A rollback that commits its deletes but dies before its marker must not
/// delete the row a later run committed in between.
#[test]
fn an_interrupted_rollback_does_not_delete_a_later_run_s_row() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("committed", now, 1001)], &[], false);
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(first.totals.imported, 1);

    // The interrupted rollback's transaction: rows and provenance go, the
    // journal marker never lands.
    let conn = Connection::open(&destination).unwrap();
    conn.execute_batch("BEGIN IMMEDIATE").unwrap();
    conn.execute(
        "DELETE FROM security_events WHERE event_id = 'committed'",
        [],
    )
    .unwrap();
    conn.execute(
        "DELETE FROM migrator_event_inserts WHERE migration_run_id = ?1",
        rusqlite::params![first.run_id],
    )
    .unwrap();
    conn.execute_batch("COMMIT").unwrap();
    drop(conn);

    let second = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(second.totals.imported, 1);

    let rollback = import::rollback(&destination, Some(&first.run_id), false).unwrap();
    assert_eq!(
        rollback.runs[0].removed, 0,
        "retrying the interrupted rollback removes nothing"
    );
    assert_eq!(
        destination_row_uids(&destination),
        vec![("committed".to_owned(), i64::from(fixture_uid(1001)))],
        "the later run's row survives"
    );

    let rollback = import::rollback(&destination, Some(&second.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].removed, 1);
    assert!(
        destination_row_uids(&destination).is_empty(),
        "every imported row is gone"
    );
}

/// An interrupted append must be repaired before the next apply and before a
/// rollback appends its marker.
#[test]
fn a_torn_journal_tail_is_repaired_before_apply_and_rollback() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("one", now, 1001)], &[], false);
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let first = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    append_torn_tail(&destination, &first.run_id);

    add_source_row(&source, 1001, "two", now);
    let second = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    assert_eq!(second.totals.imported, 1);
    let records = journal::load(&journal::journal_path(&destination)).unwrap();
    assert_eq!(records.len(), 2, "{records:?}");
    assert!(records.iter().all(|record| record.complete));

    append_torn_tail(&destination, &second.run_id);
    let rollback = import::rollback(&destination, Some(&second.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].removed, 1);
    let rollback = import::rollback(&destination, Some(&first.run_id), false).unwrap();
    assert_eq!(rollback.runs[0].removed, 1);
    assert!(
        destination_row_uids(&destination).is_empty(),
        "every imported row is gone"
    );
    let records = journal::load(&journal::journal_path(&destination)).unwrap();
    assert!(records.iter().all(|record| record.rolled_back));
}

/// A journal written before transaction-bound provenance cannot prove what it
/// inserted; verification says so and rollback refuses to delete anything.
#[test]
fn a_legacy_journal_is_reported_unverified_and_refuses_rollback() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("pre-existing", now, 1001)], &[], false);
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    append_legacy_record(&destination, "legacy-run", "pre-existing");

    let verification = import::verify(&destination, Some("legacy-run")).unwrap();
    let run = &verification.runs[0];
    assert_eq!(run.present, 1, "the bare id is present");
    assert_eq!(run.expected_present, 1);
    assert!(
        !run.provenance_verified,
        "a legacy journal has no ownership evidence"
    );
    assert!(!run.ok, "reading is allowed, but the run is not verified");

    let error = import::rollback(&destination, Some("legacy-run"), false).unwrap_err();
    assert!(
        matches!(&error, MigratorError::LegacyProvenance(id) if id == "legacy-run"),
        "{error:?}"
    );
    assert_eq!(
        destination_row_uids(&destination),
        vec![("pre-existing".to_owned(), i64::from(fixture_uid(1001)))],
        "the pre-existing row is untouched"
    );
}

/// Swapping an ancestor directory for a symlink after discovery must be
/// refused: the final component is a real directory, so only the retained
/// descriptor's identity can tell the trees apart.
#[test]
fn an_ancestor_symlink_swapped_after_discovery_is_rejected() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let restore = home.path().join("alice/restore");
    let source = restore.join(".agent-sec-core");
    seed_source(&source, 1001, &[("alice", now, 1001)], &[], false);
    let decoy = home.path().join("decoy-root/.agent-sec-core");
    seed_source(&decoy, 0, &[("root-only", now, 0)], &[], false);

    // The mapped owner (2000) is what makes the decoy valuable: root-owned
    // private streams would import under Alice's uid.
    let options = discovery_for_owners(
        &destination,
        std::slice::from_ref(&source),
        &[(&source, 2000)],
    );
    let discovery = asc_state_migrator::discovery::discover(&options);
    assert_eq!(discovery.sources.len(), 1);
    let found = discovery.sources.into_iter().next().unwrap();

    let moved = home.path().join("alice/restore-real");
    fs::rename(&restore, &moved).unwrap();
    std::os::unix::fs::symlink(home.path().join("decoy-root"), &restore).unwrap();

    let rejected =
        asc_state_migrator::source::validate_and_scan(&found, true, 300, current_epoch(), true)
            .expect_err("a substituted ancestor must be rejected");
    assert!(
        rejected.reason.contains("different directory"),
        "the rejection must name the substituted object: {rejected:?}"
    );
}

/// A trailing separator follows a symlinked final component when the kernel
/// resolves it; discovery must trim it before deciding, while a plain
/// directory with a trailing separator stays perfectly usable.
#[test]
fn trailing_separators_do_not_change_source_open_semantics() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);
    let with_separator = PathBuf::from(format!("{}/", source.display()));
    let options = discovery_for(&destination, std::slice::from_ref(&with_separator));
    let discovery = asc_state_migrator::discovery::discover(&options);
    assert!(
        discovery.rejected.is_empty(),
        "a plain directory with a trailing separator is a source: {:?}",
        discovery.rejected
    );
    let found = discovery.sources.into_iter().next().unwrap();
    let scan =
        asc_state_migrator::source::validate_and_scan(&found, true, 300, current_epoch(), true)
            .unwrap();
    import::apply(&[scan], &[], &destination, &apply_options(Some(30))).unwrap();
    assert_eq!(destination_row_uids(&destination).len(), 1);

    let link = home.path().join("linked-source");
    std::os::unix::fs::symlink(&source, &link).unwrap();
    let linked_with_separator = PathBuf::from(format!("{}/", link.display()));
    let options = discovery_for(&destination, std::slice::from_ref(&linked_with_separator));
    let discovery = asc_state_migrator::discovery::discover(&options);
    assert_eq!(discovery.rejected.len(), 1);
    assert!(
        discovery.rejected[0].reason.contains("symlink"),
        "the trailing separator must not make a symlink look like a directory: {:?}",
        discovery.rejected
    );
}

/// A same-size, same-`mtime` rewrite still changes `ctime`; the capture
/// stamp must catch that instead of accepting the old snapshot.
#[test]
fn a_same_size_same_mtime_rewrite_is_not_a_stable_capture() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(
        &source,
        1001,
        &[("db-row", now, 1001)],
        &[jsonl_event("jsonl-row", now, 1001)],
        false,
    );
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(
        verification.runs[0].sources[0].jsonl_unchanged,
        Some(true),
        "positive control"
    );

    let jsonl = source.join("security-events.jsonl");
    let before = fs::metadata(&jsonl).unwrap();
    let content = fs::read_to_string(&jsonl).unwrap();
    let rewritten = content.replacen("sandbox_prehook", "sandbox_prehooX", 1);
    assert_eq!(rewritten.len(), content.len(), "the size must not move");
    fs::write(&jsonl, &rewritten).unwrap();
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
    rustix::fs::utimensat(
        rustix::fs::CWD,
        &jsonl,
        &times,
        rustix::fs::AtFlags::empty(),
    )
    .unwrap();
    let after = fs::metadata(&jsonl).unwrap();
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
        verification.runs[0].sources[0].jsonl_unchanged,
        Some(false),
        "a same-size rewrite with a restored mtime must report drift: {:?}",
        verification.runs[0].sources
    );
}

/// The directory validated must be the one discovery saw: swapping it for a
/// symlink between discovery and validation is refused by the descriptor
/// open, not silently followed.
#[test]
fn a_source_replaced_after_discovery_is_rejected() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);

    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let discovery = asc_state_migrator::discovery::discover(&options);
    assert_eq!(discovery.sources.len(), 1);
    let found = discovery.sources.into_iter().next().unwrap();

    let moved = home.path().join("moved-source");
    fs::rename(&source, &moved).unwrap();
    std::os::unix::fs::symlink(&moved, &source).unwrap();

    let rejected =
        asc_state_migrator::source::validate_and_scan(&found, true, 300, current_epoch(), true)
            .expect_err("a substituted directory must be rejected");
    assert!(
        rejected.reason.contains("symlink"),
        "the rejection must name the substitution: {rejected:?}"
    );
}

/// The owner check is re-evaluated on the opened directory: if the directory
/// changed hands after discovery, its files can no longer be trusted as the
/// discovered user's state.
#[test]
fn a_directory_whose_owner_changed_after_discovery_is_rejected() {
    if !is_root() {
        eprintln!("skipped: needs CAP_CHOWN to change the directory owner");
        return;
    }
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let discovery = asc_state_migrator::discovery::discover(&options);
    let found = discovery.sources.into_iter().next().unwrap();

    chown(&source, Some(0), None).unwrap();
    let rejected =
        asc_state_migrator::source::validate_and_scan(&found, true, 300, current_epoch(), true)
            .expect_err("a re-owned directory must be rejected");
    assert!(
        rejected.reason.contains("owner changed since discovery"),
        "the rejection must name the ownership change: {rejected:?}"
    );
}

/// A root-owned source directory with an explicit user mapping is a
/// supported v1 layout (files owned by root, rows attributed by operator
/// decision). It must scan and import under the mapped owner.
#[test]
fn a_root_owned_source_is_accepted_with_an_explicit_owner_map() {
    if !is_root() {
        eprintln!("skipped: needs root to create root-owned fixtures");
        return;
    }
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("root/.agent-sec-core");
    seed_source(&source, 0, &[("r1", now, 0)], &[], false);
    let options = discovery_for_owners(
        &destination,
        std::slice::from_ref(&source),
        &[(&source, 2000)],
    );
    let scans = scan_all(&options);
    assert_eq!(scans[0].owner_uid, 2000);
    assert!(scans[0].admin_mapped);

    import::apply(&scans, &[], &destination, &apply_options(Some(30))).unwrap();
    assert_eq!(
        destination_row_uids(&destination),
        vec![("r1".to_owned(), 2000)]
    );
}

fn make_fifo(path: &Path) {
    // `mkfifoat` is a syscall wrapper on Linux; Apple targets do not expose
    // it, so they fall back to the `mkfifo` tool.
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

/// A planted FIFO must fail its type check immediately: opening it
/// `O_NONBLOCK` means the scan neither follows it nor hangs waiting for a
/// writer.
#[test]
fn a_fifo_database_stream_is_rejected_without_blocking() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);
    let db = source.join("security-events.db");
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

/// The same non-blocking contract for the recovery stream.
#[test]
fn a_fifo_jsonl_stream_is_rejected_without_blocking() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);
    let jsonl = source.join("security-events.jsonl");
    fs::write(&jsonl, "{}\n").unwrap();
    fs::remove_file(&jsonl).unwrap();
    make_fifo(&jsonl);
    chown(&jsonl, Some(fixture_uid(1001)), None).unwrap();
    make_old(&jsonl);

    let options = discovery_for(&destination, &[source]);
    let (scans, rejected, _) = import::scan_sources(&options, true, 300, current_epoch(), true);
    assert!(scans.is_empty());
    assert!(
        rejected[0].reason.contains("regular file"),
        "the rejection must name the type: {rejected:?}"
    );
}

/// The provenance marker's key is reserved: a source row carrying it would be
/// written over the initialization marker by the ownership upsert and could
/// later expire it as an ordinary row, so the `SQLite` stream refuses it
/// before any destination write.
#[test]
fn a_sqlite_source_event_using_the_provenance_sentinel_id_is_rejected() {
    const SENTINEL: &str = "\u{0}migrator-provenance-instance";

    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[(SENTINEL, now, 1001)], &[], false);
    let options = discovery_for(&destination, std::slice::from_ref(&source));

    let err = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .expect_err("the reserved id must never be imported");
    match err {
        MigratorError::SourceUnusable { reason, .. } => assert!(
            reason.contains("reserved provenance sentinel"),
            "the rejection names the collision: {reason}"
        ),
        other => panic!("expected SourceUnusable, got {other:?}"),
    }
    assert!(
        destination_row_uids(&destination).is_empty(),
        "no source row may reach the destination"
    );
}

/// The `JSONL` recovery stream gets the same reserved-key check, and it is
/// fatal rather than counted as malformed: silently skipping it would let the
/// collision go unnoticed.
#[test]
fn a_jsonl_recovery_event_using_the_provenance_sentinel_id_is_rejected() {
    const SENTINEL: &str = "\u{0}migrator-provenance-instance";

    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(
        &source,
        1001,
        &[],
        &[
            jsonl_event(SENTINEL, now, 1001),
            jsonl_event("ok", now, 1001),
        ],
        false,
    );
    let options = discovery_for(&destination, std::slice::from_ref(&source));

    let err = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .expect_err("the reserved id must stop the recovery pass");
    match err {
        MigratorError::SourceUnusable { reason, .. } => assert!(
            reason.contains("reserved provenance sentinel"),
            "the rejection names the collision: {reason}"
        ),
        other => panic!("expected SourceUnusable, got {other:?}"),
    }
    assert!(
        destination_row_uids(&destination).is_empty(),
        "the sentinel record is refused before any recovery insert"
    );
}

const EVENT_PROVENANCE_SCHEMA: &str = "CREATE TABLE migrator_event_inserts (\
     event_id TEXT PRIMARY KEY NOT NULL, migration_run_id TEXT NOT NULL, \
     owner_uid INTEGER NOT NULL) WITHOUT ROWID";

const OBSERVABILITY_PROVENANCE_SCHEMA: &str = "CREATE TABLE migrator_observability_inserts (\
     id INTEGER PRIMARY KEY NOT NULL, migration_run_id TEXT NOT NULL, \
     owner_uid INTEGER NOT NULL, hook TEXT NOT NULL, observed_at TEXT NOT NULL, \
     observed_at_epoch REAL NOT NULL, session_id TEXT NOT NULL, \
     correlation_run_id TEXT NOT NULL, metrics_json TEXT NOT NULL, \
     metadata_json TEXT NOT NULL, call_id TEXT, tool_call_id TEXT)";

/// Verification must apply the same instance-marker witness as apply and
/// rollback. A nonempty destination that lost its marker still has every
/// journaled row, so a count-only check would certify it.
#[test]
fn verification_refuses_a_security_destination_that_lost_its_provenance_marker() {
    const SENTINEL: &str = "\u{0}migrator-provenance-instance";

    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();

    let healthy = import::verify(&destination, None).unwrap();
    assert!(
        healthy.runs[0].provenance_verified,
        "a fresh run carries the marker"
    );

    let conn = Connection::open(&destination).unwrap();
    conn.execute(
        "DELETE FROM migrator_event_inserts WHERE event_id = ?1",
        [SENTINEL],
    )
    .unwrap();
    drop(conn);

    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(verification.runs[0].expected_present, 1);
    assert_eq!(
        verification.runs[0].present, 0,
        "an unverified generation certifies no present rows even though the row exists"
    );
    assert_eq!(
        destination_row_uids(&destination).len(),
        1,
        "the journaled row is still in the destination"
    );
    assert!(
        !verification.runs[0].provenance_verified,
        "a count that matches without the marker is not provenance evidence"
    );
    assert!(!verification.runs[0].ok);
}

/// The zero-import case: a completed rollback leaves no owned rows, so a
/// rebuilt markerless provenance table would make `present == expected == 0`
/// look verified even though rollback would refuse it.
#[test]
fn verification_refuses_a_rebuilt_empty_security_provenance_table() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    let report = import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();
    import::rollback(&destination, Some(&report.run_id), false).unwrap();

    let after_rollback = import::verify(&destination, None).unwrap();
    assert!(
        after_rollback.runs[0].provenance_verified && after_rollback.runs[0].ok,
        "rollback removes ownership but keeps the marker"
    );

    let conn = Connection::open(&destination).unwrap();
    conn.execute_batch("DROP TABLE migrator_event_inserts")
        .unwrap();
    conn.execute_batch(EVENT_PROVENANCE_SCHEMA).unwrap();
    drop(conn);

    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(verification.runs[0].present, 0);
    assert_eq!(verification.runs[0].expected_present, 0);
    assert!(
        !verification.runs[0].provenance_verified,
        "a rebuilt empty table is not the provenance this destination created"
    );
    assert!(!verification.runs[0].ok);
}

/// The observability store is certified by the same witness: with no
/// observability imports the expected count is zero, so only the marker can
/// tell a rebuilt table apart from the healthy one.
#[test]
fn verification_refuses_a_rebuilt_empty_observability_provenance_table() {
    let home = tempfile::tempdir().unwrap();
    let destination = home.path().join("dest/security-events.db");
    fs::create_dir_all(destination.parent().unwrap()).unwrap();

    let now = current_epoch();
    let source = home.path().join("a/.agent-sec-core");
    seed_source(&source, 1001, &[("e1", now, 1001)], &[], false);
    let options = discovery_for(&destination, std::slice::from_ref(&source));
    import::apply(
        &scan_all(&options),
        &[],
        &destination,
        &apply_options(Some(30)),
    )
    .unwrap();

    let healthy = import::verify(&destination, None).unwrap();
    assert!(healthy.runs[0].provenance_verified);

    let observability = destination.parent().unwrap().join("observability.db");
    let conn = Connection::open(&observability).unwrap();
    conn.execute_batch("DROP TABLE migrator_observability_inserts")
        .unwrap();
    conn.execute_batch(OBSERVABILITY_PROVENANCE_SCHEMA).unwrap();
    drop(conn);

    let verification = import::verify(&destination, None).unwrap();
    assert_eq!(verification.runs[0].observability_expected_present, 0);
    assert_eq!(verification.runs[0].observability_present, 0);
    assert!(
        !verification.runs[0].provenance_verified,
        "a rebuilt observability table without its marker is unverified"
    );
    assert!(!verification.runs[0].ok);
}
