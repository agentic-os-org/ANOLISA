//! Client initialization is attempt-local and uses the normal retry bookkeeping.
#[path = "support/stage.rs"]
mod stage;
use std::collections::BTreeMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use asc_pcp::*;
use asc_policy_repository_sqlite::SqlitePolicyRepository;
use asc_policy_types::binding::{BindingStatus, BindingView, PreparedBinding};
use asc_policy_types::target::{TargetBindingPlan, TranslationOutcome};

#[derive(Default)]
struct TestClock(AtomicU64);
impl Clock for TestClock {
    fn now_ms(&self) -> u64 {
        self.0.load(Ordering::SeqCst)
    }
}

struct Session(u64);
impl TargetDeploymentClient for Session {
    fn prepare_apply(&self, _: &TargetBindingPlan) -> Result<PreparedApply, Failure> {
        Ok(PreparedApply {
            target: target("new"),
            format: "test.v1".into(),
            content: self.0.to_le_bytes().to_vec(),
        })
    }
    fn create(&self, prepared: &PreparedApply) -> DeploymentReport {
        // Opening another Client between preparation and I/O would break this.
        assert_eq!(prepared.content, self.0.to_le_bytes());
        DeploymentReport {
            observations: vec![Observation {
                target: prepared.target.clone(),
                presence: Presence::Present,
            }],
            error: None,
        }
    }
    fn update(&self, previous: &[TargetRef], prepared: &PreparedApply) -> DeploymentReport {
        assert_eq!(previous, &[target("old")]);
        let mut report = self.create(prepared);
        report
            .observations
            .extend(self.delete(previous).observations);
        report
    }
    fn delete(&self, targets: &[TargetRef]) -> DeploymentReport {
        assert_eq!(targets, &[target("old")]);
        DeploymentReport {
            observations: targets
                .iter()
                .map(|target| Observation {
                    target: target.clone(),
                    presence: Presence::Absent,
                })
                .collect(),
            error: None,
        }
    }
}

fn target(id: &str) -> TargetRef {
    TargetRef {
        route: "test".into(),
        id: id.into(),
        cleanup: vec![1],
    }
}

#[test]
#[allow(clippy::too_many_lines)]
fn initialization_failure_retries_apply_update_and_delete_without_losing_target_responsibility() {
    for (status, has_previous) in [
        (BindingStatus::PendingApply, false),
        (BindingStatus::PendingApply, true),
        (BindingStatus::PendingDelete, true),
    ] {
        let spec: PreparedBinding = serde_json::from_str(include_str!(
            "../../asc-policy-types/tests/fixtures/prepared-binding.json"
        ))
        .unwrap();
        let mut schedule = AttemptSchedule::default();
        let id = spec.binding_id.clone();
        let previous = Deployment {
            target: target("old"),
            revision: spec.binding_revision,
            presence: Presence::Present,
            last_confirmed: Some(Presence::Present),
        };
        let initial = ReconcileRecord {
            status_version: 1,
            binding: BindingView {
                spec: spec.clone(),
                status: status.into(),
            },
            deployments: if has_previous { vec![previous] } else { vec![] },
        };
        let repo =
            Arc::new(SqlitePolicyRepository::with_binding_states(vec![initial.clone()]).unwrap());
        let opens = Arc::new(AtomicU64::new(0));
        let factory: Arc<dyn TargetDeploymentClientFactory> = {
            let opens = opens.clone();
            Arc::new(move || {
                let attempt = opens.fetch_add(1, Ordering::SeqCst) + 1;
                if attempt == 1 {
                    Err(Failure::new(
                        FailureKind::Retryable,
                        "TEST_CREDENTIAL_UNAVAILABLE",
                    ))
                } else {
                    Ok(Arc::new(Session(attempt)) as Arc<dyn TargetDeploymentClient>)
                }
            })
        };
        let clock = Arc::new(TestClock::default());
        let retry = RetryPolicy {
            max_attempts: 3,
            base_delay_ms: 100,
            max_delay_ms: 200,
        };
        let core = BindingReconciler::new(
            repo.clone(),
            Arc::new(|_: &PreparedBinding| {
                Ok(TranslationOutcome::Translated(TargetBindingPlan {
                    format: "test.v1".into(),
                    content: vec![],
                }))
            }),
            BTreeMap::from([("test".into(), factory)]),
            "test".into(),
            clock.clone(),
            retry,
        )
        .unwrap();
        assert_eq!(
            opens.load(Ordering::SeqCst),
            0,
            "registration must not initialize a Client"
        );
        assert_eq!(
            core.reconcile(&id, &mut schedule).unwrap(),
            Disposition::RetryAt { at: 100 }
        );
        let mut expected = initial;
        expected.status_version += 2;
        expected.binding.status.error = Some(Failure::new(
            FailureKind::Retryable,
            "TEST_CREDENTIAL_UNAVAILABLE",
        ));
        if status == BindingStatus::PendingDelete {
            expected.deployments[0].presence = Presence::Unknown;
        } else {
            expected.binding.status.deployments = vec![stage::stage(
                "test",
                Some(asc_policy_types::binding::DeployStatus::Failed {
                    error: expected.binding.status.error.clone().unwrap(),
                }),
            )];
        }
        assert_eq!(repo.get_binding_state(&id).unwrap(), Some(expected));
        assert_eq!(
            core.reconcile(&id, &mut schedule).unwrap(),
            Disposition::Skipped
        );
        assert_eq!(
            opens.load(Ordering::SeqCst),
            1,
            "not-due calls must not initialize a Client"
        );
        clock.0.store(100, Ordering::SeqCst);
        assert_eq!(
            core.reconcile(&id, &mut schedule).unwrap(),
            Disposition::Completed
        );
        assert_eq!(opens.load(Ordering::SeqCst), 2);
        let expected = (status != BindingStatus::PendingDelete).then_some(ReconcileRecord {
            status_version: 5,
            binding: {
                let mut binding = BindingView {
                    spec: spec.clone(),
                    status: (BindingStatus::Ready).into(),
                };
                binding.status.deployments = vec![stage::stage(
                    "test",
                    Some(asc_policy_types::binding::DeployStatus::Succeeded),
                )];
                binding
            },

            deployments: vec![Deployment {
                target: target("new"),
                revision: spec.binding_revision,
                presence: Presence::Present,
                last_confirmed: Some(Presence::Present),
            }],
        });
        assert_eq!(repo.get_binding_state(&id).unwrap(), expected);
    }
}

