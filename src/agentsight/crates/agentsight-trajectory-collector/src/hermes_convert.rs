//! Conversion from Hermes session rows to ATIF v1.7.

use std::collections::{hash_map::DefaultHasher, HashMap, HashSet};
use std::hash::{Hash, Hasher};

use agentsight_atif::{
    Agent, AtifTrajectory, FinalMetrics, Observation, ObservationResult, Step, StepSource,
    ToolCall, ATIF_SCHEMA_VERSION,
};
use chrono::{DateTime, SecondsFormat, Utc};
use serde_json::Value;
use sha2::{Digest, Sha256};

const CONTENT_JSON_PREFIX: &str = "\0json:";
const SOURCE: &str = "hermes";

#[derive(Debug)]
pub(crate) struct HermesSession {
    pub(crate) id: String,
    pub(crate) source: String,
    pub(crate) model: Option<String>,
    pub(crate) user_branch: bool,
    pub(crate) parent_session_id: Option<String>,
    pub(crate) cwd: Option<String>,
    pub(crate) started_at: f64,
    pub(crate) ended_at: Option<f64>,
    pub(crate) input_tokens: Option<i64>,
    pub(crate) output_tokens: Option<i64>,
    pub(crate) cache_read_tokens: Option<i64>,
    pub(crate) cache_write_tokens: Option<i64>,
    pub(crate) reasoning_tokens: Option<i64>,
    pub(crate) estimated_cost_usd: Option<f64>,
    pub(crate) actual_cost_usd: Option<f64>,
    pub(crate) api_call_count: Option<i64>,
}

#[derive(Debug)]
pub(crate) struct HermesMessage {
    pub(crate) id: i64,
    pub(crate) role: String,
    pub(crate) content: Option<String>,
    pub(crate) tool_call_id: Option<String>,
    pub(crate) tool_calls: Option<String>,
    pub(crate) tool_name: Option<String>,
    pub(crate) timestamp: Option<f64>,
    pub(crate) finish_reason: Option<String>,
    pub(crate) reasoning: Option<String>,
    pub(crate) reasoning_content: Option<String>,
}

/// 用域隔离和固定摘要算法生成采集标识，不暴露库的本地路径。
pub(crate) fn scoped_session_id(database_namespace: &str, original_id: &str) -> String {
    let mut digest = Sha256::new();
    digest.update(b"agentsight-hermes-session-v1\0");
    digest.update(database_namespace.as_bytes());
    digest.update(b"\0");
    digest.update(original_id.as_bytes());
    format!("hermes:{:x}", digest.finalize())
}

pub(crate) fn convert_session(
    database_namespace: &str,
    schema_version: Option<i64>,
    session: &HermesSession,
    messages: &[HermesMessage],
) -> AtifTrajectory {
    let mut steps = Vec::new();
    let mut generated_ids = HashSet::new();
    for message in messages {
        match message.role.as_str() {
            "tool" => attach_tool_result(&mut steps, message, &mut generated_ids),
            "user" | "system" | "assistant" => {
                steps.push(message_step(steps.len() + 1, message, &mut generated_ids));
            }
            _ => {}
        }
    }
    for (index, step) in steps.iter_mut().enumerate() {
        step.step_id = index + 1;
    }
    let total_steps = steps.len();

    let mut agent_extra = HashMap::new();
    if let Some(version) = schema_version {
        agent_extra.insert("hermes_state_schema_version".into(), Value::from(version));
    }
    let mut trajectory_extra = HashMap::new();
    trajectory_extra.insert(
        "hermes_source".into(),
        Value::String(session.source.clone()),
    );
    if let Some(cwd) = &session.cwd {
        trajectory_extra.insert("cwd".into(), Value::String(cwd.clone()));
    }
    trajectory_extra.insert(
        "hermes_session_id".into(),
        Value::String(session.id.clone()),
    );
    if let Some(parent) = parent_session_id(session) {
        trajectory_extra.insert(
            "hermes_parent_session_id".into(),
            Value::String(parent.to_string()),
        );
        if is_subagent(session) {
            trajectory_extra.insert(
                "parent_session_id".into(),
                Value::String(scoped_session_id(database_namespace, parent)),
            );
        }
    }

    AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.into(),
        agent: Agent {
            name: SOURCE.into(),
            version: "unknown".into(),
            model_name: session.model.clone(),
            tool_definitions: None,
            extra: (!agent_extra.is_empty()).then_some(agent_extra),
        },
        steps,
        session_id: Some(scoped_session_id(database_namespace, &session.id)),
        trajectory_id: None,
        notes: None,
        final_metrics: Some(final_metrics(session, total_steps)),
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: Some(trajectory_extra),
    }
}

