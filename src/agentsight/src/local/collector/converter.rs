//! JSONL → ATIF converter
//!
//! Parses QoderWork/Qoder/Claude Code JSONL session files and converts them
//! to ATIF v1.7 documents for trajectory display. These agents share a common
//! JSONL format with event types: `runtime-config`, `user`, `assistant`.
//! Codex rollouts use a different envelope schema and are delegated to the
//! collector crate's Codex converter. Cline whole-document tasks and their
//! sibling UI streams use the corresponding path-aware Cline converter.
//!
//! Content blocks within messages:
//! - `assistant` content: `thinking`, `text`, `tool_use`
//! - `user` content: `text` (human input), `tool_result` (tool output)

use agentsight_atif::{
    ATIF_SCHEMA_VERSION, Agent, AtifTrajectory, FinalMetrics, Metrics, Observation,
    ObservationResult, Step, StepSource, ToolCall, declared_tool_failure, is_error_extra,
};
use serde_json::Value;
use std::collections::HashMap;
use std::path::Path;

pub fn convert_jsonl_to_atif(path: &Path) -> anyhow::Result<AtifTrajectory> {
    // Lossy decode: a session file torn mid-write by a killed agent can end
    // in the middle of a multi-byte character, and a strict `read_to_string`
    // would fail the whole conversion, dropping every complete record before
    // the tail. The torn tail becomes a malformed line the parser skips.
    let content = std::fs::read(path)
        .map_err(|e| anyhow::anyhow!("Failed to read {}: {}", path.display(), e))
        .map(|bytes| String::from_utf8_lossy(&bytes).into_owned())?;

    if let Some(result) = agentsight_trajectory_collector::cline::convert_task_file(path, &content)
    {
        return result;
    }
    let claude = path.components().any(|part| part.as_os_str() == ".claude");
    convert_content_with_source(&content, claude)
}

pub fn convert_jsonl_content_to_atif(content: &str) -> anyhow::Result<AtifTrajectory> {
    convert_content_with_source(content, false)
}

