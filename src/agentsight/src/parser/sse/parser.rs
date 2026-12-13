use super::event::{ParsedSseEvent, SSEEvent, SSEEvents};
use crate::probes::sslsniff::SslEvent;
use std::borrow::Cow;
use std::rc::Rc;

// Treat CRLF as one terminator and preserve lengths in the original buffer.
// A final unterminated segment is left to the caller's continuation buffer.
fn complete_lines(mut buffer: &[u8]) -> impl Iterator<Item = (&[u8], &[u8])> {
    std::iter::from_fn(move || {
        let end = memchr::memchr2(b'\r', b'\n', buffer)?;
        let terminator_len = if buffer[end] == b'\r' && buffer.get(end + 1) == Some(&b'\n') {
            2
        } else {
            1
        };
        let (raw, remaining) = buffer.split_at(end + terminator_len);
        let line = &raw[..end];
        buffer = remaining;
        Some((raw, line))
    })
}

/// Borrow a complete SSE frame until the reducer decides what must survive the read.
#[derive(Debug, Default)]
pub(crate) struct SseFrame<'a> {
    /// Last event ID field in this frame.
    pub(crate) id: Option<Cow<'a, str>>,
    /// Last event type field in this frame.
    pub(crate) event: Option<Cow<'a, str>>,
    /// Last valid reconnection delay.
    pub(crate) retry: Option<u64>,
    /// Single data lines borrow the framing buffer; multiline payloads are joined once.
    pub(crate) data: Cow<'a, [u8]>,
}

impl<'a> SseFrame<'a> {
    /// Parse one frame whose terminating blank line has already been validated.
    pub(crate) fn parse(mut bytes: &'a [u8], at_start: bool) -> Option<Self> {
        if at_start {
            bytes = bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(bytes);
        }
        // Some OpenAI-compatible streams omit the SSE data field entirely.
        let payload = bytes.trim_ascii();
        if payload.first() == Some(&b'{')
            && serde_json::from_slice::<serde_json::Value>(payload)
                .is_ok_and(|value| value.is_object())
        {
            return Some(Self {
                data: Cow::Borrowed(payload),
                ..Self::default()
            });
        }
        let mut frame = Self::default();
        let mut has_data = false;
        for (_, line) in complete_lines(bytes) {
            if line.is_empty() {
                break;
            }
            let (field, value, colon) = match memchr::memchr(b':', line) {
                Some(index) => {
                    let value = &line[index + 1..];
                    (
                        &line[..index],
                        value.strip_prefix(b" ").unwrap_or(value),
                        true,
                    )
                }
                None => (line, &b""[..], false),
            };
            match field {
                b"id" => frame.id = Some(String::from_utf8_lossy(value)),
                b"event" => frame.event = Some(String::from_utf8_lossy(value)),
                b"retry" => {
                    frame.retry = if colon {
                        std::str::from_utf8(value)
                            .ok()
                            .and_then(|value| value.parse().ok())
                    } else {
                        Some(0)
                    };
                }
                b"data" => {
                    if has_data {
                        let data = frame.data.to_mut();
                        data.push(b'\n');
                        data.extend_from_slice(value);
                    } else {
                        frame.data = Cow::Borrowed(value);
                        has_data = true;
                    }
                }
                _ => {}
            }
        }
        (has_data || frame.id.is_some() || frame.event.is_some() || frame.retry.is_some())
            .then_some(frame)
    }

    /// Materialize only evidence that remains after reduction.
    pub(crate) fn into_event(
        self,
        source: &SslEvent,
        json: Option<serde_json::Value>,
    ) -> ParsedSseEvent {
        let id = self.id.map(Cow::into_owned);
        let event = self.event.map(Cow::into_owned);
        let mut source = source.metadata_only();
        if let Some(value) = json {
            return ParsedSseEvent::from_json(id, event, self.retry, value, source);
        }
        source.buf = self.data.into_owned();
        source.len = source.buf.len() as u32;
        ParsedSseEvent::new(id, event, self.retry, 0, source.buf.len(), Rc::new(source))
    }
}

/// SSE Parser - parses SSE stream data into events (legacy version)
pub struct SSEParser;

