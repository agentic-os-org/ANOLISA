//! Resolve tool owners once, before the SDK registers any live callbacks.

use crate::{rejected, Capabilities, Result};
use aw_contracts::source::{HookEffect, SourceCapability, SourceKind};
use aw_core::resolver::{resolve, source_from_adapter};
use aw_core::routes::{PreparedRoutes, OBSERVED_TOOL_EVENTS, OBSERVE_STEP};
use serde_json::Value;
use std::collections::BTreeMap;

pub(super) fn select(
    config: &aw_config::Configuration,
    target: &str,
    caps: &Capabilities,
    documents: Vec<Value>,
    routes: &PreparedRoutes,
) -> Result<BTreeMap<String, String>> {
    let invalid = || rejected("sdk_tool_sources_invalid");
    if documents.len() != 2 || caps.post_permission {
        return Err(invalid());
    }
    let ceiling = source_from_adapter(&caps.clone().into()).map_err(|_| invalid())?;
    let sources = documents
        .into_iter()
        .map(|document| {
            let source = SourceCapability::from_value(document).map_err(|_| invalid())?;
            let sdk = aw_adapter::deployment::sdk_capabilities(&source).map_err(|_| invalid())?;
            if source.contract() != sdk.version
                || source.entrypoint() != sdk.entrypoint
                || caps.version != sdk.version
                || caps.entrypoint != sdk.entrypoint
                || source.hooks().iter().any(|(event, hook)| {
                    !matches!(event.as_str(), "tool.before" | "tool.after")
                        || hook.post_permission
                        || ceiling.hook(event).is_none_or(|allowed| {
                            hook.effects
                                .iter()
                                .any(|effect| !allowed.supports_effect(*effect))
                                || hook
                                    .failure_actions
                                    .iter()
                                    .any(|action| !allowed.supports_failure_action(*action))
                        })
                })
            {
                return Err(invalid());
            }
            Ok(source)
        })
        .collect::<Result<Vec<_>>>()?;
    if !sources.iter().any(|s| s.kind() == SourceKind::Native)
        || !sources
            .iter()
            .any(|s| matches!(s.kind(), SourceKind::Python | SourceKind::Js))
    {
        return Err(invalid());
    }
    let mut requirements = aw_config::requirements::project(config, target)?;
    requirements.retain(|r| OBSERVED_TOOL_EVENTS.contains(&r.event) && !r.steps.is_empty());
    let missing = || rejected("sdk_tool_source_incomplete");
    let plan = resolve(target, &caps.adapter, &requirements, &sources).map_err(|_| missing())?;
    // The SDK routes already passed admission. Never drop one of their steps
    // because two partial callbacks could cover it only by combining effects.
    let mut owners = BTreeMap::new();
    for request in requirements {
        let point = plan.hook(request.event).ok_or_else(missing)?;
        if point.steps.len() != request.steps.len() {
            return Err(missing());
        }
        let owner = point.dispatch_owner().ok_or_else(missing)?;
        owners.insert(request.event.to_owned(), owner.source_id.clone());
    }
    // The route compiler can add an observer for an omitted or disabled phase.
    // Only assign these when the SDK will actually receive a callback.
    for hook in routes.hooks() {
        let event = hook.event();
        if hook.step() == OBSERVE_STEP && OBSERVED_TOOL_EVENTS.contains(&event) {
            let owner = sources
                .iter()
                .filter(|s| {
                    s.hook(event)
                        .is_some_and(|h| h.supports_effect(HookEffect::Observe))
                })
                .min_by_key(|s| s.kind())
                .ok_or_else(missing)?;
            owners.insert(event.to_owned(), owner.source_id().to_owned());
        }
    }
    Ok(owners)
}
