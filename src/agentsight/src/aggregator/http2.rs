//! HTTP/2 Stream Aggregator - correlates HTTP/2 request/response frames by stream ID
//!
//! This module implements aggregation logic for HTTP/2 frames, grouping frames
//! by their stream_id and correlating request (client->server) with response (server->client)
//! to form complete HTTP/2 request/response pairs.

#[cfg(test)]
mod pressure_tests;
#[path = "http2/retention.rs"]
mod retention;
#[path = "http2/sse.rs"]
mod sse;

use crate::aggregator::http::{ConnectionId, ConnectionMetrics, event_has_meaningful_output};
use crate::aggregator::result::AggregatedResult;
use crate::chrome_trace::{ChromeTraceEvent, ToChromeTraceEvent, ns_to_us};
use crate::config::DEFAULT_CONNECTION_CAPACITY;
use crate::parser::http2::{Http2FrameType, ParsedHttp2Frame};
use crate::parser::sse::SSEParser;
use hpack::Decoder;
use lru::LruCache;
use std::collections::HashMap;
use std::num::NonZeroUsize;
use std::time::{Duration, Instant};

const MAX_CONTINUATION_BUFFER: usize = 65536;

/// Hard cap on the HPACK dynamic-table size this probe will retain.
///
/// `SETTINGS_HEADER_TABLE_SIZE` is peer-controlled and used to be forwarded
/// to the decoder verbatim, so a hostile TLS peer of any monitored process
/// could advertise `u32::MAX` (a 4 GiB table) and then retain ~1x of
/// whatever literal-with-indexing bytes it sent, per connection, until the
/// connection left the `hpack_states` LRU (which is bounded by connection
/// count, not bytes). The default is 4096 octets (RFC 7541 §4.2) and major
/// browsers and servers negotiate at most a 64 KiB table, so 64 KiB is the
/// ceiling real traffic can ask for without already misbehaving. This
/// mirrors the decompression-bomb cap in `utils::decompress.rs` (32 MiB):
/// both bound hostile input that could otherwise OOM the one privileged
/// observer every monitored process depends on.
const HPACK_TABLE_SIZE_CAP: usize = 64 * 1024;

/// Dynamic-table size a fresh decoder starts with (RFC 7541 §4.2 default
/// for `SETTINGS_HEADER_TABLE_SIZE`); also the effective cap for a
/// connection before it has seen any SETTINGS.
const HPACK_DEFAULT_TABLE_SIZE: usize = 4096;

/// Hard cap on the decoded bytes one HPACK header block may contribute.
///
/// The decoded list — not the wire fragment — is what `decode_header_block`
/// retains per stream, and the two are only loosely related: a one-byte
/// indexed field line emits the full dynamic-table entry it references, so a
/// block of repeated references amplifies its own size by up to the per-entry
/// table cap (a 64 KiB CONTINUATION-capped fragment of references to a ~4 KiB
/// entry decodes to ~256 MiB, and a split HEADERS frame can carry up to the
/// parser's 8 MiB reassembly cap). Real header blocks decode to a few KiB —
/// this budget is 4x the reassembled fragment cap — so keeping only the
/// prefix that fits bounds the bomb while leaving every observable header of
/// legitimate traffic in place, the same degrade-instead-of-drop discipline
/// the table cap above uses.
const MAX_DECODED_HEADER_BLOCK_BYTES: usize = 256 * 1024;

/// Default per-stream payload cap (8 MiB), mirroring the HTTP/1 connection cap.
const DEFAULT_MAX_STREAM_BYTES: usize = 8 * 1024 * 1024;

/// Default idle timeout for partially aggregated streams (60 s).
const DEFAULT_STREAM_IDLE_TIMEOUT: Duration = Duration::from_secs(60);

/// Per-connection HPACK decoder state (one decoder per direction)
struct HpackConnectionState {
    req_decoder: Decoder<'static>,
    resp_decoder: Decoder<'static>,
    /// Effective (clamped) dynamic-table byte cap per direction, as last
    /// set by SETTINGS. An in-block dynamic-table size update cannot raise
    /// retention past this: the decoder is re-clamped after every block.
    req_table_cap: usize,
    resp_table_cap: usize,
    /// Estimated dynamic-table bytes retained per direction. The hpack 0.3
    /// decoder exposes no size accessor, so this is an upper-bound
    /// estimate: a decoded block can retain at most the HPACK accounting
    /// size of its headers (`name + value + 32` each), and the running sum
    /// is clamped to the cap because the decoder evicts FIFO to stay under
    /// it. Exact while nothing is evicted; converges to the cap under a
    /// flood, which is the bound the cap guarantees.
    req_table_bytes: usize,
    resp_table_bytes: usize,
}

impl HpackConnectionState {
    fn new() -> Self {
        HpackConnectionState {
            req_decoder: Decoder::new(),
            resp_decoder: Decoder::new(),
            req_table_cap: HPACK_DEFAULT_TABLE_SIZE,
            resp_table_cap: HPACK_DEFAULT_TABLE_SIZE,
            req_table_bytes: 0,
            resp_table_bytes: 0,
        }
    }

    /// Estimated dynamic-table bytes retained by both directions.
    fn table_bytes(&self) -> usize {
        self.req_table_bytes.saturating_add(self.resp_table_bytes)
    }
}

impl std::fmt::Debug for HpackConnectionState {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("HpackConnectionState")
            .finish_non_exhaustive()
    }
}

/// Strip the PADDED framing from a DATA frame payload (RFC 7540 §6.1).
///
/// A padded DATA frame carries a one-byte pad length followed by the body and
/// that many padding bytes; both belong to the framing, not to the body. The
/// HEADERS side already strips its framing (the frame exposes the
/// header_block_fragment accessor), and DATA
/// frames have no PRIORITY field, so only the padding applies here.
fn strip_data_padding(payload: &[u8], flags: u8) -> &[u8] {
    if flags & 0x08 == 0 {
        return payload;
    }
    let Some((&pad_length, body)) = payload.split_first() else {
        return &[];
    };
    let pad_length = pad_length as usize;
    if pad_length >= body.len() {
        return &[];
    }
    &body[..body.len() - pad_length]
}

/// Buffer for reassembling CONTINUATION frames
#[derive(Debug, Clone)]
struct ContinuationBuffer {
    data: Vec<u8>,
    direction: StreamDirection,
}

/// Stream identifier within an HTTP/2 connection
#[derive(Debug, Clone, Copy, Hash, Eq, PartialEq)]
pub struct StreamId {
    pub connection_id: ConnectionId,
    pub stream_id: u32,
}

impl StreamId {
    /// Create a new StreamId from connection and stream
    pub fn new(connection_id: ConnectionId, stream_id: u32) -> Self {
        StreamId {
            connection_id,
            stream_id,
        }
    }
}

/// Direction of the frame (request or response)
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StreamDirection {
    /// Client -> Server (request direction, rw=1 for SSL_write)
    Request,
    /// Server -> Client (response direction, rw=0 for SSL_read)
    Response,
}

impl StreamDirection {
    /// Determine direction from SslEvent rw field
    pub fn from_rw(rw: i32) -> Self {
        if rw == 1 {
            StreamDirection::Request
        } else {
            StreamDirection::Response
        }
    }
}

/// State of an HTTP/2 stream during aggregation
#[derive(Debug, Clone)]
pub enum Http2StreamState {
    /// Waiting for request data (HEADERS or DATA frames)
    WaitingRequestData {
        request_headers: Option<ParsedHttp2Frame>,
        request_data_frames: Vec<ParsedHttp2Frame>,
    },
    /// Request complete, waiting for response
    RequestComplete {
        request_headers: Option<ParsedHttp2Frame>,
        request_data_frames: Vec<ParsedHttp2Frame>,
    },
    /// Receiving response data
    ReceivingResponse {
        request_headers: Option<ParsedHttp2Frame>,
        request_data_frames: Vec<ParsedHttp2Frame>,
        response_headers: Option<ParsedHttp2Frame>,
        response_data_frames: Vec<ParsedHttp2Frame>,
    },
    /// Stream complete (both request and response have END_STREAM)
    Complete(Http2Stream),
}

impl Http2StreamState {
    pub fn state_name(&self) -> &str {
        match self {
            Http2StreamState::WaitingRequestData { .. } => "WaitingRequestData",
            Http2StreamState::RequestComplete { .. } => "RequestComplete",
            Http2StreamState::ReceivingResponse { .. } => "ReceivingResponse",
            Http2StreamState::Complete(_) => "Complete",
        }
    }

    /// Estimate frame payload bytes retained for stream correlation.
    fn buffered_bytes(&self) -> usize {
        fn frame_bytes(frame: &ParsedHttp2Frame) -> usize {
            std::mem::size_of::<crate::probes::sslsniff::SslEvent>()
                + frame.source_event.buf.capacity()
                + frame.source_event.comm.capacity()
        }

        fn frames_bytes(frames: &Vec<ParsedHttp2Frame>) -> usize {
            frames.capacity() * std::mem::size_of::<ParsedHttp2Frame>()
                + frames.iter().map(frame_bytes).sum::<usize>()
        }

        fn stream_bytes(stream: &Http2Stream) -> usize {
            stream
                .request_headers
                .as_ref()
                .map_or(0, frame_bytes)
                .saturating_add(frames_bytes(&stream.request_data_frames))
                .saturating_add(stream.response_headers.as_ref().map_or(0, frame_bytes))
                .saturating_add(frames_bytes(&stream.response_data_frames))
        }

        match self {
            Self::WaitingRequestData {
                request_headers,
                request_data_frames,
            }
            | Self::RequestComplete {
                request_headers,
                request_data_frames,
            } => request_headers
                .as_ref()
                .map_or(0, frame_bytes)
                .saturating_add(frames_bytes(request_data_frames)),
            Self::ReceivingResponse {
                request_headers,
                request_data_frames,
                response_headers,
                response_data_frames,
            } => request_headers
                .as_ref()
                .map_or(0, frame_bytes)
                .saturating_add(frames_bytes(request_data_frames))
                .saturating_add(response_headers.as_ref().map_or(0, frame_bytes))
                .saturating_add(frames_bytes(response_data_frames)),
            Self::Complete(stream) => stream_bytes(stream),
        }
    }
}

/// Whether a response DATA payload carries the SSE terminator that ends the
/// body, letting the stream be closed without waiting for END_STREAM.
///
/// A stream normally closes on the END_STREAM flag, but that flag can never
/// arrive: a client which recognises `[DONE]` as the end of the answer may exit
/// before reading the server's final, empty DATA frame. The stream then sits in
/// `ReceivingResponse` forever and no token usage is ever extracted from it —
/// the HTTP/1.1 path already avoids this by synthesising a done marker from the
/// chunked terminator (see `parser::unified`), and this is the HTTP/2 equivalent.
///
/// Only the OpenAI-style literal terminator counts, deliberately:
///
/// - It is unambiguous, and by protocol no body bytes follow it, so closing here
///   yields the same aggregated frames a later END_STREAM would have produced.
/// - Anthropic (`message_stop`) and the DashScope native protocol have their own
///   terminators, but those streams close on END_STREAM today. Recognising them
///   here would change when an already-working stream completes, for no gain.
fn response_sse_stream_ended(payload: &[u8]) -> bool {
    // Both spacings occur in the wild; `data:[DONE]` is legal SSE.
    const TERMINATORS: [&[u8]; 4] = [
        b"data: [DONE]",
        b"data:[DONE]",
        b"data: [END]",
        b"data:[END]",
    ];
    // Match only at SSE field boundaries: the terminator must sit at the very
    // start of the payload or be preceded by a newline. A bare substring search
    // would false-positive on model output that happens to contain the literal
    // text (e.g. a JSON delta whose `content` is `"data: [DONE]"`).
    TERMINATORS.iter().any(|t| {
        payload
            .windows(t.len())
            .enumerate()
            .any(|(i, w)| w == *t && (i == 0 || payload[i - 1] == b'\n'))
    })
}

/// A complete or partial HTTP/2 stream
#[derive(Debug, Clone)]
pub struct Http2Stream {
    /// Stream identifier
    pub stream_id: StreamId,
    /// Request headers frame (HEADERS with END_HEADERS)
    pub request_headers: Option<ParsedHttp2Frame>,
    /// Request data frames (DATA frames in request direction)
    pub request_data_frames: Vec<ParsedHttp2Frame>,
    /// Response headers frame
    pub response_headers: Option<ParsedHttp2Frame>,
    /// Response data frames (DATA frames in response direction)
    pub response_data_frames: Vec<ParsedHttp2Frame>,
    /// Whether the request has END_STREAM
    pub request_complete: bool,
    /// Whether the response has END_STREAM
    pub response_complete: bool,
    /// Timestamp of the first frame
    pub start_timestamp_ns: u64,
    /// Timestamp of the last frame
    pub end_timestamp_ns: u64,
    /// Decoded request headers from stateful HPACK (name, value) pairs
    pub decoded_request_headers: Option<Vec<(String, String)>>,
    /// Decoded response headers from stateful HPACK (name, value) pairs
    pub decoded_response_headers: Option<Vec<(String, String)>>,
    /// DATA payloads already decoded and reduced by the streaming pipeline.
    pub response_body_decoded: bool,
    /// Original SSE event count before reduction.
    pub captured_sse_event_count: Option<usize>,
    /// Compact SSE values remain parsed until a byte-oriented consumer requests them.
    pub(crate) reduced_sse_events: Option<Vec<crate::parser::sse::ParsedSseEvent>>,
}

impl Http2Stream {
    /// Create a new empty stream
    pub fn new(stream_id: StreamId, timestamp_ns: u64) -> Self {
        Http2Stream {
            stream_id,
            request_headers: None,
            request_data_frames: Vec::new(),
            response_headers: None,
            response_data_frames: Vec::new(),
            request_complete: false,
            response_complete: false,
            start_timestamp_ns: timestamp_ns,
            end_timestamp_ns: timestamp_ns,
            decoded_request_headers: None,
            decoded_response_headers: None,
            response_body_decoded: false,
            captured_sse_event_count: None,
            reduced_sse_events: None,
        }
    }

    /// Check if the stream is complete (both request and response have END_STREAM)
    pub fn is_complete(&self) -> bool {
        self.request_complete && self.response_complete
    }

    /// Add a frame to the stream
    /// Returns true if the stream becomes complete after adding this frame
    pub fn add_frame(&mut self, frame: &ParsedHttp2Frame, direction: StreamDirection) -> bool {
        self.end_timestamp_ns = self.end_timestamp_ns.max(frame.source_event.timestamp_ns);

        match direction {
            StreamDirection::Request => {
                if frame.is_headers() {
                    // First HEADERS wins: a second one in this direction is
                    // trailers, not the request head.
                    if self.request_headers.is_none() {
                        self.request_headers = Some(frame.clone());
                    }
                    if frame.has_end_stream() {
                        self.request_complete = true;
                    }
                } else if frame.is_data() {
                    self.request_data_frames.push(frame.clone());
                    if frame.has_end_stream() {
                        self.request_complete = true;
                    }
                }
            }
            StreamDirection::Response => {
                if frame.is_headers() {
                    // First HEADERS wins: a second one is trailers.
                    if self.response_headers.is_none() {
                        self.response_headers = Some(frame.clone());
                    }
                    if frame.has_end_stream() {
                        self.response_complete = true;
                    }
                } else if frame.is_data() {
                    self.response_data_frames.push(frame.clone());
                    if frame.has_end_stream() {
                        self.response_complete = true;
                    }
                }
            }
        }

        self.is_complete()
    }

    /// Concatenate all request DATA frames into a single buffer.
    /// HEADERS payload is HPACK-encoded metadata, not body data.
    pub fn request_body(&self) -> Vec<u8> {
        let mut result = Vec::new();
        for frame in &self.request_data_frames {
            result.extend_from_slice(strip_data_padding(frame.payload(), frame.flags));
        }
        result
    }

    /// Concatenate all response DATA frames into a single buffer.
    /// HEADERS payload is HPACK-encoded metadata, not body data.
    pub fn response_body(&self) -> Vec<u8> {
        if let Some(events) = &self.reduced_sse_events {
            return Self::encode_sse_events(events);
        }
        let mut result = Vec::new();
        for frame in &self.response_data_frames {
            result.extend_from_slice(strip_data_padding(frame.payload(), frame.flags));
        }
        result
    }

    /// Join repeated header values in wire order, preferring the stateful HPACK decode.
    ///
    /// The stateless fallback resolves static-table entries only, so a header
    /// the peer added to the dynamic table and referenced by index on a later
    /// response of the same connection comes back valueless there.
    fn joined_response_header(&self, name: &str) -> Option<String> {
        if let Some(ref headers) = self.decoded_response_headers {
            if let Some(value) = join_header_values(
                headers
                    .iter()
                    .filter(|(header, _)| header.eq_ignore_ascii_case(name))
                    .map(|(_, value)| value.as_str()),
            ) {
                return Some(value);
            }
        }
        self.response_headers.as_ref().and_then(|h| {
            let raw = h.decode_headers_stateless();
            join_header_values(
                raw.iter()
                    .filter(|(header, _)| header.eq_ignore_ascii_case(name))
                    .filter_map(|(_, value)| value.as_deref()),
            )
        })
    }

    /// Join repeated request header values in wire order, preferring the stateful HPACK decode.
    fn joined_request_header(&self, name: &str) -> Option<String> {
        if let Some(ref headers) = self.decoded_request_headers {
            if let Some(value) = join_header_values(
                headers
                    .iter()
                    .filter(|(header, _)| header.eq_ignore_ascii_case(name))
                    .map(|(_, value)| value.as_str()),
            ) {
                return Some(value);
            }
        }
        self.request_headers.as_ref().and_then(|h| {
            let raw = h.decode_headers_stateless();
            join_header_values(
                raw.iter()
                    .filter(|(header, _)| header.eq_ignore_ascii_case(name))
                    .filter_map(|(_, value)| value.as_deref()),
            )
        })
    }

    /// One request header value, preferring the stateful HPACK decode.
    #[cfg(test)]
    fn request_header(&self, name: &str) -> Option<String> {
        if let Some(ref headers) = self.decoded_request_headers {
            if let Some((_, value)) = headers
                .iter()
                .find(|(header, _)| header.eq_ignore_ascii_case(name))
            {
                return Some(value.clone());
            }
        }
        self.request_headers.as_ref().and_then(|h| {
            h.decode_headers_stateless()
                .into_iter()
                .find(|(header, _)| header.eq_ignore_ascii_case(name))
                .and_then(|(_, value)| value)
        })
    }

    /// Content-Encoding header from response headers (e.g. "gzip", "gzip, br")
    pub fn content_encoding(&self) -> Option<String> {
        self.joined_response_header("content-encoding")
    }

    /// Content-Encoding header from request headers
    pub fn request_content_encoding(&self) -> Option<String> {
        self.joined_request_header("content-encoding")
    }

    /// Get request body as decompressed string (concatenates all data frames)
    pub fn request_body_str(&self) -> Option<String> {
        let body = self.request_body();
        if body.is_empty() {
            None
        } else {
            crate::utils::decompress::decompress_body_to_string(
                &body,
                self.request_content_encoding().as_deref(),
            )
        }
    }

    /// Get response body as decompressed string (concatenates all data frames)
    pub fn response_body_str(&self) -> Option<String> {
        let body = self.response_body();
        if self.response_body_decoded {
            return (!body.is_empty()).then(|| String::from_utf8_lossy(&body).into_owned());
        }
        if body.is_empty() {
            None
        } else {
            crate::utils::decompress::decompress_body_to_string(
                &body,
                self.content_encoding().as_deref(),
            )
        }
    }

    /// Return the capture timestamp of the first observable meaningful SSE output.
    ///
    /// Streaming-decoded responses use reduced-event provenance. For raw DATA
    /// frames, attribute each complete event to the frame that made it observable;
    /// compressed raw bodies cannot be mapped to plaintext boundaries safely.
    pub fn first_output_timestamp_ns(&self) -> Option<u64> {
        if let Some(events) = &self.reduced_sse_events {
            return events
                .iter()
                .find(|event| event.with_json(event_has_meaningful_output))
                .map(|event| event.source_event().timestamp_ns);
        }
        if !self.response_body_decoded
            && self
                .content_encoding()
                .is_some_and(|encoding| has_non_identity_coding(&encoding))
        {
            return None;
        }

        let mut body = Vec::new();
        let mut parsed_event_count = 0usize;
        // Re-parsing the accumulated body is O(frames^2) worst-case, but meaningful output
        // normally arrives early and returns; an algorithm redesign is out of scope here.
        for frame in &self.response_data_frames {
            body.extend_from_slice(strip_data_padding(frame.payload(), frame.flags));
            // A frame boundary can split a multi-byte character, which makes the
            // tail of the buffer undecodable. Decode the valid prefix instead of
            // skipping the frame: an event that completed before the split
            // produced its output in *this* frame, and attributing it to the next
            // frame reports a later time to first output than really happened.
            let body_str = match std::str::from_utf8(&body) {
                Ok(text) => text,
                Err(error) => match std::str::from_utf8(&body[..error.valid_up_to()]) {
                    Ok(text) => text,
                    Err(_) => continue,
                },
            };
            let parsed = SSEParser::parse_stream(body_str);

            for event in parsed.events.iter().skip(parsed_event_count) {
                let value = serde_json::from_str::<serde_json::Value>(&event.data).ok();
                if event_has_meaningful_output(value.as_ref()) {
                    return Some(frame.source_event.timestamp_ns);
                }
            }
            parsed_event_count = parsed.events.len();
        }
        None
    }

    /// Try to parse request body as JSON (concatenates all data frames first)
    pub fn request_json_body(&self) -> Option<serde_json::Value> {
        self.request_body_str()
            .and_then(|s| serde_json::from_str(&s).ok())
    }

