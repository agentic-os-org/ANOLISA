//! Continuation buffers retain usage until a whole SSE frame reaches storage.
#![cfg(target_os = "linux")]

use agentsight::analyzer::TokenRecord;
use agentsight::analyzer::token::TokenParser;
use agentsight::parser::sse::SSEParser;
use agentsight::{SqliteConfig, Storage};

#[test]
fn retained_multiline_frame_reaches_token_storage_once() {
    let dir = tempfile::tempdir().unwrap();
    let storage = Storage::with_sqlite_config(&SqliteConfig {
        base_path: dir.path().to_path_buf(),
        ..Default::default()
    })
    .unwrap();
    let first = SSEParser::parse_stream(
        "event: response.completed\ndata: {\ndata: \"type\":\"response.completed\",\n",
    );
    assert!(first.events.is_empty());
    let next = format!(
        "{}data: \"response\":{{\"usage\":{{\"input_tokens\":13,\"output_tokens\":7}}}}}}\n\n",
        first.remaining
    );
    let second = SSEParser::parse_stream(&next);
    assert_eq!(second.events.len(), 1);
    assert_eq!(
        second.events[0].event.as_deref(),
        Some("response.completed")
    );
    let payload: serde_json::Value = serde_json::from_str(&second.events[0].data).unwrap();
    assert_eq!(payload["type"], "response.completed");
    let usage = TokenParser::new()
        .parse_data(&second.events[0].data)
        .unwrap();
    assert_eq!((usage.input_tokens, usage.output_tokens), (13, 7));
    let mut record = TokenRecord::new(
        1,
        "fixture".into(),
        "openai".into(),
        usage.input_tokens,
        usage.output_tokens,
    );
    record.timestamp_ns = 10;
    storage.token().insert(&record).unwrap();
    let rows = storage.token().by_time_range(0, 20);
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].total_tokens(), 20);
}
