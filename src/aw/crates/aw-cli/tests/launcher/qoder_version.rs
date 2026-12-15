//! Qoder version and submission contracts using the native-host fixture.

#[path = "qoder_matcher.rs"]
mod qoder_matcher;

use super::{hooks, Fixture, Service};
use serde_json::{json, Value};
use std::fs;

#[test]
fn qoder_versions_share_the_hook_contract_and_keep_actual_version_evidence() {
    for version in [
        "1.1.63".to_owned(),
        "1.1.64-preview".to_owned(),
        "2.0.0".to_owned(),
        "1.1.64".to_owned(),
        "1.1.66".to_owned(),
        "1.1.66-preview".to_owned(),
        "1.1.64+build.7".to_owned(),
        "1.1.100".to_owned(),
        format!("1.1.66+{}", "a".repeat(121)),
    ] {
        let fixture = Fixture::new();
        let mut document = fixture.document();
        fixture.provider(&mut document);
        let service = Service::start(&fixture, &document);
        for scenario in ["allow", "block"] {
            let mut command = fixture.launch(&["--run-id", scenario, "--scenario", scenario], None);
            command.env("FAKE_VERSION", &version);
            let report = fixture.successful(command);
            let blocked = scenario == "block";
            assert_eq!(report["tool_executed"], !blocked);
            assert_eq!(
                fixture.root.join(format!("tool-{scenario}")).exists(),
                !blocked
            );
            assert_eq!(
                hooks(&report, "PreToolUse")[0]["status"],
                if blocked { 2 } else { 0 }
            );
            if !blocked {
                assert_eq!(hooks(&report, "PostToolUse")[0]["status"], 0);
            }
            assert_eq!(
                fs::read_to_string(fixture.root.join("qoder-version-describe.txt")).unwrap(),
                version
            );
            assert_eq!(
                fs::read_to_string(fixture.root.join("qoder-version-invoke.txt")).unwrap(),
                version
            );
            service.released(&fixture);
        }
    }
}

#[test]
fn invalid_qoder_versions_are_rejected_before_binding() {
    let fixture = Fixture::new();
    let mut document = fixture.document();
    fixture.provider(&mut document);
    let service = Service::start(&fixture, &document);
    for (version, diagnostic) in [
        ("unknown", "expected a bare SemVer"),
        ("1.1", "expected a bare SemVer"),
        ("1.1.066", "expected a bare SemVer"),
        ("1.1.66+", "expected a bare SemVer"),
        ("v1.1.66", "expected a bare SemVer"),
        ("Qoder CLI 1.1.66", "expected a bare SemVer"),
        ("qodercli 1.1.66", "expected a bare SemVer"),
        ("1.1.66 (global)", "expected a bare SemVer"),
        ("1.1.66\ncommit: abc", "expected a bare SemVer"),
        (
            "Node.js 22.0.0 / Qoder CLI 1.1.63",
            "expected a bare SemVer",
        ),
    ] {
        let mut command = fixture.launch(&[], None);
        command.env("FAKE_VERSION", version);
        let output = fixture.run(command);
        assert!(!output.status.success());
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains(diagnostic), "{version:?}: {stderr}");
        if diagnostic == "expected a bare SemVer" {
            assert!(stderr.contains(&format!("got {version:?}")), "{stderr}");
        }
        assert_eq!(service.status()["bindings"], 0);
        assert!(!fixture.root.join("started-one").exists());
        assert!(!fixture.root.join("qoder-version-describe.txt").exists());
    }
    service.released(&fixture);
}

#[test]
fn oversized_qoder_versions_are_rejected_before_binding_or_provider_discovery() {
    let fixture = Fixture::new();
    let mut document = fixture.document();
    fixture.provider(&mut document);
    let service = Service::start(&fixture, &document);
    for version in ["v".repeat(129), "\u{00e9}".repeat(65)] {
        let mut command = fixture.launch(&[], None);
        command.env("FAKE_VERSION", version);
        let output = fixture.run(command);
        assert!(!output.status.success());
        assert!(String::from_utf8_lossy(&output.stderr).contains("1..128 bytes"));
        assert_eq!(service.status()["bindings"], 0);
        assert!(!fixture.root.join("started-one").exists());
        assert!(!fixture.root.join("qoder-version-describe.txt").exists());
    }
    service.released(&fixture);
}

#[test]
fn qoder_submission_checks_native_identity_and_failure_actions() {
    for (scenario, action, blocked) in [
        ("allow", "block", false),
        ("block", "block", true),
        ("error", "block", true),
        ("error", "report", false),
        ("missing-identity", "block", true),
    ] {
        let fixture = Fixture::new();
        let mut document = fixture.document();
        fixture.provider(&mut document);
        document["spec"]["events"] = json!({"input.submit":{"enabled":true,"steps":[
            {"id":"scan","provider":"policy","operation":"check","effects":["observe","block"],"on_error":action},
            {"id":"record","provider":"policy","operation":"check","effects":["observe"],"on_error":"report"}
        ]}});
        document["spec"]["agents"]["qoder"]["qoder"] = json!({"sequential":true});
        fixture.save(&document);
        let _service = Service::start(&fixture, &document);
        let report = fixture.successful(fixture.launch(&["--scenario", scenario], None));
        assert_eq!(report["tool_executed"], !blocked, "{scenario}: {report}");
        let callbacks = hooks(&report, "UserPromptSubmit");
        assert_eq!(callbacks[0]["status"], if blocked { 2 } else { 0 });
        if scenario == "allow" {
            assert!(callbacks.iter().all(|hook| hook["status"] == 0));
            let requests: Vec<Value> = std::fs::read_dir(&fixture.root)
                .unwrap()
                .map(Result::unwrap)
                .filter(|entry| entry.file_name().to_string_lossy().starts_with("provider-"))
                .map(|entry| serde_json::from_slice(&std::fs::read(entry.path()).unwrap()).unwrap())
                .filter(|request: &Value| request["method"] == "invoke")
                .collect();
            assert_eq!(requests.len(), 2);
            for request in requests {
                assert_eq!(request["event"]["turn_id"], "fixture-request");
                assert_eq!(request["event"]["input"]["text"], "check this input");
                assert_eq!(
                    request["event"]["native"]["request_set_id"],
                    "fixture-request"
                );
            }
        }
    }
}

#[test]
fn pre_compact_dispatches_once_without_a_synthetic_turn() {
    let fixture = Fixture::new();
    let mut document = fixture.document();
    fixture.compact_observers(&mut document);
    let service = Service::start(&fixture, &document);
    let report = fixture.successful(fixture.launch(&["--scenario", "compact"], None));
    let commands = hooks(&report, "PreCompact");
    assert_eq!(commands.len(), 1);
    assert_eq!(commands[0]["status"], 0);
    let events = fixture.compact_events();
    assert_eq!(events.len(), 2);
    assert_eq!(events[0], events[1]);
    let event = &events[0];
    assert_eq!(event["name"], "compact.before");
    assert_eq!(event["session_id"], "fixture-session");
    assert!(event.get("turn_id").is_none());
    assert_eq!(event["compaction"]["trigger"], "manual");
    assert_eq!(event["native"], json!({}));
    assert!(event.get("compaction_context").is_none());
    assert!(!event.to_string().contains("private"));
    service.released(&fixture);
}
