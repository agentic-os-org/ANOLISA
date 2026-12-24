//! Exercise the private enforcer transport with scripted, bounded responses.

mod common;
#[path = "cgroup/session.rs"]
mod session;

use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::sync::mpsc;

use asc_agentsight_client::{AgentSightClient, CGROUP_ROUTE, CgroupClient, CgroupRegistration};
use asc_agentsight_protocol::FILE_PROTECTION_POLICY_MEDIA_TYPE;
use asc_policy_target_contracts::TargetDeploymentClient;
use asc_policy_types::target::{FailureKind, Presence, TargetBindingPlan};
use common::{BOOT_ID, ID7, ID8, Identity, Wire, plan};
use serde_json::{Value, json};
use uuid::Uuid;

const REG: &str = "90000000-0000-4000-8000-000000000001";
const POLICY: &str = "00000000-0000-4000-8000-000000000002";
const POD: &str = "a0000000-0000-4000-8000-000000000003";

fn kubernetes() -> Value {
    json!({"pod_uid":POD,"container_id":format!("containerd://{}","e".repeat(64))})
}

fn target() -> Value {
    json!({"registration_id":REG,"kernel_boot_id":BOOT_ID,
        "additional_attributes":{"kubernetes":kubernetes()},
        "hierarchy":"v1_memory","cgroup_id":u64::MAX.to_string(),
        "root_level":4,"include_descendants":true,"file_view_generation":17})
}

fn directory_target() -> Value {
    let mut flat = target();
    let fields = flat.as_object_mut().unwrap();
    fields.remove("additional_attributes");
    fields.extend(kubernetes().as_object().unwrap().clone());
    flat
}

fn deletion() -> Value {
    json!({"version":1,"topology_mode":"static_at_apply","targets":[{
        "kind":"exact_file","path":"/private","protections":{"delete":true,"ordinary_write":false},"exclusions":[]}]})
}

fn file_plan(revision: u32, policy: &Value, hierarchy: Option<&str>) -> TargetBindingPlan {
    let mut plan = plan(revision);
    let mut doc: Value = serde_json::from_slice(&plan.content).unwrap();
    doc["source"]["policyRevision"] = json!(revision - 6);
    if let Some(hierarchy) = hierarchy {
        doc["schemaVersion"] = json!(3);
        doc["scope"] = json!({"kind":"cgroup","instance":{
            "containerId":kubernetes()["container_id"], "containerName":"agent",
            "podUid":POD,"bootId":BOOT_ID,"hierarchy":hierarchy,"cgroupId":u64::MAX}});
    }
    doc["policy"] =
        json!({"mediaType":FILE_PROTECTION_POLICY_MEDIA_TYPE,"content":policy.to_string()});
    plan.content = serde_json::to_vec(&doc).unwrap();
    plan
}

fn container_plan(revision: u32) -> TargetBindingPlan {
    file_plan(revision, &deletion(), Some("memory_v1"))
}

