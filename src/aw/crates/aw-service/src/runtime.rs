//! Bounded instances and event workers; each worker borrows one Host on its own stack.

use crate::{
    audit::{self, Audit},
    launch_service::config_revision,
    rejected, Capabilities, EventHandle, Identity, Result,
};
use aw_core::admission::{AdmissionEngine, AdmissionError};
use aw_host::{Host, ProcessContext};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    path::Path,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc::{self, SyncSender},
        Arc, Mutex, MutexGuard,
    },
    thread::{self, JoinHandle},
    time::Instant,
};

mod approval;
mod binding;
mod dispatch;
mod event_loop;
mod evidence;
mod expired;
pub(crate) mod facts;
mod hooks;
mod input;
mod invocations;
mod lifecycle;
pub(crate) mod limits;
mod maintenance;
mod policy;
pub(crate) mod process;
mod provider_binding;
mod registration;
mod scopes;
mod sdk;
mod sdk_control;
mod submissions;

use crate::MAX_STEPS_PER_BINDING as MAX_STEPS;

const CLEANUP_UNCONFIRMED: &str = "instance_cleanup_unconfirmed";

struct Instance {
    run: Option<crate::RunOutcome>,
    managed_process: Option<process::Process>,
    native_facts: Arc<Mutex<facts::NativeFacts>>,
    bytes: Vec<u8>,
    context: ProcessContext,
    reload: Option<policy::Reload>,
    policy_update: Arc<Mutex<()>>,
    release: Arc<Mutex<()>>,
    approval_cleanup_unconfirmed: Arc<AtomicBool>,
    // A failed release can also be due to a child. Stop automatic retries for both.
    maintenance_blocked: bool,
    host: Arc<Host>,
    routes: Option<Arc<aw_core::routes::PreparedRoutes>>,
    closing: bool,
    hooks: Arc<Mutex<BTreeMap<String, hooks::Lease>>>,
    hook_open: Arc<Mutex<()>>,
    invocations: Arc<Mutex<invocations::State>>,
    observation: Option<Arc<evidence::Observation>>,
}

enum EventInput<'a> {
    Reported(Option<crate::ResultStatus>),
    Native(Vec<u8>, Option<&'a process::Process>),
}

struct EventEntry {
    instance_id: String,
    sender: SyncSender<Job>,
    cancelled: Arc<AtomicBool>,
    context: Arc<evidence::Cell>,
}

enum Job {
    Wake,
    Resume {
        request_id: String,
        raw: String,
        cwd: Value,
        reply: SyncSender<Result<Value>>,
    },
    Completion {
        value: Value,
        input: Vec<u8>,
        reply: SyncSender<Result<Value>>,
    },
    Invoke {
        step: String,
        native_environment: Option<BTreeMap<std::ffi::OsString, std::ffi::OsString>>,
        reply: SyncSender<Result<Value>>,
    },
    Close {
        reply: SyncSender<Result<Value>>,
    },
}

pub(crate) struct Runtime {
    approvals: approval::Broker,
    pub(crate) identity: Identity,
    bytes: Vec<u8>,
    admission: AdmissionEngine,
    pub(crate) limits: limits::Limits,
    pub(crate) resources: limits::Resources,
    pub(crate) stopped: Arc<AtomicBool>,
    pub(crate) audit: Audit,
    instances: Mutex<BTreeMap<String, Option<Instance>>>,
    events: Mutex<BTreeMap<String, EventEntry>>,
    expired: Mutex<BTreeMap<String, expired::ExpiredEvent>>,
    workers: Mutex<Vec<JoinHandle<()>>>,
    next: AtomicU64,
    calls: AtomicU64,
    shadow: Mutex<Option<event_loop::ShadowEvent>>,
    contexts: evidence::Contexts,
    owners: Mutex<BTreeMap<String, scopes::Owner>>,
    sdk_controls: sdk_control::Registry,
    registrations: Mutex<BTreeMap<String, Arc<registration::Record>>>,
}

