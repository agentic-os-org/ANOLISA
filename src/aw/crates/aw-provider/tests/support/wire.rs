//! Wire fixtures shared by gate and protocol checks.

use aw_provider::{Protocol, Reply, Request, VERSION};
use serde_json::{json, Value};

pub(super) fn bytes(value: &Value) -> Vec<u8> {
    serde_json::to_vec(value).unwrap()
}

pub(super) fn describe(protocol: &Protocol, id: &str) -> Request {
    protocol
        .parse_request(&bytes(&json!({
            "api_version": VERSION, "method": "describe", "request_id": id
        })))
        .unwrap()
}

pub(super) fn invocation_reply(request: &Request, effects: Value) -> Value {
    json!({
        "api_version": VERSION,
        "request_id": request.as_value()["request_id"],
        "status": "ok",
        "input_digest": request.as_value()["input_digest"],
        "effects": effects,
    })
}

#[track_caller]
pub(super) fn outcome(
    protocol: &Protocol,
    request: &Request,
    reply: &Value,
) -> aw_provider::Outcome {
    let Reply::Invocation(outcome) = protocol.check_response(request, &bytes(reply)).unwrap()
    else {
        panic!("expected invocation outcome")
    };
    outcome
}
