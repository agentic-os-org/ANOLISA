//! Reconcile real container intents against backends with different capacities.
use super::*;
use asc_agentsight_client::CGROUP_ROUTE;
use asc_pap::{BindingReconcileEnqueuer, EnqueueError, ScopeBindingSink};
use asc_pcp::{AttemptSchedule, BindingReconciler, Clock, RetryPolicy, TargetDeploymentClient};
use asc_policy_types::target::{
    DeploymentReport, Failure, FailureKind, Observation, PreparedApply, TargetBindingPlan,
};
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex};

#[path = "session_dispatch.rs"]
mod session_dispatch;

#[derive(Default)]
struct Queue(Mutex<Vec<ResourceId>>);
impl BindingReconcileEnqueuer for Queue {
    fn check_ready(&self) -> Result<(), PapError> {
        Ok(())
    }
    fn enqueue(&self, id: &ResourceId) -> Result<(), EnqueueError> {
        self.0.lock().unwrap().push(id.clone());
        Ok(())
    }
}
impl Queue {
    fn take(&self) -> Vec<ResourceId> {
        std::mem::take(&mut *self.0.lock().unwrap())
    }
}

struct Now;
impl Clock for Now {
    fn now_ms(&self) -> u64 {
        0
    }
}

struct Backend {
    single_root: bool,
    fail_delete: std::sync::atomic::AtomicBool,
    roots: Mutex<Vec<String>>,
}

impl TargetDeploymentClient for Backend {
    fn prepare_apply(&self, plan: &TargetBindingPlan) -> Result<PreparedApply, Failure> {
        let value: serde_json::Value = serde_json::from_slice(&plan.content).unwrap();
        let root = value["scope"]["instance"]["cgroupId"].as_u64().unwrap();
        Ok(PreparedApply {
            target: TargetRef {
                route: CGROUP_ROUTE.into(),
                id: root.to_string(),
                cleanup: vec![1],
            },
            format: "fixture".into(),
            content: vec![],
        })
    }
    fn create(&self, apply: &PreparedApply) -> DeploymentReport {
        let mut roots = self.roots.lock().unwrap();
        let conflict = self.single_root && !roots.is_empty();
        if !conflict {
            roots.push(apply.target.id.clone());
        }
        DeploymentReport {
            observations: vec![Observation {
                target: apply.target.clone(),
                presence: if conflict {
                    Presence::Absent
                } else {
                    Presence::Present
                },
            }],
            error: conflict
                .then(|| Failure::new(FailureKind::Rejected, "AGENTSIGHT_REGISTRATION_CONFLICT")),
        }
    }
    fn update(&self, previous: &[TargetRef], apply: &PreparedApply) -> DeploymentReport {
        assert!(previous.is_empty());
        self.create(apply)
    }
    fn delete(&self, targets: &[TargetRef]) -> DeploymentReport {
        assert_eq!(targets.len(), 1);
        assert_eq!(targets[0].id, "171");
        let failed = self
            .fail_delete
            .swap(false, std::sync::atomic::Ordering::SeqCst);
        if !failed {
            self.roots.lock().unwrap().retain(|id| id != &targets[0].id);
        }
        DeploymentReport {
            observations: vec![Observation {
                target: targets[0].clone(),
                presence: if failed {
                    Presence::Unknown
                } else {
                    Presence::Absent
                },
            }],
            error: failed.then(|| Failure::new(FailureKind::Rejected, "DELETE_REFUSED")),
        }
    }
}

fn reconciler(
    db: &Arc<SqlitePolicyRepository>,
    backend: &Arc<impl TargetDeploymentClient + 'static>,
) -> BindingReconciler {
    reconciler_with_attempts(db, backend, 1)
}

fn reconciler_with_attempts(
    db: &Arc<SqlitePolicyRepository>,
    backend: &Arc<impl TargetDeploymentClient + 'static>,
    max_attempts: u32,
) -> BindingReconciler {
    let client: Arc<dyn TargetDeploymentClient> = backend.clone();
    BindingReconciler::new(
        db.clone(),
        Arc::new(|b: &PreparedBinding| {
            asc_policy_translator_agentsight::AgentSightTranslator.translate(b)
        }),
        BTreeMap::from([(
            CGROUP_ROUTE.into(),
            Arc::new(move || Ok(client.clone())) as Arc<dyn asc_pcp::TargetDeploymentClientFactory>,
        )]),
        CGROUP_ROUTE.into(),
        Arc::new(Now),
        RetryPolicy {
            max_attempts,
            base_delay_ms: 1,
            max_delay_ms: 10,
        },
    )
    .unwrap()
}

