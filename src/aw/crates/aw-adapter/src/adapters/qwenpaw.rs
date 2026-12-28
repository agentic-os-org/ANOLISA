//! QwenPaw App middleware; the native runtime owns tool scheduling.

mod approvals;
mod probe;
pub(crate) use approvals::{approval_capabilities, approval_routes, validate_approvals};

use crate::{
    adapter::{
        Adapter, HookEvent, HookOutput, LaunchContext, LaunchInput, LaunchPlan, NativeContext,
        PreparedLaunch, Readiness,
    },
    read_file, Exit, Result,
};
use aw_core::admission::{AdapterCapabilities as Capabilities, AdmittedStep};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs::{self, DirBuilder, OpenOptions},
    io::Write,
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    path::PathBuf,
};

pub(crate) struct QwenPaw;

struct Prepared {
    input: LaunchInput,
    version: String,
    model_stack: bool,
    working: PathBuf,
    interpreter: Option<String>,
    plugin: Option<OwnedPlugin>,
}

struct OwnedPlugin {
    path: PathBuf,
    identity: (u64, u64),
    created_parent: bool,
    cleanup_on_drop: bool,
}

impl OwnedPlugin {
    fn create(working: &std::path::Path, id: &str) -> Result<Self> {
        let parent = working.join("plugins");
        let mut created_parent = false;
        match fs::symlink_metadata(&parent) {
            Ok(metadata) if metadata.is_dir() => {}
            Ok(_) => return Err("QwenPaw plugins path must be a directory, not a symlink".into()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                DirBuilder::new().mode(0o700).create(&parent)?;
                created_parent = true;
            }
            Err(error) => return Err(error.into()),
        }
        let path = parent.join(id);
        DirBuilder::new().mode(0o700).create(&path).map_err(|error| {
            format!("cannot install owned QwenPaw plugin {id} (existing entries are preserved): {error}")
        })?;
        let metadata = fs::symlink_metadata(&path)?;
        let owned = Self {
            path,
            identity: (metadata.dev(), metadata.ino()),
            created_parent,
            cleanup_on_drop: true,
        };
        let manifest = manifest(id)?;
        for (name, bytes) in [
            ("plugin.json", manifest.as_slice()),
            (
                "aw_skill.py",
                include_bytes!("../../native/qwenpaw/aw_skill.py").as_slice(),
            ),
            (
                "plugin.py",
                include_bytes!("../../native/qwenpaw/plugin.py").as_slice(),
            ),
            (
                "version.py",
                include_bytes!("../../native/qwenpaw/version.py").as_slice(),
            ),
            (
                "aw_model.py",
                include_bytes!("../../native/agentscope/aw_model.py").as_slice(),
            ),
            (
                "aw_submission.py",
                include_bytes!("../../native/qwenpaw/aw_submission.py").as_slice(),
            ),
            (
                "aw_private.py",
                include_bytes!("../../native/qwenpaw/aw_private.py").as_slice(),
            ),
            (
                "aw_resident.py",
                include_bytes!("../../native/qwenpaw/aw_resident.py").as_slice(),
            ),
            (
                "aw_mcp.py",
                include_bytes!("../../native/qwenpaw/aw_mcp.py").as_slice(),
            ),
            (
                "aw_native.py",
                include_bytes!("../../native/qwenpaw/aw_native.py").as_slice(),
            ),
            (
                "aw_scope.py",
                include_bytes!("../../native/claude-sdk/aw_scope.py").as_slice(),
            ),
        ] {
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(owned.path.join(name))?;
            file.write_all(bytes)?;
        }
        Ok(owned)
    }

    fn cleanup(&self) -> Result<()> {
        match fs::symlink_metadata(&self.path) {
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            Err(error) => return Err(error.into()),
            Ok(metadata)
                if metadata.is_dir() && (metadata.dev(), metadata.ino()) == self.identity => {}
            Ok(_) => {
                return Err("owned QwenPaw plugin directory was replaced; refusing cleanup".into())
            }
        }
        fs::remove_dir_all(&self.path)?;
        if self.created_parent {
            match fs::remove_dir(self.path.parent().ok_or("plugin has no parent")?) {
                Ok(()) => {}
                // Native or user plugins created meanwhile belong to their owners.
                Err(error) if error.kind() == std::io::ErrorKind::DirectoryNotEmpty => {}
                Err(error) => return Err(error.into()),
            }
        }
        Ok(())
    }
}

impl Drop for OwnedPlugin {
    fn drop(&mut self) {
        if self.cleanup_on_drop {
            let _ = self.cleanup();
        }
    }
}

