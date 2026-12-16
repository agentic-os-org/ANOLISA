//! Dedicated Binding queue, bounded workers and compensation scanning.
mod queue;
pub use queue::WorkQueue;

use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::Arc;
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use asc_foundation_types::ResourceId;
use asc_pap::BindingReconcileEnqueuer;
use asc_pcp::{AttemptSchedule, BindingReconciler, Clock, Disposition};
use asc_policy_repository::{
    BindingReconcileCatalog, BindingStateRepository, BindingStateSnapshot, BindingStateWrite,
    ReconciliationPatch, StoreError, WriteResult,
};
use asc_policy_types::binding::BindingStatus;
use asc_policy_types::target::{Failure, FailureKind};

const DELETE_RECOVERY_INTERVAL: Duration = Duration::from_secs(30);

/// One shared clock domain for core deadlines and queue timers.
pub struct MonotonicClock(Instant);
impl Default for MonotonicClock {
    fn default() -> Self {
        Self(Instant::now())
    }
}
impl Clock for MonotonicClock {
    fn now_ms(&self) -> u64 {
        u64::try_from(self.0.elapsed().as_millis()).unwrap_or(u64::MAX)
    }
}

/// Attempts are serialized per Binding by the owning Runtime `WorkQueue`.
/// Callers must not concurrently invoke the same Binding through another queue
/// or directly; one Runtime owns scheduling for each Repository.
pub trait ReconcileAttempt: Send + Sync {
    /// Returns the shared clock used by this attempt's deadlines. Wrappers must
    /// delegate to the wrapped core, never construct an independent clock.
    fn clock(&self) -> Arc<dyn Clock>;

    /// # Errors
    /// Returns storage failure or exhausted CAS contention without claiming the
    /// remote operation failed.
    fn reconcile(
        &self,
        id: &ResourceId,
        schedule: &mut AttemptSchedule,
    ) -> Result<Disposition, StoreError>;
}
impl ReconcileAttempt for BindingReconciler {
    fn clock(&self) -> Arc<dyn Clock> {
        self.clock()
    }

    fn reconcile(
        &self,
        id: &ResourceId,
        schedule: &mut AttemptSchedule,
    ) -> Result<Disposition, StoreError> {
        self.reconcile(id, schedule)
    }
}

#[derive(Clone, Copy)]
pub struct RuntimeConfig {
    /// Concurrent synchronous calls across distinct Bindings; default 4, valid 1..=256.
    pub workers: usize,
    /// Maximum distinct queue entries in all states, including Exhausted; default 65,536.
    /// Must be nonzero; no additional application-level upper bound is enforced.
    pub capacity: usize,
    /// Maximum repository candidates per scan page; default 128, valid 1..=1000.
    pub scan_batch: usize,
    /// Interval for retry timer ticks and compensation scans; default 100 ms.
    pub tick_interval: Duration,
    /// Delay for Superseded and repository errors, in whole milliseconds.
    pub storage_retry: Duration,
    /// Automatic reschedules per notification/discovery, excluding the first call.
    /// Exhaustion persists Failed before releasing the slot; unconfirmed writes retain it.
    pub max_auto_retries: u32,
}
impl Default for RuntimeConfig {
    fn default() -> Self {
        Self {
            workers: 4,
            capacity: 65_536,
            scan_batch: 128,
            tick_interval: Duration::from_millis(100),
            storage_retry: Duration::from_secs(1),
            max_auto_retries: 4,
        }
    }
}

