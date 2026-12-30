use std::collections::{BTreeMap, BTreeSet};
use std::panic::{AssertUnwindSafe, catch_unwind, resume_unwind};
use std::sync::{Arc, Mutex};

use asc_foundation_types::ResourceId;
use asc_policy_types::binding::{
    BindingInstance, BindingStatus, DeployStatus, DeploymentStatus, PreparedBinding,
    SkippedStatement, TranslateStatus,
};
use asc_policy_types::target::{TargetBindingPlan, TranslationOutcome};

use crate::{
    AttemptOutcome, BindingStateRepository, Clock, DeploymentReport, Disposition, ExecutionSlot,
    ExpectedBinding, Failure, FailureKind, Observation, PreparedAttempt, Presence, ReconcileRecord,
    RetryPolicy, StoreError, TargetBindingAdapter, TargetDeploymentClient,
    TargetDeploymentClientFactory, TargetRef,
};

type RouteSelector = dyn Fn(&PreparedBinding) -> String + Send + Sync;
/// Independent translation result for one selected route.
pub type RoutePlan = (
    String,
    Result<(TargetBindingPlan, Vec<SkippedStatement>), Failure>,
);
type PlanBuilder = dyn Fn(&PreparedBinding) -> Result<Vec<RoutePlan>, Failure> + Send + Sync;
type GroupBuilder = dyn Fn(&PreparedBinding, &[PreparedBinding]) -> RoutePlan + Send + Sync;
type GroupLocks = BTreeMap<(BindingInstance, Option<String>), Arc<Mutex<crate::AttemptSchedule>>>;
type PreparedTarget = (PreparedAttempt, Arc<dyn TargetDeploymentClient>);

/// Pure orchestration over repository, Adapter and Client ports. The caller
/// serializes attempts for each Binding, including across core instances.
pub struct BindingReconciler {
    state: crate::state::ReconcileState,
    adapter: Arc<dyn TargetBindingAdapter>,
    client_factories: BTreeMap<String, Arc<dyn TargetDeploymentClientFactory>>,
    apply_route: String,
    route_selector: Option<Arc<RouteSelector>>,
    plan_builder: Option<Arc<PlanBuilder>>,
    group_builder: Option<Arc<GroupBuilder>>,
    groups: Mutex<GroupLocks>,
    clock: Arc<dyn Clock>,
    retry: RetryPolicy,
}

impl BindingReconciler {
    /// Routes are stable configuration references, never endpoint credentials.
    /// The caller must serialize all calls for a Binding in the same store.
    /// The scheduling caller retains unresolved storage work between calls.
    /// # Errors
    /// Rejects invalid retry configuration or a missing Apply Client factory.
    pub fn new(
        repository: Arc<dyn BindingStateRepository>,
        adapter: Arc<dyn TargetBindingAdapter>,
        client_factories: BTreeMap<String, Arc<dyn TargetDeploymentClientFactory>>,
        apply_route: String,
        clock: Arc<dyn Clock>,
        retry: RetryPolicy,
    ) -> Result<Self, StoreError> {
        crate::retry::validate(retry)?;
        if !client_factories.contains_key(&apply_route) {
            return Err(StoreError::Invalid);
        }
        Ok(Self {
            state: crate::state::ReconcileState { repository },
            adapter,
            client_factories,
            apply_route,
            route_selector: None,
            plan_builder: None,
            group_builder: None,
            groups: Mutex::default(),
            clock,
            retry,
        })
    }

    /// Selects a fixed execution route from each immutable Binding snapshot.
    #[must_use]
    pub fn with_route_selector(
        mut self,
        selector: impl Fn(&PreparedBinding) -> String + Send + Sync + 'static,
    ) -> Self {
        self.route_selector = Some(Arc::new(selector));
        self
    }

    /// Builds ordered target plans together so translation can share parsed input.
    /// Adapts builders that produce complete plans without per-route diagnostics.
    /// The builder must perform no target I/O.
    #[must_use]
    pub fn with_plan_builder(
        self,
        builder: impl Fn(&PreparedBinding) -> Result<Vec<(String, TargetBindingPlan)>, Failure>
        + Send
        + Sync
        + 'static,
    ) -> Self {
        self.with_route_planner(move |binding| {
            Ok(builder(binding)?
                .into_iter()
                .map(|(route, plan)| (route, Ok((plan, Vec::new()))))
                .collect())
        })
    }

