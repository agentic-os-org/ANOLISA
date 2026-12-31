//! Local Hermes chat uses an explicitly installed native plugin in the selected profile.

mod install;
mod preflight;
mod sdk;
pub(super) use sdk::{sdk_routes, validate_sdk};

#[cfg(test)]
use preflight::python_entrypoint;
use preflight::{callback_timeout, check_submission_args, checked_profile_command, python_args};
#[cfg(test)]
mod tests;

use super::super::{
    adapter::{
        self, Adapter, HookEvent, HookOutput, LaunchContext, LaunchInput, LaunchPlan,
        NativeContext, PreparedLaunch, Readiness,
    },
    read_file, Exit, Result,
};
use aw_core::admission::{AdapterCapabilities as Capabilities, AdmittedStep};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{collections::BTreeMap, ffi::OsString, path::PathBuf, time::Duration};

pub(crate) struct Hermes;

const VERIFIED_GATEWAY: &str = "3b421578588243f920886e6fe79a6faa87ea026e";

const COMPACT: &str = "compact.before";
const NATIVE_EVENTS: [&str; 7] = [
    "session.start",
    "input.submit",
    "tool.before",
    "tool.after",
    "turn.stop",
    COMPACT,
    "session.end",
];

struct Prepared {
    input: LaunchInput,
    profile: PathBuf,
    python: PathBuf,
    callback_timeout: f64,
    revision: String,
    gateway: bool,
}

/// Prepare a verified running Gateway without executing the Hermes CLI again.
pub fn prepare_gateway(
    mut input: LaunchInput,
    owner_executable: &std::path::Path,
    revision: &str,
    callback_timeout: f64,
) -> Result<Box<dyn PreparedLaunch>> {
    if revision != VERIFIED_GATEWAY || !callback_timeout.is_finite() || callback_timeout < 0.0 {
        return Err("unsupported Hermes Gateway revision or callback timeout".into());
    }
    if input.options.settings.is_some() || input.options.state_dir.is_some() {
        return Err("Hermes Gateway requires a native profile".into());
    }
    let profile =
        install::profile(input.options.profile.as_ref().ok_or(
            "Hermes Gateway requires --native-profile pointing to its installed profile",
        )?)?;
    install::installed(&profile)?;
    check_args(&input.command.args)?;
    let python = preflight::python_entrypoint(&mut input.command)?;
    if python.canonicalize()? != owner_executable {
        return Err("Hermes Gateway owner does not use the configured interpreter".into());
    }
    Ok(Box::new(Prepared {
        input,
        profile,
        python,
        callback_timeout,
        revision: revision.into(),
        gateway: true,
    }))
}

impl Adapter for Hermes {
    fn prepare(
        &self,
        mut input: LaunchInput,
        cancelled: &std::sync::atomic::AtomicBool,
    ) -> Result<Box<dyn PreparedLaunch>> {
        if input.options.settings.is_some() || input.options.state_dir.is_some() {
            return Err(
                "Hermes uses --native-profile; it has no temporary settings overlay".into(),
            );
        }
        let profile = install::profile(input.options.profile.as_ref().ok_or(
            "Hermes requires --native-profile pointing to an existing installed profile",
        )?)?;
        check_args(&input.command.args)?;
        install::installed(&profile).map_err(|error| {
            format!(
                "{error}; run aw connect --config FILE --agent {} --native-profile {}",
                input.target,
                profile.display()
            )
        })?;
        let (selector, python, cache, revision) =
            checked_profile_command(&mut input.command, &profile, cancelled)?;
        let timeout =
            callback_timeout(&input.command, &python, &selector, cache.path(), cancelled)?;
        cache.close()?;
        input.command.args.insert(1, "--cli".into());
        input
            .command
            .args
            .splice(0..0, ["--profile".into(), selector]);
        Ok(Box::new(Prepared {
            input,
            profile,
            python,
            callback_timeout: timeout,
            revision,
            gateway: false,
        }))
    }

