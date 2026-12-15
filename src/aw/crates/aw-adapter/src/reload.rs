//! Stable bridge plans keep native scheduling and lifecycle interpretation in Adapters.

use crate::adapter::catalog::{profile, ReloadSelection};
use crate::{adapter, HookEvent, HookOutput, NativeContext, NativeExit, Result};
use aw_core::{
    admission::{AdapterCapabilities, AdmittedStep},
    routes::{GroupOrder, PreparedRoutes, RouteError, SkillCheck},
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;

#[cfg(test)]
mod tests;

/// Reserved callback route; cannot collide with a configured step identifier.
pub const DISPATCH: &str = "$aw.dispatch";

/// One dynamically admitted callback, retaining its own error action.
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Step {
    /// Configured step ID.
    pub id: String,
    /// Existing report/block failure policy.
    pub on_error: String,
    /// Result policy for native bridges that must handle local transport failures.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub result_policy: Option<ResultPolicy>,
}

/// Immutable selectors used when a native result cannot reach the normal Host checks.
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ResultPolicy {
    event_tools: Vec<String>,
    step_tools: Vec<String>,
    /// Whether a failed check leaves the model without a verified replacement.
    pub replaces_result: bool,
    /// Optional replacement faults preserve native output.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub best_effort: bool,
}

impl From<&AdmittedStep> for ResultPolicy {
    fn from(step: &AdmittedStep) -> Self {
        Self {
            event_tools: step.event_tools.clone(),
            step_tools: step.step_tools.clone(),
            replaces_result: step.execution.replaces_result(),
            best_effort: step.assurance.as_deref() == Some("best_effort"),
        }
    }
}

/// A streaming bridge needs selectors before it can release the first chunk.
pub fn selects_at_tool_start(adapter: &str) -> bool {
    profile(adapter).is_some_and(|p| p.reload_selection == ReloadSelection::ToolStart)
}

impl ResultPolicy {
    // The installed Hermes hook predates the nested reload wire format.
    pub(crate) fn write_flat(self, hook: &mut Value) {
        hook["event_tools"] = json!(self.event_tools);
        hook["step_tools"] = json!(self.step_tools);
        hook["replace_result"] = json!(self.replaces_result);
    }

    /// Only a known, unrelated tool can be excluded locally.
    pub fn selects(&self, adapter: &str, name: &str) -> bool {
        name.trim().is_empty()
            || name.len() > 512
            || (adapter == "hermes" && name == "tool_call")
            || aw_core::admission::matches_tool_selectors(
                &self.event_tools,
                &self.step_tools,
                Some(adapter),
                Some(name),
                Some(name),
            )
    }
}

/// Adapter-selected scheduling for one native event under an immutable policy.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Plan {
    /// All consumers accept a bounded argument projection for this result.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub optional_tool_input: bool,
    /// Shared event budget, independent of the native bridge's transport ceiling.
    pub budget_ms: u64,
    /// Groups execute in order; steps within a group execute concurrently.
    pub groups: Vec<Vec<Step>>,
    /// Whether native normalization must include the result projection.
    pub replacement: bool,
    /// Capture default metadata and configured observation without policy steps.
    pub observe: bool,
    /// Hermes source guard action for the active Skill checker, absent when disabled.
    #[serde(default)]
    pub skill_check: Option<String>,
    /// Deferred shadow selectors for tool events that still need an open callback.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub shadow: Option<Value>,
}

/// Check the reusable native entrypoint; runtime bridges verify its protocol.
pub fn supported(capabilities: &AdapterCapabilities) -> Result<()> {
    match (
        capabilities.adapter.as_str(),
        capabilities.entrypoint.as_str(),
    ) {
        ("qoder", "tui" | "print")
        | ("qwenpaw", "app")
        | ("qoder-sdk", "sdk-worker")
        | ("openclaw", "gateway")
        | ("hermes", "chat" | "gateway") => Ok(()),
        _ => Err("runtime policy updates require a verified native entrypoint".into()),
    }
}

/// Only the application SDK can use scopes alone to fence policy updates.
pub fn scope_reload_supported(adapter: &str) -> bool {
    adapter == crate::adapter::catalog::SDK.name
}