fn message_step(
    step_id: usize,
    message: &HermesMessage,
    generated_ids: &mut HashSet<String>,
) -> Step {
    let source = match message.role.as_str() {
        "user" => StepSource::User,
        "system" => StepSource::System,
        _ => StepSource::Agent,
    };
    let mut extra = HashMap::new();
    extra.insert("hermes_message_id".into(), Value::from(message.id));
    if let Some(reason) = &message.finish_reason {
        extra.insert("finish_reason".into(), Value::String(reason.clone()));
    }
    Step {
        step_id,
        source,
        message: content_text(message.content.as_deref()),
        timestamp: message.timestamp.and_then(format_timestamp),
        model_name: None,
        reasoning_effort: None,
        reasoning_content: message
            .reasoning_content
            .clone()
            .or_else(|| message.reasoning.clone()),
        tool_calls: parse_tool_calls(message.tool_calls.as_deref(), message.id, generated_ids),
        observation: None,
        metrics: None,
        extra: Some(extra),
        llm_call_count: (message.role == "assistant").then_some(1),
        is_copied_context: None,
        message_is_content_parts: false,
    }
}

fn parse_tool_calls(
    raw: Option<&str>,
    message_id: i64,
    generated_ids: &mut HashSet<String>,
) -> Option<Vec<ToolCall>> {
    let value = raw.and_then(|raw| serde_json::from_str::<Value>(raw).ok())?;
    let values = value.as_array().cloned().unwrap_or_else(|| vec![value]);
    let calls = values
        .into_iter()
        .enumerate()
        .filter_map(|(index, call)| {
            let function = call.get("function").unwrap_or(&call);
            let name = function
                .get("name")
                .or_else(|| call.get("name"))
                .and_then(Value::as_str)?;
            let id = call
                .get("id")
                .or_else(|| call.get("tool_call_id"))
                .and_then(Value::as_str)
                .map(String::from)
                .unwrap_or_else(|| {
                    let id = format!("hermes-{message_id}-{index}");
                    generated_ids.insert(id.clone());
                    id
                });
            let arguments = function
                .get("arguments")
                .or_else(|| call.get("arguments"))
                .cloned()
                .map(parse_arguments)
                .unwrap_or(Value::Null);
            Some(ToolCall {
                tool_call_id: id,
                function_name: name.to_string(),
                arguments,
                extra: None,
            })
        })
        .collect::<Vec<_>>();
    (!calls.is_empty()).then_some(calls)
}

fn parse_arguments(value: Value) -> Value {
    match value {
        Value::String(text) => serde_json::from_str(&text).unwrap_or(Value::String(text)),
        other => other,
    }
}

