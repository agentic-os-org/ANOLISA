//! Audit restoration when containment cannot become active.

use agentsight_enforcement_protocol::BindingState;

use super::{
    ContainmentAction, ContainmentCoordinator, ContainmentEnforcerError, ContainmentError,
    ContainmentFailureStage, ContainmentLifecycle, now_ns, sanitize_failure,
};
use crate::enforcement::{TransitionDirection, TransitionKey};

const CLEANUP_RETRY_DELAY_NS: u64 = 1_000_000_000;
const MAX_FAILURE_CHARS: usize = 512;
const MAX_SECONDARY_CHARS: usize = 250;

pub(super) fn restored_suffix(action_id: uuid::Uuid) -> String {
    format!("; audit policy restored ({action_id})")
}

/// Sanitize and combine two independent causes within the 512-char column budget.
pub(super) fn combine_reasons(primary: &str, secondary: &str, action_id: uuid::Uuid) -> String {
    let primary = sanitize_failure(primary);
    let secondary = sanitize_failure(secondary);
    let secondary_cap: String = secondary.chars().take(MAX_SECONDARY_CHARS).collect();
    let primary_budget =
        MAX_FAILURE_CHARS.saturating_sub(secondary_cap.chars().count().saturating_add(2));
    let primary_cap: String = primary.chars().take(primary_budget).collect();
    let mut combined = format!("{primary_cap}; {secondary_cap}");
    let suffix = restored_suffix(action_id);
    if combined.ends_with(&suffix) {
        combined.pop();
        combined.push('.');
    }
    combined
}

/// True when a failed containment action has acknowledged audit restoration.
pub(super) fn is_audit_restored(action: &ContainmentAction) -> bool {
    action.lifecycle_state == ContainmentLifecycle::Failed
        && action
            .failure_reason
            .as_deref()
            .is_some_and(|reason| reason.ends_with(&restored_suffix(action.action_id)))
}

/// Extract human-readable failure text even while retry state stores JSON.
pub(super) fn operator_failure_reason(action: &ContainmentAction) -> Option<String> {
    if let Some(failure) = RollbackFailure::from_action(action) {
        return Some(match failure.cleanup_error.as_deref() {
            Some(err) => failure.combined_reason(err),
            None => failure.reason,
        });
    }
    action.failure_reason.clone()
}

// The cleanup lease and subsequent retries share the same failure columns with
// ordinary expiry. Persist the terminal outcome in the very first cleanup CAS.
#[derive(serde::Deserialize, serde::Serialize)]
pub(super) struct RollbackFailure {
    pub(super) action_id: uuid::Uuid,
    pub(super) rollback_stage: ContainmentFailureStage,
    pub(super) reason: String,
    #[serde(default)]
    pub(super) cleanup_error: Option<String>,
}

impl RollbackFailure {
    pub(super) fn new(
        action_id: uuid::Uuid,
        rollback_stage: ContainmentFailureStage,
        message: &str,
    ) -> Self {
        Self {
            action_id,
            rollback_stage,
            reason: sanitize_failure(message),
            cleanup_error: None,
        }
    }

    pub(super) fn detail(&self, cleanup_error: Option<&str>) -> String {
        serde_json::json!({
            "rollback_stage": self.rollback_stage,
            "action_id": self.action_id,
            "reason": self.reason,
            "cleanup_error": cleanup_error.map(sanitize_failure),
        })
        .to_string()
    }

    pub(super) fn from_action(action: &ContainmentAction) -> Option<Self> {
        let mut failure: Self = serde_json::from_str(action.failure_reason.as_deref()?).ok()?;
        if failure.action_id != action.action_id {
            return None;
        }
        failure.reason = sanitize_failure(&failure.reason);
        Some(failure)
    }

    pub(super) fn restored_reason(&self) -> String {
        let suffix = restored_suffix(self.action_id);
        let budget = MAX_FAILURE_CHARS.saturating_sub(suffix.chars().count());
        let prefix: String = self.reason.chars().take(budget).collect();
        format!("{prefix}{suffix}")
    }

    pub(super) fn combined_reason(&self, cleanup_error: &str) -> String {
        combine_reasons(&self.reason, cleanup_error, self.action_id)
    }

    pub(super) fn exhausted_reason(&self, last_error: &str) -> String {
        let detail =
            if last_error.starts_with("audit ") || last_error.starts_with("reverse transition ") {
                last_error.to_string()
            } else {
                format!("audit restoration failed: {last_error}")
            };
        self.combined_reason(&detail)
    }
}

