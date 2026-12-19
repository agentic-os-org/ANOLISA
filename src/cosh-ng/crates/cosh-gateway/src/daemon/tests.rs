use std::collections::VecDeque;
use std::io::Cursor;
use std::os::unix::fs::DirBuilderExt;
use std::sync::atomic::AtomicUsize;
use std::sync::{Arc, Mutex};
use std::time::Instant;

use cosh_gateway_contracts::common::{
    BoundedName, BoundedOpaque, BoundedText, IdempotencyKey, RuntimeBindingRef, MAX_TEXT_BYTES,
};
use cosh_gateway_contracts::error::{ContractError, ErrorCategory};
use cosh_gateway_contracts::external::{ExternalRef, ExternalRefKind};
use cosh_gateway_contracts::ids::{AgentSessionId, RuntimeBindingId, RuntimeInstanceId};
use cosh_gateway_contracts::runtime::{
    RuntimeInputSelections, RuntimePermissionDecision, RuntimePermissionRef,
};
use cosh_gateway_contracts::task::RuntimeUpdate;
use tempfile::TempDir;

use super::*;

fn brokered_core_runtime() -> RuntimeSelector {
    RuntimeSelector {
        runtime: BoundedName::new("core").unwrap(),
        profile: Some(BoundedName::new("gateway-brokered-v1").unwrap()),
    }
}

fn acp_runtime() -> RuntimeSelector {
    RuntimeSelector {
        runtime: BoundedName::new("acp").unwrap(),
        profile: Some(BoundedName::new("codex").unwrap()),
    }
}

fn submit(key: &str) -> SubmitTask {
    SubmitTask {
        request_id: RequestId::new(),
        idempotency_key: IdempotencyKey::new(key).unwrap(),
        intent: BoundedText::new("inspect the failed service").unwrap(),
        target: GatewayCapabilityProfile::task_only_v1().governed_target(),
        runtime: brokered_core_runtime(),
    }
}

fn private_directory(root: &TempDir, name: &str) -> PathBuf {
    let path = root.path().join(name);
    let mut builder = fs::DirBuilder::new();
    builder.mode(0o700).create(&path).unwrap();
    path
}

fn private_tempdir() -> TempDir {
    let root = TempDir::new().unwrap();
    fs::set_permissions(root.path(), fs::Permissions::from_mode(0o700)).unwrap();
    root
}

fn daemon_config(socket_path: PathBuf, database_path: PathBuf) -> GatewayDaemonConfig {
    let workspace = WorkspaceRef {
        scope_digest: sha256_digest(b"cosh.gateway.test.workspace.v1"),
        display_name: None,
    };
    GatewayDaemonConfig {
        socket_path,
        database_path,
        installation_id: None,
        launch_catalog: TaskLaunchCatalog::new(
            workspace.clone(),
            LaunchReadiness::Ready,
            LaunchReadiness::unavailable(BoundedText::new("Codex is not configured").unwrap()),
            LaunchReadiness::unavailable(
                BoundedText::new("checkpoint provider is not configured").unwrap(),
            ),
        ),
    }
}

fn delegated_daemon_config(socket_path: PathBuf, database_path: PathBuf) -> GatewayDaemonConfig {
    let workspace = WorkspaceRef {
        scope_digest: sha256_digest(b"cosh.gateway.test.delegated-workspace.v1"),
        display_name: None,
    };
    GatewayDaemonConfig {
        socket_path,
        database_path,
        installation_id: None,
        launch_catalog: TaskLaunchCatalog::new(
            workspace.clone(),
            LaunchReadiness::unavailable(BoundedText::new("Core is not configured").unwrap()),
            LaunchReadiness::Ready,
            LaunchReadiness::unavailable(
                BoundedText::new("checkpoint provider is not configured").unwrap(),
            ),
        ),
    }
}

struct FakeFactory {
    polls: Option<VecDeque<RuntimePoll>>,
    started: Arc<Mutex<Vec<ScheduledRun>>>,
    cancellations: Arc<AtomicUsize>,
    ack_sabotage_path: Option<PathBuf>,
}

