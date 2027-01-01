//! Use the same approval policy and SDK registration for socket and worker tests.

use super::service::{
    Availability, Capabilities, Operation, ProcessIdentity, RegistrationCommand,
    RegistrationHandle, RegistrationKey, RegistrationOwner, SDK_VERSION,
};
use serde_json::{json, Value};
use std::{collections::BTreeMap, path::Path};

pub fn configuration(mode: &str, timeout: u64) -> Vec<u8> {
    let mut doc = aw_config::Validator::new()
        .unwrap()
        .parse(include_bytes!(
            "../../../aw-config/examples/aw.minimal.yaml"
        ))
        .unwrap()
        .as_value()
        .clone();
    let python = std::env::split_paths(&std::env::var_os("PATH").unwrap())
        .map(|p| p.join("python3"))
        .find(|p| p.is_file())
        .unwrap()
        .canonicalize()
        .unwrap();
    let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/approval_release.py");
    if mode == "slow" {
        doc["spec"]["daemon"]["limits"] = json!({"calls":1});
    }
    doc["spec"]["agents"] = json!({"target":{"adapter":"sdk","argv":["/bin/true"]}});
    doc["spec"]["providers"]["policy"] = json!({
        "protocol":aw_provider::VERSION, "config":{"policy":"private"}, "timeout_ms":5000,
        "max_output_bytes":4096,
        "transport":{"type":"stdio","location":"agent","argv":[python,"-I",script,mode]}
    });
    doc["spec"]["events"] = json!({
        "tool.before":{"enabled":true,"approval_timeout_ms":timeout,"steps":[
            {"id":"confirm","provider":"policy","operation":"confirm","effects":["ask"],"on_error":"block"},
            {"id":"wrap","provider":"policy","operation":"wrap","effects":["replace_input"],"on_error":"block"}]}
    });
    serde_json::to_vec(&doc).unwrap()
}

pub fn register(directory: &Path, rpc: impl Fn(Operation) -> Value) -> (String, String) {
    let pid = std::process::id();
    let process = ProcessIdentity::read(pid).unwrap();
    let cwd = directory.to_str().unwrap().to_owned();
    let registration = rpc(Operation::Registration {
        command: RegistrationCommand::RegisterSdk {
            key: RegistrationKey {
                request_id: "root".into(),
                owner: RegistrationOwner {
                    pid,
                    start_ticks: process.metadata()["start_ticks"].as_str().unwrap().into(),
                },
            },
            cwd: cwd.clone(),
            environment: BTreeMap::new(),
            target: "target".into(),
            config: None,
            sdk_version: SDK_VERSION.into(),
            availability: Availability::Required,
            tool_sources: None,
            profile_digests: None,
            callback_windows: BTreeMap::new(),
            scope_reload: false,
            capabilities: Capabilities {
                adapter: "sdk".into(),
                version: "aw-hook-source/v1".into(),
                entrypoint: "application".into(),
                failure_actions: BTreeMap::new(),
                post_permission: true,
                events: BTreeMap::from([(
                    "tool.before".into(),
                    vec!["block".into(), "ask".into(), "replace_input".into()],
                )]),
            },
        },
    });
    let handle: RegistrationHandle =
        serde_json::from_value(registration["handle"].clone()).unwrap();
    let root = handle.binding.instance_id.clone();
    rpc(Operation::Registration {
        command: RegistrationCommand::Ready {
            handle,
            policy_revision: registration["policy_revision"].as_str().unwrap().into(),
        },
    });
    let scope = open_scope(&root, cwd, rpc);
    (root, scope)
}

pub fn open_scope(root: &str, cwd: String, rpc: impl Fn(Operation) -> Value) -> String {
    let opened = rpc(Operation::OpenScope {
        parent_id: root.into(),
        pid: std::process::id(),
        cwd,
        environment: BTreeMap::new(),
    });
    let scope = opened["instance_id"].as_str().unwrap().to_owned();
    rpc(Operation::ScopePolicy {
        instance_id: scope.clone(),
    });
    rpc(Operation::AcknowledgeScope {
        instance_id: scope.clone(),
    });
    scope
}
