//! Token consumption breakdown storage and querying
//!
//! Stores `TokenConsumptionBreakdown` records in SQLite.
//! Fields `per_message` and `output_per_block` are intentionally excluded.

use std::collections::HashMap;
use std::path::PathBuf;

use anyhow::Context;

use agentsight_sqlite_lifecycle::{
    CheckpointOutcome, ConnectionOptions, checkpoint_truncate, open_connection,
};
use rusqlite::{Connection, params};
use serde::{Deserialize, Serialize};

use crate::analyzer::TokenConsumptionBreakdown;

/// A row stored in the token_consumption table (excludes per_message and output_per_block)
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TokenConsumptionRecord {
    /// Row id (set after retrieval)
    pub id: Option<i64>,
    /// Timestamp in nanoseconds since Unix epoch
    pub timestamp_ns: u64,
    /// Process ID
    pub pid: u32,
    /// Process command name
    pub comm: String,
    /// LLM provider (e.g., "openai", "anthropic")
    pub provider: String,
    /// Model name
    pub model: String,
    /// Total input tokens
    pub total_input_tokens: usize,
    /// Total output tokens
    pub total_output_tokens: usize,
    /// Tool definitions token count
    pub tools_tokens: usize,
    /// System prompt token count
    pub system_prompt_tokens: usize,
    /// Token count by role, stored as JSON (e.g. {"user":100,"assistant":50})
    pub by_role_json: String,
    /// Output token count by content type, stored as JSON
    pub output_by_type_json: String,
}

impl TokenConsumptionRecord {
    /// Total tokens (input + output)
    pub fn total_tokens(&self) -> usize {
        self.total_input_tokens + self.total_output_tokens
    }

    /// Deserialise `by_role_json`, returning an error for malformed counts.
    pub fn by_role(&self) -> anyhow::Result<HashMap<String, usize>> {
        serde_json::from_str(&self.by_role_json).with_context(|| {
            format!(
                "Invalid by_role_json in token_consumption row {:?}",
                self.id
            )
        })
    }

    /// Deserialise `output_by_type_json`, returning an error for malformed counts.
    pub fn output_by_type(&self) -> anyhow::Result<HashMap<String, usize>> {
        serde_json::from_str(&self.output_by_type_json).with_context(|| {
            format!(
                "Invalid output_by_type_json in token_consumption row {:?}",
                self.id
            )
        })
    }
}

/// Query filter for token consumption records
#[derive(Debug, Clone, Default)]
pub struct TokenConsumptionFilter {
    /// Optional start timestamp (ns)
    pub start_ns: Option<u64>,
    /// Optional end timestamp (ns)
    pub end_ns: Option<u64>,
    /// Optional provider filter
    pub provider: Option<String>,
    /// Optional model filter
    pub model: Option<String>,
    /// Max number of rows to return (0 = no limit)
    pub limit: usize,
}

/// Aggregated query result for token consumption
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TokenConsumptionQueryResult {
    /// Human-readable period label
    pub period: String,
    /// Number of records
    pub record_count: u64,
    /// Total input tokens
    pub total_input_tokens: u64,
    /// Total output tokens
    pub total_output_tokens: u64,
    /// Total tokens
    pub total_tokens: u64,
    /// Aggregated by-role totals
    pub by_role: HashMap<String, u64>,
    /// Aggregated output-by-type totals
    pub output_by_type: HashMap<String, u64>,
    /// Total tools tokens
    pub tools_tokens: u64,
    /// Total system prompt tokens
    pub system_prompt_tokens: u64,
    /// Individual records (only populated when `include_records` is true)
    pub records: Vec<TokenConsumptionRecord>,
}

/// SQLite-backed store for `TokenConsumptionBreakdown`
pub struct TokenConsumptionStore {
    conn: Connection,
    table_name: String,
}

impl TokenConsumptionStore {
    /// Delete one expired row while a paced maintenance pass owns the writer.
    pub(in crate::storage) fn purge_expired_step(&self, cutoff_ns: u64) -> anyhow::Result<usize> {
        let sql = format!(
            "DELETE FROM {} WHERE id IN (SELECT id FROM {} WHERE timestamp_ns < ?1 ORDER BY timestamp_ns LIMIT 1)",
            self.table_name, self.table_name
        );
        Ok(self
            .conn
            .prepare_cached(&sql)?
            .execute(params![super::clamp_cutoff_ns(cutoff_ns)])?)
    }

