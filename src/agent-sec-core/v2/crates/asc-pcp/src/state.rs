//! Reconciliation decisions over generic aggregate reads and CAS writes.
use crate::model::PendingWrite;
use crate::{
    AttemptOutcome, BindingStateRepository, BindingStateWrite, Deployment, ExpectedBinding,
    PreparedAttempt, Presence, ReconcileRecord, RetryPolicy, StoreError, TargetRef, WriteResult,
};
use asc_foundation_types::ResourceId;
use asc_policy_repository::WriteReceipt;
use asc_policy_types::binding::BindingStatus;
use std::sync::Arc;

pub(crate) struct ReconcileState {
    pub repository: Arc<dyn BindingStateRepository>,
}
impl ReconcileState {
    pub fn resolve(&self, pending: &mut Option<PendingWrite>) -> Result<WriteResult, StoreError> {
        let write = pending.as_ref().ok_or(StoreError::Invalid)?;
        let result = self
            .repository
            .compare_exchange_binding_state(&write.expected, &write.write)?;
        *pending = None;
        Ok(result)
    }
    fn save(
        &self,
        expected: &ReconcileRecord,
        write: BindingStateWrite,
        pending: &mut Option<PendingWrite>,
    ) -> Result<WriteResult, StoreError> {
        *pending = Some(PendingWrite {
            expected: expected.clone(),
            write,
        });
        self.resolve(pending)
    }

    pub fn read(&self, id: &ResourceId) -> Result<Option<ReconcileRecord>, StoreError> {
        self.repository.get_binding_state(id)
    }
    pub fn recover(
        &self,
        record: &ReconcileRecord,
        now: u64,
        policy: RetryPolicy,
        schedule: &mut crate::AttemptSchedule,
        pending: &mut Option<PendingWrite>,
    ) -> Result<bool, StoreError> {
        let mut next = record.clone();
        let exhausted = schedule.attempts_started >= policy.max_attempts;
        next.binding.status.phase = if exhausted {
            record.binding.status.phase.fail_reconcile()
        } else {
            record.binding.status.phase.retry_reconcile()
        }
        .map_err(|_| StoreError::Invalid)?;
        next.binding.status.error = Some(crate::Failure::new(
            crate::FailureKind::Retryable,
            "RECONCILE_INTERRUPTED",
        ));
        let next_attempt_at = if exhausted {
            None
        } else {
            Some(now.saturating_add(crate::retry::delay(policy, schedule.attempts_started)))
        };
        let receipt = self.save(record, BindingStateWrite::new(next), pending)?;
        let matched = receipt != WriteResult::Conflict;
        if let WriteResult::Applied(receipt) | WriteResult::AlreadyApplied(receipt) = receipt {
            schedule.status_version = receipt.status_version;
        }
        if matched {
            schedule.next_attempt_at = next_attempt_at;
        }
        Ok(matched)
    }
    pub fn claim(
        &self,
        record: &ReconcileRecord,
        now: u64,
        policy: RetryPolicy,
        schedule: &mut crate::AttemptSchedule,
        pending: &mut Option<PendingWrite>,
    ) -> Result<Option<ReconcileRecord>, StoreError> {
        let before = schedule.clone();
        let Some(mut next) = claim(record.clone(), now, policy, schedule)? else {
            return Ok(None);
        };
        next.status_version = record
            .status_version
            .checked_add(1)
            .ok_or(StoreError::Invalid)?;
        let write = BindingStateWrite::new(next.clone());
        match self.save(record, write, pending)? {
            WriteResult::Applied(receipt) | WriteResult::AlreadyApplied(receipt) => {
                next.status_version = receipt.status_version.ok_or(StoreError::Invalid)?;
                schedule.status_version = receipt.status_version;
                Ok(Some(next))
            }
            WriteResult::Conflict => {
                *schedule = before;
                Ok(None)
            }
        }
    }
    pub fn register(
        &self,
        expected: &ExpectedBinding,
        prepared: Option<&PreparedAttempt>,
        targets: &[TargetRef],
        pending: &mut Option<PendingWrite>,
    ) -> Result<bool, StoreError> {
        for _ in 0..16 {
            let Some(record) = self.read(&expected.id)? else {
                return Ok(false);
            };
            let Some(next) = register(record.clone(), expected, prepared, targets)? else {
                return Ok(false);
            };
            let mut status = next.binding.status;
            if let Some(saved) = prepared
                && let Some(route) = status
                    .deployments
                    .iter_mut()
                    .find(|r| r.route == saved.prepared.target.route)
            {
                route.deploy =
                    Some(asc_policy_types::binding::DeployStatus::Unknown { error: None });
            }
            let write = BindingStateWrite::patch(asc_policy_repository::ReconciliationPatch {
                deployments: Some(next.deployments),
                status: Some(status),
            });
            if self.save(&record, write, pending)? != WriteResult::Conflict {
                return Ok(true);
            }
        }
        Err(StoreError::Contended)
    }

