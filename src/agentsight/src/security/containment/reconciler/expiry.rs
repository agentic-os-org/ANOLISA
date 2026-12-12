//! Reverse transition recovery for expiring containment actions.

use agentsight_enforcement_protocol::BindingState;

use super::super::pending::retry_delay_ns;
use super::super::rollback::RollbackFailure;
use super::super::{
    ContainmentAction, ContainmentEnforcerError, ContainmentError, ContainmentFailureStage,
    ContainmentLifecycle, sanitize_failure,
};
use super::Reconciler;
use crate::enforcement::{TransitionDirection, TransitionKey};
use crate::security::StampedBinding;

const RESTORE_MAX_RETRIES: u32 = 5;

impl Reconciler<'_> {
    pub(super) fn expire_pending_binding(
        &self,
        action: ContainmentAction,
        claimed_at_ns: u64,
        current_time_ns: u64,
    ) -> Result<(), ContainmentError> {
        let Some(cleanup) = self.store.begin_containment_cleanup(
            &action,
            ContainmentLifecycle::Pending,
            claimed_at_ns,
            current_time_ns,
            "expired containment requires audit restoration".into(),
        )?
        else {
            return Err(ContainmentError::ClaimLost(action.action_id));
        };
        self.reconcile_detach(cleanup, current_time_ns)
    }

    pub(super) fn reconcile_detach(
        &self,
        mut action: ContainmentAction,
        current_time_ns: u64,
    ) -> Result<(), ContainmentError> {
        let claimed_at_ns = action.updated_at_ns;
        let restored = match self.reverse_transition(action.action_id) {
            Ok(restored) => restored,
            Err(error) => {
                let reason = sanitize_failure(&error.to_string());
                self.record_detach_failure(
                    &mut action,
                    ContainmentLifecycle::Expiring,
                    claimed_at_ns,
                    current_time_ns,
                    reason.clone(),
                )?;
                return Err(ContainmentError::Enforcer(reason));
            }
        };
        let (binding, readiness_stamp) = restored.into_parts();
        let valid_source = action.source_binding_id.is_some_and(|source_binding_id| {
            binding.request.binding_id == source_binding_id
                && binding.state == BindingState::Enforced
        });
        if !valid_source {
            let reason =
                String::from("reverse transition returned an invalid audit acknowledgement");
            self.record_detach_failure(
                &mut action,
                ContainmentLifecycle::Expiring,
                claimed_at_ns,
                current_time_ns,
                reason.clone(),
            )?;
            return Err(ContainmentError::Enforcer(reason));
        }
        let lease = match self.enforcer.lease_ready(readiness_stamp) {
            Ok(lease) => lease,
            Err(error) => {
                let reason = sanitize_failure(&error.to_string());
                self.record_detach_failure(
                    &mut action,
                    ContainmentLifecycle::Expiring,
                    claimed_at_ns,
                    current_time_ns,
                    reason.clone(),
                )?;
                return Err(ContainmentError::Enforcer(reason));
            }
        };
        if let Some(failure) = RollbackFailure::from_action(&action) {
            action.lifecycle_state = ContainmentLifecycle::Failed;
            action.failure_stage = Some(failure.rollback_stage);
            action.failure_reason = Some(failure.restored_reason());
        } else {
            action.lifecycle_state = ContainmentLifecycle::Expired;
            action.failure_stage = None;
            action.failure_reason = None;
        }
        action.next_retry_at_ns = None;
        let result = self.finish_claimed(&action, ContainmentLifecycle::Expiring, claimed_at_ns);
        drop(lease);
        result
    }

    fn record_pending_rollback_cleanup_failure(
        &self,
        cleanup: &mut ContainmentAction,
        cleanup_claim_ns: u64,
        current_time_ns: u64,
        failure: &RollbackFailure,
        cleanup_err: String,
    ) -> ContainmentError {
        let cleanup_err = sanitize_failure(&cleanup_err);
        if let Err(error) = self.record_detach_failure(
            cleanup,
            ContainmentLifecycle::Expiring,
            cleanup_claim_ns,
            current_time_ns,
            cleanup_err.clone(),
        ) {
            return error;
        }
        ContainmentError::CleanupRequired {
            action_id: cleanup.action_id,
            binding_id: cleanup.binding_id,
            reason: failure.combined_reason(&cleanup_err),
        }
    }

    pub(super) fn restore_failed_pending(
        &self,
        action: ContainmentAction,
        claimed_at_ns: u64,
        current_time_ns: u64,
        reason: String,
    ) -> Result<(), ContainmentError> {
        let failure = RollbackFailure::new(
            action.action_id,
            ContainmentFailureStage::Reconcile,
            &reason,
        );
        let original_reason = failure.reason.clone();
        let Some(mut cleanup) = self.store.begin_containment_cleanup(
            &action,
            ContainmentLifecycle::Pending,
            claimed_at_ns,
            current_time_ns,
            failure.detail(None),
        )?
        else {
            return Err(ContainmentError::ClaimLost(action.action_id));
        };
        let cleanup_claim_ns = cleanup.updated_at_ns;
        let restored = match self.reverse_transition(action.action_id) {
            Ok(restored) => restored,
            Err(error) => {
                return Err(self.record_pending_rollback_cleanup_failure(
                    &mut cleanup,
                    cleanup_claim_ns,
                    current_time_ns,
                    &failure,
                    format!("audit restoration failed: {error}"),
                ));
            }
        };
        let (binding, readiness_stamp) = restored.into_parts();
        let valid_source = action.source_binding_id.is_some_and(|source_binding_id| {
            binding.request.binding_id == source_binding_id
                && binding.state == BindingState::Enforced
        });
        if !valid_source {
            return Err(self.record_pending_rollback_cleanup_failure(
                &mut cleanup,
                cleanup_claim_ns,
                current_time_ns,
                &failure,
                "reverse transition returned an invalid audit acknowledgement".into(),
            ));
        }
        let lease = match self.enforcer.lease_ready(readiness_stamp) {
            Ok(lease) => lease,
            Err(error) => {
                return Err(self.record_pending_rollback_cleanup_failure(
                    &mut cleanup,
                    cleanup_claim_ns,
                    current_time_ns,
                    &failure,
                    format!("audit readiness changed: {error}"),
                ));
            }
        };
        cleanup.lifecycle_state = ContainmentLifecycle::Failed;
        cleanup.failure_stage = Some(ContainmentFailureStage::Reconcile);
        cleanup.failure_reason = Some(failure.restored_reason());
        cleanup.next_retry_at_ns = None;
        let result =
            self.finish_claimed(&cleanup, ContainmentLifecycle::Expiring, cleanup_claim_ns);
        drop(lease);
        result?;
        Err(ContainmentError::RecoveryFailed {
            action_id: cleanup.action_id,
            reason: original_reason,
        })
    }

    fn reverse_transition(
        &self,
        action_id: uuid::Uuid,
    ) -> Result<StampedBinding, ContainmentEnforcerError> {
        let reverse_key = TransitionKey {
            action_id,
            direction: TransitionDirection::Reverse,
        };
        match self.enforcer.resume_transition(&reverse_key) {
            Ok(restored) => Ok(restored),
            Err(ContainmentEnforcerError::MissingTransition(_)) => {
                self.enforcer.begin_reverse_transition(action_id)
            }
            Err(error) => Err(error),
        }
    }

    pub(super) fn record_detach_failure(
        &self,
        action: &mut ContainmentAction,
        claimed_lifecycle: ContainmentLifecycle,
        claimed_at_ns: u64,
        current_time_ns: u64,
        reason: String,
    ) -> Result<(), ContainmentError> {
        action.attempt_count = action.attempt_count.saturating_add(1);
        action.failure_stage = Some(ContainmentFailureStage::Reconcile);
        action.failure_reason = Some(match RollbackFailure::from_action(action) {
            Some(failure) if action.attempt_count < RESTORE_MAX_RETRIES => {
                failure.detail(Some(&reason))
            }
            // Exhaustion reports both the original failure and the final restoration error.
            Some(failure) => failure.exhausted_reason(&reason),
            // Qualify raw enforcer text so even a JSON error cannot impersonate a rollback.
            None => {
                let mut plain = sanitize_failure(&format!("audit restoration failed: {reason}"));
                let suffix = super::super::rollback::restored_suffix(action.action_id);
                if plain.ends_with(&suffix) {
                    plain.pop();
                    plain.push('.');
                }
                plain
            }
        });
        if action.attempt_count >= RESTORE_MAX_RETRIES {
            action.lifecycle_state = ContainmentLifecycle::Failed;
            action.next_retry_at_ns = None;
        } else {
            action.lifecycle_state = ContainmentLifecycle::Expiring;
            action.next_retry_at_ns =
                Some(current_time_ns.saturating_add(retry_delay_ns(action.attempt_count)));
        }
        self.finish_claimed(action, claimed_lifecycle, claimed_at_ns)
    }
}

