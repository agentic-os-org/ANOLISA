//! Cline task files → ATIF v1.7 converter.
//!
//! Cline (VS Code extension `saoudrizwan.claude-dev`) persists each task under
//! `<UserDataDir>/User/globalStorage/saoudrizwan.claude-dev/tasks/<task-id>/`:
//! `api_conversation_history.json` holds the raw Anthropic `MessageParam[]`
//! model transcript (string/array content, `tool_use`/`tool_result` blocks —
//! but no timestamps and no usage), while `ui_messages.json` holds the UI
//! record stream (`{ts, type: "say"|"ask", ...}`) whose `api_req_started`
//! records carry per-request usage. The api file is the discovered session
//! unit; [`append_ui_records`] merges the sibling ui stream so conversion
//! recovers timestamps and token/cost totals, then the api records are wrapped
//! into the Claude-style envelope and delegated to the shared converter —
//! Cline's transcript already IS the Anthropic message shape.

use std::collections::{HashMap, VecDeque};
use std::path::Path;

use anyhow::{Context, Result};
use sha2::{Digest, Sha256};

use agentsight_atif::{AtifTrajectory, FinalMetrics};

/// Standard VS Code task roots on Linux.
pub const LINUX_TASKS_ROOT: &str = ".config/Code/User/globalStorage/saoudrizwan.claude-dev/tasks";
/// Standard VS Code task roots on macOS.
pub const MACOS_TASKS_ROOT: &str =
    "Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev/tasks";
/// Standard VS Code task roots supported by local discovery.
pub const TASKS_ROOTS: &[&str] = &[LINUX_TASKS_ROOT, MACOS_TASKS_ROOT];
pub(crate) const STORAGE_DIR: &str = "saoudrizwan.claude-dev";
/// The Cline file that represents one discoverable task.
pub const API_HISTORY_FILENAME: &str = "api_conversation_history.json";

/// Cache all inputs to a task, including usage saved after the API history.
/// The negative fingerprint cannot match a legacy nonnegative byte count.
pub(crate) fn scan_fingerprint(
    path: &Path,
    project: &str,
    api_size: i64,
    api_mtime_ns: i64,
) -> Result<i64> {
    let mut digest = Sha256::new();
    // Recollect cached Cline tasks that lost the model ID during conversion.
    digest.update(b"agentsight-cline-files-v4-model\0");
    digest.update(api_size.to_le_bytes());
    digest.update(api_mtime_ns.to_le_bytes());
    digest.update((project.len() as u64).to_le_bytes());
    digest.update(project.as_bytes());
    let ui = path.with_file_name("ui_messages.json");
    match std::fs::metadata(&ui) {
        Ok(meta) => {
            digest.update([1]);
            digest.update(meta.len().to_le_bytes());
            let modified = meta
                .modified()
                .with_context(|| format!("mtime {}", ui.display()))?;
            let ns = modified
                .duration_since(std::time::UNIX_EPOCH)
                .map(|duration| i64::try_from(duration.as_nanos()).unwrap_or(i64::MAX))
                .unwrap_or(0);
            digest.update(ns.to_le_bytes());
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => digest.update([0]),
        Err(error) => return Err(error).with_context(|| format!("stat {}", ui.display())),
    }
    let hash = digest.finalize();
    let mut bytes = [0; 8];
    bytes.copy_from_slice(&hash[..8]);
    Ok(i64::from_le_bytes(bytes) | i64::MIN)
}

/// Derive the task identity from an API history path.
pub fn task_session_id(path: &Path) -> Option<String> {
    if path.file_name()?.to_str()? != API_HISTORY_FILENAME {
        return None;
    }
    let id = path.parent()?.file_name()?.to_string_lossy().into_owned();
    (!id.is_empty()).then_some(id)
}

const MAX_TASK_HISTORY_BYTES: u64 = 16 * 1024 * 1024;
const MAX_UI_MESSAGES_BYTES: u64 = 64 * 1024 * 1024;

/// Map task IDs to project names using Cline's optional task-history index.
///
/// Both legacy numeric IDs and newer ULIDs are accepted. Missing, malformed,
/// or incomplete history yields an empty or partial map and never blocks task
/// discovery.
pub fn task_projects(tasks_root: &Path) -> HashMap<String, String> {
    task_projects_for_owner(tasks_root, None)
}

pub(crate) fn task_projects_for_owner(
    tasks_root: &Path,
    expected_uid: Option<u32>,
) -> HashMap<String, String> {
    let mut projects = HashMap::new();
    let Some(storage_root) = tasks_root.parent() else {
        return projects;
    };
    let state_dir = storage_root.join("state");
    if !crate::discovery::is_safe_dir_for_owner(&state_dir, expected_uid) {
        return projects;
    }
    let Ok(content) = crate::discovery::read_nofollow_regular_string(
        &state_dir.join("taskHistory.json"),
        MAX_TASK_HISTORY_BYTES,
        expected_uid,
    ) else {
        return projects;
    };
    let Ok(history) = serde_json::from_str::<Vec<serde_json::Value>>(&content) else {
        return projects;
    };
    for item in &history {
        let Some(project) = item
            .get("cwdOnTaskInitialization")
            .and_then(|value| value.as_str())
            .and_then(|cwd| Path::new(cwd).file_name())
            .map(|name| name.to_string_lossy().into_owned())
            .filter(|name| !name.is_empty())
        else {
            continue;
        };
        for key in ["id", "ulid"] {
            if let Some(id) = item
                .get(key)
                .and_then(|value| value.as_str())
                .filter(|id| !id.is_empty())
            {
                projects.insert(id.to_string(), project.clone());
            }
        }
    }
    projects
}

/// Per-request usage recovered from an `api_req_started` ui record.
#[derive(Debug, Clone, Copy)]
struct RequestUsage {
    first_ts_ms: Option<i64>,
    last_ts_ms: Option<i64>,
    has_usage: bool,
    prompt: u64,
    completion: u64,
    cache_read: u64,
    cache_write: u64,
}

impl RequestUsage {
    fn merge(&mut self, next: Self) {
        self.first_ts_ms = match (self.first_ts_ms, next.first_ts_ms) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (a, b) => a.or(b),
        };
        self.last_ts_ms = match (self.last_ts_ms, next.last_ts_ms) {
            (Some(a), Some(b)) => Some(a.max(b)),
            (a, b) => a.or(b),
        };
        self.has_usage |= next.has_usage;
        self.prompt = self.prompt.saturating_add(next.prompt);
        self.completion = self.completion.saturating_add(next.completion);
        self.cache_read = self.cache_read.saturating_add(next.cache_read);
        self.cache_write = self.cache_write.saturating_add(next.cache_write);
    }

    fn timestamp_for_role(&self, role: &str) -> Option<i64> {
        if role == "user" {
            self.first_ts_ms
        } else {
            self.last_ts_ms
        }
    }
}

