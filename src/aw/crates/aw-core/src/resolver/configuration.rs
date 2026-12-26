//! Validate protocol-specific requirements while the configured Providers are available.

use super::{
    resolve_candidates, BadSrc, CoverageGapReason, HookPointCapability, ResolveError,
    ResolvedHookPlan, SelectedSource, SourceCapability, SourceKind, ERR_ACT, ERR_EFF, ERR_EVT,
    ERR_SRC_ADAPTER, MAX_CANDIDATE_SOURCES,
};
use aw_config::{requirements::StepRequirement, Configuration};
use serde_json::Value;
use std::collections::BTreeSet;
use ResolveError::Target as BadTarget;

/// Projects desired requirements from `config` for `target` and resolves them against `sources`.
///
/// # Errors
/// Rejects unknown targets, mismatched adapters, invalid requirements (including boolean Hook
/// replacement effects), or unsatisfied required events.
pub fn resolve_configuration(
    config: &Configuration,
    target: &str,
    sources: &[SourceCapability],
) -> Result<ResolvedHookPlan, ResolveError> {
    let spec = &config.as_value()["spec"];
    let agent = spec["agents"]
        .get(target)
        .ok_or(BadTarget("unknown configured Agent target"))?;
    let adapter = agent["adapter"]
        .as_str()
        .ok_or(BadTarget("configured Agent target lacks adapter"))?;
    let reqs = aw_config::requirements::project(config, target)?;
    for step in reqs.iter().flat_map(|req| &req.steps) {
        let provider = &spec["providers"][step.provider];
        if provider_protocol(provider) == aw_config::HOOK_PROTOCOL {
            validate_boolean_effects(step).map_err(ResolveError::Requirement)?;
        }
    }
    let configured =
        crate::instrumentation::Profiles::load(config, target).map_err(ResolveError::Profile)?;
    validate_candidates(adapter, sources, configured.source())?;
    let boundary = aw_config::instrumentation::ToolBoundary::for_adapter(adapter)?;
    let candidates: Vec<_> = sources
        .iter()
        .filter(|source| {
            !matches!(source.kind(), SourceKind::Python | SourceKind::Js)
                || !boundary.owns_client(source.source_id())
        })
        .cloned()
        .chain(
            configured
                .source()
                .filter(|_| !configured.is_hybrid())
                .cloned(),
        )
        .collect();
    if configured.is_hybrid()
        && candidates
            .iter()
            .any(|candidate| configured.documents().contains_key(candidate.source_id()))
    {
        return Err(BadSrc(
            "application source conflicts with another candidate",
        ));
    }
    resolve_candidates(
        target,
        adapter,
        &reqs,
        &candidates,
        configured.application_tools(),
    )
}

pub(super) fn validate_candidates(
    adapter: &str,
    sources: &[SourceCapability],
    configured: Option<&SourceCapability>,
) -> Result<(), ResolveError> {
    if sources.len() + usize::from(configured.is_some()) > MAX_CANDIDATE_SOURCES {
        return Err(BadSrc("candidate source set exceeds maximum capacity"));
    }
    let mut seen_sources = BTreeSet::new();
    for source in sources.iter().chain(configured) {
        source.validate()?;
        if source.adapter() != adapter {
            return Err(BadSrc(ERR_SRC_ADAPTER));
        }
        if !seen_sources.insert(source.source_id()) {
            return Err(BadSrc("duplicate candidate source identifier"));
        }
    }
    Ok(())
}

pub(super) fn provider_protocol(provider: &Value) -> &str {
    provider["protocol"]
        .as_str()
        .unwrap_or(aw_config::HOOK_PROTOCOL)
}

