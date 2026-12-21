//! Public log queries distinguish missing logs from failed path resolution.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Output;

use serde_json::{Value, json};

mod common;

const LOG_PATH: &str = "var/log/anolisa/central.jsonl";

fn run(prefix: &Path, command: &str, json: bool, options: &[&str]) -> Output {
    let mut arguments = vec![
        "--no-color",
        "--install-mode",
        "system",
        "--prefix",
        prefix.to_str().expect("prefix"),
    ];
    if json {
        arguments.push("--json");
    }
    arguments.push(command);
    arguments.extend_from_slice(options);
    common::run(&arguments)
}

fn envelope(output: &Output, command: &str, exit: i32) -> Value {
    assert_eq!(output.status.code(), Some(exit), "output: {output:?}");
    assert!(output.stderr.is_empty(), "output: {output:?}");
    let response: Value = serde_json::from_slice(&output.stdout).expect("JSON envelope");
    assert_eq!(response["schema_version"], 1);
    assert_eq!(response["command"], command);
    response
}

fn snapshot(root: &Path) -> Vec<(PathBuf, Option<Vec<u8>>)> {
    let mut result = Vec::new();
    for each in fs::read_dir(root).expect("read fixture directory") {
        let path = each.expect("fixture entry").path();
        if path.is_dir() {
            result.push((path.clone(), None));
            result.extend(snapshot(&path));
        } else {
            result.push((path.clone(), Some(fs::read(path).expect("fixture bytes"))));
        }
    }
    result.sort();
    result
}

fn blocked_prefix() -> tempfile::TempDir {
    let temporary = tempfile::tempdir().expect("prefix");
    fs::create_dir(temporary.path().join("var")).expect("var directory");
    // A file ancestor fails even with elevated privileges; chmod would not.
    fs::write(temporary.path().join("var/log"), b"preserve blocker\n").expect("blocker");
    temporary
}

fn assert_access_error(command: &str, json: bool, options: &[&str], exit: i32, code: &str) {
    let temporary = blocked_prefix();
    let before = snapshot(temporary.path());
    let output = run(temporary.path(), command, json, options);
    assert_eq!(
        snapshot(temporary.path()),
        before,
        "query must be read-only"
    );
    let reason = if json {
        let response = envelope(&output, command, exit);
        assert_eq!(response["ok"], false);
        assert!(response.get("data").is_none());
        assert_eq!(response["error"]["code"], code);
        response["error"]["reason"]
            .as_str()
            .expect("reason")
            .to_string()
    } else {
        assert_eq!(output.status.code(), Some(exit), "output: {output:?}");
        assert!(output.stdout.is_empty(), "output: {output:?}");
        let reason = String::from_utf8(output.stderr).expect("human error");
        assert!(reason.starts_with("error: "), "reason: {reason}");
        assert!(!reason.contains(code), "reason: {reason}");
        reason
    };
    assert!(
        reason.contains("failed to query central log at"),
        "{reason}"
    );
    assert!(
        reason.contains(temporary.path().join(LOG_PATH).to_str().expect("log path")),
        "{reason}"
    );
}

#[test]
fn logs_json_reports_ancestor_lookup_failure() {
    assert_access_error("logs", true, &[], 2, "INVALID_ARGUMENT");
}

#[test]
fn logs_human_reports_ancestor_lookup_failure() {
    assert_access_error("logs", false, &[], 2, "INVALID_ARGUMENT");
}

#[test]
fn bug_json_reports_ancestor_lookup_failure() {
    assert_access_error("bug", true, &[], 1, "EXECUTION_FAILED");
}

#[test]
fn bug_human_reports_ancestor_lookup_failure() {
    assert_access_error("bug", false, &[], 1, "EXECUTION_FAILED");
}

#[test]
fn bug_zero_limit_still_reports_ancestor_lookup_failure() {
    for json in [true, false] {
        assert_access_error("bug", json, &["--limit", "0"], 1, "EXECUTION_FAILED");
    }
}

#[test]
fn logs_zero_limit_succeeds_without_resolving_the_log_path() {
    let temporary = blocked_prefix();
    let before = snapshot(temporary.path());
    let output = run(temporary.path(), "logs", true, &["--limit", "0"]);
    let response = envelope(&output, "logs", 0);
    assert_eq!(response["ok"], true);
    assert_eq!(response["data"], json!([]));
    let human = run(temporary.path(), "logs", false, &["--limit", "0"]);
    assert_eq!(human.status.code(), Some(0));
    assert!(human.stderr.is_empty());
    assert_eq!(human.stdout, b"no log records\n");
    assert_eq!(snapshot(temporary.path()), before);
}

#[test]
fn missing_leaf_and_missing_parents_return_empty_without_creating_files() {
    for create_parents in [false, true] {
        let temporary = tempfile::tempdir().expect("prefix");
        if create_parents {
            fs::create_dir_all(temporary.path().join(LOG_PATH).parent().expect("parent"))
                .expect("log directories");
        }
        let before = snapshot(temporary.path());
        for command in ["logs", "bug"] {
            let output = run(temporary.path(), command, true, &[]);
            let response = envelope(&output, command, 0);
            assert_eq!(response["ok"], true);
            let records = if command == "logs" {
                &response["data"]
            } else {
                &response["data"]["recent_logs"]
            };
            assert_eq!(records, &json!([]));
        }
        assert_eq!(snapshot(temporary.path()), before);
    }
}

#[test]
fn readable_and_empty_logs_preserve_records_and_file_bytes() {
    let record = json!({
        "kind": "operation", "operation_id": "owned-warning", "command": "fixture",
        "source": "fixture", "severity": "warn", "message": "owned test warning",
        "actor": "test", "started_at": "2026-10-01T00:30:00Z", "status": "failed"
    });
    for contents in [String::new(), format!("{record}\n")] {
        let temporary = tempfile::tempdir().expect("prefix");
        let log_path = temporary.path().join(LOG_PATH);
        fs::create_dir_all(log_path.parent().expect("parent")).expect("log directories");
        fs::write(&log_path, &contents).expect("log fixture");
        let before = snapshot(temporary.path());
        for command in ["logs", "bug"] {
            let output = run(temporary.path(), command, true, &[]);
            let response = envelope(&output, command, 0);
            assert_eq!(response["ok"], true);
            let records = if command == "logs" {
                &response["data"]
            } else {
                &response["data"]["recent_logs"]
            };
            let records = records.as_array().expect("records");
            assert_eq!(records.len(), usize::from(!contents.is_empty()));
            if !contents.is_empty() {
                assert_eq!(records[0]["message"], "owned test warning");
            }
        }
        assert_eq!(snapshot(temporary.path()), before);
    }
}

#[test]
fn invalid_since_is_rejected_before_querying_even_with_zero_limit() {
    let temporary = blocked_prefix();
    let before = snapshot(temporary.path());
    for options in [
        vec!["--since", "not-a-timestamp"],
        vec!["--since", "not-a-timestamp", "--limit", "0"],
    ] {
        let output = run(temporary.path(), "logs", true, &options);
        let response = envelope(&output, "logs", 2);
        assert_eq!(response["ok"], false);
        assert_eq!(response["error"]["code"], "INVALID_ARGUMENT");
        let reason = response["error"]["reason"].as_str().expect("reason");
        assert!(reason.contains("--since expects an RFC3339/ISO8601 timestamp"));
        assert!(!reason.contains("failed to query central log"));
    }
    assert_eq!(snapshot(temporary.path()), before);
}