    /// Delegate commit-time checkpoints to the registered maintenance worker.
    pub(in crate::storage) fn use_managed_checkpoints(&self) -> anyhow::Result<()> {
        agentsight_sqlite_lifecycle::disable_auto_checkpoint(&self.conn)?;
        Ok(())
    }

    /// Create store with default table name
    pub fn new(path: impl Into<PathBuf>) -> anyhow::Result<Self> {
        Self::with_table(path, "token_consumption")
    }

    /// Create store with custom table name
    pub fn with_table(path: impl Into<PathBuf>, table_name: &str) -> anyhow::Result<Self> {
        let path = path.into();
        let conn = open_connection(&path, ConnectionOptions::default())?;
        let table_name = table_name.to_string();

        conn.execute_batch(&format!(
            "CREATE TABLE IF NOT EXISTS {table_name} (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_ns         INTEGER NOT NULL,
                pid                  INTEGER NOT NULL DEFAULT 0,
                comm                 TEXT    NOT NULL DEFAULT '',
                provider             TEXT    NOT NULL,
                model                TEXT    NOT NULL,
                total_input_tokens   INTEGER NOT NULL,
                total_output_tokens  INTEGER NOT NULL,
                tools_tokens         INTEGER NOT NULL DEFAULT 0,
                system_prompt_tokens INTEGER NOT NULL DEFAULT 0,
                by_role_json         TEXT    NOT NULL DEFAULT '{{}}',
                output_by_type_json  TEXT    NOT NULL DEFAULT '{{}}'
            );
            CREATE INDEX IF NOT EXISTS idx_{table_name}_ts   ON {table_name}(timestamp_ns);
            CREATE INDEX IF NOT EXISTS idx_{table_name}_prov ON {table_name}(provider);
            CREATE INDEX IF NOT EXISTS idx_{table_name}_model ON {table_name}(model);",
        ))?;

