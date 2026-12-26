#[path = "registry_protocol/trial_preferences.rs"]
mod trial_preferences;

#[path = "registry_protocol/concurrent_auth.rs"]
mod concurrent_auth;

#[path = "registry_protocol/live_auth.rs"]
mod live_auth;

use std::io::{self, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::Value;
use tokio::io::AsyncWriteExt;

const SERVER_ACCEPT_TIMEOUT: Duration = Duration::from_secs(10);
const SERVER_IO_TIMEOUT: Duration = Duration::from_secs(5);
const REGISTRY_TIMEOUT: Duration = Duration::from_secs(30);

fn accept_with_timeout(listener: &TcpListener, timeout: Duration) -> io::Result<TcpStream> {
    listener.set_nonblocking(true)?;
    let deadline = Instant::now() + timeout;
    loop {
        if Instant::now() >= deadline {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "mock server did not receive the expected connection",
            ));
        }
        match listener.accept() {
            Ok((stream, _)) => {
                stream.set_nonblocking(false)?;
                stream.set_read_timeout(Some(SERVER_IO_TIMEOUT))?;
                stream.set_write_timeout(Some(SERVER_IO_TIMEOUT))?;
                return Ok(stream);
            }
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                std::thread::sleep(
                    Duration::from_millis(10)
                        .min(deadline.saturating_duration_since(Instant::now())),
                );
            }
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error),
        }
    }
}

#[test]
fn mock_server_without_connection_times_out() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let (sender, receiver) = std::sync::mpsc::channel();
    let server = std::thread::spawn(move || {
        let result = accept_with_timeout(&listener, Duration::from_millis(50));
        sender.send(result.map(|_| ())).unwrap();
    });

    let error = receiver
        .recv_timeout(Duration::from_secs(2))
        .expect("mock server did not finish within its deadline")
        .expect_err("mock server must fail when no client connects");
    assert_eq!(error.kind(), io::ErrorKind::TimedOut);
    server.join().unwrap();
}

fn model_server() -> (String, std::thread::JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let thread = std::thread::spawn(move || {
        let mut stream = accept_with_timeout(&listener, SERVER_ACCEPT_TIMEOUT).unwrap();
        let mut request = [0_u8; 2048];
        assert!(stream.read(&mut request).unwrap() > 0);
        let body = r#"{"id":"home-model","object":"model"}"#;
        write!(
            stream,
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            body.len(),
            body
        )
        .unwrap();
    });
    (format!("http://{address}/v1"), thread)
}

fn rejecting_model_server(status: u16) -> (String, std::thread::JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let thread = std::thread::spawn(move || {
        let mut stream = accept_with_timeout(&listener, SERVER_ACCEPT_TIMEOUT).unwrap();
        let mut request = [0_u8; 2048];
        assert!(stream.read(&mut request).unwrap() > 0);
        let body = r#"{"error":{"code":"invalid_api_key"}}"#;
        write!(
            stream,
            "HTTP/1.1 {status} Rejected\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            body.len(),
            body
        )
        .unwrap();
    });
    (format!("http://{address}/v1"), thread)
}

fn aliyun_response_server(body: &'static str) -> (String, std::thread::JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let thread = std::thread::spawn(move || {
        let mut stream = accept_with_timeout(&listener, SERVER_ACCEPT_TIMEOUT).unwrap();
        let mut request = [0_u8; 4096];
        let count = stream.read(&mut request).unwrap();
        let request = String::from_utf8_lossy(&request[..count]);
        assert!(request.starts_with("POST /api/v1/openapi/initial HTTP/1.1"));
        write!(
            stream,
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            body.len(),
            body
        )
        .unwrap();
    });
    (format!("http://{address}"), thread)
}

fn aliyun_copilot_rejection_server(
    status: u16,
    body: &'static str,
) -> (String, std::thread::JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let thread = std::thread::spawn(move || {
        for (expected_path, response_status, response_body) in [
            (
                "/api/v1/openapi/initial",
                200,
                r#"{"code":"Success","data":{"role_exist":true}}"#,
            ),
            (
                "/api/v1/copilot/generate_copilot_stream_response",
                status,
                body,
            ),
        ] {
            let mut stream = accept_with_timeout(&listener, SERVER_ACCEPT_TIMEOUT).unwrap();
            let mut request = [0_u8; 4096];
            let count = stream.read(&mut request).unwrap();
            let request = String::from_utf8_lossy(&request[..count]);
            assert!(
                request.starts_with(&format!("POST {expected_path} HTTP/1.1")),
                "{request}"
            );
            write!(
                stream,
                "HTTP/1.1 {response_status} Test\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                response_body.len(),
                response_body
            )
            .unwrap();
        }
    });
    (format!("http://{address}"), thread)
}

fn binary_path() -> std::path::PathBuf {
    let mut path = std::env::current_exe()
        .unwrap()
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf();
    path.push("cosh-core");
    path
}

fn run_registry_request(domain: &str, action: &str, params: Value) -> Value {
    let home = tempfile::tempdir().expect("temp home");
    run_registry_request_with_context(domain, action, params, home.path(), None)
}

fn run_registry_request_with_context(
    domain: &str,
    action: &str,
    params: Value,
    home: &Path,
    cwd: Option<&Path>,
) -> Value {
    run_registry_request_with_args(domain, action, params, home, cwd, &[])
}

fn run_registry_request_with_args(
    domain: &str,
    action: &str,
    params: Value,
    home: &Path,
    cwd: Option<&Path>,
    args: &[&str],
) -> Value {
    run_registry_request_with_args_and_env(domain, action, params, home, cwd, args, &[])
}

fn run_registry_request_with_args_and_env(
    domain: &str,
    action: &str,
    params: Value,
    home: &Path,
    cwd: Option<&Path>,
    args: &[&str],
    env: &[(&str, &str)],
) -> Value {
    let bin = binary_path();
    let request = serde_json::json!({
        "type": "registry_request",
        "request_id": "test-1",
        "domain": domain,
        "action": action,
        "params": params,
    });

    let mut command = Command::new(&bin);
    command
        .arg("--registry")
        .args(args)
        .env("HOME", home)
        .env_remove("COSH_HOME")
        .env_remove("COSH_STATES_DIR")
        .env_remove("XDG_DATA_HOME")
        .env_remove("COSH_AI_PROVIDER")
        .env_remove("COSH_MODEL")
        .env_remove("COSH_SYSOM_ENDPOINT")
        .env_remove("COSH_SYSOM_VPC_PROXY_HOST")
        .env_remove("COSH_SYSOM_PROBE_TIMEOUT_MS")
        .env_remove("OPENAI_BASE_URL")
        .env_remove("DASHSCOPE_API_KEY")
        .env_remove("OPENAI_API_KEY")
        .env_remove("ALIBABA_CLOUD_ACCESS_KEY_ID")
        .env_remove("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
        .env_remove("ALIBABA_CLOUD_SECURITY_TOKEN")
        .envs(env.iter().copied())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if let Some(cwd) = cwd {
        command.current_dir(cwd);
    }
    registry_command_response(command, request)
}

fn registry_command_response(command: Command, request: Value) -> Value {
    let output = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
        .block_on(async {
            let mut child = tokio::process::Command::from(command)
                .kill_on_drop(true)
                .spawn()
                .unwrap_or_else(|e| panic!("Failed to spawn registry command: {e}"));
            let mut stdin = child.stdin.take().unwrap();
            let request = format!("{request}\n");
            tokio::time::timeout(REGISTRY_TIMEOUT, async move {
                let write_request = async move { stdin.write_all(request.as_bytes()).await };
                let (written, output) = tokio::join!(write_request, child.wait_with_output());
                written.expect("failed to write registry request");
                output.expect("failed to collect registry output")
            })
            .await
            .expect("registry command exceeded its deadline")
        });
    let stdout = String::from_utf8_lossy(&output.stdout);

    stdout
        .lines()
        .filter(|l| !l.trim().is_empty())
        .map(|l| serde_json::from_str::<Value>(l).unwrap_or_else(|e| panic!("bad JSON: {e}: {l}")))
        .next()
        .expect("expected at least one response line")
}

#[test]
fn bare_registry_reports_env_only_auth_as_satisfied() {
    let home = tempfile::tempdir().expect("temp home");
    let resp = run_registry_request_with_args_and_env(
        "auth",
        "state",
        Value::Null,
        home.path(),
        None,
        &["--bare"],
        &[
            ("COSH_AI_PROVIDER", "gate4"),
            ("COSH_MODEL", "gate4-model"),
            ("OPENAI_BASE_URL", "http://127.0.0.1:1/v1"),
            ("OPENAI_API_KEY", "test-env-only-key"),
        ],
    );

    assert_eq!(resp["success"], true);
    assert_eq!(resp["data"]["saved_providers"], serde_json::json!([]));
    assert_eq!(resp["data"]["effective_auth_required"], false);
}

#[test]
fn registry_auth_state_includes_localized_provider_guidance() {
    let resp = run_registry_request("auth", "state", Value::Null);
    let templates = resp["data"]["templates"]
        .as_array()
        .expect("auth templates");
    let dashscope = templates
        .iter()
        .find(|provider| provider["id"] == "dashscope")
        .expect("DashScope template");

    assert_eq!(dashscope["description_zh_cn"], "使用现有的百炼 API Key");
}

#[test]
fn bare_registry_does_not_discover_project_skills() {
    let home = tempfile::tempdir().expect("temp home");
    let project = tempfile::tempdir().expect("temp project");
    let skill_dir = project.path().join(".copilot-shell/skills/project-skill");
    std::fs::create_dir_all(&skill_dir).unwrap();
    std::fs::write(
        skill_dir.join("SKILL.md"),
        "---\nname: project-skill\ndescription: project only\n---\n\nBody.",
    )
    .unwrap();

    let regular = run_registry_request_with_args(
        "skills",
        "list",
        Value::Null,
        home.path(),
        Some(project.path()),
        &[],
    );
    let bare = run_registry_request_with_args(
        "skills",
        "list",
        Value::Null,
        home.path(),
        Some(project.path()),
        &["--bare"],
    );

    assert!(regular["data"]
        .as_array()
        .unwrap()
        .iter()
        .any(|skill| skill["name"] == "project-skill"));
    assert!(bare["data"].as_array().unwrap().is_empty(), "{bare}");
}

#[test]
fn registry_extensions_list_returns_success() {
    let resp = run_registry_request("extensions", "list", Value::Null);
    assert_eq!(resp["type"], "registry_response");
    assert_eq!(resp["request_id"], "test-1");
    assert_eq!(resp["success"], true);
    assert!(resp["data"].is_array(), "data should be array: {resp}");
}

#[test]
fn registry_extensions_report_desired_effective_and_health() {
    let home = tempfile::tempdir().expect("temp home");
    let extension = home.path().join(".copilot-shell/extensions/example.ops");
    std::fs::create_dir_all(&extension).unwrap();
    std::fs::write(
        extension.join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.ops",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"}
        }"#,
    )
    .unwrap();

    let listed =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    let extension = &listed["data"][0];
    assert_eq!(extension["name"], "example.ops");
    assert_eq!(extension["desired_state"], "enabled");
    assert_eq!(extension["effective_state"], "not_loaded");
    assert_eq!(extension["activation"], "next_session");
    assert_eq!(extension["health"], "healthy");
    assert_eq!(extension["schema_version"], "v1");

    let disabled = run_registry_request_with_context(
        "extensions",
        "disable",
        serde_json::json!({"name":"example.ops"}),
        home.path(),
        None,
    );
    assert_eq!(disabled["success"], true);
    assert_eq!(disabled["data"]["desired_state"], "disabled");
    assert_eq!(disabled["data"]["activation"], "next_session");

    let relisted =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert_eq!(relisted["data"][0]["desired_state"], "disabled");
    assert_eq!(relisted["data"][0]["effective_state"], "not_loaded");
}

