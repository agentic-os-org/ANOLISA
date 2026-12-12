//! Real Core processes serialize extension generation and desired-state writes.

#![cfg(unix)]

use std::fs::{self, File, OpenOptions};
use std::path::PathBuf;
use std::process::{Command, Output, Stdio};
use std::time::Duration;

use fs2::FileExt;
use futures::future::join_all;
use serde_json::{json, Value};
use tokio::io::AsyncWriteExt;

mod common;

const PROCESS_TIMEOUT: Duration = Duration::from_secs(20);

struct ExtensionSandbox {
    _directory: tempfile::TempDir,
    home: PathBuf,
    cosh_home: PathBuf,
    states: PathBuf,
}

impl ExtensionSandbox {
    fn new() -> Self {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path().canonicalize().unwrap();
        let home = root.join("home");
        let cosh_home = root.join("cosh-home");
        let states = root.join("state-root");
        for path in [&home, &cosh_home, &states] {
            fs::create_dir(path).unwrap();
        }
        let extension = cosh_home.join("extensions/example.ops");
        fs::create_dir_all(&extension).unwrap();
        fs::write(
            extension.join("cosh-extension.json"),
            serde_json::to_vec(&json!({
                "schemaVersion": 1,
                "name": "example.ops",
                "version": "1.0.0",
                "compatibility": {"cosh": ">=0.12.0"},
            }))
            .unwrap(),
        )
        .unwrap();
        let sandbox = Self {
            _directory: directory,
            home,
            cosh_home,
            states,
        };
        sandbox.write_state(&json!({
            "schemaVersion": 1,
            "disabled": ["keep.disabled"],
            "sourceSelections": {
                "keep.selection": {
                    "source": "system",
                    "sourceIdentity": "remembered-system-source",
                },
            },
            "activeGeneration": 7,
        }));
        sandbox
    }

    fn state_path(&self) -> PathBuf {
        self.states.join("extensions.json")
    }

    fn write_state(&self, state: &Value) {
        fs::write(self.state_path(), serde_json::to_vec_pretty(state).unwrap()).unwrap();
    }

    fn state(&self) -> Value {
        serde_json::from_slice(&fs::read(self.state_path()).unwrap()).unwrap()
    }

    fn command(&self) -> Command {
        let mut command = common::cosh_core_command(&self.home);
        command
            .current_dir(&self.home)
            .env("COSH_HOME", &self.cosh_home)
            .env("COSH_STATES_DIR", &self.states)
            .env("COSH_LOG", "info")
            .env_remove("XDG_DATA_HOME")
            .env_remove("COSH_AI_PROVIDER")
            .env_remove("COSH_MODEL")
            .env_remove("COSH_SYSOM_ENDPOINT")
            .env_remove("COSH_SYSOM_VPC_PROXY_HOST")
            .env_remove("COSH_SYSOM_PROBE_TIMEOUT_MS")
            .env_remove("OPENAI_BASE_URL")
            .env_remove("OPENAI_API_KEY")
            .env_remove("DASHSCOPE_API_KEY")
            .env_remove("ALIBABA_CLOUD_ACCESS_KEY_ID")
            .env_remove("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
            .env_remove("ALIBABA_CLOUD_SECURITY_TOKEN");
        command
    }

    fn lock_store(&self) -> File {
        let file = OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(self.cosh_home.join("extensions/.store.lock"))
            .unwrap();
        file.lock_exclusive().unwrap();
        file
    }

    async fn start_core(&self) -> Output {
        let mut command = self.command();
        command.args(["--headless", "--bare"]);
        run_core(command, None).await
    }

    async fn disable_extension(&self) -> Value {
        let mut command = self.command();
        command.arg("--registry");
        let output = run_core(
            command,
            Some(json!({
                "type": "registry_request",
                "request_id": "disable-example",
                "domain": "extensions",
                "action": "disable",
                "params": {"name": "example.ops"},
            })),
        )
        .await;
        assert_success(&output);
        String::from_utf8(output.stdout)
            .unwrap()
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|value| value["type"] == "registry_response")
            .expect("Core must respond to the registry request")
    }

    fn core_logs(&self) -> String {
        let directory = self.home.join(".copilot-shell/logs");
        fs::read_dir(directory)
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .filter(|path| {
                path.file_name()
                    .unwrap()
                    .to_string_lossy()
                    .starts_with("cosh-core.log")
            })
            .map(|path| fs::read_to_string(path).unwrap())
            .collect()
    }
}

