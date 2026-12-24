#![allow(dead_code)]

#[path = "protocol.rs"]
mod protocol;
use aw_provider::Protocol;
use serde_json::{json, Value};
use std::path::PathBuf;

pub fn bind_req(val: Value) -> Value {
    Protocol::new()
        .unwrap()
        .bind_invocation(val)
        .unwrap()
        .as_value()
        .clone()
}

fn scan(id: &str, operation: &str, budget: u64, mut config: Value, event: Value) -> Value {
    config["version"] = json!(1);
    config["mode"] = json!("block");
    let mut request = protocol::invocation(id, operation, config, event);
    request["budget_ms"] = json!(budget);
    if operation == "scan_tool_output" {
        request["allowed_effects"] = json!(["observe", "replace_result"]);
    }
    bind_req(request)
}

pub fn scan_code_request(code: &str, budget_ms: u64) -> Value {
    scan(
        "req-code-1",
        "scan_code",
        budget_ms,
        json!({"tools":{"Bash":{"language":"bash","input_pointer":"/command"}}}),
        json!({
            "name": "tool.before",
            "agent": {"adapter": "qoder", "binding_id": "qoder", "instance_id": "inst-1"},
            "session_id": "aw-sess",
            "tool": {"name": "Bash", "native_name": "Bash", "call_id": "aw-call", "input": {"command": code}, "result": null},
            "native": {"trace_id": "trace-abc-123", "session_id": "sess-1",
                "run_id": "run-1", "tool_use_id": "native-tool-9"}
        }),
    )
}

fn submission(text: &str, suffix: &str) -> Value {
    json!({
        "name": "input.submit",
        "agent": {"adapter":"qoder-sdk", "binding_id":"sdk", "instance_id":"inst-1"},
        "session_id":format!("sess-{suffix}"), "turn_id":format!("turn-{suffix}"),
        "input":{"text":text}, "native":{}
    })
}

pub fn scan_prompt_request(text: &str, budget_ms: u64) -> Value {
    scan(
        "req-prompt-1",
        "scan_prompt",
        budget_ms,
        json!({"prompt":{"mode":"block","scan_mode":"fast"}}),
        submission(text, "p1"),
    )
}

pub fn scan_user_pii_request(text: &str, budget_ms: u64) -> Value {
    scan(
        "req-pii-1",
        "scan_user_input",
        budget_ms,
        json!({"pii":{"input_mode":"block","output_mode":"observe"}}),
        submission(text, "u1"),
    )
}

fn tool_pii(
    id: &str,
    operation: &str,
    text: &str,
    budget: u64,
    event: &str,
    suffix: &str,
) -> Value {
    let (adapter, binding) = if event == "security.violation" {
        ("deepseek-harness", "dsh")
    } else {
        ("qoder", "qoder")
    };
    let mut tool = json!({
        "name":"Bash", "native_name":"Bash", "call_id":format!("call-{suffix}"),
        "input":{"command":text}, "result":null
    });
    if event != "tool.before" {
        tool["input"]["command"] = json!("echo out");
        tool["result"] = json!({"content":[{"type":"text","text":text}],"state":"error"});
        tool["result_projection"] =
            json!({"text":text,"status":"error","content_origin":"file_content"});
    }
    scan(
        id,
        operation,
        budget,
        json!({"pii":{"input_mode":"block","output_mode":"replace_result"}}),
        json!({"name":event, "agent":{"adapter":adapter,"binding_id":binding,"instance_id":"inst-1"},
            "session_id":format!("sess-{suffix}"),"tool":tool,"native":{}}),
    )
}

pub fn scan_tool_input_pii_request(text: &str, budget_ms: u64) -> Value {
    tool_pii(
        "req-tool-pii-in",
        "scan_tool_input",
        text,
        budget_ms,
        "tool.before",
        "ti1",
    )
}

pub fn scan_tool_output_pii_request(text: &str, budget_ms: u64) -> Value {
    tool_pii(
        "req-tool-pii-out",
        "scan_tool_output",
        text,
        budget_ms,
        "tool.after",
        "to1",
    )
}

pub fn check_final_tool_output_pii_request(text: &str, budget_ms: u64) -> Value {
    tool_pii(
        "req-final-pii-out",
        "check_final_tool_output",
        text,
        budget_ms,
        "security.violation",
        "final1",
    )
}

pub fn temp_dir(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("aw-dc-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}
