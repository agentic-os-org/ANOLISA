//! Drive the private event queue and journal boundary without scheduling races.

use super::*;
use crate as service;
use crate::{runtime::Job, Operation, ProcessIdentity};
use std::{fs, sync::mpsc, thread};

#[path = "approval_setup.rs"]
mod setup;

const LIMIT: Duration = Duration::from_secs(5);

struct Held {
    runtime: Arc<Runtime>,
    directory: tempfile::TempDir,
    root: String,
    handle: service::RegistrationHandle,
    scope: String,
    event: String,
    approval: String,
    sender: mpsc::SyncSender<Job>,
    cancelled: Arc<AtomicBool>,
}

impl Held {
    fn new(mode: &str) -> Self {
        let directory = tempfile::tempdir().unwrap();
        let runtime = Runtime::new(
            setup::configuration(mode, 10000),
            &directory.path().join("journal"),
            Arc::new(AtomicBool::new(false)),
        )
        .unwrap();
        let peer = ProcessIdentity::read(std::process::id()).unwrap();
        let ready = std::cell::OnceCell::new();
        let rpc = |op| {
            let deadline = Instant::now() + LIMIT;
            let cancel = AtomicBool::new(false);
            match op {
                Operation::Registration { command } => {
                    if let service::RegistrationCommand::Ready { handle, .. } = &command {
                        ready.set(handle.clone()).unwrap();
                    }
                    runtime.registration(command, &peer, deadline, &cancel)
                }
                op => runtime.handle(op, deadline, &cancel),
            }
            .unwrap()
        };
        let (root, scope) = setup::register(directory.path(), rpc);
        let held = rpc(Operation::SdkCallback {
            instance_id: scope.clone(),
            event: "tool.before".into(),
            step_id: "confirm".into(),
            close: false,
            native_input: json!({"api_version":"aw-hook-source/v1","event":"tool.before",
                "name":"Shell","session_id":"held","call_id":"call","input":{"command":"date"},
                "raw_input_json":r#"{"command":"date"}"#,"cwd":"/tmp"}),
        });
        let event = held["event_id"].as_str().unwrap().to_owned();
        let approval = held["approval_pending"].as_str().unwrap().to_owned();
        let (sender, cancelled) = runtime.event_sender(&event, &scope).unwrap();
        Self {
            runtime,
            directory,
            handle: ready.into_inner().unwrap(),
            root,
            scope,
            event,
            approval,
            sender,
            cancelled,
        }
    }

    fn sibling(&self) -> String {
        setup::open_scope(
            &self.root,
            self.directory.path().to_str().unwrap().into(),
            |op| {
                self.runtime
                    .handle(op, Instant::now() + LIMIT, &AtomicBool::new(false))
                    .unwrap()
            },
        )
    }

    fn retire(&self) -> Retirement {
        let mut retirement = Retirement::default();
        self.runtime
            .discard_approval(&self.event, &mut retirement)
            .unwrap();
        self.close().recv_timeout(LIMIT).unwrap().unwrap();
        retirement
    }

    fn poll(&self) -> mpsc::Receiver<Result<Value>> {
        let (reply, result) = mpsc::sync_channel(1);
        self.sender
            .try_send(Job::Resume {
                request_id: self.approval.clone(),
                raw: r#"{"command":"date"}"#.into(),
                cwd: json!("/tmp"),
                reply,
            })
            .unwrap();
        result
    }

    fn close(&self) -> mpsc::Receiver<Result<Value>> {
        let (reply, result) = mpsc::sync_channel(1);
        self.sender.try_send(Job::Close { reply }).unwrap();
        result
    }

    fn release_records(&self) -> Value {
        self.runtime.maintain(true).unwrap();
        self.runtime.audit.read(&self.approval).unwrap()["records"].take()
    }
}

#[test]
fn release_audit_gaps_leave_the_decision_journal_available() {
    for fault in ["claim", "append", "none"] {
        let held = Held::new("error");
        let runtime = &held.runtime;
        let journal = held.directory.path().join("journal");
        let parked = held.directory.path().join("parked");
        if fault == "claim" {
            // The open event can still append. New claims cannot reach the directory.
            fs::rename(&journal, &parked).unwrap();
        } else if fault == "append" {
            runtime
                .approvals
                .drop_release_writer
                .store(true, Ordering::Relaxed);
        }
        runtime
            .approvals
            .entries()
            .unwrap()
            .get_mut(&held.event)
            .unwrap()
            .decision = Some(ApprovalDecision::RejectOnce);
        let reply = held.poll().recv_timeout(LIMIT).unwrap().unwrap();
        assert_eq!(reply["decision"], "block");
        assert_eq!(reply["reason_code"], "approval_rejected");
        let end = Instant::now() + LIMIT;
        runtime.release_instance(&held.scope, end).unwrap();
        if fault == "claim" {
            fs::rename(&parked, &journal).unwrap();
        }
        let status = runtime
            .handle(Operation::Status, end, &AtomicBool::new(false))
            .unwrap();
        assert_eq!(status["audit_healthy"], true);
        assert_eq!(
            status["approval_release_audit_gaps"],
            u64::from(fault != "none"),
            "{fault}"
        );
        let release = || runtime.audit.read(&held.approval).unwrap();
        match fault {
            "claim" => assert!(!journal.join(format!("{}.jsonl", held.approval)).exists()),
            "append" => assert_eq!(release()["terminal"], false),
            _ => assert_eq!(release()["records"][1]["record"]["failure"], "provider"),
        }
        assert_eq!(runtime.audit.read(&held.event).unwrap()["terminal"], true);
        let next = runtime.identifier().unwrap();
        runtime.audit.claim(&next, json!({"kind":"run"})).unwrap();
        runtime
            .audit
            .append(&next, json!({"phase":"closed"}))
            .unwrap();
        runtime.audit.release(&next);
        runtime.maintain(true).unwrap();
    }
}

#[test]
fn queued_poll_disconnects_before_release_io() {
    let held = Held::new("slow");
    // Close cannot finish retirement until it appends the terminal decision.
    let journal = held.runtime.audit.hold_journal();
    let closed = held.close();
    let poll = held.poll();
    drop(journal);
    assert_eq!(
        poll.recv_timeout(LIMIT).unwrap_err(),
        mpsc::RecvTimeoutError::Disconnected
    );
    fs::write(held.directory.path().join("caller-returned"), "").unwrap();
    closed.recv_timeout(LIMIT).unwrap().unwrap();
    let records = held.release_records();
    assert!(held.directory.path().join("observed-return").exists());
    assert_eq!(records[1]["record"]["failure"], "deadline_exceeded");
}

#[test]
fn cancellation_during_allow_append_is_recorded_and_released_as_cancelled() {
    let held = Held::new("ok");
    held.runtime
        .approvals
        .entries()
        .unwrap()
        .get_mut(&held.event)
        .unwrap()
        .decision = Some(ApprovalDecision::AllowOnce);
    let journal = held.runtime.audit.hold_journal();
    let poll = held.poll();
    let end = Instant::now() + LIMIT;
    while !held.runtime.approvals.resolving.load(Ordering::Acquire) {
        assert!(Instant::now() < end, "resolution did not reach the journal");
        thread::sleep(Duration::from_millis(2));
    }
    held.cancelled.store(true, Ordering::Release);
    drop(journal);
    let reply = poll.recv_timeout(LIMIT).unwrap().unwrap();
    assert_eq!(reply["decision"], "block");
    assert_eq!(reply["reason_code"], "approval_cancelled");
    let records = held.release_records();
    assert_eq!(records[0]["record"]["plan"]["outcome"], "cancelled");
    assert_eq!(records[1]["record"]["status"], "ok");
    let event = held.runtime.audit.read(&held.event).unwrap();
    let decisions: Vec<_> = event["records"]
        .as_array()
        .unwrap()
        .iter()
        .map(|r| &r["record"])
        .filter(|r| r["request_id"] == held.approval)
        .filter_map(|r| r["decision"].as_str())
        .collect();
    assert_eq!(decisions, ["allow_once", "approval_cancelled"]);
}

#[test]
fn occupied_cleanup_slot_audits_saturation_without_starting_a_provider() {
    let held = Held::new("slow");
    assert_eq!(held.runtime.limits.calls, 1);
    let _slot = CallGuard::reserve(&held.runtime.approvals.releases, 1).unwrap();
    held.close().recv_timeout(LIMIT).unwrap().unwrap();
    let records = held.release_records();
    assert_eq!(records[1]["record"]["failure"], "release_limit");
    let calls = fs::read_to_string(held.directory.path().join("requests.jsonl")).unwrap();
    assert!(calls
        .lines()
        .all(|line| serde_json::from_str::<Value>(line).unwrap()["method"] != "approval_release"));
}

#[test]
fn release_timeout_drains_only_the_instance_that_owns_the_notification() {
    let held = Held::new("ok");
    let runtime = &held.runtime;
    let until = || Instant::now() + LIMIT;
    let sibling = held.sibling();
    // Hold the actual notification across event retirement without a timing race.
    let retirement = held.retire();
    assert!(matches!(
        runtime.release_instance(&held.scope, Instant::now() + Duration::from_millis(10)),
        Err(crate::Error::Rejected(code)) if code == "instance_release_timeout"
    ));
    assert!(matches!(
        runtime.open(held.scope.clone(), json!({}), crate::runtime::EventInput::Reported(None),
            until(), Arc::new(AtomicBool::new(false))),
        Err(crate::Error::Rejected(code)) if code == "unknown_or_draining_instance"
    ));
    assert_eq!(
        runtime.release_instance(&sibling, until()).unwrap()["released"],
        true
    );
    retirement.notify(runtime);
    assert_eq!(
        runtime.release_instance(&held.scope, until()).unwrap()["released"],
        true
    );
    assert_eq!(held.release_records()[1]["record"]["status"], "ok");
}

#[test]
fn unverified_cleanup_fences_child_and_registration_across_retries() {
    let held = Held::new("ok");
    let runtime = &held.runtime;
    let until = || Instant::now() + LIMIT;
    let retirement = held.retire();
    let release = retirement.release.unwrap();
    let error = aw_host::Failure::Transport(aw_exec::Error::Cleanup {
        pid: 0,
        source: std::io::Error::other("verification failed"),
    });
    assert_eq!(release.failure(&error), "cleanup");
    drop(release);
    assert!(runtime.check_scope_owner(&held.scope).is_err());
    runtime.maintain(false).unwrap();
    let sibling = held.sibling();
    runtime.check_scope_owner(&sibling).unwrap();
    assert_eq!(
        runtime.release_instance(&sibling, until()).unwrap()["released"],
        true
    );

    let peer = ProcessIdentity::read(std::process::id()).unwrap();
    let registration =
        |command| runtime.registration(command, &peer, until(), &AtomicBool::new(false));
    let close_child = || runtime.release_instance(&held.scope, until());
    let close_root = || {
        registration(service::RegistrationCommand::Release {
            handle: held.handle.clone(),
        })
    };
    for _ in 0..2 {
        thread::scope(|s| {
            let child = s.spawn(close_child);
            for result in [close_root(), child.join().unwrap()] {
                assert!(
                    matches!(result, Err(service::Error::Rejected(code)) if code == "instance_cleanup_unconfirmed")
                );
            }
        });
        runtime.maintain(false).unwrap();
        let root = registration(service::RegistrationCommand::Query {
            key: held.handle.key.clone(),
        })
        .unwrap();
        assert_eq!(root["state"], "closing");
        let instances = runtime.instances.lock().unwrap();
        for id in [&held.scope, &held.root] {
            let instance = instances[id].as_ref().unwrap();
            assert!(instance.closing && instance.maintenance_blocked);
        }
    }
    runtime.maintain(true).unwrap();
    let calls = fs::read_to_string(held.directory.path().join("requests.jsonl")).unwrap();
    assert!(calls
        .lines()
        .all(|line| serde_json::from_str::<Value>(line).unwrap()["method"] != "approval_release"));
}