#[test]
fn unsupported_session_plans_never_fall_back_to_cgroup_or_process() {
    let dir = tempfile::tempdir().unwrap();
    let socket = dir.path().join("enforcer.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    listener.set_nonblocking(true).unwrap();
    let client = CgroupClient::new(socket, |_| panic!("unexpected cgroup resolution"));
    let identity = Identity::default();
    let wire = Wire::new([]);
    let pid = AgentSightClient::with_dependencies(wire.clone(), identity.clone());
    let mut plan = file_plan(7, &deletion(), Some("unified_v2"));
    let mut doc: Value = serde_json::from_slice(&plan.content).unwrap();
    doc["scope"]["kind"] = json!("session");
    doc["schemaVersion"] = json!(4);
    doc["scope"]["sessionId"] = json!("A");
    plan.content = serde_json::to_vec(&doc).unwrap();
    let error = client.prepare_apply(&plan).unwrap_err();
    assert_eq!(error.kind, FailureKind::Rejected);
    assert_eq!(error.code, "AGENTSIGHT_SESSION_UNSUPPORTED");
    assert_eq!(
        pid.prepare_apply(&plan).unwrap_err().code,
        "AGENTSIGHT_UNSUPPORTED_PLAN_SCHEMA"
    );

    for (kind, version, id, code) in [
        ("session", 4, None, "AGENTSIGHT_INVALID_PLAN"),
        ("session", 4, Some(" "), "AGENTSIGHT_INVALID_SESSION_PLAN"),
        ("session", 3, Some("A"), "AGENTSIGHT_INVALID_SESSION_PLAN"),
        ("cgroup", 3, Some("A"), "AGENTSIGHT_INVALID_PLAN"),
        ("cgroup", 4, None, "AGENTSIGHT_INVALID_CGROUP_PLAN"),
    ] {
        doc["scope"]["kind"] = json!(kind);
        doc["schemaVersion"] = json!(version);
        if let Some(id) = id {
            doc["scope"]["sessionId"] = json!(id);
        } else {
            doc["scope"].as_object_mut().unwrap().remove("sessionId");
        }
        plan.content = serde_json::to_vec(&doc).unwrap();
        assert_eq!(client.prepare_apply(&plan).unwrap_err().code, code);
        assert!(pid.prepare_apply(&plan).is_err());
    }
    assert_eq!(identity.0.lock().unwrap().reads, 0);
    assert!(wire.requests().is_empty());
    assert_eq!(
        listener.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock
    );
}

fn caps() -> Value {
    json!({"cgroup":{"delete":true},"hierarchies":["v1_memory","v2_unified"],
        "target_registration":true,"file_resolution":true,"kernel_enforcement":true,
        "include_descendants":true,"enforcer_restart_recovery":true,
        "exact_file_delete_protection":true,"directory_tree_delete_protection":true,
        "directory_tree":false})
}

fn syscall_caps(read: bool, write: bool) -> Value {
    let mut options = caps();
    options["cgroup"] = json!({"read":read,"write":write,"delete":true,
        "coverage_modes":["file_syscalls"]});
    options
}

fn status(id: &str, generation: u32) -> Value {
    json!({"target":target(),"binding_id":id,"policy_id":POLICY,
        "policy_revision":if id==ID7 {"1"} else {"2"},"generation":generation,
        "state":"enforced","policy_committed":true,"coverage_ready":true,
        "audit_ready":false,"gaps":["audit_unavailable"]})
}

fn terminal(state: &str) -> Value {
    let mut s = status(ID7, 1);
    s["state"] = json!(state);
    s["policy_committed"] = json!(false);
    s["coverage_ready"] = json!(false);
    if state == "superseded" {
        s["superseded_by_binding_id"] = json!(ID8);
    }
    s
}

fn ok(response: &str, data: Value) -> Value {
    let mut result = json!({"Ok":{"response":"cgroup","data":{"response":response}}});
    result["Ok"]["data"]["data"] = data;
    result
}

fn error(code: &str) -> Value {
    json!({"Err":{"code":code,"message":"not for status projection"}})
}

fn server(replies: Vec<Value>, run: impl FnOnce(&CgroupClient, &Path)) -> Vec<Value> {
    scripted_server(replies, |client, socket, _| run(client, socket))
}

fn reply(mut stream: UnixStream, id: Uuid, result: &Value) {
    writeln!(
        stream,
        "{}",
        json!({"protocol_version":5,"request_id":id,"result":result})
    )
    .unwrap();
}

fn scripted_server(
    replies: Vec<Value>,
    run: impl FnOnce(&CgroupClient, &Path, mpsc::Receiver<(UnixStream, Uuid)>),
) -> Vec<Value> {
    let dir = tempfile::tempdir().unwrap();
    let socket = dir.path().join("enforcer.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    let (tx, held) = mpsc::channel();
    let thread = std::thread::spawn(move || {
        let mut requests = vec![];
        for result in replies {
            let (stream, _) = listener.accept().unwrap();
            let mut line = String::new();
            BufReader::new(&stream).read_line(&mut line).unwrap();
            let req: Value = serde_json::from_str(&line).unwrap();
            assert_eq!(req["protocol_version"], 5);
            let id = Uuid::parse_str(req["request_id"].as_str().unwrap()).unwrap();
            assert!(!id.is_nil());
            assert_eq!(req["command"]["command"], "cgroup");
            let params = req["command"]["params"].as_object().unwrap();
            assert_eq!(params.len(), 1);
            assert!(params.contains_key("operation"));
            requests.push(req["command"]["params"]["operation"].clone());
            if result == "hold" {
                tx.send((stream, id)).unwrap();
            } else if !result.is_null() {
                let id = if result == json!("wrong_id") || result == json!("uncorrelated_missing") {
                    Uuid::nil()
                } else {
                    id
                };
                let result = if result == "uncorrelated_missing" {
                    error("not_found")
                } else if id.is_nil() {
                    ok("capabilities", caps())
                } else {
                    result
                };
                reply(stream, id, &result);
            }
        }
        requests
    });
    run(
        &CgroupClient::new(&socket, |_| {
            Ok(Some(CgroupRegistration::Observed { root_level: 4 }))
        }),
        &socket,
        held,
    );
    // An unused scripted reply must fail this test instead of blocking accept().
    drop(UnixStream::connect(&socket));
    thread.join().unwrap()
}

#[test]
fn invalid_capability_frames_never_reach_registration() {
    for (case, kind, code) in [
        (
            "oversized",
            FailureKind::Retryable,
            "AGENTSIGHT_INVALID_CGROUP_RESPONSE",
        ),
        (
            "malformed",
            FailureKind::Retryable,
            "AGENTSIGHT_INVALID_CGROUP_RESPONSE",
        ),
        (
            "version",
            FailureKind::Rejected,
            "AGENTSIGHT_UNSUPPORTED_PROTOCOL",
        ),
    ] {
        let calls = scripted_server(vec![json!("hold")], |client, _, held| {
            let failure = std::thread::scope(|scope| {
                let pending = scope.spawn(|| client.prepare_apply(&container_plan(7)));
                let (mut stream, id) = held
                    .recv_timeout(std::time::Duration::from_secs(5))
                    .unwrap();
                let mut frame = json!({
                    "protocol_version": if case == "version" { 6 } else { 5 },
                    "request_id": id,
                    "result": ok("capabilities", caps())
                })
                .to_string();
                if case == "oversized" {
                    // Keep the reply valid JSON so only the frame limit rejects it.
                    frame.push_str(&" ".repeat(1024 * 1024 + 1 - frame.len()));
                } else if case == "malformed" {
                    frame = "invalid JSON".into();
                }
                frame.push('\n');
                stream.write_all(frame.as_bytes()).unwrap();
                drop(stream);
                pending.join().unwrap().unwrap_err()
            });
            assert_eq!(failure.kind, kind, "{case}");
            assert_eq!(failure.code, code, "{case}");
        });
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0]["command"], "get_capabilities");
    }
}

#[test]
fn host_registration_omits_kubernetes_and_rejects_cross_source_receipts() {
    let mut plan = container_plan(7);
    let mut doc: Value = serde_json::from_slice(&plan.content).unwrap();
    let instance = doc["scope"]["instance"].as_object_mut().unwrap();
    for key in ["podUid", "containerId", "containerName"] {
        instance.remove(key);
    }
    plan.content = serde_json::to_vec(&doc).unwrap();
    let mut bare = target();
    bare.as_object_mut()
        .unwrap()
        .remove("additional_attributes");
    let mut receipt = status(ID7, 1);
    receipt["target"] = bare.clone();
    let calls = server(
        vec![
            ok("capabilities", caps()),
            ok("registered", bare.clone()),
            ok("bindings", json!([])),
            ok("binding", receipt),
        ],
        |c, _| {
            let data = c.prepare_apply(&plan).unwrap();
            let report = c.create(&data);
            assert_eq!(report.error, None);
            assert_eq!(report.observations[0].presence, Presence::Present);
        },
    );
    assert_eq!(
        calls[1],
        json!({"command":"register_observed_cgroup_target","params":{
        "kernel_boot_id":BOOT_ID,"hierarchy":"v1_memory","cgroup_id":u64::MAX.to_string(),"root_level":4}})
    );
    for (input, wrong) in [(plan, target()), (container_plan(7), bare)] {
        server(
            vec![ok("capabilities", caps()), ok("registered", wrong)],
            |c, _| {
                let data = c.prepare_apply(&input).unwrap();
                assert_eq!(
                    c.create(&data).error.unwrap().code,
                    "AGENTSIGHT_CGROUP_TARGET_MISMATCH"
                );
            },
        );
    }
}

