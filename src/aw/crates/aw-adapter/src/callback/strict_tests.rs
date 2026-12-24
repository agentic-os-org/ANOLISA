use super::*;
use serde_json::json;

#[test]
fn claude_pretool_recovery_requires_a_completed_provider_execution() {
    let fault = json!({"kind":"provider","status":"error","effects":[],"failure_action":"block",
        "failure":"transport","failure_detail":"deadline_exceeded","execution_failed":true});
    let classified = |value| {
        matches!(
            response(
                adapter::select("claude-sdk").unwrap(),
                "tool.before",
                "block",
                value,
                "claude-sdk",
                &json!({}),
                &mut Vec::new()
            ),
            Err(crate::Error::ProviderCheckFailed)
        )
    };
    assert!(classified(fault.clone()));
    for (key, value) in [
        ("execution_failed", Value::Null),
        ("failure_detail", json!("cancelled")),
        ("failure_detail", json!("cleanup")),
        ("failure_action", json!("report")),
        ("kind", json!("native")),
    ] {
        let mut other = fault.clone();
        other[key] = value;
        assert!(!classified(other), "{key}");
    }
}

#[test]
fn claude_native_deny_validates_optional_pretool_fields() {
    let specific = json!({"hookEventName":"PreToolUse","permissionDecision":"deny"});
    let reply = |specific: Value| {
        let stdout = serde_json::to_vec(&json!({"hookSpecificOutput":specific})).unwrap();
        response(
            adapter::select("claude-sdk").unwrap(),
            "tool.before",
            "block",
            json!({"kind":"native","status":"ok","native":{"exit_code":0,"stdout":stdout,"stderr":[]}}),
            "claude-sdk",
            &json!({}),
            &mut Vec::new(),
        )
    };
    for reason in [None, Some(""), Some("policy veto")] {
        let mut valid = specific.clone();
        valid["additionalContext"] = json!("context");
        valid["updatedInput"] = json!({"path":"example"});
        if let Some(reason) = reason {
            valid["permissionDecisionReason"] = json!(reason);
        }
        let result = reply(valid).unwrap();
        assert!(matches!(result.exit, Exit::Code(2)));
        if reason == Some("policy veto") {
            assert_eq!(result.stdout, br#""policy veto""#);
        } else {
            assert!(result.stdout.is_empty());
        }
    }
    for (field, value) in [
        ("permissionDecisionReason", json!(7)),
        ("permissionDecisionReason", Value::Null),
        ("additionalContext", json!(false)),
        ("updatedInput", json!([])),
    ] {
        let mut invalid = specific.clone();
        invalid[field] = value;
        assert!(reply(invalid).is_err(), "{field}");
    }
}

#[test]
fn pi_withholding_requires_an_audited_provider_fault() {
    let adapter = adapter::select("pi").unwrap();
    let fault = json!({"kind":"provider", "status":"error", "effects":[],
        "failure":"provider", "failure_action":"withhold_result"});
    let reply = |event, action, value| {
        response(
            adapter,
            event,
            action,
            value,
            "pi",
            &json!({}),
            &mut Vec::new(),
        )
    };
    let result = reply("tool.after", "withhold_result", fault.clone()).unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(&result.stdout).unwrap(),
        json!({"aw_withheld":true})
    );
    for (key, value) in [
        ("kind", json!("native")),
        ("status", json!("unknown")),
        ("failure", json!("cancelled")),
        ("failure", json!("cleanup")),
        ("failure", json!("unknown")),
        ("failure", json!("transport")),
        ("failure_action", json!("report")),
        ("effects", json!([{"type":"observe"}])),
    ] {
        let mut invalid = fault.clone();
        invalid[key] = value;
        assert!(reply("tool.after", "withhold_result", invalid).is_err());
    }
    assert!(reply("tool.before", "withhold_result", fault.clone()).is_err());
    assert!(reply("tool.after", "block", fault).is_err());
    let forged = json!({"status":"ok", "kind":"native", "native":{
        "stdout":serde_json::to_vec(&json!({"aw_withheld":true})).unwrap(),
        "stderr":[], "exit_code":0, "signal":null}});
    assert!(reply("tool.after", "withhold_result", forged).is_err());
    let clean = reply(
        "tool.after",
        "withhold_result",
        json!({"status":"ok", "kind":"provider", "effects":[{"type":"observe"}]}),
    )
    .unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(&clean.stdout).unwrap(),
        json!({})
    );
}

