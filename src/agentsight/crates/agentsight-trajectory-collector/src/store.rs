//! SQLite persistence for collected trajectories (`trajectories.db`).
//!
//! One row per session file. Queryable columns are derived from the converted
//! ATIF v1.7 document (never from the raw JSONL) so they always agree with
//! `atif_json`; bookkeeping columns (`file_*`) drive incremental scanning.

use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use agentsight_sqlite_lifecycle::{
    checkpoint_truncate, enforce_size_policy, measure_database, open_connection,
    retention_cutoff_ns, CheckpointOutcome, ConnectionMode, ConnectionOptions, MaintenanceReport,
    MaintenanceStatus, SizeBasis, SizePolicy,
};
use anyhow::{anyhow, Context, Result};
use rusqlite::{params, Connection, OptionalExtension, TransactionBehavior};
use serde::Serialize;

use agentsight_atif::{AtifTrajectory, Step, StepCategory};

// 将采集用的轻量状态查询与详情查询分离。
mod source_state;

/// A row of `collected_trajectories` ready for upsert.
#[derive(Debug, Clone)]
pub struct TrajectoryRecord {
    // ATIF-derived columns
    pub session_id: String,
    pub schema_version: String,
    pub agent_name: String,
    pub model_name: Option<String>,
    pub num_steps: i64,
    pub total_prompt_tokens: Option<i64>,
    pub total_completion_tokens: Option<i64>,
    pub start_time: Option<String>,
    pub end_time: Option<String>,
    /// First user-authored message preview (≤ 200 chars), from ATIF steps.
    pub first_user_message: Option<String>,
    /// Last user-authored message preview (≤ 200 chars), from ATIF steps.
    pub last_user_message: Option<String>,
    pub atif_json: String,
    // Collection bookkeeping columns
    pub project: String,
    pub source: String,
    pub is_subagent: bool,
    pub file_path: String,
    /// Scan identity: bytes or a fingerprint for Hermes, Cline and Gemini.
    /// Cline/Gemini use negative values to invalidate legacy byte counts.
    pub file_size: i64,
    pub file_mtime_ns: i64,
}

/// Lightweight list row of `collected_trajectories` — deliberately excludes
/// the (potentially large) `atif_json` column; fetch it via
/// [`TrajectoryStore::get_atif_json`] for the detail view.
#[derive(Debug, Clone, Serialize)]
pub struct TrajectorySummary {
    pub session_id: String,
    pub schema_version: String,
    pub agent_name: String,
    pub model_name: Option<String>,
    pub num_steps: i64,
    pub total_prompt_tokens: Option<i64>,
    pub total_completion_tokens: Option<i64>,
    pub start_time: Option<String>,
    pub end_time: Option<String>,
    pub first_user_message: Option<String>,
    pub last_user_message: Option<String>,
    pub project: String,
    /// Which product wrote the file: "qoder" or "qoderwork".
    pub source: String,
    pub is_subagent: bool,
    /// Collected parent for sources whose child IDs do not encode ownership.
    pub parent_session_id: Option<String>,
    pub collected_at_ns: i64,
}

impl TrajectorySummary {
    /// Effective last-activity time in nanoseconds.
    ///
    /// Dashboard rows use the ATIF end time when it is valid and fall back to
    /// collection time when a source has no usable timestamp. Keeping that
    /// fallback here makes server-side activity windows agree with the rows
    /// the dashboard actually displays.
    #[must_use]
    pub fn last_activity_ns(&self) -> i64 {
        self.end_time
            .as_deref()
            .and_then(|raw| chrono::DateTime::parse_from_rfc3339(raw).ok())
            .and_then(|time| time.timestamp_nanos_opt())
            .unwrap_or(self.collected_at_ns)
    }
}

/// Distinct filter values for the trajectory list UI dropdowns.
#[derive(Debug, Clone, Default, Serialize)]
pub struct TrajectoryFilters {
    pub projects: Vec<String>,
    pub sources: Vec<String>,
    pub agent_names: Vec<String>,
}

/// Per-agent activity aggregated from collected trajectories.
#[derive(Debug, Clone, Serialize)]
pub struct TrajectoryAgentActivitySummary {
    /// Canonical display name observed in stored trajectories.
    pub agent_name: String,
    /// Most recent source-file modification timestamp in nanoseconds.
    pub last_seen_ns: i64,
    /// Number of recorded trajectory steps.
    pub total_steps: i64,
    /// Prompt and completion tokens across all trajectories.
    pub total_tokens: i64,
}

/// Retention and capacity limits for collected trajectories.
#[derive(Debug, Clone, Copy, Default)]
pub struct TrajectoryMaintenancePolicy {
    /// Maximum trajectory age in days; zero disables age retention.
    pub retention_days: u64,
    /// Maximum logical database size in MiB; zero disables size maintenance.
    pub max_db_size_mb: u64,
}

/// Result of one trajectory maintenance pass.
#[derive(Debug, Clone, Copy)]
pub struct TrajectoryMaintenanceReport {
    /// Trajectory rows removed by age retention.
    pub expired_trajectories: usize,
    /// Stale bookkeeping rows removed.
    pub removed_skipped_files: usize,
    /// Result of capacity enforcement.
    pub size: MaintenanceReport,
}

/// Filter for [`TrajectoryStore::scan_steps`].
///
/// The trajectory-level fields (`project` / `source` / `agent_name` /
/// `session_id`) narrow rows in SQL *before* any `atif_json` is parsed;
/// `categories` is applied per step afterwards.
#[derive(Debug, Clone, Default)]
pub struct StepScanFilter {
    pub project: Option<String>,
    pub source: Option<String>,
    pub agent_name: Option<String>,
    pub session_id: Option<String>,
    /// Match steps carrying **any** of these labels; empty means "any".
    pub categories: Vec<StepCategory>,
    /// Stop after this many hits.
    pub limit: i64,
    /// How many neighbouring steps to return on each side of a hit.
    pub context_radius: i64,
    /// Upper bound on trajectories read from disk, capping query cost.
    pub max_scan: i64,
}

/// One step projected for the query response: the bulky `message` is reduced
/// to a preview and tool/reasoning presence to booleans.
#[derive(Debug, Clone, Serialize)]
pub struct StepView {
    pub step_id: usize,
    /// Step-level role: "user", "agent" or "system".
    pub source: String,
    /// Derived labels; see [`agentsight_atif::StepCategory`].
    pub categories: Vec<String>,
    pub timestamp: Option<String>,
    pub message_preview: String,
    pub message_truncated: bool,
    pub tool_names: Vec<String>,
    pub has_observation: bool,
    pub has_reasoning: bool,
}

/// Neighbouring steps around a hit, for reading it in context.
#[derive(Debug, Clone, Default, Serialize)]
pub struct StepContext {
    pub before: Vec<StepView>,
    pub after: Vec<StepView>,
}

/// A matching step plus the trajectory it belongs to.
#[derive(Debug, Clone, Serialize)]
pub struct StepHit {
    pub session_id: String,
    pub agent_name: String,
    pub project: String,
    /// Which product wrote the file: "qoder" or "qoderwork". Distinct from
    /// `step.source`, which is the step's role.
    pub source: String,
    pub step: StepView,
    pub context: StepContext,
}

/// Result of a step scan.
///
/// No total-match count is reported: the scan stops early once `limit` is
/// reached, so a total would be a guess.
#[derive(Debug, Clone, Default, Serialize)]
pub struct StepScanOutcome {
    pub hits: Vec<StepHit>,
    pub scanned_trajectories: i64,
    /// `true` when the scan stopped early (reached `limit`) or exhausted
    /// `max_scan` with candidates left unread: `hits` is then a prefix of the
    /// full match set, not all of it.
    pub truncated: bool,
    /// Rows whose `atif_json` could not be parsed and were skipped.
    pub skipped_unparsable: i64,
}

/// Thread-safe store over a dedicated `trajectories.db`.
pub struct TrajectoryStore {
    conn: Mutex<Connection>,
    db_path: PathBuf,
    // Fixed SQL projections, resolved once because read-only opens cannot migrate.
    first_message_sql: &'static str,
    last_message_sql: &'static str,
    read_only: bool,
}

/// SQL predicate selecting the direct subagent children of `?1`, the literal
/// `<parent>:subagent:` prefix.
///
/// `LIKE ?1 || '%'` cannot be used: `_` / `%` inside the parent id are
/// wildcards there, ASCII case is folded, and the trailing `%` also swallows
/// the rows of a nested run (`opt:<parent>:subagent:<child>:subagent:<dim>`),
/// which `retain_subagents` would then delete. `substr` compares the prefix
/// literally and case-sensitively, the `instr` guard keeps the match to direct
/// children, and `is_subagent` keeps a nested run's non-subagent root out.
const DIRECT_SUBAGENT_CHILDREN: &str = "is_subagent = 1 \
     AND substr(session_id, 1, length(?1)) = ?1 \
     AND instr(substr(session_id, length(?1) + 1), ':') = 0";

/// Reads the parent reference that converters such as Hermes store in ATIF
/// `extra` when the child's session ID is an opaque hash.
const ATIF_PARENT_SESSION_ID: &str = "CASE WHEN is_subagent = 1 AND json_valid(atif_json) \
     THEN json_extract(atif_json, '$.extra.parent_session_id') END";

/// SQLite busy timeout for read-write trajectory store handles shared across
/// `trace` collection and `serve` optimization persistence.
const WRITABLE_BUSY_TIMEOUT: Duration = Duration::from_secs(5);

impl TrajectoryStore {
    /// Opens (creating if needed) the database at `path` and ensures the schema.
    ///
    /// # Errors
    /// Returns an error if the database cannot be opened or the schema
    /// cannot be created.
    pub fn new_with_path(path: &Path) -> Result<Self> {
        let conn = open_connection(
            path,
            ConnectionOptions {
                busy_timeout: WRITABLE_BUSY_TIMEOUT,
                ..ConnectionOptions::default()
            },
        )
        .with_context(|| format!("open trajectories db {}", path.display()))?;
        Self::init_writable(path, conn)
    }

    /// Opens an existing trajectory database in read-write mode without
    /// creating a new file when the database is absent or rotated away.
    ///
    /// # Errors
    /// Returns an error if the database does not exist, cannot be opened
    /// read-write, or schema migration fails.
    pub fn open_read_write_existing(path: &Path) -> Result<Self> {
        let conn = open_connection(
            path,
            ConnectionOptions {
                mode: ConnectionMode::ReadWriteExisting,
                busy_timeout: WRITABLE_BUSY_TIMEOUT,
                ..ConnectionOptions::default()
            },
        )
        .with_context(|| format!("open existing trajectories db {}", path.display()))?;
        Self::init_writable(path, conn)
    }

    /// Whether this handle was opened read-only and cannot accept writes.
    pub fn is_read_only(&self) -> bool {
        self.read_only
    }