async fn run_core(mut command: Command, request: Option<Value>) -> Output {
    command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = tokio::process::Command::from(command)
        .kill_on_drop(true)
        .spawn()
        .unwrap();
    let mut stdin = child.stdin.take().unwrap();
    tokio::time::timeout(PROCESS_TIMEOUT, async move {
        let write_request = async move {
            if let Some(request) = request {
                stdin
                    .write_all(format!("{request}\n").as_bytes())
                    .await
                    .unwrap();
            }
            drop(stdin);
        };
        let ((), output) = tokio::join!(write_request, child.wait_with_output());
        output.unwrap()
    })
    .await
    .expect("Core process must exit before its deadline")
}

fn assert_success(output: &Output) {
    assert!(
        output.status.success(),
        "stdout: {}; stderr: {}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
}

#[tokio::test]
async fn startup_respects_the_store_lock_and_preserves_state_on_timeout() {
    let sandbox = ExtensionSandbox::new();
    let original = fs::read(sandbox.state_path()).unwrap();
    let lock = sandbox.lock_store();

    let blocked = sandbox.start_core().await;
    assert_success(&blocked);
    assert_eq!(fs::read(sandbox.state_path()).unwrap(), original);
    assert!(
        sandbox.core_logs().contains("extension_store_lock_timeout"),
        "Core must report its bounded wait for the held store lock"
    );

    drop(lock);
    let response = sandbox.disable_extension().await;
    assert_eq!(response["request_id"], "disable-example");
    assert_eq!(response["success"], true);
    assert_eq!(response["data"]["desired_state"], "disabled");
    let disabled = sandbox.state();
    let restarted = sandbox.start_core().await;
    assert_success(&restarted);
    let final_state = sandbox.state();
    assert_eq!(final_state["disabled"], disabled["disabled"]);
    assert!(final_state["disabled"]
        .as_array()
        .unwrap()
        .contains(&json!("example.ops")));
    assert_eq!(
        final_state["sourceSelections"],
        disabled["sourceSelections"]
    );
    assert_eq!(
        final_state["activeGeneration"].as_u64().unwrap(),
        disabled["activeGeneration"].as_u64().unwrap() + 1
    );
}

#[tokio::test]
async fn startup_keeps_readable_catalog_when_generation_lock_times_out() {
    let sandbox = ExtensionSandbox::new();
    let original = fs::read(sandbox.state_path()).unwrap();
    let _lock = sandbox.lock_store();
    let mut command = sandbox.command();
    command.arg("--headless");
    let output = run_core(
        command,
        Some(json!({
            "type": "registry_request",
            "request_id": "read-catalog",
            "domain": "extensions",
            "action": "list",
            "params": null,
        })),
    )
    .await;
    assert_success(&output);
    assert_eq!(fs::read(sandbox.state_path()).unwrap(), original);
    let response = String::from_utf8(output.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str::<Value>(line).unwrap())
        .find(|value| value["type"] == "registry_response")
        .expect("Core must answer the catalog request");
    assert_eq!(response["request_id"], "read-catalog");
    assert_eq!(response["success"], true);
    let extension = response["data"]
        .as_array()
        .unwrap()
        .iter()
        .find(|extension| extension["name"] == "example.ops")
        .expect("readable versioned extensions must remain available");
    assert_eq!(extension["is_active"], true);
    assert_eq!(extension["health"], "healthy");
    assert!(sandbox.core_logs().contains("extension_store_lock_timeout"));
}

#[tokio::test]
async fn concurrent_startups_preserve_intent_and_publish_distinct_generations() {
    let sandbox = ExtensionSandbox::new();
    let original = sandbox.state();
    let processes = 5;
    let outputs = join_all((0..processes).map(|_| sandbox.start_core())).await;
    for output in outputs {
        assert_success(&output);
    }

    let final_state = sandbox.state();
    assert_eq!(final_state["disabled"], original["disabled"]);
    assert_eq!(
        final_state["sourceSelections"],
        original["sourceSelections"]
    );
    assert_eq!(
        final_state["activeGeneration"].as_u64().unwrap(),
        original["activeGeneration"].as_u64().unwrap() + processes
    );
    assert!(!sandbox.states.join(".extensions.json.tmp").exists());
}
