//! Audit record storage
//!
//! Handles table creation, record insertion, and querying for audit events.

use crate::analyzer::{AuditEventType, AuditExtra, AuditRecord, AuditSummary};
use agentsight_sqlite_lifecycle::{
    CheckpointOutcome, ConnectionMode, ConnectionOptions, SizeSnapshot, checkpoint_truncate,
    measure_database, open_connection,
};
use anyhow::{Context, Result};
use rusqlite::{Connection, params};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};

use super::table_has_column;

/// SQLite-based audit event store
pub struct AuditStore {
    conn: Connection,
    table_name: String,
    // Monotonic column flag: true once `session_id` is present on `table_name`;
    // re-probed while false so a read-only handle observes concurrent migrations
    // without failing on pre-#1025 databases.
    has_session_id: AtomicBool,
}

impl AuditStore {
    /// Measure current live pages without copying or truncating the WAL.
    pub(in crate::storage) fn live_bytes(&self) -> anyhow::Result<u64> {
        Ok(crate::storage::checkpoint::live_bytes(&self.conn)?)
    }
    /// Delete one expired row while a paced maintenance pass owns the writer.
    pub(in crate::storage) fn purge_expired_step(&self, cutoff_ns: u64) -> anyhow::Result<usize> {
        let sql = format!(
            "DELETE FROM {} WHERE id IN (SELECT id FROM {} WHERE timestamp_ns < ?1 ORDER BY timestamp_ns LIMIT 1)",
            self.table_name, self.table_name
        );
        Ok(self
            .conn
            .prepare_cached(&sql)?
            .execute(params![ns_to_sqlite(cutoff_ns, "purge cutoff")?])?)
    }

    /// Delegate commit-time checkpoints to the registered maintenance worker.
    pub(in crate::storage) fn use_managed_checkpoints(&self) -> anyhow::Result<()> {
        agentsight_sqlite_lifecycle::disable_auto_checkpoint(&self.conn)?;
        Ok(())
    }

    /// Copy WAL frames without waiting for the capture writer.
    pub(in crate::storage) fn checkpoint_passive(&self) -> anyhow::Result<CheckpointOutcome> {
        Ok(crate::storage::checkpoint::passive(&self.conn, "primary")?)
    }

    /// Create a new AuditStore with default table name, automatically creating the table and indexes
    pub fn new(path: &Path) -> Result<Self> {
        Self::with_table(path, "audit_events")
    }

    /// Create a new AuditStore with custom table name
    pub fn with_table(path: &Path, table_name: &str) -> Result<Self> {
        let conn = open_connection(path, ConnectionOptions::default())?;
        let table_name = table_name.to_string();

        // Create table and indexes with dynamic table name
        let create_table_sql = format!(
            "CREATE TABLE IF NOT EXISTS {table_name} (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type    TEXT NOT NULL,
                timestamp_ns  INTEGER NOT NULL,
                pid           INTEGER NOT NULL,
                ppid          INTEGER,
                comm          TEXT NOT NULL,
                duration_ns   INTEGER DEFAULT 0,
                extra         TEXT
            );"
        );
        let create_index_sql = format!(
            "CREATE INDEX IF NOT EXISTS idx_{table_name}_ts ON {table_name}(timestamp_ns);
             CREATE INDEX IF NOT EXISTS idx_{table_name}_type ON {table_name}(event_type);
             CREATE INDEX IF NOT EXISTS idx_{table_name}_pid ON {table_name}(pid);"
        );
        conn.execute_batch(&format!("{create_table_sql}{create_index_sql}"))?;

        // Idempotent migration (#1025): add session correlation columns
        // to pre-existing databases.
        ensure_correlation_columns(&conn, &table_name)?;

