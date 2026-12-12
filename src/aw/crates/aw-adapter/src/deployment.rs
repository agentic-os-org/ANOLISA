//! Offline wiring profiles for the configuration-driven public SDK integrations.

use crate::{adapter::catalog, Result};
use aw_contracts::{
    deployment::{SDK_ENTRYPOINT, SDK_PROTOCOL},
    instrumentation::InstrumentationProfile,
};
use aw_core::{admission::AdapterCapabilities, instrumentation};

/// Python startup shim installed in a private profile bootstrap directory.
pub const PYTHON_PROFILE_STARTUP: &[u8] = include_bytes!("../native/sdk/profile_sitecustomize.py");

/// Enumerates prompt counts for adapters whose native and normalized names coincide.
pub(crate) fn prompt_counts(
    adapter: &str,
    requirements: &[aw_config::requirements::HookRequirement<'_>],
) -> std::collections::BTreeMap<String, usize> {
    let wildcard = [String::from("*")];
    let mut prompts = Vec::new();
    for req in requirements {
        if req.event == "permission.request" {
            // Policy checks feed one synthetic native prompt.
            prompts.push((req.event_tools.as_slice(), wildcard.as_slice()));
        } else if req.event == "tool.before" {
            for step in req.steps.iter().filter(|s| s.effects.contains(&"ask")) {
                prompts.push((req.event_tools.as_slice(), step.step_tools.as_slice()));
            }
        }
    }
    // Exact names on either side and "*" for all other names exhaust the
    // possible intersections. The runtime matcher excludes foreign selectors.
    let prefix = format!("native:{adapter}:");
    let mut counts = std::collections::BTreeMap::new();
    for (event, step) in &prompts {
        for selector in event.iter().chain(*step) {
            let name = selector.strip_prefix(&prefix).unwrap_or(selector);
            counts.entry(name.to_owned()).or_insert_with(|| {
                prompts
                    .iter()
                    .filter(|(event, step)| {
                        aw_core::admission::matches_tool_selectors(
                            event,
                            step,
                            Some(adapter),
                            Some(name),
                            Some(name),
                        )
                    })
                    .count()
            });
        }
    }
    counts.retain(|_, count| *count > 0);
    counts
}

/// Builds the SDK registration ceiling for a configured profile set.
///
/// # Errors
/// Rejects absent profiles or declarations outside the SDK integration surface.
pub fn instrumentation_capabilities(
    profiles: &[&InstrumentationProfile],
) -> Result<AdapterCapabilities> {
    let source = instrumentation::source(profiles, catalog::SDK.name)
        .map_err(|error| error.to_string())?
        .ok_or("SDK target requires configured instrumentation profiles")?;
    sdk_capabilities(&source)
}

/// Validate the configured Source against the installed SDK integration.
///
/// # Errors
/// Rejects non-SDK sources and unsupported effects.
pub fn sdk_capabilities(
    source: &aw_contracts::source::SourceCapability,
) -> Result<AdapterCapabilities> {
    if source.adapter() != catalog::SDK.name {
        return Err("instrumentation requires the SDK adapter".into());
    }
    let capabilities = instrumentation::capabilities(source);
    crate::adapters::sdk::validate_capabilities(&capabilities)?;
    Ok(capabilities)
}

/// Declared wiring used to compile a deployment descriptor, before installation.
pub struct DeploymentProfile {
    /// Capability ceiling of the selected SDK integration.
    pub capabilities: AdapterCapabilities,
    /// Whether the native integration requires AW even for optional policy steps.
    pub requires_service: bool,
    /// Whether descriptors for this profile emit the optional `observe_session_start` hint.
    pub session_start_hint: bool,
}

struct ProfileDefinition {
    name: &'static str,
    build: fn() -> DeploymentProfile,
}

/// Deployment profile for application-owned semantic SDK callbacks.
pub const APPLICATION_HOOKS: &str = "application-hooks";

const PROFILES: &[ProfileDefinition] = &[
    ProfileDefinition {
        name: APPLICATION_HOOKS,
        build: || {
            let mut capabilities = catalog::SDK.capabilities(SDK_PROTOCOL, SDK_ENTRYPOINT);
            capabilities
                .failure_actions
                .insert("tool.after".into(), vec!["withhold_result".into()]);
            DeploymentProfile {
                capabilities,
                requires_service: false,
                session_start_hint: false,
            }
        },
    },
    ProfileDefinition {
        name: "qoder-public-hooks",
        build: || {
            let mut capabilities = catalog::QODER_SDK.capabilities("public-hooks/v1", "sdk-worker");
            capabilities.events.remove("compact.before");
            capabilities.events.remove("session.end");
            observe_or_block_before(&mut capabilities);
            DeploymentProfile {
                capabilities,
                requires_service: false,
                session_start_hint: true,
            }
        },
    },
    ProfileDefinition {
        name: "qoder-bash-approvals",
        build: || DeploymentProfile {
            capabilities: crate::adapters::qoder_sdk::approval::capabilities(),
            requires_service: true,
            session_start_hint: false,
        },
    },
    ProfileDefinition {
        name: "qwenpaw-installed-native-hooks",
        build: || {
            let mut capabilities =
                catalog::QWENPAW.capabilities("installed-native-hooks/v1", "app");
            capabilities
                .failure_actions
                .insert("tool.after".into(), vec!["withhold_result".into()]);
            observe_or_block_before(&mut capabilities);
            DeploymentProfile {
                capabilities,
                requires_service: true,
                session_start_hint: true,
            }
        },
    },
    ProfileDefinition {
        name: "openclaw-exec-approvals",
        build: openclaw_exec_approvals,
    },
    ProfileDefinition {
        name: "agentscope-factory-approvals",
        build: agentscope_approvals,
    },
    ProfileDefinition {
        name: "qwenpaw-tool-approvals",
        build: || DeploymentProfile {
            capabilities: super::adapters::qwenpaw::approval_capabilities(),
            requires_service: true,
            session_start_hint: false,
        },
    },
    ProfileDefinition {
        name: "codex-gateway-hooks",
        build: || DeploymentProfile {
            capabilities: codex_gateway_sdk(),
            requires_service: true,
            session_start_hint: false,
        },
    },
    ProfileDefinition {
        name: "codex-gateway-approvals",
        build: || DeploymentProfile {
            capabilities: codex_approval_sdk(),
            requires_service: true,
            session_start_hint: false,
        },
    },
    ProfileDefinition {
        name: "deepseek-cordis-hooks",
        build: || deepseek_cordis(false),
    },
    ProfileDefinition {
        name: "deepseek-cordis-approvals",
        build: || deepseek_cordis(true),
    },
    ProfileDefinition {
        name: "hermes-installed-native-hooks",
        build: || DeploymentProfile {
            capabilities: hermes_gateway_sdk(false),
            requires_service: true,
            session_start_hint: true,
        },
    },
    ProfileDefinition {
        name: "hermes-gateway-approvals",
        build: || DeploymentProfile {
            capabilities: hermes_gateway_sdk(true),
            requires_service: true,
            session_start_hint: true,
        },
    },
    // Cooperative resident workers reuse the managed bridges and their fail-closed
    // cleanup, so AW must be available for every admitted Task.
    ProfileDefinition {
        name: "claude-resident-approvals",
        build: || DeploymentProfile {
            capabilities: claude_approvals(),
            requires_service: true,
            session_start_hint: false,
        },
    },
    ProfileDefinition {
        name: "claude-resident-hooks",
        build: || DeploymentProfile {
            capabilities: catalog::CLAUDE_SDK.capabilities("resident-hooks/v1", "sdk-worker"),
            requires_service: true,
            session_start_hint: false,
        },
    },
    ProfileDefinition {
        name: "pi-worker-hooks",
        build: || pi_worker("worker-hooks/v1"),
    },
    ProfileDefinition {
        name: "pi-worker-model",
        build: || pi_worker(PI_MODEL_VERSION),
    },
    ProfileDefinition {
        name: "pi-worker-approvals",
        build: || pi_worker(PI_APPROVAL_VERSION),
    },
];

pub(crate) const CLAUDE_APPROVALS: &str = "resident-approvals/0.2.88-2.1.161";

pub(crate) fn claude_approvals() -> AdapterCapabilities {
    let mut caps = catalog::CLAUDE_SDK.capabilities(CLAUDE_APPROVALS, "sdk-worker");
    for event in ["permission.request", "tool.before"] {
        caps.events.insert(
            event.into(),
            ["observe".into(), "block".into(), "ask".into()].into(),
        );
    }
    caps
}

pub(crate) fn deepseek_cordis(interactive: bool) -> DeploymentProfile {
    let version = if interactive {
        "0.2.1-rc.5"
    } else {
        "cordis-hooks/v1"
    };
    let mut capabilities = catalog::DEEPSEEK.capabilities(version, "cordis");
    capabilities.events.retain(|event, _| {
        matches!(
            event.as_str(),
            "session.start" | "input.submit" | "tool.before" | "tool.after"
        )
    });
    capabilities
        .failure_actions
        .insert("tool.after".into(), vec!["withhold_result".into()]);
    if interactive {
        capabilities
            .events
            .entry("tool.before".into())
            .or_default()
            .push("ask".into());
        capabilities.events.insert(
            "permission.request".into(),
            vec!["observe".into(), "block".into(), "ask".into()],
        );
    }
    DeploymentProfile {
        capabilities,
        requires_service: true,
        session_start_hint: false,
    }
}

pub(crate) fn openclaw_exec_approvals() -> DeploymentProfile {
    let mut capabilities = catalog::OPENCLAW.capabilities("2026.9.6", "gateway-exec-approvals");
    capabilities.events.retain(|name, _| name == "tool.before");
    capabilities
        .events
        .entry("tool.before".into())
        .or_default()
        .push("ask".into());
    DeploymentProfile {
        capabilities,
        requires_service: true,
        session_start_hint: false,
    }
}

pub(crate) const PI_APPROVAL_VERSION: &str = "worker-approvals/v1";

pub(crate) const PI_MODEL_VERSION: &str = "worker-model/v1";

fn pi_worker(version: &str) -> DeploymentProfile {
    let mut capabilities = catalog::PI.capabilities(version, "sdk");
    if version != PI_MODEL_VERSION {
        capabilities.events.remove("model.before_request");
    }
    capabilities
        .failure_actions
        .insert("tool.after".into(), vec!["withhold_result".into()]);
    if version == PI_APPROVAL_VERSION {
        capabilities
            .events
            .entry("tool.before".into())
            .or_default()
            .push("ask".into());
    }
    DeploymentProfile {
        capabilities,
        requires_service: true,
        session_start_hint: false,
    }
}

pub(crate) const AGENTSCOPE_APPROVAL_VERSION: &str = "factory-approvals/2.0.6";

pub(crate) fn agentscope_approvals() -> DeploymentProfile {
    let mut capabilities = catalog::AGENTSCOPE.capabilities(AGENTSCOPE_APPROVAL_VERSION, "factory");
    capabilities.events = ["permission.request", "tool.before"]
        .into_iter()
        .map(|event| {
            (
                event.into(),
                vec!["observe".into(), "block".into(), "ask".into()],
            )
        })
        .collect();
    DeploymentProfile {
        capabilities,
        requires_service: true,
        session_start_hint: false,
    }
}

pub(crate) fn codex_gateway_sdk() -> AdapterCapabilities {
    let mut capabilities = catalog::CODEX.capabilities("0.166.0", "gateway-worker");
    capabilities
        .failure_actions
        .insert("tool.after".into(), vec!["withhold_result".into()]);
    capabilities
}

pub(crate) fn codex_approval_sdk() -> AdapterCapabilities {
    let mut caps = codex_gateway_sdk();
    caps.entrypoint = "gateway-approval-worker".into();
    for event in ["tool.before", "permission.request"] {
        caps.events.insert(
            event.into(),
            vec!["observe".into(), "block".into(), "ask".into()],
        );
    }
    caps
}

pub(crate) fn hermes_gateway_sdk(interactive: bool) -> AdapterCapabilities {
    let version = if interactive {
        "0.23.1"
    } else {
        "installed-native-hooks/v1"
    };
    let mut capabilities = catalog::HERMES.capabilities(version, "sdk-worker");
    capabilities.events.retain(|event, _| {
        matches!(
            event.as_str(),
            "session.start" | "turn.stop" | "session.end" | "tool.before" | "tool.after"
        )
    });
    observe_or_block_before(&mut capabilities);
    capabilities
        .failure_actions
        .insert("tool.after".into(), vec!["withhold_result".into()]);
    if interactive {
        capabilities
            .events
            .get_mut("tool.before")
            .expect("before route")
            .push("ask".into());
        capabilities.events.insert(
            "permission.request".into(),
            vec!["observe".into(), "block".into(), "ask".into()],
        );
    }
    capabilities
}

/// Returns whether any deployment profile for `adapter` requests the `observe_session_start` hint.
pub fn emits_session_start_hint(adapter: &str) -> bool {
    PROFILES.iter().any(|definition| {
        let profile = (definition.build)();
        profile.session_start_hint && profile.capabilities.adapter == adapter
    })
}

/// Restricts each approval route to one supported native tool.
pub(crate) fn require_approval_tool(
    adapter: &str,
    tool: &str,
    requirements: &[aw_config::requirements::HookRequirement<'_>],
) -> Result<()> {
    if prompt_counts(adapter, requirements)
        .keys()
        .any(|name| name != tool)
    {
        return Err(format!("{adapter} approval must select only {tool}").into());
    }
    Ok(())
}

/// These SDK bindings capture the public before boundary without input rewriting.
fn observe_or_block_before(capabilities: &mut AdapterCapabilities) {
    capabilities
        .events
        .insert("tool.before".into(), vec!["observe".into(), "block".into()]);
}

/// Names accepted by [`profile`], in presentation order.
pub fn profile_names() -> impl Iterator<Item = &'static str> {
    PROFILES.iter().map(|profile| profile.name)
}

/// Selects an existing SDK wiring contract without probing or installing an Agent.
///
/// These declarations describe the public SDK integrations. They do not certify
/// installed callbacks, the installed native release or actual effect adoption.
///
/// # Errors
/// Rejects unknown profiles instead of using a broader Adapter default.
pub fn profile(name: &str, input_enabled: bool) -> Result<DeploymentProfile> {
    let definition = PROFILES
        .iter()
        .find(|profile| profile.name == name)
        .ok_or_else(|| format!("unsupported deployment profile: {name}"))?;
    let mut profile = (definition.build)();
    if !input_enabled {
        profile.capabilities.events.remove("input.submit");
    }
    Ok(profile)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sdk_profiles_preserve_their_native_effect_boundaries() {
        let qoder = profile("qoder-public-hooks", true).unwrap();
        assert!(!qoder.requires_service);
        assert!(qoder.session_start_hint);
        assert!(emits_session_start_hint("qoder-sdk"));
        assert_eq!(qoder.capabilities.version, "public-hooks/v1");
        assert_eq!(
            qoder.capabilities.events["tool.after"],
            ["observe", "replace_result"]
        );
        assert!(!qoder.capabilities.events.contains_key("session.end"));
        assert!(qoder.capabilities.failure_actions.is_empty());
        let qwenpaw = profile("qwenpaw-installed-native-hooks", true).unwrap();
        assert!(qwenpaw.requires_service);
        assert!(qwenpaw.session_start_hint);
        assert!(emits_session_start_hint("qwenpaw"));
        assert_eq!(qwenpaw.capabilities.version, "installed-native-hooks/v1");
        assert_eq!(
            qwenpaw.capabilities.events["tool.after"],
            ["observe", "replace_result"]
        );
        assert_eq!(
            qwenpaw.capabilities.failure_actions["tool.after"],
            ["withhold_result"]
        );
        for name in ["qoder-public-hooks", "qwenpaw-installed-native-hooks"] {
            let enabled = profile(name, true).unwrap().capabilities;
            assert_eq!(enabled.events["tool.before"], ["observe", "block"]);
        }
        for name in profile_names() {
            let enabled = profile(name, true).unwrap().capabilities;
            if name == "qoder-bash-approvals" {
                assert!(enabled.post_permission);
                assert_eq!(enabled.events.len(), 2);
                assert_eq!(
                    enabled.events["permission.request"],
                    ["observe", "block", "ask"]
                );
            } else if enabled.adapter == "hermes" {
                assert!(!enabled.events.contains_key("input.submit"));
                for event in ["session.start", "turn.stop", "session.end"] {
                    assert_eq!(enabled.events[event], ["observe"]);
                }
                let interactive = name == "hermes-gateway-approvals";
                assert_eq!(
                    enabled.events.contains_key("permission.request"),
                    interactive
                );
                assert_eq!(
                    enabled.events["tool.before"].iter().any(|e| e == "ask"),
                    interactive
                );
                assert!(!enabled.post_permission);
                assert_eq!(enabled.events.len(), if interactive { 6 } else { 5 });
                assert_eq!(enabled.failure_actions["tool.after"], ["withhold_result"]);
            } else if name == "openclaw-exec-approvals" {
                assert_eq!(enabled.events.len(), 1);
                assert_eq!(enabled.events["tool.before"], ["observe", "block", "ask"]);
                assert!(!enabled.post_permission);
                assert!(profile(name, true).unwrap().requires_service);
            } else if matches!(
                name,
                "agentscope-factory-approvals" | "qwenpaw-tool-approvals"
            ) {
                assert_eq!(enabled.events.len(), 2);
                assert!(!enabled.post_permission);
            } else {
                assert_eq!(enabled.events["input.submit"], ["observe", "block"]);
            }
            assert!(!profile(name, false)
                .unwrap()
                .capabilities
                .events
                .contains_key("input.submit"));
            assert!(!enabled.events.contains_key("security.violation"));
        }
        assert!(profile("qoder-sdk", true).is_err());
    }

    #[test]
    fn resident_worker_profiles_require_the_service_and_keep_rewrites() {
        for (name, adapter, version, entrypoint, withheld) in [
            (
                "claude-resident-hooks",
                "claude-sdk",
                "resident-hooks/v1",
                "sdk-worker",
                false,
            ),
            ("pi-worker-hooks", "pi", "worker-hooks/v1", "sdk", true),
        ] {
            let profile = profile(name, true).unwrap();
            assert!(profile.requires_service, "{name}");
            assert!(!profile.session_start_hint, "{name}");
            assert!(!emits_session_start_hint(adapter), "{adapter}");
            let capabilities = profile.capabilities;
            assert_eq!(
                (
                    capabilities.adapter.as_str(),
                    capabilities.version.as_str(),
                    capabilities.entrypoint.as_str()
                ),
                (adapter, version, entrypoint)
            );
            assert_eq!(
                capabilities.events["tool.before"],
                ["observe", "block", "replace_input"]
            );
            assert_eq!(
                capabilities.events["tool.after"],
                ["observe", "replace_result"]
            );
            assert_eq!(
                capabilities.failure_actions.contains_key("tool.after"),
                withheld,
                "{name}"
            );
        }
    }
}