impl Adapter for QwenPaw {
    fn validate_approval_scope(
        &self,
        requirements: &[aw_config::requirements::HookRequirement<'_>],
    ) -> Result<()> {
        let prompts = crate::deployment::prompt_counts("qwenpaw", requirements);
        if prompts.values().any(|count| *count > 1) {
            return Err("QwenPaw approval routes must select disjoint tools".into());
        }
        Ok(())
    }

    fn prepare(
        &self,
        input: LaunchInput,
        cancelled: &std::sync::atomic::AtomicBool,
    ) -> Result<Box<dyn PreparedLaunch>> {
        if !input.options.is_empty() {
            return Err(
                "QwenPaw uses QWENPAW_WORKING_DIR; native override flags are unsupported".into(),
            );
        }
        check_args(&input.command.args)?;
        let working = input
            .command
            .environment
            .get(std::ffi::OsStr::new("QWENPAW_WORKING_DIR"))
            .map(PathBuf::from)
            .ok_or("set QWENPAW_WORKING_DIR to an initialized native directory")?;
        if !working.is_absolute() || !working.is_dir() {
            return Err("QWENPAW_WORKING_DIR must be an existing absolute directory".into());
        }
        let working = working.canonicalize()?;
        // QwenPaw owns config.json parsing, defaults and live updates. The
        // launch adds a distinct plugin without interpreting user plugin settings.
        for name in ["QWENPAW_RUNTIME_ID", "QWENPAW_RUNTIME_PROVISIONER"] {
            if input
                .command
                .environment
                .get(std::ffi::OsStr::new(name))
                .is_some_and(|value| !value.is_empty())
            {
                return Err(
                    format!("{name} uses a separately managed runtime and is unsupported").into(),
                );
            }
        }
        let (output, interpreter, model_stack) = probe::inspect(&input.command, cancelled)?;
        let version = crate::version::reported(
            output
                .strip_prefix("QwenPaw, version ")
                .ok_or("QwenPaw --version must identify QwenPaw and its version")?,
            "QwenPaw",
        )?;
        Ok(Box::new(Prepared {
            input,
            version,
            model_stack,
            working,
            interpreter,
            plugin: None,
        }))
    }

    fn normalize(&self, binding: &NativeContext, event: &str, native: &Value) -> Result<Value> {
        normalize(binding, event, native)
    }

    fn reply(&self, blocked: bool) -> HookOutput {
        HookOutput {
            exit: Exit::Code(if blocked { 2 } else { 0 }),
            stdout: Vec::new(),
            stderr: if blocked {
                b"Tool blocked by AW policy\n".to_vec()
            } else {
                Vec::new()
            },
        }
    }
}

impl PreparedLaunch for Prepared {
    fn capabilities(&self) -> Capabilities {
        let mut capabilities =
            super::super::adapter::catalog::QWENPAW.capabilities(&self.version, "app");
        let pinned = !self.input.options.reloadable && self.version == "2.2.2.post1";
        if !pinned {
            capabilities.events.remove("compact.before");
        }
        if !pinned || !self.model_stack {
            capabilities.events.remove("model.before_request");
        }
        if self.input.options.reloadable {
            capabilities.events.remove("input.submit");
            capabilities.events.remove("turn.stop");
            capabilities.events.remove("session.start");
        }
        if !self.input.options.reloadable {
            capabilities
                .failure_actions
                .insert("tool.after".into(), vec!["withhold_result".into()]);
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
        }
        event_routes(&self.input.document, steps, true).map(|_| ())
    }

    fn configure(&mut self, context: &LaunchContext<'_>) -> Result<LaunchPlan> {
        if self.input.options.resident_policy_reload {
            let mut plan = self.configure_in(context, context.files.directory())?;
            let plugin = self.plugin.as_mut().ok_or("missing staged plugin")?;
            // The independent binding owns these assets until explicit release.
            plugin.cleanup_on_drop = false;
            plan.command.environment.insert(
                "AW_QWENPAW_PLUGIN".into(),
                plugin.path.clone().into_os_string(),
            );
            Ok(plan)
        } else {
            match (self.input.options.reloadable, self.interpreter.clone()) {
                (false, Some(interpreter)) => self.configure_managed(context, &interpreter),
                _ => self.configure_in(context, &self.working.clone()),
            }
        }
    }

