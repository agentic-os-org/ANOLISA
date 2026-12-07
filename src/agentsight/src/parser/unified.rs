//! Unified Parser - high-level entry point for protocol parsing
//
//! This module provides a unified interface for parsing SSL events and process events.
//! It combines HTTP Parser, SSE Parser, and ProcTrace Parser, but does NOT include aggregation logic.
//
//! For aggregation, use:
//! - `HttpConnectionAggregator` for HTTP/SSE events
//! - `ProcessEventAggregator` for process events

use super::{ParseResult, ParsedMessage};
use crate::event::Event;
use crate::parser::http::{HttpParser, ParsedHttpMessage};
use crate::parser::http2::{Http2Parser, Http2TrackingState};
use crate::parser::proctrace::ProcTraceParser;
use crate::parser::sse::{ParsedSseEvent, SseParser};
use crate::probes::proctrace::VariableEvent;
use crate::probes::sslsniff::SslEvent;
use crate::runtime_metrics::StageTimer;
use std::rc::Rc;

/// Unified parser for SSL and process events
///
/// This parser provides a unified entry point for parsing but does NOT
/// aggregate or correlate messages. Use aggregators for that.
pub struct Parser {
    http_parser: HttpParser,
    http2_parser: Http2Parser,
    sse_parser: SseParser,
}

impl Default for Parser {
    fn default() -> Self {
        Self::new()
    }
}

impl Parser {
    /// Create new parser
    pub fn new() -> Self {
        Parser {
            http_parser: HttpParser::new(),
            http2_parser: Http2Parser::new(),
            sse_parser: SseParser::new(),
        }
    }

    /// Create a new parser with a custom HTTP/1 header cap.
    ///
    /// Threads `AgentsightConfig::max_headers` into the HTTP/1 parser; the
    /// other sub-parsers keep their defaults.
    pub fn with_max_headers(max_headers: usize) -> Self {
        Parser {
            http_parser: HttpParser::with_max_headers(max_headers),
            http2_parser: Http2Parser::new(),
            sse_parser: SseParser::new(),
        }
    }

