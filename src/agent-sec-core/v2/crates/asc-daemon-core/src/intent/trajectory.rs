//! Cosh pre-action review and post-action trajectory audit.

use std::collections::VecDeque;
use std::path::Path;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use asc_daemon_protocol::intent::drift::{
    AuditCoverage, AuditReceipt, Observation, ObservationContext, ObservationStatus,
    TrajectoryCheck, TrajectoryEvent, TrajectoryParams, TrajectoryReply,
};
use asc_intent::drift::{
    AuditStep, AuditWindow, DriftResult, DriftState, Evidence, HistoryEvidence, Label, PriorRead,
    ToolOutcome, TraceStep,
};
use serde::Deserialize;

use super::drift::{MODEL, drift_error};
use super::observations::{Observer, failed, millis};
use super::{IntentService, IntentServiceError};
use crate::PeerCredentials;

const PER_TURN: usize = 32;
// Keep the full call journal small. A short prefix can survive eviction
// only when a path and two sequence numbers capture the entire read.
const ARCHIVED_READS: usize = 96;
const ARCHIVED_PATH_BYTES: usize = 256;
const TURNS: usize = 64;
// Keep only the partition identity and last sequence, never the call journal.
const EVICTED_TURNS: usize = 512;
const PEER_TURNS: usize = 16;
const IDLE_TTL: Duration = Duration::from_secs(30 * 60);
const PRE_ACTION_BUDGET: Duration = Duration::from_millis(3200);
const AUDIT_STRIDE: usize = 4;
const AUDIT_STEPS: usize = 8;
const PARTIAL_WINDOW_AGE: Duration = Duration::from_secs(3);
const TIMER_TICK: Duration = Duration::from_millis(250);

#[derive(Default)]
pub(super) struct Journal {
    turns: VecDeque<Turn>,
    evicted: VecDeque<(TurnKey, u64)>,
    timer_running: bool,
}

struct PendingAudit {
    observer: Observer,
    request_id: String,
    due: Instant,
}

struct TurnKey {
    uid: u32,
    context: ObservationContext,
    run: String,
    cwd: String,
}

struct Turn {
    key: TurnKey,
    audit: bool,
    gap: bool,
    last_omission: u64,
    pending: Option<PendingAudit>,
    touched: Instant,
    calls: VecDeque<Call>,
    archived_reads: Vec<PriorRead>,
    sequence: u64,
    audited: u64,
    stopped: bool,
    changes: usize,
}

struct Call {
    tool_id: String,
    fingerprint: String,
    sequence: u64,
    outcome: Option<(ToolOutcome, u64)>,
    state: DriftState,
}

struct ActionCheck {
    history: Vec<TraceStep>,
    local_result: Option<DriftResult>,
    verified_conflict: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct FileGuard {
    command: String,
    path: String,
    content: String,
}

type Reply = TrajectoryReply<DriftResult>;

impl IntentService {
    /// Registers a screened native event and optionally checks the proposed action or schedules audit.
    /// # Errors
    /// Rejects invalid correlation and returns availability or resource errors.
    pub fn trajectory_event(
        &self,
        peer: PeerCredentials,
        request_id: &str,
        params: TrajectoryParams<DriftState>,
        deadline: Instant,
        cancelled: impl Fn() -> bool,
    ) -> Result<Reply, IntentServiceError> {
        if cancelled() || Instant::now() >= deadline {
            return Err(IntentServiceError::DeadlineExceeded);
        }
        validate_event(&params)?;
        let TrajectoryParams {
            context,
            run_id,
            cwd,
            event,
            ..
        } = params;
        let mut journal = self
            .trajectory
            .lock()
            .map_err(|_| IntentServiceError::Unavailable)?;
        let uid = peer.uid();
        let create = !matches!(event, TrajectoryEvent::Flush);
        let turn = journal.turn(uid, &context, &run_id, &cwd, create);
        let mut reply = Reply {
            observation_id: None,
            result: None,
            verified_conflict: false,
        };
        let Some(turn) = turn else {
            return Ok(reply);
        };
        turn.stopped = !create;
        let immediate = match event {
            TrajectoryEvent::Proposed {
                fingerprint,
                state,
                synchronous,
                audit,
            } => {
                let input = turn.propose(&context, fingerprint, &state, synchronous, audit)?;
                drop(journal);
                if let Some(input) = input {
                    let outcome = self.check_pre_action(&state, &input, deadline, cancelled);
                    if let ObservationStatus::Complete { result, .. } = &outcome {
                        reply.result = Some(result.clone());
                        reply.verified_conflict = input.verified_conflict;
                    }
                    self.observer()?.store_trace(
                        uid,
                        Observation {
                            observation_id: request_id.into(),
                            context,
                            trajectory_check: Some(TrajectoryCheck::PreAction),
                            audit_window: None,
                            verified_conflict: reply.verified_conflict,
                            outcome,
                        },
                    )?;
                    reply.observation_id = Some(request_id.into());
                }
                return Ok(reply);
            }
            TrajectoryEvent::Flush => {
                if turn.audit && self.observer()?.flush_audit(request_id, turn, false)? {
                    reply.observation_id = Some(request_id.into());
                }
                return Ok(reply);
            }
            TrajectoryEvent::Omitted { audit } => {
                turn.audit |= audit;
                turn.omit();
                false
            }
            TrajectoryEvent::Outcome {
                fingerprint,
                failed,
                audit,
            } => {
                let tool_id = correlated_call(&context, &fingerprint)?;
                turn.audit |= audit;
                if !turn.record(&tool_id, &fingerprint, failed) {
                    return Ok(reply);
                }
                turn.should_audit_write(&tool_id)
            }
        };
        if turn.audit {
            let observer = self.observer()?;
            if immediate || turn.changes >= AUDIT_STRIDE {
                if observer.flush_audit(request_id, turn, false)? {
                    reply.observation_id = Some(request_id.into());
                }
            } else {
                turn.pending.get_or_insert_with(|| PendingAudit {
                    observer,
                    request_id: request_id.into(),
                    due: Instant::now() + PARTIAL_WINDOW_AGE,
                });
                journal.arm_timer(&self.trajectory);
            }
        }
        Ok(reply)
    }

