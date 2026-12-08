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
use std::os::unix::fs::PermissionsExt;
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

/// Provenance table of observability inserts, written by the same transaction
/// that inserts the row.
///
/// The v1 stream has no stable identifier, so the destination row id is the
/// only handle; the table records the full inserted content under that id so
/// verification and rollback can tell the inserted row apart from unrelated
/// content that later reuses the same id. The primary key is the id itself:
/// a later insert that recycles it overwrites this row in the same
/// transaction, which transfers ownership to that run.
pub const PROVENANCE_TABLE: &str = "migrator_observability_inserts";

/// Reserved id of the instance row proving that the provenance table is the
/// one this destination created.
///
/// Migration inserts take the rowid the store assigns, which is at least 1, so
/// the minimum possible id is free as a sentinel. See
/// [`crate::import::EVENT_PROVENANCE_TABLE`] for why the marker lives inside
/// the table itself.
const PROVENANCE_INSTANCE_ID: i64 = i64::MIN;

/// Reserved hook text of the instance marker row.
const PROVENANCE_INSTANCE_HOOK: &str = "\u{0}migrator-provenance-instance";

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
/// at different content does not match. `observed_at_epoch` is compared only
/// when the evidence carries it (`0` means a pre-epoch-field journal, whose
/// run is never trusted for ownership anyway).
const FIND_INSERT_SQL: &str = "SELECT COUNT(*) FROM observability_events WHERE id = ?1 AND \
     uid = ?2 AND hook = ?3 AND observed_at = ?4 AND session_id = ?5 AND run_id = ?6 AND \
     metrics_json = ?7 AND metadata_json = ?8 AND call_id IS ?9 AND tool_call_id IS ?10 AND \
     (observed_at_epoch = ?11 OR ?11 = 0.0)";

/// Deletes one exact inserted row; the `WHERE` clause is `FIND_INSERT_SQL`'s.
const DELETE_INSERT_SQL: &str = "DELETE FROM observability_events WHERE id = ?1 AND \
     uid = ?2 AND hook = ?3 AND observed_at = ?4 AND session_id = ?5 AND run_id = ?6 AND \
     metrics_json = ?7 AND metadata_json = ?8 AND call_id IS ?9 AND tool_call_id IS ?10 AND \
     (observed_at_epoch = ?11 OR ?11 = 0.0)";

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

/// Triggers that expire observability provenance with its business row.
///
/// `observability_events.id` is a rowid alias the v2 store may reuse after a
/// prune (`RecordRepository::prune` issues a plain `DELETE`), so provenance
/// must be deleted by the same statement: otherwise a recycled id would keep
/// the old run's payload and a later rollback could delete the new row.
const PROVENANCE_TRIGGERS: &str = "\
CREATE TRIGGER IF NOT EXISTS migrator_observability_inserts_expire_delete \
AFTER DELETE ON observability_events BEGIN \
DELETE FROM migrator_observability_inserts WHERE id = old.id; \
END; \
CREATE TRIGGER IF NOT EXISTS migrator_observability_inserts_expire_update \
AFTER UPDATE ON observability_events BEGIN \
DELETE FROM migrator_observability_inserts WHERE id = old.id; \
END;";

