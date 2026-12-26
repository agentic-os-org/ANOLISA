//! Project admitted Service identity and the action binding into Provider requests.

use super::{policy::Execution, process::Process, Instance, Runtime};
use crate::{rejected, Result};
use aw_host::{BindingContext, Host};
use aw_provider::{IdentityContext, Provenance};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

pub(super) fn reject_callback_identity(native: &Value, scope: &str) -> Result<()> {
    if [
        "identity",
        "aw_identity",
        "startup_generation",
        "managed_target",
        "provenance",
    ]
    .iter()
    .any(|field| native.get(field).is_some())
        || native
            .get("instance_id")
            .is_some_and(|claim| claim != scope)
        || native["agent"]
            .get("instance_id")
            .is_some_and(|claim| claim != scope)
    {
        return Err(rejected("event_identity_conflict"));
    }
    Ok(())
}

impl Runtime {
    pub(super) fn provider_identity(
        &self,
        id: &str,
        instances: &BTreeMap<String, Option<Instance>>,
    ) -> Result<(IdentityContext, Option<Process>)> {
        let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
        let parent = owners.get(id).and_then(|owner| owner.parent.as_deref());
        let instance_id = parent.unwrap_or(id);
        let root = instances
            .get(instance_id)
            .and_then(Option::as_ref)
            .ok_or_else(|| rejected("unknown_instance"))?;
        let (process, provenance) = if let Some(process) = root.managed_process.as_ref() {
            (Some(process), Provenance::PlatformConfirmed)
        } else {
            let process = owners
                .get(instance_id)
                .filter(|owner| owner.independent)
                .map(|owner| &owner.process)
                .or_else(|| root.reload.as_ref()?.process.as_ref());
            (
                process,
                if process.is_some() {
                    Provenance::PeerVerified
                } else {
                    Provenance::Unknown
                },
            )
        };
        if let Some(process) = process {
            process.check()?;
        }
        let identity = IdentityContext {
            instance_id: instance_id.to_owned(),
            startup_generation: process.map(Process::generation),
            provenance,
            task_id: parent.map(|_| id.to_owned()),
        };
        Ok((identity, process.cloned()))
    }

    pub(super) fn provider_binding(
        &self,
        host: &Host,
        instance_id: &str,
        event: &Value,
        association: &Value,
        execution: Option<&Execution>,
    ) -> Result<Option<BindingContext>> {
        let agent = &host.configuration().as_value()["spec"]["agents"][host.target()];
        let Some(workspace_id) = agent["workspace_id"].as_str() else {
            return Ok(None);
        };
        let (session_id, task_version) = if let Some(execution) = execution {
            // Native tools must still corroborate the admitted reservation's callback.
            if event["tool"].is_object() && association["status"] != "verified" {
                return Ok(None);
            }
            let Some((native_session, generation)) = event["session_id"]
                .as_str()
                .filter(|id| {
                    !id.trim().is_empty() && id.len() <= 512 && !id.chars().any(char::is_control)
                })
                .zip(execution.task_generation())
            else {
                return Ok(None);
            };
            let key = json!(["aw-provider-session/v1", instance_id, native_session]);
            (
                format!("{:x}", Sha256::digest(key.to_string().as_bytes())),
                format!("request-{generation}"),
            )
        } else {
            let owners = self.owners.lock().map_err(|_| rejected("state_poisoned"))?;
            let Some(session) = owners
                .get(instance_id)
                .and_then(|owner| owner.provider_session.as_ref())
            else {
                return Ok(None);
            };
            (session.clone(), instance_id.to_owned())
        };
        Ok(Some(BindingContext {
            session_id,
            instance_id: instance_id.to_owned(),
            workspace_id: workspace_id.to_owned(),
            task_version,
        }))
    }
}
