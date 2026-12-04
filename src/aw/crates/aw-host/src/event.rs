//! One shared event budget and once-only step claims; scheduling belongs to the Adapter.

use crate::{
    check, decision::step_configuration, identifier, positive, BindingContext, Error, Exchange,
    Failure, FailureAction, Host, Invocation, Method, ObligationUpdate, StepOutput, StepTrace,
};
use aw_core::admission::{AdmittedStep, StepExecution};
use aw_provider::{
    EventGate, GateKind, IdentityContext, MutationSlot, Reply, MAX_DEPTH, MAX_MESSAGE_BYTES,
    VERSION,
};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsString,
    sync::{atomic::AtomicBool, Mutex, OnceLock},
    time::{Duration, Instant},
};

type ResultProjection = fn(&mut Value) -> Result<(), aw_provider::Error>;

struct BoundContext<'a> {
    identity: BindingContext,
    active: &'a (dyn Fn() -> bool + Sync),
}

/// A local event tied to one prepared Host and one absolute deadline.
///
/// Invoke configured steps serially or concurrently according to native Adapter
/// semantics. Every step may be claimed once; failed attempts are not retried.
/// The caller must collect all required results before admitting a native submission or dispatching a tool.
pub struct Event<'a> {
    pub(super) host: &'a Host,
    binding: Option<BoundContext<'a>>,
    identity: Option<IdentityContext>,
    pub(super) obligation_audit: Option<&'a (dyn Fn(ObligationUpdate<'_>) -> bool + Sync)>,
    value: Value,
    native_input: Option<Vec<u8>>,
    pub(super) gate: EventGate,
    pub(super) id: String,
    deadline: Instant,
    approval_wait_ns: std::sync::atomic::AtomicU64,
    pub(super) cancelled: &'a AtomicBool,
    claimed: Mutex<BTreeSet<String>>,
    callback: Mutex<Option<(Value, Vec<u8>)>>,
    validated: OnceLock<()>,
}

