//! Qoder command registration, capability admission and native callback mapping.

use super::*;

#[test]
fn only_verified_fixed_tui_launches_observe_compaction() {
    for version in ["1.1.64", "1.1.91"] {
        assert_eq!(
            capabilities(&[], version, false, false).events["compact.before"],
            ["observe"]
        );
    }
    for caps in [
        capabilities(&["--print".into()], "1.1.64", false, false),
        capabilities(&[], "1.1.64", true, false),
        capabilities(&[], "1.1.64", false, true),
        capabilities(&[], "1.1.63", false, false),
    ] {
        assert!(!caps.events.contains_key("compact.before"));
    }
}

#[test]
fn pre_compact_dispatches_once_without_a_synthetic_turn() {
    let binding = NativeContext {
        target: "qoder".into(),
        instance_id: "instance".into(),
        cwd: "/work".into(),
    };
    let native = crate::callback::pre_compact(
        br#"{"hook_event_name":"PreCompact",
        "session_id":"s","cwd":"/work","trigger":"manual","custom_instructions":"private"}"#,
    )
    .unwrap();
    let event = normalize(&binding, "compact.before", &native).unwrap();
    assert_eq!(event["session_id"], "s");
    assert!(event.get("turn_id").is_none());
    assert_eq!(event["compaction"]["trigger"], "manual");
    assert_eq!(event["native"], json!({}));
    let steps = ["first", "second"].map(|id| AdmittedStep {
        post_permission: false,
        event: "compact.before".into(),
        step_id: id.into(),
        provider: "fixture".into(),
        event_tools: vec![],
        step_tools: vec![],
        on_error: "report".into(),
        execution: aw_core::admission::StepExecution::Provider {
            operation: "record".into(),
            effects: vec!["observe".into()],
        },
    });
    let document = json!({"spec":{"execution":{"default_event_budget_ms":1000}}});
    let (settings, events) = generate(
        json!({}),
        &document,
        "qoder",
        &steps,
        Path::new("/aw"),
        Path::new("/binding"),
    )
    .unwrap();
    let commands = settings["hooks"]["PreCompact"][0]["hooks"]
        .as_array()
        .unwrap();
    assert_eq!(commands.len(), 1);
    assert_eq!(commands[0]["args"][8], crate::reload::DISPATCH);
    assert_eq!(events["compact.before"].steps.len(), 2);
}

#[test]
fn session_callbacks_keep_native_end_reason() {
    let binding = NativeContext {
        target: "qoder".into(),
        instance_id: "instance".into(),
        cwd: "/work".into(),
    };
    let start = json!({"hook_event_name":"SessionStart","session_id":"native",
        "source":"startup","cwd":"/work"});
    assert_eq!(
        normalize(&binding, "session.start", &start).unwrap()["session_id"],
        "native"
    );
    let end = json!({"hook_event_name":"SessionEnd","session_id":"native",
        "reason":"prompt_input_exit","cwd":"/work"});
    assert_eq!(
        normalize(&binding, "session.end", &end).unwrap()["native"]["reason"],
        "prompt_input_exit"
    );
    let mut compact = start;
    compact["source"] = json!("compact");
    assert!(normalize(&binding, "session.start", &compact).is_err());
}

