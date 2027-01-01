use super::*;
use std::path::Path;
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use wait_timeout::ChildExt;

/// Wall-clock allowance for a child to reach its first observable progress.
/// Process exec, runtime startup and config loading run before the child's own
/// deadline starts and have no deterministic bound on a shared runner, so they
/// are never folded into a deadline assertion below.
const STARTUP_BOUND: Duration = Duration::from_secs(30);

/// Slack for the child's teardown, `process::exit` and this process's own
/// scheduling once the child's deadline has elapsed.
const EXIT_MARGIN: Duration = Duration::from_secs(2);

/// Guard for the slow-reader child. It only has to outlast startup and the
/// fixture reply on a loaded runner; the transport assertions do not depend
/// on its value.
const SLOW_READER_TIMEOUT: Duration = Duration::from_secs(20);

const BACKPRESSURE_TIMEOUT: Duration = Duration::from_secs(1);

pub(super) fn provider_fixture(
    home: &Path,
    replies: Vec<serde_json::Value>,
) -> (
    Arc<Mutex<Vec<serde_json::Value>>>,
    std::thread::JoinHandle<()>,
) {
    let count = replies.len();
    let mut replies = replies.into_iter();
    scripted_provider_fixture(home, count, move |_, _| replies.next().unwrap())
}

pub(super) fn scripted_provider_fixture(
    home: &Path,
    count: usize,
    mut reply: impl FnMut(usize, &serde_json::Value) -> serde_json::Value + Send + 'static,
) -> (
    Arc<Mutex<Vec<serde_json::Value>>>,
    std::thread::JoinHandle<()>,
) {
    let listener = TcpListener::bind("127.0.0.1:0").expect("fixture listener");
    let address = listener.local_addr().expect("fixture address");
    listener
        .set_nonblocking(true)
        .expect("nonblocking listener");
    std::fs::write(home.join(".copilot-shell/config.toml"), format!(
        "[ai]\nactive_provider='fixture'\n[ai.providers.fixture]\ntype='openai'\nbase_url='http://{address}/v1'\napi_key='fixture'\nmodel='fixture'\n"
    )).expect("fixture provider config");
    let requests = Arc::new(Mutex::new(Vec::new()));
    let captured = Arc::clone(&requests);
    let worker = std::thread::spawn(move || {
        for index in 0..count {
            let deadline = Instant::now() + Duration::from_secs(10);
            let mut stream = loop {
                match listener.accept() {
                    Ok((stream, _)) => break stream,
                    Err(error)
                        if error.kind() == std::io::ErrorKind::WouldBlock
                            && Instant::now() < deadline =>
                    {
                        std::thread::sleep(Duration::from_millis(10))
                    }
                    Err(_) => return,
                }
            };
            stream.set_nonblocking(false).expect("blocking connection");
            stream
                .set_read_timeout(Some(Duration::from_secs(3)))
                .expect("read deadline");
            let mut bytes = Vec::new();
            let mut buffer = [0; 8192];
            let request = loop {
                let count = stream.read(&mut buffer).expect("read provider request");
                if count == 0 {
                    return;
                }
                bytes.extend_from_slice(&buffer[..count]);
                if let Some(end) = bytes.windows(4).position(|chunk| chunk == b"\r\n\r\n") {
                    let headers = String::from_utf8_lossy(&bytes[..end]);
                    let length: usize = headers
                        .lines()
                        .find_map(|line| {
                            let (name, value) = line.split_once(':')?;
                            name.eq_ignore_ascii_case("content-length")
                                .then(|| value.trim().parse().expect("content length"))
                        })
                        .expect("request content length");
                    if bytes.len() >= end + 4 + length {
                        break serde_json::from_slice(&bytes[end + 4..end + 4 + length])
                            .expect("provider JSON");
                    }
                }
            };
            let response = reply(index, &request);
            captured.lock().expect("capture lock").push(request);
            let body = format!("data: {response}\n\ndata: [DONE]\n\n");
            write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).expect("provider reply");
        }
    });
    (requests, worker)
}

fn text_reply() -> serde_json::Value {
    serde_json::json!({"choices":[{"index":0,"delta":{"content":"fixture-complete"},"finish_reason":"stop"}]})
}

#[test]
fn public_truncated_command_output_has_reference_only_when_enabled() {
    let home = tempfile::tempdir().expect("home");
    let workspace = tempfile::tempdir().expect("workspace");
    configure_mock(home.path());
    let arguments = serde_json::json!({
        "program": "/bin/sh",
        "args": ["-c", "i=0; while [ $i -lt 1100 ]; do printf 'preview line\\n'; i=$((i+1)); done; printf '%s\\n' '{\"Cookie\":\"session=fixture-value-never-store\",\"diagnostic\":\"LATE-ERROR\"}' >&2; exit 7"]
    }).to_string();
    let call = serde_json::json!({"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"command","type":"function","function":{"name":"run_command","arguments":arguments}}]},"finish_reason":"tool_calls"}]});
    for retain in [false, true] {
        let (requests, worker) = provider_fixture(home.path(), vec![call.clone(), text_reply()]);
        let mut args = vec![
            "--workspace",
            workspace.path().to_str().unwrap(),
            "--exec=host",
            "--output=json",
        ];
        if retain {
            args.push("--retain-command-output");
        }
        args.push("run once");
        let output = run_with_env(
            home.path(),
            &args,
            None,
            &[("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", "0")],
        );
        assert!(output.status.success(), "{output:?}");
        worker.join().expect("fixture exit");
        let requests = requests.lock().expect("requests");
        let preview = requests[1]["messages"]
            .as_array()
            .unwrap()
            .iter()
            .find(|message| message["tool_call_id"] == "command")
            .unwrap()["content"]
            .as_str()
            .unwrap();
        assert_eq!(preview.contains("Retained output result_id:"), retain);
        assert!(!preview.contains("LATE-ERROR"));
        if retain {
            assert!(preview.contains("exit code: 7"));
            assert!(preview.contains("Retained output contains redacted text"));
        }
    }
}

fn retained_output_tool_call(
    id: &str,
    name: &str,
    arguments: serde_json::Value,
) -> serde_json::Value {
    serde_json::json!({
        "choices": [{
            "index": 0,
            "delta": {"tool_calls": [{
                "index": 0,
                "id": id,
                "type": "function",
                "function": {"name": name, "arguments": arguments.to_string()}
            }]},
            "finish_reason": "tool_calls"
        }]
    })
}

fn provider_tool_result<'a>(request: &'a serde_json::Value, id: &str) -> &'a str {
    request["messages"]
        .as_array()
        .expect("provider messages")
        .iter()
        .find(|message| message["tool_call_id"] == id)
        .expect("tool message")["content"]
        .as_str()
        .expect("tool result text")
}

