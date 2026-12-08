//! Stored Chat Completion operations must retain HTTP evidence without rebilling usage.
#![cfg(target_os = "linux")]

mod common;

use agentsight::aggregator::AggregatedResult;
use agentsight::analyzer::{AnalysisResult, Analyzer};
use agentsight::config::AgentsightConfig;
use agentsight::event::Event;
use agentsight::genai::{GenAIBuilder, GenAISemanticEvent};
use agentsight::parser::http::{HttpParser, ParsedHttpMessage};
use agentsight::pipeline_core::PipelineCore;
use agentsight::response_map::ResponseSessionMapper;
use serde_json::{Value, json};
use std::collections::HashMap;
use std::rc::Rc;

fn stored_completion() -> Value {
    json!({
        "id": "chatcmpl-stored", "object": "chat.completion", "created": 0,
        "model": "fixture-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Stored answer"},
            "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60}
    })
}

fn request(method: &str, path: &str) -> Vec<u8> {
    let body = if method == "POST" && path.contains("/chat/completions/") {
        json!({"metadata": {"purpose": "fixture"}}).to_string()
    } else if method == "POST" {
        json!({"model": "fixture-model", "messages": [{"role": "user", "content": "Fixture"}],
            "metadata": {"purpose": "fixture"}})
        .to_string()
    } else {
        String::new()
    };
    format!(
        "{method} {path} HTTP/1.1\r\nHost: api.example.test\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    )
    .into_bytes()
}

fn frame(kind: u8, flags: u8, payload: &[u8]) -> Vec<u8> {
    let len = payload.len() as u32;
    let mut bytes = vec![
        (len >> 16) as u8,
        (len >> 8) as u8,
        len as u8,
        kind,
        flags,
        0,
        0,
        0,
        1,
    ];
    bytes.extend_from_slice(payload);
    bytes
}

fn exchange(method: &str, path: &str, response: &Value, http2: bool) -> AggregatedResult {
    let mut core = PipelineCore::new(&AgentsightConfig::default(), Analyzer::new());
    let feed = |core: &mut PipelineCore, rw, bytes| {
        core.process_event(Event::Ssl(common::make_ssl_event(
            4242, 42, rw, bytes, "fixture",
        )))
    };
    let body = response.to_string();
    let response_bytes = if http2 {
        let headers = hpack::Encoder::new().encode([
            (b":method".as_slice(), method.as_bytes()),
            (b":path".as_slice(), path.as_bytes()),
            (b":scheme".as_slice(), b"https".as_slice()),
            (b":authority".as_slice(), b"api.example.test".as_slice()),
        ]);
        let request_frames = if method == "POST" {
            [
                frame(1, 4, &headers),
                frame(0, 1, br#"{"metadata":{"purpose":"fixture"}}"#),
            ]
            .concat()
        } else {
            frame(1, 5, &headers)
        };
        assert!(feed(&mut core, 1, request_frames).is_empty());
        let headers = hpack::Encoder::new().encode([
            (b":status".as_slice(), b"200".as_slice()),
            (b"content-type".as_slice(), b"application/json".as_slice()),
        ]);
        [frame(1, 4, &headers), frame(0, 1, body.as_bytes())].concat()
    } else {
        assert!(feed(&mut core, 1, request(method, path)).is_empty());
        format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
            body.len()
        )
        .into_bytes()
    };
    let mut completed = feed(&mut core, 0, response_bytes);
    assert_eq!(completed.len(), 1);
    completed.pop().unwrap()
}

fn assert_management(method: &str, path: &str, response: &Value) {
    for http2 in [false, true] {
        for owned in [false, true] {
            for retain_raw in [false, true] {
                let result = exchange(method, path, response, http2);
                let core = PipelineCore::new(&AgentsightConfig::default(), Analyzer::new());
                let metadata = AggregatedResult::Abandoned {
                    reason: agentsight::aggregator::RemoveReason::OverBudget,
                    partial: Box::new(result.clone()),
                };
                let metadata_analysis = core.analyze_aggregated(&metadata);
                let (metadata_output, metadata_pending) = GenAIBuilder::new().build_with_pending(
                    &metadata_analysis,
                    &ResponseSessionMapper::new(),
                    &HashMap::new(),
                );
                assert!(metadata_pending.is_none());
                assert!(
                    !metadata_output
                        .events
                        .iter()
                        .any(|e| matches!(e, GenAISemanticEvent::LLMCall(_)))
                );
                let analysis = if owned {
                    core.analyze_for_owned_delivery(result, retain_raw)
                } else {
                    core.analyze_aggregated(&result)
                };
                assert!(
                    analysis
                        .iter()
                        .any(|r| matches!(r, AnalysisResult::HttpContext(_)))
                );
                assert!(
                    !analysis.iter().any(|r| matches!(
                        r,
                        AnalysisResult::Token(_)
                            | AnalysisResult::Audit(_)
                            | AnalysisResult::Message(_)
                    )),
                    "management operation emitted inference analysis: {method} {path}, h2={http2}, owned={owned}, raw={retain_raw}"
                );
                let (output, pending) = GenAIBuilder::new().build_with_pending(
                    &analysis,
                    &ResponseSessionMapper::new(),
                    &HashMap::new(),
                );
                assert!(pending.is_none());
                assert!(
                    !output
                        .events
                        .iter()
                        .any(|e| matches!(e, GenAISemanticEvent::LLMCall(_)))
                );
            }
        }
    }
    let event = Rc::new(common::make_ssl_event(
        4242,
        42,
        1,
        request(method, path),
        "fixture",
    ));
    let ParsedHttpMessage::Request(parsed) = HttpParser::new().parse(event).unwrap() else {
        panic!("request fixture");
    };
    assert!(
        GenAIBuilder::new()
            .build_pending_from_request(
                &parsed,
                &agentsight::aggregator::ConnectionId {
                    pid: 4242,
                    ssl_ptr: 42
                },
                &ResponseSessionMapper::new(),
                &HashMap::new(),
            )
            .is_none(),
        "management operation emitted request-only pending record: {method} {path}"
    );
}

#[test]
fn stored_completion_retrieval_and_update_do_not_repeat_usage() {
    for prefix in ["/v1", "", "/compatible-mode/v1"] {
        for method in ["GET", "POST"] {
            assert_management(
                method,
                &format!("{prefix}/chat/completions/chatcmpl-stored?fixture=1"),
                &stored_completion(),
            );
        }
    }
}

#[test]
fn stored_completion_listing_messages_and_deletion_are_not_inference() {
    assert_management(
        "GET",
        "/v1/chat/completions?limit=20",
        &json!({"object": "list", "data": [stored_completion()]}),
    );
    assert_management(
        "GET",
        "/v1/chat/completions/chatcmpl-stored/messages",
        &json!({"object": "list", "data": []}),
    );
    assert_management(
        "DELETE",
        "/v1/chat/completions/chatcmpl-stored",
        &json!({"id": "chatcmpl-stored", "object": "chat.completion.deleted", "deleted": true}),
    );
}

#[test]
fn ordinary_chat_creation_still_records_usage() {
    for path in [
        "/v1/chat/completions",
        "/chat/completions",
        "/compatible-mode/v1/chat/completions?fixture=1",
        "/v1/chat/completions?next=/v1/responses/resp_fixture",
        "/compatible-mode/v1/chat/completions?next=/v1/responses/resp_fixture",
    ] {
        let analysis = Analyzer::new().analyze_aggregated(&exchange(
            "POST",
            path,
            &stored_completion(),
            false,
        ));
        assert!(analysis.iter().any(|r| matches!(r, AnalysisResult::Token(token) if token.input_tokens == 50 && token.output_tokens == 10)));
        assert!(
            analysis
                .iter()
                .any(|r| matches!(r, AnalysisResult::Audit(_))),
            "{path}"
        );
        let (output, _) = GenAIBuilder::new().build_with_pending(
            &analysis,
            &ResponseSessionMapper::new(),
            &HashMap::new(),
        );
        assert_eq!(
            output
                .events
                .iter()
                .filter(|e| matches!(e, GenAISemanticEvent::LLMCall(_)))
                .count(),
            1
        );
    }
}
