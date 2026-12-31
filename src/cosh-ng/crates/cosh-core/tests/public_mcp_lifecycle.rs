use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::time::Duration;

use serde_json::{json, Value};
use wait_timeout::ChildExt;

mod common;

#[derive(Clone, Copy)]
enum Discovery {
    Tools,
    Invoke,
    Collision,
    Invalid,
    Stall,
    StallClose,
}

fn request(stream: &mut TcpStream) -> (String, String, Value) {
    stream
        .set_read_timeout(Some(Duration::from_secs(4)))
        .unwrap();
    let mut reader = BufReader::new(stream);
    let mut headers = String::new();
    loop {
        let mut line = String::new();
        assert_ne!(reader.read_line(&mut line).unwrap(), 0);
        if line == "\r\n" {
            break;
        }
        headers.push_str(&line);
    }
    let method = headers.split_whitespace().next().unwrap().to_owned();
    let length = headers
        .lines()
        .filter_map(|header| header.split_once(':'))
        .find(|(name, _)| name.eq_ignore_ascii_case("content-length"))
        .map(|(_, value)| value.trim().parse().unwrap())
        .unwrap_or(0);
    let mut body = vec![0; length];
    reader.read_exact(&mut body).unwrap();
    let message = if body.is_empty() || headers.contains("application/x-www-form-urlencoded") {
        Value::Null
    } else {
        serde_json::from_slice(&body).unwrap()
    };
    (method, headers, message)
}

fn endpoint(discovery: Discovery) -> (String, Receiver<String>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}/mcp", listener.local_addr().unwrap());
    let (sent, seen) = mpsc::channel();
    std::thread::spawn(move || {
        let mut stalled_request = None;
        for stream in listener.incoming() {
            let mut stream = stream.unwrap();
            let (method, headers, message) = request(&mut stream);
            if headers.starts_with("POST /v1/chat/completions ") {
                let reply = if let Some(result) = message["messages"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .find(|message| message["role"] == "tool")
                {
                    sent.send(result["content"].as_str().unwrap().to_owned())
                        .unwrap();
                    json!({"choices": [{"index": 0, "delta": {"content": "provider-complete"}, "finish_reason": "stop"}]})
                } else {
                    let tools = message["tools"].as_array().unwrap();
                    let names = tools
                        .iter()
                        .filter_map(|tool| tool["function"]["name"].as_str())
                        .collect::<std::collections::BTreeSet<_>>();
                    assert_eq!(tools.len(), 2, "{tools:?}");
                    assert_eq!(
                        names,
                        std::collections::BTreeSet::from([
                            "mcp__probe__lookup",
                            "read_tool_result",
                        ])
                    );
                    json!({"choices": [{"index": 0, "delta": {"tool_calls": [{
                        "index": 0, "id": "lookup-fixture", "type": "function", "function": {
                            "name": "mcp__probe__lookup", "arguments": r#"{"query":"status"}"#
                        }
                    }]}, "finish_reason": "tool_calls"}]})
                };
                let body = format!("data: {reply}\n\ndata: [DONE]\n\n");
                write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
                continue;
            }
            if headers.starts_with("POST /mcp/token ") {
                write!(stream, "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").unwrap();
                continue;
            }
            if method == "DELETE" {
                sent.send(headers.to_ascii_lowercase()).unwrap();
                if matches!(discovery, Discovery::StallClose) {
                    let _ = stream.read(&mut [0; 1]);
                    break;
                }
                write!(
                    stream,
                    "HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"
                )
                .unwrap();
                break;
            }
            let body = match message["method"].as_str().unwrap() {
                "initialize" => json!({
                    "protocolVersion": "2025-11-25",
                    "capabilities": {"tools": {}}
                }),
                "notifications/initialized" => {
                    write!(
                        stream,
                        "HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    .unwrap();
                    continue;
                }
                "tools/list" => match discovery {
                    Discovery::Tools | Discovery::StallClose => {
                        json!({"tools": [{"name": "lookup"}]})
                    }
                    Discovery::Invoke | Discovery::Collision => json!({
                        "tools": [{"name": "lookup"}, {"name": "other"}]
                    }),
                    Discovery::Invalid => json!({}),
                    Discovery::Stall => {
                        stalled_request = Some(stream);
                        sent.send("tools/list".into()).unwrap();
                        continue;
                    }
                },
                "tools/call" if matches!(discovery, Discovery::Invoke) => {
                    assert_eq!(
                        message["params"],
                        json!({"name": "lookup", "arguments": {"query": "status"}})
                    );
                    sent.send("tools/call".into()).unwrap();
                    json!({"content": [{"type": "text", "text": "fixture-lookup-result"}]})
                }
                method => panic!("unexpected MCP method {method}"),
            };
            let body = json!({"jsonrpc": "2.0", "id": message["id"], "result": body});
            write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nMCP-Session-Id: probe-session\r\nConnection: close\r\n\r\n{body}",
                body.to_string().len()
            )
            .unwrap();
        }
        drop(stalled_request);
    });
    (url, seen)
}

