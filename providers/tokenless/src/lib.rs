//! Bridge AW tool lifecycle events through the public Tokenless Protocol v2 CLI.

mod pretool;
mod profile_cache;
mod protocol;

pub mod view;
use aw_provider::{Protocol, Reply, Request, MAX_MESSAGE_BYTES, VERSION};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    io::{Read, Write},
    path::Path,
    time::{Duration, Instant},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    version: u8,
}

/// Process one EOF-terminated AW request using a bounded CLI invocation.
///
/// The Host must bound this process's entire lifetime, including blocking stdio.
/// Only a projected text slot can be replaced; recovery is explicitly unavailable.
/// State is kept in `data_dir`, separate from the immutable installation.
/// PreTool rewrites come from the RTK linked into `cli`; rewritten commands run
/// that CLI by absolute path, so no RTK is discovered from `PATH` or `HOME`.
///
/// # Errors
/// Returns stdio or protocol errors; invocation failures become correlated AW errors.
pub fn run(
    input: &mut impl Read,
    output: &mut impl Write,
    cli: &Path,
    data_dir: &Path,
    timeout: Duration,
) -> Result<(), Error> {
    let started = Instant::now();
    let mut bytes = Vec::new();
    input
        .take((MAX_MESSAGE_BYTES + 1) as u64)
        .read_to_end(&mut bytes)?;
    let protocol = Protocol::new()?;
    let request = protocol.parse_request(&bytes)?;
    let value = request.as_value();
    let mut reply = json!({"api_version":VERSION,"request_id":value["request_id"],"status":"ok"});
    match dispatch(&request, cli, data_dir, timeout, started) {
        Ok(fields) => reply
            .as_object_mut()
            .ok_or(Error::Internal)?
            .extend(fields.as_object().ok_or(Error::Internal)?.clone()),
        Err(code) => {
            reply["status"] = json!("error");
            reply["error_code"] = json!(code);
        }
    }
    let bytes = serde_json::to_vec(&reply).map_err(|_| Error::Internal)?;
    match protocol.check_response(&request, &bytes) {
        Ok(Reply::Description(_) | Reply::Configuration(_) | Reply::Invocation(_))
        | Err(aw_provider::Error::ProviderFailure { .. }) => {}
        Err(error) => return Err(error.into()),
    }
    output.write_all(&bytes)?;
    output.write_all(b"\n")?;
    Ok(())
}

fn dispatch(
    request: &Request,
    cli: &Path,
    data_dir: &Path,
    timeout: Duration,
    started: Instant,
) -> Result<Value, &'static str> {
    let value = request.as_value();
    if value["method"] == "describe" {
        return Ok(
            json!({"operations":[{"name":"post_tool","events":["tool.after"],"effects":["replace_result"]},{"name":"pre_tool","events":["tool.before"],"effects":["block","replace_input"]}]}),
        );
    }
    let config: Config =
        serde_json::from_value(value["config"].clone()).map_err(|_| "invalid_config")?;
    if config.version != 1 {
        return Err("invalid_config");
    }
    if value["method"] == "validate_config" {
        return Ok(json!({}));
    }
    let before = value["operation"] == "pre_tool" && value["event"]["name"] == "tool.before";
    if !before && !(value["operation"] == "post_tool" && value["event"]["name"] == "tool.after") {
        return Err("unsupported_operation_event");
    }
    let rewrite = before
        && value["allowed_effects"]
            .as_array()
            .is_some_and(|effects| effects.iter().any(|effect| effect == "replace_input"));
    if !rewrite
        && !value["allowed_effects"].as_array().is_some_and(|effects| {
            effects
                .iter()
                .any(|effect| effect == if before { "block" } else { "replace_result" })
        })
    {
        return Err("replacement_not_admitted");
    }
    let neutral = json!({"input_digest":value["input_digest"],"effects":[]});
    let event = &value["event"];
    if before && !pretool::supported(&event["tool"]) {
        return Ok(neutral);
    }
    let optimization = pretool::optimization(event, data_dir, cli);
    if before && optimization == "rtk" {
        return Ok(neutral);
    }
    let projection = &event["tool"]["result_projection"];
    if !before && projection["status"] != "success" {
        return Ok(neutral);
    }
    let milliseconds = value["budget_ms"].as_f64().ok_or("invalid_budget")?;
    let budget =
        Duration::try_from_secs_f64(milliseconds / 1000.0).map_err(|_| "invalid_budget")?;
    let budget = if before {
        budget
    } else {
        post_tool_budget(budget)
    };
    let deadline = started
        .checked_add(budget.min(timeout))
        .ok_or("invalid_budget")?;
    let session = protocol::Session::new(event, cli, data_dir, deadline);
    if before {
        return session?.pre_tool(value, rewrite, data_dir);
    }
    let replacement =
        session.and_then(|session| replacement(&session, &event["tool"], optimization));
    match replacement {
        Ok(Some(output)) => Ok(json!({"input_digest":value["input_digest"],"effects":[{
            "type":"replace_result","text":output,"reason_code":"tokenless_compressed"
        }]})),
        Ok(None) => Ok(neutral),
        Err(code) => Err(code),
    }
}

// Reserve time for cleanup and the Provider reply without consuming short requests.
fn post_tool_budget(budget: Duration) -> Duration {
    budget - (budget / 10).min(Duration::from_millis(100))
}

fn replacement(
    session: &protocol::Session,
    tool: &Value,
    optimization: &'static str,
) -> Result<Option<String>, &'static str> {
    let result = session.post_tool(tool, optimization)?;
    let output = result["output"]
        .as_str()
        .ok_or("invalid_compression_result")?;
    let original = tool["result_projection"]["text"]
        .as_str()
        .ok_or("invalid_projection")?;
    match result["disposition"]
        .as_str()
        .ok_or("invalid_compression_result")?
    {
        "applied" if output.is_empty() || output.len() >= original.len() => {
            Err("non_shrinking_replacement")
        }
        "applied" => Ok(Some(output.to_owned())),
        "dry_run" | "passthrough" | "no_savings" | "recoverability_unavailable"
            if output == original =>
        {
            Ok(None)
        }
        "timeout" => Err("compression_timeout"),
        "tool_error" => Err("compression_error"),
        _ => Err("invalid_compression_result"),
    }
}

/// Input and transport failures, separate from a successful compression decision.
#[derive(Debug, thiserror::Error)]
pub enum Error {
    /// Provider stdio failed.
    #[error("AW Tokenless Provider stdio failed: {0}")]
    Io(#[from] std::io::Error),
    /// A request or generated response violated the AW protocol.
    #[error(transparent)]
    Protocol(#[from] aw_provider::Error),
    /// A response could not be constructed.
    #[error("AW Tokenless Provider response construction failed")]
    Internal,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn post_tool_reserve_scales_with_short_budgets_and_is_capped() {
        for (budget, available) in [(10, 9), (100, 90), (2_000, 1_900)] {
            assert_eq!(
                post_tool_budget(Duration::from_millis(budget)),
                Duration::from_millis(available)
            );
        }
    }
}
