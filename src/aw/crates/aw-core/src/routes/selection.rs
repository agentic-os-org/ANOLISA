//! Native callbacks and observation selectors for one admitted event.

use super::{RouteError, SkillCheck};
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

/// Native delivery covers all writers, including when the final one skips a tool.
/// Provider selection still uses each original admitted step.
pub fn result_tools(steps: &[&AdmittedStep]) -> Vec<String> {
    let mut tools = Vec::new();
    for step in steps.iter().filter(|step| step.execution.replaces_result()) {
        for tool in &step.step_tools {
            if !tools.contains(tool) {
                tools.push(tool.clone());
            }
        }
    }
    tools
}

/// Union of shadow tool selectors attached to an event's first admitted callback.
pub fn shadow_tools(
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

pub(super) fn eval_skill_check(
    step: &AdmittedStep,
    rule: SkillCheck<'_>,
) -> Result<bool, RouteError> {
    let checks_skill_op = matches!(
        &step.execution,
        StepExecution::Provider { operation, .. } if operation == "check_skill"
    );
    match rule {
        SkillCheck::None => Ok(false),
        SkillCheck::Tool {
            source_id,
            tool_name,
        } => Ok(matches_skill_tool(step, source_id, tool_name)),
        SkillCheck::InputSubmit => Ok(step.event == "input.submit" && checks_skill_op),
        SkillCheck::Unsupported if checks_skill_op => Err(RouteError::UnsupportedSkillCheck),
        SkillCheck::Unsupported => Ok(false),
    }
}

/// Compiles step groups and budget metadata for one dynamic native reload event.
///
/// # Errors
/// Rejects invalid/out-of-range budgets, parallel result replacement, and unsupported Skill checks.
pub fn schedule_event(
    document: &Value,
    steps: &[AdmittedStep],
    event: &str,
    max_budget_ms: u64,
    order: super::GroupOrder,
    skill_check: SkillCheck<'_>,
) -> Result<super::EventSchedule, RouteError> {
    use super::{event_budget_ms, GroupOrder, ScheduledStep};
    let selected = callback_steps(document, steps, event);
    let replacement = selected.iter().any(|s| s.execution.replaces_result());
    let budget_ms = event_budget_ms(document, event, max_budget_ms)?;
    if replacement && order == GroupOrder::Parallel {
        return Err(RouteError::UnorderedReplacement);
    }
    let mut ordered: Vec<ScheduledStep> = selected
        .iter()
        .map(|s| ScheduledStep {
            id: s.step_id.clone(),
            on_error: s.on_error.clone(),
        })
        .collect();
    if order == GroupOrder::ReverseUnlessReplacement && !replacement {
        ordered.reverse();
    }
    let groups = match order {
        GroupOrder::Sequential | GroupOrder::ReverseUnlessReplacement => {
            ordered.into_iter().map(|step| vec![step]).collect()
        }
        GroupOrder::Parallel if ordered.is_empty() => Vec::new(),
        GroupOrder::Parallel => vec![ordered],
    };
    let mut resolved_skill = None;
    for step in &selected {
        if eval_skill_check(step, skill_check)? && resolved_skill.as_deref() != Some("block") {
            resolved_skill = Some(step.on_error.clone());
        }
    }
    Ok(super::EventSchedule {
        budget_ms,
        groups,
        replacement,
        skill_check: resolved_skill,
    })
}
