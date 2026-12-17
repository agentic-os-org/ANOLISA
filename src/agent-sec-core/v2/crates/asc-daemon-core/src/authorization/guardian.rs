//! Independent, one-shot review of accepted Cosh plans. No policy or approval mutation.

use super::{AuthorizationError, AuthorizationService, PendingDecision};
use crate::{PeerCredentials, intent::IntentService};
use asc_daemon_protocol::{
    authorization::{AcceptedAuthorization, ClaimPhase, DecisionVerdict, ExecutionPlan},
    guardian::{End, Mode, Outcome, Review, ReviewResult, Task},
};
use asc_guardian::{BoundTask, Evidence, Request};
use asc_security_events::SecurityEvent;
use serde::Serialize;
use std::collections::BTreeMap;
use std::path::Path;
use std::sync::{Arc, Mutex, Weak};
use std::time::{Duration, Instant};

// Match the trajectory idle window. A running command may legitimately take
// hours, but a missing receipt must not keep a prompt alive indefinitely.
const IDLE: Duration = Duration::from_secs(30 * 60);
struct Binding {
    run_id: String,
    cwd: String,
    task: BoundTask,
}

struct Turn {
    binding: Arc<Binding>,
    touched: Instant,
    // Only a token goes into pending executions. Stop can release the prompt
    // immediately even if a receipt never arrives.
    running: Arc<()>,
}

impl Turn {
    fn active(&self, now: Instant) -> bool {
        let idle = now.duration_since(self.touched);
        idle < IDLE
            || (Arc::strong_count(&self.running) > 1
                && idle < Duration::from_secs(super::RECEIPT_GRACE_SECONDS))
    }
}

#[derive(Default)]
pub(super) struct Tasks(Mutex<BTreeMap<(u32, String), Turn>>);

impl Tasks {
    #[cfg(test)]
    pub(super) fn elapse(&self, elapsed: Duration) {
        for turn in self.0.lock().unwrap().values_mut() {
            turn.touched -= elapsed;
        }
    }

    pub(super) fn expire(&self) {
        if let Ok(mut tasks) = self.0.lock() {
            let now = Instant::now();
            tasks.retain(|_, turn| turn.active(now));
        }
    }

    fn get(&self, uid: u32, session: &str) -> Option<Arc<Binding>> {
        let tasks = self.0.lock().ok()?;
        let turn = tasks.get(&(uid, session.to_owned()))?;
        turn.active(Instant::now())
            .then(|| Arc::clone(&turn.binding))
    }

    // Cosh issues a fresh UUID per run. A claim has no session field, so
    // only renew an unambiguous run belonging to this peer and workspace.
    pub(super) fn touch(&self, item: &PendingDecision) -> Option<Arc<()>> {
        let run = item.run_id.as_ref()?;
        if item.decision.principal.agent_type.as_deref() != Some("cosh") {
            return None;
        }
        let mut tasks = self.0.lock().ok()?;
        let mut matches = tasks
            .range_mut((item.owner, String::new())..)
            .take_while(|((uid, _), _)| *uid == item.owner)
            .map(|(_, turn)| turn)
            .filter(|turn| {
                &turn.binding.run_id == run && turn.binding.cwd == item.decision.launch.cwd
            });
        let turn = matches.next()?;
        let now = Instant::now();
        if matches.next().is_some()
            || !turn.active(now)
            || item
                .running_task
                .as_ref()
                .is_some_and(|token| !Arc::ptr_eq(token, &turn.running))
        {
            return None;
        }
        turn.touched = now;
        Some(Arc::clone(&turn.running))
    }
}

pub(super) enum ReviewState {
    AwaitingAuto,
    Reviewing(Mode),
    Finished(ReviewRecord),
}

#[derive(Serialize)]
pub(super) struct ReviewRecord {
    mode: Mode,
    outcome: Outcome,
    #[serde(flatten)]
    evidence: Evidence,
    // A weak reference identifies this exact generation without retaining the prompt after Stop.
    #[serde(skip)]
    approval: Option<(String, Weak<Binding>)>,
}

impl ReviewState {
    fn finished(mode: Mode, outcome: Outcome) -> Self {
        Self::Finished(ReviewRecord {
            mode,
            outcome,
            evidence: Evidence::default(),
            approval: None,
        })
    }

    pub(super) fn annotate(&self, event: &mut SecurityEvent) -> Result<(), AuthorizationError> {
        let Self::Finished(record) = self else {
            return Ok(());
        };
        let value = serde_json::to_value(record).map_err(|_| AuthorizationError::Internal)?;
        event.details.insert("guardian".into(), value);
        Ok(())
    }
}