    /// Shares source validation while retaining each route's translation result.
    #[must_use]
    pub fn with_route_planner(
        mut self,
        builder: impl Fn(&PreparedBinding) -> Result<Vec<RoutePlan>, Failure> + Send + Sync + 'static,
    ) -> Self {
        self.plan_builder = Some(Arc::new(builder));
        self
    }

    /// Reconcile one complete installation per verified cgroup and optional session.
    /// The first argument supplies deployment identity only. Translate the source
    /// Bindings independently so statement IDs stay local to each policy.
    #[must_use]
    pub fn with_cgroup_planner(
        mut self,
        build: impl Fn(&PreparedBinding, &[PreparedBinding]) -> RoutePlan + Send + Sync + 'static,
    ) -> Self {
        self.group_builder = Some(Arc::new(build));
        self
    }

    /// Shares the exact clock used to compute retry deadlines with the scheduler.
    pub fn clock(&self) -> Arc<dyn Clock> {
        self.clock.clone()
    }

    /// Reloads current state and executes at most one due attempt from scratch.
    /// The caller retains `schedule` between calls and discards it on process exit.
    /// The returned retry deadline is for the caller's timer; it is not stored.
    ///
    /// This synchronous call is intentionally not cancellation-safe by dropping
    /// an async wrapper: callers must retain/join their blocking task. No task is
    /// spawned or detached here. The caller must retain exclusive scheduling of
    /// this Binding until the call returns or finishes unwinding, including panic
    /// bookkeeping. In production, one Runtime `WorkQueue` per store owns this rule.
    /// # Errors
    /// Storage failure or exhausted CAS contention never implies remote failure
    /// or success. The schedule retains unresolved writes and outcomes until they
    /// are confirmed; process restart recovers from durable target responsibilities.
    /// # Panics
    /// Resumes a port panic after attempting terminal bookkeeping.
    /// The caller must catch the attempt panic, inspect committed state and finish
    /// scheduling this ID before continuing other work. Unwinding never proves remote absence.
    pub fn reconcile(
        &self,
        id: &ResourceId,
        schedule: &mut crate::AttemptSchedule,
    ) -> Result<Disposition, StoreError> {
        if let Some(build) = &self.group_builder
            && let Some(source) = self.state.read(id)?
            && let BindingInstance::Cgroup(_) = &source.binding.spec.scope.instance
        {
            let scope = &source.binding.spec.scope;
            let key = (scope.instance.clone(), scope.session_id.clone());
            let lock = {
                let mut groups = self
                    .groups
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner);
                // A sibling notification must respect the same retry deadline.
                // Keep a schedule only during execution or backoff.
                groups.retain(|_, lock| {
                    Arc::strong_count(lock) > 1
                        || lock.try_lock().is_ok_and(|s| s.next_attempt_at.is_some())
                });
                groups.entry(key).or_default().clone()
            };
            let mut shared = match lock.try_lock() {
                Ok(guard) => guard,
                Err(std::sync::TryLockError::Poisoned(error)) => error.into_inner(),
                Err(std::sync::TryLockError::WouldBlock) => {
                    return Ok(Disposition::DeferredAt {
                        at: self.clock.now_ms().saturating_add(100),
                    });
                }
            };
            // Reload under the group lock. A sibling may have finished this
            // notification or changed a Delete into a full replacement.
            let Some(group) = self.state.repository.clone().cgroup_attempt(id)? else {
                return Ok(Disposition::Skipped);
            };
            let build = build.clone();
            let core = Self {
                state: crate::state::ReconcileState {
                    repository: group.repository,
                },
                adapter: self.adapter.clone(),
                client_factories: self.client_factories.clone(),
                apply_route: self.apply_route.clone(),
                route_selector: None,
                plan_builder: Some(Arc::new(move |binding| {
                    Ok(vec![build(binding, &group.sources)])
                })),
                group_builder: None,
                groups: Mutex::default(),
                clock: self.clock.clone(),
                retry: self.retry,
            };
            // A retained write belongs exclusively to its pinned membership.
            // A new attempt replays durable targets rather than applying a
            // previous batch's completion to a different set of sources.
            shared.slot = ExecutionSlot::default();
            let result = core.reconcile_one(&group.id, &mut shared);
            schedule.status_version = shared.status_version;
            schedule.next_attempt_at = shared.next_attempt_at;
            return result;
        }
        self.reconcile_one(id, schedule)
    }

    fn reconcile_one(
        &self,
        id: &ResourceId,
        schedule: &mut crate::AttemptSchedule,
    ) -> Result<Disposition, StoreError> {
        let mut slot = std::mem::take(&mut schedule.slot);
        // Keep retained completion evidence available for panic bookkeeping.
        // The caller retains the Running entry throughout this unwind boundary.
        let result = catch_unwind(AssertUnwindSafe(|| {
            self.reconcile_attempt(id, &mut slot, schedule)
        }));
        match result {
            Ok(result) => {
                if result.is_err() {
                    if slot.attempt_counted && !slot.remote_started {
                        schedule.attempts_started = schedule.attempts_started.saturating_sub(1);
                        slot.attempt_counted = false;
                    }
                    if !slot.actual_outcome {
                        slot.pending = None;
                    }
                    schedule.slot = slot;
                }
                result
            }
            Err(payload) => {
                // Preserve an actual completion over the provisional panic
                // failure. Retain unresolved receipts when bookkeeping also fails.
                let _ = catch_unwind(AssertUnwindSafe(|| {
                    if slot.unconfirmed.is_some() {
                        self.state.resolve(&mut slot.unconfirmed)?;
                    }
                    if let Some(outcome) = slot.pending.clone() {
                        slot.actual_outcome = true;
                        self.commit(&outcome, &mut slot.completion, schedule)?;
                        slot.pending = None;
                    }
                    Ok::<_, StoreError>(())
                }));
                schedule.slot = slot;
                // The owner catches this attempt failure without stopping other Bindings.
                resume_unwind(payload)
            }
        }
    }

    fn reconcile_attempt(
        &self,
        id: &ResourceId,
        slot: &mut ExecutionSlot,
        schedule: &mut crate::AttemptSchedule,
    ) -> Result<Disposition, StoreError> {
        if slot.unconfirmed.is_some() {
            self.state.resolve(&mut slot.unconfirmed)?;
        }
        if let Some(outcome) = slot.pending.clone() {
            let disposition = self.commit(&outcome, &mut slot.completion, schedule)?;
            slot.pending = None;
            return Ok(disposition);
        }
        slot.remote_started = false;
        slot.attempt_counted = false;
        self.state.repository.check_writable()?;
        let Some(mut record) = self.state.read(id)? else {
            return Ok(Disposition::Skipped);
        };
        schedule.observe(&record.binding);
        schedule.status_version = Some(record.status_version);
        let withdrawal: Vec<_> = record.withdrawal_targets().cloned().collect();
        if !withdrawal.is_empty() {
            return self.withdraw_before_admission(&record, slot, &withdrawal);
        }
        // Caller serialization guarantees any earlier invocation has exited.
        // Recovery preserves budget and cannot overwrite a newer CRUD intent.
        if record.binding.status.phase.is_reconciling() {
            if !self.state.recover(
                &record,
                self.clock.now_ms(),
                self.retry,
                schedule,
                &mut slot.unconfirmed,
            )? {
                return Ok(Disposition::Superseded);
            }
            let Some(latest) = self.state.read(id)? else {
                return Ok(Disposition::Skipped);
            };
            record = latest;
        }
        if !matches!(
            record.binding.status.phase,
            BindingStatus::PendingApply | BindingStatus::PendingDelete
        ) || schedule
            .next_attempt_at
            .is_some_and(|at| at > self.clock.now_ms())
        {
            return Ok(Disposition::Skipped);
        }
        let mut expected = ExpectedBinding::from_snapshot(&record);
        expected.status_version = record
            .status_version
            .checked_add(1)
            .ok_or(StoreError::Invalid)?;
        expected.status = expected
            .status
            .start_reconcile()
            .map_err(|_| StoreError::Invalid)?;
        // Install before claim: a repository wrapper may panic after committing
        // the claim but before returning it. CAS prevents failing unclaimed work.
        slot.pending = Some(AttemptOutcome {
            final_route: None,
            next_status: expected
                .status
                .fail_reconcile()
                .map_err(|_| StoreError::Invalid)?,
            expected,
            observations: vec![],
            next_attempt_at: None,
            error: Some(Failure::new(
                FailureKind::Rejected,
                "RECONCILE_WORKER_PANICKED",
            )),
        });
        slot.attempt_counted = true;
        let claimed = self.state.claim(
            &record,
            self.clock.now_ms(),
            self.retry,
            schedule,
            &mut slot.unconfirmed,
        );
        let mut claimed = match claimed {
            Ok(Some(claimed)) => claimed,
            other => {
                slot.pending = None;
                return other.map(|_| Disposition::Superseded);
            }
        };
        let mut final_route = None;
        let Some(report) = self.execute(&mut claimed, slot, &mut final_route)? else {
            slot.pending = None;
            return Ok(Disposition::Superseded);
        };
        slot.pending = Some(self.outcome(&claimed, report, schedule, final_route)?);
        slot.actual_outcome = true;
        schedule.next_attempt_at = slot.pending.as_ref().and_then(|o| o.next_attempt_at);
        let disposition = self.commit(
            slot.pending.as_ref().ok_or(StoreError::Invalid)?,
            &mut slot.completion,
            schedule,
        )?;
        slot.pending = None;
        Ok(disposition)
    }

    // An obsolete snapshot or a refused queue entry authorizes cleanup only.
    // Preserve its lifecycle so a later process observation can advance the same ID.
    fn withdraw_before_admission(
        &self,
        record: &ReconcileRecord,
        slot: &mut ExecutionSlot,
        targets: &[TargetRef],
    ) -> Result<Disposition, StoreError> {
        let Some(report) = self.delete_targets(record, slot, targets)? else {
            return Ok(Disposition::Superseded);
        };
        if !self.state.save_progress(
            &ExpectedBinding::from_snapshot(record),
            None,
            &report.observations,
            &mut slot.unconfirmed,
        )? {
            return Ok(Disposition::Superseded);
        }
        Ok(match report.error {
            Some(error) => Disposition::Failed { error },
            None => Disposition::Completed,
        })
    }

    fn execute(
        &self,
        record: &mut ReconcileRecord,
        slot: &mut ExecutionSlot,
        final_route: &mut Option<DeploymentStatus>,
    ) -> Result<Option<DeploymentReport>, StoreError> {
        let expected = ExpectedBinding::from_snapshot(record);
        let deleting = expected.status == BindingStatus::Deleting;
        let withdraw_before_replacement = record.withdraw_before_replacement();
        let retiring: Vec<_> = record
            .deployments
            .iter()
            .filter(|d| deleting || (withdraw_before_replacement && d.revision < expected.revision))
            .map(|d| d.target.clone())
            .collect();
        if deleting || !retiring.is_empty() {
            let Some(report) = self.delete_targets(record, slot, &retiring)? else {
                return Ok(None);
            };
            if deleting || report.error.is_some() {
                return Ok(Some(report));
            }
            // Confirm withdrawal before translation or installation of the new file revision.
            if !self.state.save_progress(
                &expected,
                None,
                &report.observations,
                &mut slot.unconfirmed,
            )? {
                return Ok(None);
            }
            record
                .deployments
                .retain(|d| d.revision == expected.revision);
        }
        self.apply_routes(record, slot, final_route)
    }

    fn apply_routes(
        &self,
        record: &ReconcileRecord,
        slot: &mut ExecutionSlot,
        final_route: &mut Option<DeploymentStatus>,
    ) -> Result<Option<DeploymentReport>, StoreError> {
        let expected = ExpectedBinding::from_snapshot(record);
        let plans = match self.plans(record) {
            Ok(plans) => plans,
            Err(error) => {
                return Ok(Some(DeploymentReport {
                    observations: vec![],
                    error: Some(error),
                }));
            }
        };
        if record
            .deployments
            .iter()
            .any(|old| !plans.iter().any(|(route, _)| route == &old.target.route))
        {
            return Ok(Some(DeploymentReport {
                observations: vec![],
                error: Some(Failure::new(
                    FailureKind::Rejected,
                    "RECONCILE_TARGET_UNAVAILABLE",
                )),
            }));
        }
        let mut aggregate = DeploymentReport {
            observations: vec![],
            error: None,
        };
        let count = plans.len();
        for (index, (route, translation)) in plans.into_iter().enumerate() {
            let (plan, translate) = match translation {
                Ok((plan, skipped)) => (
                    Some(plan),
                    if skipped.is_empty() {
                        TranslateStatus::Succeeded
                    } else {
                        TranslateStatus::Partial { skipped }
                    },
                ),
                Err(error) => {
                    merge_error(&mut aggregate, &error);
                    (None, TranslateStatus::Failed { error })
                }
            };
            let mut status = DeploymentStatus {
                route,
                translate: Some(translate),
                deploy: None,
            };
            if !self
                .state
                .save_progress(&expected, Some(&status), &[], &mut slot.unconfirmed)?
            {
                return Ok(None);
            }
            let Some(plan) = plan else { continue };
            let (saved, client) = match self.prepare_target(record, &status.route, &plan) {
                Ok(prepared) => prepared,
                Err(error) => {
                    merge_error(&mut aggregate, &error);
                    status.deploy = Some(DeployStatus::Failed { error });
                    if !self.state.save_progress(
                        &expected,
                        Some(&status),
                        &[],
                        &mut slot.unconfirmed,
                    )? {
                        return Ok(None);
                    }
                    continue;
                }
            };
            let target = &saved.prepared.target;
            let previous = previous_targets(record, target);
            let mut touched = previous.clone();
            touched.push(target.clone());
            if !self
                .state
                .register(&expected, Some(&saved), &touched, &mut slot.unconfirmed)?
            {
                return Ok(None);
            }
            let report = self.dispatch(&saved, client.as_ref(), &previous, slot)?;
            if let Some(error) = &report.error {
                merge_error(&mut aggregate, error);
            }
            status.deploy = Some(deploy_status(&report, target));
            if index + 1 == count {
                // Retain the last remote result with completion so a failed commit
                // can replay the receipt without repeating the remote request.
                aggregate.observations = report.observations;
                *final_route = Some(status);
            } else if !self.state.save_progress(
                &expected,
                Some(&status),
                &report.observations,
                &mut slot.unconfirmed,
            )? {
                return Ok(None);
            }
        }
        Ok(Some(aggregate))
    }

    fn dispatch(
        &self,
        saved: &PreparedAttempt,
        client: &dyn TargetDeploymentClient,
        previous: &[TargetRef],
        slot: &mut ExecutionSlot,
    ) -> Result<DeploymentReport, StoreError> {
        let target = &saved.prepared.target;
        let mut required: Vec<_> = previous
            .iter()
            .map(|target| Observation {
                target: target.clone(),
                presence: Presence::Absent,
            })
            .collect();
        required.push(Observation {
            target: target.clone(),
            presence: Presence::Present,
        });
        self.state.repository.check_writable()?;
        slot.remote_started = true;
        let report = if saved.is_update {
            client.update(previous, &saved.prepared)
        } else {
            client.create(&saved.prepared)
        };
        Ok(validate_report(report, &required))
    }

    fn plans(&self, record: &ReconcileRecord) -> Result<Vec<RoutePlan>, Failure> {
        let plans = if let Some(build) = &self.plan_builder {
            let mut plans = build(&record.binding.spec)
                .map_err(|error| Failure::new(error.kind, &error.code))?;
            for (_, translation) in &mut plans {
                if let Err(error) = translation {
                    *error = Failure::new(error.kind, &error.code);
                }
            }
            plans
        } else {
            let route = self.route_selector.as_ref().map_or_else(
                || self.apply_route.clone(),
                |select| select(&record.binding.spec),
            );
            vec![(
                route,
                route_translation(self.adapter.translate(&record.binding.spec)),
            )]
        };
        if plans.is_empty()
            || plans
                .iter()
                .map(|(route, _)| route)
                .collect::<BTreeSet<_>>()
                .len()
                != plans.len()
        {
            return Err(Failure::new(
                FailureKind::Rejected,
                "RECONCILE_INVALID_ROUTES",
            ));
        }
        Ok(plans)
    }

    fn prepare_target(
        &self,
        record: &ReconcileRecord,
        route: &str,
        plan: &TargetBindingPlan,
    ) -> Result<PreparedTarget, Failure> {
        let client = self
            .client_factories
            .get(route)
            .ok_or_else(|| retryable("RECONCILE_TARGET_UNAVAILABLE"))?
            .open()
            .map_err(|error| Failure::new(error.kind, &error.code))?;
        let prepared = client
            .prepare_apply(plan)
            .map_err(|error| Failure::new(error.kind, &error.code))?;
        if prepared.target.route != route
            || prepared.target.id.is_empty()
            || prepared.format.is_empty()
        {
            return Err(Failure::new(
                FailureKind::Rejected,
                "RECONCILE_INVALID_PREPARED",
            ));
        }
        if record.deployments.iter().any(|d| {
            d.revision == record.binding.spec.binding_revision
                && d.target.same_identity(&prepared.target)
                && d.target != prepared.target
        }) {
            return Err(Failure::new(
                FailureKind::Rejected,
                "RECONCILE_TARGET_IDENTITY_CHANGED",
            ));
        }
        Ok((
            PreparedAttempt {
                revision: record.binding.spec.binding_revision,
                is_update: record.deployments.iter().any(|d| d.target.route == route),
                prepared,
            },
            client,
        ))
    }

    fn delete_targets(
        &self,
        record: &ReconcileRecord,
        slot: &mut ExecutionSlot,
        targets: &[TargetRef],
    ) -> Result<Option<DeploymentReport>, StoreError> {
        if !self.state.register(
            &ExpectedBinding::from_snapshot(record),
            None,
            targets,
            &mut slot.unconfirmed,
        )? {
            return Ok(None);
        }
        let mut groups: BTreeMap<&str, Vec<TargetRef>> = BTreeMap::new();
        for target in targets {
            groups
                .entry(&target.route)
                .or_default()
                .push(target.clone());
        }
        let mut aggregate = DeploymentReport {
            observations: vec![],
            error: None,
        };
        self.state.repository.check_writable()?;
        for (route, targets) in groups {
            slot.remote_started = true;
            let report = self.client_factories.get(route).map_or_else(
                || failed("RECONCILE_TARGET_UNAVAILABLE"),
                |factory| match factory.open() {
                    Ok(client) => client.delete(&targets),
                    Err(error) => DeploymentReport {
                        observations: vec![],
                        error: Some(error),
                    },
                },
            );
            let required: Vec<_> = targets
                .into_iter()
                .map(|target| Observation {
                    target,
                    presence: Presence::Absent,
                })
                .collect();
            let report = validate_report(report, &required);
            aggregate.observations.extend(report.observations);
            if let Some(error) = report.error
                && (aggregate.error.is_none() || error.kind == FailureKind::Rejected)
            {
                aggregate.error = Some(error);
            }
        }
        Ok(Some(aggregate))
    }

    fn outcome(
        &self,
        record: &ReconcileRecord,
        report: DeploymentReport,
        schedule: &crate::AttemptSchedule,
        final_route: Option<DeploymentStatus>,
    ) -> Result<AttemptOutcome, StoreError> {
        let status = record.binding.status.phase;
        let policy = self.retry;
        let (next_status, next_attempt_at) = match &report.error {
            None => (status.complete_reconcile(), None),
            Some(error)
                if error.kind == FailureKind::Retryable
                    && schedule.attempts_started < policy.max_attempts =>
            {
                (
                    status.retry_reconcile(),
                    Some(
                        self.clock
                            .now_ms()
                            .saturating_add(crate::retry::delay(policy, schedule.attempts_started)),
                    ),
                )
            }
            Some(_) => (status.fail_reconcile(), None),
        };
        let next_status = next_status.map_err(|_| StoreError::Invalid)?;
        Ok(AttemptOutcome {
            final_route,
            expected: ExpectedBinding::from_snapshot(record),
            observations: report.observations,
            next_status,
            next_attempt_at,
            error: report.error,
        })
    }

    fn commit(
        &self,
        outcome: &AttemptOutcome,
        completion: &mut Option<crate::model::PendingWrite>,
        schedule: &mut crate::AttemptSchedule,
    ) -> Result<Disposition, StoreError> {
        let Some(receipt) = self.state.finish(outcome, completion)? else {
            schedule.status_version = Some(outcome.expected.status_version);
            schedule.next_attempt_at = None;
            return Ok(Disposition::Superseded);
        };
        schedule.status_version = receipt.status_version;
        if let Some(at) = outcome.next_attempt_at {
            Ok(Disposition::RetryAt { at })
        } else if let Some(error) = &outcome.error {
            Ok(Disposition::Failed {
                error: error.clone(),
            })
        } else {
            Ok(Disposition::Completed)
        }
    }
}

