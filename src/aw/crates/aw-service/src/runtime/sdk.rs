//! Direct SDK callbacks reuse Adapter normalization and the once-only Hook ledger.

use super::Runtime;
use crate::{rejected, Availability, CallbackWindow, EventHandle, Result};
use aw_adapter::{NativeContext, NativeExit};
use serde_json::{json, Value};
use std::{sync::Arc, time::Instant};

pub(super) fn validate_availability(
    configuration: &aw_config::Configuration,
    target: &str,
    mode: Option<Availability>,
) -> Result<()> {
    if mode == Some(Availability::NativeFallback)
        && aw_config::requirements::requires_service(configuration, target)?
    {
        return Err(rejected("sdk_required_policy_conflict"));
    }
    Ok(())
}

pub(super) fn validate_callback_windows(
    routes: &aw_core::routes::PreparedRoutes,
    windows: &std::collections::BTreeMap<String, CallbackWindow>,
) -> Result<()> {
    if !crate::wire::valid_callback_windows(windows) {
        return Err(rejected("sdk_callback_windows_invalid"));
    }
    for (event, window) in windows {
        let mut hooks = routes.hooks().iter().filter(|hook| hook.event() == event);
        let fits = match window {
            CallbackWindow::PerHook { max_hook_budget_ms } => {
                hooks.all(|hook| hook.budget_ms() <= *max_hook_budget_ms)
            }
            CallbackWindow::Shared {
                available_ms,
                per_hook_overhead_ms,
            } => hooks
                .try_fold(*available_ms, |remaining, hook| {
                    remaining
                        .checked_sub(hook.budget_ms())?
                        .checked_sub(*per_hook_overhead_ms)
                })
                .is_some(),
        };
        if !fits {
            return Err(rejected("sdk_callback_budget_exceeded"));
        }
    }
    Ok(())
}

fn sdk_trusted_directive(event: &str, stdout: &[u8]) -> Result<Option<Value>> {
    if stdout.iter().all(u8::is_ascii_whitespace) {
        return Ok(None);
    }
    let parsed: Value = serde_json::from_slice(stdout).map_err(|_| rejected("sdk_step_failed"))?;
    let object = parsed
        .as_object()
        .ok_or_else(|| rejected("sdk_step_failed"))?;
    if object.len() != 1 {
        return Err(rejected("sdk_step_failed"));
    }
    if event == "tool.before" {
        if let Some(input) = object.get("aw_updated_input").filter(|v| v.is_object()) {
            return Ok(Some(json!({"type": "replace_input", "input": input})));
        }
    }
    if event == "tool.after" {
        if object.get("aw_withheld") == Some(&Value::Bool(true)) {
            return Ok(Some(json!({"type": "withhold_result"})));
        }
        if let Some(result) = object.get("aw_replacement") {
            return Ok(Some(json!({"type": "replace_result", "result": result})));
        }
    }
    Err(rejected("sdk_step_failed"))
}

