//! Qoder native command hooks; scheduling remains in the Agent.

use super::{
    adapter::{
        self, Adapter, HookEvent, HookOutput, LaunchContext, LaunchInput, LaunchPlan,
        NativeContext, PreparedLaunch,
    },
    read_file, Exit, Result,
};
use aw_core::admission::{AdapterCapabilities as Capabilities, AdmittedStep};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    ffi::OsString,
    path::{Path, PathBuf},
};

pub(super) struct Qoder {
    pub(super) startup: bool,
}
pub(crate) mod reload;

struct Prepared {
    input: LaunchInput,
    startup: bool,
    settings: Value,
    native: Vec<String>,
    version: String,
}

impl Adapter for Qoder {
    fn prepare(
        &self,
        input: LaunchInput,
        cancelled: &std::sync::atomic::AtomicBool,
    ) -> Result<Box<dyn PreparedLaunch>> {
        if input.options.profile.is_some() || input.options.state_dir.is_some() {
            return Err("Qoder supports only native settings".into());
        }
        let native = input
            .command
            .args
            .iter()
            .map(|arg| {
                arg.to_str()
                    .map(str::to_owned)
                    .ok_or("non-UTF-8 native argument")
            })
            .collect::<std::result::Result<Vec<_>, _>>()?;
        check_args(&native)?;
        let settings = settings(input.options.settings.as_ref())?;
        check_sources(&input.command.cwd, &settings, &input.command.environment)?;
        if input.options.reloadable {
            reload::check_sources(
                &input.command.cwd,
                &input.command.environment,
                &settings,
                input.document["spec"]["agents"][&input.target]["qoder"]["sequential"] == true,
            )?;
        }
        let probe = adapter::Probe(cancelled);
        let args = ["--version".into()];
        // A cold CLI can take more than five seconds alongside the starting worker.
        let version = if self.startup {
            probe.version_output_with_timeout(
                &input.command,
                &args,
                std::time::Duration::from_secs(10),
            )?
        } else {
            probe.version_output(&input.command, &args)?
        };
        if version.is_empty() || version.len() > 128 {
            return Err("Qoder CLI version probe output must contain 1..128 bytes".into());
        }
        semver::Version::parse(&version).map_err(|error| {
            format!("could not parse Qoder CLI --version output; expected a bare SemVer such as 1.1.64, got {version:?}: {error}")
        })?;
        Ok(Box::new(Prepared {
            startup: self.startup,
            input,
            settings,
            native,
            version,
        }))
    }

    fn normalize(&self, binding: &NativeContext, event: &str, native: &Value) -> Result<Value> {
        normalize(binding, event, native)
    }

    fn reply(&self, blocked: bool) -> HookOutput {
        HookOutput {
            exit: Exit::Code(if blocked { 2 } else { 0 }),
            stdout: if blocked { vec![] } else { b"{}".to_vec() },
            stderr: if blocked {
                b"Tool blocked by AW policy\n".to_vec()
            } else {
                vec![]
            },
        }
    }
}

impl PreparedLaunch for Prepared {
    fn capabilities(&self) -> Capabilities {
        capabilities(
            &self.native,
            &self.version,
            self.startup,
            self.input.options.reloadable,
        )
    }

    fn validate_steps(&self, steps: &[AdmittedStep]) -> Result<()> {
        if self.input.options.reloadable {
            crate::reload::validate(
                &self.input.document,
                &self.input.target,
                &self.capabilities(),
            )?;
        }
        generate(
            self.settings.clone(),
            &self.input.document,
            &self.input.target,
            steps,
            Path::new("/aw"),
            Path::new("/binding.json"),
        )?;
        Ok(())
    }

