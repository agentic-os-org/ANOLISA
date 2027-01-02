//! A streamed Chat Completions exchange keeps the usage the server reported.

use agentsight::analyzer::message::{MessageParser, ParsedApiMessage};
use serde_json::{Value, json};

fn parsed_usage(path: &str, response: &Value) -> Option<(u64, u64, u64)> {
    let request = json!({"model": "test-model", "stream": true,
        "stream_options": {"include_usage": true},
        "messages": [{"role": "user", "content": "hi"}]});
    match MessageParser::new().parse_by_path(path, Some(&request), Some(response)) {
        Some(ParsedApiMessage::OpenAICompletion { response, .. }) => response
            .and_then(|r| r.usage)
            .map(|u| (u.prompt_tokens, u.completion_tokens, u.total_tokens)),
        other => panic!("expected an OpenAI completion, got {other:?}"),
    }
}

fn stream(final_usage: Value) -> Value {
    json!([
        {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "test-model",
         "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": null}],
         "usage": null},
        {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "test-model",
         "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": null},
        {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "test-model",
         "choices": [], "usage": final_usage}
    ])
}

#[test]
fn parsed_chat_stream_carries_the_final_usage_chunk() {
    let reported = json!({"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10});
    for path in ["/v1/chat/completions", "/chat/completions"] {
        assert_eq!(
            parsed_usage(path, &stream(reported.clone())),
            Some((7, 3, 10)),
            "{path}"
        );
        assert_eq!(parsed_usage(path, &stream(Value::Null)), None, "{path}");
    }
}