fn attach_tool_result(
    steps: &mut Vec<Step>,
    message: &HermesMessage,
    generated_ids: &mut HashSet<String>,
) {
    let result_id = message.tool_call_id.clone();
    let target = result_call(steps, message, generated_ids);
    let mut result = ObservationResult {
        source_call_id: result_id.clone(),
        content: decode_content(message.content.as_deref()),
        subagent_trajectory_ref: None,
        extra: None,
    };
    if let Some((step_index, call_index)) = target {
        let step = &mut steps[step_index];
        if let Some(call) = step
            .tool_calls
            .as_mut()
            .and_then(|calls| calls.get_mut(call_index))
        {
            generated_ids.remove(&call.tool_call_id);
            if let Some(id) = result_id {
                call.tool_call_id = id;
            }
            result.source_call_id = Some(call.tool_call_id.clone());
            if let Some(timestamp) = message.timestamp.and_then(format_timestamp) {
                call.extra
                    .get_or_insert_with(HashMap::new)
                    .insert("result_timestamp".into(), Value::String(timestamp));
            }
        }
        step.observation
            .get_or_insert_with(|| Observation {
                results: Vec::new(),
            })
            .results
            .push(result);
        return;
    }

    steps.push(Step {
        step_id: steps.len() + 1,
        source: StepSource::Agent,
        message: String::new(),
        timestamp: message.timestamp.and_then(format_timestamp),
        model_name: None,
        reasoning_effort: None,
        reasoning_content: None,
        tool_calls: None,
        observation: Some(Observation {
            results: vec![result],
        }),
        metrics: None,
        extra: None,
        llm_call_count: None,
        is_copied_context: None,
        message_is_content_parts: false,
    });
}

fn result_call(
    steps: &[Step],
    message: &HermesMessage,
    generated_ids: &HashSet<String>,
) -> Option<(usize, usize)> {
    if let Some(id) = message.tool_call_id.as_deref() {
        for (step_index, step) in steps.iter().enumerate().rev() {
            if step.source != StepSource::Agent {
                continue;
            }
            if let Some(call_index) = step
                .tool_calls
                .as_ref()
                .and_then(|calls| calls.iter().position(|call| call.tool_call_id == id))
            {
                return Some((step_index, call_index));
            }
        }
    }
    let name = message.tool_name.as_deref()?;
    let mut candidate = None;
    for (step_index, step) in steps.iter().enumerate() {
        if step.source != StepSource::Agent {
            continue;
        }
        for (call_index, call) in step.tool_calls.as_deref().unwrap_or(&[]).iter().enumerate() {
            // A missing echo may identify one unresolved call by name. An
            // explicit, unmatched echo may only replace an ID we synthesized.
            if call.function_name != name
                || (message.tool_call_id.is_some() && !generated_ids.contains(&call.tool_call_id))
                || step.observation.as_ref().is_some_and(|observation| {
                    observation
                        .results
                        .iter()
                        .any(|result| result.source_call_id.as_deref() == Some(&call.tool_call_id))
                })
            {
                continue;
            }
            if candidate.is_some() {
                return None;
            }
            candidate = Some((step_index, call_index));
        }
    }
    candidate
}

fn decode_content(raw: Option<&str>) -> Option<Value> {
    let raw = raw?;
    if let Some(json) = raw.strip_prefix(CONTENT_JSON_PREFIX) {
        serde_json::from_str(json).ok()
    } else {
        Some(Value::String(raw.to_string()))
    }
}

fn content_text(raw: Option<&str>) -> String {
    match decode_content(raw) {
        Some(Value::String(text)) => text,
        Some(Value::Array(parts)) => parts
            .iter()
            .filter_map(|part| {
                part.get("text")
                    .or_else(|| part.get("content"))
                    .and_then(Value::as_str)
            })
            .collect::<Vec<_>>()
            .join("\n"),
        Some(value) => value.to_string(),
        None => String::new(),
    }
}