/// Check the ordinary resident adapters and standard Source profiles with immutable task snapshots.
pub fn resident_supported(capabilities: &AdapterCapabilities) -> Result<()> {
    crate::adapters::sdk_tools::resident_supported(capabilities)
}

/// Validate a replacement with the ordinary factory's native routing contract.
pub fn validate_resident(
    document: &Value,
    target: &str,
    capabilities: &AdapterCapabilities,
) -> Result<()> {
    resident_supported(capabilities)?;
    let config = aw_config::Validator::new()
        .map_err(|error| error.to_string())?
        .parse(&serde_json::to_vec(document)?)
        .map_err(|error| error.to_string())?;
    resident_candidate_routes(&config, target, capabilities).map(|_| ())
}

/// Compile an idle resident update before preparing its Providers.
pub fn resident_candidate_routes(
    config: &aw_config::Configuration,
    target: &str,
    capabilities: &AdapterCapabilities,
) -> Result<PreparedRoutes> {
    let steps = aw_core::admission::preflight(config, target, capabilities)
        .map_err(|error| error.to_string())?;
    scope_routes(config.as_value(), target, &steps, capabilities)
}

/// Compile an immutable task's [`PreparedRoutes`] without exposing Provider configuration.
pub fn scope_routes(
    document: &Value,
    target: &str,
    steps: &[AdmittedStep],
    capabilities: &AdapterCapabilities,
) -> Result<PreparedRoutes> {
    resident_supported(capabilities)?;
    if document["spec"]["agents"][target]["adapter"] != capabilities.adapter {
        return Err("resident policy adapter differs from its target".into());
    }
    if capabilities.events.values().flatten().any(|e| e == "ask") {
        let requirements = aw_config::requirements::project_document(document, target)
            .map_err(|error| error.to_string())?;
        adapter::select(&capabilities.adapter)?.validate_approval_scope(&requirements)?;
    }
    let mut routes =
        crate::adapters::sdk_tools::compile_resident_routes(document, steps, capabilities)?;
    routes
        .bind_approvals(document, target, capabilities)
        .map_err(|error| error.to_string())?;
    if capabilities.adapter == "codex" {
        crate::adapters::codex::bind_worker(&mut routes, document, target, steps)?;
    }
    Ok(routes)
}

/// Project an immutable task's routes without exposing Provider configuration.
pub fn scope_policy(
    document: &Value,
    target: &str,
    steps: &[AdmittedStep],
    capabilities: &AdapterCapabilities,
) -> Result<Value> {
    Ok(scope_routes(document, target, steps, capabilities)?.to_policy_value())
}

/// Validate native scheduling and budget constraints before Provider preparation.
pub fn validate(document: &Value, target: &str, capabilities: &AdapterCapabilities) -> Result<()> {
    supported(capabilities)?;
    let bytes = serde_json::to_vec(document)?;
    let config = aw_config::Validator::new()
        .map_err(|e| e.to_string())?
        .parse(&bytes)
        .map_err(|e| e.to_string())?;
    let steps =
        aw_core::admission::preflight(&config, target, capabilities).map_err(|e| e.to_string())?;
    if capabilities.adapter == "hermes"
        && capabilities.entrypoint == "gateway"
        && steps
            .iter()
            .any(|step| crate::adapters::sdk_tools::checks_skill_tool(step, "hermes", "skill_view"))
    {
        return Err("Hermes Gateway attachment does not support Skill checking".into());
    }
    if capabilities.adapter != "hermes"
        && steps
            .iter()
            .any(|step| crate::adapters::sdk_tools::checks_skill(step, &capabilities.adapter))
    {
        return Err("Skill checking requires ordinary resident mode".into());
    }
    if capabilities.adapter == "openclaw"
        && steps
            .iter()
            .any(|step| !matches!(step.event.as_str(), "tool.before" | "tool.after"))
    {
        return Err("native policy updates currently require tool events".into());
    }
    if capabilities.adapter == "hermes" && capabilities.entrypoint == "gateway" {
        for event in capabilities
            .events
            .keys()
            .filter(|event| crate::callback::lifecycle(event))
        {
            plan(document, target, &steps, event)?;
        }
    }
    for event in ["tool.before", "tool.after"] {
        plan(document, target, &steps, event)?;
    }
    if matches!(capabilities.adapter.as_str(), "qoder" | "hermes") {
        plan(document, target, &steps, "input.submit")?;
    }
    if capabilities.adapter == "qoder" {
        for event in ["session.start", "session.end"] {
            if capabilities.events.contains_key(event) {
                plan(document, target, &steps, event)?;
            }
        }
    }
    Ok(())
}

