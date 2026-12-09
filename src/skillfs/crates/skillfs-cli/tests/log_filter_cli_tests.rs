//! `RUST_LOG` is the documented SkillFS log filter (container entrypoint,
//! Kubernetes manifest, sidecar guide). The CLI used a fixed INFO level and
//! ignored it, so `RUST_LOG=warn` or `RUST_LOG=debug` had no effect.

use std::process::Command;

fn run_validate(rust_log: Option<&str>, verbose: bool) -> String {
    let source = tempfile::tempdir().expect("source tempdir");
    let dir = source.path().join("good-skill");
    std::fs::create_dir_all(&dir).expect("create skill dir");
    std::fs::write(
        dir.join("SKILL.md"),
        "---\nname: good-skill\ndescription: A valid skill\n---\nBody.\n",
    )
    .expect("write SKILL.md");
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_skillfs"));
    cmd.env_remove("RUST_LOG");
    if let Some(value) = rust_log {
        cmd.env("RUST_LOG", value);
    }
    if verbose {
        cmd.arg("--verbose");
    }
    let out = cmd
        .args(["validate", source.path().to_str().unwrap()])
        .output()
        .expect("invoke skillfs validate");
    assert!(out.status.success(), "{out:?}");
    String::from_utf8_lossy(&out.stderr).into_owned()
}

#[test]
fn default_level_is_info() {
    let stderr = run_validate(None, false);
    assert!(stderr.contains("starting skillfs CLI"), "{stderr}");
    assert!(!stderr.contains("DEBUG"), "{stderr}");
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
