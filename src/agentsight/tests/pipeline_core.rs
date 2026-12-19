//! Verify capture configuration, owned delivery, and maintenance without eBPF attachments.

#![cfg(target_os = "linux")]

mod common;

use agentsight::aggregator::{AggregatedResult, RemoveReason};
use agentsight::analyzer::Analyzer;
use agentsight::config::{AgentsightConfig, DEFAULT_MAX_HEADERS};
use agentsight::event::Event;
use agentsight::genai::{GenAIBuilder, GenAISemanticEvent};
use agentsight::pipeline_core::PipelineCore;
use agentsight::response_map::ResponseSessionMapper;
use std::collections::HashMap;
use std::time::{Duration, Instant};

fn feed(core: &mut PipelineCore, rw: i32, bytes: Vec<u8>) -> Vec<AggregatedResult> {
    core.process_event(Event::Ssl(common::make_ssl_event(
        4242, 0x4242, rw, bytes, "fixture",
    )))
}

#[test]
fn configured_header_cap_reaches_initial_and_interim_response_parsing() {
    let config = AgentsightConfig {
        max_headers: DEFAULT_MAX_HEADERS + 8,
        ..Default::default()
    };
    let mut core = PipelineCore::new(&config, Analyzer::new());
    let extra = (0..DEFAULT_MAX_HEADERS)
        .map(|i| format!("X-Fixture-{i}: value\r\n"))
        .collect::<String>();
    let request = format!(
        "POST /v1/chat/completions HTTP/1.1\r\nHost: fixture.test\r\nContent-Length: 2\r\n{extra}\r\n{{}}"
    );
    assert!(feed(&mut core, 1, request.into_bytes()).is_empty());
    let response = format!(
        "HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n{extra}\r\n{{}}"
    );
    let results = feed(&mut core, 0, response.into_bytes());
    let [AggregatedResult::HttpComplete(pair)] = results.as_slice() else {
        panic!("expected the final response, got {results:?}");
    };
    assert_eq!(pair.request.headers.len(), DEFAULT_MAX_HEADERS + 2);
    assert_eq!(pair.response.parsed.status_code, 200);
    assert_eq!(pair.response.parsed.headers.len(), DEFAULT_MAX_HEADERS + 2);
    assert_eq!(pair.response.body(), b"{}");
    assert!(core.drain_pending().is_empty());
}

#[test]
fn sse_retention_modes_preserve_semantic_delivery() {
    check_sse_delivery(false, false);
    check_sse_delivery(true, false);
}

#[test]
fn compact_sse_reassembles_fragmented_usage() {
    check_sse_delivery(false, true);
}

fn check_sse_delivery(retain_raw: bool, fragmented: bool) {
    let mut config = AgentsightConfig::default();
    config.runtime_limits.retain_raw_sse = retain_raw;
    let mut core = PipelineCore::new(&config, Analyzer::new());
    assert!(
        feed(
            &mut core,
            1,
            common::make_openai_request_bytes("fixture-model", "hello", true)
        )
        .is_empty()
    );
    assert!(feed(&mut core, 0, common::make_openai_sse_response_headers()).is_empty());
    let chunk = common::make_openai_sse_chunk("fixture-call", "fixture-model", "reply", 12, 8);
    let mut results = if fragmented {
        let split = chunk.len() / 2;
        assert!(feed(&mut core, 0, chunk[..split].to_vec()).is_empty());
        feed(&mut core, 0, chunk[split..].to_vec())
    } else {
        feed(&mut core, 0, chunk)
    };
    results.extend(feed(&mut core, 0, common::make_sse_done()));
    assert_eq!(results.len(), 1);
    let analysis = core.analyze_for_owned_delivery(results.pop().unwrap(), retain_raw);
    let (output, _) = GenAIBuilder::new().build_with_pending(
        &analysis,
        &ResponseSessionMapper::new(),
        &HashMap::new(),
    );
    let [GenAISemanticEvent::LLMCall(call)] = output.events.as_slice() else {
        panic!("expected one semantic call");
    };
    assert_eq!(call.model, "fixture-model");
    assert!(call.response.streamed);
    assert_eq!(call.token_usage.as_ref().unwrap().total_tokens, 20);
    assert_eq!(call.response.raw_body.is_some(), retain_raw);
    let response = serde_json::to_string(&call.response.messages).unwrap();
    assert!(response.contains("reply"));
    let late = feed(&mut core, 0, common::make_sse_done());
    // Unmatched tail bytes may retain response-only diagnostics, never a second call.
    assert!(
        late.iter()
            .all(|result| matches!(result, AggregatedResult::ResponseOnly { .. }))
    );
    for result in late {
        let analysis = core.analyze_for_owned_delivery(result, retain_raw);
        let (output, _) = GenAIBuilder::new().build_with_pending(
            &analysis,
            &ResponseSessionMapper::new(),
            &HashMap::new(),
        );
        assert!(
            !output
                .events
                .iter()
                .any(|event| matches!(event, GenAISemanticEvent::LLMCall(_)))
        );
    }
    assert!(core.drain_pending().is_empty());
}

