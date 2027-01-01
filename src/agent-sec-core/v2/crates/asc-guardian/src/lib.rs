//! Guardian evaluates an immutable execution plan. It never issues permissions.
//! The caller owns peer identity, session lifetime, deadlines and execution claims.

use asc_daemon_protocol::{
    authorization::{ApprovalTarget, ExecutionPlan, OsPermissionSet},
    guardian::Outcome,
};
use serde::Serialize;
use std::sync::Mutex;

mod policy;

/// One user turn. Only task-derived constraints may survive across reviews.
pub struct BoundTask {
    prompt: String,
    scope: Mutex<Option<policy::TaskScope>>,
}

/// Bounded evidence for the audit receipt. No prompts, paths or free-form model text.
#[derive(Clone, Default, Serialize)]
pub struct Evidence {
    #[serde(skip_serializing_if = "Option::is_none")]
    task_effects: Option<policy::Limits>,
    #[serde(skip_serializing_if = "Option::is_none")]
    assessment: Option<policy::Assessment>,
}

/// Immutable facts from the same authorized handoff.
#[derive(Clone, Copy)]
pub struct Request<'a> {
    /// Final plan after the policy decision and backend preparation.
    pub plan: &'a ExecutionPlan,
    /// Initial command scope before combining explicit additions.
    pub requested: &'a OsPermissionSet,
    /// Explicit requests, including any already covered by the initial scope.
    pub additional: &'a [ApprovalTarget],
}

impl BoundTask {
    /// Bind the original user message without sending it to a provider.
    pub fn new(prompt: String) -> Self {
        Self {
            prompt,
            scope: Mutex::default(),
        }
    }

    /// Evaluate one plan using the host's bounded provider. Concurrent inference
    /// on a new binding defers to the user rather than waiting on a model call.
    pub fn review(
        &self,
        request: Request<'_>,
        mut infer: impl FnMut(&str, &str) -> Option<String>,
    ) -> (Outcome, Evidence) {
        let mut evidence = Evidence::default();
        let Some(candidate) = policy::Candidate::from_request(&request, &self.prompt) else {
            return (Outcome::Ask, evidence);
        };
        let Some(scope) = self.constraints(|| infer(policy::TASK_SYSTEM, &self.prompt)) else {
            return (Outcome::Unavailable, evidence);
        };
        evidence.task_effects = Some(scope.effects);
        if !candidate.compatible(scope.effects) || !scope.permits(&request) {
            return (Outcome::Ask, evidence);
        }
        evidence.assessment =
            infer(policy::SYSTEM, &candidate.input).and_then(|raw| policy::Assessment::parse(&raw));
        let outcome = candidate.outcome(scope.effects, evidence.assessment.as_ref());
        (outcome, evidence)
    }

    fn constraints(&self, infer: impl FnOnce() -> Option<String>) -> Option<policy::TaskScope> {
        let mut cached = self.scope.try_lock().ok()?;
        if cached.is_none() {
            *cached = policy::TaskScope::parse(&infer()?, &self.prompt);
        }
        cached.clone()
    }
}
