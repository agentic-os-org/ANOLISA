//! Service lifecycle dispatch with an acknowledged semantic SDK Scope.

use super::*;
use crate::{Availability, LifecyclePhase};

fn resident_session(session: &str) -> Vec<Value> {
    let (f, snapshot) = registered_native_with("qoder", "1.1.86", "print", |document, command| {
        for name in ["session.start", "tool.before", "session.end"] {
            document["spec"]["events"][name] = json!({"enabled": true, "steps": [{
                "id":"observe", "provider":"policy", "operation":"correlate",
                "effects":["observe"], "on_error":"report"
            }]});
            command["capabilities"]["events"][name] = json!(["observe"]);
        }
    });
    let handle = handle(&snapshot);
    let runtime = &f.runtime;
    let id = &handle.binding.instance_id;
    let pid = std::process::id();
    let peer = Process::read(pid).unwrap();
    let deadline = || Instant::now() + Duration::from_secs(5);
    let phase = |phase, key: &str| runtime.lifecycle(id, pid, phase, key).unwrap();
    let context = aw_adapter::NativeContext {
        instance_id: id.clone(),
        target: "target".into(),
        cwd: f.directory.path().into(),
    };
    let adapter = aw_adapter::select("qoder").unwrap();
    let callback = |name, session, mut native: Value| {
        native["session_id"] = json!(session);
        native["cwd"] = json!(context.cwd);
        let event = adapter.normalize(&context, name, &native).unwrap();
        let opened = runtime
            .open_hook(
                Some(&peer),
                id.clone(),
                event,
                serde_json::to_vec(&native).unwrap(),
                deadline(),
            )
            .unwrap();
        let event_id = opened["event_id"].as_str().unwrap().to_owned();
        let reply = runtime
            .handle(
                Operation::InvokeStep {
                    instance_id: id.clone(),
                    event_id: event_id.clone(),
                    step_id: "observe".into(),
                    native_environment: None,
                },
                deadline(),
                &AtomicBool::new(false),
            )
            .unwrap();
        assert_eq!(reply["status"], "ok", "{reply}");
        // Native events retire automatically after their final callback.
        wait_for(|| !runtime.events.lock().unwrap().contains_key(&event_id));
    };
    let session_hook = |name, session, native| {
        let key = aw_adapter::reload::session_hook_key(name, session).unwrap();
        runtime
            .session_hook(id, key.clone(), false, &peer, deadline())
            .unwrap();
        callback(name, session, native);
        runtime
            .session_hook(id, key, true, &peer, deadline())
            .unwrap();
    };
    runtime.enable_reload(id).unwrap();
    f.call(RegistrationCommand::Ready {
        handle: handle.clone(),
        policy_revision: snapshot["policy_revision"].as_str().unwrap().into(),
    })
    .unwrap();
    runtime.associate_process(id, pid).unwrap();
    phase(LifecyclePhase::Ready, "");
    let start = json!({"hook_event_name":"SessionStart","source":"startup"});
    session_hook("session.start", session, start.clone());
    for call in ["first", "second"] {
        let tool = aw_adapter::reload::tool_key(session, call).unwrap();
        phase(LifecyclePhase::RequestStart, session);
        phase(LifecyclePhase::ToolStart, &tool);
        callback(
            "tool.before",
            session,
            json!({"hook_event_name":"PreToolUse",
            "tool_use_id":call,"tool_name":"Bash","tool_input":{"command":"fixture"}}),
        );
        phase(LifecyclePhase::ToolEnd, &tool);
        phase(LifecyclePhase::RequestEnd, session);
    }
    session_hook(
        "session.end",
        session,
        json!({"hook_event_name":"SessionEnd","reason":"prompt_input_exit"}),
    );
    session_hook("session.start", "other-session", start);
    f.call(RegistrationCommand::Release { handle }).unwrap();
    fs::read_to_string(f.directory.path().join("session-requests.jsonl"))
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

#[test]
fn resident_session_identity_spans_request_reservations() {
    let requests = resident_session("session");
    let names: Vec<_> = requests
        .iter()
        .map(|request| &request["event"]["name"])
        .collect();
    assert_eq!(
        names,
        [
            "session.start",
            "tool.before",
            "tool.before",
            "session.end",
            "session.start"
        ]
    );
    assert_eq!(requests[1]["identity"]["invocation"]["call_id"], "first");
    assert_eq!(requests[2]["identity"]["invocation"]["call_id"], "second");
    let session_key = |request: &Value| {
        request["identity"]["session"]["binding_generation"]
            .as_str()
            .unwrap()
            .to_owned()
    };
    let key = session_key(&requests[0]);
    assert!(requests[..4]
        .iter()
        .all(|request| session_key(request) == key));
    assert_eq!(
        requests[4]["identity"]["instance"],
        requests[0]["identity"]["instance"]
    );
    assert_ne!(session_key(&requests[4]), key);
    let other_instance = resident_session("session");
    assert_ne!(
        other_instance[0]["identity"]["instance"]["instance_id"],
        requests[0]["identity"]["instance"]["instance_id"]
    );
    assert_ne!(session_key(&other_instance[0]), key);
}

fn lifecycle_scope(provider: Value, events: Value) -> (Fixture, RegistrationHandle, String) {
    let mut f = Fixture::new();
    let mut document: Value = serde_json::from_slice(&f.runtime.bytes).unwrap();
    document["spec"]["agents"]["target"] = json!({"adapter":"sdk","argv":["/bin/true"]});
    document["spec"]["providers"]["gate"] = provider;
    document["spec"]["events"] = events;
    f.runtime = Runtime::new(
        serde_json::to_vec(&document).unwrap(),
        &f.directory.path().join("audit"),
        Arc::new(AtomicBool::new(false)),
    )
    .unwrap();
    let mut registration =
        serde_json::to_value(super::sdk::command(&f, "lifecycle", Availability::Required)).unwrap();
    registration["capabilities"] = json!({
        "adapter":"sdk","version":"aw-hook-source/v1","entrypoint":"application",
        "events":{"compact.before":["observe"],"session.start":["observe"],"turn.stop":["observe","block"],"session.end":["observe"]}
    });
    registration["capabilities"]["events"]["model.before_request"] = json!(["observe", "block"]);
    let ready = f
        .call(serde_json::from_value(registration).unwrap())
        .unwrap();
    let h = handle(&ready);
    f.call(RegistrationCommand::Ready {
        handle: h.clone(),
        policy_revision: ready["policy_revision"].as_str().unwrap().into(),
    })
    .unwrap();
    let scope = f.open(&h.binding.instance_id).unwrap();
    let id = scope["instance_id"].as_str().unwrap().to_owned();
    f.runtime.scope_policy(&id).unwrap();
    let deadline = || Instant::now() + Duration::from_secs(5);
    f.runtime.acknowledge_scope(&id, deadline()).unwrap();
    f.runtime.enable_invocations(&id).unwrap();
    (f, h, id)
}

#[test]
fn model_attempts_share_steps_but_never_replay_a_decision() {
    let (f, h, id) = lifecycle_scope(
        json!({
            "transport":{"type":"stdio","location":"agent","argv":["/usr/bin/python3","-c",
                "import json, sys\ne = json.load(sys.stdin)\nassert e['native'] == {}\nprint(json.dumps(e['model_request']['model'] == 'denied'))"]},
            "timeout_ms":3000,"max_output_bytes":32
        }),
        json!({"model.before_request":{"enabled":true,"steps":[
            {"id":"check","provider":"gate","effects":["block"],"on_error":"block"},
            {"id":"record","provider":"gate","effects":["observe"],"on_error":"report"}
        ]}}),
    );
    let invoke = |step: &str, native: &Value| {
        f.runtime.sdk_callback(
            &id,
            "model.before_request",
            step,
            native.clone(),
            false,
            Instant::now() + Duration::from_secs(5),
            None,
        )
    };
    let mut native = json!({"api_version":"aw-hook-source/v1","event":"model.before_request",
        "session_id":"one","model_request":{"request_id":"request","attempt":1,"api":"responses",
        "model":"allowed","body_sha256":"a".repeat(64)}});
    let mut invalid = native.clone();
    invalid["model_request"]["messages"] = json!([]);
    assert!(invoke("check", &invalid).is_err());
    assert_eq!(invoke("check", &native).unwrap()["code"], 0);
    let mut changed = native.clone();
    changed["model_request"]["body_sha256"] = json!("b".repeat(64));
    assert!(invoke("record", &changed).is_err());
    assert_eq!(invoke("record", &native).unwrap()["code"], 0);
    assert!(invoke("check", &native).is_err());
    native["model_request"]["attempt"] = json!(2);
    native["model_request"]["model"] = json!("denied");
    assert_eq!(invoke("check", &native).unwrap()["code"], 2);
    assert!(invoke("record", &native).is_err());
    native["session_id"] = json!("two");
    native["turn_id"] = json!("turn");
    assert_eq!(invoke("check", &native).unwrap()["code"], 2);
    f.call(RegistrationCommand::Release { handle: h }).unwrap();
}

#[test]
fn session_end_rejects_reopening_before_the_event_loop_retires() {
    let directory = tempfile::tempdir().unwrap();
    let (f, h, id) = lifecycle_scope(
        json!({
            "transport":{"type":"stdio","location":"agent","argv":["/bin/sh","-c",
                "cat >/dev/null; echo end >> \"$1/calls\"; while [ ! -f \"$1/finish\" ]; do sleep 0.01; done; echo false",
                "observe",directory.path()]},
            "timeout_ms":3000,"max_output_bytes":32
        }),
        json!({"session.end":{"enabled":true,"steps":[
            {"id":"end","provider":"gate","effects":["observe"],"on_error":"report"}
        ]}}),
    );
    let invoke = || {
        f.runtime.sdk_callback(
            &id,
            "session.end",
            "end",
            json!({"api_version":"aw-hook-source/v1","event":"session.end",
                "session_id":"one","session_epoch":"epoch","reason":"owner_closed"}),
            false,
            Instant::now() + Duration::from_secs(5),
            None,
        )
    };
    let calls = directory.path().join("calls");
    thread::scope(|threads| {
        let first = threads.spawn(invoke);
        wait_for(|| calls.exists());
        let (event_id, sender, cancelled) = {
            let events = f.runtime.events.lock().unwrap();
            let (event_id, entry) = events.first_key_value().unwrap();
            (
                event_id.clone(),
                entry.sender.clone(),
                Arc::clone(&entry.cancelled),
            )
        };
        // Hold the dispatch loop on an overlapping duplicate's reply while
        // the original Provider finishes and the lease closes.
        let (reply, blocked) = std::sync::mpsc::sync_channel(0);
        sender
            .try_send(crate::runtime::Job::Invoke {
                step: "end".into(),
                native_environment: None,
                reply,
            })
            .unwrap();
        fs::write(directory.path().join("finish"), "").unwrap();
        wait_for(|| cancelled.load(Ordering::Acquire));
        assert!(!first.is_finished());
        code(invoke(), "native_event_closed");
        assert!(
            f.runtime.events.lock().unwrap().contains_key(&event_id),
            "event retired before the duplicate was rejected"
        );
        drop(blocked);
        assert_eq!(first.join().unwrap().unwrap()["code"], 0);
    });
    assert!(f.runtime.events.lock().unwrap().is_empty());
    code(invoke(), "native_event_closed");
    assert_eq!(fs::read_to_string(calls).unwrap(), "end\n");
    f.call(RegistrationCommand::Release { handle: h }).unwrap();
}

#[test]
fn semantic_lifecycle_dispatch_retains_actual_reasons_and_scope_identity() {
    let (f, h, id) = lifecycle_scope(
        json!({
            "transport":{"type":"stdio","location":"agent",
                "argv":["/usr/bin/python3","-c",
                    "import json, sys; value = json.load(sys.stdin); print('true' if value['native'].get('reason') == 'timeout' else 'false')"]},
            "timeout_ms":3000,"max_output_bytes":32
        }),
        json!({
            "session.start":{"enabled":true,"steps":[
                {"id":"start","provider":"gate","effects":["observe"],"on_error":"report"}]},
            "turn.stop":{"enabled":true,"steps":[
                {"id":"inspect","provider":"gate","effects":["observe"],"on_error":"report"},
                {"id":"stop","provider":"gate","effects":["block"],"on_error":"block"}]},
            "session.end":{"enabled":true,"steps":[
                {"id":"end","provider":"gate","effects":["observe"],"on_error":"report"}]}
        }),
    );
    let deadline = || Instant::now() + Duration::from_secs(5);
    let invoke = |event: &str, step: &str, reason: Option<&str>, attempt: Option<&str>| {
        let mut native =
            json!({"api_version":"aw-hook-source/v1","event":event,"session_id":"session"});
        if let Some(reason) = reason {
            native["reason"] = json!(reason);
        }
        if let Some(attempt) = attempt {
            native["turn_id"] = json!("turn");
            native["attempt_id"] = json!(attempt);
        }
        let operation = Operation::SdkCallback {
            instance_id: id.clone(),
            event: event.into(),
            step_id: step.into(),
            native_input: native,
            close: false,
        };
        f.runtime
            .authorize_registration_peer(
                &operation,
                Some(&Process::read(std::process::id()).unwrap()),
            )
            .unwrap();
        f.runtime
            .handle(operation, deadline(), &AtomicBool::new(false))
    };

    assert_eq!(
        invoke("session.start", "start", None, None).unwrap()["code"],
        0
    );
    for (reason, attempt, expected) in [
        ("completed", "one", 0),
        ("denied", "two", 0),
        ("error", "three", 0),
        ("timeout", "four", 2),
    ] {
        assert_eq!(
            invoke("turn.stop", "inspect", Some(reason), Some(attempt)).unwrap()["code"],
            0
        );
        assert_eq!(
            invoke("turn.stop", "stop", Some(reason), Some(attempt)).unwrap()["code"],
            expected
        );
    }
    assert!(invoke("turn.stop", "stop", Some("timeout"), Some("four")).is_err());
    assert_eq!(
        invoke("session.end", "end", Some("cancelled"), None).unwrap()["code"],
        0
    );
    f.call(RegistrationCommand::Release { handle: h.clone() })
        .unwrap();

    let plans: Vec<_> = fs::read_dir(f.directory.path().join("audit"))
        .unwrap()
        .filter_map(|entry| fs::read_to_string(entry.unwrap().path()).ok())
        .flat_map(|data| data.lines().map(str::to_owned).collect::<Vec<_>>())
        .filter_map(|line| serde_json::from_str::<Value>(&line).ok())
        .filter(|line| line["record"]["plan"]["kind"] == "event")
        .map(|line| line["record"]["plan"]["event"].clone())
        .collect();
    assert_eq!(plans.len(), 6, "{plans:?}");
    for event in &plans {
        assert_eq!(event["session_id"], "session");
        assert_eq!(event["task_id"], id);
        assert_eq!(event["parent_instance_id"], h.binding.instance_id);
        assert_eq!(event["process"]["pid"], std::process::id());
    }
    for reason in ["completed", "denied", "error", "timeout", "cancelled"] {
        assert!(
            plans.iter().any(|event| event["reason"] == reason),
            "{reason}"
        );
    }
}

#[test]
fn legacy_scope_admission_requires_the_worker_or_its_direct_cli_child() {
    let f = Fixture::new();
    let command = f.command("legacy");
    let RegistrationCommand::Register {
        target,
        capabilities,
        cwd,
        environment,
        ..
    } = command
    else {
        unreachable!()
    };
    let bound = f
        .runtime
        .handle(
            Operation::Bind {
                target,
                capabilities,
                cwd,
                environment,
            },
            Instant::now() + Duration::from_secs(5),
            &AtomicBool::new(false),
        )
        .unwrap();
    let root = bound["instance_id"].as_str().unwrap();
    f.runtime
        .handle(
            Operation::OwnInstance {
                instance_id: root.into(),
                pid: std::process::id(),
            },
            Instant::now() + Duration::from_secs(5),
            &AtomicBool::new(false),
        )
        .unwrap();
    let operation = |pid| Operation::OpenScope {
        parent_id: root.into(),
        pid,
        cwd: f.directory.path().to_str().unwrap().into(),
        environment: BTreeMap::new(),
    };
    let mut worker = std::process::Command::new("sleep")
        .arg("10")
        .spawn()
        .unwrap();
    let mut sibling = std::process::Command::new("sleep")
        .arg("10")
        .spawn()
        .unwrap();
    let rejected = f.runtime.authorize_semantic_peer(
        root,
        &operation(worker.id()),
        &Process::read(sibling.id()).unwrap(),
    );
    let accepted = f.runtime.authorize_semantic_peer(
        root,
        &operation(worker.id()),
        &Process::read(worker.id()).unwrap(),
    );
    worker.kill().unwrap();
    worker.wait().unwrap();
    sibling.kill().unwrap();
    sibling.wait().unwrap();
    assert!(rejected.is_err());
    accepted.unwrap();
}

#[test]
fn a_long_lived_scope_retires_more_than_one_thousand_stops_and_fences_replays() {
    let (fixture, registration, id) = lifecycle_scope(
        json!({
            "transport":{"type":"stdio","location":"agent","argv":["/bin/sh","-c","cat >/dev/null; printf false"]},
            "timeout_ms":3000,"max_output_bytes":32
        }),
        json!({"turn.stop":{"enabled":true,"steps":[
            {"id":"stop","provider":"gate","effects":["block"],"on_error":"block"}
        ]}}),
    );
    let call = |turn: u32, close: bool| {
        let native = json!({
            "api_version":"aw-hook-source/v1","event":"turn.stop","session_id":"session",
            "turn_id":turn.to_string(),"reason":"completed"
        });
        fixture.runtime.sdk_callback(
            &id,
            "turn.stop",
            "stop",
            native,
            close,
            Instant::now() + Duration::from_secs(5),
            None,
        )
    };
    assert_eq!(call(0, true).unwrap()["code"], 0);
    for sequence in 1..=1026 {
        assert_eq!(call(sequence, false).unwrap()["code"], 0, "{sequence}");
    }

    // Sequence 1's lease is gone. Its original frame still cannot replay,
    // and cancellation before the first open also reserves the identity.
    for turn in [0, 1] {
        assert!(matches!(
            call(turn, false),
            Err(crate::Error::Rejected(code)) if code == "native_event_closed"
        ));
    }
    assert_eq!(call(1027, false).unwrap()["code"], 0);
    fixture
        .call(RegistrationCommand::Release {
            handle: registration,
        })
        .unwrap();

    let completed = fs::read_dir(fixture.directory.path().join("audit"))
        .unwrap()
        .filter_map(|entry| fs::read_to_string(entry.unwrap().path()).ok())
        .filter(|journal| {
            journal.lines().any(|line| {
                serde_json::from_str::<Value>(line).is_ok_and(|record| {
                    record["record"]["phase"] == "completed"
                        && record["record"]["call"]["step_id"] == "stop"
                })
            })
        })
        .count();
    assert_eq!(completed, 1027);
}

#[test]
fn compaction_observes_each_attempt_once() {
    let output = tempfile::NamedTempFile::new().unwrap();
    let (f, h, id) = lifecycle_scope(
        json!({
            "transport":{"type":"stdio","location":"agent","argv":["/bin/sh","-c",
                "cat >> \"$1\"; echo >> \"$1\"; printf invalid", "observe",output.path()]},
            "timeout_ms":3000,"max_output_bytes":32
        }),
        json!({"compact.before":{"enabled":true,"steps":[
            {"id":"observe","provider":"gate","effects":["observe"],"on_error":"report"}
        ]}}),
    );
    let invoke = |session: &str, operation: &str| {
        f.runtime.sdk_callback(
            &id,
            "compact.before",
            "observe",
            json!({
                "api_version":"aw-hook-source/v1","event":"compact.before","session_id":session,
                "compaction":{"id":operation,"trigger":"automatic"}
            }),
            false,
            Instant::now() + Duration::from_secs(5),
            None,
        )
    };
    // Even malformed observer output is reported without vetoing compaction.
    let first = invoke("a", "one").unwrap();
    assert_eq!(first["code"], 0);
    assert!(!first["stderr"].as_array().unwrap().is_empty());
    assert!(invoke("a", "one").is_err());
    assert_eq!(invoke("a", "two").unwrap()["code"], 0);
    assert_eq!(invoke("b", "one").unwrap()["code"], 0);
    let events: Vec<Value> = fs::read_to_string(output.path())
        .unwrap()
        .lines()
        .filter(|line| !line.is_empty())
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(events.len(), 3, "{events:?}");
    assert_eq!(
        events[0]["compaction"],
        json!({"id":"one","trigger":"automatic"})
    );
    assert_eq!(events[0]["native"], json!({}));
    assert_eq!(events[0]["agent"]["instance_id"], id);
    f.call(RegistrationCommand::Release { handle: h }).unwrap();
}