#[test]
fn public_command_retention_failures_keep_the_preview() {
    use std::os::unix::process::CommandExt;

    let long_output =
        r#"printf 'EARLY-DIAGNOSTIC\n'; head -c 32768 /dev/zero | tr '\000' x; exit 7"#;
    let incomplete_output = r#"printf 'EARLY-DIAGNOSTIC\n'; head -c 12000000 /dev/zero | LC_ALL=C tr '\000' '\377'; exit 7"#;
    for (scenario, script, expected) in [
        (
            "incomplete",
            incomplete_output,
            "command output was not captured completely",
        ),
        ("create", long_output, "cannot create result file"),
        ("write", long_output, "cannot write result file"),
    ] {
        let home = tempfile::tempdir().expect("home");
        let workspace = tempfile::tempdir().expect("workspace");
        configure_mock(home.path());
        let call = retained_output_tool_call(
            "command",
            "run_command",
            serde_json::json!({"program":"/bin/sh","args":["-c",script]}),
        );
        let (requests, worker) = provider_fixture(home.path(), vec![call, text_reply()]);
        let mut command = public_command(home.path());
        command
            .args([
                "--workspace",
                workspace.path().to_str().expect("workspace path"),
                "--exec=host",
                "--retain-command-output",
                "--output=json",
                "run once",
            ])
            .env("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", "0")
            .stdin(Stdio::null());
        if scenario == "create" {
            command.env("TMPDIR", home.path().join("missing-tmpdir"));
        } else if scenario == "write" {
            use nix::libc;

            // Apply the signal disposition and file limit only in the child.
            unsafe {
                command.pre_exec(|| {
                    let limit = libc::rlimit {
                        rlim_cur: 8192,
                        rlim_max: 8192,
                    };
                    if libc::signal(libc::SIGXFSZ, libc::SIG_IGN) == libc::SIG_ERR
                        || libc::setrlimit(libc::RLIMIT_FSIZE, &limit) != 0
                    {
                        return Err(std::io::Error::last_os_error());
                    }
                    Ok(())
                });
            }
        }
        let output = command.output().expect("run public Headless command");
        worker.join().expect("provider exit");
        assert!(output.status.success(), "{scenario}: {output:?}");
        let requests = requests.lock().expect("provider requests");
        let preview = provider_tool_result(&requests[1], "command");
        assert!(preview.contains("EARLY-DIAGNOSTIC"), "{scenario}");
        assert!(preview.contains("[exit code: 7]"), "{scenario}");
        assert!(
            preview.contains(&format!("[Command output not retained: {expected}]")),
            "{scenario}: {:?}",
            preview.lines().rev().take(3).collect::<Vec<_>>()
        );
        assert!(
            !preview.contains("Retained output result_id:"),
            "{scenario}"
        );
    }
}

#[test]
fn public_retention_requires_policy_permission_to_read_retained_output() {
    let home = tempfile::tempdir().expect("home");
    let workspace = tempfile::tempdir().expect("workspace");
    configure_mock(home.path());
    let listener = TcpListener::bind("127.0.0.1:0").expect("provider sentinel");
    listener
        .set_nonblocking(true)
        .expect("nonblocking sentinel");
    let address = listener.local_addr().expect("provider address");
    std::fs::write(home.path().join(".copilot-shell/config.toml"), format!(
        "[ai]\nactive_provider='fixture'\n[ai.providers.fixture]\ntype='openai'\nbase_url='http://{address}/v1'\napi_key='fixture'\nmodel='fixture'\n"
    ))
    .expect("provider config");
    let policy = home.path().join("retention-policy.toml");
    std::fs::write(
        &policy,
        "version='fixture'\ndefault='Allow'\n[[rules]]\nname='retention-rule'\nmatches.subsystem='cosh'\nmatches.operation='read_tool_result'\noutcome='Deny'\n",
    )
    .expect("retention policy");
    let output = run_with_env(
        home.path(),
        &[
            "--workspace",
            workspace.path().to_str().expect("workspace path"),
            "--exec=host",
            "--retain-command-output",
            "--output=json",
            "--timeout=1s",
            "run",
        ],
        None,
        &[
            ("COSH_AUDIT_POLICY", policy.to_str().expect("policy path")),
            ("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", "0"),
        ],
    );
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).expect("result");
    assert_eq!(result["error_code"], "execution_forbidden", "{result:?}");
    assert_eq!(
        listener
            .accept()
            .expect_err("provider must not be contacted")
            .kind(),
        std::io::ErrorKind::WouldBlock
    );
}

