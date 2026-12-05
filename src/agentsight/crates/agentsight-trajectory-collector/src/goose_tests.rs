use std::path::{Path, PathBuf};

use rusqlite::{params, Connection, OpenFlags};
use serde_json::{json, Value};

use crate::{scan_once, CollectorConfig, TrajectoryMaintenancePolicy, TrajectoryStore};

struct Fixture(PathBuf);

impl Fixture {
    fn new() -> Self {
        let dir = std::env::temp_dir().join(format!(
            "agentsight-goose-{}-{}",
            std::process::id(),
            std::thread::current().name().unwrap()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        Self(dir)
    }

    fn create_database(&self, name: &str, prompt: &str) -> (PathBuf, Connection) {
        let home = self.0.join(name);
        std::fs::create_dir_all(&home).unwrap();
        let path = home.join("sessions.db");
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch(
            "PRAGMA journal_mode=WAL;
             PRAGMA wal_autocheckpoint=0;
             CREATE TABLE schema_version (version INTEGER PRIMARY KEY);
             INSERT INTO schema_version VALUES (18);
             CREATE TABLE sessions (
                id TEXT PRIMARY KEY, working_dir TEXT NOT NULL, model_config_json TEXT,
                accumulated_input_tokens INTEGER, accumulated_output_tokens INTEGER,
                parent_session_id TEXT
             );
             CREATE TABLE messages (
                id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL,
                content_json TEXT NOT NULL, metadata_json TEXT, created_timestamp INTEGER NOT NULL
             );
             CREATE TABLE usage_ledger (
                session_id TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER
             );
             INSERT INTO sessions VALUES ('session-1', '/project/example',
                '{\"model_name\":\"fixture-model\"}', 100, 200, NULL);
             INSERT INTO usage_ledger VALUES ('session-1', 11, 3);",
        )
        .unwrap();
        add_message(
            &conn,
            "user",
            json!([{"type":"text", "text":prompt}]),
            json!({}),
        );
        add_message(
            &conn,
            "user",
            json!([{"type":"text", "text":"hidden context"}, {"type":"error", "kind":"other", "message":"hidden error"}]),
            json!({"userVisible":false}),
        );
        add_message(
            &conn,
            "assistant",
            json!([{"type":"toolRequest", "id":"call-1", "toolCall":{"status":"success","value":{"name":"fixture", "arguments":{}}}}]),
            json!({"usage":{"inputTokens":11,"outputTokens":3}}),
        );
        add_message(
            &conn,
            "user",
            json!([{"type":"toolResponse", "id":"call-1", "toolResult":{"status":"success","value":{"content":[{"type":"text","text":"fixture failed"}],"isError":true}}}]),
            json!({}),
        );
        (path, conn)
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn add_message(conn: &Connection, role: &str, content: Value, metadata: Value) {
    conn.execute(
        "INSERT INTO messages (session_id, role, content_json, metadata_json, created_timestamp)
         VALUES ('session-1', ?1, ?2, ?3, 1785504600)",
        params![role, content.to_string(), metadata.to_string()],
    )
    .unwrap();
}

fn scan(store: &TrajectoryStore, roots: Vec<PathBuf>) {
    scan_once(
        store,
        &CollectorConfig {
            scan_interval_secs: 30,
            scan_dirs: Some(roots),
            maintenance: TrajectoryMaintenancePolicy::default(),
        },
    );
}

fn summaries(store: &TrajectoryStore) -> Vec<crate::TrajectorySummary> {
    store.list_summaries(None, Some("goose"), None, 20).unwrap()
}

fn read_snapshot(path: &Path) -> Connection {
    let reader = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    reader
        .execute_batch("BEGIN; SELECT COUNT(*) FROM messages;")
        .unwrap();
    reader
}

#[test]
fn configured_goose_source_imports_and_refreshes_committed_wal() {
    let fixture = Fixture::new();
    let (path, writer) = fixture.create_database("goose", "visible prompt");
    writer
        .execute_batch("UPDATE messages SET created_timestamp = 1785504601 WHERE id = 4;")
        .unwrap();
    let store = TrajectoryStore::new_with_path(&fixture.0.join("trajectories.db")).unwrap();
    let roots = vec![path.clone()];
    scan(&store, roots.clone());
    let first = summaries(&store).pop().unwrap();
    assert_eq!(first.num_steps, 2);
    assert_eq!(first.model_name.as_deref(), Some("fixture-model"));
    assert_eq!(first.total_prompt_tokens, Some(11));
    assert_eq!(first.total_completion_tokens, Some(3));
    let stored = store.get_atif_json(&first.session_id).unwrap().unwrap();
    assert!(!stored.contains("hidden context"));
    assert!(!stored.contains("hidden error"));
    let trajectory = agentsight_atif::validate_trajectory_str(&stored).unwrap();
    let tool = &trajectory.steps[1];
    assert_eq!(tool.tool_calls.as_ref().unwrap()[0].tool_call_id, "call-1");
    let result = &tool.observation.as_ref().unwrap().results[0];
    assert_eq!(result.source_call_id.as_deref(), Some("call-1"));
    assert_eq!(result.is_error(), Some(true));
    assert_eq!(tool.metrics.as_ref().unwrap().prompt_tokens, Some(11));
    let result_time =
        tool.tool_calls.as_ref().unwrap()[0].extra.as_ref().unwrap()["result_timestamp"].as_str();
    assert_eq!(first.end_time.as_deref(), result_time);
    assert_ne!(tool.timestamp.as_deref(), result_time);

    scan(&store, roots.clone());
    assert_eq!(summaries(&store)[0].collected_at_ns, first.collected_at_ns);
    let pinned = read_snapshot(&path);
    let original_db = std::fs::read(&path).unwrap();
    add_message(
        &writer,
        "assistant",
        json!([{"type":"error", "kind":"other", "message":"provider rejected resumed turn"}]),
        json!({"userVisible":true}),
    );
    writer
        .execute_batch("INSERT INTO usage_ledger VALUES ('session-1', 7, 5);")
        .unwrap();
    assert_eq!(std::fs::read(&path).unwrap(), original_db);
    scan(&store, roots);
    let resumed = summaries(&store).pop().unwrap();
    assert_eq!(resumed.session_id, first.session_id);
    assert_eq!(resumed.num_steps, 3);
    assert_eq!(resumed.total_prompt_tokens, Some(18));
    assert_eq!(resumed.total_completion_tokens, Some(8));
    let stored = store.get_atif_json(&resumed.session_id).unwrap().unwrap();
    assert!(stored.contains("provider rejected resumed turn"));
    assert_ne!(resumed.collected_at_ns, first.collected_at_ns);
    assert_eq!(std::fs::read(&path).unwrap(), original_db);
    assert_eq!(
        pinned
            .query_row("SELECT COUNT(*) FROM messages", [], |row| row
                .get::<_, i64>(0))
            .unwrap(),
        4
    );
}

#[test]
fn goose_keeps_same_ids_from_separate_databases_and_retries_invalid_updates() {
    let fixture = Fixture::new();
    let (first, writer) = fixture.create_database("first", "first prompt");
    let (second, _) = fixture.create_database("second", "second prompt");
    let store = TrajectoryStore::new_with_path(&fixture.0.join("trajectories.db")).unwrap();
    let roots = vec![first, second.parent().unwrap().to_path_buf()];
    scan(&store, roots.clone());
    let before = summaries(&store);
    assert_eq!(before.len(), 2);
    assert_ne!(before[0].session_id, before[1].session_id);
    assert!(before
        .iter()
        .any(|row| row.first_user_message.as_deref() == Some("first prompt")));
    assert!(before
        .iter()
        .any(|row| row.first_user_message.as_deref() == Some("second prompt")));

    writer
        .execute_batch("UPDATE messages SET content_json = 'invalid json' WHERE id = 1;")
        .unwrap();
    scan(&store, roots.clone());
    for row in &before {
        assert_eq!(
            summaries(&store)
                .iter()
                .find(|current| current.session_id == row.session_id)
                .unwrap()
                .collected_at_ns,
            row.collected_at_ns,
        );
    }
    writer
        .execute(
            "UPDATE messages SET content_json = ?1 WHERE id = 1",
            [json!([{"type":"text","text":"repaired prompt"}]).to_string()],
        )
        .unwrap();
    scan(&store, roots);
    assert_eq!(summaries(&store).len(), 2);
    assert!(summaries(&store)
        .iter()
        .any(|row| row.first_user_message.as_deref() == Some("repaired prompt")));
}

#[test]
fn goose_reopens_and_reimports_an_evicted_session_only_after_its_usage_changes() {
    let fixture = Fixture::new();
    let (source, writer) = fixture.create_database("goose", "example prompt");
    let roots = vec![source];
    let destination = fixture.0.join("trajectories.db");
    let store = TrajectoryStore::new_with_path(&destination).unwrap();
    scan(&store, roots.clone());
    let original = summaries(&store).pop().unwrap();
    drop(store);

    Connection::open(&destination)
        .unwrap()
        .execute("DELETE FROM collected_trajectories", [])
        .unwrap();
    let reopened = TrajectoryStore::new_with_path(&destination).unwrap();
    scan(&reopened, roots.clone());
    assert!(summaries(&reopened).is_empty());

    writer
        .execute("UPDATE usage_ledger SET input_tokens = 15", [])
        .unwrap();
    scan(&reopened, roots);
    let updated = summaries(&reopened).pop().unwrap();
    assert_eq!(updated.session_id, original.session_id);
    assert_eq!(updated.num_steps, original.num_steps);
    assert_eq!(updated.total_prompt_tokens, Some(15));
}
