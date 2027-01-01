//! Task bindings retain replay fences until close; the resident host retains no task history.

use super::{
    event_loop::{ReleasedScope, ShadowEvent},
    lock_state,
    process::Process,
    Instance, Runtime,
};
use crate::{rejected, Binding, Error, Result};
use aw_host::ProcessContext;
use serde_json::{json, Value};
use std::{
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    thread,
    time::{Duration, Instant},
};

mod policy;
#[cfg(test)]
mod tests;
mod validity;

pub(super) struct Owner {
    pub(super) parent: Option<String>,
    pub(super) provider_session: Option<String>,
    pub(super) process: Process,
    pub(super) independent: bool,
    pub(super) native: bool,
    pub(super) sdk: Option<crate::Availability>,
    /// An independent CLI bridge may continue without this generation.
    pub(super) native_fallback: bool,
    /// A fixed SDK root retains declarations. Each child freezes its discovered owners.
    pub(super) tool_sources: Option<Arc<[aw_contracts::source::SourceCapability]>>,
    pub(super) tool_owners: Option<Arc<std::collections::BTreeMap<String, String>>>,
    pub(super) callback_windows: std::collections::BTreeMap<String, crate::CallbackWindow>,
    pub(super) cancelled: Arc<AtomicBool>,
    pub(super) acknowledge_by: Option<Instant>,
    policy_confirmed: bool,
    validity: Option<validity::Validity>,
}

impl Owner {
    pub(super) fn check(&self, reserved_shadow: bool) -> Result<()> {
        if self.acknowledge_by.is_some() {
            return Err(rejected("scope_unacknowledged"));
        }
        if !reserved_shadow && self.cancelled.load(Ordering::Acquire) {
            return Err(rejected("scope_closing"));
        }
        self.process.check()
    }

    pub(super) fn check_validity(&self) -> Result<()> {
        if let Some(validity) = &self.validity {
            validity.check()?;
        }
        Ok(())
    }
}

impl Runtime {
    pub(super) fn check_scope_owner(&self, id: &str) -> Result<()> {
        self.scope_owner(id, true, false)
    }

    pub(super) fn check_scope_cleanup(&self, id: &str) -> Result<()> {
        self.scope_owner(id, false, false)
    }

    pub(super) fn scope_owner(
        &self,
        id: &str,
        execution: bool,
        reserved_shadow: bool,
    ) -> Result<()> {
        let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
        if let Some(owner) = owners.get(id) {
            if execution && owner.independent && !owner.native && owner.parent.is_none() {
                return Err(rejected("registration_requires_scope"));
            }
            owner.check(reserved_shadow)?;
            if execution {
                owner.check_validity()?;
            }
            if let Some(parent) = &owner.parent {
                let root = owners
                    .get(parent)
                    .ok_or_else(|| rejected("scope_parent_unavailable"))?;
                root.check(reserved_shadow)?;
            }
        }
        Ok(())
    }

