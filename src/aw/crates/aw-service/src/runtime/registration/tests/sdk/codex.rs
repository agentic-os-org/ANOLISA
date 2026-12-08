//! Strict PostToolUse delivery follows the Host's native tool selection.

use super::*;

#[test]
fn strict_unprojected_result_only_withholds_for_selected_tools() {
    let mut f = Fixture::new();
    let mut doc: Value = serde_json::from_slice(&f.runtime.bytes).unwrap();
    doc["spec"]["agents"]["target"] = json!({
        "adapter":"codex","argv":["/bin/true","app-server","-c","model_provider=\"gateway\""]
    });
    let calls = f.directory.path().join("calls.jsonl");
    let argv = doc["spec"]["providers"]["policy"]["transport"]["argv"]
        .as_array_mut()
        .unwrap();
    argv.truncate(2);
    argv.extend([
        json!(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/codex_policy.py")),
        json!("observe"),
        json!(calls),
    ]);
    doc["spec"]["events"] = json!({"tool.after":{"enabled":true,"required":true,"steps":[{
        "id":"scan","provider":"policy","operation":"record","effects":["observe","replace_result"],
        "on_error":"withhold_result","match":{"tools":["native:codex:Bash"]}
    }]}});
    f.runtime = Runtime::new(
        serde_json::to_vec(&doc).unwrap(),
        &f.directory.path().join("codex-audit"),
        Arc::new(AtomicBool::new(false)),
    )
    .unwrap();
    let mut cmd = command(&f, "strict-result", Availability::Required);
    let RegistrationCommand::RegisterSdk { capabilities, .. } = &mut cmd else {
        unreachable!()
    };
    *capabilities = aw_adapter::deployment::profile("codex-gateway-hooks", false)
        .unwrap()
        .capabilities
        .into();
    let (_, id) = registered_task(&f, cmd);

    for (tool, expected) in [
        ("mcp__fixture__echo", json!({})),
        (
            "Bash",
            json!({"continue": false, "reason": "AW result withheld"}),
        ),
    ] {
        let operation = Operation::SdkCallback {
            instance_id: id.clone(),
            event: "tool.after".into(),
            step_id: "scan".into(),
            native_input: json!({"hook_event_name":"PostToolUse","cwd":f.directory.path(),
                "session_id":"session","tool_use_id":tool,"tool_name":tool,"tool_input":{},
                "tool_response":{"content":[{"type":"image","data":"AAAA","mimeType":"image/png"}]}}),
            close: false,
        };
        let reply = f
            .runtime
            .handle(
                operation,
                Instant::now() + Duration::from_secs(5),
                &AtomicBool::new(false),
            )
            .unwrap();
        assert_eq!(reply["code"], 0);
        let output: Vec<u8> = serde_json::from_value(reply["stdout"].clone()).unwrap();
        assert_eq!(serde_json::from_slice::<Value>(&output).unwrap(), expected);
    }
    let calls = fs::read_to_string(calls).unwrap();
    let recorded: Vec<Value> = calls
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(recorded.len(), 1);
    assert_eq!(recorded[0]["event"]["tool"]["native_name"], "Bash");
}
