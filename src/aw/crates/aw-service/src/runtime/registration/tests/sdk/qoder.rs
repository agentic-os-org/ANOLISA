//! Qoder post-tool callback isolation and result checks.

use super::*;

fn register(f: &Fixture) -> String {
    let mut cmd = command(f, "qoder-after", Availability::Required);
    let RegistrationCommand::RegisterSdk {
        capabilities,
        config,
        ..
    } = &mut cmd
    else {
        unreachable!()
    };
    *capabilities = aw_adapter::deployment::profile("qoder-public-hooks", false)
        .unwrap()
        .capabilities
        .into();
    let mut doc: Value = serde_json::from_slice(&f.runtime.bytes).unwrap();
    let dir = f.directory.path();
    let provider = &mut doc["spec"]["providers"]["policy"];
    provider["config"] = json!({"record_file":dir.join("calls"), "fail_file":dir.join("fail")});
    let argv = provider["transport"]["argv"].as_array_mut().unwrap();
    argv.truncate(2);
    argv.push(json!(
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../sdk/tests/fixtures/sdk-replace.py")
    ));
    doc["spec"]["events"] = json!({"tool.after":{"enabled":true,"steps":[
        {"id":"observe","provider":"policy","operation":"scan","effects":["observe"],"on_error":"report"},
        {"id":"replace","provider":"policy","operation":"scan","effects":["observe","replace_result"],"on_error":"report"}
    ]}});
    for step in doc["spec"]["events"]["tool.after"]["steps"]
        .as_array_mut()
        .unwrap()
    {
        step["match"] = json!({"tools":["native:qoder-sdk:Bash"]});
    }
    *config = Some(doc.to_string());
    registered_task(f, cmd).1
}

#[test]
fn oversized_post_requires_an_unmatched_tool_and_a_fresh_correlation() {
    let f = Fixture::new();
    let id = register(&f);
    let invoke = |tool: &str, call: &str, output: &str| {
        f.runtime.handle(
            Operation::SdkCallback {
                instance_id: id.clone(),
                event: "tool.after".into(),
                step_id: "observe".into(),
                close: false,
                native_input: json!({
                    "hook_event_name":"PostToolUse","cwd":f.directory.path(),
                    "session_id":"test","tool_use_id":call,"tool_name":tool,
                    "tool_input":{},"tool_response":output,
                }),
            },
            Instant::now() + Duration::from_secs(5),
            &AtomicBool::new(false),
        )
    };
    let large = "x".repeat(600_000);
    assert_eq!(invoke("Read", "unmatched", &large).unwrap()["code"], 0);
    code(invoke("Bash", "matched", &large), "event_size_limit");
    assert_eq!(invoke("Read", "open", "small").unwrap()["code"], 0);
    code(invoke("Read", "open", &large), "event_size_limit");
    assert!(!f.directory.path().join("calls").exists());
}

#[test]
fn oversized_unmatched_post_checks_managed_input_and_retirement() {
    let f = Fixture::new();
    let id = register(&f);
    f.runtime.enable_invocations(&id).unwrap();
    let input = json!({"file_path":"example.txt"});
    f.runtime
        .register_invocation(&id, 1, "read", "Read", input.clone())
        .unwrap();
    let invoke = |input: &Value| {
        f.runtime.handle(
            Operation::SdkCallback {
                instance_id: id.clone(),
                event: "tool.after".into(),
                step_id: "observe".into(),
                close: false,
                native_input: json!({
                    "hook_event_name":"PostToolUse","cwd":f.directory.path(),
                    "session_id":"test","tool_use_id":"read","tool_name":"Read",
                    "tool_input":input,"tool_response":"x".repeat(600_000),
                }),
            },
            Instant::now() + Duration::from_secs(5),
            &AtomicBool::new(false),
        )
    };
    code(
        invoke(&json!({"file_path":"changed.txt"})),
        "invocation_input_mismatch",
    );
    assert_eq!(invoke(&input).unwrap()["code"], 0);
    f.runtime
        .finish_invocation(&id, 1, "read", Instant::now() + Duration::from_secs(5))
        .unwrap();
    code(invoke(&input), "invocation_retired_or_unknown");
    assert!(!f.directory.path().join("calls").exists());
}

#[test]
fn qoder_after_observer_fault_does_not_skip_result_check() {
    let f = Fixture::new();
    let id = register(&f);
    let dir = f.directory.path();
    let invoke = |step: &str, call: &str| {
        f.runtime.handle(Operation::SdkCallback {
        instance_id:id.clone(),event:"tool.after".into(),step_id:step.into(),close:false,
        native_input:json!({"hook_event_name":"PostToolUse","cwd":dir,"session_id":"test",
            "tool_use_id":call,"tool_name":"Bash","tool_input":{"command":"printf ok"},"tool_response":{"stdout":"ok","stderr":"","interrupted":false}})
    }, Instant::now()+Duration::from_secs(5), &AtomicBool::new(false))
    };
    fs::write(dir.join("fail"), "").unwrap();
    let observed = invoke("observe", "one").unwrap();
    assert_eq!(observed["code"], 0);
    assert!(!observed["stderr"].as_array().unwrap().is_empty());
    let withheld = invoke("replace", "one").unwrap();
    assert_eq!(withheld["code"], 0);
    let stdout: Vec<u8> = serde_json::from_value(withheld["stdout"].clone()).unwrap();
    let reply: Value = serde_json::from_slice(&stdout).unwrap();
    assert_eq!(
        reply,
        json!({"hookSpecificOutput":{
            "hookEventName":"PostToolUse",
            "updatedToolOutput":"AW could not check the tool output. The tool already ran. Its result was withheld."
        }})
    );
    fs::remove_file(dir.join("fail")).unwrap();
    assert_eq!(invoke("observe", "two").unwrap()["code"], 0);
    assert_eq!(invoke("replace", "two").unwrap()["code"], 0);
    assert_eq!(
        fs::read_to_string(dir.join("calls"))
            .unwrap()
            .lines()
            .count(),
        4
    );
}
