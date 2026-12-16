//! LLM API Message Format Parser
//!
//! This module provides structured parsing for LLM API request and response bodies.
//!
//! # Supported APIs
//!
//! ## OpenAI Chat Completions
//! - Endpoint: `/v1/chat/completions`, `/v1/completions`
//! - Request: model, messages, temperature, max_tokens, stream, etc.
//! - Response: id, choices, usage, model, etc.
//!
//! ## Anthropic Messages
//! - Endpoint: `/v1/messages`
//! - Request: model, messages, max_tokens, system, stream, etc.
//! - Response: id, content, usage, model, stop_reason, etc.
//!
//! # Example
//!
//! ```rust,ignore
//! use agentsight::analyzer::message::{MessageParser, ParsedApiMessage};
//!
//! let parser = MessageParser::new();
//!
//! // Parse based on API path
//! let path = "/v1/chat/completions";
//! let request_body: serde_json::Value = serde_json::from_str(request_json)?;
//! let response_body: serde_json::Value = serde_json::from_str(response_json)?;
//!
//! if let Some(parsed) = parser.parse_by_path(path, Some(&request_body), Some(&response_body)) {
//!     match parsed {
//!         ParsedApiMessage::OpenAICompletion { request, response } => {
//!             println!("OpenAI completion parsed");
//!         }
//!         ParsedApiMessage::AnthropicMessage { request, response } => {
//!             println!("Anthropic message parsed");
//!         }
//!     }
//! }
//! ```

mod anthropic;
pub mod gemini;
mod openai;
mod qoder;
mod responses_reasoning;
pub mod sysom;
pub mod types;

pub use anthropic::AnthropicParser;
pub use gemini::GeminiParser;
pub use openai::OpenAIParser;
pub(crate) use openai::ResponsesToolCalls;
pub(crate) use qoder::QoderCliParser;
pub(crate) use responses_reasoning::ResponsesReasoningReplay;
pub use sysom::SysomParser;
pub use types::*;

use crate::parser::sse::ParsedSseEvent;

/// Unified message format parser for multiple LLM providers
///
/// Provides a single entry point for parsing both OpenAI and Anthropic
/// API request/response bodies based on the API endpoint path.
pub struct MessageParser;

impl MessageParser {
    /// Create a new message parser
    pub fn new() -> Self {
        MessageParser
    }

    /// Parse request/response bodies based on API path
    ///
    /// Automatically detects the LLM provider based on the request path:
    /// - Paths containing `/v1/messages` → Anthropic
    /// - Paths containing `/v1/chat/completions` or `/v1/completions` → OpenAI
    /// - Paths containing `/api/v1/copilot/generate_copilot` → Aliyun SysOM
    /// # Arguments
    /// * `path` - The HTTP request path (e.g., "/v1/chat/completions")
    /// * `request_body` - Optional JSON body from the HTTP request
    /// * `response_body` - Optional JSON body from the HTTP response
    ///
    /// # Returns
    /// * `Some(ParsedApiMessage)` if the path matches a known provider and parsing succeeds
    /// * `None` if the path doesn't match or both bodies fail to parse
    ///
    /// # Example
    /// ```rust,ignore
    /// let parser = MessageParser::new();
    /// let parsed = parser.parse_by_path(
    ///     "/v1/chat/completions",
    ///     Some(&request_json),
    ///     Some(&response_json),
    /// );
    /// ```
    pub fn parse_by_path(
        &self,
        path: &str,
        request_body: Option<&serde_json::Value>,
        response_body: Option<&serde_json::Value>,
    ) -> Option<ParsedApiMessage> {
        // Try Anthropic first (more specific path)
        if AnthropicParser::matches_path(path) {
            let request = request_body.and_then(AnthropicParser::parse_request);
            let response = response_body.and_then(AnthropicParser::parse_response);

            // Return Some only if at least one was parsed
            if request.is_some() || response.is_some() {
                return Some(ParsedApiMessage::AnthropicMessage { request, response });
            }
        }

        // Try OpenAI
        if OpenAIParser::matches_path(path) {
            let request = request_body.and_then(OpenAIParser::parse_request);
            let response = response_body.and_then(OpenAIParser::parse_response);

            // Return Some only if at least one was parsed
            if request.is_some() || response.is_some() {
                return Some(ParsedApiMessage::OpenAICompletion { request, response });
            }
        }

        // Try Aliyun SysOM (AK/SK auth mode)
        if let Some(parsed) = self.parse_by_path_sysom_only(path, request_body, response_body) {
            return Some(parsed);
        }

        // Try Gemini. The model and the streaming action live in the URL, not
        // the body, so the path has to hand them to the parser.
        if let Some(model) = Self::gemini_model_from_path(path) {
            let streaming = Self::is_gemini_streaming_path(path);
            let request =
                request_body.and_then(|body| GeminiParser::parse_request(body, model, streaming));
            let response = response_body.and_then(GeminiParser::parse_response);

            if request.is_some() || response.is_some() {
                return Some(ParsedApiMessage::GeminiMessage { request, response });
            }
        }

        if QoderCliParser::matches_path(path) {
            let request = request_body.and_then(QoderCliParser::parse_request);
            let response = response_body.and_then(QoderCliParser::parse_response);
            if request.is_some() || response.is_some() {
                return Some(ParsedApiMessage::OpenAICompletion { request, response });
            }
        }

        // Reaching this point means no parser claimed the path. That is only
        // surprising for a path the analyzer already knows to be an LLM
        // endpoint (the request body may simply not have parsed), so keep the
        // diagnostic for genuinely unknown paths only — a known provider that
        // failed to parse is not "does not match any known endpoint".
        if Self::fallthrough_log_applies(path) {
            log::debug!("Path '{path}' does not match any known LLM API endpoint");
        }
        None
    }

