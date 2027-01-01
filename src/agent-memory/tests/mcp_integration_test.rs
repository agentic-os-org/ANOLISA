//! End-to-end MCP protocol tests.
//!
//! Spawns the binary, performs the JSON-RPC handshake, and verifies that
//! the 10 Tier A tools are exposed and behave correctly over stdio.

use std::process::Stdio;
use std::time::Duration;

use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{ChildStdin, Command};
use tokio::time::timeout;

const EXPECTED_TOOLS: &[&str] = &[
    "mem_read",
    "mem_write",
    "mem_append",
    "mem_edit",
    "mem_list",
    "mem_grep",
    "mem_diff",
    "mem_mkdir",
    "mem_remove",
    "mem_promote",
    "mem_session_log",
    "memory_search",
    "memory_observe",
    "memory_capture",
    "memory_get_context",
    "memory_sessions",
    "memory_timeline",
    "memory_summary",
    "memory_session_context",
    "mem_dream",
    "mem_index_refresh",
    "mem_snapshot",
    "mem_snapshot_list",
    "mem_snapshot_restore",
    "mem_log",
    "mem_revert",
    "mem_consolidate",
    "mem_compact",
    "memory_task_save",
    "memory_task_resume",
    "memory_task_list",
    "memory_task_close",
    "mem_export",
    "mem_import",
    "memory_about",
    "memory_forget",
    "memory_auto_created",
    "memory_consent",
];

async fn spawn_with_dir(
    data_dir: &std::path::Path,
) -> (
    tokio::process::Child,
    tokio::io::Lines<BufReader<tokio::process::ChildStdout>>,
    ChildStdin,
) {
    let binary = env!("CARGO_BIN_EXE_agent-memory");
    // Pin a per-test session dir so concurrent tests don't fight over
    // /run/anolisa/sessions/.
    let session_dir = data_dir.join("__sessions__");
    let mut child = Command::new(binary)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .env("MEMORY_BASE_DIR", data_dir)
        .env("MEMORY_SESSION_DIR", &session_dir)
        .env("MEMORY_MOUNT_STRATEGY", "userland")
        .env("USER_ID", "tester")
        // Hermeticity: seal off ~/.anolisa/memory.toml leaks (see
        // McpAgent::spawn in tests/common/mod.rs for the full rationale).
        // Tests needing git/embedding use spawn_with_env to override these.
        .env("MEMORY_EMBEDDING_BACKEND", "none")
        .env("MEMORY_GIT_ENABLED", "false")
        .spawn()
        .expect("failed to spawn MCP server");

    let stdout = child.stdout.take().unwrap();
    let stdin = child.stdin.take().unwrap();
    let reader = BufReader::new(stdout).lines();
    (child, reader, stdin)
}

async fn send(stdin: &mut ChildStdin, msg: &Value) {
    let payload = serde_json::to_string(msg).unwrap();
    stdin.write_all(payload.as_bytes()).await.unwrap();
    stdin.write_all(b"\n").await.unwrap();
    stdin.flush().await.unwrap();
}

async fn recv(reader: &mut tokio::io::Lines<BufReader<tokio::process::ChildStdout>>) -> Value {
    let line = timeout(Duration::from_secs(10), reader.next_line())
        .await
        .expect("timeout")
        .expect("io")
        .expect("eof");
    serde_json::from_str(&line).expect("invalid JSON")
}

async fn handshake(
    reader: &mut tokio::io::Lines<BufReader<tokio::process::ChildStdout>>,
    stdin: &mut ChildStdin,
) {
    let init = json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "integration-test", "version": "1.0.0"}
        }
    });
    send(stdin, &init).await;
    let _ = recv(reader).await;

    let initialized = json!({"jsonrpc": "2.0", "method": "notifications/initialized"});
    send(stdin, &initialized).await;
}

async fn call_tool(
    reader: &mut tokio::io::Lines<BufReader<tokio::process::ChildStdout>>,
    stdin: &mut ChildStdin,
    id: u64,
    name: &str,
    args: Value,
) -> Value {
    let req = json!({
        "jsonrpc": "2.0",
        "id": id,
        "method": "tools/call",
        "params": {"name": name, "arguments": args}
    });
    send(stdin, &req).await;
    recv(reader).await
}

fn extract_text(resp: &Value) -> String {
    resp["result"]["content"]
        .as_array()
        .and_then(|a| a.first())
        .and_then(|i| i["text"].as_str())
        .unwrap_or("")
        .to_string()
}

