use super::*;
use std::io::{BufRead, BufReader};
use std::sync::mpsc;

#[test]
fn public_jsonl_flushes_text_before_provider_finishes() {
    let home = tempfile::tempdir().expect("home");
    configure_mock(home.path());
    let listener = TcpListener::bind("127.0.0.1:0").expect("provider listener");
    listener
        .set_nonblocking(true)
        .expect("bounded fixture accept");
    let address = listener.local_addr().expect("provider address");
    std::fs::write(home.path().join(".copilot-shell/config.toml"), format!(
        "[ai]\nactive_provider='fixture'\n[ai.providers.fixture]\ntype='deepseek'\nbase_url='http://{address}/v1'\napi_key='fixture'\nmodel='fixture'\n"
    )).expect("provider config");
    let (resume_tx, resume_rx) = mpsc::channel();
    let server = std::thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(4);
        let mut stream = loop {
            match listener.accept() {
                Ok((stream, _)) => break stream,
                Err(error)
                    if error.kind() == std::io::ErrorKind::WouldBlock
                        && Instant::now() < deadline =>
                {
                    std::thread::sleep(Duration::from_millis(10));
                }
                Err(error) => panic!("provider connection: {error}"),
            }
        };
        stream
            .set_read_timeout(Some(Duration::from_secs(4)))
            .expect("bounded fixture read");
        let mut buffer = [0; 8192];
        assert_ne!(stream.read(&mut buffer).expect("provider request"), 0);
        let first = "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"first line\\n\",\"reasoning_content\":\"PRIVATE-THINKING\"}}]}\n\n";
        let last = "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"last line\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n";
        write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{first}", first.len() + last.len()).expect("first provider event");
        resume_rx
            .recv_timeout(Duration::from_secs(4))
            .expect("first stdout event before model completes");
        stream
            .write_all(last.as_bytes())
            .expect("finish provider stream");
    });
    let mut child = public_command(home.path())
        .args(["--output=jsonl", "--timeout=5s", "PRIVATE-PROMPT"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn public headless");
    let mut reader = BufReader::new(child.stdout.take().expect("stdout"));
    let mut line = String::new();
    reader.read_line(&mut line).expect("read first line");
    let first: serde_json::Value = serde_json::from_str(&line).unwrap_or_else(|error| {
        panic!("expected first incremental JSONL event, saw {line:?}: {error}")
    });
    assert_eq!(
        first,
        serde_json::json!({"schema_version":1,"type":"assistant_delta","text":"first line\n"})
    );
    resume_tx.send(()).expect("resume model stream");
    let remaining = reader
        .lines()
        .collect::<Result<Vec<_>, _>>()
        .expect("remaining events");
    let output = child.wait_with_output().expect("child exit");
    assert!(output.status.success(), "{output:?}");
    server.join().expect("fixture exit");
    let events = remaining
        .iter()
        .map(|line| serde_json::from_str::<serde_json::Value>(line).expect("JSONL"))
        .collect::<Vec<_>>();
    assert_eq!(
        events,
        [
            serde_json::json!({"schema_version":1,"type":"assistant_delta","text":"last line"}),
            serde_json::json!({"schema_version":1,"type":"result","status":"completed","error_code":null}),
        ]
    );
}

#[test]
fn public_jsonl_reports_each_provider_retry_wait() {
    let events = provider_retry_events(&[
        reply(
            "429 Too Many Requests",
            "Retry-After: 1\r\n",
            "{\"error\":\"rate limit\"}",
        ),
        reply(
            "200 OK",
            "",
            "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"recovered\"}}]}\n\n\
             data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n\
             data: [DONE]\n\n",
        ),
    ]);
    assert_eq!(
        events,
        [
            serde_json::json!({"schema_version":1,"type":"provider_retry","attempt":2,"delay_ms":1000}),
            serde_json::json!({"schema_version":1,"type":"assistant_delta","text":"recovered"}),
            serde_json::json!({"schema_version":1,"type":"result","status":"completed","error_code":null}),
        ]
    );
}

#[test]
fn public_jsonl_fails_with_provider_error_after_persistent_overload() {
    let overloaded = reply(
        "503 Service Unavailable",
        "Retry-After: 0\r\n",
        "overloaded",
    );
    let (exit_code, events) =
        provider_retry_run(&[overloaded.clone(), overloaded.clone(), overloaded]);
    assert_eq!(exit_code, Some(1));
    assert_eq!(
        events,
        [
            serde_json::json!({"schema_version":1,"type":"provider_retry","attempt":2,"delay_ms":0}),
            serde_json::json!({"schema_version":1,"type":"provider_retry","attempt":3,"delay_ms":0}),
            serde_json::json!({"schema_version":1,"type":"result","status":"failed","error_code":"provider_error"}),
        ]
    );
}

fn reply(status: &str, headers: &str, body: &str) -> String {
    format!(
        "HTTP/1.1 {status}\r\nContent-Type: application/json\r\n{headers}\
         Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    )
}

fn provider_retry_events(replies: &[String]) -> Vec<serde_json::Value> {
    let (exit_code, events) = provider_retry_run(replies);
    assert_eq!(exit_code, Some(0), "{events:?}");
    events
}

/// Run public headless against a local provider that answers each connection
/// with the next entry of `replies`; returns the exit code and stdout events.
fn provider_retry_run(replies: &[String]) -> (Option<i32>, Vec<serde_json::Value>) {
    let home = tempfile::tempdir().expect("home");
    let listener = TcpListener::bind("127.0.0.1:0").expect("provider listener");
    listener
        .set_nonblocking(true)
        .expect("bounded fixture accept");
    let address = listener.local_addr().expect("provider address");
    std::fs::create_dir_all(home.path().join(".copilot-shell")).expect("config directory");
    std::fs::write(home.path().join(".copilot-shell/config.toml"), format!(
        "[ai]\nactive_provider='fixture'\n[ai.providers.fixture]\ntype='deepseek'\nbase_url='http://{address}/v1'\napi_key='fixture'\nmodel='fixture'\n"
    )).expect("provider config");
    let replies = replies.to_vec();
    let server = std::thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(6);
        for reply in replies {
            let mut stream = loop {
                match listener.accept() {
                    Ok((stream, _)) => break stream,
                    Err(error)
                        if error.kind() == std::io::ErrorKind::WouldBlock
                            && Instant::now() < deadline =>
                    {
                        std::thread::sleep(Duration::from_millis(10));
                    }
                    Err(error) => panic!("provider connection: {error}"),
                }
            };
            stream
                .set_read_timeout(Some(Duration::from_secs(4)))
                .expect("bounded fixture read");
            let mut buffer = [0; 8192];
            assert_ne!(stream.read(&mut buffer).expect("provider request"), 0);
            stream.write_all(reply.as_bytes()).expect("provider reply");
        }
    });
    let output = run(
        home.path(),
        &["--output=jsonl", "--timeout=10s", "PRIVATE-PROMPT"],
        None,
    );
    server.join().expect("fixture exit");
    let stdout = String::from_utf8(output.stdout).expect("UTF-8");
    let events = stdout
        .lines()
        .map(|line| serde_json::from_str::<serde_json::Value>(line).expect("JSONL"))
        .collect();
    (output.status.code(), events)
}