#[test]
fn registry_enable_rolls_back_when_required_runtime_health_fails() {
    let home = tempfile::tempdir().expect("temp home");
    let extension = home
        .path()
        .join(".copilot-shell/extensions/example.required");
    std::fs::create_dir_all(&extension).unwrap();
    std::fs::write(
        extension.join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.required",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"},
            "settings":[{
                "key":"endpoint",
                "type":"string",
                "description":"required endpoint",
                "required":true
            }]
        }"#,
    )
    .unwrap();
    let disabled = run_registry_request_with_context(
        "extensions",
        "disable",
        serde_json::json!({"name":"example.required"}),
        home.path(),
        None,
    );
    assert_eq!(disabled["success"], true, "{disabled}");

    let enabled = run_registry_request_with_context(
        "extensions",
        "enable",
        serde_json::json!({"name":"example.required"}),
        home.path(),
        None,
    );

    assert_eq!(enabled["success"], false, "{enabled}");
    assert!(enabled["error"]
        .as_str()
        .unwrap()
        .contains("extension_candidate_validation_failed"));
    let listed =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert_eq!(listed["data"][0]["desired_state"], "disabled");
}

#[test]
fn registry_extensions_adapter_cleanup_preserves_other_choices() {
    let home = tempfile::tempdir().unwrap();
    let cosh_home = home.path().join("custom-cosh");
    let extension = cosh_home.join("extensions/example.adapter");
    std::fs::create_dir_all(&extension).unwrap();
    std::fs::write(
        extension.join("cosh-extension.json"),
        r#"{"name":"example.adapter","version":"1.0.0"}"#,
    )
    .unwrap();
    let invoke = |action: &str, params: Value| {
        run_registry_request_with_args_and_env(
            "extensions",
            action,
            params,
            home.path(),
            None,
            &[],
            &[("COSH_HOME", cosh_home.to_str().unwrap())],
        )
    };
    let capability = invoke("adapter-capabilities", serde_json::json!({}));
    assert_eq!(capability["data"]["conditional_clear_user_source"], true);
    let selected = invoke(
        "select-source",
        serde_json::json!({"name":"example.adapter","source":"user"}),
    );
    assert_eq!(selected["success"], true, "{selected}");
    let state_path = cosh_home.join("states/extensions.json");
    let read_state =
        || serde_json::from_slice::<Value>(&std::fs::read(&state_path).unwrap()).unwrap();
    let identity = extension
        .canonicalize()
        .unwrap()
        .to_string_lossy()
        .into_owned();
    let selected_state = read_state();
    // Conditional cleanup cannot erase a different identity.
    let wrong = invoke(
        "clear-user-source",
        serde_json::json!({"name":"example.adapter", "source_identity":"/some/other/user"}),
    );
    assert_eq!(wrong["success"], true, "{wrong}");
    assert_eq!(read_state(), selected_state);
    std::fs::remove_dir_all(cosh_home.join("extensions")).unwrap();
    let cleared = invoke(
        "clear-user-source",
        serde_json::json!({"name":"example.adapter", "source_identity":identity}),
    );
    assert_eq!(cleared["success"], true, "{cleared}");
    assert!(read_state()["sourceSelections"]
        .get("example.adapter")
        .is_none());
    let mut system_selected = read_state();
    system_selected["sourceSelections"]["example.adapter"] =
        serde_json::json!({"source":"system", "sourceIdentity":identity});
    system_selected["disabled"] = serde_json::json!(["another.extension"]);
    std::fs::write(&state_path, serde_json::to_vec(&system_selected).unwrap()).unwrap();
    let preserved = invoke(
        "clear-user-source",
        serde_json::json!({"name":"example.adapter", "source_identity":identity}),
    );
    assert_eq!(preserved["success"], true, "{preserved}");
    assert_eq!(read_state(), system_selected);
}

#[test]
fn registry_extensions_respect_cosh_home_with_xdg_resources() {
    let home = tempfile::tempdir().unwrap();
    let cosh_home = home.path().join("custom-cosh");
    let data_home = home.path().join("xdg-data");
    let data_dirs = home.path().join("system-data");
    for (root, name) in [
        (
            home.path().join(".copilot-shell/extensions"),
            "example.default",
        ),
        (cosh_home.join("extensions"), "example.custom"),
        (data_home.join("cosh-ng/extensions"), "example.xdg"),
    ] {
        let directory = root.join(name);
        std::fs::create_dir_all(&directory).unwrap();
        std::fs::write(
            directory.join("cosh-extension.json"),
            serde_json::json!({"name": name, "version": "1.0.0"}).to_string(),
        )
        .unwrap();
    }

    for (profile, expected) in [
        (None, "example.default"),
        (Some(""), "example.default"),
        (cosh_home.to_str(), "example.custom"),
    ] {
        let mut env = vec![
            ("XDG_DATA_HOME", data_home.to_str().unwrap()),
            ("XDG_DATA_DIRS", data_dirs.to_str().unwrap()),
        ];
        if let Some(profile) = profile {
            env.push(("COSH_HOME", profile));
        }
        let listed = run_registry_request_with_args_and_env(
            "extensions",
            "list",
            Value::Null,
            home.path(),
            None,
            &[],
            &env,
        );
        assert_eq!(listed["success"], true, "{listed}");
        let mut names: Vec<_> = listed["data"]
            .as_array()
            .unwrap()
            .iter()
            .map(|extension| extension["name"].as_str().unwrap())
            .collect();
        names.sort_unstable();
        assert_eq!(
            names,
            vec![expected, "example.xdg"],
            "COSH_HOME={profile:?}"
        );
    }
}