    /// Parse SSL event into messages
    //
    /// Returns parsed HTTP Request/Response or SSE Events.
    /// Does NOT aggregate or correlate - use `HttpConnectionAggregator` for that.
    pub fn parse_ssl_event(&self, ssl_event: Rc<SslEvent>) -> ParseResult {
        log::debug!("parse_ssl_event: length={}", ssl_event.buf_size());

        let _comm = ssl_event.comm.trim_end_matches('\0');

        // A mid-frame continuation can start with arbitrary bytes. At a clean
        // frame boundary, a recognizable HTTP/1 start can signal SSL* reuse.
        let h2_state = self.http2_parser.tracking_state(&ssl_event);
        let is_http = ssl_event.is_http();
        if h2_state == Http2TrackingState::MidFrame
            || (h2_state == Http2TrackingState::FrameBoundary && !is_http)
        {
            let frames = self.http2_parser.parse(ssl_event);
            // The HTTP/2 parser already owns this tracked connection even before a frame is ready.
            let messages = if frames.is_empty() {
                Vec::new()
            } else {
                vec![ParsedMessage::Http2Frames(frames)]
            };
            return ParseResult { messages };
        }

        // 1. HTTP/1.x detection (text-based protocols)
        if is_http {
            if h2_state == Http2TrackingState::FrameBoundary {
                self.http2_parser.clear_tracking(&ssl_event);
            }
            match self.http_parser.parse(ssl_event.clone()) {
                Ok(msg) => {
                    let message = match msg {
                        ParsedHttpMessage::Request(req) => ParsedMessage::Request(req),
                        ParsedHttpMessage::Response(resp) => ParsedMessage::Response(resp),
                    };
                    return ParseResult {
                        messages: vec![message],
                    };
                }
                Err(e) => {
                    log::debug!("Failed to parse HTTP/1.x event: {e}");
                }
            }
        }

        // 2. HTTP/2 detection on untracked connections (binary frame protocol).
        // Fall through when no frames are decoded so non-HTTP/2 binary payloads
        // that match the frame heuristic (e.g. large gzip reads) are not dropped
        // and do not leave false FrameBoundary tracking behind for later reads.
        if ssl_event.is_http2() {
            let frames = self.http2_parser.parse(ssl_event.clone());
            if !frames.is_empty() {
                return ParseResult {
                    messages: vec![ParsedMessage::Http2Frames(frames)],
                };
            }
            if !ssl_event.is_http2_preface() {
                self.http2_parser.clear_tracking(&ssl_event);
            }
        }

        // 2.5. Detect HTTP chunked transfer encoding end marker "0\r\n\r\n".
        // This signals end of a chunked SSE stream (e.g., OpenAI Responses API).
        // The terminator is often appended to the end of the last SSE data
        // chunk rather than arriving as a standalone 5-byte read, so we check
        // whether the buffer ends with (or equals) `0\r\n\r\n`.
        //
        // When found, strip the terminator bytes, parse any remaining SSE data
        // from the prefix, and synthesize a [DONE] event so the aggregator can
        // complete the stream.
        {
            let buf_size = ssl_event.buf_size() as usize;
            let buf = &ssl_event.buf[..buf_size];
            const TERMINATOR: &[u8] = b"0\r\n\r\n";

            // The terminator belongs to the read direction only. A chunked
            // *request* body's final write also ends with `0\r\n\r\n`; cutting
            // it here and synthesizing a done event made the aggregator (still
            // in RequestBodyPending, which drops SSE events) lose those bytes,
            // so the request body was captured truncated and
            // `chunked_stream_complete` never fired. Write-direction buffers
            // must flow through as RawData so the framing completes.
            //
            // It is also a line of the chunked framing, so it can only start at
            // a line boundary: what precedes it — the previous chunk's CRLF, or
            // the SSE event's own newline when the terminator was appended to
            // the last data chunk — must end with a newline. Without that guard
            // a last data line that merely *ends* in `0`
            // (`data: 10\r\n\r\ndata: 20\r\n\r\n`) was read as the terminator:
            // the `0` was cut out of the payload, a synthetic done marker ended
            // the stream, and every later event on that connection was
            // discarded. A standalone 5-byte read keeps being detected; it has
            // no preceding byte to inspect.
            let terminator_pos = if ssl_event.rw == 0
                && buf.len() >= TERMINATOR.len()
                && buf.ends_with(TERMINATOR)
                && (buf.len() == TERMINATOR.len() || buf[buf.len() - TERMINATOR.len() - 1] == b'\n')
            {
                Some(buf.len() - TERMINATOR.len())
            } else {
                None
            };

            if let Some(prefix_len) = terminator_pos {
                let prefix = &buf[..prefix_len];
                let mut messages = Vec::new();

                // Parse SSE events from the data before the terminator
                if !prefix.is_empty() {
                    let trimmed = SslEvent {
                        source: ssl_event.source,
                        timestamp_ns: ssl_event.timestamp_ns,
                        delta_ns: ssl_event.delta_ns,
                        pid: ssl_event.pid,
                        tid: ssl_event.tid,
                        uid: ssl_event.uid,
                        len: prefix_len as u32,
                        rw: ssl_event.rw,
                        comm: ssl_event.comm.clone(),
                        buf: ssl_event.buf[..prefix_len].to_vec(),
                        is_handshake: ssl_event.is_handshake,
                        ssl_ptr: ssl_event.ssl_ptr,
                    };
                    let trimmed = Rc::new(trimmed);
                    let prefix_events = self.sse_parser.parse(Rc::clone(&trimmed));
                    if prefix_events.is_empty() {
                        // Not SSE text: for a compressed body these are the
                        // last compressed bytes, which only the aggregator's
                        // compressed-buffer state can decode. Dropping them
                        // truncated the frame, so `dechunk_body` +
                        // `decompress_body` failed and the whole response
                        // decoded to zero events. Forward them as a body
                        // continuation instead.
                        messages.push(ParsedMessage::RawData(Rc::clone(&trimmed)));
                    } else {
                        for ev in prefix_events {
                            messages.push(ParsedMessage::SseEvent(ev));
                        }
                    }
                }

                // Always append a synthetic done marker
                messages.push(ParsedMessage::SseEvent(ParsedSseEvent::new_done_marker(
                    Rc::clone(&ssl_event),
                )));

                return ParseResult { messages };
            }
        }

        // 3. Write-direction data that failed all protocol detection → RawData
        // This is likely a body continuation for an in-progress HTTP/1.1 request
        if ssl_event.rw == 1 {
            log::debug!(
                "parse_ssl_event: unrecognized write-direction data (len={}), emitting RawData",
                ssl_event.buf_size()
            );
            return ParseResult {
                messages: vec![ParsedMessage::RawData(ssl_event)],
            };
        }

        // 4. Fallback: SSE data (read-direction only)
        let sse_events = self.sse_parser.parse(ssl_event.clone());
        if sse_events.is_empty() {
            // No SSE events could be parsed from this read-direction chunk.
            // This happens when the SSE stream is compressed (gzip/zstd/br):
            // the bytes are not text and yield no `data:`/`event:` lines.
            // Forward the raw event so the aggregator — which knows the
            // connection's Content-Encoding — can buffer and later decompress
            // it. For non-SSE connections the aggregator simply ignores it.
            return ParseResult {
                messages: vec![ParsedMessage::RawData(ssl_event)],
            };
        }
        let messages = sse_events
            .into_iter()
            .map(ParsedMessage::SseEvent)
            .collect();
        ParseResult { messages }
    }