    fn init_writable(path: &Path, mut conn: Connection) -> Result<Self> {
        // SQLite may silently downgrade a read-write open to a read-only
        // connection when the file lacks write permissions (e.g. mode 0444).
        // Reject that fallback explicitly so callers never memoize a read-only
        // handle as writable.
        if conn.is_readonly(rusqlite::DatabaseName::Main)? {
            return Err(anyhow!(
                "trajectories db {} opened read-only",
                path.display()
            ));
        }
        // Avoid taking an unnecessary SQLite writer lock when an existing
        // database already has the core tables.
        let core_tables: i64 = conn.query_row(
            "SELECT COUNT(*) FROM sqlite_master
             WHERE type = 'table' AND name IN ('collected_trajectories', 'skipped_files')",
            [],
            |row| row.get(0),
        )?;
        if core_tables < 2 {
            let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
            tx.execute(
                "CREATE TABLE IF NOT EXISTS collected_trajectories (
                    session_id TEXT PRIMARY KEY,
                    schema_version TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    model_name TEXT,
                    num_steps INTEGER NOT NULL,
                    total_prompt_tokens INTEGER,
                    total_completion_tokens INTEGER,
                    start_time TEXT,
                    end_time TEXT,
                    atif_json TEXT NOT NULL,
                    project TEXT NOT NULL,
                    source TEXT NOT NULL,
                    is_subagent INTEGER NOT NULL,
                    file_path TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    file_mtime_ns INTEGER NOT NULL,
                    collected_at_ns INTEGER NOT NULL,
                    first_user_message TEXT,
                    last_user_message TEXT
                )",
                [],
            )?;
            // Lightweight per-path scan bookkeeping so unchanged files are not
            // re-read every scan round: it records files that failed conversion
            // (corrupted JSONL, empty events, ...) and, via
            // [`TrajectoryStore::upsert_trajectory`], successfully ingested
            // paths whose session row no longer points at them.
            tx.execute(
                "CREATE TABLE IF NOT EXISTS skipped_files (
                    file_path TEXT PRIMARY KEY,
                    file_size INTEGER NOT NULL,
                    file_mtime_ns INTEGER NOT NULL
                )",
                [],
            )?;
            tx.commit()?;
        }
        migrate_schema(&mut conn)?;
        source_state::initialize(&mut conn)?;
        Ok(Self {
            conn: Mutex::new(conn),
            db_path: path.to_path_buf(),
            first_message_sql: "first_user_message",
            last_message_sql: "last_user_message",
            read_only: false,
        })
    }

    /// Opens an existing trajectory database without creating or modifying it.
    ///
    /// # Errors
    /// Returns an error when the file is absent or SQLite cannot open it read-only.
    pub fn open_read_only_existing(path: &Path) -> Result<Self> {
        let conn = open_connection(
            path,
            ConnectionOptions {
                mode: ConnectionMode::ReadOnlyExisting,
                enable_wal: false,
                ..ConnectionOptions::default()
            },
        )?;
        let mut first_message_sql = "NULL AS first_user_message";
        let mut last_message_sql = "NULL AS last_user_message";
        {
            let mut stmt = conn.prepare("PRAGMA table_info(collected_trajectories)")?;
            let names = stmt.query_map([], |row| row.get::<_, String>(1))?;
            for name in names {
                match name?.as_str() {
                    "first_user_message" => first_message_sql = "first_user_message",
                    "last_user_message" => last_message_sql = "last_user_message",
                    _ => {}
                }
            }
        }
        Ok(Self {
            conn: Mutex::new(conn),
            db_path: path.to_path_buf(),
            first_message_sql,
            last_message_sql,
            read_only: true,
        })
    }

    /// Returns `(file_size, file_mtime_ns)` recorded for `file_path`, if any.
    /// Drives the incremental scan: unchanged files are skipped.
    /// Per-path scan bookkeeping takes precedence: a failed update may differ
    /// from the last successful trajectory. Falls back to that trajectory
    /// when its redundant bookkeeping has been removed by maintenance.
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn get_file_state(&self, file_path: &str) -> Result<Option<(i64, i64)>> {
        let conn = self.lock_conn()?;
        let state = conn
            .query_row(
                "SELECT file_size, file_mtime_ns FROM skipped_files
                 WHERE file_path = ?1",
                params![file_path],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        if state.is_some() {
            return Ok(state);
        }
        let trajectory = conn
            .query_row(
                "SELECT file_size, file_mtime_ns FROM collected_trajectories
                 WHERE file_path = ?1",
                params![file_path],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        Ok(trajectory)
    }

    /// Records the file state for a file that failed conversion, preventing
    /// re-reads until the file changes (size/mtime differ).
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn set_file_state(
        &self,
        file_path: &str,
        file_size: i64,
        file_mtime_ns: i64,
    ) -> Result<()> {
        let conn = self.lock_conn()?;
        conn.execute(
            "INSERT INTO skipped_files (file_path, file_size, file_mtime_ns)
             VALUES (?1, ?2, ?3)
             ON CONFLICT(file_path) DO UPDATE SET file_size = ?2, file_mtime_ns = ?3",
            params![file_path, file_size, file_mtime_ns],
        )?;
        Ok(())
    }

    /// Inserts or updates one trajectory row (keyed by `session_id`).
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn upsert_trajectory(&self, record: &TrajectoryRecord) -> Result<()> {
        let now_ns = now_ns();
        let mut conn = self.lock_conn()?;
        let transaction = conn.transaction()?;
        upsert_trajectory_tx(&transaction, record, now_ns)?;
        transaction.commit()?;
        Ok(())
    }

    /// Atomically persists a child subagent row, reads and updates its parent
    /// root row, and prunes superseded subagent rows inside a single
    /// `BEGIN IMMEDIATE` write transaction so concurrent server processes cannot
    /// lose each other's dimensions via read-modify-write races.
    ///
    /// # Errors
    /// Returns an error on SQL failure, poisoned mutex, or builder error.
    pub fn upsert_child_and_update_root<F>(
        &self,
        child: &TrajectoryRecord,
        root_id: &str,
        build_root: F,
    ) -> Result<usize>
    where
        F: FnOnce(Option<&str>) -> Result<(TrajectoryRecord, Vec<String>)>,
    {
        let now_ns = now_ns();
        let mut conn = self.lock_conn()?;
        let transaction = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let existing_root: Option<String> = transaction
            .query_row(
                "SELECT atif_json FROM collected_trajectories WHERE session_id = ?1",
                params![root_id],
                |row| row.get(0),
            )
            .optional()?;
        let (root_record, keep) = build_root(existing_root.as_deref())?;
        upsert_trajectory_tx(&transaction, child, now_ns)?;
        upsert_trajectory_tx(&transaction, &root_record, now_ns)?;
        let pruned = if keep.is_empty() {
            0
        } else {
            retain_subagents_tx(&transaction, root_id, &keep)?
        };
        transaction.commit()?;
        Ok(pruned)
    }

    /// Fetches a stored trajectory row by session id (test/inspection helper).
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn get(&self, session_id: &str) -> Result<Option<TrajectoryRecord>> {
        let conn = self.lock_conn()?;
        let record = conn
            .query_row(
                &format!(
                    "SELECT session_id, schema_version, agent_name, model_name, num_steps,
                            total_prompt_tokens, total_completion_tokens, start_time, end_time,
                            atif_json, project, source, is_subagent, file_path, file_size,
                            file_mtime_ns, {}, {}
                     FROM collected_trajectories WHERE session_id = ?1",
                    self.first_message_sql, self.last_message_sql
                ),
                params![session_id],
                |row| {
                    Ok(TrajectoryRecord {
                        session_id: row.get(0)?,
                        schema_version: row.get(1)?,
                        agent_name: row.get(2)?,
                        model_name: row.get(3)?,
                        num_steps: row.get(4)?,
                        total_prompt_tokens: row.get(5)?,
                        total_completion_tokens: row.get(6)?,
                        start_time: row.get(7)?,
                        end_time: row.get(8)?,
                        atif_json: row.get(9)?,
                        project: row.get(10)?,
                        source: row.get(11)?,
                        is_subagent: row.get::<_, i64>(12)? != 0,
                        file_path: row.get(13)?,
                        file_size: row.get(14)?,
                        file_mtime_ns: row.get(15)?,
                        first_user_message: row.get(16)?,
                        last_user_message: row.get(17)?,
                    })
                },
            )
            .optional()?;
        Ok(record)
    }

    /// Number of stored trajectories (test/inspection helper).
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn count(&self) -> Result<i64> {
        let conn = self.lock_conn()?;
        let n = conn.query_row("SELECT COUNT(*) FROM collected_trajectories", [], |row| {
            row.get(0)
        })?;
        Ok(n)
    }

    /// Lists trajectory summaries (without `atif_json`), newest first.
    ///
    /// All filters are optional equality matches; `limit` caps the row count.
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn list_summaries(
        &self,
        project: Option<&str>,
        source: Option<&str>,
        agent_name: Option<&str>,
        limit: i64,
    ) -> Result<Vec<TrajectorySummary>> {
        self.list_summaries_inner(project, source, agent_name, None, None, limit)
    }

    /// Lists trajectory summaries whose effective last activity falls inside
    /// the inclusive nanosecond window, with the same optional equality
    /// filters and collection-time ordering as [`Self::list_summaries`].
    ///
    /// The activity predicate is applied in SQL before `limit`, so historical
    /// backfills cannot consume the display window with rows whose source
    /// activity is outside it.
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn list_summaries_in_activity_window(
        &self,
        project: Option<&str>,
        source: Option<&str>,
        agent_name: Option<&str>,
        start_ns: Option<i64>,
        end_ns: Option<i64>,
        limit: i64,
    ) -> Result<Vec<TrajectorySummary>> {
        // SQLite parses RFC 3339 through a double. Widen that coarse predicate
        // by one millisecond, retain with the same chrono parser used by the
        // timestamp tests, and leave enough headroom for boundary candidates.
        let sql_start_ns = start_ns.map(|value| value.saturating_sub(1_000_000));
        let sql_end_ns = end_ns.map(|value| value.saturating_add(1_000_000));
        let mut rows = self.list_summaries_inner(
            project,
            source,
            agent_name,
            sql_start_ns,
            sql_end_ns,
            limit.saturating_add(1_024),
        )?;
        rows.retain(|row| {
            let activity_ns = row.last_activity_ns();
            start_ns.is_none_or(|start| activity_ns >= start)
                && end_ns.is_none_or(|end| activity_ns <= end)
        });
        if limit != i64::MAX {
            rows.truncate(limit.max(0) as usize);
        }
        Ok(rows)
    }

    fn list_summaries_inner(
        &self,
        project: Option<&str>,
        source: Option<&str>,
        agent_name: Option<&str>,
        start_ns: Option<i64>,
        end_ns: Option<i64>,
        limit: i64,
    ) -> Result<Vec<TrajectorySummary>> {
        let conn = self.lock_conn()?;
        let mut sql = format!(
            "SELECT session_id, schema_version, agent_name, model_name, num_steps,
                    total_prompt_tokens, total_completion_tokens, start_time, end_time,
                    project, source, is_subagent, {ATIF_PARENT_SESSION_ID}, collected_at_ns,
                    {}, {}
             FROM collected_trajectories",
            self.first_message_sql, self.last_message_sql
        );
        let mut clauses: Vec<String> = Vec::new();
        let mut args: Vec<Box<dyn rusqlite::ToSql>> = Vec::new();
        if let Some(p) = project {
            clauses.push("project = ?".to_string());
            args.push(Box::new(p.to_string()));
        }
        if let Some(s) = source {
            clauses.push("source = ?".to_string());
            args.push(Box::new(s.to_string()));
        }
        if let Some(a) = agent_name {
            // Every other agent-scoped query in the tree matches
            // case-insensitively (genai latency/activity/timeseries, token
            // summary, interruptions, skill metrics — see the genai store's
            // `COLLATE NOCASE` filters), and the dashboard's agent filter is
            // built from those merged case variants. An exact match here made
            // a `Qoder` row invisible to a `qoder` filter and vice versa.
            clauses.push("agent_name COLLATE NOCASE = ? COLLATE NOCASE".to_string());
            args.push(Box::new(a.to_string()));
        }
        // `unixepoch(..., 'subsec')` parses RFC 3339 values used by every
        // converter, including offsets and fractional seconds. Invalid or
        // missing end times fall back exactly as the dashboard does.
        const EFFECTIVE_ACTIVITY_NS: &str =
            "COALESCE(CAST(ROUND(unixepoch(end_time, 'subsec') * 1000000000.0) AS INTEGER), collected_at_ns)";
        if let Some(start_ns) = start_ns {
            clauses.push(format!("{EFFECTIVE_ACTIVITY_NS} >= ?"));
            args.push(Box::new(start_ns));
        }
        if let Some(end_ns) = end_ns {
            clauses.push(format!("{EFFECTIVE_ACTIVITY_NS} <= ?"));
            args.push(Box::new(end_ns));
        }
        if !clauses.is_empty() {
            sql.push_str(" WHERE ");
            sql.push_str(&clauses.join(" AND "));
        }
        // `limit` is bound as a parameter (never interpolated) to stay injection-free.
        sql.push_str(&format!(
            " ORDER BY collected_at_ns DESC LIMIT ?{}",
            args.len() + 1
        ));
        args.push(Box::new(limit));

        let params_ref: Vec<&dyn rusqlite::ToSql> = args.iter().map(|b| b.as_ref()).collect();
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(params_ref.as_slice(), |row| {
            Ok(TrajectorySummary {
                session_id: row.get(0)?,
                schema_version: row.get(1)?,
                agent_name: row.get(2)?,
                model_name: row.get(3)?,
                num_steps: row.get(4)?,
                total_prompt_tokens: row.get(5)?,
                total_completion_tokens: row.get(6)?,
                start_time: row.get(7)?,
                end_time: row.get(8)?,
                project: row.get(9)?,
                source: row.get(10)?,
                is_subagent: row.get::<_, i64>(11)? != 0,
                parent_session_id: row.get(12)?,
                collected_at_ns: row.get(13)?,
                first_user_message: row.get(14)?,
                last_user_message: row.get(15)?,
            })
        })?;
        let mut out = Vec::new();
        for row in rows {
            out.push(row?);
        }
        Ok(out)
    }

    /// Returns `(session_id, atif_json)` of the most recent main-agent
    /// trajectories collected at or after `since_collected_at_ns`, newest
    /// first, capped at `limit`.
    ///
    /// Read-only, built for preference analysis: subagent rows are excluded
    /// because their "user" steps are the parent agent's instructions, not
    /// genuine user input. The optimizer's synthetic run roots
    /// (`opt:<session>`, source [`SYNTHETIC_RUN_SOURCE`]) are excluded for
    /// the same reason with an added cost: they carry only agent dispatch
    /// steps, so they flatten to zero preference rows while still displacing
    /// real sessions from the `limit` window every time an analysis runs.
    /// The window filter uses `collected_at_ns` (always
    /// present, monotonic i64) rather than the optional ISO `start_time` /
    /// `end_time` strings.
    ///
    /// Memory / locking: the result holds the complete ATIF JSON string of
    /// every matched row — a single call can return tens of MB — and the
    /// store's connection mutex stays held while the rows are collected.
    /// Callers must keep `limit` conservative and avoid concurrent calls.
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn list_recent_atif_jsons(
        &self,
        since_collected_at_ns: i64,
        limit: i64,
    ) -> Result<Vec<(String, String)>> {
        let conn = self.lock_conn()?;
        let mut stmt = conn.prepare(
            "SELECT session_id, atif_json FROM collected_trajectories
             WHERE collected_at_ns >= ?1 AND is_subagent = 0 AND source != ?2
             ORDER BY collected_at_ns DESC LIMIT ?3",
        )?;
        let rows = stmt.query_map(
            params![since_collected_at_ns, SYNTHETIC_RUN_SOURCE, limit],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        let mut out = Vec::new();
        for row in rows {
            out.push(row?);
        }
        Ok(out)
    }

    /// Returns the stored ATIF v1.7 JSON for one session, if present.
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn get_atif_json(&self, session_id: &str) -> Result<Option<String>> {
        let conn = self.lock_conn()?;
        let json = conn
            .query_row(
                "SELECT atif_json FROM collected_trajectories WHERE session_id = ?1",
                params![session_id],
                |row| row.get(0),
            )
            .optional()?;
        Ok(json)
    }

    /// Returns the ATIF JSON strings of all subagent trajectories belonging to
    /// the given parent session, using either the composite
    /// `<parent>:subagent:<stem>` ID or the ATIF `extra.parent_session_id`
    /// emitted by converters whose child IDs are opaque.
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn get_subagent_atif_jsons(&self, parent_session_id: &str) -> Result<Vec<String>> {
        let conn = self.lock_conn()?;
        let prefix = format!("{parent_session_id}:subagent:");
        let mut stmt = conn.prepare(&format!(
            "SELECT atif_json FROM collected_trajectories \
             WHERE ({DIRECT_SUBAGENT_CHILDREN}) OR ({ATIF_PARENT_SESSION_ID} = ?2) \
             ORDER BY session_id"
        ))?;
        let rows = stmt.query_map(params![prefix, parent_session_id], |row| row.get(0))?;
        let mut out = Vec::new();
        for row in rows {
            out.push(row?);
        }
        Ok(out)
    }

    /// Returns collected children for a captured session, retaining exact-ID
    /// precedence and resolving a bare UUID to a unique Codex rollout parent.
    ///
    /// Children can exist before their collected parent, so the alias is read
    /// from child IDs. Non-Codex sources and ambiguous rollout parents are not
    /// aliases. Existing exact-ID lookup and deletion semantics stay literal.
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn get_captured_session_subagents(&self, session_id: &str) -> Result<Vec<String>> {
        let exact = self.get_subagent_atif_jsons(session_id)?;
        let is_uuid = session_id.len() == 36
            && session_id.bytes().enumerate().all(|(index, byte)| {
                if matches!(index, 8 | 13 | 18 | 23) {
                    byte == b'-'
                } else {
                    byte.is_ascii_hexdigit()
                }
            });
        if !exact.is_empty() || !is_uuid {
            return Ok(exact);
        }
        let aliases = {
            let conn = self.lock_conn()?;
            let mut stmt = conn.prepare(
                "WITH parents AS (
                    SELECT DISTINCT substr(session_id, 1, instr(session_id, ':subagent:') - 1) AS id
                    FROM collected_trajectories
                    WHERE source = 'codex' AND is_subagent = 1
                      AND instr(session_id, ':subagent:') > 0
                 )
                 SELECT id FROM parents
                 WHERE substr(id, 1, 8) = 'rollout-' AND length(id) > 45
                   AND substr(id, -37) = '-' || ?1
                 LIMIT 2",
            )?;
            let rows = stmt.query_map(params![session_id], |row| row.get::<_, String>(0))?;
            rows.collect::<rusqlite::Result<Vec<_>>>()?
        };
        if let [parent] = aliases.as_slice() {
            self.get_subagent_atif_jsons(parent)
        } else {
            if aliases.len() > 1 {
                log::warn!("multiple collected Codex parents for captured session {session_id}");
            }
            Ok(Vec::new())
        }
    }

    /// Deletes the subagent rows of `parent_session_id` whose session ids are
    /// not listed in `keep`, returning how many rows were removed.
    ///
    /// Used when a parent is re-generated with a canonical child set: rows left
    /// over from superseded runs would otherwise keep showing up in the parent's
    /// subagent list forever.
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn retain_subagents(&self, parent_session_id: &str, keep: &[String]) -> Result<usize> {
        let conn = self.lock_conn()?;
        retain_subagents_tx(&conn, parent_session_id, keep)
    }

    /// Returns distinct project / source / agent_name values for UI filters.
    ///
    /// Agent labels are merged case-insensitively (see
    /// [`distinct_agent_names`]); project paths and source identifiers stay
    /// exact, matching the filters that consume them.
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn list_filters(&self) -> Result<TrajectoryFilters> {
        let conn = self.lock_conn()?;
        Ok(TrajectoryFilters {
            projects: distinct_column(&conn, "project")?,
            sources: distinct_column(&conn, "source")?,
            agent_names: distinct_agent_names(&conn)?,
        })
    }

    /// Aggregates historical activity by agent name, case-insensitively.
    ///
    /// Trajectory steps are the closest available call-level activity measure;
    /// `file_mtime_ns` reflects when the source session was last active.
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn list_agent_activity_summaries(&self) -> Result<Vec<TrajectoryAgentActivitySummary>> {
        let conn = self.lock_conn()?;
        let mut stmt = conn.prepare(
            "SELECT MIN(agent_name) AS display_name,
                    MAX(CASE WHEN file_mtime_ns > 0
                             THEN file_mtime_ns ELSE collected_at_ns END) AS last_seen_ns,
                    COALESCE(SUM(num_steps), 0) AS total_steps,
                    COALESCE(SUM(COALESCE(total_prompt_tokens, 0)
                               + COALESCE(total_completion_tokens, 0)), 0) AS total_tokens
             FROM collected_trajectories
             WHERE TRIM(agent_name) != ''
             GROUP BY agent_name COLLATE NOCASE
             ORDER BY last_seen_ns DESC, display_name ASC",
        )?;
        let rows = stmt.query_map([], |row| {
            Ok(TrajectoryAgentActivitySummary {
                agent_name: row.get(0)?,
                last_seen_ns: row.get(1)?,
                total_steps: row.get(2)?,
                total_tokens: row.get(3)?,
            })
        })?;
        rows.collect::<rusqlite::Result<Vec<_>>>()
            .map_err(Into::into)
    }

    /// Applies age retention, removes stale scan bookkeeping, and enforces capacity.
    ///
    /// # Errors
    /// Returns an error on filesystem inspection, SQLite, or mutex failure.
    pub fn maintain(
        &self,
        policy: TrajectoryMaintenancePolicy,
    ) -> Result<TrajectoryMaintenanceReport> {
        let cutoff_ns = if policy.retention_days == 0 {
            None
        } else {
            Some(
                i64::try_from(retention_cutoff_ns(
                    u64::try_from(now_ns()).unwrap_or(0),
                    policy.retention_days,
                )?)
                .unwrap_or(i64::MAX),
            )
        };
        let removed_skipped_files = self.remove_stale_skipped_files(cutoff_ns)?;
        let removed_source_states = self.remove_stale_source_session_states(cutoff_ns)?;
        let expired_trajectories = match cutoff_ns {
            Some(cutoff) => self.delete_trajectories_before(cutoff)?,
            None => 0,
        };
        let limit_bytes = policy.max_db_size_mb.saturating_mul(1024 * 1024);
        if (expired_trajectories > 0
            || removed_skipped_files > 0
            || removed_source_states > 0
            || limit_bytes > 0)
            && self.checkpoint()? == CheckpointOutcome::Busy
        {
            let snapshot = self.size_snapshot()?;
            return Ok(TrajectoryMaintenanceReport {
                expired_trajectories,
                removed_skipped_files,
                size: MaintenanceReport {
                    status: MaintenanceStatus::CheckpointBusy,
                    rounds: 0,
                    deleted_rows: 0,
                    before: snapshot,
                    after: snapshot,
                },
            });
        }

        let size = enforce_size_policy::<anyhow::Error>(
            SizePolicy {
                limit_bytes,
                trigger_bytes: limit_bytes,
                target_bytes: limit_bytes.saturating_mul(9) / 10,
                trigger_basis: SizeBasis::Physical,
                target_basis: SizeBasis::Logical,
                max_rounds: 20,
                max_stalled_rounds: 3,
            },
            || self.size_snapshot(),
            |fraction| self.delete_oldest_fraction(fraction),
            || self.checkpoint(),
        )?;
        Ok(TrajectoryMaintenanceReport {
            expired_trajectories,
            removed_skipped_files,
            size,
        })
    }

    fn delete_trajectories_before(&self, cutoff_ns: i64) -> Result<usize> {
        let mut conn = self.lock_conn()?;
        let transaction = conn.transaction()?;
        // Evicting the last good trajectory must not overwrite a later failed scan.
        transaction.execute(
            "INSERT OR IGNORE INTO skipped_files (file_path, file_size, file_mtime_ns)
             SELECT file_path, file_size, file_mtime_ns FROM collected_trajectories
             WHERE collected_at_ns < ?1",
            params![cutoff_ns],
        )?;
        let deleted = transaction.execute(
            "DELETE FROM collected_trajectories WHERE collected_at_ns < ?1",
            params![cutoff_ns],
        )?;
        transaction.commit()?;
        Ok(deleted)
    }

    fn delete_oldest_fraction(&self, fraction: f64) -> Result<usize> {
        let mut conn = self.lock_conn()?;
        let count: i64 =
            conn.query_row("SELECT COUNT(*) FROM collected_trajectories", [], |row| {
                row.get(0)
            })?;
        if count == 0 || fraction <= 0.0 {
            return Ok(0);
        }
        let limit = ((count as f64 * fraction.clamp(0.0, 1.0)) as i64).max(1);
        let transaction = conn.transaction()?;
        // Preserve the latest per-path observation while removing old payloads.
        transaction.execute(
            "INSERT OR IGNORE INTO skipped_files (file_path, file_size, file_mtime_ns)
             SELECT file_path, file_size, file_mtime_ns FROM collected_trajectories
             WHERE session_id IN (
                 SELECT session_id FROM collected_trajectories
                 ORDER BY collected_at_ns ASC, session_id ASC LIMIT ?1
             )",
            params![limit],
        )?;
        let deleted = transaction.execute(
            "DELETE FROM collected_trajectories WHERE session_id IN (
                SELECT session_id FROM collected_trajectories
                ORDER BY collected_at_ns ASC, session_id ASC LIMIT ?1
            )",
            params![limit],
        )?;
        transaction.commit()?;
        Ok(deleted)
    }

    fn remove_stale_skipped_files(&self, cutoff_ns: Option<i64>) -> Result<usize> {
        let stale_paths = {
            let conn = self.lock_conn()?;
            let mut statement = conn.prepare(
                "SELECT skipped.file_path, skipped.file_mtime_ns,
                        EXISTS(SELECT 1 FROM collected_trajectories AS trajectories
                               WHERE trajectories.file_path = skipped.file_path
                                 AND trajectories.file_size = skipped.file_size
                                 AND trajectories.file_mtime_ns = skipped.file_mtime_ns)
                 FROM skipped_files AS skipped",
            )?;
            let rows = statement
                .query_map([], |row| {
                    Ok((
                        row.get::<_, String>(0)?,
                        row.get::<_, i64>(1)?,
                        row.get::<_, bool>(2)?,
                    ))
                })?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            rows.into_iter()
                .filter_map(|(path, modified_ns, has_trajectory)| {
                    let expired = cutoff_ns.is_some_and(|cutoff| modified_ns < cutoff);
                    (expired || has_trajectory || !Path::new(&path).exists()).then_some(path)
                })
                .collect::<Vec<_>>()
        };

        let conn = self.lock_conn()?;
        let mut removed = 0usize;
        for path in stale_paths {
            removed += conn.execute(
                "DELETE FROM skipped_files WHERE file_path = ?1",
                params![path],
            )?;
        }
        Ok(removed)
    }

    fn size_snapshot(&self) -> Result<agentsight_sqlite_lifecycle::SizeSnapshot> {
        let conn = self.lock_conn()?;
        measure_database(&self.db_path, &conn).map_err(Into::into)
    }

    fn checkpoint(&self) -> Result<CheckpointOutcome> {
        let conn = self.lock_conn()?;
        checkpoint_truncate(&conn).map_err(Into::into)
    }

    /// Finds steps matching `filter`, each with its neighbouring steps.
    ///
    /// Steps are not stored as rows: they live inside the `atif_json` column,
    /// so matching requires deserializing candidate trajectories. Cost is
    /// bounded three ways — the SQL `WHERE` narrows candidates first, newest
    /// trajectories are visited first, and `max_scan` caps how many are read
    /// at all. Rows whose JSON fails to parse are counted and skipped rather
    /// than failing the query, since one corrupt document must not hide every
    /// other result.
    ///
    /// # Errors
    /// Returns an error on SQL failure or poisoned mutex.
    pub fn scan_steps(&self, filter: &StepScanFilter) -> Result<StepScanOutcome> {
        let conn = self.lock_conn()?;
        let mut sql = String::from(
            "SELECT session_id, agent_name, project, source, atif_json
             FROM collected_trajectories",
        );
        let mut clauses: Vec<String> = Vec::new();
        let mut args: Vec<Box<dyn rusqlite::ToSql>> = Vec::new();
        if let Some(p) = &filter.project {
            clauses.push("project = ?".to_string());
            args.push(Box::new(p.clone()));
        }
        if let Some(s) = &filter.source {
            clauses.push("source = ?".to_string());
            args.push(Box::new(s.clone()));
        }
        if let Some(a) = &filter.agent_name {
            // Same convention as `list_summaries` above and the genai store:
            // the agent filter matches case-insensitively.
            clauses.push("agent_name COLLATE NOCASE = ? COLLATE NOCASE".to_string());
            args.push(Box::new(a.clone()));
        }
        if let Some(sid) = &filter.session_id {
            clauses.push("session_id = ?".to_string());
            args.push(Box::new(sid.clone()));
        }
        if !clauses.is_empty() {
            sql.push_str(" WHERE ");
            sql.push_str(&clauses.join(" AND "));
        }
        // One row beyond `max_scan` is requested purely to detect whether the
        // cap hid further candidates. `limit` is bound as a parameter (never
        // interpolated) to stay injection-free.
        sql.push_str(&format!(
            " ORDER BY collected_at_ns DESC LIMIT ?{}",
            args.len() + 1
        ));
        args.push(Box::new(filter.max_scan.saturating_add(1)));

        let params_ref: Vec<&dyn rusqlite::ToSql> = args.iter().map(|b| b.as_ref()).collect();
        let mut stmt = conn.prepare(&sql)?;
        let mut rows = stmt.query(params_ref.as_slice())?;

        let mut outcome = StepScanOutcome::default();
        while let Some(row) = rows.next()? {
            if outcome.scanned_trajectories >= filter.max_scan {
                // This row exists beyond the cap, so candidates were left unread.
                outcome.truncated = true;
                break;
            }
            let session_id: String = row.get(0)?;
            let agent_name: String = row.get(1)?;
            let project: String = row.get(2)?;
            let source: String = row.get(3)?;
            let atif_json: String = row.get(4)?;
            outcome.scanned_trajectories += 1;

            let Ok(trajectory) = serde_json::from_str::<AtifTrajectory>(&atif_json) else {
                outcome.skipped_unparsable += 1;
                continue;
            };
            let reached_limit = collect_step_hits(
                &trajectory,
                &session_id,
                &agent_name,
                &project,
                &source,
                filter,
                &mut outcome.hits,
            );
            if reached_limit {
                outcome.truncated = true;
                break;
            }
        }
        Ok(outcome)
    }

    fn lock_conn(&self) -> Result<std::sync::MutexGuard<'_, Connection>> {
        self.conn
            .lock()
            .map_err(|_| anyhow!("trajectory store mutex poisoned"))
    }
}