/// Return `true` when the events look like a Cline task: an api-history
/// record (`{role, content}` with no Claude-style envelope) or a ui record
/// (`{type: say|ask, say|ask}`) — shapes the Claude/Gemini/Codex streams,
/// which all carry a `type` envelope or an `id`, never hit.
pub fn is_cline_task(events: &[serde_json::Value]) -> bool {
    events.iter().any(|e| is_api_record(e) || is_ui_record(e))
}

/// An `api_conversation_history.json` record: a bare Anthropic `MessageParam`
/// (`{role, content}`) without the `{type, message}` envelope Claude-style
/// JSONL uses.
fn is_api_record(event: &serde_json::Value) -> bool {
    let Some(obj) = event.as_object() else {
        return false;
    };
    matches!(
        obj.get("role").and_then(|v| v.as_str()),
        Some("user") | Some("assistant")
    ) && obj.contains_key("content")
        && !obj.contains_key("type")
        && !obj.contains_key("message")
}

/// A `ui_messages.json` record: `{ts, type: "say"|"ask", say?/ask?, text?}`.
fn is_ui_record(event: &serde_json::Value) -> bool {
    let Some(obj) = event.as_object() else {
        return false;
    };
    matches!(
        obj.get("type").and_then(|v| v.as_str()),
        Some("say") | Some("ask")
    ) && (obj.contains_key("say") || obj.contains_key("ask"))
}

/// Parse a whole-file JSON record array (Cline writes its task files with
/// `JSON.stringify(..., null, 2)`, so no single line parses as JSONL).
///
/// Returns `None` unless the document is a non-empty array holding at least
/// one recognizable record, so pretty-printed foreign JSON is never absorbed.
pub fn record_array(content: &str) -> Option<Vec<serde_json::Value>> {
    let content = content.strip_prefix('\u{feff}').unwrap_or(content).trim();
    let doc = serde_json::from_str::<serde_json::Value>(content).ok()?;
    let arr = doc.as_array()?;
    (!arr.is_empty() && arr.iter().any(|e| is_api_record(e) || is_ui_record(e)))
        .then(|| arr.clone())
}

/// Unwrap a whole record array that arrived as one compact JSONL line —
/// `load_jsonl_events` parses that single line into one array event, which
/// would hide the records from per-record detection.
pub fn normalize_events(events: &mut Vec<serde_json::Value>) {
    if events.len() == 1 {
        if let Some(arr) = events[0].as_array() {
            if arr.iter().any(|e| is_api_record(e) || is_ui_record(e)) {
                *events = arr.clone();
            }
        }
    }
}

/// Append the sibling `ui_messages.json` records to the event list.
///
/// The collector fingerprints both files so late UI-only usage updates trigger
/// ingestion even when the API history has already finished. A
/// missing or unparsable sibling leaves the events unchanged.
pub fn append_ui_records(session_path: &Path, events: &mut Vec<serde_json::Value>) {
    if let Err(error) = try_append_ui_records(session_path, events) {
        log::debug!("{error:#}");
    }
}

pub(crate) fn try_append_ui_records(
    session_path: &Path,
    events: &mut Vec<serde_json::Value>,
) -> Result<()> {
    // Guard against ingesting the ui stream twice when the discovered file
    // is itself `ui_messages.json` (a scan_dirs misconfiguration).
    if session_path
        .file_name()
        .is_some_and(|n| n == "ui_messages.json")
    {
        return Ok(());
    }
    let Some(dir) = session_path.parent() else {
        return Ok(());
    };
    let path = dir.join("ui_messages.json");
    let content =
        match crate::discovery::read_nofollow_regular_string(&path, MAX_UI_MESSAGES_BYTES, None) {
            Ok(content) => content,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            Err(error) => return Err(error).with_context(|| format!("read {}", path.display())),
        };
    if let Some(records) = record_array(&content) {
        events.extend(records);
    }
    Ok(())
}

