use std::io::Write;
use std::sync::Arc;

use asc_daemon_core::{
    ActionService, PeerCredentials, PolicyAdministration, Principal, PrincipalPolicy,
    PrincipalRole, query::ViolationQuery,
};
use asc_daemon_protocol::method::{self, AccessPolicy, MethodId};
use asc_daemon_protocol::{DaemonRequest, DaemonResponse, RequestId, error_code};
use asc_daemon_service::{
    DispatchError, DispatchOptions, DispatchRequest, PeerPidfd, RequestDispatcher,
    ResponseDisposition,
};

use crate::action::CodeScanHandler;
use crate::gateway::GatewayHandler;
use crate::pap::PapHandler;
use crate::pii::PiiScanHandler;
use crate::prompt_scan::PromptScanHandler;
use crate::query::QueryHandler;

const DEFAULT_DISPATCH_BUDGET: std::time::Duration = std::time::Duration::from_secs(5);
/// Gateway changes wait for the data plane to load a generation and for systemd jobs.
const GATEWAY_DISPATCH_BUDGET: std::time::Duration = std::time::Duration::from_secs(45);

/// Protocol router composed over daemon application use cases.
pub struct DaemonDispatcher {
    started_at: std::time::Instant,
    pap: PapHandler,
    code_scan: CodeScanHandler,
    pii_scan: PiiScanHandler,
    skill_sec: crate::skill_sec::SkillSecHandler,
    prompt_scan: PromptScanHandler,
    queries: QueryHandler,
    gateway: GatewayHandler,
    principal_policy: Arc<dyn PrincipalPolicy>,
    observability: Option<asc_daemon_core::ObservabilityService>,
    intent: Option<Arc<asc_daemon_core::intent::IntentService>>,
    authorization: Option<Arc<asc_daemon_core::AuthorizationService>>,
}

impl DaemonDispatcher {
    /// Composes PAP dispatch with trusted server authorization policy.
    ///
    /// The role is process-owned configuration. It is never decoded from the
    /// request or inferred from caller-supplied attribution. The `sec.*`
    /// query family starts unbound and rejects every call until
    /// [`Self::with_queries`] binds a store, so a composition root
    /// cannot accidentally serve queries from a wrong database.
    pub fn new(
        application: impl PolicyAdministration + 'static,
        principal_policy: Arc<dyn PrincipalPolicy>,
        actions: Arc<ActionService>,
    ) -> Self {
        Self {
            started_at: std::time::Instant::now(),
            pap: PapHandler::new(application),
            code_scan: CodeScanHandler::new(Arc::clone(&actions)),
            pii_scan: PiiScanHandler::new(Arc::clone(&actions)),
            skill_sec: crate::skill_sec::SkillSecHandler::new(Arc::clone(&actions)),
            prompt_scan: PromptScanHandler::new(actions),
            queries: QueryHandler::default(),
            gateway: GatewayHandler::default(),
            principal_policy,
            observability: None,
            intent: None,
            authorization: None,
        }
    }

    /// Installs the trusted policy evaluator and checked receipt sink.
    #[must_use]
    pub fn with_authorization(
        mut self,
        service: impl Into<Arc<asc_daemon_core::AuthorizationService>>,
    ) -> Self {
        self.authorization = Some(service.into());
        self
    }

    /// Installs the explicitly configured observability ingestion application.
    #[must_use]
    pub fn with_observability(mut self, service: asc_daemon_core::ObservabilityService) -> Self {
        self.observability = Some(service);
        self
    }

    /// Installs the configured security-event and observability query handlers.
    #[must_use]
    pub fn with_queries(mut self, queries: QueryHandler) -> Self {
        self.queries = queries;
        self
    }

    /// Installs the secret-gateway control plane; without it `gateway.*` is unavailable.
    #[must_use]
    pub fn with_gateway(
        mut self,
        gateway: Arc<dyn asc_daemon_core::GatewayAdministration>,
    ) -> Self {
        self.gateway = GatewayHandler::new(gateway);
        self
    }

    /// Installs the shared initial proposal use case; model calls are unavailable by default.
    #[must_use]
    pub fn with_intent(mut self, service: Arc<asc_daemon_core::intent::IntentService>) -> Self {
        self.intent = Some(service);
        self
    }

    /// Handles an in-process request with a five-second convenience budget.
    /// UDS dispatch uses its transport-owned control instead.
    pub fn handle(
        &self,
        request_id: RequestId,
        peer: PeerCredentials,
        request: DaemonRequest,
    ) -> DaemonResponse {
        self.handle_with_control(
            request_id,
            peer,
            &asc_daemon_service::DispatchControl::new(
                std::time::Instant::now() + DEFAULT_DISPATCH_BUDGET,
            ),
            request,
        )
    }

