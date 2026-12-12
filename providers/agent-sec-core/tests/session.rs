//! Registry and lifecycle contracts through the public Provider protocol.
use aw_provider::{IdentityContext, Protocol, Provenance, VERSION};
use serde_json::{json, Value};
use std::fs;
use std::os::unix::fs::{symlink, PermissionsExt};
use std::path::Path;
use std::time::Duration;
#[path = "support/session_dir.rs"]
mod session_dir;
use session_dir::SessionDir;

fn run(request: Value) -> Value {
    let input = if request["method"] == "invoke" && request.get("input_digest").is_none() {
        let protocol = Protocol::new().unwrap();
        let bound = if request.get("identity").is_some() {
            protocol.bind_invocation(request)
        } else {
            let context = IdentityContext {
                instance_id: request["event"]["agent"]["instance_id"]
                    .as_str()
                    .unwrap()
                    .into(),
                startup_generation: Some("generation".into()),
                provenance: Provenance::PeerVerified,
                task_id: None,
            };
            protocol.bind_runtime_invocation(request, &context)
        };
        bound.unwrap().as_value().clone()
    } else {
        request
    };
    let bytes = serde_json::to_vec(&input).unwrap();
    let mut output = Vec::new();
    aw_provider_sec_core::run(
        &mut bytes.as_slice(),
        &mut output,
        Path::new("/unused"),
        Path::new("/unused.sock"),
        Duration::from_secs(5),
    )
    .unwrap();
    serde_json::from_slice(&output).unwrap()
}

fn request(path: &Path, event: &str, id: &str) -> Value {
    json!({"api_version":VERSION,"method":"invoke","request_id":"bind",
        "operation":"bind_session","config_revision":"a".repeat(64),
        "budget_ms":5000,"allowed_effects":["observe"],
        "config":{"mode":"observe","version":1,"session":{"registry_path":path}},
        "event":{"name":event,"agent":{"adapter":"qwenpaw","binding_id":"app","instance_id":"app-1"},
            "session_id":id,"cwd":"/workspace","native":{}}})
}

fn contents(path: &Path) -> Value {
    serde_json::from_slice(&fs::read(path).unwrap()).unwrap()
}

#[test]
fn offline_discovery_and_config() {
    let reply = run(json!({"api_version":VERSION,"request_id":"describe","method":"describe"}));
    assert!(reply["operations"].as_array().unwrap().contains(&json!({
        "name":"bind_session","events":["session.start","session.end"],"effects":["observe"]})));
    let mut check = json!({"api_version":VERSION,"request_id":"validate","method":"validate_config",
        "config":{"version":1,"mode":"observe","session":{"registry_path":"/private/registry"}}});
    assert_eq!(run(check.clone())["status"], "ok");
    for invalid in [
        json!({"registry_path":"relative"}),
        json!({"registry_path":"/ok","require_policy_receipt":true}),
        json!({"registry_path":"/ok","notify_daemon":true,"require_policy_receipt":null}),
        json!({"registry_path":"/ok","notify_daemon":true,"require_policy_receipt":" "}),
        json!({"registry_path":"/ok","unexpected":1}),
    ] {
        check["config"]["session"] = invalid;
        assert_eq!(run(check.clone())["error_code"], "invalid_config");
    }
}

#[test]
fn local_binding_does_not_require_a_daemon_backend_identity() {
    let dir = SessionDir::new();
    let path = dir.path().join("registry");
    let local = Protocol::new()
        .unwrap()
        .bind_invocation(request(&path, "session.start", "local"))
        .unwrap()
        .as_value()
        .clone();
    assert!(local["identity"]["session"]["binding_generation"].is_null());
    assert_eq!(run(local)["status"], "ok");
    let end = Protocol::new()
        .unwrap()
        .bind_invocation(request(&path, "session.end", "local"))
        .unwrap()
        .as_value()
        .clone();
    assert_eq!(run(end)["status"], "ok");
}