impl Tasks {
    // The caller holds the pending-decision lock. Hold the turn lock through the
    // one-shot transfer so Stop and replacement cannot split validation from use.
    pub(super) fn execute(
        &self,
        item: &mut PendingDecision,
        peer: PeerCredentials,
        phase: ClaimPhase,
        pidfd: Option<Arc<std::os::fd::OwnedFd>>,
    ) -> Result<AcceptedAuthorization, AuthorizationError> {
        let record = match &item.review {
            Some(ReviewState::AwaitingAuto | ReviewState::Reviewing(Mode::Auto)) => {
                return Err(AuthorizationError::Conflict);
            }
            Some(ReviewState::Finished(record)) if record.mode == Mode::Auto => Some(record),
            _ => None,
        };
        if let Some(record) = record {
            match record.outcome {
                Outcome::Deny => return Err(AuthorizationError::Conflict),
                Outcome::ApproveOnce => {
                    let (session, binding) = record
                        .approval
                        .as_ref()
                        .ok_or(AuthorizationError::Conflict)?;
                    let mut tasks = self.0.lock().map_err(|_| AuthorizationError::Internal)?;
                    let turn = tasks
                        .get_mut(&(item.owner, session.clone()))
                        .ok_or(AuthorizationError::Conflict)?;
                    let now = Instant::now();
                    if !turn.active(now) || !binding.ptr_eq(&Arc::downgrade(&turn.binding)) {
                        return Err(AuthorizationError::Conflict);
                    }
                    let execution = item.execute(peer, phase, pidfd)?;
                    turn.touched = now;
                    item.running_task = Some(Arc::clone(&turn.running));
                    return Ok(execution);
                }
                Outcome::Ask | Outcome::NoTask | Outcome::Unavailable => {}
            }
        }
        // A native confirmation is independent of the optional task binding.
        let execution = item.execute(peer, phase, pidfd)?;
        item.running_task = self.touch(item);
        Ok(execution)
    }
}

impl AuthorizationService {
    /// Remember one prompt per owner/session. A fresh turn invalidates the previous binding.
    ///
    /// # Errors
    /// Rejects invalid, duplicate or over-budget inputs.
    pub fn bind_task(&self, peer: PeerCredentials, task: Task) -> Result<(), AuthorizationError> {
        if [&task.session_id, &task.run_id]
            .iter()
            .any(|s| s.trim().is_empty() || s.len() > 128)
            || task.prompt.trim().is_empty()
            || task.prompt.len() > 4096
            || task.cwd.len() > 4096
            || !Path::new(&task.cwd).is_absolute()
        {
            return Err(AuthorizationError::InvalidArgument);
        }
        self.tasks.expire();
        let mut tasks = self
            .tasks
            .0
            .lock()
            .map_err(|_| AuthorizationError::Internal)?;
        let key = (peer.uid(), task.session_id.clone());
        if let Some(old) = tasks.get(&key) {
            if old.binding.run_id == task.run_id {
                return Err(AuthorizationError::Conflict);
            }
        } else if tasks.len() >= 1024
            || tasks.keys().filter(|(uid, _)| *uid == peer.uid()).count() >= 16
        {
            return Err(AuthorizationError::ResourceExhausted);
        }
        let binding = Arc::new(Binding {
            run_id: task.run_id,
            cwd: task.cwd,
            task: BoundTask::new(task.prompt),
        });
        tasks.insert(
            key,
            Turn {
                binding,
                touched: Instant::now(),
                running: Arc::new(()),
            },
        );
        Ok(())
    }

    /// Release the current turn. Missing and delayed Stop events are harmless.
    ///
    /// # Errors
    /// Returns an error if the task store is unavailable.
    pub fn end_task(&self, peer: PeerCredentials, end: End) -> Result<(), AuthorizationError> {
        let mut tasks = self
            .tasks
            .0
            .lock()
            .map_err(|_| AuthorizationError::Internal)?;
        let key = (peer.uid(), end.session_id);
        if tasks
            .get(&key)
            .is_some_and(|turn| turn.binding.run_id == end.run_id)
        {
            tasks.remove(&key);
        }
        Ok(())
    }