impl ContainmentCoordinator {
    pub(super) fn detach_and_fail(
        &self,
        action: &mut ContainmentAction,
        stage: ContainmentFailureStage,
        message: &str,
    ) -> Result<(), ContainmentError> {
        let failure = RollbackFailure::new(action.action_id, stage, message);
        let claimed_at_ns = action.updated_at_ns;
        let current_time_ns = now_ns();
        let Some(mut cleanup) = self.store.begin_containment_cleanup(
            action,
            ContainmentLifecycle::Pending,
            claimed_at_ns,
            current_time_ns,
            failure.detail(None),
        )?
        else {
            return Err(ContainmentError::ClaimLost(action.action_id));
        };
        let cleanup_claim_ns = cleanup.updated_at_ns;
        let reverse_key = TransitionKey {
            action_id: action.action_id,
            direction: TransitionDirection::Reverse,
        };
        let restored = match self.enforcer.resume_transition(&reverse_key) {
            Ok(restored) => Ok(restored),
            Err(ContainmentEnforcerError::MissingTransition(_)) => {
                self.enforcer.begin_reverse_transition(action.action_id)
            }
            Err(error) => Err(error),
        };
        let restored = match restored {
            Ok(restored) => restored,
            Err(error) => {
                return self.persist_rollback_retry(
                    action,
                    cleanup,
                    &failure,
                    current_time_ns,
                    &format!("audit restoration failed: {error}"),
                );
            }
        };
        let (binding, readiness_stamp) = restored.into_parts();
        let valid_source = action.source_binding_id.is_some_and(|source_binding_id| {
            binding.request.binding_id == source_binding_id
                && binding.state == BindingState::Enforced
        });
        if !valid_source {
            return self.persist_rollback_retry(
                action,
                cleanup,
                &failure,
                current_time_ns,
                "reverse transition returned an invalid audit acknowledgement",
            );
        }
        let lease = match self.enforcer.lease_ready(readiness_stamp) {
            Ok(lease) => lease,
            Err(error) => {
                return self.persist_rollback_retry(
                    action,
                    cleanup,
                    &failure,
                    current_time_ns,
                    &format!("audit readiness changed: {error}"),
                );
            }
        };
        cleanup.lifecycle_state = ContainmentLifecycle::Failed;
        cleanup.failure_stage = Some(stage);
        cleanup.failure_reason = Some(failure.restored_reason());
        cleanup.next_retry_at_ns = None;
        cleanup.updated_at_ns = now_ns().max(cleanup_claim_ns.saturating_add(1));
        let result =
            self.finish_direct_claim(&cleanup, ContainmentLifecycle::Expiring, cleanup_claim_ns);
        drop(lease);
        result?;
        *action = cleanup;
        Ok(())
    }

    fn persist_rollback_retry(
        &self,
        action: &mut ContainmentAction,
        mut cleanup: ContainmentAction,
        failure: &RollbackFailure,
        current_time_ns: u64,
        message: &str,
    ) -> Result<(), ContainmentError> {
        let cleanup_claim_ns = cleanup.updated_at_ns;
        let cleanup_error = sanitize_failure(message);
        cleanup.failure_stage = Some(ContainmentFailureStage::Reconcile);
        cleanup.failure_reason = Some(failure.detail(Some(&cleanup_error)));
        cleanup.attempt_count = cleanup.attempt_count.saturating_add(1);
        cleanup.next_retry_at_ns = Some(current_time_ns.saturating_add(CLEANUP_RETRY_DELAY_NS));
        cleanup.updated_at_ns = now_ns().max(cleanup_claim_ns.saturating_add(1));
        self.finish_direct_claim(&cleanup, ContainmentLifecycle::Expiring, cleanup_claim_ns)?;
        *action = cleanup;
        Err(ContainmentError::CleanupRequired {
            action_id: action.action_id,
            binding_id: action.binding_id,
            reason: failure.combined_reason(&cleanup_error),
        })
    }

    fn finish_direct_claim(
        &self,
        action: &ContainmentAction,
        claimed_lifecycle: ContainmentLifecycle,
        claimed_at_ns: u64,
    ) -> Result<(), ContainmentError> {
        if self
            .store
            .finish_containment_reconciliation(action, claimed_lifecycle, claimed_at_ns)?
        {
            return Ok(());
        }
        Err(ContainmentError::ClaimLost(action.action_id))
    }
}
