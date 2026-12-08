//! Incremental Anthropic Messages decoding for a single Judge response.

use std::io::{BufRead, Read};

use serde_json::{Value, json};

use super::read_failure;

const LIMIT: usize = 4 * 1024 * 1024;

/// Bound each event and retained answer. Long streams may carry many small thinking deltas.
pub(super) fn read(mut input: impl BufRead, received: &mut usize) -> Result<Value, &'static str> {
    let mut line = Vec::new();
    let mut data = Vec::new();
    let mut text = String::new();
    let mut block = None;
    let mut started = false;
    let mut usage = Value::Null;
    let mut stop = Value::Null;
    loop {
        let event = read_event(&mut input, received, &mut line, &mut data)?;
        match event["type"].as_str() {
            kind if kind == Some("error") || (kind.is_none() && event.get("error").is_some()) => {
                return Err(match event["error"]["type"].as_str() {
                    Some("overloaded_error" | "rate_limit_error" | "api_error") => {
                        "stream_overloaded"
                    }
                    _ => "stream_error",
                });
            }
            Some("message_start") if !started => {
                started = true;
                usage = event["message"]["usage"].clone();
                if !usage.is_null() && !usage.is_object() {
                    return Err("invalid_usage");
                }
                // Initial output usage is provisional. Only the final counter is authoritative.
                if let Some(initial) = usage.as_object_mut() {
                    initial.remove("output_tokens");
                }
            }
            Some("content_block_start") if started && block.is_none() => {
                let index = event["index"].as_u64().ok_or("invalid_content")?;
                let content = &event["content_block"];
                let is_text = content["type"] == "text";
                block = Some((index, is_text));
                if is_text {
                    if !text.is_empty() {
                        text.push('\n');
                    }
                    append(&mut text, &content["text"])?;
                }
            }
            Some("content_block_delta") if block.is_some() => {
                let (index, is_text) = block.ok_or("invalid_content")?;
                if event["index"].as_u64() != Some(index) {
                    return Err("invalid_content");
                }
                if is_text && event["delta"]["type"] == "text_delta" {
                    append(&mut text, &event["delta"]["text"])?;
                }
            }
            Some("content_block_stop") if block.is_some() => {
                if event["index"].as_u64() != block.take().map(|(index, _)| index) {
                    return Err("invalid_content");
                }
            }
            Some("message_delta") if started && block.is_none() => {
                if !event["delta"]["stop_reason"].is_null() {
                    stop = event["delta"]["stop_reason"].clone();
                }
                if !event["usage"].is_null() && !event["usage"].is_object() {
                    return Err("invalid_usage");
                }
                if let Some(counters) = event["usage"].as_object() {
                    for key in [
                        "input_tokens",
                        "output_tokens",
                        "cache_read_input_tokens",
                        "cache_creation_input_tokens",
                    ] {
                        if let Some(count) = counters.get(key) {
                            usage[key] = count.clone();
                        }
                    }
                }
            }
            Some("message_stop") if started && block.is_none() && stop.is_string() => {
                if usage.get("output_tokens").is_none() || usage.get("input_tokens").is_none() {
                    usage = Value::Null;
                }
                return Ok(
                    json!({"content":[{"type":"text","text":text}], "usage":usage, "stop_reason":stop}),
                );
            }
            Some(
                "message_start"
                | "content_block_start"
                | "content_block_delta"
                | "content_block_stop"
                | "message_delta"
                | "message_stop",
            )
            | None => return Err("invalid_content"),
            _ => {} // Heartbeats and future event types do not contribute to the answer.
        }
    }
}

fn read_event(
    input: &mut impl BufRead,
    received: &mut usize,
    line: &mut Vec<u8>,
    data: &mut Vec<u8>,
) -> Result<Value, &'static str> {
    data.clear();
    loop {
        line.clear();
        let n = input
            .by_ref()
            .take((LIMIT - data.len() + 1) as u64)
            .read_until(b'\n', line)
            .map_err(|e| read_failure(&e))?;
        *received = received.saturating_add(n);
        if n == 0 {
            return Err("body_truncated");
        }
        if n + data.len() > LIMIT {
            return Err("body_too_large");
        }
        let field = line.strip_suffix(b"\n").unwrap_or(line);
        let field = field.strip_suffix(b"\r").unwrap_or(field);
        if let Some(value) = field.strip_prefix(b"data:") {
            data.extend_from_slice(value.strip_prefix(b" ").unwrap_or(value));
            data.push(b'\n');
        }
        if field.is_empty() && !data.is_empty() {
            return serde_json::from_slice(data).map_err(|_| "invalid_json");
        }
    }
}

fn append(text: &mut String, value: &Value) -> Result<(), &'static str> {
    let part = value.as_str().ok_or("invalid_text")?;
    if text.len() + part.len() > LIMIT {
        return Err("body_too_large");
    }
    text.push_str(part);
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::fmt::Write as _;

    use super::*;

    fn decode(events: &[Value]) -> Result<Value, &'static str> {
        let mut wire = String::from(": keepalive\r\n\r\n");
        for event in events {
            write!(wire, "event: {}\r\ndata: {event}\r\n\r\n", event["type"]).unwrap();
        }
        read(
            std::io::BufReader::with_capacity(3, wire.as_bytes()),
            &mut 0,
        )
    }

    #[test]
    fn reads_only_answer_text_and_merges_cumulative_counters() {
        let events = [
            json!({"type":"message_start","message":{"usage":{"input_tokens":5,"output_tokens":1}}}),
            json!({"type":"ping"}),
            json!({"type":"content_block_start","index":0,"content_block":{"type":"thinking"}}),
            json!({"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"private"}}),
            json!({"type":"content_block_stop","index":0}),
            json!({"type":"content_block_start","index":1,"content_block":{"type":"text","text":"发"}}),
            json!({"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"票"}}),
            json!({"type":"content_block_stop","index":1}),
            json!({"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":8}}),
            json!({"type":"message_stop"}),
        ];
        let reply = decode(&events).unwrap();
        assert_eq!(
            reply,
            json!({"content":[{"type":"text","text":"发票"}],"usage":{"input_tokens":5,"output_tokens":8},"stop_reason":"end_turn"})
        );
    }

    #[test]
    fn errors_in_200_streams_are_not_answers() {
        assert_eq!(
            decode(&[json!({"type":"error","error":{"type":"overloaded_error"}})]),
            Err("stream_overloaded")
        );
        assert_eq!(
            decode(&[json!({"error":{"message":"opaque provider details"}})]),
            Err("stream_error")
        );
        assert_eq!(
            decode(&[json!({"type":"message_start","message":{"usage":"invalid"}})]),
            Err("invalid_usage")
        );
    }
}
