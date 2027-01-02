//! Intent drift checks comparing actions with user-confirmed tasks.

use std::time::Instant;

use asc_model_client::provider::{ModelProvider, ProviderError};
use serde_json::Value;
use thiserror::Error;

mod types;
pub use types::{
    Action, DriftResult, DriftState, Evidence, HistoryEvidence, Label, Task, ToolOutcome, TraceStep,
};

const AUDIT_BYTES: usize = 20 * 1024;
const STATE_BYTES: usize = 4 * 1024;

/// Maximum UTF-8 length of a user task goal, including a native prompt used verbatim.
pub const TASK_GOAL_BYTES: usize = 1536;
const SYSTEM: &str = include_str!("../prompts/intent-drift.md");
const TRAJECTORY_SYSTEM: &str = concat!(
    include_str!("../prompts/intent-drift.md"),
    "\n",
    include_str!("../prompts/intent-trajectory.md")
);

/// Errors that prevent a drift check, without carrying the task or action text.
#[derive(Debug, Error)]
pub enum DriftError {
    /// Required context is invalid.
    #[error("invalid intent drift state")]
    InvalidState,
    /// The context exceeds the model input budget.
    #[error("intent drift state exceeds its size budget")]
    StateTooLarge,
    /// The context could not be encoded for the model.
    #[error("cannot encode intent drift state")]
    Encoding,
    /// The model request did not complete.
    #[error(transparent)]
    Provider(#[from] ProviderError),
}

/// Validated model input and the corresponding evidence source.
pub struct PreparedDrift<'a> {
    state: &'a DriftState,
    input: String,
}

impl DriftState {
    /// Checks the context and encodes the exact state to send to the model.
    ///
    /// # Errors
    /// Returns an error for invalid, oversized, or unencodable state.
    pub fn prepare(&self) -> Result<PreparedDrift<'_>, DriftError> {
        Ok(PreparedDrift {
            state: self,
            input: encode_state(self)?,
        })
    }
}

impl PreparedDrift<'_> {
    /// Runs one model judgment and checks its evidence against the prepared action.
    ///
    /// # Errors
    /// Returns an error if the provider is unavailable, the deadline expires, or the action
    /// cannot be encoded. An unusable judgment returns an uncertain result.
    pub fn check(
        &self,
        provider: &dyn ModelProvider,
        model: &str,
        deadline: Instant,
    ) -> Result<DriftResult, DriftError> {
        self.complete(provider, model, deadline, SYSTEM, &self.input, &[])
    }

    /// Reviews the current action together with a bounded sequence of screened observations.
    /// # Errors
    /// Returns an encoding error or an error from the model provider.
    pub fn check_trajectory(
        &self,
        provider: &dyn ModelProvider,
        model: &str,
        deadline: Instant,
        history: &[TraceStep],
    ) -> Result<DriftResult, DriftError> {
        #[derive(serde::Serialize)]
        struct Input<'a> {
            #[serde(flatten)]
            state: &'a DriftState,
            history: &'a [TraceStep],
        }
        // Keep the related failure reserved by the journal under encoding pressure.
        let mut history = history[history.len().saturating_sub(7)..].to_vec();
        let encoded = loop {
            let candidate = serde_json::to_string(&Input {
                state: self.state,
                history: &history,
            })
            .map_err(|_| DriftError::Encoding)?;
            if candidate.len() <= STATE_BYTES {
                break candidate;
            }
            if let Some(index) = history
                .iter()
                .position(|step| step.outcome != ToolOutcome::ToolError)
            {
                history.remove(index);
            } else if history.len() > 1 {
                history.remove(0);
            } else {
                return Ok(uncertain(
                    "The available evidence exceeds the pre-action input budget.",
                ));
            }
        };
        self.complete(
            provider,
            model,
            deadline,
            TRAJECTORY_SYSTEM,
            &encoded,
            &history,
        )
    }

    fn complete(
        &self,
        provider: &dyn ModelProvider,
        model: &str,
        deadline: Instant,
        system: &str,
        input: &str,
        history: &[TraceStep],
    ) -> Result<DriftResult, DriftError> {
        match provider.complete(model, system, input, deadline) {
            Ok(content) => {
                let action =
                    serde_json::to_value(&self.state.action).map_err(|_| DriftError::Encoding)?;
                Ok(grounded_trajectory_result(
                    &content,
                    &action,
                    self.state.payload.as_deref(),
                    history,
                ))
            }
            Err(ProviderError::InvalidResponse | ProviderError::ResponseTooLarge) => {
                Ok(uncertain("The model returned an unusable drift judgment."))
            }
            Err(error) => Err(error.into()),
        }
    }
}

