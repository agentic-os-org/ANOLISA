//! Claude callback transport fixtures; real CLI adoption uses the opt-in Python test.
#![cfg(target_os = "linux")]
// Only the fixture service and metadata helpers are used by this callback target.
#[allow(dead_code)]
#[path = "launcher/support.rs"]
mod support;
use aw_service::{Binding, Capabilities, Operation};
use serde_json::{json, Value};
use std::{collections::BTreeMap, fs, os::unix::fs::PermissionsExt, path::Path, time::Instant};
use support::{Fixture, Service, TIMEOUT};

#[path = "claude_sdk/event_receipt.rs"]
mod event_receipt;

#[path = "claude_sdk/submission.rs"]
mod submission;

#[path = "claude_sdk/stop_replay.rs"]
mod stop_replay;

#[path = "claude_sdk/probe.rs"]
mod probe;

#[test]
fn final_runtime_gate_checks_owned_bytes_and_native_identity() {
    let fixture = Fixture::new();
    let native = Path::new(env!("CARGO_MANIFEST_DIR")).join("../aw-adapter/native");
    let mut command = std::process::Command::new("node");
    command
        .args(["--test", "--test-reporter=tap"])
        .arg(native.join("shared/js-runtime/fetch-gate.test.mjs"))
        .arg(native.join("shared/js-runtime/final-records.test.mjs"))
        .arg(native.join("shared/final-records-race.test.mjs"))
        .arg(native.join("claude-sdk/final-gate.test.mjs"))
        .arg(native.join("claude-sdk/final-preload.test.mjs"))
        .arg(native.join("claude-sdk/typescript-bridge.test.mjs"));
    let output = support::Process::spawn(&fixture, command)
        .finish_with_timeout(std::time::Duration::from_secs(45));
    assert!(
        output.status.success(),
        "{}\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(String::from_utf8_lossy(&output.stdout).contains("# pass 41\n"));
}

#[test]
fn final_factory_rejects_uncovered_delivery_paths() {
    let fixture = Fixture::new();
    let root = Path::new(env!("CARGO_MANIFEST_DIR"));
    let mut command = std::process::Command::new(&fixture.python);
    command
        .arg("-B")
        .arg(root.join("tests/fixtures/claude-sdk/final_contract.py"))
        .arg(root.join("../aw-adapter/native/claude-sdk"));
    // One process exercises all three modes up to the 1,024-record limit.
    let output = support::Process::spawn(&fixture, command)
        .finish_with_timeout(std::time::Duration::from_secs(45));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success() && stderr.contains("Ran 7 tests") && stderr.contains("\nOK\n"),
        "{stderr}"
    );
}

#[test]
fn native_configuration_preserves_sources_plugins_and_http_mcp() {
    let fixture = Fixture::new();
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let mut command = std::process::Command::new(&fixture.python);
    command
        .arg("-B")
        .arg(root.join("tests/fixtures/claude-sdk/options_contract.py"))
        .arg(root.join("../aw-adapter/native/claude-sdk"));
    let output = fixture.run(command);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success() && stderr.contains("\nOK\n"),
        "{stderr}"
    );
}

#[test]
fn resident_model_settings_preserve_native_precedence_and_require_relay_adoption() {
    let fixture = Fixture::new();
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let mut command = std::process::Command::new(&fixture.python);
    command
        .arg("-B")
        .arg(root.join("tests/fixtures/claude-sdk/settings_contract.py"))
        .arg(root.join("../aw-adapter/native/claude-sdk"));
    let output = fixture.run(command);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success() && stderr.contains("Ran 11 tests") && stderr.contains("\nOK\n"),
        "{stderr}"
    );
}

#[test]
fn managed_response_iterators_close_before_native_teardown() {
    let fixture = Fixture::new();
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let mut command = std::process::Command::new(&fixture.python);
    command
        .arg("-B")
        .arg(root.join("tests/fixtures/claude-sdk/receive_contract.py"))
        .arg(root.join("../aw-adapter/native/claude-sdk"));
    let output = fixture.run(command);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success() && stderr.contains("Ran 19 tests") && stderr.contains("\nOK\n"),
        "{stderr}"
    );
}

