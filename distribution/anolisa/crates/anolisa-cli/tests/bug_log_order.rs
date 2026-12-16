//! Verify bug-report log ordering and read-only output through the real CLI.

use std::path::{Path, PathBuf};

use serde_json::{Value, json};

mod common;

fn record(message: &str, started_at: &str) -> Value {
    json!({
        "kind": "operation", "operation_id": message, "command": "test",
        "source": "fixture", "severity": "warn", "message": message,
        "actor": "test", "started_at": started_at,
    })
}

fn write_log(prefix: &Path, records: &[Value]) {
    let path = prefix.join("var/log/anolisa/central.jsonl");
    std::fs::create_dir_all(path.parent().expect("log parent")).expect("create log parent");
    let contents: String = records.iter().map(|row| format!("{row}\n")).collect();
    std::fs::write(path, contents).expect("write log");
}

fn prefix_snapshot(prefix: &Path) -> Vec<(PathBuf, Option<Vec<u8>>)> {
    let mut snapshot = Vec::new();
    for entry in std::fs::read_dir(prefix).expect("read prefix") {
        let path = entry.expect("prefix entry").path();
        if path.is_dir() {
            snapshot.push((path.clone(), None));
            snapshot.extend(prefix_snapshot(&path));
        } else {
            let contents = std::fs::read(&path).expect("read prefix file");
            snapshot.push((path, Some(contents)));
        }
    }
    snapshot.sort_by(|a, b| a.0.cmp(&b.0));
    snapshot
}

