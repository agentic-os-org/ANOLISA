//! Pure capability admission rules for structured Providers and native hook steps.

use super::{AdapterCapabilities, AdmissionError, AdmittedStep, ProviderEvidence, StepExecution};
use aw_config::requirements::{configured_step, step_enabled, HookRequirement, StepRequirement};
use aw_contracts::hook_plan::{input_handoff, HANDOFF_UNSUPPORTED};
use aw_provider::{EventGate, MutationSlot};
use serde_json::Value;
use std::collections::BTreeMap;

/// Admits enabled event steps using explicit Provider and trusted Adapter evidence.
///
/// Native commands, disabled steps and steps that cannot select this Adapter
/// require no Provider discovery. Applicable enabled events must be supported
/// even when `required` is false or their step list is empty.
/// Step order within each event is preserved; the result does not order distinct
/// events or choose serial versus parallel execution.
///
/// # Errors
/// Rejects missing or mismatched evidence, unsupported events or effects, guards,
/// and unsupported failure actions. Success establishes
/// capability admission only, not installed hooks or a complete runtime binding.
pub fn admit(
    config: &aw_config::Configuration,
    target: &str,
    capabilities: &AdapterCapabilities,
    providers: &BTreeMap<String, ProviderEvidence>,
) -> Result<Vec<AdmittedStep>, AdmissionError> {
    let steps = preflight(config, target, capabilities)?;
    admit_requirements(config, steps, &capabilities.adapter, providers)
}

pub(super) fn admit_requirements(
    config: &aw_config::Configuration,
    mut steps: Vec<AdmittedStep>,
    adapter: &str,
    providers: &BTreeMap<String, ProviderEvidence>,
) -> Result<Vec<AdmittedStep>, AdmissionError> {
    // A failed discovery leaves no evidence and can never authorize execution.
    steps.retain(|step| {
        step.assurance.as_deref() != Some("best_effort")
            || !matches!(step.execution, StepExecution::Provider { .. })
            || providers.contains_key(&step.provider)
    });
    for step in &steps {
        check_provider(config.as_value(), step, adapter, providers)?;
    }
    Ok(steps)
}

/// Checks projected Hook replacement rules without loading profiles or probing capabilities.
///
/// # Errors
/// Rejects unknown targets, unsupported events, invalid replacement order and
/// boolean Hooks that request input or result replacement.
pub fn validate_target(
    config: &aw_config::Configuration,
    target: &str,
) -> Result<(), AdmissionError> {
    let spec = &config.as_value()["spec"];
    for requirement in aw_config::requirements::project(config, target)? {
        validate_requirement(spec, &requirement)?;
    }
    Ok(())
}

/// Checks the projected event before either preflight path can discard optional steps.
pub(crate) fn validate_requirement<'a>(
    spec: &Value,
    requirement: &HookRequirement<'a>,
) -> Result<(EventGate, Option<&'a str>), AdmissionError> {
    let order = replacement_order(requirement)?;
    for step in &requirement.steps {
        let (_, protocol) = configured_provider(spec, step.provider)?;
        if protocol == aw_config::HOOK_PROTOCOL {
            require(
                !step
                    .effects
                    .iter()
                    .any(|effect| matches!(*effect, "replace_result" | "replace_input")),
                "boolean Hooks cannot replace input or results",
            )?;
        }
    }
    Ok(order)
}

fn replacement_order<'a>(
    requirement: &HookRequirement<'a>,
) -> Result<(EventGate, Option<&'a str>), AdmissionError> {
    let gate = EventGate::for_event(requirement.event)
        .ok_or(AdmissionError::Rejected("enabled event is not supported"))?;
    let enforcing = requirement
        .steps
        .iter()
        .filter(|step| step.configuration()["mode"] != "shadow");
    aw_contracts::hook_plan::result_order(
        gate.mutation_slot() == Some(MutationSlot::PostToolResult),
        enforcing
            .clone()
            .map(|step| step.effects.contains(&"replace_result")),
    )
    .map_err(AdmissionError::Rejected)?;
    let handoff = input_handoff(
        enforcing.map(|s| (s.step_id, s.effects.iter().copied(), s.on_error == "block")),
    )
    .map_err(AdmissionError::Rejected)?;
    Ok((gate, handoff))
}

