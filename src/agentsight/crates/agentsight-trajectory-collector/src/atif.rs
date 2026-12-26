//! Qoder/QoderWork JSONL → ATIF v1.7 converter.
//!
//! Ported from AgentOpt's `converters/claude_code.rs` (Claude Code, QoderWork
//! and Qoder share the same JSONL structure):
//!   - Events have a `type` field: `user`, `assistant`, `runtime-config`,
//!     `session_meta`, `progress`, `last-prompt`
//!   - Assistant messages have content blocks: `thinking`, `text`, `tool_use`
//!   - User messages may have content blocks: `text`, `tool_result`

use std::collections::{HashMap, HashSet};

use anyhow::Result;

use agentsight_atif::{
    resolve_call_id, Agent, AtifTrajectory, FinalMetrics, Metrics, Observation, ObservationResult,
    Step, StepSource, ToolCall, ATIF_SCHEMA_VERSION,
};

/// Event types to skip entirely.
pub(crate) const SKIP_TYPES: &[&str] =
    &["runtime-config", "session_meta", "progress", "last-prompt"];

/// Convert raw Qoder JSONL events into an ATIF v1.7 trajectory.
pub fn convert_qoder_events(
    events: &[serde_json::Value],
    agent_name: &str,
) -> Result<AtifTrajectory> {
    let (session_id, model_name, version) = extract_agent_info(events);

    let agent = Agent {
        name: agent_name.to_string(),
        version: version.unwrap_or_else(|| "unknown".into()),
        model_name,
        tool_definitions: None,
        extra: None,
    };

    let mut steps: Vec<Step> = Vec::new();
    let mut unmatched_tool_results = Vec::new();
    let mut step_id: usize = 0;
    let mut total_prompt_tokens: u64 = 0;
    let mut total_completion_tokens: u64 = 0;
    let mut total_cached_tokens: u64 = 0;

    let superseded_usage = if agent_name == "claude-code" {
        let mut owners: HashMap<(&str, Option<&str>), usize> = HashMap::new();
        events
            .iter()
            .enumerate()
            .filter_map(|(index, event)| superseded_claude_usage(&mut owners, event, index))
            .collect()
    } else {
        HashSet::new()
    };

    let mut i: usize = 0;
    while i < events.len() {
        let e = &events[i];
        let t = e.get("type").and_then(|v| v.as_str()).unwrap_or("");

        // Skip metadata events
        if SKIP_TYPES.contains(&t) {
            i += 1;
            continue;
        }

        // --- User message ---
        if t == "user" {
            let content = e
                .get("message")
                .and_then(|m| m.get("content"))
                .cloned()
                .unwrap_or(serde_json::Value::Null);

            let tool_results = extract_tool_results(&content);
            // A mixed event (tool_result + genuine text) is a user turn,
            // but the structured observation it carries must survive too.
            let mixed_event = !tool_results.is_empty() && has_text_block(&content);
            let result_ts = e.get("timestamp").and_then(|v| v.as_str());

            let unmatched =
                merge_tool_results_into_agent_steps(&mut steps, &tool_results, result_ts);
            // Partial transcripts can omit an issuing call. Preserve its
            // result as metadata without inventing a user turn or call owner.
            if !tool_results.is_empty() && !mixed_event {
                if let Some(observation) = observation_from_tool_results(&unmatched) {
                    unmatched_tool_results.push(
                        serde_json::json!({"timestamp": result_ts, "results": observation.results}),
                    );
                }
                i += 1;
                continue;
            }

            // Regular user message
            step_id += 1;
            let text = extract_text_from_content(&content);
            let observation = observation_from_tool_results(&unmatched);
            steps.push(Step {
                step_id,
                timestamp: e
                    .get("timestamp")
                    .and_then(|v| v.as_str())
                    .map(String::from),
                source: StepSource::User,
                message: text,
                model_name: None,
                reasoning_effort: None,
                reasoning_content: None,
                tool_calls: None,
                observation,
                metrics: None,
                extra: None,
                llm_call_count: None,
                is_copied_context: None,
                message_is_content_parts: false,
            });
            i += 1;
            continue;
        }

        // --- Assistant message ---
        if t == "assistant" {
            // Collect all consecutive assistant events (same LLM turn)
            let mut turn_events = vec![i];
            let mut j = i + 1;
            while j < events.len() {
                let ne = &events[j];
                let nt = ne.get("type").and_then(|v| v.as_str()).unwrap_or("");
                if nt == "assistant" {
                    turn_events.push(j);
                    j += 1;
                } else if SKIP_TYPES.contains(&nt) {
                    j += 1;
                } else {
                    break;
                }
            }

            // Merge turn events into a single step
            step_id += 1;
            let mut reasoning_parts: Vec<String> = Vec::new();
            let mut message_parts: Vec<String> = Vec::new();
            let mut tool_calls: Vec<ToolCall> = Vec::new();
            let step_timestamp = e
                .get("timestamp")
                .and_then(|v| v.as_str())
                .map(String::from);
            let mut step_model: Option<String> = None;
            let mut step_metrics: Option<Metrics> = None;
            let mut latest_activity = None;

            for index in turn_events {
                let te = &events[index];
                let msg = match te.get("message") {
                    Some(m) => m,
                    None => continue,
                };
                if let Some((time, raw)) = te
                    .get("timestamp")
                    .and_then(|value| value.as_str())
                    .and_then(|raw| {
                        chrono::DateTime::parse_from_rfc3339(raw)
                            .ok()
                            .map(|time| (time, raw))
                    })
                {
                    if latest_activity
                        .as_ref()
                        .is_none_or(|(previous, _)| time > *previous)
                    {
                        latest_activity = Some((time, raw));
                    }
                }
                if step_model.is_none() {
                    step_model = msg.get("model").and_then(|v| v.as_str()).map(String::from);
                }

                if let Some(usage) = msg
                    .get("usage")
                    .filter(|_| !superseded_usage.contains(&index))
                {
                    let pt = usage.get("input_tokens").and_then(|v| v.as_u64());
                    let ct = usage.get("output_tokens").and_then(|v| v.as_u64());
                    let cache_read = usage
                        .get("cache_read_input_tokens")
                        .and_then(|v| v.as_u64())
                        .unwrap_or(0);
                    let cache_creation = usage
                        .get("cache_creation_input_tokens")
                        .and_then(|v| v.as_u64())
                        .unwrap_or(0);
                    // Claude-style usage reports `input_tokens` EXCLUDING the
                    // cache portions; normalize to the OpenAI convention
                    // (prompt includes cached) so all sources display alike.
                    let pt = pt.map(|v| v + cache_read + cache_creation);
                    let cache = (cache_read > 0).then_some(cache_read);
                    if pt.is_some() || ct.is_some() {
                        let m = step_metrics.get_or_insert_with(|| Metrics {
                            prompt_tokens: Some(0),
                            completion_tokens: Some(0),
                            cached_tokens: Some(0),
                            cost_usd: None,
                            logprobs: None,
                            completion_token_ids: None,
                            prompt_token_ids: None,
                            extra: None,
                        });
                        if let Some(v) = pt {
                            *m.prompt_tokens.get_or_insert(0) += v;
                        }
                        if let Some(v) = ct {
                            *m.completion_tokens.get_or_insert(0) += v;
                        }
                        if let Some(v) = cache {
                            *m.cached_tokens.get_or_insert(0) += v;
                        }
                    }
                }

                // Process content blocks
                let content_blocks = match msg.get("content") {
                    Some(serde_json::Value::Array(arr)) => arr,
                    Some(serde_json::Value::String(text)) => {
                        if !text.is_empty() {
                            message_parts.push(text.clone());
                        }
                        continue;
                    }
                    _ => continue,
                };
                for block in content_blocks {
                    let bt = block.get("type").and_then(|v| v.as_str()).unwrap_or("");
                    match bt {
                        "thinking" => {
                            let thinking_text = block
                                .get("thinking")
                                .or_else(|| block.get("text"))
                                .and_then(|v| v.as_str())
                                .unwrap_or("");
                            if !thinking_text.is_empty() {
                                reasoning_parts.push(thinking_text.to_string());
                            }
                        }
                        "text" => {
                            if let Some(text_val) = block.get("text").and_then(|v| v.as_str()) {
                                if !text_val.is_empty() {
                                    message_parts.push(text_val.to_string());
                                }
                            }
                        }
                        "tool_use" => {
                            let mut tool_input: serde_json::Value = block
                                .get("input")
                                .cloned()
                                .unwrap_or(serde_json::Value::Object(serde_json::Map::new()));
                            if let Some(s) = tool_input.as_str() {
                                tool_input = serde_json::from_str(s)
                                    .unwrap_or_else(|_| serde_json::json!({"raw": s}));
                            }
                            if !tool_input.is_object() {
                                tool_input = serde_json::json!({"value": tool_input});
                            }
                            tool_calls.push(ToolCall {
                                tool_call_id: block
                                    .get("id")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                                    .to_string(),
                                function_name: block
                                    .get("name")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                                    .to_string(),
                                arguments: tool_input,
                                extra: None,
                            });
                        }
                        _ => {}
                    }
                }
            }

            let reasoning = if reasoning_parts.is_empty() {
                None
            } else {
                Some(reasoning_parts.join("\n"))
            };
            let message = message_parts.join("\n");

            if let Some(ref m) = step_metrics {
                total_prompt_tokens += m.prompt_tokens.unwrap_or(0);
                total_completion_tokens += m.completion_tokens.unwrap_or(0);
                total_cached_tokens += m.cached_tokens.unwrap_or(0);
            }

            let extra = latest_activity
                .filter(|(_, raw)| Some(*raw) != step_timestamp.as_deref())
                .map(|(_, raw)| HashMap::from([("end_timestamp".into(), raw.into())]));
            steps.push(Step {
                step_id,
                timestamp: step_timestamp,
                source: StepSource::Agent,
                model_name: step_model,
                message,
                reasoning_effort: None,
                reasoning_content: reasoning,
                tool_calls: if tool_calls.is_empty() {
                    None
                } else {
                    Some(tool_calls.clone())
                },
                observation: None,
                metrics: step_metrics,
                extra,
                llm_call_count: None,
                is_copied_context: None,
                message_is_content_parts: false,
            });

            // Route every following user event through the same ownership and
            // replay handling, including result-only events after an assistant.
            i = j;
            continue;
        }

        // Unknown type, skip
        i += 1;
    }

    // Build final metrics
    let final_metrics = if total_prompt_tokens > 0 || total_completion_tokens > 0 {
        Some(FinalMetrics {
            total_prompt_tokens: Some(total_prompt_tokens),
            total_completion_tokens: Some(total_completion_tokens),
            total_cached_tokens: Some(total_cached_tokens),
            total_cost_usd: None,
            total_steps: Some(steps.len()),
            extra: None,
        })
    } else {
        None
    };

    Ok(AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.into(),
        session_id,
        agent,
        steps,
        trajectory_id: None,
        notes: None,
        final_metrics,
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: (!unmatched_tool_results.is_empty()).then(|| {
            HashMap::from([(
                "unmatched_tool_results".into(),
                serde_json::json!(unmatched_tool_results),
            )])
        }),
    })
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/// Record a valid Claude snapshot and return the index it replaces.
/// The batch collector borrows IDs, while the streaming reader owns them.
pub fn superseded_claude_usage<'a, S>(
    owners: &mut HashMap<(S, Option<S>), usize>,
    event: &'a serde_json::Value,
    index: usize,
) -> Option<usize>
where
    S: From<&'a str> + Eq + std::hash::Hash,
{
    if event["type"] != "assistant" {
        return None;
    }
    let message = &event["message"];
    let id = message["id"].as_str().filter(|id| !id.is_empty())?;
    let usage = &message["usage"];
    if usage["input_tokens"].as_u64().is_none() && usage["output_tokens"].as_u64().is_none() {
        return None;
    }
    let request = event["requestId"].as_str().filter(|id| !id.is_empty());
    owners.insert((id.into(), request.map(S::from)), index)
}