#[tokio::test]
async fn import_overwrite_replaces_markdown_file_ancestors_with_directories() {
    let source = tempfile::tempdir().unwrap();
    let (mut source_child, mut source_reader, mut source_stdin) =
        spawn_with_dir(source.path()).await;
    handshake(&mut source_reader, &mut source_stdin).await;
    let source_root = source.path().join("user-tester");
    for path in ["notes/old.md/new.md", "tasks/old.md/deep/new.md"] {
        let file = source_root.join(path);
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::fs::write(file, "NEW\n").unwrap();
    }
    let exported = call_tool(
        &mut source_reader,
        &mut source_stdin,
        2,
        "mem_export",
        json!({}),
    )
    .await;
    source_child.kill().await.unwrap();
    source_child.wait().await.unwrap();
    assert_ne!(exported["result"]["isError"], true, "{exported}");

    let target = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(target.path()).await;
    handshake(&mut reader, &mut stdin).await;
    let root = target.path().join("user-tester");
    for path in ["notes/old.md", "tasks/old.md", "notes/keep.md"] {
        let file = root.join(path);
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::fs::write(file, "ORIGINAL\n").unwrap();
    }
    let preview = call_tool(
        &mut reader,
        &mut stdin,
        2,
        "mem_import",
        json!({
            "json_data": extract_text(&exported), "strategy": "overwrite", "dry_run": true
        }),
    )
    .await;
    let old_after_preview = std::fs::read(root.join("notes/old.md"));
    let imported = call_tool(
        &mut reader,
        &mut stdin,
        3,
        "mem_import",
        json!({"json_data": extract_text(&exported), "strategy": "overwrite"}),
    )
    .await;
    child.kill().await.unwrap();
    child.wait().await.unwrap();

    assert!(extract_text(&preview).contains("0 errors"), "{preview}");
    assert_eq!(old_after_preview.unwrap(), b"ORIGINAL\n");
    let text = extract_text(&imported);
    assert!(text.contains("3 imported"), "{imported}");
    assert!(text.contains("0 errors"), "{imported}");
    assert!(text.contains("Backup:"), "{imported}");
    for path in ["notes/old.md/new.md", "tasks/old.md/deep/new.md"] {
        assert_eq!(std::fs::read(root.join(path)).unwrap(), b"NEW\n");
    }
    assert!(!root.join("notes/keep.md").exists());
}

#[tokio::test]
async fn import_overwrite_preserves_old_memories_on_invalid_tasks_and_backup_failure() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;
    let root = tmp.path().join("user-tester");
    std::fs::create_dir_all(root.join("notes")).unwrap();
    std::fs::write(root.join("notes/keep.md"), "ORIGINAL\n").unwrap();
    let mut archive = json!({
        "version": "1.0", "format": "anolisa-memory-archive",
        "exported_at": "2026-11-11T00:00:00Z", "agent_id": "tester", "user_id": "tester",
        "total_memories": 2,
        "memories": [{"path": "notes/legal.md", "frontmatter": {}, "content": "NEW\n"}],
        "tasks": [{"path": "../escape.md", "frontmatter": {}, "content": "invalid"}],
        "stats": {"by_category": {}, "by_source": {}, "total_bytes": 0}
    });
    let mixed = call_tool(
        &mut reader,
        &mut stdin,
        2,
        "mem_import",
        json!({"json_data": archive.to_string(), "strategy": "overwrite"}),
    )
    .await;
    let original_after_mixed = std::fs::read(root.join("notes/keep.md"));
    let legal_after_mixed = std::fs::read(root.join("notes/legal.md"));

    archive["tasks"] = json!([]);
    archive["total_memories"] = json!(1);
    std::fs::write(root.join("notes/invalid-utf8.md"), b"\xff").unwrap();
    let failed_backup = call_tool(
        &mut reader,
        &mut stdin,
        3,
        "mem_import",
        json!({"json_data": archive.to_string(), "strategy": "overwrite"}),
    )
    .await;
    child.kill().await.unwrap();

    let text = extract_text(&mixed);
    assert!(text.contains("1 imported"), "{text}");
    assert!(text.contains("1 errors"), "{text}");
    assert!(text.contains("../escape.md"), "{text}");
    assert_eq!(original_after_mixed.unwrap(), b"ORIGINAL\n");
    assert_eq!(legal_after_mixed.unwrap(), b"NEW\n");
    assert_eq!(failed_backup["result"]["isError"], true, "{failed_backup}");
    assert!(extract_text(&failed_backup).contains("backup"));
    assert_eq!(
        std::fs::read(root.join("notes/keep.md")).unwrap(),
        b"ORIGINAL\n"
    );
    assert_eq!(
        std::fs::read(root.join("notes/invalid-utf8.md")).unwrap(),
        b"\xff"
    );
}

#[tokio::test]
async fn lists_ten_tier_a_tools() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;

    let req = json!({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}});
    send(&mut stdin, &req).await;
    let resp = recv(&mut reader).await;
    assert_eq!(resp["id"], 2);

    let tools = resp["result"]["tools"].as_array().unwrap();
    let names: Vec<&str> = tools.iter().map(|t| t["name"].as_str().unwrap()).collect();
    assert_eq!(
        tools.len(),
        EXPECTED_TOOLS.len(),
        "Expected {} tools, got {}: {:?}",
        EXPECTED_TOOLS.len(),
        tools.len(),
        names
    );
    for expected in EXPECTED_TOOLS {
        assert!(
            names.contains(expected),
            "tool {expected} missing in {names:?}"
        );
    }

    drop(stdin);
    let _ = child.kill().await;
}

