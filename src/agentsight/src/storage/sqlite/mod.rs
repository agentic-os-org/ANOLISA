//! SQLite storage submodules
//!
//! Provides unified SQLite-based persistence for all record types:
//! - `audit`: Audit event persistence
//! - `token`: Token usage persistence and querying
//! - `token_consumption`: TokenConsumptionBreakdown persistence and querying
//! - `http`: HTTP request/response persistence

pub mod audit;
pub mod genai;
pub mod http;
pub mod interruption;
pub mod token;
pub mod token_consumption;
pub mod tokenless;

// Re-export audit storage
pub use audit::{AuditStore, SqliteStore};

// Re-export token storage
pub use token::{
    TimePeriod, TokenBreakdown, TokenComparison, TokenQuery, TokenQueryResult, TokenStore, Trend,
    format_tokens, format_tokens_with_commas,
};

// Re-export token consumption storage
pub use token_consumption::{
    TokenConsumptionFilter, TokenConsumptionQueryResult, TokenConsumptionRecord,
    TokenConsumptionStore,
};

// Re-export HTTP storage
pub use http::HttpStore;

// Re-export GenAI SQLite storage
pub(crate) use genai::ResourceDetails;
pub use genai::{
    GenAISqliteStore, PendingCallInfo, PendingOrigin, ResourceSample, SessionPhase,
    SessionResourceTimeline, SseEnrichment,
};

// Re-export Interruption SQLite storage
pub use interruption::{
    InterruptionRecord, InterruptionStore, InterruptionTypeStat, UNASSIGNED_CONVERSATION_ID,
    UNASSIGNED_SESSION_ID,
};

// Re-export tokenless stats storage
pub use tokenless::{TokenlessStatsStore, TokenlessWindowSummary};

/// Clamp an unsigned nanosecond cutoff to the maximum signed 64-bit integer SQLite binds.
///
/// Cutoffs above `i64::MAX` preserve monotonic "purge everything older" semantics rather than
/// wrapping negative.
pub(super) fn clamp_cutoff_ns(cutoff_ns: u64) -> i64 {
    cutoff_ns.min(i64::MAX as u64) as i64
}

/// Column names of `table_name` in the main schema, folded to ASCII lowercase.
///
/// SQLite resolves column identifiers ignoring ASCII case, so `Mode` answers a
/// query for `mode`; callers compare against lowercase names. The `PRAGMA`
/// statement is used instead of the `pragma_table_info` table-valued function
/// because a user table with that name would shadow the function. A missing
/// table yields an empty set.
pub(crate) fn table_column_names(
    conn: &rusqlite::Connection,
    table_name: &str,
) -> rusqlite::Result<std::collections::HashSet<String>> {
    let mut columns = std::collections::HashSet::new();
    conn.pragma(
        Some(rusqlite::DatabaseName::Main),
        "table_info",
        table_name,
        |row| {
            columns.insert(row.get::<_, String>("name")?.to_ascii_lowercase());
            Ok(())
        },
    )?;
    Ok(columns)
}

/// Whether `table_name` has `column_name`, compared ignoring ASCII case.
pub(crate) fn table_has_column(
    conn: &rusqlite::Connection,
    table_name: &str,
    column_name: &str,
) -> rusqlite::Result<bool> {
    Ok(table_column_names(conn, table_name)?.contains(&column_name.to_ascii_lowercase()))
}

#[cfg(test)]
mod tests {
    use super::{clamp_cutoff_ns, table_column_names, table_has_column};
    use rusqlite::Connection;

    #[test]
    fn column_probe_matches_sqlite_identifier_rules() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE Stats (Mode TEXT, timestamp TEXT);
             CREATE TABLE pragma_table_info (note TEXT);",
        )
        .unwrap();

        let columns = table_column_names(&conn, "stats").unwrap();
        assert_eq!(
            columns,
            ["mode", "timestamp"]
                .map(str::to_string)
                .into_iter()
                .collect()
        );
        assert!(table_has_column(&conn, "STATS", "mode").unwrap());
        assert!(table_has_column(&conn, "stats", "TIMESTAMP").unwrap());
        assert!(!table_has_column(&conn, "stats", "session_id").unwrap());
        assert!(table_column_names(&conn, "missing").unwrap().is_empty());
        // The shadowing table is itself an ordinary table to the probe.
        assert!(table_has_column(&conn, "pragma_table_info", "note").unwrap());
    }

    #[test]
    fn column_probe_reads_only_the_main_schema() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch("CREATE TEMP TABLE stats (mode TEXT);")
            .unwrap();
        assert!(!table_has_column(&conn, "stats", "mode").unwrap());
    }

    #[test]
    fn clamp_cutoff_ns_preserves_representable_and_clamps_overflow() {
        assert_eq!(clamp_cutoff_ns(0), 0);
        assert_eq!(clamp_cutoff_ns(1_000_000), 1_000_000);
        assert_eq!(clamp_cutoff_ns(i64::MAX as u64), i64::MAX);
        assert_eq!(clamp_cutoff_ns((i64::MAX as u64) + 1), i64::MAX);
        assert_eq!(clamp_cutoff_ns(u64::MAX), i64::MAX);
    }
}