    /// Try to parse response body as JSON (concatenates all data frames first)
    pub fn response_json_body(&self) -> Option<serde_json::Value> {
        self.response_body_str()
            .and_then(|s| serde_json::from_str(&s).ok())
    }

    /// Parse response body as SSE events and return JSON array of event data
    ///
    /// This method parses the response body as SSE (Server-Sent Events) stream
    /// and returns a JSON array containing each event's data field.
    /// If the body is not valid SSE format, returns None.
    pub fn response_sse_json_array(&self) -> Option<serde_json::Value> {
        if let Some(events) = &self.reduced_sse_events {
            let values: Vec<_> = events
                .iter()
                .filter_map(|event| event.json_body())
                .collect();
            return (!values.is_empty()).then_some(serde_json::Value::Array(values));
        }
        let body_str = self.response_body_str()?;

        // Use legacy SSEParser to parse the stream (returns owned data)
        let sse_events = SSEParser::parse_stream(&body_str);

        if sse_events.events.is_empty() {
            return None;
        }

        // Extract JSON data from each event
        let json_array: Vec<serde_json::Value> = sse_events
            .events
            .iter()
            .filter_map(|event| {
                // Skip [DONE] marker
                if event.data.trim() == "[DONE]" {
                    return None;
                }
                // Try to parse event data as JSON
                serde_json::from_str::<serde_json::Value>(&event.data).ok()
            })
            .collect();

        if json_array.is_empty() {
            None
        } else {
            Some(serde_json::Value::Array(json_array))
        }
    }
    /// Count complete SSE events in the response body.
    ///
    /// The count follows the HTTP/1 aggregator's event count semantics and
    /// includes non-JSON events such as the [DONE] marker.
    pub fn response_sse_event_count(&self) -> usize {
        if let Some(count) = self.captured_sse_event_count {
            return count;
        }
        self.response_body_str()
            .map(|body| SSEParser::parse_stream(&body).events.len())
            .unwrap_or(0)
    }

    /// Check if response content-type indicates SSE stream
    pub fn is_response_sse(&self) -> bool {
        // RFC 9110 media types are case-insensitive, so the value must be
        // matched case-insensitively — in lockstep with the HTTP/1 parser's
        // `ParsedResponse::is_sse`, which lowercases the value first. A
        // server spelling the header `Content-Type: Text/Event-Stream` must
        // be classified as SSE on both stacks.
        if let Some(headers) = self.decoded_response_headers.as_ref() {
            if let Some((_, value)) = headers
                .iter()
                .find(|(name, _)| name.eq_ignore_ascii_case("content-type"))
            {
                return value.to_ascii_lowercase().contains("text/event-stream");
            }
        }
        self.response_headers
            .as_ref()
            .map(|h| {
                let headers = h.decode_headers_stateless();
                headers
                    .iter()
                    .find(|(name, _)| name.eq_ignore_ascii_case("content-type"))
                    .and_then(|(_, value)| value.clone())
                    .map(|ct| ct.to_ascii_lowercase().contains("text/event-stream"))
                    .unwrap_or(false)
            })
            .unwrap_or(false)
    }

    /// Extract HTTP method from request headers (e.g., "GET", "POST")
    /// Prefers stateful decoded headers, falls back to stateless.
    pub fn method(&self) -> String {
        if let Some(ref hdrs) = self.decoded_request_headers {
            if let Some((_, v)) = hdrs.iter().find(|(n, _)| n == ":method") {
                return v.clone();
            }
        }
        self.request_headers
            .as_ref()
            .map(|h| {
                let headers = h.decode_headers_stateless();
                headers
                    .iter()
                    .find(|(name, _)| name == ":method")
                    .and_then(|(_, value)| value.clone())
                    .unwrap_or_else(|| "POST".to_string())
            })
            .unwrap_or_else(|| "POST".to_string())
    }

    /// Extract path from request headers (e.g., "/v1/chat/completions")
    /// Prefers stateful decoded headers, falls back to stateless.
    pub fn path(&self) -> String {
        if let Some(ref hdrs) = self.decoded_request_headers {
            if let Some((_, v)) = hdrs.iter().find(|(n, _)| n == ":path") {
                return v.clone();
            }
        }
        self.request_headers
            .as_ref()
            .map(|h| {
                let headers = h.decode_headers_stateless();
                headers
                    .iter()
                    .find(|(name, _)| name == ":path")
                    .and_then(|(_, value)| value.clone())
                    .unwrap_or_default()
            })
            .unwrap_or_default()
    }

    /// Extract status code from response headers
    /// Prefers stateful decoded headers, falls back to stateless.
    pub fn status_code(&self) -> u16 {
        if let Some(ref hdrs) = self.decoded_response_headers {
            if let Some((_, v)) = hdrs.iter().find(|(n, _)| n == ":status") {
                return v.parse().unwrap_or(0);
            }
        }
        self.response_headers
            .as_ref()
            .map(|h| {
                let headers = h.decode_headers_stateless();
                headers
                    .iter()
                    .find(|(name, _)| name == ":status")
                    .and_then(|(_, value)| value.clone())
                    .and_then(|v| v.parse().ok())
                    .unwrap_or(0)
            })
            .unwrap_or(0)
    }

    /// Get request headers as JSON string.
    ///
    /// Prefers the stateful HPACK decode (the stateless one resolves static
    /// table entries only, dropping headers referenced through the dynamic
    /// table).
    pub fn request_headers_json(&self) -> String {
        if let Some(ref headers) = self.decoded_request_headers {
            let decoded = collect_headers_map(
                headers
                    .iter()
                    .map(|(name, value)| (name.as_str(), value.as_str())),
            );
            return serde_json::to_string(&decoded).unwrap_or_default();
        }
        if let Some(ref headers) = self.request_headers {
            let raw = headers.decode_headers_stateless();
            let decoded = collect_headers_map(
                raw.iter()
                    .filter_map(|(name, value)| value.as_deref().map(|v| (name.as_str(), v))),
            );
            serde_json::to_string(&decoded).unwrap_or_default()
        } else {
            String::new()
        }
    }

    /// Get response headers as JSON string.
    ///
    /// Prefers the stateful HPACK decode, like [`Self::request_headers_json`].
    pub fn response_headers_json(&self) -> String {
        if let Some(ref headers) = self.decoded_response_headers {
            let decoded = collect_headers_map(
                headers
                    .iter()
                    .map(|(name, value)| (name.as_str(), value.as_str())),
            );
            return serde_json::to_string(&decoded).unwrap_or_default();
        }
        if let Some(ref headers) = self.response_headers {
            let raw = headers.decode_headers_stateless();
            let decoded = collect_headers_map(
                raw.iter()
                    .filter_map(|(name, value)| value.as_deref().map(|v| (name.as_str(), v))),
            );
            serde_json::to_string(&decoded).unwrap_or_default()
        } else {
            String::new()
        }
    }

    /// Get process command name from source event
    pub fn comm(&self) -> String {
        self.request_headers
            .as_ref()
            .map(|h| h.source_event.comm_str())
            .or_else(|| {
                self.request_data_frames
                    .first()
                    .map(|f| f.source_event.comm_str())
            })
            .or_else(|| {
                self.response_headers
                    .as_ref()
                    .map(|h| h.source_event.comm_str())
            })
            .or_else(|| {
                self.response_data_frames
                    .first()
                    .map(|f| f.source_event.comm_str())
            })
            .unwrap_or_default()
    }

    /// Get process ID from source event
    pub fn pid(&self) -> u32 {
        self.request_headers
            .as_ref()
            .map(|h| h.source_event.pid)
            .or_else(|| self.request_data_frames.first().map(|f| f.source_event.pid))
            .or_else(|| self.response_headers.as_ref().map(|h| h.source_event.pid))
            .or_else(|| {
                self.response_data_frames
                    .first()
                    .map(|f| f.source_event.pid)
            })
            .unwrap_or(0)
    }
}

/// Join repeated header values in wire order with `", "`.
fn join_header_values<'a>(values: impl IntoIterator<Item = &'a str>) -> Option<String> {
    let mut joined = String::new();
    let mut found = false;
    for value in values {
        if found {
            joined.push_str(", ");
        }
        joined.push_str(value);
        found = true;
    }
    found.then_some(joined)
}

/// Whether a comma-separated `content-encoding` value carries any real coding beyond `identity`.
fn has_non_identity_coding(encoding: &str) -> bool {
    encoding
        .split(',')
        .map(str::trim)
        .any(|coding| !coding.is_empty() && !coding.eq_ignore_ascii_case("identity"))
}

/// Collect HTTP/2 headers into a map, combining repeated `content-encoding` values
/// in wire order while keeping last-wins semantics for other headers.
fn collect_headers_map<'a>(
    headers: impl IntoIterator<Item = (&'a str, &'a str)>,
) -> HashMap<String, String> {
    let mut parsed = HashMap::<String, String>::new();
    for (name, value) in headers {
        // Content codings form an ordered list even across separate field lines.
        if name.eq_ignore_ascii_case("content-encoding") {
            if let Some(existing) = parsed.get_mut("content-encoding") {
                existing.push_str(", ");
                existing.push_str(value);
            } else {
                parsed.insert("content-encoding".to_string(), value.to_string());
            }
        } else {
            parsed.insert(name.to_string(), value.to_string());
        }
    }
    parsed
}

/// Decoded headers pair for a stream (request + response)
#[derive(Debug, Clone, Default)]
struct DecodedHeadersPair {
    request: Option<Vec<(String, String)>>,
    response: Option<Vec<(String, String)>>,
    pending_end_stream: Option<StreamDirection>,
}

impl DecodedHeadersPair {
    fn buffered_bytes(&self) -> usize {
        fn headers_bytes(headers: &Vec<(String, String)>) -> usize {
            headers.capacity() * std::mem::size_of::<(String, String)>()
                + headers
                    .iter()
                    .map(|(name, value)| name.capacity() + value.capacity())
                    .sum::<usize>()
        }

        self.request
            .as_ref()
            .map_or(0, headers_bytes)
            .saturating_add(self.response.as_ref().map_or(0, headers_bytes))
    }
}

/// HTTP/2 Stream Aggregator
///
/// Aggregates HTTP/2 frames by stream_id within a connection,
/// correlating request and response frames to form complete streams.
/// Maintains per-connection HPACK decoder state for stateful header decoding.
#[derive(Debug)]
pub struct Http2StreamAggregator {
    /// Active streams being aggregated (key: StreamId)
    streams: LruCache<StreamId, Http2StreamState>,
    /// Completed streams waiting to be retrieved
    completed_streams: Vec<Http2Stream>,
    /// Per-connection HPACK decoder state
    hpack_states: LruCache<ConnectionId, HpackConnectionState>,
    /// Buffers for CONTINUATION frame reassembly (key: StreamId)
    continuation_buffers: HashMap<StreamId, ContinuationBuffer>,
    /// Decoded headers waiting to be attached to streams on completion
    decoded_headers_store: HashMap<StreamId, DecodedHeadersPair>,
    /// Approximate time of the last frame stored per stream, drives idle
    /// eviction. Bounded by the stream LRU capacity.
    last_activity: LruCache<StreamId, Instant>,
    /// Maximum payload bytes retained per partially aggregated stream.
    max_stream_bytes: usize,
    /// Idle timeout before the periodic sweep drops a partial stream.
    idle_timeout: Duration,
    /// Cumulative active-stream evictions from the bounded LRU.
    eviction_count: u64,
    ready: Vec<crate::aggregator::AggregatedResult>,
    compact_sse: bool,
    max_sse_bytes: usize,
    bytes_budget: usize,
    sse_streams: LruCache<StreamId, super::http::SseStream>,
    closed_streams: LruCache<StreamId, bool>,
    retained: HashMap<StreamId, retention::RetainedStream>,
    retained_hpack: HashMap<ConnectionId, usize>,
    retained_metrics: ConnectionMetrics,
}

impl Default for Http2StreamAggregator {
    fn default() -> Self {
        Self::new()
    }
}

impl Http2StreamAggregator {
    /// Create a new aggregator with default capacity
    pub fn new() -> Self {
        Self::with_limits(
            DEFAULT_CONNECTION_CAPACITY * 4,
            DEFAULT_MAX_STREAM_BYTES,
            DEFAULT_STREAM_IDLE_TIMEOUT,
        )
    }

    /// Create a new aggregator with custom capacity and default limits.
    pub fn with_capacity(capacity: usize) -> Self {
        Self::with_limits(
            capacity,
            DEFAULT_MAX_STREAM_BYTES,
            DEFAULT_STREAM_IDLE_TIMEOUT,
        )
    }

    /// Create a new aggregator with explicit capacity and memory/time limits.
    ///
    /// `max_stream_bytes` caps the payload bytes a partially aggregated stream
    /// may retain; exceeding it drops the stream. `idle_timeout` bounds how long
    /// a stream with no new frames survives the periodic
    /// [`Self::evict_idle_and_oversized`] sweep. Both mirror the HTTP/1
    /// connection limits.
    pub fn with_limits(capacity: usize, max_stream_bytes: usize, idle_timeout: Duration) -> Self {
        // A zero capacity has no meaningful LRU; clamp to one so a
        // misconfigured caller gets maximum eviction instead of a panic.
        let cap = NonZeroUsize::new(capacity.max(1)).unwrap_or(NonZeroUsize::MIN);
        Http2StreamAggregator {
            streams: LruCache::new(cap),
            completed_streams: Vec::new(),
            hpack_states: LruCache::new(cap),
            continuation_buffers: HashMap::new(),
            decoded_headers_store: HashMap::new(),
            last_activity: LruCache::new(cap),
            max_stream_bytes: max_stream_bytes.max(1024),
            idle_timeout,
            eviction_count: 0,
            ready: Vec::new(),
            compact_sse: false,
            max_sse_bytes: crate::config::DEFAULT_MAX_SSE_RETAINED_BYTES,
            bytes_budget: crate::config::DEFAULT_CONNECTION_MAX_BYTES,
            sse_streams: LruCache::new(cap),
            closed_streams: LruCache::new(cap),
            retained: HashMap::new(),
            retained_hpack: HashMap::new(),
            retained_metrics: ConnectionMetrics::default(),
        }
    }

    /// Process a batch of HTTP/2 frames
    ///
    /// Returns completed streams that have both request and response with END_STREAM.
    /// Handles SETTINGS (dynamic table size), HEADERS (with PADDED/PRIORITY stripping),
    /// and CONTINUATION reassembly with stateful HPACK decoding.
    pub fn process_frames(&mut self, frames: Vec<ParsedHttp2Frame>) -> Vec<Http2Stream> {
        let mut completed = Vec::new();

        for frame in frames {
            let connection = ConnectionId::from_ssl_event(&frame.source_event);
            let id = StreamId::new(connection, frame.stream_id);
            self.process_frame(frame, &mut completed);
            self.refresh_retained(id);
            self.enforce_bytes_budget();
        }
        self.enforce_bytes_budget();
        completed
    }

    fn process_frame(&mut self, mut frame: ParsedHttp2Frame, completed: &mut Vec<Http2Stream>) {
        // A small frame must not keep an entire multi-frame TLS read alive.
        let mut source = frame.source_event.metadata_only();
        source.buf = frame.payload().to_vec();
        source.len = source.buf.len() as u32;
        frame.payload_offset = 0;
        frame.source_event = std::rc::Rc::new(source);
        let connection_id = ConnectionId::from_ssl_event(&frame.source_event);
        let direction = StreamDirection::from_rw(frame.source_event.rw);

        // Handle connection-level frames (stream_id == 0)
        if frame.stream_id == 0 {
            if frame.is_settings() {
                self.handle_settings_frame(&frame, connection_id, direction);
            }
            return;
        }

        let stream_id = StreamId::new(connection_id, frame.stream_id);
        if self.closed_streams.contains(&stream_id) {
            if direction == StreamDirection::Request && frame.is_headers() {
                self.closed_streams.pop(&stream_id);
                self.discard_side_state(stream_id);
                self.reset_hpack_decoder(connection_id, StreamDirection::Request);
                self.reset_hpack_decoder(connection_id, StreamDirection::Response);
            } else {
                self.process_closed_frame(&frame, stream_id, direction);
                return;
            }
        }

        // Handle CONTINUATION frames: buffer until END_HEADERS
        if frame.frame_type == Http2FrameType::Continuation {
            let had_continuation = self.continuation_buffers.contains_key(&stream_id);
            self.handle_continuation_frame(&frame, stream_id, connection_id, direction);
            if had_continuation
                && !self.continuation_buffers.contains_key(&stream_id)
                && let Some(end_dir) = self
                    .decoded_headers_store
                    .get_mut(&stream_id)
                    .and_then(|pair| pair.pending_end_stream.take())
            {
                self.complete_deferred_end_stream(
                    stream_id,
                    end_dir,
                    frame.source_event.timestamp_ns,
                    completed,
                );
            }
            return;
        }

        // Handle HEADERS frames: strip framing, possibly buffer for CONTINUATION
        if frame.is_headers() {
            let decoded = if frame.has_end_headers() {
                let fragment = frame.header_block_fragment();
                self.decode_header_block(connection_id, direction, fragment)
            } else {
                // No END_HEADERS — start buffering for CONTINUATION
                let fragment = frame.header_block_fragment();
                if fragment.len() <= MAX_CONTINUATION_BUFFER {
                    self.continuation_buffers.insert(
                        stream_id,
                        ContinuationBuffer {
                            data: fragment.to_vec(),
                            direction,
                        },
                    );
                    if frame.has_end_stream() {
                        // Per RFC 7540 §6.2 & §6.10, END_STREAM rides the
                        // HEADERS frame while END_HEADERS waits for the final
                        // CONTINUATION frame; defer closing until that block
                        // finishes decoding.
                        self.decoded_headers_store
                            .entry(stream_id)
                            .or_default()
                            .pending_end_stream = Some(direction);
                    }
                } else {
                    log::warn!(
                        "HEADERS block for stream {stream_id:?} exceeds \
                         MAX_CONTINUATION_BUFFER ({} bytes), dropping",
                        fragment.len()
                    );
                    if let Some(stale) = self.continuation_buffers.remove(&stream_id)
                        && stale.direction != direction
                    {
                        self.reset_hpack_decoder(connection_id, stale.direction);
                    }
                    // The peer's encoder still applied this block's
                    // dynamic-table insertions, so keeping the stale decoder
                    // would mis-resolve every later dynamic index on the
                    // connection. Reset like a decode error: later blocks
                    // that need the lost entries are rejected instead of
                    // silently mis-decoded.
                    self.reset_hpack_decoder(connection_id, direction);
                }
                None
            };

            self.store_decoded_headers(stream_id, direction, decoded);

            // Get or create stream state, process frame
            let state = self.streams.pop(&stream_id).unwrap_or_else(|| {
                Http2StreamState::WaitingRequestData {
                    request_headers: None,
                    request_data_frames: Vec::new(),
                }
            });

            let state = self.process_frame_in_state(state, frame, direction, &stream_id);

            match state {
                Http2StreamState::Complete(stream) => {
                    completed.push(self.finalize_completed(stream_id, stream));
                }
                _ => {
                    self.insert_stream_state(stream_id, state);
                }
            }
            return;
        }

        if let Some(result) = self.process_sse_frame(stream_id, &frame) {
            if let Some(stream) = result {
                completed.push(stream);
            }
            return;
        }

        // DATA and other frames: normal processing
        let state =
            self.streams
                .pop(&stream_id)
                .unwrap_or_else(|| Http2StreamState::WaitingRequestData {
                    request_headers: None,
                    request_data_frames: Vec::new(),
                });

        let state = self.process_frame_in_state(state, frame, direction, &stream_id);

        match state {
            Http2StreamState::Complete(stream) => {
                completed.push(self.finalize_completed(stream_id, stream));
            }
            _ => {
                self.insert_stream_state(stream_id, state);
            }
        }
    }

    /// Handle SETTINGS frame: update HPACK decoder dynamic table size
    fn handle_settings_frame(
        &mut self,
        frame: &ParsedHttp2Frame,
        conn_id: ConnectionId,
        direction: StreamDirection,
    ) {
        // ACK frames have no payload
        if frame.flags & 0x01 != 0 {
            return;
        }

        let payload = frame.payload();
        // SETTINGS payload is a list of 6-byte entries: (2-byte id, 4-byte value)
        let mut pos = 0;
        while pos + 6 <= payload.len() {
            let id = ((payload[pos] as u16) << 8) | payload[pos + 1] as u16;
            let value = ((payload[pos + 2] as u32) << 24)
                | ((payload[pos + 3] as u32) << 16)
                | ((payload[pos + 4] as u32) << 8)
                | payload[pos + 5] as u32;
            pos += 6;

            // SETTINGS_HEADER_TABLE_SIZE (0x01)
            // Per RFC 7540 §6.5.2: SETTINGS from peer X constrains the OTHER
            // direction's encoder, so we resize the decoder for the opposite direction.
            if id == 0x01 {
                // The advertised size is peer-controlled; clamp it so a
                // hostile peer cannot make the probe retain an unbounded
                // dynamic table (see `HPACK_TABLE_SIZE_CAP`).
                let capped = (value as usize).min(HPACK_TABLE_SIZE_CAP);
                let state = self.hpack_state(conn_id);
                match direction {
                    StreamDirection::Request => {
                        state.resp_decoder.set_max_table_size(capped);
                        state.resp_table_cap = capped;
                        state.resp_table_bytes = state.resp_table_bytes.min(capped);
                    }
                    StreamDirection::Response => {
                        state.req_decoder.set_max_table_size(capped);
                        state.req_table_cap = capped;
                        state.req_table_bytes = state.req_table_bytes.min(capped);
                    }
                }
                self.refresh_hpack(conn_id);
                log::debug!(
                    "HPACK table size update: conn={conn_id:?} dir={direction:?} size={value} (capped to {capped})"
                );
            }
        }
    }

