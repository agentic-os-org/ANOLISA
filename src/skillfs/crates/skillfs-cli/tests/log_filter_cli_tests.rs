//! `RUST_LOG` is the documented SkillFS log filter (container entrypoint,
//! Kubernetes manifest, sidecar guide). The CLI used a fixed INFO level and
//! ignored it, so `RUST_LOG=warn` or `RUST_LOG=debug` had no effect.

use std::path::Path;
use std::process::{Command, Output};

fn run_validate_on(rust_log: Option<&str>, verbose: bool, source: &Path) -> Output {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_skillfs"));
    cmd.env_remove("RUST_LOG");
    if let Some(value) = rust_log {
        cmd.env("RUST_LOG", value);
    }
    if verbose {
        cmd.arg("--verbose");
    }
    cmd.args(["validate", source.to_str().unwrap()])
        .output()
        .expect("invoke skillfs validate")
}

fn run_validate(rust_log: Option<&str>, verbose: bool) -> String {
    let source = tempfile::tempdir().expect("source tempdir");
    let dir = source.path().join("good-skill");
    std::fs::create_dir_all(&dir).expect("create skill dir");
    std::fs::write(
        dir.join("SKILL.md"),
        "---\nname: good-skill\ndescription: A valid skill\n---\nBody.\n",
    )
    .expect("write SKILL.md");
    let out = run_validate_on(rust_log, verbose, source.path());
    assert!(out.status.success(), "{out:?}");
    String::from_utf8_lossy(&out.stderr).into_owned()
}

/// `validate` on a source that does not exist fails in `main`, which logs
/// `command failed` at ERROR and exits non-zero.
fn run_failing_validate(rust_log: Option<&str>) -> Output {
    let parent = tempfile::tempdir().expect("source tempdir");
    let missing = parent.path().join("does-not-exist");
    run_validate_on(rust_log, false, &missing)
}

#[test]
fn default_level_is_info() {
    let stderr = run_validate(None, false);
    assert!(stderr.contains("starting skillfs CLI"), "{stderr}");
    assert!(!stderr.contains("DEBUG"), "{stderr}");
    assert!(!stderr.contains("validation finished"), "{stderr}");
}

#[test]
fn rust_log_warn_suppresses_info() {
    let stderr = run_validate(Some("warn"), false);
    assert!(!stderr.contains("starting skillfs CLI"), "{stderr}");
}

#[test]
fn invalid_rust_log_keeps_info() {
    let stderr = run_validate(Some("skillfs=loud"), false);
    assert!(stderr.contains("starting skillfs CLI"), "{stderr}");
}

#[test]
fn verbose_overrides_rust_log() {
    let stderr = run_validate(Some("warn"), true);
    assert!(stderr.contains("starting skillfs CLI"), "{stderr}");
}

#[test]
fn empty_rust_log_keeps_error() {
    let out = run_failing_validate(Some(""));
    let stderr = String::from_utf8_lossy(&out.stderr).into_owned();
    assert!(!out.status.success(), "{out:?}");
    assert!(stderr.contains("command failed"), "{stderr}");
    assert!(!stderr.contains("starting skillfs CLI"), "{stderr}");
}

#[test]
fn comma_only_rust_log_keeps_error() {
    let out = run_failing_validate(Some(","));
    let stderr = String::from_utf8_lossy(&out.stderr).into_owned();
    assert!(!out.status.success(), "{out:?}");
    assert!(stderr.contains("command failed"), "{stderr}");
    assert!(!stderr.contains("starting skillfs CLI"), "{stderr}");
}

#[test]
fn rust_log_debug_shows_debug_line() {
    let stderr = run_validate(Some("debug"), false);
    assert!(stderr.contains("validation finished"), "{stderr}");
}
