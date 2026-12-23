//! Check policy update scope with independently bound candidate and baseline inputs.

use serde_json::{json, Value};
use std::fs;
use std::io::{pipe, Write};
use std::os::unix::fs::{symlink, PermissionsExt};
use std::path::Path;
use std::process::{Command, Output};

fn aw(root: &Path) -> Command {
    let mut command = Command::new("timeout");
    command
        .current_dir(root)
        .args(["-k", "1", "5", env!("CARGO_BIN_EXE_aw")]);
    command
}

fn config(root: &Path, action: &str) -> Command {
    let mut command = aw(root);
    command.args(["config", action]);
    command
}

fn run(command: &mut Command, exit: i32) -> Output {
    let output = command.output().unwrap();
    assert_eq!(output.status.code(), Some(exit), "{command:?}: {output:?}");
    output
}

fn report(command: &mut Command, exit: i32) -> Value {
    let output = run(command.arg("--json"), exit);
    assert!(output.stderr.is_empty(), "{output:?}");
    serde_json::from_slice(&output.stdout).unwrap()
}

fn initialize() -> tempfile::TempDir {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    fs::set_permissions(root, fs::Permissions::from_mode(0o700)).unwrap();
    for name in ["base.yaml", "cand.yaml"] {
        run(
            config(root, "init")
                .args(["--short", "--prefix"])
                .arg(root.join("prefix"))
                .arg("--config")
                .arg(root.join(name))
                .arg("--state-dir")
                .arg(root.join("state"))
                .args(["--qoder", "/bin/true"]),
            0,
        );
    }
    dir
}

fn compare(root: &Path, binding: &str, baseline: &str) -> Command {
    let mut command = config(root, "validate");
    command.args([
        "--config",
        "cand.yaml",
        "--binding",
        binding,
        "--against",
        baseline,
    ]);
    command
}

fn edit_binding(path: &Path, edit: impl FnOnce(&mut Value)) {
    let mut binding: Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
    edit(&mut binding);
    fs::write(path, binding.to_string()).unwrap();
}

fn add_hook(root: &Path) {
    let path = root.join("cand.yaml");
    let policy = fs::read_to_string(&path).unwrap();
    let hook = r#"hooks:
  tool.after:
    - {id: audit, command: [/bin/false], effect: observe, tools: ["*"], mode: best_effort}
"#;
    fs::write(path, format!("{policy}\n{hook}")).unwrap();
}

fn change_argv(root: &Path) {
    edit_binding(&root.join("cand.deployment.json"), |binding| {
        binding["configuration"]["spec"]["agents"]["qoder"]["argv"] = json!(["/bin/true", "-u"]);
    });
}

fn assert_launch_required(command: &mut Command) {
    let output = run(command, 1);
    assert!(output.stdout.is_empty());
    let error = String::from_utf8(output.stderr).unwrap();
    assert!(
        error.contains(
            "/spec/agents: policy updates cannot change this section; use another launch"
        ),
        "{error}"
    );
}

#[test]
fn explicit_candidate_binding_cannot_hide_an_argv_change() {
    let dir = initialize();
    change_argv(dir.path());
    assert_launch_required(&mut compare(
        dir.path(),
        "cand.deployment.json",
        "base.yaml",
    ));
}

#[test]
fn json_rejects_an_argv_change_without_reporting_a_valid_scope() {
    let dir = initialize();
    change_argv(dir.path());
    let result = report(
        &mut compare(dir.path(), "cand.deployment.json", "base.yaml"),
        1,
    );
    assert_eq!(result["status"], "failed");
    assert_eq!(result["error"]["code"], "invalid_configuration");
    assert_eq!(
        result["error"]["message"],
        "Configuration validation failed"
    );
    assert!(result.get("result").is_none());
}

