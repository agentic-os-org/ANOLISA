//! Exercise direct and reloadable callback delivery through the CLI and a framed Service socket.

use serde_json::{json, Value};
use std::{
    fs,
    io::{Read, Write},
    os::unix::{fs::PermissionsExt, net::UnixListener},
    process::{Command, Output, Stdio},
    time::{Duration, Instant},
};

fn fault(detail: &str) -> Value {
    json!({"status":"error", "kind":"provider", "effects":[], "failure":"transport",
        "failure_detail":detail, "execution_failed":true, "assurance":"best_effort", "failure_action":"report"})
}

fn native_fault(detail: &str, action: &str) -> Value {
    json!({"status":"error","kind":"native","native":null,"failure":"transport",
        "failure_detail":detail,"failure_action":action})
}

fn optional_native_fault(detail: &str) -> Value {
    let mut reply = native_fault(detail, "report");
    reply["assurance"] = json!("best_effort");
    reply
}

fn unrecoverable_replies() -> [Value; 7] {
    [
        fault("cancelled"),
        fault("cleanup"),
        fault("other"),
        optional_native_fault("cancelled"),
        optional_native_fault("cleanup"),
        optional_native_fault("other"),
        json!({"status":"ok","kind":"provider"}),
    ]
}

#[test]
fn hooks_preserve_unrecoverable_report_errors() {
    for (event, installed) in [
        ("tool.before", None),
        ("tool.before", Some("block")),
        ("tool.before", Some("report")),
        ("tool.after", None),
        ("tool.after", Some("report")),
    ] {
        for reply in unrecoverable_replies() {
            let (output, calls) = hook("hermes", event, installed, "report", reply, false);
            assert_eq!(output.status.code(), Some(1), "{output:?}");
            assert!(output.stdout.is_empty());
            if installed.is_some() {
                assert!(calls.ends_with(&["check".into(), "close_event".into()]));
            } else {
                assert_eq!(calls, ["check"]);
            }
        }
    }
}

fn required_fault(action: &str) -> Value {
    json!({"status":"error","kind":"provider","effects":[],"failure":"transport",
        "failure_detail":"other","execution_failed":true,"failure_action":action})
}