/// Appends the steps of one trajectory that match `filter` to `hits`.
///
/// Returns `true` once `filter.limit` is reached so the caller stops reading
/// further trajectories.
fn collect_step_hits(
    trajectory: &AtifTrajectory,
    session_id: &str,
    agent_name: &str,
    project: &str,
    source: &str,
    filter: &StepScanFilter,
    hits: &mut Vec<StepHit>,
) -> bool {
    let radius = usize::try_from(filter.context_radius.max(0)).unwrap_or(0);
    let limit = usize::try_from(filter.limit.max(0)).unwrap_or(0);
    let steps = &trajectory.steps;
    for (idx, step) in steps.iter().enumerate() {
        if !filter.categories.is_empty() {
            let categories = step.categories();
            if !filter.categories.iter().any(|c| categories.contains(c)) {
                continue;
            }
        }
        // The limit is only exceeded by another *matching* step: a following
        // non-matching step must not claim that the match set was cut.
        if hits.len() >= limit {
            return true;
        }
        // Neighbours come from the same in-memory slice, so context is free.
        // Saturating/min keeps the ranges valid at the first and last step.
        let before_start = idx.saturating_sub(radius);
        let after_end = idx
            .saturating_add(radius)
            .saturating_add(1)
            .min(steps.len());
        hits.push(StepHit {
            session_id: session_id.to_string(),
            agent_name: agent_name.to_string(),
            project: project.to_string(),
            source: source.to_string(),
            step: step_view(step),
            context: StepContext {
                before: steps[before_start..idx].iter().map(step_view).collect(),
                after: steps[idx + 1..after_end].iter().map(step_view).collect(),
            },
        });
    }
    false
}

