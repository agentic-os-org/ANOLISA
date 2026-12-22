//! End-to-end `action.code_scan` over a real Unix socket.
//!
//! Proves the wiring the unit tests cannot: that the method is registered, that
//! a non-administrator local peer is authorized to call it, and that the
//! capability's `ScanResult` reaches the caller as the method result. PAP is
//! reused only to satisfy the dispatcher's application port; these tests never
//! administer policy.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use asc_action_runtime::{
    Diagnostic, DiagnosticSink, Finalizer, SecurityEventSink, TelemetrySink, TelemetryStatus,
};
use asc_security_events::SecurityEvent;
use asc_telemetry::TelemetryRecord;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use asc_daemon::{BootstrapConfig, serve};
use asc_daemon_core::{PeerCredentials, PrincipalPolicy, PrincipalRole};
use asc_daemon_handler::{DaemonDispatcher, JsonRejectionEncoder};
use asc_pap::PapService;
use asc_policy_repository_sqlite::SqlitePolicyRepository;

use serde_json::{Value, json};
use tokio::net::UnixStream;

mod support;

static DIRECTORY_ID: AtomicU64 = AtomicU64::new(0);

/// A principal policy that assigns one fixed role to every peer.
#[derive(Clone, Copy)]
struct FixedRolePolicy(PrincipalRole);

impl PrincipalPolicy for FixedRolePolicy {
    fn role_for(&self, _peer: PeerCredentials) -> PrincipalRole {
        self.0
    }
}

#[derive(Default)]
struct Outputs {
    audit: Mutex<Vec<SecurityEvent>>,
    telemetry: Mutex<Vec<TelemetryRecord>>,
}
impl SecurityEventSink for Outputs {
    fn write(&self, event: &SecurityEvent) {
        self.audit.lock().unwrap().push(event.clone());
    }
}
impl TelemetrySink for Outputs {
    fn write(&self, record: &TelemetryRecord) -> TelemetryStatus {
        self.telemetry.lock().unwrap().push(record.clone());
        TelemetryStatus::Written
    }
}
impl DiagnosticSink for Outputs {
    fn record(&self, _: &Diagnostic) {}
}

struct RunningDaemon {
    output: Arc<Outputs>,
    directory: PathBuf,
    socket_path: PathBuf,
    shutdown: asc_daemon_service::ShutdownToken,
    task: tokio::task::JoinHandle<()>,
}

