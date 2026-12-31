use super::*;
use serde_json::json;

#[test]
fn best_effort_report_only_recovers_completed_provider_faults() {
    for (id, event, replaces_result) in [
        ("sdk", "tool.before", false),
        ("sdk", "tool.after", true),
        ("pi", "tool.after", true),
    ] {
        let adapter = adapter::select(id).unwrap();
        let neutral = adapter.reply(false);
        let deliver = |fault, diagnostics: &mut Vec<u8>| {
            StepDelivery {
                on_error: "report",
                replaces_result,
                has_projection: replaces_result,
                report_observer: false,
            }
            .reply(adapter, id, event, &Value::Null, fault, diagnostics)
        };
        // A failed invocation emits no effects even when the step can replace a result.
        let timeout = json!({
            "assurance":"best_effort", "kind":"provider", "status":"error",
            "failure":"transport", "failure_detail":"deadline_exceeded",
            "failure_action":"report", "effects":[]
        });
        for (key, value) in [
            ("failure_detail", json!("cancelled")),
            ("failure_detail", json!("cleanup")),
            ("failure_detail", json!("other")),
            ("failure_detail", Value::Null),
            ("failure", json!("unknown")),
            ("kind", json!("native")),
            ("effects", json!([{"type":"observe"}])),
        ] {
            let mut fault = timeout.clone();
            fault[key] = value.clone();
            let mut diagnostics = Vec::new();
            assert!(
                deliver(fault, &mut diagnostics).is_err(),
                "{id} {event} {key}={value}"
            );
            assert!(diagnostics.is_empty());
        }
        let native_timeout = json!({
            "assurance":"best_effort","kind":"native","status":"error","native":null,
            "failure":"transport","failure_detail":"deadline_exceeded","failure_action":"report"
        });
        assert!(!recoverable_provider_fault(&native_timeout));
        let reply = deliver(native_timeout, &mut Vec::new()).unwrap();
        assert!(matches!(reply.exit, Exit::Code(0)));
        assert_eq!(reply.stdout, neutral.stdout);
        for failure in [
            "exit",
            "incomplete_input",
            "provider",
            "protocol",
            "transport",
        ] {
            let mut fault = timeout.clone();
            if failure != "transport" {
                fault["failure"] = json!(failure);
                fault["failure_detail"] = Value::Null;
            }
            let mut diagnostics = Vec::new();
            let reply = deliver(fault, &mut diagnostics).unwrap();
            assert!(matches!(reply.exit, Exit::Code(0)));
            assert_eq!(reply.stdout, neutral.stdout, "{id} {event} {failure}");
            assert_eq!(reply.stderr, neutral.stderr);
            assert!(String::from_utf8_lossy(&diagnostics).contains("optional step failed"));
        }
    }
}

