#[allow(dead_code)]
mod common;

use aw_config::{Deployment, ShortPolicy};
use aw_service::{Binding, LifecyclePhase, Operation};
use common::{Fixture, Running, TIMEOUT};
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::time::Instant;

const FULL: &[u8] = include_bytes!("../../../tests/fixtures/aw.v1alpha2.yaml");
const EMPTY: &[u8] = b"apiVersion: aw/v1alpha2\nproviders: {}\n";

fn call(service: &Running, operation: Operation) -> Value {
    service
        .client
        .call(operation, Instant::now() + TIMEOUT)
        .unwrap()
}

fn provider(fixture: &Fixture, role: &str) -> Value {
    let mut provider = fixture.document()["spec"]["providers"]["policy"].clone();
    provider["transport"]["argv"][2] = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests/fixtures/short_provider.py")
        .to_string_lossy()
        .into_owned()
        .into();
    provider["transport"]["argv"]
        .as_array_mut()
        .unwrap()
        .push(role.into());
    provider["config"] = json!({});
    provider
}

fn write_files(fixture: &Fixture) -> (PathBuf, PathBuf) {
    let policy = fixture.0.join("aw.yaml");
    let binding = fixture.0.join("aw.deployment.json");
    fs::write(&policy, FULL).unwrap();
    let mut configuration = fixture.document();
    configuration["spec"]["providers"] = json!({
        "sec-core":provider(fixture, "security"),
        "tokenless":provider(fixture, "optimizer")
    });
    configuration["spec"]["events"] = json!({});
    let deployment = json!({
        "apiVersion":"aw-deployment/v1alpha1",
        "configuration":configuration,
        "capabilities":{
            "sec-core":serde_json::from_str::<Value>(include_str!("../../../../../providers/agent-sec-core/capabilities.json")).unwrap(),
            "tokenless":serde_json::from_str::<Value>(include_str!("../../../../../providers/tokenless/capabilities.json")).unwrap()
        }
    });
    fs::write(&binding, serde_json::to_vec(&deployment).unwrap()).unwrap();
    (policy, binding)
}

fn expand(policy: &[u8], binding: &Path) -> aw_config::ExpandedPolicy {
    ShortPolicy::parse(policy)
        .unwrap()
        .expand(
            &Deployment::parse(&fs::read(binding).unwrap()).unwrap(),
            aw_adapter::policies(),
        )
        .unwrap()
}

fn bind(fixture: &Fixture, service: &Running) -> Binding {
    let mut operation = fixture.bind_operation();
    let Operation::Bind { capabilities, .. } = &mut operation else {
        unreachable!()
    };
    capabilities.version = "1.1.73".into();
    capabilities.entrypoint = "tui".into();
    capabilities.events.insert(
        "tool.after".into(),
        vec!["observe".into(), "replace_result".into()],
    );
    let binding: Binding = serde_json::from_value(call(service, operation)).unwrap();
    call(
        service,
        Operation::EnableReload {
            instance_id: binding.instance_id.clone(),
        },
    );
    call(
        service,
        Operation::AssociateProcess {
            instance_id: binding.instance_id.clone(),
            pid: std::process::id(),
        },
    );
    call(
        service,
        Operation::BridgeLifecycle {
            instance_id: binding.instance_id.clone(),
            pid: std::process::id(),
            phase: LifecyclePhase::Ready,
            key: String::new(),
        },
    );
    binding
}

fn revision(service: &Running, binding: &Binding) -> String {
    call(service, Operation::Status)["instances"]
        .as_array()
        .unwrap()
        .iter()
        .find(|instance| instance["instance_id"] == binding.instance_id)
        .unwrap()["policy_revision"]
        .as_str()
        .unwrap()
        .into()
}

fn update(service: &Running, policy: &Path, binding: &Path, expected: &str) -> Output {
    Command::new(env!("CARGO_BIN_EXE_aw"))
        .args([
            "update",
            "--socket",
            service.socket.to_str().unwrap(),
            "--agent",
            "target",
            "--policy",
            policy.to_str().unwrap(),
            "--binding",
            binding.to_str().unwrap(),
            "--expected-revision",
            expected,
        ])
        .output()
        .unwrap()
}

