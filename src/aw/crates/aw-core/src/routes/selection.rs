//! Native callbacks and observation selectors for one admitted event.

use crate::admission::AdmittedStep;
use serde_json::{json, Value};

/// Whether this admitted step is an observation deferred by the event runtime.
pub fn is_shadow(document: &Value, step: &AdmittedStep) -> bool {
    aw_config::requirements::configured_step(document, &step.event, &step.step_id)
        .is_some_and(|configured| configured["mode"] == "shadow")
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
