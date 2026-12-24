//! Native exec-form startup uses the real service over a deterministic Qoder host.

#[path = "qoder_bootstrap/native_only.rs"]
mod native_only;
#[path = "qoder_bootstrap/occupancy.rs"]
mod occupancy;

use super::{
    attachment::{action, native_command, send_action, success, wait},
    support::{Fixture, Process, Service},
};
use serde_json::{json, Value};
use std::{fs, os::unix::fs::PermissionsExt, path::Path};

fn setup(fixture: &Fixture, remove: bool) -> Value {
    let mut command = fixture.command();
    command
        .args(["instance", "setup", "--config"])
        .arg(fixture.root.join("aw.json"))
        .args(["--agent", "qoder", "--directory"])
        .arg(fixture.root.join("startup"));
    if remove {
        command.arg("--remove");
    }
    success(fixture.run(command))
}

fn prepare(fixture: &Fixture) {
    let profile = fixture.root.join("home/.qoder");
    fs::create_dir(&profile).unwrap();
    fs::set_permissions(&profile, fs::Permissions::from_mode(0o700)).unwrap();
    fs::write(profile.join("settings.json"), br#"{"theme":"keep","hooks":{"SessionStart":[{"hooks":[{"type":"command","command":"/bin/true"}]}]}}"#).unwrap();
    fs::set_permissions(
        profile.join("settings.json"),
        fs::Permissions::from_mode(0o600),
    )
    .unwrap();
    fs::copy(
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/launcher/attach_host.py"),
        fixture.root.join("fake qoder"),
    )
    .unwrap();
    fs::set_permissions(
        fixture.root.join("fake qoder"),
        fs::Permissions::from_mode(0o700),
    )
    .unwrap();
}

fn deny_policy(fixture: &Fixture, document: &mut Value) {
    fixture.native(document, "deny", "block");
    document["spec"]["providers"]["deny"]["transport"]["argv"] = json!([
        "/bin/sh",
        "-c",
        "printf 'invoked\\n' >> \"$1\"; exit 2",
        "policy-fixture",
        fixture.root.join("deny-invocations")
    ]);
}

#[test]
fn native_print_startup_updates_and_releases_without_aw_run() {
    let fixture = Fixture::new();
    prepare(&fixture);
    let original = fs::read(fixture.root.join("home/.qoder/settings.json")).unwrap();
    let mut document = fixture.document();
    fixture.provider(&mut document);
    document["spec"]["events"] = json!({});
    for event in ["session.start", "session.end"] {
        document["spec"]["events"][event] = json!({"enabled":true,"required":true,
            "steps":[{"id":"session","provider":"policy","operation":"observe-session",
                "effects":["observe"],"on_error":"report"}]});
    }
    deny_policy(&fixture, &mut document);
    document["spec"]["events"]["tool.before"]["required"] = json!(true);
    let service = Service::start(&fixture, &document);
    setup(&fixture, false);
    let mut command = native_command(&fixture);
    command
        .args(["-p", "fixture"])
        .current_dir(&fixture.root)
        .env_remove("XDG_RUNTIME_DIR")
        .env("HOME", fixture.root.join("home"))
        .env("FAKE_ROOT", &fixture.root)
        .env("FAKE_NATIVE_START", "1")
        .env("FAKE_NATIVE_VERSION", "1.1.86")
        .env("FAKE_INPUT_SCENARIO", "error");
    let process = Process::spawn(&fixture, command);
    let started = wait(&fixture.root.join("native-start.json"));
    assert!(
        started
            .as_array()
            .unwrap()
            .iter()
            .all(|hook| hook["code"] == 0),
        "{started}"
    );
    assert_eq!(service.status()["instances"][0]["ready"], true);
    assert_eq!(service.status()["instances"][0]["entrypoint"], "print");
    let blocked_tool = action(&fixture, 0, "turn");
    assert_eq!(blocked_tool[0]["code"], 0);
    assert_eq!(blocked_tool[1]["code"], 2);
    let update = |document: &Value| {
        fixture.save(document);
        let mut command = fixture.command();
        command
            .args(["update", "--config"])
            .arg(fixture.root.join("aw.json"))
            .args(["--agent", "qoder"]);
        success(fixture.run(command));
    };
    document["spec"]["events"]["tool.before"]["steps"] = json!([]);
    document["spec"]["events"]["input.submit"] = json!({"enabled":true,"required":true,
        "steps":[{"id":"scan","provider":"policy","operation":"check","effects":["block"],"on_error":"block"}]});
    update(&document);
    let blocked_prompt = action(&fixture, 1, "turn");
    assert_eq!(blocked_prompt[0]["code"], 2, "{blocked_prompt}");
    assert!(!fixture.root.join("model-dispatch-1.json").exists());
    document["spec"]["events"]["input.submit"]["steps"] = json!([]);
    update(&document);
    assert!(action(&fixture, 2, "turn")
        .as_array()
        .unwrap()
        .iter()
        .all(|hook| hook["code"] == 0));
    send_action(&fixture.root, 3, "stop");
    let output = process.finish();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let ended = wait(&fixture.root.join("native-end.json"));
    assert!(
        ended
            .as_array()
            .unwrap()
            .iter()
            .all(|hook| hook["code"] == 0),
        "{ended}"
    );
    let mut sessions = Vec::new();
    for entry in fs::read_dir(&fixture.root).unwrap().map(Result::unwrap) {
        if entry.file_name().to_string_lossy().starts_with("provider-") {
            let request: Value = serde_json::from_slice(&fs::read(entry.path()).unwrap()).unwrap();
            if request["method"] == "invoke" && request["operation"] == "observe-session" {
                let event = &request["event"];
                assert_eq!(event["session_id"], "session");
                sessions.push((event["name"].clone(), event["native"].clone()));
            }
        }
    }
    assert_eq!(sessions.len(), 2, "{sessions:?}");
    assert!(sessions
        .iter()
        .any(|(name, native)| name == "session.start" && native["source"] == "startup"));
    assert!(sessions
        .iter()
        .any(|(name, native)| name == "session.end" && native["reason"] == "prompt_input_exit"));
    service.released(&fixture);
    assert_eq!(
        fs::read_dir(fixture.root.join("startup")).unwrap().count(),
        1
    );
    setup(&fixture, true);
    let restored: Value =
        serde_json::from_slice(&fs::read(fixture.root.join("home/.qoder/settings.json")).unwrap())
            .unwrap();
    assert_eq!(
        restored,
        serde_json::from_slice::<Value>(&original).unwrap()
    );
}

fn spawn(fixture: &Fixture, work: &Path) -> Process {
    fs::create_dir_all(work).unwrap();
    let mut command = native_command(fixture);
    command
        .args(["-p", "fixture"])
        .current_dir(work)
        .env_remove("XDG_RUNTIME_DIR")
        .env("HOME", fixture.root.join("home"))
        .env("FAKE_ROOT", work)
        .env("FAKE_NATIVE_START", "1");
    Process::spawn(fixture, command)
}

fn start(fixture: &Fixture, work: &Path) -> Process {
    let process = spawn(fixture, work);
    let result = wait(&work.join("native-start.json"));
    assert!(
        result
            .as_array()
            .unwrap()
            .iter()
            .all(|hook| hook["code"] == 0),
        "{result}"
    );
    process
}

#[test]
fn failed_end_observation_releases_binding_before_the_next_session() {
    let fixture = Fixture::new();
    prepare(&fixture);
    let service = Service::start(&fixture, &fixture.document());
    setup(&fixture, false);
    let host = start(&fixture, &fixture.root);
    let closed = action(&fixture, 0, "invalid-close");
    assert_eq!(closed[0]["code"], 0);
    assert!(
        closed[0]["stderr"]
            .as_str()
            .unwrap()
            .contains("lifecycle reason"),
        "{closed}"
    );
    service.released(&fixture);
    assert_eq!(
        fs::read_dir(fixture.root.join("startup")).unwrap().count(),
        1
    );
    let restarted = action(&fixture, 1, "restart");
    assert!(
        restarted
            .as_array()
            .unwrap()
            .iter()
            .all(|hook| hook["code"] == 0),
        "{restarted}"
    );
    assert_eq!(service.status()["bindings"], 1);
    send_action(&fixture.root, 2, "stop");
    assert!(host.finish().status.success());
    service.released(&fixture);
    setup(&fixture, true);
}

fn held_session_end(fixture: &Fixture) -> (Service, Process, Value, i32) {
    prepare(fixture);
    let mut document = fixture.document();
    fixture.provider(&mut document);
    document["spec"]["execution"]["default_event_budget_ms"] = json!(15000);
    document["spec"]["providers"]["policy"]["timeout_ms"] = json!(12000);
    document["spec"]["events"] = json!({"session.end":{"enabled":true,
        "steps":[{"id":"session","provider":"policy","operation":"observe-session",
            "effects":["observe"],"on_error":"report"}]}});
    let service = Service::start(fixture, &document);
    setup(fixture, false);
    fs::write(fixture.root.join("hold-observer"), "").unwrap();
    let host = start(fixture, &fixture.root);
    let callback = action(fixture, 0, "begin-close")["pid"].as_i64().unwrap() as i32;
    wait(&fixture.root.join("observer-ready.json"));
    (service, host, document, callback)
}

#[test]
fn concurrent_closeouts_leave_the_observer_and_its_binding_with_the_first_callback() {
    let fixture = Fixture::new();
    let (service, host, _, _) = held_session_end(&fixture);
    for (index, close) in [(1, "other-close"), (2, "close")] {
        let result = action(&fixture, index, close);
        assert_eq!(result, json!([{"code":0,"stderr":""}]));
        let status = service.status();
        assert_eq!(status["events"], 1);
        assert_eq!(status["bindings"], 1);
    }
    fs::write(fixture.root.join("resume-observer"), "").unwrap();
    assert_eq!(
        action(&fixture, 3, "join-close"),
        json!({"code":0,"stderr":""})
    );
    assert_eq!(
        fs::read_to_string(fixture.root.join("observed")).unwrap(),
        "session\n"
    );
    service.released(&fixture);
    assert_eq!(
        fs::read_dir(fixture.root.join("startup")).unwrap().count(),
        1
    );
    send_action(&fixture.root, 4, "stop");
    assert!(host.finish().status.success());
    setup(&fixture, true);
}

#[test]
fn killed_callback_allows_idle_update_after_its_provider_drains() {
    let fixture = Fixture::new();
    let (service, mut host, mut document, callback) = held_session_end(&fixture);
    let original = service.status()["instances"][0]["policy_revision"].clone();
    // SAFETY: the fixture owns this child and reports its PID before the Provider barrier.
    assert_eq!(unsafe { libc::kill(callback, libc::SIGKILL) }, 0);
    assert_eq!(action(&fixture, 1, "join-close")["code"], -libc::SIGKILL);
    document["spec"]["execution"]["default_event_budget_ms"] = json!(14000);
    fixture.save(&document);
    let update = || {
        let mut command = fixture.command();
        command
            .args(["update", "--config"])
            .arg(fixture.root.join("aw.json"))
            .args(["--agent", "qoder"]);
        fixture.run(command)
    };
    let busy = update();
    assert!(!busy.status.success());
    assert!(String::from_utf8_lossy(&busy.stderr).contains("busy"));
    fs::write(fixture.root.join("resume-observer"), "").unwrap();
    host.wait_until("orphaned observer drained", super::TIMEOUT, |_| {
        let status = service.status();
        Ok((status["events"] == 0, status.to_string()))
    })
    .unwrap();
    assert_eq!(
        fs::read_to_string(fixture.root.join("observed")).unwrap(),
        "session\n"
    );
    success(update());
    let instance = &service.status()["instances"][0];
    assert_eq!(instance["ready"], true);
    assert_ne!(instance["policy_revision"], original);
    send_action(&fixture.root, 2, "stop");
    assert!(host.finish().status.success());
    service.released(&fixture);
    setup(&fixture, true);
}

fn turn(work: &Path, index: usize) -> Value {
    send_action(work, index, "turn");
    wait(&work.join(format!("attach-result-{index}.json")))
}

#[test]
fn rejected_configuration_keeps_active_policy_and_exit_independent_of_disk() {
    let fixture = Fixture::new();
    prepare(&fixture);
    let mut document = fixture.document();
    deny_policy(&fixture, &mut document);
    let service = Service::start(&fixture, &document);
    setup(&fixture, false);
    let process = start(&fixture, &fixture.root);
    let policy = service.status()["instances"][0]["policy_revision"].clone();
    for (index, mutation) in ["invalid", "arguments", "executable", "adapter"]
        .iter()
        .enumerate()
    {
        let mut candidate = document.clone();
        match *mutation {
            "invalid" => fs::write(fixture.root.join("aw.json"), b"invalid: [").unwrap(),
            "arguments" => {
                candidate["spec"]["agents"]["qoder"]["argv"] =
                    json!([fixture.root.join("fake qoder"), "--changed"]);
                fixture.save(&candidate);
            }
            "executable" => {
                candidate["spec"]["agents"]["qoder"]["argv"][0] = json!("/bin/false");
                fixture.save(&candidate);
            }
            _ => {
                candidate["spec"]["agents"]["qoder"]["adapter"] = json!("qoder-sdk");
                fixture.save(&candidate);
            }
        }
        let mut update = fixture.command();
        update
            .args(["update", "--config"])
            .arg(fixture.root.join("aw.json"))
            .args(["--agent", "qoder"]);
        let rejected = fixture.run(update);
        assert!(!rejected.status.success(), "accepted {mutation}");
        assert_eq!(service.status()["instances"][0]["policy_revision"], policy);
        let callbacks = turn(&fixture.root, index);
        assert_eq!(callbacks[0]["code"], 0, "{mutation}: {callbacks}");
        assert_eq!(callbacks[1]["code"], 2, "{mutation}: {callbacks}");
        assert!(
            callbacks
                .as_array()
                .unwrap()
                .iter()
                .all(|hook| !hook["stderr"]
                    .as_str()
                    .unwrap()
                    .contains("startup callback failed")),
            "{mutation}: {callbacks}"
        );
        assert_eq!(
            fs::read_to_string(fixture.root.join("deny-invocations"))
                .unwrap()
                .lines()
                .count(),
            index + 1
        );
    }
    document["spec"]["events"]["tool.before"]["steps"] = json!([]);
    fixture.save(&document);
    let mut update = fixture.command();
    update
        .args(["update", "--config"])
        .arg(fixture.root.join("aw.json"))
        .args(["--agent", "qoder"]);
    success(fixture.run(update));
    fs::write(fixture.root.join("aw.json"), b"invalid: [").unwrap();
    assert!(turn(&fixture.root, 4)
        .as_array()
        .unwrap()
        .iter()
        .all(|hook| hook["code"] == 0));
    send_action(&fixture.root, 5, "stop");
    assert!(process.finish().status.success());
    let ended = wait(&fixture.root.join("native-end.json"));
    assert!(
        ended
            .as_array()
            .unwrap()
            .iter()
            .all(|hook| hook["code"] == 0),
        "{ended}"
    );
    service.released(&fixture);
    assert_eq!(
        fs::read_dir(fixture.root.join("startup")).unwrap().count(),
        1
    );
    fixture.save(&document);
    setup(&fixture, true);
}

fn locators(fixture: &Fixture) -> Vec<std::path::PathBuf> {
    fs::read_dir(fixture.root.join("startup"))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| {
            path.file_name()
                .unwrap()
                .to_string_lossy()
                .starts_with("owner-")
        })
        .collect()
}

