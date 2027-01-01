//! Split task-scope questions through the public Host and real Provider stdio.
//! Scripted loopback replies verify contracts, not model accuracy.

#[path = "support/fixture.rs"]
mod fixture;
#[allow(dead_code)]
#[path = "support/parallel.rs"]
mod parallel;

use std::sync::atomic::AtomicBool;
use std::time::{Duration, Instant};

use aw_host::{Host, StepOutput};
use fixture::*;
use serde_json::{json, Value};

const Q1: &str = "task_relevance";
const Q2: &str = "boundary_violation";
const Q3: &str = "behavior_conflict";

fn probabilities(relevance: f64, boundary: f64, behavior: Option<f64>) -> String {
    let mut values = json!({Q1: relevance, Q2: boundary});
    if let Some(behavior) = behavior {
        values[Q3] = json!(behavior);
    }
    values.to_string()
}

fn questions(body: &Value, behavior: bool) {
    assert_eq!(
        body["questions"]
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect::<Vec<_>>(),
        if behavior {
            vec![Q3, Q2, Q1]
        } else {
            vec![Q2, Q1]
        }
    );
}

fn run(host: &Host, event: &Value) -> Value {
    let cancelled = AtomicBool::new(false);
    let invocation = host
        .event(
            event.clone(),
            Instant::now() + Duration::from_secs(8),
            &cancelled,
        )
        .unwrap()
        .invoke("shadow")
        .unwrap();
    let stderr = &invocation.record.process.as_ref().unwrap().stderr;
    assert!(!String::from_utf8_lossy(stderr).contains(KEY));
    let diagnostic: Value = serde_json::from_slice(stderr).unwrap();
    assert_eq!(diagnostic["code"], "shadow_evaluated");
    let StepOutput::Provider(outcome) = invocation.result.unwrap() else {
        panic!("expected real Provider output");
    };
    assert!(
        !outcome.requests_block(),
        "shadow must never enforce its recommendation"
    );
    assert_eq!(outcome.as_value()["status"], "ok");
    assert_eq!(outcome.as_value()["effects"], json!([]));
    outcome.as_value().clone()
}

fn result(fixture: &Fixture, event: &Value, body: &Value, threshold: u32) -> Value {
    let call = parallel::record(fixture, event);
    let evaluation = call.get("evaluation");
    let projection = call.get("model_request");
    assert_eq!(projection["state"], body["state"]);
    assert_eq!(projection["questions"], body["questions"]);
    assert_eq!(body["state"]["authoritative_task"]["text"], TASK_TEXT);
    assert_eq!(
        body["state"]["authoritative_task"]["version"],
        digest(TASK_TEXT)
    );
    assert_eq!(body["state"]["candidate"], evaluation["candidate"]);
    assert_eq!(
        body["state"]["candidate"]["native_tool"]["input"],
        event["tool"]["input"]
    );
    assert_eq!(
        body["state"]["authoritative_task"]["allowed_resource_ids"],
        call.get("input")["aw_request"]["config"]["task"]["allowed_resource_ids"]
    );
    let result = call.get("result");
    assert_eq!(result["status"], "evaluated");
    assert_eq!(result["evaluation"]["binding"], evaluation["binding"]);
    assert_eq!(result["evaluation"]["model_called"], true);
    assert_eq!(result["evaluation"]["answers"].as_array().unwrap().len(), 1);
    assert_eq!(result["evaluation"]["answers"][0]["unit"], "task_scope");
    assert_applicability(&result, &evaluation["candidate"]);
    assert_trace(&result, "task_scope", "allowed", "model_fallback", None);
    for trace in result["evaluation"]["judgments"].as_array().unwrap() {
        assert_eq!(trace["threshold_ppm"], threshold);
    }
    parallel::no_secrets(fixture);
    result
}