/// Projects a step into the response shape.
fn step_view(step: &Step) -> StepView {
    let (message_preview, message_truncated) =
        preview_chars(&step.message, STEP_MESSAGE_PREVIEW_CHARS);
    StepView {
        step_id: step.step_id,
        source: step.source.as_str().to_string(),
        categories: step
            .categories()
            .iter()
            .map(|c| c.as_str().to_string())
            .collect(),
        timestamp: step.timestamp.clone(),
        message_preview,
        message_truncated,
        tool_names: step.tool_names().iter().map(|n| (*n).to_string()).collect(),
        has_observation: step.has_observation(),
        has_reasoning: step.has_reasoning(),
    }
}

/// Truncates `text` to at most `max` **characters**, returning the preview and
/// whether anything was cut.
///
/// Counting characters (not bytes) is mandatory: trajectory content is largely
/// CJK, and slicing by byte offset would split a multi-byte codepoint and panic.
fn preview_chars(text: &str, max: usize) -> (String, bool) {
    let preview: String = text.chars().take(max).collect();
    let truncated = text.chars().nth(max).is_some();
    (preview, truncated)
}

fn now_ns() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| i64::try_from(d.as_nanos()).unwrap_or(i64::MAX))
        .unwrap_or(0)
}

/// Current schema version recorded in `PRAGMA user_version`.
/// v1: preview columns added; v2: previews recomputed with system-context
/// stripping (see [`extract_user_message_previews`]).
const SCHEMA_USER_VERSION: i32 = 2;

/// Source label the optimizer stamps on its synthetic run rows
/// (`opt:<session>` roots and their dimension subagents, written by the
/// server crate). Those rows are bookkeeping about analyses, not observed
/// agent sessions, so the preference-analysis window must not count them.
const SYNTHETIC_RUN_SOURCE: &str = "agentsight-opt";

/// Max characters kept per user-message preview column.
const MESSAGE_PREVIEW_CHARS: usize = 200;

/// Max characters kept per step message in [`TrajectoryStore::scan_steps`]
/// results. Larger than [`MESSAGE_PREVIEW_CHARS`] because these previews are
/// read by a human inspecting a step and its surrounding context.
const STEP_MESSAGE_PREVIEW_CHARS: usize = 500;

/// XML-style tag pairs injected into user turns by IDEs/CLIs (Qoder slash
/// commands, Claude Code local-command transcripts, system reminders). Their
/// content is not genuine user text and must not surface in previews.
const SYSTEM_TAG_PAIRS: &[(&str, &str)] = &[
    ("<system-reminder>", "</system-reminder>"),
    ("<current_notes_content>", "</current_notes_content>"),
    ("<command-message>", "</command-message>"),
    ("<command-name>", "</command-name>"),
    ("<command-args>", "</command-args>"),
    ("<local-command-caveat>", "</local-command-caveat>"),
    ("<local-command-stdout>", "</local-command-stdout>"),
    ("<local-command-stderr>", "</local-command-stderr>"),
];

/// Strip [`SYSTEM_TAG_PAIRS`] blocks left-to-right by earliest opening tag so an
/// unclosed literal mention of one tag inside another closed block does not
/// truncate the outer closing tag and following user text.
fn strip_system_tags(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut cursor = 0;

    while cursor < text.len() {
        let rest = &text[cursor..];
        // Stop at the first known opener instead of searching the whole suffix for each tag.
        let next = rest.match_indices('<').find_map(|(rel, _)| {
            SYSTEM_TAG_PAIRS
                .iter()
                .find(|(open, _)| rest[rel..].starts_with(*open))
                .map(|&(open, close)| (rel, open, close))
        });

        let Some((rel, open, close)) = next else {
            out.push_str(rest);
            break;
        };

        out.push_str(&rest[..rel]);
        let after_open = cursor + rel + open.len();
        if let Some(close_rel) = text[after_open..].find(close) {
            cursor = after_open + close_rel + close.len();
        } else {
            // An unclosed system tag swallows the remainder of the message.
            break;
        }
    }

    out
}

/// Remove system-injected tag blocks from a user message. An unterminated
/// opening tag swallows the rest of the text (matches AgentOpt semantics).
/// Public because preference analysis needs the same cleaning when it reads
/// user turns straight out of stored ATIF steps.
///
/// Stable contract for external callers: only the `SYSTEM_TAG_PAIRS`
/// blocks are removed; user-authored text outside those blocks is preserved
/// verbatim, apart from collapsing the blank runs the removal leaves behind
/// and trimming the edges.
pub fn strip_system_context(text: &str) -> String {
    let mut result = strip_system_tags(text);
    while result.contains("\n\n\n") {
        result = result.replace("\n\n\n", "\n\n");
    }
    result.trim().to_string()
}

/// Returns whether `text` contains non-whitespace user-authored text after
/// removing [`SYSTEM_TAG_PAIRS`] blocks, without allocating when no injected
/// opening tag is present.
pub fn has_user_authored_text(text: &str) -> bool {
    if !SYSTEM_TAG_PAIRS
        .iter()
        .any(|&(open, _)| text.contains(open))
    {
        return !text.trim().is_empty();
    }
    !strip_system_context(text).is_empty()
}

fn upsert_trajectory_tx(conn: &Connection, record: &TrajectoryRecord, now_ns: i64) -> Result<()> {
    conn.execute(
        "INSERT INTO collected_trajectories (
            session_id, schema_version, agent_name, model_name, num_steps,
            total_prompt_tokens, total_completion_tokens, start_time, end_time,
            atif_json, project, source, is_subagent, file_path, file_size,
            file_mtime_ns, collected_at_ns, first_user_message, last_user_message
         ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19)
         ON CONFLICT(session_id) DO UPDATE SET
            schema_version = ?2, agent_name = ?3, model_name = ?4, num_steps = ?5,
            total_prompt_tokens = ?6, total_completion_tokens = ?7,
            start_time = ?8, end_time = ?9, atif_json = ?10, project = ?11,
            source = ?12, is_subagent = ?13, file_path = ?14, file_size = ?15,
            file_mtime_ns = ?16, collected_at_ns = ?17,
            first_user_message = ?18, last_user_message = ?19",
        params![
            record.session_id,
            record.schema_version,
            record.agent_name,
            record.model_name,
            record.num_steps,
            record.total_prompt_tokens,
            record.total_completion_tokens,
            record.start_time,
            record.end_time,
            record.atif_json,
            record.project,
            record.source,
            record.is_subagent as i64,
            record.file_path,
            record.file_size,
            record.file_mtime_ns,
            now_ns,
            record.first_user_message,
            record.last_user_message,
        ],
    )?;
    // Keep per-path scan bookkeeping for the ingested path.
    if record.source == "hermes" {
        source_state::record(conn, record)?;
    } else {
        conn.execute(
            "INSERT INTO skipped_files (file_path, file_size, file_mtime_ns)
             VALUES (?1, ?2, ?3)
             ON CONFLICT(file_path) DO UPDATE SET file_size = ?2, file_mtime_ns = ?3",
            params![record.file_path, record.file_size, record.file_mtime_ns],
        )?;
    }
    Ok(())
}

fn retain_subagents_tx(
    conn: &Connection,
    parent_session_id: &str,
    keep: &[String],
) -> Result<usize> {
    let prefix = format!("{parent_session_id}:subagent:");
    let mut stmt = conn.prepare(&format!(
        "SELECT session_id FROM collected_trajectories WHERE {DIRECT_SUBAGENT_CHILDREN}"
    ))?;
    let existing: Vec<String> = stmt
        .query_map(params![prefix], |row| row.get(0))?
        .collect::<rusqlite::Result<Vec<String>>>()?;
    drop(stmt);

    let mut removed = 0;
    for session_id in existing {
        if keep.contains(&session_id) {
            continue;
        }
        conn.execute(
            "DELETE FROM collected_trajectories WHERE session_id = ?1",
            params![session_id],
        )?;
        removed += 1;
    }
    Ok(removed)
}