#[tokio::test]
async fn grep_returns_matches_after_invalid_utf8_over_mcp() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;
    let notes = tmp.path().join("user-tester/notes");
    std::fs::create_dir_all(&notes).unwrap();
    std::fs::write(
        notes.join("mixed.md"),
        b"alpha first\n\xff\xfe alpha bad\nomega last\n",
    )
    .unwrap();

    let resp = call_tool(
        &mut reader,
        &mut stdin,
        2,
        "mem_grep",
        json!({"pattern": "alpha|omega", "dir": "notes"}),
    )
    .await;
    drop(stdin);
    let _ = child.kill().await;

    assert_ne!(resp["result"]["isError"], true, "{resp}");
    let hits: Value = serde_json::from_str(&extract_text(&resp)).unwrap();
    assert_eq!(
        hits,
        json!([
            {"path": "notes/mixed.md", "line": 1, "text": "alpha first"},
            {"path": "notes/mixed.md", "line": 3, "text": "omega last"}
        ])
    );
}

#[tokio::test]
async fn search_reports_index_failure_and_recovers_without_file_changes() {
    for startup in [false, true] {
        let tmp = tempfile::tempdir().unwrap();
        let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
        handshake(&mut reader, &mut stdin).await;
        let mount = tmp.path().join("user-tester");
        let conn = rusqlite::Connection::open(mount.join(".anolisa/index/bm25.db")).unwrap();
        conn.execute_batch(
            "CREATE TRIGGER fail_note BEFORE INSERT ON files
             WHEN NEW.path = 'missed.md'
             BEGIN SELECT RAISE(ABORT, 'controlled index failure'); END;",
        )
        .unwrap();
        if startup {
            child.kill().await.unwrap();
            child.wait().await.unwrap();
        }
        std::fs::write(mount.join("missed.md"), "quartzretry").unwrap();
        if startup {
            (child, reader, stdin) = spawn_with_dir(tmp.path()).await;
            handshake(&mut reader, &mut stdin).await;
        }

        let mut id = 10;
        let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
        loop {
            id += 1;
            let response = call_tool(
                &mut reader,
                &mut stdin,
                id,
                "memory_search",
                json!({"query": "quartzretry", "mode": "bm25"}),
            )
            .await;
            if response["result"]["isError"] == true {
                let text = extract_text(&response);
                assert!(text.contains("index is incomplete"), "{response}");
                assert!(text.contains("mem_grep"), "{response}");
                break;
            }
            assert!(
                tokio::time::Instant::now() < deadline,
                "failure was hidden: {response}"
            );
            tokio::time::sleep(Duration::from_millis(20)).await;
        }

        // The first retry must not clear the incomplete signal while the file still fails.
        tokio::time::sleep(Duration::from_millis(1200)).await;
        id += 1;
        let response = call_tool(
            &mut reader,
            &mut stdin,
            id,
            "memory_search",
            json!({"query": "quartzretry", "mode": "hybrid"}),
        )
        .await;
        assert_eq!(response["result"]["isError"], true, "{response}");
        id += 1;
        let read = call_tool(
            &mut reader,
            &mut stdin,
            id,
            "mem_read",
            json!({"path": "missed.md"}),
        )
        .await;
        assert_ne!(read["result"]["isError"], true, "{read}");
        assert!(extract_text(&read).contains("quartzretry"));

        // Changing the internal DB does not generate a watched filesystem event.
        conn.execute_batch("DROP TRIGGER fail_note").unwrap();
        let deadline = tokio::time::Instant::now() + Duration::from_secs(10);
        loop {
            id += 1;
            let response = call_tool(
                &mut reader,
                &mut stdin,
                id,
                "memory_search",
                json!({"query": "quartzretry", "mode": "bm25"}),
            )
            .await;
            if response["result"]["isError"] != true {
                let hits: Value = serde_json::from_str(&extract_text(&response)).unwrap();
                assert_eq!(hits[0]["path"], "missed.md", "{response}");
                break;
            }
            assert!(
                tokio::time::Instant::now() < deadline,
                "retry did not recover: {response}"
            );
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        child.kill().await.unwrap();
        child.wait().await.unwrap();
    }
}

#[tokio::test]
async fn write_read_grep_workflow() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;

    // Write
    let resp = call_tool(
        &mut reader,
        &mut stdin,
        10,
        "mem_write",
        json!({"path": "notes/hello.md", "content": "hello world\nbye world\n"}),
    )
    .await;
    let text = extract_text(&resp);
    assert!(text.contains("wrote"), "got: {text}");

    // Read back
    let resp = call_tool(
        &mut reader,
        &mut stdin,
        11,
        "mem_read",
        json!({"path": "notes/hello.md"}),
    )
    .await;
    assert_eq!(extract_text(&resp), "hello world\nbye world\n");

    // Grep
    let resp = call_tool(
        &mut reader,
        &mut stdin,
        12,
        "mem_grep",
        json!({"pattern": "hello"}),
    )
    .await;
    let text = extract_text(&resp);
    let hits: Value = serde_json::from_str(&text).expect("grep returns JSON array");
    assert_eq!(hits.as_array().unwrap().len(), 1);
    assert_eq!(hits[0]["path"], "notes/hello.md");
    assert_eq!(hits[0]["line"], 1);

    // List
    let resp = call_tool(
        &mut reader,
        &mut stdin,
        13,
        "mem_list",
        json!({"recursive": true}),
    )
    .await;
    let text = extract_text(&resp);
    let entries: Value = serde_json::from_str(&text).expect("list returns JSON array");
    let paths: Vec<&str> = entries
        .as_array()
        .unwrap()
        .iter()
        .map(|e| e["path"].as_str().unwrap())
        .collect();
    assert!(paths.contains(&"notes/hello.md"));
    assert!(paths.contains(&"README.md"));

    drop(stdin);
    let _ = child.kill().await;
}