        Ok(AuditStore {
            conn,
            table_name,
            has_session_id: AtomicBool::new(true),
        })
    }

    /// Opens an existing audit table without creating or modifying the database.
    pub fn open_read_only_existing(path: &Path, table_name: &str) -> Result<Self> {
        let conn = open_connection(
            path,
            ConnectionOptions {
                mode: ConnectionMode::ReadOnlyExisting,
                enable_wal: false,
                ..ConnectionOptions::default()
            },
        )?;
        Ok(Self {
            conn,
            table_name: table_name.to_string(),
            // Probe lazily on first query so opening a WAL database does not
            // perform schema reads (which can materialize `-wal`/`-shm` sidecars)
            // before the caller executes a query.
            has_session_id: AtomicBool::new(false),
        })
    }

    fn has_session_id(&self) -> Result<bool> {
        if self.has_session_id.load(Ordering::Acquire) {
            return Ok(true);
        }
        let present = table_has_column(&self.conn, &self.table_name, "session_id")?;
        if present {
            self.has_session_id.store(true, Ordering::Release);
        }
        Ok(present)
    }

    fn session_id_projection(&self) -> Result<&'static str> {
        Ok(if self.has_session_id()? {
            "session_id"
        } else {
            "NULL AS session_id"
        })
    }

    /// Default database path: ~/.agentsight/audit.db
    pub fn default_path() -> PathBuf {
        crate::config::default_base_path().join("audit.db")
    }

    /// Insert an audit record, returns the row ID
    pub fn insert(&self, record: &AuditRecord) -> Result<i64> {
        let event_type_str = record.event_type.to_string();
        let extra_json =
            serde_json::to_string(&record.extra).context("Failed to serialize extra")?;

        // Refuse rather than wrap nanosecond values the table cannot hold.
        let timestamp_ns = ns_to_sqlite(record.timestamp_ns, "timestamp")?;
        let duration_ns = ns_to_sqlite(record.duration_ns, "duration")?;

        let sql = format!(
            "INSERT INTO {} (event_type, timestamp_ns, pid, ppid, comm, duration_ns, extra, session_id)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            self.table_name
        );
        self.conn.prepare_cached(&sql)?.execute(params![
            event_type_str,
            timestamp_ns,
            record.pid,
            record.ppid.map(|v| v as i64),
            record.comm,
            duration_ns,
            extra_json,
            record.session_id,
        ])?;

        Ok(self.conn.last_insert_rowid())
    }

    /// Query audit events since a given timestamp
    pub fn query_since(
        &self,
        since_ns: u64,
        event_type: Option<AuditEventType>,
    ) -> Result<Vec<AuditRecord>> {
        let since_ns = ns_to_sqlite(since_ns, "since bound")?;
        let session_col = self.session_id_projection()?;
        let (sql, type_str);
        let query_params: Vec<Box<dyn rusqlite::types::ToSql>>;

        if let Some(et) = event_type {
            type_str = et.to_string();
            sql = format!(
                "SELECT id, event_type, timestamp_ns, pid, ppid, comm, duration_ns, extra, {session_col}
                 FROM {} WHERE timestamp_ns >= ?1 AND event_type = ?2
                 ORDER BY timestamp_ns ASC",
                self.table_name
            );
            query_params = vec![Box::new(since_ns), Box::new(type_str.clone())];
        } else {
            sql = format!(
                "SELECT id, event_type, timestamp_ns, pid, ppid, comm, duration_ns, extra, {session_col}
                 FROM {} WHERE timestamp_ns >= ?1
                 ORDER BY timestamp_ns ASC",
                self.table_name
            );
            query_params = vec![Box::new(since_ns)];
        }

        let params_refs: Vec<&dyn rusqlite::types::ToSql> =
            query_params.iter().map(|p| p.as_ref()).collect();

        let mut stmt = self.conn.prepare(&sql)?;
        let rows = stmt.query_map(params_refs.as_slice(), |row| Ok(row_to_record(row)))?;

        let mut records = Vec::new();
        for row in rows {
            match row {
                Ok(Ok(record)) => records.push(record),
                Ok(Err(e)) => log::warn!("Failed to parse audit record: {e}"),
                Err(e) => log::warn!("Failed to read row: {e}"),
            }
        }

        Ok(records)
    }

    /// Query audit events by PID within a time window.
    ///
    /// `since_ns` is explicit so the CLI's `--pid` path honours the same
    /// `--last` window as [`Self::query_since`]; without a bound the pid query
    /// returned every row ever recorded for the pid regardless of `--last`.
    pub fn query_by_pid(
        &self,
        pid: u32,
        since_ns: u64,
        event_type: Option<AuditEventType>,
    ) -> Result<Vec<AuditRecord>> {
        let since_ns = ns_to_sqlite(since_ns, "since bound")?;
        let session_col = self.session_id_projection()?;
        let (sql, type_str);
        let query_params: Vec<Box<dyn rusqlite::types::ToSql>>;

        if let Some(et) = event_type {
            type_str = et.to_string();
            sql = format!(
                "SELECT id, event_type, timestamp_ns, pid, ppid, comm, duration_ns, extra, {session_col}
                 FROM {} WHERE pid = ?1 AND timestamp_ns >= ?2 AND event_type = ?3
                 ORDER BY timestamp_ns ASC",
                self.table_name
            );
            query_params = vec![
                Box::new(pid),
                Box::new(since_ns),
                Box::new(type_str.clone()),
            ];
        } else {
            sql = format!(
                "SELECT id, event_type, timestamp_ns, pid, ppid, comm, duration_ns, extra, {session_col}
                 FROM {} WHERE pid = ?1 AND timestamp_ns >= ?2
                 ORDER BY timestamp_ns ASC",
                self.table_name
            );
            query_params = vec![Box::new(pid), Box::new(since_ns)];
        }

        let params_refs: Vec<&dyn rusqlite::types::ToSql> =
            query_params.iter().map(|p| p.as_ref()).collect();

        let mut stmt = self.conn.prepare(&sql)?;
        let rows = stmt.query_map(params_refs.as_slice(), |row| Ok(row_to_record(row)))?;

        let mut records = Vec::new();
        for row in rows {
            match row {
                Ok(Ok(record)) => records.push(record),
                Ok(Err(e)) => log::warn!("Failed to parse audit record: {e}"),
                Err(e) => log::warn!("Failed to read row: {e}"),
            }
        }

        Ok(records)
    }

    /// Purge records older than the given timestamp
    ///
    /// Returns the number of deleted rows.
    pub fn purge_before(&self, cutoff_ns: u64) -> Result<u64> {
        let sql = format!("DELETE FROM {} WHERE timestamp_ns < ?1", self.table_name);
        let cutoff_ns = ns_to_sqlite(cutoff_ns, "purge cutoff")?;
        let deleted = self.conn.execute(&sql, params![cutoff_ns])?;
        Ok(deleted as u64)
    }

    /// Number of records in the table.
    ///
    /// Used by size-based purging to size deletion batches proportionally.
    /// The table name is interpolated, not parameterized (SQL placeholders do
    /// not support identifiers); it is built internally from config, never
    /// from user input.
    pub fn count(&self) -> Result<u64> {
        let n: i64 = self.conn.query_row(
            &format!("SELECT COUNT(*) FROM {}", self.table_name),
            [],
            |r| r.get(0),
        )?;
        Ok(n as u64)
    }

    /// Delete the oldest N records by timestamp.
    ///
    /// Used for size-based pruning when the database file exceeds its
    /// configured maximum, regardless of record age.
    pub fn delete_oldest_batch(&self, limit: usize) -> Result<usize> {
        let sql = format!(
            "DELETE FROM {} WHERE id IN (
                SELECT id FROM {} ORDER BY timestamp_ns ASC LIMIT ?1
            )",
            self.table_name, self.table_name
        );
        let deleted = self.conn.execute(&sql, params![limit as i64])?;
        Ok(deleted)
    }

    /// Run VACUUM to reclaim free pages after bulk deletes.
    ///
    /// Since all stores in `Storage` share one database file, calling
    /// this on any store vacuums the entire file. Re-enables WAL mode
    /// afterwards as a defensive measure (VACUUM may reset it).
    pub fn vacuum(&self) -> Result<()> {
        self.conn
            .execute_batch("VACUUM; PRAGMA journal_mode=WAL;")?;
        Ok(())
    }

    /// Execute WAL checkpoint to flush WAL data back to the main database file.
    pub fn checkpoint(&self) -> Result<()> {
        match checkpoint_truncate(&self.conn)? {
            CheckpointOutcome::Completed => Ok(()),
            CheckpointOutcome::Busy => anyhow::bail!("WAL checkpoint remained busy"),
        }
    }

    /// Truncating WAL checkpoint used by size-based maintenance.
    pub fn checkpoint_outcome(&self) -> Result<CheckpointOutcome> {
        crate::storage::checkpoint::truncate(&self.conn, "primary").map_err(Into::into)
    }

    /// Measures physical allocation and reusable freelist capacity.
    pub fn size_snapshot(&self) -> Result<SizeSnapshot> {
        let path = self
            .conn
            .path()
            .map(PathBuf::from)
            .ok_or_else(|| anyhow::anyhow!("audit store has no database path"))?;
        measure_database(&path, &self.conn).map_err(Into::into)
    }

    /// Get summary statistics since a given timestamp
    pub fn summary(&self, since_ns: u64) -> Result<AuditSummary> {
        let since_ns = ns_to_sqlite(since_ns, "since bound")?;
        // Count by event type
        let total_llm_calls: u64 = self.conn.query_row(
            &format!(
                "SELECT COUNT(*) FROM {} WHERE timestamp_ns >= ?1 AND event_type = 'llm_call'",
                self.table_name
            ),
            params![since_ns],
            |row| row.get(0),
        )?;

        let total_process_actions: u64 = self.conn.query_row(
            &format!(
                "SELECT COUNT(*) FROM {} WHERE timestamp_ns >= ?1 AND event_type = 'process_action'",
                self.table_name
            ),
            params![since_ns],
            |row| row.get(0),
        )?;

        // Sum tokens from extra JSON (for llm_call events)
        let mut total_input_tokens: u64 = 0;
        let mut total_output_tokens: u64 = 0;
        let mut provider_counts: std::collections::HashMap<String, u64> =
            std::collections::HashMap::new();

        {
            let mut stmt = self.conn.prepare(&format!(
                "SELECT extra FROM {} WHERE timestamp_ns >= ?1 AND event_type = 'llm_call'",
                self.table_name
            ))?;
            let rows = stmt.query_map(params![since_ns], |row| {
                let extra_str: String = row.get(0)?;
                Ok(extra_str)
            })?;

            for row in rows.flatten() {
                if let Ok(extra) = serde_json::from_str::<serde_json::Value>(&row) {
                    // Billed input mirrors `TokenRecord::billed_input_tokens`
                    // and the `billed_input_col!` SQL rule used by the
                    // token/metrics views: Anthropic reports cache creation
                    // and cache read outside `input_tokens`, so they add up;
                    // other providers already count cached tokens inside the
                    // reported input, so adding them would inflate the total.
                    let reported_input = extra
                        .get("input_tokens")
                        .and_then(|v| v.as_u64())
                        .unwrap_or(0);
                    let provider = extra.get("provider").and_then(|v| v.as_str()).unwrap_or("");
                    let billed_input = if provider.eq_ignore_ascii_case("anthropic") {
                        reported_input
                            + extra
                                .get("cache_creation_tokens")
                                .and_then(|v| v.as_u64())
                                .unwrap_or(0)
                            + extra
                                .get("cache_read_tokens")
                                .and_then(|v| v.as_u64())
                                .unwrap_or(0)
                    } else {
                        reported_input
                    };
                    total_input_tokens += billed_input;
                    total_output_tokens += extra
                        .get("output_tokens")
                        .and_then(|v| v.as_u64())
                        .unwrap_or(0);
                    if let Some(provider) = extra.get("provider").and_then(|v| v.as_str()) {
                        *provider_counts.entry(provider.to_string()).or_insert(0) += 1;
                    }
                }
            }
        }

        // Top commands (for process_action events)
        // Extract full command line from extra.args, fallback to comm
        let mut cmd_counts: std::collections::HashMap<String, u64> =
            std::collections::HashMap::new();
        {
            let mut stmt = self.conn.prepare(
                &format!(
                    "SELECT comm, extra FROM {} WHERE timestamp_ns >= ?1 AND event_type = 'process_action'",
                    self.table_name
                ),
            )?;
            let rows = stmt.query_map(params![since_ns], |row| {
                let comm: String = row.get(0)?;
                let extra_str: String = row.get(1)?;
                Ok((comm, extra_str))
            })?;

            for row in rows.flatten() {
                let (comm, extra_str) = row;
                // Try to extract args from extra JSON, fallback to comm
                let cmdline = extract_cmdline_from_extra(&extra_str, &comm);
                *cmd_counts.entry(cmdline).or_insert(0) += 1;
            }
        }

        // Both counts come from HashMaps, whose iteration order is randomized
        // per process: a single-key sort made the reported order — and, for
        // `top_commands`, which entries survive the top-10 cut — depend on the
        // map order. Ties are broken by name.
        let mut providers: Vec<(String, u64)> = provider_counts.into_iter().collect();
        providers.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));

        let mut top_commands: Vec<(String, u64)> = cmd_counts.into_iter().collect();
        top_commands.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
        top_commands.truncate(10);

        Ok(AuditSummary {
            total_llm_calls,
            total_process_actions,
            total_input_tokens,
            total_output_tokens,
            providers,
            top_commands,
        })
    }
}

