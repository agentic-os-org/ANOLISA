//! Owner-bound runtime authorization and checked execution receipts.

use std::collections::BTreeMap;
use std::sync::{Arc, Mutex};

use asc_daemon_protocol::authorization::{
    AcceptedAuthorization, BackendSelection, ClaimPhase, ClaimResponse, Decision, DecisionClaim,
    DecisionVerdict, ExecutionPlan, ExecutionReceipt, OsAuthorizationRequest, ReceiptAck, Validate,
};
use asc_policy_types::denial::Denial;
use asc_security_events::{EventResult, SecurityEvent};

use crate::PeerCredentials;

mod guardian;
mod shell;
use shell::ShellExecutor;

const MAX_PENDING_DECISIONS: usize = 4096;
const MAX_PENDING_PER_UID: usize = 128;
// Receipts can arrive after the acceptance deadline because targets may run for hours.
const RECEIPT_GRACE_SECONDS: u64 = 86_400;

/// Process-owned PDP port; requests cannot supply policies.
pub trait AuthorizationEvaluator: Send + Sync {
    /// Evaluates against one trusted policy snapshot and retains any denial details for audit.
    ///
    /// # Errors
    /// Returns invalid-input, policy-loading or evaluation failures.
    fn evaluate(
        &self,
        request: &OsAuthorizationRequest,
        now: u64,
    ) -> Result<(Decision, Option<Denial>), AuthorizationError>;
}

/// Receipt storage port independent of the concrete event destinations.
pub trait AuthorizationReceiptSink: Send + Sync {
    /// Writes the event to every required destination before returning success.
    ///
    /// # Errors
    /// Returns storage failure, including partial writes.
    fn record(&self, event: &SecurityEvent) -> Result<(), AuthorizationError>;
}

struct PendingDecision {
    owner: u32,
    request: OsAuthorizationRequest,
    decision: Decision,
    denial: Option<Denial>,
    accepted_at: Option<u64>,
    shell_executor: Option<ShellExecutor>,
    execution: Option<ExecutionPlan>,
    // Retain the requirement after the one-time transfer consumes execution.
    accepted_backend: Option<BackendSelection>,
    claimed: bool,
    run_id: Option<String>,
    reporting: bool,
    failed_receipt: Option<SecurityEvent>,
    review: Option<guardian::ReviewState>,
    running_task: Option<Arc<()>>,
}

impl PendingDecision {
    fn accept(&mut self, claim: &DecisionClaim, now: u64) -> Result<(), AuthorizationError> {
        if self.accepted_at.is_some()
            || self.decision.expires_at <= now
            || (claim.phase == ClaimPhase::AcceptShell) != self.request.context.shell_handoff
        {
            return Err(AuthorizationError::Conflict);
        }
        let execution = claim
            .execution
            .as_ref()
            .ok_or(AuthorizationError::InvalidArgument)?;
        if claim.phase == ClaimPhase::AcceptShell
            && (self.decision.verdict == DecisionVerdict::StepUp
                || !execution.spec.launch.env.is_empty())
        {
            return Err(AuthorizationError::Conflict);
        }
        self.decision
            .validate_execution(&execution.spec)
            .map_err(|_| AuthorizationError::Conflict)?;
        if claim.phase == ClaimPhase::AcceptAuto {
            if self.decision.verdict != DecisionVerdict::StepUp
                || self.decision.principal.agent_type.as_deref() != Some("cosh")
            {
                return Err(AuthorizationError::Conflict);
            }
            self.review = Some(guardian::ReviewState::AwaitingAuto);
        }
        self.execution = Some(execution.clone());
        self.accepted_backend = Some(execution.backend);
        self.run_id.clone_from(&claim.run_id);
        self.accepted_at = Some(now);
        Ok(())
    }

    fn unclaimed_expired(&self, now: u64) -> bool {
        self.request.context.shell_handoff
            && !self.claimed
            && !self.reporting
            && self.failed_receipt.is_none()
            && self.decision.expires_at <= now
    }

    fn execute(
        &mut self,
        peer: PeerCredentials,
        phase: ClaimPhase,
        pidfd: Option<Arc<std::os::fd::OwnedFd>>,
    ) -> Result<AcceptedAuthorization, AuthorizationError> {
        if self.claimed || (phase == ClaimPhase::ExecuteShell) != self.request.context.shell_handoff
        {
            return Err(AuthorizationError::Conflict);
        }
        let accepted_at = self.accepted_at.ok_or(AuthorizationError::Conflict)?;
        if self.request.context.shell_handoff {
            self.shell_executor = Some(ShellExecutor::pin(peer, pidfd)?);
        }
        let execution = self.execution.take().ok_or(AuthorizationError::Conflict)?;
        self.claimed = true;
        Ok(AcceptedAuthorization {
            execution,
            request: self.request.clone(),
            decision: self.decision.clone(),
            accepted_at,
        })
    }
}

/// Coordinates PDP calls and correlates receipts with the authenticated caller.
pub struct AuthorizationService {
    evaluator: Arc<dyn AuthorizationEvaluator>,
    sink: Arc<dyn AuthorizationReceiptSink>,
    pending: Mutex<BTreeMap<String, PendingDecision>>,
    tasks: guardian::Tasks,
}

impl AuthorizationService {
    /// Binds the trusted PDP and checked security-event writer.
    pub fn new(
        evaluator: Arc<dyn AuthorizationEvaluator>,
        sink: Arc<dyn AuthorizationReceiptSink>,
    ) -> Self {
        Self {
            evaluator,
            sink,
            pending: Mutex::new(BTreeMap::new()),
            tasks: guardian::Tasks::default(),
        }
    }

