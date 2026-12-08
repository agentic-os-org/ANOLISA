//! Destination handling: `apply`, `verify` and `rollback`.
//!
//! The destination is the v2 system store the daemon itself owns, opened
//! through the same kernel path the daemon's writer uses, so schema
//! convergence happens once and identically. Imports are idempotent by
//! `event_id`, journaled per run for exact rollback, and never touch a source
//! file.

use std::collections::HashSet;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use asc_persistence_sqlite::security_events::writer::LOG_PREFIX;
use asc_security_events::{
    SECURITY_EVENTS_SQLITE_SCHEMA_VERSION, SecurityEvent,
    config::daemon_security_event_paths_readonly,
};
use asc_sqlite_kernel::{KernelError, SqliteStore, current_epoch};
use rusqlite::Connection;

use crate::discovery::{DiscoveryOptions, RejectedSource};
use crate::journal::{self, EventInsert, RunJournal, RunRecord, RunSource, RunTotals};
use crate::report::{
    ApplyReport, PlanReport, RollbackReport, RolledBackRun, RunVerification, SourcePlanEntry,
    SourceVerification, VerifyReport,
};
use crate::source::{self, FileIdentity, SourceRow, SourceScan};

/// The insert statement of the v1/v2 writer, mirrored verbatim.
pub const INSERT_SQL: &str = "INSERT INTO security_events (event_id, event_type, category, \
     result, timestamp, timestamp_epoch, trace_id, pid, uid, session_id, run_id, call_id, \
     tool_call_id, verdict, details) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, \
     ?12, ?13, ?14, ?15) ON CONFLICT(event_id) DO NOTHING";

/// Provenance table of security-event inserts, written by the same
/// transaction that inserts the row.
///
/// Ownership lives in the destination, not only in the journal: a transaction
/// that commits and loses its journal tail still proves its rows (the
/// provenance row committed with them), while a transaction that rolled back
/// proves nothing even if its prepare line reached the disk. The row is
/// `WITHOUT ROWID` because `event_id` is the whole key.
pub const EVENT_PROVENANCE_TABLE: &str = "migrator_event_inserts";

/// Reserved key of the instance row proving that the provenance table is the
/// one this destination created.
///
/// The marker lives inside the table, so dropping or rebuilding the table
/// loses it. Initialization and rollback deletes refuse to treat a table
/// without it as an empty first use while a journaled run still holds
/// ownership: recreating the table would otherwise turn "the rows are still
/// there but their ownership was lost" into "nothing to delete".
///
/// Imported rows must never carry this key: both the `SQLite` and `JSONL`
/// streams reject it before any destination write, so a source event cannot
/// take the marker over through the ownership upsert or expire it by being
/// pruned or rolled back as an ordinary row.
const EVENT_PROVENANCE_INSTANCE: &str = "\u{0}migrator-provenance-instance";

/// The only destination filename the migration contract supports.
///
/// One `security-events.db` per data directory, paired with the single
/// `observability.db` beside it. A second security database name in the same
/// directory would share that observability store and its provenance while
/// getting its own journal and lock, so a rollback could not tell its rows
/// apart from the other journal's.
const CANONICAL_SECURITY_DB_NAME: &str = "security-events.db";

/// Rejects a destination that is not the data directory's canonical store.
fn require_canonical_destination(destination: &Path) -> Result<(), crate::MigratorError> {
    if destination.file_name().and_then(|name| name.to_str()) == Some(CANONICAL_SECURITY_DB_NAME) {
        return Ok(());
    }
    Err(crate::MigratorError::DestinationUnusable {
        path: destination.display().to_string(),
        reason: format!(
            "the destination must be the data directory's {CANONICAL_SECURITY_DB_NAME}; every \
             migrator run there shares the observability.db beside it, so a differently named \
             security database would share that provenance without sharing its journal"
        ),
    })
}

/// Triggers that expire provenance with its business row.
///
/// The v2 repositories prune by plain `DELETE` (`RecordRepository::prune`), and
/// background maintenance may rewrite a row. Either way the provenance row
/// must go with it: otherwise a pruned `event_id` that a live writer later
/// reuses would still look owned by the old migration run, and a later
/// rollback would delete the live row.
const EVENT_PROVENANCE_TRIGGERS: &str = "\
CREATE TRIGGER IF NOT EXISTS migrator_event_inserts_expire_delete \
AFTER DELETE ON security_events BEGIN \
DELETE FROM migrator_event_inserts WHERE event_id = old.event_id; \
END; \
CREATE TRIGGER IF NOT EXISTS migrator_event_inserts_expire_update \
AFTER UPDATE ON security_events BEGIN \
DELETE FROM migrator_event_inserts WHERE event_id = old.event_id; \
END;";

/// Outcome of installing a store's provenance table and expiry triggers.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProvenanceInit {
    /// The provenance table and its expiry witness are installed.
    Ready,
    /// The provenance table still records ownership, but its expiry witness
    /// is missing or bound elsewhere. The witness is not recreated: over
    /// existing provenance it would bless ids whose generation changed.
    WitnessLost,
}

/// Creates the security-event provenance table when it is missing.
///
/// Initialization runs in one write transaction that also validates the
/// existing evidence: a provenance row left by an earlier run means the
/// expiry triggers may not be recreated if they are missing. The check runs
/// after `BEGIN IMMEDIATE`, so a business-table rebuild between the read-only
/// preflight and initialization cannot be hidden from it.
///
/// `active_run` says whether the journal still holds an unrolled-back
/// transactional run. Such a run's ownership must survive initialization:
/// if the provenance table is missing or lacks its instance marker, this
/// destination's evidence was lost or replaced, and the table is neither
/// recreated nor adopted as empty first use. Without an active run there is
/// no ownership to protect, so a markerless table (a first use upgraded from
/// a build without markers, or one emptied by a completed rollback) gets the
/// marker installed.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn ensure_event_provenance(
    conn: &Connection,
    active_run: bool,
) -> Result<ProvenanceInit, KernelError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let outcome = (|| -> Result<ProvenanceInit, KernelError> {
        let existed = provenance_table_exists(conn, EVENT_PROVENANCE_TABLE)?;
        if active_run && !existed {
            return Ok(ProvenanceInit::WitnessLost);
        }
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS migrator_event_inserts (\
             event_id TEXT PRIMARY KEY NOT NULL, migration_run_id TEXT NOT NULL, \
             owner_uid INTEGER NOT NULL) WITHOUT ROWID",
        )?;
        if !event_provenance_instance_present(conn)? {
            if active_run {
                return Ok(ProvenanceInit::WitnessLost);
            }
            install_event_provenance_instance(conn)?;
        }
        let owned: i64 = conn.query_row(
            "SELECT COUNT(*) FROM migrator_event_inserts WHERE event_id <> ?1",
            [EVENT_PROVENANCE_INSTANCE],
            |row| row.get(0),
        )?;
        if owned > 0 && !event_triggers_exist(conn)? {
            return Ok(ProvenanceInit::WitnessLost);
        }
        ensure_event_triggers(conn)?;
        Ok(ProvenanceInit::Ready)
    })();
    match outcome {
        Ok(state) => {
            conn.execute_batch("COMMIT")?;
            Ok(state)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

/// Returns whether the provenance table still carries the instance marker
/// its creation installed.
///
/// A dropped table can leave its trigger names on the business table, so the
/// table's own presence is checked first: a missing table has no marker.
fn event_provenance_instance_present(conn: &Connection) -> Result<bool, KernelError> {
    if !provenance_table_exists(conn, EVENT_PROVENANCE_TABLE)? {
        return Ok(false);
    }
    Ok(conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM migrator_event_inserts WHERE event_id = ?1)",
        [EVENT_PROVENANCE_INSTANCE],
        |row| row.get(0),
    )?)
}

/// Installs the instance marker of a provenance table that never carried
/// one and holds no active ownership.
fn install_event_provenance_instance(conn: &Connection) -> Result<(), KernelError> {
    conn.execute(
        "INSERT INTO migrator_event_inserts (event_id, migration_run_id, owner_uid) \
         VALUES (?1, '', 0) ON CONFLICT(event_id) DO NOTHING",
        [EVENT_PROVENANCE_INSTANCE],
    )?;
    Ok(())
}

/// Installs the provenance-expiry triggers on an existing provenance table.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn ensure_event_triggers(conn: &Connection) -> Result<(), KernelError> {
    conn.execute_batch(EVENT_PROVENANCE_TRIGGERS)?;
    Ok(())
}

/// Returns whether one destination database carries a provenance table.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn provenance_table_exists(conn: &Connection, table: &str) -> Result<bool, KernelError> {
    Ok(conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?1)",
        [table],
        |row| row.get(0),
    )?)
}

