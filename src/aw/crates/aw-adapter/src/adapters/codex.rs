//! Local Codex CLI hooks preserve native permissions and tool results.

mod installation;
mod preflight;

#[cfg(test)]
mod tests;

use crate::{
    adapter::{
        self, Adapter, HookEvent, HookOutput, LaunchContext, LaunchInput, LaunchPlan,
        NativeContext, PreparedLaunch,
    },
    Exit, InstallOptions, Result,
};
use aw_core::admission::{AdapterCapabilities as Capabilities, AdmittedStep, StepExecution};
use serde_json::{json, Value};
use std::{collections::BTreeMap, path::Path};

const EVENTS: &[&str] = &[
    "session.start",
    "input.submit",
    "tool.before",
    "tool.after",
    "turn.stop",
];

fn native_events() -> impl Iterator<Item = &'static str> {
    EVENTS
        .iter()
        .copied()
        .chain(["session.end", "compact.before"])
}

pub(crate) struct Codex;
pub(super) fn sdk_routes(source: &str) -> aw_core::routes::RouteOptions<'_> {
    aw_core::routes::RouteOptions {
        events: EVENTS,
        include_tool_selectors: true,
        skill_check: aw_core::routes::SkillCheck::Unsupported,
        ..super::sdk_tools::sdk_worker_observed(source)
    }
}

pub(super) fn approval_routes(source: &str) -> aw_core::routes::RouteOptions<'_> {
    aw_core::routes::RouteOptions {
        events: &[
            "session.start",
            "input.submit",
            "tool.before",
            "permission.request",
            "tool.after",
            "turn.stop",
        ],
        ..sdk_routes(source)
    }
}

pub(crate) fn bind_worker(
    routes: &mut aw_core::routes::PreparedRoutes,
    document: &Value,
    target: &str,
    steps: &[AdmittedStep],
) -> Result<()> {
    if steps
        .iter()
        .any(|step| matches!(step.execution, StepExecution::Native))
    {
        return Err("Codex AW chains accept boolean Hooks or Providers".into());
    }
    let argv: Vec<String> =
        serde_json::from_value(document["spec"]["agents"][target]["argv"].clone())?;
    let args: Vec<_> = argv.iter().map(String::as_str).collect();
    let (exe, setting) = match args.as_slice() {
        [exe, "app-server", "-c", setting]
        | [exe, "app-server", "--listen", "stdio://", "-c", setting]
        | [exe, "app-server", "--listen=stdio://", "-c", setting] => (*exe, *setting),
        _ => return Err("Codex gateway target requires a fixed local stdio provider".into()),
    };
    if !Path::new(exe).is_absolute()
        || !setting
            .strip_prefix("model_provider=\"")
            .and_then(|s| s.strip_suffix('"'))
            .is_some_and(preflight::provider_id)
    {
        return Err("invalid Codex gateway target executable or provider selector".into());
    }
    let event_required = document["spec"]["events"]["tool.before"]["required"] == true;
    let required = steps.iter().any(|step| {
        step.event == "tool.before"
            && (event_required || step.assurance.as_deref() == Some("enforce"))
    });
    routes.bind_native_launch(argv, required);
    Ok(())
}

pub(super) fn validate_sdk(capabilities: &Capabilities) -> Result<()> {
    let mut allowed = if capabilities.entrypoint == "gateway-approval-worker" {
        crate::deployment::codex_approval_sdk()
    } else {
        crate::deployment::codex_gateway_sdk()
    };
    if !capabilities.events.contains_key("input.submit") {
        allowed.events.remove("input.submit");
    }
    if capabilities.version != allowed.version
        || capabilities.post_permission
        || capabilities.events != allowed.events
        || capabilities.failure_actions != allowed.failure_actions
    {
        return Err("unsupported Codex gateway worker capabilities".into());
    }
    Ok(())
}

struct Prepared {
    input: LaunchInput,
    invocation: preflight::Invocation,
    version: String,
    direct_catalog: Option<Vec<u8>>,
}

