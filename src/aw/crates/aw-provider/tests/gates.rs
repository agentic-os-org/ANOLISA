//! Three-category gate execution contracts and newly admitted Hook envelopes.

use aw_provider::{EventGate, GateKind, MutationSlot, Protocol, Reply, VERSION};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

fn bytes(value: &Value) -> Vec<u8> {
    serde_json::to_vec(value).unwrap()
}

fn envelope(event: Value, allowed_effects: Value) -> Value {
    json!({
        "api_version": VERSION,
        "method": "invoke",
        "request_id": "req-gate-1",
        "operation": "invoke",
        "config_revision": "c".repeat(64),
        "budget_ms": 500,
        "allowed_effects": allowed_effects,
        "config": {},
        "event": event,
    })
}

fn response(digest: &Value, effects: Value) -> Value {
    json!({
        "api_version": VERSION,
        "request_id": "req-gate-1",
        "status": "ok",
        "input_digest": digest,
        "effects": effects,
    })
}

fn session_event(name: &str) -> Value {
    json!({
        "name": name,
        "agent": {"adapter": "qoder", "binding_id": "work", "instance_id": "inst-1"},
        "session_id": "sess-1",
        "native": {"source": "fixture"}
    })
}

fn turn_stop_event() -> Value {
    json!({
        "name": "turn.stop",
        "agent": {"adapter": "pi", "binding_id": "worker", "instance_id": "inst-2"},
        "session_id": "sess-2",
        "turn_id": "turn-7",
        "native": {"reason": "end_turn"}
    })
}

#[test]
fn gate_classification_covers_implemented_hooks_and_matches_config_rules() {
    assert_eq!(EventGate::ALL.len(), 11);
    for (event, kind, has_tool, native_hook, effects, actions) in [
        (
            "session.start",
            GateKind::Lifecycle,
            false,
            false,
            &["observe"][..],
            &["report"][..],
        ),
        (
            "session.end",
            GateKind::Lifecycle,
            false,
            false,
            &["observe"][..],
            &["report"][..],
        ),
        (
            "input.submit",
            GateKind::Decision,
            false,
            false,
            &["observe", "block"][..],
            &["report", "block"][..],
        ),
        (
            "compact.before",
            GateKind::Decision,
            false,
            false,
            &["observe", "block"][..],
            &["report", "block"][..],
        ),
        (
            "compact.after",
            GateKind::Lifecycle,
            false,
            false,
            &["observe"][..],
            &["report"][..],
        ),
        (
            "model.before_request",
            GateKind::Decision,
            false,
            false,
            &["observe", "block"][..],
            &["report", "block"][..],
        ),
        (
            "turn.stop",
            GateKind::Decision,
            false,
            false,
            &["observe", "block"][..],
            &["report", "block"][..],
        ),
        (
            "security.violation",
            GateKind::Decision,
            true,
            false,
            &["observe", "block"][..],
            &["report", "block"][..],
        ),
        (
            "permission.request",
            GateKind::Decision,
            true,
            false,
            &["observe", "block", "ask"][..],
            &["report", "block"][..],
        ),
        (
            "tool.before",
            GateKind::Mutation(MutationSlot::PreToolInput),
            true,
            true,
            &["observe", "block", "ask", "replace_input"][..],
            &["report", "block"][..],
        ),
        (
            "tool.after",
            GateKind::Mutation(MutationSlot::PostToolResult),
            true,
            true,
            &["observe", "replace_result"][..],
            &["report", "withhold_result"][..],
        ),
    ] {
        let gate = EventGate::for_event(event).unwrap();
        assert_eq!(gate.event(), event);
        assert_eq!(gate.kind(), kind);
        assert_eq!(gate.has_tool_payload(), has_tool);
        assert_eq!(gate.allows_native_hook(), native_hook);
        for candidate in ["observe", "block", "replace_input", "replace_result", "ask"] {
            assert_eq!(
                gate.allows_effect(candidate),
                effects.contains(&candidate),
                "{event}/{candidate}"
            );
        }
        for action in ["report", "block", "withhold_result", "unknown"] {
            assert_eq!(
                gate.allows_failure_action(action),
                actions.contains(&action),
                "{event}/{action}"
            );
        }
        assert_eq!(
            gate.allows_extra_failure_action("withhold_result"),
            event == "tool.after"
        );
    }

    for unimplemented in [
        "subagent.start",
        "subagent.stop",
        "runtime.observed",
        "runtime.exited",
        "coverage.changed",
        "unknown.event",
    ] {
        assert!(
            EventGate::for_event(unimplemented).is_none(),
            "{unimplemented}"
        );
    }

    let validator = aw_config::Validator::new().unwrap();
    let base = validator
        .parse(include_bytes!("../../aw-config/examples/aw.minimal.yaml"))
        .unwrap()
        .as_value()
        .clone();
    for gate in EventGate::ALL {
        for effect in ["observe", "block", "replace_input", "replace_result", "ask"] {
            let mut doc = base.clone();
            doc["spec"]["providers"]["p"] = json!({
                "protocol": VERSION,
                "transport": {"type": "stdio", "location": "agent", "argv": ["/absent"]},
                "timeout_ms": 100,
                "max_output_bytes": 1024,
                "config": {}
            });
            doc["spec"]["events"][gate.event()] = json!({
                "enabled": true,
                "steps": [{
                    "id": "step",
                    "provider": "p",
                    "operation": "op",
                    "effects": [effect],
                    "on_error": "report"
                }]
            });
            assert_eq!(
                validator.parse(&bytes(&doc)).is_ok(),
                gate.allows_effect(effect),
                "config parity for {}/{effect}",
                gate.event()
            );
        }
    }
}

