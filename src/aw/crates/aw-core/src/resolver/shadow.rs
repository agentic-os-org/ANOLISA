//! Offline comparison with executable preflight. Shadow steps cannot enter live routes.
use super::*;
use crate::admission::{AdmittedStep, PlannedTools, StepExecution};
use aw_config::{
    requirements::{step_enabled, StepRequirement},
    Configuration,
};
use aw_provider::{EventGate, MutationSlot};
use configuration::{gap_reason_to_preflight, provider_protocol};
use serde_json::Value;
use AdmissionError::Rejected as Reject;

/// Evaluates [`resolve`] as a standalone Shadow Plan for static preflight admission.
///
/// # Errors
/// Returns [`AdmissionError::Rejected`] with the exact static preflight rejection
/// reason whenever the target, capability surface, coverage or step configuration
/// is inadmissible.
pub fn resolve_shadow_preflight(
    config: &Configuration,
    target: &str,
    caps: &AdapterCapabilities,
) -> Result<(ResolvedHookPlan, Vec<AdmittedStep<PlannedTools>>), AdmissionError> {
    let spec = &config.as_value()["spec"];
    let agent = spec["agents"]
        .get(target)
        .ok_or(Reject("unknown configured Agent target"))?;
    if agent["adapter"] != caps.adapter {
        return Err(Reject(ERR_TARGET_MISMATCH));
    }
    if caps.version.trim().is_empty() || caps.entrypoint.trim().is_empty() {
        return Err(Reject(ERR_VER_EP));
    }
    for (event, effects) in &caps.events {
        if !EventGate::for_event(event).is_some_and(|g| effects.iter().all(|e| g.allows_effect(e)))
        {
            return Err(Reject(ERR_SURF));
        }
    }
    for (event, actions) in &caps.failure_actions {
        let ok_act = caps.events.contains_key(event)
            && EventGate::for_event(event).is_some_and(|g| {
                g.mutation_slot() == Some(MutationSlot::PostToolResult)
                    && actions.iter().all(|a| g.allows_extra_failure_action(a))
            });
        if !ok_act {
            return Err(Reject(ERR_ACT_SURF));
        }
    }
    if spec["execution"]["guarantee"] != "native_hook" {
        return Err(Reject("only native_hook execution can be admitted"));
    }
    let events = spec["events"]
        .as_object()
        .ok_or(Reject("configuration events must be an object"))?;
    for (name, ev) in events {
        if ev["enabled"] == true
            && EventGate::for_event(name).is_some_and(|g| !g.has_tool_payload())
        {
            let no_step_tools = ev["steps"].as_array().is_some_and(|steps| {
                steps
                    .iter()
                    .all(|s| !step_enabled(s) || s["match"].get("tools").is_none())
            });
            if ev["match"].get("tools").is_some() || !no_step_tools {
                return Err(Reject("non-tool event does not support tool selectors"));
            }
        }
    }

    let profiles = crate::instrumentation::Profiles::load(config, target)?;
    let source = match crate::instrumentation::admitted_source(&profiles, caps)? {
        Some(source) => source,
        None => source_from_adapter(caps).map_err(|_| Reject(ERR_SURF))?,
    };
    let requirements = aw_config::requirements::project(config, target)?;
    let mut checked = Vec::with_capacity(requirements.len());
    for req in &requirements {
        let (gate, handoff) = crate::admission::validate_requirement(spec, req)?;
        if source.hook(req.event).is_none() {
            if req.best_effort_only() {
                continue;
            }
            return Err(Reject(ERR_EVT));
        }
        checked.push((req, gate, handoff));
    }

    let single_source = std::slice::from_ref(&source);
    let resolved = validate_candidates(&caps.adapter, single_source, None).and_then(|()| {
        resolve_candidates(
            target,
            &caps.adapter,
            &requirements,
            single_source,
            profiles.application_tools(),
        )
    });
    if let Err(ResolveError::Requirement(reason)) = resolved {
        return Err(Reject(reason));
    }

    let mut steps = Vec::new();
    for (req, gate, handoff) in checked {
        let handoff = crate::admission::admitted_handoff(handoff, req.event, caps)?;
        for s in &req.steps {
            if source.kind() != SourceKind::Native && s.configuration().get("native").is_some() {
                return Err(Reject("native hook step is required"));
            }
            if s.configuration()["assurance"] == "best_effort"
                && resolved.as_ref().is_ok_and(|plan| {
                    plan.hooks().get(req.event).is_none_or(|point| {
                        !point
                            .steps
                            .iter()
                            .any(|candidate| candidate.step_id == s.step_id)
                    })
                })
            {
                continue;
            }
            let mut step = compile_shadow_step(spec, req, s, &source, gate)?;
            step.post_permission = handoff == Some(s.step_id);
            steps.push(step);
        }
    }

    let plan = match resolved {
        Ok(plan) => plan,
        Err(ResolveError::UnsatisfiedRequired { reason, .. }) => {
            return Err(Reject(gap_reason_to_preflight(reason)))
        }
        Err(_) => return Err(Reject("policy admission rejected by Hook resolver")),
    };
    if let Some(gap) = plan.coverage().gaps.iter().find(|gap| {
        !requirements
            .iter()
            .any(|req| req.event == gap.event && req.best_effort_only())
    }) {
        return Err(Reject(gap_reason_to_preflight(gap.reason)));
    }
    for hook in &plan.coverage().satisfied {
        for name in &hook.unavailable_application_tools {
            let point = plan.hook_for_tool(&hook.event, name);
            for step in steps.iter_mut().filter(|step| step.event == hook.event) {
                if !point.as_ref().is_some_and(|point| {
                    point
                        .steps
                        .iter()
                        .any(|active| active.step_id == step.step_id)
                }) {
                    step.step_tools
                        .exclude
                        .push(format!("native:{}:{name}", caps.adapter));
                }
            }
        }
    }
    Ok((plan, steps))
}