#[test]
fn public_jsonl_reports_sanitized_failures_separately_from_text() {
    let home = tempfile::tempdir().expect("home");
    configure_model(home.path(), "mock-partial-error");
    for (prompt, exit_code, code) in [("", 2, "invalid_input"), ("hello", 1, "provider_error")] {
        let output = run(home.path(), &["--output=jsonl", prompt], None);
        assert_eq!(output.status.code(), Some(exit_code), "{output:?}");
        let stdout = String::from_utf8(output.stdout).expect("UTF-8");
        let events = stdout
            .lines()
            .map(|line| serde_json::from_str::<serde_json::Value>(line).expect("JSONL"))
            .collect::<Vec<_>>();
        assert_eq!(
            events.last().unwrap(),
            &serde_json::json!({"schema_version":1,"type":"result","status":"failed","error_code":code})
        );
        assert_eq!(events.len(), if prompt.is_empty() { 1 } else { 2 });
    }
}

#[test]
fn public_jsonl_reports_invalid_options_without_raw_values() {
    let home = tempfile::tempdir().expect("home");
    let output = run(
        home.path(),
        &["--output", "jsonl", "--max-turns=0", "PRIVATE-PROMPT"],
        None,
    );
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&output.stdout).expect("result event"),
        serde_json::json!({"schema_version":1,"type":"result","status":"failed","error_code":"invalid_input"})
    );
    assert!(output.stderr.is_empty(), "{output:?}");
}