#[cfg(test)]
mod tests {
    use super::super::super::rollback::is_audit_restored;
    use super::*;
    use crate::enforcement::{ApplyPolicy, Binding};
    use crate::security::{
        ContainmentCoordinator, ContainmentEnforcer, ContainmentReadinessLease,
        ContainmentReadinessStamp, RiskCase, RiskCaseStatus, RiskSeverity, SecurityStore,
        StampedBindings, stable_readiness_lease,
    };
    use agentsight_enforcement_protocol::{CredentialPolicySnapshot, ReplacePolicy};
    use std::{
        sync::{
            Arc,
            atomic::{AtomicBool, Ordering},
        },
        time::Duration,
    };
    use uuid::Uuid;

    struct ReverseEnforcer {
        source: Binding,
        fail_reverse: AtomicBool,
        fail_lease: AtomicBool,
    }

    impl ContainmentEnforcer for ReverseEnforcer {
        fn foreground_claim_lease(&self) -> Duration {
            unreachable!()
        }
        fn begin_transition(
            &self,
            _: TransitionKey,
            _: ReplacePolicy,
        ) -> Result<StampedBinding, ContainmentEnforcerError> {
            unreachable!()
        }
        fn resume_transition(
            &self,
            _: &TransitionKey,
        ) -> Result<StampedBinding, ContainmentEnforcerError> {
            if self.fail_reverse.swap(false, Ordering::Relaxed) {
                Err(ContainmentEnforcerError::Unavailable(
                    "reverse unavailable".into(),
                ))
            } else {
                Ok(StampedBinding::stable(self.source.clone()))
            }
        }
        fn begin_reverse_transition(
            &self,
            _: Uuid,
        ) -> Result<StampedBinding, ContainmentEnforcerError> {
            unreachable!()
        }
        fn detach(&self, _: Uuid) -> Result<(), String> {
            unreachable!()
        }
        fn bindings(&self) -> Result<StampedBindings, ContainmentEnforcerError> {
            unreachable!()
        }
        fn credential_policy_snapshot(
            &self,
            _: Uuid,
        ) -> Result<Option<CredentialPolicySnapshot>, ContainmentEnforcerError> {
            unreachable!()
        }
        fn lease_ready(
            &self,
            _: ContainmentReadinessStamp,
        ) -> Result<Box<dyn ContainmentReadinessLease + '_>, ContainmentEnforcerError> {
            if self.fail_lease.swap(false, Ordering::Relaxed) {
                Err(ContainmentEnforcerError::Unavailable(
                    "lease unavailable".into(),
                ))
            } else {
                Ok(stable_readiness_lease())
            }
        }
    }

    fn fixture() -> (Arc<SecurityStore>, Arc<ReverseEnforcer>, ContainmentAction) {
        let store = Arc::new(SecurityStore::open_in_memory().unwrap());
        let case = RiskCase {
            case_id: Uuid::new_v4(),
            correlation_key: "case".into(),
            policy_id: "policy".into(),
            policy_revision: 1,
            agent_id: "agent".into(),
            session_id: None,
            severity: RiskSeverity::High,
            risk_score: 80,
            status: RiskCaseStatus::Open,
            blocked: false,
            opened_at_ns: 1,
            updated_at_ns: 1,
            summary: "test".into(),
        };
        store.upsert_case(&case, &[]).unwrap();
        let source = Binding {
            request: ApplyPolicy {
                binding_id: Uuid::new_v4(),
                agent_id: case.agent_id.clone(),
                session_id: None,
                root_pid: 1,
                process_start_time: 1,
                policy_id: case.policy_id,
                policy_revision: "1".into(),
                policy_dsl: String::new(),
                policy_mode: None,
                file_protection_policy: None,
            },
            state: BindingState::Enforced,
            message: None,
            domain_id: None,
        };
        let action = ContainmentAction {
            action_id: Uuid::new_v4(),
            case_id: case.case_id,
            binding_id: Uuid::new_v4(),
            source_binding_id: Some(source.request.binding_id),
            agent_id: case.agent_id,
            root_pid: 1,
            process_start_time: 1,
            source_path: "/test".into(),
            duration_secs: Some(60),
            expires_at_ns: Some(10),
            lifecycle_state: ContainmentLifecycle::Pending,
            blocked_at_ns: None,
            requested_by: "operator".into(),
            failure_stage: None,
            failure_reason: None,
            attempt_count: 0,
            next_retry_at_ns: Some(1),
            created_at_ns: 1,
            updated_at_ns: 1,
        };
        store.insert_containment_action(&action).unwrap();
        (
            store,
            Arc::new(ReverseEnforcer {
                source,
                fail_reverse: AtomicBool::new(true),
                fail_lease: AtomicBool::new(true),
            }),
            action,
        )
    }

    #[test]
    fn failed_activation_survives_reverse_and_readiness_retries() {
        for stage in [
            ContainmentFailureStage::Attach,
            ContainmentFailureStage::Reconcile,
        ] {
            let (store, enforcer, mut action) = fixture();
            let coordinator = ContainmentCoordinator::new(store.clone(), enforcer.clone());
            let original = "invalid \"binding\" acknowledgement";
            let result = match stage {
                ContainmentFailureStage::Attach => coordinator.detach_and_fail(
                    &mut action,
                    stage,
                    "invalid \"binding\"\n acknowledgement",
                ),
                _ => Reconciler {
                    store: &store,
                    enforcer: enforcer.as_ref(),
                }
                .restore_failed_pending(
                    action.clone(),
                    action.updated_at_ns,
                    2,
                    original.into(),
                ),
            };
            assert!(matches!(
                result,
                Err(ContainmentError::CleanupRequired { .. })
            ));
            let stored = || store.containment_action(action.action_id).unwrap().unwrap();
            let restarted = ContainmentCoordinator::new(store.clone(), enforcer);
            assert!(matches!(
                restarted.reconcile_once(stored().next_retry_at_ns.unwrap()),
                Err(ContainmentError::Enforcer(_))
            ));
            let retry = stored();
            assert_eq!(retry.lifecycle_state, ContainmentLifecycle::Expiring);
            assert_eq!(retry.attempt_count, 2);
            restarted
                .reconcile_once(retry.next_retry_at_ns.unwrap())
                .unwrap();
            let finished = stored();
            assert_eq!(finished.lifecycle_state, ContainmentLifecycle::Failed);
            assert_eq!(finished.failure_stage, Some(stage));
            assert!(
                finished
                    .failure_reason
                    .as_deref()
                    .is_some_and(|r| r.starts_with(original))
            );
            assert!(is_audit_restored(&finished));
            assert_eq!(finished.next_retry_at_ns, None);
            assert!(restarted.remove_binding(action.binding_id).unwrap());
        }
    }

    #[test]
    fn explicit_remove_binding_preserves_rollback_failure_and_allows_idempotent_replay() {
        let (store, enforcer, mut action) = fixture();
        let coordinator = ContainmentCoordinator::new(store.clone(), enforcer.clone());
        let err = coordinator
            .detach_and_fail(
                &mut action,
                ContainmentFailureStage::Attach,
                "case eligibility changed",
            )
            .unwrap_err();
        assert!(matches!(
            err,
            ContainmentError::CleanupRequired { ref reason, .. }
                if reason.contains("case eligibility changed")
                    && reason.contains("reverse unavailable")
        ));

        // Explicit removal while readiness still fails preserves Expiring, attempt_count, and JSON.
        assert!(coordinator.remove_binding(action.binding_id).is_err());
        let still_expiring = store.containment_action(action.action_id).unwrap().unwrap();
        assert_eq!(
            still_expiring.lifecycle_state,
            ContainmentLifecycle::Expiring
        );
        assert_eq!(still_expiring.attempt_count, 2);
        assert!(RollbackFailure::from_action(&still_expiring).is_some());

        // Subsequent explicit removal succeeds and marks the original failure restored.
        assert!(coordinator.remove_binding(action.binding_id).unwrap());
        let finished = store.containment_action(action.action_id).unwrap().unwrap();
        assert_eq!(finished.lifecycle_state, ContainmentLifecycle::Failed);
        assert_eq!(
            finished.failure_stage,
            Some(ContainmentFailureStage::Attach)
        );
        assert!(is_audit_restored(&finished));
        assert!(
            finished
                .failure_reason
                .as_deref()
                .is_some_and(|r| r.starts_with("case eligibility changed"))
        );

        // Replaying DELETE / remove_binding stays idempotent instead of returning 503.
        assert!(coordinator.remove_binding(action.binding_id).unwrap());
    }

    #[test]
    fn exhausted_rollback_retains_both_causes_and_blocks_remove_binding() {
        struct AlwaysFailReverse(Binding);
        impl ContainmentEnforcer for AlwaysFailReverse {
            fn foreground_claim_lease(&self) -> Duration {
                unreachable!()
            }
            fn begin_transition(
                &self,
                _: TransitionKey,
                _: ReplacePolicy,
            ) -> Result<StampedBinding, ContainmentEnforcerError> {
                unreachable!()
            }
            fn resume_transition(
                &self,
                _: &TransitionKey,
            ) -> Result<StampedBinding, ContainmentEnforcerError> {
                Err(ContainmentEnforcerError::Unavailable(
                    "enforcer permanently down".into(),
                ))
            }
            fn begin_reverse_transition(
                &self,
                _: Uuid,
            ) -> Result<StampedBinding, ContainmentEnforcerError> {
                unreachable!()
            }
            fn detach(&self, _: Uuid) -> Result<(), String> {
                unreachable!()
            }
            fn bindings(&self) -> Result<StampedBindings, ContainmentEnforcerError> {
                unreachable!()
            }
            fn credential_policy_snapshot(
                &self,
                _: Uuid,
            ) -> Result<Option<CredentialPolicySnapshot>, ContainmentEnforcerError> {
                unreachable!()
            }
            fn lease_ready(
                &self,
                _: ContainmentReadinessStamp,
            ) -> Result<Box<dyn ContainmentReadinessLease + '_>, ContainmentEnforcerError>
            {
                let _ = &self.0;
                unreachable!()
            }
        }

        let (store, enforcer, mut action) = fixture();
        let always_fail = Arc::new(AlwaysFailReverse(enforcer.source.clone()));
        let coordinator = ContainmentCoordinator::new(store.clone(), always_fail);
        let long_primary = "x".repeat(520);
        let err = coordinator
            .detach_and_fail(&mut action, ContainmentFailureStage::Attach, &long_primary)
            .unwrap_err();
        assert!(matches!(
            err,
            ContainmentError::CleanupRequired { ref reason, .. }
                if reason.chars().count() <= 512
                    && reason.contains("xxxx")
                    && reason.contains("enforcer permanently down")
        ));

        for _ in 1..RESTORE_MAX_RETRIES {
            let due = store
                .containment_action(action.action_id)
                .unwrap()
                .unwrap()
                .next_retry_at_ns
                .unwrap();
            assert!(coordinator.reconcile_once(due).is_err());
        }

        let failed = store.containment_action(action.action_id).unwrap().unwrap();
        assert_eq!(failed.lifecycle_state, ContainmentLifecycle::Failed);
        assert_eq!(
            failed.failure_stage,
            Some(ContainmentFailureStage::Reconcile)
        );
        assert_eq!(failed.attempt_count, RESTORE_MAX_RETRIES);
        assert!(!is_audit_restored(&failed));
        let stored_reason = failed.failure_reason.as_deref().unwrap();
        assert!(stored_reason.chars().count() <= 512);
        assert!(stored_reason.contains("xxxx"));
        assert!(stored_reason.contains("enforcer permanently down"));

        let del_err = coordinator.remove_binding(action.binding_id).unwrap_err();
        assert!(matches!(
            del_err,
            ContainmentError::CleanupRequired { ref reason, .. }
                if reason.contains("xxxx") && reason.contains("enforcer permanently down")
        ));
    }

    #[test]
    fn restart_immediately_after_cleanup_claim_recovers_original_rollback_failure() {
        let (store, enforcer, action) = fixture();
        enforcer.fail_reverse.store(false, Ordering::Relaxed);
        enforcer.fail_lease.store(false, Ordering::Relaxed);

        let failure = RollbackFailure::new(
            action.action_id,
            ContainmentFailureStage::Attach,
            "crashed before retry write",
        );
        let cleanup = store
            .begin_containment_cleanup(
                &action,
                ContainmentLifecycle::Pending,
                action.updated_at_ns,
                5,
                failure.detail(None),
            )
            .unwrap()
            .unwrap();
        assert_eq!(cleanup.attempt_count, 0);

        let restarted = ContainmentCoordinator::new(store.clone(), enforcer);
        restarted
            .reconcile_once(cleanup.next_retry_at_ns.unwrap())
            .unwrap();

        let finished = store.containment_action(action.action_id).unwrap().unwrap();
        assert_eq!(finished.lifecycle_state, ContainmentLifecycle::Failed);
        assert_eq!(
            finished.failure_stage,
            Some(ContainmentFailureStage::Attach)
        );
        assert!(is_audit_restored(&finished));
        assert!(
            finished
                .failure_reason
                .as_deref()
                .is_some_and(|r| r.starts_with("crashed before retry write"))
        );
        assert!(restarted.remove_binding(action.binding_id).unwrap());
    }

    #[test]
    fn expired_pending_binding_survives_reverse_and_readiness_retries() {
        let (store, enforcer, action) = fixture();
        let reconciler = Reconciler {
            store: &store,
            enforcer: enforcer.as_ref(),
        };
        assert!(matches!(
            reconciler.expire_pending_binding(action.clone(), action.updated_at_ns, 10),
            Err(ContainmentError::Enforcer(_))
        ));
        let stored = || store.containment_action(action.action_id).unwrap().unwrap();
        assert!(matches!(
            reconciler.reconcile_once(stored().next_retry_at_ns.unwrap()),
            Err(ContainmentError::Enforcer(_))
        ));
        reconciler
            .reconcile_once(stored().next_retry_at_ns.unwrap())
            .unwrap();
        let finished = stored();
        assert_eq!(finished.lifecycle_state, ContainmentLifecycle::Expired);
        assert_eq!(
            (
                finished.failure_stage,
                finished.failure_reason,
                finished.next_retry_at_ns
            ),
            (None, None, None)
        );
    }
}
