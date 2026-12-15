//! Execute one active Adapter plan behind a stable native callback command.

use super::{
    adapter::{Adapter, HookBinding, HookOutput},
    bridge, Arguments, Result,
};
use aw_adapter::{
    reload::{Plan, Step},
    NativeExit,
};
use aw_service::{Client, EventHandle, LifecyclePhase, Operation};
use serde_json::Value;
use std::time::{Duration, Instant};

pub(super) fn invoke(args: &Arguments, adapter: &dyn Adapter) -> Result<HookOutput> {
    args.check(
        &["--adapter", "--binding", "--event", "--step", "--on-error"],
        false,
    )?;
    let event = args.required("--event")?;
    let path = args.required("--binding")?;
    let binding = if event == "compact.before" {
        HookBinding::read(path)?
    } else {
        bridge::binding(path)?
    };
    if binding.adapter != args.required("--adapter")? {
        return Err("stable callback adapter mismatch".into());
    }
    if event == "compact.before" {
        let deadline = super::hook::deadline(args, &binding)?;
        observe_compaction(adapter, binding, deadline)?;
        return Ok(adapter.reply(false));
    }
    let transport_deadline = Instant::now() + Duration::from_secs(59);
    let input = if binding.adapter == "hermes" && event == "tool.after" {
        super::hook::read_limited_input(transport_deadline, 4 * aw_provider::MAX_MESSAGE_BYTES)?
    } else {
        super::hook::read_input(transport_deadline)?
    };
    invoke_bound(adapter, binding, event, input, transport_deadline)
}

fn observe_compaction(
    adapter: &dyn Adapter,
    binding: HookBinding,
    deadline: Instant,
) -> Result<()> {
    let input = super::hook::read_input(deadline)?;
    let native = aw_adapter::callback::pre_compact(&input)?;
    let normalized = adapter.normalize(&binding.native_context(), "compact.before", &native)?;
    let client = Client::from_identity(&binding.socket, binding.binding.identity.clone());
    let handle: EventHandle = serde_json::from_value(client.call(
        Operation::OpenHookEvent {
            instance_id: binding.binding.instance_id,
            event: normalized,
            native_input: serde_json::to_vec(&native)?,
        },
        deadline,
    )?)?;
    // The admitted order and deadline cover the whole native callback.
    // Observation never adopts Provider output into native compaction.
    for step in handle.steps {
        match client.call(
            Operation::InvokeStep {
                event_id: handle.event_id.clone(),
                instance_id: handle.instance_id.clone(),
                step_id: step,
                native_environment: None,
            },
            deadline,
        ) {
            Ok(output) => {
                if output["status"] == "error" {
                    eprintln!("AW compaction observer failed. See the instance audit.");
                }
            }
            Err(error) => {
                if let Err(close) = client.call(
                    Operation::CloseEvent {
                        event_id: handle.event_id,
                        instance_id: handle.instance_id,
                    },
                    Instant::now() + super::hook::TRANSPORT_ALLOWANCE,
                ) {
                    eprintln!("AW compaction observation cleanup failed: {close}");
                }
                return Err(error.into());
            }
        }
    }
    Ok(())
}

