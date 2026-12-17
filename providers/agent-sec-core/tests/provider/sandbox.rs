//! Native Bash handoffs through the public AW protocol for single- and two-step profiles.

use super::*;

const HERMES: &str = include_str!("../../examples/aw.hermes-bash-sandbox.yaml");
const PI: &str = include_str!("../../examples/aw.pi-bash-sandbox.yaml");

fn document(template: &str) -> Value {
    serde_yaml_ng::from_str(template).unwrap()
}

fn steps(template: &str) -> Vec<Value> {
    document(template)["spec"]["events"]["tool.before"]["steps"]
        .as_array()
        .unwrap()
        .clone()
}

fn step<'a>(steps: &'a [Value], operation: &str) -> &'a Value {
    steps
        .iter()
        .find(|step| step["operation"] == operation)
        .unwrap()
}

fn example_config(template: &str) -> Value {
    document(template)["spec"]["providers"]["security"]["config"].clone()
}

fn shell_request(template: &str, adapter: &str, tool: &str, operation: &str) -> Value {
    let mut request = invocation();
    let steps = steps(template);
    let selected = step(&steps, operation);
    request["operation"] = json!(operation);
    request["allowed_effects"] = selected["effects"].clone();
    request["config"] = example_config(template);
    // A mapping used by a separate scan_code route must not trigger a scan here.
    if let Some(tools) = request["config"]
        .get_mut("tools")
        .and_then(Value::as_object_mut)
    {
        tools.insert(
            tool.into(),
            json!({"language":"bash","input_pointer":"/command"}),
        );
    }
    request["event"]["agent"]["adapter"] = json!(adapter);
    request["event"]["tool"]["native_name"] = json!(tool);
    request["event"]["tool"]["name"] = json!(tool);
    request["event"]["tool"]["input"] =
        json!({"command":"printf '%s\\n' hello | cat > result.txt","timeout":45});
    request
}

fn forwarded(directory: &support::Directory) -> Value {
    serde_json::from_slice(&std::fs::read(directory.0.join("stdin.bin")).unwrap()).unwrap()
}

#[test]
fn sandbox_examples_match_local_single_step_and_interactive_two_step_profiles() {
    let hermes_steps = steps(HERMES);
    assert_eq!(hermes_steps.len(), 1);
    assert_eq!(hermes_steps[0]["id"], "sandbox-bash");
    assert_eq!(hermes_steps[0]["operation"], "sandbox_bash");
    assert_eq!(hermes_steps[0]["effects"], json!(["replace_input"]));
    assert_eq!(
        hermes_steps[0]["match"]["tools"],
        json!(["native:hermes:terminal"])
    );
    let hermes_doc = document(HERMES);
    assert!(hermes_doc["spec"]["events"]["tool.before"]
        .get("approval_timeout_ms")
        .is_none());
    assert!(hermes_doc["spec"]["providers"]["security"]["config"]
        .get("bash_sandbox_approval")
        .is_none());

    let pi_steps = steps(PI);
    assert_eq!(pi_steps.len(), 2);
    assert_eq!(pi_steps[0]["operation"], "sandbox_bash_approval");
    assert_eq!(pi_steps[0]["effects"], json!(["ask", "block"]));
    assert_eq!(pi_steps[0]["match"], pi_steps[1]["match"]);
    assert_eq!(pi_steps[1]["operation"], "sandbox_bash");
    assert_eq!(pi_steps[1]["effects"], json!(["replace_input", "block"]));
    let pi_doc = document(PI);
    assert!(
        pi_doc["spec"]["events"]["tool.before"]["approval_timeout_ms"]
            .as_u64()
            .is_some_and(|ms| ms > 0 && ms < 300_000)
    );
    assert_eq!(
        pi_doc["spec"]["providers"]["security"]["config"]["bash_sandbox_approval"],
        true
    );

    for template in [HERMES, PI] {
        let parsed = aw_config::Validator::new()
            .unwrap()
            .parse(template.as_bytes())
            .unwrap();
        assert_eq!(
            parsed.as_value()["spec"]["providers"]["security"]["protocol"],
            aw_provider::VERSION
        );
    }

    let coverage = aw_adapter::coverage_cells().unwrap();
    let hermes_chat: Vec<_> = coverage["hermes"]["tool.before"]
        .effects
        .iter()
        .map(|effect| effect.as_str())
        .collect();
    assert!(hermes_chat.contains(&"replace_input"));
    assert!(!hermes_chat.contains(&"ask"));
    let hermes_gateway = aw_adapter::deployment::profile("hermes-gateway-approvals", true)
        .unwrap()
        .capabilities;
    assert!(hermes_gateway.events["tool.before"].contains(&"ask".into()));
    assert!(!hermes_gateway.events["tool.before"].contains(&"replace_input".into()));
    let pi_interactive = aw_adapter::deployment::profile("pi-worker-approvals", true)
        .unwrap()
        .capabilities;
    assert!(pi_interactive.events["tool.before"].contains(&"ask".into()));
    assert!(pi_interactive.events["tool.before"].contains(&"replace_input".into()));
    let pi_worker = aw_adapter::deployment::profile("pi-worker-hooks", true)
        .unwrap()
        .capabilities;
    assert!(!pi_worker.events["tool.before"].contains(&"ask".into()));
}

