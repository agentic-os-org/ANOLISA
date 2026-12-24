//! Use the real PAP, `SQLite`, Reconciler and Client against a scripted v5 socket.
use super::*;
use asc_agentsight_client::{CGROUP_ROUTE, CgroupClient, CgroupRegistration};
use asc_pcp::{AttemptSchedule, BindingReconciler, Clock, Disposition, TargetDeploymentClient};
use asc_policy_types::binding::CgroupIdentity;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::sync::Arc;

struct Now;
impl Clock for Now {
    fn now_ms(&self) -> u64 {
        0
    }
}

fn run(db: &Arc<SqlitePolicyRepository>, socket: &Path, id: &ResourceId) -> Disposition {
    run_with(db, socket, id, |_| {
        Ok(Some(CgroupRegistration::Observed { root_level: 4 }))
    })
}

fn run_with(
    db: &Arc<SqlitePolicyRepository>,
    socket: &Path,
    id: &ResourceId,
    resolve: fn(&CgroupIdentity) -> std::io::Result<Option<CgroupRegistration>>,
) -> Disposition {
    let socket = socket.to_owned();
    let client = move || {
        let client = CgroupClient::new(&socket, resolve);
        Ok(Arc::new(client) as Arc<dyn TargetDeploymentClient>)
    };
    BindingReconciler::new(
        db.clone(),
        Arc::new(|b: &PreparedBinding| {
            asc_policy_translator_agentsight::AgentSightTranslator.translate(b)
        }),
        BTreeMap::from([(
            CGROUP_ROUTE.into(),
            Arc::new(client) as Arc<dyn asc_pcp::TargetDeploymentClientFactory>,
        )]),
        CGROUP_ROUTE.into(),
        Arc::new(Now),
        RetryPolicy {
            max_attempts: 3,
            base_delay_ms: 1,
            max_delay_ms: 10,
        },
    )
    .unwrap()
    .reconcile(id, &mut AttemptSchedule::default())
    .unwrap()
}

fn apply(records: &mut Vec<Value>, target: &Value, p: &Value) -> Value {
    assert_eq!(p["registration_id"], target["registration_id"]);
    let generation = records.iter().filter(|s| s["target"] == *target).count();
    assert_eq!(p["expected_generation"], generation);
    for old in records
        .iter_mut()
        .filter(|s| s["target"] == *target && s["policy_committed"] == true)
    {
        old["state"] = json!("superseded");
        old["policy_committed"] = json!(false);
        old["coverage_ready"] = json!(false);
        old["superseded_by_binding_id"] = p["binding_id"].clone();
    }
    let status = json!({"target":target,"binding_id":p["binding_id"],"policy_id":p["policy_id"],
        "policy_revision":p["policy_revision"],"coverage_mode":p["coverage_mode"],
        "generation":generation + 1,"state":"enforced","policy_committed":true,
        "coverage_ready":true,"audit_ready":true,"gaps":[]});
    records.push(status.clone());
    status
}

fn serve(listener: &UnixListener, failures: usize, release_busy: bool) -> Vec<Value> {
    let mut records = Vec::<Value>::new();
    let mut calls = Vec::new();
    let mut registrations = 0;
    let mut missing_lookups = 0;
    let mut target = Value::Null;
    for stream in listener.incoming() {
        let mut stream = stream.unwrap();
        let mut line = String::new();
        if BufReader::new(&stream).read_line(&mut line).unwrap() == 0 {
            break;
        }
        let request: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(request["protocol_version"], 5);
        assert_eq!(request["command"]["command"], "cgroup");
        let op = &request["command"]["params"]["operation"];
        calls.push(op.clone());
        let p = &op["params"];
        let id = &p["binding_id"];
        let ok = |kind: &str, data: &Value| json!({"Ok":{"response":"cgroup","data":{"response":kind,"data":data}}});
        let err = |code: &str| json!({"Err":{"code":code,"message":"fixture"}});
        let result = match op["command"].as_str().unwrap() {
            "get_capabilities" => ok(
                "capabilities",
                &json!({
                    "cgroup":{"read":true,"coverage_modes":["file_syscalls"]},
                    "hierarchies":["v1_memory"],"target_registration":true,
                    "file_resolution":true,"kernel_enforcement":true,
                    "include_descendants":true,"enforcer_restart_recovery":true
                }),
            ),
            "register_observed_cgroup_target" => {
                registrations += 1;
                if registrations == 2 {
                    err("target_identity_unavailable")
                } else if !target.is_null() && p["cgroup_id"] != target["cgroup_id"] {
                    err("registration_conflict")
                } else {
                    target = p.clone();
                    target["registration_id"] = json!(if p["cgroup_id"] == "171" {
                        "90000000-0000-4000-8000-000000000001"
                    } else {
                        "90000000-0000-4000-8000-000000000002"
                    });
                    target["include_descendants"] = json!(true);
                    target["file_view_generation"] = json!(1);
                    ok("registered", &target)
                }
            }
            "list_bindings" => ok("bindings", &json!(records)),
            "apply_cgroup_file_policy" => ok("binding", &apply(&mut records, &target, p)),
            "get_binding" => {
                if let Some(status) = records.iter().find(|s| s["binding_id"] == *id) {
                    ok("binding", status)
                } else {
                    missing_lookups += 1;
                    err(if missing_lookups <= failures {
                        "busy"
                    } else {
                        "not_found"
                    })
                }
            }
            "detach_cgroup_file_policy" => {
                let status = records.iter_mut().find(|s| s["binding_id"] == *id).unwrap();
                assert_eq!(status["generation"], p["expected_generation"]);
                assert_eq!(status["target"]["registration_id"], p["registration_id"]);
                status["state"] = json!("detached");
                status["policy_committed"] = json!(false);
                status["coverage_ready"] = json!(false);
                ok("detached", status)
            }
            "release_cgroup_target" => {
                assert_eq!(p["registration_id"], target["registration_id"]);
                assert_eq!(target["cgroup_id"], "171");
                assert!(records.iter().all(|s| s["policy_committed"] == false));
                if release_busy {
                    err("busy")
                } else {
                    target = Value::Null;
                    ok("released", p)
                }
            }
            _ => panic!("unexpected operation {op}"),
        };
        writeln!(
            stream,
            "{}",
            json!({"protocol_version":5,"request_id":request["request_id"],"result":result})
        )
        .unwrap();
    }
    calls
}