        Ok(TokenConsumptionStore { conn, table_name })
    }

    /// Default storage path
    pub fn default_path() -> PathBuf {
        crate::config::default_base_path().join("agentsight.db")
    }

    /// Insert a `TokenConsumptionBreakdown` record.
    ///
    /// Callers should supply `timestamp_ns`, `pid`, and `comm` from the
    /// surrounding HTTP context; they are not part of the breakdown itself.
    pub fn insert(
        &self,
        breakdown: &TokenConsumptionBreakdown,
        timestamp_ns: u64,
        pid: u32,
        comm: &str,
    ) -> anyhow::Result<i64> {
        let by_role_json = serde_json::to_string(&breakdown.by_role)?;
        let output_by_type_json = serde_json::to_string(&breakdown.output_by_type)?;

        let sql = format!(
            "INSERT INTO {} (
                timestamp_ns, pid, comm, provider, model,
                total_input_tokens, total_output_tokens,
                tools_tokens, system_prompt_tokens,
                by_role_json, output_by_type_json
             ) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11)",
            self.table_name
        );

        self.conn
            .prepare_cached(&sql)?
            .execute(params![
                timestamp_ns,
                pid,
                comm,
                breakdown.provider,
                breakdown.model,
                breakdown.total_input_tokens,
                breakdown.total_output_tokens,
                breakdown.tools_tokens,
                breakdown.system_prompt_tokens,
                by_role_json,
                output_by_type_json,
            ])
            .context("Failed to insert token_consumption record")?;

        Ok(self.conn.last_insert_rowid())
    }

    /// Query records with the given filter.
    ///
    /// Returns individual rows sorted by timestamp descending.
    pub fn query(
        &self,
        filter: &TokenConsumptionFilter,
    ) -> anyhow::Result<Vec<TokenConsumptionRecord>> {
        // SQLite stores signed integers. An unsigned lower bound above its
        // range cannot match any row; upper bounds must remain monotonic.
        if filter.start_ns.is_some_and(|start| start > i64::MAX as u64) {
            return Ok(Vec::new());
        }
        let mut conditions: Vec<String> = Vec::new();
        let mut bind_idx = 1usize;

        if filter.start_ns.is_some() {
            conditions.push(format!("timestamp_ns >= ?{bind_idx}"));
            bind_idx += 1;
        }
        if filter.end_ns.is_some() {
            conditions.push(format!("timestamp_ns <= ?{bind_idx}"));
            bind_idx += 1;
        }
        if filter.provider.is_some() {
            conditions.push(format!("provider = ?{bind_idx}"));
            bind_idx += 1;
        }
        if filter.model.is_some() {
            conditions.push(format!("model = ?{bind_idx}"));
        }

        let where_clause = if conditions.is_empty() {
            String::new()
        } else {
            format!("WHERE {}", conditions.join(" AND "))
        };

        let limit_clause = if filter.limit > 0 {
            format!("LIMIT {}", filter.limit)
        } else {
            String::new()
        };

        let sql = format!(
            "SELECT id, timestamp_ns, pid, comm, provider, model,
                    total_input_tokens, total_output_tokens,
                    tools_tokens, system_prompt_tokens,
                    by_role_json, output_by_type_json
             FROM {} {} ORDER BY timestamp_ns DESC {}",
            self.table_name, where_clause, limit_clause
        );

        let mut stmt = self.conn.prepare(&sql)?;

        // Bind parameters positionally
        let mut param_values: Vec<rusqlite::types::Value> = Vec::new();
        if let Some(v) = filter.start_ns {
            param_values.push(rusqlite::types::Value::Integer(v as i64));
        }
        if let Some(v) = filter.end_ns {
            param_values.push(rusqlite::types::Value::Integer(super::clamp_cutoff_ns(v)));
        }
        if let Some(ref v) = filter.provider {
            param_values.push(rusqlite::types::Value::Text(v.clone()));
        }
        if let Some(ref v) = filter.model {
            param_values.push(rusqlite::types::Value::Text(v.clone()));
        }

        let params_ref: Vec<&dyn rusqlite::ToSql> = param_values
            .iter()
            .map(|v| v as &dyn rusqlite::ToSql)
            .collect();

        let records = stmt
            .query_map(params_ref.as_slice(), |row| {
                Ok(TokenConsumptionRecord {
                    id: Some(row.get::<_, i64>(0)?),
                    timestamp_ns: row.get(1)?,
                    pid: row.get(2)?,
                    comm: row.get(3)?,
                    provider: row.get(4)?,
                    model: row.get(5)?,
                    total_input_tokens: row.get(6)?,
                    total_output_tokens: row.get(7)?,
                    tools_tokens: row.get(8)?,
                    system_prompt_tokens: row.get(9)?,
                    by_role_json: row.get(10)?,
                    output_by_type_json: row.get(11)?,
                })
            })?
            .collect::<rusqlite::Result<Vec<_>>>()
            .context("Failed to read token_consumption records")?;

        Ok(records)
    }

    /// Aggregate records with the given filter into a summary result.
    pub fn aggregate(
        &self,
        filter: &TokenConsumptionFilter,
        period_label: impl Into<String>,
        include_records: bool,
    ) -> anyhow::Result<TokenConsumptionQueryResult> {
        // The limit bounds the returned row list, not the rows an aggregate
        // covers: scanning with it made every total describe only the newest
        // N records of the filter match.
        let requested_limit = filter.limit;
        let mut scan_filter = filter.clone();
        scan_filter.limit = 0;
        let mut records = self.query(&scan_filter)?;

        let record_count = records.len() as u64;
        let sum = |field: fn(&TokenConsumptionRecord) -> usize| {
            records.iter().try_fold(0u64, |total, record| {
                total
                    .checked_add(field(record) as u64)
                    .context("Token consumption aggregate exceeds u64 range")
            })
        };
        let total_input_tokens = sum(|r| r.total_input_tokens)?;
        let total_output_tokens = sum(|r| r.total_output_tokens)?;
        let total_tokens = total_input_tokens
            .checked_add(total_output_tokens)
            .context("Token consumption total exceeds u64 range")?;
        let tools_tokens = sum(|r| r.tools_tokens)?;
        let system_prompt_tokens = sum(|r| r.system_prompt_tokens)?;

        // Aggregate by_role and output_by_type across all records
        let mut by_role: HashMap<String, u64> = HashMap::new();
        let mut output_by_type: HashMap<String, u64> = HashMap::new();

        for rec in &records {
            for (role, cnt) in rec.by_role()? {
                let total = by_role.entry(role).or_insert(0);
                *total = total
                    .checked_add(cnt as u64)
                    .context("Token role aggregate exceeds u64 range")?;
            }
            for (typ, cnt) in rec.output_by_type()? {
                let total = output_by_type.entry(typ).or_insert(0);
                *total = total
                    .checked_add(cnt as u64)
                    .context("Token output aggregate exceeds u64 range")?;
            }
        }

        let rows = if include_records {
            if requested_limit > 0 {
                records.truncate(requested_limit);
            }
            records
        } else {
            Vec::new()
        };

        Ok(TokenConsumptionQueryResult {
            period: period_label.into(),
            record_count,
            total_input_tokens,
            total_output_tokens,
            total_tokens,
            by_role,
            output_by_type,
            tools_tokens,
            system_prompt_tokens,
            records: rows,
        })
    }

    /// Query records in a time range
    pub fn by_time_range(
        &self,
        start_ns: u64,
        end_ns: u64,
    ) -> anyhow::Result<Vec<TokenConsumptionRecord>> {
        self.query(&TokenConsumptionFilter {
            start_ns: Some(start_ns),
            end_ns: Some(end_ns),
            ..Default::default()
        })
    }

    /// Purge records older than the given timestamp.
    ///
    /// Cutoffs above `i64::MAX` are clamped to `i64::MAX`, deleting all
    /// representable rows (`timestamp_ns < i64::MAX`) rather than treating
    /// `u64::MAX` as a no-op. Returns the number of deleted rows.
    pub fn purge_before(&self, cutoff_ns: u64) -> anyhow::Result<u64> {
        let deleted = self.conn.execute(
            &format!("DELETE FROM {} WHERE timestamp_ns < ?1", self.table_name),
            params![super::clamp_cutoff_ns(cutoff_ns)],
        )?;
        Ok(deleted as u64)
    }

    /// Timestamp of the oldest stored row, `None` when the table is empty.
    pub(crate) fn oldest_timestamp_ns(&self) -> rusqlite::Result<Option<i64>> {
        let sql = format!("SELECT MIN(timestamp_ns) FROM {}", self.table_name);
        self.conn.query_row(&sql, [], |row| row.get(0))
    }

    /// Delete the oldest N records by timestamp.
    ///
    /// Used for size-based pruning when the database file exceeds its
    /// configured maximum.
    pub fn delete_oldest_batch(&self, limit: usize) -> anyhow::Result<usize> {
        let deleted = self.conn.execute(
            &format!(
                "DELETE FROM {} WHERE id IN (
                    SELECT id FROM {} ORDER BY timestamp_ns ASC LIMIT ?1
                )",
                self.table_name, self.table_name
            ),
            params![limit as i64],
        )?;
        Ok(deleted)
    }

    /// Execute WAL checkpoint to flush WAL data back to the main database file.
    pub fn checkpoint(&self) -> anyhow::Result<()> {
        match checkpoint_truncate(&self.conn)? {
            CheckpointOutcome::Completed => Ok(()),
            CheckpointOutcome::Busy => anyhow::bail!("WAL checkpoint remained busy"),
        }
    }

    /// Number of stored records
    pub fn count(&self) -> u64 {
        self.conn
            .query_row(
                &format!("SELECT COUNT(*) FROM {}", self.table_name),
                [],
                |row| row.get::<_, i64>(0),
            )
            .unwrap_or(0) as u64
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    #[test]
    fn unsigned_time_windows_do_not_wrap() {
        let path = unique_db_path("unsigned_window");
        let store = TokenConsumptionStore::new(&path).unwrap();
        store
            .insert(&make_breakdown("openai", "fixture"), 10, 1, "fixture")
            .unwrap();
        assert_eq!(store.by_time_range(0, u64::MAX).unwrap().len(), 1);
        assert!(
            store
                .by_time_range(i64::MAX as u64 + 1, u64::MAX)
                .unwrap()
                .is_empty()
        );
        assert!(store.by_time_range(11, 10).unwrap().is_empty());
        drop(store);
        cleanup_db(&path);
    }

    #[test]
    fn unrepresentable_counters_and_timestamps_are_rejected() {
        let path = unique_db_path("unsigned_insert");
        let store = TokenConsumptionStore::new(&path).unwrap();
        let mut bd = make_breakdown("openai", "fixture");
        assert!(store.insert(&bd, u64::MAX, 1, "fixture").is_err());
        if usize::BITS == 64 {
            bd.total_input_tokens = usize::MAX;
            assert!(store.insert(&bd, 10, 1, "fixture").is_err());
        }
        assert_eq!(store.count(), 0);
        drop(store);
        cleanup_db(&path);
    }

    #[test]
    fn aggregates_reject_numeric_overflow() {
        let path = unique_db_path("aggregate_overflow");
        let store = TokenConsumptionStore::new(&path).unwrap();
        let mut bd = make_breakdown("openai", "fixture");
        store.insert(&bd, 10, 1, "fixture").unwrap();
        store
            .conn
            .execute(
                "UPDATE token_consumption SET total_input_tokens=?1, total_output_tokens=?1",
                [i64::MAX],
            )
            .unwrap();
        store.insert(&bd, 11, 1, "fixture").unwrap();
        assert!(
            store
                .aggregate(&TokenConsumptionFilter::default(), "fixture", false)
                .is_err()
        );
        store
            .conn
            .execute("DELETE FROM token_consumption", [])
            .unwrap();
        bd.by_role.insert("user".into(), 1);
        store.insert(&bd, 12, 1, "fixture").unwrap();
        store
            .conn
            .execute(
                "UPDATE token_consumption SET by_role_json=?1",
                [r#"{"user":18446744073709551615}"#],
            )
            .unwrap();
        store.insert(&bd, 13, 1, "fixture").unwrap();
        assert!(
            store
                .aggregate(&TokenConsumptionFilter::default(), "fixture", false)
                .is_err()
        );
        drop(store);
        cleanup_db(&path);
    }

    #[test]
    fn malformed_rows_fail_queries_and_aggregates() {
        let path = unique_db_path("malformed_rows");
        let store = TokenConsumptionStore::new(&path).unwrap();
        store
            .insert(&make_breakdown("openai", "fixture"), 10, 1, "fixture")
            .unwrap();
        let filter = TokenConsumptionFilter::default();
        for (column, bad_value) in [
            ("model", "x'ff'"),
            ("total_input_tokens", "'broken'"),
            ("total_input_tokens", "-1"),
            ("pid", "4294967296"),
        ] {
            store.conn.execute_batch("BEGIN").unwrap();
            let sql = format!("UPDATE token_consumption SET {column}={bad_value}");
            store.conn.execute(&sql, []).unwrap();
            assert!(store.query(&filter).is_err(), "{column}={bad_value}");
            assert!(store.aggregate(&filter, "fixture", false).is_err());
            store.conn.execute_batch("ROLLBACK").unwrap();
        }
        for column in ["by_role_json", "output_by_type_json"] {
            store.conn.execute_batch("BEGIN").unwrap();
            store
                .conn
                .execute(
                    &format!("UPDATE token_consumption SET {column}='broken'"),
                    [],
                )
                .unwrap();
            assert!(store.aggregate(&filter, "fixture", false).is_err());
            let record = store.query(&filter).unwrap().pop().unwrap();
            if column == "by_role_json" {
                assert!(record.by_role().is_err());
            } else {
                assert!(record.output_by_type().is_err());
            }
            store.conn.execute_batch("ROLLBACK").unwrap();
        }
        drop(store);
        cleanup_db(&path);
    }

    fn unique_db_path(label: &str) -> PathBuf {
        std::env::temp_dir().join(format!(
            "agentsight_token_consumption_{label}_{}_{}.db",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ))
    }

    fn cleanup_db(path: &std::path::Path) {
        let _ = std::fs::remove_file(path);
        let _ = std::fs::remove_file(format!("{}-wal", path.display()));
        let _ = std::fs::remove_file(format!("{}-shm", path.display()));
    }

    fn make_breakdown(provider: &str, model: &str) -> TokenConsumptionBreakdown {
        let mut by_role = HashMap::new();
        by_role.insert("user".to_string(), 100usize);
        by_role.insert("assistant".to_string(), 50usize);

        let mut output_by_type = HashMap::new();
        output_by_type.insert("text".to_string(), 80usize);

        TokenConsumptionBreakdown {
            timestamp_ns: 1_000_000_000,
            pid: 123,
            comm: "python".to_string(),
            provider: provider.to_string(),
            model: model.to_string(),
            total_input_tokens: 150,
            total_output_tokens: 80,
            by_role,
            per_message: vec![],
            tools_tokens: 20,
            system_prompt_tokens: 10,
            output_by_type,
            output_per_block: vec![],
        }
    }

    #[test]
    fn test_insert_and_query() {
        let path = unique_db_path("insert_query");
        let store = TokenConsumptionStore::new(&path).unwrap();

        let bd = make_breakdown("openai", "gpt-4o");
        let id = store.insert(&bd, 1_000_000_000, 123, "python").unwrap();
        assert!(id > 0);

        let records = store.query(&TokenConsumptionFilter::default()).unwrap();
        assert!(!records.is_empty());
        let rec = &records[0];
        assert_eq!(rec.provider, "openai");
        assert_eq!(rec.model, "gpt-4o");
        assert_eq!(rec.total_input_tokens, 150);
        assert_eq!(rec.total_output_tokens, 80);
        assert_eq!(rec.by_role().unwrap().get("user"), Some(&100));

        cleanup_db(&path);
    }

    #[test]
    fn test_aggregate() {
        let path = unique_db_path("aggregate");
        let store = TokenConsumptionStore::new(&path).unwrap();

        let bd = make_breakdown("anthropic", "claude-3-5-sonnet");
        store.insert(&bd, 2_000_000_000, 1, "claude").unwrap();
        store.insert(&bd, 3_000_000_000, 1, "claude").unwrap();

        let result = store
            .aggregate(&TokenConsumptionFilter::default(), "测试", false)
            .unwrap();
        assert_eq!(result.record_count, 2);
        assert_eq!(result.total_input_tokens, 300);
        assert_eq!(result.by_role.get("user"), Some(&200));

        cleanup_db(&path);
    }

    #[test]
    fn aggregate_totals_ignore_the_row_limit() {
        // `limit` bounds the rows a caller wants to read, not the rows an
        // aggregate sums: applying it to the scan reported the newest N rows
        // as if they were the whole window.
        let path = unique_db_path("aggregate_limit");
        let store = TokenConsumptionStore::new(&path).unwrap();
        let bd = make_breakdown("openai", "gpt-4o");
        for second in 2..5 {
            store
                .insert(&bd, second * 1_000_000_000, 1, "python")
                .unwrap();
        }

        let filter = TokenConsumptionFilter {
            limit: 1,
            ..Default::default()
        };
        let result = store.aggregate(&filter, "window", false).unwrap();

        assert_eq!(result.record_count, 3);
        assert_eq!(result.total_input_tokens, 450);
        assert_eq!(result.total_output_tokens, 240);
        assert_eq!(result.by_role.get("user"), Some(&300));
        assert!(result.records.is_empty());

        // Requesting the records back still honors the row limit, while the
        // totals keep covering the whole match.
        let with_rows = store.aggregate(&filter, "window", true).unwrap();
        assert_eq!(with_rows.record_count, 3);
        assert_eq!(with_rows.total_input_tokens, 450);
        assert_eq!(with_rows.records.len(), 1);
        cleanup_db(&path);
    }

    #[test]
    fn test_purge_before_clamps_cutoff_above_i64_max() {
        let path = unique_db_path("purge_before_overflow");
        let store = TokenConsumptionStore::new(&path).unwrap();
        let bd = make_breakdown("openai", "gpt-4o");
        store.insert(&bd, 1_000_000_000, 123, "python").unwrap();

        let deleted = store.purge_before(u64::MAX).unwrap();
        assert_eq!(deleted, 1, "u64::MAX cutoff must purge representable rows");
        assert!(
            store
                .query(&TokenConsumptionFilter::default())
                .unwrap()
                .is_empty()
        );
        cleanup_db(&path);
    }
}
