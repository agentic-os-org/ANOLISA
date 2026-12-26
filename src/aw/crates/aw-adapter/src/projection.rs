//! Project one model-visible text slot and encode its native replacement.

use super::{adapter::HookOutput, Exit, Result};
use crate::{
    adapters::{deepseek, openclaw, pi},
    completion::codex_result_status,
};
use serde_json::{json, Value};

/// Add the bounded evaluation projection to a normalized post-tool callback.
pub fn add_result_projection(event: &mut Value) -> Result<()> {
    if event["name"] == "tool.after" && event["tool"].get("result_projection").is_none() {
        if let Some(projection) = event["agent"]["adapter"]
            .as_str()
            .and_then(|adapter| project(adapter, &event["native"]))
        {
            project_within_limit(event, projection)?;
        }
    }
    Ok(())
}

pub(crate) fn project_within_limit(event: &mut Value, projection: Value) -> Result<()> {
    event["tool"]["result_projection"] = projection;
    if serde_json::to_vec(event)?.len() > aw_provider::MAX_MESSAGE_BYTES {
        event["tool"]
            .as_object_mut()
            .ok_or("missing tool")?
            .remove("result_projection");
    }
    Ok(())
}

enum BashExit<'a> {
    Complete(&'a str),
    Truncated(&'a str),
}

// Worker 1.1.78 accepts a block reason for returned failures but rethrows exceptions.
fn qoder_bash_exit(native: &Value) -> Option<BashExit<'_>> {
    if native["hook_event_name"] != "PostToolUseFailure"
        || native["tool_name"] != "Bash"
        || native["is_interrupt"] == true
        || native["tool_input"]["run_in_background"] == true
        || native["tool_input"]["pty"] == true
    {
        return None;
    }
    let error = native["error"].as_str()?;
    let header = error.split('\n').next()?;
    let digits = header.strip_prefix("Exit code ")?;
    let code = digits.parse::<u8>().ok()?;
    if code == 0 || digits != code.to_string() {
        return None;
    }
    // The Worker appends a notice after slicing the first 10,000 UTF-16 units.
    Some(if error.encode_utf16().nth(10_000).is_some() {
        BashExit::Truncated(header)
    } else {
        BashExit::Complete(header)
    })
}

/// Withhold the whole result. A clipped diagnostic still has a verified exit header.
pub(crate) fn qoder_withheld(native: &Value) -> Option<HookOutput> {
    const NOTICE: &str =
        "AW could not check the tool output. The tool already ran. Its result was withheld.";
    let reply = if native["hook_event_name"] == "PostToolUse" {
        json!({"hookSpecificOutput": {
            "hookEventName": "PostToolUse", "updatedToolOutput": NOTICE
        }})
    } else {
        let (BashExit::Complete(header) | BashExit::Truncated(header)) = qoder_bash_exit(native)?;
        json!({"decision":"block", "reason":format!("{header}\n{NOTICE}")})
    };
    encode(reply).ok()
}

/// A partial callback cannot establish that the original result passed a check.
pub fn incomplete_result(event: &Value) -> bool {
    event["name"] == "tool.after"
        && event["agent"]["adapter"] == "qoder-sdk"
        && matches!(
            qoder_bash_exit(&event["native"]),
            Some(BashExit::Truncated(_))
        )
}

fn result<'a>(adapter: &str, native: &'a Value) -> &'a Value {
    match adapter {
        "sdk" => &native["result"],
        "deepseek-harness" if native["nested"] != true => &native["tool_response"],
        "qoder" | "qwenpaw" | "pi" | "agentscope" | "codex" => &native["tool_response"],
        "qoder-sdk" if native["hook_event_name"] == "PostToolUse" => &native["tool_response"],
        "qoder-sdk" if matches!(qoder_bash_exit(native), Some(BashExit::Complete(_))) => {
            &native["error"]
        }
        "claude-sdk"
            if native["hook_event_name"] == "PostToolUse"
                && native["tool_name"] == "Bash"
                && native["tool_response"]["interrupted"] == false
                && native["tool_response"]["isImage"] == false =>
        {
            &native["tool_response"]
        }
        // Native HTTP MCP tools expose the model-visible projection only:
        // the serialized structuredContent string when it is present, or the
        // content blocks when the tool returned plain text.
        "claude-sdk"
            if native["hook_event_name"] == "PostToolUse"
                && native["tool_name"]
                    .as_str()
                    .is_some_and(|name| name.starts_with("mcp__"))
                && matches!(native["tool_response"], Value::String(_) | Value::Array(_)) =>
        {
            &native["tool_response"]
        }
        "openclaw" => &native["event"]["result"],
        "hermes" => &native["extra"]["result"],
        _ => &Value::Null,
    }
}