fn assert_revisions(root: &Path, binding: &str, baseline: &str) {
    let base = report(config(root, "validate").args(["--config", baseline]), 0);
    let candidate = report(
        config(root, "validate").args(["--config", "cand.yaml", "--binding", binding]),
        0,
    );
    let comparison = report(&mut compare(root, binding, baseline), 0);
    let result = &comparison["result"];
    assert_eq!(result["policy_update_scope"], true);
    assert_eq!(
        result["config_revision"],
        candidate["result"]["config_revision"]
    );
    assert_eq!(
        result["candidate_config_revision"],
        result["config_revision"]
    );
    assert_eq!(
        result["baseline_config_revision"],
        base["result"]["config_revision"]
    );
    assert_ne!(
        result["baseline_config_revision"],
        result["candidate_config_revision"]
    );
}

#[test]
fn custom_candidate_binding_allows_a_policy_only_edit() {
    let dir = initialize();
    let root = dir.path();
    fs::rename(root.join("cand.deployment.json"), root.join("custom.json")).unwrap();
    add_hook(root);
    let output = run(&mut compare(root, "custom.json", "base.yaml"), 0);
    assert_eq!(
        output.stdout,
        b"policy update scope valid; runtime activation is not checked\n"
    );
    assert_revisions(root, "custom.json", "base.yaml");
}

#[test]
fn allowed_budget_change_preserves_the_original_baseline_revision() {
    let dir = initialize();
    edit_binding(&dir.path().join("cand.deployment.json"), |binding| {
        binding["configuration"]["spec"]["execution"]["default_event_budget_ms"] = json!(7500);
    });
    assert_revisions(dir.path(), "cand.deployment.json", "base.yaml");
}

fn assert_baseline_error(root: &Path, reason: &str) -> String {
    let mut command = compare(root, "cand.deployment.json", "base.yaml");
    let output = run(&mut command, 1);
    let error = String::from_utf8(output.stderr).unwrap();
    assert!(
        error.starts_with("aw: baseline: ")
            && error.contains("base.deployment.json")
            && error.contains(reason),
        "{error}"
    );
    let result = report(&mut command, 1);
    assert_eq!(
        result["error"]["message"],
        "Configuration deployment expansion failed"
    );
    error
}

#[test]
fn missing_baseline_binding_fails_closed() {
    let dir = initialize();
    fs::remove_file(dir.path().join("base.deployment.json")).unwrap();
    assert_baseline_error(dir.path(), "requires deployment binding");
}

#[test]
fn dangling_baseline_binding_fails_closed() {
    let dir = initialize();
    let path = dir.path().join("base.deployment.json");
    fs::remove_file(&path).unwrap();
    symlink("missing.json", path).unwrap();
    assert_baseline_error(dir.path(), "requires deployment binding");
}

#[test]
fn unreadable_baseline_binding_fails_closed() {
    let dir = initialize();
    let path = dir.path().join("base.deployment.json");
    fs::remove_file(&path).unwrap();
    // Reading a directory fails even when the tests run as root.
    fs::create_dir(path).unwrap();
    assert_baseline_error(dir.path(), "requires deployment binding");
}

#[test]
fn show_and_plan_still_accept_a_piped_binding() {
    let dir = initialize();
    let root = dir.path();
    let binding = root.join("cand.deployment.json");
    let bytes = fs::read(&binding).unwrap();
    // The fixture must fit in the pipe before the reader starts.
    assert!(bytes.len() <= libc::PIPE_BUF);
    for args in [&["config", "show"][..], &["plan", "--agent", "qoder"]] {
        let command = || {
            let mut command = aw(root);
            command
                .args(args)
                .arg("--config")
                .arg(root.join("cand.yaml"))
                .arg("--binding");
            command
        };
        let expected = run(command().arg(&binding), 0);
        let (reader, mut writer) = pipe().unwrap();
        writer.write_all(&bytes).unwrap();
        drop(writer);
        let piped = run(command().arg("/dev/stdin").stdin(reader), 0);
        assert_eq!(piped.stdout, expected.stdout);
    }
}