    /// Handles one request with its transport-owned control state.
    ///
    /// This is the in-process convenience entry point: it carries no
    /// transport peer identity evidence, so shell claims use the documented
    /// unsupported fallback. Wire adapters must call
    /// [`Self::handle_with_control_and_peer_pidfd`] with the `peer_pidfd`
    /// captured from their connected socket.
    pub fn handle_with_control(
        &self,
        request_id: RequestId,
        peer: PeerCredentials,
        control: &asc_daemon_service::DispatchControl,
        request: DaemonRequest,
    ) -> DaemonResponse {
        self.handle_with_control_and_peer_pidfd(
            request_id,
            peer,
            &PeerPidfd::Unsupported,
            control,
            request,
        )
    }

    /// Handles one request while preserving the transport peer pidfd evidence.
    pub(crate) fn handle_with_control_and_peer_pidfd(
        &self,
        request_id: RequestId,
        peer: PeerCredentials,
        peer_pidfd: &PeerPidfd,
        control: &asc_daemon_service::DispatchControl,
        request: DaemonRequest,
    ) -> DaemonResponse {
        let parent = request_parent(&request);
        let method = request.method.clone();
        request_scope(parent, &method, || {
            let result = self.handle_inner(request_id, peer, peer_pidfd, control, request);
            record_result(&result);
            result
        })
    }

    fn guardian(
        &self,
        request_id: RequestId,
        peer: PeerCredentials,
        control: &asc_daemon_service::DispatchControl,
        request: DaemonRequest,
    ) -> DaemonResponse {
        let (Some(service), Some(intent)) = (&self.authorization, &self.intent) else {
            return DaemonResponse::error(
                request_id,
                error_code::UNAVAILABLE,
                "guardian unavailable",
            );
        };
        let result = if request.method == method::GUARDIAN_BIND {
            serde_json::from_value(request.params)
                .map_err(|_| asc_daemon_core::AuthorizationError::InvalidArgument)
                .and_then(|task| service.bind_task(peer, task))
                .map(|()| serde_json::Value::Null)
        } else if request.method == method::GUARDIAN_END {
            serde_json::from_value(request.params)
                .map_err(|_| asc_daemon_core::AuthorizationError::InvalidArgument)
                .and_then(|end| service.end_task(peer, end))
                .map(|()| serde_json::Value::Null)
        } else {
            serde_json::from_value(request.params)
                .map_err(|_| asc_daemon_core::AuthorizationError::InvalidArgument)
                .and_then(|review| {
                    service.review(peer, &review, intent, control.deadline(), || {
                        control.is_cancelled()
                    })
                })
                .and_then(|result| {
                    serde_json::to_value(result)
                        .map_err(|_| asc_daemon_core::AuthorizationError::Internal)
                })
        };
        crate::authorization::response(request_id, result)
    }

    fn handle_inner(
        &self,
        request_id: RequestId,
        peer: PeerCredentials,
        peer_pidfd: &PeerPidfd,
        control: &asc_daemon_service::DispatchControl,
        request: DaemonRequest,
    ) -> DaemonResponse {
        let Some(method_id) = method::resolve(&request.method) else {
            return DaemonResponse::error(
                request_id,
                error_code::UNKNOWN_METHOD,
                "daemon method is not implemented",
            );
        };

        let role = self.principal_policy.role_for(peer);
        let principal = Principal::from_authenticated_peer(peer, role);
        if let Err(message) = authorize(
            &principal,
            method_id.metadata().access,
            self.principal_policy.as_ref(),
        ) {
            return DaemonResponse::error(request_id, error_code::PERMISSION_DENIED, message);
        }
        match method_id {
            MethodId::GuardianBind | MethodId::GuardianEnd | MethodId::GuardianReview => {
                self.guardian(request_id, peer, control, request)
            }
            MethodId::IntentSnapshot => self.pap.snapshot(request_id, &principal, &request.params),
            MethodId::IntentExtract
            | MethodId::IntentPropose
            | MethodId::IntentProposeCommand
            | MethodId::IntentDrift
            | MethodId::IntentDriftObserve
            | MethodId::IntentDriftObservations
            | MethodId::IntentTrajectory => {
                crate::intent::handle(request_id, peer, control, self.intent.as_deref(), request)
            }
            MethodId::Authorization(method) => crate::authorization::handle(
                request_id,
                peer,
                peer_pidfd,
                control,
                self.authorization.as_deref(),
                method,
                request.params,
            ),
            MethodId::ViolationsQuery => {
                self.queries
                    .handle_violations(request_id, control, request.params)
            }
            MethodId::Health => DaemonResponse::success(
                request_id,
                serde_json::json!({
                    "status": "ok",
                    "pid": std::process::id(),
                    "uptime_seconds": self.started_at.elapsed().as_secs_f64(),
                }),
            ),
            MethodId::ObservabilityQuery(method) => {
                self.queries
                    .handle_observability(request_id, peer, control, method, request.params)
            }
            MethodId::ObservabilityRecord => crate::observability::handle(
                request_id,
                peer,
                control,
                self.observability.as_ref(),
                request.params,
            ),
            MethodId::Pap(method) => {
                self.pap
                    .handle(request_id, &principal, method, request.params)
            }
            MethodId::Query(method) => {
                self.queries
                    .handle(request_id, &principal, method, request.params)
            }
            MethodId::Gateway(method) => {
                self.gateway
                    .handle(request_id, peer, method, request.params)
            }
            MethodId::Action(method) => match method {
                method::ActionMethod::SkillSec => {
                    self.skill_sec
                        .handle(request_id, peer, control, request.params)
                }
                method::ActionMethod::CodeScan => {
                    self.code_scan
                        .handle(request_id, peer, control, request.params)
                }
                method::ActionMethod::PiiScan => {
                    self.pii_scan
                        .handle(request_id, peer, control, request.params)
                }
                method::ActionMethod::PromptScan => {
                    self.prompt_scan
                        .handle(request_id, peer, control, request.params)
                }
                method::ActionMethod::PromptScanWarmup => {
                    self.prompt_scan.handle_warmup(request_id, request.params)
                }
            },
        }
    }
}

