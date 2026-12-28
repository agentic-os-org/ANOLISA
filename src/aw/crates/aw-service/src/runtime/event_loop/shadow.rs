//! Reserve one optional evaluation slot and release it before observation storage.

use super::{audit, policy, Runtime};
use crate::runtime::{lock_state, process::Process};
use crate::{rejected, Result};
use std::{
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    thread,
    time::{Duration, Instant},
};

impl Runtime {
    pub(super) fn reserve_shadow(&self, key: &str, automatic: bool, deadline: Instant) -> bool {
        // Use the same lock order as cancellation. A release sees either the
        // foreground event or the optional reservation, never a gap between.
        let Ok(mut events) = self.events.lock() else {
            return false;
        };
        let Ok(mut shadow) = self.shadow.lock() else {
            return false;
        };
        let reserved = shadow.is_none()
            && events.get(key).is_some_and(|entry| {
                if entry.cancelled.load(Ordering::Acquire) || self.stopped.load(Ordering::Acquire) {
                    return false;
                }
                *shadow = Some(ShadowEvent {
                    key: key.into(),
                    deadline,
                    instance_id: entry.instance_id.clone(),
                    released_scope: None,
                    cancelled: Arc::clone(&entry.cancelled),
                });
                true
            });
        // Native callbacks have settled. A manual OpenEvent retains its
        // explicit CloseEvent/expiry contract, regardless of step mode.
        if automatic {
            events.remove(key);
        }
        reserved
    }

    pub(in crate::runtime) fn cancel_shadow(
        &self,
        applies: impl FnOnce(&str) -> bool,
    ) -> Result<bool> {
        let shadow = self.shadow.lock().map_err(|_| rejected("state_poisoned"))?;
        Ok(shadow.as_ref().is_some_and(|event| {
            if applies(&event.instance_id) {
                event.cancelled.store(true, Ordering::Release);
                true
            } else {
                false
            }
        }))
    }

    pub(super) fn evaluate_shadows(
        &self,
        key: &str,
        instance_id: &str,
        event: &aw_host::Event<'_>,
        execution: Option<&policy::Execution>,
        cancelled: &AtomicBool,
    ) {
        let reservation = ShadowReservation { runtime: self, key };
        let mut records = Vec::new();
        let deadline = event
            .deadline()
            .checked_sub(aw_exec::COOPERATIVE_CHILD_CLEANUP_GRACE);
        let mut steps = event.shadow_steps();
        while let Some(step) = steps.next() {
            let admission = if cancelled.load(Ordering::Acquire)
                || self.stopped.load(Ordering::Acquire)
                || self
                    .check_provider_admission(instance_id, execution, key)
                    .is_err()
            {
                Err("event_closed")
            } else {
                deadline
                    .filter(|deadline| Instant::now() < *deadline)
                    .ok_or("event_budget")
            };
            let deadline = match admission {
                Ok(deadline) => deadline,
                Err(reason) => {
                    records.extend(audit::shadow::unassessed(
                        std::iter::once(step).chain(steps),
                        reason,
                    ));
                    break;
                }
            };
            if let Ok(invocation) = event.invoke_shadow(&step.step_id, deadline, |event| {
                aw_adapter::projection::add_result_projection(event)
                    .map_err(|_| aw_provider::Error::Invalid("result projection failed"))
            }) {
                records.push(audit::invocation(invocation).0);
            } else {
                records.extend(audit::shadow::unassessed(
                    std::iter::once(step),
                    "step_unavailable",
                ));
            }
        }
        // Cleanup only waits for the optional Provider, including child reaping.
        // Observation storage cannot delay the release of its execution slot.
        drop(reservation);
        self.audit.shadow.write(key, records);
    }
}

#[derive(Clone)]
pub(in crate::runtime) struct ReleasedScope {
    pub(in crate::runtime) id: String,
    pub(in crate::runtime) process: Process,
    pub(in crate::runtime) bridge_deadline: Option<Instant>,
}

impl ReleasedScope {
    pub(in crate::runtime) fn bridge_expired(&self) -> bool {
        self.bridge_deadline
            .is_some_and(|deadline| Instant::now() >= deadline)
    }

    pub(in crate::runtime) fn check(&self) -> Result<()> {
        self.process.check()?;
        if self.bridge_expired() {
            return Err(rejected("scope_bridge_expired"));
        }
        Ok(())
    }
}

#[derive(Clone)]
pub(in crate::runtime) struct ShadowEvent {
    pub(in crate::runtime) key: String,
    // Drain ownership can move to the root. The Provider keeps the original
    // scope identity and must still corroborate its process and bridge lease.
    pub(in crate::runtime) instance_id: String,
    pub(in crate::runtime) released_scope: Option<ReleasedScope>,
    pub(in crate::runtime) cancelled: Arc<AtomicBool>,
    deadline: Instant,
}

impl ShadowEvent {
    pub(in crate::runtime) fn matches(&self, id: &str, key: &str) -> bool {
        self.key == key
            && self
                .released_scope
                .as_ref()
                .map_or(&self.instance_id, |released| &released.id)
                == id
            && !self.cancelled.load(Ordering::Acquire)
    }

    pub(in crate::runtime) fn drain(&self, runtime: &Runtime, deadline: Instant) -> Result<()> {
        // Reserve child termination and group verification plus time for the
        // release loop, including on the shorter fallback transport allowance.
        let cleanup = aw_exec::COOPERATIVE_CHILD_CLEANUP_GRACE + Duration::from_millis(100);
        let until = deadline
            .checked_sub(cleanup)
            .unwrap_or_else(Instant::now)
            .min(self.deadline);
        while Instant::now() < until
            && !runtime.stopped.load(Ordering::Acquire)
            && !self.cancelled.load(Ordering::Acquire)
        {
            if lock_state(&runtime.shadow)?
                .as_ref()
                .is_none_or(|event| event.key != self.key)
            {
                return Ok(());
            }
            thread::sleep(Duration::from_millis(5));
        }
        self.cancelled.store(true, Ordering::Release);
        Ok(())
    }
}

pub(super) struct ShadowReservation<'a> {
    pub(super) runtime: &'a Runtime,
    pub(super) key: &'a str,
}

impl Drop for ShadowReservation<'_> {
    fn drop(&mut self) {
        if let Ok(mut shadow) = self.runtime.shadow.lock() {
            if shadow.as_ref().is_some_and(|event| event.key == self.key) {
                shadow.take();
            }
        }
    }
}