/// Creates the observability provenance table when it is missing.
///
/// Initialization runs in one write transaction that also validates the
/// existing evidence: provenance rows left by an earlier run mean the expiry
/// triggers may not be recreated if they are missing (see
/// [`crate::import::ensure_event_provenance`]). `active_run` says whether the
/// journal still holds an unrolled-back transactional run; with one, a
/// provenance table that is missing or lost its instance marker is refused
/// instead of recreated empty.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn ensure_provenance(
    conn: &Connection,
    active_run: bool,
) -> Result<crate::import::ProvenanceInit, KernelError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let outcome = (|| -> Result<crate::import::ProvenanceInit, KernelError> {
        let existed = provenance_exists(conn)?;
        if active_run && !existed {
            return Ok(crate::import::ProvenanceInit::WitnessLost);
        }
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS migrator_observability_inserts (\
             id INTEGER PRIMARY KEY NOT NULL, migration_run_id TEXT NOT NULL, \
             owner_uid INTEGER NOT NULL, hook TEXT NOT NULL, observed_at TEXT NOT NULL, \
             observed_at_epoch REAL NOT NULL, session_id TEXT NOT NULL, \
             correlation_run_id TEXT NOT NULL, metrics_json TEXT NOT NULL, \
             metadata_json TEXT NOT NULL, call_id TEXT, tool_call_id TEXT)",
        )?;
        if !instance_present(conn)? {
            if active_run {
                return Ok(crate::import::ProvenanceInit::WitnessLost);
            }
            install_instance(conn)?;
        }
        let owned: i64 = conn.query_row(
            &format!("SELECT COUNT(*) FROM {PROVENANCE_TABLE} WHERE id <> ?1"),
            [PROVENANCE_INSTANCE_ID],
            |row| row.get(0),
        )?;
        if owned > 0 && !triggers_exist(conn)? {
            return Ok(crate::import::ProvenanceInit::WitnessLost);
        }
        ensure_triggers(conn)?;
        Ok(crate::import::ProvenanceInit::Ready)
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
/// Verification uses this witness in the same read transaction as its count
/// so a markerless replacement table cannot be certified as an empty run.
pub(crate) fn instance_present(conn: &Connection) -> Result<bool, KernelError> {
    if !provenance_exists(conn)? {
        return Ok(false);
    }
    Ok(conn.query_row(
        &format!("SELECT EXISTS(SELECT 1 FROM {PROVENANCE_TABLE} WHERE id = ?1)"),
        [PROVENANCE_INSTANCE_ID],
        |row| row.get(0),
    )?)
}

/// Installs the instance marker of a provenance table that never carried one
/// and holds no active ownership.
fn install_instance(conn: &Connection) -> Result<(), KernelError> {
    conn.execute(
        &format!(
            "INSERT INTO {PROVENANCE_TABLE} \
             (id, migration_run_id, owner_uid, hook, observed_at, observed_at_epoch, \
              session_id, correlation_run_id, metrics_json, metadata_json) \
             VALUES (?1, '', 0, ?2, '', 0.0, '', '', '{{}}', '{{}}') \
             ON CONFLICT(id) DO NOTHING"
        ),
        rusqlite::params![PROVENANCE_INSTANCE_ID, PROVENANCE_INSTANCE_HOOK],
    )?;
    Ok(())
}

/// Installs the provenance-expiry triggers on an existing provenance table.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn ensure_triggers(conn: &Connection) -> Result<(), KernelError> {
    conn.execute_batch(PROVENANCE_TRIGGERS)?;
    Ok(())
}

const TRIGGER_NAMES: [&str; 2] = [
    "migrator_observability_inserts_expire_delete",
    "migrator_observability_inserts_expire_update",
];

/// Returns whether every provenance-expiry trigger is installed on the
/// observability table and still expires the observability provenance.
///
/// A business-table rebuild drops these triggers with the old table, and a
/// maintenance rename moves them to the renamed table; preflight and verify
/// use their absence from `observability_events` as the witness that journaled
/// row ids can no longer be trusted.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn triggers_exist(conn: &Connection) -> Result<bool, KernelError> {
    crate::import::triggers_exist(
        conn,
        &TRIGGER_NAMES,
        "observability_events",
        PROVENANCE_TABLE,
    )
}

/// Returns whether the observability provenance table exists.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn provenance_exists(conn: &Connection) -> Result<bool, KernelError> {
    Ok(conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?1)",
        [PROVENANCE_TABLE],
        |row| row.get(0),
    )?)
}

/// Records that the current transaction inserted (or re-took) one
/// observability row.
fn record_owner(
    conn: &Connection,
    migration_run_id: &str,
    insert: &ObservabilityInsert,
) -> Result<(), rusqlite::Error> {
    conn.execute(
        "INSERT INTO migrator_observability_inserts \
         (id, migration_run_id, owner_uid, hook, observed_at, observed_at_epoch, session_id, \
         correlation_run_id, metrics_json, metadata_json, call_id, tool_call_id) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12) \
         ON CONFLICT(id) DO UPDATE SET migration_run_id = excluded.migration_run_id, \
         owner_uid = excluded.owner_uid, hook = excluded.hook, \
         observed_at = excluded.observed_at, \
         observed_at_epoch = excluded.observed_at_epoch, \
         session_id = excluded.session_id, \
         correlation_run_id = excluded.correlation_run_id, \
         metrics_json = excluded.metrics_json, \
         metadata_json = excluded.metadata_json, call_id = excluded.call_id, \
         tool_call_id = excluded.tool_call_id",
        rusqlite::params![
            insert.id,
            migration_run_id,
            i64::from(insert.owner_uid),
            insert.hook,
            insert.observed_at,
            insert.observed_at_epoch,
            insert.session_id,
            insert.run_id,
            insert.metrics_json,
            insert.metadata_json,
            insert.call_id,
            insert.tool_call_id,
        ],
    )?;
    Ok(())
}

/// Reads the provenance rows one migration run owns.
fn owned_rows(
    conn: &Connection,
    migration_run_id: &str,
) -> Result<Vec<ObservabilityInsert>, rusqlite::Error> {
    let mut statement = conn.prepare(&format!(
        "SELECT id, owner_uid, hook, observed_at, observed_at_epoch, session_id, \
         correlation_run_id, metrics_json, metadata_json, call_id, tool_call_id \
         FROM {PROVENANCE_TABLE} WHERE migration_run_id = ?1"
    ))?;
    let rows = statement.query_map([migration_run_id], |row| {
        Ok(ObservabilityInsert {
            id: row.get(0)?,
            owner_uid: u32::try_from(row.get::<_, i64>(1)?).unwrap_or_default(),
            hook: row.get(2)?,
            observed_at: row.get(3)?,
            observed_at_epoch: row.get(4)?,
            session_id: row.get(5)?,
            run_id: row.get(6)?,
            metrics_json: row.get(7)?,
            metadata_json: row.get(8)?,
            call_id: row.get(9)?,
            tool_call_id: row.get(10)?,
        })
    })?;
    rows.collect()
}

