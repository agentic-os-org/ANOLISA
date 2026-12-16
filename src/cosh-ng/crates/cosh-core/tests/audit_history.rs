use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::process::{Output, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use wait_timeout::ChildExt;

mod common;

const AUDIT_CAPACITY: u64 = 1024 * 1024;

struct FilledSegment {
    file: File,
    original_length: u64,
}

impl Drop for FilledSegment {
    fn drop(&mut self) {
        self.file
            .set_len(self.original_length)
            .expect("restore temporary audit segment");
    }
}

#[test]
fn required_audit_quota_failure_preserves_tool_history_on_resume() {
    let home = tempfile::tempdir().expect("temporary home");
    let workspace = tempfile::tempdir().expect("temporary workspace");
    let audit = home
        .path()
        .canonicalize()
        .expect("canonical temporary home")
        .join("audit");
    fs::DirBuilder::new()
        .mode(0o700)
        .create(&audit)
        .expect("private audit directory");
    let sessions = home.path().join("sessions");
    let listener = TcpListener::bind("127.0.0.1:0").expect("local provider");
    listener
        .set_nonblocking(true)
        .expect("nonblocking provider listener");
    let address = listener.local_addr().expect("provider address");
    // The shared command helper disables telemetry before either process starts.
    common::cosh_core_command(home.path());
    fs::write(
        home.path().join(".copilot-shell/config.toml"),
        format!(
            "[ai]\nactive_provider='fixture'\n\
             [ai.providers.fixture]\ntype='openai'\n\
             base_url='http://{address}/v1'\napi_key='fixture'\nmodel='fixture'\n\
             [audit]\nmode='required'\nmax_disk_bytes={AUDIT_CAPACITY}\n\
             [hooks]\nenabled=false\n\
             [skills]\nenabled=false\n\
             [session]\nauto_persist=true\npersist_dir='{}'\n\
             [session.compaction]\nenabled=false\n",
            sessions.display()
        ),
    )
    .expect("isolated provider, audit, and session configuration");
    let filled = Arc::new(Mutex::new(None));
    let requests = Arc::new(Mutex::new(Vec::new()));
    let worker_fill = Arc::clone(&filled);
    let captured = Arc::clone(&requests);
    let audit_root = audit.clone();
    let provider = std::thread::spawn(move || {
        for index in 0..2 {
            let mut stream = accept_request(&listener);
            let request = read_request(&mut stream);
            captured.lock().expect("captured requests").push(request);
            let response = if index == 0 {
                let path = active_segment(&audit_root);
                let content = fs::read_to_string(&path).expect("admitted audit records");
                assert!(content.lines().any(|line| {
                    serde_json::from_str::<Value>(line).expect("audit record")["event_type"]
                        == "provider.request.started"
                }));
                let file = OpenOptions::new()
                    .write(true)
                    .open(path)
                    .expect("open private audit segment");
                let original_length = file.metadata().expect("segment metadata").len();
                assert!(original_length < AUDIT_CAPACITY);
                file.set_len(AUDIT_CAPACITY).expect("fill audit quota");
                *worker_fill.lock().expect("quota fill") = Some(FilledSegment {
                    file,
                    original_length,
                });
                let calls: Vec<_> = ["first", "second"]
                    .into_iter()
                    .enumerate()
                    .map(|(index, name)| {
                        json!({
                            "index": index, "id": name, "type": "function",
                            "function": {"name": "write_file", "arguments": json!({
                                "path": name, "content": "must not execute"
                            }).to_string()}
                        })
                    })
                    .collect();
                json!({"choices":[{"index":0,"delta":{"tool_calls":calls},"finish_reason":"tool_calls"}]})
            } else {
                json!({"choices":[{"index":0,"delta":{"content":"recovered"},"finish_reason":"stop"}]})
            };
            let body = format!("data: {response}\n\ndata: [DONE]\n\n");
            write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len())
                .expect("provider response");
        }
    });

    let first = run_headless(home.path(), workspace.path(), &audit, &["first turn"]);
    // The writer may rename the segment on shutdown; the retained handle restores its inode.
    drop(filled.lock().expect("quota fill").take());
    let first_records = output_records(&first);
    let failure = first_records
        .iter()
        .find(|record| record["type"] == "result")
        .expect("first terminal result");
    assert_eq!(failure["is_error"], true, "{failure}");
    assert!(failure["errors"]
        .to_string()
        .contains("AUDIT_REQUIRED_UNAVAILABLE"));
    assert!(!workspace.path().join("first").exists());
    assert!(!workspace.path().join("second").exists());
    let session_id = failure["session_id"]
        .as_str()
        .expect("persisted session ID");
    assert!(
        sessions.is_dir(),
        "session storage was not created; stdout={} stderr={}",
        String::from_utf8_lossy(&first.stdout),
        String::from_utf8_lossy(&first.stderr)
    );
    let stored = read_session(&sessions, session_id);

    let resumed = run_headless(
        home.path(),
        workspace.path(),
        &audit,
        &["--resume", session_id, "continue after recovery"],
    );
    provider.join().expect("provider exits");
    let resumed_records = output_records(&resumed);
    let terminal = resumed_records
        .iter()
        .find(|record| record["type"] == "result")
        .expect("resumed terminal result");
    assert_eq!(terminal["is_error"], false, "{terminal}");
    assert_eq!(terminal["session_id"], session_id);
    let captured = requests.lock().expect("captured requests");
    assert_eq!(captured.len(), 2);
    assert_paired_history(&stored["messages"]);
    assert_paired_history(&captured[1]["messages"]);
    assert!(captured[1]["messages"]
        .as_array()
        .expect("resumed provider history")
        .iter()
        .any(
            |message| message["role"] == "user" && message["content"] == "continue after recovery"
        ));
    assert!(!workspace.path().join("first").exists());
    assert!(!workspace.path().join("second").exists());
}

