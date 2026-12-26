//! Side-effect-free Hook Source resolution over projected requirements and capabilities.
//! Qualifying [`SourceKind::Native`] Sources win first, each Hook point selects at most one
//! [`HookAuthority::Control`] owner, and auxiliary observers never duplicate step dispatch.

mod configuration;
mod shadow;
pub use shadow::resolve_shadow_preflight;
#[cfg(test)]
mod ordering_tests;

pub use configuration::resolve_configuration;
pub(crate) use configuration::to_selected;
use configuration::{valid_identifier, valid_selectors, validate_candidates};

use crate::admission::{AdapterCapabilities, AdmissionError};
use aw_config::requirements::HookRequirement;
use aw_contracts::hook_plan::{input_handoff, ApplicationTools};
pub use aw_contracts::{
    hook_plan::{
        Coverage, CoverageGap, CoverageGapReason, CoverageGapStatus, ResolvedHookPlan,
        ResolvedHookPoint, ResolvedStepPlan, SatisfiedHookCoverage, SelectedSource,
    },
    source::{
        event_supports_effect, event_supports_failure_action, is_hook_event,
        project_capability_cells, CapabilityCell, CapabilityStatus, FailureAction, HookAuthority,
        HookEffect, HookPointCapability, SourceCapability, SourceKind, HOOK_EVENTS,
    },
};

use std::collections::{BTreeMap, BTreeSet};

/// Maximum number of candidate Sources accepted for one target resolution.
pub const MAX_CANDIDATE_SOURCES: usize = 16;

const ERR_EFF: &str = "requested effect is not supported by the implementation and Adapter";
const ERR_ACT: &str = "failure action is not supported by the implementation and Adapter";
const ERR_EVT: &str = "Adapter evidence lacks an enabled event";
const ERR_SURF: &str = "Adapter evidence exceeds the supported event or effect surface";
const ERR_ACT_SURF: &str = "Adapter evidence exceeds the supported failure action surface";
const ERR_VER_EP: &str = "Adapter evidence requires a version and entrypoint";
const ERR_TARGET_MISMATCH: &str = "Adapter evidence does not match the configured target";
const ERR_SRC_ADAPTER: &str = "candidate source adapter does not match target adapter";