#[test]
fn registry_extensions_path_copy_requires_preflight_commit() {
    let home = tempfile::tempdir().expect("temp home");
    let source_root = tempfile::tempdir().expect("temp source");
    std::fs::write(
        source_root.path().join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.managed",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"}
        }"#,
    )
    .unwrap();

    let preflight = run_registry_request_with_context(
        "extensions",
        "install-preflight",
        serde_json::json!({"source": source_root.path()}),
        home.path(),
        None,
    );
    assert_eq!(preflight["success"], true, "{preflight}");
    assert_eq!(preflight["data"]["name"], "example.managed");
    assert!(!home
        .path()
        .join(".copilot-shell/extensions/.managed/example.managed")
        .exists());

    let committed = run_registry_request_with_context(
        "extensions",
        "commit",
        serde_json::json!({
            "operation_id": preflight["data"]["operation_id"],
            "fingerprint": preflight["data"]["capability_fingerprint"],
        }),
        home.path(),
        None,
    );
    assert_eq!(committed["success"], true, "{committed}");
    assert_eq!(committed["data"]["activation"], "next_session");

    let listed =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert_eq!(listed["data"][0]["name"], "example.managed");
    assert_eq!(listed["data"][0]["source"], "path-copy");
    assert_eq!(listed["data"][0]["update_status"], "not_updatable");

    let update = run_registry_request_with_context(
        "extensions",
        "update-preflight",
        serde_json::json!({"name": "example.managed"}),
        home.path(),
        None,
    );
    assert_eq!(update["success"], false, "{update}");
    assert!(update["error"]
        .as_str()
        .unwrap()
        .starts_with("extension_source_not_updatable:"));

    let update_all = run_registry_request_with_context(
        "extensions",
        "update-all-preflight",
        Value::Null,
        home.path(),
        None,
    );
    assert_eq!(update_all["success"], true, "{update_all}");
    assert_eq!(update_all["data"]["status"], "prepared");
    let batch_id = update_all["data"]["operation_id"].as_str().unwrap();
    let update_all = run_registry_request_with_context(
        "extensions",
        "update-all-commit",
        serde_json::json!({"operation_id": batch_id}),
        home.path(),
        None,
    );
    assert_eq!(update_all["success"], true, "{update_all}");
    assert_eq!(update_all["data"]["status"], "completed");
    assert_eq!(update_all["data"]["summary"]["skipped"], 1);
    assert_eq!(update_all["data"]["items"][0]["outcome"], "skipped");
    let batch_result = run_registry_request_with_context(
        "extensions",
        "result",
        serde_json::json!({"operation_id": batch_id}),
        home.path(),
        None,
    );
    assert_eq!(batch_result["data"], update_all["data"]);

    let reload =
        run_registry_request_with_context("extensions", "reload", Value::Null, home.path(), None);
    assert_eq!(reload["success"], true, "{reload}");
    assert_eq!(reload["data"]["activation"], "next_session");
    assert!(reload["data"]["generation"].is_number());

    let removed = run_registry_request_with_context(
        "extensions",
        "uninstall",
        serde_json::json!({"name": "example.managed"}),
        home.path(),
        None,
    );
    assert_eq!(removed["success"], true, "{removed}");
    let relisted =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert_eq!(relisted["data"].as_array().unwrap().len(), 0);
}

fn copy_tree(source: &Path, destination: &Path) {
    std::fs::create_dir_all(destination).unwrap();
    for entry in std::fs::read_dir(source).unwrap() {
        let entry = entry.unwrap();
        let target = destination.join(entry.file_name());
        if entry.file_type().unwrap().is_dir() {
            copy_tree(&entry.path(), &target);
        } else {
            std::fs::copy(entry.path(), target).unwrap();
        }
    }
}

#[test]
fn registry_commit_noop_update_interrupted_switch_keeps_installation() {
    let home = tempfile::tempdir().expect("temp home");
    let source_root = tempfile::tempdir().expect("temp source");
    std::fs::write(
        source_root.path().join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.upd",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"}
        }"#,
    )
    .unwrap();

    let install = run_registry_request_with_context(
        "extensions",
        "install-preflight",
        serde_json::json!({"source": source_root.path()}),
        home.path(),
        None,
    );
    assert_eq!(install["success"], true, "{install}");
    let install_operation = install["data"]["operation_id"].as_str().unwrap();
    let fingerprint = install["data"]["capability_fingerprint"]
        .as_str()
        .unwrap()
        .to_string();
    let committed = run_registry_request_with_context(
        "extensions",
        "commit",
        serde_json::json!({
            "operation_id": install_operation,
            "fingerprint": fingerprint,
        }),
        home.path(),
        None,
    );
    assert_eq!(committed["success"], true, "{committed}");

    let store = home.path().join(".copilot-shell/extensions");
    let managed = store.join(".managed/example.upd");
    let metadata: Value =
        serde_json::from_str(&std::fs::read_to_string(managed.join("installation.json")).unwrap())
            .unwrap();

    // Crash-window fixture: the atomic update switch moved the only
    // installation copy into the rollback slot and left a staging duplicate,
    // with a prepared no-op (changed=false) update operation on record.
    let operation_id = "6f9619ff-8b86-d011-b42d-00cf4fc964ff";
    let rollback = store.join(".rollback").join(operation_id);
    let staging = store.join(".staging").join(operation_id);
    std::fs::rename(&managed, &rollback).unwrap();
    copy_tree(&rollback, &staging);
    let revision = "a".repeat(40);
    for (root, consent_reference) in [
        (&rollback, install_operation.to_string()),
        (&staging, operation_id.to_string()),
    ] {
        let mut interrupted = metadata.clone();
        interrupted["sourceKind"] = serde_json::json!("git-https");
        interrupted["sourceIdentity"] = serde_json::json!("https://example.com/upd.git");
        interrupted["requestedRef"] = Value::Null;
        interrupted["resolvedRevision"] = serde_json::json!(revision);
        interrupted["consentReference"] = serde_json::json!(consent_reference);
        std::fs::write(
            root.join("installation.json"),
            serde_json::to_vec_pretty(&interrupted).unwrap(),
        )
        .unwrap();
    }
    let operation = serde_json::json!({
        "schemaVersion": 1,
        "preflight": {
            "operation_id": operation_id,
            "action": "update",
            "name": "example.upd",
            "version": "1.0.0",
            "source_kind": "git-https",
            "source_identity": "https://example.com/upd.git",
            "requested_ref": Value::Null,
            "resolved_revision": revision,
            "previous_version": "1.0.0",
            "previous_revision": revision,
            "previous_content_digest": metadata["contentDigest"].clone(),
            "previous_capability_fingerprint": metadata["capabilityFingerprint"].clone(),
            "content_digest": metadata["contentDigest"].clone(),
            "capability_fingerprint": fingerprint,
            "capabilities": [],
            "capabilities_added": [],
            "capabilities_removed": [],
            "capability_fingerprint_changed": false,
            "consent_required": false,
            "changed": false,
            "diagnostics": [],
            "risk_summary": {
                "execution": [],
                "instruction": [],
                "authorization": [],
                "credential": [],
                "filesystem": []
            },
            "expected_desired_state": "enabled",
            "expected_effective_state": "unchanged",
            "expected_activation": "immediate",
            "reused_consent_reference": install_operation
        },
        "preparedAt": chrono::Utc::now().to_rfc3339()
    });
    std::fs::create_dir_all(store.join(".operations")).unwrap();
    std::fs::write(
        store.join(format!(".operations/{operation_id}.json")),
        serde_json::to_vec_pretty(&operation).unwrap(),
    )
    .unwrap();

    let commit = run_registry_request_with_context(
        "extensions",
        "commit",
        serde_json::json!({
            "operation_id": operation_id,
            "fingerprint": fingerprint,
        }),
        home.path(),
        None,
    );

    assert_eq!(commit["success"], true, "{commit}");
    assert_eq!(commit["data"]["action"], "update", "{commit}");
    assert_eq!(commit["data"]["changed"], false, "{commit}");
    assert_eq!(
        commit["data"]["reused_consent_reference"],
        install_operation
    );
    // Resuming the interrupted no-op update must keep the only installation
    // copy instead of deleting it while reporting success.
    assert!(managed.join("payload").is_dir());
    assert!(managed.join("installation.json").is_file());
    assert!(!rollback.exists());
    assert!(!staging.exists());
    assert!(!store
        .join(format!(".operations/{operation_id}.json"))
        .exists());
    let receipt = run_registry_request_with_context(
        "extensions",
        "result",
        serde_json::json!({"operation_id": operation_id}),
        home.path(),
        None,
    );
    assert_eq!(receipt["success"], true, "{receipt}");
    assert_eq!(receipt["data"]["changed"], false, "{receipt}");
    // The state reference stays consistent: the extension still lists.
    let listed =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert_eq!(listed["success"], true, "{listed}");
    let names: Vec<_> = listed["data"]
        .as_array()
        .unwrap()
        .iter()
        .map(|extension| extension["name"].as_str().unwrap())
        .collect();
    assert!(names.contains(&"example.upd"), "{listed}");
}