fn text_slot<'a>(
    adapter: &str,
    native: &Value,
    result: &'a Value,
) -> Option<(&'static [&'static str], &'a str)> {
    let (pointer, text) = candidate_text_slot(adapter, native, result)?;
    let path = super::adapter::catalog::policy(adapter)?
        .result_pointers
        .iter()
        .find(|path| **path == pointer)?;
    let paths = paired_text_paths(adapter, native).unwrap_or(std::slice::from_ref(path));
    Some((paths, text))
}

/// Select the slots that native adoption will update for subsequent Providers.
pub fn replacement_paths(adapter: &str, event: &Value) -> &'static [&'static str] {
    let native = &event["native"];
    if adapter == "claude-sdk" && native["aw_source"] == crate::adapters::claude_mcp::SOURCE {
        return &["/content/0/text"];
    }
    // Codex and failed Qoder SDK calls deliver a whole text result even when
    // the normalized event retains the original structured response.
    text_slot(adapter, native, &event["tool"]["result"]).map_or(&[""], |(paths, _)| paths)
}

// Only one text block is replaceable: media and multiple blocks retain their
// native structure and ordering.
fn candidate_text_slot<'a>(
    adapter: &str,
    native: &Value,
    result: &'a Value,
) -> Option<(&'static str, &'a str)> {
    if adapter == "claude-sdk" {
        // The bundled CLI adopts a string updatedToolOutput for native MCP
        // tools, replacing the model-visible projection as a whole.
        if native["tool_name"]
            .as_str()
            .is_some_and(|name| name.starts_with("mcp__"))
        {
            if let Some(text) = result.as_str() {
                return Some(("", text));
            }
            return result
                .as_array()
                .filter(|blocks| blocks.len() == 1 && blocks[0]["type"] == "text")
                .and_then(|blocks| blocks[0]["text"].as_str())
                .map(|text| ("", text));
        }
        return result["stdout"].as_str().map(|text| ("/stdout", text));
    }
    if let Some(text) = result.as_str() {
        return Some(("", text));
    }
    if let Some(blocks) = result["content"].as_array() {
        if blocks.len() == 1 && blocks[0]["type"] == "text" {
            return blocks[0]["text"]
                .as_str()
                .map(|text| ("/content/0/text", text));
        }
        return None;
    }
    for field in ["llmContent", "stdout", "output"] {
        if let Some(text) = result[field].as_str() {
            return Some((
                match field {
                    "llmContent" => "/llmContent",
                    "stdout" => "/stdout",
                    _ => "/output",
                },
                text,
            ));
        }
    }
    if adapter == "sdk" {
        if let Some(text) = result["text"].as_str() {
            return Some(("/text", text));
        }
    }
    if adapter == "qoder-sdk" && native["tool_name"] == "Read" && result["type"] == "text" {
        return result["file"]["content"]
            .as_str()
            .map(|text| ("/file/content", text));
    }
    None
}

fn tool<'a>(adapter: &str, native: &'a Value) -> (&'a str, &'a Value) {
    match adapter {
        "qoder" | "qoder-sdk" | "hermes" | "claude-sdk" | "codex" => (
            native["tool_name"].as_str().unwrap_or(""),
            &native["tool_input"],
        ),
        "openclaw" => (
            native["event"]["toolName"].as_str().unwrap_or(""),
            &native["event"]["params"],
        ),
        "pi" | "deepseek-harness" => (
            native["tool_call"]["name"].as_str().unwrap_or(""),
            &native["tool_call"]["input"],
        ),
        "agentscope" => (
            native["tool_call"]["name"].as_str().unwrap_or(""),
            &native["effective_input"],
        ),
        "sdk" => (native["name"].as_str().unwrap_or(""), &native["input"]),
        "qwenpaw" => (
            native["tool_call"]["name"].as_str().unwrap_or(""),
            &Value::Null,
        ),
        _ => ("", &Value::Null),
    }
}