#[test]
fn lifecycle_events_enforce_session_identity_and_forbid_control_effects() {
    let protocol = Protocol::new().unwrap();
    for name in ["session.start", "session.end"] {
        let ev = session_event(name);
        protocol.validate_event(&ev).unwrap();
        let req = protocol
            .bind_invocation(envelope(ev.clone(), json!(["observe"])))
            .unwrap();
        let hook = protocol
            .bind_hook_invocation(envelope(ev.clone(), json!(["observe"])))
            .unwrap();
        assert_eq!(
            req.as_value()["input_digest"],
            hook.as_value()["input_digest"]
        );

        for effects in [
            json!([]),
            json!([{"type": "observe"}]),
            json!([{"type": "observe", "reason_code": "session_recorded"}]),
        ] {
            let reply = response(&req.as_value()["input_digest"], effects);
            let Reply::Invocation(outcome) = protocol.check_response(&req, &bytes(&reply)).unwrap()
            else {
                panic!("expected invocation outcome")
            };
            assert!(!outcome.requests_block());
        }

        for disallowed in ["block", "replace_input", "replace_result", "ask"] {
            assert!(
                protocol
                    .bind_invocation(envelope(ev.clone(), json!([disallowed])))
                    .is_err(),
                "{name} request {disallowed}"
            );
            assert!(
                protocol
                    .bind_hook_invocation(envelope(ev.clone(), json!([disallowed])))
                    .is_err(),
                "{name} hook {disallowed}"
            );
        }

        for forged in [
            json!([{"type": "block"}]),
            json!([{"type": "replace_input", "input": {}}]),
            json!([{"type": "replace_result", "text": "forged"}]),
            json!([{"type": "observe", "text": "hidden"}]),
        ] {
            let reply = response(&req.as_value()["input_digest"], forged.clone());
            assert!(
                protocol.check_response(&req, &bytes(&reply)).is_err(),
                "{name} response {forged}"
            );
        }

        for invalid in [
            {
                let mut v = ev.clone();
                v["session_id"] = Value::Null;
                v
            },
            {
                let mut v = ev.clone();
                v["session_id"] = json!("");
                v
            },
            {
                let mut v = ev.clone();
                v["turn_id"] = json!("turn-1");
                v
            },
            {
                let mut v = ev.clone();
                v["input"] = json!({"text": "unexpected"});
                v
            },
            {
                let mut v = ev.clone();
                v["tool"] = json!({
                    "name": "bash", "native_name": "Bash", "call_id": null,
                    "input": {}, "result": null
                });
                v
            },
            {
                let mut v = ev.clone();
                v["unknown"] = json!(true);
                v
            },
        ] {
            assert!(protocol.validate_event(&invalid).is_err(), "{invalid}");
            assert!(protocol
                .bind_invocation(envelope(invalid, json!(["observe"])))
                .is_err());
        }
    }
}