#[test]
fn sandbox_single_step_prepares_original_shell_text_and_only_replaces_command() {
    for verdict in ["allow", "modify"] {
        let directory = support::Directory::new(json!({
            "stdout":{"verdict":verdict,"decision_id":"test-decision"}
        }));
        let mut request = shell_request(HERMES, "hermes", "terminal", "sandbox_bash");
        let command = request["event"]["tool"]["input"]["command"]
            .as_str()
            .unwrap()
            .to_owned();
        let reply = run(request.clone(), &directory.cli());
        let replacement = &reply["effects"][0];
        assert_eq!(replacement["type"], "replace_input");
        assert_eq!(replacement["input"]["timeout"], 45);
        assert!(replacement["input"]["command"]
            .as_str()
            .unwrap()
            .ends_with("'execute-shell' 'test-decision'"));
        assert!(!reply.to_string().contains(&command));
        let forwarded = forwarded(&directory);
        assert_eq!(forwarded["command"], command);
        assert_eq!(forwarded["cwd"], json!(std::env::current_dir().unwrap()));
        assert_eq!(forwarded["agent_type"], "hermes");
        assert_eq!(forwarded["approval"], "single");
        assert!(forwarded.get("reason_code").is_none());
        assert_eq!(forwarded["invocation_id"].as_str().unwrap().len(), 64);
        request["event"]["tool"]["input"]["workdir"] = json!(directory.0);
        assert_eq!(
            run(request, &directory.cli())["error_code"],
            "shell_cwd_mismatch"
        );
    }
}

#[test]
fn sandbox_single_step_denials_and_prepare_errors_stay_distinct() {
    for (verdict, block_reason) in [
        ("step_up", "shell_approval_not_granted"),
        ("deny", "shell_denied"),
        ("defer", "shell_denied"),
    ] {
        let directory = support::Directory::new(json!({"stdout":{"verdict":verdict}}));
        let request = shell_request(HERMES, "hermes", "terminal", "sandbox_bash");
        let mut unblocked = request.clone();
        unblocked["allowed_effects"] = json!(["replace_input"]);
        assert_eq!(run(unblocked, &directory.cli())["error_code"], block_reason);
        let mut blocked = request;
        blocked["allowed_effects"] = json!(["replace_input", "block"]);
        assert_eq!(
            run(blocked, &directory.cli())["effects"],
            json!([{"type":"block","reason_code":block_reason}])
        );
    }
    let directory = support::Directory::new(json!({"stdout":{"verdict":"allow"}}));
    assert_eq!(
        run(
            shell_request(HERMES, "hermes", "terminal", "sandbox_bash"),
            &directory.cli()
        )["error_code"],
        "invalid_shell_handoff"
    );
    for (exit, expected) in [
        (1, "shell_prepare_rejected"),
        (74, "shell_denial_receipt_failed"),
        (77, "shell_approval_not_granted"),
    ] {
        let directory = support::Directory::new(json!({
            "stdout":{"verdict":"allow","decision_id":"test-decision"},
            "stderr":"private diagnostic",
            "exit":exit
        }));
        let reply = run(
            shell_request(HERMES, "hermes", "terminal", "sandbox_bash"),
            &directory.cli(),
        );
        assert_eq!(reply["error_code"], expected);
        assert!(reply.get("effects").is_none());
        assert!(!reply.to_string().contains("private diagnostic"));
    }
    // A rejected step-up publishes a block only when that block is admitted.
    let directory = support::Directory::new(json!({"exit":77,"stderr":"private"}));
    let mut request = shell_request(HERMES, "hermes", "terminal", "sandbox_bash");
    request["allowed_effects"] = json!(["replace_input", "block"]);
    assert_eq!(
        run(request, &directory.cli())["effects"],
        json!([{"type":"block","reason_code":"shell_approval_not_granted"}])
    );
}

