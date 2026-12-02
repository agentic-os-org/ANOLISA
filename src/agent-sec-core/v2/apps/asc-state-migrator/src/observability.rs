//! Observability import into the owner-aware v2 system store (#6605 phase 5).
//!
//! The v1 observability stream has no owner field and no stable identifier,
//! which shapes everything here:
//!
//! * the destination is the system store's own schema — the v1 shape plus the
//!   converged `uid` column — so imported rows carry the **verified** source
//!   owner and nothing else decides who can see them later;
//! * idempotency cannot ride an `event_id` conflict clause. A row is matched
//!   by its owner, its scalar columns and the **semantic** content of its two
//!   JSON blobs: v1 wrote them through `json.dumps` (default `", "` /
//!   `": "` separators) while recovery lines are compact, so byte equality
//!   would duplicate the same event whenever the two streams encode it
//!   differently;
//! * rollback and verification must bind to the **inserted** row, not to a
//!   bare id: the destination's `id` is a rowid alias, so pruning and reuse
//!   can point the same id at unrelated content.

use std::borrow::Cow;
use std::collections::HashSet;
use std::fs;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};

use asc_observability::{OBSERVABILITY_SQLITE_SCHEMA_VERSION, ObservabilityRecord};
use asc_persistence_sqlite::observability::OBSERVABILITY_TABLES;
use asc_sqlite_kernel::{KernelError, SqliteStore};
use rusqlite::Connection;

use crate::journal::{ObservabilityInsert, ObservabilitySourceStats, RunJournal};
use crate::source::{
    self, FileIdentity, JsonlScan, ObservabilitySourceRow, ObservabilitySqliteScan,
};

/// The insert statement of the observability system store.
const INSERT_SQL: &str = "INSERT INTO observability_events (hook, observed_at, \
     observed_at_epoch, session_id, run_id, metrics_json, metadata_json, call_id, tool_call_id, \
     uid) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)";

/// Candidate lookup: everything except the JSON blobs, which are compared
/// semantically in Rust after the fetch.
///
/// `observed_at` (the wire text) pins the instant exactly as the source wrote
/// it; two rows that spell the same instant differently are different content.
/// `call_id` / `tool_call_id` compare with `IS` so `NULL` matches `NULL`.
const FIND_CANDIDATES_SQL: &str = "SELECT id, metrics_json, metadata_json FROM \
     observability_events WHERE uid = ?1 AND hook = ?2 AND observed_at = ?3 AND \
     session_id = ?4 AND run_id = ?5 AND call_id IS ?6 AND tool_call_id IS ?7";

/// Finds one exact inserted row by id, owner and full content.
///
/// This is the binding verification and rollback use: a recycled id pointing
/// at different content does not match.
const FIND_INSERT_SQL: &str = "SELECT COUNT(*) FROM observability_events WHERE id = ?1 AND \
     uid = ?2 AND hook = ?3 AND observed_at = ?4 AND session_id = ?5 AND run_id = ?6 AND \
     metrics_json = ?7 AND metadata_json = ?8 AND call_id IS ?9 AND tool_call_id IS ?10";

/// Deletes one exact inserted row; the `WHERE` clause is `FIND_INSERT_SQL`'s.
const DELETE_INSERT_SQL: &str = "DELETE FROM observability_events WHERE id = ?1 AND \
     uid = ?2 AND hook = ?3 AND observed_at = ?4 AND session_id = ?5 AND run_id = ?6 AND \
     metrics_json = ?7 AND metadata_json = ?8 AND call_id IS ?9 AND tool_call_id IS ?10";

/// Returns the observability destination that pairs with a security-events
/// destination.
///
/// Both streams live in the daemon's data directory, so the observability
/// system store is the `observability.db` beside the security-events database
/// the operator named — the same rule the daemon's own resolution produces.
#[must_use]
pub fn destination_for(security_destination: &Path) -> PathBuf {
    security_destination
        .parent()
        .unwrap_or(security_destination)
        .join("observability.db")
}