/// Extract `(session_id, model_name, version)` from the raw events.
fn extract_agent_info(
    events: &[serde_json::Value],
) -> (Option<String>, Option<String>, Option<String>) {
    let mut session_id: Option<String> = None;
    let mut model_name: Option<String> = None;
    let mut version: Option<String> = None;

    for e in events {
        let t = e.get("type").and_then(|v| v.as_str()).unwrap_or("");

        if t == "runtime-config" {
            if session_id.is_none() {
                session_id = e
                    .get("sessionId")
                    .and_then(|v| v.as_str())
                    .map(String::from);
            }
            if model_name.is_none() {
                model_name = e.get("model").and_then(|v| v.as_str()).map(String::from);
            }
        }
        if session_id.is_none() {
            session_id = e
                .get("sessionId")
                .and_then(|v| v.as_str())
                .map(String::from);
        }
        if version.is_none() {
            version = e.get("version").and_then(|v| v.as_str()).map(String::from);
        }
        if t == "assistant" && model_name.is_none() {
            if let Some(msg) = e.get("message") {
                model_name = msg.get("model").and_then(|v| v.as_str()).map(String::from);
            }
        }
    }

    (session_id, model_name, version)
}

/// Extract plain text from the various `content` shapes seen in JSONL events.
///
/// Handles:
///   - `String` → returned as-is
///   - `Array` of content blocks → concatenates `text`-type blocks
///   - Anything else → `""` or stringified form
///
/// `tool_result` blocks are deliberately skipped: the tool output belongs to
/// the owning agent step's observation (`extract_tool_results`), and folding
/// it into a user step's message would leak tool output into the
/// `first/last_user_message` previews, preference rules and LLM prompts that
/// read the message as the human's own words.
///
/// The ATIF `message` union (`String | Array<ContentPart>`) is the same shape
/// under another name, so the preview projection reuses this flattener and
/// accepts the documents the schema's typed readers already accept.
pub(crate) fn extract_text_from_content(content: &serde_json::Value) -> String {
    match content {
        serde_json::Value::String(s) => s.clone(),
        serde_json::Value::Array(blocks) => {
            let mut parts: Vec<&str> = Vec::new();
            for block in blocks {
                if let Some(obj) = block.as_object() {
                    if obj.get("type").and_then(|t| t.as_str()) == Some("text") {
                        if let Some(t) = obj.get("text").and_then(|v| v.as_str()) {
                            parts.push(t);
                        }
                    }
                }
            }
            parts.join("\n")
        }
        serde_json::Value::Null => String::new(),
        other => other.to_string(),
    }
}

