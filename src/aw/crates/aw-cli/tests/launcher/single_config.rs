//! Editing one desired file never retargets the connected service or activates implicitly.

use super::{
    attachment::{action, install, native, success},
    support::{Fixture, Process, Service, TIMEOUT},
};
use serde_json::{json, Value};
use std::{fs, os::unix::process::ExitStatusExt, process::Output};

#[test]
fn configured_shutdown_grace_reaches_the_foreground_launcher() {
    for (signal, configured) in [
        (libc::SIGTERM, false),
        (libc::SIGTERM, true),
        (libc::SIGINT, false),
        (libc::SIGINT, true),
    ] {
        let fixture = Fixture::new();
        let mut document = fixture.document();
        if configured {
            // A schema integer may arrive as a floating-point JSON number.
            document["spec"]["agents"]["qoder"]["shutdown_grace_ms"] = json!(4000.0);
        }
        let service = Service::start(&fixture, &document);
        let mut process = Process::spawn(
            &fixture,
            fixture.launch(&["--hold", "--shutdown-delay", "3"], None),
        );
        process
            .wait_until("shutdown handler ready", TIMEOUT, |_| {
                Ok((
                    fixture.root.join("ready-one").exists(),
                    "waiting for ready marker".into(),
                ))
            })
            .unwrap();
        let pid = fs::read_to_string(fixture.root.join("started-one")).unwrap();
        process.signal(signal);
        let output = process.finish();
        assert_eq!(fixture.root.join("cleanup-one").exists(), configured);
        if configured {
            assert_eq!(
                output.status.code(),
                Some(37),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
        } else {
            assert_eq!(output.status.signal(), Some(libc::SIGKILL));
        }
        assert!(!std::path::Path::new(&format!("/proc/{pid}")).exists());
        service.released(&fixture);
    }
}

fn update(fixture: &Fixture) -> Output {
    fixture.run(fixture.agent_command("update", "qoder"))
}

fn denial(document: &mut Value, label: &str) {
    document["spec"]["providers"][label] = json!({"protocol":"native-hook/v1alpha1","transport":{"type":"stdio","location":"agent","argv":["/bin/sh","-c","exit 2"]},"timeout_ms":500,"max_output_bytes":4096,"config":{}});
    document["spec"]["events"]["tool.before"] = json!({"enabled":true,"steps":[{"id":label,"provider":label,"native":{},"on_error":"block"}]});
}

#[test]
fn edited_connection_config_updates_explicitly_and_detaches_without_bootstrap_file() {
    let fixture = Fixture::new();
    let baseline = fixture.document();
    let service = Service::start(&fixture, &baseline);
    let (_native, pid) = native(&fixture);
    let attached = success(install(&fixture, pid, false));
    let identity = aw_service::ProcessIdentity::read(pid).unwrap();
    let original = attached["policy_revision"].clone();
    let mut desired = baseline.clone();
    denial(&mut desired, "first");
    // Simulate an editor's atomic file replacement, preserving only the path.
    let next = fixture.root.join("editor.tmp");
    fs::write(&next, serde_json::to_vec(&desired).unwrap()).unwrap();
    fs::rename(next, fixture.root.join("aw.json")).unwrap();
    assert_eq!(
        service.status()["instances"][0]["policy_revision"],
        original
    );
    assert!(action(&fixture, 0, "turn")
        .as_array()
        .unwrap()
        .iter()
        .all(|event| event["code"] == 0));
    let applied = success(update(&fixture));
    assert_ne!(applied["policy_revision"], original);
    let active = service.status()["instances"][0]["policy_revision"].clone();
    assert!(action(&fixture, 1, "turn")
        .as_array()
        .unwrap()
        .iter()
        .any(|event| event["code"] == 2));
    action(&fixture, 2, "begin");
    fixture.save(&baseline);
    let busy = update(&fixture);
    assert!(!busy.status.success());
    assert!(String::from_utf8_lossy(&busy.stderr).contains("busy"));
    assert_eq!(service.status()["instances"][0]["policy_revision"], active);
    action(&fixture, 3, "end");
    // A changed endpoint is policy data, never permission to select another daemon.
    let mut invalid = baseline.clone();
    invalid["spec"]["daemon"]["state_dir"] = json!(fixture.root.join("another-service"));
    fixture.save(&invalid);
    let rejected = update(&fixture);
    assert!(!rejected.status.success());
    assert_eq!(service.status()["instances"][0]["policy_revision"], active);
    assert!(!fixture.root.join("another-service").exists());
    fixture.save(&baseline);
    success(update(&fixture));
    assert_eq!(
        service.status()["instances"][0]["policy_revision"],
        original
    );
    fixture.save(&desired);
    success(update(&fixture));
    let mut status = fixture.command();
    status
        .args(["service", "status", "--config"])
        .arg(fixture.root.join("aw.json"));
    assert_eq!(
        success(fixture.run(status))["result"]["instances"][0]["policy_revision"],
        active
    );
    success(install(&fixture, pid, true));
    assert_eq!(service.status()["bindings"], 0);
    // A later attach applies the same desired document before it returns.
    success(install(&fixture, pid, false));
    assert_eq!(service.status()["instances"][0]["policy_revision"], active);
    assert!(action(&fixture, 4, "turn")
        .as_array()
        .unwrap()
        .iter()
        .any(|event| event["code"] == 2));
    success(install(&fixture, pid, true));
    identity.check().unwrap();
}

fn receipt(fixture: &Fixture) -> std::path::PathBuf {
    use sha2::{Digest, Sha256};
    use std::os::unix::ffi::OsStrExt;
    let path = fixture.root.join("aw.json").canonicalize().unwrap();
    let key = format!("{:x}", Sha256::digest(path.as_os_str().as_bytes()));
    std::path::PathBuf::from(format!("/tmp/aw-{}/connections/{key}.json", unsafe {
        libc::geteuid()
    }))
}

#[test]
fn sdk_pid_connect_bounds_connection_lock_wait_by_caller_deadline() {
    use std::time::Duration;
    let fixture = Fixture::new();
    let _service = Service::start(&fixture, &fixture.document());
    let config = fixture.root.join("aw.json");
    let connect = || {
        let mut command = fixture.command();
        command
            .args(["connect", "--config"])
            .arg(&config)
            .args([
                "--sdk-pid",
                &std::process::id().to_string(),
                "--timeout-ms",
                "100",
            ])
            .env("XDG_RUNTIME_DIR", &fixture.root);
        command
    };
    // An unregistered PID still records the service before SDK discovery.
    let missing = fixture.run(connect());
    assert!(!missing.status.success());
    assert!(
        String::from_utf8_lossy(&missing.stderr).contains("sdk_control_application_not_found"),
        "{missing:?}"
    );
    let record = fixture
        .root
        .join("aw/connections")
        .join(receipt(&fixture).file_name().unwrap());
    let held = fs::File::open(record.with_extension("lock")).unwrap();
    held.lock().unwrap();
    for recorded in [true, false] {
        if !recorded {
            fs::remove_file(&record).unwrap();
        }
        // Allow scheduling headroom around the caller's 100 ms deadline.
        let output =
            Process::spawn(&fixture, connect()).finish_with_timeout(Duration::from_millis(750));
        assert!(!output.status.success());
        assert!(
            String::from_utf8_lossy(&output.stderr).contains("AW connection is being changed"),
            "{output:?}"
        );
        assert_eq!(record.exists(), recorded);
    }
}

#[test]
fn ordinary_launch_preserves_auto_connection_after_detach_and_refreshes_after_stop() {
    use aw_service::{Client, Operation};
    use std::time::{Duration, Instant};
    let fixture = Fixture::new();
    // A private short runtime path keeps auto Unix sockets within sockaddr_un.
    let runtime = tempfile::tempdir().unwrap();
    use std::os::unix::fs::PermissionsExt;
    fs::set_permissions(runtime.path(), fs::Permissions::from_mode(0o700)).unwrap();
    fs::create_dir(runtime.path().join("aw")).unwrap();
    fs::set_permissions(runtime.path().join("aw"), fs::Permissions::from_mode(0o700)).unwrap();
    let mut baseline = fixture.document();
    baseline["spec"]["daemon"] =
        json!({"startup":"on_demand","endpoint":"auto","state_dir":"auto"});
    fixture.save(&baseline);
    let resolve = || {
        aw_service::launch_service::resolve(
            &fs::read(fixture.root.join("aw.json")).unwrap(),
            Some(runtime.path()),
        )
        .unwrap()
    };
    let original = resolve();
    let service = Service::start_at(&fixture, &baseline, &original.state_dir);
    let (native_process, pid) = native(&fixture);
    let connect = |remove| {
        let mut command = fixture.command();
        command
            .args([if remove { "disconnect" } else { "connect" }, "--config"])
            .arg(fixture.root.join("aw.json"))
            .args(["--agent", "qoder", "--pid", &pid.to_string()])
            .env("XDG_RUNTIME_DIR", runtime.path());
        success(fixture.run(command))
    };
    connect(false);
    connect(true);
    assert_eq!(service.status()["bindings"], 0);
    drop(native_process);
    fs::copy(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/launcher/qoder.py"),
        fixture.root.join("fake qoder"),
    )
    .unwrap();
    fs::set_permissions(
        fixture.root.join("fake qoder"),
        fs::Permissions::from_mode(0o700),
    )
    .unwrap();
    let mut desired = baseline.clone();
    denial(&mut desired, "deny");
    fixture.save(&desired);
    let edited = resolve();
    assert!(!edited.state_dir.exists());
    let mut command = fixture.launch(&[], None);
    command.env("XDG_RUNTIME_DIR", runtime.path());
    let rejected = fixture.run(command);
    // Teardown also covers the unguarded implementation used for the negative run.
    let created = edited.state_dir.exists();
    if created {
        let client = Client::connect(&edited.socket, Instant::now() + TIMEOUT).unwrap();
        client
            .call(Operation::Stop, Instant::now() + TIMEOUT)
            .unwrap();
    }
    assert!(!rejected.status.success());
    assert!(
        String::from_utf8_lossy(&rejected.stderr)
            .contains("configuration path already selects another service"),
        "{rejected:?}"
    );
    assert!(!created, "ordinary launch started an unrecorded daemon");
    drop(service);
    assert!(!original.socket.exists());
    // A direct service shutdown leaves the path receipt behind intentionally.
    let mut command = fixture.command();
    command
        .args(["service", "serve", "--config"])
        .arg(fixture.root.join("aw.json"))
        .arg("--state-dir")
        .arg(&edited.state_dir);
    let mut service = Process::spawn(&fixture, command);
    service
        .wait_until("replacement service", TIMEOUT, |_| {
            Ok((
                Client::connect(&edited.socket, Instant::now() + Duration::from_millis(100))
                    .is_ok(),
                "waiting for socket".into(),
            ))
        })
        .unwrap();
    let client = Client::connect(&edited.socket, Instant::now() + TIMEOUT).unwrap();
    let mut command = fixture.launch(&["--hold"], None);
    command.env("XDG_RUNTIME_DIR", runtime.path());
    let mut run = Process::spawn(&fixture, command);
    run.wait_until("ordinary Agent readiness", TIMEOUT, |_| {
        Ok((
            fixture.root.join("ready-one").exists(),
            "waiting for Agent".into(),
        ))
    })
    .unwrap();
    let mut status = fixture.command();
    status
        .args(["service", "status", "--config"])
        .arg(fixture.root.join("aw.json"))
        .env("XDG_RUNTIME_DIR", runtime.path());
    let status = success(fixture.run(status));
    assert_eq!(
        status["identity"],
        serde_json::to_value(client.identity()).unwrap()
    );
    assert_eq!(status["result"]["bindings"], 1);
    fs::write(fixture.root.join("release-one"), b"").unwrap();
    assert!(run.finish().status.success());
    let mut stop = fixture.command();
    stop.args(["service", "stop", "--config"])
        .arg(fixture.root.join("aw.json"))
        .env("XDG_RUNTIME_DIR", runtime.path());
    success(fixture.run(stop));
    assert!(service.finish().status.success());
    assert!(!edited.socket.exists());
}

#[test]
fn edited_reloadable_launch_rejects_connection_before_starting_another_daemon() {
    let fixture = Fixture::new();
    let baseline = fixture.document();
    let service = Service::start(&fixture, &baseline);
    let (_native, pid) = native(&fixture);
    success(install(&fixture, pid, false));
    let mut desired = baseline.clone();
    desired["spec"]["daemon"] = json!({"startup":"on_demand","endpoint":"auto","state_dir":"auto"});
    fixture.save(&desired);
    let bytes = fs::read(fixture.root.join("aw.json")).unwrap();
    let paths = aw_service::launch_service::resolve(&bytes, None).unwrap();
    assert!(!paths.state_dir.exists());
    let mut command = fixture.command();
    command
        .args(["run", "--reloadable", "--config"])
        .arg(fixture.root.join("aw.json"))
        .args(["--agent", "qoder"]);
    let result = fixture.run(command);
    assert!(!result.status.success());
    assert!(String::from_utf8_lossy(&result.stderr)
        .contains("configuration path already selects another service"));
    assert!(
        !paths.state_dir.exists(),
        "rejected launch created an unrecorded service"
    );
    assert_eq!(service.status()["bindings"], 1);
    fixture.save(&baseline);
    success(install(&fixture, pid, true));
}

#[test]
fn rejected_reattach_confirms_qoder_unload_before_deleting_bridge() {
    let fixture = Fixture::new();
    let baseline = fixture.document();
    let service = Service::start(&fixture, &baseline);
    let (_native, pid) = native(&fixture);
    success(install(&fixture, pid, false));
    success(install(&fixture, pid, true));
    let previous: Value =
        serde_json::from_slice(&fs::read(fixture.root.join("native-detach.json")).unwrap())
            .unwrap();
    fs::remove_file(fixture.root.join("native-detach.json")).unwrap();
    let mut invalid = baseline.clone();
    invalid["spec"]["daemon"]["state_dir"] = json!(fixture.root.join("other-service"));
    fixture.save(&invalid);
    let result = install(&fixture, pid, false);
    assert!(!result.status.success());
    let confirmed: Value =
        serde_json::from_slice(&fs::read(fixture.root.join("native-detach.json")).unwrap())
            .unwrap();
    assert_eq!(confirmed["code"], 0);
    assert_ne!(confirmed["descriptor"], previous["descriptor"]);
    assert_eq!(service.status()["bindings"], 0);
    assert!(!fixture
        .root
        .join("home/.qoder/.aw-attachment.json")
        .exists());
    assert_eq!(action(&fixture, 0, "turn"), json!([]));
    fixture.save(&baseline);
    success(install(&fixture, pid, false));
    success(install(&fixture, pid, true));
}

#[test]
fn unrecorded_explicit_service_ignores_an_unused_runtime_directory() {
    use std::os::unix::fs::PermissionsExt;
    let fixture = Fixture::new();
    let _service = Service::start(&fixture, &fixture.document());
    let runtime = fixture.root.join("unused-runtime");
    fs::create_dir(&runtime).unwrap();
    fs::set_permissions(&runtime, fs::Permissions::from_mode(0o755)).unwrap();
    let mut status = fixture.command();
    status
        .args(["service", "status", "--config"])
        .arg(fixture.root.join("aw.json"))
        .env("XDG_RUNTIME_DIR", &runtime);
    success(fixture.run(status));
    let mut run = fixture.launch(&[], None);
    run.env("XDG_RUNTIME_DIR", &runtime);
    success(fixture.run(run));
    assert!(!receipt(&fixture).exists());
    assert!(!runtime.join("aw").exists());
}

#[test]
fn mutable_config_connection_rejects_stale_identity_and_unsafe_receipts() {
    use std::os::unix::fs::{symlink, PermissionsExt};
    let fixture = Fixture::new();
    let service = Service::start(&fixture, &fixture.document());
    let (_native, pid) = native(&fixture);
    success(install(&fixture, pid, false));
    let path = receipt(&fixture);
    let original = fs::read(&path).unwrap();
    let baseline = service.status()["instances"][0]["policy_revision"].clone();
    let mut desired = fixture.document();
    denial(&mut desired, "deny");
    fixture.save(&desired);
    let mut stale: Value = serde_json::from_slice(&original).unwrap();
    stale["identity"]["generation"] = json!("stale");
    fs::write(&path, stale.to_string()).unwrap();
    let result = update(&fixture);
    assert!(!result.status.success());
    assert!(String::from_utf8_lossy(&result.stderr).contains("recorded AW service changed"));
    assert_eq!(
        service.status()["instances"][0]["policy_revision"],
        baseline
    );
    fs::write(&path, &original).unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o644)).unwrap();
    assert!(!update(&fixture).status.success());
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    let directory = tempfile::tempdir_in(path.parent().unwrap()).unwrap();
    let backup = directory.path().join("receipt.json");
    fs::rename(&path, &backup).unwrap();
    symlink(&backup, &path).unwrap();
    assert!(!update(&fixture).status.success());
    fs::remove_file(&path).unwrap();
    fs::rename(backup, &path).unwrap();
    success(update(&fixture));
    success(install(&fixture, pid, true));
}

