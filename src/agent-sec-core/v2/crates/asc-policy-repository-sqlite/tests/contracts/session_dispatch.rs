//! Exercise the full automatic deployment flow up to the pending client contract.
use super::*;
use asc_policy_translator_agentsight::{AgentSightBindingPlan, AgentSightScopePlan};
use asc_policy_types::{authoring::PolicySource, cedar::CedarPolicySource, policy::PreparedPolicy};
use serde_json::{Value, json};

const P0: &str = include_str!("../../../../fixtures/reconciliation/session/P0.cedar");
const P1: &str = include_str!("../../../../fixtures/reconciliation/session/P1.cedar");
const P2: &str = include_str!("../../../../fixtures/reconciliation/session/P2.cedar");

// The test client retains the actual translated plans. Its opaque target
// references are local to this fixture and make no assumptions about the wire.
#[derive(Default)]
struct Recorder(Mutex<BTreeMap<String, AgentSightBindingPlan>>);

fn receipt(plan: &AgentSightBindingPlan) -> TargetRef {
    TargetRef {
        route: CGROUP_ROUTE.into(),
        id: plan.source.binding_id.to_string(),
        cleanup: serde_json::to_vec(&(&plan.source, &plan.scope)).unwrap(),
    }
}

fn report(target: &TargetRef, presence: Presence) -> DeploymentReport {
    DeploymentReport {
        observations: vec![Observation {
            target: target.clone(),
            presence,
        }],
        error: None,
    }
}

impl TargetDeploymentClient for Recorder {
    fn prepare_apply(&self, plan: &TargetBindingPlan) -> Result<PreparedApply, Failure> {
        Ok(PreparedApply {
            target: receipt(&serde_json::from_slice(&plan.content).unwrap()),
            format: plan.format.clone(),
            content: plan.content.clone(),
        })
    }

    fn create(&self, apply: &PreparedApply) -> DeploymentReport {
        let plan = serde_json::from_slice(&apply.content).unwrap();
        let previous = self.0.lock().unwrap().insert(apply.target.id.clone(), plan);
        assert!(previous.is_none());
        report(&apply.target, Presence::Present)
    }

    fn update(&self, previous: &[TargetRef], apply: &PreparedApply) -> DeploymentReport {
        assert!(previous.is_empty());
        let mut live = self.0.lock().unwrap();
        let saved = live.get_mut(&apply.target.id).unwrap();
        let next: AgentSightBindingPlan = serde_json::from_slice(&apply.content).unwrap();
        assert_eq!(saved.scope, next.scope);
        assert_eq!(saved.source.policy_id, next.source.policy_id);
        *saved = next;
        report(&apply.target, Presence::Present)
    }

    fn delete(&self, targets: &[TargetRef]) -> DeploymentReport {
        assert_eq!(targets.len(), 1);
        let removed = self.0.lock().unwrap().remove(&targets[0].id).unwrap();
        assert_eq!(receipt(&removed), targets[0]);
        report(&targets[0], Presence::Absent)
    }
}

fn cedar(text: &str) -> PolicySource {
    PolicySource::Cedar(CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: text.into(),
    })
}

fn ready(
    db: &SqlitePolicyRepository,
    recorder: &Recorder,
    source: &PreparedPolicy,
    session: Option<&str>,
    path: &str,
) -> BindingStateSnapshot {
    let binding = db
        .list_bindings(10, 0)
        .unwrap()
        .items
        .into_iter()
        .find(|b| {
            b.spec.policy.policy_id == source.policy_id
                && b.spec.scope.session_id.as_deref() == session
        })
        .unwrap();
    let id = &binding.spec.binding_id;
    let snapshot = db.get_binding_snapshot(id).unwrap();
    assert_eq!(binding.status.phase, BindingStatus::Ready);
    let live = recorder.0.lock().unwrap();
    let plan = &live[id.as_str()];
    assert_eq!(plan.source.binding_id, *id);
    assert_eq!(plan.source.binding_revision, binding.spec.binding_revision);
    assert_eq!(plan.source.scope_id, binding.spec.scope.scope_id);
    assert_eq!(plan.source.policy_id, source.policy_id);
    assert_eq!(plan.source.policy_revision, source.revision);
    let instance = container_instance(POD_UID, 'a');
    let expected = match session {
        Some(id) => AgentSightScopePlan::Session {
            instance,
            session_id: id.into(),
        },
        None => AgentSightScopePlan::Cgroup { instance },
    };
    assert_eq!(plan.scope, expected);
    assert_eq!(snapshot.deployments.len(), 1);
    assert_eq!(snapshot.deployments[0].target, receipt(plan));
    assert_eq!(snapshot.deployments[0].presence, Presence::Present);
    assert_eq!(
        snapshot.deployments[0].revision,
        plan.source.binding_revision
    );
    let files: Value = serde_json::from_str(&plan.policy.content).unwrap();
    let target = if path == "/workspaces" {
        json!({"kind":"directory_tree","path":path,
            "protections":{"read":true,"ordinary_write":true,"delete":true},
            "exclusions":[{"kind":"directory_subtree","path":format!("/workspaces/{}", session.unwrap())}]})
    } else {
        json!({"kind":"exact_file","path":path,
            "protections":{"read":true,"ordinary_write":false,"delete":false},"exclusions":[]})
    };
    assert_eq!(files["targets"], json!([target]));
    snapshot
}