impl Host {
    /// Bind a normalized event to this Host, capping its budget by the caller deadline.
    ///
    /// The budget starts on entry, including local context checks. Supply the
    /// original callback deadline to count work performed before this call. Input
    /// is a locally constructed JSON value; invocation schema validation occurs
    /// before any step process starts. Adapter and configured binding must match.
    /// Instance, session, turn and tool IDs remain native data, not authenticated identity.
    ///
    /// # Errors
    /// Rejects expired/cancelled events, excessive input, mismatched Agent binding,
    /// disabled or unsupported events and invalid local budget/context data.
    /// Native steps require [`Self::hook_event`] with original callback input.
    pub fn event<'a>(
        &'a self,
        value: Value,
        deadline: Instant,
        cancelled: &'a AtomicBool,
    ) -> Result<Event<'a>, Error> {
        self.open(value, None, deadline, cancelled)
    }

    /// Bind the exact native callback bytes and normalized event to one shared budget.
    ///
    /// Native steps receive these bytes unchanged. Structured steps receive the
    /// normalized event and retain their regular protocol validation.
    ///
    /// # Errors
    /// Returns the same context/deadline errors as [`Self::event`], or an input limit.
    pub fn hook_event<'a>(
        &'a self,
        value: Value,
        native_input: Vec<u8>,
        deadline: Instant,
        cancelled: &'a AtomicBool,
    ) -> Result<Event<'a>, Error> {
        if native_input.len() > MAX_MESSAGE_BYTES {
            return Err(Error::Invalid("native input size limit"));
        }
        self.open(value, Some(native_input), deadline, cancelled)
    }

    fn open<'a>(
        &'a self,
        value: Value,
        native_input: Option<Vec<u8>>,
        deadline: Instant,
        cancelled: &'a AtomicBool,
    ) -> Result<Event<'a>, Error> {
        let started = Instant::now();
        check(deadline, cancelled)?;
        if value["agent"]["adapter"] != self.capabilities().adapter
            || value["agent"]["binding_id"] != self.target()
        {
            return Err(Error::Invalid(
                "event Agent does not match prepared binding",
            ));
        }
        let name = value["name"]
            .as_str()
            .ok_or(Error::Invalid("missing event name"))?;
        let spec = &self.configuration().as_value()["spec"];
        let configured = &spec["events"][name];
        let Some(gate) = EventGate::for_event(name) else {
            return Err(Error::Invalid("event was not enabled and admitted"));
        };
        if configured["enabled"] != true {
            return Err(Error::Invalid("event was not enabled and admitted"));
        }
        if native_input.is_none()
            && self
                .steps()
                .iter()
                .any(|step| step.event == name && matches!(step.execution, StepExecution::Native))
        {
            return Err(Error::Invalid(
                "native steps require original callback input",
            ));
        }
        let budget = configured
            .get("budget_ms")
            .unwrap_or(&spec["execution"]["default_event_budget_ms"]);
        let deadline = deadline.min(started + Duration::from_millis(positive(budget)?));
        // Check local Value depth before cloning or recursively encoding event data.
        let mut pending = vec![(&value, 0)];
        while let Some((value, depth)) = pending.pop() {
            if depth > MAX_DEPTH {
                return Err(Error::Invalid("event nesting limit"));
            }
            match value {
                Value::Object(values) => pending.extend(values.values().map(|v| (v, depth + 1))),
                Value::Array(values) => pending.extend(values.iter().map(|v| (v, depth + 1))),
                _ => {}
            }
        }
        if serde_json::to_vec(&value)
            .map_err(|_| Error::Invalid("event encoding failed"))?
            .len()
            > MAX_MESSAGE_BYTES
        {
            return Err(Error::Invalid("event size limit"));
        }
        check(deadline, cancelled)?;
        Ok(Event {
            host: self,
            binding: None,
            identity: None,
            obligation_audit: None,
            value,
            native_input,
            gate,
            id: identifier()?,
            deadline,
            approval_wait_ns: Default::default(),
            cancelled,
            claimed: Mutex::new(BTreeSet::new()),
            callback: Mutex::new(None),
            validated: OnceLock::new(),
        })
    }
}

impl<'a> Event<'a> {
    /// Attach the admitted instance and task context separately from callback data.
    ///
    /// # Errors
    /// Rejects an already attached context or conflicting instance or task identity.
    pub fn with_identity(mut self, identity: IdentityContext) -> Result<Self, Error> {
        let scope = identity.task_id.as_deref().unwrap_or(&identity.instance_id);
        if self.identity.is_some() || self.value["agent"]["instance_id"] != scope {
            return Err(Error::Invalid(
                "authoritative identity does not match event",
            ));
        }
        self.identity = Some(identity);
        Ok(self)
    }

    /// Attaches authority from the runtime that admitted the event and its owner.
    ///
    /// Local embedders must authenticate session, instance and task ownership
    /// before minting the context. The authority callback rechecks that
    /// admission before each action and before an enforcing decision returns.
    /// Native payloads never populate this field.
    ///
    /// # Errors
    /// Rejects a context for another instance and a repeated bind attempt.
    pub fn with_binding(
        mut self,
        binding: BindingContext,
        active: &'a (dyn Fn() -> bool + Sync),
    ) -> Result<Self, Error> {
        if self.binding.is_some() || self.value["agent"]["instance_id"] != binding.instance_id {
            return Err(Error::Invalid("authoritative binding does not match event"));
        }
        self.binding = Some(BoundContext {
            identity: binding,
            active,
        });
        Ok(self)
    }