    /// Whether the fall-through diagnostic applies to `path`.
    ///
    /// `parse_by_path` reaches its tail for two different reasons: the path is
    /// not an LLM endpoint at all, or it is one but neither body parsed. Only
    /// the first is the "unknown endpoint" case the debug line describes, so
    /// the decision is a predicate a test can pin without capturing logs.
    fn fallthrough_log_applies(path: &str) -> bool {
        Self::detect_provider(path).is_none()
    }

    /// Parse request/response bodies against the SysOM parser only.
    ///
    /// SysOM's Copilot API is deliberately kept as the *only* deep-parsing
    /// target for SSE-shaped responses: its body is a non-standard envelope
    /// (`llmParamString`-encoded request, cumulative SSE chunks, `tool_use`
    /// array) that the generic HttpRecord/genai-builder SSE fallback cannot
    /// reconstruct. OpenAI/Anthropic SSE responses are intentionally left
    /// unparsed here because `genai::builder::extract_parts_from_sse_body`
    /// already rebuilds their semantic content from the raw HttpRecord —
    /// parsing them again here would just duplicate that work.
    pub fn parse_by_path_sysom_only(
        &self,
        path: &str,
        request_body: Option<&serde_json::Value>,
        response_body: Option<&serde_json::Value>,
    ) -> Option<ParsedApiMessage> {
        if !SysomParser::matches_path(path) {
            return None;
        }
        let request = request_body.and_then(SysomParser::parse_request);
        let response = response_body.and_then(SysomParser::parse_response);

        if request.is_some() || response.is_some() {
            return Some(ParsedApiMessage::SysomMessage { request, response });
        }
        None
    }

    /// Decode non-JSON wire bodies before message parsing and session attribution.
    pub(crate) fn decode_request_body(path: &str, body: &[u8]) -> Option<serde_json::Value> {
        if QoderCliParser::matches_path(path) {
            return QoderCliParser::decode_body_bytes(body);
        }
        None
    }

    /// Parse request body and SSE events based on API path
    ///
    /// This method handles streaming responses where the response is delivered
    /// via Server-Sent Events (SSE) instead of a single JSON body.
    /// SSE events are converted to a JSON array and passed to parse_response.
    ///
    /// Delegates to [`Self::parse_by_path`] so that Anthropic/OpenAI/SysOM
    /// SSE responses are all deep-parsed by their typed parsers. The
    /// genai-builder SSE fallback alone cannot reconstruct Anthropic
    /// content blocks from `message_start`/`content_block_delta` events.
    ///
    /// # Arguments
    /// * `path` - The HTTP request path (e.g., "/v1/chat/completions")
    /// * `request_body` - Optional JSON body from the HTTP request
    /// * `sse_events` - Slice of SSE events from the streaming response
    ///
    /// # Returns
    /// * `Some(ParsedApiMessage)` if parsing succeeds
    /// * `None` if the path doesn't match or parsing fails
    pub fn parse_by_path_with_sse(
        &self,
        path: &str,
        request_body: Option<&serde_json::Value>,
        sse_events: &[ParsedSseEvent],
    ) -> Option<ParsedApiMessage> {
        // Convert SSE events to JSON array
        let chunks: Vec<serde_json::Value> = sse_events
            .iter()
            .filter_map(|e| {
                let data = String::from_utf8_lossy(e.data());
                serde_json::from_str(&data).ok()
            })
            .collect();

        let response_body = if chunks.is_empty() {
            None
        } else {
            Some(serde_json::Value::Array(chunks))
        };

        self.parse_by_path(path, request_body, response_body.as_ref())
    }