/// Convert Cline task events into an ATIF v1.7 trajectory.
///
/// Api records become Claude-style events (Cline persists raw Anthropic
/// `MessageParam`s) and share the converter with Qoder/Claude Code. Ui
/// records contribute timestamps — via `conversationHistoryIndex` when
/// present, else the surrounding request's ts — and per-assistant-record
/// usage from `api_req_started`. History indexes anchor requests to their
/// responses; index-less histories retain sequential request slots. The
/// trajectory totals always sum every request exactly once.
pub fn convert_cline_events(
    events: &[serde_json::Value],
    agent_name: &str,
) -> Result<AtifTrajectory> {
    let api_records: Vec<&serde_json::Value> = events.iter().filter(|e| is_api_record(e)).collect();
    let mut requests: VecDeque<RequestUsage> = VecDeque::new();
    let mut indexed_requests: HashMap<usize, RequestUsage> = HashMap::new();
    let mut ts_by_api_index: HashMap<usize, i64> = HashMap::new();
    let mut cost_sum = 0.0f64;
    let mut cost_seen = false;
    let mut usage_seen = false;
    // Totals are accumulated over every usage-bearing request — not over the
    // per-step metrics — so a ui stream momentarily ahead of the api file
    // (live task, response not yet persisted) still counts every request.
    let mut totals = (0u64, 0u64, 0u64, 0u64); // prompt, completion, cache_read, cache_write

    for event in events.iter().filter(|e| is_ui_record(e)) {
        let is_req_start = event.get("say").and_then(|v| v.as_str()) == Some("api_req_started");
        if let (Some(idx), Some(ts)) = (
            event
                .get("conversationHistoryIndex")
                .and_then(|v| v.as_i64()),
            event.get("ts").and_then(|v| v.as_i64()),
        ) {
            if !is_req_start {
                // UI text can be saved while the API history still ends at
                // the user record. The initial task precedes even that row.
                let is_task = event.get("say").and_then(|v| v.as_str()) == Some("task");
                let target = if is_task && idx == -1 {
                    Some(0)
                } else {
                    usize::try_from(idx).ok()
                };
                if let Some(index) = target {
                    let index = if !is_task
                        && api_records
                            .get(index)
                            .and_then(|r| r.get("role"))
                            .and_then(|r| r.as_str())
                            == Some("user")
                    {
                        index.saturating_add(1)
                    } else {
                        index
                    };
                    ts_by_api_index.entry(index).or_insert(ts);
                }
            }
        }
        if !is_req_start {
            continue;
        }
        let text = event.get("text").and_then(|v| v.as_str()).unwrap_or("");
        let usage =
            serde_json::from_str::<serde_json::Value>(text).unwrap_or(serde_json::Value::Null);
        let prompt = usage.get("tokensIn").and_then(|v| v.as_u64());
        let completion = usage.get("tokensOut").and_then(|v| v.as_u64());
        if let Some(cost) = usage.get("cost").and_then(|v| v.as_f64()) {
            cost_sum += cost;
            cost_seen = true;
        }
        let ts_ms = event.get("ts").and_then(|v| v.as_i64());
        let req = RequestUsage {
            first_ts_ms: ts_ms,
            last_ts_ms: ts_ms,
            has_usage: prompt.is_some()
                || completion.is_some()
                || usage.get("cacheReads").and_then(|v| v.as_u64()).is_some()
                || usage.get("cacheWrites").and_then(|v| v.as_u64()).is_some(),
            prompt: prompt.unwrap_or(0),
            completion: completion.unwrap_or(0),
            cache_read: usage
                .get("cacheReads")
                .and_then(|v| v.as_u64())
                .unwrap_or(0),
            cache_write: usage
                .get("cacheWrites")
                .and_then(|v| v.as_u64())
                .unwrap_or(0),
        };
        totals.0 = totals.0.saturating_add(req.prompt);
        totals.1 = totals.1.saturating_add(req.completion);
        totals.2 = totals.2.saturating_add(req.cache_read);
        totals.3 = totals.3.saturating_add(req.cache_write);
        usage_seen |= req.has_usage;
        if let Some(index) = event
            .get("conversationHistoryIndex")
            .and_then(|v| v.as_i64())
        {
            // Request markers are written before the next user API record;
            // older writers can instead point at that user record itself.
            let anchor_is_user = usize::try_from(index)
                .ok()
                .and_then(|i| api_records.get(i))
                .and_then(|r| r.get("role"))
                .and_then(|r| r.as_str())
                == Some("user");
            if let Some(response) = index
                .checked_add(if anchor_is_user { 1 } else { 2 })
                .and_then(|i| usize::try_from(i).ok())
                .filter(|i| {
                    api_records
                        .get(*i)
                        .and_then(|r| r.get("role"))
                        .and_then(|r| r.as_str())
                        == Some("assistant")
                })
            {
                // Retried requests share the same response index; accumulate
                // every attempt so step metrics match trajectory totals and a
                // token-less retry cannot wipe earlier usage.
                match indexed_requests.entry(response) {
                    std::collections::hash_map::Entry::Occupied(mut existing) => {
                        existing.get_mut().merge(req);
                    }
                    std::collections::hash_map::Entry::Vacant(slot) => {
                        slot.insert(req);
                    }
                }
            }
        } else {
            // Preserve failed/unfinished request slots even without tokens.
            requests.push_back(req);
        }
    }

    let mut wrapped = Vec::with_capacity(api_records.len());
    for (index, record) in api_records.iter().enumerate() {
        let role = record.get("role").and_then(|v| v.as_str()).unwrap_or("");
        let content = record
            .get("content")
            .cloned()
            .unwrap_or(serde_json::Value::Null);
        // Cline appends an auto-generated <environment_details> text block to
        // every user record; without stripping it, tool-result carriers would
        // look like mixed user turns and leak environment noise into every
        // user step message.
        let content = if role == "user" {
            let stripped = strip_environment_details(&content);
            if content_is_empty(&stripped) {
                continue;
            }
            stripped
        } else {
            content
        };

        let mut message = serde_json::json!({"role": role, "content": content});
        let response_index = if role == "user" {
            index.saturating_add(1)
        } else {
            index
        };
        let indexed = indexed_requests.get(&response_index);
        let request = indexed.or_else(|| requests.front());
        if role == "assistant" {
            // The API record identifies the reply even when UI retries share an index.
            if let Some(model) = record
                .get("modelInfo")
                .and_then(|info| info.get("modelId"))
                .and_then(|id| id.as_str())
                .filter(|id| !id.trim().is_empty())
            {
                message["model"] = serde_json::Value::String(model.to_owned());
            }
            if let Some(req) = request {
                if req.has_usage {
                    message["usage"] = serde_json::json!({
                        // Anthropic usage excludes cache from input_tokens;
                        // the shared converter folds the cache fields back in.
                        "input_tokens": req.prompt,
                        "output_tokens": req.completion,
                        "cache_read_input_tokens": req.cache_read,
                        "cache_creation_input_tokens": req.cache_write,
                    });
                }
            }
        }
        let timestamp = ts_by_api_index
            .get(&index)
            .copied()
            .or_else(|| request.and_then(|req| req.timestamp_for_role(role)))
            .and_then(iso_from_ms);
        if role == "assistant" && indexed.is_none() {
            // Consumed only after both the user turn ahead (which peeked the
            // same request for its timestamp) and this response used it.
            requests.pop_front();
        }
        wrapped.push(serde_json::json!({
            "type": role,
            "timestamp": timestamp,
            "message": message,
        }));
    }

    let mut trajectory = crate::atif::convert_qoder_events(&wrapped, agent_name)?;
    // Totals come from the ui request stream rather than the summed step
    // metrics: a live task's ui stream can be a request ahead of the
    // persisted api file, so every usage-bearing request is counted exactly
    // once regardless of which records the api file already holds.
    if usage_seen || cost_seen {
        let metrics = trajectory
            .final_metrics
            .get_or_insert_with(|| FinalMetrics {
                total_prompt_tokens: Some(0),
                total_completion_tokens: Some(0),
                total_cached_tokens: Some(0),
                total_cost_usd: None,
                total_steps: Some(trajectory.steps.len()),
                extra: None,
            });
        if usage_seen {
            // Match the shared converter's convention: the prompt total folds
            // the cache fields back into Anthropic's cache-exclusive tokensIn.
            metrics.total_prompt_tokens = Some(totals.0 + totals.2 + totals.3);
            metrics.total_completion_tokens = Some(totals.1);
            metrics.total_cached_tokens = Some(totals.2);
        }
        if cost_seen {
            // Cline is the only source that reports per-request cost; round to
            // micro-dollars so float accumulation never shows phantom precision.
            metrics.total_cost_usd = Some((cost_sum * 1e6).round() / 1e6);
        }
    }
    Ok(trajectory)
}