#[test]
fn report_faults_return_a_neutral_reply_for_pi_and_claude() {
    let adapter = adapter::select("pi").unwrap();
    let fault = json!({"kind":"provider", "status":"error",
        "failure":"provider", "failure_action":"report",
        "effects":[], "call":{"process":null}});
    let mut diagnostics = Vec::new();
    let output = response(
        adapter,
        "tool.after",
        "report",
        fault,
        "pi",
        &json!({"tool_call":{"name":"read_file","input":"{}"},
            "tool_response":{"content":[{"type":"text","text":"original"}]}}),
        &mut diagnostics,
    )
    .unwrap();
    assert!(matches!(output.exit, Exit::Code(0)));
    assert_eq!(String::from_utf8_lossy(&output.stdout).trim(), "{}");
    let claude = adapter::select("claude-sdk").unwrap();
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
        let output = response(
            claude,
            "tool.after",
            "report",
            fault.clone(),
            "claude-sdk",
            &json!({}),
            &mut Vec::new(),
        )
        .unwrap();
        assert!(matches!(output.exit, Exit::Code(0)));
        assert!(output.stdout.is_empty());
        for (key, value) in [
            ("failure_action", json!("block")),
            ("failure_action", json!("withhold_result")),
            ("status", json!("unknown")),
            ("kind", json!("native")),
            ("effects", json!([{"type":"block"}])),
            ("failure", json!("native_environment")),
            ("failure", json!("unknown")),
        ] {
            let mut invalid = fault.clone();
            invalid[key] = value;
            assert!(response(
                claude,
                "tool.after",
                "report",
                invalid,
                "claude-sdk",
                &json!({}),
                &mut Vec::new()
            )
            .is_err());
        }
        for (event, action) in [("tool.before", "report"), ("tool.after", "block")] {
            assert!(response(
                claude,
                event,
                action,
                fault.clone(),
                "claude-sdk",
                &json!({}),
                &mut Vec::new()
            )
            .is_err());
        }
    }
    for detail in [
        Value::Null,
        json!("cancelled"),
        json!("cleanup"),
        json!("other"),
    ] {
        assert!(response(
            claude,
            "tool.after",
            "report",
            json!({
                "kind":"provider", "status":"error", "failure":"transport",
                "failure_detail":detail, "failure_action":"report", "effects":[]
            }),
            "claude-sdk",
            &json!({}),
            &mut Vec::new()
        )
        .is_err());
    }
    // Before-tool and block/withhold faults stay fail-closed.
    let mut diagnostics = Vec::new();
    assert!(response(
        adapter,
        "tool.before",
        "report",
        json!({"status":"error", "failure":"provider", "failure_action":"report"}),
        "pi",
        &json!({}),
        &mut diagnostics,
    )
    .is_err());
    for (event, on_error) in [("tool.after", "block"), ("tool.after", "withhold_result")] {
        let mut diagnostics = Vec::new();
        assert!(response(
            adapter,
            event,
            on_error,
            json!({"status":"error", "failure":"provider", "failure_action":on_error}),
            "pi",
            &json!({}),
            &mut diagnostics,
        )
        .is_err());
    }
}

#[test]
fn skipped_steps_are_neutral_for_every_adapter_and_both_tool_events() {
    let skipped = json!({"kind":"skipped", "status":"ok", "effects":[],
        "failure":null, "failure_action":null, "call":{"process":null}});
    for profile in adapter::catalog::PROFILES {
        for event in ["tool.before", "tool.after"] {
            let native = json!({"tool_result":{"text":"original", "isError":true},
                "permissionDecision":"deny"});
            let mut diagnostics = Vec::new();
            let output = response(
                profile.adapter,
                event,
                "block",
                skipped.clone(),
                profile.name,
                &native,
                &mut diagnostics,
            )
            .unwrap();
            let neutral = profile.adapter.reply(false);
            assert_eq!(output.stdout, neutral.stdout, "{} {event}", profile.name);
            assert_eq!(output.stderr, neutral.stderr);
            assert!(matches!(output.exit, Exit::Code(0)));
            assert!(!stops_before(profile.name, Some(&output), "block"));
            assert!(diagnostics.is_empty());
        }
    }
}

#[test]
fn malformed_skip_responses_cannot_hide_effects_failures_or_processes() {
    let skipped = json!({"kind":"skipped", "status":"ok", "effects":[],
        "failure":null, "failure_action":null, "call":{"process":null}});
    for (pointer, value) in [
        ("/effects", json!([{"type":"block"}])),
        ("/effects", json!(null)),
        ("/status", json!("error")),
        ("/failure", json!("transport")),
        ("/failure_action", json!("block")),
        ("/call/process", json!({"exit_code":0})),
        ("/call", json!({})),
    ] {
        let mut invalid = skipped.clone();
        *invalid.pointer_mut(pointer).unwrap() = value;
        assert!(
            response(
                adapter::select("qoder").unwrap(),
                "tool.before",
                "report",
                invalid,
                "qoder",
                &Value::Null,
                &mut Vec::new()
            )
            .is_err(),
            "{pointer}"
        );
    }
    let mut invalid = skipped;
    invalid["native"] = Value::Null;
    assert!(response(
        adapter::select("qoder").unwrap(),
        "tool.before",
        "report",
        invalid,
        "qoder",
        &Value::Null,
        &mut Vec::new()
    )
    .is_err());
}

