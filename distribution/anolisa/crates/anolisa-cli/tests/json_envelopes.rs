//! Subprocess coverage for the standard JSON response envelope.

use serde_json::Value;

mod common;

fn parse_json(output: std::process::Output) -> Value {
    assert_eq!(
        Some(0),
        output.status.code(),
        "unexpected exit code; stderr: {}",
        String::from_utf8_lossy(&output.stderr),
    );
    serde_json::from_slice(&output.stdout).unwrap_or_else(|error| {
        panic!(
            "stdout must be a JSON envelope: {error}; stdout: {}",
            String::from_utf8_lossy(&output.stdout),
        )
    })
}

fn assert_success_envelope<'a>(value: &'a Value, command: &str) -> &'a Value {
    assert_eq!(value.get("ok"), Some(&Value::Bool(true)));
    assert_eq!(value.get("schema_version"), Some(&Value::from(1)));
    assert_eq!(value.get("command").and_then(Value::as_str), Some(command));
    assert!(value.get("error").is_none(), "success must not carry error");
    value.get("data").expect("success envelope must carry data")
}

#[test]
fn register_status_json_uses_standard_envelope() {
    let value = parse_json(common::run(&["--json", "register", "status"]));
    let data = assert_success_envelope(&value, "register status");

    // These fields are stable business data, while their values depend on the
    // machine running the CLI and must not be pinned in an integration test.
    assert!(data.get("product_type").is_some_and(Value::is_string));
    assert!(data.get("consent_state").is_some_and(Value::is_string));
    assert!(data.get("upload_active").is_some_and(Value::is_boolean));
    assert!(
        value.get("product_type").is_none()
            && value.get("consent_state").is_none()
            && value.get("upload_active").is_none(),
        "registration payload must be nested under data"
    );
}

#[test]
fn quiet_status_suppresses_text_and_preserves_json() {
    use std::os::unix::fs::PermissionsExt;

    // Exercise the same noisy probe with either host init system.
    let bin = tempfile::tempdir().unwrap();
    for program in ["service", "systemctl"] {
        let path = bin.path().join(program);
        std::fs::write(&path, "#!/bin/sh\necho noisy service status\n").unwrap();
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
    let run = |args: &[&str]| common::run_with_path_env(args, &[("PATH", bin.path())]);
    for group in ["telemetry", "register"] {
        let output = run(&["--quiet", group, "status"]);
        assert!(output.status.success(), "{group}: {output:?}");
        assert!(output.stdout.is_empty(), "{group}: {output:?}");

        let value = parse_json(run(&[group, "status", "--quiet", "--json"]));
        let data = assert_success_envelope(&value, &format!("{group} status"));
        if group == "register" {
            assert_eq!(data["sysom_services_active"], true);
        }
    }
}
