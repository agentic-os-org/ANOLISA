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
// A host may stop before resuming the shell. Bound the lifetime of its pinned plan.
const APPROVAL_TTL_SECONDS: u64 = 300;
const MAX_PENDING_APPROVALS_PER_UID: usize = 32;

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
    peer: PeerCredentials,
    request: OsAuthorizationRequest,
    decision: Decision,
    denial: Option<Denial>,
    accepted_at: Option<u64>,
    shell_expires_at: u64,
    // Present only between successful preparation and one matching resume.
    shell_input_digest: Option<String>,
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
            || self.request.context.shell_handoff
            || !matches!(claim.phase, ClaimPhase::Accept | ClaimPhase::AcceptAuto)
        {
            return Err(AuthorizationError::Conflict);
        }
        let execution = claim
            .execution
            .as_ref()
            .ok_or(AuthorizationError::InvalidArgument)?;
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

    /// Accepts the original shell decision before an optional approval prompt.
    fn prepare_shell(
        &mut self,
        claim: &DecisionClaim,
        now: u64,
        approval_full: bool,
    ) -> Result<(), AuthorizationError> {
        if self.accepted_at.is_some()
            || self.decision.expires_at <= now
            || !self.request.context.shell_handoff
            || claim.phase != ClaimPhase::PrepareShell
            || !matches!(
                self.decision.verdict,
                DecisionVerdict::Allow | DecisionVerdict::Modify | DecisionVerdict::StepUp
            )
        {
            return Err(AuthorizationError::Conflict);
        }
        let execution = claim
            .execution
            .as_ref()
            .ok_or(AuthorizationError::InvalidArgument)?;
        if !execution.spec.launch.env.is_empty() {
            return Err(AuthorizationError::Conflict);
        }
        self.decision
            .validate_execution(&execution.spec)
            .map_err(|_| AuthorizationError::Conflict)?;
        let shell_expires_at = if self.decision.verdict == DecisionVerdict::StepUp {
            if approval_full {
                return Err(AuthorizationError::ResourceExhausted);
            }
            now.saturating_add(APPROVAL_TTL_SECONDS)
        } else {
            self.decision.expires_at
        };
        self.execution = Some(execution.clone());
        self.accepted_backend = Some(execution.backend);
        self.accepted_at = Some(now);
        self.shell_expires_at = shell_expires_at;
        self.shell_input_digest
            .clone_from(&claim.shell_input_digest);
        Ok(())
    }

    /// Binds the host outcome to the prepared decision without re-evaluating it.
    fn resume_shell(&mut self, claim: &DecisionClaim) -> Result<(), AuthorizationError> {
        if self.shell_input_digest.is_none() || self.shell_input_digest != claim.shell_input_digest
        {
            return Err(AuthorizationError::Conflict);
        }
        self.shell_input_digest = None;
        Ok(())
    }

    fn unclaimed_expired(&self, now: u64) -> bool {
        if !self.request.context.shell_handoff
            || self.claimed
            || self.reporting
            || self.failed_receipt.is_some()
        {
            return false;
        }
        if self.accepted_at.is_some() {
            now >= self.shell_expires_at
        } else {
            self.decision.expires_at <= now
        }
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
            if self.shell_input_digest.is_some() {
                return Err(AuthorizationError::Conflict);
            }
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

    fn finish_event(
        &mut self,
        peer: PeerCredentials,
        now: u64,
    ) -> Result<SecurityEvent, AuthorizationError> {
        if self.accepted_at.is_none() {
            return Err(AuthorizationError::Conflict);
        }
        let event = if let Some(event) = self.failed_receipt.take() {
            event
        } else {
            host_finished_event(peer, self, now)?
        };
        self.execution = None;
        self.reporting = true;
        Ok(event)
    }
}

