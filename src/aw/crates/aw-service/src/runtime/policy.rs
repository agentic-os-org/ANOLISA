//! Per-instance immutable policies; request admission and activation share one gate.

use super::{Instance, Runtime};
use crate::{rejected, Error, LifecyclePhase, Operation, Request, Result};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::Instant,
};

use super::process::Process;

mod execution;
#[cfg(test)]
mod tests;
pub(super) use execution::Execution;

#[derive(Default)]
pub(super) struct Reload {
    scope_only: bool,
    pub(super) resident: bool,
    pub(super) process: Option<Process>,
    ready: bool,
    pending_bridge: Option<u32>,
    process_audit: Option<String>,
    bridge_audit: Option<String>,
    session_hooks: BTreeMap<String, SessionHook>,
    requests: BTreeMap<String, u64>,
    tools: BTreeMap<String, u64>,
    next_claim: u64,
    pub(super) preparation_cancelled: Option<Arc<AtomicBool>>,
}

struct SessionHook {
    // Each event worker pins this lease until its Provider work and audit have settled.
    workers: Arc<()>,
    owner: Process,
    generation: u64,
}

impl Reload {
    // Language Sources open a Service scope for each session. The scope itself
    // pins the policy until release, including any pending approval.
    pub(super) fn for_sdk(process: Process) -> Self {
        Self {
            resident: true,
            scope_only: true,
            process: Some(process),
            ready: true,
            ..Self::default()
        }
    }

    fn reap_session_hooks(&mut self) {
        self.session_hooks.retain(|_, lease| {
            Arc::strong_count(&lease.workers) > 1 || lease.owner.check().is_ok()
        });
    }

    fn next_generation(&self) -> Result<u64> {
        self.next_claim
            .checked_add(1)
            .ok_or_else(|| rejected("lifecycle_identity_exhausted"))
    }

    fn admits_callback(&self, session_hook: bool) -> bool {
        self.ready
            && if session_hook {
                !self.session_hooks.is_empty()
            } else {
                !self.requests.is_empty() || !self.tools.is_empty()
            }
    }

    pub(super) fn admit_scope(&self, pid: u32) -> Result<()> {
        if !self.resident || !self.ready || (!self.scope_only && self.requests.is_empty()) {
            return Err(rejected("request_not_admitted"));
        }
        self.process
            .as_ref()
            .ok_or_else(|| rejected("process_not_associated"))?
            .corroborate(pid)
    }

    pub(super) fn admit_gateway_scope(&self, pid: u32) -> Result<()> {
        if !self.ready {
            return Err(rejected("bridge_not_ready"));
        }
        self.process
            .as_ref()
            .ok_or_else(|| rejected("process_not_associated"))?
            .matches(pid)
    }
}

impl Runtime {
    pub(super) fn enable_reload(&self, id: &str) -> Result<Value> {
        let mut instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let instance = instance(&mut instances, id)?;
        let resident = self.resident_root(id)?;
        if instance.reload.is_some() {
            return Err(rejected("reload_already_enabled"));
        }
        if resident {
            aw_adapter::reload::resident_supported(instance.host.capabilities())
                .map_err(|_| rejected("unsupported"))?;
            self.no_scope_children(id)?;
        } else {
            aw_adapter::reload::supported(instance.host.capabilities())
                .map_err(|_| rejected("unsupported"))?;
        }
        instance.reload = Some(Reload {
            resident,
            ..Reload::default()
        });
        Ok(json!({"reloadable":true,"policy_revision":instance.host.revision()}))
    }

    pub(super) fn associate_process(&self, id: &str, pid: u32) -> Result<Value> {
        let process = Process::read(pid)?.watch()?;
        let mut instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let state = instance(&mut instances, id)?
            .reload
            .as_mut()
            .ok_or_else(|| rejected("unsupported"))?;
        if state.resident || self.native_root(id)? {
            self.check_scope_cleanup(id)?;
            self.corroborate_scope_root(id, pid)?;
        }
        if state.process.is_some() {
            return Err(rejected("process_already_associated"));
        }
        if let Some(pid) = state.pending_bridge {
            process.corroborate(pid)?;
        }
        let key = self.lifecycle_record(
            "process_association",
            id,
            json!({"process":process.metadata(),"native_bridge_pid":state.pending_bridge}),
        )?;
        state.ready = state.pending_bridge.is_some();
        state.pending_bridge = None;
        state.process_audit = Some(key);
        state.process = Some(process);
        Ok(json!({"associated":true}))
    }

