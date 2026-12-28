//! Bind native events to a single admitted reservation without invalidating sibling runs.

use super::*;
use aw_adapter::reload::ExecutionClaim;

#[derive(Clone)]
pub(in crate::runtime) struct Execution {
    claim: ExecutionClaim,
    generation: u64,
    task: Option<(String, u64)>,
}

impl Execution {
    pub(in crate::runtime) fn session_worker(&self, instance: &Instance) -> Option<Arc<()>> {
        let ExecutionClaim::SessionHook(key) = &self.claim else {
            return None;
        };
        Some(Arc::clone(
            &instance.reload.as_ref()?.session_hooks.get(key)?.workers,
        ))
    }

    pub(in crate::runtime) fn task_generation(&self) -> Option<u64> {
        match self.claim {
            ExecutionClaim::SessionHook(_) => None,
            ExecutionClaim::Tool(_) => self.task.as_ref().map(|(_, generation)| *generation),
            _ => Some(self.generation),
        }
    }
}

impl Reload {
    fn execution_generation(
        &self,
        claim: &ExecutionClaim,
        check_owner: impl FnOnce(&Process) -> Result<()>,
    ) -> Result<u64> {
        let generation = match claim {
            ExecutionClaim::SessionHook(key) => {
                let lease = self
                    .session_hooks
                    .get(key)
                    .ok_or_else(|| rejected("request_not_admitted"))?;
                check_owner(&lease.owner)?;
                Some(&lease.generation)
            }
            ExecutionClaim::Request(key) => self.requests.get(key),
            ExecutionClaim::Tool(key) => self.tools.get(key),
            ExecutionClaim::SerialRequest if self.requests.len() == 1 => {
                self.requests.values().next()
            }
            ExecutionClaim::SerialRequest => None,
        };
        generation
            .copied()
            .ok_or_else(|| rejected("request_not_admitted"))
    }
}

impl Runtime {
    pub(in crate::runtime) fn event_execution(
        &self,
        instance: &Instance,
        id: &str,
        value: &Value,
        peer: Option<&Process>,
    ) -> Result<Option<Execution>> {
        self.check_scope_owner(id)?;
        self.native_execution_admission(
            instance,
            id,
            matches!(
                value["name"].as_str(),
                Some("session.start" | "session.end")
            ),
        )?;
        if value.get("cwd").is_some() {
            return Err(rejected("event_cwd_reserved"));
        }
        if !self.native_root(id)? {
            return Ok(None);
        }
        let capabilities = instance.host.capabilities();
        let claim = aw_adapter::reload::execution_claim(
            &capabilities.adapter,
            &capabilities.entrypoint,
            value,
        )
        .map_err(|_| rejected("native_reservation_identity"))?;
        let reload = instance
            .reload
            .as_ref()
            .ok_or_else(|| rejected("request_not_admitted"))?;
        let generation = reload.execution_generation(&claim, |owner| {
            owner.same_process(peer.ok_or_else(|| rejected("registration_peer_mismatch"))?)
        })?;
        // Qoder has separate tool reservations. Its authenticated session
        // selects the enclosing request that supplied the task version.
        let task = match claim {
            ExecutionClaim::Tool(_) => value["session_id"].as_str().and_then(|session| {
                reload
                    .requests
                    .get(session)
                    .map(|generation| (session.to_owned(), *generation))
            }),
            _ => None,
        };
        Ok(Some(Execution {
            claim,
            generation,
            task,
        }))
    }

    pub(in crate::runtime) fn check_execution_admission(
        &self,
        id: &str,
        execution: Option<&Execution>,
    ) -> Result<()> {
        self.check_admitted_execution(id, execution, None)
    }

    pub(in crate::runtime) fn check_provider_admission(
        &self,
        id: &str,
        execution: Option<&Execution>,
        key: &str,
    ) -> Result<()> {
        self.check_admitted_execution(id, execution, Some(key))
    }

    fn check_admitted_execution(
        &self,
        id: &str,
        execution: Option<&Execution>,
        provider_event: Option<&str>,
    ) -> Result<()> {
        let instances = lock_state(&self.instances)?;
        let shadow = if let Some(key) = provider_event {
            if self.stopped.load(Ordering::Acquire) {
                return Err(rejected("service_stopping"));
            }
            lock_state(&self.shadow)?
                .as_ref()
                .filter(|event| event.matches(id, key))
                .cloned()
        } else {
            None
        };
        if let Some(event) = &shadow {
            if let Some(released) = &event.released_scope {
                // Only child scopes can transfer cleanup. Native root claims
                // always go through their generation and task checks below.
                if execution.is_some() {
                    return Err(rejected("request_not_admitted"));
                }
                released.check()?;
                let owners = lock_state(&self.owners)?;
                if let Some(child) = owners.get(&released.id) {
                    child.check(true)?;
                    child.check_validity()?;
                }
                return owners
                    .get(&event.instance_id)
                    .ok_or_else(|| rejected("scope_parent_unavailable"))?
                    .check(true);
            }
        }
        let instance = instances
            .get(id)
            .and_then(Option::as_ref)
            .filter(|instance| !instance.closing || shadow.is_some())
            .ok_or_else(|| rejected("unknown_or_draining_instance"))?;
        self.scope_owner(id, true, shadow.is_some())?;
        self.native_execution_admission(
            instance,
            id,
            execution.is_some_and(|e| matches!(e.claim, ExecutionClaim::SessionHook(_))),
        )?;
        if let Some(execution) = execution {
            let reload = instance
                .reload
                .as_ref()
                .ok_or_else(|| rejected("request_not_admitted"))?;
            let generation = reload.execution_generation(&execution.claim, Process::check)?;
            if generation != execution.generation
                || (provider_event.is_some()
                    && execution
                        .task
                        .as_ref()
                        .is_some_and(|(session, generation)| {
                            reload.requests.get(session) != Some(generation)
                        }))
            {
                return Err(rejected("request_not_admitted"));
            }
        }
        Ok(())
    }
}
