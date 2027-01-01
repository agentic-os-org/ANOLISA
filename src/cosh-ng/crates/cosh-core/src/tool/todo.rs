use std::sync::Mutex;

use async_trait::async_trait;
use serde_json::Value;

use super::{Tool, ToolContext, ToolKind, ToolResult};

pub struct TodoTool {
    state: Mutex<TodoState>,
}

struct TodoState {
    items: Vec<TodoItem>,
    next_id: usize,
}

#[derive(Clone, serde::Serialize)]
struct TodoItem {
    id: usize,
    text: String,
    done: bool,
}

impl TodoTool {
    pub fn new() -> Self {
        Self {
            state: Mutex::new(TodoState {
                items: Vec::new(),
                next_id: 1,
            }),
        }
    }
}

#[async_trait]
impl Tool for TodoTool {
    fn name(&self) -> &str {
        "todo"
    }

    fn description(&self) -> &str {
        "Manage a simple todo list. Actions: add, list, done, remove."
    }

    fn parameters_schema(&self) -> Value {
        serde_json::json!({
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["add", "list", "done", "remove"],
                    "description": "The action to perform"
                },
                "text": {
                    "type": "string",
                    "description": "Text for 'add' action"
                },
                "id": {
                    "type": "integer",
                    "description": "Item ID for 'done' or 'remove' actions"
                }
            },
            "required": ["action"]
        })
    }

    fn kind(&self) -> ToolKind {
        ToolKind::Other
    }

    async fn invoke(&self, params: Value, _ctx: &ToolContext) -> Result<ToolResult, String> {
        let action = params
            .get("action")
            .and_then(|v| v.as_str())
            .ok_or("missing 'action' parameter")?;

        let mut state = self.state.lock().map_err(|e| format!("lock error: {e}"))?;

        match action {
            "add" => {
                let text = params
                    .get("text")
                    .and_then(|v| v.as_str())
                    .ok_or("missing 'text' for add")?;
                let id = state.next_id;
                let Some(next_id) = state.next_id.checked_add(1) else {
                    return Ok(ToolResult::error("Todo item ID counter exhausted"));
                };
                state.next_id = next_id;
                state.items.push(TodoItem {
                    id,
                    text: text.to_string(),
                    done: false,
                });
                Ok(ToolResult::success(format!("Added item #{id}: {text}")))
            }
            "list" => {
                if state.items.is_empty() {
                    return Ok(ToolResult::success("No items."));
                }
                let text = state
                    .items
                    .iter()
                    .map(|item| {
                        let status = if item.done { "x" } else { " " };
                        format!("[{status}] #{}: {}", item.id, item.text)
                    })
                    .collect::<Vec<_>>()
                    .join("\n");
                Ok(ToolResult::success(text))
            }
            "done" => {
                let id = params
                    .get("id")
                    .and_then(|v| v.as_u64())
                    .ok_or("missing 'id' for done")? as usize;
                if let Some(item) = state.items.iter_mut().find(|i| i.id == id) {
                    item.done = true;
                    Ok(ToolResult::success(format!("Marked #{id} as done")))
                } else {
                    Ok(ToolResult::error(format!("Item #{id} not found")))
                }
            }
            "remove" => {
                let id = params
                    .get("id")
                    .and_then(|v| v.as_u64())
                    .ok_or("missing 'id' for remove")? as usize;
                let before = state.items.len();
                state.items.retain(|i| i.id != id);
                if state.items.len() < before {
                    Ok(ToolResult::success(format!("Removed #{id}")))
                } else {
                    Ok(ToolResult::error(format!("Item #{id} not found")))
                }
            }
            other => Ok(ToolResult::error(format!("Unknown action: {other}"))),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn test_ctx() -> ToolContext {
        ToolContext::new(
            PathBuf::from("/tmp"),
            "test".to_string(),
            PathBuf::from("/tmp"),
        )
    }

    async fn invoke(tool: &TodoTool, params: Value) -> ToolResult {
        tool.invoke(params, &test_ctx()).await.unwrap()
    }

    #[tokio::test]
    async fn todo_add_and_list() {
        let tool = TodoTool::new();
        let ctx = test_ctx();

        let r = tool
            .invoke(
                serde_json::json!({"action": "add", "text": "buy milk"}),
                &ctx,
            )
            .await
            .unwrap();
        assert!(!r.is_error);
        assert!(r.output.contains("buy milk"));

        let r = tool
            .invoke(serde_json::json!({"action": "list"}), &ctx)
            .await
            .unwrap();
        assert!(r.output.contains("buy milk"));
        assert!(r.output.contains("[ ]"));
    }

    #[tokio::test]
    async fn todo_done_and_remove() {
        let tool = TodoTool::new();
        let ctx = test_ctx();

        tool.invoke(serde_json::json!({"action": "add", "text": "task1"}), &ctx)
            .await
            .unwrap();

        let r = tool
            .invoke(serde_json::json!({"action": "done", "id": 1}), &ctx)
            .await
            .unwrap();
        assert!(!r.is_error);

        let r = tool
            .invoke(serde_json::json!({"action": "list"}), &ctx)
            .await
            .unwrap();
        assert!(r.output.contains("[x]"));

        let r = tool
            .invoke(serde_json::json!({"action": "remove", "id": 1}), &ctx)
            .await
            .unwrap();
        assert!(!r.is_error);

        let r = tool
            .invoke(serde_json::json!({"action": "list"}), &ctx)
            .await
            .unwrap();
        assert!(r.output.contains("No items"));
    }

    #[tokio::test]
    async fn todo_ids_stay_unique_and_targeted_after_earlier_removal() {
        let tool = TodoTool::new();

        let r = invoke(&tool, serde_json::json!({"action": "add", "text": "first"})).await;
        assert_eq!(r.output, "Added item #1: first");
        let r = invoke(
            &tool,
            serde_json::json!({"action": "add", "text": "second"}),
        )
        .await;
        assert_eq!(r.output, "Added item #2: second");

        let r = invoke(&tool, serde_json::json!({"action": "remove", "id": 1})).await;
        assert!(!r.is_error);
        let r = invoke(&tool, serde_json::json!({"action": "add", "text": "third"})).await;
        assert_eq!(r.output, "Added item #3: third");

        let r = invoke(&tool, serde_json::json!({"action": "done", "id": 2})).await;
        assert!(!r.is_error);
        let r = invoke(&tool, serde_json::json!({"action": "list"})).await;
        assert_eq!(r.output, "[x] #2: second\n[ ] #3: third");

        let r = invoke(&tool, serde_json::json!({"action": "remove", "id": 2})).await;
        assert!(!r.is_error);
        let r = invoke(&tool, serde_json::json!({"action": "list"})).await;
        assert_eq!(r.output, "[ ] #3: third");
        let r = invoke(&tool, serde_json::json!({"action": "done", "id": 2})).await;
        assert!(r.is_error);
        assert_eq!(r.output, "Item #2 not found");
    }

    #[tokio::test]
    async fn todo_ids_are_not_reused_after_highest_removal_or_clearing() {
        let tool = TodoTool::new();

        invoke(&tool, serde_json::json!({"action": "add", "text": "first"})).await;
        invoke(
            &tool,
            serde_json::json!({"action": "add", "text": "second"}),
        )
        .await;
        invoke(&tool, serde_json::json!({"action": "remove", "id": 2})).await;
        let r = invoke(&tool, serde_json::json!({"action": "add", "text": "third"})).await;
        assert_eq!(r.output, "Added item #3: third");

        invoke(&tool, serde_json::json!({"action": "remove", "id": 1})).await;
        invoke(&tool, serde_json::json!({"action": "remove", "id": 3})).await;
        let r = invoke(
            &tool,
            serde_json::json!({"action": "add", "text": "fourth"}),
        )
        .await;
        assert_eq!(r.output, "Added item #4: fourth");

        let r = invoke(&tool, serde_json::json!({"action": "remove", "id": 1})).await;
        assert!(r.is_error);
        assert_eq!(r.output, "Item #1 not found");
        let r = invoke(&tool, serde_json::json!({"action": "done", "id": 999})).await;
        assert!(r.is_error);
        assert_eq!(r.output, "Item #999 not found");
        let r = invoke(&tool, serde_json::json!({"action": "list"})).await;
        assert_eq!(r.output, "[ ] #4: fourth");
    }

    #[tokio::test]
    async fn todo_id_exhaustion_preserves_existing_items() {
        let tool = TodoTool::new();
        invoke(&tool, serde_json::json!({"action": "add", "text": "first"})).await;
        tool.state.lock().unwrap().next_id = usize::MAX;

        let before = invoke(&tool, serde_json::json!({"action": "list"})).await;
        let r = invoke(
            &tool,
            serde_json::json!({"action": "add", "text": "overflow"}),
        )
        .await;
        assert!(r.is_error);
        assert_eq!(r.output, "Todo item ID counter exhausted");
        let after = invoke(&tool, serde_json::json!({"action": "list"})).await;
        assert_eq!(after.output, before.output);
        assert_eq!(tool.state.lock().unwrap().next_id, usize::MAX);
    }
}
