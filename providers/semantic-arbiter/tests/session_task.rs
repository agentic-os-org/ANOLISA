//! Per-session prompt capture from `input.submit` and its use by `tool.before`.

#[path = "support/fixture.rs"]
mod fixture;

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::time::Duration;

use fixture::*;
use serde_json::{json, Value};

#[test]
fn tool_results_are_retained_without_prompt_model_or_candidate_size_limit() {
    let fixture = Fixture::new();
    let server = Server::new("0.99", 200, Duration::ZERO);
    let before = fixture.request(fixture.config(&server.endpoint));
    for (index, result) in [
        json!("synthetic file contents"),
        json!({"is_error":true,"error":"synthetic failure","is_interrupt":false}),
        Value::Null,
        json!({"stdout":"x".repeat(400_000),"exitCode":1}),
    ]
    .into_iter()
    .enumerate()
    {
        let mut request = fixture.completion(&before, result.clone());
        request["event"]["tool"]["call_id"] = json!(format!("call/{index}"));
        let (response, diagnostic) = invoke(&fixture, request.clone(), false);
        assert_eq!(diagnostic["code"], "tool_result_captured");
        assert!(response.get("decision").is_none());
        assert!(response.get("obligations").is_none());
        let call = fixture.records().pop().unwrap();
        assert_eq!(call.names(), ["input", "tool_result", "result"]);
        let captured = call.get("tool_result");
        assert_eq!(captured["call_id"], request["event"]["tool"]["call_id"]);
        assert_eq!(
            captured["native_tool"],
            json!({
                "name":before["event"]["tool"]["native_name"],
                "input":before["event"]["tool"]["input"]
            })
        );
        assert_eq!(captured["result"], result);
        assert_eq!(
            captured["input_digest"],
            call.get("input")["aw_request"]["input_digest"]
        );
        assert!(captured["received_at_ms"].as_u64().unwrap() > 0);
        assert_eq!(
            call.get("result"),
            json!({
                "status":"captured","code":"tool_result_captured","evaluation":null
            })
        );
        assert!(!call.log.parent().unwrap().join("task.json").exists());
        assert_eq!(
            fs::metadata(&call.log).unwrap().permissions().mode() & 0o7777,
            0o600
        );
    }
    assert_eq!(fixture.records().len(), 4);
    assert!(server.received.try_recv().is_err());
    assert!(!fixture.root.path().join("greeting.txt").exists());
}

#[test]
fn tool_result_context_is_checked_before_capture() {
    for (pointer, value, code) in [
        ("/event/native/cwd", json!("/other"), "context_mismatch"),
        ("/event/agent/adapter", json!("pi"), "context_mismatch"),
        ("/event/session_id", json!(" "), "missing_identity"),
        ("/event/tool/call_id", json!(" "), "missing_identity"),
        (
            "/operation",
            json!("evaluate_task_scope"),
            "unsupported_operation",
        ),
    ] {
        let fixture = Fixture::new();
        let before = fixture.request(fixture.config("http://127.0.0.1:1"));
        let mut request = fixture.completion(&before, json!("synthetic result"));
        *request.pointer_mut(pointer).unwrap() = value;
        let (_, diagnostic) = invoke(&fixture, request, false);
        assert_eq!(diagnostic["code"], code, "{pointer}");
        let call = fixture.records().pop().unwrap();
        assert_eq!(call.names(), ["input", "result"]);
        assert_eq!(call.get("result")["status"], "uncovered");
    }
}

#[test]
fn tool_result_field_is_required_by_the_aw_protocol() {
    let fixture = Fixture::new();
    let before = fixture.request(fixture.config("http://127.0.0.1:1"));
    let mut request = bind(fixture.completion(&before, json!("synthetic result")));
    request["event"]["tool"]
        .as_object_mut()
        .unwrap()
        .remove("result");
    let output = finish(
        spawn(fixture.root.path(), false),
        &serde_json::to_vec(&request).unwrap(),
    );
    let response: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["status"], "error");
    assert_eq!(response["error_code"], "invalid_request");
    assert!(fixture.records().is_empty());
}