    fn normalize(&self, binding: &NativeContext, event: &str, native: &Value) -> Result<Value> {
        let workspace = if native.get("raw_input_json").is_some() {
            &native["workspace"]
        } else {
            &native["cwd"]
        };
        if (native["hook_event_name"] != event_name(event)?
            && !(event == "tool.after" && native["hook_event_name"] == "transform_tool_result"))
            || workspace.as_str() != binding.cwd.to_str()
        {
            return Err(
                "Hermes callback event or working directory differs from its binding".into(),
            );
        }
        if crate::callback::lifecycle(event) {
            return super::lifecycle::normalize(binding, "hermes", event, native);
        }
        if event == "input.submit" {
            return super::submission::normalize(binding, native, "hermes", "input_text");
        }
        let session = identifier(&native["session_id"], "session_id")?;
        let call = identifier(&native["extra"]["tool_call_id"], "extra.tool_call_id")?;
        let request = identifier(&native["extra"]["api_request_id"], "extra.api_request_id")?;
        // Hermes only deduplicates model call IDs within one API request.
        let call = format!(
            "hermes:{:x}",
            Sha256::digest(serde_json::to_vec(&(request, call))?)
        );
        let tool = identifier(&native["tool_name"], "tool_name")?;
        if !native["tool_input"].is_object() {
            return Err("Hermes callback requires a tool_input object".into());
        }
        let mut input = native["tool_input"].clone();
        let mut native = native.clone();
        if tool == "skill_view" {
            input["skill"] = input["name"].clone();
            native["aw_skill"] = native["extra"]["aw_skill"].clone();
        }
        // Observation and replacement must retain the same result correlation.
        let result = if event == "tool.after" {
            crate::projection::decoded_result("hermes", &native)
        } else {
            native["extra"]["result"].clone()
        };
        let mut normalized = json!({
            "name": event,
            "agent": {"adapter": "hermes", "binding_id": binding.target,
                      "instance_id": binding.instance_id},
            "session_id": session,
            "tool": {"name": tool, "native_name": tool, "call_id": call,
                     "input": input, "result": result},
            "native": native,
        });
        sdk::approval_fields(&mut normalized, event, tool, &native)?;
        Ok(normalized)
    }

    fn reply(&self, blocked: bool) -> HookOutput {
        HookOutput {
            exit: Exit::Code(if blocked { 2 } else { 0 }),
            stdout: if blocked {
                br#"{"action":"block","message":"Tool blocked by AW policy"}"#.to_vec()
            } else {
                b"{}".to_vec()
            },
            stderr: Vec::new(),
        }
    }