/// Owns every worker and scanner handle. Stop admission/requests before shutdown.
/// Shutdown joins real synchronous calls; dropping an async waiter cannot release
/// their execution ownership. The process owner supplies an outer drain deadline.
pub struct ReconciliationRuntime {
    queue: Arc<WorkQueue>,
    handles: Vec<JoinHandle<()>>,
    storage_retry: Duration,
    scope_cleanup_started: bool,
}
impl ReconciliationRuntime {
    /// # Errors
    /// Returns invalid configuration, storage readiness failure or thread creation failure.
    /// # Panics
    /// Panics if the Repository readiness probe panics or internal queue state is poisoned.
    pub fn start<R>(
        repository: Arc<R>,
        reconciler: Arc<dyn ReconcileAttempt>,
        config: RuntimeConfig,
    ) -> Result<Self, StoreError>
    where
        R: BindingStateRepository + BindingReconcileCatalog + 'static,
    {
        if config.workers == 0
            || config.workers > 256
            || config.capacity == 0
            || config.scan_batch == 0
            || config.scan_batch > 1000
            || config.tick_interval.is_zero()
            || config.storage_retry.as_millis() == 0
        {
            return Err(StoreError::Invalid);
        }
        // Establish repository readiness before exposing the notification port.
        repository.scan_reconciliation(None, 1)?;
        let clock = reconciler.clock();
        let queue = Arc::new(WorkQueue::new(config.capacity, config.max_auto_retries));
        let mut service = Self {
            queue: queue.clone(),
            handles: vec![],
            storage_retry: config.storage_retry,
            scope_cleanup_started: false,
        };
        for index in 0..config.workers {
            let repository = repository.clone();
            let reconciler = reconciler.clone();
            let clock = clock.clone();
            let queue = queue.clone();
            service.spawn(format!("binding-worker-{index}"), move || {
                while let Some(id) = queue.take() {
                    run_attempt(
                        repository.as_ref(),
                        reconciler.as_ref(),
                        clock.as_ref(),
                        &queue,
                        id,
                        config.storage_retry,
                    );
                }
            })?;
        }
        drop(reconciler);
        service.spawn("binding-timer".into(), move || {
            let mut cursor = None;
            let mut next_recovery = retry_at(clock.now_ms(), DELETE_RECOVERY_INTERVAL);
            let mut recover_deletions = false;
            loop {
                let now = clock.now_ms();
                queue.tick(now);
                match repository.scan_reconciliation(cursor.as_ref(), config.scan_batch) {
                    Ok(batch) => {
                        if cursor.is_none() {
                            recover_deletions = now >= next_recovery;
                            if recover_deletions {
                                next_recovery = retry_at(now, DELETE_RECOVERY_INTERVAL);
                            }
                        }
                        cursor = if batch.len() < config.scan_batch {
                            None
                        } else {
                            batch.last().map(|c| c.id.clone())
                        };
                        let mut scan_failed = false;
                        let candidates = batch.into_iter().filter_map(|candidate| {
                            let runnable = match candidate.status {
                                BindingStatus::PendingApply | BindingStatus::PendingDelete => true,
                                BindingStatus::ApplyFailed | BindingStatus::DeleteFailed if recover_deletions => {
                                    recover_withdrawal(repository.as_ref(), &candidate.id).unwrap_or_else(|error| {
                                        tracing::warn!(target: "asc_process_diagnostic", binding_id = %candidate.id, %error, "cannot recover Binding withdrawal");
                                        scan_failed = true;
                                        false
                                    })
                                }
                                status => status.is_reconciling(),
                            };
                            runnable.then_some((candidate.id, None))
                        }).collect::<Vec<_>>();
                        queue.state.lock().unwrap().scan_failed = scan_failed;
                        queue.discover_many(candidates, clock.now_ms());
                    }
                    Err(_) => queue.state.lock().unwrap().scan_failed = true,
                }
                if !queue.wait_tick(config.tick_interval) {
                    break;
                }
            }
        })?;
        Ok(service)
    }

    fn spawn(
        &mut self,
        name: String,
        task: impl FnOnce() + Send + 'static,
    ) -> Result<(), StoreError> {
        let queue = self.queue.clone();
        if let Ok(handle) = thread::Builder::new().name(name).spawn(move || {
            if catch_unwind(AssertUnwindSafe(task)).is_err() {
                queue.fail();
            }
        }) {
            self.handles.push(handle);
            Ok(())
        } else {
            self.queue.fail();
            Err(StoreError::Unavailable)
        }
    }

