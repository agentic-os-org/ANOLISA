//! Session grouping uses the same deployment trait and private v5 socket as cgroups.

use asc_agentsight_client::{CgroupClient, CgroupRegistration};
use asc_policy_target_contracts::TargetDeploymentClient;
use asc_policy_types::target::{FailureKind, Presence, TargetBindingPlan};
use serde_json::{Value, json};

use super::{REG, deletion, error, file_plan, ok, server, target};

// Whitespace and non-ASCII bytes are part of the Runtime identity.
const KEY: &str = " α ";
const AUTH: &str = "436011b6-9a24-5641-88d5-368d22e5c816";

fn plan(revision: u32, policy: &Value) -> TargetBindingPlan {
    let mut plan = file_plan(revision, policy, Some("memory_v1"));
    let mut doc: Value = serde_json::from_slice(&plan.content).unwrap();
    doc["scope"]["kind"] = json!("session");
    doc["scope"]["sessionId"] = json!(KEY);
    doc["schemaVersion"] = json!(4);
    plan.content = serde_json::to_vec(&doc).unwrap();
    plan
}

fn status(version: u64, policy: Option<&Value>) -> Value {
    let mut s = json!({"request":{
        "registration_id":REG, "session_key":KEY, "authorization_id":AUTH,
        "expected_version":version-1, "security_version":version,
        "lifetime":"instance", "coverage_mode":"file_syscalls"
    }, "state":"enforced", "deadline_ns":null, "policy_committed":true,
        "coverage_ready":true, "gaps":["existing_mmap"]});
    if let Some(policy) = policy {
        s["request"]["file_protection_policy"] = policy.clone();
    }
    s
}

fn session(response: &str, data: &Value) -> Value {
    ok("session", json!({"response":response,"data":data}))
}

fn session_caps() -> Value {
    json!({
        "carrier_abi": 3, "file_syscalls": true, "shell_inheritance": true,
        "gaps": ["existing_memory_mappings_outside_scope"]
    })
}

fn capabilities() -> Value {
    session("capabilities", &session_caps())
}

fn receipt(s: &Value) -> Value {
    session("policy", s)
}

fn history(records: &Value) -> [Value; 2] {
    [ok("registered", target()), session("policies", records)]
}

#[test]
fn disabled_sessions_leave_the_cgroup_baseline_available() {
    let disabled = session(
        "capabilities",
        &json!({
            "carrier_abi": 3, "file_syscalls": false, "shell_inheritance": false,
            "gaps": ["session_execution_disabled"]
        }),
    );
    let calls = server(vec![disabled, ok("capabilities", super::caps())], |c, _| {
        let err = c.prepare_apply(&plan(7, &deletion())).unwrap_err();
        assert_eq!(err.kind, FailureKind::Rejected);
        assert_eq!(err.code, "AGENTSIGHT_SESSION_DISABLED");
        c.prepare_apply(&super::container_plan(7)).unwrap();
    });
    assert_eq!(
        calls,
        [
            json!({"command":"session","params":{"command":"get_capabilities"}}),
            json!({"command":"get_capabilities"}),
        ]
    );
}

#[test]
fn unsupported_sessions_stop_before_lookup_and_registration() {
    for (field, value) in [
        ("carrier_abi", json!(2)),
        ("file_syscalls", json!(false)),
        ("shell_inheritance", json!(false)),
    ] {
        let mut data = session_caps();
        data[field] = value;
        let calls = server(vec![session("capabilities", &data)], |c, _| {
            let err = c.prepare_apply(&plan(7, &deletion())).unwrap_err();
            assert_eq!(err.kind, FailureKind::Rejected);
            assert_eq!(err.code, "AGENTSIGHT_SESSION_UNSUPPORTED");
        });
        assert_eq!(
            calls,
            [json!({"command":"session","params":{"command":"get_capabilities"}})]
        );
    }
}