// A separate call slowed policy revision lookups in AArch64 release builds.
#[inline(always)]
fn lock_state<T>(state: &Mutex<T>) -> Result<MutexGuard<'_, T>> {
    state.lock().map_err(|_| rejected("state_poisoned"))
}

impl Runtime {
    #[cfg(test)]
    pub(crate) fn new(
        bytes: Vec<u8>,
        directory: &Path,
        stopped: Arc<AtomicBool>,
    ) -> Result<Arc<Self>> {
        let configuration = aw_config::Validator::new()?.parse(&bytes)?;
        Self::from_configuration(bytes, &configuration, directory, stopped)
    }

    pub(crate) fn from_configuration(
        bytes: Vec<u8>,
        configuration: &aw_config::Configuration,
        directory: &Path,
        stopped: Arc<AtomicBool>,
    ) -> Result<Arc<Self>> {
        let generation = std::fs::read_to_string("/proc/sys/kernel/random/uuid")?
            .trim()
            .to_owned();
        let revision = config_revision(&bytes);
        let admission = AdmissionEngine::new().map_err(|error| match error {
            AdmissionError::Configuration(error) => error.into(),
            AdmissionError::Rejected(_) => rejected("binding_preflight"),
        })?;
        let contexts = evidence::Contexts::new(configuration)?;
        let limits = limits::Limits::from_configuration(configuration)?;
        Ok(Arc::new(Self {
            approvals: approval::Broker::default(),
            contexts,
            limits,
            resources: limits::Resources::default(),
            owners: Mutex::new(BTreeMap::new()),
            registrations: Mutex::new(BTreeMap::new()),
            sdk_controls: sdk_control::Registry::default(),
            identity: Identity {
                generation,
                config_revision: revision,
            },
            bytes,
            admission,
            stopped,
            audit: Audit::new(directory)?,
            instances: Mutex::new(BTreeMap::new()),
            events: Mutex::new(BTreeMap::new()),
            expired: Mutex::new(BTreeMap::new()),
            workers: Mutex::new(Vec::new()),
            next: AtomicU64::new(1),
            calls: AtomicU64::new(0),
            shadow: Mutex::new(None),
        }))
    }

