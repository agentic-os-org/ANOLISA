//! Registered native dialects and the runtime capabilities admitted by their launchers.

use super::Adapter;
use aw_config::{AdapterPolicy, ShellTool};
use aw_contracts::source::{project_capability_cells, CapabilityCell, SourceCapability};
use aw_core::{
    admission::AdapterCapabilities as Capabilities,
    resolver::{source_from_adapter, ResolveError},
};
use std::collections::BTreeMap;

/// Placeholder contract version used when projecting static default profiles.
const CATALOG_VERSION: &str = "catalog";
/// Placeholder entrypoint used when projecting static default profiles.
const CATALOG_ENTRYPOINT: &str = "default-profile";

/// Native disposition for an unverified post-tool replacement.
#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum ResultDelivery {
    None,
    Withheld,
    Codex,
    Qoder,
}

/// Point at which a reloadable bridge needs result selectors.
#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum ReloadSelection {
    None,
    Step,
    ToolStart,
}

pub(crate) struct Profile {
    pub result: ResultDelivery,
    pub additional_failure_events: &'static [&'static str],
    pub reload_selection: ReloadSelection,
    pub name: &'static str,
    pub adapter: &'static dyn Adapter,
    pub events: &'static [(&'static str, &'static [&'static str])],
}

pub(crate) fn profile(name: &str) -> Option<&'static Profile> {
    PROFILES.iter().find(|profile| profile.name == name)
}

impl Profile {
    pub(crate) fn owns_result_failure(&self, event: &str) -> bool {
        event == "tool.after" && self.result != ResultDelivery::None
    }

    pub fn capabilities(&self, version: &str, entrypoint: &str) -> Capabilities {
        Capabilities {
            post_permission: self.adapter.post_permission(entrypoint),
            failure_actions: Default::default(),
            adapter: self.name.into(),
            version: version.into(),
            entrypoint: entrypoint.into(),
            events: self
                .events
                .iter()
                .map(|(event, effects)| {
                    (
                        (*event).into(),
                        effects.iter().map(|effect| (*effect).into()).collect(),
                    )
                })
                .collect(),
        }
    }

    pub(crate) fn source_capability(
        &self,
        version: &str,
        entrypoint: &str,
    ) -> Result<SourceCapability, ResolveError> {
        source_from_adapter(&self.capabilities(version, entrypoint))
    }
}

/// Projects every registered default profile onto the 16 semantic Hooks.
///
/// The returned cells reflect only the static default profiles declared in the
/// Adapter catalog, not conditionally prepared deployment profiles or native
/// adoption evidence. Each profile is converted through
/// [`aw_core::resolver::source_from_adapter`] using fixed catalog placeholders
/// (`version = "catalog"`, `entrypoint = "default-profile"`) and projected with
/// [`aw_contracts::source::project_capability_cells`].
///
/// # Errors
/// Returns [`ResolveError`] if a registered profile fails `SourceCapability`
/// conversion or 16-Hook capability-cell projection.
pub fn coverage_cells(
) -> Result<BTreeMap<&'static str, BTreeMap<String, CapabilityCell>>, ResolveError> {
    let mut coverage = BTreeMap::new();
    for profile in PROFILES {
        let source = profile.source_capability(CATALOG_VERSION, CATALOG_ENTRYPOINT)?;
        let cells = project_capability_cells(profile.name, std::slice::from_ref(&source))?;
        coverage.insert(profile.name, cells);
    }
    Ok(coverage)
}

pub(crate) const SDK: Profile = Profile {
    name: "sdk",
    result: ResultDelivery::None,
    additional_failure_events: &[],
    reload_selection: ReloadSelection::None,
    adapter: &super::super::adapters::sdk::Sdk,
    events: aw_contracts::deployment::SDK_EVENTS,
};

// Qoder command Hooks receive parsed arguments and return to native permissions on timeout.
pub(crate) const QODER: Profile = Profile {
    name: "qoder",
    result: ResultDelivery::None,
    additional_failure_events: &[],
    reload_selection: ReloadSelection::None,
    adapter: &super::super::qoder::Qoder { startup: false },
    events: &[
        ("session.start", &["observe"]),
        ("session.end", &["observe"]),
        ("input.submit", &["observe", "block"]),
        ("tool.before", &["observe", "block", "replace_input"]),
        ("tool.after", &["observe", "replace_result"]),
    ],
};

