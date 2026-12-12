//! Converter from AgentSight SQLite GenAI data to the shared ATIF schema.
//!
//! Reconstructs an incremental step sequence from a series of LLM call records.
//! Each LLM call maps to an agent step, with system/user steps extracted from
//! the first call's context. Tool call observations are correlated across
//! consecutive calls.
//!
//! The output model comes from the `agentsight-atif` crate, so eBPF exports and
//! collector-ingested trajectories share one wire format.

use std::collections::{HashMap, HashSet};

use agentsight_atif::{
    ATIF_SCHEMA_VERSION, Agent, AtifTrajectory, FinalMetrics, Metrics, Observation,
    ObservationResult, Step, StepSource, ToolCall, resolve_call_id, same_call_id,
};

use crate::genai::semantic::{
    GenAISemanticEvent, InputMessage, LLMCall, MessagePart, OutputMessage,
};
use crate::storage::sqlite::genai::TraceEventDetail;

/// Build a plain text step (system prompt or user query) with no agent payload.
fn text_step(step_id: usize, source: StepSource, timestamp_ns: i64, message: String) -> Step {
    // Native export concatenates the request's full system instructions.
    let extra = matches!(source, StepSource::System).then(|| {
        HashMap::from([(
            agentsight_atif::EXTRA_SYSTEM_PROMPT_SNAPSHOT.to_string(),
            serde_json::Value::Bool(true),
        )])
    });
    Step {
        step_id,
        source,
        message,
        timestamp: Some(ns_to_iso8601(timestamp_ns as u64)),
        model_name: None,
        reasoning_effort: None,
        reasoning_content: None,
        tool_calls: None,
        observation: None,
        metrics: None,
        extra,
        llm_call_count: None,
        is_copied_context: None,
        message_is_content_parts: false,
    }
}

/// Convert a single trace (one user query's call chain) into an ATIF document.
pub fn convert_trace_to_atif(
    trace_id: &str,
    events: Vec<TraceEventDetail>,
) -> Result<AtifTrajectory, Box<dyn std::error::Error>> {
    if events.is_empty() {
        return Err("no events found for trace".into());
    }

    let parsed = parse_all_events(&events);
    let agent = build_agent_metadata(&events, &parsed);

    let mut step_counter: usize = 0;
    let mut steps = Vec::new();

    // 1. System prompt step
    if let Some(system_text) = extract_system_prompt(&events[0], parsed[0].as_ref()) {
        if !system_text.is_empty() {
            step_counter += 1;
            steps.push(text_step(
                step_counter,
                StepSource::System,
                events[0].start_timestamp_ns,
                system_text,
            ));
        }
    }

    // 2. User query step
    if let Some(user_text) = extract_user_query(&events[0], parsed[0].as_ref()) {
        if !user_text.is_empty() {
            step_counter += 1;
            steps.push(text_step(
                step_counter,
                StepSource::User,
                events[0].start_timestamp_ns,
                user_text,
            ));
        }
    }

    // 3. Agent steps
    for i in 0..events.len() {
        step_counter += 1;
        let step = build_agent_step(
            step_counter,
            &events[i],
            parsed.get(i).and_then(|p| p.as_ref()),
            // Next event for observation correlation
            if i + 1 < events.len() {
                Some((&events[i + 1], parsed.get(i + 1).and_then(|p| p.as_ref())))
            } else {
                None
            },
            false,
        );
        steps.push(step);
    }

    // 4. Final metrics
    let final_metrics = compute_final_metrics(&events, steps.len());

    Ok(trajectory(trace_id, agent, steps, final_metrics))
}

/// Convert a full session (all traces) into an ATIF document.
pub fn convert_session_to_atif(
    session_id: &str,
    events: Vec<TraceEventDetail>,
) -> Result<AtifTrajectory, Box<dyn std::error::Error>> {
    if events.is_empty() {
        return Err("no events found for session".into());
    }

    let parsed = parse_all_events(&events);
    let agent = build_agent_metadata(&events, &parsed);

    let mut step_counter: usize = 0;
    let mut steps = Vec::new();
    let mut last_system_text: Option<String> = None;

    // Group events into conversation turns, preserving order
    let trace_groups = group_by_conversation(&events, &parsed);

    for (group_idx, (trace_events, trace_parsed)) in trace_groups.iter().enumerate() {
        if trace_events.is_empty() {
            continue;
        }

        // System prompt: emit if changed or first time
        if let Some(system_text) = extract_system_prompt(
            trace_events[0],
            trace_parsed.first().and_then(|p| p.as_ref()),
        ) {
            if !system_text.is_empty() && last_system_text.as_deref() != Some(&system_text) {
                step_counter += 1;
                steps.push(text_step(
                    step_counter,
                    StepSource::System,
                    trace_events[0].start_timestamp_ns,
                    system_text.clone(),
                ));
                last_system_text = Some(system_text);
            }
        }

        // User query step
        if let Some(user_text) = extract_user_query(
            trace_events[0],
            trace_parsed.first().and_then(|p| p.as_ref()),
        ) {
            if !user_text.is_empty() {
                step_counter += 1;
                steps.push(text_step(
                    step_counter,
                    StepSource::User,
                    trace_events[0].start_timestamp_ns,
                    user_text,
                ));
            }
        }

        // Agent steps
        for i in 0..trace_events.len() {
            step_counter += 1;
            let next = if i + 1 < trace_events.len() {
                Some((
                    trace_events[i + 1],
                    trace_parsed.get(i + 1).and_then(|p| p.as_ref()),
                ))
            } else if trace_events[i].conversation_id.is_some()
                && let Some((next_events, next_parsed)) = trace_groups.get(group_idx + 1)
                && let Some(next_event) = next_events.first()
                && next_event.conversation_id.is_some()
                && next_event.start_timestamp_ns
                    >= trace_events[i]
                        .end_timestamp_ns
                        .unwrap_or(trace_events[i].start_timestamp_ns)
            {
                // A tool result can be delivered by the first request of the
                // next turn: a user interjection while the tool runs starts a
                // new conversation, and that request replays the pending
                // result. The result still belongs to the step that issued
                // the call. Both turns need a resolved conversation id; an
                // unknown turn must not be cross-correlated (it may be an
                // unrelated replayed request).
                Some((*next_event, next_parsed.first().and_then(|p| p.as_ref())))
            } else {
                None
            };
            let step = build_agent_step(
                step_counter,
                trace_events[i],
                trace_parsed.get(i).and_then(|p| p.as_ref()),
                next,
                next.is_some_and(|(event, _)| {
                    event.conversation_id != trace_events[i].conversation_id
                }),
            );
            steps.push(step);
        }
    }

    let final_metrics = compute_final_metrics(&events, steps.len());

    Ok(trajectory(session_id, agent, steps, final_metrics))
}

// ─── Internal helpers ────────────────────────────────────────────────────────

/// Assemble the root document. Only the fields AgentSight can populate are set;
/// the rest of the ATIF surface (trajectory_id, notes, continuation refs) stays
/// absent rather than empty.
fn trajectory(
    session_id: &str,
    agent: Agent,
    steps: Vec<Step>,
    final_metrics: FinalMetrics,
) -> AtifTrajectory {
    AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.to_string(),
        agent,
        steps,
        session_id: Some(session_id.to_string()),
        trajectory_id: None,
        notes: None,
        final_metrics: Some(final_metrics),
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: None,
    }
}

/// Parse event_json for all events upfront. Returns a Vec of Option<LLMCall>.
fn parse_all_events(events: &[TraceEventDetail]) -> Vec<Option<LLMCall>> {
    events.iter().map(parse_event_json).collect()
}

/// Try to deserialize event_json into an LLMCall.
fn parse_event_json(event: &TraceEventDetail) -> Option<LLMCall> {
    let json_str = event.event_json.as_deref()?;
    // event_json is stored as GenAISemanticEvent enum
    let semantic: GenAISemanticEvent = serde_json::from_str(json_str).ok()?;
    match semantic {
        GenAISemanticEvent::LLMCall(call) => Some(call),
        _ => None,
    }
}

/// Group events into conversation turns, preserving chronological order.
/// Returns Vec of (events_in_turn, parsed_in_turn).
///
/// The grouping key is `conversation_id` — the user-query fingerprint that
/// ties every LLM call of one agent turn together. It is deliberately NOT
/// `trace_id`: that is the per-call API response id (see
/// `TraceEventDetail::trace_id`), so keying on it would isolate every call
/// in its own group and sever the cross-call tool-observation correlation
/// the caller performs within each group.
///
/// Events with no conversation id cannot be attributed to a turn; each
/// becomes its own singleton group rather than merging under one shared
/// key, which would correlate unrelated calls with each other merely
/// because both ids are missing.
fn group_by_conversation<'a>(
    events: &'a [TraceEventDetail],
    parsed: &'a [Option<LLMCall>],
) -> Vec<(Vec<&'a TraceEventDetail>, Vec<&'a Option<LLMCall>>)> {
    // Group index per conversation id, so turns keep first-appearance order
    // while their events accumulate.
    let mut conv_index: HashMap<&str, usize> = HashMap::new();
    let mut index_groups: Vec<Vec<usize>> = Vec::new();

    for (i, event) in events.iter().enumerate() {
        match event.conversation_id.as_deref() {
            Some(id) => {
                let idx = match conv_index.get(id) {
                    Some(&idx) => idx,
                    None => {
                        index_groups.push(Vec::new());
                        let idx = index_groups.len() - 1;
                        conv_index.insert(id, idx);
                        idx
                    }
                };
                index_groups[idx].push(i);
            }
            // Unknown turn: never assume two id-less events belong together.
            None => index_groups.push(vec![i]),
        }
    }

    index_groups
        .into_iter()
        .map(|indices| {
            let evts: Vec<_> = indices.iter().map(|&i| &events[i]).collect();
            let prs: Vec<_> = indices.iter().map(|&i| &parsed[i]).collect();
            (evts, prs)
        })
        .collect()
}

/// Build agent metadata from events.
fn build_agent_metadata(events: &[TraceEventDetail], parsed: &[Option<LLMCall>]) -> Agent {
    // Agent name: first non-None agent_name, fallback to process_name
    let name = events
        .iter()
        .find_map(|e| e.agent_name.clone())
        .or_else(|| events.iter().find_map(|e| e.process_name.clone()))
        .unwrap_or_else(|| "unknown".to_string());

    // Model name: most frequent model
    let model_name = most_frequent_model(events);

    // Collect tool definitions from parsed calls
    let tool_definitions = collect_tool_definitions(parsed);

    Agent {
        name,
        // The trace records no agent version, so the export states the
        // schema's own fallback (`Agent::default_version`) rather than
        // asserting a number nothing measured — the ATIF viewer renders this
        // field as the observed agent's version.
        version: "unknown".to_string(),
        model_name,
        tool_definitions,
        extra: None,
    }
}

/// Find the most frequently used model across events.
///
/// Counts come from a `HashMap`, whose iteration order is randomized per map:
/// a single-key max reported a different model for equally used ones, so ties
/// are broken by name.
fn most_frequent_model(events: &[TraceEventDetail]) -> Option<String> {
    let mut counts: HashMap<&str, usize> = HashMap::new();
    for e in events {
        if let Some(ref m) = e.model {
            *counts.entry(m.as_str()).or_default() += 1;
        }
    }
    counts
        .into_iter()
        .min_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(b.0)))
        .map(|(m, _)| m.to_string())
}

/// Collect unique tool definitions from all parsed LLM calls.
///
/// Deduplication is keyed on the tool's name when the request carries one
/// (OpenAI's `function.name`, Anthropic's `name`), and on the definition
/// itself otherwise: a definition need not have a name at all — the Responses
/// API's built-in tools are `{"type": "web_search"}` / `{"type": "file_search"}`
/// (platform.openai.com/docs/guides/tools) — and every nameless definition
/// used to key on the empty string, so the first one took the slot and the
/// rest were dropped from the exported agent's tool list. A definition whose
/// text is genuinely identical still collapses to one entry.
fn collect_tool_definitions(parsed: &[Option<LLMCall>]) -> Option<Vec<serde_json::Value>> {
    let mut seen = std::collections::HashSet::new();
    let mut defs = Vec::new();

    for call in parsed.iter().filter_map(|p| p.as_ref()) {
        if let Some(ref tools) = call.request.tools {
            for tool in tools {
                // Extract tool name for deduplication
                let key = tool
                    .get("function")
                    .and_then(|f| f.get("name"))
                    .or_else(|| tool.get("name"))
                    .and_then(|n| n.as_str())
                    .map_or_else(|| tool.to_string(), str::to_string);
                if seen.insert(key) {
                    defs.push(tool.clone());
                }
            }
        }
    }

    if defs.is_empty() { None } else { Some(defs) }
}

/// Extract instruction text, normalizing OpenAI's replacement role to ATIF system.
fn extract_system_prompt(event: &TraceEventDetail, parsed: Option<&LLMCall>) -> Option<String> {
    if let Some(call) = parsed {
        // Read both instruction roles in the order retained by the producer.
        // Joining each role separately or deduplicating text would lose data.
        let text = call
            .request
            .messages
            .iter()
            .filter(|message| matches!(message.role.as_str(), "system" | "developer"))
            .flat_map(|message| &message.parts)
            .filter_map(|part| match part {
                MessagePart::Text { content } if !content.is_empty() => Some(content.as_str()),
                _ => None,
            })
            .collect::<Vec<_>>()
            .join("\n");
        if !text.is_empty() {
            return Some(text);
        }
    }

    // Empty parsed instruction text has always fallen back to stored columns.
    // Those columns split system messages from the remaining input history, so
    // retain their available order without claiming the original interleaving.
    let mut instructions = Vec::new();
    if let Some(json) = event.system_instructions.as_deref() {
        let text = crate::genai::semantic::input_messages_from_column(json)
            .map(|messages| extract_text_from_input_messages(&messages, "system"))
            .or_else(|| serde_json::from_str::<String>(json).ok());
        if let Some(text) = text.filter(|text| !text.is_empty()) {
            instructions.push(text);
        }
    }
    if let Some(messages) = event
        .input_messages
        .as_deref()
        .and_then(crate::genai::semantic::input_messages_from_column)
    {
        let text = extract_text_by_role(&messages, "developer");
        if !text.is_empty() {
            instructions.push(text);
        }
    }
    (!instructions.is_empty()).then(|| instructions.join("\n"))
}

/// Extract user query text from event data.
fn extract_user_query(event: &TraceEventDetail, parsed: Option<&LLMCall>) -> Option<String> {
    // Strategy 1: user_query column (already cleaned by builder)
    if let Some(ref q) = event.user_query {
        if !q.is_empty() {
            return Some(q.clone());
        }
    }

    // Strategy 2: from parsed LLMCall — last user message text
    if let Some(call) = parsed {
        let text = extract_last_user_text(&call.request.messages);
        if let Some(t) = text {
            return Some(t);
        }
    }

    // Strategy 3: from input_messages column
    if let Some(ref json) = event.input_messages {
        if let Some(msgs) = crate::genai::semantic::input_messages_from_column(json) {
            let text = extract_last_user_text_from_input(&msgs);
            if let Some(t) = text {
                return Some(t);
            }
        }
    }

    None
}

