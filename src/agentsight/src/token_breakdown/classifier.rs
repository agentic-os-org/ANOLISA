//! Classifier for conversation messages
//!
//! Conversation messages are classified by role and content markers into 4 types:
//! - UserMessage, AssistantText, ToolCall, ToolResponse
//!
//! System prompt is treated as a whole (no sub-segmentation in current phase).

use super::types::{
    ChatMLBlock, ClassifiedDocument, ConversationTurn, ConversationTurnType, ResponseData,
};

/// Classify conversation blocks into typed messages.
///
/// - Skips system blocks
/// - explicit tool, function or observation role -> ToolResponse
/// - assistant with `<tool_call>` -> ToolCall
/// - assistant without `<tool_call>` -> AssistantText
/// - user with `<tool_response>` -> ToolResponse
/// - user without `<tool_response>` -> UserMessage
/// - The last UserMessage gets `is_history: false`, all others `is_history: true`
pub fn classify_conversation(blocks: &[ChatMLBlock]) -> Vec<ConversationTurn> {
    let mut turns: Vec<ConversationTurn> = Vec::new();

    for block in blocks {
        if is_instruction_role(&block.role) {
            continue;
        }

        let turn_type = if matches!(block.role.as_str(), "tool" | "function" | "observation") {
            ConversationTurnType::ToolResponse
        } else if block.role == "assistant" {
            if block.raw_content.contains("<tool_call>") {
                ConversationTurnType::ToolCall
            } else {
                ConversationTurnType::AssistantText
            }
        } else if block.raw_content.contains("<tool_response>") {
            ConversationTurnType::ToolResponse
        } else {
            ConversationTurnType::UserMessage
        };

        turns.push(ConversationTurn {
            turn_type,
            content: block.raw_content.clone(),
            is_history: true,
        });
    }

    // Find the last UserMessage and mark it as current (is_history = false)
    if let Some(last_user_idx) = turns
        .iter()
        .rposition(|t| t.turn_type == ConversationTurnType::UserMessage)
    {
        turns[last_user_idx].is_history = false;
    }

    turns
}

/// Classify a complete ChatML document into system content and messages.
///
/// System prompt content is kept as-is (no sub-segmentation); every system
/// block is concatenated in order, because a template can render more than one
/// (the Qwen template emits each system message as its own block).
/// Response data is passed through if provided.
pub fn classify_document(
    blocks: &[ChatMLBlock],
    response: Option<ResponseData>,
) -> ClassifiedDocument {
    // Concatenate in order. A rendered block does not necessarily end its
    // content with a newline (the Qwen template does not add one), so insert a
    // single boundary unless one side already provides it: gluing two messages
    // into one word also changes the token count.
    let system_content = blocks
        .iter()
        .filter(|b| is_instruction_role(&b.role))
        .map(|b| b.raw_content.as_str())
        .fold(String::new(), |mut content, block| {
            if !content.is_empty() && !content.ends_with('\n') && !block.starts_with('\n') {
                content.push('\n');
            }
            content.push_str(block);
            content
        });

    let messages = classify_conversation(blocks);

    ClassifiedDocument {
        system_content,
        messages,
        response,
    }
}