    fn attachment(
        &mut self,
        context: &LaunchContext<'_>,
    ) -> Result<crate::attachment::Registration> {
        if self.capabilities().entrypoint != "tui" {
            return Err(
                "running Qoder attachment requires the TUI; prepare startup Hooks for print mode"
                    .into(),
            );
        }
        crate::reload::supported(&self.capabilities())?;
        let home = self
            .input
            .command
            .environment
            .get(std::ffi::OsStr::new("HOME"))
            .ok_or("native HOME is required")?;
        let settings = PathBuf::from(home).join(".qoder/settings.json");
        let (groups, _) = reload::generate(
            json!({}),
            context.executable,
            context.binding_path,
            self.input.document["spec"]["agents"][&self.input.target]["qoder"]
                .get("sequential")
                .and_then(Value::as_bool),
        )?;
        crate::attachment::Registration::qoder(settings, groups, context)
    }

    fn configure(&mut self, context: &LaunchContext<'_>) -> Result<LaunchPlan> {
        let (settings, events) = if self.input.options.reloadable {
            reload::generate(
                self.settings.clone(),
                context.executable,
                context.binding_path,
                self.input.document["spec"]["agents"][&self.input.target]["qoder"]
                    .get("sequential")
                    .and_then(Value::as_bool),
            )?
        } else {
            generate(
                self.settings.clone(),
                &self.input.document,
                &self.input.target,
                context.steps,
                context.executable,
                context.binding_path,
            )?
        };
        let path = context
            .files
            .write("settings.json", &serde_json::to_vec(&settings)?)?;
        let mut command = self.input.command.clone();
        command.args = vec![OsString::from("--settings"), path.into_os_string()];
        command.args.extend(self.native.iter().map(OsString::from));
        let mut environment = command.environment.clone();
        for name in ["QODER_PROJECT_DIR", "CLAUDE_PROJECT_DIR"] {
            environment.insert(
                name.into(),
                command
                    .cwd
                    .to_str()
                    .ok_or("non-UTF-8 working directory")?
                    .into(),
            );
        }
        let source = if environment
            .get(std::ffi::OsStr::new("QODER_WORK_INTEGRATION_MODE"))
            .is_some_and(|v| v == "1")
        {
            "qoderwork"
        } else {
            "cli"
        };
        let version = environment
            .get(std::ffi::OsStr::new("QODER_CLIENT_VERSION"))
            .filter(|v| !v.is_empty())
            .cloned()
            .unwrap_or_else(|| self.version.clone().into());
        environment.insert("QODER_HOOK_SOURCE".into(), source.into());
        environment.insert("QODER_HOOK_VERSION".into(), version);
        environment.insert("QODER_SITE".into(), "GLOBAL".into());
        Ok(LaunchPlan {
            command,
            provider_environment: environment,
            events,
            readiness: None,
        })
    }
}

fn capabilities(args: &[String], version: &str, startup: bool, reloadable: bool) -> Capabilities {
    let entrypoint = if args
        .iter()
        .take_while(|arg| arg.as_str() != "--")
        .any(|arg| matches!(arg.as_str(), "-p" | "--print"))
    {
        "print"
    } else {
        "tui"
    };
    let mut capabilities = super::adapter::catalog::QODER.capabilities(version, entrypoint);
    if !startup && !reloadable && entrypoint == "tui" && matches!(version, "1.1.64" | "1.1.91") {
        capabilities
            .events
            .insert("compact.before".into(), vec!["observe".into()]);
    }
    if reloadable && !startup {
        capabilities.events.remove("session.start");
        capabilities.events.remove("session.end");
    }
    capabilities
}

pub(super) fn check_args(args: &[String]) -> Result<()> {
    for (index, arg) in args.iter().enumerate() {
        if arg == "--" {
            break;
        }
        let mut parts = arg.splitn(2, '=');
        let name = parts.next().unwrap_or(arg);
        if name == "--resume" {
            let id = parts
                .next()
                .or_else(|| args.get(index + 1).map(String::as_str));
            if id.is_none_or(|id| id.trim().is_empty() || id.starts_with('-')) {
                return Err("Qoder --resume requires an explicit session ID".into());
            }
        }
        if matches!(
            name,
            "--settings"
                | "--setting-sources"
                | "--headless-fast-hooks"
                | "--bare"
                | "--cwd"
                | "-w"
                | "--worktree"
                | "--remote"
                | "--remote-session"
                | "--teleport"
                | "--remote-control"
                | "remote-control"
                | "--config-dir"
                | "-r"
                | "--continue"
                | "-c"
        ) || (arg.starts_with('-') && !arg.starts_with("--") && arg.len() > 2)
        {
            return Err(format!("Qoder option {name} is not supported by this launcher; use --native-settings for flag settings").into());
        }
    }
    Ok(())
}

