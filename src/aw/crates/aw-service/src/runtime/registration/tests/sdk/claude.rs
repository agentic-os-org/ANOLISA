//! Attached Claude pre-tool failure classification over the SDK callback contract.

use super::*;

fn claude_task(f: &mut Fixture, mut doc: Value) -> String {
    doc["spec"]["agents"]["target"]["adapter"] = json!("claude-sdk");
    f.runtime = Runtime::new(
        serde_json::to_vec(&doc).unwrap(),
        &f.directory.path().join("claude-audit"),
        Arc::new(AtomicBool::new(false)),
    )
    .unwrap();
    let mut cmd = command(f, "pretool", Availability::Required);
    let RegistrationCommand::RegisterSdk { capabilities, .. } = &mut cmd else {
        unreachable!()
    };
    *capabilities = aw_adapter::deployment::profile("claude-resident-hooks", false)
        .unwrap()
        .capabilities
        .into();
    registered_task(f, cmd).1
}

#[test]
fn provider_request_rejected_before_spawn_stops_the_callback() {
    let mut f = Fixture::new();
    let mut doc: Value = serde_json::from_slice(&f.runtime.bytes).unwrap();
    doc["spec"]["events"]["tool.before"]["steps"][0]["on_error"] = json!("block");
    let id = claude_task(&mut f, doc);
    let mut op = callback(&f, &id);
    let Operation::SdkCallback { native_input, .. } = &mut op else {
        unreachable!()
    };
    // The event fits on its own. The structured Provider envelope adds one level.
    let mut nested = Value::Null;
    for _ in 0..aw_provider::MAX_DEPTH - 3 {
        nested = json!([nested]);
    }
    native_input["tool_input"]["nested"] = nested;
    code(
        f.runtime.handle(
            op,
            Instant::now() + Duration::from_secs(5),
            &AtomicBool::new(false),
        ),
        "sdk_step_failed",
    );
    let recent = f.runtime.audit.recent().unwrap();
    assert_eq!(recent["items"][0]["failure"], "protocol");
    assert_eq!(recent["items"][0]["failure_action"], "block");
    assert!(!f.directory.path().join("invoked").exists());
}

#[test]
fn pretool_callback_distinguishes_provider_fault_from_invalid_native_reply() {
    let provider_fault = "sdk_provider_check_failed";
    for (native, script, expected) in [
        (false, "cat >/dev/null && exit 9", provider_fault),
        (false, "cat >/dev/null && exec sleep 10", provider_fault),
        (
            true,
            r#"cat >/dev/null && echo '{"unexpected":true}'"#,
            "sdk_step_failed",
        ),
        (
            true,
            r#"cat >/dev/null && echo '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":7}}'"#,
            "sdk_step_failed",
        ),
    ] {
        let mut f = Fixture::new();
        let mut doc: Value = serde_json::from_slice(&f.runtime.bytes).unwrap();
        let mut provider = json!({"timeout_ms":250,"max_output_bytes":4096});
        let mut step = json!({"id":"observe","provider":"policy","on_error":"block"});
        if native {
            provider["protocol"] = json!("native-hook/v1alpha1");
            provider["config"] = json!({});
            step["native"] = json!({});
        } else {
            step["effects"] = json!(["observe", "block"]);
        }
        provider["transport"] =
            json!({"type":"stdio","location":"agent","argv":["/bin/sh","-c",script]});
        doc["spec"]["providers"]["policy"] = provider;
        doc["spec"]["events"]["tool.before"]["steps"] = json!([step]);
        let id = claude_task(&mut f, doc);
        code(
            f.runtime.handle(
                callback(&f, &id),
                Instant::now() + Duration::from_secs(5),
                &AtomicBool::new(false),
            ),
            expected,
        );
    }
}
