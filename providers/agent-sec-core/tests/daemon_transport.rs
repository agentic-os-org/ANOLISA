//! Direct bounded daemon client transport tests (strict V2 wire contract, peer UID auth, parity, trace propagation, PII admission retries).

#[path = "support/daemon.rs"]
mod support;

#[path = "daemon_transport/recovery.rs"]
mod recovery;
#[path = "daemon_transport/wire.rs"]
mod wire;

use aw_provider::VERSION;
#[cfg(feature = "testing")]
use aw_provider_sec_core::daemon_client::{
    DaemonError, DaemonRequest, ErrorResponse, SuccessResponse, COMPATIBILITY_VERSION_V1,
    TRACE_CARRIER_VERSION_V1,
};
use aw_provider_sec_core::{run_with_transport, Transport};
use serde_json::{json, Value};
#[cfg(feature = "testing")]
use std::io::{BufRead, BufReader, Write};
#[cfg(feature = "testing")]
use std::sync::{atomic::AtomicBool, Mutex};
use std::{
    fs,
    io::Read,
    os::unix::net::UnixListener,
    path::Path,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    thread,
    time::Duration,
};
#[cfg(feature = "testing")]
use support::{
    check_final_tool_output_pii_request, scan_prompt_request, scan_tool_input_pii_request,
    scan_tool_output_pii_request, scan_user_pii_request,
};
use support::{scan_code_request, temp_dir};

#[test]
fn daemon_only_describe_omits_check_skill_until_cli_is_supplied() {
    let raw = serde_json::to_vec(&json!({
        "api_version": VERSION,
        "method": "describe",
        "request_id": "desc-1"
    }))
    .unwrap();

    let mut input = raw.as_slice();
    let mut out_no_cli = Vec::new();
    run_with_transport(
        &mut input,
        &mut out_no_cli,
        Path::new(""),
        Path::new("/tmp/nonexistent.sock"),
        Duration::from_secs(1),
        false,
        Transport::Daemon,
    )
    .unwrap();
    let desc_no_cli: Value = serde_json::from_slice(&out_no_cli).unwrap();
    let ops_no_cli: Vec<&str> = desc_no_cli["operations"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|op| op["name"].as_str())
        .collect();
    assert!(!ops_no_cli.contains(&"check_skill"));
    assert!(ops_no_cli.contains(&"scan_code"));
    assert!(ops_no_cli.contains(&"scan_prompt"));
    assert!(ops_no_cli.contains(&"scan_user_input"));
    assert!(ops_no_cli.contains(&"scan_tool_input"));
    assert!(ops_no_cli.contains(&"scan_tool_output"));
    assert!(ops_no_cli.contains(&"check_final_tool_output"));

    let mut input2 = raw.as_slice();
    let mut out_with_cli = Vec::new();
    run_with_transport(
        &mut input2,
        &mut out_with_cli,
        Path::new("/usr/bin/agent-sec-cli"),
        Path::new("/tmp/nonexistent.sock"),
        Duration::from_secs(1),
        false,
        Transport::Daemon,
    )
    .unwrap();
    let desc_with_cli: Value = serde_json::from_slice(&out_with_cli).unwrap();
    let ops_with_cli: Vec<&str> = desc_with_cli["operations"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|op| op["name"].as_str())
        .collect();
    assert!(ops_with_cli.contains(&"check_skill"));
}