/// System and developer messages both supply instructions to the model.
/// Keep them in the prompt total instead of misreporting a developer message
/// as user input.
fn is_instruction_role(role: &str) -> bool {
    matches!(role, "system" | "developer")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_block(role: &str, content: &str) -> ChatMLBlock {
        ChatMLBlock {
            role: role.to_string(),
            raw_content: content.to_string(),
        }
    }

    // === Conversation classification tests ===

    #[test]
    fn test_user_message_classification() {
        let blocks = vec![
            make_block("system", "system prompt"),
            make_block("user", "Hello"),
            make_block("assistant", "Hi there"),
        ];
        let turns = classify_conversation(&blocks);
        assert_eq!(turns.len(), 2);
        assert_eq!(turns[0].turn_type, ConversationTurnType::UserMessage);
        assert_eq!(turns[1].turn_type, ConversationTurnType::AssistantText);
    }

    #[test]
    fn test_tool_call_classification() {
        let blocks = vec![
            make_block("system", "sys"),
            make_block("user", "query"),
            make_block(
                "assistant",
                "<tool_call>\n<function=read>\n</function>\n</tool_call>",
            ),
        ];
        let turns = classify_conversation(&blocks);
        assert_eq!(turns[1].turn_type, ConversationTurnType::ToolCall);
    }

    #[test]
    fn test_tool_response_classification() {
        let blocks = vec![
            make_block("system", "sys"),
            make_block("user", "<tool_response>\nfile contents\n</tool_response>"),
        ];
        let turns = classify_conversation(&blocks);
        assert_eq!(turns[0].turn_type, ConversationTurnType::ToolResponse);
    }

    #[test]
    fn explicit_tool_role_keeps_the_real_user_query_current() {
        let document = crate::token_breakdown::parse_chatml(concat!(
            "<|im_start|>user\nfirst question<|im_end|>\n",
            "<|im_start|>assistant\nfirst answer<|im_end|>\n",
            "<|im_start|>user\ncurrent question<|im_end|>\n",
            "<|im_start|>user\n<tool_response>legacy data</tool_response><|im_end|>\n",
            "<|im_start|>tool\nexplicit data<|im_end|>\n",
            "<|im_start|>function\nfunction data<|im_end|>\n",
            "<|im_start|>observation\nobservation data<|im_end|>",
        ))
        .unwrap();
        let turns = classify_conversation(&document.blocks);
        let kinds: Vec<_> = turns
            .iter()
            .map(|turn| (&turn.turn_type, turn.is_history))
            .collect();
        use ConversationTurnType::{AssistantText, ToolResponse, UserMessage};
        assert_eq!(
            kinds,
            [
                (&UserMessage, true),
                (&AssistantText, true),
                (&UserMessage, false),
                (&ToolResponse, true),
                (&ToolResponse, true),
                (&ToolResponse, true),
                (&ToolResponse, true),
            ]
        );
    }

    #[test]
    fn test_is_history_marking() {
        let blocks = vec![
            make_block("system", "sys"),
            make_block("user", "first question"),
            make_block("assistant", "first answer"),
            make_block("user", "<tool_response>\ndata\n</tool_response>"),
            make_block("user", "second question"),
        ];
        let turns = classify_conversation(&blocks);
        assert_eq!(turns.len(), 4);

        assert!(turns[0].is_history);
        assert!(turns[1].is_history);
        assert!(turns[2].is_history);
        assert!(!turns[3].is_history);
    }

    #[test]
    fn test_system_blocks_skipped() {
        let blocks = vec![make_block("system", "sys prompt")];
        let turns = classify_conversation(&blocks);
        assert!(turns.is_empty());
    }

    #[test]
    fn developer_blocks_are_prompt_content_not_user_turns() {
        let blocks = vec![
            make_block("system", "system instruction"),
            make_block("developer", "developer instruction"),
            make_block("user", "actual request"),
        ];

        let doc = classify_document(&blocks, None);

        assert_eq!(
            doc.system_content,
            "system instruction\ndeveloper instruction"
        );
        assert_eq!(doc.messages.len(), 1);
        assert_eq!(doc.messages[0].content, "actual request");
        assert_eq!(doc.messages[0].turn_type, ConversationTurnType::UserMessage);
        assert!(!doc.messages[0].is_history);
    }

    #[test]
    fn developer_only_instruction_is_not_marked_as_current_user_input() {
        let blocks = vec![make_block("developer", "follow this policy")];

        let doc = classify_document(&blocks, None);

        assert_eq!(doc.system_content, "follow this policy");
        assert!(doc.messages.is_empty());
    }

    // === Full document classification ===

    #[test]
    fn test_classify_document() {
        let blocks = vec![
            make_block("system", "You are a helpful assistant."),
            make_block("user", "Hello"),
            make_block("assistant", "Hi"),
        ];
        let doc = classify_document(&blocks, None);
        assert_eq!(doc.system_content, "You are a helpful assistant.");
        assert_eq!(doc.messages.len(), 2);
        assert!(doc.response.is_none());
    }

    #[test]
    fn test_classify_document_with_response() {
        let blocks = vec![make_block("system", "sys"), make_block("user", "Hello")];
        let response = ResponseData {
            content: vec!["Hello!".to_string()],
            reasoning_content: Some("thinking...".to_string()),
            tool_calls: vec![],
        };
        let doc = classify_document(&blocks, Some(response));
        assert!(doc.response.is_some());
        let resp = doc.response.unwrap();
        assert_eq!(resp.content.len(), 1);
        assert!(resp.reasoning_content.is_some());
    }

    #[test]
    fn test_classify_document_no_system() {
        let blocks = vec![make_block("user", "Hello")];
        let doc = classify_document(&blocks, None);
        assert_eq!(doc.system_content, "");
        assert_eq!(doc.messages.len(), 1);
    }

    /// A request can carry more than one system message: the Qwen chat template
    /// renders every system message as its own `<|im_start|>system` block (only
    /// `loop.first` is special-cased). All of them are prompt content, so
    /// keeping only the first drops tokens from the breakdown.
    #[test]
    fn test_classify_document_keeps_every_system_block() {
        let blocks = vec![
            make_block("system", "First prompt.\n"),
            make_block("system", "Second prompt.\n"),
            make_block("user", "hello"),
        ];
        let doc = classify_document(&blocks, None);
        assert_eq!(doc.messages.len(), 1);
        assert!(
            doc.system_content.contains("Second prompt."),
            "second system block vanished from the system prompt: {:?}",
            doc.system_content
        );
        assert!(
            doc.system_content.contains("First prompt."),
            "first system block vanished from the system prompt: {:?}",
            doc.system_content
        );
    }
    #[test]
    fn system_blocks_keep_a_boundary_without_a_trailing_newline() {
        // The Qwen template renders `<|im_start|>system\n` + content +
        // `<|im_end|>` with no newline appended to content. Concatenating the
        // raw contents therefore glued two messages into "FirstSecond", which
        // is both unreadable and a different tokenization from the boundary
        // the markers put between them.
        let blocks = vec![
            make_block("system", "First prompt."),
            make_block("system", "Second prompt."),
            make_block("user", "hello"),
        ];
        let doc = classify_document(&blocks, None);
        assert_eq!(doc.system_content, "First prompt.\nSecond prompt.");
    }

    #[test]
    fn system_blocks_do_not_gain_a_blank_line() {
        // A block that already ends its content with a newline keeps the
        // single boundary it had; the separator must not become a blank line.
        let blocks = vec![
            make_block("system", "First prompt.\n"),
            make_block("system", "Second prompt.\n"),
        ];
        let doc = classify_document(&blocks, None);
        assert_eq!(doc.system_content, "First prompt.\nSecond prompt.\n");
    }
    #[test]
    fn system_blocks_keep_one_boundary_when_the_next_starts_with_a_newline() {
        // The next block may already begin with the boundary (a template that
        // keeps it in the content); the separator must not add a blank line.
        let blocks = vec![
            make_block("system", "First prompt."),
            make_block("system", "\nSecond prompt."),
            make_block("user", "hello"),
        ];
        let doc = classify_document(&blocks, None);
        assert_eq!(doc.system_content, "First prompt.\nSecond prompt.");
    }
}
