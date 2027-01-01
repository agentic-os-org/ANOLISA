//! SDK launcher rejection tests require no third-party Python dependency.
#![cfg(target_os = "linux")]
#[allow(dead_code)]
#[path = "launcher/support.rs"]
mod support;

use serde_json::{json, Value};
use std::{fs, process::Command};
use support::{Fixture, Service};

fn metadata(fixture: &Fixture, name: &str, version: &str) {
    let info = fixture.root.join(format!("{name}-fixture.dist-info"));
    fs::create_dir_all(&info).unwrap();
    fs::write(
        info.join("METADATA"),
        format!("Name: {name}\nVersion: {version}\n"),
    )
    .unwrap();
}

fn setup(fixture: &Fixture, version: &str) -> Value {
    // A successful version probe alone must never count as factory readiness.
    metadata(fixture, "agentscope", version);
    fs::write(fixture.root.join("worker.py"), "").unwrap();
    let mut document = fixture.document();
    document["spec"]["agents"] =
        json!({"sdk": {"adapter": "agentscope", "argv": [fixture.python, "worker.py"]}});
    document
}

fn launch(fixture: &Fixture) -> Command {
    fixture.agent_command("run", "sdk")
}

#[test]
fn invalid_sdk_metadata_and_interpreter_modes_fail_before_creating_service() {
    let fixture = Fixture::new();
    fixture.save(&setup(&fixture, "invalid version"));
    let output = fixture.run(launch(&fixture));
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr).contains("must report a version"));
    assert!(!fixture.root.join("state").exists());
    for args in [
        json!(["-I", "worker.py"]),
        json!(["-c", "pass"]),
        json!(["-m"]),
    ] {
        let mut document = setup(&fixture, "2.0.6");
        document["spec"]["agents"]["sdk"]["argv"]
            .as_array_mut()
            .unwrap()
            .truncate(1);
        document["spec"]["agents"]["sdk"]["argv"]
            .as_array_mut()
            .unwrap()
            .extend(args.as_array().unwrap().iter().cloned());
        fixture.save(&document);
        assert!(!fixture.run(launch(&fixture)).status.success());
        assert!(!fixture.root.join("state").exists());
    }
}

#[test]
fn no_factory_attachment_never_reports_ready_and_releases_binding_files() {
    for version in ["2.0.5", "2.0.6", "2.0.8", "3.0.0rc1"] {
        let fixture = Fixture::new();
        let document = setup(&fixture, version);
        let service = Service::start(&fixture, &document);
        let output = fixture.run(launch(&fixture));
        assert!(!output.status.success());
        assert!(
            String::from_utf8_lossy(&output.stderr).contains("before native hooks became ready")
        );
        service.released(&fixture);
    }
}

#[test]
fn submission_boundary_cleans_turns_and_preserves_failure_policy() {
    let fixture = Fixture::new();
    let mut command = Command::new(&fixture.python);
    command.arg(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/tests/fixtures/agentscope/submission_unit.py"
    ));
    let result = fixture.run(command);
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
}

#[test]
fn version_probe_accepts_slow_noisy_python_startup() {
    let fixture = Fixture::new();
    let document = setup(&fixture, "2.0.6");
    let modules = &fixture.root;
    fs::write(modules.join("sitecustomize.py"), "import sys, time\nif sys.argv[0] == '-c':\n    print('instrumentation startup banner', flush=True)\n    time.sleep(6)\n").unwrap();
    fs::write(fixture.root.join("worker.py"), "raise SystemExit(23)\n").unwrap();
    let service = Service::start(&fixture, &document);
    let mut command = launch(&fixture);
    command.env("PYTHONPATH", modules);
    let output = support::Process::spawn(&fixture, command)
        .finish_with_timeout(std::time::Duration::from_secs(25));
    assert_eq!(
        output.status.code(),
        Some(23),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    service.released(&fixture);
}

#[test]
fn model_policy_admission_uses_the_worker_client_versions() {
    for (openai, httpx2, supported) in [
        ("3.65.0", "2.17.0", false),
        ("3.46.0", "2.18.1", false),
        ("3.46.0", "2.17.0", true),
    ] {
        let fixture = Fixture::new();
        let mut document = setup(&fixture, "2.0.6");
        metadata(&fixture, "openai", openai);
        metadata(&fixture, "httpx2", httpx2);
        fixture.provider(&mut document);
        document["spec"]["events"]["compact.before"] = json!({"enabled":true,"steps":[]});
        let mut candidate = document.clone();
        candidate["spec"]["events"] =
            json!({"model.before_request": document["spec"]["events"]["tool.before"]});
        candidate["spec"]["events"]["model.before_request"]["required"] = json!(true);
        candidate["spec"]["providers"]["policy"]["transport"]["argv"] = json!([
            fixture.python,
            concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/tests/fixtures/agentscope/model_requests.py"
            ),
            "provider",
            fixture.root
        ]);
        if !supported {
            fixture.save(&candidate);
            let output = fixture.run(launch(&fixture));
            let error = String::from_utf8_lossy(&output.stderr);
            assert!(
                !output.status.success() && error.contains("lacks an enabled event"),
                "{error}"
            );
            assert!(!fixture.root.join("state").exists());
        }

        let service = Service::start(&fixture, &document);
        let mut prepare = fixture.command();
        prepare.args([
            "instance", "prepare", "--config", "aw.json", "--agent", "sdk",
        ]);
        let registration = fixture.successful(prepare);
        let binding = registration["binding"].as_str().unwrap();
        let mut ready = fixture.command();
        ready.args(["scope", "--adapter", "agentscope"]).args([
            "--binding",
            binding,
            "--action",
            "ready",
        ]);
        let pid = json!({"pid": std::process::id()}).to_string();
        let output = fixture.run_input(ready, Some(pid.as_bytes()));
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let revision = || service.status()["instances"][0]["policy_revision"].clone();
        let before = revision();
        assert!(before.is_string());
        fs::write(fixture.root.join("candidate.json"), candidate.to_string()).unwrap();
        let mut update = fixture.agent_command("update", "sdk");
        update.args(["--policy", "candidate.json"]);
        let output = fixture.run(update);
        let error = String::from_utf8_lossy(&output.stderr);
        assert_eq!(output.status.success(), supported, "{error}");
        if !supported {
            assert!(error.contains("native_policy_unsupported"), "{error}");
        }
        assert_eq!(before != revision(), supported);
        let mut release = fixture.command();
        release.args(["instance", "release", "--binding", binding]);
        assert!(fixture.run(release).status.success());
        service.released(&fixture);
    }
}
