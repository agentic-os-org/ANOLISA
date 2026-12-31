//! Translate AW callback metadata into the public sec-core CLI tracing context.

use serde_json::{json, Value};

/// Extracts bounded native trace fields without substituting AW-generated identifiers.
pub(super) fn from_event(event: &Value) -> Value {
    let adapter = event["agent"]["adapter"].as_str().unwrap_or_default();
    let native = &event["native"];
    let sources = match adapter {
        "openclaw" => vec![&native["event"], &native["context"]],
        "hermes" => vec![native, &native["extra"]],
        _ => vec![native],
    };
    let fields: [(&str, &[&str]); 5] = [
        ("trace_id", &["trace_id", "traceId"]),
        ("session_id", &["session_id", "sessionId"]),
        ("run_id", &["run_id", "runId"]),
        ("call_id", &["call_id", "callId"]),
        (
            "tool_call_id",
            &["tool_call_id", "toolCallId", "tool_use_id", "toolUseId"],
        ),
    ];
    let mut context = json!({"agent_name": adapter});
    if event["name"] == "input.submit" {
        if let Some(session_id) = correlation_value(&event["session_id"]) {
            context["session_id"] = json!(session_id);
        }
        if let Some(run_id) = correlation_value(&event["turn_id"]) {
            context["run_id"] = json!(run_id);
        }
        return context;
    }
    for (key, aliases) in fields {
        if let Some(value) = sources.iter().find_map(|source| {
            aliases
                .iter()
                .find_map(|alias| correlation_value(&source[*alias]))
        }) {
            context[key] = json!(value);
        }
    }
    // AW call IDs may be scoped hashes or invocation UUIDs, not native tool IDs.
    let original_call = match adapter {
        "qoder" | "qoder-sdk" | "claude-sdk" => correlation_value(&native["tool_use_id"]),
        "pi" | "qwenpaw" | "agentscope" => correlation_value(&native["tool_call"]["id"]),
        _ => None,
    };
    if let Some(call) = original_call {
        context["tool_call_id"] = json!(call);
    }
    context
}

// Apply the CLI's normalization before argv reaches the OS argument limit.
fn correlation_value(value: &Value) -> Option<String> {
    const SUFFIX: &str = "...[truncated]";
    let value = value
        .as_str()?
        .trim_matches(|ch: char| ch.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&ch));
    if value.is_empty() {
        None
    } else if value.chars().count() <= 256 {
        Some(value.to_owned())
    } else {
        Some(value.chars().take(256 - SUFFIX.len()).collect::<String>() + SUFFIX)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // The request schema rejects these events before they can reach the CLI.
    #[test]
    fn submit_bounds_oversized_ids() {
        let padded = format!("\u{1c} \t{}\n \u{1f}", "x".repeat(140_000));
        let context = from_event(&json!({
            "name":"input.submit", "agent":{"adapter":"qoder-sdk"},
            "session_id":padded, "turn_id":padded
        }));
        let expected = "x".repeat(242) + "...[truncated]";
        assert!(context.to_string().len() < 8192);
        assert_eq!(
            context,
            json!({"agent_name":"qoder-sdk", "session_id":expected, "run_id":expected})
        );
    }

    #[test]
    fn submit_omits_missing_or_malformed_ids() {
        for mut event in [
            json!({}),
            json!({"session_id":null, "turn_id":null}),
            json!({"session_id":42, "turn_id":false}),
        ] {
            event["name"] = json!("input.submit");
            event["agent"] = json!({"adapter":"qoder-sdk"});
            assert_eq!(from_event(&event), json!({"agent_name":"qoder-sdk"}));
        }
    }
}