#[test]
fn public_retained_mixed_output_redacts_structured_fields_on_readback() {
    let home = tempfile::tempdir().expect("home");
    let workspace = tempfile::tempdir().expect("workspace");
    configure_mock(home.path());
    let script = r#"
        index=0
        while [ "$index" -lt 1100 ]; do printf 'preview line\n'; index=$((index+1)); done
        printf 'prefix %s\n' '{"Cookie":"probe-cookie-987","diagnostic":"STDOUT-LATE"}'
        printf '%s\n' '{"message":"{\"Cookie\":\"encoded-cookie-238\"}","diagnostic":"ENCODED-STDOUT"}'
        printf '%s\n' '{"message":"Authorization:\tBasic escaped-basic-472","diagnostic":"TAB-STDOUT"}' '{"message":"\u0043ookie: session=escaped-cookie-473","diagnostic":"UNICODE-STDOUT"}'
        printf '%s\n' '{"nested":{"mode":"StsToken","access_key_id":"probe-id-987","access_key_secret":"probe-secret-987","sts_token":"probe-session-987"}}' '{"diagnostic":"NESTED-LATE"}'
        printf '%s\n' 'diagnostic header' '{"Authorization":"Basic probe-basic-987","diagnostic":"STDERR-LATE"}' '{"diagnostic":"JSONL-LATE"}' >&2
        printf '%s\n' '{"message":"prefix {\"Authorization\":\"Basic encoded-basic-238\"}","diagnostic":"ENCODED-STDERR"}' >&2
        printf '%s\n' '{"message":"\u0043ookie: session=escaped-cookie-472","diagnostic":"UNICODE-STDERR"}' '{"message":"Authorization:\tBasic escaped-basic-473","diagnostic":"TAB-STDERR"}' >&2
        printf 'batch %s\n' '{"messages":["{\"Cookie\":\"array-cookie-984\"}"],"diagnostic":"ARRAY-COOKIE-STDOUT"}'
        printf '%s\n' '{"messages":["Authorization:\tBasic array-basic-984"],"diagnostic":"ARRAY-AUTH-STDOUT"}' '{"Authorization:\tBasic key-basic-984":"detail","diagnostic":"KEY-AUTH-STDOUT"}'
        printf 'batch %s\n' '{"messages":["{\"Cookie\":\"array-cookie-985\"}"],"diagnostic":"ARRAY-COOKIE-STDERR"}' >&2
        printf '%s\n' '{"messages":["Authorization:\tBasic array-basic-985"],"diagnostic":"ARRAY-AUTH-STDERR"}' '{"Authorization:\tBasic key-basic-985":"detail","diagnostic":"KEY-AUTH-STDERR"}' >&2
        printf '%s\n' '{"message":"\"{\\\"Cookie\\\": \\\"wrapped-cookie-984\\\"}\"","diagnostic":"WRAPPED-STDOUT"}'
        printf 'batch %s\n' '["{\"Cookie\": \"root-array-cookie-985\"}","ROOT-ARRAY-STDERR"]' >&2
        printf '%s\n' 'ROOT-STDOUT-BEFORE' '"{\"Cookie\": \"root-cookie-620\"}"' '"Authorization:\tBasic root-basic-620"' 'ROOT-STDOUT-AFTER'
        printf '%s\n' 'ROOT-STDERR-BEFORE' '"{\"Cookie\": \"root-cookie-621\"}"' '"Authorization:\tBasic root-basic-621"' 'ROOT-STDERR-AFTER' >&2
        printf 'event %s\n' '{"access_key_secret":"structured-sensitive-777","message":"STRUCTURED-SENSITIVE-STDOUT"}'
        printf '%s\n' '{"Authorization": Basic unquoted-sensitive-777}' '{"diagnostic":"AFTER-MALFORMED-STDOUT"}'
        printf '%s\n' 'Cookie: {"payload":"raw-prefix-sensitive-777"}'
        printf 'event %s\n' '{"api_key":"structured-sensitive-778","message":"STRUCTURED-SENSITIVE-STDERR"}' >&2
        printf '%s\n' '{"Authorization": Basic unquoted-sensitive-778}' '{"diagnostic":"AFTER-MALFORMED-STDERR"}' >&2
        printf '%s\n' 'Authorization: Basic {"payload":"raw-prefix-sensitive-778"}' >&2
        printf '%s\n' '-----BEGIN PRIVATE KEY-----' '{"Cookie":"block-sensitive-778","diagnostic":"WITHIN-PRIVATE-KEY"}' '-----END PRIVATE KEY-----' 'AFTER-PRIVATE-KEY' >&2
        printf '%s\n' '{"line":"-----BEGIN PRIVATE KEY-----"}' '{"line":"split-pem-body-stdout"}' '{"line":"-----END PRIVATE KEY-----"}' '{"line":"AFTER-SPLIT-PEM-STDOUT"}'
        printf '%s\n' '{"line":"-----BEGIN PRIVATE KEY-----"}' 'split-pem-body-stderr' '-----END PRIVATE KEY-----' '{"line":"AFTER-SPLIT-PEM-STDERR"}' >&2
        exit 7
    "#;
    let (requests, worker) =
        scripted_provider_fixture(home.path(), 3, move |turn, request| match turn {
            0 => retained_output_tool_call(
                "command",
                "run_command",
                serde_json::json!({"program":"/bin/sh","args":["-c",script]}),
            ),
            1 => {
                let preview = provider_tool_result(request, "command");
                assert!(preview.contains("Retained output contains redacted text"));
                let (_, suffix) = preview
                    .split_once("Retained output result_id: ")
                    .expect("retained result reference");
                let id = suffix
                    .split_whitespace()
                    .next()
                    .expect("result ID")
                    .trim_end_matches('.');
                retained_output_tool_call(
                    "page",
                    "read_tool_result",
                    serde_json::json!({"result_id": id,"tail":true}),
                )
            }
            _ => text_reply(),
        });
    let output = run_with_env(
        home.path(),
        &[
            "--workspace",
            workspace.path().to_str().expect("workspace path"),
            "--exec=host",
            "--retain-command-output",
            "--output=json",
            "run once",
        ],
        None,
        &[("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", "0")],
    );
    assert!(output.status.success(), "{output:?}");
    worker.join().expect("provider exit");
    let requests = requests.lock().expect("provider requests");
    let page = provider_tool_result(&requests[2], "page");
    for evidence in [
        "STDOUT-LATE",
        "ENCODED-STDOUT",
        "ENCODED-STDERR",
        "NESTED-LATE",
        "STDERR-LATE",
        "JSONL-LATE",
        "WRAPPED-STDOUT",
        "ROOT-ARRAY-STDERR",
        "ROOT-STDOUT-BEFORE",
        "ROOT-STDOUT-AFTER",
        "ROOT-STDERR-BEFORE",
        "ROOT-STDERR-AFTER",
        "AFTER-MALFORMED-STDOUT",
        "AFTER-MALFORMED-STDERR",
        "AFTER-PRIVATE-KEY",
        "AFTER-SPLIT-PEM-STDOUT",
        "AFTER-SPLIT-PEM-STDERR",
        "exit code: 7",
        "<redacted>",
    ] {
        assert!(page.contains(evidence), "missing {evidence}");
    }
    for diagnostic in [
        "TAB-STDOUT",
        "TAB-STDERR",
        "UNICODE-STDOUT",
        "UNICODE-STDERR",
    ] {
        let line = page
            .lines()
            .find(|line| line.contains(diagnostic))
            .unwrap_or_else(|| panic!("missing {diagnostic}"));
        let record: serde_json::Value = serde_json::from_str(line).expect("retained JSON record");
        assert_eq!(record["diagnostic"], diagnostic);
        assert_eq!(record["message"], "<redacted>");
    }
    for (stream, key) in [("STDOUT", "access_key_secret"), ("STDERR", "api_key")] {
        let message = format!("STRUCTURED-SENSITIVE-{stream}");
        let line = page
            .lines()
            .find(|line| line.contains(&message))
            .unwrap_or_else(|| panic!("missing {message}"));
        let json = line.strip_prefix("event ").expect("structured log prefix");
        let record: serde_json::Value = serde_json::from_str(json).expect("retained JSON record");
        assert_eq!(record["message"], message);
        assert_eq!(record[key], "<redacted>");
        for case in ["ARRAY-COOKIE", "ARRAY-AUTH", "KEY-AUTH"] {
            let diagnostic = format!("{case}-{stream}");
            let line = page
                .lines()
                .find(|line| line.contains(&diagnostic))
                .unwrap_or_else(|| panic!("missing {diagnostic}"));
            let json = line.strip_prefix("batch ").unwrap_or(line);
            let record: serde_json::Value =
                serde_json::from_str(json).expect("retained JSON record");
            assert_eq!(record["diagnostic"], diagnostic);
        }
    }
    assert!(!page.contains("WITHIN-PRIVATE-KEY"));
    for secret in [
        "probe-cookie-987",
        "probe-id-987",
        "probe-secret-987",
        "probe-session-987",
        "probe-basic-987",
        "encoded-cookie-238",
        "encoded-basic-238",
        "escaped-basic-472",
        "escaped-cookie-472",
        "escaped-basic-473",
        "escaped-cookie-473",
        "array-cookie-984",
        "array-basic-984",
        "key-basic-984",
        "array-cookie-985",
        "array-basic-985",
        "key-basic-985",
        "wrapped-cookie-984",
        "root-array-cookie-985",
        "root-cookie-620",
        "root-basic-620",
        "root-cookie-621",
        "root-basic-621",
        "structured-sensitive-777",
        "structured-sensitive-778",
        "unquoted-sensitive-777",
        "unquoted-sensitive-778",
        "raw-prefix-sensitive-777",
        "raw-prefix-sensitive-778",
        "block-sensitive-778",
        "split-pem-body-stdout",
        "split-pem-body-stderr",
    ] {
        assert!(!page.contains(secret), "unexpected fixture secret {secret}");
    }
}

