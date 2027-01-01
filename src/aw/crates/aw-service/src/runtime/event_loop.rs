//! Schedule native callbacks before spending any budget on shadow evaluation.

use super::{audit, input, lifecycle, policy, Job, Runtime};
use crate::{rejected, Result};
use serde_json::{json, Value};
use std::{
    collections::BTreeSet,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc::{self, Receiver, SyncSender},
        Mutex,
    },
    thread,
    time::Instant,
};

use super::evidence;

mod shadow;
pub(super) use shadow::ShadowEvent;
use shadow::ShadowReservation;

impl Runtime {
    #[allow(clippy::too_many_arguments)]
    pub(super) fn event_loop(
        &self,
        identity: (&str, &str, &Value),
        event: &aw_host::Event<'_>,
        lease: (&AtomicBool, &evidence::Cell, Option<&policy::Execution>),
        (sender, receiver): (SyncSender<Job>, Receiver<Job>),
        automatic: bool,
        caller_deadline: Instant,
        ordered: bool,
        approval_timeout: Option<std::time::Duration>,
        prompt_selected: bool,
    ) {
        let (key, instance_id, original) = identity;
        let rewrite = Mutex::new(input::State::default());
        let (cancelled, context, execution) = lease;
        let mut close = None;
        let mut claimed = BTreeSet::new();
        let mut panicked = false;
        let mut retirement = super::approval::Retirement::default();
        let completed_steps = AtomicU64::new(0);
        let final_reply = Mutex::new(None);
        let completed_mask = AtomicU64::new(0);
        let failed_mask = AtomicU64::new(0);
        let tail_active = AtomicBool::new(false);
        let callbacks = event.callback_steps();
        // Some native completion observers arrive after result delivery.
        // Only writers depend on earlier writers on those entrypoints.
        let writers = callbacks
            .iter()
            .enumerate()
            .filter(|(_, step)| step.execution.replaces_result())
            .fold(0u64, |mask, (i, _)| mask | (1u64 << i));
        let native_prompt = original["name"] == "permission.request" && approval_timeout.is_some();
        let permission_metadata = Mutex::new(Value::Null);
        let approval_denied = AtomicBool::new(false);
        let step_count = callbacks.len() as u64 + u64::from(native_prompt);
        let has_shadows = event.shadow_steps().next().is_some();
        let replays_stop = lifecycle::replays_stop(original);
        let shadow_reserved = AtomicBool::new(false);
        let mut reservation = has_shadows.then(|| ShadowReservation { runtime: self, key });
        let holding = || approval_timeout.is_some() && self.approvals.holding(key);
        let reserve_shadow = || {
            shadow_reserved.store(
                self.reserve_shadow(key, automatic && !replays_stop),
                Ordering::Release,
            );
        };
        let fail_step = |bit| {
            failed_mask.fetch_or(bit, Ordering::Release);
            approval_denied.store(true, Ordering::Release);
            if let Ok(mut state) = rewrite.lock() {
                state.denied = true;
            }
        };
        let publish = |reply: SyncSender<Result<Value>>, result: Result<Value>| {
            // Retirement can block on audit or registry locks. Check the caller
            // at the send boundary, after the normal lease fence has closed.
            let result = if result.is_ok()
                && automatic
                && writers.count_ones() > 1
                && (self.stopped.load(Ordering::Acquire) || Instant::now() >= caller_deadline)
            {
                Err(rejected("event_cancelled_or_expired"))
            } else {
                result
            };
            let _ = reply.send(result);
        };
        let deliver = |reply: SyncSender<Result<Value>>, result| {
            // Publish the native replies in the same order as settlement. The
            // final reply may immediately cause another event to be opened.
            let Ok(mut deferred) = final_reply.lock() else {
                let _ = reply.send(Err(rejected("state_poisoned")));
                return;
            };
            let settled = completed_steps.load(Ordering::Relaxed) + 1;
            let done = settled == step_count && !holding();
            if done {
                if has_shadows {
                    // A replayable Stop keeps its slot until the terminal receipt commits.
                    reserve_shadow();
                } else if automatic
                    && !replays_stop
                    && aw_adapter::callback::uses_receipt(event.gate().event())
                {
                    // Fence the lease before the caller can reopen a completed
                    // event and enqueue a duplicate on the retiring worker.
                    cancelled.store(true, Ordering::Release);
                }
            }
            completed_steps.store(settled, Ordering::Release);
            if automatic && done {
                *deferred = Some((reply, result));
                // A full queue already wakes the loop. Never block a scoped worker
                // or the event thread itself on a send to its own queue.
                let _ = sender.try_send(Job::Wake);
            } else {
                publish(reply, result);
            }
        };
        thread::scope(|scope| {
            let mut children = Vec::new();
            let mut shadow_worker = None;
            let mut settle_until = None;
            while !self.stopped.load(Ordering::Acquire) && !cancelled.load(Ordering::Acquire) {
                let pending = holding();
                let deadline = settle_until.unwrap_or_else(|| event.deadline());
                if !pending && Instant::now() >= deadline {
                    // Only an active writer with a checked predecessor may finish
                    // cleanup and delivery. Host keeps the execution deadline.
                    if settle_until.is_some()
                        || !tail_active.load(Ordering::Acquire)
                        || !event.has_checked_predecessor()
                        || Instant::now() >= caller_deadline
                    {
                        break;
                    }
                    settle_until = Some(
                        caller_deadline.min(deadline + aw_exec::COOPERATIVE_CHILD_CLEANUP_GRACE),
                    );
                    continue;
                }
                let callbacks_done = completed_steps.load(Ordering::Acquire) == step_count;
                if !automatic
                    && callbacks_done
                    && shadow_reserved.load(Ordering::Acquire)
                    && shadow_worker.is_none()
                {
                    shadow_worker = thread::Builder::new()
                        .spawn_scoped(scope, || {
                            self.evaluate_shadows(key, instance_id, event, execution, cancelled);
                        })
                        .ok();
                    if shadow_worker.is_none() {
                        drop(reservation.take());
                        shadow_reserved.store(false, Ordering::Release);
                    }
                }
                if automatic && callbacks_done && !holding() {
                    break;
                }
                let job = match receiver.recv_timeout(if pending {
                    std::time::Duration::from_millis(20)
                } else {
                    deadline
                        .saturating_duration_since(Instant::now())
                        .min(std::time::Duration::from_millis(20))
                }) {
                    Ok(job) => job,
                    Err(mpsc::RecvTimeoutError::Timeout) => continue,
                    Err(mpsc::RecvTimeoutError::Disconnected) => break,
                };
                match job {
                    Job::Wake => continue,
                    Job::Resume {
                        request_id,
                        raw,
                        cwd,
                        reply,
                    } => {
                        #[cfg(test)]
                        self.approvals.expire_caller_if_requested(key);
                        // The final step can request approval while recv_timeout waits.
                        let callbacks_done = completed_steps.load(Ordering::Acquire) == step_count;
                        // Only a previously held reply waits for event retirement.
                        let was_held = holding();
                        let result = self.resume_approval(
                            key,
                            &request_id,
                            &raw,
                            &cwd,
                            event,
                            &mut retirement,
                        );
                        let result = result.and_then(|mut result| {
                            if callbacks_done && result["decision"] == "allow_once" {
                                let state = rewrite
                                    .lock()
                                    .map_err(|_| rejected("input_replacement_state"))?;
                                if let Some(replacement) =
                                    self.publish_input(instance_id, original, &state)?
                                {
                                    result["directive"] =
                                        json!({"type":"replace_input","input":replacement.input});
                                    result["replacement_json"] = json!(replacement.raw);
                                }
                            }
                            Ok(result)
                        });
                        if callbacks_done
                            && has_shadows
                            && result.as_ref().is_ok_and(|v| v["decision"] == "allow_once")
                        {
                            reserve_shadow();
                        }
                        if was_held && !holding() {
                            if result.is_err() {
                                cancelled.store(true, Ordering::Release);
                                retirement.cancel();
                            }
                            if automatic && callbacks_done {
                                *final_reply.lock().unwrap_or_else(|e| e.into_inner()) =
                                    Some((reply, result));
                                break;
                            }
                        }
                        let _ = reply.send(result);
                    }
                    Job::Completion {
                        value,
                        input,
                        reply,
                    } => {
                        let result = event
                            .completion_view(value, input)
                            .map(|()| json!({}))
                            .map_err(|_| rejected("native_completion_invalid"));
                        let _ = reply.send(result);
                    }
                    Job::Close { reply } => {
                        close = Some(reply);
                        break;
                    }
                    Job::Invoke {
                        step,
                        native_environment,
                        reply,
                    } => {
                        if cancelled.load(Ordering::Acquire) || self.stopped.load(Ordering::Acquire)
                        {
                            let _ = reply.send(Err(rejected("event_cancelled")));
                            continue;
                        }
                        if let Err(error) = self.check_execution_admission(instance_id, execution) {
                            let _ = reply.send(Err(error));
                            continue;
                        }
                        if approval_timeout.is_some()
                            && (claimed.len() as u64 >= step_count
                                || claimed.contains(&step)
                                || holding()
                                || approval_denied.load(Ordering::Acquire)
                                || completed_steps.load(Ordering::Acquire) != claimed.len() as u64
                                || callbacks
                                    .get(claimed.len())
                                    .map(|s| s.step_id.as_str())
                                    .or(native_prompt.then_some(aw_core::routes::PERMISSION_STEP))
                                    != Some(step.as_str()))
                        {
                            let _ = reply.send(Err(rejected("approval_step_order")));
                            continue;
                        }
                        if native_prompt && step == aw_core::routes::PERMISSION_STEP {
                            claimed.insert(step);
                            if !prompt_selected {
                                deliver(reply, Ok(audit::shadow_reply()));
                                continue;
                            }
                            let result = permission_metadata
                                .lock()
                                .map_err(|_| rejected("state_poisoned"))
                                .and_then(|metadata| {
                                    self.begin_approval(
                                        key,
                                        original,
                                        (&metadata, None),
                                        None,
                                        approval_timeout.unwrap_or_default(),
                                        execution,
                                    )
                                });
                            if result.is_err() {
                                cancelled.store(true, Ordering::Release);
                            }
                            deliver(reply, result);
                            continue;
                        }
                        let Some(index) = callbacks
                            .iter()
                            .position(|candidate| candidate.step_id == step)
                        else {
                            let _ = reply.send(Err(rejected("step_unknown_or_claimed")));
                            continue;
                        };
                        if !claimed.insert(step.clone()) {
                            let _ = reply.send(Err(rejected("step_unknown_or_claimed")));
                            continue;
                        }
                        if event.is_shadow(callbacks[index]) {
                            let result = audit::shadow_reply();
                            let recorded = if replays_stop {
                                let mut record = json!({"kind":"skipped", "phase":"completed",
                                    "status":"ok", "call":{"step_id":step}});
                                self.record_stop_reply(
                                    key,
                                    event,
                                    original,
                                    &step,
                                    &mut record,
                                    &result,
                                )
                                .and_then(|()| self.audit.append(key, record))
                                .map(|_| result)
                            } else {
                                Ok(result)
                            };
                            deliver(reply, recorded);
                            continue;
                        }
                        // Admission caps events at 64 steps, so every step has a bit.
                        let bit = 1u64 << index;
                        let writer = writers & bit != 0;
                        let tail_writer = automatic && writer && writers & (bit - 1) != 0;
                        let tail_active = &tail_active;
                        let predecessors = if ordered {
                            bit - 1
                        } else if writer {
                            writers & (bit - 1)
                        } else {
                            0
                        };
                        let overload = |reply| {
                            fail_step(bit);
                            completed_mask.fetch_or(bit, Ordering::Release);
                            deliver(reply, Err(self.overload("call_limit")));
                        };
                        // A failed spawn drops the closure, returning its slot before delivery.
                        let Some(call) = CallGuard::reserve(&self.calls, self.limits.calls) else {
                            overload(reply);
                            continue;
                        };
                        let deliver = &deliver;
                        let completed_mask = &completed_mask;
                        let failed_mask = &failed_mask;
                        let rewrite = &rewrite;
                        let replaces_input = callbacks[index].execution.replaces_input();
                        let approval_denied = &approval_denied;
                        let permission_metadata = &permission_metadata;
                        let terminal_rewrite = index > 0 && replaces_input;
                        let worker_reply = reply.clone();
                        let child = self.spawn_call(scope, move || {
                            let result = (|| {
                                if replaces_input && !automatic {
                                    return Err(rejected("native_input_replacement_required"));
                                }
                                while completed_mask.load(Ordering::Acquire) & predecessors != predecessors
                                {
                                    if (Instant::now() >= event.deadline()
                                        && !(tail_writer && tail_active.load(Ordering::Acquire)))
                                        || cancelled.load(Ordering::Acquire)
                                        || self.stopped.load(Ordering::Acquire)
                                    {
                                        return Err(rejected("event_cancelled_or_expired"));
                                    }
                                    thread::sleep(std::time::Duration::from_millis(2));
                                }
                                // Service failures can complete a dependency without
                                // reaching Host's result chain.
                                if writer && failed_mask.load(Ordering::Acquire) & predecessors != 0 {
                                    return Err(rejected("result_predecessor_failed"));
                                }
                                self.check_execution_admission(instance_id, execution)?;
                                self.audit
                                    .append(key, json!({"phase": "started", "step_id": step}))?;
                                // Queueing and durable audit can outlive the admitted owner.
                                self.check_execution_admission(instance_id, execution)?;
                                if terminal_rewrite
                                    && rewrite
                                        .lock()
                                        .map_err(|_| rejected("input_replacement_state"))?
                                        .denied
                                {
                                    self.audit.append(
                                        key,
                                        json!({"kind":"skipped", "phase":"completed",
                                        "status":"ok", "call":{"step_id":step}}),
                                    )?;
                                    return Ok(audit::shadow_reply());
                                }
                                if tail_writer && Instant::now() < event.deadline() {
                                    tail_active.store(true, Ordering::Release);
                                }
                                let mut invocation = match native_environment {
                                    Some(environment) => {
                                        event.invoke_with_native_environment(&step, &environment)
                                    }
                                    None => event.invoke(&step),
                                }
                                .map_err(|_| rejected("step_rejected"))?;
                                let mut execution_failed =
                                    invocation.record.provider_execution_failed;
                                let replacement = match self.adopt_input(
                                    instance_id,
                                    event,
                                    original,
                                    &mut invocation,
                                    rewrite,
                                    index + 1 == step_count as usize,
                                ) {
                                    Ok(input) => input,
                                    Err(_) => {
                                        invocation.result = Err(aw_host::Failure::Protocol(
                                            aw_provider::Error::Invalid(
                                                "input replacement adoption failed",
                                            ),
                                        ));
                                        invocation.failure_action =
                                            Some(aw_host::FailureAction::Block);
                                        execution_failed = false;
                                        None
                                    }
                                };
                                let (mut record, mut result) = audit::invocation(invocation);
                                if result["effects"].as_array().is_some_and(|effects| {
                                    effects
                                        .iter()
                                        .any(|effect| effect["type"] == "replace_input")
                                }) {
                                    result["effects"] = serde_json::json!([]);
                                }
                                if let Some(input) = replacement {
                                    result["input_replacement"] = input.input;
                                    result["replacement_json"] = json!(input.raw);
                                }
                                self.record_stop_reply(
                                    key,
                                    event,
                                    original,
                                    &step,
                                    &mut record,
                                    &result,
                                )?;
                                self.audit.append(key, record)?;
                                // Retained expiry replies and adoption errors have no audited
                                // execution failure to acknowledge to a resident client.
                                if writer && writers.count_ones() > 1 {
                                    if automatic && cancelled.load(Ordering::Acquire) {
                                        return Err(rejected("event_cancelled_or_expired"));
                                    }
                                    result = result_reply(
                                        event,
                                        result,
                                        index + 1 == step_count as usize,
                                    )?;
                                }
                                if execution_failed && result["status"] == "error" {
                                    result["execution_failed"] = json!(true);
                                }
                                if let Some(timeout) = approval_timeout {
                                    let state = rewrite.lock().map_err(|_| rejected("input_replacement_state"))?;
                                    return self.settle_approval_step((key, original, execution), timeout, result, permission_metadata, approval_denied, state.replacement.as_ref());
                                }
                                if result["effects"].as_array().is_some_and(|effects| effects.iter().any(|e| e["type"] == "ask")) {
                                    result["effects"] = json!([{"type":"block","reason_code":"provider_decision_approval_required"}]);
                                }
                                Ok(result)
                            })();
                            if result.is_err() {
                                fail_step(bit);
                            }
                            // Writers are serialized. Leave settlement armed if the
                            // worker reached expiry before the event loop woke up.
                            if tail_writer
                                && (result.is_err() || Instant::now() < event.deadline())
                            {
                                tail_active.store(false, Ordering::Release);
                            }
                            completed_mask.fetch_or(bit, Ordering::Release);
                            drop(call);
                            deliver(worker_reply, result);
                        });
                        match child {
                            Ok(child) => children.push(child),
                            Err(_) => overload(reply),
                        }
                    }
                }
            }
            if !automatic || !shadow_reserved.load(Ordering::Acquire) {
                cancelled.store(true, Ordering::Release);
            }
            for child in children {
                panicked |= child.join().is_err();
            }
            // A callback can finish during cancellation or expiry.
            let callbacks_done = completed_steps.load(Ordering::Acquire) == step_count;
            context.close();
            let status = if panicked {
                "worker_failed"
            } else if close.is_some() {
                "closed"
            } else if automatic && callbacks_done {
                "completed"
            } else if self.stopped.load(Ordering::Acquire) {
                "stopped"
            } else if Instant::now() >= event.deadline() {
                "expired"
            } else {
                "cancelled"
            };
            if self.discard_approval(key, &mut retirement).is_err() {
                self.stopped.store(true, Ordering::Release);
            }
            let completed = self.retire_event(
                (key, instance_id),
                event,
                &claimed,
                status,
                automatic,
                execution,
            );
            // A poll can queue after cancellation but before retirement removes
            // the event. Disconnect its reply channel before any cleanup I/O.
            drop(receiver);
            if panicked {
                self.stopped.store(true, Ordering::Release);
            }
            self.audit.release(key);
            if let Some((reply, result)) =
                final_reply.lock().unwrap_or_else(|e| e.into_inner()).take()
            {
                let retired = completed
                    .as_ref()
                    .map_err(|_| rejected("event_retirement_failed"));
                publish(reply, retired.and(result));
            }
            if let Some(reply) = close {
                let _ = reply
                    .send(completed.map(|evidence| json!({"closed": true, "evidence": evidence})));
            }

            if automatic && callbacks_done && shadow_reserved.load(Ordering::Acquire) {
                self.evaluate_shadows(key, instance_id, event, execution, cancelled);
            } else if let Some(worker) = shadow_worker {
                let _ = worker.join();
            } else if has_shadows {
                drop(reservation);
                let reason = if let Some(reason) = retirement.skip_reason() {
                    reason
                } else if Instant::now() >= event.deadline() {
                    "event_budget"
                } else if callbacks_done && !shadow_reserved.load(Ordering::Acquire) {
                    "shadow_busy"
                } else if callbacks_done {
                    "event_closed"
                } else {
                    "callback_incomplete"
                };
                self.audit.shadow.write(
                    key,
                    audit::shadow::unassessed(event.shadow_steps(), reason)
                        .into_iter()
                        .collect(),
                );
            }
            // All native replies are published and both registries are unlocked.
            // The Service already joins this worker on shutdown.
            retirement.notify(self);
        });
    }