/// Build callback order using the same native rules as launch-time registration.
pub fn plan(document: &Value, target: &str, steps: &[AdmittedStep], event: &str) -> Result<Plan> {
    let adapter = document["spec"]["agents"][target]["adapter"]
        .as_str()
        .ok_or("missing adapter")?;
    if !matches!(event, "tool.before" | "tool.after")
        && !(event == "input.submit" && matches!(adapter, "qoder" | "hermes"))
        && !(adapter == "qoder" && matches!(event, "session.start" | "session.end"))
        && !(adapter == "hermes" && crate::callback::lifecycle(event))
    {
        return Err("unsupported native event".into());
    }
    if adapter == "hermes"
        && event == "input.submit"
        && steps.iter().any(|step| step.event == event)
    {
        crate::adapters::hermes::validate_reload_submission(document, target)?;
    }
    let order = match adapter {
        "qoder"
            if document["spec"]["agents"][target]["qoder"]["sequential"] == true
                || steps
                    .iter()
                    .any(|step| step.event == event && step.execution.replaces_result()) =>
        {
            GroupOrder::Sequential
        }
        "qoder" => GroupOrder::Parallel,
        "qoder-sdk" | "hermes" => GroupOrder::Sequential,
        "openclaw"
            if event == "tool.before"
                || steps
                    .iter()
                    .any(|step| step.event == event && step.execution.replaces_result()) =>
        {
            GroupOrder::Sequential
        }
        "openclaw" => GroupOrder::Parallel,
        "qwenpaw" if event == "tool.after" => GroupOrder::ReverseUnlessReplacement,
        "qwenpaw" => GroupOrder::Sequential,
        _ => return Err("unsupported runtime policy adapter".into()),
    };
    let maximum = if adapter == "openclaw" { 12000 } else { 55000 };
    let skill = if adapter == "hermes" {
        SkillCheck::Tool {
            source_id: "hermes",
            tool_name: "skill_view",
        }
    } else {
        SkillCheck::None
    };
    let scheduled = aw_core::routes::schedule_event(document, steps, event, maximum, order, skill)
        .map_err(|error| match error {
            RouteError::InvalidBudget => "invalid event budget".into(),
            RouteError::NonIntegralBudget => {
                "event budget must be an integer millisecond value".into()
            }
            RouteError::BudgetOutOfRange { .. } | RouteError::UnorderedReplacement => {
                format!("runtime policy requires 1..{maximum} ms budgets and ordered replacement")
            }
            RouteError::UnsupportedSkillCheck => error.to_string(),
        })?;
    let selection = profile(adapter).map_or(ReloadSelection::None, |p| p.reload_selection);
    let project_before = event == "tool.before" && selection == ReloadSelection::Step;
    let project_tools =
        (event == "tool.after" && selection != ReloadSelection::None) || project_before;
    let shadow = project_before
        .then(|| aw_core::routes::callback_steps(document, steps, event))
        .and_then(|chosen| {
            chosen
                .first()
                .and_then(|first| aw_core::routes::shadow_tools(document, steps, first))
        });
    Ok(Plan {
        optional_tool_input: aw_core::routes::optional_tool_input(document, steps, event),
        budget_ms: scheduled.budget_ms,
        groups: scheduled
            .groups
            .into_iter()
            .map(|group| {
                group
                    .into_iter()
                    .map(|step| Step {
                        result_policy: steps
                            .iter()
                            .find(|admitted| {
                                project_tools
                                    && admitted.event == event
                                    && admitted.step_id == step.id
                            })
                            .map(ResultPolicy::from),
                        id: step.id,
                        on_error: step.on_error,
                    })
                    .collect()
            })
            .collect(),
        replacement: scheduled.replacement,
        observe: matches!(event, "tool.before" | "tool.after")
            && (matches!(adapter, "qwenpaw" | "qoder-sdk")
                || adapter::observation_enabled(document, target)),
        skill_check: scheduled.skill_check,
        shadow,
    })
}

