//! SSE framing retains an unfinished event and reduced output instead of TLS history.

use super::chunk_stream::ChunkStream;
use super::sse_reduce::SseReducer;
use crate::parser::http::ParsedResponse;
use crate::parser::sse::ParsedSseEvent;
use crate::parser::sse::parser::SseFrame;
use crate::probes::sslsniff::SslEvent;
use crate::utils::stream_decode::StreamDecoder;
use std::io;

#[derive(Debug)]
pub(crate) struct SseStream {
    chunks: Option<ChunkStream>,
    decoder: StreamDecoder,
    lines: Lines,
    remaining: Option<usize>,
    source: SslEvent,
    pub(super) last_timestamp_ns: u64,
}

#[derive(Debug)]
struct Lines {
    pending: Vec<u8>,
    scan: usize,
    line_start: usize,
    reducer: SseReducer,
    limit: usize,
    at_start: bool,
    done: bool,
}

impl Lines {
    fn feed(&mut self, bytes: &[u8], source: &SslEvent) -> io::Result<()> {
        self.pending.extend_from_slice(bytes);
        let mut consumed = 0;
        let result = (|| {
            while self.scan < self.pending.len() {
                let Some(offset) = memchr::memchr2(b'\r', b'\n', &self.pending[self.scan..]) else {
                    self.scan = self.pending.len();
                    break;
                };
                let pos = self.scan + offset;
                if self.pending[pos] == b'\r' && pos + 1 == self.pending.len() {
                    self.scan = pos;
                    break;
                }
                let end = pos
                    + 1
                    + usize::from(
                        self.pending[pos] == b'\r' && self.pending.get(pos + 1) == Some(&b'\n'),
                    );
                self.scan = end;
                let blank = pos == self.line_start;
                self.line_start = end;
                if blank {
                    if end - consumed > self.limit {
                        return Err(io::Error::new(
                            io::ErrorKind::OutOfMemory,
                            "SSE event exceeds byte limit",
                        ));
                    }
                    let frame = SseFrame::parse(&self.pending[consumed..end], self.at_start);
                    self.at_start = false;
                    consumed = end;
                    if let Some(frame) = frame {
                        self.done |= self.reducer.push(frame, source);
                        if self.reducer.retained_bytes() > self.limit {
                            return Err(io::Error::new(
                                io::ErrorKind::OutOfMemory,
                                "reduced SSE output exceeds byte limit",
                            ));
                        }
                    }
                }
            }
            Ok(())
        })();
        if consumed != 0 {
            self.pending.drain(..consumed);
            self.scan -= consumed;
            self.line_start -= consumed;
            if self.pending.is_empty() && self.pending.capacity() > 64 * 1024 {
                self.pending = Vec::new();
            }
        }
        result?;
        if self.pending.len() > self.limit {
            return Err(io::Error::new(
                io::ErrorKind::OutOfMemory,
                "unfinished SSE event exceeds byte limit",
            ));
        }
        Ok(())
    }
}

impl SseStream {
    pub(crate) fn new(response: &ParsedResponse, limit: usize) -> io::Result<Self> {
        let chunks = super::HttpConnectionAggregator::is_chunked_response(response);
        // RFC 9112 §6.3: Transfer-Encoding overrides Content-Length, repeated
        // identical decimal Content-Length values share one length, and invalid
        // or conflicting Content-Length headers fail framing immediately.
        let remaining = super::HttpConnectionAggregator::response_content_length_checked(response)
            .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
        let body = match remaining {
            Some(expected) => &response.body()[..response.body().len().min(expected)],
            None => response.body(),
        };
        let encoding = response.content_encoding().or_else(|| {
            if body.starts_with(&[0x1f, 0x8b]) {
                Some("gzip")
            } else if body.starts_with(&[0x28, 0xb5, 0x2f, 0xfd]) {
                Some("zstd")
            } else {
                None
            }
        });
        Ok(Self {
            source: response.source_event.metadata_only(),
            chunks: chunks.then(ChunkStream::default),
            decoder: StreamDecoder::new(encoding, limit)?,
            lines: Lines {
                pending: Vec::new(),
                scan: 0,
                line_start: 0,
                reducer: SseReducer::default(),
                limit,
                at_start: true,
                done: false,
            },
            remaining,
            last_timestamp_ns: response.source_event.timestamp_ns,
        })
    }