    fn identifier(&self) -> Result<String> {
        let next = self
            .next
            .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |n| n.checked_add(1))
            .map_err(|_| rejected("id_exhausted"))?;
        Ok(format!(
            "{:x}",
            Sha256::digest(format!("{}:{next}", self.identity.generation))
        ))
    }

    fn prepare(
        &self,
        bytes: &[u8],
        key: &str,
        target: &str,
        capabilities: Capabilities,
        context: ProcessContext,
        limit: (Instant, &AtomicBool),
    ) -> Result<Host> {
        let (deadline, cancelled) = limit;
        // Reject excessive metadata and step counts before journaling or Provider discovery.
        if target.len() > 128
            || capabilities.version.len() > 128
            || capabilities.entrypoint.len() > 128
        {
            return Err(rejected("binding_metadata_limit"));
        }
        let candidate = self
            .admission
            .preflight(bytes, target, capabilities.into())
            .map_err(|error| match error {
                AdmissionError::Configuration(error) => error.into(),
                AdmissionError::Rejected(_) => rejected("binding_preflight"),
            })?;
        if candidate.requirements().len() > MAX_STEPS {
            return Err(rejected("step_limit"));
        }
        self.audit.claim(key, json!({"kind": "preparation", "identity": self.identity, "instance_id": key, "binding_id": target}))?;
        let result = (|| {
            let host =
                Host::discover(&candidate, context, deadline, cancelled).and_then(|prepared| {
                    let policy = match self.admission.admit(candidate, prepared.evidence()) {
                        Ok(policy) => policy,
                        Err(error) => return Err(prepared.into_failure(error.into())),
                    };
                    if cancelled.load(Ordering::Acquire) {
                        return Err(prepared
                            .into_failure(aw_host::Error::Execution(aw_exec::Error::Cancelled)));
                    }
                    if Instant::now() >= deadline {
                        return Err(prepared.into_failure(aw_host::Error::Execution(
                            aw_exec::Error::DeadlineExceeded,
                        )));
                    }
                    Host::from_admitted(policy, prepared)
                });
            match host {
                Ok(host) => {
                    let mut result = json!({"phase": "closed", "status": "ok", "calls": host.preparation().iter().map(audit::call).collect::<Vec<_>>()});
                    if !host.degraded_preparation().is_empty() {
                        result["status"] = json!("degraded");
                        result["degraded"] = host.degraded_preparation().iter().map(|failed|
                            json!({"status":"error", "failure_action":"report", "failure":audit::failure_kind(&failed.failure), "call":audit::call(&failed.record)})
                        ).collect();
                    }
                    self.audit.append(key, result)?;
                    Ok(host)
                }
                Err(error) => {
                    self.audit.append(key, json!({"phase": "closed", "status": "error", "calls": audit::preparation(&error)}))?;
                    Err(crate::Error::Attempt {
                        code: if error.provider_version_mismatch() {
                            "provider_protocol_version_mismatch"
                        } else {
                            "preparation_failed"
                        }
                        .into(),
                        audit_key: key.into(),
                    })
                }
            }
        })();
        self.audit.release(key);
        result
    }

    fn open(
        self: &Arc<Self>,
        instance_id: String,
        value: Value,
        input: EventInput,
        deadline: Instant,
        cancelled: Arc<AtomicBool>,
    ) -> Result<Value> {
        let instances = lock_state(&self.instances)?;
        let instance = instances
            .get(&instance_id)
            .and_then(Option::as_ref)
            .filter(|instance| !instance.closing)
            .ok_or_else(|| rejected("unknown_or_draining_instance"))?;
        provider_binding::reject_callback_identity(&value["native"], &instance_id)?;
        if value.get("identity").is_some() {
            return Err(rejected("event_identity_conflict"));
        }
        let (native_input, declared_status, peer) = match input {
            EventInput::Reported(status) => (None, status, None),
            EventInput::Native(bytes, peer) => (Some(bytes), None, peer),
        };
        let result_status = if native_input.is_none() {
            facts::reported_result_status(
                &instance.host.capabilities().adapter,
                &value,
                declared_status,
            )?
        } else {
            None
        };
        let execution = self.event_execution(instance, &instance_id, &value, peer)?;
        let (provider_identity, root_process) = self.provider_identity(&instance_id, &instances)?;
        let lifecycle = value["name"]
            .as_str()
            .is_some_and(aw_adapter::callback::uses_receipt);
        let mut invocation_protocol = if native_input.is_none() {
            if lifecycle {
                return Err(rejected("native_lifecycle_callback_required"));
            }
            let state = instance
                .invocations
                .lock()
                .map_err(|_| rejected("state_poisoned"))?;
            if state.ledger.is_some() {
                return Err(rejected("invocation_correlated_event_required"));
            }
            Some(state)
        } else {
            None
        };
        let prompt_selected = value["name"] == "permission.request"
            && instance
                .routes
                .as_ref()
                .is_some_and(|r| r.matches_permission_prompt(&value));
        let approval_timeout = value["name"]
            .as_str()
            .and_then(|name| instance.routes.as_ref()?.event(name)?.approval_timeout_ms())
            .map(std::time::Duration::from_millis);
        let host = Arc::clone(&instance.host);
        if value["agent"]["instance_id"] != instance_id {
            return Err(rejected("event_instance_mismatch"));
        }
        let policy = host.configuration().as_value().clone();
        let metadata = if lifecycle {
            self.lifecycle_metadata(instance, &instance_id, &value)?
        } else {
            facts::event_metadata(&value)?
        };
        let key = if lifecycle {
            let key = self.lifecycle_key(&instance_id, &hooks::event_correlation(&value)?)?;
            if self.audit.lifecycle_claimed(&key)? {
                return self.reopen_stop(&key, &value);
            }
            key
        } else {
            self.identifier()?
        };
        let reported_event = if let Some(status) = result_status {
            let association = evidence::association(&host.capabilities().adapter, &value, None);
            let fact = self.hook_fact(
                &key,
                &host,
                &instance_id,
                &value,
                &association,
                Some(status),
            )?;
            if declared_status.is_some() && fact.is_none() {
                return Err(rejected("public_event_invalid"));
            }
            fact
        } else {
            None
        };
        let context = Arc::new(evidence::Cell::default());
        let (sender, receiver) = mpsc::sync_channel(MAX_STEPS + 1);
        let (ready, result) = mpsc::sync_channel(1);
        {
            let mut events = lock_state(&self.events)?;
            // Close checks this registry after marking the shared correlation;
            // it must not acknowledge cleanup before a late registration.
            if cancelled.load(Ordering::Acquire) {
                return Err(rejected("event_cancelled"));
            }
            let expired = lock_state(&self.expired)?;
            if lifecycle && (events.contains_key(&key) || expired.contains_key(&key)) {
                return Err(rejected("native_event_closed"));
            }
            if events.len() + expired.len() >= self.limits.events {
                return Err(self.overload("event_limit"));
            }
            events.insert(
                key.clone(),
                EventEntry {
                    instance_id: instance_id.clone(),
                    sender: sender.clone(),
                    cancelled: Arc::clone(&cancelled),
                    context: Arc::clone(&context),
                },
            );
            if let Some(state) = invocation_protocol.as_mut() {
                // Commit protocol use with the reserved event slot.
                state.legacy_used = true;
            }
        }
        let session_worker = execution
            .as_ref()
            .and_then(|claim| claim.session_worker(instance));
        drop(invocation_protocol);
        drop(instances);
        let runtime = Arc::clone(self);
        let thread_key = key.clone();
        let worker = thread::Builder::new().name("aw-event".into()).spawn(move || {
            let _session_worker = session_worker;
            let automatic = native_input.is_some();
            let association = evidence::association(&host.capabilities().adapter, &value, native_input.as_deref());
            let candidate = value.clone();
            let ordered = approval_timeout.is_some() || automatic && ((value["name"] == "tool.before" && host.steps().iter().any(|step| step.event == "tool.before" && step.execution.replaces_input())) || aw_adapter::completion::ordered_after(&host.capabilities().adapter, &value,
                host.steps().iter().any(|step| step.event == "tool.after" && step.execution.replaces_result())));
            let binding_active = || runtime.check_provider_admission(&instance_id, execution.as_ref(), &thread_key).is_ok();
            let obligation_audit = |update: aw_host::ObligationUpdate<'_>| runtime.audit.obligation(&thread_key, update).is_ok();
            let event = match native_input {
                Some(input) => host.hook_event(value, input, deadline, &cancelled),
                None => host.event(value, deadline, &cancelled),
            }.and_then(|event| event.with_identity(provider_identity)).map_err(|_| rejected("event_invalid")).and_then(|event| {
                match runtime.provider_binding(&host, &instance_id, &candidate, &association, execution.as_ref())? {
                    Some(binding) => event.with_binding(binding, &binding_active).map_err(|_| rejected("event_invalid")),
                    None => Ok(event),
                }
            });
            match event {
                Ok(event) => {
                    let process = || root_process.as_ref()?.provider_reference();
                    let event = if candidate["name"] == "tool.after" {
                        let adapter = &host.capabilities().adapter;
                        let (on_fault, unprojected) =
                            aw_adapter::callback::result_withholding(adapter);
                        event
                            .with_result_pointers(aw_adapter::projection::replacement_paths(adapter, &candidate))
                            .with_result_withholding(on_fault, unprojected)
                    } else {
                        event
                    };
                    let event = event
                        .with_process_identity(&process)
                        .with_incomplete_result(aw_adapter::projection::incomplete_result(&candidate))
                        .with_obligation_audit(&obligation_audit);
                    let seed = runtime.contexts.seed(json!({
                        "generation":runtime.identity.generation,"config_revision":host.revision(),
                        "binding_id":host.target(),"instance_id":instance_id,"event_id":thread_key,
                        "adapter":host.capabilities().adapter,
                    }), &candidate, association.clone(), event.deadline(), &policy).and_then(|seed| context.initialize(seed));
                    let candidate_revision = match seed {
                        Ok(revision) => revision,
                        Err(error) => {
                            let _ = ready.send(Err(error));
                            context.close();
                            runtime.remove_live_event(&thread_key, &cancelled);
                            return;
                        }
                    };
                    let mut handle = EventHandle { event_id: thread_key.clone(), instance_id: instance_id.clone(), steps: event.callback_steps().into_iter().map(|step| step.step_id.clone()).collect(), candidate_revision };
                    if approval_timeout.is_some() && candidate["name"] == "permission.request" {
                        handle.steps.push(aw_core::routes::PERMISSION_STEP.into());
                    }
                    let public_event = if lifecycle {
                        Ok(None)
                    } else if result_status.is_some() {
                        Ok(reported_event)
                    } else {
                        runtime.hook_fact(&thread_key, &host, &instance_id, &candidate, &association, None)
                    };
                    let claimed = public_event.and_then(|public_event| {
                        let mut plan = json!({"kind": "event", "identity": runtime.identity,
                            "instance_id": instance_id, "binding_id": host.target(), "policy_revision":host.revision(), "host_event_id": event.id(), "event": metadata});
                        if let Some(event) = public_event { plan["executionEvent"] = event; }
                        else { plan["publicProjectionGap"] = json!(if lifecycle {
                            "aw.lifecycle_projection_unavailable"
                        } else { "aw.native_metadata_unavailable" }); }
                        lifecycle::mark_stop_plan(&candidate, &handle, &mut plan)?;
                        if lifecycle {
                            runtime.audit.claim_lifecycle(&thread_key, plan)
                        } else {
                            runtime.audit.claim(&thread_key, plan)
                        }
                    });
                    match claimed {
                        Ok(_) => {
                            if let Err(error) = context.seed().ok_or_else(|| rejected("context_not_ready")).and_then(|seed| runtime.observe_seed(&instance_id, seed)) {
                                let _ = ready.send(Err(error));
                            } else {
                                let _ = ready.send(Ok(json!(handle)));
                            }
                            runtime.event_loop((&thread_key, &instance_id, &candidate), &event, (&cancelled, &context, execution.as_ref()), (sender, receiver), automatic, ordered, approval_timeout, prompt_selected);
                        }
                        Err(error) => { let _ = ready.send(Err(error)); }
                    }
                }
                Err(error) => { let _ = ready.send(Err(error)); }
            }
            context.close();
            runtime.remove_live_event(&thread_key, &cancelled);
        });
        match worker {
            Ok(worker) => self
                .workers
                .lock()
                .map_err(|_| rejected("state_poisoned"))?
                .push(worker),
            Err(error) => {
                lock_state(&self.events)?.remove(&key);
                return Err(error.into());
            }
        }
        result
            .recv_timeout(deadline.saturating_duration_since(Instant::now()))
            .map_err(|_| rejected("event_open_timeout"))?
    }

    pub(crate) fn maintain(&self, shutdown: bool) -> Result<()> {
        if !shutdown {
            self.maintain_scopes()?;
        }
        if shutdown {
            self.stopped.store(true, Ordering::Release);
            let mut events = lock_state(&self.events)?;
            for entry in events.values() {
                entry.cancelled.store(true, Ordering::Release);
            }
            self.cancel_shadow(|_| true)?;
            // Each worker keeps a sender and checks cancellation after at most 20 ms of idle wait.
            events.clear();
            lock_state(&self.expired)?.clear();
        }
        if shutdown {
            self.stop_observations()?;
        }
        let mut workers = self
            .workers
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let mut retained = Vec::new();
        let mut failed = false;
        for worker in workers.drain(..) {
            if shutdown || worker.is_finished() {
                failed |= worker.join().is_err();
            } else {
                retained.push(worker);
            }
        }
        *workers = retained;
        if failed {
            return Err(rejected("event_worker_failed"));
        }
        Ok(())
    }
}