#[tokio::test]
async fn edit_and_diff_workflow() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;

    call_tool(
        &mut reader,
        &mut stdin,
        20,
        "mem_write",
        json!({"path": "v1.md", "content": "title: hello\nbody: a"}),
    )
    .await;
    call_tool(
        &mut reader,
        &mut stdin,
        21,
        "mem_write",
        json!({"path": "v2.md", "content": "title: hello\nbody: a"}),
    )
    .await;

    // Edit v2
    let resp = call_tool(
        &mut reader,
        &mut stdin,
        22,
        "mem_edit",
        json!({"path": "v2.md", "old_str": "body: a", "new_str": "body: b"}),
    )
    .await;
    assert!(extract_text(&resp).contains("edited"));

    // Diff
    let resp = call_tool(
        &mut reader,
        &mut stdin,
        23,
        "mem_diff",
        json!({"path1": "v1.md", "path2": "v2.md"}),
    )
    .await;
    let text = extract_text(&resp);
    assert!(text.contains("--- v1.md"));
    assert!(text.contains("+++ v2.md"));
    assert!(text.contains("body: b"));
    let patch =
        diffy::Patch::from_str(&text).expect("MCP mem_diff must return a valid unified patch");
    assert_eq!(
        diffy::apply("title: hello\nbody: a", &patch).unwrap(),
        "title: hello\nbody: b"
    );

    drop(stdin);
    let _ = child.kill().await;
}

#[tokio::test]
async fn session_log_records_tool_calls() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;

    call_tool(
        &mut reader,
        &mut stdin,
        40,
        "mem_write",
        json!({"path": "a.md", "content": "hello"}),
    )
    .await;

    let resp = call_tool(&mut reader, &mut stdin, 41, "mem_session_log", json!({})).await;
    let text = extract_text(&resp);
    assert!(
        text.contains("mem_write"),
        "session log missing write: {text}"
    );
    assert!(
        text.contains("\"path\":\"a.md\""),
        "session log missing path: {text}"
    );

    drop(stdin);
    let _ = child.kill().await;
}

#[tokio::test]
async fn promote_round_trip_from_scratch_to_store() {
    let tmp = tempfile::tempdir().unwrap();
    // Pre-create a file in the scratch dir of the not-yet-spawned session.
    // Use a fixed sid so we know where scratch lives.
    let sessions_root = tmp.path().join("__sessions__");
    let scratch = sessions_root.join("ses_promote_test").join("scratch");
    std::fs::create_dir_all(&scratch).unwrap();
    std::fs::write(scratch.join("draft.md"), "promoted content").unwrap();

    let binary = env!("CARGO_BIN_EXE_agent-memory");
    let mut child = Command::new(binary)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .env("MEMORY_BASE_DIR", tmp.path())
        .env("MEMORY_SESSION_DIR", &sessions_root)
        .env("MEMORY_SESSION_ID", "ses_promote_test")
        .env("MEMORY_MOUNT_STRATEGY", "userland")
        .env("USER_ID", "tester")
        // Hermeticity: seal ~/.anolisa/memory.toml leaks (see
        // McpAgent::spawn in tests/common/mod.rs).
        .env("MEMORY_EMBEDDING_BACKEND", "none")
        .env("MEMORY_GIT_ENABLED", "false")
        .spawn()
        .expect("spawn");

    let stdout = child.stdout.take().unwrap();
    let mut stdin = child.stdin.take().unwrap();
    let mut reader = BufReader::new(stdout).lines();

    handshake(&mut reader, &mut stdin).await;

    let resp = call_tool(
        &mut reader,
        &mut stdin,
        50,
        "mem_promote",
        json!({"session_path": "draft.md", "store_path": "imported.md"}),
    )
    .await;
    let text = extract_text(&resp);
    assert!(text.contains("promoted"), "got: {text}");

    let resp = call_tool(
        &mut reader,
        &mut stdin,
        51,
        "mem_read",
        json!({"path": "imported.md"}),
    )
    .await;
    assert_eq!(extract_text(&resp), "promoted content");

    drop(stdin);
    let _ = child.kill().await;
}

#[tokio::test]
async fn sandbox_blocks_escape() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;

    let resp = call_tool(
        &mut reader,
        &mut stdin,
        30,
        "mem_read",
        json!({"path": "../../etc/passwd"}),
    )
    .await;
    let text = extract_text(&resp);
    assert!(
        text.to_lowercase().contains("outside"),
        "expected sandbox error, got: {text}"
    );

    let resp = call_tool(
        &mut reader,
        &mut stdin,
        31,
        "mem_write",
        json!({"path": ".anolisa/audit.log", "content": "x"}),
    )
    .await;
    let text = extract_text(&resp);
    assert!(
        text.contains("meta") || text.contains(".anolisa"),
        "expected meta-dir error, got: {text}"
    );

    drop(stdin);
    let _ = child.kill().await;
}

