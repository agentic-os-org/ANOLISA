//! A DeepSeek tool turn must be replayed with its `reasoning_content`.
//!
//! DeepSeek thinking mode requires every earlier assistant turn to carry its
//! reasoning once the request declares tools, and answers 400 otherwise. This
//! drives the real headless binary against a scripted OpenAI-compatible
//! provider and checks the history of the request that follows a tool call.
//! Other provider types must not receive the extra message field.

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::process::Stdio;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use wait_timeout::ChildExt;

mod common;

const REASONING: &str = "I should read the file first.";

#[test]
fn deepseek_tool_turn_is_replayed_with_its_reasoning() {
    let replayed = replayed_assistant_turn("deepseek");
    assert_eq!(replayed["reasoning_content"], REASONING, "{replayed}");
}

#[test]
fn other_providers_are_not_sent_reasoning_content() {
    let replayed = replayed_assistant_turn("openai");
    assert!(replayed.get("reasoning_content").is_none(), "{replayed}");
}

/// Run one tool turn and return the assistant message of the second request.
fn replayed_assistant_turn(provider_type: &str) -> Value {
    let home = tempfile::tempdir().expect("temporary home");
    let workspace = tempfile::tempdir().expect("temporary workspace");
    std::fs::write(workspace.path().join("note.txt"), "hello\n").expect("fixture file");
    let listener = TcpListener::bind("127.0.0.1:0").expect("local provider listener");
    listener
        .set_nonblocking(true)
        .expect("nonblocking provider listener");
    let address = listener.local_addr().expect("provider address");
    // The shared command helper disables telemetry before the CLI starts.
    let mut command = common::cosh_core_command(home.path());
    std::fs::create_dir_all(home.path().join(".copilot-shell")).unwrap();
    std::fs::write(
        home.path().join(".copilot-shell/config.toml"),
        format!(
            "[ai]\nactive_provider='fixture'\n\
             [ai.providers.fixture]\ntype='{provider_type}'\n\
             base_url='http://{address}/v1'\napi_key='fixture'\nmodel='fixture'\n"
        ),
    )
    .expect("provider configuration");

    let arguments = json!({"file_path": workspace.path().join("note.txt")}).to_string();
    let provider = std::thread::spawn(move || {
        let responses = [
            vec![
                json!({"choices": [{"index": 0, "delta": {"reasoning_content": REASONING}}]}),
                json!({"choices": [{"index": 0, "delta": {"tool_calls": [{
                    "index": 0,
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": arguments}
                }]}, "finish_reason": "tool_calls"}]}),
            ],
            vec![json!({"choices": [{
                "index": 0,
                "delta": {"content": "done"},
                "finish_reason": "stop"
            }]})],
        ];
        let mut requests = Vec::new();
        for events in responses {
            let mut stream = accept_request(&listener);
            requests.push(read_request(&mut stream));
            let mut body: String = events
                .iter()
                .map(|event| format!("data: {event}\n\n"))
                .collect();
            body.push_str("data: [DONE]\n\n");
            write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            )
            .expect("provider response");
        }
        requests
    });

    command
        .args([
            "--headless",
            "--tools=default",
            "--allowed-tools=read_file",
            "--workspace",
        ])
        .arg(workspace.path())
        .arg("run")
        .env("NO_PROXY", "127.0.0.1,localhost")
        .env("no_proxy", "127.0.0.1,localhost")
        .current_dir(workspace.path())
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
    let output = child.wait_with_output().expect("headless CLI output");
    assert!(output.status.success(), "{output:?}");

    let requests = provider.join().expect("provider thread exits");
    requests[1]["messages"]
        .as_array()
        .expect("second provider request history")
        .iter()
        .find(|message| message["role"] == "assistant")
        .cloned()
        .expect("replayed assistant turn")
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