pub(crate) const QODER_SDK: Profile = Profile {
    name: "qoder-sdk",
    result: ResultDelivery::Qoder,
    additional_failure_events: &[],
    reload_selection: ReloadSelection::None,
    adapter: &super::super::adapters::qoder_sdk::QoderSdk,
    events: &[
        ("compact.before", &["observe"]),
        ("session.start", &["observe"]),
        ("session.end", &["observe"]),
        ("input.submit", &["observe", "block"]),
        ("tool.before", &["observe", "block", "replace_input"]),
        ("tool.after", &["observe", "replace_result"]),
    ],
};

pub(crate) const OPENCLAW: Profile = Profile {
    name: "openclaw",
    result: ResultDelivery::None,
    additional_failure_events: &["tool.before"],
    reload_selection: ReloadSelection::None,
    adapter: &super::super::adapters::openclaw::OpenClaw,
    events: &[
        ("compact.before", &["observe"]),
        ("session.start", &["observe"]),
        ("input.submit", &["observe", "block"]),
        ("tool.before", &["observe", "block"]),
        ("tool.after", &["observe", "replace_result"]),
        ("turn.stop", &["observe"]),
        ("session.end", &["observe"]),
    ],
};

pub(crate) const DEEPSEEK: Profile = Profile {
    name: "deepseek-harness",
    result: ResultDelivery::Withheld,
    additional_failure_events: &["tool.before"],
    reload_selection: ReloadSelection::None,
    adapter: &super::super::adapters::deepseek::DeepSeek,
    events: &[
        ("compact.before", &["observe"]),
        ("session.start", &["observe"]),
        ("turn.stop", &["observe"]),
        ("input.submit", &["observe", "block"]),
        ("tool.before", &["observe", "block"]),
        ("tool.after", &["observe", "replace_result"]),
        ("security.violation", &["observe", "block"]),
    ],
};

pub(crate) const HERMES: Profile = Profile {
    name: "hermes",
    result: ResultDelivery::Withheld,
    additional_failure_events: &["input.submit"],
    reload_selection: ReloadSelection::Step,
    adapter: &super::super::adapters::hermes::Hermes,
    events: &[
        ("compact.before", &["observe"]),
        ("session.start", &["observe"]),
        ("turn.stop", &["observe"]),
        ("session.end", &["observe"]),
        ("input.submit", &["observe", "block"]),
        ("tool.before", &["observe", "block", "replace_input"]),
        ("tool.after", &["observe", "replace_result"]),
    ],
};

pub(crate) const QWENPAW: Profile = Profile {
    name: "qwenpaw",
    result: ResultDelivery::Withheld,
    additional_failure_events: &[],
    reload_selection: ReloadSelection::ToolStart,
    adapter: &super::super::adapters::qwenpaw::QwenPaw,
    events: &[
        ("compact.before", &["observe"]),
        ("session.start", &["observe"]),
        ("model.before_request", &["observe", "block"]),
        ("turn.stop", &["observe"]),
        ("input.submit", &["observe", "block"]),
        ("tool.before", &["observe", "block", "replace_input"]),
        ("tool.after", &["observe", "replace_result"]),
    ],
};

pub(crate) const PI: Profile = Profile {
    name: "pi",
    result: ResultDelivery::Withheld,
    additional_failure_events: &["tool.before"],
    reload_selection: ReloadSelection::None,
    adapter: &super::super::adapters::pi::Pi,
    events: &[
        ("compact.before", &["observe"]),
        ("session.start", &["observe"]),
        ("turn.stop", &["observe"]),
        ("session.end", &["observe"]),
        ("input.submit", &["observe", "block"]),
        ("tool.before", &["observe", "block", "replace_input"]),
        ("tool.after", &["observe", "replace_result"]),
    ],
};