#[test]
fn non_root_daemon_is_rejected_before_writing_request() {
    let dir = temp_dir("uid");
    let sock = dir.join("daemon.sock");
    let listener = UnixListener::bind(&sock).unwrap();
    let bytes_seen = Arc::new(AtomicUsize::new(0));
    let seen_clone = Arc::clone(&bytes_seen);
    let handle = thread::spawn(move || {
        if let Ok((mut stream, _)) = listener.accept() {
            let _ = stream.set_read_timeout(Some(Duration::from_millis(200)));
            let mut buf = [0u8; 64];
            if let Ok(n) = stream.read(&mut buf) {
                seen_clone.fetch_add(n, Ordering::Relaxed);
            }
        }
    });

    let req = serde_json::to_vec(&scan_code_request("echo ok", 2000)).unwrap();
    let mut input = req.as_slice();
    let mut output = Vec::new();
    run_with_transport(
        &mut input,
        &mut output,
        Path::new(""),
        &sock,
        Duration::from_secs(5),
        false,
        Transport::Daemon,
    )
    .unwrap();
    let reply: Value = serde_json::from_slice(&output).unwrap();
    if unsafe { libc::geteuid() } != 0 {
        assert_eq!(reply["status"], "error");
        assert_eq!(reply["error_code"], "daemon_peer_auth_failed");
        handle.join().unwrap();
        assert_eq!(bytes_seen.load(Ordering::Relaxed), 0);
    }
    let _ = fs::remove_dir_all(&dir);
}

#[cfg(feature = "testing")]
fn invoke_binary_daemon(socket: &Path, request: &Value) -> Value {
    let mut cmd = std::process::Command::new(env!("CARGO_BIN_EXE_aw-provider-sec-core"));
    cmd.args(["--transport", "daemon", "--socket"])
        .arg(socket)
        .env("AGENT_SEC_TEST_SKIP_SERVER_UID_CHECK", "1")
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped());
    let mut child = cmd.spawn().unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(request).unwrap())
        .unwrap();
    let out = child.wait_with_output().unwrap();
    assert!(
        out.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).unwrap()
}

#[cfg(feature = "testing")]
fn scan_with_replies(name: &str, error: &str, refusals: usize, budget_ms: u64) -> (Value, usize) {
    let dir = temp_dir(name);
    let socket = dir.join("scan.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    let (reply, count) = thread::scope(|scope| {
        let server = scope.spawn(move || {
            let mut calls = 0;
            for stream in listener.incoming() {
                let mut stream = stream.unwrap();
                let mut line = String::new();
                if BufReader::new(&stream).read_line(&mut line).unwrap() == 0 {
                    break;
                }
                let request: DaemonRequest = serde_json::from_str(&line).unwrap();
                assert_eq!(request.method, "action.pii_scan");
                calls += 1;
                let summary = if calls <= refusals {
                    json!({"error_type":error})
                } else {
                    json!({"source":"user_input","bytes_scanned":4,"truncated":false})
                };
                let result = json!({"ok":calls > refusals,"verdict":"pass","summary":summary});
                let _ = writeln!(stream, "{}", json!({"requestId":"scan","result":result}));
            }
            calls
        });
        let reply = invoke_binary_daemon(&socket, &scan_user_pii_request("safe", budget_ms));
        drop(std::os::unix::net::UnixStream::connect(&socket).unwrap());
        (reply, server.join().unwrap())
    });
    fs::remove_dir_all(dir).unwrap();
    (reply, count)
}

#[cfg(feature = "testing")]
#[test]
fn busy_pii_scan_retries_until_admitted() {
    let (reply, count) = scan_with_replies("transient", "scan_busy", 3, 1000);
    assert_eq!(reply["status"], "ok", "{reply}");
    assert_eq!(count, 4);
}

#[cfg(feature = "testing")]
#[test]
fn other_scan_errors_are_terminal() {
    let (reply, count) = scan_with_replies("terminal", "scan_error", 1, 1000);
    assert_eq!(reply["error_code"], "scan_error", "{reply}");
    assert_eq!(count, 1);
}

#[cfg(feature = "testing")]
#[test]
fn busy_pii_scan_exhausts_one_budget() {
    let start = std::time::Instant::now();
    let (reply, count) = scan_with_replies("busy", "scan_busy", 200, 100);
    assert_eq!(reply["error_code"], "deadline_exceeded", "{reply}");
    assert!((2..200).contains(&count), "{count}");
    assert!(start.elapsed() < Duration::from_secs(2));
}

