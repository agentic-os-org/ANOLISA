//! Bind the final request after each test has supplied its event and policy.

use aw_provider::{Protocol, VERSION};
use serde_json::{json, Value};
use std::{path::Path, time::Duration};

pub fn invocation(id: &str, operation: &str, config: Value, event: Value) -> Value {
    json!({
        "api_version":VERSION, "method":"invoke", "request_id":id,
        "operation":operation, "config_revision":"b".repeat(64), "budget_ms":1000,
        "allowed_effects":["observe","block"], "config":config, "event":event
    })
}

pub fn encode(value: Value) -> Vec<u8> {
    if value["method"] == "invoke" && value.get("input_digest").is_none() {
        let request = Protocol::new().unwrap().bind_invocation(value).unwrap();
        serde_json::to_vec(request.as_value()).unwrap()
    } else {
        serde_json::to_vec(&value).unwrap()
    }
}

pub fn run(value: Value, cli: &Path, socket: &Path, timeout: Duration) -> Value {
    let input = encode(value);
    let mut output = Vec::new();
    aw_provider_sec_core::run(&mut input.as_slice(), &mut output, cli, socket, timeout).unwrap();
    checked(&input, &output)
}

pub fn checked(input: &[u8], output: &[u8]) -> Value {
    let protocol = Protocol::new().unwrap();
    let request = protocol.parse_request(input).unwrap();
    match protocol.check_response(&request, output) {
        Ok(_) | Err(aw_provider::Error::ProviderFailure { .. }) => {}
        Err(error) => panic!("invalid Provider response: {error}"),
    }
    serde_json::from_slice(output).unwrap()
}