/// The triggers that bind the security-event provenance table to its rows.
const EVENT_TRIGGER_NAMES: [&str; 2] = [
    "migrator_event_inserts_expire_delete",
    "migrator_event_inserts_expire_update",
];

/// Returns whether every provenance-expiry trigger is installed on the
/// security-event table and still expires the event provenance.
///
/// A business-table rebuild (`DROP`/`CREATE`, which is how the v2 writer
/// repairs a lost table) drops these triggers with the old table, and a
/// maintenance rename moves them to the renamed table. Either way their
/// absence from `security_events` is the generation witness that the rows a
/// journal names may no longer be the rows this run inserted; preflight
/// refuses instead of reinstalling them over stale markers.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn event_triggers_exist(conn: &Connection) -> Result<bool, KernelError> {
    triggers_exist(
        conn,
        &EVENT_TRIGGER_NAMES,
        "security_events",
        EVENT_PROVENANCE_TABLE,
    )
}

/// Returns whether all named triggers are attached to the expected business
/// table and still delete from the expected provenance table.
///
/// Checking only the name is not enough: `ALTER TABLE ... RENAME TO
/// security_events_backup` preserves both trigger names but moves them to the
/// backup table, so a repaired `security_events` would look protected while
/// its ids are no longer expired with their rows.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub(crate) fn triggers_exist(
    conn: &Connection,
    names: &[&str],
    business_table: &str,
    provenance_table: &str,
) -> Result<bool, KernelError> {
    let expires = format!("DELETE FROM {provenance_table}");
    for name in names {
        let trigger = conn.query_row(
            "SELECT tbl_name, sql FROM sqlite_master WHERE type = 'trigger' AND name = ?1",
            [name],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?)),
        );
        let (attached, sql) = match trigger {
            Ok(found) => found,
            Err(rusqlite::Error::QueryReturnedNoRows) => return Ok(false),
            Err(err) => return Err(err.into()),
        };
        if attached != business_table || !sql.is_some_and(|sql| sql.contains(&expires)) {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Records that the current transaction inserted (or re-took) one event row.
fn record_event_owner(
    conn: &Connection,
    event_id: &str,
    migration_run_id: &str,
    owner_uid: u32,
) -> Result<(), rusqlite::Error> {
    conn.execute(
        "INSERT INTO migrator_event_inserts (event_id, migration_run_id, owner_uid) \
         VALUES (?1, ?2, ?3) ON CONFLICT(event_id) DO UPDATE SET \
         migration_run_id = excluded.migration_run_id, owner_uid = excluded.owner_uid",
        rusqlite::params![event_id, migration_run_id, i64::from(owner_uid)],
    )?;
    Ok(())
}

/// Row ids per verification/rollback lookup batch.
pub(crate) const ID_CHUNK: usize = 500;

/// Options of one `apply`.
pub struct ApplyOptions {
    /// Retention window in days; `None` disables the cutoff.
    pub retention_days: Option<u32>,
    /// Whether `JSONL` gap recovery runs after the `SQLite` pass.
    pub jsonl_recovery: bool,
    /// Observability retention window in days; `None` disables the cutoff
    /// (#6605 phase 5).
    pub observability_retention_days: Option<u32>,
    /// Whether the explicit observability `JSONL` recovery pass runs
    /// (#6605 phase 5).
    pub observability_jsonl_recovery: bool,
    /// Wall clock at run start, injectable for tests.
    pub now_epoch: f64,
}

/// Unwraps a kernel `Option` that `raise_on_error` guarantees to be `Some`.
pub(crate) fn required<T>(value: Option<T>) -> Result<T, crate::MigratorError> {
    value.ok_or_else(|| crate::MigratorError::DestinationUnusable {
        path: String::new(),
        reason: "the destination store went away mid-operation".to_owned(),
    })
}

/// Resolves the destination database path.
///
/// Purely a path decision: creating (or chmod'ing) the parent directory is a
/// write side effect that belongs to the write commands' store opening, so
/// `plan` and `verify` never touch the filesystem here. The daemon default
/// is resolved through the read-only variant of the daemon's path helper,
/// which also does not prepare the data directory.
///
/// # Errors
///
/// Fails when an explicit path is relative, or when the daemon default cannot
/// be resolved.
pub fn resolve_destination(explicit: Option<&Path>) -> Result<PathBuf, crate::MigratorError> {
    match explicit {
        Some(path) => {
            if !path.is_absolute() {
                return Err(crate::MigratorError::DestinationUnusable {
                    path: path.display().to_string(),
                    reason: "destination must be an absolute path".to_owned(),
                });
            }
            require_canonical_destination(path)?;
            Ok(path.to_path_buf())
        }
        None => Ok(daemon_security_event_paths_readonly()?.1),
    }
}

/// Creates the destination's parent directory when it is missing.
fn ensure_destination_parent(path: &Path) -> Result<(), crate::MigratorError> {
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
        && !parent.exists()
    {
        fs::create_dir_all(parent)?;
        fs::set_permissions(parent, fs::Permissions::from_mode(0o700))?;
    }
    Ok(())
}

/// Opens the destination store through the daemon's kernel path and forces
/// schema convergence.
///
/// # Errors
///
/// Propagates kernel open/convergence failures.
pub fn open_destination(path: &Path) -> Result<SqliteStore, crate::MigratorError> {
    ensure_destination_parent(path)?;
    let store = SqliteStore::new(
        path,
        false,
        SECURITY_EVENTS_SQLITE_SCHEMA_VERSION,
        asc_persistence_sqlite::security_events::SECURITY_EVENTS_TABLES,
        Some(Arc::new(
            asc_persistence_sqlite::security_events::SecurityEventsMigrator,
        )),
        LOG_PREFIX,
    )?;
    store.with_connection(true, |_| Ok(()))?;
    Ok(store)
}

/// Opens the destination store read-only for `verify`, without creating or
/// migrating anything.
///
/// # Errors
///
/// Fails when the destination file does not exist: verification is read-only,
/// so a missing database is an error, not something to create.
pub fn open_destination_readonly(path: &Path) -> Result<SqliteStore, crate::MigratorError> {
    if !path.is_file() {
        return Err(crate::MigratorError::DestinationUnusable {
            path: path.display().to_string(),
            reason: "does not exist; run apply first".to_owned(),
        });
    }
    Ok(SqliteStore::new(
        path,
        true,
        SECURITY_EVENTS_SQLITE_SCHEMA_VERSION,
        asc_persistence_sqlite::security_events::SECURITY_EVENTS_TABLES,
        None,
        LOG_PREFIX,
    )?)
}

/// Checks, before any destination initialization, that a destination which
/// already carries un-rolled-back transactional runs still carries the
/// provenance those runs depend on.
///
/// The first `apply` to a fresh destination creates both provenance tables;
/// that is first use, not loss. But once a journal records a transactional run
/// that was not rolled back, the tables must already exist: recreating an
/// empty one would silently discard the ownership evidence and let a later
/// rollback either delete nothing while claiming success or, if the ids were
/// reused, delete unrelated rows.
fn preflight_destination(
    destination: &Path,
    records: &[crate::journal::RunRecord],
) -> Result<(), crate::MigratorError> {
    if !records
        .iter()
        .any(|record| record.transactional && !record.rolled_back)
    {
        return Ok(());
    }
    let store = open_destination_readonly(destination)?;
    let event_provenance = required(store.with_connection(true, |conn| {
        provenance_table_exists(conn, EVENT_PROVENANCE_TABLE)
    })?)?;
    let event_triggers = required(store.with_connection(true, event_triggers_exist)?)?;
    let observability_destination = crate::observability::destination_for(destination);
    let observability_store =
        crate::observability::open_destination_readonly(&observability_destination)?;
    let observability_provenance = required(
        observability_store.with_connection(true, crate::observability::provenance_exists)?,
    )?;
    let observability_triggers =
        required(observability_store.with_connection(true, crate::observability::triggers_exist)?)?;
    if !event_provenance || !observability_provenance {
        return Err(crate::MigratorError::DestinationUnusable {
            path: destination.display().to_string(),
            reason: "the journal records an unrolled-back migration run but the provenance \
                     table that proves its rows is missing; refusing to recreate it"
                .to_owned(),
        });
    }
    if !event_triggers || !observability_triggers {
        return Err(crate::MigratorError::DestinationUnusable {
            path: destination.display().to_string(),
            reason: "the journal records an unrolled-back migration run but a provenance \
                     trigger is missing; the business table was rebuilt without its \
                     ownership binding, so the recorded ids can no longer be proved"
                .to_owned(),
        });
    }
    Ok(())
}

/// Discovery plus validation of every configured source.
///
/// Rejections of scan-found directories are soft (returned for the report);
/// the orchestrator decides which of them were explicit `--source` arguments
/// and escalates those to fatal errors before `apply`.
///
/// `open_jsonl` is false for a `--sqlite-only` run, so a damaged `JSONL`
/// stream cannot reject a source whose `SQLite` stream is the intended
/// input.
pub fn scan_sources(
    options: &DiscoveryOptions,
    force: bool,
    writer_grace: u32,
    now_epoch: f64,
    open_jsonl: bool,
) -> (Vec<SourceScan>, Vec<RejectedSource>, Vec<PathBuf>) {
    let discovery = crate::discovery::discover(options);
    let mut rejected = discovery.rejected;
    let mut scans = Vec::new();
    for source in &discovery.sources {
        match source::validate_and_scan(source, force, writer_grace, now_epoch, open_jsonl) {
            Ok(scan) => scans.push(scan),
            Err(rejection) => rejected.push(rejection),
        }
    }
    (scans, rejected, discovery.system_owned)
}

/// Builds the read-only `plan` report.
///
/// # Errors
///
/// Propagates destination-resolution failures only; source problems are
/// reported, never fatal, in a plan.
pub fn plan(
    options: &DiscoveryOptions,
    destination: &Path,
    retention_days: Option<u32>,
    force: bool,
    writer_grace: u32,
    open_jsonl: bool,
) -> Result<PlanReport, crate::MigratorError> {
    let (scans, rejected, system_owned) =
        scan_sources(options, force, writer_grace, current_epoch(), open_jsonl);

    let sources = scans
        .iter()
        .map(|scan| SourcePlanEntry {
            dir: scan.dir.display().to_string(),
            owner_uid: scan.owner_uid,
            admin_mapped: scan.admin_mapped,
            sqlite_rows: scan.sqlite.as_ref().map(|sqlite| sqlite.rows),
            sqlite_schema: scan.sqlite.as_ref().map(|sqlite| sqlite.user_version),
            jsonl_records: scan.jsonl.as_ref().map(|jsonl| jsonl.records),
            jsonl_backups: scan.jsonl.as_ref().map_or(0, |jsonl| jsonl.backups.len()),
            observability_sqlite_rows: scan
                .observability
                .as_ref()
                .and_then(|observability| observability.sqlite.as_ref())
                .map(|sqlite| sqlite.rows),
            observability_schema: scan
                .observability
                .as_ref()
                .and_then(|observability| observability.sqlite.as_ref())
                .map(|sqlite| sqlite.user_version),
            observability_jsonl_records: scan
                .observability
                .as_ref()
                .and_then(|observability| observability.jsonl.as_ref())
                .map(|jsonl| jsonl.records),
            observability_jsonl_backups: scan
                .observability
                .as_ref()
                .and_then(|observability| observability.jsonl.as_ref())
                .map_or(0, |jsonl| jsonl.backups.len()),
        })
        .collect();

    Ok(PlanReport {
        destination: destination.display().to_string(),
        observability_destination: crate::observability::destination_for(destination)
            .display()
            .to_string(),
        retention_days,
        sources,
        rejected: rejected
            .into_iter()
            .map(|item| (item.dir.display().to_string(), item.reason))
            .collect(),
        system_owned: system_owned
            .iter()
            .map(|path| path.display().to_string())
            .collect(),
    })
}

/// Imports every validated source into the destination and journals the run.
///
/// `rejected` carries the discovery-found sources validation skipped, so a
/// partial migration still tells the operator whose state was left behind;
/// explicit `--source` rejections never reach this point (they abort first).
///
/// # Errors
///
/// Fails when there is no usable source, or when a destination or source
/// `SQLite` operation fails.
pub fn apply(
    scans: &[SourceScan],
    rejected: &[crate::discovery::RejectedSource],
    destination: &Path,
    options: &ApplyOptions,
) -> Result<ApplyReport, crate::MigratorError> {
    if scans.is_empty() {
        return Err(crate::MigratorError::NoSources);
    }
    require_canonical_destination(destination)?;

    let started_at = asc_security_events::timestamp::now_iso();
    let run_id = uuid::Uuid::new_v4().to_string();
    let journal_path = journal::journal_path(destination);
    // The journal lives beside the destination, so a first apply into a
    // missing directory must create it before the journal can be opened.
    ensure_destination_parent(destination)?;

    // The journal lock is taken and the earlier evidence is checked before
    // any destination store is opened: the preflight must see the provenance
    // state the earlier runs left, and it must not initialize (and thereby
    // recreate) a missing table.
    let mut active_run = false;
    let mut run_journal = RunJournal::lock_with_preflight(&journal_path, &run_id, |records| {
        active_run = records
            .iter()
            .any(|record| record.transactional && !record.rolled_back);
        preflight_destination(destination, records)
    })?;

    // Initialize both stores while the journal is locked but before this
    // run's `begin` line: an interrupted or failed first initialization then
    // leaves no record that claims the stores existed, so the next apply
    // simply initializes again. The `begin` line below is durable before any
    // business-row transaction, so a crash after this point still leaves a
    // run whose committed batches can be rolled back precisely.
    let store = open_destination(destination)?;
    let observability_destination = crate::observability::destination_for(destination);
    let observability_store = crate::observability::open_destination(&observability_destination)?;
    initialize_provenance(
        &store,
        destination,
        &observability_store,
        &observability_destination,
        active_run,
    )?;
    run_journal.start(
        &started_at,
        &destination.display().to_string(),
        options.retention_days,
        scans.iter().map(source_evidence).collect(),
    )?;

    let mut state = RunState::default();
    let mut run_sources = Vec::with_capacity(scans.len());
    for scan in scans {
        run_sources.push(import_source(
            scan,
            &store,
            &observability_store,
            options,
            &mut state,
            &mut run_journal,
        )?);
    }

    let totals = run_sources
        .iter()
        .fold(RunTotals::default(), |mut acc, item| {
            acc.imported += item.imported;
            acc.duplicates_existing += item.duplicates_existing;
            acc.duplicates_cross_source += item.duplicates_cross_source;
            acc.retention_skipped += item.retention_skipped;
            acc.uid_conflicts += item.uid_conflicts;
            acc.malformed_jsonl += item.malformed_jsonl;
            if let Some(observability) = &item.observability {
                acc.observability.imported += observability.imported;
                acc.observability.duplicates_existing += observability.duplicates_existing;
                acc.observability.duplicates_cross_source += observability.duplicates_cross_source;
                acc.observability.retention_skipped += observability.retention_skipped;
                acc.observability.malformed_jsonl += observability.malformed_jsonl;
                acc.observability.malformed_sqlite += observability.malformed_sqlite;
            }
            acc
        });

    let finished_at = asc_security_events::timestamp::now_iso();
    run_journal.finish(&finished_at, run_sources.clone(), &totals)?;

    Ok(ApplyReport {
        run_id,
        destination: destination.display().to_string(),
        journal: journal_path.display().to_string(),
        started_at,
        finished_at,
        retention_days: options.retention_days,
        sources: run_sources,
        totals,
        rejected: rejected
            .iter()
            .map(|item| (item.dir.display().to_string(), item.reason.clone()))
            .collect(),
    })
}

/// Initializes both stores' provenance and proves their generation witness
/// before this run records a durable `begin`.
///
/// Initialization uses `CREATE TRIGGER IF NOT EXISTS`, which leaves a
/// conflicting trigger name on a renamed backup table untouched, and must not
/// recreate a missing witness over provenance an earlier run still owns.
/// Both checks run in the same write transactions that create the triggers,
/// so a rebuild between the read-only preflight and initialization cannot be
/// hidden from them. `active_run` carries whether the journal still holds an
/// unrolled-back transactional run; with one, a provenance table that is
/// missing or lost its instance marker is refused instead of recreated empty.
///
/// # Errors
///
/// Returns `DestinationUnusable` when an earlier run's ownership can no
/// longer be expired or proved.
fn initialize_provenance(
    store: &SqliteStore,
    destination: &Path,
    observability_store: &SqliteStore,
    observability_destination: &Path,
    active_run: bool,
) -> Result<(), crate::MigratorError> {
    let event_init =
        required(store.with_connection(true, |conn| ensure_event_provenance(conn, active_run))?)?;
    if event_init == ProvenanceInit::WitnessLost {
        return Err(crate::MigratorError::DestinationUnusable {
            path: destination.display().to_string(),
            reason: "the security-event provenance table no longer carries the ownership an \
                     earlier run recorded, or its expiry trigger is missing or bound to \
                     another table; initializing it would let a rollback delete rows whose \
                     ownership can no longer be proved"
                .to_owned(),
        });
    }
    let observability_init = required(observability_store.with_connection(true, |conn| {
        crate::observability::ensure_provenance(conn, active_run)
    })?)?;
    if observability_init == ProvenanceInit::WitnessLost {
        return Err(crate::MigratorError::DestinationUnusable {
            path: observability_destination.display().to_string(),
            reason: "the observability provenance table no longer carries the ownership an \
                     earlier run recorded, or its expiry trigger is missing or bound to \
                     another table; initializing it would let a rollback delete rows whose \
                     ownership can no longer be proved"
                .to_owned(),
        });
    }
    if !required(store.with_connection(true, event_triggers_exist)?)? {
        return Err(crate::MigratorError::DestinationUnusable {
            path: destination.display().to_string(),
            reason: "a security-event provenance trigger name is bound to another table, so \
                     this run's ownership could not be verified or expired; remove the \
                     conflicting trigger before applying"
                .to_owned(),
        });
    }
    if !required(observability_store.with_connection(true, crate::observability::triggers_exist)?)?
    {
        return Err(crate::MigratorError::DestinationUnusable {
            path: observability_destination.display().to_string(),
            reason: "an observability provenance trigger name is bound to another table, so \
                     this run's ownership could not be verified or expired; remove the \
                     conflicting trigger before applying"
                .to_owned(),
        });
    }
    Ok(())
}

/// The static per-source evidence written into the journal's `begin` line.
fn source_evidence(scan: &SourceScan) -> RunSource {
    RunSource {
        dir: scan.dir.display().to_string(),
        owner_uid: scan.owner_uid,
        admin_mapped: scan.admin_mapped,
        dir_uid: scan.dir_uid,
        sqlite_identity: scan.sqlite.as_ref().map(|sqlite| sqlite.identity.clone()),
        sqlite_wal_identity: scan
            .sqlite
            .as_ref()
            .and_then(|sqlite| sqlite.wal_identity.clone()),
        jsonl_identity: scan.jsonl.as_ref().map(|jsonl| jsonl.identity.clone()),
        sqlite_rows_read: 0,
        jsonl_records_read: 0,
        imported: 0,
        duplicates_existing: 0,
        duplicates_cross_source: 0,
        retention_skipped: 0,
        uid_conflicts: 0,
        malformed_jsonl: 0,
        observability: scan.observability.as_ref().map(|observability| {
            crate::journal::ObservabilitySourceStats {
                sqlite_identity: observability
                    .sqlite
                    .as_ref()
                    .map(|sqlite| sqlite.identity.clone()),
                sqlite_wal_identity: observability
                    .sqlite
                    .as_ref()
                    .and_then(|sqlite| sqlite.wal_identity.clone()),
                jsonl_identity: observability
                    .jsonl
                    .as_ref()
                    .map(|jsonl| jsonl.identity.clone()),
                ..crate::journal::ObservabilitySourceStats::default()
            }
        }),
    }
}

/// Mutable state one apply run accumulates across its sources.
#[derive(Default)]
struct RunState {
    /// Security-event ids handled this run.
    seen: HashSet<String>,
    /// Observability content keys handled this run.
    observability_seen: HashSet<crate::observability::RowKey>,
}

/// Imports one source's security-events and observability streams.
///
/// # Errors
///
/// Propagates every stream failure of this source.
fn import_source(
    scan: &SourceScan,
    store: &SqliteStore,
    observability_store: &SqliteStore,
    options: &ApplyOptions,
    run_state: &mut RunState,
    run_journal: &mut RunJournal,
) -> Result<RunSource, crate::MigratorError> {
    let cutoff = options
        .retention_days
        .map(|days| options.now_epoch - f64::from(days) * 86_400.0);
    let observability_cutoff = options
        .observability_retention_days
        .map(|days| options.now_epoch - f64::from(days) * 86_400.0);
    let mut stats = RunSource {
        dir: scan.dir.display().to_string(),
        owner_uid: scan.owner_uid,
        admin_mapped: scan.admin_mapped,
        dir_uid: scan.dir_uid,
        sqlite_identity: scan.sqlite.as_ref().map(|sqlite| sqlite.identity.clone()),
        sqlite_wal_identity: scan
            .sqlite
            .as_ref()
            .and_then(|sqlite| sqlite.wal_identity.clone()),
        jsonl_identity: scan.jsonl.as_ref().map(|jsonl| jsonl.identity.clone()),
        sqlite_rows_read: 0,
        jsonl_records_read: 0,
        imported: 0,
        duplicates_existing: 0,
        duplicates_cross_source: 0,
        retention_skipped: 0,
        uid_conflicts: 0,
        malformed_jsonl: 0,
        observability: None,
    };
    let mut observability_stats =
        scan.observability
            .as_ref()
            .map(|observability| crate::journal::ObservabilitySourceStats {
                sqlite_identity: observability
                    .sqlite
                    .as_ref()
                    .map(|sqlite| sqlite.identity.clone()),
                sqlite_wal_identity: observability
                    .sqlite
                    .as_ref()
                    .and_then(|sqlite| sqlite.wal_identity.clone()),
                jsonl_identity: observability
                    .jsonl
                    .as_ref()
                    .map(|jsonl| jsonl.identity.clone()),
                ..crate::journal::ObservabilitySourceStats::default()
            });

    let run_id = run_journal.run_id().to_owned();
    let mut import = SourceImport {
        store,
        owner_uid: scan.owner_uid,
        cutoff,
        seen: &mut run_state.seen,
        journal: run_journal,
        run_id,
    };
    if let Some(sqlite_scan) = &scan.sqlite {
        import.sqlite_pass(sqlite_scan, &mut stats)?;
    }
    if options.jsonl_recovery
        && let Some(jsonl_scan) = &scan.jsonl
    {
        import.jsonl_pass(jsonl_scan, &mut stats)?;
    }

    if let Some(observability_scan) = &scan.observability {
        let mut observability_import = crate::observability::ObservabilityImport::new(
            observability_store,
            observability_cutoff,
            &mut run_state.observability_seen,
            &mut *import.journal,
        );
        let stats_ref = observability_stats
            .get_or_insert_with(crate::journal::ObservabilitySourceStats::default);
        if let Some(sqlite_scan) = &observability_scan.sqlite {
            observability_import.sqlite_pass(sqlite_scan, scan.owner_uid, stats_ref)?;
        }
        if options.observability_jsonl_recovery
            && let Some(jsonl_scan) = &observability_scan.jsonl
        {
            observability_import.jsonl_pass(jsonl_scan, scan.owner_uid, stats_ref)?;
        }
    }
    stats.observability = observability_stats;
    Ok(stats)
}

/// Mutable state shared by one source's two import passes.
struct SourceImport<'a> {
    store: &'a SqliteStore,
    owner_uid: u32,
    cutoff: Option<f64>,
    seen: &'a mut HashSet<String>,
    journal: &'a mut RunJournal,
    run_id: String,
}