#[test]
fn shared_profile_owners_reject_missing_stale_and_cross_owner_locators() {
    let fixture = Fixture::new();
    prepare(&fixture);
    let service = Service::start(&fixture, &fixture.document());
    setup(&fixture, false);
    let first_work = fixture.root.join("first");
    let second_work = fixture.root.join("second");
    let first = start(&fixture, &first_work);
    let second = start(&fixture, &second_work);
    assert_eq!(service.status()["instances"].as_array().unwrap().len(), 2);
    let pid = wait(&first_work.join("native-pid.json")).as_u64().unwrap();
    let locators = locators(&fixture);
    assert_eq!(locators.len(), 2);
    let path = locators
        .iter()
        .find(|path| {
            path.file_name()
                .unwrap()
                .to_string_lossy()
                .starts_with(&format!("owner-{pid}-"))
        })
        .unwrap();
    let other = locators
        .iter()
        .find(|candidate| *candidate != path)
        .unwrap();
    let original: Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
    assert!(original["launch"].get("args").is_none());
    assert_eq!(
        original["launch"]["args_digest"].as_str().unwrap().len(),
        64
    );
    let foreign: Value = serde_json::from_slice(&fs::read(other).unwrap()).unwrap();
    let backup = path.with_extension("held");
    fs::rename(path, &backup).unwrap();
    assert_eq!(turn(&first_work, 0)[0]["code"], 2);
    fs::rename(&backup, path).unwrap();
    for (index, mutation) in ["start", "generation", "session", "launch", "other_owner"]
        .iter()
        .enumerate()
    {
        let mut record = original.clone();
        match *mutation {
            "start" => record["process"]["start_ticks"] = json!("0"),
            "generation" => record["identity"]["generation"] = json!("stale"),
            "session" => record["session_id"] = json!("other-session"),
            "launch" => record["launch"]["args_digest"] = json!("stale"),
            _ => record["binding"] = foreign["binding"].clone(),
        }
        fs::write(path, record.to_string()).unwrap();
        assert_eq!(turn(&first_work, index + 1)[0]["code"], 2);
        assert!(!first_work
            .join(format!("model-dispatch-{}.json", index + 1))
            .exists());
    }
    fs::write(path, original.to_string()).unwrap();
    assert_eq!(turn(&first_work, 6)[0]["code"], 0);
    assert_eq!(turn(&second_work, 0)[0]["code"], 0);
    let mut remove = fixture.command();
    remove
        .args(["instance", "setup", "--remove", "--config"])
        .arg(fixture.root.join("aw.json"))
        .args(["--agent", "qoder", "--directory"])
        .arg(fixture.root.join("startup"));
    let result = fixture.run(remove);
    assert!(!result.status.success());
    assert!(String::from_utf8_lossy(&result.stderr).contains("live owner"));
    send_action(&first_work, 7, "stop");
    assert!(first.finish().status.success());
    second.signal(libc::SIGKILL);
    assert!(!second.finish().status.success());
    service.released(&fixture);
    setup(&fixture, true);
    assert_eq!(
        fs::read_dir(fixture.root.join("startup")).unwrap().count(),
        0
    );
    assert!(!fs::read_dir(fixture.root.join("state"))
        .unwrap()
        .any(|entry| entry
            .unwrap()
            .file_name()
            .to_string_lossy()
            .starts_with("native-")));
}