#[test]
fn registry_link_commit_installs_consent_matching_extension_in_untrusted_workspace() {
    let home = tempfile::tempdir().expect("temp home");
    let project = tempfile::tempdir().expect("temp project");
    let source = project.path().join("lk");
    std::fs::create_dir_all(&source).unwrap();
    std::fs::write(
        source.join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.dev",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"},
            "contextFiles":[{"id":"runbook","path":"context.md","required":true}]
        }"#,
    )
    .unwrap();
    std::fs::write(source.join("context.md"), "LINKED CONTEXT").unwrap();

    let preflight = run_registry_request_with_context(
        "extensions",
        "link-preflight",
        serde_json::json!({"source": source}),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(preflight["success"], true, "{preflight}");
    assert_eq!(preflight["data"]["consent_required"], true, "{preflight}");
    let operation_id = preflight["data"]["operation_id"].as_str().unwrap();

    let committed = run_registry_request_with_context(
        "extensions",
        "commit",
        serde_json::json!({
            "operation_id": operation_id,
            "fingerprint": preflight["data"]["capability_fingerprint"],
        }),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(committed["success"], true, "{committed}");
    assert_eq!(committed["data"]["action"], "link", "{committed}");

    let listed = run_registry_request_with_context(
        "extensions",
        "list",
        Value::Null,
        home.path(),
        Some(project.path()),
    );
    assert_eq!(listed["success"], true, "{listed}");
    let items = listed["data"].as_array().unwrap().clone();
    assert_eq!(items.len(), 1, "{listed}");
    assert_eq!(items[0]["name"], "example.dev", "{listed}");
    assert_eq!(items[0]["source"], "link", "{listed}");
    assert_eq!(items[0]["desired_state"], "enabled", "{listed}");

    let store = home.path().join(".copilot-shell/extensions");
    let installation = store.join(".managed/example.dev");
    assert!(installation.join("payload").is_dir());
    assert!(std::fs::symlink_metadata(installation.join("payload"))
        .unwrap()
        .file_type()
        .is_symlink());
    let staging_entries = std::fs::read_dir(store.join(".staging"))
        .map(|entries| entries.count())
        .unwrap_or(0);
    assert_eq!(staging_entries, 0);
    assert!(!store
        .join(format!(".operations/{operation_id}.json"))
        .exists());
    assert!(store
        .join(format!(".operations/{operation_id}.result.json"))
        .exists());

    let result = run_registry_request_with_context(
        "extensions",
        "result",
        serde_json::json!({"operation_id": operation_id}),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(result["success"], true, "{result}");
    assert_eq!(result["data"]["name"], "example.dev", "{result}");
}

#[test]
fn registry_extensions_cancel_rejects_committed_and_unknown_operations() {
    let home = tempfile::tempdir().expect("temp home");
    let source_root = tempfile::tempdir().expect("temp source");
    std::fs::write(
        source_root.path().join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.managed",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"}
        }"#,
    )
    .unwrap();

    let preflight = run_registry_request_with_context(
        "extensions",
        "install-preflight",
        serde_json::json!({"source": source_root.path()}),
        home.path(),
        None,
    );
    assert_eq!(preflight["success"], true, "{preflight}");
    let pending_id = preflight["data"]["operation_id"].as_str().unwrap();

    let pending_cancel = run_registry_request_with_context(
        "extensions",
        "cancel",
        serde_json::json!({"operation_id": pending_id}),
        home.path(),
        None,
    );
    assert_eq!(pending_cancel["success"], true, "{pending_cancel}");
    assert_eq!(pending_cancel["data"]["cancelled"], true);
    assert!(!home
        .path()
        .join(".copilot-shell/extensions/.managed/example.managed")
        .exists());

    let committed_preflight = run_registry_request_with_context(
        "extensions",
        "install-preflight",
        serde_json::json!({"source": source_root.path()}),
        home.path(),
        None,
    );
    assert_eq!(
        committed_preflight["success"], true,
        "{committed_preflight}"
    );
    let committed_id = committed_preflight["data"]["operation_id"]
        .as_str()
        .unwrap();
    let committed = run_registry_request_with_context(
        "extensions",
        "commit",
        serde_json::json!({
            "operation_id": committed_id,
            "fingerprint": committed_preflight["data"]["capability_fingerprint"],
        }),
        home.path(),
        None,
    );
    assert_eq!(committed["success"], true, "{committed}");

    let committed_cancel = run_registry_request_with_context(
        "extensions",
        "cancel",
        serde_json::json!({"operation_id": committed_id}),
        home.path(),
        None,
    );
    assert_eq!(committed_cancel["success"], false, "{committed_cancel}");
    assert!(
        committed_cancel["error"]
            .as_str()
            .unwrap()
            .starts_with("extension_operation_already_committed:"),
        "{committed_cancel}"
    );
    let listed =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert!(
        listed["data"]
            .as_array()
            .unwrap()
            .iter()
            .any(|extension| extension["name"] == "example.managed"),
        "committed installation must survive a rejected cancel: {listed}"
    );

    let unknown_cancel = run_registry_request_with_context(
        "extensions",
        "cancel",
        serde_json::json!({"operation_id": "deadbeef-0000-4000-8000-000000000000"}),
        home.path(),
        None,
    );
    assert_eq!(unknown_cancel["success"], false, "{unknown_cancel}");
    assert!(
        unknown_cancel["error"]
            .as_str()
            .unwrap()
            .starts_with("extension_operation_not_found:"),
        "{unknown_cancel}"
    );
}

#[test]
fn registry_path_copy_reinstall_preflight_reports_persisted_disabled_intent() {
    let home = tempfile::tempdir().expect("temp home");
    let source_root = tempfile::tempdir().expect("temp source");
    std::fs::write(
        source_root.path().join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.ops",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"}
        }"#,
    )
    .unwrap();
    let preflight = |home: &Path| {
        run_registry_request_with_context(
            "extensions",
            "install-preflight",
            serde_json::json!({"source": source_root.path()}),
            home,
            None,
        )
    };
    let commit = |preflight: &Value, home: &Path| {
        run_registry_request_with_context(
            "extensions",
            "commit",
            serde_json::json!({
                "operation_id": preflight["data"]["operation_id"],
                "fingerprint": preflight["data"]["capability_fingerprint"],
            }),
            home,
            None,
        )
    };

    let first = preflight(home.path());
    assert_eq!(
        first["data"]["expected_desired_state"], "enabled",
        "{first}"
    );
    assert_eq!(commit(&first, home.path())["success"], true);

    let disabled = run_registry_request_with_context(
        "extensions",
        "disable",
        serde_json::json!({"name":"example.ops"}),
        home.path(),
        None,
    );
    assert_eq!(disabled["success"], true, "{disabled}");
    let removed = run_registry_request_with_context(
        "extensions",
        "uninstall",
        serde_json::json!({"name":"example.ops"}),
        home.path(),
        None,
    );
    assert_eq!(removed["success"], true, "{removed}");

    let reinstall = preflight(home.path());
    assert_eq!(reinstall["success"], true, "{reinstall}");
    let committed = commit(&reinstall, home.path());
    assert_eq!(committed["success"], true, "{committed}");
    let relisted =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert_eq!(
        reinstall["data"]["expected_desired_state"], "disabled",
        "{reinstall}"
    );
    assert_eq!(
        relisted["data"][0]["desired_state"], "disabled",
        "{relisted}"
    );
}

#[test]
fn registry_failed_uninstall_keeps_extension_listed() {
    let home = tempfile::tempdir().expect("temp home");
    let source_root = tempfile::tempdir().expect("temp source");
    std::fs::write(
        source_root.path().join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.keep",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"}
        }"#,
    )
    .unwrap();
    let request = |action: &str, params: Value| {
        run_registry_request_with_context("extensions", action, params, home.path(), None)
    };
    let listed = |action: &str, params: Value| {
        request(action, params)["data"]
            .as_array()
            .unwrap()
            .iter()
            .map(|extension| extension["name"].as_str().unwrap().to_string())
            .collect::<Vec<_>>()
    };
    let preflight = request(
        "install-preflight",
        serde_json::json!({"source": source_root.path()}),
    );
    assert_eq!(preflight["success"], true, "{preflight}");
    let committed = request(
        "commit",
        serde_json::json!({
            "operation_id": preflight["data"]["operation_id"],
            "fingerprint": preflight["data"]["capability_fingerprint"],
        }),
    );
    assert_eq!(committed["success"], true, "{committed}");
    assert_eq!(listed("list", Value::Null), vec!["example.keep"]);

    // The atomic state save fails while its temporary path is a directory.
    let state_temp = home
        .path()
        .join(".copilot-shell/states/.extensions.json.tmp");
    std::fs::create_dir_all(&state_temp).unwrap();
    let failed = request("uninstall", serde_json::json!({"name": "example.keep"}));
    assert_eq!(failed["success"], false, "{failed}");
    assert!(
        failed["error"]
            .as_str()
            .unwrap()
            .starts_with("extension_uninstall_rolled_back:"),
        "{failed}"
    );

    let extensions = home.path().join(".copilot-shell/extensions");
    assert!(extensions
        .join(".managed/example.keep/payload/cosh-extension.json")
        .exists());
    assert!(std::fs::read_dir(extensions.join(".rollback"))
        .unwrap()
        .all(|entry| {
            !entry
                .unwrap()
                .file_name()
                .to_string_lossy()
                .ends_with(".uninstall.json")
        }));
    assert_eq!(listed("list", Value::Null), vec!["example.keep"]);
    let detail = request("detail", serde_json::json!({"name": "example.keep"}));
    assert_eq!(detail["success"], true, "{detail}");
    assert_eq!(detail["data"]["source"], "path-copy", "{detail}");

    std::fs::remove_dir(&state_temp).unwrap();
    let removed = request("uninstall", serde_json::json!({"name": "example.keep"}));
    assert_eq!(removed["success"], true, "{removed}");
    assert_eq!(listed("list", Value::Null), Vec::<String>::new());
}

