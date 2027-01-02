//! Token usage storage and querying
//!
//! Uses SQLite for persistent storage of token usage records.

use agentsight_sqlite_lifecycle::{
    CheckpointOutcome, ConnectionMode, ConnectionOptions, checkpoint_truncate, open_connection,
};
use anyhow::{Context, Result};
use chrono::{Datelike, Utc};
use rusqlite::{Connection, DatabaseName, params};
use serde::{Deserialize, Serialize};
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

use crate::analyzer::TokenRecord;

/// Time period for queries
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum TimePeriod {
    Today,
    Yesterday,
    Week,
    LastWeek,
    Month,
    LastMonth,
}

impl std::fmt::Display for TimePeriod {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            TimePeriod::Today => write!(f, "今天"),
            TimePeriod::Yesterday => write!(f, "昨天"),
            TimePeriod::Week => write!(f, "本周"),
            TimePeriod::LastWeek => write!(f, "上周"),
            TimePeriod::Month => write!(f, "本月"),
            TimePeriod::LastMonth => write!(f, "上月"),
        }
    }
}

impl TimePeriod {
    /// Get time range for this period (start_ns, end_ns)
    pub fn time_range(&self) -> (u64, u64) {
        let now = Utc::now();
        let now_naive = now.naive_utc();

        let (start, end) = match self {
            TimePeriod::Today => {
                let start = now_naive.date().and_hms_opt(0, 0, 0).unwrap();
                let end = now_naive.date().and_hms_opt(23, 59, 59).unwrap();
                (start, end)
            }
            TimePeriod::Yesterday => {
                let yesterday = now_naive.date() - chrono::Duration::days(1);
                let start = yesterday.and_hms_opt(0, 0, 0).unwrap();
                let end = yesterday.and_hms_opt(23, 59, 59).unwrap();
                (start, end)
            }
            TimePeriod::Week => {
                // Start from Monday of current week
                let weekday = now.weekday().num_days_from_monday();
                let monday = now_naive.date() - chrono::Duration::days(weekday as i64);
                let start = monday.and_hms_opt(0, 0, 0).unwrap();
                (start, now_naive)
            }
            TimePeriod::LastWeek => {
                let weekday = now.weekday().num_days_from_monday();
                let this_monday = now_naive.date() - chrono::Duration::days(weekday as i64);
                let last_monday = this_monday - chrono::Duration::weeks(1);
                let last_sunday = last_monday + chrono::Duration::days(6);
                let start = last_monday.and_hms_opt(0, 0, 0).unwrap();
                let end = last_sunday.and_hms_opt(23, 59, 59).unwrap();
                (start, end)
            }
            TimePeriod::Month => {
                let first_day = now_naive.date().with_day(1).unwrap();
                let start = first_day.and_hms_opt(0, 0, 0).unwrap();
                (start, now_naive)
            }
            TimePeriod::LastMonth => {
                let first_day_this_month = now_naive.date().with_day(1).unwrap();
                let last_day_last_month = first_day_this_month - chrono::Duration::days(1);
                let first_day_last_month = last_day_last_month.with_day(1).unwrap();
                let start = first_day_last_month.and_hms_opt(0, 0, 0).unwrap();
                let end = last_day_last_month.and_hms_opt(23, 59, 59).unwrap();
                (start, end)
            }
        };

        let start_ns = start.and_utc().timestamp_nanos_opt().unwrap_or(0) as u64;
        let end_ns = end.and_utc().timestamp_nanos_opt().unwrap_or(0) as u64;

        // Every fixed calendar end above is second-granularity (23:59:59),
        // including today's: they all cover a whole day or week, whose last
        // sub-second would otherwise be invisible to the inclusive <= query
        // bound. Extend the end to the final nanosecond of that second — one
        // nanosecond short of the next day, which belongs to the next period.
        // Today is a calendar day like yesterday, so leaving it out made a
        // record at 23:59:59.5 vanish from today's total while the same record
        // counts towards yesterday a day later.
        let end_ns = match self {
            TimePeriod::Today
            | TimePeriod::Yesterday
            | TimePeriod::LastWeek
            | TimePeriod::LastMonth => end_ns.saturating_add(999_999_999),
            _ => end_ns,
        };

        (start_ns, end_ns)
    }

    /// The paired period used for view switching: Today <-> Yesterday,
    /// Week <-> LastWeek, Month <-> LastMonth.
    ///
    /// For the three "last" periods the pair is the *current, unfinished*
    /// period, which is later in time — not an earlier window. Comparisons must
    /// therefore not treat it as a baseline (see `by_period_with_compare`).
    pub fn previous_period(&self) -> TimePeriod {
        match self {
            TimePeriod::Today => TimePeriod::Yesterday,
            TimePeriod::Yesterday => TimePeriod::Today, // No previous for yesterday
            TimePeriod::Week => TimePeriod::LastWeek,
            TimePeriod::LastWeek => TimePeriod::Week,
            TimePeriod::Month => TimePeriod::LastMonth,
            TimePeriod::LastMonth => TimePeriod::Month,
        }
    }
}

/// Token usage breakdown by agent/task
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TokenBreakdown {
    /// Agent/task name
    pub name: String,
    /// Total tokens
    pub total_tokens: u64,
    /// Input tokens
    pub input_tokens: u64,
    /// Output tokens
    pub output_tokens: u64,
    /// Number of requests
    pub request_count: u64,
    /// Percentage of total
    pub percentage: f64,
}

/// Token query result
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TokenQueryResult {
    /// Time period description
    pub period: String,
    /// Total input tokens
    pub input_tokens: u64,
    /// Total output tokens
    pub output_tokens: u64,
    /// Total tokens
    pub total_tokens: u64,
    /// Number of requests
    pub request_count: u64,
    /// Comparison with previous period (if requested)
    pub comparison: Option<TokenComparison>,
    /// Breakdown by agent (if requested)
    pub breakdown: Vec<TokenBreakdown>,
}

impl TokenQueryResult {
    /// Format total tokens with K/M suffix
    pub fn formatted_total(&self) -> String {
        format_tokens(self.total_tokens)
    }

    /// Format input tokens with K/M suffix
    pub fn formatted_input(&self) -> String {
        format_tokens(self.input_tokens)
    }

    /// Format output tokens with K/M suffix
    pub fn formatted_output(&self) -> String {
        format_tokens(self.output_tokens)
    }
}

/// Comparison with previous period
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TokenComparison {
    /// Previous period total tokens
    pub previous_total: u64,
    /// Change amount (can be negative)
    pub change: i64,
    /// Change percentage
    pub change_percent: f64,
    /// Trend direction
    pub trend: Trend,
}