pub(crate) fn decoded_result(adapter: &str, native: &Value) -> Value {
    let value = result(adapter, native);
    if adapter == "codex"
        && value["content"].as_array().is_some_and(|blocks| {
            blocks.len() == 1 && blocks[0]["type"] == "text" && blocks[0]["text"].is_string()
        })
        && !matches!(
            codex_result_status(value, native),
            Some("error" | "interrupted")
        )
    {
        return Value::String(value.to_string());
    }
    if adapter == "hermes" {
        if let Some(text) = value.as_str() {
            if let Ok(parsed) = serde_json::from_str::<Value>(text) {
                if parsed["output"].is_string() {
                    return parsed;
                }
            }
        }
    }
    value.clone()
}

/// Recognize failure details before OpenClaw folds them into `isError`.
pub(crate) fn openclaw_result_failed(value: &Value) -> bool {
    let details = &value["details"];
    let status = details["status"]
        .as_str()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let error = match &details["error"] {
        Value::Null => false,
        Value::Bool(value) => *value,
        Value::Number(value) => value.as_f64().is_some_and(|value| value != 0.0),
        Value::String(value) => !value.is_empty(),
        _ => true,
    };
    details["ok"] == false
        || details["success"] == false
        || (matches!(
            status.as_str(),
            "error"
                | "failed"
                | "failure"
                | "timeout"
                | "timed_out"
                | "blocked"
                | "denied"
                | "forbidden"
                | "unavailable"
                | "approval-unavailable"
                | "disabled"
                | "aborted"
                | "cancelled"
                | "canceled"
                | "killed"
                | "invalid"
        ) && details["ok"] != true
            && details["success"] != true)
        || details["timedOut"] == true
        || error
        || details["exitCode"].as_f64().is_some_and(|code| code != 0.0)
}

// Projection and native adoption must agree on which copies form one slot.
fn paired_text_paths(adapter: &str, native: &Value) -> Option<&'static [&'static str]> {
    match adapter {
        "deepseek-harness" if deepseek::mirrored_stdout(native) => Some(&deepseek::BASH_TEXT_PATHS),
        "pi" if pi::paired_output(&native["tool_response"]) => Some(&pi::TEXT_PATHS),
        "openclaw" if openclaw::mirrored_exec(native) => Some(&openclaw::EXEC_TEXT_PATHS),
        _ => None,
    }
}

