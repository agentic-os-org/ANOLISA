//! Project Qwen Code's JSONL transcript tree into ATIF.

use std::collections::{HashMap, HashSet};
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
    if conversation_type(record).is_none() && field(record, "type") != Some("system") {
        return None;
    }
    match record.get("parentUuid")? {
        Value::Null | Value::String(_) => field(record, "uuid"),
        _ => None,
    }
}

fn parts(record: &Value) -> impl Iterator<Item = &Value> + Clone {
    record["message"]["parts"].as_array().into_iter().flatten()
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
        && (record["message"]["parts"].is_array()
            || record["usageMetadata"]["promptTokenCount"].is_number())
}

pub fn is_qwen_chat(events: &[Value]) -> bool {
    events.iter().any(is_anchor)
}

fn is_conversation_record(record: &Value) -> bool {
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
        .find(|event| is_anchor(event))
        .and_then(|event| field(event, "sessionId"))
        .context("no Qwen Code transcript records")?;
    let mut records: HashMap<&str, Vec<&Value>> = HashMap::new();
    let mut leaf = None;
    for record in events {
        let Some(uuid) = record_id(record) else {
            continue;
        };
        // A file maps to one stored trajectory. Never publish a different
        // session under that key just because it supplied the last message.
        anyhow::ensure!(
            field(record, "sessionId") == Some(session),
            "Qwen Code transcript contains multiple session IDs"
        );
        if is_conversation_record(record) {
            records.entry(uuid).or_default().push(record);
            leaf = Some(uuid);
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
        .find_map(|r| r["usageMetadata"].as_object())?;
    let prompt = counts.get("promptTokenCount").and_then(Value::as_u64);
    let cached = counts
        .get("cachedContentTokenCount")
        .and_then(Value::as_u64)
        .unwrap_or(0)
        .min(prompt.unwrap_or(0));
    let completion = ["candidatesTokenCount", "thoughtsTokenCount"]
        .iter()
        .filter_map(|key| counts.get(*key)?.as_u64())
        .reduce(u64::saturating_add);
    if prompt.is_none() && completion.is_none() {
        return None;
    }
    // Qwen prompt usage includes cached input; the shared converter adds it.
    Some(json!({
        "input_tokens": prompt.map(|total| total - cached),
        "cache_read_input_tokens": cached,
        "output_tokens": completion,
    }))
}

fn hook_context(text: &str) -> bool {
    const OPEN: &str = "<qwen:user-prompt-submit-context>";
    const CLOSE: &str = "</qwen:user-prompt-submit-context>";
    let Some(body) = text
        .trim()
        .strip_prefix(OPEN)
        .and_then(|s| s.strip_suffix(CLOSE))
    else {
        return false;
    };
    body.starts_with('\n') && body.ends_with('\n') && !body.contains(OPEN) && !body.contains(CLOSE)
}

enum Prompt<'a> {
    Original,
    WithoutLastPart,
    Display(&'a str),
}

// Qwen Code projects the user prompt after joining fragments. Older records
// may carry displayText without any indication that a hook changed the prompt.
fn prompt<'a>(fragments: &[&'a Value]) -> Prompt<'a> {
    let Some(first) = fragments.first().filter(|r| r["type"] == "user") else {
        return Prompt::Original;
    };
    let payload = &first["systemPayload"];
    let tagged = fragments
        .iter()
        .flat_map(|r| parts(r))
        .skip(1)
        .last()
        .and_then(|part| field(part, "text"))
        .is_some_and(hook_context);
    match payload["displayText"].as_str() {
        Some(text) if tagged || payload["hookContext"].is_string() => Prompt::Display(text),
        _ if tagged && !payload.is_object() => Prompt::WithoutLastPart,
        _ => Prompt::Original,
    }
}