fn configured_provider<'a>(
    spec: &'a Value,
    name: &str,
) -> Result<(&'a Value, &'a str), AdmissionError> {
    let provider = spec["providers"]
        .get(name)
        .ok_or(AdmissionError::Rejected("unknown configured Provider"))?;
    let protocol = provider["protocol"]
        .as_str()
        .unwrap_or(aw_config::HOOK_PROTOCOL);
    Ok((provider, protocol))
}

/// Checks enabled steps before the Host discovers or runs any Provider.
///
/// Checks the configured target, implementation and trusted Adapter capabilities,
/// transport, selectors and failure actions. Disabled events and steps are
/// skipped, as are selector intersections proven impossible for this Adapter.
/// Applicable enabled events require support even when optional or empty. Step
/// order within each event is preserved without choosing execution scheduling.
///
/// Returned steps are candidates, not Provider-admitted steps. Hosts must still
/// call [`admit`] with discovered evidence for structured Providers before execution.
///
/// # Errors
/// Rejects unsupported events, effects, transports, guards, selectors or failure
/// actions, and invalid or mismatched Adapter evidence. No Provider is invoked.
pub fn preflight(
    config: &aw_config::Configuration,
    target: &str,
    capabilities: &AdapterCapabilities,
) -> Result<Vec<AdmittedStep>, AdmissionError> {
    let profiles = crate::instrumentation::Profiles::load(config, target)?;
    preflight_profiles(config, target, capabilities, &profiles)
}

pub(super) fn preflight_profiles(
    config: &aw_config::Configuration,
    target: &str,
    capabilities: &AdapterCapabilities,
    profiles: &crate::instrumentation::Profiles,
) -> Result<Vec<AdmittedStep>, AdmissionError> {
    let spec = &config.as_value()["spec"];
    let agent = spec["agents"]
        .get(target)
        .ok_or(AdmissionError::Rejected("unknown configured Agent target"))?;
    require(
        // Configuration is already validated against the catalog-aligned schema.
        agent["adapter"] == capabilities.adapter,
        "Adapter evidence does not match the configured target",
    )?;
    require(
        !capabilities.version.trim().is_empty() && !capabilities.entrypoint.trim().is_empty(),
        "Adapter evidence requires a version and entrypoint",
    )?;
    require(
        capabilities.valid_handoff(),
        "Adapter evidence exceeds the supported event or effect surface",
    )?;
    for (event, effects) in &capabilities.events {
        require(
            EventGate::for_event(event)
                .is_some_and(|gate| effects.iter().all(|effect| gate.allows_effect(effect))),
            "Adapter evidence exceeds the supported event or effect surface",
        )?;
    }
    for (event, actions) in &capabilities.failure_actions {
        require(
            capabilities.events.contains_key(event)
                && EventGate::for_event(event).is_some_and(|gate| {
                    gate.mutation_slot() == Some(MutationSlot::PostToolResult)
                        && actions
                            .iter()
                            .all(|action| gate.allows_extra_failure_action(action))
                }),
            "Adapter evidence exceeds the supported failure action surface",
        )?;
    }
    require(
        spec["execution"]["guarantee"] == "native_hook",
        "only native_hook execution can be admitted",
    )?;
    for (event_name, event) in spec["events"].as_object().ok_or(AdmissionError::Rejected(
        "configuration events must be an object",
    ))? {
        if event["enabled"] != true {
            continue;
        }
        if let Some(gate) = EventGate::for_event(event_name) {
            require(
                gate.has_tool_payload()
                    || (event["match"].get("tools").is_none()
                        && event["steps"].as_array().is_some_and(|steps| {
                            steps.iter().all(|step| {
                                !step_enabled(step) || step["match"].get("tools").is_none()
                            })
                        })),
                "non-tool event does not support tool selectors",
            )?;
        }
    }
    require(
        !profiles.is_hybrid(),
        "hybrid instrumentation requires verified native and application hooks",
    )?;
    let requirements = aw_config::requirements::project(config, target)?;
    require(
        !aw_config::requirements::has_tool_exclusions(&requirements),
        "exclude_tools requires runtime support for per-step tool exclusions",
    )?;
    let source = crate::instrumentation::admitted_source(profiles, capabilities)?;
    // Match Shadow Plan error precedence across events before checking individual steps.
    let mut checked = Vec::new();
    for requirement in requirements {
        let (gate, handoff) = validate_requirement(spec, &requirement)?;
        let Some(effects) = capabilities.events.get(requirement.event) else {
            require(
                requirement.best_effort_only(),
                "Adapter evidence lacks an enabled event",
            )?;
            continue;
        };
        checked.push((requirement, gate, handoff, effects));
    }
    let mut candidates = Vec::new();
    for (requirement, gate, handoff, effects) in checked {
        let event_name = requirement.event;
        require(
            event_name != "permission.request" || effects.iter().any(|e| e == "ask"),
            "native permission prompts require a single-use presenter",
        )?;
        require(
            requirement.configuration().get("guard").is_none(),
            "event guards are not supported",
        )?;
        let handoff = admitted_handoff(handoff, event_name, capabilities)?;
        for step in &requirement.steps {
            if step.configuration()["assurance"] == "best_effort"
                && step
                    .effects
                    .iter()
                    .any(|effect| !effects.iter().any(|e| e == effect))
            {
                continue;
            }
            require(
                source.is_none() || step.configuration().get("native").is_none(),
                "native hook step is required",
            )?;
            let mut admitted = preflight_step(spec, gate, step, effects, capabilities)?;
            admitted.post_permission = handoff == Some(step.step_id);
            candidates.push(admitted);
        }
    }
    Ok(candidates)
}