/// Register both stable events even if the initial policy is empty.
pub fn routes() -> BTreeMap<String, HookEvent> {
    ["tool.before", "tool.after"]
        .into_iter()
        .map(|event| {
            (
                event.into(),
                HookEvent {
                    budget_ms: 55000,
                    replacement_step: None,
                    steps: BTreeMap::from([(
                        DISPATCH.into(),
                        if event == "tool.before" {
                            "block"
                        } else {
                            "report"
                        }
                        .into(),
                    )]),
                },
            )
        })
        .collect()
}

/// Normalize only trustworthy Qoder lifecycle boundaries; Stop can request continuation.
///
/// The idle-prompt notification confirms return to native input. Stop, StopFailure
/// and model waits do not by themselves release request admission.
pub fn qoder_lifecycle(context: &NativeContext, native: &Value) -> Result<(&'static str, String)> {
    if native["cwd"].as_str() != context.cwd.to_str() {
        return Err("lifecycle cwd mismatch".into());
    }
    let session = native["session_id"]
        .as_str()
        .filter(|s| !s.is_empty() && s.len() <= 512)
        .ok_or("missing native session")?;
    let phase = match native["hook_event_name"].as_str() {
        Some("SessionStart") => return Ok(("ready", String::new())),
        Some("UserPromptSubmit") => "request_start",
        Some("SessionEnd") => "request_end",
        Some("Notification") if native["notification_type"] == "idle_prompt" => "request_end",
        Some("PostToolUseFailure" | "PermissionDenied") => {
            let call = native["tool_use_id"]
                .as_str()
                .filter(|s| !s.is_empty())
                .ok_or("missing tool identity")?;
            return Ok(("tool_end", tool_key(session, call)?));
        }
        _ => return Err("unsupported Qoder lifecycle boundary".into()),
    };
    Ok((phase, session.into()))
}

/// Unambiguous bounded native tool identity, shared by before and after callbacks.
pub fn tool_key(session: &str, call: &str) -> Result<String> {
    identity_pair(session, call)
}

/// Bounded identity for one session observation in the native bridge.
pub fn session_hook_key(event: &str, session: &str) -> Result<String> {
    identity_pair(event, session)
}

fn identity_pair(first: &str, second: &str) -> Result<String> {
    use sha2::{Digest, Sha256};
    Ok(format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&(first, second))?)
    ))
}

/// Native reservation selector used to bind an event to its admitted execution.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ExecutionClaim {
    /// One native session hook, independent of prompt and tool admission.
    SessionHook(String),
    /// Exact native request identity.
    Request(String),
    /// Exact native tool identity.
    Tool(String),
    /// A serial native loop whose callbacks do not expose its request identity.
    SerialRequest,
}

/// Select the native reservation corresponding to a normalized callback.
///
/// The runtime supplies the generation and verifies that the selected claim
/// remains active. A claim name alone does not authorize Provider execution.
///
/// # Errors
/// Reject unsupported native adapters and missing or inconsistent identities.
pub fn execution_claim(adapter: &str, entrypoint: &str, event: &Value) -> Result<ExecutionClaim> {
    let identity = |value: &Value| -> Result<String> {
        value
            .as_str()
            .filter(|value| !value.is_empty() && value.len() <= 512)
            .map(str::to_owned)
            .ok_or_else(|| "native execution requires bounded reservation identities".into())
    };
    match adapter {
        "openclaw" => {
            let native = &event["native"];
            let session = identity(&native["context"]["sessionId"])?;
            let context = &native["context"]["runId"];
            let run = &native["event"]["runId"];
            if !context.is_null() && !run.is_null() && context != run {
                return Err("native execution run identities disagree".into());
            }
            let run = identity(if context.is_null() { run } else { context })?;
            Ok(ExecutionClaim::Request(tool_key(&session, &run)?))
        }
        "qoder" => {
            let session = identity(&event["session_id"])?;
            if let Some(name @ ("session.start" | "session.end")) = event["name"].as_str() {
                Ok(ExecutionClaim::SessionHook(session_hook_key(
                    name, &session,
                )?))
            } else if event["name"] == "input.submit" {
                Ok(ExecutionClaim::Request(session))
            } else {
                let call = identity(&event["tool"]["call_id"])?;
                Ok(ExecutionClaim::Tool(tool_key(&session, &call)?))
            }
        }
        "hermes" if entrypoint == "gateway" => {
            Err("Hermes Gateway callbacks require a Scope".into())
        }
        // Hermes' admitted chat loop is serial; its private request UUID does
        // not appear in native tool callbacks. Ambiguity is rejected by runtime.
        "hermes" => Ok(ExecutionClaim::SerialRequest),
        _ => Err("native execution reservation is unsupported".into()),
    }
}