fn convert_content_with_source(content: &str, claude_path: bool) -> anyhow::Result<AtifTrajectory> {
    // Codex rollouts use a different envelope schema
    // (`{"timestamp","type","payload"}` records). The collector crate already
    // ships a converter for them, so delegate instead of emitting an empty
    // trajectory. The substrings mirror `is_codex_rollout`'s envelope types:
    // `response_item`/`turn_context` only occur in Codex files, while
    // `session_meta` also catches a rollout truncated before its first turn
    // (session_meta + user_message, listed by discovery but with no
    // turn_context/response_item records yet). Qoder transcripts carry a
    // bare `session_meta` line too, so `is_codex_rollout`'s payload-object
    // check keeps them on the Claude/Qoder path.
    let has_unicode_escape = content.contains("\\u");
    let mut loaded_jsonl = None;
    if has_unicode_escape
        || content.contains("response_item")
        || content.contains("turn_context")
        || content.contains("session_meta")
    {
        let events = loaded_jsonl.insert(
            agentsight_trajectory_collector::qoder::load_jsonl_events(content),
        );
        if agentsight_trajectory_collector::codex::is_codex_rollout(events) {
            return agentsight_trajectory_collector::codex::convert_codex_events(events, "codex");
        }
    }

    // Gemini CLI chats are an append-only record stream: a leading
    // `{sessionId, projectHash}` metadata record, `id`-keyed message records
    // and `$`-prefixed corrections. The substrings mirror `is_gemini_chat`'s
    // record markers, so foreign content stays on the Claude/Qoder path.
    if has_unicode_escape
        || content.contains("projectHash")
        || content.contains("$rewindTo")
        || content.contains("$patch")
        || content.contains("$set")
    {
        // A legacy document may contain individually parseable lines (for
        // example a scalar in an array). Recognize the whole document first.
        let doc_events;
        let events: &[Value] = if let Some(document) =
            agentsight_trajectory_collector::gemini::legacy_document(content)
        {
            doc_events = [document];
            &doc_events
        } else {
            loaded_jsonl.get_or_insert_with(|| {
                agentsight_trajectory_collector::qoder::load_jsonl_events(content)
            })
        };
        if agentsight_trajectory_collector::gemini::is_gemini_chat(events) {
            return agentsight_trajectory_collector::gemini::convert_gemini_events(
                events,
                "gemini-cli",
            );
        }
    }

    if has_unicode_escape
        || (content.contains("\"parentUuid\"")
            && (content.contains("\"parts\"") || content.contains("\"usageMetadata\"")))
    {
        use agentsight_trajectory_collector::qwen;
        let events = loaded_jsonl.get_or_insert_with(|| {
            agentsight_trajectory_collector::qoder::load_jsonl_events(content)
        });
        if qwen::is_qwen_chat(events) {
            return qwen::convert_qwen_events(events, "(default)");
        }
    }

    // Codex's shared loader already consumes its BOM; normalize only this path.
    let content = content.strip_prefix('\u{feff}').unwrap_or(content);

    let mut session_id = String::new();
    let mut model_name: Option<String> = None;
    let mut agent_version = String::new();
    let mut agent_name = String::new();
    let mut message_session_id = None;
    let mut message_version = None;
    let mut message_model = None;
    let mut steps: Vec<Step> = Vec::new();
    let mut unmatched_tool_results = Vec::new();
    let mut step_id: usize = 0;
    let mut events = content
        .lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok());
    // Runtime configuration is a header record. Reuse that parsed event in
    // the conversion loop instead of scanning headerless files twice.
    let first_event = events.next();
    let claude_snapshots = first_event
        .as_ref()
        .filter(|event| event.get("type").and_then(Value::as_str) == Some("runtime-config"))
        .and_then(|event| event.get("entrypoint").and_then(Value::as_str))
        .map(|entrypoint| entrypoint == "claude-code")
        .unwrap_or(claude_path);
    let mut usage_owners: HashMap<String, usize> = HashMap::new();

    for event in first_event.into_iter().chain(events) {
        let event_type = event.get("type").and_then(|t| t.as_str()).unwrap_or("");

        if matches!(event_type, "user" | "assistant") {
            if message_session_id.is_none() {
                message_session_id = event
                    .get("sessionId")
                    .and_then(Value::as_str)
                    .filter(|value| !value.is_empty())
                    .map(String::from);
            }
            if message_version.is_none() {
                message_version = event
                    .get("version")
                    .and_then(Value::as_str)
                    .filter(|value| !value.is_empty())
                    .map(String::from);
            }
            if event_type == "assistant" && message_model.is_none() {
                message_model = event
                    .pointer("/message/model")
                    .and_then(Value::as_str)
                    .filter(|value| !value.is_empty())
                    .map(String::from);
            }
        }

        match event_type {
            "runtime-config" => {
                if session_id.is_empty() {
                    session_id = event
                        .get("sessionId")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                }
                if model_name.is_none() {
                    model_name = event
                        .get("model")
                        .and_then(|v| v.as_str())
                        .map(String::from);
                }
                if agent_version.is_empty() {
                    agent_version = event
                        .get("version")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                }
                if agent_name.is_empty() {
                    agent_name = event
                        .get("entrypoint")
                        .and_then(|v| v.as_str())
                        .unwrap_or("agent")
                        .to_string();
                }
            }
            "session_meta" | "progress" | "last-prompt" => continue,
            "user" => {
                let timestamp = event
                    .get("timestamp")
                    .and_then(|v| v.as_str())
                    .map(String::from);
                let content_arr = event.pointer("/message/content").and_then(|c| c.as_array());

                if let Some(blocks) = content_arr {
                    // One user message can carry tool results and text at the
                    // same time (typing while a tool call is pending). Both
                    // belong to the trajectory: the results as observations on
                    // the agent step, the text as its own user step.
                    let unmatched = append_tool_results(&mut steps, blocks, timestamp.as_deref());

                    let mut message_text = String::new();
                    for block in blocks {
                        if block.get("type").and_then(|t| t.as_str()) == Some("text") {
                            let text = block.get("text").and_then(|t| t.as_str()).unwrap_or("");
                            if !text.is_empty() {
                                if !message_text.is_empty() {
                                    message_text.push('\n');
                                }
                                message_text.push_str(text);
                            }
                        }
                    }
                    if message_text.is_empty() && !unmatched.is_empty() {
                        unmatched_tool_results.push(
                            serde_json::json!({"timestamp": timestamp, "results": unmatched}),
                        );
                    } else if !message_text.is_empty() {
                        step_id += 1;
                        steps.push(Step {
                            step_id,
                            timestamp,
                            source: StepSource::User,
                            message: message_text,
                            model_name: None,
                            reasoning_effort: None,
                            reasoning_content: None,
                            tool_calls: None,
                            observation: (!unmatched.is_empty())
                                .then_some(Observation { results: unmatched }),
                            metrics: None,
                            extra: None,
                            llm_call_count: None,
                            is_copied_context: None,
                            message_is_content_parts: false,
                        });
                    }
                } else if let Some(content_str) =
                    event.pointer("/message/content").and_then(|c| c.as_str())
                {
                    step_id += 1;
                    steps.push(Step {
                        step_id,
                        timestamp,
                        source: StepSource::User,
                        message: content_str.to_string(),
                        model_name: None,
                        reasoning_effort: None,
                        reasoning_content: None,
                        tool_calls: None,
                        observation: None,
                        metrics: None,
                        extra: None,
                        llm_call_count: None,
                        is_copied_context: None,
                        message_is_content_parts: false,
                    });
                }
            }
            "assistant" => {
                let timestamp = event
                    .get("timestamp")
                    .and_then(|v| v.as_str())
                    .map(String::from);
                let step_model = event
                    .pointer("/message/model")
                    .and_then(|v| v.as_str())
                    .map(String::from)
                    .or_else(|| model_name.clone());

                let content = event.pointer("/message/content");
                let content_arr = content.and_then(Value::as_array);

                let mut message_text = String::new();
                let mut reasoning = String::new();
                let mut tool_calls: Vec<ToolCall> = Vec::new();

                if let Some(blocks) = content_arr {
                    for block in blocks {
                        let block_type = block.get("type").and_then(|t| t.as_str()).unwrap_or("");
                        match block_type {
                            "thinking" => {
                                let text =
                                    block.get("thinking").and_then(|t| t.as_str()).unwrap_or("");
                                if !text.is_empty() {
                                    if !reasoning.is_empty() {
                                        reasoning.push('\n');
                                    }
                                    reasoning.push_str(text);
                                }
                            }
                            "text" => {
                                let text = block.get("text").and_then(|t| t.as_str()).unwrap_or("");
                                if !text.is_empty() {
                                    if !message_text.is_empty() {
                                        message_text.push('\n');
                                    }
                                    message_text.push_str(text);
                                }
                            }
                            "tool_use" => {
                                let id = block
                                    .get("id")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                let name = block
                                    .get("name")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                let input = block.get("input").cloned().unwrap_or(Value::Null);
                                tool_calls.push(ToolCall {
                                    tool_call_id: id,
                                    function_name: name,
                                    arguments: input,
                                    extra: None,
                                });
                            }
                            _ => {}
                        }
                    }
                } else if let Some(text) = content.and_then(Value::as_str) {
                    message_text.push_str(text);
                }

                let usage = event.pointer("/message/usage");
                let counter = |key: &str| {
                    usage
                        .and_then(|value| value.get(key))
                        .and_then(Value::as_u64)
                };
                let prompt = counter("input_tokens").map(|value| {
                    value
                        .saturating_add(counter("cache_read_input_tokens").unwrap_or(0))
                        .saturating_add(counter("cache_creation_input_tokens").unwrap_or(0))
                });
                let completion = counter("output_tokens");
                let metrics = (prompt.is_some() || completion.is_some()).then(|| Metrics {
                    prompt_tokens: prompt,
                    completion_tokens: completion,
                    cached_tokens: counter("cache_read_input_tokens"),
                    cost_usd: None,
                    logprobs: None,
                    completion_token_ids: None,
                    prompt_token_ids: None,
                    extra: None,
                });
                // Split assistant blocks repeat cumulative usage for one API
                // message. Only a valid later snapshot supersedes its owner.
                if claude_snapshots
                    && metrics.is_some()
                    && let Some(id) = event
                        .pointer("/message/id")
                        .and_then(Value::as_str)
                        .filter(|id| !id.is_empty())
                    && let Some(previous) = usage_owners.insert(id.to_string(), steps.len())
                {
                    steps[previous].metrics = None;
                }

                step_id += 1;
                steps.push(Step {
                    step_id,
                    timestamp,
                    source: StepSource::Agent,
                    message: message_text,
                    model_name: step_model,
                    reasoning_effort: None,
                    reasoning_content: if reasoning.is_empty() {
                        None
                    } else {
                        Some(reasoning)
                    },
                    tool_calls: if tool_calls.is_empty() {
                        None
                    } else {
                        Some(tool_calls)
                    },
                    observation: None,
                    metrics,
                    extra: None,
                    llm_call_count: None,
                    is_copied_context: None,
                    message_is_content_parts: false,
                });
            }
            _ => {}
        }
    }

    // Claude Code records identity on messages without a runtime-config.
    // Explicit runtime metadata retains precedence even when it arrives later.
    if session_id.is_empty() {
        session_id = message_session_id.unwrap_or_default();
    }
    if agent_version.is_empty() {
        agent_version = message_version.unwrap_or_default();
    }
    if model_name.is_none() {
        model_name = message_model;
    }
    let total_steps = steps.len();

    let agent = Agent {
        name: if agent_name.is_empty() {
            "unknown".to_string()
        } else {
            agent_name
        },
        version: if agent_version.is_empty() {
            "0".to_string()
        } else {
            agent_version
        },
        model_name,
        tool_definitions: None,
        extra: None,
    };

    let sum = |select: fn(&Metrics) -> Option<u64>| {
        steps
            .iter()
            .filter_map(|step| step.metrics.as_ref().and_then(select))
            .fold(None, |sum: Option<u64>, value| {
                Some(sum.unwrap_or(0).saturating_add(value))
            })
    };
    let final_metrics = FinalMetrics {
        total_prompt_tokens: sum(|metrics| metrics.prompt_tokens),
        total_completion_tokens: sum(|metrics| metrics.completion_tokens),
        total_cached_tokens: sum(|metrics| metrics.cached_tokens),
        total_cost_usd: None,
        total_steps: Some(total_steps),
        extra: None,
    };

    Ok(AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.to_string(),
        session_id: Some(if session_id.is_empty() {
            "unknown".to_string()
        } else {
            session_id
        }),
        agent,
        steps,
        trajectory_id: None,
        notes: None,
        final_metrics: Some(final_metrics),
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

/// Flatten a `tool_result.content` payload into result text.
///
/// Claude Code/Qoder emit `content` as an array of `{"type":"text","text":…}`
/// blocks; mirror `agentsight-trajectory-collector`'s ATIF converter so the
/// local viewer keeps the same tool output the canonical collector records.
fn flatten_tool_result_content(content: &Value) -> String {
    match content {
        Value::String(text) => text.clone(),
        Value::Array(blocks) => {
            let text_parts: Vec<&str> = blocks
                .iter()
                .filter_map(|block| {
                    let obj = block.as_object()?;
                    if obj.get("type").and_then(|t| t.as_str()) == Some("text") {
                        obj.get("text").and_then(|v| v.as_str())
                    } else {
                        None
                    }
                })
                .collect();
            text_parts.join("\n")
        }
        other => other.to_string(),
    }
}

fn append_tool_results(
    steps: &mut [Step],
    blocks: &[Value],
    timestamp: Option<&str>,
) -> Vec<ObservationResult> {
    let mut unmatched = Vec::new();
    for block in blocks {
        let block_type = block.get("type").and_then(|t| t.as_str()).unwrap_or("");
        if block_type != "tool_result" {
            continue;
        }
        let source_call_id = block
            .get("tool_use_id")
            .and_then(|v| v.as_str())
            .map(String::from);
        let content = block
            .get("content")
            .map(flatten_tool_result_content)
            .unwrap_or_default();
        let extra = declared_tool_failure(block)
            .or_else(|| {
                serde_json::from_str::<Value>(content.trim())
                    .ok()
                    .filter(Value::is_object)
                    .and_then(|envelope| declared_tool_failure(&envelope))
            })
            .map(is_error_extra);
        let mut result = ObservationResult {
            source_call_id,
            content: Some(Value::String(content)),
            subagent_trajectory_ref: None,
            extra,
        };
        let Some(id) = result.source_call_id.as_deref().filter(|id| !id.is_empty()) else {
            unmatched.push(result);
            continue;
        };
        // Prefer the original ID across the whole history before considering
        // a unique provider echo; intervening assistant steps do not own it.
        let exact = steps.iter().rposition(|step| {
            step.source == StepSource::Agent
                && step
                    .tool_calls
                    .as_ref()
                    .is_some_and(|calls| calls.iter().any(|call| call.tool_call_id == id))
        });
        let owner = exact.or_else(|| {
            let mut matched_id: Option<&str> = None;
            let mut owner = None;
            for (index, step) in steps.iter().enumerate() {
                for call in step.tool_calls.iter().flatten() {
                    if agentsight_atif::same_call_id(&call.tool_call_id, id) {
                        if matched_id.is_some_and(|previous| previous != call.tool_call_id) {
                            return None;
                        }
                        matched_id = Some(&call.tool_call_id);
                        owner = Some(index);
                    }
                }
            }
            owner
        });
        let Some(step) = owner.map(|index| &mut steps[index]) else {
            unmatched.push(result);
            continue;
        };
        let source_call_id = agentsight_atif::resolve_call_id(
            id,
            step.tool_calls
                .iter()
                .flatten()
                .map(|call| call.tool_call_id.as_str()),
        )
        .map(str::to_string);
        if let Some(timestamp) = timestamp {
            for call in step.tool_calls.iter_mut().flatten() {
                if Some(&call.tool_call_id) == source_call_id.as_ref() {
                    call.extra.get_or_insert_with(HashMap::new).insert(
                        "result_timestamp".into(),
                        Value::String(timestamp.to_string()),
                    );
                }
            }
        }
        let observation = step.observation.get_or_insert_with(|| Observation {
            results: Vec::new(),
        });
        result.source_call_id = source_call_id;
        observation.results.push(result);
    }
    unmatched
}

#[cfg(test)]
mod tests {
    use super::*;
    use agentsight_atif::StepSource;

    fn rt_cfg(session_id: &str, model: &str, version: &str, entry: &str) -> String {
        serde_json::json!({
            "type": "runtime-config",
            "sessionId": session_id,
            "model": model,
            "version": version,
            "entrypoint": entry
        })
        .to_string()
    }

    #[test]
    fn test_runtime_config_extraction() {
        let content = format!(
            "{}\n{}\n",
            rt_cfg("sess-1", "gpt-4o", "1.2.3", "my-agent"),
            r#"{"type":"user","timestamp":"2026-01-01T00:00:00Z","message":{"content":[{"type":"text","text":"hello"}]}}"#
        );
        let traj = convert_jsonl_content_to_atif(&content).unwrap();
        assert_eq!(traj.session_id.as_deref(), Some("sess-1"));
        assert_eq!(traj.agent.name, "my-agent");
        assert_eq!(traj.agent.version, "1.2.3");
        assert_eq!(traj.agent.model_name.as_deref(), Some("gpt-4o"));
    }

    #[test]
    fn local_bom_keeps_the_first_user_record() {
        let content = concat!(
            "{\"type\":\"user\",\"sessionId\":\"marked-session\",\"message\":{\"content\":\"inspect the project\"}}\n",
            "{\"type\":\"assistant\",\"message\":{\"content\":[{\"type\":\"text\",\"text\":\"done\"}]}}\n",
        );
        for prefix in ["", "\u{feff}"] {
            let traj = convert_jsonl_content_to_atif(&format!("{prefix}{content}")).unwrap();
            assert_eq!(traj.steps.len(), 2);
            assert_eq!(traj.steps[0].source, StepSource::User);
            assert_eq!(traj.steps[0].message, "inspect the project");
            assert_eq!(traj.steps[1].source, StepSource::Agent);
        }
    }

    #[test]
    fn local_bom_keeps_runtime_config_metadata() {
        let content = format!(
            "{}\n{}\n",
            rt_cfg("marked-config", "gpt-4o", "1.2.3", "my-agent"),
            r#"{"type":"user","message":{"content":"hello"}}"#,
        );
        for prefix in ["", "\u{feff}"] {
            let traj = convert_jsonl_content_to_atif(&format!("{prefix}{content}")).unwrap();
            assert_eq!(traj.session_id.as_deref(), Some("marked-config"));
            assert_eq!(traj.agent.name, "my-agent");
            assert_eq!(traj.agent.version, "1.2.3");
            assert_eq!(traj.agent.model_name.as_deref(), Some("gpt-4o"));
            assert_eq!(traj.steps.len(), 1);
        }
    }

    #[test]
    fn local_bom_preserves_marks_outside_the_file_prefix() {
        let content = "{\"type\":\"user\",\"message\":{\"content\":\"left\u{feff}right\"}}\n";
        for prefix in ["", "\u{feff}"] {
            let traj = convert_jsonl_content_to_atif(&format!("{prefix}{content}")).unwrap();
            assert_eq!(traj.steps.len(), 1);
            assert_eq!(traj.steps[0].message, "left\u{feff}right");
        }
        for content in [
            format!("\u{feff}\u{feff}{content}"),
            format!("\n\u{feff}{content}"),
        ] {
            let traj = convert_jsonl_content_to_atif(&content).unwrap();
            assert!(
                traj.steps.is_empty(),
                "a mark outside the prefix remains data"
            );
        }
    }

    #[test]
    fn local_bom_codex_delegation_does_not_strip_twice() {
        let content = concat!(
            "{\"type\":\"session_meta\",\"payload\":{\"id\":\"marked-codex\",\"cli_version\":\"0.146.0\"}}\n",
            "{\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"user\",\"content\":[{\"type\":\"input_text\",\"text\":\"inspect the project\"}]}}\n",
        );
        for prefix in ["", "\u{feff}"] {
            let traj = convert_jsonl_content_to_atif(&format!("{prefix}{content}")).unwrap();
            assert_eq!(traj.session_id.as_deref(), Some("marked-codex"));
            assert_eq!(traj.agent.name, "codex");
            assert_eq!(traj.agent.version, "0.146.0");
            assert_eq!(traj.steps[0].message, "inspect the project");
        }
        // Codex's shared loader owns its BOM handling; stripping before
        // delegation would incorrectly accept a second leading mark.
        let traj = convert_jsonl_content_to_atif(&format!("\u{feff}\u{feff}{content}")).unwrap();
        assert_eq!(traj.session_id, None);
    }

    #[test]
    fn gemini_chat_delegates_to_gemini_converter() {
        // A Gemini chat record stream: id-keyed message records plus the
        // leading partial-metadata record. The Claude-style path would see no
        // `message`-wrapped events and emit zero steps.
        let content = concat!(
            "{\"sessionId\":\"g-1\",\"projectHash\":\"h\",\"startTime\":\"2026-08-03T09:00:00.000Z\"}\n",
            "{\"id\":\"m1\",\"timestamp\":\"2026-08-03T09:00:01.000Z\",\"type\":\"user\",\"content\":\"hi\"}\n",
            "{\"id\":\"m2\",\"timestamp\":\"2026-08-03T09:00:02.000Z\",\"type\":\"gemini\",\"content\":\"hello\"}\n",
        );
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.agent.name, "gemini-cli");
        assert_eq!(traj.session_id.as_deref(), Some("g-1"));
        assert_eq!(traj.steps.len(), 2);
        assert_eq!(traj.steps[0].source, StepSource::User);
        assert_eq!(traj.steps[0].message, "hi");
        assert_eq!(traj.steps[1].source, StepSource::Agent);
        assert_eq!(traj.steps[1].message, "hello");
    }

    #[test]
    fn legacy_gemini_document_delegates_to_gemini_converter() {
        // <= 0.38 wrote `JSON.stringify(conversation, null, 2)`: no line
        // parses as JSONL, so the viewer needs the whole-file fallback.
        let content = concat!(
            "{\n",
            "  \"sessionId\": \"g-legacy\",\n",
            "  \"projectHash\": \"h\",\n",
            "  \"messages\": [\n",
            "    {\n",
            "      \"id\": \"m1\",\n",
            "      \"timestamp\": \"2026-08-03T09:00:01.000Z\",\n",
            "      \"type\": \"user\",\n",
            "      \"content\": \"hi\"\n",
            "    },\n",
            "    {\n",
            "      \"id\": \"m2\",\n",
            "      \"timestamp\": \"2026-08-03T09:00:02.000Z\",\n",
            "      \"type\": \"gemini\",\n",
            "      \"content\": \"hello\"\n",
            "    }\n",
            "  ]\n",
            "}\n",
        );
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.agent.name, "gemini-cli");
        assert_eq!(traj.session_id.as_deref(), Some("g-legacy"));
        assert_eq!(traj.steps.len(), 2);
        assert_eq!(traj.steps[0].message, "hi");
        assert_eq!(traj.steps[1].message, "hello");
    }

    #[test]
    fn test_user_message_text_array() {
        let content = r#"{"type":"user","message":{"content":[{"type":"text","text":"first"},{"type":"text","text":"second"}]}}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.steps.len(), 1);
        assert_eq!(traj.steps[0].source, StepSource::User);
        assert_eq!(traj.steps[0].message, "first\nsecond");
    }

    #[test]
    fn test_user_message_text_string() {
        let content = r#"{"type":"user","message":{"content":"hello world"}}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.steps.len(), 1);
        assert_eq!(traj.steps[0].message, "hello world");
    }

    #[test]
    fn test_assistant_message_with_thinking_text_tool_use() {
        let content = r#"{"type":"assistant","timestamp":"2026-01-01T00:00:00Z","message":{"model":"claude-4","content":[{"type":"thinking","thinking":"reasoning here"},{"type":"text","text":"answer"},{"type":"tool_use","id":"call-1","name":"bash","input":{"cmd":"ls"}}]}}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.steps.len(), 1);
        let step = &traj.steps[0];
        assert_eq!(step.source, StepSource::Agent);
        assert_eq!(step.message, "answer");
        assert_eq!(step.reasoning_content.as_deref(), Some("reasoning here"));
        assert_eq!(step.model_name.as_deref(), Some("claude-4"));
        let calls = step.tool_calls.as_ref().unwrap();
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].tool_call_id, "call-1");
        assert_eq!(calls[0].function_name, "bash");
    }

    #[test]
    fn test_tool_result_appended_to_agent_step() {
        let content = r#"{"type":"assistant","message":{"model":"m","content":[{"type":"tool_use","id":"tc1","name":"ls","input":null}]}}
{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"tc1","content":"file.txt"}]}}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.steps.len(), 1);
        let obs = traj.steps[0].observation.as_ref().unwrap();
        assert_eq!(obs.results.len(), 1);
        assert_eq!(obs.results[0].source_call_id.as_deref(), Some("tc1"));
    }

    #[test]
    fn test_tool_result_array_content_and_error_flag() {
        // Claude Code/Qoder write `tool_result.content` as an array of text
        // blocks and mark failures with `is_error`. Both used to be dropped,
        // so tool output disappeared from collected trajectories and
        // downstream failure detection saw no error.
        let content = r#"{"type":"assistant","message":{"model":"m","content":[{"type":"tool_use","id":"tc1","name":"bash","input":{"cmd":"false"}}]}}
{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"tc1","is_error":true,"content":[{"type":"text","text":"command failed"},{"type":"text","text":"exit 1"}]}]}}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        let obs = traj.steps[0].observation.as_ref().unwrap();
        assert_eq!(obs.results.len(), 1);
        assert_eq!(
            obs.results[0].content,
            Some(Value::String("command failed\nexit 1".to_string())),
            "text blocks must be flattened into the result content"
        );
        assert_eq!(
            obs.results[0]
                .extra
                .as_ref()
                .and_then(|extra| extra.get(agentsight_atif::EXTRA_IS_ERROR)),
            Some(&Value::Bool(true)),
            "is_error must be carried in the result extra"
        );
    }

    #[test]
    fn test_tool_result_preserves_declared_outcomes() {
        let calls: Vec<Value> = (0..8)
            .map(|index| {
                serde_json::json!({
                    "type": "tool_use",
                    "id": format!("tc{index}"),
                    "name": "tool",
                    "input": null
                })
            })
            .collect();
        let results = serde_json::json!([
            {"type":"tool_result","tool_use_id":"tc0","is_error":false,"content":"No such file or directory"},
            {"type":"tool_result","tool_use_id":"tc1","isError":true,"content":"boom"},
            {"type":"tool_result","tool_use_id":"tc2","success":false,"content":"boom"},
            {"type":"tool_result","tool_use_id":"tc3","success":true,"status":"error","content":"boom"},
            {"type":"tool_result","tool_use_id":"tc4","content":serde_json::json!({"isError":false,"content":"ok"}).to_string()},
            {"type":"tool_result","tool_use_id":"tc5","content":serde_json::json!({"success":false,"content":"boom"}).to_string()},
            {"type":"tool_result","tool_use_id":"tc6","is_error":false,"content":serde_json::json!({"success":false}).to_string()},
            {"type":"tool_result","tool_use_id":"tc7","content":"error text without a declaration"}
        ]);
        let content = format!(
            "{}\n{}",
            serde_json::json!({"type":"assistant","message":{"model":"m","content":calls}}),
            serde_json::json!({"type":"user","message":{"content":results}}),
        );

        let traj = convert_jsonl_content_to_atif(&content).unwrap();
        let obs = traj.steps[0].observation.as_ref().unwrap();
        let outcomes: Vec<Option<bool>> =
            obs.results.iter().map(|result| result.is_error()).collect();
        assert_eq!(
            outcomes,
            [
                Some(false),
                Some(true),
                Some(true),
                Some(true),
                Some(false),
                Some(true),
                Some(false),
                None,
            ]
        );
    }

    #[test]
    fn test_tool_result_without_prior_agent_step() {
        let content = r#"{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"tc1","content":"result"}]}}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert!(traj.steps.is_empty());
        assert_eq!(
            traj.extra.as_ref().unwrap()["unmatched_tool_results"][0]["results"][0]["content"],
            "result"
        );
    }

    #[test]
    fn test_user_text_beside_tool_result_is_kept() {
        // A user can type while a tool call is pending; Claude Code then
        // records one message holding both the tool results and the text.
        let content = r#"{"type":"assistant","message":{"model":"m","content":[{"type":"tool_use","id":"tc1","name":"ls","input":null}]}}
{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"tc1","content":"file.txt"},{"type":"text","text":"keep going with plan B"}]}}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();

        let user_steps: Vec<_> = traj
            .steps
            .iter()
            .filter(|s| s.source == StepSource::User)
            .collect();
        assert_eq!(user_steps.len(), 1);
        assert_eq!(user_steps[0].message, "keep going with plan B");

        let obs = traj.steps[0].observation.as_ref().unwrap();
        assert_eq!(obs.results.len(), 1);
        assert_eq!(obs.results[0].source_call_id.as_deref(), Some("tc1"));
    }

    #[test]
    fn test_skipped_event_types() {
        let content = r#"{"type":"session_meta","foo":"bar"}
{"type":"progress","p":1}
{"type":"last-prompt","prompt":"hi"}
{"type":"unknown_type","data":{}}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.steps.len(), 0);
        assert_eq!(traj.agent.name, "unknown");
        assert_eq!(traj.agent.version, "0");
        assert_eq!(traj.session_id.as_deref(), Some("unknown"));
    }

    #[test]
    fn test_invalid_json_lines_skipped() {
        let content = "not json\n\n{}\n";
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.steps.len(), 0);
    }

    #[test]
    fn test_empty_content() {
        let traj = convert_jsonl_content_to_atif("").unwrap();
        assert_eq!(traj.steps.len(), 0);
        assert_eq!(traj.agent.name, "unknown");
    }

    #[test]
    fn test_final_metrics_total_steps() {
        let content = r#"{"type":"user","message":{"content":"hi"}}
{"type":"assistant","message":{"content":[{"type":"text","text":"bye"}]}}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.final_metrics.as_ref().unwrap().total_steps, Some(2));
    }

    #[test]
    fn test_assistant_string_content() {
        let content =
            r#"{"type":"assistant","message":{"model":"m","content":"plain text reply"}}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.steps.len(), 1);
        assert_eq!(traj.steps[0].message, "plain text reply");
        assert!(traj.steps[0].tool_calls.is_none());
        assert!(traj.steps[0].reasoning_content.is_none());
    }

    #[test]
    fn test_user_empty_text_not_added() {
        let content = r#"{"type":"user","message":{"content":[{"type":"text","text":""}]}}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.steps.len(), 0);
    }

    #[test]
    fn test_convert_jsonl_file() {
        let dir = std::env::temp_dir().join("agentsight_converter_test.jsonl");
        let content = r#"{"type":"user","message":{"content":"hello"}}"#;
        std::fs::write(&dir, content).unwrap();
        let traj = convert_jsonl_to_atif(&dir).unwrap();
        assert_eq!(traj.steps.len(), 1);
        let _ = std::fs::remove_file(&dir);
    }

    #[test]
    fn test_convert_jsonl_file_with_torn_utf8_tail() {
        let dir = std::env::temp_dir().join("agentsight_converter_torn_test.jsonl");
        let mut bytes = br#"{"type":"user","message":{"content":"hello"}}"#.to_vec();
        bytes.push(b'\n');
        // A killed agent's last write cut a multi-byte character in half.
        bytes.extend_from_slice(b"{\"type\":\"assistant\",\"message\":{\"content\":\"\xe4\xb8");
        std::fs::write(&dir, bytes).unwrap();
        let traj = convert_jsonl_to_atif(&dir).unwrap();
        assert_eq!(
            traj.steps.len(),
            1,
            "the complete record before the tail survives"
        );
        let _ = std::fs::remove_file(&dir);
    }

    #[test]
    fn test_runtime_config_defaults() {
        let content = r#"{"type":"runtime-config"}"#;
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.agent.name, "agent");
        assert_eq!(traj.agent.version, "0");
        assert!(traj.agent.model_name.is_none());
    }

    #[test]
    fn test_assistant_model_falls_back_to_runtime_config() {
        let content = format!(
            "{}\n{}",
            rt_cfg("s1", "gpt-4o", "1.0", "agent"),
            r#"{"type":"assistant","message":{"content":[{"type":"text","text":"hi"}]}}"#
        );
        let traj = convert_jsonl_content_to_atif(&content).unwrap();
        assert_eq!(traj.steps[0].model_name.as_deref(), Some("gpt-4o"));
    }

    #[test]
    fn test_codex_rollout_delegates_to_the_codex_converter() {
        // A Codex rollout is an envelope stream; the Claude-style loop would
        // return an empty trajectory with agent "unknown" for it.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:56:48.054Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"019fc70d\",\"cwd\":\"/Users/u/app\",\"cli_version\":\"0.146.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:52.360Z\",\"type\":\"turn_context\",\"payload\":{\"turn_id\":\"t-1\",\"model\":\"gpt-5.6-sol\",\"effort\":\"medium\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:52.374Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"list the files\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:58.000Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"function_call\",\"call_id\":\"call_1\",\"name\":\"exec\",\"arguments\":\"{\\\"cmd\\\":\\\"ls\\\"}\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:59.000Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"function_call_output\",\"call_id\":\"call_1\",\"output\":\"file-a\\n\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:57:00.153Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"done\"}]}}\n",
        );
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.session_id.as_deref(), Some("019fc70d"));
        assert_eq!(traj.agent.name, "codex");
        assert_eq!(traj.agent.version, "0.146.0");
        assert_eq!(traj.agent.model_name.as_deref(), Some("gpt-5.6-sol"));
        assert_eq!(traj.steps.len(), 2);
        assert_eq!(traj.steps[0].source, StepSource::User);
        assert_eq!(traj.steps[0].message, "list the files");
        let agent_step = &traj.steps[1];
        assert_eq!(agent_step.source, StepSource::Agent);
        assert_eq!(agent_step.message, "done");
        let calls = agent_step.tool_calls.as_ref().unwrap();
        assert_eq!(calls[0].function_name, "exec");
        let obs = agent_step.observation.as_ref().unwrap();
        assert_eq!(obs.results[0].source_call_id.as_deref(), Some("call_1"));
    }

    #[test]
    fn test_truncated_codex_rollout_still_delegates() {
        // A rollout killed before its first turn: `session_meta` plus the
        // user's message, no `turn_context`/`response_item` records yet. The
        // listing still shows the session (discovery keys on
        // event_msg/user_message), so the converter must delegate too, not
        // fall to the Claude loop and emit an empty trajectory.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:56:48.054Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"019fc70d\",\"cwd\":\"/Users/u/app\",\"cli_version\":\"0.146.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:52.374Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"list the files\"}}\n",
        );
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.agent.name, "codex");
        assert_eq!(traj.agent.version, "0.146.0");
        assert_eq!(traj.session_id.as_deref(), Some("019fc70d"));
        assert_eq!(traj.steps.len(), 1);
        assert_eq!(traj.steps[0].source, StepSource::User);
        assert_eq!(traj.steps[0].message, "list the files");
    }

    #[test]
    fn test_qoder_session_meta_does_not_trigger_codex_delegation() {
        // Qoder transcripts also carry a `session_meta` event; the Claude
        // path must keep handling them (no payload envelope → not Codex).
        let content = concat!(
            "{\"type\":\"session_meta\",\"foo\":\"bar\"}\n",
            "{\"type\":\"user\",\"message\":{\"content\":\"hello\"}}\n",
        );
        let traj = convert_jsonl_content_to_atif(content).unwrap();
        assert_eq!(traj.steps.len(), 1);
        assert_eq!(traj.steps[0].source, StepSource::User);
        assert_eq!(traj.steps[0].message, "hello");
        assert_eq!(traj.agent.name, "unknown");
    }

    #[test]
    fn escaped_codex_and_gemini_markers_route_to_specialized_converters() {
        let escaped_codex = concat!(
            "{\"t\\u0079pe\":\"sess\\u0069on_meta\",\"payload\":{\"sess\\u0069on_id\":\"codex-esc\",\"cli_version\":\"0.146.0\"}}\n",
            "{\"t\\u0079pe\":\"event_msg\",\"payload\":{\"t\\u0079pe\":\"us\\u0065r_message\",\"message\":\"escaped question\"}}\n",
        );
        let codex_traj = convert_jsonl_content_to_atif(escaped_codex).unwrap();
        assert_eq!(codex_traj.agent.name, "codex");
        assert_eq!(codex_traj.session_id.as_deref(), Some("codex-esc"));
        assert_eq!(codex_traj.steps.len(), 1);
        assert_eq!(codex_traj.steps[0].source, StepSource::User);
        assert_eq!(codex_traj.steps[0].message, "escaped question");

        let escaped_gemini = concat!(
            "{\"sessionId\":\"gem-esc\",\"project\\u0048ash\":\"h\"}\n",
            "{\"id\":\"m1\",\"timestamp\":\"2026-08-03T09:00:01.000Z\",\"t\\u0079pe\":\"us\\u0065r\",\"content\":\"escaped gemini\"}\n",
            "{\"id\":\"m2\",\"timestamp\":\"2026-08-03T09:00:02.000Z\",\"t\\u0079pe\":\"gemini\",\"content\":\"ok\"}\n",
        );
        let gemini_traj = convert_jsonl_content_to_atif(escaped_gemini).unwrap();
        assert_eq!(gemini_traj.agent.name, "gemini-cli");
        assert_eq!(gemini_traj.session_id.as_deref(), Some("gem-esc"));
        assert_eq!(gemini_traj.steps.len(), 2);
        assert_eq!(gemini_traj.steps[0].message, "escaped gemini");
        assert_eq!(gemini_traj.steps[1].message, "ok");
    }
}