pub(super) fn enabled(settings: &Value) -> Result<()> {
    if !settings.is_object() {
        return Err("Qoder settings must be a JSON object".into());
    }
    if settings["disableAllHooks"] == true
        || settings["hooksConfig"]["enabled"] == false
        || settings["hooksConfig"]["headlessFastMode"] == true
    {
        return Err("Qoder settings disable native hooks".into());
    }
    Ok(())
}

pub(super) fn settings(path: Option<&String>) -> Result<Value> {
    let value = match path {
        Some(path) => serde_json::from_slice(&read_file(path, 1024 * 1024)?)?,
        None => json!({}),
    };
    enabled(&value)?;
    Ok(value)
}

pub(super) fn check_sources(
    cwd: &Path,
    flags: &Value,
    environment: &BTreeMap<OsString, OsString>,
) -> Result<()> {
    if environment
        .get(std::ffi::OsStr::new("QODER_HEADLESS_FAST_HOOKS"))
        .is_some_and(|v| {
            matches!(
                v.to_string_lossy().trim().to_ascii_lowercase().as_str(),
                "1" | "true" | "yes" | "on"
            )
        })
    {
        return Err("QODER_HEADLESS_FAST_HOOKS disables native hooks".into());
    }
    for name in ["QODER_CONFIG_DIR_NAME", "QODERCN_CONFIG_DIR_NAME"] {
        if environment.contains_key(std::ffi::OsStr::new(name)) {
            return Err(format!("custom {name} is not supported by this adapter").into());
        }
    }
    if environment
        .get(std::ffi::OsStr::new("QODERCLI_SITE"))
        .is_some_and(|v| v == "cn")
    {
        return Err("QODERCLI_SITE=cn requires a separately verified adapter".into());
    }
    let home = environment
        .get(std::ffi::OsStr::new("HOME"))
        .ok_or("HOME is required to inspect native Qoder settings")?;
    for path in [
        PathBuf::from(home).join(".qoder/settings.json"),
        cwd.join(".qoder/settings.json"),
        cwd.join(".qoder/settings.local.json"),
    ] {
        match std::fs::symlink_metadata(&path) {
            Ok(_) => enabled(&serde_json::from_slice::<Value>(&read_file(
                path,
                1024 * 1024,
            )?)?)?,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
    }
    enabled(flags)
}

pub(super) fn event_name(event: &str) -> Result<&'static str> {
    match event {
        "session.start" => Ok("SessionStart"),
        "session.end" => Ok("SessionEnd"),
        "compact.before" => Ok("PreCompact"),
        "input.submit" => Ok("UserPromptSubmit"),
        "tool.before" => Ok("PreToolUse"),
        "tool.after" => Ok("PostToolUse"),
        _ => Err("unsupported native event".into()),
    }
}

