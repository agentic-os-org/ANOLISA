//! Real resident plugin registration and service wiring over framework doubles.

use super::*;

fn resident(fixture: &Fixture, after: &str) -> Value {
    let mut document = setup(fixture);
    fs::copy(
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/qwenpaw/resident_host.py"),
        fixture.root.join("fake qwenpaw"),
    )
    .unwrap();
    fs::set_permissions(
        fixture.root.join("fake qwenpaw"),
        fs::Permissions::from_mode(0o700),
    )
    .unwrap();
    fixture.provider(&mut document);
    document["spec"]["providers"]["policy"]["transport"]["argv"] = json!([
        "/usr/bin/python3",
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/qwenpaw/resident_provider.py"),
        fixture.root
    ]);
    document["spec"]["events"]["tool.after"]["steps"][0]["on_error"] = json!(after);
    document
}

fn events(fixture: &Fixture) -> Vec<Value> {
    fs::read_to_string(fixture.root.join("provider-events.jsonl"))
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

#[test]
fn mismatched_model_stack_rejects_startup_and_idle_update_but_preserves_tools() {
    let fixture = Fixture::new();
    let mut document = resident(&fixture, "report");
    let root = &fixture.root;
    let console = root.join("console");
    fs::write(&console, format!(
        "#!{}\nimport sys\nfrom qwenpaw.cli.main import cli\nif __name__ == '__main__':\n    sys.exit(cli())\n",
        fixture.python.display()
    )).unwrap();
    fs::set_permissions(&console, fs::Permissions::from_mode(0o700)).unwrap();
    document["spec"]["agents"]["qwenpaw"]["argv"][0] = json!(console);
    document["spec"]["providers"]["policy"]["transport"]["argv"] =
        json!([fixture.python, action(), root, "provider", "policy"]);
    let package = root.join("qwenpaw");
    for (name, body) in [
        ("__init__.py", ""),
        ("__version__.py", "__version__ = '2.2.2.post1'"),
        ("plugins/api.py", "class PluginApi: pass"),
        (
            "plugins/loader.py",
            "class PluginLoader: load_all_plugins = None",
        ),
        ("runtime/builder.py", "class AgentBuilder: build = None"),
        (
            "cli/main.py",
            include_str!("../fixtures/qwenpaw/native_resident_console.py"),
        ),
    ] {
        let path = package.join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, body).unwrap();
    }
    for (name, version) in [
        ("qwenpaw", "2.2.2.post1"),
        ("agentscope", "2.0.10"),
        ("openai", "0"),
        ("httpx", "0.29.0"),
    ] {
        let info = root.join(format!("{name}-{version}.dist-info"));
        fs::create_dir(&info).unwrap();
        fs::write(
            info.join("METADATA"),
            format!("Name: {name}\nVersion: {version}\n"),
        )
        .unwrap();
    }
    let mut candidate = document.clone();
    candidate["spec"]["events"] =
        json!({"model.before_request": document["spec"]["events"]["tool.before"]});
    fixture.save(&candidate);
    let rejected = |output: std::process::Output, message: &str| {
        let error = String::from_utf8_lossy(&output.stderr);
        assert!(
            !output.status.success() && error.contains(message),
            "{error}"
        );
    };
    rejected(fixture.run(launch(&fixture)), "lacks an enabled event");
    assert!(!root.join("state").exists());
    let service = Service::start(&fixture, &document);
    let mut app = support::Process::spawn(&fixture, launch(&fixture));
    app.wait_until("idle after tools", TIMEOUT, |_| {
        Ok((root.join("idle").exists(), String::new()))
    })
    .unwrap();
    let revision = service.status()["instances"][0]["policy_revision"].clone();
    assert!(revision.is_string());
    fs::write(root.join("candidate.json"), candidate.to_string()).unwrap();
    let mut update = fixture.agent_command("update", "qwenpaw");
    update.args(["--policy", "candidate.json"]);
    rejected(fixture.run(update), "native_policy_unsupported");
    assert_eq!(
        service.status()["instances"][0]["policy_revision"],
        revision
    );
    fs::write(root.join("resume"), "").unwrap();
    let output = app.finish();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        fs::read_to_string(root.join("tool-executed")).unwrap(),
        "call-0\ncall-1\ncall-0\ncall-1\n"
    );
    service.released(&fixture);
}