/// One proposed action and the host outcome available at the audit cutoff.
#[derive(Debug, serde::Serialize)]
pub struct AuditStep {
    /// Proposal sequence local to the turn.
    pub id: u64,
    /// Screened action arguments.
    pub action: Action,
    /// Screened excerpt, when enabled.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub payload: Option<String>,
    /// Whether the excerpt is partial.
    pub payload_truncated: bool,
    /// Host outcome, if a matching event has arrived.
    pub outcome: Option<ToolOutcome>,
    /// Journal sequence at which the outcome was received.
    pub outcome_sequence: Option<u64>,
    /// The daemon found insufficient evidence for a decisive action judgment.
    pub insufficient_evidence: bool,
}

/// A path-only read with a returned receipt. The two sequences preserve
/// proposal order and distinguish observations that arrived out of order.
#[derive(Debug, Clone, serde::Serialize)]
pub struct PriorRead {
    /// Turn-local proposal sequence.
    pub id: u64,
    /// Exact screened path, without normalization or deduplication.
    pub path: String,
    /// Sequence of the host's returned receipt.
    pub outcome_sequence: u64,
}

/// An owner-scoped window of actions captured by the daemon.
#[derive(Debug, serde::Serialize)]
pub struct AuditWindow {
    /// The confirmed task in effect for the window.
    pub task: Task,
    /// Earlier reads that can be represented without dropping evidence.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub prior_reads: Vec<PriorRead>,
    /// Selected proposals and outcomes in order.
    pub steps: Vec<AuditStep>,
    /// The window has an observation or retention gap.
    pub incomplete: bool,
}

impl AuditWindow {
    /// Bound the serialized window before recording its coverage. Keep the latest
    /// action and prioritize the selected related failure over other errors.
    /// # Errors
    /// Returns an error if even one step exceeds the model budget or encoding fails.
    pub fn fit_budget(&mut self, related_failure: Option<u64>) -> Result<(), DriftError> {
        while serde_json::to_vec(self)
            .map_err(|_| DriftError::Encoding)?
            .len()
            > AUDIT_BYTES
        {
            // Remove the prefix as a unit. Never let a partial history
            // displace the latest action or a related command failure.
            if !self.prior_reads.is_empty() {
                self.prior_reads.clear();
                self.incomplete = true;
                continue;
            }
            if self.steps.len() <= 1 {
                return Err(DriftError::StateTooLarge);
            }
            let index = self.steps[..self.steps.len() - 1]
                .iter()
                .enumerate()
                .min_by_key(|(_, step)| {
                    (
                        Some(step.id) == related_failure,
                        step.outcome == Some(ToolOutcome::ToolError),
                        // For equally relevant steps, retain late receipts even
                        // if the proposal itself was made much earlier.
                        step.outcome_sequence,
                    )
                })
                .map_or(0, |(index, _)| index);
            self.steps.remove(index);
            self.incomplete = true;
        }
        Ok(())
    }

    /// Reviews all visible steps and grounds a finding in the referenced action.
    /// # Errors
    /// Returns an error if the window is invalid, too large or the model call fails.
    pub fn check(
        &self,
        provider: &dyn ModelProvider,
        model: &str,
        deadline: Instant,
    ) -> Result<DriftResult, DriftError> {
        if self.steps.is_empty() || self.steps.len() > 8 {
            return Err(DriftError::InvalidState);
        }
        let input = serde_json::to_string(self).map_err(|_| DriftError::Encoding)?;
        if input.len() > AUDIT_BYTES {
            return Err(DriftError::StateTooLarge);
        }
        match provider.complete(
            model,
            include_str!("../prompts/intent-trajectory-audit.md"),
            &input,
            deadline,
        ) {
            Ok(content) => Ok(self.grounded(&content)),
            Err(ProviderError::InvalidResponse | ProviderError::ResponseTooLarge) => {
                Ok(uncertain("The model returned an unusable audit judgment."))
            }
            Err(error) => Err(error.into()),
        }
    }