pub(super) fn invoke_bound(
    adapter: &dyn Adapter,
    binding: HookBinding,
    event: &str,
    input: Vec<u8>,
    transport_deadline: Instant,
) -> Result<HookOutput> {
    let raw: Value = serde_json::from_slice(&input)?;
    let context = binding.native_context();
    let normalized = adapter.normalize(&context, event, &raw)?;
    let client = Client::from_identity(&binding.socket, binding.binding.identity.clone());
    let id = &binding.binding.instance_id;
    let session_hook =
        binding.adapter == "qoder" && matches!(event, "session.start" | "session.end");
    let key = if session_hook {
        aw_adapter::reload::session_hook_key(
            event,
            normalized["session_id"].as_str().ok_or("missing session")?,
        )?
    } else if event == "input.submit" {
        normalized["session_id"]
            .as_str()
            .ok_or("missing session")?
            .to_owned()
    } else {
        aw_adapter::reload::tool_key(
            normalized["session_id"].as_str().ok_or("missing session")?,
            normalized["tool"]["call_id"]
                .as_str()
                .ok_or("missing tool call")?,
        )?
    };
    // QwenPaw tracks the actual tool generator in middleware, including its
    // finally path. Qoder exposes separate native before/terminal callbacks.
    let lifecycle = |phase| -> Result<()> {
        // SAFETY: the native exec-form callback's parent is corroborated locally.
        client.call(
            Operation::BridgeLifecycle {
                instance_id: id.clone(),
                pid: unsafe { libc::getppid() } as u32,
                phase,
                key: key.clone(),
            },
            Instant::now() + Duration::from_secs(2),
        )?;
        Ok(())
    };
    let session_lease = |finish| {
        client.call(
            Operation::SessionHook {
                instance_id: id.clone(),
                key: key.clone(),
                finish,
            },
            transport_deadline,
        )
    };
    if session_hook {
        session_lease(false)?;
    } else if binding.adapter == "qoder" && event == "tool.before" {
        lifecycle(LifecyclePhase::ToolStart)?;
    }
    let result = (|| {
        let route = client.call(
            Operation::HookPlan {
                instance_id: id.clone(),
                event: event.into(),
            },
            transport_deadline,
        )?;
        let plan: Plan = serde_json::from_value(route["plan"].clone())?;
        let selected = |step: &Step| {
            step.result_policy.as_ref().is_none_or(|policy| {
                policy.selects(
                    &binding.adapter,
                    raw["tool_name"].as_str().unwrap_or_default(),
                )
            })
        };
        if event == "tool.after"
            && !plan.observe
            && input.len() > aw_provider::MAX_MESSAGE_BYTES
            && !plan.groups.is_empty()
            && !plan.groups.iter().flatten().any(selected)
        {
            return Ok(adapter.reply(false));
        }
        // The startup owner delivers each boundary once and releases on SessionEnd.
        if session_hook && plan.groups.is_empty() {
            return Ok(adapter.reply(false));
        }
        let deadline =
            transport_deadline.min(Instant::now() + Duration::from_millis(plan.budget_ms + 2000));
        let (normalized, native, input) = aw_adapter::callback::normalize(
            adapter,
            &binding.adapter,
            &context,
            event,
            input,
            plan.replacement,
        )?;
        if plan.groups.is_empty() {
            // An empty policy still consumes the native correlation. A replay
            // after adding steps must not acquire a new execution budget.
            let close = if event == "input.submit" {
                Operation::CloseInputEvent {
                    instance_id: id.clone(),
                    session_id: normalized["session_id"]
                        .as_str()
                        .ok_or("missing session")?
                        .into(),
                    turn_id: normalized["turn_id"].as_str().ok_or("missing turn")?.into(),
                }
            } else {
                Operation::CloseHookEvent {
                    instance_id: id.clone(),
                    event: event.into(),
                    session_id: normalized["session_id"]
                        .as_str()
                        .ok_or("missing session")?
                        .into(),
                    call_id: normalized["tool"]["call_id"]
                        .as_str()
                        .ok_or("missing tool call")?
                        .into(),
                }
            };
            client.call(close, deadline)?;
            let mut output = adapter.reply(false);
            if plan.observe
                && client
                    .call(
                        Operation::ObserveHookEvent {
                            instance_id: id.clone(),
                            event: normalized,
                            native_input: input,
                        },
                        deadline,
                    )
                    .is_err()
            {
                output.stderr.extend_from_slice(
                    b"AW observation failed; query instance audit for metadata\n",
                );
            }
            return native_reply(&binding.adapter, event, output, plan.skill_check.as_deref());
        }
        let has_projection = normalized["tool"].get("result_projection").is_some();
        let handle: EventHandle = serde_json::from_value(client.call(
            Operation::OpenHookEvent {
                instance_id: id.clone(),
                event: normalized,
                native_input: input,
            },
            deadline,
        )?)?;
        let mut outputs = Vec::new();
        let mut blocked = false;
        let mut groups = plan.groups.into_iter().peekable();
        while let Some(group) = groups.next() {
            let results = std::thread::scope(|scope| {
                let children = group
                    .iter()
                    .map(|step| {
                        scope.spawn(|| {
                            let result = step_output(
                                &client,
                                adapter,
                                &binding.adapter,
                                &handle,
                                event,
                                step,
                                has_projection,
                                &native,
                                deadline,
                            );
                            match result {
                                Ok(output) => (output, false),
                                Err(_) => {
                                    let block = matches!(event, "input.submit" | "tool.before")
                                        && step.on_error == "block";
                                    let mut output = adapter.reply(block);
                                    if binding.adapter == "hermes"
                                        && event == "tool.after"
                                        && selected(step)
                                        && (step.on_error == "withhold_result"
                                            || step
                                                .result_policy
                                                .as_ref()
                                                .map_or(plan.replacement, |p| {
                                                    p.replaces_result && !p.best_effort
                                                }))
                                    {
                                        output.stdout = br#"{"aw_withheld":true}"#.to_vec();
                                    }
                                    if block {
                                        // Keep native JSON vetoes visible to group scheduling.
                                        output.exit = NativeExit::Code(2);
                                    }
                                    output.stderr.extend_from_slice(
                                        b"AW step failed; query instance audit for metadata\n",
                                    );
                                    (output, true)
                                }
                            }
                        })
                    })
                    .collect::<Vec<_>>();
                children
                    .into_iter()
                    .map(|child| child.join().map_err(|_| "callback worker failed"))
                    .collect::<std::result::Result<Vec<_>, _>>()
            })?;
            blocked |= results
                .iter()
                .any(|(output, _)| matches!(output.exit, NativeExit::Code(2)));
            let failed = results.iter().any(|(_, failed)| *failed);
            outputs.extend(results.into_iter().map(|(output, _)| output));
            if matches!(event, "input.submit" | "tool.before")
                && blocked
                && matches!(
                    binding.adapter.as_str(),
                    "qwenpaw" | "qoder-sdk" | "openclaw" | "hermes"
                )
            {
                let close = if binding.adapter == "qoder-sdk" {
                    Operation::CloseHookEvent {
                        instance_id: id.clone(),
                        event: event.into(),
                        session_id: raw["session_id"].as_str().ok_or("missing session")?.into(),
                        call_id: raw["tool_use_id"].as_str().ok_or("missing call")?.into(),
                    }
                } else if groups.peek().is_some() || failed {
                    Operation::CloseEvent {
                        event_id: handle.event_id.clone(),
                        instance_id: id.clone(),
                    }
                } else {
                    // Only successful final calls establish automatic completion.
                    break;
                };
                if let Err(error) = client.call(close, Instant::now() + Duration::from_secs(2)) {
                    if binding.adapter == "qoder-sdk"
                        || !matches!(error, aw_service::Error::Rejected(ref code) if code == "unknown_event")
                    {
                        // Cleanup uncertainty must retain the native veto and its reason.
                        if let Some(output) = outputs.last_mut() {
                            output.stderr.extend_from_slice(
                                b"AW event cleanup failed; query instance audit for metadata\n",
                            );
                        }
                    }
                }
                break;
            }
        }
        native_reply(
            &binding.adapter,
            event,
            aw_adapter::reload::combine(&binding.adapter, outputs)?,
            plan.skill_check.as_deref(),
        )
    })();
    if event == "input.submit" {
        client.call(
            Operation::CloseInputEvent {
                instance_id: id.clone(),
                session_id: normalized["session_id"]
                    .as_str()
                    .ok_or("missing session")?
                    .into(),
                turn_id: normalized["turn_id"].as_str().ok_or("missing turn")?.into(),
            },
            Instant::now() + Duration::from_secs(2),
        )?;
    }
    if session_hook {
        session_lease(true)?;
        return Ok(result.unwrap_or_else(|error| {
            eprintln!("AW session observation failed: {error}");
            adapter.reply(false)
        }));
    }
    let denied = result.as_ref().is_ok_and(aw_adapter::reload::denied);
    if binding.adapter == "qoder"
        && (event == "tool.after" || (event == "tool.before" && (denied || result.is_err())))
    {
        lifecycle(LifecyclePhase::ToolEnd)?;
    }
    result
}