/// Converts Adapter diagnostics into route-local reconciliation results.
///
/// # Errors
/// Preserves deterministic rejection and retryable Adapter fault codes.
pub fn route_translation(
    result: Result<TranslationOutcome, asc_policy_types::target::AdapterFault>,
) -> Result<(TargetBindingPlan, Vec<SkippedStatement>), Failure> {
    match result {
        Ok(TranslationOutcome::Translated(plan)) => Ok((plan, Vec::new())),
        Ok(TranslationOutcome::Partial(plan, skipped)) => Ok((plan, skipped)),
        Ok(TranslationOutcome::Rejected(reason)) => {
            Err(Failure::new(FailureKind::Rejected, &reason.code))
        }
        Err(fault) => Err(retryable(&fault.code)),
    }
}

fn deploy_status(report: &DeploymentReport, target: &TargetRef) -> DeployStatus {
    match &report.error {
        None => DeployStatus::Succeeded,
        Some(error) => {
            if error.kind == FailureKind::Retryable
                && !report
                    .observations
                    .iter()
                    .any(|o| o.target == *target && o.presence != Presence::Unknown)
            {
                DeployStatus::Unknown {
                    error: Some(error.clone()),
                }
            } else {
                DeployStatus::Failed {
                    error: error.clone(),
                }
            }
        }
    }
}

