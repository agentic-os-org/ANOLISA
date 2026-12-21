//! Offline AW approval and ACP v1 conformance.

mod common;

use aw_contracts::{
    approval::{acp, ApprovalDecision, ApprovalRequest, ApprovalResponse},
    canonical::MAX_DOCUMENT_BYTES,
    source::{event_supports_effect, HookEffect, HOOK_EVENTS},
};
use common::{fixtures, REGISTRY};
use serde_json::{json, Value};

fn request() -> Value {
    fixtures()["approval-request-v1alpha1"].take()
}

fn response() -> Value {
    fixtures()["approval-response-v1alpha1"].take()
}

#[test]
fn decisions_bind_the_pending_id_and_exclusive_deadline() {
    let request = request();
    let mut reply = response();
    for (decision, expected) in [
        ("allow_once", ApprovalDecision::AllowOnce),
        ("reject_once", ApprovalDecision::RejectOnce),
        ("cancelled", ApprovalDecision::Cancelled),
    ] {
        reply["decision"] = json!(decision);
        assert_eq!(
            REGISTRY.approval_outcome(&request, &reply, 1999).unwrap(),
            expected
        );
        assert!(REGISTRY.approval_outcome(&request, &reply, 2000).is_err());
        let typed: ApprovalResponse = serde_json::from_value(reply.clone()).unwrap();
        assert_eq!(serde_json::to_value(typed).unwrap(), reply);
    }
    for (field, value) in [
        ("decision", json!("allow_always")),
        ("decision", json!("reject_always")),
        ("requestId", json!("request-2")),
        ("version", json!("future")),
        ("requestDigest", json!("f".repeat(64))),
        ("outcome", json!({"outcome":"cancelled"})),
    ] {
        let mut bad = reply.clone();
        bad[field] = value;
        assert!(
            REGISTRY.approval_outcome(&request, &bad, 1000).is_err(),
            "{field}"
        );
    }
}

#[test]
fn minimal_request_and_provider_fields_follow_the_wire_contract() {
    let mut req = request();
    for event in HOOK_EVENTS {
        req["event"] = json!(event);
        assert_eq!(
            REGISTRY.approval_request_digest(&req).is_ok(),
            event_supports_effect(event, HookEffect::Ask)
        );
    }
    req["event"] = json!("permission.request");
    req["toolCall"]["name"] = json!("x".repeat(1024));
    req["toolCall"]["cwd"] = Value::Null;
    for key in ["reasonCode", "reason"] {
        req.as_object_mut().unwrap().remove(key);
    }
    for key in ["nativeName", "requestedPermissions"] {
        req["toolCall"].as_object_mut().unwrap().remove(key);
    }
    assert!(REGISTRY.approval_request_digest(&req).is_ok());
    let typed = REGISTRY.validate_approval_request(&req).unwrap();
    assert_eq!(serde_json::to_value(typed).unwrap(), req);
    let mut missing = req.clone();
    missing["toolCall"].as_object_mut().unwrap().remove("cwd");
    assert!(serde_json::from_value::<ApprovalRequest>(missing.clone()).is_err());
    assert!(REGISTRY.approval_request_digest(&missing).is_err());

    let complete = request();
    for (pointer, value) in [
        ("/toolCall/name", json!("")),
        ("/toolCall/name", json!("x".repeat(1025))),
        ("/toolCall/nativeName", json!("Bash\u{7f}")),
        ("/toolCall/nativeName", json!("x".repeat(1025))),
        ("/toolCall/cwd", json!("relative")),
        ("/toolCall/cwd", json!("/tmp\0")),
        ("/toolCall/cwd", json!("/tmp\n")),
        ("/toolCall/cwd", json!("/tmp\u{85}")),
        ("/reasonCode", json!("risk code")),
        ("/reasonCode", json!("x".repeat(129))),
        ("/reason", json!(" \t\n")),
        ("/reason", json!("bad\u{9f}")),
        ("/configRevision", json!("1234")),
    ] {
        let mut bad = complete.clone();
        *bad.pointer_mut(pointer).unwrap() = value;
        assert!(REGISTRY.approval_request_digest(&bad).is_err(), "{pointer}");
    }
    for field in ["options", "policyRevision"] {
        let mut bad = complete.clone();
        bad[field] = json!([]);
        assert!(REGISTRY.approval_request_digest(&bad).is_err());
    }
}

