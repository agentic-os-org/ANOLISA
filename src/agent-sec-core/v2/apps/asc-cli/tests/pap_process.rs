use std::collections::BTreeMap;
use std::ffi::OsString;
use std::path::Path;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use asc_daemon::{BootstrapConfig, serve};
use asc_daemon_core::{PeerCredentials, PrincipalPolicy, PrincipalRole};
use asc_daemon_handler::{DaemonDispatcher, JsonRejectionEncoder};
use asc_daemon_service::{
    DispatchError, DispatchRequest, RequestDispatcher, ResponseDisposition, ShutdownToken,
};
use asc_pap::PapService;
use asc_policy_repository_sqlite::SqlitePolicyRepository;

use serde_json::{Value, json};
use uuid::Uuid;

mod common;

struct TestPolicy(PrincipalRole);
impl PrincipalPolicy for TestPolicy {
    fn role_for(&self, _peer: PeerCredentials) -> PrincipalRole {
        self.0
    }
}

struct RecordingDispatcher {
    inner: Arc<dyn RequestDispatcher>,
    requests: Arc<Mutex<Vec<Value>>>,
}
impl RequestDispatcher for RecordingDispatcher {
    fn is_administrator(&self, peer: asc_daemon_service::PeerCredentials) -> bool {
        self.inner.is_administrator(peer)
    }

    fn dispatch(
        &self,
        request: DispatchRequest,
        response: &mut dyn std::io::Write,
    ) -> Result<ResponseDisposition, DispatchError> {
        self.requests
            .lock()
            .unwrap()
            .push(serde_json::from_slice(&request.payload).unwrap());
        self.inner.dispatch(request, response)
    }
}