#[test]
fn turn_stop_decision_gate_binds_session_and_turn_and_rejects_mutations() {
    let protocol = Protocol::new().unwrap();
    let ev = turn_stop_event();
    protocol.validate_event(&ev).unwrap();
    let req = protocol
        .bind_invocation(envelope(ev.clone(), json!(["observe", "block"])))
        .unwrap();
    let hook = protocol
        .bind_hook_invocation(envelope(ev.clone(), json!(["observe", "block"])))
        .unwrap();
    assert_eq!(
        req.as_value()["input_digest"],
        hook.as_value()["input_digest"]
    );

    for field in ["session_id", "turn_id"] {
        let mut tampered = req.as_value().clone();
        tampered["event"][field] = json!("other-id");
        assert!(
            protocol.parse_request(&bytes(&tampered)).is_err(),
            "{field}"
        );
    }

    let block_reply = response(
        &req.as_value()["input_digest"],
        json!([{"type": "block", "reason_code": "incomplete_verification", "text": "Run tests before stopping"}]),
    );
    let Reply::Invocation(outcome) = protocol.check_response(&req, &bytes(&block_reply)).unwrap()
    else {
        panic!("expected block outcome")
    };
    assert!(outcome.requests_block());

    let allow_reply = response(&req.as_value()["input_digest"], json!([]));
    let Reply::Invocation(outcome) = protocol.check_response(&req, &bytes(&allow_reply)).unwrap()
    else {
        panic!("expected neutral outcome")
    };
    assert!(!outcome.requests_block());

    for disallowed in ["replace_input", "replace_result", "ask"] {
        assert!(protocol
            .bind_invocation(envelope(ev.clone(), json!([disallowed])))
            .is_err());
    }
    for forged in [
        json!([{"type": "replace_input", "input": {}}]),
        json!([{"type": "replace_result", "text": "forged"}]),
    ] {
        let reply = response(&req.as_value()["input_digest"], forged);
        assert!(protocol.check_response(&req, &bytes(&reply)).is_err());
    }

    for invalid in [
        {
            let mut v = ev.clone();
            v["session_id"] = Value::Null;
            v
        },
        {
            let mut v = ev.clone();
            v.as_object_mut().unwrap().remove("turn_id");
            v
        },
        {
            let mut v = ev.clone();
            v["turn_id"] = json!("");
            v
        },
        {
            let mut v = ev.clone();
            v["input"] = json!({"text": "not-an-input-event"});
            v
        },
        {
            let mut v = ev;
            v["tool"] = json!({
                "name": "bash", "native_name": "Bash", "call_id": null,
                "input": {}, "result": null
            });
            v
        },
    ] {
        assert!(protocol.validate_event(&invalid).is_err(), "{invalid}");
    }
}

#[test]
fn unimplemented_vocabulary_events_remain_describable_but_not_invocable() {
    let protocol = Protocol::new().unwrap();
    let describe = protocol
        .parse_request(&bytes(&json!({
            "api_version": VERSION, "method": "describe", "request_id": "d-1"
        })))
        .unwrap();
    let reply = json!({
        "api_version": VERSION,
        "request_id": "d-1",
        "status": "ok",
        "operations": [{
            "name": "future",
            "events": ["session.start", "turn.stop", "session.end", "runtime.observed"],
            "effects": ["observe", "block"]
        }]
    });
    assert!(matches!(
        protocol.check_response(&describe, &bytes(&reply)),
        Ok(Reply::Description(_))
    ));

    for unimplemented in ["subagent.stop", "runtime.observed"] {
        let ev = json!({
            "name": unimplemented,
            "agent": {"adapter": "qoder", "binding_id": "work", "instance_id": null},
            "session_id": "sess-1",
            "native": {}
        });
        assert!(protocol.validate_event(&ev).is_err(), "{unimplemented}");
        assert!(protocol
            .bind_invocation(envelope(ev, json!(["observe"])))
            .is_err());
    }
}

#[test]
fn model_api_families_are_canonical_on_both_sides_of_the_wire() {
    let protocol = Protocol::new().unwrap();
    let vectors: Vec<Value> =
        serde_json::from_str(include_str!("fixtures/model-compaction.json")).unwrap();
    let mut event = vectors[0].clone();
    for (api, admitted) in [
        ("responses", true),
        ("chat-completions", true),
        ("anthropic-messages", true),
        ("openai-responses", false),
        ("openai-completions", false),
        ("vendor-custom", false),
    ] {
        event["model_request"]["api"] = json!(api);
        assert_eq!(protocol.validate_event(&event).is_ok(), admitted, "{api}");
        let mut wire = envelope(event.clone(), json!(["observe"]));
        assert_eq!(
            protocol.bind_invocation(wire.clone()).is_ok(),
            admitted,
            "{api}"
        );
        let mut canonical = wire.clone();
        canonical["event"]["model_request"]["api"] = json!("responses");
        wire["identity"] =
            protocol.bind_invocation(canonical).unwrap().as_value()["identity"].clone();
        // Supply a matching digest even for aliases to test the Provider's own schema.
        wire["input_digest"] = json!(format!("sha256:{:x}", Sha256::digest(bytes(&wire))));
        assert_eq!(
            protocol.parse_request(&bytes(&wire)).is_ok(),
            admitted,
            "{api}"
        );
    }
}