/// Cline-private session info destined for the ATIF `extra` field: replayed
/// message counts plus the fallback project, mirroring
/// `qoder::extract_private_metadata`. Counts describe api records; consecutive
/// assistant records (interruption annotations) merge into one step.
pub fn extract_private_metadata(
    events: &[serde_json::Value],
    fallback_project: &str,
) -> HashMap<String, serde_json::Value> {
    let mut user_count = 0u64;
    let mut assistant_count = 0u64;
    let mut in_assistant_turn = false;

    for event in events.iter().filter(|e| is_api_record(e)) {
        let content = event.get("content").unwrap_or(&serde_json::Value::Null);
        match event.get("role").and_then(|v| v.as_str()) {
            Some("user") => {
                if user_yields_step(content) {
                    user_count += 1;
                    in_assistant_turn = false;
                } else if !content_is_empty(&strip_environment_details(content)) {
                    // Tool-result carriers stay in the event stream and end the
                    // current assistant turn; environment-only user records are skipped.
                    in_assistant_turn = false;
                }
            }
            Some("assistant") => {
                if !content_is_empty(content) && !in_assistant_turn {
                    assistant_count += 1;
                    in_assistant_turn = true;
                }
            }
            _ => in_assistant_turn = false,
        }
    }

    let mut extra = HashMap::new();
    extra.insert(
        "user_message_count".into(),
        serde_json::Value::from(user_count),
    );
    extra.insert(
        "assistant_message_count".into(),
        serde_json::Value::from(assistant_count),
    );
    extra.insert(
        "project".into(),
        serde_json::Value::String(fallback_project.to_string()),
    );
    extra
}

/// Convert a path-backed Cline API history document, including sibling UI and
/// task-history metadata. Returns `None` for content that is not a Cline task.
pub fn convert_task_file(path: &Path, content: &str) -> Option<Result<AtifTrajectory>> {
    let mut events = record_array(content)?;
    if let Err(error) = try_append_ui_records(path, &mut events) {
        return Some(Err(error));
    }
    let session_id = task_session_id(path);
    let project = session_id
        .as_deref()
        .and_then(|id| {
            let tasks_root = path.parent()?.parent()?;
            task_projects(tasks_root).remove(id)
        })
        .unwrap_or_else(|| "(default)".to_string());
    Some(
        convert_cline_events(&events, "cline").map(|mut trajectory| {
            trajectory.session_id = session_id;
            trajectory
                .extra
                .get_or_insert_with(Default::default)
                .extend(extract_private_metadata(&events, &project));
            trajectory
        }),
    )
}

/// A user record that yields a step: genuine text beyond the auto-injected
/// environment block (result-only carriers and injected-only records do not).
fn user_yields_step(content: &serde_json::Value) -> bool {
    match content {
        serde_json::Value::String(s) => !s.trim().is_empty(),
        serde_json::Value::Array(blocks) => blocks.iter().any(|b| {
            b.get("type").and_then(|v| v.as_str()) == Some("text")
                && !is_environment_details(b)
                && b.get("text")
                    .and_then(|v| v.as_str())
                    .is_some_and(|t| !t.trim().is_empty())
        }),
        _ => false,
    }
}

fn content_is_empty(content: &serde_json::Value) -> bool {
    match content {
        serde_json::Value::String(s) => s.trim().is_empty(),
        serde_json::Value::Array(blocks) => blocks.is_empty(),
        serde_json::Value::Null => true,
        _ => false,
    }
}

/// Drop the auto-injected `<environment_details>` text blocks from a user
/// record's content array; every other block (and plain string content)
/// passes through untouched.
fn strip_environment_details(content: &serde_json::Value) -> serde_json::Value {
    let Some(blocks) = content.as_array() else {
        return content.clone();
    };
    serde_json::Value::Array(
        blocks
            .iter()
            .filter(|b| !is_environment_details(b))
            .cloned()
            .collect(),
    )
}

fn is_environment_details(block: &serde_json::Value) -> bool {
    block.get("type").and_then(|v| v.as_str()) == Some("text")
        && block
            .get("text")
            .and_then(|v| v.as_str())
            .is_some_and(|t| t.trim_start().starts_with("<environment_details>"))
}