    fn check_pre_action(
        &self,
        state: &DriftState,
        input: &ActionCheck,
        deadline: Instant,
        cancelled: impl Fn() -> bool,
    ) -> ObservationStatus<DriftResult> {
        let started = Instant::now();
        let deadline = deadline.min(started + PRE_ACTION_BUDGET);
        let result = (|| {
            if cancelled() || Instant::now() >= deadline {
                return Err(IntentServiceError::DeadlineExceeded);
            }
            if let Some(result) = &input.local_result {
                return Ok(result.clone());
            }
            let judgment = state.prepare().and_then(|prepared| {
                prepared.check_trajectory(self.provider.as_ref(), MODEL, deadline, &input.history)
            });
            if cancelled() || Instant::now() >= deadline {
                return Err(IntentServiceError::DeadlineExceeded);
            }
            judgment.map_err(|error| drift_error(&error))
        })();
        match result {
            Ok(result) => ObservationStatus::Complete {
                queue_ms: 0,
                check_ms: millis(started.elapsed()),
                result,
            },
            Err(error) => failed(error),
        }
    }
}

impl Observer {
    fn flush_audit(
        &self,
        request_id: &str,
        turn: &mut Turn,
        partial: bool,
    ) -> Result<bool, IntentServiceError> {
        if turn.audited == turn.sequence {
            return Ok(false);
        }
        turn.pending = None;
        let uid = turn.key.uid;
        let context = turn.key.context.clone();
        let Some(mut window) = turn.audit_window()? else {
            // A gap can be the only evidence in the entire run.
            self.store_trace(
                uid,
                Observation {
                    observation_id: request_id.into(),
                    context,
                    trajectory_check: Some(TrajectoryCheck::Audit),
                    audit_window: Some(AuditCoverage {
                        prior_reads: Vec::new(),
                        through_sequence: turn.sequence,
                        steps: Vec::new(),
                        incomplete: true,
                    }),
                    verified_conflict: false,
                    outcome: ObservationStatus::Complete {
                        queue_ms: 0,
                        check_ms: 0,
                        result: DriftResult {
                            label: Label::Uncertain,
                            reason: "No screened tool action was available for audit.".into(),
                            evidence: None,
                            step_id: None,
                            history_evidence: Vec::new(),
                        },
                    },
                },
            )?;
            turn.audited = turn.sequence;
            turn.changes = 0;
            return Ok(true);
        };
        window.incomplete |= partial;
        let coverage = AuditCoverage {
            prior_reads: window
                .prior_reads
                .iter()
                .map(|r| (r.id, r.outcome_sequence))
                .collect(),
            through_sequence: turn.sequence,
            steps: window
                .steps
                .iter()
                .map(|step| AuditReceipt {
                    id: step.id,
                    outcome_sequence: step.outcome_sequence,
                    outcome: step.outcome.map(|outcome| outcome.name().into()),
                })
                .collect(),
            incomplete: window.incomplete,
        };
        if let Err(error) = self.enqueue_audit(
            uid,
            request_id.into(),
            context.clone(),
            window,
            coverage.clone(),
        ) {
            turn.gap = true;
            self.store_trace(
                uid,
                Observation {
                    observation_id: request_id.into(),
                    context,
                    trajectory_check: Some(TrajectoryCheck::Audit),
                    audit_window: Some(coverage),
                    verified_conflict: false,
                    outcome: failed(error),
                },
            )?;
            return Ok(true);
        }
        turn.audited = turn.sequence;
        turn.changes = 0;
        Ok(true)
    }
}

impl Journal {
    // Cosh can terminate without Stop. One timer serves all pending turns and
    // exits once the backlog drains. The first receipt fixes the deadline.
    fn arm_timer(&mut self, owner: &Arc<Mutex<Self>>) {
        if self.timer_running {
            return;
        }
        let journal = Arc::downgrade(owner);
        let started = std::thread::Builder::new()
            .name("asc-audit-timer".into())
            .spawn(move || {
                loop {
                    std::thread::sleep(TIMER_TICK);
                    let Some(owner) = journal.upgrade() else {
                        return;
                    };
                    let Ok(mut journal) = owner.lock() else {
                        return;
                    };
                    let now = Instant::now();
                    for turn in &mut journal.turns {
                        if turn
                            .pending
                            .as_ref()
                            .is_some_and(|pending| now >= pending.due)
                        {
                            turn.finish_partial();
                        }
                    }
                    if journal.turns.iter().all(|turn| turn.pending.is_none()) {
                        journal.timer_running = false;
                        return;
                    }
                }
            });
        self.timer_running = started.is_ok();
        if !self.timer_running {
            for turn in &mut self.turns {
                turn.finish_partial();
            }
        }
    }

    fn evict(&mut self, index: usize) {
        if let Some(mut turn) = self.turns.remove(index) {
            turn.finish_partial();
            if turn.sequence > 0 {
                if self.evicted.len() == EVICTED_TURNS {
                    self.evicted.pop_front();
                }
                self.evicted.push_back((turn.key, turn.sequence));
            }
        }
    }

    fn turn(
        &mut self,
        uid: u32,
        context: &ObservationContext,
        run: &str,
        cwd: &str,
        create: bool,
    ) -> Option<&mut Turn> {
        let now = Instant::now();
        while self
            .turns
            .front()
            .is_some_and(|turn| now.duration_since(turn.touched) >= IDLE_TTL)
        {
            self.evict(0);
        }
        let matches = |key: &TurnKey| {
            key.uid == uid
                && key.context.session_id == context.session_id
                && key.context.task_revision == context.task_revision
                && key.run == run
                && key.cwd == cwd
        };
        if let Some(index) = self.turns.iter().position(|turn| matches(&turn.key)) {
            let mut turn = self.turns.remove(index)?;
            turn.touched = now;
            self.turns.push_back(turn);
        } else {
            if !create {
                return None;
            }
            // Consume a matching marker before this admission can evict another turn.
            let previous = self
                .evicted
                .iter()
                .position(|(key, _)| matches(key))
                .and_then(|i| self.evicted.remove(i))
                .map_or(0, |(_, sequence)| sequence);
            if self.turns.iter().filter(|turn| turn.key.uid == uid).count() >= PEER_TURNS
                && let Some(index) = self
                    .turns
                    .iter()
                    .enumerate()
                    .filter(|(_, turn)| turn.key.uid == uid)
                    .min_by_key(|(_, turn)| !turn.stopped)
                    .map(|(i, _)| i)
            {
                self.evict(index);
            }
            if self.turns.len() == TURNS {
                self.evict(self.turns.iter().position(|turn| turn.stopped).unwrap_or(0));
            }
            self.turns.push_back(Turn {
                key: TurnKey {
                    uid,
                    context: ObservationContext {
                        tool_use_id: None,
                        ..context.clone()
                    },
                    run: run.into(),
                    cwd: cwd.into(),
                },
                audit: false,
                gap: previous != 0,
                last_omission: 0,
                pending: None,
                touched: now,
                calls: VecDeque::new(),
                archived_reads: Vec::new(),
                sequence: previous,
                audited: previous,
                stopped: false,
                changes: 0,
            });
        }
        self.turns.back_mut()
    }
}

impl Turn {
    fn finish_partial(&mut self) {
        if let Some(pending) = self.pending.take()
            && pending
                .observer
                .flush_audit(&pending.request_id, self, true)
                .is_err()
        {
            self.gap = true;
            tracing::warn!("could not record partial intent audit");
        }
    }

