//! A reply the provider cut short must not be reported as a finished answer.
//!
//! Drives the real binary against a scripted OpenAI-compatible provider that
//! ends its stream with `finish_reason` `length` or `content_filter`.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::path::Path;
use std::process::{Output, Stdio};
use std::time::Duration;

use serde_json::{json, Value};
use wait_timeout::ChildExt;

mod common;

const PARTIAL: &str = "Step 1: stop the service. Step 2: do NOT";

/// Answer one provider request and return the CLI output with that request.
fn run(home: &Path, args: &[&str], text: &str, finish: &str) -> (Output, Value) {
    let listener = TcpListener::bind("127.0.0.1:0").expect("local provider");
    let address = listener.local_addr().expect("provider address");
    let mut command = common::cosh_core_command(home);
    std::fs::write(
        home.join(".copilot-shell/config.toml"),
        format!(
            "[ai]\nactive_provider='fixture'\n\
             [ai.providers.fixture]\ntype='openai'\n\
             base_url='http://{address}/v1'\napi_key='fixture'\nmodel='fixture'\n"
        ),
    )
    .expect("provider configuration");
    let event =
        json!({"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish}]});
    let provider = std::thread::spawn(move || {
        let (stream, _) = listener.accept().expect("provider request");
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .expect("read deadline");
        let mut reader = BufReader::new(stream);
        let mut length = 0;
        loop {
            let mut line = String::new();
            reader.read_line(&mut line).expect("request header");
            if line.trim().is_empty() {
                break;
            }
            if let Some((name, value)) = line.split_once(':') {
                if name.eq_ignore_ascii_case("content-length") {
                    length = value.trim().parse().expect("content length");
                }
            }
        }
        let mut body = vec![0; length];
        reader.read_exact(&mut body).expect("request body");
        let reply = format!("data: {event}\n\ndata: [DONE]\n\n");
        write!(
            reader.get_mut(),
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
             Content-Length: {}\r\nConnection: close\r\n\r\n{reply}",
            reply.len()
        )
        .expect("provider response");
        serde_json::from_slice(&body).expect("provider JSON")
    });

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
    let mut child = command
        .arg("--headless")
        .args(args)
        .env("NO_PROXY", "127.0.0.1,localhost")
        .env("no_proxy", "127.0.0.1,localhost")
        .current_dir(home)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("real CLI");
    if child
        .wait_timeout(Duration::from_secs(30))
        .expect("bounded CLI wait")
        .is_none()
    {
        child.kill().expect("stop stalled CLI");
    }
    let output = child.wait_with_output().expect("CLI output");
    (output, provider.join().expect("provider thread"))
}

fn records(output: &Output) -> Vec<Value> {
    String::from_utf8_lossy(&output.stdout)
        .lines()
        .filter_map(|line| serde_json::from_str(line).ok())
        .collect()
}

#[test]
fn public_task_fails_when_the_reply_is_cut_short() {
    for (finish, code) in [
        ("length", "response_truncated"),
        ("content_filter", "response_filtered"),
    ] {
        let home = tempfile::tempdir().expect("temporary home");
        let args = [
            "--execution-profile=public-headless-v1",
            "--output=jsonl",
            "hello",
        ];
        let (output, _) = run(home.path(), &args, PARTIAL, finish);

        assert_eq!(output.status.code(), Some(1), "{output:?}");
        let records = records(&output);
        assert!(
            records
                .iter()
                .any(|record| record["type"] == "assistant_delta" && record["text"] == PARTIAL),
            "{output:?}"
        );
        let result = records.last().expect("result record");
        assert_eq!(result["status"], "failed", "{output:?}");
        assert_eq!(result["error_code"], code, "{output:?}");
    }
}

#[test]
fn public_text_output_shows_the_partial_reply_before_the_error() {
    for (finish, text, stdout, code) in [
        (
            "length",
            PARTIAL,
            format!("{PARTIAL}\n"),
            "response_truncated",
        ),
        (
            "content_filter",
            PARTIAL,
            format!("{PARTIAL}\n"),
            "response_filtered",
        ),
        ("length", "", String::new(), "response_truncated"),
    ] {
        let home = tempfile::tempdir().expect("temporary home");
        let args = [
            "--execution-profile=public-headless-v1",
            "--output=text",
            "hello",
        ];
        let (output, _) = run(home.path(), &args, text, finish);

        assert_eq!(output.status.code(), Some(1), "{output:?}");
        assert_eq!(String::from_utf8_lossy(&output.stdout), stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.starts_with(&format!("cosh: {code}: ")), "{stderr}");
    }
}

#[test]
fn public_task_fails_when_the_limit_leaves_no_text() {
    let home = tempfile::tempdir().expect("temporary home");
    let args = [
        "--execution-profile=public-headless-v1",
        "--output=json",
        "hello",
    ];
    let (output, _) = run(home.path(), &args, "", "length");

    assert_eq!(output.status.code(), Some(1), "{output:?}");
    assert_eq!(records(&output)[0]["error_code"], "response_truncated");
}

#[test]
fn session_reports_the_cut_and_keeps_the_partial_reply() {
    let home = tempfile::tempdir().expect("temporary home");
    let (output, _) = run(home.path(), &["hello"], PARTIAL, "length");

    let records = records(&output);
    let result = records
        .iter()
        .find(|record| record["type"] == "result")
        .expect("result record");
    assert_eq!(result["is_error"], true, "{output:?}");
    assert!(
        result.to_string().contains("output token limit"),
        "{result}"
    );

    let session = result["session_id"].as_str().expect("session id");
    let (resumed, request) = run(
        home.path(),
        &["--resume", session, "continue"],
        "done",
        "stop",
    );
    assert!(resumed.status.success(), "{resumed:?}");
    let messages = request["messages"].as_array().expect("replayed history");
    assert!(
        messages
            .iter()
            .any(|message| message["role"] == "assistant" && message["content"] == PARTIAL),
        "{request}"
    );
}