fn pipelined_response(model: &str, gzip: bool) -> Vec<u8> {
    use std::io::Write;
    let mut body = common::make_openai_sse_chunk(&format!("call-{model}"), model, "reply", 10, 5);
    body.extend(common::make_sse_done());
    if gzip {
        let mut encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
        encoder.write_all(&body).unwrap();
        body = encoder.finish().unwrap();
    }
    let encoding = if gzip {
        "Content-Encoding: gzip\r\n"
    } else {
        ""
    };
    let mut bytes = format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n{encoding}Content-Length: {}\r\n\r\n", body.len()).into_bytes();
    bytes.extend(body);
    bytes
}

#[test]
fn pipelined_calls_preserve_each_request_response_and_usage() {
    for retain_raw in [false, true] {
        for gzip in [false, true] {
            for split_request in [0, 1, 2] {
                for split_response in [0, 5, 170, usize::MAX] {
                    let mut config = AgentsightConfig::default();
                    config.runtime_limits.retain_raw_sse = retain_raw;
                    let mut core = PipelineCore::new(&config, Analyzer::new());
                    let models = ["pipeline-a", "pipeline-b", "pipeline-c"];
                    let first = common::make_openai_request_bytes(models[0], "first", true);
                    let requests = [
                        first.clone(),
                        common::make_openai_request_bytes(models[1], "second", true),
                        common::make_openai_request_bytes(models[2], "third", true),
                    ]
                    .concat();
                    if split_request != 0 {
                        let cut = if split_request == 1 {
                            first.len() - 15
                        } else {
                            first.len() + 7
                        };
                        assert!(feed(&mut core, 1, requests[..cut].to_vec()).is_empty());
                        assert!(feed(&mut core, 1, requests[cut..].to_vec()).is_empty());
                    } else {
                        assert!(feed(&mut core, 1, requests).is_empty());
                    }
                    let responses = models.map(|model| pipelined_response(model, gzip));
                    let wire = responses.concat();
                    let cut = split_response.min(wire.len());
                    let mut results = feed(&mut core, 0, wire[..cut].to_vec());
                    results.extend(feed(&mut core, 0, wire[cut..].to_vec()));
                    assert_eq!(
                        results.len(),
                        3,
                        "raw={retain_raw}, gzip={gzip}, request_split={split_request}, response_split={cut}: {results:?}"
                    );
                    for (result, model) in results.into_iter().zip(models) {
                        let AggregatedResult::SseComplete(pair) = &result else {
                            panic!("每个交换都应完整配对: {result:?}")
                        };
                        assert_eq!(pair.request.json_body().unwrap()["model"], model);
                        let analysis = core.analyze_for_owned_delivery(result, retain_raw);
                        assert!(analysis.iter().any(|item| matches!(item, agentsight::analyzer::AnalysisResult::Token(token) if token.input_tokens == 10 && token.output_tokens == 5)));
                        assert!(analysis.iter().any(|item| matches!(
                            item,
                            agentsight::analyzer::AnalysisResult::Audit(_)
                        )));
                        let (output, _) = GenAIBuilder::new().build_with_pending(
                            &analysis,
                            &ResponseSessionMapper::new(),
                            &HashMap::new(),
                        );
                        let [GenAISemanticEvent::LLMCall(call)] = output.events.as_slice() else {
                            panic!("每个交换都应产生一条调用记录")
                        };
                        assert_eq!(call.model, model);
                        assert_eq!(call.token_usage.as_ref().unwrap().total_tokens, 15);
                    }
                    assert!(core.drain_pending().is_empty(), "队列必须随完成释放");
                }
            }
        }
    }
}

