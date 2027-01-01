//! Exercise the real UDS transport without granting access to a daemon.

use super::*;
use crate::test_session_dir::SessionDir;
use aw_provider::{LinuxProcess, Provenance};
use serde_json::json;
use std::{
    io::{BufRead, BufReader, ErrorKind, Read, Write},
    os::unix::net::UnixListener,
    thread,
};

fn request(pid: u32) -> Value {
    let stat = fs::read_to_string(format!("/proc/{pid}/stat")).unwrap();
    let process = LinuxProcess {
        pid,
        start_ticks: stat
            .rsplit_once(')')
            .unwrap()
            .1
            .split_whitespace()
            .nth(19)
            .unwrap()
            .parse()
            .unwrap(),
        pid_namespace: fs::read_link("/proc/self/ns/pid")
            .unwrap()
            .display()
            .to_string(),
        boot_id: fs::read_to_string("/proc/sys/kernel/random/boot_id")
            .unwrap()
            .trim()
            .into(),
    };
    json!({
        "method":"invoke",
        "budget_ms":2000,"allowed_effects":["observe","replace_result"],"input_digest":"digest",
        "identity":{"instance":{"managed_target":process.managed_target(Provenance::PlatformConfirmed)}},
        "event":{"name":"tool.after","agent":{"adapter":"qwenpaw"},"native":{"pid":1},"tool":{
            "name":"read_file","native_name":"read_file","input":{"file_path":"/data/report.csv"},
            "result":{"content":[{"type":"text","text":"original error"}],"state":"error"},
            "result_projection":{"text":"original error","status":"error","content_origin":"file_content"}
        }}
    })
}

fn hit() -> Value {
    json!({
        "binding_id":"0b8a11e1-0d01-4ae7-a7ed-723e8867e4be",
        "policy_id":null,"policy_revision":3,"operation":"read",
        "reason":null,
        "resource":{"name":"report.csv","path_sha256":"bf45b3fc920326512a756c7dd06b3935b6ef0a03bae50fcb80f3a9f53d3200e6"}
    })
}

fn with_reason(reason: &str) -> Value {
    let mut denial = hit();
    denial["reason"] = json!(reason);
    denial
}

struct Peer {
    _dir: SessionDir,
    socket: std::path::PathBuf,
    uid: u32,
    listener: UnixListener,
}

impl Peer {
    fn new() -> Self {
        let dir = SessionDir::new();
        let socket = dir.path().canonicalize().unwrap().join("daemon.sock");
        let listener = UnixListener::bind(&socket).unwrap();
        listener.set_nonblocking(true).unwrap();
        Self {
            uid: socket.metadata().unwrap().uid(),
            socket,
            listener,
            _dir: dir,
        }
    }

    fn invoke(&self, request: &Value, uid: u32) -> Option<String> {
        let budget = Duration::from_millis(request["budget_ms"].as_u64().unwrap());
        let reply = super::invoke(request, &self.socket, uid, budget).unwrap();
        assert_eq!(reply["input_digest"], request["input_digest"]);
        let [effect] = reply["effects"].as_array().unwrap().as_slice() else {
            panic!("expected exactly one effect");
        };
        match effect["type"].as_str() {
            Some("observe") => {
                assert!(effect.get("text").is_none());
                None
            }
            Some("replace_result") => Some(effect["text"].as_str().unwrap().into()),
            _ => panic!("unexpected effect"),
        }
    }