// -----------------------------------------------------------------------
// Tier B / Tier C tools — JSON-RPC end-to-end coverage.
//
// These tests close a gap surfaced by code review: every Tier B/C tool
// was already listed in EXPECTED_TOOLS so `tools/list` returned them,
// but no integration test actually drove a `tools/call` against them —
// rmcp tool_box registration, JSON Schema deserialization and the
// audit/git/snapshot side-effects were therefore only covered by the
// in-process tier_b_test / snapshot_test / git_test paths.
// -----------------------------------------------------------------------

/// Spawn the server with the given extra env vars in addition to the
/// shared defaults from `spawn_with_dir`. Used for git/snapshot tests
/// that need to flip non-default config knobs.
async fn spawn_with_env(
    data_dir: &std::path::Path,
    extra_env: &[(&str, &str)],
) -> (
    tokio::process::Child,
    tokio::io::Lines<BufReader<tokio::process::ChildStdout>>,
    ChildStdin,
) {
    let binary = env!("CARGO_BIN_EXE_agent-memory");
    let session_dir = data_dir.join("__sessions__");
    let mut cmd = Command::new(binary);
    cmd.stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .env("MEMORY_BASE_DIR", data_dir)
        .env("MEMORY_SESSION_DIR", &session_dir)
        .env("MEMORY_MOUNT_STRATEGY", "userland")
        .env("USER_ID", "tester")
        // Hermeticity defaults (see McpAgent::spawn in tests/common/mod.rs);
        // extra_env below overrides these, so git/embedding tests flip them
        // back on by passing the matching MEMORY_* var.
        .env("MEMORY_EMBEDDING_BACKEND", "none")
        .env("MEMORY_GIT_ENABLED", "false");
    for (k, v) in extra_env {
        cmd.env(k, v);
    }
    let mut child = cmd.spawn().expect("failed to spawn MCP server");
    let stdout = child.stdout.take().unwrap();
    let stdin = child.stdin.take().unwrap();
    let reader = BufReader::new(stdout).lines();
    (child, reader, stdin)
}

#[tokio::test]
async fn malformed_agent_scope_is_not_an_omitted_mcp_argument() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) =
        spawn_with_env(tmp.path(), &[("MEMORY_INDEX_ENABLED", "true")]).await;
    handshake(&mut reader, &mut stdin).await;
    let omitted = call_tool(
        &mut reader,
        &mut stdin,
        2,
        "memory_search",
        json!({"query":"private"}),
    )
    .await;
    assert_ne!(omitted["result"]["isError"], true, "{omitted}");
    for (id, bad) in [(3, ""), (4, "isolated"), (5, " isolated:alpha")] {
        let reply = call_tool(
            &mut reader,
            &mut stdin,
            id,
            "memory_search",
            json!({"query":"private", "agent_scope":bad}),
        )
        .await;
        assert_eq!(reply["result"]["isError"], true, "{reply}");
        assert!(extract_text(&reply).contains("agent_scope"), "{reply}");
    }
    drop(stdin);
    assert!(child.wait().await.unwrap().success());
}

#[tokio::test]
async fn literal_search_recalls_saved_filenames_via_mcp() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;
    let saved = call_tool(
        &mut reader,
        &mut stdin,
        100,
        "mem_write",
        json!({
            "path": "notes/deployment.md",
            "content": "deploymentmarker config.toml example.com v1.2.3 NOT NULL"
        }),
    )
    .await;

    // Wait for a plain keyword to prove the file is indexed before testing
    // syntax-sensitive text. This separates query failures from watcher lag.
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    let mut request_id = 101;
    let indexed = loop {
        let response = call_tool(
            &mut reader,
            &mut stdin,
            request_id,
            "memory_search",
            json!({"query": "deploymentmarker", "top_k": 5}),
        )
        .await;
        request_id += 1;
        if extract_text(&response).contains("notes/deployment.md") {
            break true;
        }
        if tokio::time::Instant::now() >= deadline {
            break false;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    };

    let mut responses = Vec::new();
    for query in [
        "config.toml",
        "example.com",
        "v1.2.3",
        "deploymentmarker NOT",
    ] {
        let response = call_tool(
            &mut reader,
            &mut stdin,
            request_id,
            "memory_search",
            json!({"query": query, "top_k": 5}),
        )
        .await;
        request_id += 1;
        responses.push((query, response));
    }
    let _ = child.kill().await;
    let _ = child.wait().await;

    assert!(extract_text(&saved).contains("wrote"), "{saved}");
    assert!(indexed, "control keyword must confirm indexing completed");
    for (query, response) in responses {
        assert_ne!(response["result"]["isError"], true, "{response}");
        let hits: Value = serde_json::from_str(&extract_text(&response)).unwrap();
        // The server also indexes a seeded README, whose wording may match.
        // Exact result sets and all-terms precedence are covered by store tests.
        assert!(
            hits.as_array()
                .unwrap()
                .iter()
                .any(|hit| hit["path"] == "notes/deployment.md"),
            "query {query:?} must recall the saved note: {response}"
        );
    }
}