fn run_bug(prefix: &Path, format: &str, limit: Option<&str>) -> String {
    let before = prefix_snapshot(prefix);
    let mut arguments = vec![
        "--install-mode",
        "system",
        "--prefix",
        prefix.to_str().expect("prefix"),
        format,
        "bug",
    ];
    if let Some(limit) = limit {
        arguments.extend(["--limit", limit]);
    }
    let output = common::run(&arguments);
    assert_eq!(
        prefix_snapshot(prefix),
        before,
        "bug must preserve prefix directories and file contents"
    );
    assert!(
        output.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8(output.stdout).expect("UTF-8 report")
}

fn report(prefix: &Path, limit: Option<&str>) -> Value {
    let stdout = run_bug(prefix, "--json", limit);
    let response: Value = serde_json::from_str(&stdout).expect("JSON response");
    assert_eq!(response["ok"], true);
    assert_eq!(response["schema_version"], 1);
    assert_eq!(response["command"], "bug");
    assert!(response.get("error").is_none());
    response["data"].clone()
}

fn messages(payload: &Value) -> Vec<&str> {
    payload["recent_logs"]
        .as_array()
        .expect("recent logs")
        .iter()
        .map(|row| row["message"].as_str().expect("message"))
        .collect()
}

#[test]
fn bug_orders_rfc3339_instants_before_applying_limits() {
    let prefix = tempfile::tempdir().expect("prefix");
    write_log(
        prefix.path(),
        &[
            record("latest", "2026-10-01T00:30:01Z"),
            record("fraction-high", "2026-09-30T19:30:00.900000-05:00"),
            record("whole-second", "2026-10-01T00:30:00Z"),
            record("fraction-middle", "2026-10-01T08:30:00.1+08:00"),
            record("nanosecond", "2026-10-01T00:30:00.000000001Z"),
            record("fraction-later", "2026-09-30T19:30:00.500-05:00"),
            record("fraction-low", "2026-10-01T00:30:00.010Z"),
            record("oldest", "2026-10-01T08:29:59+08:00"),
        ],
    );

    assert_eq!(
        messages(&report(prefix.path(), None)),
        [
            "oldest",
            "whole-second",
            "nanosecond",
            "fraction-low",
            "fraction-middle",
            "fraction-later",
            "fraction-high",
            "latest",
        ]
    );
    assert_eq!(messages(&report(prefix.path(), Some("0"))), [] as [&str; 0]);
    assert_eq!(messages(&report(prefix.path(), Some("1"))), ["latest"]);
    assert_eq!(
        messages(&report(prefix.path(), Some("2"))),
        ["fraction-high", "latest"]
    );
}

#[test]
fn bug_preserves_file_order_for_equal_instants_and_identical_timestamps() {
    let prefix = tempfile::tempdir().expect("prefix");
    write_log(
        prefix.path(),
        &[
            record("utc-first", "2026-10-01T00:30:00Z"),
            record("positive-offset", "2026-10-01T08:30:00+08:00"),
            record("negative-offset", "2026-09-30T19:30:00-05:00"),
            record("fractional-zero", "2026-10-01T00:30:00.000Z"),
            record("utc-last", "2026-10-01T00:30:00Z"),
        ],
    );

    assert_eq!(
        messages(&report(prefix.path(), None)),
        [
            "utc-first",
            "positive-offset",
            "negative-offset",
            "fractional-zero",
            "utc-last",
        ]
    );
    assert_eq!(
        messages(&report(prefix.path(), Some("2"))),
        ["fractional-zero", "utc-last"]
    );
}

#[test]
fn bug_keeps_invalid_timestamps_before_valid_instants_in_file_order() {
    let prefix = tempfile::tempdir().expect("prefix");
    write_log(
        prefix.path(),
        &[
            record("newer", "2026-10-01T00:30:01Z"),
            record("invalid-first", "z-invalid"),
            record("older", "2026-10-01T00:30:00Z"),
            record("invalid-empty", ""),
            record("invalid-last", "a-invalid"),
        ],
    );

    assert_eq!(
        messages(&report(prefix.path(), None)),
        [
            "invalid-first",
            "invalid-empty",
            "invalid-last",
            "older",
            "newer"
        ]
    );
    assert_eq!(
        messages(&report(prefix.path(), Some("2"))),
        ["older", "newer"]
    );
}

#[test]
fn bug_preserves_file_order_when_every_timestamp_is_invalid() {
    let prefix = tempfile::tempdir().expect("prefix");
    write_log(
        prefix.path(),
        &[
            record("first", "z-invalid"),
            record("second", ""),
            record("third", "a-invalid"),
        ],
    );

    assert_eq!(
        messages(&report(prefix.path(), None)),
        ["first", "second", "third"]
    );
    assert_eq!(
        messages(&report(prefix.path(), Some("2"))),
        ["second", "third"]
    );
}

#[test]
fn bug_default_limit_keeps_twenty_newest_instants() {
    let prefix = tempfile::tempdir().expect("prefix");
    let records: Vec<Value> = (0..22)
        .rev()
        .map(|second| {
            record(
                &format!("record-{second:02}"),
                &format!("2026-10-01T00:30:{second:02}Z"),
            )
        })
        .collect();
    write_log(prefix.path(), &records);

    let payload = report(prefix.path(), None);
    let expected: Vec<String> = (2..22)
        .map(|second| format!("record-{second:02}"))
        .collect();
    assert_eq!(messages(&payload), expected);
}

#[test]
fn bug_preserves_warn_error_schema_redaction_and_quiet_markdown() {
    let prefix = tempfile::tempdir().expect("prefix");
    let mut warning = record("warning token=message-value", "2026-10-01T00:30:00Z");
    warning["source"] = json!("fixture token=source-value");
    warning["component"] = json!("widget password=component-value");
    warning["command"] = json!("test api_key=command-value");
    warning["objects"] = json!(["widget credential=object-value"]);
    warning["warnings"] = json!(["secret=warning-value"]);
    warning["details"] = json!({
        "current_version": "1.2.3",
        "endpoint": "https://example.invalid?token=endpoint-value",
        "stderr_tail": "Bearer free-form-value",
    });
    let mut error = record("error", "2026-10-01T00:30:01Z");
    error["severity"] = json!("error");
    let mut info = record("excluded-info", "2026-10-01T00:30:03Z");
    info["severity"] = json!("info");
    let mut debug = record("excluded-debug", "2026-10-01T00:30:02Z");
    debug["severity"] = json!("debug");
    write_log(prefix.path(), &[info, error, warning, debug]);

    let payload = report(prefix.path(), Some("2"));
    assert_eq!(
        payload["recent_logs"],
        json!([
            {
                "started_at": "2026-10-01T00:30:00Z",
                "severity": "warn",
                "source": "fixture token=<redacted>",
                "component": "widget password=<redacted>",
                "command": "test api_key=<redacted>",
                "message": "warning token=<redacted>",
                "objects": ["widget credential=<redacted>"],
                "warnings": ["secret=<redacted>"],
                "details": {
                    "current_version": "1.2.3",
                    "endpoint": "https://example.invalid?token=<redacted>",
                },
            },
            {
                "started_at": "2026-10-01T00:30:01Z", "severity": "error",
                "source": "fixture", "command": "test", "message": "error",
            },
        ])
    );
    let quiet = run_bug(prefix.path(), "--quiet", Some("2"));
    assert_eq!(
        quiet.trim_end(),
        payload["markdown"].as_str().expect("markdown").trim_end()
    );
    assert!(!payload.to_string().contains("-value"));
    let markdown = payload["markdown"].as_str().expect("markdown");
    assert!(
        markdown.find("warning token=<redacted>").expect("warning")
            < markdown
                .find("2026-10-01T00:30:01Z error fixture: error")
                .expect("error")
    );
}

#[test]
fn bug_tolerates_empty_and_missing_logs_without_creating_files() {
    for empty_log in [false, true] {
        let prefix = tempfile::tempdir().expect("prefix");
        if empty_log {
            write_log(prefix.path(), &[]);
        }

        let payload = report(prefix.path(), None);
        assert_eq!(messages(&payload), [] as [&str; 0]);
        let quiet = run_bug(prefix.path(), "--quiet", None);
        assert_eq!(
            quiet.trim_end(),
            payload["markdown"].as_str().expect("markdown").trim_end()
        );
        assert!(quiet.contains("No warn/error central log records found."));
    }
}