#[test]
fn both_hierarchies_register_the_observed_instance_and_preserve_the_pid_policy_body() {
    let mut policy: Value = serde_json::from_str(include_str!(
        "../../../fixtures/clients/agentsight/file-protection-v1.json"
    ))
    .unwrap();
    policy["targets"][0]["protections"]["read"] = json!(true);
    let pid = AgentSightClient::with_dependencies(Wire::new([]), Identity::default());
    let prepared = pid.prepare_apply(&file_plan(7, &policy, None)).unwrap();
    let envelope: Value = serde_json::from_slice(&prepared.content).unwrap();
    let bytes: Vec<u8> = serde_json::from_value(envelope["request"].clone()).unwrap();
    let request: Value = serde_json::from_slice(&bytes).unwrap();
    for (local, wire) in [("memory_v1", "v1_memory"), ("unified_v2", "v2_unified")] {
        let mut signed = target();
        signed["hierarchy"] = json!(wire);
        let mut receipt = status(ID7, 1);
        receipt["target"] = signed.clone();
        receipt["coverage_mode"] = json!("file_syscalls");
        let calls = server(
            vec![
                ok("capabilities", syscall_caps(true, true)),
                ok("registered", signed),
                ok("bindings", json!([])),
                ok("binding", receipt),
            ],
            |c, _| {
                let plan = file_plan(7, &policy, Some(local));
                assert!(pid.prepare_apply(&plan).is_err());
                let data = c.prepare_apply(&plan).unwrap();
                assert_eq!(data.target.route, CGROUP_ROUTE);
                assert_eq!(data.target.id, ID7);
                assert!(!String::from_utf8_lossy(&data.target.cleanup).contains("/workspace"));
                let report = c.create(&data);
                assert_eq!(report.error, None);
                assert_eq!(report.observations[0].presence, Presence::Present);
            },
        );
        assert_eq!(calls[0], json!({"command":"get_capabilities"}));
        assert_eq!(
            calls[1],
            json!({"command":"register_observed_cgroup_target","params":{
                "kernel_boot_id":BOOT_ID,"hierarchy":wire,"cgroup_id":u64::MAX.to_string(),
                "additional_attributes":{"kubernetes":kubernetes()},"root_level":4}})
        );
        assert_eq!(calls[2], json!({"command":"list_bindings"}));
        assert_eq!(
            calls[3],
            json!({"command":"apply_cgroup_file_policy","params":{
            "registration_id":REG,"binding_id":ID7,"policy_id":POLICY,"policy_revision":"1",
            "expected_generation":0,"policy_mode":"enforce","file_view_generation":17,
            "coverage_mode":"file_syscalls",
            "file_protection_policy":request["file_protection_policy"]}})
        );
        assert_eq!(calls[3]["params"]["file_protection_policy"], policy);
    }
}

#[test]
fn trusted_directory_retains_the_original_registration_contract() {
    let mut registered = directory_target();
    registered["hierarchy"] = json!("v2_unified");
    let mut receipt = status(ID7, 1);
    receipt["target"] = registered.clone();
    let calls = server(
        vec![
            ok("capabilities", caps()),
            ok("registered", registered),
            ok("bindings", json!([])),
            ok("binding", receipt),
        ],
        |_, path| {
            let client = CgroupClient::new(path, |_| Ok(Some(CgroupRegistration::Directory)));
            let data = client
                .prepare_apply(&file_plan(7, &deletion(), Some("unified_v2")))
                .unwrap();
            assert_eq!(client.create(&data).error, None);
        },
    );
    assert_eq!(
        calls[1],
        json!({"command":"register_cgroup_target","params":{
        "kernel_boot_id":BOOT_ID,"hierarchy":"v2_unified","cgroup_id":u64::MAX.to_string()}})
    );
}

#[test]
fn observed_registration_requires_exact_depth_and_never_downgrades() {
    let mut wrong = target();
    wrong["root_level"] = json!(3);
    let mut ambiguous = directory_target();
    ambiguous["additional_attributes"] = target()["additional_attributes"].clone();
    let mut incomplete = target();
    incomplete["additional_attributes"]["kubernetes"]
        .as_object_mut()
        .unwrap()
        .remove("pod_uid");
    for (reply, code) in [
        (ok("registered", wrong), "AGENTSIGHT_CGROUP_TARGET_MISMATCH"),
        (
            ok("registered", directory_target()),
            "AGENTSIGHT_CGROUP_TARGET_MISMATCH",
        ),
        (
            ok("registered", ambiguous),
            "AGENTSIGHT_INVALID_CGROUP_RESPONSE",
        ),
        (
            ok("registered", incomplete),
            "AGENTSIGHT_INVALID_CGROUP_RESPONSE",
        ),
        (
            error("invalid_request"),
            "AGENTSIGHT_OBSERVED_REGISTRATION_REJECTED",
        ),
    ] {
        let calls = server(vec![ok("capabilities", caps()), reply], |c, _| {
            let data = c.prepare_apply(&container_plan(7)).unwrap();
            let outcome = c.create(&data);
            assert_eq!(outcome.error.unwrap().code, code);
            assert_eq!(outcome.observations[0].presence, Presence::Unknown);
        });
        assert_eq!(calls[1]["command"], "register_observed_cgroup_target");
    }
}

#[test]
fn registration_conflict_after_a_failed_first_apply_never_authorizes_release() {
    let (next, _) = replacement(52, ID8);
    let calls = server(
        vec![
            ok("capabilities", caps()),
            ok("registered", target()),
            ok("bindings", json!([])),
            error("file_view_unavailable"),
            error("registration_conflict"),
            ok("capabilities", caps()),
            error("registration_conflict"),
        ],
        |client, socket| {
            let data = client.prepare_apply(&container_plan(7)).unwrap();
            assert_eq!(
                client.create(&data).error.unwrap().code,
                "AGENTSIGHT_FILE_VIEW_UNAVAILABLE"
            );
            let restarted = CgroupClient::new(socket, |instance| {
                Ok((instance.cgroup_id == 52)
                    .then_some(CgroupRegistration::Observed { root_level: 4 }))
            });
            let same = client.create(&data);
            let successor = restarted.create(&restarted.prepare_apply(&next).unwrap());
            for report in [same, successor] {
                let error = report.error.unwrap();
                assert_eq!(error.code, "AGENTSIGHT_REGISTRATION_CONFLICT");
                assert_eq!(error.kind, FailureKind::Rejected);
                assert_eq!(report.observations[0].presence, Presence::Unknown);
            }
        },
    );
    assert_eq!(calls[1], calls[4]);
    assert_eq!(calls[6]["command"], "register_observed_cgroup_target");
    assert_eq!(calls[6]["params"]["cgroup_id"], "52");
    assert!(
        calls
            .iter()
            .all(|op| op["command"] != "release_cgroup_target")
    );
}

fn replacement(root: u64, registration: &str) -> (TargetBindingPlan, Value) {
    let mut plan = container_plan(7);
    let mut doc: Value = serde_json::from_slice(&plan.content).unwrap();
    let container = format!("containerd://{root:064x}");
    doc["source"]["bindingId"] = json!(format!("10000000-0000-4000-8000-{root:012}"));
    doc["scope"]["instance"]["containerId"] = json!(container);
    doc["scope"]["instance"]["cgroupId"] = json!(root);
    plan.content = serde_json::to_vec(&doc).unwrap();
    let mut signed = target();
    signed["registration_id"] = json!(registration);
    signed["cgroup_id"] = json!(root.to_string());
    signed["additional_attributes"]["kubernetes"]["container_id"] = json!(container);
    (plan, signed)
}