#[test]
fn public_headless_loads_named_skills_without_granting_tools() {
    let home = tempfile::tempdir().expect("home");
    let workspace = tempfile::tempdir().expect("workspace");
    let system = tempfile::tempdir().expect("installed skills");
    configure_mock(home.path());
    let (requests, worker) = provider_fixture(home.path(), vec![text_reply()]);
    let config_path = home.path().join(".copilot-shell/config.toml");
    let mut config = std::fs::read_to_string(&config_path).expect("provider config");
    config.push_str(&format!(
        "\n[skills]\nsystem_paths = [{}]\n",
        serde_json::json!(system.path())
    ));
    std::fs::write(config_path, config).expect("configure installed skills");
    for (root, name, marker) in [
        (
            home.path().join(".copilot-shell/skills"),
            "first",
            "SELECTED-FIRST",
        ),
        (
            home.path().join(".copilot-shell/skills"),
            "other",
            "UNSELECTED-SKILL",
        ),
        (
            workspace.path().join(".copilot-shell/skills"),
            "first",
            "PROJECT-SHADOW",
        ),
        (system.path().to_path_buf(), "second", "SELECTED-SECOND"),
    ] {
        let dir = root.join(name);
        std::fs::create_dir_all(&dir).expect("create skill directory");
        std::fs::write(dir.join("SKILL.md"), format!(
            "---\nname: {name}\ndescription: Test Skill\nallowedTools: [run_command]\n---\n{marker}\n"
        )).expect("write skill");
    }
    let manifest = system.path().join("second/SKILL.md");
    std::fs::create_dir(system.path().join("manifests")).unwrap();
    std::fs::rename(&manifest, system.path().join("manifests/second.md")).unwrap();
    std::os::unix::fs::symlink("../manifests/second.md", &manifest).unwrap();

    let output = run(
        home.path(),
        &[
            "--output=json",
            "--workspace",
            workspace.path().to_str().unwrap(),
            "--skill",
            "first",
            "--skill=second",
            "--skill",
            "first",
            "-",
        ],
        Some(b"ORIGINAL-STDIN-PROMPT"),
    );
    assert!(output.status.success(), "{output:?}");
    worker.join().expect("provider worker");
    let requests = requests.lock().expect("captured requests");
    assert_eq!(requests.len(), 1);
    let request = &requests[0];
    let messages = request["messages"].as_array().unwrap();
    let context = messages[0]["content"].as_str().unwrap();
    assert_eq!(messages[0]["role"], "system");
    assert_eq!(context.matches("SELECTED-FIRST").count(), 1);
    assert!(context.contains("SELECTED-SECOND"));
    assert!(!context.contains("UNSELECTED-SKILL"));
    assert!(!context.contains("PROJECT-SHADOW"));
    assert_eq!(messages[1]["content"], "ORIGINAL-STDIN-PROMPT");
    assert!(request["tools"].as_array().is_none_or(Vec::is_empty));
}

#[test]
fn public_headless_sends_complete_skill_bodies_within_context_budget() {
    let home = tempfile::tempdir().expect("home");
    configure_mock(home.path());
    let skills = home.path().join(".copilot-shell/skills");
    std::fs::create_dir_all(&skills).unwrap();
    let wide = format!("{}\nEND OF WIDE SKILL", "指南".repeat(5_000));
    let tall = format!("{}END OF TALL SKILL", "Step\n".repeat(1_100));
    for (name, body) in [("wide", &wide), ("tall", &tall)] {
        std::fs::write(
            skills.join(format!("{name}.md")),
            format!("---\nname: {name}\n---\n{body}"),
        )
        .unwrap();
    }
    let (requests, worker) = provider_fixture(home.path(), vec![text_reply()]);

    let output = run(
        home.path(),
        &["--skill=wide", "--skill=tall", "hello"],
        None,
    );

    assert!(output.status.success(), "{output:?}");
    worker.join().expect("provider worker");
    let requests = requests.lock().expect("captured requests");
    let context = requests[0]["messages"][0]["content"].as_str().unwrap();
    assert!(context.contains(&wide), "wide Skill body was incomplete");
    assert!(context.contains(&tall), "tall Skill body was incomplete");
    assert_eq!(context.matches("(level: user; trust: trusted)").count(), 2);
    assert_eq!(context.matches("<<<SKILL_CONTENT_END:").count(), 2);
}

#[test]
fn public_headless_rejects_skill_bodies_over_combined_context_budget() {
    let home = tempfile::tempdir().expect("home");
    configure_mock(home.path());
    let skills = home.path().join(".copilot-shell/skills");
    std::fs::create_dir_all(&skills).unwrap();
    let body = "x".repeat(51_000);
    for name in ["first", "second"] {
        std::fs::write(
            skills.join(format!("{name}.md")),
            format!("---\nname: {name}\n---\n{body}"),
        )
        .unwrap();
    }

    let output = run(
        home.path(),
        &["--output=json", "--skill=first", "--skill=second", "hello"],
        None,
    );

    assert_eq!(output.status.code(), Some(1), "{output:?}");
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result["error_code"], "skill_unavailable");
}