/// Counts the destination rows the provenance table attributes to one run,
/// only while each row still matches the recorded content.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn count_owned_rows(conn: &Connection, migration_run_id: &str) -> Result<u64, KernelError> {
    let inserts = owned_rows(conn, migration_run_id)?;
    let mut total = 0u64;
    for insert in &inserts {
        total += count_insert_present(conn, insert)?;
    }
    Ok(total)
}

/// Deletes the rows the provenance table attributes to one run, then the
/// provenance rows themselves, in a single transaction.
///
/// Idempotent, and bound to the recorded content: a recycled id pointing at
/// other content is left alone.
///
/// The generation witness is revalidated after `BEGIN IMMEDIATE`, so a
/// business-table rebuild or rename after the read-only preflight refuses
/// here. A missing trigger is never recreated during rollback: its absence
/// is the evidence that the rows may no longer be this run's.
///
/// # Errors
///
/// Propagates `rusqlite` failures.
pub fn delete_owned_rows(
    conn: &Connection,
    migration_run_id: &str,
) -> Result<crate::import::DeleteOutcome, KernelError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let outcome = (|| -> Result<crate::import::DeleteOutcome, KernelError> {
        if !provenance_exists(conn)? || !triggers_exist(conn)? || !instance_present(conn)? {
            return Ok(crate::import::DeleteOutcome::GenerationChanged);
        }
        let inserts = owned_rows(conn, migration_run_id)?;
        let mut removed = 0u64;
        for insert in &inserts {
            removed += delete_insert(conn, insert)?;
        }
        conn.execute(
            &format!("DELETE FROM {PROVENANCE_TABLE} WHERE migration_run_id = ?1"),
            [migration_run_id],
        )?;
        Ok(crate::import::DeleteOutcome::Removed(removed))
    })();
    match outcome {
        Ok(crate::import::DeleteOutcome::Removed(removed)) => {
            conn.execute_batch("COMMIT")?;
            Ok(crate::import::DeleteOutcome::Removed(removed))
        }
        Ok(crate::import::DeleteOutcome::GenerationChanged) => {
            let _ = conn.execute_batch("ROLLBACK");
            Ok(crate::import::DeleteOutcome::GenerationChanged)
        }
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(err)
        }
    }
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
/// Object member order is sorted away, so the two encodings of one record
/// normalize identically even when their writers emitted the members in
/// different orders. Text that is not JSON compares by its original bytes
/// rather than disappearing.
fn normalize_json(text: &str) -> Cow<'_, str> {
    match canonicalize_json(text) {
        Some(canonical) => Cow::Owned(canonical),
        None => Cow::Borrowed(text),
    }
}

/// Compacts one complete JSON value without folding its numbers.
///
/// `serde_json::Value` parses integers outside `i64`/`u64` as `f64`, so
/// `18446744073709551616` and `18446744073709551617` both print as the same
/// float and two distinct events would dedupe into one. This tokenizer only
/// rewrites whitespace, string escaping, object member order and float
/// spelling; integer tokens and array order are kept verbatim. Members are
/// sorted so two spellings of the same object compare equal regardless of the
/// order their writers emitted. Returns `None` when the text is not exactly
/// one JSON value or an object repeats a member name (ambiguous), so the
/// caller can fall back to the raw bytes.
fn canonicalize_json(text: &str) -> Option<String> {
    let bytes = text.as_bytes();
    let mut position = 0;
    let mut out = String::with_capacity(text.len());
    skip_whitespace(bytes, &mut position);
    write_value(bytes, &mut position, &mut out)?;
    skip_whitespace(bytes, &mut position);
    (position == bytes.len()).then_some(out)
}

fn skip_whitespace(bytes: &[u8], position: &mut usize) {
    while matches!(bytes.get(*position), Some(b' ' | b'\t' | b'\n' | b'\r')) {
        *position += 1;
    }
}

fn write_value(bytes: &[u8], position: &mut usize, out: &mut String) -> Option<()> {
    match bytes.get(*position)? {
        b'{' => write_object(bytes, position, out),
        b'[' => write_array(bytes, position, out),
        b'"' => write_string(bytes, position, out),
        b't' => write_literal(bytes, position, out, "true"),
        b'f' => write_literal(bytes, position, out, "false"),
        b'n' => write_literal(bytes, position, out, "null"),
        _ => write_number(bytes, position, out),
    }
}