    pub(super) fn acknowledge_scope(
        self: &Arc<Self>,
        id: &str,
        deadline: Instant,
    ) -> Result<Value> {
        let instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        if !instances
            .get(id)
            .and_then(Option::as_ref)
            .is_some_and(|instance| !instance.closing)
        {
            return Err(rejected("scope_unavailable"));
        }
        let mut owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
        let owner = owners
            .get(id)
            .ok_or_else(|| rejected("scope_unavailable"))?;
        let parent = owner
            .parent
            .as_ref()
            .ok_or_else(|| rejected("scope_not_task"))?;
        let root = owners
            .get(parent)
            .ok_or_else(|| rejected("scope_parent_unavailable"))?;
        root.process.check()?;
        owner.process.check()?;
        if !owner.policy_confirmed {
            return Err(rejected("scope_policy_unconfirmed"));
        }
        if root.cancelled.load(Ordering::Acquire)
            || owner.cancelled.load(Ordering::Acquire)
            || !owner
                .acknowledge_by
                .is_some_and(|deadline| Instant::now() < deadline)
        {
            return Err(rejected("scope_acknowledgement_expired"));
        }
        let metadata = json!({"parent_instance_id": parent,
            "policy_revision": instances.get(id).and_then(Option::as_ref).map(|instance| instance.host.revision())});
        let owner = owners
            .get_mut(id)
            .ok_or_else(|| rejected("scope_unavailable"))?;
        // Commit within the handoff window. Keep admission locked until the
        // durable record completes; an audit failure cancels the committed task.
        owner.acknowledge_by = None;
        if let Err(error) = self.lifecycle_record("scope_acknowledged", id, metadata) {
            owner.cancelled.store(true, Ordering::Release);
            return Err(error);
        }
        let cancellation = Arc::clone(&owner.cancelled);
        let pid = owner.process.metadata()["pid"]
            .as_u64()
            .and_then(|pid| u32::try_from(pid).ok())
            .ok_or_else(|| rejected("scope_process_identity"))?;
        drop(owners);
        drop(instances);
        // A committed ACK must remain fenced if optional-worker initialization
        // fails. Maintenance owns reclamation even when the caller loses its reply.
        let started = self
            .start_observation(id, deadline)
            .and_then(|_| self.report_run(id, crate::RunOutcome::Started { pid }));
        if let Err(error) = started {
            cancellation.store(true, Ordering::Release);
            return Err(error);
        }
        Ok(json!({"acknowledged": true}))
    }

    pub(super) fn scope_allows_observation(&self, id: &str) -> Result<bool> {
        self.check_scope_cleanup(id)?;
        let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
        Ok(owners.get(id).is_some_and(|owner| owner.parent.is_some())
            || !owners
                .values()
                .any(|owner| owner.parent.as_deref() == Some(id)))
    }

    pub(super) fn own_instance(&self, id: &str, pid: u32) -> Result<Value> {
        let process = Process::read(pid)?.watch()?;
        let instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let _instance = instances
            .get(id)
            .and_then(Option::as_ref)
            .filter(|instance| !instance.closing && instance.reload.is_none())
            .ok_or_else(|| rejected("scope_parent_unavailable"))?;
        let mut owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
        if owners.contains_key(id) {
            return Err(rejected("instance_already_owned"));
        }
        let audit_key = self.lifecycle_record("instance_owner", id, process.metadata())?;
        owners.insert(
            id.into(),
            Owner {
                parent: None,
                provider_session: None,
                independent: false,
                native: false,
                sdk: None,
                native_fallback: false,
                tool_sources: None,
                tool_owners: None,
                callback_windows: Default::default(),
                acknowledge_by: None,
                policy_confirmed: true,
                validity: None,
                process,
                cancelled: Arc::new(AtomicBool::new(false)),
            },
        );
        Ok(json!({"owned": true, "audit_key": audit_key}))
    }