fn merge_error(report: &mut DeploymentReport, error: &Failure) {
    if report.error.is_none()
        || (error.kind == FailureKind::Rejected
            && report
                .error
                .as_ref()
                .is_some_and(|old| old.kind == FailureKind::Retryable))
    {
        report.error = Some(error.clone());
    }
}

fn previous_targets(record: &ReconcileRecord, target: &TargetRef) -> Vec<TargetRef> {
    record
        .deployments
        .iter()
        .filter(|d| d.target.route == target.route && !d.target.same_identity(target))
        .map(|d| d.target.clone())
        .collect()
}

fn retryable(code: &str) -> Failure {
    Failure::new(FailureKind::Retryable, code)
}

fn failed(code: &str) -> DeploymentReport {
    DeploymentReport {
        observations: vec![],
        error: Some(retryable(code)),
    }
}

fn validate_report(mut report: DeploymentReport, required: &[Observation]) -> DeploymentReport {
    for (index, observed) in report.observations.iter().enumerate() {
        if !required.iter().any(|r| r.target == observed.target)
            || report.observations[..index]
                .iter()
                .any(|o| o.target.same_identity(&observed.target))
        {
            // An invalid report provides no trustworthy clearance evidence.
            return failed("RECONCILE_INVALID_REPORT");
        }
    }
    report.error = report.error.map(|e| Failure::new(e.kind, &e.code));
    if report.error.is_none() && required.iter().any(|r| !report.observations.contains(r)) {
        report.error = Some(retryable("RECONCILE_UNCONFIRMED"));
    }
    report
}

#[cfg(test)]
#[path = "reconciler_tests.rs"]
mod tests;