#[test]
fn registry_commit_rolls_back_when_required_runtime_health_fails() {
    let home = tempfile::tempdir().expect("temp home");
    let source_root = tempfile::tempdir().expect("temp source");
    std::fs::write(
        source_root.path().join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.unhealthy",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"},
            "settings":[{
                "key":"endpoint",
                "type":"string",
                "description":"required endpoint",
                "required":true
            }]
        }"#,
    )
    .unwrap();
    let preflight = run_registry_request_with_context(
        "extensions",
        "install-preflight",
        serde_json::json!({"source": source_root.path()}),
        home.path(),
        None,
    );
    assert_eq!(preflight["success"], true, "{preflight}");

    let committed = run_registry_request_with_context(
        "extensions",
        "commit",
        serde_json::json!({
            "operation_id": preflight["data"]["operation_id"],
            "fingerprint": preflight["data"]["capability_fingerprint"],
        }),
        home.path(),
        None,
    );

    assert_eq!(committed["success"], false, "{committed}");
    assert!(committed["error"]
        .as_str()
        .unwrap()
        .starts_with("extension_candidate_validation_failed:"));
    let root = home.path().join(".copilot-shell/extensions");
    let id = preflight["data"]["operation_id"].as_str().unwrap();
    assert!(!root.join(".managed/example.unhealthy").exists());
    assert!(!root.join(format!(".operations/{id}.json")).exists());
    assert!(!root.join(".staging").join(id).exists());
    assert!(!root.join(format!(".rollback/{id}.commit.json")).exists());
    assert!(source_root.path().join("cosh-extension.json").is_file());
    let listed =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert!(listed["data"].as_array().unwrap().is_empty(), "{listed}");
}

#[test]
fn registry_required_setting_install_recovers_after_staged_settings() {
    let home = tempfile::tempdir().expect("temp home");
    let project = tempfile::tempdir().expect("temp project");
    let source_root = tempfile::tempdir().expect("temp source");
    std::fs::write(
        source_root.path().join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.required",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"},
            "settings":[{
                "key":"apiKey",
                "type":"string",
                "description":"required key",
                "required":true
            }]
        }"#,
    )
    .unwrap();
    let preflight = run_registry_request_with_context(
        "extensions",
        "install-preflight",
        serde_json::json!({"source": source_root.path()}),
        home.path(),
        None,
    );
    assert_eq!(preflight["success"], true, "{preflight}");
    let commit_params = serde_json::json!({
        "operation_id": preflight["data"]["operation_id"],
        "fingerprint": preflight["data"]["capability_fingerprint"],
    });

    let rejected = run_registry_request_with_context(
        "extensions",
        "commit",
        commit_params.clone(),
        home.path(),
        None,
    );
    assert_eq!(rejected["success"], false, "{rejected}");
    assert!(rejected["error"]
        .as_str()
        .unwrap()
        .contains("extension_candidate_validation_failed"));
    assert!(rejected["error"]
        .as_str()
        .unwrap()
        .contains("extension_setting_required_missing"));

    let set = run_registry_request_with_context(
        "extensions",
        "settings-set",
        serde_json::json!({
            "name":"example.required",
            "key":"apiKey",
            "value":"configured-key",
            "scope":"user"
        }),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(set["success"], true, "{set}");
    assert_eq!(set["data"]["setting"]["value"], "configured-key");

    let listed_before =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert!(
        listed_before["data"]
            .as_array()
            .unwrap()
            .iter()
            .all(|extension| extension["name"] != "example.required"),
        "{listed_before}"
    );

    let committed =
        run_registry_request_with_context("extensions", "commit", commit_params, home.path(), None);
    assert_eq!(committed["success"], true, "{committed}");

    let listed_after =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert_eq!(listed_after["data"][0]["name"], "example.required");
    assert_eq!(listed_after["data"][0]["health"], "healthy");
}