impl RunningDaemon {
    async fn start(role: PrincipalRole) -> Self {
        let directory = std::env::temp_dir().join(format!(
            "asc-daemon-code-scan-{}-{}",
            std::process::id(),
            DIRECTORY_ID.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir(&directory).unwrap();
        let socket_path = directory.join("daemon.sock");
        let application = PapService::new(Arc::new(SqlitePolicyRepository::temporary().unwrap()));
        let output = Arc::new(Outputs::default());
        let dispatcher = Arc::new(DaemonDispatcher::new(
            application,
            Arc::new(FixedRolePolicy(role)),
            asc_daemon::scan_application(
                Finalizer::new(output.clone(), output.clone(), output.clone()),
                Arc::new(asc_capability_pii_scan::PiiRuleSet::builtin().unwrap()),
            ),
        ));
        let shutdown = asc_daemon_service::ShutdownToken::new();
        let service_shutdown = shutdown.clone();
        let mut config = BootstrapConfig::new(&socket_path);
        config.service.request_read_timeout = Duration::from_millis(50);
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
        wait_for_socket(&socket_path).await;
        Self {
            output,
            directory,
            socket_path,
            shutdown,
            task,
        }
    }

    async fn stop(self) {
        self.shutdown.request();
        self.task.await.unwrap();
        std::fs::remove_dir(self.directory).unwrap();
    }
}

async fn wait_for_socket(path: &Path) {
    tokio::time::timeout(Duration::from_secs(2), async {
        loop {
            if let Ok(probe) = UnixStream::connect(path).await {
                drop(probe);
                return;
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .expect("daemon should accept connections on its socket");
}

fn assert_pii_terminal_events(output: &Outputs) {
    let audit = output.audit.lock().unwrap();
    let telemetry = output.telemetry.lock().unwrap();
    assert_eq!(audit.len(), 5);
    assert_eq!(telemetry.len(), 5);
    for (index, event) in audit.iter().enumerate() {
        assert_eq!(event.uid, rustix::process::getuid().as_raw());
        assert_eq!(event.pid, std::process::id());
        assert_eq!(event.trace_id, "trace");
        assert_eq!(event.session_id.as_deref(), Some("session"));
        let serialized = serde_json::to_string(event).unwrap();
        assert!(!serialized.contains("PRIVATE"));
        assert!(!serialized.contains("alice@company.cn"));
        if index == 0 {
            assert_eq!(event.details["request"]["agent_name"], "codex");
        }
        if index > 0 {
            assert_eq!(event.details["request"], json!({}));
            assert_eq!(event.details["error_type"], "invalid_parameters");
        }
        let scalar = serde_json::to_value(&telemetry[index]).unwrap();
        assert_eq!(scalar["component.agent_name"], "codex");
        assert_eq!(scalar["seccore.event_type"], "pii_scan");
        assert_eq!(
            scalar["seccore.result"],
            if index == 0 { "succeeded" } else { "failed" }
        );
        if index == 0 {
            assert_eq!(scalar["seccore.verdict"], "warn");
            assert!(scalar["seccore.elapsed_ms"].is_number());
        } else {
            assert!(scalar.get("seccore.verdict").is_none());
            assert_eq!(scalar["seccore.error_type"], "invalid_parameters");
        }
        for forbidden in [
            "PRIVATE",
            "alice@company.cn",
            "findings",
            "redacted_text",
            "raw_evidence",
            "session",
            "trace",
        ] {
            assert!(!scalar.to_string().contains(forbidden));
        }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn pii_scan_finalizes_safe_outputs_with_peer_identity_and_business_trace() {
    let daemon = RunningDaemon::start(PrincipalRole::LocalUser).await;
    let trace = json!({"version":1,
        "traceparent":"00-11111111111111111111111111111111-2222222222222222-01",
        "baggage":"agentsec.session.id=session,agentsec.agent.name=codex,uid=424242,pid=424242"
    });
    let compatibility = json!({"version":1,"traceId":" trace "});
    let response = support::request_json(
        &daemon.socket_path,
        &json!({"method": "action.pii_scan", "traceContext":trace,"compatibility":compatibility,"params": {
            "text": "PRIVATE_INPUT alice@company.cn", "rawEvidence":true,
            "redactOutput":true
        }}),
    )
    .await;
    assert_eq!(response["result"]["verdict"], "warn", "{response}");
    assert!(
        response["result"]["redacted_text"]
            .as_str()
            .unwrap()
            .contains("PRIVATE_INPUT")
    );
    for (extra, error) in [
        (json!({"unknown":"PRIVATE_PARAMETER"}), "invalid_request"),
        (json!({"source":7}), "invalid_request"),
        (json!({"maxBytes":0}), "invalid_argument"),
        (
            json!({"traceContext":{"traceId":"PRIVATE_OLD_TRACE"}}),
            "invalid_request",
        ),
    ] {
        let mut params = json!({"text":"PRIVATE_INPUT"});
        params
            .as_object_mut()
            .unwrap()
            .extend(extra.as_object().unwrap().clone());
        let response = support::request_json(
            &daemon.socket_path,
            &json!({"method":"action.pii_scan","traceContext":trace,"compatibility":compatibility,"params":params}),
        )
        .await;
        assert_eq!(response["error"]["code"], error, "{response}");
        assert!(!response.to_string().contains("PRIVATE"));
    }
    for (method, error) in [
        ("policy.templates.list", "permission_denied"),
        ("action.unknown", "unknown_method"),
    ] {
        let response =
            support::request_json(&daemon.socket_path, &json!({"method":method,"params":{}})).await;
        assert_eq!(response["error"]["code"], error);
    }
    // Documented wire defaults: JSON null text and an unknown source label normalize.
    assert_pii_terminal_events(&daemon.output);
    let response = support::request_json(
        &daemon.socket_path,
        &json!({"method":"action.pii_scan","traceContext":trace,"compatibility":compatibility,
            "params":{"text":null,"source":"PRIVATE_SOURCE"}}),
    )
    .await;
    assert_eq!(response["result"]["verdict"], "pass", "{response}");
    assert_eq!(response["result"]["summary"]["source"], "unknown");
    assert_eq!(response["result"]["summary"]["bytes_scanned"], 0);
    assert!(!response.to_string().contains("PRIVATE"));
    // The following request has no carrier and must not inherit the prior caller's context.
    let response = support::request_json(
        &daemon.socket_path,
        &json!({"method":"action.pii_scan", "params":{"text":""}}),
    )
    .await;
    assert_eq!(response["result"]["verdict"], "pass");
    {
        let events = daemon.output.audit.lock().unwrap();
        assert_eq!(events.len(), 7);
        assert_eq!(events[5].trace_id, "trace");
        assert_eq!(events[5].details["request"]["source"], "unknown");
        assert!(
            !serde_json::to_string(&events[5])
                .unwrap()
                .contains("PRIVATE")
        );
        assert!(events[6].trace_id.is_empty());
        assert!(events[6].session_id.is_none());
        assert!(events[6].details["request"].get("agent_name").is_none());
    }
    daemon.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_local_user_scans_dangerous_bash_and_receives_the_verdict() {
    // The role is LocalUser, not PolicyAdministrator: reaching a scan result at
    // all is what proves the method's LocalUser access policy, since every PAP
    // method denies this same peer.
    let daemon = RunningDaemon::start(PrincipalRole::LocalUser).await;
    for (code, language) in [
        ("rm -rf /tmp/test", "bash"),
        (r#"rm -rf /tmp/test; python3 -c "print(1)""#, "python"),
        (r#"python3 -c "print(1)" && rm -rf /tmp/test"#, "python"),
        (r#"rm -rf /tmp/test; bash -c "echo hi""#, "bash"),
    ] {
        let response = support::request_json(
            &daemon.socket_path,
            &json!({
                "method": "action.code_scan",
                "params": {"code": code, "language": "bash"}
            }),
        )
        .await;
        let result = &response["result"];
        assert_eq!(result["ok"], json!(true), "unexpected response {response}");
        assert_eq!(result["verdict"], json!("warn"), "{code}: {response}");
        assert_eq!(result["language"], json!(language));
        assert!(
            result["findings"]
                .as_array()
                .is_some_and(|findings| findings
                    .iter()
                    .any(|finding| finding["rule_id"] == "shell-recursive-delete")),
            "expected recursive-delete finding: {response}"
        );
    }
    daemon.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn python_keyword_command_arguments_reuse_bash_findings() {
    let daemon = RunningDaemon::start(PrincipalRole::LocalUser).await;
    let bash = support::request_json(
        &daemon.socket_path,
        &json!({
            "method": "action.code_scan",
            "params": {"code": "rm -rf /tmp/test", "language": "bash"}
        }),
    )
    .await;
    for (code, language) in [
        (
            r#"subprocess.Popen(args="rm -rf /tmp/test", shell=True)"#,
            "python",
        ),
        (
            r#"subprocess.Popen(shell=True, args="rm -rf /tmp/test")"#,
            "python",
        ),
        (
            r#"subprocess.run(shell=True, args="rm -rf /tmp/test")"#,
            "python",
        ),
        (
            r#"python3 -c 'subprocess.Popen(args="rm -rf /tmp/test", shell=True)'"#,
            "bash",
        ),
        (
            r#"python3 -c 'subprocess.run(shell=True, args="rm -rf /tmp/test")'"#,
            "bash",
        ),
    ] {
        let python = support::request_json(
            &daemon.socket_path,
            &json!({
                "method": "action.code_scan",
                "params": {"code": code, "language": language}
            }),
        )
        .await;

        assert_eq!(python["result"]["ok"], json!(true), "{python}");
        assert_eq!(python["result"]["verdict"], bash["result"]["verdict"]);
        assert_eq!(python["result"]["findings"], bash["result"]["findings"]);
        assert_eq!(python["result"]["language"], json!("python"));
    }
    daemon.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn dotted_action_alias_is_not_registered() {
    let daemon = RunningDaemon::start(PrincipalRole::LocalUser).await;
    let response = support::request_json(
        &daemon.socket_path,
        &json!({
            "method": "action.code.scan",
            "params": {"code": "echo hello", "language": "bash"}
        }),
    )
    .await;
    assert_eq!(
        response["error"]["code"],
        json!("unknown_method"),
        "{response}"
    );
    daemon.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn inline_python_in_bash_is_reported_as_python() {
    let daemon = RunningDaemon::start(PrincipalRole::LocalUser).await;
    let response = support::request_json(
        &daemon.socket_path,
        &json!({
            "method": "action.code_scan",
            "params": {
                "code": r#"python3 -c "import os; os.system('rm -rf /')""#,
                "language": "bash"
            }
        }),
    )
    .await;
    assert_eq!(
        response["result"]["language"],
        json!("python"),
        "{response}"
    );
    daemon.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_unsupported_language_is_rejected_as_invalid_argument() {
    let daemon = RunningDaemon::start(PrincipalRole::LocalUser).await;
    let response = support::request_json(
        &daemon.socket_path,
        &json!({
            "method": "action.code_scan",
            "params": {"code": "puts 1", "language": "ruby"}
        }),
    )
    .await;
    assert_eq!(
        response["error"]["code"],
        json!("invalid_argument"),
        "{response}"
    );
    assert!(response.get("result").is_none());
    daemon.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn malformed_parameters_are_rejected_as_invalid_request() {
    let daemon = RunningDaemon::start(PrincipalRole::LocalUser).await;
    for params in [
        json!({"code": "echo hello", "language": "bash", "extra": true}),
        json!({"code": 42, "language": "bash"}),
    ] {
        let response = support::request_json(
            &daemon.socket_path,
            &json!({"method": "action.code_scan", "params": params}),
        )
        .await;
        assert_eq!(
            response["error"]["code"],
            json!("invalid_request"),
            "{response}"
        );
        assert!(response.get("result").is_none());
    }
    daemon.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn omitted_code_and_language_use_the_documented_wire_defaults() {
    let daemon = RunningDaemon::start(PrincipalRole::LocalUser).await;
    let bash = support::request_json(
        &daemon.socket_path,
        &json!({
            "method": "action.code_scan",
            "params": {"code": "rm -rf /tmp/test", "language": "bash"}
        }),
    )
    .await;
    let defaulted = support::request_json(
        &daemon.socket_path,
        &json!({
            "method": "action.code_scan",
            "params": {"code": "rm -rf /tmp/test"}
        }),
    )
    .await;
    assert_eq!(defaulted["result"]["ok"], json!(true), "{defaulted}");
    assert_eq!(defaulted["result"]["verdict"], json!("warn"), "{defaulted}");
    assert_eq!(
        defaulted["result"]["language"],
        json!("bash"),
        "{defaulted}"
    );
    assert_eq!(
        defaulted["result"]["findings"], bash["result"]["findings"],
        "{defaulted}"
    );
    assert_eq!(
        defaulted["result"]["summary"], bash["result"]["summary"],
        "{defaulted}"
    );

    let empty = support::request_json(
        &daemon.socket_path,
        &json!({"method": "action.code_scan", "params": {}}),
    )
    .await;
    assert_eq!(empty["result"]["ok"], json!(false), "{empty}");
    assert_eq!(empty["result"]["verdict"], json!("error"), "{empty}");
    assert_eq!(empty["result"]["language"], json!("bash"), "{empty}");
    assert_eq!(
        empty["result"]["summary"],
        json!("scan error: empty input code"),
        "{empty}"
    );
    daemon.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn llm_mode_rejects_blank_input_before_model_lookup() {
    // This is intentionally independent of the host's Ollama state. V1 rejects
    // blank input before selecting its LLM engine, and the daemon must preserve
    // that response at the public socket boundary.
    let daemon = RunningDaemon::start(PrincipalRole::LocalUser).await;
    let response = support::request_json(
        &daemon.socket_path,
        &json!({
            "method": "action.code_scan",
            "params": {"code": " \n\t", "language": "bash", "mode": "llm"}
        }),
    )
    .await;
    assert_eq!(response["result"]["ok"], json!(false), "{response}");
    assert_eq!(response["result"]["verdict"], json!("error"), "{response}");
    assert_eq!(
        response["result"]["summary"],
        json!("scan error: empty input code"),
        "{response}"
    );
    assert_eq!(response["result"]["elapsed_ms"], json!(0), "{response}");
    daemon.stop().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_result_carries_the_full_v1_field_contract() {
    let daemon = RunningDaemon::start(PrincipalRole::LocalUser).await;
    let response = support::request_json(
        &daemon.socket_path,
        &json!({
            "method": "action.code_scan",
            "params": {"code": "echo hello", "language": "bash"}
        }),
    )
    .await;
    let Value::Object(result) = response["result"].clone() else {
        panic!("scan result is not an object: {response}");
    };
    // The parsed value re-sorts keys, so this asserts the field *set*, not its
    // order; the wire byte order is pinned by the capability crate's own
    // serialization test. Every V1 field must be present and named identically.
    let mut keys: Vec<&str> = result.keys().map(String::as_str).collect();
    keys.sort_unstable();
    assert_eq!(
        keys,
        [
            "elapsed_ms",
            "engine_version",
            "findings",
            "language",
            "ok",
            "summary",
            "verdict",
        ],
        "scan result fields diverged from the V1 contract"
    );
    assert_ne!(result["engine_version"], json!("unknown"));
    assert!(
        result["engine_version"]
            .as_str()
            .is_some_and(|v| !v.is_empty())
    );
    daemon.stop().await;
}