impl RuntimeFactory for FakeFactory {
    fn open(
        &mut self,
        run: &ScheduledRun,
    ) -> Result<StartedRuntime, cosh_gateway_contracts::error::ContractError> {
        self.started.lock().unwrap().push(run.clone());
        if let Some(path) = &self.ack_sabotage_path {
            let connection = rusqlite::Connection::open(path).unwrap();
            connection
                .execute(
                    "UPDATE outbox SET attempt=attempt+1 WHERE state='leased'",
                    [],
                )
                .unwrap();
        }
        Ok(StartedRuntime {
            binding: RuntimeBindingRef {
                binding_id: RuntimeBindingId::new(),
                task_id: run.task_id.clone(),
                run_id: run.run_id.clone(),
                agent_session_id: AgentSessionId::new(),
                runtime_instance_id: RuntimeInstanceId::new(),
                runtime_generation: run.lease_generation,
                external_session: ExternalRef {
                    kind: ExternalRefKind::AcpSession,
                    authority: BoundedName::new("test-adapter").unwrap(),
                    scope_digest: sha256_digest(b"test-runtime-session"),
                    value: BoundedOpaque::new("test-session").unwrap(),
                },
            },
            handle: Box::new(FakeHandle {
                polls: self.polls.take().unwrap_or_default(),
                cancellations: Arc::clone(&self.cancellations),
            }),
        })
    }
}

struct FakeHandle {
    polls: VecDeque<RuntimePoll>,
    cancellations: Arc<AtomicUsize>,
}

impl RuntimeHandle for FakeHandle {
    fn begin(&mut self) -> Result<(), cosh_gateway_contracts::error::ContractError> {
        Ok(())
    }

    fn poll(&mut self) -> RuntimePoll {
        self.polls.pop_front().unwrap_or(RuntimePoll::Pending)
    }

    fn shutdown(
        &mut self,
        _reason: CancelReason,
    ) -> Result<(), cosh_gateway_contracts::error::ContractError> {
        self.cancellations.fetch_add(1, Ordering::Relaxed);
        Ok(())
    }

    fn resolve_provider_permission(
        &mut self,
        _permission: &RuntimePermissionRef,
        _decision: RuntimePermissionDecision,
    ) -> Result<(), cosh_gateway_contracts::error::ContractError> {
        Ok(())
    }
}

fn fake_factory(polls: impl IntoIterator<Item = RuntimePoll>) -> (FakeFactory, Arc<AtomicUsize>) {
    let cancellations = Arc::new(AtomicUsize::new(0));
    (
        FakeFactory {
            polls: Some(polls.into_iter().collect()),
            started: Arc::new(Mutex::new(Vec::new())),
            cancellations: Arc::clone(&cancellations),
            ack_sabotage_path: None,
        },
        cancellations,
    )
}

#[test]
fn frame_is_big_endian_bounded_and_round_trips() {
    let request = GatewayRequest::Ping {
        api_version: GATEWAY_API_VERSION.to_owned(),
        request_id: RequestId::new(),
    };
    let mut wire = Vec::new();
    write_frame(&mut wire, &request).unwrap();
    let declared = u32::from_be_bytes(wire[..4].try_into().unwrap()) as usize;
    assert_eq!(declared, wire.len() - 4);
    let decoded = read_frame::<GatewayRequest>(&mut Cursor::new(wire)).unwrap();
    assert_eq!(decoded.request_id(), request.request_id());

    let mut oversized = (u32::try_from(MAX_GATEWAY_FRAME_BYTES).unwrap() + 1)
        .to_be_bytes()
        .to_vec();
    oversized.extend_from_slice(b"{}");
    assert!(matches!(
        read_frame::<GatewayRequest>(&mut Cursor::new(oversized)),
        Err(GatewayDaemonError::Protocol(_))
    ));

    let maximum_payload = "x".repeat(MAX_GATEWAY_FRAME_BYTES - 2);
    let mut maximum_frame = Vec::new();
    write_frame(&mut maximum_frame, &maximum_payload).unwrap();
    assert_eq!(
        u32::from_be_bytes(maximum_frame[..4].try_into().unwrap()) as usize,
        MAX_GATEWAY_FRAME_BYTES
    );
    assert_eq!(
        read_frame::<String>(&mut Cursor::new(maximum_frame)).unwrap(),
        maximum_payload
    );
}