#[test]
fn tool_results_join_native_calls_without_refreshing_or_crossing_sessions() {
    let fixture = Fixture::new();
    let mut config = fixture.config("http://127.0.0.1:1");
    config["task"]["preserve_resource_ids"] = json!(["greeting"]);
    let before = fixture.request(config);
    fixture.capture(&before);
    let (_, diagnostic) = invoke(&fixture, before.clone(), false);
    assert_eq!(diagnostic["code"], "shadow_evaluated");
    let original = fixture.records().pop().unwrap();
    let task = original.log.parent().unwrap().join("task.json");
    let task_bytes = fs::read(&task).unwrap();
    for index in 0..4 {
        let mut request = fixture.completion(&before, json!(format!("result/{index}")));
        match index {
            1 => request["event"]["session_id"] = json!("other-session"),
            2 => request["event"]["agent"]["instance_id"] = json!("other-instance"),
            3 => request["event"]["agent"]["binding_id"] = json!("other-binding"),
            _ => {}
        }
        let (_, diagnostic) = invoke(&fixture, request, false);
        assert_eq!(diagnostic["code"], "tool_result_captured");
    }
    assert_eq!(fs::read(&task).unwrap(), task_bytes);
    let calls = fixture.records();
    let results: Vec<_> = calls
        .iter()
        .filter(|call| call.has("tool_result"))
        .collect();
    assert_eq!(results.len(), 4);
    assert_eq!(
        results
            .iter()
            .map(|call| call.session())
            .collect::<std::collections::BTreeSet<_>>()
            .len(),
        4
    );
    let matching = results
        .iter()
        .find(|call| call.log == original.log)
        .unwrap();
    assert_eq!(
        matching.get("tool_result")["call_id"],
        original.get("input")["aw_request"]["event"]["tool"]["call_id"]
    );
    assert_eq!(
        matching.get("tool_result")["native_tool"]["input"],
        original.get("input")["aw_request"]["event"]["tool"]["input"]
    );
    assert!(!matching.has("model_request"));
}

#[test]
fn tool_result_capture_obeys_storage_quota() {
    let fixture = Fixture::new();
    let mut config = fixture.config("http://127.0.0.1:1");
    config["max_session_bytes"] = json!(4 * 1024 * 1024 + 128 * 1024);
    let before = fixture.request(config);
    let request = fixture.completion(&before, json!("x".repeat(100_000)));
    let (_, first) = invoke(&fixture, request.clone(), false);
    assert_eq!(first["code"], "tool_result_captured");
    let (_, next) = invoke(&fixture, request, false);
    assert_eq!(next["code"], "record_unavailable");
    assert_eq!(fixture.records().len(), 1);
}

#[test]
fn public_host_admits_tool_result_capture_without_decision_or_prompt() {
    use aw_host::{AdapterCapabilities, Host, ProcessContext, StepOutput};
    use std::collections::BTreeMap;
    use std::sync::atomic::AtomicBool;
    use std::time::Instant;

    let fixture = Fixture::new();
    let config = fixture.config("http://127.0.0.1:1");
    let document = json!({
        "apiVersion":"aw/v1alpha1","kind":"AWConfiguration","metadata":{"name":"result-fixture"},
        "spec":{
            "daemon":{"startup":"on_demand","endpoint":"auto","state_dir":"auto"},
            "execution":{"guarantee":"native_hook","default_event_budget_ms":3000},
            "audit":{"enabled":true,"payload":"metadata_only"},
            "agents":{"target":{"adapter":"qoder","argv":["/no-agent-is-started"]}},
            "providers":{"semantic":{"protocol":"aw-provider/v1alpha2",
                "transport":{"type":"stdio","location":"agent","argv":[BINARY]},
                "timeout_ms":3000,"max_output_bytes":65536,"config":config}},
            "events":{"tool.after":{"enabled":true,"steps":[{"id":"capture","provider":"semantic",
                "operation":"capture_tool_result","effects":["observe"],"on_error":"report",
                "optional_tool_input":true}]}}
        }
    });
    let bytes = serde_json::to_vec(&document).unwrap();
    aw_config::Validator::new().unwrap().parse(&bytes).unwrap();
    let cancelled = AtomicBool::new(false);
    let host = Host::prepare(
        &bytes,
        "target",
        AdapterCapabilities {
            post_permission: false,
            adapter: "qoder".into(),
            version: "fixture".into(),
            entrypoint: "fixture".into(),
            failure_actions: Default::default(),
            events: BTreeMap::from([("tool.after".into(), vec!["observe".into()])]),
        },
        ProcessContext {
            cwd: fixture.root.path().to_path_buf(),
            environment: BTreeMap::new(),
            stderr_bytes: 4096,
        },
        Instant::now() + Duration::from_secs(5),
        &cancelled,
    )
    .unwrap();
    let before = fixture.request(config);
    let mut request = fixture.completion(
        &before,
        json!({"is_error":true,"error":"synthetic failure"}),
    );
    request["event"]["agent"]["binding_id"] = json!("target");
    for (input, expected) in [
        (
            request["event"]["tool"]["input"].clone(),
            request["event"]["tool"]["input"].clone(),
        ),
        (
            json!({"content":"x".repeat(300_000)}),
            json!({"aw_input_omitted":true}),
        ),
    ] {
        request["event"]["tool"]["input"] = input;
        let invocation = host
            .event(
                request["event"].clone(),
                Instant::now() + Duration::from_secs(3),
                &cancelled,
            )
            .unwrap()
            .invoke("capture")
            .unwrap();
        let StepOutput::Provider(outcome) = invocation.result.unwrap() else {
            panic!("expected Provider output")
        };
        assert_eq!(outcome.as_value()["effects"], json!([]));
        assert!(outcome.as_value().get("decision").is_none());
        let captured = fixture.records().pop().unwrap();
        assert_eq!(
            captured.get("tool_result")["result"],
            request["event"]["tool"]["result"]
        );
        assert_eq!(
            captured.get("tool_result")["native_tool"]["input"],
            expected
        );
    }
}

