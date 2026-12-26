//! Cross-field constraints for desired configuration; no capability discovery.

use crate::{requirements::step_enabled, service_paths, Error};
use serde_json::Value;
use std::{collections::BTreeSet, path::Path};

fn require(condition: bool, path: &str, reason: &'static str) -> Result<(), Error> {
    if condition {
        Ok(())
    } else {
        Err(Error::Invariant {
            path: path.into(),
            reason,
        })
    }
}

fn validate_daemon_paths(daemon: &Value) -> Result<(), Error> {
    use service_paths::Error as PathError;

    const STATE: &str = "/spec/daemon/state_dir";
    const ENDPOINT: &str = "/spec/daemon/endpoint";
    let state = daemon["state_dir"].as_str().ok_or(Error::InvalidSchema)?;
    let endpoint = daemon["endpoint"].as_str().ok_or(Error::InvalidSchema)?;
    let (path, reason) = match service_paths::resolve(Path::new(state), Path::new(endpoint)) {
        // The launcher supplies the runtime directory when both fields are auto.
        Ok(_) | Err(PathError::Unresolved) => return Ok(()),
        Err(PathError::Absolute) => (
            if state == "auto" { ENDPOINT } else { STATE },
            "must be an absolute path without .. components",
        ),
        Err(PathError::EndpointName) => (ENDPOINT, "socket filename must be aw.sock"),
        Err(PathError::Mismatch) => (ENDPOINT, "must match the absolute path <state_dir>/aw.sock"),
        Err(PathError::TooLong) => (
            if endpoint == "auto" { STATE } else { ENDPOINT },
            "resolved aw.sock path must be shorter than 108 bytes",
        ),
    };
    Err(Error::Invariant {
        path: path.into(),
        reason,
    })
}

