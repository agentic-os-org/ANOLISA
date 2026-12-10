//! Project Qwen Code's JSONL transcript tree into ATIF.

use std::collections::HashMap;
use std::path::Path;

use agentsight_atif::{declared_tool_failure, AtifTrajectory};
use anyhow::{Context, Result};
use serde_json::{json, Value};

pub const SOURCE: &str = "qwen-code";

fn field<'a>(record: &'a Value, name: &str) -> Option<&'a str> {
    record.get(name)?.as_str().filter(|value| !value.is_empty())
}

fn record_id(record: &Value) -> Option<&str> {
    field(record, "sessionId")?;
    if !matches!(
        field(record, "type"),
        Some("user" | "assistant" | "tool_result" | "system")
    ) {
        return None;
    }
    let parent = record.get("parentUuid")?;
    if parent.is_null() || parent.is_string() {
        field(record, "uuid")
    } else {
        None
    }
}

fn parts(record: &Value) -> impl Iterator<Item = &Value> {
    record
        .pointer("/message/parts")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
}

fn conversation_type(record: &Value) -> Option<&'static str> {
    match field(record, "type")? {
        "assistant" => Some("assistant"),
        "user" | "tool_result" => Some("user"),
        _ => None,
    }
}

fn is_anchor(record: &Value) -> bool {
    conversation_type(record).is_some()
        && record_id(record).is_some()
        && (record
            .pointer("/message/parts")
            .is_some_and(Value::is_array)
            || record
                .pointer("/usageMetadata/promptTokenCount")
                .is_some_and(Value::is_number))
}

pub fn is_qwen_chat(events: &[Value]) -> bool {
    events.iter().any(is_anchor)
}

fn is_leaf(record: &Value) -> bool {
    field(record, "type") != Some("system")
        || !matches!(
            field(record, "subtype"),
            Some(
                "session_artifact_event"
                    | "session_artifact_snapshot"
                    | "session_sources_snapshot"
                    | "generated_ui_state"
                    | "managed_session_header_v1"
                    | "managed_session_event_v1"
                    | "managed_session_commit_v1"
                    | "managed_session_snapshot_base_v1"
            )
        )
}

/// Start at the last conversation record and walk the persisted branch. The
/// first fragment anchors parentage, and all fragments supply content.
fn active_fragments(events: &[Value]) -> Result<Vec<Vec<&Value>>> {
    let session = events
        .iter()
        .rfind(|event| is_anchor(event))
        .and_then(|event| field(event, "sessionId"))
        .context("no Qwen Code transcript records")?;
    let mut records: HashMap<&str, Vec<&Value>> = HashMap::new();
    let mut leaf = None;
    for record in events
        .iter()
        .filter(|event| field(event, "sessionId") == Some(session))
    {
        if let Some(uuid) = record_id(record) {
            records.entry(uuid).or_default().push(record);
            if is_leaf(record) {
                leaf = Some(uuid);
            }
        }
    }
    let mut branch = Vec::new();
    while let Some(group) = leaf.and_then(|uuid| records.remove(uuid)) {
        leaf = group.first().and_then(|record| field(record, "parentUuid"));
        branch.push(group);
    }
    branch.reverse();
    Ok(branch)
}

pub(crate) fn explicitly_rewound(events: &[Value]) -> bool {
    let Ok(branch) = active_fragments(events) else {
        return false;
    };
    branch
        .first()
        .and_then(|group| group.first())
        .is_some_and(|record| record["parentUuid"].is_null())
        && branch.iter().flatten().any(|record| {
            field(record, "type") == Some("system") && field(record, "subtype") == Some("rewind")
        })
}

fn usage(fragments: &[&Value]) -> Option<Value> {
    let counts = fragments
        .iter()
        .rev()
        .find_map(|record| record.get("usageMetadata")?.as_object())?;
    let prompt = counts.get("promptTokenCount").and_then(Value::as_u64);
    let cached = counts
        .get("cachedContentTokenCount")
        .and_then(Value::as_u64)
        .zip(prompt)
        .map(|(cached, prompt)| cached.min(prompt))
        .unwrap_or(0);
    let candidates = counts.get("candidatesTokenCount").and_then(Value::as_u64);
    let thoughts = counts.get("thoughtsTokenCount").and_then(Value::as_u64);
    let completion = candidates.or(thoughts).map(|_| {
        candidates
            .unwrap_or(0)
            .saturating_add(thoughts.unwrap_or(0))
    });
    // Qwen prompt usage includes cached input; the shared converter adds it.
    Some(json!({
        "input_tokens": prompt.map(|total| total - cached),
        "cache_read_input_tokens": cached,
        "output_tokens": completion,
    }))
}