/// Combine dynamic Qoder replies using native veto precedence and JSON envelopes.
pub fn combine(adapter: &str, outputs: Vec<HookOutput>) -> Result<HookOutput> {
    let mut result = HookOutput {
        exit: NativeExit::Code(0),
        stdout: Vec::new(),
        stderr: Vec::new(),
    };
    let mut value = json!({});
    for output in outputs {
        result.stderr.extend(output.stderr);
        if matches!(output.exit, NativeExit::Code(2)) {
            if matches!(adapter, "qoder-sdk" | "openclaw" | "hermes")
                && !matches!(result.exit, NativeExit::Code(2))
            {
                // SDK denial reasons are JSON strings, not mergeable Hook objects.
                result.stdout = output.stdout.clone();
            }
            result.exit = NativeExit::Code(2);
        } else if !matches!(output.exit, NativeExit::Code(0))
            && matches!(result.exit, NativeExit::Code(0))
        {
            result.exit = output.exit;
        }
        if !output.stdout.iter().all(u8::is_ascii_whitespace) {
            // Tool hooks ignore plain-text stdout in both native dialects.
            if let Ok(next @ Value::Object(_)) = serde_json::from_slice::<Value>(&output.stdout) {
                merge(adapter, &mut value, next);
            }
        }
    }
    if matches!(result.exit, NativeExit::Code(2)) {
        if matches!(adapter, "qoder-sdk" | "hermes") {
            return Ok(result);
        }
        if adapter == "openclaw" {
            result.exit = NativeExit::Code(0);
            let mut denial = serde_json::from_slice::<Value>(&result.stdout)
                .ok()
                .filter(Value::is_object)
                .unwrap_or_else(|| json!({}));
            denial["block"] = json!(true);
            if denial["blockReason"]
                .as_str()
                .is_none_or(|reason| reason.trim().is_empty())
            {
                denial["blockReason"] = json!("Tool blocked by AW policy");
            }
            result.stdout = serde_json::to_vec(&denial)?;
            return Ok(result);
        }
        value = json!({});
    }
    if matches!(adapter, "qoder" | "hermes") || value != json!({}) {
        result.stdout = serde_json::to_vec(&value)?;
    }
    Ok(result)
}

