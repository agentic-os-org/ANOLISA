//! Profile launcher contracts without an installed framework or model credentials.
#![cfg(target_os = "linux")]
#[allow(dead_code)]
#[path = "regression/tool_scope.rs"]
mod scope;
#[allow(dead_code)]
#[path = "launcher/support.rs"]
mod support;

use serde_json::{json, Value};
use std::{fs, os::unix::fs::PermissionsExt, path::Path, process::Command};
use support::{Fixture, Service};

#[test]
fn final_preload_checks_builds_and_child_environment() {
    let fixture = Fixture::new();
    let native = Path::new(env!("CARGO_MANIFEST_DIR")).join("../aw-adapter/native");
    let mut command = Command::new("node");
    command
        .args(["--test", "--test-reporter=tap"])
        .arg(native.join("deepseek-harness/final-preload.test.mjs"))
        .arg(native.join("shared/js-runtime/module-patch.test.mjs"));
    let output = fixture.run(command);
    assert!(
        output.status.success(),
        "{}\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(String::from_utf8_lossy(&output.stdout).contains("# pass 3"));
}

fn setup(f: &Fixture, mode: &str) -> Value {
    let node = std::env::split_paths(&std::env::var_os("PATH").unwrap_or_default())
        .map(|p| p.join("node"))
        .find(|p| p.is_file())
        .expect("Node.js is required");
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/deepseek-harness");
    let executable = f.root.join("dsh");
    fs::write(&executable, format!("#!{}\nimport os,sys\nif sys.argv[1:] == ['--version']: print('0.2.1-rc.5'); sys.exit(0)\nos.execv({:?}, [{:?}, {:?}, *sys.argv[1:]])\n",
        f.python.display(), node, node, fixture.join("synthetic.mjs"))).unwrap();
    fs::set_permissions(&executable, fs::Permissions::from_mode(0o700)).unwrap();
    let mut document = f.document();
    document["spec"]["agents"] = json!({"dsh":{"adapter":"deepseek-harness",
        "argv":[executable, "--profile", "headless", "task"]}});
    document["spec"]["providers"] = json!({"policy":{"protocol":"aw-provider/v1alpha2",
        "config":{}, "timeout_ms":1000, "max_output_bytes":65536,
        "transport":{"type":"stdio", "location":"agent", "argv":[f.python, fixture.join("policy.py"), f.root, mode]}}});
    document["spec"]["events"] = json!({
        "tool.before":{"enabled":true, "steps":[
            {"id":"scan", "provider":"policy", "operation":"scan", "effects":["block"], "on_error":"block"},
            {"id":"tail", "provider":"policy", "operation":"scan", "effects":["observe"], "on_error":"report"}]},
        "tool.after":{"enabled":true, "steps":[
            {"id":"compress", "provider":"policy", "operation":"record", "effects":["replace_result"], "on_error":"report"}]}
    });
    document
}

fn launch(f: &Fixture, mode: &str) -> Command {
    let mut command = f.command();
    command
        .args(["run", "--config"])
        .arg(f.root.join("aw.json"))
        .args(["--agent", "dsh"])
        .env("DSH_TEST_MODE", mode);
    command
}

#[test]
fn pre_compact_observers_share_the_start_marker_and_drain_after_failure() {
    let f = Fixture::new();
    let mut document = setup(&f, "allow");
    f.compact_observers(&mut document);
    let service = Service::start(&f, &document);
    assert_eq!(f.successful(launch(&f, "compact"))["executed"], true);
    let events = f.compact_events();
    assert_eq!(events.len(), 2);
    assert_eq!(events[0], events[1]);
    assert_eq!(events[0]["turn_id"], "0");
    assert_eq!(
        events[0]["compaction"],
        json!({"id":"native-operation","trigger":"automatic"})
    );
    assert_eq!(events[0]["native"], json!({}));
    service.released(&f);
}

#[test]
fn profile_overlay_blocks_tools_and_releases_binding() {
    for mode in ["allow", "deny", "bypass", "error"] {
        let f = Fixture::new();
        let document = setup(&f, if mode == "error" { "error" } else { "replace" });
        let service = Service::start(&f, &document);
        let output = f.run(launch(&f, mode));
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let result: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(
            result["executed"],
            mode == "allow",
            "{mode}: {result}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert_eq!(result["result"]["isError"], mode != "allow");
        if mode == "allow" {
            assert_eq!(result["result"]["content"][0]["text"], "compact");
            assert_eq!(result["result"]["value"], "canonical");
            assert_eq!(result["result"]["meta"]["kept"], true);
        }
        service.released(&f);
    }
}

#[test]
fn profile_entrypoints_preserve_the_overlay() {
    for args in [
        json!(["--profile", "web", "task"]),
        json!(["headless", "task"]),
        json!(["--profile=sdk", "task"]),
        json!([
            "--profile",
            "custom",
            "--from-default-profile",
            "headless",
            "task"
        ]),
    ] {
        let f = Fixture::new();
        let mut document = setup(&f, "replace");
        let mut argv = vec![document["spec"]["agents"]["dsh"]["argv"][0].clone()];
        argv.extend(args.as_array().unwrap().clone());
        document["spec"]["agents"]["dsh"]["argv"] = json!(argv);
        let service = Service::start(&f, &document);
        let output = f.run(launch(&f, "deny"));
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let result: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(result["executed"], false);
        service.released(&f);
    }
}

#[test]
fn non_agent_commands_fail_before_service_start() {
    for args in [
        json!(["plugin", "--profile", "web", "add", "example"]),
        json!(["--patch", "overlay.json"]),
        json!(["--profile", "headless", "--dump-config"]),
        json!(["--profile", "headless", "--patch"]),
    ] {
        let f = Fixture::new();
        let mut document = setup(&f, "replace");
        let mut argv = vec![document["spec"]["agents"]["dsh"]["argv"][0].clone()];
        argv.extend(args.as_array().unwrap().clone());
        document["spec"]["agents"]["dsh"]["argv"] = json!(argv);
        f.save(&document);
        assert!(!f.run(launch(&f, "allow")).status.success());
        assert!(!f.root.join("state").exists());
    }
}

#[test]
fn another_version_uses_the_same_native_contract() {
    let f = Fixture::new();
    let mut document = setup(&f, "replace");
    let executable = f.root.join("dsh");
    fs::write(
        &executable,
        fs::read_to_string(&executable)
            .unwrap()
            .replace("0.2.1-rc.5", "0.2.2"),
    )
    .unwrap();
    let service = Service::start(&f, &document);
    let output = f.run(launch(&f, "deny"));
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let result: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(result["executed"], false);
    service.released(&f);
    drop(service);
    document["spec"]["events"]["tool.after"]["steps"][0]["on_error"] = json!("withhold_result");
    let service = Service::start(&f, &document);
    let rejected = f.run(launch(&f, "allow"));
    assert!(!rejected.status.success());
    assert!(String::from_utf8_lossy(&rejected.stderr).contains("failure action is not supported"));
    service.released(&f);
}

#[test]
fn invalid_release_or_profile_fails_before_service_start() {
    for (release, profile) in [
        ("unknown", "headless".to_owned()),
        ("0.2.1-rc.5", "x".repeat(129)),
        ("0.2.1-rc.5", "bad\nprofile".to_owned()),
    ] {
        let f = Fixture::new();
        let mut document = setup(&f, "replace");
        document["spec"]["agents"]["dsh"]["argv"][2] = json!(profile);
        let executable = f.root.join("dsh");
        fs::write(
            &executable,
            fs::read_to_string(&executable)
                .unwrap()
                .replace("0.2.1-rc.5", release),
        )
        .unwrap();
        f.save(&document);
        assert!(!f.run(launch(&f, "allow")).status.success());
        assert!(!f.root.join("state").exists());
    }
}

#[test]
fn cordis_bridge_attaches_by_pid_and_adopts_each_task_result() {
    for (mode, action) in [
        ("replace", "withhold_result"),
        ("error-after", "withhold_result"),
        ("error-after", "report"),
    ] {
        let f = Fixture::new();
        let mut document = setup(&f, mode);
        document["spec"]["events"]["session.start"] = json!({"enabled":true, "steps":[
            {"id":"start","provider":"policy","operation":"start","effects":["observe"],"on_error":"report"}]});
        document["spec"]["events"]["tool.after"]["steps"][0]["on_error"] = json!(action);
        let service = Service::start(&f, &document);
        fs::set_permissions(f.root.join("aw.json"), fs::Permissions::from_mode(0o600)).unwrap();
        let mut descriptor = f.command();
        descriptor
            .args(["config", "descriptor", "--config"])
            .arg(f.root.join("aw.json"))
            .args(["--agent", "dsh", "--profile", "deepseek-cordis-hooks"]);
        let descriptor = f.successful(descriptor);
        fs::write(
            f.root.join("deployment.json"),
            serde_json::to_vec(&descriptor).unwrap(),
        )
        .unwrap();
        fs::set_permissions(
            f.root.join("deployment.json"),
            fs::Permissions::from_mode(0o600),
        )
        .unwrap();
        let mut node = Command::new("node");
        node.current_dir(&f.root)
            .env_clear()
            .env("PATH", std::env::var_os("PATH").unwrap())
            .env("HOME", f.root.join("home"))
            .arg(
                Path::new(env!("CARGO_MANIFEST_DIR"))
                    .join("tests/fixtures/deepseek-harness/sdk.mjs"),
            )
            .arg(env!("CARGO_BIN_EXE_aw"))
            .arg(mode);
        let output = f.run(node);
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        service.released(&f);
    }
}

#[test]
fn shadow_match_opens_event_without_replacing_result() {
    let f = Fixture::new();
    let report = scope::mixed_shadow(
        &f,
        &mut setup(&f, "allow"),
        launch(&f, "allow"),
        "bash",
        "file_read",
    );
    assert_eq!(report["executed"], true);
    assert_eq!(report["result"]["content"][0]["text"], "original");
}

#[test]
fn oversized_shadow_failure_only_denies_a_matching_guard() {
    for (guard, allowed) in [("file_read", true), ("bash", false)] {
        let f = Fixture::new();
        assert_eq!(
            scope::oversized_before(
                &f,
                &mut setup(&f, "allow"),
                launch(&f, "allow"),
                "bash",
                guard
            ),
            allowed
        );
    }
}
