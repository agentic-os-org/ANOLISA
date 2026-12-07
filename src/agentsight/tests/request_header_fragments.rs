#![cfg(target_os = "linux")]

mod common;

use agentsight::aggregator::{AggregatedResult, Aggregator};
use agentsight::event::Event;
use agentsight::parser::{ParsedMessage, Parser};
use serde_json::json;

const MODEL: &str = "test-model";
const PROMPT: &str = "keep the complete prompt";

fn feed(
    aggregator: &mut Aggregator,
    rw: i32,
    bytes: &[u8],
    timestamp: u64,
) -> Vec<AggregatedResult> {
    let mut event = common::make_ssl_event(123, 0x123, rw, bytes.to_vec(), "fixture");
    event.timestamp_ns = timestamp;
    aggregator.process_result(Parser::new().parse_event(Event::Ssl(event)))
}

fn request() -> Vec<u8> {
    common::make_openai_request_bytes(MODEL, PROMPT, false)
}

fn headers_end(request: &[u8]) -> usize {
    request
        .windows(4)
        .position(|part| part == b"\r\n\r\n")
        .unwrap()
        + 4
}

fn respond(aggregator: &mut Aggregator, rw: i32) -> Vec<AggregatedResult> {
    let response = common::make_openai_json_response_bytes("response", MODEL, "ok", 5, 3);
    feed(aggregator, rw, &response, 1000)
}

fn assert_pair(aggregator: &mut Aggregator, response_rw: i32, context: &str) {
    let results = respond(aggregator, response_rw);
    let [AggregatedResult::HttpComplete(pair)] = results.as_slice() else {
        panic!("{context}: expected HttpComplete, got {results:?}");
    };
    assert_eq!(pair.request.source_event.timestamp_ns, 1, "{context}");
    assert_eq!(pair.request.path, "/v1/chat/completions");
    assert_eq!(
        pair.request.json_body(),
        Some(json!({
            "model": MODEL,
            "messages": [{"role": "user", "content": PROMPT}],
            "stream": false
        })),
        "{context}"
    );
}

#[test]
fn complete_request_is_paired() {
    let mut aggregator = Aggregator::new();
    assert!(feed(&mut aggregator, 1, &request(), 1).is_empty());
    assert_pair(&mut aggregator, 0, "complete request");
}

#[test]
fn split_at_each_header_boundary_is_paired() {
    let request = request();
    for split in 1..headers_end(&request) {
        let mut aggregator = Aggregator::new();
        assert!(feed(&mut aggregator, 1, &request[..split], 1).is_empty());
        assert!(feed(&mut aggregator, 1, &request[split..], 2).is_empty());
        assert_pair(&mut aggregator, 0, &format!("header split at byte {split}"));
    }
}

#[test]
fn byte_at_a_time_request_is_paired() {
    let request = request();
    let mut aggregator = Aggregator::new();
    for (index, byte) in request.chunks(1).enumerate() {
        assert!(feed(&mut aggregator, 1, byte, index as u64 + 1).is_empty());
    }
    assert_pair(&mut aggregator, 0, "byte at a time");
}

#[test]
fn read_direction_request_header_can_look_like_sse() {
    let mut aggregator = Aggregator::new();
    let request = request();
    assert!(
        feed(
            &mut aggregator,
            0,
            b"POST /v1/chat/completions HTTP/1.1\r\ndata: fixture\r\n",
            1
        )
        .is_empty()
    );
    assert!(feed(&mut aggregator, 0, b"event: example\r\n", 2).is_empty());
    let rest = &request[request.iter().position(|&byte| byte == b'\n').unwrap() + 1..];
    assert!(feed(&mut aggregator, 0, rest, 3).is_empty());
    assert_pair(
        &mut aggregator,
        1,
        "read-side SSE-looking request fragments",
    );
}

#[test]
fn reverse_flow_does_not_join_pending_request() {
    let mut aggregator = Aggregator::new();
    let request = request();
    assert!(feed(&mut aggregator, 1, &request[..2], 1).is_empty());
    assert!(feed(&mut aggregator, 0, b"reverse-flow bytes", 2).is_empty());
    assert!(feed(&mut aggregator, 1, &request[2..], 3).is_empty());
    assert_pair(
        &mut aggregator,
        0,
        "opposite direction between request fragments",
    );
}

fn h2_frame(kind: u8, flags: u8, payload: &[u8]) -> Vec<u8> {
    let mut frame = (payload.len() as u32).to_be_bytes()[1..].to_vec();
    frame.extend_from_slice(&[kind, flags, 0, 0, 0, 1]);
    frame.extend_from_slice(payload);
    frame
}

