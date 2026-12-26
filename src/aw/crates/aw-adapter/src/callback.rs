//! Native callback normalization and response adoption, independent of service RPCs.

use crate::adapter::catalog::{profile, ResultDelivery};
use crate::{
    adapter::{self, Adapter, HookOutput},
    Exit, Result,
};
use serde_json::Value;

/// Identify Adapter-owned correlation when the public callback has no native call ID.
///
/// This metadata labels task and invocation identities; it grants no execution authority.
pub fn correlation_source(event: &Value) -> Option<&'static str> {
    (event["agent"]["adapter"] == "claude-sdk"
        && event["native"]["aw_source"] == crate::adapters::claude_mcp::SOURCE)
        .then_some(crate::adapters::claude_mcp::SOURCE)
}

/// Report `(withhold_on_writer_fault, withhold_unprojected)` for post-tool chains.
pub fn result_withholding(adapter: &str) -> (bool, bool) {
    match profile(adapter).map(|p| p.result) {
        Some(ResultDelivery::Codex) => (true, true),
        Some(ResultDelivery::Withheld | ResultDelivery::Qoder) => (true, false),
        _ => (false, false),
    }
}

/// Whether the public SDK can continue after an audited report-only observer fault.
pub fn supports_sdk_observer_report(adapter: &str, event: &str) -> bool {
    profile(adapter).is_some_and(|p| p.owns_result_failure(event))
}

/// Preserve command failure when the native bridge owns the final decision.
pub fn propagate_failure(adapter: &str, event: &str) -> bool {
    profile(adapter).is_some_and(|p| {
        p.owns_result_failure(event) || p.additional_failure_events.contains(&event)
    })
}

/// Whether the native bridge explicitly closes an abandoned event.
pub fn supports_event_close(adapter: &str) -> bool {
    matches!(
        adapter,
        "sdk" | "agentscope" | "claude-sdk" | "hermes" | "openclaw" | "pi" | "qoder-sdk"
    )
}

/// Lifecycle callbacks use durable session, turn or operation receipts.
pub fn lifecycle(event: &str) -> bool {
    matches!(
        event,
        "compact.before" | "session.start" | "turn.stop" | "session.end"
    )
}

/// Snapshot one native PreCompact command for every step in its observation chain.
///
/// Only command metadata crosses the Service boundary. A fresh operation ID
/// distinguishes repeated compactions within the same native turn.
pub fn pre_compact(input: &[u8]) -> Result<Value> {
    let native: Value = serde_json::from_slice(input)?;
    let trigger = match native["trigger"].as_str() {
        Some("manual") => "manual",
        Some("auto") => "automatic",
        _ => "unknown",
    };
    let id = std::fs::read_to_string("/proc/sys/kernel/random/uuid")?;
    let mut snapshot = serde_json::json!({
        "hook_event_name": native["hook_event_name"],
        "cwd": native["cwd"],
        "session_id": native["session_id"],
        "compaction": {"id": id.trim(), "trigger": trigger},
    });
    for field in ["turn_id", "request_set_id"] {
        if let Some(value) = native.get(field).filter(|value| !value.is_null()) {
            snapshot[field] = value.clone();
        }
    }
    Ok(snapshot)
}

/// These callbacks use durable receipts independent of the tool invocation ledger.
pub fn uses_receipt(event: &str) -> bool {
    lifecycle(event) || event == "model.before_request"
}