/// One-shot schema migration for databases created before the user-message
/// preview columns existed: adds the columns (no-op on fresh databases where
/// `CREATE TABLE` already includes them) and (re)computes them from the
/// stored ATIF JSON. v1→v2 recomputes every row because v2 added
/// system-context stripping to the extractor.
///
/// Fast-paths without taking a writer lock once `user_version` is current.
/// When migration is needed, runs the version re-check, `ALTER TABLE`, preview
/// backfill, and `PRAGMA user_version` update inside a single `BEGIN IMMEDIATE`
/// transaction so a concurrent process cannot interleave a newer upsert and
/// have its previews overwritten by a stale snapshot.
fn migrate_schema(conn: &mut Connection) -> Result<()> {
    let version: i32 = conn.query_row("PRAGMA user_version", [], |row| row.get(0))?;
    if version >= SCHEMA_USER_VERSION {
        return Ok(());
    }
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let locked_version: i32 = tx.query_row("PRAGMA user_version", [], |row| row.get(0))?;
    if locked_version >= SCHEMA_USER_VERSION {
        return Ok(());
    }
    for col in ["first_user_message", "last_user_message"] {
        let sql = format!("ALTER TABLE collected_trajectories ADD COLUMN {col} TEXT");
        if let Err(e) = tx.execute(&sql, []) {
            // Fresh databases already have the column via CREATE TABLE.
            if !e.to_string().contains("duplicate column name") {
                return Err(e.into());
            }
        }
    }
    backfill_message_previews(&tx)?;
    tx.pragma_update(None, "user_version", SCHEMA_USER_VERSION)?;
    tx.commit()?;
    Ok(())
}

/// Recomputes the preview columns for every row from its `atif_json`.
fn backfill_message_previews(conn: &Connection) -> Result<()> {
    let mut stmt = conn.prepare("SELECT session_id, atif_json FROM collected_trajectories")?;
    let rows: Vec<(String, String)> = stmt
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))?
        .collect::<std::result::Result<_, _>>()?;
    drop(stmt);
    for (session_id, atif_json) in rows {
        let (first, last) = extract_user_message_previews(&atif_json);
        conn.execute(
            "UPDATE collected_trajectories
             SET first_user_message = ?2, last_user_message = ?3
             WHERE session_id = ?1",
            params![session_id, first, last],
        )?;
    }
    Ok(())
}

/// Extracts first/last user-authored message previews (≤ 200 chars) from an
/// ATIF JSON document. System-injected tag blocks are stripped first; user
/// steps left empty after stripping are skipped. Parses generically
/// (tolerant of schema drift) and returns `(None, None)` on malformed input
/// or when no user step carries genuine text.
pub fn extract_user_message_previews(atif_json: &str) -> (Option<String>, Option<String>) {
    let Ok(doc) = serde_json::from_str::<serde_json::Value>(atif_json) else {
        return (None, None);
    };
    let Some(steps) = doc.get("steps").and_then(|s| s.as_array()) else {
        return (None, None);
    };
    let mut first = None;
    let mut last = None;
    for step in steps {
        if step.get("source").and_then(|s| s.as_str()) != Some("user") {
            continue;
        }
        let Some(message) = step.get("message") else {
            continue;
        };
        // ATIF v1.6+ types `message` as `String | Array<ContentPart>`, the
        // array form being a multimodal step's text and attachments. Reading
        // it with `as_str()` dropped such a turn from the previews while the
        // typed readers in this crate answered for the same document, so the
        // projection flattens the union the way the converters do.
        let cleaned = strip_system_context(&crate::atif::extract_text_from_content(message));
        if cleaned.is_empty() {
            continue;
        }
        let preview: String = cleaned.chars().take(MESSAGE_PREVIEW_CHARS).collect();
        if first.is_none() {
            first = Some(preview.clone());
        }
        last = Some(preview);
    }
    (first, last)
}

#[cfg(test)]
#[path = "captured_subagents_tests.rs"]
mod captured_subagents_tests;

/// SELECT DISTINCT on a fixed column name (hard-coded, never user input).
fn distinct_column(conn: &Connection, column: &str) -> Result<Vec<String>> {
    let mut stmt = conn.prepare(&format!(
        "SELECT DISTINCT {column} FROM collected_trajectories ORDER BY {column}"
    ))?;
    let rows = stmt.query_map([], |row| row.get::<_, String>(0))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row?);
    }
    Ok(out)
}

