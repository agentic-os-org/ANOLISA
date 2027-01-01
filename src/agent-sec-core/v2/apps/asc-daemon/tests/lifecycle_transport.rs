//! Transport timeout/disconnection must not bypass the shared terminal lifecycle.
use std::sync::{Arc, Mutex, mpsc};
use std::time::Duration;

use asc_action_runtime::{
    ActionRuntime, AuditProjector, CapabilityExecutor, Diagnostic, DiagnosticSink,
    ExecutionControl, Finalizer, SecurityEventSink, TelemetrySink, TelemetryStatus, WarmupStatus,
};
use asc_action_types::{
    ActionId, ActionOutcome, AuditProjection, CodeScanRequest, PromptScanRequest,
    PromptScanWarmupRequest,
};
use asc_daemon::{BootstrapConfig, serve};
use asc_daemon_core::{ActionService, RootManagedPrincipalPolicy};
use asc_daemon_handler::{DaemonDispatcher, JsonRejectionEncoder};
use asc_daemon_service::ShutdownToken;
use asc_pap::PapService;
use asc_policy_repository_sqlite::SqlitePolicyRepository;
use asc_security_events::SecurityEvent;
use asc_telemetry::TelemetryRecord;
use serde_json::{Map, json};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixStream;
use tokio::sync::{Notify, oneshot};

struct ControlledExecutor {
    entered: Mutex<Option<oneshot::Sender<()>>>,
    release: Mutex<mpsc::Receiver<()>>,
}
impl CapabilityExecutor for ControlledExecutor {
    type Request = CodeScanRequest;
    fn execute(&self, _: &ExecutionControl, _: &CodeScanRequest) -> ActionOutcome {
        self.run()
    }
}
impl ControlledExecutor {
    fn run(&self) -> ActionOutcome {
        self.entered
            .lock()
            .unwrap()
            .take()
            .unwrap()
            .send(())
            .unwrap();
        self.release
            .lock()
            .unwrap()
            .recv_timeout(Duration::from_secs(5))
            .unwrap();
        ActionOutcome {
            success: true,
            exit_code: 0,
            error: None,
            error_type: String::new(),
            data: json!({"ok":true,"verdict":"pass"})
                .as_object()
                .unwrap()
                .clone(),
        }
    }
}
struct ControlledSkillExecutor(ControlledExecutor);
impl CapabilityExecutor for ControlledSkillExecutor {
    type Request = asc_action_types::SkillSecRequest;
    fn execute(&self, _: &ExecutionControl, _: &Self::Request) -> ActionOutcome {
        self.0.run()
    }
}
struct Projector;
impl AuditProjector for Projector {
    type Request = CodeScanRequest;
    fn project(&self, _: &CodeScanRequest, outcome: &ActionOutcome) -> AuditProjection {
        AuditProjection::Completed {
            request: Map::new(),
            result: outcome.data.clone(),
            failure: None,
        }
    }
}
// The scenario drives `action.code_scan` only; the prompt-scan registration
// just has to satisfy the service's constructor.
struct UnusedPromptScan;
impl CapabilityExecutor for UnusedPromptScan {
    type Request = PromptScanRequest;
    fn execute(&self, _: &ExecutionControl, _: &PromptScanRequest) -> ActionOutcome {
        unreachable!("the lifecycle scenario never calls action.prompt_scan")
    }
}
struct UnusedPromptScanProjector;
impl AuditProjector for UnusedPromptScanProjector {
    type Request = PromptScanRequest;
    fn project(&self, _: &PromptScanRequest, outcome: &ActionOutcome) -> AuditProjection {
        AuditProjection::Completed {
            request: Map::new(),
            result: outcome.data.clone(),
            failure: None,
        }
    }
}
// The warmup registration likewise just satisfies the service's constructor.
struct UnusedWarmup;
impl asc_action_runtime::CapabilityWarmup for UnusedWarmup {
    type Request = PromptScanWarmupRequest;
    fn warmup(&self, _: &PromptScanWarmupRequest) -> WarmupStatus {
        unreachable!("the lifecycle scenario never calls action.prompt_scan.warmup")
    }
}
#[derive(Default)]
struct Outputs {
    audit: Mutex<Vec<SecurityEvent>>,
    telemetry: Mutex<Vec<TelemetryRecord>>,
    completed: Notify,
}
impl SecurityEventSink for Outputs {
    fn write(&self, event: &SecurityEvent) {
        self.audit.lock().unwrap().push(event.clone());
    }
}
impl TelemetrySink for Outputs {
    fn write(&self, record: &TelemetryRecord) -> TelemetryStatus {
        self.telemetry.lock().unwrap().push(record.clone());
        self.completed.notify_one();
        TelemetryStatus::Written
    }
}
impl DiagnosticSink for Outputs {
    fn record(&self, _: &Diagnostic) {}
}

