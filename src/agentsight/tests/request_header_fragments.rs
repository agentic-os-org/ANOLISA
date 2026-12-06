#![cfg(target_os = "linux")]

mod common;

use agentsight::aggregator::{AggregatedResult, Aggregator};
use agentsight::event::Event;
use agentsight::parser::Parser;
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