    /// Detect provider from path without parsing
    ///
    /// # Arguments
    /// * `path` - The HTTP request path
    ///
    /// # Returns
    /// * `Some("anthropic")` for Anthropic paths
    /// * `Some("openai")` for OpenAI paths
    /// * `Some("gemini")` for Gemini generation paths
    /// * `None` for unknown paths
    pub fn detect_provider(path: &str) -> Option<&'static str> {
        if AnthropicParser::matches_path(path) {
            Some("anthropic")
        } else if OpenAIParser::matches_path(path) {
            Some("openai")
        } else if SysomParser::matches_path(path) {
            Some("sysom")
        } else if QoderCliParser::matches_path(path) {
            Some("qodercli")
        } else if Self::gemini_model_from_path(path).is_some() {
            Some("gemini")
        } else {
            None
        }
    }

    /// Extract the requested model name from a Gemini generation path.
    ///
    /// Google's generative-language API embeds the model in the URL instead
    /// of the request body: `POST /v1beta/models/{model}:streamGenerateContent`
    /// (streaming, `?alt=sse`), or `:generateContent` (non-streaming). The
    /// Vertex AI publisher spelling carries the same tail:
    /// `/v1/projects/{p}/locations/{l}/publishers/google/models/{model}:...`.
    ///
    /// Returns the `{model}` segment for inference actions only — token
    /// counting (`:countTokens`) is not an inference call — or `None` for
    /// any other path shape.
    pub fn gemini_model_from_path(path: &str) -> Option<&str> {
        // The request target carries the query string (`?alt=sse`); it is
        // never part of the model name.
        let path = path.split('?').next().unwrap_or(path);
        let action = [":streamGenerateContent", ":generateContent"]
            .iter()
            .find(|a| path.ends_with(*a))?;
        let rest = path.strip_suffix(action)?;
        let idx = rest.rfind("/models/")?;
        let model = &rest[idx + "/models/".len()..];
        if model.is_empty() {
            return None;
        }
        Some(model)
    }

    /// Whether `path` targets Gemini's streaming inference action
    /// (`:streamGenerateContent`, with or without query parameters such as
    /// `?alt=sse`) for a valid model segment.
    pub fn is_gemini_streaming_path(path: &str) -> bool {
        Self::gemini_model_from_path(path).is_some()
            && path
                .split('?')
                .next()
                .unwrap_or(path)
                .ends_with(":streamGenerateContent")
    }

    /// Check if a path matches any known LLM API endpoint.
    ///
    /// This is the gate on message parsing itself: `should_parse_message`
    /// calls it for every aggregated result, so a path missing here never
    /// reaches `parse_by_path` no matter what the per-provider parsers accept.
    /// It therefore has to stay in lockstep with [`Self::detect_provider`],
    /// which is what picks the parser once this gate admits the request — a
    /// provider `detect_provider` names but this predicate rejects can never be
    /// parsed at all.
    ///
    /// Gemini was exactly that: `detect_provider` and [`Self::parse_by_path`]
    /// both handled `:generateContent`/`:streamGenerateContent`, but the gate
    /// rejected those paths, so a Gemini exchange produced no parsed message on
    /// any of the aggregated paths while the drain and the token counters read
    /// it fine.
    pub fn is_llm_api_path(path: &str) -> bool {
        Self::detect_provider(path).is_some()
    }
}

impl Default for MessageParser {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_openai_by_path() {
        let parser = MessageParser::new();

        let request = serde_json::json!({
            "model": "gpt-4",
            "messages": [{"role": "user", "content": "Hello"}]
        });