    pub(crate) fn feed(&mut self, bytes: &[u8], source: &SslEvent) -> io::Result<()> {
        self.last_timestamp_ns = source.timestamp_ns;
        let bytes = if let Some(remaining) = self.remaining.as_mut() {
            let take = bytes.len().min(*remaining);
            *remaining -= take;
            &bytes[..take]
        } else {
            bytes
        };
        let Self {
            chunks,
            decoder,
            lines,
            ..
        } = self;
        let mut consume = |data: &[u8]| {
            decoder.feed(data, |decoded| {
                for fragment in decoded.chunks(16 * 1024) {
                    lines.feed(fragment, source)?;
                }
                Ok(())
            })
        };
        if !bytes.is_empty() {
            if let Some(chunks) = chunks {
                chunks.feed(bytes, &mut consume)?;
            } else {
                consume(bytes)?;
            }
        }
        if self.chunks.as_ref().is_some_and(ChunkStream::done) || self.remaining == Some(0) {
            self.finish(source)?;
        }
        Ok(())
    }

    pub(crate) fn finish(&mut self, source: &SslEvent) -> io::Result<()> {
        if !self.lines.pending.is_empty() {
            self.lines.feed(b"\n\n", source)?;
        }
        Ok(())
    }

    /// 保留完整 SSE 帧，同时复用有界的跨记录组帧逻辑。
    pub(crate) fn retain_raw_events(&mut self) {
        self.lines.reducer.retain_raw = true;
    }

    /// Respect an explicit DashScope mode; otherwise retain compatible prefix detection.
    pub(crate) fn set_native_incremental(&mut self, enabled: Option<bool>) {
        self.lines.reducer.native_incremental = enabled;
    }

    /// 尚待接收的 Content-Length 字节数，用于重放同次读取中的下一条响应。
    pub(crate) fn remaining(&self) -> Option<usize> {
        self.remaining
    }

    pub(crate) fn done(&self) -> bool {
        self.lines.done
            || self.chunks.as_ref().is_some_and(ChunkStream::done)
            || self.remaining == Some(0)
    }

    pub(crate) fn payload_retained_bytes(&self) -> usize {
        self.lines.pending.capacity()
            + self.lines.reducer.retained_bytes()
            + self.chunks.as_ref().map_or(0, ChunkStream::retained_bytes)
    }

    pub(crate) fn retained_bytes(&self) -> usize {
        self.lines.pending.capacity()
            + self.lines.reducer.retained_bytes()
            + self.chunks.as_ref().map_or(0, ChunkStream::retained_bytes)
            + self.decoder.retained_bytes()
            + std::mem::size_of::<SslEvent>()
            + self.source.comm.capacity()
    }