fn write_object(bytes: &[u8], position: &mut usize, out: &mut String) -> Option<()> {
    *position += 1;
    skip_whitespace(bytes, position);
    if bytes.get(*position) == Some(&b'}') {
        *position += 1;
        out.push_str("{}");
        return Some(());
    }
    let mut members: Vec<(String, String)> = Vec::new();
    loop {
        skip_whitespace(bytes, position);
        let mut key = String::new();
        write_string(bytes, position, &mut key)?;
        skip_whitespace(bytes, position);
        if bytes.get(*position) != Some(&b':') {
            return None;
        }
        *position += 1;
        skip_whitespace(bytes, position);
        let mut value = String::new();
        write_value(bytes, position, &mut value)?;
        members.push((key, value));
        skip_whitespace(bytes, position);
        match bytes.get(*position) {
            Some(b',') => *position += 1,
            Some(b'}') => {
                *position += 1;
                break;
            }
            _ => return None,
        }
    }
    members.sort_by(|left, right| left.0.cmp(&right.0));
    // A repeated member name makes the object's meaning ambiguous; refuse to
    // canonicalize it rather than silently picking one value.
    if members.windows(2).any(|pair| pair[0].0 == pair[1].0) {
        return None;
    }
    out.push('{');
    for (index, (key, value)) in members.iter().enumerate() {
        if index > 0 {
            out.push(',');
        }
        out.push_str(key);
        out.push(':');
        out.push_str(value);
    }
    out.push('}');
    Some(())
}

fn write_array(bytes: &[u8], position: &mut usize, out: &mut String) -> Option<()> {
    *position += 1;
    out.push('[');
    skip_whitespace(bytes, position);
    if bytes.get(*position) == Some(&b']') {
        *position += 1;
        out.push(']');
        return Some(());
    }
    loop {
        skip_whitespace(bytes, position);
        write_value(bytes, position, out)?;
        skip_whitespace(bytes, position);
        match bytes.get(*position) {
            Some(b',') => {
                *position += 1;
                out.push(',');
            }
            Some(b']') => {
                *position += 1;
                out.push(']');
                return Some(());
            }
            _ => return None,
        }
    }
}

fn write_string(bytes: &[u8], position: &mut usize, out: &mut String) -> Option<()> {
    let start = *position;
    if bytes.get(*position) != Some(&b'"') {
        return None;
    }
    *position += 1;
    loop {
        match bytes.get(*position)? {
            b'\\' => *position += 2,
            b'"' => {
                *position += 1;
                break;
            }
            // Raw control characters are never legal inside a JSON string.
            0x00..=0x1f => return None,
            _ => *position += 1,
        }
    }
    let token = std::str::from_utf8(&bytes[start..*position]).ok()?;
    let decoded: String = serde_json::from_str(token).ok()?;
    out.push_str(&serde_json::to_string(&decoded).ok()?);
    Some(())
}

fn write_literal(
    bytes: &[u8],
    position: &mut usize,
    out: &mut String,
    literal: &str,
) -> Option<()> {
    if !bytes[*position..].starts_with(literal.as_bytes()) {
        return None;
    }
    *position += literal.len();
    out.push_str(literal);
    Some(())
}

fn write_number(bytes: &[u8], position: &mut usize, out: &mut String) -> Option<()> {
    let start = *position;
    let mut index = *position;
    if bytes.get(index) == Some(&b'-') {
        index += 1;
    }
    match bytes.get(index) {
        Some(b'0') => index += 1,
        Some(b'1'..=b'9') => {
            index += 1;
            while matches!(bytes.get(index), Some(b'0'..=b'9')) {
                index += 1;
            }
        }
        _ => return None,
    }
    let mut float = false;
    if bytes.get(index) == Some(&b'.') {
        float = true;
        index += 1;
        if !matches!(bytes.get(index), Some(b'0'..=b'9')) {
            return None;
        }
        while matches!(bytes.get(index), Some(b'0'..=b'9')) {
            index += 1;
        }
    }
    if matches!(bytes.get(index), Some(b'e' | b'E')) {
        float = true;
        index += 1;
        if matches!(bytes.get(index), Some(b'+' | b'-')) {
            index += 1;
        }
        if !matches!(bytes.get(index), Some(b'0'..=b'9')) {
            return None;
        }
        while matches!(bytes.get(index), Some(b'0'..=b'9')) {
            index += 1;
        }
    }
    let token = std::str::from_utf8(&bytes[start..index]).ok()?;
    *position = index;
    if !float {
        // Every integer spelling is preserved; only `-0` folds to `0`, which
        // is how `serde_json` has always treated it.
        out.push_str(if token == "-0" { "0" } else { token });
        return Some(());
    }
    let value: f64 = token.parse().ok()?;
    if !value.is_finite() {
        return None;
    }
    out.push_str(&serde_json::Number::from_f64(value)?.to_string());
    Some(())
}