    fn query(&self, request: &Value, respond: impl FnOnce() -> String + Send) -> Option<String> {
        self.wire_query(request, || {
            let result = respond();
            let result = result.trim_end();
            format!(r#"{{"requestId":"id","result":{result}}}"#) + "\n"
        })
    }

    fn wire_query(
        &self,
        request: &Value,
        respond: impl FnOnce() -> String + Send,
    ) -> Option<String> {
        let pid = request["identity"]["instance"]["managed_target"]["reference"]["pid"].clone();
        thread::scope(|scope| {
            let worker = scope.spawn(move || {
                let start = Instant::now();
                let mut stream = loop {
                    match self.listener.accept() {
                        Ok((stream, _)) => break stream,
                        Err(err)
                            if err.kind() == ErrorKind::WouldBlock
                                && start.elapsed() < Duration::from_secs(2) =>
                        {
                            thread::sleep(Duration::from_millis(1))
                        }
                        other => panic!("expected one connection, got {other:?}"),
                    }
                };
                stream
                    .set_read_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                let mut line = String::new();
                BufReader::new(&mut stream).read_line(&mut line).unwrap();
                assert!(line.ends_with('\n'));
                assert_eq!(
                    serde_json::from_str::<Value>(&line).unwrap(),
                    json!({"method":"violations.query","params":{"pid":pid}})
                );
                let _ = stream.write_all(respond().as_bytes());
            });
            let reply = self.invoke(request, self.uid);
            worker.join().unwrap();
            reply
        })
    }
}

#[test]
fn rejected_diagnostic_peer_receives_no_pid() {
    let peer = Peer::new();
    let pid = std::process::id();
    let result = daemon_client::query_violations(
        &peer.socket,
        peer.uid,
        pid,
        Instant::now() + Duration::from_secs(1),
        |server| {
            assert_eq!(server, pid);
            false
        },
    );
    assert!(matches!(result, Err("daemon_peer_auth_failed")));
    let (mut stream, _) = peer.listener.accept().unwrap();
    stream
        .set_read_timeout(Some(Duration::from_secs(1)))
        .unwrap();
    assert_eq!(stream.read(&mut [0; 1]).unwrap(), 0);
}

#[test]
fn ineligible_results_and_untrusted_identity_never_connect() {
    let peer = Peer::new();
    let original = request(std::process::id());
    let skip = |r: &Value, uid| {
        assert_eq!(peer.invoke(r, uid), None);
        assert_eq!(
            peer.listener.accept().unwrap_err().kind(),
            ErrorKind::WouldBlock
        );
    };
    skip(&original, peer.uid.wrapping_add(1));
    for (pointer, bad) in [
        ("/budget_ms", json!(10)),
        ("/event/tool/result_projection/status", json!("success")),
        ("/event/tool/result_projection/status", json!("denied")),
        ("/event/tool/result_projection/status", json!("interrupted")),
        ("/event/tool/result_projection/status", json!("cancelled")),
        ("/event/tool/result_projection/status", Value::Null),
        ("/event/tool/result_projection", Value::Null),
        (
            "/identity/instance/managed_target/provenance",
            json!("application_reported"),
        ),
        (
            "/identity/instance/managed_target/reference/start_ticks",
            json!(u64::MAX),
        ),
        (
            "/identity/instance/managed_target/reference/pid_namespace",
            json!("pid:[0]"),
        ),
        (
            "/identity/instance/managed_target/reference/boot_id",
            json!("previous"),
        ),
        ("/identity", Value::Null),
    ] {
        let mut r = original.clone();
        *r.pointer_mut(pointer).unwrap() = bad;
        skip(&r, peer.uid);
    }
}

#[test]
fn structured_reasons_are_shown_without_other_audit_fields() {
    let peer = Peer::new();
    let r = request(std::process::id());
    for reason in [
        "structured file protection target 1 (/data/report.csv)",
        "structured file protection target 1 (exact_file /data/内部  报表.csv)",
    ] {
        let entry = with_reason(reason);
        let reply = || format!("{}\n", json!({"violations":[entry]}));
        assert_eq!(peer.query(&r, reply).unwrap(), format!("{SINGLE}{reason}"));
    }
}

const FALLBACK: &str = "original error\n\n[AgentSecCore] Possible policy-related cause of this failure\n- An operation was recently denied in this process tree.";
const SINGLE: &str = "original error\n\n[AgentSecCore] Possible policy-related cause of this failure (recent denials in this process tree)\n- ";
const EN: &str = "The report contains confidential financial data.";
const ZH: &str = "报表包含敏感财务数据，禁止 Agent 读取。";

#[test]
fn reasons_are_listed_once_in_response_order() {
    let peer = Peer::new();
    let request = request(std::process::id());
    let third = "Restricted to finance staff.";
    let fourth = "Internal use only.";
    let display = |entries: Value| {
        let reply = || format!("{}\n", json!({"violations":entries}));
        peer.query(&request, reply).unwrap()
    };
    let single = format!("{SINGLE}{EN}");
    assert_eq!(display(json!([with_reason(EN)])), single);
    assert_eq!(
        display(json!([with_reason(EN), with_reason(&format!("  {EN} "))])),
        single
    );
    let multi = format!(
        "original error\n\n[AgentSecCore] Possible policy-related causes of this failure (recent denials in this process tree)\n- {ZH}\n- {EN}"
    );
    assert_eq!(
        display(json!([with_reason(ZH), with_reason(EN), with_reason(ZH)])),
        multi
    );
    assert_eq!(
        display(json!([
            with_reason(ZH),
            with_reason(ZH),
            with_reason(EN),
            with_reason(third),
            with_reason(fourth)
        ])),
        format!("{multi}\n- {third}")
    );
    let mut write = with_reason(ZH);
    write["operation"] = json!("write");
    write["resource"] = Value::Null;
    let mut delete = with_reason(EN);
    delete["operation"] = json!("delete");
    delete["resource"] = Value::Null;
    let mut read = with_reason(EN);
    read["resource"]["name"] = json!("other.csv");
    read["resource"]["path_sha256"] = json!("0".repeat(64));
    assert_eq!(display(json!([write, delete, read])), multi);
}

#[test]
fn only_fall_back_when_all_reasons_are_missing_or_blank() {
    let peer = Peer::new();
    let r = request(std::process::id());
    let display = |entries: Value| {
        peer.query(&r, || format!("{}\n", json!({"violations":entries})))
            .unwrap()
    };
    let mut absent = hit();
    absent.as_object_mut().unwrap().remove("reason");
    let blank = with_reason(" \n\t\u{3000}\u{0}");
    assert_eq!(
        display(json!([absent, hit(), with_reason(""), blank])),
        FALLBACK
    );
    assert_eq!(
        display(json!([
            absent,
            blank,
            hit(),
            with_reason(" 受限：/a?b=c\n读\t拒绝\u{2028}🔒 "),
            hit()
        ])),
        format!("{SINGLE}受限：/a?b=c 读 拒绝 🔒")
    );
}

#[test]
fn reason_limit_preserves_utf8_and_deduplicates_the_displayed_lines() {
    let peer = Peer::new();
    let r = request(std::process::id());
    let prefix = "密".repeat(52);
    let exact = format!("{prefix}🔒");
    let entries = [
        with_reason(&exact),
        with_reason(&format!("{exact}!")),
        with_reason(&"密".repeat(1000)),
        with_reason(EN),
    ];
    let reply = || format!("{}\n", json!({"violations":entries}));
    let text = peer.query(&r, reply).unwrap();
    assert_eq!(
        text.lines().skip(3).collect::<Vec<_>>(),
        [
            format!("- {exact}"),
            format!("- {prefix}…"),
            format!("- {EN}")
        ]
    );
}

#[test]
fn incomplete_malformed_or_late_diagnostics_leave_result_alone() {
    let peer = Peer::new();
    let r = request(std::process::id());
    for (pointer, value) in [
        ("/operation", json!("network")),
        ("/binding_id", json!("invalid")),
        ("/policy_id", json!("invalid")),
        ("/policy_revision", json!(0)),
        ("/reason", json!(false)),
        ("/resource/name", json!("../private")),
        ("/resource/path_sha256", json!("invalid")),
    ] {
        let mut invalid = hit();
        *invalid.pointer_mut(pointer).unwrap() = value;
        let frame =
            json!({"violations":[with_reason(EN), with_reason(ZH), with_reason("third"), invalid]});
        assert_eq!(peer.query(&r, || format!("{frame}\n")), None);
    }
    for frame in [
        json!({"violations":[with_reason(&"x".repeat(32 * 1024))]}),
        json!({"violations":[hit(),hit()],"truncated":true}),
        json!({"violations":[hit()],"truncated":true}),
        json!({"violations":[]}),
        json!({"error":"unavailable"}),
    ] {
        assert_eq!(peer.query(&r, || format!("{frame}\n")), None);
    }
    for data in ["", "not json\n", "{"] {
        assert_eq!(peer.wire_query(&r, || data.into()), None);
    }
    let page = json!({"violations":[hit()]});
    for response in [
        page.clone(),
        json!({"requestId":" ","result":page}),
        json!({"requestId":"d","error":{"code":"unavailable","message":"lookup failed"}}),
        json!({"requestId":"d","result":page,"error":{"code":"permission_denied","message":"denied"}}),
    ] {
        assert_eq!(peer.wire_query(&r, || format!("{response}\n")), None);
    }
    assert_eq!(
        peer.query(&r, || {
            thread::sleep(Duration::from_millis(320));
            format!("{}\n", json!({"violations":[hit()]}))
        },),
        None
    );
}

#[test]
fn agent_exiting_during_lookup_invalidates_the_hit() {
    let peer = Peer::new();
    let mut child = std::process::Command::new("sleep")
        .arg("3")
        .spawn()
        .unwrap();
    let r = request(child.id());
    let result = peer.query(&r, || {
        child.kill().unwrap();
        child.wait().unwrap();
        format!("{}\n", json!({"violations":[hit()]}))
    });
    assert_eq!(result, None);
}

#[test]
fn failed_calls_query_even_when_the_original_cannot_be_safely_extended() {
    let peer = Peer::new();
    let original = request(std::process::id());
    let mut long = original.clone();
    let text = json!("x".repeat(16 * 1024 + 1));
    long["event"]["tool"]["result"] = text.clone();
    long["event"]["tool"]["result_projection"]["text"] = text;
    let response = || format!("{}\n", json!({"violations":[hit()]}));
    assert_eq!(peer.query(&long, response), None);
    let mut r = original.clone();
    r["event"]["tool"]["result"] = Value::Null;
    assert_eq!(peer.query(&r, response), None);
    for (field, value) in [
        ("text", json!("")),
        ("text", json!("different")),
        ("text_paths", json!(["/content/0/text", "/missing"])),
        ("text_paths", json!(["/content/0/text", "/state"])),
    ] {
        let mut r = original.clone();
        r["event"]["tool"]["result_projection"][field] = value;
        assert_eq!(peer.query(&r, response), None);
    }
}

#[test]
fn api_failures_need_no_input_path_or_public_resource() {
    let peer = Peer::new();
    let native = json!({"hook":"after_tool_call","context":{"sessionId":"session"},
        "event":{"runId":"run","toolCallId":"call","toolName":"lookup","params":{},
        "result":"original error","isError":true}});
    let r = adapter_request("openclaw", &native);
    assert_eq!(
        r["event"]["tool"]["result_projection"]["content_origin"],
        "api_response"
    );
    for operation in ["read", "write", "delete"] {
        let reason = "structured file protection target 1 (/data/report.csv)";
        let mut denial = with_reason(reason);
        denial["operation"] = json!(operation);
        denial["resource"] = Value::Null;
        let reply = || format!("{}\n", json!({"violations":[denial]}));
        assert_eq!(peer.query(&r, reply).unwrap(), format!("{SINGLE}{reason}"));
    }
}

fn adapter_request(adapter: &str, native: &Value) -> Value {
    let mut r = request(std::process::id());
    let mut event = aw_adapter::select(adapter)
        .unwrap()
        .normalize(
            &aw_adapter::NativeContext {
                target: "target".into(),
                instance_id: "instance".into(),
                cwd: "/work".into(),
            },
            "tool.after",
            native,
        )
        .unwrap();
    aw_adapter::projection::add_result_projection(&mut event).unwrap();
    aw_provider::Protocol::new()
        .unwrap()
        .validate_event(&event)
        .unwrap();
    r["event"] = event;
    r
}

#[test]
fn native_refusals_query_only_when_projected_as_errors() {
    let peer = Peer::new();
    let check = |adapter, native: Value, expected_status: &str, original: &str| {
        let r = adapter_request(adapter, &native);
        let projection = &r["event"]["tool"]["result_projection"];
        assert_eq!(projection["status"], expected_status, "{native}");
        assert_eq!(projection["text"], original);
        let replacement = if expected_status == "error" {
            peer.query(&r, || "{\"violations\":[]}\n".into())
        } else {
            peer.invoke(&r, peer.uid)
        };
        // No hit leaves the original result intact. A second query (or
        // any query for a non-error projection) would still be queued.
        assert_eq!(replacement, None);
        assert_eq!(
            peer.listener.accept().unwrap_err().kind(),
            ErrorKind::WouldBlock
        );
    };

    for details in [
        json!({"status":"denied"}),
        json!({"status":"cancelled"}),
        json!({"exitCode":17}),
    ] {
        let native = json!({"hook":"after_tool_call","context":{"sessionId":"session"},
            "event":{"runId":"run","toolCallId":"call","toolName":"exec","params":{},
                "result":{"content":[{"type":"text","text":"original"}],"details":details}}});
        check("openclaw", native, "error", "original");
    }

    // QwenPaw's native before Hook can refuse dispatch and still emit this response.
    let denial = "The native Hook denied permission to run the tool.";
    let native = json!({"event":"tool.after","session_id":"session",
        "tool_call":{"id":"native","name":"tool","input":"{}","state":"allowed"},
        "tool_response":{"id":"native","state":"error","content":[{"type":"text","text":denial}]}});
    check("qwenpaw", native, "error", denial);

    for (status, projected) in [
        ("blocked", "denied"),
        ("cancelled", "interrupted"),
        ("ok", "success"),
    ] {
        let native = json!({"hook_event_name":"transform_tool_result","cwd":"/work",
            "session_id":"session","tool_name":"terminal","tool_input":{},
            "extra":{"tool_call_id":"call","api_request_id":"request","status":status,
                "result":json!({"output":denial}).to_string()}});
        check("hermes", native, projected, denial);
    }
}

#[test]
fn native_command_errors_keep_their_exit_status_and_authorized_text_slots() {
    let peer = Peer::new();
    let response = || format!("{}\n", json!({"violations":[hit()]}));
    let openclaw = json!({
        "hook":"after_tool_call","context":{"sessionId":"session"},
        "event":{"runId":"run","toolCallId":"call","toolName":"exec","params":{"command":"exit 17"},
        "result":{"content":[{"type":"text","text":"original error"}],
        "details":{"status":"failed","exitCode":17,"aggregated":"original error","extra":"original error"}}}
    });
    let r = adapter_request("openclaw", &openclaw);
    let projection = &r["event"]["tool"]["result_projection"];
    assert_eq!(projection["status"], "error");
    assert_eq!(projection["text_paths"].as_array().unwrap().len(), 2);
    let text = peer.query(&r, response).unwrap();
    assert_eq!(text, FALLBACK);
    let reply = aw_adapter::projection::reply("openclaw", &openclaw, &text).unwrap();
    let decoded: Value = serde_json::from_slice(&reply.stdout).unwrap();
    let mut expected = openclaw["event"]["result"].clone();
    expected["content"][0]["text"] = json!(text);
    expected["details"]["aggregated"] = json!(text);
    assert_eq!(decoded["aw_replacement"], expected);

    let mut qoder = json!({"hook_event_name":"PostToolUseFailure","tool_name":"Bash",
        "cwd":"/work","tool_use_id":"call","session_id":"session","is_interrupt":false,
        "tool_input":{"command":"exit 17"},"error":"Exit code 17\noriginal error"});
    let r = adapter_request("qoder-sdk", &qoder);
    assert_eq!(r["event"]["tool"]["call_id"], "call");
    let text = peer.query(&r, response).unwrap();
    let reply = aw_adapter::projection::reply("qoder-sdk", &qoder, &text).unwrap();
    let decoded: Value = serde_json::from_slice(&reply.stdout).unwrap();
    assert_eq!(decoded["reason"], format!("Exit code 17\n{FALLBACK}"));

    qoder["is_interrupt"] = json!(true);
    let unprojected = adapter_request("qoder-sdk", &qoder);
    assert!(unprojected["event"]["tool"]
        .get("result_projection")
        .is_none());
    assert!(peer.invoke(&unprojected, peer.uid).is_none());
    assert_eq!(
        peer.listener.accept().unwrap_err().kind(),
        ErrorKind::WouldBlock
    );
}