    /// Handle CONTINUATION frame: append to buffer, decode on END_HEADERS
    fn handle_continuation_frame(
        &mut self,
        frame: &ParsedHttp2Frame,
        stream_id: StreamId,
        conn_id: ConnectionId,
        _direction: StreamDirection,
    ) {
        let payload = frame.payload();

        if let Some(buffer) = self.continuation_buffers.get_mut(&stream_id) {
            if buffer.data.len() + payload.len() <= MAX_CONTINUATION_BUFFER {
                buffer.data.extend_from_slice(payload);
            } else {
                let direction = buffer.direction;
                log::warn!("CONTINUATION buffer overflow for stream {stream_id:?}, dropping");
                self.continuation_buffers.remove(&stream_id);
                // Dropping the block without decoding it leaves the decoder's
                // dynamic table behind the peer's encoder, which did apply its
                // insertions. Reset like a decode error so later blocks that
                // reference the lost entries fail closed instead of resolving
                // them against stale entries.
                self.reset_hpack_decoder(conn_id, direction);
                return;
            }

            if frame.has_end_headers() {
                let buffer = self.continuation_buffers.remove(&stream_id).unwrap();
                let decoded = self.decode_header_block(conn_id, buffer.direction, &buffer.data);
                self.store_decoded_headers(stream_id, buffer.direction, decoded);
            }
        }
        // If no buffer exists, this CONTINUATION is orphaned — ignore
    }

    /// Decode a header block fragment using the stateful HPACK decoder.
    /// On error, resets the decoder for that direction and returns None.
    fn decode_header_block(
        &mut self,
        conn_id: ConnectionId,
        direction: StreamDirection,
        fragment: &[u8],
    ) -> Option<Vec<(String, String)>> {
        if fragment.is_empty() {
            return Some(Vec::new());
        }

        let state = self.hpack_state(conn_id);
        let cap = match direction {
            StreamDirection::Request => state.req_table_cap,
            StreamDirection::Response => state.resp_table_cap,
        };
        let decoder = match direction {
            StreamDirection::Request => &mut state.req_decoder,
            StreamDirection::Response => &mut state.resp_decoder,
        };

        // The decoded list is what gets retained, so it — not the fragment —
        // needs the budget: a block of one-byte indexed references emits the
        // referenced entry per byte (see `MAX_DECODED_HEADER_BLOCK_BYTES`).
        // Accumulate through the callback so the walk continues past the
        // budget without allocating, and the decoded prefix is still kept.
        let mut result: Vec<(String, String)> = Vec::new();
        let mut decoded_bytes = 0usize;
        let mut block_addition = 0usize;
        let mut over_budget = false;
        let outcome = decoder.decode_with_cb(fragment, |name, value| {
            // The callback runs before incremental indexing updates the table,
            // including for fields whose retained output is clipped.
            let pair = name.len().saturating_add(value.len()).saturating_add(32);
            block_addition = block_addition.saturating_add(pair);
            if over_budget {
                return;
            }
            // The +32 mirrors the HPACK entry accounting the table-size
            // estimate below uses, so a flood of near-empty pairs cannot
            // smuggle unbounded Vec overhead past the budget.
            if decoded_bytes.saturating_add(pair) > MAX_DECODED_HEADER_BLOCK_BYTES {
                over_budget = true;
                return;
            }
            decoded_bytes += pair;
            result.push((
                String::from_utf8_lossy(&name).into_owned(),
                String::from_utf8_lossy(&value).into_owned(),
            ));
        });
        match outcome {
            Ok(()) => {
                if over_budget {
                    log::warn!(
                        "HPACK block for conn={conn_id:?} dir={direction:?} decodes past \
                         {MAX_DECODED_HEADER_BLOCK_BYTES} retained bytes; keeping the prefix"
                    );
                }
                // A block may carry a dynamic-table size update, which the
                // hpack 0.3 decoder applies verbatim with no ceiling of its
                // own — re-assert the clamped cap after every block.
                // `set_max_table_size` evicts FIFO down to the cap, so
                // retention above it lives only for the duration of this
                // call. (RFC 7541 §4.2 would allow treating an
                // over-advertised update as a decode error; degrading to
                // the clamp instead keeps the connection observable.)
                decoder.set_max_table_size(cap);
                let state = self.hpack_state(conn_id);
                match direction {
                    StreamDirection::Request => {
                        state.req_table_bytes = state
                            .req_table_bytes
                            .saturating_add(block_addition)
                            .min(cap);
                    }
                    StreamDirection::Response => {
                        state.resp_table_bytes = state
                            .resp_table_bytes
                            .saturating_add(block_addition)
                            .min(cap);
                    }
                }
                self.refresh_hpack(conn_id);
                Some(result)
            }
            Err(e) => {
                log::warn!(
                    "HPACK decode error for conn={conn_id:?} dir={direction:?}: {e:?}, resetting decoder"
                );
                // Reset decoder for this direction. The fresh table is
                // empty and re-pinned to the connection's effective cap;
                // the retained-bytes estimate starts over from zero.
                self.reset_hpack_decoder(conn_id, direction);
                None
            }
        }
    }

    /// Drop one direction's decoder state back to its initial table.
    ///
    /// Used both when a block fails to decode and when a block is abandoned for
    /// size: the peer's encoder applied that block's dynamic-table insertions
    /// either way, so the old table is no longer trustworthy. A fresh decoder
    /// refuses unknown dynamic indices instead of resolving them to stale
    /// entries — a later block is dropped rather than silently mis-decoded
    /// (wrong `:path`, `:status`, `content-type`).
    fn reset_hpack_decoder(&mut self, conn_id: ConnectionId, direction: StreamDirection) {
        let state = self.hpack_state(conn_id);
        match direction {
            StreamDirection::Request => {
                state.req_decoder = Decoder::new();
                state.req_decoder.set_max_table_size(state.req_table_cap);
                state.req_table_bytes = 0;
            }
            StreamDirection::Response => {
                state.resp_decoder = Decoder::new();
                state.resp_decoder.set_max_table_size(state.resp_table_cap);
                state.resp_table_bytes = 0;
            }
        }
        self.refresh_hpack(conn_id);
    }

    /// Insert stream state back into LRU, cleaning up side-maps on eviction.
    ///
    /// A stream retaining more payload than `max_stream_bytes` is dropped
    /// instead of stored: every buffered frame keeps an `Rc<SslEvent>` alive,
    /// so a stream that never reaches END_STREAM would otherwise grow until the
    /// process exits.
    fn insert_stream_state(&mut self, stream_id: StreamId, state: Http2StreamState) {
        let new_stream = !self.last_activity.contains(&stream_id);
        // Refuse a new stream once the shared byte budget is exhausted. A
        // state refresh for an existing stream must stay admitted: its payload
        // is already charged and rejecting here would drop an in-flight call.
        // Checked before the retained probe below so a rejected stream never
        // creates an uncharged side-cache entry.
        if new_stream && self.bytes_budget != 0 {
            let retained = self.metrics().connection_cache_bytes;
            if retained >= self.bytes_budget {
                let budget = self.bytes_budget;
                let message = format!(
                    "[Http2Aggregator] byte budget exhausted, reject new stream={stream_id:?} | retained={retained} budget={budget}"
                );
                log::warn!("{message}");
                self.emit_abandoned(
                    stream_id,
                    state,
                    crate::aggregator::RemoveReason::CapacityRejected,
                );
                return;
            }
        }
        if self
            .retained
            .entry(stream_id)
            .or_default()
            .state_bytes(&state)
            > self.max_stream_bytes
        {
            self.emit_abandoned(
                stream_id,
                state,
                crate::aggregator::RemoveReason::OverBudget,
            );
            return;
        }
        if self.streams.contains(&stream_id) {
            self.abandon_stream(stream_id, crate::aggregator::RemoveReason::Replaced);
        }
        if self.streams.len() == self.streams.cap().get() {
            let Some(id) = self.eviction_candidate(Instant::now()) else {
                self.emit_abandoned(
                    stream_id,
                    state,
                    crate::aggregator::RemoveReason::CapacityRejected,
                );
                return;
            };
            self.abandon_stream(id, crate::aggregator::RemoveReason::LruEvicted);
        }
        self.last_activity.put(stream_id, Instant::now());
        self.streams.put(stream_id, state);
        self.refresh_retained(stream_id);
        // The pre-insert check only sees the bytes charged so far. Reject the
        // new stream itself when its own payload pushes the cache over budget,
        // instead of letting the global sweep evict an active stream.
        if new_stream && self.bytes_budget != 0 {
            let retained = self.metrics().connection_cache_bytes;
            if retained > self.bytes_budget {
                let budget = self.bytes_budget;
                let message = format!(
                    "[Http2Aggregator] new stream={stream_id:?} exceeds byte budget | retained={retained} budget={budget}"
                );
                log::warn!("{message}");
                self.abandon_stream(stream_id, crate::aggregator::RemoveReason::CapacityRejected);
            }
        }
    }

    /// Release the side maps belonging to a stream that is no longer retained.
    fn discard_side_state(&mut self, stream_id: StreamId) {
        self.forget_retained(stream_id);
        // A buffered continuation block is bytes the peer's encoder already
        // accounted for — its dynamic-table insertions were applied on the
        // wire — while our decoder never decoded them. Dropping the buffer
        // must reset that direction's decoder, exactly like a decode error or
        // an oversized block: a later block referencing the lost indices
        // would otherwise resolve them against stale entries (wrong `:path`,
        // `:status`, content-type) instead of failing closed.
        if let Some(buffer) = self.continuation_buffers.remove(&stream_id) {
            self.reset_hpack_decoder(stream_id.connection_id, buffer.direction);
        }
        self.decoded_headers_store.remove(&stream_id);
        self.sse_streams.pop(&stream_id);
        self.last_activity.pop(&stream_id);
    }

    /// Store decoded headers for a stream. They'll be attached when the stream completes.
    fn store_decoded_headers(
        &mut self,
        stream_id: StreamId,
        direction: StreamDirection,
        decoded: Option<Vec<(String, String)>>,
    ) {
        if let Some(hdrs) = decoded {
            let pair = self.decoded_headers_store.entry(stream_id).or_default();
            match direction {
                // Keep the first decode per direction: a later HEADERS in the
                // same direction is trailers, whose block must not shadow the
                // initial response/request headers the body decode reads.
                StreamDirection::Request => {
                    pair.request.get_or_insert(hdrs);
                }
                StreamDirection::Response => {
                    // A response-direction block carrying `:status` is an
                    // initial header block; trailers must not carry
                    // pseudo-headers. Keep the last one: an interim 1xx
                    // (103 Early Hints) precedes the real response, and
                    // first-wins kept the 1xx status and dropped the final
                    // content-type, so the stream reported status 103 and the
                    // SSE/body decode paths never engaged.
                    if hdrs.iter().any(|(name, _)| name == ":status") || pair.response.is_none() {
                        pair.response = Some(hdrs);
                    }
                }
            }
        }
    }

    /// Finalize a completed stream by attaching any decoded headers from the store.
    fn finalize_stream(&mut self, stream_id: StreamId, mut stream: Http2Stream) -> Http2Stream {
        self.forget_retained(stream_id);
        if let Some(pair) = self.decoded_headers_store.remove(&stream_id) {
            stream.decoded_request_headers = pair.request;
            stream.decoded_response_headers = pair.response;
        }
        // Defensive cleanup: a malformed or aborted stream could leave a stale
        // continuation buffer behind; remove it when the stream completes. The
        // buffer holds an undecoded block whose dynamic-table insertions the
        // peer's encoder applied, so dropping it resets the decoder like every
        // other drop path rather than leaving a stale table behind.
        if let Some(buffer) = self.continuation_buffers.remove(&stream_id) {
            self.reset_hpack_decoder(stream_id.connection_id, buffer.direction);
        }
        self.finish_sse(stream_id, &mut stream);
        self.last_activity.pop(&stream_id);
        stream
    }

    fn finalize_completed(&mut self, stream_id: StreamId, stream: Http2Stream) -> Http2Stream {
        metrics::counter!("agentsight_http_conn_removed_total", "reason" => "completed", "state" => "http2_stream").increment(1);
        let wire_ended = stream
            .response_data_frames
            .last()
            .or(stream.response_headers.as_ref())
            .is_some_and(ParsedHttp2Frame::has_end_stream);
        let stream = self.finalize_stream(stream_id, stream);
        if !wire_ended {
            self.retire_stream(stream_id);
        }
        stream
    }

    /// Drop streams that have been idle longer than `idle_timeout` and, as a
    /// safety net, any partial stream whose retained payload exceeds
    /// `max_stream_bytes`.
    ///
    /// Completed streams are returned to the caller and are never retained
    /// here, so this sweep only bounds partial aggregation state. The HTTP/1
    /// aggregator runs an equivalent sweep on the same periodic tick.
    pub fn evict_idle_and_oversized(&mut self) {
        self.tick(Instant::now());
    }

    pub(crate) fn tick(&mut self, now: Instant) {
        let timeout = self.idle_timeout;

        let idle: Vec<StreamId> = self
            .last_activity
            .iter()
            .filter_map(|(stream_id, seen)| {
                (!timeout.is_zero() && now.saturating_duration_since(*seen) >= timeout)
                    .then_some(*stream_id)
            })
            .collect();
        let oversized: Vec<StreamId> = self
            .streams
            .iter()
            .filter(|(_, state)| state.buffered_bytes() > self.max_stream_bytes)
            .map(|(stream_id, _)| *stream_id)
            .collect();

        for id in idle {
            self.abandon_stream(id, crate::aggregator::RemoveReason::HardTimeout);
        }
        for id in oversized {
            self.abandon_stream(id, crate::aggregator::RemoveReason::OverBudget);
        }
    }

    /// Apply a deferred `END_STREAM` once the trailing `CONTINUATION` sequence finishes.
    fn complete_deferred_end_stream(
        &mut self,
        stream_id: StreamId,
        direction: StreamDirection,
        end_timestamp_ns: u64,
        completed: &mut Vec<Http2Stream>,
    ) {
        let Some(state) = self.streams.pop(&stream_id) else {
            return;
        };
        match (state, direction) {
            (
                Http2StreamState::WaitingRequestData {
                    request_headers,
                    request_data_frames,
                },
                StreamDirection::Request,
            ) => {
                self.insert_stream_state(
                    stream_id,
                    Http2StreamState::RequestComplete {
                        request_headers,
                        request_data_frames,
                    },
                );
            }
            (
                Http2StreamState::ReceivingResponse {
                    request_headers,
                    request_data_frames,
                    response_headers,
                    response_data_frames,
                },
                StreamDirection::Response,
            ) => {
                let mut stream = Http2Stream::new(
                    stream_id,
                    request_headers
                        .as_ref()
                        .map(|h| h.source_event.timestamp_ns)
                        .unwrap_or(end_timestamp_ns),
                );
                stream.request_headers = request_headers;
                stream.request_data_frames = request_data_frames;
                stream.request_complete = true;
                stream.response_headers = response_headers;
                stream.response_data_frames = response_data_frames;
                stream.response_complete = true;
                stream.end_timestamp_ns = end_timestamp_ns;
                let stream = self.finalize_completed(stream_id, stream);
                completed.push(stream);
            }
            (other, _) => {
                self.insert_stream_state(stream_id, other);
            }
        }
    }

    /// Whether the response body is compressed according to its headers or
    /// magic prefix (when stateful HPACK could not resolve dynamic headers).
    ///
    /// Compressed DATA payloads cannot be scanned as plaintext SSE markers
    /// (`data: [DONE]`), since compressed bytes can legitimately contain those
    /// literal bytes mid-stream (for example in a stored gzip block).
    fn response_is_compressed(
        &self,
        stream_id: &StreamId,
        response_headers: Option<&ParsedHttp2Frame>,
        prior_data_frames: &[ParsedHttp2Frame],
        current_payload: &[u8],
    ) -> bool {
        if let Some(headers) = self
            .decoded_headers_store
            .get(stream_id)
            .and_then(|pair| pair.response.as_ref())
            .filter(|headers| {
                // An interim 1xx block (e.g. 103 Early Hints) never carries the
                // final body's content-encoding; if the real final HEADERS block
                // failed stateful HPACK decoding, fall through to magic/stateless
                // checks instead of trusting the stale 1xx headers.
                !headers
                    .iter()
                    .any(|(name, value)| name == ":status" && value.starts_with('1'))
            })
        {
            return join_header_values(
                headers
                    .iter()
                    .filter(|(header, _)| header.eq_ignore_ascii_case("content-encoding"))
                    .map(|(_, value)| value.as_str()),
            )
            .is_some_and(|encoding| has_non_identity_coding(&encoding));
        }
        // Mirror `decompress_body()` / `SseStream::new()`: when mid-connection
        // HPACK leaves `content-encoding` unresolved in the dynamic table,
        // gzip (`1f 8b`) and zstd (`28 b5 2f fd`) prefixes still identify a
        // compressed stream, even when split across DATA frame boundaries.
        let mut magic = [0u8; 4];
        let mut magic_len = 0usize;
        for chunk in prior_data_frames
            .iter()
            .map(|frame| strip_data_padding(frame.payload(), frame.flags))
            .chain(std::iter::once(current_payload))
        {
            let take = chunk.len().min(magic.len() - magic_len);
            magic[magic_len..magic_len + take].copy_from_slice(&chunk[..take]);
            magic_len += take;
            if magic_len == magic.len() {
                break;
            }
        }
        if (magic_len >= 2 && magic[..2] == [0x1f, 0x8b])
            || (magic_len == 4 && magic == [0x28, 0xb5, 0x2f, 0xfd])
        {
            return true;
        }
        response_headers
            .and_then(|frame| {
                let raw = frame.decode_headers_stateless();
                join_header_values(
                    raw.iter()
                        .filter(|(header, _)| header.eq_ignore_ascii_case("content-encoding"))
                        .filter_map(|(_, value)| value.as_deref()),
                )
            })
            .is_some_and(|encoding| has_non_identity_coding(&encoding))
    }

    /// Process a single frame within the context of a stream state.
    fn process_frame_in_state(
        &self,
        state: Http2StreamState,
        frame: ParsedHttp2Frame,
        direction: StreamDirection,
        stream_id: &StreamId,
    ) -> Http2StreamState {
        log::debug!(
            "Processing http/2 frame in state: {}, stream_id: {:?}",
            state.state_name(),
            stream_id
        );
        let header_ended_stream = frame.has_end_stream()
            && (frame.has_end_headers() || !self.continuation_buffers.contains_key(stream_id));
        match state {
            Http2StreamState::WaitingRequestData {
                mut request_headers,
                mut request_data_frames,
            } => {
                if direction == StreamDirection::Request {
                    if frame.is_headers() {
                        // A second request-direction HEADERS is trailers (RFC
                        // 7540 §8.1): the initial request headers stay
                        // authoritative.
                        if request_headers.is_none() {
                            request_headers = Some(frame.clone());
                        }
                        if header_ended_stream {
                            // Request is complete (no body)
                            return Http2StreamState::RequestComplete {
                                request_headers,
                                request_data_frames,
                            };
                        }
                    } else if frame.is_data() {
                        request_data_frames.push(frame.clone());
                        if frame.has_end_stream() {
                            // Request is complete
                            return Http2StreamState::RequestComplete {
                                request_headers,
                                request_data_frames,
                            };
                        }
                    }
                    // Continue waiting for more request data
                    Http2StreamState::WaitingRequestData {
                        request_headers,
                        request_data_frames,
                    }
                } else if request_headers.is_some() {
                    // A server may answer before the client has sent the whole
                    // request (RFC 7540 §8.1) — a gateway rejecting an upload
                    // with 429/413/401 does exactly that. The request head we
                    // already captured is enough to aggregate the response, so
                    // re-enter through `RequestComplete` instead of dropping
                    // the frame: dropping it lost the whole call, because the
                    // client then aborts the upload with RST_STREAM and no
                    // later frame ever completed the stream.
                    self.process_frame_in_state(
                        Http2StreamState::RequestComplete {
                            request_headers,
                            request_data_frames,
                        },
                        frame,
                        direction,
                        stream_id,
                    )
                } else {
                    // No request head at all (response-only capture): keep
                    // waiting, there is nothing to pair the answer with yet.
                    Http2StreamState::WaitingRequestData {
                        request_headers,
                        request_data_frames,
                    }
                }
            }

            Http2StreamState::RequestComplete {
                request_headers,
                request_data_frames,
            } => {
                if direction == StreamDirection::Response {
                    let mut response_headers = None;
                    let mut response_data_frames = Vec::new();

                    if frame.is_headers() {
                        response_headers = Some(frame.clone());
                        if header_ended_stream {
                            // Response is complete (no body)
                            let mut stream = Http2Stream::new(
                                *stream_id,
                                request_headers
                                    .as_ref()
                                    .map(|h| h.source_event.timestamp_ns)
                                    .unwrap_or(frame.source_event.timestamp_ns),
                            );
                            stream.request_headers = request_headers;
                            stream.request_data_frames = request_data_frames;
                            stream.request_complete = true;
                            stream.response_headers = response_headers;
                            stream.response_complete = true;
                            stream.end_timestamp_ns = frame.source_event.timestamp_ns;
                            return Http2StreamState::Complete(stream);
                        }
                    } else if frame.is_data() {
                        let payload = strip_data_padding(frame.payload(), frame.flags);
                        let sse_ended = response_sse_stream_ended(payload)
                            && !self.response_is_compressed(
                                stream_id,
                                response_headers.as_ref(),
                                &[],
                                payload,
                            );
                        response_data_frames.push(frame.clone());
                        if frame.has_end_stream() || sse_ended {
                            // Response is complete
                            let mut stream = Http2Stream::new(
                                *stream_id,
                                request_headers
                                    .as_ref()
                                    .map(|h| h.source_event.timestamp_ns)
                                    .unwrap_or(frame.source_event.timestamp_ns),
                            );
                            stream.request_headers = request_headers;
                            stream.request_data_frames = request_data_frames;
                            stream.request_complete = true;
                            stream.response_headers = response_headers;
                            stream.response_data_frames = response_data_frames;
                            stream.response_complete = true;
                            stream.end_timestamp_ns = frame.source_event.timestamp_ns;
                            return Http2StreamState::Complete(stream);
                        }
                    }

                    // Continue receiving response data
                    Http2StreamState::ReceivingResponse {
                        request_headers,
                        request_data_frames,
                        response_headers,
                        response_data_frames,
                    }
                } else {
                    // Stay in request complete state
                    Http2StreamState::RequestComplete {
                        request_headers,
                        request_data_frames,
                    }
                }
            }

            Http2StreamState::ReceivingResponse {
                request_headers,
                request_data_frames,
                mut response_headers,
                mut response_data_frames,
            } => {
                if direction == StreamDirection::Response {
                    if frame.is_headers() {
                        // A second response HEADERS is trailers: the initial
                        // response headers carry the content-* metadata the
                        // body decode depends on, so they stay authoritative.
                        if response_headers.is_none() {
                            response_headers = Some(frame.clone());
                        }
                        if header_ended_stream {
                            // Response is complete
                            let mut stream = Http2Stream::new(
                                *stream_id,
                                request_headers
                                    .as_ref()
                                    .map(|h| h.source_event.timestamp_ns)
                                    .unwrap_or(frame.source_event.timestamp_ns),
                            );
                            stream.request_headers = request_headers;
                            stream.request_data_frames = request_data_frames;
                            stream.request_complete = true;
                            stream.response_headers = response_headers;
                            stream.response_data_frames = response_data_frames;
                            stream.response_complete = true;
                            stream.end_timestamp_ns = frame.source_event.timestamp_ns;
                            return Http2StreamState::Complete(stream);
                        }
                    } else if frame.is_data() {
                        let payload = strip_data_padding(frame.payload(), frame.flags);
                        let sse_ended = response_sse_stream_ended(payload)
                            && !self.response_is_compressed(
                                stream_id,
                                response_headers.as_ref(),
                                &response_data_frames,
                                payload,
                            );
                        response_data_frames.push(frame.clone());
                        if frame.has_end_stream() || sse_ended {
                            // Response is complete
                            let mut stream = Http2Stream::new(
                                *stream_id,
                                request_headers
                                    .as_ref()
                                    .map(|h| h.source_event.timestamp_ns)
                                    .unwrap_or(frame.source_event.timestamp_ns),
                            );
                            stream.request_headers = request_headers;
                            stream.request_data_frames = request_data_frames;
                            stream.request_complete = true;
                            stream.response_headers = response_headers;
                            stream.response_data_frames = response_data_frames;
                            stream.response_complete = true;
                            stream.end_timestamp_ns = frame.source_event.timestamp_ns;
                            return Http2StreamState::Complete(stream);
                        }
                    }
                }
                // Continue receiving response data
                Http2StreamState::ReceivingResponse {
                    request_headers,
                    request_data_frames,
                    response_headers,
                    response_data_frames,
                }
            }

            Http2StreamState::Complete(stream) => {
                // Stream already complete, shouldn't receive more frames
                Http2StreamState::Complete(stream)
            }
        }
    }