    fn install(
        &self,
        options: &crate::InstallOptions,
        config: &aw_config::Configuration,
        cancelled: &std::sync::atomic::AtomicBool,
    ) -> Result<()> {
        let profile = install::profile(
            options
                .profile
                .as_deref()
                .ok_or("missing --native-profile")?,
        )?;
        let argv = config.as_value()["spec"]["agents"][&options.target]["argv"]
            .as_array()
            .ok_or("Hermes Agent argv missing")?;
        let program = argv[0]
            .as_str()
            .ok_or("Hermes executable missing from Agent argv")?;
        let native = argv[1..]
            .iter()
            .map(|arg| {
                arg.as_str()
                    .map(OsString::from)
                    .ok_or_else(|| "invalid Hermes Agent argument".into())
            })
            .collect::<Result<Vec<_>>>()?;
        // A bare executable lets aw run supply chat after --.
        if !native.is_empty() {
            check_args(&native)?;
        }
        let mut command = aw_exec::CommandSpec {
            program: program.into(),
            args: native,
            cwd: std::env::current_dir()?.canonicalize()?,
            environment: std::env::vars_os().collect(),
        };
        let (selector, python, cache, _) =
            checked_profile_command(&mut command, &profile, cancelled)?;
        let backup = install::install(
            &profile,
            cancelled,
            |names| {
                let mut probe = command.clone();
                probe.program = python.as_os_str().into();
                let script = r#"import json, sys
result = sys.argv[-1]
selector, plugin, names = sys.argv[1], sys.argv[2], json.load(sys.stdin)
sys.argv = ['hermes', '--profile', selector, 'config', 'show']
from hermes_cli import main
from hermes_cli.config import _expand_env_vars
with open(result, 'w', encoding='utf-8') as stream:
    json.dump([[index for index, name in enumerate(selection)
        if _expand_env_vars(name) == plugin] for selection in names], stream)
"#;
                probe.args = python_args(
                    cache.path(),
                    &[
                        "-P".into(),
                        "-c".into(),
                        script.into(),
                        selector.clone(),
                        install::PLUGIN.into(),
                    ],
                );
                let (output, bytes) = adapter::Probe(cancelled).run_python(
                    probe,
                    &serde_json::to_vec(names)?,
                    aw_exec::Limits {
                        input_bytes: 4 * 1024 * 1024,
                        stdout_bytes: 4 * 1024 * 1024,
                        stderr_bytes: 4096,
                    },
                    std::time::Instant::now() + Duration::from_secs(30),
                    aw_exec::CleanupMode::Immediate,
                )?;
                if !output.status.success() {
                    return Err("Hermes native plugin selection expansion failed".into());
                }
                Ok(serde_json::from_slice(&bytes)?)
            },
            |candidate, field, names| {
                let mut writer = command.clone();
                writer.program = python.as_os_str().into();
                // Native config set mutates aliased lists in place. Copy the target
                // mapping and replace only the selected list through its YAML editor.
                let script = r#"import json, sys
from pathlib import Path
from utils import _roundtrip_load, _roundtrip_dump
path = Path(sys.argv[1]) / 'config.yaml'
selector, field, names = sys.argv[2], sys.argv[3], json.load(sys.stdin)
sys.argv = ['hermes', '--profile', selector, 'config', 'set', field, json.dumps(names)]
# Resolve management from the selected profile; only the YAML edit targets staging.
from hermes_cli import main
from hermes_cli.config import is_managed, managed_error, _exit_if_key_managed
if is_managed():
    managed_error('set configuration values')
    raise SystemExit(1)
_exit_if_key_managed(field, 'set')
yaml, config = _roundtrip_load(path)
plugins = config.get('plugins')
plugins = plugins.copy() if plugins is not None else yaml.load('{}')
plugins.yaml_set_anchor(None)
plugins[field.split('.')[1]] = names
config['plugins'] = plugins
_roundtrip_dump(path, yaml, config)
"#;
                writer.args = python_args(
                    cache.path(),
                    &[
                        "-P".into(),
                        "-c".into(),
                        script.into(),
                        candidate.as_os_str().into(),
                        selector.clone(),
                        field.into(),
                    ],
                );
                let output = aw_exec::run(
                    &writer,
                    &serde_json::to_vec(names)?,
                    aw_exec::Limits {
                        input_bytes: 4 * 1024 * 1024,
                        stdout_bytes: 16384,
                        stderr_bytes: 16384,
                    },
                    std::time::Instant::now() + Duration::from_secs(30),
                    cancelled,
                )?;
                if !output.status.success() {
                    return Err(format!(
                    "Hermes native config writer failed for {field}; original profile is unchanged"
                )
                    .into());
                }
                Ok(())
            },
        )?;
        installed_output(&profile, backup.as_deref(), &mut std::io::stdout().lock())?;
        cache.close().map_err(|error| {
            format!("Hermes plugin installed, but Python cache cleanup failed: {error}")
        })?;
        Ok(())
    }
}

fn installed_output(
    profile: &std::path::Path,
    backup: Option<&std::path::Path>,
    writer: &mut impl std::io::Write,
) -> Result<()> {
    let state = json!({"adapter":"hermes", "profile":profile,
        "plugin":install::PLUGIN, "displaced":backup.map(install::displaced),
        "backup":backup, "status":"installed"});
    writeln!(writer, "{state}").map_err(|error| {
        format!("Hermes plugin installed, but installed-state output failed: {error}; recovery: {state}").into()
    })
}