pub(super) fn generate(
    mut settings: Value,
    document: &Value,
    target: &str,
    steps: &[AdmittedStep],
    executable: &Path,
    binding_path: &Path,
) -> Result<(Value, BTreeMap<String, HookEvent>)> {
    let mut events = BTreeMap::new();
    let spec = &document["spec"];
    let hooks = settings
        .as_object_mut()
        .ok_or("invalid settings")?
        .entry("hooks")
        .or_insert_with(|| json!({}))
        .as_object_mut()
        .ok_or("Qoder hooks must be an object")?;
    for name in [
        "session.start",
        "input.submit",
        "tool.before",
        "tool.after",
        "session.end",
        "compact.before",
    ] {
        let observe = matches!(name, "tool.before" | "tool.after")
            && adapter::observation_enabled(document, target);
        let selected = adapter::native_steps(document, steps, name, observe);
        if selected.is_empty() {
            continue;
        }
        let budget = spec["events"][name]
            .get("budget_ms")
            .unwrap_or(&spec["execution"]["default_event_budget_ms"])
            .as_f64()
            .map(|value| value as u64)
            .ok_or("invalid event budget")?;
        if !(1..=55000).contains(&budget) {
            return Err("native launcher event budgets must be 1..55000 ms".into());
        }
        let command = |step: &str, action: &str| {
            json!({
                "type": "command", "command": executable,
                "args": ["hook", "--adapter", "qoder", "--binding", binding_path, "--event", name,
                         "--step", step, "--on-error", action],
                "timeout": budget.div_ceil(1000) + 4,
            })
        };
        let commands: Vec<_> = if name == "compact.before" {
            // One native invocation owns the operation ID across all observers.
            vec![command(crate::reload::DISPATCH, "report")]
        } else {
            selected
                .iter()
                .map(|step| command(&step.step_id, &step.on_error))
                .collect()
        };
        // Selector misses still require event validation and their configured failure audit.
        let mut group = json!({"hooks": commands});
        if name == "session.start" {
            group["matcher"] = json!("startup|resume|clear|new");
        } else if name != "session.end" {
            group["matcher"] = json!("*");
        }
        if let Some(sequential) = spec["agents"][target]["qoder"].get("sequential") {
            group["sequential"] = sequential.clone();
        }
        let native_events: &[&str] = if name == "tool.after" {
            &["PostToolUse", "PostToolUseFailure"]
        } else {
            &[event_name(name)?]
        };
        for native in native_events {
            hooks
                .entry(*native)
                .or_insert_with(|| json!([]))
                .as_array_mut()
                .ok_or("Qoder event hooks must be arrays")?
                .push(group.clone());
        }
        events.insert(
            name.into(),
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
    Ok((settings, events))
}

pub(super) fn normalize(binding: &NativeContext, name: &str, native: &Value) -> Result<Value> {
    let failure = name == "tool.after" && native["hook_event_name"] == "PostToolUseFailure";
    if (!failure && native["hook_event_name"] != event_name(name)?)
        || native["cwd"].as_str() != binding.cwd.to_str()
    {
        return Err("Qoder callback event or working directory does not match the binding".into());
    }
    if matches!(name, "session.start" | "session.end" | "compact.before") {
        if name == "session.start" && native["source"] == "compact" {
            return Err("Qoder compaction does not start a session".into());
        }
        return crate::adapters::lifecycle::normalize(binding, "qoder", name, native);
    }
    if name == "input.submit" {
        return crate::adapters::submission::normalize_turn(
            binding,
            native,
            "qoder",
            "prompt",
            "request_set_id",
        );
    }
    let identifier = |key: &str| -> Result<&str> {
        native[key]
            .as_str()
            .filter(|v| !v.trim().is_empty() && v.len() <= 512)
            .ok_or_else(|| {
                format!("Qoder callback requires nonempty {key} (up to 512 bytes)").into()
            })
    };
    let session = identifier("session_id")?;
    let call = identifier("tool_use_id")?;
    let tool = identifier("tool_name")?;
    if native.get("tool_input").is_none() {
        return Err("Qoder callback has no tool_input".into());
    }
    let result = if failure {
        if !native["error"].is_string() {
            return Err("Qoder failure callback requires error".into());
        }
        json!({"is_error":true,"error":native["error"],"is_interrupt":native["is_interrupt"]})
    } else {
        native.get("tool_response").cloned().unwrap_or(Value::Null)
    };
    Ok(json!({
        "name": name,
        "agent": {"adapter": "qoder", "binding_id": binding.target, "instance_id": binding.instance_id},
        "session_id": session,
        "tool": {"name": tool, "native_name": tool, "call_id": call,
                 "input": native["tool_input"], "result": result},
        "native": native,
    }))
}

#[cfg(test)]
mod tests;