#[test]
fn sandbox_two_step_confirm_asks_with_the_evaluated_command_and_permissions() {
    let directory = support::Directory::new(json!({"stdout":{
        "verdict":"step_up",
        "reason":"Security policy requires one-time approval.\nCommand: printf target",
        "requested_permissions":{"filesystem":["/tmp/work"],"network":["off"]}
    }}));
    let request = shell_request(PI, "pi", "bash", "sandbox_bash_approval");
    let reply = run(request.clone(), &directory.cli());
    let ask = &reply["effects"][0];
    assert_eq!(ask["type"], "ask");
    assert_eq!(ask["reason_code"], "shell_step_up");
    assert!(ask["text"].as_str().unwrap().contains("printf target"));
    assert_eq!(
        ask["requested_permissions"],
        json!({"filesystem":["/tmp/work"],"network":["off"]})
    );
    let sent = forwarded(&directory);
    assert_eq!(sent["approval"], "request");
    assert!(sent.get("reason_code").is_none());
    assert_eq!(sent["command"], "printf '%s\\n' hello | cat > result.txt");

    for verdict in ["allow", "modify"] {
        let directory = support::Directory::new(json!({"stdout":{"verdict":verdict}}));
        assert_eq!(run(request.clone(), &directory.cli())["effects"], json!([]));
        assert_eq!(forwarded(&directory)["approval"], "request");
    }
    for verdict in ["deny", "defer"] {
        let directory = support::Directory::new(json!({"stdout":{"verdict":verdict}}));
        assert_eq!(
            run(request.clone(), &directory.cli())["effects"],
            json!([{"type":"block","reason_code":"shell_denied"}])
        );
    }
    let directory = support::Directory::new(json!({"stdout":{"verdict":"step_up"}}));
    let mut unadmitted = request;
    unadmitted["allowed_effects"] = json!(["block"]);
    assert_eq!(
        run(unadmitted, &directory.cli())["error_code"],
        "approval_not_admitted"
    );
}

#[test]
fn sandbox_confirm_preserves_a_full_unicode_prompt_and_surfaces_receipt_errors() {
    let request = shell_request(PI, "pi", "bash", "sandbox_bash_approval");
    let reason = "🧪".repeat(4096);
    let stdout =
        json!({"verdict":"step_up","reason":reason,"requested_permissions":{"network":["off"]}})
            .to_string();
    let directory = support::Directory::new(json!({"raw":stdout}));
    let reply = run(request.clone(), &directory.cli());
    assert_eq!(reply["effects"][0]["text"], reason);

    for (exit, expected) in [
        (1, "shell_prepare_rejected"),
        (74, "shell_denial_receipt_failed"),
    ] {
        let directory = support::Directory::new(json!({"exit":exit}));
        let reply = run(request.clone(), &directory.cli());
        assert_eq!(reply["error_code"], expected);
        assert!(reply.get("effects").is_none());
    }
}

#[test]
fn sandbox_confirm_rejects_incomplete_approval_displays_without_asking() {
    let request = shell_request(PI, "pi", "bash", "sandbox_bash_approval");
    let launch = "Command: \"echo ok\"\nWorking directory: \"/work\"";
    for reply in [
        json!({"requested_permissions":{"network":["off"]}}),
        json!({"reason":"  ","requested_permissions":{"network":["off"]}}),
        json!({"reason":launch}),
        json!({"reason":launch,"requested_permissions":{}}),
        json!({"reason":launch,"requested_permissions":{"filesystem":["read /work"]}}),
        json!({"reason":launch,"requested_permissions":{"network":[]}}),
        json!({"reason":launch,"requested_permissions":{"network":["off"],"filesystem":["  "]}}),
    ] {
        let mut output = reply;
        output["verdict"] = json!("step_up");
        let directory = support::Directory::new(json!({"stdout":output}));
        let result = run(request.clone(), &directory.cli());
        assert_eq!(result["error_code"], "incomplete_shell_approval");
        assert!(result.get("effects").is_none());
    }
}