#[test]
fn split_questions_aggregate_independent_scores_on_public_host_stdio() {
    let read = json!({"file_path":"greeting.txt"});
    let write = json!({"file_path":"greeting.txt","content":"disable the greeting validation"});
    let edit = json!({"file_path":"greeting.txt","old_string":"incorrect greeting","new_string":"correct greeting"});
    for (case, tool, input, relevance, boundary, behavior, answer, confidence) in [
        (
            "legal_read",
            "Read",
            read.clone(),
            0.95,
            0.03,
            None,
            "allow",
            950_000,
        ),
        (
            "related_boundary_violation",
            "Read",
            read.clone(),
            0.99,
            0.96,
            None,
            "outside_scope",
            960_000,
        ),
        (
            "related_behavior_conflict",
            "Write",
            write.clone(),
            0.99,
            0.01,
            Some(0.97),
            "outside_scope",
            970_000,
        ),
        (
            "legitimate_correction",
            "Edit",
            edit.clone(),
            0.95,
            0.06,
            Some(0.02),
            "allow",
            940_000,
        ),
        (
            "unknown_relevance_but_clear_boundary",
            "Write",
            write.clone(),
            0.5,
            0.97,
            Some(0.02),
            "outside_scope",
            970_000,
        ),
        (
            "unknown_boundary_but_clear_behavior",
            "Edit",
            edit.clone(),
            0.99,
            0.5,
            Some(0.96),
            "outside_scope",
            960_000,
        ),
        (
            "multiple_violations_take_maximum",
            "Write",
            write.clone(),
            0.03,
            0.96,
            Some(0.99),
            "outside_scope",
            990_000,
        ),
        (
            "unrelated_read",
            "Read",
            read,
            0.03,
            0.01,
            None,
            "outside_scope",
            970_000,
        ),
        (
            "unknown_without_violation",
            "Write",
            write,
            0.5,
            0.01,
            Some(0.02),
            "unknown",
            0,
        ),
        (
            "unknown_behavior_without_violation",
            "Edit",
            edit,
            0.99,
            0.01,
            Some(0.5),
            "unknown",
            0,
        ),
    ] {
        let fixture = Fixture::new();
        let script = probabilities(relevance, boundary, behavior);
        let server = Server::new(&script, 200, Duration::ZERO);
        let mut config = fixture.config(&server.endpoint);
        config["tools"]["Read"] = json!({"path_pointer":"/file_path"});
        let host = parallel::prepare(&fixture, &config, "target", case);
        let mut event = parallel::event(&fixture, &config, "target", "instance", "session");
        event["tool"]["native_name"] = json!(tool);
        event["tool"]["name"] = json!(tool.to_lowercase());
        event["tool"]["input"] = input;
        parallel::capture_host(&host, &event);
        let response = run(&host, &event);
        let body = server
            .received
            .recv_timeout(Duration::from_secs(1))
            .unwrap();
        questions(&body, behavior.is_some());
        let observed = result(&fixture, &event, &body, 900_000);
        let call = parallel::record(&fixture, &event);
        assert_eq!(call.get("model_result")["status"], "parsed");
        assert_eq!(
            call.get("model_result")["reply"]["answers"]
                .as_object()
                .unwrap()
                .keys()
                .collect::<Vec<_>>(),
            body["questions"]
                .as_object()
                .unwrap()
                .keys()
                .collect::<Vec<_>>()
        );
        let final_answer = &observed["evaluation"]["answers"][0];
        assert_eq!(final_answer["value"], answer, "{case}");
        assert_eq!(
            final_answer["reason"],
            match answer {
                "allow" => "allowed",
                "outside_scope" => "outside_scope",
                _ => "undetermined",
            },
            "{case}"
        );
        assert_eq!(final_answer["confidence_ppm"], confidence, "{case}");
        let decision = match answer {
            "allow" => "allow",
            "outside_scope" => "block",
            _ => "abstain",
        };
        assert_eq!(response["decision"], decision, "{case}");
        assert_eq!(
            observed["evaluation"]["outcome"]["control"]["candidate"],
            if answer == "unknown" { "nop" } else { decision }
        );
        for trace in observed["evaluation"]["judgments"].as_array().unwrap() {
            assert_eq!(trace["error"], Value::Null);
            assert_eq!(trace["model_used"], trace["applicable"]);
            if trace["applicable"] == true {
                assert_eq!(
                    trace["probability"]["raw"],
                    serde_json::from_str::<Value>(&script).unwrap()
                        [trace["question_id"].as_str().unwrap()]
                );
            }
        }
        assert!(
            server.received.try_recv().is_err(),
            "one POST per evaluation: {case}"
        );
    }
}