#[test]
fn request_rejects_unknown_fields() {
    let request_id = RequestId::new();
    let payload = format!(
        r#"{{"command":"ping","api_version":"cosh.gateway.v1","request_id":"{request_id}","actor":"forged"}}"#
    );
    assert!(serde_json::from_str::<GatewayRequest>(&payload).is_err());

    for request in [
        GatewayRequest::Submit {
            api_version: GATEWAY_API_VERSION.to_owned(),
            request: submit("strict-submit"),
        },
        GatewayRequest::Cancel {
            api_version: GATEWAY_API_VERSION.to_owned(),
            request: CancelTask {
                request_id: RequestId::new(),
                idempotency_key: IdempotencyKey::new("strict-cancel").unwrap(),
                task_id: TaskId::new(),
                run_id: RunId::new(),
                expected_revision: None,
            },
        },
        GatewayRequest::Retry {
            api_version: GATEWAY_API_VERSION.to_owned(),
            request: RetryTask {
                request_id: RequestId::new(),
                idempotency_key: IdempotencyKey::new("strict-retry").unwrap(),
                task_id: TaskId::new(),
                previous_run_id: RunId::new(),
                expected_revision: None,
            },
        },
        GatewayRequest::AppendInput {
            api_version: GATEWAY_API_VERSION.to_owned(),
            request: AppendTaskInput {
                request_id: RequestId::new(),
                idempotency_key: IdempotencyKey::new("strict-input").unwrap(),
                task_id: TaskId::new(),
                input_request_id: InputRequestId::new(),
                response: RuntimeInputResponse::Options {
                    selections: RuntimeInputSelections::new(vec![0]).unwrap(),
                },
                expected_revision: None,
            },
        },
    ] {
        let mut value = serde_json::to_value(request).unwrap();
        value
            .as_object_mut()
            .unwrap()
            .insert("actor".to_owned(), serde_json::json!("forged"));
        assert!(serde_json::from_value::<GatewayRequest>(value).is_err());
    }
}

#[test]
fn gateway_wire_v1_matches_frozen_golden_corpus() {
    let expected: Vec<serde_json::Value> =
        serde_json::from_str(include_str!("../../tests/fixtures/gateway-wire-v1.json")).unwrap();
    let requests: Vec<GatewayRequest> = expected
        .iter()
        .cloned()
        .map(serde_json::from_value)
        .collect::<Result<_, _>>()
        .unwrap();
    let commands: Vec<&str> = expected
        .iter()
        .map(|value| value["command"].as_str().unwrap())
        .collect();
    assert_eq!(
        commands,
        [
            "ping",
            "submit",
            "get",
            "events",
            "cancel",
            "resolve_approval",
            "retry",
            "append_input",
        ]
    );

    let actual: Vec<serde_json::Value> = requests
        .iter()
        .map(serde_json::to_value)
        .collect::<Result<_, _>>()
        .unwrap();
    assert_eq!(actual, expected);
}

#[test]
fn task_bound_approval_is_an_append_only_v1_command() {
    let request = GatewayRequest::ResolveApprovalForTask {
        api_version: GATEWAY_API_VERSION.to_owned(),
        request: ResolveApprovalForTask {
            request_id: RequestId::new(),
            idempotency_key: IdempotencyKey::new("bound-approval").unwrap(),
            task_id: TaskId::new(),
            approval_id: ApprovalId::new(),
            decision: ApprovalDecision::Approve,
        },
    };
    let value = serde_json::to_value(request).unwrap();
    assert_eq!(value["command"], "resolve_approval_for_task");
    assert_eq!(value["api_version"], "cosh.gateway.v1");
    assert!(value.get("task_id").is_some());
}

#[test]
fn stable_actor_identity_depends_on_peer_uid() {
    let installation = InstallationId::new();
    let first = actor_id_for_uid(&installation, 1000).unwrap();
    assert_eq!(first, actor_id_for_uid(&installation, 1000).unwrap());
    assert_ne!(first, actor_id_for_uid(&installation, 1001).unwrap());
    assert_ne!(
        first,
        actor_id_for_uid(&InstallationId::new(), 1000).unwrap()
    );
}