impl Runtime {
    #[allow(clippy::too_many_arguments)] // One wire callback; all policy fields come from its Scope.
    pub(super) fn sdk_callback(
        self: &Arc<Self>,
        id: &str,
        event: &str,
        step: &str,
        mut native: Value,
        close: bool,
        deadline: Instant,
        connection: Option<&super::limits::Connection>,
    ) -> Result<Value> {
        if !close {
            super::provider_binding::reject_callback_identity(&native, id)
                .map_err(|_| rejected("sdk_input_invalid"))?;
        }
        let (adapter_id, context, environment, on_error, replacement_step, report_observer) = {
            let instances = self
                .instances
                .lock()
                .map_err(|_| rejected("state_poisoned"))?;
            let instance = instances
                .get(id)
                .and_then(Option::as_ref)
                .filter(|instance| !instance.closing)
                .ok_or_else(|| rejected("scope_unavailable"))?;
            // Bridge expiry fences execution; the acknowledged owner can still drain events.
            if close {
                self.check_scope_cleanup(id)?;
            } else {
                self.check_scope_owner(id)?;
            }
            let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
            let owner = owners
                .get(id)
                .filter(|owner| owner.sdk.is_some() && owner.parent.is_some())
                .ok_or_else(|| rejected("sdk_scope_required"))?;
            if let Some(assigned) = &owner.tool_owners {
                if matches!(event, "tool.before" | "tool.after") {
                    let expected = assigned
                        .get(event)
                        .ok_or_else(|| rejected("sdk_tool_unassigned"))?;
                    if native
                        .as_object_mut()
                        .and_then(|obj| obj.remove("aw_tool_source"))
                        .as_ref()
                        .and_then(Value::as_str)
                        != Some(expected.as_str())
                    {
                        return Err(rejected("sdk_tool_source_mismatch"));
                    }
                }
            }
            let routes = instance
                .routes
                .as_ref()
                .ok_or_else(|| rejected("native_policy_unsupported"))?;
            let route = routes
                .event(event)
                .ok_or_else(|| rejected("sdk_event_unavailable"))?;
            let on_error = route
                .step_on_error(step)
                .ok_or_else(|| rejected("sdk_step_unavailable"))?
                .to_owned();
            let report_observer = on_error == "report"
                && (route.approval_timeout_ms().is_some()
                    || aw_adapter::callback::supports_sdk_observer_report(
                        &instance.host.capabilities().adapter,
                        event,
                    )) && instance.host.steps().iter().any(|s| {
                s.event == event
                    && s.step_id == step
                    && matches!(
                        &s.execution, aw_core::admission::StepExecution::Provider { effects, .. }
                        if effects.iter().all(|effect| effect == "observe")
                    )
            });
            (
                instance.host.capabilities().adapter.clone(),
                NativeContext {
                    target: instance.host.target().into(),
                    instance_id: id.into(),
                    cwd: instance.context.cwd.clone(),
                },
                instance.context.environment.clone(),
                on_error,
                route.replacement_step().map(str::to_owned),
                report_observer,
            )
        };
        let adapter = aw_adapter::select(&adapter_id).map_err(|_| rejected("sdk_adapter"))?;
        let input = serde_json::to_vec(&native).map_err(|_| rejected("sdk_input_invalid"))?;
        let (normalized, native, input) = aw_adapter::callback::normalize(
            adapter,
            &adapter_id,
            &context,
            event,
            input,
            replacement_step.is_some(),
        )
        .map_err(|_| rejected("sdk_input_invalid"))?;
        if close {
            let session = normalized["session_id"]
                .as_str()
                .ok_or_else(|| rejected("sdk_input_invalid"))?;
            let call = super::hooks::callback_id(&normalized)?;
            self.close_hook(id, event, session, &call, deadline)?;
            // Event teardown can finish before its RPC worker can return its slot.
            self.resources.connections.wait_for_callback_replies(
                id,
                super::hooks::correlation(event, session, &call)?,
                deadline,
            )?;
            return Ok(json!({"code":0,"stdout":[],"stderr":[]}));
        }
        if let Some(connection) = connection {
            // Only addressable events have a close waiter. The handler below
            // owns validation of malformed input and observation diagnostics.
            connection.start_callback(id, super::hooks::event_correlation(&normalized).ok())?;
        }
        let mut diagnostics = Vec::new();
        let mut directive = None;
        let mut replacement_json = None;
        let output = if step == aw_adapter::OBSERVE_STEP {
            self.observe_hook(id, normalized, input, deadline)?;
            adapter.reply(false)
        } else {
            let has_projection = normalized["tool"].get("result_projection").is_some();
            // Completion frames bind a separate snapshot. Only the original
            // direct callback can be reconstructed from the retained native value.
            let direct = normalized["native"].get("aw_completion").is_none();
            let opened = match self.open_hook(None, id.into(), normalized, input, deadline) {
                Err(crate::Error::Rejected(code)) if direct && code == "event_size_limit" => {
                    // Rebuild only on overflow, keeping the ordinary path free of extra copies.
                    let normalized = adapter
                        .normalize(&context, event, &native)
                        .map_err(|_| rejected("sdk_input_invalid"))?;
                    let input =
                        serde_json::to_vec(&native).map_err(|_| rejected("sdk_input_invalid"))?;
                    self.record_unselected_gap(id, normalized, input, deadline)?;
                    let reply = adapter.reply(false);
                    let NativeExit::Code(code) = reply.exit else {
                        return Err(rejected("sdk_callback_signal"));
                    };
                    return Ok(json!({"code":code,"stdout":reply.stdout,"stderr":reply.stderr}));
                }
                result => result?,
            };
            let handle: EventHandle =
                serde_json::from_value(opened).map_err(|_| rejected("sdk_event_invalid"))?;
            let invoked = self.invoke_event_step(
                &handle.event_id,
                id,
                step.into(),
                Some(environment),
                deadline,
            );
            if let Ok(pending) = &invoked {
                if pending.get("approval_pending").is_some() {
                    return Ok(pending.clone());
                }
            }
            replacement_json = invoked
                .as_ref()
                .ok()
                .and_then(|v| v.get("replacement_json"))
                .cloned();
            let replayed = invoked
                .as_ref()
                .is_ok_and(|value| value["stop_replay"] == true);
            let native_only = invoked.as_ref().is_ok_and(|value| {
                value["kind"] == "native" && value.get("input_replacement").is_none()
            });
            let result = invoked.and_then(|value| {
                aw_adapter::callback::StepDelivery {
                    on_error: &on_error,
                    replaces_result: replacement_step.as_deref() == Some(step),
                    has_projection,
                    report_observer,
                }
                .reply(
                    adapter,
                    &adapter_id,
                    event,
                    &native,
                    value,
                    &mut diagnostics,
                )
                .map_err(|error| match error {
                    aw_adapter::Error::ProviderCheckFailed => rejected("sdk_provider_check_failed"),
                    _ => rejected("sdk_step_failed"),
                })
            });
            if adapter_id == "sdk" && !native_only {
                if let Ok(ref out) = result {
                    if matches!(out.exit, NativeExit::Code(0)) {
                        directive = sdk_trusted_directive(event, &out.stdout)?;
                    }
                }
            }
            let early_stop_after = adapter_id == "sdk"
                && event == "tool.after"
                && (matches!(
                    result.as_ref().map(|out| &out.exit),
                    Ok(NativeExit::Code(2))
                ) || directive
                    .as_ref()
                    .is_some_and(|item| item["type"] == "withhold_result"));
            if !replayed
                && handle.steps.last().map(String::as_str) != Some(step)
                && (early_stop_after
                    || (matches!(
                        event,
                        "permission.request"
                            | "input.submit"
                            | "model.before_request"
                            | "tool.before"
                            | "turn.stop"
                    ) && aw_adapter::callback::stops_before(
                        &adapter_id,
                        result.as_ref().ok(),
                        &on_error,
                    )))
            {
                // Retain the original denial/error if cleanup is uncertain.
                let _ = self.close_event(&handle.event_id, id, deadline);
            }
            result?
        };
        diagnostics.extend_from_slice(&output.stderr);
        let NativeExit::Code(code) = output.exit else {
            return Err(rejected("sdk_callback_signal"));
        };
        let mut reply = json!({"code":code,"stdout":output.stdout,"stderr":diagnostics});
        if let Some(directive) = directive {
            reply["directive"] = directive;
        }
        if reply["directive"]["type"] == "replace_input" || native.get("raw_input_json").is_some() {
            if let Some(raw) = replacement_json {
                reply["replacement_json"] = raw;
            }
        }
        Ok(reply)
    }
}