/// Select the supported native text slot without modifying its envelope.
pub fn project(adapter: &str, native: &Value) -> Option<Value> {
    if adapter == "deepseek-harness" && !deepseek::replaceable(native) {
        return None;
    }
    if adapter == "claude-sdk" && native.get("aw_source").is_some() {
        return crate::adapters::claude_mcp::project(native);
    }
    let value = decoded_result(adapter, native);
    if adapter == "codex" && !value.is_string() {
        return None;
    }
    let (paths, text) = text_slot(adapter, native, &value)?;
    let (name, input) = tool(adapter, native);
    let qwen_input = if adapter == "qwenpaw" {
        serde_json::from_str::<Value>(native["tool_call"]["input"].as_str()?).ok()
    } else {
        None
    };
    let command = qwen_input.as_ref().unwrap_or(input)["command"].as_str();
    // Command evidence takes precedence; names are only a heuristic fallback.
    let origin = if command.is_some() {
        "command_output"
    } else {
        match name.to_ascii_lowercase().as_str() {
            "bash" | "exec" | "terminal" | "execute_shell_command" | "run_shell_command" => {
                "command_output"
            }
            "read" | "read_file" | "read_text_file" | "read_multiple_files" | "file_read" => {
                "file_content"
            }
            _ => "api_response",
        }
    };
    let status = match adapter {
        // A replaceable text slot can lack native completion evidence.
        "codex" => codex_result_status(result(adapter, native), native).unwrap_or("success"),
        "qoder-sdk" if native["hook_event_name"] == "PostToolUseFailure" => "error",
        "qwenpaw" | "agentscope" => value["state"].as_str()?,
        "openclaw" if openclaw_result_failed(&value) => "error",
        "hermes" => crate::completion::hermes_result_status(native)?,
        _ => {
            if value["isError"] == true
                || native["event"]["isError"] == true
                || value["exit_code"].as_i64().is_some_and(|code| code != 0)
                || value["error"]
                    .as_str()
                    .is_some_and(|error| !error.is_empty())
                || native["event"]
                    .get("error")
                    .is_some_and(|error| !error.is_null())
            {
                "error"
            } else {
                "success"
            }
        }
    };
    if !matches!(status, "success" | "error" | "denied" | "interrupted") {
        return None;
    }
    let mut projection = json!({"text":text, "status":status, "content_origin":origin});
    if paths.len() > 1 {
        projection["text_paths"] = json!(paths);
    }
    if let Some(command) = command {
        projection["command"] = json!(command);
    }
    Some(projection)
}

/// Encode a replacement for a previously authorized native text slot.
pub fn reply(adapter: &str, native: &Value, text: &str) -> Result<HookOutput> {
    if text.is_empty() || text.len() > aw_provider::MAX_MESSAGE_BYTES {
        return Err("replacement text must be nonempty and bounded".into());
    }
    if adapter == "claude-sdk" && native.get("aw_source").is_some() {
        return crate::adapters::claude_mcp::reply(native, text);
    }
    if adapter == "deepseek-harness" && !deepseek::replaceable(native) {
        return Err("DeepSeek result has no replaceable single-text success slot".into());
    }
    if adapter == "qoder-sdk" && native["hook_event_name"] == "PostToolUseFailure" {
        let Some(BashExit::Complete(header)) = qoder_bash_exit(native) else {
            return Err("missing complete Bash exit diagnostic".into());
        };
        text_slot(adapter, native, &native["error"]).ok_or("unsupported Bash error slot")?;
        // Whole-result notices can omit the original exit status.
        let reason = if text.lines().next() == Some(header) {
            text.to_owned()
        } else {
            format!("{header}\n{text}")
        };
        return encode(json!({"decision":"block", "reason":reason}));
    }
    let mut value = decoded_result(adapter, native);
    if adapter == "codex" && !value.is_string() {
        return Err("Codex result has no trusted whole-text projection".into());
    }
    let (paths, _) =
        text_slot(adapter, native, &value).ok_or("native result has no replaceable text slot")?;
    for path in paths {
        *value
            .pointer_mut(path)
            .ok_or("native result slot disappeared")? = json!(text);
    }
    let response = match adapter {
        "codex" => json!({"continue":false,"reason":text}),
        "qoder" | "qoder-sdk" => {
            json!({"hookSpecificOutput":{"hookEventName":"PostToolUse", "updatedToolOutput":
            if let Some(text) = value.as_str() {text.to_owned()} else {serde_json::to_string(&value)?}}})
        }
        "claude-sdk" => {
            json!({"hookSpecificOutput":{"hookEventName":"PostToolUse", "updatedToolOutput":value}})
        }
        "hermes" => {
            json!({"aw_replacement": if let Some(text) = value.as_str() {text.to_owned()} else {serde_json::to_string(&value)?}})
        }
        "sdk" | "openclaw" | "qwenpaw" | "pi" | "agentscope" | "deepseek-harness" => {
            json!({"aw_replacement":value})
        }
        _ => return Err("unsupported result replacement adapter".into()),
    };
    encode(response)
}

fn encode(response: Value) -> Result<HookOutput> {
    Ok(HookOutput {
        exit: Exit::Code(0),
        stdout: serde_json::to_vec(&response)?,
        stderr: Vec::new(),
    })
}

#[cfg(test)]
mod tests;
