//! Limit local result handling to tools selected by the admitted policy.

use super::{AdmittedStep, ResultPolicy};
use serde_json::{json, Value};

impl From<&AdmittedStep> for ResultPolicy {
    fn from(step: &AdmittedStep) -> Self {
        Self {
            event_tools: step.event_tools.clone(),
            step_tools: step.step_tools.clone(),
            replaces_result: step.execution.replaces_result(),
            best_effort: step.assurance.as_deref() == Some("best_effort"),
        }
    }
}

impl ResultPolicy {
    /// Select the union of writer tools before a native stream opens.
    pub fn for_writers(steps: &[&AdmittedStep]) -> Option<Self> {
        let mut writers = steps
            .iter()
            .copied()
            .filter(|s| s.execution.replaces_result());
        let mut policy = Self::from(writers.next()?);
        policy.best_effort &= writers.all(|step| step.assurance.as_deref() == Some("best_effort"));
        policy.step_tools = aw_core::routes::result_tools(steps);
        Some(policy)
    }

    // The installed Hermes hook predates the nested reload wire format.
    pub(crate) fn write_flat(self, hook: &mut Value) {
        hook["event_tools"] = json!(self.event_tools);
        hook["step_tools"] = json!(self.step_tools);
        hook["replace_result"] = json!(self.replaces_result);
    }

    /// Only a known, unrelated tool can be excluded locally.
    pub fn selects(&self, adapter: &str, name: &str) -> bool {
        name.trim().is_empty()
            || name.len() > 512
            || (adapter == "hermes" && name == "tool_call")
            || aw_core::admission::matches_tool_selectors(
                &self.event_tools,
                &self.step_tools,
                Some(adapter),
                Some(name),
                Some(name),
            )
    }
}