/// Nanoseconds into the signed representation the audit tables use, refusing
/// what SQLite cannot hold.
///
/// Representability is already enforced one layer up — `system_audit`'s
/// `reject_unrepresentable_window` refuses out-of-range API bounds, whereas
/// the sibling retention stores (`TokenStore`, `HttpStore`,
/// `TokenConsumptionStore`) clamp purge cutoffs via `clamp_cutoff_ns` rather
/// than wrapping — because a wrap is silently wrong in both directions: a
/// timestamp beyond `i64::MAX` becomes negative, sorts before every real row,
/// and turns a "since year 2262" bound into "every row" (`query_since`) or a
/// "purge everything" cutoff into "delete nothing" (`purge_before`).
/// `AuditStore` rejects unrepresentable nanosecond values across inserts,
/// queries, and purges.
fn ns_to_sqlite(ns: u64, what: &str) -> Result<i64> {
    i64::try_from(ns)
        .map_err(|_| anyhow::anyhow!("{what} {ns}ns does not fit in SQLite's signed integer"))
}

/// Parse a database row into an AuditRecord
fn row_to_record(row: &rusqlite::Row) -> Result<AuditRecord> {
    let id: i64 = row.get(0).map_err(|e| anyhow::anyhow!("{e}"))?;
    let event_type_str: String = row.get(1).map_err(|e| anyhow::anyhow!("{e}"))?;
    let timestamp_ns: i64 = row.get(2).map_err(|e| anyhow::anyhow!("{e}"))?;
    let pid: u32 = row.get(3).map_err(|e| anyhow::anyhow!("{e}"))?;
    let ppid: Option<u32> = row.get(4).map_err(|e| anyhow::anyhow!("{e}"))?;
    let comm: String = row.get(5).map_err(|e| anyhow::anyhow!("{e}"))?;
    let duration_ns: i64 = row.get(6).map_err(|e| anyhow::anyhow!("{e}"))?;
    let extra_str: String = row.get(7).map_err(|e| anyhow::anyhow!("{e}"))?;
    let session_id: Option<String> = row.get(8).map_err(|e| anyhow::anyhow!("{e}"))?;

    let event_type: AuditEventType = event_type_str
        .parse()
        .map_err(|e: String| anyhow::anyhow!("{e}"))?;

    let extra: AuditExtra =
        serde_json::from_str(&extra_str).context("Failed to deserialize extra JSON")?;

    Ok(AuditRecord {
        id: Some(id),
        event_type,
        timestamp_ns: timestamp_ns as u64,
        pid,
        ppid,
        comm,
        duration_ns: duration_ns as u64,
        extra,
        session_id,
    })
}

