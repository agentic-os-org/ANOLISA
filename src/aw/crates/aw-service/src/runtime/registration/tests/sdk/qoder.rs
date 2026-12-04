//! Qoder post-tool callback behavior after an audited observer failure.

use super::*;

#[test]
fn qoder_after_observer_fault_does_not_skip_result_check() {
    let f = Fixture::new();
    let mut cmd = command(&f, "qoder-after", Availability::Required);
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
    *config = Some(doc.to_string());
    let (_, id) = registered_task(&f, cmd);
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
    code(invoke("replace", "one"), "sdk_step_failed");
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