/// Build an `Observation` from extracted `tool_result` blocks.
fn observation_from_tool_results(tool_results: &[ExtractedToolResult]) -> Option<Observation> {
    if tool_results.is_empty() {
        return None;
    }
    let results = tool_results
        .iter()
        .map(|tr| {
            let extra = tr.is_error.map(agentsight_atif::is_error_extra);
            ObservationResult {
                source_call_id: Some(tr.tool_use_id.clone()),
                content: Some(serde_json::Value::String(tr.content.clone())),
                subagent_trajectory_ref: None,
                extra,
            }
        })
        .collect();
    Some(Observation { results })
}

/// A tool_result block extracted from a user-message `content` array.
#[derive(Debug, Clone)]
struct ExtractedToolResult {
    tool_use_id: String,
    content: String,
    /// The outcome the block declared, if it declared one. `None` is *unknown*,
    /// not success: it preserves the text fallback for flag-less traces.
    is_error: Option<bool>,
}

/// Extract `tool_result` blocks from a user-message `content` array.
fn extract_tool_results(content: &serde_json::Value) -> Vec<ExtractedToolResult> {
    let blocks = match content.as_array() {
        Some(arr) => arr,
        None => return Vec::new(),
    };

    let mut results = Vec::new();
    for block in blocks {
        let obj = match block.as_object() {
            Some(o) => o,
            None => continue,
        };
        if obj.get("type").and_then(|t| t.as_str()) != Some("tool_result") {
            continue;
        }
        let tool_use_id = obj
            .get("tool_use_id")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();

        let rc = obj.get("content").unwrap_or(&serde_json::Value::Null);
        let content_str = match rc {
            serde_json::Value::String(s) => s.clone(),
            serde_json::Value::Array(subs) => {
                let text_parts: Vec<&str> = subs
                    .iter()
                    .filter_map(|sub| {
                        let so = sub.as_object()?;
                        if so.get("type").and_then(|t| t.as_str()) == Some("text") {
                            so.get("text").and_then(|v| v.as_str())
                        } else {
                            None
                        }
                    })
                    .collect();
                text_parts.join("\n")
            }
            // An explicit null is "the producer recorded no output", not the
            // four-character string "null": stringifying it here hands every
            // consumer of the observation a result the tool never produced.
            serde_json::Value::Null => String::new(),
            other => other.to_string(),
        };

        // The block itself carries `is_error` for the Claude/Qoder envelope, but
        // an MCP result is often a JSON-encoded object under `content` — the
        // shape the eBPF-side converter and the grader both look through. Read
        // it the same way so the same bytes get the same outcome.
        let is_error = agentsight_atif::declared_tool_failure(block).or_else(|| {
            serde_json::from_str::<serde_json::Value>(content_str.trim())
                .ok()
                .filter(serde_json::Value::is_object)
                .and_then(|envelope| agentsight_atif::declared_tool_failure(&envelope))
        });

        results.push(ExtractedToolResult {
            tool_use_id,
            content: content_str,
            is_error,
        });
    }
    results
}