/// Opens the observability system store and forces schema convergence.
///
/// A missing file is created; a v1-shaped file (revision 1, no `uid`)
/// converges in place, because the schema version moved past 1 and the
/// kernel cannot take its version-match fast path.
///
/// # Errors
///
/// Propagates kernel open/convergence failures.
pub fn open_destination(path: &Path) -> Result<SqliteStore, crate::MigratorError> {
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
        && !parent.exists()
    {
        fs::create_dir_all(parent)?;
        fs::set_permissions(parent, fs::Permissions::from_mode(0o700))?;
    }
    let store = SqliteStore::new(
        path,
        false,
        OBSERVABILITY_SQLITE_SCHEMA_VERSION,
        OBSERVABILITY_TABLES,
        None,
        asc_observability::OBSERVABILITY_LOG_PREFIX,
    )?;
    store.with_connection(true, |_| Ok(()))?;
    Ok(store)
}

/// Opens the observability system store read-only for `verify`, without
/// creating or converging anything.
///
/// # Errors
///
/// Fails when the store file does not exist: verification is read-only, so a
/// missing database is an error, not something to create.
pub fn open_destination_readonly(path: &Path) -> Result<SqliteStore, crate::MigratorError> {
    if !path.is_file() {
        return Err(crate::MigratorError::DestinationUnusable {
            path: path.display().to_string(),
            reason: "observability destination does not exist; run apply first".to_owned(),
        });
    }
    Ok(SqliteStore::new(
        path,
        true,
        OBSERVABILITY_SQLITE_SCHEMA_VERSION,
        OBSERVABILITY_TABLES,
        None,
        asc_observability::OBSERVABILITY_LOG_PREFIX,
    )?)
}

/// The content identity of one observability row under one owner.
///
/// The JSON blobs are compared semantically: the same object re-serialized
/// with different spacing (v1's `json.dumps` versus compact JSON) is the same
/// content.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct RowKey {
    /// Verified owner the row carries.
    pub owner: u32,
    /// Hook name as stored.
    pub hook: String,
    /// Wire-format observation timestamp.
    pub observed_at: String,
    /// Session correlation.
    pub session_id: String,
    /// Run correlation.
    pub run_id: String,
    /// Metrics object, normalized.
    pub metrics_json: String,
    /// Metadata object, normalized.
    pub metadata_json: String,
    /// Optional LLM call correlation.
    pub call_id: Option<String>,
    /// Optional tool call correlation.
    pub tool_call_id: Option<String>,
}

impl RowKey {
    fn of(owner: u32, row: &ObservabilitySourceRow) -> Self {
        Self {
            owner,
            hook: row.hook.clone(),
            observed_at: row.observed_at.clone(),
            session_id: row.session_id.clone(),
            run_id: row.run_id.clone(),
            metrics_json: normalize_json(&row.metrics_json).into_owned(),
            metadata_json: normalize_json(&row.metadata_json).into_owned(),
            call_id: row.call_id.clone(),
            tool_call_id: row.tool_call_id.clone(),
        }
    }
}

/// Re-serializes a JSON object compactly so two spellings of the same object
/// compare equal.
///
/// `serde_json` is built with `preserve_order`, so key order survives and the
/// two encodings of one record normalize identically. Text that is not JSON
/// compares by its original bytes rather than disappearing.
fn normalize_json(text: &str) -> Cow<'_, str> {
    match serde_json::from_str::<serde_json::Value>(text) {
        Ok(value) => Cow::Owned(value.to_string()),
        Err(_) => Cow::Borrowed(text),
    }
}

/// Converts a recovered `JSONL` record into the row form the importer writes.
///
/// Metrics and metadata are re-serialized through the record's own
/// serialization — the same filtering the v1 `SQLite` writer applied — so a
/// recovered row lands exactly where the lost `SQLite` row would have.
///
/// # Errors
///
/// Returns a message when either JSON blob cannot be serialized.
fn row_of_record(record: &ObservabilityRecord) -> Result<ObservabilitySourceRow, String> {
    let metrics_json = record
        .metrics()
        .to_json_string()
        .map_err(|err| format!("metrics must be an object: {err}"))?;
    let metadata_json = record
        .metadata()
        .to_json_string()
        .map_err(|err| format!("metadata must be an object: {err}"))?;
    let metadata = record.metadata();
    Ok(ObservabilitySourceRow {
        hook: record.hook().as_str().to_owned(),
        observed_at: record.observed_at_iso(),
        observed_at_epoch: record.observed_at_epoch(),
        session_id: metadata.session_id.clone(),
        run_id: metadata.run_id.clone(),
        metrics_json,
        metadata_json,
        call_id: metadata.call_id.clone(),
        tool_call_id: metadata.tool_call_id.clone(),
    })
}