/// Idempotent migration: ensure session correlation columns exist.
///
/// Databases created before #1025 lack `session_id` and `conversation_id`
/// columns. Add them via `ALTER TABLE` only when missing (checked through
/// `pragma_table_info`). Also create an index on `session_id`.
fn ensure_correlation_columns(conn: &Connection, table_name: &str) -> Result<()> {
    let existing: std::collections::HashSet<String> = {
        let mut stmt = conn.prepare(&format!("PRAGMA table_info({table_name})"))?;
        stmt.query_map([], |row| row.get::<_, String>(1))? // column 1 = name
            .filter_map(|r| r.ok())
            .collect()
    };

    if !existing.contains("session_id") {
        conn.execute_batch(&format!(
            "ALTER TABLE {table_name} ADD COLUMN session_id TEXT;"
        ))?;
    }
    if !existing.contains("conversation_id") {
        conn.execute_batch(&format!(
            "ALTER TABLE {table_name} ADD COLUMN conversation_id TEXT;"
        ))?;
    }
    conn.execute_batch(&format!(
        "CREATE INDEX IF NOT EXISTS idx_{table_name}_session_id ON {table_name}(session_id);"
    ))?;
    Ok(())
}

/// Extract full command line from extra JSON (ProcessAction.args or filename)
/// Falls back to comm if parsing fails or fields are empty
fn extract_cmdline_from_extra(extra_str: &str, comm: &str) -> String {
    // Try to parse as ProcessAction extra
    if let Ok(json) = serde_json::from_str::<serde_json::Value>(extra_str) {
        // Try args first (full command line)
        if let Some(args) = json.get("args").and_then(|v| v.as_str()) {
            if !args.is_empty() {
                return args.to_string();
            }
        }
        // Try filename as fallback
        if let Some(filename) = json.get("filename").and_then(|v| v.as_str()) {
            if !filename.is_empty() {
                return filename.to_string();
            }
        }
    }
    // Fallback to comm (process name, max 16 chars)
    comm.to_string()
}