#[cfg(feature = "testing")]
#[test]
fn daemon_transport_parity_trace_and_zero_cli_spawn() {
    let dir = temp_dir("parity");
    let sock = dir.join("daemon.sock");
    let listener = UnixListener::bind(&sock).unwrap();
    listener.set_nonblocking(true).unwrap();

    let stop = Arc::new(AtomicBool::new(false));
    let connections = Arc::new(AtomicUsize::new(0));
    let recorded: Arc<Mutex<Vec<DaemonRequest>>> = Arc::new(Mutex::new(Vec::new()));
    let mode = Arc::new(Mutex::new("normal".to_string()));

    let srv = thread::spawn({
        let stop = Arc::clone(&stop);
        let connections = Arc::clone(&connections);
        let recorded = Arc::clone(&recorded);
        let socket = sock.clone();
        let mode = Arc::clone(&mode);
        move || {
            while !stop.load(Ordering::Acquire) {
                let Ok((mut stream, _)) = listener.accept() else {
                    thread::sleep(Duration::from_millis(5));
                    continue;
                };
                let seq = connections.fetch_add(1, Ordering::Relaxed) + 1;
                stream.set_nonblocking(false).unwrap();
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut line = String::new();
                if reader.read_line(&mut line).unwrap_or(0) == 0 {
                    continue;
                }
                let raw: Value = serde_json::from_str(&line).expect("valid JSON line");
                assert!(
                    raw.get("requestId").is_none(),
                    "V2 DaemonRequest must not contain client requestId: {raw}"
                );
                let req: DaemonRequest =
                    serde_json::from_str(&line).expect("strict V2 DaemonRequest decode");
                if let Some(tc) = &req.trace_context {
                    assert_eq!(tc.version, TRACE_CARRIER_VERSION_V1);
                }
                if let Some(cm) = &req.compatibility {
                    assert_eq!(cm.version, COMPATIBILITY_VERSION_V1);
                }
                recorded.lock().unwrap().push(req.clone());
                let current_mode = mode.lock().unwrap().clone();
                if current_mode == "sleep" {
                    thread::sleep(Duration::from_millis(400));
                    continue;
                }
                let srv_req_id = format!("daemon-srv-{seq}");
                let redact = req.params["redactOutput"] == true;
                if (redact && current_mode == "drop-redaction")
                    || (current_mode == "drop-review"
                        && req.params["text"].as_str().unwrap().contains("[MASKED]"))
                {
                    continue;
                }
                let resp = if current_mode == "error" {
                    serde_json::to_value(ErrorResponse {
                        request_id: srv_req_id,
                        error: DaemonError {
                            code: "backend_down".to_owned(),
                            message: "boom".to_owned(),
                        },
                    })
                    .unwrap()
                } else {
                    let result = match req.method.as_str() {
                        "action.code_scan" => {
                            let code = req.params["code"].as_str().unwrap();
                            let verdict = if code.contains("rm -rf") {
                                "deny"
                            } else {
                                "pass"
                            };
                            json!({"ok": true, "verdict": verdict})
                        }
                        "action.prompt_scan" => {
                            let text = req.params["text"].as_str().unwrap();
                            let trimmed = text.trim();
                            let risky = text.contains("INJECT");
                            json!({
                                "schema_version": "1.0",
                                "ok": !risky,
                                "verdict": if risky { "deny" } else { "pass" },
                                "input_truncated": false,
                                "input_bytes_scanned": trimmed.len(),
                                "degraded": false,
                                "layers_failed": [],
                                "layer_results": [{"layer": "rule_engine"}]
                            })
                        }
                        "action.pii_scan" if redact && current_mode == "busy-once" => {
                            *mode.lock().unwrap() = "normal".into();
                            json!({"ok":false,"verdict":"pass","summary":{"error_type":"scan_busy"}})
                        }
                        "action.pii_scan" => {
                            let text = req.params["text"].as_str().unwrap();
                            let verdict = if text.contains("SENSITIVE") {
                                "deny"
                            } else if text.contains("EMAIL") {
                                "warn"
                            } else {
                                "pass"
                            };
                            let mut report = json!({
                                "ok": true,
                                "verdict": verdict,
                                "summary": {
                                    "source": req.params["source"],
                                    "ruleset_id": "fixture-v2",
                                    "truncated": false,
                                    "bytes_scanned": text.len()
                                }
                            });
                            if redact {
                                report["redacted_text"] = json!(text
                                    .replace("SENSITIVE", "[MASKED]")
                                    .replace("EMAIL", "[MASKED]"));
                                if current_mode == "omitted" {
                                    report["summary"]["redacted_text_omitted"] = json!(true);
                                }
                                if current_mode == "invalid-omission" {
                                    report["summary"]["redacted_text_omitted"] = json!("false");
                                }
                                if current_mode == "incomplete" {
                                    report["summary"]["truncated"] = json!(true);
                                }
                            }
                            report
                        }
                        _ => unreachable!(),
                    };
                    serde_json::to_value(SuccessResponse {
                        request_id: srv_req_id,
                        result,
                    })
                    .unwrap()
                };
                if current_mode == "restart-between-scans" {
                    // Hide the listener before the reply can trigger the next scan.
                    let hidden = socket.with_extension("offline");
                    fs::rename(&socket, &hidden).unwrap();
                    writeln!(stream, "{resp}").unwrap();
                    thread::sleep(Duration::from_millis(120));
                    fs::rename(hidden, &socket).unwrap();
                } else {
                    writeln!(stream, "{resp}").unwrap();
                }
            }
        }
    });

    // 1. scan_code pass & block + traceContext/compatibility
    let pass_code = invoke_binary_daemon(&sock, &scan_code_request("echo safe", 2000));
    assert_eq!(pass_code["status"], "ok");
    assert_eq!(
        pass_code["effects"],
        json!([{"type": "observe", "reason_code": "code_pass"}])
    );

    let deny_code = invoke_binary_daemon(&sock, &scan_code_request("rm -rf /tmp/x", 2000));
    assert_eq!(deny_code["status"], "ok");
    assert_eq!(
        deny_code["effects"],
        json!([{"type": "block", "reason_code": "code_risk"}])
    );

    // 2. scan_prompt pass, whitespace skip, and block
    let pass_prompt = invoke_binary_daemon(&sock, &scan_prompt_request("hello", 2000));
    assert_eq!(
        pass_prompt["effects"],
        json!([{"type": "observe", "reason_code": "prompt_pass"}])
    );
    let empty_prompt = invoke_binary_daemon(&sock, &scan_prompt_request("  \n\t ", 2000));
    assert_eq!(
        empty_prompt["effects"],
        json!([{"type": "observe", "reason_code": "prompt_pass"}])
    );
    let deny_prompt = invoke_binary_daemon(&sock, &scan_prompt_request("INJECT", 2000));
    assert_eq!(
        deny_prompt["effects"],
        json!([{"type": "block", "reason_code": "prompt_risk"}])
    );

    // 3. scan_user_input pass & block
    let pass_pii = invoke_binary_daemon(&sock, &scan_user_pii_request("public", 2000));
    assert_eq!(
        pass_pii["effects"],
        json!([{"type": "observe", "reason_code": "pii_pass"}])
    );
    let deny_pii = invoke_binary_daemon(&sock, &scan_user_pii_request("my SENSITIVE token", 2000));
    assert_eq!(
        deny_pii["effects"],
        json!([{"type": "block", "reason_code": "pii_risk"}])
    );

    // 4. scan_tool_input and scan_tool_output over daemon without --cli
    let deny_tool_in = invoke_binary_daemon(
        &sock,
        &scan_tool_input_pii_request("curl -H SENSITIVE", 2000),
    );
    assert_eq!(deny_tool_in["status"], "ok");
    assert_eq!(deny_tool_in["effects"][0]["type"], "block");
    assert_eq!(deny_tool_in["effects"][0]["reason_code"], "pii_risk");

    let replace_tool_out = invoke_binary_daemon(
        &sock,
        &scan_tool_output_pii_request("secret SENSITIVE value", 2000),
    );
    assert_eq!(replace_tool_out["status"], "ok");
    assert_eq!(
        replace_tool_out["effects"][0],
        json!({"type":"replace_result",
        "reason_code":"pii_risk","text":"Sensitive data detected by AW; content withheld."})
    );

    let deny_final = invoke_binary_daemon(
        &sock,
        &check_final_tool_output_pii_request("final SENSITIVE value", 2000),
    );
    assert_eq!(deny_final["status"], "ok");
    assert_eq!(deny_final["effects"][0]["type"], "block");
    assert_eq!(deny_final["effects"][0]["reason_code"], "pii_risk");

    // 5. Verify traceContext.version == 1, baggage, and compatibility on scan_code call
    let calls = recorded.lock().unwrap().clone();
    assert!(!calls.is_empty());
    let first = &calls[0];
    let compat = first.compatibility.as_ref().expect("compatibility present");
    assert_eq!(compat.version, 1);
    assert_eq!(compat.trace_id.as_deref(), Some("trace-abc-123"));
    let tc = first.trace_context.as_ref().expect("traceContext present");
    assert_eq!(tc.version, 1);
    let baggage = tc.baggage.as_deref().unwrap();
    assert!(baggage.contains("agentsec.agent.name=qoder"));
    assert!(baggage.contains("agentsec.session.id=sess-1"));
    assert!(baggage.contains("agentsec.tool_call.id=native-tool-9"));

    let mask_request = |text: &str| {
        let mut request = scan_tool_output_pii_request(text, 2000);
        request.as_object_mut().unwrap().remove("input_digest");
        request["config"]["pii"]["output_mode"] = json!("mask");
        request["event"]["tool"]["result"] = json!(text);
        support::bind_req(request)
    };
    for (text, expected) in [
        ("EMAIL", json!({"type":"observe","reason_code":"pii_pass"})),
        (
            "EMAIL SENSITIVE",
            json!({"type":"replace_result","reason_code":"pii_risk","text":"[MASKED] [MASKED]"}),
        ),
    ] {
        let mut request = mask_request(text);
        request.as_object_mut().unwrap().remove("input_digest");
        request["config"]["pii"]["min_severity"] = json!("deny");
        let reply = invoke_binary_daemon(&sock, &support::bind_req(request));
        assert_eq!(reply["effects"][0], expected);
    }
    recorded.lock().unwrap().clear();
    let pass = invoke_binary_daemon(&sock, &mask_request("public"));
    assert_eq!(
        pass["effects"],
        json!([{"type":"observe","reason_code":"pii_pass"}])
    );
    let calls = std::mem::take(&mut *recorded.lock().unwrap());
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0].params["redactOutput"], false);

    let mask = mask_request("contact SENSITIVE for delivery");
    // Publish the same listener after a short outage. The normal masking
    // sequence below must still run exactly once without --wait-for-backend.
    let hidden = dir.join("hidden.sock");
    fs::rename(&sock, &hidden).unwrap();
    let result = thread::scope(|scope| {
        scope.spawn(|| {
            thread::sleep(Duration::from_millis(60));
            fs::rename(&hidden, &sock).unwrap();
        });
        invoke_binary_daemon(&sock, &mask)
    });
    assert_eq!(
        result["effects"],
        json!([{"type":"replace_result","reason_code":"pii_risk",
        "text":"contact [MASKED] for delivery"}])
    );
    let calls = std::mem::take(&mut *recorded.lock().unwrap());
    assert_eq!(calls.len(), 4);
    assert_eq!(calls[0].params["redactOutput"], false);
    assert_eq!(calls[1].params["redactOutput"], false);
    assert_eq!(calls[1].params["text"], "");
    assert_eq!(calls[2].params["redactOutput"], true);
    assert_eq!(calls[2].params["text"], "contact SENSITIVE for delivery");
    assert_eq!(calls[2].trace_context, calls[0].trace_context);
    assert_eq!(calls[3].params["redactOutput"], false);
    assert_eq!(calls[3].params["text"], "contact [MASKED] for delivery");

    *mode.lock().unwrap() = "busy-once".into();
    let retried = invoke_binary_daemon(&sock, &mask);
    assert_eq!(retried["effects"], result["effects"]);
    let retried_calls = std::mem::take(&mut *recorded.lock().unwrap());
    assert_eq!(retried_calls.len(), calls.len() + 1);
    assert_eq!(retried_calls[2].params, calls[2].params);
    assert_eq!(retried_calls[3].params, calls[2].params);
    assert_eq!(retried_calls[4].params, calls[3].params);

    *mode.lock().unwrap() = "omitted".into();
    assert_eq!(
        invoke_binary_daemon(&sock, &mask)["effects"][0]["text"],
        "Sensitive data detected by AW; content withheld."
    );
    for (case, error) in [
        ("incomplete", "incomplete_pii_scan"),
        ("invalid-omission", "invalid_scan_result"),
        ("drop-redaction", "daemon_transport_error"),
    ] {
        *mode.lock().unwrap() = case.into();
        let before = connections.load(Ordering::Relaxed);
        let reply = invoke_binary_daemon(&sock, &mask);
        // Even on EOF after the request, send the redaction only once.
        assert_eq!(connections.load(Ordering::Relaxed), before + 3);
        assert_eq!(reply["error_code"], error);
        assert!(reply.get("effects").is_none());
    }

    *mode.lock().unwrap() = "drop-review".into();
    let mut structured = mask.clone();
    structured.as_object_mut().unwrap().remove("input_digest");
    structured["event"]["tool"]["result"] = json!({"stdout":"contact SENSITIVE for delivery"});
    let reply = invoke_binary_daemon(&sock, &support::bind_req(structured));
    assert_eq!(reply["error_code"], "daemon_transport_error");
    assert!(reply.get("effects").is_none());

    // 6. Daemon error & timeout never retry and never fall back to CLI
    *mode.lock().unwrap() = "error".to_string();
    let count_before_err = connections.load(Ordering::Relaxed);
    let err_reply = invoke_binary_daemon(&sock, &scan_code_request("echo ok", 2000));
    assert_eq!(err_reply["status"], "error");
    assert_eq!(err_reply["error_code"], "daemon_failed");
    assert_eq!(connections.load(Ordering::Relaxed), count_before_err + 1);

    *mode.lock().unwrap() = "sleep".to_string();
    let count_before_timeout = connections.load(Ordering::Relaxed);
    let timeout_reply = invoke_binary_daemon(&sock, &scan_code_request("echo ok", 100));
    assert_eq!(timeout_reply["status"], "error");
    assert_eq!(timeout_reply["error_code"], "deadline_exceeded");
    assert_eq!(
        connections.load(Ordering::Relaxed),
        count_before_timeout + 1
    );

    // Two 120 ms outages exhaust the shared 200 ms allowance. The value
    // scan must not follow the serialized result and field name scans.
    *mode.lock().unwrap() = "restart-between-scans".into();
    recorded.lock().unwrap().clear();
    let mut public = scan_tool_output_pii_request("public", 2000);
    public.as_object_mut().unwrap().remove("input_digest");
    public["event"]["tool"]["result"] = json!({"stdout":"public"});
    let reply = invoke_binary_daemon(&sock, &support::bind_req(public));
    assert_eq!(reply["error_code"], "daemon_transport_error", "{reply}");
    let calls = std::mem::take(&mut *recorded.lock().unwrap());
    assert_eq!(calls.len(), 2);
    assert_eq!(calls[1].params["text"], "stdout");

    stop.store(true, Ordering::Release);
    srv.join().unwrap();
    let _ = fs::remove_dir_all(&dir);
}