/// Finds a row by semantic content, or inserts it. Returns
/// `(inserted, destination id)`.
///
/// The id of an already-present row is returned for counting only; the
/// caller does not claim it, because this run did not insert it.
fn find_or_insert(
    conn: &Connection,
    owner_uid: u32,
    row: &ObservabilitySourceRow,
) -> Result<(bool, i64), KernelError> {
    let found = find_existing(conn, owner_uid, row)?;
    if let Some(id) = found {
        return Ok((false, id));
    }
    conn.execute(
        INSERT_SQL,
        rusqlite::params![
            row.hook,
            row.observed_at,
            row.observed_at_epoch,
            row.session_id,
            row.run_id,
            row.metrics_json,
            row.metadata_json,
            row.call_id,
            row.tool_call_id,
            i64::from(owner_uid),
        ],
    )?;
    Ok((true, conn.last_insert_rowid()))
}

fn find_existing(
    conn: &Connection,
    owner_uid: u32,
    row: &ObservabilitySourceRow,
) -> Result<Option<i64>, KernelError> {
    let wanted_metrics = normalize_json(&row.metrics_json);
    let wanted_metadata = normalize_json(&row.metadata_json);
    let mut statement = conn.prepare(FIND_CANDIDATES_SQL)?;
    let mut candidates = statement.query(rusqlite::params![
        i64::from(owner_uid),
        row.hook,
        row.observed_at,
        row.session_id,
        row.run_id,
        row.call_id,
        row.tool_call_id,
    ])?;
    while let Some(candidate) = candidates.next()? {
        let id: i64 = candidate.get(0)?;
        let metrics: String = candidate.get(1)?;
        let metadata: String = candidate.get(2)?;
        if normalize_json(&metrics) == wanted_metrics
            && normalize_json(&metadata) == wanted_metadata
        {
            return Ok(Some(id));
        }
    }
    Ok(None)
}

/// Import state shared by one apply run's observability passes.
pub struct ObservabilityImport<'a> {
    /// The observability system store.
    store: &'a SqliteStore,
    /// Retention cutoff in epoch seconds; `None` imports every age.
    cutoff: Option<f64>,
    /// Content keys this run already handled, for cross-source counting.
    seen: &'a mut HashSet<RowKey>,
    /// The run journal; provenance is written before each batch commits.
    journal: &'a mut RunJournal,
}

impl<'a> ObservabilityImport<'a> {
    /// Builds the per-run import state.
    pub fn new(
        store: &'a SqliteStore,
        cutoff: Option<f64>,
        seen: &'a mut HashSet<RowKey>,
        journal: &'a mut RunJournal,
    ) -> Self {
        Self {
            store,
            cutoff,
            seen,
            journal,
        }
    }