impl SourceImport<'_> {
    /// Reads the source's `SQLite` stream in batches and inserts every row
    /// that survives the retention cutoff and the run-wide dedup.
    ///
    /// The connection opens the snapshot taken through the descriptor that
    /// passed validation, so a source directory swapped after the scan
    /// cannot redirect the import.
    ///
    /// Each batch is one destination transaction whose provenance line is
    /// fsynced before the commit; only rows the transaction actually inserted
    /// are journaled as owned.
    ///
    /// # Errors
    ///
    /// Propagates source read, destination insert and journal failures.
    fn sqlite_pass(
        &mut self,
        scan: &crate::source::SqliteScan,
        stats: &mut RunSource,
    ) -> Result<(), crate::MigratorError> {
        let src = source::open_read_only(scan.snapshot_db())?;
        let mut last_rowid = 0i64;
        loop {
            let batch = source::read_batch(&src, last_rowid)?;
            if batch.is_empty() {
                break;
            }
            last_rowid = batch.last().map_or(last_rowid, |(rowid, _)| *rowid);
            stats.sqlite_rows_read += batch.len() as u64;

            let mut rows_to_insert: Vec<&SourceRow> = Vec::new();
            for (_, row) in &batch {
                if row.event_id == EVENT_PROVENANCE_INSTANCE {
                    return Err(crate::MigratorError::SourceUnusable {
                        path: scan.path.display().to_string(),
                        reason: "security_events holds the migrator's reserved provenance \
                                 sentinel event id; importing it would overwrite the ownership \
                                 witness"
                            .to_owned(),
                    });
                }
                if let Some(cutoff) = self.cutoff
                    && row.timestamp_epoch < cutoff
                {
                    stats.retention_skipped += 1;
                    continue;
                }
                if !self.seen.insert(row.event_id.clone()) {
                    stats.duplicates_cross_source += 1;
                    continue;
                }
                if row.recorded_uid != i64::from(self.owner_uid) {
                    stats.uid_conflicts += 1;
                }
                rows_to_insert.push(row);
            }

            let store = self.store;
            let owner_uid = self.owner_uid;
            let run_id = &self.run_id;
            let journal = &mut *self.journal;
            let mut journal_error: Option<crate::MigratorError> = None;
            let outcome = required(store.with_connection(true, |conn| {
                insert_rows_transactional(
                    conn,
                    &rows_to_insert,
                    owner_uid,
                    run_id,
                    journal,
                    &mut journal_error,
                )
            })?)?;
            if let Some(err) = journal_error {
                return Err(err);
            }
            let results = match outcome {
                InsertOutcome::Done(results) => results,
                InsertOutcome::GenerationChanged => {
                    return Err(crate::MigratorError::DestinationUnusable {
                        path: store.path().display().to_string(),
                        reason: "the security-event provenance witness disappeared before a \
                                 batch insert; refusing to write rows whose ownership could \
                                 no longer be expired"
                            .to_owned(),
                    });
                }
            };
            for inserted in results {
                if inserted {
                    stats.imported += 1;
                } else {
                    stats.duplicates_existing += 1;
                }
            }
        }
        Ok(())
    }

    /// Fills gaps the `SQLite` stream is missing from the `JSONL` stream.
    ///
    /// Malformed recovery lines are counted, not fatal; a destination or
    /// journal failure is.
    ///
    /// # Errors
    ///
    /// Propagates destination and journal failures and stream-open failures.
    fn jsonl_pass(
        &mut self,
        scan: &crate::source::JsonlScan,
        stats: &mut RunSource,
    ) -> Result<(), crate::MigratorError> {
        let mut fatal: Option<crate::MigratorError> = None;
        let mut journal_error: Option<crate::MigratorError> = None;
        let store = self.store;
        let owner_uid = self.owner_uid;
        let cutoff = self.cutoff;
        let run_id = &self.run_id;
        let seen = &mut *self.seen;
        let journal = &mut *self.journal;
        source::for_each_jsonl_record(scan, |record| {
            // A failed destination write or append already ends the pass; the
            // journal may now be poisoned, so stop rather than keep reading
            // and reporting further records.
            if fatal.is_some() || journal_error.is_some() {
                return;
            }
            let Ok(event) = record else {
                stats.malformed_jsonl += 1;
                return;
            };
            stats.jsonl_records_read += 1;
            if event.event_id == EVENT_PROVENANCE_INSTANCE {
                fatal = Some(crate::MigratorError::SourceUnusable {
                    path: scan.path.display().to_string(),
                    reason: "the recovery JSONL holds the migrator's reserved provenance \
                             sentinel event id; importing it would overwrite the ownership \
                             witness"
                        .to_owned(),
                });
                return;
            }
            let Ok(epoch) =
                asc_security_events::timestamp::utc_iso_to_epoch(&event.timestamp, "timestamp")
            else {
                stats.malformed_jsonl += 1;
                return;
            };
            let Ok(details) = serde_json::to_string(&event.details) else {
                stats.malformed_jsonl += 1;
                return;
            };
            if let Some(cutoff) = cutoff
                && epoch < cutoff
            {
                stats.retention_skipped += 1;
                return;
            }
            if !seen.insert(event.event_id.clone()) {
                stats.duplicates_cross_source += 1;
                return;
            }
            if u64::from(event.uid) != u64::from(owner_uid) {
                stats.uid_conflicts += 1;
            }
            match store.with_connection(true, |conn| {
                insert_event_row(
                    conn,
                    journal,
                    &event,
                    owner_uid,
                    run_id,
                    epoch,
                    &details,
                    &mut journal_error,
                )
            }) {
                Ok(Some(InsertOutcome::Done(true))) => stats.imported += 1,
                Ok(Some(InsertOutcome::Done(false))) => stats.duplicates_existing += 1,
                Ok(Some(InsertOutcome::GenerationChanged)) => {
                    fatal = Some(crate::MigratorError::DestinationUnusable {
                        path: store.path().display().to_string(),
                        reason: "the security-event provenance witness disappeared before a \
                                 recovery insert; refusing to write a row whose ownership \
                                 could no longer be expired"
                            .to_owned(),
                    });
                }
                Ok(None) => stats.malformed_jsonl += 1,
                Err(err) => fatal = Some(err.into()),
            }
        })
        .map_err(crate::MigratorError::Jsonl)?;
        if let Some(err) = journal_error {
            return Err(err);
        }
        if let Some(err) = fatal {
            return Err(err);
        }
        Ok(())
    }
}