    pub fn save_progress(
        &self,
        expected: &ExpectedBinding,
        result: Option<&asc_policy_types::binding::DeploymentStatus>,
        observations: &[crate::Observation],
        pending: &mut Option<PendingWrite>,
    ) -> Result<bool, StoreError> {
        let Some(record) = self.read(&expected.id)? else {
            return Ok(false);
        };
        if !expected.matches(&record) {
            return Ok(false);
        }
        let status = result.map(|result| {
            let mut status = record.binding.status.clone();
            if let Some(old) = status
                .deployments
                .iter_mut()
                .find(|entry| entry.route == result.route)
            {
                old.clone_from(result);
            } else {
                status.deployments.push(result.clone());
            }
            status
        });
        let deployments = if observations.is_empty() {
            None
        } else {
            let mut targets = record.deployments.clone();
            apply_observations(&mut targets, expected, observations)?;
            Some(targets)
        };
        let write = BindingStateWrite::patch(asc_policy_repository::ReconciliationPatch {
            status,
            deployments,
        });
        Ok(self.save(&record, write, pending)? != WriteResult::Conflict)
    }

    pub fn finish(
        &self,
        outcome: &AttemptOutcome,
        completion: &mut Option<PendingWrite>,
    ) -> Result<Option<WriteReceipt>, StoreError> {
        // Retain the exact write through storage failure. A newer lifecycle
        // cancels the entire old result, including its target observations.
        for _ in 0..16 {
            if completion.is_none() {
                let Some(record) = self.read(&outcome.expected.id)? else {
                    return Ok(None);
                };
                let (next, matched) = finish(record.clone(), outcome)?;
                if !matched {
                    return Ok(None);
                }
                *completion = Some(PendingWrite {
                    expected: record,
                    write: if outcome.next_status == BindingStatus::Deleted {
                        BindingStateWrite::delete()
                    } else {
                        BindingStateWrite::patch(asc_policy_repository::ReconciliationPatch {
                            status: Some(next.binding.status),
                            deployments: Some(next.deployments),
                        })
                    },
                });
            }
            let pending = completion.as_ref().ok_or(StoreError::Invalid)?;
            match self
                .repository
                .compare_exchange_binding_state(&pending.expected, &pending.write)?
            {
                WriteResult::Applied(receipt) | WriteResult::AlreadyApplied(receipt) => {
                    *completion = None;
                    return Ok(receipt.status_applied.then_some(receipt));
                }
                WriteResult::Conflict => *completion = None,
            }
        }
        Err(StoreError::Contended)
    }
}