#[test]
fn first_reply_observes_session_before_any_tool() {
    let fixture = Fixture::new();
    let mut document = resident(&fixture, "report");
    document["spec"]["events"]["session.start"] = json!({"enabled":true, "required":true,
        "steps":[{"id":"start","provider":"policy","operation":"record",
                  "effects":["observe"],"on_error":"report"}]});
    let service = Service::start(&fixture, &document);
    fixture.successful(launch(&fixture));
    let events = events(&fixture);
    assert_eq!(events[0]["name"], "session.start");
    assert_eq!(events[0]["session_id"], "resident-session");
    assert_eq!(events[0]["native"]["seam"], "on_reply");
    assert_eq!(events[1]["name"], "tool.before");
    service.released(&fixture);
}

#[test]
fn withhold_failure_blocks_result_and_next_dispatch_through_launcher() {
    check_withhold_failure(false);
}

#[test]
fn boolean_after_failure_withholds_result_and_stops_next_dispatch() {
    check_withhold_failure(true);
}

fn check_withhold_failure(boolean: bool) {
    let fixture = Fixture::new();
    let mut document = resident(&fixture, "withhold_result");
    if boolean {
        document["spec"]["providers"]["broken"] = json!({
            "transport":{"type":"stdio","location":"agent","argv":["/usr/bin/python3","-c","import sys; sys.stdin.read(); print('invalid boolean')"]},
            "timeout_ms":1000,"max_output_bytes":32});
        document["spec"]["events"]["tool.after"]["steps"] = json!([{
            "id":"record","provider":"broken","effects":["observe"],"on_error":"withhold_result"}]);
    }
    let service = Service::start(&fixture, &document);
    let mut command = launch(&fixture);
    command.env("FAKE_QWENPAW_AFTER_FAILURE", "1");
    let result = fixture.successful(command);
    assert_eq!(result["ready_hook_count"], 2);
    assert_eq!(result["failure"], "ResidentFailure");
    assert_eq!(result["results"], json!([]));
    assert_eq!(
        fs::read_to_string(fixture.root.join("tool-executed")).unwrap(),
        "call-0\n"
    );
    assert!(!fixture.root.join("native-chunks.jsonl").exists());
    let callbacks = events(&fixture);
    assert_eq!(callbacks.len(), if boolean { 1 } else { 2 });
    assert_eq!(callbacks[0]["name"], "tool.before");
    if !boolean {
        assert_eq!(callbacks[1]["name"], "tool.after");
    }
    let recent = service
        .client
        .call(Operation::RecentExecutions, Instant::now() + TIMEOUT)
        .unwrap();
    let after = recent["items"]
        .as_array()
        .unwrap()
        .iter()
        .find(|record| record["step_id"] == "record")
        .unwrap();
    assert_eq!(after["failure_action"], "withhold_result");
    assert_eq!(after["failure"], if boolean { "protocol" } else { "exit" });
    let durable_withhold = fixture.journals().any(|text| {
        text.lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .any(|record| record["record"]["failure_action"] == "withhold_result")
    });
    assert!(
        durable_withhold,
        "strict failure must reach the durable audit"
    );
    preserved(&fixture);
    service.released(&fixture);
}

#[test]
fn checked_after_only_publishes_one_chunk_per_tool() {
    let fixture = Fixture::new();
    let mut document = resident(&fixture, "withhold_result");
    document["spec"]["events"]
        .as_object_mut()
        .unwrap()
        .remove("tool.before");
    let service = Service::start(&fixture, &document);
    let result = fixture.successful(launch(&fixture));
    assert_eq!(result["failure"], Value::Null);
    let output = result["results"].as_array().unwrap();
    assert_eq!(output.len(), 4);
    for pair in output.chunks_exact(2) {
        assert_eq!(pair[0]["is_last"], true);
        assert_eq!(pair[0]["content"], pair[1]["content"]);
        assert_eq!(pair[0]["state"], pair[1]["state"]);
        assert_eq!(pair[0]["content"][0]["text"], "protected tool output");
        assert!(pair[1].get("is_last").is_none());
    }
    let callbacks = events(&fixture);
    assert_eq!(callbacks.len(), 2);
    assert!(callbacks.iter().all(|event| event["name"] == "tool.after"));
    assert_eq!(
        fs::read_to_string(fixture.root.join("tool-executed")).unwrap(),
        "call-0\ncall-1\n"
    );
    assert!(!fixture.root.join("native-chunks.jsonl").exists());
    preserved(&fixture);
    service.released(&fixture);
}