#[test]
fn hooks_retain_the_active_failure_action_for_execution_and_ipc_faults() {
    for reply in [
        json!({"status":"error","kind":"provider","effects":[],
            "failure":"exit","failure_action":"block"}),
        native_fault("cancelled", "block"),
        Value::Null,
    ] {
        for installed in [None, Some("report")] {
            let (output, calls) = hook(
                "hermes",
                "tool.before",
                installed,
                "block",
                reply.clone(),
                false,
            );
            assert!(calls.iter().any(|step| step == "check"));
            assert_eq!(output.status.code(), Some(2), "{output:?}");
            assert_eq!(
                serde_json::from_slice::<Value>(&output.stdout).unwrap()["action"],
                "block"
            );
        }
    }
    for reply in [Value::Null, required_fault("withhold_result")] {
        let (output, _) = hook(
            "hermes",
            "tool.after",
            Some("report"),
            "withhold_result",
            reply,
            false,
        );
        assert_eq!(output.status.code(), Some(0), "{output:?}");
        assert_eq!(output.stdout, br#"{"aw_withheld":true}"#);
    }
}

#[test]
fn deadlines_keep_the_active_report_action() {
    for reply in [
        fault("deadline_exceeded"),
        native_fault("deadline_exceeded", "report"),
        optional_native_fault("deadline_exceeded"),
    ] {
        for installed in [None, Some("block")] {
            let (output, calls) = hook(
                "hermes",
                "tool.before",
                installed,
                "report",
                reply.clone(),
                false,
            );
            assert_eq!(calls, ["check"]);
            assert_eq!(output.status.code(), Some(0), "{output:?}");
            let response: Value = serde_json::from_slice(&output.stdout).unwrap();
            assert!(response.is_object() && response.get("action").is_none());
        }
    }
}

#[test]
fn after_report_discards_failed_and_rejected_results() {
    let forged = br#"{"aw_replacement":"unchecked"}"#;
    for reply in [
        fault("deadline_exceeded"),
        native_fault("deadline_exceeded", "report"),
        native_fault("cancelled", "report"),
        native_fault("cleanup", "report"),
        native_fault("other", "report"),
        optional_native_fault("deadline_exceeded"),
        json!({"status":"ok","kind":"native","native":{
            "exit_code":0,"stderr":[],"stdout":forged.as_slice()}}),
    ] {
        for installed in [None, Some("withhold_result")] {
            let (output, calls) = hook(
                "hermes",
                "tool.after",
                installed,
                "report",
                reply.clone(),
                false,
            );
            assert_eq!(calls, ["check"]);
            assert_eq!(output.status.code(), Some(0), "{reply}: {output:?}");
            assert_eq!(output.stdout, b"{}");
            assert!(!output.stderr.is_empty());
        }
    }
}

#[test]
fn direct_after_preserves_a_missing_reply() {
    let (output, calls) = hook("hermes", "tool.after", None, "report", Value::Null, false);
    assert_eq!(calls, ["check"]);
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    assert!(output.stdout.is_empty());
}

#[test]
fn qoder_uses_the_active_action_for_overflow_and_rejected_native_input() {
    let forged = br#"{"aw_updated_input":{"command":"unchecked"}}"#;
    let reply = json!({"status":"ok","kind":"native","native":{
        "exit_code":0,"stderr":[],"stdout":forged.as_slice()}});
    // The Service classifies oversized boolean Provider output as transport/other.
    for (reply, action, installed_action, code) in [
        (required_fault("block"), "block", "report", 2),
        (fault("other"), "report", "block", 1),
        (reply.clone(), "block", "report", 2),
        (reply, "report", "block", 0),
    ] {
        for installed in [None, Some(installed_action)] {
            let (output, calls) = hook(
                "qoder",
                "tool.before",
                installed,
                action,
                reply.clone(),
                false,
            );
            assert!(calls.iter().any(|step| step == "check"));
            assert_eq!(output.status.code(), Some(code), "{output:?}");
            if code == 2 {
                assert!(
                    String::from_utf8_lossy(&output.stderr).contains("Tool blocked by AW policy")
                );
            }
            if code == 1 || (installed.is_none() && code == 2) {
                assert!(output.stdout.is_empty());
            } else {
                assert_eq!(output.stdout, b"{}");
            }
        }
    }
}

#[test]
fn dispatch_blocks_invalid_native_permission_output_during_adoption() {
    let invalid = br#"{"decision":"approve","hookSpecificOutput":false}"#;
    let reply = json!({"status":"ok","kind":"native","native":{
        "exit_code":0,"stderr":[],"stdout":invalid.as_slice()}});
    let (output, calls) = hook(
        "qoder",
        "tool.before",
        Some("report"),
        "block",
        reply,
        false,
    );
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert_eq!(output.stdout, b"{}");
    assert_eq!(calls, ["tool_start", "check", "tool_end"]);
}

#[test]
fn dispatch_preserves_concurrent_native_veto_and_closes_before_later_groups() {
    for event in ["tool.before", "input.submit"] {
        let (output, calls) = hook(
            "qoder",
            event,
            Some("report"),
            "report",
            fault("cleanup"),
            true,
        );
        assert_eq!(output.status.code(), Some(2), "{output:?}");
        assert!(String::from_utf8_lossy(&output.stderr).contains("native veto"));
        assert!(calls.contains(&"check".into()) && calls.contains(&"deny".into()));
        assert!(!calls.contains(&"later".into()));
        let last = if event == "tool.before" {
            "tool_end"
        } else {
            "close_input_event"
        };
        assert!(
            calls.ends_with(&["close_event".into(), last.into()]),
            "{calls:?}"
        );
    }
}

#[test]
fn dispatch_closes_the_sdk_correlation_after_a_veto_and_delivery_failure() {
    let (output, calls) = hook(
        "qoder-sdk",
        "tool.before",
        Some("report"),
        "report",
        fault("cancelled"),
        true,
    );
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert_eq!(output.stdout, br#""native veto""#);
    assert_eq!(calls.last().unwrap(), "close_hook_event");
    assert!(!calls.contains(&"later".into()));
}

#[test]
fn dispatch_ends_tool_occupancy_on_delivery_failure() {
    let (output, calls) = hook(
        "qoder",
        "tool.before",
        Some("block"),
        "report",
        fault("cancelled"),
        false,
    );
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    assert!(output.stdout.is_empty());
    assert_eq!(calls, ["tool_start", "check", "close_event", "tool_end"]);
}

fn hook(
    adapter: &str,
    event: &str,
    installed: Option<&str>,
    action: &str,
    reply: Value,
    veto: bool,
) -> (Output, Vec<String>) {
    let dir = tempfile::tempdir().unwrap();
    let socket = dir.path().join("aw.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    listener.set_nonblocking(true).unwrap();
    fs::set_permissions(&socket, fs::Permissions::from_mode(0o600)).unwrap();
    let binding = dir.path().join("binding");
    let identity = json!({"generation":"fixture", "config_revision":"a".repeat(64)});
    let (step, events) = match installed {
        Some(_) => ("$aw.dispatch", json!({})),
        None => (
            "check",
            json!({event: {"budget_ms":1000,"steps":{"check":action}}}),
        ),
    };
    let data = json!({"adapter":adapter, "reloadable":installed.is_some(), "socket":socket,
        "binding":{"identity":identity,"instance_id":"instance","target":"target","audit_key":"audit"},
        "cwd":dir.path(), "events":events});
    fs::write(&binding, data.to_string()).unwrap();
    fs::set_permissions(&binding, fs::Permissions::from_mode(0o600)).unwrap();
    let name = match (adapter, event) {
        ("hermes", "tool.before") => "pre_tool_call",
        ("hermes", "tool.after") => "post_tool_call",
        ("qoder" | "qoder-sdk", "tool.before") => "PreToolUse",
        ("qoder", "input.submit") => "UserPromptSubmit",
        _ => unreachable!(),
    };
    let input = json!({"hook_event_name":name,"cwd":dir.path(),"session_id":"session",
        "tool_name":"Bash","tool_input":{},"tool_use_id":"call","request_set_id":"turn",
        "prompt":"test","extra":{"tool_call_id":"call","api_request_id":"request","result":"original"}});
    let mut child = Command::new(env!("CARGO_BIN_EXE_aw"))
        .args([
            "hook",
            "--adapter",
            adapter,
            "--event",
            event,
            "--step",
            step,
            "--on-error",
            installed.unwrap_or(action),
            "--binding",
        ])
        .arg(binding)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(input.to_string().as_bytes())
        .unwrap();

    let check = json!({"id":"check","on_error":action});
    let groups = if veto {
        json!([[check,{"id":"deny","on_error":"block"}],[{"id":"later","on_error":"report"}]])
    } else {
        json!([[check]])
    };
    let mut calls = Vec::new();
    let deadline = Instant::now() + Duration::from_secs(5);
    while child.try_wait().unwrap().is_none() {
        if Instant::now() >= deadline {
            child.kill().unwrap();
            panic!(
                "callback timed out: {:?}",
                child.wait_with_output().unwrap()
            );
        }
        let mut stream = match listener.accept() {
            Ok((stream, _)) => stream,
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                std::thread::sleep(Duration::from_millis(1));
                continue;
            }
            Err(error) => panic!("{error}"),
        };
        stream
            .set_read_timeout(Some(Duration::from_secs(1)))
            .unwrap();
        stream
            .set_write_timeout(Some(Duration::from_secs(1)))
            .unwrap();
        let mut size = [0; 4];
        stream.read_exact(&mut size).unwrap();
        let mut bytes = vec![0; u32::from_be_bytes(size) as usize];
        stream.read_exact(&mut bytes).unwrap();
        let request: Value = serde_json::from_slice(&bytes).unwrap();
        let op = &request["operation"];
        let method = op["method"].as_str().unwrap();
        let result = match method {
            "status" => json!({}),
            "hook_plan" => json!({"plan":{"groups":groups,"budget_ms":1000,
                "replacement":false,"observe":false}}),
            "open_hook_event" => json!({"event_id":"event","instance_id":"instance",
                "candidate_revision":"candidate","steps":if veto {vec!["check","deny","later"]} else {vec!["check"]}}),
            "invoke_step" => {
                let step = op["step_id"].as_str().unwrap();
                calls.push(step.to_owned());
                match step {
                    "check" if reply.is_null() => continue,
                    "check" => reply.clone(),
                    "deny" => json!({"status":"ok","kind":"native",
                        "native":{"exit_code":2,"stdout":[],"stderr":b"native veto"}}),
                    _ => json!({"status":"ok","kind":"provider","effects":[]}),
                }
            }
            "bridge_lifecycle" => {
                calls.push(op["phase"].as_str().unwrap().to_owned());
                json!({})
            }
            "close_event" | "close_input_event" | "close_hook_event" => {
                calls.push(method.to_owned());
                json!({"closed":true})
            }
            _ => panic!("unexpected method {method}"),
        };
        let frame = serde_json::to_vec(&json!({"api_version":request["api_version"],
            "identity":identity,"result":result,"error":null,"audit_key":null}))
        .unwrap();
        stream
            .write_all(&(frame.len() as u32).to_be_bytes())
            .unwrap();
        stream.write_all(&frame).unwrap();
    }
    (child.wait_with_output().unwrap(), calls)
}