#[test]
fn single_use_approval_requires_a_supported_native_source() {
    for (event, diagnostic) in [
        (
            "tool.before",
            "requested effect is not supported by the implementation and Adapter",
        ),
        (
            "permission.request",
            "Adapter evidence lacks an enabled event",
        ),
    ] {
        let fixture = Fixture::new();
        let mut document = fixture.document();
        fixture.provider(&mut document);
        document["spec"]["events"] = if event == "permission.request" {
            json!({event: {"enabled": true, "steps": []}})
        } else {
            json!({event: {"enabled": true, "steps": [{
                "id":"confirm","provider":"policy","operation":"check",
                "effects":["ask"],"on_error":"block"
            }]}})
        };
        let service = Service::start(&fixture, &document);

        for args in [vec!["-p"], vec![]] {
            let output = fixture.run(fixture.launch(&args, None));
            let stderr = String::from_utf8_lossy(&output.stderr);
            assert!(
                !output.status.success() && stderr.contains(diagnostic),
                "{stderr}"
            );
            assert!(!fixture.root.join("started-one").exists());
        }

        let (native, pid) = super::attachment::native(&fixture);
        let output = super::attachment::install(&fixture, pid, false);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            !output.status.success() && stderr.contains(diagnostic),
            "{stderr}"
        );
        send_action(&fixture.root, 0, "stop");
        assert!(native.finish().status.success());
        fs::remove_file(fixture.root.join("attach-command-0.json")).unwrap();

        setup(&fixture, false);
        let mut command = native_command(&fixture);
        command
            .args(["-p", "fixture"])
            .current_dir(&fixture.root)
            .env("HOME", fixture.root.join("home"))
            .env("FAKE_ROOT", &fixture.root)
            .env("FAKE_NATIVE_START", "1");
        let process = Process::spawn(&fixture, command);
        let callbacks = wait(&fixture.root.join("native-start.json"));
        assert!(
            callbacks
                .as_array()
                .unwrap()
                .iter()
                .any(|call| call["code"] == 2
                    && call["stderr"].as_str().unwrap().contains(diagnostic)),
            "{callbacks}"
        );
        let prompt = action(&fixture, 0, "turn");
        assert!(
            prompt
                .as_array()
                .unwrap()
                .iter()
                .any(|call| call["code"] == 2),
            "{prompt}"
        );
        assert!(!fixture.root.join("model-dispatch-0.json").exists());
        send_action(&fixture.root, 1, "stop");
        assert!(process.finish().status.success());
        setup(&fixture, true);
        assert!(!fixture.root.join("qoder-version-describe.txt").exists());
        service.released(&fixture);
    }
}