fn run_headless(home: &Path, workspace: &Path, audit: &Path, args: &[&str]) -> Output {
    let mut command = common::cosh_core_command(home);
    command
        .args(["--headless", "--tools=write_file", "--approval-mode=trust"])
        .arg("--workspace")
        .arg(workspace)
        .args(args)
        .env("COSH_AUDIT_DIR", audit)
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
        .wait_timeout(Duration::from_secs(15))
        .expect("bounded CLI wait")
        .is_none()
    {
        child.kill().expect("stop stalled fixture");
        let output = child.wait_with_output().expect("reap stalled fixture");
        panic!("headless CLI exceeded fixture deadline: {output:?}");
    }
    child.wait_with_output().expect("headless CLI output")
}

fn output_records(output: &Output) -> Vec<Value> {
    assert!(output.status.success(), "{output:?}");
    std::str::from_utf8(&output.stdout)
        .expect("UTF-8 JSONL")
        .lines()
        .map(|line| serde_json::from_str(line).expect("headless JSONL record"))
        .collect()
}

fn assert_paired_history(messages: &Value) {
    let messages = messages.as_array().expect("conversation messages");
    assert_eq!(
        messages
            .iter()
            .filter(|message| message["role"] == "tool")
            .count(),
        2,
        "each call must have exactly one tool result: {messages:?}"
    );
    let assistant = messages
        .iter()
        .position(|message| message["role"] == "assistant" && message["tool_calls"].is_array())
        .expect("assistant tool batch persisted");
    let calls = messages[assistant]["tool_calls"]
        .as_array()
        .expect("tool calls");
    assert_eq!(calls.len(), 2);
    for (offset, call) in calls.iter().enumerate() {
        let result = messages
            .get(assistant + offset + 1)
            .expect("paired tool result");
        assert_eq!(result["role"], "tool", "{messages:?}");
        assert_eq!(result["tool_call_id"], call["id"]);
        assert!(result["content"]
            .as_str()
            .is_some_and(|text| !text.is_empty()));
    }
}

fn active_segment(audit: &Path) -> PathBuf {
    for date in fs::read_dir(audit.join("v1/segments")).expect("audit dates") {
        for file in fs::read_dir(date.expect("audit date").path()).expect("audit segments") {
            let path = file.expect("audit segment").path();
            if path.to_string_lossy().ends_with(".jsonl.active") {
                return path;
            }
        }
    }
    panic!("provider admission did not create an active audit segment");
}

fn read_session(sessions: &Path, id: &str) -> Value {
    for scope in fs::read_dir(sessions).expect("session scopes") {
        let path = scope
            .expect("session scope")
            .path()
            .join(format!("{id}.json"));
        if path.is_file() {
            return serde_json::from_slice(&fs::read(path).expect("persisted session"))
                .expect("session envelope");
        }
    }
    panic!("headless CLI did not persist its session");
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