impl SSEParser {
    /// Parse SSE stream buffer and extract complete events
    /// Returns SSEEvents container with parsed events and unconsumed data
    pub fn parse_stream(buffer: &str) -> SSEEvents {
        let mut result = SSEEvents::new();
        let mut current_event = SSEEvent::new("");
        let mut data_lines: Vec<String> = Vec::new();
        // Only a complete stream prefix has this guarantee. Include the
        // ignored mark in the original buffer's consumed-byte coordinates.
        let mut consumed_len = usize::from(buffer.starts_with('\u{feff}')) * 3;
        let mut frame_start = consumed_len;

        for (raw, line_bytes) in complete_lines(&buffer.as_bytes()[consumed_len..]) {
            // CR and LF are ASCII, so both offsets remain UTF-8 boundaries.
            let line = &buffer[consumed_len..consumed_len + line_bytes.len()];
            consumed_len += raw.len();

            if line.is_empty() {
                // Empty line terminates the event
                if current_event.id.is_some()
                    || current_event.event.is_some()
                    || current_event.retry.is_some()
                    || !data_lines.is_empty()
                {
                    current_event.data = data_lines.join("\n");
                    result.events.push(current_event);
                    current_event = SSEEvent::new("");
                    data_lines.clear();
                }
                frame_start = consumed_len;
            } else if line.starts_with(':') {
                // Comment line - ignore per spec
                continue;
            } else if let Some((field, value)) = line.split_once(':') {
                // Field with optional value (strip leading space if present)
                let value = value.strip_prefix(' ').unwrap_or(value);
                match field {
                    "id" => current_event.id = Some(value.to_string()),
                    "event" => current_event.event = Some(value.to_string()),
                    "data" => data_lines.push(value.to_string()),
                    "retry" => current_event.retry = value.parse().ok(),
                    _ => {} // Unknown field, ignore per spec
                }
            } else {
                // Field without colon, entire line is field name with empty value
                match line {
                    "id" => current_event.id = Some(String::new()),
                    "event" => current_event.event = Some(String::new()),
                    "data" => data_lines.push(String::new()),
                    "retry" => current_event.retry = Some(0),
                    _ => {} // Unknown field, ignore per spec
                }
            }
        }

        // No parser state survives this call. Retain the entire unfinished
        // frame, including complete fields before a torn line or missing blank
        // terminator, so parsing `remaining + next_read` loses no evidence.
        result.remaining = buffer[frame_start..].to_string();
        result.consumed_bytes = frame_start;

        result
    }
}

/// SseParser - new version with zero-copy ParsedSseEvent
#[derive(Debug, Default)]
pub struct SseParser;

impl SseParser {
    /// Create a new SseParser
    pub fn new() -> Self {
        Self
    }

    /// Parse SslEvent and extract SSE events
    /// Returns Vec of ParsedSseEvent
    ///
    /// Only CR-, LF-, or CRLF-terminated lines are parsed. A trailing line without a
    /// line ending is a torn line from an SSL_read split and produces no event
    /// (the legacy parser returns the same tail in `remaining`); bytes after
    /// the last complete line are not returned, so a caller that needs them
    /// has to retain the raw buffer. An event whose fields are complete but
    /// lacks the terminating blank line is still emitted, preserving the
    /// existing zero-copy end-of-buffer behavior.
    ///
    /// Single data lines borrow the capture buffer; multiline events own only
    /// their newline-joined payload and source metadata.
    pub fn parse(&self, event: Rc<SslEvent>) -> Vec<ParsedSseEvent> {
        self.parse_from_offset(event, 0)
    }

    /// Ignore one UTF-8 BOM at a known stream start; arbitrary reads use `parse`.
    pub(crate) fn parse_at_stream_start(&self, event: Rc<SslEvent>) -> Vec<ParsedSseEvent> {
        let offset =
            usize::from(event.buf[..event.buf_size() as usize].starts_with(b"\xef\xbb\xbf")) * 3;
        self.parse_from_offset(event, offset)
    }