    pub(super) fn lifecycle(
        &self,
        id: &str,
        pid: u32,
        phase: LifecyclePhase,
        key: &str,
    ) -> Result<Value> {
        if key.len() > 512 || key.chars().any(char::is_control) {
            return Err(rejected("lifecycle_identity"));
        }
        let mut instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let instance = instance(&mut instances, id)?;
        let state = instance
            .reload
            .as_mut()
            .ok_or_else(|| rejected("unsupported"))?;
        if state.resident || self.native_root(id)? {
            self.check_scope_cleanup(id)?;
            self.corroborate_scope_root(id, pid)?;
        }
        if matches!(phase, LifecyclePhase::Ready) && state.process.is_none() {
            if !key.is_empty() || state.pending_bridge.is_some() {
                return Err(rejected("bridge_already_ready"));
            }
            Process::read(pid)?;
            // Spawn and native startup can race. The launcher must corroborate
            // this pending registration before readiness or request admission.
            state.pending_bridge = Some(pid);
            return Ok(json!({"ready":false}));
        }
        state
            .process
            .as_ref()
            .ok_or_else(|| rejected("process_not_associated"))?
            .corroborate(pid)?;
        match phase {
            LifecyclePhase::Ready => {
                if !key.is_empty() || (state.ready && !state.resident) {
                    return Err(rejected("bridge_already_ready"));
                }
                if state.ready {
                    return Ok(json!({"policy_revision":instance.host.revision(),"ready":true}));
                }
                state.bridge_audit =
                    Some(self.lifecycle_record("bridge_ready", id, json!({"pid":pid}))?);
                state.ready = true;
            }
            LifecyclePhase::RequestStart | LifecyclePhase::ToolStart => {
                if !state.ready || key.is_empty() {
                    return Err(rejected("bridge_not_ready"));
                }
                let tool = matches!(phase, LifecyclePhase::ToolStart);
                if tool && state.requests.is_empty() {
                    return Err(rejected("request_not_admitted"));
                }
                let generation = state.next_generation()?;
                let claims = if tool {
                    &mut state.tools
                } else {
                    &mut state.requests
                };
                let limit = if state.resident {
                    self.limits.bindings
                } else {
                    64
                };
                if claims.len() >= limit || claims.contains_key(key) {
                    return Err(rejected("busy"));
                }
                claims.insert(key.into(), generation);
                state.next_claim = generation;
            }
            LifecyclePhase::RequestEnd | LifecyclePhase::ToolEnd => {
                if !state.ready || key.is_empty() {
                    return Err(rejected("lifecycle_identity"));
                }
                let claims = if matches!(phase, LifecyclePhase::ToolEnd) {
                    &mut state.tools
                } else {
                    &mut state.requests
                };
                claims.remove(key);
            }
        }
        let mut reply = json!({"policy_revision":instance.host.revision(),"ready":state.ready});
        if matches!(phase, LifecyclePhase::ToolStart)
            && aw_adapter::reload::selects_at_tool_start(&instance.host.capabilities().adapter)
        {
            // The live tool claim pins this revision until native delivery finishes.
            reply["result_policy"] = json!(instance
                .host
                .steps()
                .iter()
                .find(|step| step.event == "tool.after"
                    && step.execution.replaces_result()
                    && !aw_core::routes::is_shadow(instance.host.configuration().as_value(), step))
                .map(aw_adapter::reload::ResultPolicy::from));
        }
        Ok(reply)
    }

    pub(crate) fn session_hook(
        &self,
        id: &str,
        key: String,
        finish: bool,
        peer: &Process,
        deadline: Instant,
    ) -> Result<Value> {
        if key.is_empty() || key.len() > 512 || key.chars().any(char::is_control) {
            return Err(rejected("lifecycle_identity"));
        }
        loop {
            let mut instances = self
                .instances
                .lock()
                .map_err(|_| rejected("state_poisoned"))?;
            let instance = instance(&mut instances, id)?;
            if !self.native_root(id)? || instance.host.capabilities().adapter != "qoder" {
                return Err(rejected("unsupported"));
            }
            self.check_scope_cleanup(id)?;
            let state = instance
                .reload
                .as_mut()
                .filter(|s| s.ready)
                .ok_or_else(|| rejected("bridge_not_ready"))?;
            state
                .process
                .as_ref()
                .ok_or_else(|| rejected("process_not_associated"))?
                .caller(peer)?;
            if finish {
                let lease = state
                    .session_hooks
                    .get(&key)
                    .ok_or_else(|| rejected("lifecycle_identity"))?;
                lease.owner.same_process(peer)?;
                if Arc::strong_count(&lease.workers) > 1 {
                    drop(instances);
                    if Instant::now() >= deadline {
                        return Err(rejected("session_hook_draining"));
                    }
                    std::thread::sleep(std::time::Duration::from_millis(2));
                    continue;
                }
                state.session_hooks.remove(&key);
            } else {
                state.reap_session_hooks();
                if state.session_hooks.len() >= 64 || state.session_hooks.contains_key(&key) {
                    return Err(rejected("busy"));
                }
                let generation = state.next_generation()?;
                state.session_hooks.insert(
                    key,
                    SessionHook {
                        workers: Arc::new(()),
                        owner: peer.clone().watch()?,
                        generation,
                    },
                );
                state.next_claim = generation;
            }
            return Ok(json!({}));
        }
    }