    /// Check if there are any pending streams
    pub fn has_pending(&self) -> bool {
        !self.streams.is_empty()
    }

    /// Get count of active streams
    pub fn active_stream_count(&self) -> usize {
        self.streams.len()
    }

    /// Clear all streams
    pub fn clear(&mut self) {
        self.streams.clear();
        self.completed_streams.clear();
        self.ready.clear();
        self.sse_streams.clear();
        self.closed_streams.clear();
        self.retained.clear();
        self.retained_hpack.clear();
        self.retained_metrics = ConnectionMetrics::default();
        self.hpack_states.clear();
        self.continuation_buffers.clear();
        self.decoded_headers_store.clear();
        self.last_activity.clear();
    }

    /// Drain all pending streams and return them as completed
    /// Useful for shutdown or forced completion
    pub fn drain_pending(&mut self) -> Vec<Http2Stream> {
        let mut result = Vec::new();

        // Move all streams from LRU cache
        while let Some((stream_id, state)) = self.streams.pop_lru() {
            self.last_activity.pop(&stream_id);
            if let Some(stream) = self.stream_from_state(state, stream_id) {
                result.push(self.finalize_stream(stream_id, stream));
            } else {
                self.discard_side_state(stream_id);
            }
        }

        result
    }

    /// Convert a stream state to a Http2Stream if possible
    fn stream_from_state(
        &self,
        state: Http2StreamState,
        stream_id: StreamId,
    ) -> Option<Http2Stream> {
        match state {
            Http2StreamState::Complete(stream) => Some(stream),
            Http2StreamState::RequestComplete {
                request_headers,
                request_data_frames,
            } => {
                let timestamp_ns = request_headers
                    .as_ref()
                    .map(|h| h.source_event.timestamp_ns)
                    .unwrap_or_else(|| {
                        request_data_frames
                            .first()
                            .map(|f| f.source_event.timestamp_ns)
                            .unwrap_or(0)
                    });
                let mut stream = Http2Stream::new(stream_id, timestamp_ns);
                stream.request_headers = request_headers;
                stream.request_data_frames = request_data_frames;
                stream.request_complete = true;
                Some(stream)
            }
            Http2StreamState::ReceivingResponse {
                request_headers,
                request_data_frames,
                response_headers,
                response_data_frames,
            } => {
                let timestamp_ns = request_headers
                    .as_ref()
                    .map(|h| h.source_event.timestamp_ns)
                    .unwrap_or_else(|| {
                        request_data_frames
                            .first()
                            .map(|f| f.source_event.timestamp_ns)
                            .unwrap_or(0)
                    });
                let mut stream = Http2Stream::new(stream_id, timestamp_ns);
                stream.request_headers = request_headers;
                stream.request_data_frames = request_data_frames;
                stream.request_complete = true;
                stream.response_headers = response_headers;
                stream.response_data_frames = response_data_frames;
                Some(stream)
            }
            Http2StreamState::WaitingRequestData { .. } => None,
        }
    }
}

/// Convert Http2Stream to AggregatedResult
impl From<Http2Stream> for AggregatedResult {
    fn from(stream: Http2Stream) -> Self {
        AggregatedResult::Http2StreamComplete(stream)
    }
}

