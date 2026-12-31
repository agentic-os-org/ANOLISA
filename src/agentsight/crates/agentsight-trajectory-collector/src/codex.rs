//! Codex CLI rollout JSONL → ATIF v1.7 converter.
//!
//! Codex stores sessions under `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`
//! (and `~/.codex/archived_sessions/`). Unlike the Claude-style schema, each
//! line is an envelope `{"timestamp","type","payload"}` where:
//!   - `session_meta`: session_id / cwd / cli_version / model_provider
//!   - `turn_context`: per-turn model + reasoning effort
//!   - `response_item`: payload.type ∈ `message` (role user/assistant/developer,
//!     content blocks `input_text`/`output_text`), `reasoning`,
//!     `custom_tool_call`/`function_call`/`local_shell_call` and their
//!     `*_output` counterparts, and hosted `web_search_call` actions
//!   - `event_msg`: payload.type ∈ `user_message` (the authoritative user
//!     input; the role=user `response_item` also carries injected context),
//!     `token_count`, `agent_message` (duplicate of assistant response_item),
//!     `item_completed` (`CommandExecution` items carry the exit verdict the
//!     `*_output` text does not spell out)

use std::collections::HashMap;

use anyhow::Result;

use agentsight_atif::{
    Agent, AtifTrajectory, FinalMetrics, Metrics, Observation, ObservationResult, Step, StepSource,
    ToolCall, ATIF_SCHEMA_VERSION, EXTRA_IS_ERROR,
};

/// Return `true` when the events look like a Codex rollout stream
/// (envelope records carrying a `payload` object).
pub fn is_codex_rollout(events: &[serde_json::Value]) -> bool {
    events.iter().any(|e| {
        matches!(
            e.get("type").and_then(|v| v.as_str()),
            Some("session_meta") | Some("response_item") | Some("turn_context")
        ) && e.get("payload").is_some_and(|p| p.is_object())
    })
}

/// Revisit rollouts cached before hosted web calls were collected.
/// Set the sign bit to distinguish raw sizes and keep the low bits intact
/// to distinguish v1's complemented sizes. The store checks mtime separately.
pub(crate) fn scan_fingerprint_v2(file_size: i64) -> i64 {
    file_size | i64::MIN
}

pub(crate) fn is_subagent(events: &[serde_json::Value]) -> bool {
    events.iter().any(|event| {
        if envelope_type(event) != "session_meta" {
            return false;
        }
        let source = &event["payload"]["source"];
        source == "subagent"
            || source
                .get("subagent")
                .is_some_and(|marker| !marker.is_null() && marker.as_bool() != Some(false))
    })
}

/// Accumulates one agent turn (reasoning + tool calls + assistant text)
/// before it is flushed into a single ATIF agent step.
#[derive(Default)]
struct AgentTurn<'event> {
    timestamp: Option<&'event str>,
    latest_activity: Option<(chrono::DateTime<chrono::FixedOffset>, &'event str)>,
    model: Option<String>,
    effort: Option<serde_json::Value>,
    reasoning: Vec<String>,
    messages: Vec<String>,
    tool_calls: Vec<ToolCall>,
    observations: Vec<ObservationResult>,
    metrics: Option<Metrics>,
}

/// Calls stay pending across user steering boundaries.
#[derive(Default)]
struct PendingCalls {
    /// Tool calls whose `*_output` has not arrived yet. Explicit item IDs
    /// identify concurrent owners; the single-call fallback supports older
    /// transcripts whose command-item IDs differ from their outer call ID.
    open_calls: Vec<String>,
    /// Whether one of those commands failed, keyed by the call it belongs to.
    command_failed: HashMap<String, bool>,
}

impl PendingCalls {
    /// Attribute one `CommandExecution` item to its explicitly identified call.
    ///
    /// Current Codex uses the call ID as the item's `id`. Older nested-command
    /// records can have a separate item ID; only a single open call makes that
    /// fallback unambiguous. Any failed command makes its owning call fail.
    fn record_command(&mut self, item: &serde_json::Value) {
        let call_id = item
            .get("id")
            .and_then(|value| value.as_str())
            .and_then(|id| self.open_calls.iter().find(|call| call.as_str() == id))
            .or_else(|| (self.open_calls.len() == 1).then(|| &self.open_calls[0]));
        let Some(call_id) = call_id else {
            return;
        };
        let failed = item
            .get("status")
            .and_then(|v| v.as_str())
            .is_some_and(|status| matches!(status, "failed" | "declined"))
            || item
                .get("exit_code")
                .and_then(|v| v.as_i64())
                .is_some_and(|code| code != 0);
        let entry = self.command_failed.entry(call_id.clone()).or_insert(false);
        *entry = *entry || failed;
    }

    /// Drop a call from the open stack once its output arrives; an output with
    /// no matching call leaves the stack untouched.
    fn close_call(&mut self, call_id: &str) {
        if let Some(pos) = self.open_calls.iter().rposition(|c| c == call_id) {
            self.open_calls.remove(pos);
        }
    }
}

impl AgentTurn<'_> {
    fn is_empty(&self) -> bool {
        self.reasoning.is_empty()
            && self.messages.is_empty()
            && self.tool_calls.is_empty()
            && self.observations.is_empty()
            && self.metrics.is_none()
    }

    fn into_step(self, step_id: usize) -> Step {
        // Equal instants retain the first spelling, so the opening event needs no extra.
        let extra = self
            .latest_activity
            .filter(|(_, raw)| Some(*raw) != self.timestamp)
            .map(|(_, raw)| HashMap::from([("end_timestamp".into(), raw.into())]));
        Step {
            step_id,
            timestamp: self.timestamp.map(String::from),
            source: StepSource::Agent,
            message: self.messages.join("\n"),
            model_name: self.model,
            reasoning_effort: self.effort,
            reasoning_content: if self.reasoning.is_empty() {
                None
            } else {
                Some(self.reasoning.join("\n"))
            },
            tool_calls: if self.tool_calls.is_empty() {
                None
            } else {
                Some(self.tool_calls)
            },
            observation: if self.observations.is_empty() {
                None
            } else {
                Some(Observation {
                    results: self.observations,
                })
            },
            metrics: self.metrics,
            extra,
            llm_call_count: None,
            is_copied_context: None,
            message_is_content_parts: false,
        }
    }
}