    fn attachment(
        &mut self,
        context: &LaunchContext<'_>,
    ) -> Result<crate::attachment::Registration> {
        let plan = self.configure_in(context, context.files.directory())?;
        let descriptor: Value = serde_json::from_slice(&read_file(
            context.files.directory().join("qwenpaw-hooks.json"),
            1024 * 1024,
        )?)?;
        let source = self
            .plugin
            .as_ref()
            .ok_or("missing staged plugin")?
            .path
            .clone();
        let mut output = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(source.join("aw-attachment.json"))?;
        output.write_all(&serde_json::to_vec(&descriptor)?)?;
        output.sync_all()?;
        let args = &plan.command.args;
        let mut port = 8088;
        for (index, arg) in args.iter().enumerate() {
            if arg == "--port" {
                port = args
                    .get(index + 1)
                    .and_then(|arg| arg.to_str())
                    .ok_or("missing App port")?
                    .parse::<u16>()
                    .map_err(|_| "invalid App port")?;
            }
            if let Some(value) = arg.to_str().and_then(|arg| arg.strip_prefix("--port=")) {
                port = value.parse::<u16>().map_err(|_| "invalid App port")?;
            }
        }
        // The attachment directory now owns staging, including failed-cleanup
        // retries. Ordinary aw run retains Prepared's drop cleanup.
        self.plugin
            .as_mut()
            .ok_or("missing staged plugin")?
            .cleanup_on_drop = false;
        Ok(crate::attachment::Registration::Qwenpaw {
            profile: self.working.clone(),
            port,
            source,
            descriptor,
        })
    }

    fn finish(&mut self) -> Result<()> {
        if let Some(plugin) = self.plugin.as_ref() {
            plugin.cleanup()?;
        }
        self.plugin = None;
        Ok(())
    }
}

impl Prepared {
    fn configure_managed(
        &mut self,
        context: &LaunchContext<'_>,
        interpreter: &str,
    ) -> Result<LaunchPlan> {
        let mut plan = self.configure_in(context, context.files.directory())?;
        let plugin = self.plugin.as_ref().ok_or("missing staged plugin")?;
        context.files.write(
            "aw_paths.py",
            include_bytes!("../../native/qwenpaw/aw_paths.py"),
        )?;
        let launcher = context.files.write(
            "qwenpaw-launch.py",
            include_bytes!("../../native/qwenpaw/launch.py"),
        )?;
        let mut args = vec![
            launcher.into_os_string(),
            plan.command.program.into_os_string(),
            plugin.path.clone().into_os_string(),
        ];
        args.extend(plan.command.args);
        plan.command.program = interpreter.into();
        plan.command.args = args;
        Ok(plan)
    }

    fn configure_in(
        &mut self,
        context: &LaunchContext<'_>,
        plugin_root: &std::path::Path,
    ) -> Result<LaunchPlan> {
        let (events, hooks) = if self.input.options.reloadable {
            (crate::reload::routes(), Vec::new())
        } else {
            event_routes(&self.input.document, context.steps, true)?
        };
        let readiness = Readiness::for_hooks(
            context.files.directory().join("qwenpaw-ready.json"),
            "qwenpaw",
            hooks.len(),
        )?;
        let plugin_id = format!("aw-native-{}", readiness.token);
        let native = context.files.write(
            "qwenpaw-hooks.json",
            &serde_json::to_vec(&json!({
                "executable": context.executable, "binding": context.binding_path,
                "ready_path": readiness.path, "ready_token": readiness.token, "hooks": hooks,
                "plugin_id": plugin_id, "native_version": self.version,
                "reloadable":self.input.options.reloadable,
                "resident": !self.input.options.reloadable,
                "resident_policy_reload": !self.input.options.reloadable,
            }))?,
        )?;
        self.plugin = Some(OwnedPlugin::create(plugin_root, &plugin_id)?);
        let mut command = self.input.command.clone();
        command.environment.insert(
            "QWENPAW_WORKING_DIR".into(),
            self.working.clone().into_os_string(),
        );
        command
            .environment
            .insert("AW_NATIVE_CONFIG".into(), native.into_os_string());
        let provider_environment = command.environment.clone();
        Ok(LaunchPlan {
            command,
            provider_environment,
            events,
            readiness: Some(readiness),
        })
    }
}

/// Bind the bundled manifest to this installation without changing native settings.
pub(crate) fn manifest(id: &str) -> Result<Vec<u8>> {
    let mut manifest: Value =
        serde_json::from_slice(include_bytes!("../../native/qwenpaw/plugin.json"))?;
    manifest["id"] = json!(id);
    Ok(serde_json::to_vec(&manifest)?)
}

fn check_args(args: &[std::ffi::OsString]) -> Result<()> {
    if args.first().and_then(|value| value.to_str()) != Some("app") {
        return Err(
            "QwenPaw supports the app/API entrypoint only; ACP and TUI omit external plugins"
                .into(),
        );
    }
    let mut args = args[1..].iter();
    while let Some(argument) = args.next() {
        let argument = argument.to_str().ok_or("non-UTF-8 QwenPaw argument")?;
        let (name, attached) = argument
            .split_once('=')
            .map_or((argument, None), |(name, value)| (name, Some(value)));
        if !matches!(
            name,
            "--host" | "--port" | "--log-level" | "--hide-access-paths"
        ) {
            return Err(format!("unsupported QwenPaw app option: {name}").into());
        }
        if attached.is_none() {
            args.next().ok_or("QwenPaw app option requires a value")?;
        }
    }
    Ok(())
}

pub(crate) const fn route_options(observe: bool) -> aw_core::routes::RouteOptions<'static> {
    // After wrappers are outermost, so they also observe an inner before denial.
    aw_core::routes::RouteOptions {
        events: &[
            "tool.after",
            "tool.before",
            "session.start",
            "input.submit",
            "model.before_request",
            "turn.stop",
            "compact.before",
        ],
        observe_events: if observe {
            aw_core::routes::OBSERVED_TOOL_EVENTS
        } else {
            &[]
        },
        event_filter: aw_core::routes::EventFilter::All,
        max_budget_ms: aw_core::routes::DEFAULT_MAX_BUDGET_MS,
        reverse_on_result_replacement: true,
        include_replace_result: true,
        include_replace_input: false,
        include_tool_selectors: true,
        skill_check: aw_core::routes::SkillCheck::Tool {
            source_id: "qwenpaw",
            tool_name: "Skill",
        },
    }
}

