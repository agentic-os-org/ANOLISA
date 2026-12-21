//! Skill metrics query helpers.
//!
//! Provides time-range based queries for skill metrics computation.

use crate::storage::sqlite::GenAISqliteStore;
use crate::storage::sqlite::genai::TraceEventDetail;

/// Query main-flow events within a time range, optionally filtered by agent name.
pub fn get_events_in_time_range(
    store: &GenAISqliteStore,
    start_ns: i64,
    end_ns: i64,
    agent_name: Option<&str>,
) -> Result<Vec<TraceEventDetail>, Box<dyn std::error::Error>> {
    store.get_main_events_in_time_range(start_ns, end_ns, agent_name)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::skill_metrics::{MetricOptions, compute_skill_metrics};
    use rusqlite::{Connection, params};

    #[test]
    fn legacy_metrics_read_without_sidecars_or_migration() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("legacy.db");
        {
            let conn = Connection::open(&db).unwrap();
            conn.execute_batch(
                "PRAGMA user_version=5;
                CREATE TABLE genai_events(id INTEGER PRIMARY KEY, event_type TEXT,
                    start_timestamp_ns INTEGER, process_name TEXT, system_instructions TEXT,
                    output_messages TEXT, input_tokens INTEGER, total_tokens INTEGER);",
            )
            .unwrap();
            let system =
                r#""<available_skills><skill><name>pdf</name></skill></available_skills>""#;
            let output = r#"[{"role":"assistant","parts":[{"type":"tool_call","name":"Skill","arguments":{"skill":"pdf"}}]}]"#;
            for (id, kind, process) in [
                (3, "recap", "Agent"),
                (2, "llm_call", "Agent"),
                (1, "llm_call", " Agent "),
                (4, "llm_call", "Other"),
            ] {
                conn.execute(
                    "INSERT INTO genai_events VALUES (?1, ?2, 100, ?3, ?4, ?5, 9, ?6)",
                    params![id, kind, process, system, output, id * 5],
                )
                .unwrap();
            }
        }
        let original = std::fs::read(&db).unwrap();
        let assert_no_sidecars = || {
            assert!(!dir.path().join("legacy.db-wal").exists());
            assert!(!dir.path().join("legacy.db-shm").exists());
        };
        assert_no_sidecars();
        let store = GenAISqliteStore::open_read_only_existing(&db).unwrap();
        let rows = get_events_in_time_range(&store, 100, 100, Some("agENT")).unwrap();
        assert_eq!(
            rows.iter()
                .map(|r| (r.id, r.total_tokens))
                .collect::<Vec<_>>(),
            [(1, 9), (2, 9)]
        );
        assert!(
            get_events_in_time_range(&store, 100, 100, Some(" "))
                .unwrap()
                .is_empty()
        );
        assert!(
            get_events_in_time_range(&store, 100, 100, Some(" agENT "))
                .unwrap()
                .is_empty()
        );
        let report = compute_skill_metrics(&rows, &MetricOptions::all());
        let downloads = report.downloads.unwrap().downloads;
        assert_eq!(downloads.len(), 1);
        assert_eq!(downloads["pdf"].total_sessions, 0);
        assert_eq!(report.loads.unwrap().loads["pdf"], 2);
        assert_no_sidecars();
        drop(store);
        assert_no_sidecars();
        assert_eq!(std::fs::read(db).unwrap(), original);
    }

    #[test]
    fn missing_events_table_reports_sqlite_error() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("other.db");
        Connection::open(&db)
            .unwrap()
            .execute_batch("CREATE TABLE other(id INTEGER)")
            .unwrap();
        let store = GenAISqliteStore::open_read_only_existing(&db).unwrap();
        let err = get_events_in_time_range(&store, 0, 100, None).unwrap_err();
        assert!(
            err.to_string().contains("no such table: genai_events"),
            "{err}"
        );
    }

    #[test]
    fn main_query_filters_sql_kinds_without_json_metadata() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("kinds.db");
        {
            let conn = Connection::open(&db).unwrap();
            conn.execute_batch(
                "CREATE TABLE genai_events(id INTEGER PRIMARY KEY, start_timestamp_ns INTEGER,
                status TEXT, call_kind TEXT, event_json TEXT);",
            )
            .unwrap();
            for (kind, status) in [
                (None, None),
                (Some(" Main "), Some("complete")),
                (Some(" "), None),
                (Some("sub"), None),
                (Some("recap"), None),
                (None, Some(" Pending ")),
            ] {
                conn.execute(
                    "INSERT INTO genai_events(start_timestamp_ns, status, call_kind, event_json)
                     VALUES(1, ?1, ?2, '{}')",
                    params![status, kind],
                )
                .unwrap();
            }
        }
        let store = GenAISqliteStore::open_read_only_existing(&db).unwrap();
        let ids = |rows: Vec<TraceEventDetail>| rows.into_iter().map(|r| r.id).collect::<Vec<_>>();
        assert_eq!(
            ids(get_events_in_time_range(&store, 0, 2, None).unwrap()),
            [1, 2, 3]
        );
        assert!(
            get_events_in_time_range(&store, 0, 2, Some("absent"))
                .unwrap()
                .is_empty()
        );
        assert_eq!(
            ids(store.get_events_in_time_range(0, 2, None).unwrap()),
            [1, 2, 3, 4, 5, 6]
        );
    }
}