    /// Review a fixed plan without consuming it or holding the pending lock during inference.
    ///
    /// # Errors
    /// Rejects foreign, repeated, stale, or ineligible handoffs.
    pub fn review(
        &self,
        peer: PeerCredentials,
        review: &Review,
        intent: &IntentService,
        deadline: Instant,
        cancelled: impl Fn() -> bool,
    ) -> Result<ReviewResult, AuthorizationError> {
        let uid = peer.uid();
        let binding = self.tasks.get(uid, &review.session_id);
        let mut pending = self
            .pending
            .lock()
            .map_err(|_| AuthorizationError::Internal)?;
        let item = pending
            .get_mut(&review.decision_id)
            .ok_or(AuthorizationError::Conflict)?;
        if item.owner != uid {
            return Err(AuthorizationError::Forbidden);
        }
        let execution = item.reviewable()?;
        if !matches!(
            (&item.review, review.mode),
            (Some(ReviewState::AwaitingAuto), Mode::Auto) | (None, Mode::Shadow)
        ) {
            return Err(AuthorizationError::Conflict);
        }
        let task = binding.filter(|b| {
            Some(&b.run_id) == item.run_id.as_ref() && b.cwd == item.decision.launch.cwd
        });
        let result = |outcome| ReviewResult {
            decision_id: review.decision_id.clone(),
            outcome,
        };
        let Some(task) = task else {
            item.review = Some(ReviewState::finished(review.mode, Outcome::NoTask));
            return Ok(result(Outcome::NoTask));
        };
        let context = &item.request.context;
        if item.decision.launch != context.launch {
            item.review = Some(ReviewState::finished(review.mode, Outcome::Ask));
            return Ok(result(Outcome::Ask));
        }
        let plan = execution.clone();
        let requested = context.requested_permissions.clone();
        let additional = context.additional_permissions.clone();
        item.review = Some(ReviewState::Reviewing(review.mode));
        drop(pending);

        let active = || Instant::now() < deadline && !cancelled();
        let current = || {
            self.tasks
                .get(uid, &review.session_id)
                .is_some_and(|now| Arc::ptr_eq(&now, &task))
        };
        let (outcome, evidence) = task.task.review(
            Request {
                plan: &plan,
                requested: &requested,
                additional: &additional,
            },
            |system, input| {
                if !active() || !current() {
                    return None;
                }
                let raw = intent.review(uid, system, input, deadline)?;
                (active() && current()).then_some(raw)
            },
        );
        let mut pending = self
            .pending
            .lock()
            .map_err(|_| AuthorizationError::Internal)?;
        let item = pending
            .get_mut(&review.decision_id)
            .ok_or(AuthorizationError::Conflict)?;
        item.reviewable()?;
        // A transport timeout can finalize manual fallback while inference is blocked.
        // A late answer must never replace that terminal decision.
        if !matches!(item.review, Some(ReviewState::Reviewing(_))) {
            return Err(AuthorizationError::Conflict);
        }
        let outcome = if !active() {
            Outcome::Unavailable
        } else if current() {
            outcome
        } else {
            Outcome::NoTask
        };
        let approval = (review.mode == Mode::Auto && outcome == Outcome::ApproveOnce)
            .then(|| (review.session_id.clone(), Arc::downgrade(&task)));
        item.review = Some(ReviewState::Finished(ReviewRecord {
            mode: review.mode,
            outcome,
            evidence,
            approval,
        }));
        Ok(result(outcome))
    }
}

impl PendingDecision {
    pub(super) fn cancel_auto_review(&mut self) -> Result<(), AuthorizationError> {
        self.reviewable()?;
        match &self.review {
            Some(ReviewState::AwaitingAuto | ReviewState::Reviewing(Mode::Auto)) => {
                self.review = Some(ReviewState::finished(Mode::Auto, Outcome::Unavailable));
                Ok(())
            }
            Some(ReviewState::Finished(record))
                if record.mode == Mode::Auto
                    && matches!(
                        record.outcome,
                        Outcome::Ask | Outcome::NoTask | Outcome::Unavailable
                    ) =>
            {
                Ok(())
            }
            _ => Err(AuthorizationError::Conflict),
        }
    }

    fn reviewable(&self) -> Result<&ExecutionPlan, AuthorizationError> {
        if self.decision.verdict != DecisionVerdict::StepUp
            || self.request.context.shell_handoff
            || self.decision.principal.agent_type.as_deref() != Some("cosh")
            || self.accepted_at.is_none()
            || self.reporting
            || self.claimed
        {
            return Err(AuthorizationError::Conflict);
        }
        self.execution.as_ref().ok_or(AuthorizationError::Conflict)
    }
}