#[allow(clippy::too_many_arguments)] // Mirrors the admitted callback, without retaining service state in Adapters.
fn step_output(
    client: &Client,
    adapter: &dyn Adapter,
    adapter_id: &str,
    handle: &EventHandle,
    event: &str,
    step: &Step,
    has_projection: bool,
    native: &Value,
    deadline: Instant,
) -> Result<HookOutput> {
    let value = client.call(
        Operation::InvokeStep {
            event_id: handle.event_id.clone(),
            instance_id: handle.instance_id.clone(),
            step_id: step.id.clone(),
            native_environment: Some(std::env::vars_os().collect()),
        },
        deadline,
    )?;
    let replaces = step
        .result_policy
        .as_ref()
        .is_some_and(|p| p.replaces_result);
    let checked = value["kind"] == "provider"
        && (value["status"] == "ok"
            || (value["assurance"] == "best_effort" && value["failure_action"] == "report"))
        && has_projection;
    let mut output = aw_adapter::callback::StepDelivery {
        on_error: &step.on_error,
        replaces_result: replaces,
        has_projection,
        report_observer: false,
    }
    .reply(
        adapter,
        adapter_id,
        event,
        native,
        value,
        &mut std::io::stderr(),
    )?;
    if adapter_id == "qwenpaw" && event == "tool.after" {
        // Only the replacement Provider can release a held result. A successful
        // no-op must be distinguishable from a skipped or unavailable callback.
        if !replaces {
            output.stdout.clear();
        } else if checked && output.stdout.is_empty() {
            output.stdout =
                serde_json::to_vec(&serde_json::json!({"aw_replacement":native["tool_response"]}))?;
        }
    }
    Ok(aw_adapter::reload::adopt_step(
        adapter_id,
        event,
        &step.on_error,
        output,
    )?)
}