pub(super) fn validate(document: &Value) -> Result<(), Error> {
    // Called only after schema validation; these conversions still propagate a
    // visible error if the bundled shape and semantic validator ever diverge.
    let spec = &document["spec"];
    validate_daemon_paths(&spec["daemon"])?;
    let mut adapters = BTreeSet::new();
    let agents = spec["agents"].as_object().ok_or(Error::InvalidSchema)?;
    for (name, agent) in agents {
        crate::http_hosts::validate(name, agent)?;
        crate::instrumentation::profiles(name, agent)?;
        adapters.insert(agent["adapter"].as_str().ok_or(Error::InvalidSchema)?);
        require(
            agent.get("qoder_sdk").is_none() || agent["adapter"] == "qoder-sdk",
            &format!("/spec/agents/{name}/qoder_sdk"),
            "Qoder SDK grants require the Qoder SDK Adapter",
        )?;
        require(
            agent.get("qoder").is_none() || agent["adapter"] == "qoder",
            &format!("/spec/agents/{name}/qoder"),
            "Qoder settings require the Qoder Adapter",
        )?;
    }
    let providers = spec["providers"].as_object().ok_or(Error::InvalidSchema)?;
    let events = spec["events"].as_object().ok_or(Error::InvalidSchema)?;
    for (name, provider) in providers {
        for (grant, reason) in [
            (
                "include_compaction_context",
                "compaction context requires a structured Provider",
            ),
            (
                "include_process_identity",
                "process identity requires a structured Provider",
            ),
        ] {
            require(
                provider.get(grant).is_none() || provider["protocol"] == crate::PROVIDER_PROTOCOL,
                &format!("/spec/providers/{name}/{grant}"),
                reason,
            )?;
        }
        if let Some(view) = provider.get("view") {
            require(
                view["transport"]["argv"][0]
                    .as_str()
                    .is_some_and(|path| std::path::Path::new(path).is_absolute()),
                &format!("/spec/providers/{name}/view/transport/argv/0"),
                "view entrypoint must be an absolute executable path",
            )?;
        }
        let protocol = provider["protocol"]
            .as_str()
            .unwrap_or(crate::HOOK_PROTOCOL);
        require(
            !matches!(protocol, "native-hook/v1alpha1" | crate::HOOK_PROTOCOL)
                || provider.get("config").is_none()
                || provider["config"].as_object().is_some_and(|config| config.is_empty()),
            &format!("/spec/providers/{name}/config"),
            "command hooks have no Provider private configuration; use explicit argv and environment",
        )?;
    }
    for (name, event) in events {
        let path = format!("/spec/events/{name}");
        let enabled = event["enabled"] == true;
        require(
            enabled || event["required"] != true,
            &format!("{path}/required"),
            "a disabled event cannot be required",
        )?;
        let runtime_non_tool = matches!(
            name.as_str(),
            "session.start"
                | "turn.stop"
                | "session.end"
                | "model.before_request"
                | "compact.before"
                | "compact.after"
        );
        validate_match(
            event,
            &path,
            agents,
            &adapters,
            name != "input.submit" && !(enabled && runtime_non_tool),
        )?;
        let mut ids = BTreeSet::new();
        for (index, step) in event["steps"]
            .as_array()
            .ok_or(Error::InvalidSchema)?
            .iter()
            .enumerate()
        {
            let path = format!("{path}/steps/{index}");
            let active = enabled && step_enabled(step);
            validate_match(
                step,
                &path,
                agents,
                &adapters,
                name != "input.submit" && !(active && runtime_non_tool),
            )?;
            if let Some(excluded) = step["match"]["exclude_tools"].as_array() {
                require(
                    matches!(name.as_str(), "tool.before" | "tool.after")
                        && event["match"].get("tools").is_none()
                        && step.get("native").is_none(),
                    &format!("{path}/match/exclude_tools"),
                    "exclusions require an unrestricted structured tool event",
                )?;
                for selector in excluded {
                    if let Some((owner, _)) =
                        selector.as_str().and_then(crate::requirements::native)
                    {
                        require(
                            agents.iter().any(|(target, agent)| {
                                agent["adapter"] == owner
                                    && crate::requirements::matches_agent(event, target)
                                    && crate::requirements::matches_agent(step, target)
                            }),
                            &format!("{path}/match/exclude_tools"),
                            "excluded native tool requires a selected Adapter",
                        )?;
                    }
                }
            }
            let id = step["id"].as_str().ok_or(Error::InvalidSchema)?;
            require(ids.insert(id), &format!("{path}/id"), "duplicate step ID")?;
            let provider = step["provider"].as_str().ok_or(Error::InvalidSchema)?;
            require(
                providers.contains_key(provider),
                &format!("{path}/provider"),
                "unknown Provider reference",
            )?;
            let native = step.get("native").is_some();
            let protocol = providers[provider]["protocol"]
                .as_str()
                .unwrap_or(crate::HOOK_PROTOCOL);
            require(
                native == (protocol == "native-hook/v1alpha1"),
                &format!("{path}/provider"),
                "step shape must match the referenced Provider protocol",
            )?;
            require(
                protocol != crate::PROVIDER_PROTOCOL || step.get("operation").is_some(),
                &format!("{path}/operation"),
                "structured Providers require an explicit operation",
            )?;
            require(
                protocol != crate::HOOK_PROTOCOL
                    || step.get("operation").is_none()
                    || step["operation"] == "invoke",
                &format!("{path}/operation"),
                "command hooks support only the default invoke operation",
            )?;
            require(
                step.get("reason_code").is_none() || protocol == crate::HOOK_PROTOCOL,
                &format!("{path}/reason_code"),
                "configured reason codes belong only to command hooks",
            )?;
            validate_step_mode(name, step, protocol, providers, &path)?;
            if step["assurance"] == "best_effort" {
                require(
                    step["on_error"] == "report"
                        && !step["effects"]
                            .as_array()
                            .into_iter()
                            .flatten()
                            .any(|e| e == "block" || e == "ask" || e == "replace_input"),
                    &path,
                    "best-effort steps require report and non-blocking effects",
                )?;
            }
            require(
                !native || matches!(name.as_str(), "tool.before" | "tool.after"),
                &path,
                "native hooks are defined only for tool.before and tool.after",
            )?;
            require(
                !native || matches!(step["on_error"].as_str(), Some("report" | "block")),
                &format!("{path}/on_error"),
                "native hooks support report or block failure actions",
            )?;
            for (index, effect) in step
                .get("effects")
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .enumerate()
            {
                let effect = effect.as_str().ok_or(Error::InvalidSchema)?;
                let path = format!("{path}/effects/{index}");
                let allowed = match name.as_str() {
                    "tool.before" => {
                        matches!(effect, "observe" | "block" | "replace_input" | "ask")
                    }
                    "permission.request" => matches!(effect, "observe" | "block" | "ask"),
                    "tool.after" => matches!(effect, "observe" | "replace_result"),
                    name if decision_event(name) => {
                        matches!(effect, "observe" | "block")
                    }
                    _ => effect == "observe",
                };
                require(allowed, &path, "effect is not defined for this event")?;
            }
            let on_error = step["on_error"].as_str().ok_or(Error::InvalidSchema)?;
            require(
                match on_error {
                    "report" => true,
                    "block" => name == "tool.before" || decision_event(name),
                    "withhold_result" => name == "tool.after",
                    _ => false,
                },
                &format!("{path}/on_error"),
                "failure action is not defined for this event",
            )?;
        }
    }
    let before = &spec["events"]["tool.before"];
    let guard = &spec["events"]["security.violation"];
    let linked = before["guard"] == "security.violation";
    require(
        !linked || events.contains_key("security.violation"),
        "/spec/events/tool.before/guard",
        "guard must reference a declared security.violation event",
    )?;
    require(
        !(linked && before["enabled"] == true) || guard["enabled"] == true,
        "/spec/events/tool.before/guard",
        "an active tool.before guard cannot reference a disabled event",
    )?;
    Ok(())
}