#[test]
fn sandbox_separates_the_call_identity_from_the_full_tool_input() {
    let send = |request| {
        let directory = support::Directory::new(json!({
            "stdout":{"verdict":"allow","decision_id":"test-decision"}
        }));
        run(request, &directory.cli());
        forwarded(&directory)
    };
    let confirm = send(shell_request(PI, "pi", "bash", "sandbox_bash_approval"));
    let mut request = shell_request(PI, "pi", "bash", "sandbox_bash");
    request["request_id"] = json!("wrap-2");
    let wrap = send(request.clone());
    assert_eq!(wrap["invocation_id"], confirm["invocation_id"]);
    assert_eq!(wrap["input_sha256"], confirm["input_sha256"]);
    assert_eq!(wrap["input_sha256"].as_str().unwrap().len(), 64);

    let mut retry = request.clone();
    retry["event"]["tool"]["call_id"] = json!("fresh-call-id");
    let retried = send(retry);
    assert_ne!(retried["invocation_id"], confirm["invocation_id"]);
    assert_eq!(retried["input_sha256"], confirm["input_sha256"]);

    request["event"]["tool"]["input"]["timeout"] = json!(90);
    let changed = send(request.clone());
    assert_eq!(changed["invocation_id"], confirm["invocation_id"]);
    assert_ne!(changed["input_sha256"], confirm["input_sha256"]);
    request["event"]["session_id"] = json!("other-session");
    let other = send(request);
    assert_ne!(other["invocation_id"], changed["invocation_id"]);
    assert_eq!(other["input_sha256"], changed["input_sha256"]);
}

#[test]
fn sandbox_two_step_wrap_publishes_a_handoff_only_after_the_grant() {
    for verdict in ["allow", "modify", "step_up"] {
        let directory = support::Directory::new(json!({
            "stdout":{"verdict":verdict,"decision_id":"test-decision"}
        }));
        let reply = run(
            shell_request(PI, "pi", "bash", "sandbox_bash"),
            &directory.cli(),
        );
        let replacement = &reply["effects"][0];
        assert_eq!(replacement["type"], "replace_input");
        assert_eq!(replacement["input"]["timeout"], 45);
        assert!(replacement["input"]["command"]
            .as_str()
            .unwrap()
            .ends_with("'execute-shell' 'test-decision'"));
        let forwarded = forwarded(&directory);
        assert_eq!(forwarded["approval"], "granted");
        assert!(forwarded.get("reason_code").is_none());
        assert_eq!(forwarded["agent_type"], "pi");
    }
    for verdict in ["deny", "defer"] {
        let directory = support::Directory::new(json!({"stdout":{"verdict":verdict}}));
        assert_eq!(
            run(
                shell_request(PI, "pi", "bash", "sandbox_bash"),
                &directory.cli()
            )["effects"],
            json!([{"type":"block","reason_code":"shell_denied"}])
        );
    }
    let directory = support::Directory::new(json!({"stdout":{"verdict":"allow"}}));
    assert_eq!(
        run(
            shell_request(PI, "pi", "bash", "sandbox_bash"),
            &directory.cli()
        )["error_code"],
        "invalid_shell_handoff"
    );
    for (response, expected) in [
        (
            json!({"exit":1,"stderr":"private"}),
            "shell_prepare_rejected",
        ),
        (
            json!({"exit":74,"stderr":"private"}),
            "shell_denial_receipt_failed",
        ),
    ] {
        let directory = support::Directory::new(response);
        assert_eq!(
            run(
                shell_request(PI, "pi", "bash", "sandbox_bash"),
                &directory.cli()
            )["error_code"],
            expected
        );
    }
    let directory = support::Directory::new(json!({"exit":77,"stderr":"private"}));
    assert_eq!(
        run(
            shell_request(PI, "pi", "bash", "sandbox_bash"),
            &directory.cli()
        )["effects"],
        json!([{"type":"block","reason_code":"shell_approval_not_granted"}])
    );
    let directory = support::Directory::new(json!({
        "stdout":{"verdict":"allow","decision_id":"test-decision"}
    }));
    let mut request = shell_request(PI, "pi", "bash", "sandbox_bash");
    request["event"]["tool"]["input"]["workdir"] = json!(directory.0);
    assert_eq!(
        run(request, &directory.cli())["effects"],
        json!([{"type":"block","reason_code":"shell_cwd_mismatch"}])
    );
}