impl Adapter for Codex {
    fn prepare(
        &self,
        mut input: LaunchInput,
        cancelled: &std::sync::atomic::AtomicBool,
    ) -> Result<Box<dyn PreparedLaunch>> {
        if !input.options.is_empty()
            || input.options.reloadable
            || input.options.resident_policy_reload
        {
            return Err(
                "Codex uses its existing native configuration, not launcher overrides".into(),
            );
        }
        let invocation = preflight::arguments(&input.command.args)?;
        if matches!(
            invocation.entrypoint,
            preflight::Entrypoint::AppServer | preflight::Entrypoint::Gateway(_)
        ) {
            // Codex consumes this before resolving persisted remote-control state.
            input.command.environment.insert(
                "CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED".into(),
                "1".into(),
            );
        }
        let version =
            adapter::Probe(cancelled).version_output(&input.command, &["--version".into()])?;
        let version = version
            .strip_prefix("codex-cli ")
            .ok_or_else(|| format!("unexpected Codex version output: {version:?}"))?;
        let version = crate::version::reported(version, "Codex CLI")?;
        if matches!(invocation.entrypoint, preflight::Entrypoint::Gateway(_))
            && version != "0.166.0"
        {
            return Err("Codex gateway stdio requires CLI 0.166.0".into());
        }
        let requirements =
            aw_config::requirements::project_document(&input.document, &input.target)
                .map_err(|_| "could not project native Hook requirements")?;
        let selected = |event: &str| requirements.iter().find(|route| route.event == event);
        if selected("session.end").is_some() && !invocation.session_end(&version) {
            return Err(
                "Codex session.end requires exec --ephemeral on CLI 0.163.0 or 0.166.0".into(),
            );
        }
        let observe = adapter::observation_enabled(&input.document, &input.target);
        let events: Vec<_> = native_events()
            .filter(|event| {
                (observe && !crate::callback::lifecycle(event))
                    || selected(event).is_some_and(|route| {
                        !route.steps.is_empty()
                            && (*event != "compact.before"
                                || invocation.pre_compact(&version)
                                || !route.best_effort_only())
                    })
            })
            .collect();
        let protects_results = selected("tool.after").is_some_and(|route| {
            route.steps.iter().any(|step| {
                step.effects.contains(&"replace_result") || step.on_error == "withhold_result"
            })
        });
        let direct_catalog = preflight::hooks(
            &input.command,
            &events,
            invocation.bypass_hook_trust,
            selected("tool.before").is_some_and(|route| route.required && !route.steps.is_empty()),
            protects_results,
            &version,
            cancelled,
        )?;
        Ok(Box::new(Prepared {
            input,
            invocation,
            direct_catalog,
            version,
        }))
    }

    fn normalize(&self, context: &NativeContext, event: &str, native: &Value) -> Result<Value> {
        let expected = match (event, native.get("raw_input_json")) {
            ("tool.before", Some(_)) => "ResponsesToolCall",
            ("permission.request", Some(_)) => "RequestApproval",
            _ => native_event(event)?,
        };
        if native["hook_event_name"] != expected || native["cwd"].as_str() != context.cwd.to_str() {
            return Err("Codex callback event or cwd does not match this launch".into());
        }
        if crate::callback::lifecycle(event) {
            let mut native = native.clone();
            if event == "turn.stop" {
                if native["stop_hook_active"] != false {
                    return Err("Codex requires an initial native Stop callback".into());
                }
                native["reason"] = json!("stop_requested");
            }
            return super::lifecycle::normalize(context, "codex", event, &native);
        }
        let identity = |key: &str| -> Result<&str> {
            native[key]
                .as_str()
                .filter(|s| !s.trim().is_empty() && s.len() <= 512)
                .ok_or_else(|| format!("Codex requires nonempty {key} up to 512 bytes").into())
        };
        if event == "input.submit" {
            return super::submission::normalize_turn(
                context, native, "codex", "prompt", "turn_id",
            );
        }
        let session = identity("session_id")?;
        let call = identity("tool_use_id")?;
        let tool = identity("tool_name")?;
        if !native["tool_input"].is_object() {
            return Err("Codex tool_input must be an object".into());
        }
        if event == "tool.after" && native.get("tool_response").is_none() {
            return Err("Codex tool.after requires tool_response".into());
        }
        let mut normalized = json!({"name":event,
            "agent":{"adapter":"codex","binding_id":context.target,"instance_id":context.instance_id},
            "session_id":session,
            "tool":{"name":tool,"native_name":tool,"call_id":call,"input":native["tool_input"],
                "result":native.get("tool_response").cloned().unwrap_or(Value::Null)},
            "native":native});
        if let Some(raw) = native.get("raw_input_json") {
            let input = &native["tool_input"];
            let text = raw.as_str().ok_or("invalid Codex input snapshot")?;
            if !matches!(event, "tool.before" | "permission.request")
                || !aw_provider::approval_input_matches(text, input)
                || !context.cwd.is_absolute()
            {
                return Err("invalid Codex approval snapshot".into());
            }
            let tool = &mut normalized["tool"];
            tool["raw_input_json"] = raw.clone();
            tool["cwd"] = native["cwd"].clone();
            if event == "permission.request" && native["tool_name"] == "Bash" {
                let command = native["command"]
                    .as_str()
                    .ok_or("missing Codex approval command")?;
                let argv = shlex::split(command).ok_or("invalid Codex approval command")?;
                if !matches!(argv.as_slice(), [shell, flag, script]
                    if matches!(shell.as_str(), "/bin/bash" | "/usr/bin/bash" | "/bin/sh" | "/usr/bin/sh" | "/bin/zsh" | "/usr/bin/zsh")
                        && matches!(flag.as_str(), "-lc" | "-c") && Some(script.as_str()) == input["cmd"].as_str())
                    || shlex::try_join(argv.iter().map(String::as_str)).as_deref() != Ok(command)
                {
                    return Err("Codex approval command differs from tool input".into());
                }
                tool["requested_permissions"] = json!({"commandExecution": [command]});
            }
            if let Some(reason) = native["reason"].as_str() {
                tool["reason"] = json!(reason);
            }
        }
        Ok(normalized)
    }