/// Epoch milliseconds → RFC 3339 with millisecond precision (the string shape
/// every other converter's timestamps already use).
fn iso_from_ms(ms: i64) -> Option<String> {
    chrono::DateTime::from_timestamp_millis(ms)
        .map(|dt| dt.to_rfc3339_opts(chrono::SecondsFormat::Millis, true))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Modeled on a real `tasks/<task-id>/api_conversation_history.json`.
    fn api_content() -> String {
        concat!(
            "[\n",
            "  {\n",
            "    \"role\": \"user\",\n",
            "    \"content\": [\n",
            "      {\n",
            "        \"type\": \"text\",\n",
            "        \"text\": \"Where does Cline store task history?\"\n",
            "      },\n",
            "      {\n",
            "        \"type\": \"text\",\n",
            "        \"text\": \"<environment_details>\\n# VSCode Workspace Files\\n</environment_details>\"\n",
            "      }\n",
            "    ]\n",
            "  },\n",
            "  {\n",
            "    \"role\": \"assistant\",\n",
            "    \"content\": [\n",
            "      {\n",
            "        \"type\": \"text\",\n",
            "        \"text\": \"I'll check the globalStorage directory.\"\n",
            "      },\n",
            "      {\n",
            "        \"type\": \"tool_use\",\n",
            "        \"id\": \"toolu_01\",\n",
            "        \"name\": \"execute_command\",\n",
            "        \"input\": {\n",
            "          \"command\": \"ls\"\n",
            "        }\n",
            "      }\n",
            "    ]\n",
            "  },\n",
            "  {\n",
            "    \"role\": \"user\",\n",
            "    \"content\": [\n",
            "      {\n",
            "        \"type\": \"tool_result\",\n",
            "        \"tool_use_id\": \"toolu_01\",\n",
            "        \"content\": \"tasks\\nsettings\"\n",
            "      },\n",
            "      {\n",
            "        \"type\": \"text\",\n",
            "        \"text\": \"<environment_details>\\n# VSCode Workspace Files\\n</environment_details>\"\n",
            "      }\n",
            "    ]\n",
            "  },\n",
            "  {\n",
            "    \"role\": \"assistant\",\n",
            "    \"content\": [\n",
            "      {\n",
            "        \"type\": \"text\",\n",
            "        \"text\": \"Cline stores tasks under globalStorage/saoudrizwan.claude-dev.\"\n",
            "      }\n",
            "    ]\n",
            "  }\n",
            "]\n",
        )
        .to_string()
    }

    /// Modeled on the matching `ui_messages.json`.
    fn ui_content() -> String {
        concat!(
            "[",
            "{\"ts\":1763071201000,\"type\":\"say\",\"say\":\"task\",\"text\":\"Where does Cline store task history?\",\"conversationHistoryIndex\":0},",
            "{\"ts\":1763071201500,\"type\":\"say\",\"say\":\"api_req_started\",\"text\":\"{\\\"request\\\":\\\"<task>\\\",\\\"tokensIn\\\":120,\\\"tokensOut\\\":80,\\\"cacheWrites\\\":1000,\\\"cacheReads\\\":500,\\\"cost\\\":0.0035}\",\"conversationHistoryIndex\":0},",
            "{\"ts\":1763071210000,\"type\":\"say\",\"say\":\"text\",\"text\":\"I'll check the globalStorage directory.\",\"conversationHistoryIndex\":1},",
            "{\"ts\":1763071212000,\"type\":\"ask\",\"ask\":\"command\",\"text\":\"ls\",\"conversationHistoryIndex\":1},",
            "{\"ts\":1763071220000,\"type\":\"say\",\"say\":\"api_req_started\",\"text\":\"{\\\"request\\\":\\\"ls\\\",\\\"tokensIn\\\":200,\\\"tokensOut\\\":40,\\\"cacheReads\\\":1500,\\\"cost\\\":0.0021}\",\"conversationHistoryIndex\":2},",
            "{\"ts\":1763071230000,\"type\":\"say\",\"say\":\"completion_result\",\"text\":\"Cline stores tasks under globalStorage/saoudrizwan.claude-dev.\",\"conversationHistoryIndex\":3}",
            "]",
        )
        .to_string()
    }

    fn merged_events() -> Vec<serde_json::Value> {
        let mut events = record_array(&api_content()).expect("api fixture parses");
        events.extend(record_array(&ui_content()).expect("ui fixture parses"));
        events
    }

    #[test]
    fn test_is_cline_task() {
        assert!(is_cline_task(&merged_events()));
        let claude = crate::qoder::load_jsonl_events(
            "{\"type\":\"user\",\"timestamp\":\"2026-07-25T10:00:00Z\",\"message\":{\"role\":\"user\",\"content\":\"hi\"}}\n",
        );
        assert!(!is_cline_task(&claude));
        let codex = crate::qoder::load_jsonl_events(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-1\"}}\n",
        );
        assert!(!is_cline_task(&codex));
        let gemini = crate::qoder::load_jsonl_events(
            "{\"id\":\"m1\",\"timestamp\":\"2026-10-22T09:00:01Z\",\"type\":\"user\",\"content\":\"q\"}\n",
        );
        assert!(!is_cline_task(&gemini));
    }

    #[test]
    fn test_record_array_rejects_foreign_json() {
        assert_eq!(
            record_array(&api_content()).map(|r| r.len()),
            Some(4),
            "pretty-printed api history parses as a record array"
        );
        assert!(record_array("{\n  \"type\": \"user\"\n}\n").is_none());
        assert!(record_array("[]").is_none());
        assert!(record_array("not json").is_none());
    }

    #[test]
    fn test_convert_basic_flow() {
        let traj = convert_cline_events(&merged_events(), "cline").unwrap();

        assert_eq!(traj.agent.name, "cline");
        traj.validate_step_ids().unwrap();

        // user + agent(tool) + agent(final); the tool-result carrier yields
        // no user step and the environment block never leaks.
        assert_eq!(traj.steps.len(), 3, "steps: {:?}", traj.steps);
        assert_eq!(
            traj.steps[0].message,
            "Where does Cline store task history?"
        );
        assert_eq!(
            traj.steps[0].timestamp.as_deref(),
            Some("2025-11-13T22:00:01.000Z")
        );

        let tool_step = &traj.steps[1];
        assert_eq!(tool_step.message, "I'll check the globalStorage directory.");
        assert_eq!(
            tool_step.timestamp.as_deref(),
            Some("2025-11-13T22:00:10.000Z")
        );
        let calls = tool_step.tool_calls.as_ref().unwrap();
        assert_eq!(calls[0].function_name, "execute_command");
        assert_eq!(calls[0].arguments, serde_json::json!({"command": "ls"}));
        let obs = tool_step.observation.as_ref().unwrap();
        assert_eq!(obs.results[0].source_call_id.as_deref(), Some("toolu_01"));
        assert_eq!(
            obs.results[0].content,
            Some(serde_json::json!("tasks\nsettings"))
        );

        // Usage pairs with the request that produced the record; the shared
        // converter folds cache back into the prompt total.
        let metrics = tool_step.metrics.as_ref().unwrap();
        assert_eq!(metrics.prompt_tokens, Some(120 + 500 + 1000));
        assert_eq!(metrics.completion_tokens, Some(80));
        assert_eq!(metrics.cached_tokens, Some(500));

        // Totals sum every ui request exactly once (R1: 120+500+1000,
        // R2: 200+1500), cache folded into the prompt total.
        let final_metrics = traj.final_metrics.as_ref().unwrap();
        assert_eq!(
            final_metrics.total_prompt_tokens,
            Some(120 + 500 + 1000 + 200 + 1500)
        );
        assert_eq!(final_metrics.total_completion_tokens, Some(120));
        assert_eq!(final_metrics.total_cached_tokens, Some(2000));
        let cost = final_metrics.total_cost_usd.unwrap();
        assert!((cost - 0.0056).abs() < 1e-9, "cost {cost}");
        assert_eq!(final_metrics.total_steps, Some(3));
    }

    #[test]
    fn test_convert_without_ui_records() {
        let events = record_array(&api_content()).unwrap();
        let traj = convert_cline_events(&events, "cline").unwrap();
        assert_eq!(traj.steps.len(), 3);
        assert!(traj.steps.iter().all(|s| s.timestamp.is_none()));
        assert!(traj.steps.iter().all(|s| s.metrics.is_none()));
        assert!(traj.final_metrics.is_none());
    }

    #[test]
    fn test_convert_fallback_timestamps_pair_with_requests() {
        // Older ui streams carry no conversationHistoryIndex: both records of
        // a turn fall back to the ts of the request between them.
        let mut events = record_array(&api_content()).unwrap();
        let ui = record_array(&ui_content())
            .unwrap()
            .into_iter()
            .map(|mut r| {
                if let Some(obj) = r.as_object_mut() {
                    obj.remove("conversationHistoryIndex");
                }
                r
            })
            .collect::<Vec<_>>();
        events.extend(ui);

        let traj = convert_cline_events(&events, "cline").unwrap();
        assert_eq!(
            traj.steps[0].timestamp.as_deref(),
            Some("2025-11-13T22:00:01.500Z")
        );
        assert_eq!(
            traj.steps[1].timestamp.as_deref(),
            Some("2025-11-13T22:00:01.500Z")
        );
        assert_eq!(
            traj.steps[2].timestamp.as_deref(),
            Some("2025-11-13T22:00:20.000Z")
        );
    }

    #[test]
    fn test_extract_private_metadata() {
        let extra = extract_private_metadata(&merged_events(), "myapp");
        assert_eq!(extra["user_message_count"], serde_json::json!(1));
        assert_eq!(extra["assistant_message_count"], serde_json::json!(2));
        assert_eq!(extra["project"], serde_json::json!("myapp"));
    }

    #[test]
    fn test_normalize_events_unwraps_compact_array() {
        // A compact single-line writer puts the whole array on one JSONL line.
        let compact = serde_json::to_string(&record_array(&api_content()).unwrap()).unwrap();
        let mut events = crate::qoder::load_jsonl_events(&compact);
        assert_eq!(events.len(), 1);
        normalize_events(&mut events);
        assert_eq!(events.len(), 4);
        assert!(is_cline_task(&events));

        // Foreign single events stay untouched.
        let mut foreign = crate::qoder::load_jsonl_events(
            "{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":\"hi\"}}\n",
        );
        normalize_events(&mut foreign);
        assert_eq!(foreign.len(), 1);
    }

    #[test]
    fn test_path_backed_task_conversion_and_project_metadata() {
        let base = std::env::temp_dir().join(format!("cline-path-{}", std::process::id()));
        let tasks = base.join(STORAGE_DIR).join("tasks");
        let task_id = "01K7W6W2F4R3J9N2M8D6V5S4T0";
        let task = tasks.join(task_id);
        std::fs::create_dir_all(&task).unwrap();
        let state = base.join(STORAGE_DIR).join("state");
        std::fs::create_dir_all(&state).unwrap();
        std::fs::write(
            state.join("taskHistory.json"),
            serde_json::json!([{
                "id": "1763071200000",
                "ulid": task_id,
                "cwdOnTaskInitialization": "/workspace/demo-app"
            }])
            .to_string(),
        )
        .unwrap();
        let api_path = task.join(API_HISTORY_FILENAME);
        std::fs::write(&api_path, api_content()).unwrap();
        std::fs::write(task.join("ui_messages.json"), ui_content()).unwrap();

        assert_eq!(task_session_id(&api_path).as_deref(), Some(task_id));
        assert!(task_session_id(&task.join("ui_messages.json")).is_none());
        let projects = task_projects(&tasks);
        assert_eq!(projects.get(task_id).map(String::as_str), Some("demo-app"));
        assert_eq!(
            projects.get("1763071200000").map(String::as_str),
            Some("demo-app")
        );

        let trajectory = convert_task_file(&api_path, &api_content())
            .unwrap()
            .unwrap();
        assert_eq!(trajectory.session_id.as_deref(), Some(task_id));
        assert_eq!(trajectory.extra.as_ref().unwrap()["project"], "demo-app");
        assert!(!trajectory.steps.is_empty());

        std::fs::write(state.join("taskHistory.json"), "not json").unwrap();
        assert!(task_projects(&tasks).is_empty());
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn path_conversion_distinguishes_optional_ui_from_read_errors() {
        struct Cleanup(std::path::PathBuf);
        impl Drop for Cleanup {
            fn drop(&mut self) {
                let _ = std::fs::remove_dir_all(&self.0);
            }
        }
        let dir = std::env::temp_dir().join(format!("cline-read-errors-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir(&dir).unwrap();
        let _cleanup = Cleanup(dir.clone());
        let api = dir.join(API_HISTORY_FILENAME);
        let ui = dir.join("ui_messages.json");
        let content = api_content();
        let convert = || convert_task_file(&api, &content).unwrap();
        assert_eq!(convert().unwrap().steps.len(), 3);
        for text in ["[]", "malformed"] {
            std::fs::write(&ui, text).unwrap();
            assert_eq!(convert().unwrap().steps.len(), 3);
        }
        // Invalid UTF-8 makes read_to_string fail even when running as root.
        std::fs::write(&ui, [0xff]).unwrap();
        let error = convert().unwrap_err();
        assert!(error.to_string().contains(ui.to_str().unwrap()));
        assert_eq!(
            error.downcast_ref::<std::io::Error>().unwrap().kind(),
            std::io::ErrorKind::InvalidData
        );
        // Backwards-compatible wrapper ignores read errors without mutating events.
        let mut events = record_array(&content).unwrap();
        let before = events.len();
        append_ui_records(&api, &mut events);
        assert_eq!(events.len(), before);
    }

    #[test]
    fn test_append_ui_records() {
        let dir = std::env::temp_dir().join(format!("cline-ui-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let api_path = dir.join("api_conversation_history.json");
        std::fs::write(&api_path, "[]").unwrap();
        std::fs::write(dir.join("ui_messages.json"), ui_content()).unwrap();

        let mut events = record_array(&api_content()).unwrap();
        let before = events.len();
        append_ui_records(&api_path, &mut events);
        assert_eq!(events.len(), before + 6);

        // A task directory without a ui sibling is a no-op.
        let bare = dir.join("bare-task");
        std::fs::create_dir_all(&bare).unwrap();
        let mut events2 = record_array(&api_content()).unwrap();
        append_ui_records(&bare.join("api_conversation_history.json"), &mut events2);
        assert_eq!(events2.len(), before);

        // The ui stream itself is never appended to itself.
        let mut events3 = record_array(&ui_content()).unwrap();
        let n = events3.len();
        append_ui_records(&dir.join("ui_messages.json"), &mut events3);
        assert_eq!(events3.len(), n);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_consecutive_assistant_and_env_only_user_records_merge_consistently() {
        let events = vec![
            serde_json::json!({
                "role": "user",
                "content": [{"type": "text", "text": "Fix the bug"}]
            }),
            serde_json::json!({
                "role": "assistant",
                "content": [{"type": "text", "text": "Part 1"}]
            }),
            serde_json::json!({
                "role": "user",
                "content": [{"type": "text", "text": "<environment_details>\n# Files\n</environment_details>"}]
            }),
            serde_json::json!({
                "role": "assistant",
                "content": [{"type": "text", "text": "Part 2"}]
            }),
        ];

        let traj = convert_cline_events(&events, "cline").unwrap();
        let extra = extract_private_metadata(&events, "demo");

        // The environment-details-only user record must neither emit a phantom
        // empty user step nor split the surrounding assistant records.
        let user_steps = traj
            .steps
            .iter()
            .filter(|s| s.source == agentsight_atif::StepSource::User)
            .count();
        let agent_steps = traj
            .steps
            .iter()
            .filter(|s| s.source == agentsight_atif::StepSource::Agent)
            .count();
        assert_eq!(user_steps, 1, "steps: {:?}", traj.steps);
        assert_eq!(agent_steps, 1, "steps: {:?}", traj.steps);
        assert_eq!(extra["user_message_count"], serde_json::json!(1));
        assert_eq!(extra["assistant_message_count"], serde_json::json!(1));
    }

    #[test]
    fn only_named_assistant_models_identify_cline_steps() {
        let events = serde_json::json!([
            {"role":"user","content":"plan","modelInfo":{"modelId":"ignored"}},
            {"role":"assistant","content":"draft","modelInfo":{"modelId":"  "}},
            {"role":"user","content":"revise"},
            {"role":"assistant","content":"retry","modelInfo":{"modelId":42}},
            {"role":"assistant","content":"done","modelInfo":{"modelId":"vendor/model"}},
            {"role":"user","content":"follow up"},
            {"role":"assistant","content":"legacy"}
        ]);
        let trajectory = convert_cline_events(events.as_array().unwrap(), "cline").unwrap();
        assert_eq!(trajectory.agent.model_name.as_deref(), Some("vendor/model"));
        assert_eq!(trajectory.steps.len(), 6);
        for (index, step) in trajectory.steps.iter().enumerate() {
            assert_eq!(
                step.model_name.as_deref(),
                (index == 3).then_some("vendor/model")
            );
        }
    }

    #[test]
    fn test_direct_consecutive_assistant_records_count_as_one_turn() {
        let events = vec![
            serde_json::json!({
                "role": "user",
                "content": [{"type": "text", "text": "Hi"}]
            }),
            serde_json::json!({
                "role": "assistant",
                "content": [{"type": "text", "text": "Interrupted"}]
            }),
            serde_json::json!({
                "role": "assistant",
                "content": [{"type": "text", "text": "Continued"}]
            }),
        ];

        let traj = convert_cline_events(&events, "cline").unwrap();
        let extra = extract_private_metadata(&events, "demo");
        assert_eq!(traj.steps.len(), 2);
        assert_eq!(extra["user_message_count"], serde_json::json!(1));
        assert_eq!(extra["assistant_message_count"], serde_json::json!(1));
    }

    #[test]
    fn test_retried_indexed_requests_accumulate_usage_and_keep_monotonic_timestamps() {
        let base = 1763071200000i64;
        let events = vec![
            serde_json::json!({"role": "user", "content": "fix build"}),
            serde_json::json!({"role": "assistant", "content": "done"}),
            serde_json::json!({
                "type": "say",
                "say": "api_req_started",
                "conversationHistoryIndex": -1,
                "ts": base,
                "text": serde_json::json!({
                    "tokensIn": 100,
                    "tokensOut": 10,
                    "cacheReads": 20,
                    "cacheWrites": 5,
                    "cost": 0.01
                }).to_string()
            }),
            serde_json::json!({
                "type": "say",
                "say": "api_req_started",
                "conversationHistoryIndex": -1,
                "ts": base + 5_000,
                "text": serde_json::json!({
                    "tokensIn": 120,
                    "tokensOut": 30,
                    "cacheReads": 40,
                    "cacheWrites": 0,
                    "cost": 0.02
                }).to_string()
            }),
        ];

        let traj = convert_cline_events(&events, "cline").unwrap();
        assert_eq!(traj.steps.len(), 2);
        // Fallback timestamps preserve earliest attempt on user and latest on assistant.
        assert_eq!(
            traj.steps[0].timestamp.as_deref(),
            Some("2025-11-13T22:00:00.000Z")
        );
        assert_eq!(
            traj.steps[1].timestamp.as_deref(),
            Some("2025-11-13T22:00:05.000Z")
        );
        let step_metrics = traj.steps[1].metrics.as_ref().expect("merged step metrics");
        // prompt_tokens = (100+120) + (20+40) + (5+0) = 285
        assert_eq!(step_metrics.prompt_tokens, Some(285));
        assert_eq!(step_metrics.completion_tokens, Some(40));
        assert_eq!(step_metrics.cached_tokens, Some(60));
        let final_metrics = traj.final_metrics.as_ref().expect("final metrics");
        assert_eq!(final_metrics.total_prompt_tokens, Some(285));
        assert_eq!(final_metrics.total_completion_tokens, Some(40));
        assert_eq!(final_metrics.total_cached_tokens, Some(60));
        assert_eq!(final_metrics.total_cost_usd, Some(0.03));
    }

    #[test]
    fn test_tokenless_followup_retry_does_not_wipe_prior_step_metrics() {
        let base = 1763071200000i64;
        let events = vec![
            serde_json::json!({"role": "user", "content": "run tests"}),
            serde_json::json!({"role": "assistant", "content": "partial"}),
            serde_json::json!({
                "type": "say",
                "say": "api_req_started",
                "conversationHistoryIndex": -1,
                "ts": base,
                "text": serde_json::json!({"tokensIn": 90, "tokensOut": 15}).to_string()
            }),
            serde_json::json!({
                "type": "say",
                "say": "api_req_started",
                "conversationHistoryIndex": -1,
                "ts": base + 3_000,
                "text": serde_json::json!({"cancelReason": "streaming_failed"}).to_string()
            }),
        ];

        let traj = convert_cline_events(&events, "cline").unwrap();
        let step_metrics = traj.steps[1]
            .metrics
            .as_ref()
            .expect("tokenless follow-up must not erase prior usage");
        assert_eq!(step_metrics.prompt_tokens, Some(90));
        assert_eq!(step_metrics.completion_tokens, Some(15));
        assert_eq!(
            traj.final_metrics.as_ref().unwrap().total_prompt_tokens,
            Some(90)
        );
    }

    #[test]
    fn test_failed_attempt_before_successful_retry_and_mixed_anchor_styles_merge() {
        let base = 1763071200000i64;
        let events = vec![
            serde_json::json!({"role": "user", "content": "inspect"}),
            serde_json::json!({"role": "assistant", "content": "ok"}),
            // Pre-user anchor (-1 -> response 1), tokenless failed attempt.
            serde_json::json!({
                "type": "say",
                "say": "api_req_started",
                "conversationHistoryIndex": -1,
                "ts": base,
                "text": serde_json::json!({"cancelReason": "rate_limited"}).to_string()
            }),
            // Legacy user-anchored retry (0 -> response 1), succeeded with usage.
            serde_json::json!({
                "type": "say",
                "say": "api_req_started",
                "conversationHistoryIndex": 0,
                "ts": base + 8_000,
                "text": serde_json::json!({"tokensIn": 60, "tokensOut": 12, "cacheReads": 10}).to_string()
            }),
        ];

        let traj = convert_cline_events(&events, "cline").unwrap();
        assert_eq!(
            traj.steps[0].timestamp.as_deref(),
            Some("2025-11-13T22:00:00.000Z")
        );
        assert_eq!(
            traj.steps[1].timestamp.as_deref(),
            Some("2025-11-13T22:00:08.000Z")
        );
        let step_metrics = traj.steps[1]
            .metrics
            .as_ref()
            .expect("merged retry metrics");
        assert_eq!(step_metrics.prompt_tokens, Some(70));
        assert_eq!(step_metrics.completion_tokens, Some(12));
        assert_eq!(step_metrics.cached_tokens, Some(10));
    }

    #[test]
    fn test_scan_fingerprint_invalidates_pre_model_caches() {
        let dir =
            std::env::temp_dir().join(format!("agentsight_cline_fp_v4_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let api_path = dir.join(API_HISTORY_FILENAME);
        std::fs::write(&api_path, "[]").unwrap();

        let fp = scan_fingerprint(&api_path, "demo", 2, 12345).unwrap();
        assert!(fp < 0);

        let compute_expected = |tag: &[u8]| -> i64 {
            let mut digest = Sha256::new();
            digest.update(tag);
            digest.update(2_i64.to_le_bytes());
            digest.update(12345_i64.to_le_bytes());
            digest.update(4_u64.to_le_bytes());
            digest.update(b"demo");
            digest.update([0]);
            let hash = digest.finalize();
            let mut bytes = [0; 8];
            bytes.copy_from_slice(&hash[..8]);
            i64::from_le_bytes(bytes) | i64::MIN
        };
        let v2_fp = compute_expected(b"agentsight-cline-files-v2\0");
        let v3_fp = compute_expected(b"agentsight-cline-files-v3\0");
        let v4_fp = compute_expected(b"agentsight-cline-files-v4-model\0");
        assert_eq!(fp, v4_fp, "fingerprint must match v4 production formula");
        assert_ne!(fp, v3_fp, "recollect rows without model IDs");
        assert_ne!(fp, v2_fp, "fingerprint must invalidate cached v2 rows");

        let _ = std::fs::remove_dir_all(&dir);
    }
}