/// Pure Hook Source resolution failures without configuration values in diagnostics.
#[derive(Debug, thiserror::Error)]
pub enum ResolveError {
    /// Explicitly configured instrumentation could not be admitted.
    #[error(transparent)]
    Profile(AdmissionError),
    /// Desired configuration or target requirement projection failed.
    #[error(transparent)]
    Configuration(#[from] aw_config::Error),
    /// A Source capability or resolved Hook plan violated a contract schema or invariant.
    #[error(transparent)]
    Contract(#[from] aw_contracts::Error),
    /// Target or adapter identifier is invalid or mismatched.
    #[error("invalid resolution target or adapter: {0}")]
    Target(&'static str),
    /// Candidate Source set contains duplicate identities, capacity overflow or foreign adapters.
    #[error("invalid candidate source set: {0}")]
    SourceSet(&'static str),
    /// Desired Hook requirement slice violates structural step or event rules.
    #[error("invalid Hook requirement: {0}")]
    Requirement(&'static str),
    /// A required Hook event, effect, failure action or native step has no qualifying Source.
    #[error("unsatisfied required Hook {event}: {reason:?}")]
    UnsatisfiedRequired {
        /// Canonical semantic Hook event name that could not be satisfied.
        event: String,
        /// Machine-readable reason for the resolution failure.
        reason: CoverageGapReason,
        /// Specific requested step effects missing from candidate Sources.
        missing_effects: Vec<HookEffect>,
        /// Specific requested step failure actions missing from candidate Sources.
        missing_failure_actions: Vec<FailureAction>,
    },
}

use ResolveError::{Requirement as BadReq, SourceSet as BadSrc, Target as BadTarget};

type GapDiagnosis = (CoverageGapReason, Vec<HookEffect>, Vec<FailureAction>);

fn unsatisfied(
    ev: &str,
    (reason, missing_effects, missing_failure_actions): GapDiagnosis,
) -> ResolveError {
    let event = ev.to_owned();
    ResolveError::UnsatisfiedRequired {
        event,
        reason,
        missing_effects,
        missing_failure_actions,
    }
}

fn build_gap(
    ev: &str,
    status: CoverageGapStatus,
    d: GapDiagnosis,
    fallback_sources: Vec<String>,
) -> CoverageGap {
    let (event, required, (reason, missing_effects, missing_failure_actions)) =
        (ev.to_owned(), false, d);
    CoverageGap {
        event,
        required,
        status,
        reason,
        missing_effects,
        missing_failure_actions,
        fallback_sources,
    }
}

/// Resolves target [`HookRequirement`] entries against candidate [`SourceCapability`] declarations.
///
/// # Errors
/// Rejects invalid target/adapter names, candidate sets exceeding [`MAX_CANDIDATE_SOURCES`],
/// duplicate/foreign candidate Sources, invalid step ordering, and unsatisfied `required: true` hooks.
pub fn resolve(
    target: &str,
    adapter: &str,
    requirements: &[HookRequirement<'_>],
    sources: &[SourceCapability],
) -> Result<ResolvedHookPlan, ResolveError> {
    validate_candidates(adapter, sources, None)?;
    resolve_candidates(
        target,
        adapter,
        requirements,
        sources,
        &ApplicationTools::new(),
    )
}

fn resolve_candidates(
    target: &str,
    adapter: &str,
    requirements: &[HookRequirement<'_>],
    sources: &[SourceCapability],
    application_tools: &ApplicationTools,
) -> Result<ResolvedHookPlan, ResolveError> {
    if !valid_identifier(target) {
        return Err(BadTarget("invalid target identifier"));
    }
    if !valid_identifier(adapter) {
        return Err(BadTarget("invalid adapter identifier"));
    }
    let mut seen_events = BTreeSet::new();
    let mut ordered: Vec<&HookRequirement<'_>> = Vec::with_capacity(requirements.len());
    for req in requirements {
        if !is_hook_event(req.event) {
            return Err(BadReq("unknown semantic Hook event"));
        }
        if !seen_events.insert(req.event) {
            return Err(BadReq("duplicate semantic Hook event in requirements"));
        }
        ordered.push(req);
    }
    ordered.sort_by_key(|req| req.event);

    let mut hooks = BTreeMap::new();
    let mut satisfied = Vec::new();
    let mut gaps = Vec::new();

    for req in ordered {
        let event = req.event;
        if req.configuration().get("guard").is_some() {
            return Err(BadReq("event guards are not supported"));
        }
        if req.budget_ms < 1 || req.budget_ms > u64::from(u32::MAX) {
            return Err(BadReq("event budget is out of range"));
        }
        if !valid_selectors(&req.event_tools) {
            return Err(BadReq("invalid event tool selectors"));
        }

        let mut steps = parse_steps(req)?;
        let handoff = check_step_ordering(event, &steps, sources)?;
        configuration::select_optional(req, &mut steps, handoff, sources);
        let unavailable_application_tools =
            configuration::select_application_phases(adapter, req, &mut steps, application_tools)?;

        let needs_native = steps.iter().any(|s| s.native);
        let mut req_fx = BTreeSet::new();
        let mut need_fx = BTreeSet::from([HookEffect::Observe]);
        let mut need_act = BTreeSet::new();
        for s in &steps {
            req_fx.extend(s.effects.iter().copied());
            need_fx.extend(s.effects.iter().copied());
            if s.on_error == FailureAction::Block {
                need_fx.insert(HookEffect::Block);
            }
            need_act.insert(s.on_error);
        }
        let needs_ctrl = needs_native
            || need_fx.iter().any(|e| e.is_control())
            || need_act.iter().any(|a| a.is_control());

        let mut cands: Vec<_> = sources
            .iter()
            .filter_map(|s| s.hook(event).map(|c| (s, c)))
            .collect();
        cands.sort_by_key(|(s, c)| (s.kind(), c.mode, s.source_id()));

        // An optional out-of-band observer cannot take over configured policy
        // steps when the executable Source is absent.
        let observation_only = !steps.is_empty()
            && cands
                .iter()
                .all(|(source, _)| source.kind() == SourceKind::Sight);
        if cands.is_empty() || observation_only {
            let fx: Vec<_> = need_fx.into_iter().collect();
            let act: Vec<_> = need_act.into_iter().filter(|a| a.is_control()).collect();
            let diag = (CoverageGapReason::UnsupportedEvent, fx, act);
            if req.required {
                return Err(unsatisfied(event, diag));
            }
            gaps.push(build_gap(
                event,
                CoverageGapStatus::Uncovered,
                diag,
                Vec::new(),
            ));
            continue;
        }

        let primary = cands.iter().copied().find(|(s, c)| {
            (steps.is_empty() || s.kind() != SourceKind::Sight)
                && (!handoff || c.post_permission)
                && (!needs_native || s.kind() == SourceKind::Native)
                && (!needs_ctrl || c.mode == HookAuthority::Control)
                && need_fx.iter().all(|e| c.supports_effect(*e))
                && need_act.iter().all(|a| c.supports_failure_action(*a))
        });

        let Some((primary_src, primary_cap)) = primary else {
            let diag = diagnose_gap(&cands, needs_native, handoff, &req_fx, &need_act);
            if req.required {
                return Err(unsatisfied(event, diag));
            }
            let fallbacks = cands
                .iter()
                .map(|(s, _)| s.source_id().to_owned())
                .collect();
            gaps.push(build_gap(
                event,
                CoverageGapStatus::Degraded,
                diag,
                fallbacks,
            ));
            continue;
        };

        let primary_sel = to_selected(primary_src, primary_cap, true);
        let mut aux: Vec<_> = cands
            .iter()
            .filter(|(s, _)| s.source_id() != primary_src.source_id())
            .map(|(s, c)| to_selected(s, c, false))
            .collect();
        let (control_owner, observation_sources) = if primary_cap.mode == HookAuthority::Control {
            (Some(primary_sel), aux)
        } else {
            aux.insert(0, primary_sel);
            (None, aux)
        };
        for step in &mut steps {
            step.dispatch_owner = primary_src.source_id().to_owned();
        }
        satisfied.push(SatisfiedHookCoverage {
            unavailable_application_tools,
            unavailable_optional_steps: req
                .steps
                .iter()
                .filter(|step| !steps.iter().any(|active| active.step_id == step.step_id))
                .map(|step| step.step_id.to_owned())
                .collect(),
            event: event.to_owned(),
            required: req.required,
            control_owner: control_owner.as_ref().map(|o| o.source_id.clone()),
            observation_sources: observation_sources
                .iter()
                .map(|o| o.source_id.clone())
                .collect(),
            effects: need_fx.into_iter().collect(),
            failure_actions: need_act.into_iter().collect(),
        });
        let (event, required, budget_ms) = (event.to_owned(), req.required, req.budget_ms);
        let event_tools = req.event_tools.clone();
        let point = ResolvedHookPoint {
            event,
            required,
            budget_ms,
            event_tools,
            control_owner,
            observation_sources,
            steps,
        };
        hooks.insert(req.event.to_owned(), point);
    }

    let coverage = Coverage { satisfied, gaps };
    let plan = ResolvedHookPlan::new(target, adapter, hooks, coverage)?;
    if application_tools.is_empty() {
        return Ok(plan);
    }
    Ok(plan.with_application_tools(application_tools.clone())?)
}

/// Converts trusted [`AdapterCapabilities`] into a canonical [`SourceKind::Native`] capability.
///
/// # Errors
/// Rejects empty adapter/version/entrypoint fields or events/effects outside the 16-Hook contract.
pub fn source_from_adapter(caps: &AdapterCapabilities) -> Result<SourceCapability, ResolveError> {
    if caps.version.trim().is_empty() || caps.entrypoint.trim().is_empty() {
        return Err(BadSrc(ERR_VER_EP));
    }
    if !caps.valid_handoff() {
        return Err(BadSrc(ERR_SURF));
    }
    if caps
        .failure_actions
        .keys()
        .any(|e| !caps.events.contains_key(e))
    {
        return Err(BadSrc(
            "Adapter failure action references an undeclared event",
        ));
    }
    let mut hooks = BTreeMap::new();
    for (event, raw_effects) in &caps.events {
        let mut effects = Vec::with_capacity(raw_effects.len());
        for raw in raw_effects {
            effects.push(
                HookEffect::parse_name(raw)
                    .ok_or(BadSrc("Adapter evidence contains an unknown effect"))?,
            );
        }
        let mut failure_actions = Vec::new();
        for raw in caps.failure_actions.get(event).into_iter().flatten() {
            failure_actions.push(FailureAction::parse_name(raw).ok_or(BadSrc(
                "Adapter evidence contains an unknown failure action",
            ))?);
        }
        let mode = HookAuthority::Control;
        hooks.insert(
            event.clone(),
            HookPointCapability {
                post_permission: event == "tool.before" && caps.post_permission,
                mode,
                effects,
                failure_actions,
            },
        );
    }
    let (id, kind, v, ep) = (
        &caps.adapter,
        SourceKind::Native,
        &caps.version,
        &caps.entrypoint,
    );
    Ok(SourceCapability::new(id, kind, id, v, ep, hooks)?)
}

fn parse_steps(req: &HookRequirement<'_>) -> Result<Vec<ResolvedStepPlan>, ResolveError> {
    let mut seen_steps = BTreeSet::new();
    let mut steps = Vec::with_capacity(req.steps.len());
    for step in &req.steps {
        if !valid_identifier(step.step_id) || !valid_identifier(step.provider) {
            return Err(BadReq("invalid step or provider name"));
        }
        if !seen_steps.insert(step.step_id) {
            return Err(BadReq("duplicate step identifier in Hook requirement"));
        }
        if !valid_selectors(&step.step_tools) {
            return Err(BadReq("invalid step tool selectors"));
        }
        let native = step.configuration().get("native").is_some();
        let on_error = FailureAction::parse_name(step.on_error)
            .filter(|a| event_supports_failure_action(req.event, *a))
            .ok_or(BadReq(ERR_ACT))?;
        let mut effects = Vec::with_capacity(step.effects.len());
        if native && !step.effects.is_empty() {
            return Err(BadReq("native Hook step cannot declare Provider effects"));
        } else if !native {
            if step.effects.is_empty() {
                return Err(BadReq("step effects must be a non-empty array"));
            }
            let mut seen_effects = BTreeSet::new();
            for raw in &step.effects {
                let effect = HookEffect::parse_name(raw)
                    .filter(|e| event_supports_effect(req.event, *e))
                    .ok_or(BadReq(ERR_EFF))?;
                if !seen_effects.insert(effect) {
                    return Err(BadReq("duplicate step effect"));
                }
                effects.push(effect);
            }
        }
        let (step_id, provider) = (step.step_id.to_owned(), step.provider.to_owned());
        let (step_tools, dispatch_owner) = (step.step_tools.clone(), String::new());
        steps.push(ResolvedStepPlan {
            step_id,
            provider,
            effects,
            on_error,
            step_tools,
            exclude_tools: step.exclude_tools.clone(),
            native,
            shadow: step.configuration()["mode"] == "shadow",
            dispatch_owner,
        });
    }
    Ok(steps)
}

fn check_step_ordering(
    event: &str,
    steps: &[ResolvedStepPlan],
    sources: &[SourceCapability],
) -> Result<bool, ResolveError> {
    let enforcing = steps.iter().filter(|step| !step.shadow);
    aw_contracts::hook_plan::result_order(
        event == "tool.after",
        enforcing
            .clone()
            .map(|step| step.effects.contains(&HookEffect::ReplaceResult)),
    )
    .map_err(BadReq)?;
    let any_replace_input = sources.iter().any(|s| {
        s.hook(event)
            .is_some_and(|c| c.supports_effect(HookEffect::ReplaceInput))
    });
    if !any_replace_input {
        return Ok(false);
    }
    Ok(input_handoff(enforcing.map(|step| {
        (
            step.step_id.as_str(),
            step.effects.iter().map(|effect| effect.as_str()),
            step.on_error == FailureAction::Block,
        )
    }))
    .map_err(BadReq)?
    .is_some())
}

fn diagnose_gap(
    candidates: &[(&SourceCapability, &HookPointCapability)],
    needs_native: bool,
    handoff: bool,
    requested_effects: &BTreeSet<HookEffect>,
    needed_actions: &BTreeSet<FailureAction>,
) -> GapDiagnosis {
    let mut ranked = candidates.to_vec();
    ranked.sort_by_key(|(s, c)| (c.mode, s.kind(), s.source_id()));
    let ctrl = HookAuthority::Control;
    let ok_fx = |c: &HookPointCapability, e: HookEffect| {
        c.supports_effect(e)
            && (!e.is_control() || c.mode == ctrl)
            && (e != HookEffect::ReplaceInput || !handoff || c.post_permission)
    };
    let effects_ok: Vec<_> = ranked
        .iter()
        .copied()
        .filter(|(_, c)| requested_effects.iter().all(|e| ok_fx(c, *e)))
        .collect();
    if effects_ok.is_empty() {
        let (_, best) = ranked[0];
        let missing = requested_effects
            .iter()
            .copied()
            .filter(|e| !ok_fx(best, *e))
            .collect();
        return (CoverageGapReason::UnsupportedEffect, missing, Vec::new());
    }
    if needs_native
        && !effects_ok
            .iter()
            .any(|(s, c)| s.kind() == SourceKind::Native && c.mode == ctrl)
    {
        let r = CoverageGapReason::UnsupportedNativeStep;
        return (r, Vec::new(), Vec::new());
    }
    let (_, best) = effects_ok[0];
    let missing = needed_actions
        .iter()
        .copied()
        .filter(|a| !best.supports_failure_action(*a))
        .collect();
    let r = CoverageGapReason::UnsupportedFailureAction;
    (r, Vec::new(), missing)
}
