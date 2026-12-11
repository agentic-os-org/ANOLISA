//! Concurrent mem_edit / mem_append / mem_write / memory_task_save through
//! independent MCP server processes sharing one store. Each call must either take effect or
//! fail; none may report success and then be silently overwritten.

#[allow(dead_code)] // not every harness helper is used here
#[path = "common/mod.rs"]
mod common;

use common::McpAgent;
use serde_json::json;

const ENV: &[(&str, &str)] = &[
    ("MEMORY_INDEX_ENABLED", "false"),
    ("MEMORY_CONSOLIDATION_ENABLED", "false"),
    ("MEMORY_CGROUP_ENABLED", "false"),
];
const ROUNDS: usize = 30;

fn body() -> String {
    (0..40)
        .map(|n| format!("line-{n:02} value=old\n"))
        .collect()
}

fn edit_a(path: &str) -> serde_json::Value {
    json!({"path": path, "old_str": "line-03 value=old", "new_str": "line-03 value=NEW-A"})
}

#[tokio::test]
async fn two_servers_edit_one_file_keep_both_edits() {
    let tmp = tempfile::tempdir().unwrap();
    let mut a = McpAgent::spawn(tmp.path(), ENV).await;
    let mut b = McpAgent::spawn(tmp.path(), ENV).await;
    let root = tmp.path().join("user-tester");
    for round in 0..ROUNDS {
        let path = format!("notes/edit{round}.md");
        a.call("mem_write", json!({"path": path, "content": body()}))
            .await;
        let (ra, rb) = tokio::join!(
            a.call("mem_edit", edit_a(&path)),
            b.call(
                "mem_edit",
                json!({"path": path, "old_str": "line-37 value=old", "new_str": "line-37 value=NEW-B"})
            ),
        );
        assert_eq!(ra, format!("edited {path}"));
        assert_eq!(rb, format!("edited {path}"));
        let fin = std::fs::read_to_string(root.join(&path)).unwrap();
        assert!(
            fin.contains("line-03 value=NEW-A") && fin.contains("line-37 value=NEW-B"),
            "round {round}: a reported edit was lost:\n{fin}"
        );
    }
    a.cleanup().await;
    b.cleanup().await;
}

#[tokio::test]
async fn two_servers_append_or_overwrite_during_edit_is_not_lost() {
    let tmp = tempfile::tempdir().unwrap();
    let mut a = McpAgent::spawn(tmp.path(), ENV).await;
    let mut b = McpAgent::spawn(tmp.path(), ENV).await;
    let root = tmp.path().join("user-tester");
    for round in 0..ROUNDS {
        let path = format!("notes/append{round}.md");
        a.call("mem_write", json!({"path": path, "content": body()}))
            .await;
        let (ra, _) = tokio::join!(
            a.call("mem_edit", edit_a(&path)),
            b.call(
                "mem_append",
                json!({"path": path, "content": "APPENDED-B\n"})
            ),
        );
        assert_eq!(ra, format!("edited {path}"));
        let fin = std::fs::read_to_string(root.join(&path)).unwrap();
        assert!(
            fin.contains("line-03 value=NEW-A") && fin.ends_with("APPENDED-B\n"),
            "round {round}: edit or append was lost:\n{fin}"
        );

        let path = format!("notes/overwrite{round}.md");
        a.call("mem_write", json!({"path": path, "content": body()}))
            .await;
        tokio::join!(
            a.call("mem_edit", edit_a(&path)),
            b.call(
                "mem_write",
                json!({"path": path, "content": "REPLACED-B\n", "overwrite": true})
            ),
        );
        // Either order is fine: an edit after the overwrite finds no match.
        // The edited old body must not replace the overwrite.
        let fin = std::fs::read_to_string(root.join(&path)).unwrap();
        assert_eq!(fin, "REPLACED-B\n", "round {round}: the overwrite was lost");
    }
    a.cleanup().await;
    b.cleanup().await;
}

#[tokio::test]
async fn two_servers_update_one_task_keep_both_fields() {
    let tmp = tempfile::tempdir().unwrap();
    let mut a = McpAgent::spawn(tmp.path(), ENV).await;
    let mut b = McpAgent::spawn(tmp.path(), ENV).await;
    for round in 0..ROUNDS {
        let id = format!("task-{round}");
        a.call("memory_task_save", json!({"title": "t", "id": id}))
            .await;
        tokio::join!(
            a.call(
                "memory_task_save",
                json!({"title": "", "id": id, "decisions": ["decision-A"]})
            ),
            b.call(
                "memory_task_save",
                json!({"title": "", "id": id, "next_steps": ["next-step-B"]})
            ),
        );
        let task = a.call("memory_task_resume", json!({"id": id})).await;
        assert!(
            task.contains("decision-A") && task.contains("next-step-B"),
            "round {round}: a task update was lost:\n{task}"
        );
    }
    a.cleanup().await;
    b.cleanup().await;
}
