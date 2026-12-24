//! Execute one active Adapter plan behind a stable native callback command.

use super::{
    adapter::{Adapter, HookBinding, HookOutput},
    bridge,
    hook::{can_report_failure, failure_reply, DeliveryError},
    Arguments, Result,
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
    let lifecycle = |phase| {
        // SAFETY: the native exec-form callback's parent is corroborated locally.
        client.call(
            Operation::BridgeLifecycle {
                instance_id: id.clone(),
                pid: unsafe { libc::getppid() } as u32,
                phase,
                key: key.clone(),
            },
            Instant::now() + Duration::from_secs(2),
        )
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
        // Plan lookup is a transport operation. An unresponsive optional
        // service must not consume Qoder's entire native callback window.
        let lookup = if binding.native_fallback() {
            transport_deadline.min(Instant::now() + super::hook::TRANSPORT_ALLOWANCE)
        } else {
            transport_deadline
        };
        let route = client.call(
            Operation::HookPlan {
                instance_id: id.clone(),
                event: event.into(),
            },
            lookup,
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
                            if let Ok(Some(output)) = result {
                                return Ok((output, false));
                            }
                            let block = matches!(event, "input.submit" | "tool.before")
                                && step.on_error == "block";
                            let withhold = binding.adapter == "hermes"
                                && event == "tool.after"
                                && selected(step)
                                && (step.on_error == "withhold_result"
                                    || step.result_policy.as_ref().map_or(plan.replacement, |p| {
                                        p.replaces_result && !p.best_effort
                                    }));
                            // A delivery error forbids a neutral reply, but a selected
                            // veto or result guard must still take effect.
                            if !block && !withhold {
                                result?;
                            }
                            let mut output = failure_reply(adapter, block);
                            if withhold {
                                output.stdout = br#"{"aw_withheld":true}"#.to_vec();
                            }
                            if block {
                                // Keep native JSON vetoes visible to group scheduling.
                                output.exit = NativeExit::Code(2);
                            }
                            Ok((output, true))
                        })
                    })
                    .collect::<Vec<_>>();
                children
                    .into_iter()
                    .map(|child| child.join().map_err(|_| "callback worker failed"))
                    .collect::<std::result::Result<Vec<_>, _>>()
            })?;
            // A sibling veto takes precedence regardless of the plan or completion order.
            let mut delivery_error = None;
            let mut failed = false;
            for result in results {
                match result {
                    Ok((output, fallback)) => {
                        blocked |= matches!(output.exit, NativeExit::Code(2));
                        failed |= fallback;
                        outputs.push(output);
                    }
                    Err(error) => {
                        failed = true;
                        delivery_error.get_or_insert(error);
                    }
                }
            }
            let stop_on_veto = matches!(event, "input.submit" | "tool.before")
                && blocked
                && matches!(
                    binding.adapter.as_str(),
                    "qwenpaw" | "qoder-sdk" | "openclaw" | "hermes"
                );
            if stop_on_veto || delivery_error.is_some() {
                let close = if binding.adapter == "qoder-sdk"
                    && matches!(event, "tool.before" | "tool.after")
                {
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
                        if !blocked {
                            eprintln!("AW event cleanup failed: {error}");
                        } else if let Some(output) = outputs.last_mut() {
                            output.stderr.extend_from_slice(
                                b"AW event cleanup failed; query instance audit for metadata\n",
                            );
                        }
                    }
                }
                if let Some(error) = delivery_error {
                    if !blocked {
                        return Err(DeliveryError(error).into());
                    }
                    eprintln!("AW step failed: {error}");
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
    let denied = result.as_ref().is_ok_and(aw_adapter::reload::denied);
    let delivery_failed = result
        .as_ref()
        .is_err_and(|error| error.is::<DeliveryError>());
    // An optional dispatch error allows the tool to run. Keep it admitted
    // until Qoder reports completion.
    let stop_before_tool = denied || (result.is_err() && !binding.native_fallback());
    let cleanup = if event == "input.submit" {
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
        )
    } else if session_hook {
        session_lease(true)
    } else if binding.adapter == "qoder"
        && (event == "tool.after" || (event == "tool.before" && stop_before_tool))
    {
        lifecycle(LifecyclePhase::ToolEnd)
    } else {
        return result;
    };
    if let Err(error) = cleanup {
        if !denied && !delivery_failed {
            return Err(error.into());
        }
        eprintln!("AW callback cleanup failed: {error}");
    }
    if session_hook && !delivery_failed {
        return Ok(result.unwrap_or_else(|error| {
            eprintln!("AW session observation failed: {error}");
            adapter.reply(false)
        }));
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
) -> aw_adapter::Result<Option<HookOutput>> {
    // A missing reply leaves the active plan responsible for the failure action.
    let Ok(value) = client.call(
        Operation::InvokeStep {
            event_id: handle.event_id.clone(),
            instance_id: handle.instance_id.clone(),
            step_id: step.id.clone(),
            native_environment: Some(std::env::vars_os().collect()),
        },
        deadline,
    ) else {
        return Ok(None);
    };
    let can_report = can_report_failure(&value);
    let replaces = step
        .result_policy
        .as_ref()
        .is_some_and(|p| p.replaces_result);
    let checked = value["kind"] == "provider"
        && (value["status"] == "ok"
            || (value["assurance"] == "best_effort" && value["failure_action"] == "report"))
        && has_projection;
    let reply = aw_adapter::callback::StepDelivery {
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
    )
    .and_then(|mut output| {
        if adapter_id == "qwenpaw" && event == "tool.after" {
            // Only the replacement Provider can release a held result. A successful
            // no-op must be distinguishable from a skipped or unavailable callback.
            if !replaces {
                output.stdout.clear();
            } else if checked && output.stdout.is_empty() {
                output.stdout = serde_json::to_vec(
                    &serde_json::json!({"aw_replacement":native["tool_response"]}),
                )?;
            }
        }
        aw_adapter::reload::adopt_step(adapter_id, event, &step.on_error, output)
    });
    match reply {
        Ok(output) => Ok(Some(output)),
        Err(_) if can_report => Ok(None),
        Err(error) => Err(error),
    }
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
