//! Exact application cutpoints partition an event without adding a second dispatcher.

use super::{
    require, Error, HookAuthority, ResolvedHookPlan, ResolvedHookPoint, ResolvedStepPlan,
    SelectedSource, SourceKind,
};
use std::collections::BTreeMap;

/// Event → application tool name → sole dispatcher for that tool.
pub type ApplicationTools = BTreeMap<String, BTreeMap<String, SelectedSource>>;

/// Application-only tool names are distinct from framework tools and client selectors.
pub fn is_application_tool(name: &str) -> bool {
    name.strip_prefix("app.").is_some_and(|id| {
        !id.is_empty()
            && name.len() <= 128
            && id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
    })
}

impl SelectedSource {
    /// Whether this owner can dispatch a step and adopt its effects and failure action.
    pub fn supports_step(&self, step: &ResolvedStepPlan) -> bool {
        step.supported_by(self.kind, &self.as_capability())
    }
}

impl ResolvedHookPlan {
    /// Validate native and application dispatch together, including partial coverage.
    ///
    /// # Errors
    /// Rejects conflicting owners or a Source that cannot adopt its applicable steps.
    pub fn new_with_application_tools(
        target: impl Into<String>,
        adapter: impl Into<String>,
        hooks: BTreeMap<String, ResolvedHookPoint>,
        coverage: super::Coverage,
        mut tools: ApplicationTools,
    ) -> Result<Self, Error> {
        let mut plan = Self(super::Fields {
            version: super::VERSION.into(),
            target: target.into(),
            adapter: adapter.into(),
            hooks,
            coverage,
            application_tools: ApplicationTools::new(),
        });
        // Check the full set before discarding phases outside the policy.
        plan.check_application_phases(&tools)?;
        tools.retain(|event, _| plan.hook(event).is_some());
        plan.0.application_tools = tools;
        Self::parse(&plan.to_canonical_bytes()?)
    }

    /// Resolve one tool invocation. An exact binding replaces the native dispatcher.
    /// For an application tool, the constant name supplies both tool identities.
    pub fn hook_for_tool(&self, event: &str, name: &str) -> Option<ResolvedHookPoint> {
        let unavailable = self.unavailable_tool(event, name);
        let mut point = self.hook(event)?.clone();
        if let Some(owner) = self
            .0
            .application_tools
            .get(event)
            .and_then(|tools| tools.get(name))
        {
            point.control_owner = Some(owner.clone());
            point.steps.retain(|step| {
                step.matches_application_tool(&point.event_tools, self.adapter(), name)
                    && (!unavailable || owner.supports_step(step))
            });
            for step in &mut point.steps {
                step.dispatch_owner.clone_from(&owner.source_id);
            }
        } else if unavailable
            || self
                .0
                .application_tools
                .values()
                .any(|tools| tools.contains_key(name))
        {
            return None;
        }
        Some(point)
    }

    fn unavailable_tool(&self, event: &str, name: &str) -> bool {
        self.coverage().satisfied.iter().any(|hook| {
            hook.event == event
                && hook
                    .unavailable_application_tools
                    .iter()
                    .any(|tool| tool == name)
        })
    }

    fn check_application_phases(&self, tools: &ApplicationTools) -> Result<(), Error> {
        for hook in &self.coverage().satisfied {
            for name in &hook.unavailable_application_tools {
                use crate::source::{FailureAction, HookEffect};
                let point = self
                    .hook(&hook.event)
                    .ok_or(Error::Invariant("unknown application phase"))?;
                let owner = tools.get(&hook.event).and_then(|owners| owners.get(name));
                let mut affected = point
                    .steps
                    .iter()
                    .filter(|step| {
                        step.matches_application_tool(&point.event_tools, self.adapter(), name)
                            && !owner.is_some_and(|source| source.supports_step(step))
                    })
                    .peekable();
                let has_affected = affected.peek().is_some();
                require(
                    (!hook.unavailable_optional_steps.is_empty() || has_affected)
                        && affected.all(|step| {
                            step.on_error == FailureAction::Report
                                && !step.effects.iter().any(|effect| {
                                    matches!(
                                        effect,
                                        HookEffect::Block
                                            | HookEffect::Ask
                                            | HookEffect::ReplaceInput
                                    )
                                })
                        }),
                    "unavailable application tool requires optional steps",
                )?;
                require(
                    matches!(hook.event.as_str(), "tool.before" | "tool.after")
                        && is_application_tool(name)
                        && (owner.is_none() || has_affected),
                    "invalid unavailable application tool",
                )?;
            }
        }
        for name in tools.values().flat_map(|owners| owners.keys()) {
            for event in ["tool.before", "tool.after"] {
                let Some(point) = self.hook(event) else {
                    continue;
                };
                if tools
                    .get(event)
                    .is_some_and(|owners| owners.contains_key(name))
                {
                    continue;
                }
                require(
                    self.unavailable_tool(event, name)
                        || !point.steps.iter().any(|step| {
                            step.matches_application_tool(&point.event_tools, self.adapter(), name)
                        }),
                    "missing application tool phase for a mandatory step",
                )?;
            }
        }
        Ok(())
    }

