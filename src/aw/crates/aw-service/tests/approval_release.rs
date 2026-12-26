//! Exercise approval retirement over the Service socket with a real stdio Provider.

use aw_service as service;
use aw_service::{Client, Operation, Server};
#[path = "fixtures/approval_setup.rs"]
mod setup;
use serde_json::{json, Value};
use std::{
    fs,
    os::unix::fs::PermissionsExt,
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
    thread,
    time::{Duration, Instant},
};

fn deadline() -> Instant {
    Instant::now() + Duration::from_secs(5)
}

struct Stop<'a>(&'a AtomicBool);
impl Drop for Stop<'_> {
    fn drop(&mut self) {
        self.0.store(true, Ordering::Release);
    }
}

struct Fixture {
    client: Client,
    root: String,
    scope: String,
    directory: tempfile::TempDir,
}

fn run(mode: &str, timeout: u64, test: impl FnOnce(&Fixture)) -> Fixture {
    let directory = tempfile::tempdir().unwrap();
    fs::set_permissions(directory.path(), fs::Permissions::from_mode(0o700)).unwrap();
    let server = Server::bind(
        setup::configuration(mode, timeout),
        directory.path().join("state"),
    )
    .unwrap();
    let socket = server.socket_path();
    let stop = AtomicBool::new(false);
    thread::scope(|scope| {
        let worker = scope.spawn(|| server.run(&stop));
        let guard = Stop(&stop);
        let client = Client::connect(socket, deadline()).unwrap();
        let (root, scope) =
            setup::register(directory.path(), |op| client.call(op, deadline()).unwrap());
        let fixture = Fixture {
            client,
            root,
            scope,
            directory,
        };
        test(&fixture);
        drop(guard);
        worker.join().unwrap().unwrap();
        fixture
    })
}