#[test]
fn permissions_are_a_bounded_map_of_distinct_string_values() {
    let mut req = request();
    let too_many: serde_json::Map<_, _> =
        (0..17).map(|n| (n.to_string(), json!(["read"]))).collect();
    for bad in [
        json!({}),
        Value::Object(too_many),
        json!({"中文":["read"]}),
        json!({"bad key":["read"]}),
        json!({"a".repeat(65):["read"]}),
        json!({"dir":[]}),
        json!({"dir":[1.5]}),
        json!({"dir":["a","a"]}),
        json!({"dir":[""]}),
        json!({"dir":["/bad\u{85}"]}),
        json!({"dir":["a".repeat(513)]}),
        json!({"dir":(0..33).map(|n| n.to_string()).collect::<Vec<_>>() }),
    ] {
        req["toolCall"]["requestedPermissions"] = bad;
        assert!(REGISTRY.approval_request_digest(&req).is_err());
    }
    // Fill every permission slot with 512 four-byte Unicode scalars.
    let values: Vec<_> = (0..32)
        .map(|i| {
            format!(
                "{}{}",
                char::from_u32(0x1f600 + i).unwrap(),
                "📂".repeat(511)
            )
        })
        .collect();
    let full: serde_json::Map<_, _> = (0..16)
        .map(|i| (format!("{i:064}"), json!(values)))
        .collect();
    req["toolCall"]["requestedPermissions"] = Value::Object(full);
    assert!(serde_json::to_vec(&req).unwrap().len() < MAX_DOCUMENT_BYTES / 3);
    assert!(REGISTRY.approval_request_digest(&req).is_ok());
}

#[test]
fn approval_identifiers_reject_trailing_lf_in_rust_and_python_schemas() {
    let mut req = request();
    for (pointer, invalid) in [
        ("/reasonCode", json!("ok\n")),
        ("/toolCall/requestedPermissions", json!({"ok\n":["read"]})),
    ] {
        let mut bad = req.clone();
        *bad.pointer_mut(pointer).unwrap() = invalid;
        assert!(REGISTRY
            .validate("approval-request-v1alpha1", &bad)
            .is_err());
    }
    req["reasonCode"] = json!("ok");
    req["toolCall"]["requestedPermissions"] = json!({"ok":["read"]});
    REGISTRY
        .validate("approval-request-v1alpha1", &req)
        .unwrap();

    // Python's regex engine also matches $ before a final newline.
    let status = std::process::Command::new("python3")
        .args([
            "-c",
            r#"
import json, sys
from pathlib import Path
from jsonschema import Draft202012Validator
props = json.loads(Path(sys.argv[1]).read_text())["properties"]
permissions = props["toolCall"]["properties"]["requestedPermissions"]
for schema, good, bad in [(props["reasonCode"], "ok", "ok\n"),
                          (permissions, {"ok":["read"]}, {"ok\n":["read"]})]:
    validator = Draft202012Validator(schema)
    if not validator.is_valid(good) or validator.is_valid(bad):
        raise ValueError("unexpected approval identifier validation")
"#,
            concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/schemas/approval-request-v1alpha1.schema.json"
            ),
        ])
        .status()
        .unwrap();
    assert!(status.success());
}

#[test]
fn native_snapshot_preserves_json_types_and_integer_precision() {
    let mut req = request();
    let nested = format!("{}0{}", "[".repeat(32), "]".repeat(32));
    for input in [
        "null",
        "false",
        "-9223372036854775808",
        "18446744073709551615",
        "1e20",
        r#""quoted \"99999999999999999999999\"" "#,
        r#"{"团队":1.5}"#,
        &nested,
    ] {
        req["toolCall"]["rawInputJson"] = json!(input);
        assert_eq!(
            REGISTRY.acp_permission_request(&req).unwrap()["toolCall"]["rawInput"],
            serde_json::from_str::<Value>(input).unwrap()
        );
    }
    let digest = REGISTRY.approval_request_digest(&req).unwrap();
    req["toolCall"]["rawInputJson"] = json!(json!(nested).to_string());
    assert_ne!(REGISTRY.approval_request_digest(&req).unwrap(), digest);
    for input in [
        "",
        "null true",
        "[1,]",
        r#"{"x":{"k":1,"\u006b":2}}"#,
        "1e400",
        "99999999999999999999999",
        "-9223372036854775809",
        "18446744073709551616",
        &format!("[{nested}]"),
        &format!("{}{}", "[".repeat(33), "]".repeat(33)),
        &" ".repeat(MAX_DOCUMENT_BYTES + 1),
    ] {
        req["toolCall"]["rawInputJson"] = json!(input);
        assert!(REGISTRY.acp_permission_request(&req).is_err());
        assert!(REGISTRY.approval_outcome(&req, &response(), 0).is_err());
    }
}