fn authorize(
    principal: &Principal,
    access: AccessPolicy,
    policy: &dyn PrincipalPolicy,
) -> Result<(), &'static str> {
    let allowed = match access {
        AccessPolicy::ProcessDiagnostics => policy.can_query_violations(principal.peer()),
        AccessPolicy::PolicyAdministrator => principal.role() == PrincipalRole::PolicyAdministrator,
        // The transport rejects unauthenticated peers before dispatch.
        AccessPolicy::LocalUser => true,
    };
    if allowed {
        Ok(())
    } else if access == AccessPolicy::ProcessDiagnostics {
        Err("caller is not authorized to query process violations")
    } else {
        Err("principal is not authorized to administer policy")
    }
}

impl DaemonDispatcher {
    fn v2_dispatch_timeout(payload: &[u8]) -> Option<std::time::Duration> {
        let request: DaemonRequest = serde_json::from_slice(payload).ok()?;
        if request.method == method::VIOLATIONS_QUERY {
            return Some(ViolationQuery::BUDGET);
        }
        if request.method == method::GUARDIAN_REVIEW {
            return Some(std::time::Duration::from_secs(20));
        }
        if method::is_intent_method(&request.method) {
            return Some(std::time::Duration::from_secs(35));
        }
        if method::GATEWAY_METHODS.contains(&request.method.as_str()) {
            return Some(GATEWAY_DISPATCH_BUDGET);
        }
        // Prompt Scanner retains its existing fixed local-model budget.
        if request.method == method::ACTION_PROMPT_SCAN
            || request.method == method::ACTION_PROMPT_SCAN_WARMUP
        {
            return Some(std::time::Duration::from_secs(35));
        }
        if request.method == method::ACTION_CODE_SCAN
            && request
                .params
                .get("mode")
                .and_then(serde_json::Value::as_str)
                == Some("llm")
        {
            return Some(asc_model_client::code_scan_budget());
        }
        if request.method != method::ACTION_SKILL_SEC {
            return None;
        }
        let millis = request
            .params
            .get("timeoutMs")
            .and_then(serde_json::Value::as_u64)
            .unwrap_or(60_000)
            .clamp(1, 120_000);
        Some(std::time::Duration::from_millis(millis))
    }
}

impl RequestDispatcher for DaemonDispatcher {
    fn is_administrator(&self, peer: asc_daemon_service::PeerCredentials) -> bool {
        self.principal_policy
            .is_administrator_for_admission(PeerCredentials::new(
                peer.uid(),
                peer.gid(),
                peer.pid(),
            ))
    }

    fn dispatch_timeout(&self, payload: &[u8]) -> Option<std::time::Duration> {
        self.dispatch_options(payload).timeout
    }

    fn dispatch_options(&self, payload: &[u8]) -> DispatchOptions {
        if let Ok(request) = serde_json::from_slice::<asc_daemon_protocol::V1Request>(payload)
            && request.caller.as_deref() == Some("agentsight")
        {
            return DispatchOptions {
                timeout: request
                    .timeout_ms
                    .filter(|ms| (1..=300_000).contains(ms))
                    .map(std::time::Duration::from_millis),
                timeout_encoder: Some(Arc::new(crate::rejection::V1RejectionEncoder)),
            };
        }
        DispatchOptions {
            timeout: Self::v2_dispatch_timeout(payload),
            timeout_encoder: None,
        }
    }