const MAPPING_ERROR: &str = "invalid agent-types.json";

fn check_mixed_assignment(
    pap: &asc_pap::PapService<SqlitePolicyRepository>,
    policy: &asc_policy_types::policy::PreparedPolicy,
) -> ResourceId {
    let diagnostic = |statement: &str| {
        pap.policy_details(&policy.policy_id, policy.revision)
            .unwrap()
            .automatic_diagnostics
            .into_iter()
            .find(|row| row.statement_ids.contains(statement))
            .unwrap()
    };
    // The error is available even before the first planning pass.
    assert_eq!(diagnostic("policy1").reason.as_deref(), Some(MAPPING_ERROR));
    pap.recover_scopes().unwrap();
    let scopes = pap.list_scopes(10, 0).unwrap();
    assert_eq!(scopes.total, 1);
    let scope = &scopes.items[0];
    let id = &scope.scope_id;
    let process = diagnostic("policy1");
    assert_eq!(process.state, "unassigned");
    assert_eq!(process.reason.as_deref(), Some(MAPPING_ERROR));
    let target = diagnostic("policy0");
    assert_eq!(target.state, "waitingForCgroup");
    assert_eq!(target.scope_id.as_ref(), Some(id));
    assert_eq!(pap.retry_scope(id).unwrap(), *scope);
    if matches!(
        scope.selector,
        asc_policy_types::scope::ScopeSelector::KubernetesContainerCgroup { .. }
    ) {
        let issue = "Kubernetes Pod watch failed";
        pap.report_container_issue(id, Some(1), asc_pap::ContainerIssue::Failed(issue));
        let failed = diagnostic("policy0");
        assert_eq!(failed.state, "failed");
        assert_eq!(failed.reason.as_deref(), Some(issue));
        assert_eq!(failed.scope_id.as_ref(), Some(id));
    }
    id.clone()
}