    fn reply(&self, blocked: bool) -> HookOutput {
        HookOutput {
            exit: Exit::Code(if blocked { 2 } else { 0 }),
            stdout: if blocked { vec![] } else { b"{}\n".to_vec() },
            stderr: if blocked {
                b"Blocked by AW policy\n".to_vec()
            } else {
                vec![]
            },
        }
    }

    fn install(
        &self,
        options: &InstallOptions,
        config: &aw_config::Configuration,
        cancelled: &std::sync::atomic::AtomicBool,
    ) -> Result<()> {
        if options.profile.is_some() {
            return Err("Codex installation uses CODEX_HOME, not a native profile".into());
        }
        let requirements = aw_config::requirements::project(config, &options.target)
            .map_err(|_| "could not project native Hook requirements")?;
        installation::install(&requirements, cancelled)
    }
}

impl PreparedLaunch for Prepared {
    fn capabilities(&self) -> Capabilities {
        let mut capabilities = adapter::catalog::CODEX
            .capabilities(&self.version, self.invocation.entrypoint.as_str());
        if self.invocation.pre_compact(&self.version) {
            capabilities
                .events
                .insert("compact.before".into(), vec!["observe".into()]);
        }
        if self.invocation.session_end(&self.version) {
            capabilities
                .events
                .insert("session.end".into(), vec!["observe".into()]);
        }
        capabilities
            .failure_actions
            .insert("tool.after".into(), vec!["withhold_result".into()]);
        capabilities
    }

    fn validate_steps(&self, steps: &[AdmittedStep]) -> Result<()> {
        if steps
            .iter()
            .any(|step| matches!(step.execution, StepExecution::Native))
        {
            return Err("Codex AW chains accept boolean Hooks or Providers; keep native Hooks in Codex configuration".into());
        }
        routes(&self.input, steps)?;
        Ok(())
    }