/// Result of one destination transaction that writes provenance for the rows
/// it inserts.
pub(crate) enum InsertOutcome<T> {
    /// The rows and their provenance committed (or were already present).
    Done(T),
    /// The expiry witness disappeared before the transaction wrote anything.
    GenerationChanged,
}

/// Inserts one batch transactionally and journals the inserted ids before
/// committing.
///
/// A journal failure rolls the destination transaction back: a committed
/// batch is never allowed to lack provenance. The generation witness is
/// revalidated after `BEGIN IMMEDIATE`: a business-table rebuild that slipped
/// between initialization and this batch refuses here instead of writing rows
/// the existing provenance could no longer expire.
fn insert_rows_transactional(
    conn: &Connection,
    rows: &[&SourceRow],
    owner_uid: u32,
    run_id: &str,
    journal: &mut RunJournal,
    journal_error: &mut Option<crate::MigratorError>,
) -> Result<InsertOutcome<Vec<bool>>, KernelError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    if !event_triggers_exist(conn)? || !event_provenance_instance_present(conn)? {
        let _ = conn.execute_batch("ROLLBACK");
        return Ok(InsertOutcome::GenerationChanged);
    }
    let mut results = Vec::with_capacity(rows.len());
    let outcome = (|| -> Result<(), rusqlite::Error> {
        for row in rows {
            let changed = conn.execute(
                INSERT_SQL,
                rusqlite::params![
                    row.event_id,
                    row.event_type,
                    row.category,
                    row.result,
                    row.timestamp,
                    row.timestamp_epoch,
                    row.trace_id.clone().unwrap_or_default(),
                    row.pid,
                    i64::from(owner_uid),
                    row.session_id,
                    row.run_id,
                    row.call_id,
                    row.tool_call_id,
                    row.verdict,
                    row.details,
                ],
            )?;
            if changed > 0 {
                record_event_owner(conn, &row.event_id, run_id, owner_uid)?;
            }
            results.push(changed > 0);
        }
        Ok(())
    })();
    match outcome {
        Ok(()) => {
            let inserted: Vec<EventInsert> = rows
                .iter()
                .zip(&results)
                .filter(|(_, inserted)| **inserted)
                .map(|(row, _)| EventInsert {
                    event_id: row.event_id.clone(),
                    owner_uid,
                })
                .collect();
            if let Err(err) = journal.security_batch(&inserted) {
                let _ = conn.execute_batch("ROLLBACK");
                *journal_error = Some(err);
                // The real error travels through `journal_error`; this only
                // aborts the store operation.
                return Err(KernelError::Sqlite(rusqlite::Error::InvalidQuery));
            }
            conn.execute_batch("COMMIT")?;
            Ok(InsertOutcome::Done(results))
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err.into())
        }
    }
}