impl PreparedLaunch for Prepared {
    fn capabilities(&self) -> Capabilities {
        let entrypoint = if self.gateway { "gateway" } else { "chat" };
        let mut capabilities =
            super::super::adapter::catalog::HERMES.capabilities(&self.revision, entrypoint);
        if self.revision == VERIFIED_GATEWAY {
            capabilities
                .failure_actions
                .insert("tool.after".into(), vec!["withhold_result".into()]);
        }
        if self.gateway || self.revision != VERIFIED_GATEWAY || self.input.options.reloadable {
            capabilities.events.remove(COMPACT);
        }
        if self.gateway {
            capabilities.events.remove("input.submit");
        }
        if self.input.options.reloadable {
            let requirements =
                aw_config::requirements::project_document(&self.input.document, &self.input.target);
            capabilities.events.retain(|event, _| {
                !crate::callback::lifecycle(event)
                    || (self.gateway
                        && requirements
                            .as_ref()
                            .is_ok_and(|entries| entries.iter().any(|entry| entry.event == event)))
            });
        }
        capabilities
    }

    fn validate_steps(&self, steps: &[AdmittedStep]) -> Result<()> {
        if self.input.options.reloadable {
            crate::reload::validate(
                &self.input.document,
                &self.input.target,
                &self.capabilities(),
            )?;
            if self.callback_timeout > 0.0 && self.callback_timeout < 60.0 {
                return Err(
                    "Hermes native policy updates require plugins.hook_callback_timeout of at least 60 seconds or zero (unlimited)"
                        .into(),
                );
            }
        }
        for event in NATIVE_EVENTS {
            if !self.native_steps(steps, event).is_empty() {
                if event == "input.submit" {
                    check_submission_args(&self.input.command.args)?;
                    continue;
                }
                let budget = self.budget(event)?;
                if self.callback_timeout > 0.0
                    && (budget.div_ceil(1000) + 4) as f64 > self.callback_timeout
                {
                    return Err("Hermes event budget plus cleanup exceeds native plugins.hook_callback_timeout".into());
                }
            }
        }
        Ok(())
    }