#[test]
fn coordinator_replays_submit_and_hides_foreign_tasks() {
    let root = private_tempdir();
    let mut coordinator =
        TaskCoordinator::open(root.path().join("gateway.db"), Some(InstallationId::new())).unwrap();
    let owner = actor_id_for_uid(&coordinator.installation_id, 1000).unwrap();
    let request = submit("retry-key");
    let first = coordinator.submit(&owner, request.clone()).unwrap();
    let replay = coordinator.submit(&owner, request).unwrap();
    assert_eq!(first, replay);
    assert_eq!(
        coordinator.list(&owner, 64).unwrap().tasks,
        vec![first.clone()]
    );
    assert!(coordinator
        .list(
            &actor_id_for_uid(&coordinator.installation_id, 1001).unwrap(),
            64,
        )
        .unwrap()
        .tasks
        .is_empty());
    assert!(matches!(
        coordinator.get(
            &actor_id_for_uid(&coordinator.installation_id, 1001).unwrap(),
            &first.task_id
        ),
        Err(GatewayDaemonError::Store(StoreError::TaskNotFound))
    ));
}

#[test]
fn task_list_rejects_a_row_owner_diverging_from_events() {
    let root = private_tempdir();
    let database_path = root.path().join("gateway.db");
    let mut coordinator =
        TaskCoordinator::open(&database_path, Some(InstallationId::new())).unwrap();
    let owner = actor_id_for_uid(&coordinator.installation_id, 1000).unwrap();
    coordinator
        .submit(&owner, submit("list-owner-corruption"))
        .unwrap();
    let forged = actor_id_for_uid(&coordinator.installation_id, 1001).unwrap();
    rusqlite::Connection::open(&database_path)
        .unwrap()
        .execute(
            "UPDATE tasks SET owner_actor_id=?1",
            rusqlite::params![forged.as_str()],
        )
        .unwrap();
    assert!(matches!(
        coordinator.list(&forged, 64),
        Err(GatewayDaemonError::Store(StoreError::Corrupt { .. }))
    ));
}

#[test]
fn database_rejects_installation_identity_substitution() {
    let root = private_tempdir();
    let database_path = root.path().join("gateway.db");
    let installation = InstallationId::new();
    let mut coordinator =
        TaskCoordinator::open(&database_path, Some(installation.clone())).unwrap();
    assert_eq!(coordinator.installation_id, installation);
    let actor = actor_id_for_uid(&installation, 1000).unwrap();
    coordinator
        .submit(&actor, submit("migration-history"))
        .unwrap();
    drop(coordinator);

    let connection = rusqlite::Connection::open(&database_path).unwrap();
    connection
        .execute("DELETE FROM gateway_identity", [])
        .unwrap();
    drop(connection);
    let reopened = TaskCoordinator::open(&database_path, None).unwrap();
    assert_eq!(reopened.installation_id, installation);
    drop(reopened);

    let connection = rusqlite::Connection::open(&database_path).unwrap();
    connection
        .execute("DELETE FROM gateway_identity", [])
        .unwrap();
    drop(connection);
    assert!(matches!(
        TaskCoordinator::open(&database_path, Some(InstallationId::new())),
        Err(GatewayDaemonError::Store(StoreError::LedgerConflict { .. }))
    ));
}

#[test]
fn database_rejects_mixed_installation_history() {
    let root = private_tempdir();
    let database_path = root.path().join("gateway.db");
    let installation = InstallationId::new();
    let mut coordinator =
        TaskCoordinator::open(&database_path, Some(installation.clone())).unwrap();
    let actor = actor_id_for_uid(&installation, 1000).unwrap();
    coordinator.submit(&actor, submit("mixed-history")).unwrap();
    drop(coordinator);

    let connection = rusqlite::Connection::open(&database_path).unwrap();
    let payload: String = connection
        .query_row(
            "SELECT payload_json FROM task_events WHERE revision = 2",
            [],
            |row| row.get(0),
        )
        .unwrap();
    let mut payload = serde_json::from_str::<serde_json::Value>(&payload).unwrap();
    payload["header"]["correlation"]["installation_id"] =
        serde_json::Value::String(InstallationId::new().to_string());
    connection
        .execute(
            "UPDATE task_events SET payload_json = ?1 WHERE revision = 2",
            [serde_json::to_string(&payload).unwrap()],
        )
        .unwrap();
    connection
        .execute("DELETE FROM gateway_identity", [])
        .unwrap();
    drop(connection);

    assert!(matches!(
        TaskCoordinator::open(&database_path, None),
        Err(GatewayDaemonError::Store(StoreError::Corrupt { .. }))
    ));
}

