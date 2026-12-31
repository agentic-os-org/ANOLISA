use std::collections::BTreeMap;
use std::io::Write;
use std::os::unix::fs::FileExt;
use std::sync::Arc;

use serde::Deserialize;

use crate::provider::{Message, MessageContent, ToolDeclaration};
use crate::tool::ToolResult;
use crate::truncator::truncate_to_byte_limit;

use super::boundary::group_agent_runs;
use super::budget::estimate_text_tokens;

pub(crate) const READ_TOOL_RESULT: &str = "read_tool_result";
const PAGE_BYTES: usize = 4096;
const MAX_RETAINED_RESULT_BYTES: usize = 8 * 1024 * 1024;
const MAX_TASK_RETENTION_BYTES: usize = 32 * 1024 * 1024;

struct ResultReference {
    id: String,
    summary: String,
}

#[derive(Default)]
pub(super) struct ToolResultProjection {
    readable: BTreeMap<usize, Option<ReadRequest>>,
    projected: BTreeMap<usize, ResultReference>,
    retained: BTreeMap<String, Arc<RetainedResult>>,
    retained_bytes: usize,
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct ReadRequest {
    result_id: String,
    #[serde(default)]
    offset: usize,
    #[serde(default)]
    tail: bool,
}

struct RetainedResult {
    file: std::fs::File,
    len: usize,
}

impl ToolResultProjection {
    pub(super) async fn retain_filtered(&mut self, text: String) -> Result<String, &'static str> {
        let len = text.len();
        if len > MAX_RETAINED_RESULT_BYTES {
            return Err("result exceeds the 8 MiB retention limit");
        }
        if len > MAX_TASK_RETENTION_BYTES - self.retained_bytes {
            return Err("redacted output exceeds the task retention budget");
        }
        let retained = tokio::task::spawn_blocking(move || {
            let mut file = tempfile::tempfile().map_err(|_| "cannot create result file")?;
            file.write_all(text.as_bytes())
                .map_err(|_| "cannot write result file")?;
            Ok::<_, &'static str>(RetainedResult { file, len })
        })
        .await
        .map_err(|_| "cannot retain tool output")??;
        let id = uuid::Uuid::new_v4().to_string();
        self.retained_bytes += retained.len;
        self.retained.insert(id.clone(), Arc::new(retained));
        Ok(id)
    }

    pub(super) fn record(&mut self, index: usize, tool_name: &str, params: &serde_json::Value) {
        let source = if tool_name == READ_TOOL_RESULT {
            let Ok(request) = ReadRequest::deserialize(params) else {
                return;
            };
            if !self.retained.contains_key(&request.result_id)
                && !self
                    .projected
                    .values()
                    .any(|item| item.id == request.result_id)
            {
                return;
            }
            Some(request)
        } else {
            None
        };
        self.readable.entry(index).or_insert(source);
    }

    pub(super) fn record_retained(&mut self, index: usize, result_id: String) {
        self.readable.insert(
            index,
            Some(ReadRequest {
                result_id,
                offset: 0,
                tail: false,
            }),
        );
    }

    pub(super) fn shrink(
        &mut self,
        messages: &[Message],
        mut tokens: u64,
        target: u64,
        compacted_through: usize,
    ) -> u64 {
        let Ok(runs) = group_agent_runs(messages) else {
            return 0;
        };
        let Some(active) = runs.last() else {
            return 0;
        };
        let Some(latest_batch) = (active.start..active.end).rfind(|&index| {
            messages[index]
                .tool_calls
                .as_ref()
                .is_some_and(|calls| !calls.is_empty())
        }) else {
            return 0;
        };
        let before = tokens;
        let start = active.start.max(compacted_through).min(latest_batch);
        for (&index, source) in self.readable.range(start..latest_batch) {
            if tokens <= target {
                break;
            }
            let message = &messages[index];
            let MessageContent::Text(text) = &message.content else {
                continue;
            };
            if message.role != "tool" || text.len() <= 256 || self.projected.contains_key(&index) {
                continue;
            }
            let (id, offset) = source.as_ref().map_or_else(
                || (uuid::Uuid::new_v4().to_string(), 0),
                |request| (request.result_id.clone(), request.offset),
            );
            let location = if source.as_ref().is_some_and(|request| request.tail) {
                "tail true".to_owned()
            } else {
                format!("offset {offset}")
            };
            let summary = format!("[Earlier tool result. Use {READ_TOOL_RESULT} with result_id {id} and {location} to read it.]");
            let savings = estimate_text_tokens(text).saturating_sub(estimate_text_tokens(&summary));
            if savings > 0 {
                self.projected
                    .insert(index, ResultReference { id, summary });
                tokens = tokens.saturating_sub(savings);
            }
        }
        before - tokens
    }