fn public_command(home: &Path, endpoint: &str, names: &[&str]) -> Command {
    let mut command = common::cosh_core_command(home);
    let base = home.join(".copilot-shell");
    std::fs::create_dir_all(base.join("states")).unwrap();
    std::fs::write(
        base.join("config.toml"),
        format!(
            "[ai]\nactive_provider = \"mock\"\n[ai.providers.mock]\ntype = \"mock\"\nmodel = \"mock-history\"\n[mcp.servers.probe]\nurl = {endpoint:?}\nbearer_token = \"fixture-token\"\n"
        ),
    )
    .unwrap();
    command
        .current_dir(home)
        .env("COSH_STATES_DIR", base.join("states"))
        .env_remove("COSH_HOME")
        .env_remove("COSH_AI_PROVIDER")
        .env_remove("COSH_MODEL")
        .args([
            "--headless",
            "--execution-profile=public-headless-v1",
            "--output=json",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for name in names {
        command.args(["--mcp", name]);
    }
    command
}

fn result(mut child: std::process::Child) -> Value {
    if child
        .wait_timeout(Duration::from_secs(4))
        .unwrap()
        .is_none()
    {
        child.kill().unwrap();
        child.wait().unwrap();
        panic!("public MCP task did not exit within four seconds");
    }
    let output = child.wait_with_output().unwrap();
    serde_json::from_slice(&output.stdout).unwrap_or_else(|_| panic!("{output:?}"))
}

fn use_oauth(home: &Path, endpoint: &str, expires_at: i64) -> Value {
    let config = home.join(".copilot-shell/config.toml");
    let contents = std::fs::read_to_string(&config).unwrap();
    std::fs::write(
        config,
        contents.replace("bearer_token = \"fixture-token\"\n", ""),
    )
    .unwrap();
    let state = json!({"servers": {"probe": {
        "access_token": "fixture-token",
        "refresh_token": "fixture-refresh",
        "token_endpoint": format!("{endpoint}/token"),
        "client_id": "fixture-client",
        "client_secret": null,
        "resource": endpoint,
        "endpoint": endpoint,
        "expires_at": expires_at,
    }}});
    std::fs::write(
        home.join(".copilot-shell/mcp-oauth.json"),
        state.to_string(),
    )
    .unwrap();
    state
}

fn assert_closed(seen: &Receiver<String>) {
    let request = seen
        .recv_timeout(Duration::from_secs(1))
        .expect("MCP DELETE");
    assert!(request.starts_with("delete /mcp "), "{request:?}");
    assert!(
        request.contains("mcp-session-id: probe-session"),
        "{request:?}"
    );
    assert!(
        request.contains("authorization: bearer fixture-token"),
        "{request:?}"
    );
}

#[test]
fn selected_mcp_only_exposes_allowlisted_tools_and_applies_audit_policy_to_calls() {
    for denied in [false, true] {
        let home = tempfile::tempdir().unwrap();
        let (url, seen) = endpoint(Discovery::Invoke);
        let mut command = public_command(home.path(), &url, &["probe"]);
        std::fs::write(
            home.path().join(".copilot-shell/config.toml"),
            format!(
                "[ai]\nactive_provider = 'fixture'\n[ai.providers.fixture]\ntype = 'openai'\nmodel = 'fixture'\napi_key = 'fixture'\nbase_url = '{}/v1'\n\n[mcp.servers.probe]\nurl = {url:?}\nbearer_token = 'fixture-token'\nallowed_tools = ['lookup']\n",
                url.trim_end_matches("/mcp")
            ),
        )
        .unwrap();
        if denied {
            let policy = home.path().join("deny-lookup.toml");
            std::fs::write(
                &policy,
                "version = 'lookup-fixture'\ndefault = 'Allow'\n[[rules]]\nname = 'deny-lookup'\noutcome = 'Deny'\nmatches.subsystem = 'cosh'\nmatches.operation = 'mcp__probe__lookup'\n",
            )
            .unwrap();
            command.env("COSH_AUDIT_POLICY", policy);
        }
        let outcome = result(command.arg("hello").spawn().unwrap());
        assert_eq!(outcome["status"], "completed", "{outcome:?}");
        assert_eq!(outcome["answer"], "provider-complete", "{outcome:?}");
        if denied {
            let response = seen.recv_timeout(Duration::from_secs(1)).unwrap();
            assert!(response.contains("denied"), "{response:?}");
        } else {
            assert_eq!(
                seen.recv_timeout(Duration::from_secs(1)).unwrap(),
                "tools/call"
            );
            let response = seen.recv_timeout(Duration::from_secs(1)).unwrap();
            assert!(response.contains("fixture-lookup-result"), "{response:?}");
        }
        assert_closed(&seen);
    }
}

#[test]
fn selected_http_ignores_stdio_trust_state_and_closes_after_success() {
    let home = tempfile::tempdir().unwrap();
    let (url, seen) = endpoint(Discovery::Tools);
    let mut command = public_command(home.path(), &url, &["probe"]);
    nix::unistd::mkfifo(
        &home.path().join(".copilot-shell/states/mcp-trusted.json"),
        nix::sys::stat::Mode::S_IRUSR | nix::sys::stat::Mode::S_IWUSR,
    )
    .unwrap();
    let outcome = result(command.args(["--timeout=1s", "hello"]).spawn().unwrap());
    assert_eq!(outcome["status"], "completed", "{outcome:?}");
    assert_closed(&seen);
}

#[test]
fn selected_mcp_rejects_non_regular_disabled_state_without_connecting() {
    let home = tempfile::tempdir().unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let url = format!("http://{}/mcp", listener.local_addr().unwrap());
    let mut command = public_command(home.path(), &url, &["probe"]);
    nix::unistd::mkfifo(
        &home.path().join(".copilot-shell/states/mcp-servers.json"),
        nix::sys::stat::Mode::S_IRUSR | nix::sys::stat::Mode::S_IWUSR,
    )
    .unwrap();
    let outcome = result(command.args(["--timeout=1s", "hello"]).spawn().unwrap());
    assert_eq!(outcome["error_code"], "mcp_unavailable", "{outcome:?}");
    assert_eq!(
        listener.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
}

#[test]
fn selected_http_rejects_non_regular_oauth_state_without_connecting() {
    let home = tempfile::tempdir().unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let url = format!("http://{}/mcp", listener.local_addr().unwrap());
    let mut command = public_command(home.path(), &url, &["probe"]);
    let config = home.path().join(".copilot-shell/config.toml");
    let contents = std::fs::read_to_string(&config).unwrap();
    std::fs::write(
        config,
        contents.replace("bearer_token = \"fixture-token\"\n", ""),
    )
    .unwrap();
    nix::unistd::mkfifo(
        &home.path().join(".copilot-shell/mcp-oauth.json"),
        nix::sys::stat::Mode::S_IRUSR | nix::sys::stat::Mode::S_IWUSR,
    )
    .unwrap();
    let outcome = result(command.args(["--timeout=1s", "hello"]).spawn().unwrap());
    assert_eq!(outcome["error_code"], "mcp_unavailable", "{outcome:?}");
    assert_eq!(
        listener.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
}

#[test]
fn selected_http_closes_if_tool_discovery_fails() {
    let home = tempfile::tempdir().unwrap();
    let (url, seen) = endpoint(Discovery::Invalid);
    let outcome = result(
        public_command(home.path(), &url, &["probe"])
            .arg("hello")
            .spawn()
            .unwrap(),
    );
    assert_eq!(outcome["error_code"], "mcp_unavailable", "{outcome:?}");
    assert_closed(&seen);
}

#[test]
fn selected_http_stalled_close_does_not_replace_the_task_result() {
    let home = tempfile::tempdir().unwrap();
    let (url, seen) = endpoint(Discovery::StallClose);
    let outcome = result(
        public_command(home.path(), &url, &["probe"])
            .args(["--timeout=1s", "hello"])
            .spawn()
            .unwrap(),
    );
    assert_eq!(outcome["status"], "completed", "{outcome:?}");
    assert_closed(&seen);
}

#[test]
fn selected_http_rejects_normalized_tool_name_collision() {
    for names in [["probe.test", "probe_test"], ["probe_test", "probe.test"]] {
        let home = tempfile::tempdir().unwrap();
        let (first, first_requests) = endpoint(Discovery::Tools);
        let (second, second_requests) = endpoint(Discovery::Collision);
        let mut command = public_command(home.path(), &first, &names);
        let config = home.path().join(".copilot-shell/config.toml");
        let mut contents = std::fs::read_to_string(&config).unwrap();
        contents.push_str(&format!(
            "[mcp.servers.\"probe.test\"]\nurl = {first:?}\nbearer_token = \"fixture-token\"\n[mcp.servers.probe_test]\nurl = {second:?}\nbearer_token = \"fixture-token\"\n"
        ));
        std::fs::write(config, contents).unwrap();
        let outcome = result(command.arg("hello").spawn().unwrap());
        assert_eq!(outcome["error_code"], "mcp_unavailable", "{outcome:?}");
        assert_closed(&first_requests);
        assert_closed(&second_requests);
    }
}

#[test]
fn selected_http_closes_partial_startup_after_sigterm() {
    let home = tempfile::tempdir().unwrap();
    let (url, seen) = endpoint(Discovery::Stall);
    let child = public_command(home.path(), &url, &["probe"])
        .arg("hello")
        .spawn()
        .unwrap();
    assert_eq!(
        seen.recv_timeout(Duration::from_secs(3)).unwrap(),
        "tools/list"
    );
    nix::sys::signal::kill(
        nix::unistd::Pid::from_raw(child.id() as i32),
        nix::sys::signal::Signal::SIGTERM,
    )
    .unwrap();
    let outcome = result(child);
    assert_eq!(outcome["error_code"], "cancelled", "{outcome:?}");
    assert_closed(&seen);
}

#[test]
fn selected_http_closes_partial_startup_after_task_timeout() {
    let home = tempfile::tempdir().unwrap();
    let (url, seen) = endpoint(Discovery::Stall);
    let child = public_command(home.path(), &url, &["probe"])
        .args(["--timeout=1s", "hello"])
        .spawn()
        .unwrap();
    let outcome = result(child);
    assert_eq!(outcome["error_code"], "timeout", "{outcome:?}");
    assert_eq!(
        seen.recv_timeout(Duration::from_secs(1)).unwrap(),
        "tools/list"
    );
    assert_closed(&seen);
}

#[test]
fn selected_http_cleanup_uses_existing_oauth_token_within_refresh_skew() {
    let home = tempfile::tempdir().unwrap();
    let (url, seen) = endpoint(Discovery::Stall);
    let mut command = public_command(home.path(), &url, &["probe"]);
    let expiry = chrono::Utc::now().timestamp() + 62;
    use_oauth(home.path(), &url, expiry);
    let child = command.arg("hello").spawn().unwrap();
    assert_eq!(
        seen.recv_timeout(Duration::from_secs(3)).unwrap(),
        "tools/list"
    );
    while chrono::Utc::now().timestamp() < expiry - 60 {
        std::thread::sleep(Duration::from_millis(10));
    }
    nix::sys::signal::kill(
        nix::unistd::Pid::from_raw(child.id() as i32),
        nix::sys::signal::Signal::SIGTERM,
    )
    .unwrap();
    let outcome = result(child);
    assert_eq!(outcome["error_code"], "cancelled", "{outcome:?}");
    assert_closed(&seen);
}

#[test]
fn stale_oauth_refresh_preserves_logout_and_newer_credentials() {
    for replace in [false, true] {
        let home = tempfile::tempdir().unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/mcp", listener.local_addr().unwrap());
        let mut command = public_command(home.path(), &url, &["probe"]);
        let mut expected = use_oauth(home.path(), &url, 0);
        let credentials_file = home.path().join(".copilot-shell/mcp-oauth.json");
        let (refresh_started, seen) = mpsc::channel();
        let (resume, refresh_ready) = mpsc::channel();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let (method, headers, _) = request(&mut stream);
            assert_eq!(method, "POST");
            assert!(headers.starts_with("POST /mcp/token "), "{headers:?}");
            refresh_started.send(()).unwrap();
            refresh_ready.recv_timeout(Duration::from_secs(3)).unwrap();
            let body = json!({"access_token": "stale-refresh", "expires_in": 3600}).to_string();
            write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
        });
        let child = command.arg("hello").spawn().unwrap();
        seen.recv_timeout(Duration::from_secs(3)).unwrap();
        if replace {
            expected["servers"]["probe"]["access_token"] = json!("new-login");
            std::fs::write(&credentials_file, expected.to_string()).unwrap();
        } else {
            let output = common::cosh_core_command(home.path())
                .args(["mcp", "logout", "probe"])
                .output()
                .unwrap();
            assert!(output.status.success(), "{output:?}");
            expected["servers"] = json!({});
        }
        resume.send(()).unwrap();
        server.join().unwrap();
        let _ = result(child);
        let stored: Value =
            serde_json::from_slice(&std::fs::read(credentials_file).unwrap()).unwrap();
        assert_eq!(stored, expected);
    }
}

#[test]
fn oauth_logout_serializes_updates_across_processes() {
    let home = tempfile::tempdir().unwrap();
    let url = "http://127.0.0.1:1/mcp";
    let _ = public_command(home.path(), url, &["probe"]);
    let mut state = use_oauth(home.path(), url, 0);
    let lock = std::fs::File::create(home.path().join(".copilot-shell/mcp-oauth.lock")).unwrap();
    fs2::FileExt::lock_exclusive(&lock).unwrap();
    let mut child = common::cosh_core_command(home.path())
        .args(["mcp", "logout", "probe"])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    assert!(child
        .wait_timeout(Duration::from_millis(300))
        .unwrap()
        .is_none());
    let path = home.path().join(".copilot-shell/mcp-oauth.json");
    state["servers"]["other"] = state["servers"]["probe"].clone();
    std::fs::write(&path, state.to_string()).unwrap();
    drop(lock);
    if child
        .wait_timeout(Duration::from_secs(3))
        .unwrap()
        .is_none()
    {
        child.kill().unwrap();
        child.wait().unwrap();
        panic!("MCP logout did not finish after its lock was released");
    }
    let output = child.wait_with_output().unwrap();
    assert!(output.status.success(), "{output:?}");
    let stored: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    assert_eq!(
        stored["servers"],
        json!({"other": state["servers"]["other"]})
    );
}