/// Normalize the callback and its optional completion frame without service state.
pub fn normalize(
    adapter: &dyn Adapter,
    adapter_id: &str,
    context: &crate::NativeContext,
    event: &str,
    mut input: Vec<u8>,
    replacement: bool,
) -> Result<(Value, Value, Vec<u8>)> {
    let mut value: Value = serde_json::from_slice(&input)?;
    let completion = if adapter_id == "openclaw" {
        value.get("aw_openclaw_completion").cloned()
    } else {
        None
    };
    if completion.is_some() {
        input = value["native_input"]
            .as_str()
            .ok_or("missing OpenClaw native input")?
            .as_bytes()
            .to_vec();
        value = serde_json::from_slice(&input)?;
    }
    let mut normalized = adapter.normalize(context, event, &value)?;
    if event == "tool.after" && replacement {
        if let Some(projection) = crate::projection::project(adapter_id, &value) {
            crate::projection::project_within_limit(&mut normalized, projection)?;
        }
    }
    if let Some(completion) = completion {
        if event != "tool.after" || !replacement {
            return Err("unexpected OpenClaw completion frame".into());
        }
        let snapshot_input = completion["snapshot"]
            .as_str()
            .ok_or("missing OpenClaw snapshot")?;
        let snapshot: Value = serde_json::from_str(snapshot_input)?;
        let mut bound = adapter.normalize(context, event, &snapshot)?;
        if let Some(projection) = crate::projection::project(adapter_id, &snapshot) {
            crate::projection::project_within_limit(&mut bound, projection)?;
        }
        if completion["phase"] == "observation" {
            // Native completion uses policy aliases. Retain the original name
            // bound by replacement; service validation still checks the snapshot,
            // canonical name, input and completion digest before dispatch.
            normalized["tool"]["native_name"] = bound["tool"]["native_name"].clone();
        }
        normalized["native"]["aw_completion"] = serde_json::json!({
            "phase":completion["phase"], "snapshot":bound, "input":snapshot_input
        });
    }
    Ok((normalized, value, input))
}

/// Whether the native loop stops before visiting remaining callbacks.
pub fn stops_before(adapter: &str, output: Option<&HookOutput>, on_error: &str) -> bool {
    match (adapter, output) {
        ("pi" | "deepseek-harness", Some(output)) => {
            serde_json::from_slice::<Value>(&output.stdout)
                .is_ok_and(|value| value["block"] == true)
        }
        ("openclaw", Some(output)) => {
            if !matches!(output.exit, Exit::Code(0)) {
                return on_error == "block";
            }
            let stdout = String::from_utf8_lossy(&output.stdout);
            let stdout = stdout.trim_matches(|c: char| c.is_whitespace() || c == '\u{feff}');
            if stdout.is_empty() {
                return false;
            }
            // The bridge returns native objects unchanged; its runner tests block truthiness.
            match serde_json::from_str::<Value>(stdout) {
                Ok(Value::Object(value)) => value.get("block").is_some_and(|block| match block {
                    Value::Null => false,
                    Value::Bool(value) => *value,
                    Value::Number(value) => value.as_f64() != Some(0.0),
                    Value::String(value) => !value.is_empty(),
                    Value::Array(_) | Value::Object(_) => true,
                }),
                _ => on_error == "block",
            }
        }
        ("sdk" | "qoder-sdk" | "claude-sdk" | "agentscope" | "qwenpaw" | "codex", Some(output)) => {
            matches!(output.exit, Exit::Code(2))
                || (on_error == "block" && !matches!(output.exit, Exit::Code(0)))
        }
        (
            "sdk" | "pi" | "deepseek-harness" | "openclaw" | "qoder-sdk" | "claude-sdk"
            | "agentscope" | "qwenpaw" | "codex",
            None,
        ) => on_error == "block",
        _ => false,
    }
}

/// A selected strict replacement must withhold even if its Provider returns observe
/// when normalization could not retain a complete result projection.
pub fn unprojected_result(
    adapter: &str,
    on_error: &str,
    replacement_step: bool,
    has_projection: bool,
    step_result: &Value,
) -> Option<HookOutput> {
    (adapter == "codex"
        && on_error == "withhold_result"
        && replacement_step
        && !has_projection
        && step_result["kind"] == "provider")
        .then(codex_withheld)
}

/// Native PostToolUse decision for an unavailable Codex result.
pub fn codex_withheld() -> HookOutput {
    HookOutput {
        exit: Exit::Code(0),
        stdout: br#"{"continue":false,"reason":"AW result withheld"}"#.to_vec(),
        stderr: Vec::new(),
    }
}

