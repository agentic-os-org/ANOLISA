//! Reserve one optional evaluation slot and release it before observation storage.

use super::{audit, policy, Runtime};
use crate::{rejected, Result};
use std::{
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::Instant,
};

impl Runtime {
    pub(super) fn reserve_shadow(&self, key: &str, automatic: bool) -> bool {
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
                    instance_id: entry.instance_id.clone(),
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
                    .check_provider_admission(instance_id, execution)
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

pub(in crate::runtime) struct ShadowEvent {
    pub(in crate::runtime) key: String,
    instance_id: String,
    cancelled: Arc<AtomicBool>,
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