#[test]
fn registry_staged_settings_follow_the_most_recent_preflight() {
    let home = tempfile::tempdir().expect("temp home");
    let project = tempfile::tempdir().expect("temp project");
    let source_root = tempfile::tempdir().expect("temp source");
    let manifest = source_root.path().join("cosh-extension.json");
    std::fs::write(
        &manifest,
        r#"{
            "schemaVersion":1,
            "name":"example.required",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"},
            "settings":[{
                "key":"apiKey",
                "type":"string",
                "description":"old key",
                "required":true
            }]
        }"#,
    )
    .unwrap();
    let older = run_registry_request_with_context(
        "extensions",
        "install-preflight",
        serde_json::json!({"source": source_root.path()}),
        home.path(),
        None,
    );
    assert_eq!(older["success"], true, "{older}");

    std::fs::write(
        &manifest,
        r#"{
            "schemaVersion":1,
            "name":"example.required",
            "version":"1.1.0",
            "compatibility":{"cosh":">=0.12.0"},
            "settings":[{
                "key":"token",
                "type":"string",
                "description":"new key",
                "required":true
            }]
        }"#,
    )
    .unwrap();
    let newer = run_registry_request_with_context(
        "extensions",
        "install-preflight",
        serde_json::json!({"source": source_root.path()}),
        home.path(),
        None,
    );
    assert_eq!(newer["success"], true, "{newer}");
    assert_ne!(older["data"]["operation_id"], newer["data"]["operation_id"]);

    let set_new_key = run_registry_request_with_context(
        "extensions",
        "settings-set",
        serde_json::json!({
            "name":"example.required",
            "key":"token",
            "value":"configured-token",
            "scope":"user"
        }),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(set_new_key["success"], true, "{set_new_key}");
    assert_eq!(set_new_key["data"]["setting"]["value"], "configured-token");

    let set_old_key = run_registry_request_with_context(
        "extensions",
        "settings-set",
        serde_json::json!({
            "name":"example.required",
            "key":"apiKey",
            "value":"configured-key",
            "scope":"user"
        }),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(set_old_key["success"], false, "{set_old_key}");
    assert!(set_old_key["error"]
        .as_str()
        .unwrap()
        .contains("extension_setting_unknown"));

    let committed = run_registry_request_with_context(
        "extensions",
        "commit",
        serde_json::json!({
            "operation_id": newer["data"]["operation_id"],
            "fingerprint": newer["data"]["capability_fingerprint"],
        }),
        home.path(),
        None,
    );
    assert_eq!(committed["success"], true, "{committed}");

    let listed =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert_eq!(listed["data"][0]["name"], "example.required");
    assert_eq!(listed["data"][0]["version"], "1.1.0");
    assert_eq!(listed["data"][0]["health"], "healthy");
}

#[test]
fn registry_extensions_new_creates_valid_scaffold_without_installing_it() {
    let home = tempfile::tempdir().expect("temp home");
    let project = tempfile::tempdir().expect("temp project");
    let parent = project.path().join("parent with spaces");
    std::fs::create_dir(&parent).unwrap();
    let target = parent.join("sample-extension");
    let response = run_registry_request_with_context(
        "extensions",
        "new",
        serde_json::json!({"path": target, "template": "mcp"}),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(response["success"], true, "{response}");
    assert_eq!(response["data"]["name"], "sample-extension");
    assert_eq!(response["data"]["template"], "mcp");
    assert!(target.join("cosh-extension.json").is_file());
    assert!(target.join("mcp/README.md").is_file());

    let listed =
        run_registry_request_with_context("extensions", "list", Value::Null, home.path(), None);
    assert_eq!(listed["success"], true, "{listed}");
    assert!(listed["data"].as_array().unwrap().is_empty());
}

#[test]
fn registry_extensions_git_install_rejects_non_https_source() {
    let response = run_registry_request(
        "extensions",
        "install-preflight",
        serde_json::json!({
            "source_kind": "git-https",
            "source": "ssh://example.com/repository.git"
        }),
    );
    assert_eq!(response["success"], false, "{response}");
    assert!(response["error"]
        .as_str()
        .unwrap()
        .starts_with("extension_git_protocol_unsupported:"));
}

#[test]
fn registry_extension_settings_parse_persist_and_fallback() {
    let home = tempfile::tempdir().expect("temp home");
    let project = tempfile::tempdir().expect("temp project");
    let extension = home.path().join(".copilot-shell/extensions/example.ops");
    std::fs::create_dir_all(&extension).unwrap();
    std::fs::write(
        extension.join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.ops",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"},
            "settings":[
                {"key":"region","type":"string","description":"region","default":"default-region"},
                {"key":"retries","type":"integer","description":"retries"}
            ]
        }"#,
    )
    .unwrap();

    let set = run_registry_request_with_context(
        "extensions",
        "settings-set",
        serde_json::json!({
            "name":"example.ops",
            "key":"region",
            "value":"cn-hangzhou",
            "scope":"user"
        }),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(set["success"], true, "{set}");
    assert_eq!(set["data"]["setting"]["value"], "cn-hangzhou");
    assert_eq!(set["data"]["activation"], "pending_safe_reload");
    assert!(set["data"]["candidate_generation"].is_number());

    let get = run_registry_request_with_context(
        "extensions",
        "settings-get",
        serde_json::json!({"name":"example.ops","key":"region"}),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(get["success"], true, "{get}");
    assert_eq!(get["data"]["scope"], "user");
    assert_eq!(get["data"]["value"], "cn-hangzhou");

    let invalid = run_registry_request_with_context(
        "extensions",
        "settings-set",
        serde_json::json!({
            "name":"example.ops",
            "key":"retries",
            "value":"many",
            "scope":"user"
        }),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(invalid["success"], false, "{invalid}");
    assert!(invalid["error"]
        .as_str()
        .unwrap()
        .starts_with("extension_setting_type_invalid:"));

    let unset = run_registry_request_with_context(
        "extensions",
        "settings-unset",
        serde_json::json!({"name":"example.ops","key":"region","scope":"user"}),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(unset["success"], true, "{unset}");
    assert_eq!(unset["data"]["setting"]["value"], "default-region");
    assert_eq!(unset["data"]["setting"]["scope"], Value::Null);
}

#[test]
fn registry_required_setting_unset_rolls_back_unhealthy_candidate() {
    let home = tempfile::tempdir().expect("temp home");
    let project = tempfile::tempdir().expect("temp project");
    let extension = home
        .path()
        .join(".copilot-shell/extensions/example.required");
    std::fs::create_dir_all(&extension).unwrap();
    std::fs::write(
        extension.join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.required",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"},
            "settings":[{
                "key":"endpoint",
                "type":"string",
                "description":"required endpoint",
                "required":true
            }]
        }"#,
    )
    .unwrap();

    let set = run_registry_request_with_context(
        "extensions",
        "settings-set",
        serde_json::json!({
            "name":"example.required",
            "key":"endpoint",
            "value":"https://service.example",
            "scope":"user"
        }),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(set["success"], true, "{set}");

    let unset = run_registry_request_with_context(
        "extensions",
        "settings-unset",
        serde_json::json!({
            "name":"example.required",
            "key":"endpoint",
            "scope":"user"
        }),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(unset["success"], false, "{unset}");
    assert!(unset["error"]
        .as_str()
        .unwrap()
        .contains("extension_candidate_validation_failed"));

    let get = run_registry_request_with_context(
        "extensions",
        "settings-get",
        serde_json::json!({"name":"example.required","key":"endpoint"}),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(get["success"], true, "{get}");
    assert_eq!(get["data"]["value"], "https://service.example");
}

#[test]
fn registry_workspace_settings_require_existing_project_trust() {
    let home = tempfile::tempdir().expect("temp home");
    let project = tempfile::tempdir().expect("temp project");
    let extension = home.path().join(".copilot-shell/extensions/example.ops");
    std::fs::create_dir_all(&extension).unwrap();
    std::fs::write(
        extension.join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.ops",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"},
            "settings":[{"key":"region","type":"string","description":"region"}]
        }"#,
    )
    .unwrap();
    let params = serde_json::json!({
        "name":"example.ops",
        "key":"region",
        "value":"workspace-region",
        "scope":"workspace"
    });
    let denied = run_registry_request_with_context(
        "extensions",
        "settings-set",
        params.clone(),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(denied["success"], false, "{denied}");
    assert!(denied["error"]
        .as_str()
        .unwrap()
        .starts_with("extension_workspace_untrusted:"));

    let trust_store = home
        .path()
        .join(".copilot-shell/cosh/trusted-project-hooks");
    std::fs::create_dir_all(trust_store.parent().unwrap()).unwrap();
    std::fs::write(
        trust_store,
        format!("{}\n", project.path().canonicalize().unwrap().display()),
    )
    .unwrap();
    let allowed = run_registry_request_with_context(
        "extensions",
        "settings-set",
        params,
        home.path(),
        Some(project.path()),
    );
    assert_eq!(allowed["success"], true, "{allowed}");
    assert_eq!(allowed["data"]["setting"]["scope"], "workspace");
    assert!(project
        .path()
        .join(".copilot-shell/extension-settings.json")
        .is_file());
}

#[test]
fn registry_extension_info_reports_declared_agents_as_non_executable() {
    let home = tempfile::tempdir().expect("temp home");
    let project = tempfile::tempdir().expect("temp project");
    let extension = home.path().join(".copilot-shell/extensions/example.ops");
    std::fs::create_dir_all(extension.join("agents")).unwrap();
    std::fs::write(
        extension.join("agents/reviewer.md"),
        "---\nname: reviewer\ndescription: Review incidents\ntools:\n  - read_file\n---\n\nReview safely.",
    )
    .unwrap();
    std::fs::write(
        extension.join("cosh-extension.json"),
        r#"{
            "schemaVersion":1,
            "name":"example.ops",
            "version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"},
            "agents":["agents"]
        }"#,
    )
    .unwrap();
    let response = run_registry_request_with_context(
        "extensions",
        "info",
        serde_json::json!({"name":"example.ops"}),
        home.path(),
        Some(project.path()),
    );
    assert_eq!(response["success"], true, "{response}");
    assert_eq!(
        response["data"]["agents"][0]["id"],
        "example.ops/agent/reviewer"
    );
    assert_eq!(response["data"]["agents"][0]["executable"], false);
    assert_eq!(
        response["data"]["agents"][0]["effective_tools"][0],
        "read_file"
    );
    assert!(response["data"]["agents"][0].get("prompt").is_none());
}

#[test]
fn registry_skills_list_returns_success() {
    let resp = run_registry_request("skills", "list", Value::Null);
    assert_eq!(resp["type"], "registry_response");
    assert_eq!(resp["request_id"], "test-1");
    assert_eq!(resp["success"], true);
    assert!(resp["data"].is_array(), "data should be array: {resp}");
}

#[test]
fn registry_skills_discovers_raw_user_data_directory() {
    let xdg = tempfile::tempdir().unwrap();
    let dot = xdg.path().join("./data");
    let parent = xdg.path().join("../data");
    for (data_home, use_xdg) in [
        (None, false),
        (Some(xdg.path().to_str().unwrap()), true),
        (Some(""), false),
        (Some("relative-data"), false),
        (Some(dot.to_str().unwrap()), false),
        (Some(parent.to_str().unwrap()), false),
    ] {
        let home = tempfile::tempdir().unwrap();
        let project = tempfile::tempdir().unwrap();
        let data_dir = if use_xdg {
            xdg.path().to_path_buf()
        } else {
            home.path().join(".local/share")
        };
        let skill_dir = data_dir.join("anolisa/skills/raw-install-probe");
        std::fs::create_dir_all(&skill_dir).unwrap();
        std::fs::write(
            skill_dir.join("SKILL.md"),
            "---\nname: raw-install-probe\ndescription: raw user install\n---\nRaw skill body.",
        )
        .unwrap();
        let env: Vec<_> = data_home
            .map(|value| ("XDG_DATA_HOME", value))
            .into_iter()
            .collect();
        let response = run_registry_request_with_args_and_env(
            "skills",
            "list",
            Value::Null,
            home.path(),
            Some(project.path()),
            &[],
            &env,
        );
        assert_eq!(response["success"], true);
        let skill = response["data"]
            .as_array()
            .unwrap()
            .iter()
            .find(|skill| skill["name"] == "raw-install-probe")
            .unwrap_or_else(|| panic!("raw skill missing for XDG_DATA_HOME={data_home:?}"));
        assert_eq!(skill["level"], "user");
    }
}

#[test]
fn registry_skills_discovers_custom_system_prefix() {
    let binary = binary_path();
    let prefix = tempfile::tempdir_in(binary.parent().unwrap()).unwrap();
    let home = tempfile::tempdir().unwrap();
    for (data_root, description) in [
        ("usr/local/share/anolisa", "raw"),
        ("usr/share/anolisa", "package"),
    ] {
        let skill = prefix.path().join(data_root).join("skills/prefix-probe");
        std::fs::create_dir_all(&skill).unwrap();
        std::fs::write(
            skill.join("SKILL.md"),
            format!("---\nname: prefix-probe\ndescription: {description}\n---\nBody."),
        )
        .unwrap();
    }
    for (runtime, data_root) in [
        (
            "usr/local/libexec/anolisa/cosh-ng",
            "usr/local/share/anolisa",
        ),
        ("usr/libexec/anolisa/cosh-ng", "usr/share/anolisa"),
    ] {
        let executable = prefix.path().join(runtime).join("cosh-core");
        std::fs::create_dir_all(executable.parent().unwrap()).unwrap();
        // Relocate without opening the executable for writing during parallel spawns.
        std::fs::hard_link(&binary, &executable).unwrap();
        for recorded in [false, true] {
            if recorded {
                std::fs::write(
                    executable.parent().unwrap().join("resources.conf"),
                    format!(
                        "profile=system\nskill_dir={}\n",
                        prefix.path().join(data_root).join("skills").display(),
                    ),
                )
                .unwrap();
            }
            let mut command = Command::new(&executable);
            command
                .arg("--registry")
                .env_clear()
                .env("HOME", home.path())
                .current_dir(home.path())
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped());
            let response = registry_command_response(
                command,
                serde_json::json!({
                    "type": "registry_request", "request_id": "prefix-probe",
                    "domain": "skills", "action": "list", "params": null,
                }),
            );
            assert_eq!(response["success"], true);
            let skill = response["data"]
                .as_array()
                .unwrap()
                .iter()
                .find(|skill| skill["name"] == "prefix-probe")
                .unwrap_or_else(|| panic!("skill missing for runtime {runtime}"));
            assert_eq!(skill["level"], "system");
            assert_eq!(
                skill["description"], "raw",
                "{runtime}, recorded={recorded}"
            );
        }
    }
}

#[test]
fn registry_discovers_installed_resource_paths() {
    let binary = binary_path();
    let root = tempfile::tempdir_in(binary.parent().unwrap()).unwrap();
    let executable = root.path().join("cosh-core");
    std::fs::hard_link(&binary, &executable).unwrap();
    let skills = root.path().join("custom resources/skills");
    let extensions = root.path().join("custom resources/extensions");
    let skill = skills.join("layout-probe");
    let extension = extensions.join("layout.extension");
    std::fs::create_dir_all(&skill).unwrap();
    std::fs::create_dir_all(&extension).unwrap();
    std::fs::write(
        skill.join("SKILL.md"),
        "---\nname: layout-probe\ndescription: installed layout\n---\nBody.",
    )
    .unwrap();
    std::fs::write(
        extension.join("cosh-extension.json"),
        r#"{"schemaVersion":1,"name":"layout.extension","version":"1.0.0",
            "compatibility":{"cosh":">=0.12.0"}}"#,
    )
    .unwrap();

    for (profile, extension_source) in [("system", "system"), ("user", "legacy")] {
        let home = tempfile::tempdir().unwrap();
        std::fs::write(
            root.path().join("resources.conf"),
            format!(
                "profile={profile}\nskill_dir={}\nextension_dir={}\n",
                skills.display(),
                extensions.display(),
            ),
        )
        .unwrap();
        for (domain, name, field, expected) in [
            ("skills", "layout-probe", "level", profile),
            ("extensions", "layout.extension", "source", extension_source),
        ] {
            let mut command = Command::new(&executable);
            command
                .arg("--registry")
                .env_clear()
                .env("HOME", home.path())
                .env("XDG_DATA_DIRS", root.path().join("unused"))
                .current_dir(home.path())
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped());
            let response = registry_command_response(
                command,
                serde_json::json!({
                    "type": "registry_request", "request_id": "layout-probe",
                    "domain": domain, "action": "list", "params": null,
                }),
            );
            assert_eq!(response["success"], true, "{response}");
            let item = response["data"]
                .as_array()
                .unwrap()
                .iter()
                .find(|item| item["name"] == name)
                .unwrap_or_else(|| panic!("{domain} missing for {profile}: {response}"));
            assert_eq!(item[field], expected, "{response}");
            if domain == "extensions" {
                assert_eq!(item["available_sources"], serde_json::json!([expected]));
            }
        }
    }
}