impl TokenComparison {
    /// Format the change with sign
    pub fn formatted_change(&self) -> String {
        let sign = if self.change >= 0 { "+" } else { "" };
        let change_formatted = format_tokens(self.change.unsigned_abs());
        let percent = format!("{:.0}", self.change_percent.abs());

        if self.change >= 0 {
            format!("{sign}{change_formatted} (+{percent}%)")
        } else {
            format!("-{change_formatted} (-{percent}%)")
        }
    }
}

/// Trend direction
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum Trend {
    Up,
    Down,
    Flat,
}

/// Format token count with K/M suffix
pub fn format_tokens(count: u64) -> String {
    if count >= 1_000_000 {
        format!("{:.1}M", count as f64 / 1_000_000.0)
    } else if count >= 1_000 {
        format!("{:.1}K", count as f64 / 1_000.0)
    } else {
        format!("{count}")
    }
}

/// Format token count with commas
pub fn format_tokens_with_commas(count: u64) -> String {
    let s = count.to_string();
    let mut result = String::new();
    for (i, c) in s.chars().enumerate() {
        if i > 0 && (s.len() - i).is_multiple_of(3) {
            result.push(',');
        }
        result.push(c);
    }
    result
}

/// Token storage using SQLite
pub struct TokenStore {
    /// SQLite connection
    conn: Connection,
    /// Table name
    table_name: String,
    /// Whether the table exists on a read-only database opened for queries.
    table_available: bool,
}

/// Columns projected by every token reader. A `token_records` table that does
/// not provide all of them is a foreign or partially created table.
const REQUIRED_TOKEN_COLUMNS: [&str; 13] = [
    "id",
    "timestamp_ns",
    "pid",
    "comm",
    "agent",
    "model",
    "provider",
    "input_tokens",
    "output_tokens",
    "cache_creation_tokens",
    "cache_read_tokens",
    "request_id",
    "endpoint",
];

/// Returns whether `table_name` exists with the schema the readers project.
///
/// A same-named table with different columns (another tool's database, or a
/// partially created table) reports as unavailable so readers return empty
/// results instead of failing to prepare their fixed column list.
///
/// SQLite resolves unquoted identifiers ignoring ASCII case, so the readers'
/// queries work for `TOKEN_RECORDS` or `Input_Tokens`; the probe compares
/// names the same way. Columns come from the `PRAGMA` statement rather than
/// the `pragma_table_info` table-valued function, which a user table of that
/// name would shadow.
fn token_table_available(conn: &Connection, table_name: &str) -> Result<bool> {
    let exists = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_schema \
         WHERE type = 'table' AND name = ?1 COLLATE NOCASE)",
        [table_name],
        |row| row.get::<_, bool>(0),
    )?;
    if !exists {
        return Ok(false);
    }

    let mut columns = std::collections::HashSet::new();
    conn.pragma(Some(DatabaseName::Main), "table_info", table_name, |row| {
        columns.insert(row.get::<_, String>("name")?.to_ascii_lowercase());
        Ok(())
    })?;
    Ok(REQUIRED_TOKEN_COLUMNS
        .iter()
        .all(|column| columns.contains(*column)))
}

impl TokenStore {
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

    /// Create a new token store with default table name.
    ///
    /// # Errors
    ///
    /// Returns an error when the database cannot be opened or initialized.
    pub fn new(path: impl Into<PathBuf>) -> Result<Self> {
        Self::with_table(path, "token_records")
    }

    /// Create a new token store with custom table name.
    ///
    /// # Errors
    ///
    /// Returns an error when the database cannot be opened or initialized.
    pub fn with_table(path: impl Into<PathBuf>, table_name: &str) -> Result<Self> {
        let path = path.into();
        let conn = open_connection(&path, ConnectionOptions::default())
            .context("Failed to open SQLite database for token store")?;
        let table_name = table_name.to_string();

        let create_table_sql = format!(
            "CREATE TABLE IF NOT EXISTS {table_name} (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_ns INTEGER NOT NULL,
                pid INTEGER NOT NULL,
                comm TEXT NOT NULL,
                agent TEXT,
                model TEXT,
                provider TEXT NOT NULL,
                input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL,
                cache_creation_tokens INTEGER,
                cache_read_tokens INTEGER,
                request_id TEXT,
                endpoint TEXT
            )"
        );
        conn.execute(&create_table_sql, [])
            .context("Failed to create token table")?;

        conn.execute(
            &format!(
                "CREATE INDEX IF NOT EXISTS idx_{table_name}_timestamp ON {table_name}(timestamp_ns)"
            ),
            [],
        )
        .context("Failed to create timestamp index")?;

        conn.execute(
            &format!("CREATE INDEX IF NOT EXISTS idx_{table_name}_agent ON {table_name}(agent)"),
            [],
        )
        .context("Failed to create agent index")?;