/// Rebuilds the metrics object from the source line exactly.
///
/// Parsing the line into [`ObservabilityRecord`] goes through
/// `serde_json::Value`, whose parser turns integers outside `i64`/`u64` into
/// `f64`; re-serializing that would merge the distinct V1 payloads
/// `18446744073709551616` and `18446744073709551617`. This copies the
/// allowlisted members from the original text, canonicalizing only their
/// values and emitting them in the hook's declaration order — the order
/// `HookMetrics` serializes, so the JSONL-recovered row matches the row the
/// V1 `SQLite` writer stored.
///
/// A repeated member name (at the top level or inside `metrics`) is rejected
/// as an error instead of falling back to typed serialization: picking one
/// value could change the record's meaning or lose numeric precision.
/// `Ok(None)` means the line carries no usable `metrics` member and the typed
/// serialization is the only representation available.
fn raw_metrics_json(line: &str, record: &ObservabilityRecord) -> Result<Option<String>, String> {
    let top = object_members(line)?;
    let Some((_, metrics)) = top.into_iter().find(|(key, _)| key == "metrics") else {
        return Ok(None);
    };
    let allowed = record.hook().metric_names();
    let mut kept: Vec<(String, String)> = Vec::new();
    for (key, raw_value) in object_members(metrics)? {
        if !allowed.contains(&key.as_str()) {
            continue;
        }
        if kept.iter().any(|(seen, _)| *seen == key) {
            return Err(format!("repeats metrics member '{key}'"));
        }
        let bytes = raw_value.as_bytes();
        let mut position = 0;
        let mut value = String::new();
        skip_whitespace(bytes, &mut position);
        if write_value(bytes, &mut position, &mut value).is_none() {
            return Ok(None);
        }
        skip_whitespace(bytes, &mut position);
        if position != bytes.len() {
            return Ok(None);
        }
        kept.push((key, value));
    }
    kept.sort_by_key(|(key, _)| allowed.iter().position(|name| *name == key.as_str()));
    let mut out = String::from("{");
    for (index, (key, value)) in kept.iter().enumerate() {
        if index > 0 {
            out.push(',');
        }
        out.push_str(&serde_json::to_string(key).expect("metric names are valid strings"));
        out.push(':');
        out.push_str(value);
    }
    out.push('}');
    Ok(Some(out))
}

/// Splits one complete JSON object into decoded keys and raw value slices.
///
/// A repeated member name is rejected: it has no single meaning, and choosing
/// one of its values could change the record or lose numeric precision.
fn object_members(text: &str) -> Result<Vec<(String, &str)>, String> {
    let bytes = text.as_bytes();
    let mut position = 0;
    skip_whitespace(bytes, &mut position);
    if bytes.get(position) != Some(&b'{') {
        return Err("is not a JSON object".to_owned());
    }
    position += 1;
    skip_whitespace(bytes, &mut position);
    let mut members: Vec<(String, &str)> = Vec::new();
    if bytes.get(position) == Some(&b'}') {
        position += 1;
        skip_whitespace(bytes, &mut position);
        return if position == bytes.len() {
            Ok(members)
        } else {
            Err("trails the object".to_owned())
        };
    }
    loop {
        skip_whitespace(bytes, &mut position);
        let key_start = position;
        let mut ignored = String::new();
        write_string(bytes, &mut position, &mut ignored)
            .ok_or_else(|| "has a malformed member name".to_owned())?;
        let key: String = serde_json::from_str(&text[key_start..position])
            .map_err(|_| "has a malformed member name".to_owned())?;
        if members.iter().any(|(seen, _)| *seen == key) {
            return Err(format!("repeats object member '{key}'"));
        }
        skip_whitespace(bytes, &mut position);
        if bytes.get(position) != Some(&b':') {
            return Err("has a member without a value".to_owned());
        }
        position += 1;
        skip_whitespace(bytes, &mut position);
        let value_start = position;
        write_value(bytes, &mut position, &mut ignored)
            .ok_or_else(|| "has a member with an unsupported value".to_owned())?;
        members.push((key, &text[value_start..position]));
        skip_whitespace(bytes, &mut position);
        match bytes.get(position) {
            Some(b',') => position += 1,
            Some(b'}') => {
                position += 1;
                break;
            }
            _ => return Err("is not a complete JSON object".to_owned()),
        }
    }
    skip_whitespace(bytes, &mut position);
    if position == bytes.len() {
        Ok(members)
    } else {
        Err("trails the object".to_owned())
    }
}