    fn parse_from_offset(&self, event: Rc<SslEvent>, offset: usize) -> Vec<ParsedSseEvent> {
        let buf_len = event.buf_size() as usize;
        let buf = &event.buf[offset..buf_len];

        let mut events = Vec::new();
        let mut current_id: Option<String> = None;
        let mut current_event: Option<String> = None;
        let mut current_retry: Option<u64> = None;
        let mut data_parts: Vec<&[u8]> = Vec::new();
        let mut data_start: Option<usize> = None;

        let mut byte_offset = offset;
        // Set when the buffer's last segment has no line ending: the
        // event is still in flight and must not be flushed at end-of-buffer.
        let trailing_line_torn = buf
            .last()
            .is_some_and(|byte| !matches!(byte, b'\r' | b'\n'));

        // Keep raw-byte coordinates even when a TLS record tears UTF-8.
        for (line_with_end, line_bytes) in complete_lines(buf) {
            let line_with_end_len = line_with_end.len();
            let line_start = byte_offset;

            let line = String::from_utf8_lossy(line_bytes);

            if line.is_empty() {
                // Empty line terminates the event
                if current_id.is_some()
                    || current_event.is_some()
                    || current_retry.is_some()
                    || !data_parts.is_empty()
                {
                    events.push(Self::assemble(
                        current_id.clone(),
                        current_event.clone(),
                        current_retry,
                        &data_parts,
                        data_start,
                        &event,
                    ));

                    // Reset for next event
                    current_id = None;
                    current_event = None;
                    current_retry = None;
                    data_parts.clear();
                    data_start = None;
                }
            } else if line.starts_with(':') {
                // Comment line - ignore per spec
            } else if let Some((field, value)) = line.split_once(':') {
                // Field with optional value (strip leading space if present per SSE spec)
                // SSE spec: "If line starts with a U+003A COLON character (':'), ignore the line."
                // "If the line contains a U+003A COLON character (':'), collect the characters
                // on the line before the first U+003A COLON character (':'), and let field be that string.
                // Collect the characters on the line after the first U+003A COLON character (':'),
                // and let value be that string. If value starts with a U+0020 SPACE character,
                // remove it from value."
                let has_space_after_colon = value.starts_with(' ');
                let value_stripped = value.strip_prefix(' ').unwrap_or(value);

                // Calculate value_start in the original buffer
                // line_start: start of line in buffer
                // field.len() + 1: skip field and colon
                // +1 if there was a space after colon
                // A field only matches when it is pure ASCII, so the lossy
                // prefix has the same length as the raw prefix.
                let value_start =
                    line_start + field.len() + 1 + if has_space_after_colon { 1 } else { 0 };

                match field {
                    "id" => current_id = Some(value_stripped.to_string()),
                    "event" => current_event = Some(value_stripped.to_string()),
                    "data" => {
                        if data_start.is_none() {
                            data_start = Some(value_start);
                        }
                        // Keep the RAW value bytes: the recorded length must
                        // count original buffer bytes, not the lossy
                        // expansion of any invalid UTF-8 inside the value.
                        data_parts.push(&line_bytes[value_start - line_start..]);
                    }
                    "retry" => current_retry = value_stripped.parse().ok(),
                    _ => {} // Unknown field, ignore per spec
                }
            } else {
                // Field without colon, entire line is field name with empty value
                match line.as_ref() {
                    "id" => current_id = Some(String::new()),
                    "event" => current_event = Some(String::new()),
                    "data" => {
                        if data_start.is_none() {
                            data_start = Some(line_start + 5); // "data" + 0 chars
                        }
                        data_parts.push(&[]);
                    }
                    "retry" => current_retry = Some(0),
                    _ => {} // Unknown field, ignore per spec
                }
            }

            byte_offset += line_with_end_len;
        }

        // Handle event at end without double newline. Suppressed when the
        // buffer ended on a torn line: the event is incomplete, so flushing
        // it here would publish a partial event and drop its remainder.
        if !trailing_line_torn
            && (current_id.is_some()
                || current_event.is_some()
                || current_retry.is_some()
                || !data_parts.is_empty())
        {
            events.push(Self::assemble(
                current_id,
                current_event,
                current_retry,
                &data_parts,
                data_start,
                &event,
            ));
        }

        events
    }