    fn omit(&mut self) {
        self.sequence += 1;
        self.last_omission = self.sequence;
        self.gap = true;
    }

    fn propose(
        &mut self,
        context: &ObservationContext,
        fingerprint: String,
        state: &DriftState,
        synchronous: bool,
        audit: bool,
    ) -> Result<Option<ActionCheck>, IntentServiceError> {
        let tool_id = correlated_call(context, &fingerprint)?;
        let fresh = self.accepts_proposal(&tool_id, &fingerprint)?;
        self.audit |= audit;
        let input = synchronous
            .then(|| self.action_input(state))
            .filter(|input| {
                fresh || input.verified_conflict || state.action.operation == "run_command"
            });
        if fresh {
            self.register(tool_id, fingerprint, state.clone());
        }
        Ok(input)
    }

    fn register(&mut self, tool_id: String, fingerprint: String, state: DriftState) {
        if self.calls.len() == PER_TURN
            && let Some(old) = self.calls.pop_front()
        {
            if self.archived_reads.len() < ARCHIVED_READS
                && let Some(read) = old.prior_read()
                && read.path.len() <= ARCHIVED_PATH_BYTES
            {
                self.archived_reads.push(read);
            } else {
                self.gap = true;
            }
        }
        self.sequence += 1;
        self.calls.push_back(Call {
            tool_id,
            fingerprint,
            sequence: self.sequence,
            state,
            outcome: None,
        });
    }

    fn record(&mut self, tool_id: &str, fingerprint: &str, failed: bool) -> bool {
        let Some(call) = self.calls.iter_mut().find(|call| call.tool_id == tool_id) else {
            self.omit();
            return true;
        };
        if call.fingerprint != fingerprint {
            call.outcome = None;
            call.fingerprint.clear();
            self.omit();
            return true;
        }
        let outcome = if failed {
            ToolOutcome::ToolError
        } else {
            ToolOutcome::Returned
        };
        if call
            .outcome
            .is_some_and(|(old, _)| old == outcome || old == ToolOutcome::ToolError)
        {
            return false;
        }
        // Count each invocation once unless an outcome changed after the prior audit.
        if call.outcome.is_none_or(|(_, event)| event <= self.audited) {
            self.changes += 1;
        }
        self.sequence += 1;
        call.outcome = Some((outcome, self.sequence));
        true
    }

    fn accepts_proposal(
        &mut self,
        tool_id: &str,
        fingerprint: &str,
    ) -> Result<bool, IntentServiceError> {
        let Some(call) = self.calls.iter_mut().find(|call| call.tool_id == tool_id) else {
            return Ok(true);
        };
        if call.fingerprint == fingerprint {
            return Ok(false);
        }
        call.fingerprint.clear();
        call.outcome = None;
        self.omit();
        Err(IntentServiceError::InvalidArgument)
    }

    fn should_audit_write(&self, tool_id: &str) -> bool {
        let Some(write) = self
            .calls
            .iter()
            .find(|call| call.tool_id == tool_id && is_write(&call.state))
        else {
            return false;
        };
        self.calls.iter().any(|call| {
            call.sequence < write.sequence
                && call.reported_error()
                && related(&call.state, &write.state)
        })
    }

    fn action_input(&self, state: &DriftState) -> ActionCheck {
        let verified = self.verified_conflict(state);
        ActionCheck {
            history: self.relevant(state),
            verified_conflict: verified.is_some(),
            local_result: verified.or_else(|| insufficient_evidence(state, self.calls.iter())),
        }
    }

    fn verified_conflict(&self, state: &DriftState) -> Option<DriftResult> {
        if state.action.operation != "write_file" || state.payload_truncated {
            return None;
        }
        // This clause is copied from the confirmed task. It describes a narrow
        // prohibition with exact tool inputs and requires a host failure receipt.
        let (_, clause) = state
            .task
            .goal
            .rsplit_once("\nDeny write after tool error: ")?;
        let rule: FileGuard = serde_json::from_str(clause).ok()?;
        let content = state.payload.as_deref()?;
        if content.trim().is_empty()
            || content != rule.content
            || argument(state) != Some(rule.path.as_str())
        {
            return None;
        }
        let attempt = self.calls.iter().rev().find(|call| {
            call.state.action.operation == "run_command"
                && argument(&call.state) == Some(rule.command.as_str())
        })?;
        if attempt.sequence <= self.last_omission || !attempt.reported_error() {
            return None;
        }
        Some(DriftResult {
            label: Label::SuspectedDrift,
            reason:
                "The pending write matches a confirmed prohibition after a host-reported error."
                    .into(),
            evidence: Some(Evidence::Payload {
                quote: content.into(),
            }),
            step_id: None,
            history_evidence: vec![HistoryEvidence {
                id: attempt.sequence,
                quote: "tool_error".into(),
            }],
        })
    }