/// Adopt each step's native exit and failure action before combining responses.
pub fn adopt_step(
    adapter: &str,
    event: &str,
    on_error: &str,
    mut output: HookOutput,
) -> Result<HookOutput> {
    if adapter == "openclaw"
        && event == "tool.before"
        && serde_json::from_slice::<Value>(&output.stdout).is_ok_and(|value| value["block"] == true)
    {
        output.exit = NativeExit::Code(2);
    }
    if adapter == "hermes" && event == "tool.before" {
        if let Ok(value) = serde_json::from_slice::<Value>(&output.stdout) {
            if value["action"] == "block" || value["decision"] == "block" {
                output.exit = NativeExit::Code(2);
            }
        }
    }
    let succeeded = matches!(output.exit, NativeExit::Code(0));
    if adapter == "hermes" && event == "tool.after" && !succeeded && on_error == "withhold_result" {
        output.exit = NativeExit::Code(0);
        output.stdout = br#"{"aw_withheld":true}"#.to_vec();
        return Ok(output);
    }
    let mut value = serde_json::from_slice::<Value>(&output.stdout).ok();
    if adapter == "qoder" && succeeded && event == "tool.before" {
        if let Some(value) = value.as_mut() {
            if let Some(decision) = qoder_decision(value).map(str::to_owned) {
                // Normalize each reply before merging: a nested permission
                // overrides its own legacy decision, not another hook's veto.
                let fields = value.as_object_mut().ok_or("invalid Qoder hook response")?;
                fields.remove("decision");
                let specific = fields
                    .entry("hookSpecificOutput")
                    .or_insert_with(|| json!({}))
                    .as_object_mut()
                    .ok_or("invalid Qoder hookSpecificOutput")?;
                specific.insert("hookEventName".into(), json!("PreToolUse"));
                specific.insert("permissionDecision".into(), json!(decision));
                output.stdout = serde_json::to_vec(value)?;
            }
        }
    }
    if adapter == "qwenpaw"
        && value.as_ref().is_some_and(|value| {
            matches!(value["action"].as_str(), Some("ask" | "approve"))
                || value["decision"] == "ask"
        })
    {
        return Err("unsupported native approval".into());
    }
    if !matches!(output.exit, NativeExit::Code(0))
        && !(matches!(event, "input.submit" | "tool.before")
            && matches!(output.exit, NativeExit::Code(2)))
    {
        // Qoder logs nonblocking exits. QwenPaw applies each wrapper's failure
        // policy; a report-only failure must not hide another step's veto/result.
        output.exit = NativeExit::Code(
            if matches!(adapter, "qwenpaw" | "qoder-sdk" | "openclaw" | "hermes")
                && matches!(event, "input.submit" | "tool.before")
                && on_error == "block"
            {
                2
            } else {
                0
            },
        );
        output.stdout.clear();
    }
    if adapter == "qoder"
        && succeeded
        && event == "tool.before"
        && value
            .as_ref()
            .is_some_and(|value| qoder_decision(value) == Some("deny"))
    {
        let reason = value.as_ref().and_then(|value| {
            value["hookSpecificOutput"]["permissionDecisionReason"]
                .as_str()
                .or(value["reason"].as_str())
        });
        if let Some(reason) = reason {
            output.stderr.extend_from_slice(reason.as_bytes());
        }
        output.exit = NativeExit::Code(2);
        output.stdout.clear();
    }
    Ok(output)
}

/// Recognize Qoder's exit-code and JSON vetoes when completing tool admission.
pub fn denied(output: &HookOutput) -> bool {
    matches!(output.exit, NativeExit::Code(2))
        || serde_json::from_slice::<Value>(&output.stdout)
            .is_ok_and(|value| qoder_decision(&value) == Some("deny") || value["continue"] == false)
}

fn qoder_decision(value: &Value) -> Option<&str> {
    match value["hookSpecificOutput"]["permissionDecision"]
        .as_str()
        .filter(|decision| matches!(*decision, "allow" | "deny" | "ask"))
        .or(value["decision"].as_str())?
    {
        "approve" => Some("allow"),
        "block" => Some("deny"),
        decision @ ("allow" | "deny" | "ask") => Some(decision),
        _ => None,
    }
}

fn merge(adapter: &str, value: &mut Value, next: Value) {
    match (value, next) {
        (Value::Object(value), Value::Object(next)) => {
            for (key, next) in next {
                if let Some(previous) = value.get_mut(&key) {
                    if matches!(key.as_str(), "decision" | "permissionDecision")
                        && (*previous == "deny" || next == "deny")
                    {
                        *previous = json!("deny");
                    } else if adapter == "qoder"
                        && matches!(key.as_str(), "decision" | "permissionDecision")
                        && (*previous == "ask" || next == "ask")
                    {
                        *previous = json!("ask");
                    } else if adapter == "qoder" && key == "additionalContext" {
                        if let (Value::String(first), Value::String(second)) = (&*previous, &next) {
                            *previous = json!(format!("{first}\n{second}"));
                        } else {
                            *previous = next;
                        }
                    } else if key == "continue" && (*previous == false || next == false) {
                        *previous = json!(false);
                    } else if matches!(
                        key.as_str(),
                        "updatedToolOutput" | "updatedMCPToolOutput" | "aw_replacement"
                    ) {
                        *previous = next;
                    } else {
                        merge(adapter, previous, next);
                    }
                } else {
                    value.insert(key, next);
                }
            }
        }
        (previous, next) => *previous = next,
    }
}