#[test]
fn registry_hooks_list_returns_success() {
    let resp = run_registry_request("hooks", "list", Value::Null);
    assert_eq!(resp["type"], "registry_response");
    assert_eq!(resp["request_id"], "test-1");
    assert_eq!(resp["success"], true);
    assert!(resp["data"].is_array(), "data should be array: {resp}");
}

#[test]
fn registry_hooks_corrupt_state_fails_closed() {
    let home = tempfile::tempdir().expect("temp home");
    let extension = home.path().join(".copilot-shell/extensions/example.hooked");
    std::fs::create_dir_all(&extension).unwrap();
    std::fs::write(
        extension.join("cosh-extension.json"),
        r#"{
            "name": "example.hooked",
            "version": "1.0.0",
            "hooks": {
                "PreToolUse": [{
                    "hooks": [{
                        "type": "command",
                        "command": "echo ok",
                        "name": "guard-x"
                    }]
                }]
            }
        }"#,
    )
    .unwrap();

    let disabled = run_registry_request_with_context(
        "hooks",
        "disable",
        serde_json::json!({"name": "guard-x"}),
        home.path(),
        None,
    );
    assert_eq!(disabled["success"], true, "{disabled}");

    let listed = run_registry_request_with_context("hooks", "list", Value::Null, home.path(), None);
    let guard = listed["data"]
        .as_array()
        .expect("hooks list data should be array")
        .iter()
        .find(|item| item["name"] == "guard-x")
        .expect("guard-x should be listed");
    assert_eq!(guard["disabled"], true, "{listed}");

    let corrupt = "{broken";
    let state_path = home.path().join(".copilot-shell/states/hooks.json");
    assert!(state_path.is_file(), "disable should persist hooks.json");
    std::fs::write(&state_path, corrupt).unwrap();

    // A corrupt hooks.json must not be reported as an empty disabled set.
    let corrupted =
        run_registry_request_with_context("hooks", "list", Value::Null, home.path(), None);
    assert_eq!(corrupted["success"], false, "{corrupted}");
    assert!(corrupted["data"].is_null(), "{corrupted}");
    let error = corrupted["error"].as_str().expect("error must be set");
    assert!(
        error.contains("corrupt"),
        "error should diagnose corruption: {error}"
    );

    // Enable must fail instead of silently rewriting the corrupt file and
    // re-enabling the disabled hook.
    let enabled = run_registry_request_with_context(
        "hooks",
        "enable",
        serde_json::json!({"name": "guard-x"}),
        home.path(),
        None,
    );
    assert_eq!(enabled["success"], false, "{enabled}");
    assert!(
        enabled["error"]
            .as_str()
            .unwrap_or("")
            .contains("hooks.json"),
        "{enabled}"
    );
    assert_eq!(
        std::fs::read_to_string(&state_path).unwrap(),
        corrupt,
        "corrupt state file must not be overwritten"
    );
}

#[test]
fn registry_hooks_unreadable_state_is_not_reported_as_corrupt() {
    let home = tempfile::tempdir().expect("temp home");
    let extension = home.path().join(".copilot-shell/extensions/example.hooked");
    std::fs::create_dir_all(&extension).unwrap();
    std::fs::write(
        extension.join("cosh-extension.json"),
        r#"{
            "name": "example.hooked",
            "version": "1.0.0",
            "hooks": {
                "PreToolUse": [{
                    "hooks": [{
                        "type": "command",
                        "command": "echo ok",
                        "name": "guard-x"
                    }]
                }]
            }
        }"#,
    )
    .unwrap();

    // A directory where hooks.json belongs fails before any parsing; its
    // contents are unknown, so it must not be called corrupt.
    let state_path = home.path().join(".copilot-shell/states/hooks.json");
    std::fs::create_dir_all(&state_path).unwrap();

    let resp = run_registry_request_with_context("hooks", "list", Value::Null, home.path(), None);
    assert_eq!(resp["success"], false, "{resp}");
    assert!(resp["data"].is_null(), "{resp}");
    let error = resp["error"].as_str().expect("error must be set");
    assert!(
        error.contains("cannot be read"),
        "error should name the failure: {error}"
    );
    assert!(
        !error.contains("corrupt"),
        "unreadable is not corrupt: {error}"
    );
    assert!(
        state_path.is_dir(),
        "list must leave the state path untouched"
    );
}

#[test]
fn registry_auth_state_merges_user_auth_with_project_preferences() {
    let home = tempfile::tempdir().expect("temp home");
    let project = tempfile::tempdir().expect("temp project");
    let home_config_dir = home.path().join(".copilot-shell");
    let project_config_dir = project.path().join(".copilot-shell");
    std::fs::create_dir_all(&home_config_dir).unwrap();
    std::fs::create_dir_all(&project_config_dir).unwrap();
    std::fs::write(
        home_config_dir.join("config.toml"),
        r#"
[ai]
active_provider = "user-dashscope"

[ai.providers.user-dashscope]
type = "dashscope"
api_key = "sk-user"
model = "user-model"
"#,
    )
    .unwrap();
    std::fs::write(
        project_config_dir.join("config.toml"),
        r#"
[ai]
active_provider = "project-provider"
active_model = "project-model"

[ai.providers.project-provider]
type = "dashscope"
api_key = "sk-project"
"#,
    )
    .unwrap();

    let resp = run_registry_request_with_context(
        "auth",
        "state",
        Value::Null,
        home.path(),
        Some(project.path()),
    );
    assert_eq!(resp["type"], "registry_response");
    assert_eq!(resp["success"], true);
    assert_eq!(resp["data"]["active_provider"], "user-dashscope");

    let saved = resp["data"]["saved_providers"].as_array().unwrap();
    assert_eq!(saved.len(), 1, "project provider must be ignored: {resp}");
    assert_eq!(saved[0]["provider_id"], "user-dashscope");
    assert_eq!(saved[0]["api_key_len"], 7);
    assert_eq!(saved[0]["model"], "user-model");
}

#[test]
fn registry_auth_configure_writes_home_config_only() {
    let home = tempfile::tempdir().expect("temp home");
    let project = tempfile::tempdir().expect("temp project");
    let home_config_dir = home.path().join(".copilot-shell");
    let project_config_dir = project.path().join(".copilot-shell");
    std::fs::create_dir_all(&home_config_dir).unwrap();
    std::fs::create_dir_all(&project_config_dir).unwrap();
    let project_config_path = project_config_dir.join("config.toml");
    std::fs::write(
        &project_config_path,
        r#"
[ai]
active_model = "project-model"

[ai.providers.project-provider]
type = "dashscope"
api_key = "sk-project"
"#,
    )
    .unwrap();

    let (base_url, server) = model_server();
    let resp = run_registry_request_with_context(
        "auth",
        "configure",
        serde_json::json!({
            "provider_id": "home-provider",
            "provider_type": "openai_compat",
            "values": {
                "base_url": base_url,
                "api_key": "sk-home",
                "model": "home-model"
            }
        }),
        home.path(),
        Some(project.path()),
    );
    server.join().unwrap();
    assert_eq!(resp["success"], true);

    let home_config = std::fs::read_to_string(home_config_dir.join("config.toml")).unwrap();
    let project_config = std::fs::read_to_string(project_config_path).unwrap();

    assert!(home_config.contains("[ai.providers.home-provider]"));
    assert!(home_config.contains("api_key = \"sk-home\""));
    assert!(!home_config.contains("project-model"));
    assert!(!home_config.contains("project-provider"));
    assert!(project_config.contains("project-model"));
    assert!(project_config.contains("sk-project"));
}