    pub(super) fn project(&self, index: usize, message: &Message) -> Message {
        if let Some(reference) = self.projected.get(&index) {
            Message {
                content: MessageContent::Text(reference.summary.clone()),
                role: message.role.clone(),
                tool_call_id: message.tool_call_id.clone(),
                name: message.name.clone(),
                reasoning_content: message.reasoning_content.clone(),
                tool_calls: message.tool_calls.clone(),
            }
        } else {
            message.clone()
        }
    }

    pub(super) async fn read(
        &self,
        messages: &[Message],
        params: &serde_json::Value,
    ) -> ToolResult {
        let Ok(request) = ReadRequest::deserialize(params) else {
            return ToolResult::error(
                "a string result_id and optional nonnegative offset are required",
            );
        };
        if request.tail && params.get("offset").is_some() {
            return ToolResult::error("tail and offset cannot be used together");
        }
        if let Some(result) = self.retained.get(&request.result_id) {
            let result = Arc::clone(result);
            return tokio::task::spawn_blocking(move || result.read(&request))
                .await
                .unwrap_or_else(|_| ToolResult::error("cannot read result file"));
        }
        let Some((&index, _)) = self.projected.iter().find(|(index, reference)| {
            reference.id == request.result_id
                && self.readable.get(index).is_some_and(Option::is_none)
        }) else {
            return ToolResult::error("unknown result_id for this task");
        };
        let Some(MessageContent::Text(text)) = messages.get(index).map(|message| &message.content)
        else {
            return ToolResult::error("tool result is unavailable");
        };
        let offset = if request.tail {
            tail_offset(text.as_bytes(), text.len().saturating_sub(PAGE_BYTES))
        } else {
            request.offset
        };
        read_page(text, offset)
    }
}

impl RetainedResult {
    fn read(&self, request: &ReadRequest) -> ToolResult {
        let offset = if request.tail {
            self.len.saturating_sub(PAGE_BYTES)
        } else {
            request.offset
        };
        if offset > self.len {
            return ToolResult::error("offset is outside the result");
        }
        let mut bytes = vec![0; (self.len - offset).min(PAGE_BYTES + 3)];
        if self.file.read_exact_at(&mut bytes, offset as u64).is_err() {
            return ToolResult::error("cannot read result file");
        }
        let start = tail_offset(&bytes, 0);
        if start > 0 && !request.tail {
            return ToolResult::error("offset is not a UTF-8 boundary");
        }
        let bytes = &bytes[start..];
        let text = match std::str::from_utf8(bytes) {
            Ok(text) => text,
            Err(error) if error.error_len().is_none() => {
                std::str::from_utf8(&bytes[..error.valid_up_to()]).unwrap_or_default()
            }
            Err(_) => return ToolResult::error("result file is not UTF-8"),
        };
        let offset = offset + start;
        let page = truncate_to_byte_limit(text, PAGE_BYTES);
        format_page(page, offset, self.len)
    }
}

fn tail_offset(bytes: &[u8], mut offset: usize) -> usize {
    while bytes
        .get(offset)
        .is_some_and(|byte| byte & 0b1100_0000 == 0b1000_0000)
    {
        offset += 1;
    }
    offset
}

pub(super) fn read_page(text: &str, offset: usize) -> ToolResult {
    if !text.is_char_boundary(offset) {
        return ToolResult::error("offset is outside the result or not a UTF-8 boundary");
    }
    let page = truncate_to_byte_limit(&text[offset..], PAGE_BYTES);
    format_page(page, offset, text.len())
}

fn format_page(page: &str, offset: usize, total: usize) -> ToolResult {
    let end = offset + page.len();
    ToolResult::success(format!(
        "{}\n{page}",
        if end < total {
            format!("[Result bytes {offset}-{end}; next_offset: {end}]")
        } else {
            format!("[Result bytes {offset}-{end}; end of result]")
        }
    ))
}