/// Inserts one recovery row transactionally and journals it before the
/// commit.
#[allow(clippy::too_many_arguments)] // Mirrors the INSERT_SQL binding order; bundling would hide it.
fn insert_event_row(
    conn: &Connection,
    journal: &mut RunJournal,
    event: &SecurityEvent,
    owner_uid: u32,
    run_id: &str,
    epoch: f64,
    details: &str,
    journal_error: &mut Option<crate::MigratorError>,
) -> Result<InsertOutcome<bool>, KernelError> {
    let result = match event.result {
        asc_security_events::EventResult::Succeeded => "succeeded",
        asc_security_events::EventResult::Failed => "failed",
    };
    conn.execute_batch("BEGIN IMMEDIATE")?;
    if !event_triggers_exist(conn)? || !event_provenance_instance_present(conn)? {
        let _ = conn.execute_batch("ROLLBACK");
        return Ok(InsertOutcome::GenerationChanged);
    }
    let changed = match conn.execute(
        INSERT_SQL,
        rusqlite::params![
            event.event_id,
            event.event_type,
            event.category,
            result,
            event.timestamp,
            epoch,
            event.trace_id,
            event.pid,
            i64::from(owner_uid),
            event.session_id,
            event.run_id,
            event.call_id,
            event.tool_call_id,
            asc_security_events::extract_verdict(&event.details),
            details,
        ],
    ) {
        Ok(changed) => changed,
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err.into());
        }
    };
    let inserted = changed > 0;
    if inserted {
        if let Err(err) = record_event_owner(conn, &event.event_id, run_id, owner_uid) {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err.into());
        }
        let evidence = EventInsert {
            event_id: event.event_id.clone(),
            owner_uid,
        };
        if let Err(err) = journal.security_batch(&[evidence]) {
            let _ = conn.execute_batch("ROLLBACK");
            *journal_error = Some(err);
            return Err(KernelError::Sqlite(rusqlite::Error::InvalidQuery));
        }
    }
    conn.execute_batch("COMMIT")?;
    Ok(InsertOutcome::Done(inserted))
}