    /// Authorizes without launching a process or waiting for approval.
    ///
    /// # Errors
    /// Rejects invalid requests, exhausted decision capacity.
    pub fn evaluate(
        &self,
        peer: PeerCredentials,
        request: &OsAuthorizationRequest,
        now: u64,
    ) -> Result<Decision, AuthorizationError> {
        request
            .validate()
            .map_err(|_| AuthorizationError::InvalidArgument)?;
        {
            let mut pending = self
                .pending
                .lock()
                .map_err(|_| AuthorizationError::Internal)?;
            pending.retain(|_, item| {
                if item.request.context.shell_handoff {
                    return !item.unclaimed_expired(now);
                }
                item.reporting
                    || item.accepted_at.is_some()
                    || item
                        .decision
                        .expires_at
                        .saturating_add(RECEIPT_GRACE_SECONDS)
                        >= now
            });
            ensure_capacity(&pending, peer.uid())?;
        }
        let (decision, denial) = self.evaluator.evaluate(request, now)?;
        if decision.request_id != request.request_id
            || decision.execution_id != request.context.execution_id
            || decision.principal != request.context.agent
            || decision.request_digest
                != request.digest().map_err(|_| AuthorizationError::Internal)?
            || decision.decision_id.is_empty()
            || decision.expires_at <= now
        {
            return Err(AuthorizationError::Internal);
        }
        let mut pending = self
            .pending
            .lock()
            .map_err(|_| AuthorizationError::Internal)?;
        ensure_capacity(&pending, peer.uid())?;
        if pending.contains_key(&decision.decision_id) {
            return Err(AuthorizationError::Internal);
        }
        pending.insert(
            decision.decision_id.clone(),
            PendingDecision {
                owner: peer.uid(),
                request: request.clone(),
                decision: decision.clone(),
                denial: denial.filter(|_| decision.verdict == DecisionVerdict::Deny),
                accepted_at: None,
                shell_executor: None,
                claimed: false,
                run_id: None,
                reporting: false,
                failed_receipt: None,
                review: None,
                running_task: None,
                execution: None,
                accepted_backend: None,
            },
        );
        Ok(decision)
    }

    /// Transfers a fixed decision between a host hook and its eventual executor.
    ///
    /// # Errors
    /// Rejects foreign peers, expired acceptance, duplicate execution and invalid transitions.
    pub fn claim(
        &self,
        peer: PeerCredentials,
        claim: &DecisionClaim,
        now: u64,
    ) -> Result<ClaimResponse, AuthorizationError> {
        self.claim_with_pidfd(peer, claim, now, None)
    }

    /// Transfers a decision with an optional process descriptor from the authenticated socket.
    ///
    /// # Errors
    /// Rejects foreign peers, expired acceptance, duplicate execution and invalid transitions.
    pub fn claim_with_pidfd(
        &self,
        peer: PeerCredentials,
        claim: &DecisionClaim,
        now: u64,
        pidfd: Option<Arc<std::os::fd::OwnedFd>>,
    ) -> Result<ClaimResponse, AuthorizationError> {
        let accepting_command = matches!(claim.phase, ClaimPhase::Accept | ClaimPhase::AcceptAuto);
        let accepting = accepting_command || claim.phase == ClaimPhase::AcceptShell;
        if claim
            .run_id
            .as_ref()
            .is_some_and(|id| id.is_empty() || id.len() > 128)
            || claim.decision_id.len() > 256
            || (!accepting && claim.execution.is_some())
            || (!accepting_command
                && claim.phase != ClaimPhase::FinishRun
                && claim.run_id.is_some())
            || (claim.phase == ClaimPhase::FinishRun) != claim.decision_id.is_empty()
        {
            return Err(AuthorizationError::InvalidArgument);
        }
        let response = ClaimResponse {
            decision_id: claim.decision_id.clone(),
            authorization: None,
        };
        let mut pending = self
            .pending
            .lock()
            .map_err(|_| AuthorizationError::Internal)?;
        let id = if claim.phase == ClaimPhase::FinishRun {
            let run = claim
                .run_id
                .as_deref()
                .ok_or(AuthorizationError::InvalidArgument)?;
            let Some((id, _)) = pending.iter().find(|(_, item)| {
                item.owner == peer.uid() && item.run_id.as_deref() == Some(run) && !item.claimed
            }) else {
                return Ok(response);
            };
            id.clone()
        } else {
            claim.decision_id.clone()
        };
        let finish = matches!(claim.phase, ClaimPhase::Abandon | ClaimPhase::FinishRun);
        let Some(item) = pending.get_mut(&id) else {
            return if finish {
                Ok(response)
            } else {
                Err(AuthorizationError::Conflict)
            };
        };
        if item.owner != peer.uid() {
            return Err(AuthorizationError::Forbidden);
        }
        if item.unclaimed_expired(now) {
            pending.remove(&id);
            return if finish {
                Ok(response)
            } else {
                Err(AuthorizationError::Conflict)
            };
        }
        if finish && item.reporting {
            return Ok(response);
        }
        if item.reporting
            || (!finish && item.failed_receipt.is_some())
            || !matches!(
                item.decision.verdict,
                DecisionVerdict::Allow | DecisionVerdict::Modify | DecisionVerdict::StepUp
            )
        {
            return Err(AuthorizationError::Conflict);
        }
        if accepting {
            item.accept(claim, now)?;
            self.tasks.touch(item);
            return Ok(response);
        }
        if claim.phase == ClaimPhase::ManualFallback {
            item.cancel_auto_review()?;
            return Ok(response);
        }
        if finish {
            if item.accepted_at.is_none() {
                return Err(AuthorizationError::Conflict);
            }
            let mut event = if let Some(event) = item.failed_receipt.take() {
                event
            } else {
                host_finished_event(peer, &item.decision, now, item.claimed)?
            };
            if let Some(review) = &item.review {
                review.annotate(&mut event)?;
            }
            item.execution = None;
            item.reporting = true;
            drop(pending);
            self.record_terminal(&id, event)?;
            return Ok(response);
        }
        let mut response = response;
        response.authorization = Some(self.tasks.execute(item, peer, claim.phase, pidfd)?);
        Ok(response)
    }