    /// Attach the durable action journal owned by the caller.
    ///
    /// A true result acknowledges a completed persistent write. The Host
    /// refuses to start an obligation until its pending record is acknowledged.
    pub fn with_obligation_audit(
        mut self,
        audit: &'a (dyn Fn(ObligationUpdate<'_>) -> bool + Sync),
    ) -> Self {
        self.obligation_audit = Some(audit);
        self
    }

    /// Adopt an admitted first-step input before any policy or native Hook runs.
    ///
    /// The Adapter supplies native bytes with the same identity and revised arguments.
    /// Claims and the event deadline are retained; the input can change only once.
    ///
    /// # Errors
    /// Rejects out-of-order claims, unsupported events, invalid bounds or replay.
    pub fn input_view(&self, input: Value, native_input: Vec<u8>) -> Result<(), Error> {
        let raw = self.value["tool"]
            .get("raw_input_json")
            .map(|_| input.to_string());
        self.input_view_json(input, native_input, raw.as_deref())
    }

    /// Installs a checked rewrite with its exact Provider argument text.
    ///
    /// # Errors
    /// Rejects mismatched text and invalid or repeated rewrite claims.
    pub fn input_view_json(
        &self,
        input: Value,
        native_input: Vec<u8>,
        raw: Option<&str>,
    ) -> Result<(), Error> {
        let callbacks = self.callback_steps();
        let claimed = self
            .claimed
            .lock()
            .map_err(|_| Error::Invalid("step claim poisoned"))?;
        let replaces_input = |step: &&AdmittedStep| {
            claimed.contains(&step.step_id) && step.execution.replaces_input()
        };
        let initial = claimed.len() == 1 && callbacks.first().is_some_and(replaces_input);
        let terminal = callbacks.last().is_some_and(replaces_input)
            && callbacks.iter().all(|step| claimed.contains(&step.step_id));
        if self.gate.mutation_slot() != Some(MutationSlot::PreToolInput)
            || self.native_input.is_none()
            || !(initial || terminal)
            || self.value["tool"]["input"]
                .as_object()
                .zip(input.as_object())
                .is_none_or(|(original, candidate)| {
                    original.keys().any(|key| !candidate.contains_key(key))
                })
        {
            return Err(Error::Invalid(
                "invalid input replacement claim or arguments",
            ));
        }
        let mut callback = self
            .callback
            .lock()
            .map_err(|_| Error::Invalid("callback view poisoned"))?;
        if callback.is_some() {
            return Err(Error::Invalid("input was already replaced"));
        }
        let mut value = self.value.clone();
        if let Some(text) = raw {
            if serde_json::from_str::<Value>(text).ok().as_ref() != Some(&input) {
                return Err(Error::Invalid("invalid revised input snapshot"));
            }
            value["tool"]["raw_input_json"] = Value::String(text.into());
        }
        value["tool"]["input"] = input;
        value["native"] = serde_json::from_slice(&native_input)
            .map_err(|_| Error::Invalid("invalid revised native input"))?;
        let candidate =
            self.host
                .hook_event(value, native_input, self.deadline(), self.cancelled)?;
        self.host.protocol.validate_event(&candidate.value)?;
        *callback = Some((
            candidate.value,
            candidate
                .native_input
                .ok_or(Error::Invalid("missing revised native input"))?,
        ));
        Ok(())
    }

    /// Select a later native completion view without renewing claims or budget.
    ///
    /// The Adapter must bind both views to the same original result. Only native
    /// completion metadata, its result view and its projection may differ.
    ///
    /// # Errors
    /// Rejects non-native/after events, changed identity or input, invalid bounds,
    /// an expired budget or a poisoned callback lock.
    pub fn completion_view(&self, value: Value, input: Vec<u8>) -> Result<(), Error> {
        if self.gate.mutation_slot() != Some(MutationSlot::PostToolResult)
            || self.native_input.is_none()
        {
            return Err(Error::Invalid(
                "completion view requires a native after event",
            ));
        }
        let candidate = self
            .host
            .hook_event(value, input, self.deadline(), self.cancelled)?;
        let mut bound = candidate.value.clone();
        bound["native"] = self.value["native"].clone();
        for field in ["result", "result_projection"] {
            if let Some(original) = self.value["tool"].get(field) {
                bound["tool"][field] = original.clone();
            } else if let Some(tool) = bound["tool"].as_object_mut() {
                tool.remove(field);
            }
        }
        if bound != self.value {
            return Err(Error::Invalid(
                "completion view changed event identity or input",
            ));
        }
        *self
            .callback
            .lock()
            .map_err(|_| Error::Invalid("callback view poisoned"))? = Some((
            candidate.value,
            candidate
                .native_input
                .ok_or(Error::Invalid("missing native completion input"))?,
        ));
        Ok(())
    }

    pub(super) fn check_binding(&self) -> Result<(), Failure> {
        let binding = self
            .binding
            .as_ref()
            .ok_or(Failure::Decision("authoritative_binding_unavailable"))?;
        if !(binding.active)() {
            return Err(Failure::Decision("authoritative_binding_expired"));
        }
        Ok(())
    }

    /// Process-local correlation ID shared by all attempts within this event.
    pub fn id(&self) -> &str {
        &self.id
    }

    /// Absolute event deadline shared by serial and parallel calls.
    pub fn deadline(&self) -> Instant {
        self.deadline
            + Duration::from_nanos(
                self.approval_wait_ns
                    .load(std::sync::atomic::Ordering::Acquire),
            )
    }

    /// Exclude a completed human approval wait from the retained evaluation budget.
    pub fn resume_after_approval(&self, elapsed: Duration) {
        self.approval_wait_ns.fetch_add(
            elapsed.as_nanos() as u64,
            std::sync::atomic::Ordering::Release,
        );
    }

    /// Execution gate contract bound to this event.
    pub fn gate(&self) -> EventGate {
        self.gate
    }

    /// Steps admitted for this event, retaining their configured order.
    pub fn steps(&self) -> impl Iterator<Item = &AdmittedStep> {
        let name = self.gate.event();
        self.host
            .steps()
            .iter()
            .filter(move |step| step.event == name)
    }

    /// Native callbacks needed to enforce this event or open a shadow-only event.
    pub fn callback_steps(&self) -> Vec<&AdmittedStep> {
        aw_core::routes::callback_steps(
            self.host.configuration().as_value(),
            self.host.steps(),
            self.gate.event(),
        )
    }

    /// Deferred steps over this event's final retained input or result.
    pub fn shadow_steps(&self) -> impl Iterator<Item = &AdmittedStep> {
        self.steps().filter(|step| self.is_shadow(step))
    }

    /// Whether the step uses deferred shadow evaluation.
    pub fn is_shadow(&self, step: &AdmittedStep) -> bool {
        aw_core::routes::is_shadow(self.host.configuration().as_value(), step)
    }

    /// Evaluate a shadow after the caller has completed the enforcing callbacks.
    ///
    /// The local deadline reserves child cleanup within the original event budget.
    /// The native normalizer can add a bounded candidate result projection to
    /// the private Provider request after the enforcing path settles.
    /// # Errors
    /// Rejects a non-shadow step, an unknown step or a duplicate invocation.
    pub fn invoke_shadow(
        &self,
        step_id: &str,
        deadline: Instant,
        project_result: fn(&mut Value) -> Result<(), aw_provider::Error>,
    ) -> Result<Invocation, Error> {
        if !self.shadow_steps().any(|step| step.step_id == step_id) {
            return Err(Error::Invalid("step is not admitted for shadow evaluation"));
        }
        self.invoke_with_environment(
            step_id,
            None,
            deadline.min(self.deadline()),
            Some(project_result),
        )
    }

    /// Execute one retained step, preserving failure details and its `on_error` action.
    ///
    /// Tool-selector misses retain their claim and return a neutral skipped result.
    /// No implicit shell, scheduling, retry or native action is performed. An empty
    /// effect list adds no restriction and never grants native permission. Cleanup
    /// failures remain transport failures even when `on_error` requests blocking.
    ///
    /// # Errors
    /// Returns a selection error for unknown/already claimed steps. All call failures,
    /// including pre-spawn cancellation/deadline, are recorded inside the invocation.
    pub fn invoke(&self, step_id: &str) -> Result<Invocation, Error> {
        self.invoke_with_environment(step_id, None, self.deadline(), None)
    }

    /// Execute a step with the complete environment observed by its native callback.
    ///
    /// Only native-hook steps use this snapshot, replacing their bound environment
    /// without restoring variables removed by the Agent. Structured Providers keep
    /// their prepared context. Environment bytes are not event data or call metadata.
    /// This method shares the original event deadline and once-only step claims.
    ///
    /// # Errors
    /// Returns the same selection errors as [`Self::invoke`]. Invalid native
    /// environments produce a recorded [`Failure::NativeEnvironment`] and consume
    /// the step claim, preserving its configured failure action.
    pub fn invoke_with_native_environment(
        &self,
        step_id: &str,
        environment: &BTreeMap<OsString, OsString>,
    ) -> Result<Invocation, Error> {
        self.invoke_with_environment(step_id, Some(environment), self.deadline(), None)
    }

    fn invoke_with_environment(
        &self,
        step_id: &str,
        environment: Option<&BTreeMap<OsString, OsString>>,
        deadline: Instant,
        project_result: Option<ResultProjection>,
    ) -> Result<Invocation, Error> {
        let step = self
            .steps()
            .find(|step| step.step_id == step_id)
            .ok_or(Error::Invalid("step was not admitted for this event"))?;
        let configured = step_configuration(self.host.configuration().as_value(), step)?;
        let shadow = configured["mode"] == "shadow";
        let decision = configured["decision"] == true;
        let mut trace = (shadow || decision).then(|| StepTrace {
            shadow,
            ..Default::default()
        });
        let provider = self
            .host
            .providers
            .get(&step.provider)
            .ok_or(Error::Invalid("prepared Provider is missing"))?;
        let mut record = self.host.record(
            &step.provider,
            if matches!(step.execution, StepExecution::Native) {
                Method::NativeHook
            } else {
                Method::Invoke
            },
            Some(&self.id),
            Some(&step.step_id),
        )?;
        if !self
            .claimed
            .lock()
            .map_err(|_| Error::Invalid("event step claim poisoned"))?
            .insert(step.step_id.clone())
        {
            return Err(Error::Invalid("step was already claimed for this event"));
        }
        let callback = self
            .callback
            .lock()
            .map_err(|_| Error::Invalid("callback view poisoned"))?
            .clone();
        let value = callback
            .as_ref()
            .map(|(value, _)| value)
            .unwrap_or(&self.value);
        // Missing identity is an invocation failure, never evidence of non-coverage.
        // Native hooks need the same normalized contract as structured Providers.
        let started = Instant::now();
        let selection = (|| -> Result<bool, Failure> {
            check(deadline, self.cancelled)?;
            if callback.is_none() {
                if self.validated.get().is_none() {
                    self.host.protocol.validate_event(&self.value)?;
                    let _ = self.validated.set(());
                }
            } else {
                self.host.protocol.validate_event(value)?;
            }
            let selected = step.matches_tool(value);
            if selected && decision && !shadow {
                self.check_binding()?;
            }
            check(deadline, self.cancelled)?;
            Ok(selected)
        })();
        record.elapsed = started.elapsed();
        let (record, result) = match selection {
            Err(error) => (record, Err(error)),
            Ok(false) => (record, Ok(StepOutput::Skipped)),
            Ok(true) => {
                let transport = self.host.transport(provider, deadline, self.cancelled);
                match &step.execution {
                    StepExecution::Native => {
                        let input = callback
                            .as_ref()
                            .map(|(_, input)| input)
                            .or(self.native_input.as_ref())
                            .ok_or(Error::Invalid("native callback input is missing"))?;
                        transport.native(record, input, environment)
                    }
                    StepExecution::Provider { effects, .. }
                    | StepExecution::Hook { effects, .. } => {
                        let request_id = record.request_id.clone();
                        let operation =
                            if let StepExecution::Provider { operation, .. } = &step.execution {
                                operation.as_str()
                            } else {
                                "invoke"
                            };
                        // Only steps evaluating a replacement receive a supplied projection.
                        let mut event = callback
                            .as_ref()
                            .map(|(value, _)| value)
                            .unwrap_or(&self.value)
                            .clone();
                        if self.gate.event() == "compact.before"
                            && !aw_config::requirements::includes_compaction_context(
                                self.host.configuration().as_value(),
                                &step.provider,
                            )
                        {
                            if let Some(fields) = event.as_object_mut() {
                                fields.remove("compaction_context");
                            }
                        }
                        let shadow_result = shadow
                            && configured["effects"].as_array().is_some_and(|effects| {
                                effects.iter().any(|effect| effect == "replace_result")
                            });
                        if !step.execution.replaces_result() && !shadow_result {
                            if let Some(tool) = event.get_mut("tool").and_then(Value::as_object_mut)
                            {
                                tool.remove("result_projection");
                            }
                        }
                        let binding = self
                            .binding
                            .as_ref()
                            .filter(|_| self.host.sends_binding(step))
                            .map_or(Value::Null, |binding| {
                                binding
                                    .identity
                                    .envelope(&self.id, &event, self.host.revision())
                            });
                        let mut request_identity = Value::Null;
                        let build = |budget_ms| {
                            if shadow_result {
                                if let Some(project) = project_result {
                                    project(&mut event)?;
                                }
                            }
                            let mut value = json!({
                                "api_version": VERSION, "method": "invoke", "request_id": request_id,
                                "operation": operation, "config_revision": self.host.revision(),
                                "budget_ms": budget_ms, "allowed_effects": effects,
                                "config": provider.config, "event": event,
                            });
                            if shadow {
                                value["allowed_effects"] = configured["effects"].clone();
                            }
                            if decision {
                                value["decision"] = Value::Bool(true);
                            }
                            if !binding.is_null() {
                                value["binding"] = binding.clone();
                            }
                            if matches!(step.execution, StepExecution::Hook { .. }) {
                                self.host.protocol.bind_hook_invocation(value)
                            } else {
                                let cwd = provider.command.cwd.to_str().ok_or(
                                    aw_provider::Error::Invalid("bound cwd requires UTF-8"),
                                )?;
                                value["event"]["cwd"] = Value::from(cwd);
                                let request = match &self.identity {
                                    Some(context) => {
                                        self.host.protocol.bind_runtime_invocation(value, context)
                                    }
                                    None => self.host.protocol.bind_invocation(value),
                                }?;
                                if decision {
                                    request_identity = request.as_value()["identity"].clone();
                                }
                                Ok(request)
                            }
                        };
                        let Exchange { record, result } =
                            if let StepExecution::Hook { reason_code, .. } = &step.execution {
                                transport.hook(record, build, reason_code.as_deref())
                            } else {
                                transport.exchange(record, build)
                            };
                        let result = result.and_then(|reply| match reply {
                            Reply::Invocation(mut outcome) => {
                                if let Some(trace) = &mut trace {
                                    trace.effect_types = outcome.as_value()["effects"]
                                        .as_array()
                                        .into_iter()
                                        .flatten()
                                        .filter_map(|effect| {
                                            effect["type"].as_str().map(str::to_owned)
                                        })
                                        .collect();
                                    if decision {
                                        self.settle_decision(
                                            step,
                                            configured,
                                            &mut outcome,
                                            &binding,
                                            &request_identity,
                                            trace,
                                        )?;
                                    } else {
                                        outcome.observe_only();
                                    }
                                }
                                Ok(StepOutput::Provider(outcome))
                            }
                            _ => Err(Failure::Protocol(aw_provider::Error::Invalid(
                                "unexpected invocation reply type",
                            ))),
                        });
                        (record, result)
                    }
                }
            }
        };
        let failure_action =
            result
                .is_err()
                .then_some(match (self.gate.kind(), step.on_error.as_str()) {
                    (GateKind::Lifecycle, _) => FailureAction::Report,
                    (_, "block") => FailureAction::Block,
                    (_, "withhold_result") => FailureAction::WithholdResult,
                    _ => FailureAction::Report,
                });
        Ok(Invocation {
            best_effort: configured["assurance"] == "best_effort",
            record,
            result,
            failure_action,
            trace,
        })
    }
}