#[test]
fn invalid_exclusions_within_one_session_reject_the_source_revision_only() {
    let db = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    let baseline = pap.create_policy("P0", &cedar(P0)).unwrap();
    // Change only the read statement. A's write statement excludes a different subtree.
    let conflicting = P1.replacen("/workspaces/A", "/workspaces/C", 2);
    let policy = pap.create_policy("P1", &cedar(&conflicting)).unwrap();
    pap.recover_scopes().unwrap();
    let scope = db.list_scopes(10, 0).unwrap().items.pop().unwrap();
    assert_eq!(scope.policy_snapshots.len(), 1);
    assert_eq!(scope.policy_snapshots[0].policy_id, baseline.policy_id);
    let diagnostics = pap
        .policy_details(&policy.policy_id, policy.revision)
        .unwrap();
    let failed = diagnostics
        .automatic_diagnostics
        .iter()
        .find(|row| row.state == "failed")
        .unwrap();
    assert_eq!(
        failed.statement_ids,
        ["policy0".to_owned(), "policy1".to_owned()].into()
    );
    assert!(
        failed
            .reason
            .as_ref()
            .unwrap()
            .contains("CONFLICTING_TARGET_SCOPES")
    );
}

#[test]
fn removing_one_workspace_group_preserves_other_session_and_independent_sources() {
    let db = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let queue = Arc::new(Queue::default());
    let pap = cgroup_pap(&db, POD_UID).with_reconcile_enqueuer(queue.clone());
    let baseline = pap.create_policy("P0", &cedar(P0)).unwrap();
    let shared = pap.create_policy("P1", &cedar(P1)).unwrap();
    let extra = pap.create_policy("P2", &cedar(P2)).unwrap();
    pap.recover_scopes().unwrap();
    let scopes = db.list_scopes(10, 0).unwrap();
    assert_eq!(scopes.total, 1);
    assert_eq!(scopes.items[0].policy_snapshots.len(), 3);
    let scope = &scopes.items[0].scope_id;
    let instance = container_instance(POD_UID, 'a');
    pap.sync_cgroup_instance(scope, Some(&instance), Some(1), false)
        .unwrap();
    let recorder = Arc::new(Recorder::default());
    let core = reconciler(&db, &recorder);
    let reconcile = |id: &ResourceId| {
        assert_eq!(
            core.reconcile(id, &mut AttemptSchedule::default()).unwrap(),
            asc_pcp::Disposition::Completed
        );
    };
    let intents = queue.take();
    assert_eq!(intents.len(), 4);
    for id in intents {
        reconcile(&id);
    }
    let base = ready(&db, &recorder, &baseline, None, "/etc/shadow");
    let a = ready(&db, &recorder, &shared, Some("A"), "/workspaces");
    let b = ready(&db, &recorder, &shared, Some("B"), "/workspaces");
    let token = ready(&db, &recorder, &extra, Some("A"), "/workspaces/A/token.txt");
    assert_eq!(recorder.0.lock().unwrap().len(), 4);

    let only_b = &P1[P1.find(r#"@id("B-read")"#).unwrap()..];
    let revision = pap
        .update_policy(&shared.policy_id, "P1", &cedar(only_b))
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    let removed = &a.binding.spec.binding_id;
    let cleanup: Vec<_> = db
        .scan_reconciliation(None, 10)
        .unwrap()
        .into_iter()
        .filter(|c| c.status == BindingStatus::PendingDelete)
        .map(|c| c.id)
        .collect();
    assert_eq!(cleanup, std::slice::from_ref(removed));
    reconcile(removed);
    assert_eq!(db.get_binding(removed), Err(PapError::NotFound));
    pap.sync_cgroup_instance(scope, Some(&instance), Some(2), false)
        .unwrap();
    let retained = &b.binding.spec.binding_id;
    assert_eq!(queue.take(), std::slice::from_ref(retained));
    reconcile(retained);
    let updated = ready(&db, &recorder, &revision, Some("B"), "/workspaces");
    assert_eq!(&updated.binding.spec.binding_id, retained);
    assert_eq!(updated.binding.spec.binding_revision.get(), 2);
    assert_eq!(base, ready(&db, &recorder, &baseline, None, "/etc/shadow"));
    assert_eq!(
        token,
        ready(&db, &recorder, &extra, Some("A"), "/workspaces/A/token.txt")
    );
    assert_eq!(recorder.0.lock().unwrap().len(), 3);
}