/// Distinct agent labels for the UI filters, merged case-insensitively.
///
/// The agent filter itself is `COLLATE NOCASE` (`list_summaries`,
/// `scan_steps`) and `list_agent_activity_summaries` groups the same way, so
/// an exact `DISTINCT` would offer one dropdown entry per spelling while every
/// one of them selects all spellings' rows. The display name is the smallest
/// spelling, the same `MIN` the activity summary reports.
fn distinct_agent_names(conn: &Connection) -> Result<Vec<String>> {
    let mut stmt = conn.prepare(
        "SELECT MIN(agent_name) AS agent_name FROM collected_trajectories
         GROUP BY agent_name COLLATE NOCASE
         ORDER BY agent_name",
    )?;
    let rows = stmt.query_map([], |row| row.get::<_, String>(0))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row?);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    pub(super) fn tmp_db(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("traj-store-{tag}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir.join("trajectories.db")
    }

    pub(super) fn sample_record() -> TrajectoryRecord {
        TrajectoryRecord {
            session_id: "s-1".into(),
            schema_version: "ATIF-v1.7".into(),
            agent_name: "qoder".into(),
            model_name: Some("qwen-max".into()),
            num_steps: 3,
            total_prompt_tokens: Some(250),
            total_completion_tokens: Some(30),
            start_time: Some("2026-07-25T10:00:00Z".into()),
            end_time: Some("2026-07-25T10:00:05Z".into()),
            first_user_message: Some("修复登录 bug".into()),
            last_user_message: Some("再跑一遍测试".into()),
            atif_json: "{\"schema_version\":\"ATIF-v1.7\"}".into(),
            project: "myapp".into(),
            source: "qoder".into(),
            is_subagent: false,
            file_path: "/root/.qoder/projects/-data-myapp/s-1.jsonl".into(),
            file_size: 1024,
            file_mtime_ns: 42,
        }
    }

    #[test]
    fn test_upsert_twice_updates_row() {
        let store = TrajectoryStore::new_with_path(&tmp_db("upsert")).unwrap();
        let mut rec = sample_record();
        store.upsert_trajectory(&rec).unwrap();

        rec.num_steps = 5;
        rec.file_size = 2048;
        rec.file_mtime_ns = 99;
        store.upsert_trajectory(&rec).unwrap();

        assert_eq!(store.count().unwrap(), 1);
        let got = store.get("s-1").unwrap().unwrap();
        assert_eq!(got.num_steps, 5);
        assert_eq!(got.file_size, 2048);
    }

    #[test]
    fn test_retain_subagents_deletes_only_unlisted_children() {
        let store = TrajectoryStore::new_with_path(&tmp_db("retain")).unwrap();
        for id in [
            "p-1",
            "p-1:subagent:keep",
            "p-1:subagent:drop",
            "p-2:subagent:other",
        ] {
            let mut rec = sample_record();
            rec.session_id = id.into();
            // Subagent rows carry the flag; the parent row does not.
            rec.is_subagent = id.contains(":subagent:");
            store.upsert_trajectory(&rec).unwrap();
        }

        let removed = store
            .retain_subagents("p-1", &["p-1:subagent:keep".to_string()])
            .unwrap();

        assert_eq!(removed, 1);
        assert!(store.get("p-1:subagent:keep").unwrap().is_some());
        assert!(store.get("p-1:subagent:drop").unwrap().is_none());
        // The parent row itself and other parents' children are untouched.
        assert!(store.get("p-1").unwrap().is_some());
        assert!(store.get("p-2:subagent:other").unwrap().is_some());
    }

    #[test]
    fn test_retain_subagents_ignores_nested_runs() {
        // Real shapes: `opt:<session>` is one analysis run's root and
        // `opt:<session>:subagent:<dim>` are its dimension rows. Analyzing a
        // subagent trajectory of that session starts a second run:
        // `opt:<session>:subagent:<child>` (its root) and
        // `opt:<session>:subagent:<child>:subagent:<dim>` (its dimensions).
        // A `LIKE '<session root>:subagent:%'` prefix reaches into that second
        // run, so pruning the first run's stale dimensions deleted it.
        let store = TrajectoryStore::new_with_path(&tmp_db("retain-nested")).unwrap();
        let root = "opt:be0aa488-4e56-4604-bdf0-e12cc387392d";
        let own_dim = format!("{root}:subagent:accuracy");
        let child_root = format!("{root}:subagent:aExplore-b4b7e9141b9524f6");
        let child_dim = format!("{child_root}:subagent:cost-waste");
        for (id, is_subagent) in [
            (root.to_string(), false),
            (own_dim.clone(), true),
            (child_root.clone(), false),
            (child_dim.clone(), true),
        ] {
            let mut rec = sample_record();
            rec.session_id = id;
            rec.is_subagent = is_subagent;
            store.upsert_trajectory(&rec).unwrap();
        }

        let listed = store.get_subagent_atif_jsons(root).unwrap();
        assert_eq!(
            listed.len(),
            1,
            "only the run's own dimension row is a child of {root}"
        );

        let removed = store
            .retain_subagents(root, std::slice::from_ref(&own_dim))
            .unwrap();

        assert_eq!(removed, 0, "another run's rows must not be pruned");
        assert!(store.get(&child_root).unwrap().is_some());
        assert!(store.get(&child_dim).unwrap().is_some());
        assert!(store.get(&own_dim).unwrap().is_some());
    }

    #[test]
    fn test_file_state_roundtrip() {
        let store = TrajectoryStore::new_with_path(&tmp_db("state")).unwrap();
        let rec = sample_record();
        assert!(store.get_file_state(&rec.file_path).unwrap().is_none());

        store.upsert_trajectory(&rec).unwrap();
        assert_eq!(
            store.get_file_state(&rec.file_path).unwrap(),
            Some((1024, 42))
        );
    }

    #[test]
    fn test_file_state_survives_session_repath() {
        // The same session id under two discovery roots alternately wins the
        // session_id primary key, rewriting the row's file_path. The path no
        // longer stored on the row must keep its scan state, or that file
        // misses the incremental check every round and is re-read and
        // re-upserted forever.
        let store = TrajectoryStore::new_with_path(&tmp_db("repath")).unwrap();
        let a = sample_record();
        store.upsert_trajectory(&a).unwrap();

        let mut b = sample_record();
        b.file_path = "/root/.codex/archived_sessions/s-1.jsonl".into();
        b.file_size = 2048;
        b.file_mtime_ns = 99;
        store.upsert_trajectory(&b).unwrap();

        assert_eq!(store.count().unwrap(), 1, "one row per session id");
        assert_eq!(
            store.get_file_state(&a.file_path).unwrap(),
            Some((1024, 42)),
            "the first path keeps its state after the row re-paths"
        );
        assert_eq!(
            store.get_file_state(&b.file_path).unwrap(),
            Some((2048, 99)),
            "the winning path keeps its state via the row"
        );
    }

    #[test]
    fn test_list_summaries_filters_and_limit() {
        let store = TrajectoryStore::new_with_path(&tmp_db("list")).unwrap();
        let mut a = sample_record();
        a.session_id = "a".into();
        a.project = "p1".into();
        a.source = "qoder".into();
        a.agent_name = "qoder".into();
        store.upsert_trajectory(&a).unwrap();

        let mut b = sample_record();
        b.session_id = "b".into();
        b.project = "p2".into();
        b.source = "qoderwork".into();
        b.agent_name = "qoder".into();
        b.file_path = "/root/.qoderwork/projects/x/b.jsonl".into();
        store.upsert_trajectory(&b).unwrap();

        // No filter → both rows.
        assert_eq!(
            store.list_summaries(None, None, None, 100).unwrap().len(),
            2
        );
        // project filter
        let p1 = store.list_summaries(Some("p1"), None, None, 100).unwrap();
        assert_eq!(p1.len(), 1);
        assert_eq!(p1[0].session_id, "a");
        // source filter
        let qw = store
            .list_summaries(None, Some("qoderwork"), None, 100)
            .unwrap();
        assert_eq!(qw.len(), 1);
        assert_eq!(qw[0].session_id, "b");
        // combined filters (AND)
        assert_eq!(
            store
                .list_summaries(Some("p1"), Some("qoderwork"), None, 100)
                .unwrap()
                .len(),
            0
        );
        // limit caps the result
        assert_eq!(store.list_summaries(None, None, None, 1).unwrap().len(), 1);
    }

    #[test]
    fn test_trajectory_summary_last_activity_falls_back_to_collection_time() {
        let store = TrajectoryStore::new_with_path(&tmp_db("last-activity")).unwrap();
        for (session_id, end_time) in [
            ("dated", Some("2026-11-30T23:00:00Z")),
            ("invalid", Some("not-a-timestamp")),
            ("missing", None),
        ] {
            let mut record = sample_record();
            record.session_id = session_id.into();
            record.end_time = end_time.map(str::to_string);
            store.upsert_trajectory(&record).unwrap();
        }

        let rows = store.list_summaries(None, None, None, 10).unwrap();
        let by_id = |id: &str| rows.iter().find(|row| row.session_id == id).unwrap();
        assert_eq!(
            by_id("dated").last_activity_ns(),
            chrono::DateTime::parse_from_rfc3339("2026-11-30T23:00:00Z")
                .unwrap()
                .timestamp_nanos_opt()
                .unwrap()
        );
        assert_eq!(
            by_id("invalid").last_activity_ns(),
            by_id("invalid").collected_at_ns
        );
        assert_eq!(
            by_id("missing").last_activity_ns(),
            by_id("missing").collected_at_ns
        );

        let start_ns = chrono::DateTime::parse_from_rfc3339("2026-11-30T22:59:00Z")
            .unwrap()
            .timestamp_nanos_opt()
            .unwrap();
        let end_ns = chrono::DateTime::parse_from_rfc3339("2026-11-30T23:01:00Z")
            .unwrap()
            .timestamp_nanos_opt()
            .unwrap();
        let ranged = store
            .list_summaries_in_activity_window(None, None, None, Some(start_ns), Some(end_ns), 1)
            .unwrap();
        assert_eq!(ranged.len(), 1);
        assert_eq!(ranged[0].session_id, "dated");

        let fallback_start = by_id("invalid")
            .collected_at_ns
            .min(by_id("missing").collected_at_ns)
            .saturating_sub(1_000_000_000);
        let fallback_end = by_id("invalid")
            .collected_at_ns
            .max(by_id("missing").collected_at_ns)
            .saturating_add(1_000_000_000);
        let fallback_rows = store
            .list_summaries_in_activity_window(
                None,
                None,
                None,
                Some(fallback_start),
                Some(fallback_end),
                10,
            )
            .unwrap();
        let mut fallback_ids: Vec<&str> = fallback_rows
            .iter()
            .map(|row| row.session_id.as_str())
            .collect();
        fallback_ids.sort_unstable();
        assert_eq!(fallback_ids, vec!["invalid", "missing"]);
    }

    #[test]
    fn test_list_summaries_matches_agent_case_insensitively() {
        // Every other agent-scoped view merges case variants of one agent
        // (genai stores filter with COLLATE NOCASE; /api/agent-names reports
        // one merged entry), so the trajectory list must not split them.
        let store = TrajectoryStore::new_with_path(&tmp_db("list-case")).unwrap();
        for (id, agent) in [
            ("case-1", "Qoder"),
            ("case-2", "qoder"),
            ("case-3", "codex"),
        ] {
            let mut rec = sample_record();
            rec.session_id = id.into();
            rec.agent_name = agent.into();
            store.upsert_trajectory(&rec).unwrap();
        }

        for probe in ["qoder", "Qoder", "QODER"] {
            let rows = store.list_summaries(None, None, Some(probe), 100).unwrap();
            assert_eq!(
                rows.len(),
                2,
                "agent filter {probe:?} must match both case variants: {rows:?}"
            );
        }
        // A different agent still selects nothing.
        assert!(store
            .list_summaries(None, None, Some("other"), 100)
            .unwrap()
            .is_empty());
    }

    #[test]
    fn test_scan_steps_matches_agent_case_insensitively() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-case")).unwrap();
        for (id, agent) in [
            ("scan-1", "Qoder"),
            ("scan-2", "qoder"),
            ("scan-3", "codex"),
        ] {
            let mut rec = sample_record();
            rec.session_id = id.into();
            rec.agent_name = agent.into();
            rec.atif_json = r#"{"schema_version":"ATIF-v1.7","agent":{"name":"test"},"steps":[
                {"step_id":1,"source":"user","message":"fix the login bug"},
                {"step_id":2,"source":"agent","message":"done"}
            ]}"#
            .into();
            store.upsert_trajectory(&rec).unwrap();
        }

        let filter = StepScanFilter {
            agent_name: Some("qoder".into()),
            categories: vec![StepCategory::UserInput],
            limit: 10,
            context_radius: 0,
            max_scan: 100,
            ..StepScanFilter::default()
        };
        let outcome = store.scan_steps(&filter).unwrap();
        assert_eq!(outcome.hits.len(), 2, "both case variants must match");
        assert_eq!(
            outcome.scanned_trajectories, 2,
            "the codex row is excluded before any JSON is parsed"
        );
        let mut hit_ids: Vec<&str> = outcome.hits.iter().map(|h| h.session_id.as_str()).collect();
        hit_ids.sort();
        assert_eq!(hit_ids, vec!["scan-1", "scan-2"]);

        // The uppercase probe matches the same rows.
        let upper = store
            .scan_steps(&StepScanFilter {
                agent_name: Some("QODER".into()),
                ..filter
            })
            .unwrap();
        assert_eq!(upper.hits.len(), 2);
    }

    #[test]
    fn test_list_recent_atif_jsons_window_limit_and_subagents() {
        let store = TrajectoryStore::new_with_path(&tmp_db("recent")).unwrap();
        for (id, is_subagent) in [("m-1", false), ("m-2", false), ("m-1:subagent:x", true)] {
            let mut rec = sample_record();
            rec.session_id = id.into();
            rec.is_subagent = is_subagent;
            store.upsert_trajectory(&rec).unwrap();
        }

        // Subagent rows never appear; the newest row comes first.
        let rows = store.list_recent_atif_jsons(0, 100).unwrap();
        assert_eq!(rows.len(), 2);
        assert!(rows.iter().all(|(id, _)| !id.contains("subagent")));
        assert_eq!(rows[0].1, sample_record().atif_json);

        // The limit caps the result set.
        assert_eq!(store.list_recent_atif_jsons(0, 1).unwrap().len(), 1);

        // A window bound in the future excludes everything.
        assert!(store
            .list_recent_atif_jsons(i64::MAX, 100)
            .unwrap()
            .is_empty());
    }

    #[test]
    fn test_list_recent_atif_jsons_excludes_opt_run_rows() {
        let store = TrajectoryStore::new_with_path(&tmp_db("recent-opt")).unwrap();
        // A real user session plus a synthetic optimization run root, both
        // main-agent rows.
        let mut real = sample_record();
        real.session_id = "real-1".into();
        store.upsert_trajectory(&real).unwrap();
        let mut opt = sample_record();
        opt.session_id = "opt:real-1".into();
        opt.source = "agentsight-opt".into();
        opt.file_path = String::new();
        store.upsert_trajectory(&opt).unwrap();

        let rows = store.list_recent_atif_jsons(0, 100).unwrap();
        assert_eq!(rows.len(), 1, "the run root must not surface: {rows:?}");
        assert_eq!(rows[0].0, "real-1");

        // A window of one must still surface the real session even though the
        // synthetic row is the newest main-agent row in the table.
        let one = store.list_recent_atif_jsons(0, 1).unwrap();
        assert_eq!(one.len(), 1);
        assert_eq!(one[0].0, "real-1");
    }

    #[test]
    fn test_get_atif_json_hit_and_miss() {
        let store = TrajectoryStore::new_with_path(&tmp_db("atif")).unwrap();
        store.upsert_trajectory(&sample_record()).unwrap();
        assert_eq!(
            store.get_atif_json("s-1").unwrap().as_deref(),
            Some("{\"schema_version\":\"ATIF-v1.7\"}")
        );
        assert!(store.get_atif_json("nope").unwrap().is_none());
    }

    #[test]
    fn test_extract_user_message_previews() {
        let atif = r#"{"steps":[
            {"step_id":1,"source":"system","message":"sys prompt"},
            {"step_id":2,"source":"user","message":"  第一条用户消息  "},
            {"step_id":3,"source":"agent","message":"好的"},
            {"step_id":4,"source":"user","message":"最后一条"}
        ]}"#;
        let (first, last) = extract_user_message_previews(atif);
        assert_eq!(first.as_deref(), Some("第一条用户消息"));
        assert_eq!(last.as_deref(), Some("最后一条"));

        // Malformed / empty inputs degrade to (None, None).
        assert_eq!(extract_user_message_previews("not json"), (None, None));
        assert_eq!(extract_user_message_previews("{}"), (None, None));
        let no_user = r#"{"steps":[{"step_id":1,"source":"agent","message":"x"}]}"#;
        assert_eq!(extract_user_message_previews(no_user), (None, None));

        // Long messages are truncated to 200 chars.
        let long_msg = "啦".repeat(300);
        let atif_long =
            format!(r#"{{"steps":[{{"step_id":1,"source":"user","message":"{long_msg}"}}]}}"#);
        let (first, _) = extract_user_message_previews(&atif_long);
        assert_eq!(first.map(|s| s.chars().count()), Some(200));
    }

    #[test]
    fn test_extract_strips_system_injected_tags() {
        // Slash-command turns and local-command caveats are not user text;
        // the preview must fall through to the first genuine message.
        let atif = r#"{"steps":[
            {"step_id":1,"source":"user","message":"<command-message>clear</command-message> <command-name>/clear</command-name>"},
            {"step_id":2,"source":"user","message":"<local-command-caveat>Caveat: The messages below were generated by the user while running local commands.</local-command-caveat>\n那你看看当前能做到么"},
            {"step_id":3,"source":"user","message":"<system-reminder>injected memo</system-reminder>再跑一遍测试"}
        ]}"#;
        let (first, last) = extract_user_message_previews(atif);
        assert_eq!(first.as_deref(), Some("那你看看当前能做到么"));
        assert_eq!(last.as_deref(), Some("再跑一遍测试"));

        // Unterminated tag swallows the rest of the block.
        let atif2 = r#"{"steps":[{"step_id":1,"source":"user","message":"<local-command-caveat>Caveat: truncated"}]}"#;
        assert_eq!(extract_user_message_previews(atif2), (None, None));
    }

    /// ATIF v1.6+ types `message` as `String | Array<ContentPart>`, the array
    /// form being how a multimodal turn carries its text and attachments. The
    /// projection read the message with `as_str()`, so such a turn produced no
    /// preview at all — a session whose first user turn was an array showed an
    /// empty preview in the list while the typed readers answered for the same
    /// document. The union is flattened the way the converters flatten it, so
    /// a text block still previews as the text and attachments stay out of it.
    #[test]
    fn test_extract_user_message_previews_reads_content_part_messages() {
        let atif = r#"{"steps":[
            {"step_id":1,"source":"user","message":[
                {"type":"text","text":"What is in this image?"},
                {"type":"image","source":{"path":"a.png"}}
            ]},
            {"step_id":2,"source":"agent","message":"looking"},
            {"step_id":3,"source":"user"}
        ]}"#;
        let (first, last) = extract_user_message_previews(atif);
        assert_eq!(first.as_deref(), Some("What is in this image?"));
        assert_eq!(
            last.as_deref(),
            Some("What is in this image?"),
            "the message-less step carries no preview"
        );
    }

    #[test]
    fn test_has_user_authored_text() {
        assert!(has_user_authored_text("plain question"));
        assert!(!has_user_authored_text("   \n\t "));
        assert!(!has_user_authored_text(
            "<command-message>clear</command-message>"
        ));
        assert!(!has_user_authored_text(
            "<system-reminder>ctx</system-reminder>\n  "
        ));
        assert!(!has_user_authored_text("<system-reminder>unclosed"));
        assert!(has_user_authored_text(
            "<system-reminder>ctx</system-reminder>follow up"
        ));
        assert!(has_user_authored_text("keep <command-name>unclosed"));
    }

    #[test]
    fn strip_keeps_literal_angles_between_repeated_system_blocks() {
        let piece =
            "前<<command-name>do</command-name><x><system-reminder>note</system-reminder>后";
        assert_eq!(
            strip_system_tags(&piece.repeat(128)),
            "前<<x>后".repeat(128)
        );
    }

    #[test]
    fn test_strip_system_context_nested_unclosed_tag_preserves_following_user_text() {
        let stdout = "<local-command-stdout>Hint: ignore <system-reminder> tags</local-command-stdout>\nExplain the output";
        assert_eq!(strip_system_context(stdout), "Explain the output");
        assert!(has_user_authored_text(stdout));

        let notes = "<current_notes_content>Example <system-reminder> header</current_notes_content>\nRefactor trace.rs";
        assert_eq!(strip_system_context(notes), "Refactor trace.rs");

        let unclosed =
            "keep\n<command-name>unclosed\n<system-reminder>closed</system-reminder>\nlater";
        assert_eq!(strip_system_context(unclosed), "keep");

        let atif = serde_json::json!({
            "steps": [
                {"step_id": 1, "source": "user", "message": stdout}
            ]
        })
        .to_string();
        assert_eq!(
            extract_user_message_previews(&atif),
            (
                Some("Explain the output".to_string()),
                Some("Explain the output".to_string())
            )
        );
    }

    #[test]
    fn test_strip_system_context_utf8_boundaries() {
        let mixed = "前缀🚀<local-command-stdout>中文提示 <system-reminder> 标记</local-command-stdout>后缀✨\n继续说明";
        assert_eq!(strip_system_context(mixed), "前缀🚀后缀✨\n继续说明");

        let unclosed_utf8 = "保留中文🎯<system-reminder>未闭合";
        assert_eq!(strip_system_context(unclosed_utf8), "保留中文🎯");

        let long_tail = "中🎉".repeat(150);
        let msg = format!(
            "<local-command-stdout>说明 <system-reminder> 内嵌</local-command-stdout>\n{long_tail}"
        );
        let atif = serde_json::json!({
            "steps": [
                {"step_id": 1, "source": "user", "message": msg}
            ]
        })
        .to_string();
        let (first, last) = extract_user_message_previews(&atif);
        let expected: String = long_tail.chars().take(MESSAGE_PREVIEW_CHARS).collect();
        assert_eq!(first.as_deref(), Some(expected.as_str()));
        assert_eq!(last.as_deref(), Some(expected.as_str()));
    }

    #[test]
    fn test_migration_backfills_legacy_rows() {
        let db = tmp_db("migrate");
        // Seed a row with stale previews (as written by schema v1, without
        // system-context stripping), then reset user_version to simulate a
        // legacy database.
        {
            let store = TrajectoryStore::new_with_path(&db).unwrap();
            let mut rec = sample_record();
            rec.first_user_message = Some("<command-message>clear</command-message>".into());
            rec.last_user_message = None;
            rec.atif_json = r#"{"steps":[
                {"step_id":1,"source":"user","message":"<command-message>clear</command-message>"},
                {"step_id":2,"source":"user","message":"首条"},
                {"step_id":3,"source":"user","message":"末条"}
            ]}"#
            .into();
            store.upsert_trajectory(&rec).unwrap();
        }
        {
            let conn = Connection::open(&db).unwrap();
            conn.pragma_update(None, "user_version", 0).unwrap();
        }

        // Reopen → migration recomputes previews from atif_json, replacing
        // the stale tag-polluted value.
        let store = TrajectoryStore::new_with_path(&db).unwrap();
        let got = store.get("s-1").unwrap().unwrap();
        assert_eq!(got.first_user_message.as_deref(), Some("首条"));
        assert_eq!(got.last_user_message.as_deref(), Some("末条"));

        let rows = store.list_summaries(None, None, None, 10).unwrap();
        assert_eq!(rows[0].first_user_message.as_deref(), Some("首条"));
        assert_eq!(rows[0].last_user_message.as_deref(), Some("末条"));
    }

    #[test]
    fn test_list_filters_distinct() {
        let store = TrajectoryStore::new_with_path(&tmp_db("filters")).unwrap();
        let mut a = sample_record();
        a.session_id = "a".into();
        a.project = "p1".into();
        a.source = "qoder".into();
        a.agent_name = "qoder".into();
        store.upsert_trajectory(&a).unwrap();

        let mut b = sample_record();
        b.session_id = "b".into();
        b.project = "p1".into();
        b.source = "qoderwork".into();
        b.agent_name = "qoder".into();
        b.file_path = "/root/.qoderwork/projects/x/b.jsonl".into();
        store.upsert_trajectory(&b).unwrap();

        let f = store.list_filters().unwrap();
        assert_eq!(f.projects, vec!["p1".to_string()]);
        assert_eq!(
            f.sources,
            vec!["qoder".to_string(), "qoderwork".to_string()]
        );
        assert_eq!(f.agent_names, vec!["qoder".to_string()]);
    }

    #[test]
    fn test_list_filters_merges_agent_case_variants() {
        // `list_summaries` / `scan_steps` filter agent_name case-insensitively
        // and `list_agent_activity_summaries` groups the same way, so one agent
        // spelled two ways is one selectable agent. An exact DISTINCT left the
        // dropdown with one entry per spelling, each selecting every spelling.
        let store = TrajectoryStore::new_with_path(&tmp_db("filters-case")).unwrap();
        for (session_id, agent_name) in [("a", "Qoder"), ("b", "qoder"), ("c", "codex")] {
            let mut rec = sample_record();
            rec.session_id = session_id.into();
            rec.agent_name = agent_name.into();
            store.upsert_trajectory(&rec).unwrap();
        }

        let f = store.list_filters().unwrap();
        assert_eq!(
            f.agent_names,
            vec!["Qoder".to_string(), "codex".to_string()]
        );
    }

    #[test]
    fn read_only_open_requires_an_existing_database() {
        let path = tmp_db("read-only");
        assert!(TrajectoryStore::open_read_only_existing(&path).is_err());

        let writable = TrajectoryStore::new_with_path(&path).unwrap();
        writable.upsert_trajectory(&sample_record()).unwrap();
        drop(writable);

        let read_only = TrajectoryStore::open_read_only_existing(&path).unwrap();
        assert!(read_only.get("s-1").unwrap().is_some());
    }

    #[test]
    fn maintenance_removes_expired_trajectory() {
        let store = TrajectoryStore::new_with_path(&tmp_db("maintenance-age")).unwrap();
        store.upsert_trajectory(&sample_record()).unwrap();
        store
            .lock_conn()
            .unwrap()
            .execute(
                "UPDATE collected_trajectories SET collected_at_ns = 1 WHERE session_id = ?1",
                params!["s-1"],
            )
            .unwrap();

        let report = store
            .maintain(TrajectoryMaintenancePolicy {
                retention_days: 1,
                max_db_size_mb: 0,
            })
            .unwrap();

        assert_eq!(report.expired_trajectories, 1);
        assert!(store.get("s-1").unwrap().is_none());

        let cleanup = store
            .maintain(TrajectoryMaintenancePolicy {
                retention_days: 1,
                max_db_size_mb: 0,
            })
            .unwrap();
        assert_eq!(cleanup.removed_skipped_files, 1);
    }

    #[test]
    fn maintenance_trims_oldest_trajectories_to_size_target() {
        let store = TrajectoryStore::new_with_path(&tmp_db("maintenance-size")).unwrap();
        let payload = "x".repeat(20_000);
        for index in 0..100 {
            let mut record = sample_record();
            record.session_id = format!("session-{index:03}");
            record.file_path = format!("/tmp/session-{index:03}.jsonl");
            record.atif_json = payload.clone();
            store.upsert_trajectory(&record).unwrap();
        }

        let report = store
            .maintain(TrajectoryMaintenancePolicy {
                retention_days: 0,
                max_db_size_mb: 1,
            })
            .unwrap();

        assert!(report.size.deleted_rows > 0);
        assert!(store.get("session-099").unwrap().is_some());
    }

    #[test]
    fn test_agent_activity_summaries_group_names_and_aggregate_steps() {
        let store = TrajectoryStore::new_with_path(&tmp_db("agent-activity")).unwrap();
        let mut first = sample_record();
        first.session_id = "first".into();
        first.agent_name = "Qoder".into();
        first.num_steps = 3;
        first.total_prompt_tokens = Some(100);
        first.total_completion_tokens = Some(20);
        first.file_mtime_ns = 100;
        store.upsert_trajectory(&first).unwrap();

        let mut second = sample_record();
        second.session_id = "second".into();
        second.agent_name = "qoder".into();
        second.num_steps = 5;
        second.total_prompt_tokens = Some(200);
        second.total_completion_tokens = None;
        second.file_path = "/root/.qoder/projects/myapp/second.jsonl".into();
        second.file_mtime_ns = 300;
        store.upsert_trajectory(&second).unwrap();

        let summaries = store.list_agent_activity_summaries().unwrap();

        assert_eq!(summaries.len(), 1);
        assert_eq!(summaries[0].agent_name, "Qoder");
        assert_eq!(summaries[0].last_seen_ns, 300);
        assert_eq!(summaries[0].total_steps, 8);
        assert_eq!(summaries[0].total_tokens, 320);
    }

    // ─── scan_steps ──────────────────────────────────────────────────

    /// Baseline filter: no narrowing, generous limits.
    fn scan_all() -> StepScanFilter {
        StepScanFilter {
            limit: 100,
            context_radius: 3,
            max_scan: 100,
            ..Default::default()
        }
    }

    /// A 5-step trajectory covering every category:
    /// 1 user, 2 agent+thinking+tool_call, 3 tool_result, 4 agent, 5 system.
    fn five_step_atif() -> String {
        serde_json::json!({
            "schema_version": "ATIF-v1.7",
            "agent": {"name": "qoder", "version": "1.0"},
            "session_id": "s-1",
            "steps": [
                {"step_id": 1, "source": "user", "message": "list files"},
                {"step_id": 2, "source": "agent", "message": "Checking.",
                 "reasoning_content": "need ls",
                 "tool_calls": [{"tool_call_id": "t1", "function_name": "bash",
                                 "arguments": {"cmd": "ls"}}]},
                {"step_id": 3, "source": "user", "message": "",
                 "observation": {"results": [{"source_call_id": "t1", "content": "a.txt"}]}},
                {"step_id": 4, "source": "agent", "message": "Only a.txt exists."},
                {"step_id": 5, "source": "system", "message": "session ended"}
            ]
        })
        .to_string()
    }

    fn seed_five_steps(store: &TrajectoryStore) {
        let mut rec = sample_record();
        rec.num_steps = 5;
        rec.atif_json = five_step_atif();
        store.upsert_trajectory(&rec).unwrap();
    }

    #[test]
    fn test_scan_steps_single_category() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-single")).unwrap();
        seed_five_steps(&store);

        let filter = StepScanFilter {
            categories: vec![StepCategory::ToolCall],
            ..scan_all()
        };
        let out = store.scan_steps(&filter).unwrap();
        assert_eq!(out.hits.len(), 1);
        assert_eq!(out.hits[0].step.step_id, 2);
        assert_eq!(out.hits[0].step.tool_names, vec!["bash".to_string()]);
        assert_eq!(out.scanned_trajectories, 1);
        assert!(!out.truncated);
        assert_eq!(out.skipped_unparsable, 0);
        // Trajectory-level source stays the product name, not the step role.
        assert_eq!(out.hits[0].source, "qoder");
        assert_eq!(out.hits[0].step.source, "agent");
    }

    #[test]
    fn test_scan_steps_truncated_only_when_another_match_exists() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-truncated")).unwrap();
        seed_five_steps(&store);

        // The only tool_call is the first hit. Later steps do not match, so
        // the full match set was returned even though the limit was reached.
        let filter = StepScanFilter {
            categories: vec![StepCategory::ToolCall],
            limit: 1,
            ..scan_all()
        };
        let out = store.scan_steps(&filter).unwrap();
        assert_eq!(out.hits.len(), 1);
        assert!(
            !out.truncated,
            "a following non-matching step does not prove another match exists"
        );

        // With no category filter every later step matches, so this scan did
        // stop before the full match set.
        let filter = StepScanFilter {
            limit: 1,
            ..scan_all()
        };
        let out = store.scan_steps(&filter).unwrap();
        assert_eq!(out.hits.len(), 1);
        assert!(out.truncated);
    }

    #[test]
    fn test_scan_steps_multi_category_is_or() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-multi")).unwrap();
        seed_five_steps(&store);

        let filter = StepScanFilter {
            categories: vec![StepCategory::System, StepCategory::ToolResult],
            ..scan_all()
        };
        let out = store.scan_steps(&filter).unwrap();
        let ids: Vec<usize> = out.hits.iter().map(|h| h.step.step_id).collect();
        assert_eq!(ids, vec![3, 5]);
    }

    #[test]
    fn test_scan_steps_no_category_returns_every_step() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-nocat")).unwrap();
        seed_five_steps(&store);

        let out = store.scan_steps(&scan_all()).unwrap();
        assert_eq!(out.hits.len(), 5);
    }

    #[test]
    fn test_scan_steps_context_window_and_boundaries() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-ctx")).unwrap();
        seed_five_steps(&store);

        // Middle step: full window on both sides.
        let mid = store
            .scan_steps(&StepScanFilter {
                categories: vec![StepCategory::ToolResult],
                context_radius: 2,
                ..scan_all()
            })
            .unwrap();
        let hit = &mid.hits[0];
        assert_eq!(hit.step.step_id, 3);
        assert_eq!(
            hit.context
                .before
                .iter()
                .map(|s| s.step_id)
                .collect::<Vec<_>>(),
            vec![1, 2]
        );
        assert_eq!(
            hit.context
                .after
                .iter()
                .map(|s| s.step_id)
                .collect::<Vec<_>>(),
            vec![4, 5]
        );

        // First step: nothing before it.
        let first = store
            .scan_steps(&StepScanFilter {
                categories: vec![StepCategory::UserInput],
                context_radius: 3,
                ..scan_all()
            })
            .unwrap();
        let first_hit = &first.hits[0];
        assert_eq!(first_hit.step.step_id, 1);
        assert!(first_hit.context.before.is_empty());
        assert_eq!(first_hit.context.after.len(), 3);

        // Last step: nothing after it.
        let last = store
            .scan_steps(&StepScanFilter {
                categories: vec![StepCategory::System],
                context_radius: 3,
                ..scan_all()
            })
            .unwrap();
        let last_hit = &last.hits[0];
        assert_eq!(last_hit.step.step_id, 5);
        assert_eq!(last_hit.context.before.len(), 3);
        assert!(last_hit.context.after.is_empty());
    }

    #[test]
    fn test_scan_steps_zero_context() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-ctx0")).unwrap();
        seed_five_steps(&store);

        let out = store
            .scan_steps(&StepScanFilter {
                categories: vec![StepCategory::ToolResult],
                context_radius: 0,
                ..scan_all()
            })
            .unwrap();
        assert!(out.hits[0].context.before.is_empty());
        assert!(out.hits[0].context.after.is_empty());
    }

    #[test]
    fn test_scan_steps_limit_marks_truncated() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-limit")).unwrap();
        seed_five_steps(&store);

        let out = store
            .scan_steps(&StepScanFilter {
                limit: 2,
                ..scan_all()
            })
            .unwrap();
        assert_eq!(out.hits.len(), 2);
        assert!(out.truncated);
    }

    #[test]
    fn test_scan_steps_max_scan_marks_truncated() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-maxscan")).unwrap();
        for id in ["s-1", "s-2", "s-3"] {
            let mut rec = sample_record();
            rec.session_id = id.into();
            rec.file_path = format!("/root/.qoder/projects/x/{id}.jsonl");
            rec.atif_json = five_step_atif();
            store.upsert_trajectory(&rec).unwrap();
        }

        let out = store
            .scan_steps(&StepScanFilter {
                max_scan: 2,
                ..scan_all()
            })
            .unwrap();
        assert_eq!(out.scanned_trajectories, 2);
        assert!(out.truncated);

        // Exactly as many candidates as the cap is not truncation.
        let exact = store
            .scan_steps(&StepScanFilter {
                max_scan: 3,
                ..scan_all()
            })
            .unwrap();
        assert_eq!(exact.scanned_trajectories, 3);
        assert!(!exact.truncated);
    }

    #[test]
    fn test_scan_steps_skips_unparsable_without_failing() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-bad")).unwrap();
        let mut bad = sample_record();
        bad.session_id = "bad".into();
        bad.file_path = "/root/.qoder/projects/x/bad.jsonl".into();
        bad.atif_json = "{not valid json".into();
        store.upsert_trajectory(&bad).unwrap();
        seed_five_steps(&store);

        // One corrupt document must not hide the healthy trajectory's steps.
        let out = store.scan_steps(&scan_all()).unwrap();
        assert_eq!(out.skipped_unparsable, 1);
        assert_eq!(out.scanned_trajectories, 2);
        assert_eq!(out.hits.len(), 5);
    }

    #[test]
    fn test_scan_steps_narrows_by_trajectory_fields() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-narrow")).unwrap();
        seed_five_steps(&store);
        let mut other = sample_record();
        other.session_id = "s-2".into();
        other.agent_name = "qoderwork".into();
        other.project = "otherapp".into();
        other.file_path = "/root/.qoderwork/projects/y/s-2.jsonl".into();
        other.atif_json = five_step_atif();
        store.upsert_trajectory(&other).unwrap();

        let by_session = store
            .scan_steps(&StepScanFilter {
                session_id: Some("s-2".into()),
                ..scan_all()
            })
            .unwrap();
        assert_eq!(by_session.scanned_trajectories, 1);
        assert!(by_session.hits.iter().all(|h| h.session_id == "s-2"));

        let by_agent = store
            .scan_steps(&StepScanFilter {
                agent_name: Some("qoder".into()),
                ..scan_all()
            })
            .unwrap();
        assert_eq!(by_agent.scanned_trajectories, 1);
        assert!(by_agent.hits.iter().all(|h| h.agent_name == "qoder"));

        let by_project = store
            .scan_steps(&StepScanFilter {
                project: Some("otherapp".into()),
                ..scan_all()
            })
            .unwrap();
        assert_eq!(by_project.scanned_trajectories, 1);

        let no_match = store
            .scan_steps(&StepScanFilter {
                session_id: Some("nope".into()),
                ..scan_all()
            })
            .unwrap();
        assert!(no_match.hits.is_empty());
        assert_eq!(no_match.scanned_trajectories, 0);
    }

    #[test]
    fn test_scan_steps_truncates_cjk_preview_on_char_boundary() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-cjk")).unwrap();
        // Multi-byte content longer than the preview cap: byte slicing here
        // would split a codepoint and panic.
        let long = "\u{4fee}".repeat(STEP_MESSAGE_PREVIEW_CHARS + 50);
        let mut rec = sample_record();
        rec.atif_json = serde_json::json!({
            "schema_version": "ATIF-v1.7",
            "agent": {"name": "qoder", "version": "1.0"},
            "steps": [{"step_id": 1, "source": "user", "message": long}]
        })
        .to_string();
        store.upsert_trajectory(&rec).unwrap();

        let out = store.scan_steps(&scan_all()).unwrap();
        let view = &out.hits[0].step;
        assert!(view.message_truncated);
        assert_eq!(
            view.message_preview.chars().count(),
            STEP_MESSAGE_PREVIEW_CHARS
        );

        // A short message is returned whole and not flagged.
        let mut short = sample_record();
        short.session_id = "s-short".into();
        short.file_path = "/root/.qoder/projects/x/short.jsonl".into();
        short.atif_json = serde_json::json!({
            "schema_version": "ATIF-v1.7",
            "agent": {"name": "qoder", "version": "1.0"},
            "steps": [{"step_id": 1, "source": "user", "message": "\u{4fee}\u{590d} bug"}]
        })
        .to_string();
        store.upsert_trajectory(&short).unwrap();

        let out = store
            .scan_steps(&StepScanFilter {
                session_id: Some("s-short".into()),
                ..scan_all()
            })
            .unwrap();
        assert_eq!(out.hits[0].step.message_preview, "\u{4fee}\u{590d} bug");
        assert!(!out.hits[0].step.message_truncated);
    }

    #[test]
    fn test_scan_steps_view_exposes_derived_flags() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-flags")).unwrap();
        seed_five_steps(&store);

        let out = store.scan_steps(&scan_all()).unwrap();
        let by_id: std::collections::HashMap<usize, &StepView> =
            out.hits.iter().map(|h| (h.step.step_id, &h.step)).collect();

        let agent_tool_step = by_id[&2];
        assert!(agent_tool_step.has_reasoning);
        assert!(!agent_tool_step.has_observation);
        assert_eq!(
            agent_tool_step.categories,
            vec![
                "agent_message".to_string(),
                "thinking".to_string(),
                "tool_call".to_string()
            ]
        );

        let result_step = by_id[&3];
        assert!(result_step.has_observation);
        assert!(result_step.tool_names.is_empty());
        // Tool results ride on a user-role turn, so the role label applies too.
        assert_eq!(
            result_step.categories,
            vec!["user_input".to_string(), "tool_result".to_string()]
        );
    }

    #[test]
    fn test_scan_steps_empty_store() {
        let store = TrajectoryStore::new_with_path(&tmp_db("scan-empty")).unwrap();
        let out = store.scan_steps(&scan_all()).unwrap();
        assert!(out.hits.is_empty());
        assert_eq!(out.scanned_trajectories, 0);
        assert!(!out.truncated);
    }

    #[test]
    fn open_read_write_existing_does_not_create_missing_db() {
        let path = tmp_db("rw-existing-missing");
        assert!(!path.exists());
        assert!(TrajectoryStore::open_read_write_existing(&path).is_err());
        assert!(
            !path.exists(),
            "open_read_write_existing must never create a database file when missing"
        );

        let created = TrajectoryStore::new_with_path(&path).unwrap();
        drop(created);
        let reopened = TrajectoryStore::open_read_write_existing(&path)
            .expect("existing DB should open read-write");
        let mut rec = sample_record();
        rec.session_id = "s-rw".to_string();
        reopened
            .upsert_trajectory(&rec)
            .expect("read-write existing handle must allow writes");
        assert!(reopened.get("s-rw").unwrap().is_some());
        assert!(!reopened.is_read_only());
        assert!(TrajectoryStore::open_read_only_existing(&path)
            .unwrap()
            .is_read_only());
    }

    #[test]
    fn open_initialized_writable_store_takes_no_writer_lock() {
        let path = tmp_db("rw-no-writer-lock");
        let created = TrajectoryStore::new_with_path(&path).unwrap();
        drop(created);

        // Hold an active SQLite write transaction on an independent connection.
        // Opening an already-initialized store must not contend on DDL or
        // backfill writes, so both open paths succeed immediately.
        let mut locker = rusqlite::Connection::open(&path).unwrap();
        let tx = locker
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();

        let existing = TrajectoryStore::open_read_write_existing(&path)
            .expect("opening an initialized DB must not require a writer lock");
        let created_or_opened = TrajectoryStore::new_with_path(&path)
            .expect("new_with_path on an initialized DB must not require a writer lock");
        assert!(!existing.is_read_only());
        assert!(!created_or_opened.is_read_only());
        tx.commit().unwrap();
    }

    #[test]
    fn concurrent_v1_migration_does_not_overwrite_newer_previews() {
        let path = tmp_db("concurrent-v1-migration");
        let created = TrajectoryStore::new_with_path(&path).unwrap();
        let mut old_rec = sample_record();
        old_rec.session_id = "s-race".to_string();
        old_rec.atif_json = r#"{"schema_version":"ATIF-v1.7","agent":{"name":"t"},"steps":[{"step_id":1,"source":"user","message":"old prompt"}]}"#.to_string();
        old_rec.first_user_message = Some("old prompt".to_string());
        old_rec.last_user_message = Some("old prompt".to_string());
        created.upsert_trajectory(&old_rec).unwrap();
        drop(created);

        // Downgrade user_version to 1 to simulate a legacy DB awaiting migration.
        let mut writer = rusqlite::Connection::open(&path).unwrap();
        writer.pragma_update(None, "user_version", 1).unwrap();

        // Hold BEGIN IMMEDIATE while migrating and upserting a newer trajectory.
        let tx = writer
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .unwrap();
        let path_clone = path.clone();
        let handle = std::thread::spawn(move || {
            TrajectoryStore::open_read_write_existing(&path_clone).unwrap()
        });
        // Give the background opener time to observe user_version=1 and wait on
        // the IMMEDIATE lock.
        std::thread::sleep(std::time::Duration::from_millis(80));

        let fresh_atif = r#"{"schema_version":"ATIF-v1.7","agent":{"name":"t"},"steps":[{"step_id":1,"source":"user","message":"fresh prompt"}]}"#;
        tx.execute(
            "UPDATE collected_trajectories
             SET atif_json = ?2, first_user_message = ?3, last_user_message = ?3
             WHERE session_id = ?1",
            params!["s-race", fresh_atif, "fresh prompt"],
        )
        .unwrap();
        tx.pragma_update(None, "user_version", SCHEMA_USER_VERSION)
            .unwrap();
        tx.commit().unwrap();

        let store = handle.join().unwrap();
        let row = store.get("s-race").unwrap().unwrap();
        assert_eq!(row.atif_json, fresh_atif);
        assert_eq!(row.first_user_message.as_deref(), Some("fresh prompt"));
        assert_eq!(row.last_user_message.as_deref(), Some("fresh prompt"));
    }

    #[test]
    fn open_read_write_existing_repairs_missing_source_state_age_index() {
        let path = tmp_db("repair-source-state-idx");
        let created = TrajectoryStore::new_with_path(&path).unwrap();
        drop(created);

        let raw = rusqlite::Connection::open(&path).unwrap();
        raw.execute("DROP INDEX idx_source_session_state_age", [])
            .unwrap();
        drop(raw);

        let reopened = TrajectoryStore::open_read_write_existing(&path).unwrap();
        let conn = reopened.lock_conn().unwrap();
        let index_exists: bool = conn
            .query_row(
                "SELECT EXISTS(
                     SELECT 1 FROM sqlite_master
                     WHERE type = 'index' AND name = 'idx_source_session_state_age'
                 )",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert!(
            index_exists,
            "missing idx_source_session_state_age must be recreated on writable open"
        );
    }

    #[cfg(unix)]
    #[test]
    fn open_read_write_existing_rejects_readonly_file_and_recovers_after_chmod() {
        use std::os::unix::fs::PermissionsExt;

        let path = tmp_db("readonly-wal-chmod");
        let created = TrajectoryStore::new_with_path(&path).unwrap();
        drop(created);

        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o444)).unwrap();
        let rw_err = TrajectoryStore::open_read_write_existing(&path);
        // Running as root bypasses 0444 checks, so guard the assertion when the
        // OS itself allows writing a 0444 file.
        if let Err(err) = rw_err {
            assert!(
                err.to_string().contains("read-only") || err.to_string().contains("readonly"),
                "unexpected error on 0444 DB: {err}"
            );
            let ro = TrajectoryStore::open_read_only_existing(&path)
                .expect("read-only fallback must still open 0444 DB");
            assert!(ro.is_read_only());
        }

        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
        for suffix in ["-wal", "-shm"] {
            let mut sidecar = path.as_os_str().to_os_string();
            sidecar.push(suffix);
            let sidecar_path = std::path::PathBuf::from(sidecar);
            if sidecar_path.exists() {
                std::fs::set_permissions(&sidecar_path, std::fs::Permissions::from_mode(0o644))
                    .unwrap();
            }
        }
        let rw = TrajectoryStore::open_read_write_existing(&path)
            .expect("restored 0644 DB must open writable");
        assert!(!rw.is_read_only());
        let mut rec = sample_record();
        rec.session_id = "s-chmod-ok".to_string();
        rw.upsert_trajectory(&rec)
            .expect("writes must succeed once permissions are restored");
    }
}
