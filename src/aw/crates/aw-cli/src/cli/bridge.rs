//! Same-user native lifecycle transport; Adapters own native phase interpretation.

use super::{adapter::HookBinding, Arguments, Exit, Result};
use aw_service::{Client, LifecyclePhase, Operation};
use std::time::{Duration, Instant};

mod gateway;

pub(super) fn binding(path: &str) -> Result<HookBinding> {
    let binding = HookBinding::read(path)?;
    if !binding.reloadable {
        return Err("instance has no stable reload bridge".into());
    }
    Ok(binding)
}

pub(super) fn lifecycle(args: &Arguments) -> Result<Exit> {
    match invoke(args) {
        Ok(exit) => Ok(exit),
        Err(error) => {
            eprintln!("AW lifecycle failed: {error}");
            // Qoder requires exit 2 to stop a prompt before model dispatch.
            Ok(Exit::Code(if args.flags.contains_key("--confirm") {
                0
            } else {
                2
            }))
        }
    }
}

fn invoke(args: &Arguments) -> Result<Exit> {
    args.check(
        &["--adapter", "--binding", "--confirm", "--gateway-scope"],
        false,
    )?;
    let binding = binding(args.required("--binding")?)?;
    if binding.adapter != args.required("--adapter")? {
        return Err("lifecycle adapter mismatch".into());
    }
    if let Some(action) = args.flags.get("--gateway-scope") {
        return gateway::scope(binding, action);
    }
    let deadline = Instant::now() + Duration::from_secs(2);
    let bytes = super::hook::read_input(deadline)?;
    let native: serde_json::Value = serde_json::from_slice(&bytes)?;
    if let Some(path) = args.flags.get("--confirm") {
        super::attachment::confirm::confirm(&binding, path, &native, deadline)?;
        return Ok(Exit::Code(0));
    }
    invoke_bound(binding, bytes)
}

pub(super) fn invoke_bound(binding: HookBinding, bytes: Vec<u8>) -> Result<Exit> {
    let deadline = Instant::now() + Duration::from_secs(2);
    let native: serde_json::Value = serde_json::from_slice(&bytes)?;
    let (phase, key, pid) = if binding.adapter == "qoder" {
        let (phase, key) = aw_adapter::reload::qoder_lifecycle(&binding.native_context(), &native)?;
        // SAFETY: getppid reads the native exec-form callback's parent process.
        (
            serde_json::from_value(serde_json::json!(phase))?,
            key,
            unsafe { libc::getppid() } as u32,
        )
    } else if matches!(
        binding.adapter.as_str(),
        "qwenpaw" | "qoder-sdk" | "openclaw" | "hermes"
    ) {
        (
            serde_json::from_value::<LifecyclePhase>(native["phase"].clone())?,
            native["key"]
                .as_str()
                .ok_or("missing lifecycle key")?
                .into(),
            native["pid"]
                .as_u64()
                .and_then(|pid| u32::try_from(pid).ok())
                .ok_or("invalid native pid")?,
        )
    } else {
        return Err("unsupported lifecycle adapter".into());
    };
    let client = Client::from_identity(&binding.socket, binding.binding.identity.clone());
    if matches!(phase, LifecyclePhase::Ready) {
        super::native::ready(&binding, pid, deadline)?;
    }
    if binding.adapter == "qoder" && native["hook_event_name"] == "PostToolUseFailure" {
        let id = binding.binding.instance_id.clone();
        let output = super::dispatch::invoke_bound(
            aw_adapter::select("qoder")?,
            binding,
            "tool.after",
            bytes,
            Instant::now() + Duration::from_secs(59),
        );
        // Preserve terminal cleanup even when failure payload normalization or
        // policy dispatch fails before the dispatcher's own cleanup boundary.
        client.call(
            Operation::BridgeLifecycle {
                instance_id: id,
                pid,
                phase,
                key,
            },
            Instant::now() + Duration::from_secs(2),
        )?;
        return super::hook::emit(output?);
    }
    // Reject legacy plugins before taking a claim. They publish chunks before
    // the active replacement policy can inspect the terminal result.
    let tool = if aw_adapter::reload::selects_at_tool_start(&binding.adapter)
        && matches!(phase, LifecyclePhase::ToolStart)
    {
        Some(
            native["tool_name"]
                .as_str()
                .ok_or("reload the QwenPaw plugin before dispatch")?,
        )
    } else {
        None
    };
    let request_start = matches!(phase, LifecyclePhase::RequestStart);
    let result_plan =
        binding.adapter == "hermes" && request_start && native["include_result_plan"] == true;
    let receipt = client.call(
        Operation::BridgeLifecycle {
            instance_id: binding.binding.instance_id.clone(),
            pid,
            phase,
            key: key.clone(),
        },
        deadline,
    )?;
    if binding.adapter == "hermes" && native["include_tool_plans"] == true && request_start {
        println!(
            "{}",
            gateway::tool_plans(&client, &binding.binding.instance_id, deadline)?
        );
    } else if result_plan {
        let reply = client.call(
            Operation::HookPlan {
                instance_id: binding.binding.instance_id.clone(),
                event: "tool.after".into(),
            },
            deadline,
        )?;
        println!("{}", reply["plan"]);
    }
    if let Some(name) = tool {
        // A missing policy from an older Service cannot authorize streaming.
        // Keep the acknowledged claim so the plugin can drain and release it.
        let protected = match receipt.get("result_policy") {
            Some(serde_json::Value::Null) => false,
            Some(value) => {
                serde_json::from_value::<aw_adapter::reload::ResultPolicy>(value.clone())
                    .map_or(true, |policy| policy.selects("qwenpaw", name))
            }
            None => true,
        };
        println!("{protected}");
    }
    // Only pre-installed Qoder hooks hold a registration across both session boundaries.
    if binding.adapter == "qoder" && binding.registration.is_some() {
        let event = match native["hook_event_name"].as_str() {
            Some("SessionStart") => Some("session.start"),
            Some("SessionEnd") => Some("session.end"),
            _ => None,
        };
        if let Some(event) = event {
            return match super::dispatch::invoke_bound(
                aw_adapter::select("qoder")?,
                binding,
                event,
                bytes,
                Instant::now() + Duration::from_secs(59),
            ) {
                Ok(output) => super::hook::emit(output),
                Err(error) if event == "session.end" => Err(error),
                Err(error) => {
                    eprintln!("AW session observation failed: {error}");
                    Ok(Exit::Code(0))
                }
            };
        }
    }
    if binding.adapter == "qoder" && native["hook_event_name"] == "UserPromptSubmit" {
        let id = binding.binding.instance_id.clone();
        let optional = binding.native_fallback();
        let output = super::dispatch::invoke_bound(
            aw_adapter::select("qoder")?,
            binding,
            "input.submit",
            bytes,
            Instant::now() + Duration::from_secs(59),
        );
        // The startup hook permits an optional dispatch error. Keep the
        // admitted request busy until Qoder sends its idle notification.
        if output
            .as_ref()
            .map_or(!optional, aw_adapter::reload::denied)
        {
            client.call(
                Operation::BridgeLifecycle {
                    instance_id: id,
                    pid,
                    phase: LifecyclePhase::RequestEnd,
                    key,
                },
                Instant::now() + Duration::from_secs(2),
            )?;
        }
        return super::hook::emit(output?);
    }
    Ok(Exit::Code(0))
}
