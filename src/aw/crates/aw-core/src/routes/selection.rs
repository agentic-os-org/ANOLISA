//! Native callbacks and observation selectors for one admitted event.

use crate::admission::{matches_tool_selectors, AdmittedStep, StepExecution};
use serde_json::{json, Value};

/// Whether this admitted step is an observation deferred by the event runtime.
pub fn is_shadow(document: &Value, step: &AdmittedStep) -> bool {
    aw_config::requirements::configured_step(document, &step.event, &step.step_id)
        .is_some_and(|configured| configured["mode"] == "shadow")
}

/// An output-only chain may omit oversized arguments when every consumer opts in.
pub fn optional_tool_input(document: &Value, steps: &[AdmittedStep], event: &str) -> bool {
    let mut after = steps.iter().filter(|s| s.event == "tool.after").peekable();
    event == "tool.after"
        && !steps
            .iter()
            .any(|s| matches!(s.event.as_str(), "tool.before" | "permission.request"))
        && after.peek().is_some()
        && after.all(|s| {
            aw_config::requirements::configured_step(document, event, &s.step_id)
                .is_some_and(|row| row["optional_tool_input"] == true)
        })
}

/// Select the native callbacks for an event.
///
/// Enforcing steps own the callback path. A shadow-only event retains one
/// neutral trigger so the Service can open the event and evaluate its shadows.
pub fn callback_steps<'a>(
    document: &Value,
    steps: &'a [AdmittedStep],
    event: &str,
) -> Vec<&'a AdmittedStep> {
    let mut selected: Vec<_> = steps.iter().filter(|step| step.event == event).collect();
    if selected.iter().any(|step| !is_shadow(document, step)) {
        selected.retain(|step| !is_shadow(document, step));
    } else {
        selected.truncate(1);
    }
    selected
}

// Shadows need an open event but never grant enforcement authority.
// All steps share the event filter. Carry their union on one callback.
pub(super) fn shadow_tools(
    document: &Value,
    steps: &[AdmittedStep],
    first: &AdmittedStep,
) -> Option<Value> {
    if !matches!(first.event.as_str(), "tool.before" | "tool.after") {
        return None;
    }
    let tools: Vec<_> = steps
        .iter()
        .filter(|step| step.event == first.event && is_shadow(document, step))
        .flat_map(|step| &step.step_tools)
        .collect();
    (!tools.is_empty()).then(|| {
        json!({
            "event_tools": first.event_tools,
            "step_tools": tools,
            "only": is_shadow(document, first),
        })
    })
}

/// Checks whether a `tool.before` step inspects a specific native Skill tool.
pub fn matches_skill_tool(step: &AdmittedStep, source_id: &str, tool_name: &str) -> bool {
    step.event == "tool.before"
        && matches!(&step.execution, StepExecution::Provider { operation, .. } if operation == "check_skill")
        && matches_tool_selectors(
            &step.event_tools,
            &step.step_tools,
            Some(source_id),
            Some(tool_name),
            Some(tool_name),
        )
}