#[derive(Clone, Copy)]
enum Scenario {
    Timeout,
    AgentSightTimeout,
    Disconnect,
    Shutdown,
}

fn controlled_actions(
    skill_sec: bool,
    executor: ControlledExecutor,
    finalizer: Finalizer,
) -> ActionService {
    if skill_sec {
        ActionService::new(
            ActionRuntime::new(
                ActionId::CodeScan,
                asc_capability_code_scan::CodeScanExecutor::default(),
                asc_capability_code_scan::CodeScanAuditProjector,
                finalizer.clone(),
            ),
            ActionRuntime::new(
                ActionId::PiiScan,
                asc_capability_pii_scan::PiiScanExecutor::new(Arc::new(
                    asc_capability_pii_scan::PiiRuleSet::builtin().unwrap(),
                )),
                asc_capability_pii_scan::PiiAuditProjector,
                asc_action_runtime::testing::discarding_finalizer(),
            ),
            ActionRuntime::new(
                ActionId::PromptScan,
                UnusedPromptScan,
                UnusedPromptScanProjector,
                asc_action_runtime::testing::discarding_finalizer(),
            ),
            UnusedWarmup,
        )
        .with_skill_sec(ActionRuntime::new(
            ActionId::SkillSec,
            ControlledSkillExecutor(executor),
            asc_capability_skill_sec::executor::SkillSecAuditProjector,
            finalizer,
        ))
    } else {
        ActionService::new(
            ActionRuntime::new(ActionId::CodeScan, executor, Projector, finalizer),
            ActionRuntime::new(
                ActionId::PiiScan,
                asc_capability_pii_scan::PiiScanExecutor::new(Arc::new(
                    asc_capability_pii_scan::PiiRuleSet::builtin().unwrap(),
                )),
                asc_capability_pii_scan::PiiAuditProjector,
                asc_action_runtime::testing::discarding_finalizer(),
            ),
            ActionRuntime::new(
                ActionId::PromptScan,
                UnusedPromptScan,
                UnusedPromptScanProjector,
                asc_action_runtime::testing::discarding_finalizer(),
            ),
            UnusedWarmup,
        )
    }
}

