//! Coalesce provider deltas in place while preserving the existing parser shapes.

use crate::parser::sse::ParsedSseEvent;
use crate::parser::sse::parser::SseFrame;
use crate::probes::sslsniff::SslEvent;
use crate::utils::retained::json_bytes;
use serde_json::Value;
use std::collections::HashMap;

#[derive(Debug)]
enum Entry {
    Delta {
        value: Value,
        source: SslEvent,
        event: Option<String>,
    },
    Event(ParsedSseEvent),
}

#[derive(Debug, Hash, PartialEq, Eq)]
enum DeltaKey {
    Chat(u64),
    Native,
    Anthropic(u64, &'static str),
    Responses(&'static str, Box<str>, [u64; 3]),
}

impl DeltaKey {
    fn allocated_bytes(&self) -> usize {
        match self {
            Self::Responses(_, item, _) => item.len(),
            _ => 0,
        }
    }
}

#[derive(Debug, Default)]
pub(super) struct SseReducer {
    entries: Vec<Entry>,
    slots: HashMap<DeltaKey, usize>,
    slot_bytes: usize,
    /// Missing request metadata keeps the legacy prefix-detection behavior.
    pub(super) native_incremental: Option<bool>,
    pub(super) retain_raw: bool,
    payload_bytes: usize,
    pub(super) count: usize,
}

impl SseReducer {
    pub(super) fn push(&mut self, frame: SseFrame<'_>, capture: &SslEvent) -> bool {
        self.count += 1;
        if self.retain_raw {
            // Raw retention preserves every original frame unmodified, but still
            // needs JSON terminator detection so keep-alive streams can complete.
            let done = frame.event.as_deref() == Some("message_stop")
                || text_is_done(&frame.data)
                || (needs_done_json(&frame.data)
                    && serde_json::from_slice::<Value>(&frame.data)
                        .ok()
                        .map(|value| {
                            crate::parser::llm::unwrap_qoder_envelope(&value).unwrap_or(value)
                        })
                        .is_some_and(|value| ParsedSseEvent::json_is_done(Some(&value))));
            self.push_passthrough(frame, capture, None);
            return done;
        }
        let mut value = needs_json(&frame.data)
            .then(|| serde_json::from_slice::<Value>(&frame.data).ok())
            .flatten()
            .map(|value| crate::parser::llm::unwrap_qoder_envelope(&value).unwrap_or(value));
        let done = frame.event.as_deref() == Some("message_stop")
            || (value.is_none() && text_is_done(&frame.data))
            || ParsedSseEvent::json_is_done(value.as_ref());
        let pruned = value.as_mut().is_some_and(prune_response_echo);
        if pruned {
            self.slots.clear();
            self.slot_bytes = 0;
            if let Some(value) = value {
                let source = capture.metadata_only();
                self.payload_bytes += json_bytes(&value)
                    + source.comm.capacity()
                    + frame.event.as_ref().map_or(0, |event| match event {
                        std::borrow::Cow::Borrowed(value) => value.len(),
                        std::borrow::Cow::Owned(value) => value.capacity(),
                    });
                self.entries.push(Entry::Delta {
                    value,
                    source,
                    event: frame.event.map(std::borrow::Cow::into_owned),
                });
            }
            return done;
        }
        if let Some((value, key)) = value
            .as_mut()
            .and_then(|value| key(value).map(|key| (value.take(), key)))
        {
            if let Some(index) = self.slots.get(&key) {
                if let Entry::Delta {
                    value: previous,
                    source,
                    ..
                } = &mut self.entries[*index]
                {
                    if !super::response::event_has_meaningful_output(Some(previous))
                        && super::response::event_has_meaningful_output(Some(&value))
                    {
                        let updated = capture.metadata_only();
                        self.payload_bytes =
                            self.payload_bytes.saturating_sub(source.comm.capacity())
                                + updated.comm.capacity();
                        *source = updated;
                    }
                    let mode = match key {
                        DeltaKey::Native => MergeMode::Native,
                        DeltaKey::Anthropic(_, "signature_delta") => MergeMode::AnthropicSignature,
                        _ => MergeMode::Default,
                    };
                    let delta = merge(previous, value, "", mode, self.native_incremental);
                    adjust_bytes(&mut self.payload_bytes, delta);
                    return done;
                }
            }
            let source = capture.metadata_only();
            self.payload_bytes += json_bytes(&value)
                + source.comm.capacity()
                + frame.event.as_ref().map_or(0, |event| match event {
                    std::borrow::Cow::Borrowed(value) => value.len(),
                    std::borrow::Cow::Owned(value) => value.capacity(),
                });
            self.slot_bytes += key.allocated_bytes();
            self.slots.insert(key, self.entries.len());
            self.entries.push(Entry::Delta {
                value,
                source,
                event: frame.event.map(std::borrow::Cow::into_owned),
            });
        } else {
            self.push_passthrough(frame, capture, value);
        }
        done
    }

    fn push_passthrough(&mut self, frame: SseFrame<'_>, capture: &SslEvent, value: Option<Value>) {
        // Lifecycle events delimit delta groups: an unkeyed Responses tool
        // delta must never move across the next output_item.added event.
        self.slots.clear();
        self.slot_bytes = 0;
        let event = frame.into_event(capture, value);
        self.payload_bytes += event.source_event().buf.capacity()
            + event.parsed_retained_bytes()
            + std::mem::size_of::<SslEvent>()
            + event.source_event().comm.capacity()
            + event.event.as_ref().map_or(0, String::capacity)
            + event.id.as_ref().map_or(0, String::capacity);
        self.entries.push(Entry::Event(event));
    }

    pub(super) fn retained_bytes(&self) -> usize {
        self.payload_bytes
            + self.entries.capacity() * std::mem::size_of::<Entry>()
            + self.slots.capacity() * std::mem::size_of::<(DeltaKey, usize)>()
            + self.slot_bytes
    }

    pub(super) fn into_events(self) -> Vec<ParsedSseEvent> {
        self.entries
            .into_iter()
            .map(|entry| match entry {
                Entry::Event(event) => event,
                Entry::Delta {
                    value,
                    source,
                    event,
                } => ParsedSseEvent::from_json(None, event, None, value, source),
            })
            .collect()
    }
}

fn text_is_done(data: &[u8]) -> bool {
    let data = data.trim_ascii();
    matches!(data, b"[DONE]" | b"[END]")
        || ((data.first().is_some_and(|byte| !byte.is_ascii())
            || data.last().is_some_and(|byte| !byte.is_ascii()))
            && std::str::from_utf8(data)
                .is_ok_and(|data| matches!(data.trim(), "[DONE]" | "[END]")))
}

// Escaped field names can encode every interesting key; conservatively parse
// those frames rather than treating a literal-key miss as evidence of absence.
fn has_any_json_key(mut data: &[u8], keys: &[&[u8]]) -> bool {
    while let Some(offset) = memchr::memchr2(b'"', b'\\', data) {
        data = &data[offset..];
        if data[0] == b'\\' {
            return true;
        }
        data = &data[1..];
        if keys.iter().any(|key| data.starts_with(key)) {
            return true;
        }
    }
    false
}

fn needs_json(data: &[u8]) -> bool {
    has_any_json_key(
        data,
        &[b"delta\"", b"type\"", b"output\"", b"finishReason\""],
    )
}

fn needs_done_json(data: &[u8]) -> bool {
    has_any_json_key(data, &[b"type\"", b"output\"", b"finishReason\""])
}

fn prune_response_echo(value: &mut Value) -> bool {
    if !matches!(
        value.get("type").and_then(Value::as_str),
        Some(
            "response.created"
                | "response.in_progress"
                | "response.completed"
                | "response.failed"
                | "response.incomplete"
        )
    ) {
        return false;
    }
    let Some(response) = value.get_mut("response").and_then(Value::as_object_mut) else {
        return false;
    };
    let mut removed = false;
    for field in ["instructions", "input", "tools", "prompt"] {
        removed |= response.remove(field).is_some();
    }
    removed
}

fn key(value: &Value) -> Option<DeltaKey> {
    if let Some(choices) = value.get("choices").and_then(Value::as_array) {
        if choices.len() == 1 && choices[0].get("delta").is_some_and(Value::is_object) {
            // Missing indexes cannot identify sequential or parallel tool calls.
            // Keep their event boundaries for the existing ID-aware parsers.
            if choices[0]["delta"]
                .get("tool_calls")
                .and_then(Value::as_array)
                .is_some_and(|calls| {
                    calls
                        .iter()
                        .any(|call| call.get("index").and_then(Value::as_u64).is_none())
                })
            {
                return None;
            }
            return Some(DeltaKey::Chat(
                choices[0].get("index").and_then(Value::as_u64).unwrap_or(0),
            ));
        }
    }
    if let Some(output) = value.get("output") {
        let rich_content = output
            .get("choices")
            .and_then(Value::as_array)
            .is_some_and(|choices| {
                choices.iter().any(|choice| {
                    choice
                        .get("message")
                        .or_else(|| choice.get("delta"))
                        .and_then(|message| message.get("content"))
                        .is_some_and(Value::is_array)
                })
            });
        if !rich_content && (output.get("text").is_some() || output.get("choices").is_some()) {
            return Some(DeltaKey::Native);
        }
    }
    let kind = value.get("type")?.as_str()?;
    if kind == "content_block_delta" {
        let kind = match value.get("delta")?.get("type")?.as_str()? {
            "text_delta" => "text_delta",
            "thinking_delta" => "thinking_delta",
            "input_json_delta" => "input_json_delta",
            "signature_delta" => "signature_delta",
            // Keep unknown delta shapes (e.g. `citations_delta`) unmerged so
            // generic object replacement does not overwrite earlier deltas.
            _ => return None,
        };
        return Some(DeltaKey::Anthropic(value.get("index")?.as_u64()?, kind));
    }
    let kind = match kind {
        "response.output_text.delta" => "response.output_text.delta",
        "response.reasoning_text.delta" => "response.reasoning_text.delta",
        "response.reasoning_summary_text.delta" => "response.reasoning_summary_text.delta",
        "response.refusal.delta" => "response.refusal.delta",
        "response.function_call_arguments.delta" => "response.function_call_arguments.delta",
        "response.custom_tool_call_input.delta" => "response.custom_tool_call_input.delta",
        _ => return None,
    };
    Some(DeltaKey::Responses(
        kind,
        value
            .get("item_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .into(),
        [
            value
                .get("output_index")
                .and_then(Value::as_u64)
                .unwrap_or(0),
            value
                .get("content_index")
                .and_then(Value::as_u64)
                .unwrap_or(0),
            value
                .get("summary_index")
                .and_then(Value::as_u64)
                .unwrap_or(0),
        ],
    ))
}

fn adjust_bytes(bytes: &mut usize, delta: isize) {
    if delta < 0 {
        *bytes = bytes.saturating_sub(delta.unsigned_abs());
    } else {
        *bytes += delta as usize;
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum MergeMode {
    Default,
    Native,
    AnthropicSignature,
}

fn merge(
    previous: &mut Value,
    incoming: Value,
    field: &str,
    mode: MergeMode,
    native_incremental: Option<bool>,
) -> isize {
    let native = mode == MergeMode::Native;
    match (previous, incoming) {
        (Value::Object(previous), Value::Object(incoming)) => {
            let mut delta = 0;
            for (key, value) in incoming {
                if let Some(old) = previous.get_mut(&key) {
                    delta += merge(old, value, &key, mode, native_incremental);
                } else {
                    delta += (std::mem::size_of::<(String, Value)>()
                        + key.capacity()
                        + json_bytes(&value)) as isize;
                    previous.insert(key, value);
                }
            }
            delta
        }
        (Value::Array(_), Value::Array(items))
            if native && field == "tool_calls" && items.is_empty() =>
        {
            0
        }
        // Only an explicit `incremental_output=false` guarantees that each list
        // repeats every call in full; otherwise calls merge by index below.
        (previous, incoming @ Value::Array(_))
            if native && field == "tool_calls" && native_incremental == Some(false) =>
        {
            let delta = json_bytes(&incoming) as isize - json_bytes(previous) as isize;
            *previous = incoming;
            delta
        }
        (Value::Array(previous), Value::Array(incoming))
            if matches!(field, "choices" | "tool_calls") =>
        {
            let capacity = previous.capacity();
            let mut delta = 0;
            // Native calls without an index are identified by their position.
            let index_of = |value: &Value, position: usize| {
                let fallback = if native && field == "tool_calls" {
                    position as u64
                } else {
                    0
                };
                value
                    .get("index")
                    .and_then(Value::as_u64)
                    .unwrap_or(fallback)
            };
            for (position, value) in incoming.into_iter().enumerate() {
                let index = index_of(&value, position);
                if let Some((_, old)) = previous
                    .iter_mut()
                    .enumerate()
                    .find(|(position, old)| index_of(old, *position) == index)
                {
                    delta += merge(old, value, "", mode, native_incremental);
                } else {
                    delta += json_bytes(&value) as isize;
                    previous.push(value);
                }
            }
            delta + ((previous.capacity() - capacity) * std::mem::size_of::<Value>()) as isize
        }
        (Value::String(previous), Value::String(incoming))
            if matches!(
                field,
                "content"
                    | "reasoning_content"
                    | "refusal"
                    | "arguments"
                    | "text"
                    | "thinking"
                    | "partial_json"
                    | "delta"
            ) || (mode == MergeMode::AnthropicSignature && field == "signature") =>
        {
            let capacity = previous.capacity();
            if native
                && matches!(
                    field,
                    "content" | "text" | "reasoning_content" | "arguments"
                )
                && !incoming.is_empty()
                && match native_incremental {
                    Some(incremental) => !incremental,
                    None => incoming.starts_with(previous.as_str()),
                }
            {
                *previous = incoming;
            } else {
                previous.push_str(&incoming);
            }
            previous.capacity() as isize - capacity as isize
        }
        (Value::Number(previous), Value::Number(incoming))
            if field.ends_with("tokens") || field.ends_with("token_count") =>
        {
            if incoming.as_u64().unwrap_or(0) > previous.as_u64().unwrap_or(0) {
                *previous = incoming;
            }
            0
        }
        (_, Value::Null) => 0,
        (_, Value::String(value)) if value.is_empty() => 0,
        (previous, incoming) => {
            let delta = json_bytes(&incoming) as isize - json_bytes(previous) as isize;
            *previous = incoming;
            delta
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn push_bytes(reducer: &mut SseReducer, data: &[u8]) -> bool {
        let bytes = [b"data: ".as_slice(), data, b"\n\n"].concat();
        let len = bytes.len();
        let source = SslEvent {
            source: 0,
            timestamp_ns: 1,
            delta_ns: 0,
            pid: 1,
            tid: 1,
            uid: 0,
            len: len as u32,
            rw: 0,
            comm: "fixture".into(),
            buf: bytes,
            is_handshake: false,
            ssl_ptr: 1,
        };
        reducer.push(SseFrame::parse(&source.buf, false).unwrap(), &source)
    }

    fn push(reducer: &mut SseReducer, value: Value) -> bool {
        push_bytes(reducer, value.to_string().as_bytes())
    }

    #[test]
    fn merge_accounting_matches_full_json_estimates_after_every_delta() {
        let mut reducer = SseReducer::default();
        for n in 0..80 {
            push(
                &mut reducer,
                json!({"choices":[{"index":0,"delta":{"content":"汉字🙂", "tool_calls":[{"index":n % 3,"function":{"name":"tool","arguments":"fragment"}}]}}], "usage":{"completion_tokens":n}}),
            );
            let expected = reducer
                .entries
                .iter()
                .map(|entry| match entry {
                    Entry::Delta {
                        value,
                        source,
                        event,
                    } => {
                        json_bytes(value)
                            + source.comm.capacity()
                            + event.as_ref().map_or(0, String::capacity)
                    }
                    Entry::Event(event) => {
                        std::mem::size_of::<SslEvent>()
                            + event.source_event().buf.capacity()
                            + event.source_event().comm.capacity()
                            + event.parsed_retained_bytes()
                            + event_metadata(event)
                    }
                })
                .sum::<usize>();
            assert_eq!(reducer.payload_bytes, expected);
            assert_eq!(
                reducer.slot_bytes,
                reducer
                    .slots
                    .keys()
                    .map(DeltaKey::allocated_bytes)
                    .sum::<usize>()
            );
        }
    }

    fn event_metadata(event: &ParsedSseEvent) -> usize {
        event.id.as_ref().map_or(0, String::capacity)
            + event.event.as_ref().map_or(0, String::capacity)
    }

    #[test]
    fn native_explicit_modes_and_unknown_mode_keep_distinct_semantics() {
        for (mode, expected) in [(None, "aa"), (Some(false), "aa"), (Some(true), "aaa")] {
            let mut reducer = SseReducer {
                native_incremental: mode,
                ..Default::default()
            };
            push(&mut reducer, json!({"output":{"text":"a"}}));
            push(&mut reducer, json!({"output":{"text":"aa"}}));
            let events = reducer.into_events();
            assert_eq!(events[0].json_body().unwrap()["output"]["text"], expected);
            assert!(events[0].source_event().buf.is_empty());
        }
    }

    #[test]
    fn native_tool_call_arguments_follow_the_request_mode() {
        let frame = |index: u64, id: &str, name: &str, arguments: &str| {
            json!({"output":{"choices":[{"finish_reason":"null","message":{
                "role":"assistant","content":"","tool_calls":[{
                    "index":index,"id":id,"type":"function",
                    "function":{"name":name,"arguments":arguments}}]}}]}})
        };
        let reduce = |mode: Option<bool>, frames: Vec<Value>| {
            let mut reducer = SseReducer {
                native_incremental: mode,
                ..Default::default()
            };
            for frame in frames {
                push(&mut reducer, frame);
            }
            let events = reducer.into_events();
            assert_eq!(events.len(), 1);
            events[0].json_body().unwrap()["output"]["choices"][0]["message"]["tool_calls"].clone()
        };

        for mode in [None, Some(true)] {
            let calls = reduce(
                mode,
                vec![
                    frame(0, "call_1", "get_weather", "{\"city\":"),
                    frame(0, "", "", " \"Paris\"}"),
                    frame(1, "call_2", "get_time", "{\"tz\":"),
                    frame(1, "", "", " \"UTC\"}"),
                ],
            );
            assert_eq!(calls.as_array().unwrap().len(), 2, "{mode:?}");
            assert_eq!(calls[0]["id"], "call_1", "{mode:?}");
            assert_eq!(
                calls[0]["function"]["arguments"], "{\"city\": \"Paris\"}",
                "{mode:?}"
            );
            assert_eq!(calls[1]["function"]["name"], "get_time", "{mode:?}");
            assert_eq!(
                calls[1]["function"]["arguments"], "{\"tz\": \"UTC\"}",
                "{mode:?}"
            );
        }

        for mode in [None, Some(false)] {
            let calls = reduce(
                mode,
                vec![
                    frame(0, "call_1", "get_weather", "{\"city\":"),
                    frame(0, "call_1", "get_weather", "{\"city\": \"Paris\"}"),
                ],
            );
            assert_eq!(calls.as_array().unwrap().len(), 1, "{mode:?}");
            assert_eq!(
                calls[0]["function"]["arguments"], "{\"city\": \"Paris\"}",
                "{mode:?}"
            );
        }
    }

    #[test]
    fn unkeyed_frames_skip_preparse_and_selected_frames_keep_the_parsed_value() {
        let mut reducer = SseReducer::default();
        let gemini = br#"{"candidates":[{"content":{"parts":[{"text":"hello"}]}}]}"#;
        assert!(!needs_json(gemini));
        assert!(!push_bytes(&mut reducer, gemini));
        let terminal = br#"{"candidates":[{"finishReason":"STOP"}]}"#;
        assert!(push_bytes(&mut reducer, terminal));
        let events = reducer.into_events();
        assert_eq!(events[0].data(), gemini);
        assert_eq!(events[0].parsed_retained_bytes(), 0);
        assert!(events[1].source_event().buf.is_empty());
        assert!(events[1].parsed_retained_bytes() > 0);
        assert_eq!(
            events[1].json_body().unwrap()["candidates"][0]["finishReason"],
            "STOP"
        );
    }

    #[test]
    fn escaped_keys_and_terminators_remain_exact() {
        for bytes in [
            br#"{"\u0074ype":"message_stop"}"#.as_slice(),
            br#"{"\u006futput":{"finish_reason":"stop"}}"#,
            br#"{"candidates":[{"finish\u0052eason":"STOP"}]}"#,
            b" [DONE] ",
            "\u{2003}[END]\u{2003}".as_bytes(),
        ] {
            assert!(push_bytes(&mut SseReducer::default(), bytes), "{bytes:?}");
        }
        let mut reducer = SseReducer::default();
        assert!(!push_bytes(
            &mut reducer,
            br#"{"type":"response.completed""#
        ));
        assert!(!push_bytes(&mut reducer, b"[DONE]\xff"));
        assert_eq!(reducer.into_events().len(), 2);
    }

    #[test]
    fn unkeyed_passthrough_remains_a_delta_group_barrier() {
        let mut reducer = SseReducer::default();
        push(
            &mut reducer,
            json!({"choices":[{"delta":{"content":"first"}}]}),
        );
        push(&mut reducer, json!({"marker":"barrier"}));
        push(
            &mut reducer,
            json!({"choices":[{"delta":{"content":"second"}}]}),
        );
        let events = reducer.into_events();
        assert_eq!(events.len(), 3);
        assert_eq!(
            events[0].json_body().unwrap()["choices"][0]["delta"]["content"],
            "first"
        );
        assert_eq!(events[1].json_body().unwrap()["marker"], "barrier");
        assert_eq!(
            events[2].json_body().unwrap()["choices"][0]["delta"]["content"],
            "second"
        );
    }

    #[test]
    fn unknown_native_mode_keeps_per_event_compatibility_including_mode_switches() {
        let mut reducer = SseReducer::default();
        for (input, expected) in [("a", "a"), ("ab", "ab"), ("X", "abX"), ("abXz", "abXz")] {
            push(&mut reducer, json!({"output":{"text":input}}));
            let Entry::Delta { value, .. } = &reducer.entries[0] else {
                panic!("native text was not reduced")
            };
            assert_eq!(value["output"]["text"], expected);
        }
    }

    #[test]
    fn signature_delta_merge_keeps_payload_byte_accounting_exact() {
        let mut reducer = SseReducer::default();
        for chunk in [
            "aaa",
            "bbbbbbbbbbbbbbbb",
            "cccccccccccccccccccccccccccccccc",
        ] {
            assert!(!push(
                &mut reducer,
                json!({
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "signature_delta", "signature": chunk}
                }),
            ));
            let expected = reducer
                .entries
                .iter()
                .map(|entry| match entry {
                    Entry::Delta {
                        value,
                        source,
                        event,
                    } => {
                        json_bytes(value)
                            + source.comm.capacity()
                            + event.as_ref().map_or(0, String::capacity)
                    }
                    Entry::Event(event) => {
                        std::mem::size_of::<SslEvent>()
                            + event.source_event().buf.capacity()
                            + event.source_event().comm.capacity()
                            + event.parsed_retained_bytes()
                            + event_metadata(event)
                    }
                })
                .sum::<usize>();
            assert_eq!(reducer.payload_bytes, expected);
        }
        let events = reducer.into_events();
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].json_body().unwrap()["delta"]["signature"],
            "aaabbbbbbbbbbbbbbbbcccccccccccccccccccccccccccccccc"
        );
    }

    #[test]
    fn non_anthropic_signature_field_keeps_last_value_replacement() {
        let mut reducer = SseReducer::default();
        push(
            &mut reducer,
            json!({"choices":[{"index":0,"delta":{"content":"a","signature":"abc"}}]}),
        );
        push(
            &mut reducer,
            json!({"choices":[{"index":0,"delta":{"content":"b","signature":"def"}}]}),
        );
        let events = reducer.into_events();
        assert_eq!(events.len(), 1);
        let delta = &events[0].json_body().unwrap()["choices"][0]["delta"];
        assert_eq!(delta["content"], "ab");
        assert_eq!(delta["signature"], "def");
    }

    #[test]
    fn retain_raw_detects_json_terminators_while_preserving_original_frames() {
        let mut reducer = SseReducer {
            retain_raw: true,
            ..Default::default()
        };
        let delta_one = br#"{"choices":[{"index":0,"delta":{"content":"hel"}}]}"#;
        let delta_two = br#"{"choices":[{"index":0,"delta":{"content":"lo"}}]}"#;
        let completed = br#"{"type":"response.completed","response":{"status":"completed","instructions":"keep-raw"}}"#;

        assert!(!push_bytes(&mut reducer, delta_one));
        assert!(!push_bytes(&mut reducer, delta_two));
        assert!(push_bytes(&mut reducer, completed));

        let expected_bytes: usize = reducer
            .entries
            .iter()
            .map(|entry| match entry {
                Entry::Event(event) => {
                    std::mem::size_of::<SslEvent>()
                        + event.source_event().buf.capacity()
                        + event.source_event().comm.capacity()
                        + event.parsed_retained_bytes()
                        + event_metadata(event)
                }
                Entry::Delta { .. } => panic!("retain_raw must not coalesce into Entry::Delta"),
            })
            .sum();
        assert_eq!(reducer.payload_bytes, expected_bytes);

        let events = reducer.into_events();
        assert_eq!(events.len(), 3);
        assert_eq!(events[0].data(), delta_one);
        assert_eq!(events[1].data(), delta_two);
        assert_eq!(events[2].data(), completed);
        assert!(
            events
                .iter()
                .all(|event| event.parsed_retained_bytes() == 0)
        );

        // Cover every JSON terminator shape (including escaped keys and Qoder envelopes).
        let qoder_done = br#"{"statusCode":200,"body":"{\"type\":\"response.completed\",\"response\":{\"status\":\"completed\"}}"}"#;
        for terminal in [
            br#"{"type":"message_stop"}"#.as_slice(),
            br#"{"\u0074ype":"message_stop"}"#.as_slice(),
            br#"{"type":"response.failed","response":{"status":"failed"}}"#.as_slice(),
            br#"{"output":{"finish_reason":"stop"}}"#.as_slice(),
            br#"{"output":{"choices":[{"finish_reason":"tool_calls"}]}}"#.as_slice(),
            br#"{"candidates":[{"finishReason":"STOP"}]}"#.as_slice(),
            qoder_done.as_slice(),
        ] {
            let mut raw = SseReducer {
                retain_raw: true,
                ..Default::default()
            };
            assert!(
                push_bytes(&mut raw, terminal),
                "retain_raw must detect JSON terminator: {:?}",
                String::from_utf8_lossy(terminal)
            );
            let retained = raw.into_events();
            assert_eq!(retained.len(), 1);
            assert_eq!(retained[0].data(), terminal);
            assert_eq!(retained[0].parsed_retained_bytes(), 0);
        }
    }
}

#[cfg(test)]
mod provider_compatibility_tests {
    use super::*;
    use crate::parser::sse::SseParser;
    use std::borrow::Cow;
    use std::rc::Rc;

    fn parsed_events(body: &str, ssl_ptr: u64) -> Vec<ParsedSseEvent> {
        let source = Rc::new(SslEvent {
            source: 0,
            timestamp_ns: 1_000,
            delta_ns: 0,
            pid: 1,
            tid: 1,
            uid: 0,
            len: body.len() as u32,
            rw: 1,
            comm: "fixture".into(),
            buf: body.as_bytes().to_vec(),
            is_handshake: false,
            ssl_ptr,
        });
        SseParser::new().parse(source)
    }

    fn reduced(body: &str) -> Vec<Value> {
        let mut reducer = SseReducer::default();
        for event in parsed_events(body, 0x1) {
            let frame = SseFrame {
                id: event.id.as_deref().map(Cow::Borrowed),
                event: event.event.as_deref().map(Cow::Borrowed),
                retry: event.retry,
                data: Cow::Borrowed(event.data()),
            };
            reducer.push(frame, event.source_event());
        }
        reducer
            .into_events()
            .iter()
            .map(|event| event.json_body().expect("reduced events carry JSON"))
            .collect()
    }

    /// Two captures of the same custom-tool stream must reduce to the same
    /// shape a function-call stream does. The delta kinds that get a reduce
    /// key omitted `response.custom_tool_call_input.delta`, so consecutive
    /// input fragments stayed separate events instead of coalescing into one.
    #[test]
    fn custom_tool_input_deltas_reduce_like_function_arguments() {
        let custom = reduced(concat!(
            "data: {\"type\":\"response.output_item.added\",\"output_index\":0,",
            "\"item\":{\"type\":\"custom_tool_call\",\"id\":\"ctc_1\",",
            "\"call_id\":\"call_1\",\"name\":\"apply_patch\",\"input\":\"\"}}\n\n",
            "data: {\"type\":\"response.custom_tool_call_input.delta\",",
            "\"output_index\":0,\"item_id\":\"ctc_1\",\"delta\":\"*** Begin Patch\\n\"}\n\n",
            "data: {\"type\":\"response.custom_tool_call_input.delta\",",
            "\"output_index\":0,\"item_id\":\"ctc_1\",\"delta\":\"*** End Patch\"}\n\n",
        ));
        let function = reduced(concat!(
            "data: {\"type\":\"response.output_item.added\",\"output_index\":0,",
            "\"item\":{\"type\":\"function_call\",\"id\":\"fc_1\",",
            "\"call_id\":\"call_1\",\"name\":\"apply_patch\",\"arguments\":\"\"}}\n\n",
            "data: {\"type\":\"response.function_call_arguments.delta\",",
            "\"output_index\":0,\"item_id\":\"fc_1\",\"delta\":\"*** Begin Patch\\n\"}\n\n",
            "data: {\"type\":\"response.function_call_arguments.delta\",",
            "\"output_index\":0,\"item_id\":\"fc_1\",\"delta\":\"*** End Patch\"}\n\n",
        ));
        assert_eq!(
            custom.len(),
            function.len(),
            "a custom-tool stream must reduce to the same event count: {custom:?}"
        );
        assert_eq!(
            custom.last().and_then(|event| event.get("delta")),
            function.last().and_then(|event| event.get("delta")),
            "both streams must end with the same coalesced payload: {custom:?}"
        );
        assert_eq!(
            custom.last().and_then(|event| event.get("delta")),
            Some(&Value::String("*** Begin Patch\n*** End Patch".to_string()))
        );
    }

    #[test]
    fn native_empty_tool_calls_chunk_preserves_accumulated_tool_calls() {
        let reduced_events = reduced(concat!(
            r#"data: {"output":{"choices":[{"finish_reason":"null","message":{"role":"assistant","content":"","tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"get_weather","arguments":"{\"city\":\"Beijing\"}"}}]}}]}}"#,
            "\n\n",
            r#"data: {"output":{"choices":[{"finish_reason":"tool_calls","message":{"role":"assistant","content":"","tool_calls":[]}}]},"usage":{"input_tokens":10,"output_tokens":5}}"#,
            "\n\n",
        ));

        assert_eq!(reduced_events.len(), 1);
        let msg = &reduced_events[0]["output"]["choices"][0]["message"];
        let calls = msg["tool_calls"].as_array().expect("tool_calls array");
        assert_eq!(
            calls.len(),
            1,
            "trailing empty tool_calls: [] must not wipe accumulated native tool calls: {reduced_events:?}"
        );
        assert_eq!(calls[0]["id"], "call_1");
        assert_eq!(calls[0]["function"]["name"], "get_weather");
        assert_eq!(reduced_events[0]["usage"]["output_tokens"], 5);
    }

    #[test]
    fn anthropic_signature_deltas_concatenate_instead_of_overwriting() {
        let reduced_events = reduced(concat!(
            "event: content_block_start\n",
            "data: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\",\"signature\":\"\"}}\n\n",
            "event: content_block_delta\n",
            "data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 1 \"}}\n\n",
            "event: content_block_delta\n",
            "data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"step 2\"}}\n\n",
            "event: content_block_delta\n",
            "data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"sig-part-1.\"}}\n\n",
            "event: content_block_delta\n",
            "data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"sig-part-2.\"}}\n\n",
            "event: content_block_delta\n",
            "data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"sig-part-3\"}}\n\n",
            "event: content_block_stop\n",
            "data: {\"type\":\"content_block_stop\",\"index\":0}\n\n",
        ));

        assert_eq!(reduced_events.len(), 4);
        assert_eq!(reduced_events[1]["delta"]["thinking"], "step 1 step 2");
        assert_eq!(
            reduced_events[2]["delta"]["signature"],
            "sig-part-1.sig-part-2.sig-part-3"
        );
    }

    #[test]
    fn unknown_anthropic_deltas_preserve_every_event_without_overwriting() {
        let reduced_events = reduced(concat!(
            "event: content_block_delta\n",
            "data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hello \"}}\n\n",
            "event: content_block_delta\n",
            "data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"citations_delta\",\"citation\":{\"cited_text\":\"doc-a\",\"document_index\":0}}}\n\n",
            "event: content_block_delta\n",
            "data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"citations_delta\",\"citation\":{\"cited_text\":\"doc-b\",\"document_index\":1}}}\n\n",
            "event: content_block_delta\n",
            "data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"world\"}}\n\n",
        ));

        assert_eq!(reduced_events.len(), 4);
        assert_eq!(reduced_events[0]["delta"]["text"], "hello ");
        assert_eq!(
            reduced_events[1]["delta"]["citation"]["cited_text"],
            "doc-a"
        );
        assert_eq!(reduced_events[1]["delta"]["citation"]["document_index"], 0);
        assert_eq!(
            reduced_events[2]["delta"]["citation"]["cited_text"],
            "doc-b"
        );
        assert_eq!(reduced_events[2]["delta"]["citation"]["document_index"], 1);
        assert_eq!(reduced_events[3]["delta"]["text"], "world");
    }
}