#[test]
fn pipelined_large_request_body_survives_replay_and_response_pairing() {
    let mut core = PipelineCore::new(&AgentsightConfig::default(), Analyzer::new());
    let prompt = "large prompt ".repeat(64 * 1024);
    let first = common::make_openai_request_bytes("first", "small", false);
    let second = common::make_openai_request_bytes("large", &prompt, false);
    assert!(feed(&mut core, 1, [first, second].concat()).is_empty());

    for (model, content) in [("first", "small"), ("large", prompt.as_str())] {
        let results = feed(
            &mut core,
            0,
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}".to_vec(),
        );
        let [AggregatedResult::HttpComplete(pair)] = results.as_slice() else {
            panic!("expected one completed HTTP exchange, got {results:?}");
        };
        let body = pair
            .request
            .json_body()
            .expect("retained JSON request body");
        assert_eq!(body["model"], model);
        assert_eq!(body["messages"][0]["content"], content);
        assert_eq!(pair.response.body(), b"{}");
    }
    assert!(core.drain_pending().is_empty());
}

#[test]
fn pipelined_request_suffix_can_arrive_after_the_previous_response() {
    let mut core = PipelineCore::new(&AgentsightConfig::default(), Analyzer::new());
    let first = common::make_openai_request_bytes("interleave-a", "first", true);
    let second = common::make_openai_request_bytes("interleave-b", "second", true);
    assert!(feed(&mut core, 1, [first, second[..7].to_vec()].concat()).is_empty());
    let results = feed(&mut core, 0, pipelined_response("interleave-a", false));
    assert!(
        matches!(results.as_slice(), [AggregatedResult::SseComplete(pair)] if pair.request.json_body().unwrap()["model"] == "interleave-a")
    );
    assert!(feed(&mut core, 1, second[7..].to_vec()).is_empty());
    let results = feed(&mut core, 0, pipelined_response("interleave-b", false));
    assert!(
        matches!(results.as_slice(), [AggregatedResult::SseComplete(pair)] if pair.request.json_body().unwrap()["model"] == "interleave-b")
    );
    assert!(core.drain_pending().is_empty());
}

#[test]
fn pipelined_pending_requests_are_not_lost_on_shutdown() {
    let mut core = PipelineCore::new(&AgentsightConfig::default(), Analyzer::new());
    let requests = ["pending-a", "pending-b", "pending-c"]
        .map(|model| common::make_openai_request_bytes(model, "pending", true))
        .concat();
    assert!(feed(&mut core, 1, requests).is_empty());
    let results = core.drain_pending();
    assert_eq!(results.len(), 3, "{results:?}");
    assert!(results.iter().all(|result| matches!(
        result,
        AggregatedResult::Abandoned {
            reason: RemoveReason::Shutdown,
            ..
        }
    )));
    assert!(core.drain_pending().is_empty());
}

#[test]
fn pipelined_queue_overflow_emits_diagnostics_and_releases_payloads() {
    let mut config = AgentsightConfig::default();
    config.runtime_limits.max_connection_body_bytes = 1024;
    let mut core = PipelineCore::new(&config, Analyzer::new());
    let requests = [
        common::make_openai_request_bytes("bounded-a", "small", true),
        common::make_openai_request_bytes("bounded-b", &"x".repeat(2000), true),
    ]
    .concat();
    let results = feed(&mut core, 1, requests);
    assert_eq!(results.len(), 2, "{results:?}");
    assert!(results.iter().all(|result| matches!(result, AggregatedResult::Abandoned { reason: RemoveReason::OverBudget, partial } if matches!(partial.as_ref(), AggregatedResult::RequestOnly { request, .. } if request.body().is_empty()))));
    assert!(core.drain_pending().is_empty());
}

#[test]
fn idle_maintenance_and_shutdown_return_unfinished_evidence_once() {
    for shutdown in [false, true] {
        let mut config = AgentsightConfig::default();
        config.runtime_limits.connection_hard_timeout_secs = 2;
        let mut core = PipelineCore::new(&config, Analyzer::new());
        assert!(
            feed(
                &mut core,
                1,
                common::make_openai_request_bytes("fixture-model", "unfinished", false)
            )
            .is_empty()
        );
        let now = Instant::now() + Duration::from_secs(3);
        let results = if shutdown {
            core.drain_pending()
        } else {
            core.tick(now)
        };
        let expected = if shutdown {
            RemoveReason::Shutdown
        } else {
            RemoveReason::HardTimeout
        };
        assert!(
            matches!(results.as_slice(), [AggregatedResult::Abandoned { reason, .. }] if *reason == expected)
        );
        assert!(!core.analyze_aggregated(&results[0]).is_empty());
        assert!(core.tick(now).is_empty());
        assert!(core.drain_pending().is_empty());
    }
}