        Ok(TokenStore {
            conn,
            table_name,
            table_available: true,
        })
    }

    /// Opens an existing token table without creating or modifying the database.
    pub fn open_read_only_existing(path: impl Into<PathBuf>, table_name: &str) -> Result<Self> {
        let path = path.into();
        let conn = open_connection(
            &path,
            ConnectionOptions {
                mode: ConnectionMode::ReadOnlyExisting,
                enable_wal: false,
                ..ConnectionOptions::default()
            },
        )?;
        let table_available = token_table_available(&conn, table_name)?;
        Ok(Self {
            conn,
            table_name: table_name.to_string(),
            table_available,
        })
    }

    /// Get default storage path
    pub fn default_path() -> PathBuf {
        crate::config::default_base_path().join("tokens.db")
    }

    /// Insert a token record (unified interface, matches AuditStore)
    pub fn insert(&self, record: &TokenRecord) -> anyhow::Result<i64> {
        let timestamp_ns = record.timestamp_ns;

        let sql = format!(
            "INSERT INTO {} (
                timestamp_ns, pid, comm, agent, model, provider,
                input_tokens, output_tokens, cache_creation_tokens,
                cache_read_tokens, request_id, endpoint
            ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
            self.table_name
        );
        self.conn
            .prepare_cached(&sql)?
            .execute(params![
                timestamp_ns as i64,
                record.pid as i64,
                record.comm,
                record.agent,
                record.model,
                record.provider,
                record.input_tokens as i64,
                record.output_tokens as i64,
                record.cache_creation_tokens.map(|v| v as i64),
                record.cache_read_tokens.map(|v| v as i64),
                record.request_id,
                record.endpoint,
            ])
            .map_err(|e| anyhow::anyhow!("Failed to insert token record: {e}"))?;

        Ok(self.conn.last_insert_rowid())
    }

    /// Add a token record (legacy method, kept for backward compatibility)
    pub fn add(&mut self, record: TokenRecord) -> Result<i64, rusqlite::Error> {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos() as u64)
            .unwrap_or(0);

        let sql = format!(
            "INSERT INTO {} (
                timestamp_ns, pid, comm, agent, model, provider,
                input_tokens, output_tokens, cache_creation_tokens,
                cache_read_tokens, request_id, endpoint
            ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
            self.table_name
        );
        self.conn.execute(
            &sql,
            params![
                now as i64,
                record.pid as i64,
                record.comm,
                record.agent,
                record.model,
                record.provider,
                record.input_tokens as i64,
                record.output_tokens as i64,
                record.cache_creation_tokens.map(|v| v as i64),
                record.cache_read_tokens.map(|v| v as i64),
                record.request_id,
                record.endpoint,
            ],
        )?;

        Ok(self.conn.last_insert_rowid())
    }

    /// Get all records (for compatibility, but not recommended for large datasets)
    pub fn all(&self) -> Vec<TokenRecord> {
        if !self.table_available {
            return Vec::new();
        }
        let sql = format!(
            "SELECT id, timestamp_ns, pid, comm, agent, model, provider,
                    input_tokens, output_tokens, cache_creation_tokens,
                    cache_read_tokens, request_id, endpoint
             FROM {} ORDER BY timestamp_ns DESC",
            self.table_name
        );
        // The probe above proves the schema only for a stable file; a database
        // that changes under a read-only handle (or a corrupt schema) still
        // yields an empty result instead of aborting the process.
        let Ok(mut stmt) = self.conn.prepare(&sql) else {
            return Vec::new();
        };

        let Ok(rows) = stmt.query_map([], |row| {
            Ok(TokenRecord {
                id: row.get(0)?,
                timestamp_ns: row.get::<_, i64>(1)? as u64,
                pid: row.get::<_, i64>(2)? as u32,
                comm: row.get(3)?,
                agent: row.get(4)?,
                model: row.get(5)?,
                provider: row.get(6)?,
                input_tokens: row.get::<_, i64>(7)? as u64,
                output_tokens: row.get::<_, i64>(8)? as u64,
                cache_creation_tokens: row.get::<_, Option<i64>>(9)?.map(|v| v as u64),
                cache_read_tokens: row.get::<_, Option<i64>>(10)?.map(|v| v as u64),
                request_id: row.get(11)?,
                endpoint: row.get(12)?,
                tool_calls: Vec::new(),
                reasoning_content: None,
            })
        }) else {
            return Vec::new();
        };
        rows.filter_map(|r| r.ok()).collect()
    }

    /// Get records in time range
    pub fn by_time_range(&self, start_ns: u64, end_ns: u64) -> Vec<TokenRecord> {
        self.by_time_range_owned(start_ns, end_ns)
    }

    /// Get owned records in time range
    pub fn by_time_range_owned(&self, start_ns: u64, end_ns: u64) -> Vec<TokenRecord> {
        if !self.table_available {
            return Vec::new();
        }
        let sql = format!(
            "SELECT id, timestamp_ns, pid, comm, agent, model, provider,
                    input_tokens, output_tokens, cache_creation_tokens,
                    cache_read_tokens, request_id, endpoint
             FROM {} 
             WHERE timestamp_ns >= ?1 AND timestamp_ns <= ?2
             ORDER BY timestamp_ns DESC",
            self.table_name
        );
        // See `all`: an unrepairable read returns empty rather than aborting.
        let Ok(mut stmt) = self.conn.prepare(&sql) else {
            return Vec::new();
        };

        let Ok(rows) = stmt.query_map(params![start_ns as i64, end_ns as i64], |row| {
            Ok(TokenRecord {
                id: row.get(0)?,
                timestamp_ns: row.get::<_, i64>(1)? as u64,
                pid: row.get::<_, i64>(2)? as u32,
                comm: row.get(3)?,
                agent: row.get(4)?,
                model: row.get(5)?,
                provider: row.get(6)?,
                input_tokens: row.get::<_, i64>(7)? as u64,
                output_tokens: row.get::<_, i64>(8)? as u64,
                cache_creation_tokens: row.get::<_, Option<i64>>(9)?.map(|v| v as u64),
                cache_read_tokens: row.get::<_, Option<i64>>(10)?.map(|v| v as u64),
                request_id: row.get(11)?,
                endpoint: row.get(12)?,
                tool_calls: Vec::new(),
                reasoning_content: None,
            })
        }) else {
            return Vec::new();
        };
        rows.filter_map(|r| r.ok()).collect()
    }

    /// Get records for last N hours
    pub fn by_last_hours(&self, hours: u64) -> Vec<TokenRecord> {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos() as u64)
            .unwrap_or(0);

        // Saturate so an absurd --hours degrades to "everything" (a zero
        // start) instead of overflowing: the nanosecond product leaves u64
        // above ~5.12 million hours, and a debug build aborts on the multiply.
        let hours_ns = hours.saturating_mul(3_600_000_000_000);
        let start_ns = now.saturating_sub(hours_ns);

        self.by_time_range_owned(start_ns, now)
    }

    /// Clear all records
    pub fn clear(&mut self) -> Result<(), rusqlite::Error> {
        self.conn
            .execute(&format!("DELETE FROM {}", self.table_name), [])?;
        Ok(())
    }

    /// Get record count
    pub fn count(&self) -> u64 {
        if !self.table_available {
            return 0;
        }
        self.conn
            .query_row(
                &format!("SELECT COUNT(*) FROM {}", self.table_name),
                [],
                |row| row.get::<_, i64>(0),
            )
            .unwrap_or(0) as u64
    }

    /// Purge records older than the given timestamp.
    ///
    /// Cutoffs above `i64::MAX` are clamped to `i64::MAX`, deleting all
    /// representable rows (`timestamp_ns < i64::MAX`) rather than treating
    /// `u64::MAX` as a no-op. Returns the number of deleted rows.
    pub fn purge_before(&self, cutoff_ns: u64) -> anyhow::Result<u64> {
        let sql = format!("DELETE FROM {} WHERE timestamp_ns < ?1", self.table_name);
        let deleted = self
            .conn
            .execute(&sql, params![super::clamp_cutoff_ns(cutoff_ns)])
            .map_err(|e| anyhow::anyhow!("Failed to purge token records: {e}"))?;
        Ok(deleted as u64)
    }

    /// Delete the oldest N records by timestamp.
    ///
    /// Used for size-based pruning when the database file exceeds its
    /// configured maximum.
    pub fn delete_oldest_batch(&self, limit: usize) -> anyhow::Result<usize> {
        let sql = format!(
            "DELETE FROM {} WHERE id IN (
                SELECT id FROM {} ORDER BY timestamp_ns ASC LIMIT ?1
            )",
            self.table_name, self.table_name
        );
        // Propagate the rusqlite error unwrapped (like the sibling stores) so a
        // transient SQLITE_BUSY/SQLITE_LOCKED stays downcastable and the startup
        // purge's lock-retry classifier can recognize it; wrapping it in a
        // formatted `anyhow!` here would erase the cause and make the retry a no-op.
        let deleted = self.conn.execute(&sql, params![limit as i64])?;
        Ok(deleted)
    }

    /// Execute WAL checkpoint to flush WAL data back to the main database file.
    pub fn checkpoint(&self) -> anyhow::Result<()> {
        match checkpoint_truncate(&self.conn)? {
            CheckpointOutcome::Completed => Ok(()),
            CheckpointOutcome::Busy => anyhow::bail!("WAL checkpoint remained busy"),
        }
    }
}