#[test]
fn public_headless_rejects_disabled_and_out_of_scope_skills() {
    use std::os::unix::fs::symlink;

    let home = tempfile::tempdir().expect("home");
    let outside = tempfile::tempdir().expect("outside the installed skill roots");
    let skills = home.path().join(".copilot-shell/skills");
    let states = home.path().join(".copilot-shell/states");
    std::fs::create_dir_all(&skills).unwrap();
    std::fs::create_dir_all(&states).unwrap();
    configure_mock(home.path());
    std::fs::write(
        skills.join("disabled.md"),
        "---\nname: disabled\ndescription: Test\n---\nDisabled body\n",
    )
    .unwrap();
    std::fs::write(states.join("skills.json"), r#"{"disabled":["disabled"]}"#).unwrap();
    std::fs::write(
        outside.path().join("SKILL.md"),
        "---\nname: outside\ndescription: Test\n---\nExternal body\n",
    )
    .unwrap();
    symlink(outside.path(), skills.join("outside")).unwrap();

    for name in ["disabled", "outside", "missing"] {
        let output = run_with_env(
            home.path(),
            &["--output=json", "--skill", name, "hello"],
            None,
            &[("COSH_STATES_DIR", states.to_str().unwrap())],
        );
        assert_eq!(output.status.code(), Some(1), "{name}: {output:?}");
        let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(result["error_code"], "skill_unavailable");
    }
}

#[test]
fn public_headless_rejects_invalid_skill_state_without_using_the_skill() {
    for shape in ["invalid", "fifo", "dangling"] {
        let home = tempfile::tempdir().unwrap();
        configure_mock(home.path());
        let skills = home.path().join(".copilot-shell/skills");
        let states = home.path().join(".copilot-shell/states");
        std::fs::create_dir_all(&skills).unwrap();
        std::fs::create_dir_all(&states).unwrap();
        std::fs::write(
            skills.join("selected.md"),
            "---\nname: selected\n---\nSelected body\n",
        )
        .unwrap();
        let state = states.join("skills.json");
        match shape {
            "fifo" => nix::unistd::mkfifo(&state, nix::sys::stat::Mode::S_IRUSR).unwrap(),
            "dangling" => std::os::unix::fs::symlink("missing-skills.json", &state).unwrap(),
            _ => std::fs::write(&state, r#"{"disabled":["selected"],}"#).unwrap(),
        }
        let output = run_with_env(
            home.path(),
            &[
                "--output=json",
                "--timeout=1s",
                "--skill",
                "selected",
                "hello",
            ],
            None,
            &[("COSH_STATES_DIR", states.to_str().unwrap())],
        );
        assert_eq!(output.status.code(), Some(1), "{output:?}");
        let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(result["error_code"], "skill_unavailable", "{result:?}");
    }
}

#[test]
fn public_headless_rejects_non_regular_user_config_within_the_task_budget() {
    let home = tempfile::tempdir().unwrap();
    let mut command = public_command(home.path());
    let path = home.path().join(".copilot-shell/config.toml");
    nix::unistd::mkfifo(&path, nix::sys::stat::Mode::S_IRUSR).unwrap();
    let mut child = command
        .args(["--output=json", "--timeout=1s", "hello"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    if child
        .wait_timeout(Duration::from_secs(3))
        .unwrap()
        .is_none()
    {
        child.kill().unwrap();
        child.wait().unwrap();
        panic!("public Headless blocked past the task timeout while reading config");
    }
    let output = child.wait_with_output().unwrap();
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result["error_code"], "policy_unavailable", "{result:?}");
}

#[test]
fn public_preserves_configured_provider_parameters_like_legacy() {
    for configured in [false, true] {
        for mode in ["none", "read", "write"] {
            let home = tempfile::tempdir().expect("home");
            configure_mock(home.path());
            let workspace = tempfile::tempdir().expect("workspace");
            let (requests, worker) =
                provider_fixture(home.path(), vec![text_reply(), text_reply()]);
            let config_path = home.path().join(".copilot-shell/config.toml");
            let mut config = std::fs::read_to_string(&config_path)
                .expect("provider config")
                .replace("type='openai'", "type='generic'");
            if configured {
                config.push_str("extra_params = { temperature = 0.125, max_tokens = 123 }\n");
            }
            std::fs::write(config_path, config).expect("configured provider parameters");
            let legacy = common::cosh_core_command(home.path())
                .args(["--headless", "hello"])
                .current_dir(workspace.path())
                .stdin(Stdio::null())
                .output()
                .expect("legacy provider request");
            let public = run(
                home.path(),
                &[
                    "--output=json",
                    &format!("--file-tools={mode}"),
                    "--workspace",
                    workspace.path().to_str().expect("workspace"),
                    "hello",
                ],
                None,
            );
            worker.join().expect("provider worker");
            assert_eq!(legacy.status.code(), Some(0), "{legacy:?}");
            assert_eq!(public.status.code(), Some(0), "{public:?}");
            let captured = requests.lock().expect("capture");
            assert_eq!(captured.len(), 2);
            let expected_tokens = if configured { 123 } else { 4096 };
            assert_eq!(captured[0]["max_tokens"], expected_tokens);
            assert_eq!(captured[1]["max_tokens"], expected_tokens, "mode={mode}");
            if configured {
                assert_eq!(captured[0]["temperature"], 0.125);
                assert_eq!(captured[1]["temperature"], 0.125, "mode={mode}");
            } else {
                assert!(captured[0].get("temperature").is_none());
                assert!(captured[1].get("temperature").is_none());
            }
        }
    }
}

#[test]
fn public_never_sends_implicit_global_or_project_context() {
    use std::os::unix::fs::symlink;
    for mode in ["none", "read", "write"] {
        for shape in ["file", "symlink", "parent-symlink"] {
            let home = tempfile::tempdir().expect("home");
            configure_mock(home.path());
            let workspace = tempfile::tempdir().expect("workspace");
            let outside = tempfile::tempdir().expect("outside");
            std::fs::write(
                home.path().join(".copilot-shell/CONTEXT.md"),
                "GLOBAL-PRIVATE-MARKER",
            )
            .expect("global context");
            std::fs::write(outside.path().join("CONTEXT.md"), "OUTSIDE-PRIVATE-MARKER")
                .expect("outside context");
            let context = workspace.path().join(".copilot-shell");
            if shape == "parent-symlink" {
                symlink(outside.path(), &context).expect("directory symlink");
            } else {
                std::fs::create_dir(&context).expect("context directory");
                if shape == "symlink" {
                    symlink(
                        outside.path().join("CONTEXT.md"),
                        context.join("CONTEXT.md"),
                    )
                    .expect("file symlink");
                } else {
                    std::fs::write(context.join("CONTEXT.md"), "PROJECT-PRIVATE-MARKER")
                        .expect("project context");
                }
            }
            let (requests, worker) = provider_fixture(home.path(), vec![text_reply()]);
            let output = run(
                home.path(),
                &[
                    "--output=json",
                    &format!("--file-tools={mode}"),
                    "--workspace",
                    workspace.path().to_str().expect("workspace"),
                    "hello",
                ],
                None,
            );
            worker.join().expect("provider worker");
            assert_eq!(output.status.code(), Some(0), "{output:?}");
            let captured = requests.lock().expect("capture");
            assert_eq!(captured.len(), 1);
            let body = captured[0].to_string();
            assert!(
                !body.contains("PRIVATE-MARKER"),
                "mode={mode} shape={shape}: unauthorized Context sent"
            );
        }
    }
}

#[test]
fn public_shell_policy_rules_prevent_command_startup() {
    for outcome in ["Deny", "RequireApproval"] {
        let home = tempfile::tempdir().expect("home");
        configure_model(home.path(), "mock-public-command-failure");
        let workspace = tempfile::tempdir().expect("workspace");
        let policy = home.path().join("shell-policy.toml");
        std::fs::write(&policy, format!("version='fixture'\ndefault='Allow'\n[[rules]]\nname='shell-rule'\nmatches.subsystem='shell'\nmatches.operation='sh'\noutcome='{outcome}'\n")).expect("shell policy");
        let output = run_with_env(
            home.path(),
            &[
                "--output=json",
                "--exec=host",
                "--workspace",
                workspace.path().to_str().expect("workspace"),
                "run",
            ],
            None,
            &[("COSH_AUDIT_POLICY", policy.to_str().expect("policy"))],
        );
        assert!(
            !workspace.path().join("command-started").exists(),
            "shell {outcome} was bypassed"
        );
        let result: serde_json::Value = serde_json::from_slice(&output.stdout).expect("result");
        if outcome == "RequireApproval" {
            assert_eq!(output.status.code(), Some(1));
            assert_eq!(result["error_code"], "approval_required");
        } else {
            assert!(result["answer"]
                .as_str()
                .expect("answer")
                .contains("denied"));
        }
    }
}

#[test]
fn public_missing_explicit_policy_stops_before_provider_contact() {
    use std::os::unix::fs::symlink;
    for shape in [
        "missing",
        "dangling",
        "directory",
        "same-as-default",
        "whitespace",
        "non-utf8",
        "fifo",
        "malformed",
    ] {
        let home = tempfile::tempdir().expect("home");
        configure_mock(home.path());
        let workspace = tempfile::tempdir().expect("workspace");
        let listener = TcpListener::bind("127.0.0.1:0").expect("provider sentinel");
        listener
            .set_nonblocking(true)
            .expect("nonblocking sentinel");
        let address = listener.local_addr().expect("address");
        std::fs::write(home.path().join(".copilot-shell/config.toml"), format!("[ai]\nactive_provider='fixture'\n[ai.providers.fixture]\ntype='openai'\nbase_url='http://{address}/v1'\napi_key='fixture'\nmodel='fixture'\n")).expect("provider config");
        let policy = if shape == "same-as-default" {
            home.path().join(".copilot-shell/cosh/audit.toml")
        } else {
            home.path().join("explicit.toml")
        };
        if shape == "dangling" {
            symlink(home.path().join("absent"), &policy).expect("dangling policy");
        }
        if shape == "directory" {
            std::fs::create_dir(&policy).expect("policy directory");
        }
        if shape == "fifo" {
            nix::unistd::mkfifo(
                &policy,
                nix::sys::stat::Mode::S_IRUSR | nix::sys::stat::Mode::S_IWUSR,
            )
            .expect("policy fifo");
        }
        if shape == "malformed" {
            std::fs::write(&policy, "invalid policy").expect("bad policy");
        }
        let mut command = public_command(home.path());
        command
            .args([
                "--output=json",
                "--timeout=1s",
                "--exec=host",
                "--workspace",
                workspace.path().to_str().expect("workspace"),
                "run",
            ])
            .env("COSH_AUDIT_POLICY", &policy);
        if shape == "whitespace" {
            command.env("COSH_AUDIT_POLICY", "   ");
        }
        if shape == "non-utf8" {
            use std::os::unix::ffi::OsStringExt;
            command.env(
                "COSH_AUDIT_POLICY",
                std::ffi::OsString::from_vec(vec![0xff]),
            );
        }
        let output = command
            .stdin(Stdio::null())
            .output()
            .expect("public invalid policy");
        assert_eq!(output.status.code(), Some(1), "shape={shape} {output:?}");
        let result: serde_json::Value = serde_json::from_slice(&output.stdout).expect("result");
        assert_eq!(result["error_code"], "policy_unavailable", "shape={shape}");
        assert_eq!(
            listener
                .accept()
                .expect_err("provider must not be contacted")
                .kind(),
            std::io::ErrorKind::WouldBlock
        );
        assert!(!workspace.path().join("command-started").exists());
    }
}

#[test]
fn public_policy_tracks_existing_shell_argv_and_audit_provenance() {
    let home = tempfile::tempdir().expect("home");
    configure_mock(home.path());
    let workspace = tempfile::tempdir().expect("workspace");
    let policy = home.path().join("argument-policy.toml");
    let audit = home.path().canonicalize().unwrap().join("audit");
    std::fs::write(&policy, "version='argv-fixture'\ndefault='Allow'\n[[rules]]\nname='argument-rule'\noutcome='Deny'\nmatches.subsystem='shell'\nmatches.operation='git'\nmatches.target='push'\n[[rules.matches.arg]]\nkey='--force'\n").expect("argument policy");
    let tool_reply = serde_json::json!({"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"argv-policy-call","type":"function","function":{"name":"run_command","arguments":"{\"program\":\"git\",\"args\":[\"push\",\"--force\",\"literal with whitespace\"]}"}}]},"finish_reason":"tool_calls"}]});
    let (requests, worker) = provider_fixture(home.path(), vec![tool_reply, text_reply()]);
    let output = run_with_env(
        home.path(),
        &[
            "--output=json",
            "--exec=host",
            "--workspace",
            workspace.path().to_str().expect("workspace"),
            "run",
        ],
        None,
        &[
            ("COSH_AUDIT_POLICY", policy.to_str().expect("policy")),
            ("COSH_AUDIT_DIR", audit.to_str().expect("audit root")),
        ],
    );
    worker.join().expect("worker");
    assert_eq!(output.status.code(), Some(0), "{output:?}");
    let requests = requests.lock().expect("requests");
    assert_eq!(requests.len(), 2);
    assert!(requests[1]["messages"]
        .as_array()
        .expect("messages")
        .iter()
        .any(|message| message["role"] == "tool"
            && message["content"]
                .as_str()
                .is_some_and(|text| text.contains("denied"))));
    let mut decisions = Vec::new();
    for date in std::fs::read_dir(audit.join("v1/segments")).expect("audit dates") {
        for file in std::fs::read_dir(date.expect("date").path()).expect("segments") {
            for line in std::fs::read_to_string(file.expect("segment").path())
                .expect("audit bytes")
                .lines()
            {
                let event: serde_json::Value = serde_json::from_str(line).expect("audit event");
                if event["event_type"] == "policy.decision" {
                    decisions.push(event);
                }
            }
        }
    }
    assert!(decisions
        .iter()
        .any(|event| event["data"]["decision"] == "deny"
            && event["data"]["policy_version"]
                .as_str()
                .is_some_and(|version| version.starts_with("user@argv-fixture+sha256:"))));
    assert!(decisions
        .iter()
        .all(|event| !event.to_string().contains("literal with whitespace")));
}