pub(super) fn validate_boolean_effects(step: &StepRequirement<'_>) -> Result<(), &'static str> {
    if step
        .effects
        .iter()
        .any(|effect| matches!(*effect, "replace_input" | "replace_result"))
    {
        return Err("boolean Hooks cannot replace input or results");
    }
    Ok(())
}

pub(super) fn valid_identifier(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-'))
}

pub(super) fn valid_selectors(selectors: &[String]) -> bool {
    !selectors.is_empty()
        && selectors.len() <= 128
        && selectors
            .iter()
            .all(|s| !s.is_empty() && s.chars().count() <= 256 && !s.chars().any(char::is_control))
}

/// Keep optional steps that can share one dispatch owner with every mandatory step.
pub(super) fn select_optional(
    req: &aw_config::requirements::HookRequirement<'_>,
    steps: &mut Vec<super::ResolvedStepPlan>,
    handoff: bool,
    sources: &[SourceCapability],
) {
    if !req
        .steps
        .iter()
        .any(|s| s.configuration()["assurance"] == "best_effort")
    {
        return;
    }
    let mut best = Vec::new();
    let has_native_step = steps.iter().any(|step| step.native);
    let mut can_keep_empty = false;
    for source in sources {
        let Some(hook) = source.hook(req.event) else {
            continue;
        };
        if source.kind() == SourceKind::Sight || (handoff && !hook.post_permission) {
            continue;
        }
        let mut selected = Vec::new();
        let mut covers_required = true;
        for (i, step) in steps.iter().enumerate() {
            if step.supported_by(source.kind(), hook) {
                selected.push(i);
            } else if req.steps[i].configuration()["assurance"] != "best_effort" {
                covers_required = false;
                break;
            }
        }
        if !covers_required {
            continue;
        }
        // Preserve the native-step diagnostic when no step can run.
        can_keep_empty |= !has_native_step || source.kind() == SourceKind::Native;
        if selected.len() > best.len() || (selected.len() == best.len() && selected < best) {
            best = selected;
        }
    }
    // A required event keeps its owner even when all optional steps drop out.
    // Leave an optional event intact so the solver can report degraded coverage.
    if (!best.is_empty() || (req.required && can_keep_empty)) && best.len() < steps.len() {
        *steps = best.into_iter().map(|i| steps[i].clone()).collect();
    }
}

pub(super) fn gap_reason_to_preflight(reason: CoverageGapReason) -> &'static str {
    match reason {
        CoverageGapReason::UnsupportedEvent => ERR_EVT,
        CoverageGapReason::UnsupportedEffect => ERR_EFF,
        CoverageGapReason::UnsupportedFailureAction => ERR_ACT,
        CoverageGapReason::UnsupportedNativeStep => "native hook step is required",
    }
}

pub(crate) fn to_selected(
    src: &SourceCapability,
    cap: &HookPointCapability,
    dispatches_steps: bool,
) -> SelectedSource {
    SelectedSource {
        post_permission: cap.post_permission,
        source_id: src.source_id().to_owned(),
        kind: src.kind(),
        contract: src.contract().to_owned(),
        entrypoint: src.entrypoint().to_owned(),
        mode: cap.mode,
        effects: cap.effects.clone(),
        failure_actions: cap.failure_actions.clone(),
        dispatches_steps,
    }
}

/// Resolve each step against its matching application owners before dropping
/// unused phases. A missing phase must never fall back to native dispatch.
pub(super) fn select_application_phases(
    adapter: &str,
    req: &aw_config::requirements::HookRequirement<'_>,
    steps: &mut Vec<super::ResolvedStepPlan>,
    tools: &super::ApplicationTools,
) -> Result<Vec<String>, ResolveError> {
    use aw_contracts::hook_plan::native_selector;
    if tools.is_empty() || !matches!(req.event, "tool.before" | "tool.after") {
        return Ok(Vec::new());
    }
    let names: BTreeSet<_> = tools
        .values()
        .flat_map(|owners| owners.keys().map(String::as_str))
        .collect();
    let owner = |name: &str| tools.get(req.event).and_then(|owners| owners.get(name));
    let mut unavailable = BTreeSet::new();
    let mut omitted = BTreeSet::new();
    for step in steps.iter() {
        let missing: BTreeSet<_> = names
            .iter()
            .copied()
            .filter(|name| {
                step.matches_application_tool(&req.event_tools, adapter, name)
                    && !owner(name).is_some_and(|source| source.supports_step(step))
            })
            .collect();
        if missing.is_empty() {
            continue;
        }
        if !req
            .steps
            .iter()
            .any(|s| s.step_id == step.step_id && s.configuration()["assurance"] == "best_effort")
        {
            let reason = if missing.iter().any(|name| owner(name).is_none()) {
                "missing application tool phase for a mandatory step"
            } else {
                "application tool owner cannot support a mandatory step"
            };
            return Err(ResolveError::Requirement(reason));
        }
        let remaining = |selectors: &[String]| {
            selectors
                .iter()
                .filter(|s| {
                    !native_selector(s)
                        .is_some_and(|(owner, name)| owner == adapter && missing.contains(name))
                })
                .cloned()
                .collect::<Vec<_>>()
        };
        let retained = aw_config::requirements::selectors_overlap(
            &remaining(&req.event_tools),
            &remaining(&step.step_tools),
            adapter,
        );
        if !retained {
            omitted.insert(step.step_id.clone());
        }
        // An omitted step is reported by ID. Keep missing phases marked even
        // then, since filtering the opposite phase can erase the only binding.
        unavailable.extend(
            missing
                .into_iter()
                .filter(|name| retained || owner(name).is_none())
                .map(str::to_owned),
        );
    }
    steps.retain(|step| !omitted.contains(&step.step_id));
    Ok(unavailable.into_iter().collect())
}