#[test]
fn full_configuration_rejects_explicit_bindings_before_launch_or_discovery() {
    use std::os::unix::fs::{symlink, PermissionsExt};

    let fixture = Fixture::new();
    fixture.save(&fixture.document());
    let config = fixture.root.join("aw.json");
    fs::set_permissions(&config, fs::Permissions::from_mode(0o600)).unwrap();
    symlink("missing.json", fixture.root.join("broken.json")).unwrap();
    let pid = std::process::id().to_string();
    for args in [
        &["config", "validate"][..],
        &["config", "show"],
        &["plan", "--agent", "qoder"],
        &["run", "--agent", "qoder"],
        &["update", "--agent", "qoder"],
        &["connect", "--sdk-instance", "probe"],
        &["connect", "--sdk-pid", &pid],
    ] {
        let mut command = fixture.command();
        command
            .args(args)
            .arg("--config")
            .arg(&config)
            .args(["--binding", "broken.json"]);
        let output = fixture.run(command);
        let error = String::from_utf8_lossy(&output.stderr);
        assert_eq!(output.status.code(), Some(1), "{args:?}: {error}");
        assert!(output.stdout.is_empty(), "{args:?}");
        assert!(
            error.contains("--binding requires an aw/v1alpha2 short policy"),
            "{args:?}: {error}"
        );
    }
    assert!(!fixture.root.join("started-one").exists());
    assert!(!fixture.root.join("state").exists());
}