    /// Records a bound receipt; successful acknowledgement does not mean the command succeeded.
    ///
    /// # Errors
    /// Rejects unknown, foreign, inconsistent or repeated receipts and checked storage failures.
    pub fn report(
        &self,
        peer: PeerCredentials,
        receipt: &ExecutionReceipt,
    ) -> Result<ReceiptAck, AuthorizationError> {
        let mut pending = self
            .pending
            .lock()
            .map_err(|_| AuthorizationError::Internal)?;
        let item = pending
            .get_mut(&receipt.decision_id)
            .ok_or(AuthorizationError::Conflict)?;
        if item.owner != peer.uid() {
            return Err(AuthorizationError::Forbidden);
        }
        if item.reporting {
            return Err(AuthorizationError::Conflict);
        }
        validate_receipt(&item.decision, item.accepted_backend, receipt)?;
        let mut event = receipt_event(peer, receipt, &item.decision, item.denial.as_ref())?;
        if let Some(review) = &item.review {
            review.annotate(&mut event)?;
        }
        if item
            .failed_receipt
            .as_ref()
            .is_some_and(|saved| saved.details != event.details)
        {
            return Err(AuthorizationError::Conflict);
        }
        let event = item.failed_receipt.take().unwrap_or(event);
        if item.running_task.is_some() {
            self.tasks.touch(item);
            item.running_task = None;
        }
        item.reporting = true;
        drop(pending);
        self.record_terminal(&receipt.decision_id, event)?;
        Ok(ReceiptAck {
            decision_id: receipt.decision_id.clone(),
            recorded: true,
        })
    }

    fn record_terminal(&self, id: &str, event: SecurityEvent) -> Result<(), AuthorizationError> {
        let result = self.sink.record(&event);
        let mut pending = self
            .pending
            .lock()
            .map_err(|_| AuthorizationError::Internal)?;
        if result.is_ok() {
            pending.remove(id);
        } else if let Some(item) = pending.get_mut(id) {
            item.failed_receipt = Some(event);
            item.reporting = false;
        }
        result
    }
}

fn host_finished_event(
    peer: PeerCredentials,
    decision: &Decision,
    now: u64,
    claimed: bool,
) -> Result<SecurityEvent, AuthorizationError> {
    let receipt = ExecutionReceipt {
        decision_id: decision.decision_id.clone(),
        request_id: decision.request_id.clone(),
        execution_id: decision.execution_id.clone(),
        approval: None,
        result: asc_daemon_protocol::authorization::ExecutionResult {
            error: Some("host did not execute the authorized invocation".into()),
            ..Default::default()
        },
        recorded_at: now,
    };
    let mut event = receipt_event(peer, &receipt, decision, None)?;
    event.details.insert("host_finished".into(), true.into());
    if claimed {
        // The wrapper may have been killed after producing side effects.
        event
            .details
            .insert("result".into(), serde_json::Value::Null);
        event
            .details
            .insert("execution_outcome".into(), "unknown".into());
    }
    Ok(event)
}

fn ensure_capacity(
    pending: &BTreeMap<String, PendingDecision>,
    owner: u32,
) -> Result<(), AuthorizationError> {
    // Keep a bounded reserve for undelivered shell receipts, separately from live calls.
    let (mut active, mut retained) = (0, 0);
    for item in pending.values().filter(|item| item.owner == owner) {
        if item.request.context.shell_handoff && (item.reporting || item.failed_receipt.is_some()) {
            retained += 1;
        } else {
            active += 1;
        }
    }
    if pending.len() >= MAX_PENDING_DECISIONS
        || active >= MAX_PENDING_PER_UID
        || active + retained >= 2 * MAX_PENDING_PER_UID
    {
        return Err(AuthorizationError::ResourceExhausted);
    }
    Ok(())
}

fn validate_receipt(
    decision: &Decision,
    accepted_backend: Option<BackendSelection>,
    receipt: &ExecutionReceipt,
) -> Result<(), AuthorizationError> {
    let result = &receipt.result;
    if receipt.request_id != decision.request_id
        || !result
            .evidence
            .matches_installation(accepted_backend, result.installed)
        || receipt.execution_id != decision.execution_id
        || (result.started && !result.installed)
        || (result.exit_code.is_some() && result.signal.is_some())
        || (!result.started && (result.exit_code.is_some() || result.signal.is_some()))
        || (result.started
            && matches!(
                decision.verdict,
                DecisionVerdict::Deny | DecisionVerdict::Defer
            ))
        || (result.started
            && decision.verdict == DecisionVerdict::StepUp
            && receipt.approval != Some(true))
        || (decision.verdict != DecisionVerdict::StepUp && receipt.approval.is_some())
    {
        return Err(AuthorizationError::InvalidArgument);
    }
    Ok(())
}

fn receipt_event(
    peer: PeerCredentials,
    receipt: &ExecutionReceipt,
    decision: &Decision,
    denial: Option<&Denial>,
) -> Result<SecurityEvent, AuthorizationError> {
    let serde_json::Value::Object(mut details) =
        serde_json::to_value(receipt).map_err(|_| AuthorizationError::Internal)?
    else {
        return Err(AuthorizationError::Internal);
    };
    details.insert(
        "policy_version".into(),
        decision.policy_version.clone().into(),
    );
    details.insert(
        "request_digest".into(),
        decision.request_digest.clone().into(),
    );
    details.insert(
        "principal".into(),
        serde_json::to_value(&decision.principal).map_err(|_| AuthorizationError::Internal)?,
    );
    details.insert(
        "verdict".into(),
        serde_json::to_value(decision.verdict).map_err(|_| AuthorizationError::Internal)?,
    );
    details.insert(
        "warnings".into(),
        serde_json::to_value(&decision.warnings).map_err(|_| AuthorizationError::Internal)?,
    );
    if let Some(denial) = denial {
        let serde_json::Value::Object(mut fields) =
            serde_json::to_value(denial).map_err(|_| AuthorizationError::Internal)?
        else {
            return Err(AuthorizationError::Internal);
        };
        fields.insert("message".into(), decision.reason.clone().into());
        details.insert("denial".into(), fields.into());
    }
    let mut event = SecurityEvent::new("authorization_receipt", "sandbox", details);
    event.uid = peer.uid();
    event.pid = peer.pid();
    event.run_id = Some(receipt.execution_id.clone());
    event.result = if receipt.result.started
        && receipt.result.exit_code == Some(0)
        && receipt.result.cancel_signal.is_none()
        && receipt.result.error.is_none()
    {
        EventResult::Succeeded
    } else {
        EventResult::Failed
    };
    Ok(event)
}

