use std::process::{Command, Stdio};

const FLAG: &str = "--__aliyun-cli-credentials-v1";

#[test]
fn credential_export_ignores_user_preferences() {
    let home = tempfile::tempdir().expect("temporary home");
    let attempt = || {
        let output = Command::new(env!("CARGO_BIN_EXE_cosh-core"))
            .arg(FLAG)
            .env("HOME", home.path())
            .env("COSH_SYSOM_ENDPOINT", "http://localhost:1")
            .output()
            .expect("run credential process");
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        output.stderr
    };
    let without_preferences = attempt();
    let directory = home.path().join(".copilot-shell/cosh");
    std::fs::create_dir_all(&directory).expect("create preferences directory");
    std::fs::write(
        directory.join("preferences.toml"),
        "version = 1\necs_cli_credentials = true\n[ecs_trial]\nauto_use = false\n",
    )
    .expect("write user preferences");
    assert_eq!(attempt(), without_preferences);
}

#[test]
fn credential_process_rejects_extra_arguments_without_parsing_them() {
    let output = Command::new(env!("CARGO_BIN_EXE_cosh-core"))
        .args([FLAG, "unexpected-argument"])
        .output()
        .expect("reject invalid credential process invocation");
    assert_eq!(output.status.code(), Some(2));
    assert!(output.stdout.is_empty());
    assert_eq!(
        String::from_utf8_lossy(&output.stderr).trim(),
        "cosh: credential process does not accept arguments"
    );
}

#[test]
fn credential_process_rejects_a_redirect_to_a_file() {
    let home = tempfile::tempdir().expect("temporary home");
    let path = home.path().join("redirected-output");
    let file = std::fs::File::create(&path).expect("create output file");
    let output = Command::new(env!("CARGO_BIN_EXE_cosh-core"))
        .arg(FLAG)
        .env("HOME", home.path())
        .env("COSH_SYSOM_ENDPOINT", "http://localhost:1")
        .stdout(Stdio::from(file))
        .output()
        .expect("run credential process");
    assert_eq!(output.status.code(), Some(1));
    assert_eq!(std::fs::metadata(path).expect("output metadata").len(), 0);
    assert_eq!(
        String::from_utf8_lossy(&output.stderr).trim(),
        "cosh: ecs_cli_credentials_requires_pipe"
    );
}
