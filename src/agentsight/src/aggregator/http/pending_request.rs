//! Bounded assembly of initial HTTP/1 request headers across capture events.

use super::{ConnectionId, ConnectionState, HttpConnectionAggregator, MAX_HTTP_HEADER_BYTES};
use crate::aggregator::RemoveReason;
use crate::parser::http::{HttpParser, ParsedHttpMessage};
use crate::probes::sslsniff::SslEvent;
use std::rc::Rc;

fn starts_request(bytes: &[u8]) -> bool {
    !bytes.is_empty()
        && SslEvent::HTTP_REQUEST_METHODS
            .iter()
            .any(|method| bytes.starts_with(method) || method.starts_with(bytes))
}

fn starts_complete_request(bytes: &[u8], max_headers: usize) -> bool {
    if !SslEvent::HTTP_REQUEST_METHODS
        .iter()
        .any(|method| bytes.starts_with(method))
        || header_end(bytes).is_none()
    {
        return false;
    }
    let mut headers = vec![httparse::EMPTY_HEADER; max_headers.max(1)];
    let mut request = httparse::Request::new(&mut headers);
    matches!(request.parse(bytes), Ok(httparse::Status::Complete(_)))
        && request.method.is_some()
        && request.path.is_some()
        && request.version.is_some()
}

fn header_end(bytes: &[u8]) -> Option<usize> {
    memchr::memchr_iter(b'\n', bytes).find_map(|offset| {
        let rest = &bytes[offset + 1..];
        if rest.starts_with(b"\r\n") {
            Some(offset + 3)
        } else if rest.starts_with(b"\n") {
            Some(offset + 2)
        } else {
            None
        }
    })
}

fn append(
    source: &mut SslEvent,
    bytes: &[u8],
    max_body_bytes: usize,
) -> Result<bool, RemoveReason> {
    let len = source.buf.len();
    let take = bytes.len().min(MAX_HTTP_HEADER_BYTES - len);
    // Grow geometrically for small fragments, without reserving past the header cap.
    if len + take > source.buf.capacity() {
        let capacity = (len + take)
            .max(source.buf.capacity() * 2)
            .min(MAX_HTTP_HEADER_BYTES);
        source.buf.reserve_exact(capacity - len);
    }
    source.buf.extend_from_slice(&bytes[..take]);
    if !starts_request(&source.buf) {
        return Err(RemoveReason::ProtocolError);
    }
    // A new delimiter can start at most two bytes before this capture.
    let scan_start = len.saturating_sub(2);
    let Some(end) = header_end(&source.buf[scan_start..]) else {
        return if source.buf.len() == MAX_HTTP_HEADER_BYTES {
            Err(RemoveReason::OverBudget)
        } else {
            Ok(false)
        };
    };
    // Keep same-capture body bytes and one excess byte for the normal body-limit check.
    let limit = (scan_start + end)
        .saturating_add(max_body_bytes)
        .saturating_add(1);
    source.buf.truncate(limit);
    let tail = (bytes.len() - take).min(limit - source.buf.len());
    source.buf.extend_from_slice(&bytes[take..take + tail]);
    source.len = source.buf_size();
    Ok(true)
}

impl HttpConnectionAggregator {
    pub(crate) fn accepts_request_header_bytes(&self, event: &SslEvent) -> bool {
        if event.buf.is_empty() {
            return false;
        }
        match self.connections.peek(&ConnectionId::from_ssl_event(event)) {
            Some(ConnectionState::RequestHeadersPending { event: first }) => {
                first.rw == event.rw && !starts_complete_request(&event.buf, self.max_headers)
            }
            None | Some(ConnectionState::Idle) => {
                starts_request(&event.buf) && header_end(&event.buf).is_none()
            }
            _ => false,
        }
    }

    pub(super) fn process_request_header_bytes(&mut self, capture: &SslEvent) {
        let id = ConnectionId::from_ssl_event(capture);
        let (mut event, was_pending) = match self.connections.pop(&id) {
            Some(ConnectionState::RequestHeadersPending { event }) => (event, true),
            _ => (Rc::new(capture.metadata_only()), false),
        };
        let reason = match append(Rc::make_mut(&mut event), &capture.buf, self.max_body_bytes) {
            Ok(false) => {
                self.insert(id, ConnectionState::RequestHeadersPending { event });
                return;
            }
            Ok(true) => {
                if let Ok(ParsedHttpMessage::Request(request)) =
                    HttpParser::with_max_headers(self.max_headers).parse(Rc::clone(&event))
                {
                    // The prefix was popped. The typed request is a transition within this flow.
                    self.process_request(request);
                    return;
                }
                RemoveReason::ProtocolError
            }
            Err(reason) => reason,
        };
        if was_pending {
            // Restore the already admitted entry so normal removal can release its accounting.
            self.connections
                .put(id, ConnectionState::RequestHeadersPending { event });
            self.abandon(&id, reason);
        } else {
            self.cleanup(&id);
        }
    }
}