    pub(super) fn open_scope(
        &self,
        parent: &str,
        pid: u32,
        mut context: ProcessContext,
        deadline: Instant,
        cancelled: &AtomicBool,
    ) -> Result<Value> {
        let process = Process::read(pid)?.watch()?;
        let id = self.identifier()?;
        let cancellation = Arc::new(AtomicBool::new(false));
        let (bytes, target, capabilities, prepared_host, tool_sources) = {
            // Match close's lock order. The reservation is visible before preparation starts.
            let mut instances = self
                .instances
                .lock()
                .map_err(|_| rejected("state_poisoned"))?;
            let mut owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
            let instance = instances
                .get(parent)
                .and_then(Option::as_ref)
                .filter(|instance| {
                    !instance.closing
                        && (instance.hermes_gateway()
                            || instance
                                .reload
                                .as_ref()
                                .is_none_or(|reload| reload.resident))
                })
                .ok_or_else(|| rejected("scope_parent_unavailable"))?;
            let owner = owners
                .get(parent)
                .filter(|owner| {
                    owner.parent.is_none()
                        && (!owner.native || instance.hermes_gateway())
                        && !owner.cancelled.load(Ordering::Acquire)
                })
                .ok_or_else(|| rejected("scope_parent_unowned"))?;
            owner.process.corroborate(pid)?;
            if owner.native {
                instance
                    .reload
                    .as_ref()
                    .ok_or_else(|| rejected("bridge_not_ready"))?
                    .admit_gateway_scope(pid)?;
                context.environment = instance.context.environment.clone();
                context.stderr_bytes = instance.context.stderr_bytes;
            } else if let Some(reload) = &instance.reload {
                reload.admit_scope(pid)?;
            }
            if owner.acknowledge_by.is_some() {
                return Err(rejected("registration_not_ready"));
            }
            let independent = owner.independent;
            let sdk = owner.sdk;
            let policy_confirmed = owner.native || (instance.reload.is_none() && sdk.is_none());
            if instances.len() >= self.limits.bindings {
                return Err(self.overload("binding_limit"));
            }
            let policy = (
                instance.bytes.clone(),
                instance.host.target().to_owned(),
                instance.host.capabilities().clone().into(),
                (owner.native && context.cwd == instance.context.cwd)
                    .then(|| Arc::clone(&instance.host)),
                owner.tool_sources.clone(),
            );
            instances.insert(id.clone(), None);
            owners.insert(
                id.clone(),
                Owner {
                    parent: Some(parent.into()),
                    provider_session: independent.then(|| format!("scope-{id}")),
                    independent,
                    native: false,
                    sdk,
                    native_fallback: false,
                    tool_sources: None,
                    tool_owners: None,
                    callback_windows: Default::default(),
                    acknowledge_by: Some(deadline + Duration::from_secs(5)),
                    policy_confirmed,
                    validity: None,
                    process,
                    cancelled: Arc::clone(&cancellation),
                },
            );
            policy
        };
        // Host accepts one cancellation flag; propagate connection loss into the
        // same flag used by parent close and process-death maintenance.
        let prepared = if let Some(host) = prepared_host {
            Ok(host)
        } else {
            let finished = AtomicBool::new(false);
            thread::scope(|scope| {
                scope.spawn(|| {
                    while !finished.load(Ordering::Acquire) {
                        if cancelled.load(Ordering::Acquire)
                            || self.stopped.load(Ordering::Acquire)
                            || Instant::now() >= deadline
                        {
                            cancellation.store(true, Ordering::Release);
                            break;
                        }
                        thread::sleep(Duration::from_millis(2));
                    }
                });
                let result = self.prepare(
                    &bytes,
                    &id,
                    &target,
                    capabilities,
                    context.clone(),
                    (deadline, &cancellation),
                );
                finished.store(true, Ordering::Release);
                result.map(Arc::new)
            })
        };
        let prepared = prepared.and_then(|host| {
            let instance = Instance::prepared(bytes, context, host);
            let tool_owners = if let Some(sources) = tool_sources {
                let host = &instance.host;
                let routes = instance
                    .routes
                    .as_deref()
                    .ok_or_else(|| rejected("native_policy_unsupported"))?;
                Some(Arc::new(super::registration::tool_sources::select(
                    host.configuration(),
                    host.target(),
                    &host.capabilities().adapter,
                    &sources,
                    routes,
                )?))
            } else {
                None
            };
            Ok((instance, tool_owners))
        });
        let mut instances = self
            .instances
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let mut owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
        let result = prepared.and_then(|(instance, tool_owners)| {
            if cancelled.load(Ordering::Acquire)
                || cancellation.load(Ordering::Acquire)
                || self.stopped.load(Ordering::Acquire)
                || Instant::now() >= deadline
                || !instances
                    .get(parent)
                    .and_then(Option::as_ref)
                    .is_some_and(|instance| !instance.closing)
            {
                return Err(rejected("scope_cancelled"));
            }
            owners
                .get(&id)
                .ok_or_else(|| rejected("scope_cancelled"))?
                .process
                .check()?;
            let root = owners
                .get(parent)
                .ok_or_else(|| rejected("scope_cancelled"))?;
            if root.cancelled.load(Ordering::Acquire) {
                return Err(rejected("scope_cancelled"));
            }
            root.process.check()?;
            self.lifecycle_record(
                "task_scope",
                &id,
                json!({"parent_instance_id": parent, "process": owners[&id].process.metadata(), "policy_revision": instance.host.revision()}),
            )?;
            self.contexts.activate(&id)?;
            Ok((instance, tool_owners))
        });
        match result {
            Ok((instance, tool_owners)) => {
                let owner = owners
                    .get_mut(&id)
                    .ok_or_else(|| rejected("scope_cancelled"))?;
                owner.tool_owners = tool_owners;
                owner.acknowledge_by = Some(Instant::now() + Duration::from_secs(5));
                instances.insert(id.clone(), Some(instance));
                Ok(json!(Binding {
                    identity: self.identity.clone(),
                    instance_id: id.clone(),
                    target,
                    audit_key: id
                }))
            }
            Err(error) => {
                instances.remove(&id);
                owners.remove(&id);
                Err(error)
            }
        }
    }

