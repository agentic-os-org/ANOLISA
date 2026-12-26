//! Usage reported by a streamed Chat Completions response.

use super::OpenAIParser;
use serde_json::{Value, json};

fn chunk(choices: Value, usage: Option<Value>) -> Value {
    let mut chunk = json!({
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "test-model",
        "choices": choices,
    });
    if let Some(usage) = usage {
        chunk["usage"] = usage;
    }
    chunk
}

fn text(content: &str) -> Value {
    chunk(
        json!([{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": null}]),
        Some(Value::Null),
    )
}

fn stop() -> Value {
    chunk(
        json!([{"index": 0, "delta": {}, "finish_reason": "stop"}]),
        Some(Value::Null),
    )
}

fn usage(prompt: u64, completion: u64, total: u64) -> Value {
    json!({"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total})
}

fn usage_only(usage: Value) -> Value {
    chunk(json!([]), Some(usage))
}

fn counters(chunks: Vec<Value>) -> (String, Option<String>, Option<(u64, u64, u64)>) {
    let response = OpenAIParser::parse_response(&Value::Array(chunks))
        .expect("a chat completion stream aggregates");
    let choice = &response.choices[0];
    (
        json!(choice.message.content)
            .as_str()
            .unwrap_or_default()
            .to_string(),
        choice.finish_reason.clone(),
        response
            .usage
            .map(|u| (u.prompt_tokens, u.completion_tokens, u.total_tokens)),
    )
}

#[test]
fn final_usage_chunk_is_kept_with_text_and_finish_reason() {
    let reported = counters(vec![
        text("o"),
        text("k"),
        stop(),
        usage_only(usage(7, 3, 10)),
    ]);
    assert_eq!(
        reported,
        ("ok".to_string(), Some("stop".to_string()), Some((7, 3, 10)))
    );
}

#[test]
fn stream_without_usage_reports_none() {
    let absent = counters(vec![chunk(
        json!([{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]),
        None,
    )]);
    assert_eq!(absent, ("ok".to_string(), Some("stop".to_string()), None));
    let null = counters(vec![text("ok"), stop(), usage_only(Value::Null)]);
    assert_eq!(null, ("ok".to_string(), Some("stop".to_string()), None));
}

#[test]
fn malformed_usage_neither_drops_text_nor_replaces_a_valid_report() {
    for bad in [
        json!("10"),
        json!(10),
        json!([]),
        json!({"prompt_tokens": 7, "completion_tokens": 3}),
        json!({"prompt_tokens": -1, "completion_tokens": 3, "total_tokens": 2}),
        json!({"prompt_tokens": "7", "completion_tokens": 3, "total_tokens": 10}),
    ] {
        // The malformed value rides a chunk that also carries text: the text
        // must survive, and the report alone is ignored.
        let alone = counters(vec![chunk(
            json!([{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]),
            Some(bad.clone()),
        )]);
        assert_eq!(
            alone,
            ("ok".to_string(), Some("stop".to_string()), None),
            "{bad}"
        );
        let after_valid = counters(vec![
            text("ok"),
            stop(),
            usage_only(usage(7, 3, 10)),
            usage_only(bad.clone()),
        ]);
        assert_eq!(after_valid.2, Some((7, 3, 10)), "{bad}");
    }
}

#[test]
fn repeated_cumulative_reports_keep_the_last_one_without_summing() {
    let reported = counters(vec![
        chunk(
            json!([{"index": 0, "delta": {"content": "o"}, "finish_reason": null}]),
            Some(usage(7, 1, 8)),
        ),
        chunk(
            json!([{"index": 0, "delta": {"content": "k"}, "finish_reason": "stop"}]),
            Some(usage(7, 3, 10)),
        ),
        usage_only(usage(7, 3, 10)),
    ]);
    assert_eq!(
        reported,
        ("ok".to_string(), Some("stop".to_string()), Some((7, 3, 10)))
    );
}

#[test]
fn usage_on_the_finish_chunk_keeps_tool_calls_and_details() {
    let chunks = json!([
        {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "test-model",
         "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1",
            "type": "function", "function": {"name": "lookup", "arguments": "{\"q\":"}}]},
            "finish_reason": null}]},
        {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "test-model",
         "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0,
            "function": {"arguments": "1}"}}]}, "finish_reason": "tool_calls"}],
         "usage": {"prompt_tokens": 20, "completion_tokens": 6, "total_tokens": 26,
            "prompt_tokens_details": {"cached_tokens": 12},
            "completion_tokens_details": {"reasoning_tokens": 4}}}
    ]);
    let response = OpenAIParser::parse_response(&chunks).expect("stream aggregates");
    let choice = &response.choices[0];
    assert_eq!(choice.finish_reason.as_deref(), Some("tool_calls"));
    let calls = choice.message.tool_calls.as_ref().expect("tool call kept");
    assert_eq!(calls[0]["id"], "call_1");
    assert_eq!(calls[0]["function"]["name"], "lookup");
    assert_eq!(calls[0]["function"]["arguments"], "{\"q\":1}");
    let usage = response.usage.expect("usage kept");
    assert_eq!(
        (
            usage.prompt_tokens,
            usage.completion_tokens,
            usage.total_tokens
        ),
        (20, 6, 26)
    );
    assert_eq!(
        usage.prompt_tokens_details,
        Some(json!({"cached_tokens": 12}))
    );
    assert_eq!(
        usage.completion_tokens_details,
        Some(json!({"reasoning_tokens": 4}))
    );
}

#[test]
fn stream_reports_the_same_counters_as_the_whole_response() {
    let whole = json!({
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "test-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": usage(7, 3, 10),
    });
    let whole = OpenAIParser::parse_response(&whole)
        .and_then(|r| r.usage)
        .map(|u| (u.prompt_tokens, u.completion_tokens, u.total_tokens));
    let streamed = counters(vec![text("ok"), stop(), usage_only(usage(7, 3, 10))]).2;
    assert_eq!(whole, Some((7, 3, 10)));
    assert_eq!(streamed, whole);
}