    // The caller holds the instance gate shared with lifecycle and activation.
    pub(super) fn execution_admission(
        &self,
        instance: &Instance,
        id: &str,
        session_hook: bool,
    ) -> Result<()> {
        self.check_scope_owner(id)?;
        if self.native_root(id)? {
            let state = instance
                .reload
                .as_ref()
                .ok_or_else(|| rejected("request_not_admitted"))?;
            state
                .process
                .as_ref()
                .ok_or_else(|| rejected("process_not_associated"))?
                .check()?;
            if !state.admits_callback(session_hook) {
                return Err(rejected("request_not_admitted"));
            }
        }
        Ok(())
    }

    pub(super) fn hook_plan(&self, id: &str, event: &str) -> Result<Value> {
        let mut instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let instance = instance(&mut instances, id)?;
        let session_hook = matches!(event, "session.start" | "session.end");
        self.execution_admission(instance, id, session_hook)?;
        if !instance.hermes_gateway() || !self.gateway_scope(id)? {
            let state = instance
                .reload
                .as_ref()
                .ok_or_else(|| rejected("unsupported"))?;
            if !state.admits_callback(session_hook) {
                return Err(rejected("request_not_admitted"));
            }
            state
                .process
                .as_ref()
                .ok_or_else(|| rejected("process_not_associated"))?
                .check()?;
        }
        let plan = aw_adapter::reload::plan(
            instance.host.configuration().as_value(),
            instance.host.target(),
            instance.host.steps(),
            event,
        )
        .map_err(|_| rejected("native_policy_unsupported"))?;
        Ok(json!({"policy_revision":instance.host.revision(),"plan":plan}))
    }

    pub(super) fn policy_status(&self) -> Result<Value> {
        let instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
        Ok(Value::Array(instances.iter().filter_map(|(id, instance)| instance.as_ref().map(|instance| {
            let state = instance.reload.as_ref();
            let sdk = owners.get(id).filter(|owner| owner.sdk.is_some());
            json!({"instance_id":id,"target":instance.host.target(),"policy_revision":instance.host.revision(),
                "parent_instance_id":owners.get(id).and_then(|owner| owner.parent.as_ref()),
                "scope_validity":owners.get(id).map(|owner| owner.validity_status()),
                "adapter":instance.host.capabilities().adapter,"native_version":instance.host.capabilities().version,
                "entrypoint":instance.host.capabilities().entrypoint,"cwd":instance.context.cwd,
                "reloadable":state.is_some(),"resident_reload":state.is_some_and(|s| s.resident),"ready":sdk.map_or_else(|| state.is_some_and(|s| s.ready), |owner| owner.process.check().is_ok() && owner.acknowledge_by.is_none() && !owner.cancelled.load(Ordering::Acquire) && !instance.closing),
                "sdk_availability":sdk.and_then(|owner| owner.sdk),
                "process_audit":state.and_then(|s| s.process_audit.as_ref()),"bridge_audit":state.and_then(|s| s.bridge_audit.as_ref()),
                "requests":state.map(|s| s.requests.len()),"tools":state.map(|s| s.tools.len()),
                "process":state.and_then(|s| s.process.as_ref()).or_else(|| sdk.map(|owner| &owner.process)).map(Process::metadata)})
        })).collect()))
    }

