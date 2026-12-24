//! SDK registration must use the same bytes that the descriptor identifies.

use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{fs, os::unix::fs::PermissionsExt, process::Command};

const CONFIG: &[u8] = b"apiVersion: aw/v1alpha1
kind: AWConfiguration
metadata: {name: worker}
spec:
  daemon: {startup: on_demand, endpoint: auto, state_dir: /var/lib/aw}
  execution: {guarantee: native_hook, default_event_budget_ms: 5000}
  audit: {enabled: true, payload: metadata_only}
  agents:
    claude: {adapter: claude-sdk, argv: [/bin/true]}
  providers: {}
  events: {}
";

fn run(command: &mut Command) -> Vec<u8> {
    let output = command.output().unwrap();
    assert!(
        output.status.success(),
        "{command:?}: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    output.stdout
}

#[test]
fn help_and_discovery_describe_both_snapshot_formats() {
    let inventory = run(Command::new(env!("CARGO_BIN_EXE_aw")).args(["commands", "--json"]));
    let inventory: Value = serde_json::from_slice(&inventory).unwrap();
    let descriptor = inventory["commands"]
        .as_array()
        .unwrap()
        .iter()
        .find(|entry| entry["command"] == "aw config descriptor")
        .unwrap();
    let option = descriptor["arguments"]
        .as_array()
        .unwrap()
        .iter()
        .find(|arg| arg["long"] == "write-config")
        .unwrap();
    let description = option["description"].as_str().unwrap();
    assert!(
        description.contains("expanded JSON for aw/v1alpha2"),
        "{description}"
    );
    assert!(
        description.contains("exact source bytes for aw/v1alpha1"),
        "{description}"
    );
    assert!(!description.contains("expanded JSON snapshot"));

    let help = run(Command::new(env!("CARGO_BIN_EXE_aw")).args(["config", "descriptor", "--help"]));
    let help = String::from_utf8(help).unwrap();
    let help = help.split_whitespace().collect::<Vec<_>>().join(" ");
    assert!(!help.contains("expanded JSON snapshot"));
    assert!(
        help.contains(&format!("--write-config <ABS_FILE> {description}")),
        "{help}"
    );
}

fn snapshot(source: &[u8], binding: Option<Value>) -> Vec<u8> {
    let root = tempfile::tempdir().unwrap();
    fs::set_permissions(root.path(), fs::Permissions::from_mode(0o700)).unwrap();
    let config = root.path().join("aw.yaml");
    fs::write(&config, source).unwrap();
    fs::set_permissions(&config, fs::Permissions::from_mode(0o600)).unwrap();
    let path = root.path().join("effective.json");
    let mut command = Command::new(env!("CARGO_BIN_EXE_aw"));
    command
        .args(["config", "descriptor", "--config"])
        .arg(config)
        .args(["--agent", "claude", "--profile", "claude-resident-hooks"])
        .arg("--write-config")
        .arg(&path);
    if let Some(binding) = binding {
        let file = root.path().join("explicit-binding.json");
        fs::write(&file, serde_json::to_vec(&binding).unwrap()).unwrap();
        command.arg("--binding").arg(file);
    }
    let descriptor: Value = serde_json::from_slice(&run(&mut command)).unwrap();
    let bytes = fs::read(&path).unwrap();
    assert_eq!(fs::metadata(path).unwrap().permissions().mode() & 0o077, 0);
    assert_eq!(
        descriptor["configuration_sha256"],
        format!("{:x}", Sha256::digest(&bytes))
    );
    bytes
}

#[test]
fn full_configuration_preserves_yaml_bytes() {
    assert_eq!(snapshot(CONFIG, None), CONFIG);
}

#[test]
fn short_policy_writes_expanded_json() {
    let config: Value = serde_yaml_ng::from_slice(CONFIG).unwrap();
    let binding = json!({
        "apiVersion": "aw-deployment/v1alpha1",
        "configuration": config,
        "capabilities": {}
    });
    let bytes = snapshot(b"apiVersion: aw/v1alpha2\nproviders: {}\n", Some(binding));
    let expanded: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(expanded["apiVersion"], "aw/v1alpha1");
    assert_eq!(expanded["spec"]["agents"], config["spec"]["agents"]);
}