pub(crate) const CLAUDE_SDK: Profile = Profile {
    name: "claude-sdk",
    result: ResultDelivery::None,
    additional_failure_events: &["input.submit", "turn.stop"],
    reload_selection: ReloadSelection::None,
    adapter: &super::super::adapters::claude_sdk::ClaudeSdk,
    events: &[
        ("session.start", &["observe"]),
        ("session.end", &["observe"]),
        ("compact.before", &["observe"]),
        ("turn.stop", &["observe", "block"]),
        ("input.submit", &["observe", "block"]),
        ("tool.before", &["observe", "block", "replace_input"]),
        ("tool.after", &["observe", "replace_result"]),
    ],
};

pub(crate) const AGENTSCOPE: Profile = Profile {
    name: "agentscope",
    result: ResultDelivery::None,
    additional_failure_events: &[],
    reload_selection: ReloadSelection::None,
    adapter: &super::super::adapters::agentscope::AgentScope,
    events: &[
        ("compact.before", &["observe"]),
        ("model.before_request", &["observe", "block"]),
        ("session.start", &["observe"]),
        ("turn.stop", &["observe"]),
        ("input.submit", &["observe", "block"]),
        ("tool.before", &["observe", "block", "replace_input"]),
        ("tool.after", &["observe", "replace_result"]),
    ],
};

pub(crate) const CODEX: Profile = Profile {
    name: "codex",
    result: ResultDelivery::Codex,
    additional_failure_events: &[],
    reload_selection: ReloadSelection::None,
    adapter: &super::super::adapters::codex::Codex,
    events: &[
        ("session.start", &["observe"]),
        ("turn.stop", &["observe"]),
        ("input.submit", &["observe", "block"]),
        ("tool.before", &["observe", "block"]),
        ("tool.after", &["observe", "replace_result"]),
    ],
};

pub(crate) const PROFILES: &[Profile] = &[
    SDK, QODER, QODER_SDK, OPENCLAW, DEEPSEEK, HERMES, QWENPAW, PI, CLAUDE_SDK, AGENTSCOPE, CODEX,
];

const POLICIES: &[AdapterPolicy] = &[
    AdapterPolicy {
        adapter: "sdk",
        shell_tools: &[],
        result_pointers: &[
            "",
            "/content/0/text",
            "/llmContent",
            "/stdout",
            "/output",
            "/text",
        ],
        allow_target_tools: true,
    },
    AdapterPolicy {
        adapter: "qoder",
        shell_tools: &[ShellTool {
            native_name: "Bash",
            provider_name: "Bash",
            input_pointer: "/command",
        }],
        result_pointers: &["", "/content/0/text", "/llmContent", "/stdout", "/output"],
        allow_target_tools: false,
    },
    AdapterPolicy {
        adapter: "qoder-sdk",
        shell_tools: &[ShellTool {
            native_name: "Bash",
            provider_name: "bash",
            input_pointer: "/command",
        }],
        result_pointers: &[
            "",
            "/content/0/text",
            "/llmContent",
            "/stdout",
            "/output",
            "/file/content",
        ],
        allow_target_tools: false,
    },
    AdapterPolicy {
        adapter: "openclaw",
        shell_tools: &[ShellTool {
            native_name: "exec",
            provider_name: "exec",
            input_pointer: "/command",
        }],
        result_pointers: &["", "/content/0/text", "/details/aggregated"],
        allow_target_tools: false,
    },
    AdapterPolicy {
        adapter: "deepseek-harness",
        shell_tools: &[
            ShellTool {
                native_name: "bash",
                provider_name: "bash",
                input_pointer: "/command",
            },
            ShellTool {
                native_name: "execute_shell_command",
                provider_name: "execute_shell_command",
                input_pointer: "/command",
            },
        ],
        result_pointers: &["/content/0/text", "/value/stdout/text"],
        allow_target_tools: false,
    },
    AdapterPolicy {
        adapter: "hermes",
        shell_tools: &[ShellTool {
            native_name: "terminal",
            provider_name: "terminal",
            input_pointer: "/command",
        }],
        result_pointers: &["/output"],
        allow_target_tools: false,
    },
    AdapterPolicy {
        adapter: "qwenpaw",
        shell_tools: &[ShellTool {
            native_name: "execute_shell_command",
            provider_name: "execute_shell_command",
            input_pointer: "/command",
        }],
        result_pointers: &["/content/0/text"],
        allow_target_tools: false,
    },
    AdapterPolicy {
        adapter: "pi",
        shell_tools: &[ShellTool {
            native_name: "bash",
            provider_name: "bash",
            input_pointer: "/command",
        }],
        result_pointers: &["/content/0/text", "/structuredContent/output"],
        allow_target_tools: false,
    },
    AdapterPolicy {
        adapter: "claude-sdk",
        shell_tools: &[ShellTool {
            native_name: "Bash",
            provider_name: "bash",
            input_pointer: "/command",
        }],
        result_pointers: &["", "/stdout"],
        allow_target_tools: false,
    },
    AdapterPolicy {
        adapter: "agentscope",
        shell_tools: &[],
        result_pointers: &["/content/0/text"],
        allow_target_tools: true,
    },
    AdapterPolicy {
        adapter: "codex",
        shell_tools: &[ShellTool {
            native_name: "Bash",
            provider_name: "Bash",
            input_pointer: "/command",
        }],
        result_pointers: &[""],
        allow_target_tools: true,
    },
];