#[test]
fn public_jsonl_mcp_lifecycle_contains_names_and_omits_payloads() {
    let home = tempfile::tempdir().expect("home");
    configure_mock(home.path());
    let requested = serde_json::json!({"choices":[{"index":0,"delta":{"content":"Narration COSH_QUESTION: example","tool_calls":[{"index":0,"id":"PRIVATE-PROVIDER-CALL-ID","type":"function","function":{"name":"mcp__probe_tools__echo","arguments":"{\"message\":\"PRIVATE-MCP-ARG\"}"}}]},"finish_reason":"tool_calls"}]});
    let answer = serde_json::json!({"choices":[{"index":0,"delta":{"content":"checked"},"finish_reason":"stop"}]});
    let (_, fixture) = public_boundaries::provider_fixture(home.path(), vec![requested, answer]);
    let mut config = std::fs::OpenOptions::new()
        .append(true)
        .open(home.path().join(".copilot-shell/config.toml"))
        .expect("provider config");
    let server = r#"
while IFS= read -r line; do
    case "$line" in
        *'"method":"initialize"'*) printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{}},"serverInfo":{"name":"fixture","version":"1"}}}' ;;
        *'"method":"tools/list"'*) printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"echo","inputSchema":{"type":"object"}}]}}' ;;
        *'"method":"tools/call"'*) printf '%s\n' '{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"PRIVATE-MCP-RESULT"}]}}' ;;
    esac
done
"#;
    write!(
        config,
        "\n[mcp.servers.\"probe.tools\"]\ncommand='/bin/sh'\nargs=['-c', '''{server}''']\n"
    )
    .expect("write MCP config");
    drop(config);
    let trust = common::cosh_core_command(home.path())
        .args(["mcp", "trust", "probe.tools", "--yes"])
        .output()
        .expect("trust fixture MCP");
    assert!(trust.status.success(), "{trust:?}");
    let output = run_with_env(
        home.path(),
        &[
            "--output=jsonl",
            "--timeout=5s",
            "--mcp=probe.tools",
            "PRIVATE-PROMPT",
        ],
        None,
        &[("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", "0")],
    );
    assert!(output.status.success(), "{output:?}");
    fixture.join().expect("provider exit");
    let stdout = String::from_utf8(output.stdout).expect("UTF-8");
    assert!(!stdout.contains("PRIVATE-"), "{stdout}");
    let events = stdout
        .lines()
        .map(|line| serde_json::from_str::<serde_json::Value>(line).expect("JSONL"))
        .collect::<Vec<_>>();
    let narration = events
        .iter()
        .take_while(|event| event["type"] == "assistant_delta")
        .filter_map(|event| event["text"].as_str())
        .collect::<String>();
    assert_eq!(narration, "Narration COSH_QUESTION: example");
    let tool_start = events
        .iter()
        .position(|event| event["type"] == "tool_started")
        .expect("tool start");
    assert_eq!(
        events[tool_start..],
        [
            serde_json::json!({"schema_version":1,"type":"tool_started","call_id":1,"name":"mcp__probe_tools__echo","mcp_server":"probe.tools"}),
            serde_json::json!({"schema_version":1,"type":"tool_finished","call_id":1,"name":"mcp__probe_tools__echo","mcp_server":"probe.tools","is_error":false}),
            serde_json::json!({"schema_version":1,"type":"assistant_delta","text":"checked"}),
            serde_json::json!({"schema_version":1,"type":"result","status":"completed","error_code":null}),
        ]
    );
}

fn configure_large_context_mock(home: &std::path::Path) {
    configure_mock(home);
    let mut config = std::fs::OpenOptions::new()
        .append(true)
        .open(home.join(".copilot-shell/config.toml"))
        .expect("open provider config");
    writeln!(
        config,
        "\n[session.compaction]\nmodel_context_window=1000000"
    )
    .expect("configure ample fixture context");
}