    pub(super) fn idle(&self, instance: &mut Instance, id: &str) -> Result<()> {
        let gateway = instance.hermes_gateway();
        let state = instance
            .reload
            .as_mut()
            .ok_or_else(|| rejected("unsupported"))?;
        state
            .process
            .as_ref()
            .ok_or_else(|| rejected("process_not_associated"))?
            .check()?;
        if state.resident || self.native_root(id)? {
            self.check_scope_cleanup(id)?;
        }
        if state.resident || gateway {
            self.no_scope_children(id)?;
        }
        state.reap_session_hooks();
        if !state.ready
            || !state.session_hooks.is_empty()
            || !state.requests.is_empty()
            || !state.tools.is_empty()
            || self
                .events
                .lock()
                .map_err(|_| rejected("state_poisoned"))?
                .values()
                .any(|entry| entry.instance_id == id)
        {
            return Err(rejected("busy"));
        }
        Ok(())
    }

    pub(crate) fn update_policy(
        &self,
        request: &Request,
        peer: (u32, i32),
        cancelled: &Arc<AtomicBool>,
    ) -> Result<Value> {
        let Operation::UpdatePolicy {
            instance_id,
            expected_revision,
            config,
        } = &request.operation
        else {
            return Err(rejected("invalid_update_operation"));
        };
        let key = self.identifier()?;
        let previous = self.policy_revision(instance_id)?;
        // Malformed caller metadata must not exceed the durable journal's bounds.
        let instance_metadata = (instance_id.len() <= 64).then_some(instance_id);
        let revision_metadata = (expected_revision.len() <= 64).then_some(expected_revision);
        self.audit.claim(
            &key,
            json!({"kind":"policy_update", "identity":self.identity,
            "instance_id":instance_metadata, "caller":{"uid":peer.0,"pid":peer.1},
            "previous_revision":previous, "expected_revision":revision_metadata,
            "candidate_revision":format!("{:x}",Sha256::digest(config.as_bytes()))}),
        )?;
        let result = (|| {
            if peer.1 <= 0 {
                return Err(rejected("peer_pid_unavailable"));
            }
            let deadline = request.admit(&self.identity)?;
            if instance_metadata.is_none() || revision_metadata.is_none() {
                return Err(rejected("invalid_update_metadata"));
            }
            if self.stopped.load(Ordering::Acquire) {
                return Err(rejected("service_stopping"));
            }
            self.activate_policy(
                instance_id,
                expected_revision,
                config.as_bytes(),
                &key,
                deadline,
                cancelled,
            )
        })();
        let result = result.or_else(|error| {
            let (code, preparation) = match error {
                Error::Rejected(code) => (code, None),
                Error::Attempt { code, audit_key } => (code, Some(audit_key)),
                Error::Configuration(_) => ("configuration_rejected".into(), None),
                Error::Io(_) => ("service_failure".into(), None),
            };
            // A terminal write may reach disk before reporting failure. The
            // committed Host is fenced; never append a contradictory rejection.
            if code == "policy_activation_indeterminate" {
                return Err(Error::Attempt {
                    code,
                    audit_key: key.clone(),
                });
            }
            let active = self.policy_revision(instance_id)?;
            self.audit.append(
                &key,
                json!({"phase":"closed",
                "status":if code=="busy" {"busy"} else {"rejected"},
                "reason":code,"policy_revision":active,"preparation_audit":preparation}),
            )?;
            Err(Error::Attempt {
                code,
                audit_key: key.clone(),
            })
        });
        self.audit.release(&key);
        result
    }

    fn policy_revision(&self, id: &str) -> Result<Option<String>> {
        Ok(self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?
            .get(id)
            .and_then(Option::as_ref)
            .map(|instance| instance.host.revision().to_owned()))
    }

