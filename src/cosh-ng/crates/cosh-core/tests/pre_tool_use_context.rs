//! PreToolUse `hookSpecificOutput.additional_context` must reach the next
//! provider request, including when a PostToolUse hook rewrites the tool
//! response.
//!
//! Historically the hook's output was parsed but the context was dropped:
//! `PreToolUseResult` carried no field for it and `aggregate_pre_tool_use`
//! never folded it, so the token never appeared in any provider request
//! while the hook itself ran fine (#13182). These tests drive the real
//! headless binary against a scripted OpenAI-compatible provider, capture
//! both requests, and assert what the second request's tool message carries:
//! the hook context alongside the tool's own output, the context preserved
//! after a PostToolUse `updatedToolResponse` replacement, and the context
//! dropped on a PostToolUse deny.

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::Path;
use std::process::{Output, Stdio};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use wait_timeout::ChildExt;

mod common;

const HOOK_TOKEN: &str = "PRE_HOOK_CONTEXT_TOKEN";
const COMPRESSED_OUTPUT: &str = "COMPRESSED_OUTPUT";

#[test]
fn pre_tool_use_context_reaches_the_next_provider_request() {
    let tool_message = run_and_take_tool_message(&pre_context_hook_table("pre-context"));
    assert!(
        tool_message.contains("hi"),
        "original tool output preserved: {tool_message}"
    );
    assert!(
        tool_message.contains(HOOK_TOKEN),
        "PreToolUse additional_context must reach the next provider request: {tool_message}"
    );
}

#[test]
fn pre_tool_use_context_survives_post_tool_use_response_replacement() {
    let hook_tables = format!(
        "{pre}\n\
         [[hooks.PostToolUse]]\n\
         name='post-replace'\nmatcher='shell'\n\
         command='''python3 -c 'import sys,json; json.load(sys.stdin); print(json.dumps({{\"hookSpecificOutput\": {{\"updatedToolResponse\": \"{COMPRESSED_OUTPUT}\"}}}}))' '''\n",
        pre = pre_context_hook_table("pre-context"),
    );
    let tool_message = run_and_take_tool_message(&hook_tables);
    assert!(
        tool_message.starts_with(COMPRESSED_OUTPUT),
        "PostToolUse replacement must lead the tool message: {tool_message}"
    );
    assert!(
        !tool_message.contains("hi"),
        "replaced tool output must not leak: {tool_message}"
    );
    assert!(
        tool_message.contains(HOOK_TOKEN),
        "PreToolUse additional_context must survive a PostToolUse replacement: {tool_message}"
    );
}

#[test]
fn pre_tool_use_context_is_dropped_on_post_tool_use_block() {
    let hook_tables = format!(
        "{pre}\n\
         [[hooks.PostToolUse]]\n\
         name='post-block'\nmatcher='shell'\n\
         command='''python3 -c 'import sys,json; json.load(sys.stdin); print(json.dumps({{\"decision\": \"block\", \"reason\": \"post blocked\"}}))' '''\n",
        pre = pre_context_hook_table("pre-context"),
    );
    let tool_message = run_and_take_tool_message(&hook_tables);
    assert!(
        tool_message.contains("Post-tool hook denied: post blocked"),
        "PostToolUse deny must replace the tool message: {tool_message}"
    );
    assert!(
        !tool_message.contains(HOOK_TOKEN),
        "PreToolUse additional_context must be dropped on a PostToolUse deny: {tool_message}"
    );
}

fn pre_context_hook_table(name: &str) -> String {
    format!(
        "[[hooks.PreToolUse]]\n\
         name='{name}'\nmatcher='shell'\n\
         command='''python3 -c 'import sys,json; json.load(sys.stdin); print(json.dumps({{\"hookSpecificOutput\": {{\"additional_context\": \"{HOOK_TOKEN}\"}}}}))' '''\n"
    )
}

/// Runs the headless CLI with the given `[[hooks.*]]` tables while the
/// scripted model calls `echo hi` once, and returns the tool message of the
/// second provider request.
fn run_and_take_tool_message(hook_tables: &str) -> String {
    let requests = run_with_hooks(hook_tables);
    assert_eq!(requests.len(), 2, "tool call turn plus closing turn");
    let tool_messages: Vec<&str> = requests[1]["messages"]
        .as_array()
        .expect("second provider request history")
        .iter()
        .filter(|message| message["role"] == "tool")
        .map(|message| message["content"].as_str().expect("tool message text"))
        .collect();
    assert_eq!(tool_messages.len(), 1, "one tool result in history");
    tool_messages[0].to_string()
}