/// Convert Codex rollout events into an ATIF v1.7 trajectory.
pub fn convert_codex_events(
    events: &[serde_json::Value],
    agent_name: &str,
) -> Result<AtifTrajectory> {
    let mut session_id: Option<String> = None;
    let mut version: Option<String> = None;
    let mut agent_model: Option<String> = None;

    // Newer CLIs emit `event_msg/user_message` for the real user input; when
    // present, role=user response_items (which also carry injected
    // environment/AGENTS.md context) are skipped to avoid duplicates.
    let has_user_event_msg = has_user_message_event(events);

    let mut steps: Vec<Step> = Vec::new();
    let mut step_id: usize = 0;
    let mut turn: Option<AgentTurn> = None;
    let mut pending = PendingCalls::default();
    // Latest turn_context values, applied to the next agent turn.
    let mut current_model: Option<String> = None;
    let mut current_effort: Option<serde_json::Value> = None;
    let mut tracker = CodexUsageTracker::default();

    let flush = |turn: &mut Option<AgentTurn>, steps: &mut Vec<Step>, step_id: &mut usize| {
        if let Some(t) = turn.take() {
            if !t.is_empty() {
                *step_id += 1;
                steps.push(t.into_step(*step_id));
            }
        }
    };

    for (index, e) in events.iter().enumerate() {
        let ts = e.get("timestamp").and_then(|v| v.as_str());
        let payload = e.get("payload").unwrap_or(&serde_json::Value::Null);

        match envelope_type(e) {
            "session_meta" => {
                if session_id.is_none() {
                    session_id = payload
                        .get("session_id")
                        .or_else(|| payload.get("id"))
                        .and_then(|v| v.as_str())
                        .map(String::from);
                }
                if version.is_none() {
                    version = payload
                        .get("cli_version")
                        .and_then(|v| v.as_str())
                        .map(String::from);
                }
            }
            "turn_context" => {
                current_model = payload
                    .get("model")
                    .and_then(|v| v.as_str())
                    .map(String::from);
                current_effort = payload.get("effort").cloned().filter(|v| !v.is_null());
                if agent_model.is_none() {
                    agent_model = current_model.clone();
                }
            }
            "event_msg" => match payload_type(e) {
                "user_message" => {
                    flush(&mut turn, &mut steps, &mut step_id);
                    let text = payload
                        .get("message")
                        .and_then(|v| v.as_str())
                        .unwrap_or("");
                    // Like the role=user fallback, skip message-less
                    // events so no empty user step consumes a step id.
                    if !text.is_empty() {
                        step_id += 1;
                        steps.push(user_step(step_id, ts, text.to_string()));
                    }
                }
                "token_count" => {
                    if let Some((pt, ct, cache)) = tracker.observe(payload) {
                        let t = ensure_turn(&mut turn, ts, &current_model, &current_effort);
                        let m = t.metrics.get_or_insert_with(zero_metrics);
                        *m.prompt_tokens.get_or_insert(0) += pt;
                        *m.completion_tokens.get_or_insert(0) += ct;
                        *m.cached_tokens.get_or_insert(0) += cache;
                    }
                }
                "item_completed" => {
                    // A `CommandExecution` item carries the exit verdict the
                    // `*_output` text does not spell out; its ID identifies the
                    // issuing call even when several calls overlap.
                    let item = payload.get("item").unwrap_or(&serde_json::Value::Null);
                    if payload_type_str(item) == "CommandExecution" {
                        pending.record_command(item);
                    }
                }
                // `agent_message` duplicates the assistant response_item.
                _ => {}
            },
            "response_item" => match payload_type(e) {
                "message" => {
                    let role = payload.get("role").and_then(|v| v.as_str()).unwrap_or("");
                    match role {
                        "assistant" => {
                            let text = joined_text(payload.get("content"));
                            if !text.is_empty() {
                                let t = ensure_turn(&mut turn, ts, &current_model, &current_effort);
                                t.messages.push(text);
                            }
                        }
                        "user" if !has_user_event_msg => {
                            flush(&mut turn, &mut steps, &mut step_id);
                            let text = joined_text(payload.get("content"));
                            if !text.is_empty() {
                                step_id += 1;
                                steps.push(user_step(step_id, ts, text));
                            }
                        }
                        // developer/system prompts and injected user context
                        _ => {}
                    }
                }
                "reasoning" => {
                    // Only the plaintext summary is usable; encrypted_content
                    // cannot be decoded offline.
                    let summary = joined_text(payload.get("summary"));
                    if !summary.is_empty() {
                        let t = ensure_turn(&mut turn, ts, &current_model, &current_effort);
                        t.reasoning.push(summary);
                    }
                }
                "web_search_call" => {
                    // Hosted searches have no paired output. They must not participate
                    // in the pending-command fallback used for local executions.
                    let t = ensure_turn(&mut turn, ts, &current_model, &current_effort);
                    let mut extra = HashMap::new();
                    if let Some(timestamp) = ts {
                        extra.insert("start_timestamp".into(), timestamp.into());
                    }
                    if let Some(status) = payload["status"].as_str() {
                        extra.insert("status".into(), status.into());
                    }
                    t.tool_calls.push(ToolCall {
                        tool_call_id: payload["id"]
                            .as_str()
                            .filter(|id| !id.is_empty())
                            .map(String::from)
                            .unwrap_or_else(|| format!("web_search:{index}")),
                        function_name: "web_search".into(),
                        arguments: payload["action"]
                            .as_object()
                            .cloned()
                            .unwrap_or_default()
                            .into(),
                        extra: (!extra.is_empty()).then_some(extra),
                    });
                }
                "custom_tool_call" | "function_call" | "local_shell_call" => {
                    let t = ensure_turn(&mut turn, ts, &current_model, &current_effort);
                    let mut call = extract_tool_call(payload);
                    if let Some(timestamp) = ts {
                        call.extra.get_or_insert_with(HashMap::new).insert(
                            "start_timestamp".into(),
                            serde_json::Value::String(timestamp.into()),
                        );
                    }
                    pending.open_calls.push(call.tool_call_id.clone());
                    t.tool_calls.push(call);
                }
                "custom_tool_call_output" | "function_call_output" | "local_shell_call_output" => {
                    let call_id = payload
                        .get("call_id")
                        .or_else(|| payload.get("id"))
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                    let content = joined_output(payload.get("output"));
                    pending.close_call(&call_id);
                    let extra = pending.command_failed.remove(&call_id).map(|failed| {
                        HashMap::from([(
                            EXTRA_IS_ERROR.to_string(),
                            serde_json::Value::Bool(failed),
                        )])
                    });
                    let result = ObservationResult {
                        source_call_id: Some(call_id.clone()),
                        content: Some(serde_json::Value::String(content)),
                        subagent_trajectory_ref: None,
                        extra,
                    };
                    if let Some(timestamp) = ts {
                        // A user message can flush the issuing turn before the
                        // result arrives. Timing must follow the same owner.
                        let call = turn
                            .as_mut()
                            .and_then(|t| {
                                t.tool_calls.iter_mut().find(|c| c.tool_call_id == call_id)
                            })
                            .or_else(|| {
                                steps.iter_mut().rev().find_map(|step| {
                                    step.tool_calls
                                        .as_mut()?
                                        .iter_mut()
                                        .find(|c| c.tool_call_id == call_id)
                                })
                            });
                        if let Some(call) = call {
                            call.extra.get_or_insert_with(HashMap::new).insert(
                                "result_timestamp".into(),
                                serde_json::Value::String(timestamp.into()),
                            );
                        }
                    }
                    let current_owns_call = turn.as_ref().is_some_and(|t| {
                        t.tool_calls.iter().any(|call| call.tool_call_id == call_id)
                    });
                    let previous_owner = if current_owns_call {
                        None
                    } else {
                        steps.iter_mut().rev().find(|step| {
                            step.tool_calls.as_ref().is_some_and(|calls| {
                                calls.iter().any(|call| call.tool_call_id == call_id)
                            })
                        })
                    };
                    if let Some(owner) = previous_owner {
                        owner
                            .observation
                            .get_or_insert_with(|| Observation {
                                results: Vec::new(),
                            })
                            .results
                            .push(result);
                    } else {
                        // Unknown IDs retain the existing orphan-result behavior.
                        ensure_turn(&mut turn, ts, &current_model, &current_effort)
                            .observations
                            .push(result);
                    }
                }
                _ => {}
            },
            // world_state / compacted / unknown types
            _ => {}
        }
    }
    flush(&mut turn, &mut steps, &mut step_id);

    // Prefer the latest cumulative total plus its last-call-only tail;
    // without a cumulative snapshot, fall back to summing per-step metrics.
    let final_metrics = tracker
        .final_total()
        .or_else(|| sum_step_usage(&steps))
        .map(|(pt, ct, cache)| FinalMetrics {
            total_prompt_tokens: Some(pt),
            total_completion_tokens: Some(ct),
            total_cached_tokens: Some(cache),
            total_cost_usd: None,
            total_steps: Some(steps.len()),
            extra: None,
        });

    Ok(AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.into(),
        session_id,
        agent: Agent {
            name: agent_name.to_string(),
            version: version.unwrap_or_else(|| "unknown".into()),
            model_name: agent_model,
            tool_definitions: None,
            extra: None,
        },
        steps,
        trajectory_id: None,
        notes: None,
        final_metrics,
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: None,
    })
}