// Backward compatibility alias
pub type SqliteStore = AuditStore;

#[cfg(test)]
mod tests {
    use super::*;

    fn llm_record(
        provider: &str,
        input_tokens: u64,
        output_tokens: u64,
        cache_creation_tokens: u64,
        cache_read_tokens: u64,
        timestamp_ns: u64,
    ) -> AuditRecord {
        AuditRecord {
            id: None,
            event_type: AuditEventType::LlmCall,
            timestamp_ns,
            pid: 77,
            ppid: None,
            comm: "agent".to_string(),
            duration_ns: 0,
            extra: AuditExtra::LlmCall {
                provider: Some(provider.to_string()),
                model: None,
                request_method: None,
                request_path: None,
                response_status: None,
                input_tokens,
                output_tokens,
                cache_creation_tokens,
                cache_read_tokens,
                is_sse: true,
            },
            session_id: None,
        }
    }

    #[test]
    fn test_session_id_round_trip() {
        // Use an in-memory Connection to avoid tempfile dependency, then manually
        // replicate what AuditStore::new does (create table + migration).
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                timestamp_ns INTEGER NOT NULL,
                pid INTEGER NOT NULL,
                ppid INTEGER,
                comm TEXT NOT NULL,
                duration_ns INTEGER DEFAULT 0,
                extra TEXT
            );",
        )
        .unwrap();
        ensure_correlation_columns(&conn, "audit_events").unwrap();

        let store = AuditStore {
            conn,
            table_name: "audit_events".to_string(),
            has_session_id: AtomicBool::new(true),
        };

        let record = AuditRecord {
            id: None,
            event_type: AuditEventType::ProcessAction,
            timestamp_ns: 1_000_000_000,
            pid: 42,
            ppid: Some(1),
            comm: "bash".to_string(),
            duration_ns: 500_000,
            extra: AuditExtra::ProcessAction {
                filename: Some("/bin/bash".to_string()),
                args: Some("echo hi".to_string()),
                exit_code: None,
                signal: None,
            },
            session_id: Some("sess-abc-123".to_string()),
        };
        store.insert(&record).unwrap();

        let results = store.query_since(0, None).unwrap();
        assert_eq!(results.len(), 1);
        assert_eq!(
            results[0].session_id.as_deref(),
            Some("sess-abc-123"),
            "session_id must survive insert→query round-trip"
        );
    }

    #[test]
    fn test_session_id_none_round_trip() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                timestamp_ns INTEGER NOT NULL,
                pid INTEGER NOT NULL,
                ppid INTEGER,
                comm TEXT NOT NULL,
                duration_ns INTEGER DEFAULT 0,
                extra TEXT
            );",
        )
        .unwrap();
        ensure_correlation_columns(&conn, "audit_events").unwrap();

        let store = AuditStore {
            conn,
            table_name: "audit_events".to_string(),
            has_session_id: AtomicBool::new(true),
        };

        let record = AuditRecord {
            id: None,
            event_type: AuditEventType::ProcessAction,
            timestamp_ns: 2_000_000_000,
            pid: 43,
            ppid: None,
            comm: "ls".to_string(),
            duration_ns: 100_000,
            extra: AuditExtra::ProcessAction {
                filename: Some("/bin/ls".to_string()),
                args: Some("ls -la".to_string()),
                exit_code: Some(0),
                signal: None,
            },
            session_id: None,
        };
        store.insert(&record).unwrap();

        let results = store.query_by_pid(43, 0, None).unwrap();
        assert_eq!(results.len(), 1);
        assert_eq!(results[0].session_id, None);
    }

    #[test]
    fn test_ensure_correlation_columns_idempotent() {
        let conn = Connection::open_in_memory().unwrap();
        // Pre-existing audit table WITHOUT the correlation columns (old DB).
        conn.execute_batch(
            "CREATE TABLE audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                timestamp_ns INTEGER NOT NULL,
                pid INTEGER NOT NULL,
                comm TEXT NOT NULL,
                extra TEXT
            );",
        )
        .unwrap();

        // Run twice: must be idempotent. A naive ALTER without the pragma guard
        // would error "duplicate column name" on the second call.
        ensure_correlation_columns(&conn, "audit_events").unwrap();
        ensure_correlation_columns(&conn, "audit_events").unwrap();

        let cols: std::collections::HashSet<String> = {
            let mut stmt = conn.prepare("PRAGMA table_info(audit_events)").unwrap();
            stmt.query_map([], |r| r.get::<_, String>(1))
                .unwrap()
                .filter_map(|r| r.ok())
                .collect()
        };
        assert!(cols.contains("session_id"));
        assert!(cols.contains("conversation_id"));

        let idx: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master \
                 WHERE type = 'index' AND name = 'idx_audit_events_session_id'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(idx, 1);
    }

    #[test]
    fn test_summary_top_commands_are_stable_on_count_ties() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                timestamp_ns INTEGER NOT NULL,
                pid INTEGER NOT NULL,
                ppid INTEGER,
                comm TEXT NOT NULL,
                duration_ns INTEGER DEFAULT 0,
                extra TEXT
            );",
        )
        .unwrap();
        ensure_correlation_columns(&conn, "audit_events").unwrap();
        let store = AuditStore {
            conn,
            table_name: "audit_events".to_string(),
            has_session_id: AtomicBool::new(true),
        };

        // 20 distinct commands recorded once each: every count ties at 1, so
        // both the top-10 cut and its order used to follow the HashMap
        // iteration order (randomized per process) and two runs over the same
        // rows could list different commands.
        for index in 0..20u32 {
            store
                .insert(&AuditRecord {
                    id: None,
                    event_type: AuditEventType::ProcessAction,
                    timestamp_ns: 1_000_000_000 + u64::from(index),
                    pid: 1000 + index,
                    ppid: Some(1),
                    comm: "bash".to_string(),
                    duration_ns: 0,
                    extra: AuditExtra::ProcessAction {
                        filename: None,
                        args: Some(format!("cmd-{index:02}")),
                        exit_code: Some(0),
                        signal: None,
                    },
                    session_id: None,
                })
                .unwrap();
        }

        let summary = store.summary(0).unwrap();
        let names: Vec<&str> = summary
            .top_commands
            .iter()
            .map(|(command, _)| command.as_str())
            .collect();
        let expected: Vec<String> = (0..10).map(|index| format!("cmd-{index:02}")).collect();
        assert_eq!(
            names, expected,
            "count ties must be broken by name, not by map order"
        );
    }

    #[test]
    fn test_summary_counts_anthropic_cache_tokens_as_billed_input() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                timestamp_ns INTEGER NOT NULL,
                pid INTEGER NOT NULL,
                ppid INTEGER,
                comm TEXT NOT NULL,
                duration_ns INTEGER DEFAULT 0,
                extra TEXT
            );",
        )
        .unwrap();
        ensure_correlation_columns(&conn, "audit_events").unwrap();
        let store = AuditStore {
            conn,
            table_name: "audit_events".to_string(),
            has_session_id: AtomicBool::new(true),
        };

        // Anthropic reports cache creation/read outside `input_tokens`, so
        // both are billed input — the same rule as
        // `TokenRecord::billed_input_tokens` and the `billed_input_col!` SQL
        // mirror in genai/mod.rs.
        store
            .insert(&llm_record("anthropic", 100, 10, 1_000, 500, 1))
            .unwrap();
        // OpenAI-compatible providers already include cached tokens inside
        // `input_tokens`; adding their cache columns again inflates the total,
        // so only the raw input may count.
        store
            .insert(&llm_record("openai", 200, 20, 3_000, 4_000, 2))
            .unwrap();

        let summary = store.summary(0).unwrap();
        assert_eq!(summary.total_llm_calls, 2);
        assert_eq!(
            summary.total_input_tokens, 1_800,
            "billed input = anthropic raw + cache, openai raw only"
        );
        assert_eq!(summary.total_output_tokens, 30);
    }

    /// In-memory store with the production schema, for the boundary tests.
    fn in_memory_store() -> AuditStore {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                timestamp_ns INTEGER NOT NULL,
                pid INTEGER NOT NULL,
                ppid INTEGER,
                comm TEXT NOT NULL,
                duration_ns INTEGER DEFAULT 0,
                extra TEXT
            );",
        )
        .unwrap();
        ensure_correlation_columns(&conn, "audit_events").unwrap();
        AuditStore {
            conn,
            table_name: "audit_events".to_string(),
            has_session_id: AtomicBool::new(true),
        }
    }

    #[test]
    fn read_only_queries_survive_a_table_shadowing_the_probe_function() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("audit.db");
        {
            let rw = AuditStore::with_table(&db_path, "audit_events").unwrap();
            let mut record = process_action_at(1_000);
            record.session_id = Some("sess-1".to_string());
            rw.insert(&record).unwrap();
        }
        Connection::open(&db_path)
            .unwrap()
            .execute_batch("CREATE TABLE pragma_table_info (note TEXT);")
            .unwrap();

        let ro = AuditStore::open_read_only_existing(&db_path, "audit_events").unwrap();
        let records = ro.query_since(0, None).unwrap();
        assert_eq!(records.len(), 1);
        assert_eq!(records[0].session_id.as_deref(), Some("sess-1"));
    }

    fn process_action_at(timestamp_ns: u64) -> AuditRecord {
        AuditRecord {
            id: None,
            event_type: AuditEventType::ProcessAction,
            timestamp_ns,
            pid: 42,
            ppid: Some(1),
            comm: "bash".to_string(),
            duration_ns: 0,
            extra: AuditExtra::ProcessAction {
                filename: Some("/bin/true".to_string()),
                args: None,
                exit_code: Some(0),
                signal: None,
            },
            session_id: None,
        }
    }

    /// The audit tables keep timestamps as i64 nanoseconds — the
    /// representation the audit API already refuses unrepresentable values
    /// for (`reject_unrepresentable_window`, and the sibling stores'
    /// `TimestampOutOfRange`) — but this store's own conversions used a raw
    /// `as i64`. A larger u64 wrapped into a negative number, so every caller
    /// silently got the wrong result: `insert` stored a pre-1970 timestamp,
    /// `query_since` answered EVERY row for a bound in the year 2262+, and
    /// `purge_before` deleted nothing for a cutoff that means "purge
    /// everything".
    #[test]
    fn nanoseconds_beyond_i64_are_refused_not_wrapped() {
        let store = in_memory_store();
        let beyond = u64::MAX; // one nanosecond past 2^63 ns (year 2262+)

        assert!(
            store.insert(&process_action_at(beyond)).is_err(),
            "insert must refuse a timestamp that cannot be stored as i64 ns"
        );
        assert!(
            store.query_since(beyond, None).is_err(),
            "a since bound beyond i64 ns must be refused, not answer every row"
        );
        assert!(
            store.purge_before(beyond).is_err(),
            "a purge cutoff beyond i64 ns must be refused, not delete nothing"
        );

        // A duration is the same u64 nanosecond quantity.
        let mut record = process_action_at(1_000);
        record.duration_ns = beyond;
        assert!(
            store.insert(&record).is_err(),
            "insert must refuse a duration that cannot be stored as i64 ns"
        );

        // Representable values keep working end to end.
        store.insert(&process_action_at(1_000)).unwrap();
        assert_eq!(store.query_since(1_000, None).unwrap().len(), 1);
        assert_eq!(
            store.purge_before(1_001).unwrap(),
            1,
            "a representable cutoff still purges"
        );
    }

    /// `query_by_pid` and `summary` take the same u64 nanosecond window bound
    /// as the entry points hardened above, but their own queries still used a
    /// raw `as i64`, so a bound past `i64::MAX` wrapped negative and matched
    /// every row instead of refusing.
    #[test]
    fn pid_and_summary_windows_refuse_beyond_i64() {
        let store = in_memory_store();
        store.insert(&process_action_at(1_000)).unwrap();
        let beyond = u64::MAX;

        assert!(
            store.query_by_pid(42, beyond, None).is_err(),
            "query_by_pid must refuse a since bound beyond i64 ns, not wrap it negative and match every row"
        );
        assert!(
            store.summary(beyond).is_err(),
            "summary must refuse a since bound beyond i64 ns, not wrap it negative and count the whole table"
        );

        // Representable bounds keep working.
        assert_eq!(store.query_by_pid(42, 1_000, None).unwrap().len(), 1);
        assert_eq!(store.summary(1_000).unwrap().total_process_actions, 1);
    }

    #[test]
    fn read_only_existing_reads_legacy_audit_table_without_session_id_and_observes_migration() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("legacy-audit.db");
        {
            let conn = Connection::open(&db_path).unwrap();
            conn.pragma_update(None, "journal_mode", "WAL").unwrap();
            // Pre-#1025 schema: lacks `session_id` and `conversation_id`.
            conn.execute_batch(
                "CREATE TABLE audit_events (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type    TEXT NOT NULL,
                    timestamp_ns  INTEGER NOT NULL,
                    pid           INTEGER NOT NULL,
                    ppid          INTEGER,
                    comm          TEXT NOT NULL,
                    duration_ns   INTEGER DEFAULT 0,
                    extra         TEXT
                );",
            )
            .unwrap();
            let proc_extra = serde_json::to_string(&AuditExtra::ProcessAction {
                filename: Some("/bin/echo".to_string()),
                args: Some("echo legacy".to_string()),
                exit_code: Some(0),
                signal: None,
            })
            .unwrap();
            let llm_extra = serde_json::to_string(&AuditExtra::LlmCall {
                provider: Some("openai".to_string()),
                model: Some("gpt-5".to_string()),
                request_method: Some("POST".to_string()),
                request_path: Some("/v1/responses".to_string()),
                response_status: Some(200),
                input_tokens: 120,
                output_tokens: 30,
                cache_creation_tokens: 0,
                cache_read_tokens: 0,
                is_sse: false,
            })
            .unwrap();
            conn.execute(
                "INSERT INTO audit_events
                    (event_type, timestamp_ns, pid, ppid, comm, duration_ns, extra)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                params![
                    "process_action",
                    1_000i64,
                    42u32,
                    1i64,
                    "echo",
                    50i64,
                    proc_extra
                ],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO audit_events
                    (event_type, timestamp_ns, pid, ppid, comm, duration_ns, extra)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
                params![
                    "llm_call", 2_000i64, 77u32, 1i64, "agent", 250i64, llm_extra
                ],
            )
            .unwrap();
        }

        let wal_path = db_path.with_file_name("legacy-audit.db-wal");
        let shm_path = db_path.with_file_name("legacy-audit.db-shm");
        assert!(!wal_path.exists() && !shm_path.exists());

        let ro = AuditStore::open_read_only_existing(&db_path, "audit_events")
            .expect("read-only open on pre-#1025 audit database");
        // Opening read-only must not perform eager schema reads that materialize
        // WAL sidecars before a query runs.
        assert!(!wal_path.exists() && !shm_path.exists());

        let all = ro.query_since(0, None).unwrap();
        assert_eq!(all.len(), 2);
        assert!(all.iter().all(|rec| rec.session_id.is_none()));

        let filtered = ro
            .query_since(0, Some(AuditEventType::ProcessAction))
            .unwrap();
        assert_eq!(filtered.len(), 1);
        assert_eq!(filtered[0].pid, 42);
        assert_eq!(filtered[0].session_id, None);

        let by_pid = ro.query_by_pid(42, 0, None).unwrap();
        assert_eq!(by_pid.len(), 1);
        assert_eq!(by_pid[0].session_id, None);

        let by_pid_filtered = ro
            .query_by_pid(42, 0, Some(AuditEventType::ProcessAction))
            .unwrap();
        assert_eq!(by_pid_filtered.len(), 1);
        assert_eq!(by_pid_filtered[0].session_id, None);

        let summary = ro.summary(0).unwrap();
        assert_eq!(summary.total_llm_calls, 1);
        assert_eq!(summary.total_process_actions, 1);
        assert_eq!(ro.count().unwrap(), 2);

        // Read-only queries must not alter the on-disk schema.
        {
            let check_conn = Connection::open(&db_path).unwrap();
            assert!(!table_has_column(&check_conn, "audit_events", "session_id").unwrap());
        }

        // Concurrent migration via a writable opener must become visible on the
        // already-open read-only handle without reopening it.
        let rw = AuditStore::with_table(&db_path, "audit_events").unwrap();
        let mut migrated_record = process_action_at(3_000);
        migrated_record.session_id = Some("sess-after-migration".to_string());
        rw.insert(&migrated_record).unwrap();

        let after_all = ro.query_since(0, None).unwrap();
        assert_eq!(after_all.len(), 3);
        assert_eq!(
            after_all[2].session_id.as_deref(),
            Some("sess-after-migration")
        );

        let after_pid = ro
            .query_by_pid(42, 0, Some(AuditEventType::ProcessAction))
            .unwrap();
        assert_eq!(after_pid.len(), 2);
        assert_eq!(after_pid[0].session_id, None);
        assert_eq!(
            after_pid[1].session_id.as_deref(),
            Some("sess-after-migration")
        );
    }

    #[test]
    fn read_only_existing_still_errors_when_audit_table_is_missing() {
        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("empty-audit.db");
        {
            let conn = Connection::open(&db_path).unwrap();
            conn.execute_batch("CREATE TABLE unrelated (id INTEGER PRIMARY KEY);")
                .unwrap();
        }

        let ro = AuditStore::open_read_only_existing(&db_path, "audit_events").unwrap();
        assert!(ro.query_since(0, None).is_err());
        assert!(ro.query_by_pid(42, 0, None).is_err());
    }
}