async fn start(
    socket: &Path,
    role: PrincipalRole,
) -> (
    ShutdownToken,
    tokio::task::JoinHandle<()>,
    Arc<Mutex<Vec<Value>>>,
) {
    let repository = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let application = PapService::new(repository);
    let registry = Arc::new(asc_daemon::ScopeDiscoveryRegistry::new(Arc::new(
        application.clone(),
    )));
    let application = application.with_scope_discovery(registry);
    let inner = Arc::new(DaemonDispatcher::new(
        application,
        Arc::new(TestPolicy(role)),
        asc_daemon::scan_application(
            asc_action_runtime::testing::discarding_finalizer(),
            Arc::new(asc_capability_pii_scan::PiiRuleSet::builtin().unwrap()),
        ),
    ));
    let requests = Arc::new(Mutex::new(Vec::new()));
    let dispatcher = Arc::new(RecordingDispatcher {
        inner,
        requests: Arc::clone(&requests),
    });
    let config = BootstrapConfig::new(socket);
    let shutdown = ShutdownToken::new();
    let service_shutdown = shutdown.clone();
    let task = tokio::spawn(async move {
        serve(
            config,
            dispatcher,
            Arc::new(JsonRejectionEncoder),
            service_shutdown,
        )
        .await
        .unwrap();
    });
    // Binding publishes the socket file slightly before the listener starts
    // accepting, so waiting for the path to exist can hand back an endpoint that
    // still refuses connections. Probing with a real connect is what makes the
    // readiness signal trustworthy; the probe closes immediately.
    tokio::time::timeout(Duration::from_secs(2), async {
        loop {
            if let Ok(probe) = tokio::net::UnixStream::connect(socket).await {
                drop(probe);
                return;
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .unwrap();
    (shutdown, task, requests)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn real_cli_processes_execute_the_complete_frozen_pap_crud_scenario() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let (shutdown, task, requests) = start(&socket, PrincipalRole::PolicyAdministrator).await;
    let fixture: Value = serde_json::from_str(common::SCENARIO).unwrap();
    let mut variables = BTreeMap::new();
    let mut expected_requests = Vec::new();
    for step in fixture["steps"].as_array().unwrap() {
        let request = common::expand(&step["request"], &fixture["objects"], &variables);
        let args = common::args_for(&request, &directory.0, &socket);
        let output = tokio::task::spawn_blocking(move || common::run(&args))
            .await
            .unwrap();
        assert!(
            output.status.success(),
            "{}: {}",
            step["name"],
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(output.stderr.is_empty());
        let result: Value = serde_json::from_slice(&output.stdout).unwrap();
        let wrapper = json!({"result":result});
        for capture in step["captures"].as_array().unwrap() {
            let value = wrapper
                .pointer(capture["pointer"].as_str().unwrap())
                .unwrap()
                .clone();
            Uuid::parse_str(value.as_str().unwrap()).unwrap();
            assert!(
                variables
                    .insert(capture["name"].as_str().unwrap().to_owned(), value)
                    .is_none()
            );
        }
        assert_eq!(
            result,
            common::expand(
                &step["expectedResponse"]["result"],
                &fixture["objects"],
                &variables
            ),
            "{}",
            step["name"]
        );
        expected_requests.push(request);
    }
    let actual: Vec<_> = requests
        .lock()
        .unwrap()
        .iter()
        .cloned()
        .map(|mut request| {
            let carrier: asc_daemon_protocol::TraceCarrierV1 = serde_json::from_value(
                request
                    .as_object_mut()
                    .unwrap()
                    .remove("traceContext")
                    .expect("CLI must propagate its SDK context"),
            )
            .unwrap();
            assert_eq!(carrier.version, 1);
            assert_eq!(carrier.traceparent.as_ref().unwrap().len(), 55);
            request
        })
        .collect();
    assert_eq!(actual, expected_requests);
    let request = json!({"method":"policy.templates.get","params":{"id":variables["policy_id"],"revision":2}});
    let args = common::args_for(&request, &directory.0, &socket);
    let output = tokio::task::spawn_blocking(move || common::run(&args))
        .await
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    let error: Value = serde_json::from_slice(&output.stderr).unwrap();
    assert_eq!(error["error"]["code"], "not_found");
    Uuid::parse_str(error["requestId"].as_str().unwrap()).unwrap();
    shutdown.request();
    task.await.unwrap();
    assert!(!socket.exists());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cedar_cli_create_update_query_and_rejection_use_the_existing_pap_entrypoints() {
    async fn call(
        socket: &Path,
        directory: &Path,
        method: &str,
        params: Value,
    ) -> std::process::Output {
        let args = common::args_for(&json!({"method":method,"params":params}), directory, socket);
        tokio::task::spawn_blocking(move || common::run(&args))
            .await
            .unwrap()
    }

    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let (shutdown, task, _) = start(&socket, PrincipalRole::PolicyAdministrator).await;
    let mut source = json!({
        "language":"cedar", "content":{
            "schema":{"schemaId":"seccore.system","revision":3},
            "text":"// Original text.\nforbid(principal, action == SecCore::Action::\"file.write\", resource);"
        }
    });
    let output = call(
        &socket,
        &directory.0,
        "policy.templates.create",
        json!({"policyName":"cedar","template":source}),
    )
    .await;
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let created: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(created["template"], source);
    assert_eq!(created["revision"], 1);
    source["content"]["text"] =
        json!("forbid(principal, action == SecCore::Action::\"file.read\", resource);");
    let output = call(
        &socket,
        &directory.0,
        "policy.templates.update",
        json!({"policyId":created["policyId"],"policyName":"cedar","template":source}),
    )
    .await;
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let updated: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(updated["template"], source);
    assert_eq!(updated["revision"], 2);

    for (method, mut params) in [
        (
            "policy.templates.create",
            json!({"policyName":"invalid","template":source}),
        ),
        (
            "policy.templates.update",
            json!({"policyId":created["policyId"],"policyName":"invalid","template":source}),
        ),
    ] {
        params["template"]["content"]["text"] = json!("not a Cedar policy");
        let output = call(&socket, &directory.0, method, params).await;
        assert_eq!(output.status.code(), Some(1));
        let error: Value = serde_json::from_slice(&output.stderr).unwrap();
        assert_eq!(error["error"]["code"], "invalid_argument");
        let message = error["error"]["message"].as_str().unwrap();
        assert!(
            message.contains("syntax") && message.contains("bytes"),
            "{message}"
        );
    }
    let output = call(
        &socket,
        &directory.0,
        "policy.templates.get",
        json!({"id":created["policyId"],"revision":2}),
    )
    .await;
    assert!(output.status.success());
    assert_eq!(
        serde_json::from_slice::<Value>(&output.stdout).unwrap(),
        updated
    );
    let output = call(
        &socket,
        &directory.0,
        "policy.templates.list",
        json!({"limit":100,"offset":0}),
    )
    .await;
    assert!(output.status.success());
    let listed: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(listed["items"], json!([updated]));
    assert_eq!(listed["total"], 1);
    shutdown.request();
    task.await.unwrap();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn real_cli_processes_code_scan_through_the_daemon() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let (shutdown, task, requests) = start(&socket, PrincipalRole::LocalUser).await;
    let scan_args = vec![
        OsString::from("--socket"),
        socket.into_os_string(),
        OsString::from("scan-code"),
        OsString::from("--code"),
        OsString::from("rm -rf /tmp/test"),
    ];
    let output = tokio::task::spawn_blocking(move || common::run(&scan_args))
        .await
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(output.stderr.is_empty());
    let result: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result["ok"], true);
    assert_eq!(result["verdict"], "warn");
    assert_eq!(result["language"], "bash");
    let mut actual = requests.lock().unwrap().clone();
    let carrier: asc_daemon_protocol::TraceCarrierV1 = serde_json::from_value(
        actual[0]
            .as_object_mut()
            .unwrap()
            .remove("traceContext")
            .unwrap(),
    )
    .unwrap();
    assert_eq!(carrier.version, 1);
    assert_eq!(carrier.traceparent.as_ref().unwrap().len(), 55);
    assert_eq!(
        actual,
        vec![json!({
            "method": "action.code_scan",
            "params": {
                "code": "rm -rf /tmp/test",
                "language": "bash",
                "rules": null,
                "mode": "regex"
            }
        })]
    );

    let bad_language = vec![
        OsString::from("--socket"),
        directory.0.join("daemon.sock").into_os_string(),
        OsString::from("scan-code"),
        OsString::from("--code"),
        OsString::from("puts 1"),
        OsString::from("--language"),
        OsString::from("ruby"),
    ];
    let output = tokio::task::spawn_blocking(move || common::run(&bad_language))
        .await
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    assert_eq!(output.stderr, b"scan error: unsupported language: ruby\n");

    let empty = vec![
        OsString::from("--socket"),
        directory.0.join("daemon.sock").into_os_string(),
        OsString::from("scan-code"),
    ];
    let output = tokio::task::spawn_blocking(move || common::run(&empty))
        .await
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    assert_eq!(
        output.stderr,
        b"Error: a code source is required (use --code '<source>', --code-file <path>, or --stdin)\n"
    );
    assert_eq!(requests.lock().unwrap().len(), 2);

    shutdown.request();
    task.await.unwrap();
}

/// Builds a Python source of at least `minimum` bytes with a hit on the first
/// line, so a truncated tail cannot mask a delivery failure.
fn padded_python_source(prefix: &str, minimum: usize) -> String {
    const FILLER: &str = "value = evaluate(expression)\nprint(result)\ntotal = sum(items)\n";
    let mut code = String::from(prefix);
    while code.len() < minimum {
        code.push_str(FILLER);
    }
    code
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn large_source_reaches_the_daemon_through_a_non_argv_channel() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let (shutdown, task, requests) = start(&socket, PrincipalRole::LocalUser).await;
    // The 520819-byte source from the reported E2BIG reproduction: no single
    // argv entry can carry it, so only the file/stdin channels can deliver it.
    let code = padded_python_source("pickle.loads(blob)\n", 520_819);
    assert!(
        code.len() > 128 * 1024,
        "fixture must exceed MAX_ARG_STRLEN"
    );

    let file = directory.0.join("big.py");
    std::fs::write(&file, &code).unwrap();
    let file_args = vec![
        OsString::from("--socket"),
        socket.clone().into_os_string(),
        OsString::from("--timeout-ms"),
        OsString::from("30000"),
        OsString::from("scan-code"),
        OsString::from("--code-file"),
        file.into_os_string(),
        OsString::from("--language"),
        OsString::from("python"),
    ];
    let output = tokio::task::spawn_blocking(move || common::run(&file_args))
        .await
        .unwrap();
    // The scanner may still return an engine-size error for this payload; this
    // test covers the CLI channel, so it only requires that the CLI reached the
    // daemon and rendered a parseable result rather than dying on argv.
    assert!(
        output.stderr.is_empty(),
        "status={:?} stdout={} stderr={}",
        output.status.code(),
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice::<Value>(&output.stdout).expect("daemon result on stdout");

    let stdin_args = vec![
        OsString::from("--socket"),
        socket.into_os_string(),
        OsString::from("--timeout-ms"),
        OsString::from("30000"),
        OsString::from("scan-code"),
        OsString::from("--stdin"),
        OsString::from("--language"),
        OsString::from("python"),
    ];
    let input = code.clone().into_bytes();
    let output = tokio::task::spawn_blocking(move || common::run_with_stdin(&stdin_args, &input))
        .await
        .unwrap();
    assert!(
        output.stderr.is_empty(),
        "status={:?} stdout={} stderr={}",
        output.status.code(),
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice::<Value>(&output.stdout).expect("daemon result on stdout");

    // Both channels delivered every byte: a truncation at any limit would
    // leave the daemon with a shorter code value than the caller supplied.
    let captured = requests.lock().unwrap().clone();
    assert_eq!(captured.len(), 2, "each scan sends exactly one request");
    for request in &captured {
        let delivered = request["params"]["code"].as_str().unwrap();
        assert_eq!(delivered.len(), code.len());
        assert_eq!(delivered, code);
    }

    shutdown.request();
    task.await.unwrap();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_source_over_the_argv_limit_preserves_its_hit() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let (shutdown, task, _) = start(&socket, PrincipalRole::LocalUser).await;
    // Above MAX_ARG_STRLEN yet scanned as one comment line, so the first-line
    // hit must survive end to end through the new channel.
    let code = format!("pickle.loads(blob)\n# {}\n", "a".repeat(150_000));
    assert!(code.len() > 128 * 1024);
    let file = directory.0.join("hit.py");
    std::fs::write(&file, &code).unwrap();

    let args = vec![
        OsString::from("--socket"),
        socket.into_os_string(),
        OsString::from("scan-code"),
        OsString::from("--code-file"),
        file.into_os_string(),
        OsString::from("--language"),
        OsString::from("python"),
    ];
    let output = tokio::task::spawn_blocking(move || common::run(&args))
        .await
        .unwrap();
    assert!(
        output.status.success(),
        "status={:?} stdout={} stderr={}",
        output.status.code(),
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(output.stderr.is_empty());
    let result: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result["ok"], true);
    assert_eq!(result["verdict"], "warn");
    assert!(
        result["findings"]
            .as_array()
            .unwrap()
            .iter()
            .any(|finding| finding["rule_id"] == "py-unsafe-deserialization"),
        "the hit must survive a source larger than the argv limit: {result}"
    );

    shutdown.request();
    task.await.unwrap();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn unauthorized_cli_cannot_read_or_modify_any_pap_resource() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let (shutdown, task, _) = start(&socket, PrincipalRole::LocalUser).await;
    let methods: Value = serde_json::from_str(common::METHODS).unwrap();
    for row in methods.as_array().unwrap() {
        let args = common::args_for(row, &directory.0, &socket);
        let output = tokio::task::spawn_blocking(move || common::run(&args))
            .await
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        let error: Value = serde_json::from_slice(&output.stderr).unwrap();
        assert_eq!(error["error"]["code"], "permission_denied");
        assert!(!error["error"]["message"].as_str().unwrap().is_empty());
        Uuid::parse_str(error["requestId"].as_str().unwrap()).unwrap();
    }
    shutdown.request();
    task.await.unwrap();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn domain_validation_and_pagination_are_owned_by_the_daemon() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let (shutdown, task, requests) = start(&socket, PrincipalRole::PolicyAdministrator).await;
    let request = json!({"method":"policy.templates.create","params":{"policyName":"", "template":{"specVersion": "0.1", "rules": [{"effect": "block", "category": "file", "action": "write", "target": {"type": "file", "path": "/work"}, "where": {"operation": {"eq": "delete"}}}]}}});
    let args = common::args_for(&request, &directory.0, &socket);
    let output = tokio::task::spawn_blocking(move || common::run(&args))
        .await
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    assert_eq!(
        serde_json::from_slice::<Value>(&output.stderr).unwrap()["error"]["code"],
        "invalid_argument"
    );
    let create_policy = json!({"method":"policy.templates.create","params":{"policyName":"test", "template":{"specVersion": "0.1", "rules": [{"effect": "block", "category": "file", "action": "write", "target": {"type": "file", "path": "/work"}, "where": {"operation": {"eq": "delete"}}}]}}});
    for _ in 0..3 {
        let args = common::args_for(&create_policy, &directory.0, &socket);
        assert!(
            tokio::task::spawn_blocking(move || common::run(&args))
                .await
                .unwrap()
                .status
                .success()
        );
    }
    let request = json!({"method":"policy.templates.list","params":{"limit":1,"offset":1}});
    let args = common::args_for(&request, &directory.0, &socket);
    let output = tokio::task::spawn_blocking(move || common::run(&args))
        .await
        .unwrap();
    assert!(output.status.success());
    let result: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result["total"], 3);
    assert_eq!(result["items"].as_array().unwrap().len(), 1);
    assert_eq!(
        requests.lock().unwrap().len(),
        5,
        "CLI must not auto-page or perform hidden reads"
    );
    shutdown.request();
    task.await.unwrap();
}

#[test]
fn failed_binding_queries_preserve_cli_stdout_and_success_exit_status() {
    use std::io::{BufRead, BufReader, Write};
    use std::os::unix::net::UnixListener;

    let cases: Vec<Value> = serde_json::from_str(include_str!(
        "../../../fixtures/reconciliation/admission-wire.json"
    ))
    .unwrap();
    let methods: Value = serde_json::from_str(common::METHODS).unwrap();
    for case in cases {
        {
            let operation = "get";
            let directory = common::Directory::new();
            let socket = directory.0.join("result.sock");
            let listener = UnixListener::bind(&socket).unwrap();
            let binding = case["binding"].clone();
            let method = format!("policy.bindings.{operation}");
            let expected_method = method.clone();
            let server = std::thread::spawn(move || {
                let (mut stream, _) = listener.accept().unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(5)))
                    .unwrap();
                let mut request = String::new();
                BufReader::new(&stream).read_line(&mut request).unwrap();
                assert_eq!(
                    serde_json::from_str::<Value>(&request).unwrap()["method"],
                    expected_method
                );
                writeln!(
                    stream,
                    "{}",
                    json!({"requestId":"10000000-0000-4000-8000-000000000001", "result":binding})
                )
                .unwrap();
            });
            let row = methods
                .as_array()
                .unwrap()
                .iter()
                .find(|row| row["method"] == method)
                .unwrap();
            let output = std::process::Command::new(env!("CARGO_BIN_EXE_agent-sec-cli"))
                .args(common::args_for(row, &directory.0, &socket))
                .output()
                .unwrap();
            server.join().unwrap();
            assert_eq!(output.status.code(), Some(0));
            assert!(output.stderr.is_empty());
            assert_eq!(
                serde_json::from_slice::<Value>(&output.stdout).unwrap(),
                case["binding"]
            );
        }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn pii_cli_uses_common_context_envelope_and_keeps_params_trace_free() {
    let directory = common::Directory::new();
    let socket = directory.0.join("daemon.sock");
    let (shutdown, task, requests) = start(&socket, PrincipalRole::LocalUser).await;
    let native = json!({
        "version": 1,
        "traceparent": "00-11111111111111111111111111111111-2222222222222222-01",
        "baggage": "agentsec.run.id=inherited-run"
    })
    .to_string();
    let legacy = json!({
        "traceId": " opaque-label ", "sessionId": " session ",
        "agentName": " codex ", "uid": 424_242, "unknown": "PRIVATE_UNKNOWN"
    })
    .to_string();
    let args: Vec<OsString> = [
        "--trace-context",
        &legacy,
        "--otel-context",
        &native,
        "--socket",
        socket.to_str().unwrap(),
        "scan-pii",
        "--text",
        "--otel-context",
    ]
    .into_iter()
    .map(Into::into)
    .collect();
    let output = tokio::task::spawn_blocking(move || common::run(&args))
        .await
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        serde_json::from_slice::<Value>(&output.stdout).unwrap()["verdict"],
        "pass"
    );
    {
        let wire = requests.lock().unwrap();
        assert_eq!(wire.len(), 1);
        assert_eq!(wire[0]["method"], "action.pii_scan");
        assert_eq!(wire[0]["params"]["text"], "--otel-context");
        assert!(wire[0]["params"].get("traceContext").is_none());
        let carrier = &wire[0]["traceContext"];
        assert_eq!(carrier["version"], 1);
        assert!(
            carrier["traceparent"]
                .as_str()
                .unwrap()
                .starts_with("00-11111111111111111111111111111111-")
        );
        assert_ne!(
            carrier["traceparent"],
            "00-11111111111111111111111111111111-2222222222222222-01"
        );
        let baggage = carrier["baggage"].as_str().unwrap();
        for field in [
            "agentsec.session.id=session",
            "agentsec.agent.name=codex",
            "agentsec.run.id=inherited-run",
        ] {
            assert!(baggage.split(',').any(|item| item == field), "{baggage}");
        }
        assert_eq!(wire[0]["compatibility"]["traceId"], "opaque-label");
        assert!(!wire[0].to_string().contains("PRIVATE_UNKNOWN"));
        assert!(!wire[0].to_string().contains("424242"));
    }
    shutdown.request();
    task.await.unwrap();
}