#[test]
fn service_commands_resolve_an_explicit_short_policy_binding() {
    let fixture = Fixture::new();
    let deployment = json!({
        "apiVersion": "aw-deployment/v1alpha1",
        "configuration": fixture.document(),
        "capabilities": {},
    });
    fs::create_dir(fixture.root.join("bindings")).unwrap();
    let binding = fixture.root.join("bindings/custom.json");
    fs::write(&binding, serde_json::to_vec(&deployment).unwrap()).unwrap();
    for policy in ["policy.yaml", "aw.yaml"] {
        fs::write(
            fixture.root.join(policy),
            "apiVersion: aw/v1alpha2\nproviders: {}\n",
        )
        .unwrap();
        for action in ["status", "stop"] {
            let mut command = fixture.command();
            command.args(["service", action, "--binding"]).arg(&binding);
            if policy != "aw.yaml" {
                command.args(["--config", policy]);
            }
            let output = fixture.run(command);
            let error = String::from_utf8(output.stderr).unwrap();
            assert_eq!(output.status.code(), Some(1), "{error}");
            assert!(error.contains("service_unavailable"), "{error}");
            assert!(!fixture.root.join("state").exists());
        }
    }
    fixture.save(&fixture.document());
    for (config, candidate, expected) in [
        ("aw.json", "aw.yaml", "service_unavailable"),
        ("aw.yaml", "aw.json", "service_unavailable"),
        ("aw.json", "aw.json", "--binding requires an aw/v1alpha2"),
    ] {
        let mut command = fixture.command();
        command
            .args(["update", "--agent", "qoder", "--config", config])
            .args(["--policy", candidate, "--binding"])
            .arg(&binding);
        let output = fixture.run(command);
        let error = String::from_utf8_lossy(&output.stderr);
        assert_eq!(output.status.code(), Some(1), "{error}");
        assert!(error.contains(expected), "{error}");
    }
}