#[tokio::test]
async fn tier_b_observe_search_and_context_via_mcp() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;

    // Seed two files via mem_write — the index worker will pick them up.
    call_tool(
        &mut reader,
        &mut stdin,
        100,
        "mem_write",
        json!({"path": "notes/alpha.md", "content": "alpha refers to ownership in rust"}),
    )
    .await;
    call_tool(
        &mut reader,
        &mut stdin,
        101,
        "mem_write",
        json!({"path": "notes/beta.md", "content": "beta describes python gc"}),
    )
    .await;

    // memory_observe: writes notes/observed/<ulid>.md via the OS path.
    let resp = call_tool(
        &mut reader,
        &mut stdin,
        102,
        "memory_observe",
        json!({"content": "looked at gamma today", "hint": "research"}),
    )
    .await;
    let observed_path = extract_text(&resp);
    assert!(
        observed_path.contains("notes/observed/") && observed_path.contains(".md"),
        "memory_observe should return a notes/observed/<ulid>.md path, got: {observed_path}"
    );

    // Give the inotify watcher a debounce window to flush new writes
    // into the FTS index. 200ms debounce + slack.
    tokio::time::sleep(Duration::from_millis(500)).await;

    // memory_search: BM25 lookup for "ownership" must surface notes/alpha.md.
    let resp = call_tool(
        &mut reader,
        &mut stdin,
        103,
        "memory_search",
        json!({"query": "ownership", "top_k": 5}),
    )
    .await;
    let text = extract_text(&resp);
    let hits: Value = serde_json::from_str(&text).expect("memory_search returns JSON array");
    let paths: Vec<&str> = hits
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|h| h["path"].as_str())
        .collect();
    assert!(
        paths.contains(&"notes/alpha.md"),
        "expected notes/alpha.md in {paths:?}"
    );

    // memory_get_context: returns a markdown preview of recent files
    // ordered by mtime desc. With 3 files seeded above it must be non-empty.
    let resp = call_tool(
        &mut reader,
        &mut stdin,
        104,
        "memory_get_context",
        json!({"max_tokens": 200}),
    )
    .await;
    let text = extract_text(&resp);
    assert!(!text.is_empty(), "memory_get_context returned empty");
    assert!(
        text.contains("alpha") || text.contains("beta") || text.contains("gamma"),
        "expected one of the seeded body snippets in preview: {text}"
    );

    drop(stdin);
    let _ = child.kill().await;
}

#[tokio::test]
async fn tier_c_snapshot_create_list_restore_via_mcp() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;

    // Seed a file.
    call_tool(
        &mut reader,
        &mut stdin,
        200,
        "mem_write",
        json!({"path": "doc.md", "content": "version-1"}),
    )
    .await;

    // mem_snapshot: returns JSON with id field.
    let resp = call_tool(
        &mut reader,
        &mut stdin,
        201,
        "mem_snapshot",
        json!({"name": "before-rewrite"}),
    )
    .await;
    let snap_text = extract_text(&resp);
    let snap_json: Value = serde_json::from_str(&snap_text)
        .expect("mem_snapshot should return JSON, got: {snap_text}");
    let snap_id = snap_json["id"].as_str().unwrap();
    assert!(
        snap_id.starts_with("snap_"),
        "mem_snapshot id should be snap_<ulid>, got: {snap_id}"
    );

    // mem_snapshot_list: the new snapshot must appear.
    let resp = call_tool(&mut reader, &mut stdin, 202, "mem_snapshot_list", json!({})).await;
    let listing_text = extract_text(&resp);
    assert!(
        listing_text.contains(snap_id),
        "snapshot list missing {snap_id}: {listing_text}"
    );

    // Mutate the file post-snapshot.
    call_tool(
        &mut reader,
        &mut stdin,
        203,
        "mem_write",
        json!({"path": "doc.md", "content": "version-2", "overwrite": true}),
    )
    .await;

    // mem_snapshot_restore: rolls doc.md back to version-1.
    call_tool(
        &mut reader,
        &mut stdin,
        204,
        "mem_snapshot_restore",
        json!({"id": snap_id}),
    )
    .await;

    let resp = call_tool(
        &mut reader,
        &mut stdin,
        205,
        "mem_read",
        json!({"path": "doc.md"}),
    )
    .await;
    assert_eq!(
        extract_text(&resp),
        "version-1",
        "restore should have rolled doc.md back to version-1"
    );

    drop(stdin);
    let _ = child.kill().await;
}