#[test]
fn late_registration_can_only_release_its_own_retired_instance() {
    use std::sync::atomic::{AtomicU64, Ordering};

    static CURRENT: AtomicU64 = AtomicU64::new(51);
    const A: &str = "90000000-0000-4000-8000-000000000051";
    let (plan_a, a) = replacement(51, A);
    let calls = scripted_server(
        vec![
            ok("capabilities", caps()),
            json!("hold"),
            ok("capabilities", caps()),
            ok("registered", target()),
            ok("bindings", json!([])),
            ok("binding", status(ID7, 1)),
            ok("bindings", json!([status(ID7, 1)])),
            ok("released", json!({"registration_id":A})),
        ],
        |_, socket, held| {
            let client = CgroupClient::new(socket, |instance| {
                Ok((instance.cgroup_id == CURRENT.load(Ordering::SeqCst))
                    .then_some(CgroupRegistration::Observed { root_level: 4 }))
            });
            let old = client.prepare_apply(&plan_a).unwrap();
            std::thread::scope(|scope| {
                let pending = scope.spawn(|| client.create(&old));
                let (stream, id) = held
                    .recv_timeout(std::time::Duration::from_secs(5))
                    .unwrap();
                CURRENT.store(u64::MAX, Ordering::SeqCst);
                let current = client.prepare_apply(&container_plan(7)).unwrap();
                assert_eq!(client.create(&current).error, None);
                reply(stream, id, &ok("registered", a));
                assert_eq!(
                    pending.join().unwrap().error.unwrap().code,
                    "AGENTSIGHT_CGROUP_IDENTITY_CHANGED"
                );
            });
        },
    );
    assert_eq!(calls[5]["command"], "apply_cgroup_file_policy");
    assert_eq!(calls[5]["params"]["registration_id"], REG);
    assert_eq!(
        calls[7],
        json!({"command":"release_cgroup_target","params":{"registration_id":A}})
    );
}

#[test]
fn concurrent_replay_uses_its_own_verified_registration() {
    use std::sync::atomic::{AtomicBool, Ordering};

    static UNCERTAIN: AtomicBool = AtomicBool::new(false);
    for (id, uncertain, expected) in [
        (REG, false, None),
        (ID8, false, None),
        (ID8, true, Some("AGENTSIGHT_CGROUP_IDENTITY_UNAVAILABLE")),
    ] {
        UNCERTAIN.store(false, Ordering::SeqCst);
        let mut script = vec![
            ok("capabilities", caps()),
            json!("hold"),
            ok("registered", target()),
            ok("bindings", json!([])),
            error("file_view_unavailable"),
            ok("bindings", json!([])),
        ];
        if expected.is_none() {
            let mut applied = status(ID7, 1);
            applied["target"]["registration_id"] = json!(id);
            script.push(ok("binding", applied));
        }
        let calls = scripted_server(script, |_, socket, held| {
            let client = || {
                CgroupClient::new(socket, |_| {
                    if UNCERTAIN.load(Ordering::SeqCst) {
                        return Err(std::io::ErrorKind::TimedOut.into());
                    }
                    Ok(Some(CgroupRegistration::Observed { root_level: 4 }))
                })
            };
            let data = client().prepare_apply(&container_plan(7)).unwrap();
            let result = std::thread::scope(|scope| {
                let pending = scope.spawn(|| client().create(&data));
                let (stream, request) = held
                    .recv_timeout(std::time::Duration::from_secs(5))
                    .unwrap();
                let refused = client().create(&data);
                assert_eq!(refused.observations[0].presence, Presence::Unknown);
                UNCERTAIN.store(uncertain, Ordering::SeqCst);
                let mut late = target();
                late["registration_id"] = json!(id);
                reply(stream, request, &ok("registered", late));
                pending.join().unwrap()
            });
            assert_eq!(result.error.as_ref().map(|err| err.code.as_str()), expected);
            if let Some(error) = result.error {
                assert_eq!(error.kind, FailureKind::Retryable);
            }
        });
        assert_eq!(calls[1], calls[2]);
        assert_eq!(calls[4]["params"]["registration_id"], REG);
        if expected.is_none() {
            assert_eq!(calls[6]["params"]["registration_id"], id);
        }
        assert!(
            calls
                .iter()
                .all(|op| op["command"] != "release_cgroup_target")
        );
    }
}

#[test]
fn replay_ignores_legacy_files_and_uses_the_fresh_registration_id() {
    let mut current = target();
    current["registration_id"] = json!(ID8);
    let mut applied = status(ID7, 1);
    applied["target"] = current.clone();
    let calls = server(
        vec![
            ok("capabilities", caps()),
            ok("registered", target()),
            ok("bindings", json!([])),
            error("file_view_unavailable"),
            ok("registered", current.clone()),
            ok("bindings", json!([])),
            ok("binding", applied.clone()),
            ok("registered", current),
            ok("bindings", json!([applied])),
        ],
        |client, socket| {
            let dir = socket.parent().unwrap();
            let legacy = dir.join("cgroup-registration.json");
            let data = client.prepare_apply(&container_plan(7)).unwrap();
            assert_eq!(
                client.create(&data).error.unwrap().code,
                "AGENTSIGHT_FILE_VIEW_UNAVAILABLE"
            );
            assert!(!legacy.exists());
            let other = dir.join("other");
            std::fs::write(&other, b"untouched").unwrap();
            std::os::unix::fs::symlink(&other, &legacy).unwrap();
            assert_eq!(client.create(&data).error, None);
            assert_eq!(client.create(&data).error, None);
            assert!(legacy.is_symlink());
            assert_eq!(std::fs::read(other).unwrap(), b"untouched");
        },
    );
    assert_eq!(calls[1]["command"], "register_observed_cgroup_target");
    assert_eq!(
        calls[1]["params"]["additional_attributes"]["kubernetes"],
        kubernetes()
    );
    assert_eq!(calls[1], calls[4]);
    assert_eq!(calls[1], calls[7]);
    assert_eq!(calls[3]["params"]["registration_id"], REG);
    assert_eq!(calls[6]["params"]["registration_id"], ID8);
    assert_eq!(calls[8]["command"], "list_bindings");
}

#[test]
fn late_replacement_prevents_apply_or_ready() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    static CURRENT_CHECKS: AtomicUsize = AtomicUsize::new(0);
    for checks in [2, 3] {
        CURRENT_CHECKS.store(checks, Ordering::SeqCst);
        let mut replies = vec![
            ok("capabilities", caps()),
            ok("registered", target()),
            ok("bindings", json!([])),
        ];
        if checks == 3 {
            replies.push(ok("binding", status(ID7, 1)));
        } else {
            replies.push(ok("released", json!({"registration_id":REG})));
        }
        let calls = server(replies, |_, path| {
            let client = CgroupClient::new(path, |_| {
                Ok((CURRENT_CHECKS.fetch_sub(1, Ordering::SeqCst) > 0)
                    .then_some(CgroupRegistration::Observed { root_level: 4 }))
            });
            let data = client.prepare_apply(&container_plan(7)).unwrap();
            let outcome = client.create(&data);
            assert_eq!(
                outcome.error.unwrap().code,
                "AGENTSIGHT_CGROUP_IDENTITY_CHANGED"
            );
            assert_eq!(outcome.observations[0].presence, Presence::Unknown);
        });
        if checks == 2 {
            assert_eq!(
                calls[3],
                json!({"command":"release_cgroup_target","params":{"registration_id":REG}})
            );
        }
    }
}