#[test]
fn failed_file_translation_retries_old_target_cleanup_and_records_its_withdrawal() {
    use asc_policy_types::identifiers::Revision;
    use asc_policy_types::policy::{DeploymentBackend, DeploymentSelection};
    use asc_policy_types::target::TranslationRejection;

    let mut fixture: serde_json::Value = serde_json::from_str(include_str!(
        "../../../fixtures/reconciliation/mixed-file-network.json"
    ))
    .unwrap();
    let mut spec: PreparedBinding = serde_json::from_value(fixture["binding"].take()).unwrap();
    spec.policy.deployment = Some(DeploymentSelection {
        session_ids: BTreeMap::new(),
        backend: DeploymentBackend::ActPlane,
        statement_ids: ["policy1".into()].into(),
        fragments: BTreeMap::new(),
        skipped: Vec::new(),
    });
    let id = spec.binding_id.clone();
    let repo = Arc::new(
        SqlitePolicyRepository::with_binding_states(vec![ReconcileRecord {
            status_version: 1,
            binding: BindingView {
                spec,
                status: BindingStatus::PendingApply.into(),
            },
            deployments: vec![Deployment {
                target: target("old"),
                revision: Revision::new(6).unwrap(),
                presence: Presence::Present,
                last_confirmed: Some(Presence::Present),
            }],
        }])
        .unwrap(),
    );
    let opens = Arc::new(AtomicU64::new(0));
    let sessions = opens.clone();
    let factory: Arc<dyn TargetDeploymentClientFactory> = Arc::new(move || {
        if sessions.fetch_add(1, Ordering::SeqCst) == 0 {
            return Err(Failure::new(FailureKind::Retryable, "CLIENT_UNAVAILABLE"));
        }
        Ok(Arc::new(Session(2)) as Arc<dyn TargetDeploymentClient>)
    });
    let clock = Arc::new(TestClock::default());
    let core = BindingReconciler::new(
        repo.clone(),
        Arc::new(|_: &PreparedBinding| {
            Ok(TranslationOutcome::Rejected(TranslationRejection {
                code: "UNSUPPORTED_ACTION".into(),
            }))
        }),
        BTreeMap::from([("test".into(), factory)]),
        "test".into(),
        clock.clone(),
        RetryPolicy {
            max_attempts: 3,
            base_delay_ms: 100,
            max_delay_ms: 200,
        },
    )
    .unwrap();
    let mut schedule = AttemptSchedule::default();
    assert_eq!(
        core.reconcile(&id, &mut schedule).unwrap(),
        Disposition::RetryAt { at: 100 }
    );
    assert_eq!(
        repo.get_binding_state(&id)
            .unwrap()
            .unwrap()
            .deployments
            .len(),
        1
    );
    clock.0.store(100, Ordering::SeqCst);
    assert!(matches!(
        core.reconcile(&id, &mut schedule).unwrap(),
        Disposition::Failed { .. }
    ));
    let record = repo.get_binding_state(&id).unwrap().unwrap();
    assert!(record.deployments.is_empty());
    assert_eq!(
        record.binding.status.error.unwrap().code,
        "UNSUPPORTED_ACTION"
    );
    assert_eq!(opens.load(Ordering::SeqCst), 2);
}