#[test]
fn concurrent_retries_retirement_and_exhaustion() {
    let dir = SessionDir::new();
    let path = dir.path().join("sessions.json");
    std::thread::scope(|s| {
        for id in ["one", "one", "two", "three", "four", "two"] {
            let path = &path;
            s.spawn(move || {
                assert_eq!(
                    run(request(path, "session.start", id))["effects"][0]["reason_code"],
                    "session_bound"
                )
            });
        }
    });
    let registry = contents(&path);
    assert_eq!(registry["next_slot"], 5);
    let mut slots: Vec<_> = registry["sessions"]
        .as_object()
        .unwrap()
        .values()
        .map(|b| b["slot"].as_u64().unwrap())
        .collect();
    slots.sort();
    assert_eq!(slots, [1, 2, 3, 4]);
    assert_eq!(
        fs::metadata(&path).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let mut conflict = request(&path, "session.start", "one");
    conflict["event"]["cwd"] = json!("/other");
    assert_eq!(run(conflict)["error_code"], "session_binding_conflict");
    for _ in 0..2 {
        assert_eq!(
            run(request(&path, "session.end", "one"))["effects"][0]["reason_code"],
            "session_ended"
        );
    }
    assert_eq!(
        run(request(&path, "session.start", "one"))["error_code"],
        "session_binding_conflict"
    );
    assert_eq!(run(request(&path, "session.start", "five"))["status"], "ok");
    let mut retired = contents(&path);
    assert_eq!(retired["sessions"]["app-1\0one"]["active"], false);
    assert_eq!(retired["sessions"]["app-1\0five"]["slot"], 5);
    retired["next_slot"] = json!(u32::MAX);
    fs::write(&path, retired.to_string()).unwrap();
    assert_eq!(run(request(&path, "session.start", "last"))["status"], "ok");
    assert_eq!(
        run(request(&path, "session.start", "extra"))["error_code"],
        "session_slots_exhausted"
    );
}

#[test]
fn retirement_requires_the_original_owner_even_before_activation() {
    for pending in [false, true] {
        let dir = SessionDir::new();
        let path = dir.path().join("registry");
        let mut start = request(&path, "session.start", "one");
        start["event"]["native"]["session_epoch"] = json!("first");
        start["config"]["session"]["notify_daemon"] = json!(pending);
        let reply = run(start.clone());
        if pending {
            assert_eq!(reply["error_code"], "daemon_transport_error");
        } else {
            assert_eq!(reply["status"], "ok");
        }
        let before = contents(&path);
        let mut end = start;
        end["event"]["name"] = json!("session.end");
        for pointer in [
            "/event/cwd",
            "/event/agent/adapter",
            "/event/agent/binding_id",
            "/event/agent/instance_id",
            "/event/native/session_epoch",
        ] {
            let mut conflicting = end.clone();
            *conflicting.pointer_mut(pointer).unwrap() = match pointer {
                "/event/cwd" => json!("/other"),
                "/event/agent/adapter" => json!("hermes"),
                _ => json!("other"),
            };
            // An attempted RPC to the missing socket would yield a transport error.
            conflicting["config"]["session"]["notify_daemon"] = json!(true);
            let expected = if pointer == "/event/agent/instance_id" {
                "session_unknown"
            } else {
                "session_binding_conflict"
            };
            assert_eq!(run(conflicting)["error_code"], expected);
            assert_eq!(contents(&path), before);
        }
        end["config"]["session"]["notify_daemon"] = json!(false);
        for _ in 0..2 {
            assert_eq!(
                run(end.clone())["effects"][0]["reason_code"],
                "session_ended"
            );
        }
        assert_eq!(contents(&path)["sessions"]["app-1\0one"]["active"], false);
        assert_eq!(contents(&path)["next_slot"], 2);
    }
}

#[test]
fn separate_instances_can_bind_and_retire_the_same_native_session() {
    let dir = SessionDir::new();
    let path = dir.path().join("registry");
    let first = request(&path, "session.start", "one");
    assert_eq!(run(first.clone())["status"], "ok");
    let mut previous = contents(&path);
    let row = previous["sessions"]
        .as_object_mut()
        .unwrap()
        .remove("app-1\0one")
        .unwrap();
    // An existing unscoped row still belongs to its recorded instance.
    previous["sessions"]["one"] = row;
    fs::write(&path, previous.to_string()).unwrap();
    let mut second = first.clone();
    second["event"]["agent"]["instance_id"] = json!("app-2");
    assert_eq!(run(second)["status"], "ok");
    let mut end = first;
    end["event"]["name"] = json!("session.end");
    assert_eq!(run(end)["status"], "ok");
    let rows = contents(&path);
    assert_eq!(rows["sessions"]["one"]["active"], false);
    assert_eq!(rows["sessions"]["app-2\0one"]["active"], true);
    assert_ne!(
        rows["sessions"]["one"]["slot"],
        rows["sessions"]["app-2\0one"]["slot"]
    );
}

#[test]
fn callback_deliveries_share_only_the_same_binding_epoch() {
    let dir = SessionDir::new();
    let path = dir.path().join("registry");
    let mut req = request(&path, "session.start", "one");
    req["event"]["native"] = json!({"session_binding_epoch":"binding", "session_epoch":"first"});
    assert_eq!(run(req.clone())["status"], "ok");
    let saved = contents(&path);
    assert_eq!(saved["sessions"]["app-1\0one"]["session_epoch"], "binding");
    req["event"]["native"]["session_epoch"] = json!("second");
    assert_eq!(run(req.clone())["status"], "ok");
    assert_eq!(contents(&path), saved);
    req["event"]["name"] = json!("session.end");
    req["event"]["native"]["session_binding_epoch"] = json!("foreign");
    assert_eq!(run(req.clone())["error_code"], "session_binding_conflict");
    assert_eq!(contents(&path), saved);
    req["event"]["native"]["session_binding_epoch"] = json!("binding");
    assert_eq!(run(req)["status"], "ok");
}
#[test]
fn root_instance_owns_one_session_across_callback_scopes() {
    let dir = SessionDir::new();
    let path = dir.path().join("registry");
    let start = request(&path, "session.start", "one");
    let identity = Protocol::new()
        .unwrap()
        .bind_runtime_invocation(
            start.clone(),
            &IdentityContext {
                instance_id: "app-1".into(),
                startup_generation: Some("generation".into()),
                provenance: Provenance::PeerVerified,
                task_id: None,
            },
        )
        .unwrap()
        .as_value()["identity"]
        .clone();
    assert_eq!(run(start)["status"], "ok");
    let scoped = |event: &str, scope: &str| {
        let mut request = request(&path, event, "one");
        request["event"]["agent"]["instance_id"] = json!(scope);
        request["identity"] = identity.clone();
        request["identity"]["invocation"]["task_id"] = json!(scope);
        request
    };
    assert_eq!(run(scoped("session.start", "scope-1"))["status"], "ok");
    assert_eq!(run(scoped("session.end", "scope-2"))["status"], "ok");
    let saved = contents(&path);
    assert_eq!(saved["next_slot"], 2);
    assert_eq!(saved["sessions"].as_object().unwrap().len(), 1);
    assert_eq!(saved["sessions"]["app-1\0one"]["instance_id"], "app-1");
    assert_eq!(saved["sessions"]["app-1\0one"]["active"], false);
}

#[test]
fn legacy_registry_is_read_once_and_saved_with_the_rollout_fence() {
    let dir = SessionDir::new();
    let path = dir.path().join("registry");
    assert_eq!(run(request(&path, "session.start", "one"))["status"], "ok");
    let mut legacy = contents(&path);
    legacy["version"] = json!("aw-sec-session-registry/v1alpha1");
    let row = legacy["sessions"]
        .as_object_mut()
        .unwrap()
        .remove("app-1\0one")
        .unwrap();
    legacy["sessions"]["one"] = row;
    fs::write(&path, legacy.to_string()).unwrap();
    assert_eq!(run(request(&path, "session.start", "one"))["status"], "ok");
    assert_eq!(run(request(&path, "session.start", "two"))["status"], "ok");
    let saved = contents(&path);
    assert_eq!(saved["version"], "aw-sec-session-registry/v1alpha2");
    assert_eq!(saved["sessions"]["one"]["slot"], 1);
    assert_eq!(saved["sessions"]["app-1\0two"]["slot"], 2);
}

#[test]
fn private_registry_and_lock_are_checked_before_use() {
    for lock in [false, true] {
        let dir = SessionDir::new();
        let path = dir.path().join("registry");
        let file = if lock {
            path.with_added_extension("lock")
        } else {
            path.clone()
        };
        let target = dir.path().join("target");
        fs::write(&target, "intact").unwrap();
        symlink(&target, &file).unwrap();
        assert_eq!(
            run(request(&path, "session.start", "one"))["status"],
            "error"
        );
        assert_eq!(fs::read_to_string(&target).unwrap(), "intact");
        fs::remove_file(&file).unwrap();
        fs::write(&file, "").unwrap();
        fs::set_permissions(&file, fs::Permissions::from_mode(0o660)).unwrap();
        assert_eq!(
            run(request(&path, "session.start", "one"))["error_code"],
            "session_registry_io"
        );
    }
}

#[test]
fn invalid_identity_and_unconfigured_binding() {
    let dir = SessionDir::new();
    let path = dir.path().join("registry");
    for id in ["control\nfield".to_string(), "界".repeat(200)] {
        assert_eq!(
            run(request(&path, "session.start", &id))["error_code"],
            "invalid_session_identity"
        );
    }
    let mut req = request(&path, "session.start", "one");
    req["config"] = json!({"version":1,"mode":"observe","skill":true});
    assert_eq!(run(req)["error_code"], "session_not_configured");
    assert!(!path.exists());
}

#[test]
fn failed_notification_reserves_an_unresolvable_slot() {
    let dir = SessionDir::new();
    let path = dir.path().join("registry");
    let mut req = request(&path, "session.start", "pending");
    req["config"]["session"]["notify_daemon"] = json!(true);
    for _ in 0..2 {
        assert_eq!(run(req.clone())["error_code"], "daemon_transport_error");
        let saved = contents(&path);
        assert_eq!(saved["next_slot"], 2);
        assert_eq!(saved["sessions"]["app-1\0pending"]["active"], false);
    }
}

#[test]
#[ignore = "requires AW_TEST_BINARY and an installed aw_sdk on the Python path"]
fn aw_cli_session_round_trip() {
    let dir = SessionDir::new();
    let registry = dir.path().join("registry");
    let state = dir.path().join("state");
    fs::create_dir(&state).unwrap();
    fs::set_permissions(&state, fs::Permissions::from_mode(0o700)).unwrap();
    let step = json!({"id":"bind","provider":"security","operation":"bind_session","effects":["observe"],"on_error":"report"});
    let hooks = json!({"enabled":true,"required":true,"steps":[step]});
    let config = json!({"apiVersion":"aw/v1alpha1","kind":"AWConfiguration",
    "metadata":{"name":"session-test"},"spec":{
        "daemon":{"startup":"external","endpoint":"auto","state_dir":state},
        "execution":{"guarantee":"native_hook","default_event_budget_ms":5000},
        "audit":{"enabled":true,"payload":"metadata_only"},
        "agents":{"app":{"adapter":"sdk","argv":["/bin/true"]}},
        "providers":{"security":{"protocol":"aw-provider/v1alpha2","timeout_ms":2000,"max_output_bytes":4096,
            "transport":{"type":"stdio","location":"agent","argv":[env!("CARGO_BIN_EXE_aw-provider-sec-core"),"--transport","daemon","--socket","/unused.sock"]},
            "config":{"mode":"observe","version":1,"session":{"registry_path":registry}}}},
        "events":{"session.start":hooks,"session.end":hooks}
    }});
    fs::write(dir.path().join("aw.json"), config.to_string()).unwrap();
    let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/session_app.py");
    let status = std::process::Command::new("python3")
        .arg(script)
        .current_dir(dir.path())
        .status()
        .unwrap();
    assert!(status.success());
    let saved = contents(&registry);
    let sessions = saved["sessions"].as_object().unwrap();
    let (key, binding) = sessions.iter().next().unwrap();
    assert_eq!(
        key,
        &format!("{}\0native", binding["instance_id"].as_str().unwrap())
    );
    assert_eq!(binding["slot"], 1);
    assert_eq!(binding["active"], false);
    assert_eq!(binding["cwd"], dir.path().to_str().unwrap());
}

#[cfg(feature = "testing")]
#[test]
fn notifications_publish_only_after_acknowledgement() {
    exercise_notification(false);
}

#[cfg(feature = "testing")]
#[test]
fn policy_receipts_gate_publication_and_confirm_removal() {
    exercise_notification(true);
}

#[cfg(feature = "testing")]
fn exercise_notification(require_receipt: bool) {
    use std::io::{BufRead, BufReader, Write};
    use std::os::unix::fs::MetadataExt;
    use std::os::unix::net::UnixListener;
    use std::process::{Command, Stdio};

    let dir = SessionDir::new();
    let registry = dir.path().join("registry");
    let socket = dir.path().join("daemon.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    for (event, active) in [("session.start", true), ("session.end", false)] {
        let mut req = request(&registry, event, "one");
        req["config"]["session"]["notify_daemon"] = json!(true);
        if require_receipt {
            req["config"]["session"]["require_policy_receipt"] = json!(true);
        }
        let bound = Protocol::new()
            .unwrap()
            .bind_runtime_invocation(
                req,
                &IdentityContext {
                    instance_id: "app-1".into(),
                    startup_generation: Some("generation".into()),
                    provenance: Provenance::PeerVerified,
                    task_id: None,
                },
            )
            .unwrap();
        let backend_session = bound.as_value()["identity"]["session"]["binding_generation"]
            .as_str()
            .unwrap()
            .to_owned();
        let mut child = Command::new(env!("CARGO_BIN_EXE_aw-provider-sec-core"))
            .args(["--transport", "daemon", "--socket"])
            .arg(&socket)
            .env(
                "AW_SEC_CORE_TEST_DAEMON_UID",
                fs::metadata(&socket).unwrap().uid().to_string(),
            )
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        serde_json::to_writer(child.stdin.take().unwrap(), bound.as_value()).unwrap();

        listener.set_nonblocking(true).unwrap();
        let deadline = std::time::Instant::now() + Duration::from_secs(5);
        let mut peer = loop {
            match listener.accept() {
                Ok((stream, _)) => break stream,
                Err(error)
                    if error.kind() == std::io::ErrorKind::WouldBlock
                        && std::time::Instant::now() < deadline =>
                {
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(error) => panic!("missing daemon request: {error}"),
            }
        };
        peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        let mut line = String::new();
        BufReader::new(&peer).read_line(&mut line).unwrap();
        let wire: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(wire["method"], "session.bind");
        assert_eq!(wire["params"]["session_id"], backend_session);
        assert_eq!(wire["params"]["binding"]["active"], active);
        assert_eq!(wire["params"]["binding"]["slot"], 1);
        assert_eq!(
            contents(&registry)["sessions"]["app-1\0one"]["active"],
            false
        );
        let binding = &wire["params"]["binding"];
        let result = if require_receipt {
            assert_eq!(wire["params"]["require_policy_receipt"], true);
            assert!(binding.get("receipt_session_id").is_none());
            json!({
                "status": if active { "installed" } else { "removed" },
                "session_id": backend_session,
                "slot": binding["slot"],
            })
        } else {
            assert!(wire["params"].get("require_policy_receipt").is_none());
            json!({})
        };
        writeln!(peer, "{}", json!({"requestId":"ack","result":result})).unwrap();
        drop(peer);
        let output = child.wait_with_output().unwrap();
        assert!(output.status.success());
        assert_eq!(
            serde_json::from_slice::<Value>(&output.stdout).unwrap()["status"],
            "ok"
        );
        assert_eq!(
            contents(&registry)["sessions"]["app-1\0one"]["active"],
            active
        );
    }
}
