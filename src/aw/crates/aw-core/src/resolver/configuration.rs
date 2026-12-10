//! Validate protocol-specific requirements while the configured Providers are available.

use super::{
    resolve_candidates, BadSrc, ResolveError, ResolvedHookPlan, SourceCapability, SourceKind,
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
    let configured = configured.source();
    validate_candidates(adapter, sources, configured)?;
    let boundary = aw_config::instrumentation::ToolBoundary::for_adapter(adapter)?;
    let candidates: Vec<_> = sources
        .iter()
        .filter(|source| {
            !matches!(source.kind(), SourceKind::Python | SourceKind::Js)
                || !boundary.owns_client(source.source_id())
        })
        .cloned()
        .chain(configured.cloned())
        .collect();
    resolve_candidates(target, adapter, &reqs, &candidates)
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