#[test]
fn enforcer_staleness_releases_only_an_unused_registration() {
    let calls = server(
        vec![
            ok("capabilities", caps()),
            ok("registered", target()),
            ok("bindings", json!([])),
            error("target_stale"),
            ok("released", json!({"registration_id":REG})),
        ],
        |client, _| {
            let prepared = client.prepare_apply(&container_plan(7)).unwrap();
            let report = client.create(&prepared);
            assert_eq!(report.error.unwrap().code, "AGENTSIGHT_TARGET_STALE");
            assert_eq!(report.observations[0].presence, Presence::Unknown);
        },
    );
    assert_eq!(
        calls[4],
        json!({"command":"release_cgroup_target","params":{"registration_id":REG}})
    );
}

#[test]
fn ordinary_file_rules_use_one_explicit_mode_for_the_whole_revision() {
    for kind in ["exact_file", "directory_tree"] {
        for mask in 1_u8..8 {
            let (read, write, delete) = (mask & 1 != 0, mask & 2 != 0, mask & 4 != 0);
            let mut policy = deletion();
            policy["targets"][0]["kind"] = json!(kind);
            policy["targets"][0]["protections"] =
                json!({"read":read,"ordinary_write":write,"delete":delete});
            let mut receipt = status(ID7, 1);
            if read || write {
                receipt["coverage_mode"] = json!("file_syscalls");
                receipt["audit_ready"] = json!(true);
                receipt["gaps"] = json!(["existing_memory_mappings_outside_scope"]);
            }
            let calls = server(
                vec![
                    ok("capabilities", syscall_caps(read, write)),
                    ok("registered", target()),
                    ok("bindings", json!([])),
                    ok("binding", receipt.clone()),
                    ok("registered", target()),
                    ok("bindings", json!([receipt])),
                ],
                |c, _| {
                    let plan = file_plan(7, &policy, Some("memory_v1"));
                    let prepared = c.prepare_apply(&plan).unwrap();
                    assert_eq!(c.create(&prepared).error, None);
                    assert_eq!(c.create(&prepared).error, None);
                },
            );
            let apply = &calls[3]["params"];
            assert_eq!(
                apply["coverage_mode"].as_str(),
                (read || write).then_some("file_syscalls")
            );
            let rule = &apply["file_protection_policy"]["targets"][0];
            assert_eq!(rule["kind"], kind);
            assert_eq!(rule["protections"]["read"].as_bool().unwrap_or(false), read);
            assert_eq!(rule["protections"]["ordinary_write"], write);
            assert_eq!(rule["protections"]["delete"], delete);
            assert_eq!(calls.last().unwrap()["command"], "list_bindings");
        }
    }
}

#[test]
fn syscall_receipts_must_match_on_apply_recovery_and_withdrawal() {
    let mut policy = deletion();
    policy["targets"][0]["protections"]["read"] = json!(true);
    let mut full = status(ID7, 1);
    full["target"]["hierarchy"] = json!("v2_unified");
    let calls = server(
        vec![
            ok("capabilities", syscall_caps(true, false)),
            ok("registered", full["target"].clone()),
            ok("bindings", json!([])),
            ok("binding", full.clone()),
            ok("registered", full["target"].clone()),
            ok("bindings", json!([full])),
            ok("binding", full),
        ],
        |c, _| {
            let data = c
                .prepare_apply(&file_plan(7, &policy, Some("unified_v2")))
                .unwrap();
            for report in [c.create(&data), c.create(&data), c.delete(&[data.target])] {
                assert_eq!(
                    report.error.unwrap().code,
                    "AGENTSIGHT_APPLY_RESPONSE_MISMATCH"
                );
                assert_eq!(report.observations[0].presence, Presence::Unknown);
            }
        },
    );
    assert_eq!(calls.last().unwrap()["command"], "get_binding");
}

#[test]
fn refuses_a_mixed_or_unsupported_policy_before_any_registration() {
    // An observed v1-only enforcer must never receive a v2 ID as v1.
    let mut v1 = caps();
    v1["hierarchies"] = json!(["v1_memory"]);
    let calls = server(vec![ok("capabilities", v1)], |client, _| {
        let plan = file_plan(7, &deletion(), Some("unified_v2"));
        let error = client.prepare_apply(&plan).unwrap_err();
        assert_eq!(error.code, "AGENTSIGHT_CGROUP_UNSUPPORTED_ENVIRONMENT");
        assert_eq!(error.kind, FailureKind::Rejected);
    });
    assert_eq!(calls, [json!({"command":"get_capabilities"})]);

    let mut mixed = deletion();
    mixed["targets"][0]["protections"]["read"] = json!(true);
    mixed["targets"][0]["protections"]["ordinary_write"] = json!(true);
    let mut legacy = caps();
    legacy["file_syscall_read_protection"] = json!(true);
    legacy["file_syscall_write_protection"] = json!(true);
    let mut wrong_mode = syscall_caps(true, true);
    wrong_mode["cgroup"]["coverage_modes"] = json!(["full"]);
    let mut missing_mode = syscall_caps(true, true);
    missing_mode["cgroup"]
        .as_object_mut()
        .unwrap()
        .remove("coverage_modes");
    let mut disabled_delete = syscall_caps(true, true);
    disabled_delete["cgroup"]["delete"] = json!(false);
    let mut missing_delete = syscall_caps(true, true);
    missing_delete["exact_file_delete_protection"] = json!(false);
    for (options, code) in [
        (legacy, "AGENTSIGHT_FILE_READ_PROTECTION_UNAVAILABLE"),
        (wrong_mode, "AGENTSIGHT_FILE_SYSCALLS_UNAVAILABLE"),
        (missing_mode, "AGENTSIGHT_FILE_SYSCALLS_UNAVAILABLE"),
        (disabled_delete, "AGENTSIGHT_DELETE_PROTECTION_UNAVAILABLE"),
        (missing_delete, "AGENTSIGHT_DELETE_PROTECTION_UNAVAILABLE"),
    ] {
        server(vec![ok("capabilities", options)], |c, _| {
            let plan = file_plan(7, &mixed, Some("memory_v1"));
            assert_eq!(c.prepare_apply(&plan).unwrap_err().code, code);
        });
    }
    for (op, code) in [
        ("read", "AGENTSIGHT_FILE_READ_PROTECTION_UNAVAILABLE"),
        (
            "ordinary_write",
            "AGENTSIGHT_ORDINARY_WRITE_PROTECTION_UNAVAILABLE",
        ),
    ] {
        let mut mixed = deletion();
        mixed["targets"][0]["protections"][op] = json!(true);
        server(vec![ok("capabilities", caps())], |c, _| {
            let error = c
                .prepare_apply(&file_plan(7, &mixed, Some("memory_v1")))
                .unwrap_err();
            assert_eq!(error.code, code);
            assert_eq!(error.kind, FailureKind::Rejected);
        });
    }
    for flag in [
        "kernel_enforcement",
        "file_resolution",
        "enforcer_restart_recovery",
        "target_registration",
        "include_descendants",
        "exact_file_delete_protection",
    ] {
        let mut limited = caps();
        limited[flag] = json!(false);
        server(vec![ok("capabilities", limited)], |c, _| {
            assert_eq!(
                c.prepare_apply(&container_plan(7)).unwrap_err().kind,
                FailureKind::Rejected
            );
        });
    }
}