fn claim(
    mut record: ReconcileRecord,
    now: u64,
    policy: RetryPolicy,
    schedule: &mut crate::AttemptSchedule,
) -> Result<Option<ReconcileRecord>, StoreError> {
    crate::retry::validate(policy)?;
    if schedule.next_attempt_at.is_some_and(|at| at > now) {
        return Ok(None);
    }
    let Ok(running) = record.binding.status.phase.start_reconcile() else {
        return Ok(None);
    };
    crate::retry::validate(policy)?;
    if schedule.attempts_started >= policy.max_attempts {
        return Ok(None);
    }
    if running == BindingStatus::Applying {
        record.binding.status.deployments.clear();
    }
    record.binding.status.phase = running;
    record.binding.status.error = None;
    schedule.attempts_started += 1;
    schedule.next_attempt_at = None;
    Ok(Some(record))
}
fn register(
    mut record: ReconcileRecord,
    expected: &ExpectedBinding,
    prepared: Option<&PreparedAttempt>,
    targets: &[TargetRef],
) -> Result<Option<ReconcileRecord>, StoreError> {
    if !expected.matches(&record) {
        return Ok(None);
    }
    if !expected.status.is_reconciling()
        && (prepared.is_some() || targets.is_empty() || !record.withdrawal_targets().eq(targets))
    {
        return Err(StoreError::Invalid);
    }
    if let Some(saved) = prepared
        && (expected.status != BindingStatus::Applying || saved.revision != expected.revision)
    {
        return Err(StoreError::Invalid);
    }
    for (index, target) in targets.iter().enumerate() {
        if targets[..index].iter().any(|t| t.same_identity(target)) {
            return Err(StoreError::Invalid);
        }
        let new_target = prepared.is_some_and(|p| p.prepared.target == *target);
        if let Some(deployment) = record
            .deployments
            .iter_mut()
            .find(|d| d.target.same_identity(target))
        {
            if deployment.target != *target
                && (!new_target || deployment.revision == expected.revision)
            {
                return Err(StoreError::Invalid);
            }
            deployment.presence = Presence::Unknown;
            if new_target {
                deployment.target = target.clone();
                deployment.revision = expected.revision;
            }
        } else if new_target {
            record.deployments.push(Deployment {
                target: target.clone(),
                revision: expected.revision,
                presence: Presence::Unknown,
                last_confirmed: None,
            });
        } else {
            return Err(StoreError::Invalid);
        }
    }
    if prepared.is_some_and(|p| !targets.contains(&p.prepared.target)) {
        return Err(StoreError::Invalid);
    }
    record
        .deployments
        .sort_by(|a, b| (&a.target.route, &a.target.id).cmp(&(&b.target.route, &b.target.id)));
    Ok(Some(record))
}
fn apply_observations(
    deployments: &mut Vec<Deployment>,
    expected: &ExpectedBinding,
    observations: &[crate::Observation],
) -> Result<(), StoreError> {
    // Validate every observation before changing any part of the aggregate.
    for (index, observation) in observations.iter().enumerate() {
        if observations[..index]
            .iter()
            .any(|o| o.target.same_identity(&observation.target))
            || !deployments.iter().any(|d| {
                d.target == observation.target && d.revision.get() <= expected.revision.get()
            })
        {
            return Err(StoreError::Invalid);
        }
    }
    for observation in observations {
        if observation.presence == Presence::Absent {
            deployments.retain(|d| !d.target.same_identity(&observation.target));
        } else if let Some(deployment) = deployments
            .iter_mut()
            .find(|d| d.target.same_identity(&observation.target))
        {
            deployment.presence = observation.presence;
            if observation.presence == Presence::Present {
                deployment.last_confirmed = Some(Presence::Present);
            }
        }
    }
    Ok(())
}

fn finish(
    mut record: ReconcileRecord,
    outcome: &AttemptOutcome,
) -> Result<(ReconcileRecord, bool), StoreError> {
    if !outcome.expected.matches(&record) {
        return Ok((record, false));
    }
    if !outcome.expected.status.is_reconciling() {
        return Err(StoreError::Invalid);
    }
    outcome
        .expected
        .status
        .validate_successor(outcome.next_status)
        .map_err(|_| StoreError::Invalid)?;
    let pending = matches!(
        outcome.next_status,
        BindingStatus::PendingApply | BindingStatus::PendingDelete
    );
    let success = matches!(
        outcome.next_status,
        BindingStatus::Ready | BindingStatus::Deleted
    );
    if outcome.next_status == outcome.expected.status
        || pending != outcome.next_attempt_at.is_some()
        || success != outcome.error.is_none()
    {
        return Err(StoreError::Invalid);
    }
    apply_observations(
        &mut record.deployments,
        &outcome.expected,
        &outcome.observations,
    )?;
    if outcome.next_status == BindingStatus::Deleted {
        if !record.deployments.is_empty() {
            return Err(StoreError::Invalid);
        }
        // The caller atomically removes the aggregate. There is no Deleted
        // snapshot to persist, but all evidence must still be validated.
        return Ok((record, true));
    }
    if outcome.next_status == BindingStatus::Ready
        && (record.deployments.is_empty()
            || record.deployments.iter().any(|deployment| {
                deployment.revision != outcome.expected.revision
                    || deployment.presence != Presence::Present
            }))
    {
        return Err(StoreError::Invalid);
    }
    if let Some(result) = &outcome.final_route {
        let entry = record
            .binding
            .status
            .deployments
            .iter_mut()
            .find(|entry| entry.route == result.route)
            .ok_or(StoreError::Invalid)?;
        entry.clone_from(result);
    }
    record.binding.status.phase = outcome.next_status;
    record.binding.status.error.clone_from(&outcome.error);
    Ok((record, true))
}

#[cfg(test)]
#[path = "state_tests.rs"]
mod tests;