pub(crate) fn read_tool_result_declaration() -> ToolDeclaration {
    ToolDeclaration {
        name: READ_TOOL_RESULT.to_string(),
        description: "Read a bounded page of an earlier tool result using a result_id from this task. Pass next_offset to continue, or tail=true to read from the end.".to_string(),
        parameters: serde_json::json!({
            "type": "object",
            "additionalProperties": false,
            "properties": {
                "result_id": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "tail": {"type": "boolean"}
            },
            "required": ["result_id"]
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::provider::{ToolCallFunction, ToolCallInfo};

    #[tokio::test]
    async fn retained_output_is_bounded_and_task_local() {
        let mut results = ToolResultProjection::default();
        let text = format!("{}\nLAST", "证据".repeat(3000));
        let id = results
            .retain_filtered(text)
            .await
            .expect("retain complete output");
        let params = serde_json::json!({"result_id": id, "tail": true});
        let page = results.read(&[], &params).await;
        assert!(!page.is_error);
        assert!(page.output.ends_with("LAST"));
        assert!(page.output.len() <= PAGE_BYTES + 100);
        assert!(
            ToolResultProjection::default()
                .read(&[], &params)
                .await
                .is_error
        );
    }

    #[tokio::test]
    async fn retained_output_refuses_invalid_read_parameters() {
        let mut results = ToolResultProjection::default();
        let text = "évidence";
        let id = results
            .retain_filtered(text.to_owned())
            .await
            .expect("retain complete output");
        for (params, expected) in [
            (
                serde_json::json!({"result_id": id, "tail": true, "offset": 0}),
                "tail and offset cannot be used together",
            ),
            (
                serde_json::json!({"result_id": id, "offset": text.len() + 1}),
                "offset is outside the result",
            ),
            (
                serde_json::json!({"result_id": id, "offset": 1}),
                "offset is not a UTF-8 boundary",
            ),
        ] {
            let result = results.read(&[], &params).await;
            assert!(result.is_error, "{:?}", result.output);
            assert_eq!(result.output, expected);
        }
        let page = results
            .read(&[], &serde_json::json!({"result_id": id, "offset": 2}))
            .await;
        assert!(!page.is_error);
        assert!(page.output.ends_with("vidence"));
    }

    #[tokio::test]
    async fn retained_output_enforces_result_and_task_byte_limits() {
        let mut results = ToolResultProjection::default();
        assert_eq!(
            results
                .retain_filtered("x".repeat(MAX_RETAINED_RESULT_BYTES + 1))
                .await
                .expect_err("one result cannot exceed its limit"),
            "result exceeds the 8 MiB retention limit"
        );
        let mut ids = Vec::new();
        for _ in 0..MAX_TASK_RETENTION_BYTES / MAX_RETAINED_RESULT_BYTES {
            ids.push(
                results
                    .retain_filtered("x".repeat(MAX_RETAINED_RESULT_BYTES))
                    .await
                    .expect("retain a result at the limit"),
            );
        }
        assert_eq!(
            results
                .retain_filtered("x".to_owned())
                .await
                .expect_err("a full task cannot retain more output"),
            "redacted output exceeds the task retention budget"
        );
        for id in ids {
            assert!(
                !results
                    .read(&[], &serde_json::json!({"result_id": id, "tail": true}))
                    .await
                    .is_error,
                "failed retention must preserve earlier results"
            );
        }
    }

    fn batch(messages: &mut Vec<Message>, id: &str, text: &str) {
        let mut assistant = Message::assistant("");
        assistant.tool_calls = Some(vec![ToolCallInfo {
            id: id.to_owned(),
            call_type: "function".to_owned(),
            function: ToolCallFunction {
                name: "mcp__penglai__get_agent_run".to_owned(),
                arguments: "{}".to_owned(),
            },
        }]);
        messages.push(assistant);
        messages.push(Message::tool_result(id, text, false));
    }

    #[tokio::test]
    async fn reads_old_mcp_result_without_replacing_latest_batch() {
        let mut projection = ToolResultProjection::default();
        let original = "证据".repeat(1800);
        let mut messages = vec![Message::user("diagnose")];
        batch(&mut messages, "old", &original);
        projection.record(2, "mcp__penglai__get_agent_run", &serde_json::json!({}));
        batch(&mut messages, "latest", &original);
        projection.record(4, "mcp__penglai__get_agent_run", &serde_json::json!({}));

        assert!(projection.shrink(&messages, 9000, 5000, 0) > 1000);
        let reference = &projection.projected[&2];
        assert_eq!(
            projection.project(2, &messages[2]).tool_call_id.as_deref(),
            Some("old")
        );
        assert_eq!(
            projection.project(4, &messages[4]).content.as_text(),
            original
        );
        let params = serde_json::json!({"result_id": reference.id});
        let page = projection.read(&messages, &params).await;
        assert!(!page.is_error);
        assert!(page.output.contains("next_offset: 4095"));
        assert!(page.output.contains("证据"));
        assert!(
            ToolResultProjection::default()
                .read(&messages, &params)
                .await
                .is_error
        );
        assert!(
            projection
                .read(
                    &messages,
                    &serde_json::json!({"result_id": reference.id, "offset": 1})
                )
                .await
                .is_error
        );
        assert_eq!(projection.shrink(&messages, 9000, 5000, 0), 0);
    }

    #[test]
    fn incomplete_batch_prevents_replacement() {
        let mut projection = ToolResultProjection::default();
        let mut messages = vec![Message::user("diagnose")];
        batch(&mut messages, "old", &"evidence ".repeat(600));
        projection.record(2, "mcp__penglai__get_agent_run", &serde_json::json!({}));
        batch(&mut messages, "pending", "");
        messages.pop();
        assert_eq!(projection.shrink(&messages, 9000, 500, 0), 0);
    }
}