#[test]
fn service_binding_must_match_the_policy_and_recorded_service() {
    let fixture = Fixture::new();
    let mut other = fixture.document();
    other["spec"]["daemon"]["state_dir"] = json!(fixture.root.join("other"));
    let deployment = json!({
        "apiVersion": "aw-deployment/v1alpha1",
        "configuration": other,
        "capabilities": {},
    });
    fs::write(fixture.root.join("other.json"), deployment.to_string()).unwrap();
    let service = Service::start(&fixture, &fixture.document());
    let reject = |config: &[&str], message: &str| {
        for args in [
            &["service", "status"][..],
            &["service", "stop"],
            &["connect", "--sdk-instance", "probe"],
        ] {
            let mut command = fixture.command();
            command
                .args(args)
                .args(["--binding", "other.json"])
                .args(config);
            let output = fixture.run(command);
            let error = String::from_utf8_lossy(&output.stderr);
            assert_eq!(output.status.code(), Some(1), "{error}");
            assert!(error.contains(message), "{error}");
        }
    };
    fs::copy(fixture.root.join("aw.json"), fixture.root.join("aw.yaml")).unwrap();
    reject(&[], "--binding requires an aw/v1alpha2");
    let (_native, pid) = native(&fixture);
    success(install(&fixture, pid, false));
    let config = ["--config", "aw.json"];
    reject(&config, "--binding requires an aw/v1alpha2");
    fixture.save(&json!({"apiVersion":"aw/v1alpha2","providers":{}}));
    reject(&config, "does not match the recorded AW service");
    assert_eq!(service.status()["bindings"], 1);
    fixture.save(&fixture.document());
    success(install(&fixture, pid, true));
}