/// Converts a recovered `JSONL` record into the row form the importer writes.
///
/// Metrics are rebuilt from the original line so integers outside
/// `i64`/`u64` keep their exact spelling; the parsed record has already
/// validated the payload. Metadata has only string fields, so its own
/// serialization is used.
///
/// # Errors
///
/// Returns a message when either JSON blob cannot be serialized.
fn row_of_record(
    record: &ObservabilityRecord,
    line: &str,
) -> Result<ObservabilitySourceRow, String> {
    let metrics_json = match raw_metrics_json(line, record) {
        Ok(Some(metrics)) => metrics,
        Ok(None) => record
            .metrics()
            .to_json_string()
            .map_err(|err| format!("metrics must be an object: {err}"))?,
        Err(reason) => return Err(format!("recovery record {reason}")),
    };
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
                // A non-finite epoch can pass the retention comparison and
                // would serialize as JSON `null` in the batch evidence, so
                // the whole journal would stop loading. Reject it as
                // malformed input before anything is inserted.
                if !row.observed_at_epoch.is_finite() {
                    stats.malformed_sqlite += 1;
                    continue;
                }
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
            let outcome = crate::import::required(results)?;
            if let Some(err) = journal_error {
                return Err(err);
            }
            let results = match outcome {
                crate::import::InsertOutcome::Done(results) => results,
                crate::import::InsertOutcome::GenerationChanged => {
                    return Err(crate::MigratorError::DestinationUnusable {
                        path: store.path().display().to_string(),
                        reason: "the observability provenance witness disappeared before a \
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
            // A failed destination write or append already ends the pass; the
            // journal may now be poisoned, so stop rather than keep reading
            // and reporting further records.
            if fatal.is_some() || journal_error.is_some() {
                return;
            }
            let Ok((line, record)) = record else {
                stats.malformed_jsonl += 1;
                return;
            };
            stats.jsonl_records_read += 1;
            let Ok(row) = row_of_record(&record, &line) else {
                stats.malformed_jsonl += 1;
                return;
            };
            if !row.observed_at_epoch.is_finite() {
                stats.malformed_sqlite += 1;
                return;
            }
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
                Ok(Some(crate::import::InsertOutcome::Done(inserted))) => {
                    if inserted {
                        stats.imported += 1;
                    } else {
                        stats.duplicates_existing += 1;
                    }
                }
                Ok(Some(crate::import::InsertOutcome::GenerationChanged)) => {
                    fatal = Some(crate::MigratorError::DestinationUnusable {
                        path: store.path().display().to_string(),
                        reason: "the observability provenance witness disappeared before a \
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

/// Inserts one batch transactionally and journals the inserted rows before
/// committing.
///
/// A journal failure rolls the destination transaction back: a committed
/// batch is never allowed to lack provenance. The generation witness is
/// revalidated after `BEGIN IMMEDIATE` (see
/// [`crate::import::insert_rows_transactional`]).
fn insert_batch(
    conn: &Connection,
    owner_uid: u32,
    rows: &[&ObservabilitySourceRow],
    journal: &mut RunJournal,
    journal_error: &mut Option<crate::MigratorError>,
) -> Result<crate::import::InsertOutcome<Vec<bool>>, KernelError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    if !triggers_exist(conn)? || !instance_present(conn)? {
        let _ = conn.execute_batch("ROLLBACK");
        return Ok(crate::import::InsertOutcome::GenerationChanged);
    }
    let mut inserted_flags = Vec::with_capacity(rows.len());
    let mut inserts: Vec<ObservabilityInsert> = Vec::new();
    let outcome = (|| -> Result<(), KernelError> {
        for row in rows {
            let (inserted, id) = find_or_insert(conn, owner_uid, row)?;
            inserted_flags.push(inserted);
            if inserted {
                let evidence = ObservabilityInsert::of(owner_uid, id, row);
                record_owner(conn, journal.run_id(), &evidence)?;
                inserts.push(evidence);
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
            Ok(crate::import::InsertOutcome::Done(inserted_flags))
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
) -> Result<crate::import::InsertOutcome<bool>, KernelError> {
    conn.execute_batch("BEGIN IMMEDIATE")?;
    if !triggers_exist(conn)? || !instance_present(conn)? {
        let _ = conn.execute_batch("ROLLBACK");
        return Ok(crate::import::InsertOutcome::GenerationChanged);
    }
    let (inserted, id) = match find_or_insert(conn, owner_uid, row) {
        Ok(result) => result,
        Err(err) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err);
        }
    };
    if inserted {
        let evidence = ObservabilityInsert::of(owner_uid, id, row);
        if let Err(err) = record_owner(conn, journal.run_id(), &evidence) {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(err.into());
        }
        if let Err(err) = journal.observability_batch(&[evidence]) {
            let _ = conn.execute_batch("ROLLBACK");
            *journal_error = Some(err);
            return Err(KernelError::Sqlite(rusqlite::Error::InvalidQuery));
        }
    }
    conn.execute_batch("COMMIT")?;
    Ok(crate::import::InsertOutcome::Done(inserted))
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
            insert.observed_at_epoch,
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
            insert.observed_at_epoch,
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
    // the file, so size, mtime and ctime are what distinguish real drift from
    // a replaced file.
    identity.matches_metadata(&meta)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Initialization must not recreate a missing observability expiry
    /// trigger over provenance that an earlier run still owns.
    #[test]
    fn initialization_refuses_to_recreate_a_witness_after_a_business_table_rebuild() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch("CREATE TABLE observability_events (id INTEGER PRIMARY KEY NOT NULL)")
            .unwrap();
        assert_eq!(
            ensure_provenance(&conn, false).unwrap(),
            crate::import::ProvenanceInit::Ready
        );
        conn.execute(
            "INSERT INTO migrator_observability_inserts \
             (id, migration_run_id, owner_uid, hook, observed_at, observed_at_epoch, \
              session_id, correlation_run_id, metrics_json, metadata_json) \
             VALUES (1, 'run-a', 1001, 'pre_tool_call', '2026-01-01T00:00:00Z', 0.0, \
                     'session', 'run', '{}', '{}')",
            [],
        )
        .unwrap();
        conn.execute_batch(
            "DROP TABLE observability_events; \
             CREATE TABLE observability_events (id INTEGER PRIMARY KEY NOT NULL)",
        )
        .unwrap();
        assert_eq!(
            ensure_provenance(&conn, false).unwrap(),
            crate::import::ProvenanceInit::WitnessLost
        );
        assert!(!triggers_exist(&conn).unwrap());
    }

    /// The observability provenance table can be dropped between the
    /// read-only preflight and initialization while the journal still holds
    /// an unrolled-back run. Recreating it empty would make a later rollback
    /// read "this run owned nothing" while its rows remain.
    #[test]
    fn initialization_refuses_a_lost_provenance_table_with_an_active_run() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch("CREATE TABLE observability_events (id INTEGER PRIMARY KEY NOT NULL)")
            .unwrap();
        assert_eq!(
            ensure_provenance(&conn, false).unwrap(),
            crate::import::ProvenanceInit::Ready
        );
        conn.execute_batch(&format!("DROP TABLE {PROVENANCE_TABLE}"))
            .unwrap();
        assert_eq!(
            ensure_provenance(&conn, true).unwrap(),
            crate::import::ProvenanceInit::WitnessLost
        );
        assert!(
            !provenance_exists(&conn).unwrap(),
            "refusing must roll back the create instead of bootstrapping an empty table"
        );
    }

    /// A same-schema replacement keeps the trigger names on the business
    /// table; only the missing instance marker reveals the lost ownership.
    #[test]
    fn initialization_refuses_a_replaced_provenance_table_with_an_active_run() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch("CREATE TABLE observability_events (id INTEGER PRIMARY KEY NOT NULL)")
            .unwrap();
        assert_eq!(
            ensure_provenance(&conn, false).unwrap(),
            crate::import::ProvenanceInit::Ready
        );
        conn.execute_batch(&format!(
            "DROP TABLE {PROVENANCE_TABLE}; \
             CREATE TABLE {PROVENANCE_TABLE} (\
             id INTEGER PRIMARY KEY NOT NULL, migration_run_id TEXT NOT NULL, \
             owner_uid INTEGER NOT NULL, hook TEXT NOT NULL, observed_at TEXT NOT NULL, \
             observed_at_epoch REAL NOT NULL, session_id TEXT NOT NULL, \
             correlation_run_id TEXT NOT NULL, metrics_json TEXT NOT NULL, \
             metadata_json TEXT NOT NULL, call_id TEXT, tool_call_id TEXT)"
        ))
        .unwrap();
        assert_eq!(
            ensure_provenance(&conn, true).unwrap(),
            crate::import::ProvenanceInit::WitnessLost
        );
        assert!(!instance_present(&conn).unwrap());
    }

    /// Without an active run there is no ownership to protect: an empty
    /// table gets the marker installed instead of being refused.
    #[test]
    fn initialization_adopts_a_markerless_empty_table_without_active_runs() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch("CREATE TABLE observability_events (id INTEGER PRIMARY KEY NOT NULL)")
            .unwrap();
        assert_eq!(
            ensure_provenance(&conn, false).unwrap(),
            crate::import::ProvenanceInit::Ready
        );
        conn.execute_batch(&format!(
            "DROP TABLE {PROVENANCE_TABLE}; \
             CREATE TABLE {PROVENANCE_TABLE} (\
             id INTEGER PRIMARY KEY NOT NULL, migration_run_id TEXT NOT NULL, \
             owner_uid INTEGER NOT NULL, hook TEXT NOT NULL, observed_at TEXT NOT NULL, \
             observed_at_epoch REAL NOT NULL, session_id TEXT NOT NULL, \
             correlation_run_id TEXT NOT NULL, metrics_json TEXT NOT NULL, \
             metadata_json TEXT NOT NULL, call_id TEXT, tool_call_id TEXT)"
        ))
        .unwrap();
        assert_eq!(
            ensure_provenance(&conn, false).unwrap(),
            crate::import::ProvenanceInit::Ready
        );
        assert!(instance_present(&conn).unwrap());
    }

    /// Rollback must refuse a same-schema replacement: the triggers survive
    /// but the ownership rows are gone, so "removed nothing" would certify an
    /// unproven removal.
    #[test]
    fn rollback_delete_refuses_a_replaced_provenance_table() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch("CREATE TABLE observability_events (id INTEGER PRIMARY KEY NOT NULL)")
            .unwrap();
        ensure_provenance(&conn, false).unwrap();
        conn.execute_batch(&format!(
            "DROP TABLE {PROVENANCE_TABLE}; \
             CREATE TABLE {PROVENANCE_TABLE} (\
             id INTEGER PRIMARY KEY NOT NULL, migration_run_id TEXT NOT NULL, \
             owner_uid INTEGER NOT NULL, hook TEXT NOT NULL, observed_at TEXT NOT NULL, \
             observed_at_epoch REAL NOT NULL, session_id TEXT NOT NULL, \
             correlation_run_id TEXT NOT NULL, metrics_json TEXT NOT NULL, \
             metadata_json TEXT NOT NULL, call_id TEXT, tool_call_id TEXT)"
        ))
        .unwrap();
        let outcome = delete_owned_rows(&conn, "run-a").unwrap();
        assert!(matches!(
            outcome,
            crate::import::DeleteOutcome::GenerationChanged
        ));
    }

    /// Two V1 payloads above `u64` are distinct data; a `Value` round trip
    /// would fold both to the same `f64` and merge them.
    #[test]
    fn canonicalization_keeps_out_of_range_integer_spellings_apart() {
        let low = canonicalize_json(r#"{"user_input": 18446744073709551616}"#).unwrap();
        let high = canonicalize_json(r#"{"user_input": 18446744073709551617}"#).unwrap();
        assert_ne!(low, high);
        assert_eq!(low, r#"{"user_input":18446744073709551616}"#);
    }

    #[test]
    fn canonicalization_ignores_spacing_escapes_and_float_spelling() {
        assert_eq!(
            canonicalize_json(r#"{ "a" : [1, 2.50, -0] , "b" : "\u0061" }"#).unwrap(),
            r#"{"a":[1,2.5,0],"b":"a"}"#
        );
        assert_eq!(
            canonicalize_json("1e2").unwrap(),
            canonicalize_json("100.0").unwrap()
        );
    }

    #[test]
    fn canonicalization_rejects_anything_but_one_value() {
        assert!(canonicalize_json("").is_none());
        assert!(canonicalize_json("{} trailing").is_none());
        assert!(canonicalize_json(r#"{"a":1,}"#).is_none());
    }

    /// V1's two writers can emit the same object with different member
    /// orders; dedupe must treat them as one value.
    #[test]
    fn canonicalization_sorts_object_members_regardless_of_source_order() {
        let sqlite_order =
            canonicalize_json(r#"{"user_input":"list files","model_id":"m-1"}"#).unwrap();
        let jsonl_order =
            canonicalize_json(r#"{"model_id":"m-1","user_input":"list files"}"#).unwrap();
        assert_eq!(sqlite_order, jsonl_order);
        assert_eq!(
            canonicalize_json(r#"{"b":[{"y":1,"x":2}],"a":{}}"#).unwrap(),
            r#"{"a":{},"b":[{"x":2,"y":1}]}"#,
            "nested objects sort too; array order is preserved"
        );
    }

    /// A repeated member name has no single meaning; it must not normalize as
    /// if one spelling were authoritative.
    #[test]
    fn canonicalization_rejects_duplicate_members() {
        assert!(canonicalize_json(r#"{"a":1,"a":2}"#).is_none());
    }

    /// Recovery must keep the on-wire integer and apply the hook allowlist the
    /// way `HookMetrics` does: known keys only, in declaration order.
    #[test]
    fn raw_metrics_keep_integer_spellings_and_drop_disallowed_keys() {
        let line = concat!(
            r#"{"hook":"before_agent_run","observedAt":"2026-10-08T00:00:00Z","#,
            r#""metadata":{"sessionId":"s","runId":"r"},"metrics":{"#,
            r#""user_input":18446744073709551616,"model_id":"m","unknown":1}}"#
        );
        let value: serde_json::Value = serde_json::from_str(line).unwrap();
        let record = ObservabilityRecord::from_json_value(&value).unwrap();
        let metrics = raw_metrics_json(line, &record).unwrap().unwrap();
        assert_eq!(
            metrics,
            r#"{"user_input":18446744073709551616,"model_id":"m"}"#
        );
    }

    #[test]
    fn raw_metrics_reject_a_repeated_metric_key() {
        let line = concat!(
            r#"{"hook":"before_agent_run","observedAt":"2026-10-08T00:00:00Z","#,
            r#""metadata":{"sessionId":"s","runId":"r"},"metrics":{"#,
            r#""user_input":1,"user_input":2}}"#
        );
        let value: serde_json::Value = serde_json::from_str(line).unwrap();
        let record = ObservabilityRecord::from_json_value(&value).unwrap();
        let err = raw_metrics_json(line, &record)
            .expect_err("a repeated metric key is ambiguous, not a fallback");
        assert!(!err.is_empty(), "the reason is reported: {err}");
    }
}