#[test]
fn report_failure_preserves_results_and_next_dispatch_through_launcher() {
    let fixture = Fixture::new();
    let document = resident(&fixture, "report");
    let service = Service::start(&fixture, &document);
    let mut command = launch(&fixture);
    command.env("FAKE_QWENPAW_AFTER_FAILURE", "1");
    let result = fixture.successful(command);
    assert_eq!(result["failure"], Value::Null);
    assert_eq!(result["results"].as_array().unwrap().len(), 2);
    assert_eq!(
        result["results"][0]["content"][0]["text"],
        "protected tool output"
    );
    assert_eq!(
        fs::read_to_string(fixture.root.join("tool-executed")).unwrap(),
        "call-0\ncall-1\n"
    );
    assert_eq!(events(&fixture).len(), 4);
    assert_eq!(
        fs::read_to_string(fixture.root.join("native-chunks.jsonl"))
            .unwrap()
            .lines()
            .count(),
        2
    );
    preserved(&fixture);
    service.released(&fixture);
}

#[test]
fn before_denial_prevents_native_execution_through_resident_factory() {
    let fixture = Fixture::new();
    let document = resident(&fixture, "withhold_result");
    let service = Service::start(&fixture, &document);
    let mut command = launch(&fixture);
    command.env("FAKE_QWENPAW_DENY", "1");
    let result = fixture.successful(command);
    assert_eq!(result["failure"], Value::Null);
    assert_eq!(result["results"][0]["state"], "denied");
    assert_eq!(
        result["results"][0]["content"][0]["text"],
        r#"[tokenless:rewrite] Retry this tool with arguments: {"command":"rtk git status"}"#
    );
    assert!(!fixture.root.join("tool-executed").exists());
    assert_eq!(events(&fixture).len(), 4);
    preserved(&fixture);
    service.released(&fixture);
}

#[test]
fn registration_and_missing_factory_fail_closed_and_release_launch() {
    for variable in ["FAKE_QWENPAW_DISABLED", "FAKE_QWENPAW_DROP_FACTORY"] {
        let fixture = Fixture::new();
        let document = resident(&fixture, "withhold_result");
        let service = Service::start(&fixture, &document);
        let mut command = launch(&fixture);
        command.env(variable, "1");
        let output = fixture.run(command);
        assert!(!output.status.success());
        let diagnostics = String::from_utf8_lossy(&output.stderr);
        assert!(
            diagnostics.contains(if variable == "FAKE_QWENPAW_DISABLED" {
                "configuration disables the AW plugin"
            } else {
                "requires one installed resident middleware"
            }),
            "{diagnostics}"
        );
        assert!(!fixture.root.join("tool-executed").exists());
        assert!(!fixture.root.join("provider-events.jsonl").exists());
        preserved(&fixture);
        service.released(&fixture);
    }
}

#[test]
fn reloadable_entry_rejects_withhold_before_service_or_plugin_creation() {
    let fixture = Fixture::new();
    let document = resident(&fixture, "withhold_result");
    fixture.save(&document);
    let mut command = launch(&fixture);
    command.arg("--reloadable");
    let output = fixture.run(command);
    assert!(!output.status.success());
    let diagnostics = String::from_utf8_lossy(&output.stderr);
    assert!(
        diagnostics.contains("failure action is not supported"),
        "{diagnostics}"
    );
    assert!(!fixture.root.join("state").exists());
    assert!(!fixture.root.join("tool-executed").exists());
    preserved(&fixture);
}

fn maximum_command_denial(event: &str) -> Value {
    let fixture = Fixture::new();
    let mut document = resident(&fixture, "report");
    document["spec"]["providers"] = json!({"gate":{
        "reply":"decision","timeout_ms":1000,"max_output_bytes":65536,
        "transport":{"type":"stdio","location":"agent","argv":["/usr/bin/python3","-c",
            "import sys; sys.stdin.read(); sys.stderr.write('x' * 65536); sys.exit(2)"]}
    }});
    document["spec"]["events"] = json!({event:{"enabled":true,"steps":[
        {"id":"check","provider":"gate","effects":["block"],"on_error":"report"}
    ]}});
    let service = Service::start(&fixture, &document);
    let mut command = launch(&fixture);
    if event == "input.submit" {
        command.env("FAKE_QWENPAW_SUBMIT", "1");
    }
    let result = fixture.successful(command);
    assert!(!fixture.root.join("model-request").exists());
    assert!(!fixture.root.join("tool-executed").exists());
    service.released(&fixture);
    result
}

#[test]
fn maximum_command_denial_prevents_tool_execution() {
    let result = maximum_command_denial("tool.before");
    assert_eq!(result["results"][0]["state"], "denied");
    assert_eq!(
        result["results"][0]["content"][0]["text"],
        "x".repeat(65536)
    );
}

#[test]
fn maximum_command_denial_prevents_submission() {
    let result = maximum_command_denial("input.submit");
    assert_eq!(result["failure"], "SubmissionDenied");
}