#[test]
fn replay_fences_endpoint_instance_and_payload_before_mutations() {
    server(vec![ok("capabilities", caps())], |c, path| {
        let mut data = c.prepare_apply(&container_plan(7)).unwrap();
        assert_eq!(
            CgroupClient::new(path, |_| Ok(None))
                .create(&data)
                .error
                .unwrap()
                .code,
            "AGENTSIGHT_CGROUP_IDENTITY_CHANGED"
        );
        assert_eq!(
            CgroupClient::new(path.with_extension("other"), |_| Ok(Some(
                CgroupRegistration::Directory
            )))
            .delete(&[data.target.clone()])
            .error
            .unwrap()
            .code,
            "AGENTSIGHT_ENDPOINT_MISMATCH"
        );
        let mut changed = data.clone();
        let mut key: Value = serde_json::from_slice(&changed.target.cleanup).unwrap();
        assert!(key.get("coverageMode").is_none());
        key["coverageMode"] = json!("file_syscalls");
        changed.target.cleanup = serde_json::to_vec(&key).unwrap();
        assert_eq!(
            c.create(&changed).error.unwrap().code,
            "AGENTSIGHT_INVALID_PREPARED"
        );
        data.content.push(b' ');
        assert_eq!(
            c.create(&data).error.unwrap().code,
            "AGENTSIGHT_INVALID_PREPARED"
        );
    });
    let mut wrong = target();
    wrong["additional_attributes"]["kubernetes"]["container_id"] =
        json!(format!("containerd://{}", "f".repeat(64)));
    server(
        vec![ok("capabilities", caps()), ok("registered", wrong)],
        |c, _| {
            let p = c.prepare_apply(&container_plan(7)).unwrap();
            assert_eq!(
                c.create(&p).error.unwrap().code,
                "AGENTSIGHT_CGROUP_TARGET_MISMATCH"
            );
        },
    );
}

#[test]
fn only_a_correlated_complete_enforcement_receipt_can_mark_a_binding_ready() {
    server(vec![json!("wrong_id")], |c, _| {
        assert_eq!(
            c.prepare_apply(&container_plan(7)).unwrap_err().code,
            "AGENTSIGHT_CGROUP_REQUEST_MISMATCH"
        );
    });
    for (field, value) in [
        ("state", json!("committed_partial")),
        ("state", json!("degraded")),
        ("policy_committed", json!(false)),
        ("coverage_ready", json!(false)),
        ("generation", json!(9)),
        ("policy_revision", json!("23")),
        ("coverage_mode", json!("file_syscalls")),
        ("binding_id", json!(ID8)),
        ("target", directory_target()),
    ] {
        let mut receipt = status(ID7, 1);
        receipt[field] = value;
        server(
            vec![
                ok("capabilities", caps()),
                ok("registered", target()),
                ok("bindings", json!([])),
                ok("binding", receipt),
            ],
            |c, _| {
                let p = c.prepare_apply(&container_plan(7)).unwrap();
                let report = c.create(&p);
                assert!(report.error.is_some());
                assert_eq!(report.observations[0].presence, Presence::Unknown);
            },
        );
    }
}

#[test]
fn replacement_uses_the_active_generation_and_checks_precise_retirement() {
    for (successor, generation) in [(ID8, 1), (POD, 1), (ID8, 2)] {
        let valid = successor == ID8 && generation == 1;
        let mut prior = terminal("superseded");
        prior["superseded_by_binding_id"] = json!(successor);
        let mut script = vec![
            ok("capabilities", caps()),
            ok("capabilities", caps()),
            ok("registered", target()),
            ok("bindings", json!([status(ID7, generation)])),
            ok("binding", status(ID8, generation + 1)),
            ok("binding", prior),
        ];
        if valid {
            script.push(ok("detached", terminal("detached")));
        }
        let calls = server(script, |c, _| {
            let a = c.prepare_apply(&container_plan(7)).unwrap();
            let b = c.prepare_apply(&container_plan(8)).unwrap();
            let report = c.update(&[a.target], &b);
            if valid {
                assert!(report.error.is_none());
                assert!(
                    report
                        .observations
                        .iter()
                        .any(|o| o.target.id == ID7 && o.presence == Presence::Absent)
                );
                assert!(
                    report
                        .observations
                        .iter()
                        .any(|o| o.target.id == ID8 && o.presence == Presence::Present)
                );
            } else {
                assert_eq!(report.observations[0].presence, Presence::Unknown);
                assert_eq!(
                    report.error.unwrap().code,
                    "AGENTSIGHT_PRIOR_BINDING_UNCONFIRMED"
                );
            }
        });
        assert_eq!(calls[4]["command"], "apply_cgroup_file_policy");
        assert_eq!(calls[4]["params"]["binding_id"], ID8);
        assert_eq!(calls[4]["params"]["expected_generation"], generation);
        assert_eq!(
            calls[5],
            json!({"command":"get_binding","params":{"binding_id":ID7}})
        );
        if valid {
            assert_eq!(
                calls[6],
                json!({"command":"detach_cgroup_file_policy","params":{
                    "binding_id":ID7,"registration_id":REG,"expected_generation":1
                }})
            );
        }
    }
}

