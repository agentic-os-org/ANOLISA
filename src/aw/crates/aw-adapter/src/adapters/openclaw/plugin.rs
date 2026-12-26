//! Bind Gateway registrations to the admitted events and fixed tool selectors.
use super::*;

pub(super) struct Registration {
    pub hooks: Value,
    pub selectors: Value,
    pub events: BTreeMap<String, HookEvent>,
}

pub(super) fn register(input: &LaunchInput, steps: &[AdmittedStep]) -> Result<Registration> {
    let mut hooks = json!({"before":[],"after":[]});
    let mut selectors = json!({});
    let mut events = BTreeMap::new();
    for name in [
        "compact.before",
        "session.start",
        "input.submit",
        "tool.before",
        "tool.after",
        "security.violation",
        "turn.stop",
        "session.end",
    ] {
        let selected = adapter::native_steps(
            &input.document,
            steps,
            name,
            matches!(name, "tool.before" | "tool.after")
                && adapter::observation_enabled(&input.document, &input.target),
        );
        if selected.is_empty() {
            continue;
        }
        let budget = budget(&input.document, name)?;
        let group = match name {
            "tool.before" => "before",
            "tool.after" => "after",
            "security.violation" => "final",
            _ => name,
        };
        hooks[group] = selected
            .iter()
            .map(|step| {
                json!({
                    "step": step.step_id, "onError": step.on_error,
                    "budgetMs": budget, "replaceResult": step.replaces_result,
                })
            })
            .collect();
        // Only a fixed Gateway knows the complete policy for this event.
        // Include shadow steps even when they share another step's callback.
        // Replacement and observation can use different names for the same call.
        if !input.options.reloadable
            && matches!(group, "before" | "after")
            && !selected.iter().any(|step| step.replaces_result)
        {
            let routes: Vec<_> = steps
                .iter()
                .filter(|step| step.event == name)
                .map(|step| {
                    json!({
                        "event_tools": step.event_tools, "step_tools": step.step_tools,
                        "onError": step.on_error,
                    })
                })
                .collect();
            if !routes.is_empty() {
                selectors[group] = Value::Array(routes);
            }
        }
        events.insert(
            name.into(),
            HookEvent {
                budget_ms: budget,
                replacement_step: selected
                    .iter()
                    .rfind(|step| step.replaces_result)
                    .map(|step| step.step_id.clone()),
                steps: selected
                    .into_iter()
                    .map(|step| (step.step_id.clone(), step.on_error.clone()))
                    .collect(),
            },
        );
    }
    Ok(Registration {
        hooks,
        selectors,
        events,
    })
}