    fn configure(&mut self, context: &LaunchContext<'_>) -> Result<LaunchPlan> {
        let mut events = BTreeMap::new();
        let mut hooks = Vec::new();
        let mut submissions = Vec::new();
        let document = &self.input.document;
        for event in NATIVE_EVENTS {
            let selected = self.native_steps(context.steps, event);
            if selected.is_empty() {
                continue;
            }
            let budget = self.budget(event)?;
            for step in &selected {
                let mut hook = json!({"event":event, "step":step.step_id,
                    "on_error":step.on_error, "timeout":budget.div_ceil(1000) + 4, "replace_result":false});
                if let Some(admitted) = context
                    .steps
                    .iter()
                    .find(|admitted| admitted.event == event && admitted.step_id == step.step_id)
                {
                    if let Some(assurance) = &admitted.assurance {
                        hook["assurance"] = json!(assurance);
                    }
                    if aw_core::routes::optional_tool_input(document, context.steps, event) {
                        hook["optional_tool_input"] = json!(true);
                    }
                    if matches!(event, "tool.before" | "tool.after") {
                        crate::reload::ResultPolicy::from(admitted).write_flat(&mut hook);
                    }
                    if event == "tool.before" && step.step_id == selected[0].step_id {
                        if let Some(shadow) =
                            aw_core::routes::shadow_tools(document, context.steps, admitted)
                        {
                            hook["shadow"] = shadow;
                        }
                        hook["observe"] =
                            json!(adapter::observation_enabled(document, &self.input.target));
                    }
                    if super::sdk_tools::checks_skill_tool(admitted, "hermes", "skill_view") {
                        hook["skill_check"] = json!(true);
                    }
                }
                let callbacks = if event == "input.submit" {
                    &mut submissions
                } else {
                    &mut hooks
                };
                callbacks.push(hook);
            }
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
                        .map(|step| (step.step_id.clone(), step.on_error.clone()))
                        .collect(),
                },
            );
        }
        let mut workspace_lifecycle = Vec::new();
        // Observers and a replacement must submit the same completion payload.
        let shared_result = events
            .get("tool.after")
            .is_some_and(|event| event.steps.len() > 1 && event.replacement_step.is_some());
        let final_result = self.revision == VERIFIED_GATEWAY
            && (shared_result
                || self.input.options.reloadable
                || hooks
                    .iter()
                    .any(|hook| hook["on_error"] == "withhold_result"));
        if self.input.options.reloadable {
            events = crate::reload::routes();
            for event in events.values_mut() {
                event.budget_ms = 55000;
            }
            if self.gateway {
                for event in self
                    .capabilities()
                    .events
                    .keys()
                    .filter(|e| crate::callback::lifecycle(e))
                {
                    workspace_lifecycle.push(event.clone());
                }
            }
            if !self.gateway && check_submission_args(&self.input.command.args).is_ok() {
                events.insert(
                    "input.submit".into(),
                    HookEvent {
                        budget_ms: 55000,
                        replacement_step: None,
                        steps: BTreeMap::from([(crate::reload::DISPATCH.into(), "block".into())]),
                    },
                );
                submissions = vec![
                    json!({"event":"input.submit", "step":crate::reload::DISPATCH,
                    "on_error":"block", "timeout":59}),
                ];
            }
            hooks = vec![
                json!({"event":"tool.before", "step":crate::reload::DISPATCH,
                    "on_error":"block", "timeout":59, "replace_result":false}),
                json!({"event":"tool.after", "step":crate::reload::DISPATCH,
                    "on_error":if final_result { "withhold_result" } else { "report" }, "timeout":59, "replace_result":true}),
            ];
        }
        let ready = context.files.directory().join("hermes-ready.json");
        let token = String::from_utf8(read_file("/proc/sys/kernel/random/uuid", 128)?)?
            .trim()
            .to_owned();
        let launch = json!({"schema":"aw-hermes/v1alpha1", "binary":context.executable.to_str().ok_or("Hermes AW executable path must be UTF-8")?,
            "binding":context.binding_path.to_str().ok_or("Hermes binding path must be UTF-8")?,
            "profile":self.profile.to_str().ok_or("Hermes profile path must be UTF-8")?,
            "cwd":self.input.command.cwd.to_str().ok_or("Hermes working directory must be UTF-8")?,
            "ready_path":ready.to_str().ok_or("Hermes launch directory must be UTF-8")?, "token":token, "hooks":hooks, "submissions":submissions, "revision":self.revision, "final_result":final_result, "reloadable":self.input.options.reloadable, "workspace_lifecycle":workspace_lifecycle});
        let path = context
            .files
            .write("hermes-launch.json", &serde_json::to_vec(&launch)?)?;
        let mut command = self.input.command.clone();
        context.files.write(
            "aw_skill.py",
            include_bytes!("../../native/hermes/aw_skill.py"),
        )?;
        context.files.write(
            "aw_reload.py",
            include_bytes!("../../native/hermes/aw_reload.py"),
        )?;
        let entrypoint = context.files.write(
            "hermes-entrypoint.py",
            include_bytes!("../../native/hermes/launch.py"),
        )?;
        command.args.splice(
            0..0,
            [
                entrypoint.into_os_string(),
                command.program.clone().into_os_string(),
            ],
        );
        command.args = python_args(&context.files.directory().join("pycache"), &command.args);
        command.program = self.python.as_os_str().into();
        command
            .environment
            .insert("AW_HERMES_LAUNCH".into(), path.into_os_string());
        let provider_environment = command.environment.clone();
        Ok(LaunchPlan {
            command,
            provider_environment,
            events,
            readiness: Some(Readiness {
                path: ready,
                token,
                adapter: "hermes".into(),
                hooks: hooks.iter().filter(|h| h["event"] != COMPACT).count(),
                timeout: Duration::from_secs(30),
            }),
        })
    }
}