#[test]
fn writerless_binding_fifos_fail_without_waiting_for_a_writer() {
    for (role, name) in [
        ("baseline", "base.deployment.json"),
        ("candidate", "cand.deployment.json"),
    ] {
        let dir = initialize();
        let path = dir.path().join(name);
        fs::remove_file(&path).unwrap();
        let fifo = std::ffi::CString::new(path.as_os_str().as_encoded_bytes()).unwrap();
        // SAFETY: The path is NUL-terminated and belongs to this private fixture.
        assert_eq!(unsafe { libc::mkfifo(fifo.as_ptr(), 0o600) }, 0);

        let mut command = compare(dir.path(), "cand.deployment.json", "base.yaml");
        let output = run(&mut command, 1);
        assert!(output.stdout.is_empty());
        let error = String::from_utf8(output.stderr).unwrap();
        assert!(
            error.starts_with(&format!("aw: {role}: "))
                && error.contains(name)
                && error.contains("deployment binding must be a regular file"),
            "{error}"
        );
        let result = report(&mut command, 1);
        assert_eq!(result["error"]["code"], "invalid_configuration");
        assert_eq!(
            result["error"]["message"],
            "Configuration deployment expansion failed"
        );
    }
}

#[test]
fn baseline_binding_follows_regular_file_links_and_enforces_the_byte_limit() {
    let dir = initialize();
    let root = dir.path();
    let path = root.join("base.deployment.json");
    let custom = root.join("custom.json");
    fs::rename(&path, &custom).unwrap();
    symlink("custom.json", path).unwrap();
    let mut command = compare(root, "cand.deployment.json", "base.yaml");
    run(&mut command, 0);
    fs::write(custom, vec![b' '; aw_config::MAX_DOCUMENT_BYTES + 1]).unwrap();
    assert_baseline_error(root, "file exceeds byte limit");
}

#[test]
fn baseline_binding_must_belong_to_the_baseline_policy() {
    let dir = initialize();
    edit_binding(&dir.path().join("base.deployment.json"), |binding| {
        binding["policy_file"] = json!("other.yaml");
    });
    let error = assert_baseline_error(dir.path(), "belongs to \"other.yaml\"");
    let hint = "Initialize a matching binding for base.yaml or compare against an expanded \
                aw/v1alpha1 baseline.";
    assert!(error.contains(hint), "{error}");
    assert!(!error.contains("--binding"), "{error}");
}

#[test]
fn standalone_and_candidate_mismatches_suggest_an_explicit_binding() {
    let dir = initialize();
    edit_binding(&dir.path().join("cand.deployment.json"), |binding| {
        binding["policy_file"] = json!("other.yaml");
    });
    for against in [false, true] {
        let mut command = config(dir.path(), "validate");
        command.args(["--config", "cand.yaml"]);
        if against {
            command.args(["--against", "base.yaml"]);
        }
        let error = String::from_utf8(run(&mut command, 1).stderr).unwrap();
        assert_eq!(error.starts_with("aw: candidate: "), against, "{error}");
        assert!(
            error.contains(
                "Initialize a matching binding for cand.yaml or pass --binding explicitly."
            ),
            "{error}"
        );
        run(command.args(["--binding", "cand.deployment.json"]), 0);
    }
}

#[test]
fn expanded_snapshot_accepts_a_hook_and_rejects_an_argv_change() {
    let dir = initialize();
    let root = dir.path();
    // The descriptor needs an SDK target. Keep the native target for the argv edit.
    for name in ["base.deployment.json", "cand.deployment.json"] {
        edit_binding(&root.join(name), |binding| {
            binding["configuration"]["spec"]["agents"]["sdk"] =
                json!({"adapter": "qoder-sdk", "argv": ["/bin/true"]});
        });
    }
    let snapshot = "base.effective.json";
    run(
        config(root, "descriptor")
            .arg("--config")
            .arg(root.join("base.yaml"))
            .args([
                "--agent",
                "sdk",
                "--profile",
                "qoder-public-hooks",
                "--write-config",
            ])
            .arg(root.join(snapshot)),
        0,
    );
    fs::remove_file(root.join("base.deployment.json")).unwrap();
    add_hook(root);
    assert_revisions(root, "cand.deployment.json", snapshot);

    fs::copy(root.join("base.yaml"), root.join("cand.yaml")).unwrap();
    change_argv(root);
    assert_launch_required(&mut compare(root, "cand.deployment.json", snapshot));
}
