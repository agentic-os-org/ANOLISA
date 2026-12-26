//! Limit optional work without changing the shared event deadline.

use super::Event;
use crate::{decision, Error};
use serde_json::Value;
use std::time::{Duration, Instant};

impl Event<'_> {
    pub(super) fn best_effort_deadline(
        &self,
        value: &Value,
        deadline: Instant,
    ) -> Result<Instant, Error> {
        let document = self.host.configuration().as_value();
        let provider_timeout = |id: &str| {
            self.host
                .providers
                .get(id)
                .map(|provider| provider.timeout)
                .ok_or(Error::Invalid("prepared Provider is missing"))
        };
        // Adapters may claim steps out of order. Reserve once per pending
        // callback, even when several callbacks use the same Provider.
        let callbacks = self.callback_steps();
        let claimed = self
            .claimed
            .lock()
            .map_err(|_| Error::Invalid("event step claim poisoned"))?;
        let mut reserved = Duration::ZERO;
        for step in callbacks {
            if step.assurance.as_deref() == Some("best_effort")
                || claimed.contains(&step.step_id)
                || !step.matches_tool(value)
            {
                continue;
            }
            reserved = reserved.saturating_add(provider_timeout(&step.provider)?);
            let configured = decision::step_configuration(document, step)?;
            if configured["decision"] == true {
                // The decision can request every active route in sequence.
                for executor in decision::route_providers(configured) {
                    reserved = reserved.saturating_add(provider_timeout(executor)?);
                }
            }
        }
        if reserved.is_zero() {
            return Ok(deadline);
        }
        // Synchronous cleanup must finish before the next callback can run.
        reserved = reserved.saturating_add(aw_exec::COOPERATIVE_CHILD_CLEANUP_GRACE);
        let now = Instant::now();
        let remaining = deadline.saturating_duration_since(now);
        Ok(now + remaining.saturating_sub(reserved))
    }
}
