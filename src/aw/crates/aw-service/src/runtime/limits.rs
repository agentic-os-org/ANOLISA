//! Concurrent budgets are independent of a session's historical call count.

use super::Runtime;
use crate::{rejected, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    sync::{
        atomic::{AtomicU64, AtomicUsize, Ordering},
        Arc, Mutex,
    },
};

mod connections;
pub(crate) use connections::{Admission, Connection, Connections};

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct Limits {
    pub(crate) bindings: usize,
    pub(crate) events: usize,
    pub(crate) calls: usize,
    pub(crate) connections: usize,
    pub(crate) invocations_per_binding: usize,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            bindings: 64,
            events: 128,
            calls: 64,
            connections: 128,
            invocations_per_binding: 256,
        }
    }
}

impl Limits {
    pub(super) fn from_configuration(config: &aw_config::Configuration) -> Result<Self> {
        let mut value = config.as_value()["spec"]["daemon"]["limits"].clone();
        if value.is_null() {
            return Ok(Self::default());
        }
        let fields = value
            .as_object_mut()
            .ok_or_else(|| rejected("resource_limits_invalid"))?;
        // JSON Schema accepts integral floats. Validation already bounded each
        // value to 1..4096, so normalize them before typed deserialization.
        for limit in fields.values_mut() {
            let number = limit
                .as_f64()
                .ok_or_else(|| rejected("resource_limits_invalid"))?;
            *limit = json!(number as usize);
        }
        serde_json::from_value(value).map_err(|_| rejected("resource_limits_invalid"))
    }
}

#[derive(Default)]
pub(crate) struct Resources {
    #[cfg(test)]
    pub(in crate::runtime) fail_call_spawn: std::sync::atomic::AtomicBool,
    pub(crate) connections: Arc<Connections>,
    pub(crate) rejected: AtomicU64,
    pub(crate) peak_invocations: AtomicUsize,
    reasons: Mutex<BTreeMap<&'static str, u64>>,
}

impl Runtime {
    pub(crate) fn overload(&self, code: &'static str) -> crate::Error {
        self.resources.rejected.fetch_add(1, Ordering::Relaxed);
        if let Ok(mut reasons) = self.resources.reasons.lock() {
            *reasons.entry(code).or_default() += 1;
        }
        rejected(code)
    }

    pub(super) fn resource_status(&self) -> Result<Value> {
        // A callback can hold hooks while its event worker needs the instance registry.
        let (bindings, counters) = {
            let instances = self
                .instances
                .lock()
                .map_err(|_| rejected("state_poisoned"))?;
            let counters = instances
                .values()
                .flatten()
                .map(|instance| {
                    (
                        Arc::clone(&instance.invocations),
                        Arc::clone(&instance.hooks),
                    )
                })
                .collect::<Vec<_>>();
            (instances.len(), counters)
        };
        let mut invocations = 0;
        let mut correlations = 0;
        for (state, hooks) in counters {
            invocations += state
                .lock()
                .map_err(|_| rejected("state_poisoned"))?
                .ledger
                .as_ref()
                .map_or(0, |ledger| ledger.active.len());
            correlations += hooks.lock().map_err(|_| rejected("state_poisoned"))?.len();
        }
        let events = self.events.lock().map_err(|_| rejected("state_poisoned"))?;
        let expired = self
            .expired
            .lock()
            .map_err(|_| rejected("state_poisoned"))?;
        let event_slots = events.len() + expired.len();
        let expired_events = expired.len();
        drop(expired);
        drop(events);
        Ok(json!({"limits":self.limits, "usage":{
            "bindings":bindings, "invocations":invocations, "correlations":correlations,
            "event_slots":event_slots, "expired_events":expired_events,
            "calls":self.calls.load(Ordering::Relaxed),
            "connections":self.resources.connections.count()?},
            "peak_invocations_per_binding":self.resources.peak_invocations.load(Ordering::Relaxed),
            "admission_rejections":self.resources.rejected.load(Ordering::Relaxed),
            "rejection_reasons":*self.resources.reasons.lock().map_err(|_| rejected("state_poisoned"))?,
            "reserved_control_connections":16, "maximum_steps_per_binding":crate::MAX_STEPS_PER_BINDING}))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validated_integral_float_limits_match_integer_limits() {
        let configuration = aw_config::Validator::new()
            .unwrap()
            .parse(include_bytes!(
                "../../../aw-config/examples/aw.minimal.yaml"
            ))
            .unwrap();
        let mut document = configuration.as_value().clone();
        for number in [1.0, 64.0, 4096.0] {
            document["spec"]["daemon"]["limits"] = json!({
                "bindings":number, "events":number, "calls":number,
                "connections":number, "invocations_per_binding":number
            });
            let config = aw_config::Validator::new()
                .unwrap()
                .parse(&serde_json::to_vec(&document).unwrap())
                .unwrap();
            let limits = Limits::from_configuration(&config).unwrap();
            assert_eq!(limits.bindings, number as usize);
            assert_eq!(limits.events, number as usize);
            assert_eq!(limits.calls, number as usize);
            assert_eq!(limits.connections, number as usize);
            assert_eq!(limits.invocations_per_binding, number as usize);
        }
    }
}
