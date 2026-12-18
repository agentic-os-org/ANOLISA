//! Status reports inaccessible state instead of treating it as missing.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Output;

use serde_json::Value;

mod common;

struct Fixture {
    root: tempfile::TempDir,
    sandbox: common::ProcessSandbox,
}

impl Fixture {
    fn new() -> Self {
        let root = tempfile::tempdir().expect("fixture directory");
        for name in ["home", "state", "data", "config", "cache", "runtime"] {
            fs::create_dir(root.path().join(name)).expect("isolated directory");
        }
        Self {
            root,
            sandbox: common::ProcessSandbox::new(),
        }
    }

    fn user_state_dir(&self) -> PathBuf {
        self.root.path().join("state/anolisa")
    }

    fn system_state_dir(&self) -> PathBuf {
        self.root.path().join("system/var/lib/anolisa")
    }

    fn block_state_dir(path: &Path) {
        fs::create_dir_all(path.parent().expect("state parent")).expect("state parent");
        fs::write(path, "not a directory").expect("blocking file");
    }

    fn run_status(&self, json: bool) -> Output {
        let root = self.root.path();
        let prefix = root.join("system");
        let mut args = vec![
            "--install-mode",
            "user",
            "--prefix",
            prefix.to_str().expect("prefix"),
            "--no-color",
        ];
        if json {
            args.push("--json");
        }
        args.push("status");
        self.sandbox.run_with_path_env(
            &args,
            &[
                ("HOME", &root.join("home")),
                ("XDG_STATE_HOME", &root.join("state")),
                ("XDG_DATA_HOME", &root.join("data")),
                ("XDG_CONFIG_HOME", &root.join("config")),
                ("XDG_CACHE_HOME", &root.join("cache")),
                ("XDG_RUNTIME_DIR", &root.join("runtime")),
            ],
        )
    }
}

fn parse_json(output: &Output) -> Value {
    serde_json::from_slice(&output.stdout).expect("status JSON envelope")
}

#[test]
fn blocked_user_state_reports_error() {
    let fixture = Fixture::new();
    let blocked = fixture.user_state_dir();
    Fixture::block_state_dir(&blocked);
    let output = fixture.run_status(true);
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    let result = parse_json(&output);
    assert_eq!(result["ok"], false);
    assert_eq!(result["error"]["code"], "INVALID_ARGUMENT");
    let reason = result["error"]["reason"].as_str().expect("reason");
    assert!(
        reason.contains("failed to load installed state"),
        "{reason}"
    );
    assert!(reason.contains("installed.toml"), "{reason}");
    assert_eq!(
        fs::read_to_string(blocked).expect("blocking file"),
        "not a directory"
    );
}

#[test]
fn blocked_visible_system_state_reports_warning() {
    let fixture = Fixture::new();
    let blocked = fixture.system_state_dir();
    Fixture::block_state_dir(&blocked);
    let output = fixture.run_status(true);
    assert_eq!(output.status.code(), Some(0), "{output:?}");
    let result = parse_json(&output);
    assert_eq!(result["ok"], true);
    assert_eq!(result["data"]["components"], serde_json::json!([]));
    let warnings = result["data"]["warnings"].as_array().expect("warnings");
    assert_eq!(warnings.len(), 1);
    let warning = warnings[0].as_str().expect("warning");
    assert!(
        warning.contains("failed to load visible system state"),
        "{warning}"
    );
    assert!(warning.contains("installed.toml"), "{warning}");
    assert_eq!(
        fs::read_to_string(blocked).expect("blocking file"),
        "not a directory"
    );
}

#[test]
fn missing_state_is_an_empty_successful_status() {
    let fixture = Fixture::new();
    let output = fixture.run_status(true);
    assert_eq!(output.status.code(), Some(0), "{output:?}");
    let result = parse_json(&output);
    assert_eq!(result["ok"], true);
    assert_eq!(result["data"]["components"], serde_json::json!([]));
    assert!(result["data"].get("warnings").is_none());
    assert!(!fixture.user_state_dir().exists());
    assert!(!fixture.system_state_dir().exists());
}