#[test]
fn failure_callbacks_preserve_result_identity_and_register_both_routes() {
    let document = json!({"spec":{"execution":{"default_event_budget_ms":1000},
        "observation":{"enabled":true},"agents":{"qoder":{}},"events":{}}});
    let step = aw_core::admission::AdmittedStep {
        post_permission: false,
        event: "tool.after".into(),
        step_id: "record".into(),
        provider: "fixture".into(),
        event_tools: vec!["*".into()],
        step_tools: vec!["*".into()],
        on_error: "report".into(),
        execution: aw_core::admission::StepExecution::Provider {
            operation: "record".into(),
            effects: vec!["observe".into()],
        },
    };
    let (settings, _) = generate(
        json!({}),
        &document,
        "qoder",
        &[step],
        Path::new("/aw"),
        Path::new("/binding"),
    )
    .unwrap();
    assert_eq!(
        settings["hooks"]["PostToolUseFailure"],
        settings["hooks"]["PostToolUse"]
    );
    let (reload, _) = reload::generate(
        json!({}),
        Path::new("/aw"),
        Path::new("/binding"),
        Some(true),
    )
    .unwrap();
    assert_eq!(
        reload["hooks"]["PostToolUseFailure"][0]["hooks"][0]["args"][0],
        "bridge"
    );
    let context = NativeContext {
        target: "qoder".into(),
        instance_id: "instance".into(),
        cwd: "/tmp".into(),
    };
    let mut native = json!({"hook_event_name":"PostToolUseFailure","cwd":"/tmp",
        "session_id":"session","tool_use_id":"call","tool_name":"Bash","tool_input":{},
        "error":"failed","is_interrupt":false});
    let event = normalize(&context, "tool.after", &native).unwrap();
    assert_eq!(
        event["tool"]["result"],
        json!({"is_error":true,"error":"failed","is_interrupt":false})
    );
    assert_eq!(
        crate::association::association(
            "qoder",
            &event,
            Some(native.to_string().as_bytes()),
            |bytes| serde_json::from_slice(bytes).ok()
        )["status"],
        "verified"
    );
    assert!(normalize(&context, "tool.before", &native).is_err());
    native.as_object_mut().unwrap().remove("error");
    assert!(normalize(&context, "tool.after", &native).is_err());
}

use aw_core::admission::{AdmittedStep, StepExecution};

fn qoder_step(event: &str, step_tools: Vec<&str>, on_error: &str) -> AdmittedStep {
    AdmittedStep {
        post_permission: false,
        event: event.into(),
        step_id: "scan-code".into(),
        provider: "security".into(),
        event_tools: vec!["*".into()],
        step_tools: step_tools.into_iter().map(Into::into).collect(),
        on_error: on_error.into(),
        execution: StepExecution::Provider {
            operation: "scan_code".into(),
            effects: vec!["observe".into(), "block".into()],
        },
    }
}

#[test]
fn static_qoder_matcher_preserves_wildcard_for_validation_and_failure_audit() {
    let doc = json!({
        "spec": {
            "execution": {"default_event_budget_ms": 2000},
            "agents": {"qoder": {"adapter": "qoder"}},
            "events": {}
        }
    });
    let report_exact = [qoder_step(
        "tool.before",
        vec!["native:qoder:Bash"],
        "report",
    )];
    let (settings, _) = generate(
        json!({}),
        &doc,
        "qoder",
        &report_exact,
        Path::new("/aw"),
        Path::new("/binding.json"),
    )
    .unwrap();
    assert_eq!(settings["hooks"]["PreToolUse"][0]["matcher"], "*");

    let block_exact = [qoder_step(
        "tool.before",
        vec!["native:qoder:Bash"],
        "block",
    )];
    let (block_settings, _) = generate(
        json!({}),
        &doc,
        "qoder",
        &block_exact,
        Path::new("/aw"),
        Path::new("/binding.json"),
    )
    .unwrap();
    assert_eq!(block_settings["hooks"]["PreToolUse"][0]["matcher"], "*");

    let mut observed_doc = doc.clone();
    observed_doc["spec"]["agents"]["qoder"]["evidence"] = json!({"mode": "metadata_only"});
    let (observed_settings, _) = generate(
        json!({}),
        &observed_doc,
        "qoder",
        &report_exact,
        Path::new("/aw"),
        Path::new("/binding.json"),
    )
    .unwrap();
    assert_eq!(observed_settings["hooks"]["PreToolUse"][0]["matcher"], "*");

    let wildcard = [qoder_step(
        "tool.before",
        vec!["execute_shell_command"],
        "report",
    )];
    let (fallback_settings, _) = generate(
        json!({}),
        &doc,
        "qoder",
        &wildcard,
        Path::new("/aw"),
        Path::new("/binding.json"),
    )
    .unwrap();
    assert_eq!(fallback_settings["hooks"]["PreToolUse"][0]["matcher"], "*");
}