/// Return `true` if a content array contains any non-blank `text`-type block.
pub(crate) fn has_text_block(content: &serde_json::Value) -> bool {
    content.as_array().is_some_and(|arr| {
        arr.iter().any(|b| {
            b.as_object().is_some_and(|o| {
                o.get("type").and_then(|t| t.as_str()) == Some("text")
                    && o.get("text")
                        .and_then(|v| v.as_str())
                        .is_some_and(|t| !t.trim().is_empty())
            })
        })
    })
}

/// Merge tool results into the observation of the agent step owning the calls.
///
/// Downstream analyzers pair a step's observations with that same step's calls,
/// so known results extend the owning agent step. Return unowned results for
/// the caller to keep on a mixed user step or in `extra["unmatched_tool_results"]`.
fn merge_tool_results_into_agent_steps(
    steps: &mut [Step],
    tool_results: &[ExtractedToolResult],
    timestamp: Option<&str>,
) -> Vec<ExtractedToolResult> {
    let mut unmatched = Vec::new();
    for tr in tool_results {
        let owner = resolve_call_id(
            &tr.tool_use_id,
            steps
                .iter()
                .filter(|step| step.source == StepSource::Agent)
                .flat_map(|step| step.tool_calls.iter().flatten())
                .map(|call| call.tool_call_id.as_str()),
        )
        .map(String::from);
        let Some(idx) = owner.as_ref().and_then(|id| {
            steps.iter().rposition(|step| {
                step.source == StepSource::Agent
                    && step
                        .tool_calls
                        .iter()
                        .flatten()
                        .any(|call| &call.tool_call_id == id)
            })
        }) else {
            // Mixed events retain replayed context on their user step;
            // result-only carriers preserve unowned results in
            // extra["unmatched_tool_results"].
            unmatched.push(tr.clone());
            continue;
        };

        let step = &mut steps[idx];
        if let Some(ts) = timestamp {
            if let Some(tcs) = step.tool_calls.as_mut() {
                for tc in tcs
                    .iter_mut()
                    .filter(|tc| Some(&tc.tool_call_id) == owner.as_ref())
                {
                    let mut extra = tc.extra.take().unwrap_or_default();
                    extra.insert(
                        "result_timestamp".into(),
                        serde_json::Value::String(ts.to_string()),
                    );
                    tc.extra = Some(extra);
                }
            }
        }

        let extra = tr.is_error.map(agentsight_atif::is_error_extra);
        let result = ObservationResult {
            source_call_id: owner,
            content: Some(serde_json::Value::String(tr.content.clone())),
            subagent_trajectory_ref: None,
            extra,
        };
        match step.observation.as_mut() {
            Some(obs) => obs.results.push(result),
            None => {
                step.observation = Some(Observation {
                    results: vec![result],
                })
            }
        }
    }
    unmatched
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::qoder::load_jsonl_events;

    fn fixture_events() -> Vec<serde_json::Value> {
        let content = concat!(
            "{\"type\":\"runtime-config\",\"sessionId\":\"abc-123\",\"model\":\"qwen-max\"}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:00Z\",\"message\":{\"role\":\"user\",\"content\":\"list files\"}}\n",
            "{\"type\":\"assistant\",\"timestamp\":\"2026-07-25T10:00:02Z\",\"message\":{\"role\":\"assistant\",\"model\":\"qwen-max\",\"usage\":{\"input_tokens\":100,\"output_tokens\":20},\"content\":[{\"type\":\"thinking\",\"thinking\":\"need ls\"},{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"bash\",\"input\":{\"cmd\":\"ls\"}}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:03Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t1\",\"content\":\"a.txt\"}]}}\n",
            "{\"type\":\"assistant\",\"timestamp\":\"2026-07-25T10:00:05Z\",\"message\":{\"role\":\"assistant\",\"model\":\"qwen-max\",\"usage\":{\"input_tokens\":150,\"output_tokens\":10},\"content\":[{\"type\":\"text\",\"text\":\"Only a.txt exists.\"}]}}\n",
        );
        load_jsonl_events(content)
    }

    #[test]
    fn test_convert_basic_flow() {
        let events = fixture_events();
        let traj = convert_qoder_events(&events, "qoder").unwrap();

        assert_eq!(traj.schema_version, ATIF_SCHEMA_VERSION);
        assert_eq!(traj.session_id.as_deref(), Some("abc-123"));
        assert_eq!(traj.agent.name, "qoder");
        assert_eq!(traj.agent.model_name.as_deref(), Some("qwen-max"));
        traj.validate_step_ids().unwrap();

        // user + agent(tool) + agent(final answer)
        assert_eq!(traj.steps.len(), 3);
        assert_eq!(traj.steps[0].source, StepSource::User);
        assert_eq!(traj.steps[0].message, "list files");

        let tool_step = &traj.steps[1];
        assert_eq!(tool_step.source, StepSource::Agent);
        assert_eq!(tool_step.reasoning_content.as_deref(), Some("need ls"));
        let tcs = tool_step.tool_calls.as_ref().unwrap();
        assert_eq!(tcs.len(), 1);
        assert_eq!(tcs[0].function_name, "bash");
        // tool_result attached as observation on the tool step
        let obs = tool_step.observation.as_ref().unwrap();
        assert_eq!(obs.results[0].source_call_id.as_deref(), Some("t1"));

        assert_eq!(traj.steps[2].message, "Only a.txt exists.");

        // Token totals aggregated into final_metrics
        let fm = traj.final_metrics.as_ref().unwrap();
        assert_eq!(fm.total_prompt_tokens, Some(250));
        assert_eq!(fm.total_completion_tokens, Some(30));
    }

    #[test]
    fn test_convert_error_tool_result_marks_extra() {
        let content = concat!(
            "{\"type\":\"assistant\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"tool_use\",\"id\":\"t9\",\"name\":\"bash\",\"input\":{}}]}}\n",
            "{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t9\",\"content\":\"boom\",\"is_error\":true}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();
        let obs = traj.steps[0].observation.as_ref().unwrap();
        let extra = obs.results[0].extra.as_ref().unwrap();
        assert_eq!(extra["is_error"], serde_json::Value::Bool(true));
    }

    #[test]
    fn test_convert_records_a_declared_success() {
        // `is_error: false` on a successful result whose output mentions a
        // missing path. Only the `true` polarity used to be carried, so this
        // result reached the grounding classifier flag-less and its free text
        // was read as a failure.
        let content = concat!(
            "{\"type\":\"assistant\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"tool_use\",\"id\":\"t9\",\"name\":\"bash\",\"input\":{}}]}}\n",
            "{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t9\",\"content\":\"grep: /root: No such file or directory\",\"is_error\":false}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();
        let obs = traj.steps[0].observation.as_ref().unwrap();
        assert_eq!(obs.results[0].is_error(), Some(false));
    }

    #[test]
    fn test_convert_records_an_encoded_envelope_outcome() {
        // An MCP result serialised as a JSON string under `content`: the
        // declared `isError: false` lives inside the envelope, not on the
        // block, and used to be dropped.
        let content = concat!(
            "{\"type\":\"assistant\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"tool_use\",\"id\":\"t9\",\"name\":\"mcp__fs\",\"input\":{}}]}}\n",
            "{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t9\",\"content\":\"{\\\"content\\\":\\\"cat: /root/x: No such file or directory\\\",\\\"isError\\\":false}\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();
        let obs = traj.steps[0].observation.as_ref().unwrap();
        assert_eq!(obs.results[0].is_error(), Some(false));
    }

    #[test]
    fn test_convert_normalizes_claude_cached_prompt_tokens() {
        // Claude usage excludes cache tokens from input_tokens; the converter
        // must fold them back so prompt >= cached always holds in the UI.
        let content = concat!(
            "{\"type\":\"assistant\",\"message\":{\"role\":\"assistant\",\"model\":\"claude\",",
            "\"usage\":{\"input_tokens\":3,\"cache_creation_input_tokens\":7000,\"cache_read_input_tokens\":19000,\"output_tokens\":452},",
            "\"content\":[{\"type\":\"text\",\"text\":\"hi\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "claude-code").unwrap();
        let m = traj.steps[0].metrics.as_ref().unwrap();
        assert_eq!(m.prompt_tokens, Some(3 + 7000 + 19000));
        assert_eq!(m.completion_tokens, Some(452));
        assert_eq!(m.cached_tokens, Some(19000));
    }

    #[test]
    fn test_convert_mixed_tool_result_and_text_keeps_user_turn() {
        // Claude-style transcripts can pack a tool_result and genuine user
        // text into one user event (the user sends a message while a tool
        // result is being replayed). The main loop classifies such an event as
        // a user turn, but the post-assistant result scan consumed it as a
        // pure result carrier, so the user's text never appeared in the
        // trajectory at all. Both orders must produce the same user step.
        let content = concat!(
            "{\"type\":\"assistant\",\"timestamp\":\"2026-07-25T10:00:02Z\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"bash\",\"input\":{}}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:03Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t1\",\"content\":\"a.txt\"},{\"type\":\"text\",\"text\":\"also update the docs\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();
        traj.validate_step_ids().unwrap();

        let user_step = traj
            .steps
            .iter()
            .find(|s| s.source == StepSource::User)
            .expect("mixed tool_result + text event must still yield a user step");
        assert!(
            user_step.message.contains("also update the docs"),
            "user text must be preserved, got {:?}",
            user_step.message
        );
    }

    #[test]
    fn test_convert_mixed_tool_result_after_assistant_keeps_observation_and_text() {
        // A user event carrying both a tool_result and genuine text is a
        // user turn (its text must survive), but the structured observation
        // of the matching tool call must not be lost either: attach it to
        // the previous assistant step exactly like a pure result carrier,
        // including the result_timestamp enrichment.
        let content = concat!(
            "{\"type\":\"assistant\",\"timestamp\":\"2026-07-25T10:00:02Z\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"bash\",\"input\":{}}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:03Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t1\",\"content\":\"a.txt\"},{\"type\":\"text\",\"text\":\"also update the docs\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();
        traj.validate_step_ids().unwrap();

        assert_eq!(traj.steps.len(), 2);
        let tool_step = &traj.steps[0];
        assert_eq!(tool_step.source, StepSource::Agent);
        let obs = tool_step
            .observation
            .as_ref()
            .expect("mixed event without a previous step keeps its observation");
        assert_eq!(obs.results.len(), 1);
        assert_eq!(obs.results[0].source_call_id.as_deref(), Some("t1"));
        assert_eq!(
            obs.results[0].content.as_ref(),
            Some(&serde_json::Value::String("a.txt".to_string()))
        );
        // result_timestamp enrichment reaches the matching tool call
        let tc = tool_step.tool_calls.as_ref().unwrap()[0].clone();
        assert_eq!(
            tc.extra.as_ref().unwrap().get("result_timestamp"),
            Some(&serde_json::Value::String(
                "2026-07-25T10:00:03Z".to_string()
            ))
        );

        let user_step = &traj.steps[1];
        assert_eq!(user_step.source, StepSource::User);
        assert!(user_step.message.contains("also update the docs"));
    }

    #[test]
    fn test_convert_results_after_mixed_event_merge_into_agent_step() {
        // The mixed event stops the post-assistant result scan, so both its
        // tool_result and the following result-only event reach the main loop.
        // They must land on the agent step that issued the calls (where
        // analyzers pair calls with results), merge with each other instead of
        // replacing, and never be attached to the user step.
        let content = concat!(
            "{\"type\":\"assistant\",\"timestamp\":\"2026-07-25T10:00:02Z\",\"message\":{\"role\":\"assistant\",\"content\":[",
            "{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"bash\",\"input\":{}},",
            "{\"type\":\"tool_use\",\"id\":\"t2\",\"name\":\"read\",\"input\":{}}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:03Z\",\"message\":{\"role\":\"user\",\"content\":[",
            "{\"type\":\"tool_result\",\"tool_use_id\":\"t1\",\"content\":\"a.txt\"},",
            "{\"type\":\"text\",\"text\":\"also update the docs\"}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:04Z\",\"message\":{\"role\":\"user\",\"content\":[",
            "{\"type\":\"tool_result\",\"tool_use_id\":\"t2\",\"content\":\"b.txt\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();
        traj.validate_step_ids().unwrap();

        // agent step + the user step yielded by the mixed event
        assert_eq!(traj.steps.len(), 2, "steps: {:#?}", traj.steps);

        let agent = traj
            .steps
            .iter()
            .find(|s| s.source == StepSource::Agent)
            .unwrap();
        let obs = agent
            .observation
            .as_ref()
            .expect("agent step must carry the tool results");
        let ids: Vec<&str> = obs
            .results
            .iter()
            .filter_map(|r| r.source_call_id.as_deref())
            .collect();
        assert!(
            ids.contains(&"t1"),
            "result from the mixed event must reach the agent step, got {ids:?}"
        );
        assert!(
            ids.contains(&"t2"),
            "result-only event must merge, not vanish, got {ids:?}"
        );
        assert_eq!(obs.results.len(), 2);

        let user = traj
            .steps
            .iter()
            .find(|s| s.source == StepSource::User)
            .unwrap();
        assert!(
            user.observation.is_none(),
            "tool results must not be attached to the user step, got {:?}",
            user.observation
        );
        assert!(user.message.contains("also update the docs"));
    }

    #[test]
    fn test_convert_late_tool_result_merges_into_its_calling_step() {
        // A result can arrive after a user interjection and a later assistant
        // reply. It still belongs to the earlier step that issued the call.
        let content = concat!(
            "{\"type\":\"assistant\",\"timestamp\":\"2026-07-25T10:00:01Z\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"bash\",\"input\":{}}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:02Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"text\",\"text\":\"actually, hold on\"}]}}\n",
            "{\"type\":\"assistant\",\"timestamp\":\"2026-07-25T10:00:03Z\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"text\",\"text\":\"sure, standing by\"}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:04Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t1\",\"content\":\"done\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();
        traj.validate_step_ids().unwrap();

        let calling_step = &traj.steps[0];
        assert_eq!(calling_step.source, StepSource::Agent);
        let observation = calling_step
            .observation
            .as_ref()
            .expect("late result must merge into the step that issued the call");
        assert_eq!(observation.results.len(), 1);
        assert_eq!(observation.results[0].source_call_id.as_deref(), Some("t1"));
        assert_eq!(
            observation.results[0].content.as_ref(),
            Some(&serde_json::Value::String("done".to_string()))
        );
        let tool_call = &calling_step.tool_calls.as_ref().unwrap()[0];
        assert_eq!(
            tool_call.extra.as_ref().unwrap().get("result_timestamp"),
            Some(&serde_json::Value::String(
                "2026-07-25T10:00:04Z".to_string()
            ))
        );

        assert_eq!(traj.steps[1].source, StepSource::User);
        assert_eq!(traj.steps[1].message, "actually, hold on");
        assert_eq!(traj.steps[2].source, StepSource::Agent);
        assert_eq!(traj.steps[2].message, "sure, standing by");
        assert!(traj.steps[2].observation.is_none());
    }

    #[test]
    fn test_convert_mixed_tool_result_without_assistant_keeps_observation_and_text() {
        // The same mixed event as the session's first event (replayed
        // context) has no previous step to attach to, so the observation
        // rides on the emitted user step itself.
        let content =
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:03Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t1\",\"content\":\"a.txt\"},{\"type\":\"text\",\"text\":\"also update the docs\"}]}}\n";
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();
        traj.validate_step_ids().unwrap();

        assert_eq!(traj.steps.len(), 1);
        let user_step = &traj.steps[0];
        assert_eq!(user_step.source, StepSource::User);
        assert!(user_step.message.contains("also update the docs"));
        let obs = user_step
            .observation
            .as_ref()
            .expect("first-event mixed user step carries its observation");
        assert_eq!(obs.results.len(), 1);
        assert_eq!(obs.results[0].source_call_id.as_deref(), Some("t1"));
    }

    #[test]
    fn mixed_event_user_message_carries_no_tool_output() {
        // A mixed user event packs a tool_result and genuine user text. The
        // tool output belongs to the agent's observation, not to the user's
        // message: downstream consumers (first/last_user_message previews,
        // preference rules, LLM prompts) read the message as the human's own
        // words, so it must equal the text block exactly.
        let content = concat!(
            "{\"type\":\"assistant\",\"timestamp\":\"2026-07-25T10:00:02Z\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"bash\",\"input\":{}}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:03Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t1\",\"content\":\"a.txt\"},{\"type\":\"text\",\"text\":\"also update the docs\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();

        let user_step = traj
            .steps
            .iter()
            .find(|s| s.source == StepSource::User)
            .expect("mixed event must still yield a user step");
        assert_eq!(
            user_step.message, "also update the docs",
            "tool output must not leak into the user message"
        );
    }

    #[test]
    fn test_convert_empty_events_yields_empty_steps() {
        let traj = convert_qoder_events(&[], "qoder").unwrap();
        assert!(traj.steps.is_empty());
        assert!(traj.final_metrics.is_none());
    }

    #[test]
    fn test_convert_null_tool_result_is_empty_not_the_text_null() {
        // An explicit null content is "the tool produced no output", not the
        // four-character string "null". Stringifying it fabricated a result
        // the tool never produced, which the analyzers then scanned as real
        // output.
        let content = concat!(
            "{\"type\":\"assistant\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"tool_use\",\"id\":\"t8\",\"name\":\"bash\",\"input\":{}}]}}\n",
            "{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t8\",\"content\":null}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();
        let obs = traj.steps[0]
            .observation
            .as_ref()
            .expect("the null result still attaches to its call");
        assert_eq!(obs.results[0].source_call_id.as_deref(), Some("t8"));
        assert_eq!(
            obs.results[0].content.as_ref(),
            Some(&serde_json::Value::String(String::new())),
            "a null tool result records no text"
        );
    }

    #[test]
    fn test_has_text_block_ignores_blank_missing_and_non_string_text() {
        assert!(!has_text_block(&serde_json::json!("plain string")));
        assert!(!has_text_block(&serde_json::json!(null)));
        assert!(!has_text_block(&serde_json::json!([])));
        assert!(!has_text_block(&serde_json::json!(["not-an-object", null])));
        assert!(!has_text_block(&serde_json::json!([
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
            {"type": "text"},
            {"type": "text", "text": null},
            {"type": "text", "text": 123},
            {"type": "text", "text": ""},
            {"type": "text", "text": "   \n\t\u{00a0}  "},
        ])));
        assert!(has_text_block(&serde_json::json!([
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
            {"type": "text", "text": "   "},
            {"type": "text", "text": "  keep going  "},
        ])));
    }

    #[test]
    fn test_convert_tool_result_with_blank_text_block_emits_no_user_step() {
        let content = concat!(
            "{\"type\":\"assistant\",\"timestamp\":\"2026-07-25T10:00:01Z\",\"message\":{\"role\":\"assistant\",\"content\":[",
            "{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"bash\",\"input\":{}},",
            "{\"type\":\"tool_use\",\"id\":\"t2\",\"name\":\"bash\",\"input\":{}},",
            "{\"type\":\"tool_use\",\"id\":\"t3\",\"name\":\"bash\",\"input\":{}},",
            "{\"type\":\"tool_use\",\"id\":\"t4\",\"name\":\"bash\",\"input\":{}},",
            "{\"type\":\"tool_use\",\"id\":\"t5\",\"name\":\"bash\",\"input\":{}}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:02Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t1\",\"content\":\"r1\"},{\"type\":\"text\",\"text\":\"\"}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:03Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t2\",\"content\":\"r2\"},{\"type\":\"text\",\"text\":\"   \\n\\t  \"}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:04Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t3\",\"content\":\"r3\"},{\"type\":\"text\"}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:05Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t4\",\"content\":\"r4\"},{\"type\":\"text\",\"text\":null}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:06Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t5\",\"content\":\"r5\"},{\"type\":\"text\",\"text\":42}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();
        traj.validate_step_ids().unwrap();

        assert_eq!(
            traj.steps.len(),
            1,
            "blank text blocks on tool_result carriers must not emit phantom user steps, got {:#?}",
            traj.steps
        );
        assert_eq!(traj.steps[0].source, StepSource::Agent);
        let obs = traj.steps[0]
            .observation
            .as_ref()
            .expect("all tool results must still attach to the owning agent step");
        assert_eq!(obs.results.len(), 5);
    }

    #[test]
    fn test_convert_unmatched_tool_result_with_blank_text_records_extra_not_user_step() {
        let content = "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:02Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t-orphan\",\"content\":\"orphan\"},{\"type\":\"text\",\"text\":\"   \"}]}}\n";
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();

        assert!(
            traj.steps.is_empty(),
            "orphan tool_result with blank text must not invent a user step, got {:#?}",
            traj.steps
        );
        let extra = traj
            .extra
            .as_ref()
            .expect("unmatched tool result must be preserved in extra");
        assert!(extra.contains_key("unmatched_tool_results"));
    }

    #[test]
    fn test_convert_tool_result_with_blank_and_non_blank_text_keeps_user_turn() {
        let content = concat!(
            "{\"type\":\"assistant\",\"timestamp\":\"2026-07-25T10:00:01Z\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"tool_use\",\"id\":\"t1\",\"name\":\"bash\",\"input\":{}}]}}\n",
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:02Z\",\"message\":{\"role\":\"user\",\"content\":[{\"type\":\"tool_result\",\"tool_use_id\":\"t1\",\"content\":\"ok\"},{\"type\":\"text\",\"text\":\"  \"},{\"type\":\"text\",\"text\":\"  also run tests  \"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_qoder_events(&events, "qoder").unwrap();
        traj.validate_step_ids().unwrap();

        assert_eq!(traj.steps.len(), 2);
        assert_eq!(traj.steps[0].source, StepSource::Agent);
        assert!(traj.steps[0].observation.is_some());
        assert_eq!(traj.steps[1].source, StepSource::User);
        assert!(traj.steps[1].message.contains("also run tests"));
    }
}