#[test]
fn partial_retirement_replays_only_the_remaining_predecessor() {
    const ID9: &str = "d24ae5a9-e2c8-50ca-ba90-bd5b69cbaaf7";
    let first = terminal("superseded");
    let mut middle = status(ID8, 2);
    let before = json!([first, middle]);
    middle["state"] = json!("superseded");
    middle["superseded_by_binding_id"] = json!(ID9);
    middle["policy_committed"] = json!(false);
    middle["coverage_ready"] = json!(false);
    let mut detached = middle.clone();
    detached["state"] = json!("detached");
    let mut latest = status(ID9, 3);
    latest["policy_revision"] = json!("3");
    let calls = server(
        vec![
            ok("capabilities", caps()),
            ok("capabilities", caps()),
            ok("capabilities", caps()),
            ok("registered", target()),
            ok("bindings", before),
            ok("binding", latest.clone()),
            ok("binding", first.clone()),
            error("busy"),
            ok("binding", middle),
            ok("detached", detached.clone()),
            ok("registered", target()),
            ok("bindings", json!([first, detached, latest])),
            ok("binding", first),
            ok("detached", terminal("detached")),
        ],
        |client, _| {
            let a = client.prepare_apply(&container_plan(7)).unwrap().target;
            let b = client.prepare_apply(&container_plan(8)).unwrap().target;
            let c = client.prepare_apply(&container_plan(9)).unwrap();
            let report = client.update(&[a.clone(), b], &c);
            assert_eq!(report.error.unwrap().code, "AGENTSIGHT_BUSY");
            assert_eq!(report.observations[0].presence, Presence::Unknown);
            assert_eq!(report.observations[1].presence, Presence::Absent);
            assert_eq!(report.observations[2].presence, Presence::Present);
            assert!(client.update(&[a], &c).error.is_none());
        },
    );
    let ids: Vec<_> = calls
        .iter()
        .filter(|c| c["command"] == "detach_cgroup_file_policy")
        .map(|c| c["params"]["binding_id"].as_str().unwrap())
        .collect();
    assert_eq!(ids, [ID7, ID8, ID7]);
    assert_eq!(
        calls
            .iter()
            .filter(|c| c["command"] == "apply_cgroup_file_policy")
            .count(),
        1
    );
}

#[test]
fn a_refused_replacement_keeps_the_prior_binding_and_an_uncertain_one_is_reconciled() {
    for (response, retry) in [
        (error("file_view_unavailable"), false),
        (error("target_stale"), false),
        (error("commit_indeterminate"), true),
        (Value::Null, true),
    ] {
        let mut script = vec![
            ok("capabilities", caps()),
            ok("capabilities", caps()),
            ok("registered", target()),
            ok("bindings", json!([status(ID7, 1)])),
            response,
        ];
        if retry {
            script.extend([
                ok("registered", target()),
                ok("bindings", json!([terminal("superseded"), status(ID8, 2)])),
                ok("binding", terminal("superseded")),
                ok("detached", terminal("detached")),
            ]);
        }
        let calls = server(script, |c, _| {
            let a = c.prepare_apply(&container_plan(7)).unwrap();
            let b = c.prepare_apply(&container_plan(8)).unwrap();
            let report = c.update(std::slice::from_ref(&a.target), &b);
            let err = report.error.unwrap();
            assert!(!err.code.contains("not for status"));
            assert_eq!(report.observations.len(), 1);
            assert_eq!(report.observations[0].target, b.target);
            assert_eq!(report.observations[0].presence, Presence::Unknown);
            if retry {
                assert_eq!(err.kind, FailureKind::Retryable);
                assert!(c.update(&[a.target], &b).error.is_none());
            }
        });
        assert_eq!(
            calls
                .iter()
                .filter(|r| r["command"] == "apply_cgroup_file_policy")
                .count(),
            1
        );
        let detached: Vec<_> = calls
            .iter()
            .filter(|r| r["command"] == "detach_cgroup_file_policy")
            .map(|r| r["params"]["binding_id"].as_str().unwrap())
            .collect();
        assert_eq!(detached, if retry { vec![ID7] } else { vec![] });
    }
}

#[test]
fn does_not_take_over_another_binding_or_replay_a_terminal_version() {
    for item in [status(ID7, 1), terminal("detached")] {
        let terminal = item["state"] == "detached";
        let calls = server(
            vec![
                ok("capabilities", caps()),
                ok("registered", target()),
                ok("bindings", json!([item])),
            ],
            |c, _| {
                let data = c
                    .prepare_apply(&container_plan(if terminal { 7 } else { 8 }))
                    .unwrap();
                let report = c.create(&data);
                assert!(report.error.is_some());
                if !terminal {
                    assert_eq!(
                        report.error.unwrap().code,
                        "AGENTSIGHT_CGROUP_BINDING_CONFLICT"
                    );
                    assert_eq!(report.observations[0].presence, Presence::Unknown);
                }
            },
        );
        assert_eq!(calls.last().unwrap()["command"], "list_bindings");
    }
}

#[test]
fn detach_is_versioned_and_release_requires_a_retired_container() {
    for retired in [false, true] {
        let mut script = vec![
            ok("capabilities", caps()),
            ok("binding", status(ID7, 1)),
            ok("detached", terminal("detached")),
        ];
        if retired {
            script.push(ok("bindings", json!([terminal("detached")])));
            script.push(ok("released", json!({"registration_id":REG})));
        } else {
            script.extend([
                ok("capabilities", caps()),
                ok("registered", target()),
                ok("bindings", json!([terminal("detached")])),
                ok("binding", status(ID8, 2)),
            ]);
        }
        let calls = server(script, |c, path| {
            let p = c.prepare_apply(&container_plan(7)).unwrap();
            let ended = CgroupClient::new(path, |_| Ok(None));
            let cleanup = if retired { &ended } else { c };
            let report = cleanup.delete(&[p.target]);
            assert!(report.error.is_none());
            assert_eq!(report.observations[0].presence, Presence::Absent);
            if !retired {
                let p = c.prepare_apply(&container_plan(8)).unwrap();
                assert!(c.create(&p).error.is_none());
            }
        });
        assert_eq!(
            calls[2],
            json!({"command":"detach_cgroup_file_policy","params":{"registration_id":REG,"binding_id":ID7,"expected_generation":1}})
        );
        if retired {
            assert_eq!(
                calls[4],
                json!({"command":"release_cgroup_target","params":{"registration_id":REG}})
            );
        } else {
            assert_eq!(calls[6]["params"]["expected_generation"], 1);
        }
    }
}

#[test]
fn replayed_detach_cannot_release_an_active_or_unverified_registration() {
    let mut foreign = terminal("detached");
    foreign["target"]["cgroup_id"] = json!("55");
    for snapshot in [
        ok("bindings", json!([terminal("detached"), status(ID8, 2)])),
        ok("bindings", json!([foreign])),
        error("not_found"),
        Value::Null,
    ] {
        let calls = server(
            vec![
                ok("capabilities", caps()),
                ok("binding", terminal("detached")),
                ok("detached", terminal("detached")),
                snapshot,
                ok("capabilities", caps()),
            ],
            |client, socket| {
                let old = client.prepare_apply(&container_plan(7)).unwrap();
                let retired = CgroupClient::new(socket, |_| Ok(None));
                let result = retired.delete(&[old.target]);
                assert!(result.error.is_none());
                assert_eq!(result.observations[0].presence, Presence::Absent);
                client.prepare_apply(&container_plan(8)).unwrap();
            },
        );
        assert_eq!(calls[3]["command"], "list_bindings");
        assert_eq!(calls[4]["command"], "get_capabilities");
    }
}