/// Codex-private session info destined for the ATIF `extra` field.
///
/// Mirrors `qoder::extract_private_metadata`: returns `cwd` (from
/// session_meta), message counts and `project`. The project name is derived
/// from the cwd basename because the flat sessions layout has no per-project
/// directories. Paths are assumed POSIX: the collector only runs on Linux
/// hosts and `cwd` is produced by the same machine.
pub fn extract_private_metadata(
    events: &[serde_json::Value],
    fallback_project: &str,
) -> HashMap<String, serde_json::Value> {
    let mut cwd: Option<String> = None;
    let mut user_count: u64 = 0;
    let mut assistant_count: u64 = 0;
    // `convert_codex_events` opens one agent turn per user boundary and flushes
    // it when it collected anything, and `AgentTurn::is_empty` counts five
    // kinds of content: assistant text, reasoning, tool calls, tool results and
    // token deltas. The count therefore advances once per such turn: counting
    // items made the metadata claim more turns than the trajectory it rides on,
    // and counting only text-bearing assistant items left a step of that
    // trajectory unclaimed (qoder's counter counts turns for the same reason).
    let mut in_assistant_turn = false;
    let mut boundary = 0usize;
    let mut call_boundaries = HashMap::new();

    // Same era detection as `convert_codex_events`: newer CLIs emit
    // `event_msg/user_message` for the real user input, and role=user
    // response_items then only carry injected context. Legacy rollouts
    // predate the event, so their user messages are the role=user
    // response_items the converter's fallback turns into steps.
    let has_user_event_msg = has_user_message_event(events);
    // A snapshot only opens a turn when the converter would charge its delta,
    // so the counter replays the same cumulative sequence.
    let mut tracker = CodexUsageTracker::default();

    for e in events {
        let payload = e.get("payload").unwrap_or(&serde_json::Value::Null);
        match envelope_type(e) {
            "session_meta" => {
                if cwd.is_none() {
                    cwd = payload
                        .get("cwd")
                        .and_then(|v| v.as_str())
                        .map(String::from);
                }
            }
            // The counts ride on the same events as the trajectory and have to
            // agree with the steps it contains, so an event that produces no
            // step must not be counted either (see `convert_codex_events`).
            "event_msg" if payload_type(e) == "user_message" => {
                let text = payload
                    .get("message")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                if !text.is_empty() {
                    user_count += 1;
                }
                in_assistant_turn = false;
                boundary += 1;
            }
            // Token deltas are content of the turn they are charged to, the
            // condition `convert_codex_events` opens its turn with.
            "event_msg" if payload_type(e) == "token_count" => {
                if tracker.observe(payload).is_some() {
                    count_turn(&mut assistant_count, &mut in_assistant_turn);
                }
            }
            "response_item" if payload_type(e) == "message" => {
                let role = payload.get("role").and_then(|v| v.as_str());
                match role {
                    Some("assistant") => {
                        if !joined_text(payload.get("content")).is_empty() {
                            count_turn(&mut assistant_count, &mut in_assistant_turn);
                        }
                    }
                    // Legacy fallback (no event_msg/user_message in the whole
                    // rollout): the converter derives the user steps from
                    // role=user response_items, so this item is the real user
                    // boundary and the count must follow the same fallback;
                    // message-less items produce no step and are not counted.
                    // In a modern rollout the item is injected context:
                    // `convert_codex_events` ignores it and keeps accumulating
                    // the open agent turn, so it must not close the counted
                    // turn either.
                    Some("user") if !has_user_event_msg => {
                        in_assistant_turn = false;
                        boundary += 1;
                        if !joined_text(payload.get("content")).is_empty() {
                            user_count += 1;
                        }
                    }
                    _ => {}
                }
            }
            "response_item"
                if matches!(
                    payload_type(e),
                    "custom_tool_call" | "function_call" | "local_shell_call"
                ) =>
            {
                call_boundaries.insert(extract_tool_call(payload).tool_call_id, boundary);
                count_turn(&mut assistant_count, &mut in_assistant_turn);
            }
            "response_item"
                if matches!(
                    payload_type(e),
                    "custom_tool_call_output" | "function_call_output" | "local_shell_call_output"
                ) =>
            {
                let id = payload
                    .get("call_id")
                    .or_else(|| payload.get("id"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                if call_boundaries
                    .get(id)
                    .is_none_or(|owner| *owner == boundary)
                {
                    count_turn(&mut assistant_count, &mut in_assistant_turn);
                }
            }
            // Reasoning, tool calls and tool results are content of their turn
            // too: the converter opens an agent turn for each of them.
            "response_item" if response_item_is_turn_content(e) => {
                count_turn(&mut assistant_count, &mut in_assistant_turn);
            }
            _ => {}
        }
    }

    let project = cwd
        .as_deref()
        .and_then(|c| std::path::Path::new(c).file_name())
        .map(|n| n.to_string_lossy().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| fallback_project.to_string());

    let mut extra = HashMap::new();
    if let Some(cwd) = cwd {
        extra.insert("cwd".to_string(), serde_json::Value::String(cwd));
    }
    extra.insert(
        "user_message_count".to_string(),
        serde_json::Value::from(user_count),
    );
    extra.insert(
        "assistant_message_count".to_string(),
        serde_json::Value::from(assistant_count),
    );
    extra.insert("project".to_string(), serde_json::Value::String(project));
    extra
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

fn envelope_type(e: &serde_json::Value) -> &str {
    e.get("type").and_then(|v| v.as_str()).unwrap_or("")
}

fn payload_type(e: &serde_json::Value) -> &str {
    e.get("payload")
        .and_then(|p| p.get("type"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
}

/// Whether the rollout contains a step-producing `event_msg/user_message`.
///
/// Only non-empty messages produce a user step in `convert_codex_events`, so
/// only those may switch the converter (and the metadata counter) away from
/// the legacy role=user fallback; a single message-less event must not
/// silently discard every user message of the rollout.
fn has_user_message_event(events: &[serde_json::Value]) -> bool {
    events.iter().any(|e| {
        envelope_type(e) == "event_msg"
            && payload_type(e) == "user_message"
            && e.get("payload")
                .and_then(|p| p.get("message"))
                .and_then(|v| v.as_str())
                .is_some_and(|message| !message.is_empty())
    })
}

fn user_step(step_id: usize, ts: Option<&str>, message: String) -> Step {
    Step {
        step_id,
        timestamp: ts.map(String::from),
        source: StepSource::User,
        message,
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
    }
}

fn ensure_turn<'turn, 'event>(
    turn: &'turn mut Option<AgentTurn<'event>>,
    ts: Option<&'event str>,
    model: &Option<String>,
    effort: &Option<serde_json::Value>,
) -> &'turn mut AgentTurn<'event> {
    let turn = turn.get_or_insert_with(|| AgentTurn {
        timestamp: ts,
        model: model.clone(),
        effort: effort.clone(),
        ..Default::default()
    });
    if let Some(raw) = ts {
        if let Ok(time) = chrono::DateTime::parse_from_rfc3339(raw) {
            if turn.latest_activity.is_none_or(|(latest, _)| time > latest) {
                turn.latest_activity = Some((time, raw));
            }
        }
    }
    turn
}

fn zero_metrics() -> Metrics {
    Metrics {
        prompt_tokens: Some(0),
        completion_tokens: Some(0),
        cached_tokens: Some(0),
        cost_usd: None,
        logprobs: None,
        completion_token_ids: None,
        prompt_token_ids: None,
        extra: None,
    }
}

/// `(input_tokens, output_tokens, cached_input_tokens)` from a usage object.
fn usage_triple(usage: Option<&serde_json::Value>) -> Option<(u64, u64, u64)> {
    let u = usage?;
    let pt = u.get("input_tokens").and_then(|v| v.as_u64());
    let ct = u.get("output_tokens").and_then(|v| v.as_u64());
    if pt.is_none() && ct.is_none() {
        return None;
    }
    let cache = u
        .get("cached_input_tokens")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    Some((pt.unwrap_or(0), ct.unwrap_or(0), cache))
}

type UsageTriple = (u64, u64, u64);

#[derive(Default)]
struct CodexUsageTracker {
    effective_total: Option<UsageTriple>,
}

impl CodexUsageTracker {
    fn observe(&mut self, payload: &serde_json::Value) -> Option<UsageTriple> {
        let (total, last) = token_count_usage(payload)?;
        let delta = incremental_usage(total, self.effective_total, last);
        if let Some(total) = total {
            self.effective_total = Some(total);
        } else if let (Some(known), Some(delta)) = (&mut self.effective_total, delta) {
            // Extend a known baseline so a resumed snapshot excludes calls already charged.
            known.0 = known.0.saturating_add(delta.0);
            known.1 = known.1.saturating_add(delta.1);
            known.2 = known.2.saturating_add(delta.2);
        }
        delta
    }

    fn final_total(&self) -> Option<UsageTriple> {
        self.effective_total
    }
}

fn token_count_usage(
    payload: &serde_json::Value,
) -> Option<(Option<UsageTriple>, Option<UsageTriple>)> {
    let info = payload.get("info").filter(|v| !v.is_null())?;
    let total = usage_triple(info.get("total_token_usage"));
    let last = usage_triple(info.get("last_token_usage"));
    (total.is_some() || last.is_some()).then_some((total, last))
}

// Rate-limit updates can repeat the current usage snapshot. Only cumulative
// advances belong to this turn; the first snapshot or a reset needs the
// reported last-call usage so earlier history is not charged to this turn.
fn incremental_usage(
    total: Option<(u64, u64, u64)>,
    previous: Option<(u64, u64, u64)>,
    last: Option<(u64, u64, u64)>,
) -> Option<(u64, u64, u64)> {
    let delta = match (total, previous) {
        (Some(t), Some(p)) => {
            t.0.checked_sub(p.0)
                .zip(t.1.checked_sub(p.1))
                .zip(t.2.checked_sub(p.2))
                .map(|((input, output), cached)| (input, output, cached))
        }
        _ => None,
    };
    // An unchanged snapshot is known zero usage, not a missing delta.
    delta
        .or(last)
        .filter(|&(input, output, cached)| input != 0 || output != 0 || cached != 0)
}

fn sum_step_usage(steps: &[Step]) -> Option<(u64, u64, u64)> {
    let mut pt = 0u64;
    let mut ct = 0u64;
    let mut cache = 0u64;
    let mut seen = false;
    for s in steps {
        if let Some(m) = &s.metrics {
            seen = true;
            pt += m.prompt_tokens.unwrap_or(0);
            ct += m.completion_tokens.unwrap_or(0);
            cache += m.cached_tokens.unwrap_or(0);
        }
    }
    seen.then_some((pt, ct, cache))
}

/// Join text from a content/summary array (`input_text` / `output_text` /
/// `summary_text` / `text` blocks) or return a plain string as-is.
fn joined_text(content: Option<&serde_json::Value>) -> String {
    match content {
        Some(serde_json::Value::String(s)) => s.trim().to_string(),
        Some(serde_json::Value::Array(blocks)) => {
            let parts: Vec<&str> = blocks
                .iter()
                .filter_map(|b| b.get("text").and_then(|v| v.as_str()))
                .collect();
            parts.join("\n").trim().to_string()
        }
        _ => String::new(),
    }
}

/// Tool output can be a plain string or an array of `{type,text}` blocks.
fn joined_output(output: Option<&serde_json::Value>) -> String {
    joined_text(output)
}

/// Advance `assistant_message_count` once for the turn currently open.
///
/// `convert_codex_events` flushes one agent step per turn that collected
/// anything, so each content-bearing item of a turn counts that turn at most
/// once; the caller resets `counted` at every turn boundary.
fn count_turn(count: &mut u64, counted: &mut bool) {
    if !*counted {
        *count += 1;
        *counted = true;
    }
}

/// Whether a `response_item` that is not a message is content of its turn.
///
/// `AgentTurn::is_empty` counts reasoning, tool calls and tool results as
/// content, so the converter opens a turn for each of them; the counter has to
/// treat them the same way, or a turn that produced a step goes uncounted.
fn response_item_is_turn_content(e: &serde_json::Value) -> bool {
    let payload = e.get("payload").unwrap_or(&serde_json::Value::Null);
    match payload_type(e) {
        // Only the plaintext summary is content; `encrypted_content` is not.
        "reasoning" => !joined_text(payload.get("summary")).is_empty(),
        "custom_tool_call" | "function_call" | "local_shell_call" | "web_search_call" => true,
        "custom_tool_call_output" | "function_call_output" | "local_shell_call_output" => true,
        _ => false,
    }
}

/// Map a Codex tool-call payload to an ATIF `ToolCall`.
fn extract_tool_call(payload: &serde_json::Value) -> ToolCall {
    let name = payload
        .get("name")
        .and_then(|v| v.as_str())
        .unwrap_or_else(|| {
            if payload_type_str(payload) == "local_shell_call" {
                "shell"
            } else {
                ""
            }
        })
        .to_string();

    // `custom_tool_call.input` / `function_call.arguments` are JSON strings;
    // `local_shell_call.action` is already an object.
    let raw = payload
        .get("input")
        .or_else(|| payload.get("arguments"))
        .or_else(|| payload.get("action"))
        .cloned()
        .unwrap_or(serde_json::Value::Object(serde_json::Map::new()));
    let mut arguments = match raw {
        serde_json::Value::String(s) => {
            serde_json::from_str(&s).unwrap_or_else(|_| serde_json::json!({ "raw": s }))
        }
        other => other,
    };
    if !arguments.is_object() {
        arguments = serde_json::json!({ "value": arguments });
    }

    ToolCall {
        tool_call_id: payload
            .get("call_id")
            .or_else(|| payload.get("id"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        function_name: name,
        arguments,
        extra: None,
    }
}

fn payload_type_str(payload: &serde_json::Value) -> &str {
    payload.get("type").and_then(|v| v.as_str()).unwrap_or("")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::qoder::load_jsonl_events;

    /// Fixture modeled on a real `~/.codex/sessions/**/rollout-*.jsonl` file.
    fn fixture_events() -> Vec<serde_json::Value> {
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:56:48.054Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"019fc70d-ebc4-77f2-9a5c-937b8ff496c5\",\"cwd\":\"/Users/u/vscode/sysom-dev\",\"originator\":\"Codex Desktop\",\"cli_version\":\"0.146.0\",\"model_provider\":\"openai\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:48.055Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"task_started\",\"turn_id\":\"t-1\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:52.360Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"developer\",\"content\":[{\"type\":\"input_text\",\"text\":\"<app-context>injected</app-context>\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:52.360Z\",\"type\":\"turn_context\",\"payload\":{\"turn_id\":\"t-1\",\"cwd\":\"/Users/u/vscode/sysom-dev\",\"model\":\"gpt-5.6-sol\",\"effort\":\"medium\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:52.360Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"user\",\"content\":[{\"type\":\"input_text\",\"text\":\"<environment_context>injected</environment_context>\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:52.374Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"会话记录存在哪个文件里面\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:57.000Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"reasoning\",\"id\":\"rs_1\",\"summary\":[{\"type\":\"summary_text\",\"text\":\"check codex dirs\"}],\"encrypted_content\":\"gAAA...\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:58.000Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"id\":\"ctc_1\",\"call_id\":\"call_1\",\"name\":\"exec\",\"input\":\"{\\\"cmd\\\":\\\"ls ~/.codex\\\"}\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:56:59.000Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call_output\",\"call_id\":\"call_1\",\"output\":[{\"type\":\"input_text\",\"text\":\"sessions\\n\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:57:00.153Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"记录在 ~/.codex/sessions 下\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:57:00.200Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"agent_message\",\"message\":\"记录在 ~/.codex/sessions 下\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:57:00.500Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"token_count\",\"info\":{\"total_token_usage\":{\"input_tokens\":22161,\"cached_input_tokens\":11008,\"output_tokens\":188,\"total_tokens\":22349},\"last_token_usage\":{\"input_tokens\":22161,\"cached_input_tokens\":11008,\"output_tokens\":188,\"total_tokens\":22349}}}}\n",
            "{\"timestamp\":\"2026-08-03T09:57:00.600Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"task_complete\",\"turn_id\":\"t-1\",\"last_agent_message\":\"记录在 ~/.codex/sessions 下\"}}\n",
        );
        load_jsonl_events(content)
    }

    #[test]
    fn test_is_codex_rollout() {
        assert!(is_codex_rollout(&fixture_events()));
        // Claude-style events must not be detected as Codex
        let claude = load_jsonl_events(
            "{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":\"hi\"}}\n",
        );
        assert!(!is_codex_rollout(&claude));
    }

    #[test]
    fn test_convert_basic_flow() {
        let events = fixture_events();
        let traj = convert_codex_events(&events, "codex").unwrap();

        assert_eq!(traj.schema_version, ATIF_SCHEMA_VERSION);
        assert_eq!(
            traj.session_id.as_deref(),
            Some("019fc70d-ebc4-77f2-9a5c-937b8ff496c5")
        );
        assert_eq!(traj.agent.name, "codex");
        assert_eq!(traj.agent.version, "0.146.0");
        assert_eq!(traj.agent.model_name.as_deref(), Some("gpt-5.6-sol"));
        traj.validate_step_ids().unwrap();

        // user + one merged agent turn; injected developer/user context and
        // the duplicate event_msg/agent_message must not create steps.
        assert_eq!(traj.steps.len(), 2, "steps: {:?}", traj.steps);
        assert_eq!(traj.steps[0].source, StepSource::User);
        assert_eq!(traj.steps[0].message, "会话记录存在哪个文件里面");

        let agent_step = &traj.steps[1];
        assert_eq!(agent_step.source, StepSource::Agent);
        // The trailing token delta contributes activity; the task_complete envelope does not.
        assert_eq!(
            agent_step.extra.as_ref().unwrap()["end_timestamp"],
            "2026-08-03T09:57:00.500Z"
        );
        assert_eq!(agent_step.message, "记录在 ~/.codex/sessions 下");
        assert_eq!(agent_step.model_name.as_deref(), Some("gpt-5.6-sol"));
        assert_eq!(
            agent_step.reasoning_content.as_deref(),
            Some("check codex dirs")
        );
        let tcs = agent_step.tool_calls.as_ref().unwrap();
        assert_eq!(tcs.len(), 1);
        assert_eq!(tcs[0].function_name, "exec");
        assert_eq!(tcs[0].tool_call_id, "call_1");
        assert_eq!(tcs[0].arguments["cmd"], "ls ~/.codex");
        let obs = agent_step.observation.as_ref().unwrap();
        assert_eq!(obs.results[0].source_call_id.as_deref(), Some("call_1"));

        // Metrics: per-step from last_token_usage, totals from
        // total_token_usage of the last token_count event.
        let m = agent_step.metrics.as_ref().unwrap();
        assert_eq!(m.prompt_tokens, Some(22161));
        assert_eq!(m.completion_tokens, Some(188));
        let fm = traj.final_metrics.as_ref().unwrap();
        assert_eq!(fm.total_prompt_tokens, Some(22161));
        assert_eq!(fm.total_completion_tokens, Some(188));
        assert_eq!(fm.total_cached_tokens, Some(11008));
    }

    #[test]
    fn turn_without_later_activity_omits_extra() {
        let start = "2026-11-08T00:00:01Z";
        for timestamps in [
            vec![start, start],
            vec![
                start,
                "2026-11-08T08:00:01+08:00",
                "2026-11-07T23:59:59Z",
                "invalid",
            ],
        ] {
            let events: Vec<_> = timestamps.into_iter().map(|ts| serde_json::json!({
                "type":"response_item","timestamp":ts,"payload":{"type":"reasoning","summary":"plan"}
            })).collect();
            let traj = convert_codex_events(&events, "codex").unwrap();
            let step = &traj.steps[0];
            assert_eq!(step.timestamp.as_deref(), Some(start));
            assert!(step.extra.is_none());
        }
    }

    #[test]
    fn test_fallback_user_from_response_item_without_event_msg() {
        // Older rollouts without event_msg/user_message must fall back to
        // role=user response_items for user steps.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-1\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"user\",\"content\":[{\"type\":\"input_text\",\"text\":\"hello\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"hi\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_codex_events(&events, "codex").unwrap();
        assert_eq!(traj.steps.len(), 2);
        assert_eq!(traj.steps[0].source, StepSource::User);
        assert_eq!(traj.steps[0].message, "hello");
        assert_eq!(traj.steps[1].message, "hi");
    }

    #[test]
    fn message_less_user_event_does_not_disable_the_legacy_fallback() {
        // A rollout can contain a message-less event_msg/user_message (the
        // converter skips it, see test_message_less_user_message_emits_no_step)
        // while the real input still lives in a role=user response_item. The
        // era guard must count only step-producing events: otherwise this one
        // empty event disables the legacy fallback globally and the rollout
        // yields zero user steps.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-5\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"user\",\"content\":[{\"type\":\"input_text\",\"text\":\"hello\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:03Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"hi\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_codex_events(&events, "codex").unwrap();
        let user_steps: Vec<&Step> = traj
            .steps
            .iter()
            .filter(|s| s.source == StepSource::User)
            .collect();
        assert_eq!(user_steps.len(), 1, "steps: {:?}", traj.steps);
        assert_eq!(user_steps[0].message, "hello");

        let extra = extract_private_metadata(&events, "codex");
        assert_eq!(extra["user_message_count"], 1);
    }

    #[test]
    fn test_message_less_user_message_emits_no_step() {
        // Some event_msg/user_message records carry no message payload;
        // like the role=user fallback, they must not produce an empty
        // user step that consumes a step id.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-2\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"hi\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_codex_events(&events, "codex").unwrap();
        traj.validate_step_ids().unwrap();
        assert_eq!(traj.steps.len(), 1, "steps: {:?}", traj.steps);
        assert_eq!(traj.steps[0].source, StepSource::Agent);
        assert_eq!(traj.steps[0].message, "hi");
        // The skipped user step must not leave a gap in the id ordering.
        assert_eq!(traj.steps[0].step_id, 1);
    }

    #[test]
    fn test_tool_call_variants() {
        // function_call carries a JSON-string `arguments`; local_shell_call
        // has an `action` object and no name (defaults to "shell");
        // function_call_output may be a plain string; local_shell_call_output
        // may carry only `id` instead of `call_id`.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T10:00:00Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"function_call\",\"call_id\":\"fc_1\",\"name\":\"read_file\",\"arguments\":\"{\\\"path\\\":\\\"/tmp/a\\\"}\"}}\n",
            "{\"timestamp\":\"2026-08-03T10:00:01Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"function_call_output\",\"call_id\":\"fc_1\",\"output\":\"file contents\"}}\n",
            "{\"timestamp\":\"2026-08-03T10:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"local_shell_call\",\"call_id\":\"lsc_1\",\"action\":{\"type\":\"exec\",\"command\":[\"ls\",\"-l\"]}}}\n",
            "{\"timestamp\":\"2026-08-03T10:00:03Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"local_shell_call_output\",\"id\":\"lsc_1\",\"output\":\"total 0\\n\"}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_codex_events(&events, "codex").unwrap();

        assert_eq!(traj.steps.len(), 1);
        let tcs = traj.steps[0].tool_calls.as_ref().unwrap();
        assert_eq!(tcs.len(), 2);
        assert_eq!(tcs[0].function_name, "read_file");
        assert_eq!(tcs[0].arguments["path"], "/tmp/a");
        assert_eq!(tcs[1].function_name, "shell");
        assert_eq!(tcs[1].tool_call_id, "lsc_1");
        assert_eq!(tcs[1].arguments["command"][0], "ls");
        let obs = traj.steps[0].observation.as_ref().unwrap();
        assert_eq!(obs.results.len(), 2);
        assert_eq!(obs.results[0].source_call_id.as_deref(), Some("fc_1"));
        assert_eq!(
            obs.results[0].content,
            Some(serde_json::Value::String("file contents".into()))
        );
        // Shell output resolves its source id from `id` when `call_id` is absent.
        assert_eq!(obs.results[1].source_call_id.as_deref(), Some("lsc_1"));
        assert_eq!(
            obs.results[1].content,
            Some(serde_json::Value::String("total 0".into()))
        );
    }

    #[test]
    fn test_extract_private_metadata_counts_consecutive_assistant_items_as_one_turn() {
        // Two assistant items in one turn: the ATIF merges them into a single
        // agent step, so the metadata must report one turn as well.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-4\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"hi\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"first\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:03Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"second\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_codex_events(&events, "codex").unwrap();
        let extra = extract_private_metadata(&events, "codex");

        let agent_steps = traj
            .steps
            .iter()
            .filter(|s| s.source == StepSource::Agent)
            .count();
        assert_eq!(agent_steps, 1, "both assistant items are one merged turn");
        assert_eq!(
            extra["assistant_message_count"], agent_steps as i64,
            "the count must describe the trajectory it rides on"
        );
    }

    #[test]
    fn test_extract_private_metadata() {
        let events = fixture_events();
        let extra = extract_private_metadata(&events, "(default)");
        assert_eq!(extra["cwd"], "/Users/u/vscode/sysom-dev");
        assert_eq!(extra["project"], "sysom-dev");
        assert_eq!(extra["user_message_count"], 1);
        assert_eq!(extra["assistant_message_count"], 1);
    }

    #[test]
    fn test_extract_private_metadata_counts_match_the_trajectory() {
        // The counts ride on the same events as the trajectory, so an event
        // that produces no step must not be counted either: a message-less
        // event_msg/user_message (skipped by `convert_codex_events` since
        // d4fdb97b9) and an assistant message with no text.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-3\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"hello\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:03Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:04Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"hi\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_codex_events(&events, "codex").unwrap();
        let extra = extract_private_metadata(&events, "codex");

        let user_steps = traj
            .steps
            .iter()
            .filter(|s| s.source == StepSource::User)
            .count();
        let assistant_messages: usize = traj
            .steps
            .iter()
            .filter(|s| s.source == StepSource::Agent)
            .count();
        assert_eq!(user_steps, 1);
        assert_eq!(assistant_messages, 1);
        let counted_user = extra["user_message_count"].as_u64().unwrap();
        let counted_assistant = extra["assistant_message_count"].as_u64().unwrap();
        assert_eq!(
            (counted_user, counted_assistant),
            (user_steps as u64, assistant_messages as u64),
            "the counts must describe the trajectory they ride on"
        );
    }

    #[test]
    fn test_extract_private_metadata_counts_fallback_users() {
        // Legacy rollouts predate event_msg/user_message (see
        // `test_fallback_user_from_response_item_without_event_msg`): the
        // converter derives the user steps from role=user response_items, so
        // the count must follow the same fallback instead of reporting zero.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-4\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"user\",\"content\":[{\"type\":\"input_text\",\"text\":\"first question\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"answer one\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:03Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"user\",\"content\":[{\"type\":\"input_text\",\"text\":\"second question\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:04Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"answer two\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_codex_events(&events, "codex").unwrap();
        let user_steps = traj
            .steps
            .iter()
            .filter(|s| s.source == StepSource::User)
            .count();
        assert_eq!(user_steps, 2);

        let extra = extract_private_metadata(&events, "codex");
        assert_eq!(
            extra["user_message_count"].as_u64().unwrap(),
            user_steps as u64,
            "legacy sessions without event_msg must still count their users"
        );
    }

    #[test]
    fn test_extract_private_metadata_skips_injected_context_users() {
        // In modern rollouts role=user response_items carry injected
        // environment context while event_msg/user_message is the real
        // input: the fallback must not wake up and double-count them.
        let events = fixture_events();
        let extra = extract_private_metadata(&events, "(default)");
        assert_eq!(extra["user_message_count"], 1);
    }

    #[test]
    fn test_extract_private_metadata_counts_a_turn_without_assistant_text() {
        // `AgentTurn::is_empty` decides whether a turn becomes an agent step,
        // and it counts tool calls and results as content, not only assistant
        // text: a turn whose model only dispatched a tool is a step of the
        // trajectory. Counting only text-bearing assistant items left that
        // step uncounted, so the metadata disagreed with the trajectory it
        // rides on.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-6\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"run the tests\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"call_id\":\"call-1\",\"name\":\"exec\",\"input\":\"{\\\"cmd\\\":\\\"cargo test\\\"}\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:03Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call_output\",\"call_id\":\"call-1\",\"output\":[{\"type\":\"input_text\",\"text\":\"ok\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let trajectory = convert_codex_events(&events, "codex").unwrap();
        let agent_steps = trajectory
            .steps
            .iter()
            .filter(|step| step.source == StepSource::Agent)
            .count();
        assert_eq!(agent_steps, 1, "the tool call is an agent step");

        let extra = extract_private_metadata(&events, "codex");
        assert_eq!(
            extra["assistant_message_count"], agent_steps as i64,
            "the count must describe the trajectory it rides on"
        );
        assert_eq!(extra["user_message_count"], 1);
    }

    #[test]
    fn test_extract_private_metadata_counts_a_turn_that_only_reported_tokens() {
        // The same rule for the other content kind the converter keeps: a
        // non-zero token_count delta opens a turn even when no response_item
        // arrived for it, and that turn is an agent step of its own.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-7\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"first\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"second\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:03Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"token_count\",\"info\":{\"total_token_usage\":{\"input_tokens\":100,\"cached_input_tokens\":40,\"output_tokens\":20},\"last_token_usage\":{\"input_tokens\":100,\"cached_input_tokens\":40,\"output_tokens\":20}}}}\n",
        );
        let events = load_jsonl_events(content);
        let trajectory = convert_codex_events(&events, "codex").unwrap();
        let agent_steps = trajectory
            .steps
            .iter()
            .filter(|step| step.source == StepSource::Agent)
            .count();
        assert_eq!(agent_steps, 1, "the delta is an agent step");

        let extra = extract_private_metadata(&events, "codex");
        assert_eq!(
            extra["assistant_message_count"], agent_steps as i64,
            "a turn that only reported tokens still produced a step"
        );
    }

    #[test]
    fn web_search_does_not_take_command_results() {
        let events = serde_json::json!([
            {"type":"session_meta","payload":{"id":"s"}},
            {"type":"response_item","payload":{"type":"function_call","call_id":"cmd","name":"shell"}},
            {"type":"response_item","timestamp":"2026-12-31T10:00:00Z","payload":{
                "type":"web_search_call","id":"ws_1","status":"completed",
                "action":{"type":"search","queries":["one","two"]}}},
            {"type":"event_msg","payload":{"type":"item_completed","item":{
                "type":"CommandExecution","id":"exec-1","status":"failed","exit_code":1}}},
            {"type":"response_item","payload":{"type":"function_call_output","call_id":"cmd","output":"failed"}}
        ]);
        let events = events.as_array().unwrap();
        let trajectory = convert_codex_events(events, "codex").unwrap();
        assert_eq!(trajectory.steps.len(), 1);
        let step = &trajectory.steps[0];
        let calls = step.tool_calls.as_ref().unwrap();
        assert_eq!(calls.len(), 2);
        assert_eq!(calls[1].tool_call_id, "ws_1");
        assert_eq!(calls[1].function_name, "web_search");
        assert_eq!(calls[1].arguments, events[2]["payload"]["action"]);
        let extra = calls[1].extra.as_ref().unwrap();
        assert_eq!(extra["status"], "completed");
        assert_eq!(extra["start_timestamp"], "2026-12-31T10:00:00Z");
        let results = &step.observation.as_ref().unwrap().results;
        assert_eq!(results.len(), 1);
        assert_eq!(results[0].source_call_id.as_deref(), Some("cmd"));
        assert_eq!(results[0].is_error(), Some(true));
    }

    #[test]
    fn test_command_execution_failure_reaches_its_own_call() {
        // A `custom_tool_call` may run several shell commands; the rollout then
        // reports one `event_msg/item_completed` per command between the call
        // and its output, and the item carries no `call_id`. The window between
        // a call and its output is therefore the only join key, and the outcome
        // must land on that call's observation only.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-9\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"run them\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"call_id\":\"call_1\",\"name\":\"exec\",\"input\":\"{\\\"cmd\\\":\\\"false\\\"}\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:03Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"item_completed\",\"item\":{\"type\":\"CommandExecution\",\"id\":\"exec-1\",\"status\":\"failed\",\"exit_code\":1,\"stdout\":\"\",\"stderr\":\"boom\\n\"}}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:04Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call_output\",\"call_id\":\"call_1\",\"output\":[{\"type\":\"input_text\",\"text\":\"exit=1\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:05Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"call_id\":\"call_2\",\"name\":\"exec\",\"input\":\"{\\\"cmd\\\":\\\"true\\\"}\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:06Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"item_completed\",\"item\":{\"type\":\"CommandExecution\",\"id\":\"exec-2\",\"status\":\"completed\",\"exit_code\":0,\"stdout\":\"ok\\n\",\"stderr\":\"\"}}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:07Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call_output\",\"call_id\":\"call_2\",\"output\":[{\"type\":\"input_text\",\"text\":\"exit=0\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_codex_events(&events, "codex").unwrap();
        let results = &traj.steps[1].observation.as_ref().unwrap().results;
        assert_eq!(results.len(), 2);
        assert_eq!(results[0].source_call_id.as_deref(), Some("call_1"));
        assert_eq!(results[1].source_call_id.as_deref(), Some("call_2"));
        assert_eq!(
            results[0].is_error(),
            Some(true),
            "the failed command belongs to the first call"
        );
        assert_eq!(
            results[1].is_error(),
            Some(false),
            "the second call completed"
        );
    }

    #[test]
    fn test_command_execution_window_of_several_commands() {
        // One call, four commands, mixed outcomes: the call fails when any of
        // its commands failed, and no command may leak onto the next call.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-10\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"run them\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"call_id\":\"call_1\",\"name\":\"exec\",\"input\":\"{\\\"cmd\\\":\\\"four\\\"}\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:03Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"item_completed\",\"item\":{\"type\":\"CommandExecution\",\"id\":\"exec-1\",\"status\":\"completed\",\"exit_code\":0}}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:04Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"item_completed\",\"item\":{\"type\":\"CommandExecution\",\"id\":\"exec-2\",\"status\":\"failed\",\"exit_code\":2}}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:05Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"item_completed\",\"item\":{\"type\":\"CommandExecution\",\"id\":\"exec-3\",\"status\":\"completed\",\"exit_code\":0}}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:06Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call_output\",\"call_id\":\"call_1\",\"output\":[{\"type\":\"input_text\",\"text\":\"mixed\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:07Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"call_id\":\"call_2\",\"name\":\"exec\",\"input\":\"{\\\"cmd\\\":\\\"true\\\"}\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:08Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call_output\",\"call_id\":\"call_2\",\"output\":[{\"type\":\"input_text\",\"text\":\"ok\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_codex_events(&events, "codex").unwrap();
        let results = &traj.steps[1].observation.as_ref().unwrap().results;
        assert_eq!(results.len(), 2);
        assert_eq!(
            results[0].is_error(),
            Some(true),
            "one command of call_1 failed"
        );
        assert_eq!(
            results[1].is_error(),
            None,
            "call_2 reported no command, so its outcome is unknown"
        );
    }

    #[test]
    fn test_command_execution_outside_a_call_window_is_ignored() {
        // A command reported with no call open (a late event, or a call of
        // another turn) cannot be attributed; it must not invent an observation
        // nor shift onto the next call.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-11\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"go\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call\",\"call_id\":\"call_1\",\"name\":\"exec\",\"input\":\"{\\\"cmd\\\":\\\"true\\\"}\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:03Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"custom_tool_call_output\",\"call_id\":\"call_1\",\"output\":[{\"type\":\"input_text\",\"text\":\"ok\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:04Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"item_completed\",\"item\":{\"type\":\"CommandExecution\",\"id\":\"exec-late\",\"status\":\"failed\",\"exit_code\":1}}}\n",
        );
        let events = load_jsonl_events(content);
        let traj = convert_codex_events(&events, "codex").unwrap();
        let results = &traj.steps[1].observation.as_ref().unwrap().results;
        assert_eq!(results.len(), 1);
        assert_eq!(results[0].source_call_id.as_deref(), Some("call_1"));
        assert_eq!(results[0].is_error(), None);
    }

    #[test]
    fn test_injected_user_item_between_assistant_items_keeps_one_turn() {
        // In a modern rollout a role=user response_item is injected context,
        // not a turn boundary: `convert_codex_events` ignores it and keeps
        // the open agent turn. The metadata counter closed its turn there, so
        // the assistant item after the injection was counted as a second turn
        // although the trajectory contains only one agent step.
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-8\",\"cwd\":\"/w/app\",\"cli_version\":\"0.1.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"hello\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"first\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:03Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"user\",\"content\":[{\"type\":\"input_text\",\"text\":\"<environment_context>injected</environment_context>\"}]}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:04Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"second\"}]}}\n",
        );
        let events = load_jsonl_events(content);
        let trajectory = convert_codex_events(&events, "codex").unwrap();
        let agent_steps = trajectory
            .steps
            .iter()
            .filter(|step| step.source == StepSource::Agent)
            .count();
        assert_eq!(agent_steps, 1, "the injected item does not split the turn");

        let extra = extract_private_metadata(&events, "codex");
        assert_eq!(
            extra["assistant_message_count"], agent_steps as i64,
            "the count must describe the trajectory it rides on"
        );
        assert_eq!(extra["user_message_count"], 1);
    }
}