/// Token query interface
pub struct TokenQuery<'a> {
    store: &'a TokenStore,
}

impl<'a> TokenQuery<'a> {
    /// Create a new query
    pub fn new(store: &'a TokenStore) -> Self {
        TokenQuery { store }
    }

    /// Query by time period
    pub fn by_period(&self, period: TimePeriod) -> TokenQueryResult {
        let (start_ns, end_ns) = period.time_range();
        let records = self.store.by_time_range(start_ns, end_ns);
        self.build_result(records, period.to_string())
    }

    /// Query last N hours
    pub fn by_hours(&self, hours: u64) -> TokenQueryResult {
        let records = self.store.by_last_hours(hours);
        self.build_result(records, format!("最近 {hours} 小时"))
    }

    /// Query with comparison
    pub fn by_period_with_compare(&self, period: TimePeriod) -> TokenQueryResult {
        let mut result = self.by_period(period);

        // Only compare against a window that starts before this one.
        // `previous_period()` is the view-switching pair-mate, so for
        // yesterday / last_week / last_month it hands back the current,
        // unfinished period; reporting that as "the previous period" compares a
        // complete period against a partial one.
        let prev_period = period.previous_period();
        if prev_period.time_range().0 >= period.time_range().0 {
            return result;
        }

        let prev_result = self.by_period(prev_period);

        let change = result.total_tokens as i64 - prev_result.total_tokens as i64;
        let change_percent = if prev_result.total_tokens > 0 {
            (change as f64 / prev_result.total_tokens as f64) * 100.0
        } else if result.total_tokens > 0 {
            100.0 // From 0 to non-zero is 100% increase
        } else {
            0.0
        };

        result.comparison = Some(TokenComparison {
            previous_total: prev_result.total_tokens,
            change,
            change_percent,
            trend: if change > 0 {
                Trend::Up
            } else if change < 0 {
                Trend::Down
            } else {
                Trend::Flat
            },
        });

        result
    }

    /// Query with breakdown by agent
    pub fn by_period_with_breakdown(&self, period: TimePeriod) -> TokenQueryResult {
        let mut result = self.by_period(period);
        result.breakdown = self.compute_breakdown(period);
        result
    }

    /// Query with comparison and breakdown
    pub fn full_query(&self, period: TimePeriod) -> TokenQueryResult {
        let mut result = self.by_period_with_compare(period);
        result.breakdown = self.compute_breakdown(period);
        result
    }

    /// Query hours with comparison
    pub fn by_hours_with_compare(&self, hours: u64) -> TokenQueryResult {
        // Read the clock once and cut both windows from the same instant:
        // separate `SystemTime::now()` readings for the current and previous
        // windows could let a record written between them count in both.
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos() as u64)
            .unwrap_or(0);
        let hours_ns = hours.saturating_mul(3_600_000_000_000);
        let start_ns = now.saturating_sub(hours_ns.saturating_mul(2));
        let mid_ns = now.saturating_sub(hours_ns);

        let mut result = self.build_result(
            self.store.by_time_range(mid_ns, now),
            format!("最近 {hours} 小时"),
        );

        // Previous window: the earlier half, [start_ns, mid_ns)
        let prev_records: Vec<_> = self
            .store
            .by_time_range(start_ns, mid_ns)
            .into_iter()
            .filter(|r| r.timestamp_ns < mid_ns)
            .collect();

        let prev_total: u64 = prev_records.iter().map(|r| r.total_tokens()).sum();

        let change = result.total_tokens as i64 - prev_total as i64;
        let change_percent = if prev_total > 0 {
            (change as f64 / prev_total as f64) * 100.0
        } else if result.total_tokens > 0 {
            100.0 // From 0 to non-zero is 100% increase
        } else {
            0.0
        };

        result.comparison = Some(TokenComparison {
            previous_total: prev_total,
            change,
            change_percent,
            trend: if change > 0 {
                Trend::Up
            } else if change < 0 {
                Trend::Down
            } else {
                Trend::Flat
            },
        });