/// Safe runtime authorization failures for protocol projection.
#[derive(Debug, thiserror::Error)]
pub enum AuthorizationError {
    /// Request or receipt violates the shared contract.
    #[error("invalid authorization request or receipt")]
    InvalidArgument,
    /// The authenticated caller does not own the referenced decision.
    #[error("authorization decision belongs to another caller")]
    Forbidden,
    /// Unknown, expired or already reported decision.
    #[error("authorization decision is unavailable or already reported")]
    Conflict,
    /// A trusted valid policy snapshot is not currently available.
    #[error("authorization policy is unavailable")]
    Unavailable,
    /// Bounded pending receipt capacity is exhausted.
    #[error("authorization decision capacity is exhausted")]
    ResourceExhausted,
    /// Required receipt storage failed; partial writes are possible.
    #[error("failed to record authorization receipt; partial write is possible")]
    Storage,
    /// A process-owned dependency violated its contract.
    #[error("authorization could not be completed")]
    Internal,
}

#[cfg(test)]
mod tests {
    mod guardian;

    use super::*;
    use asc_daemon_protocol::authorization::ExecutionResult;
    use asc_daemon_protocol::authorization::{BackendEvidence, LandlockMode};
    use serde_json::json;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

    struct Evaluator {
        calls: AtomicUsize,
        verdict: DecisionVerdict,
    }
    impl AuthorizationEvaluator for Evaluator {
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
                effective_permissions: Some(request.context.combined_permissions().unwrap()),
                reason: "test".into(),
                permission_removals: vec![],
                approval_requirements: request
                    .context
                    .additional_permissions
                    .iter()
                    .cloned()
                    .map(
                        |target| asc_daemon_protocol::authorization::ApprovalRequirement {
                            target,
                            message: None,
                        },
                    )
                    .collect(),
                warnings: vec!["test warning".into()],
                require_files: vec![],
            };
            let denial =
                (self.verdict == DecisionVerdict::Deny).then_some(Denial::MissingPermission {
                    actions: &["network.use"],
                });
            Ok((decision, denial))
        }
    }
    #[derive(Default)]
    struct Sink {
        fails: AtomicBool,
        events: Mutex<Vec<SecurityEvent>>,
    }
    impl AuthorizationReceiptSink for Sink {
        fn record(&self, event: &SecurityEvent) -> Result<(), AuthorizationError> {
            if self.fails.load(Ordering::SeqCst) {
                return Err(AuthorizationError::Storage);
            }
            self.events.lock().unwrap().push(event.clone());
            Ok(())
        }
    }
    fn setup(verdict: DecisionVerdict) -> (AuthorizationService, Arc<Evaluator>, Arc<Sink>) {
        let evaluator = Arc::new(Evaluator {
            calls: AtomicUsize::new(0),
            verdict,
        });
        let sink = Arc::new(Sink::default());
        (
            AuthorizationService::new(evaluator.clone(), sink.clone()),
            evaluator,
            sink,
        )
    }
    fn request() -> OsAuthorizationRequest {
        OsAuthorizationRequest::new(
            "request-1".into(),
            serde_json::from_value(json!({
                "execution_id":"execution-1",
                "agent":{"agentType":"codex"},
                "launch":{"program":"python3","resolved_program":"/usr/bin/python3",
                    "args":["agent.py"],"cwd":"/work"},
                "requested_permissions":{"version":1,"filesystem":{"default":"deny","rules":[]},
                    "execution":{"deny_paths":[]},"network":{"mode":"off"}}
            }))
            .unwrap(),
        )
    }
    fn execution(decision: &Decision) -> ExecutionPlan {
        let mut launch = serde_json::to_value(&decision.launch).unwrap();
        launch["env"] = json!({"BOUND": "original"});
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

    fn receipt(decision: &Decision) -> ExecutionReceipt {
        ExecutionReceipt {
            decision_id: decision.decision_id.clone(),
            request_id: decision.request_id.clone(),
            execution_id: decision.execution_id.clone(),
            approval: None,
            recorded_at: 120,
            result: ExecutionResult {
                evidence: BackendEvidence::None,
                installed: true,
                started: true,
                exit_code: Some(0),
                signal: None,
                cancel_signal: None,
                error: None,
            },
        }
    }
    fn peer(uid: u32) -> PeerCredentials {
        PeerCredentials::new(uid, uid, 1234)
    }

    #[test]
    fn host_handoff_is_owner_bound_single_use_and_keeps_accepted_policy() {
        let (service, evaluator, _) = setup(DecisionVerdict::StepUp);
        let request = request();
        let decision = service.evaluate(peer(1000), &request, 100).unwrap();
        let mut claim = DecisionClaim {
            decision_id: decision.decision_id.clone(),
            run_id: None,
            phase: ClaimPhase::Execute,
            execution: None,
        };
        assert!(service.claim(peer(1000), &claim, 101).is_err());
        claim.phase = ClaimPhase::Accept;
        claim.execution = Some(execution(&decision));
        claim
            .execution
            .as_mut()
            .unwrap()
            .spec
            .launch
            .args
            .push("tampered".into());
        assert!(service.claim(peer(1000), &claim, 101).is_err());
        let mut bound = execution(&decision);
        bound.backend = BackendSelection::LinuxSandbox(
            asc_daemon_protocol::authorization::LinuxSandboxOptions {
                landlock: LandlockMode::Required,
            },
        );
        claim.execution = Some(bound.clone());
        assert!(matches!(
            service.claim(peer(1001), &claim, 101),
            Err(AuthorizationError::Forbidden)
        ));
        assert!(
            service
                .claim(peer(1000), &claim, 101)
                .unwrap()
                .authorization
                .is_none()
        );
        assert!(service.claim(peer(1000), &claim, 102).is_err());
        // New requests and cleanup cannot invalidate an invocation already waiting for approval.
        service.evaluate(peer(1000), &request, 200_000).unwrap();
        claim.execution = None;
        claim.phase = ClaimPhase::ExecuteShell;
        assert!(service.claim(peer(1000), &claim, 200_001).is_err());
        claim.phase = ClaimPhase::Execute;
        let accepted = service
            .claim(peer(1000), &claim, 200_001)
            .unwrap()
            .authorization
            .unwrap();
        assert_eq!(accepted.execution, bound);
        assert_eq!(accepted.request, request);
        assert_eq!(accepted.decision, decision);
        assert_eq!(accepted.accepted_at, 101);
        assert!(service.claim(peer(1000), &claim, 200_002).is_err());
        claim.execution = None;
        let mut report = receipt(&decision);
        report.approval = Some(true);
        claim.phase = ClaimPhase::Abandon;
        assert!(service.report(peer(1000), &report).is_err());
        report.result.evidence = BackendEvidence::LinuxSandbox {
            landlock: asc_daemon_protocol::authorization::LandlockStatus::Skipped {
                reason: "LSM disabled".into(),
            },
        };
        assert!(service.report(peer(1000), &report).is_err());
        report.result.evidence = BackendEvidence::LinuxSandbox {
            landlock: asc_daemon_protocol::authorization::LandlockStatus::Enforced { abi: 3 },
        };
        service.report(peer(1000), &report).unwrap();
        assert!(
            service
                .claim(peer(1000), &claim, 200_004)
                .unwrap()
                .authorization
                .is_none()
        );
        assert_eq!(evaluator.calls.load(Ordering::SeqCst), 2);
    }

    #[test]
    fn late_acceptance_and_nonexecutable_handoffs_are_rejected() {
        for verdict in [
            DecisionVerdict::Allow,
            DecisionVerdict::Deny,
            DecisionVerdict::Defer,
        ] {
            let (service, _, _) = setup(verdict);
            let decision = service.evaluate(peer(1000), &request(), 100).unwrap();
            let claim = DecisionClaim {
                decision_id: decision.decision_id.clone(),
                run_id: None,
                phase: ClaimPhase::Accept,
                execution: Some(execution(&decision)),
            };
            assert!(service.claim(peer(1000), &claim, 161).is_err());
            if verdict != DecisionVerdict::Allow {
                assert!(service.claim(peer(1000), &claim, 101).is_err());
            }
        }
    }

    fn shell_request() -> OsAuthorizationRequest {
        let mut request = request();
        request.context.shell_handoff = true;
        request
    }

    #[test]
    fn idle_sweep_releases_interrupted_and_unclaimed_shells_at_expiry() {
        let (service, _, _) = setup(DecisionVerdict::Allow);
        let peer = peer(1000);
        // A direct PEP may still be running after the decision expires.
        let direct = service.evaluate(peer, &request(), 100).unwrap();
        for i in 1..MAX_PENDING_PER_UID {
            let decision = service.evaluate(peer, &shell_request(), 100).unwrap();
            if i % 2 == 0 {
                let mut plan = execution(&decision);
                plan.spec.launch.env.clear();
                let claim = DecisionClaim {
                    phase: ClaimPhase::AcceptShell,
                    decision_id: decision.decision_id,
                    execution: Some(plan),
                    run_id: None,
                };
                service.claim(peer, &claim, 101).unwrap();
            }
        }
        assert!(matches!(
            service.evaluate(peer, &shell_request(), 159),
            Err(AuthorizationError::ResourceExhausted)
        ));
        service.reap_shell_receipts(159).unwrap();
        assert_eq!(service.pending.lock().unwrap().len(), MAX_PENDING_PER_UID);
        service.reap_shell_receipts(160).unwrap();
        assert_eq!(service.pending.lock().unwrap().len(), 1);
        let mut late = receipt(&direct);
        late.recorded_at = 161;
        assert!(service.report(peer, &late).unwrap().recorded);
        service.evaluate(peer, &shell_request(), 161).unwrap();
    }

    #[test]
    fn idle_sweep_retries_a_preparation_failure_even_after_expiry() {
        let (service, _, sink) = setup(DecisionVerdict::Allow);
        let peer = peer(1000);
        let decision = service.evaluate(peer, &shell_request(), 100).unwrap();
        let mut failed = receipt(&decision);
        failed.result = ExecutionResult {
            error: Some("preflight failed".into()),
            ..Default::default()
        };
        sink.fails.store(true, Ordering::SeqCst);
        assert!(matches!(
            service.report(peer, &failed),
            Err(AuthorizationError::Storage)
        ));
        sink.fails.store(false, Ordering::SeqCst);
        service.reap_shell_receipts(decision.expires_at).unwrap();
        assert!(service.pending.lock().unwrap().is_empty());
        assert_eq!(
            sink.events.lock().unwrap()[0].details["result"]["error"],
            "preflight failed"
        );
    }

    #[test]
    fn expiring_handoffs_require_an_executable_decision_and_release_capacity() {
        let (service, _, _) = setup(DecisionVerdict::StepUp);
        let decision = service.evaluate(peer(1000), &shell_request(), 100).unwrap();
        let mut plan = execution(&decision);
        plan.spec.launch.env.clear();
        let mut claim = DecisionClaim {
            decision_id: decision.decision_id.clone(),
            run_id: None,
            phase: ClaimPhase::AcceptShell,
            execution: Some(plan),
        };
        assert!(service.claim(peer(1000), &claim, 101).is_err());

        let (service, _, _) = setup(DecisionVerdict::Allow);
        let mut last = None;
        for _ in 0..MAX_PENDING_PER_UID {
            let decision = service.evaluate(peer(1000), &shell_request(), 100).unwrap();
            claim.decision_id.clone_from(&decision.decision_id);
            let mut plan = execution(&decision);
            plan.spec.launch.env.clear();
            claim.execution = Some(plan);
            service.claim(peer(1000), &claim, 101).unwrap();
            last = Some(decision);
        }
        assert!(service.evaluate(peer(1000), &request(), 159).is_err());
        let decision = last.unwrap();
        claim.execution = None;
        claim.phase = ClaimPhase::Execute;
        assert!(service.claim(peer(1000), &claim, 159).is_err());
        claim.phase = ClaimPhase::ExecuteShell;
        assert!(
            service
                .claim(peer(1000), &claim, decision.expires_at)
                .is_err()
        );
        service
            .evaluate(peer(1000), &request(), decision.expires_at)
            .unwrap();
        assert_eq!(service.pending.lock().unwrap().len(), 1);
    }

    #[test]
    fn shell_handoff_leaves_environment_to_the_one_time_launcher() {
        let (service, _, _) = setup(DecisionVerdict::Allow);
        let launcher = PeerCredentials::new(1000, 1000, std::process::id());
        let decision = service.evaluate(launcher, &shell_request(), 100).unwrap();
        let mut claim = DecisionClaim {
            decision_id: decision.decision_id.clone(),
            run_id: None,
            phase: ClaimPhase::AcceptShell,
            execution: Some(execution(&decision)),
        };
        assert!(service.claim(peer(1000), &claim, 101).is_err());
        claim.execution.as_mut().unwrap().spec.launch.env.clear();
        claim.phase = ClaimPhase::Accept;
        assert!(service.claim(peer(1000), &claim, 101).is_err());
        claim.phase = ClaimPhase::AcceptShell;
        service.claim(peer(1000), &claim, 101).unwrap();
        claim.execution = None;
        claim.phase = ClaimPhase::ExecuteShell;
        let accepted = service
            .claim(launcher, &claim, 102)
            .unwrap()
            .authorization
            .unwrap();
        assert!(accepted.execution.spec.launch.env.is_empty());
        assert!(service.claim(peer(1000), &claim, 103).is_err());
    }

    fn claim_shell(
        service: &AuthorizationService,
        launcher: PeerCredentials,
        pidfd: Option<Arc<std::os::fd::OwnedFd>>,
    ) -> Decision {
        let decision = service.evaluate(launcher, &shell_request(), 100).unwrap();
        let mut plan = execution(&decision);
        plan.spec.launch.env.clear();
        let mut claim = DecisionClaim {
            decision_id: decision.decision_id.clone(),
            phase: ClaimPhase::AcceptShell,
            execution: Some(plan),
            run_id: None,
        };
        service.claim(launcher, &claim, 101).unwrap();
        claim.phase = ClaimPhase::ExecuteShell;
        claim.execution = None;
        service
            .claim_with_pidfd(launcher, &claim, 102, pidfd)
            .unwrap();
        decision
    }

    #[test]
    fn exited_shell_releases_quota_and_live_shell_outlives_decision_expiry() {
        let child = std::process::Command::new("sleep")
            .arg("60")
            .spawn()
            .unwrap();
        verify_shell_exit_receipts(child, None);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn shell_pidfd_keeps_live_quota_and_records_exit() {
        use rustix::process::{Pid, PidfdFlags, pidfd_open};

        let mut child = std::process::Command::new("sleep")
            .arg("60")
            .spawn()
            .unwrap();
        match pidfd_open(Pid::from_child(&child), PidfdFlags::empty()) {
            Ok(fd) => verify_shell_exit_receipts(child, Some(Arc::new(fd))),
            Err(error) => {
                child.kill().unwrap();
                child.wait().unwrap();
                assert_eq!(error, rustix::io::Errno::NOSYS, "pidfd_open failed");
            }
        }
    }

    fn verify_shell_exit_receipts(
        mut child: std::process::Child,
        pidfd: Option<Arc<std::os::fd::OwnedFd>>,
    ) {
        let (service, _, sink) = setup(DecisionVerdict::Allow);
        let launcher = PeerCredentials::new(1000, 1000, child.id());
        let decisions: Vec<_> = (0..MAX_PENDING_PER_UID)
            .map(|_| claim_shell(&service, launcher, pidfd.clone()))
            .collect();
        service.reap_shell_receipts(100_000).unwrap();
        assert!(sink.events.lock().unwrap().is_empty());
        assert!(matches!(
            service.evaluate(launcher, &request(), 100_000),
            Err(AuthorizationError::ResourceExhausted)
        ));
        child.kill().unwrap();
        child.wait().unwrap();
        service.reap_shell_receipts(100_001).unwrap();
        service.reap_shell_receipts(100_002).unwrap();
        let events = sink.events.lock().unwrap();
        assert_eq!(events.len(), MAX_PENDING_PER_UID);
        assert!(events.iter().all(|event| {
            event.pid == launcher.pid() && event.details["execution_outcome"] == "unknown"
        }));
        drop(events);
        assert!(service.evaluate(launcher, &request(), 100_002).is_ok());
        let replay = DecisionClaim {
            decision_id: decisions[0].decision_id.clone(),
            phase: ClaimPhase::ExecuteShell,
            execution: None,
            run_id: None,
        };
        assert!(
            service
                .claim_with_pidfd(launcher, &replay, 100_002, pidfd)
                .is_err()
        );
    }

    #[test]
    fn failed_shell_receipts_release_active_quota_and_retry_the_exact_event() {
        let (service, _, sink) = setup(DecisionVerdict::Allow);
        let launcher = PeerCredentials::new(1000, 1000, std::process::id());
        let mut decisions = Vec::new();
        for _ in 0..MAX_PENDING_PER_UID {
            decisions.push(claim_shell(&service, launcher, None));
        }
        sink.fails.store(true, Ordering::SeqCst);
        for decision in &decisions {
            assert!(matches!(
                service.report(launcher, &receipt(decision)),
                Err(AuthorizationError::Storage)
            ));
        }
        let saved = service.pending.lock().unwrap()[&decisions[0].decision_id]
            .failed_receipt
            .clone()
            .unwrap();
        assert!(matches!(
            service.reap_shell_receipts(200),
            Err(AuthorizationError::Storage)
        ));
        assert!(service.evaluate(launcher, &request(), 201).is_ok());
        let replay = DecisionClaim {
            decision_id: decisions[0].decision_id.clone(),
            phase: ClaimPhase::ExecuteShell,
            execution: None,
            run_id: None,
        };
        assert!(service.claim(launcher, &replay, 201).is_err());
        sink.fails.store(false, Ordering::SeqCst);
        service.reap_shell_receipts(202).unwrap();
        service.reap_shell_receipts(203).unwrap();
        let events = sink.events.lock().unwrap();
        assert_eq!(events.len(), MAX_PENDING_PER_UID);
        assert!(events.contains(&saved));
    }

    #[test]
    fn declined_host_handoff_can_only_be_reported_not_executed_again() {
        let (service, _, sink) = setup(DecisionVerdict::StepUp);
        let decision = service.evaluate(peer(1000), &request(), 100).unwrap();
        let mut claim = DecisionClaim {
            decision_id: decision.decision_id.clone(),
            run_id: None,
            phase: ClaimPhase::Accept,
            execution: Some(execution(&decision)),
        };
        service.claim(peer(1000), &claim, 101).unwrap();
        claim.execution = None;
        claim.phase = ClaimPhase::Abandon;
        assert!(
            service
                .claim(peer(1000), &claim, 500)
                .unwrap()
                .authorization
                .is_none()
        );
        claim.execution = None;
        claim.phase = ClaimPhase::Execute;
        assert!(service.claim(peer(1000), &claim, 501).is_err());
        let mut report = receipt(&decision);
        report.approval = Some(false);
        report.result = ExecutionResult::default();
        assert!(service.report(peer(1000), &report).is_err());
        assert_eq!(sink.events.lock().unwrap().len(), 1);
    }

    #[test]
    fn run_cleanup_keeps_other_approvals_and_claimed_execution() {
        let (service, _, sink) = setup(DecisionVerdict::StepUp);
        let accepted = |run: &str| {
            let decision = service.evaluate(peer(1000), &request(), 100).unwrap();
            service
                .claim(
                    peer(1000),
                    &DecisionClaim {
                        decision_id: decision.decision_id.clone(),
                        run_id: Some(run.into()),
                        phase: ClaimPhase::Accept,
                        execution: Some(execution(&decision)),
                    },
                    101,
                )
                .unwrap();
            decision.decision_id
        };
        let skipped = accepted("foreground");
        let waiting = accepted("waiting");
        let finish = DecisionClaim {
            decision_id: String::new(),
            phase: ClaimPhase::FinishRun,
            execution: None,
            run_id: Some("foreground".into()),
        };
        service.claim(peer(1001), &finish, 200_000).unwrap();
        assert!(sink.events.lock().unwrap().is_empty());
        service.claim(peer(1000), &finish, 200_000).unwrap();
        service.claim(peer(1000), &finish, 200_001).unwrap();
        let mut take = DecisionClaim {
            decision_id: skipped,
            phase: ClaimPhase::Execute,
            execution: None,
            run_id: None,
        };
        assert!(service.claim(peer(1000), &take, 200_002).is_err());
        take.decision_id = waiting;
        assert!(
            service
                .claim(peer(1000), &take, 200_002)
                .unwrap()
                .authorization
                .is_some()
        );
        service
            .claim(
                peer(1000),
                &DecisionClaim {
                    run_id: Some("waiting".into()),
                    ..finish
                },
                200_003,
            )
            .unwrap();
        assert_eq!(sink.events.lock().unwrap().len(), 1);
        take.phase = ClaimPhase::Abandon;
        service.claim(peer(1000), &take, 200_004).unwrap();
        service.claim(peer(1000), &take, 200_005).unwrap();
        let events = sink.events.lock().unwrap();
        assert_eq!(events.len(), 2);
        assert_eq!(events[0].details["result"]["started"], false);
        assert_eq!(events[1].details["execution_outcome"], "unknown");
        assert!(events[1].details["result"].is_null());
        assert!(service.pending.lock().unwrap().is_empty());
    }

    #[test]
    fn receipt_binds_authenticated_owner_and_records_once() {
        let (service, evaluator, sink) = setup(DecisionVerdict::Allow);
        let decision = service.evaluate(peer(1000), &request(), 100).unwrap();
        let mut receipt = receipt(&decision);
        assert!(matches!(
            service.report(peer(1001), &receipt),
            Err(AuthorizationError::Forbidden)
        ));
        receipt.execution_id = "another-execution".into();
        assert!(matches!(
            service.report(peer(1000), &receipt),
            Err(AuthorizationError::InvalidArgument)
        ));
        receipt.execution_id = decision.execution_id.clone();
        let ack = service.report(peer(1000), &receipt).unwrap();
        assert!(ack.recorded);
        assert_eq!(ack.decision_id, decision.decision_id);
        assert!(matches!(
            service.report(peer(1000), &receipt),
            Err(AuthorizationError::Conflict)
        ));
        assert_eq!(evaluator.calls.load(Ordering::SeqCst), 1);
        let events = sink.events.lock().unwrap();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].uid, 1000);
        assert_eq!(events[0].pid, 1234);
        assert_eq!(events[0].run_id.as_deref(), Some("execution-1"));
        assert_eq!(events[0].details["decision_id"], decision.decision_id);
        assert_eq!(events[0].details["policy_version"], "publication-1");
        assert_eq!(events[0].details["principal"]["agentType"], "codex");
        assert_eq!(events[0].details["warnings"], json!(["test warning"]));
        assert!(!events[0].details.contains_key("denial"));
    }

    #[test]
    fn failed_storage_cannot_ack_or_rerun_authorization() {
        let (service, evaluator, sink) = setup(DecisionVerdict::Allow);
        let decision = service.evaluate(peer(1000), &request(), 100).unwrap();
        let receipt = receipt(&decision);
        sink.fails.store(true, Ordering::SeqCst);
        assert!(matches!(
            service.report(peer(1000), &receipt),
            Err(AuthorizationError::Storage)
        ));
        assert!(sink.events.lock().unwrap().is_empty());
        sink.fails.store(false, Ordering::SeqCst);
        assert!(service.report(peer(1000), &receipt).unwrap().recorded);
        assert_eq!(evaluator.calls.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn host_finish_retries_the_original_executor_receipt_after_a_storage_failure() {
        let (service, _, sink) = setup(DecisionVerdict::Allow);
        let executor = peer(1000);
        let decision = service.evaluate(executor, &request(), 100).unwrap();
        let mut claim = DecisionClaim {
            decision_id: decision.decision_id.clone(),
            phase: ClaimPhase::Accept,
            execution: Some(execution(&decision)),
            run_id: None,
        };
        service.claim(executor, &claim, 101).unwrap();
        claim.phase = ClaimPhase::Execute;
        claim.execution = None;
        service.claim(executor, &claim, 102).unwrap();
        let mut report = receipt(&decision);
        sink.fails.store(true, Ordering::SeqCst);
        assert!(matches!(
            service.report(executor, &report),
            Err(AuthorizationError::Storage)
        ));
        report.result.exit_code = Some(1);
        assert!(matches!(
            service.report(executor, &report),
            Err(AuthorizationError::Conflict)
        ));
        sink.fails.store(false, Ordering::SeqCst);
        claim.phase = ClaimPhase::Abandon;
        service
            .claim(PeerCredentials::new(1000, 1000, 9999), &claim, 130)
            .unwrap();
        let events = sink.events.lock().unwrap();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].pid, executor.pid());
        assert_eq!(events[0].details["result"]["exit_code"], 0);
        assert!(!events[0].details.contains_key("host_finished"));
    }

    #[test]
    fn step_up_requires_approval_and_denied_targets_cannot_start() {
        let (service, _, _) = setup(DecisionVerdict::StepUp);
        let decision = service.evaluate(peer(1000), &request(), 100).unwrap();
        let mut report = receipt(&decision);
        assert!(matches!(
            service.report(peer(1000), &report),
            Err(AuthorizationError::InvalidArgument)
        ));
        report.approval = Some(true);
        assert!(service.report(peer(1000), &report).is_ok());
        for verdict in [DecisionVerdict::Deny, DecisionVerdict::Defer] {
            let (service, _, sink) = setup(verdict);
            let decision = service.evaluate(peer(1000), &request(), 100).unwrap();
            let mut report = receipt(&decision);
            assert!(matches!(
                service.report(peer(1000), &report),
                Err(AuthorizationError::InvalidArgument)
            ));
            assert!(sink.events.lock().unwrap().is_empty());
            report.result = ExecutionResult {
                error: Some("caller supplied explanation".into()),
                ..Default::default()
            };
            assert!(service.report(peer(1000), &report).unwrap().recorded);
            let events = sink.events.lock().unwrap();
            assert_eq!(events.len(), 1);
            let details = &events[0].details;
            assert_eq!(details["result"]["error"], "caller supplied explanation");
            if verdict == DecisionVerdict::Deny {
                assert_eq!(
                    details["denial"],
                    json!({
                        "reason_code": "missing_permission",
                        "actions": ["network.use"],
                        "message": "test"
                    })
                );
            } else {
                assert!(!details.contains_key("denial"));
            }
        }
    }

    #[test]
    fn completed_fact_deferrals_do_not_exhaust_decision_capacity() {
        let (service, _, _) = setup(DecisionVerdict::Defer);
        for _ in 0..MAX_PENDING_PER_UID + 2 {
            let decision = service.evaluate(peer(1000), &request(), 100).unwrap();
            let mut report = receipt(&decision);
            report.result = ExecutionResult::default();
            service.report(peer(1000), &report).unwrap();
        }
        assert!(service.pending.lock().unwrap().is_empty());
    }

    #[test]
    fn decision_capacity_is_bounded_per_uid_and_expired_entries_are_reclaimed() {
        let (service, evaluator, _) = setup(DecisionVerdict::Allow);
        for _ in 0..MAX_PENDING_PER_UID {
            service.evaluate(peer(1000), &request(), 100).unwrap();
        }
        assert!(matches!(
            service.evaluate(peer(1000), &request(), 100),
            Err(AuthorizationError::ResourceExhausted)
        ));
        assert_eq!(evaluator.calls.load(Ordering::SeqCst), MAX_PENDING_PER_UID);
        service.evaluate(peer(1001), &request(), 100).unwrap();
        service
            .evaluate(peer(1000), &request(), 200 + RECEIPT_GRACE_SECONDS)
            .unwrap();
    }
}