fn withheld_result() -> HookOutput {
    HookOutput {
        exit: Exit::Code(0),
        stdout: br#"{"aw_withheld":true}"#.to_vec(),
        stderr: Vec::new(),
    }
}

fn withheld_delivery(adapter_id: &str, native: &Value) -> Result<HookOutput> {
    match profile(adapter_id).map(|p| p.result) {
        Some(ResultDelivery::Codex) => Ok(codex_withheld()),
        Some(ResultDelivery::Qoder) => {
            crate::projection::qoder_withheld(native).ok_or_else(|| STEP_FAILED.into())
        }
        Some(ResultDelivery::Withheld) => Ok(withheld_result()),
        _ if adapter_id == "sdk" => Ok(withheld_result()),
        _ => Err(STEP_FAILED.into()),
    }
}

/// Adopt an audited failed replacement without returning any part of the unchecked result.
/// A missing native disposition leaves the existing failure contract in force.
fn replacement_failure(
    adapter_id: &str,
    native: &Value,
    replacement_step: bool,
    on_error: &str,
    output: &Value,
) -> Option<HookOutput> {
    if !replacement_step
        || on_error != "report"
        || output["failure_action"] != on_error
        || !recoverable_provider_fault(output)
    {
        return None;
    }
    match profile(adapter_id)?.result {
        ResultDelivery::Withheld => Some(withheld_result()),
        ResultDelivery::Codex => Some(codex_withheld()),
        ResultDelivery::Qoder => crate::projection::qoder_withheld(native),
        _ => None,
    }
}

fn transport_deadline(output: &Value) -> bool {
    output["failure"] == "transport" && output["failure_detail"] == "deadline_exceeded"
}

/// Identifies completed Provider faults eligible for the configured failure action.
pub fn recoverable_provider_fault(output: &Value) -> bool {
    output["status"] == "error"
        && output["kind"] == "provider"
        && output["effects"] == serde_json::json!([])
        && (matches!(
            output["failure"].as_str(),
            Some("exit" | "incomplete_input" | "provider" | "protocol")
        ) || transport_deadline(output))
}

/// Delivery facts from the admitted route and the normalized event.
pub struct StepDelivery<'a> {
    /// Configured failure action.
    pub on_error: &'a str,
    /// Whether this step owns the result replacement.
    pub replaces_result: bool,
    /// Whether normalization retained the result projection.
    pub has_projection: bool,
    /// Whether this caller can continue after an audited observation fault.
    pub report_observer: bool,
}

const STEP_FAILED: &str = "step execution failed; query the instance audit for metadata";

impl StepDelivery<'_> {
    /// Adopt a completed step consistently across bound, SDK and reloaded callbacks.
    /// Transport failures stay with the caller that owns the native delivery boundary.
    pub fn reply(
        self,
        adapter: &dyn Adapter,
        adapter_id: &str,
        event: &str,
        native: &Value,
        output: Value,
        diagnostics: &mut dyn std::io::Write,
    ) -> Result<HookOutput> {
        let replaces = event == "tool.after" && self.replaces_result;
        if event == "tool.after" {
            if let Some(reason) = output["withheld"].as_str() {
                if reason == "fault" {
                    writeln!(diagnostics, "AW result withheld after replacement failure")?;
                }
                return withheld_delivery(adapter_id, native);
            }
        }
        // The last writer can deliver an earlier check across a selector skip.
        // Only the resident knows which of those MCP writers are mandatory.
        if replaces
            && !self.has_projection
            && adapter_id == "qoder-sdk"
            && native["aw_mcp_context"].is_object()
            && (output["kind"] == "provider" || output["checked"] == true)
        {
            return Ok(HookOutput {
                exit: Exit::Code(0),
                stdout: br#"{"aw_unprojected":true}"#.to_vec(),
                stderr: Vec::new(),
            });
        }
        if output["assurance"] == "best_effort"
            && self.on_error == "report"
            && output["status"] == "error"
            && output["failure_action"] == "report"
        {
            // Stop before adapter-specific report handling can turn a failure into success.
            // Native timeouts carry a null command result instead of Provider effects.
            let native_timeout = output["kind"] == "native"
                && output.get("native") == Some(&Value::Null)
                && output.get("effects").is_none()
                && transport_deadline(&output);
            if !native_timeout && !recoverable_provider_fault(&output) {
                return Err(STEP_FAILED.into());
            }
            writeln!(
                diagnostics,
                "AW optional step failed; see the instance audit"
            )?;
            return Ok(adapter.reply(false));
        }
        if let Some(reply) =
            replacement_failure(adapter_id, native, replaces, self.on_error, &output)
        {
            writeln!(diagnostics, "AW result withheld after replacement failure")?;
            return Ok(reply);
        }
        if !replaces
            && self.report_observer
            && self.on_error == "report"
            && output["failure_action"] == "report"
            && recoverable_provider_fault(&output)
        {
            writeln!(diagnostics, "AW observer failed; see the instance audit")?;
            return Ok(adapter.reply(false));
        }
        let withheld = unprojected_result(
            adapter_id,
            self.on_error,
            replaces,
            self.has_projection,
            &output,
        );
        let reply = response(
            adapter,
            event,
            self.on_error,
            output,
            adapter_id,
            native,
            diagnostics,
        )?;
        Ok(withheld.unwrap_or(reply))
    }
}