    pub(super) fn validate_application_tools(&self) -> Result<(), Error> {
        self.check_application_phases(&self.0.application_tools)?;
        for (event, tools) in &self.0.application_tools {
            let point = self
                .hook(event)
                .ok_or(Error::Invariant("missing application tool event"))?;
            let native = point.control_owner.as_ref().ok_or(Error::Invariant(
                "application tool requires a native default owner",
            ))?;
            require(
                native.kind == SourceKind::Native
                    && point
                        .observation_sources
                        .iter()
                        .all(|observer| observer.mode == HookAuthority::Observe),
                "ambiguous native control boundary",
            )?;
            for (name, owner) in tools {
                require(
                    is_application_tool(name)
                        && matches!(owner.kind, SourceKind::Python | SourceKind::Js)
                        && owner.source_id != native.source_id,
                    "invalid application tool owner",
                )?;
                self.hook_for_tool(event, name)
                    .ok_or(Error::Invariant("missing application tool event"))?
                    .validate()?;
            }
        }
        Ok(())
    }
}

impl ResolvedStepPlan {
    /// Check the step against one candidate or selected dispatch owner.
    pub fn supported_by(&self, kind: SourceKind, hook: &super::HookPointCapability) -> bool {
        (!self.native || kind == SourceKind::Native)
            && hook.supports_failure_action(self.on_error)
            && self
                .effects
                .iter()
                .all(|effect| hook.supports_effect(*effect))
    }

    /// An application cutpoint supplies its constant name for both tool identities.
    pub fn matches_application_tool(
        &self,
        event_tools: &[String],
        adapter: &str,
        name: &str,
    ) -> bool {
        matches_step_tools(
            event_tools,
            &self.step_tools,
            &self.exclude_tools,
            Some(adapter),
            Some(name),
            Some(name),
        )
    }
}

pub(super) fn validate_exclusions(
    point: &ResolvedHookPoint,
    step: &ResolvedStepPlan,
) -> Result<(), Error> {
    require(
        !step.step_tools.iter().any(|tool| tool.starts_with('!')),
        "step selectors must be positive",
    )?;
    if !step.exclude_tools.is_empty() {
        require(
            !step.native
                && matches!(point.event.as_str(), "tool.before" | "tool.after")
                && point.event_tools == ["*"]
                && step.step_tools == ["*"]
                && step.exclude_tools.iter().all(|s| {
                    matches!(s.as_str(), "bash" | "file_read" | "file_write")
                        || native_selector(s).is_some_and(|(id, name)| {
                            !id.is_empty()
                                && id.bytes().all(|c| {
                                    c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-'
                                })
                                && !name.is_empty()
                                && name.trim() == name
                                && !s.contains('*')
                        })
                }),
            "invalid resolved tool exclusions",
        )?;
    }
    Ok(())
}

/// Evaluates one configured selector against a normalized tool and its native identity.
pub fn matches_tool_selector(
    selector: &str,
    adapter: Option<&str>,
    tool_name: Option<&str>,
    native_name: Option<&str>,
) -> bool {
    if selector == "*" {
        return true;
    }
    if let Some((owner, name)) = native_selector(selector) {
        return adapter == Some(owner)
            && native_name.is_some_and(|native| name == "*" || native == name);
    }
    tool_name == Some(selector)
}

/// Split a native selector into the adapter and the complete native tool name.
pub fn native_selector(selector: &str) -> Option<(&str, &str)> {
    selector
        .strip_prefix("native:")
        .and_then(|value| value.split_once(':'))
}

/// Evaluates whether event-level and step-level selectors admit the given tool identity.
pub fn matches_tool_selectors(
    event_tools: &[String],
    step_tools: &[String],
    adapter: Option<&str>,
    tool_name: Option<&str>,
    native_name: Option<&str>,
) -> bool {
    let matches = |selectors: &[String]| {
        selectors
            .iter()
            .any(|selector| matches_tool_selector(selector, adapter, tool_name, native_name))
    };
    matches(event_tools) && matches(step_tools)
}

/// Apply the event and step selectors, then remove the exact exceptions of this step.
pub fn matches_step_tools(
    event_tools: &[String],
    step_tools: &[String],
    exclude_tools: &[String],
    adapter: Option<&str>,
    tool_name: Option<&str>,
    native_name: Option<&str>,
) -> bool {
    matches_tool_selectors(event_tools, step_tools, adapter, tool_name, native_name)
        && !exclude_tools
            .iter()
            .any(|selector| matches_tool_selector(selector, adapter, tool_name, native_name))
}
