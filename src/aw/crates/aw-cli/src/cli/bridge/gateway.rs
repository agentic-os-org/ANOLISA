//! Hermes callbacks use an immutable workspace Scope under their native Gateway root.

use super::{Client, Exit, HookBinding, Instant, Operation, Result};
use aw_service::Binding;
use std::{io::Write, path::PathBuf, time::Duration};

pub(super) fn scope(mut binding: HookBinding, action: &str) -> Result<Exit> {
    if binding.adapter != "hermes" {
        return Err("Gateway workspace requires Hermes".into());
    }
    let client = Client::from_identity(&binding.socket, binding.binding.identity.clone());
    let instance_id = binding.binding.instance_id.clone();
    let deadline = Instant::now() + Duration::from_secs(8);
    match (action, binding.registration.is_some()) {
        ("open", true) => {
            let input = crate::cli::hook::read_input(deadline)?;
            let cwd: PathBuf = serde_json::from_slice(&input)?;
            if !cwd.is_absolute() || !cwd.is_dir() || cwd.canonicalize()? != cwd {
                return Err("Gateway session workspace must be a canonical directory".into());
            }
            // SAFETY: this transport is started directly by the Gateway plugin.
            let pid = unsafe { libc::getppid() } as u32;
            let child: Binding = serde_json::from_value(client.call(
                Operation::OpenScope {
                    parent_id: instance_id,
                    pid,
                    cwd: cwd.to_str().ok_or("non-UTF-8 working directory")?.into(),
                    // The service retains the root's trusted Provider environment.
                    environment: Default::default(),
                },
                deadline,
            )?)?;
            binding.binding = child;
            binding.cwd = cwd;
            binding.registration = None;
            let mut stdout = std::io::stdout().lock();
            serde_json::to_writer(&mut stdout, &binding)?;
            stdout.flush()?;
        }
        ("activate" | "activate-lifecycle", false) => {
            client.call(
                Operation::AcknowledgeScope {
                    instance_id: instance_id.clone(),
                },
                deadline,
            )?;
            if action == "activate" {
                return Ok(Exit::Code(0));
            }
            // Lifecycle steps come from this workspace's immutable policy snapshot.

            let events: Vec<String> =
                serde_json::from_slice(&crate::cli::hook::read_input(deadline)?)?;
            let mut hooks = Vec::new();
            for event in events {
                if !aw_adapter::callback::lifecycle(&event) || binding.events.contains_key(&event) {
                    return Err("invalid Hermes workspace lifecycle event".into());
                }
                let reply = client.call(
                    Operation::HookPlan {
                        instance_id: instance_id.clone(),
                        event: event.clone(),
                    },
                    deadline,
                )?;
                let plan: aw_adapter::reload::Plan = serde_json::from_value(reply["plan"].clone())?;
                let mut steps = std::collections::BTreeMap::new();
                for step in plan.groups.into_iter().flatten() {
                    hooks.push(serde_json::json!({"event":event, "step":step.id,
                        "on_error":step.on_error, "timeout":plan.budget_ms.div_ceil(1000) + 4}));
                    steps.insert(step.id, step.on_error);
                }
                binding.events.insert(
                    event,
                    aw_adapter::HookEvent {
                        budget_ms: plan.budget_ms,
                        steps,
                        replacement_step: None,
                    },
                );
            }
            let mut reply = tool_plans(&client, &instance_id, deadline)?;
            reply["binding"] = serde_json::to_value(binding)?;
            reply["hooks"] = serde_json::json!(hooks);
            serde_json::to_writer(std::io::stdout().lock(), &reply)?;
        }
        ("tool-plans", _) => {
            serde_json::to_writer(
                std::io::stdout().lock(),
                &tool_plans(&client, &instance_id, deadline)?,
            )?;
        }
        ("close", false) => {
            match client.call(Operation::ReleaseInstance { instance_id }, deadline) {
                Err(aw_service::Error::Rejected(code)) if code == "unknown_instance" => {}
                result => {
                    result?;
                }
            }
        }
        _ => return Err("invalid Gateway workspace action or binding".into()),
    }
    Ok(Exit::Code(0))
}

/// Read both tool plans while the request or workspace holds its policy revision.
pub(super) fn tool_plans(
    client: &Client,
    instance_id: &str,
    deadline: Instant,
) -> Result<serde_json::Value> {
    let plan = |event: &str| -> Result<aw_adapter::reload::Plan> {
        let reply = client.call(
            Operation::HookPlan {
                instance_id: instance_id.into(),
                event: event.into(),
            },
            deadline,
        )?;
        Ok(serde_json::from_value(reply["plan"].clone())?)
    };
    Ok(serde_json::json!({"before_plan": plan("tool.before")?, "result_plan": plan("tool.after")?}))
}