        let response = serde_json::json!({
            "id": "chatcmpl-123",
            "object": "chat.completion",
            "created": 1677652288,
            "model": "gpt-4",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "Hi there!"},
                "finish_reason": "stop"
            }]
        });

        let result = parser.parse_by_path("/v1/chat/completions", Some(&request), Some(&response));
        assert!(result.is_some());

        match result.unwrap() {
            ParsedApiMessage::OpenAICompletion {
                request: req,
                response: resp,
            } => {
                assert!(req.is_some());
                assert!(resp.is_some());
                assert_eq!(req.unwrap().model, "gpt-4");
                assert_eq!(resp.unwrap().id, "chatcmpl-123");
            }
            _ => panic!("Expected OpenAICompletion"),
        }
    }

    #[test]
    fn test_parse_anthropic_by_path() {
        let parser = MessageParser::new();

        let request = serde_json::json!({
            "model": "claude-3-opus-20240229",
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": "Hello"}]
        });

        let response = serde_json::json!({
            "id": "msg_123",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Hi there!"}],
            "model": "claude-3-opus-20240229",
            "usage": {"input_tokens": 10, "output_tokens": 5}
        });

        let result = parser.parse_by_path("/v1/messages", Some(&request), Some(&response));
        assert!(result.is_some());

        match result.unwrap() {
            ParsedApiMessage::AnthropicMessage {
                request: req,
                response: resp,
            } => {
                assert!(req.is_some());
                assert!(resp.is_some());
                assert_eq!(req.unwrap().model, "claude-3-opus-20240229");
                assert_eq!(resp.unwrap().id, "msg_123");
            }
            _ => panic!("Expected AnthropicMessage"),
        }
    }

    #[test]
    fn test_parse_with_only_request() {
        let parser = MessageParser::new();

        let request = serde_json::json!({
            "model": "gpt-4",
            "messages": [{"role": "user", "content": "Hello"}]
        });

        let result = parser.parse_by_path("/v1/chat/completions", Some(&request), None);
        assert!(result.is_some());

        match result.unwrap() {
            ParsedApiMessage::OpenAICompletion {
                request: req,
                response: resp,
            } => {
                assert!(req.is_some());
                assert!(resp.is_none());
            }
            _ => panic!("Expected OpenAICompletion"),
        }
    }

    #[test]
    fn test_parse_with_only_response() {
        let parser = MessageParser::new();

        let response = serde_json::json!({
            "id": "msg_123",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Hello!"}],
            "model": "claude-3-opus-20240229",
            "usage": {"input_tokens": 10, "output_tokens": 5}
        });

        let result = parser.parse_by_path("/v1/messages", None, Some(&response));
        assert!(result.is_some());

        match result.unwrap() {
            ParsedApiMessage::AnthropicMessage {
                request: req,
                response: resp,
            } => {
                assert!(req.is_none());
                assert!(resp.is_some());
            }
            _ => panic!("Expected AnthropicMessage"),
        }
    }

    #[test]
    fn test_unknown_path_returns_none() {
        let parser = MessageParser::new();

        let body = serde_json::json!({"model": "gpt-4"});

        let result = parser.parse_by_path("/v1/embeddings", Some(&body), None);
        assert!(result.is_none());
    }

    #[test]
    fn test_detect_provider() {
        assert_eq!(
            MessageParser::detect_provider("/v1/messages"),
            Some("anthropic")
        );
        assert_eq!(
            MessageParser::detect_provider("/v1/chat/completions"),
            Some("openai")
        );
        assert_eq!(
            MessageParser::detect_provider("/v1/completions"),
            Some("openai")
        );
        assert_eq!(MessageParser::detect_provider("/v1/embeddings"), None);
    }

    #[test]
    fn test_detect_provider_gemini_generation_paths() {
        // Google's generative-language endpoints embed the model in the path
        // (`POST /v1beta/models/{model}:streamGenerateContent?alt=sse`), and
        // the Vertex AI publisher spelling carries the same `models/{model}:`
        // tail. Both must classify as gemini.
        assert_eq!(
            MessageParser::detect_provider(
                "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
            ),
            Some("gemini")
        );
        assert_eq!(
            MessageParser::detect_provider("/v1/models/gemini-2.0-flash:generateContent"),
            Some("gemini")
        );
        assert_eq!(
            MessageParser::detect_provider(
                "/v1/projects/p/locations/us-central1/publishers/google/models/gemini-2.5-pro:streamGenerateContent"
            ),
            Some("gemini")
        );
        // Token counting is not an inference call and must stay unclassified.
        assert_eq!(
            MessageParser::detect_provider("/v1beta/models/gemini-2.5-pro:countTokens"),
            None
        );
    }

    #[test]
    fn test_gemini_model_from_path_extracts_the_requested_model() {
        assert_eq!(
            MessageParser::gemini_model_from_path(
                "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
            ),
            Some("gemini-2.5-pro")
        );
        assert_eq!(
            MessageParser::gemini_model_from_path(
                "/v1/models/gemini-2.0-flash-001:generateContent"
            ),
            Some("gemini-2.0-flash-001")
        );
        // The Vertex AI publisher spelling shares the `models/{model}:` tail.
        assert_eq!(
            MessageParser::gemini_model_from_path(
                "/v1/projects/p/locations/us-central1/publishers/google/models/gemini-2.5-pro:streamGenerateContent"
            ),
            Some("gemini-2.5-pro")
        );
        // Non-Gemini paths and a missing model segment stay None.
        assert_eq!(
            MessageParser::gemini_model_from_path("/v1/chat/completions"),
            None
        );
        assert_eq!(
            MessageParser::gemini_model_from_path("/v1beta/models/:generateContent"),
            None
        );
        assert_eq!(
            MessageParser::gemini_model_from_path("/v1beta/models/gemini-2.5-pro:countTokens"),
            None
        );
    }

    #[test]
    fn test_is_gemini_streaming_path() {
        assert!(MessageParser::is_gemini_streaming_path(
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
        ));
        assert!(MessageParser::is_gemini_streaming_path(
            "/v1/projects/p/locations/us-central1/publishers/google/models/gemini-2.5-pro:streamGenerateContent"
        ));
        assert!(!MessageParser::is_gemini_streaming_path(
            "/v1beta/models/gemini-2.5-pro:generateContent"
        ));
        assert!(!MessageParser::is_gemini_streaming_path(
            "/v1beta/models/:streamGenerateContent"
        ));
        assert!(!MessageParser::is_gemini_streaming_path(
            "/v1beta/models/gemini-2.5-pro:countTokens"
        ));
        assert!(!MessageParser::is_gemini_streaming_path(
            "/v1/chat/completions"
        ));
    }

    #[test]
    fn test_is_llm_api_path() {
        assert!(MessageParser::is_llm_api_path("/v1/messages"));
        assert!(MessageParser::is_llm_api_path("/v1/chat/completions"));
        assert!(MessageParser::is_llm_api_path("/v1/completions"));
        assert!(!MessageParser::is_llm_api_path("/v1/embeddings"));
        assert!(!MessageParser::is_llm_api_path("/health"));
        // Anthropic's count-tokens / Batch sub-endpoints are not inference
        // calls; they must not pass the gate (phantom llm_call rows).
        assert!(!MessageParser::is_llm_api_path("/v1/messages/count_tokens"));
        assert!(!MessageParser::is_llm_api_path("/v1/messages/batches"));
    }

    #[test]
    fn test_parsed_api_message_methods() {
        let openai_msg = ParsedApiMessage::OpenAICompletion {
            request: Some(OpenAIRequest {
                model: "gpt-4".to_string(),
                messages: vec![],
                temperature: None,
                max_tokens: None,
                stream: Some(true),
                top_p: None,
                n: None,
                stop: None,
                presence_penalty: None,
                frequency_penalty: None,
                user: None,
                tools: None,
                tool_choice: None,
                response_format: None,
                seed: None,
                logprobs: None,
                top_logprobs: None,
                parallel_tool_calls: None,
            }),
            response: None,
        };

        assert_eq!(openai_msg.provider(), "openai");
        assert_eq!(openai_msg.model(), Some("gpt-4"));
        assert_eq!(openai_msg.is_streaming(), Some(true));
    }

    /// The message-parsing gate must admit every provider `detect_provider`
    /// names, because it is the gate on `parse_by_path` itself. Gemini's
    /// generation endpoints were named by `detect_provider` and rejected here,
    /// so those exchanges produced no parsed message on any aggregated path.
    #[test]
    fn is_llm_api_path_admits_every_detected_provider() {
        for path in [
            "/v1/messages",
            "https://api.anthropic.com/v1/messages",
            "/v1/chat/completions",
            "/v1/responses",
            "/v1beta/models/gemini-2.5-pro:generateContent",
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            "/v1/projects/p/locations/l/publishers/google/models/gemini-2.5-pro:generateContent",
        ] {
            assert!(
                MessageParser::detect_provider(path).is_some(),
                "{path} must have a provider"
            );
            assert!(
                MessageParser::is_llm_api_path(path),
                "{path} is detected but the parsing gate rejects it"
            );
        }
    }

    /// Gemini token counting shares the generation prefix but is not an
    /// inference call: it must stay out of the gate even though the model
    /// rides the path the same way.
    #[test]
    fn is_llm_api_path_still_rejects_gemini_count_tokens() {
        for path in [
            "/v1beta/models/gemini-2.5-pro:countTokens",
            "/v1/messages/count_tokens",
            "/v1/messages/batches",
            "/v1/embeddings",
            "/health",
        ] {
            assert!(
                !MessageParser::is_llm_api_path(path),
                "{path} is not an inference call"
            );
        }
    }

    #[test]
    fn test_full_url_paths() {
        let _parser = MessageParser::new();

        // Should work with full URLs too
        assert!(MessageParser::is_llm_api_path(
            "https://api.openai.com/v1/chat/completions"
        ));
        assert!(MessageParser::is_llm_api_path(
            "https://api.anthropic.com/v1/messages"
        ));
    }

    // -- parse_by_path_sysom_only / parse_by_path_with_sse scoping tests --
    //
    // parse_by_path_with_sse delegates to the full parse_by_path, so all
    // providers (OpenAI/Anthropic/SysOM) are deep-parsed for SSE responses.
    // The genai-builder SSE fallback alone cannot reconstruct Anthropic
    // content blocks from message_start/content_block_delta events.

    #[test]
    fn test_parse_by_path_sysom_only_rejects_openai_and_anthropic() {
        let parser = MessageParser::new();
        let openai_request = serde_json::json!({
            "model": "gpt-4",
            "messages": [{"role": "user", "content": "Hello"}]
        });
        let anthropic_request = serde_json::json!({
            "model": "claude-3-opus-20240229",
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": "Hello"}]
        });

        assert!(
            parser
                .parse_by_path_sysom_only("/v1/chat/completions", Some(&openai_request), None)
                .is_none()
        );
        assert!(
            parser
                .parse_by_path_sysom_only("/v1/messages", Some(&anthropic_request), None)
                .is_none()
        );
    }

    #[test]
    fn test_parse_by_path_sysom_only_accepts_sysom() {
        let parser = MessageParser::new();
        let params = serde_json::json!({
            "model": "qwen3-coder-plus",
            "messages": [{"role": "user", "content": "Hello"}]
        });
        let request = serde_json::json!({"llmParamString": params.to_string()});

        let result = parser.parse_by_path_sysom_only(
            "/api/v1/copilot/generate_copilot",
            Some(&request),
            None,
        );
        match result {
            Some(ParsedApiMessage::SysomMessage {
                request: Some(req), ..
            }) => {
                assert_eq!(req.params.model, "qwen3-coder-plus");
            }
            other => panic!("expected SysomMessage with request, got {other:?}"),
        }
    }

    /// Build a `ParsedSseEvent` carrying the given raw SSE `data:` payload (no
    /// framing needed — `parse_by_path_with_sse` reads the event body as JSON).
    fn make_sse_event(data: &str) -> ParsedSseEvent {
        use crate::probes::sslsniff::SslEvent;
        use std::rc::Rc;

        let ssl_event = Rc::new(SslEvent {
            source: 0,
            timestamp_ns: 0,
            delta_ns: 0,
            pid: 1,
            tid: 1,
            uid: 0,
            len: data.len() as u32,
            rw: 0,
            comm: String::new(),
            buf: data.as_bytes().to_vec(),
            is_handshake: false,
            ssl_ptr: 0,
        });
        ParsedSseEvent::new(None, None, None, 0, data.len(), ssl_event)
    }

    #[test]
    fn test_parse_by_path_with_sse_parses_slim_openai() {
        // The OpenAI parser deep-parses SSE arrays like every other provider
        // (see the scoping note above). The chunk here is the slim shape
        // OpenAI-compatible gateways stream — no `object`, `created` or
        // choice `index` — which used to fail the chunk's deserialization
        // and made this test's old "returns None" premise hold by accident.
        let parser = MessageParser::new();
        let chunk = serde_json::json!({
            "id": "chatcmpl-123",
            "model": "gpt-4o",
            "choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]
        });
        let events = vec![make_sse_event(&chunk.to_string())];

        let result = parser.parse_by_path_with_sse("/v1/chat/completions", None, &events);
        let response = match result {
            Some(ParsedApiMessage::OpenAICompletion {
                response: Some(response),
                ..
            }) => response,
            other => panic!("a slimmed OpenAI SSE stream must be deep-parsed, got {other:?}"),
        };
        let content = response.choices[0]
            .message
            .content
            .as_ref()
            .expect("the delta text must reach the message");
        assert_eq!(content.as_text(), "hi".to_string());
        assert_eq!(response.choices[0].finish_reason.as_deref(), Some("stop"));
    }

    #[test]
    fn test_parse_by_path_with_sse_parses_anthropic() {
        // The Anthropic parser deep-parses SSE arrays (message_start,
        // content_block_delta, etc.) — this must not be skipped.
        let parser = MessageParser::new();
        let message_start = serde_json::json!({
            "type": "message_start",
            "message": {
                "id": "msg_123",
                "model": "claude-3-opus",
                "role": "assistant",
                "type": "message",
                "content": [],
                "usage": {"input_tokens": 10, "output_tokens": 0}
            }
        });
        let content_delta = serde_json::json!({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "Hello"}
        });
        let message_delta = serde_json::json!({
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 5}
        });
        let events = vec![
            make_sse_event(&message_start.to_string()),
            make_sse_event(&content_delta.to_string()),
            make_sse_event(&message_delta.to_string()),
        ];

        let result = parser.parse_by_path_with_sse("/v1/messages", None, &events);
        assert!(result.is_some(), "Anthropic SSE should be deep-parsed");
    }

    #[test]
    fn test_parse_by_path_with_sse_still_parses_sysom() {
        let parser = MessageParser::new();
        let chunk = serde_json::json!({
            "choices": [{"message": {"content": "hi", "tool_use": null}}]
        });
        let events = vec![make_sse_event(&chunk.to_string())];

        let result =
            parser.parse_by_path_with_sse("/api/v1/copilot/generate_copilot", None, &events);
        match result {
            Some(ParsedApiMessage::SysomMessage {
                response: Some(resp),
                ..
            }) => {
                assert_eq!(resp.choices[0].message.content, "hi");
            }
            other => panic!("expected SysomMessage with response, got {other:?}"),
        }
    }

    #[test]
    fn test_parse_by_path_gemini() {
        let parser = MessageParser::new();
        let path = "/v1beta/models/gemini-2.5-pro:generateContent";
        let request = serde_json::json!({
            "systemInstruction": {"parts": [{"text": "Be concise"}]},
            "contents": [
                {"role": "user", "parts": [{"text": "What is 2+2?"}]},
                {"role": "model", "parts": [{"text": "4"}]}
            ],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 32}
        });
        let response = serde_json::json!({
            "candidates": [{
                "content": {"role": "model", "parts": [{"text": "4"}]},
                "finishReason": "STOP",
                "index": 0
            }],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 1, "totalTokenCount": 11},
            "responseId": "resp-gemini"
        });

        let parsed = parser
            .parse_by_path(path, Some(&request), Some(&response))
            .expect("Gemini path must parse");

        assert_eq!(parsed.provider(), "gemini");
        assert_eq!(parsed.model(), Some("gemini-2.5-pro"));
        assert_eq!(parsed.response_id(), Some("resp-gemini"));
        assert_eq!(parsed.is_streaming(), Some(false));
        match parsed {
            ParsedApiMessage::GeminiMessage {
                request: Some(request),
                response: Some(response),
            } => {
                assert_eq!(request.contents.len(), 2);
                assert_eq!(request.contents[0].role.as_deref(), Some("user"));
                assert_eq!(response.finish_reason(), Some("STOP"));
            }
            other => panic!("expected GeminiMessage, got {other:?}"),
        }
    }

    /// The gate and `parse_by_path` must name the same provider set: a path
    /// `is_llm_api_path` admits cannot fall through to the unknown-path branch.
    #[test]
    fn parse_by_path_handles_every_detected_provider() {
        let parser = MessageParser::new();
        let openai_request = serde_json::json!({
            "model": "gpt-4",
            "messages": [{"role": "user", "content": "Hi"}]
        });
        let anthropic_request = serde_json::json!({
            "model": "claude-3-opus-20240229",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "Hi"}]
        });
        let sysom_params = serde_json::json!({
            "model": "qwen3-coder-plus",
            "messages": [{"role": "user", "content": "Hi"}]
        });
        let sysom_request = serde_json::json!({"llmParamString": sysom_params.to_string()});
        let gemini_request = serde_json::json!({
            "contents": [{"role": "user", "parts": [{"text": "Hi"}]}]
        });

        let cases = [
            ("/v1/chat/completions", openai_request),
            ("/v1/messages", anthropic_request),
            ("/api/v1/copilot/generate_copilot", sysom_request),
            (
                "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
                gemini_request,
            ),
        ];
        for (path, request) in cases {
            assert!(
                MessageParser::is_llm_api_path(path),
                "{path} must pass the message gate"
            );
            assert!(
                parser.parse_by_path(path, Some(&request), None).is_some(),
                "{path} is admitted by the gate but no parser claimed it"
            );
        }

        // An unknown path still falls through to `None`.
        assert!(
            parser
                .parse_by_path(
                    "/v1/embeddings",
                    Some(&serde_json::json!({"model": "x"})),
                    None
                )
                .is_none()
        );
    }

    /// The fall-through debug line is the "unknown endpoint" diagnostic. A
    /// path `detect_provider` already names is not unknown: the parser reaching
    /// the tail means a body failed to parse, and logging "does not match any
    /// known LLM API endpoint" for it is false. Gemini made that reachable for
    /// a path the gate admits.
    #[test]
    fn fallthrough_log_covers_only_unknown_paths() {
        for path in [
            "/v1/messages",
            "/v1/chat/completions",
            "/api/v1/copilot/generate_copilot",
            "/v1beta/models/gemini-2.5-pro:generateContent",
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
        ] {
            assert!(
                MessageParser::detect_provider(path).is_some(),
                "{path} is a known provider"
            );
            assert!(
                !MessageParser::fallthrough_log_applies(path),
                "{path} is a known provider, so the unknown-endpoint line must not fire"
            );
            // Sanity: the parser really does reach the tail for this path when
            // no body parses, which is the case the line used to misdescribe.
            assert!(
                MessageParser::new()
                    .parse_by_path(path, Some(&serde_json::json!({"unexpected": true})), None)
                    .is_none(),
                "{path} with an unparsable body falls through"
            );
        }

        for path in ["/v1/embeddings", "/health", "/v1/messages/count_tokens"] {
            assert!(
                MessageParser::detect_provider(path).is_none(),
                "{path} must stay unknown"
            );
            assert!(
                MessageParser::fallthrough_log_applies(path),
                "{path} is genuinely unknown, so the diagnostic applies"
            );
            assert!(
                MessageParser::new()
                    .parse_by_path(path, None, None)
                    .is_none()
            );
        }
    }

    /// A Gemini `streamGenerateContent` stream is the highest-frequency Gemini
    /// shape. The SSE path already hands the parser the decoded chunk array, so
    /// the assistant answer must come out of it rather than being decoded and
    /// then dropped.
    #[test]
    fn test_parse_by_path_with_sse_parses_gemini() {
        let parser = MessageParser::new();
        let request = serde_json::json!({
            "contents": [{"role": "user", "parts": [{"text": "What is 2+2?"}]}]
        });
        let events = vec![
            make_sse_event(
                &serde_json::json!({
                    "candidates": [{"content": {"role": "model", "parts": [{"text": "4"}]}, "index": 0}]
                })
                .to_string(),
            ),
            make_sse_event(
                &serde_json::json!({
                    "candidates": [{"content": {"role": "model", "parts": [{"text": ""}]}, "finishReason": "STOP", "index": 0}],
                    "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 1, "totalTokenCount": 11}
                })
                .to_string(),
            ),
        ];

        let result = parser.parse_by_path_with_sse(
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            Some(&request),
            &events,
        );

        match result {
            Some(ParsedApiMessage::GeminiMessage {
                request: Some(request),
                response: Some(response),
            }) => {
                assert_eq!(request.model, "gemini-2.5-pro");
                assert!(request.stream);
                assert_eq!(response.finish_reason(), Some("STOP"));
                let text: String = response.candidates[0]
                    .content
                    .as_ref()
                    .map(|content| {
                        content
                            .parts
                            .iter()
                            .filter_map(|part| part.text.as_deref())
                            .collect()
                    })
                    .unwrap_or_default();
                assert_eq!(text, "4");
            }
            other => panic!("expected GeminiMessage with request and response, got {other:?}"),
        }
    }
}