fn final_metrics(session: &HermesSession, total_steps: usize) -> FinalMetrics {
    let mut extra = HashMap::new();
    for (name, value) in [
        ("api_call_count", session.api_call_count),
        ("cache_write_tokens", session.cache_write_tokens),
        ("reasoning_tokens", session.reasoning_tokens),
    ] {
        if let Some(value) = value {
            extra.insert(name.into(), Value::from(value));
        }
    }
    let tokens = |value: Option<i64>| value.and_then(|n| u64::try_from(n).ok());
    FinalMetrics {
        total_prompt_tokens: tokens(session.input_tokens),
        total_completion_tokens: tokens(session.output_tokens),
        total_cached_tokens: tokens(session.cache_read_tokens),
        total_cost_usd: session.actual_cost_usd.or(session.estimated_cost_usd),
        total_steps: Some(total_steps),
        extra: (!extra.is_empty()).then_some(extra),
    }
}

fn format_timestamp(timestamp: f64) -> Option<String> {
    if !timestamp.is_finite() || timestamp < 0.0 {
        return None;
    }
    let seconds = timestamp.trunc() as i64;
    let nanos = ((timestamp.fract() * 1_000_000_000.0).round() as u32).min(999_999_999);
    DateTime::<Utc>::from_timestamp(seconds, nanos)
        .map(|value| value.to_rfc3339_opts(SecondsFormat::Millis, true))
}

pub(crate) fn timestamp_ns(timestamp: f64) -> i64 {
    if !timestamp.is_finite() || timestamp <= 0.0 {
        return 0;
    }
    let value = timestamp * 1_000_000_000.0;
    if value >= i64::MAX as f64 {
        i64::MAX
    } else {
        value.round() as i64
    }
}

fn parent_session_id(session: &HermesSession) -> Option<&str> {
    session
        .parent_session_id
        .as_deref()
        .map(str::trim)
        .filter(|id| !id.is_empty())
}

pub(crate) fn is_subagent(session: &HermesSession) -> bool {
    !session.user_branch && parent_session_id(session).is_some()
}

pub(crate) fn source_fingerprint(
    schema_version: Option<i64>,
    session: &HermesSession,
    messages: &[HermesMessage],
) -> i64 {
    let mut hasher = DefaultHasher::new();
    // Domain tag child sessions so legacy unchanged rows stored with
    // `is_subagent = 0` invalidate their scan state while main sessions keep
    // identical fingerprints.
    if session.user_branch {
        "hermes-branch-v1".hash(&mut hasher);
    } else if is_subagent(session) {
        "hermes-subagent-v1".hash(&mut hasher);
    }
    schema_version.hash(&mut hasher);
    session.id.hash(&mut hasher);
    session.source.hash(&mut hasher);
    session.model.hash(&mut hasher);
    session.parent_session_id.hash(&mut hasher);
    session.cwd.hash(&mut hasher);
    session.started_at.to_bits().hash(&mut hasher);
    let counters = [
        session.input_tokens,
        session.output_tokens,
        session.cache_read_tokens,
        session.cache_write_tokens,
        session.reasoning_tokens,
        session.api_call_count,
    ];
    // Keep existing scan fingerprints for fully populated sessions, including evicted ones.
    if counters.iter().any(Option::is_none) {
        counters.map(|counter| counter.is_some()).hash(&mut hasher);
    }
    for counter in counters.into_iter().flatten() {
        counter.hash(&mut hasher);
    }
    session
        .estimated_cost_usd
        .map(f64::to_bits)
        .hash(&mut hasher);
    session.actual_cost_usd.map(f64::to_bits).hash(&mut hasher);
    session.ended_at.map(f64::to_bits).hash(&mut hasher);
    for message in messages {
        message.id.hash(&mut hasher);
        message.role.hash(&mut hasher);
        message.content.hash(&mut hasher);
        message.tool_call_id.hash(&mut hasher);
        message.tool_calls.hash(&mut hasher);
        message.tool_name.hash(&mut hasher);
        message.timestamp.map(f64::to_bits).hash(&mut hasher);
        message.finish_reason.hash(&mut hasher);
        message.reasoning.hash(&mut hasher);
        message.reasoning_content.hash(&mut hasher);
    }
    (hasher.finish() & i64::MAX as u64) as i64
}