#[test]
fn audit_vector_binds_snapshot_and_admission_identity() {
    let req = request();
    let digest = include_str!("fixtures/approval-request.sha256").trim();
    assert_eq!(REGISTRY.approval_request_digest(&req).unwrap(), digest);
    for (pointer, value) in [
        ("/event", json!("permission.request")),
        ("/instanceId", json!("instance-2")),
        ("/sessionId", json!("session-2")),
        ("/configRevision", json!("c".repeat(64))),
        ("/toolCall/toolCallId", json!("call-2")),
        ("/toolCall/rawInputJson", json!(" { } ")),
        ("/toolCall/cwd", Value::Null),
        ("/toolCall/requestedPermissions", json!({"fs":["write"]})),
        ("/reasonCode", json!("sandbox.write")),
        ("/expiresAtMs", json!(3000)),
    ] {
        let mut changed = req.clone();
        *changed.pointer_mut(pointer).unwrap() = value;
        assert_ne!(
            REGISTRY.approval_request_digest(&changed).unwrap(),
            digest,
            "{pointer}"
        );
    }
}

fn approval_text(params: &Value) -> &str {
    let block = &params["toolCall"]["content"][0];
    assert_eq!(block["type"], "content");
    assert_eq!(block["content"]["type"], "text");
    block["content"]["text"].as_str().unwrap()
}

#[test]
fn acp_client_sees_the_scope_and_exact_input_from_the_presentation_vector() {
    let vector: Value =
        serde_json::from_str(include_str!("fixtures/approval-presentation.json")).unwrap();
    let mut req = request();
    req["toolCall"]["rawInputJson"] = vector["rawInputJson"].clone();
    req["reason"] = json!("Review the following scope.\n\nTool input (JSON)\nsee arguments.");
    let params = REGISTRY.acp_permission_request(&req).unwrap();
    assert_eq!(params["toolCall"]["locations"], json!([{"path":"/work"}]));
    let (scope, input) = approval_text(&params)
        .strip_prefix("Approval scope\n")
        .unwrap()
        .split_once("\n\nTool input (JSON)\n")
        .unwrap();
    assert_eq!(
        serde_json::from_str::<Value>(scope).unwrap(),
        json!({
            "cwd":"/work", "nativeName":"Bash", "requestedPermissions":{"directory":["read"]},
            "reasonCode":"sandbox.read", "reason":req["reason"]
        })
    );
    assert_eq!(input, vector["rawInputJson"].as_str().unwrap());
    for (key, digits) in vector["numberText"].as_object().unwrap() {
        assert!(input.contains(&format!("\"{key}\":{}", digits.as_str().unwrap())));
    }

    for (field, value) in [
        ("/toolCall/cwd", json!("/other")),
        ("/toolCall/nativeName", json!("OtherShell")),
        (
            "/toolCall/requestedPermissions",
            json!({"directory":["write"]}),
        ),
        ("/reasonCode", json!("sandbox.write")),
        ("/reason", json!("Write a file")),
        (
            "/toolCall/rawInputJson",
            json!(input.replace("9007199254740993", "9007199254740992")),
        ),
        (
            "/toolCall/rawInputJson",
            json!(input.replace("1.0000000000000001", "1.0")),
        ),
    ] {
        let mut changed = req.clone();
        *changed.pointer_mut(field).unwrap() = value;
        let next = REGISTRY.acp_permission_request(&changed).unwrap();
        assert_ne!(approval_text(&next), approval_text(&params), "{field}");
    }

    req["toolCall"]["cwd"] = Value::Null;
    let call = req["toolCall"].as_object_mut().unwrap();
    call.remove("nativeName");
    call.remove("requestedPermissions");
    req.as_object_mut().unwrap().remove("reasonCode");
    req.as_object_mut().unwrap().remove("reason");
    let minimal = REGISTRY.acp_permission_request(&req).unwrap();
    assert!(minimal["toolCall"].get("locations").is_none());
    assert_eq!(
        approval_text(&minimal),
        format!("Approval scope\n{{\n  \"cwd\": null\n}}\n\nTool input (JSON)\n{input}")
    );
}

