//! Automatic group dispatch with a recording client and a scripted enforcer socket.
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
        id: format!(
            "{}:{}",
            plan.source.binding_id,
            plan.source.binding_revision.get()
        ),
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
        let mut live = self.0.lock().unwrap();
        let next: AgentSightBindingPlan = serde_json::from_slice(&apply.content).unwrap();
        let mut result = report(&apply.target, Presence::Present);
        for old in previous {
            if let Some(saved) = live.remove(&old.id) {
                assert_eq!(saved.scope, next.scope);
                assert_eq!(saved.source.policy_id, next.source.policy_id);
                assert_eq!(saved.source.binding_id, next.source.binding_id);
                assert!(saved.source.policy_revision < next.source.policy_revision);
                assert!(saved.source.binding_revision < next.source.binding_revision);
            }
            result.observations.push(Observation {
                target: old.clone(),
                presence: Presence::Absent,
            });
        }
        if let Some(existing) = live.insert(apply.target.id.clone(), next.clone()) {
            assert_eq!(existing, next);
        }
        result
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

fn grouped(
    db: &Arc<SqlitePolicyRepository>,
    recorder: &Arc<impl TargetDeploymentClient + 'static>,
) -> BindingReconciler {
    reconciler(db, recorder).with_cgroup_planner(|group, sources| {
        (
            CGROUP_ROUTE.into(),
            asc_pcp::route_translation(
                asc_policy_translator_agentsight::AgentSightTranslator
                    .translate_group(group, sources),
            ),
        )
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
    let plan = &live[&snapshot.deployments[0].target.id];
    assert_eq!(plan.source.scope_id, binding.spec.scope.scope_id);
    assert_eq!(binding.spec.policy.revision, source.revision);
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
        binding.spec.binding_revision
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
    assert!(files["targets"].as_array().unwrap().contains(&target));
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
    let core = grouped(&db, &recorder);
    let reconcile = |id: &ResourceId| {
        assert_eq!(
            core.reconcile(id, &mut AttemptSchedule::default()).unwrap(),
            asc_pcp::Disposition::Completed
        );
    };
    let intents = queue.take();
    assert_eq!(intents.len(), 4);
    let results: Vec<_> = intents
        .iter()
        .map(|id| core.reconcile(id, &mut AttemptSchedule::default()).unwrap())
        .collect();
    assert_eq!(
        results
            .iter()
            .filter(|r| **r == asc_pcp::Disposition::Completed)
            .count(),
        3
    );
    assert_eq!(
        results
            .iter()
            .filter(|r| **r == asc_pcp::Disposition::Skipped)
            .count(),
        1
    );
    let base = ready(&db, &recorder, &baseline, None, "/etc/shadow");
    let a = ready(&db, &recorder, &shared, Some("A"), "/workspaces");
    let b = ready(&db, &recorder, &shared, Some("B"), "/workspaces");
    let token = ready(&db, &recorder, &extra, Some("A"), "/workspaces/A/token.txt");
    assert_eq!(a.deployments, token.deployments);
    assert_eq!(recorder.0.lock().unwrap().len(), 3);
    assert_eq!(
        paths(&recorder, &a),
        ["/workspaces", "/workspaces/A/token.txt"]
    );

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
    let retained_token = ready(&db, &recorder, &extra, Some("A"), "/workspaces/A/token.txt");
    assert_eq!(token.binding.spec, retained_token.binding.spec);
    assert_ne!(token.deployments, retained_token.deployments);
    assert_eq!(
        paths(&recorder, &retained_token),
        ["/workspaces/A/token.txt"]
    );
    assert_eq!(recorder.0.lock().unwrap().len(), 3);
}

fn paths(recorder: &Recorder, binding: &BindingStateSnapshot) -> Vec<String> {
    let live = recorder.0.lock().unwrap();
    let plan = &live[&binding.deployments[0].target.id];
    let files: Value = serde_json::from_str(&plan.policy.content).unwrap();
    files["targets"]
        .as_array()
        .unwrap()
        .iter()
        .map(|target| target["path"].as_str().unwrap().to_owned())
        .collect()
}

#[test]
fn legacy_baseline_survives_aggregation_reopen_and_retirement_of_original_source() {
    let dir = private_dir();
    let path = dir.path().join("policy-state.db");
    let db = Arc::new(SqlitePolicyRepository::open(&path).unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    let first = pap.create_policy("first", &cedar(P0)).unwrap();
    pap.recover_scopes().unwrap();
    let scope = db.list_scopes(10, 0).unwrap().items.pop().unwrap().scope_id;
    let instance = container_instance(POD_UID, 'a');
    let id = db
        .sync_cgroup_instance(&scope, Some(&instance), Some(1))
        .unwrap()[0]
        .spec
        .binding_id
        .clone();
    let live = Arc::new(Recorder::default());
    // Simulate the previous release which installed the source Binding directly.
    reconciler(&db, &live)
        .reconcile(&id, &mut AttemptSchedule::default())
        .unwrap();
    let second = pap
        .create_policy("second", &cedar(&P0.replace("/etc/shadow", "/second")))
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    let other = db
        .sync_cgroup_instance(&scope, Some(&instance), Some(2))
        .unwrap()
        .into_iter()
        .find(|b| b.spec.policy.policy_id == second.policy_id)
        .unwrap()
        .spec
        .binding_id
        .clone();
    grouped(&db, &live)
        .reconcile(&other, &mut AttemptSchedule::default())
        .unwrap();
    let installed = ready(&db, &live, &second, None, "/second");
    assert_eq!(paths(&live, &installed), ["/etc/shadow", "/second"]);
    assert_eq!(live.0.lock().unwrap().len(), 1);
    drop(pap);
    drop(db);
    let db = Arc::new(SqlitePolicyRepository::open(&path).unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    pap.recover_scopes().unwrap();
    let core = grouped(&db, &live);
    pap.delete_policy_revision(&first.policy_id, first.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    core.reconcile(&id, &mut AttemptSchedule::default())
        .unwrap();
    assert_eq!(db.get_binding(&id), Err(PapError::NotFound));
    let survivor = ready(&db, &live, &second, None, "/second");
    assert_eq!(paths(&live, &survivor), ["/second"]);
    assert_eq!(survivor.binding.spec, installed.binding.spec);
    pap.delete_policy_revision(&second.policy_id, second.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    core.reconcile(&other, &mut AttemptSchedule::default())
        .unwrap();
    assert!(live.0.lock().unwrap().is_empty());
    assert_eq!(db.get_binding(&other), Err(PapError::NotFound));
}

#[test]
fn incompatible_sources_keep_the_previous_installation_until_a_valid_replacement() {
    let db = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    let first = pap.create_policy("one", &cedar(P1)).unwrap();
    pap.recover_scopes().unwrap();
    let scope = db.list_scopes(10, 0).unwrap().items.pop().unwrap().scope_id;
    let instance = container_instance(POD_UID, 'a');
    let live = Arc::new(Recorder::default());
    let core = grouped(&db, &live);
    for intent in db
        .sync_cgroup_instance(&scope, Some(&instance), Some(1))
        .unwrap()
    {
        core.reconcile(&intent.spec.binding_id, &mut AttemptSchedule::default())
            .unwrap();
    }
    let original = live.0.lock().unwrap().clone();
    let conflicting =
        P1[..P1.find(r#"@id("B-read")"#).unwrap()].replace("/workspaces/A", "/workspaces/C");
    let second = pap.create_policy("two", &cedar(&conflicting)).unwrap();
    pap.sweep_deleting_scopes().unwrap();
    let id = db
        .sync_cgroup_instance(&scope, Some(&instance), Some(2))
        .unwrap()
        .into_iter()
        .find(|b| b.spec.policy.policy_id == second.policy_id)
        .unwrap()
        .spec
        .binding_id
        .clone();
    let failure = core
        .reconcile(&id, &mut AttemptSchedule::default())
        .unwrap();
    assert!(
        matches!(failure, asc_pcp::Disposition::Failed { error } if error.code == "CONFLICTING_TARGET_SCOPES")
    );
    assert_eq!(*live.0.lock().unwrap(), original);
    ready(&db, &live, &first, Some("B"), "/workspaces");
    pap.delete_policy_revision(&second.policy_id, second.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    core.reconcile(&id, &mut AttemptSchedule::default())
        .unwrap();
    ready(&db, &live, &first, Some("A"), "/workspaces");
    assert_eq!(live.0.lock().unwrap().len(), 2);
}

#[test]
fn sibling_work_respects_backoff_and_cannot_commit_after_the_group_changes() {
    let db = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    let first = pap.create_policy("one", &cedar(P0)).unwrap();
    let second = pap
        .create_policy("two", &cedar(&P0.replace("/etc/shadow", "/two")))
        .unwrap();
    pap.recover_scopes().unwrap();
    let id = db.list_scopes(10, 0).unwrap().items.pop().unwrap().scope_id;
    let instance = container_instance(POD_UID, 'a');
    let intents = db
        .sync_cgroup_instance(&id, Some(&instance), Some(1))
        .unwrap();
    let one = &intents
        .iter()
        .find(|i| i.spec.policy.policy_id == first.policy_id)
        .unwrap()
        .spec
        .binding_id;
    let two = &intents
        .iter()
        .find(|i| i.spec.policy.policy_id == second.policy_id)
        .unwrap()
        .spec
        .binding_id;
    let live = Arc::new(Recorder::default());
    let retry = reconciler_with_attempts(&db, &live, 2).with_cgroup_planner(|_, _| {
        (
            CGROUP_ROUTE.into(),
            Err(Failure::new(FailureKind::Retryable, "BUSY")),
        )
    });
    assert_eq!(
        retry
            .reconcile(one, &mut AttemptSchedule::default())
            .unwrap(),
        asc_pcp::Disposition::RetryAt { at: 1 }
    );
    let mut schedule = AttemptSchedule::default();
    assert_eq!(
        retry.reconcile(two, &mut schedule).unwrap(),
        asc_pcp::Disposition::Skipped
    );
    assert_eq!(schedule.next_attempt_at, Some(1));

    let pinned = db.clone().cgroup_attempt(one).unwrap().unwrap();
    let expected = pinned
        .repository
        .get_binding_state(&pinned.id)
        .unwrap()
        .unwrap();
    let mut next = expected.clone();
    next.binding.status.phase = BindingStatus::Applying;
    pap.delete_policy_revision(&second.policy_id, second.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(
        pinned
            .repository
            .compare_exchange_binding_state(&expected, &BindingStateWrite::new(next))
            .unwrap(),
        WriteResult::Conflict
    );
    assert_eq!(
        retry.reconcile(two, &mut schedule).unwrap(),
        asc_pcp::Disposition::RetryAt { at: 1 }
    );
    grouped(&db, &live)
        .reconcile(one, &mut AttemptSchedule::default())
        .unwrap();
    let installed = ready(&db, &live, &first, None, "/etc/shadow");
    assert_eq!(paths(&live, &installed), ["/etc/shadow"]);
    assert_eq!(db.get_binding(two), Err(PapError::NotFound));
}

#[test]
fn a_full_legacy_ledger_can_register_the_replacement_and_reopen() {
    let dir = private_dir();
    let path = dir.path().join("policy-state.db");
    let db = Arc::new(SqlitePolicyRepository::open(&path).unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    let source = pap.create_policy("one", &cedar(P0)).unwrap();
    pap.recover_scopes().unwrap();
    let scope = db.list_scopes(10, 0).unwrap().items.pop().unwrap().scope_id;
    let instance = container_instance(POD_UID, 'a');
    let id = db
        .sync_cgroup_instance(&scope, Some(&instance), Some(1))
        .unwrap()[0]
        .spec
        .binding_id
        .clone();
    let initial = db.get_binding_snapshot(&id).unwrap();
    let mut legacy = initial.clone();
    legacy.deployments = (0..32)
        .map(|index| Deployment {
            target: TargetRef {
                route: CGROUP_ROUTE.into(),
                id: format!("legacy-{index}"),
                cleanup: vec![],
            },
            revision: initial.binding.spec.binding_revision,
            presence: Presence::Unknown,
            last_confirmed: None,
        })
        .collect();
    assert!(matches!(
        db.compare_exchange_binding_state(&initial, &BindingStateWrite::new(legacy))
            .unwrap(),
        WriteResult::Applied(_)
    ));
    let live = Arc::new(Recorder::default());
    assert_eq!(
        grouped(&db, &live)
            .reconcile(&id, &mut AttemptSchedule::default())
            .unwrap(),
        asc_pcp::Disposition::Completed
    );
    drop(pap);
    drop(db);
    let db = SqlitePolicyRepository::open(&path).unwrap();
    ready(&db, &live, &source, None, "/etc/shadow");
    drop(db);
    let raw = rusqlite::Connection::open(&path).unwrap();
    assert_eq!(
        raw.execute(
            "UPDATE cgroup_deployments SET session_id='wrong-session'",
            []
        )
        .unwrap(),
        1
    );
    drop(raw);
    assert!(SqlitePolicyRepository::open(&path).is_err());
}

// Echo the complete authorization back to the real Session client. Keep the last
// version after the SQLite group is deleted, just as the enforcer does.
fn session_socket(listener: &std::os::unix::net::UnixListener) -> Vec<Value> {
    use std::io::{BufRead, BufReader, Write};
    let mut changes = Vec::<Value>::new();
    for stream in listener.incoming() {
        let mut stream = stream.unwrap();
        let mut line = String::new();
        if BufReader::new(&stream).read_line(&mut line).unwrap() == 0 {
            break;
        }
        let req: Value = serde_json::from_str(&line).unwrap();
        let op = &req["command"]["params"]["operation"];
        let p = &op["params"];
        let success = |response: &str, data: &Value| json!({"Ok":{"response":"cgroup","data":{"response":response,"data":data}}});
        let session = |response: &str, data: &Value| {
            success("session", &json!({"response":response,"data":data}))
        };
        let result = match op["command"].as_str().unwrap() {
            "register_observed_cgroup_target" => {
                let mut target = p.clone();
                target["registration_id"] = json!("90000000-0000-4000-8000-000000000001");
                target["include_descendants"] = json!(true);
                target["file_view_generation"] = json!(1);
                success("registered", &target)
            }
            "session" => match p["command"].as_str().unwrap() {
                "get_capabilities" => session(
                    "capabilities",
                    &json!({
                        "carrier_abi": 3, "file_syscalls": true, "shell_inheritance": true, "gaps": []
                    }),
                ),
                "get" => changes.last().map_or_else(
                    || json!({"Err":{"code":"not_found","message":"fixture"}}),
                    |s| session("policy", s),
                ),
                "list" => session("policies", &json!(changes.last().as_slice())),
                "apply" => {
                    let request = &p["params"];
                    assert_eq!(request["session_key"], "A");
                    assert_eq!(request["expected_version"], changes.len());
                    assert_eq!(request["security_version"], changes.len() + 1);
                    assert!(request.get("grants").is_none());
                    let status = json!({"request":request,"state":"enforced","policy_committed":true,
                        "coverage_ready":true,"deadline_ns":null,"gaps":[]});
                    let reply = session("policy", &status);
                    changes.push(status);
                    reply
                }
                command => panic!("unexpected Session operation {command}"),
            },
            command => panic!("unexpected operation {command}"),
        };
        writeln!(
            stream,
            "{}",
            json!({"protocol_version":5,"request_id":req["request_id"],"result":result})
        )
        .unwrap();
    }
    changes
}

#[test]
fn session_group_drives_deny_replacement_clear_and_recreation_over_uds() {
    use asc_agentsight_client::{CgroupClient, CgroupRegistration};
    use std::os::unix::net::{UnixListener, UnixStream};

    let dir = private_dir();
    let socket = dir.path().join("session.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    let server = std::thread::spawn(move || session_socket(&listener));
    let client = Arc::new(CgroupClient::new(&socket, |_| {
        Ok(Some(CgroupRegistration::Observed { root_level: 4 }))
    }));
    let db = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    let instance = container_instance(POD_UID, 'a');
    let reconcile = |id: &ResourceId| {
        let result = grouped(&db, &client)
            .reconcile(id, &mut AttemptSchedule::default())
            .unwrap();
        assert_eq!(result, asc_pcp::Disposition::Completed);
    };
    let discover = || {
        pap.recover_scopes().unwrap();
        let scope = pap.list_scopes(1, 0).unwrap().items.pop().unwrap().scope_id;
        db.sync_cgroup_instance(
            &scope,
            Some(&instance),
            db.automatic_scope_generation(&scope).unwrap(),
        )
        .unwrap()
    };
    let first = pap.create_policy("first", &cedar(P2)).unwrap();
    let other = pap
        .create_policy("other", &cedar(&P2.replace("token.txt", "other.txt")))
        .unwrap();
    let bindings = discover();
    assert_eq!(bindings.len(), 2);
    reconcile(&bindings[0].spec.binding_id);
    for source in [other, first] {
        let id = &bindings
            .iter()
            .find(|i| i.spec.policy.policy_id == source.policy_id)
            .unwrap()
            .spec
            .binding_id;
        pap.delete_policy_revision(&source.policy_id, source.revision)
            .unwrap();
        pap.sweep_deleting_scopes().unwrap();
        reconcile(id);
        assert_eq!(db.get_binding(id), Err(PapError::NotFound));
    }
    pap.create_policy("again", &cedar(P2)).unwrap();
    reconcile(&discover()[0].spec.binding_id);
    drop(UnixStream::connect(socket).unwrap());
    let changes = server.join().unwrap();
    assert_eq!(changes.len(), 4);
    for (s, count) in changes.iter().zip([2, 1, 0, 1]) {
        let request = &s["request"];
        assert_eq!(
            request["authorization_id"],
            changes[0]["request"]["authorization_id"]
        );
        if count == 0 {
            assert!(request.get("file_protection_policy").is_none());
        } else {
            assert_eq!(
                request["file_protection_policy"]["targets"]
                    .as_array()
                    .unwrap()
                    .len(),
                count
            );
        }
    }
}
