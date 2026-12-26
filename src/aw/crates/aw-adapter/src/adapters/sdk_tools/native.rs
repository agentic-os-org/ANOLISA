//! Verify and normalize the held Qoder and Claude SDK tool callbacks.

use crate::{NativeContext, Result};
use serde_json::{json, Value};

pub(in crate::adapters) fn normalize_tools(
    binding: &NativeContext,
    event: &str,
    native: &Value,
    adapter: &str,
) -> Result<Value> {
    let name = native["hook_event_name"].as_str();
    if !matches!(
        (event, name),
        ("tool.before", Some("PreToolUse"))
            | ("permission.request", Some("PermissionRequest"))
            | ("tool.after", Some("PostToolUse" | "PostToolUseFailure"))
    ) {
        return Err("SDK event differs from its callback route".into());
    }
    let id = |value: &Value| -> Result<String> {
        value
            .as_str()
            .filter(|s| !s.trim().is_empty() && s.len() <= 512)
            .map(str::to_owned)
            .ok_or_else(|| "SDK requires bounded native identities".into())
    };
    let session = id(&native["session_id"])?;
    let call = id(&native["tool_use_id"])?;
    let tool = id(&native["tool_name"])?;
    if native["cwd"].as_str() != binding.cwd.to_str() || !native["tool_input"].is_object() {
        return Err("SDK callback requires bound cwd and object tool_input".into());
    }
    let result = match name {
        Some("PostToolUse") => native
            .get("tool_response")
            .ok_or("SDK success callback requires tool_response")?
            .clone(),
        Some("PostToolUseFailure") => {
            if !native["error"].is_string() {
                return Err("SDK failure callback requires error".into());
            }
            json!({"is_error": true, "error": native["error"], "is_interrupt": native["is_interrupt"]})
        }
        _ => Value::Null,
    };
    let standard = match tool.as_str() {
        "Bash" => "bash",
        "Read" => "file_read",
        "Write" | "Edit" => "file_write",
        _ => &tool,
    };
    let mut value = json!({"name": event, "agent": {"adapter": adapter, "binding_id": binding.target, "instance_id": binding.instance_id}, "session_id": session,
            "tool": {"name": standard, "native_name": tool, "call_id": call, "input": native["tool_input"], "result": result}, "native": native});
    if event == "permission.request" || native.get("raw_input_json").is_some() {
        let input = &native["tool_input"];
        let raw = native["raw_input_json"]
            .as_str()
            .ok_or("missing producer snapshot")?;
        if event == "tool.after"
            || tool != "Bash"
            || !binding.cwd.is_absolute()
            || input["command"].as_str().is_none()
            || input["run_in_background"] == true
            || !crate::input::approval_input_matches(raw, input)
        {
            return Err("SDK approval requires the exact foreground Bash call".into());
        }
        for key in ["raw_input_json", "cwd", "reason", "requested_permissions"] {
            if let Some(field) = native.get(key) {
                value["tool"][key] = field.clone();
            }
        }
    }
    Ok(value)
}

pub(in crate::adapters) fn normalize_final(
    binding: &NativeContext,
    native: &Value,
    adapter: &str,
    error: &str,
) -> Result<Value> {
    if native["hook_event_name"] != "AWFinalToolResult"
        || native.get("aw_source").is_some()
        || !native["tool_response"]["isError"].is_boolean()
        || !native["tool_response"]["content"]
            .as_array()
            .is_some_and(|items| {
                items
                    .iter()
                    .all(|item| item["type"] == "text" && item["text"].is_string())
            })
    {
        return Err(error.into());
    }
    let mut payload = native.clone();
    payload["hook_event_name"] = json!("PostToolUse");
    let mut event = normalize_tools(binding, "tool.after", &payload, adapter)?;
    event["name"] = json!("security.violation");
    event["native"] = native.clone();
    Ok(event)
}