#[test]
fn offline_service_commands_report_stable_diagnostics_without_starting_a_service() {
    use std::os::unix::{fs::PermissionsExt, net::UnixListener};

    let fixture = Fixture::new();
    fixture.save(&fixture.document());
    let state = fixture.root.join("state");
    let socket = state.join("aw.sock");
    for stale in [false, true] {
        if stale {
            fs::create_dir(&state).unwrap();
            fs::set_permissions(&state, fs::Permissions::from_mode(0o700)).unwrap();
            drop(UnixListener::bind(&socket).unwrap());
        }
        for args in [
            vec!["service", "status"],
            vec!["service", "stop"],
            vec!["update", "--agent", "qoder"],
        ] {
            let mut command = fixture.command();
            command
                .args(args)
                .arg("--config")
                .arg(fixture.root.join("aw.json"));
            let output = fixture.run(command);
            assert_eq!(output.status.code(), Some(1));
            assert!(output.stdout.is_empty());
            let error = String::from_utf8(output.stderr).unwrap();
            assert!(error.contains("service_unavailable"), "{error}");
            assert_eq!(state.exists(), stale);
            assert_eq!(socket.exists(), stale);
        }
        let mut inspect = fixture.command();
        inspect
            .args(["inspect", "--json", "--config"])
            .arg(fixture.root.join("aw.json"));
        let output = fixture.run(inspect);
        assert!(output.status.success());
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(report["service"]["code"], "service_offline");
        let mut instance = fixture.command();
        instance
            .args(["instance", "--connect", "--socket"])
            .arg(&socket);
        let output = fixture.run(instance);
        assert_eq!(output.status.code(), Some(1));
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(report["error"], "transport_unavailable");
        assert_eq!(state.exists(), stale);
        assert_eq!(socket.exists(), stale);
    }
}