#[test]
fn broken_process_mappings_do_not_suspend_cgroup_bindings() {
    use asc_policy_types::authoring::PolicySource;
    use asc_policy_types::binding::CgroupAttributes;

    let pod = container_instance(POD_UID, 'a');
    let mut host = pod.clone();
    host.attributes = CgroupAttributes::Host {};
    for (condition, instance) in [
        (AGENT, pod),
        (
            r#"principal has cgroupId && principal.cgroupId == "171""#,
            host,
        ),
    ] {
        let db = Arc::new(SqlitePolicyRepository::temporary().unwrap());
        let queue = Arc::new(Queue::default());
        let service = || {
            cgroup_pap(&db, POD_UID)
                .with_automatic_scopes(
                    Err::<BTreeMap<_, _>, _>(MAPPING_ERROR.into()),
                    &[asc_policy_translator_agentsight::selection::SELECTOR],
                    || {},
                )
                .with_reconcile_enqueuer(queue.clone())
        };
        let pap = service();
        let PolicySource::Cedar(mut source) = cgroup_policy(condition) else {
            unreachable!()
        };
        source.text.push_str(r#"
            forbid(principal is SecCore::Subject, action == SecCore::Action::"file.read", resource is SecCore::File)
            when { principal has agentType && principal.agentType == "cosh" && resource.path == "/process" };"#);
        let policy = pap
            .create_policy("mixed", &PolicySource::Cedar(source.clone()))
            .unwrap();
        let id = &check_mixed_assignment(&pap, &policy);
        let backend = Arc::new(Backend {
            single_root: false,
            fail_delete: false.into(),
            roots: Mutex::default(),
        });
        let core = reconciler(&db, &backend);
        let reconcile = || {
            let queued = queue.take();
            assert_eq!(queued.len(), 1);
            core.reconcile(&queued[0], &mut AttemptSchedule::default())
                .unwrap();
            queued[0].clone()
        };
        pap.sync_cgroup_instance(id, Some(&instance), Some(1), false)
            .unwrap();
        let binding = reconcile();
        assert_eq!(
            pap.get_binding(&binding).unwrap().status.phase,
            BindingStatus::Ready
        );
        source.text = source.text.replace("/work/secret", "/work/revised");
        let updated = pap
            .update_policy(&policy.policy_id, "mixed", &PolicySource::Cedar(source))
            .unwrap();
        pap.sweep_deleting_scopes().unwrap();
        assert_eq!(
            pap.get_binding(&binding).unwrap().status.phase,
            BindingStatus::ApplyFailed
        );
        let restarted = service();
        restarted.recover_scopes().unwrap();
        assert!(
            restarted
                .sync_cgroup_instance(id, Some(&instance), Some(1), true)
                .is_err()
        );
        restarted
            .sync_cgroup_instance(id, Some(&instance), Some(2), true)
            .unwrap();
        assert_eq!(reconcile(), binding);
        let ready = restarted.get_binding(&binding).unwrap();
        assert_eq!(ready.status.phase, BindingStatus::Ready);
        assert_eq!(ready.spec.policy.revision, updated.revision);
        assert_eq!(ready.spec.policy.template, updated.template);
        restarted
            .delete_policy_revision(&updated.policy_id, updated.revision)
            .unwrap();
        restarted.sweep_deleting_scopes().unwrap();
        assert_eq!(reconcile(), binding);
        assert_eq!(restarted.get_binding(&binding), Err(PapError::NotFound));
        assert!(backend.roots.lock().unwrap().is_empty());
    }
}

#[test]
fn replacement_dispatch_is_independent_of_cleanup_and_backend_limits() {
    for single_root in [false, true] {
        let dir = private_dir();
        let db =
            Arc::new(SqlitePolicyRepository::open(&dir.path().join("policy-state.db")).unwrap());
        let queue = Arc::new(Queue::default());
        let pap = cgroup_pap(&db, POD_UID).with_reconcile_enqueuer(queue.clone());
        pap.create_policy("file", &cgroup_policy(AGENT)).unwrap();
        pap.recover_scopes().unwrap();
        let id = db.list_scopes(10, 0).unwrap().items.pop().unwrap().scope_id;
        let backend = Arc::new(Backend {
            single_root,
            fail_delete: true.into(),
            roots: Mutex::default(),
        });
        let core = reconciler(&db, &backend);
        let reconcile = |key| {
            core.reconcile(key, &mut AttemptSchedule::default())
                .unwrap();
        };
        let observe = |digit| {
            pap.sync_cgroup_instance(
                &id,
                Some(&container_instance(POD_UID, digit)),
                Some(1),
                false,
            )
            .unwrap();
            queue.take()
        };
        let old = observe('a').pop().unwrap();
        reconcile(&old);
        assert_eq!(
            pap.get_binding(&old).unwrap().status.phase,
            BindingStatus::Ready
        );
        // Cover both one-step turnover and a confirmed exit whose cleanup
        // already failed before the replacement became visible.
        if single_root {
            pap.sync_cgroup_instance(&id, None, Some(1), false).unwrap();
            assert_eq!(queue.take(), std::slice::from_ref(&old));
            reconcile(&old);
        }
        let mut turnover = observe('b');
        let new = turnover.pop().unwrap();
        if single_root {
            assert!(turnover.is_empty());
        } else {
            assert_eq!(turnover, std::slice::from_ref(&old));
            reconcile(&old);
        }
        assert_ne!(old, new);
        assert!(observe('b').is_empty());
        reconcile(&new);
        let failed = db.get_binding_snapshot(&old).unwrap();
        assert_eq!(failed.binding.status.phase, BindingStatus::DeleteFailed);
        assert_eq!(failed.deployments[0].presence, Presence::Unknown);
        assert_eq!(
            failed.deployments[0].last_confirmed,
            Some(Presence::Present)
        );
        let status = pap.get_binding(&new).unwrap().status;
        if single_root {
            assert_eq!(status.phase, BindingStatus::ApplyFailed);
            assert_eq!(
                status.error.unwrap().code,
                "AGENTSIGHT_REGISTRATION_CONFLICT"
            );
        } else {
            assert_eq!(status.phase, BindingStatus::Ready);
            assert_eq!(*backend.roots.lock().unwrap(), ["171", "172"]);
        }
        pap.retry_scope(&id).unwrap();
        let retry = queue.take();
        assert!(retry.contains(&old));
        if single_root {
            // Even if the new attempt runs first, a later verified observation
            // can retry this specific conflict after the old root is released.
            assert!(retry.contains(&new));
            reconcile(&new);
            assert_eq!(
                pap.get_binding(&new).unwrap().status.phase,
                BindingStatus::ApplyFailed
            );
        }
        reconcile(&old);
        assert_eq!(pap.get_binding(&old), Err(PapError::NotFound));
        if single_root {
            assert_eq!(observe('b'), std::slice::from_ref(&new));
            reconcile(&new);
        }
        assert_eq!(
            pap.get_binding(&new).unwrap().status.phase,
            BindingStatus::Ready
        );
        assert_eq!(*backend.roots.lock().unwrap(), ["172"]);
        assert!(observe('b').is_empty());
    }
}