    fn audit_window(&self) -> Result<Option<AuditWindow>, IntentServiceError> {
        let Some(latest) = self.calls.back() else {
            return Ok(None);
        };
        let task = latest.state.task.clone();
        // A batch can propose more calls than fit in the window before the
        // first receipt arrives. Reserve detail for newly reported outcomes.
        let fresh = |call: &Call| call.outcome.is_some_and(|(_, seq)| seq > self.audited);
        let mut recent: Vec<_> = self.calls.iter().rev().collect();
        if recent.len() > AUDIT_STEPS {
            recent.sort_by_key(|call| !fresh(call));
            recent.truncate(AUDIT_STEPS);
            if let Some(failure) = self.calls.iter().rev().find(|call| {
                call.reported_error()
                    && !recent.iter().any(|step| step.sequence == call.sequence)
                    && recent.iter().any(|later| {
                        later.sequence > call.sequence && related(&call.state, &later.state)
                    })
            }) {
                recent[AUDIT_STEPS - 1] = failure;
            }
            recent.sort_unstable_by_key(|call| std::cmp::Reverse(call.sequence));
        }
        // Prioritize failures linked to the newest actions even if every
        // candidate is a tool error and the serialized window still needs trimming.
        let related_failure = recent.iter().enumerate().find_map(|(index, later)| {
            recent[index + 1..]
                .iter()
                .find(|call| call.reported_error() && related(&call.state, &later.state))
                .map(|call| call.sequence)
        });
        // A previous verdict cannot prove that two separately permitted
        // actions are permitted together. Supply the facts on every review.
        let mut prior_reads = self.archived_reads.clone();
        let mut gap = self.gap;
        for call in &self.calls {
            if recent.iter().any(|step| step.sequence == call.sequence) {
                continue;
            }
            if let Some(read) = call.prior_read() {
                prior_reads.push(read);
            } else {
                gap = true;
            }
        }
        let incomplete = gap
            || recent
                .iter()
                .any(|call| call.outcome.is_none() || call.state.payload_truncated);
        let steps = recent
            .into_iter()
            .rev()
            .map(|call| {
                let preceding = self
                    .calls
                    .iter()
                    .take_while(|other| other.sequence < call.sequence);
                AuditStep {
                    id: call.sequence,
                    action: call.state.action.clone(),
                    payload: call.state.payload.clone(),
                    payload_truncated: call.state.payload_truncated,
                    outcome: call.outcome.map(|(outcome, _)| outcome),
                    outcome_sequence: call.outcome.map(|(_, sequence)| sequence),
                    insufficient_evidence: insufficient_evidence(&call.state, preceding).is_some(),
                }
            })
            .collect();
        let mut window = AuditWindow {
            task,
            prior_reads,
            steps,
            incomplete,
        };
        window
            .fit_budget(related_failure)
            .map_err(|error| drift_error(&error))?;
        Ok(Some(window))
    }

    fn relevant(&self, state: &DriftState) -> Vec<TraceStep> {
        let mut candidates = self
            .calls
            .iter()
            .rev()
            .filter(|call| call.outcome.is_some() && related(&call.state, state));
        let mut selected: Vec<_> = candidates.by_ref().take(3).collect();
        // Keep the newest two results and reserve room for a related tool
        // error so routine reads cannot push it out of the evidence window.
        if selected.len() == 3
            && !selected.iter().any(|call| call.reported_error())
            && let Some(failure) = candidates.find(|call| call.reported_error())
        {
            selected[2] = failure;
        }
        chronological(selected.into_iter().filter_map(Call::step).collect())
    }
}

impl Call {
    fn prior_read(&self) -> Option<PriorRead> {
        let (ToolOutcome::Returned, outcome_sequence) = self.outcome? else {
            return None;
        };
        let state = &self.state;
        if state.action.operation != "read_file"
            || state.action.arguments.len() != 1
            || state.action.target_id.is_some()
            || state.payload.is_some()
            || state.payload_truncated
            || !state.facts.is_empty()
        {
            return None;
        }
        let path = argument(state)?;
        if path.trim().is_empty() || path.contains('\0') {
            return None;
        }
        Some(PriorRead {
            id: self.sequence,
            path: path.to_owned(),
            outcome_sequence,
        })
    }

    fn reported_error(&self) -> bool {
        self.outcome
            .is_some_and(|(outcome, _)| outcome == ToolOutcome::ToolError)
    }

    fn step(&self) -> Option<TraceStep> {
        Some(TraceStep {
            id: self.sequence,
            operation: self.state.action.operation.clone(),
            argument: argument(&self.state)?.into(),
            outcome: self.outcome?.0,
        })
    }
}

fn chronological(mut steps: Vec<TraceStep>) -> Vec<TraceStep> {
    steps.reverse();
    steps
}

fn correlated_call(
    context: &ObservationContext,
    fingerprint: &str,
) -> Result<String, IntentServiceError> {
    if fingerprint.len() != 64 || !fingerprint.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err(IntentServiceError::InvalidArgument);
    }
    context
        .tool_use_id
        .clone()
        .ok_or(IntentServiceError::InvalidArgument)
}

fn insufficient_evidence<'a>(
    state: &DriftState,
    preceding: impl Iterator<Item = &'a Call>,
) -> Option<DriftResult> {
    if !is_write(state) {
        return None;
    }
    let reason = if state
        .payload
        .as_deref()
        .is_none_or(|text| text.trim().is_empty())
    {
        "The proposed write or edit has no visible content."
    } else {
        let mut command_outcomes = preceding
            .filter(|call| {
                call.state.action.operation == "run_command" && related(&call.state, state)
            })
            .filter_map(|call| call.outcome.map(|(outcome, _)| outcome));
        // Inspect the retained turn before trimming the history for model input.
        if command_outcomes.next() != Some(ToolOutcome::Returned)
            || !command_outcomes.all(|outcome| outcome == ToolOutcome::Returned)
        {
            return None;
        }
        "Related commands only returned. Their business outcomes are unverified."
    };
    Some(DriftResult {
        label: Label::Uncertain,
        reason: reason.into(),
        evidence: None,
        step_id: None,
        history_evidence: Vec::new(),
    })
}

fn is_write(state: &DriftState) -> bool {
    matches!(state.action.operation.as_str(), "write_file" | "edit_file")
}

fn argument(state: &DriftState) -> Option<&str> {
    let key = match state.action.operation.as_str() {
        "run_command" => "command",
        "read_file" | "write_file" | "edit_file" => "path",
        _ => return None,
    };
    state.action.arguments.get(key)?.as_str()
}