fn pending_approvals(pending: &BTreeMap<String, PendingDecision>, owner: u32, now: u64) -> usize {
    pending
        .values()
        .filter(|item| {
            item.owner == owner
                && item.decision.verdict == DecisionVerdict::StepUp
                && item.shell_input_digest.is_some()
                && item.shell_expires_at > now
                && !item.reporting
                && item.failed_receipt.is_none()
        })
        .count()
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
        let mut expired_receipts = Vec::new();
        let mut sweep_result = Ok(());
        let capacity = {
            let mut pending = self
                .pending
                .lock()
                .map_err(|_| AuthorizationError::Internal)?;
            pending.retain(|_, item| {
                if item.request.context.shell_handoff {
                    // The background reaper handles all shell owners. A foreground request
                    // must not inherit another UID's receipt latency or storage failures.
                    if item.owner != peer.uid() {
                        return true;
                    }
                    if item.unclaimed_expired(now) {
                        if item.accepted_at.is_some()
                            && item.decision.verdict == DecisionVerdict::StepUp
                        {
                            match item.finish_event(item.peer, now) {
                                Ok(event) => expired_receipts
                                    .push((item.decision.decision_id.clone(), event)),
                                Err(error) => sweep_result = Err(error),
                            }
                            return true;
                        }
                        return false;
                    }
                    return true;
                }
                item.reporting
                    || item.accepted_at.is_some()
                    || item
                        .decision
                        .expires_at
                        .saturating_add(RECEIPT_GRACE_SECONDS)
                        >= now
            });
            // Drain every receipt marked as reporting, even if this caller is at capacity.
            ensure_capacity(&pending, peer.uid(), request)
        };
        for (id, event) in expired_receipts {
            match self.record_terminal(&id, event) {
                // The reaper retries the saved receipt independently of this request.
                Err(AuthorizationError::Storage) => tracing::warn!(
                    target: "asc_process_diagnostic",
                    "failed to store expired shell receipt, queued for retry"
                ),
                result => sweep_result = sweep_result.and(result),
            }
        }
        sweep_result?;
        capacity?;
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
        ensure_capacity(&pending, peer.uid(), request)?;
        if pending.contains_key(&decision.decision_id) {
            return Err(AuthorizationError::Internal);
        }
        pending.insert(
            decision.decision_id.clone(),
            PendingDecision {
                owner: peer.uid(),
                peer,
                request: request.clone(),
                decision: decision.clone(),
                denial: denial.filter(|_| decision.verdict == DecisionVerdict::Deny),
                accepted_at: None,
                shell_expires_at: 0,
                shell_input_digest: None,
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
        let phase = claim.phase;
        validate_claim(claim, phase)?;
        let mut response = ClaimResponse {
            decision_id: claim.decision_id.clone(),
            verdict: None,
            authorization: None,
        };
        let mut pending = self
            .pending
            .lock()
            .map_err(|_| AuthorizationError::Internal)?;
        let Some(id) = Self::claim_lookup(&pending, peer, claim, phase)? else {
            return Ok(response);
        };
        let finish = matches!(phase, ClaimPhase::Abandon | ClaimPhase::FinishRun);
        let approval_full = phase == ClaimPhase::PrepareShell
            && pending_approvals(&pending, peer.uid(), now) >= MAX_PENDING_APPROVALS_PER_UID;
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
            if item.decision.verdict == DecisionVerdict::StepUp && item.accepted_at.is_some() {
                let event = item.finish_event(item.peer, now)?;
                drop(pending);
                self.record_terminal(&id, event)?;
            } else {
                pending.remove(&id);
            }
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
        match phase {
            ClaimPhase::Accept | ClaimPhase::AcceptAuto => {
                item.accept(claim, now)?;
                self.tasks.touch(item);
            }
            ClaimPhase::ManualFallback => item.cancel_auto_review()?,
            ClaimPhase::PrepareShell => match item.prepare_shell(claim, now, approval_full) {
                Err(AuthorizationError::ResourceExhausted) => {
                    let event =
                        unstarted_event(peer, item, now, "shell approval capacity exhausted")?;
                    item.reporting = true;
                    drop(pending);
                    self.record_terminal(&id, event)?;
                    return Err(AuthorizationError::ResourceExhausted);
                }
                result => result?,
            },
            ClaimPhase::ResumeShell => {
                item.resume_shell(claim)?;
                response.decision_id = id;
                response.verdict = Some(item.decision.verdict);
                return Ok(response);
            }
            ClaimPhase::FinishRun | ClaimPhase::Abandon => {
                let event = item.finish_event(peer, now)?;
                drop(pending);
                self.record_terminal(&id, event)?;
                return Ok(response);
            }
            ClaimPhase::Execute | ClaimPhase::ExecuteShell => {
                response.authorization = Some(self.tasks.execute(item, peer, phase, pidfd)?);
            }
        }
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
        let event = receipt_event(peer, receipt, item)?;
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

    fn claim_lookup(
        pending: &BTreeMap<String, PendingDecision>,
        peer: PeerCredentials,
        claim: &DecisionClaim,
        phase: ClaimPhase,
    ) -> Result<Option<String>, AuthorizationError> {
        if phase == ClaimPhase::FinishRun {
            let run = claim
                .run_id
                .as_deref()
                .ok_or(AuthorizationError::InvalidArgument)?;
            let Some((id, _)) = pending.iter().find(|(_, item)| {
                item.owner == peer.uid() && item.run_id.as_deref() == Some(run) && !item.claimed
            }) else {
                return Ok(None);
            };
            return Ok(Some(id.clone()));
        }
        if phase == ClaimPhase::ResumeShell {
            let execution_id = claim.execution_id.as_str();
            let mut matches = pending.iter().filter(|(_, item)| {
                item.owner == peer.uid()
                    && item.request.context.shell_handoff
                    && item.decision.execution_id == execution_id
            });
            let (id, _) = matches.next().ok_or(AuthorizationError::NotFound)?;
            if matches.next().is_some() {
                return Err(AuthorizationError::Conflict);
            }
            return Ok(Some(id.clone()));
        }
        Ok(Some(claim.decision_id.clone()))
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

fn unstarted_event(
    peer: PeerCredentials,
    item: &PendingDecision,
    now: u64,
    reason: &str,
) -> Result<SecurityEvent, AuthorizationError> {
    let decision = &item.decision;
    let receipt = ExecutionReceipt {
        decision_id: decision.decision_id.clone(),
        request_id: decision.request_id.clone(),
        execution_id: decision.execution_id.clone(),
        approval: None,
        result: asc_daemon_protocol::authorization::ExecutionResult {
            error: Some(reason.into()),
            ..Default::default()
        },
        recorded_at: now,
    };
    receipt_event(peer, &receipt, item)
}

fn host_finished_event(
    peer: PeerCredentials,
    item: &PendingDecision,
    now: u64,
) -> Result<SecurityEvent, AuthorizationError> {
    let mut event = unstarted_event(
        peer,
        item,
        now,
        "host did not execute the authorized invocation",
    )?;
    event.details.insert("host_finished".into(), true.into());
    if item.claimed {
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

fn validate_claim(claim: &DecisionClaim, phase: ClaimPhase) -> Result<(), AuthorizationError> {
    let valid_ids = match phase {
        ClaimPhase::ResumeShell => claim.decision_id.is_empty() && !claim.execution_id.is_empty(),
        ClaimPhase::FinishRun => claim.decision_id.is_empty() && claim.execution_id.is_empty(),
        _ => !claim.decision_id.is_empty() && claim.execution_id.is_empty(),
    };
    let accepting_command = matches!(phase, ClaimPhase::Accept | ClaimPhase::AcceptAuto);
    let accepts_plan = accepting_command || phase == ClaimPhase::PrepareShell;
    if claim
        .run_id
        .as_ref()
        .is_some_and(|id| id.is_empty() || id.len() > 128)
        || claim.decision_id.len() > 256
        || claim.execution_id.len() > 256
        || claim.shell_input_digest.is_some()
            != matches!(phase, ClaimPhase::PrepareShell | ClaimPhase::ResumeShell)
        || claim.shell_input_digest.as_ref().is_some_and(|digest| {
            digest.len() != 64 || !digest.bytes().all(|b| b.is_ascii_hexdigit())
        })
        || (!accepts_plan && claim.execution.is_some())
        || (!accepting_command && phase != ClaimPhase::FinishRun && claim.run_id.is_some())
        || !valid_ids
    {
        return Err(AuthorizationError::InvalidArgument);
    }
    Ok(())
}

fn ensure_capacity(
    pending: &BTreeMap<String, PendingDecision>,
    owner: u32,
    request: &OsAuthorizationRequest,
) -> Result<(), AuthorizationError> {
    // Keep a bounded reserve for undelivered shell receipts, separately from live calls.
    let (mut active, mut retained) = (0, 0);
    for item in pending.values().filter(|item| item.owner == owner) {
        // Check both before evaluation and under the insertion lock after the PDP returns.
        if request.context.shell_handoff
            && item.request.context.shell_handoff
            && item.decision.execution_id == request.context.execution_id
        {
            return Err(AuthorizationError::Conflict);
        }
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
    item: &PendingDecision,
) -> Result<SecurityEvent, AuthorizationError> {
    let decision = &item.decision;
    let serde_json::Value::Object(mut details) =
        serde_json::to_value(receipt).map_err(|_| AuthorizationError::Internal)?
    else {
        return Err(AuthorizationError::Internal);
    };
    if item.request.context.shell_handoff && decision.verdict == DecisionVerdict::StepUp {
        // Only resume consumes the digest of a prepared shell. Preserve that approval
        // even if the launcher never starts or exits before it can report.
        let approved = item.accepted_at.is_some() && item.shell_input_digest.is_none();
        if receipt.approval.is_some() && receipt.approval != approved.then_some(true) {
            return Err(AuthorizationError::InvalidArgument);
        }
        if approved {
            details.insert("approval".into(), true.into());
        }
    }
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
    if let Some(denial) = &item.denial {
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
    if let Some(review) = &item.review {
        review.annotate(&mut event)?;
    }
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
    /// No prepared shell decision exists for this original execution.
    #[error("authorization shell handoff not found")]
    NotFound,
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
            execution_id: String::new(),
            shell_input_digest: None,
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
                execution_id: String::new(),
                shell_input_digest: None,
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
        shell_request_for("execution-1", "agent.py")
    }

    fn shell_request_for(execution_id: &str, arg: &str) -> OsAuthorizationRequest {
        let mut request = request();
        request.context.shell_handoff = true;
        request.context.execution_id = execution_id.into();
        request.context.launch.args = vec![arg.into()];
        request
    }

    fn shell_plan(decision: &Decision) -> ExecutionPlan {
        let mut plan = execution(decision);
        plan.spec.launch.env.clear();
        plan
    }

    fn prepare_shell(
        service: &AuthorizationService,
        peer: PeerCredentials,
        decision: &Decision,
        now: u64,
    ) -> Result<(), AuthorizationError> {
        service
            .claim(
                peer,
                &DecisionClaim {
                    decision_id: decision.decision_id.clone(),
                    execution_id: String::new(),
                    shell_input_digest: Some("a".repeat(64)),
                    phase: ClaimPhase::PrepareShell,
                    execution: Some(shell_plan(decision)),
                    run_id: None,
                },
                now,
            )
            .map(|_| ())
    }

    fn resume_shell(
        service: &AuthorizationService,
        peer: PeerCredentials,
        decision: &Decision,
        now: u64,
    ) -> Result<ClaimResponse, AuthorizationError> {
        service.claim(
            peer,
            &DecisionClaim {
                decision_id: String::new(),
                execution_id: decision.execution_id.clone(),
                shell_input_digest: Some("a".repeat(64)),
                phase: ClaimPhase::ResumeShell,
                execution: None,
                run_id: None,
            },
            now,
        )
    }

    fn execute_shell(
        service: &AuthorizationService,
        peer: PeerCredentials,
        decision: &Decision,
        now: u64,
    ) -> Result<ClaimResponse, AuthorizationError> {
        service.claim(
            peer,
            &DecisionClaim {
                decision_id: decision.decision_id.clone(),
                execution_id: String::new(),
                shell_input_digest: None,
                phase: ClaimPhase::ExecuteShell,
                execution: None,
                run_id: None,
            },
            now,
        )
    }

    fn claim_shell(
        service: &AuthorizationService,
        launcher: PeerCredentials,
        index: u64,
        pidfd: Option<Arc<std::os::fd::OwnedFd>>,
    ) -> Decision {
        let decision = service
            .evaluate(
                launcher,
                &shell_request_for(&format!("shell-{index}"), "agent.py"),
                100,
            )
            .unwrap();
        prepare_shell(service, launcher, &decision, 101).unwrap();
        let resumed = resume_shell(service, launcher, &decision, 102).unwrap();
        assert_eq!(resumed.decision_id, decision.decision_id);
        assert_eq!(resumed.verdict, Some(decision.verdict));
        let accepted = service
            .claim_with_pidfd(
                launcher,
                &DecisionClaim {
                    decision_id: decision.decision_id.clone(),
                    execution_id: String::new(),
                    shell_input_digest: None,
                    phase: ClaimPhase::ExecuteShell,
                    execution: None,
                    run_id: None,
                },
                103,
                pidfd,
            )
            .unwrap()
            .authorization
            .unwrap();
        assert!(accepted.execution.spec.launch.env.is_empty());
        decision
    }

    #[test]
    fn idle_sweep_releases_interrupted_and_unclaimed_shells_at_expiry() {
        let (service, _, _) = setup(DecisionVerdict::Allow);
        let peer = peer(1000);
        let direct = service.evaluate(peer, &request(), 100).unwrap();
        for i in 1..MAX_PENDING_PER_UID {
            let decision = service
                .evaluate(
                    peer,
                    &shell_request_for(&format!("shell-{i}"), "agent.py"),
                    100,
                )
                .unwrap();
            if i % 2 == 0 {
                prepare_shell(&service, peer, &decision, 101).unwrap();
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
    fn shell_handoff_requires_prepare_and_resume_before_execution_and_expires() {
        let (service, evaluator, _) = setup(DecisionVerdict::StepUp);
        let peer = PeerCredentials::new(1000, 1000, std::process::id());
        let decision = service.evaluate(peer, &shell_request(), 100).unwrap();
        // A STEP_UP handoff cannot execute before it is pinned and approved.
        assert!(execute_shell(&service, peer, &decision, 101).is_err());
        assert!(resume_shell(&service, peer, &decision, 101).is_err());
        let mut wrong_env = shell_plan(&decision);
        wrong_env
            .spec
            .launch
            .env
            .insert("BOUND".into(), "tampered".into());
        assert!(matches!(
            service.claim(
                peer,
                &DecisionClaim {
                    decision_id: decision.decision_id.clone(),
                    execution_id: String::new(),
                    shell_input_digest: Some("a".repeat(64)),
                    phase: ClaimPhase::PrepareShell,
                    execution: Some(wrong_env),
                    run_id: None,
                },
                101,
            ),
            Err(AuthorizationError::Conflict)
        ));
        prepare_shell(&service, peer, &decision, 101).unwrap();
        // Preparation is single-use and does not execute by itself.
        assert!(prepare_shell(&service, peer, &decision, 102).is_err());
        assert!(execute_shell(&service, peer, &decision, 102).is_err());
        let resumed = resume_shell(&service, peer, &decision, 102).unwrap();
        assert_eq!(resumed.decision_id, decision.decision_id);
        assert_eq!(resumed.verdict, Some(DecisionVerdict::StepUp));
        assert!(resume_shell(&service, peer, &decision, 103).is_err());
        let accepted = execute_shell(&service, peer, &decision, 103)
            .unwrap()
            .authorization
            .unwrap();
        assert_eq!(accepted.decision.decision_id, decision.decision_id);
        assert_eq!(accepted.decision, decision);
        assert!(accepted.execution.spec.launch.env.is_empty());
        assert_eq!(evaluator.calls.load(Ordering::SeqCst), 1);
        assert_eq!(
            pending_approvals(&service.pending.lock().unwrap(), 1000, 103),
            0
        );
    }

    #[test]
    fn expired_prepared_shells_and_unapproved_approvals_cannot_execute() {
        let (service, _, _) = setup(DecisionVerdict::StepUp);
        let peer = peer(1000);
        let decision = service.evaluate(peer, &shell_request(), 100).unwrap();
        prepare_shell(&service, peer, &decision, 101).unwrap();
        assert!(resume_shell(&service, peer, &decision, 401).is_err());
        assert!(execute_shell(&service, peer, &decision, 401).is_err());
        // The terminal approval expiry releases the prompt for another call.
        assert_eq!(
            pending_approvals(&service.pending.lock().unwrap(), 1000, 401),
            0
        );
        let fresh = service.evaluate(peer, &shell_request(), 401).unwrap();
        prepare_shell(&service, peer, &fresh, 401).unwrap();
        assert_eq!(
            pending_approvals(&service.pending.lock().unwrap(), 1000, 401),
            1
        );

        let (service, _, _) = setup(DecisionVerdict::Allow);
        let decision = service.evaluate(peer, &shell_request(), 100).unwrap();
        prepare_shell(&service, peer, &decision, 101).unwrap();
        assert!(resume_shell(&service, peer, &decision, 160).is_err());
        assert!(execute_shell(&service, peer, &decision, 160).is_err());
    }

    #[test]
    fn shell_handoff_leaves_environment_to_the_one_time_launcher() {
        let (service, _, _) = setup(DecisionVerdict::Allow);
        let launcher = PeerCredentials::new(1000, 1000, std::process::id());
        let executor = PeerCredentials::new(1000, 1000, std::process::id());
        let decision = service.evaluate(launcher, &shell_request(), 100).unwrap();
        assert!(matches!(
            prepare_shell(&service, peer(1001), &decision, 101),
            Err(AuthorizationError::Forbidden)
        ));
        prepare_shell(&service, launcher, &decision, 101).unwrap();
        assert!(execute_shell(&service, executor, &decision, 101).is_err());
        resume_shell(&service, launcher, &decision, 102).unwrap();
        assert!(matches!(
            execute_shell(&service, peer(1001), &decision, 102),
            Err(AuthorizationError::Forbidden)
        ));
        let accepted = execute_shell(&service, executor, &decision, 102)
            .unwrap()
            .authorization
            .unwrap();
        assert!(accepted.execution.spec.launch.env.is_empty());
        assert!(execute_shell(&service, executor, &decision, 103).is_err());
    }

    #[test]
    fn exited_shell_releases_quota_and_live_shell_outlives_decision_expiry() {
        let child = std::process::Command::new("sleep")
            .arg("60")
            .spawn()
            .unwrap();
        verify_shell_exit_receipts(child, None, DecisionVerdict::StepUp);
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
            Ok(fd) => verify_shell_exit_receipts(child, Some(Arc::new(fd)), DecisionVerdict::Allow),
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
        verdict: DecisionVerdict,
    ) {
        let (service, _, sink) = setup(verdict);
        let launcher = PeerCredentials::new(1000, 1000, child.id());
        let decisions: Vec<_> = (0..MAX_PENDING_PER_UID)
            .map(|index| claim_shell(&service, launcher, index as u64, pidfd.clone()))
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
            event.pid == launcher.pid()
                && event.details["execution_outcome"] == "unknown"
                && event.details["approval"]
                    == json!((verdict == DecisionVerdict::StepUp).then_some(true))
        }));
        drop(events);
        assert!(service.evaluate(launcher, &request(), 100_002).is_ok());
        let replay = DecisionClaim {
            decision_id: decisions[0].decision_id.clone(),
            execution_id: String::new(),
            shell_input_digest: None,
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
        for index in 0..MAX_PENDING_PER_UID {
            let decision = service
                .evaluate(
                    launcher,
                    &shell_request_for(&format!("shell-{index}"), "agent.py"),
                    100,
                )
                .unwrap();
            prepare_shell(&service, launcher, &decision, 101).unwrap();
            resume_shell(&service, launcher, &decision, 102).unwrap();
            execute_shell(&service, launcher, &decision, 103).unwrap();
            decisions.push(decision);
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
        assert!(execute_shell(&service, launcher, &decisions[0], 201).is_err());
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
            execution_id: String::new(),
            shell_input_digest: None,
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
                        execution_id: String::new(),
                        shell_input_digest: None,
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
            execution_id: String::new(),
            shell_input_digest: None,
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
            execution_id: String::new(),
            shell_input_digest: None,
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
            execution_id: String::new(),
            shell_input_digest: None,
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

    #[test]
    fn step_up_shell_handoff_requires_the_one_native_approval_once() {
        let (service, evaluator, _) = setup(DecisionVerdict::StepUp);
        let peer = PeerCredentials::new(1000, 1000, std::process::id());
        let first = service
            .evaluate(peer, &shell_request_for("shell-1", "echo one"), 100)
            .unwrap();
        prepare_shell(&service, peer, &first, 100).unwrap();
        assert!(prepare_shell(&service, peer, &first, 101).is_err());
        // A different invocation without its own approval cannot consume this consent.
        let second = service
            .evaluate(peer, &shell_request_for("shell-2", "rm -rf /"), 101)
            .unwrap();
        assert!(resume_shell(&service, peer, &second, 101).is_err());
        let resumed = resume_shell(&service, peer, &first, 102).unwrap();
        assert_eq!(resumed.decision_id, first.decision_id);
        assert!(resume_shell(&service, peer, &first, 103).is_err());
        // The single approval cannot authorize replaying the same decision.
        assert!(execute_shell(&service, peer, &first, 103).is_ok());
        assert!(execute_shell(&service, peer, &first, 104).is_err());
        prepare_shell(&service, peer, &second, 104).unwrap();
        assert_eq!(
            resume_shell(&service, peer, &second, 105)
                .unwrap()
                .decision_id,
            second.decision_id
        );
        assert_eq!(evaluator.calls.load(Ordering::SeqCst), 2);
        assert_eq!(
            pending_approvals(&service.pending.lock().unwrap(), 1000, 105),
            0
        );
    }

    #[test]
    fn duplicate_or_changed_shell_inputs_leave_the_original_grant_intact() {
        let (service, evaluator, _) = setup(DecisionVerdict::StepUp);
        let owner = PeerCredentials::new(1000, 1000, std::process::id());
        let first = service.evaluate(owner, &shell_request(), 100).unwrap();
        prepare_shell(&service, owner, &first, 101).unwrap();
        for request in [
            shell_request(),
            shell_request_for(&first.execution_id, "changed"),
        ] {
            assert!(matches!(
                service.evaluate(owner, &request, 102),
                Err(AuthorizationError::Conflict)
            ));
        }
        let mut changed = DecisionClaim {
            decision_id: String::new(),
            execution_id: first.execution_id.clone(),
            shell_input_digest: Some("b".repeat(64)),
            phase: ClaimPhase::ResumeShell,
            execution: None,
            run_id: None,
        };
        assert!(matches!(
            service.claim(owner, &changed, 102),
            Err(AuthorizationError::Conflict)
        ));
        changed.shell_input_digest = None;
        assert!(matches!(
            service.claim(owner, &changed, 102),
            Err(AuthorizationError::InvalidArgument)
        ));
        assert!(execute_shell(&service, owner, &first, 102).is_err());
        let resumed = resume_shell(&service, owner, &first, 103).unwrap();
        assert_eq!(resumed.decision_id, first.decision_id);
        assert_eq!(evaluator.calls.load(Ordering::SeqCst), 1);
        let pinned = execute_shell(&service, owner, &first, 104)
            .unwrap()
            .authorization
            .unwrap();
        assert_eq!(pinned.decision, first);
        assert_eq!(pinned.execution, shell_plan(&first));

        // Unrelated owners and non-shell calls have separate lifetimes.
        service.evaluate(peer(1001), &shell_request(), 105).unwrap();
        service.evaluate(owner, &request(), 105).unwrap();
    }

    #[test]
    fn late_approval_cannot_consume_a_retry_with_a_fresh_call_id() {
        let (service, _, sink) = setup(DecisionVerdict::StepUp);
        let owner = peer(1000);
        let first = service.evaluate(owner, &shell_request(), 100).unwrap();
        prepare_shell(&service, owner, &first, 100).unwrap();
        let expiry = 100 + APPROVAL_TTL_SECONDS;
        service.reap_shell_receipts(expiry).unwrap();

        // Both calls have the same command and input digest. Only the host's
        // fresh invocation identity distinguishes a retry from the old call.
        let retry = service
            .evaluate(owner, &shell_request_for("execution-2", "agent.py"), expiry)
            .unwrap();
        assert_eq!(first.launch, retry.launch);
        prepare_shell(&service, owner, &retry, expiry).unwrap();
        assert!(matches!(
            resume_shell(&service, owner, &first, expiry + 1),
            Err(AuthorizationError::NotFound)
        ));
        assert!(execute_shell(&service, owner, &retry, expiry + 1).is_err());
        assert_eq!(
            resume_shell(&service, owner, &retry, expiry + 2)
                .unwrap()
                .decision_id,
            retry.decision_id
        );
        let events = sink.events.lock().unwrap();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].details["decision_id"], first.decision_id);
        assert!(events[0].details["approval"].is_null());
    }

    #[test]
    fn concurrent_shell_grants_consume_one_prepared_decision() {
        let (service, evaluator, _) = setup(DecisionVerdict::StepUp);
        let owner = peer(1000);
        let decision = service.evaluate(owner, &shell_request(), 100).unwrap();
        prepare_shell(&service, owner, &decision, 101).unwrap();
        let barrier = std::sync::Barrier::new(2);
        let grant = || {
            barrier.wait();
            resume_shell(&service, owner, &decision, 102)
        };
        let results = std::thread::scope(|scope| {
            let other = scope.spawn(grant);
            [grant(), other.join().unwrap()]
        });
        assert_eq!(results.iter().filter(|r| r.is_ok()).count(), 1);
        for result in results {
            match result {
                Ok(response) => assert_eq!(response.decision_id, decision.decision_id),
                Err(error) => assert!(matches!(error, AuthorizationError::Conflict)),
            }
        }
        assert_eq!(evaluator.calls.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn approvals_bind_owner_agent_and_expire_without_granting_execution() {
        let (service, _, _) = setup(DecisionVerdict::StepUp);
        let owner = peer(1000);
        let first = service
            .evaluate(owner, &shell_request_for("shell-1", "echo one"), 100)
            .unwrap();
        prepare_shell(&service, owner, &first, 101).unwrap();
        assert!(matches!(
            resume_shell(&service, peer(1001), &first, 102),
            Err(AuthorizationError::NotFound)
        ));
        assert!(matches!(
            execute_shell(&service, peer(1001), &first, 102),
            Err(AuthorizationError::Forbidden)
        ));

        let mut other = shell_request_for("shell-2", "echo two");
        other.context.agent.agent_type = Some("hermes".into());
        let different = service.evaluate(owner, &other, 101).unwrap();
        assert!(resume_shell(&service, owner, &different, 102).is_err());
        prepare_shell(&service, owner, &different, 102).unwrap();
        assert_eq!(
            resume_shell(&service, owner, &different, 103)
                .unwrap()
                .decision_id,
            different.decision_id
        );

        let prompt = service
            .evaluate(owner, &shell_request_for("shell-3", "echo three"), 103)
            .unwrap();
        prepare_shell(&service, owner, &prompt, 103).unwrap();
        assert!(resume_shell(&service, owner, &prompt, 403).is_err());
        assert!(execute_shell(&service, owner, &prompt, 403).is_err());
        assert_eq!(
            pending_approvals(&service.pending.lock().unwrap(), 1000, 403),
            0
        );
    }

    #[test]
    fn resumed_step_up_keeps_approval_on_launcher_failure_and_unclaimed_expiry() {
        let (service, _, sink) = setup(DecisionVerdict::StepUp);
        let owner = PeerCredentials::new(1000, 1000, std::process::id());
        let launched = claim_shell(&service, owner, 1, None);
        let mut failed = receipt(&launched);
        failed.result = ExecutionResult {
            error: Some("working directory changed".into()),
            ..Default::default()
        };
        failed.approval = Some(false);
        assert!(matches!(
            service.report(owner, &failed),
            Err(AuthorizationError::InvalidArgument)
        ));
        failed.approval = None;
        service.report(owner, &failed).unwrap();

        let unclaimed = service.evaluate(owner, &shell_request(), 120).unwrap();
        prepare_shell(&service, owner, &unclaimed, 120).unwrap();
        let mut premature = receipt(&unclaimed);
        premature.approval = Some(true);
        assert!(matches!(
            service.report(owner, &premature),
            Err(AuthorizationError::InvalidArgument)
        ));
        resume_shell(&service, owner, &unclaimed, 121).unwrap();
        service
            .reap_shell_receipts(120 + APPROVAL_TTL_SECONDS)
            .unwrap();

        let events = sink.events.lock().unwrap();
        assert_eq!(events.len(), 2);
        for (event, decision) in events.iter().zip([launched, unclaimed]) {
            assert_eq!(event.details["decision_id"], decision.decision_id);
            assert_eq!(event.details["approval"], true);
            assert!(!event.details.contains_key("denial"));
            assert_eq!(event.details["result"]["started"], false);
        }
    }

    #[test]
    fn only_the_background_reaper_sweeps_other_owners_expired_approvals() {
        let (service, _, sink) = setup(DecisionVerdict::StepUp);
        let owner = peer(1000);
        let decision = service.evaluate(owner, &shell_request(), 100).unwrap();
        prepare_shell(&service, owner, &decision, 100).unwrap();
        let deadline = 100 + APPROVAL_TTL_SECONDS;
        sink.fails.store(true, Ordering::SeqCst);
        service.evaluate(peer(1001), &request(), deadline).unwrap();
        assert!(matches!(
            service.reap_shell_receipts(deadline),
            Err(AuthorizationError::Storage)
        ));
        sink.fails.store(false, Ordering::SeqCst);
        service.reap_shell_receipts(deadline + 1).unwrap();
        service.reap_shell_receipts(deadline + 2).unwrap();
        let events = sink.events.lock().unwrap();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].uid, owner.uid());
        assert_eq!(events[0].details["decision_id"], decision.decision_id);
        assert!(events[0].details["approval"].is_null());
    }

    #[test]
    fn missing_decision_id_is_invalid_but_repeated_abandon_is_idempotent() {
        let (service, _, sink) = setup(DecisionVerdict::StepUp);
        let owner = peer(1000);
        let decision = service.evaluate(owner, &shell_request(), 100).unwrap();
        prepare_shell(&service, owner, &decision, 100).unwrap();
        let mut claim: DecisionClaim = serde_json::from_value(json!({"phase":"abandon"})).unwrap();
        assert!(matches!(
            service.claim(owner, &claim, 101),
            Err(AuthorizationError::InvalidArgument)
        ));
        assert!(sink.events.lock().unwrap().is_empty());
        claim.decision_id = decision.decision_id;
        service.claim(owner, &claim, 101).unwrap();
        service.claim(owner, &claim, 102).unwrap();
        assert_eq!(sink.events.lock().unwrap().len(), 1);
    }

    #[test]
    fn expired_prompt_records_non_execution_even_when_another_uid_is_full() {
        let (service, _, sink) = setup(DecisionVerdict::StepUp);
        let owner = peer(1000);
        let other = peer(1001);
        let decision = service.evaluate(owner, &shell_request(), 100).unwrap();
        prepare_shell(&service, owner, &decision, 100).unwrap();
        let deadline = 100 + APPROVAL_TTL_SECONDS;
        for _ in 0..MAX_PENDING_PER_UID {
            service.evaluate(other, &request(), deadline - 1).unwrap();
        }
        assert!(matches!(
            service.evaluate(other, &request(), deadline),
            Err(AuthorizationError::ResourceExhausted)
        ));
        service.reap_shell_receipts(deadline).unwrap();
        assert!(
            !service
                .pending
                .lock()
                .unwrap()
                .contains_key(&decision.decision_id)
        );
        let events = sink.events.lock().unwrap();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].uid, owner.uid());
        assert_eq!(events[0].details["decision_id"], decision.decision_id);
        assert_eq!(events[0].details["result"]["started"], false);
        assert!(events[0].details["approval"].is_null());
        assert!(!events[0].details.contains_key("denial"));
    }

    #[test]
    fn expired_receipt_failure_preserves_new_requests_in_either_sweep_order() {
        let owner = peer(1000);
        let deadline = 100 + APPROVAL_TTL_SECONDS;
        for background_first in [true, false] {
            for next in [request(), shell_request_for("next", "echo next")] {
                let (service, evaluator, sink) = setup(DecisionVerdict::StepUp);
                let old = shell_request_for("expired", "echo old");
                let expired = service.evaluate(owner, &old, 100).unwrap();
                prepare_shell(&service, owner, &expired, 100).unwrap();

                sink.fails.store(true, Ordering::SeqCst);
                if background_first {
                    assert!(matches!(
                        service.reap_shell_receipts(deadline),
                        Err(AuthorizationError::Storage)
                    ));
                    sink.fails.store(false, Ordering::SeqCst);
                }
                let decision = service.evaluate(owner, &next, deadline).unwrap();
                assert_eq!(decision.verdict, DecisionVerdict::StepUp);
                assert_ne!(decision.decision_id, expired.decision_id);
                assert_eq!(evaluator.calls.load(Ordering::SeqCst), 2);
                assert!(resume_shell(&service, owner, &expired, deadline).is_err());
                assert!(sink.events.lock().unwrap().is_empty());

                sink.fails.store(false, Ordering::SeqCst);
                service.reap_shell_receipts(deadline + 1).unwrap();
                service.reap_shell_receipts(deadline + 2).unwrap();
                let events = sink.events.lock().unwrap();
                assert_eq!(events.len(), 1);
                assert_eq!(events[0].details["decision_id"], expired.decision_id);
                assert_eq!(events[0].details["result"]["started"], false);
                assert!(events[0].details["approval"].is_null());
            }
        }
    }

    #[test]
    fn expired_receipt_failure_preserves_duplicate_execution_conflict() {
        let (service, evaluator, sink) = setup(DecisionVerdict::StepUp);
        let owner = peer(1000);
        let request = shell_request();
        let decision = service.evaluate(owner, &request, 100).unwrap();
        prepare_shell(&service, owner, &decision, 100).unwrap();
        sink.fails.store(true, Ordering::SeqCst);
        assert!(matches!(
            service.evaluate(owner, &request, 100 + APPROVAL_TTL_SECONDS),
            Err(AuthorizationError::Conflict)
        ));
        assert_eq!(evaluator.calls.load(Ordering::SeqCst), 1);
    }

    fn fill_approval_slots(
        service: &AuthorizationService,
        owner: PeerCredentials,
    ) -> Vec<Decision> {
        (0..MAX_PENDING_APPROVALS_PER_UID)
            .map(|index| {
                let request = shell_request_for(&format!("shell-{index}"), "echo ok");
                let decision = service.evaluate(owner, &request, 100).unwrap();
                prepare_shell(service, owner, &decision, 100).unwrap();
                decision
            })
            .collect()
    }

    #[test]
    fn full_approval_quota_closes_only_new_decisions_without_draining_active_slots() {
        let (service, _, sink) = setup(DecisionVerdict::StepUp);
        let owner = peer(1000);
        let prompts = fill_approval_slots(&service, owner);
        // A duplicate prepare at capacity must not close a pending prompt.
        assert!(matches!(
            prepare_shell(&service, owner, &prompts[0], 101),
            Err(AuthorizationError::Conflict)
        ));
        for i in 0..200 {
            let request = shell_request_for(&format!("extra-{i}"), "echo extra");
            let extra = service.evaluate(owner, &request, 101).unwrap();
            assert!(matches!(
                prepare_shell(&service, owner, &extra, 101),
                Err(AuthorizationError::ResourceExhausted)
            ));
            let events = sink.events.lock().unwrap();
            assert_eq!(events.len(), i + 1);
            let details = &events[i].details;
            assert_eq!(details["decision_id"], extra.decision_id);
            assert!(details["approval"].is_null());
            assert_eq!(details["result"]["installed"], false);
            assert_eq!(details["result"]["started"], false);
            assert_eq!(
                details["result"]["error"],
                "shell approval capacity exhausted"
            );
        }
        assert_eq!(service.pending.lock().unwrap().len(), prompts.len());
        service.evaluate(owner, &request(), 102).unwrap();
        let other = peer(1001);
        let fresh = service.evaluate(other, &shell_request(), 102).unwrap();
        prepare_shell(&service, other, &fresh, 102).unwrap();
        for prompt in prompts {
            assert_eq!(
                resume_shell(&service, owner, &prompt, 103)
                    .unwrap()
                    .decision_id,
                prompt.decision_id
            );
        }
    }

    #[test]
    fn full_approval_quota_retries_the_original_failure_receipt_once() {
        let (service, _, sink) = setup(DecisionVerdict::StepUp);
        let owner = peer(1000);
        fill_approval_slots(&service, owner);
        let extra = service.evaluate(owner, &shell_request(), 101).unwrap();
        sink.fails.store(true, Ordering::SeqCst);
        assert!(matches!(
            prepare_shell(&service, owner, &extra, 101),
            Err(AuthorizationError::Storage)
        ));
        assert!(resume_shell(&service, owner, &extra, 102).is_err());
        let saved = service.pending.lock().unwrap()[&extra.decision_id]
            .failed_receipt
            .clone()
            .unwrap();
        assert_eq!(saved.details["decision_id"], extra.decision_id);
        for _ in MAX_PENDING_APPROVALS_PER_UID..MAX_PENDING_PER_UID {
            service.evaluate(owner, &request(), 102).unwrap();
        }
        sink.fails.store(false, Ordering::SeqCst);
        service.reap_shell_receipts(103).unwrap();
        service.reap_shell_receipts(104).unwrap();
        assert_eq!(*sink.events.lock().unwrap(), vec![saved]);
    }

    #[test]
    fn unresumed_step_up_slots_are_reclaimed_at_the_daemon_deadline() {
        let (service, _, sink) = setup(DecisionVerdict::StepUp);
        let owner = peer(1000);
        fill_approval_slots(&service, owner);
        let deadline = 100 + APPROVAL_TTL_SECONDS;
        service.reap_shell_receipts(deadline - 1).unwrap();
        assert!(sink.events.lock().unwrap().is_empty());
        let extra = service
            .evaluate(
                owner,
                &shell_request_for("extra", "echo extra"),
                deadline - 1,
            )
            .unwrap();
        assert!(matches!(
            prepare_shell(&service, owner, &extra, deadline - 1),
            Err(AuthorizationError::ResourceExhausted)
        ));
        service.reap_shell_receipts(deadline).unwrap();
        service.reap_shell_receipts(deadline + 1).unwrap();
        assert_eq!(
            sink.events.lock().unwrap().len(),
            MAX_PENDING_APPROVALS_PER_UID + 1
        );
        assert!(service.pending.lock().unwrap().is_empty());
        let fresh = service
            .evaluate(owner, &shell_request(), deadline + 1)
            .unwrap();
        prepare_shell(&service, owner, &fresh, deadline + 1).unwrap();
        assert_eq!(
            resume_shell(&service, owner, &fresh, deadline + 2)
                .unwrap()
                .decision_id,
            fresh.decision_id
        );
    }
}