/// Checks Adapter support for a statically valid post-permission handoff.
pub(crate) fn admitted_handoff<'a>(
    handoff: Option<&'a str>,
    event: &str,
    caps: &AdapterCapabilities,
) -> Result<Option<&'a str>, AdmissionError> {
    // Leave unsupported effects to the step capability check.
    if !caps
        .events
        .get(event)
        .is_some_and(|effects| effects.iter().any(|effect| effect == "replace_input"))
    {
        return Ok(None);
    }
    require(
        handoff.is_none() || caps.post_permission,
        HANDOFF_UNSUPPORTED,
    )?;
    Ok(handoff)
}

fn preflight_step(
    spec: &Value,
    gate: EventGate,
    requirement: &StepRequirement<'_>,
    adapter_effects: &[String],
    capabilities: &AdapterCapabilities,
) -> Result<AdmittedStep, AdmissionError> {
    let event = gate.event();
    let step = requirement.configuration();
    if step["effects"]
        .as_array()
        .is_some_and(|effects| effects.iter().any(|e| e == "ask"))
    {
        require(
            adapter_effects.iter().any(|e| e == "ask"),
            "requested effect is not supported by the implementation and Adapter",
        )?;
    }
    let provider_name = requirement.provider;
    let (provider, protocol) = configured_provider(spec, provider_name)?;
    require(
        matches!(
            protocol,
            aw_config::PROVIDER_PROTOCOL | "native-hook/v1alpha1" | aw_config::HOOK_PROTOCOL
        ) && provider["transport"]["type"] == "stdio"
            && provider["transport"]["location"] == "agent",
        "Provider transport or protocol is not supported",
    )?;
    let execution = if protocol == "native-hook/v1alpha1" {
        require(step.get("native").is_some(), "native hook step is required")?;
        require(
            gate.allows_native_hook(),
            "native hook step is not supported for this event",
        )?;
        StepExecution::Native
    } else {
        let mut effects = Vec::new();
        for &effect in &requirement.effects {
            require(
                gate.allows_effect(effect)
                    && adapter_effects.iter().any(|supported| supported == effect),
                "requested effect is not supported by the implementation and Adapter",
            )?;
            effects.push(effect.to_owned());
        }
        if protocol == aw_config::HOOK_PROTOCOL {
            StepExecution::Hook {
                effects,
                reason_code: step["reason_code"].as_str().map(str::to_owned),
            }
        } else {
            StepExecution::Provider {
                operation: string(&step["operation"])?.to_owned(),
                effects,
            }
        }
    };
    let on_error = requirement.on_error;
    require(
        gate.allows_failure_action(on_error)
            && match on_error {
                "report" => true,
                "block" => adapter_effects.iter().any(|effect| effect == "block"),
                "withhold_result" => {
                    capabilities
                        .failure_actions
                        .get(event)
                        .is_some_and(|actions| {
                            actions.iter().any(|action| action == "withhold_result")
                        })
                }
                _ => false,
            },
        "failure action is not supported by the implementation and Adapter",
    )?;
    Ok(AdmittedStep {
        assurance: step["assurance"].as_str().map(str::to_owned),
        post_permission: false,
        event: event.to_owned(),
        step_id: string(&step["id"])?.to_owned(),
        provider: provider_name.to_owned(),
        execution,
        on_error: on_error.to_owned(),
        event_tools: tool_selectors(&spec["events"][event])?,
        step_tools: requirement.step_tools.clone(),
    })
}