pub(crate) fn event_routes(
    document: &Value,
    steps: &[AdmittedStep],
    observe: bool,
) -> Result<(BTreeMap<String, HookEvent>, Vec<Value>)> {
    let prepared =
        aw_core::routes::compile(document, steps, &route_options(observe)).map_err(|error| {
            super::sdk_tools::format_route_error(
                error,
                "invalid native event budget",
                "QwenPaw native event budgets must be 1..55000 ms",
                "QwenPaw native event budgets must be integer milliseconds in 1..55000 ms",
            )
        })?;
    Ok(super::sdk_tools::convert_routes(&prepared))
}

fn identifier<'a>(value: &'a Value, label: &str) -> Result<&'a str> {
    value
        .as_str()
        .filter(|value| !value.trim().is_empty() && value.len() <= 512)
        .ok_or_else(|| format!("QwenPaw requires nonempty {label} (up to 512 bytes)").into())
}

fn normalize(binding: &NativeContext, event: &str, native: &Value) -> Result<Value> {
    if native["event"] == event
        && (matches!(event, "turn.stop" | "compact.before")
            || (event == "session.start" && native["seam"] == "on_reply"))
    {
        return super::lifecycle::normalize(binding, "qwenpaw", event, native);
    }
    if event == "model.before_request" {
        return super::agentscope::model_request(binding, "qwenpaw", native);
    }
    if event == "input.submit" && native["event"] == event {
        return super::submission::normalize(binding, native, "qwenpaw", "input_text");
    }
    if !matches!(event, "permission.request" | "tool.before" | "tool.after")
        || native["event"] != event
    {
        return Err("QwenPaw callback event does not match the binding".into());
    }
    let session = identifier(&native["session_id"], "session_id")?;
    let native_call = identifier(&native["tool_call"]["id"], "tool_call.id")?;
    let call = if let Some(value) = native.get("aw_invocation_id") {
        let value = value
            .as_str()
            .ok_or("QwenPaw requires an invocation UUID")?;
        if !super::sdk_tools::invocation_uuid(value) {
            return Err("QwenPaw requires a canonical invocation UUID v4".into());
        }
        value
    } else {
        native_call
    };
    let tool = identifier(&native["tool_call"]["name"], "tool_call.name")?;
    let input: Value = serde_json::from_str(
        native["tool_call"]["input"]
            .as_str()
            .ok_or("QwenPaw tool_call.input must be a JSON string")?,
    )?;
    if event == "tool.after" && !native["tool_response"].is_object() {
        return Err("QwenPaw tool.after requires a native tool_response object".into());
    }
    let mut normalized = json!({
        "name": event,
        "agent": {"adapter": "qwenpaw", "binding_id": binding.target, "instance_id": binding.instance_id},
        "session_id": session,
        "tool": {"name": tool, "native_name": tool, "call_id": call, "input": input,
            "result": native.get("tool_response").cloned().unwrap_or(Value::Null)},
        "native": native,
    });
    approvals::snapshot(event, native, &mut normalized)?;
    Ok(normalized)
}

#[cfg(test)]
mod tests;
