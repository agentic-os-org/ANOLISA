//! Own ordered callback execution, private bindings and event closure for native bridges.

mod worker;

use super::{adapter, hook, run, Arguments, Exit, Result};
use aw_adapter::{Adapter, HookOutput, NativeExit};
use aw_exec::{CommandSpec, Limits};
use aw_service::Client;
use serde::Deserialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    io::Write,
    os::unix::process::ExitStatusExt,
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Registration {
    binding: PathBuf,
    chains: BTreeMap<String, Chain>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Chain {
    budget_ms: u64,
    steps: Vec<Step>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Step {
    id: String,
    on_error: String,
    #[serde(default)]
    result_policy: Option<aw_adapter::reload::ResultPolicy>,
}

impl Step {
    fn selects(&self, adapter: &str, name: &str) -> bool {
        self.result_policy
            .as_ref()
            .is_none_or(|policy| policy.selects(adapter, name))
    }
}

// Tool frames may need the App Server limit to identify an unrelated call.
// Selected checks still use the normal one MiB event budget.
fn read_callback(identify_tool: bool, deadline: Instant) -> Result<Vec<u8>> {
    if identify_tool {
        hook::read_limited_input(deadline, 4 * aw_provider::MAX_MESSAGE_BYTES)
    } else {
        hook::read_input(deadline)
    }
}

pub(super) fn callback(args: &Arguments, adapter_id: &str, config_env: &str) -> Result<Exit> {
    args.check(&["--event"], false)?;
    let event = args.required("--event")?;
    let config = std::env::var_os(config_env);
    let socket = config
        .as_deref()
        .and_then(|s| s.to_str())
        .and_then(|s| s.strip_prefix("unix:"));
    if !(matches!(event, "input.submit" | "tool.before" | "tool.after")
        || (socket.is_some() && matches!(event, "session.start" | "turn.stop")))
    {
        return Err("unsupported hook chain event".into());
    }
    let native = aw_adapter::select(adapter_id)?;
    let Some(ref config) = config else {
        // Installed hooks remain dormant for sessions launched without AW.
        return hook::emit(native.reply(false));
    };
    run::install_signals()?;
    let result = if let Some(path) = socket {
        worker::callback(path, event)
    } else {
        invoke(Path::new(config), event, adapter_id, native)
    };
    let output = match result {
        Ok(output) => output,
        Err(error) => {
            eprintln!("AW {adapter_id} hook failed: {error}");
            if event == "tool.after" {
                aw_adapter::callback::codex_withheld()
            } else {
                native.reply(true)
            }
        }
    };
    hook::emit(output)
}

fn invoke(
    config: &Path,
    event: &str,
    adapter_id: &str,
    native: &dyn Adapter,
) -> Result<HookOutput> {
    let config: Registration = serde_json::from_slice(&adapter::read_private_file(config)?)?;
    let binding = adapter::HookBinding::read(
        config
            .binding
            .to_str()
            .ok_or("non-UTF-8 Codex binding path")?,
    )?;
    if binding.adapter != adapter_id {
        return Err("hook chain binding has another adapter".into());
    }
    let Some(route) = binding.events.get(event) else {
        return Ok(native.reply(false));
    };
    let chain = config.chains.get(event).ok_or("hook chain is absent")?;
    if chain.budget_ms != route.budget_ms || !(1..=55000).contains(&route.budget_ms) {
        return Err("hook chain budget differs from binding".into());
    }
    let mut seen = BTreeSet::new();
    for step in &chain.steps {
        if !seen.insert(&step.id) || route.steps.get(&step.id) != Some(&step.on_error) {
            return Err("hook chain step differs from binding".into());
        }
    }
    if seen.len() != route.steps.len() {
        return Err("hook chain is incomplete".into());
    }
    let deadline = Instant::now() + Duration::from_millis(route.budget_ms + 2000);
    let input = (|| -> Result<_> {
        let input = read_callback(event == "tool.after", deadline)?;
        if input.len() > aw_provider::MAX_MESSAGE_BYTES {
            #[derive(Deserialize)]
            struct Identity {
                tool_name: String,
            }
            let name = serde_json::from_slice::<Identity>(&input)?.tool_name;
            let mut selected = chain
                .steps
                .iter()
                .filter(|step| step.selects(adapter_id, &name))
                .peekable();
            if selected.peek().is_some() {
                if event == "tool.after"
                    && selected.all(|step| {
                        step.result_policy
                            .as_ref()
                            .is_some_and(|policy| policy.best_effort)
                    })
                {
                    eprintln!(
                        "AW optional Codex callback unavailable: selected Codex callback exceeds size limit"
                    );
                    return Ok(None);
                }
                return Err("selected Codex callback exceeds size limit".into());
            }
            return Ok(None);
        }
        let frame = aw_adapter::callback::normalize(
            native,
            adapter_id,
            &binding.native_context(),
            event,
            input,
            route.replacement_step.is_some(),
        )?;
        Ok(Some(frame))
    })();
    let (normalized, _, input) = match input {
        Ok(Some(frame)) => frame,
        Ok(None) => return Ok(native.reply(false)),
        Err(error)
            if event == "tool.after"
                && chain.steps.iter().all(|step| {
                    step.result_policy
                        .as_ref()
                        .is_some_and(|policy| policy.best_effort)
                }) =>
        {
            eprintln!("AW optional Codex callback unavailable: {error}");
            return Ok(native.reply(false));
        }
        Err(error) => return Err(error),
    };
    let result = (|| {
        let tool_name = normalized["tool"]["name"].as_str().unwrap_or_default();
        let mut writer_selected = false;
        let mut mandatory_selected = false;
        for step in &chain.steps {
            let policy = step.result_policy.as_ref();
            let writer = policy.is_some_and(|p| p.replaces_result);
            let selected = event == "tool.after"
                && (writer || step.on_error == "withhold_result")
                && step.selects(adapter_id, tool_name);
            let mandatory = selected && policy.is_none_or(|p| !p.best_effort);
            // The final callback carries the chain's decision even when its
            // own Provider did not match this tool.
            writer_selected |= selected && writer;
            mandatory_selected |= mandatory;
            let last = route.replacement_step.as_deref() == Some(step.id.as_str());
            let accepts_result = selected || (last && writer_selected);
            let must_withhold = mandatory || (last && mandatory_selected);
            let mut args: Vec<_> = ["hook", "--adapter", adapter_id, "--binding"]
                .into_iter()
                .map(Into::into)
                .collect();
            args.push(config.binding.clone().into_os_string());
            args.extend(
                [
                    "--event",
                    event,
                    "--step",
                    &step.id,
                    "--on-error",
                    &step.on_error,
                ]
                .into_iter()
                .map(Into::into),
            );
            let command = CommandSpec {
                program: std::env::current_exe()?,
                args,
                cwd: binding.cwd.clone(),
                environment: std::env::vars_os().collect(),
            };
            let output = aw_exec::run(
                &command,
                &input,
                Limits {
                    input_bytes: 1024 * 1024,
                    stdout_bytes: 1024 * 1024,
                    // Include the trailing newline emitted with a legal block reason.
                    stderr_bytes: aw_provider::MAX_MESSAGE_BYTES + 1,
                },
                deadline,
                &run::CANCELLED,
            );
            match output {
                Ok(output) => {
                    let reply = HookOutput {
                        exit: match output.status.code() {
                            Some(code) => NativeExit::Code(code),
                            None => {
                                NativeExit::Signal(output.status.signal().ok_or("missing signal")?)
                            }
                        },
                        stdout: output.stdout,
                        stderr: output.stderr,
                    };
                    // Native veto interpretation belongs to the selected Adapter.
                    if event != "tool.after"
                        && aw_adapter::callback::stops_before(adapter_id, Some(&reply), "report")
                    {
                        return Ok(reply);
                    }
                    std::io::stderr().write_all(&reply.stderr)?;
                    if output.status.success() {
                        if accepts_result {
                            let value: serde_json::Value = serde_json::from_slice(&reply.stdout)?;
                            if value["continue"] == false && value["reason"].is_string() {
                                return Ok(reply);
                            }
                            if value != serde_json::json!({}) {
                                return Err("unexpected Codex result reply".into());
                            }
                        }
                        continue;
                    }
                    eprintln!(
                        "AW step {} failed at callback transport: nonzero exit",
                        step.id
                    );
                }
                Err(error) => {
                    eprintln!("AW step {} failed at callback transport: {error}", step.id)
                }
            }
            if event != "tool.after" && step.on_error == "block" {
                let mut reply = native.reply(true);
                aw_adapter::block_reason(adapter_id, &mut reply, "AW policy callback unavailable")?;
                return Ok(reply);
            }
            if must_withhold {
                return Ok(aw_adapter::callback::codex_withheld());
            }
        }
        Ok(native.reply(false))
    })();
    // Close skipped steps even when a callback transport timed out before replying.
    let closed: Result<()> = (|| {
        let deadline = Instant::now() + Duration::from_secs(1);
        let client = Client::connect(&binding.socket, deadline)?;
        if client.identity() != &binding.binding.identity {
            return Err("stale hook chain binding".into());
        }
        let operation = hook::close_operation(
            binding.binding.instance_id.clone(),
            event,
            &normalized,
            "missing call",
        )?;
        client.call(operation, deadline)?;
        Ok(())
    })();
    if let Err(error) = closed {
        eprintln!("AW {adapter_id} event cleanup failed: {error}");
    }
    result
}