#[tokio::test]
async fn tier_c_git_log_and_revert_via_mcp() {
    let tmp = tempfile::tempdir().unwrap();
    // Enable git versioning + auto-commit explicitly; default is off so
    // pre-existing mounts don't grow a .git dir silently.
    let (mut child, mut reader, mut stdin) = spawn_with_env(
        tmp.path(),
        &[
            ("MEMORY_GIT_ENABLED", "true"),
            ("MEMORY_GIT_AUTO_COMMIT", "true"),
        ],
    )
    .await;
    handshake(&mut reader, &mut stdin).await;

    // Two distinct writes → two auto-commits (skipping empty trees, but
    // these change content so both produce real commits).
    call_tool(
        &mut reader,
        &mut stdin,
        300,
        "mem_write",
        json!({"path": "page.md", "content": "v1"}),
    )
    .await;
    call_tool(
        &mut reader,
        &mut stdin,
        301,
        "mem_write",
        json!({"path": "page.md", "content": "v2", "overwrite": true}),
    )
    .await;

    // mem_log must surface at least the two writes (the initial repo seed
    // may or may not touch page.md depending on init order).
    let resp = call_tool(
        &mut reader,
        &mut stdin,
        302,
        "mem_log",
        json!({"limit": 10, "path": "page.md"}),
    )
    .await;
    let text = extract_text(&resp);
    let entries: Value = serde_json::from_str(&text).expect("mem_log returns JSON array");
    let arr = entries.as_array().unwrap();
    assert!(
        arr.len() >= 2,
        "expected at least 2 commits touching page.md, got {}: {text}",
        arr.len()
    );

    // mem_revert: with auto_commit=true every write is automatically committed,
    // so revert restores to HEAD content. Write v3, let it auto-commit, then
    // revert — the file should stay at v3 (revert of HEAD = same).
    call_tool(
        &mut reader,
        &mut stdin,
        303,
        "mem_write",
        json!({"path": "page.md", "content": "v3", "overwrite": true}),
    )
    .await;
    tokio::time::sleep(Duration::from_millis(200)).await;
    call_tool(
        &mut reader,
        &mut stdin,
        304,
        "mem_revert",
        json!({"path": "page.md"}),
    )
    .await;

    let resp = call_tool(
        &mut reader,
        &mut stdin,
        305,
        "mem_read",
        json!({"path": "page.md"}),
    )
    .await;
    // Revert restores page.md to HEAD (which auto-committed v3).
    let body = extract_text(&resp);
    assert!(
        body.contains("v3"),
        "revert should restore HEAD content: {body}"
    );

    drop(stdin);
    let _ = child.kill().await;
}

#[tokio::test]
async fn mem_export_returns_ama_json() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;

    // Write a memory first
    call_tool(
        &mut reader,
        &mut stdin,
        100,
        "mem_write",
        json!({"path": "export-test.md", "content": "export test content"}),
    )
    .await;

    // Export
    let resp = call_tool(&mut reader, &mut stdin, 200, "mem_export", json!({})).await;
    let text = extract_text(&resp);
    assert!(
        text.contains("anolisa-memory-archive"),
        "export should return AMA JSON: {text}"
    );
    assert!(
        text.contains("export-test.md"),
        "export should include written file: {text}"
    );

    drop(stdin);
    let _ = child.kill().await;
}

#[tokio::test]
async fn auto_capture_consent_changes_apply_to_the_same_mcp_connection() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;
    let consent = call_tool(
        &mut reader,
        &mut stdin,
        900,
        "memory_consent",
        json!({"action": "deny", "scope": "capture"}),
    )
    .await;
    assert!(extract_text(&consent).contains("deny"));
    let denied = call_tool(
        &mut reader,
        &mut stdin,
        901,
        "memory_capture",
        json!({"content": "Important automatic preference"}),
    )
    .await;
    assert_eq!(
        extract_text(&denied),
        "automatic capture skipped by consent"
    );
    let consent = call_tool(
        &mut reader,
        &mut stdin,
        902,
        "memory_consent",
        json!({"action": "allow", "scope": "capture"}),
    )
    .await;
    assert!(extract_text(&consent).contains("allow"));
    let allowed = call_tool(
        &mut reader,
        &mut stdin,
        903,
        "memory_capture",
        json!({"content": "Important automatic preference", "type": "feedback"}),
    )
    .await;
    let text = extract_text(&allowed);
    let path = text
        .strip_prefix("observed at ")
        .expect("capture should create a note");
    let read = call_tool(
        &mut reader,
        &mut stdin,
        904,
        "mem_read",
        json!({"path": path}),
    )
    .await;
    assert!(extract_text(&read).contains("source: auto-capture"));
    assert!(extract_text(&read).contains("type: feedback"));
    let consent = call_tool(
        &mut reader,
        &mut stdin,
        905,
        "memory_consent",
        json!({"action": "deny", "scope": "all"}),
    )
    .await;
    assert!(extract_text(&consent).contains("deny"));
    let denied = call_tool(
        &mut reader,
        &mut stdin,
        906,
        "memory_capture",
        json!({"content": "Another automatic preference"}),
    )
    .await;
    assert_eq!(
        extract_text(&denied),
        "automatic capture skipped by consent"
    );
    let manual = call_tool(
        &mut reader,
        &mut stdin,
        907,
        "memory_observe",
        json!({"content": "Explicit manual preference"}),
    )
    .await;
    assert!(extract_text(&manual).starts_with("observed at "));
    child.kill().await.unwrap();
}