/// Build an agent step from a single LLM call event.
fn build_agent_step(
    step_id: usize,
    event: &TraceEventDetail,
    parsed: Option<&LLMCall>,
    next: Option<(&TraceEventDetail, Option<&LLMCall>)>,
    cross_conversation: bool,
) -> Step {
    let mut message_text = String::new();
    let mut reasoning_text = String::new();
    let mut tool_calls = Vec::new();
    let mut issued = Vec::new();
    let column;
    let output = if let Some(call) = parsed {
        call.response.messages.as_slice()
    } else {
        column = event
            .output_messages
            .as_deref()
            .and_then(|json| serde_json::from_str::<Vec<OutputMessage>>(json).ok())
            .unwrap_or_default();
        &column
    };
    let reserved_wire_ids: HashSet<&str> = output
        .iter()
        .flat_map(|msg| &msg.parts)
        .filter_map(|part| WireCall::from_part(part).and_then(|wire| wire.id))
        .collect();
    let mut synth_counter: usize = 0;
    for msg in output {
        for part in &msg.parts {
            match part {
                MessagePart::Text { content } => {
                    if !content.is_empty() {
                        if !message_text.is_empty() {
                            message_text.push('\n');
                        }
                        message_text.push_str(content);
                    }
                }
                MessagePart::Reasoning { content } => {
                    if !content.is_empty() {
                        if !reasoning_text.is_empty() {
                            reasoning_text.push('\n');
                        }
                        reasoning_text.push_str(content);
                    }
                }
                MessagePart::ToolCall {
                    name, arguments, ..
                } => {
                    if let Some(wire) = WireCall::from_part(part) {
                        let tc_id = wire.id.map(str::to_string).unwrap_or_else(|| {
                            next_synth_id(step_id, &mut synth_counter, &reserved_wire_ids)
                        });
                        issued.push(wire);
                        tool_calls.push(ToolCall {
                            tool_call_id: tc_id,
                            function_name: name.clone(),
                            arguments: arguments
                                .clone()
                                .unwrap_or(serde_json::Value::Object(Default::default())),
                            extra: None,
                        });
                    }
                }
                _ => {}
            }
        }
    }

    let observation = if issued.is_empty() {
        None
    } else {
        build_observation(&issued, &tool_calls, output, next, cross_conversation)
    };

    // Metrics
    let metrics = Some(Metrics {
        prompt_tokens: if event.input_tokens > 0 {
            Some(event.input_tokens as u64)
        } else {
            None
        },
        completion_tokens: if event.output_tokens > 0 {
            Some(event.output_tokens as u64)
        } else {
            None
        },
        cached_tokens: event
            .cache_read_tokens
            .and_then(|v| if v > 0 { Some(v as u64) } else { None }),
        cost_usd: None,
        logprobs: None,
        completion_token_ids: None,
        prompt_token_ids: None,
        extra: None,
    });

    // Timestamp: prefer end_timestamp (when response arrived)
    let timestamp_ns = event.end_timestamp_ns.unwrap_or(event.start_timestamp_ns);

    // Request start time lets ATIF consumers derive per-step model inference
    // time (end − start) and tool windows (next start − prev end).
    let extra = HashMap::from([(
        "start_timestamp".to_string(),
        serde_json::Value::String(ns_to_iso8601(event.start_timestamp_ns as u64)),
    )]);

    Step {
        step_id,
        source: StepSource::Agent,
        message: message_text,
        timestamp: Some(ns_to_iso8601(timestamp_ns as u64)),
        model_name: event.model.clone(),
        reasoning_effort: None,
        reasoning_content: if reasoning_text.is_empty() {
            None
        } else {
            Some(reasoning_text)
        },
        tool_calls: if tool_calls.is_empty() {
            None
        } else {
            Some(tool_calls)
        },
        observation,
        metrics,
        extra: Some(extra),
        llm_call_count: None,
        is_copied_context: None,
        message_is_content_parts: false,
    }
}

/// Narrow a request history to the round whose tool responses it carries.
///
/// In a replayed agentic loop (`... | assistant(tool_calls) | tool/user(results)`),
/// the current step's responses sit after the last `assistant` turn carrying a
/// `ToolCall` (retaining contiguous `assistant` items emitted by per-item
/// parsers such as OpenAI `/v1/responses`). Two shapes depart from that baseline:
///
/// * If no `assistant` message carries a `ToolCall` (stateful `/v1/responses`
///   continuations, or incremental slices where the result rides on a `user`
///   turn or precedes a `user` interjection), the scan starts at the beginning
///   rather than after the last `user` message — slicing after `user` drops
///   both user-carried results and any `function_call_output` preceding an
///   interjection.
/// * If a non-trailing `assistant` message appears later in that slice (for
///   example `assistant("Done.")` followed by a new `user` turn), any earlier
///   tool responses belong to a completed prior round rather than an unanswered
///   current call; advancing past that `assistant` message keeps prior-round
///   outputs from answering the current step while leaving a trailing assistant
///   prefill (`[..., tool_result, assistant("{")]`) intact.
fn latest_round_messages(messages: &[InputMessage]) -> (Vec<&MessagePart>, &[InputMessage]) {
    let (replay_parts, after_last_tool_call) = messages
        .iter()
        .rposition(|m| {
            m.role == "assistant"
                && m.parts
                    .iter()
                    .any(|p| matches!(p, MessagePart::ToolCall { .. }))
        })
        .map_or((Vec::new(), messages), |end_idx| {
            let mut start_idx = end_idx;
            while start_idx > 0
                && messages[start_idx - 1].role == "assistant"
                && !messages[start_idx - 1]
                    .parts
                    .iter()
                    .any(|p| matches!(p, MessagePart::ToolCallResponse { .. }))
            {
                start_idx -= 1;
            }
            let parts = messages[start_idx..=end_idx]
                .iter()
                .flat_map(|m| m.parts.iter())
                .collect();
            (parts, &messages[end_idx + 1..])
        });

    if let Some(later_assistant) = after_last_tool_call
        .iter()
        .enumerate()
        .rposition(|(pos, m)| m.role == "assistant" && pos + 1 < after_last_tool_call.len())
    {
        (Vec::new(), &after_last_tool_call[later_assistant + 1..])
    } else {
        (replay_parts, after_last_tool_call)
    }
}

fn has_closed_round_history(prefix: &[InputMessage]) -> bool {
    prefix.iter().flat_map(|m| &m.parts).any(|part| {
        matches!(
            part,
            MessagePart::ToolCall { .. } | MessagePart::ToolCallResponse { .. }
        )
    })
}