    // The caller holds the admission gate. Fence siblings and cancel all foreground
    // work before allowing the one reserved shadow to finish on its original lease.
    pub(super) fn close_scope_events(
        &self,
        id: &str,
        instances: &mut std::collections::BTreeMap<String, Option<Instance>>,
    ) -> Result<Option<ShadowEvent>> {
        let owners = lock_state(&self.owners)?;
        let events = lock_state(&self.events)?;
        let mut shadow = lock_state(&self.shadow)?;
        if let Some(event) = shadow.as_ref() {
            if event
                .released_scope
                .as_ref()
                .is_some_and(|released| released.id == id)
                && owners
                    .get(id)
                    .is_some_and(|child| child.check_validity().is_err())
            {
                event.cancelled.store(true, Ordering::Release);
            }
        }
        let applies = |scope: &str| {
            scope == id || owners.get(scope).and_then(|owner| owner.parent.as_deref()) == Some(id)
        };
        let pending = shadow.as_mut().filter(|event| applies(&event.instance_id));
        for (child, owner) in owners
            .iter()
            .filter(|(_, owner)| owner.parent.as_deref() == Some(id))
        {
            if let Some(Some(instance)) = instances.get_mut(child) {
                instance.closing = true;
            }
            if pending
                .as_ref()
                .is_none_or(|event| event.instance_id != *child)
            {
                owner.cancelled.store(true, Ordering::Release);
            }
        }
        // A manual event retains its foreground slot until CloseEvent.
        for (key, entry) in events
            .iter()
            .filter(|(_, entry)| applies(&entry.instance_id))
        {
            if pending.as_ref().is_none_or(|event| event.key != *key) {
                entry.cancelled.store(true, Ordering::Release);
            }
        }
        let Some(event) = pending else {
            return Ok(None);
        };
        // A task close is on the native reply path. Keep the reserved work
        // on its existing worker and let the live parent own bounded cleanup.
        let Some(child) = owners.get(id) else {
            return Ok(Some(event.clone()));
        };
        let Some(parent) = &child.parent else {
            return Ok(Some(event.clone()));
        };
        if !self.stopped.load(Ordering::Acquire)
            && !event.cancelled.load(Ordering::Acquire)
            && instances
                .get(parent)
                .and_then(Option::as_ref)
                .is_some_and(|root| !root.closing)
            && owners
                .get(parent)
                .is_some_and(|root| root.check(false).is_ok())
            && child.check(false).is_ok()
            && child.check_validity().is_ok()
        {
            let scope = std::mem::replace(&mut event.instance_id, parent.clone());
            event.released_scope = Some(ReleasedScope {
                id: scope,
                process: child.process.clone(),
                bridge_deadline: child.validity.as_ref().map(|validity| validity.deadline),
            });
            return Ok(None);
        }
        Ok(Some(event.clone()))
    }