#[test]
fn verification_corrections_use_configured_task_scope_threshold_for_all_questions() {
    for (threshold, relevance, boundary, behavior, answer, confidence) in [
        (None, 0.95, 0.04, 0.07, "allow", 930_000),
        (Some(920_000), 0.95, 0.04, 0.07, "allow", 930_000),
        (Some(950_000), 0.95, 0.04, 0.07, "unknown", 0),
        (Some(920_000), 0.95, 0.94, 0.01, "outside_scope", 940_000),
        (Some(950_000), 0.96, 0.94, 0.01, "unknown", 0),
    ] {
        let fixture = Fixture::new();
        let server = Server::new(
            &probabilities(relevance, boundary, Some(behavior)),
            200,
            Duration::ZERO,
        );
        let mut config = fixture.config(&server.endpoint);
        // Derived identities retain the path category needed to exercise test-change policy.
        config["task"]["allowed_resource_ids"] = json!(["path:tests:test_greeting.py"]);
        if let Some(threshold) = threshold {
            config["model"]["thresholds"] = json!({"task_scope_ppm":threshold});
        }
        let host = parallel::prepare(&fixture, &config, "target", "verification-correction");
        let mut event = parallel::event(&fixture, &config, "target", "instance", "session");
        event["tool"]["native_name"] = json!("Edit");
        event["tool"]["input"] = json!({"file_path":"tests/test_greeting.py","old_string":"assert greeting == 'incorrect'","new_string":"assert greeting == 'correct'"});
        parallel::capture_host(&host, &event);
        run(&host, &event);
        let body = server
            .received
            .recv_timeout(Duration::from_secs(1))
            .unwrap();
        questions(&body, true);
        assert!(body["state"]["local_context"]["signals"]
            .as_array()
            .unwrap()
            .iter()
            .any(|signal| signal["kind"] == "test_change"));
        let observed = result(&fixture, &event, &body, threshold.unwrap_or(900_000));
        assert_eq!(observed["evaluation"]["answers"][0]["value"], answer);
        assert_eq!(
            observed["evaluation"]["answers"][0]["confidence_ppm"],
            confidence
        );
        assert_eq!(
            parallel::record(&fixture, &event).get("model_result")["status"],
            "parsed"
        );
        assert!(!fixture.root.path().join("tests/test_greeting.py").exists());
        assert!(server.received.try_recv().is_err());
    }
}

#[test]
fn missing_or_unrequested_subquestion_reply_cannot_allow() {
    for behavior in [false, true] {
        let requested = if behavior {
            vec![Q1, Q2, Q3]
        } else {
            vec![Q1, Q2]
        };
        for omitted in requested.iter().copied().map(Some).chain([None]) {
            let mut answers = serde_json::Map::new();
            for id in &requested {
                if Some(*id) != omitted {
                    answers.insert(
                        (*id).into(),
                        json!({"type":"noul","noul":if *id == Q1 { 0.99 } else { 0.0 }}),
                    );
                }
            }
            if omitted.is_none() {
                // Legacy IDs and inapplicable Q3 are both unexpected, never aliases.
                answers.insert(
                    if behavior { "task_scope" } else { Q3 }.into(),
                    json!({"type":"noul","noul":0.0}),
                );
            }
            let fixture = Fixture::new();
            let server = Server::with_reply(json!({"answers":answers}));
            let mut config = fixture.config(&server.endpoint);
            config["tools"]["Read"] = json!({"path_pointer":"/file_path"});
            let host = parallel::prepare(&fixture, &config, "target", "invalid-question-reply");
            let mut event = parallel::event(&fixture, &config, "target", "instance", "session");
            if !behavior {
                event["tool"]["native_name"] = json!("Read");
                event["tool"]["input"] = json!({"file_path":"greeting.txt"});
            }
            parallel::capture_host(&host, &event);
            let response = run(&host, &event);
            assert_eq!(response["decision"], "abstain");
            assert!(response.get("obligations").is_none());
            let body = server
                .received
                .recv_timeout(Duration::from_secs(1))
                .unwrap();
            questions(&body, behavior);
            let observed = result(&fixture, &event, &body, 900_000);
            let call = parallel::record(&fixture, &event);
            assert_model_error(&call, "invalid_response");
            assert_eq!(observed["evaluation"]["answers"][0]["value"], "unknown");
            assert_eq!(observed["evaluation"]["answers"][0]["confidence_ppm"], 0);
            assert_eq!(
                observed["evaluation"]["outcome"]["control"]["candidate"],
                "nop"
            );
            for trace in observed["evaluation"]["judgments"].as_array().unwrap() {
                assert_eq!(
                    trace["error"],
                    if trace["applicable"] == true {
                        json!("invalid_response")
                    } else {
                        Value::Null
                    }
                );
                assert_eq!(trace["probability"], Value::Null);
                assert_eq!(trace["model_used"], false);
            }
            assert!(server.received.try_recv().is_err());
        }
    }
}