fn run_with_hooks(hook_tables: &str) -> Vec<Value> {
    let home = tempfile::tempdir().expect("temporary home");
    let workspace = tempfile::tempdir().expect("temporary workspace");
    let listener = TcpListener::bind("127.0.0.1:0").expect("local provider listener");
    listener
        .set_nonblocking(true)
        .expect("nonblocking provider listener");
    let address = listener.local_addr().expect("provider address");
    // The shared command helper disables telemetry before the CLI starts.
    common::cosh_core_command(home.path());
    std::fs::create_dir_all(home.path().join(".copilot-shell")).unwrap();
    std::fs::write(
        home.path().join(".copilot-shell/config.toml"),
        format!(
            "[ai]\nactive_provider='fixture'\n\
             [ai.providers.fixture]\ntype='openai'\n\
             base_url='http://{address}/v1'\napi_key='fixture'\nmodel='fixture'\n\
             [hooks]\nenabled=true\n\
             {hook_tables}"
        ),
    )
    .expect("provider and hook configuration");

    let requests: std::sync::Arc<std::sync::Mutex<Vec<Value>>> =
        std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let captured = std::sync::Arc::clone(&requests);
    let provider = std::thread::spawn(move || {
        for index in 0..2 {
            let mut stream = accept_request(&listener);
            let request = read_request(&mut stream);
            captured
                .lock()
                .expect("captured provider requests")
                .push(request);
            let response = if index == 0 {
                json!({
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call-1",
                                "type": "function",
                                "function": {
                                    "name": "shell",
                                    "arguments": json!({
                                        "command": "echo hi"
                                    }).to_string()
                                }
                            }]
                        },
                        "finish_reason": null
                    }]
                })
            } else {
                json!({"choices": [{"index": 0, "delta": {"content": "recovered"}, "finish_reason": "stop"}]})
            };
            // One SSE event per response: the tool call or the closing text.
            let body = format!("data: {response}\n\ndata: [DONE]\n\n");
            write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            )
            .expect("provider response");
        }
    });

    let output = run_headless(home.path(), workspace.path());
    provider.join().expect("provider thread exits");
    assert!(output.status.success(), "{output:?}");

    let requests = requests.lock().expect("captured provider requests");
    requests.clone()
}

fn run_headless(home: &Path, workspace: &Path) -> Output {
    let mut command = common::cosh_core_command(home);
    command
        .args([
            "--headless",
            "--tools=default",
            "--allowed-tools=shell",
            "--workspace",
        ])
        .arg(workspace)
        .arg("run")
        .env("NO_PROXY", "127.0.0.1,localhost")
        .env("no_proxy", "127.0.0.1,localhost")
        .current_dir(workspace)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for name in [
        "COSH_MODEL",
        "COSH_AI_PROVIDER",
        "COSH_APPROVAL_MODE",
        "COSH_MAX_TURNS",
        "COSH_AUDIT_POLICY",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "DASHSCOPE_API_KEY",
        "COSH_SYSOM_ENDPOINT",
        "COSH_SYSOM_VPC_PROXY_HOST",
        "ALIBABA_CLOUD_ACCESS_KEY_ID",
        "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "ALIBABA_CLOUD_SECURITY_TOKEN",
    ] {
        command.env_remove(name);
    }
    let mut child = command.spawn().expect("real headless CLI");
    if child
        .wait_timeout(Duration::from_secs(30))
        .expect("bounded CLI wait")
        .is_none()
    {
        child.kill().expect("stop stalled fixture");
        let output = child.wait_with_output().expect("reap stalled fixture");
        panic!("headless CLI exceeded fixture deadline: {output:?}");
    }
    child.wait_with_output().expect("headless CLI output")
}

fn accept_request(listener: &TcpListener) -> TcpStream {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        match listener.accept() {
            Ok((stream, _)) => return stream,
            Err(error)
                if error.kind() == std::io::ErrorKind::WouldBlock && Instant::now() < deadline =>
            {
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(error) => panic!("provider accept: {error}"),
        }
    }
}

fn read_request(stream: &mut TcpStream) -> Value {
    stream
        .set_nonblocking(false)
        .expect("blocking provider connection");
    stream
        .set_read_timeout(Some(Duration::from_secs(3)))
        .expect("HTTP read deadline");
    let mut bytes = Vec::new();
    let mut buffer = [0; 8192];
    loop {
        let count = stream.read(&mut buffer).expect("provider request bytes");
        assert_ne!(count, 0, "provider request ended before its body");
        bytes.extend_from_slice(&buffer[..count]);
        assert!(bytes.len() <= 1024 * 1024, "fixture request size bound");
        if let Some(end) = bytes.windows(4).position(|chunk| chunk == b"\r\n\r\n") {
            let headers = String::from_utf8_lossy(&bytes[..end]);
            let length: usize = headers
                .lines()
                .find_map(|line| {
                    let (name, value) = line.split_once(':')?;
                    name.eq_ignore_ascii_case("content-length")
                        .then(|| value.trim().parse().expect("content length"))
                })
                .expect("provider Content-Length");
            if bytes.len() >= end + 4 + length {
                return serde_json::from_slice(&bytes[end + 4..end + 4 + length])
                    .expect("provider JSON");
            }
        }
    }
}