    pub(super) fn drain_scope_children(&self, id: &str, deadline: Instant) -> Result<()> {
        loop {
            let children = {
                let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
                if let Some(owner) = owners.get(id) {
                    owner.cancelled.store(true, Ordering::Release);
                }
                owners
                    .iter()
                    .filter(|(_, owner)| owner.parent.as_deref() == Some(id))
                    .map(|(key, owner)| {
                        owner.cancelled.store(true, Ordering::Release);
                        key.clone()
                    })
                    .collect::<Vec<_>>()
            };
            if children.is_empty() {
                return Ok(());
            }
            for child in children {
                let ready = self
                    .instances
                    .lock()
                    .map_err(|_| rejected("state_poisoned"))?
                    .get(&child)
                    .is_some_and(Option::is_some);
                if ready {
                    match self.release_instance(&child, deadline) {
                        Err(Error::Rejected(code)) if code == "unknown_instance" => {}
                        result => {
                            result?;
                        }
                    }
                }
            }
            if Instant::now() >= deadline {
                return Err(rejected("instance_release_timeout"));
            }
            thread::sleep(
                deadline
                    .saturating_duration_since(Instant::now())
                    .min(Duration::from_millis(2)),
            );
        }
    }

    pub(super) fn maintain_scopes(&self) -> Result<()> {
        self.maintain_validity()?;
        let expired = {
            let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
            owners
                .iter()
                .filter(|(_, owner)| {
                    owner.cancelled.load(Ordering::Acquire)
                        || owner.process.check().is_err()
                        || owner
                            .acknowledge_by
                            .is_some_and(|deadline| Instant::now() >= deadline)
                })
                .map(|(id, owner)| {
                    owner.cancelled.store(true, Ordering::Release);
                    id.clone()
                })
                .collect::<Vec<_>>()
        };
        for id in expired {
            // Preparation owns pending reservations and observes the cancellation flag.
            let ready = self
                .instances
                .lock()
                .map_err(|_| rejected("state_poisoned"))?
                .get(&id)
                .and_then(Option::as_ref)
                .is_some_and(|instance| !instance.maintenance_blocked);
            if ready {
                match self.release_instance(&id, Instant::now() + Duration::from_millis(5)) {
                    Err(Error::Rejected(code)) if code == super::CLEANUP_UNCONFIRMED => {
                        if let Some(instance) = super::lock_state(&self.instances)?
                            .get_mut(&id)
                            .and_then(Option::as_mut)
                        {
                            instance.maintenance_blocked = true;
                        }
                    }
                    Err(Error::Rejected(code))
                        if matches!(
                            code.as_str(),
                            "unknown_instance" | "instance_release_timeout"
                        ) => {}
                    result => {
                        result?;
                    }
                }
            }
        }
        Ok(())
    }
}

impl Owner {
    /// Return a pending deadline; expired bridge leases are already fenced.
    pub(in crate::runtime) fn maintenance_deadline(&self) -> Option<Instant> {
        self.acknowledge_by
            .into_iter()
            .chain(self.validity.as_ref().map(|validity| validity.deadline))
            .filter(|deadline| *deadline > Instant::now())
            .min()
    }

    pub(super) fn independent(
        process: Process,
        native: bool,
        sdk: Option<crate::Availability>,
        callback_windows: std::collections::BTreeMap<String, crate::CallbackWindow>,
        cancelled: Arc<AtomicBool>,
        deadline: Instant,
    ) -> Self {
        Self {
            parent: None,
            provider_session: None,
            process,
            cancelled,
            independent: true,
            native,
            sdk,
            native_fallback: false,
            tool_sources: None,
            tool_owners: None,
            callback_windows,
            acknowledge_by: Some(deadline),
            policy_confirmed: true,
            validity: None,
        }
    }
}