    /// Starts one owned Scope cleanup worker after discovery is wired.
    /// # Errors
    /// Returns Invalid on repeat registration or Unavailable if stopped or spawning fails.
    /// # Panics
    /// Panics if internal queue state is poisoned.
    pub fn set_scope_cleanup(
        &mut self,
        cleanup: impl Fn() + Send + Sync + 'static,
    ) -> Result<(), StoreError> {
        if self.scope_cleanup_started {
            return Err(StoreError::Invalid);
        }
        if self.queue.state.lock().unwrap().stopped {
            return Err(StoreError::Unavailable);
        }
        let queue = self.queue.clone();
        let interval = self.storage_retry;
        self.spawn("scope-cleanup-worker".into(), move || {
            while !queue.state.lock().unwrap().stopped {
                cleanup();
                if !queue.wait_scope_cleanup(interval) {
                    break;
                }
            }
        })?;
        self.scope_cleanup_started = true;
        Ok(())
    }

    pub fn enqueuer(&self) -> Arc<WorkQueue> {
        self.queue.clone()
    }
    /// # Errors
    /// Reports a worker/scanner failure after joining all actual calls.
    /// # Panics
    /// Panics if internal queue state is poisoned.
    pub fn shutdown(mut self) -> Result<(), StoreError> {
        self.queue.stop();
        let mut failed = false;
        for handle in self.handles.drain(..) {
            failed |= handle.join().is_err();
        }
        if failed || self.queue.state.lock().unwrap().fatal {
            Err(StoreError::Unavailable)
        } else {
            Ok(())
        }
    }
}
// The persisted Binding owns withdrawal even if discovery cannot verify the process again.
fn recover_withdrawal(
    repository: &dyn BindingStateRepository,
    id: &ResourceId,
) -> Result<bool, StoreError> {
    let Some(snapshot) = repository.get_binding_state(id)? else {
        return Ok(false);
    };
    if snapshot.withdrawal_targets().next().is_some() {
        return Ok(true);
    }
    let mut status = snapshot.binding.status.clone();
    let Some(selection) = &snapshot.binding.spec.policy.deployment else {
        return Ok(false);
    };
    // File replacement withdraws every old target before registering any current target.
    // Retire a failed Binding with only old targets; discovery admits its replacement.
    let cleanup_pending = match status.phase {
        BindingStatus::DeleteFailed => true,
        BindingStatus::ApplyFailed => {
            selection.backend == asc_policy_types::policy::DeploymentBackend::ActPlane
                && !snapshot.deployments.is_empty()
                && snapshot
                    .deployments
                    .iter()
                    .all(|d| d.revision < snapshot.binding.spec.binding_revision)
        }
        _ => false,
    };
    if cleanup_pending && status.error.as_ref().is_some_and(Failure::is_recoverable) {
        status.phase = BindingStatus::PendingDelete;
        status.error = None;
        let result = repository.compare_exchange_binding_state(
            &snapshot,
            &BindingStateWrite::patch(ReconciliationPatch {
                status: Some(status),
                deployments: None,
            }),
        )?;
        return Ok(result != WriteResult::Conflict);
    }
    Ok(false)
}

impl Drop for ReconciliationRuntime {
    fn drop(&mut self) {
        self.queue.stop();
        for handle in self.handles.drain(..) {
            let _ = handle.join();
        }
    }
}