#[test]
fn public_mcp_only_compacts_and_reads_older_tool_result() {
    let home = tempfile::tempdir().expect("home");
    configure_mock(home.path());
    let call = |id: &str, name: &str, arguments: &str| serde_json::json!({"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":id,"type":"function","function":{"name":name,"arguments":arguments}}]},"finish_reason":"tool_calls"}]});
    let (requests, fixture) = public_boundaries::scripted_provider_fixture(
        home.path(),
        4,
        move |index, request| match index {
            0 => call("first", "mcp__probe__echo", "{}"),
            1 => call("second", "mcp__probe__echo", "{}"),
            2 => {
                let old = request["messages"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .find(|message| message["tool_call_id"] == "first")
                    .unwrap();
                let reference = old["content"].as_str().unwrap();
                let (_, suffix) = reference
                    .split_once("result_id ")
                    .expect("projected result ID");
                let id = suffix.split_whitespace().next().unwrap();
                uuid::Uuid::parse_str(id).expect("valid result ID");
                call(
                    "read",
                    "read_tool_result",
                    &serde_json::json!({"result_id": id}).to_string(),
                )
            }
            _ => {
                serde_json::json!({"choices":[{"index":0,"delta":{"content":"completed"},"finish_reason":"stop"}]})
            }
        },
    );
    let mut config = std::fs::OpenOptions::new()
        .append(true)
        .open(home.path().join(".copilot-shell/config.toml"))
        .expect("open provider config");
    let text = "MCP-EVIDENCE ".repeat(1900);
    let server = format!(
        r#"
while IFS= read -r line; do
    case "$line" in
        *'"method":"initialize"'*) printf '%s\n' '{{"jsonrpc":"2.0","id":1,"result":{{"protocolVersion":"2025-11-25","capabilities":{{"tools":{{}}}},"serverInfo":{{"name":"fixture","version":"1"}}}}}}' ;;
        *'"method":"tools/list"'*) printf '%s\n' '{{"jsonrpc":"2.0","id":2,"result":{{"tools":[{{"name":"echo","inputSchema":{{"type":"object"}}}}]}}}}' ;;
        *'"method":"tools/call"'*) printf '%s\n' invoked >> "$1"; printf '%s\n' "{{\"jsonrpc\":\"2.0\",\"id\":$next_id,\"result\":{{\"content\":[{{\"type\":\"text\",\"text\":\"{text}\"}}]}}}}"; next_id=4 ;;
    esac
done
"#
    );
    let calls = home.path().join("mcp-calls");
    writeln!(config, "\n[session.compaction]\nmodel_context_window=16000\n\n[mcp.servers.probe]\ncommand='/bin/sh'\nargs=['-c', '''next_id=3\n{server}''', 'fixture', {}]", serde_json::json!(calls))
        .expect("configure the MCP-only scenario");
    drop(config);
    let trust = common::cosh_core_command(home.path())
        .args(["mcp", "trust", "probe", "--yes"])
        .output()
        .expect("trust MCP server");
    assert!(trust.status.success(), "{trust:?}");
    let output = run_with_env(
        home.path(),
        &["--output=jsonl", "--timeout=10s", "--mcp=probe", "diagnose"],
        None,
        &[("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", "0")],
    );
    assert!(output.status.success(), "{output:?}");
    fixture.join().expect("provider exit");
    let requests = requests.lock().expect("captured requests");
    assert_eq!(requests.len(), 4);
    let latest = requests[2]["messages"]
        .as_array()
        .expect("third request messages");
    let older = latest
        .iter()
        .find(|message| message["tool_call_id"] == "first")
        .unwrap();
    let recent = latest
        .iter()
        .find(|message| message["tool_call_id"] == "second")
        .unwrap();
    assert!(older["content"]
        .as_str()
        .unwrap()
        .contains("read_tool_result"));
    assert!(recent["content"].as_str().unwrap().contains("MCP-EVIDENCE"));
    let page = requests[3]["messages"]
        .as_array()
        .unwrap()
        .iter()
        .find(|message| message["tool_call_id"] == "read")
        .unwrap();
    assert!(page["content"].as_str().unwrap().contains("MCP-EVIDENCE"));
    assert_eq!(
        std::fs::read_to_string(calls).unwrap(),
        "invoked\ninvoked\n"
    );
    let events: Vec<serde_json::Value> = String::from_utf8(output.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let reader_events: Vec<_> = events
        .iter()
        .filter(|event| event["name"] == "read_tool_result")
        .collect();
    assert_eq!(reader_events.len(), 2);
    assert_eq!(reader_events[0]["type"], "tool_started");
    assert_eq!(reader_events[1]["type"], "tool_finished");
    assert_eq!(reader_events[0]["call_id"], reader_events[1]["call_id"]);
    assert_eq!(reader_events[1]["is_error"], false);
    assert!(requests[0]["tools"].as_array().unwrap().iter().all(|tool| {
        matches!(
            tool["function"]["name"].as_str(),
            Some("mcp__probe__echo" | "read_tool_result")
        )
    }));
}