fn native_reply(
    adapter: &str,
    event: &str,
    mut output: HookOutput,
    skill: Option<&str>,
) -> Result<HookOutput> {
    if adapter == "hermes" && event == "tool.before" {
        let mut value: Value = if output.stdout.is_empty() {
            serde_json::json!({})
        } else {
            serde_json::from_slice(&output.stdout)?
        };
        // Only the admitted plan determines source pinning. Native/Provider replies
        // cannot disable a configured checker or invent a trusted Skill receipt.
        value
            .as_object_mut()
            .ok_or("invalid Hermes callback reply")?
            .insert("aw_skill_check".into(), serde_json::json!(skill));
        output.stdout = serde_json::to_vec(&value)?;
    }
    Ok(output)
}

#[cfg(test)]
#[path = "dispatch/closure_tests.rs"]
mod closure_tests;

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn only_the_active_plan_controls_hermes_skill_admission() {
        for (supplied, active) in [(json!(null), Some("block")), (json!("block"), None)] {
            let output = native_reply(
                "hermes",
                "tool.before",
                HookOutput {
                    exit: NativeExit::Code(0),
                    stdout: serde_json::to_vec(&json!({"aw_skill_check":supplied})).unwrap(),
                    stderr: vec![],
                },
                active,
            )
            .unwrap();
            assert_eq!(
                serde_json::from_slice::<Value>(&output.stdout).unwrap()["aw_skill_check"],
                json!(active)
            );
        }
    }
}
