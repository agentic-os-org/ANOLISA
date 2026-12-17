#![cfg(target_os = "linux")]
#![allow(clippy::unwrap_used)]

use std::process::Command;
use std::process::Output;

const ROOT_READ_POLICY: &str = r#"{"kind":"restricted","entries":[{"path":{"type":"special","value":{"kind":"root"}},"access":"read"}]}"#;

fn run_legacy_cli(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_linux-sandbox"))
        .args(args)
        .output()
        .expect("linux-sandbox should start")
}

fn assert_clean_failure(output: &Output, expected_code: i32, expected_message: &str) {
    let stderr = String::from_utf8_lossy(&output.stderr);
    let code = output.status.code().expect("process should exit normally");
    assert_eq!(code, expected_code, "unexpected exit status: {stderr}");
    assert!(!stderr.contains("panicked"), "panic leaked: {stderr}");
    assert!(
        !stderr.contains("src/cli.rs") && !stderr.contains("src/bwrap_args.rs"),
        "internal source location leaked: {stderr}"
    );
    assert!(
        stderr.contains("linux-sandbox:"),
        "missing linux-sandbox prefix: {stderr}"
    );
    assert!(
        stderr.contains(expected_message),
        "expected {expected_message:?} in stderr: {stderr}"
    );
}

#[test]
fn missing_command_reports_clean_usage_error() {
    let output = run_legacy_cli(&[
        "--sandbox-policy-cwd",
        "/tmp",
        "--file-system-sandbox-policy",
        ROOT_READ_POLICY,
        "--network-sandbox-policy",
        r#""restricted""#,
    ]);
    assert_clean_failure(&output, 2, "No command specified to execute.");
}

#[test]
fn nonexistent_writable_root_reports_clean_policy_error() {
    let policy = r#"{"kind":"restricted","entries":[{"path":{"type":"special","value":{"kind":"root"}},"access":"read"},{"path":{"type":"path","path":"/nonexistent/root"},"access":"write"}]}"#;
    let output = run_legacy_cli(&[
        "--sandbox-policy-cwd",
        "/tmp",
        "--file-system-sandbox-policy",
        policy,
        "--network-sandbox-policy",
        r#""restricted""#,
        "--",
        "/bin/echo",
        "ok",
    ]);
    assert_clean_failure(&output, 1, "cannot resolve writable root /nonexistent/root");
}

#[test]
fn nonexistent_policy_cwd_reports_clean_policy_error() {
    let policy = r#"{"kind":"restricted","entries":[{"path":{"type":"special","value":{"kind":"current_working_directory"}},"access":"write"}]}"#;
    let output = run_legacy_cli(&[
        "--sandbox-policy-cwd",
        "/nonexistent/cwd",
        "--file-system-sandbox-policy",
        policy,
        "--network-sandbox-policy",
        r#""restricted""#,
        "--",
        "/bin/echo",
        "ok",
    ]);
    assert_clean_failure(&output, 1, "cannot resolve writable root /nonexistent/cwd");
}