async fn assert_capture_rejects_consent_file(content: Option<&str>, external_symlink: bool) {
    let tmp = tempfile::tempdir().unwrap();
    let external = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;
    let root = tmp.path().join("user-tester");
    let consent = root.join(".anolisa/consent.toml");
    if external_symlink {
        let target = external.path().join("external-consent.toml");
        if let Some(content) = content {
            std::fs::write(&target, content).unwrap();
        }
        std::os::unix::fs::symlink(target, consent).unwrap();
    } else {
        std::fs::write(consent, content.unwrap()).unwrap();
    }
    let response = call_tool(
        &mut reader,
        &mut stdin,
        910,
        "memory_capture",
        json!({"content": "An automatic observation that must not be written"}),
    )
    .await;
    child.kill().await.unwrap();

    assert_eq!(response["result"]["isError"], true, "{response}");
    assert!(
        !root.join("notes/observed").exists(),
        "rejected capture must not create an observation"
    );
    assert!(
        !response.to_string().contains("SYNTHETIC_CONSENT_MARKER"),
        "consent diagnostics must not echo source content"
    );
}

#[tokio::test]
async fn auto_capture_rejects_external_consent_symlink_without_echoing_contents() {
    assert_capture_rejects_consent_file(Some("SYNTHETIC_CONSENT_MARKER"), true).await;
}

#[tokio::test]
async fn auto_capture_rejects_symlink_even_when_external_consent_allows() {
    assert_capture_rejects_consent_file(Some("auto_capture = \"allow\""), true).await;
}

#[tokio::test]
async fn auto_capture_rejects_dangling_consent_symlink() {
    assert_capture_rejects_consent_file(None, true).await;
}

#[tokio::test]
async fn auto_capture_rejects_malformed_consent_without_echoing_contents() {
    assert_capture_rejects_consent_file(Some("auto_capture = \"SYNTHETIC_CONSENT_MARKER\""), false)
        .await;
}

#[tokio::test]
async fn auto_capture_defaults_to_allow_when_consent_is_missing() {
    let tmp = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(tmp.path()).await;
    handshake(&mut reader, &mut stdin).await;
    assert!(
        !tmp.path()
            .join("user-tester/.anolisa/consent.toml")
            .exists()
    );
    let response = call_tool(
        &mut reader,
        &mut stdin,
        911,
        "memory_capture",
        json!({"content": "An automatic observation with default consent"}),
    )
    .await;
    child.kill().await.unwrap();

    let text = extract_text(&response);
    let path = text
        .strip_prefix("observed at ")
        .expect("missing consent must retain default allow");
    let note = std::fs::read_to_string(tmp.path().join("user-tester").join(path)).unwrap();
    assert!(note.contains("source: auto-capture"));
}

#[tokio::test]
async fn invalid_requests_leave_stdio_usable() {
    let dir = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(dir.path()).await;
    handshake(&mut reader, &mut stdin).await;

    for (id, method, params, code) in [
        (json!(91), "unsupported/method", json!({}), -32601),
        (json!(92), "tools/call", json!({}), -32602),
        (
            json!("bad-args"),
            "tools/call",
            json!({"name":"mem_read","arguments":"not-an-object"}),
            -32602,
        ),
    ] {
        let request = json!({"jsonrpc":"2.0","id":id,"method":method,"params":params});
        send(&mut stdin, &request).await;
        let response = recv(&mut reader).await;
        assert_eq!(response["id"], id);
        assert_eq!(response["error"]["code"], code);
    }

    let list = json!({"jsonrpc":"2.0","id":93,"method":"tools/list","params":{}});
    send(&mut stdin, &list).await;
    assert!(
        !recv(&mut reader).await["result"]["tools"]
            .as_array()
            .unwrap()
            .is_empty()
    );
    child.kill().await.unwrap();
}

#[tokio::test]
async fn pipelined_error_does_not_block_replies_or_shutdown() {
    let dir = tempfile::tempdir().unwrap();
    let (mut child, mut reader, mut stdin) = spawn_with_dir(dir.path()).await;
    handshake(&mut reader, &mut stdin).await;
    let burst = br#"{"jsonrpc":"2.0","id":70,"method":"ping"}
{"jsonrpc":"2.0","id":71,"method":"nope/nope","params":{}}
"#;
    stdin.write_all(burst).await.unwrap();
    let mut replies = [recv(&mut reader).await, recv(&mut reader).await];
    replies.sort_by_key(|r| r["id"].as_u64());
    assert_eq!(replies[0]["id"], 70);
    assert!(replies[0]["result"].is_object());
    assert_eq!(replies[1]["id"], 71);
    assert_eq!(replies[1]["error"]["code"], -32601);

    stdin
        .write_all(
            br#"{not json
{"jsonrpc":"2.0","id":72}
{"jsonrpc":"2.0","method":"notifications/cancelled","params":{}}
{"jsonrpc":"2.0","id":73,"result":{}}
{"jsonrpc":"2.0","id":74,"error":{"code":-32600,"message":"invalid"}}
{"jsonrpc":"2.0","id":75,"method":"tools/list","params":{}}
"#,
        )
        .await
        .unwrap();
    let parse = recv(&mut reader).await;
    assert_eq!(parse["error"]["code"], -32700);
    assert_eq!(parse["id"], Value::Null);
    let invalid = recv(&mut reader).await;
    assert_eq!(invalid["error"]["code"], -32600);
    assert_eq!(invalid["id"], 72);
    let list = recv(&mut reader).await;
    assert_eq!(list["id"], 75);
    assert!(list["result"]["tools"].is_array());

    drop(stdin);
    let status = timeout(Duration::from_secs(10), child.wait())
        .await
        .unwrap()
        .unwrap();
    assert!(status.success());
}