async fn scenario(kind: Scenario, skill_sec: bool) {
    let dir = tempfile::tempdir().unwrap();
    let socket = dir.path().join("daemon.sock");
    let output = Arc::new(Outputs::default());
    let (entered_tx, entered_rx) = oneshot::channel();
    let (release_tx, release_rx) = mpsc::channel();
    let executor = ControlledExecutor {
        entered: Mutex::new(Some(entered_tx)),
        release: Mutex::new(release_rx),
    };
    let finalizer = Finalizer::new(output.clone(), output.clone(), output.clone());
    let actions = controlled_actions(skill_sec, executor, finalizer);
    let dispatcher = DaemonDispatcher::new(
        PapService::new(Arc::new(SqlitePolicyRepository::temporary().unwrap())),
        Arc::new(RootManagedPrincipalPolicy::default()),
        Arc::new(actions),
    );
    let dispatcher = Arc::new(asc_daemon::skillfs::SkillFsDispatcher::new(
        dispatcher, None,
    ));
    let shutdown = ShutdownToken::new();
    let service_shutdown = shutdown.clone();
    let mut config = BootstrapConfig::new(&socket);
    config.service.dispatch_timeout = if matches!(kind, Scenario::Timeout) {
        Duration::from_millis(100)
    } else {
        Duration::from_secs(5)
    };
    let service = tokio::spawn(serve(
        config,
        dispatcher,
        Arc::new(JsonRejectionEncoder),
        service_shutdown,
    ));
    let mut stream = tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            if let Ok(stream) = UnixStream::connect(&socket).await {
                break stream;
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .unwrap();
    let mut payload = if skill_sec {
        json!({"method":"action.skill_sec","params":{"command":"list-scanners", "timeoutMs": if matches!(kind, Scenario::Timeout) {100} else {5000}}})
    } else {
        json!({"method":"action.code_scan","params":{"code":"echo hi","language":"bash"}})
    };
    if matches!(kind, Scenario::AgentSightTimeout) {
        payload["caller"] = json!("agentsight");
        payload["timeout_ms"] = json!(250);
    }
    stream
        .write_all(format!("{payload}\n").as_bytes())
        .await
        .unwrap();
    tokio::time::timeout(Duration::from_secs(5), entered_rx)
        .await
        .unwrap()
        .unwrap();
    assert!(output.audit.lock().unwrap().is_empty());
    let mut line = String::new();
    match kind {
        Scenario::Timeout | Scenario::AgentSightTimeout => {
            tokio::time::timeout(
                Duration::from_secs(2),
                BufReader::new(stream).read_line(&mut line),
            )
            .await
            .unwrap()
            .unwrap();
        }
        Scenario::Disconnect => drop(stream),
        Scenario::Shutdown => {
            shutdown.request();
            assert!(!service.is_finished());
            drop(stream);
        }
    }
    release_tx.send(()).unwrap();
    tokio::time::timeout(Duration::from_secs(5), output.completed.notified())
        .await
        .unwrap();
    shutdown.request();
    tokio::time::timeout(Duration::from_secs(5), service)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert_eq!(output.audit.lock().unwrap().len(), 1);
    assert_eq!(output.telemetry.lock().unwrap().len(), 1);
    if matches!(kind, Scenario::Timeout | Scenario::AgentSightTimeout) {
        assert_timeout_envelope(kind, &line);
    }
}

fn assert_timeout_envelope(kind: Scenario, line: &str) {
    let response: serde_json::Value = serde_json::from_str(line).unwrap();
    if matches!(kind, Scenario::AgentSightTimeout) {
        assert_eq!(response["error"]["code"], "timeout", "{response}");
        uuid::Uuid::parse_str(response["request_id"].as_str().unwrap()).unwrap();
        assert_eq!(
            response,
            json!({
                "request_id":response["request_id"], "ok":false, "data":{}, "stdout":"",
                "stderr":"request dispatch deadline expired", "exit_code":1,
                "error":{"code":"timeout","message":"request dispatch deadline expired"}
            })
        );
    } else {
        assert_eq!(response["error"]["code"], "deadline_exceeded");
        assert!(response["requestId"].is_string());
        assert!(response.get("request_id").is_none());
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn agentsight_dispatch_timeout_uses_the_legacy_envelope() {
    scenario(Scenario::AgentSightTimeout, false).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn timeout_does_not_suppress_eventual_finalization() {
    scenario(Scenario::Timeout, false).await;
    scenario(Scenario::Timeout, true).await;
}
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn disconnected_caller_does_not_suppress_finalization() {
    scenario(Scenario::Disconnect, false).await;
    scenario(Scenario::Disconnect, true).await;
}
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn graceful_drain_allows_inflight_finalization() {
    scenario(Scenario::Shutdown, false).await;
    scenario(Scenario::Shutdown, true).await;
}