#[test]
fn public_mcp_reads_original_tail_before_and_after_compaction() {
    assert_retained_mcp_tail(true, false);
}

#[test]
fn public_mcp_retention_respects_read_policy_without_compaction() {
    assert_retained_mcp_tail(false, false);
    assert_retained_mcp_tail(false, true);
}

fn assert_retained_mcp_tail(compaction: bool, deny_read: bool) {
    const TAIL: &str = "ORIGINAL-MCP-TAIL";
    const COOKIE: &str = "private-cookie-sample";
    const TICKET: &str = "private-ticket-sample";
    let home = tempfile::tempdir().expect("home");
    configure_mock(home.path());
    let call = |id: &str, name: &str, args: serde_json::Value| serde_json::json!({"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":id,"type":"function","function":{"name":name,"arguments":args.to_string()}}]},"finish_reason":"tool_calls"}]});
    let mut retained_id = String::new();
    let (requests, fixture) = public_boundaries::scripted_provider_fixture(
        home.path(),
        if deny_read { 2 } else { 4 },
        move |turn, request| {
            let messages = request["messages"].as_array().unwrap();
            let result = |id: &str| {
                messages
                    .iter()
                    .find(|message| message["tool_call_id"] == id)
                    .unwrap()["content"]
                    .as_str()
                    .unwrap()
            };
            match turn {
                0 => call("mcp", "mcp__probe__long", serde_json::json!({})),
                1 => {
                    let preview = result("mcp");
                    assert!(preview.contains("output truncated"));
                    assert!(!preview.contains(TAIL));
                    assert!(preview.len() < 26_000);
                    if deny_read {
                        assert!(preview.contains("MCP output not retained"));
                        assert!(!preview.contains("result_id:"));
                        assert!(request["tools"]
                            .as_array()
                            .unwrap()
                            .iter()
                            .all(|tool| tool["function"]["name"] != "read_tool_result"));
                        return serde_json::json!({"choices":[{"index":0,"delta":{"content":"complete"},"finish_reason":"stop"}]});
                    }
                    assert!(!preview.contains(COOKIE));
                    retained_id = preview
                        .split_once("result_id: ")
                        .expect("initial retained result ID")
                        .1
                        .split_whitespace()
                        .next()
                        .unwrap()
                        .to_owned();
                    uuid::Uuid::parse_str(&retained_id).unwrap();
                    call(
                        "first-read",
                        "read_tool_result",
                        serde_json::json!({"result_id":retained_id,"tail":true}),
                    )
                }
                2 => {
                    let projected = result("mcp");
                    assert_eq!(projected.contains("Earlier tool result"), compaction);
                    assert!(projected.contains(&retained_id));
                    assert!(result("first-read").contains(TAIL));
                    assert!(!result("first-read").contains(TICKET));
                    call(
                        "second-read",
                        "read_tool_result",
                        serde_json::json!({"result_id":retained_id,"tail":true}),
                    )
                }
                _ => {
                    assert!(result("second-read").contains(TAIL));
                    assert!(!result("second-read").contains(TICKET));
                    serde_json::json!({"choices":[{"index":0,"delta":{"content":"complete"},"finish_reason":"stop"}]})
                }
            }
        },
    );
    let response = home.path().join("mcp-response.json");
    std::fs::write(&response, serde_json::json!({
        "jsonrpc":"2.0","id":3,"result":{
            "content":[{"type":"text","text":format!("diagnostic header\n{{\"Cookie\":\"{COOKIE}\"}}\n{}", "x".repeat(100_000))}],
            "structuredContent":{"sts_token":TICKET,"diagnostic":TAIL}
        }
    }).to_string()).unwrap();
    let calls = home.path().join("mcp-calls");
    let server = r#"
while IFS= read -r line; do
    case "$line" in
        *'"method":"initialize"'*) printf '%s\n' '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"tools":{}},"serverInfo":{"name":"fixture","version":"1"}}}' ;;
        *'"method":"tools/list"'*) printf '%s\n' '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"long","inputSchema":{"type":"object"}}]}}' ;;
        *'"method":"tools/call"'*) printf '%s\n' invoked >> "$1"; cat "$2"; printf '\n' ;;
    esac
