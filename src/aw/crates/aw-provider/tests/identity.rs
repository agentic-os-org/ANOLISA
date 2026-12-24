use aw_provider::{Error, IdentityContext, Protocol, Provenance, VERSION};
use serde_json::{json, Value};

fn invocation() -> Value {
    json!({
        "api_version": VERSION, "method": "invoke", "request_id": "call", "operation": "check",
        "config": {}, "config_revision": "a".repeat(64), "budget_ms": 500,
        "allowed_effects": ["observe"],
        "event": {"name": "tool.before",
            "agent": {"adapter": "sdk", "binding_id": "app", "instance_id": "task"},
            "session_id": "session", "native": {},
            "tool": {"name": "bash", "native_name": "Bash", "call_id": "call",
                     "input": {"command": "ls"}, "result": null}}
    })
}

#[test]
fn invocation_digest_binds_all_identity_layers_and_event() {
    let protocol = Protocol::new().unwrap();
    let context = IdentityContext {
        instance_id: "root".into(),
        startup_generation: Some("generation".into()),
        provenance: Provenance::PeerVerified,
        task_id: Some("task".into()),
    };
    let checked = protocol
        .bind_runtime_invocation(invocation(), &context)
        .unwrap();
    protocol
        .parse_request(&checked.wire_bytes(false).unwrap())
        .unwrap();
    let value = checked.as_value();
    for (pointer, replacement) in [
        ("/identity/configuration/deployment_id", json!("elsewhere")),
        ("/identity/instance/provenance", json!("platform_confirmed")),
        (
            "/identity/session/binding_generation",
            json!("0".repeat(64)),
        ),
        ("/identity/invocation/input_sha256", json!("b".repeat(64))),
        ("/event/native", json!({"reported": true})),
    ] {
        let mut changed = value.clone();
        *changed.pointer_mut(pointer).unwrap() = replacement;
        assert!(
            protocol
                .parse_request(&serde_json::to_vec(&changed).unwrap())
                .is_err(),
            "{pointer}"
        );
    }
    let mut unknown = value.clone();
    unknown["identity"]["session"]["unrecognized"] = json!(false);
    assert!(matches!(
        protocol.parse_request(&serde_json::to_vec(&unknown).unwrap()),
        Err(Error::Invalid("request schema mismatch")),
    ));
    let mut missing = value.clone();
    missing.as_object_mut().unwrap().remove("identity");
    assert!(matches!(
        protocol.parse_request(&serde_json::to_vec(&missing).unwrap()),
        Err(Error::Invalid("request schema mismatch")),
    ));
}

#[test]
fn invocation_identity_preserves_the_event_tool_name_limit() {
    let protocol = Protocol::new().unwrap();
    let context = IdentityContext {
        instance_id: "task".into(),
        startup_generation: None,
        provenance: Provenance::PeerVerified,
        task_id: None,
    };
    for length in [512, 513, 1024] {
        let mut request = invocation();
        request["event"]["tool"]["name"] = json!("t".repeat(length));
        protocol
            .bind_runtime_invocation(request, &context)
            .unwrap_or_else(|error| panic!("length {length}: {error}"));
    }
    let mut request = invocation();
    request["event"]["tool"]["name"] = json!("t".repeat(1025));
    assert!(protocol.bind_runtime_invocation(request, &context).is_err());
}

#[test]
fn obligations_require_the_identity_of_their_authorized_action() {
    let protocol = Protocol::new().unwrap();
    let context = IdentityContext {
        instance_id: "root".into(),
        startup_generation: Some("generation".into()),
        provenance: Provenance::PeerVerified,
        task_id: Some("task".into()),
    };
    let identity = protocol
        .bind_runtime_invocation(invocation(), &context)
        .unwrap()
        .as_value()["identity"]
        .clone();
    let request = json!({
        "api_version": VERSION, "method": "execute_obligation", "request_id": "action",
        "operation": "checkpoint", "config": {}, "config_revision": "a".repeat(64),
        "budget_ms": 500, "event_name": "tool.before", "identity": identity,
        "binding": {"session_id":"session", "instance_id":"task", "workspace_id":"workspace",
            "task_version":"request-1", "candidate_id":"candidate", "config_revision":"a".repeat(64)},
        "obligation": {"kind":"snapshot"}
    });
    protocol.bind_obligation(request.clone()).unwrap();
    let mut missing = request;
    missing.as_object_mut().unwrap().remove("identity");
    assert!(protocol.bind_obligation(missing).is_err());
}

#[test]
fn legacy_descriptions_report_protocol_version_mismatch() {
    let protocol = Protocol::new().unwrap();
    let describe = protocol
        .parse_request(
            &serde_json::to_vec(&json!({
                "api_version":VERSION, "method":"describe", "request_id":"describe"
            }))
            .unwrap(),
        )
        .unwrap();
    let reply = json!({"api_version":"aw-provider/v1alpha1","request_id":"describe","status":"ok","operations":[]});
    assert!(matches!(
        protocol.check_response(&describe, &serde_json::to_vec(&reply).unwrap()),
        Err(Error::VersionMismatch),
    ));
}

#[test]
fn process_reference_requires_verified_identity_and_binds_to_the_digest() {
    let protocol = Protocol::new().unwrap();
    let mut context = IdentityContext {
        instance_id: "root".into(),
        startup_generation: Some("generation".into()),
        provenance: Provenance::PeerVerified,
        task_id: Some("task".into()),
    };
    let process = aw_provider::LinuxProcess {
        pid: 42,
        start_ticks: 456,
        pid_namespace: "pid:[123]".into(),
        boot_id: "12345678-1234-1234-1234-123456789abc".into(),
    };
    let bind = |context: &IdentityContext| {
        protocol.bind_runtime_invocation_with_process(invocation(), context, Some(&process))
    };
    let mut value = bind(&context).unwrap().as_value().clone();
    let target = "/identity/instance/managed_target";
    value.pointer_mut(target).unwrap()["reference"]["pid"] = json!(43);
    assert!(matches!(
        protocol.parse_request(&serde_json::to_vec(&value).unwrap()),
        Err(Error::Invalid("invocation binding mismatch"))
    ));
    value.as_object_mut().unwrap().remove("input_digest");
    for (field, invalid) in [
        ("pid", json!(0)),
        ("start_ticks", json!("456")),
        ("pid_namespace", json!("123")),
        ("boot_id", json!("unknown")),
        ("extra", json!(true)),
    ] {
        let mut changed = value.clone();
        changed.pointer_mut(target).unwrap()["reference"][field] = invalid;
        assert!(protocol.bind_invocation(changed).is_err(), "{field}");
    }
    let mut bare = value.clone();
    bare.pointer_mut(target).unwrap()["reference"] = json!("43");
    assert!(protocol.bind_invocation(bare).is_err());
    value.pointer_mut(target).unwrap()["provenance"] = json!("platform_confirmed");
    assert!(protocol.bind_invocation(value.clone()).is_err());
    *value.pointer_mut(target).unwrap() = json!({
        "kind": "opaque", "reference": "legacy", "provenance": "peer_verified"
    });
    protocol.bind_invocation(value).unwrap();
    context.provenance = Provenance::ApplicationReported;
    assert!(bind(&context).is_err());
    context.provenance = Provenance::PlatformConfirmed;
    context.startup_generation = None;
    assert!(bind(&context).is_err());
}