/// Adopt a native or Provider response using the selected Agent dialect.
pub fn response(
    adapter: &dyn Adapter,
    event: &str,
    on_error: &str,
    output: Value,
    adapter_id: &str,
    native: &Value,
    diagnostics: &mut dyn std::io::Write,
) -> Result<HookOutput> {
    if let Some(input) = output.get("input_replacement").cloned() {
        let mut output = output;
        output
            .as_object_mut()
            .ok_or("invalid step response")?
            .remove("input_replacement");
        let response = response(
            adapter,
            event,
            on_error,
            output,
            adapter_id,
            native,
            diagnostics,
        )?;
        return crate::input::reply(adapter_id, event, response, input);
    }
    if !(matches!(on_error, "report" | "block")
        || (event == "tool.after" && on_error == "withhold_result"))
    {
        return Err("invalid failure action".into());
    }
    if output["status"] != "ok" {
        // Recoverable native dispositions require a completed, audited Provider fault. Scope/RPC,
        // native directive, cancellation and cleanup errors remain failures.
        let provider_fault = recoverable_provider_fault(&output);
        if matches!(adapter_id, "pi" | "deepseek-harness" | "hermes" | "sdk")
            && provider_fault
            && event == "tool.after"
            && on_error == "withhold_result"
            && output["failure_action"] == on_error
        {
            return Ok(withheld_result());
        }
        if uses_receipt(event) && provider_fault && output["failure_action"] == on_error {
            writeln!(
                diagnostics,
                "AW {event} check failed; see the instance audit"
            )?;
            return Ok(adapter.reply(on_error == "block"));
        }
        if adapter_id == "codex" && provider_fault && output["failure_action"] == on_error {
            writeln!(
                diagnostics,
                "aw hook failed: see the instance audit for the Codex Provider fault"
            )?;
            if event == "tool.after" && on_error == "withhold_result" {
                return Ok(codex_withheld());
            }
            return Ok(adapter.reply(on_error == "block"));
        }
        let claude_fault = adapter_id == "claude-sdk" && provider_fault;
        if claude_fault
            && event == "tool.before"
            && on_error == "block"
            && output["failure_action"] == "block"
            && output["execution_failed"] == true
        {
            return Err(crate::Error::ProviderCheckFailed);
        }
        if claude_fault && event == "input.submit" && output["failure_action"] == on_error {
            writeln!(
                diagnostics,
                "aw input check failed; recorded in the instance audit"
            )?;
            return Ok(adapter.reply(on_error == "block"));
        }
        let sdk_fault = adapter_id == "sdk" && provider_fault;
        if (adapter_id == "pi" || claude_fault || sdk_fault)
            && on_error == "report"
            && output["failure_action"] == "report"
            && event == "tool.after"
        {
            let failure = output["failure"].as_str().unwrap_or("unknown");
            writeln!(
                diagnostics,
                "aw step failed ({failure}); recorded as report in the instance audit"
            )
            .and_then(|_| std::io::Write::flush(diagnostics))
            .ok();
            return Ok(adapter.reply(false));
        }
        return Err(STEP_FAILED.into());
    }
    if adapter_id == "hermes"
        && event == "tool.after"
        && on_error == "withhold_result"
        && native["tool_name"] == "tool_call"
    {
        // Hermes unwraps individual calls. A remaining connector batch exposes
        // one history entry and cannot prove per-tool result selection.
        return Ok(withheld_result());
    }
    if output["kind"] == "skipped" {
        if output["effects"] != serde_json::json!([])
            || output.get("native").is_some()
            || !output["failure"].is_null()
            || !output["failure_action"].is_null()
            || output["call"].get("process") != Some(&Value::Null)
        {
            return Err("invalid skipped step response".into());
        }
        return Ok(adapter.reply(false));
    }
    if output["kind"] == "native" {
        let stdout: Vec<u8> = serde_json::from_value(output["native"]["stdout"].clone())?;
        let stderr: Vec<u8> = serde_json::from_value(output["native"]["stderr"].clone())?;
        let code = output["native"]["exit_code"].as_i64();
        let signal = output["native"]["signal"].as_i64();
        let exit = match (code, signal) {
            (Some(code @ 0..=255), None) => Exit::Code(code as i32),
            (None, Some(signal @ 1..=64)) => Exit::Signal(signal as i32),
            _ => return Err("invalid native exit status".into()),
        };
        if event == "tool.before"
            && serde_json::from_slice::<Value>(&stdout).is_ok_and(|value| {
                value.get("aw_checked_input").is_some() || value.get("aw_updated_input").is_some()
            })
        {
            return Err("native callback cannot attest checked input".into());
        }
        if adapter_id == "hermes" && event == "tool.after" {
            if serde_json::from_slice::<Value>(&stdout).is_ok_and(|value| {
                value.get("aw_replacement").is_some() || value.get("aw_withheld").is_some()
            }) {
                return Err("native callback cannot attest a Hermes result directive".into());
            }
            // Hermes post observers have no native result mutation contract.
            return Ok(HookOutput {
                exit,
                stdout: b"{}".to_vec(),
                stderr,
            });
        }
        let sdk_before = matches!(adapter_id, "claude-sdk" | "qoder-sdk") && event == "tool.before";
        // Validate before success so fail-closed vetoes use the existing event closure.
        if sdk_before {
            diagnostics.write_all(&stderr)?;
            diagnostics.flush()?;
            if code == Some(2) {
                // Native exit 2 explicitly designates stderr as the blocking reason.
                let mut reply = adapter.reply(true);
                let reason = String::from_utf8_lossy(&stderr);
                if !reason.trim().is_empty() {
                    adapter::block_reason(adapter_id, &mut reply, reason.trim())?;
                }
                return Ok(reply);
            }
        }
        if sdk_before && code == Some(0) {
            let value: Value =
                serde_json::from_slice(if stdout.iter().all(u8::is_ascii_whitespace) {
                    b"{}"
                } else {
                    &stdout
                })?;
            let specific = &value["hookSpecificOutput"];
            if specific["hookEventName"] == "PreToolUse" && specific["permissionDecision"] == "deny"
            {
                if adapter_id == "claude-sdk"
                    && (specific
                        .get("permissionDecisionReason")
                        .is_some_and(|v| !v.is_string())
                        || specific
                            .get("additionalContext")
                            .is_some_and(|v| !v.is_string())
                        || specific.get("updatedInput").is_some_and(|v| !v.is_object()))
                {
                    return Err("invalid_native_response".into());
                }
                let mut reply = adapter.reply(true);
                if let Some(reason) = specific["permissionDecisionReason"]
                    .as_str()
                    .filter(|reason| !reason.is_empty())
                {
                    adapter::block_reason(adapter_id, &mut reply, reason)?;
                }
                return Ok(reply);
            }
            if value != serde_json::json!({}) {
                return Err("invalid_native_response".into());
            }
        }
        if matches!(adapter_id, "pi" | "deepseek-harness") {
            validate_native_block_directive(event, &exit, &stdout)?;
        }
        return Ok(HookOutput {
            exit,
            stdout,
            stderr: if sdk_before { Vec::new() } else { stderr },
        });
    }
    if output["kind"] != "provider" {
        return Err("invalid step response kind".into());
    }
    let effects = output["effects"]
        .as_array()
        .ok_or("missing Provider effects")?;
    if let Some(effect) = effects
        .iter()
        .find(|effect| effect["type"] == "replace_result")
    {
        // Observe effects already reached the journal and need no native action.
        if event != "tool.after"
            || effects
                .iter()
                .filter(|effect| effect["type"] == "replace_result")
                .count()
                != 1
        {
            return Err("invalid result replacement".into());
        }
        return super::projection::reply(
            adapter_id,
            native,
            effect["text"].as_str().ok_or("missing replacement text")?,
        );
    }
    if effects.iter().any(|effect| effect["type"] == "ask") {
        return Err("unresolved approval".into());
    }
    let blocked = effects.iter().any(|effect| effect["type"] == "block");
    if blocked {
        if !matches!(
            event,
            "permission.request"
                | "input.submit"
                | "tool.before"
                | "security.violation"
                | "model.before_request"
                | "turn.stop"
        ) {
            return Err("block requires an admitted blocking event".into());
        }
        let mut reply = adapter.reply(true);
        if let Some(text) = effects
            .iter()
            .find(|effect| effect["type"] == "block")
            .and_then(|effect| effect["text"].as_str())
        {
            super::adapter::block_reason(adapter_id, &mut reply, text)?;
        }
        return Ok(reply);
    }
    // Neutral output preserves the Agent's independent permission checks.
    Ok(adapter.reply(false))
}