/// Return every Adapter-owned short-policy mapping, including the generic SDK.
pub fn policies() -> &'static [AdapterPolicy] {
    POLICIES
}

/// Look up the native result slots and default Shell mapping for one Adapter.
pub(crate) fn policy(adapter: &str) -> Option<&'static AdapterPolicy> {
    POLICIES.iter().find(|policy| policy.adapter == adapter)
}

#[cfg(test)]
mod policy_tests;

#[cfg(test)]
mod tests {
    use super::*;
    use aw_contracts::source::{CapabilityStatus, HookAuthority, SourceKind, HOOK_EVENTS};
    use serde_json::Value;
    use std::collections::{BTreeMap, BTreeSet};

    #[test]
    fn callback_decisions_belong_to_admitted_events() {
        use crate::callback::{propagate_failure, supports_sdk_observer_report};

        for profile in PROFILES {
            let declares = |name| profile.events.iter().any(|(event, _)| *event == name);
            for &event in profile.additional_failure_events {
                assert!(declares(event), "{} {event}", profile.name);
                assert!(propagate_failure(profile.name, event));
                assert!(!supports_sdk_observer_report(profile.name, event));
            }
            if profile.reload_selection != ReloadSelection::None {
                assert!(profile.result == ResultDelivery::Withheld);
            }
            if profile.result != ResultDelivery::None {
                assert!(declares("tool.after"));
                assert!(propagate_failure(profile.name, "tool.after"));
                assert!(supports_sdk_observer_report(profile.name, "tool.after"));
            }
        }
        assert!(!propagate_failure("unknown", "tool.after"));
    }

    fn regression_matrix_events(matrix: &Value) -> BTreeMap<&str, BTreeMap<&str, BTreeSet<&str>>> {
        matrix["agents"]
            .as_object()
            .unwrap()
            .iter()
            .map(|(agent, row)| {
                (
                    agent.as_str(),
                    row["events"]
                        .as_object()
                        .unwrap()
                        .iter()
                        .map(|(event, effects)| {
                            (
                                event.as_str(),
                                effects
                                    .as_object()
                                    .unwrap()
                                    .keys()
                                    .map(String::as_str)
                                    .collect(),
                            )
                        })
                        .collect(),
                )
            })
            .collect()
    }

    #[test]
    fn short_policy_inventory_matches_the_adapter_owned_mappings() {
        assert_eq!(PROFILES.len(), POLICIES.len());
        let inventory: Value =
            serde_json::from_str(include_str!("../../../../tests/short-config-matrix.json"))
                .unwrap();
        for profile in PROFILES {
            assert!(policy(profile.name).is_some(), "{}", profile.name);
        }
        for (name, row) in inventory["adapters"].as_object().unwrap() {
            let mapping = policy(name).unwrap();
            let selected = row["shell_tools"].as_array().unwrap();
            if name == "agentscope" {
                assert!(mapping.shell_tools.is_empty());
                assert!(mapping.allow_target_tools);
            } else {
                assert_eq!(mapping.shell_tools.len(), selected.len(), "{name}");
                for tool in selected {
                    assert!(
                        mapping.shell_tools.iter().any(|candidate| {
                            candidate.native_name == tool["native_name"]
                                && candidate.provider_name == tool["provider_name"]
                                && candidate.input_pointer == tool["command_pointers"][0]
                        }),
                        "{name}: {tool}"
                    );
                }
            }
            for pointer in row["compression"]["result_pointers"].as_array().unwrap() {
                assert!(mapping.result_pointers.contains(&pointer.as_str().unwrap()));
            }
        }
        assert!(policy("sdk").unwrap().shell_tools.is_empty());
        assert!(policy("sdk").unwrap().allow_target_tools);
    }