    pub(crate) fn into_events(mut self) -> (Vec<ParsedSseEvent>, usize, u64) {
        let mut source = self.source.metadata_only();
        source.timestamp_ns = self.last_timestamp_ns;
        if let Err(error) = self.finish(&source) {
            log::warn!("Cannot fully finalize buffered SSE evidence: {error}");
        }
        let Self {
            decoder,
            chunks,
            lines,
            last_timestamp_ns,
            ..
        } = self;
        drop(decoder);
        drop(chunks);
        let Lines {
            reducer, pending, ..
        } = lines;
        drop(pending);
        let count = reducer.count;
        (reducer.into_events(), count, last_timestamp_ns)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::{Compression, write::GzEncoder};
    use std::collections::HashMap;
    use std::io::Write;
    use std::rc::Rc;

    fn ssl_event(ts: u64, bytes: &[u8]) -> Rc<SslEvent> {
        Rc::new(SslEvent {
            source: 0,
            timestamp_ns: ts,
            delta_ns: 0,
            pid: 4242,
            tid: 1,
            uid: 0,
            len: bytes.len() as u32,
            rw: 0,
            comm: "fixture".into(),
            buf: bytes.to_vec(),
            is_handshake: false,
            ssl_ptr: 0x1000,
        })
    }

    fn gzip_bytes(plain: &[u8]) -> Vec<u8> {
        let mut encoder = GzEncoder::new(Vec::new(), Compression::fast());
        encoder.write_all(plain).unwrap();
        encoder.finish().unwrap()
    }

    #[test]
    fn content_length_with_whitespace_clamps_trailing_pipelined_gzip_bytes() {
        let plain = b"data: {\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\ndata: [DONE]";
        let compressed = gzip_bytes(plain);
        let split = compressed.len() / 2;

        let mut headers = HashMap::new();
        headers.insert("content-type".into(), "text/event-stream".into());
        headers.insert("content-encoding".into(), "gzip".into());
        headers.insert("content-length".into(), format!("  {}  ", compressed.len()));
        let first = ssl_event(1_000, &compressed[..split]);
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".into(),
            headers,
            body_offset: 0,
            body_len: split,
            source_event: Rc::clone(&first),
        };

        let mut stream = SseStream::new(&response, 64 * 1024).unwrap();
        stream.retain_raw_events();
        stream.feed(response.body(), &first).unwrap();
        assert!(!stream.done(), "half body must not finish");

        let mut tail = compressed[split..].to_vec();
        tail.extend_from_slice(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n");
        let second = ssl_event(2_500, &tail);
        stream.feed(&tail, &second).unwrap();
        assert!(stream.done(), "trimmed Content-Length must complete stream");

        let (events, count, ts) = stream.into_events();
        assert_eq!(count, 2);
        assert_eq!(ts, 2_500);
        assert_eq!(events.len(), 2);
        assert_eq!(events[1].body_str(), "[DONE]");
    }

    #[test]
    fn content_length_zero_does_not_sniff_or_consume_pipelined_bytes() {
        let trailing = b"\x1f\x8bnot-a-body";
        let event = ssl_event(1_000, trailing);
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".into(),
            headers: HashMap::from([
                ("content-type".into(), "text/event-stream".into()),
                ("content-length".into(), "0".into()),
            ]),
            body_offset: 0,
            body_len: trailing.len(),
            source_event: Rc::clone(&event),
        };

        let mut stream = SseStream::new(&response, 64 * 1024).unwrap();
        stream.feed(response.body(), &event).unwrap();
        assert!(stream.done());
        let (events, count, _) = stream.into_events();
        assert_eq!(count, 0);
        assert!(events.is_empty());
    }

    #[test]
    fn non_chunked_transfer_encoding_overrides_content_length() {
        let body = b"data: hello\n\n";
        let event = ssl_event(1_000, body);
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".into(),
            headers: HashMap::from([
                ("content-type".into(), "text/event-stream".into()),
                ("transfer-encoding".into(), "identity".into()),
                ("content-length".into(), "4".into()),
            ]),
            body_offset: 0,
            body_len: body.len(),
            source_event: Rc::clone(&event),
        };

        let mut stream = SseStream::new(&response, 64 * 1024).unwrap();
        stream.retain_raw_events();
        stream.feed(response.body(), &event).unwrap();
        assert!(
            !stream.done(),
            "Transfer-Encoding must override Content-Length per RFC 9112"
        );
        let (events, _, _) = stream.into_events();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].body_str(), "hello");
    }

    #[test]
    fn conflicting_content_length_returns_invalid_data_error() {
        let body = b"data: [DONE]\n\n";
        let event = ssl_event(1_000, body);
        let response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".into(),
            headers: HashMap::from([
                ("content-type".into(), "text/event-stream".into()),
                ("content-length".into(), "64, 65".into()),
            ]),
            body_offset: 0,
            body_len: body.len(),
            source_event: event,
        };
        let err = SseStream::new(&response, 64 * 1024).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);
    }
}
