//! Diagnostics share the daemon socket without requiring CLI or scanner configuration.

use super::*;

fn example() -> Value {
    serde_yaml_ng::from_str(include_str!("../../examples/aw.violations.yaml")).unwrap()
}

fn daemon(request: Value) -> Value {
    protocol::run(
        request,
        Path::new(""),
        Path::new("/run/agent-sec-core/daemon.sock"),
        Duration::from_secs(2),
    )
}

#[test]
fn diagnostic_only_example_needs_no_cli_or_scanner() {
    let example = example();
    let spec = &example["spec"];
    let [step] = spec["events"]["tool.after"]["steps"]
        .as_array()
        .unwrap()
        .as_slice()
    else {
        panic!("expected only the diagnostic step");
    };
    let provider = &spec["providers"]["security"];
    assert_eq!(step["provider"], "security");
    assert_eq!(step["operation"], "inject_violation_reason");
    assert_eq!(
        provider["transport"]["argv"],
        json!([
            "/absolute/path/to/aw-provider-sec-core",
            "--transport",
            "daemon",
            "--socket",
            "/run/agent-sec-core/daemon.sock"
        ])
    );
    assert_eq!(provider["include_process_identity"], true);
    assert!(step.get("match").is_none());
    assert!(spec["events"]["tool.after"].get("match").is_none());
    assert!(provider["config"].get("pii").is_none());
    let response =
        daemon(json!({"api_version":VERSION,"method":"describe","request_id":"describe"}));
    assert!(response["operations"]
        .as_array()
        .unwrap()
        .iter()
        .any(|op| op
            == &json!(
                {"name": step["operation"], "events":["tool.after"], "effects":step["effects"]}
            )));
    let offline = protocol::run(
        json!({"api_version":VERSION,"method":"describe","request_id":"d"}),
        Path::new(""),
        Path::new(""),
        Duration::from_secs(2),
    );
    assert_eq!(
        offline["operations"],
        json!([
            {"name":"check_session_dir","events":["tool.before"],"effects":["observe","block"]}
        ])
    );

    let mut req = protocol::invocation(
        "lookup",
        "inject_violation_reason",
        provider["config"].clone(),
        json!({
            "name":"tool.after","agent":{"adapter":"qwenpaw","binding_id":"target","instance_id":"instance"},
            "session_id":"session","tool":{"name":"lookup","native_name":"lookup","call_id":"call",
                "input":{},"result":{"content":[{"type":"text","text":"error"}]},
                "result_projection":{"text":"error","status":"error","content_origin":"api_response"}},"native":{}
        }),
    );
    req["allowed_effects"] = step["effects"].clone();
    assert_eq!(daemon(req.clone())["effects"][0]["type"], "observe");
    for (field, value, code) in [
        ("config", config(), "violation_diagnostic_not_configured"),
        ("allowed_effects", json!(["observe"]), "effect_not_admitted"),
        (
            "allowed_effects",
            json!(["replace_result"]),
            "effect_not_admitted",
        ),
    ] {
        let mut invalid = req.clone();
        invalid[field] = value;
        assert_eq!(daemon(invalid)["error_code"], code);
    }
    let mut before = invocation();
    before["config"] = provider["config"].clone();
    before["operation"] = step["operation"].clone();
    assert_eq!(
        daemon(before.clone())["error_code"],
        "unsupported_operation_event"
    );
    before["operation"] = json!("check_session_dir");
    assert_eq!(daemon(before)["error_code"], "session_dir_not_configured");
}

#[test]
fn diagnostics_use_only_the_configured_daemon_socket() {
    let req = json!({"api_version":VERSION,"method":"validate_config","request_id":"v",
        "config":example()["spec"]["providers"]["security"]["config"]});
    assert_eq!(daemon(req.clone())["status"], "ok");
    assert_eq!(
        protocol::run(
            req.clone(),
            Path::new(""),
            Path::new(""),
            Duration::from_secs(2)
        )["error_code"],
        "socket_path_required"
    );
    for value in [
        json!({"socket":"/run/private/file-denial.sock"}),
        json!({"tool":"read_file"}),
        json!(false),
    ] {
        let mut invalid = req.clone();
        invalid["config"]["violation_diagnostic"] = value;
        assert_eq!(daemon(invalid)["error_code"], "invalid_config");
    }
}