#[tracing::instrument(skip_all, name = "policy.reconcile", fields(binding_id = %id))]
fn run_attempt(
    repository: &dyn BindingStateRepository,
    reconciler: &dyn ReconcileAttempt,
    clock: &dyn Clock,
    queue: &WorkQueue,
    id: ResourceId,
    storage_retry: Duration,
) {
    // The core finishes panic bookkeeping before unwinding here.
    // Keep Running until that unwind and the state check finish.
    let mut schedule = queue.take_schedule(&id);
    let mut original = None;
    let result = catch_unwind(AssertUnwindSafe(|| {
        let result = if let Some((expected, write)) = &schedule.pending_termination {
            // Confirm this exact terminal write before admitting another attempt.
            let result = repository.compare_exchange_binding_state(expected, write)?;
            schedule.pending_termination = None;
            Ok(if result == WriteResult::Conflict {
                Disposition::Superseded
            } else {
                Disposition::Completed
            })
        } else {
            original = repository.get_binding_state(&id)?;
            if !schedule.has_pending_storage()
                && let Some(current) = &original
                && schedule
                    .status_version
                    .is_some_and(|v| v != current.status_version)
            {
                // A persisted newer intent starts a fresh queue budget even
                // when its post-commit notification was lost.
                let _ = queue.enqueue(&id);
                schedule.status_version = Some(current.status_version);
            }
            tracing::debug!(
                target: "asc_observability::diagnostic", component = "policy_runtime",
                binding_id = %id,
                scope_id = ?original.as_ref().map(|state| &state.binding.spec.scope.scope_id),
                phase = ?original.as_ref().map(|state| state.binding.status.phase),
                status_version = ?original.as_ref().map(|state| state.status_version),
                "binding attempt started"
            );
            reconciler.reconcile(&id, &mut schedule)
        };
        tracing::debug!(
            target: "asc_observability::diagnostic", component = "policy_runtime",
            binding_id = %id, result = ?result,
            "binding attempt finished"
        );
        Ok::<_, StoreError>(scheduling_decision(
            repository,
            &id,
            &result,
            clock.now_ms(),
            storage_retry,
            schedule.next_attempt_at,
        ))
    }));
    let pending_storage = schedule.has_pending_storage();
    let owned_version = schedule
        .status_version
        .or_else(|| original.as_ref().map(|r| r.status_version));
    queue.save_schedule(&id, schedule);
    let (deadline, auto_retry) = match result {
        Ok(Ok(decision)) => decision,
        Ok(Err(error)) => (
            Some(error_retry_at(&id, error, clock.now_ms(), storage_retry)),
            matches!(error, StoreError::Contended | StoreError::Invalid),
        ),
        Err(_) if pending_storage => (Some(retry_at(clock.now_ms(), storage_retry)), false),
        Err(_) => {
            finish_failed(
                repository,
                queue,
                id,
                original.as_ref(),
                owned_version,
                retry_at(clock.now_ms(), storage_retry),
                "RECONCILE_WORKER_PANICKED",
            );
            return;
        }
    };
    if queue.finish(id.clone(), deadline, auto_retry) {
        finish_failed(
            repository,
            queue,
            id,
            original.as_ref(),
            owned_version,
            retry_at(clock.now_ms(), storage_retry),
            "RECONCILE_RETRY_EXHAUSTED",
        );
    }
}