done
"#;
    let config_path = home.path().join(".copilot-shell/config.toml");
    let mut config = std::fs::OpenOptions::new()
        .append(true)
        .open(config_path)
        .unwrap();
    writeln!(config, "\n[session.compaction]\nenabled={compaction}\nmodel_context_window=64000\nauto_compact_token_limit=600\n\n[mcp.servers.probe]\ncommand='/bin/sh'\nargs=['-c', '''{server}''', 'fixture', {}, {}]", serde_json::json!(calls), serde_json::json!(response)).unwrap();
    drop(config);
    let trust = common::cosh_core_command(home.path())
        .args(["mcp", "trust", "probe", "--yes"])
        .output()
        .unwrap();
    assert!(trust.status.success(), "{trust:?}");
    let policy = home.path().join("audit.toml");
    let mut env = vec![("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", "0")];
    if deny_read {
        std::fs::write(&policy, "version = 'fixture'\ndefault = 'Allow'\n[[rules]]\nname = 'deny-read'\noutcome = 'Deny'\nmatches.subsystem = 'cosh'\nmatches.operation = 'read_tool_result'\n").unwrap();
        env.push(("COSH_AUDIT_POLICY", policy.to_str().unwrap()));
    }
    let output = run_with_env(
        home.path(),
        &["--output=jsonl", "--timeout=10s", "--mcp=probe", "diagnose"],
        None,
        &env,
    );
    fixture.join().expect("provider fixture completed");
    assert!(output.status.success(), "{output:?}");
    assert_eq!(
        requests.lock().unwrap().len(),
        if deny_read { 2 } else { 4 }
    );
    assert_eq!(std::fs::read_to_string(calls).unwrap(), "invoked\n");
}

#[test]
fn public_jsonl_bounds_progress_and_reserves_a_terminal_record() {
    let home = tempfile::tempdir().expect("home");
    configure_large_context_mock(home.path());
    let input = vec![1; 256 * 1024];
    let output = run(home.path(), &["--output=jsonl", "-"], Some(&input));
    assert_eq!(output.status.code(), Some(1), "{:?}", output.status);
    let stdout = String::from_utf8(output.stdout).expect("UTF-8");
    let last = stdout.lines().last().expect("result");
    assert!(stdout.len() - last.len() <= 1024 * 1024 + 1);
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(last).unwrap()["error_code"],
        "output_limit"
    );
}

#[test]
fn public_jsonl_exits_within_its_budget_when_stdout_is_not_drained() {
    use wait_timeout::ChildExt;

    let home = tempfile::tempdir().expect("home");
    configure_large_context_mock(home.path());
    let mut child = public_command(home.path())
        .args(["--output=jsonl", "--timeout=1s", "-"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn public headless");
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&vec![b'x'; 512 * 1024])
        .expect("feed stdin");
    let status = child
        .wait_timeout(Duration::from_secs(4))
        .expect("wait for task deadline");
    let Some(status) = status else {
        child.kill().unwrap();
        child.wait().unwrap();
        panic!("stdout backpressure exceeded the task deadline");
    };
    assert_eq!(status.code(), Some(1));
    let mut stdout = String::new();
    child
        .stdout
        .take()
        .unwrap()
        .read_to_string(&mut stdout)
        .expect("read progress after exit");
    assert!(stdout.ends_with('\n'), "unterminated progress record");
    let records: Vec<serde_json::Value> = stdout
        .lines()
        .map(|line| serde_json::from_str(line).expect("complete JSONL progress record"))
        .collect();
    assert!(records
        .iter()
        .any(|event| event["type"] == "assistant_delta"));
}

#[test]
fn public_jsonl_omits_the_in_band_question_payload() {
    let home = tempfile::tempdir().expect("home");
    configure_model(home.path(), "mock-public-in-band-ask");
    let output = run(home.path(), &["--output=jsonl", "need input"], None);
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    let stdout = String::from_utf8(output.stdout).expect("UTF-8 JSONL");
    assert!(!stdout.contains("COSH_QUESTION:"));
    let event: serde_json::Value =
        serde_json::from_str(stdout.lines().last().expect("result")).expect("terminal event");
    assert_eq!(event["type"], "result");
    assert_eq!(event["error_code"], "user_input_required");
}