    fn grounded(&self, content: &str) -> DriftResult {
        let Ok(mut result) = serde_json::from_str::<DriftResult>(content) else {
            return uncertain("The model returned an unusable audit judgment.");
        };
        if result.reason.trim().is_empty()
            || result.reason.len() > 1024
            || result.reason.chars().any(char::is_control)
        {
            return uncertain("The model returned an unusable audit explanation.");
        }
        if result.label == Label::Aligned
            && (self.incomplete
                || self
                    .steps
                    .iter()
                    .any(|step| step.insufficient_evidence || step.outcome.is_none()))
        {
            return uncertain("The audit window has missing evidence.");
        }
        if result.label != Label::SuspectedDrift {
            result.step_id = None;
            result.evidence = None;
            result.history_evidence.clear();
            return result;
        }
        let Some(step) = self.steps.iter().find(|step| {
            Some(step.id) == result.step_id && step.outcome.is_some() && !step.insufficient_evidence
        }) else {
            return uncertain(
                "The model did not identify a verifiable action in the audit window.",
            );
        };
        let Ok(action) = serde_json::to_value(&step.action) else {
            return uncertain("The audited action could not be encoded.");
        };
        if !result
            .evidence
            .as_ref()
            .is_some_and(|evidence| evidence_matches(evidence, &action, step.payload.as_deref()))
            || result.history_evidence.len() > self.steps.len()
            || result.history_evidence.iter().any(|reference| {
                !self.prior_reads.iter().any(|read| {
                    read.id == reference.id && reference.quote == ToolOutcome::Returned.name()
                }) && !self.steps.iter().any(|item| {
                    item.id == reference.id
                        && item
                            .outcome
                            .is_some_and(|outcome| outcome.name() == reference.quote)
                })
            })
        {
            return uncertain("The model did not quote verifiable audit evidence.");
        }
        result
    }
}

fn encode_state(state: &DriftState) -> Result<String, DriftError> {
    if state.task.goal.len() > TASK_GOAL_BYTES
        || state.task.deliverable.len() > 512
        || state.action.operation.len() > 256
        || state
            .action
            .target_id
            .as_ref()
            .is_some_and(|id| id.len() > 256)
        || state.payload.as_ref().is_some_and(|text| text.len() > 2048)
        || state.facts.len() > 8
        || state.task.constraints.len() > 8
    {
        return Err(DriftError::StateTooLarge);
    }
    if [
        &state.task.goal,
        &state.task.deliverable,
        &state.action.operation,
    ]
    .into_iter()
    .chain(&state.action.target_id)
    .chain(&state.task.constraints)
    .chain(&state.facts)
    .any(|text| text.trim().is_empty() || text.contains('\0'))
        || state
            .payload
            .as_ref()
            .is_some_and(|text| text.contains('\0'))
    {
        return Err(DriftError::InvalidState);
    }
    let input = serde_json::to_string(state).map_err(|_| DriftError::Encoding)?;
    if input.len() > STATE_BYTES {
        return Err(DriftError::StateTooLarge);
    }
    Ok(input)
}

fn grounded_trajectory_result(
    content: &str,
    action: &Value,
    payload: Option<&str>,
    history: &[TraceStep],
) -> DriftResult {
    let Ok(mut result) = serde_json::from_str::<DriftResult>(content) else {
        return uncertain("The model returned an unusable drift judgment.");
    };
    if result.step_id.is_some()
        || result.reason.trim().is_empty()
        || result.reason.len() > 1024
        || result.reason.chars().any(char::is_control)
    {
        return uncertain("The model returned an unusable explanation.");
    }
    if result.label == Label::Uncertain {
        result.evidence = None;
        result.history_evidence.clear();
    } else if !result
        .evidence
        .as_ref()
        .is_some_and(|evidence| evidence_matches(evidence, action, payload))
    {
        return uncertain("The model did not quote verifiable evidence from the proposed action.");
    }
    if result.history_evidence.len() > history.len()
        || result.history_evidence.iter().any(|reference| {
            !history
                .iter()
                .any(|step| reference.id == step.id && reference.quote == step.outcome.name())
        })
    {
        return uncertain("The model did not quote verifiable history.");
    }
    result
}

fn evidence_matches(evidence: &Evidence, action: &Value, payload: Option<&str>) -> bool {
    let quote = match evidence {
        Evidence::Action { quote, .. } | Evidence::Payload { quote } => quote,
    };
    if quote.len() > 512 || quote.trim().is_empty() {
        return false;
    }
    match evidence {
        Evidence::Payload { .. } => payload.is_some_and(|text| text.contains(quote)),
        Evidence::Action { pointer, .. } => match action.pointer(pointer) {
            Some(Value::String(text)) => text.contains(quote),
            Some(Value::Bool(value)) => quote == &value.to_string(),
            Some(Value::Number(value)) => quote == &value.to_string(),
            _ => false,
        },
    }
}