fn check_provider(
    document: &Value,
    step: &AdmittedStep,
    adapter: &str,
    providers: &BTreeMap<String, ProviderEvidence>,
) -> Result<(), AdmissionError> {
    let StepExecution::Provider {
        operation: requested,
        ..
    } = &step.execution
    else {
        return Ok(());
    };
    let evidence = providers
        .get(&step.provider)
        .ok_or(AdmissionError::Rejected(
            "enabled step lacks Provider evidence",
        ))?;
    require(
        evidence.configuration.as_value()
            == &document["spec"]["providers"][&step.provider]["config"],
        "Provider validation evidence does not match its private configuration",
    )?;
    let operation = evidence.description.as_value()["operations"]
        .as_array()
        .ok_or(AdmissionError::Rejected(
            "Provider description lacks operations",
        ))?
        .iter()
        .find(|operation| operation["name"] == *requested)
        .ok_or(AdmissionError::Rejected(
            "Provider does not declare the requested operation",
        ))?;
    require(
        contains(&operation["events"], &step.event),
        "Provider operation does not support the requested event",
    )?;
    if let Some(adapters) = operation["event_adapters"].get(&step.event) {
        require(
            contains(adapters, adapter),
            "Provider operation does not support the target Adapter for this event",
        )?;
    }
    let configured = configured_step(document, &step.event, &step.step_id).ok_or(
        AdmissionError::Rejected("admitted step configuration is missing"),
    )?;
    require(
        operation.get("obligation_kinds").is_none(),
        "executor operations can only run through an obligation route",
    )?;
    require(
        (configured["decision"] == true) == (operation["decision"] == true),
        "Provider operation and step must agree on the decision contract",
    )?;
    for effect in configured["effects"].as_array().into_iter().flatten() {
        let effect = string(effect)?;
        require(
            contains(&operation["effects"], effect),
            "requested effect is not supported by the Provider",
        )?;
    }
    Ok(())
}

fn contains(value: &Value, expected: &str) -> bool {
    value
        .as_array()
        .is_some_and(|values| values.iter().any(|value| value == expected))
}

pub(super) fn string(value: &Value) -> Result<&str, AdmissionError> {
    value.as_str().ok_or(AdmissionError::Rejected(
        "configuration field must be a string",
    ))
}

fn require(condition: bool, reason: &'static str) -> Result<(), AdmissionError> {
    if condition {
        Ok(())
    } else {
        Err(AdmissionError::Rejected(reason))
    }
}

pub(super) fn tool_selectors(value: &Value) -> Result<Vec<String>, AdmissionError> {
    match value["match"].get("tools") {
        None => Ok(vec!["*".into()]),
        Some(tools) => tools
            .as_array()
            .ok_or(AdmissionError::Rejected("tool selectors must be an array"))?
            .iter()
            .map(|tool| string(tool).map(str::to_owned))
            .collect(),
    }
}