#[test]
fn only_pre_compaction_accepts_a_bounded_context() {
    let protocol = Protocol::new().unwrap();
    let vectors: Vec<Value> =
        serde_json::from_str(include_str!("fixtures/model-compaction.json")).unwrap();
    let snapshot = json!({"scope":"selected","messages":[{"role":"user","content":"hello"}]});
    for mut event in vectors {
        event["compaction_context"] = snapshot.clone();
        if event["name"] != "compact.before" {
            assert!(protocol.validate_event(&event).is_err());
            continue;
        }
        let wire = protocol
            .bind_invocation(envelope(event.clone(), json!(["observe"])))
            .unwrap();
        protocol.parse_request(&bytes(wire.as_value())).unwrap();
        for invalid in [
            json!({"scope":"partial","messages":[{}]}),
            json!({"scope":"history","messages":[]}),
            json!({"scope":"history","messages":[null]}),
            json!({"scope":"selected","messages":[{}],"path":"/tmp/x"}),
            json!({"scope":"selected","messages":[{"content":"a".repeat(256*1024)}]}),
        ] {
            event["compaction_context"] = invalid;
            assert!(protocol
                .bind_invocation(envelope(event.clone(), json!(["observe"])))
                .is_err());
        }
    }
}

#[test]
fn model_and_compaction_metadata_bind_identity_and_limit_authority() {
    let protocol = Protocol::new().unwrap();
    let vectors: Vec<Value> =
        serde_json::from_str(include_str!("fixtures/model-compaction.json")).unwrap();

    for event in &vectors {
        protocol.validate_event(event).unwrap();
        let permits_block = event["name"] != "compact.after";
        let effects = if permits_block {
            json!(["observe", "block"])
        } else {
            json!(["observe"])
        };
        let request = protocol
            .bind_invocation(envelope(event.clone(), effects))
            .unwrap();
        protocol.parse_request(&bytes(request.as_value())).unwrap();
        let reply = response(
            &request.as_value()["input_digest"],
            json!([{"type":"block"}]),
        );
        assert_eq!(
            protocol.check_response(&request, &bytes(&reply)).is_ok(),
            permits_block
        );

        let mut invalid = event.clone();
        invalid["agent"]["instance_id"] = Value::Null;
        assert!(protocol.validate_event(&invalid).is_err());
        invalid = event.clone();
        invalid["native"]["messages"] = json!(["private history"]);
        assert!(protocol.validate_event(&invalid).is_err());
        let (payload, identity) = if event["name"] == "model.before_request" {
            ("model_request", "request_id")
        } else {
            ("compaction", "id")
        };
        invalid = event.clone();
        invalid[payload].as_object_mut().unwrap().remove(identity);
        assert!(protocol.validate_event(&invalid).is_err());
        invalid = event.clone();
        invalid[payload]["body"] = json!({"private":"request"});
        assert!(protocol.validate_event(&invalid).is_err());

        let mut rebound = request.as_value().clone();
        rebound["event"][payload][identity] = json!("another-operation");
        assert!(protocol.parse_request(&bytes(&rebound)).is_err());
        for name in ["session.start", "turn.stop", "input.submit", "tool.before"] {
            let mut misplaced = event.clone();
            misplaced["name"] = json!(name);
            assert!(protocol.validate_event(&misplaced).is_err());
        }
    }

    let mut retry = vectors[0].clone();
    retry["model_request"]["attempt"] = json!(2);
    let bind = |event: &Value| {
        protocol
            .bind_invocation(envelope(event.clone(), json!(["observe"])))
            .unwrap()
    };
    assert_ne!(
        bind(&retry).as_value()["input_digest"],
        bind(&vectors[0]).as_value()["input_digest"]
    );
    for (field, value) in [
        ("attempt", json!(0)),
        ("api", json!("https://host/")),
        ("body_sha256", json!("short")),
        ("model", json!("")),
    ] {
        let mut invalid = retry.clone();
        invalid["model_request"][field] = value;
        assert!(protocol.validate_event(&invalid).is_err(), "{field}");
    }

    let mut turnless = vectors[0].clone();
    turnless.as_object_mut().unwrap().remove("turn_id");
    let bound = bind(&turnless);
    protocol.parse_request(&bytes(bound.as_value())).unwrap();
    for field in ["session_id", "model_request"] {
        let mut invalid = turnless.clone();
        invalid.as_object_mut().unwrap().remove(field);
        assert!(protocol.validate_event(&invalid).is_err(), "{field}");
    }
    turnless["session_id"] = Value::Null;
    assert!(protocol.validate_event(&turnless).is_err());
    for event in vectors
        .iter()
        .filter(|event| event.get("compaction").is_some())
    {
        let mut during_turn = event.clone();
        during_turn["turn_id"] = json!("turn-1");
        protocol.validate_event(&during_turn).unwrap();
        during_turn["compaction"]["trigger"] = json!("failed");
        assert!(protocol.validate_event(&during_turn).is_err());
    }
}