impl ToChromeTraceEvent for Http2Stream {
    fn to_chrome_trace_events(&self) -> Vec<ChromeTraceEvent> {
        let mut events = Vec::new();
        let ts_us = ns_to_us(self.start_timestamp_ns);
        let dur_us = ns_to_us(
            self.end_timestamp_ns
                .saturating_sub(self.start_timestamp_ns),
        );
        const MIN_DUR_US: u64 = 1_000;
        let actual_dur = dur_us.max(MIN_DUR_US);

        // Create a single complete event representing the entire stream
        let stream_event = ChromeTraceEvent::complete(
            format!("HTTP/2 stream={}", self.stream_id.stream_id),
            "http2.stream",
            self.stream_id.connection_id.pid,
            0, // tid not available at stream level
            ts_us,
            actual_dur,
        );

        events.push(stream_event);

        // Add events for individual frames
        if let Some(ref headers) = self.request_headers {
            events.extend(headers.to_chrome_trace_events());
        }
        for frame in &self.request_data_frames {
            events.extend(frame.to_chrome_trace_events());
        }
        if let Some(ref headers) = self.response_headers {
            events.extend(headers.to_chrome_trace_events());
        }
        for frame in &self.response_data_frames {
            events.extend(frame.to_chrome_trace_events());
        }

        events
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::probes::sslsniff::SslEvent;
    use hpack::Encoder;
    use std::rc::Rc;

    #[test]
    fn with_capacity_zero_does_not_panic() {
        // Regression: capacity 0 used to unwrap on NonZeroUsize::new and
        // panic; it must clamp to one instead.
        let mut aggregator = Http2StreamAggregator::with_capacity(0);
        assert!(aggregator.process_frames(Vec::new()).is_empty());
    }

    #[test]
    fn oversized_stream_is_dropped_at_insert() {
        // Regression: DATA frames were buffered without any size check, so a
        // stream that never reaches END_STREAM grew for the process lifetime.
        const LIMIT: usize = 4096;
        let mut aggregator = Http2StreamAggregator::with_limits(8, LIMIT, Duration::from_secs(60));

        aggregator.process_frames(vec![create_test_frame(
            1,
            1,
            0x04,
            b":method: POST".to_vec(),
            create_test_event(1234, 0x1000, 1, 1000),
        )]);
        for i in 0..16 {
            aggregator.process_frames(vec![create_test_frame(
                1,
                0,
                0x00,
                vec![b'x'; 1024],
                create_test_event(1234, 0x1000, 1, 2000 + i),
            )]);
        }

        let metrics = aggregator.metrics();
        assert!(
            metrics.pending_connection_bytes <= LIMIT,
            "a partial stream must not retain more than max_stream_bytes: {} > {}",
            metrics.pending_connection_bytes,
            LIMIT
        );
        assert!(
            metrics.eviction_count > 0,
            "oversized frames must evict the stream instead of accumulating"
        );
    }

    #[test]
    fn idle_stream_is_dropped_by_eviction_sweep() {
        let mut aggregator = Http2StreamAggregator::with_limits(
            8,
            DEFAULT_MAX_STREAM_BYTES,
            Duration::from_millis(50),
        );
        aggregator.process_frames(vec![create_test_frame(
            1,
            0,
            0x00,
            b"partial".to_vec(),
            create_test_event(1234, 0x1000, 1, 1000),
        )]);
        assert_eq!(aggregator.active_stream_count(), 1);

        // A fresh stream survives the sweep.
        aggregator.evict_idle_and_oversized();
        assert_eq!(aggregator.active_stream_count(), 1);

        std::thread::sleep(Duration::from_millis(60));
        aggregator.evict_idle_and_oversized();
        assert_eq!(aggregator.active_stream_count(), 0);
        assert_eq!(aggregator.eviction_count, 1);
        assert_eq!(aggregator.metrics().pending_connection_bytes, 0);
    }

    #[test]
    fn eviction_sweep_keeps_completed_stream_side_state_clean() {
        // The sweep must release the continuation and decoded-header side maps
        // of the streams it drops, not just the frame buffers.
        let connection_id = ConnectionId {
            pid: 1234,
            ssl_ptr: 0x1000,
        };
        let mut aggregator = Http2StreamAggregator::with_limits(
            8,
            DEFAULT_MAX_STREAM_BYTES,
            Duration::from_millis(50),
        );
        aggregator.process_frames(vec![create_test_frame(
            1,
            1,
            0x00,
            b"fragment".to_vec(),
            create_test_event(connection_id.pid, connection_id.ssl_ptr, 1, 1000),
        )]);
        let stream_id = StreamId::new(connection_id, 1);
        aggregator
            .decoded_headers_store
            .insert(stream_id, DecodedHeadersPair::default());
        assert!(aggregator.continuation_buffers.contains_key(&stream_id));

        std::thread::sleep(Duration::from_millis(60));
        aggregator.evict_idle_and_oversized();

        assert!(!aggregator.continuation_buffers.contains_key(&stream_id));
        assert!(!aggregator.decoded_headers_store.contains_key(&stream_id));
        assert!(aggregator.last_activity.get(&stream_id).is_none());
    }

    fn create_test_event(pid: u32, ssl_ptr: u64, rw: i32, timestamp_ns: u64) -> Rc<SslEvent> {
        Rc::new(SslEvent {
            source: 0,
            timestamp_ns,
            delta_ns: 0,
            pid,
            tid: 1,
            uid: 0,
            len: 0,
            rw,
            comm: "test".to_string(),
            buf: Vec::new(),
            is_handshake: false,
            ssl_ptr,
        })
    }

    fn create_test_frame(
        stream_id: u32,
        frame_type: u8,
        flags: u8,
        payload: Vec<u8>,
        event: Rc<SslEvent>,
    ) -> ParsedHttp2Frame {
        let payload_offset = 9; // Skip frame header
        let payload_len = payload.len();

        // Create a new event with the payload in buf
        let mut buf = Vec::with_capacity(9 + payload_len);
        // Frame header
        buf.push(((payload_len >> 16) & 0xFF) as u8);
        buf.push(((payload_len >> 8) & 0xFF) as u8);
        buf.push((payload_len & 0xFF) as u8);
        buf.push(frame_type);
        buf.push(flags);
        buf.push(((stream_id >> 24) & 0x7F) as u8);
        buf.push(((stream_id >> 16) & 0xFF) as u8);
        buf.push(((stream_id >> 8) & 0xFF) as u8);
        buf.push((stream_id & 0xFF) as u8);
        // Payload
        buf.extend_from_slice(&payload);

        let event_with_buf = Rc::new(SslEvent {
            source: event.source,
            timestamp_ns: event.timestamp_ns,
            delta_ns: event.delta_ns,
            pid: event.pid,
            tid: event.tid,
            uid: event.uid,
            len: buf.len() as u32,
            rw: event.rw,
            comm: event.comm.clone(),
            buf,
            is_handshake: event.is_handshake,
            ssl_ptr: event.ssl_ptr,
        });

        ParsedHttp2Frame {
            frame_type: Http2FrameType::from_u8(frame_type),
            flags,
            stream_id,
            payload_offset,
            payload_len,
            source_event: event_with_buf,
        }
    }

    #[test]
    fn test_stream_direction_from_rw() {
        assert_eq!(StreamDirection::from_rw(1), StreamDirection::Request);
        assert_eq!(StreamDirection::from_rw(0), StreamDirection::Response);
    }

    #[test]
    fn first_output_timestamp_uses_meaningful_data_frame_timestamp() {
        let mut stream =
            Http2Stream::new(StreamId::new(ConnectionId { pid: 1, ssl_ptr: 1 }, 1), 100);
        let events = [
            (100, br#"data: {"type":"response.created"}"#.to_vec()),
            (
                200,
                br#"data: {"type":"response.output_text.delta","delta":""}"#.to_vec(),
            ),
            (
                300,
                br#"data: {"type":"response.output_text.delta","delta":"hello"}"#.to_vec(),
            ),
            (
                400,
                br#"data: {"type":"response.output_text.done","text":"hello"}"#.to_vec(),
            ),
        ];
        for (timestamp_ns, mut payload) in events {
            payload.extend_from_slice(&[10, 10]);
            stream.response_data_frames.push(create_test_frame(
                1,
                0,
                0,
                payload,
                create_test_event(1234, 0x1000, 0, timestamp_ns),
            ));
        }

        assert_eq!(stream.first_output_timestamp_ns(), Some(300));
    }

    #[test]
    fn first_output_timestamp_handles_meaningful_event_split_across_data_frames() {
        let mut stream =
            Http2Stream::new(StreamId::new(ConnectionId { pid: 1, ssl_ptr: 1 }, 1), 100);
        let first_payload = b"data: {\"type\":\"response.created\"}\n\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"hel".to_vec();
        let second_payload = b"lo\"}\n\n".to_vec();

        // The first DATA frame has a complete metadata event, but the
        // meaningful event is still incomplete and must not be counted.
        let first_body = std::str::from_utf8(&first_payload).unwrap();
        let first_parse = SSEParser::parse_stream(first_body);
        assert_eq!(first_parse.events.len(), 1);
        assert!(first_parse.events.iter().all(|event| {
            let value = serde_json::from_str::<serde_json::Value>(&event.data).ok();
            !event_has_meaningful_output(value.as_ref())
        }));

        stream.response_data_frames.push(create_test_frame(
            1,
            0,
            0,
            first_payload,
            create_test_event(1234, 0x1000, 0, 200),
        ));
        stream.response_data_frames.push(create_test_frame(
            1,
            0,
            0,
            second_payload,
            create_test_event(1234, 0x1000, 0, 400),
        ));

        // Re-parsing the accumulated body after frame 2 must attribute the
        // first complete meaningful event to frame 2, not the metadata frame.
        assert_eq!(stream.first_output_timestamp_ns(), Some(400));
    }

    #[test]
    fn first_output_timestamp_keeps_the_frame_that_completed_the_event() {
        // The frame boundary splits a multi-byte character, which used to make
        // the whole frame undecodable. The meaningful event was complete before
        // the split, so this frame carries the time to first output.
        let mut stream =
            Http2Stream::new(StreamId::new(ConnectionId { pid: 1, ssl_ptr: 1 }, 1), 100);
        let mut first_payload =
            b"data: {\"type\":\"response.output_text.delta\",\"delta\":\"hi\"}\n\n".to_vec();
        // First byte of 'é' (0xC3 0xA9) arrives here, the second in frame 2.
        first_payload.push(0xC3);
        let second_payload = vec![0xA9, b'\n'];

        stream.response_data_frames.push(create_test_frame(
            1,
            0,
            0,
            first_payload,
            create_test_event(1234, 0x1000, 0, 200),
        ));
        stream.response_data_frames.push(create_test_frame(
            1,
            0,
            0,
            second_payload,
            create_test_event(1234, 0x1000, 0, 400),
        ));

        assert_eq!(stream.first_output_timestamp_ns(), Some(200));
    }

    #[test]
    fn first_output_timestamp_is_none_without_meaningful_data_frame() {
        let mut stream =
            Http2Stream::new(StreamId::new(ConnectionId { pid: 1, ssl_ptr: 1 }, 1), 100);
        let mut payload = br#"data: {"type":"response.output_text.done","text":"final"}"#.to_vec();
        payload.extend_from_slice(&[10, 10]);
        stream.response_data_frames.push(create_test_frame(
            1,
            0,
            0,
            payload,
            create_test_event(1234, 0x1000, 0, 500),
        ));

        assert_eq!(stream.first_output_timestamp_ns(), None);
    }

    /// Compact SSE stores already-decoded event frames in
    /// `response_data_frames`, but the original `content-encoding` header
    /// survives on the stream. Refusing every encoded stream skipped the
    /// timestamp for every compressed HTTP/2 capture even though nothing
    /// compressed remained.
    #[test]
    fn first_output_timestamp_reads_decoded_compressed_streams() {
        let mut stream =
            Http2Stream::new(StreamId::new(ConnectionId { pid: 1, ssl_ptr: 1 }, 1), 100);
        stream.decoded_response_headers =
            Some(vec![("content-encoding".to_string(), "gzip".to_string())]);
        stream.response_body_decoded = true;
        let mut payload = br#"data: {"type":"response.output_text.delta","delta":"hi"}"#.to_vec();
        payload.extend_from_slice(&[10, 10]);
        stream.response_data_frames.push(create_test_frame(
            1,
            0,
            0,
            payload,
            create_test_event(1234, 0x1000, 0, 300),
        ));

        assert_eq!(stream.first_output_timestamp_ns(), Some(300));
    }

    /// Undecoded frames still cannot be mapped back to event boundaries, so
    /// the encoding guard must keep applying to them.
    #[test]
    fn first_output_timestamp_still_rejects_undecoded_compressed_frames() {
        let mut stream =
            Http2Stream::new(StreamId::new(ConnectionId { pid: 1, ssl_ptr: 1 }, 1), 100);
        stream.decoded_response_headers =
            Some(vec![("content-encoding".to_string(), "gzip".to_string())]);
        let mut payload = br#"data: {"type":"response.output_text.delta","delta":"hi"}"#.to_vec();
        payload.extend_from_slice(&[10, 10]);
        stream.response_data_frames.push(create_test_frame(
            1,
            0,
            0,
            payload,
            create_test_event(1234, 0x1000, 0, 300),
        ));

        assert_eq!(stream.first_output_timestamp_ns(), None);
    }

    // ─── SSE terminator completion (HTTP/2 counterpart of the chunked
    // synthetic done marker in parser::unified) ─────────────────────────────

    /// Drive one request/response exchange and return the completed streams.
    ///
    /// `resp_data` are response DATA payloads with their END_STREAM flag, applied
    /// in order, so a test can withhold END_STREAM the way a client that exits on
    /// `[DONE]` does.
    fn run_exchange(resp_data: &[(&[u8], bool)]) -> Vec<Http2Stream> {
        let mut aggregator = Http2StreamAggregator::new();

        // Request: HEADERS with END_STREAM, so the stream reaches RequestComplete.
        let completed = aggregator.process_frames(vec![create_test_frame(
            1,
            1,
            0x05,
            b":method: POST\n:path: /v1/chat/completions".to_vec(),
            create_test_event(1234, 0x1000, 1, 1000),
        )]);
        assert!(completed.is_empty(), "response has not started yet");

        // Response HEADERS without END_STREAM: a body follows.
        let mut completed = aggregator.process_frames(vec![create_test_frame(
            1,
            1,
            0x04,
            b":status: 200".to_vec(),
            create_test_event(1234, 0x1000, 0, 2000),
        )]);

        for (i, (payload, end_stream)) in resp_data.iter().enumerate() {
            let flags = if *end_stream { 0x01 } else { 0x00 };
            completed.extend(aggregator.process_frames(vec![create_test_frame(
                1,
                0,
                flags,
                payload.to_vec(),
                create_test_event(1234, 0x1000, 0, 3000 + i as u64),
            )]));
        }
        completed
    }

    #[test]
    fn sse_done_completes_stream_without_end_stream() {
        // The regression this exists for: the client stops reading at `[DONE]`, so
        // END_STREAM never arrives and the stream used to stall forever.
        let completed = run_exchange(&[
            (
                b"data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\n",
                false,
            ),
            (b"data: [DONE]\n\n", false),
        ]);
        assert_eq!(completed.len(), 1, "[DONE] must close the stream");
        let stream = &completed[0];
        assert!(stream.response_complete);
        assert_eq!(
            stream.response_data_frames.len(),
            2,
            "the terminator frame is part of the body, not dropped"
        );
    }

    #[test]
    fn end_stream_still_completes_without_sse_terminator() {
        // Guards the pre-existing path: a plain JSON response has no `[DONE]` and
        // must still complete on END_STREAM alone, at exactly that frame.
        let completed = run_exchange(&[
            (b"{\"usage\":{\"prompt_tokens\":7", false),
            (b",\"completion_tokens\":3}}", true),
        ]);
        assert_eq!(completed.len(), 1);
        assert_eq!(completed[0].response_data_frames.len(), 2);
    }

    #[test]
    fn body_without_terminator_stays_open() {
        // Neither END_STREAM nor `[DONE]`: the stream must keep collecting rather
        // than be closed on a guess.
        let completed = run_exchange(&[
            (b"data: {\"delta\":\"a\"}\n\n", false),
            (b"data: {\"delta\":\"b\"}\n\n", false),
        ]);
        assert!(completed.is_empty());
    }

    #[test]
    fn anthropic_terminator_is_left_to_end_stream() {
        // Anthropic streams close on END_STREAM today. `message_stop` is
        // deliberately not treated as a terminator here, so their completion point
        // is unchanged: the first two frames must not complete the stream.
        let completed = run_exchange(&[
            (
                b"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
                false,
            ),
            (b"data: {\"type\":\"message_stop\"}\n\n", false),
            (b"", true),
        ]);
        assert_eq!(
            completed.len(),
            1,
            "completes on END_STREAM, not on message_stop"
        );
        assert_eq!(
            completed[0].response_data_frames.len(),
            3,
            "all three frames were collected before END_STREAM closed it"
        );
    }

    #[test]
    fn sse_terminator_detection_boundaries() {
        assert!(response_sse_stream_ended(b"data: [DONE]\n\n"));
        assert!(response_sse_stream_ended(b"data:[DONE]\n\n"));
        assert!(response_sse_stream_ended(b"data: [END]\n\n"));
        // Embedded in a multi-event frame, not just at the end.
        assert!(response_sse_stream_ended(
            b"data: {\"a\":1}\n\ndata: [DONE]\n\n"
        ));
        // A payload merely mentioning the token is not a terminator.
        assert!(!response_sse_stream_ended(
            b"data: {\"text\":\"the [DONE] marker\"}\n\n"
        ));
        assert!(!response_sse_stream_ended(b"data: {\"delta\":\"x\"}\n\n"));
        assert!(!response_sse_stream_ended(b""));
        // Model output whose content is the literal terminator text must NOT
        // close the stream — the `data: [DONE]` sits mid-JSON, not at a line
        // start. This is the false-positive the line-boundary check prevents.
        assert!(!response_sse_stream_ended(
            b"data: {\"choices\":[{\"delta\":{\"content\":\"data: [DONE]\"}}]}\n\n"
        ));
    }

    #[test]
    fn test_aggregator_process_request_response() {
        let mut aggregator = Http2StreamAggregator::new();
        let _conn_id = ConnectionId {
            pid: 1234,
            ssl_ptr: 0x1000,
        };

        // Create request HEADERS frame (rw=1, write) with END_STREAM (no body)
        let req_event = create_test_event(1234, 0x1000, 1, 1000);
        let req_headers = create_test_frame(
            1,    // stream_id
            1,    // HEADERS
            0x05, // END_HEADERS | END_STREAM - request has no body
            b":method: POST\n:path: /api/test".to_vec(),
            req_event,
        );

        // Process request
        let completed = aggregator.process_frames(vec![req_headers]);
        assert!(completed.is_empty()); // Request complete but waiting for response
        assert_eq!(aggregator.active_stream_count(), 1);

        // Create response HEADERS frame (rw=0, read)
        let resp_event = create_test_event(1234, 0x1000, 0, 2000);
        let resp_headers = create_test_frame(
            1,    // stream_id
            1,    // HEADERS
            0x05, // END_HEADERS | END_STREAM
            b":status: 200".to_vec(),
            resp_event,
        );

        // Process response
        let completed = aggregator.process_frames(vec![resp_headers]);
        assert_eq!(completed.len(), 1);

        let stream = &completed[0];
        assert_eq!(stream.stream_id.stream_id, 1);
        assert!(stream.request_complete);
        assert!(stream.response_complete);
        assert!(stream.is_complete());
    }

    #[test]
    fn test_aggregator_with_data_frames() {
        let mut aggregator = Http2StreamAggregator::new();

        // Request HEADERS (no END_STREAM, expecting body) - rw=1 for request
        let req_event = create_test_event(1234, 0x1000, 1, 1000);
        let req_headers = create_test_frame(1, 1, 0x04, vec![], req_event.clone());

        // Request DATA with END_STREAM
        let req_data = create_test_frame(1, 0, 0x01, b"{\"key\":\"value\"}".to_vec(), req_event);

        // Process request
        let completed = aggregator.process_frames(vec![req_headers, req_data]);
        assert!(completed.is_empty()); // Still waiting for response

        // Response HEADERS with END_STREAM (no body) - rw=0 for response
        let resp_event = create_test_event(1234, 0x1000, 0, 2000);
        let resp_headers = create_test_frame(1, 1, 0x05, b":status: 200".to_vec(), resp_event);

        let completed = aggregator.process_frames(vec![resp_headers]);
        assert_eq!(completed.len(), 1);

        let stream = &completed[0];
        assert_eq!(stream.request_data_frames.len(), 1);
        assert_eq!(stream.response_data_frames.len(), 0);
    }

    /// RFC 7540 §8.1 lets a server answer before the client has sent the whole
    /// request — the shape of a gateway rejecting an upload (429/413/401) — so a
    /// response frame that arrives while the request body is still in flight
    /// must not be discarded. Dropping it lost the call: the response frames
    /// were gone, and the stream sat in `WaitingRequestData` until LRU eviction
    /// because the client aborts such an upload with RST_STREAM. The HTTP/1
    /// aggregator completes the pending request in the same situation.
    #[test]
    fn test_response_before_request_end_stream_is_aggregated() {
        let mut aggregator = Http2StreamAggregator::new();

        // Request HEADERS without END_STREAM plus a DATA frame without
        // END_STREAM: the upload is still open when the answer arrives.
        let req_event = create_test_event(1234, 0x1000, 1, 1000);
        let req_headers = create_test_frame(1, 1, 0x04, vec![], req_event.clone());
        let req_data = create_test_frame(1, 0, 0x00, b"{\"key\":\"value\"}".to_vec(), req_event);
        assert!(
            aggregator
                .process_frames(vec![req_headers, req_data])
                .is_empty()
        );

        let resp_event = create_test_event(1234, 0x1000, 0, 2000);
        let mut encoder = Encoder::new();
        let encoded = encoder.encode([(b":status".as_slice(), b"429".as_slice())]);
        let resp_headers = create_test_frame(1, 1, 0x05, encoded, resp_event);

        let completed = aggregator.process_frames(vec![resp_headers]);
        assert_eq!(
            completed.len(),
            1,
            "a response that arrives before the request's END_STREAM must be aggregated"
        );
        assert_eq!(completed[0].status_code(), 429);
        assert_eq!(completed[0].request_data_frames.len(), 1);
        assert!(completed[0].request_complete);
        assert!(completed[0].response_complete);
    }

    #[test]
    fn test_metrics_include_http2_stream_payload_and_lru_evictions() {
        let mut aggregator = Http2StreamAggregator::with_capacity(1);
        let first = create_test_frame(
            1,
            0,
            0,
            b"one".to_vec(),
            create_test_event(1234, 0x1000, 1, 1000),
        );
        aggregator.process_frames(vec![first]);

        let first_metrics = aggregator.metrics();
        assert_eq!(first_metrics.pending_connection_count, 1);
        assert_eq!(first_metrics.eviction_count, 0);
        assert!(first_metrics.pending_connection_bytes >= 3);
        assert_eq!(
            first_metrics.connection_cache_bytes,
            first_metrics.pending_connection_bytes
        );

        aggregator.last_activity.put(
            StreamId::new(
                ConnectionId {
                    pid: 1234,
                    ssl_ptr: 0x1000,
                },
                1,
            ),
            Instant::now() - crate::aggregator::result::ACTIVE_CONNECTION_GRACE,
        );

        let second = create_test_frame(
            3,
            0,
            0,
            b"second".to_vec(),
            create_test_event(1234, 0x1000, 1, 2000),
        );
        aggregator.process_frames(vec![second]);

        let second_metrics = aggregator.metrics();
        assert_eq!(second_metrics.pending_connection_count, 1);
        assert_eq!(second_metrics.eviction_count, 1);
        assert_eq!(
            second_metrics.pending_connection_bytes,
            first_metrics.pending_connection_bytes + 3
        );
        assert_eq!(
            second_metrics.connection_cache_bytes,
            second_metrics.pending_connection_bytes
        );
        assert!(matches!(
            aggregator.take_ready().as_slice(),
            [crate::aggregator::AggregatedResult::Abandoned {
                reason: crate::aggregator::RemoveReason::LruEvicted,
                ..
            }]
        ));
    }

    #[test]
    fn test_metrics_include_continuation_buffer_and_cleanup_evicted_stream() {
        let mut aggregator = Http2StreamAggregator::with_capacity(1);
        let first = create_test_frame(
            1,
            1,
            0,
            b"first".to_vec(),
            create_test_event(1234, 0x1000, 1, 1000),
        );
        aggregator.process_frames(vec![first]);

        let metrics = aggregator.metrics();
        assert!(metrics.pending_connection_bytes >= 5);
        assert_eq!(
            metrics.connection_cache_bytes,
            metrics.pending_connection_bytes + 5
        );

        aggregator.last_activity.put(
            StreamId::new(
                ConnectionId {
                    pid: 1234,
                    ssl_ptr: 0x1000,
                },
                1,
            ),
            Instant::now() - crate::aggregator::result::ACTIVE_CONNECTION_GRACE,
        );

        let second = create_test_frame(
            3,
            1,
            0,
            b"next".to_vec(),
            create_test_event(1234, 0x1000, 1, 2000),
        );
        aggregator.process_frames(vec![second]);

        let metrics = aggregator.metrics();
        assert!(metrics.pending_connection_bytes >= 4);
        assert_eq!(
            metrics.connection_cache_bytes,
            metrics.pending_connection_bytes + 4
        );
        assert_eq!(metrics.eviction_count, 1);
        assert!(
            !aggregator.continuation_buffers.contains_key(&StreamId::new(
                ConnectionId {
                    pid: 1234,
                    ssl_ptr: 0x1000,
                },
                1,
            ))
        );
    }

    #[test]
    fn test_metrics_count_retained_http2_payloads_and_decoded_headers() {
        let stream_id = StreamId::new(
            ConnectionId {
                pid: 1234,
                ssl_ptr: 0x1000,
            },
            1,
        );
        let request_event = create_test_event(1234, 0x1000, 1, 1000);
        let response_event = create_test_event(1234, 0x1000, 0, 2000);
        let request_headers = create_test_frame(1, 1, 0, b"rh".to_vec(), Rc::clone(&request_event));
        let request_data = create_test_frame(1, 0, 0, b"body".to_vec(), request_event);
        let response_headers =
            create_test_frame(1, 1, 0, b"status".to_vec(), Rc::clone(&response_event));
        let response_data = create_test_frame(1, 0, 0, b"chunk".to_vec(), response_event);

        let mut aggregator = Http2StreamAggregator::with_capacity(2);
        aggregator.streams.put(
            stream_id,
            Http2StreamState::RequestComplete {
                request_headers: Some(request_headers.clone()),
                request_data_frames: vec![request_data.clone()],
            },
        );
        aggregator.refresh_retained(stream_id);
        let request_bytes = aggregator.metrics().pending_connection_bytes;
        assert!(request_bytes >= 6);

        aggregator.streams.put(
            stream_id,
            Http2StreamState::ReceivingResponse {
                request_headers: Some(request_headers.clone()),
                request_data_frames: vec![request_data.clone()],
                response_headers: Some(response_headers.clone()),
                response_data_frames: vec![response_data.clone()],
            },
        );
        aggregator.decoded_headers_store.insert(
            stream_id,
            DecodedHeadersPair {
                request: Some(vec![("x".into(), "abc".into())]),
                response: Some(vec![("y".into(), "ok".into())]),
                pending_end_stream: None,
            },
        );
        aggregator.refresh_retained(stream_id);
        let metrics = aggregator.metrics();
        assert_eq!(metrics.pending_connection_count, 1);
        assert!(metrics.pending_connection_bytes >= request_bytes + 11);
        assert!(metrics.connection_cache_bytes >= metrics.pending_connection_bytes + 7);
        assert_eq!(metrics.eviction_count, 0);

        let mut complete = Http2Stream::new(stream_id, 1000);
        complete.request_headers = Some(request_headers);
        complete.request_data_frames = vec![request_data];
        complete.response_headers = Some(response_headers);
        complete.response_data_frames = vec![response_data];
        assert_eq!(
            Http2StreamState::Complete(complete).buffered_bytes(),
            metrics.pending_connection_bytes
        );
    }

    // --- HPACK stateful decode tests ---

    #[test]
    fn data_frame_padding_is_not_part_of_the_body() {
        // RFC 7540 §6.1 allows DATA frames to be padded: the pad-length byte
        // and the padding bytes are framing, not body. They used to be
        // concatenated into the body, so a padded response was unparseable.
        let connection_id = ConnectionId {
            pid: 1234,
            ssl_ptr: 0x1000,
        };
        let event = create_test_event(connection_id.pid, connection_id.ssl_ptr, 0, 1);
        // flags 0x08 = PADDED, payload = pad_length(2) + "hi" + two pad bytes
        let frame = create_test_frame(1, 0x00, 0x08, vec![2, b'h', b'i', 0, 0], event);

        let mut stream = Http2Stream::new(StreamId::new(connection_id, 1), 0);
        assert_eq!(stream.request_body(), Vec::<u8>::new());
        stream.response_data_frames.push(frame);
        assert_eq!(stream.response_body(), b"hi".to_vec());

        // An unpadded DATA frame is unchanged.
        let plain_event = create_test_event(connection_id.pid, connection_id.ssl_ptr, 0, 2);
        stream.response_data_frames.push(create_test_frame(
            1,
            0x00,
            0x00,
            b" there".to_vec(),
            plain_event,
        ));
        assert_eq!(stream.response_body(), b"hi there".to_vec());

        // The framing must stay out of the SSE scan too: the pad-length byte
        // otherwise prefixes the body and the event is no longer recognised.
        let sse = Http2Stream::new(StreamId::new(connection_id, 2), 0);
        let mut padded_body = vec![1];
        padded_body.extend_from_slice(
            b"data: {\"type\":\"response.output_text.delta\",\"delta\":\"x\"}\n\n",
        );
        padded_body.push(0);
        let mut stream_with_sse = sse;
        stream_with_sse.response_data_frames.push(create_test_frame(
            2,
            0x00,
            0x08,
            padded_body,
            create_test_event(connection_id.pid, connection_id.ssl_ptr, 0, 33),
        ));
        assert_eq!(stream_with_sse.first_output_timestamp_ns(), Some(33));
    }

    #[test]
    fn test_stateful_hpack_decode_static_table() {
        // Use hpack::Encoder to produce valid HPACK blocks
        let mut encoder = Encoder::new();
        let headers = [
            (b":method".to_vec(), b"POST".to_vec()),
            (b":path".to_vec(), b"/v1/chat/completions".to_vec()),
            (b":scheme".to_vec(), b"https".to_vec()),
        ];
        let encoded = encoder.encode(headers.iter().map(|(n, v)| (&n[..], &v[..])));

        let mut aggregator = Http2StreamAggregator::new();
        let conn_id = ConnectionId {
            pid: 100,
            ssl_ptr: 0x2000,
        };
        let decoded = aggregator.decode_header_block(conn_id, StreamDirection::Request, &encoded);

        assert!(decoded.is_some());
        let hdrs = decoded.unwrap();
        assert_eq!(hdrs.iter().find(|(n, _)| n == ":method").unwrap().1, "POST");
        assert_eq!(
            hdrs.iter().find(|(n, _)| n == ":path").unwrap().1,
            "/v1/chat/completions"
        );
        assert_eq!(
            hdrs.iter().find(|(n, _)| n == ":scheme").unwrap().1,
            "https"
        );
    }

    #[test]
    fn test_stateful_hpack_decode_dynamic_table() {
        // Verify that the second request using dynamic table refs decodes correctly
        let mut encoder = Encoder::new();
        let conn_id = ConnectionId {
            pid: 200,
            ssl_ptr: 0x3000,
        };
        let mut aggregator = Http2StreamAggregator::new();

        // First request: headers get added to dynamic table
        let headers1 = [
            (b":method".to_vec(), b"POST".to_vec()),
            (b":path".to_vec(), b"/v1/chat/completions".to_vec()),
            (b"authorization".to_vec(), b"Bearer sk-test123".to_vec()),
        ];
        let encoded1 = encoder.encode(headers1.iter().map(|(n, v)| (&n[..], &v[..])));
        let decoded1 = aggregator.decode_header_block(conn_id, StreamDirection::Request, &encoded1);
        assert!(decoded1.is_some());

        // Second request: encoder reuses dynamic table entries (shorter encoding)
        let headers2 = [
            (b":method".to_vec(), b"POST".to_vec()),
            (b":path".to_vec(), b"/v1/chat/completions".to_vec()),
            (b"authorization".to_vec(), b"Bearer sk-test123".to_vec()),
        ];
        let encoded2 = encoder.encode(headers2.iter().map(|(n, v)| (&n[..], &v[..])));
        // Second encoding should be shorter due to dynamic table
        assert!(encoded2.len() <= encoded1.len());

        let decoded2 = aggregator.decode_header_block(conn_id, StreamDirection::Request, &encoded2);
        assert!(decoded2.is_some());
        let hdrs = decoded2.unwrap();
        assert_eq!(
            hdrs.iter().find(|(n, _)| n == ":path").unwrap().1,
            "/v1/chat/completions"
        );
        assert_eq!(
            hdrs.iter().find(|(n, _)| n == "authorization").unwrap().1,
            "Bearer sk-test123"
        );
    }

    #[test]
    fn trailers_do_not_replace_the_initial_headers() {
        // A server may end the body with a trailers HEADERS frame (END_STREAM
        // rides on the trailers, not on the last DATA). Both the frame slot
        // and the decoded-headers store kept only the most recent HEADERS per
        // direction, so the trailers replaced the initial response headers
        // and `content-encoding: gzip` disappeared — the collected body could
        // no longer be decompressed. The same overwrite exists on the request
        // side for request trailers.
        let connection_id = ConnectionId {
            pid: 900,
            ssl_ptr: 0x9000,
        };

        let mut resp_encoder = Encoder::new();
        let initial_headers = [
            (b":status".to_vec(), b"200".to_vec()),
            (b"content-encoding".to_vec(), b"gzip".to_vec()),
        ];
        let initial = resp_encoder.encode(initial_headers.iter().map(|(n, v)| (&n[..], &v[..])));
        let trailers_headers = [(b"x-checksum".to_vec(), b"abc".to_vec())];
        let trailers = resp_encoder.encode(trailers_headers.iter().map(|(n, v)| (&n[..], &v[..])));

        let mut req_encoder = Encoder::new();
        let req_initial_headers = [
            (b":method".to_vec(), b"POST".to_vec()),
            (b"content-type".to_vec(), b"application/json".to_vec()),
        ];
        let req_initial =
            req_encoder.encode(req_initial_headers.iter().map(|(n, v)| (&n[..], &v[..])));
        let req_trailers_headers = [(b"x-request-checksum".to_vec(), b"def".to_vec())];
        let req_trailers =
            req_encoder.encode(req_trailers_headers.iter().map(|(n, v)| (&n[..], &v[..])));

        let mut aggregator = Http2StreamAggregator::new();
        // Request: HEADERS (no END_STREAM) → DATA → trailers HEADERS+END_STREAM.
        aggregator.process_frames(vec![create_test_frame(
            1,
            0x01,
            0x04,
            req_initial,
            create_test_event(connection_id.pid, connection_id.ssl_ptr, 1, 1000),
        )]);
        aggregator.process_frames(vec![create_test_frame(
            1,
            0x00,
            0x00,
            b"{}".to_vec(),
            create_test_event(connection_id.pid, connection_id.ssl_ptr, 1, 1100),
        )]);
        aggregator.process_frames(vec![create_test_frame(
            1,
            0x01,
            0x05,
            req_trailers,
            create_test_event(connection_id.pid, connection_id.ssl_ptr, 1, 1200),
        )]);
        // Response: initial HEADERS → DATA (no END_STREAM) → trailers HEADERS.
        aggregator.process_frames(vec![create_test_frame(
            1,
            0x01,
            0x04,
            initial,
            create_test_event(connection_id.pid, connection_id.ssl_ptr, 0, 2000),
        )]);
        aggregator.process_frames(vec![create_test_frame(
            1,
            0x00,
            0x00,
            vec![0x1f, 0x8b, 0x08, 0x00],
            create_test_event(connection_id.pid, connection_id.ssl_ptr, 0, 2100),
        )]);
        let completed = aggregator.process_frames(vec![create_test_frame(
            1,
            0x01,
            0x05,
            trailers,
            create_test_event(connection_id.pid, connection_id.ssl_ptr, 0, 2200),
        )]);

        assert_eq!(
            completed.len(),
            1,
            "trailers END_STREAM completes the stream"
        );
        let stream = &completed[0];
        assert_eq!(
            stream.content_encoding().as_deref(),
            Some("gzip"),
            "the initial response headers must survive the trailers"
        );
        assert_eq!(
            stream.request_header("content-type").as_deref(),
            Some("application/json"),
            "the initial request headers must survive the trailers"
        );
    }

    #[test]
    fn content_encoding_prefers_the_stateful_headers() {
        // A keep-alive connection sends `content-encoding: gzip` literally on
        // the first response and then references the HPACK dynamic entry: the
        // stateful decoder resolves it, the stateless one (static table only)
        // cannot. `content_encoding()` and the header-JSON accessors only
        // looked at the stateless decode, unlike method/path/status_code.
        //
        // 0x5A = literal with incremental indexing, static name 26
        // (content-encoding); 0xBE = indexed field, dynamic index 62, the entry
        // that literal just inserted.
        let first: &[u8] = &[0x5A, 0x04, b'g', b'z', b'i', b'p'];
        let second: &[u8] = &[0xBE];

        let connection_id = ConnectionId {
            pid: 700,
            ssl_ptr: 0x7000,
        };
        let mut aggregator = Http2StreamAggregator::new();
        let decoded_first = aggregator
            .decode_header_block(connection_id, StreamDirection::Response, first)
            .expect("the literal adds the dynamic entry");
        assert_eq!(
            decoded_first,
            vec![("content-encoding".to_string(), "gzip".to_string())]
        );
        let decoded = aggregator
            .decode_header_block(connection_id, StreamDirection::Response, second)
            .expect("the stateful decoder resolves the dynamic reference");
        assert_eq!(
            decoded
                .iter()
                .find(|(name, _)| name == "content-encoding")
                .map(|(_, value)| value.as_str()),
            Some("gzip")
        );

        let event = create_test_event(connection_id.pid, connection_id.ssl_ptr, 0, 1);
        let frame = create_test_frame(1, 0x01, 0x04, second.to_vec(), event);
        assert!(
            frame
                .decode_headers_stateless()
                .iter()
                .all(|(_, value)| value.is_none()),
            "the stateless decoder cannot resolve the dynamic reference"
        );

        let mut stream = Http2Stream::new(StreamId::new(connection_id, 1), 0);
        stream.response_headers = Some(frame);
        stream.decoded_response_headers = Some(decoded);

        assert_eq!(stream.content_encoding().as_deref(), Some("gzip"));
        assert!(
            stream.response_headers_json().contains("content-encoding"),
            "headers JSON must not drop the dynamic-table header: {}",
            stream.response_headers_json()
        );
    }

    #[test]
    fn is_response_sse_matches_content_type_case_insensitively() {
        // RFC 9110 media types are case-insensitive, and the HTTP/1 parser
        // already lowercases the value before matching
        // (`parser::http::response::ParsedResponse::is_sse`). The HTTP/2
        // check must agree: a server spelling the header
        // `Content-Type: Text/Event-Stream` on an HTTP/2 response must be
        // classified as SSE exactly like the same bytes over HTTP/1.1.
        let connection_id = ConnectionId { pid: 1, ssl_ptr: 1 };
        let mut stream = Http2Stream::new(StreamId::new(connection_id, 1), 0);
        stream.decoded_response_headers = Some(vec![
            (":status".to_string(), "200".to_string()),
            ("content-type".to_string(), "Text/Event-Stream".to_string()),
        ]);
        assert!(
            stream.is_response_sse(),
            "a case-variant SSE media type must still mark the response as SSE"
        );
    }

    #[test]
    fn is_response_sse_matches_content_type_case_insensitively_stateless() {
        // Same response, but only the raw HEADERS frame is available (no
        // stateful decode): the stateless fallback branch of
        // `is_response_sse` reads the literal value off the wire and must
        // match it case-insensitively too.
        //
        // The header block is hand-encoded in the form real HTTP/2 servers
        // emit for a content-type override: `:status: 200` as a static
        // indexed field (0x88), then content-type (static name index 31)
        // as a literal with incremental indexing (0x40 | 31 = 0x5f) whose
        // value is a 32-byte plain literal.
        let mut encoded = vec![0x88, 0x5f, 0x20];
        encoded.extend_from_slice(b"Text/Event-Stream; charset=utf-8");
        let event = create_test_event(1, 0x1000, 0, 1000);
        let frame = create_test_frame(1, 0x01, 0x04, encoded, event);

        let connection_id = ConnectionId {
            pid: 1,
            ssl_ptr: 0x1000,
        };
        let mut stream = Http2Stream::new(StreamId::new(connection_id, 1), 0);
        stream.response_headers = Some(frame);
        assert!(
            stream.is_response_sse(),
            "the stateless fallback must classify a case-variant SSE media type as SSE"
        );
    }

    #[test]
    fn test_stateful_hpack_error_recovery() {
        let mut aggregator = Http2StreamAggregator::new();
        let conn_id = ConnectionId {
            pid: 300,
            ssl_ptr: 0x4000,
        };

        // Feed corrupt data — should fail and reset decoder
        let corrupt = vec![0xFF, 0xFF, 0xFF, 0xFF];
        let decoded = aggregator.decode_header_block(conn_id, StreamDirection::Request, &corrupt);
        assert!(decoded.is_none());

        // After reset, valid HPACK should decode fine
        let mut encoder = Encoder::new();
        let headers = [
            (b":method".to_vec(), b"GET".to_vec()),
            (b":path".to_vec(), b"/health".to_vec()),
        ];
        let encoded = encoder.encode(headers.iter().map(|(n, v)| (&n[..], &v[..])));
        let decoded = aggregator.decode_header_block(conn_id, StreamDirection::Request, &encoded);
        assert!(decoded.is_some());
        let hdrs = decoded.unwrap();
        assert_eq!(hdrs.iter().find(|(n, _)| n == ":method").unwrap().1, "GET");
    }

    const SENTINEL_VALUE: &str = "prime";
    const FINAL_VALUE: &str = "final";

    /// Encode a header block larger than `MAX_CONTINUATION_BUFFER` whose last
    /// insertion is (`x-final`, FINAL_VALUE), so the encoder's dynamic index 62
    /// refers to that entry afterwards. The filler names are all distinct, so
    /// every header is an incremental-indexing insertion and the total evicts
    /// any previously primed entry.
    fn encode_oversized_block(encoder: &mut Encoder) -> Vec<u8> {
        let filler_value = vec![b'f'; 350];
        let mut headers: Vec<(Vec<u8>, Vec<u8>)> = (0..400)
            .map(|i| (format!("x-fill-{i:03}").into_bytes(), filler_value.clone()))
            .collect();
        headers.push((b"x-final".to_vec(), FINAL_VALUE.as_bytes().to_vec()));
        encoder.encode(headers.iter().map(|(n, v)| (&n[..], &v[..])))
    }

    /// Prime the connection's decoder with a sentinel entry at dynamic index 62.
    fn prime_sentinel_decoder(
        aggregator: &mut Http2StreamAggregator,
        conn_id: ConnectionId,
        encoder: &mut Encoder,
    ) {
        let prime = encoder.encode([(&b"x-sentinel"[..], SENTINEL_VALUE.as_bytes())]);
        assert_eq!(
            aggregator.decode_header_block(conn_id, StreamDirection::Request, &prime),
            Some(vec![("x-sentinel".to_string(), SENTINEL_VALUE.to_string())])
        );
    }

    /// After an oversized block was dropped, the peer's next block may
    /// reference dynamic entries our decoder never saw. The decoder must not
    /// answer such a reference from a stale table, and must still work for a
    /// fully self-contained block.
    fn assert_decoder_survived_dropped_block(
        aggregator: &mut Http2StreamAggregator,
        conn_id: ConnectionId,
        encoder: &mut Encoder,
    ) {
        // Same encoder as the dropped block: this block's only dynamic
        // reference is index 62, the dropped block's newest entry.
        let follow_up = encoder.encode([(&b"x-final"[..], FINAL_VALUE.as_bytes())]);
        assert_eq!(
            follow_up,
            vec![0xBE],
            "indexed reference to dynamic index 62"
        );
        let decoded = aggregator.decode_header_block(conn_id, StreamDirection::Request, &follow_up);
        if let Some(headers) = &decoded {
            assert!(
                headers
                    .iter()
                    .any(|(name, value)| name == "x-final" && value == FINAL_VALUE),
                "a dropped block's stale dynamic entry was resolved: {headers:?}"
            );
        }

        // A self-contained block (literals only) must still decode: the reset
        // keeps the decoder usable, it just refuses to guess lost entries.
        let self_contained = Encoder::new().encode([(&b"x-after"[..], &b"ok"[..])]);
        let decoded =
            aggregator.decode_header_block(conn_id, StreamDirection::Request, &self_contained);
        assert_eq!(
            decoded,
            Some(vec![("x-after".to_string(), "ok".to_string())]),
            "the decoder must stay usable after the reset"
        );
    }

    /// Regression: a HEADERS frame without END_HEADERS whose fragment exceeds
    /// `MAX_CONTINUATION_BUFFER` was discarded without touching the connection's
    /// HPACK decoder. The peer's encoder still applied the block's dynamic-table
    /// insertions, so our stale table resolved the next block's dynamic indices
    /// to evicted entries (wrong `:path`, `:status`, content-type). The drop
    /// path must reset the decoder the way a decode error does, turning the
    /// silent corruption into a rejection.
    #[test]
    fn oversized_headers_drop_does_not_leave_stale_hpack_state() {
        let conn_id = ConnectionId {
            pid: 810,
            ssl_ptr: 0x8100,
        };
        let mut aggregator = Http2StreamAggregator::new();
        let mut encoder = Encoder::new();
        prime_sentinel_decoder(&mut aggregator, conn_id, &mut encoder);

        let oversized = encode_oversized_block(&mut encoder);
        assert!(
            oversized.len() > MAX_CONTINUATION_BUFFER,
            "test block must exceed the continuation buffer: {} bytes",
            oversized.len()
        );
        let event = create_test_event(conn_id.pid, conn_id.ssl_ptr, 1, 1000);
        // flags 0x00: no END_HEADERS, so the oversized fragment is only a
        // buffering candidate — and too large, so it is dropped.
        aggregator.process_frames(vec![create_test_frame(1, 1, 0x00, oversized, event)]);

        assert_decoder_survived_dropped_block(&mut aggregator, conn_id, &mut encoder);
    }

    /// Regression: the CONTINUATION overflow path dropped the accumulated
    /// HEADERS+CONTINUATION block without decoding it, leaving the same stale
    /// HPACK table as the oversized-HEADERS path.
    #[test]
    fn continuation_overflow_does_not_leave_stale_hpack_state() {
        let conn_id = ConnectionId {
            pid: 820,
            ssl_ptr: 0x8200,
        };
        let mut aggregator = Http2StreamAggregator::new();
        let mut encoder = Encoder::new();
        prime_sentinel_decoder(&mut aggregator, conn_id, &mut encoder);

        let oversized = encode_oversized_block(&mut encoder);
        // The HEADERS part fits the buffer; the CONTINUATION that completes the
        // block pushes the accumulated size over the limit.
        let (head, tail) = oversized.split_at(60000);
        assert!(head.len() <= MAX_CONTINUATION_BUFFER);
        assert!(head.len() + tail.len() > MAX_CONTINUATION_BUFFER);
        let event = create_test_event(conn_id.pid, conn_id.ssl_ptr, 1, 1000);
        aggregator.process_frames(vec![
            create_test_frame(1, 1, 0x00, head.to_vec(), event.clone()),
            create_test_frame(1, 9, 0x04, tail.to_vec(), event),
        ]);

        assert_decoder_survived_dropped_block(&mut aggregator, conn_id, &mut encoder);
    }

    /// Regression: a stream that never receives END_HEADERS can still complete —
    /// a capture gap that lost the CONTINUATION records, or a malformed sender,
    /// lets DATA finish the stream — and `finalize_stream`'s defensive cleanup
    /// then dropped the buffered, undecoded block without resetting the
    /// connection's HPACK decoder. The peer's encoder had applied the block's
    /// dynamic-table insertions, so the stale table resolved later dynamic
    /// indices to the wrong entries — the same silent corruption the size-drop
    /// paths were fixed for, on a path that needs no oversized block at all.
    #[test]
    fn abandoned_continuation_completion_does_not_leave_stale_hpack_state() {
        let conn_id = ConnectionId {
            pid: 830,
            ssl_ptr: 0x8300,
        };
        let mut aggregator = Http2StreamAggregator::new();
        let mut encoder = Encoder::new();
        prime_sentinel_decoder(&mut aggregator, conn_id, &mut encoder);

        // A block small enough to buffer, whose only insertion is (x-final,
        // FINAL_VALUE): the encoder's dynamic index 62 is x-final afterwards.
        let abandoned = encoder.encode([(&b"x-final"[..], FINAL_VALUE.as_bytes())]);
        assert!(abandoned.len() <= MAX_CONTINUATION_BUFFER);
        let event = create_test_event(conn_id.pid, conn_id.ssl_ptr, 1, 1000);
        // HEADERS flags 0x00: no END_HEADERS, no END_STREAM — buffered.
        aggregator.process_frames(vec![create_test_frame(
            1,
            1,
            0x00,
            abandoned,
            event.clone(),
        )]);
        // DATA with END_STREAM finishes the request side without the header
        // block ever being decoded.
        aggregator.process_frames(vec![create_test_frame(1, 0, 0x01, b"{}".to_vec(), event)]);
        // A self-contained response completes the stream; the defensive
        // cleanup in finalize_stream drops the pending buffer.
        let mut resp_encoder = Encoder::new();
        let resp = resp_encoder.encode([(&b":status"[..], &b"200"[..])]);
        let resp_event = create_test_event(conn_id.pid, conn_id.ssl_ptr, 0, 2000);
        let completed =
            aggregator.process_frames(vec![create_test_frame(1, 1, 0x05, resp, resp_event)]);
        assert_eq!(completed.len(), 1);
        assert!(
            !aggregator
                .continuation_buffers
                .contains_key(&StreamId::new(conn_id, 1))
        );

        assert_decoder_survived_dropped_block(&mut aggregator, conn_id, &mut encoder);
    }

    /// Regression: the periodic idle sweep drops a stream abandoned mid-block
    /// (the peer stopped sending CONTINUATIONs) through `discard_side_state`,
    /// which removed the buffered, undecoded fragments without resetting the
    /// connection's HPACK decoder — the same stale dynamic table the size-drop
    /// paths leave behind.
    #[test]
    fn abandoned_continuation_idle_eviction_does_not_leave_stale_hpack_state() {
        let conn_id = ConnectionId {
            pid: 840,
            ssl_ptr: 0x8400,
        };
        let mut aggregator = Http2StreamAggregator::with_limits(
            DEFAULT_CONNECTION_CAPACITY * 4,
            DEFAULT_MAX_STREAM_BYTES,
            Duration::from_millis(1),
        );
        let mut encoder = Encoder::new();
        prime_sentinel_decoder(&mut aggregator, conn_id, &mut encoder);

        let abandoned = encoder.encode([(&b"x-final"[..], FINAL_VALUE.as_bytes())]);
        assert!(abandoned.len() <= MAX_CONTINUATION_BUFFER);
        let event = create_test_event(conn_id.pid, conn_id.ssl_ptr, 1, 1000);
        aggregator.process_frames(vec![create_test_frame(1, 1, 0x00, abandoned, event)]);

        // Let the idle timeout lapse, then run the periodic sweep.
        std::thread::sleep(Duration::from_millis(5));
        aggregator.evict_idle_and_oversized();
        assert!(
            !aggregator
                .continuation_buffers
                .contains_key(&StreamId::new(conn_id, 1))
        );

        assert_decoder_survived_dropped_block(&mut aggregator, conn_id, &mut encoder);
    }

    #[test]
    fn test_continuation_reassembly() {
        let mut aggregator = Http2StreamAggregator::new();
        let mut encoder = Encoder::new();

        let headers = [
            (b":method".to_vec(), b"POST".to_vec()),
            (b":path".to_vec(), b"/v1/chat/completions".to_vec()),
            (b":scheme".to_vec(), b"https".to_vec()),
            (b"content-type".to_vec(), b"application/json".to_vec()),
        ];
        let encoded = encoder.encode(headers.iter().map(|(n, v)| (&n[..], &v[..])));

        // Split encoded block into two parts
        let mid = encoded.len() / 2;
        let part1 = &encoded[..mid];
        let part2 = &encoded[mid..];

        // HEADERS frame without END_HEADERS (flags=0x00), with END_STREAM (0x01)
        let req_event = create_test_event(400, 0x5000, 1, 1000);
        let headers_frame = create_test_frame(1, 1, 0x01, part1.to_vec(), req_event.clone());

        // CONTINUATION frame with END_HEADERS (flags=0x04)
        let cont_frame = create_test_frame(1, 9, 0x04, part2.to_vec(), req_event);

        // Process: HEADERS then CONTINUATION
        let completed = aggregator.process_frames(vec![headers_frame, cont_frame]);
        assert!(completed.is_empty()); // Still waiting for response

        // Send response to complete the stream
        let mut resp_encoder = Encoder::new();
        let resp_headers = [(b":status".to_vec(), b"200".to_vec())];
        let resp_encoded = resp_encoder.encode(resp_headers.iter().map(|(n, v)| (&n[..], &v[..])));
        let resp_event = create_test_event(400, 0x5000, 0, 2000);
        let resp_frame = create_test_frame(1, 1, 0x05, resp_encoded, resp_event);

        let completed = aggregator.process_frames(vec![resp_frame]);
        assert_eq!(completed.len(), 1);

        let stream = &completed[0];
        // Decoded request headers should be available
        assert!(stream.decoded_request_headers.is_some());
        let req_hdrs = stream.decoded_request_headers.as_ref().unwrap();
        assert_eq!(
            req_hdrs.iter().find(|(n, _)| n == ":method").unwrap().1,
            "POST"
        );
        assert_eq!(
            req_hdrs.iter().find(|(n, _)| n == ":path").unwrap().1,
            "/v1/chat/completions"
        );
        assert_eq!(
            req_hdrs
                .iter()
                .find(|(n, _)| n == "content-type")
                .unwrap()
                .1,
            "application/json"
        );
    }

    #[test]
    fn test_settings_table_size_update() {
        let mut aggregator = Http2StreamAggregator::new();
        let conn_id = ConnectionId {
            pid: 500,
            ssl_ptr: 0x6000,
        };

        // SETTINGS frame with HEADER_TABLE_SIZE = 0 (disable dynamic table)
        // Format: 2-byte id (0x0001) + 4-byte value (0x00000000)
        let settings_payload = vec![0x00, 0x01, 0x00, 0x00, 0x00, 0x00];
        let settings_event = create_test_event(500, 0x6000, 0, 1000); // from server
        let settings_frame = create_test_frame(0, 4, 0x00, settings_payload, settings_event);

        aggregator.process_frames(vec![settings_frame]);

        // The decoder should now have table_size=0
        // Encode with literal-only (since table_size=0 the encoder won't add to dynamic table)
        let mut encoder = Encoder::new();
        let headers = [(b":status".to_vec(), b"200".to_vec())];
        let encoded = encoder.encode(headers.iter().map(|(n, v)| (&n[..], &v[..])));
        let decoded = aggregator.decode_header_block(conn_id, StreamDirection::Response, &encoded);
        assert!(decoded.is_some());
        assert_eq!(
            decoded
                .unwrap()
                .iter()
                .find(|(n, _)| n == ":status")
                .unwrap()
                .1,
            "200"
        );
    }

    #[test]
    fn test_full_hpack_request_response_with_decoded_headers() {
        let mut aggregator = Http2StreamAggregator::new();
        let mut req_encoder = Encoder::new();
        let mut resp_encoder = Encoder::new();

        // Encode request headers
        let req_headers = [
            (b":method".to_vec(), b"POST".to_vec()),
            (b":path".to_vec(), b"/v1/chat/completions".to_vec()),
            (b":scheme".to_vec(), b"https".to_vec()),
        ];
        let req_encoded = req_encoder.encode(req_headers.iter().map(|(n, v)| (&n[..], &v[..])));

        // Request HEADERS with END_HEADERS (0x04), no END_STREAM (body follows)
        let req_event = create_test_event(600, 0x7000, 1, 1000);
        let req_hdr_frame = create_test_frame(3, 1, 0x04, req_encoded, req_event.clone());

        // Request DATA with END_STREAM
        let req_data_frame = create_test_frame(
            3,
            0,
            0x01,
            b"{\"model\":\"qwen\",\"messages\":[]}".to_vec(),
            req_event,
        );

        aggregator.process_frames(vec![req_hdr_frame, req_data_frame]);

        // Encode response headers
        let resp_headers = [
            (b":status".to_vec(), b"200".to_vec()),
            (b"content-type".to_vec(), b"application/json".to_vec()),
        ];
        let resp_encoded = resp_encoder.encode(resp_headers.iter().map(|(n, v)| (&n[..], &v[..])));

        // Response HEADERS with END_HEADERS (0x04), no END_STREAM
        let resp_event = create_test_event(600, 0x7000, 0, 2000);
        let resp_hdr_frame = create_test_frame(3, 1, 0x04, resp_encoded, resp_event.clone());

        // Response DATA with END_STREAM
        let resp_data_frame = create_test_frame(
            3,
            0,
            0x01,
            b"{\"id\":\"chatcmpl-1\",\"choices\":[]}".to_vec(),
            resp_event,
        );

        let completed = aggregator.process_frames(vec![resp_hdr_frame, resp_data_frame]);
        assert_eq!(completed.len(), 1);

        let stream = &completed[0];
        // Verify decoded headers are attached
        assert!(stream.decoded_request_headers.is_some());
        assert!(stream.decoded_response_headers.is_some());

        // path()/method()/status_code() should use decoded headers
        assert_eq!(stream.path(), "/v1/chat/completions");
        assert_eq!(stream.method(), "POST");
        assert_eq!(stream.status_code(), 200);
    }

    /// A 103 Early Hints interim response precedes the real response on the
    /// same stream. The decoded-header store kept the first block, so the
    /// completed stream reported status 103 and lost the final content-type —
    /// the SSE/body decode paths never engaged.
    #[test]
    fn test_interim_1xx_headers_do_not_shadow_the_final_response() {
        let mut aggregator = Http2StreamAggregator::new();
        let mut req_encoder = Encoder::new();
        let mut resp_encoder = Encoder::new();

        let req_headers = [
            (b":method".to_vec(), b"POST".to_vec()),
            (
                b":path".to_vec(),
                b"/v1beta/models/gemini-2.5-pro:generateContent".to_vec(),
            ),
            (b":scheme".to_vec(), b"https".to_vec()),
        ];
        let req_encoded = req_encoder.encode(req_headers.iter().map(|(n, v)| (&n[..], &v[..])));
        let req_event = create_test_event(600, 0x7000, 1, 1000);
        let req_hdr_frame = create_test_frame(3, 1, 0x04, req_encoded, req_event.clone());
        let req_data_frame =
            create_test_frame(3, 0, 0x01, b"{\"contents\":[]}".to_vec(), req_event);
        aggregator.process_frames(vec![req_hdr_frame, req_data_frame]);

        let resp_event = create_test_event(600, 0x7000, 0, 2000);

        // Interim 103 with an advisory Link header, then the real response.
        let interim = [
            (b":status".to_vec(), b"103".to_vec()),
            (b"link".to_vec(), b"</style.css>; rel=preload".to_vec()),
        ];
        let interim_encoded = resp_encoder.encode(interim.iter().map(|(n, v)| (&n[..], &v[..])));
        let interim_frame = create_test_frame(3, 1, 0x04, interim_encoded, resp_event.clone());
        aggregator.process_frames(vec![interim_frame]);

        let final_headers = [
            (b":status".to_vec(), b"200".to_vec()),
            (b"content-type".to_vec(), b"text/event-stream".to_vec()),
        ];
        let final_encoded =
            resp_encoder.encode(final_headers.iter().map(|(n, v)| (&n[..], &v[..])));
        let final_frame = create_test_frame(3, 1, 0x04, final_encoded, resp_event.clone());
        let data_frame = create_test_frame(
            3,
            0,
            0x01,
            b"data: {\"candidates\":[]}\n\n".to_vec(),
            resp_event,
        );

        let completed = aggregator.process_frames(vec![final_frame, data_frame]);
        assert_eq!(completed.len(), 1, "the response must complete");

        let stream = &completed[0];
        assert_eq!(
            stream.status_code(),
            200,
            "the final response status must replace the interim 103"
        );
        assert!(
            stream.is_response_sse(),
            "the final content-type must replace the interim block, got {:?}",
            stream.decoded_response_headers
        );
    }

    #[test]
    fn test_independent_req_resp_decoders() {
        // Request and response decoders are independent per connection
        let mut aggregator = Http2StreamAggregator::new();
        let conn_id = ConnectionId {
            pid: 700,
            ssl_ptr: 0x8000,
        };

        let mut req_encoder = Encoder::new();
        let mut resp_encoder = Encoder::new();

        // Request direction decode
        let req_h = [(b":method".to_vec(), b"GET".to_vec())];
        let req_enc = req_encoder.encode(req_h.iter().map(|(n, v)| (&n[..], &v[..])));
        let req_dec = aggregator.decode_header_block(conn_id, StreamDirection::Request, &req_enc);
        assert!(req_dec.is_some());

        // Response direction decode (independent table)
        let resp_h = [(b":status".to_vec(), b"404".to_vec())];
        let resp_enc = resp_encoder.encode(resp_h.iter().map(|(n, v)| (&n[..], &v[..])));
        let resp_dec =
            aggregator.decode_header_block(conn_id, StreamDirection::Response, &resp_enc);
        assert!(resp_dec.is_some());
        assert_eq!(
            resp_dec.unwrap()[0],
            (":status".to_string(), "404".to_string())
        );
    }

    // --- HPACK dynamic-table cap tests ---

    #[test]
    fn settings_header_table_size_is_capped_and_visible_in_metrics() {
        // A hostile SETTINGS can advertise SETTINGS_HEADER_TABLE_SIZE =
        // u32::MAX (a 4 GiB dynamic table); every literal-with-indexing
        // entry decoded afterwards used to be retained until the
        // connection left the LRU, and that retention was invisible to
        // `metrics()`. Now the advertised size is clamped to
        // `HPACK_TABLE_SIZE_CAP` and the retained bytes are estimated
        // into `connection_cache_bytes`, so a flood shows up in the gauge
        // but cannot push it past the cap.
        let mut aggregator = Http2StreamAggregator::new();
        let conn_id = ConnectionId {
            pid: 4242,
            ssl_ptr: 0x6000,
        };

        // SETTINGS seen on the request direction resizes the response
        // decoder (RFC 7540 §6.5.2).
        let mut settings = vec![0x00, 0x01];
        settings.extend_from_slice(&u32::MAX.to_be_bytes());
        aggregator.process_frames(vec![create_test_frame(
            0,
            0x04,
            0x00,
            settings,
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 1, 1000),
        )]);

        // Flood the response direction with ~100 KiB of
        // literal-with-incremental-indexing entries: far past the 64 KiB
        // cap and past anything a legitimate peer negotiates.
        let value = vec![b'F'; 4096];
        for i in 0..24u32 {
            let mut encoder = Encoder::new();
            let name = format!("x-flood-{i}").into_bytes();
            let headers = [(name, value.clone())];
            let encoded = encoder.encode(headers.iter().map(|(n, v)| (&n[..], &v[..])));
            let decoded =
                aggregator.decode_header_block(conn_id, StreamDirection::Response, &encoded);
            assert!(decoded.is_some(), "a capped table must still decode");
        }

        let bytes = aggregator.metrics().connection_cache_bytes;
        assert!(
            bytes > 0,
            "retained dynamic-table bytes must be visible in the gauge"
        );
        assert!(
            bytes > (64 * 1024) * 3 / 4,
            "a flood past the cap should fill the table to near the cap, got {bytes}"
        );
        assert!(
            bytes <= 64 * 1024,
            "retention must be bounded by the cap (HPACK_TABLE_SIZE_CAP), got {bytes}"
        );
    }

    #[test]
    fn in_block_size_update_growth_is_clamped_after_decode() {
        // SETTINGS is not the only way to raise the table: a
        // dynamic-table size update inside the header block itself is
        // applied verbatim by the hpack 0.3 decoder, with no ceiling of
        // its own. The decoder is re-clamped to the connection's
        // effective cap after every block, so retention above the cap
        // lives only for the duration of one decode call.
        let mut aggregator = Http2StreamAggregator::new();
        let conn_id = ConnectionId {
            pid: 4243,
            ssl_ptr: 0x6100,
        };

        // No SETTINGS on this connection: the effective cap is the HPACK
        // default. Size update to 1 MiB (5-bit prefix 31 -> 0x3F, then
        // continuation bytes 0xF1 0xFF 0x3F), followed by
        // with-indexing literals.
        let value = vec![b'U'; 4096];
        let mut encoder = Encoder::new();
        let headers = [(b"x-flood-inblock".to_vec(), value)];
        let mut encoded = vec![0x3F, 0xF1, 0xFF, 0x3F];
        encoded.extend_from_slice(&encoder.encode(headers.iter().map(|(n, v)| (&n[..], &v[..]))));

        for _ in 0..10 {
            let decoded =
                aggregator.decode_header_block(conn_id, StreamDirection::Request, &encoded);
            assert!(
                decoded.is_some(),
                "an over-advertised size update must degrade, not fail"
            );
        }

        let bytes = aggregator.metrics().connection_cache_bytes;
        assert!(bytes > 0, "the gauge must see the retained table");
        assert!(
            bytes <= 4096,
            "retention must fall back to the pre-SETTINGS cap (HPACK default), got {bytes}"
        );
    }

    #[test]
    fn legitimate_table_sizes_still_decode() {
        // Regression for the clamp: a table-disabled 0, an explicit small
        // size, and a size exactly at the cap must all keep decoding —
        // including dynamic-table references on later blocks.
        let conn_id = ConnectionId {
            pid: 4244,
            ssl_ptr: 0x6200,
        };

        // SETTINGS 0: with-indexing literals decode but nothing is
        // retained.
        let mut aggregator = Http2StreamAggregator::new();
        aggregator.process_frames(vec![create_test_frame(
            0,
            0x04,
            0x00,
            vec![0x00, 0x01, 0, 0, 0, 0],
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 1, 100),
        )]);
        let mut encoder = Encoder::new();
        let headers = [(b":method".to_vec(), b"POST".to_vec())];
        let encoded = encoder.encode(headers.iter().map(|(n, v)| (&n[..], &v[..])));
        let decoded = aggregator.decode_header_block(conn_id, StreamDirection::Response, &encoded);
        assert_eq!(
            decoded.unwrap()[0],
            (":method".to_string(), "POST".to_string())
        );
        assert_eq!(aggregator.metrics().connection_cache_bytes, 0);

        // SETTINGS 256: dynamic entries survive across blocks and the
        // estimate stays within the negotiated cap.
        let mut aggregator = Http2StreamAggregator::new();
        aggregator.process_frames(vec![create_test_frame(
            0,
            0x04,
            0x00,
            vec![0x00, 0x01, 0, 0, 1, 0],
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 1, 200),
        )]);
        let mut encoder = Encoder::new();
        let first = [(b"x-session".to_vec(), b"abc123".to_vec())];
        let enc1 = encoder.encode(first.iter().map(|(n, v)| (&n[..], &v[..])));
        assert!(
            aggregator
                .decode_header_block(conn_id, StreamDirection::Response, &enc1)
                .is_some()
        );
        // Second block references the dynamic entry.
        let second = [(b"x-session".to_vec(), b"abc123".to_vec())];
        let enc2 = encoder.encode(second.iter().map(|(n, v)| (&n[..], &v[..])));
        let decoded2 = aggregator.decode_header_block(conn_id, StreamDirection::Response, &enc2);
        assert_eq!(
            decoded2.unwrap()[0],
            ("x-session".to_string(), "abc123".to_string())
        );
        let bytes = aggregator.metrics().connection_cache_bytes;
        assert!(bytes > 0, "a live dynamic entry must be gauged");
        assert!(bytes <= 256, "the negotiated cap applies, got {bytes}");