    fn activate_policy(
        &self,
        id: &str,
        expected: &str,
        bytes: &[u8],
        key: &str,
        deadline: Instant,
        cancelled: &Arc<AtomicBool>,
    ) -> Result<Value> {
        let started = Instant::now();
        let (baseline, target, capabilities, context, update, resident) = {
            let mut instances = self
                .instances
                .lock()
                .map_err(|_| rejected("state_poisoned"))?;
            let instance = instance(&mut instances, id)?;
            self.idle(instance, id)?;
            if instance.host.revision() != expected {
                return Err(rejected("policy_revision_conflict"));
            }
            (
                instance.bytes.clone(),
                instance.host.target().to_owned(),
                instance.host.capabilities().clone(),
                instance.context.clone(),
                instance.policy_update.clone(),
                instance.reload.as_ref().is_some_and(|state| state.resident),
            )
        };
        // Preparation does not block native requests. A concurrent request wins
        // admission and causes the final activation check to return busy.
        let _preparing = update.try_lock().map_err(|_| rejected("busy"))?;
        {
            let mut instances = self
                .instances
                .lock()
                .map_err(|_| rejected("state_poisoned"))?;
            // Release fences new preparation here, then cancels the admitted
            // update and drains its mutex before acknowledging instance cleanup.
            instance(&mut instances, id)?
                .reload
                .as_mut()
                .ok_or_else(|| rejected("unsupported"))?
                .preparation_cancelled = Some(Arc::clone(cancelled));
        }
        let validator = aw_config::Validator::new()?;
        let candidate = validator.parse(bytes)?;
        validator
            .parse(&baseline)?
            .validate_policy_update(&candidate)?;
        let (sdk, fallback) = self
            .owners
            .lock()
            .map_err(|_| rejected("state_poisoned"))?
            .get(id)
            .map_or((None, false), |owner| (owner.sdk, owner.native_fallback));
        super::sdk::validate_availability(&candidate, &target, sdk)?;
        if fallback
            && aw_config::requirements::project(&candidate, &target)?
                .iter()
                .any(|event| !event.best_effort_only())
        {
            return Err(rejected("native_fallback_policy_conflict"));
        }
        if resident {
            let routes =
                aw_adapter::reload::resident_candidate_routes(&candidate, &target, &capabilities)
                    .map_err(|_| rejected("native_policy_unsupported"))?;
            let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
            if let Some(owner) = owners.get(id) {
                super::sdk::validate_callback_windows(&routes, &owner.callback_windows)?;
            }
        } else {
            aw_adapter::reload::validate(candidate.as_value(), &target, &capabilities)
                .map_err(|_| rejected("native_policy_unsupported"))?;
        }
        let attempt = self.identifier()?;
        let host = self.prepare(
            bytes,
            &attempt,
            &target,
            capabilities.into(),
            context,
            (deadline, cancelled),
        )?;
        let routes = Instance::prepare_routes(&host);
        if resident && routes.is_none() {
            return Err(Error::Attempt {
                code: "native_policy_unsupported".into(),
                audit_key: attempt,
            });
        }
        let activated = (|| {
            let prepared = Instant::now();
            let mut instances = self
                .instances
                .lock()
                .map_err(|_| rejected("state_poisoned"))?;
            let instance = instance(&mut instances, id)?;
            self.idle(instance, id)?;
            if instance.host.revision() != expected {
                return Err(rejected("policy_revision_conflict"));
            }
            if cancelled.load(Ordering::Acquire)
                || self.stopped.load(Ordering::Acquire)
                || Instant::now() >= deadline
            {
                return Err(rejected("policy_update_cancelled"));
            }
            self.audit.append(key, json!({"phase":"activating",
                "previous_revision":expected,"policy_revision":host.revision(),"preparation_audit":attempt}))?;
            // Durable writes can block while the native owner exits. Do not
            // activate a prepared policy after losing its execution boundary.
            self.idle(instance, id)?;
            if cancelled.load(Ordering::Acquire)
                || self.stopped.load(Ordering::Acquire)
                || Instant::now() >= deadline
            {
                return Err(rejected("policy_update_cancelled"));
            }
            let revision = host.revision().to_owned();
            instance.routes = routes;
            instance.host = std::sync::Arc::new(host);
            instance.bytes = bytes.to_vec();
            if self.audit.append(key, json!({"phase":"closed","status":"active",
                "previous_revision":expected,"policy_revision":revision,"preparation_audit":attempt})).is_err() {
                // Fence callers already waiting on admission before releasing
                // the gate. Recovery requires a fresh service generation.
                instance.closing = true;
                self.stopped.store(true, Ordering::Release);
                return Err(rejected("policy_activation_indeterminate"));
            }
            // Completed native correlation claims remain retained across updates;
            // an old callback cannot receive a fresh execution budget.
            Ok(
                json!({"policy_revision":revision,"previous_revision":expected,"instance_id":id,"audit_key":key,"preparation_ms":prepared.duration_since(started).as_millis(),"activation_ms":prepared.elapsed().as_millis()}),
            )
        })();
        activated.map_err(|error| match error {
            Error::Rejected(code) => Error::Attempt {
                code,
                audit_key: attempt,
            },
            other => other,
        })
    }
}

fn instance<'a>(
    instances: &'a mut std::collections::BTreeMap<String, Option<Instance>>,
    id: &str,
) -> Result<&'a mut Instance> {
    instances
        .get_mut(id)
        .and_then(Option::as_mut)
        .filter(|instance| !instance.closing)
        .ok_or_else(|| rejected("unknown_or_draining_instance"))
}