// Keep Running across all terminalization I/O. Notifications set dirty and cannot
// start another worker until the conditional write and confirmation have finished.
fn finish_failed(
    repository: &dyn BindingStateRepository,
    queue: &WorkQueue,
    id: ResourceId,
    original: Option<&BindingStateSnapshot>,
    owned_version: Option<i64>,
    storage_retry_at: u64,
    code: &str,
) {
    let confirmed = catch_unwind(AssertUnwindSafe(|| -> Result<bool, StoreError> {
        let Some(current) = repository.get_binding_state(&id)? else {
            return Ok(true);
        };
        if matches!(
            current.binding.status.phase,
            BindingStatus::Ready
                | BindingStatus::ApplyFailed
                | BindingStatus::DeleteFailed
                | BindingStatus::Deleted
        ) {
            return Ok(true);
        }
        if queue.is_dirty(&id) {
            return Ok(false);
        }
        let Some(original) = original else {
            return Ok(false);
        };
        let deleting = |status| {
            matches!(
                status,
                BindingStatus::PendingDelete
                    | BindingStatus::Deleting
                    | BindingStatus::DeleteFailed
            )
        };
        if Some(current.status_version) != owned_version
            || current.binding.spec.binding_revision != original.binding.spec.binding_revision
            || deleting(current.binding.status.phase) != deleting(original.binding.status.phase)
        {
            // A newer intent wins even if its post-commit notification is delayed.
            let _ = queue.enqueue(&id);
            return Ok(false);
        }
        let mut status = current.binding.status.clone();
        status.phase = if deleting(current.binding.status.phase) {
            BindingStatus::DeleteFailed
        } else {
            BindingStatus::ApplyFailed
        };
        // No spec/deployment patch: all target cleanup responsibility survives.
        status.error = Some(Failure::new(FailureKind::Rejected, code));
        let write = BindingStateWrite::patch(ReconciliationPatch {
            status: Some(status),
            deployments: None,
        });
        queue
            .state
            .lock()
            .unwrap()
            .schedules
            .entry(id.clone())
            .or_default()
            .pending_termination = Some((current.clone(), write.clone()));
        let result = repository.compare_exchange_binding_state(&current, &write)?;
        queue
            .state
            .lock()
            .unwrap()
            .schedules
            .entry(id.clone())
            .or_default()
            .pending_termination = None;
        match result {
            WriteResult::Applied(_) | WriteResult::AlreadyApplied(_) => Ok(true),
            WriteResult::Conflict => {
                // Never retry this old failure write against a fresh snapshot.
                let _ = queue.enqueue(&id);
                Ok(false)
            }
        }
    }));
    let terminal = matches!(confirmed, Ok(Ok(true)));
    if !terminal {
        tracing::warn!(target: "asc_process_diagnostic", "binding reconciliation {id}: termination unconfirmed ({code})");
    }
    if !terminal
        && queue
            .state
            .lock()
            .unwrap()
            .schedules
            .get(&id)
            .is_some_and(AttemptSchedule::has_pending_storage)
    {
        // The timer owns storage backoff; this does not spend an automatic retry.
        queue.finish(id, Some(storage_retry_at), false);
    } else {
        queue.finish_terminalization(id, terminal);
    }
}

fn scheduling_decision(
    repository: &dyn BindingStateRepository,
    id: &ResourceId,
    result: &Result<Disposition, StoreError>,
    now: u64,
    delay: Duration,
    deadline: Option<u64>,
) -> (Option<u64>, bool) {
    let decision = match result {
        Ok(Disposition::RetryAt { at }) => {
            // A deadline can pass during bookkeeping. Still yield
            // to the timer rather than immediately retrying.
            Ok((Some((*at).max(now.saturating_add(1))), true))
        }
        Ok(Disposition::DeferredAt { at }) => Ok((Some((*at).max(now.saturating_add(1))), false)),
        Ok(Disposition::Superseded) => Ok((Some(retry_at(now, delay)), true)),
        Ok(Disposition::Skipped) => repository.get_binding_state(id).map(|record| {
            let deadline = record
                .filter(|r| {
                    matches!(
                        r.binding.status.phase,
                        BindingStatus::PendingApply | BindingStatus::PendingDelete
                    )
                })
                .and(deadline);
            (deadline, false)
        }),
        Ok(Disposition::Completed | Disposition::Failed { .. }) => Ok((None, false)),
        Err(error) => Err(*error),
    };
    match decision {
        Ok(decision) => decision,
        Err(error) => (
            Some(error_retry_at(id, error, now, delay)),
            matches!(error, StoreError::Contended | StoreError::Invalid),
        ),
    }
}

fn error_retry_at(id: &ResourceId, error: StoreError, now: u64, delay: Duration) -> u64 {
    // Errors may prevent recording diagnostics in the Binding. Only emit the ID
    // and the closed, payload-free error enum; contention is routine scheduling.
    if error != StoreError::Contended {
        tracing::warn!(target: "asc_process_diagnostic", "binding reconciliation {id}: {error}");
    }
    retry_at(now, delay)
}

fn retry_at(now: u64, delay: Duration) -> u64 {
    now.saturating_add(u64::try_from(delay.as_millis()).unwrap_or(u64::MAX))
}

#[cfg(test)]
mod tests;