        // A table exactly at the cap is legitimate and not clipped.
        let mut aggregator = Http2StreamAggregator::new();
        let mut settings = vec![0x00, 0x01];
        settings.extend_from_slice(&((64 * 1024) as u32).to_be_bytes());
        aggregator.process_frames(vec![create_test_frame(
            0,
            0x04,
            0x00,
            settings,
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 1, 300),
        )]);
        let mut encoder = Encoder::new();
        let headers = [(b"x-at-cap".to_vec(), b"present".to_vec())];
        let encoded = encoder.encode(headers.iter().map(|(n, v)| (&n[..], &v[..])));
        let decoded = aggregator.decode_header_block(conn_id, StreamDirection::Response, &encoded);
        assert_eq!(
            decoded.unwrap()[0],
            ("x-at-cap".to_string(), "present".to_string())
        );
        let bytes = aggregator.metrics().connection_cache_bytes;
        assert!(bytes > 0 && bytes <= 64 * 1024);
    }

    // --- decoded-block budget tests ---

    /// Seed one dynamic-table entry sized near the default cap: a literal
    /// with incremental indexing, new name, 4000-byte value. The HPACK entry
    /// size is 5 + 4000 + 32 = 4037 <= 4096, so the table retains it, and
    /// index 62 (byte 0xBE) references it once it is the newest entry.
    fn amplified_block_seed() -> Vec<u8> {
        let mut seed = vec![0x40, 0x05];
        seed.extend_from_slice(b"x-amp");
        // String length 4000 on a 7-bit prefix: 127 + 128 * 30 + 33.
        seed.extend_from_slice(&[0x7F, 0xA1, 0x1E]);
        seed.extend_from_slice(&[b'A'; 4000]);
        seed
    }

    #[test]
    fn amplified_indexed_references_decode_to_a_bounded_prefix() {
        // A hostile block of one-byte indexed field lines: every reference
        // emits the full dynamic-table entry it points at, so the decoded
        // list is not bounded by the fragment the way literal blocks are.
        // A 4 KiB block of references to a ~4 KiB entry decodes to ~16 MiB
        // here, and a split HEADERS frame can carry up to the parser's
        // 8 MiB reassembly cap. The decode must keep only the prefix that
        // fits the decoded-block budget instead of materializing the whole
        // amplification into the retained `decoded_headers_store`.
        let mut aggregator = Http2StreamAggregator::new();
        let conn_id = ConnectionId {
            pid: 5150,
            ssl_ptr: 0xD000,
        };

        let seed = amplified_block_seed();
        let seeded = aggregator.decode_header_block(conn_id, StreamDirection::Response, &seed);
        assert_eq!(seeded.unwrap()[0], ("x-amp".to_string(), "A".repeat(4000)));

        // 4096 one-byte references to the seeded entry: without a budget the
        // decoded list holds 4096 x ~4 KiB pairs (~16 MiB); under the budget
        // it stops after roughly a quarter-megabyte of decoded entries.
        let amplified = vec![0xBE; 4096];
        let decoded =
            aggregator.decode_header_block(conn_id, StreamDirection::Response, &amplified);
        let pairs = decoded.expect("an over-budget block still decodes to a prefix");
        assert!(
            !pairs.is_empty(),
            "the decoded prefix must survive for observability"
        );
        assert!(
            pairs.len() <= 70,
            "the decoded prefix must be bounded by the block budget, got {}",
            pairs.len()
        );
        assert_eq!(pairs[0], ("x-amp".to_string(), "A".repeat(4000)));
    }

    #[test]
    fn an_amplified_block_retains_bounded_bytes_per_stream() {
        // The same amplification through the frame path: the
        // `decoded_headers_store` entry retained for the stream must respect
        // the decoded-block budget, so `connection_cache_bytes` stays bounded
        // no matter how large the referenced table entries are.
        let mut aggregator = Http2StreamAggregator::new();
        let conn_id = ConnectionId {
            pid: 5151,
            ssl_ptr: 0xD100,
        };

        // Response-direction HEADERS rides a read event (rw = 0). Seed the
        // connection's response table first, on stream 1.
        let seed = amplified_block_seed();
        let seed_frame = create_test_frame(
            1,
            0x01,
            0x04,
            seed,
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 0, 7100),
        );
        assert!(aggregator.process_frames(vec![seed_frame]).is_empty());

        let amplified = vec![0xBE; 4096];
        let bomb = create_test_frame(
            3,
            0x01,
            0x04,
            amplified,
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 0, 7200),
        );
        assert!(aggregator.process_frames(vec![bomb]).is_empty());

        let bytes = aggregator.metrics().connection_cache_bytes;
        assert!(
            bytes > 200 * 1024,
            "the retained prefix should sit near the budget, got {bytes}"
        );
        assert!(
            bytes <= 320 * 1024,
            "retention must be bounded by the decoded-block budget, got {bytes}"
        );
    }

    #[test]
    fn ordinary_blocks_are_never_clipped_by_the_budget() {
        // Control: the budget exists for hostile amplification, not for real
        // traffic. A few hundred references to a small entry — already
        // unusual for legitimate traffic — decode in full.
        let mut aggregator = Http2StreamAggregator::new();
        let conn_id = ConnectionId {
            pid: 5152,
            ssl_ptr: 0xD200,
        };

        let mut seed = vec![0x40, 0x05];
        seed.extend_from_slice(b"x-req");
        seed.push(0x05);
        seed.extend_from_slice(b"sess1");
        let seeded = aggregator.decode_header_block(conn_id, StreamDirection::Request, &seed);
        assert_eq!(
            seeded.unwrap()[0],
            ("x-req".to_string(), "sess1".to_string())
        );

        // 500 references to the 5-byte entry: 500 * (5 + 5 + 32) bytes sits
        // far under the budget, so nothing may be clipped.
        let refs = vec![0xBE; 500];
        let decoded = aggregator.decode_header_block(conn_id, StreamDirection::Request, &refs);
        let pairs = decoded.unwrap();
        assert_eq!(pairs.len(), 500);
        assert!(pairs.iter().all(|(n, v)| n == "x-req" && v == "sess1"));
    }

    #[test]
    fn over_budget_insertions_stay_indexable_and_fully_gauged() {
        let mut aggregator = Http2StreamAggregator::new();
        let conn_id = ConnectionId {
            pid: 5153,
            ssl_ptr: 0xD300,
        };
        let mut settings = vec![0x00, 0x01];
        settings.extend_from_slice(&(HPACK_TABLE_SIZE_CAP as u32).to_be_bytes());
        aggregator.process_frames(vec![create_test_frame(
            0,
            0x04,
            0x00,
            settings,
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 0, 100),
        )]);

        let mut block = vec![0x40, 0x05];
        block.extend_from_slice(b"x-req");
        block.push(0x05);
        block.extend_from_slice(b"sess1");
        // The 256 KiB value trips the budget and evicts the first insertion.
        block.extend_from_slice(&[0x40, 0x01, b'h', 0x7F, 0x81, 0xFF, 0x0F]);
        let huge_value_end = block.len() + MAX_DECODED_HEADER_BLOCK_BYTES;
        block.resize(huge_value_end, b'H');
        // Each later literal occupies 36 bytes, retaining 62,280 table bytes.
        for i in 0..1730usize {
            let value = [
                b'A' + ((i >> 8) & 0x0F) as u8,
                b'A' + ((i >> 4) & 0x0F) as u8,
                b'A' + (i & 0x0F) as u8,
            ];
            block.extend_from_slice(&[0x40, 0x01, b'x', 0x03]);
            block.extend_from_slice(&value);
        }

        let decoded = aggregator.decode_header_block(conn_id, StreamDirection::Request, &block);
        assert_eq!(
            decoded,
            Some(vec![("x-req".to_string(), "sess1".to_string())])
        );
        assert_eq!(
            aggregator.metrics().connection_cache_bytes,
            HPACK_TABLE_SIZE_CAP,
            "post-budget dynamic-table insertions must remain charged"
        );

        // Dynamic indices 62 and 1791 reference the newest and oldest entries.
        let newest_and_oldest = [0xBE, 0xFF, 0x80, 0x0D];
        let decoded =
            aggregator.decode_header_block(conn_id, StreamDirection::Request, &newest_and_oldest);
        assert_eq!(
            decoded,
            Some(vec![
                ("x".to_string(), "GMB".to_string()),
                ("x".to_string(), "AAA".to_string()),
            ]),
            "the newest and oldest post-budget insertions must remain indexable"
        );
        assert_eq!(
            aggregator.metrics().connection_cache_bytes,
            HPACK_TABLE_SIZE_CAP
        );
    }

    #[test]
    fn continuation_overflow_still_completes_deferred_end_stream() {
        let mut aggregator = Http2StreamAggregator::new();
        let req = hpack::Encoder::new().encode([
            (b":method".as_slice(), b"GET".as_slice()),
            (b":path".as_slice(), b"/fixture".as_slice()),
        ]);
        let resp = hpack::Encoder::new().encode([(b":status".as_slice(), b"204".as_slice())]);

        // Response-only split HEADERS before any request head stays in WaitingRequestData.
        assert!(
            aggregator
                .process_frames(vec![
                    create_test_frame(9, 0x01, 0x01, resp.clone(), create_test_event(7, 9, 0, 10)),
                    create_test_frame(9, 0x09, 0x04, Vec::new(), create_test_event(7, 9, 0, 20)),
                ])
                .is_empty()
        );

        assert!(
            aggregator
                .process_frames(vec![
                    create_test_frame(1, 0x01, 0x05, req, create_test_event(7, 1, 1, 100)),
                    create_test_frame(1, 0x01, 0x01, resp, create_test_event(7, 1, 0, 200)),
                ])
                .is_empty()
        );
        let completed = aggregator.process_frames(vec![create_test_frame(
            1,
            0x09,
            0x04,
            vec![0x88; MAX_CONTINUATION_BUFFER + 1],
            create_test_event(7, 1, 0, 300),
        )]);
        assert_eq!(completed.len(), 1);
        assert_eq!(completed[0].end_timestamp_ns, 300);
        assert!(completed[0].decoded_response_headers.is_none());
    }

    #[test]
    fn deferred_trailer_keeps_retired_stream_in_closed_streams() {
        let mut aggregator = Http2StreamAggregator::new();
        let req = hpack::Encoder::new().encode([
            (b":method".as_slice(), b"POST".as_slice()),
            (b":path".as_slice(), b"/v1/messages".as_slice()),
        ]);
        let resp = hpack::Encoder::new().encode([(b":status".as_slice(), b"200".as_slice())]);
        let trailer = hpack::Encoder::new().encode([(b"grpc-status".as_slice(), b"0".as_slice())]);

        let completed = aggregator.process_frames(vec![
            create_test_frame(1, 0x01, 0x05, req, create_test_event(7, 1, 1, 100)),
            create_test_frame(1, 0x01, 0x04, resp, create_test_event(7, 1, 0, 200)),
            create_test_frame(
                1,
                0x00,
                0x00,
                b"ok".to_vec(),
                create_test_event(7, 1, 0, 250),
            ),
            // Trailer HEADERS(END_STREAM, !END_HEADERS) followed by CONTINUATION(END_HEADERS).
            create_test_frame(1, 0x01, 0x01, trailer, create_test_event(7, 1, 0, 300)),
            create_test_frame(1, 0x09, 0x04, Vec::new(), create_test_event(7, 1, 0, 310)),
        ]);
        assert_eq!(completed.len(), 1);

        // Late stray DATA frame on the same stream must be ignored via closed_streams
        // instead of resurrecting an active WaitingRequestData stream.
        assert!(
            aggregator
                .process_frames(vec![create_test_frame(
                    1,
                    0x00,
                    0x00,
                    b"stray".to_vec(),
                    create_test_event(7, 1, 0, 320),
                )])
                .is_empty()
        );
        assert!(
            !aggregator.streams.contains(&completed[0].stream_id),
            "retired stream must stay in closed_streams after deferred trailer completion"
        );
    }

    #[test]
    fn oversized_headers_resets_stale_opposite_direction_hpack_decoder() {
        let conn_id = ConnectionId {
            pid: 830,
            ssl_ptr: 0x8300,
        };
        let mut aggregator = Http2StreamAggregator::new();
        let mut req_encoder = Encoder::new();
        prime_sentinel_decoder(&mut aggregator, conn_id, &mut req_encoder);

        // Buffer an incomplete Request HEADERS block (does not finish with END_HEADERS).
        let partial_req = req_encoder.encode([(&b"x-final"[..], FINAL_VALUE.as_bytes())]);
        assert!(partial_req.len() <= MAX_CONTINUATION_BUFFER);
        let req_event = create_test_event(conn_id.pid, conn_id.ssl_ptr, 1, 1000);
        assert!(
            aggregator
                .process_frames(vec![create_test_frame(
                    1,
                    0x01,
                    0x00,
                    partial_req,
                    req_event
                )])
                .is_empty()
        );

        // An oversized Response HEADERS on the same stream removes that stale Request
        // buffer and must reset the Request HPACK decoder alongside Response.
        let resp_event = create_test_event(conn_id.pid, conn_id.ssl_ptr, 0, 1010);
        aggregator.process_frames(vec![create_test_frame(
            1,
            0x01,
            0x01,
            vec![0x88; MAX_CONTINUATION_BUFFER + 1],
            resp_event,
        )]);

        assert_decoder_survived_dropped_block(&mut aggregator, conn_id, &mut req_encoder);
    }

    fn gzip_then_brotli(plaintext: &[u8]) -> Vec<u8> {
        use std::io::Write;

        let mut gzip = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
        gzip.write_all(plaintext).unwrap();
        let gzipped = gzip.finish().unwrap();

        let mut brotli = Vec::new();
        {
            let mut writer = brotli::CompressorWriter::new(&mut brotli, 4096, 3, 22);
            writer.write_all(&gzipped).unwrap();
        }
        brotli
    }

    #[test]
    fn repeated_content_encoding_headers_decompress_request_and_response_bodies() {
        let mut aggregator = Http2StreamAggregator::new();
        let mut req_encoder = Encoder::new();
        let mut resp_encoder = Encoder::new();

        let req_headers = req_encoder.encode([
            (&b":method"[..], &b"POST"[..]),
            (&b":path"[..], &b"/v1/chat/completions"[..]),
            (&b"content-encoding"[..], &b"gzip"[..]),
            (&b"content-encoding"[..], &b"br"[..]),
            (&b"x-custom"[..], &b"first"[..]),
            (&b"x-custom"[..], &b"last"[..]),
        ]);
        let resp_headers = resp_encoder.encode([
            (&b":status"[..], &b"200"[..]),
            (&b"content-type"[..], &b"application/json"[..]),
            (&b"content-encoding"[..], &b"gzip"[..]),
            (&b"content-encoding"[..], &b"br"[..]),
            (&b"x-custom"[..], &b"first"[..]),
            (&b"x-custom"[..], &b"last"[..]),
        ]);

        let req_payload = gzip_then_brotli(br#"{"model":"gpt-4o","messages":[]}"#);
        let resp_payload = gzip_then_brotli(br#"{"id":"chatcmpl-stacked","choices":[]}"#);

        let completed = aggregator.process_frames(vec![
            create_test_frame(
                1,
                0x01,
                0x04,
                req_headers,
                create_test_event(840, 0x8400, 1, 100),
            ),
            create_test_frame(
                1,
                0x00,
                0x01,
                req_payload,
                create_test_event(840, 0x8400, 1, 150),
            ),
            create_test_frame(
                1,
                0x01,
                0x04,
                resp_headers,
                create_test_event(840, 0x8400, 0, 200),
            ),
            create_test_frame(
                1,
                0x00,
                0x01,
                resp_payload,
                create_test_event(840, 0x8400, 0, 250),
            ),
        ]);

        assert_eq!(completed.len(), 1);
        let stream = &completed[0];
        assert_eq!(
            stream.request_content_encoding().as_deref(),
            Some("gzip, br")
        );
        assert_eq!(stream.content_encoding().as_deref(), Some("gzip, br"));
        assert_eq!(
            stream.request_json_body().unwrap()["model"],
            serde_json::json!("gpt-4o")
        );
        assert_eq!(
            stream.response_json_body().unwrap()["id"],
            serde_json::json!("chatcmpl-stacked")
        );

        let req_json: serde_json::Value =
            serde_json::from_str(&stream.request_headers_json()).unwrap();
        assert_eq!(req_json["content-encoding"], "gzip, br");
        assert_eq!(req_json["x-custom"], "last");

        let resp_json: serde_json::Value =
            serde_json::from_str(&stream.response_headers_json()).unwrap();
        assert_eq!(resp_json["content-encoding"], "gzip, br");
        assert_eq!(resp_json["x-custom"], "last");
    }

    #[test]
    fn repeated_content_encoding_headers_join_in_stateless_fallback() {
        // Two literal content-encoding headers (static name index 26 -> 0x40 | 26 = 0x5A)
        // in wire order: `gzip` followed by `br`.
        let block: Vec<u8> = vec![0x5A, 0x04, b'g', b'z', b'i', b'p', 0x5A, 0x02, b'b', b'r'];
        let conn_id = ConnectionId {
            pid: 841,
            ssl_ptr: 0x8410,
        };
        let mut stream = Http2Stream::new(StreamId::new(conn_id, 1), 0);
        stream.request_headers = Some(create_test_frame(
            1,
            0x01,
            0x04,
            block.clone(),
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 1, 100),
        ));
        stream.response_headers = Some(create_test_frame(
            1,
            0x01,
            0x04,
            block,
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 0, 200),
        ));
        let compressed = gzip_then_brotli(br#"{"ok":true}"#);
        stream.response_data_frames.push(create_test_frame(
            1,
            0x00,
            0x01,
            compressed,
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 0, 250),
        ));

        assert_eq!(
            stream.request_content_encoding().as_deref(),
            Some("gzip, br")
        );
        assert_eq!(stream.content_encoding().as_deref(), Some("gzip, br"));
        assert_eq!(
            stream.response_json_body().unwrap()["ok"],
            serde_json::json!(true)
        );
        let req_json: serde_json::Value =
            serde_json::from_str(&stream.request_headers_json()).unwrap();
        let resp_json: serde_json::Value =
            serde_json::from_str(&stream.response_headers_json()).unwrap();
        assert_eq!(req_json["content-encoding"], "gzip, br");
        assert_eq!(resp_json["content-encoding"], "gzip, br");
    }

    #[test]
    fn first_output_timestamp_ns_handles_stacked_identity_and_compressed_codings() {
        use std::io::Write;

        let conn_id = ConnectionId {
            pid: 842,
            ssl_ptr: 0x8420,
        };
        let sse = br#"data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}

"#;

        // `identity` followed by `gzip` is still compressed: raw DATA bytes must not
        // be scanned as plaintext SSE.
        let mut gzip = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
        gzip.write_all(sse).unwrap();
        let mut compressed = Http2Stream::new(StreamId::new(conn_id, 1), 0);
        compressed.decoded_response_headers = Some(vec![
            (":status".to_string(), "200".to_string()),
            ("content-type".to_string(), "text/event-stream".to_string()),
            ("content-encoding".to_string(), "identity".to_string()),
            ("content-encoding".to_string(), "gzip".to_string()),
        ]);
        compressed.response_data_frames.push(create_test_frame(
            1,
            0x00,
            0x01,
            gzip.finish().unwrap(),
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 0, 2500),
        ));
        assert_eq!(compressed.first_output_timestamp_ns(), None);

        // Repeated `identity` headers leave the body plaintext, so timestamp extraction works.
        let mut identity_only = Http2Stream::new(StreamId::new(conn_id, 3), 0);
        identity_only.decoded_response_headers = Some(vec![
            (":status".to_string(), "200".to_string()),
            ("content-type".to_string(), "text/event-stream".to_string()),
            ("content-encoding".to_string(), "identity".to_string()),
            ("content-encoding".to_string(), "identity".to_string()),
        ]);
        identity_only.response_data_frames.push(create_test_frame(
            3,
            0x00,
            0x01,
            sse.to_vec(),
            create_test_event(conn_id.pid, conn_id.ssl_ptr, 0, 2500),
        ));
        assert_eq!(identity_only.first_output_timestamp_ns(), Some(2500));
    }

    #[test]
    fn compact_http2_sse_decodes_repeated_content_encoding_headers() {
        let mut aggregator = Http2StreamAggregator::new();
        aggregator.set_compact_sse(true);
        let mut req_encoder = Encoder::new();
        let mut resp_encoder = Encoder::new();

        let req_headers = req_encoder.encode([
            (&b":method"[..], &b"POST"[..]),
            (&b":path"[..], &b"/v1/chat/completions"[..]),
        ]);
        let resp_headers = resp_encoder.encode([
            (&b":status"[..], &b"200"[..]),
            (&b"content-type"[..], &b"text/event-stream"[..]),
            (&b"content-encoding"[..], &b"gzip"[..]),
            (&b"content-encoding"[..], &b"br"[..]),
        ]);
        let sse = concat!(
            "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello stacked h2\"}}]}\n\n",
            "data: [DONE]\n\n",
        );
        let payload = gzip_then_brotli(sse.as_bytes());

        let completed = aggregator.process_frames(vec![
            create_test_frame(
                1,
                0x01,
                0x05,
                req_headers,
                create_test_event(843, 0x8430, 1, 100),
            ),
            create_test_frame(
                1,
                0x01,
                0x04,
                resp_headers,
                create_test_event(843, 0x8430, 0, 200),
            ),
            create_test_frame(
                1,
                0x00,
                0x01,
                payload,
                create_test_event(843, 0x8430, 0, 300),
            ),
        ]);

        assert_eq!(completed.len(), 1);
        let stream = &completed[0];
        assert!(stream.response_body_decoded);
        assert_eq!(stream.captured_sse_event_count, Some(2));
        let events = stream
            .response_sse_json_array()
            .expect("compact HTTP/2 SSE with stacked encodings must decode");
        assert_eq!(
            events[0]["choices"][0]["delta"]["content"],
            "hello stacked h2"
        );
    }

    #[test]
    fn compact_http2_sse_native_incremental_decodes_stacked_request_encoding() {
        let mut aggregator = Http2StreamAggregator::new();
        aggregator.set_compact_sse(true);
        let mut req_encoder = Encoder::new();
        let mut resp_encoder = Encoder::new();

        let req_headers = req_encoder.encode([
            (&b":method"[..], &b"POST"[..]),
            (
                &b":path"[..],
                &b"/api/v1/services/aigc/text-generation/generation"[..],
            ),
            (&b"content-encoding"[..], &b"gzip"[..]),
            (&b"content-encoding"[..], &b"br"[..]),
        ]);
        let req_body = gzip_then_brotli(br#"{"parameters":{"incremental_output":true}}"#);
        let resp_headers = resp_encoder.encode([
            (&b":status"[..], &b"200"[..]),
            (&b"content-type"[..], &b"text/event-stream"[..]),
        ]);
        let sse = concat!(
            "data: {\"output\":{\"text\":\"a\"}}\n\n",
            "data: {\"output\":{\"text\":\"aa\",\"finish_reason\":\"stop\"}}\n\n",
        );

        let completed = aggregator.process_frames(vec![
            create_test_frame(
                1,
                0x01,
                0x04,
                req_headers,
                create_test_event(844, 0x8440, 1, 100),
            ),
            create_test_frame(
                1,
                0x00,
                0x01,
                req_body,
                create_test_event(844, 0x8440, 1, 150),
            ),
            create_test_frame(
                1,
                0x01,
                0x04,
                resp_headers,
                create_test_event(844, 0x8440, 0, 200),
            ),
            create_test_frame(
                1,
                0x00,
                0x01,
                sse.as_bytes().to_vec(),
                create_test_event(844, 0x8440, 0, 300),
            ),
        ]);

        assert_eq!(completed.len(), 1);
        let events = completed[0]
            .response_sse_json_array()
            .expect("DashScope native SSE must decode");
        // With `incremental_output: true` parsed from the stacked-encoded request,
        // `"a"` + `"aa"` concatenates to `"aaa"` instead of replacing with `"aa"`.
        assert_eq!(events[0]["output"]["text"], "aaa");
    }

    #[test]
    fn raw_compressed_data_with_embedded_done_marker_does_not_close_stream_early() {
        use std::io::Write;

        let mut aggregator = Http2StreamAggregator::new();
        let mut req_encoder = Encoder::new();
        let mut resp_encoder = Encoder::new();

        let req_headers = req_encoder.encode([
            (&b":method"[..], &b"POST"[..]),
            (&b":path"[..], &b"/v1/chat/completions"[..]),
        ]);
        let resp_headers = resp_encoder.encode([
            (&b":status"[..], &b"200"[..]),
            (&b"content-type"[..], &b"text/event-stream"[..]),
            (&b"content-encoding"[..], &b"identity"[..]),
            (&b"content-encoding"[..], &b"gzip"[..]),
        ]);

        // Use stored (level 0) gzip so the literal `\ndata: [DONE]` bytes
        // appear verbatim inside the compressed first DATA frame before the
        // trailing DATA frame delivers the remaining event.
        let sse = concat!(
            ": comment\n\n",
            "data: [DONE]\n\n",
            "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"after-marker\"}}]}\n\n",
        );
        let mut gzip = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::none());
        gzip.write_all(sse.as_bytes()).unwrap();
        let compressed = gzip.finish().unwrap();
        let split = compressed
            .windows(b"\ndata: [DONE]".len())
            .position(|window| window == b"\ndata: [DONE]")
            .expect("stored gzip payload contains the literal marker")
            + b"\ndata: [DONE]".len();
        let (first_chunk, second_chunk) = compressed.split_at(split);
        assert!(
            response_sse_stream_ended(first_chunk),
            "precondition: naive scan of the first compressed frame matches [DONE]"
        );

        let early = aggregator.process_frames(vec![
            create_test_frame(
                1,
                0x01,
                0x05,
                req_headers,
                create_test_event(845, 0x8450, 1, 100),
            ),
            create_test_frame(
                1,
                0x01,
                0x04,
                resp_headers,
                create_test_event(845, 0x8450, 0, 200),
            ),
            create_test_frame(
                1,
                0x00,
                0x00,
                first_chunk.to_vec(),
                create_test_event(845, 0x8450, 0, 250),
            ),
        ]);
        assert!(
            early.is_empty(),
            "compressed DATA frame must not complete the stream on an embedded [DONE]"
        );

        let completed = aggregator.process_frames(vec![create_test_frame(
            1,
            0x00,
            0x01,
            second_chunk.to_vec(),
            create_test_event(845, 0x8450, 0, 300),
        )]);
        assert_eq!(completed.len(), 1);
        let events = completed[0]
            .response_sse_json_array()
            .expect("full compressed SSE stream must decode after END_STREAM");
        assert_eq!(events[0]["choices"][0]["delta"]["content"], "after-marker");
    }

    #[test]
    fn repeated_content_encoding_headers_above_layer_cap_fall_back_to_raw() {
        use std::io::Write;

        let mut aggregator = Http2StreamAggregator::new();
        let mut req_encoder = Encoder::new();
        let mut resp_encoder = Encoder::new();

        let req_headers = req_encoder.encode([
            (&b":method"[..], &b"POST"[..]),
            (&b":path"[..], &b"/v1/chat/completions"[..]),
        ]);
        let mut resp_fields: Vec<(&[u8], &[u8])> = vec![
            (&b":status"[..], &b"200"[..]),
            (&b"content-type"[..], &b"application/json"[..]),
        ];
        for _ in 0..9 {
            resp_fields.push((&b"content-encoding"[..], &b"gzip"[..]));
        }
        let resp_headers = resp_encoder.encode(resp_fields);

        let mut payload = br#"{"id":"too-deep"}"#.to_vec();
        for _ in 0..9 {
            let mut enc = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
            enc.write_all(&payload).unwrap();
            payload = enc.finish().unwrap();
        }

        let completed = aggregator.process_frames(vec![
            create_test_frame(
                1,
                0x01,
                0x05,
                req_headers,
                create_test_event(846, 0x8460, 1, 100),
            ),
            create_test_frame(
                1,
                0x01,
                0x04,
                resp_headers,
                create_test_event(846, 0x8460, 0, 200),
            ),
            create_test_frame(
                1,
                0x00,
                0x01,
                payload.clone(),
                create_test_event(846, 0x8460, 0, 250),
            ),
        ]);

        assert_eq!(completed.len(), 1);
        assert_eq!(
            completed[0].response_json_body(),
            None,
            "9 stacked content-encoding headers must not be decoded past the 8-layer cap"
        );
    }

    #[test]
    fn raw_gzip_data_with_unresolved_dynamic_hpack_does_not_close_stream_early() {
        use std::io::Write;

        let mut aggregator = Http2StreamAggregator::new();
        let req_headers = Encoder::new().encode([
            (&b":method"[..], &b"POST"[..]),
            (&b":path"[..], &b"/v1/chat/completions"[..]),
        ]);
        // Simulate mid-connection capture: `:status: 200` (0x88) plus an
        // unresolved dynamic-table index 62 (0xBE) where `content-encoding: gzip`
        // lived prior to capture start.
        let unresolved_resp_headers = vec![0x88, 0xBE];

        let sse = concat!(
            ": comment\n\n",
            "data: [DONE]\n\n",
            "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"magic-guarded\"}}]}\n\n",
        );
        let mut gzip = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::none());
        gzip.write_all(sse.as_bytes()).unwrap();
        let compressed = gzip.finish().unwrap();
        let split = compressed
            .windows(b"\ndata: [DONE]".len())
            .position(|window| window == b"\ndata: [DONE]")
            .expect("stored gzip payload contains literal marker")
            + b"\ndata: [DONE]".len();
        let (first_chunk, second_chunk) = compressed.split_at(split);

        let early = aggregator.process_frames(vec![
            create_test_frame(
                1,
                0x01,
                0x05,
                req_headers,
                create_test_event(847, 0x8470, 1, 100),
            ),
            create_test_frame(
                1,
                0x01,
                0x04,
                unresolved_resp_headers,
                create_test_event(847, 0x8470, 0, 200),
            ),
            create_test_frame(
                1,
                0x00,
                0x00,
                first_chunk.to_vec(),
                create_test_event(847, 0x8470, 0, 250),
            ),
        ]);
        assert!(
            early.is_empty(),
            "magic-detected gzip stream must not close early when dynamic HPACK is unresolved"
        );

        let completed = aggregator.process_frames(vec![create_test_frame(
            1,
            0x00,
            0x01,
            second_chunk.to_vec(),
            create_test_event(847, 0x8470, 0, 300),
        )]);
        assert_eq!(completed.len(), 1);
        let events = completed[0]
            .response_sse_json_array()
            .expect("gzip body must still auto-detect and decode on END_STREAM");
        assert_eq!(events[0]["choices"][0]["delta"]["content"], "magic-guarded");
    }

    #[test]
    fn split_gzip_magic_with_unresolved_hpack_does_not_close_stream_early() {
        use std::io::Write;

        let mut aggregator = Http2StreamAggregator::new();
        let req_headers = Encoder::new().encode([
            (&b":method"[..], &b"POST"[..]),
            (&b":path"[..], &b"/v1/chat/completions"[..]),
        ]);
        let unresolved_resp_headers = vec![0x88, 0xBE];

        let sse = concat!(
            ": comment\n\n",
            "data: [DONE]\n\n",
            "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"split-magic\"}}]}\n\n",
        );
        let mut gzip = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::none());
        gzip.write_all(sse.as_bytes()).unwrap();
        let compressed = gzip.finish().unwrap();
        let split = compressed
            .windows(b"\ndata: [DONE]".len())
            .position(|window| window == b"\ndata: [DONE]")
            .expect("stored gzip payload contains literal marker")
            + b"\ndata: [DONE]".len();

        // Split the 2-byte gzip magic (0x1f | 0x8b ...) across the first two
        // DATA frames after an empty DATA frame, with the marker at the end of
        // the second frame and the gzip trailer in the third.
        let early = aggregator.process_frames(vec![
            create_test_frame(
                1,
                0x01,
                0x05,
                req_headers,
                create_test_event(848, 0x8480, 1, 100),
            ),
            create_test_frame(
                1,
                0x01,
                0x04,
                unresolved_resp_headers,
                create_test_event(848, 0x8480, 0, 200),
            ),
            create_test_frame(
                1,
                0x00,
                0x00,
                Vec::new(),
                create_test_event(848, 0x8480, 0, 210),
            ),
            create_test_frame(
                1,
                0x00,
                0x00,
                compressed[..1].to_vec(),
                create_test_event(848, 0x8480, 0, 220),
            ),
            create_test_frame(
                1,
                0x00,
                0x00,
                compressed[1..split].to_vec(),
                create_test_event(848, 0x8480, 0, 250),
            ),
        ]);
        assert!(
            early.is_empty(),
            "split gzip magic bytes must still suppress premature raw SSE completion"
        );

        let completed = aggregator.process_frames(vec![create_test_frame(
            1,
            0x00,
            0x01,
            compressed[split..].to_vec(),
            create_test_event(848, 0x8480, 0, 300),
        )]);
        assert_eq!(completed.len(), 1);
        let events = completed[0]
            .response_sse_json_array()
            .expect("split-magic gzip body must decode cleanly on END_STREAM");
        assert_eq!(events[0]["choices"][0]["delta"]["content"], "split-magic");
    }
}