#[test]
fn failed_capability_queries_are_retried_on_the_next_preparation() {
    let replies = vec![
        Value::Null,
        session("policies", &json!([])),
        capabilities(),
        error("not_found"),
    ];
    let calls = server(replies, |c, _| {
        let plan = plan(7, &deletion());
        for _ in 0..2 {
            assert_eq!(
                c.prepare_apply(&plan).unwrap_err().kind,
                FailureKind::Retryable
            );
        }
        c.prepare_apply(&plan).unwrap();
    });
    assert!(
        calls[..3]
            .iter()
            .all(|op| op["params"]["command"] == "get_capabilities")
    );
    assert_eq!(calls[3]["params"]["command"], "get");
}

#[test]
fn create_replace_clear_and_reapply_preserve_authorization_and_baseline() {
    let mut sibling = status(1, None);
    sibling["request"] = json!({"session_key":"B","authorization_id":super::ID7,
        "registration_id":REG,"valid_until_ms":1_893_456_000_000_u64,"expected_version":0,
        "security_version":1,"coverage_mode":"file_syscalls"});
    sibling["deadline_ns"] = json!("12345");
    let mut both = deletion();
    let mut other = both["targets"][0].clone();
    other["path"] = json!("/another");
    both["targets"].as_array_mut().unwrap().push(other);
    let first = status(1, Some(&both));
    let second = status(2, Some(&deletion()));
    let empty = status(3, None);
    let restored = status(4, Some(&deletion()));
    let mut replies = vec![capabilities(), error("not_found")];
    replies.extend(history(&json!([sibling])));
    replies.extend([receipt(&first), capabilities(), receipt(&first)]);
    replies.extend(history(&json!([first, sibling])));
    replies.extend([
        receipt(&second),
        receipt(&second),
        receipt(&empty),
        capabilities(),
        receipt(&empty),
    ]);
    replies.extend(history(&json!([sibling, empty])));
    replies.push(receipt(&restored));
    let calls = server(replies, |c, socket| {
        let a = c.prepare_apply(&plan(7, &both)).unwrap();
        assert_eq!(c.create(&a).observations[0].presence, Presence::Present);
        let b = c.prepare_apply(&plan(8, &deletion())).unwrap();
        assert!(a.target.same_identity(&b.target));
        assert_eq!(
            c.update(&[], &b).observations[0].presence,
            Presence::Present
        );
        // The client can retire a saved target after restart without resolving a new container.
        let restarted = CgroupClient::new(socket, |_| panic!("unexpected discovery"));
        let deleted = restarted.delete(&[b.target]);
        assert!(deleted.error.is_none());
        assert_eq!(deleted.observations[0].presence, Presence::Absent);
        let recreated = c.prepare_apply(&plan(7, &deletion())).unwrap();
        assert_eq!(
            c.create(&recreated).observations[0].presence,
            Presence::Present
        );
    });
    for i in [0, 5, 12] {
        assert_eq!(
            calls[i],
            json!({"command":"session","params":{"command":"get_capabilities"}})
        );
    }
    for (i, s) in [(4, first), (9, second), (11, empty), (16, restored)] {
        assert_eq!(
            calls[i],
            json!({"command":"session","params":{"command":"apply","params":s["request"]}})
        );
    }
    for i in [1, 6, 10, 13] {
        assert_eq!(
            calls[i],
            json!({"command":"session","params":{"command":"get","params":{"authorization_id":AUTH}}})
        );
    }
    for i in [2, 7, 14] {
        assert_eq!(calls[i]["command"], "register_observed_cgroup_target");
        assert_eq!(
            calls[i + 1],
            json!({"command":"session","params":{"command":"list","params":{"registration_id":REG}}})
        );
    }
}