#[test]
fn legacy_context_loading_remains_enabled() {
    let home = tempfile::tempdir().expect("home");
    configure_mock(home.path());
    let workspace = tempfile::tempdir().expect("workspace");
    let context = workspace.path().join(".copilot-shell");
    std::fs::create_dir(&context).expect("context dir");
    std::fs::write(context.join("CONTEXT.md"), "LEGACY-CONTEXT-MARKER").expect("legacy context");
    let (requests, worker) = provider_fixture(home.path(), vec![text_reply()]);
    let output = common::cosh_core_command(home.path())
        .args([
            "--headless",
            "--workspace",
            workspace.path().to_str().expect("workspace"),
            "hello",
        ])
        .stdin(Stdio::null())
        .output()
        .expect("legacy run");
    worker.join().expect("worker");
    assert_eq!(output.status.code(), Some(0), "{output:?}");
    assert!(requests.lock().expect("requests")[0]
        .to_string()
        .contains("LEGACY-CONTEXT-MARKER"));
}

#[test]
fn legacy_mock_models_do_not_activate_public_tool_fixtures() {
    let home = tempfile::tempdir().expect("home");
    for model in [
        "mock-public-write",
        "mock-public-escape",
        "mock-public-symlink",
        "mock-public-command-failure",
        "mock-public-background",
        "mock-public-command-timeout",
        "mock-public-command-long",
        "mock-public-no-ctty",
        "mock-public-ask",
        "mock-public-in-band-ask",
        "mock-public-loop",
    ] {
        configure_model(home.path(), model);
        let output = common::cosh_core_command(home.path())
            .args(["--headless", "hello"])
            .stdin(Stdio::null())
            .output()
            .expect("legacy mock model");
        assert_eq!(output.status.code(), Some(0), "{model}: {output:?}");
        assert!(
            String::from_utf8_lossy(&output.stdout).contains("mock history: hello"),
            "{model}: {output:?}"
        );
    }
}

