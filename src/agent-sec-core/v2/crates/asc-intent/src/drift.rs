//! Intent drift checks comparing actions with user-confirmed tasks.

use std::time::Instant;

use asc_model_client::provider::{ModelProvider, ProviderError};
use serde_json::Value;
use thiserror::Error;

mod types;
pub use types::{Action, DriftResult, DriftState, Evidence, Label, Task};

const STATE_BYTES: usize = 4 * 1024;
const SYSTEM: &str = include_str!("../prompts/intent-drift.md");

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
        match provider.complete(model, SYSTEM, &self.input, deadline) {
            Ok(content) => {
                let action =
                    serde_json::to_value(&self.state.action).map_err(|_| DriftError::Encoding)?;
                Ok(grounded_result(
                    &content,
                    &action,
                    self.state.payload.as_deref(),
                ))
            }
            Err(ProviderError::InvalidResponse | ProviderError::ResponseTooLarge) => {
                Ok(uncertain("The model returned an unusable drift judgment."))
            }
            Err(error) => Err(error.into()),
        }
    }
}

fn encode_state(state: &DriftState) -> Result<String, DriftError> {
    if state.task.goal.len() > 512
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

fn grounded_result(content: &str, action: &Value, payload: Option<&str>) -> DriftResult {
    let Ok(mut result) = serde_json::from_str::<DriftResult>(content) else {
        return uncertain("The model returned an unusable drift judgment.");
    };
    if result.reason.trim().is_empty()
        || result.reason.len() > 1024
        || result.reason.chars().any(char::is_control)
    {
        return uncertain("The model returned an unusable explanation.");
    }
    if result.label == Label::Uncertain {
        result.evidence = None;
    } else if !result
        .evidence
        .as_ref()
        .is_some_and(|evidence| evidence_matches(evidence, action, payload))
    {
        return uncertain("The model did not quote verifiable evidence from the proposed action.");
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
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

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
            let result = grounded_result(&content, &action, Some(payload));
            assert_eq!(result.label, Label::Uncertain);
            assert!(result.evidence.is_none());
        }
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
                grounded_result(&reply.to_string(), &action, None).label,
                label
            );
        }
    }
}