    fn dispatch(
        &self,
        request: DispatchRequest,
        response: &mut dyn Write,
    ) -> Result<ResponseDisposition, DispatchError> {
        if let Some(result) = crate::v1_compat::dispatch(self, &request, response) {
            return result;
        }
        let request_id = new_request_id();
        if request.control.is_cancelled() {
            return asc_observability::rejection_scope("deadline_exceeded", || {
                write_response(
                    response,
                    &DaemonResponse::<serde_json::Value>::error(
                        request_id,
                        error_code::DEADLINE_EXCEEDED,
                        "request dispatch deadline expired",
                    ),
                )
            });
        }

        let peer = PeerCredentials::new(request.peer.uid(), request.peer.gid(), request.peer.pid());
        let decoded = serde_json::from_slice::<DaemonRequest>(&request.payload).ok();
        // Intent carries its own byte budget, which has to be classified before the shared frame
        // budget: the shared budget counts the LF the transport strips, so a frame that only
        // exceeds the intent limit would otherwise be reported as a malformed envelope.
        if decoded
            .as_ref()
            .is_some_and(|decoded| exceeds_intent_budget(&request.payload, &decoded.method))
        {
            return write_response(
                response,
                &DaemonResponse::<serde_json::Value>::error(
                    request_id,
                    error_code::RESOURCE_EXHAUSTED,
                    "intent request exceeds byte limit",
                ),
            );
        }
        let Some(decoded) = decoded.filter(|request_body| {
            // Diagnostics retain their small object-only frame including the
            // RPC envelope. Serde also accepts arrays for named structs.
            if request_body.method == method::VIOLATIONS_QUERY {
                return request.payload.len() <= 512
                    && request.payload.trim_ascii_start().starts_with(b"{");
            }
            // After strict decoding, a small frame fits both independent budgets.
            // Transport strips LF, so reserve one byte even on this fast path.
            request.payload.len() < asc_daemon_protocol::CONTEXT_FRAME_BYTES
                || asc_daemon_protocol::request_fits_budget(&request.payload).unwrap_or(false)
        }) else {
            return asc_observability::rejection_scope("invalid_request", || {
                write_response(
                    response,
                    &DaemonResponse::<serde_json::Value>::error(
                        request_id,
                        error_code::INVALID_REQUEST,
                        "request envelope is invalid",
                    ),
                )
            });
        };
        let parent = request_parent(&decoded);
        let method = decoded.method.clone();
        request_scope(parent, &method, || {
            let result = self.handle_inner(
                request_id,
                peer,
                &request.peer_pidfd,
                &request.control,
                decoded,
            );
            record_result(&result);
            if request.control.is_cancelled() {
                tracing::Span::current().record("cancel_requested", true);
                asc_observability::diagnostic("request_completed_after_cancellation");
            }
            let success = matches!(&result, DaemonResponse::Success(_));
            let encoded = write_response(response, &result);
            if encoded.is_err() {
                asc_observability::mark_error("response_encode_failed");
            }
            asc_observability::diagnostic(if encoded.is_err() {
                "response_encode_failed"
            } else if success {
                "request_completed"
            } else {
                "request_rejected"
            });
            encoded
        })
    }
}

pub(crate) fn new_request_id() -> RequestId {
    RequestId::new(uuid::Uuid::new_v4().to_string())
        .expect("UUID request identities are always non-empty")
}

/// Intent's own byte budget, counted exactly as the transport budget counts the stripped LF.
fn exceeds_intent_budget(payload: &[u8], method_name: &str) -> bool {
    method::is_intent_method(method_name)
        && payload.len() + usize::from(payload.last() != Some(&b'\n'))
            > asc_daemon_protocol::intent::INTENT_REQUEST_BYTES
}

pub(crate) fn write_response<T: serde::Serialize>(
    response: &mut dyn Write,
    value: &DaemonResponse<T>,
) -> Result<ResponseDisposition, DispatchError> {
    serde_json::to_writer(response, value).map_err(|_| DispatchError)?;
    Ok(ResponseDisposition::Send)
}

fn request_parent(request: &DaemonRequest) -> asc_observability::Context {
    let parent = request
        .trace_context
        .as_ref()
        .map_or_else(asc_observability::Context::new, |carrier| {
            asc_observability::extract_parent(&carrier.headers())
        });
    if let Some(labels) = &request.compatibility {
        parent.with_value(asc_observability::CompatibilityCorrelation {
            trace_id: labels
                .trace_id
                .as_deref()
                .and_then(asc_observability::normalize),
            invocation_label: labels
                .invocation_label
                .as_deref()
                .and_then(asc_observability::normalize),
        })
    } else {
        parent
    }
}