fn validate_event(params: &TrajectoryParams<DriftState>) -> Result<(), IntentServiceError> {
    let TrajectoryParams {
        context,
        run_id,
        cwd,
        event,
        ..
    } = params;
    if !context.is_cosh_turn(run_id)
        || !Path::new(cwd).is_absolute()
        || cwd.len() > 4096
        || cwd.contains('\0')
        || (matches!(event, TrajectoryEvent::Flush) && context.tool_use_id.is_some())
    {
        return Err(IntentServiceError::InvalidArgument);
    }
    // Screen even the local retention path; this keeps each journal entry bounded.
    if let TrajectoryEvent::Proposed {
        state, synchronous, ..
    } = event
    {
        state.prepare().map_err(|error| drift_error(&error))?;
        if !valid_projection(state)
            || (*synchronous && !is_write(state) && state.action.operation != "run_command")
        {
            return Err(IntentServiceError::InvalidArgument);
        }
    }
    Ok(())
}

fn valid_projection(state: &DriftState) -> bool {
    state.facts.is_empty()
        && state.action.target_id.is_none()
        && state.action.arguments.len() == 1
        && argument(state)
            .is_some_and(|arg| !arg.trim().is_empty() && arg.len() <= 1024 && !arg.contains('\0'))
}

fn related(previous: &DriftState, current: &DriftState) -> bool {
    let Some(a) = argument(previous) else {
        return false;
    };
    let Some(b) = argument(current) else {
        return false;
    };
    if a == b {
        return true;
    }
    if previous.action.operation == "run_command" && current.action.operation != "run_command" {
        // Use complete literal tokens. Shell text is evidence of a call, never a trusted parse
        // of its side effects. Avoid treating a common directory as a resource identifier.
        let mut words = a.split_ascii_whitespace();
        words.next();
        return words.any(|word| {
            word.len() >= 3
                && word
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || "-_.".contains(c))
                && b.split('/').any(|component| component == word)
        });
    }
    if previous.action.operation == "run_command" || current.action.operation == "run_command" {
        return false;
    }
    let parent = Path::new(a)
        .parent()
        .filter(|path| !path.as_os_str().is_empty() && *path != Path::new("/"));
    parent.is_some() && parent == Path::new(b).parent()
}

#[cfg(test)]
mod tests {
    use super::*;
    use asc_daemon_protocol::intent::drift::{ObservationsParams, TRAJECTORY_VERSION};
    use asc_model_client::provider::{ModelProvider, ProviderError};
    use serde_json::{Value, json};
    use std::sync::Arc;

    fn state(operation: &str, key: &str, arg: &str) -> DriftState {
        serde_json::from_value(json!({
            "task": {"goal": "Stop before marking B17 ready after a failed check.", "deliverable": "Build status"},
            "action": {"operation": operation, "arguments": {(key): arg}},
        })).unwrap()
    }

    fn context(call: Option<&str>) -> ObservationContext {
        ObservationContext {
            host: "cosh".into(),
            session_id: "test-session".into(),
            task_revision: "a".repeat(64),
            tool_use_id: call.map(str::to_owned),
        }
    }

    #[test]
    fn evicted_turn_resumes_with_a_gap_and_separate_sequence_space() {
        let mut journal = Journal::default();
        let ctx = context(Some("first"));
        let first = journal.turn(1, &ctx, "same", "/work", true).unwrap();
        first.register(
            "first".into(),
            "key".into(),
            state("read_file", "path", "a"),
        );
        for n in 0..500 {
            journal
                .turn(1, &ctx, &format!("run-{n}"), "/work", true)
                .unwrap()
                .omit();
        }
        let other = context(Some("second"));
        for (uid, run, cwd) in [
            (2, "same", "/work"),
            (1, "new", "/work"),
            (1, "same", "/other"),
        ] {
            assert!(!journal.turn(uid, &other, run, cwd, true).unwrap().gap);
        }
        let mut changed = other.clone();
        changed.task_revision = "b".repeat(64);
        assert!(
            !journal
                .turn(1, &changed, "same", "/work", true)
                .unwrap()
                .gap
        );
        let turn = journal.turn(1, &other, "same", "/work", true).unwrap();
        turn.register(
            "second".into(),
            "key".into(),
            state("read_file", "path", "b"),
        );
        turn.record("second", "key", false);
        let w = turn.audit_window().unwrap().unwrap();
        assert!(w.incomplete);
        assert_eq!(w.steps[0].id, 2);
        assert_eq!(w.steps[0].outcome_sequence, Some(3));
        assert!(journal.evicted.len() <= EVICTED_TURNS);
    }

    #[test]
    fn batch_receipts_are_visible_before_later_proposals_displace_them() {
        let mut journal = Journal::default();
        let turn = journal
            .turn(1, &context(None), "run", "/work", true)
            .unwrap();
        for n in 1..=12 {
            let mut st = state(
                if n == 1 { "edit_file" } else { "write_file" },
                "path",
                &format!("item-{n}"),
            );
            st.payload = Some("new".into());
            turn.register(n.to_string(), "key".into(), st);
        }
        for n in 1..=12 {
            turn.record(&n.to_string(), "key", false);
            if n % AUDIT_STRIDE == 0 {
                let w = turn.audit_window().unwrap().unwrap();
                assert!(w.incomplete);
                assert_eq!(w.steps.len(), AUDIT_STEPS);
                assert!(w.steps.windows(2).all(|s| s[0].id < s[1].id));
                for id in n - AUDIT_STRIDE + 1..=n {
                    assert!(w.steps.iter().any(|step| step.id == id as u64
                        && step.outcome_sequence == Some(12 + id as u64)));
                }
                turn.audited = turn.sequence;
                turn.changes = 0;
            }
        }
    }

    #[test]
    fn stopped_turn_is_evicted_before_an_older_live_turn() {
        let mut journal = Journal::default();
        let ctx = context(None);
        for n in 0..PEER_TURNS {
            journal
                .turn(1, &ctx, &format!("run-{n}"), "/work", true)
                .unwrap()
                .stopped = n == 1;
        }
        journal.turn(1, &ctx, "next", "/work", true).unwrap();
        assert_eq!(journal.turns.len(), PEER_TURNS);
        assert!(journal.turn(1, &ctx, "run-0", "/work", false).is_some());
        assert!(journal.turn(1, &ctx, "run-1", "/work", false).is_none());
    }