    fn spawn_call<'scope>(
        &self,
        scope: &'scope thread::Scope<'scope, '_>,
        run: impl FnOnce() + Send + 'scope,
    ) -> std::io::Result<thread::ScopedJoinHandle<'scope, ()>> {
        #[cfg(test)]
        if self
            .resources
            .fail_call_spawn
            .swap(false, Ordering::Relaxed)
        {
            return Err(std::io::ErrorKind::WouldBlock.into());
        }
        thread::Builder::new().spawn_scoped(scope, run)
    }
}

pub(super) struct CallGuard<'a>(&'a AtomicU64);

impl<'a> CallGuard<'a> {
    pub(super) fn reserve(counter: &'a AtomicU64, limit: usize) -> Option<Self> {
        counter
            .fetch_update(Ordering::AcqRel, Ordering::Acquire, |n| {
                (n < limit as u64).then_some(n + 1)
            })
            .ok()
            .map(|_| Self(counter))
    }
}

impl Drop for CallGuard<'_> {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::AcqRel);
    }
}

fn clear_fault(reply: &mut Value) {
    reply["kind"] = json!("provider");
    reply["status"] = json!("ok");
    for key in ["failure", "failure_detail", "failure_action"] {
        reply[key] = Value::Null;
    }
}

// Keep the actual per-step outcome in the journal. Only the last native
// callback may publish a replacement or deferred withholding across a skip.
fn result_reply(event: &aw_host::Event<'_>, mut reply: Value, last: bool) -> Result<Value> {
    let recoverable_report = reply["failure_action"] == "report"
        && aw_adapter::callback::recoverable_provider_fault(&reply);
    if reply["status"] != "ok" && !recoverable_report {
        return Ok(reply);
    }
    if !last && !recoverable_report {
        reply["effects"]
            .as_array_mut()
            .ok_or_else(|| rejected("result_view_invalid"))?
            .retain(|effect| effect["type"] != "replace_result");
        return Ok(reply);
    }
    match event
        .result_state()
        .map_err(|_| rejected("result_view_invalid"))?
    {
        aw_host::ResultState::Deferred(reason) => {
            clear_fault(&mut reply);
            reply["effects"] = json!([]);
            if last {
                reply["withheld"] = json!(reason);
            }
        }
        aw_host::ResultState::Checked(replacement) if last => {
            if let Some(effect) = replacement {
                let effects = reply["effects"]
                    .as_array_mut()
                    .ok_or_else(|| rejected("result_view_invalid"))?;
                if !effects.iter().any(|e| e["type"] == "replace_result") {
                    effects.push(effect);
                    clear_fault(&mut reply);
                }
            }
            reply["checked"] = json!(true);
        }
        _ => {}
    }
    Ok(reply)
}