#[test]
fn native_denial_text_survives_resident_scope_transport() {
    let fixture = Fixture::new();
    let mut document = resident(&fixture, "withhold_result");
    native(&fixture, &mut document, "tool.before", "block");
    let service = Service::start(&fixture, &document);
    let result = fixture.successful(launch(&fixture));
    assert_eq!(result["results"][0]["state"], "denied");
    assert_eq!(result["results"][0]["content"][0]["text"], "native block");
    assert!(!fixture.root.join("tool-executed").exists());
    preserved(&fixture);
    service.released(&fixture);
}

#[test]
fn native_early_terminal_consumer_observes_completed_finalizers() {
    let fixture = Fixture::new();
    let document = resident(&fixture, "withhold_result");
    let service = Service::start(&fixture, &document);
    let mut command = launch(&fixture);
    command.env("FAKE_QWENPAW_EARLY_TERMINAL", "1");
    let result = fixture.successful(command);
    assert_eq!(result["failure"], Value::Null);
    let results = result["results"].as_array().unwrap();
    assert_eq!(results.len(), 4);
    assert_eq!(
        results
            .iter()
            .filter(|item| item["is_last"] == true)
            .count(),
        2
    );
    for index in 0..2 {
        assert_eq!(
            fs::read_to_string(fixture.root.join(format!("call-{index}-finalized"))).unwrap(),
            "done"
        );
    }
    assert_eq!(events(&fixture).len(), 4);
    preserved(&fixture);
    service.released(&fixture);
}

#[test]
fn submit_policy_blocks_before_native_reply_and_preserves_configuration() {
    for (deny, failure, policy, blocked) in [
        (false, false, "block", false),
        (true, false, "report", true),
        (false, true, "block", true),
        (false, true, "report", false),
    ] {
        let fixture = Fixture::new();
        let mut document = resident(&fixture, "report");
        document["spec"]["events"]["input.submit"] =
            document["spec"]["events"]["tool.before"].clone();
        document["spec"]["events"]["input.submit"]["steps"][0]["on_error"] = json!(policy);
        let mut second = document["spec"]["events"]["input.submit"]["steps"][0].clone();
        second["id"] = json!("second-submit-check");
        document["spec"]["events"]["input.submit"]["steps"]
            .as_array_mut()
            .unwrap()
            .push(second);
        let service = Service::start(&fixture, &document);
        let mut command = launch(&fixture);
        command.env("FAKE_QWENPAW_SUBMIT", "1");
        if deny {
            command.env("FAKE_QWENPAW_SUBMIT_DENY", "1");
        }
        if failure {
            command.env("FAKE_QWENPAW_SUBMIT_FAILURE", "1");
        }
        let result = fixture.successful(command);
        assert_eq!(
            result["failure"],
            if blocked {
                json!("SubmissionDenied")
            } else {
                Value::Null
            }
        );
        assert_eq!(fixture.root.join("model-request").exists(), !blocked);
        assert_eq!(fixture.root.join("tool-executed").exists(), !blocked);
        let callbacks = events(&fixture);
        assert_eq!(
            callbacks
                .iter()
                .filter(|event| event["name"] == "input.submit")
                .count(),
            if blocked { 1 } else { 2 }
        );
        assert_eq!(callbacks[0]["input"]["text"], "fresh user input");
        assert!(callbacks[0].get("tool").is_none());
        preserved(&fixture);
        service.released(&fixture);
    }
}

#[test]
fn resident_callbacks_keep_verified_observation_until_scope_cleanup() {
    let fixture = Fixture::new();
    let mut document = resident(&fixture, "report");
    fixture.observation(&mut document, "qwenpaw");
    let service = Service::start(&fixture, &document);
    assert_eq!(fixture.successful(launch(&fixture))["failure"], Value::Null);
    let records: Vec<Value> = fs::read_dir(fixture.root.join("state/journal"))
        .unwrap()
        .flat_map(|entry| {
            fs::read_to_string(entry.unwrap().path())
                .unwrap()
                .lines()
                .map(|line| serde_json::from_str::<Value>(line).unwrap()["record"].clone())
                .collect::<Vec<_>>()
        })
        .collect();
    let callbacks: Vec<_> = records
        .iter()
        .filter(|record| record["phase"] == "native_callback")
        .collect();
    assert_eq!(
        callbacks.len(),
        4,
        "each resident tool callback must be retained"
    );
    assert!(callbacks
        .iter()
        .all(|record| record["association"]["status"] == "verified"));
    assert!(records.iter().any(|record| record["phase"] == "closed"));
    assert_eq!(service.status()["observations"], json!([]));
    preserved(&fixture);
    service.released(&fixture);
}
