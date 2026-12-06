//! Translate Goose's visible message blocks to ATIF without exposing hidden context.

use std::collections::HashMap;

use agentsight_atif::{
    Agent, AtifTrajectory, FinalMetrics, Metrics, Observation, ObservationResult, Step, StepSource,
    ToolCall, ATIF_SCHEMA_VERSION, EXTRA_IS_ERROR,
};
use anyhow::{bail, Context, Result};
use chrono::{DateTime, SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::Value;

use super::{Snapshot, SOURCE};

#[derive(Default, Deserialize)]
#[serde(rename_all = "camelCase")]
struct Metadata {
    user_visible: Option<bool>,
    #[serde(default)]
    turn_context: bool,
    usage: Option<Usage>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Usage {
    input_tokens: Option<i64>,
    output_tokens: Option<i64>,
    cache_read_tokens: Option<i64>,
    cost: Option<f64>,
}

#[derive(Deserialize)]
#[serde(
    tag = "type",
    rename_all = "camelCase",
    rename_all_fields = "camelCase"
)]
enum Block {
    Text {
        text: String,
    },
    Error {
        message: String,
    },
    ToolRequest {
        id: String,
        tool_call: ToolOutcome,
    },
    ToolResponse {
        id: String,
        tool_result: ToolOutcome,
    },
    #[serde(other)]
    Other,
}

#[derive(Deserialize)]
#[serde(tag = "status", rename_all = "camelCase")]
enum ToolOutcome {
    Success { value: Value },
    Error { error: String },
}

pub(super) fn convert(session_id: &str, snapshot: &Snapshot) -> Result<AtifTrajectory> {
    let model = snapshot
        .model_config
        .as_deref()
        .map(serde_json::from_str::<Value>)
        .transpose()
        .context("read Goose model config")?;
    let model_name = model
        .as_ref()
        .and_then(|value| value.get("model_name"))
        .and_then(Value::as_str)
        .map(str::to_owned);
    let mut steps: Vec<Step> = Vec::new();
    let mut request_steps = HashMap::new();
    for message in &snapshot.messages {
        let meta: Metadata = message
            .metadata
            .as_deref()
            .map(serde_json::from_str)
            .transpose()
            .context("read Goose message metadata")?
            .unwrap_or_default();
        if meta.user_visible == Some(false) || meta.turn_context {
            continue;
        }
        let source = match message.role.as_str() {
            "user" => StepSource::User,
            "assistant" => StepSource::Agent,
            other => bail!("unsupported Goose message role {other:?}"),
        };
        let timestamp = DateTime::<Utc>::from_timestamp(message.timestamp, 0)
            .context("invalid Goose message timestamp")?
            .to_rfc3339_opts(SecondsFormat::Secs, true);
        let content: Vec<Block> =
            serde_json::from_str(&message.content).context("read Goose message content")?;
        let mut texts = Vec::new();
        let mut calls = Vec::new();
        let mut unmatched = Vec::new();
        for block in content {
            match block {
                Block::Text { text } | Block::Error { message: text } => texts.push(text),
                Block::ToolRequest {
                    id,
                    tool_call: ToolOutcome::Success { value },
                } => {
                    let name = value
                        .get("name")
                        .and_then(Value::as_str)
                        .context("Goose tool request has no name")?;
                    request_steps.insert(id.clone(), steps.len());
                    calls.push(ToolCall {
                        tool_call_id: id,
                        function_name: name.to_owned(),
                        arguments: value.get("arguments").cloned().unwrap_or(Value::Null),
                        extra: None,
                    });
                }
                Block::ToolRequest {
                    id,
                    tool_call: failure @ ToolOutcome::Error { .. },
                }
                | Block::ToolResponse {
                    id,
                    tool_result: failure,
                } => {
                    let result = observation(&id, failure, &timestamp);
                    // Goose may compact the original request out of the history.
                    if let Some(request) = request_steps
                        .get(&id)
                        .and_then(|index| steps.get_mut(*index))
                    {
                        if let Some(call) = request
                            .tool_calls
                            .iter_mut()
                            .flatten()
                            .find(|call| call.tool_call_id == id)
                        {
                            call.extra.get_or_insert_with(HashMap::new).insert(
                                "result_timestamp".to_owned(),
                                Value::from(timestamp.as_str()),
                            );
                        }
                        request
                            .observation
                            .get_or_insert_with(|| Observation {
                                results: Vec::new(),
                            })
                            .results
                            .push(result);
                    } else {
                        unmatched.push(result);
                    }
                }
                Block::Other => {}
            }
        }
        let metrics = meta.usage.map(|usage| Metrics {
            prompt_tokens: unsigned(usage.input_tokens),
            completion_tokens: unsigned(usage.output_tokens),
            cached_tokens: unsigned(usage.cache_read_tokens),
            cost_usd: usage.cost,
            logprobs: None,
            completion_token_ids: None,
            prompt_token_ids: None,
            extra: None,
        });
        if texts.is_empty() && calls.is_empty() && unmatched.is_empty() && metrics.is_none() {
            continue;
        }
        let source = if texts.is_empty() && !unmatched.is_empty() {
            StepSource::Agent
        } else {
            source
        };
        steps.push(Step {
            step_id: steps.len() + 1,
            source,
            message: texts.join("\n"),
            timestamp: Some(timestamp),
            model_name: None,
            reasoning_effort: None,
            reasoning_content: None,
            tool_calls: (!calls.is_empty()).then_some(calls),
            observation: (!unmatched.is_empty()).then_some(Observation { results: unmatched }),
            metrics,
            extra: None,
            llm_call_count: None,
            is_copied_context: None,
        });
    }

    Ok(AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.to_owned(),
        agent: Agent {
            name: SOURCE.to_owned(),
            version: "unknown".to_owned(),
            model_name,
            tool_definitions: None,
            extra: None,
        },
        final_metrics: Some(FinalMetrics {
            total_prompt_tokens: unsigned(snapshot.input_tokens),
            total_completion_tokens: unsigned(snapshot.output_tokens),
            total_cached_tokens: None,
            total_cost_usd: None,
            total_steps: Some(steps.len()),
            extra: None,
        }),
        steps,
        session_id: Some(session_id.to_owned()),
        trajectory_id: None,
        notes: None,
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: None,
    })
}

fn observation(id: &str, outcome: ToolOutcome, timestamp: &str) -> ObservationResult {
    let (content, is_error) = match outcome {
        ToolOutcome::Success { value } => (
            value.get("content").cloned(),
            value.get("isError").and_then(Value::as_bool),
        ),
        ToolOutcome::Error { error } => (Some(Value::String(error)), Some(true)),
    };
    let mut extra = HashMap::from([("result_timestamp".to_owned(), Value::from(timestamp))]);
    if let Some(is_error) = is_error {
        extra.insert(EXTRA_IS_ERROR.to_owned(), Value::Bool(is_error));
    }
    ObservationResult {
        source_call_id: Some(id.to_owned()),
        content,
        subagent_trajectory_ref: None,
        extra: Some(extra),
    }
}

fn unsigned(count: Option<i64>) -> Option<u64> {
    count.and_then(|count| u64::try_from(count).ok())
}
