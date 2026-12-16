//! The same Provider prepares both native tool shapes through the public AW protocol.

use super::*;

#[test]
fn sandbox_prepares_original_shell_text_and_only_replaces_command() {
    let directory = support::Directory::new(json!({"stdout":{"decision_id":"test-decision"}}));
    for (adapter, tool, template) in [
        (
            "hermes",
            "terminal",
            include_str!("../../examples/aw.hermes-bash-sandbox.yaml"),
        ),
        (
            "pi",
            "bash",
            include_str!("../../examples/aw.pi-bash-sandbox.yaml"),
        ),
    ] {
        let mut request = invocation();
        let command = "printf '%s\n' hello | cat > result.txt";
        request["operation"] = json!("sandbox_bash");
        let document: Value = serde_yaml_ng::from_str(template).unwrap();
        let step = &document["spec"]["events"]["tool.before"]["steps"][0];
        request["allowed_effects"] = step["effects"].clone();
        request["config"] = document["spec"]["providers"]["security"]["config"].clone();
        assert_eq!(request["config"]["bash_sandbox"], step["match"]["tools"]);
        // A mapping used by a separate scan_code route must not trigger a scan here.
        request["config"]["tools"][tool] = json!({"language":"bash","input_pointer":"/command"});
        request["event"]["agent"]["adapter"] = json!(adapter);
        request["event"]["tool"]["native_name"] = json!(tool);
        request["event"]["tool"]["name"] = json!(tool);
        request["event"]["tool"]["input"] = json!({"command":command,"timeout":45});
        let reply = run(request.clone(), &directory.cli());
        let replacement = &reply["effects"][0];
        assert_eq!(replacement["type"], "replace_input");
        assert_eq!(replacement["input"]["timeout"], 45);
        assert!(replacement["input"]["command"]
            .as_str()
            .unwrap()
            .ends_with("'execute-shell' 'test-decision'"));
        assert!(!reply.to_string().contains(command));
        let forwarded: Value =
            serde_json::from_slice(&std::fs::read(directory.0.join("stdin.bin")).unwrap()).unwrap();
        assert_eq!(forwarded["command"], command);
        assert_eq!(forwarded["cwd"], json!(std::env::current_dir().unwrap()));
        assert_eq!(forwarded["agent_type"], adapter);
        assert_eq!(forwarded["invocation_id"].as_str().unwrap().len(), 64);
        request["event"]["tool"]["input"]["workdir"] = json!(directory.0);
        let reply = run(request, &directory.cli());
        if adapter == "pi" {
            assert_eq!(
                reply["effects"],
                json!([{"type":"block","reason_code":"shell_cwd_mismatch"}])
            );
        } else {
            assert_eq!(reply["error_code"], "shell_cwd_mismatch");
            assert!(reply.get("effects").is_none());
        }
    }
}

#[test]
fn sandbox_examples_pass_complete_configuration_admission() {
    for template in [
        include_str!("../../examples/aw.hermes-bash-sandbox.yaml"),
        include_str!("../../examples/aw.pi-bash-sandbox.yaml"),
    ] {
        let document = aw_config::Validator::new()
            .unwrap()
            .parse(template.as_bytes())
            .unwrap();
        assert_eq!(
            document.as_value()["spec"]["providers"]["security"]["protocol"],
            aw_provider::VERSION
        );
    }
}

#[test]
fn sandbox_does_not_publish_a_handoff_after_prepare_failure() {
    let mut request = invocation();
    request["operation"] = json!("sandbox_bash");
    request["allowed_effects"] = json!(["replace_input"]);
    request["config"]["bash_sandbox"] = json!(["native:qoder:Bash"]);
    request["config"].as_object_mut().unwrap().remove("tools");
    for (exit, expected) in [
        (1, "shell_prepare_rejected"),
        (74, "shell_denial_receipt_failed"),
    ] {
        let directory = support::Directory::new(json!({
            "stdout":{"decision_id":"test-decision"},
            "stderr":"private diagnostic",
            "exit":exit
        }));
        let reply = run(request.clone(), &directory.cli());
        assert_eq!(reply["error_code"], expected);
        assert!(reply.get("effects").is_none());
        assert!(!reply.to_string().contains("private diagnostic"));
    }
}

#[test]
fn sandbox_requires_explicit_shell_routing_before_preparing_a_command() {
    let directory = support::Directory::new(json!({}));
    let mut request = invocation();
    request["operation"] = json!("sandbox_bash");
    request["allowed_effects"] = json!(["replace_input"]);
    request["config"].as_object_mut().unwrap().remove("tools");
    for selectors in [
        json!([]),
        json!(["*"]),
        json!(["native:qoder:*"]),
        json!(["file_read"]),
    ] {
        request["config"]["bash_sandbox"] = selectors;
        assert_eq!(
            run(request.clone(), &directory.cli())["error_code"],
            "invalid_bash_sandbox_config"
        );
    }
    request["config"]["bash_sandbox"] = json!(["native:pi:Bash"]);
    assert_eq!(
        run(request, &directory.cli())["error_code"],
        "unexpected_shell_tool"
    );
    assert!(!directory.0.join("stdin.bin").exists());
}
