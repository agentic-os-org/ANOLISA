//! Global quiet behavior for environment output.

mod common;

#[test]
fn quiet_env_suppresses_human_output() {
    for args in [
        &["--quiet", "env"][..],
        &["env", "--quiet"],
        &["-q", "env"],
        &["--quiet", "--verbose", "env"],
        &["--quiet", "--dry-run", "env"],
    ] {
        let output = common::run(args);
        assert_eq!(output.status.code(), Some(0), "{args:?}: {output:?}");
        assert!(output.stdout.is_empty(), "{args:?}: {output:?}");
        assert!(output.stderr.is_empty(), "{args:?}: {output:?}");
    }
}

#[test]
fn env_human_and_quiet_json_output_remain_available() {
    let human = common::run(&["--no-color", "env"]);
    assert_eq!(human.status.code(), Some(0));
    assert!(String::from_utf8_lossy(&human.stdout).contains("os:"));
    assert!(human.stderr.is_empty());

    for args in [
        &["--quiet", "--json", "env"][..],
        &["env", "--json", "--quiet"],
    ] {
        let output = common::run(args);
        assert_eq!(output.status.code(), Some(0), "{args:?}: {output:?}");
        assert!(output.stderr.is_empty());
        let json: serde_json::Value =
            serde_json::from_slice(&output.stdout).expect("JSON envelope");
        assert_eq!(json["ok"], true);
        assert_eq!(json["schema_version"], 1);
        assert_eq!(json["command"], "env");
        assert!(json["data"]["os"].is_string());
        assert!(json["data"]["arch"].is_string());
        assert!(json["data"]["home"].is_string());
    }
}

#[test]
fn quiet_does_not_hide_invalid_argument_errors() {
    let output = common::run(&["--quiet", "env", "--not-a-real-option"]);
    assert_eq!(output.status.code(), Some(2));
    assert!(output.stdout.is_empty());
    assert!(!output.stderr.is_empty());
}