    /// Reads the source's observability `SQLite` stream in batches and inserts
    /// every row that survives the retention cutoff and the run-wide dedup.
    ///
    /// Each batch is one destination transaction whose provenance line is
    /// fsynced before the commit, mirroring the security-events pass.
    ///
    /// # Errors
    ///
    /// Propagates source read, destination insert and journal failures.
    pub fn sqlite_pass(
        &mut self,
        scan: &ObservabilitySqliteScan,
        owner_uid: u32,
        stats: &mut ObservabilitySourceStats,
    ) -> Result<(), crate::MigratorError> {
        let src = source::open_read_only(scan.snapshot_db())?;
        let mut last_rowid = 0i64;
        loop {
            let batch = source::read_observability_batch(&src, last_rowid)?;
            if batch.is_empty() {
                break;
            }
            last_rowid = batch.last().map_or(last_rowid, |(rowid, _)| *rowid);
            stats.sqlite_rows_read += batch.len() as u64;

            let mut survivors: Vec<&ObservabilitySourceRow> = Vec::new();
            for (_, row) in &batch {
                if let Some(cutoff) = self.cutoff
                    && row.observed_at_epoch < cutoff
                {
                    stats.retention_skipped += 1;
                    continue;
                }
                if !self.seen.insert(RowKey::of(owner_uid, row)) {
                    stats.duplicates_cross_source += 1;
                    continue;
                }
                survivors.push(row);
            }

            let store = self.store;
            let journal = &mut *self.journal;
            let mut journal_error: Option<crate::MigratorError> = None;
            let results = store.with_connection(true, |conn| {
                insert_batch(conn, owner_uid, &survivors, journal, &mut journal_error)
            })?;
            let results = crate::import::required(results)?;
            if let Some(err) = journal_error {
                return Err(err);
            }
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

    /// Fills observability gaps the `SQLite` stream is missing from the `JSONL`
    /// stream.
    ///
    /// This pass is explicit (`--recover-observability-jsonl`): the stream has
    /// no stable id, so recovery matches rows by semantic content and stays an
    /// operator decision. Malformed recovery lines are counted, not fatal; a
    /// destination or journal failure is.
    ///
    /// # Errors
    ///
    /// Propagates destination and journal failures and stream-open failures.
    pub fn jsonl_pass(
        &mut self,
        scan: &JsonlScan,
        owner_uid: u32,
        stats: &mut ObservabilitySourceStats,
    ) -> Result<(), crate::MigratorError> {
        let mut fatal: Option<crate::MigratorError> = None;
        let mut journal_error: Option<crate::MigratorError> = None;
        let store = self.store;
        let journal = &mut *self.journal;
        source::for_each_observability_jsonl_record(scan, |record| {
            let Ok(record) = record else {
                stats.malformed_jsonl += 1;
                return;
            };
            stats.jsonl_records_read += 1;
            let Ok(row) = row_of_record(&record) else {
                stats.malformed_jsonl += 1;
                return;
            };
            if let Some(cutoff) = self.cutoff
                && row.observed_at_epoch < cutoff
            {
                stats.retention_skipped += 1;
                return;
            }
            if !self.seen.insert(RowKey::of(owner_uid, &row)) {
                stats.duplicates_cross_source += 1;
                return;
            }
            match store.with_connection(true, |conn| {
                insert_one(conn, owner_uid, &row, journal, &mut journal_error)
            }) {
                Ok(Some(inserted)) => {
                    if inserted {
                        stats.imported += 1;
                    } else {
                        stats.duplicates_existing += 1;
                    }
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

/// Inserts one batch transactionally and journals the inserted rows before
/// committing.
///
/// A journal failure rolls the destination transaction back: a committed
/// batch is never allowed to lack provenance.
fn insert_batch(
    conn: &Connection,
    owner_uid: u32,
    rows: &[&ObservabilitySourceRow],
    journal: &mut RunJournal,
    journal_error: &mut Option<crate::MigratorError>,
) -> Result<Vec<bool>, KernelError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let mut inserted_flags = Vec::with_capacity(rows.len());
    let mut inserts: Vec<ObservabilityInsert> = Vec::new();
    let outcome = (|| -> Result<(), KernelError> {
        for row in rows {
            let (inserted, id) = find_or_insert(conn, owner_uid, row)?;
            inserted_flags.push(inserted);
            if inserted {
                inserts.push(ObservabilityInsert::of(owner_uid, id, row));
            }
        }
        Ok(())
    })();
    match outcome {
        Ok(()) => {
            if let Err(err) = journal.observability_batch(&inserts) {
                let _ = conn.execute_batch("ROLLBACK");
                *journal_error = Some(err);
                // The real error travels through `journal_error`; this only
                // aborts the store operation.
                return Err(KernelError::Sqlite(rusqlite::Error::InvalidQuery));
            }
            conn.execute_batch("COMMIT")?;
            Ok(inserted_flags)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
}

/// Inserts one recovery row transactionally and journals it before the
/// commit.
fn insert_one(
    conn: &Connection,
    owner_uid: u32,
    row: &ObservabilitySourceRow,
    journal: &mut RunJournal,
    journal_error: &mut Option<crate::MigratorError>,
) -> Result<bool, KernelError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let (inserted, id) = match find_or_insert(conn, owner_uid, row) {
        Ok(result) => result,
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err);
        }
    };
    if inserted {
        let evidence = ObservabilityInsert::of(owner_uid, id, row);
        if let Err(err) = journal.observability_batch(&[evidence]) {
            let _ = conn.execute_batch("ROLLBACK");
            *journal_error = Some(err);
            return Err(KernelError::Sqlite(rusqlite::Error::InvalidQuery));
        }
    }
    conn.execute_batch("COMMIT")?;
    Ok(inserted)
}

/// Returns whether one journaled observability row is still present exactly
/// as inserted.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn count_insert_present(
    conn: &Connection,
    insert: &ObservabilityInsert,
) -> Result<u64, rusqlite::Error> {
    conn.query_row(
        FIND_INSERT_SQL,
        rusqlite::params![
            insert.id,
            i64::from(insert.owner_uid),
            insert.hook,
            insert.observed_at,
            insert.session_id,
            insert.run_id,
            insert.metrics_json,
            insert.metadata_json,
            insert.call_id,
            insert.tool_call_id,
        ],
        |row| row.get::<_, i64>(0),
    )
    .map(|count| u64::try_from(count).expect("COUNT(*) is never negative"))
}

/// Deletes one journaled observability row if it is still exactly as
/// inserted; a recycled id pointing elsewhere is left alone.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn delete_insert(
    conn: &Connection,
    insert: &ObservabilityInsert,
) -> Result<u64, rusqlite::Error> {
    conn.execute(
        DELETE_INSERT_SQL,
        rusqlite::params![
            insert.id,
            i64::from(insert.owner_uid),
            insert.hook,
            insert.observed_at,
            insert.session_id,
            insert.run_id,
            insert.metrics_json,
            insert.metadata_json,
            insert.call_id,
            insert.tool_call_id,
        ],
    )
    .map(|removed| removed as u64)
}

/// Returns how many of `ids` are still present in the observability store.
///
/// Legacy entries only: journals written before per-row evidence existed
/// recorded bare row ids.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn count_rowids_present(conn: &Connection, ids: &[i64]) -> Result<u64, rusqlite::Error> {
    let placeholders = std::iter::repeat_n("?", ids.len())
        .collect::<Vec<_>>()
        .join(",");
    let sql = format!("SELECT COUNT(*) FROM observability_events WHERE id IN ({placeholders})");
    conn.query_row(&sql, rusqlite::params_from_iter(ids.iter()), |row| {
        row.get::<_, i64>(0)
    })
    .map(|count| u64::try_from(count).expect("COUNT(*) is never negative"))
}

/// Deletes the observability rows `ids` names.
///
/// Legacy entries only; journals written before per-row evidence existed
/// recorded bare row ids.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn delete_rowids(conn: &Connection, ids: &[i64]) -> Result<u64, rusqlite::Error> {
    let placeholders = std::iter::repeat_n("?", ids.len())
        .collect::<Vec<_>>()
        .join(",");
    let sql = format!("DELETE FROM observability_events WHERE id IN ({placeholders})");
    conn.execute(&sql, rusqlite::params_from_iter(ids.iter()))
        .map(|removed| removed as u64)
}

/// Runs `operation` over `ids` in bounded batches.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn chunked_rowids(
    conn: &Connection,
    ids: &[i64],
    operation: fn(&Connection, &[i64]) -> Result<u64, rusqlite::Error>,
) -> Result<u64, KernelError> {
    let mut total = 0;
    for chunk in ids.chunks(crate::import::ID_CHUNK) {
        total += operation(conn, chunk)?;
    }
    Ok(total)
}

/// Re-checks one file identity against the file on disk now.
#[must_use]
pub fn identity_matches(dir: &str, file: &str, identity: &FileIdentity) -> bool {
    let path = Path::new(dir).join(file);
    let Ok(meta) = fs::symlink_metadata(&path) else {
        return false;
    };
    // The full captured identity: an in-place append keeps dev/ino but grows
    // the file, so size and mtime are what distinguish real drift from a
    // replaced file.
    meta.dev() == identity.dev
        && meta.ino() == identity.ino
        && meta.size() == identity.size
        && meta.mtime() == identity.mtime
}