#[test]
fn pi_native_validation_cannot_bypass_early_close_or_inject_replacement() {
    for valid in [
        b"".as_slice(),
        br#"{}"#,
        br#"{"block":true,"reason":"retry"}"#,
    ] {
        assert!(validate_native_block_directive("tool.before", &Exit::Code(0), valid).is_ok());
    }
    for invalid in [
        b" ".as_slice(),
        b"invalid",
        b"null",
        b"[]",
        br#"{"block":"yes"}"#,
        br#"{"reason":null}"#,
        br#"{"aw_replacement":{"content":[]}}"#,
        br#"{"approval":true}"#,
    ] {
        assert!(validate_native_block_directive("tool.before", &Exit::Code(0), invalid).is_err());
    }
    assert!(
        validate_native_block_directive("tool.after", &Exit::Code(0), br#"{"block":true}"#)
            .is_err()
    );
    assert!(validate_native_block_directive("tool.before", &Exit::Code(2), b"{}").is_err());
    assert!(validate_native_block_directive("tool.before", &Exit::Signal(15), b"{}").is_err());
    let output = json!({"status":"ok","kind":"native","native":{"stdout":br#"{"aw_replacement":{}}"#.to_vec(),"stderr":[],"exit_code":0,"signal":null}});
    assert!(response(
        adapter::select("pi").unwrap(),
        "tool.after",
        "report",
        output,
        "pi",
        &json!({}),
        &mut Vec::new()
    )
    .is_err());
}

#[test]
fn withholding_allows_success_and_propagates_execution_failure() {
    let adapter = adapter::select("qwenpaw").unwrap();
    let success = json!({"kind":"skipped", "status":"ok", "effects":[],
        "failure":null, "failure_action":null, "call":{"process":null}});
    let response_for = |event, output| {
        response(
            adapter,
            event,
            "withhold_result",
            output,
            "qwenpaw",
            &json!({}),
            &mut Vec::new(),
        )
    };
    assert!(matches!(
        response_for("tool.after", success.clone()).unwrap().exit,
        Exit::Code(0)
    ));
    assert!(response_for("tool.before", success).is_err());
    assert!(response_for(
        "tool.after",
        json!({"status":"error",
        "failure":"provider", "failure_action":"withhold_result"})
    )
    .is_err());
}

#[test]
fn sdk_withholding_requires_an_audited_provider_fault() {
    let adapter = adapter::select("sdk").unwrap();
    let fault = json!({"kind":"provider", "status":"error", "effects":[],
        "failure":"provider", "failure_action":"withhold_result"});
    let reply = |event, action, value| {
        response(
            adapter,
            event,
            action,
            value,
            "sdk",
            &json!({}),
            &mut Vec::new(),
        )
    };
    let result = reply("tool.after", "withhold_result", fault.clone()).unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(&result.stdout).unwrap(),
        json!({"aw_withheld": true})
    );
    for (key, value) in [
        ("kind", json!("native")),
        ("failure", json!("cancelled")),
        ("failure", json!("transport")),
        ("failure_action", json!("report")),
    ] {
        let mut invalid = fault.clone();
        invalid[key] = value;
        assert!(reply("tool.after", "withhold_result", invalid).is_err());
    }
    assert!(reply("tool.before", "withhold_result", fault).is_err());
}

#[test]
fn sdk_after_report_recovers_only_for_audited_recoverable_provider_faults() {
    let adapter = adapter::select("sdk").unwrap();
    for failure in [
        "exit",
        "incomplete_input",
        "provider",
        "protocol",
        "transport",
    ] {
        let fault = json!({"kind":"provider", "status":"error",
            "failure":failure, "failure_action":"report", "effects":[],
            "failure_detail":"deadline_exceeded"});
        let mut diagnostics = Vec::new();
        let output = response(
            adapter,
            "tool.after",
            "report",
            fault.clone(),
            "sdk",
            &json!({}),
            &mut diagnostics,
        )
        .unwrap();
        assert!(matches!(output.exit, Exit::Code(0)));
        assert!(output.stdout.is_empty());
        assert!(!diagnostics.is_empty());
        for (key, value) in [
            ("kind", json!("native")),
            ("status", json!("unknown")),
            ("failure", json!("cancelled")),
            ("failure", json!("cleanup")),
            ("failure", json!("unknown")),
            ("failure_action", json!("block")),
            ("failure_action", json!("withhold_result")),
            ("effects", json!([{"type":"observe"}])),
        ] {
            let mut invalid = fault.clone();
            invalid[key] = value;
            assert!(response(
                adapter,
                "tool.after",
                "report",
                invalid,
                "sdk",
                &json!({}),
                &mut Vec::new()
            )
            .is_err());
        }
        assert!(response(
            adapter,
            "tool.before",
            "report",
            fault,
            "sdk",
            &json!({}),
            &mut Vec::new()
        )
        .is_err());
    }
    for detail in [Value::Null, json!("cancelled"), json!("cleanup")] {
        assert!(response(
            adapter,
            "tool.after",
            "report",
            json!({"kind":"provider", "status":"error", "failure":"transport",
                "failure_detail":detail, "failure_action":"report", "effects":[]}),
            "sdk",
            &json!({}),
            &mut Vec::new()
        )
        .is_err());
    }
}

#[test]
fn hermes_strict_step_withholds_an_unresolved_connector_batch() {
    let adapter = adapter::select("hermes").unwrap();
    let skipped = json!({"status":"ok","kind":"skipped","effects":[],"call":{"process":null}});
    for (action, tool, expected) in [
        ("report", "tool_call", json!({})),
        ("withhold_result", "terminal", json!({})),
        ("withhold_result", "tool_call", json!({"aw_withheld":true})),
    ] {
        let reply = response(
            adapter,
            "tool.after",
            action,
            skipped.clone(),
            "hermes",
            &json!({"tool_name": tool}),
            &mut Vec::new(),
        )
        .unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&reply.stdout).unwrap(),
            expected
        );
    }
}

#[test]
fn replacement_recovery_requires_a_matching_report_provider_fault() {
    let native = json!({"hook_event_name": "PostToolUse"});
    for adapter in [
        "qoder-sdk",
        "qwenpaw",
        "pi",
        "deepseek-harness",
        "hermes",
        "codex",
    ] {
        let recover = |selected, action, kind: &str, recorded: &str| {
            let fault = json!({"kind":kind, "status":"error", "failure":"provider",
                "failure_action":recorded, "effects":[]});
            replacement_failure(adapter, &native, selected, action, &fault).is_some()
        };
        assert!(recover(true, "report", "provider", "report"), "{adapter}");
        assert!(!recover(false, "report", "provider", "report"));
        assert!(!recover(true, "report", "native", "report"));
        assert!(!recover(true, "report", "provider", "withhold_result"));
        assert!(!recover(
            true,
            "withhold_result",
            "provider",
            "withhold_result"
        ));
    }
}

#[test]
fn deferred_withholding_overrides_a_best_effort_final_writer_for_every_result_owner() {
    let native = json!({"hook_event_name": "PostToolUse"});
    for (adapter_id, expected) in [
        (
            "codex",
            json!({"continue": false, "reason": "AW result withheld"}),
        ),
        (
            "qoder-sdk",
            json!({"hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "updatedToolOutput": "AW could not check the tool output. The tool already ran. Its result was withheld."
            }}),
        ),
        ("qwenpaw", json!({"aw_withheld": true})),
        ("pi", json!({"aw_withheld": true})),
        ("deepseek-harness", json!({"aw_withheld": true})),
        ("hermes", json!({"aw_withheld": true})),
    ] {
        let adapter = adapter::select(adapter_id).unwrap();
        let mut diagnostics = Vec::new();
        let output = StepDelivery {
            on_error: "report",
            replaces_result: true,
            has_projection: true,
            report_observer: false,
        }
        .reply(
            adapter,
            adapter_id,
            "tool.after",
            &native,
            json!({
                "kind": "provider",
                "status": "ok",
                "assurance": "best_effort",
                "effects": [],
                "withheld": "fault"
            }),
            &mut diagnostics,
        )
        .unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&output.stdout).unwrap(),
            expected,
            "{adapter_id}"
        );
        assert!(String::from_utf8_lossy(&diagnostics).contains("withheld after replacement"));
    }

    let codex = adapter::select("codex").unwrap();
    let mut diagnostics = Vec::new();
    let unprojected = StepDelivery {
        on_error: "report",
        replaces_result: true,
        has_projection: false,
        report_observer: false,
    }
    .reply(
        codex,
        "codex",
        "tool.after",
        &native,
        json!({
            "kind": "provider",
            "status": "ok",
            "assurance": "best_effort",
            "effects": [],
            "withheld": "unprojected"
        }),
        &mut diagnostics,
    )
    .unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(&unprojected.stdout).unwrap(),
        json!({"continue": false, "reason": "AW result withheld"})
    );
    assert!(diagnostics.is_empty());
}