        result
    }

    /// Build result from records
    fn build_result(&self, records: Vec<TokenRecord>, period: String) -> TokenQueryResult {
        let input_tokens: u64 = records.iter().map(|r| r.billed_input_tokens()).sum();
        let output_tokens: u64 = records.iter().map(|r| r.output_tokens).sum();
        let total_tokens = input_tokens + output_tokens;
        let request_count = records.len() as u64;

        TokenQueryResult {
            period,
            input_tokens,
            output_tokens,
            total_tokens,
            request_count,
            comparison: None,
            breakdown: Vec::new(),
        }
    }

    /// Compute breakdown by agent
    fn compute_breakdown(&self, period: TimePeriod) -> Vec<TokenBreakdown> {
        let (start_ns, end_ns) = period.time_range();
        let records = self.store.by_time_range(start_ns, end_ns);

        let total_tokens: u64 = records.iter().map(|r| r.total_tokens()).sum();

        // Group by agent name (or comm if no agent), case-insensitively like
        // every other agent-attributed view (the genai store's COLLATE NOCASE
        // filters, `list_agent_names`, the lowercased latency grouping key):
        // "Agent-A" and "agent-a" are one agent. The lowercase spelling keys
        // the map; the first original spelling seen labels the group.
        let mut agent_totals: std::collections::HashMap<String, (String, u64, u64, u64, u64)> =
            std::collections::HashMap::new();

        for record in records {
            let name = record.agent.as_ref().unwrap_or(&record.comm).clone();
            let key = name.to_lowercase();

            let entry = agent_totals.entry(key).or_insert((name, 0, 0, 0, 0));
            entry.1 += record.total_tokens();
            entry.2 += record.billed_input_tokens();
            entry.3 += record.output_tokens;
            entry.4 += 1;
        }

        // Convert to breakdown
        let mut breakdown: Vec<TokenBreakdown> = agent_totals
            .into_iter()
            .map(|(_, (name, total, input, output, count))| {
                let percentage = if total_tokens > 0 {
                    (total as f64 / total_tokens as f64) * 100.0
                } else {
                    0.0
                };

                TokenBreakdown {
                    name,
                    total_tokens: total,
                    input_tokens: input,
                    output_tokens: output,
                    request_count: count,
                    percentage,
                }
            })
            .collect();

        // Sort by total tokens descending. The rows come from a HashMap, whose
        // iteration order is randomized per process, so ties are broken by
        // name instead of following the map order.
        breakdown.sort_by(|a, b| {
            b.total_tokens
                .cmp(&a.total_tokens)
                .then_with(|| a.name.cmp(&b.name))
        });
        breakdown
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_time_period_range() {
        let (start, end) = TimePeriod::Today.time_range();
        assert!(start < end);
        assert!(end > 0);
    }

    #[test]
    fn test_format_tokens() {
        assert_eq!(format_tokens(500), "500");
        assert_eq!(format_tokens(1500), "1.5K");
        assert_eq!(format_tokens(1_500_000), "1.5M");
    }

    #[test]
    fn test_format_tokens_with_commas() {
        assert_eq!(format_tokens_with_commas(1000), "1,000");
        assert_eq!(format_tokens_with_commas(125000), "125,000");
    }

    #[test]
    fn test_token_store() {
        let path = unique_db_path("store");
        let mut store = TokenStore::new(&path).unwrap();

        let record = TokenRecord::new(1234, "python".to_string(), "openai".to_string(), 100, 50);
        let id = store.add(record).unwrap();
        assert!(id > 0);

        let records = store.all();
        assert!(!records.is_empty());

        cleanup_db(&path);
    }

    #[test]
    fn read_only_store_treats_a_mismatched_token_table_as_empty() {
        // A foreign database (or a partially created table) can contain a
        // `token_records` table with different columns; the read-only CLI path
        // must report empty results instead of aborting on a failed prepare.
        let path = unique_db_path("mismatched_table");
        {
            let conn = Connection::open(&path).unwrap();
            conn.execute("CREATE TABLE token_records (x INTEGER)", [])
                .unwrap();
        }

        let store = TokenStore::open_read_only_existing(&path, "token_records").unwrap();

        assert!(store.by_time_range(0, 1_000_000).is_empty());
        assert!(store.all().is_empty());
        cleanup_db(&path);
    }

    /// Creates the reader's table with the given identifier spelling, leaving
    /// out `omitted` columns, and stores one request with 10 + 5 tokens.
    fn create_foreign_token_table(
        path: &std::path::Path,
        table: &str,
        input_column: &str,
        omitted: &[&str],
    ) {
        let columns = [
            ("id", "INTEGER PRIMARY KEY"),
            ("timestamp_ns", "INTEGER NOT NULL"),
            ("pid", "INTEGER NOT NULL"),
            ("comm", "TEXT NOT NULL"),
            ("agent", "TEXT"),
            ("model", "TEXT"),
            ("provider", "TEXT NOT NULL"),
            (input_column, "INTEGER NOT NULL"),
            ("output_tokens", "INTEGER NOT NULL"),
            ("cache_creation_tokens", "INTEGER"),
            ("cache_read_tokens", "INTEGER"),
            ("request_id", "TEXT"),
            ("endpoint", "TEXT"),
        ];
        let kept: Vec<_> = columns
            .iter()
            .filter(|(name, _)| !omitted.contains(name))
            .collect();
        let definitions: Vec<_> = kept.iter().map(|(n, t)| format!("{n} {t}")).collect();
        let values: Vec<_> = kept
            .iter()
            .map(|(name, _)| match *name {
                "id" | "pid" => "1",
                "timestamp_ns" => "100",
                "comm" => "'fixture'",
                "provider" => "'openai'",
                "output_tokens" => "5",
                n if n.eq_ignore_ascii_case("input_tokens") => "10",
                _ => "NULL",
            })
            .collect();
        let conn = Connection::open(path).unwrap();
        conn.execute(
            &format!("CREATE TABLE {table} ({})", definitions.join(", ")),
            [],
        )
        .unwrap();
        conn.execute(
            &format!("INSERT INTO {table} VALUES ({})", values.join(", ")),
            [],
        )
        .unwrap();
    }

    #[test]
    fn read_only_store_matches_identifiers_ignoring_ascii_case() {
        for (label, table, input_column) in [
            ("case_lower", "token_records", "input_tokens"),
            ("case_table", "TOKEN_RECORDS", "input_tokens"),
            ("case_column", "token_records", "Input_Tokens"),
        ] {
            let path = unique_db_path(label);
            create_foreign_token_table(&path, table, input_column, &[]);

            let store = TokenStore::open_read_only_existing(&path, "token_records").unwrap();
            let records = store.by_time_range(0, 1_000);

            assert_eq!(records.len(), 1, "{table}.{input_column}");
            assert_eq!(records[0].input_tokens + records[0].output_tokens, 15);
            assert_eq!(store.all().len(), 1);
            assert_eq!(store.count(), 1);
            cleanup_db(&path);
        }
    }

    #[test]
    fn read_only_store_ignores_a_table_named_pragma_table_info() {
        let path = unique_db_path("pragma_shadow");
        create_foreign_token_table(&path, "token_records", "input_tokens", &[]);
        Connection::open(&path)
            .unwrap()
            .execute("CREATE TABLE pragma_table_info (name TEXT)", [])
            .unwrap();

        let store = TokenStore::open_read_only_existing(&path, "token_records").unwrap();

        assert_eq!(store.by_time_range(0, 1_000).len(), 1);
        assert_eq!(store.count(), 1);
        cleanup_db(&path);
    }

    #[test]
    fn read_only_store_reports_no_rows_for_a_missing_or_partial_table() {
        let partial = unique_db_path("partial_table");
        create_foreign_token_table(&partial, "TOKEN_RECORDS", "input_tokens", &["endpoint"]);
        let missing = unique_db_path("missing_table");
        create_foreign_token_table(&missing, "other_records", "input_tokens", &[]);

        for path in [&partial, &missing] {
            let store = TokenStore::open_read_only_existing(path, "token_records").unwrap();
            assert!(store.by_time_range(0, 1_000).is_empty());
            assert!(store.all().is_empty());
            assert_eq!(store.count(), 0);
            cleanup_db(path);
        }
    }

    #[test]
    fn test_token_query() {
        let path = unique_db_path("query");
        let mut store = TokenStore::new(&path).unwrap();

        // Add some records
        store
            .add(TokenRecord::new(
                1234,
                "python".to_string(),
                "openai".to_string(),
                100,
                50,
            ))
            .unwrap();
        store
            .add(TokenRecord::new(
                1234,
                "python".to_string(),
                "anthropic".to_string(),
                200,
                100,
            ))
            .unwrap();

        let query = TokenQuery::new(&store);
        let result = query.by_period(TimePeriod::Today);

        assert!(result.total_tokens > 0);

        cleanup_db(&path);
    }

    fn unique_db_path(label: &str) -> PathBuf {
        std::env::temp_dir().join(format!(
            "agentsight_token_{label}_{}_{}.db",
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

    fn make_record(timestamp_ns: u64, agent: Option<&str>, input: u64, output: u64) -> TokenRecord {
        TokenRecord {
            id: 0,
            timestamp_ns,
            pid: 1234,
            comm: "python".to_string(),
            agent: agent.map(str::to_string),
            model: Some("gpt-4".to_string()),
            provider: "openai".to_string(),
            input_tokens: input,
            output_tokens: output,
            cache_creation_tokens: Some(7),
            cache_read_tokens: Some(3),
            request_id: Some("req-1".to_string()),
            endpoint: Some("/v1/chat/completions".to_string()),
            tool_calls: Vec::new(),
            reasoning_content: None,
        }
    }

    #[test]
    fn test_time_period_display_and_previous_period() {
        assert_eq!(TimePeriod::Today.to_string(), "今天");
        assert_eq!(TimePeriod::Yesterday.to_string(), "昨天");
        assert_eq!(TimePeriod::Week.to_string(), "本周");
        assert_eq!(TimePeriod::LastWeek.to_string(), "上周");
        assert_eq!(TimePeriod::Month.to_string(), "本月");
        assert_eq!(TimePeriod::LastMonth.to_string(), "上月");

        assert_eq!(TimePeriod::Today.previous_period(), TimePeriod::Yesterday);
        assert_eq!(TimePeriod::Week.previous_period(), TimePeriod::LastWeek);
        assert_eq!(TimePeriod::Month.previous_period(), TimePeriod::LastMonth);
    }

    #[test]
    fn test_token_query_result_formatters() {
        let result = TokenQueryResult {
            period: "test".to_string(),
            input_tokens: 1_500,
            output_tokens: 2_000_000,
            total_tokens: 2_001_500,
            request_count: 1,
            comparison: None,
            breakdown: Vec::new(),
        };

        assert_eq!(result.formatted_input(), "1.5K");
        assert_eq!(result.formatted_output(), "2.0M");
        assert_eq!(result.formatted_total(), "2.0M");
    }

    #[test]
    fn test_token_comparison_formatted_change() {
        let up = TokenComparison {
            previous_total: 100,
            change: 50,
            change_percent: 50.0,
            trend: Trend::Up,
        };
        assert_eq!(up.formatted_change(), "+50 (+50%)");

        let down = TokenComparison {
            previous_total: 200,
            change: -75,
            change_percent: -37.5,
            trend: Trend::Down,
        };
        assert_eq!(down.formatted_change(), "-75 (-38%)");
    }

    #[test]
    fn test_insert_count_all_and_clear() {
        let path = unique_db_path("insert_count_clear");
        let mut store = TokenStore::new(&path).unwrap();
        let id = store
            .insert(&make_record(1_000, Some("Agent-A"), 10, 5))
            .unwrap();
        assert!(id > 0);
        assert_eq!(store.count(), 1);

        let rows = store.all();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].agent.as_deref(), Some("Agent-A"));
        assert_eq!(rows[0].cache_creation_tokens, Some(7));
        assert_eq!(rows[0].cache_read_tokens, Some(3));

        store.clear().unwrap();
        assert_eq!(store.count(), 0);
        cleanup_db(&path);
    }

    #[test]
    fn test_custom_table_isolated_from_default_table() {
        let path = unique_db_path("custom_table");
        let custom = TokenStore::with_table(&path, "custom_tokens").unwrap();
        custom
            .insert(&make_record(1_000, Some("Agent-A"), 10, 5))
            .unwrap();
        assert_eq!(custom.count(), 1);

        let default_store = TokenStore::new(&path).unwrap();
        assert_eq!(default_store.count(), 0);
        cleanup_db(&path);
    }

    #[test]
    fn test_by_time_range_owned_filters_and_orders_desc() {
        let path = unique_db_path("time_range");
        let store = TokenStore::new(&path).unwrap();
        store
            .insert(&make_record(1_000, Some("old"), 1, 1))
            .unwrap();
        store
            .insert(&make_record(2_000, Some("mid"), 2, 2))
            .unwrap();
        store
            .insert(&make_record(3_000, Some("new"), 3, 3))
            .unwrap();

        let rows = store.by_time_range_owned(1_500, 3_000);
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].agent.as_deref(), Some("new"));
        assert_eq!(rows[1].agent.as_deref(), Some("mid"));
        cleanup_db(&path);
    }

    #[test]
    fn test_by_last_hours_returns_recent_rows() {
        let path = unique_db_path("last_hours");
        let store = TokenStore::new(&path).unwrap();
        let now_ns = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos() as u64;
        store
            .insert(&make_record(
                now_ns.saturating_sub(1_000),
                Some("recent"),
                1,
                2,
            ))
            .unwrap();
        store
            .insert(&make_record(
                now_ns.saturating_sub(3 * 3600 * 1_000_000_000),
                Some("old"),
                10,
                20,
            ))
            .unwrap();

        let rows = store.by_last_hours(1);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].agent.as_deref(), Some("recent"));
        cleanup_db(&path);
    }

    #[test]
    fn test_by_last_hours_saturates_for_absurd_hours() {
        let path = unique_db_path("absurd_hours");
        let store = TokenStore::new(&path).unwrap();
        let now_ns = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos() as u64;
        store
            .insert(&make_record(
                now_ns.saturating_sub(1_000),
                Some("recent"),
                1,
                2,
            ))
            .unwrap();

        // 5_124_096 hours is the first value whose nanosecond product leaves
        // u64; a window wider than the recorded history must saturate to
        // "everything" and keep the recent row instead of overflowing.
        let rows = store.by_last_hours(5_124_096);
        assert_eq!(rows.len(), 1, "an absurd --hours must not lose recent rows");
        assert_eq!(rows[0].agent.as_deref(), Some("recent"));

        let rows = store.by_last_hours(u64::MAX);
        assert_eq!(rows.len(), 1, "u64::MAX hours must not overflow");
        cleanup_db(&path);
    }

    #[test]
    fn test_purge_before_deletes_old_records() {
        let path = unique_db_path("purge_before");
        let store = TokenStore::new(&path).unwrap();
        store
            .insert(&make_record(1_000, Some("old"), 1, 1))
            .unwrap();
        store
            .insert(&make_record(5_000, Some("new"), 2, 2))
            .unwrap();

        let deleted = store.purge_before(3_000).unwrap();
        assert_eq!(deleted, 1);
        assert_eq!(store.count(), 1);
        assert_eq!(store.all()[0].agent.as_deref(), Some("new"));
        cleanup_db(&path);
    }

    #[test]
    fn test_purge_before_clamps_cutoff_above_i64_max() {
        let path = unique_db_path("purge_before_overflow");
        let store = TokenStore::new(&path).unwrap();
        store
            .insert(&make_record(1_000, Some("agent"), 1, 1))
            .unwrap();

        let deleted = store.purge_before(u64::MAX).unwrap();
        assert_eq!(deleted, 1, "u64::MAX cutoff must purge representable rows");
        assert_eq!(store.count(), 0);
        cleanup_db(&path);
    }

    #[test]
    fn test_checkpoint_succeeds() {
        let path = unique_db_path("checkpoint");
        let store = TokenStore::new(&path).unwrap();
        store
            .insert(&make_record(1_000, Some("Agent-A"), 1, 1))
            .unwrap();
        store.checkpoint().unwrap();
        cleanup_db(&path);
    }

    #[test]
    fn test_query_by_hours_and_compare() {
        let path = unique_db_path("hours_compare");
        let store = TokenStore::new(&path).unwrap();
        let now_ns = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos() as u64;
        let hour_ns = 3600 * 1_000_000_000;
        store
            .insert(&make_record(
                now_ns - 30 * 60 * 1_000_000_000,
                Some("current"),
                100,
                50,
            ))
            .unwrap();
        store
            .insert(&make_record(
                now_ns - hour_ns - 30 * 60 * 1_000_000_000,
                Some("previous"),
                20,
                10,
            ))
            .unwrap();

        let query = TokenQuery::new(&store);
        let result = query.by_hours_with_compare(1);
        // make_record reports provider "openai", whose cached tokens already sit
        // inside input_tokens, so only input + output count.
        assert_eq!(result.total_tokens, 150);
        let comparison = result.comparison.expect("comparison should be populated");
        assert_eq!(comparison.previous_total, 30);
        assert_eq!(comparison.change, 120);
        assert_eq!(comparison.trend, Trend::Up);
        cleanup_db(&path);
    }

    #[test]
    fn test_query_by_period_with_compare_and_breakdown() {
        let path = unique_db_path("period_breakdown");
        let store = TokenStore::new(&path).unwrap();
        let (today_start, _) = TimePeriod::Today.time_range();
        let (yesterday_start, _) = TimePeriod::Yesterday.time_range();

        store
            .insert(&make_record(today_start + 1_000, Some("Agent-A"), 100, 50))
            .unwrap();
        store
            .insert(&make_record(today_start + 2_000, Some("Agent-A"), 30, 20))
            .unwrap();
        store
            .insert(&make_record(today_start + 3_000, Some("Agent-B"), 10, 10))
            .unwrap();
        store
            .insert(&make_record(
                yesterday_start + 1_000,
                Some("Agent-C"),
                20,
                10,
            ))
            .unwrap();

        let query = TokenQuery::new(&store);
        let compared = query.by_period_with_compare(TimePeriod::Today);
        // provider "openai": cached tokens are already part of input_tokens, so
        // today is (100+50) + (30+20) + (10+10) and yesterday is 20+10.
        assert_eq!(compared.total_tokens, 220);
        let comparison = compared.comparison.expect("comparison should exist");
        assert_eq!(comparison.previous_total, 30);
        assert_eq!(comparison.change, 190);
        assert_eq!(comparison.trend, Trend::Up);

        let with_breakdown = query.by_period_with_breakdown(TimePeriod::Today);
        assert_eq!(with_breakdown.breakdown.len(), 2);
        assert_eq!(with_breakdown.breakdown[0].name, "Agent-A");
        assert_eq!(with_breakdown.breakdown[0].total_tokens, 200);
        assert_eq!(with_breakdown.breakdown[0].request_count, 2);
        assert!((with_breakdown.breakdown[0].percentage - 90.9).abs() < 0.1);

        let full = query.full_query(TimePeriod::Today);
        assert!(full.comparison.is_some());
        assert_eq!(full.breakdown.len(), 2);
        cleanup_db(&path);
    }

    #[test]
    fn test_breakdown_falls_back_to_comm_when_agent_missing() {
        let path = unique_db_path("breakdown_comm");
        let store = TokenStore::new(&path).unwrap();
        let (today_start, _) = TimePeriod::Today.time_range();
        store
            .insert(&make_record(today_start + 1_000, None, 10, 5))
            .unwrap();

        let query = TokenQuery::new(&store);
        let result = query.by_period_with_breakdown(TimePeriod::Today);
        assert_eq!(result.breakdown.len(), 1);
        assert_eq!(result.breakdown[0].name, "python");
        cleanup_db(&path);
    }

    #[test]
    fn test_period_end_covers_the_final_second() {
        // The fixed ends were second-granularity (23:59:59) while records are
        // stamped in nanoseconds, so 23:59:59.5 fell outside the inclusive
        // query bound and silently vanished from the period totals.
        let ns: u64 = 1_000_000_000;
        let (start, end) = TimePeriod::Today.time_range();
        assert_eq!(end - start, 86_400 * ns - 1);

        let (start, end) = TimePeriod::Yesterday.time_range();
        assert_eq!(end - start, 86_400 * ns - 1);

        let (start, end) = TimePeriod::LastWeek.time_range();
        assert_eq!(end - start, 7 * 86_400 * ns - 1);

        let (start, end) = TimePeriod::LastMonth.time_range();
        let now = Utc::now().naive_utc();
        let first_this_month = now.date().with_day(1).unwrap();
        let last_last_month = first_this_month - chrono::Duration::days(1);
        let first_last_month = last_last_month.with_day(1).unwrap();
        let days = (last_last_month - first_last_month).num_days() + 1;
        assert_eq!(end - start, days as u64 * 86_400 * ns - 1);
    }

    #[test]
    fn test_yesterday_includes_record_in_final_second() {
        let path = unique_db_path("yesterday_final_second");
        let store = TokenStore::new(&path).unwrap();
        let (yesterday_start, _) = TimePeriod::Yesterday.time_range();
        // 23:59:59.5 yesterday — inside the calendar day, sub-second.
        let late = yesterday_start + 86_399 * 1_000_000_000 + 500_000_000;
        store
            .insert(&make_record(late, Some("Agent-Late"), 40, 20))
            .unwrap();

        let result = TokenQuery::new(&store).by_period(TimePeriod::Yesterday);
        assert_eq!(result.total_tokens, 60);
        cleanup_db(&path);
    }

    #[test]
    fn test_breakdown_merges_case_variant_agents() {
        // The genai store merges agent-name case variants everywhere (COLLATE
        // NOCASE filters, list_agent_names, the lowercased latency grouping
        // key); the token breakdown is the one agent-attributed view still
        // grouping on the raw spelling, so "Agent-A" and "agent-a" showed as
        // two rows and split the same agent's tokens across both.
        let path = unique_db_path("breakdown_case_variants");
        let store = TokenStore::new(&path).unwrap();
        let (start, _) = TimePeriod::Today.time_range();
        for (i, agent) in ["Agent-A", "agent-a"].iter().enumerate() {
            let ts = start + (i as u64) * 1_000_000_000;
            store.insert(&make_record(ts, Some(agent), 40, 20)).unwrap();
        }

        let result = TokenQuery::new(&store).by_period_with_breakdown(TimePeriod::Today);
        assert_eq!(
            result.breakdown.len(),
            1,
            "case variants must merge into one breakdown row, got {:?}",
            result
                .breakdown
                .iter()
                .map(|b| b.name.as_str())
                .collect::<Vec<_>>()
        );
        assert_eq!(result.breakdown[0].total_tokens, 120);
        assert_eq!(result.breakdown[0].request_count, 2);
        assert_eq!(result.breakdown[0].percentage, 100.0);
        cleanup_db(&path);
    }

    #[test]
    fn test_today_includes_record_in_final_second() {
        // Today ends at the same fixed 23:59:59 as yesterday, so it needs the
        // same nanosecond extension; without it 23:59:59.5 falls outside the
        // inclusive bound and vanishes from today's total, while the same
        // record is counted by yesterday one day later.
        let path = unique_db_path("today_final_second");
        let store = TokenStore::new(&path).unwrap();
        let (today_start, _) = TimePeriod::Today.time_range();
        let late = today_start + 86_399 * 1_000_000_000 + 500_000_000;
        store
            .insert(&make_record(late, Some("Agent-Late"), 40, 20))
            .unwrap();

        let result = TokenQuery::new(&store).by_period(TimePeriod::Today);
        assert_eq!(result.total_tokens, 60);
        cleanup_db(&path);
    }

    /// `previous_period()` is the pair-mate used for view switching, so for
    /// last_week it hands back the *current*, unfinished week. Comparing a
    /// complete week against a partial one is not "the previous period", and
    /// the CLI prints that fabricated baseline as `比上一时段（N）`. Without an
    /// earlier window to compare against, the query must not report one.
    #[test]
    fn last_week_does_not_compare_against_the_unfinished_week() {
        let path = unique_db_path("compare_last_week");
        let store = TokenStore::new(&path).unwrap();

        let (last_week_start, _) = TimePeriod::LastWeek.time_range();
        store
            .insert(&make_record(last_week_start, Some("A"), 60, 40))
            .unwrap();
        let (week_start, _) = TimePeriod::Week.time_range();
        store
            .insert(&make_record(week_start, Some("A"), 6, 4))
            .unwrap();

        let result = TokenQuery::new(&store).by_period_with_compare(TimePeriod::LastWeek);
        assert_eq!(result.total_tokens, 100, "last week's own total");
        assert!(
            result.comparison.is_none(),
            "last week has no earlier period to compare against, got {:?}",
            result.comparison
        );
        cleanup_db(&path);
    }

    /// Guard for the direction that is genuinely earlier: today still compares
    /// against the complete yesterday.
    #[test]
    fn today_compares_against_yesterday() {
        let path = unique_db_path("compare_today");
        let store = TokenStore::new(&path).unwrap();

        let (yesterday_start, _) = TimePeriod::Yesterday.time_range();
        store
            .insert(&make_record(yesterday_start, Some("A"), 60, 40))
            .unwrap();
        let (today_start, _) = TimePeriod::Today.time_range();
        store
            .insert(&make_record(today_start, Some("A"), 6, 4))
            .unwrap();

        let result = TokenQuery::new(&store).by_period_with_compare(TimePeriod::Today);
        assert_eq!(result.total_tokens, 10, "today's own total");
        let comparison = result.comparison.expect("today compares against yesterday");
        assert_eq!(comparison.previous_total, 100);
        assert_eq!(comparison.trend, Trend::Down);
        cleanup_db(&path);
    }

    #[test]
    fn test_breakdown_ties_are_ordered_by_name() {
        let path = unique_db_path("breakdown_ties");
        let store = TokenStore::new(&path).unwrap();
        let (today_start, _) = TimePeriod::Today.time_range();

        // Five agents with identical totals: the breakdown order used to
        // follow the HashMap iteration order (randomized per process).
        for agent in ["zeta", "alpha", "delta", "echo", "bravo"] {
            store
                .insert(&make_record(today_start, Some(agent), 100, 50))
                .unwrap();
        }

        let result = TokenQuery::new(&store).by_period_with_breakdown(TimePeriod::Today);
        let names: Vec<&str> = result
            .breakdown
            .iter()
            .map(|entry| entry.name.as_str())
            .collect();
        assert_eq!(
            names,
            ["alpha", "bravo", "delta", "echo", "zeta"],
            "count ties must be broken by name, not by map order"
        );
        cleanup_db(&path);
    }
}