#[test]
fn pi_early_close_uses_json_denial_even_with_report_errors() {
    let adapter = adapter::select("pi").unwrap();
    assert!(stops_before("pi", Some(&adapter.reply(true)), "report"));
    assert!(!stops_before("pi", Some(&adapter.reply(false)), "block"));
    assert!(stops_before("pi", None, "block"));
    assert!(!stops_before("pi", None, "report"));
}

#[test]
fn openclaw_early_close_matches_native_terminal_and_failure_results() {
    for on_error in ["block", "report"] {
        for (stdout, expected) in [
            ("", false),
            (" \u{feff} ", false),
            ("{}", false),
            (r#"{"block":false}"#, false),
            (r#"{"block":true}"#, true),
            (r#"{"block":0}"#, false),
            (r#"{"block":""}"#, false),
            (r#"{"block":"native veto"}"#, true),
            (r#"{"block":[]}"#, true),
            ("invalid", on_error == "block"),
            ("null", on_error == "block"),
            ("[]", on_error == "block"),
        ] {
            let output = HookOutput {
                exit: Exit::Code(0),
                stdout: stdout.as_bytes().to_vec(),
                stderr: Vec::new(),
            };
            assert_eq!(stops_before("openclaw", Some(&output), on_error), expected);
        }
        for exit in [Exit::Code(1), Exit::Code(2), Exit::Signal(15)] {
            let output = HookOutput {
                exit,
                stdout: br#"{"block":true}"#.to_vec(),
                stderr: Vec::new(),
            };
            assert_eq!(
                stops_before("openclaw", Some(&output), on_error),
                on_error == "block"
            );
        }
        assert_eq!(
            stops_before("openclaw", None, on_error),
            on_error == "block"
        );
    }
}

#[test]
fn sdk_early_close_preserves_denial_exit_and_failure_policy() {
    for adapter in ["agentscope", "claude-sdk", "qwenpaw", "qoder-sdk"] {
        for (exit, on_error, expected) in [
            (Exit::Code(0), "block", false),
            (Exit::Code(0), "report", false),
            (Exit::Code(2), "block", true),
            (Exit::Code(2), "report", true),
            (Exit::Code(1), "block", true),
            (Exit::Code(1), "report", false),
            (Exit::Signal(15), "block", true),
            (Exit::Signal(15), "report", false),
        ] {
            let result = HookOutput {
                exit,
                stdout: Vec::new(),
                stderr: Vec::new(),
            };
            assert_eq!(stops_before(adapter, Some(&result), on_error), expected);
        }
        assert!(stops_before(adapter, None, "block"));
        assert!(!stops_before(adapter, None, "report"));
    }
}

#[test]
fn agentscope_native_output_reaches_the_bridge_without_decoding() {
    let adapter = adapter::select("agentscope").unwrap();
    for stdout in [
        b"{\"action\":\"ask\"}".to_vec(),
        b"\xef\xbb\xbf{\"action\":\"approve\"}".to_vec(),
        b"\xff\xfe{\x00}\x00".to_vec(),
    ] {
        let output = json!({"status": "ok", "kind": "native", "native": {
            "stdout": stdout, "stderr": [], "exit_code": 0, "signal": null}});
        let reply = response(
            adapter,
            "tool.before",
            "block",
            output,
            "agentscope",
            &Value::Null,
            &mut Vec::new(),
        )
        .unwrap();
        assert_eq!(reply.stdout, stdout);
        assert!(matches!(reply.exit, Exit::Code(0)));
    }
}