    fn configure(&mut self, context: &LaunchContext<'_>) -> Result<LaunchPlan> {
        let (events, chains) = routes(&self.input, context.steps)?;
        let config = context.files.write(
            "codex-chain.json",
            &serde_json::to_vec(&json!({
                "binding":context.binding_path,"chains":chains
            }))?,
        )?;
        let mut command = self.input.command.clone();
        if let Some(bytes) = &self.direct_catalog {
            let catalog = context.files.write("codex-models.json", bytes)?;
            // Codex resolves model metadata before a turn. Pin the inspected catalog
            // and both fallback feature flags across native configuration reloads.
            let index = usize::from(self.invocation.entrypoint != preflight::Entrypoint::Tui);
            command.args.splice(
                index..index,
                [
                    "-c".into(),
                    format!("model_catalog_json={}", serde_json::to_string(&catalog)?).into(),
                    "-c".into(),
                    "features.code_mode=false".into(),
                    "-c".into(),
                    "features.code_mode_only=false".into(),
                ],
            );
        }
        if self.invocation.entrypoint == preflight::Entrypoint::Tui {
            command.args.insert(0, "--no-daemon".into());
        }
        command
            .environment
            .insert("AW_CODEX_CONFIG".into(), config.into_os_string());
        if events.keys().any(|event| crate::callback::lifecycle(event)) {
            let path = context.files.write(
                "codex-lifecycle.py",
                include_bytes!("../../native/codex/lifecycle.py"),
            )?;
            command
                .environment
                .insert("AW_CODEX_LIFECYCLE".into(), path.into_os_string());
            command
                .environment
                .insert("AW_CODEX_BINARY".into(), context.executable.into());
        }
        let provider_environment = command.environment.clone();
        if let preflight::Entrypoint::Gateway(provider) = &self.invocation.entrypoint {
            let guard = context.files.write(
                "codex-stdio.py",
                include_bytes!("../../native/codex/stdio.py"),
            )?;
            let codex = std::mem::replace(&mut command.program, "python3".into());
            command.args.splice(
                0..0,
                [
                    "-I".into(),
                    guard.into_os_string(),
                    provider.into(),
                    codex.into_os_string(),
                ],
            );
        }
        Ok(LaunchPlan {
            command,
            provider_environment,
            events,
            readiness: None,
        })
    }
}

pub(super) fn native_event(event: &str) -> Result<&'static str> {
    match event {
        "session.start" => Ok("SessionStart"),
        "session.end" => Ok("SessionEnd"),
        "compact.before" => Ok("PreCompact"),
        "turn.stop" => Ok("Stop"),
        "input.submit" => Ok("UserPromptSubmit"),
        "tool.before" => Ok("PreToolUse"),
        "tool.after" => Ok("PostToolUse"),
        _ => Err("unsupported Codex Hook event".into()),
    }
}

pub(super) fn hook_command(executable: &Path, event: &str) -> Result<String> {
    native_event(event)?;
    if crate::callback::lifecycle(event) {
        return Ok(format!(
            r#"if [ -n "$AW_CODEX_LIFECYCLE" ]; then exec python3 -B "$AW_CODEX_LIFECYCLE" {event}; fi"#
        ));
    }
    let executable = executable.to_str().ok_or("non-UTF-8 AW executable")?;
    Ok(format!(
        "'{}' codex-hook --event {event}",
        executable.replace('\'', "'\"'\"'")
    ))
}

fn hook_timeout(event: &str) -> u64 {
    if event == "session.end" {
        3
    } else {
        60
    }
}

fn routes(
    input: &LaunchInput,
    steps: &[AdmittedStep],
) -> Result<(BTreeMap<String, HookEvent>, Value)> {
    let mut events = BTreeMap::new();
    let mut chains = json!({});
    for event in native_events() {
        let selected = adapter::native_steps(
            &input.document,
            steps,
            event,
            !crate::callback::lifecycle(event)
                && adapter::observation_enabled(&input.document, &input.target),
        );
        if selected.is_empty() {
            continue;
        }
        let spec = &input.document["spec"];
        let budget = spec["events"][event]
            .get("budget_ms")
            .unwrap_or(&spec["execution"]["default_event_budget_ms"])
            .as_f64()
            .filter(|value| {
                value.is_finite() && value.fract() == 0.0 && (1.0..=55000.0).contains(value)
            })
            .ok_or("Codex event budget must be an integer in 1..55000 ms")?
            as u64;
        if event == "session.end" && budget > 1000 {
            return Err("Codex SessionEnd requires an event budget of at most 1000 ms".into());
        }
        chains[event] = json!({"budget_ms":budget,"steps":selected.iter()
            .map(|s| {
                let mut hook = json!({"id":s.step_id,"on_error":s.on_error});
                if let Some(step) = steps.iter().find(|step| event == "tool.after" && step.event == event && step.step_id == s.step_id) {
                    hook["result_policy"] = json!(crate::reload::ResultPolicy::from(step));
                }
                hook
            }).collect::<Vec<_>>()});
        events.insert(
            event.into(),
            HookEvent {
                budget_ms: budget,
                replacement_step: selected
                    .iter()
                    .rfind(|step| step.replaces_result)
                    .map(|step| step.step_id.clone()),
                steps: selected
                    .into_iter()
                    .map(|s| (s.step_id, s.on_error))
                    .collect(),
            },
        );
    }
    Ok((events, chains))
}
