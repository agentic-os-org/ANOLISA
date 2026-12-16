//! 保存 HTTP/1 消息边界之后的请求字节，按响应顺序重放并共享连接资源预算。

use super::{ConnectionId, ConnectionState, HttpConnectionAggregator};
use crate::aggregator::{AggregatedResult, RemoveReason};
use crate::parser::http::{HttpParser, ParsedHttpMessage, ParsedRequest, ParsedResponse};
use crate::probes::sslsniff::SslEvent;
use std::collections::VecDeque;
use std::rc::Rc;

pub(super) fn capture_slice(source: &SslEvent, bytes: &[u8]) -> SslEvent {
    let mut event = source.metadata_only();
    event.buf = bytes.to_vec();
    event.len = event.buf.len() as u32;
    event
}

pub(super) fn request_tail(request: &ParsedRequest) -> Option<SslEvent> {
    if request.headers.contains_key("transfer-encoding") {
        return None;
    }
    let length = request
        .headers
        .get("content-length")
        .and_then(|value| HttpConnectionAggregator::parse_content_length(value))?;
    let tail = request.body().get(length..)?;
    starts_request(tail).then(|| capture_slice(&request.source_event, tail))
}

fn starts_request(bytes: &[u8]) -> bool {
    !bytes.is_empty()
        && SslEvent::HTTP_REQUEST_METHODS
            .iter()
            .any(|method| bytes.starts_with(method) || method.starts_with(bytes))
}

pub(super) fn response_tail(response: &ParsedResponse) -> Option<SslEvent> {
    if super::pending_response::is_informational(response.status_code) {
        return None;
    }
    let length = HttpConnectionAggregator::response_content_length_checked(response).ok()??;
    let tail = response.body().get(length..)?;
    starts_response(tail).then(|| capture_slice(&response.source_event, tail))
}

pub(super) fn starts_response(bytes: &[u8]) -> bool {
    !bytes.is_empty() && (bytes.starts_with(b"HTTP/1.") || b"HTTP/1.".starts_with(bytes))
}

pub(super) fn retained_bytes(queue: &VecDeque<SslEvent>) -> usize {
    queue.capacity() * std::mem::size_of::<SslEvent>()
        + queue
            .iter()
            .map(|event| event.buf.capacity() + event.comm.capacity())
            .sum::<usize>()
}

impl HttpConnectionAggregator {
    pub(crate) fn accepts_pipelined_request_bytes(&self, event: &SslEvent) -> bool {
        self.pipelined
            .get(&ConnectionId::from_ssl_event(event))
            .and_then(|queue| queue.front())
            .is_some_and(|first| first.rw == event.rw)
    }

    pub(super) fn queue_pipelined(&mut self, event: SslEvent) {
        let id = ConnectionId::from_ssl_event(&event);
        if !self.connections.contains(&id) {
            return;
        }
        let queue = self.pipelined.entry(id).or_default();
        // 片段数也有界，防止大量单字节捕获绕过字节预算。
        let over = queue.len() >= 1024
            || retained_bytes(queue).saturating_add(event.buf.capacity()) > self.max_body_bytes;
        queue.push_back(event);
        self.refresh_retained(&id);
        if over {
            self.abandon(&id, RemoveReason::OverBudget);
        } else {
            self.touch(&id);
            self.enforce_connection_limits(&id);
        }
    }

    pub(super) fn replay_pipelined(&mut self, captures: VecDeque<SslEvent>) {
        for event in captures {
            self.replay_capture(event);
        }
    }

    pub(super) fn replay_capture(&mut self, event: SslEvent) {
        let pending_bytes: usize = self.replay_queue.iter().map(|event| event.buf.len()).sum();
        if pending_bytes.saturating_add(event.buf.len()) > self.max_body_bytes.saturating_mul(2) {
            let id = ConnectionId::from_ssl_event(&event);
            log::warn!("HTTP 重放缓冲超过连接预算 | conn={id:?}");
            self.abandon(&id, RemoveReason::OverBudget);
            self.replay_queue.clear();
            return;
        }
        self.replay_queue.push_back(event);
        if self.replaying {
            return;
        }
        // 多条同读响应按队列展开，不能随交换数量递归增长调用栈。
        self.replaying = true;
        while let Some(event) = self.replay_queue.pop_front() {
            self.replay_one(event);
        }
        self.replaying = false;
    }

    fn replay_one(&mut self, event: SslEvent) {
        if self.accepts_pipelined_request_bytes(&event) {
            self.queue_pipelined(event);
            return;
        }
        let id = ConnectionId::from_ssl_event(&event);
        let assembly_owns_bytes = self.accepts_request_header_bytes(&event)
            || self.accepts_response_bytes(&event)
            || self.accepts_compact_sse_bytes(&event)
            || matches!(self.connections.peek(&id), Some(ConnectionState::RequestBodyPending { request, .. }) if request.source_event.rw == event.rw);
        let ready_start = self.ready.len();
        let result = if assembly_owns_bytes {
            self.process_raw_body_data(&event)
        } else {
            match HttpParser::with_max_headers(self.max_headers).parse(Rc::new(event.clone())) {
                Ok(ParsedHttpMessage::Request(request)) => {
                    self.process_request(request);
                    None
                }
                Ok(ParsedHttpMessage::Response(response)) => self.process_response(response),
                Err(_) => self.process_raw_body_data(&event),
            }
        };
        if let Some(result) = result {
            self.ready.insert(ready_start, result);
        }
    }

    pub(super) fn response_remaining(&self, event: &SslEvent) -> Option<usize> {
        let id = ConnectionId::from_ssl_event(event);
        match self.connections.peek(&id)? {
            ConnectionState::SseActive {
                response_headers,
                compressed_buffer,
                ..
            } if response_headers.source_event.rw == event.rw => {
                if let Some(stream) = self.sse_streams.peek(&id) {
                    stream.remaining()
                } else {
                    let expected =
                        Self::response_content_length_checked(response_headers).ok()??;
                    Some(expected.saturating_sub(compressed_buffer.as_ref()?.len()))
                }
            }
            ConnectionState::ResponsePending {
                assembly:
                    super::pending_response::PendingResponse::Body {
                        response,
                        framing: super::pending_response::Framing::Length(length),
                        ..
                    },
                ..
            } if response.source_event.rw == event.rw => {
                Some(length.saturating_sub(response.body_len))
            }
            _ => None,
        }
    }

    pub(super) fn abandon_pipelined(&mut self, id: &ConnectionId, reason: RemoveReason) {
        let Some(mut captures) = self.pipelined.remove(id) else {
            return;
        };
        let Some(mut source) = captures.pop_front() else {
            return;
        };
        for event in captures {
            source.buf.extend_from_slice(&event.buf);
        }
        source.len = source.buf.len() as u32;
        loop {
            let Ok(ParsedHttpMessage::Request(mut request)) =
                HttpParser::with_max_headers(self.max_headers).parse(Rc::new(source))
            else {
                break;
            };
            let tail = request_tail(&request);
            if let Some(length) = request
                .headers
                .get("content-length")
                .and_then(|value| Self::parse_content_length(value))
            {
                request.body_len = request.body_len.min(length);
            }
            if reason.metadata_only() {
                super::lifecycle::metadata_request(&mut request);
            }
            self.ready.push(AggregatedResult::Abandoned {
                reason,
                partial: Box::new(AggregatedResult::RequestOnly {
                    connection_id: *id,
                    request,
                }),
            });
            let Some(tail) = tail else { break };
            source = tail;
        }
    }
}