#[test]
fn registry_auth_configure_rejects_invalid_base_url_without_writing_config() {
    let home = tempfile::tempdir().expect("temp home");
    let config_path = home.path().join(".copilot-shell/config.toml");

    let response = run_registry_request_with_context(
        "auth",
        "configure",
        serde_json::json!({
            "provider_id": "bad-url",
            "provider_type": "openai_compat",
            "values": {
                "base_url": "error-testhttps://api.example.com/v1",
                "api_key": "sk-test",
                "model": "qwen-test"
            }
        }),
        home.path(),
        None,
    );

    assert_eq!(response["success"], false);
    assert!(
        response["error"]
            .as_str()
            .is_some_and(|error| error.contains("invalid base_url")),
        "{response}"
    );
    assert!(!config_path.exists());
}

#[test]
fn registry_auth_preflight_rejection_is_classified_without_writing_config() {
    for (status, expected_code) in [(401, "invalid_credentials"), (403, "permission_denied")] {
        let home = tempfile::tempdir().expect("temp home");
        let config_path = home.path().join(".copilot-shell/config.toml");
        let (base_url, server) = rejecting_model_server(status);
        let response = run_registry_request_with_context(
            "auth",
            "configure",
            serde_json::json!({
                "provider_id": "rejected-provider",
                "provider_type": "dashscope",
                "values": {
                    "base_url": base_url,
                    "api_key": "sk-not-logged",
                    "model": "home-model"
                }
            }),
            home.path(),
            None,
        );
        server.join().unwrap();

        assert_eq!(response["success"], false, "{response}");
        assert_eq!(response["data"]["error_code"], expected_code, "{response}");
        assert!(!config_path.exists());
        assert!(!response.to_string().contains("sk-not-logged"));
    }
}

#[test]
fn registry_auth_rejects_missing_aliyun_role_without_writing_config() {
    for saved_profile in [true, false] {
        let home = tempfile::tempdir().expect("temp home");
        let config_path = home.path().join(".copilot-shell/config.toml");
        let (sysom_endpoint, server) =
            aliyun_response_server(r#"{"code":"Success","data":{"role_exist":false}}"#);
        let original_config =
            format!("[ai.providers.sysom-not-ready]\nsysom_endpoint = \"{sysom_endpoint}\"\n");
        let env = if saved_profile {
            std::fs::create_dir_all(config_path.parent().unwrap()).unwrap();
            std::fs::write(&config_path, &original_config).unwrap();
            vec![]
        } else {
            assert!(!config_path.exists());
            vec![("COSH_SYSOM_ENDPOINT", sysom_endpoint.as_str())]
        };
        let response = run_registry_request_with_args_and_env(
            "auth",
            "configure",
            serde_json::json!({
                "provider_id": "sysom-not-ready",
                "provider_type": "aliyun",
                "values": {
                    "base_url": "http://127.0.0.1:1/unused-openai/v1",
                    "access_key_id": "test-access-key",
                    "access_key_secret": "test-secret",
                    "model": "qwen-test"
                }
            }),
            home.path(),
            None,
            &[],
            &env,
        );
        server.join().unwrap();

        assert_eq!(response["success"], false, "{response}");
        assert_eq!(response["data"]["error_code"], "service_not_ready");
        if saved_profile {
            assert_eq!(
                std::fs::read(&config_path).unwrap(),
                original_config.as_bytes()
            );
        } else {
            assert!(!config_path.exists());
        }
        assert!(!response.to_string().contains("test-access-key"));
        assert!(!response.to_string().contains("test-secret"));
    }
}

#[test]
fn registry_auth_rejects_unusable_aliyun_model_without_writing_config() {
    let home = tempfile::tempdir().expect("temp home");
    let config_path = home.path().join(".copilot-shell/config.toml");
    let (sysom_endpoint, server) =
        aliyun_copilot_rejection_server(400, r#"{"Code":"ModelNotFound"}"#);
    let original_config =
        format!("[ai.providers.sysom-bad-model]\nsysom_endpoint = \"{sysom_endpoint}\"\n");
    std::fs::create_dir_all(config_path.parent().unwrap()).unwrap();
    std::fs::write(&config_path, &original_config).unwrap();
    let response = run_registry_request_with_context(
        "auth",
        "configure",
        serde_json::json!({
            "provider_id": "sysom-bad-model",
            "provider_type": "aliyun",
            "values": {
                "base_url": "http://127.0.0.1:1/unused-openai/v1",
                "access_key_id": "test-access-key",
                "access_key_secret": "test-secret",
                "model": "definitely-not-a-real-sysom-model"
            }
        }),
        home.path(),
        None,
    );
    server.join().unwrap();

    assert_eq!(response["success"], false, "{response}");
    assert_eq!(response["data"]["error_code"], "model_unavailable");
    assert_eq!(
        std::fs::read(&config_path).unwrap(),
        original_config.as_bytes()
    );
    assert!(!response.to_string().contains("test-access-key"));
    assert!(!response.to_string().contains("test-secret"));
}

#[test]
fn registry_auth_activate_clears_a_stale_model() {
    let home = tempfile::tempdir().expect("temp home");
    let home_config_dir = home.path().join(".copilot-shell");
    std::fs::create_dir_all(&home_config_dir).unwrap();
    let config_path = home_config_dir.join("config.toml");
    std::fs::write(
        &config_path,
        r#"
[ai]
active_provider = "old-provider"
active_model = "old-model"

[ai.providers.old-provider]
type = "dashscope"
api_key = "sk-old"
model = "old-model"

[ai.providers.no-model]
type = "dashscope"
api_key = "sk-new"
"#,
    )
    .unwrap();

    let response = run_registry_request_with_context(
        "auth",
        "activate",
        serde_json::json!({ "provider_id": "no-model" }),
        home.path(),
        None,
    );

    assert_eq!(response["success"], true, "{response}");
    assert_eq!(response["data"]["active_provider"], "no-model");
    let persisted = std::fs::read_to_string(config_path).unwrap();
    assert!(persisted.contains("active_provider = \"no-model\""));
    assert!(!persisted.contains("active_model = \"old-model\""));
}

#[test]
fn registry_auth_delete_removes_user_provider_and_credentials() {
    let home = tempfile::tempdir().expect("temp home");
    let home_config_dir = home.path().join(".copilot-shell");
    std::fs::create_dir_all(&home_config_dir).unwrap();
    let config_path = home_config_dir.join("config.toml");
    std::fs::write(
        &config_path,
        r#"
[ai]
active_provider = "remove-me"
active_model = "delete-model"

[ai.providers.keep-me]
type = "dashscope"
api_key = "sk-keep"

[ai.providers.remove-me]
type = "openai"
api_key = "sk-remove"
model = "remove-model"
"#,
    )
    .unwrap();

    let response = run_registry_request_with_context(
        "auth",
        "delete",
        serde_json::json!({ "provider_id": "remove-me" }),
        home.path(),
        None,
    );

    assert_eq!(response["success"], true);
    assert_eq!(response["data"]["deleted_provider"], "remove-me");
    assert!(response["data"]["active_provider"].is_null());

    let persisted = std::fs::read_to_string(&config_path).unwrap();
    assert!(!persisted.contains("[ai.providers.remove-me]"));
    assert!(!persisted.contains("sk-remove"));
    assert!(!persisted.contains("active_model = \"delete-model\""));
    assert!(persisted.contains("[ai.providers.keep-me]"));
    assert!(persisted.contains("sk-keep"));
}

#[test]
fn registry_unknown_domain_returns_error() {
    let resp = run_registry_request("unknown_domain", "list", Value::Null);
    assert_eq!(resp["type"], "registry_response");
    assert_eq!(resp["success"], false);
    assert!(resp["error"].as_str().unwrap().contains("unknown domain"));
}

#[test]
fn registry_unsupported_action_returns_error() {
    let resp = run_registry_request("extensions", "invalid_action", Value::Null);
    assert_eq!(resp["type"], "registry_response");
    assert_eq!(resp["success"], false);
    assert!(resp["error"]
        .as_str()
        .unwrap()
        .contains("unsupported action"));
}

#[test]
fn registry_extensions_detail_nonexistent_returns_error() {
    let params = serde_json::json!({ "name": "nonexistent-extension-xyz" });
    let resp = run_registry_request("extensions", "detail", params);
    assert_eq!(resp["success"], false);
    assert!(resp["error"].as_str().unwrap().contains("not found"));
}

#[test]
fn registry_skills_detail_nonexistent_returns_error() {
    let params = serde_json::json!({ "name": "nonexistent-skill-xyz" });
    let resp = run_registry_request("skills", "detail", params);
    assert_eq!(resp["success"], false);
    assert!(resp["error"].as_str().unwrap().contains("not found"));
}