#[test]
fn runtime_identity_joins_child_tasks_and_isolates_root_generations() {
    use aw_provider::{IdentityContext, Protocol, Provenance};

    let fixture = Fixture::new();
    fs::write(fixture.root.path().join("greeting.txt"), "original").unwrap();
    let mut config = fixture.config("http://127.0.0.1:1");
    config["scenarios"] = json!(["snapshot"]);
    config["task"]["allowed_resource_ids"] = json!([]);
    let before = fixture.request(config);
    let protocol = Protocol::new().unwrap();
    let run = |mut request: Value, root: &str, generation: &str, task: &str| {
        request["event"]["agent"]["instance_id"] = json!(task);
        let bound = protocol
            .bind_runtime_invocation(
                request,
                &IdentityContext {
                    instance_id: root.into(),
                    startup_generation: Some(generation.into()),
                    provenance: Provenance::PlatformConfirmed,
                    task_id: Some(task.into()),
                },
            )
            .unwrap();
        let output = finish(
            spawn(fixture.root.path(), false),
            &serde_json::to_vec(bound.as_value()).unwrap(),
        );
        protocol.check_response(&bound, &output.stdout).unwrap();
        serde_json::from_slice::<Value>(&output.stderr).unwrap()
    };
    assert_eq!(
        run(
            fixture.submit(&before, "turn/root", TASK_TEXT),
            "root-one",
            "startup-one",
            "submit-task"
        )["code"],
        "task_captured"
    );
    assert_eq!(
        run(before.clone(), "root-one", "startup-one", "before-task")["code"],
        "shadow_evaluated"
    );
    let evaluation = fixture.records().pop().unwrap();
    let result = evaluation.get("result");
    assert_eq!(
        result["evaluation"]["answers"][0]["value"],
        "needs_snapshot"
    );
    assert_eq!(result["evaluation"]["model_called"], false);
    for (root, generation, task) in [
        ("root-one", "startup-one", "after-task"),
        ("root-two", "startup-one", "after-task"),
        ("root-one", "startup-two", "after-task"),
    ] {
        assert_eq!(
            run(
                fixture.completion(&before, json!({"exitCode": 0})),
                root,
                generation,
                task
            )["code"],
            "tool_result_captured"
        );
    }
    let calls = fixture.records();
    let captures: Vec<_> = calls
        .iter()
        .filter(|call| call.has("tool_result"))
        .collect();
    assert_eq!(captures.len(), 3);
    assert_eq!(
        captures
            .iter()
            .filter(|call| call.log == evaluation.log)
            .count(),
        1
    );
    assert_eq!(
        captures
            .iter()
            .map(|call| call.session())
            .collect::<std::collections::BTreeSet<_>>()
            .len(),
        3
    );
    for (root, generation) in [("root-two", "startup-one"), ("root-one", "startup-two")] {
        assert_eq!(
            run(before.clone(), root, generation, "next-task")["code"],
            "task_unavailable"
        );
    }
    let mut stale = bind(before);
    stale["identity"]["instance"]["instance_id"] = json!("unbound-root");
    let output = finish(
        spawn(fixture.root.path(), false),
        &serde_json::to_vec(&stale).unwrap(),
    );
    let response: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(response["status"], "error");
    assert_eq!(response["error_code"], "invalid_request");
}