#[test]
fn resident_report_recovery_preserves_failure_fences() {
    let fixture = Fixture::new();
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let mut command = std::process::Command::new(&fixture.python);
    command
        .args(["-B"])
        .arg(root.join("tests/fixtures/claude-sdk/report_contract.py"))
        .arg(root.join("../aw-adapter/native/claude-sdk"));
    let output = fixture.run(command);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success() && stderr.contains("Ran 8 tests") && stderr.contains("\nOK\n"),
        "{stderr}"
    );
}

#[test]
fn managed_mcp_freezes_registered_tools_and_checked_results() {
    let fixture = Fixture::new();
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let mut command = std::process::Command::new(&fixture.python);
    command
        .args(["-B"])
        .arg(root.join("tests/fixtures/claude-sdk/mcp_contract.py"))
        .arg(root.join("../aw-adapter/native/claude-sdk/aw_mcp.py"));
    let output = fixture.run(command);
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(String::from_utf8_lossy(&output.stderr).contains("Ran 11 tests"));
}

#[test]
fn claude_hook_cli_preserves_deny_success_failure_identity_and_audit() {
    let fixture = Fixture::new();
    let mut document = fixture.document();
    document["spec"]["agents"] =
        json!({"claude":{"adapter":"claude-sdk","argv":["python3","worker.py"]}});
    fixture.provider(&mut document);
    let service = Service::start(&fixture, &document);
    let binding: Binding = serde_json::from_value(
        service
            .client
            .call(
                Operation::Bind {
                    target: "claude".into(),
                    capabilities: Capabilities {
                        post_permission: false,
                        failure_actions: Default::default(),
                        adapter: "claude-sdk".into(),
                        version: "0.2.88".into(),
                        entrypoint: "sdk-worker".into(),
                        events: BTreeMap::from([
                            ("tool.before".into(), vec!["observe".into(), "block".into()]),
                            ("tool.after".into(), vec!["observe".into()]),
                        ]),
                    },
                    cwd: fixture.root.to_str().unwrap().into(),
                    environment: fixture
                        .command()
                        .get_envs()
                        .filter_map(|(key, value)| {
                            value.map(|value| (key.to_owned(), value.to_owned()))
                        })
                        .collect(),
                },
                Instant::now() + TIMEOUT,
            )
            .unwrap(),
    )
    .unwrap();
    let path = fixture.root.join("binding.json");
    fs::write(&path, json!({"adapter":"claude-sdk","binding":binding,"socket":fixture.root.join("state/aw.sock"),"cwd":fixture.root,"events":{
        "tool.before":{"budget_ms":5000,"steps":{"check":"block"}},"tool.after":{"budget_ms":5000,"steps":{"record":"report"}}
    }}).to_string()).unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    for (index, event, name, deny, expected) in [
        (0, "tool.before", "PreToolUse", false, 0),
        (1, "tool.before", "PreToolUse", true, 2),
        (0, "tool.after", "PostToolUse", false, 0),
        (2, "tool.before", "PreToolUse", false, 0),
        (2, "tool.after", "PostToolUseFailure", false, 0),
    ] {
        let payload = json!({"session_id":"native-session","cwd":fixture.root,"tool_use_id":format!("native-{index}"),"tool_name":"Bash","tool_input":{"command":"fixture","deny":deny},"hook_event_name":name,"scenario":if deny {"block"} else {"observe"},"tool_response":"native-success","error":"native-failure"});
        let input = fixture.root.join(format!("input-{index}-{event}.json"));
        fs::write(&input, payload.to_string()).unwrap();
        let mut command = fixture.command();
        command
            .args(["hook", "--adapter", "claude-sdk", "--binding"])
            .arg(&path)
            .args([
                "--event",
                event,
                "--step",
                if event == "tool.before" {
                    "check"
                } else {
                    "record"
                },
                "--on-error",
                if event == "tool.before" {
                    "block"
                } else {
                    "report"
                },
            ])
            .stdin(fs::File::open(input).unwrap());
        let result = command.output().unwrap();
        assert_eq!(
            result.status.code(),
            Some(expected),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
    }
    let mut found = BTreeMap::new();
    for entry in fs::read_dir(fixture.root.join("state/journal")).unwrap() {
        let path = entry.unwrap().path();
        if path
            .extension()
            .is_none_or(|extension| extension != "jsonl")
        {
            continue;
        }
        let entries: Vec<Value> = fs::read_to_string(path)
            .unwrap()
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        let Some(event) = entries[0]["record"]["plan"].get("event") else {
            continue;
        };
        let response = service
            .client
            .call(
                Operation::Audit {
                    key: entries[0]["event_key"].as_str().unwrap().into(),
                },
                Instant::now() + TIMEOUT,
            )
            .unwrap();
        assert!(response.is_object());
        found.insert(
            (
                event["tool"]["call_id"].as_str().unwrap().to_owned(),
                event["name"].as_str().unwrap().to_owned(),
            ),
            event["session_id"].clone(),
        );
    }
    assert_eq!(found.len(), 5);
    for index in [0, 2] {
        assert_eq!(
            found[&(format!("native-{index}"), "tool.before".into())],
            found[&(format!("native-{index}"), "tool.after".into())]
        );
    }
    service
        .client
        .call(
            Operation::ReleaseInstance {
                instance_id: binding.instance_id,
            },
            Instant::now() + TIMEOUT,
        )
        .unwrap();
    service.released(&fixture);
}

#[test]
fn model_producer_identity_and_callback_drain_contracts() {
    let fixture = Fixture::new();
    let mut command = std::process::Command::new(&fixture.python);
    command.arg("-I").arg(
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/identity_contract.py"),
    );
    let output = fixture.run(command);
    assert!(
        output.status.success()
            && String::from_utf8_lossy(&output.stderr).contains("Ran 21 tests")
            && String::from_utf8_lossy(&output.stderr).contains("\nOK\n"),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
}

#[test]
fn sdk_and_cli_releases_reach_readiness_checks_without_a_version_allowlist() {
    for version in [
        "0.2.87:2.1.160 (Claude Code)",
        "0.2.89:2.1.162 (Claude Code)",
        "1.0.0rc1:3.0.0 (Claude Code)",
    ] {
        let fixture = Fixture::new();
        let host = fixture.root.join("python-probe");
        fs::write(
            &host,
            format!("#!/usr/bin/python3\nimport sys\nfrom pathlib import Path\nif sys.argv[1] == '-c': Path(sys.argv[3]).write_text({version:?})\n"),
        )
        .unwrap();
        fs::set_permissions(&host, fs::Permissions::from_mode(0o700)).unwrap();
        let mut document = fixture.document();
        document["spec"]["agents"] =
            json!({"sdk":{"adapter":"claude-sdk","argv":[host,"worker.py"]}});
        let service = Service::start(&fixture, &document);
        let mut command = fixture.command();
        command
            .args(["run", "--config"])
            .arg(fixture.root.join("aw.json"))
            .args(["--agent", "sdk"]);
        let output = fixture.run(command);
        assert!(!output.status.success());
        assert!(
            String::from_utf8_lossy(&output.stderr).contains("before native hooks became ready")
        );
        service.released(&fixture);
    }
}

#[test]
fn shared_python_scope_monitors_failure_and_joins_concurrent_cleanup() {
    let fixture = Fixture::new();
    let mut command = std::process::Command::new(&fixture.python);
    command
        .arg(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/scope_contract.py"));
    let output = fixture.run(command);
    let report = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success() && report.contains("Ran 6 tests"),
        "{report}"
    );
}