    /// Parse process event into messages
    ///
    /// Returns parsed process event (Exec/Stdout/Exit).
    /// Does NOT aggregate - use `ProcessEventAggregator` for that.
    pub fn parse_proc_event(&self, event: &VariableEvent) -> ParseResult {
        match ProcTraceParser::parse_variable(event) {
            Some(parsed) => ParseResult {
                messages: vec![ParsedMessage::ProcEvent(parsed)],
            },
            None => ParseResult {
                messages: Vec::new(),
            },
        }
    }

    /// Parse unified Event
    pub fn parse_event(&self, event: Event) -> ParseResult {
        let timer = StageTimer::start("parser");
        log::trace!("Parsing event({:?})", event.event_type());
        let result = match event {
            Event::Ssl(ssl_event) => self.parse_ssl_event(Rc::new(ssl_event)),
            Event::Proc(proc_event) => self.parse_proc_event(&proc_event),
            Event::ProcMon(_) => ParseResult {
                messages: Vec::new(),
            },
            Event::FileWatch(_) => ParseResult {
                messages: Vec::new(),
            },
            Event::FileWrite(_) => ParseResult {
                messages: Vec::new(),
            },
            Event::UdpDns(_) => ParseResult {
                messages: Vec::new(),
            },
        };
        timer.record_outputs(result.messages.len());
        result
    }

    /// Get reference to HTTP parser
    pub fn http_parser(&self) -> &HttpParser {
        &self.http_parser
    }

    /// Get reference to SSE parser
    pub fn sse_parser(&self) -> &SseParser {
        &self.sse_parser
    }