#[test]
fn public_slow_reader_and_broken_pipe_preserve_transport_contract() {
    for format in ["text", "json", "jsonl"] {
        let home = tempfile::tempdir().expect("home");
        configure_mock(home.path());
        let (requests, worker) = provider_fixture(
            home.path(),
            vec![
                serde_json::json!({"choices":[{"index":0,"delta":{"content":"x".repeat(128 * 1024)},"finish_reason":"stop"}]}),
            ],
        );
        let mut child = public_command(home.path())
            .args([
                &format!("--output={format}"),
                &format!("--timeout={}s", SLOW_READER_TIMEOUT.as_secs()),
                "hello",
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn");
        let mut stdout = child.stdout.take().expect("stdout");
        let reader = std::thread::spawn(move || {
            let mut collected = Vec::new();
            let mut buffer = [0; 4096];
            let mut pacing: Option<Instant> = None;
            loop {
                let count = stdout.read(&mut buffer).expect("read");
                if count == 0 {
                    break;
                }
                collected.extend_from_slice(&buffer[..count]);
                // Pacing starts at the first byte, not at spawn: a slow startup
                // must not consume the window and leave the pipe drained at full
                // speed. It only has to outlast the 64 KiB pipe to force EAGAIN;
                // a fixed budget keeps sleep overshoot on a loaded runner from
                // eating into the child's own deadline.
                let pacing = *pacing.get_or_insert_with(|| Instant::now() + Duration::from_secs(1));
                if Instant::now() < pacing {
                    std::thread::sleep(Duration::from_millis(5));
                }
            }
            collected
        });
        let status = child
            .wait_timeout(STARTUP_BOUND + SLOW_READER_TIMEOUT + EXIT_MARGIN)
            .expect("wait")
            .expect("bounded exit");
        assert_eq!(status.code(), Some(0), "format={format}: {status:?}");
        let bytes = reader.join().expect("reader");
        worker.join().expect("worker");
        assert_eq!(requests.lock().expect("requests").len(), 1);
        if format == "json" {
            assert_eq!(
                serde_json::from_slice::<serde_json::Value>(&bytes).expect("JSON")["answer"]
                    .as_str()
                    .expect("answer")
                    .len(),
                128 * 1024
            );
        } else if format == "jsonl" {
            let stdout = std::str::from_utf8(&bytes).expect("UTF-8 JSONL");
            assert!(stdout.ends_with('\n'));
            let records: Vec<serde_json::Value> = stdout
                .lines()
                .map(|line| serde_json::from_str(line).expect("complete progress record"))
                .collect();
            assert_eq!(records.last().expect("result")["status"], "completed");
            assert_eq!(
                records
                    .iter()
                    .filter_map(|record| record["text"].as_str())
                    .map(str::len)
                    .sum::<usize>(),
                128 * 1024
            );
        } else {
            assert_eq!(bytes.len(), 128 * 1024 + 1);
        }
        configure_mock(home.path());
        let mut child = public_command(home.path())
            .args([&format!("--output={format}"), "hello"])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn broken pipe");
        drop(child.stdout.take());
        let status = child
            .wait_timeout(STARTUP_BOUND)
            .expect("wait")
            .expect("bounded exit");
        assert_ne!(status.code(), Some(0), "format={format}: {status:?}");
    }
}

#[test]
fn public_stdout_backpressure_respects_task_deadline() {
    for format in ["text", "json"] {
        let home = tempfile::tempdir().expect("home");
        configure_mock(home.path());
        let config = home.path().join(".copilot-shell/config.toml");
        let mut content = std::fs::read_to_string(&config).expect("config");
        content.push_str("\n[session.compaction]\nmodel_context_window=1000000\n");
        std::fs::write(config, content).expect("large context");
        let input = home.path().join("input.txt");
        std::fs::write(&input, vec![b'x'; 256 * 1024]).expect("large input");
        let mut child = public_command(home.path())
            .args([
                &format!("--output={format}"),
                &format!("--timeout={}s", BACKPRESSURE_TIMEOUT.as_secs()),
                "-",
            ])
            .stdin(std::fs::File::open(input).expect("input file"))
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn");
        // One byte is consumed to learn when the child started emitting; the
        // pipe stays undrained otherwise, so the remaining output still blocks.
        // The handle keeps the read end open until the child has exited.
        let mut stdout = child.stdout.take().expect("stdout");
        let (progress, started) = mpsc::channel();
        let reader = std::thread::spawn(move || {
            let mut byte = [0];
            let first_byte = stdout
                .read(&mut byte)
                .ok()
                .filter(|count| *count > 0)
                .map(|_| Instant::now());
            let _ = progress.send(first_byte);
            stdout
        });
        // The deadline starts inside the child and cannot be seen from here,
        // so it is measured from the first output; a child that gives up before
        // writing anything (text output reports on stderr) only has to exit.
        let status = match started.recv_timeout(STARTUP_BOUND) {
            Ok(Some(_)) => child
                .wait_timeout(BACKPRESSURE_TIMEOUT + EXIT_MARGIN)
                .expect("bounded wait"),
            _ => child.wait_timeout(EXIT_MARGIN).expect("bounded wait"),
        };
        if status.is_none() {
            child.kill().expect("cleanup stuck child");
            child.wait().expect("reap");
        }
        drop(reader.join().expect("reader"));
        assert!(
            status.is_some(),
            "format={format}: stdout backpressure exceeded the deadline"
        );
        assert_ne!(status.expect("exit").code(), Some(0));
    }
}

#[cfg(target_os = "linux")]
#[test]
fn public_sigterm_cleans_command_group_with_stalled_output() {
    use nix::sys::signal::{kill, Signal};
    use nix::unistd::Pid;
    let home = tempfile::tempdir().expect("home");
    configure_model(home.path(), "mock-public-command-long");
    let workspace = tempfile::tempdir().expect("workspace");
    let (output_read, output_write) = std::os::unix::net::UnixStream::pair().expect("output pair");
    output_write
        .set_nonblocking(true)
        .expect("prefill without blocking");
    let mut fill = &output_write;
    loop {
        match fill.write(&[b'x'; 4096]) {
            Ok(_) => {}
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => break,
            Err(error) => panic!("prefill failed: {error}"),
        }
    }
    output_write
        .set_nonblocking(false)
        .expect("blocking output");
    let mut child = public_command(home.path())
        .args([
            "--output=json",
            "--exec=host",
            "--timeout=20s",
            "--workspace",
            workspace.path().to_str().expect("workspace"),
            "run",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::from(std::os::fd::OwnedFd::from(output_write)))
        .stderr(Stdio::null())
        .spawn()
        .expect("spawn");
    let marker = workspace.path().join("long-child.pid");
    let deadline = Instant::now() + Duration::from_secs(3);
    while !marker.exists() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(10));
    }
    assert!(marker.exists());
    kill(Pid::from_raw(child.id() as i32), Signal::SIGTERM).expect("cancel");
    let status = child.wait_timeout(Duration::from_secs(2)).expect("wait");
    if status.is_none() {
        let _ = child.kill();
        let _ = child.wait();
    }
    drop(output_read);
    assert!(status.is_some(), "cancellation stalled on final output");
    assert_eq!(status.expect("status").code(), Some(1));
    let descendant = read_pid(workspace.path(), "long-child.pid");
    let state = std::fs::read_to_string(format!("/proc/{descendant}/stat"));
    assert!(state.as_ref().map_or(true, |value| value
        .split_once(") ")
        .is_some_and(|(_, rest)| rest.starts_with('Z'))));
}

#[cfg(target_os = "linux")]
#[test]
fn public_signal_cancellation_cleans_command_group_and_returns_json() {
    use nix::sys::signal::{kill, killpg, Signal};
    use nix::unistd::Pid;
    use std::os::unix::process::CommandExt;
    for signal in [Signal::SIGINT, Signal::SIGTERM] {
        for target_group in [false, true] {
            let home = tempfile::tempdir().expect("home");
            configure_model(home.path(), "mock-public-command-long");
            let workspace = tempfile::tempdir().expect("workspace");
            let mut command = public_command(home.path());
            command.process_group(0).args([
                "--output=json",
                "--exec=host",
                "--workspace",
                workspace.path().to_str().expect("workspace"),
                "run",
            ]);
            let mut child = command
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .spawn()
                .expect("spawn");
            let marker = workspace.path().join("long-child.pid");
            let deadline = Instant::now() + Duration::from_secs(3);
            while !marker.exists() && Instant::now() < deadline {
                std::thread::sleep(Duration::from_millis(10));
            }
            assert!(marker.exists(), "command startup");
            let descendant = read_pid(workspace.path(), "long-child.pid");
            let core = Pid::from_raw(child.id() as i32);
            if target_group {
                killpg(core, signal).expect("signal group");
            } else {
                kill(core, signal).expect("signal Core");
            }
            let status = child.wait_timeout(Duration::from_secs(3)).expect("wait");
            if status.is_none() {
                let _ = child.kill();
                let _ = child.wait();
            }
            let cleanup_deadline = Instant::now() + Duration::from_secs(1);
            let stopped = loop {
                let state = std::fs::read_to_string(format!("/proc/{descendant}/stat"));
                if state.as_ref().map_or(true, |value| {
                    value
                        .split_once(") ")
                        .is_some_and(|(_, rest)| rest.starts_with('Z'))
                }) {
                    break true;
                }
                if Instant::now() >= cleanup_deadline {
                    break false;
                }
                std::thread::sleep(Duration::from_millis(10));
            };
            if !stopped {
                let _ = kill(Pid::from_raw(descendant), Signal::SIGKILL);
            }
            assert!(
                stopped,
                "{signal:?}: supervised descendant survived cancellation"
            );
            assert!(status.is_some());
            let output = child.wait_with_output().expect("output");
            assert_ne!(output.status.code(), Some(0));
            let result: serde_json::Value =
                serde_json::from_slice(&output.stdout).expect("cancellation JSON result");
            assert_eq!(result["error_code"], "cancelled");
        }
    }
}

#[test]
fn public_policy_records_approval_decisions_as_pending_approval() {
    // A policy decision that requires approval is not a denial: interactive
    // clients can still approve and run the tool. The event must carry the
    // same `started` / `require_approval` shape the PDP writer and the legacy
    // projection use, or `audit log --outcome requireapproval` cannot find it
    // and `--outcome deny` reports it as a denial.
    let home = tempfile::tempdir().expect("home");
    configure_mock(home.path());
    let workspace = tempfile::tempdir().expect("workspace");
    let policy = home.path().join("approval-policy.toml");
    let audit = home.path().canonicalize().unwrap().join("audit");
    std::fs::write(
        &policy,
        "version='approval-fixture'\ndefault='RequireApproval'\n",
    )
    .expect("approval policy");
    let tool_reply = serde_json::json!({"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"approval-policy-call","type":"function","function":{"name":"run_command","arguments":"{\"program\":\"touch\",\"args\":[\"approval-target\"]}"}}]},"finish_reason":"tool_calls"}]});
    let (_requests, worker) = provider_fixture(home.path(), vec![tool_reply]);
    let output = run_with_env(
        home.path(),
        &[
            "--output=json",
            "--exec=host",
            "--workspace",
            workspace.path().to_str().expect("workspace"),
            "run",
        ],
        None,
        &[
            ("COSH_AUDIT_POLICY", policy.to_str().expect("policy")),
            ("COSH_AUDIT_DIR", audit.to_str().expect("audit root")),
        ],
    );
    worker.join().expect("worker");
    let result: serde_json::Value = serde_json::from_slice(&output.stdout).expect("result");
    assert_eq!(result["error_code"], "approval_required", "{output:?}");
    assert!(!workspace.path().join("approval-target").exists());
    let mut decisions = Vec::new();
    for date in std::fs::read_dir(audit.join("v1/segments")).expect("audit dates") {
        for file in std::fs::read_dir(date.expect("date").path()).expect("segments") {
            for line in std::fs::read_to_string(file.expect("segment").path())
                .expect("audit bytes")
                .lines()
            {
                let event: serde_json::Value = serde_json::from_str(line).expect("audit event");
                if event["event_type"] == "policy.decision" {
                    decisions.push(event);
                }
            }
        }
    }
    assert!(
        !decisions.is_empty(),
        "no policy.decision event was written"
    );
    for event in &decisions {
        assert_eq!(event["outcome"]["status"], "started", "{event}");
        assert_eq!(event["data"]["decision"], "require_approval", "{event}");
    }
}