// Validate raw native output before returning to the SDK so an invalid directive
// and a nonzero/signal exit share the same error action and early-close path.
fn validate_native_block_directive(event: &str, exit: &Exit, stdout: &[u8]) -> Result<()> {
    if !matches!(exit, Exit::Code(0)) {
        return Err("native block callback must exit zero".into());
    }
    let value: Value = if stdout.is_empty() {
        serde_json::json!({})
    } else {
        serde_json::from_slice(stdout)?
    };
    let object = value
        .as_object()
        .ok_or("native block directive must be an object")?;
    if object
        .keys()
        .any(|key| !matches!(key.as_str(), "block" | "reason"))
        || object.get("block").is_some_and(|value| !value.is_boolean())
        || object.get("reason").is_some_and(|value| !value.is_string())
        || (event == "tool.after" && value["block"] == true)
    {
        return Err("unsupported native block directive".into());
    }
    Ok(())
}

/// Recognize a native readiness degradation already covered by the admitted profile.
pub fn readiness_degraded(adapter: &str, reason: &str) -> bool {
    adapter == "openclaw" && reason == "result_middleware_unavailable"
}

#[cfg(test)]
mod tests;

#[cfg(test)]
mod strict_tests;

#[cfg(test)]
mod compact_tests {
    use super::pre_compact;
    use serde_json::json;

    #[test]
    fn command_attempts_have_distinct_ids_and_only_forward_metadata() {
        let input = br#"{"hook_event_name":"PreCompact","cwd":"/work","session_id":"s",
            "trigger":"auto","turn_id":"t","custom_instructions":"private",
            "transcript_path":"/private","compaction":{"id":"supplied"}}"#;
        let first = pre_compact(input).unwrap();
        let second = pre_compact(input).unwrap();
        let id = &first["compaction"]["id"];
        assert_ne!(id, &second["compaction"]["id"]);
        assert_eq!(
            first,
            json!({"hook_event_name":"PreCompact","cwd":"/work",
            "session_id":"s","turn_id":"t","compaction":{"id":id,"trigger":"automatic"}})
        );
    }
}