#[test]
fn bind_never_unlinks_a_regular_file() {
    let root = private_tempdir();
    let socket_dir = private_directory(&root, "runtime");
    let socket_path = socket_dir.join("gateway.sock");
    fs::write(&socket_path, b"do not remove").unwrap();
    let result = GatewayDaemon::bind(daemon_config(
        socket_path.clone(),
        root.path().join("gateway.db"),
    ));
    assert!(matches!(result, Err(GatewayDaemonError::UnsafePath { .. })));
    assert_eq!(fs::read(socket_path).unwrap(), b"do not remove");
}

#[test]
fn daemon_admission_accepts_only_the_exact_brokered_core_selector() {
    let mut request = submit("brokered-core-admission");
    let admitted = brokered_core_runtime();
    request.runtime = admitted.clone();

    assert!(supported_daemon_runtime(
        GatewayCapabilityProfile::task_only_v1(),
        &admitted
    ));
    let catalog = daemon_config(
        PathBuf::from("/tmp/unused-gateway.sock"),
        PathBuf::from("/tmp/unused-gateway.db"),
    )
    .launch_catalog;
    assert!(handler::validate_submission_admission(&request, &catalog).is_ok());

    request.runtime = acp_runtime();
    assert!(!supported_daemon_runtime(
        GatewayCapabilityProfile::task_only_v1(),
        &request.runtime
    ));
    assert!(matches!(
        handler::validate_submission_admission(&request, &catalog),
        Err(GatewayDaemonError::Protocol(_))
    ));
}

#[test]
fn task_handler_has_no_execution_or_persistence_dependencies() {
    let source = include_str!("handler.rs");
    for forbidden in [
        "crate::storage",
        "storage::",
        "scheduler::",
        "crate::runtime",
        "runtime::",
        "std::process",
        "process::",
        "pty::",
        "ExecutionTarget",
        "Pty",
        "PTY",
    ] {
        assert!(
            !source.contains(forbidden),
            "Task transport handler imports forbidden boundary {forbidden}"
        );
    }
}

#[test]
fn bind_accepts_an_acp_only_launch_catalog() {
    let root = private_tempdir();
    let socket_dir = private_directory(&root, "runtime");
    let socket_path = socket_dir.join("gateway.sock");
    let database_path = root.path().join("gateway.db");
    let config = delegated_daemon_config(socket_path.clone(), database_path.clone());

    let result = GatewayDaemon::bind(config);

    assert!(result.is_ok());
    assert!(socket_path.exists());
    assert!(database_path.exists());
}

#[test]
fn bind_accepts_the_exact_brokered_core_selector() {
    let root = private_tempdir();
    let socket_dir = private_directory(&root, "runtime");
    let socket_path = socket_dir.join("gateway.sock");
    let database_path = root.path().join("gateway.db");

    let daemon = GatewayDaemon::bind(daemon_config(socket_path.clone(), database_path.clone()))
        .expect("the exact brokered Core selector must be admitted");

    assert!(socket_path.exists());
    assert!(database_path.exists());
    drop(daemon);
    assert!(!socket_path.exists());
}

#[test]
fn bind_accepts_the_exact_delegated_acp_selector() {
    let root = private_tempdir();
    let socket_dir = private_directory(&root, "runtime");
    let socket_path = socket_dir.join("gateway.sock");
    let database_path = root.path().join("gateway.db");

    let daemon = GatewayDaemon::bind(delegated_daemon_config(
        socket_path.clone(),
        database_path.clone(),
    ))
    .expect("the exact delegated ACP selector must be admitted");

    assert!(socket_path.exists());
    assert!(database_path.exists());
    drop(daemon);
    assert!(!socket_path.exists());
}

#[test]
fn bind_replaces_only_an_owned_stale_socket() {
    let root = private_tempdir();
    let socket_dir = private_directory(&root, "runtime");
    let socket_path = socket_dir.join("gateway.sock");
    let stale = UnixListener::bind(&socket_path).unwrap();
    drop(stale);
    let daemon = GatewayDaemon::bind(daemon_config(
        socket_path.clone(),
        root.path().join("gateway.db"),
    ))
    .unwrap();
    assert!(socket_path.exists());
    drop(daemon);
    assert!(!socket_path.exists());
}

#[path = "tests/snapshot.rs"]
mod snapshot;

mod scheduling;
mod transport;
