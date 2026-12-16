//! HTTP Connection Aggregator - correlates HTTP requests with responses
//
//! This module implements the HTTP Aggregator specification for correlating
//! parsed HTTP requests and responses into complete request/response pairs.

use super::super::result::AggregatedResult;
use super::pair::HttpPair;
#[path = "pending_request.rs"]
mod pending_request;
#[path = "pending_response.rs"]
mod pending_response;
#[path = "pipelined.rs"]
mod pipelined;
use super::response::AggregatedResponse;
use super::sse_prefix::{SseReadState, repair_prefix};
use super::sse_stream::SseStream;
use crate::config::DEFAULT_CONNECTION_CAPACITY;
use crate::parser::http::{HttpParser, ParsedHttpMessage, ParsedRequest, ParsedResponse};
use crate::parser::sse::{ParsedSseEvent, SseParser};
use crate::probes::sslsniff::SslEvent;
use crate::utils::decompress::ZstdStreamDecoder;
use lru::LruCache;
use pending_response::{PendingResponse, is_informational};
#[path = "compact.rs"]
mod compact;
#[path = "lifecycle.rs"]
pub(crate) mod lifecycle;
#[cfg(test)]
#[path = "lifecycle_tests.rs"]
mod lifecycle_tests;
#[cfg(test)]
#[path = "pressure_tests.rs"]
mod pressure_tests;
#[path = "retained.rs"]
mod retained;
use std::cell::RefCell;
use std::num::NonZeroUsize;
use std::rc::Rc;
use std::time::{Duration, Instant};

/// Hard cap on a *compressed* SSE buffer awaiting completion. A malicious or
/// buggy stream that never sends a chunk terminator would otherwise grow this
/// buffer unboundedly — the decompression output cap in `utils::decompress`
/// does not help here because decoding only runs once the stream completes.
/// 8 MiB of compressed SSE is far beyond any real stream; on overflow the
/// stream is finalized best-effort so memory stays bounded.
const MAX_COMPRESSED_SSE_BUFFER: usize = 8 * 1024 * 1024;
const MAX_HTTP_HEADER_BYTES: usize = 64 * 1024;

/// Connection identifier - uniquely identifies an SSL connection
#[derive(Debug, Clone, Copy, Hash, Eq, PartialEq)]
pub struct ConnectionId {
    pub pid: u32,
    pub ssl_ptr: u64,
}

impl ConnectionId {
    /// Create from SslEvent
    pub fn from_ssl_event(event: &SslEvent) -> Self {
        ConnectionId {
            pid: event.pid,
            ssl_ptr: event.ssl_ptr,
        }
    }
}

/// Connection state machine
///
/// `pub(crate)`: this is aggregation-internal state (review F3) — no
/// crate-external consumer exists, and keeping it crate-private lets fields
/// evolve (e.g. the incremental zstd decoder) without breaking the lib API.
#[derive(Debug)]
pub(crate) enum ConnectionState {
    /// Idle - waiting for request
    ///
    /// Never constructed by the live state machine (states are removed, not
    /// reset, on completion) but still matched by drain/snapshot paths and
    /// constructed by tests; kept so the machine stays explicit about it.
    #[allow(dead_code)]
    Idle,
    /// Initial request bytes from one capture direction, awaiting a complete header block.
    RequestHeadersPending { event: Rc<SslEvent> },
    /// Request pending - waiting for response
    RequestPending { request: ParsedRequest },
    /// Request body pending - body not yet complete, waiting for more data or response
    RequestBodyPending {
        request: ParsedRequest,
        expected_body_len: Option<usize>,
        body_buffer: Vec<u8>,
    },
    /// HTTP response headers or body awaiting further SSL reads.
    ResponsePending {
        request: Option<ParsedRequest>,
        assembly: PendingResponse,
    },
    /// SSE active - response headers received, body streaming
    SseActive {
        request: Option<ParsedRequest>,
        response_headers: ParsedResponse,
        sse_events: Vec<ParsedSseEvent>,
        /// Raw (chunk-framed, still content-encoded) body bytes, buffered for a
        /// *compressed* SSE stream and decoded once the stream completes.
        /// `None` means an uncompressed stream parsed live via `process_sse_event`
        /// (unchanged legacy behaviour).
        compressed_buffer: Option<Vec<u8>>,
        /// Response `Content-Encoding`, used to decode `compressed_buffer`.
        content_encoding: Option<String>,
        /// Incremental zstd decoder fed as compressed fragments arrive, so a
        /// stream whose frame never closes (HTTP/2 framing, missing chunked
        /// terminator) still decodes from the blocks flushed so far (#2267).
        /// Interior mutability lets borrowed drain enrichment read flushed
        /// output before ownership passes to finalization.
        zstd_decoder: Option<Rc<RefCell<ZstdStreamDecoder>>>,
    },
}

/// Snapshot of memory and lifecycle state retained by HTTP correlation.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub(crate) struct ConnectionMetrics {
    /// Estimated payload bytes retained across all connection caches.
    pub connection_cache_bytes: usize,
    /// In-flight non-idle connections awaiting correlation or completion.
    pub pending_connection_count: usize,
    /// Estimated payload bytes retained by in-flight connections.
    pub pending_connection_bytes: usize,
    /// Cumulative LRU, TTL, and oversized-body evictions.
    pub eviction_count: u64,
}

impl ConnectionMetrics {
    /// Combine independently retained HTTP/1 and HTTP/2 correlation state.
    pub(crate) fn saturating_add(self, other: Self) -> Self {
        Self {
            connection_cache_bytes: self
                .connection_cache_bytes
                .saturating_add(other.connection_cache_bytes),
            pending_connection_count: self
                .pending_connection_count
                .saturating_add(other.pending_connection_count),
            pending_connection_bytes: self
                .pending_connection_bytes
                .saturating_add(other.pending_connection_bytes),
            eviction_count: self.eviction_count.saturating_add(other.eviction_count),
        }
    }
}

/// HTTP Connection Aggregator
#[derive(Debug)]
pub struct HttpConnectionAggregator {
    connections: LruCache<ConnectionId, ConnectionState>,
    pipelined: std::collections::HashMap<ConnectionId, std::collections::VecDeque<SslEvent>>,
    replay_queue: std::collections::VecDeque<SslEvent>,
    replaying: bool,
    /// Raw bytes received as RawData while the connection is in an
    /// uncompressed SseActive state. Any provider's SSE event can span
    /// multiple TLS records: the first chunk parses as a SseEvent (with
    /// truncated data), and subsequent chunks have no `data:` prefix so they
    /// arrive as RawData. Buffering them lets us reconstruct the original
    /// event for token-usage extraction when the stream ends. Without this,
    /// a split event's fragment is dropped and the reconstructed content is
    /// silently corrupted.
    sse_continuation_buffers: LruCache<ConnectionId, Vec<u8>>,
    /// Bounded source-pointer dedup and one-time stream-prefix state.
    /// Shares the existing connection cleanup and eviction lifecycle.
    sse_read_state: LruCache<ConnectionId, SseReadState>,
    /// Last activity timestamp per connection, used for idle timeout eviction.
    last_activity: LruCache<ConnectionId, Instant>,
    /// Connections already snapshotted after idle timeout.
    idle_snapshotted: LruCache<ConnectionId, ()>,
    /// Maximum bytes buffered per connection (request body or compressed SSE).
    max_body_bytes: usize,
    /// Maximum HTTP/1 headers accepted per message when the aggregator
    /// re-parses header blocks (interim 1xx chains and the byte-assembly
    /// path). Mirrors `AgentsightConfig::max_headers` so a raised cap
    /// applies to every HTTP/1 header parse, not only the first one.
    max_headers: usize,
    /// Soft timeout for pending snapshots and empty connection cleanup.
    idle_timeout: Duration,
    /// Cumulative automatic eviction count for diagnostics.
    eviction_count: u64,
    bytes_budget: usize,
    max_sse_retained_bytes: usize,
    hard_timeout: Duration,
    ready: Vec<AggregatedResult>,
    compact_sse: bool,
    sse_streams: LruCache<ConnectionId, SseStream>,
    sse_errors: LruCache<ConnectionId, crate::aggregator::RemoveReason>,
    /// Bounded markers prevent abandoned SSE tails from restarting correlation.
    retired_sse: LruCache<ConnectionId, (Instant, crate::aggregator::RemoveReason)>,
    /// Payload-free capacity reservations bridge requests on keep-alive connections.
    recently_completed: LruCache<ConnectionId, Instant>,
    request_chunks: LruCache<ConnectionId, super::chunk_stream::ChunkStream>,
    retained: std::collections::HashMap<ConnectionId, retained::RetainedConnection>,
    retained_metrics: ConnectionMetrics,
}

/// Default per-connection body buffer cap (8 MiB).
const DEFAULT_MAX_BODY_BYTES: usize = 8 * 1024 * 1024;

/// Default idle timeout for connection states (60 s).
const DEFAULT_IDLE_TIMEOUT: Duration = Duration::from_secs(60);

impl Default for HttpConnectionAggregator {
    fn default() -> Self {
        Self::new()
    }
}

impl HttpConnectionAggregator {
    /// Create a new aggregator with default capacity and limits.
    pub fn new() -> Self {
        Self::with_capacity(DEFAULT_CONNECTION_CAPACITY)
    }

    /// Create a new aggregator with custom capacity and default limits.
    pub fn with_capacity(capacity: usize) -> Self {
        Self::with_limits(capacity, DEFAULT_MAX_BODY_BYTES, DEFAULT_IDLE_TIMEOUT)
    }

    /// Create a new aggregator with explicit capacity and memory/time limits.
    pub fn with_limits(capacity: usize, max_body_bytes: usize, idle_timeout: Duration) -> Self {
        // A zero capacity has no meaningful LRU; clamp to one so a
        // misconfigured caller gets maximum eviction instead of a panic —
        // the same graceful handling max_body_bytes receives below.
        let cap = NonZeroUsize::new(capacity.max(1)).unwrap_or(NonZeroUsize::MIN);
        HttpConnectionAggregator {
            connections: LruCache::new(cap),
            pipelined: std::collections::HashMap::new(),
            replay_queue: std::collections::VecDeque::new(),
            replaying: false,
            sse_continuation_buffers: LruCache::new(cap),
            sse_read_state: LruCache::new(cap),
            last_activity: LruCache::new(cap),
            idle_snapshotted: LruCache::new(cap),
            max_body_bytes: max_body_bytes.max(1024),
            max_headers: crate::config::DEFAULT_MAX_HEADERS,
            idle_timeout,
            eviction_count: 0,
            bytes_budget: crate::config::DEFAULT_CONNECTION_MAX_BYTES,
            max_sse_retained_bytes: max_body_bytes.max(1024),
            hard_timeout: Duration::from_secs(crate::config::DEFAULT_CONNECTION_HARD_TIMEOUT_SECS),
            ready: Vec::new(),
            compact_sse: false,
            sse_streams: LruCache::new(cap),
            sse_errors: LruCache::new(cap),
            retired_sse: LruCache::new(cap),
            recently_completed: LruCache::new(cap),
            request_chunks: LruCache::new(cap),
            retained: std::collections::HashMap::new(),
            retained_metrics: ConnectionMetrics::default(),
        }
    }

    /// Current per-connection body buffer cap.
    pub fn max_body_bytes(&self) -> usize {
        self.max_body_bytes
    }

    /// Apply shared retention limits from runtime configuration.
    pub(crate) fn configure_retention(&mut self, limits: &crate::config::RuntimeLimits) {
        self.bytes_budget = limits.connection_max_bytes;
        self.max_sse_retained_bytes = limits.max_sse_retained_bytes.max(1024);
        self.hard_timeout = Duration::from_secs(limits.connection_hard_timeout_secs);
    }

    /// Set the HTTP/1 header cap for the aggregator's re-parse sites.
    ///
    /// Clamped to at least one, matching [`crate::parser::http::HttpParser::with_max_headers`]:
    /// a zero cap would reject every header block outright.
    pub fn set_max_headers(&mut self, max_headers: usize) {
        self.max_headers = max_headers.max(1);
    }

    /// Current HTTP/1 header cap for the aggregator's re-parse sites.
    pub fn max_headers(&self) -> usize {
        self.max_headers
    }

    /// Run periodic inactivity and byte-limit maintenance.
    pub fn evict_idle_and_oversized(&mut self) {
        self.tick(Instant::now());
    }

    /// Record activity timestamp for a connection.
    fn touch(&mut self, key: &ConnectionId) {
        self.connections.promote(key);
        self.last_activity.push(*key, Instant::now());
    }

    /// Parse initial SSE body bytes from the first HTTP response packet.
    ///
    /// When HTTP response headers and the first SSE `data:` chunk arrive in the
    /// same SSL_read buffer, the parser only emits `ParsedResponse`. Downstream
    /// SSE analysis consumes `sse_events`, so we must convert the response body
    /// into initial `ParsedSseEvent`s before entering `SseActive`.
    fn initial_sse_events(response: &ParsedResponse) -> Vec<ParsedSseEvent> {
        let body = response.body();
        if body.is_empty() {
            return Vec::new();
        }

        let synthetic_event = std::rc::Rc::new(SslEvent {
            source: response.source_event.source,
            timestamp_ns: response.source_event.timestamp_ns,
            delta_ns: response.source_event.delta_ns,
            pid: response.source_event.pid,
            tid: response.source_event.tid,
            uid: response.source_event.uid,
            len: body.len() as u32,
            rw: response.source_event.rw,
            comm: response.source_event.comm.clone(),
            buf: body.to_vec(),
            is_handshake: response.source_event.is_handshake,
            ssl_ptr: response.source_event.ssl_ptr,
        });

        SseParser::new().parse_at_stream_start(synthetic_event)
    }

    /// Decide the initial SSE state from response headers.
    ///
    /// Returns `(initial_sse_events, compressed_buffer, content_encoding,
    /// zstd_decoder)`. `compressed_buffer == Some(..)` marks a *compressed*
    /// stream whose body must be buffered and decoded at completion; `None`
    /// keeps the legacy live-parse path for uncompressed streams. Compression
    /// is detected from the `Content-Encoding` header, with a magic-byte
    /// fallback (gzip `1f 8b`, zstd `28 b5 2f fd`) for cases where the header
    /// is absent. `zstd_decoder == Some(..)` additionally enables incremental
    /// decoding for non-chunked zstd streams (#2267).
    #[cfg(test)]
    fn sse_entry_state(
        response: &ParsedResponse,
    ) -> (
        Vec<ParsedSseEvent>,
        Option<Vec<u8>>,
        Option<String>,
        Option<Rc<RefCell<ZstdStreamDecoder>>>,
    ) {
        Self::sse_entry_state_with_limit(response, MAX_COMPRESSED_SSE_BUFFER)
    }

    pub(super) fn sse_entry_state_with_limit(
        response: &ParsedResponse,
        max_bytes: usize,
    ) -> (
        Vec<ParsedSseEvent>,
        Option<Vec<u8>>,
        Option<String>,
        Option<Rc<RefCell<ZstdStreamDecoder>>>,
    ) {
        let enc = response.content_encoding().map(|e| e.trim().to_lowercase());
        let initial = match Self::response_content_length(response) {
            Some(expected) => &response.body()[..response.body().len().min(expected)],
            None => response.body(),
        };
        // Magic-byte sniffing exists for HPACK-stateless HTTP/2 where the
        // header is unresolvable — it must not override an explicit non-zstd
        // Content-Encoding whose payload happens to start with the zstd magic
        // (review F2: that would route gzip/br bodies into the zstd decoder).
        let header_says_other = matches!(
            enc.as_deref(),
            Some("gzip") | Some("x-gzip") | Some("deflate") | Some("br")
        );
        let is_zstd = enc.as_deref() == Some("zstd")
            || (!header_says_other
                && initial.len() >= 4
                && initial[0] == 0x28
                && initial[1] == 0xb5
                && initial[2] == 0x2f
                && initial[3] == 0xfd);
        let compressed = matches!(
            enc.as_deref(),
            Some("gzip") | Some("x-gzip") | Some("deflate") | Some("zstd") | Some("br")
        ) || (initial.len() >= 2 && initial[0] == 0x1f && initial[1] == 0x8b)
            || is_zstd;

        if compressed {
            // Without chunked framing the raw bytes are a bare zstd stream, so
            // fragments can be decoded incrementally as they arrive. Deferred
            // whole-buffer decoding would need the frame epilogue, which a
            // gateway flushing per event only emits at stream end — or never,
            // when the stream is finalized by a drain path (#2267). The
            // chunk-framed path keeps the legacy decode-at-terminator flow
            // because its bytes are interleaved with chunk-size framing.
            let zstd_decoder = if is_zstd && !Self::is_chunked_response(response) {
                let mut decoder = ZstdStreamDecoder::new();
                decoder.feed(&initial[..initial.len().min(max_bytes)]);
                Some(Rc::new(RefCell::new(decoder)))
            } else {
                None
            };
            (Vec::new(), Some(initial.to_vec()), enc, zstd_decoder)
        } else {
            (Self::initial_sse_events(response), None, enc, None)
        }
    }

    /// Seed the SSE continuation buffer with the first response read's body.
    ///
    /// [`SseParser::parse`] only yields newline-terminated lines, so a `data:`
    /// line torn by the TLS record boundary between the first and second read
    /// produces no event — and only reads *after* the headers reach
    /// `process_sse_event` / `process_raw_body_data`, the two continuation
    /// producers. Without seeding, the buffer starts at the second read and
    /// the torn event's first half is gone for good: the downstream
    /// reassembly (`extract_token_from_sse`'s continuation fallback) cannot
    /// recover a usage that straddled the boundary. Compressed streams keep
    /// their whole body in `compressed_buffer` instead, so only the
    /// uncompressed live-parse path seeds here.
    fn seed_sse_continuation_from_initial_body(
        &mut self,
        connection_id: &ConnectionId,
        response_headers: &ParsedResponse,
    ) {
        if self.sse_streams.contains(connection_id) {
            return;
        }
        const MAX_CONTINUATION_BYTES: usize = 1 << 20; // 1 MiB cap
        let body = response_headers.body();
        if body.is_empty() {
            return;
        }
        let buf = self
            .sse_continuation_buffers
            .get_or_insert_mut(*connection_id, Vec::new);
        let remaining = MAX_CONTINUATION_BYTES.saturating_sub(buf.len());
        let take = body.len().min(remaining);
        if take > 0 {
            buf.extend_from_slice(&body[..take]);
        }
    }

    /// Decode a buffered *compressed* SSE body into parsed events. Shared by the
    /// live completion path (`finish_compressed_sse`) and the drain path
    /// (`drain_and_persist_dead_connections`) so both decode identically. `src`
    /// supplies provenance (pid/tid/uid/comm/timestamps) for the synthetic event
    /// handed to the parser; callers should pass the read that completed the
    /// stream so the decoded events' timestamps reflect when its data arrived.
    pub(crate) fn decode_compressed_sse(
        raw_buffer: &[u8],
        content_encoding: Option<&str>,
        is_chunked: bool,
        zstd_decoder: Option<&RefCell<ZstdStreamDecoder>>,
        src: &SslEvent,
    ) -> Vec<ParsedSseEvent> {
        // Prefer the incremental decoder output: it recovers every block the
        // gateway flushed even when the zstd frame never closed, which
        // whole-buffer decompression cannot (#2267). Empty output means the
        // decoder never produced anything (init failure or poisoned before
        // the first block), so fall back to whole-buffer decoding, which
        // still handles the closed-frame case.
        let decoder_output = zstd_decoder.map(|d| d.borrow_mut().decoded_output());
        let decompressed = match decoder_output {
            Some(out) if !out.is_empty() => out,
            _ => {
                let body = if is_chunked {
                    std::borrow::Cow::Owned(crate::utils::decompress::dechunk_body(raw_buffer))
                } else {
                    std::borrow::Cow::Borrowed(raw_buffer)
                };
                crate::utils::decompress::decompress_body(&body, content_encoding)
            }
        };
        let synthetic = std::rc::Rc::new(SslEvent {
            source: src.source,
            timestamp_ns: src.timestamp_ns,
            delta_ns: src.delta_ns,
            pid: src.pid,
            tid: src.tid,
            uid: src.uid,
            len: decompressed.len() as u32,
            rw: src.rw,
            comm: src.comm.clone(),
            buf: decompressed,
            is_handshake: src.is_handshake,
            ssl_ptr: src.ssl_ptr,
        });
        SseParser::new().parse_at_stream_start(synthetic)
    }

