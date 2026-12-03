use std::collections::BTreeMap;

use serde::Deserialize;

use crate::provider::{Message, MessageContent, ToolDeclaration};
use crate::tool::ToolResult;
use crate::truncator::truncate_to_byte_limit;

use super::boundary::group_agent_runs;
use super::budget::estimate_text_tokens;

pub(crate) const READ_TOOL_RESULT: &str = "read_tool_result";
const PAGE_BYTES: usize = 4096;

struct ResultReference {
    id: String,
    summary: String,
}

#[derive(Default)]
pub(super) struct ToolResultProjection {
    readable: BTreeMap<usize, Option<ReadRequest>>,
    projected: BTreeMap<usize, ResultReference>,
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct ReadRequest {
    result_id: String,
    #[serde(default)]
    offset: usize,
}

impl ToolResultProjection {
    pub(super) fn record(&mut self, index: usize, tool_name: &str, params: &serde_json::Value) {
        let source = if tool_name == READ_TOOL_RESULT {
            let Ok(request) = ReadRequest::deserialize(params) else {
                return;
            };
            if !self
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
        self.readable.insert(index, source);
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
            let summary = format!("[Earlier tool result. Use {READ_TOOL_RESULT} with result_id {id} and offset {offset} to read it.]");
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
                tool_calls: message.tool_calls.clone(),
            }
        } else {
            message.clone()
        }
    }

    pub(super) fn read(&self, messages: &[Message], params: &serde_json::Value) -> ToolResult {
        let Ok(request) = ReadRequest::deserialize(params) else {
            return ToolResult::error(
                "a string result_id and optional nonnegative offset are required",
            );
        };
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
        read_page(text, request.offset)
    }
}

pub(super) fn read_page(text: &str, offset: usize) -> ToolResult {
    if !text.is_char_boundary(offset) {
        return ToolResult::error("offset is outside the result or not a UTF-8 boundary");
    }
    let page = truncate_to_byte_limit(&text[offset..], PAGE_BYTES);
    let end = offset + page.len();
    ToolResult::success(format!(
        "{}\n{page}",
        if end < text.len() {
            format!("[Result bytes {offset}-{end}; next_offset: {end}]")
        } else {
            format!("[Result bytes {offset}-{end}; end of result]")
        }
    ))
}

pub(crate) fn read_tool_result_declaration() -> ToolDeclaration {
    ToolDeclaration {
        name: READ_TOOL_RESULT.to_string(),
        description: "Read a bounded page of an earlier tool result using a result_id from this task. Pass next_offset to continue.".to_string(),
        parameters: serde_json::json!({
            "type": "object",
            "additionalProperties": false,
            "properties": {
                "result_id": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0}
            },
            "required": ["result_id"]
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::provider::{ToolCallFunction, ToolCallInfo};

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

    #[test]
    fn reads_old_mcp_result_without_replacing_latest_batch() {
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
        let page = projection.read(&messages, &params);
        assert!(!page.is_error);
        assert!(page.output.contains("next_offset: 4095"));
        assert!(page.output.contains("证据"));
        assert!(
            ToolResultProjection::default()
                .read(&messages, &params)
                .is_error
        );
        assert!(
            projection
                .read(
                    &messages,
                    &serde_json::json!({"result_id": reference.id, "offset": 1})
                )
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