fn request_scope<T>(
    parent: asc_observability::Context,
    method_name: &str,
    work: impl FnOnce() -> T,
) -> T {
    let safe_method = if method::resolve(method_name).is_some() {
        method_name
    } else {
        "unknown"
    };
    let _parent = parent.clone().attach();
    let span = asc_observability::parent_span(
        tracing::info_span!(parent: None, "daemon.request", otel.kind = "server", rpc.method = safe_method,
            rpc.request_id = tracing::field::Empty, cancel_requested = false),
        parent,
    );
    span.in_scope(|| {
        let _context = asc_observability::request_context().attach();
        asc_observability::report_propagation_issues();
        let _completion = RequestCompletion;
        asc_observability::diagnostic("request_started");
        work()
    })
}
struct RequestCompletion;
impl Drop for RequestCompletion {
    fn drop(&mut self) {
        if std::thread::panicking() {
            asc_observability::mark_error("request_panicked");
            asc_observability::diagnostic("request_panicked");
        }
    }
}

fn record_result(result: &DaemonResponse) {
    let response_id = result.request_id().as_str();
    if response_id.len() <= 256 {
        tracing::Span::current().record("rpc.request_id", response_id);
    }
    match result {
        DaemonResponse::Success(_) => asc_observability::mark_success(),
        DaemonResponse::Error(response) => {
            let category = match response.error.code.as_str() {
                error_code::INVALID_REQUEST => error_code::INVALID_REQUEST,
                error_code::INVALID_ARGUMENT => error_code::INVALID_ARGUMENT,
                error_code::UNKNOWN_METHOD => error_code::UNKNOWN_METHOD,
                error_code::PERMISSION_DENIED => error_code::PERMISSION_DENIED,
                error_code::NOT_FOUND => error_code::NOT_FOUND,
                error_code::CONFLICT => error_code::CONFLICT,
                error_code::RESOURCE_EXHAUSTED => error_code::RESOURCE_EXHAUSTED,
                error_code::DEADLINE_EXCEEDED => error_code::DEADLINE_EXCEEDED,
                error_code::UNAVAILABLE => error_code::UNAVAILABLE,
                _ => error_code::INTERNAL,
            };
            asc_observability::mark_error(category);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn intent_budget_is_counted_including_the_stripped_line_feed() {
        let budget = asc_daemon_protocol::intent::INTENT_REQUEST_BYTES;
        let at_limit = vec![b' '; budget - 1];
        assert!(!exceeds_intent_budget(&at_limit, method::INTENT_PROPOSE));
        let mut over = at_limit;
        over.push(b' ');
        assert!(exceeds_intent_budget(&over, method::INTENT_PROPOSE));
        assert!(!exceeds_intent_budget(&over, "health"));
        over.pop();
        over.push(b'\n');
        assert!(!exceeds_intent_budget(&over, method::INTENT_PROPOSE));
    }

    #[cfg(target_os = "linux")]
    mod peer_pidfd_tests {
        use super::*;

        // ---- Transport peer pidfd evidence through both wire dialects ----

        use asc_daemon_core::{
            AuthorizationError, AuthorizationEvaluator, AuthorizationReceiptSink,
            AuthorizationService, Denial,
        };
        use asc_daemon_protocol::authorization::{
            BackendSelection, ClaimPhase, Decision, DecisionClaim, DecisionVerdict, ExecutionPlan,
            OsAuthorizationRequest,
        };
        use asc_daemon_service::{
            DispatchControl, DispatchRequest, PeerCredentials as TransportPeer,
        };
        use asc_security_events::SecurityEvent;
        use std::sync::Mutex;
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

        #[derive(Clone, Copy, Debug)]
        enum Dialect {
            V2,
            V1,
        }

        struct ShellEvaluator {
            verdict: DecisionVerdict,
            calls: AtomicUsize,
        }

        impl AuthorizationEvaluator for ShellEvaluator {
            fn evaluate(
                &self,
                request: &OsAuthorizationRequest,
                now: u64,
            ) -> Result<(Decision, Option<Denial>), AuthorizationError> {
                let index = self.calls.fetch_add(1, Ordering::SeqCst);
                let decision = Decision {
                    decision_id: format!("decision-{index}"),
                    request_id: request.request_id.clone(),
                    execution_id: request.context.execution_id.clone(),
                    request_digest: request.digest().unwrap(),
                    policy_version: "publication-1".into(),
                    expires_at: now + 60,
                    principal: request.context.agent.clone(),
                    launch: request.context.launch.clone(),
                    verdict: self.verdict,
                    effective_permissions: Some(request.context.requested_permissions.clone()),
                    reason: "test".into(),
                    approval_requirements: vec![],
                    permission_removals: vec![],
                    warnings: vec![],
                    require_files: vec![],
                };
                Ok((decision, None))
            }
        }

        #[derive(Default)]
        struct RecordingSink {
            events: Mutex<Vec<SecurityEvent>>,
        }

        impl AuthorizationReceiptSink for RecordingSink {
            fn record(&self, event: &SecurityEvent) -> Result<(), AuthorizationError> {
                self.events.lock().unwrap().push(event.clone());
                Ok(())
            }
        }

        fn shell_request() -> OsAuthorizationRequest {
            let mut request = OsAuthorizationRequest::new(
            "request-1".into(),
            serde_json::from_value(serde_json::json!({
                "execution_id": "execution-1",
                "agent": {"agentType": "codex"},
                "launch": {"program": "python3", "resolved_program": "/usr/bin/python3",
                    "args": ["agent.py"], "cwd": "/work"},
                "requested_permissions": {"version": 1, "filesystem": {"default": "deny", "rules": []},
                    "execution": {"deny_paths": []}, "network": {"mode": "off"}}
            }))
            .unwrap(),
        );
            request.context.shell_handoff = true;
            request
        }

        fn shell_execution(decision: &Decision) -> ExecutionPlan {
            let mut launch = serde_json::to_value(&decision.launch).unwrap();
            launch["env"] = serde_json::json!({"BOUND": "original"});
            ExecutionPlan {
                backend: BackendSelection::LinuxSandbox(
                    asc_daemon_protocol::authorization::LinuxSandboxOptions::default(),
                ),
                spec: asc_daemon_protocol::authorization::ExecutionSpec {
                    version: 1,
                    launch: serde_json::from_value(launch).unwrap(),
                    permissions: decision.effective_permissions.clone().unwrap(),
                    path_facts: vec![],
                    mount_aliases: vec![],
                },
            }
        }

        fn authorized_dispatcher(service: Arc<AuthorizationService>) -> DaemonDispatcher {
            use asc_action_runtime::{ActionRuntime, testing::discarding_finalizer};
            use asc_action_types::ActionId;
            use asc_capability_prompt_scan::{
                CachingScannerProvider, PromptScanAuditProjector, PromptScanExecutor,
                PromptScanWarmup,
            };
            let actions = asc_daemon_core::ActionService::new(
                ActionRuntime::new(
                    ActionId::CodeScan,
                    asc_capability_code_scan::CodeScanExecutor::default(),
                    asc_capability_code_scan::CodeScanAuditProjector,
                    discarding_finalizer(),
                ),
                ActionRuntime::new(
                    ActionId::PiiScan,
                    asc_capability_pii_scan::PiiScanExecutor::new(Arc::new(
                        asc_capability_pii_scan::PiiRuleSet::builtin().unwrap(),
                    )),
                    asc_capability_pii_scan::PiiAuditProjector,
                    discarding_finalizer(),
                ),
                ActionRuntime::new(
                    ActionId::PromptScan,
                    PromptScanExecutor::default(),
                    PromptScanAuditProjector,
                    discarding_finalizer(),
                ),
                PromptScanWarmup::new(Arc::new(CachingScannerProvider::default())),
            );
            DaemonDispatcher::new(
                asc_pap::PapService::new(Arc::new(
                    asc_policy_repository_sqlite::SqlitePolicyRepository::temporary().unwrap(),
                )),
                Arc::new(asc_daemon_core::RootManagedPrincipalPolicy::with_admin_uids([0])),
                Arc::new(actions),
            )
            .with_authorization(service)
        }

        fn dispatch_claim(
            dispatcher: &DaemonDispatcher,
            dialect: Dialect,
            peer_uid: u32,
            proc_id: u32,
            peer_pidfd: PeerPidfd,
            claim: &DecisionClaim,
        ) -> serde_json::Value {
            let params = serde_json::to_value(claim).unwrap();
            let payload = match dialect {
                Dialect::V2 => serde_json::json!({
                    "method": "authorization.claim",
                    "params": params
                }),
                Dialect::V1 => serde_json::json!({
                    "caller": "agentsight",
                    "method": "authorization.claim",
                    "params": params
                }),
            };
            let request = DispatchRequest {
                peer: TransportPeer::for_test(peer_uid, peer_uid, proc_id),
                peer_pidfd,
                payload: serde_json::to_vec(&payload).unwrap(),
                control: DispatchControl::new(Instant::now() + Duration::from_secs(5)),
            };
            let mut output = Vec::new();
            dispatcher
                .dispatch(request, &mut output)
                .expect("dispatcher answers a framed claim");
            serde_json::from_slice(&output).expect("claim response is JSON")
        }

        fn prepare_claim(decision: &Decision) -> DecisionClaim {
            let mut plan = shell_execution(decision);
            plan.spec.launch.env.clear();
            DecisionClaim {
                decision_id: decision.decision_id.clone(),
                execution_id: String::new(),
                shell_input_digest: Some("a".repeat(64)),
                phase: ClaimPhase::PrepareShell,
                run_id: None,
                execution: Some(plan),
            }
        }

        #[test]
        fn failed_quota_receipt_reaches_the_wire_as_a_distinct_error() {
            struct FailedSink;
            impl AuthorizationReceiptSink for FailedSink {
                fn record(&self, _: &SecurityEvent) -> Result<(), AuthorizationError> {
                    Err(AuthorizationError::Storage)
                }
            }

            let service = Arc::new(AuthorizationService::new(
                Arc::new(ShellEvaluator {
                    verdict: DecisionVerdict::StepUp,
                    calls: AtomicUsize::new(0),
                }),
                Arc::new(FailedSink),
            ));
            let dispatcher = authorized_dispatcher(service.clone());
            let peer = PeerCredentials::new(2000, 2000, std::process::id());
            let mut request = shell_request();
            for index in 0..=32 {
                request.context.execution_id = format!("prompt-{index}");
                let decision = service.evaluate(peer, &request, now_secs()).unwrap();
                let claim = prepare_claim(&decision);
                if index < 32 {
                    service.claim(peer, &claim, now_secs()).unwrap();
                } else {
                    let result = dispatch_claim(
                        &dispatcher,
                        Dialect::V2,
                        peer.uid(),
                        peer.pid(),
                        PeerPidfd::Unsupported,
                        &claim,
                    );
                    assert_eq!(result["error"]["code"], "receipt_storage_failed");
                }
            }
        }

        fn accept_shell_claim(
            dispatcher: &DaemonDispatcher,
            dialect: Dialect,
            peer_uid: u32,
            proc_id: u32,
            decision: &Decision,
        ) {
            let prepare = prepare_claim(decision);
            let response = dispatch_claim(
                dispatcher,
                dialect,
                peer_uid,
                proc_id,
                PeerPidfd::Unsupported,
                &prepare,
            );
            assert!(
                response.get("error").is_none(),
                "{dialect:?} prepare failed: {response}"
            );
            let resume = DecisionClaim {
                decision_id: String::new(),
                execution_id: decision.execution_id.clone(),
                shell_input_digest: Some("a".repeat(64)),
                phase: ClaimPhase::ResumeShell,
                run_id: None,
                execution: None,
            };
            let response = dispatch_claim(
                dispatcher,
                dialect,
                peer_uid,
                proc_id,
                PeerPidfd::Unsupported,
                &resume,
            );
            assert!(
                response.get("error").is_none(),
                "{dialect:?} resume failed: {response}"
            );
        }

        fn spawn_sleeper() -> std::process::Child {
            std::process::Command::new("sleep")
                .arg("30")
                .spawn()
                .expect("spawn helper sleeper")
        }

        fn stop(child: &mut std::process::Child) {
            let _ = child.kill();
            let _ = child.wait();
        }

        fn pidfd_for(child: &std::process::Child) -> Arc<std::os::fd::OwnedFd> {
            use rustix::process::{Pid, PidfdFlags, pidfd_open};
            Arc::new(
                pidfd_open(Pid::from_child(child), PidfdFlags::empty())
                    .expect("pidfd_open for live child"),
            )
        }

        fn now_secs() -> u64 {
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_secs()
        }

        #[test]
        fn both_wire_dialects_refuse_unavailable_shell_claims_without_consuming_the_handoff() {
            for dialect in [Dialect::V2, Dialect::V1] {
                let service = Arc::new(AuthorizationService::new(
                    Arc::new(ShellEvaluator {
                        verdict: DecisionVerdict::Allow,
                        calls: AtomicUsize::new(0),
                    }),
                    Arc::new(RecordingSink::default()),
                ));
                let dispatcher = authorized_dispatcher(Arc::clone(&service));
                let mut child = spawn_sleeper();
                let pid = child.id();
                let peer = PeerCredentials::new(2000, 2000, pid);
                let decision = service
                    .evaluate(peer, &shell_request(), now_secs())
                    .unwrap();
                accept_shell_claim(&dispatcher, dialect, 2000, pid, &decision);

                let execute = DecisionClaim {
                    decision_id: decision.decision_id.clone(),
                    execution_id: String::new(),
                    shell_input_digest: None,
                    phase: ClaimPhase::ExecuteShell,
                    run_id: None,
                    execution: None,
                };
                // Unavailable must refuse without touching the accepted handoff; the
                // legacy dialect previously rewrote it to Unsupported and fell back
                // to the weaker procfs observer.
                let refused = dispatch_claim(
                    &dispatcher,
                    dialect,
                    2000,
                    pid,
                    PeerPidfd::Unavailable,
                    &execute,
                );
                assert_eq!(
                    refused
                        .pointer("/error/code")
                        .and_then(serde_json::Value::as_str),
                    Some(error_code::UNAVAILABLE),
                    "{dialect:?} did not refuse Unavailable: {refused}"
                );

                // The pending handoff is still unclaimed, so a later Open claim succeeds.
                let accepted = dispatch_claim(
                    &dispatcher,
                    dialect,
                    2000,
                    pid,
                    PeerPidfd::Open(pidfd_for(&child)),
                    &execute,
                );
                assert!(
                    accepted.get("error").is_none(),
                    "{dialect:?} lost the pending handoff: {accepted}"
                );
                stop(&mut child);
            }
        }

        #[test]
        fn both_wire_dialects_use_open_peer_pidfd_instead_of_procfs_fallback() {
            for dialect in [Dialect::V2, Dialect::V1] {
                let service = Arc::new(AuthorizationService::new(
                    Arc::new(ShellEvaluator {
                        verdict: DecisionVerdict::Allow,
                        calls: AtomicUsize::new(0),
                    }),
                    Arc::new(RecordingSink::default()),
                ));
                let dispatcher = authorized_dispatcher(Arc::clone(&service));
                let mut child = spawn_sleeper();
                // A PID with no /proc entry makes the procfs fallback fail; only a
                // retained pidfd descriptor can satisfy this claim.
                let peer = PeerCredentials::new(2001, 2001, 4_000_001);
                let decision = service
                    .evaluate(peer, &shell_request(), now_secs())
                    .unwrap();
                accept_shell_claim(&dispatcher, dialect, 2001, 4_000_001, &decision);

                let execute = DecisionClaim {
                    decision_id: decision.decision_id.clone(),
                    execution_id: String::new(),
                    shell_input_digest: None,
                    phase: ClaimPhase::ExecuteShell,
                    run_id: None,
                    execution: None,
                };
                let accepted = dispatch_claim(
                    &dispatcher,
                    dialect,
                    2001,
                    4_000_001,
                    PeerPidfd::Open(pidfd_for(&child)),
                    &execute,
                );
                assert!(
                    accepted.get("error").is_none(),
                    "{dialect:?} dropped the Open peer pidfd: {accepted}"
                );
                stop(&mut child);
            }
        }

        #[test]
        fn refused_unavailable_claim_keeps_quota_until_expiry_releases_it() {
            for dialect in [Dialect::V2, Dialect::V1] {
                let service = Arc::new(AuthorizationService::new(
                    Arc::new(ShellEvaluator {
                        verdict: DecisionVerdict::Allow,
                        calls: AtomicUsize::new(0),
                    }),
                    Arc::new(RecordingSink::default()),
                ));
                let dispatcher = authorized_dispatcher(Arc::clone(&service));
                let mut child = spawn_sleeper();
                let pid = child.id();
                let peer = PeerCredentials::new(2002, 2002, pid);
                let now = now_secs();
                let decision = service.evaluate(peer, &shell_request(), now).unwrap();
                accept_shell_claim(&dispatcher, dialect, 2002, pid, &decision);
                let refused = dispatch_claim(
                    &dispatcher,
                    dialect,
                    2002,
                    pid,
                    PeerPidfd::Unavailable,
                    &DecisionClaim {
                        decision_id: decision.decision_id.clone(),
                        execution_id: String::new(),
                        shell_input_digest: None,
                        phase: ClaimPhase::ExecuteShell,
                        run_id: None,
                        execution: None,
                    },
                );
                assert_eq!(
                    refused
                        .pointer("/error/code")
                        .and_then(serde_json::Value::as_str),
                    Some(error_code::UNAVAILABLE),
                    "{dialect:?}: {refused}"
                );

                // Distinct calls must still fill all remaining per-UID slots.
                let mut request = shell_request();
                for index in 1..128 {
                    request.context.execution_id = format!("pending-{index}");
                    service.evaluate(peer, &request, now).unwrap();
                }
                request.context.execution_id = "overflow".into();
                assert!(matches!(
                    service.evaluate(peer, &request, now),
                    Err(AuthorizationError::ResourceExhausted)
                ));

                // Once every unclaimed handoff has expired, capacity is fully released.
                service.reap_shell_receipts(decision.expires_at).unwrap();
                for index in 0..128 {
                    request.context.execution_id = format!("pending-{index}");
                    service
                        .evaluate(peer, &request, decision.expires_at)
                        .unwrap_or_else(|error| {
                            panic!("{dialect:?} leaked an unclaimed slot: {error}")
                        });
                }
                stop(&mut child);
            }
        }
    }
}