impl Prepared {
    fn native_steps(&self, steps: &[AdmittedStep], event: &str) -> Vec<adapter::NativeStep> {
        adapter::native_steps(
            &self.input.document,
            steps,
            event,
            matches!(event, "tool.before" | "tool.after")
                && adapter::observation_enabled(&self.input.document, &self.input.target),
        )
    }

    fn budget(&self, event: &str) -> Result<u64> {
        let spec = &self.input.document["spec"];
        let budget = spec["events"][event]
            .get("budget_ms")
            .unwrap_or(&spec["execution"]["default_event_budget_ms"])
            .as_f64()
            .map(|value| value as u64)
            .ok_or("invalid Hermes event budget")?;
        if !(1..=55000).contains(&budget) {
            return Err("Hermes event budgets must be 1..55000 ms".into());
        }
        Ok(budget)
    }
}

fn identifier<'a>(value: &'a Value, label: &str) -> Result<&'a str> {
    value
        .as_str()
        .filter(|value| !value.trim().is_empty() && value.len() <= 512)
        .ok_or_else(|| {
            format!("Hermes callback requires nonempty {label} (up to 512 bytes)").into()
        })
}

fn event_name(event: &str) -> Result<&'static str> {
    match event {
        "session.start" => Ok("on_session_start"),
        COMPACT => Ok("summary_dispatch"),
        "turn.stop" => Ok("on_session_end"),
        "session.end" => Ok("on_session_finalize"),
        "input.submit" => Ok("AWInputSubmit"),
        "permission.request" => Ok("gateway_approval"),
        "tool.before" => Ok("pre_tool_call"),
        "tool.after" => Ok("post_tool_call"),
        _ => Err("unsupported Hermes hook event".into()),
    }
}

/// Retain the immutable native CLI mode when activating submission policy.
pub(crate) fn validate_reload_submission(document: &Value, target: &str) -> Result<()> {
    let args = document["spec"]["agents"][target]["argv"]
        .as_array()
        .ok_or("Hermes native argv missing")?
        .iter()
        .skip(1)
        .map(|value| {
            value
                .as_str()
                .map(OsString::from)
                .ok_or_else(|| "invalid Hermes native argv".into())
        })
        .collect::<Result<Vec<_>>>()?;
    check_submission_args(&args)
}

fn check_args(args: &[OsString]) -> Result<()> {
    if args.first().is_none_or(|arg| arg != "chat") {
        return Err("Hermes AW currently supports the local chat command only".into());
    }
    for arg in args.iter().skip(1) {
        if arg == "--" {
            break;
        }
        let arg = arg.to_str().ok_or("Hermes arguments must be UTF-8")?;
        let name = arg.split('=').next().unwrap_or(arg);
        if matches!(name, "--help" | "-h") {
            return Err(
                "Hermes chat help exits before hooks are ready; run hermes chat --help directly"
                    .into(),
            );
        }
        // Require complete supported options: argparse accepts abbreviations
        // such as --safe, which would otherwise disable installed plugins.
        if !matches!(
            name,
            "--query"
                | "-q"
                | "--query-file"
                | "--oneshot"
                | "--image"
                | "--model"
                | "-m"
                | "--toolsets"
                | "-t"
                | "--reasoning"
                | "--skills"
                | "-s"
                | "--provider"
                | "--verbose"
                | "-v"
                | "--quiet"
                | "-Q"
                | "--format"
                | "--accept-hooks"
                | "--checkpoints"
                | "--max-turns"
                | "--run-budget"
                | "--yolo"
                | "--pass-session-id"
                | "--ignore-rules"
                | "--source"
                | "--cli"
        ) && arg.starts_with('-')
        {
            return Err(format!(
                "Hermes option {name} is unsupported; use complete local chat options"
            )
            .into());
        }
    }
    Ok(())
}