    /// Get reference to HTTP/2 parser
    pub fn http2_parser(&self) -> &Http2Parser {
        &self.http2_parser
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_ssl_event_with_rw(data: Vec<u8>, rw: i32) -> Rc<SslEvent> {
        let len = data.len();
        Rc::new(SslEvent {
            source: 0,
            timestamp_ns: 0,
            delta_ns: 0,
            pid: 1,
            tid: 1,
            uid: 0,
            len: len as u32,
            rw,
            comm: String::new(),
            buf: data,
            is_handshake: false,
            ssl_ptr: 0x1000,
        })
    }

    fn make_ssl_event(data: Vec<u8>) -> Rc<SslEvent> {
        make_ssl_event_with_rw(data, 0)
    }

    #[test]
    fn test_chunked_terminator_standalone() {
        let parser = Parser::new();
        let event = make_ssl_event(b"0\r\n\r\n".to_vec());
        let result = parser.parse_ssl_event(event);
        assert_eq!(result.messages.len(), 1);
        assert!(matches!(
            result.messages[0],
            ParsedMessage::SseEvent(ref e) if e.is_done()
        ));
    }

    /// `AgentsightConfig::max_headers` must reach the HTTP/1 parser through
    /// `Parser::with_max_headers`. With the default cap (64), a response
    /// carrying 100 headers is rejected by `httparse` and falls through to the
    /// raw-data path; a raised cap parses it as a proper response.
    #[test]
    fn parser_with_max_headers_parses_wide_header_messages() {
        let count = 100;
        let mut data = String::from("HTTP/1.1 200 OK\r\n");
        for i in 0..count {
            data.push_str(&format!("X-Header-{i}: v{i}\r\n"));
        }
        data.push_str("\r\n");

        let default_result =
            Parser::new().parse_ssl_event(make_ssl_event(data.clone().into_bytes()));
        assert!(
            matches!(
                default_result.messages.as_slice(),
                [ParsedMessage::RawData(_)]
            ),
            "100 headers exceed the default 64 cap, so the message must fall to \
             RawData, got {:?}",
            default_result.messages
        );

        let raised =
            Parser::with_max_headers(128).parse_ssl_event(make_ssl_event(data.into_bytes()));
        assert!(
            matches!(
                raised.messages.as_slice(),
                [ParsedMessage::Response(r)] if r.headers.len() == count
            ),
            "a raised cap must parse the message as a response retaining all \
             {count} headers, got {:?}",
            raised.messages
        );
    }

    #[test]
    fn test_chunked_terminator_appended_to_sse_data() {
        let parser = Parser::new();
        let data = b"data: {\"type\":\"response.output_text.delta\"}\n\n0\r\n\r\n".to_vec();
        let event = make_ssl_event(data);
        let result = parser.parse_ssl_event(event);
        // Should produce: 1 SSE event from the data + 1 done marker
        assert_eq!(result.messages.len(), 2);
        assert!(matches!(
            result.messages[0],
            ParsedMessage::SseEvent(ref e) if !e.is_done()
        ));
        assert!(matches!(
            result.messages[1],
            ParsedMessage::SseEvent(ref e) if e.is_done()
        ));
    }

    /// The terminator is a line of the chunked framing, so it can only start
    /// at a line boundary. A last data line that merely *ends* in `0` —
    /// `data: 10\r\n\r\ndata: 20\r\n\r\n` — was read as one: the trailing `0`
    /// was cut out of the payload, a synthetic done marker terminated the
    /// stream, and every later event on the connection was discarded.
    #[test]
    fn test_data_line_ending_in_zero_is_not_a_terminator() {
        let parser = Parser::new();
        let event = make_ssl_event(b"data: 10\r\n\r\ndata: 20\r\n\r\n".to_vec());
        let result = parser.parse_ssl_event(event);

        let datas: Vec<&[u8]> = result
            .messages
            .iter()
            .filter_map(|m| match m {
                ParsedMessage::SseEvent(e) if !e.is_done() => Some(e.data()),
                _ => None,
            })
            .collect();
        assert_eq!(
            datas,
            vec![b"10".as_slice(), b"20".as_slice()],
            "the trailing zero belongs to the payload, not to the framing"
        );
        assert!(
            !result
                .messages
                .iter()
                .any(|m| matches!(m, ParsedMessage::SseEvent(e) if e.is_done())),
            "no chunked terminator arrived, so no done marker may be synthesized"
        );
    }

    /// A real terminator is still detected when it follows the last chunk's
    /// CRLF (or arrives as a standalone read).
    #[test]
    fn test_terminator_after_a_line_break_is_still_detected() {
        let parser = Parser::new();
        let event = make_ssl_event(b"data: 20\r\n\r\n\r\n0\r\n\r\n".to_vec());
        let result = parser.parse_ssl_event(event);

        assert_eq!(result.messages.len(), 2);
        assert!(matches!(
            result.messages[0],
            ParsedMessage::SseEvent(ref e) if !e.is_done()
        ));
        assert!(matches!(
            result.messages[1],
            ParsedMessage::SseEvent(ref e) if e.is_done()
        ));
    }

    #[test]
    fn test_no_chunked_terminator_normal_sse() {
        let parser = Parser::new();
        let data = b"data: hello\n\n".to_vec();
        let event = make_ssl_event(data);
        let result = parser.parse_ssl_event(event);
        assert_eq!(result.messages.len(), 1);
        assert!(matches!(
            result.messages[0],
            ParsedMessage::SseEvent(ref e) if !e.is_done()
        ));
    }

    /// `0\r\n\r\n` is a chunked-SSE terminator only on the read direction. On
    /// the write direction it is the final zero-size chunk of a chunked
    /// request body: cutting it here and synthesizing a done marker made the
    /// aggregator (in RequestBodyPending, where SSE events are dropped) lose
    /// those bytes, so the request body was captured truncated and
    /// `chunked_stream_complete` never fired.
    #[test]
    fn test_write_direction_terminator_stays_raw_data() {
        let parser = Parser::new();
        let data = b"a\r\n{\"x\":1}\r\n0\r\n\r\n".to_vec();
        // rw == 1 is the write direction (see `parse_ssl_event` step 3).
        let event = make_ssl_event_with_rw(data.clone(), 1);
        let result = parser.parse_ssl_event(event);

        assert_eq!(result.messages.len(), 1);
        match &result.messages[0] {
            ParsedMessage::RawData(raw) => assert_eq!(
                &raw.buf[..raw.buf_size() as usize],
                data.as_slice(),
                "write-direction buffer must reach the aggregator intact"
            ),
            other => panic!("write-direction buffer must be emitted as RawData, got {other:?}"),
        }
    }

    /// Raw HTTP/2 frame: 3-byte length, type, flags, 4-byte stream id, payload.
    fn h2_frame(frame_type: u8, flags: u8, stream_id: u32, payload: &[u8]) -> Vec<u8> {
        let len = payload.len();
        let mut buf = vec![
            ((len >> 16) & 0xFF) as u8,
            ((len >> 8) & 0xFF) as u8,
            (len & 0xFF) as u8,
            frame_type,
            flags,
            ((stream_id >> 24) & 0x7F) as u8,
            ((stream_id >> 16) & 0xFF) as u8,
            ((stream_id >> 8) & 0xFF) as u8,
            (stream_id & 0xFF) as u8,
        ];
        buf.extend_from_slice(payload);
        buf
    }

    #[test]
    fn test_split_http2_frame_continuation_is_routed_by_state() {
        let parser = Parser::new();
        let payload = br#"{"model":"gpt-4","messages":[{"role":"user"}]}"#;
        let data = h2_frame(0, 0x01, 3, payload);
        let split = 9 + payload.len() / 2;

        // The first read carries a complete SETTINGS frame (so the stateless
        // frame detection succeeds) followed by a truncated DATA frame.
        let mut first = h2_frame(4, 0x00, 0, &[]);
        first.extend_from_slice(&data[..split]);
        let first = parser.parse_ssl_event(make_ssl_event(first));
        assert!(
            matches!(
                first.messages.as_slice(),
                [ParsedMessage::Http2Frames(frames)] if frames.len() == 1 && frames[0].is_settings()
            ),
            "first read must emit only the complete SETTINGS frame, got {:?}",
            first.messages
        );

        // The continuation starts inside the DATA payload; without state
        // routing it would not reach the HTTP/2 parser at all.
        let second = parser.parse_ssl_event(make_ssl_event(data[split..].to_vec()));
        let [ParsedMessage::Http2Frames(frames)] = second.messages.as_slice() else {
            panic!(
                "continuation must be routed to the HTTP/2 parser, got {:?}",
                second.messages
            );
        };
        assert_eq!(frames.len(), 1);
        assert!(frames[0].is_data());
        assert_eq!(frames[0].stream_id, 3);
        assert_eq!(frames[0].payload(), payload);
    }

    #[test]
    fn test_reused_ssl_ptr_from_http2_to_http1_is_not_hijacked() {
        let parser = Parser::new();
        // 1. Prior HTTP/2 connection on (pid=1234, ssl_ptr=0x1000, rw=1) ends on a frame boundary.
        let h2 = h2_frame(4, 0x00, 0, &[]);
        let h2_res = parser.parse_ssl_event(make_ssl_event_with_rw(h2, 1));
        assert!(matches!(
            h2_res.messages.as_slice(),
            [ParsedMessage::Http2Frames(_)]
        ));

        // 2. Reused ssl_ptr starts an HTTP/1.1 POST request whose first 4 bytes ("POST")
        //    look like a 5,263,187-byte (0x504f53) HTTP/2 frame length if misrouted.
        let header = b"POST /v1/chat/completions HTTP/1.1\r\nHost: api.example.com\r\nContent-Length: 5263200\r\n\r\n";
        let req_res = parser.parse_ssl_event(make_ssl_event_with_rw(header.to_vec(), 1));
        assert!(matches!(
            req_res.messages.as_slice(),
            [ParsedMessage::Request(_)]
        ));

        // 3. Subsequent HTTP/1.1 RawData body reaching > 5,263,196 cumulative bytes and ending
        //    with bytes matching an HTTP/2 DATA frame header must remain RawData, not Http2Frames.
        let mut body = vec![b'a'; 5_263_196 - header.len()];
        body.extend_from_slice(&h2_frame(0, 0x01, 1, b"test"));
        let body_res = parser.parse_ssl_event(make_ssl_event_with_rw(body, 1));
        assert!(
            matches!(body_res.messages.as_slice(), [ParsedMessage::RawData(_)]),
            "reused HTTP/1.1 connection must not be hijacked as HTTP/2, got {:?}",
            body_res.messages
        );
    }

    #[test]
    fn test_split_http2_frame_payload_with_http1_prefix_stays_http2() {
        let parser = Parser::new();
        let mut payload = b"POST /v1/chat/completions HTTP/1.1\r\n\r\n".to_vec();
        payload.extend_from_slice(b"{\"ok\":true}");
        let frame = h2_frame(0, 0x01, 5, &payload);
        // Split right before "POST ..." inside the HTTP/2 DATA payload, after an initial SETTINGS frame.
        let split = 9;
        let mut first_buf = h2_frame(4, 0x00, 0, &[]);
        first_buf.extend_from_slice(&frame[..split]);
        let first = parser.parse_ssl_event(make_ssl_event_with_rw(first_buf, 1));
        assert!(matches!(
            first.messages.as_slice(),
            [ParsedMessage::Http2Frames(frames)] if frames.len() == 1 && frames[0].is_settings()
        ));

        let second = parser.parse_ssl_event(make_ssl_event_with_rw(frame[split..].to_vec(), 1));
        let [ParsedMessage::Http2Frames(frames)] = second.messages.as_slice() else {
            panic!(
                "mid-frame HTTP/2 payload starting with POST must stay HTTP/2, got {:?}",
                second.messages
            );
        };
        assert_eq!(frames.len(), 1);
        assert_eq!(frames[0].payload(), payload.as_slice());
    }
}
