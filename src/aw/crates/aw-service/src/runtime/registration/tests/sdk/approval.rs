//! Exercise the same peer-checked broker for multiple independent SDK roots.
use super::*;

const RPC_TIMEOUT: Duration = Duration::from_secs(5);

fn fixture() -> Fixture {
    let mut f = Fixture::new();
    let mut doc: Value = serde_json::from_slice(&f.runtime.bytes).unwrap();
    doc["spec"]["agents"]["target"]["adapter"] = json!("sdk");
    f.runtime = Runtime::new(
        serde_json::to_vec(&doc).unwrap(),
        &f.directory.path().join("approvals"),
        Arc::new(AtomicBool::new(false)),
    )
    .unwrap();
    f
}

fn setup(f: &Fixture, key: &str, timeout: u64) -> (String, String) {
    setup_with_shadow(f, key, timeout, false)
}

fn setup_with_shadow(f: &Fixture, key: &str, timeout: u64, shadow: bool) -> (String, String) {
    let mut registration = command(f, key, Availability::Required);
    let RegistrationCommand::RegisterSdk {
        config,
        capabilities,
        ..
    } = &mut registration
    else {
        unreachable!()
    };
    let mut doc: Value = serde_json::from_slice(&f.runtime.bytes).unwrap();
    doc["spec"]["agents"]["target"]["adapter"] = json!("sdk");
    doc["spec"]["events"] = json!({
        "tool.before":{"enabled":true,"approval_timeout_ms":timeout,"steps":[
            {"id":"confirm","provider":"policy","operation":"confirm","effects":["ask"],"on_error":"block"},
            {"id":"wrap","provider":"policy","operation":"wrap","effects":["replace_input"],"on_error":"block"}]},
        "permission.request":{"enabled":true,"match":{"tools":["native:sdk:Shell"]},"approval_timeout_ms":timeout,"steps":[
            {"id":"check","provider":"policy","operation":"permission","effects":["block"],"on_error":"block"}]}
    });
    if shadow {
        doc["spec"]["events"]["tool.before"]["steps"][1] = json!({
            "id":"watch","provider":"policy","operation":"observe","mode":"shadow",
            "effects":["observe"],"on_error":"report"
        });
    }
    *config = Some(doc.to_string());
    capabilities.adapter = "sdk".into();
    capabilities.version = "aw-hook-source/v1".into();
    capabilities.entrypoint = "application".into();
    capabilities.post_permission = true;
    capabilities.events = BTreeMap::from([
        (
            "tool.before".into(),
            vec!["block".into(), "ask".into(), "replace_input".into()],
        ),
        (
            "permission.request".into(),
            vec!["block".into(), "ask".into()],
        ),
    ]);
    if shadow {
        capabilities
            .events
            .get_mut("tool.before")
            .unwrap()
            .push("observe".into());
    }
    let (h, scope) = registered_task(f, registration);
    (h.binding.instance_id, scope)
}

fn run(f: &Fixture, op: Operation) -> Result<Value> {
    f.runtime
        .authorize_registration_peer(&op, Some(&Process::read(std::process::id())?))?;
    f.runtime
        .handle(op, Instant::now() + RPC_TIMEOUT, &AtomicBool::new(false))
}

