//! Bash sandbox examples compile only for capable entrypoints.

use serde_json::{json, Value};
use std::{fs, os::unix::fs::PermissionsExt, process::Command};

fn invoke(root: &std::path::Path, document: &Value, profile: &str) -> std::process::Output {
    let config = root.join("aw.json");
    fs::write(&config, serde_json::to_vec(document).unwrap()).unwrap();
    fs::set_permissions(&config, fs::Permissions::from_mode(0o600)).unwrap();
    let target = document["spec"]["agents"]
        .as_object()
        .and_then(|agents| agents.keys().next())
        .expect("configured agent target");
    Command::new(env!("CARGO_BIN_EXE_aw"))
        .args(["config", "descriptor", "--config"])
        .arg(config)
        .args(["--agent", target, "--profile", profile])
        .output()
        .unwrap()
}

#[test]
fn bash_sandbox_examples_compile_only_for_capable_entrypoints() {
    let directory = tempfile::tempdir().unwrap();
    fs::set_permissions(directory.path(), fs::Permissions::from_mode(0o700)).unwrap();
    let examples = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../../providers/agent-sec-core/examples");
    let validator = aw_config::Validator::new().unwrap();
    let mut hermes = validator
        .parse(&fs::read(examples.join("aw.hermes-bash-sandbox.yaml")).unwrap())
        .unwrap()
        .as_value()
        .clone();
    let mut pi = validator
        .parse(&fs::read(examples.join("aw.pi-bash-sandbox.yaml")).unwrap())
        .unwrap()
        .as_value()
        .clone();
    for document in [&mut hermes, &mut pi] {
        document["spec"]["daemon"]["state_dir"] = json!(directory.path().join("state"));
        document["spec"]["daemon"]["endpoint"] = json!("auto");
    }
    let steps = hermes["spec"]["events"]["tool.before"]["steps"]
        .as_array()
        .unwrap();
    assert_eq!(steps.len(), 1);
    assert_eq!(steps[0]["operation"], "sandbox_bash");
    assert_eq!(steps[0]["effects"], json!(["replace_input"]));
    assert!(hermes["spec"]["providers"]["security"]["config"]
        .get("bash_sandbox_approval")
        .is_none());
    let hermes_steps = pi["spec"]["events"]["tool.before"]["steps"]
        .as_array()
        .unwrap();
    assert_eq!(hermes_steps.len(), 2);
    assert_eq!(hermes_steps[0]["operation"], "sandbox_bash_approval");
    assert_eq!(hermes_steps[0]["effects"], json!(["ask", "block"]));
    assert_eq!(hermes_steps[1]["operation"], "sandbox_bash");
    assert_eq!(
        hermes_steps[1]["effects"],
        json!(["replace_input", "block"])
    );
    assert_eq!(
        pi["spec"]["providers"]["security"]["config"]["bash_sandbox_approval"],
        json!(true)
    );

    let coverage = aw_adapter::coverage_cells().unwrap();
    assert!(coverage["hermes"]["tool.before"]
        .effects
        .iter()
        .any(|effect| effect.as_str() == "replace_input"));
    assert!(!coverage["hermes"]["tool.before"]
        .effects
        .iter()
        .any(|effect| effect.as_str() == "ask"));
    let hermes_capabilities = aw_core::admission::AdapterCapabilities {
        post_permission: false,
        failure_actions: Default::default(),
        adapter: "hermes".into(),
        version: "0.23.1".into(),
        entrypoint: "chat".into(),
        events: coverage["hermes"]
            .iter()
            .filter(|(_, cell)| cell.status == aw_contracts::source::CapabilityStatus::Supported)
            .map(|(event, cell)| {
                (
                    event.clone(),
                    cell.effects
                        .iter()
                        .map(|effect| effect.as_str().to_owned())
                        .collect(),
                )
            })
            .collect(),
    };
    let bytes = serde_json::to_vec(&hermes).unwrap();
    let compiled = aw_core::descriptor::compile(
        &bytes,
        "hermes",
        hermes_capabilities,
        aw_core::descriptor::Availability::Required,
    )
    .unwrap();
    assert_eq!(compiled.target(), "hermes");
    assert_eq!(compiled.profile().adapter, "hermes");
    assert_eq!(compiled.profile().entrypoint, "chat");

    let output = invoke(directory.path(), &pi, "pi-worker-approvals");
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let descriptor: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(descriptor["target"], "pi");
    assert_eq!(descriptor["profile"]["adapter"], "pi");

    for (document, profile) in [
        (&pi, "pi-worker-hooks"),
        (&hermes, "hermes-gateway-approvals"),
    ] {
        let output = invoke(directory.path(), document, profile);
        assert!(!output.status.success(), "{profile}");
        assert!(
            String::from_utf8_lossy(&output.stderr)
                .contains("requested effect is not supported by the implementation and Adapter"),
            "{profile}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
    assert!(!directory.path().join("state").exists());
}
