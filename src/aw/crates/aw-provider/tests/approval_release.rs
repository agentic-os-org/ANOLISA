//! The release channel accepts only a correlated acknowledgement or a Provider error.

use aw_provider::{Error, Protocol, Reply, VERSION};
use serde_json::{json, Value};

fn bytes(value: &Value) -> Vec<u8> {
    serde_json::to_vec(value).unwrap()
}

#[test]
fn only_a_description_can_opt_in() {
    let protocol = Protocol::new().unwrap();
    let request = protocol
        .parse_request(&bytes(&json!({
            "api_version":VERSION, "request_id":"d", "method":"describe"
        })))
        .unwrap();
    let mut description = json!({"api_version":VERSION, "request_id":"d", "status":"ok",
        "operations":[{"name":"confirm","events":["tool.before"],"effects":["ask"]}]});
    for flag in [None, Some(false), Some(true)] {
        if let Some(flag) = flag {
            description["approval_release"] = json!(flag);
        }
        let Reply::Description(checked) = protocol
            .check_response(&request, &bytes(&description))
            .unwrap()
        else {
            panic!("expected a description");
        };
        assert_eq!(checked.approval_release(), flag == Some(true));
    }
    description["approval_release"] = json!("true");
    assert!(protocol
        .check_response(&request, &bytes(&description))
        .is_err());
}

#[test]
fn release_is_bounded_and_cannot_return_effects_or_decisions() {
    let protocol = Protocol::new().unwrap();
    let request = json!({"api_version":VERSION, "request_id":"r", "method":"approval_release",
        "invoke_request_id":"i", "approval_id":"a", "step_id":"confirm", "event_id":"e",
        "outcome":"denied", "config":{}});
    for field in request.as_object().unwrap().keys() {
        let mut missing = request.clone();
        missing.as_object_mut().unwrap().remove(field);
        assert!(protocol.parse_request(&bytes(&missing)).is_err());
    }
    for (field, value) in [
        ("outcome", json!("approved")),
        ("config", Value::Null),
        ("step_id", json!("")),
        ("invoke_request_id", json!("x".repeat(129))),
        ("event", json!({})),
        ("identity", json!({})),
        ("input_digest", json!("unused")),
    ] {
        let mut invalid = request.clone();
        invalid[field] = value;
        assert!(protocol.parse_request(&bytes(&invalid)).is_err());
    }
    let checked = protocol.parse_request(&bytes(&request)).unwrap();
    let ack = json!({"api_version":VERSION, "request_id":"r", "status":"ok"});
    assert!(matches!(
        protocol.check_response(&checked, &bytes(&ack)),
        Ok(Reply::Invocation(_))
    ));
    for (field, value) in [
        ("request_id", json!("i")),
        ("decision", json!("allow")),
        ("approval_release", json!(true)),
        (
            "operations",
            json!([{"name":"confirm","events":["tool.before"],"effects":["ask"]}]),
        ),
        ("effects", json!([])),
    ] {
        let mut invalid = ack.clone();
        invalid[field] = value;
        if field == "effects" {
            invalid["input_digest"] = json!(format!("sha256:{}", "a".repeat(64)));
        }
        assert!(protocol.check_response(&checked, &bytes(&invalid)).is_err());
    }
    let error =
        json!({"api_version":VERSION,"request_id":"r","status":"error","error_code":"busy"});
    assert!(matches!(
        protocol.check_response(&checked, &bytes(&error)),
        Err(Error::ProviderFailure { .. })
    ));
}