fn rows(path: &Path) -> Vec<Value> {
    fs::read_to_string(path)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

impl Fixture {
    fn callback(&self, session: &str, step: &str, close: bool) -> Result<Value, aw_service::Error> {
        self.client.call(Operation::SdkCallback {
            instance_id:self.scope.clone(),event:"tool.before".into(),step_id:step.into(),close,
            native_input:json!({"api_version":"aw-hook-source/v1","event":"tool.before","name":"Shell",
                "session_id":session,"call_id":"call","input":{"command":"date"},
                "raw_input_json":r#"{"command":"date"}"#,"cwd":"/tmp"}),
        }, deadline())
    }

    fn ask(&self, session: &str) -> Value {
        let held = self.callback(session, "confirm", false).unwrap();
        let request = self
            .client
            .call(
                Operation::ApprovalNext {
                    instance_id: self.root.clone(),
                    active: vec![],
                },
                deadline(),
            )
            .unwrap();
        assert_eq!(request["request"]["requestId"], held["approval_pending"]);
        assert_eq!(request["request"]["sessionId"], session);
        held
    }

    fn answer(&self, held: &Value, decision: &str) {
        self.client.call(Operation::ApprovalReply {
            instance_id:self.root.clone(),
            response:json!({"version":aw_contracts::approval::VERSION,"requestId":held["approval_pending"],"decision":decision}),
        }, deadline()).unwrap();
    }

    fn poll(&self, held: &Value, cwd: Value) -> Result<Value, aw_service::Error> {
        self.client.call(
            Operation::ApprovalPoll {
                instance_id: self.scope.clone(),
                event_id: held["event_id"].as_str().unwrap().into(),
                request_id: held["approval_pending"].as_str().unwrap().into(),
                raw_input_json: r#"{"command":"date"}"#.into(),
                cwd,
            },
            deadline(),
        )
    }

    fn requests(&self, method: &str) -> Vec<Value> {
        rows(&self.directory.path().join("requests.jsonl"))
            .into_iter()
            .filter(|r| r["method"] == method)
            .collect()
    }

    fn audit(&self, id: &str) -> Vec<Value> {
        rows(
            &self
                .directory
                .path()
                .join(format!("state/journal/{id}.jsonl")),
        )
    }

    fn deny(&self, session: &str) -> Value {
        let held = self.ask(session);
        self.answer(&held, "reject_once");
        let result = self.poll(&held, json!("/tmp")).unwrap();
        assert_eq!(result["decision"], "block");
        assert_eq!(result["reason_code"], "approval_rejected");
        held
    }
}

#[test]
fn each_terminal_approval_releases_only_its_own_invocation() {
    let mut expected = vec![];
    let f = run("ok", 500, |f| {
        for (session, reason, outcome) in [
            ("deny", "approval_rejected", "denied"),
            ("cancel", "approval_cancelled", "cancelled"),
            ("changed", "approval_snapshot_changed", "cancelled"),
            ("expire", "approval_expired", "expired"),
            ("close", "approval_cancelled", "cancelled"),
        ] {
            let held = f.ask(session);
            match session {
                "deny" => f.answer(&held, "reject_once"),
                "cancel" => f.answer(&held, "cancelled"),
                "changed" => f.answer(&held, "allow_once"),
                "expire" => thread::sleep(Duration::from_millis(550)),
                _ => {
                    f.callback(session, "confirm", true).unwrap();
                }
            }
            if session != "close" {
                let cwd = if session == "changed" {
                    Value::Null
                } else {
                    json!("/tmp")
                };
                let reply = f.poll(&held, cwd).unwrap();
                assert_eq!(reply["decision"], "block");
                assert_eq!(reply["reason_code"], reason);
            }
            assert!(f.poll(&held, json!("/tmp")).is_err());
            assert!(f.callback(session, "wrap", false).is_err());
            expected.push((held, reason, outcome));
        }
    });
    let calls = f.requests("invoke");
    let releases = f.requests("approval_release");
    assert_eq!(calls.len(), expected.len());
    assert_eq!(releases.len(), expected.len());
    for ((held, reason, outcome), call) in expected.into_iter().zip(calls) {
        let records = f.audit(held["event_id"].as_str().unwrap());
        assert!(records.iter().any(|row| {
            let record = &row["record"];
            record["phase"] == "approval_resolved"
                && record["request_id"] == held["approval_pending"]
                && record["decision"] == reason
        }));
        let release = releases
            .iter()
            .find(|r| r["approval_id"] == held["approval_pending"])
            .unwrap();
        assert_eq!(release["invoke_request_id"], call["request_id"]);
        assert_eq!(release["event_id"], held["event_id"]);
        assert_eq!(release["step_id"], "confirm");
        assert_eq!(release["outcome"], outcome);
        assert_eq!(release["config"], call["config"]);
        assert_eq!(release.as_object().unwrap().len(), 9);
        let audit = f.audit(release["approval_id"].as_str().unwrap());
        assert_eq!(audit.last().unwrap()["record"]["status"], "ok");
    }
}

#[test]
fn approved_sibling_continues_once_and_legacy_provider_gets_no_notification() {
    for mode in ["ok", "legacy"] {
        let f = run(mode, 5000, |f| {
            let first = f.ask("first");
            let other = f.callback("second", "confirm", false).unwrap();
            f.answer(&first, "reject_once");
            assert_eq!(f.poll(&first, json!("/tmp")).unwrap()["decision"], "block");
            let next = f
                .client
                .call(
                    Operation::ApprovalNext {
                        instance_id: f.root.clone(),
                        active: vec![],
                    },
                    deadline(),
                )
                .unwrap();
            assert_eq!(next["request"]["requestId"], other["approval_pending"]);
            f.answer(&other, "allow_once");
            assert_eq!(
                f.poll(&other, json!("/tmp")).unwrap()["decision"],
                "allow_once"
            );
            assert_eq!(
                f.callback("second", "wrap", false).unwrap()["directive"]["input"]["command"],
                "wrapped"
            );
        });
        let calls = f.requests("invoke");
        assert_eq!(calls.len(), 3);
        assert_eq!(calls[2]["operation"], "wrap");
        assert_eq!(calls[2]["event"]["session_id"], "second");
        let releases = f.requests("approval_release");
        assert_eq!(releases.len(), usize::from(mode == "ok"));
        let id = calls[0]["request_id"].as_str().unwrap();
        if mode == "ok" {
            let (generation, _) = id.split_once("-aw-").unwrap();
            assert_eq!(generation.len(), 32);
            assert!(generation.bytes().all(|b| b.is_ascii_hexdigit()));
            assert_eq!(releases[0]["invoke_request_id"], id);
        } else {
            assert!(id.starts_with("aw-"));
        }
    }
}

#[test]
fn failed_or_slow_cleanup_cannot_delay_or_reverse_denial() {
    for (mode, failure) in [
        ("slow", "deadline_exceeded"),
        ("nested", "deadline_exceeded"),
        ("crash", "exit"),
        ("error", "provider"),
        ("invalid", "protocol"),
    ] {
        let f = run(mode, 5000, |f| {
            let held = f.deny("failed");
            fs::write(f.directory.path().join("caller-returned"), "").unwrap();
            assert!(f.poll(&held, json!("/tmp")).is_err());
        });
        if mode == "slow" {
            assert!(f.directory.path().join("observed-return").exists());
        }
        if mode == "nested" {
            assert!(f.directory.path().join("nested-reaped").exists());
        }
        assert_eq!(f.requests("invoke").len(), 1);
        let releases = f.requests("approval_release");
        assert_eq!(releases.len(), 1);
        let audit = f.audit(releases[0]["approval_id"].as_str().unwrap());
        assert_eq!(audit[0]["record"]["plan"]["phase"], "approval_release");
        let last = &audit.last().unwrap()["record"];
        assert_eq!(last["status"], "error");
        assert_eq!(last["failure"], failure);
        assert!(!format!("{audit:?}").contains("private"));
    }
}

#[test]
fn instance_release_waits_for_pending_and_rejected_approval_cleanup() {
    for pending in [true, false] {
        let f = run("slow", 5000, |f| {
            let held = if pending {
                f.ask("pending")
            } else {
                f.deny("denied")
            };
            let released = f
                .client
                .call(
                    Operation::ReleaseInstance {
                        instance_id: f.scope.clone(),
                    },
                    deadline(),
                )
                .unwrap();
            assert_eq!(released["released"], true);
            // A live Provider would read this marker and write observed-return.
            fs::write(f.directory.path().join("caller-returned"), "").unwrap();
            let audit = f.audit(held["approval_pending"].as_str().unwrap());
            assert_eq!(
                audit.last().unwrap()["record"]["failure"],
                "deadline_exceeded"
            );
        });
        assert!(!f.directory.path().join("observed-return").exists());
        let releases = f.requests("approval_release");
        assert_eq!(releases.len(), 1);
        assert_eq!(
            releases[0]["outcome"],
            if pending { "cancelled" } else { "denied" }
        );
    }
}

#[test]
fn abandoned_caller_and_shutdown_retire_pending_requests_once() {
    let f = run("ok", 10000, |f| {
        let lost = f.ask("disconnected");
        let end = deadline();
        let audit = f.directory.path().join(format!(
            "state/journal/{}.jsonl",
            lost["approval_pending"].as_str().unwrap()
        ));
        while !audit.exists() {
            assert!(Instant::now() < end, "caller lease did not retire");
            thread::sleep(Duration::from_millis(20));
        }
        assert!(f.poll(&lost, json!("/tmp")).is_err());
        f.ask("shutdown");
    });
    let calls = f.requests("invoke");
    let releases = f.requests("approval_release");
    assert_eq!(calls.len(), 2);
    assert_eq!(releases.len(), 2);
    for (call, release) in calls.iter().zip(releases) {
        assert_eq!(release["invoke_request_id"], call["request_id"]);
        assert_eq!(release["outcome"], "cancelled");
    }
}

#[test]
fn slow_release_does_not_take_the_only_foreground_slot() {
    let f = run("slow", 5000, |f| {
        f.deny("first");
        fs::write(f.directory.path().join("caller-returned"), "").unwrap();
        let end = deadline();
        while !f.directory.path().join("observed-return").exists() {
            assert!(Instant::now() < end);
            thread::sleep(Duration::from_millis(2));
        }
        f.deny("second");
    });
    assert_eq!(f.requests("invoke").len(), 2);
}

#[test]
fn racing_close_and_denial_consume_the_same_pending_approval_once() {
    let f = run("ok", 5000, |f| {
        let held = f.ask("race");
        f.answer(&held, "reject_once");
        thread::scope(|scope| {
            let poll = scope.spawn(|| f.poll(&held, json!("/tmp")));
            let close = f.callback("race", "confirm", true);
            let result = poll.join().unwrap();
            assert!(result.is_ok() || close.is_ok());
            if let Ok(reply) = result {
                assert_eq!(reply["decision"], "block");
            }
        });
        assert!(f.poll(&held, json!("/tmp")).is_err());
    });
    let releases = f.requests("approval_release");
    assert_eq!(releases.len(), 1);
    assert!(matches!(
        releases[0]["outcome"].as_str(),
        Some("denied" | "cancelled")
    ));
    assert_eq!(f.requests("invoke").len(), 1);
}
