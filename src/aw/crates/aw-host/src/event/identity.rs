//! Resolve process identity for the actual recipient at request construction.

use super::Event;
use crate::{Error, Provider};
use aw_provider::{IdentityContext, LinuxProcess, Request};
use serde_json::Value;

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

    /// Recheck the admitted root process for each authorized recipient.
    pub fn with_process_identity(
        mut self,
        resolve: &'a (dyn Fn() -> Option<LinuxProcess> + Sync),
    ) -> Self {
        self.process = Some(resolve);
        self
    }

    fn process_for(&self, provider: &Provider) -> Option<LinuxProcess> {
        if provider.include_process_identity {
            return self.process?();
        }
        None
    }

    pub(super) fn bind_provider(
        &self,
        value: Value,
        provider: &Provider,
    ) -> Result<Request, aw_provider::Error> {
        match &self.identity {
            Some(context) => self.host.protocol.bind_runtime_invocation_with_process(
                value,
                context,
                self.process_for(provider).as_ref(),
            ),
            None => self.host.protocol.bind_invocation(value),
        }
    }

    // A decision and its executor can have different disclosure grants.
    pub(crate) fn obligation_identity(&self, identity: &Value, provider: &Provider) -> Value {
        let mut identity = identity.clone();
        identity["instance"]["managed_target"] = self
            .identity
            .as_ref()
            .and_then(|context| {
                self.process_for(provider)
                    .map(|p| p.managed_target(context.provenance))
            })
            .unwrap_or(Value::Null);
        identity
    }
}