    #[test]
    fn registered_capabilities_match_the_regression_matrix_and_config_schema() {
        let matrix: Value =
            serde_json::from_str(include_str!("../../../../tests/regression-matrix.json")).unwrap();
        let declared = regression_matrix_events(&matrix);
        let actual: BTreeMap<_, BTreeMap<_, BTreeSet<_>>> = PROFILES
            .iter()
            .map(|profile| {
                (
                    profile.name,
                    profile
                        .events
                        .iter()
                        .map(|(event, effects)| (*event, effects.iter().copied().collect()))
                        .collect(),
                )
            })
            .collect();
        assert_eq!(
            actual.len(),
            PROFILES.len(),
            "duplicate adapter registration"
        );
        assert_eq!(
            actual, declared,
            "register each agent/event/effect with runnable regressions"
        );
        let schema: Value = serde_json::from_str(include_str!(
            "../../../aw-config/schemas/configuration-v1alpha1.schema.json"
        ))
        .unwrap();
        let names: BTreeSet<_> = schema["$defs"]["agent"]["properties"]["adapter"]["enum"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap())
            .collect();
        assert_eq!(names, actual.keys().copied().collect());
        let boundaries: Value =
            serde_json::from_str(include_str!("../../native/tool-boundaries.json")).unwrap();
        let owners: BTreeSet<_> = boundaries["adapters"]
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(names, owners, "declare tool ownership for every adapter");
    }

    #[test]
    fn catalog_coverage_cells_match_the_regression_matrix_projection() {
        let matrix: Value =
            serde_json::from_str(include_str!("../../../../tests/regression-matrix.json")).unwrap();
        let declared = regression_matrix_events(&matrix);
        let coverage = coverage_cells().unwrap();

        let coverage_agents: BTreeSet<_> = coverage.keys().copied().collect();
        let matrix_agents: BTreeSet<_> = declared.keys().copied().collect();
        assert_eq!(coverage_agents, matrix_agents);
        assert_eq!(coverage.len(), PROFILES.len());

        let expected_events: BTreeSet<_> = HOOK_EVENTS.iter().copied().collect();
        for profile in PROFILES {
            let row = coverage
                .get(profile.name)
                .expect("every registered profile must be projected");
            assert_eq!(row.len(), HOOK_EVENTS.len());
            assert_eq!(
                row.keys().map(String::as_str).collect::<BTreeSet<_>>(),
                expected_events
            );
            let declared_events = &declared[profile.name];
            for event in HOOK_EVENTS {
                let cell = &row[event];
                assert_eq!(cell.adapter, profile.name);
                assert_eq!(cell.event, event);
                if let Some(expected_effects) = declared_events.get(event) {
                    assert_eq!(cell.status, CapabilityStatus::Supported);
                    assert_eq!(cell.sources, vec![SourceKind::Native]);
                    assert_eq!(cell.mode, Some(HookAuthority::Control));
                    let actual_effects: BTreeSet<_> =
                        cell.effects.iter().map(|effect| effect.as_str()).collect();
                    assert_eq!(&actual_effects, expected_effects);
                    assert!(cell.failure_actions.is_empty());
                } else {
                    assert_eq!(cell.status, CapabilityStatus::Unsupported);
                    assert!(cell.sources.is_empty());
                    assert!(cell.mode.is_none());
                    assert!(cell.effects.is_empty());
                    assert!(cell.failure_actions.is_empty());
                }
            }
        }
    }
}