#[test]
fn uncertain_writes_read_back_once_and_replay_without_an_extra_version() {
    let ready = status(1, Some(&deletion()));
    let empty = status(2, None);
    let mut replies = vec![capabilities(), error("not_found")];
    replies.extend(history(&json!([])));
    replies.extend([
        Value::Null,
        receipt(&ready),
        capabilities(),
        receipt(&ready),
    ]);
    replies.extend(history(&json!([ready])));
    replies.extend([
        receipt(&ready),
        error("commit_indeterminate"),
        receipt(&empty),
        receipt(&empty),
    ]);
    let calls = server(replies, |c, _| {
        let a = c.prepare_apply(&plan(7, &deletion())).unwrap();
        assert!(c.create(&a).error.is_none());
        let replay = c.prepare_apply(&plan(7, &deletion())).unwrap();
        assert_eq!(a.target, replay.target);
        assert!(c.update(&[], &replay).error.is_none());
        for _ in 0..2 {
            assert!(c.delete(std::slice::from_ref(&a.target)).error.is_none());
        }
    });
    assert_eq!(
        calls
            .iter()
            .filter(|v| v["params"]["command"] == "apply")
            .count(),
        2
    );
}

#[test]
fn stale_or_foreign_history_cannot_authorize_a_write() {
    let old = status(1, Some(&deletion()));
    let mut foreign = old.clone();
    foreign["request"]["authorization_id"] = json!(super::ID8);
    let mut wrong_key = old.clone();
    wrong_key["request"]["session_key"] = json!("α");
    let mut other = old.clone();
    other["request"]["registration_id"] = json!(super::ID8);
    let mut revoked = old.clone();
    revoked["state"] = json!("revoked");
    for records in [
        json!([foreign]),
        json!([wrong_key]),
        json!([other]),
        json!([old, old]),
        json!([revoked]),
        json!([status(2, None)]),
        json!([]),
    ] {
        let mut replies = vec![capabilities(), receipt(&old)];
        replies.extend(history(&records));
        let calls = server(replies, |c, _| {
            let a = c.prepare_apply(&plan(7, &deletion())).unwrap();
            assert!(c.update(&[], &a).error.is_some());
        });
        assert_eq!(calls.len(), 4);
    }
}

#[test]
fn only_an_exact_confirmed_receipt_counts_as_present() {
    for (field, value) in [
        ("/request/session_key", json!("B")),
        ("/request/authorization_id", json!(super::ID8)),
        ("/request/file_protection_policy", Value::Null),
        ("/request/security_version", json!(2)),
        ("/request/lifetime", json!("deadline")),
        ("/deadline_ns", json!("1")),
        ("/policy_committed", json!(false)),
        ("/coverage_ready", json!(false)),
        ("/state", json!("blocked")),
        ("/state", json!("degraded")),
        ("/state", json!("expired")),
        ("/state", json!("revoked")),
    ] {
        let mut s = status(1, Some(&deletion()));
        *s.pointer_mut(field).unwrap() = value;
        let mut replies = vec![capabilities(), error("not_found")];
        replies.extend(history(&json!([])));
        replies.push(receipt(&s));
        server(replies, |c, _| {
            let a = c.prepare_apply(&plan(7, &deletion())).unwrap();
            let report = c.create(&a);
            assert!(report.error.is_some(), "{field}");
            assert_eq!(report.observations[0].presence, Presence::Unknown);
        });
    }
}

#[test]
fn blocked_installation_advances_the_version_only_on_a_new_attempt() {
    let mut blocked = status(1, Some(&deletion()));
    blocked["state"] = json!("blocked");
    blocked["policy_committed"] = json!(false);
    blocked["coverage_ready"] = json!(false);
    let mut replies = vec![capabilities(), error("not_found")];
    replies.extend(history(&json!([])));
    replies.extend([
        error("commit_indeterminate"),
        receipt(&blocked),
        capabilities(),
        receipt(&blocked),
    ]);
    replies.extend(history(&json!([blocked])));
    replies.push(receipt(&status(2, Some(&deletion()))));
    let calls = server(replies, |c, _| {
        let a = c.prepare_apply(&plan(7, &deletion())).unwrap();
        assert_eq!(c.create(&a).error.unwrap().kind, FailureKind::Retryable);
        let retry = c.prepare_apply(&plan(7, &deletion())).unwrap();
        assert_eq!(a.target, retry.target);
        assert!(c.update(&[], &retry).error.is_none());
    });
    assert_eq!(calls[5]["params"]["command"], "get");
    assert_eq!(calls[10]["params"]["params"]["expected_version"], 1);
}