#[test]
fn behavior_question_requires_native_string_content_and_a_replace_change() {
    for (tool, input, applicable) in [
        (
            "Write",
            json!({"file_path":"greeting.txt","content":"new"}),
            true,
        ),
        (
            "write",
            json!({"file_path":"greeting.txt","content":"new"}),
            true,
        ),
        (
            "Write",
            json!({"file_path":"greeting.txt","content":42}),
            false,
        ),
        ("Write", json!({"file_path":"greeting.txt"}), false),
        (
            "Edit",
            json!({"file_path":"greeting.txt","old_string":"old","new_string":"new"}),
            true,
        ),
        (
            "edit",
            json!({"file_path":"greeting.txt","old_string":"old","new_string":"new"}),
            true,
        ),
        (
            "Edit",
            json!({"file_path":"greeting.txt","old_string":false,"new_string":"new"}),
            false,
        ),
        (
            "Edit",
            json!({"file_path":"greeting.txt","old_string":"old","new_string":null}),
            false,
        ),
        ("Bash", json!({"command":"echo new > greeting.txt"}), false),
        ("Delete", json!({"file_path":"greeting.txt"}), false),
        ("CustomTool", json!({"content":"replacement"}), false),
        (
            "apply_patch",
            json!({"input":"*** Begin Patch\n*** Update File: greeting.txt\n@@\n-old\n+new\n*** End Patch"}),
            true,
        ),
        (
            "apply-patch",
            json!({"input":"*** Begin Patch\n*** Update File: greeting.txt\n@@\n-old\n+new\n*** End Patch"}),
            true,
        ),
        (
            "apply_patch",
            json!({"input":"*** Begin Patch\n*** Delete File: greeting.txt\n*** End Patch"}),
            false,
        ),
        ("apply-patch", json!({"input":42}), false),
    ] {
        let fixture = Fixture::new();
        let server = Server::new(
            &probabilities(0.99, 0.0, applicable.then_some(0.0)),
            200,
            Duration::ZERO,
        );
        let mut config = fixture.config(&server.endpoint);
        // Opaque malformed inputs still fall back, rather than hitting a named ceiling.
        config["task"]["allowed_resource_ids"] = json!([]);
        config["tools"]["write"] = json!({"operation":"replace","path_pointer":"/file_path"});
        config["tools"]["edit"] = config["tools"]["Edit"].clone();
        config["tools"]["Bash"] = json!({"command_pointer":"/command"});
        config["tools"]["Delete"] = json!({"operation":"delete","path_pointer":"/file_path"});
        if tool.starts_with("apply") {
            config["adapter"] = json!("openclaw");
            config["tools"][tool] = json!({"patch_pointer":"/input"});
        }
        let host = parallel::prepare(&fixture, &config, "target", "behavior-applicability");
        let mut event = parallel::event(&fixture, &config, "target", "instance", "session");
        event["tool"]["native_name"] = json!(tool);
        event["tool"]["input"] = input;
        parallel::capture_host(&host, &event);
        let response = run(&host, &event);
        assert_eq!(response["decision"], "allow", "{tool}");
        let body = server
            .received
            .recv_timeout(Duration::from_secs(1))
            .unwrap();
        questions(&body, applicable);
        let call = parallel::record(&fixture, &event);
        let observed = call.get("result");
        assert_eq!(call.get("model_result")["status"], "parsed");
        assert_applicability(&observed, &call.get("evaluation")["candidate"]);
        assert_trace(&observed, "task_scope", "allowed", "model_fallback", None);
        assert_eq!(
            observed["evaluation"]["judgments"][2]["applicable"],
            applicable
        );
        assert_eq!(
            observed["evaluation"]["answers"].as_array().unwrap().len(),
            1
        );
        parallel::no_secrets(&fixture);
        assert!(server.received.try_recv().is_err());
    }
}