pub(crate) fn decision_event(name: &str) -> bool {
    matches!(
        name,
        "input.submit"
            | "permission.request"
            | "turn.stop"
            | "security.violation"
            | "model.before_request"
            | "compact.before"
    )
}

fn validate_step_mode(
    event: &str,
    step: &Value,
    protocol: &str,
    providers: &serde_json::Map<String, Value>,
    path: &str,
) -> Result<(), Error> {
    let shadow = step["mode"] == "shadow";
    let decision = step["decision"] == true;
    require(
        !(shadow || decision) || protocol == crate::PROVIDER_PROTOCOL,
        path,
        "shadow and decisions require a structured Provider",
    )?;
    require(
        decision || step.get("obligations").is_none(),
        &format!("{path}/obligations"),
        "obligation routes require a decision step",
    )?;
    if decision {
        require(
            (event == "tool.before" || decision_event(event))
                && step["effects"].as_array().is_some_and(|effects| {
                    effects
                        .iter()
                        .all(|effect| effect == "observe" || effect == "block" || effect == "ask")
                }),
            path,
            "Provider decisions require a blocking gate and observe or block effects",
        )?;
        require(
            shadow
                || step["mode"] == "off"
                || (step["on_error"] == "block"
                    && step["effects"]
                        .as_array()
                        .is_some_and(|effects| effects.iter().any(|effect| effect == "block"))),
            path,
            "enforced Provider decisions require block effect and block on_error",
        )?;
    }
    if let Some(routes) = step["obligations"].as_object() {
        for (kind, route) in routes {
            let provider = route["provider"].as_str().ok_or(Error::InvalidSchema)?;
            require(
                step["provider"] != provider
                    && providers
                        .get(provider)
                        .is_some_and(|value| value["protocol"] == crate::PROVIDER_PROTOCOL),
                &format!("{path}/obligations/{kind}/provider"),
                "an obligation must route to a different configured structured Provider",
            )?;
        }
    }
    Ok(())
}

fn validate_match(
    value: &Value,
    path: &str,
    agents: &serde_json::Map<String, Value>,
    adapters: &BTreeSet<&str>,
    tools_allowed: bool,
) -> Result<(), Error> {
    if let Some(names) = value["match"]["agents"].as_array() {
        for (index, name) in names.iter().enumerate() {
            require(
                agents.contains_key(name.as_str().ok_or(Error::InvalidSchema)?),
                &format!("{path}/match/agents/{index}"),
                "target must be declared in spec.agents",
            )?;
        }
    }
    if let Some(tools) = value["match"]["tools"].as_array() {
        require(
            tools_allowed,
            &format!("{path}/match/tools"),
            "non-tool events have no tool selectors",
        )?;
        require(
            tools.len() == 1 || !tools.iter().any(|tool| tool == "*"),
            &format!("{path}/match/tools"),
            "the all-tools selector cannot be combined with exact selectors",
        )?;
        for (index, tool) in tools.iter().enumerate() {
            let tool = tool.as_str().ok_or(Error::InvalidSchema)?;
            let standard = matches!(tool, "*" | "bash" | "file_read" | "file_write");
            let parsed = crate::requirements::native(tool);
            let native = parsed.is_some_and(|(adapter, name)| {
                crate::instrumentation::ToolBoundary::for_adapter(adapter).is_ok()
                    && (name == "*"
                        || (!name.is_empty()
                            && !name.contains('*')
                            && !name.chars().any(char::is_control)))
            });
            require(
                standard || native,
                &format!("{path}/match/tools/{index}"),
                "expected all tools, a standard tool, native:<adapter>:<name> or native:<adapter>:*",
            )?;
            require(
                !native || parsed.is_some_and(|(adapter, _)| adapters.contains(adapter)),
                &format!("{path}/match/tools/{index}"),
                "native tool selector requires an Adapter declared in spec.agents",
            )?;
        }
    }
    Ok(())
}