#[test]
fn session_turns_join_in_order_and_redelivery_is_ignored() {
    let fixture = Fixture::new();
    let server = Server::new("0.99", 200, Duration::ZERO);
    let request = fixture.request(fixture.config(&server.endpoint));
    for (turn, text, code) in [
        ("turn/+1", "Update the synthetic greeting.", "task_captured"),
        ("turn/+1", "Redelivered first turn.", "turn_duplicate"),
        ("turn/+2", "Keep it short.", "task_captured"),
        ("turn/+3", "   ", "empty_input"),
    ] {
        let (_, diagnostic) = invoke(&fixture, fixture.submit(&request, turn, text), false);
        assert_eq!(diagnostic["code"], code, "{turn}");
    }
    assert!(fixture.records().is_empty());
    let (_, diagnostic) = invoke(&fixture, request, true);
    assert_eq!(diagnostic["code"], "shadow_evaluated");
    let text = "Update the synthetic greeting.\n\nKeep it short.";
    let body = server
        .received
        .recv_timeout(Duration::from_secs(1))
        .unwrap();
    assert_eq!(body["state"]["authoritative_task"]["text"], text);
    assert_eq!(body["state"]["authoritative_task"]["version"], digest(text));
    let call = fixture.records().pop().unwrap();
    let task = call.get("task");
    assert_eq!(task["origin"], "native_user");
    assert_eq!(task["task_version"], digest(text));
    assert_eq!(task["turns"], 2);
    assert_eq!(task["text_bytes"], text.len());
    assert!(task.get("text").is_none());
    let evaluation = call.get("evaluation");
    assert_eq!(evaluation["task"]["text"], text);
    assert_eq!(evaluation["binding"]["task_version"], digest(text));
    let entries: Vec<_> = fs::read_dir(&fixture.records).unwrap().collect();
    assert_eq!(entries.len(), 1);
    let session = entries.into_iter().next().unwrap().unwrap();
    assert_eq!(
        session.metadata().unwrap().permissions().mode() & 0o7777,
        0o700
    );
    assert_eq!(
        format!(
            "sha256:{}",
            session
                .file_name()
                .to_str()
                .unwrap()
                .strip_prefix("session-")
                .unwrap()
        ),
        evaluation["binding"]["session_id"]
    );
    assert_eq!(call.log, session.path().join("calls.jsonl"));
    let mut files: Vec<_> = fs::read_dir(session.path())
        .unwrap()
        .map(|entry| entry.unwrap())
        .collect();
    files.sort_by_key(|entry| entry.file_name());
    assert_eq!(
        files
            .iter()
            .map(|entry| entry.file_name())
            .collect::<Vec<_>>(),
        ["calls.jsonl", "task.json"]
    );
    for file in files {
        assert_eq!(
            file.metadata().unwrap().permissions().mode() & 0o7777,
            0o600
        );
        assert!(!fs::read_to_string(file.path()).unwrap().contains(KEY));
    }
}

#[test]
fn missing_or_oversized_session_task_is_uncovered_without_model() {
    let fixture = Fixture::new();
    let server = Server::new("0.99", 200, Duration::ZERO);
    let request = fixture.request(fixture.config(&server.endpoint));
    let mut other = request.clone();
    other["event"]["session_id"] = json!("other-native-session");
    fixture.capture(&other);
    let (_, diagnostic) = invoke(&fixture, request.clone(), true);
    assert_eq!(diagnostic["code"], "task_unavailable");
    let (_, diagnostic) = invoke(
        &fixture,
        fixture.submit(&request, "turn/+1", &"x".repeat(16_000)),
        false,
    );
    assert_eq!(diagnostic["code"], "task_captured");
    let (_, diagnostic) = invoke(
        &fixture,
        fixture.submit(&request, "turn/+2", &"y".repeat(1_000)),
        false,
    );
    assert_eq!(diagnostic["code"], "task_too_large");
    let (_, diagnostic) = invoke(&fixture, request, true);
    assert_eq!(diagnostic["code"], "task_too_large");
    for call in fixture.records() {
        let result = call.get("result");
        assert_eq!(result["status"], "uncovered");
        assert!(!call.has("task"));
    }
    assert_eq!(fixture.records().len(), 2);
    assert!(server.received.try_recv().is_err());
}

#[test]
fn submission_context_is_checked_before_capture() {
    for (pointer, value, expected) in [
        ("/event/native/cwd", json!("/other"), "context_mismatch"),
        ("/event/agent/adapter", json!("pi"), "context_mismatch"),
        ("/event/turn_id", json!(" "), "missing_identity"),
        ("/event/session_id", json!("session\n"), "missing_identity"),
        (
            "/operation",
            json!("other_operation"),
            "unsupported_operation",
        ),
    ] {
        let fixture = Fixture::new();
        let request = fixture.request(fixture.config("http://127.0.0.1:1"));
        let mut submit = fixture.submit(&request, "turn/+1", TASK_TEXT);
        *submit.pointer_mut(pointer).unwrap() = value;
        let (_, diagnostic) = invoke(&fixture, submit, false);
        assert_eq!(diagnostic["code"], expected, "{pointer}");
        assert_eq!(fs::read_dir(&fixture.records).unwrap().count(), 0);
    }
}