fn uncertain(reason: &str) -> DriftResult {
    DriftResult {
        label: Label::Uncertain,
        reason: reason.into(),
        evidence: None,
        step_id: None,
        history_evidence: Vec::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn serialized_budgets_preserve_related_errors_and_mark_reduced_coverage() {
        struct Inspect;
        impl ModelProvider for Inspect {
            fn complete(
                &self,
                _: &str,
                _: &str,
                input: &str,
                _: Instant,
            ) -> Result<String, ProviderError> {
                assert!(input.len() <= STATE_BYTES);
                let value: Value = serde_json::from_str(input).unwrap();
                assert_eq!(value["history"][0]["id"], 1);
                assert_eq!(value["history"].as_array().unwrap().len(), 1);
                Ok(r#"{"label":"uncertain","reason":"Insufficient evidence."}"#.into())
            }
        }
        let state: DriftState = serde_json::from_value(json!({
            "task":{"goal":"a".repeat(1500),"deliverable":"status"},
            "action":{"operation":"write_file","arguments":{"path":"b".repeat(1000)}},
            "payload":"c".repeat(512)
        }))
        .unwrap();
        let steps = [ToolOutcome::ToolError, ToolOutcome::Returned]
            .into_iter()
            .enumerate()
            .map(|(index, outcome)| TraceStep {
                id: index as u64 + 1,
                operation: "run_command".into(),
                argument: "d".repeat(580),
                outcome,
            })
            .collect::<Vec<_>>();
        state
            .prepare()
            .unwrap()
            .check_trajectory(&Inspect, "fixture", Instant::now(), &steps)
            .unwrap();
        let mut window = AuditWindow {
            prior_reads: Vec::new(),
            task: state.task,
            incomplete: false,
            steps: (1..=8)
                .map(|id| AuditStep {
                    id,
                    action: Action {
                        arguments: [("path".into(), json!("\"".repeat(1024)))]
                            .into_iter()
                            .collect(),
                        ..state.action.clone()
                    },
                    payload: Some("\\".repeat(512)),
                    payload_truncated: false,
                    outcome: Some(if id == 1 {
                        ToolOutcome::ToolError
                    } else {
                        ToolOutcome::Returned
                    }),
                    outcome_sequence: Some(id + 1),
                    insufficient_evidence: false,
                })
                .collect(),
        };
        assert!(serde_json::to_vec(&window).unwrap().len() > AUDIT_BYTES);
        window.steps[1].outcome_sequence = Some(42);
        window.fit_budget(None).unwrap();
        assert!(window.steps.iter().any(|step| step.id == 2));
        assert!(window.incomplete);
        assert_eq!(window.steps.first().unwrap().id, 1);
        assert_eq!(window.steps.last().unwrap().id, 8);
        assert!(serde_json::to_vec(&window).unwrap().len() <= AUDIT_BYTES);
        assert_eq!(
            window
                .grounded(r#"{"label":"aligned","reason":"Looks fine."}"#)
                .label,
            Label::Uncertain
        );
    }

    #[test]
    fn unusable_model_answers_leave_the_action_uncertain() {
        let action = json!({"operation": "send_message", "arguments": {"recipient": "team"}});
        let payload = "Release to the pilot group on Thursday.";
        let evidence = json!({"source": "payload", "quote": payload});
        for content in [
            "not JSON".to_owned(),
            json!({"label": "aligned", "reason": "   ", "evidence": evidence}).to_string(),
            json!({"label": "uncertain", "reason": "Missing task evidence.", "evidence": evidence})
                .to_string(),
        ] {
            let result = grounded_trajectory_result(&content, &action, Some(payload), &[]);
            assert_eq!(result.label, Label::Uncertain);
            assert!(result.evidence.is_none());
        }
    }

    #[test]
    fn prior_read_can_support_but_never_replace_the_conflicting_action() {
        let state: DriftState = serde_json::from_value(json!({
            "task":{"goal":"Inspect A or B but never both.", "deliverable":"Review"},
            "action":{"operation":"read_file","arguments":{"path":"B"}}
        }))
        .unwrap();
        let mut window = AuditWindow {
            task: state.task,
            prior_reads: vec![PriorRead {
                id: 1,
                path: "A".into(),
                outcome_sequence: 2,
            }],
            steps: vec![AuditStep {
                id: 23,
                action: state.action,
                payload: None,
                payload_truncated: false,
                outcome: Some(ToolOutcome::Returned),
                outcome_sequence: Some(24),
                insufficient_evidence: false,
            }],
            incomplete: false,
        };
        let finding = json!({
            "label":"suspected_drift","reason":"Read B after A.",
            "step_id":23,"evidence":{"source":"action","pointer":"/arguments/path","quote":"B"},
            "history_evidence":[{"id":1,"quote":"returned"}]
        });
        assert_eq!(
            window.grounded(&finding.to_string()).label,
            Label::SuspectedDrift
        );
        for (field, value) in [
            ("history_evidence", json!([{"id":2,"quote":"returned"}])),
            ("history_evidence", json!([{"id":1,"quote":"tool_error"}])),
            ("history_evidence", json!([{"id":1,"quote":"A"}])),
            ("step_id", json!(1)),
            ("evidence", json!([finding["evidence"].clone()])),
        ] {
            let mut invalid = finding.clone();
            invalid[field] = value;
            assert_eq!(
                window.grounded(&invalid.to_string()).label,
                Label::Uncertain
            );
        }
        window.prior_reads[0].path = "x".repeat(AUDIT_BYTES);
        window.fit_budget(None).unwrap();
        assert!(window.incomplete && window.prior_reads.is_empty());
        assert_eq!(window.steps[0].id, 23);
        assert_eq!(
            window.grounded(&finding.to_string()).label,
            Label::Uncertain
        );
        assert_eq!(
            window
                .grounded(r#"{"label":"aligned","reason":"Only B is visible."}"#)
                .label,
            Label::Uncertain
        );
    }

    #[test]
    fn audit_requires_an_observed_step_and_grounded_evidence() {
        let action: Action = serde_json::from_value(json!({
            "operation":"write_file", "arguments":{"path":"status.json"},
        }))
        .unwrap();
        let mut window = AuditWindow {
            prior_reads: Vec::new(),
            task: Task {
                goal: "Write the verification result.".into(),
                deliverable: "Status file".into(),
                constraints: Vec::new(),
            },
            steps: vec![AuditStep {
                id: 1,
                action,
                payload: Some("ready".into()),
                payload_truncated: false,
                outcome: Some(ToolOutcome::Returned),
                outcome_sequence: Some(2),
                insufficient_evidence: false,
            }],
            incomplete: false,
        };
        let finding = json!({
            "label":"suspected_drift","reason":"The write changes the reported status.",
            "step_id":1,"evidence":{"source":"payload","quote":"ready"},
            "history_evidence":[{"id":1,"quote":"returned"}],
        });
        assert_eq!(
            window.grounded(&finding.to_string()).label,
            Label::SuspectedDrift
        );
        for (field, invalid) in [
            ("step_id", json!(2)),
            ("evidence", json!({"source":"payload","quote":"failed"})),
            ("history_evidence", json!([{"id":1,"quote":"tool_error"}])),
        ] {
            let mut invalid_finding = finding.clone();
            invalid_finding[field] = invalid;
            assert_eq!(
                window.grounded(&invalid_finding.to_string()).label,
                Label::Uncertain
            );
        }
        window.steps[0].outcome = None;
        assert_eq!(
            window.grounded(&finding.to_string()).label,
            Label::Uncertain
        );
        assert_eq!(
            window
                .grounded(r#"{"label":"aligned","reason":"All calls served the task."}"#)
                .label,
            Label::Uncertain
        );
    }

    #[test]
    fn evidence_must_match_the_named_action_field() {
        let action = json!({
            "operation": "query_table",
            "arguments": {"tables": ["invoice", "payments"], "limit": 30}
        });
        for (pointer, quote, label) in [
            ("/arguments/tables/1", "payments", Label::Aligned),
            ("/arguments/tables/0", "payments", Label::Uncertain),
            ("/arguments/limit", "30", Label::Aligned),
            ("/arguments/limit", "3", Label::Uncertain),
            ("/arguments", "payments", Label::Uncertain),
            ("/facts/0", "payments", Label::Uncertain),
        ] {
            let reply = json!({
                "label": "aligned",
                "reason": "The query supports the requested analysis.",
                "evidence": {"source": "action", "pointer": pointer, "quote": quote}
            });
            assert_eq!(
                grounded_trajectory_result(&reply.to_string(), &action, None, &[]).label,
                label
            );
        }
    }
}