    /// Parse an RFC 9112 §6.3 `Content-Length` field value.
    ///
    /// Accepts a single ASCII decimal length or a comma-separated list of
    /// identical ASCII decimal lengths (e.g. `"42, 42"`). Rejects signed
    /// values (`"+42"`), empty items, non-digits, and conflicting values.
    pub(crate) fn parse_content_length(raw: &str) -> Option<usize> {
        let mut parsed: Option<usize> = None;
        for item in raw.split(',') {
            let token = item.trim();
            if token.is_empty() || !token.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            let value = token.parse::<usize>().ok()?;
            match parsed {
                Some(prev) if prev != value => return None,
                Some(_) => {}
                None => parsed = Some(value),
            }
        }
        parsed
    }

    /// Whether a response's final transfer coding is `chunked` (RFC 9112 §6.3).
    pub(crate) fn is_chunked_response(response_headers: &ParsedResponse) -> bool {
        response_headers
            .headers
            .get("transfer-encoding")
            .and_then(|v| v.rsplit(',').map(str::trim).find(|token| !token.is_empty()))
            .is_some_and(|token| token.eq_ignore_ascii_case("chunked"))
    }

    /// Declared `Content-Length` for a response without `Transfer-Encoding`,
    /// distinguishing an absent header (`Ok(None)`) from invalid or conflicting
    /// length values (`Err(...)`) per RFC 9112 §6.3.
    pub(crate) fn response_content_length_checked(
        response_headers: &ParsedResponse,
    ) -> Result<Option<usize>, &'static str> {
        let has_transfer_encoding = response_headers
            .headers
            .get("transfer-encoding")
            .is_some_and(|v| !v.trim().is_empty());
        if has_transfer_encoding {
            return Ok(None);
        }
        match response_headers.headers.get("content-length") {
            None => Ok(None),
            Some(v) => Self::parse_content_length(v)
                .map(Some)
                .ok_or("invalid or conflicting Content-Length header"),
        }
    }

    /// Declared `Content-Length` for a response without `Transfer-Encoding`.
    ///
    /// Per RFC 9112 §6.3, any non-empty `Transfer-Encoding` overrides
    /// `Content-Length`, so chunked or transfer-coded streams return `None`.
    pub(crate) fn response_content_length(response_headers: &ParsedResponse) -> Option<usize> {
        Self::response_content_length_checked(response_headers)
            .ok()
            .flatten()
    }

    /// Whether `event` carries raw body bytes for an active compressed SSE stream
    /// so the unified aggregator bypasses stateless SSE parsing.
    pub(crate) fn accepts_compressed_sse_bytes(&self, event: &SslEvent) -> bool {
        match self.connections.peek(&ConnectionId::from_ssl_event(event)) {
            Some(ConnectionState::SseActive {
                response_headers,
                compressed_buffer: Some(_),
                ..
            }) => response_headers.source_event.rw == event.rw,
            _ => false,
        }
    }

    /// Whether a buffered compressed SSE response has received its complete body.
    fn compressed_sse_complete(response_headers: &ParsedResponse, buf: &[u8]) -> bool {
        if Self::is_chunked_response(response_headers) {
            crate::utils::decompress::chunked_stream_complete(buf)
        } else if let Some(expected) = Self::response_content_length(response_headers) {
            buf.len() >= expected
        } else {
            false
        }
    }

    /// Finalize a live-parsed SSE stream whose event list is already complete.
    ///
    /// Shared by the terminator path in `process_sse_event` and the
    /// initial-body terminator check in `process_response` so both build the
    /// same `SseComplete`/`ResponseOnly` result.
    fn finish_sse(
        &mut self,
        connection_id: ConnectionId,
        request: Option<ParsedRequest>,
        response_headers: ParsedResponse,
        sse_events: Vec<ParsedSseEvent>,
    ) -> AggregatedResult {
        let mut response = AggregatedResponse::from_parsed(response_headers);
        if let Some(stream) = self.sse_streams.pop(&connection_id) {
            let (events, count, timestamp) = stream.into_events();
            response.set_sse_events(events);
            response.captured_sse_event_count = Some(count);
            response.completion_timestamp_ns = Some(timestamp);
        } else {
            response.set_sse_events(sse_events);
        }
        response.sse_continuation_bytes = self.sse_continuation_buffers.pop(&connection_id);
        if request
            .as_ref()
            .is_some_and(|request| crate::parser::llm::is_qoder_path(&request.path))
        {
            response.recover_fragmented_gateway_events();
        }
        self.sse_read_state.pop(&connection_id);

        if let Some(req) = request {
            let parsed = response.parsed.clone();
            let mut pair = HttpPair::from_parsed(connection_id, req, parsed);
            pair.response = response;
            AggregatedResult::SseComplete(pair)
        } else {
            AggregatedResult::ResponseOnly {
                connection_id,
                response,
            }
        }
    }

    /// Finalize a compressed SSE stream: de-frame chunked transfer-encoding,
    /// decompress the buffered body, parse it into SSE events, and build the
    /// aggregated result (mirrors the live `SseComplete` construction).
    ///
    /// `completion_event` is the read that completed the stream (the one
    /// carrying the final body bytes or terminator). Its provenance stamps
    /// every decoded event, so passing the response-headers event would
    /// collapse `end_timestamp_ns` to the header round-trip.
    fn finish_compressed_sse(
        connection_id: ConnectionId,
        request: Option<ParsedRequest>,
        response_headers: ParsedResponse,
        content_encoding: Option<String>,
        raw_buffer: Vec<u8>,
        zstd_decoder: Option<Rc<RefCell<ZstdStreamDecoder>>>,
        completion_event: &SslEvent,
    ) -> AggregatedResult {
        let is_chunked = Self::is_chunked_response(&response_headers);
        let sse_events = Self::decode_compressed_sse(
            &raw_buffer,
            content_encoding.as_deref(),
            is_chunked,
            zstd_decoder.as_deref(),
            completion_event,
        );
        log::debug!(
            "[HttpAggregator] Decoded compressed SSE | conn={connection_id:?} | encoding={content_encoding:?} | events={}",
            sse_events.len(),
        );

        let mut response = AggregatedResponse::from_parsed(response_headers);
        response.set_sse_events(sse_events);

        if let Some(req) = request {
            let parsed = response.parsed.clone();
            let mut pair = HttpPair::from_parsed(connection_id, req, parsed);
            pair.response = response;
            AggregatedResult::SseComplete(pair)
        } else {
            AggregatedResult::ResponseOnly {
                connection_id,
                response,
            }
        }
    }

    /// Process HTTP Request (from HTTP Parser)
    pub fn process_request(&mut self, mut request: ParsedRequest) {
        let tail = pipelined::request_tail(&request);
        if let Some(tail) = &tail {
            let length = request.body().len().saturating_sub(tail.buf.len());
            request.set_reassembled_body(request.body()[..length].to_vec());
            request.source_event = Rc::new(request.source_event.metadata_only());
        }
        self.process_request_inner(request);
        if let Some(tail) = tail {
            self.queue_pipelined(tail);
        }
    }

    fn process_request_inner(&mut self, mut request: ParsedRequest) {
        let connection_id = ConnectionId::from_ssl_event(&request.source_event);
        if self.connections.contains(&connection_id) {
            self.abandon(&connection_id, crate::aggregator::RemoveReason::Replaced);
        }
        self.retired_sse.pop(&connection_id);
        if !self.ensure_room(&connection_id) {
            self.reject_capacity(connection_id, ConnectionState::RequestPending { request });
            return;
        }
        self.idle_snapshotted.pop(&connection_id);

        if matches!(
            self.connections.peek(&connection_id),
            Some(ConnectionState::ResponsePending { .. })
        ) {
            log::warn!(
                "[HttpAggregator] new request replaced incomplete response | conn={connection_id:?}"
            );
        }

        // Check if body is complete by comparing with Content-Length
        let content_length: Option<usize> = request
            .headers
            .get("content-length")
            .and_then(|v| Self::parse_content_length(v));
        // RFC 9112 §6.3: when a message carries Transfer-Encoding with `chunked`
        // as its final transfer coding, chunked framing overrides Content-Length.
        let is_chunked = request
            .headers
            .get("transfer-encoding")
            .and_then(|v| v.rsplit(',').map(str::trim).find(|token| !token.is_empty()))
            .is_some_and(|token| token.eq_ignore_ascii_case("chunked"));

        if request.body().len() > self.max_body_bytes
            || content_length.is_some_and(|len| len > self.max_body_bytes)
        {
            lifecycle::metadata_request(&mut request);
            self.insert(connection_id, ConnectionState::RequestPending { request });
            self.abandon(&connection_id, crate::aggregator::RemoveReason::OverBudget);
            return;
        }

        let body_complete = if is_chunked {
            // Detect completion by walking the chunk framing, not by scanning
            // for the terminator bytes: the 5-byte pattern can occur inside
            // chunk *data* (a prompt quoting a chunked example), which ended
            // the body mid-stream. Same helper the compressed-response path
            // uses (e6c787258). This must win over Content-Length so a proxy
            // that adds a length to an already-chunked body cannot truncate
            // it.
            crate::utils::decompress::chunked_stream_complete(request.body())
        } else if let Some(cl) = content_length {
            request.body_len >= cl
        } else {
            true // No Content-Length and not chunked → body is complete
        };

        if body_complete {
            // One TLS read can carry the declared body plus the next
            // pipelined request (or simply more bytes than Content-Length).
            // Keeping the surplus makes `json_body` reject the whole body as
            // trailing garbage, silently dropping the request view; the
            // split-read path already truncates to the declared length.
            if let Some(content_length) =
                content_length.filter(|length| !is_chunked && request.body_len > *length)
            {
                let body = request.body()[..content_length].to_vec();
                request.set_reassembled_body(body);
                request.source_event = Rc::new(request.source_event.metadata_only());
            }
            log::trace!(
                "[HttpAggregator] State transition: -> RequestPending | conn={:?} | method={} | path={}",
                connection_id,
                request.method,
                request.path,
            );
            self.insert(connection_id, ConnectionState::RequestPending { request });
        } else {
            log::debug!(
                "[HttpAggregator] State transition: -> RequestBodyPending | conn={:?} | method={} | path={} | body_len={} | content_length={:?}",
                connection_id,
                request.method,
                request.path,
                request.body_len,
                content_length,
            );
            let mut initial_body = Vec::with_capacity(
                content_length
                    .unwrap_or(request.body().len())
                    .min(self.max_body_bytes),
            );
            initial_body.extend_from_slice(request.body());
            let mut framing_error = false;
            if is_chunked {
                let mut chunks = super::chunk_stream::ChunkStream::default();
                if let Err(error) = chunks.feed(&initial_body, |_| Ok(())) {
                    log::warn!(
                        "Cannot frame initial request body | conn={connection_id:?}: {error}"
                    );
                    framing_error = true;
                }
                self.request_chunks.put(connection_id, chunks);
            }
            request.source_event = Rc::new(request.source_event.metadata_only());
            request.body_offset = 0;
            request.body_len = 0;
            request.reassembled_body = None;
            self.insert(
                connection_id,
                ConnectionState::RequestBodyPending {
                    request,
                    // A chunked body is framed by its chunk walk, so the
                    // conflicting Content-Length must not also bound it.
                    expected_body_len: content_length.filter(|_| !is_chunked),
                    body_buffer: initial_body,
                },
            );
            if framing_error {
                self.abandon(
                    &connection_id,
                    crate::aggregator::RemoveReason::ProtocolError,
                );
            }
        }
    }

    /// Process HTTP Response (from HTTP Parser)
    /// Returns completed HttpPair or SSE started signal
    pub fn process_response(&mut self, mut response: ParsedResponse) -> Option<AggregatedResult> {
        let tail = pipelined::response_tail(&response);
        if tail.is_some() {
            if let Ok(Some(length)) = Self::response_content_length_checked(&response) {
                response.body_len = length;
                let frame_end = response.body_offset + length;
                response.source_event = Rc::new(pipelined::capture_slice(
                    &response.source_event,
                    &response.source_event.buf[..frame_end],
                ));
            }
        }
        let result = self.process_response_inner(response);
        self.record_completed(result.as_ref());
        if let Some(tail) = tail {
            self.replay_capture(tail);
        }
        result
    }

    fn enter_sse_response(
        &mut self,
        connection_id: ConnectionId,
        request: Option<ParsedRequest>,
        mut response_headers: ParsedResponse,
    ) -> Option<AggregatedResult> {
        if let Err(err) = Self::response_content_length_checked(&response_headers) {
            log::warn!("[HttpAggregator] invalid SSE framing | conn={connection_id:?}: {err}");
            response_headers.body_len = 0;
            response_headers.body_offset = 0;
            response_headers.source_event = Rc::new(response_headers.source_event.metadata_only());
            self.insert(
                connection_id,
                ConnectionState::SseActive {
                    request,
                    response_headers,
                    sse_events: Vec::new(),
                    compressed_buffer: None,
                    content_encoding: None,
                    zstd_decoder: None,
                },
            );
            self.abandon(
                &connection_id,
                crate::aggregator::RemoveReason::ProtocolError,
            );
            return None;
        }
        let (sse_events, mut compressed_buffer, content_encoding, zstd_decoder) =
            self.sse_entry_state_for_connection(connection_id, &response_headers, request.as_ref());
        // Seed before `body_len` is zeroed: `body()` indexes the response's
        // own read, which no later continuation producer ever sees again.
        if compressed_buffer.is_none() {
            self.seed_sse_continuation_from_initial_body(&connection_id, &response_headers);
        }
        response_headers.body_len = 0;
        if self.sse_streams.contains(&connection_id) {
            response_headers.body_offset = 0;
            response_headers.source_event = Rc::new(response_headers.source_event.metadata_only());
        }
        // The whole compressed body arrived with the headers, so
        // the response's own event is the completing read.
        let completion_event = response_headers.source_event.clone();
        if let Some(mut buf) = compressed_buffer.take() {
            let limit = MAX_COMPRESSED_SSE_BUFFER.min(self.max_sse_retained_bytes);
            let retained = buf.len().saturating_add(
                zstd_decoder
                    .as_ref()
                    .map_or(0, |decoder| decoder.borrow().retained_bytes()),
            );
            if retained > limit {
                buf.truncate(limit);
                log::warn!(
                    "[HttpAggregator] initial compressed SSE retained bytes ({retained}) exceeded {limit}, finalizing best-effort | conn={connection_id:?}"
                );
                self.insert(
                    connection_id,
                    ConnectionState::SseActive {
                        request,
                        response_headers,
                        sse_events,
                        compressed_buffer: Some(buf),
                        content_encoding,
                        zstd_decoder,
                    },
                );
                self.abandon(&connection_id, crate::aggregator::RemoveReason::OverBudget);
                return None;
            }
            if Self::compressed_sse_complete(&response_headers, &buf) {
                return Some(Self::finish_compressed_sse(
                    connection_id,
                    request,
                    response_headers,
                    content_encoding,
                    buf,
                    zstd_decoder,
                    completion_event.as_ref(),
                ));
            }
            compressed_buffer = Some(buf);
        }
        // A short stream can be fully contained in the first read
        // (headers and terminator in one buffer). Completion is
        // otherwise only detected on a later read by
        // `process_sse_event`, so without this check the call
        // lingers in SseActive until the idle drain records it as
        // interrupted — or is lost when the connection is reused.
        if compressed_buffer.is_none() && sse_events.iter().any(ParsedSseEvent::is_done) {
            return Some(self.finish_sse(connection_id, request, response_headers, sse_events));
        }
        self.insert(
            connection_id,
            ConnectionState::SseActive {
                request,
                response_headers,
                sse_events,
                compressed_buffer,
                content_encoding,
                zstd_decoder,
            },
        );
        None
    }

    fn process_response_inner(&mut self, mut response: ParsedResponse) -> Option<AggregatedResult> {
        let connection_id = ConnectionId::from_ssl_event(&response.source_event);
        if self
            .retired_sse
            .peek(&connection_id)
            .is_some_and(|(_, reason)| *reason == crate::aggregator::RemoveReason::CapacityRejected)
        {
            return None;
        }
        self.retired_sse.pop(&connection_id);

        while is_informational(response.status_code) {
            if response.body().is_empty() {
                return None;
            }
            let mut event = response.source_event.metadata_only();
            event.buf = response.body().to_vec();
            event.len = event.buf.len() as u32;
            let event = Rc::new(event);
            match HttpParser::with_max_headers(self.max_headers).parse(Rc::clone(&event)) {
                Ok(ParsedHttpMessage::Response(next)) => response = next,
                _ => return self.process_response_bytes(&event),
            }
        }
        if matches!(
            self.connections.peek(&connection_id),
            Some(ConnectionState::RequestHeadersPending { .. })
        ) {
            self.abandon(&connection_id, crate::aggregator::RemoveReason::Replaced);
        }
        let state = self
            .connections
            .pop(&connection_id)
            .unwrap_or(ConnectionState::Idle);
        if !self.ensure_room(&connection_id) {
            let end_timestamp_ns = response.source_event.timestamp_ns;
            self.reject_capacity(
                connection_id,
                ConnectionState::ResponsePending {
                    request: None,
                    assembly: PendingResponse::Body {
                        response,
                        framing: pending_response::Framing::Length(0),
                        end_timestamp_ns,
                    },
                },
            );
            return None;
        }
        self.touch(&connection_id);

        match state {
            ConnectionState::RequestBodyPending {
                request,
                expected_body_len,
                mut body_buffer,
            } => {
                // Response arrived → request must be complete (server replies only after full request)
                log::debug!(
                    "[HttpAggregator] State transition: RequestBodyPending -> Complete (response-driven) | conn={:?} | buffered={}",
                    connection_id,
                    body_buffer.len(),
                );
                if let Some(cl) = expected_body_len {
                    body_buffer.truncate(cl);
                }
                let mut completed_request = request;
                completed_request.set_reassembled_body(body_buffer);

                if response.is_sse() {
                    self.enter_sse_response(connection_id, Some(completed_request), response)
                } else {
                    self.start_response(connection_id, Some(completed_request), response)
                }
            }
            ConnectionState::RequestPending { request } => {
                if response.is_sse() {
                    log::trace!(
                        "[HttpAggregator] State transition: RequestPending -> SseActive | conn={:?} | status={}",
                        connection_id,
                        response.status_code,
                    );
                    self.enter_sse_response(connection_id, Some(request), response)
                } else {
                    log::trace!(
                        "[HttpAggregator] State transition: RequestPending -> Complete | conn={:?} | status={}",
                        connection_id,
                        response.status_code,
                    );
                    self.start_response(connection_id, Some(request), response)
                }
            }
            ConnectionState::Idle | ConnectionState::RequestHeadersPending { .. } => {
                if response.is_sse() {
                    // SSE response without prior request - still need to wait for SSE events
                    log::trace!(
                        "[HttpAggregator] State transition: Idle -> SseActive (no request) | conn={:?} | status={}",
                        connection_id,
                        response.status_code
                    );
                    self.enter_sse_response(connection_id, None, response)
                } else {
                    log::trace!(
                        "[HttpAggregator] State transition: Idle -> ResponseOnly | conn={:?} | status={}",
                        connection_id,
                        response.status_code
                    );
                    self.start_response(connection_id, None, response)
                }
            }
            ConnectionState::SseActive { .. } | ConnectionState::ResponsePending { .. } => {
                log::trace!(
                    "[HttpAggregator] State transition: SseActive (unexpected response) | conn={connection_id:?}"
                );
                // Response on SSE connection - shouldn't happen normally
                // Restore state and return None
                self.insert(connection_id, state);
                None
            }
        }
    }

    /// Process raw body data (continuation bytes for an in-progress request)
    pub fn process_raw_body_data(&mut self, ssl_event: &SslEvent) -> Option<AggregatedResult> {
        if self.discard_retired_sse(ssl_event) {
            return None;
        }
        let split = self.response_remaining(ssl_event).filter(|remaining| {
            *remaining > 0
                && *remaining < ssl_event.buf.len()
                && pipelined::starts_response(&ssl_event.buf[*remaining..])
        });
        let prefix = split.map(|end| pipelined::capture_slice(ssl_event, &ssl_event.buf[..end]));
        let result = self.process_raw_body_data_inner(prefix.as_ref().unwrap_or(ssl_event));
        self.record_completed(result.as_ref());
        if let Some(end) = split {
            self.replay_capture(pipelined::capture_slice(ssl_event, &ssl_event.buf[end..]));
        }
        result
    }

    fn process_raw_body_data_inner(&mut self, ssl_event: &SslEvent) -> Option<AggregatedResult> {
        if self.accepts_pipelined_request_bytes(ssl_event) {
            self.queue_pipelined(ssl_event.clone());
            return None;
        }
        if self.accepts_request_header_bytes(ssl_event) {
            self.process_request_header_bytes(ssl_event);
            return None;
        }
        if self.accepts_compact_sse_bytes(ssl_event) {
            return self.process_compact_sse_bytes(ssl_event);
        }
        let connection_id = ConnectionId::from_ssl_event(ssl_event);
        if matches!(
            self.connections.peek(&connection_id),
            Some(ConnectionState::RequestHeadersPending { .. })
        ) {
            return None;
        }
        if self.accepts_response_bytes(ssl_event) || self.starts_response(ssl_event) {
            return self.process_response_bytes(ssl_event);
        }
        if self.ignores_legacy_sse(&connection_id, ssl_event.rw) {
            return None;
        }
        let state = self.connections.pop(&connection_id)?;

        match state {
            ConnectionState::RequestBodyPending {
                request,
                expected_body_len,
                mut body_buffer,
            } => {
                let data = &ssl_event.buf[..ssl_event.buf_size() as usize];
                let remaining = self.max_body_bytes.saturating_sub(body_buffer.len());
                let take = remaining.min(data.len());
                body_buffer.reserve_exact(take);
                body_buffer.extend_from_slice(&data[..take]);
                if take != data.len() {
                    self.insert(
                        connection_id,
                        ConnectionState::RequestBodyPending {
                            request,
                            expected_body_len,
                            body_buffer,
                        },
                    );
                    self.abandon(&connection_id, crate::aggregator::RemoveReason::OverBudget);
                    return None;
                }

                // Check if body is now complete
                let mut framing_error = false;
                let complete = match expected_body_len {
                    Some(cl) => body_buffer.len() >= cl,
                    None => {
                        // chunked: same framed check as process_request
                        self.request_chunks.get_mut(&connection_id).is_some_and(|chunks| {
                            if let Err(error) = chunks.feed(data, |_| Ok(())) {
                                log::warn!("Cannot frame request continuation | conn={connection_id:?}: {error}");
                                framing_error = true;
                                return false;
                            }
                            chunks.done()
                        })
                    }
                };

                if framing_error {
                    self.insert(
                        connection_id,
                        ConnectionState::RequestBodyPending {
                            request,
                            expected_body_len,
                            body_buffer,
                        },
                    );
                    self.abandon(
                        &connection_id,
                        crate::aggregator::RemoveReason::ProtocolError,
                    );
                    return None;
                }
                if complete {
                    log::debug!(
                        "[HttpAggregator] State transition: RequestBodyPending -> RequestPending (body complete) | conn={:?} | total_body={}",
                        connection_id,
                        body_buffer.len(),
                    );
                    let tail = expected_body_len.and_then(|cl| {
                        let bytes = body_buffer.get(cl..)?;
                        (!bytes.is_empty()).then(|| pipelined::capture_slice(ssl_event, bytes))
                    });
                    if let Some(cl) = expected_body_len {
                        body_buffer.truncate(cl);
                    }
                    self.request_chunks.pop(&connection_id);
                    if body_buffer.capacity()
                        > body_buffer.len().saturating_add(body_buffer.len() / 4)
                    {
                        body_buffer.shrink_to_fit();
                    }
                    let mut completed_request = request;
                    completed_request.set_reassembled_body(body_buffer);
                    self.insert(
                        connection_id,
                        ConnectionState::RequestPending {
                            request: completed_request,
                        },
                    );
                    if let Some(tail) = tail {
                        self.queue_pipelined(tail);
                    }
                } else {
                    log::trace!(
                        "[HttpAggregator] RequestBodyPending: buffered more data | conn={:?} | total={}",
                        connection_id,
                        body_buffer.len(),
                    );
                    self.insert(
                        connection_id,
                        ConnectionState::RequestBodyPending {
                            request,
                            expected_body_len,
                            body_buffer,
                        },
                    );
                }
                None
            }
            ConnectionState::SseActive {
                request,
                response_headers,
                sse_events,
                compressed_buffer: Some(mut buf),
                content_encoding,
                zstd_decoder,
            } => {
                // Compressed SSE body bytes: the parser forwards them as RawData
                // because they don't parse as SSE text. Buffer until the chunked
                // terminator or declared Content-Length, then de-frame + decompress + parse.
                let raw_data = &ssl_event.buf[..ssl_event.buf_size() as usize];
                let data = match Self::response_content_length(&response_headers) {
                    Some(expected) => {
                        &raw_data[..raw_data.len().min(expected.saturating_sub(buf.len()))]
                    }
                    None => raw_data,
                };
                // Also decode incrementally so a zstd frame that never closes
                // (HTTP/2, missing terminator) still yields its events (#2267).
                // The raw buffer is kept in parallel: it feeds the completion
                // check and the whole-buffer fallback.
                let limit = MAX_COMPRESSED_SSE_BUFFER.min(self.max_sse_retained_bytes);
                let take = data.len().min(limit.saturating_sub(buf.len()));
                if let Some(decoder) = &zstd_decoder {
                    decoder.borrow_mut().feed(&data[..take]);
                }
                buf.extend_from_slice(&data[..take]);
                let retained = buf.len().saturating_add(
                    zstd_decoder
                        .as_ref()
                        .map_or(0, |decoder| decoder.borrow().retained_bytes()),
                );
                if take != data.len() || retained > limit {
                    log::warn!(
                        "[HttpAggregator] compressed SSE retained bytes ({retained}) exceeded {limit}, finalizing best-effort | conn={connection_id:?}"
                    );
                    self.insert(
                        connection_id,
                        ConnectionState::SseActive {
                            request,
                            response_headers,
                            sse_events,
                            content_encoding,
                            compressed_buffer: Some(buf),
                            zstd_decoder,
                        },
                    );
                    self.abandon(&connection_id, crate::aggregator::RemoveReason::OverBudget);
                    return None;
                }
                if Self::compressed_sse_complete(&response_headers, &buf) {
                    Some(Self::finish_compressed_sse(
                        connection_id,
                        request,
                        response_headers,
                        content_encoding,
                        buf,
                        zstd_decoder,
                        ssl_event,
                    ))
                } else {
                    self.insert(
                        connection_id,
                        ConnectionState::SseActive {
                            request,
                            response_headers,
                            sse_events,
                            compressed_buffer: Some(buf),
                            content_encoding,
                            zstd_decoder,
                        },
                    );
                    None
                }
            }
            mut other => {
                let mut prefix_done = false;
                // Not in RequestBodyPending / compressed-SSE state. On any
                // uncompressed SseActive stream, buffer RawData bytes as a
                // continuation of the last SSE event: a TLS record can split
                // an event (an oversized `response.completed` carrying the
                // full prompt + tools, but equally any provider's event) and
                // the parser keeps no cross-read remainder, so dropping the
                // fragment would silently corrupt the reconstructed content
                // and any usage it carries.
                if let ConnectionState::SseActive {
                    compressed_buffer: None,
                    sse_events,
                    ..
                } = &mut other
                {
                    const MAX_CONTINUATION_BYTES: usize = 1 << 20; // 1 MiB cap
                    let data = &ssl_event.buf[..ssl_event.buf_size() as usize];
                    let buf = self
                        .sse_continuation_buffers
                        .get_or_insert_mut(connection_id, Vec::new);
                    let read_state = self
                        .sse_read_state
                        .get_or_insert_mut(connection_id, SseReadState::default);
                    read_state.last_chunk_start = buf.len();
                    let remaining = MAX_CONTINUATION_BYTES.saturating_sub(buf.len());
                    let take = data.len().min(remaining);
                    if take > 0 {
                        buf.extend_from_slice(&data[..take]);
                    }
                    prefix_done = repair_prefix(buf, sse_events, ssl_event, read_state);
                }
                if prefix_done {
                    if let ConnectionState::SseActive {
                        request,
                        response_headers,
                        sse_events,
                        ..
                    } = other
                    {
                        return Some(self.finish_sse(
                            connection_id,
                            request,
                            response_headers,
                            sse_events,
                        ));
                    }
                }
                self.insert(connection_id, other);
                None
            }
        }
    }

    /// Process SSE Event (from SSE Parser)
    /// Only valid when connection is in SseActive state
    pub fn process_sse_event(
        &mut self,
        connection_id: &ConnectionId,
        sse_event: ParsedSseEvent,
    ) -> Option<AggregatedResult> {
        let result = self.process_sse_event_inner(connection_id, sse_event);
        self.record_completed(result.as_ref());
        result
    }

    fn process_sse_event_inner(
        &mut self,
        connection_id: &ConnectionId,
        mut sse_event: ParsedSseEvent,
    ) -> Option<AggregatedResult> {
        if self.ignores_legacy_sse(connection_id, sse_event.source_event().rw)
            || matches!(
                self.connections.peek(connection_id),
                Some(ConnectionState::RequestHeadersPending { .. })
            )
        {
            return None;
        }
        let state = self.connections.pop(connection_id)?;

        match state {
            ConnectionState::SseActive {
                request,
                response_headers,
                mut sse_events,
                compressed_buffer,
                content_encoding,
                zstd_decoder,
            } => {
                // Compressed streams are decoded at completion, not live. A done
                // marker (e.g. a standalone "0\r\n\r\n" chunk terminator surfaced
                // as a DONE event) finalizes the buffered stream.
                if let Some(buf) = compressed_buffer {
                    if sse_event.is_done() {
                        return Some(Self::finish_compressed_sse(
                            *connection_id,
                            request,
                            response_headers,
                            content_encoding,
                            buf,
                            zstd_decoder,
                            sse_event.source_event(),
                        ));
                    }
                    self.insert(
                        *connection_id,
                        ConnectionState::SseActive {
                            request,
                            response_headers,
                            sse_events,
                            compressed_buffer: Some(buf),
                            content_encoding,
                            zstd_decoder,
                        },
                    );
                    return None;
                }
                // Check if stream is done before processing
                let is_done = sse_event.is_done();

                log::trace!(
                    "[HttpAggregator] SSE event in SseActive | conn={connection_id:?} | is_done={is_done} | event={:?} | data_len={}",
                    sse_event.event,
                    sse_event.data_len(),
                );

                // Append the underlying SSL chunk bytes to the continuation
                // buffer so that split or oversized events (whose first chunk
                // arrives here with truncated data) can still be reconstructed
                // by downstream extractors. This runs for every uncompressed
                // SSE stream: a TLS record boundary can fall inside an event
                // for any provider, and the parser keeps no cross-read
                // remainder, so a dropped fragment would silently corrupt the
                // reconstructed content (and any usage it carries). Dedup by
                // source_event pointer so a single SSL_read producing multiple
                // SSE events contributes only once — EXCEPT for the done
                // event, which we always append because its source chunk
                // carries usage data that must not be lost to dedup.
                const MAX_CONTINUATION_BYTES: usize = 1 << 20; // 1 MiB cap
                let src = sse_event.capture_event();
                let src_ptr = src as *const _ as usize;
                let src_buf_len = src.buf_size() as usize;
                let read_state = self
                    .sse_read_state
                    .get_or_insert_mut(*connection_id, SseReadState::default);
                let last_ptr = read_state.last_source_ptr;
                let should_append = is_done
                    || (last_ptr != Some(src_ptr)
                        && src_buf_len > 0
                        && src_buf_len <= src.buf.len());
                if should_append && src_buf_len > 0 && src_buf_len <= src.buf.len() {
                    let buf = self
                        .sse_continuation_buffers
                        .get_or_insert_mut(*connection_id, Vec::new);
                    read_state.last_chunk_start = buf.len();
                    let remaining = MAX_CONTINUATION_BYTES.saturating_sub(buf.len());
                    let take = src_buf_len.min(remaining);
                    if take > 0 {
                        buf.extend_from_slice(&src.buf[..take]);
                    }
                    read_state.last_source_ptr = Some(src_ptr);
                }

                let prefix_source = (!read_state.bom_checked).then(|| sse_event.clone());
                sse_event.release_capture_source();
                sse_events.push(sse_event);
                let recovered_done = prefix_source.is_some_and(|source| {
                    self.sse_continuation_buffers
                        .peek(connection_id)
                        .is_some_and(|prefix| {
                            repair_prefix(
                                prefix,
                                &mut sse_events,
                                source.source_event(),
                                read_state,
                            )
                        })
                });

                if is_done || recovered_done {
                    log::trace!(
                        "[HttpAggregator] State transition: SseActive -> Complete | conn={connection_id:?}",
                    );
                    Some(self.finish_sse(*connection_id, request, response_headers, sse_events))
                } else {
                    // Continue SSE active state (uncompressed: parsed live)
                    self.insert(
                        *connection_id,
                        ConnectionState::SseActive {
                            request,
                            response_headers,
                            sse_events,
                            compressed_buffer: None,
                            content_encoding,
                            zstd_decoder: None,
                        },
                    );

                    None
                }
            }
            _ => {
                log::trace!(
                    "[HttpAggregator] SSE event in unexpected state | conn={connection_id:?}"
                );
                // Not in SSE active state, restore state
                self.insert(*connection_id, state);
                None
            }
        }
    }

    /// Get active connection count
    pub fn active_connections(&self) -> usize {
        self.connections.len()
    }

    /// Check if connection has pending request
    pub fn has_pending_request(&self, connection_id: &ConnectionId) -> bool {
        matches!(
            self.connections.peek(connection_id),
            Some(ConnectionState::RequestPending { .. })
        )
    }

    /// Check if connection is SSE active
    pub fn is_sse_active(&self, connection_id: &ConnectionId) -> bool {
        matches!(
            self.connections.peek(connection_id),
            Some(ConnectionState::SseActive { .. })
        )
    }

    /// Check if there are any pending connections
    pub fn has_pending(&self) -> bool {
        !self.connections.is_empty()
    }

    /// Clear all connections
    pub fn clear(&mut self) {
        self.connections.clear();
        self.sse_continuation_buffers.clear();
        self.sse_read_state.clear();
        self.sse_streams.clear();
        self.sse_errors.clear();
        self.retired_sse.clear();
        self.recently_completed.clear();
        self.request_chunks.clear();
        self.last_activity.clear();
        self.idle_snapshotted.clear();
        self.ready.clear();
        self.retained.clear();
        self.retained_metrics = ConnectionMetrics::default();
    }

    /// Complete a live-tracked pid's partially-assembled responses (#7553).
    ///
    /// Called when the owning process exits cleanly: an application that
    /// never reads its declared response body (or whose body bytes were
    /// never captured) leaves the connection `ResponsePending` forever; on
    /// a clean exit the pair is completed from whatever bytes arrived so
    /// the call lands as a usable `complete` row instead of degrading into
    /// a pending row that the stale scan later flips to `interrupted`.
    /// Crashed processes keep the interrupted-evidence drain path. Entries
    /// whose header block is unusable stay on the request-evidence path.
    pub(crate) fn complete_pid_partial_responses(&mut self, pid: u32) -> Vec<AggregatedResult> {
        let keys: Vec<ConnectionId> = self
            .connections
            .iter()
            .filter(|(k, _)| k.pid == pid)
            .map(|(k, _)| *k)
            .collect();

        let mut completed = Vec::new();
        for key in keys {
            let Some(state) = self.connections.pop(&key) else {
                continue;
            };
            let ConnectionState::ResponsePending { request, assembly } = state else {
                // Not a partially-assembled response (in-flight request,
                // active SSE stream, …): keep it so the exit drain below can
                // persist it as pending/interrupted evidence. Dropping it
                // here would silently discard that evidence (#7716 review).
                self.connections.put(key, state);
                continue;
            };
            let mut assembly = assembly;
            if let Some((response, end_timestamp_ns)) =
                assembly.finish_partial(self.max_body_bytes, self.max_headers)
            {
                let mut request = request;
                if let Some(body_buffer) = assembly.take_pending_body()
                    && let Some(req) = request.as_mut()
                {
                    req.set_reassembled_body(body_buffer);
                }
                // Side tables are only dropped once the connection is known
                // completed; a put-back arm (unusable headers) must keep them
                // so the evidence path stays intact (#7716 review).
                self.cleanup_completed(&key);
                log::debug!(
                    "[HttpAggregator] completed partial response on clean exit: \
                     pid={} ssl_ptr={:#x}",
                    key.pid,
                    key.ssl_ptr,
                );
                let mut aggregated = AggregatedResponse::from_parsed(response);
                aggregated.completion_timestamp_ns = Some(end_timestamp_ns);
                completed.push(match request {
                    Some(request) => AggregatedResult::HttpComplete(HttpPair {
                        connection_id: key,
                        request,
                        response: aggregated,
                    }),
                    None => AggregatedResult::ResponseOnly {
                        connection_id: key,
                        response: aggregated,
                    },
                });
            } else {
                // Unusable headers: keep the entry (with its side tables) on
                // the request-evidence path (crash/exit persistence).
                self.connections
                    .put(key, ConnectionState::ResponsePending { request, assembly });
                self.refresh_retained(&key);
            }
        }
        completed
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::rc::Rc;

    fn create_mock_ssl_event(pid: u32, ssl_ptr: u64) -> Rc<SslEvent> {
        Rc::new(SslEvent {
            source: 0,
            timestamp_ns: 1000,
            delta_ns: 0,
            pid,
            tid: 1,
            uid: 0,
            len: 0,
            rw: 0,
            comm: String::new(),
            buf: Vec::new(),
            is_handshake: false,
            ssl_ptr,
        })
    }

    #[test]
    fn test_connection_id() {
        let id = ConnectionId {
            pid: 1234,
            ssl_ptr: 0x1000,
        };
        assert_eq!(id.pid, 1234);
        assert_eq!(id.ssl_ptr, 0x1000);
    }

    #[test]
    fn test_process_request_response_pair() {
        let mut aggregator = HttpConnectionAggregator::new();
        let event = create_mock_ssl_event(1234, 0x1000);

        // Process request
        let request = ParsedRequest {
            method: "GET".to_string(),
            path: "/api/test".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: event.clone(),
            reassembled_body: None,
        };
        aggregator.process_request(request);

        assert!(aggregator.has_pending_request(&ConnectionId {
            pid: 1234,
            ssl_ptr: 0x1000
        }));

        // Process response
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers: HashMap::from([("content-length".into(), "0".into())]),
            body_offset: 0,
            body_len: 0,
            source_event: event,
        };

        let result = aggregator.process_response(response);
        assert!(result.is_some());

        if let Some(AggregatedResult::HttpComplete(pair)) = result {
            assert_eq!(pair.request.method, "GET");
            assert_eq!(pair.response.status_code(), 200);
            assert!(pair.response.sse_events.is_empty());
        } else {
            panic!("Expected HttpComplete result");
        }
    }

    /// `AgentsightConfig::max_headers` must also govern the aggregator's
    /// byte-assembly re-parse: a response that arrives as raw bytes on a
    /// pending-request connection is parsed by `PendingResponse::parsed_headers`,
    /// which used to hard-code `HttpParser::new()` (the default 64 cap). A
    /// raised cap must let a wide-header response complete its pair instead of
    /// being discarded as "invalid response headers".
    #[test]
    fn byte_assembled_response_honours_configured_max_headers() {
        fn wide_response_bytes(count: usize) -> Vec<u8> {
            let mut data = String::from("HTTP/1.1 200 OK\r\ncontent-length: 0\r\n");
            for i in 0..count {
                data.push_str(&format!("X-Header-{i}: v{i}\r\n"));
            }
            data.push_str("\r\n");
            data.into_bytes()
        }

        fn pending_request(aggregator: &mut HttpConnectionAggregator, rw: i32) {
            let event = Rc::new(SslEvent {
                rw,
                len: 42,
                buf: b"GET /api/test HTTP/1.1\r\n\r\n".to_vec(),
                ..(*create_mock_ssl_event(4321, 0x2000)).clone()
            });
            aggregator.process_request(ParsedRequest {
                method: "GET".to_string(),
                path: "/api/test".to_string(),
                version: 11,
                headers: HashMap::new(),
                body_offset: 0,
                body_len: 0,
                source_event: event,
                reassembled_body: None,
            });
        }

        // 100 headers exceed the default cap of 64.
        let wide_buf = wide_response_bytes(100);
        let read_event = SslEvent {
            rw: 0,
            len: wide_buf.len() as u32,
            buf: wide_buf,
            ..(*create_mock_ssl_event(4321, 0x2000)).clone()
        };

        // Default cap: the byte-assembly re-parse rejects the wide header
        // block, so the pair never completes.
        let mut default_cap = HttpConnectionAggregator::new();
        assert_eq!(default_cap.max_headers(), 64);
        pending_request(&mut default_cap, 1);
        assert!(
            default_cap.process_raw_body_data(&read_event).is_none(),
            "the default 64 cap must reject a 100-header response"
        );

        // A raised cap lets the same bytes complete the request/response pair.
        let mut raised = HttpConnectionAggregator::new();
        raised.set_max_headers(128);
        assert_eq!(raised.max_headers(), 128);
        pending_request(&mut raised, 1);
        match raised.process_raw_body_data(&read_event) {
            Some(AggregatedResult::HttpComplete(pair)) => {
                assert_eq!(pair.request.method, "GET");
                assert_eq!(pair.response.status_code(), 200);
                assert_eq!(
                    pair.response.parsed.headers.len(),
                    101,
                    "content-length plus 100 wide headers must be retained"
                );
                assert_eq!(
                    pair.response
                        .parsed
                        .headers
                        .get("x-header-99")
                        .map(String::as_str),
                    Some("v99")
                );
            }
            other => panic!("expected HttpComplete, got {other:?}"),
        }
    }

    #[test]
    fn test_sse_detection() {
        let mut aggregator = HttpConnectionAggregator::new();
        let event = create_mock_ssl_event(1234, 0x1000);

        // Process request
        let request = ParsedRequest {
            method: "GET".to_string(),
            path: "/stream".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: event.clone(),
            reassembled_body: None,
        };
        aggregator.process_request(request);

        // Process SSE response
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());

        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: event,
        };

        let result = aggregator.process_response(response);

        // SSE response should not return result immediately, but should activate SSE state
        assert!(result.is_none());
        assert!(aggregator.is_sse_active(&ConnectionId {
            pid: 1234,
            ssl_ptr: 0x1000
        }));
    }

    fn create_mock_ssl_event_with_buf(
        pid: u32,
        ssl_ptr: u64,
        buf: Vec<u8>,
        rw: i32,
    ) -> Rc<SslEvent> {
        Rc::new(SslEvent {
            source: 0,
            timestamp_ns: 1000,
            delta_ns: 0,
            pid,
            tid: 1,
            uid: 0,
            len: buf.len() as u32,
            rw,
            comm: String::new(),
            buf,
            is_handshake: false,
            ssl_ptr,
        })
    }

    #[test]
    fn test_request_body_aggregation_content_length() {
        let mut aggregator = HttpConnectionAggregator::new();

        // Simulate a request with Content-Length: 20 but only 5 bytes in first event
        let headers_and_partial_body = b"POST /api HTTP/1.1\r\nContent-Length: 20\r\n\r\nhello";
        let event1 =
            create_mock_ssl_event_with_buf(1234, 0x2000, headers_and_partial_body.to_vec(), 1);

        // Parse as request (simulating what HttpParser would produce)
        let header_end = headers_and_partial_body
            .windows(4)
            .position(|w| w == b"\r\n\r\n")
            .unwrap()
            + 4;
        let body_len = headers_and_partial_body.len() - header_end;

        let mut headers = HashMap::new();
        headers.insert("content-length".to_string(), "20".to_string());

        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/api".to_string(),
            version: 1,
            headers,
            body_offset: header_end,
            body_len,
            source_event: event1,
            reassembled_body: None,
        };

        // Process request - should enter RequestBodyPending since body_len(5) < content_length(20)
        aggregator.process_request(request);
        let conn_id = ConnectionId {
            pid: 1234,
            ssl_ptr: 0x2000,
        };
        assert!(!aggregator.has_pending_request(&conn_id));

        // Send continuation data (10 bytes)
        let continuation1 = SslEvent {
            source: 0,
            timestamp_ns: 2000,
            delta_ns: 0,
            pid: 1234,
            tid: 1,
            uid: 0,
            len: 10,
            rw: 1,
            comm: String::new(),
            buf: b" world fir".to_vec(),
            is_handshake: false,
            ssl_ptr: 0x2000,
        };
        let result = aggregator.process_raw_body_data(&continuation1);
        assert!(result.is_none()); // Still incomplete (15 < 20)

        // Send final continuation (5 bytes, total = 5 + 10 + 5 = 20)
        let continuation2 = SslEvent {
            source: 0,
            timestamp_ns: 3000,
            delta_ns: 0,
            pid: 1234,
            tid: 1,
            uid: 0,
            len: 5,
            rw: 1,
            comm: String::new(),
            buf: b"st!!!".to_vec(),
            is_handshake: false,
            ssl_ptr: 0x2000,
        };
        let result = aggregator.process_raw_body_data(&continuation2);
        assert!(result.is_none()); // Transitioned to RequestPending

        // Now the request should be in RequestPending with full body
        assert!(aggregator.has_pending_request(&conn_id));

        // Sending a response should complete the pair
        let resp_event = create_mock_ssl_event_with_buf(
            1234,
            0x2000,
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK".to_vec(),
            0,
        );
        let response = ParsedResponse {
            version: 1,
            status_code: 200,
            reason: "OK".to_string(),
            headers: HashMap::from([("content-length".into(), "2".into())]),
            body_offset: 38,
            body_len: 2,
            source_event: resp_event,
        };

        let result = aggregator.process_response(response);
        assert!(result.is_some());
        if let Some(AggregatedResult::HttpComplete(pair)) = result {
            assert_eq!(pair.request.method, "POST");
            // Verify the reassembled body
            let body = pair.request.body();
            assert_eq!(body, b"hello world first!!!");
            assert_eq!(body.len(), 20);
        } else {
            panic!("Expected HttpComplete result");
        }
    }

    #[test]
    fn test_request_body_aggregation_response_completion() {
        let mut aggregator = HttpConnectionAggregator::new();

        // Request with Content-Length but body will be completed by response arrival
        let headers_and_partial = b"POST /chat HTTP/1.1\r\nContent-Length: 100\r\n\r\npartial";
        let event = create_mock_ssl_event_with_buf(5678, 0x3000, headers_and_partial.to_vec(), 1);

        let header_end = headers_and_partial
            .windows(4)
            .position(|w| w == b"\r\n\r\n")
            .unwrap()
            + 4;
        let body_len = headers_and_partial.len() - header_end;

        let mut headers = HashMap::new();
        headers.insert("content-length".to_string(), "100".to_string());

        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/chat".to_string(),
            version: 1,
            headers,
            body_offset: header_end,
            body_len,
            source_event: event,
            reassembled_body: None,
        };

        aggregator.process_request(request);

        // Send some continuation
        let cont = SslEvent {
            source: 0,
            timestamp_ns: 2000,
            delta_ns: 0,
            pid: 5678,
            tid: 1,
            uid: 0,
            len: 10,
            rw: 1,
            comm: String::new(),
            buf: b"_more_data".to_vec(),
            is_handshake: false,
            ssl_ptr: 0x3000,
        };
        aggregator.process_raw_body_data(&cont);

        // Response arrives before Content-Length is satisfied → force-complete
        let resp_event = create_mock_ssl_event_with_buf(
            5678,
            0x3000,
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}".to_vec(),
            0,
        );
        let response = ParsedResponse {
            version: 1,
            status_code: 200,
            reason: "OK".to_string(),
            headers: HashMap::from([("content-length".into(), "2".into())]),
            body_offset: 38,
            body_len: 2,
            source_event: resp_event,
        };

        let result = aggregator.process_response(response);
        assert!(result.is_some());
        if let Some(AggregatedResult::HttpComplete(pair)) = result {
            // Body should be truncated to content_length (100) but we only have 17 bytes
            // Since total buffer (17) < content_length (100), truncate does nothing
            let body = pair.request.body();
            assert_eq!(body, b"partial_more_data");
            // `body_len` describes the same body the reassembly installed; a
            // zero here makes every `body_len`-gated reader skip the prompt.
            assert_eq!(pair.request.body_len, body.len());
        } else {
            panic!("Expected HttpComplete result");
        }
    }

    #[test]
    fn test_expect_continue_interim_response_keeps_pending_body() {
        let mut aggregator = HttpConnectionAggregator::new();
        let pid = 4321;
        let ssl_ptr = 0xC000;
        let body = br#"{"model":"gpt-4","messages":[{"role":"user","content":"hello"}]}"#;

        // `Expect: 100-continue` client: headers first, body withheld until the
        // interim response. body_len=0 keeps the connection in RequestBodyPending.
        let headers = format!(
            "POST /v1/chat/completions HTTP/1.1\r\nHost: api.openai.com\r\nContent-Type: application/json\r\nExpect: 100-continue\r\nContent-Length: {}\r\n\r\n",
            body.len()
        );
        let header_end = headers.len();
        let request_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, headers.into_bytes(), 1);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            version: 11,
            headers: HashMap::from([
                ("content-length".to_string(), body.len().to_string()),
                ("expect".to_string(), "100-continue".to_string()),
            ]),
            body_offset: header_end,
            body_len: 0,
            source_event: request_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);
        assert!(matches!(
            aggregator.connections.peek(&ConnectionId { pid, ssl_ptr }),
            Some(ConnectionState::RequestBodyPending { .. })
        ));

        // Interim response routed by content state (not the stateless parser),
        // as happens when it is split or coalesced with following bytes.
        let interim = create_mock_ssl_event_with_buf(
            pid,
            ssl_ptr,
            b"HTTP/1.1 100 Continue\r\n\r\n".to_vec(),
            0,
        );
        assert!(aggregator.process_raw_body_data(&interim).is_none());

        // The body withheld by the client follows the interim response.
        let body_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, body.to_vec(), 1);
        assert!(aggregator.process_raw_body_data(&body_event).is_none());

        // The final response must complete the pair with the captured prompt.
        let response_event = create_mock_ssl_event_with_buf(
            pid,
            ssl_ptr,
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}".to_vec(),
            0,
        );
        let result = aggregator.process_raw_body_data(&response_event);
        let Some(AggregatedResult::HttpComplete(pair)) = result else {
            panic!("expected HttpComplete, got {result:?}");
        };
        assert_eq!(pair.request.body(), body);
    }

    #[test]
    fn test_split_100_continue_preserves_request_body_pending() {
        let mut aggregator = HttpConnectionAggregator::new();
        let pid = 4322;
        let ssl_ptr = 0xC001;
        let body = br#"{"model":"gpt-4","messages":[{"role":"user","content":"split-100"}]}"#;

        let headers = format!(
            "POST /v1/chat/completions HTTP/1.1\r\nHost: api.openai.com\r\nContent-Type: application/json\r\nExpect: 100-continue\r\nContent-Length: {}\r\n\r\n",
            body.len()
        );
        let header_end = headers.len();
        let request_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, headers.into_bytes(), 1);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            version: 11,
            headers: HashMap::from([
                ("content-length".to_string(), body.len().to_string()),
                ("expect".to_string(), "100-continue".to_string()),
            ]),
            body_offset: header_end,
            body_len: 0,
            source_event: request_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        // Interim `100 Continue` split across two SSL_read events.
        let interim_part1 =
            create_mock_ssl_event_with_buf(pid, ssl_ptr, b"HTTP/1.1 100 ".to_vec(), 0);
        assert!(aggregator.process_raw_body_data(&interim_part1).is_none());

        let interim_part2 =
            create_mock_ssl_event_with_buf(pid, ssl_ptr, b"Continue\r\n\r\n".to_vec(), 0);
        assert!(aggregator.process_raw_body_data(&interim_part2).is_none());
        assert!(
            matches!(
                aggregator.connections.peek(&ConnectionId { pid, ssl_ptr }),
                Some(ConnectionState::RequestBodyPending { .. })
            ),
            "completed interim 100 Continue must restore RequestBodyPending"
        );

        // Client now sends the withheld request body.
        let body_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, body.to_vec(), 1);
        assert!(aggregator.process_raw_body_data(&body_event).is_none());

        // Final response arrives and must complete with the full request body.
        let response_event = create_mock_ssl_event_with_buf(
            pid,
            ssl_ptr,
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}".to_vec(),
            0,
        );
        let result = aggregator.process_raw_body_data(&response_event);
        let Some(AggregatedResult::HttpComplete(pair)) = result else {
            panic!("expected HttpComplete, got {result:?}");
        };
        assert_eq!(pair.request.body(), body);
    }

    #[test]
    fn test_split_final_response_during_request_body_pending_keeps_partial_body() {
        let mut aggregator = HttpConnectionAggregator::new();
        let pid = 4323;
        let ssl_ptr = 0xC002;
        let partial_body = br#"{"model":"gpt-4""#;

        let headers = "POST /v1/chat/completions HTTP/1.1\r\nHost: api.openai.com\r\nContent-Type: application/json\r\nContent-Length: 64\r\n\r\n";
        let mut first = headers.as_bytes().to_vec();
        first.extend_from_slice(partial_body);
        let request_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, first, 1);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            version: 11,
            headers: HashMap::from([("content-length".to_string(), "64".to_string())]),
            body_offset: headers.len(),
            body_len: partial_body.len(),
            source_event: request_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        let part1 = create_mock_ssl_event_with_buf(pid, ssl_ptr, b"HTTP/1.1 400 ".to_vec(), 0);
        assert!(aggregator.process_raw_body_data(&part1).is_none());

        let part2 = create_mock_ssl_event_with_buf(
            pid,
            ssl_ptr,
            b"Bad Request\r\nContent-Length: 2\r\n\r\n{}".to_vec(),
            0,
        );
        let result = aggregator.process_raw_body_data(&part2);
        let Some(AggregatedResult::HttpComplete(pair)) = result else {
            panic!("expected HttpComplete, got {result:?}");
        };
        assert_eq!(pair.request.body(), partial_body);
        assert_eq!(pair.response.parsed.status_code, 400);
    }

    #[test]
    fn test_request_body_single_event_no_aggregation() {
        let mut aggregator = HttpConnectionAggregator::new();

        // Request where body fits in single event (body_len >= content_length)
        let full_request = b"POST /api HTTP/1.1\r\nContent-Length: 5\r\n\r\nhello";
        let event = create_mock_ssl_event_with_buf(1234, 0x4000, full_request.to_vec(), 1);

        let header_end = full_request
            .windows(4)
            .position(|w| w == b"\r\n\r\n")
            .unwrap()
            + 4;
        let body_len = full_request.len() - header_end;

        let mut headers = HashMap::new();
        headers.insert("content-length".to_string(), "5".to_string());

        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/api".to_string(),
            version: 1,
            headers,
            body_offset: header_end,
            body_len,
            source_event: event,
            reassembled_body: None,
        };

        // Should go directly to RequestPending (no aggregation needed)
        aggregator.process_request(request);
        let conn_id = ConnectionId {
            pid: 1234,
            ssl_ptr: 0x4000,
        };
        assert!(aggregator.has_pending_request(&conn_id));
    }

    /// A single TLS read can carry the declared body and the next pipelined
    /// request. The surplus bytes must not become part of the body: JSON
    /// parsing rejects trailing data, so the request view (model, messages,
    /// tools) disappeared while the split-read path kept it.
    #[test]
    fn test_request_body_truncated_to_content_length_in_one_read() {
        let mut aggregator = HttpConnectionAggregator::new();

        let full_request = b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}GET /next HTTP/1.1\r\nHost: x\r\n\r\n";
        let event = create_mock_ssl_event_with_buf(1234, 0x4100, full_request.to_vec(), 1);
        let header_end = full_request
            .windows(4)
            .position(|w| w == b"\r\n\r\n")
            .unwrap()
            + 4;

        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            version: 1,
            headers: HashMap::from([("content-length".to_string(), "2".to_string())]),
            body_offset: header_end,
            body_len: full_request.len() - header_end,
            source_event: event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        let conn_id = ConnectionId {
            pid: 1234,
            ssl_ptr: 0x4100,
        };
        assert!(aggregator.has_pending_request(&conn_id));

        let resp_event = create_mock_ssl_event_with_buf(
            1234,
            0x4100,
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK".to_vec(),
            0,
        );
        let response = ParsedResponse {
            version: 1,
            status_code: 200,
            reason: "OK".to_string(),
            headers: HashMap::from([("content-length".into(), "2".into())]),
            body_offset: 38,
            body_len: 2,
            source_event: resp_event,
        };

        match aggregator.process_response(response) {
            Some(AggregatedResult::HttpComplete(pair)) => {
                assert_eq!(pair.request.body(), b"{}");
                assert_eq!(pair.request.body_len, 2);
                // The consumer that used to fail on the surplus bytes: a
                // body with a trailing pipelined request is not valid JSON.
                assert_eq!(
                    pair.request.json_body(),
                    Some(serde_json::json!({})),
                    "the request view must parse after truncation"
                );
            }
            other => panic!("expected a completed exchange, got {other:?}"),
        }
    }

    #[test]
    fn test_raw_data_ignored_when_no_pending() {
        let mut aggregator = HttpConnectionAggregator::new();

        // Send raw data for a connection that has no pending body
        let raw = SslEvent {
            source: 0,
            timestamp_ns: 1000,
            delta_ns: 0,
            pid: 9999,
            tid: 1,
            uid: 0,
            len: 5,
            rw: 1,
            comm: String::new(),
            buf: b"hello".to_vec(),
            is_handshake: false,
            ssl_ptr: 0x5000,
        };
        let result = aggregator.process_raw_body_data(&raw);
        assert!(result.is_none());
        assert_eq!(aggregator.active_connections(), 0);
    }

    #[test]
    fn test_request_body_pending_with_sse_response() {
        let mut aggregator = HttpConnectionAggregator::new();

        // Request with incomplete body
        let partial = b"POST /stream HTTP/1.1\r\nContent-Length: 50\r\n\r\ndata";
        let event = create_mock_ssl_event_with_buf(1234, 0x6000, partial.to_vec(), 1);

        let header_end = partial.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4;
        let body_len = partial.len() - header_end;

        let mut headers = HashMap::new();
        headers.insert("content-length".to_string(), "50".to_string());

        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/stream".to_string(),
            version: 1,
            headers,
            body_offset: header_end,
            body_len,
            source_event: event,
            reassembled_body: None,
        };

        aggregator.process_request(request);

        // SSE response arrives → should force-complete body and enter SseActive
        let resp_event = create_mock_ssl_event_with_buf(
            1234,
            0x6000,
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n".to_vec(),
            0,
        );
        let mut resp_headers = HashMap::new();
        resp_headers.insert("content-type".to_string(), "text/event-stream".to_string());

        let response = ParsedResponse {
            version: 1,
            status_code: 200,
            reason: "OK".to_string(),
            headers: resp_headers,
            body_offset: 0,
            body_len: 0,
            source_event: resp_event,
        };

        let result = aggregator.process_response(response);
        // SSE response should not return immediately, should enter SseActive
        assert!(result.is_none());
        let conn_id = ConnectionId {
            pid: 1234,
            ssl_ptr: 0x6000,
        };
        assert!(aggregator.is_sse_active(&conn_id));
    }

    #[test]
    fn test_sse_first_chunk_in_initial_response_body_is_preserved() {
        let mut aggregator = HttpConnectionAggregator::new();

        let req_event = create_mock_ssl_event_with_buf(
            4321,
            0x7000,
            b"POST /stream HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}".to_vec(),
            1,
        );
        let mut req_headers = HashMap::new();
        req_headers.insert("content-length".to_string(), "2".to_string());
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/stream".to_string(),
            version: 1,
            headers: req_headers,
            body_offset: 43,
            body_len: 2,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        let resp_buf = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\ndata: {\"choices\":[{\"delta\":{\"content\":\"3\"}}]}\n\n".to_vec();
        let resp_event = create_mock_ssl_event_with_buf(4321, 0x7000, resp_buf.clone(), 0);
        let response = ParsedResponse {
            version: 1,
            status_code: 200,
            reason: "OK".to_string(),
            headers: {
                let mut h = HashMap::new();
                h.insert("content-type".to_string(), "text/event-stream".to_string());
                h
            },
            body_offset: resp_buf.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4,
            body_len: resp_buf.len()
                - (resp_buf.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4),
            source_event: resp_event,
        };

        let result = aggregator.process_response(response);
        assert!(result.is_none());

        let done_event =
            create_mock_ssl_event_with_buf(4321, 0x7000, b"data: [DONE]\n\n".to_vec(), 0);
        let done = ParsedSseEvent::new(None, None, None, 6, 6, done_event);
        let conn_id = ConnectionId {
            pid: 4321,
            ssl_ptr: 0x7000,
        };
        let result = aggregator.process_sse_event(&conn_id, done);
        let pair = match result {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete, got {other:?}"),
        };

        assert_eq!(pair.response.sse_event_count(), 2);
        let chunks = pair.response.json_body();
        assert_eq!(chunks.len(), 1);
        assert_eq!(
            chunks[0]["choices"][0]["delta"]["content"].as_str(),
            Some("3")
        );
        assert!(pair.response.parsed.body_str().is_empty());
    }

    #[test]
    fn test_sse_done_in_initial_response_body_completes_immediately() {
        // Headers and the whole short stream — a content delta plus the
        // terminator — can arrive in a single SSL read. Terminator detection
        // only exists in `process_sse_event`, so without an initial-body check
        // the completed call sits in SseActive until the idle drain records it
        // as interrupted (or it is lost when the connection is reused).
        let mut aggregator = HttpConnectionAggregator::new();

        let req_event = create_mock_ssl_event_with_buf(
            5555,
            0x7100,
            b"POST /stream HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}".to_vec(),
            1,
        );
        let mut req_headers = HashMap::new();
        req_headers.insert("content-length".to_string(), "2".to_string());
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/stream".to_string(),
            version: 1,
            headers: req_headers,
            body_offset: 43,
            body_len: 2,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        let resp_buf = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\ndata: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\ndata: [DONE]\n\n".to_vec();
        let body_offset = resp_buf.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4;
        let resp_event = create_mock_ssl_event_with_buf(5555, 0x7100, resp_buf.clone(), 0);
        let response = ParsedResponse {
            version: 1,
            status_code: 200,
            reason: "OK".to_string(),
            headers: {
                let mut h = HashMap::new();
                h.insert("content-type".to_string(), "text/event-stream".to_string());
                h
            },
            body_offset,
            body_len: resp_buf.len() - body_offset,
            source_event: resp_event,
        };

        let result = aggregator.process_response(response);
        let pair = match result {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected immediate SseComplete, got {other:?}"),
        };
        assert_eq!(pair.response.sse_event_count(), 2);
        assert_eq!(
            pair.response.json_body()[0]["choices"][0]["delta"]["content"].as_str(),
            Some("hi")
        );
        assert!(!aggregator.has_pending(), "connection must be finalized");
    }

    /// The first read can carry the response headers plus the first half of a
    /// usage-bearing event. The parser drops the torn tail line (no
    /// terminating newline) and no later continuation producer ever sees the
    /// first read's bytes, so the initial body must seed the continuation
    /// buffer: without it the reassembled stream starts mid-JSON and the
    /// usage that straddled the TLS record boundary is unrecoverable.
    #[test]
    fn initial_response_body_seeds_the_sse_continuation_buffer() {
        let mut aggregator = HttpConnectionAggregator::new();

        let req_event = create_mock_ssl_event_with_buf(
            66,
            0x7300,
            b"POST /v1/responses HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}".to_vec(),
            1,
        );
        let mut req_headers = HashMap::new();
        req_headers.insert("content-length".to_string(), "2".to_string());
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/responses".to_string(),
            version: 11,
            headers: req_headers,
            body_offset: 50,
            body_len: 2,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        // Headers plus the beginning of a `data:` line, torn mid-JSON.
        let head = b"event: response.completed\ndata: {\"usage\":{\"input_tokens\":57";
        let mut resp_buf = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n".to_vec();
        resp_buf.extend_from_slice(head);
        let body_offset = resp_buf.len() - head.len();
        let resp_event = create_mock_ssl_event_with_buf(66, 0x7300, resp_buf, 0);
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers: {
                let mut h = HashMap::new();
                h.insert("content-type".to_string(), "text/event-stream".to_string());
                h
            },
            body_offset,
            body_len: head.len(),
            source_event: resp_event,
        };
        assert!(
            aggregator.process_response(response).is_none(),
            "the torn stream must keep buffering in SseActive"
        );

        // The second read completes the usage event, as a raw fragment.
        let tail = b",\"output_tokens\":7}}\n\n";
        let raw = create_mock_ssl_event_with_buf(66, 0x7300, tail.to_vec(), 0);
        assert!(aggregator.process_raw_body_data(&raw).is_none());

        // A later read terminates the stream.
        let done_event =
            create_mock_ssl_event_with_buf(66, 0x7300, b"data: [DONE]\n\n".to_vec(), 0);
        let done = ParsedSseEvent::new(None, None, None, 6, 6, done_event);
        let conn_id = ConnectionId {
            pid: 66,
            ssl_ptr: 0x7300,
        };
        let result = aggregator.process_sse_event(&conn_id, done);
        let pair = match result {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete, got {other:?}"),
        };
        let buf = pair
            .response
            .sse_continuation_bytes
            .expect("continuation buffer should be present");
        let whole = b"data: {\"usage\":{\"input_tokens\":57,\"output_tokens\":7}}";
        assert!(
            buf.windows(whole.len()).any(|w| w == whole),
            "the reassembled buffer must hold the whole usage event, got {:?}",
            String::from_utf8_lossy(&buf)
        );
    }

    /// Control: headers alone (empty body) seed nothing — the continuation
    /// buffer must not materialize for a stream whose first read carried no
    /// body bytes.
    #[test]
    fn empty_initial_body_seeds_no_continuation_buffer() {
        let mut aggregator = HttpConnectionAggregator::new();
        let conn_id = enter_uncompressed_responses_sse_active(&mut aggregator, 67, 0x7400);
        assert!(aggregator.is_sse_active(&conn_id));
        assert!(
            aggregator.sse_continuation_buffers.peek(&conn_id).is_none(),
            "an empty initial body must not create a continuation buffer"
        );
    }

    // ── Compressed SSE tests ────────────────────────────────────────────

    fn make_zstd_chunked_sse() -> (Vec<u8>, Vec<u8>) {
        let sse_plain =
            b"event: message_start\ndata: {\"type\":\"message_start\"}\n\ndata: [DONE]\n\n";
        let compressed = zstd::encode_all(&sse_plain[..], 3).unwrap();
        let mut chunked = Vec::new();
        chunked.extend_from_slice(format!("{:x}\r\n", compressed.len()).as_bytes());
        chunked.extend_from_slice(&compressed);
        chunked.extend_from_slice(b"\r\n0\r\n\r\n");
        (sse_plain.to_vec(), chunked)
    }

    #[test]
    fn test_sse_entry_state_detects_zstd_header() {
        let (_, chunked) = make_zstd_chunked_sse();
        let event = create_mock_ssl_event_with_buf(1, 0x100, chunked.clone(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "zstd".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: chunked.len(),
            source_event: event,
        };
        let (sse_events, buf, enc, _decoder) = HttpConnectionAggregator::sse_entry_state(&response);
        assert!(buf.is_some(), "compressed buffer should be Some for zstd");
        assert!(sse_events.is_empty());
        assert_eq!(enc.as_deref(), Some("zstd"));
    }

    #[test]
    fn test_sse_entry_state_detects_zstd_magic() {
        let plain = b"data: hi\n\n";
        let compressed = zstd::encode_all(&plain[..], 3).unwrap();
        let event = create_mock_ssl_event_with_buf(1, 0x101, compressed.clone(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: compressed.len(),
            source_event: event,
        };
        let (_, buf, _, _) = HttpConnectionAggregator::sse_entry_state(&response);
        assert!(buf.is_some(), "should detect zstd via magic bytes");
    }

    #[test]
    fn test_sse_entry_state_gzip_header_never_builds_zstd_decoder() {
        // Review F2: an explicit non-zstd Content-Encoding must win over the
        // magic sniff even when the payload bytes collide with the zstd magic.
        // Behavior must stay identical to origin/main: buffer-until-complete,
        // no incremental decoder.
        let mut body = vec![0x28, 0xb5, 0x2f, 0xfd]; // zstd magic collision
        body.extend_from_slice(b"rest-of-gzip-payload");
        let event = create_mock_ssl_event_with_buf(1, 0x102, body.clone(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "gzip".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: body.len(),
            source_event: event,
        };
        let (sse_events, buf, enc, decoder) = HttpConnectionAggregator::sse_entry_state(&response);
        assert!(buf.is_some(), "gzip stream must still buffer as compressed");
        assert!(sse_events.is_empty());
        assert_eq!(enc.as_deref(), Some("gzip"));
        assert!(
            decoder.is_none(),
            "gzip header must never enable the zstd incremental decoder"
        );
    }

    #[test]
    fn test_sse_entry_state_uncompressed() {
        let body = b"data: hello\n\n";
        let event = create_mock_ssl_event_with_buf(1, 0x102, body.to_vec(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: body.len(),
            source_event: event,
        };
        let (_, buf, _, _) = HttpConnectionAggregator::sse_entry_state(&response);
        assert!(buf.is_none(), "uncompressed SSE should have no buffer");
    }

    #[test]
    fn test_compressed_sse_request_pending_immediate_finish() {
        let mut aggregator = HttpConnectionAggregator::new();
        let (_, chunked) = make_zstd_chunked_sse();

        let req_event = create_mock_ssl_event(1, 0x200);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        let resp_event = create_mock_ssl_event_with_buf(1, 0x200, chunked.clone(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "zstd".to_string());
        headers.insert("transfer-encoding".to_string(), "chunked".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: chunked.len(),
            source_event: resp_event,
        };

        let result = aggregator.process_response(response);
        match result {
            Some(AggregatedResult::SseComplete(pair)) => {
                assert!(!pair.response.sse_events.is_empty());
            }
            other => panic!("expected SseComplete, got {other:?}"),
        }
    }

    /// Put `aggregator` into a compressed (zstd, chunked) `SseActive` state with
    /// an empty buffer, ready to receive body fragments via
    /// `process_raw_body_data`.
    fn enter_compressed_sse_active(
        aggregator: &mut HttpConnectionAggregator,
        pid: u32,
        ssl_ptr: u64,
    ) {
        let req_event = create_mock_ssl_event(pid, ssl_ptr);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        let resp_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, Vec::new(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "zstd".to_string());
        headers.insert("transfer-encoding".to_string(), "chunked".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: resp_event,
        };
        aggregator.process_response(response);
    }

    fn raw_frag(pid: u32, ssl_ptr: u64, buf: Vec<u8>) -> SslEvent {
        SslEvent {
            source: 0,
            timestamp_ns: 2000,
            delta_ns: 0,
            pid,
            tid: 1,
            uid: 0,
            len: buf.len() as u32,
            rw: 0,
            comm: String::new(),
            buf,
            is_handshake: false,
            ssl_ptr,
        }
    }

    #[test]
    fn compressed_completion_ignores_embedded_terminator() {
        // fix(#973): completion must walk chunk framing, not scan the raw bytes
        // for b"0\r\n\r\n" — that pattern can occur *inside* a compressed payload
        // and finish the stream early, truncating it so the call is silently
        // dropped. Reverting to `windows(5).any` makes this return Some and fail.
        let mut aggregator = HttpConnectionAggregator::new();
        enter_compressed_sse_active(&mut aggregator, 9, 0x900);

        let data = b"AB0\r\n\r\nCD"; // chunk data that itself contains the terminator
        let mut raw = Vec::new();
        raw.extend_from_slice(format!("{:x}\r\n", data.len()).as_bytes());
        raw.extend_from_slice(data);
        raw.extend_from_slice(b"\r\n"); // chunk-data CRLF, but NO zero-size chunk yet
        assert!(
            raw.windows(5).any(|w| w == b"0\r\n\r\n"),
            "precondition: the old naive scan WOULD falsely finish here"
        );

        let result = aggregator.process_raw_body_data(&raw_frag(9, 0x900, raw));
        assert!(
            result.is_none(),
            "embedded terminator must not finish the stream prematurely"
        );
    }

    #[test]
    fn compressed_buffer_cap_finalizes_when_exceeded() {
        // fix(#973): a never-terminating compressed stream must not grow the
        // buffer unboundedly; past MAX_COMPRESSED_SSE_BUFFER it finalizes
        // best-effort. Without the cap this keeps buffering (returns None).
        let mut aggregator = HttpConnectionAggregator::new();
        enter_compressed_sse_active(&mut aggregator, 10, 0xA00);

        let over = vec![b'x'; MAX_COMPRESSED_SSE_BUFFER + 1024]; // over cap, no terminator
        assert!(
            aggregator
                .process_raw_body_data(&raw_frag(10, 0xA00, over))
                .is_none()
        );
        assert!(matches!(
            aggregator.take_ready().as_slice(),
            [AggregatedResult::Abandoned {
                reason: crate::aggregator::RemoveReason::OverBudget,
                ..
            }]
        ));
        assert!(!aggregator.has_pending());
    }

    #[test]
    fn decode_compressed_sse_decodes_chunked_zstd() {
        // The shared decode reused by both the live finalizer and the drain path.
        let (_plain, chunked) = make_zstd_chunked_sse();
        let src = create_mock_ssl_event(11, 0xB00);
        let events = HttpConnectionAggregator::decode_compressed_sse(
            &chunked,
            Some("zstd"),
            true,
            None,
            &src,
        );
        assert!(
            !events.is_empty(),
            "must decode chunked zstd SSE into parsed events"
        );
    }

    #[test]
    fn test_compressed_sse_no_prior_state_emits_response_only() {
        let mut aggregator = HttpConnectionAggregator::new();
        let (_, chunked) = make_zstd_chunked_sse();

        // Captured response evidence survives a missing or evicted request.
        let resp_event = create_mock_ssl_event_with_buf(1, 0x201, chunked.clone(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "zstd".to_string());
        headers.insert("transfer-encoding".to_string(), "chunked".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: chunked.len(),
            source_event: resp_event,
        };

        let result = aggregator.process_response(response);
        let Some(AggregatedResult::ResponseOnly { response, .. }) = result else {
            panic!("unmatched response must be observable");
        };
        assert!(!response.sse_events.is_empty());
        assert!(!aggregator.has_pending());
    }

    #[test]
    fn test_compressed_sse_process_sse_event_done_triggers_finish() {
        let mut aggregator = HttpConnectionAggregator::new();
        let sse_plain = b"data: via-sse-event\n\ndata: [DONE]\n\n";
        let compressed = zstd::encode_all(&sse_plain[..], 3).unwrap();
        let mut chunked = Vec::new();
        chunked.extend_from_slice(format!("{:x}\r\n", compressed.len()).as_bytes());
        chunked.extend_from_slice(&compressed);
        chunked.extend_from_slice(b"\r\n0\r\n\r\n");

        let req_event = create_mock_ssl_event(6, 0x700);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        // Empty-body SSE response → SseActive with compressed buffer
        let resp_event = create_mock_ssl_event_with_buf(6, 0x700, Vec::new(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "zstd".to_string());
        headers.insert("transfer-encoding".to_string(), "chunked".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: resp_event,
        };
        aggregator.process_response(response);

        // Buffer the compressed data via process_raw_body_data (without terminator to stay buffering)
        let partial = SslEvent {
            source: 0,
            timestamp_ns: 2000,
            delta_ns: 0,
            pid: 6,
            tid: 1,
            uid: 0,
            len: chunked.len() as u32,
            rw: 0,
            comm: String::new(),
            buf: chunked.clone(),
            is_handshake: false,
            ssl_ptr: 0x700,
        };
        // This will finish via raw terminator detection
        let result = aggregator.process_raw_body_data(&partial);
        assert!(result.is_some());
    }

    #[test]
    fn test_compressed_sse_non_done_event_keeps_buffering() {
        let mut aggregator = HttpConnectionAggregator::new();

        let req_event = create_mock_ssl_event(7, 0x800);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        let resp_event = create_mock_ssl_event_with_buf(7, 0x800, Vec::new(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "zstd".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: resp_event,
        };
        aggregator.process_response(response);

        // Send a non-DONE SSE event while in compressed mode → should keep buffering
        let conn_id = ConnectionId {
            pid: 7,
            ssl_ptr: 0x800,
        };
        let evt = create_mock_ssl_event_with_buf(7, 0x800, b"data: partial\n\n".to_vec(), 0);
        let non_done = ParsedSseEvent::new(None, None, None, 0, 0, evt);
        let result = aggregator.process_sse_event(&conn_id, non_done);
        assert!(result.is_none(), "non-DONE event should keep buffering");
        assert!(aggregator.is_sse_active(&conn_id));
    }

    #[test]
    fn test_compressed_sse_buffering_then_finish() {
        let mut aggregator = HttpConnectionAggregator::new();
        let sse_plain = b"data: buffered\n\ndata: [DONE]\n\n";
        let compressed = zstd::encode_all(&sse_plain[..], 3).unwrap();
        let mut chunked = Vec::new();
        chunked.extend_from_slice(format!("{:x}\r\n", compressed.len()).as_bytes());
        chunked.extend_from_slice(&compressed);
        chunked.extend_from_slice(b"\r\n0\r\n\r\n");

        let req_event = create_mock_ssl_event(2, 0x300);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        // Response with empty body → enters SseActive with compressed_buffer
        let resp_event = create_mock_ssl_event_with_buf(2, 0x300, Vec::new(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "zstd".to_string());
        headers.insert("transfer-encoding".to_string(), "chunked".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: resp_event,
        };
        let result = aggregator.process_response(response);
        assert!(result.is_none());
        let conn_id = ConnectionId {
            pid: 2,
            ssl_ptr: 0x300,
        };
        assert!(aggregator.is_sse_active(&conn_id));

        // Send first chunk of compressed data (partial, no terminator)
        let mid = chunked.len() / 2;
        let partial = SslEvent {
            source: 0,
            timestamp_ns: 2000,
            delta_ns: 0,
            pid: 2,
            tid: 1,
            uid: 0,
            len: mid as u32,
            rw: 0,
            comm: String::new(),
            buf: chunked[..mid].to_vec(),
            is_handshake: false,
            ssl_ptr: 0x300,
        };
        let result = aggregator.process_raw_body_data(&partial);
        assert!(result.is_none(), "should still be buffering");

        // Send remainder including "0\r\n\r\n" terminator
        let rest = SslEvent {
            source: 0,
            timestamp_ns: 3000,
            delta_ns: 0,
            pid: 2,
            tid: 1,
            uid: 0,
            len: (chunked.len() - mid) as u32,
            rw: 0,
            comm: String::new(),
            buf: chunked[mid..].to_vec(),
            is_handshake: false,
            ssl_ptr: 0x300,
        };
        let result = aggregator.process_raw_body_data(&rest);
        match result {
            Some(AggregatedResult::SseComplete(pair)) => {
                assert!(pair.response.sse_event_count() >= 2);
            }
            other => panic!("expected SseComplete after terminator, got {other:?}"),
        }
    }

    #[test]
    fn test_compressed_sse_end_timestamp_uses_last_data_read() {
        // Every decoded event is synthesized from one `src` SslEvent. Stamping
        // them with the header event's timestamp collapsed end_timestamp_ns()
        // (and therefore HttpRecord.duration_ns / TTFT) to the header
        // round-trip; the read that completes the stream must supply the
        // provenance instead.
        let mut aggregator = HttpConnectionAggregator::new();
        let (_, chunked) = make_zstd_chunked_sse();
        enter_compressed_sse_active(&mut aggregator, 12, 0xC00);

        let mid = chunked.len() / 2;
        let first_ts = 5_000_000;
        let last_ts = 9_000_000;
        let first = SslEvent {
            timestamp_ns: first_ts,
            ..raw_frag(12, 0xC00, chunked[..mid].to_vec())
        };
        assert!(
            aggregator.process_raw_body_data(&first).is_none(),
            "first fragment must keep buffering"
        );

        let last = SslEvent {
            timestamp_ns: last_ts,
            ..raw_frag(12, 0xC00, chunked[mid..].to_vec())
        };
        let pair = match aggregator.process_raw_body_data(&last) {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete after terminator, got {other:?}"),
        };
        assert_eq!(
            pair.response.end_timestamp_ns(),
            last_ts,
            "end timestamp must come from the completing data read, not the header read"
        );
        assert_eq!(pair.response.start_timestamp_ns(), 1000);
    }

    #[test]
    fn test_compressed_sse_done_event_triggers_finish() {
        let mut aggregator = HttpConnectionAggregator::new();
        let sse_plain = b"data: done-event\n\ndata: [DONE]\n\n";
        let compressed = zstd::encode_all(&sse_plain[..], 3).unwrap();
        let mut chunked = Vec::new();
        chunked.extend_from_slice(format!("{:x}\r\n", compressed.len()).as_bytes());
        chunked.extend_from_slice(&compressed);
        chunked.extend_from_slice(b"\r\n0\r\n\r\n");

        let req_event = create_mock_ssl_event(3, 0x400);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        // Empty-body response → SseActive with compressed buffer
        let resp_event = create_mock_ssl_event_with_buf(3, 0x400, Vec::new(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "zstd".to_string());
        headers.insert("transfer-encoding".to_string(), "chunked".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: resp_event,
        };
        aggregator.process_response(response);

        // Buffer the full chunked data via raw
        let raw = SslEvent {
            source: 0,
            timestamp_ns: 2000,
            delta_ns: 0,
            pid: 3,
            tid: 1,
            uid: 0,
            len: chunked.len() as u32,
            rw: 0,
            comm: String::new(),
            buf: chunked.clone(),
            is_handshake: false,
            ssl_ptr: 0x400,
        };
        let result = aggregator.process_raw_body_data(&raw);
        match result {
            Some(AggregatedResult::SseComplete(_)) => {}
            other => panic!("expected SseComplete via raw terminator, got {other:?}"),
        }
    }

    #[test]
    fn test_compressed_sse_body_pending_immediate_finish() {
        let mut aggregator = HttpConnectionAggregator::new();
        let (_, chunked) = make_zstd_chunked_sse();

        // Request with incomplete body
        let partial = b"POST /stream HTTP/1.1\r\nContent-Length: 50\r\n\r\ndata";
        let event = create_mock_ssl_event_with_buf(4, 0x500, partial.to_vec(), 1);
        let header_end = partial.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4;
        let body_len = partial.len() - header_end;
        let mut req_headers = HashMap::new();
        req_headers.insert("content-length".to_string(), "50".to_string());
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/stream".to_string(),
            version: 1,
            headers: req_headers,
            body_offset: header_end,
            body_len,
            source_event: event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        // SSE compressed response arrives, body pending → force-complete + immediate finish
        let resp_event = create_mock_ssl_event_with_buf(4, 0x500, chunked.clone(), 0);
        let mut resp_headers = HashMap::new();
        resp_headers.insert("content-type".to_string(), "text/event-stream".to_string());
        resp_headers.insert("content-encoding".to_string(), "zstd".to_string());
        resp_headers.insert("transfer-encoding".to_string(), "chunked".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers: resp_headers,
            body_offset: 0,
            body_len: chunked.len(),
            source_event: resp_event,
        };

        let result = aggregator.process_response(response);
        match result {
            Some(AggregatedResult::SseComplete(pair)) => {
                assert_eq!(pair.request.method, "POST");
                assert!(!pair.response.sse_events.is_empty());
            }
            other => panic!("expected SseComplete from body-pending, got {other:?}"),
        }
    }

    #[test]
    fn test_finish_compressed_sse_non_chunked() {
        let sse_plain = b"data: no-chunks\n\ndata: [DONE]\n\n";
        let compressed = zstd::encode_all(&sse_plain[..], 3).unwrap();
        let event = create_mock_ssl_event(5, 0x600);
        let completion_event = event.clone();
        let response_headers = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: event,
        };
        let conn_id = ConnectionId {
            pid: 5,
            ssl_ptr: 0x600,
        };
        let result = HttpConnectionAggregator::finish_compressed_sse(
            conn_id,
            None,
            response_headers,
            Some("zstd".to_string()),
            compressed,
            None,
            completion_event.as_ref(),
        );
        match result {
            AggregatedResult::ResponseOnly { response, .. } => {
                assert!(response.sse_event_count() >= 2);
            }
            other => panic!("expected ResponseOnly, got {other:?}"),
        }
    }

    // ── Fragmented zstd streaming tests (issue #2267) ────────────────────

    /// Build a realistic Anthropic SSE stream compressed the way a streaming
    /// gateway does: ONE zstd frame, flushed per event so the client can
    /// decode incrementally, and never finished while the response is open.
    /// Returns `(plain, compressed)` where `compressed` has no frame epilogue.
    fn make_streaming_zstd_sse() -> (Vec<u8>, Vec<u8>) {
        use std::io::Write;
        let events: [&[u8]; 3] = [
            b"event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_01ABC\",\"model\":\"claude-sonnet-4\",\"usage\":{\"input_tokens\":25,\"output_tokens\":1}}}\n\n",
            b"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"Hello\"}}\n\n",
            b"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":42}}\n\n",
        ];
        let mut plain = Vec::new();
        let mut encoder = zstd::stream::write::Encoder::new(Vec::new(), 3).unwrap();
        for ev in events {
            plain.extend_from_slice(ev);
            encoder.write_all(ev).unwrap();
            // Per-event flush ends the current block and emits it, exactly
            // like a live gateway; the frame itself stays open.
            encoder.flush().unwrap();
        }
        let compressed = encoder.get_ref().clone();
        (plain, compressed)
    }

    #[test]
    fn fragmented_zstd_stream_without_terminator_decodes_incrementally() {
        // issue #2267: a gateway that zstd-compresses a streamed SSE response
        // delivers one long open frame in many fragments (HTTP/2 style — no
        // chunked terminator, no frame epilogue mid-stream). Whole-buffer
        // decompression fails with UnexpectedEof "incomplete frame" and the
        // raw compressed bytes silently reach the SSE parser: events=0, all
        // usage lost. Incremental decoding must recover every flushed event.
        let mut aggregator = HttpConnectionAggregator::new();
        let (plain, compressed) = make_streaming_zstd_sse();

        let req_event = create_mock_ssl_event(40, 0xF000);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 2,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        // HTTP/2-style response: zstd content-encoding, NO transfer-encoding.
        let resp_event = create_mock_ssl_event_with_buf(40, 0xF000, Vec::new(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "zstd".to_string());
        let response = ParsedResponse {
            version: 2,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: resp_event,
        };
        assert!(aggregator.process_response(response).is_none());

        // Feed the compressed frame in small fragments, as TLS records arrive.
        for frag in compressed.chunks(11) {
            let result = aggregator.process_raw_body_data(&raw_frag(40, 0xF000, frag.to_vec()));
            assert!(result.is_none(), "fragments must keep buffering");
        }

        // Stream-end signal: a chunked terminator never arrives on this path.
        let conn_id = ConnectionId {
            pid: 40,
            ssl_ptr: 0xF000,
        };
        let done_event =
            create_mock_ssl_event_with_buf(40, 0xF000, b"data: [DONE]\n\n".to_vec(), 0);
        let done = ParsedSseEvent::new_done_marker(done_event);
        let pair = match aggregator.process_sse_event(&conn_id, done) {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete, got {other:?}"),
        };

        // Full-fidelity check: the decoded stream must parse into exactly the
        // same events as the original plaintext would (not merely "some
        // events"), so a decoder that silently drops a lagging block or
        // corrupts a boundary cannot pass.
        let expected =
            SseParser::new().parse(create_mock_ssl_event_with_buf(40, 0xF000, plain.clone(), 0));
        assert!(!expected.is_empty(), "precondition: plaintext parses");
        assert_eq!(
            pair.response.sse_event_count(),
            expected.len(),
            "decoded stream must yield exactly the plaintext's event count"
        );
        for (got, want) in pair.response.sse_events.iter().zip(&expected) {
            assert_eq!(got.event, want.event, "event name must survive");
            assert_eq!(got.body_str(), want.body_str(), "data must be byte-equal");
        }
        let all_data: String = pair
            .response
            .sse_events
            .iter()
            .map(|e| e.body_str().to_string())
            .collect();
        assert!(
            all_data.contains("\"input_tokens\":25"),
            "message_start usage must survive decompression: {all_data:?}"
        );
        assert!(
            all_data.contains("\"output_tokens\":42"),
            "message_delta usage must survive decompression: {all_data:?}"
        );
        // Review F4: response id and finish reason feed builder.rs recovery,
        // so pin them explicitly.
        assert!(
            all_data.contains("\"id\":\"msg_01ABC\""),
            "response id must survive decompression: {all_data:?}"
        );
        assert!(
            all_data.contains("\"stop_reason\":\"end_turn\""),
            "finish reason must survive decompression: {all_data:?}"
        );
    }

    /// Drive one full fragmented zstd SSE request/response cycle on the given
    /// connection and assert full-fidelity decoding (issue #2267 plumbing,
    /// shared by the keep-alive and HTTP/1.1 variants). `version` is the HTTP
    /// version marker carried by both request and response.
    fn run_fragmented_zstd_cycle(
        aggregator: &mut HttpConnectionAggregator,
        pid: u32,
        ssl_ptr: u64,
        version: u8,
    ) {
        let (plain, compressed) = make_streaming_zstd_sse();

        let req_event = create_mock_ssl_event(pid, ssl_ptr);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        // zstd content-encoding, NO transfer-encoding: no chunked terminator
        // will ever arrive, so only incremental decoding can recover events.
        let resp_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, Vec::new(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "zstd".to_string());
        let response = ParsedResponse {
            version,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: resp_event,
        };
        assert!(aggregator.process_response(response).is_none());

        for frag in compressed.chunks(11) {
            let result = aggregator.process_raw_body_data(&raw_frag(pid, ssl_ptr, frag.to_vec()));
            assert!(result.is_none(), "fragments must keep buffering");
        }

        let conn_id = ConnectionId { pid, ssl_ptr };
        let done_event =
            create_mock_ssl_event_with_buf(pid, ssl_ptr, b"data: [DONE]\n\n".to_vec(), 0);
        let done = ParsedSseEvent::new_done_marker(done_event);
        let pair = match aggregator.process_sse_event(&conn_id, done) {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete, got {other:?}"),
        };

        let expected =
            SseParser::new().parse(create_mock_ssl_event_with_buf(pid, ssl_ptr, plain, 0));
        assert_eq!(
            pair.response.sse_event_count(),
            expected.len(),
            "decoded stream must yield exactly the plaintext's event count"
        );
        for (got, want) in pair.response.sse_events.iter().zip(&expected) {
            assert_eq!(got.event, want.event, "event name must survive");
            assert_eq!(got.body_str(), want.body_str(), "data must be byte-equal");
        }
    }

    #[test]
    fn keepalive_second_zstd_response_gets_fresh_decoder() {
        // Review F6: completing the first stream pops the SseActive entry
        // without re-inserting it, dropping the aggregator's Rc to the first
        // decoder; the second response then builds a brand-new decoder in
        // sse_entry_state. If the first stream's decoder leaked into the
        // second, its open-frame state would reject the second frame header
        // (poison) and the full-fidelity assertions inside the cycle would
        // fail — so two clean back-to-back cycles prove the isolation.
        let mut aggregator = HttpConnectionAggregator::new();
        run_fragmented_zstd_cycle(&mut aggregator, 50, 0xAB00, 2);
        run_fragmented_zstd_cycle(&mut aggregator, 50, 0xAB00, 2);
    }

    #[test]
    fn http11_non_chunked_zstd_stream_decodes_incrementally() {
        // Review F7: HTTP/1.1 without Transfer-Encoding rides the same
        // no-terminator path as HTTP/2 framing and must equally benefit from
        // incremental decoding.
        let mut aggregator = HttpConnectionAggregator::new();
        run_fragmented_zstd_cycle(&mut aggregator, 51, 0xAC00, 11);
    }

    // ── OpenAI Responses API SSE continuation buffer tests ───────────────

    #[test]
    fn test_with_capacity_creates_continuation_buffers() {
        let aggregator = HttpConnectionAggregator::with_capacity(4);
        assert_eq!(aggregator.active_connections(), 0);
    }

    fn enter_uncompressed_responses_sse_active(
        aggregator: &mut HttpConnectionAggregator,
        pid: u32,
        ssl_ptr: u64,
    ) -> ConnectionId {
        enter_uncompressed_sse_active(aggregator, pid, ssl_ptr, "/v1/responses")
    }

    /// Drive `aggregator` into `SseActive` for an uncompressed SSE response
    /// to a POST on `path`; returns the connection id.
    fn enter_uncompressed_sse_active(
        aggregator: &mut HttpConnectionAggregator,
        pid: u32,
        ssl_ptr: u64,
        path: &str,
    ) -> ConnectionId {
        let req_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, Vec::new(), 1);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: path.to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: req_event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        let resp_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, Vec::new(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: resp_event,
        };
        aggregator.process_response(response);
        ConnectionId { pid, ssl_ptr }
    }

    #[test]
    fn test_sse_continuation_buffer_in_process_raw_body_data() {
        let mut aggregator = HttpConnectionAggregator::new();
        let conn_id = enter_uncompressed_responses_sse_active(&mut aggregator, 20, 0xA000);
        assert!(aggregator.is_sse_active(&conn_id));

        let chunk = b"event:response.completed\ndata:{\"usage\":{\"input_tokens\":57";
        let raw = create_mock_ssl_event_with_buf(20, 0xA000, chunk.to_vec(), 0);
        let result = aggregator.process_raw_body_data(&raw);
        assert!(
            result.is_none(),
            "raw body data on SseActive should keep buffering"
        );

        // Complete the stream and inspect the continuation buffer captured.
        let done_event =
            create_mock_ssl_event_with_buf(20, 0xA000, b"data: [DONE]\n\n".to_vec(), 0);
        let done = ParsedSseEvent::new(None, None, None, 6, 6, done_event);
        let result = aggregator.process_sse_event(&conn_id, done);
        let pair = match result {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete, got {other:?}"),
        };
        let buf = pair
            .response
            .sse_continuation_bytes
            .expect("continuation buffer should be present");
        assert!(buf.windows(chunk.len()).any(|w| w == chunk));
    }

    #[test]
    fn test_sse_continuation_buffer_in_process_sse_event() {
        let mut aggregator = HttpConnectionAggregator::new();
        let conn_id = enter_uncompressed_responses_sse_active(&mut aggregator, 21, 0xB000);

        // Build an SSE event whose underlying SSL buffer carries extra bytes.
        let payload = b"data: {\"type\":\"response.output_text.delta\",\"delta\":\"hi\"}";
        let src_event = create_mock_ssl_event_with_buf(21, 0xB000, payload.to_vec(), 0);
        let event = ParsedSseEvent::new(None, None, None, 0, payload.len(), src_event);
        let result = aggregator.process_sse_event(&conn_id, event);
        assert!(
            result.is_none(),
            "non-terminal SSE event should keep streaming"
        );

        // Complete the stream and verify the source buffer was appended.
        let done_event =
            create_mock_ssl_event_with_buf(21, 0xB000, b"data: [DONE]\n\n".to_vec(), 0);
        let done = ParsedSseEvent::new(None, None, None, 6, 6, done_event);
        let result = aggregator.process_sse_event(&conn_id, done);
        let pair = match result {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete, got {other:?}"),
        };
        let buf = pair
            .response
            .sse_continuation_bytes
            .expect("continuation buffer should be populated");
        assert!(buf.windows(payload.len()).any(|w| w == payload));
    }

    #[test]
    fn test_sse_continuation_buffer_chat_completions_split_event() {
        // A TLS record boundary can split an SSE event on any provider, not
        // just the OpenAI Responses API. The parser keeps no cross-read
        // remainder, so the fragment arrives as RawData; for the stream to be
        // reconstructable once it completes, those bytes must be retained.
        let mut aggregator = HttpConnectionAggregator::new();
        let conn_id =
            enter_uncompressed_sse_active(&mut aggregator, 40, 0xF000, "/v1/chat/completions");
        assert!(aggregator.is_sse_active(&conn_id));

        // First read: event head without the terminating blank line.
        let head = b"event: message\ndata: {\"usage\":{\"input_tokens\":57";
        let raw = create_mock_ssl_event_with_buf(40, 0xF000, head.to_vec(), 0);
        assert!(
            aggregator.process_raw_body_data(&raw).is_none(),
            "raw body data on SseActive should keep buffering"
        );

        // Second read completes the event.
        let tail = b",\"output_tokens\":7}}";
        let raw = create_mock_ssl_event_with_buf(40, 0xF000, tail.to_vec(), 0);
        assert!(aggregator.process_raw_body_data(&raw).is_none());

        // Complete the stream and inspect the continuation buffer.
        let done_event =
            create_mock_ssl_event_with_buf(40, 0xF000, b"data: [DONE]\n\n".to_vec(), 0);
        let done = ParsedSseEvent::new(None, None, None, 6, 6, done_event);
        let result = aggregator.process_sse_event(&conn_id, done);
        let pair = match result {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete, got {other:?}"),
        };
        let buf = pair
            .response
            .sse_continuation_bytes
            .expect("continuation buffer should be present for any SSE stream");
        let expected = [head.as_slice(), tail.as_slice()].concat();
        assert!(
            buf.windows(expected.len()).any(|w| w == expected),
            "split event bytes must be retained"
        );
    }

    #[test]
    fn test_sse_continuation_buffer_chat_completions_sse_event() {
        // The parsed-event path carries the same guarantee: the source chunk
        // of a (possibly truncated) event on any provider must land in the
        // continuation buffer, not just for the OpenAI Responses API.
        let mut aggregator = HttpConnectionAggregator::new();
        let conn_id =
            enter_uncompressed_sse_active(&mut aggregator, 41, 0xF100, "/v1/chat/completions");

        let payload = b"data: {\"usage\":{\"input_tokens\":57";
        let src_event = create_mock_ssl_event_with_buf(41, 0xF100, payload.to_vec(), 0);
        let event = ParsedSseEvent::new(None, None, None, 0, payload.len(), src_event);
        assert!(aggregator.process_sse_event(&conn_id, event).is_none());

        let done_event =
            create_mock_ssl_event_with_buf(41, 0xF100, b"data: [DONE]\n\n".to_vec(), 0);
        let done = ParsedSseEvent::new(None, None, None, 6, 6, done_event);
        let result = aggregator.process_sse_event(&conn_id, done);
        let pair = match result {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete, got {other:?}"),
        };
        let buf = pair
            .response
            .sse_continuation_bytes
            .expect("continuation buffer should be present for any SSE stream");
        assert!(
            buf.windows(payload.len()).any(|w| w == payload),
            "parsed event source chunk must be retained"
        );
    }

    // ── Boundary tests requested in PR review (#8) ──────────────────────

    #[test]
    fn test_sse_continuation_buffer_max_bytes_truncation() {
        // Feed > 1 MiB through process_raw_body_data and verify the buffer
        // is capped at MAX_CONTINUATION_BYTES (1 << 20).
        let mut aggregator = HttpConnectionAggregator::new();
        let conn_id = enter_uncompressed_responses_sse_active(&mut aggregator, 30, 0xC000);

        const MAX_CAP: usize = 1 << 20; // 1 MiB
        let oversized: Vec<u8> = vec![b'x'; MAX_CAP + 4096];
        let raw = create_mock_ssl_event_with_buf(30, 0xC000, oversized.clone(), 0);
        let _ = aggregator.process_raw_body_data(&raw);

        // Complete the stream.
        let done_event =
            create_mock_ssl_event_with_buf(30, 0xC000, b"data: [DONE]\n\n".to_vec(), 0);
        let done = ParsedSseEvent::new(None, None, None, 6, 6, done_event);
        let result = aggregator.process_sse_event(&conn_id, done);
        let pair = match result {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete, got {other:?}"),
        };
        let buf = pair
            .response
            .sse_continuation_bytes
            .expect("continuation buffer should exist");
        assert_eq!(
            buf.len(),
            MAX_CAP,
            "continuation buffer must be capped at 1 MiB"
        );
    }

    #[test]
    fn test_sse_continuation_buffer_dedup_same_src_ptr() {
        // Two SSE events sharing the same source SslEvent (same Rc pointer)
        // must contribute to the continuation buffer only once.
        let mut aggregator = HttpConnectionAggregator::new();
        let conn_id = enter_uncompressed_responses_sse_active(&mut aggregator, 31, 0xD000);

        let payload = b"data: {\"type\":\"response.output_text.delta\",\"delta\":\"x\"}";
        // Both ParsedSseEvents reference the *same* Rc<SslEvent>.
        let src_event = create_mock_ssl_event_with_buf(31, 0xD000, payload.to_vec(), 0);
        let event1 = ParsedSseEvent::new(None, None, None, 0, payload.len(), src_event.clone());
        let _ = aggregator.process_sse_event(&conn_id, event1);

        let event2 = ParsedSseEvent::new(None, None, None, 0, payload.len(), src_event);
        let _ = aggregator.process_sse_event(&conn_id, event2);

        // Complete the stream.
        let done_event =
            create_mock_ssl_event_with_buf(31, 0xD000, b"data: [DONE]\n\n".to_vec(), 0);
        let done = ParsedSseEvent::new(None, None, None, 6, 6, done_event);
        let result = aggregator.process_sse_event(&conn_id, done);
        let pair = match result {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete, got {other:?}"),
        };
        let buf = pair
            .response
            .sse_continuation_bytes
            .expect("continuation buffer should exist");
        // Count occurrences of the payload — dedup means it should appear
        // at most once.
        let count = buf.windows(payload.len()).filter(|w| *w == payload).count();
        assert_eq!(
            count, 1,
            "same-source SSE events must contribute to the buffer only once"
        );
    }

    #[test]
    fn test_sse_continuation_buffer_done_event_bypasses_dedup() {
        // The done event's source chunk must always be appended to the
        // continuation buffer, even when it shares the same source_event
        // pointer as a prior event. Without this bypass, the usage data
        // in the done event's chunk would be lost to dedup.
        let mut aggregator = HttpConnectionAggregator::new();
        let conn_id = enter_uncompressed_responses_sse_active(&mut aggregator, 32, 0xE000);

        // Two events sharing the same source SslEvent — first is non-done,
        // second is done. The done event carries usage data in its source
        // buffer that must not be skipped.
        let payload = b"data: {\"type\":\"response.output_text.delta\",\"delta\":\"x\"}";
        let usage_payload = b"data: {\"usage\":{\"input_tokens\":42,\"output_tokens\":7}}";

        // Non-done event from a different source
        let src1 = create_mock_ssl_event_with_buf(32, 0xE000, payload.to_vec(), 0);
        let event1 = ParsedSseEvent::new(None, None, None, 0, payload.len(), src1);
        let _ = aggregator.process_sse_event(&conn_id, event1);

        // Done event sharing the SAME source pointer as event1 — its buffer
        // contains usage data that differs from event1's payload.
        let src_done = create_mock_ssl_event_with_buf(32, 0xE000, usage_payload.to_vec(), 0);
        let done = ParsedSseEvent::new_done_marker(src_done);
        let result = aggregator.process_sse_event(&conn_id, done);
        let pair = match result {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete, got {other:?}"),
        };
        let buf = pair
            .response
            .sse_continuation_bytes
            .expect("continuation buffer should exist");
        // The done event's payload must appear in the buffer despite dedup.
        assert!(
            buf.windows(usage_payload.len()).any(|w| w == usage_payload),
            "done event source chunk must be in continuation buffer even with dedup"
        );
    }

    #[test]
    fn test_with_limits_sets_fields() {
        let agg = HttpConnectionAggregator::with_limits(10, 4096, Duration::from_secs(30));
        assert_eq!(agg.max_body_bytes(), 4096);
    }

    #[test]
    fn test_with_limits_min_body_bytes() {
        // max_body_bytes should be at least 1024
        let agg = HttpConnectionAggregator::with_limits(10, 100, Duration::from_secs(60));
        assert_eq!(agg.max_body_bytes(), 1024);
    }

    #[test]
    fn test_with_limits_zero_capacity_does_not_panic() {
        // Regression: capacity 0 used to unwrap on NonZeroUsize::new and
        // panic; it must clamp like max_body_bytes does.
        let agg = HttpConnectionAggregator::with_limits(0, 4096, Duration::from_secs(30));
        assert_eq!(agg.max_body_bytes(), 4096);
        assert_eq!(agg.active_connections(), 0);
    }

    #[test]
    fn test_evict_idle_and_oversized_empty() {
        let mut agg = HttpConnectionAggregator::with_limits(10, 8192, Duration::from_secs(1));
        // Should not panic on empty aggregator
        agg.evict_idle_and_oversized();
    }

    #[test]
    fn test_touch_and_evict_after_timeout() {
        let mut agg = HttpConnectionAggregator::with_limits(10, 8192, Duration::from_millis(50));
        let conn_id = ConnectionId { pid: 1, ssl_ptr: 1 };
        agg.last_activity.push(conn_id, Instant::now());
        agg.connections.push(conn_id, ConnectionState::Idle);

        // Before timeout: should not evict
        agg.evict_idle_and_oversized();
        assert!(agg.connections.peek(&conn_id).is_some());

        // Wait for timeout
        std::thread::sleep(Duration::from_millis(60));
        agg.evict_idle_and_oversized();
        assert!(agg.connections.peek(&conn_id).is_none());
        assert_eq!(agg.metrics().eviction_count, 1);
    }

    #[test]
    fn test_idle_snapshot_keeps_sse_active_for_resumed_stream() {
        let mut agg = HttpConnectionAggregator::with_limits(10, 8192, Duration::from_millis(50));
        let conn_id = ConnectionId {
            pid: 1234,
            ssl_ptr: 0x7000,
        };
        let event = create_mock_ssl_event(conn_id.pid, conn_id.ssl_ptr);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: event.clone(),
            reassembled_body: None,
        };
        agg.process_request(request);

        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: event,
        };
        assert!(agg.process_response(response).is_none());

        std::thread::sleep(Duration::from_millis(60));
        let snapshots =
            agg.snapshot_idle_connections(|id, request| Some((*id, request.body().as_ptr())));

        assert_eq!(snapshots.len(), 1);
        assert!(matches!(
            agg.connections.peek(&snapshots[0].0),
            Some(ConnectionState::SseActive { .. })
        ));

        let done_event = create_mock_ssl_event_with_buf(
            conn_id.pid,
            conn_id.ssl_ptr,
            b"data: [DONE]\n\n".to_vec(),
            0,
        );
        let done = ParsedSseEvent::new(None, None, None, 6, 6, done_event);
        let result = agg.process_sse_event(&conn_id, done);
        assert!(
            matches!(result, Some(AggregatedResult::SseComplete(_))),
            "idle snapshot must not remove the in-flight stream state"
        );
    }

    #[test]
    fn test_oversized_request_body_pending_is_evicted() {
        let mut agg = HttpConnectionAggregator::with_limits(10, 1024, Duration::from_secs(60));
        let conn_id = ConnectionId {
            pid: 1234,
            ssl_ptr: 0x7100,
        };
        let event = create_mock_ssl_event(conn_id.pid, conn_id.ssl_ptr);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: event,
            reassembled_body: None,
        };

        agg.connections.push(
            conn_id,
            ConnectionState::RequestBodyPending {
                request,
                expected_body_len: Some(4096),
                body_buffer: vec![b'x'; 2048],
            },
        );
        agg.last_activity.push(conn_id, Instant::now());
        agg.sse_continuation_buffers
            .push(conn_id, b"stale".to_vec());
        agg.sse_read_state.push(
            conn_id,
            SseReadState {
                last_source_ptr: Some(42),
                ..SseReadState::default()
            },
        );

        agg.evict_idle_and_oversized();

        assert!(agg.connections.peek(&conn_id).is_none());
        assert!(agg.last_activity.peek(&conn_id).is_none());
        assert!(agg.sse_continuation_buffers.peek(&conn_id).is_none());
        assert!(agg.sse_read_state.peek(&conn_id).is_none());
        let metrics = agg.metrics();
        assert_eq!(metrics.pending_connection_count, 0);
        assert_eq!(metrics.pending_connection_bytes, 0);
        assert_eq!(metrics.eviction_count, 1);
    }

    /// The per-connection SSE side caches are released on insert, on LRU
    /// eviction and on SSE completion, but the two PID drain paths (crash
    /// detection and the periodic dead-PID sweep) only released the
    /// connection, activity and snapshot maps — so a dead process's
    /// continuation buffer stayed resident and a later connection reusing the
    /// same (pid, ssl_ptr) key appended onto the stale bytes.
    #[test]
    fn test_pid_drains_release_the_side_caches() {
        let mut agg = HttpConnectionAggregator::with_limits(10, 1024, Duration::from_secs(60));
        let conn_id = ConnectionId {
            pid: 4242,
            ssl_ptr: 0x9000,
        };
        let event = create_mock_ssl_event(conn_id.pid, conn_id.ssl_ptr);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: event,
            reassembled_body: None,
        };
        agg.connections.push(
            conn_id,
            ConnectionState::RequestBodyPending {
                request,
                expected_body_len: Some(4096),
                body_buffer: Vec::new(),
            },
        );
        agg.last_activity.push(conn_id, Instant::now());
        agg.sse_continuation_buffers
            .push(conn_id, b"stale".to_vec());
        agg.sse_read_state.push(
            conn_id,
            SseReadState {
                last_source_ptr: Some(42),
                ..SseReadState::default()
            },
        );

        agg.drain_connections_for_pid(conn_id.pid);

        assert!(agg.connections.peek(&conn_id).is_none());
        assert!(
            agg.sse_continuation_buffers.peek(&conn_id).is_none(),
            "the crash drain must not leave the continuation buffer behind"
        );
        assert!(
            agg.sse_read_state.peek(&conn_id).is_none(),
            "the crash drain must not leave the append cursor behind"
        );
    }

    #[test]
    fn test_oversized_sse_active_is_evicted() {
        // Regression: the oversized scan only looked at RequestBodyPending, so
        // an SSE stream that never terminates (client stops reading, no done
        // marker) retained every parsed event for the process lifetime.
        let mut agg = HttpConnectionAggregator::with_limits(10, 1024, Duration::from_secs(60));
        let conn_id = ConnectionId {
            pid: 4242,
            ssl_ptr: 0xC000,
        };
        let source =
            create_mock_ssl_event_with_buf(conn_id.pid, conn_id.ssl_ptr, vec![b'e'; 2048], 0);
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: source.clone(),
            reassembled_body: None,
        };
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        let response_headers = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: source.clone(),
        };
        let sse_events: Vec<ParsedSseEvent> = (0..4)
            .map(|_| ParsedSseEvent::new(None, None, None, 0, 1024, source.clone()))
            .collect();

        agg.connections.push(
            conn_id,
            ConnectionState::SseActive {
                request: Some(request),
                response_headers,
                sse_events,
                compressed_buffer: None,
                content_encoding: None,
                zstd_decoder: None,
            },
        );
        agg.last_activity.push(conn_id, Instant::now());

        agg.evict_idle_and_oversized();

        assert!(
            agg.connections.peek(&conn_id).is_none(),
            "an SSE stream retaining more than max_body_bytes must be evicted"
        );
        let metrics = agg.metrics();
        assert_eq!(metrics.pending_connection_count, 0);
        assert_eq!(metrics.pending_connection_bytes, 0);
        assert_eq!(metrics.eviction_count, 1);
    }

    #[test]
    fn test_capacity_eviction_releases_the_side_caches() {
        let mut agg = HttpConnectionAggregator::with_capacity(1);
        let conn_a = ConnectionId { pid: 1, ssl_ptr: 1 };
        let conn_b = ConnectionId { pid: 1, ssl_ptr: 2 };

        agg.insert(conn_a, ConnectionState::Idle);
        agg.sse_continuation_buffers.push(conn_a, vec![0u8; 1024]);
        agg.sse_read_state.push(
            conn_a,
            SseReadState {
                last_source_ptr: Some(7),
                ..SseReadState::default()
            },
        );

        // A second connection evicts the first by capacity.
        agg.insert(conn_b, ConnectionState::Idle);

        assert!(agg.connections.peek(&conn_a).is_none());
        assert!(
            agg.sse_continuation_buffers.peek(&conn_a).is_none(),
            "the evicted connection's continuation buffer must be released with it"
        );
        assert!(agg.sse_read_state.peek(&conn_a).is_none());
    }

    /// The capacity eviction above covered the continuation caches but left
    /// `idle_snapshotted` behind. That map is a one-shot marker meaning "this
    /// connection's in-flight call already has a pending row", and it outlives
    /// the connection: when the kernel reuses the `(pid, ssl_ptr)` key for a
    /// new call, `snapshot_idle_connections` skips it, so an abandoned stream
    /// never gets the pending row the interruption and crash paths read.
    #[test]
    fn test_capacity_eviction_clears_the_idle_marker() {
        let mut agg = HttpConnectionAggregator::with_capacity(1);
        let conn_a = ConnectionId { pid: 1, ssl_ptr: 1 };
        let conn_b = ConnectionId { pid: 1, ssl_ptr: 2 };

        agg.insert(conn_a, ConnectionState::Idle);
        agg.idle_snapshotted.push(conn_a, ());

        // A second connection evicts the first by capacity.
        agg.insert(conn_b, ConnectionState::Idle);

        assert!(agg.connections.peek(&conn_a).is_none());
        assert!(
            agg.idle_snapshotted.peek(&conn_a).is_none(),
            "the evicted connection's one-shot idle marker must not outlive it"
        );
    }

    #[test]
    fn test_connection_metrics_report_retained_payload_bytes() {
        let mut agg = HttpConnectionAggregator::with_capacity(2);
        let conn_id = ConnectionId {
            pid: 1234,
            ssl_ptr: 0x7200,
        };
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: create_mock_ssl_event(conn_id.pid, conn_id.ssl_ptr),
            reassembled_body: None,
        };
        agg.connections.push(
            conn_id,
            ConnectionState::RequestBodyPending {
                request,
                expected_body_len: Some(1024),
                body_buffer: vec![b'x'; 640],
            },
        );
        agg.sse_continuation_buffers.push(conn_id, vec![b'y'; 128]);

        agg.refresh_retained(&conn_id);
        let metrics = agg.metrics();
        assert_eq!(metrics.pending_connection_count, 1);
        assert!(metrics.pending_connection_bytes >= 640);
        assert_eq!(
            metrics.connection_cache_bytes,
            metrics.pending_connection_bytes + 128
        );
        assert_eq!(metrics.eviction_count, 0);

        agg.connections.push(
            conn_id,
            ConnectionState::ResponsePending {
                request: None,
                assembly: PendingResponse::headers(create_mock_ssl_event_with_buf(
                    conn_id.pid,
                    conn_id.ssl_ptr,
                    vec![b'z'; 512],
                    0,
                )),
            },
        );
        agg.refresh_retained(&conn_id);
        assert!(agg.metrics().pending_connection_bytes >= 512);
    }

    #[test]
    fn test_connection_metrics_count_lru_eviction() {
        let mut agg = HttpConnectionAggregator::with_capacity(1);
        for ssl_ptr in [0x7300, 0x7301] {
            let request = ParsedRequest {
                method: "POST".to_string(),
                path: "/v1/messages".to_string(),
                version: 11,
                headers: HashMap::new(),
                body_offset: 0,
                body_len: 0,
                source_event: create_mock_ssl_event(1234, ssl_ptr),
                reassembled_body: None,
            };
            agg.process_request(request);
            if ssl_ptr == 0x7300 {
                agg.last_activity.put(
                    ConnectionId { pid: 1234, ssl_ptr },
                    Instant::now() - crate::aggregator::result::ACTIVE_CONNECTION_GRACE,
                );
            }
        }

        let metrics = agg.metrics();
        assert_eq!(metrics.pending_connection_count, 1);
        assert_eq!(metrics.eviction_count, 1);
    }

    #[test]
    fn test_connection_metrics_merge_saturates_counters() {
        let combined = ConnectionMetrics {
            connection_cache_bytes: usize::MAX,
            pending_connection_count: usize::MAX,
            pending_connection_bytes: usize::MAX,
            eviction_count: u64::MAX,
        }
        .saturating_add(ConnectionMetrics {
            connection_cache_bytes: 1,
            pending_connection_count: 1,
            pending_connection_bytes: 1,
            eviction_count: 1,
        });

        assert_eq!(combined.connection_cache_bytes, usize::MAX);
        assert_eq!(combined.pending_connection_count, usize::MAX);
        assert_eq!(combined.pending_connection_bytes, usize::MAX);
        assert_eq!(combined.eviction_count, u64::MAX);
    }

    /// `Transfer-Encoding` values are case-insensitive (RFC 7230 §3.3.1) and
    /// may be a list. The request path matched the literal lower-case
    /// substring while the response path compares tokens case-insensitively,
    /// so `Transfer-Encoding: Chunked` was read as "no length, not chunked",
    /// the body was declared complete on the first read and every remaining
    /// body read was dropped.
    #[test]
    fn test_chunked_request_detection_is_case_insensitive() {
        let mut aggregator = HttpConnectionAggregator::new();

        let partial_body = b"POST /chat HTTP/1.1\r\nTransfer-Encoding: Chunked\r\n\r\n5\r\nhe";
        let event = create_mock_ssl_event_with_buf(9102, 0xE100, partial_body.to_vec(), 1);
        let header_end = partial_body
            .windows(4)
            .position(|w| w == b"\r\n\r\n")
            .unwrap()
            + 4;

        let mut headers = HashMap::new();
        headers.insert("transfer-encoding".to_string(), "Chunked".to_string());
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/chat".to_string(),
            version: 1,
            headers,
            body_offset: header_end,
            body_len: partial_body.len() - header_end,
            source_event: event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        let conn_id = ConnectionId {
            pid: 9102,
            ssl_ptr: 0xE100,
        };
        assert!(
            matches!(
                aggregator.connections.peek(&conn_id),
                Some(ConnectionState::RequestBodyPending { .. })
            ),
            "a mixed-case chunked encoding must keep the request body open"
        );
    }

    #[test]
    fn test_chunked_request_body_with_embedded_terminator_is_not_complete() {
        // Valid chunked framing whose first chunk's *data* contains the 5-byte
        // terminator pattern (an agent prompt quoting a chunked example, say).
        // The compressed-response path detects completion by walking the chunk
        // framing (`chunked_stream_complete`, e6c787258); the request paths
        // still scan for the byte pattern, so the body is declared complete
        // mid-stream and the remaining chunks are parsed as a new request.
        let mut aggregator = HttpConnectionAggregator::new();

        let headers_and_partial =
            b"POST /chat HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n9\r\nAB0\r\n\r\nCD\r\n";
        let event1 = create_mock_ssl_event_with_buf(9101, 0xE000, headers_and_partial.to_vec(), 1);
        let header_end = headers_and_partial
            .windows(4)
            .position(|w| w == b"\r\n\r\n")
            .unwrap()
            + 4;
        let body_len = headers_and_partial.len() - header_end;

        let mut headers = HashMap::new();
        headers.insert("transfer-encoding".to_string(), "chunked".to_string());
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/chat".to_string(),
            version: 1,
            headers,
            body_offset: header_end,
            body_len,
            source_event: event1,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        let conn_id = ConnectionId {
            pid: 9101,
            ssl_ptr: 0xE000,
        };
        assert!(
            matches!(
                aggregator.connections.peek(&conn_id),
                Some(ConnectionState::RequestBodyPending { .. })
            ),
            "an embedded terminator pattern must not complete a chunked request body"
        );

        // The real terminating chunk completes it.
        let rest = SslEvent {
            source: 0,
            timestamp_ns: 2000,
            delta_ns: 0,
            pid: 9101,
            tid: 1,
            uid: 0,
            len: 12,
            rw: 1,
            comm: String::new(),
            buf: b"2\r\nEF\r\n0\r\n\r\n".to_vec(),
            is_handshake: false,
            ssl_ptr: 0xE000,
        };
        aggregator.process_raw_body_data(&rest);
        assert!(
            aggregator.has_pending_request(&conn_id),
            "the real terminating chunk completes the body"
        );
    }

    /// RFC 7230 §3.3.2: a message with both `Transfer-Encoding: chunked` and
    /// `Content-Length` is framed by the chunked coding. The request path
    /// consulted Content-Length first, so a proxy that added `Content-Length:
    /// 0` to an already-chunked body made the request complete immediately,
    /// truncated the chunk framing to zero bytes and dropped the body the
    /// model call was carrying. The response path already checks the transfer
    /// coding first.
    #[test]
    fn test_chunked_request_framing_wins_over_content_length() {
        let mut aggregator = HttpConnectionAggregator::new();

        let raw = b"POST /chat HTTP/1.1\r\nContent-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n10\r\n{\"messages\":[1]}\r\n0\r\n\r\n";
        let event = create_mock_ssl_event_with_buf(9103, 0xE200, raw.to_vec(), 1);
        let header_end = raw.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4;
        let body_len = raw.len() - header_end;

        let mut headers = HashMap::new();
        headers.insert("content-length".to_string(), "0".to_string());
        headers.insert("transfer-encoding".to_string(), "chunked".to_string());
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/chat".to_string(),
            version: 1,
            headers,
            body_offset: header_end,
            body_len,
            source_event: event,
            reassembled_body: None,
        };

        aggregator.process_request(request);

        let conn_id = ConnectionId {
            pid: 9103,
            ssl_ptr: 0xE200,
        };
        let Some(ConnectionState::RequestPending { request }) =
            aggregator.connections.peek(&conn_id)
        else {
            panic!("the framed chunked body is complete on the first read");
        };
        assert_eq!(
            request.json_body(),
            Some(serde_json::json!({"messages": [1]})),
            "the chunked body must survive a conflicting Content-Length"
        );
    }

    /// The same conflicting headers on a split body: the first read has no
    /// zero-size chunk, so the request must stay open and the continuation
    /// must be framed by chunks rather than counted against Content-Length.
    #[test]
    fn test_chunked_request_with_content_length_waits_for_its_terminator() {
        let mut aggregator = HttpConnectionAggregator::new();

        let raw = b"POST /chat HTTP/1.1\r\nContent-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n10\r\n{\"messages\":[1]}\r\n";
        let event = create_mock_ssl_event_with_buf(9104, 0xE201, raw.to_vec(), 1);
        let header_end = raw.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4;
        let body_len = raw.len() - header_end;

        let mut headers = HashMap::new();
        headers.insert("content-length".to_string(), "0".to_string());
        headers.insert("transfer-encoding".to_string(), "chunked".to_string());
        let request = ParsedRequest {
            method: "POST".to_string(),
            path: "/chat".to_string(),
            version: 1,
            headers,
            body_offset: header_end,
            body_len,
            source_event: event,
            reassembled_body: None,
        };
        aggregator.process_request(request);

        let conn_id = ConnectionId {
            pid: 9104,
            ssl_ptr: 0xE201,
        };
        assert!(
            matches!(
                aggregator.connections.peek(&conn_id),
                Some(ConnectionState::RequestBodyPending {
                    expected_body_len: None,
                    ..
                })
            ),
            "Content-Length must not complete a chunked body without its terminator"
        );

        let rest = SslEvent {
            source: 0,
            timestamp_ns: 2000,
            delta_ns: 0,
            pid: 9104,
            tid: 1,
            uid: 0,
            len: 5,
            rw: 1,
            comm: String::new(),
            buf: b"0\r\n\r\n".to_vec(),
            is_handshake: false,
            ssl_ptr: 0xE201,
        };
        aggregator.process_raw_body_data(&rest);

        let Some(ConnectionState::RequestPending { request }) =
            aggregator.connections.peek(&conn_id)
        else {
            panic!("the zero-size chunk completes the body");
        };
        assert_eq!(
            request.json_body(),
            Some(serde_json::json!({"messages": [1]})),
            "the continuation must keep the chunked body"
        );
    }

    fn gzip_sse(plain: &[u8]) -> Vec<u8> {
        use flate2::{Compression, write::GzEncoder};
        use std::io::Write;
        let mut encoder = GzEncoder::new(Vec::new(), Compression::fast());
        encoder.write_all(plain).unwrap();
        encoder.finish().unwrap()
    }

    #[test]
    fn legacy_content_length_gzip_sse_completes_across_split_reads_and_clamps_trailing_bytes() {
        let mut aggregator = HttpConnectionAggregator::new();
        let pid = 9105;
        let ssl_ptr = 0xE210;

        let req_event = create_mock_ssl_event(pid, ssl_ptr);
        aggregator.process_request(ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: req_event,
            reassembled_body: None,
        });

        let plain = b"data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\ndata: [DONE]\n\n";
        let compressed = gzip_sse(plain);
        let split = compressed.len() / 2;

        let first_read =
            create_mock_ssl_event_with_buf(pid, ssl_ptr, compressed[..split].to_vec(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "gzip".to_string());
        headers.insert(
            "content-length".to_string(),
            format!(" {} ", compressed.len()),
        );
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: split,
            source_event: first_read,
        };
        assert!(
            aggregator.process_response(response).is_none(),
            "partial Content-Length compressed SSE must wait for remaining bytes"
        );

        let mut tail = compressed[split..].to_vec();
        tail.extend_from_slice(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n");
        let second_read = SslEvent {
            source: 0,
            timestamp_ns: 9_876_543,
            delta_ns: 0,
            pid,
            tid: 1,
            uid: 0,
            len: tail.len() as u32,
            rw: 0,
            comm: String::new(),
            buf: tail,
            is_handshake: false,
            ssl_ptr,
        };
        let pair = match aggregator.process_raw_body_data(&second_read) {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete on Content-Length completion, got {other:?}"),
        };
        assert_eq!(aggregator.active_connections(), 0);
        assert_eq!(pair.response.sse_event_count(), 2);
        assert_eq!(pair.response.sse_events[1].body_str(), "[DONE]");
        assert_eq!(
            pair.response.sse_events[0].source_event().timestamp_ns,
            9_876_543
        );
    }

    #[test]
    fn legacy_content_length_zstd_sse_completes_in_initial_read_and_clamps_trailing_bytes() {
        let mut aggregator = HttpConnectionAggregator::new();
        let pid = 9106;
        let ssl_ptr = 0xE211;

        aggregator.process_request(ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: create_mock_ssl_event(pid, ssl_ptr),
            reassembled_body: None,
        });

        let (plain, compressed) = make_streaming_zstd_sse();
        let mut body_with_trailing = compressed.clone();
        body_with_trailing.extend_from_slice(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n");
        let resp_event =
            create_mock_ssl_event_with_buf(pid, ssl_ptr, body_with_trailing.clone(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "zstd".to_string());
        headers.insert("content-length".to_string(), compressed.len().to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: body_with_trailing.len(),
            source_event: resp_event,
        };
        let pair = match aggregator.process_response(response) {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!(
                "expected immediate SseComplete on single-read Content-Length zstd SSE, got {other:?}"
            ),
        };
        assert_eq!(aggregator.active_connections(), 0);
        let expected =
            SseParser::new().parse(create_mock_ssl_event_with_buf(pid, ssl_ptr, plain, 0));
        assert_eq!(pair.response.sse_event_count(), expected.len());
    }

    #[test]
    fn legacy_chunked_compressed_sse_ignores_conflicting_content_length() {
        let mut aggregator = HttpConnectionAggregator::new();
        let pid = 9107;
        let ssl_ptr = 0xE212;

        aggregator.process_request(ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: create_mock_ssl_event(pid, ssl_ptr),
            reassembled_body: None,
        });

        let compressed = gzip_sse(b"data: {\"ok\":true}\n\ndata: [DONE]\n\n");
        let chunked = format!("{:x}\r\n", compressed.len());
        let mut part1 = chunked.into_bytes();
        part1.extend_from_slice(&compressed);
        part1.extend_from_slice(b"\r\n");

        let resp_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, part1.clone(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "gzip".to_string());
        headers.insert("transfer-encoding".to_string(), "chunked".to_string());
        headers.insert("content-length".to_string(), "4".to_string());
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: part1.len(),
            source_event: resp_event,
        };
        assert!(
            aggregator.process_response(response).is_none(),
            "chunked compressed SSE must not complete early on conflicting Content-Length"
        );

        let term = raw_frag(pid, ssl_ptr, b"0\r\n\r\n".to_vec());
        let pair = match aggregator.process_raw_body_data(&term) {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => panic!("expected SseComplete on chunked terminator, got {other:?}"),
        };
        assert_eq!(pair.response.sse_event_count(), 2);
        assert_eq!(pair.response.sse_events[0].body_str(), "{\"ok\":true}");
    }

    #[test]
    fn compact_content_length_gzip_sse_completes_cleanly_with_trailing_bytes() {
        let mut aggregator = HttpConnectionAggregator::new();
        aggregator.set_compact_sse(true);
        let pid = 9108;
        let ssl_ptr = 0xE213;

        aggregator.process_request(ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: create_mock_ssl_event(pid, ssl_ptr),
            reassembled_body: None,
        });

        let plain =
            b"data: {\"id\":\"cmpl-1\",\"choices\":[{\"delta\":{\"content\":\"hello\"}}]}\n\n";
        let compressed = gzip_sse(plain);
        let split = compressed.len() / 2;

        let first = create_mock_ssl_event_with_buf(pid, ssl_ptr, compressed[..split].to_vec(), 0);
        let mut headers = HashMap::new();
        headers.insert("content-type".to_string(), "text/event-stream".to_string());
        headers.insert("content-encoding".to_string(), "gzip".to_string());
        headers.insert(
            "content-length".to_string(),
            format!(" {} ", compressed.len()),
        );
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: split,
            source_event: first,
        };
        assert!(aggregator.process_response(response).is_none());

        let mut tail = compressed[split..].to_vec();
        tail.extend_from_slice(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n");
        let second = raw_frag(pid, ssl_ptr, tail);
        let pair = match aggregator.process_raw_body_data(&second) {
            Some(AggregatedResult::SseComplete(pair)) => pair,
            other => {
                panic!("expected SseComplete without ProtocolError abandonment, got {other:?}")
            }
        };
        assert_eq!(aggregator.active_connections(), 0);
        assert_eq!(pair.response.captured_sse_event_count, Some(1));
        assert!(
            pair.response
                .sse_events
                .iter()
                .any(|e| e.body_str().contains("hello"))
        );
    }

    #[test]
    fn rfc9112_content_length_and_final_transfer_coding_validation() {
        assert_eq!(
            HttpConnectionAggregator::parse_content_length("42"),
            Some(42)
        );
        assert_eq!(
            HttpConnectionAggregator::parse_content_length(" 42 , 42 "),
            Some(42)
        );
        assert_eq!(
            HttpConnectionAggregator::parse_content_length("42, 99"),
            None,
            "conflicting Content-Length values must be rejected"
        );
        assert_eq!(
            HttpConnectionAggregator::parse_content_length("+42"),
            None,
            "signed Content-Length must be rejected"
        );
        assert_eq!(HttpConnectionAggregator::parse_content_length("42, "), None);

        let make_resp = |headers: HashMap<String, String>| ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers,
            body_offset: 0,
            body_len: 0,
            source_event: create_mock_ssl_event(9109, 0xE214),
        };
        assert!(!HttpConnectionAggregator::is_chunked_response(&make_resp(
            HashMap::from([("transfer-encoding".into(), "chunked, gzip".into())])
        )));
        assert!(HttpConnectionAggregator::is_chunked_response(&make_resp(
            HashMap::from([("transfer-encoding".into(), "gzip, chunked".into())])
        )));
        assert_eq!(
            HttpConnectionAggregator::response_content_length(&make_resp(HashMap::from([(
                "content-length".into(),
                "128, 128".into(),
            )]))),
            Some(128)
        );
        assert_eq!(
            HttpConnectionAggregator::response_content_length(&make_resp(HashMap::from([(
                "content-length".into(),
                "128, 256".into(),
            )]))),
            None
        );
    }

    #[test]
    fn single_read_compressed_sse_exceeding_limit_abandons_as_over_budget() {
        let mut aggregator = HttpConnectionAggregator::new();
        aggregator.max_sse_retained_bytes = 128;
        let pid = 9110;
        let ssl_ptr = 0xE215;

        aggregator.process_request(ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: create_mock_ssl_event(pid, ssl_ptr),
            reassembled_body: None,
        });

        let payload = format!(
            "data: {{\"text\":\"{}\"}}\n\ndata: [DONE]\n\n",
            (0..256).map(|i| format!("{i:02x}")).collect::<String>()
        );
        let compressed = gzip_sse(payload.as_bytes());
        assert!(
            compressed.len() > 128,
            "fixture must exceed configured 128-byte limit (got {})",
            compressed.len()
        );

        let resp_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, compressed.clone(), 0);
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers: HashMap::from([
                ("content-type".to_string(), "text/event-stream".to_string()),
                ("content-encoding".to_string(), "gzip".to_string()),
                ("content-length".to_string(), compressed.len().to_string()),
            ]),
            body_offset: 0,
            body_len: compressed.len(),
            source_event: resp_event,
        };

        assert!(
            aggregator.process_response(response).is_none(),
            "over-budget single-read compressed SSE must not bypass limit and return SseComplete"
        );
        let ready = aggregator.take_ready();
        assert!(
            matches!(
                ready.as_slice(),
                [AggregatedResult::Abandoned {
                    reason: crate::aggregator::RemoveReason::OverBudget,
                    ..
                }]
            ),
            "expected OverBudget abandonment, got {ready:?}"
        );
    }

    #[test]
    fn single_read_zstd_expansion_exceeding_sse_limit_abandons_as_over_budget() {
        let mut aggregator = HttpConnectionAggregator::new();
        aggregator.max_sse_retained_bytes = 1024 * 1024;
        let pid = 9111;
        let ssl_ptr = 0xE216;

        aggregator.process_request(ParsedRequest {
            method: "POST".to_string(),
            path: "/v1/messages".to_string(),
            version: 11,
            headers: HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: create_mock_ssl_event(pid, ssl_ptr),
            reassembled_body: None,
        });

        // Highly compressible SSE payload: tiny on the wire, > 1 MiB once expanded.
        let plain = format!(
            "data: {{\"text\":\"{}\"}}\n\ndata: [DONE]\n\n",
            "a".repeat(1200 * 1024)
        );
        let compressed = zstd::stream::encode_all(plain.as_bytes(), 3).unwrap();
        assert!(
            compressed.len() < 64 * 1024,
            "wire payload must fit easily under 1 MiB (got {})",
            compressed.len()
        );

        let resp_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, compressed.clone(), 0);
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers: HashMap::from([
                ("content-type".to_string(), "text/event-stream".to_string()),
                ("content-encoding".to_string(), "zstd".to_string()),
                ("content-length".to_string(), compressed.len().to_string()),
            ]),
            body_offset: 0,
            body_len: compressed.len(),
            source_event: resp_event,
        };

        assert!(
            aggregator.process_response(response).is_none(),
            "expanded single-read zstd stream must not bypass retained-byte limit"
        );
        let ready = aggregator.take_ready();
        assert!(
            matches!(
                ready.as_slice(),
                [AggregatedResult::Abandoned {
                    reason: crate::aggregator::RemoveReason::OverBudget,
                    ..
                }]
            ),
            "expected OverBudget abandonment for expanded zstd stream, got {ready:?}"
        );
    }

    #[test]
    fn conflicting_content_length_abandons_sse_as_protocol_error_in_both_modes() {
        for (idx, compact) in [false, true].into_iter().enumerate() {
            let mut aggregator = HttpConnectionAggregator::new();
            aggregator.set_compact_sse(compact);
            let pid = 9112 + idx as u32;
            let ssl_ptr = 0xE220 + idx as u64;

            aggregator.process_request(ParsedRequest {
                method: "POST".to_string(),
                path: "/v1/chat/completions".to_string(),
                version: 11,
                headers: HashMap::new(),
                body_offset: 0,
                body_len: 0,
                source_event: create_mock_ssl_event(pid, ssl_ptr),
                reassembled_body: None,
            });

            let body =
                b"data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\ndata: [DONE]\n\n";
            let resp_event = create_mock_ssl_event_with_buf(pid, ssl_ptr, body.to_vec(), 0);
            let response = ParsedResponse {
                version: 11,
                status_code: 200,
                reason: "OK".to_string(),
                headers: HashMap::from([
                    ("content-type".to_string(), "text/event-stream".to_string()),
                    ("content-length".to_string(), "64, 65".to_string()),
                ]),
                body_offset: 0,
                body_len: body.len(),
                source_event: resp_event,
            };

            assert!(
                aggregator.process_response(response).is_none(),
                "conflicting Content-Length must never emit SseComplete (compact={compact})"
            );
            let ready = aggregator.take_ready();
            assert!(
                matches!(
                    ready.as_slice(),
                    [AggregatedResult::Abandoned {
                        reason: crate::aggregator::RemoveReason::ProtocolError,
                        ..
                    }]
                ),
                "expected ProtocolError abandonment (compact={compact}), got {ready:?}"
            );
        }
    }
}