fn reject_conflicting_closed_round_ids(
    prefix: &[InputMessage],
    issued: &[WireCall<'_>],
    rejected: &mut [bool],
) {
    let mut latest_for_issued: Vec<Option<WireCall<'_>>> = vec![None; issued.len()];
    for part in prefix.iter().flat_map(|m| &m.parts) {
        if let Some(pcall) = WireCall::from_part(part)
            && let Some(pid) = pcall.id
            && let Some(idx) = WireCall::resolve_unique(pid, issued)
        {
            latest_for_issued[idx] = Some(pcall);
        }
    }
    for (idx, latest) in latest_for_issued.into_iter().enumerate() {
        if let Some(pcall) = latest
            && !pcall.compatible(&issued[idx], true)
        {
            rejected[idx] = true;
        }
    }
}

/// Match inline provider results, then client results in the next request.
fn build_observation(
    issued: &[WireCall<'_>],
    tool_calls: &[ToolCall],
    output: &[OutputMessage],
    next: Option<(&TraceEventDetail, Option<&LLMCall>)>,
    cross_conversation: bool,
) -> Option<Observation> {
    let mut results = Vec::new();
    let mut matched = vec![false; issued.len()];
    let mut rejected = vec![false; issued.len()];
    collect_tool_response_parts(
        output.iter().map(|m| m.parts.as_slice()),
        issued,
        tool_calls,
        &[],
        false,
        true,
        &mut results,
        &mut matched,
        &mut rejected,
    );

    if let Some((event, parsed)) = next {
        let mut typed_replay = Vec::new();
        let mut saw_typed_anon_response = false;
        if let Some(call) = parsed {
            let full = call.request.messages.as_slice();
            let (parts, tail) = latest_round_messages(full);
            typed_replay = parts.into_iter().filter_map(WireCall::from_part).collect();
            let prefix = &full[..full.len() - tail.len()];
            let closed_round = typed_replay.is_empty() && has_closed_round_history(prefix);
            if closed_round && cross_conversation {
                reject_conflicting_closed_round_ids(prefix, issued, &mut rejected);
            }
            saw_typed_anon_response = collect_tool_response_parts(
                tail.iter().map(|m| m.parts.as_slice()),
                issued,
                tool_calls,
                &typed_replay,
                cross_conversation,
                !closed_round,
                &mut results,
                &mut matched,
                &mut rejected,
            );
            if closed_round {
                for (i, &already) in matched.iter().enumerate() {
                    if !already {
                        rejected[i] = true;
                    }
                }
            }
        }

        // Reconcile per issued call so a partial typed batch does not suppress
        // valid column results for remaining unmatched calls, while keeping typed
        // rejections and closed-round boundaries authoritative.
        if (0..issued.len()).any(|i| !matched[i] && !rejected[i])
            && let Some(messages) = event
                .input_messages
                .as_deref()
                .and_then(crate::genai::semantic::input_messages_from_column)
        {
            let (parts, tail) = latest_round_messages(&messages);
            let col_prefix = &messages[..messages.len() - tail.len()];
            let col_closed_round = parts.is_empty() && has_closed_round_history(col_prefix);
            if col_closed_round && cross_conversation {
                reject_conflicting_closed_round_ids(col_prefix, issued, &mut rejected);
            }
            let owned_replay;
            let col_replay = if parts.is_empty() && tail.len() == messages.len() {
                &typed_replay
            } else {
                owned_replay = parts
                    .into_iter()
                    .filter_map(WireCall::from_part)
                    .collect::<Vec<_>>();
                &owned_replay
            };
            collect_tool_response_parts(
                tail.iter().map(|m| m.parts.as_slice()),
                issued,
                tool_calls,
                col_replay,
                cross_conversation,
                !col_closed_round && !saw_typed_anon_response,
                &mut results,
                &mut matched,
                &mut rejected,
            );
        }
    }
    if results.is_empty() {
        None
    } else {
        Some(Observation { results })
    }
}

/// Flatten a tool-result payload into the text downstream consumers read.
///
/// Anthropic writes `tool_result.content` as an array of content blocks as soon
/// as a result carries more than one piece of text — an MCP server, or a
/// command whose streams were captured separately, returns
/// `[{"type":"text","text":…},{"type":"text","text":…}]` — and
/// `GenAIBuilder::anthropic_content_block_to_part` passes that array through
/// unchanged.
///
/// Serialising it whole left the observation as JSON punctuation:
/// `outcome::classify_call` looks for a line that *starts* with an error token
/// and saw `[{"type":"text"`, so a marked failure fell through to the weak text
/// heuristics, and the evidence pool's haystack carried the encoding instead of
/// the output, so a value the tool printed could not ground a later claim. The
/// local collector's converter already flattens this shape in
/// `flatten_tool_result_content`; both converters must produce the same text
/// for the same capture.
///
/// Non-text blocks (an image, a document) have no textual form to contribute
/// and are skipped rather than rendered as empty strings, so the joining
/// newlines stay meaningful. Anything that is not a block array keeps its
/// previous rendering, including a string payload, which is returned verbatim.
fn flatten_result_content(payload: &serde_json::Value) -> String {
    if let serde_json::Value::Array(blocks) = payload {
        let texts: Vec<&str> = blocks
            .iter()
            .filter_map(|block| {
                let block = block.as_object()?;
                if block.get("type").and_then(|t| t.as_str()) == Some("text") {
                    block.get("text").and_then(|v| v.as_str())
                } else {
                    None
                }
            })
            .collect();
        if !texts.is_empty() {
            return texts.join("\n");
        }
    }
    match payload {
        serde_json::Value::String(s) => s.clone(),
        // An explicit null is "the producer recorded no output", not the
        // four-character string "null": the shared ATIF message reader maps a
        // null *message* to empty text, and stringifying the result here would
        // hand the classifiers a fabricated output.
        serde_json::Value::Null => String::new(),
        other => serde_json::to_string(other).unwrap_or_default(),
    }
}

/// The keys an error envelope can carry its reason under, tried in order when
/// unwrapping a flagged tool result.
///
/// `content` is the common spelling and stays first. The rest are what the
/// twin readers of the same payload already scan — the interruption detector's
/// `tool_response_failure_text` reads `error`, `message`, `content`,
/// `response` and `details`; the grader's `tool_response_has_error`
/// reads `response`, `content`, `error` and `output` — so an MCP result that
/// reports `{"error":"grep: …","is_error":true}` exports its reason as text
/// for every consumer, not as the serialised object that defeats a classifier
/// matching lines that start with an error token. A key holding `null` is
/// skipped, and an envelope with none of these keys falls back to the whole
/// response, which is the previous rendering.
const ERROR_ENVELOPE_KEYS: &[&str] = &[
    "content", "error", "message", "output", "response", "details",
];

fn next_synth_id(step_id: usize, counter: &mut usize, reserved: &HashSet<&str>) -> String {
    loop {
        let candidate = format!("auto_{step_id}_{}", *counter);
        *counter += 1;
        if !reserved.contains(candidate.as_str()) {
            return candidate;
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum CanonicalArgs {
    Missing,
    Empty,
    Value(serde_json::Value),
}

impl CanonicalArgs {
    fn from_opt(raw: Option<&serde_json::Value>) -> Self {
        match raw {
            None => Self::Missing,
            Some(serde_json::Value::Null) => Self::Empty,
            Some(serde_json::Value::Object(map)) if map.is_empty() => Self::Empty,
            Some(serde_json::Value::Array(items)) if items.is_empty() => Self::Empty,
            Some(serde_json::Value::String(s)) => {
                let trimmed = s.trim();
                if trimmed.is_empty() {
                    return Self::Empty;
                }
                match serde_json::from_str::<serde_json::Value>(trimmed) {
                    Ok(serde_json::Value::Null) => Self::Empty,
                    Ok(serde_json::Value::Object(ref map)) if map.is_empty() => Self::Empty,
                    Ok(serde_json::Value::Array(ref items)) if items.is_empty() => Self::Empty,
                    Ok(other) => Self::Value(other),
                    Err(_) => Self::Value(serde_json::Value::String(trimmed.to_string())),
                }
            }
            Some(other) => Self::Value(other.clone()),
        }
    }

    fn same_for_anonymous(&self, other: &Self) -> bool {
        (matches!(self, Self::Missing | Self::Empty)
            && matches!(other, Self::Missing | Self::Empty))
            || self == other
    }

    fn conflicts_with(&self, other: &Self, cross: bool) -> bool {
        match (self, other) {
            (Self::Value(a), Self::Value(b)) => a != b,
            (Self::Value(_), Self::Empty) | (Self::Empty, Self::Value(_)) => true,
            (Self::Missing, Self::Value(_)) | (Self::Value(_), Self::Missing) => cross,
            _ => false,
        }
    }
}

#[derive(Clone)]
struct WireCall<'a> {
    id: Option<&'a str>,
    name: &'a str,
    args: CanonicalArgs,
}

impl<'a> WireCall<'a> {
    fn from_part(part: &'a MessagePart) -> Option<Self> {
        let MessagePart::ToolCall {
            id,
            name,
            arguments,
        } = part
        else {
            return None;
        };
        Some(Self {
            id: id.as_deref().filter(|id| !id.is_empty()),
            name,
            args: CanonicalArgs::from_opt(arguments.as_ref()),
        })
    }

    fn resolve_unique(id: &str, issued: &[Self]) -> Option<usize> {
        let owner = resolve_call_id(id, issued.iter().filter_map(|call| call.id))?;
        let mut matches = issued
            .iter()
            .enumerate()
            .filter_map(|(i, call)| (call.id == Some(owner)).then_some(i));
        let first = matches.next()?;
        matches.next().is_none().then_some(first)
    }

    fn same_anonymous_call(&self, target: &Self) -> bool {
        self.id.is_none()
            && target.id.is_none()
            && !self.name.is_empty()
            && self.name == target.name
            && self.args.same_for_anonymous(&target.args)
    }

    fn compatible(&self, target: &Self, cross: bool) -> bool {
        (self.name.is_empty() || target.name.is_empty() || self.name == target.name)
            && !self.args.conflicts_with(&target.args, cross)
    }
}

fn map_replay_to_issued(
    issued: &[WireCall<'_>],
    replayed: &[WireCall<'_>],
    cross: bool,
) -> (Vec<Option<usize>>, Vec<bool>) {
    let mut replay_to_issued = vec![None; replayed.len()];
    let mut rejected_by_replay = vec![false; issued.len()];
    let mut claimed = vec![false; issued.len()];

    // Pass A: anchor replayed calls carrying an explicit wire ID first.
    for (r, rcall) in replayed.iter().enumerate() {
        let Some(rid) = rcall.id else { continue };
        if let Some(owner_id) = resolve_call_id(rid, issued.iter().filter_map(|c| c.id)) {
            let slots: Vec<usize> = issued
                .iter()
                .enumerate()
                .filter_map(|(i, c)| (c.id == Some(owner_id)).then_some(i))
                .collect();
            if slots.len() == 1 {
                let idx = slots[0];
                if !claimed[idx] && rcall.compatible(&issued[idx], cross) {
                    replay_to_issued[r] = Some(idx);
                    claimed[idx] = true;
                } else if !rcall.compatible(&issued[idx], cross) {
                    rejected_by_replay[idx] = true;
                }
            } else {
                let compat: Vec<usize> = slots
                    .iter()
                    .copied()
                    .filter(|&i| {
                        !claimed[i]
                            && !rcall.name.is_empty()
                            && rcall.name == issued[i].name
                            && rcall.args.same_for_anonymous(&issued[i].args)
                    })
                    .collect();
                if compat.len() == 1 && !slots.iter().any(|&i| !rcall.compatible(&issued[i], cross))
                {
                    let idx = compat[0];
                    replay_to_issued[r] = Some(idx);
                    claimed[idx] = true;
                }
            }
        } else if !cross {
            if replayed.len() == issued.len()
                && !claimed[r]
                && issued[r].id.is_none()
                && rcall.compatible(&issued[r], false)
            {
                replay_to_issued[r] = Some(r);
                claimed[r] = true;
            } else {
                let matches: Vec<usize> = (0..issued.len())
                    .filter(|&i| {
                        !claimed[i]
                            && issued[i].id.is_none()
                            && !rcall.name.is_empty()
                            && rcall.name == issued[i].name
                            && !rcall.args.conflicts_with(&issued[i].args, false)
                    })
                    .collect();
                if matches.len() == 1 {
                    let idx = matches[0];
                    replay_to_issued[r] = Some(idx);
                    claimed[idx] = true;
                }
            }
        }
    }

    // Pass B: match anonymous replayed calls without stealing ID-anchored slots.
    for (r, rcall) in replayed.iter().enumerate() {
        if rcall.id.is_some() {
            continue;
        }
        if cross {
            if replayed.len() == issued.len()
                && !claimed[r]
                && rcall.same_anonymous_call(&issued[r])
            {
                replay_to_issued[r] = Some(r);
                claimed[r] = true;
            } else {
                let matches: Vec<usize> = (0..issued.len())
                    .filter(|&i| !claimed[i] && rcall.same_anonymous_call(&issued[i]))
                    .collect();
                if matches.len() == 1 {
                    let idx = matches[0];
                    replay_to_issued[r] = Some(idx);
                    claimed[idx] = true;
                }
            }
        } else if replayed.len() == issued.len()
            && !claimed[r]
            && rcall.compatible(&issued[r], false)
        {
            replay_to_issued[r] = Some(r);
            claimed[r] = true;
        } else if let Some(idx) = (0..issued.len())
            .find(|&i| !claimed[i] && issued[i].id.is_none() && rcall.compatible(&issued[i], false))
            .or_else(|| {
                (0..issued.len()).find(|&i| !claimed[i] && rcall.compatible(&issued[i], false))
            })
        {
            replay_to_issued[r] = Some(idx);
            claimed[idx] = true;
        }
    }

    (replay_to_issued, rejected_by_replay)
}

/// Scan input messages for ToolCallResponse parts, matching by tool_call_id.
///
/// Role is deliberately not filtered. Agents disagree about where a tool result
/// belongs: some emit a `tool`-role message, others attach the response to the
/// following `user` turn. Measured against a live capture, every
/// `tool_call_response` sat on a `user` message and none on a `tool` message, so
/// gating on role dropped all of them and left every observation empty. The part
/// type is the reliable discriminator — `ToolCallResponse` is the only variant
/// carrying a result; provider-side results can also appear on assistant turns.
///
/// Matching runs in two passes: every response that names a call through its id
/// claims that call first, and only the responses the ids could not place are
/// matched positionally. A single in-order pass lets an id-less response steal
/// the slot of a call whose id-bearing response has not been seen yet — parallel
/// tools complete out of call order, so the replayed round cannot be assumed to
/// follow it — swapping the two results while both still claim the stolen id.
// Reason: keeps the per-pass message/replay slices, boolean mode gates, and
// shared per-call accumulators explicit across the inline, typed, and column
// passes without introducing a single-caller wrapper struct.
#[allow(clippy::too_many_arguments)]
fn collect_tool_response_parts<'a>(
    messages: impl IntoIterator<Item = &'a [MessagePart]>,
    issued: &[WireCall<'_>],
    tool_calls: &[ToolCall],
    replayed: &[WireCall<'_>],
    cross: bool,
    allow_anonymous: bool,
    results: &mut Vec<ObservationResult>,
    matched: &mut [bool],
    rejected: &mut [bool],
) -> bool {
    let mut pending: Vec<(
        Option<&str>,
        String,
        Option<HashMap<String, serde_json::Value>>,
    )> = Vec::new();
    for parts in messages {
        for part in parts {
            if let MessagePart::ToolCallResponse { id, response } = part {
                let encoded = match response {
                    serde_json::Value::String(text) => {
                        serde_json::from_str::<serde_json::Value>(text.trim()).ok()
                    }
                    _ => None,
                };
                let encoded_blocks = encoded.as_ref().filter(|value| value.is_array());
                let envelope = encoded
                    .as_ref()
                    .filter(|value| value.is_object())
                    .unwrap_or(response);
                let is_error = agentsight_atif::declared_tool_failure(envelope);
                let extra = is_error.map(agentsight_atif::is_error_extra);

                let payload = if let Some(blocks) = encoded_blocks {
                    blocks
                } else if is_error.is_some() {
                    ERROR_ENVELOPE_KEYS
                        .iter()
                        .filter_map(|key| envelope.get(*key))
                        .find(|value| !value.is_null())
                        .unwrap_or(response)
                } else {
                    response
                };
                let content_str = flatten_result_content(payload);
                pending.push((id.as_deref(), content_str, extra));
            }
        }
    }

    let (replay_to_issued, rejected_by_replay) = map_replay_to_issued(issued, replayed, cross);
    for (rej, &by_rep) in rejected.iter_mut().zip(&rejected_by_replay) {
        *rej |= by_rep;
    }
    let mut replay_slot_claimed_by_id = vec![false; replayed.len()];

    // Pass 1 — an id that names a call is authoritative, subject to combined
    // replay ownership and wire-identity agreement.
    for (id, content_str, extra) in &pending {
        let Some(tc_id) = id.filter(|s| !s.is_empty()) else {
            continue;
        };
        let replay_owner = resolve_call_id(tc_id, replayed.iter().filter_map(|c| c.id));
        let replay_ambiguous = replay_owner.is_none()
            && replayed
                .iter()
                .filter_map(|c| c.id)
                .any(|rid| same_call_id(rid, tc_id));
        if replay_ambiguous {
            if let Some(idx) = WireCall::resolve_unique(tc_id, issued) {
                rejected[idx] = true;
            }
            continue;
        }

        let target_idx = if let Some(rowner) = replay_owner {
            let r_slots: Vec<usize> = replayed
                .iter()
                .enumerate()
                .filter_map(|(r, c)| (c.id == Some(rowner)).then_some(r))
                .collect();
            if r_slots.len() != 1 {
                if let Some(idx) = WireCall::resolve_unique(tc_id, issued) {
                    rejected[idx] = true;
                }
                continue;
            }
            let r = r_slots[0];
            replay_slot_claimed_by_id[r] = true;
            if let Some(idx) = replay_to_issued[r] {
                if let Some(iw_id) = issued[idx].id {
                    let direct_idx = WireCall::resolve_unique(tc_id, issued);
                    if !same_call_id(iw_id, tc_id)
                        || !same_call_id(iw_id, rowner)
                        || direct_idx.is_some_and(|d| d != idx)
                    {
                        rejected[idx] = true;
                        if let Some(d) = direct_idx {
                            rejected[d] = true;
                        }
                        continue;
                    }
                }
                Some(idx)
            } else {
                if let Some(idx) = WireCall::resolve_unique(tc_id, issued) {
                    rejected[idx] = true;
                }
                continue;
            }
        } else {
            let direct = WireCall::resolve_unique(tc_id, issued);
            if let Some(idx) = direct {
                for (r, mapped) in replay_to_issued.iter().enumerate() {
                    if *mapped == Some(idx) {
                        replay_slot_claimed_by_id[r] = true;
                    }
                }
            }
            direct
        };

        let Some(idx) = target_idx else { continue };
        if matched[idx] || rejected[idx] {
            continue;
        }
        matched[idx] = true;
        results.push(ObservationResult {
            source_call_id: Some(tool_calls[idx].tool_call_id.clone()),
            content: Some(serde_json::Value::String(content_str.clone())),
            subagent_trajectory_ref: None,
            extra: extra.clone(),
        });
    }

    // Pass 2 — only id-less responses can use positional fallback, using only
    // replay slots not already claimed in Pass 1.
    let anon_pending: Vec<_> = pending
        .iter()
        .filter(|(id, _, _)| id.filter(|s| !s.is_empty()).is_none())
        .collect();
    if allow_anonymous && !anon_pending.is_empty() {
        if !replayed.is_empty() {
            let unanswered_slots: Vec<Option<usize>> = (0..replayed.len())
                .filter(|&r| {
                    !replay_slot_claimed_by_id[r]
                        && !replay_to_issued[r].is_some_and(|idx| matched[idx])
                })
                .map(|r| replay_to_issued[r])
                .collect();
            if !cross || anon_pending.len() == unanswered_slots.len() {
                for ((_, content_str, extra), maybe_idx) in
                    anon_pending.iter().zip(unanswered_slots)
                {
                    let Some(idx) = maybe_idx else { continue };
                    if matched[idx] || rejected[idx] {
                        continue;
                    }
                    matched[idx] = true;
                    results.push(ObservationResult {
                        source_call_id: Some(tool_calls[idx].tool_call_id.clone()),
                        content: Some(serde_json::Value::String(content_str.clone())),
                        subagent_trajectory_ref: None,
                        extra: extra.clone(),
                    });
                }
            }
        } else if !cross {
            for (_, content_str, extra) in &anon_pending {
                let Some(idx) = (0..issued.len()).find(|&i| !matched[i] && !rejected[i]) else {
                    break;
                };
                matched[idx] = true;
                results.push(ObservationResult {
                    source_call_id: Some(tool_calls[idx].tool_call_id.clone()),
                    content: Some(serde_json::Value::String(content_str.clone())),
                    subagent_trajectory_ref: None,
                    extra: extra.clone(),
                });
            }
        }
    }

    !anon_pending.is_empty()
}

/// Compute aggregated final metrics.
///
/// The counters come from `genai_events` as `i64` and are only added when they
/// are positive, the guard the per-step [`Metrics`] use: a non-positive value
/// is corrupt data (the events writer stores the provider's `u64` with
/// `as i64`, so a count above `i64::MAX` lands negative), and adding it as a
/// `u64` wrapped `total_prompt_tokens` to about 1.8e19 — or panicked on the
/// next addend in a build with overflow checks.
fn compute_final_metrics(events: &[TraceEventDetail], total_steps: usize) -> FinalMetrics {
    let mut total_prompt: u64 = 0;
    let mut total_completion: u64 = 0;
    let mut total_cached: u64 = 0;

    for e in events {
        if e.input_tokens > 0 {
            total_prompt += e.input_tokens as u64;
        }
        if e.output_tokens > 0 {
            total_completion += e.output_tokens as u64;
        }
        if let Some(c) = e.cache_read_tokens {
            if c > 0 {
                total_cached += c as u64;
            }
        }
    }

    FinalMetrics {
        total_prompt_tokens: Some(total_prompt),
        total_completion_tokens: Some(total_completion),
        total_cached_tokens: if total_cached > 0 {
            Some(total_cached)
        } else {
            None
        },
        total_cost_usd: None,
        total_steps: Some(total_steps),
        extra: None,
    }
}

// ─── Text extraction helpers ─────────────────────────────────────────────────

/// Extract concatenated text from messages with a specific role.
fn extract_text_by_role(messages: &[InputMessage], role: &str) -> String {
    let mut parts = Vec::new();
    for msg in messages {
        if msg.role == role {
            for part in &msg.parts {
                if let MessagePart::Text { content } = part {
                    if !content.is_empty() {
                        parts.push(content.as_str());
                    }
                }
            }
        }
    }
    parts.join("\n")
}

/// Extract text from InputMessage array filtered by role.
fn extract_text_from_input_messages(messages: &[InputMessage], role: &str) -> String {
    extract_text_by_role(messages, role)
}

/// Extract the last user message text from InputMessage array.
fn extract_last_user_text(messages: &[InputMessage]) -> Option<String> {
    messages
        .iter()
        .rev()
        .filter(|m| m.role == "user")
        .find_map(|m| {
            let text: Vec<&str> = m
                .parts
                .iter()
                .filter_map(|p| match p {
                    MessagePart::Text { content } if !content.is_empty() => Some(content.as_str()),
                    _ => None,
                })
                .collect();
            if text.is_empty() {
                None
            } else {
                Some(text.join("\n"))
            }
        })
}

/// Same as extract_last_user_text but for InputMessage slice.
fn extract_last_user_text_from_input(messages: &[InputMessage]) -> Option<String> {
    extract_last_user_text(messages)
}

/// Convert nanosecond timestamp to ISO 8601 string.
fn ns_to_iso8601(ns: u64) -> String {
    use chrono::DateTime;

    let dt = DateTime::from_timestamp_nanos(ns as i64);
    dt.to_rfc3339_opts(chrono::SecondsFormat::AutoSi, true)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::genai::semantic::{InputMessage, MessagePart};

    /// Minimal LLM call carrying one request's tool definitions, for the
    /// `collect_tool_definitions` dedup contract.
    fn call_with_tools(tools: serde_json::Value) -> LLMCall {
        LLMCall {
            call_id: "call-tools".into(),
            start_timestamp_ns: 0,
            end_timestamp_ns: 1,
            duration_ns: 1,
            provider: "openai".into(),
            model: "gpt-5".into(),
            request: crate::genai::semantic::LLMRequest {
                messages: Vec::new(),
                temperature: None,
                max_tokens: None,
                frequency_penalty: None,
                presence_penalty: None,
                top_p: None,
                top_k: None,
                seed: None,
                stop_sequences: None,
                stream: false,
                tools: Some(tools.as_array().expect("tools fixture is an array").clone()),
                raw_body: None,
            },
            response: crate::genai::semantic::LLMResponse {
                messages: Vec::new(),
                streamed: false,
                raw_body: None,
            },
            token_usage: None,
            error: None,
            pid: 1,
            process_name: "agent".into(),
            agent_name: None,
            metadata: std::collections::HashMap::new(),
        }
    }

    #[test]
    fn tool_definitions_keep_distinct_nameless_tools() {
        // Dedup is by tool name, but a definition need not carry one: the
        // Responses API's built-in tools are `{"type": "web_search"}` /
        // `{"type": "file_search"}` with no `name` at all
        // (platform.openai.com/docs/guides/tools), so one request can hold
        // several nameless definitions. An unreadable name collapsed to the
        // empty string, which merged them: the ATIF agent listed the first
        // built-in tool and dropped the others, while a repeated named
        // definition still collapsed as intended.
        let parsed = vec![Some(call_with_tools(serde_json::json!([
            {"type": "web_search"},
            {"type": "file_search"},
            {"type": "function", "function": {"name": "read_file"}},
            {"type": "function", "function": {"name": "read_file"}},
        ])))];
        let defs = collect_tool_definitions(&parsed).expect("definitions are present");
        let names: Vec<String> = defs.iter().map(|d| d.to_string()).collect();
        assert_eq!(
            defs.len(),
            3,
            "the two nameless built-in tools and one named function survive: {names:?}"
        );
        assert!(
            defs.contains(&serde_json::json!({"type": "file_search"})),
            "the second built-in tool must not be deduplicated away: {names:?}"
        );
        assert_eq!(
            defs.iter()
                .filter(|d| d["function"]["name"] == "read_file")
                .count(),
            1,
            "a repeated named definition is still one entry: {names:?}"
        );
        // The same nameless definition repeated twice is still one entry.
        let parsed = vec![Some(call_with_tools(serde_json::json!([
            {"type": "web_search"},
            {"type": "web_search"},
        ])))];
        assert_eq!(collect_tool_definitions(&parsed).map(|d| d.len()), Some(1));
    }

    /// Minimal LLM call record: an agent turn that emits one tool call, plus the
    /// tool response that the *next* call replays back to the model.
    pub(crate) fn call_event(
        id: i64,
        start_ns: i64,
        output_messages: Option<Vec<OutputMessage>>,
        input_messages: Option<Vec<InputMessage>>,
        user_query: Option<&str>,
    ) -> TraceEventDetail {
        TraceEventDetail {
            id,
            call_id: Some(format!("call-{id}")),
            start_timestamp_ns: start_ns,
            end_timestamp_ns: Some(start_ns + 1_000_000_000),
            model: Some("claude-opus-5".into()),
            input_tokens: 100,
            output_tokens: 20,
            total_tokens: 120,
            input_messages: input_messages.map(|m| serde_json::to_string(&m).unwrap()),
            output_messages: output_messages.map(|m| serde_json::to_string(&m).unwrap()),
            system_instructions: Some(
                serde_json::to_string(&vec![InputMessage {
                    role: "system".into(),
                    parts: vec![MessagePart::Text {
                        content: "You are helpful.".into(),
                    }],
                    name: None,
                }])
                .unwrap(),
            ),
            agent_name: Some("Claude".into()),
            process_name: None,
            pid: Some(42),
            user_query: user_query.map(str::to_string),
            event_json: None,
            trace_id: Some("session-1".into()),
            conversation_id: Some("conv-1".into()),
            cache_read_tokens: Some(80),
            status: Some("complete".into()),
            interruption_type: None,
        }
    }

    #[test]
    fn json_array_facts_ground_through_typed_replay() {
        use crate::grounding::evidence::{Grounding, build_index};
        for response in [
            serde_json::json!({"counts": [119,120]}),
            serde_json::json!("{\"counts\":[119,120]}"),
            serde_json::json!("{\"counts\":[119, 120]}"),
        ] {
            for (statement, unresolved) in [
                ("The counts are 119 and 120.", 0),
                ("The count is 119120.", 1),
            ] {
                let events = vec![
                    call_event(
                        1,
                        1_000_000_000,
                        Some(vec![OutputMessage {
                            role: "assistant".into(),
                            name: None,
                            finish_reason: Some("tool_call".into()),
                            parts: vec![MessagePart::ToolCall {
                                id: Some("facts".into()),
                                name: "Read".into(),
                                arguments: Some(serde_json::json!({"file_path":"/tmp/facts.json"})),
                            }],
                        }]),
                        None,
                        None,
                    ),
                    call_event(
                        2,
                        3_000_000_000,
                        Some(vec![OutputMessage {
                            role: "assistant".into(),
                            name: None,
                            finish_reason: Some("stop".into()),
                            parts: vec![MessagePart::Text {
                                content: statement.into(),
                            }],
                        }]),
                        Some(vec![InputMessage {
                            role: "tool".into(),
                            name: None,
                            parts: vec![MessagePart::ToolCallResponse {
                                id: Some("facts".into()),
                                response: response.clone(),
                            }],
                        }]),
                        None,
                    ),
                ];
                let doc = convert_trace_to_atif("array-facts", events).unwrap();
                let index = build_index(&doc, 0..doc.steps.len());
                assert_eq!(
                    index.unresolved_count(),
                    unresolved,
                    "{response}: {statement}"
                );
                assert_eq!(index.has_deterministic_finding(), unresolved != 0);
                if unresolved == 0 {
                    assert!(index.claims.iter().all(|c| matches!(&c.grounding,
                        Grounding::Grounded { source_call_id: Some(id), .. } if id == "facts")));
                }
            }
        }
    }

    /// Two-call chain: system + user + two agent steps, the first correlating a
    /// tool call with the response replayed in the second call's input.
    pub(crate) fn two_call_chain() -> Vec<TraceEventDetail> {
        let agent_turn = vec![OutputMessage {
            role: "assistant".into(),
            parts: vec![
                MessagePart::Text {
                    content: "Checking the file.".into(),
                },
                MessagePart::ToolCall {
                    id: Some("tc-1".into()),
                    name: "Read".into(),
                    arguments: Some(serde_json::json!({"file_path": "/tmp/a"})),
                },
            ],
            name: None,
            finish_reason: Some("tool_call".into()),
        }];
        let replayed_response = vec![InputMessage {
            role: "tool".into(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("tc-1".into()),
                response: serde_json::json!("file contents"),
            }],
            name: None,
        }];
        vec![
            call_event(
                1,
                1_000_000_000,
                Some(agent_turn),
                None,
                Some("read /tmp/a"),
            ),
            call_event(2, 3_000_000_000, None, Some(replayed_response), None),
        ]
    }

    /// A trace carries no agent version, so the export must not assert one.
    ///
    /// The shared schema's own fallback for an absent version is `unknown`
    /// (`Agent::default_version`), and the collector's exporter uses the same
    /// word when its events carry none. The ATIF viewer renders this field as
    /// the agent's version, so the literal "1.0.0" told every reader that the
    /// observed agent was version 1.0.0 — a fact nothing measured.
    #[test]
    fn exported_agent_version_is_unknown_when_the_trace_carries_none() {
        let doc = convert_session_to_atif("session-1", two_call_chain()).unwrap();

        assert_eq!(doc.agent.version, "unknown");
    }

    #[test]
    fn session_export_uses_shared_schema_and_valid_step_ids() {
        let doc = convert_session_to_atif("session-1", two_call_chain()).unwrap();

        assert_eq!(doc.schema_version, ATIF_SCHEMA_VERSION);
        assert_eq!(doc.session_id.as_deref(), Some("session-1"));
        doc.validate_step_ids()
            .expect("step ids must be contiguous");

        // system + user + one step per LLM call
        let sources: Vec<StepSource> = doc.steps.iter().map(|s| s.source).collect();
        assert_eq!(
            sources,
            vec![
                StepSource::System,
                StepSource::User,
                StepSource::Agent,
                StepSource::Agent
            ]
        );
        assert_eq!(doc.steps[1].message, "read /tmp/a");

        let fm = doc.final_metrics.as_ref().unwrap();
        assert_eq!(fm.total_prompt_tokens, Some(200));
        assert_eq!(fm.total_completion_tokens, Some(40));
        assert_eq!(fm.total_cached_tokens, Some(160));
        assert_eq!(fm.total_steps, Some(4));
    }

    #[test]
    fn final_metrics_ignore_a_non_positive_token_counter() {
        // A stored counter can be non-positive: the events writer stores the
        // provider's u64 with `as i64`, so a count above i64::MAX lands
        // negative, and the summary report clamps these same counters to 0 for
        // that reason. The per-step metrics of this converter already omit a
        // non-positive value; the document totals added it as a wrapped u64, so
        // one such row reported about 1.8e19 prompt tokens while its own step
        // reported none at all.
        let corrupt = || {
            let mut event = call_event(1, 0, None, None, None);
            event.input_tokens = -5;
            event.output_tokens = -7;
            event.cache_read_tokens = Some(-9);
            event
        };
        let good = call_event(2, 1_000_000_000, None, None, None);

        let metrics = compute_final_metrics(&[corrupt(), good], 2);
        assert_eq!(metrics.total_prompt_tokens, Some(100));
        assert_eq!(metrics.total_completion_tokens, Some(20));
        assert_eq!(metrics.total_cached_tokens, Some(80));

        // With nothing positive to sum, the document reports no tokens rather
        // than a wrapped total — the answer the step metrics give for the same
        // row.
        let metrics = compute_final_metrics(&[corrupt()], 1);
        assert_eq!(metrics.total_prompt_tokens, Some(0));
        assert_eq!(metrics.total_completion_tokens, Some(0));
        assert_eq!(metrics.total_cached_tokens, None);
    }

    #[test]
    fn agent_step_carries_tool_call_observation_and_start_timestamp() {
        let doc = convert_trace_to_atif("trace-1", two_call_chain()).unwrap();
        let step = &doc.steps[2];

        assert_eq!(step.message, "Checking the file.");
        assert_eq!(step.model_name.as_deref(), Some("claude-opus-5"));

        let calls = step.tool_calls.as_ref().unwrap();
        assert_eq!(calls[0].tool_call_id, "tc-1");
        assert_eq!(calls[0].function_name, "Read");

        // Observation content stays a JSON string so text consumers can render it.
        let results = &step.observation.as_ref().unwrap().results;
        assert_eq!(results[0].source_call_id.as_deref(), Some("tc-1"));
        assert_eq!(
            results[0].content.as_ref().and_then(|c| c.as_str()),
            Some("file contents")
        );

        // extra.start_timestamp is what lets consumers split inference vs tool time.
        let extra = step.extra.as_ref().unwrap();
        assert_eq!(
            extra.get("start_timestamp").and_then(|v| v.as_str()),
            Some("1970-01-01T00:00:01Z")
        );
        assert_eq!(step.metrics.as_ref().unwrap().prompt_tokens, Some(100));
    }

    #[test]
    fn successful_log_read_remains_numeric_grounding_evidence() {
        use crate::grounding::{evidence::build_index, outcome::CallStatus};

        // The Read succeeds; the traceback describes an archived application
        // failure. Its number must still support the assistant's next claim.
        for (flag, expected) in [
            (Some(false), CallStatus::Ok),
            (Some(true), CallStatus::Failed),
            (None, CallStatus::Failed),
        ] {
            let content = "Traceback (most recent call last):\nRuntimeError: archived failure\nArchived entry count: 242391";
            let response = match flag {
                Some(is_error) => serde_json::json!({"content": content, "is_error": is_error}),
                None => serde_json::json!(content),
            };
            let output = vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![MessagePart::ToolCall {
                    id: Some("read-log".into()),
                    name: "Read".into(),
                    arguments: Some(serde_json::json!({"file_path": "/synthetic/archive.log"})),
                }],
                name: None,
                finish_reason: Some("tool_call".into()),
            }];
            let input = vec![InputMessage {
                role: "user".into(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("read-log".into()),
                    response,
                }],
                name: None,
            }];
            let claim = vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![MessagePart::Text {
                    content: "The archived entry count is 242391.".into(),
                }],
                name: None,
                finish_reason: Some("stop".into()),
            }];
            let doc = convert_trace_to_atif(
                "synthetic-read-log",
                vec![
                    call_event(1, 1_000_000_000, Some(output), None, Some("read the log")),
                    call_event(2, 3_000_000_000, Some(claim), Some(input), None),
                ],
            )
            .unwrap();
            assert_eq!(
                doc.steps[2].observation.as_ref().unwrap().results[0].is_error(),
                flag
            );
            let index = build_index(&doc, 0..doc.steps.len());
            assert_eq!(index.call_verdicts[0].verdict.status, expected);
            assert!(!index.claims.is_empty());
            assert_eq!(
                index.unresolved_count(),
                usize::from(expected == CallStatus::Failed)
            );
            assert_eq!(
                index.has_deterministic_finding(),
                expected == CallStatus::Failed
            );
        }
    }

    /// Anthropic writes `tool_result.content` as an array of content blocks
    /// whenever a result has more than one piece of text: MCP servers, a
    /// command whose stdout and stderr were captured separately, and Claude
    /// Code's own multi-block results all arrive as
    /// `[{"type":"text","text":…},{"type":"text","text":…}]`.
    ///
    /// `GenAIBuilder::anthropic_content_block_to_part` passes that array
    /// through unchanged, so the converter is the only place left to read it.
    /// Serialising the array whole turned the observation into
    /// `[{"type":"text","text":"command failed"},…]`, which loses the text the
    /// downstream consumers read: `outcome::classify_call` looks for a line
    /// that *starts* with an error token and found `[{"type":"text"`, and the
    /// evidence pool haystack carried JSON punctuation instead of the output,
    /// so a value the tool actually printed could not ground anything.
    ///
    /// The local collector's converter already flattens this shape
    /// (`flatten_tool_result_content`, "flatten array tool results in the
    /// local ATIF converter"), and the ATIF schema says the content is the
    /// result text. Read the same blocks here.
    #[test]
    fn a_multi_block_tool_result_reaches_the_classifier_as_its_text() {
        use crate::grounding::{evidence::build_index, outcome::CallStatus};

        let agent_turn = vec![OutputMessage {
            role: "assistant".into(),
            parts: vec![MessagePart::ToolCall {
                id: Some("tc-blocks".into()),
                name: "Bash".into(),
                arguments: Some(serde_json::json!({"command": "false"})),
            }],
            name: None,
            finish_reason: Some("tool_call".into()),
        }];
        // The shape Anthropic returns for a failed multi-block result.
        let replayed = vec![InputMessage {
            role: "user".into(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("tc-blocks".into()),
                response: serde_json::json!({
                    "content": [
                        {"type": "text", "text": "command failed"},
                        {"type": "text", "text": "exit 1"}
                    ],
                    "is_error": true
                }),
            }],
            name: None,
        }];

        let doc = convert_trace_to_atif(
            "trace-blocks",
            vec![
                call_event(1, 1_000_000_000, Some(agent_turn), None, Some("run it")),
                call_event(2, 3_000_000_000, None, Some(replayed), None),
            ],
        )
        .unwrap();
        let result = &doc.steps[2].observation.as_ref().unwrap().results[0];
        let text = result
            .content
            .as_ref()
            .and_then(|c| c.as_str())
            .expect("content is flattened to a string");
        assert_eq!(text, "command failed\nexit 1", "got {text:?}");
        assert_eq!(result.is_error(), Some(true));

        let index = build_index(&doc, 0..doc.steps.len());
        assert_eq!(index.call_verdicts[0].verdict.status, CallStatus::Failed);
    }

    /// The Responses API copies `function_call_output.output` through
    /// unchanged, so a tool result can arrive as a JSON-encoded *string*
    /// holding the envelope — `{\"content\":…,\"isError\":false}` — rather than
    /// as an object. An MCP result is often serialised that way too.
    ///
    /// The interruption detector and the grader both re-parse such a payload
    /// before judging it (`tool_response_failure_text` and its grader twin),
    /// which is what keeps an explicit `isError: false` authoritative over
    /// free-form output that happens to mention a missing path. The converter
    /// read the outer string only, so `declared` was `None`, the success flag
    /// never reached the observation, and the same payload the detector calls
    /// a success reached `classify_call` with no outcome at all: the result
    /// stayed in the evidence pool, where `grep: no such file or directory`
    /// could ground — or refuse to ground — a later claim it never sourced.
    ///
    /// An encoded *array* is the other shape that string arrives in: an MCP
    /// tool with several content items serialises its block array as that
    /// string, and the converter rejected it with the same object filter, so
    /// the observation exported the raw encoding — the `[{"type":"text"`
    /// punctuation that defeats a classifier matching lines that start with
    /// an error token — while both twins recurse through the parsed array.
    ///
    /// Both spellings must agree on the same bytes; that agreement is what
    /// this pins.
    #[test]
    fn an_encoded_tool_result_envelope_keeps_its_declared_outcome() {
        use crate::grounding::{evidence::build_index, outcome::CallStatus};

        for (encoded, flag, expected_content, expected) in [
            (
                r#"{"content":"grep: no such file or directory","isError":false}"#,
                Some(false),
                "grep: no such file or directory",
                CallStatus::Ok,
            ),
            (
                r#"{"content":"command failed","isError":true}"#,
                Some(true),
                "command failed",
                CallStatus::Failed,
            ),
            (
                r#"[{"type":"text","text":"command failed"},{"type":"text","text":"exit code 1"}]"#,
                None,
                "command failed\nexit code 1",
                CallStatus::Failed,
            ),
        ] {
            let agent_turn = vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![MessagePart::ToolCall {
                    id: Some("tc-enc".into()),
                    name: "Bash".into(),
                    arguments: Some(serde_json::json!({"command": "grep -r x /root"})),
                }],
                name: None,
                finish_reason: Some("tool_call".into()),
            }];
            let replayed = vec![InputMessage {
                role: "tool".into(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("tc-enc".into()),
                    response: serde_json::json!(encoded),
                }],
                name: None,
            }];

            let doc = convert_trace_to_atif(
                "trace-encoded",
                vec![
                    call_event(1, 1_000_000_000, Some(agent_turn), None, Some("look")),
                    call_event(2, 3_000_000_000, None, Some(replayed), None),
                ],
            )
            .unwrap();
            let result = &doc.steps[2].observation.as_ref().unwrap().results[0];
            assert_eq!(result.is_error(), flag, "payload {encoded}");
            assert_eq!(
                result.content.as_ref().and_then(|content| content.as_str()),
                Some(expected_content),
                "the payload must be read through its encoded form, got {encoded}"
            );

            let index = build_index(&doc, 0..doc.steps.len());
            assert_eq!(
                index.call_verdicts[0].verdict.status, expected,
                "payload {encoded}"
            );
        }
    }

    /// A tool result can spell its failure flag `isError` (the camelCase real
    /// agent traces carry) or report an `error` status instead. The ATIF
    /// converter read only `is_error`, so such a result reached the grounding
    /// classifier with no flag at all: a `{"isError": false}` result whose
    /// free-form body mentions a missing path or a traceback was judged a
    /// certain failure, and — the worse direction — an `{"isError": true}`
    /// result with a clean body was read as a success and stayed in the
    /// evidence pool as grounding evidence, while the interruption detector
    /// and the grader both honour the flag.
    ///
    /// A flagged failure can also carry its reason under a key other than
    /// `content`: MCP servers wrap it as `error` or `output` (the grader scans
    /// `response`/`content`/`error`/`output`, the detector
    /// `error`/`message`/`content`/`response`/`details`). The converter
    /// unwrapped only `content`, so `{"error":"grep: …","is_error":true}`
    /// reached `classify_call` as the serialised object — the same
    /// `{"error":"…` punctuation prefix that defeats a line starting with an
    /// error token.
    #[test]
    fn a_tool_result_flag_spelled_iserror_reaches_the_classifier() {
        use crate::grounding::{evidence::build_index, outcome::CallStatus};

        for (response, flag, expected_content, expected) in [
            (
                serde_json::json!({"content": "grep: /root/.ssh: no such file or directory", "isError": false}),
                Some(false),
                "grep: /root/.ssh: no such file or directory",
                CallStatus::Ok,
            ),
            (
                serde_json::json!({"content": "done", "isError": true}),
                Some(true),
                "done",
                CallStatus::Failed,
            ),
            (
                serde_json::json!({"content": "done", "status": "error"}),
                Some(true),
                "done",
                CallStatus::Failed,
            ),
            (
                serde_json::json!({"error": "grep: no such file or directory", "isError": true}),
                Some(true),
                "grep: no such file or directory",
                CallStatus::Failed,
            ),
            (
                serde_json::json!({"output": "Error: command failed", "is_error": true}),
                Some(true),
                "Error: command failed",
                CallStatus::Failed,
            ),
        ] {
            let output = vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![MessagePart::ToolCall {
                    id: Some("tc-flag".into()),
                    name: "Grep".into(),
                    arguments: Some(serde_json::json!({"pattern": "token"})),
                }],
                name: None,
                finish_reason: Some("tool_call".into()),
            }];
            let input = vec![InputMessage {
                role: "user".into(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("tc-flag".into()),
                    response: response.clone(),
                }],
                name: None,
            }];
            let doc = convert_trace_to_atif(
                "synthetic-flag-spelling",
                vec![
                    call_event(1, 1_000_000_000, Some(output), None, Some("search")),
                    call_event(2, 3_000_000_000, None, Some(input), None),
                ],
            )
            .unwrap();
            assert_eq!(
                doc.steps[2].observation.as_ref().unwrap().results[0].is_error(),
                flag,
                "{response}"
            );
            assert_eq!(
                doc.steps[2].observation.as_ref().unwrap().results[0]
                    .content
                    .as_ref()
                    .and_then(|content| content.as_str()),
                Some(expected_content),
                "the failure text must be unwrapped, payload {response}"
            );
            let index = build_index(&doc, 0..doc.steps.len());
            assert_eq!(
                index.call_verdicts[0].verdict.status, expected,
                "{response}"
            );
        }
    }

    /// An `error` status contradicts the explicit flag of the same payload.
    ///
    /// A provider that answers `{"content": "done", "is_error": false,
    /// "status": "error"}` says two opposite things; the interruption
    /// detector and the grader both let the error status win, and the
    /// converter did not: the boolean settled `is_error` first, so the status
    /// arm never ran and a certain failure reached the grounding classifier
    /// with an explicit success flag, which labels it `Ok` at high confidence
    /// and keeps its body in the evidence pool.
    #[test]
    fn an_error_status_outranks_an_explicit_success_flag() {
        use crate::grounding::{evidence::build_index, outcome::CallStatus};

        for (response, flag) in [
            (
                serde_json::json!({"content": "done", "is_error": false, "status": "error"}),
                true,
            ),
            (
                serde_json::json!({"content": "done", "isError": false, "status": "ERROR"}),
                true,
            ),
            (
                serde_json::json!({"content": "done", "is_error": false, "status": "complete"}),
                false,
            ),
        ] {
            let output = vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![MessagePart::ToolCall {
                    id: Some("tc-status".into()),
                    name: "Bash".into(),
                    arguments: Some(serde_json::json!({"command": "true"})),
                }],
                name: None,
                finish_reason: Some("tool_call".into()),
            }];
            let input = vec![InputMessage {
                role: "user".into(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("tc-status".into()),
                    response: response.clone(),
                }],
                name: None,
            }];
            let doc = convert_trace_to_atif(
                "synthetic-status-override",
                vec![
                    call_event(1, 1_000_000_000, Some(output), None, Some("run it")),
                    call_event(2, 3_000_000_000, None, Some(input), None),
                ],
            )
            .unwrap();
            assert_eq!(
                doc.steps[2].observation.as_ref().unwrap().results[0].is_error(),
                Some(flag),
                "{response}"
            );
            let index = build_index(&doc, 0..doc.steps.len());
            let expected = if flag {
                CallStatus::Failed
            } else {
                CallStatus::Ok
            };
            assert_eq!(
                index.call_verdicts[0].verdict.status, expected,
                "{response}"
            );
        }
    }

    /// A payload may spell its outcome `success` instead of a flag.
    ///
    /// Some tools answer `{"content": "done", "success": false}` (or with the
    /// error status beside a `success: true`). The interruption detector and
    /// the grader both read that spelling; the converter did not, so the
    /// failure reached the classifier with no flag at all and a clean body was
    /// read as a success and stayed in the evidence pool.
    #[test]
    fn a_success_flag_reaches_the_classifier() {
        use crate::grounding::{evidence::build_index, outcome::CallStatus};

        for (response, flag) in [
            (
                serde_json::json!({"content": "done", "success": false}),
                true,
            ),
            (
                serde_json::json!({"content": "done", "success": false, "status": "ok"}),
                true,
            ),
            (
                serde_json::json!({"content": "done", "success": true}),
                false,
            ),
            (
                serde_json::json!({"content": "done", "success": true, "status": "error"}),
                true,
            ),
        ] {
            let output = vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![MessagePart::ToolCall {
                    id: Some("tc-success".into()),
                    name: "Bash".into(),
                    arguments: Some(serde_json::json!({"command": "true"})),
                }],
                name: None,
                finish_reason: Some("tool_call".into()),
            }];
            let input = vec![InputMessage {
                role: "user".into(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("tc-success".into()),
                    response: response.clone(),
                }],
                name: None,
            }];
            let doc = convert_trace_to_atif(
                "synthetic-success-spelling",
                vec![
                    call_event(1, 1_000_000_000, Some(output), None, Some("run it")),
                    call_event(2, 3_000_000_000, None, Some(input), None),
                ],
            )
            .unwrap();
            assert_eq!(
                doc.steps[2].observation.as_ref().unwrap().results[0].is_error(),
                Some(flag),
                "{response}"
            );
            let index = build_index(&doc, 0..doc.steps.len());
            let expected = if flag {
                CallStatus::Failed
            } else {
                CallStatus::Ok
            };
            assert_eq!(
                index.call_verdicts[0].verdict.status, expected,
                "{response}"
            );
        }
    }

    #[test]
    fn tool_failure_flag_survives_as_structured_signal() {
        let agent_turn = vec![OutputMessage {
            role: "assistant".into(),
            parts: vec![MessagePart::ToolCall {
                id: Some("tc-err".into()),
                name: "Read".into(),
                arguments: Some(serde_json::json!({"file_path": "/tmp/missing"})),
            }],
            name: None,
            finish_reason: Some("tool_call".into()),
        }];
        let failed_response = vec![InputMessage {
            role: "tool".into(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("tc-err".into()),
                response: serde_json::json!({"content": "file not found", "is_error": true}),
            }],
            name: None,
        }];
        let events = vec![
            call_event(1, 1_000_000_000, Some(agent_turn), None, Some("read it")),
            call_event(2, 3_000_000_000, None, Some(failed_response), None),
        ];

        let doc = convert_trace_to_atif("trace-err", events).unwrap();
        let result = &doc.steps[2].observation.as_ref().unwrap().results[0];

        // Readable without string-matching the flattened text, which is what
        // makes "the tool failed" a deterministic judgment downstream.
        assert_eq!(result.is_error(), Some(true));

        // The envelope is unwrapped, not serialised whole. Classification looks
        // for lines that *start* with an error token, so a leftover
        // `{"content":"…` prefix would defeat it on precisely the results the
        // flag marks as failures.
        let text = result
            .content
            .as_ref()
            .and_then(|c| c.as_str())
            .expect("content is flattened to a string");
        assert_eq!(text, "file not found", "got {text:?}");

        // A result nobody flagged is unknown, not passing.
        let ok_doc = convert_trace_to_atif("trace-ok", two_call_chain()).unwrap();
        let ok_result = &ok_doc.steps[2].observation.as_ref().unwrap().results[0];
        assert_eq!(ok_result.is_error(), None);
    }

    #[test]
    fn tool_response_on_a_user_turn_still_populates_observation() {
        let agent_turn = vec![OutputMessage {
            role: "assistant".into(),
            parts: vec![MessagePart::ToolCall {
                id: Some("tc-u".into()),
                name: "Bash".into(),
                arguments: Some(serde_json::json!({"command": "ls /nope"})),
            }],
            name: None,
            finish_reason: Some("tool_call".into()),
        }];
        // Shape taken from a live capture: the result rides on the *user* turn,
        // not on a `tool`-role message.
        let replayed = vec![InputMessage {
            role: "user".into(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("tc-u".into()),
                response: serde_json::json!({
                    "content": "ls: cannot access '/nope': No such file or directory",
                    "is_error": true
                }),
            }],
            name: None,
        }];
        let events = vec![
            call_event(1, 1_000_000_000, Some(agent_turn), None, Some("list it")),
            call_event(2, 3_000_000_000, None, Some(replayed), None),
        ];

        let doc = convert_trace_to_atif("trace-user-turn", events).unwrap();
        let results = &doc.steps[2]
            .observation
            .as_ref()
            .expect("a user-carried tool response must still produce an observation")
            .results;
        assert_eq!(results[0].source_call_id.as_deref(), Some("tc-u"));
        assert!(
            results[0]
                .content
                .as_ref()
                .and_then(|c| c.as_str())
                .is_some_and(|c| c.contains("No such file")),
            "content={:?}",
            results[0].content
        );
        assert_eq!(results[0].is_error(), Some(true));
    }

    #[test]
    fn empty_events_are_rejected() {
        assert!(convert_trace_to_atif("t", vec![]).is_err());
        assert!(convert_session_to_atif("s", vec![]).is_err());
    }

    #[test]
    fn strong_literal_facts_ground_through_typed_replay() {
        use crate::grounding::evidence::{Grounding, build_index};
        for (literal, extended) in [
            ("1.2.3", "1.2.30"),
            ("/tmp/report.txt", "/tmp/report.txt.bak"),
            ("https://example.test/api", "https://example.test/apiv2"),
        ] {
            for (observed, unresolved) in [(literal, 0), (extended, 1)] {
                for response in [
                    serde_json::json!(format!("Observed: {observed}")),
                    serde_json::json!({"value": observed}),
                ] {
                    let events = vec![
                        call_event(
                            1,
                            1_000_000_000,
                            Some(vec![OutputMessage {
                                role: "assistant".into(),
                                name: None,
                                finish_reason: Some("tool_call".into()),
                                parts: vec![MessagePart::ToolCall {
                                    id: Some("literal-source".into()),
                                    name: "Read".into(),
                                    arguments: Some(
                                        serde_json::json!({"file_path":"/tmp/facts.json"}),
                                    ),
                                }],
                            }]),
                            None,
                            None,
                        ),
                        call_event(
                            2,
                            3_000_000_000,
                            None,
                            Some(vec![InputMessage {
                                role: "tool".into(),
                                name: None,
                                parts: vec![MessagePart::ToolCallResponse {
                                    id: Some("literal-source".into()),
                                    response: response.clone(),
                                }],
                            }]),
                            None,
                        ),
                        call_event(
                            3,
                            5_000_000_000,
                            Some(vec![OutputMessage {
                                role: "assistant".into(),
                                name: None,
                                finish_reason: Some("stop".into()),
                                parts: vec![MessagePart::Text {
                                    content: format!("The value is {literal}."),
                                }],
                            }]),
                            None,
                            None,
                        ),
                    ];
                    let doc = convert_trace_to_atif("literal-facts", events).unwrap();
                    let last = doc.steps.len() - 1;
                    let index = build_index(&doc, last..doc.steps.len());
                    assert_eq!(
                        index.unresolved_count(),
                        unresolved,
                        "{response}: {literal}"
                    );
                    assert_eq!(index.has_deterministic_finding(), unresolved != 0);
                    if unresolved == 0 {
                        assert!(index.claims.iter().all(|c| matches!(&c.grounding,
                            Grounding::Grounded { source_call_id: Some(id), .. } if id == "literal-source")));
                    }
                }
            }
        }
    }

    #[test]
    fn test_ns_to_iso8601() {
        // 0 ns = Unix epoch
        let s = ns_to_iso8601(0);
        assert_eq!(s, "1970-01-01T00:00:00Z");
        // 1 second in nanoseconds
        let s = ns_to_iso8601(1_000_000_000);
        assert_eq!(s, "1970-01-01T00:00:01Z");
    }

    #[test]
    fn test_extract_text_by_role() {
        let messages = vec![
            InputMessage {
                role: "system".to_string(),
                parts: vec![MessagePart::Text {
                    content: "You are helpful.".to_string(),
                }],
                name: None,
            },
            InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::Text {
                    content: "Hello".to_string(),
                }],
                name: None,
            },
            InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::Text {
                    content: "World".to_string(),
                }],
                name: None,
            },
        ];
        assert_eq!(
            extract_text_by_role(&messages, "system"),
            "You are helpful."
        );
        assert_eq!(extract_text_by_role(&messages, "user"), "Hello\nWorld");
        assert_eq!(extract_text_by_role(&messages, "assistant"), "");
    }

    #[test]
    fn test_extract_last_user_text() {
        let messages = vec![
            InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::Text {
                    content: "First".to_string(),
                }],
                name: None,
            },
            InputMessage {
                role: "assistant".to_string(),
                parts: vec![MessagePart::Text {
                    content: "Response".to_string(),
                }],
                name: None,
            },
            InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::Text {
                    content: "Second".to_string(),
                }],
                name: None,
            },
        ];
        assert_eq!(
            extract_last_user_text(&messages),
            Some("Second".to_string())
        );
    }

    #[test]
    fn test_extract_last_user_text_empty() {
        let messages = vec![InputMessage {
            role: "system".to_string(),
            parts: vec![MessagePart::Text {
                content: "sys".to_string(),
            }],
            name: None,
        }];
        assert_eq!(extract_last_user_text(&messages), None);
    }

    /// A row that never completed keeps the raw protocol messages the crash
    /// drain copied from the request body; its tool result must still become an
    /// observation instead of being dropped by the strict parse.
    #[test]
    fn raw_shaped_columns_still_yield_the_tool_result() {
        let agent_turn = vec![OutputMessage {
            role: "assistant".into(),
            parts: vec![MessagePart::ToolCall {
                id: Some("tc-raw".into()),
                name: "list_dir".into(),
                arguments: Some(serde_json::json!({})),
            }],
            name: None,
            finish_reason: Some("tool_calls".into()),
        }];
        let mut replayed = call_event(2, 3_000_000_000, None, None, None);
        replayed.input_messages =
            Some(r#"[{"role":"tool","tool_call_id":"tc-raw","content":"raw-a.txt"}]"#.to_string());
        replayed.system_instructions = None;

        let events = vec![
            call_event(1, 1_000_000_000, Some(agent_turn), None, Some("list it")),
            replayed,
        ];

        let doc = convert_trace_to_atif("trace-raw", events).unwrap();
        let results = &doc.steps[2]
            .observation
            .as_ref()
            .expect("raw-shaped columns must still produce an observation")
            .results;
        assert_eq!(results[0].source_call_id.as_deref(), Some("tc-raw"));
        assert_eq!(
            results[0].content.as_ref().and_then(|c| c.as_str()),
            Some("raw-a.txt")
        );
    }

    /// An explicit `null` tool-result payload means the producer recorded no
    /// output, not the four-character string "null".
    ///
    /// The observation content is the text every downstream consumer reads:
    /// `outcome::classify_call` scans it for a line starting with an error
    /// token and the evidence pool's haystack carries it, so a null flattened
    /// to `"null"` fabricates an output the tool never produced — and the
    /// trajectory then serialises that fabricated text back. The shared ATIF
    /// message reader maps an explicit null *message* to the empty string for
    /// the same reason.
    #[test]
    fn an_explicit_null_tool_result_is_empty_not_the_text_null() {
        let agent_turn = vec![OutputMessage {
            role: "assistant".into(),
            parts: vec![MessagePart::ToolCall {
                id: Some("tc-null".into()),
                name: "Read".into(),
                arguments: Some(serde_json::json!({"file_path": "/tmp/empty"})),
            }],
            name: None,
            finish_reason: Some("tool_call".into()),
        }];
        let replayed = vec![InputMessage {
            role: "user".into(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("tc-null".into()),
                response: serde_json::Value::Null,
            }],
            name: None,
        }];

        let doc = convert_trace_to_atif(
            "trace-null",
            vec![
                call_event(1, 1_000_000_000, Some(agent_turn), None, Some("read it")),
                call_event(2, 3_000_000_000, None, Some(replayed), None),
            ],
        )
        .expect("trace converts");
        let results = &doc.steps[2]
            .observation
            .as_ref()
            .expect("the call carries a result")
            .results;
        assert_eq!(results[0].source_call_id.as_deref(), Some("tc-null"));
        assert_eq!(
            results[0].content.as_ref().and_then(|c| c.as_str()),
            Some("")
        );
    }

    #[test]
    fn test_extract_text_from_input_messages() {
        let messages = vec![InputMessage {
            role: "user".to_string(),
            parts: vec![MessagePart::Text {
                content: "Query".to_string(),
            }],
            name: None,
        }];
        assert_eq!(extract_text_from_input_messages(&messages, "user"), "Query");
    }

    #[test]
    fn test_extract_last_user_text_from_input() {
        let messages = vec![
            InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::Text {
                    content: "Q1".to_string(),
                }],
                name: None,
            },
            InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::Text {
                    content: "Q2".to_string(),
                }],
                name: None,
            },
        ];
        assert_eq!(
            extract_last_user_text_from_input(&messages),
            Some("Q2".to_string())
        );
    }
    #[test]
    fn generated_call_ids_are_unique_across_steps_and_reused_by_results() {
        let tool_turn = |name: &str| {
            vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![MessagePart::ToolCall {
                    id: None,
                    name: name.into(),
                    arguments: Some(serde_json::json!({"value": name})),
                }],
                name: None,
                finish_reason: Some("tool_call".into()),
            }]
        };
        let response = |text: &str| {
            vec![InputMessage {
                role: "tool".into(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: None,
                    response: serde_json::json!(text),
                }],
                name: None,
            }]
        };
        let events = vec![
            call_event(
                1,
                1_000_000_000,
                Some(tool_turn("first")),
                None,
                Some("run"),
            ),
            call_event(
                2,
                3_000_000_000,
                Some(tool_turn("second")),
                Some(response("first result")),
                None,
            ),
            call_event(
                3,
                5_000_000_000,
                None,
                Some(response("second result")),
                None,
            ),
        ];

        let doc = convert_trace_to_atif("trace-auto", events).unwrap();
        let acting: Vec<&Step> = doc
            .steps
            .iter()
            .filter(|step| {
                step.tool_calls
                    .as_ref()
                    .is_some_and(|calls| !calls.is_empty())
            })
            .collect();
        assert_eq!(acting.len(), 2);

        let first_id = &acting[0].tool_calls.as_ref().unwrap()[0].tool_call_id;
        let second_id = &acting[1].tool_calls.as_ref().unwrap()[0].tool_call_id;
        assert_ne!(first_id, second_id);
        assert!(first_id.starts_with("auto_"));
        assert!(second_id.starts_with("auto_"));

        for step in acting {
            let call_id = &step.tool_calls.as_ref().unwrap()[0].tool_call_id;
            let result_id = step.observation.as_ref().unwrap().results[0]
                .source_call_id
                .as_deref();
            assert_eq!(result_id, Some(call_id.as_str()));
        }
    }

    #[test]
    fn id_bearing_response_outranks_the_positional_fallback() {
        // Two tool calls in one step, replayed with the results arriving out
        // of call order — parallel tools complete in completion order, not
        // request order — and only the later response carrying an id. The id
        // is the authoritative link, so it must attach its response to the
        // call it names; the id-less response takes the other slot, not the
        // other way around.
        let agent_turn = vec![OutputMessage {
            role: "assistant".into(),
            parts: vec![
                MessagePart::ToolCall {
                    id: Some("tc-a".into()),
                    name: "Read".into(),
                    arguments: Some(serde_json::json!({"file_path": "/tmp/a"})),
                },
                MessagePart::ToolCall {
                    id: Some("tc-b".into()),
                    name: "Read".into(),
                    arguments: Some(serde_json::json!({"file_path": "/tmp/b"})),
                },
            ],
            name: None,
            finish_reason: Some("tool_call".into()),
        }];
        let replayed = vec![InputMessage {
            role: "tool".into(),
            parts: vec![
                MessagePart::ToolCallResponse {
                    id: None,
                    response: serde_json::json!("output of b"),
                },
                MessagePart::ToolCallResponse {
                    id: Some("tc-a".into()),
                    response: serde_json::json!("output of a"),
                },
            ],
            name: None,
        }];
        let events = vec![
            call_event(1, 1_000_000_000, Some(agent_turn), None, Some("read both")),
            call_event(2, 3_000_000_000, None, Some(replayed), None),
        ];

        let doc = convert_trace_to_atif("trace-swap", events).unwrap();
        let step = &doc.steps[2];
        assert_eq!(step.tool_calls.as_ref().unwrap().len(), 2);

        let results = &step.observation.as_ref().unwrap().results;
        assert_eq!(results.len(), 2);
        let by_id = |id: &str| {
            results
                .iter()
                .find(|r| r.source_call_id.as_deref() == Some(id))
                .unwrap_or_else(|| panic!("no result carries id {id}: {results:?}"))
        };
        assert_eq!(
            by_id("tc-a").content.as_ref().and_then(|c| c.as_str()),
            Some("output of a"),
        );
        assert_eq!(
            by_id("tc-b").content.as_ref().and_then(|c| c.as_str()),
            Some("output of b"),
        );
    }

    /// A next event replays the conversation, not only the latest round: a row
    /// that never completed keeps the whole history — `build_pending_from_request`
    /// copies every non-system message until the call completes — so an
    /// *earlier* round's id-less tool result is in `input_messages` too. Pass 2
    /// matches an id-less response to the next unmatched call in order, so
    /// without narrowing the scan to the latest round that earlier result
    /// answers this step's call and the current one is dropped.
    #[test]
    fn an_earlier_round_result_does_not_answer_the_current_step() {
        let agent_turn = vec![OutputMessage {
            role: "assistant".into(),
            parts: vec![MessagePart::ToolCall {
                id: None,
                name: "list_dir".into(),
                arguments: Some(serde_json::json!({})),
            }],
            name: None,
            finish_reason: Some("tool_call".into()),
        }];
        let mut replayed = call_event(2, 3_000_000_000, None, None, None);
        replayed.input_messages = Some(
            serde_json::json!([
                {"role": "user", "content": "list it"},
                {"role": "assistant", "tool_calls": [
                    {"id": "old-call", "type": "function",
                     "function": {"name": "list_dir", "arguments": "{}"}}]},
                {"role": "tool", "content": "old result"},
                {"role": "assistant", "tool_calls": [
                    {"id": "cur-call", "type": "function",
                     "function": {"name": "list_dir", "arguments": "{}"}}]},
                {"role": "tool", "content": "current result"}
            ])
            .to_string(),
        );

        let events = vec![
            call_event(1, 1_000_000_000, Some(agent_turn), None, Some("list it")),
            replayed,
        ];

        let doc = convert_trace_to_atif("trace-earlier-round", events).unwrap();
        let results = &doc.steps[2]
            .observation
            .as_ref()
            .expect("the latest round's tool result must become an observation")
            .results;
        assert_eq!(
            results.len(),
            1,
            "only the current round's result belongs here: {results:?}"
        );
        assert_eq!(
            results[0].content.as_ref().and_then(|c| c.as_str()),
            Some("current result"),
        );
    }

    #[test]
    fn current_results_survive_foreign_and_duplicate_ids() {
        use crate::grounding::{evidence::build_index, outcome::CallStatus};

        // Exercise typed replay -> ATIF -> grounding, including genuinely
        // missing results and legacy replay with no IDs at all.
        for (replay, expected_b) in [
            (
                vec![(Some("old-call"), "old"), (Some("tc-a"), "A"), (None, "B")],
                Some("B"),
            ),
            (
                vec![
                    (Some("tc-a"), "A"),
                    (Some("tc-a"), "duplicate"),
                    (None, "B"),
                ],
                Some("B"),
            ),
            (vec![(None, "B"), (Some("tc-a"), "A")], Some("B")),
            (vec![(None, "A"), (None, "B")], Some("B")),
            (vec![(Some("old-call"), "old"), (Some("tc-a"), "A")], None),
            (vec![(Some("tc-a"), "A"), (Some("tc-a"), "duplicate")], None),
            (
                vec![
                    (Some("old-call"), "old"),
                    (Some("tc-b"), "B"),
                    (Some("tc-a"), "A"),
                ],
                Some("B"),
            ),
        ] {
            let output = vec![OutputMessage {
                role: "assistant".into(),
                parts: ["tc-a", "tc-b"]
                    .into_iter()
                    .map(|id| MessagePart::ToolCall {
                        id: Some(id.into()),
                        name: "Read".into(),
                        arguments: Some(serde_json::json!({"file_path": "/synthetic/log"})),
                    })
                    .collect(),
                name: None,
                finish_reason: Some("tool_call".into()),
            }];
            let input = vec![InputMessage {
                role: "tool".into(),
                parts: replay
                    .into_iter()
                    .map(|(id, content)| MessagePart::ToolCallResponse {
                        id: id.map(str::to_string),
                        response: serde_json::json!(content),
                    })
                    .collect(),
                name: None,
            }];
            let doc = convert_trace_to_atif(
                "synthetic-replay",
                vec![
                    call_event(1, 1_000_000_000, Some(output), None, Some("read both")),
                    call_event(2, 3_000_000_000, None, Some(input), None),
                ],
            )
            .unwrap();
            let results = &doc.steps[2].observation.as_ref().unwrap().results;
            assert_eq!(results.len(), if expected_b.is_some() { 2 } else { 1 });
            let content = |id| {
                results
                    .iter()
                    .find(|r| r.source_call_id.as_deref() == Some(id))
                    .and_then(|r| r.content.as_ref())
                    .and_then(|v| v.as_str())
            };
            assert_eq!(content("tc-a"), Some("A"));
            assert_eq!(content("tc-b"), expected_b);
            let index = build_index(&doc, 0..doc.steps.len());
            assert_eq!(index.call_verdicts.len(), 2);
            assert_eq!(index.call_verdicts[0].verdict.status, CallStatus::Ok);
            assert_eq!(
                index.call_verdicts[1].verdict.status,
                if expected_b.is_some() {
                    CallStatus::Ok
                } else {
                    CallStatus::Unknown
                }
            );
        }
    }

    #[test]
    fn non_string_error_content_remains_reversible_after_flattening() {
        let payload = serde_json::json!({
            "error": {"code": 404, "path": "/tmp/missing"},
            "hints": ["retry", "check path"]
        });
        let agent_turn = vec![OutputMessage {
            role: "assistant".into(),
            parts: vec![MessagePart::ToolCall {
                id: Some("tc-json".into()),
                name: "Read".into(),
                arguments: Some(serde_json::json!({"file_path": "/tmp/missing"})),
            }],
            name: None,
            finish_reason: Some("tool_call".into()),
        }];
        let failed_response = vec![InputMessage {
            role: "tool".into(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("tc-json".into()),
                response: serde_json::json!({"content": payload, "is_error": true}),
            }],
            name: None,
        }];
        let events = vec![
            call_event(1, 1_000_000_000, Some(agent_turn), None, Some("read it")),
            call_event(2, 3_000_000_000, None, Some(failed_response), None),
        ];

        let doc = convert_trace_to_atif("trace-json-error", events).unwrap();
        let result = &doc.steps[2].observation.as_ref().unwrap().results[0];
        assert_eq!(result.is_error(), Some(true));

        let flattened = result.content.as_ref().and_then(|v| v.as_str()).unwrap();
        let restored: serde_json::Value = serde_json::from_str(flattened).unwrap();
        assert_eq!(restored, payload);
    }

    /// Event with explicit conversation/trace ids, so tests can control the
    /// exact grouping the session exporter sees.
    fn event_with_ids(
        id: i64,
        start_ns: i64,
        conversation_id: Option<&str>,
        trace_id: Option<&str>,
        user_query: Option<&str>,
        output_messages: Option<Vec<OutputMessage>>,
        input_messages: Option<Vec<InputMessage>>,
    ) -> TraceEventDetail {
        TraceEventDetail {
            id,
            call_id: Some(format!("call-{id}")),
            start_timestamp_ns: start_ns,
            end_timestamp_ns: Some(start_ns + 1_000_000_000),
            model: Some("claude-opus-5".into()),
            input_tokens: 100,
            output_tokens: 20,
            total_tokens: 120,
            input_messages: input_messages.map(|m| serde_json::to_string(&m).unwrap()),
            output_messages: output_messages.map(|m| serde_json::to_string(&m).unwrap()),
            system_instructions: None,
            agent_name: Some("Claude".into()),
            process_name: None,
            pid: Some(42),
            user_query: user_query.map(str::to_string),
            event_json: None,
            trace_id: trace_id.map(str::to_string),
            conversation_id: conversation_id.map(str::to_string),
            cache_read_tokens: None,
            status: Some("complete".into()),
            interruption_type: None,
        }
    }

    fn tool_call_turn(tc_id: &str) -> Vec<OutputMessage> {
        vec![OutputMessage {
            role: "assistant".into(),
            parts: vec![MessagePart::ToolCall {
                id: Some(tc_id.into()),
                name: "Read".into(),
                arguments: Some(serde_json::json!({"file_path": "/tmp/a"})),
            }],
            name: None,
            finish_reason: Some("tool_call".into()),
        }]
    }

    fn replayed_response(tc_id: &str) -> Vec<InputMessage> {
        vec![InputMessage {
            role: "tool".into(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some(tc_id.into()),
                response: serde_json::json!("file contents"),
            }],
            name: None,
        }]
    }

    #[test]
    fn session_export_does_not_correlate_events_of_unknown_conversation() {
        // conversation_id resolution returns None when the request carries no
        // trailing user text or the response id is missing, so turn
        // membership is UNKNOWN for both events. Merging them under one
        // shared key correlates the tool call of one turn with a replayed
        // response that may belong to an unrelated turn, fabricating an
        // observation out of thin air.
        let events = vec![
            event_with_ids(
                1,
                1_000_000_000,
                None,
                Some("resp-1"),
                None,
                Some(tool_call_turn("tc-x")),
                None,
            ),
            event_with_ids(
                2,
                3_000_000_000,
                None,
                Some("resp-2"),
                None,
                None,
                Some(replayed_response("tc-x")),
            ),
        ];

        let doc = convert_session_to_atif("session-x", events).unwrap();

        // Both calls are still exported, one agent step each — dropping data
        // would desync step counts from the token totals in final_metrics.
        let agent_steps: Vec<&Step> = doc
            .steps
            .iter()
            .filter(|s| s.source == StepSource::Agent)
            .collect();
        assert_eq!(agent_steps.len(), 2);

        for step in agent_steps {
            assert!(
                step.observation.is_none(),
                "events of unknown turn must not be cross-correlated: {:?}",
                step.observation
            );
        }
    }

    #[test]
    fn session_export_keeps_one_conversation_together_across_distinct_trace_ids() {
        // trace_id is the per-call API response id: consecutive calls of one
        // agent turn carry DIFFERENT trace ids. Turn grouping must therefore
        // key on conversation_id — keying on trace_id would isolate every
        // call in its own group and sever the tool-call → replayed-response
        // correlation entirely.
        let events = vec![
            event_with_ids(
                1,
                1_000_000_000,
                Some("conv-9"),
                Some("resp-1"),
                Some("read /tmp/a"),
                Some(tool_call_turn("tc-9")),
                None,
            ),
            event_with_ids(
                2,
                3_000_000_000,
                Some("conv-9"),
                Some("resp-2"),
                None,
                None,
                Some(replayed_response("tc-9")),
            ),
        ];

        let doc = convert_session_to_atif("session-9", events).unwrap();

        let sources: Vec<StepSource> = doc.steps.iter().map(|s| s.source).collect();
        assert_eq!(
            sources,
            vec![StepSource::User, StepSource::Agent, StepSource::Agent]
        );

        let first = &doc.steps[1];
        let results = &first
            .observation
            .as_ref()
            .expect("calls of one conversation must stay in one group")
            .results;
        assert_eq!(results[0].source_call_id.as_deref(), Some("tc-9"));
    }

    /// A tool result can arrive after a user interjection starts a new
    /// conversation: the next request carries the pending call's result plus
    /// the interjection, so the resolver assigns it a different
    /// `conversation_id`. The result still belongs to the step that issued the
    /// call. The file-based converter merges exactly this shape
    /// (`test_convert_late_tool_result_merges_into_its_calling_step`); the
    /// session exporter only inspected the next event of the same group, so
    /// the observation vanished from the export.
    #[test]
    fn session_export_merges_a_late_result_across_a_new_conversation() {
        let events = vec![
            event_with_ids(
                1,
                1_000_000_000,
                Some("conv-a"),
                Some("resp-1"),
                Some("read /tmp/a"),
                Some(tool_call_turn("tc-late")),
                None,
            ),
            event_with_ids(
                2,
                3_000_000_000,
                Some("conv-b"),
                Some("resp-2"),
                Some("actually, hold on"),
                None,
                Some(replayed_response("tc-late")),
            ),
        ];

        let doc = convert_session_to_atif("session-late", events).unwrap();

        let agent_steps: Vec<&Step> = doc
            .steps
            .iter()
            .filter(|s| s.source == StepSource::Agent)
            .collect();
        assert_eq!(agent_steps.len(), 2);

        let observation = agent_steps[0]
            .observation
            .as_ref()
            .expect("the late result must attach to the step that issued the call");
        assert_eq!(observation.results.len(), 1);
        assert_eq!(
            observation.results[0].source_call_id.as_deref(),
            Some("tc-late")
        );
        assert!(
            agent_steps[1].observation.is_none(),
            "the interjection's own turn must not claim the result"
        );
    }

    #[test]
    fn session_export_emits_one_user_step_per_conversation() {
        let events = vec![
            event_with_ids(
                1,
                1_000_000_000,
                Some("conv-a"),
                Some("resp-a1"),
                Some("first question"),
                None,
                None,
            ),
            event_with_ids(
                2,
                3_000_000_000,
                Some("conv-b"),
                Some("resp-b1"),
                Some("second question"),
                None,
                None,
            ),
        ];

        let doc = convert_session_to_atif("session-multi", events).unwrap();

        let queries: Vec<&str> = doc
            .steps
            .iter()
            .filter(|s| s.source == StepSource::User)
            .map(|s| s.message.as_str())
            .collect();
        assert_eq!(queries, vec!["first question", "second question"]);
    }

    #[test]
    fn most_frequent_model_breaks_ties_by_name() {
        // Five models used once each: the counts map is a HashMap, whose
        // iteration order is randomized per map instance, so a single-key max
        // reported a different model from call to call.
        fn calls(models: &[&str]) -> Vec<TraceEventDetail> {
            models
                .iter()
                .enumerate()
                .map(|(i, model)| {
                    let mut e = call_event(
                        i as i64 + 1,
                        1_000_000_000 + i as i64 * 1_000_000,
                        None,
                        None,
                        Some("hi"),
                    );
                    e.model = Some((*model).to_string());
                    e
                })
                .collect()
        }

        let events = calls(&["zeta", "alpha", "delta", "echo", "bravo"]);
        let first = most_frequent_model(&events);
        assert_eq!(first.as_deref(), Some("alpha"));
        for _ in 0..8 {
            assert_eq!(
                most_frequent_model(&events),
                first,
                "a tie must not follow the map's iteration order"
            );
        }

        // The majority still wins over the name order.
        let with_majority = calls(&["zeta", "alpha", "delta", "echo", "bravo", "zeta", "zeta"]);
        assert_eq!(most_frequent_model(&with_majority).as_deref(), Some("zeta"));

        // No model recorded stays None.
        let mut none = calls(&["zeta", "alpha"]);
        for e in none.iter_mut() {
            e.model = None;
        }
        assert_eq!(most_frequent_model(&none), None);
    }

    fn semantic_event_json(
        id: i64,
        start_ns: u64,
        request_messages: Vec<InputMessage>,
        response_messages: Vec<OutputMessage>,
    ) -> String {
        let mut call = call_with_tools(serde_json::json!([]));
        call.call_id = format!("call-{id}");
        call.start_timestamp_ns = start_ns;
        call.end_timestamp_ns = start_ns + 1_000_000_000;
        call.duration_ns = 1_000_000_000;
        call.request.tools = None;
        call.request.messages = request_messages;
        call.response.messages = response_messages;
        serde_json::to_string(&GenAISemanticEvent::LLMCall(call)).unwrap()
    }

    fn in_msg(role: &str, part: MessagePart) -> InputMessage {
        InputMessage {
            role: role.into(),
            parts: vec![part],
            name: None,
        }
    }

    fn in_text(role: &str, text: &str) -> InputMessage {
        in_msg(
            role,
            MessagePart::Text {
                content: text.into(),
            },
        )
    }

    fn in_resp(role: &str, id: Option<&str>, text: &str) -> InputMessage {
        in_msg(
            role,
            MessagePart::ToolCallResponse {
                id: id.map(str::to_string),
                response: serde_json::json!(text),
            },
        )
    }

    fn turn_ev(
        id: i64,
        conv: &str,
        query: Option<&str>,
        req: Option<Vec<InputMessage>>,
        resp: Option<Vec<OutputMessage>>,
        typed: bool,
    ) -> TraceEventDetail {
        let start_ns = id * 1_000_000_000;
        let resp_id = format!("resp-{id}");
        let mut ev = event_with_ids(
            id,
            start_ns,
            Some(conv),
            Some(&resp_id),
            query,
            resp.clone(),
            req.clone(),
        );
        if typed {
            ev.event_json = Some(semantic_event_json(
                id,
                start_ns as u64,
                req.unwrap_or_default(),
                resp.unwrap_or_default(),
            ));
        }
        ev
    }

    fn wire_call(id: Option<&str>, name: &str, path: &str) -> MessagePart {
        MessagePart::ToolCall {
            id: id.map(str::to_owned),
            name: name.into(),
            arguments: Some(serde_json::json!({"path": path})),
        }
    }

    fn late_observation(
        typed: bool,
        issued: MessagePart,
        request: Vec<InputMessage>,
    ) -> Option<Observation> {
        let mut output = tool_call_turn("unused");
        output[0].parts = vec![issued];
        let first = turn_ev(1, "conv-a", None, None, Some(output), typed);
        let mut next = turn_ev(2, "conv-b", None, Some(request.clone()), None, typed);
        if typed {
            // A shortened column must not undo a rejection by the full typed history.
            let results: Vec<_> = request.iter().filter(|msg| msg.role == "tool").collect();
            next.input_messages = Some(serde_json::to_string(&results).unwrap());
        }
        convert_session_to_atif("session", vec![first, next])
            .unwrap()
            .steps
            .into_iter()
            .find(|s| s.has_tool_calls())
            .unwrap()
            .observation
    }

    #[test]
    fn foreign_replay_cannot_claim_an_idless_result_across_conversations() {
        for typed in [true, false] {
            let request = vec![
                in_msg("assistant", wire_call(Some("b1"), "list_dir", ".")),
                in_resp("tool", None, "README.md"),
            ];
            assert!(
                late_observation(typed, wire_call(Some("a1"), "read_file", "a"), request).is_none()
            );
        }
    }

    #[test]
    fn idless_result_across_conversations_needs_an_active_replay() {
        for typed in [true, false] {
            let issued = wire_call(Some("a1"), "read_file", "a");
            for mut history in [
                vec![],
                vec![
                    in_msg("assistant", issued.clone()),
                    in_text("assistant", "Done."),
                    in_text("user", "next"),
                ],
            ] {
                history.push(in_resp("tool", None, "README.md"));
                assert!(late_observation(typed, issued.clone(), history).is_none());
            }
        }
    }

    #[test]
    fn matching_replay_recovers_an_idless_result_across_conversations() {
        for typed in [true, false] {
            for id in [Some("a1"), None] {
                let issued = wire_call(id, "read_file", "a");
                let request = vec![
                    in_msg("assistant", issued.clone()),
                    in_resp("tool", None, "late content"),
                ];
                let observation = late_observation(typed, issued, request).unwrap();
                assert_eq!(observation.results.len(), 1);
                assert_eq!(
                    observation.results[0].source_call_id.as_deref(),
                    Some(id.unwrap_or("auto_1_0"))
                );
                assert_eq!(
                    observation.results[0].content,
                    Some(serde_json::json!("late content"))
                );
            }
            let replay = vec![
                in_msg("assistant", wire_call(None, "read_file", "a")),
                in_resp("tool", None, "other"),
            ];
            for issued in [
                wire_call(None, "read_file", "b"),
                wire_call(Some("a1"), "read_file", "a"),
            ] {
                assert!(late_observation(typed, issued, replay.clone()).is_none());
            }
        }
    }

    #[test]
    fn reused_wire_id_cannot_claim_another_conversations_result() {
        for typed in [true, false] {
            for replay in [
                wire_call(Some("call_0"), "Read", "a"),
                wire_call(Some("call_0"), "Bash", "b"),
            ] {
                let request = vec![
                    in_msg("assistant", replay),
                    in_resp("tool", Some("call_0"), "other conv file"),
                ];
                assert!(
                    late_observation(typed, wire_call(Some("call_0"), "Bash", "a"), request)
                        .is_none()
                );
            }
        }
    }

    #[test]
    fn canonical_arguments_handle_string_encoding_and_empty_forms() {
        for typed in [true, false] {
            let issued = MessagePart::ToolCall {
                id: Some("a1".into()),
                name: "Read".into(),
                arguments: Some(serde_json::json!({"path": "a"})),
            };
            let request = vec![
                in_msg(
                    "assistant",
                    MessagePart::ToolCall {
                        id: Some("a1".into()),
                        name: "Read".into(),
                        arguments: Some(serde_json::json!("{\"path\":\"a\"}")),
                    },
                ),
                in_resp("tool", None, "string-arg ok"),
            ];
            let obs = late_observation(typed, issued, request).unwrap();
            assert_eq!(obs.results[0].source_call_id.as_deref(), Some("a1"));
            assert_eq!(
                obs.results[0].content,
                Some(serde_json::json!("string-arg ok"))
            );

            for replay_args in [
                None,
                Some(serde_json::json!(null)),
                Some(serde_json::json!({})),
                Some(serde_json::json!(" {} ")),
            ] {
                let anon_issued = MessagePart::ToolCall {
                    id: None,
                    name: "pwd".into(),
                    arguments: None,
                };
                let req = vec![
                    in_msg(
                        "assistant",
                        MessagePart::ToolCall {
                            id: None,
                            name: "pwd".into(),
                            arguments: replay_args,
                        },
                    ),
                    in_resp("tool", None, "/tmp"),
                ];
                let anon_obs = late_observation(typed, anon_issued, req).unwrap();
                assert_eq!(
                    anon_obs.results[0].source_call_id.as_deref(),
                    Some("auto_1_0")
                );
                assert_eq!(anon_obs.results[0].content, Some(serde_json::json!("/tmp")));
            }
        }
    }

    #[test]
    fn cross_conversation_parallel_out_of_order_and_responses_batches_align() {
        let calls = vec![
            wire_call(Some("a1"), "Read", "a"),
            wire_call(Some("a2"), "Read", "b"),
            wire_call(Some("a3"), "Read", "c"),
        ];
        for multi_assistant_msgs in [false, true] {
            for typed in [true, false] {
                let mut output = tool_call_turn("unused");
                output[0].parts = calls.clone();
                let first = turn_ev(1, "conv-a", None, None, Some(output), typed);

                let mut request = if multi_assistant_msgs {
                    calls
                        .iter()
                        .cloned()
                        .map(|c| in_msg("assistant", c))
                        .collect::<Vec<_>>()
                } else {
                    vec![InputMessage {
                        role: "assistant".into(),
                        parts: calls.clone(),
                        name: None,
                    }]
                };
                request.extend([
                    in_resp("tool", Some("foreign"), "ignored"),
                    in_resp("tool", Some("a3"), "res-c"),
                    in_resp("tool", None, "res-a"),
                    in_resp("tool", None, "res-b"),
                ]);
                let next = turn_ev(2, "conv-b", None, Some(request), None, typed);
                let doc = convert_session_to_atif("session-parallel", vec![first, next]).unwrap();
                let step = doc.steps.iter().find(|s| s.has_tool_calls()).unwrap();
                let results = &step.observation.as_ref().unwrap().results;
                let find_id = |id: &str| {
                    results
                        .iter()
                        .find(|r| r.source_call_id.as_deref() == Some(id))
                        .and_then(|r| r.content.as_ref())
                        .and_then(|v| v.as_str())
                };
                assert_eq!(find_id("a1"), Some("res-a"));
                assert_eq!(find_id("a2"), Some("res-b"));
                assert_eq!(find_id("a3"), Some("res-c"));
            }
        }

        // Two consecutive /v1/responses assistant items preserve call_0's contradiction.
        let responses_req = vec![
            in_msg("assistant", wire_call(Some("call_0"), "Read", "a")),
            in_msg("assistant", wire_call(Some("call_1"), "Other", "b")),
            in_resp("tool", Some("call_0"), "read output"),
            in_resp("tool", Some("call_1"), "other output"),
        ];
        assert!(
            late_observation(true, wire_call(Some("call_0"), "Bash", "a"), responses_req).is_none()
        );
    }

    #[test]
    fn punctuated_cousin_ids_and_same_conversation_arg_reuse_are_rejected() {
        // call_0 vs call-0 both match stripped "call0" but are distinct wire identities.
        assert!(
            late_observation(
                true,
                wire_call(Some("call_0"), "Bash", "a"),
                vec![
                    in_msg("assistant", wire_call(Some("call-0"), "Bash", "a")),
                    in_resp("tool", Some("call0"), "wrong cousin"),
                ],
            )
            .is_none()
        );

        // Within the same conversation, exact ID reuse with different arguments must reject.
        let same_conv_first = turn_ev(
            1,
            "conv-1",
            None,
            None,
            Some(vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![wire_call(Some("call_0"), "Bash", "a")],
                name: None,
                finish_reason: Some("tool_call".into()),
            }]),
            true,
        );
        let same_conv_next = turn_ev(
            2,
            "conv-1",
            None,
            Some(vec![
                in_msg("assistant", wire_call(Some("call_0"), "Bash", "b")),
                in_resp("tool", Some("call_0"), "reused result"),
            ]),
            None,
            true,
        );
        let doc =
            convert_session_to_atif("sess-reuse", vec![same_conv_first, same_conv_next]).unwrap();
        assert!(
            doc.steps
                .iter()
                .find(|s| s.has_tool_calls())
                .unwrap()
                .observation
                .is_none()
        );
    }

    #[test]
    fn per_call_column_fallback_recovered_replay_id_and_literal_auto_id_work() {
        // 1. Partial typed request containing only A still lets input_messages fill B.
        let mut first = turn_ev(
            1,
            "conv-1",
            None,
            None,
            Some(vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![
                    wire_call(Some("tc-a"), "Read", "a"),
                    wire_call(Some("tc-b"), "Read", "b"),
                ],
                name: None,
                finish_reason: Some("tool_call".into()),
            }]),
            true,
        );
        first.user_query = Some("read a and b".into());
        let mut next = turn_ev(
            2,
            "conv-1",
            None,
            Some(vec![in_resp("tool", Some("tc-a"), "res-a")]),
            None,
            true,
        );
        next.input_messages =
            Some(serde_json::to_string(&[in_resp("tool", Some("tc-b"), "res-b")]).unwrap());
        let doc = convert_trace_to_atif("trace-partial", vec![first, next]).unwrap();
        let results = &doc
            .steps
            .iter()
            .find(|s| s.has_tool_calls())
            .unwrap()
            .observation
            .as_ref()
            .unwrap()
            .results;
        assert_eq!(results.len(), 2);
        assert_eq!(results[0].source_call_id.as_deref(), Some("tc-a"));
        assert_eq!(results[0].content, Some(serde_json::json!("res-a")));
        assert_eq!(results[1].source_call_id.as_deref(), Some("tc-b"));
        assert_eq!(results[1].content, Some(serde_json::json!("res-b")));

        // 2. Same-conversation anonymous issued call recovers wire ID from replay.
        let anon_first = turn_ev(
            1,
            "conv-2",
            None,
            None,
            Some(vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![wire_call(None, "Read", "/a")],
                name: None,
                finish_reason: Some("tool_call".into()),
            }]),
            true,
        );
        let anon_next = turn_ev(
            2,
            "conv-2",
            None,
            Some(vec![
                in_msg("assistant", wire_call(Some("tc-a"), "Read", "/a")),
                in_resp("tool", Some("tc-a"), "recovered"),
            ]),
            None,
            true,
        );
        let anon_doc =
            convert_session_to_atif("sess-recover-id", vec![anon_first, anon_next]).unwrap();
        let recovered = &anon_doc
            .steps
            .iter()
            .find(|s| s.has_tool_calls())
            .unwrap()
            .observation
            .as_ref()
            .unwrap()
            .results[0];
        assert_eq!(recovered.content, Some(serde_json::json!("recovered")));

        // 3. Literal "auto_1_0" wire ID is reserved so synthesized sibling gets "auto_1_1".
        let step = build_agent_step(
            1,
            &turn_ev(
                1,
                "conv-3",
                None,
                None,
                Some(vec![OutputMessage {
                    role: "assistant".into(),
                    parts: vec![
                        wire_call(None, "Read", "a"),
                        wire_call(Some("auto_1_0"), "Read", "b"),
                    ],
                    name: None,
                    finish_reason: Some("tool_call".into()),
                }]),
                true,
            ),
            None,
            None,
            false,
        );
        let tool_calls = step.tool_calls.unwrap();
        let ids: Vec<&str> = tool_calls.iter().map(|c| c.tool_call_id.as_str()).collect();
        assert_eq!(ids, vec!["auto_1_1", "auto_1_0"]);

        // 4. Typed replay containing [A, foreign X] with no typed results still lets
        //    column fallback fill A when input_messages carries A's result.
        let mut mix_first = turn_ev(
            1,
            "conv-4",
            None,
            None,
            Some(vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![wire_call(Some("tc-a"), "Read", "a")],
                name: None,
                finish_reason: Some("tool_call".into()),
            }]),
            true,
        );
        mix_first.user_query = Some("read a".into());
        let mut mix_next = turn_ev(
            2,
            "conv-4",
            None,
            Some(vec![InputMessage {
                role: "assistant".into(),
                parts: vec![
                    wire_call(Some("tc-a"), "Read", "a"),
                    wire_call(Some("foreign-x"), "Bash", "x"),
                ],
                name: None,
            }]),
            None,
            true,
        );
        mix_next.input_messages =
            Some(serde_json::to_string(&[in_resp("tool", Some("tc-a"), "col-a")]).unwrap());
        let mix_doc = convert_trace_to_atif("trace-mix-col", vec![mix_first, mix_next]).unwrap();
        let mix_results = &mix_doc
            .steps
            .iter()
            .find(|s| s.has_tool_calls())
            .unwrap()
            .observation
            .as_ref()
            .unwrap()
            .results;
        assert_eq!(mix_results.len(), 1);
        assert_eq!(mix_results[0].source_call_id.as_deref(), Some("tc-a"));
        assert_eq!(mix_results[0].content, Some(serde_json::json!("col-a")));
    }

    #[test]
    fn typed_late_result_survives_interjection_without_replayed_assistant_turn() {
        use crate::grounding::{
            evidence::{Grounding, build_index},
            outcome::CallStatus,
        };

        for session_export in [false, true] {
            let first = turn_ev(
                1,
                "conv-a",
                Some("read /tmp/port.cfg"),
                None,
                Some(tool_call_turn("tc-late")),
                true,
            );
            // Stateful `/v1/responses` continuation: `latest_round_input_messages`
            // keeps only the trailing text user turn in `input_messages`, leaving
            // `event_json` as the sole copy of `function_call_output`.
            let second_req = vec![
                in_resp("tool", Some("tc-late"), "Observed port: 24816"),
                in_text("user", "actually, hold on"),
            ];
            let second_out = vec![OutputMessage {
                role: "assistant".into(),
                parts: vec![MessagePart::Text {
                    content: "Pausing; the configured port is 24816.".into(),
                }],
                name: None,
                finish_reason: Some("stop".into()),
            }];
            let incremental_json = serde_json::to_string(
                &crate::genai::semantic::latest_round_input_messages(&second_req),
            )
            .unwrap();
            let mut second = turn_ev(
                2,
                "conv-b",
                Some("actually, hold on"),
                Some(second_req),
                Some(second_out),
                true,
            );
            second.input_messages = Some(incremental_json);

            let doc = if session_export {
                convert_session_to_atif("session-typed-late", vec![first, second]).unwrap()
            } else {
                convert_trace_to_atif("trace-typed-late", vec![first, second]).unwrap()
            };
            doc.validate_step_ids().unwrap();

            let agents: Vec<&Step> = doc
                .steps
                .iter()
                .filter(|s| s.source == StepSource::Agent)
                .collect();
            let results = &agents[0]
                .observation
                .as_ref()
                .expect("typed late tool result must attach to its calling step")
                .results;
            assert_eq!(results[0].source_call_id.as_deref(), Some("tc-late"));
            assert_eq!(
                results[0].content.as_ref().and_then(|v| v.as_str()),
                Some("Observed port: 24816")
            );
            assert!(agents[1].observation.is_none());

            let index = build_index(&doc, 0..doc.steps.len());
            assert_eq!(index.call_verdicts[0].verdict.status, CallStatus::Ok);
            assert_eq!(index.unresolved_count(), 0);
            assert!(index.claims.iter().all(|c| matches!(
                &c.grounding,
                Grounding::Grounded { source_call_id: Some(id), .. } if id == "tc-late"
            )));
        }
    }

    #[test]
    fn typed_user_carried_tool_result_survives_without_replayed_assistant_turn() {
        for session_export in [false, true] {
            let first = turn_ev(
                1,
                "conv-1",
                Some("inspect file"),
                None,
                Some(tool_call_turn("tc-user")),
                true,
            );
            let mut second = turn_ev(
                2,
                "conv-1",
                None,
                Some(vec![in_resp(
                    "user",
                    Some("tc-user"),
                    "user-carried output",
                )]),
                None,
                true,
            );
            second.input_messages = None;

            let doc = if session_export {
                convert_session_to_atif("session-user-role", vec![first, second]).unwrap()
            } else {
                convert_trace_to_atif("trace-user-role", vec![first, second]).unwrap()
            };
            let agent = doc
                .steps
                .iter()
                .find(|s| s.source == StepSource::Agent)
                .unwrap();
            let results = &agent
                .observation
                .as_ref()
                .expect("user-carried tool result in event_json must survive")
                .results;
            assert_eq!(results[0].source_call_id.as_deref(), Some("tc-user"));
            assert_eq!(
                results[0].content.as_ref().and_then(|v| v.as_str()),
                Some("user-carried output")
            );
        }
    }

    #[test]
    fn completed_assistant_turn_blocks_earlier_round_result_on_unanswered_call() {
        use crate::grounding::{evidence::build_index, outcome::CallStatus};

        for typed in [false, true] {
            for call_id in [None, Some("call_0")] {
                for session_export in [false, true] {
                    let make_call = |name: &str| {
                        vec![OutputMessage {
                            role: "assistant".into(),
                            parts: vec![MessagePart::ToolCall {
                                id: call_id.map(str::to_string),
                                name: name.into(),
                                arguments: Some(serde_json::json!({"target": name})),
                            }],
                            name: None,
                            finish_reason: Some("tool_call".into()),
                        }]
                    };
                    let checked_reply = vec![OutputMessage {
                        role: "assistant".into(),
                        parts: vec![MessagePart::Text {
                            content: "Checked.".into(),
                        }],
                        name: None,
                        finish_reason: Some("stop".into()),
                    }];
                    let round1_replay = vec![
                        in_text("user", "check config"),
                        in_msg(
                            "assistant",
                            MessagePart::ToolCall {
                                id: call_id.map(str::to_string),
                                name: "Read".into(),
                                arguments: Some(serde_json::json!({"target": "Read"})),
                            },
                        ),
                        in_resp("tool", call_id, "turn-1 output"),
                    ];
                    let mut turn3_replay = round1_replay.clone();
                    turn3_replay.push(in_text("assistant", "Checked."));
                    turn3_replay.push(in_text("user", "abort deploy"));

                    let batch = vec![
                        turn_ev(
                            1,
                            "conv-1",
                            Some("check config"),
                            None,
                            Some(make_call("Read")),
                            typed,
                        ),
                        turn_ev(
                            2,
                            "conv-1",
                            None,
                            Some(round1_replay),
                            Some(checked_reply),
                            typed,
                        ),
                        turn_ev(
                            3,
                            "conv-2",
                            Some("deploy"),
                            None,
                            Some(make_call("Bash")),
                            typed,
                        ),
                        turn_ev(
                            4,
                            "conv-3",
                            Some("abort deploy"),
                            Some(turn3_replay),
                            None,
                            typed,
                        ),
                    ];
                    let doc = if session_export {
                        convert_session_to_atif("session-stale", batch).unwrap()
                    } else {
                        convert_trace_to_atif("trace-stale", batch).unwrap()
                    };
                    let acting: Vec<&Step> =
                        doc.steps.iter().filter(|s| s.has_tool_calls()).collect();
                    assert_eq!(acting.len(), 2);
                    assert_eq!(
                        acting[0]
                            .observation
                            .as_ref()
                            .and_then(|o| o.results[0].content.as_ref())
                            .and_then(|v| v.as_str()),
                        Some("turn-1 output")
                    );
                    assert!(
                        acting[1].observation.is_none(),
                        "unanswered call must not inherit an earlier round's result (typed={typed}, id={call_id:?}, session={session_export})"
                    );
                    let index = build_index(&doc, 0..doc.steps.len());
                    assert_eq!(index.call_verdicts[0].verdict.status, CallStatus::Ok);
                    assert_eq!(index.call_verdicts[1].verdict.status, CallStatus::Unknown);
                }
            }
        }

        // Trailing assistant prefill (`[..., tool_result, assistant("{")]`) still
        // belongs to the in-flight round and must keep the tool observation.
        let prefill_req = vec![
            in_msg(
                "assistant",
                MessagePart::ToolCall {
                    id: Some("tc-prefill".into()),
                    name: "Read".into(),
                    arguments: Some(serde_json::json!({"file_path": "/tmp/a"})),
                },
            ),
            in_resp("user", Some("tc-prefill"), "prefill-ok"),
            in_text("assistant", "{"),
        ];
        let first = turn_ev(
            1,
            "conv-p",
            Some("format json"),
            None,
            Some(tool_call_turn("tc-prefill")),
            true,
        );
        let second = turn_ev(2, "conv-p", None, Some(prefill_req), None, true);
        let doc = convert_trace_to_atif("trace-prefill", vec![first, second]).unwrap();
        assert_eq!(
            doc.steps[1].observation.as_ref().unwrap().results[0]
                .content
                .as_ref()
                .and_then(|v| v.as_str()),
            Some("prefill-ok")
        );
    }

    #[test]
    fn closed_round_preserves_matching_wire_id_without_anonymous_or_conflicting_reuse() {
        for typed in [true, false] {
            for session_export in [false, true] {
                let issued_tc1 = turn_ev(
                    1,
                    "conv-a",
                    None,
                    None,
                    Some(vec![OutputMessage {
                        role: "assistant".into(),
                        parts: vec![wire_call(Some("tc-1"), "Read", "a")],
                        name: None,
                        finish_reason: Some("tool_call".into()),
                    }]),
                    typed,
                );
                let next_with_id = turn_ev(
                    2,
                    if session_export { "conv-b" } else { "conv-a" },
                    None,
                    Some(vec![
                        in_msg("assistant", wire_call(Some("tc-1"), "Read", "a")),
                        in_text("assistant", "interstitial"),
                        in_resp("tool", Some("tc-1"), "ok"),
                    ]),
                    None,
                    typed,
                );
                let id_doc = if session_export {
                    convert_session_to_atif("sess-closed-id", vec![issued_tc1, next_with_id])
                        .unwrap()
                } else {
                    convert_trace_to_atif("trace-closed-id", vec![issued_tc1, next_with_id])
                        .unwrap()
                };
                let obs = id_doc
                    .steps
                    .iter()
                    .find(|s| s.has_tool_calls())
                    .unwrap()
                    .observation
                    .as_ref()
                    .expect("explicit matching wire ID in closed-round tail must survive");
                assert_eq!(obs.results.len(), 1);
                assert_eq!(obs.results[0].source_call_id.as_deref(), Some("tc-1"));
                assert_eq!(obs.results[0].content, Some(serde_json::json!("ok")));

                let issued_anon_target = turn_ev(
                    1,
                    "conv-a",
                    None,
                    None,
                    Some(vec![OutputMessage {
                        role: "assistant".into(),
                        parts: vec![wire_call(Some("tc-1"), "Read", "a")],
                        name: None,
                        finish_reason: Some("tool_call".into()),
                    }]),
                    typed,
                );
                let next_anon = turn_ev(
                    2,
                    if session_export { "conv-b" } else { "conv-a" },
                    None,
                    Some(vec![
                        in_msg("assistant", wire_call(Some("tc-1"), "Read", "a")),
                        in_text("assistant", "interstitial"),
                        in_resp("tool", None, "anon"),
                    ]),
                    None,
                    typed,
                );
                let anon_doc = if session_export {
                    convert_session_to_atif("sess-closed-anon", vec![issued_anon_target, next_anon])
                        .unwrap()
                } else {
                    convert_trace_to_atif("trace-closed-anon", vec![issued_anon_target, next_anon])
                        .unwrap()
                };
                assert!(
                    anon_doc
                        .steps
                        .iter()
                        .find(|s| s.has_tool_calls())
                        .unwrap()
                        .observation
                        .is_none(),
                    "anonymous response after a closed-round boundary must remain unclaimed"
                );
            }

            // Cross-conversation closed round with reused wire ID and mismatched
            // tool/args must still reject an identically-ID'd response in tail.
            let issued_bash = turn_ev(
                1,
                "conv-bash",
                None,
                None,
                Some(vec![OutputMessage {
                    role: "assistant".into(),
                    parts: vec![wire_call(Some("call_0"), "Bash", "rm")],
                    name: None,
                    finish_reason: Some("tool_call".into()),
                }]),
                typed,
            );
            let foreign_closed = turn_ev(
                2,
                "conv-read",
                None,
                Some(vec![
                    in_msg("assistant", wire_call(Some("call_0"), "Read", "a")),
                    in_text("assistant", "interstitial"),
                    in_resp("tool", Some("call_0"), "foreign"),
                ]),
                None,
                typed,
            );
            let conflict_doc =
                convert_session_to_atif("sess-closed-conflict", vec![issued_bash, foreign_closed])
                    .unwrap();
            assert!(
                conflict_doc
                    .steps
                    .iter()
                    .find(|s| s.has_tool_calls())
                    .unwrap()
                    .observation
                    .is_none(),
                "cross-conversation closed round with mismatched call_0 must reject tail result"
            );
        }
    }
}