fn pending_replacement(path: &Path, socket: &Path) -> BindingStateSnapshot {
    let db = Arc::new(SqlitePolicyRepository::open(path).unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    let policy = pap.create_policy("file", &cgroup_policy(AGENT)).unwrap();
    pap.recover_scopes().unwrap();
    let scope = db.list_scopes(10, 0).unwrap().items.pop().unwrap().scope_id;
    let instance = container_instance(POD_UID, 'a');
    let id = db
        .sync_cgroup_instance(&scope, Some(&instance), Some(1))
        .unwrap()
        .pop()
        .unwrap()
        .spec
        .binding_id
        .clone();
    assert_eq!(run(&db, socket, &id), Disposition::Completed);
    let ready = db.get_binding_snapshot(&id).unwrap();
    assert_eq!(ready.binding.status.phase, BindingStatus::Ready);
    assert_eq!(ready.deployments[0].revision.get(), 1);
    assert_eq!(ready.deployments[0].presence, Presence::Present);
    for revision in 2..=3 {
        pap.update_policy(
            &policy.policy_id,
            &format!("update-{revision}"),
            &cgroup_policy(AGENT),
        )
        .unwrap();
        pap.sweep_deleting_scopes().unwrap();
        db.sync_cgroup_instance(&scope, Some(&instance), Some(revision))
            .unwrap();
        if revision == 2 {
            assert!(matches!(run(&db, socket, &id), Disposition::RetryAt { .. }));
            let failed = db.get_binding_snapshot(&id).unwrap();
            assert_eq!(failed.binding.status.phase, BindingStatus::PendingApply);
            assert_eq!(failed.deployments.len(), 2);
            assert_eq!(
                failed.binding.status.error.unwrap().code,
                "AGENTSIGHT_TARGET_IDENTITY_UNAVAILABLE"
            );
        }
    }
    let pending = db.get_binding_snapshot(&id).unwrap();
    assert_eq!(pending.deployments.len(), 2);
    pending
}

fn deployment(snapshot: &BindingStateSnapshot, revision: u32) -> &Deployment {
    snapshot
        .deployments
        .iter()
        .find(|d| d.revision.get() == revision)
        .unwrap()
}

#[test]
fn uncommitted_revision_is_retired_by_id_across_replacement_and_reopen() {
    for (failures, release_busy) in [(0, true), (1, false), (2, false), (2, true)] {
        let dir = private_dir();
        let path = dir.path().join("policy-state.db");
        let socket = dir.path().join("enforcer.sock");
        let listener = UnixListener::bind(&socket).unwrap();
        let peer = std::thread::spawn(move || serve(&listener, failures, release_busy));
        let pending = pending_replacement(&path, &socket);
        let id = pending.binding.spec.binding_id.clone();
        let db = Arc::new(SqlitePolicyRepository::open(&path).unwrap());
        assert_eq!(db.get_binding_snapshot(&id).unwrap(), pending);
        let r1 = &deployment(&pending, 1).target.id;
        let skipped = deployment(&pending, 2);
        assert_eq!(skipped.presence, Presence::Unknown);
        let r2 = &skipped.target.id;
        let result = run(&db, &socket, &id);
        let saved = db.get_binding_snapshot(&id).unwrap();
        assert_eq!(saved.deployments.len(), if failures == 0 { 1 } else { 2 });
        let installed = deployment(&saved, 3);
        assert_eq!(installed.presence, Presence::Present);
        let r3 = &installed.target.id;
        if failures == 0 {
            assert_eq!(result, Disposition::Completed);
            assert_eq!(saved.binding.status.phase, BindingStatus::Ready);
        } else {
            assert!(matches!(result, Disposition::RetryAt { .. }));
            assert_eq!(saved.binding.status.phase, BindingStatus::PendingApply);
            assert!(saved.deployments.contains(skipped));
        }
        drop(db);
        let mut db = Arc::new(SqlitePolicyRepository::open(&path).unwrap());
        assert_eq!(db.get_binding_snapshot(&id).unwrap(), saved);
        let pap = cgroup_pap(&db, POD_UID);
        pap.recover_scopes().unwrap();
        let scope = saved.binding.spec.scope.scope_id.clone();
        let policy = &saved.binding.spec.policy;
        if failures < 2 {
            if failures == 1 {
                db.sync_cgroup_instance(&scope, Some(&container_instance(POD_UID, 'a')), Some(3))
                    .unwrap();
                assert_eq!(run(&db, &socket, &id), Disposition::Completed);
                let retried = db.get_binding_snapshot(&id).unwrap();
                assert_eq!(retried.binding.status.phase, BindingStatus::Ready);
                assert_eq!(retried.deployments, std::slice::from_ref(installed));
            }
            pap.delete_policy_revision(&policy.policy_id, policy.revision)
                .unwrap();
            pap.sweep_deleting_scopes().unwrap();
        } else {
            // Retire the whole Binding before the pending r3 retry.
            let next = db
                .sync_cgroup_instance(&scope, Some(&container_instance(POD_UID, 'b')), Some(3))
                .unwrap()
                .into_iter()
                .find(|b| b.spec.binding_id != id)
                .unwrap();
            let replaced = |instance: &CgroupIdentity| {
                Ok((instance.cgroup_id == 172)
                    .then_some(CgroupRegistration::Observed { root_level: 4 }))
            };
            assert!(matches!(
                run_with(&db, &socket, &id, replaced),
                Disposition::RetryAt { .. }
            ));
            // A failed release must not bring r3 back or let a new client
            // claim ownership of the retired registration after restart.
            drop(pap);
            drop(db);
            db = Arc::new(SqlitePolicyRepository::open(&path).unwrap());
            assert_eq!(
                db.get_binding_snapshot(&id).unwrap().deployments,
                std::slice::from_ref(skipped)
            );
            let result = run_with(&db, &socket, &next.spec.binding_id, replaced);
            if release_busy {
                assert!(matches!(result, Disposition::Failed { error }
                    if error.code == "AGENTSIGHT_REGISTRATION_CONFLICT"));
                let failed = db.get_binding_snapshot(&next.spec.binding_id).unwrap();
                assert_eq!(failed.binding.status.phase, BindingStatus::ApplyFailed);
                assert_eq!(failed.deployments[0].presence, Presence::Unknown);
            } else {
                assert_eq!(result, Disposition::Completed);
            }
        }
        let withdrawal = if failures == 1 {
            run_with(&db, &socket, &id, |_| {
                Err(std::io::ErrorKind::TimedOut.into())
            })
        } else {
            run_with(&db, &socket, &id, |_| Ok(None))
        };
        assert_eq!(withdrawal, Disposition::Completed);
        assert_eq!(db.get_binding(&id), Err(PapError::NotFound));
        assert_eq!(run(&db, &socket, &id), Disposition::Skipped);
        drop(UnixStream::connect(&socket).unwrap());
        assert_trace(&peer.join().unwrap(), failures, release_busy, r1, r2, r3);
    }
}

fn assert_trace(
    calls: &[Value],
    failures: usize,
    release_busy: bool,
    r1: &str,
    r2: &str,
    r3: &str,
) {
    let ids = |name: &str| {
        calls
            .iter()
            .filter(|c| c["command"] == name)
            .map(|c| c["params"]["binding_id"].as_str().unwrap())
            .collect::<Vec<_>>()
    };
    let applied = ids("apply_cgroup_file_policy");
    assert_eq!(&applied[..2], [r1, r3]);
    if failures == 2 && !release_busy {
        assert_eq!(applied.len(), 3);
        assert_ne!(applied[2], r3);
        assert_ne!(applied[2], r1);
    } else {
        assert_eq!(applied.len(), 2);
    }
    assert!(!applied.contains(&r2));
    assert_eq!(ids("detach_cgroup_file_policy"), [r1, r3]);
    let lookups = ids("get_binding");
    assert_eq!(lookups.iter().filter(|id| **id == r2).count(), failures + 1);
    assert_eq!(lookups.len(), failures + 3);
    assert!(lookups.contains(&r1) && lookups.contains(&r3));
    let releases = calls
        .iter()
        .filter(|op| op["command"] == "release_cgroup_target")
        .count();
    // Only the old Binding can release, and only after a verified exit.
    assert_eq!(releases, [1, 0, 1][failures]);
}