#[test]
fn short_policy_updates_preserve_revision_preconditions_and_provider_scope() {
    let fixture = Fixture::new();
    let (policy, binding) = write_files(&fixture);
    let full = expand(FULL, &binding);
    let empty = expand(EMPTY, &binding);
    let full_revision = full.effective_revision();
    let empty_revision = empty.effective_revision();
    let service = Running::start(&fixture, full.configuration().as_value());
    let binding_id = bind(&fixture, &service);
    assert_eq!(revision(&service, &binding_id), full_revision);

    let stale = update(&service, &policy, &binding, &empty_revision);
    assert!(!stale.status.success());
    assert_eq!(revision(&service, &binding_id), full_revision);

    fs::write(&policy, EMPTY).unwrap();
    let output = update(&service, &policy, &binding, &full_revision);
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(revision(&service, &binding_id), empty_revision);

    fs::write(&policy, FULL).unwrap();
    let output = update(&service, &policy, &binding, &empty_revision);
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(revision(&service, &binding_id), full_revision);

    fs::remove_file(&policy).unwrap();
    fs::remove_file(&binding).unwrap();
    let mut event = common::event(&binding_id, "tool.before", "allow");
    event["tool"]["name"] = "Bash".into();
    event["tool"]["native_name"] = "Bash".into();
    event["tool"]["input"] = json!({"command":"printf safe"});
    let handle = common::open(&service.client, &binding_id, event);
    call(
        &service,
        common::invoke(&handle, "sec-core.shell_scan.shell-scan"),
    );
    common::close(&service.client, &handle);

    let calls = fs::read_to_string(fixture.0.join("short-provider-calls.jsonl")).unwrap();
    assert!(!calls.contains("pre_tool"));
    assert!(calls.contains("scan_code"));
    assert!(calls.contains("post_tool"));
}

#[test]
fn sdk_sources_execute_only_their_bound_shell_routes() {
    let fixture = Fixture::new();
    let (policy, binding) = write_files(&fixture);
    let mut deployment: Value = serde_json::from_slice(&fs::read(&binding).unwrap()).unwrap();
    deployment["configuration"]["spec"]["daemon"]["state_dir"] = json!(fixture.state());
    deployment["configuration"]["spec"]["agents"] = json!({});
    for (target, name) in [("language", "shell"), ("profile", "run")] {
        deployment["configuration"]["spec"]["agents"][target] =
            json!({"adapter":"sdk","argv":["/bin/true"]});
        deployment["targets"][target] = json!({"shell_tools":[{
            "native_name":name, "provider_name":name, "input_pointer":"/command"
        }]});
    }
    fs::write(&binding, serde_json::to_vec(&deployment).unwrap()).unwrap();
    let full = expand(FULL, &binding);
    let service = Running::start(&fixture, full.configuration().as_value());
    let sdk = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../sdk/python");
    let output = Command::new("python3")
        .arg("-B")
        .arg(sdk.join("tests/short_policy_consumer.py"))
        .arg(aw_config::service_paths::semantic_socket(&service.socket))
        .arg(policy)
        .arg(env!("CARGO_BIN_EXE_aw"))
        .env("PYTHONPATH", sdk.join("src"))
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let calls = fs::read_to_string(fixture.0.join("short-provider-calls.jsonl")).unwrap();
    let operations: Vec<_> = calls
        .lines()
        .map(|line| serde_json::from_str::<Value>(line).unwrap())
        .filter(|row| row["method"] == "invoke")
        .map(|row| (row["operation"].clone(), row["tool"].clone()))
        .collect();
    let mut expected = Vec::new();
    for (bound, other) in [("shell", "run"), ("run", "shell")] {
        for operation in ["scan_code", "post_tool"] {
            expected.push((json!(operation), json!(bound)));
        }
        expected.push((json!("post_tool"), json!(other)));
    }
    assert_eq!(operations, expected);
}
