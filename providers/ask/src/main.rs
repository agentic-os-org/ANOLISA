//! One-shot approval Provider. AW owns presentation and resolution.

use aw_provider::{Protocol, MAX_MESSAGE_BYTES, VERSION};
use serde_json::{json, Value};
use std::io::{Read, Write};

fn respond(request: &Value) -> Value {
    let mut reply = json!({
        "api_version": VERSION, "request_id": request["request_id"], "status": "ok"
    });
    let empty_config = request["config"].as_object().is_some_and(|c| c.is_empty());
    match request["method"].as_str() {
        Some("describe") => {
            reply["operations"] = json!([{
                "name": "confirm", "events": ["tool.before"], "effects": ["ask"]
            }]);
        }
        Some("validate_config") if empty_config => {}
        Some("invoke")
            if empty_config
                && request["operation"] == "confirm"
                && request["event"]["name"] == "tool.before"
                && request["allowed_effects"]
                    .as_array()
                    .is_some_and(|effects| effects.iter().any(|effect| effect == "ask")) =>
        {
            reply["input_digest"] = request["input_digest"].clone();
            reply["effects"] = json!([{
                "type": "ask", "reason_code": "approval_required", "text": "Review this tool call"
            }]);
        }
        _ => {
            reply["status"] = json!("error");
            reply["error_code"] = json!("invalid_config_or_operation");
        }
    }
    reply
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let protocol = Protocol::new()?;
    let mut input = Vec::new();
    std::io::stdin()
        .take((MAX_MESSAGE_BYTES + 1) as u64)
        .read_to_end(&mut input)?;
    let request = protocol.parse_request(&input)?;
    let mut stdout = std::io::stdout().lock();
    serde_json::to_writer(&mut stdout, &respond(request.as_value()))?;
    stdout.write_all(b"\n")?;
    Ok(())
}

#[cfg(test)]
mod tests;