#[test]
fn http2_continuations_do_not_start_pending_http1_headers() {
    for split in [1, 4, 8] {
        let parser = Parser::new();
        let mut aggregator = Aggregator::new();
        let capture = |aggregator: &mut Aggregator, rw, bytes: &[u8], timestamp| {
            let mut event = common::make_ssl_event(123, 0x123, rw, bytes.to_vec(), "fixture");
            event.timestamp_ns = timestamp;
            aggregator.process_result(parser.parse_event(Event::Ssl(event)))
        };

        let request_headers = hpack::Encoder::new().encode([
            (b":method".as_slice(), b"GET".as_slice()),
            (b":path".as_slice(), b"/".as_slice()),
        ]);
        assert!(capture(&mut aggregator, 1, &h2_frame(1, 5, &request_headers), 1).is_empty());
        assert!(capture(&mut aggregator, 0, &h2_frame(1, 4, &[0x88]), 2).is_empty()); // :status 200
        let body = b"GET payload split across captures";
        let data = h2_frame(0, 1, body);
        assert!(capture(&mut aggregator, 0, &data[..9], 3).is_empty());
        assert!(capture(&mut aggregator, 0, &data[9..9 + split], 4).is_empty());
        assert!(!aggregator.http().has_pending());
        let results = capture(&mut aggregator, 0, &data[9 + split..], 5);
        let [AggregatedResult::Http2StreamComplete(stream)] = results.as_slice() else {
            panic!("prefix of {split} bytes: expected completed HTTP/2 stream, got {results:?}");
        };
        assert_eq!(stream.response_body(), body);

        let request = request();
        assert!(capture(&mut aggregator, 0, &request[..10], 6).is_empty());
        assert!(capture(&mut aggregator, 0, &request[10..], 7).is_empty());
        let response = common::make_openai_json_response_bytes("response", MODEL, "ok", 5, 3);
        let results = capture(&mut aggregator, 1, &response, 8);
        let [AggregatedResult::HttpComplete(pair)] = results.as_slice() else {
            panic!("expected an HTTP/1 pair after SSL pointer reuse, got {results:?}");
        };
        assert_eq!(pair.request.source_event.timestamp_ns, 6);
        assert_eq!(pair.request.json_body().unwrap()["model"], MODEL);
    }
}

#[test]
fn header_limit_excludes_body_bytes_from_the_final_capture() {
    const HEADER_LIMIT: usize = 64 * 1024;
    let request = request();
    let request_line_end = request.iter().position(|&byte| byte == b'\n').unwrap() + 1;
    let mut prefix = request[..request_line_end].to_vec();
    prefix.extend_from_slice(b"X-Padding: ");
    let mut tail = b"\r\n".to_vec();
    tail.extend_from_slice(&request[request_line_end..]);
    let fixed_headers = headers_end(&request) + b"X-Padding: \r\n".len();

    for extra in 0..=1 {
        let mut aggregator = Aggregator::new();
        assert!(feed(&mut aggregator, 1, &prefix, 1).is_empty());
        let padding = vec![b'x'; HEADER_LIMIT + extra - fixed_headers];
        for chunk in padding.chunks(4096) {
            assert!(feed(&mut aggregator, 1, chunk, 2).is_empty());
        }
        assert!(feed(&mut aggregator, 1, &tail, 3).is_empty());
        if extra == 0 {
            assert_pair(
                &mut aggregator,
                0,
                "headers at the limit, with coalesced body",
            );
        } else {
            assert!(!aggregator.http().has_pending());
            assert!(matches!(
                respond(&mut aggregator, 0).as_slice(),
                [AggregatedResult::ResponseOnly { .. }]
            ));
        }
    }
}

#[test]
fn complete_request_replaces_pending_request_prefix() {
    let request = request();
    for (label, prefix) in [
        ("single-byte method prefix", b"G".as_slice()),
        (
            "abandoned partial request headers",
            b"POST /abandoned HTTP/1.1\r\nHost: stale.example\r\n".as_slice(),
        ),
    ] {
        let mut aggregator = Aggregator::new();
        assert!(feed(&mut aggregator, 1, prefix, 1).is_empty(), "{label}");
        assert!(aggregator.http().has_pending(), "{label}");
        assert!(feed(&mut aggregator, 1, &request, 2).is_empty(), "{label}");

        let results = respond(&mut aggregator, 0);
        let [AggregatedResult::HttpComplete(pair)] = results.as_slice() else {
            panic!("{label}: expected HttpComplete, got {results:?}");
        };
        assert_eq!(pair.request.source_event.timestamp_ns, 2, "{label}");
        assert_eq!(pair.request.path, "/v1/chat/completions", "{label}");
        assert_ne!(
            pair.request.headers.get("host").map(String::as_str),
            Some("stale.example"),
            "{label}"
        );
        assert_eq!(
            pair.request.json_body(),
            Some(json!({
                "model": MODEL,
                "messages": [{"role": "user", "content": PROMPT}],
                "stream": false
            })),
            "{label}"
        );
    }
}

#[test]
fn untracked_gzip_matching_http2_frame_heuristic_falls_back_to_raw_data() {
    // Gzip magic 1f 8b 08 encodes a 24-bit frame length of 0x1f8b08 (2,067,208),
    // FLG 0x08 matches HTTP/2 WINDOW_UPDATE (ignored by Http2Parser::parse), and
    // zero MTIME clears the stream-id reserved bit.
    let payload_len = 0x1f_8b_08_usize;
    let mut payload = vec![0u8; 9 + payload_len];
    payload[0] = 0x1f;
    payload[1] = 0x8b;
    payload[2] = 0x08;
    payload[3] = 0x08;

    let parser = Parser::new();
    let event = common::make_ssl_event(123, 0x123, 0, payload, "fixture");
    assert!(event.is_http2_frame());

    let parsed = parser.parse_event(Event::Ssl(event));
    let [ParsedMessage::RawData(raw)] = parsed.messages.as_slice() else {
        panic!("expected RawData fallback, got {:?}", parsed.messages);
    };
    assert_eq!(raw.buf.len(), 9 + payload_len);

    // The heuristic miss must not leave HTTP/2 tracking behind for subsequent reads.
    let next = common::make_ssl_event(123, 0x123, 0, vec![0xab, 0xcd, 0xef], "fixture");
    let next_parsed = parser.parse_event(Event::Ssl(next));
    let [ParsedMessage::RawData(next_raw)] = next_parsed.messages.as_slice() else {
        panic!(
            "expected subsequent chunk to stay RawData, got {:?}",
            next_parsed.messages
        );
    };
    assert_eq!(next_raw.buf, vec![0xab, 0xcd, 0xef]);
}