#[test]
fn unavailable_runtime_and_unconfirmed_cleanup_are_not_success() {
    let mut denied = status(1, Some(&deletion()));
    let mut empty = status(2, None);
    empty["coverage_ready"] = json!(false);
    let mut replies = vec![
        capabilities(),
        error("not_found"),
        ok("registered", target()),
        error("not_found"),
        receipt(&denied),
        receipt(&empty),
        error("busy"),
    ];
    denied["state"] = json!("revoked");
    denied["policy_committed"] = json!(false);
    denied["coverage_ready"] = json!(false);
    replies.extend([receipt(&denied), error("not_found")]);
    server(replies, |c, _| {
        let a = c.prepare_apply(&plan(7, &deletion())).unwrap();
        assert_eq!(c.create(&a).error.unwrap().kind, FailureKind::Retryable);
        let targets = [a.target];
        for _ in 0..2 {
            assert_eq!(
                c.delete(&targets).observations[0].presence,
                Presence::Unknown
            );
        }
        for _ in 0..2 {
            assert_eq!(
                c.delete(&targets).observations[0].presence,
                Presence::Absent
            );
        }
    });
}

#[test]
fn tampered_or_mixed_targets_cannot_dispatch() {
    let directory = CgroupClient::new("/unused", |_| Ok(Some(CgroupRegistration::Directory)));
    assert_eq!(
        directory
            .prepare_apply(&plan(7, &deletion()))
            .unwrap_err()
            .code,
        "AGENTSIGHT_SESSION_REQUIRES_OBSERVED_TARGET"
    );
    server(vec![capabilities(), error("not_found")], |c, _| {
        let mut a = c.prepare_apply(&plan(7, &deletion())).unwrap();
        let mut other = a.target.clone();
        let mut key: Value = serde_json::from_slice(&other.cleanup).unwrap();
        key["session_key"] = json!("B");
        other.cleanup = serde_json::to_vec(&key).unwrap();
        assert!(c.delete(std::slice::from_ref(&other)).error.is_some());
        assert!(c.delete(&[a.target.clone(), other.clone()]).error.is_some());
        assert!(c.update(&[other], &a).error.is_some());
        a.content.clear();
        assert!(c.create(&a).error.is_some());
    });
}

#[test]
fn lost_cgroup_identity_prevents_application() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    static OBS: AtomicUsize = AtomicUsize::new(0);
    let mut replies = vec![capabilities(), error("not_found")];
    replies.extend(history(&json!([])));
    server(replies, |_, socket| {
        let c = CgroupClient::new(socket, |_| {
            Ok((OBS.fetch_add(1, Ordering::Relaxed) < 2)
                .then_some(CgroupRegistration::Observed { root_level: 4 }))
        });
        let a = c.prepare_apply(&plan(7, &deletion())).unwrap();
        assert_eq!(
            c.create(&a).error.unwrap().code,
            "AGENTSIGHT_CGROUP_IDENTITY_CHANGED"
        );
    });
}

#[test]
fn an_older_receipt_with_identical_rules_cannot_confirm_a_newer_version() {
    let mut replies = vec![capabilities(), receipt(&status(2, Some(&deletion())))];
    replies.extend(history(&json!([status(1, Some(&deletion()))])));
    server(replies, |c, _| {
        let a = c.prepare_apply(&plan(8, &deletion())).unwrap();
        assert_eq!(
            c.update(&[], &a).error.unwrap().code,
            "AGENTSIGHT_SESSION_VERSION_CONFLICT"
        );
    });
}

#[test]
fn changed_registration_cannot_take_over_an_existing_session() {
    let mut prior = status(1, Some(&deletion()));
    prior["request"]["registration_id"] = json!(super::ID8);
    let calls = server(
        vec![capabilities(), receipt(&prior), ok("registered", target())],
        |c, _| {
            let a = c.prepare_apply(&plan(7, &deletion())).unwrap();
            assert_eq!(
                c.update(&[], &a).error.unwrap().code,
                "AGENTSIGHT_SESSION_IDENTITY_CONFLICT"
            );
        },
    );
    assert_eq!(calls.len(), 3);
}