/// Re-checks journaled runs against the destination.
///
/// # Errors
///
/// Fails when the journal cannot be read, a requested run is unknown, or the
/// destination cannot be opened.
pub fn verify(
    destination: &Path,
    run_id: Option<&str>,
) -> Result<VerifyReport, crate::MigratorError> {
    require_canonical_destination(destination)?;
    let journal_path = journal::journal_path(destination);
    // Serialize against an in-flight apply: reading the journal while a batch
    // line is being appended would otherwise see a half-told provenance story.
    let _lock = journal::JournalLock::acquire_read(&journal_path)?;
    let records = journal::load(&journal_path)?;
    let selected: Vec<&RunRecord> = match run_id {
        Some(id) => {
            let record = records
                .iter()
                .find(|record| record.run_id == id)
                .ok_or_else(|| crate::MigratorError::RunNotFound(id.to_owned()))?;
            vec![record]
        }
        // The CLI documents a bare `verify` as checking the most recent run,
        // not the whole history: an older run's mismatch must not fail the
        // latest healthy migration.
        None => records
            .last()
            .map(|record| vec![record])
            .unwrap_or_default(),
    };

    let store = open_destination_readonly(destination)?;
    let quick_check = required(store.with_connection(true, |conn| {
        conn.query_row("PRAGMA quick_check", [], |row| row.get::<_, String>(0))
            .map_err(KernelError::from)
    })?)?;

    let observability_destination = crate::observability::destination_for(destination);
    let observability_store =
        crate::observability::open_destination_readonly(&observability_destination)?;
    let observability_quick_check =
        required(observability_store.with_connection(true, |conn| {
            conn.query_row("PRAGMA quick_check", [], |row| row.get::<_, String>(0))
                .map_err(KernelError::from)
        })?)?;

    let mut runs = Vec::new();
    for record in selected {
        runs.push(verify_run(record, &store, &observability_store)?);
    }

    Ok(VerifyReport {
        destination: destination.display().to_string(),
        quick_check,
        observability_destination: observability_destination.display().to_string(),
        observability_quick_check,
        runs,
    })
}

/// Re-checks the journaled `WAL` sidecar identity against the sidecar on
/// disk now.
///
/// A checkpoint folds the sidecar into the main database and deletes it, so
/// an absent sidecar is a normal end state rather than drift: the main
/// database's own comparison covers the checkpoint because the checkpoint
/// rewrote that file. Only a sidecar that still exists and differs from the
/// journaled identity reports as changed — the `WAL`-only commit a
/// post-run writer can make without touching the main database.
fn wal_identity_matches(dir: &str, file: &str, identity: &FileIdentity) -> bool {
    let path = Path::new(dir).join(file);
    let Ok(meta) = fs::symlink_metadata(&path) else {
        return true;
    };
    identity.matches_metadata(&meta)
}

/// Re-checks one journaled run against both destination stores.
///
/// # Errors
///
/// Propagates destination read failures.
#[allow(clippy::too_many_lines)] // Both streams' evidence is verified together so the two cannot drift apart.
fn verify_run(
    record: &RunRecord,
    store: &SqliteStore,
    observability_store: &SqliteStore,
) -> Result<RunVerification, crate::MigratorError> {
    // Verification uses the same generation witness as apply and rollback:
    // the provenance table alone still holds stale ids after a business-table
    // rebuild or rename, so the expiry triggers must remain attached to the
    // expected table with their expiry body, and the instance marker must
    // still prove the provenance table is the one this destination created.
    // The witness check and the count it authorizes run in one read
    // transaction: a schema repair by another writer between them could
    // otherwise let a count from the new generation be certified by the old
    // generation's witness.
    let (present, security_expected, security_verified) = if record.transactional {
        let (present, verified) = required(store.with_connection(true, |conn| {
            read_snapshot(conn, |conn| {
                if !provenance_table_exists(conn, EVENT_PROVENANCE_TABLE)?
                    || !event_triggers_exist(conn)?
                    || !event_provenance_instance_present(conn)?
                {
                    return Ok((0, false));
                }
                let present =
                    count_owned_events(conn, &record.run_id).map_err(KernelError::from)?;
                Ok((present, true))
            })
        })?)?;
        (present, record.event_inserts.len(), verified)
    } else {
        let (present, expected) = if record.event_inserts.is_empty() {
            let present = required(store.with_connection(true, |conn| {
                chunked_ids(conn, &record.imported_event_ids, count_ids_present)
            })?)?;
            (present, record.imported_event_ids.len())
        } else {
            let present = required(store.with_connection(true, |conn| {
                count_event_inserts(conn, &record.event_inserts)
            })?)?;
            (present, record.event_inserts.len())
        };
        (present, expected, false)
    };
    let expected = if record.rolled_back {
        0
    } else {
        security_expected
    };
    let (observability_present, observability_expected_len, observability_verified) = if record
        .transactional
    {
        let (present, verified) = required(observability_store.with_connection(true, |conn| {
            read_snapshot(conn, |conn| {
                if !crate::observability::provenance_exists(conn)?
                    || !crate::observability::triggers_exist(conn)?
                    || !crate::observability::instance_present(conn)?
                {
                    return Ok((0, false));
                }
                let present = crate::observability::count_owned_rows(conn, &record.run_id)?;
                Ok((present, true))
            })
        })?)?;
        (present, record.observability_inserts.len(), verified)
    } else {
        let (present, expected) = if record.observability_inserts.is_empty() {
            let present = required(observability_store.with_connection(true, |conn| {
                crate::observability::chunked_rowids(
                    conn,
                    &record.imported_observability_rowids,
                    crate::observability::count_rowids_present,
                )
            })?)?;
            (present, record.imported_observability_rowids.len())
        } else {
            let present = required(observability_store.with_connection(true, |conn| {
                count_observability_inserts(conn, &record.observability_inserts)
            })?)?;
            (present, record.observability_inserts.len())
        };
        (present, expected, false)
    };
    let observability_expected = if record.rolled_back {
        0
    } else {
        observability_expected_len
    };
    let sources = record
        .sources
        .iter()
        .map(|item| SourceVerification {
            dir: item.dir.clone(),
            sqlite_unchanged: item
                .sqlite_identity
                .as_ref()
                .map(|identity| identity_matches(&item.dir, "security-events.db", identity)),
            sqlite_wal_unchanged: item.sqlite_wal_identity.as_ref().map(|identity| {
                wal_identity_matches(&item.dir, "security-events.db-wal", identity)
            }),
            jsonl_unchanged: item
                .jsonl_identity
                .as_ref()
                .map(|identity| identity_matches(&item.dir, "security-events.jsonl", identity)),
            observability_sqlite_unchanged: item
                .observability
                .as_ref()
                .and_then(|observability| observability.sqlite_identity.as_ref())
                .map(|identity| {
                    crate::observability::identity_matches(&item.dir, "observability.db", identity)
                }),
            observability_sqlite_wal_unchanged: item
                .observability
                .as_ref()
                .and_then(|observability| observability.sqlite_wal_identity.as_ref())
                .map(|identity| wal_identity_matches(&item.dir, "observability.db-wal", identity)),
            observability_jsonl_unchanged: item
                .observability
                .as_ref()
                .and_then(|observability| observability.jsonl_identity.as_ref())
                .map(|identity| {
                    crate::observability::identity_matches(
                        &item.dir,
                        "observability.jsonl",
                        identity,
                    )
                }),
        })
        .collect();
    Ok(RunVerification {
        run_id: record.run_id.clone(),
        rolled_back: record.rolled_back,
        expected_present: expected as u64,
        present,
        observability_expected_present: observability_expected as u64,
        observability_present,
        provenance_verified: security_verified && observability_verified,
        ok: security_verified
            && observability_verified
            && present == expected as u64
            && observability_present == observability_expected as u64,
        sources,
    })
}