    fn assemble(
        id: Option<String>,
        event: Option<String>,
        retry: Option<u64>,
        parts: &[&[u8]],
        start: Option<usize>,
        source: &Rc<SslEvent>,
    ) -> ParsedSseEvent {
        if parts.len() <= 1 {
            return ParsedSseEvent::new(
                id,
                event,
                retry,
                start.unwrap_or(0),
                parts.first().map_or(0, |part| part.len()),
                Rc::clone(source),
            );
        }
        let mut owned = source.metadata_only();
        owned.buf = Vec::with_capacity(
            parts.iter().map(|part| part.len()).sum::<usize>() + parts.len() - 1,
        );
        for (index, part) in parts.iter().enumerate() {
            if index != 0 {
                owned.buf.push(b'\n');
            }
            owned.buf.extend_from_slice(part);
        }
        owned.len = owned.buf.len() as u32;
        ParsedSseEvent::new(id, event, retry, 0, owned.buf.len(), Rc::new(owned))
            .with_capture_source(Rc::clone(source))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn create_test_event(data: Vec<u8>) -> Rc<SslEvent> {
        let len = data.len();

        Rc::new(SslEvent {
            source: 1,
            timestamp_ns: 0,
            delta_ns: 0,
            pid: 1234,
            tid: 1234,
            uid: 0,
            len: len as u32,
            rw: 0,
            comm: String::new(),
            buf: data,
            is_handshake: false,
            ssl_ptr: 0x1000,
        })
    }

    #[test]
    fn borrowed_frames_match_the_existing_parser_for_complete_frames() {
        for ending in ["\n", "\r", "\r\n"] {
            for body in [
                ": comment\nid: old\nid: 汉字\nevent: update\nretry: 15\ndata: one",
                "data: one\n: comment\ndata: two\ndata:",
                "data\nid\nevent\nretry",
                "retry: 20\nretry: invalid\ndata: {}",
                ": comments only\nunknown: value",
                "id: metadata-only",
                "\u{feff}data: start",
                "\u{feff}\u{feff}data: ignored",
                "data: mid\u{feff}dle",
            ] {
                let bytes = format!("{}{ending}{ending}", body.replace('\n', ending)).into_bytes();
                for at_start in [false, true] {
                    let source = create_test_event(bytes.clone());
                    let expected = if at_start {
                        SseParser::new().parse_at_stream_start(Rc::clone(&source))
                    } else {
                        SseParser::new().parse(Rc::clone(&source))
                    };
                    let actual = SseFrame::parse(&bytes, at_start);
                    assert_eq!(usize::from(actual.is_some()), expected.len(), "{body:?}");
                    if let Some(frame) = actual {
                        let event = frame.into_event(&source, None);
                        assert_eq!(event.id, expected[0].id);
                        assert_eq!(event.event, expected[0].event);
                        assert_eq!(event.retry, expected[0].retry);
                        assert_eq!(event.data(), expected[0].data());
                    }
                }
            }
        }
        for data in [b"data: \xff\n\n".as_slice(), b"event: \xff\ndata: x\n\n"] {
            let source = create_test_event(data.to_vec());
            let frame = SseFrame::parse(data, false)
                .unwrap()
                .into_event(&source, None);
            let expected = SseParser::new().parse(source);
            assert_eq!(frame.event, expected[0].event);
            assert_eq!(frame.data(), expected[0].data());
        }
    }

    #[test]
    fn single_data_line_borrows_and_multiline_data_only_joins_the_payload() {
        let frame = SseFrame::parse(b"id: abc\nevent: update\ndata: payload\n\n", false).unwrap();
        assert!(matches!(frame.data, Cow::Borrowed(b"payload")));
        assert!(matches!(frame.id, Some(Cow::Borrowed("abc"))));
        assert!(matches!(frame.event, Some(Cow::Borrowed("update"))));
        let frame = SseFrame::parse(b"data: first\ndata: second\n\n", false).unwrap();
        assert!(matches!(frame.data, Cow::Owned(_)));
        assert_eq!(frame.data.as_ref(), b"first\nsecond");
    }

    #[test]
    fn bare_json_object_is_data_but_other_fieldless_frames_stay_ignored() {
        let payload = br#"{"choices":[{"delta":{"content":"ok"}}],"usage":{"prompt_tokens":3}}"#;
        let bytes = [b" \t".as_slice(), payload, b"\r\n\r\n"].concat();
        let frame = SseFrame::parse(&bytes, false).unwrap();
        assert!(matches!(frame.data, Cow::Borrowed(_)));
        assert_eq!(frame.data.as_ref(), payload);

        for bytes in [
            b"unknown: value\n\n".as_slice(),
            b"{\"unterminated\":\n\n",
            b"[DONE]\n\n",
        ] {
            assert!(SseFrame::parse(bytes, false).is_none());
        }
    }

    #[test]
    fn test_known_stream_start_bom_preserves_raw_offsets_and_payload() {
        let parser = SseParser::new();
        let marked = create_test_event("\u{feff}data: 中\u{feff}文\n\n".as_bytes().to_vec());
        assert!(parser.parse(marked.clone()).is_empty());
        let events = parser.parse_at_stream_start(marked.clone());
        assert_eq!(events[0].data(), "中\u{feff}文".as_bytes());
        assert_eq!(events[0].data_offset(), 9);
        assert!(std::ptr::eq(events[0].source_event(), marked.as_ref()));
        let double = create_test_event("\u{feff}\u{feff}data: ignored\n\n".as_bytes().to_vec());
        assert!(parser.parse_at_stream_start(double).is_empty());
        let late = create_test_event(
            "data: first\n\n\u{feff}data: ignored\n\n"
                .as_bytes()
                .to_vec(),
        );
        assert_eq!(parser.parse_at_stream_start(late).len(), 1);
    }

    #[test]
    fn test_cr_and_mixed_line_endings_keep_raw_offsets() {
        for ending in ["\n", "\r\n", "\r"] {
            let body = format!(": 中{ending}data: first{ending}{ending}data: 第二{ending}{ending}");
            let parsed = SseParser::new().parse(create_test_event(body.as_bytes().to_vec()));
            assert_eq!(parsed.len(), 2, "{ending:?}");
            assert_eq!(parsed[0].data(), b"first");
            assert_eq!(parsed[1].data(), "第二".as_bytes());
            let legacy = SSEParser::parse_stream(&body);
            assert_eq!(legacy.events.len(), 2, "{ending:?}");
            assert_eq!(legacy.events[1].data, "第二");
            assert_eq!(legacy.consumed_bytes, body.len());
            assert!(legacy.remaining.is_empty());
        }
        let mixed = b"data: first\r\rdata: second\r\n\r\ndata: third\n\n";
        let parsed = SseParser::new().parse(create_test_event(mixed.to_vec()));
        assert_eq!(
            parsed.iter().map(|e| e.data()).collect::<Vec<_>>(),
            vec![
                b"first".as_slice(),
                b"second".as_slice(),
                b"third".as_slice()
            ]
        );
    }

    #[test]
    fn test_crlf_split_and_torn_utf8_tail() {
        let parser = SseParser::new();
        let first = parser.parse(create_test_event(b"data: first\r".to_vec()));
        assert_eq!(first.len(), 1);
        assert_eq!(first[0].data(), b"first");
        let second = parser.parse(create_test_event(b"\n\r\ndata: second\r\n\r\n".to_vec()));
        assert_eq!(second.len(), 1, "split CRLF must not add a phantom event");
        assert_eq!(second[0].data(), b"second");
        let tail = "data: first\r\rdata: 中";
        let legacy = SSEParser::parse_stream(tail);
        assert_eq!(legacy.events.len(), 1);
        assert_eq!(legacy.remaining, "data: 中");
        assert_eq!(legacy.consumed_bytes, "data: first\r\r".len());
        assert!(
            parser
                .parse(create_test_event(b"data: \xe4\xb8".to_vec()))
                .is_empty()
        );
    }

    #[test]
    fn test_parse_simple_sse_event() {
        let parser = SseParser::new();
        let data = b"data: hello world\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 1);

        let evt = &events[0];
        assert_eq!(evt.id, None);
        assert_eq!(evt.event, None);
        assert_eq!(evt.data(), b"hello world");
        assert!(!evt.is_done());
    }

    #[test]
    fn test_parse_sse_with_id_and_event() {
        let parser = SseParser::new();
        let data = b"id: 123\nevent: message\ndata: hello\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 1);

        let evt = &events[0];
        assert_eq!(evt.id, Some("123".to_string()));
        assert_eq!(evt.event, Some("message".to_string()));
        assert_eq!(evt.data(), b"hello");
    }

    #[test]
    fn test_parse_multiple_events() {
        let parser = SseParser::new();
        let data = b"data: first\n\ndata: second\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 2);

        assert_eq!(events[0].data(), b"first");
        assert_eq!(events[1].data(), b"second");
    }

    #[test]
    fn test_parse_offsets_survive_invalid_utf8_bytes() {
        // A TLS record boundary can split a multi-byte character, so a
        // captured buffer may contain invalid UTF-8. Offsets must stay in
        // ORIGINAL buffer coordinates: with the lossy whole-buffer string,
        // each invalid byte expanded into a 3-byte U+FFFD and every later
        // event's data() returned the wrong bytes.
        let parser = SseParser::new();
        let data = b"data: \xff\n\ndata: hi\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 2);
        assert_eq!(events[0].data(), b"\xff");
        assert_eq!(events[1].data(), b"hi");
    }

    #[test]
    fn test_parse_offsets_survive_invalid_utf8_inside_data() {
        // Joining data lines must preserve invalid bytes without lossy expansion.
        let parser = SseParser::new();
        let data = b"event: usage\ndata: {\"a\":1}\xff\ndata: second\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].event.as_deref(), Some("usage"));
        assert_eq!(events[0].data(), b"{\"a\":1}\xff\nsecond");
        assert_eq!(events[0].data_len(), b"{\"a\":1}\xff\nsecond".len());
    }

    #[test]
    fn test_parse_done_marker() {
        let parser = SseParser::new();
        let data = b"event: done\ndata: [DONE]\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 1);

        let evt = &events[0];
        assert!(evt.is_done());
    }

    #[test]
    fn test_parse_multiline_data() {
        let parser = SseParser::new();
        let data = b"data: line1\ndata: line2\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 1);

        let evt = &events[0];
        assert_eq!(evt.data(), b"line1\nline2");
        assert_eq!(evt.data_len(), 11);
    }

    #[test]
    fn multiline_data_preserves_empty_lines_metadata_and_utf8() {
        for ending in ["\n", "\r", "\r\n"] {
            for blank in [false, true] {
                let mut bytes = format!(
                    "id: fixture{ending}event: custom{ending}retry: 500{ending}data: 汉字{ending}data:{ending}data: 🙂{ending}"
                );
                if blank {
                    bytes.push_str(ending);
                }
                let source = create_test_event(bytes.into_bytes());
                let events = SseParser::new().parse(Rc::clone(&source));
                assert_eq!(events.len(), 1);
                assert_eq!(events[0].data(), "汉字\n\n🙂".as_bytes());
                assert_eq!(events[0].id.as_deref(), Some("fixture"));
                assert_eq!(events[0].event.as_deref(), Some("custom"));
                assert_eq!(events[0].retry, Some(500));
                assert_eq!(events[0].source_event().pid, source.pid);
                assert_eq!(events[0].source_event().timestamp_ns, source.timestamp_ns);
                assert!(!std::ptr::eq(events[0].source_event(), source.as_ref()));
            }
        }
    }

    #[test]
    fn test_parse_comment_ignored() {
        let parser = SseParser::new();
        let data = b": this is a comment\ndata: hello\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 1);

        let evt = &events[0];
        assert_eq!(evt.data(), b"hello");
    }

    #[test]
    fn test_parse_retry_field() {
        let parser = SseParser::new();
        let data = b"retry: 5000\ndata: reconnect\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].retry, Some(5000));
    }

    #[test]
    fn test_parse_empty_data() {
        let parser = SseParser::new();
        let data = b"data:\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 1);
    }

    #[test]
    fn test_parse_end_marker() {
        let parser = SseParser::new();
        let data = b"data: [END]\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 1);
        assert!(events[0].is_done());
    }

    #[test]
    fn test_parse_json_body() {
        let parser = SseParser::new();
        let data = b"data: {\"key\":\"value\"}\n\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 1);
        let json = events[0].json_body().unwrap();
        assert_eq!(json["key"], "value");
    }

    #[test]
    fn test_parse_no_terminator() {
        let parser = SseParser::new();
        // Event without double newline at end
        let data = b"data: incomplete\n".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        // Should still emit the event at end
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].data(), b"incomplete");
    }

    #[test]
    fn test_parse_torn_trailing_line_no_event() {
        // One SSL_read can split the stream mid-line. A final segment without
        // a terminating newline is a torn prefix of a line (e.g. partial
        // JSON), not a complete event: dispatching it loses the remainder,
        // which arrives in the next buffer as an unrecognizable fragment.
        // The legacy SSEParser returns such a tail in `remaining` instead.
        let parser = SseParser::new();
        let data = b"data: {\"a\":1".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert!(
            events.is_empty(),
            "torn trailing line must not be emitted as an event, got {} event(s)",
            events.len()
        );
    }

    #[test]
    fn test_parse_complete_event_then_torn_tail() {
        // Only the blank-line-terminated event is complete; the torn tail
        // must not become a second partial event.
        let parser = SseParser::new();
        let data = b"data: complete\n\ndata: {\"a\":1".to_vec();
        let event = create_test_event(data);

        let events = parser.parse(event);
        assert_eq!(events.len(), 1, "only the complete event may be emitted");
        assert_eq!(events[0].data(), b"complete");
    }

    #[test]
    fn test_parse_synthetic_done_marker() {
        let event = create_test_event(b"dummy".to_vec());
        let done = ParsedSseEvent::new_done_marker(event);
        assert!(done.is_done());
        assert_eq!(done.data_len(), 0);
    }

    #[test]
    fn test_body_str() {
        let parser = SseParser::new();
        let data = b"data: text content\n\n".to_vec();
        let event = create_test_event(data);
        let events = parser.parse(event);
        assert_eq!(events[0].body_str(), "text content");
    }

    // Legacy SSEParser tests
    #[test]
    fn test_legacy_initial_bom_only_once_with_raw_offsets() {
        let buffer = "\u{feff}data: 中\n\ndata: 尾";
        let result = SSEParser::parse_stream(buffer);
        assert_eq!(result.events.len(), 1);
        assert_eq!(result.events[0].data, "中");
        assert_eq!(result.consumed_bytes, "\u{feff}data: 中\n\n".len());
        assert_eq!(result.remaining, "data: 尾");
        assert!(
            SSEParser::parse_stream("\u{feff}\u{feff}data: ignored\n\n")
                .events
                .is_empty()
        );
        let result = SSEParser::parse_stream(
            "data: first\n\n\u{feff}data: ignored\n\ndata: \u{feff}payload\n\n",
        );
        assert_eq!(result.events.len(), 2);
        assert_eq!(result.events[1].data, "\u{feff}payload");
    }

    #[test]
    fn test_legacy_parse_stream_single_event() {
        let result = SSEParser::parse_stream("data: hello\n\n");
        assert_eq!(result.len(), 1);
        assert_eq!(result.events[0].data, "hello");
        assert!(result.remaining.is_empty());
    }

    #[test]
    fn test_legacy_parse_stream_multiple_events() {
        let result = SSEParser::parse_stream("data: first\n\ndata: second\n\n");
        assert_eq!(result.len(), 2);
        assert_eq!(result.events[0].data, "first");
        assert_eq!(result.events[1].data, "second");
    }

    #[test]
    fn test_legacy_parse_stream_with_id_event_retry() {
        let result =
            SSEParser::parse_stream("id: 42\nevent: update\nretry: 1000\ndata: payload\n\n");
        assert_eq!(result.len(), 1);
        let evt = &result.events[0];
        assert_eq!(evt.id, Some("42".to_string()));
        assert_eq!(evt.event, Some("update".to_string()));
        assert_eq!(evt.retry, Some(1000));
        assert_eq!(evt.data, "payload");
    }

    #[test]
    fn test_legacy_parse_stream_multiline_data() {
        let result = SSEParser::parse_stream("data: line1\ndata: line2\ndata: line3\n\n");
        assert_eq!(result.len(), 1);
        assert_eq!(result.events[0].data, "line1\nline2\nline3");
    }

    #[test]
    fn test_legacy_parse_stream_comment_ignored() {
        let result = SSEParser::parse_stream(": comment\ndata: value\n\n");
        assert_eq!(result.len(), 1);
        assert_eq!(result.events[0].data, "value");
    }

    #[test]
    fn test_legacy_parse_stream_incomplete() {
        let result = SSEParser::parse_stream("data: partial");
        // No double newline means no complete event
        assert_eq!(result.len(), 0);
    }

    #[test]
    fn test_legacy_parse_stream_crlf_multibyte_tail() {
        // CRLF lines must be counted by their full byte length. The old
        // `line.len() + 1` accounting dropped the `\r`, so the remaining
        // slice started one byte early per CRLF line and landed inside the
        // final multi-byte character ("中" at bytes 19..22 -> byte 21).
        let buffer = "data:a\r\ndata:中中中";
        let result = SSEParser::parse_stream(buffer);
        assert_eq!(result.len(), 0);
        assert_eq!(result.remaining, buffer);
        assert_eq!(result.consumed_bytes, 0);
    }

    #[test]
    fn test_legacy_parse_stream_crlf_consumed_bytes() {
        let buffer = "data: one\r\n\r\ndata: partial";
        let result = SSEParser::parse_stream(buffer);
        assert_eq!(result.len(), 1);
        assert_eq!(result.events[0].data, "one");
        assert_eq!(result.remaining, "data: partial");
        assert_eq!(result.consumed_bytes, "data: one\r\n\r\n".len());
    }

    #[test]
    fn test_legacy_parse_stream_trailing_partial_line_returned() {
        // Complete fields must survive along with the unterminated line.
        let result = SSEParser::parse_stream("data: a\ndata: b");
        assert_eq!(result.len(), 0);
        assert_eq!(result.remaining, "data: a\ndata: b");
        assert_eq!(result.consumed_bytes, 0);
    }

    #[test]
    fn legacy_replays_whole_unfinished_frames() {
        for ending in ["\n", "\r", "\r\n"] {
            let frame = format!(
                "id: 42{ending}event: update{ending}data: 中{ending}data: tail{ending}{ending}"
            );
            // Every split, including between CR and LF, must reconstruct one
            // complete payload without losing fields or emitting twice.
            for split in 0..=frame.len() {
                if !frame.is_char_boundary(split) {
                    continue;
                }
                let first = SSEParser::parse_stream(&frame[..split]);
                let rest = format!("{}{}", first.remaining, &frame[split..]);
                let second = SSEParser::parse_stream(&rest);
                let events: Vec<_> = first.events.iter().chain(&second.events).collect();
                assert_eq!(events.len(), 1, "{ending:?}, split={split}");
                assert_eq!(events[0].id.as_deref(), Some("42"));
                assert_eq!(events[0].event.as_deref(), Some("update"));
                assert_eq!(events[0].data, "中\ntail");
            }
        }
    }

    #[test]
    fn test_legacy_sse_event_is_keepalive() {
        let evt = SSEEvent::new("");
        assert!(evt.is_keepalive());
        let evt = SSEEvent::new("data");
        assert!(!evt.is_keepalive());
    }

    #[test]
    fn test_legacy_sse_event_to_sse_string() {
        let mut evt = SSEEvent::new("hello world");
        evt.id = Some("1".to_string());
        evt.event = Some("message".to_string());
        let s = evt.to_sse_string();
        assert!(s.contains("id:1\n"));
        assert!(s.contains("event:message\n"));
        assert!(s.contains("data:hello world\n"));
        assert!(s.ends_with("\n"));
    }

    #[test]
    fn test_sse_events_container() {
        let mut container = SSEEvents::new();
        assert!(container.is_empty());
        assert_eq!(container.len(), 0);
        container.events.push(SSEEvent::new("test"));
        assert!(!container.is_empty());
        assert_eq!(container.len(), 1);
        let taken = container.take_events();
        assert_eq!(taken.len(), 1);
        assert!(container.is_empty());
    }
}