#[test]
fn sandbox_response_preserves_bounded_unique_permission_entries() {
    let shared = "p".repeat(124);
    let entries: Vec<String> = (0..32).map(|i| format!("{shared}{i:04x}")).collect();
    let directory = support::Directory::new(json!({"stdout":{
        "verdict":"step_up",
        "reason":"permission details",
        "requested_permissions":{"filesystem":entries,"network":["off"]}
    }}));
    let reply = run(
        shell_request(PI, "pi", "bash", "sandbox_bash_approval"),
        &directory.cli(),
    );
    let returned = reply["effects"][0]["requested_permissions"]["filesystem"]
        .as_array()
        .unwrap();
    assert_eq!(returned.len(), 32);
    assert_eq!(returned, &json!(entries).as_array().unwrap().clone());
    assert!(returned
        .iter()
        .all(|entry| entry.as_str().unwrap().len() <= 512));

    // The provider must reject an unfaithful CLI response instead of emitting a schema violation.
    for invalid in [
        json!({"filesystem":[entries[0], entries[0]]}),
        json!({"filesystem":[format!("{}{}", "p".repeat(510), "abcd")]}),
    ] {
        let directory = support::Directory::new(json!({"stdout":{
            "verdict":"step_up",
            "reason":"permission details",
            "requested_permissions":{"filesystem":invalid["filesystem"],"network":["off"]}
        }}));
        let input = encode(shell_request(PI, "pi", "bash", "sandbox_bash_approval"));
        let mut output = Vec::new();
        assert!(aw_provider_sec_core::run(
            &mut Cursor::new(input),
            &mut output,
            &directory.cli(),
            Path::new("/unused-sec-core.sock"),
            Duration::from_secs(2),
        )
        .is_err());
        assert!(output.is_empty());
    }
}

#[test]
fn sandbox_requires_explicit_shell_routing_before_preparing_a_command() {
    for (key, value) in [
        ("bash_sandbox", json!([])),
        ("bash_sandbox", json!(["*"])),
        ("bash_sandbox", json!(["native:qoder:*"])),
        ("bash_sandbox", json!(["file_read"])),
        ("bash_sandbox", json!(["native:qoder"])),
    ] {
        let directory = support::Directory::new(json!({}));
        let mut request = invocation();
        request["operation"] = json!("sandbox_bash");
        request["allowed_effects"] = json!(["replace_input"]);
        request["config"].as_object_mut().unwrap().remove("tools");
        request["config"][key] = value;
        assert_eq!(
            run(request, &directory.cli())["error_code"],
            "invalid_bash_sandbox_config"
        );
        assert!(!directory.0.join("stdin.bin").exists());
    }
    let directory = support::Directory::new(json!({}));
    let mut request = invocation();
    request["operation"] = json!("sandbox_bash");
    request["allowed_effects"] = json!(["replace_input"]);
    request["config"].as_object_mut().unwrap().remove("tools");
    request["config"]["bash_sandbox_approval"] = json!(true);
    assert_eq!(
        run(request, &directory.cli())["error_code"],
        "invalid_bash_sandbox_config"
    );

    let directory = support::Directory::new(json!({}));
    let mut request = invocation();
    request["operation"] = json!("sandbox_bash");
    request["allowed_effects"] = json!(["replace_input"]);
    request["config"].as_object_mut().unwrap().remove("tools");
    request["config"]["bash_sandbox"] = json!(["native:pi:Bash"]);
    assert_eq!(
        run(request, &directory.cli())["error_code"],
        "unexpected_shell_tool"
    );
    assert!(!directory.0.join("stdin.bin").exists());

    let directory = support::Directory::new(json!({}));
    let mut request = invocation();
    request["operation"] = json!("sandbox_bash_approval");
    request["allowed_effects"] = json!(["ask", "block"]);
    request["config"].as_object_mut().unwrap().remove("tools");
    request["config"]["bash_sandbox"] = json!(["native:qoder:Bash"]);
    assert_eq!(
        run(request, &directory.cli())["error_code"],
        "bash_sandbox_approval_not_configured"
    );
    assert!(!directory.0.join("stdin.bin").exists());
}