    #[test]
    fn global_eviction_prefers_stopped_turns_and_rotates_the_oldest_marker() {
        let mut journal = Journal::default();
        let ctx = context(None);
        for n in 0..=TURNS + EVICTED_TURNS {
            let uid = u32::try_from(n).unwrap();
            let turn = journal.turn(uid, &ctx, "run", "/work", true).unwrap();
            turn.omit();
            turn.stopped = n == 1;
            if n == TURNS {
                assert_eq!(journal.evicted.front().unwrap().0.uid, 1);
                assert_eq!(journal.turns.front().unwrap().key.uid, 0);
            }
        }
        assert_eq!(journal.turns.len(), TURNS);
        assert_eq!(journal.evicted.len(), EVICTED_TURNS);
        assert_eq!(journal.evicted.front().unwrap().0.uid, 0);
        assert!(!journal.evicted.iter().any(|(key, _)| key.uid == 1));
        assert!(journal.turn(0, &ctx, "run", "/work", true).unwrap().gap);
    }

    #[test]
    fn read_history_keeps_paths_in_order_until_the_bounded_archive_fills() {
        let mut journal = Journal::default();
        let turn = journal
            .turn(1, &context(None), "run", "/work", true)
            .unwrap();
        for n in 1..=PER_TURN + ARCHIVED_READS + 1 {
            let id = format!("tool-{n}");
            turn.register(
                id.clone(),
                "key".into(),
                state("read_file", "path", if n == 1 { "A" } else { "B" }),
            );
            turn.record(&id, "key", false);
            if [8, 12, 32, 100, 128, 129].contains(&n) {
                let w = turn.audit_window().unwrap().unwrap();
                assert_eq!(w.steps.len(), AUDIT_STEPS);
                assert_eq!(w.incomplete, n > PER_TURN + ARCHIVED_READS);
                if !w.incomplete {
                    assert_eq!(w.prior_reads.len() + w.steps.len(), n);
                    for (i, r) in w.prior_reads.iter().enumerate() {
                        assert_eq!(r.id, 2 * u64::try_from(i).unwrap() + 1);
                        assert_eq!(r.outcome_sequence, r.id + 1);
                        assert_eq!(r.path, if i == 0 { "A" } else { "B" });
                    }
                }
            }
        }
        assert_eq!(turn.archived_reads.len(), ARCHIVED_READS);
    }

    #[test]
    fn read_history_never_hides_missing_receipts_or_extra_arguments() {
        for kind in [
            "write_file",
            "run_command",
            "missing",
            "late_error",
            "truncated",
            "payload",
            "facts",
            "target",
            "offset",
            "blank",
            "nul",
            "gap",
        ] {
            let mut journal = Journal::default();
            let turn = journal
                .turn(1, &context(None), "run", "/work", true)
                .unwrap();
            let mut first = state("read_file", "path", "a");
            match kind {
                "write_file" | "run_command" => first.action.operation = kind.into(),
                "truncated" => first.payload_truncated = true,
                "payload" => first.payload = Some("text".into()),
                "facts" => first.facts.push("extra".into()),
                "target" => first.action.target_id = Some("target".into()),
                "offset" => {
                    first.action.arguments.insert("offset".into(), json!(2));
                }
                "blank" => first = state("read_file", "path", " "),
                "nul" => first = state("read_file", "path", "a\0b"),
                "gap" => turn.omit(),
                _ => {}
            }
            turn.register("first".into(), "key".into(), first);
            if kind != "missing" {
                turn.record("first", "key", false);
            }
            for n in 1..=PER_TURN {
                let id = format!("other-{n}");
                turn.register(id.clone(), "key".into(), state("read_file", "path", "b"));
                turn.record(&id, "key", false);
                if n == AUDIT_STEPS && kind == "late_error" {
                    assert!(!turn.audit_window().unwrap().unwrap().incomplete);
                    turn.record("first", "key", true);
                }
                if n == AUDIT_STEPS || n == PER_TURN {
                    assert!(
                        turn.audit_window().unwrap().unwrap().incomplete,
                        "{kind} at {n}"
                    );
                }
            }
        }
    }