fn blocks(fragments: &[&Value], pending: &mut HashMap<String, String>) -> Vec<Value> {
    let mut blocks = Vec::new();
    let prompt = prompt(fragments);
    if let Prompt::Display(text) = prompt {
        blocks.push(json!({"type":"text","text":text}));
    }
    // A UUID can split a call ID and status from the reply. An unkeyed
    // status belongs to one response, never to a whole batch.
    let replies = |r: &Value| {
        parts(r)
            .filter(|p| p["functionResponse"].is_object())
            .count()
    };
    let single = fragments.iter().map(|r| replies(r)).sum::<usize>() == 1;
    let mut by_id = HashMap::new();
    let metadata = fragments.iter().filter_map(|r| r.get("toolCallResult"));
    let shared = metadata.clone().find(|v| v.is_object());
    for info in metadata {
        if let Some(id) = field(info, "callId") {
            by_id.entry(id).or_insert(info);
        }
    }
    let mut entries = fragments
        .iter()
        .flat_map(|r| {
            let local = r.get("toolCallResult").filter(|v| v.is_object());
            let sole = if single {
                local.or(shared)
            } else {
                local.filter(|_| replies(r) == 1)
            };
            parts(r).map(move |p| {
                let id = p
                    .get("functionResponse")
                    .and_then(|reply| field(reply, "id").or_else(|| field(sole?, "callId")));
                (*r, p, sole, id)
            })
        })
        .peekable();
    // Never let a name-only reply consume a call identified elsewhere in the batch.
    let mut reserved = HashSet::new();
    let mut anonymous = HashMap::new();
    for (_, part, _, id) in entries.clone() {
        if let Some(id) = id {
            reserved.insert(id);
        } else if let Some(name) = field(&part["functionResponse"], "name") {
            *anonymous.entry(name).or_insert(0) += 1;
        }
    }
    while let Some((record, part, sole, explicit)) = entries.next() {
        match prompt {
            Prompt::Display(_) if part["text"].is_string() => continue,
            Prompt::WithoutLastPart if entries.peek().is_none() => break,
            _ => {}
        }
        let uuid = field(record, "uuid").unwrap_or("qwen");
        if let Some(name) = field(&part["functionCall"], "name") {
            let call = &part["functionCall"];
            let id = field(call, "id")
                .map(str::to_owned)
                .unwrap_or_else(|| format!("{uuid}:call:{}", blocks.len()));
            pending.insert(id.clone(), name.to_owned());
            blocks.push(json!({"type":"tool_use","id":id,"name":name,"input":call["args"]}));
        } else if part["functionResponse"].is_object() {
            let response = &part["functionResponse"];
            let inferred = || {
                let name = field(response, "name")?;
                if anonymous.get(name) != Some(&1) {
                    return None;
                }
                let mut candidates = pending
                    .iter()
                    .filter(|(id, tool)| tool.as_str() == name && !reserved.contains(id.as_str()));
                let (id, _) = candidates.next()?;
                candidates.next().is_none().then_some(id.as_str())
            };
            let id = explicit
                .or_else(inferred)
                .map(str::to_owned)
                .unwrap_or_else(|| format!("{uuid}:unmatched:{}", blocks.len()));
            pending.remove(&id);
            let status = by_id
                .get(id.as_str())
                .copied()
                .or_else(|| sole.filter(|info| field(info, "callId").is_none()))
                .and_then(|info| field(info, "status"));
            let output = &response["response"];
            let failed = matches!(status, Some("error" | "cancelled"))
                || declared_tool_failure(output).unwrap_or_else(|| {
                    output
                        .get("error")
                        .is_some_and(|value| !matches!(value, Value::Null | Value::Bool(false)))
                });
            blocks.push(
                json!({"type":"tool_result","tool_use_id":id,"content":output,"is_error":failed}),
            );
        } else if let Some(text) =
            field(part, "text").filter(|_| field(record, "type") != Some("tool_result"))
        {
            if part["thought"] == true {
                blocks.push(json!({"type":"thinking","thinking":text}));
            } else {
                blocks.push(json!({"type":"text","text":text}));
            }
        }
    }
    blocks
}

pub fn convert_qwen_events(events: &[Value], fallback_project: &str) -> Result<AtifTrajectory> {
    let mut pending = HashMap::new();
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
        // A subagent can record a round's usage with no text and emit the
        // tool call under a separate UUID. The converter joins the turn.
        let metrics = usage(&fragments);
        if !content.is_empty() || (kind == "assistant" && metrics.is_some()) {
            normalized.push(json!({
                "type": kind, "sessionId": first["sessionId"], "timestamp": timestamp,
                "cwd": first["cwd"], "version": first["version"],
                "message": {"role":kind,"model":model,"content":content,"usage":metrics},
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