/// Runs `read` in one deferred read transaction on the store's connection.
///
/// The snapshot is taken at the first read, so a generation check and the
/// count it authorizes see one schema generation even while another writer
/// repairs the destination.
fn read_snapshot<T>(
    conn: &Connection,
    read: impl FnOnce(&Connection) -> Result<T, KernelError>,
) -> Result<T, KernelError> {
    conn.execute_batch("BEGIN DEFERRED")?;
    match read(conn) {
        Ok(value) => {
            conn.execute_batch("COMMIT")?;
            Ok(value)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

fn identity_matches(dir: &str, file: &str, identity: &FileIdentity) -> bool {
    let path = Path::new(dir).join(file);
    let Ok(meta) = fs::symlink_metadata(&path) else {
        return false;
    };
    // The full captured identity: an in-place append keeps dev/ino but grows
    // the file, so size, mtime and ctime are what distinguish real drift from
    // a replaced file.
    identity.matches_metadata(&meta)
}

/// Removes the rows journaled runs imported.
///
/// # Errors
///
/// Fails when no selector is given, the run is unknown or already rolled
/// back, or the destination refuses the deletes.
#[allow(clippy::too_many_lines)] // Selection, both stores' delete transactions, and markers stay in one function so their order is auditable.
pub fn rollback(
    destination: &Path,
    run_id: Option<&str>,
    all: bool,
) -> Result<RollbackReport, crate::MigratorError> {
    if run_id.is_none() && !all {
        return Err(crate::MigratorError::Journal {
            path: journal::journal_path(destination).display().to_string(),
            reason: "pass --run-id or --all".to_owned(),
        });
    }
    require_canonical_destination(destination)?;
    let journal_path = journal::journal_path(destination);
    // The write lock covers the whole delete-and-mark sequence: a concurrent
    // apply cannot journal new batches while their rows are being removed.
    let Some(mut lock) = journal::JournalLock::acquire_write(&journal_path)? else {
        return Err(crate::MigratorError::RunNotFound(
            run_id.unwrap_or("<any>").to_owned(),
        ));
    };
    let records = journal::load(&journal_path)?;
    if records.is_empty() {
        return Err(crate::MigratorError::RunNotFound(
            run_id.unwrap_or("<any>").to_owned(),
        ));
    }

    let mut targets: Vec<usize> = Vec::new();
    if let Some(id) = run_id {
        let index = records
            .iter()
            .position(|record| record.run_id == id)
            .ok_or_else(|| crate::MigratorError::RunNotFound(id.to_owned()))?;
        if records[index].rolled_back {
            return Err(crate::MigratorError::AlreadyRolledBack(id.to_owned()));
        }
        targets.push(index);
    } else {
        for (index, record) in records.iter().enumerate() {
            if !record.rolled_back {
                targets.push(index);
            }
        }
    }

    // A journal written before transaction-bound provenance cannot prove
    // which rows a run inserted: refusing here, before any destination work,
    // keeps its id lists from being treated as deletion targets.
    for index in &targets {
        let record = &records[*index];
        if !record.transactional {
            return Err(crate::MigratorError::LegacyProvenance(
                record.run_id.clone(),
            ));
        }
    }

    // Refuse before any write-open when the provenance that makes deletion
    // provable is gone: read-only checks cannot recreate it, so a missing
    // table is reported instead of silently turning into "nothing to delete".
    preflight_destination(destination, &records)?;

    let store = open_destination(destination)?;
    let observability_destination = crate::observability::destination_for(destination);
    let observability_store = crate::observability::open_destination(&observability_destination)?;
    let event_provenance = required(store.with_connection(true, |conn| {
        provenance_table_exists(conn, EVENT_PROVENANCE_TABLE)
    })?)?;
    let observability_provenance = required(
        observability_store.with_connection(true, crate::observability::provenance_exists)?,
    )?;
    if !event_provenance || !observability_provenance {
        return Err(crate::MigratorError::DestinationUnusable {
            path: destination.display().to_string(),
            reason: "the migration provenance table is missing; rollback cannot prove which \
                     rows these runs inserted"
                .to_owned(),
        });
    }
    // The deletes validate the existing generation witness inside their own
    // write transaction: reinstalling a missing trigger here would bless
    // provenance that stopped describing the live table after the read-only
    // preflight.
    let mut runs = Vec::new();
    let now = asc_security_events::timestamp::now_iso();
    for index in targets {
        let record = &records[index];
        let removed = match required(
            store.with_connection(true, |conn| delete_owned_events(conn, &record.run_id))?,
        )? {
            DeleteOutcome::Removed(removed) => removed,
            DeleteOutcome::GenerationChanged => {
                return Err(crate::MigratorError::DestinationUnusable {
                    path: destination.display().to_string(),
                    reason: "the security-event provenance generation changed before its \
                             rollback deletes; refusing to delete rows whose ownership can no \
                             longer be proved"
                        .to_owned(),
                });
            }
        };
        let observability_removed =
            match required(observability_store.with_connection(true, |conn| {
                crate::observability::delete_owned_rows(conn, &record.run_id)
            })?)? {
                DeleteOutcome::Removed(removed) => removed,
                DeleteOutcome::GenerationChanged => {
                    return Err(crate::MigratorError::DestinationUnusable {
                        path: observability_destination.display().to_string(),
                        reason: "the observability provenance generation changed before its \
                                 rollback deletes; refusing to delete rows whose ownership can \
                                 no longer be proved"
                            .to_owned(),
                    });
                }
            };
        // Deletes are idempotent and provenance-bound, so a crash between
        // them and this marker is repaired by re-running rollback; the marker
        // is appended, never rewritten over other evidence.
        lock.append_rollback(&record.run_id, &now)?;
        runs.push(RolledBackRun {
            run_id: record.run_id.clone(),
            requested: record.event_inserts.len() as u64,
            removed,
            observability_requested: record.observability_inserts.len() as u64,
            observability_removed,
        });
    }

    Ok(RollbackReport {
        destination: destination.display().to_string(),
        runs,
    })
}

/// Counts how many journaled event rows are still present exactly as
/// inserted (same id and same verified owner).
fn count_event_inserts(conn: &Connection, inserts: &[EventInsert]) -> Result<u64, KernelError> {
    let mut total = 0u64;
    for chunk in inserts.chunks(ID_CHUNK) {
        for insert in chunk {
            let present: i64 = conn.query_row(
                "SELECT COUNT(*) FROM security_events WHERE event_id = ?1 AND uid = ?2",
                rusqlite::params![insert.event_id, i64::from(insert.owner_uid)],
                |row| row.get(0),
            )?;
            total += u64::try_from(present).expect("COUNT(*) is never negative");
        }
    }
    Ok(total)
}

/// Counts the destination rows the provenance table attributes to one run,
/// only while the row still carries the owner recorded with it.
fn count_owned_events(conn: &Connection, run_id: &str) -> Result<u64, rusqlite::Error> {
    conn.query_row(
        "SELECT COUNT(*) FROM migrator_event_inserts p JOIN security_events s \
         ON s.event_id = p.event_id AND s.uid = p.owner_uid \
         WHERE p.migration_run_id = ?1",
        [run_id],
        |row| row.get::<_, i64>(0),
    )
    .map(|count| u64::try_from(count).expect("COUNT(*) is never negative"))
}

/// Result of one run's provenance-bound delete transaction.
pub(crate) enum DeleteOutcome {
    /// Rows removed and their provenance.
    Removed(u64),
    /// The provenance witness no longer describes the live table; nothing
    /// was deleted.
    GenerationChanged,
}

/// Deletes the rows the provenance table attributes to one run, then the
/// provenance rows themselves, in a single transaction.
///
/// The ids are materialized before any delete: the destination's provenance
/// triggers remove provenance rows as their business rows go, so a subquery
/// re-evaluating against the provenance table during the delete could shrink
/// under itself. Idempotent: a retried rollback finds no provenance rows and
/// removes nothing. A row whose content or owner changed since the insert no
/// longer matches the join and is left alone.
///
/// The generation witness is revalidated after `BEGIN IMMEDIATE`: no other
/// writer can drop or move the triggers between that check and the deletes,
/// so a schema change after the read-only preflight refuses here instead of
/// deleting rows it can no longer attribute. Missing triggers are never
/// recreated: their absence is the evidence that the table generation
/// changed.
fn delete_owned_events(conn: &Connection, run_id: &str) -> Result<DeleteOutcome, KernelError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let outcome = (|| -> Result<DeleteOutcome, KernelError> {
        if !provenance_table_exists(conn, EVENT_PROVENANCE_TABLE)?
            || !event_triggers_exist(conn)?
            || !event_provenance_instance_present(conn)?
        {
            return Ok(DeleteOutcome::GenerationChanged);
        }
        let ids: Vec<String> = {
            let mut statement = conn.prepare(
                "SELECT p.event_id FROM migrator_event_inserts p JOIN security_events s \
                 ON s.event_id = p.event_id AND s.uid = p.owner_uid \
                 WHERE p.migration_run_id = ?1",
            )?;
            let rows = statement.query_map([run_id], |row| row.get::<_, String>(0))?;
            rows.collect::<Result<Vec<_>, _>>()?
        };
        let mut removed = 0u64;
        for event_id in &ids {
            removed += conn.execute(
                "DELETE FROM security_events WHERE event_id = ?1",
                [event_id],
            )? as u64;
        }
        conn.execute(
            "DELETE FROM migrator_event_inserts WHERE migration_run_id = ?1",
            [run_id],
        )?;
        Ok(DeleteOutcome::Removed(removed))
    })();
    match outcome {
        Ok(DeleteOutcome::Removed(removed)) => {
            conn.execute_batch("COMMIT")?;
            Ok(DeleteOutcome::Removed(removed))
        }
        Ok(DeleteOutcome::GenerationChanged) => {
            let _ = conn.execute_batch("ROLLBACK");
            Ok(DeleteOutcome::GenerationChanged)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

/// Counts how many journaled observability rows are still present exactly as
/// inserted; a recycled id pointing at other content does not count.
fn count_observability_inserts(
    conn: &Connection,
    inserts: &[crate::journal::ObservabilityInsert],
) -> Result<u64, KernelError> {
    let mut total = 0u64;
    for chunk in inserts.chunks(ID_CHUNK) {
        for insert in chunk {
            total += crate::observability::count_insert_present(conn, insert)?;
        }
    }
    Ok(total)
}

fn chunked_ids(
    conn: &Connection,
    ids: &[String],
    operation: fn(&Connection, &[String]) -> Result<u64, rusqlite::Error>,
) -> Result<u64, KernelError> {
    let mut total = 0;
    for chunk in ids.chunks(ID_CHUNK) {
        total += operation(conn, chunk)?;
    }
    Ok(total)
}

fn count_ids_present(conn: &Connection, ids: &[String]) -> Result<u64, rusqlite::Error> {
    let placeholders = std::iter::repeat_n("?", ids.len())
        .collect::<Vec<_>>()
        .join(",");
    let sql = format!("SELECT COUNT(*) FROM security_events WHERE event_id IN ({placeholders})");
    conn.query_row(&sql, rusqlite::params_from_iter(ids.iter()), |row| {
        row.get::<_, i64>(0)
    })
    .map(|count| u64::try_from(count).expect("COUNT(*) is never negative"))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Initialization must not recreate a missing expiry trigger over
    /// provenance that an earlier run still owns. The read-only preflight
    /// passed before an independent writer rebuilt the business table, which
    /// dropped the triggers but left the provenance rows behind.
    #[test]
    fn initialization_refuses_to_recreate_a_witness_after_a_business_table_rebuild() {
        let home = tempfile::tempdir().unwrap();
        let destination = home.path().join("security-events.db");
        let store = open_destination(&destination).unwrap();
        store
            .with_connection(true, |conn| {
                assert_eq!(ensure_event_provenance(conn, false)?, ProvenanceInit::Ready);
                conn.execute(
                    "INSERT INTO migrator_event_inserts (event_id, migration_run_id, owner_uid) \
                     VALUES ('e1', 'run-a', 1001)",
                    [],
                )?;
                // Rebuild after the preflight: the triggers go with the old
                // table, the stale provenance row survives.
                conn.execute_batch(
                    "DROP TABLE security_events; \
                     CREATE TABLE security_events (event_id TEXT PRIMARY KEY NOT NULL);",
                )?;
                assert_eq!(
                    ensure_event_provenance(conn, false)?,
                    ProvenanceInit::WitnessLost
                );
                assert!(
                    !event_triggers_exist(conn)?,
                    "a lost witness must not be recreated over existing provenance"
                );
                Ok(())
            })
            .unwrap();
    }

    /// The provenance table can be dropped between the read-only preflight
    /// and initialization while the journal still records an unrolled-back
    /// run. Recreating it empty would make a later rollback read "this run
    /// owned nothing" while its imported rows remain, so initialization must
    /// refuse and leave the table missing.
    #[test]
    fn initialization_refuses_a_lost_provenance_table_with_an_active_run() {
        let home = tempfile::tempdir().unwrap();
        let destination = home.path().join("security-events.db");
        let store = open_destination(&destination).unwrap();
        store
            .with_connection(true, |conn| {
                assert_eq!(ensure_event_provenance(conn, false)?, ProvenanceInit::Ready);
                conn.execute_batch("DROP TABLE migrator_event_inserts")?;
                assert_eq!(
                    ensure_event_provenance(conn, true)?,
                    ProvenanceInit::WitnessLost
                );
                assert!(
                    !provenance_table_exists(conn, EVENT_PROVENANCE_TABLE)?,
                    "refusing must roll back the create instead of bootstrapping an empty table"
                );
                Ok(())
            })
            .unwrap();
    }

    /// A same-schema empty replacement keeps the trigger names attached to
    /// the business table, so only the missing instance marker reveals that
    /// the ownership an active run recorded is gone.
    #[test]
    fn initialization_refuses_a_replaced_provenance_table_with_an_active_run() {
        let home = tempfile::tempdir().unwrap();
        let destination = home.path().join("security-events.db");
        let store = open_destination(&destination).unwrap();
        store
            .with_connection(true, |conn| {
                ensure_event_provenance(conn, false)?;
                conn.execute(
                    "INSERT INTO migrator_event_inserts (event_id, migration_run_id, owner_uid) \
                     VALUES ('e1', 'run-a', 1001)",
                    [],
                )?;
                conn.execute_batch(
                    "DROP TABLE migrator_event_inserts; \
                     CREATE TABLE migrator_event_inserts (event_id TEXT PRIMARY KEY NOT NULL, \
                     migration_run_id TEXT NOT NULL, owner_uid INTEGER NOT NULL) WITHOUT ROWID",
                )?;
                assert_eq!(
                    ensure_event_provenance(conn, true)?,
                    ProvenanceInit::WitnessLost
                );
                let rows: i64 =
                    conn.query_row("SELECT COUNT(*) FROM migrator_event_inserts", [], |row| {
                        row.get(0)
                    })?;
                assert_eq!(rows, 0, "a replacement must not be adopted as first use");
                Ok(())
            })
            .unwrap();
    }

    /// Without an active run there is no ownership to protect: an empty
    /// table left by a completed rollback, or one created by a build without
    /// the marker, gets the marker installed instead of being refused.
    #[test]
    fn initialization_adopts_a_markerless_empty_table_without_active_runs() {
        let home = tempfile::tempdir().unwrap();
        let destination = home.path().join("security-events.db");
        let store = open_destination(&destination).unwrap();
        store
            .with_connection(true, |conn| {
                ensure_event_provenance(conn, false)?;
                conn.execute_batch(
                    "DROP TABLE migrator_event_inserts; \
                     CREATE TABLE migrator_event_inserts (event_id TEXT PRIMARY KEY NOT NULL, \
                     migration_run_id TEXT NOT NULL, owner_uid INTEGER NOT NULL) WITHOUT ROWID",
                )?;
                assert_eq!(ensure_event_provenance(conn, false)?, ProvenanceInit::Ready);
                assert!(event_provenance_instance_present(conn)?);
                Ok(())
            })
            .unwrap();
    }

    /// Rollback's delete transaction must refuse a same-schema replacement of
    /// the provenance table: the table name and triggers survive, but the
    /// rows that would prove ownership are gone, so reporting "removed
    /// nothing" would certify an unproven removal.
    #[test]
    fn rollback_delete_refuses_a_replaced_provenance_table() {
        let home = tempfile::tempdir().unwrap();
        let destination = home.path().join("security-events.db");
        let store = open_destination(&destination).unwrap();
        store
            .with_connection(true, |conn| {
                ensure_event_provenance(conn, false)?;
                conn.execute_batch(
                    "DROP TABLE migrator_event_inserts; \
                     CREATE TABLE migrator_event_inserts (event_id TEXT PRIMARY KEY NOT NULL, \
                     migration_run_id TEXT NOT NULL, owner_uid INTEGER NOT NULL) WITHOUT ROWID",
                )?;
                let outcome = delete_owned_events(conn, "run-a")?;
                assert!(matches!(outcome, DeleteOutcome::GenerationChanged));
                Ok(())
            })
            .unwrap();
    }

    /// Rollback's delete transaction must refuse when the expiry witness is
    /// gone, and must not put it back: recreating the triggers would bless
    /// provenance that no longer describes the live table.
    #[test]
    fn rollback_delete_refuses_without_recreating_expiry_triggers() {
        let home = tempfile::tempdir().unwrap();
        let destination = home.path().join("security-events.db");
        let store = open_destination(&destination).unwrap();
        store
            .with_connection(true, |conn| {
                ensure_event_provenance(conn, false)?;
                conn.execute_batch(
                    "DROP TRIGGER migrator_event_inserts_expire_delete; \
                     DROP TRIGGER migrator_event_inserts_expire_update",
                )?;
                let outcome = delete_owned_events(conn, "run")?;
                assert!(matches!(outcome, DeleteOutcome::GenerationChanged));
                assert!(
                    !event_triggers_exist(conn)?,
                    "rollback must not recreate a missing generation witness"
                );
                Ok(())
            })
            .unwrap();
    }
}