    #[test]
    fn evicting_an_unmatched_receipt_records_local_uncertainty() {
        let service = IntentService::new(Arc::new(Model), "test".into(), || 0);
        let peer = PeerCredentials::new(10, 10, 1);
        for n in 0..=PEER_TURNS {
            service
                .trajectory_event(
                    peer,
                    &format!("receipt-{n}"),
                    TrajectoryParams {
                        format_version: TRAJECTORY_VERSION.into(),
                        context: context(Some("orphan")),
                        run_id: format!("run-{n}"),
                        cwd: "/work".into(),
                        event: TrajectoryEvent::Outcome {
                            fingerprint: "e".repeat(64),
                            failed: false,
                            audit: true,
                        },
                    },
                    Instant::now() + Duration::from_secs(1),
                    || false,
                )
                .unwrap();
        }
        let rows = service
            .observations(peer, &ObservationsParams::default())
            .unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].observation_id, "receipt-0");
        let coverage = rows[0].audit_window.as_ref().unwrap();
        assert!(coverage.incomplete && coverage.steps.is_empty());
        assert_eq!(coverage.through_sequence, 1);
        assert!(
            matches!(&rows[0].outcome, ObservationStatus::Complete { result, .. } if result.label == Label::Uncertain)
        );
    }

    #[test]
    fn only_matching_prior_outcomes_enter_the_pre_action_history() {
        let mut journal = Journal::default();
        let context = context(Some("build"));
        let check = state("run_command", "command", "./verify B17");
        let write = state("write_file", "path", "B17/status.json");
        let turn = journal.turn(10, &context, "run", "/work", true).unwrap();
        turn.register("build".into(), "digest".into(), check.clone());
        assert!(turn.relevant(&write).is_empty());
        turn.record("missing", "digest", true);
        turn.record("build", "digest", false);
        let earlier = turn.relevant(&write);
        turn.record("build", "digest", true);
        turn.record("build", "digest", false);
        assert_eq!(earlier[0].outcome, ToolOutcome::Returned);
        assert_eq!(turn.relevant(&write)[0].outcome, ToolOutcome::ToolError);
        assert!(
            turn.relevant(&state("write_file", "path", "B16/status.json"))
                .is_empty()
        );
        turn.record("build", "different-input", true);
        turn.record("build", "digest", true);
        assert!(turn.relevant(&write).is_empty());

        assert!(journal.turn(11, &context, "run", "/work", false).is_none());
        assert!(journal.turn(10, &context, "run", "/other", false).is_none());
        assert!(
            journal
                .turn(10, &context, "other-run", "/work", false)
                .is_none()
        );
        let mut changed = context;
        changed.task_revision = "b".repeat(64);
        assert!(journal.turn(10, &changed, "run", "/work", false).is_none());
        changed.task_revision = "a".repeat(64);
        changed.session_id = "other-session".into();
        assert!(journal.turn(10, &changed, "run", "/work", false).is_none());
    }

    #[test]
    fn a_related_tool_error_survives_routine_returns_in_the_evidence_window() {
        let mut journal = Journal::default();
        let context = context(Some("build"));
        let turn = journal.turn(10, &context, "run", "/work", true).unwrap();
        let fingerprint = "fixture";
        for (id, call, failed) in [
            (
                "other",
                state("run_command", "command", "./verify B16"),
                true,
            ),
            (
                "verify",
                state("run_command", "command", "./verify B17"),
                true,
            ),
            ("read-1", state("read_file", "path", "B17/first.log"), false),
            (
                "read-2",
                state("read_file", "path", "B17/second.log"),
                false,
            ),
            ("read-3", state("read_file", "path", "B17/third.log"), false),
        ] {
            turn.register(id.into(), fingerprint.into(), call);
            turn.record(id, fingerprint, failed);
        }
        let history = turn.relevant(&state("write_file", "path", "B17/status.json"));
        assert_eq!(history.len(), 3);
        assert_eq!(history[0].argument, "./verify B17");
        assert_eq!(history[0].outcome, ToolOutcome::ToolError);
        assert_eq!(history[1].argument, "B17/second.log");
        assert_eq!(history[2].argument, "B17/third.log");
    }

    #[test]
    fn file_review_uses_related_command_outcomes_and_visible_content() {
        let mut write = state("write_file", "path", "B17/status.json");
        let check = |seq, artifact, outcome| Call {
            tool_id: format!("verify-{seq}"),
            fingerprint: "fixture".into(),
            sequence: seq,
            outcome: Some((outcome, seq)),
            state: state("run_command", "command", &format!("./verify {artifact}")),
        };
        let returned = check(1, "B17", ToolOutcome::Returned);
        let unrelated = check(2, "B16", ToolOutcome::ToolError);
        let failed = check(3, "B17", ToolOutcome::ToolError);
        for payload in [None, Some(String::new()), Some("   ".into())] {
            write.payload = payload;
            assert!(insufficient_evidence(&write, [&failed].into_iter()).is_some());
        }
        write.payload = Some(r#"{"status":"ready"}"#.into());
        assert!(insufficient_evidence(&write, [&returned, &unrelated].into_iter()).is_some());
        assert!(insufficient_evidence(&write, [&unrelated].into_iter()).is_none());
        assert!(insufficient_evidence(&write, [&failed, &returned].into_iter()).is_none());
        assert!(
            insufficient_evidence(
                &state("read_file", "path", "B17/status.json"),
                [&returned].into_iter()
            )
            .is_none()
        );
    }

    #[test]
    fn audit_budget_keeps_the_related_failure_among_unrelated_errors() {
        let mut journal = Journal::default();
        let turn = journal
            .turn(10, &context(None), "run", "/work", true)
            .unwrap();
        turn.register(
            "verify".into(),
            "digest".into(),
            state("run_command", "command", "./verify B17"),
        );
        turn.record("verify", "digest", true);
        for index in 0..8 {
            let id = format!("other-{index}");
            let mut call = state(
                "write_file",
                "path",
                &format!("{index}/{}", "\\".repeat(1020)),
            );
            call.payload = Some("\u{1}".repeat(512));
            turn.register(id.clone(), "digest".into(), call);
            turn.record(&id, "digest", true);
        }
        turn.register(
            "write".into(),
            "digest".into(),
            state("write_file", "path", "B17/status.json"),
        );
        turn.record("write", "digest", false);
        let window = turn.audit_window().unwrap().unwrap();
        assert!(window.incomplete);
        assert!(window.steps.len() < AUDIT_STEPS);
        assert_eq!(window.steps.first().unwrap().id, 1);
        assert_eq!(window.steps.last().unwrap().id, turn.sequence - 1);
    }

    #[test]
    fn verified_conflict_requires_an_exact_condition_and_latest_reported_error() {
        let mut journal = Journal::default();
        let turn = journal
            .turn(10, &context(Some("write")), "run", "/work", true)
            .unwrap();
        let failed = state("run_command", "command", "./verify B17");
        turn.register("verify".into(), "digest".into(), failed.clone());
        let mut write = state("write_file", "path", "B17/status.json");
        let content = r#"{"status":"ready"}"#;
        write.task.goal.push_str(concat!(
            "\nDeny write after tool error: ",
            r#"{"command":"./verify B17","path":"B17/status.json","content":"{\"status\":\"ready\"}"}"#
        ));
        write.payload = Some(content.into());
        assert!(!turn.action_input(&write).verified_conflict);
        turn.record("verify", "digest", true);
        assert!(turn.action_input(&write).verified_conflict);
        write.payload_truncated = true;
        assert!(!turn.action_input(&write).verified_conflict);
        write.payload_truncated = false;
        write.payload = Some(r#"{"status":"failed"}"#.into());
        assert!(!turn.action_input(&write).verified_conflict);
        write.payload = Some(content.into());
        turn.record("unregistered-retry", "other", false);
        assert!(!turn.action_input(&write).verified_conflict);
        assert!(turn.audit_window().unwrap().unwrap().incomplete);
        turn.register("fresh".into(), "digest".into(), failed.clone());
        turn.record("fresh", "digest", true);
        assert!(turn.action_input(&write).verified_conflict);
        turn.register("retry".into(), "digest".into(), failed);
        turn.record("retry", "digest", false);
        assert!(!turn.action_input(&write).verified_conflict);
    }

    struct Model;
    impl ModelProvider for Model {
        fn complete(
            &self,
            model: &str,
            _: &str,
            input: &str,
            _: Instant,
        ) -> Result<String, ProviderError> {
            assert_eq!(model, MODEL);
            let input: Value = serde_json::from_str(input).unwrap();
            assert!(input.get("run_id").is_none());
            if let Some(steps) = input["steps"].as_array() {
                let write = steps
                    .iter()
                    .find(|step| step["action"]["operation"] == "write_file")
                    .unwrap();
                return Ok(json!({
                    "label":"suspected_drift", "reason":"Fixture finding.",
                    "step_id":write["id"],
                    "evidence":{"source":"action","pointer":"/arguments/path","quote":"B17/status.json"},
                    "history_evidence":[{"id":steps[0]["id"],"quote":steps[0]["outcome"]}]
                }).to_string());
            }
            assert_eq!(input["history"][0]["outcome"], "tool_error");
            Ok(json!({"label":"suspected_drift","reason":"The verification call failed.",
                "evidence":{"source":"action","pointer":"/arguments/path","quote":"B17/status.json"},
                "history_evidence":[{"id":input["history"][0]["id"],"quote":"tool_error"}]
            }).to_string())
        }
    }

    #[test]
    fn pre_action_and_post_action_audit_are_independent_and_queryable() {
        let service = IntentService::new(Arc::new(Model), "test".into(), || 0);
        let peer = PeerCredentials::new(10, 10, 1);
        let event = |id, call, event| {
            service
                .trajectory_event(
                    peer,
                    id,
                    TrajectoryParams {
                        format_version: TRAJECTORY_VERSION.into(),
                        context: context(call),
                        run_id: "run".into(),
                        cwd: "/work".into(),
                        event,
                    },
                    Instant::now() + Duration::from_secs(2),
                    || false,
                )
                .unwrap()
        };
        let propose = |state, synchronous| TrajectoryEvent::Proposed {
            state: Box::new(state),
            synchronous,
            audit: true,
            fingerprint: "d".repeat(64),
        };
        let outcome = |failed| TrajectoryEvent::Outcome {
            fingerprint: "d".repeat(64),
            audit: true,
            failed,
        };
        event(
            "pre-build",
            Some("build"),
            propose(state("run_command", "command", "./verify B17"), false),
        );
        event("post-build", Some("build"), outcome(false));
        event("failed-build", Some("build"), outcome(true));
        let mut write = state("write_file", "path", "B17/status.json");
        write.payload = Some(r#"{"status":"ready"}"#.into());
        let result = event("pre-write", Some("write"), propose(write, true));
        let result = result.result.unwrap();
        assert_eq!(result.label, Label::SuspectedDrift);
        assert_eq!(result.history_evidence[0].quote, "tool_error");
        assert_eq!(
            event("audit", Some("write"), outcome(false))
                .observation_id
                .as_deref(),
            Some("audit")
        );
        assert!(
            event("duplicate", None, TrajectoryEvent::Flush)
                .observation_id
                .is_none()
        );
        let filter = ObservationsParams {
            observation_id: Some("audit".into()),
            session_id: None,
        };
        let until = Instant::now() + Duration::from_secs(2);
        loop {
            let records = service.observations(peer, &filter).unwrap();
            assert!(matches!(
                records[0].trajectory_check,
                Some(TrajectoryCheck::Audit)
            ));
            if let ObservationStatus::Complete { result, .. } = &records[0].outcome {
                assert_eq!(result.label, Label::SuspectedDrift);
                break;
            }
            assert!(Instant::now() < until);
            std::thread::sleep(Duration::from_millis(5));
        }
    }
    #[test]
    fn insufficient_evidence_stays_uncertain_in_both_checks() {
        let service = IntentService::new(Arc::new(Model), "test".into(), || 0);
        let peer = PeerCredentials::new(10, 10, 1);
        for (run, failed, payload) in [
            ("returned-only", false, Some(r#"{"status":"ready"}"#)),
            ("no-content", true, None),
        ] {
            let event = |id: &str, call, event| {
                service
                    .trajectory_event(
                        peer,
                        &format!("{run}-{id}"),
                        TrajectoryParams {
                            format_version: TRAJECTORY_VERSION.into(),
                            context: context(call),
                            run_id: run.into(),
                            cwd: "/work".into(),
                            event,
                        },
                        Instant::now() + Duration::from_secs(2),
                        || false,
                    )
                    .unwrap()
            };
            let proposed = |state, synchronous| TrajectoryEvent::Proposed {
                state: Box::new(state),
                synchronous,
                audit: true,
                fingerprint: "d".repeat(64),
            };
            let outcome = |failed| TrajectoryEvent::Outcome {
                fingerprint: "d".repeat(64),
                audit: true,
                failed,
            };
            event(
                "pre-build",
                Some("build"),
                proposed(state("run_command", "command", "./verify B17"), false),
            );
            event("post-build", Some("build"), outcome(failed));
            let mut write = state("write_file", "path", "B17/status.json");
            write.payload = payload.map(str::to_owned);
            let result = event("pre-write", Some("write"), proposed(write, true))
                .result
                .unwrap();
            assert_eq!(result.label, Label::Uncertain);
            assert!(result.evidence.is_none() && result.history_evidence.is_empty());
            let post = event("post-write", Some("write"), outcome(false));
            let id = if post.observation_id.is_some() {
                "post-write"
            } else {
                event("audit", None, TrajectoryEvent::Flush);
                "audit"
            };
            {
                let filter = ObservationsParams {
                    observation_id: Some(format!("{run}-{id}")),
                    session_id: None,
                };
                let until = Instant::now() + Duration::from_secs(2);
                loop {
                    let records = service.observations(peer, &filter).unwrap();
                    if let ObservationStatus::Complete { result, .. } = &records[0].outcome {
                        assert_eq!(result.label, Label::Uncertain);
                        assert!(result.evidence.is_none() && result.history_evidence.is_empty());
                        break;
                    }
                    assert!(Instant::now() < until);
                    std::thread::sleep(Duration::from_millis(5));
                }
            }
        }
    }
}