#[test]
fn host_projects_and_resolves_only_its_offered_single_use_options() {
    let req = request();
    let params = REGISTRY.acp_permission_request(&req).unwrap();
    assert_eq!(params["sessionId"], req["sessionId"]);
    let call = &params["toolCall"];
    assert_eq!(call["toolCallId"], "call-1");
    assert_eq!(call["title"], "bash");
    assert_eq!(
        call["rawInput"],
        json!({"command":"pwd","timeoutMs":1000.5,"追跡":u64::MAX})
    );
    let options = params["options"].as_array().unwrap();
    assert_eq!(
        options,
        &[
            json!({"optionId":"allow-once","kind":"allow_once","name":"Allow once"}),
            json!({"optionId":"reject-once","kind":"reject_once","name":"Reject once"}),
        ]
    );
    for (outcome, expected) in [
        (
            json!({"outcome":"selected","optionId":"allow-once","_meta":{}}),
            "allow_once",
        ),
        (
            json!({"outcome":"selected","optionId":"reject-once"}),
            "reject_once",
        ),
        (
            json!({"outcome":"cancelled","_meta":{"client/key":true}}),
            "cancelled",
        ),
    ] {
        let reply =
            acp::resolve_response("request-1", options, &json!({"outcome":outcome,"_meta":{}}))
                .unwrap();
        assert_eq!(
            serde_json::to_value(reply).unwrap(),
            json!({"version":"aw-approval/v1alpha1","requestId":"request-1","decision":expected})
        );
    }
    for bad in [
        json!({"outcome":"selected","optionId":"allow_once"}),
        json!({"outcome":"selected"}),
        json!({"outcome":"cancelled","optionId":"allow-once"}),
        json!({"outcome":"allow_always"}),
    ] {
        assert!(acp::resolve_response("request-1", options, &json!({"outcome":bad})).is_err());
    }
    let cancelled = json!({"outcome":{"outcome":"cancelled"}});
    for (key, val) in [
        ("optionId", "reject-once"),
        ("kind", "reject_once"),
        ("kind", "allow_always"),
        ("kind", "reject_always"),
    ] {
        let mut bad = options.clone();
        bad[0][key] = json!(val);
        assert!(acp::resolve_response("request-1", &bad, &cancelled).is_err());
    }
    let mut extra = options.clone();
    extra.push(json!({"optionId":"always","kind":"allow_always","name":"Always"}));
    assert!(acp::resolve_response("request-1", &extra, &cancelled).is_err());
}

#[test]
fn adapter_selects_original_native_ids_and_withholds_remembered_choices() {
    let mut options = vec![
        json!({"optionId":"approve","kind":"allow_once","name":"本次允许","_meta":{"a/b":1}}),
        json!({"optionId":"approve_for_session","kind":"allow_always","name":"Allow for session"}),
        json!({"optionId":"reject","kind":"reject_once","name":"拒绝"}),
    ];
    options.reverse();
    let native = acp::SingleUseOptions::from_native(&options).unwrap();
    for (decision, outcome) in [
        (
            ApprovalDecision::AllowOnce,
            json!({"outcome":"selected","optionId":"approve"}),
        ),
        (
            ApprovalDecision::RejectOnce,
            json!({"outcome":"selected","optionId":"reject"}),
        ),
        (ApprovalDecision::Cancelled, json!({"outcome":"cancelled"})),
    ] {
        assert_eq!(native.response(decision), json!({"outcome":outcome}));
    }
    options.push(json!({"optionId":"never","kind":"reject_always","name":"Never"}));
    assert_eq!(
        acp::SingleUseOptions::from_native(&options).unwrap(),
        native
    );
    for (key, value) in [
        ("optionId", json!("approve_for_session")),
        ("kind", json!("allow_once")),
        ("kind", json!("reject_once")),
        ("kind", json!("future")),
        ("name", json!(false)),
    ] {
        let mut bad = options.clone();
        bad[3][key] = value;
        assert!(acp::SingleUseOptions::from_native(&bad).is_err());
    }
    assert!(acp::SingleUseOptions::from_native(&options[1..]).is_err());
}
