//! Shared request lifecycle for the simulated and linked RTK tests.

use aw_exec::{CommandSpec, Limits};
use aw_provider::{Request, VERSION};
use serde_json::{json, Value};
use std::{
    sync::atomic::AtomicBool,
    time::{Duration, Instant},
};

pub fn before(adapter: &str, tool: &str, call: &str, input: Value, budget_ms: u64) -> Value {
    json!({
        "api_version": VERSION, "method": "invoke", "request_id": "request",
        "operation": "pre_tool", "config": {"version": 1}, "config_revision": "b".repeat(64),
        "budget_ms": budget_ms, "allowed_effects": ["block"],
        "event": {
            "name": "tool.before", "session_id": "session", "native": {},
            "agent": {"adapter": adapter, "binding_id": "target", "instance_id": "instance"},
            "tool": {
                "name": tool, "native_name": tool, "call_id": call, "input": input, "result": null
            }
        }
    })
}

pub fn after(request: &mut Value, text: &str, origin: &str) {
    request["operation"] = json!("post_tool");
    request["allowed_effects"] = json!(["replace_result"]);
    request["event"]["name"] = json!("tool.after");
    let tool = &mut request["event"]["tool"];
    tool["result"] = json!(text);
    tool["result_projection"] = json!({"text":text, "status":"success", "content_origin":origin});
}

pub fn retry_arguments(reply: &Value) -> Value {
    let effect = &reply["effects"][0];
    assert_eq!(effect["reason_code"], "tokenless_retry", "{reply}");
    serde_json::from_str(
        effect["text"]
            .as_str()
            .unwrap()
            .strip_prefix("[tokenless:rewrite] Retry this tool with arguments: ")
            .unwrap(),
    )
    .unwrap()
}

pub fn execute(command: &CommandSpec, request: &Request) -> aw_exec::Output {
    aw_exec::run(
        command,
        &serde_json::to_vec(request.as_value()).unwrap(),
        Limits {
            input_bytes: 1024 * 1024,
            stdout_bytes: 1024 * 1024,
            stderr_bytes: 65536,
        },
        Instant::now() + Duration::from_secs(10),
        &AtomicBool::new(false),
    )
    .unwrap()
}