fn compile_shadow_step(
    spec: &Value,
    req: &HookRequirement<'_>,
    step_req: &StepRequirement<'_>,
    source: &SourceCapability,
    gate: EventGate,
) -> Result<AdmittedStep<PlannedTools>, AdmissionError> {
    let event = req.event;
    let cap = source.hook(event).ok_or(Reject(ERR_EVT))?;
    let provider = spec["providers"]
        .get(step_req.provider)
        .ok_or(Reject("unknown configured Provider"))?;
    let protocol = provider_protocol(provider);
    let ok_proto = matches!(
        protocol,
        aw_config::PROVIDER_PROTOCOL | "native-hook/v1alpha1" | aw_config::HOOK_PROTOCOL
    );
    if !ok_proto
        || provider["transport"]["type"] != "stdio"
        || provider["transport"]["location"] != "agent"
    {
        return Err(Reject("Provider transport or protocol is not supported"));
    }
    let is_native = step_req.configuration().get("native").is_some();
    let execution = if protocol == "native-hook/v1alpha1" {
        if !is_native {
            return Err(Reject("native hook step is required"));
        }
        if !gate.allows_native_hook() {
            return Err(Reject("native hook step is not supported for this event"));
        }
        StepExecution::Native
    } else {
        if is_native {
            return Err(Reject("step effects must be an array"));
        }
        let effects: Vec<String> = step_req.effects.iter().map(|r| (*r).to_owned()).collect();
        let valid_fx = |r: &String| {
            gate.allows_effect(r)
                && HookEffect::parse_name(r).is_some_and(|e| cap.supports_effect(e))
        };
        if !effects.iter().all(valid_fx) {
            return Err(Reject(ERR_EFF));
        }
        if protocol == aw_config::HOOK_PROTOCOL {
            let reason_code = step_req.configuration()["reason_code"]
                .as_str()
                .map(str::to_owned);
            StepExecution::Hook {
                effects,
                reason_code,
            }
        } else {
            let op = step_req.configuration()["operation"].as_str();
            let operation = op
                .ok_or(Reject("configuration field must be a string"))?
                .to_owned();
            StepExecution::Provider { operation, effects }
        }
    };
    let ok_act = gate.allows_failure_action(step_req.on_error)
        && FailureAction::parse_name(step_req.on_error)
            .is_some_and(|a| cap.supports_failure_action(a));
    if !ok_act {
        return Err(Reject(ERR_ACT));
    }
    Ok(AdmittedStep {
        assurance: step_req.configuration()["assurance"]
            .as_str()
            .map(str::to_owned),
        post_permission: false,
        event: event.to_owned(),
        step_id: step_req.step_id.to_owned(),
        provider: step_req.provider.to_owned(),
        execution,
        on_error: step_req.on_error.to_owned(),
        event_tools: req.event_tools.clone(),
        step_tools: PlannedTools {
            include: step_req.step_tools.clone(),
            exclude: step_req.exclude_tools.clone(),
        },
    })
}