fn blocks(fragments: &[&Value], pending: &mut Vec<(String, String)>) -> Vec<Value> {
    let mut blocks = Vec::new();
    for record in fragments {
        let uuid = record_id(record).unwrap_or("qwen");
        let result = &record["toolCallResult"];
        for part in parts(record) {
            if let Some(call) = part.get("functionCall").filter(|call| call.is_object()) {
                if let Some(name) = field(call, "name") {
                    let id = field(call, "id")
                        .map(str::to_owned)
                        .unwrap_or_else(|| format!("{uuid}:call:{}", blocks.len()));
                    pending.push((id.clone(), name.to_owned()));
                    blocks
                        .push(json!({"type":"tool_use","id":id,"name":name,"input":call["args"]}));
                }
            } else if let Some(response) = part
                .get("functionResponse")
                .filter(|reply| reply.is_object())
            {
                let explicit = field(response, "id").or_else(|| field(result, "callId"));
                let name = field(response, "name");
                let index = if let Some(id) = explicit {
                    pending.iter().position(|(call_id, _)| call_id == id)
                } else {
                    let mut candidates = pending
                        .iter()
                        .enumerate()
                        .filter(|(_, (_, call_name))| Some(call_name.as_str()) == name);
                    candidates
                        .next()
                        .filter(|_| candidates.next().is_none())
                        .map(|(index, _)| index)
                };
                let id = index
                    .map(|index| pending.remove(index).0)
                    .or_else(|| explicit.map(str::to_owned))
                    .unwrap_or_else(|| format!("{uuid}:unmatched:{}", blocks.len()));
                let output = &response["response"];
                let failed = matches!(field(result, "status"), Some("error" | "cancelled"))
                    || declared_tool_failure(output).unwrap_or_else(|| {
                        output
                            .get("error")
                            .is_some_and(|value| !matches!(value, Value::Null | Value::Bool(false)))
                    });
                blocks.push(json!({"type":"tool_result","tool_use_id":id,"content":output,"is_error":failed}));
            } else if let Some(text) =
                field(part, "text").filter(|_| field(record, "type") != Some("tool_result"))
            {
                if part.get("thought").and_then(Value::as_bool) == Some(true) {
                    blocks.push(json!({"type":"thinking","thinking":text}));
                } else {
                    blocks.push(json!({"type":"text","text":text}));
                }
            }
        }
    }
    blocks
}

pub fn convert_qwen_events(events: &[Value], fallback_project: &str) -> Result<AtifTrajectory> {
    let mut pending = Vec::new();
    let mut normalized = Vec::new();
    for fragments in active_fragments(events)? {
        let Some(first) = fragments.first() else {
            continue;
        };
        let Some(kind) = conversation_type(first) else {
            continue;
        };
        let timestamp = fragments
            .iter()
            .filter_map(|event| field(event, "timestamp"))
            .max();
        let model = fragments.iter().find_map(|event| field(event, "model"));
        let content = blocks(&fragments, &mut pending);
        if !content.is_empty() {
            normalized.push(json!({
                "type": kind, "sessionId": first["sessionId"], "timestamp": timestamp,
                "cwd": first["cwd"], "version": first["version"],
                "message": {"role":kind,"model":model,"content":content,"usage":usage(&fragments)},
            }));
        }
    }
    let project = normalized
        .iter()
        .find_map(|event| field(event, "cwd"))
        .and_then(|cwd| Path::new(cwd).file_name())
        .and_then(|name| name.to_str())
        .unwrap_or(fallback_project);
    let mut trajectory = crate::atif::convert_qoder_events(&normalized, SOURCE)?;
    trajectory
        .extra
        .get_or_insert_with(Default::default)
        .extend(crate::qoder::extract_private_metadata(&normalized, project));
    Ok(trajectory)
}
