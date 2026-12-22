//! Event availability is independent of an optional step's effect.

use aw_core::descriptor::{compile, Availability, DescriptorError};
use serde_json::{json, Value};
use std::{fs, os::unix::fs::PermissionsExt, path::Path, process::Command};

const OPENCLAW: &str = "openclaw-exec-approvals";

fn document(root: &Path) -> Value {
    fs::set_permissions(root, fs::Permissions::from_mode(0o700)).unwrap();
    let mut doc = aw_config::Validator::new()
        .unwrap()
        .parse(include_bytes!("../../aw-config/examples/aw.minimal.yaml"))
        .unwrap()
        .as_value()
        .clone();
    doc["spec"]["daemon"]["state_dir"] = json!(root.join("state"));
    doc["spec"]["agents"] = json!({
        "openclaw":{"adapter":"openclaw","argv":["/absent/agent"]},
        "pi":{"adapter":"pi","argv":["/absent/agent"]}
    });
    doc["spec"]["events"] = json!({});
    doc
}

fn write(path: &Path, bytes: &[u8]) {
    fs::write(path, bytes).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o600)).unwrap();
}

fn descriptor(path: &Path, target: &str, profile: &str) -> Value {
    let output = Command::new(env!("CARGO_BIN_EXE_aw"))
        .args(["config", "descriptor", "--config"])
        .arg(path)
        .args(["--agent", target, "--profile", profile])
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).unwrap()
}

#[test]
fn descriptor_preserves_required_availability_with_a_best_effort_step() {
    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("aw.json");
    let mut doc = document(root.path());
    doc["spec"]["providers"]["audit"] = json!({
        "transport":{"type":"stdio","location":"agent","argv":["/absent/audit"]},
        "timeout_ms":1000,"max_output_bytes":4096
    });
    let audit = json!({
        "id":"record","provider":"audit","effects":["observe"],
        "assurance":"best_effort","on_error":"report"
    });
    doc["spec"]["events"]["tool.before"] = json!({
        "enabled":true,"required":false,"steps":[audit]
    });
    write(&path, &serde_json::to_vec(&doc).unwrap());
    assert_eq!(
        descriptor(&path, "openclaw", OPENCLAW)["availability"],
        "native_fallback"
    );

    let check_required = |doc: &Value| {
        let bytes = serde_json::to_vec(doc).unwrap();
        write(&path, &bytes);
        assert_eq!(
            descriptor(&path, "openclaw", OPENCLAW)["availability"],
            "required"
        );
        let caps = aw_adapter::deployment::profile(OPENCLAW, false)
            .unwrap()
            .capabilities;
        assert!(matches!(
            compile(&bytes, "openclaw", caps, Availability::NativeFallback),
            Err(DescriptorError::Availability)
        ));
    };
    doc["spec"]["events"]["tool.before"]["required"] = json!(true);
    check_required(&doc);

    doc["spec"]["execution"]["explicit_hooks"] = json!(true);
    doc["spec"]["providers"]["check"] = doc["spec"]["providers"]["audit"].clone();
    doc["spec"]["providers"]["check"]["config"] = json!({});
    doc["spec"]["providers"]["check"]["protocol"] = json!("native-hook/v1alpha1");
    doc["spec"]["events"]["tool.before"]["steps"] = json!([{
        "id":"check","provider":"check","native":{},"assurance":"enforce",
        "on_error":"block","match":{"agents":["pi"]}
    }, audit]);
    check_required(&doc);

    doc["spec"]["providers"]["check"]["protocol"] = json!("aw-provider/v1alpha2");
    doc["spec"]["events"]["tool.before"]["budget_ms"] = json!(2150);
    doc["spec"]["events"]["tool.before"]["steps"][0] = json!({
        "id":"check","provider":"check","operation":"inspect","effects":["block"],
        "assurance":"enforce","on_error":"block","match":{"agents":["pi"]}
    });
    check_required(&doc);
}

#[test]
fn mixed_short_policy_selects_availability_per_target() {
    let root = tempfile::tempdir().unwrap();
    let binding = json!({
        "apiVersion":"aw-deployment/v1alpha1","configuration":document(root.path()),"capabilities":{}
    });
    write(
        &root.path().join("aw.deployment.json"),
        &serde_json::to_vec(&binding).unwrap(),
    );
    let path = root.path().join("aw.yaml");
    write(
        &path,
        br#"apiVersion: aw/v1alpha2
providers: {}
hooks:
  tool.before:
    - {id: check, command: [/bin/check], tools: ["native:pi:Bash"], mode: enforce}
    - {id: audit, command: [/bin/audit], tools: ["*"], mode: best_effort}
"#,
    );
    let pi = descriptor(&path, "pi", "pi-worker-hooks");
    let openclaw = descriptor(&path, "openclaw", OPENCLAW);
    assert_eq!(pi["configuration_sha256"], openclaw["configuration_sha256"]);
    assert_eq!(pi["availability"], "required");
    assert_eq!(openclaw["availability"], "native_fallback");
}

#[test]
fn codex_gateway_requires_final_input_for_an_applicable_enforce_step() {
    let root = tempfile::tempdir().unwrap();
    let mut doc = document(root.path());
    doc["spec"]["agents"]["codex"] = json!({
        "adapter":"codex","argv":["/bin/codex","app-server","-c","model_provider=\"gateway\""]
    });
    let binding = json!({
        "apiVersion":"aw-deployment/v1alpha1","configuration":doc,"capabilities":{}
    });
    let deployment = aw_config::Deployment::parse(&serde_json::to_vec(&binding).unwrap()).unwrap();
    let caps = aw_adapter::deployment::profile("codex-gateway-hooks", false)
        .unwrap()
        .capabilities;
    for (tools, required) in [("native:codex:Shell", true), ("native:pi:Bash", false)] {
        let policy = json!({"apiVersion":"aw/v1alpha2","providers":{},"hooks":{"tool.before":[
            {"id":"check","command":["/bin/check"],"tools":[tools],"mode":"enforce"},
            {"id":"audit","command":["/bin/audit"],"tools":["*"],"mode":"best_effort"}
        ]}});
        let expanded = aw_config::ShortPolicy::parse(&serde_json::to_vec(&policy).unwrap())
            .unwrap()
            .expand(&deployment, &[])
            .unwrap();
        let config = expanded.configuration();
        assert_eq!(
            config.as_value()["spec"]["events"]["tool.before"]["required"],
            false
        );
        let routes = aw_adapter::reload::resident_candidate_routes(config, "codex", &caps).unwrap();
        assert_eq!(
            routes.to_policy_value()["require_final_input"] == true,
            required
        );
    }
}