#[test]
fn only_correlated_lookup_or_detach_not_found_confirms_absence_on_repeated_delete() {
    let mut replies = vec![ok("capabilities", caps())];
    let failures = [
        error("invalid_frame"),
        error("generation_conflict"),
        error("internal_error"),
        error("target_identity_unavailable"),
        error("target_stale"),
        error("binding_not_found"),
        Value::Null,
        json!("uncorrelated_missing"),
        ok("binding", status(ID8, 2)),
        ok("released", json!({"registration_id":REG})),
        ok("detached", terminal("detached")),
    ];
    let count = failures.len();
    replies.extend(failures);
    replies.extend([
        ok("binding", status(ID7, 1)),
        error("generation_conflict"),
        ok("binding", status(ID7, 1)),
        error("not_found"),
        error("not_found"),
        error("not_found"),
    ]);
    let calls = server(replies, |client, _| {
        let target = client.prepare_apply(&container_plan(7)).unwrap().target;
        for attempt in 0..count + 4 {
            let report = client.delete(std::slice::from_ref(&target));
            assert_eq!(report.observations[0].target, target);
            if attempt <= count {
                assert!(report.error.is_some());
                assert_eq!(report.observations[0].presence, Presence::Unknown);
            } else {
                assert!(report.error.is_none());
                assert_eq!(report.observations[0].presence, Presence::Absent);
            }
        }
    });
    for (i, op) in calls[1..].iter().enumerate() {
        if i == count + 1 || i == count + 3 {
            assert_eq!(
                *op,
                json!({"command":"detach_cgroup_file_policy","params":{
                    "registration_id":REG,"binding_id":ID7,"expected_generation":1
                }})
            );
        } else {
            assert_eq!(
                *op,
                json!({"command":"get_binding","params":{"binding_id":ID7}})
            );
        }
    }
}

#[test]
fn failed_detach_does_not_hide_other_receipts_or_accept_a_newer_generation() {
    let mut detached = status(ID8, 2);
    detached["state"] = json!("detached");
    detached["policy_committed"] = json!(false);
    detached["coverage_ready"] = json!(false);
    let mut wrong = terminal("detached");
    wrong["generation"] = json!(2);
    let calls = server(
        vec![
            ok("capabilities", caps()),
            ok("capabilities", caps()),
            ok("binding", terminal("superseded")),
            ok("detached", wrong),
            ok("binding", status(ID8, 2)),
            ok("detached", detached),
            ok("binding", terminal("detached")),
            ok("detached", terminal("detached")),
        ],
        |client, _| {
            let a = client.prepare_apply(&container_plan(7)).unwrap().target;
            let b = client.prepare_apply(&container_plan(8)).unwrap().target;
            let report = client.delete(&[a.clone(), b]);
            assert_eq!(
                report.error.unwrap().code,
                "AGENTSIGHT_APPLY_RESPONSE_MISMATCH"
            );
            assert_eq!(report.observations[0].presence, Presence::Unknown);
            assert_eq!(report.observations[1].presence, Presence::Absent);
            let replay = client.delete(&[a]);
            assert!(replay.error.is_none());
            assert_eq!(replay.observations[0].presence, Presence::Absent);
        },
    );
    let ids: Vec<_> = calls
        .iter()
        .filter(|c| c["command"] == "detach_cgroup_file_policy")
        .map(|c| c["params"]["binding_id"].as_str().unwrap())
        .collect();
    assert_eq!(ids, [ID7, ID8, ID7]);
}

#[test]
fn registration_refusals_retain_the_deployment_on_every_attempt() {
    server(
        vec![
            ok("capabilities", caps()),
            error("target_identity_unavailable"),
            error("target_identity_unavailable"),
            error("target_stale"),
            error("not_found"),
            ok("registered", target()),
            ok("bindings", json!([])),
            error("target_identity_unavailable"),
        ],
        |c, _| {
            let p = c.prepare_apply(&container_plan(7)).unwrap();
            let rejected = c.create(&p);
            let err = rejected.error.unwrap();
            assert_eq!(err.code, "AGENTSIGHT_TARGET_IDENTITY_UNAVAILABLE");
            assert_eq!(err.kind, FailureKind::Retryable);
            assert_eq!(rejected.observations[0].presence, Presence::Unknown);
            let uncertain = c.update(&[], &p);
            assert_eq!(uncertain.observations[0].presence, Presence::Unknown);
            let stale = c.create(&p).error.unwrap();
            assert_eq!(stale.code, "AGENTSIGHT_TARGET_STALE");
            assert_eq!(stale.kind, FailureKind::Rejected);
            let missing = c.create(&p);
            assert_eq!(missing.error.unwrap().code, "AGENTSIGHT_NOT_FOUND");
            assert_eq!(missing.observations[0].presence, Presence::Unknown);
            let apply = c.create(&p).error.unwrap();
            assert_eq!(apply.code, "AGENTSIGHT_TARGET_IDENTITY_UNAVAILABLE");
            assert_eq!(apply.kind, FailureKind::Retryable);
        },
    );
}

#[test]
fn only_absent_legacy_siblings_can_be_retired_by_a_group_update() {
    let mut sibling = container_plan(7);
    let mut doc: Value = serde_json::from_slice(&sibling.content).unwrap();
    doc["source"]["bindingId"] = json!(REG);
    doc["source"]["policyId"] = json!(POD);
    sibling.content = serde_json::to_vec(&doc).unwrap();
    for absent in [false, true] {
        let mut script = vec![ok("capabilities", caps()), ok("capabilities", caps())];
        if absent {
            script.extend([
                error("not_found"),
                ok("registered", target()),
                ok("bindings", json!([])),
                ok("binding", status(ID8, 1)),
                error("not_found"),
            ]);
        } else {
            // An uncorrelated GET cannot be used to take over another source.
            script.push(ok("binding", status(ID7, 1)));
        }
        let calls = server(script, |client, _| {
            let previous = client.prepare_apply(&sibling).unwrap();
            let next = client.prepare_apply(&container_plan(8)).unwrap();
            let result = client.update(std::slice::from_ref(&previous.target), &next);
            assert_eq!(result.error.is_none(), absent);
            if absent {
                assert!(
                    result
                        .observations
                        .iter()
                        .any(|o| o.target == previous.target && o.presence == Presence::Absent)
                );
            }
        });
        assert_eq!(calls.last().unwrap()["command"], "get_binding");
    }
}