fn emit(
    f: &Fixture,
    scope: &str,
    session: &str,
    event: &str,
    step: &str,
    close: bool,
) -> Result<Value> {
    run(
        f,
        Operation::SdkCallback {
            instance_id: scope.into(),
            event: event.into(),
            step_id: step.into(),
            close,
            native_input: json!({"api_version":"aw-hook-source/v1","event":event,"name":"Shell","session_id":session,
        "call_id":"call","input":{"command":"date"},"raw_input_json":r#"{"command":"date"}"#,"cwd":"/tmp"}),
        },
    )
}

fn next(f: &Fixture, root: &str, active: Vec<String>) -> Value {
    run(
        f,
        Operation::ApprovalNext {
            instance_id: root.into(),
            active,
        },
    )
    .unwrap()
}

fn answer(f: &Fixture, root: &str, id: &str, decision: &str) -> Result<Value> {
    run(
        f,
        Operation::ApprovalReply {
            instance_id: root.into(),
            response: json!({"version":aw_contracts::approval::VERSION,"requestId":id,"decision":decision}),
        },
    )
}

fn poll(f: &Fixture, scope: &str, held: &Value, cwd: Value) -> Result<Value> {
    run(
        f,
        Operation::ApprovalPoll {
            instance_id: scope.into(),
            event_id: held["event_id"].as_str().unwrap().into(),
            request_id: held["approval_pending"].as_str().unwrap().into(),
            raw_input_json: r#"{"command":"date"}"#.into(),
            cwd,
        },
    )
}

#[test]
fn approval_is_scoped_single_use_and_resumes_the_same_tool_chain() {
    let f = fixture();
    let (root, a) = setup(&f, "root-a", 10000);
    let (other, b) = setup(&f, "root-b", 5000);
    let held = emit(&f, &a, "one", "tool.before", "confirm", false).unwrap();
    // The event deadline is capped by the opening RPC. Keep the approval pending past it.
    let past_open_deadline = Instant::now() + RPC_TIMEOUT;
    let request_id = held["approval_pending"].as_str().unwrap();
    loop {
        assert_eq!(
            poll(&f, &a, &held, json!("/tmp")).unwrap()["approval_pending"],
            request_id
        );
        if Instant::now() >= past_open_deadline {
            break;
        }
        std::thread::sleep(Duration::from_millis(200));
    }
    assert_eq!(
        emit(&f, &b, "deny", "permission.request", "check", false).unwrap()["code"],
        2
    );
    assert!(next(&f, &other, vec![])["request"].is_null());
    assert_eq!(
        emit(&f, &b, "two", "permission.request", "check", false).unwrap()["code"],
        0
    );
    let second = emit(
        &f,
        &b,
        "two",
        "permission.request",
        aw_core::routes::PERMISSION_STEP,
        false,
    )
    .unwrap();
    assert_eq!(next(&f, &other, vec![])["request"]["sessionId"], "two");
    assert!(answer(&f, &other, request_id, "allow_once").is_err());
    assert!(poll(&f, &b, &held, json!("/tmp")).is_err());
    let lost = next(&f, &root, vec![])["request"].clone();
    assert_eq!(lost["requestId"], request_id);
    assert_eq!(next(&f, &root, vec![])["request"], lost);
    assert!(next(&f, &root, vec![request_id.into()])["request"].is_null());
    assert!(emit(&f, &a, "one", "tool.before", "wrap", false).is_err());
    answer(&f, &root, request_id, "allow_once").unwrap();
    assert!(answer(&f, &root, request_id, "reject_once").is_err());
    assert_eq!(
        poll(&f, &a, &held, json!("/tmp")).unwrap()["decision"],
        "allow_once"
    );
    assert_eq!(
        emit(&f, &a, "one", "tool.before", "wrap", false).unwrap()["directive"]["input"]["command"],
        "sandbox date"
    );
    assert!(poll(&f, &a, &held, json!("/tmp")).is_err());
    let second_id = second["approval_pending"].as_str().unwrap();
    answer(&f, &other, second_id, "reject_once").unwrap();
    assert_eq!(
        poll(&f, &b, &second, json!("/tmp")).unwrap()["reason_code"],
        "approval_rejected"
    );
}

#[test]
fn close_expiry_cancel_and_changed_snapshot_deny_the_held_call() {
    let f = fixture();
    let (root, scope) = setup(&f, "expiry", 350);
    for (session, reason) in [
        ("expired", "approval_expired"),
        ("cancel", "approval_cancelled"),
        ("changed", "approval_snapshot_changed"),
        ("close", ""),
    ] {
        let held = emit(&f, &scope, session, "tool.before", "confirm", false).unwrap();
        let id = held["approval_pending"].as_str().unwrap();
        assert_eq!(next(&f, &root, vec![])["request"]["requestId"], id);
        match session {
            "expired" => {
                std::thread::sleep(Duration::from_millis(400));
                assert!(answer(&f, &root, id, "allow_once").is_err());
            }
            "close" => {
                emit(&f, &scope, session, "tool.before", "confirm", true).unwrap();
                assert_eq!(next(&f, &root, vec![id.into()])["cancelled"], json!([id]));
                assert!(answer(&f, &root, id, "allow_once").is_err());
                continue;
            }
            "cancel" => {
                answer(&f, &root, id, "cancelled").unwrap();
            }
            _ => {
                answer(&f, &root, id, "allow_once").unwrap();
            }
        }
        let cwd = if session == "changed" {
            Value::Null
        } else {
            json!("/tmp")
        };
        assert_eq!(poll(&f, &scope, &held, cwd).unwrap()["reason_code"], reason);
        assert!(emit(&f, &scope, session, "tool.before", "wrap", false).is_err());
        assert!(!f.directory.path().join("wrapped").exists());
    }
}

#[test]
fn replies_require_the_live_presenter_process_and_original_owner_revision() {
    let f = fixture();
    let (root, scope) = setup(&f, "initial", 6000);
    let (other, _) = setup(&f, "changed", 5000);
    let held = emit(&f, &scope, "revision", "tool.before", "confirm", false).unwrap();
    let id = held["approval_pending"].as_str().unwrap();
    let request = next(&f, &root, vec![])["request"].clone();
    assert_eq!(request["requestId"], id);
    let peer = Process::read(std::process::id()).unwrap();
    let mut foreign = std::process::Command::new("sleep")
        .arg("5")
        .spawn()
        .unwrap();
    let child = Process::read(foreign.id()).unwrap();
    let op = Operation::ApprovalNext {
        instance_id: root.clone(),
        active: vec![],
    };
    let authorized = f.runtime.authorize_registration_peer(&op, Some(&child));
    foreign.kill().unwrap();
    foreign.wait().unwrap();
    assert!(authorized.is_err());
    assert!(f
        .runtime
        .authorize_registration_peer(&op, Some(&peer))
        .is_ok());

    // Replace the owner's policy while retaining the child's original Host.
    let mut instances = f.runtime.instances.lock().unwrap();
    let revised = instances[&other].as_ref().unwrap().host.clone();
    instances.get_mut(&root).unwrap().as_mut().unwrap().host = revised;
    drop(instances);
    let withdrawn = next(&f, &root, vec![id.into()]);
    assert!(withdrawn["request"].is_null());
    assert_eq!(withdrawn["cancelled"], json!([id]));
    assert!(answer(&f, &root, id, "allow_once").is_err());
    assert_eq!(
        poll(&f, &scope, &held, json!("/tmp")).unwrap()["reason_code"],
        "approval_cancelled"
    );
    emit(&f, &scope, "revision", "tool.before", "confirm", true).unwrap();
}

#[test]
fn withdrawn_caller_lease_retires_without_a_socket_worker() {
    let f = fixture();
    let (root, scope) = setup(&f, "disconnect", 6000);
    let held = emit(&f, &scope, "lost", "tool.before", "confirm", false).unwrap();
    let id = held["approval_pending"].as_str().unwrap();
    assert_eq!(next(&f, &root, vec![])["request"]["requestId"], id);
    std::thread::sleep(Duration::from_millis(3100));
    assert_eq!(next(&f, &root, vec![id.into()])["cancelled"], json!([id]));
    assert!(answer(&f, &root, id, "allow_once").is_err());
    assert!(!f.directory.path().join("wrapped").exists());
}

#[test]
fn synthetic_prompt_honors_the_permission_event_tool_selector() {
    let f = fixture();
    let (root, scope) = setup(&f, "selected", 6000);
    for step in ["check", aw_core::routes::PERMISSION_STEP] {
        let reply = run(
            &f,
            Operation::SdkCallback {
                instance_id: scope.clone(),
                event: "permission.request".into(),
                step_id: step.into(),
                close: false,
                native_input: json!({"api_version":"aw-hook-source/v1","event":"permission.request",
                "name":"Read","session_id":"session","call_id":"read","input":{},
                "raw_input_json":"{}","cwd":null}),
            },
        )
        .unwrap();
        assert_eq!(reply["code"], 0);
    }
    assert!(next(&f, &root, vec![])["request"].is_null());
}

fn manual_prompt(f: &Fixture, scope: &str, name: &str) -> String {
    let native = json!({"api_version":"aw-hook-source/v1","event":"permission.request",
        "name":name,"session_id":"manual","call_id":"call","input":{"command":"date"},
        "raw_input_json":r#"{"command":"date"}"#,"cwd":"/tmp"});
    let event = aw_adapter::select("sdk")
        .unwrap()
        .normalize(
            &aw_adapter::NativeContext {
                target: "target".into(),
                instance_id: scope.into(),
                cwd: f.directory.path().into(),
            },
            "permission.request",
            &native,
        )
        .unwrap();
    let handle = run(
        f,
        Operation::OpenEvent {
            instance_id: scope.into(),
            event,
            result_status: None,
        },
    )
    .unwrap();
    handle["event_id"].as_str().unwrap().to_owned()
}

fn invoke(f: &Fixture, scope: &str, key: &str, step: &str) -> Result<Value> {
    run(
        f,
        Operation::InvokeStep {
            instance_id: scope.into(),
            event_id: key.into(),
            step_id: step.into(),
            native_environment: None,
        },
    )
}

#[test]
fn manual_permission_step_is_claimed_once_even_when_unselected() {
    use aw_core::routes::PERMISSION_STEP;
    let f = fixture();
    let (root, scope) = setup(&f, "manual", 6000);
    for tool in ["Shell", "Read"] {
        let key = manual_prompt(&f, &scope, tool);
        invoke(&f, &scope, &key, "check").unwrap();
        let held = invoke(&f, &scope, &key, PERMISSION_STEP).unwrap();
        if tool == "Shell" {
            let request = next(&f, &root, vec![]);
            let id = request["request"]["requestId"].as_str().unwrap();
            answer(&f, &root, id, "allow_once").unwrap();
            assert_eq!(
                poll(&f, &scope, &held, json!("/tmp")).unwrap()["decision"],
                "allow_once"
            );
        }
        code(
            invoke(&f, &scope, &key, PERMISSION_STEP),
            "approval_step_order",
        );
        assert!(next(&f, &root, vec![])["request"].is_null());
        run(
            &f,
            Operation::CloseEvent {
                instance_id: scope.clone(),
                event_id: key,
            },
        )
        .unwrap();
    }
}

#[test]
fn failed_call_spawn_returns_the_slot_and_keeps_the_service_available() {
    let f = fixture();
    let (_, scope) = setup(&f, "spawn", 6000);
    let key = manual_prompt(&f, &scope, "Shell");
    f.runtime
        .resources
        .fail_call_spawn
        .store(true, Ordering::Relaxed);
    code(invoke(&f, &scope, &key, "check"), "call_limit");
    code(
        invoke(&f, &scope, &key, aw_core::routes::PERMISSION_STEP),
        "approval_step_order",
    );
    let status = run(&f, Operation::Status).unwrap();
    assert_eq!(status["resources"]["usage"]["calls"], 0);
    assert_eq!(status["resources"]["rejection_reasons"]["call_limit"], 1);
    assert!(!f.directory.path().join("invoked").exists());
    run(
        &f,
        Operation::CloseEvent {
            instance_id: scope.clone(),
            event_id: key,
        },
    )
    .unwrap();
    let key = manual_prompt(&f, &scope, "Shell");
    assert_eq!(invoke(&f, &scope, &key, "check").unwrap()["status"], "ok");
    run(
        &f,
        Operation::CloseEvent {
            instance_id: scope,
            event_id: key,
        },
    )
    .unwrap();
}

#[test]
fn failed_resume_admission_pairs_the_request_with_one_cancellation() {
    let f = fixture();
    check_failed_admission(&f, false);
    check_failed_admission(&f, true);
}

fn check_failed_admission(f: &Fixture, expired: bool) {
    let name = if expired { "expired" } else { "closing" };
    let (root, scope) = setup_with_shadow(f, name, 6000, expired);
    let held = emit(f, &scope, "closing", "tool.before", "confirm", false).unwrap();
    let key = held["event_id"].as_str().unwrap();
    let id = held["approval_pending"].as_str().unwrap();
    assert_eq!(next(f, &root, vec![])["request"]["requestId"], id);
    answer(f, &root, id, "allow_once").unwrap();
    f.runtime
        .instances
        .lock()
        .unwrap()
        .get_mut(&scope)
        .unwrap()
        .as_mut()
        .unwrap()
        .closing = true;
    f.runtime
        .approvals
        .expire_caller_on_resume
        .store(expired, Ordering::Relaxed);
    code(
        poll(f, &scope, &held, json!("/tmp")),
        "unknown_or_draining_instance",
    );
    wait_for(|| f.runtime.audit.read(key).unwrap()["terminal"] == true);
    let audit = f.runtime.audit.read(key).unwrap();
    let records: Vec<_> = audit["records"]
        .as_array()
        .unwrap()
        .iter()
        .map(|row| &row["record"])
        .filter(|row| row["request_id"] == id)
        .collect();
    assert_eq!(records.len(), 2);
    assert_eq!(records[0]["phase"], "approval_requested");
    assert_eq!(records[1]["phase"], "approval_resolved");
    assert_eq!(records[1]["decision"], "approval_cancelled");
    assert_eq!(records[1]["digest"], records[0]["digest"]);
    if expired {
        assert_shadow_reason(f, key, "approval_cancelled");
    }
    assert!(!f.directory.path().join("wrapped").exists());
}

#[test]
fn skipped_shadow_retains_the_presenter_decision() {
    let f = fixture();
    let (root, scope) = setup_with_shadow(&f, "shadow", 6000, true);
    for (decision, reason) in [
        ("reject_once", "approval_rejected"),
        ("cancelled", "approval_cancelled"),
    ] {
        let held = emit(&f, &scope, decision, "tool.before", "confirm", false).unwrap();
        let key = held["event_id"].as_str().unwrap();
        let id = held["approval_pending"].as_str().unwrap();
        assert_eq!(next(&f, &root, vec![])["request"]["requestId"], id);
        answer(&f, &root, id, decision).unwrap();
        assert_eq!(
            poll(&f, &scope, &held, json!("/tmp")).unwrap()["reason_code"],
            reason
        );
        assert_shadow_reason(&f, key, reason);
    }
}

fn assert_shadow_reason(f: &Fixture, key: &str, reason: &str) {
    wait_for(|| f.runtime.audit.read(key).unwrap()["shadow_records"].is_array());
    let audit = f.runtime.audit.read(key).unwrap();
    let record = &audit["shadow_records"][1]["record"];
    assert_eq!(record["status"], "not_evaluated");
    assert_eq!(record["reason"], reason);
}

#[test]
fn caller_lease_expiry_before_resume_cancels_the_shadow_check() {
    let f = fixture();
    let (_, scope) = setup_with_shadow(&f, "lease", 6000, true);
    let held = emit(&f, &scope, "lease", "tool.before", "confirm", false).unwrap();
    let key = held["event_id"].as_str().unwrap();
    let mut unknown = held.clone();
    unknown["approval_pending"] = json!("unknown");
    code(
        poll(&f, &scope, &unknown, json!("/tmp")),
        "approval_unknown",
    );
    // Expire the lease at dequeue so idle retirement cannot win the race.
    f.runtime
        .approvals
        .expire_caller_on_resume
        .store(true, Ordering::Relaxed);
    let reply = poll(&f, &scope, &held, json!("/tmp")).unwrap();
    assert_eq!(reply["decision"], "block");
    assert_eq!(reply["reason_code"], "approval_cancelled");
    wait_for(|| f.runtime.audit.read(key).unwrap()["terminal"] == true);
    let audit = f.runtime.audit.read(key).unwrap();
    let resolved = audit["records"]
        .as_array()
        .unwrap()
        .iter()
        .map(|row| &row["record"])
        .find(|row| row["phase"] == "approval_resolved")
        .unwrap();
    assert_eq!(resolved["request_id"], held["approval_pending"]);
    assert_eq!(resolved["decision"], "approval_cancelled");
    assert_shadow_reason(&f, key, "approval_cancelled");
}

#[test]
fn skipped_shadow_retains_approval_expiry_and_snapshot_changes() {
    let f = fixture();
    for (session, timeout, reason) in [
        ("expired", 100, "approval_expired"),
        ("changed", 6000, "approval_snapshot_changed"),
    ] {
        let (_, scope) = setup_with_shadow(&f, session, timeout, true);
        let held = emit(&f, &scope, session, "tool.before", "confirm", false).unwrap();
        let cwd = if session == "expired" {
            std::thread::sleep(Duration::from_millis(timeout));
            json!("/tmp")
        } else {
            Value::Null
        };
        assert_eq!(poll(&f, &scope, &held, cwd).unwrap()["reason_code"], reason);
        assert_shadow_reason(&f, held["event_id"].as_str().unwrap(), reason);
    }
}
