//! Shared LLM protocol classification and request-body views.
//!
//! Both the analyzer layer (L4: the audit gate and unified token counting)
//! and the genai layer (L5: row creation and deep parsing) need to answer
//! the same two questions about a captured call: "is this path an LLM
//! inference endpoint?" and "which messages does this request body carry?".
//! The answers live here in the parser layer (L2) — the highest layer both
//! sides may import — so the two views are identical by construction
//! instead of synchronized by discipline: a private analyzer copy of the
//! path set drifted before, and `/v1/responses` (plus the DashScope native
//! endpoints) were parsed into trajectories yet never audited.

use serde_json::Value;

/// Requested model in standard and Qoder gateway request bodies, in wire priority order.
pub fn extract_request_model_from_json(v: &Value) -> Option<&str> {
    fn nonempty(value: &Value) -> Option<&str> {
        value.as_str().map(str::trim).filter(|s| !s.is_empty())
    }
    v.get("model").and_then(nonempty).or_else(|| {
        let config = v.get("model_config")?;
        config
            .get("model")
            .and_then(nonempty)
            .or_else(|| config.get("key").and_then(nonempty))
    })
}

/// Recognize the Qoder chat endpoint without matching query-string lookalikes.
pub(crate) fn is_qoder_path(path: &str) -> bool {
    path.split('?')
        .next()
        .unwrap_or(path)
        .ends_with("/algo/api/v2/service/pro/sse/agent_chat_generation")
}

/// Whether `value` carries Qoder gateway envelope markers (`statusCode` / `statusCodeValue`).
pub(crate) fn is_qoder_envelope(value: &Value) -> bool {
    value.get("statusCode").is_some() || value.get("statusCodeValue").is_some()
}

/// Read the gateway's inner chunk only when an envelope marker is present.
pub(crate) fn unwrap_qoder_envelope(value: &Value) -> Option<Value> {
    if !is_qoder_envelope(value) {
        return None;
    }
    serde_json::from_str(value.get("body")?.as_str()?).ok()
}

/// Unwrap Qoder gateway envelopes while dropping malformed envelopes instead of reading outer keys.
pub(crate) fn resolve_qoder_chunk(value: &Value) -> Option<std::borrow::Cow<'_, Value>> {
    if is_qoder_envelope(value) {
        unwrap_qoder_envelope(value).map(std::borrow::Cow::Owned)
    } else {
        Some(std::borrow::Cow::Borrowed(value))
    }
}

/// Path suffixes of the DashScope/Bailian **native** protocol.
///
/// Full form: `POST https://{WorkspaceId}.{region}.maas.aliyuncs.com
/// /api/v1/services/aigc/{text,multimodal}-generation/generation`.
/// Distinct from the OpenAI-compatible mode
/// (`/compatible-mode/v1/chat/completions`), which already matches the
/// `/v1/chat/completions` pattern.
const DASHSCOPE_NATIVE_PATHS: [&str; 2] = [
    "/aigc/text-generation/generation",
    "/aigc/multimodal-generation/generation",
];

/// Whether the path belongs to the DashScope/Bailian native protocol.
pub fn is_dashscope_native_path(path: &str) -> bool {
    DASHSCOPE_NATIVE_PATHS.iter().any(|p| path.contains(p))
}

/// Whether the path is a Responses API per-id operation rather than inference.
///
/// Retrieval returns the stored response object, including its original usage;
/// consumers must not count that usage as a second call.
pub fn is_responses_sub_endpoint(path: &str) -> bool {
    path.split('?')
        .next()
        .unwrap_or(path)
        .contains("/v1/responses/")
}

/// Stored completion reads, metadata updates and deletion reuse original usage.
/// An empty method leaves collection classification to the path-only callers.
pub(crate) fn is_non_inference_operation(method: &str, path: &str) -> bool {
    let endpoint = path.split('?').next().unwrap_or(path).trim_end_matches('/');
    is_responses_sub_endpoint(endpoint)
        || endpoint.contains("/chat/completions/")
        || (endpoint.ends_with("/chat/completions") && !method.is_empty() && method != "POST")
}

/// Check if the path indicates an LLM API call.
///
/// Shared by the genai row-creation gate and the analyzer audit gate so the
/// set of paths that create a row and the set that is audited cannot drift
/// apart again.
pub fn is_llm_api_path(path: &str) -> bool {
    let path = path.split('?').next().unwrap_or(path);
    if is_non_inference_operation("", path) {
        return false;
    }
    path.contains("/v1/chat/completions")
        || path.contains("/v1/completions")
        // Anthropic's /v1/messages/count_tokens (token counting) and
        // /v1/messages/batches* (Batch API) share the inference prefix
        // but are not inference calls. Must stay in lockstep with
        // AnthropicParser::matches_path so a count-tokens call neither
        // creates a row (this gate) nor gets deep-parsed (that gate).
        || (path.contains("/v1/messages")
            && !path.contains("/v1/messages/count_tokens")
            && !path.contains("/v1/messages/batches"))
        || (path.contains("/v1/responses") && !is_responses_sub_endpoint(path))
        || path.contains("/chat/completions")
        || path.contains("/completions")
        || path.contains("/api/v1/copilot/generate_copilot")
        || is_gemini_generation_path(path)
        || is_dashscope_native_path(path)
        || is_qoder_path(path)
}

/// Gemini's inference endpoints: `:generateContent` and
/// `:streamGenerateContent`.
///
/// The model rides in the path (`/v1beta/models/{model}:streamGenerateContent`,
/// and Vertex AI's `/publishers/google/models/{model}:generateContent` shares
/// the tail) while the request body carries `contents`/`generationConfig`
/// instead of a top-level `model`. `:countTokens` shares the prefix but counts
/// tokens, it does not infer — the same rule the Anthropic `count_tokens`
/// branch above applies.
fn is_gemini_generation_path(path: &str) -> bool {
    path.contains(":generateContent") || path.contains(":streamGenerateContent")
}

/// Normalize the messages array from a parsed request body.
///
/// Supports:
/// - OpenAI chat completions: top-level `"messages"` array.
/// - OpenAI Responses API (codex 0.137+ via dashscope `/v1/responses`):
///   top-level `"input"` array with sibling `"instructions"` string.
/// - OpenAI Responses API string shorthand: top-level `"input"` as a
///   plain non-empty string, equivalent to a single-user-message
///   request.
/// - DashScope/Bailian native protocol: top-level `"input"` **object**
///   wrapping a `"messages"` array.
///
/// Returns `(messages_vec, instructions_text)` where `instructions_text`
/// is the system-prompt fallback used when the messages array has no
/// `role == "system"` entry. It is set for:
/// - OpenAI Responses API: the top-level `"instructions"` string.
/// - Anthropic Messages API: the top-level `"system"` field (string or
///   array of `{"type":"text","text":"..."}` blocks), since Anthropic
///   carries the system prompt outside the messages array.
///
/// The native protocol needs no fallback: its system prompt lives inside
/// `input.messages`.
pub fn extract_messages_view(body: &Value) -> Option<(Vec<Value>, Option<String>)> {
    if let Some(arr) = body.get("messages").and_then(|m| m.as_array()) {
        let system_text = body.get("system").and_then(extract_system_text);
        return Some((arr.clone(), system_text));
    }
    // Gemini v1beta requests carry their messages under `contents` (each with
    // a `role` and a `parts` array) and their system prompt as
    // `systemInstruction.parts[].text`. Without this arm a drained Gemini
    // call's `input_tokens` stays NULL because no other shape matches.
    //
    // The contents are mapped onto the canonical `{role, content}` shape (see
    // [`gemini_content_to_messages`]) instead of being returned verbatim: every
    // consumer of the view — the chat-template renderers behind
    // `count_request_tokens`, `drain_request_input_tokens` and the
    // analyze-chatml CLI, and the semantic layer's `content`/`tool_calls`
    // readers — reads the canonical shape, and a raw Gemini content carries
    // its text in `parts` with the assistant role spelled `model`, so a
    // verbatim return made the whole request render or parse as empty.
    if let Some(arr) = body.get("contents").and_then(|c| c.as_array()) {
        let system_text = body
            .get("systemInstruction")
            .and_then(|si| si.get("parts"))
            .and_then(|p| p.as_array())
            .map(|parts| {
                parts
                    .iter()
                    .filter_map(|p| p.get("text").and_then(|t| t.as_str()))
                    .collect::<Vec<_>>()
                    .join("\n")
            })
            .filter(|s| !s.is_empty());
        return Some((
            arr.iter().flat_map(gemini_content_to_messages).collect(),
            system_text,
        ));
    }
    if let Some(input) = body.get("input") {
        if let Some(arr) = input.as_array() {
            let instructions = body
                .get("instructions")
                .and_then(|s| s.as_str())
                .map(|s| s.to_string());
            return Some((arr.clone(), instructions));
        }
        // OpenAI Responses API string shorthand: `"input": "<text>"` is
        // defined as a request with exactly one user message carrying
        // that text. Map it onto that message so the request event is
        // not silently skipped from the breakdown. An empty string
        // carries no message: fall through to `None` as before.
        if let Some(s) = input.as_str().filter(|s| !s.is_empty()) {
            let instructions = body
                .get("instructions")
                .and_then(|i| i.as_str())
                .map(|i| i.to_string());
            return Some((
                vec![serde_json::json!({"role": "user", "content": s})],
                instructions,
            ));
        }
        if let Some(arr) = input.get("messages").and_then(|m| m.as_array()) {
            return Some((arr.clone(), None));
        }
        // The native protocol's `result_format: text` — its default — carries
        // the conversation input on `input.prompt`, the request-side twin of
        // the `output.text` answer the response readers already handle. The
        // prompt is a string or, for a batch, an array of strings; each element
        // is its own prompt, so each becomes its own user message, and an empty
        // one is not a turn. Without this arm a text-format call drained with
        // no request message: `input_tokens` stayed NULL, the turn had no
        // `user_query`, and the breakdown counted no request side.
        if let Some(prompt) = input.get("prompt") {
            let prompts: Vec<&str> = match prompt {
                Value::String(text) => vec![text.as_str()],
                Value::Array(items) => items.iter().filter_map(Value::as_str).collect(),
                _ => Vec::new(),
            };
            let messages: Vec<Value> = prompts
                .into_iter()
                .filter(|text| !text.is_empty())
                .map(|text| serde_json::json!({"role": "user", "content": text}))
                .collect();
            if !messages.is_empty() {
                return Some((messages, None));
            }
        }
    }
    // Legacy `/v1/completions` puts its input on the top-level `prompt`
    // field, a string or (for the batch form) an array of strings, with no
    // `messages` array anywhere. The path is an admitted inference endpoint
    // — the gate and the OpenAI parser both accept it — so without this arm
    // the call created a row that carried no request message at all: the
    // drained `input_tokens` stayed NULL, the recorded turn had no
    // `user_query`, and the token breakdown counted no request side. Each
    // array element is its own prompt, so each becomes its own user message;
    // an empty prompt is not a turn and contributes nothing, the same rule
    // the Responses string shorthand above follows.
    if let Some(prompt) = body.get("prompt") {
        let prompts: Vec<&str> = match prompt {
            Value::String(text) => vec![text.as_str()],
            Value::Array(items) => items.iter().filter_map(Value::as_str).collect(),
            _ => Vec::new(),
        };
        let messages: Vec<Value> = prompts
            .into_iter()
            .filter(|text| !text.is_empty())
            .map(|text| serde_json::json!({"role": "user", "content": text}))
            .collect();
        if !messages.is_empty() {
            return Some((messages, None));
        }
    }
    None
}

/// Map one Gemini `contents` entry to canonical messages.
///
/// Pending calls are flushed before following text, and pending text and calls
/// are flushed before every response, so canonical messages retain part order
/// and parallel responses cannot overwrite one another. Binary-only entries
/// are dropped; text and call turns keep string `content`, including an empty
/// string for a call-only turn.
fn gemini_content_to_messages(content: &Value) -> Vec<Value> {
    let Some(parts) = content.get("parts").and_then(|p| p.as_array()) else {
        return Vec::new();
    };
    let role = match content.get("role").and_then(|r| r.as_str()) {
        Some("model") => "assistant",
        Some(role) => role,
        None => "user",
    };
    let mut messages = Vec::new();
    let mut text_parts: Vec<&str> = Vec::new();
    let mut tool_calls = Vec::new();
    let mut has_text = false;

    for part in parts {
        if let Some(text) = part.get("text").and_then(|t| t.as_str()) {
            if !tool_calls.is_empty() {
                push_gemini_pending_message(
                    &mut messages,
                    role,
                    &mut text_parts,
                    &mut tool_calls,
                    &mut has_text,
                );
            }
            has_text = true;
            if !text.is_empty() {
                text_parts.push(text);
            }
        }
        if let Some(call) = part.get("functionCall").filter(|c| c.is_object()) {
            let mut tool_call = serde_json::json!({
                "type": "function",
                "function": {
                    "name": call.get("name").and_then(|n| n.as_str()).unwrap_or_default(),
                    "arguments": call.get("args").cloned().unwrap_or_else(|| serde_json::json!({})),
                },
            });
            if let Some(id) = call.get("id").and_then(Value::as_str) {
                tool_call["id"] = Value::String(id.to_owned());
            }
            tool_calls.push(tool_call);
        }
        if let Some(response) = part.get("functionResponse").filter(|r| r.is_object()) {
            push_gemini_pending_message(
                &mut messages,
                role,
                &mut text_parts,
                &mut tool_calls,
                &mut has_text,
            );
            let mut message = serde_json::json!({
                "role": "tool",
                "name": response
                    .get("name")
                    .and_then(|n| n.as_str())
                    .unwrap_or_default(),
                "content": response.get("response").unwrap_or(&Value::Null).to_string(),
            });
            if let Some(id) = response.get("id").and_then(Value::as_str) {
                message["tool_call_id"] = Value::String(id.to_owned());
            }
            messages.push(message);
        }
    }
    push_gemini_pending_message(
        &mut messages,
        role,
        &mut text_parts,
        &mut tool_calls,
        &mut has_text,
    );
    messages
}

fn push_gemini_pending_message(
    messages: &mut Vec<Value>,
    role: &str,
    text_parts: &mut Vec<&str>,
    tool_calls: &mut Vec<Value>,
    has_text: &mut bool,
) {
    if !*has_text && tool_calls.is_empty() {
        return;
    }
    let mut message = serde_json::json!({
        "role": role,
        "content": text_parts.join("\n"),
    });
    text_parts.clear();
    *has_text = false;
    if !tool_calls.is_empty() {
        message["tool_calls"] = Value::Array(std::mem::take(tool_calls));
    }
    messages.push(message);
}

/// Normalize the tool definitions from a parsed request body.
///
/// Supports:
/// - OpenAI chat completions and the Anthropic Messages API: top-level
///   `"tools"` array.
/// - DashScope/Bailian native protocol: `"tools"` nested in the top-level
///   `"parameters"` object, which is where that protocol carries every
///   sampling parameter. The top-level spelling wins when both are
///   present, matching `GenAIBuilder::parse_request_body`.
///
/// Returns `None` when the request declares no tools. Callers that count
/// prompt tokens must use this rather than reading `"tools"` directly: a
/// native request nests its tool definitions, so a top-level-only read
/// silently drops them from the count.
pub fn extract_tools_view(body: &Value) -> Option<Vec<Value>> {
    body.get("tools")
        .or_else(|| body.get("parameters").and_then(|p| p.get("tools")))
        .and_then(|t| t.as_array())
        .cloned()
}

/// Extract text from Anthropic's top-level `system` field.
///
/// The field is either a plain string or an array of content blocks
/// (`{"type":"text","text":"..."}`). Returns `None` when empty so the
/// caller's "no system role in messages" fallback stays inactive.
fn extract_system_text(system: &Value) -> Option<String> {
    match system {
        Value::String(s) => {
            if s.is_empty() {
                None
            } else {
                Some(s.clone())
            }
        }
        Value::Array(blocks) => {
            let text: String = blocks
                .iter()
                .filter_map(|b| b.get("text").and_then(|t| t.as_str()))
                .collect::<Vec<_>>()
                .join("\n");
            if text.is_empty() { None } else { Some(text) }
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn query_strings_do_not_change_inference_classification() {
        for path in [
            "/v1/chat/completions?next=/v1/responses/resp_fixture",
            "/v1/responses?next=/v1/responses/resp_fixture",
            "/v1/messages?next=/v1/messages/count_tokens",
        ] {
            assert!(is_llm_api_path(path), "{path}");
            assert!(!is_non_inference_operation("POST", path), "{path}");
            assert!(!is_responses_sub_endpoint(path), "{path}");
        }
        assert!(is_responses_sub_endpoint(
            "/v1/responses/resp_fixture?next=/v1/chat/completions"
        ));
        assert!(!is_llm_api_path("/health?next=/v1/chat/completions"));
        assert!(!is_llm_api_path("/health?next=/v1/responses"));
        assert!(!is_llm_api_path(
            "/v1/responses/resp_fixture?next=/v1/responses"
        ));
    }

    #[test]
    fn test_is_llm_api_path() {
        assert!(is_llm_api_path("/v1/chat/completions"));
        assert!(is_llm_api_path("/v1/completions"));
        assert!(is_llm_api_path("/v1/messages"));
        assert!(is_llm_api_path("/api/v1/copilot/generate_copilot"));
        assert!(is_llm_api_path("/proxy/v1/chat/completions"));
        assert!(!is_llm_api_path("/api/health"));
        assert!(!is_llm_api_path("/v1/models"));
    }

    /// Anthropic's count-tokens and Batch sub-endpoints share the inference
    /// prefix but are not inference calls — admitting them at this gate
    /// creates a phantom llm_call row per count (same conversation_id, zero
    /// tokens, no output) that inflates call counts and consumes
    /// preference-window slots.
    #[test]
    fn test_is_llm_api_path_rejects_anthropic_sub_endpoints() {
        assert!(!is_llm_api_path("/v1/messages/count_tokens"));
        assert!(!is_llm_api_path(
            "https://api.anthropic.com/v1/messages/count_tokens"
        ));
        assert!(!is_llm_api_path("/v1/messages/batches"));
        assert!(!is_llm_api_path("/v1/messages/batches/msgbatch_01ABC"));
        // The real endpoint still passes the gate.
        assert!(is_llm_api_path("/v1/messages"));
        assert!(is_llm_api_path("https://api.anthropic.com/v1/messages"));
    }

    /// The Responses API's per-id sub-endpoints (GET retrieve, POST cancel,
    /// DELETE) share the /v1/responses prefix but are not inference calls —
    /// the OpenAI twin of the count-tokens gate above. The retrieval
    /// response is the stored response object, so admitting a poll here
    /// re-records the create call's output and re-counts its usage tokens.
    #[test]
    fn test_is_llm_api_path_rejects_responses_sub_endpoints() {
        assert!(!is_llm_api_path("/v1/responses/resp_abc123"));
        assert!(!is_llm_api_path(
            "https://api.openai.com/v1/responses/resp_abc123"
        ));
        assert!(!is_llm_api_path("/v1/responses/resp_abc123/cancel"));
        assert!(!is_llm_api_path("/v1/responses/resp_abc123/input_items"));
        // The create endpoint still passes the gate, in bare-path,
        // full-URL and compatible-mode shapes.
        assert!(is_llm_api_path("/v1/responses"));
        assert!(is_llm_api_path("https://api.openai.com/v1/responses"));
        assert!(is_llm_api_path(
            "https://dashscope.aliyuncs.com/compatible-mode/v1/responses"
        ));
    }

    /// DashScope/Bailian native protocol endpoints end in `/generation`, which
    /// matched none of the compatible-mode patterns. Without them the whole
    /// non-streaming call was dropped at the `build_llm_call` gate.
    #[test]
    fn test_is_llm_api_path_dashscope_native() {
        assert!(is_llm_api_path(
            "/api/v1/services/aigc/text-generation/generation"
        ));
        assert!(is_llm_api_path(
            "/api/v1/services/aigc/multimodal-generation/generation"
        ));
        // Other aigc services (image synthesis, embeddings) stay out.
        assert!(!is_llm_api_path(
            "/api/v1/services/aigc/text2image/image-synthesis"
        ));
    }

    /// Gemini `generateContent` / `streamGenerateContent` share one tail with
    /// Vertex AI's publisher spelling and put the model in the path, so the
    /// endpoint has to be recognised here: without it a Gemini stream is
    /// audited only when its usage was parsed (the audit gate's path set is
    /// this one), a non-streaming call is dropped at the `build_llm_call` gate,
    /// and — worse — no pending row is created for a streaming call, so an
    /// interrupted Gemini call never reaches the drain path. `:countTokens`
    /// shares the prefix but is not an inference call, the same rule the
    /// Anthropic count-tokens branch applies.
    #[test]
    fn test_is_llm_api_path_gemini_generation() {
        assert!(is_llm_api_path(
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
        ));
        assert!(is_llm_api_path(
            "/v1beta/models/gemini-2.0-flash:generateContent"
        ));
        assert!(is_llm_api_path(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse"
        ));
        // Vertex AI's publisher spelling shares the same tail.
        assert!(is_llm_api_path(
            "/v1/projects/p/locations/us-central1/publishers/google/models/gemini-2.5-pro:generateContent"
        ));
        // Token counting is not inference.
        assert!(!is_llm_api_path(
            "/v1beta/models/gemini-2.5-pro:countTokens"
        ));
        assert!(!is_llm_api_path("/v1beta/models"));
    }

    #[test]
    fn test_extract_messages_view_chat_completions() {
        let body = serde_json::json!({
            "model": "gpt-4",
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "hi"}
            ]
        });
        let (msgs, instructions) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 2);
        assert!(instructions.is_none());
    }

    #[test]
    fn test_extract_messages_view_responses_api() {
        let body = serde_json::json!({
            "model": "gpt-4",
            "input": [{"role": "user", "content": "hi"}],
            "instructions": "sys prompt"
        });
        let (msgs, instructions) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 1);
        assert_eq!(instructions.as_deref(), Some("sys prompt"));
    }

    #[test]
    fn test_extract_messages_view_none() {
        let body = serde_json::json!({"model": "gpt-4"});
        assert!(extract_messages_view(&body).is_none());
    }

    #[test]
    fn test_extract_tools_view_chat_completions() {
        let body = serde_json::json!({
            "model": "gpt-4",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "read_file"}}]
        });
        let tools = extract_tools_view(&body).expect("tools exist");
        assert_eq!(tools.len(), 1);
        assert_eq!(tools[0]["function"]["name"], "read_file");
    }

    /// DashScope/Bailian native requests nest their tool definitions under
    /// the top-level `parameters` object, so a read of `"tools"` alone
    /// returns nothing for that protocol.
    #[test]
    fn test_extract_tools_view_dashscope_native_parameters() {
        let body = serde_json::json!({
            "model": "qwen3-max",
            "input": {"messages": [{"role": "user", "content": "hi"}]},
            "parameters": {
                "temperature": 0.5,
                "tools": [{"type": "function", "function": {"name": "read_file"}}]
            }
        });
        let tools = extract_tools_view(&body).expect("native tools exist");
        assert_eq!(tools.len(), 1);
        assert_eq!(tools[0]["function"]["name"], "read_file");
    }

    /// When both spellings are present the top-level one wins, so the view
    /// agrees with `GenAIBuilder::parse_request_body`.
    #[test]
    fn test_extract_tools_view_prefers_top_level() {
        let body = serde_json::json!({
            "model": "qwen3-max",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "top"}}],
            "parameters": {"tools": [{"type": "function", "function": {"name": "nested"}}]}
        });
        let tools = extract_tools_view(&body).expect("tools exist");
        assert_eq!(tools.len(), 1);
        assert_eq!(tools[0]["function"]["name"], "top");
    }

    #[test]
    fn test_extract_tools_view_none() {
        let body = serde_json::json!({
            "model": "gpt-4",
            "messages": [{"role": "user", "content": "hi"}],
            "parameters": {"temperature": 0.5}
        });
        assert!(extract_tools_view(&body).is_none());
    }

    #[test]
    fn test_extract_messages_view_responses_api_without_instructions() {
        let body = serde_json::json!({
            "model": "gpt-4",
            "input": [{"role": "user", "content": "hi"}]
        });
        let (msgs, instructions) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 1);
        assert!(instructions.is_none());
    }

    /// OpenAI Responses API string shorthand: `"input": "<string>"`
    /// (e.g. codex CLI one-shot requests) is equivalent to a single
    /// user message and must yield a one-message view, not `None`.
    #[test]
    fn test_extract_messages_view_responses_api_string_input() {
        let body = serde_json::json!({
            "model": "gpt-4",
            "input": "write a haiku",
            "instructions": "sys prompt"
        });
        let (msgs, instructions) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 1);
        assert_eq!(msgs[0].get("role").and_then(|r| r.as_str()), Some("user"));
        assert_eq!(
            msgs[0].get("content").and_then(|c| c.as_str()),
            Some("write a haiku")
        );
        // Instructions prepending is unchanged for the string shape.
        assert_eq!(instructions.as_deref(), Some("sys prompt"));
    }

    #[test]
    fn test_extract_messages_view_responses_api_string_input_without_instructions() {
        let body = serde_json::json!({
            "model": "gpt-4",
            "input": "write a haiku"
        });
        let (msgs, instructions) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 1);
        assert_eq!(msgs[0].get("role").and_then(|r| r.as_str()), Some("user"));
        assert!(instructions.is_none());
    }

    /// An empty string is the only falsy shape of the string shorthand:
    /// it carries no message, so the view stays `None` as before.
    #[test]
    fn test_extract_messages_view_responses_api_empty_string_input() {
        let body = serde_json::json!({
            "model": "gpt-4",
            "input": ""
        });
        assert!(extract_messages_view(&body).is_none());
    }

    #[test]
    fn test_extract_system_text_string() {
        let system = serde_json::json!("You are helpful");
        assert_eq!(
            extract_system_text(&system),
            Some("You are helpful".to_string())
        );
    }

    #[test]
    fn test_extract_system_text_empty_string() {
        let system = serde_json::json!("");
        assert_eq!(extract_system_text(&system), None);
    }

    #[test]
    fn test_extract_system_text_array() {
        let system = serde_json::json!([
            {"type": "text", "text": "Part 1"},
            {"type": "text", "text": "Part 2"}
        ]);
        assert_eq!(
            extract_system_text(&system),
            Some("Part 1\nPart 2".to_string())
        );
    }

    #[test]
    fn test_extract_system_text_empty_array() {
        let system = serde_json::json!([]);
        assert_eq!(extract_system_text(&system), None);
    }

    #[test]
    fn test_extract_system_text_non_text() {
        assert_eq!(extract_system_text(&serde_json::json!(123)), None);
        assert_eq!(extract_system_text(&serde_json::Value::Null), None);
    }

    /// DashScope/Bailian native protocol wraps the messages array inside an
    /// `input` **object**, unlike the Responses API where `input` is an array.
    #[test]
    fn test_extract_messages_view_dashscope_native_input_object() {
        let body = serde_json::json!({
            "model": "qwen-plus",
            "input": {
                "messages": [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "hi"}
                ]
            },
            "parameters": {"result_format": "message"}
        });
        let (msgs, instructions) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 2);
        assert_eq!(msgs[0].get("role").and_then(|r| r.as_str()), Some("system"));
        // Native protocol carries the system prompt inside the messages array,
        // so no top-level instructions fallback is needed.
        assert!(instructions.is_none());
    }

    /// An `input` object with neither a `messages` array nor a `prompt`
    /// carries no conversation.
    #[test]
    fn test_extract_messages_view_dashscope_native_input_object_without_messages() {
        let body = serde_json::json!({
            "model": "qwen-plus",
            "input": {}
        });
        assert!(extract_messages_view(&body).is_none());
    }

    /// The native protocol's `result_format: text` — its default — puts the
    /// conversation input on `input.prompt` instead of `input.messages`, the
    /// same way the answer arrives on `output.text` instead of
    /// `output.choices[].message`. The response side reads both spellings, but
    /// the request view only looked for the `messages` array, so a text-format
    /// call drained with no request message at all: `input_tokens` stayed
    /// NULL, the turn had no `user_query`, and the token breakdown counted no
    /// request side.
    #[test]
    fn test_extract_messages_view_dashscope_native_input_prompt() {
        let body = serde_json::json!({
            "model": "qwen-plus",
            "input": {"prompt": "1, 2, 3"},
            "parameters": {"result_format": "text"}
        });
        let (msgs, instructions) =
            extract_messages_view(&body).expect("a text-format prompt is a request message");
        assert_eq!(msgs.len(), 1);
        assert_eq!(msgs[0].get("role").and_then(|r| r.as_str()), Some("user"));
        assert_eq!(
            msgs[0].get("content").and_then(|c| c.as_str()),
            Some("1, 2, 3")
        );
        assert!(instructions.is_none());

        // The batch spelling is one prompt per element, like the legacy
        // `/v1/completions` array above.
        let batch = serde_json::json!({
            "model": "qwen-plus",
            "input": {"prompt": ["first", "second"]}
        });
        let (msgs, _) = extract_messages_view(&batch).expect("batch prompts");
        assert_eq!(msgs.len(), 2);
        assert_eq!(
            msgs[1].get("content").and_then(|c| c.as_str()),
            Some("second")
        );

        // An empty prompt is not a turn, the same rule the string shorthand
        // and the legacy `prompt` arm already follow.
        let empty = serde_json::json!({"model": "qwen-plus", "input": {"prompt": ""}});
        assert!(extract_messages_view(&empty).is_none());
    }

    #[test]
    fn test_extract_messages_view_anthropic_system() {
        let body = serde_json::json!({
            "model": "claude-3",
            "system": "You are helpful",
            "messages": [{"role": "user", "content": "Hi"}]
        });
        let (msgs, instructions) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 1);
        assert_eq!(instructions.as_deref(), Some("You are helpful"));
    }

    #[test]
    fn test_extract_messages_view_anthropic_system_array() {
        let body = serde_json::json!({
            "model": "claude-3",
            "system": [{"type": "text", "text": "sys prompt"}],
            "messages": [{"role": "user", "content": "Hi"}]
        });
        let (msgs, instructions) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 1);
        assert_eq!(instructions.as_deref(), Some("sys prompt"));
    }

    #[test]
    fn test_extract_messages_view_gemini_contents() {
        let body = serde_json::json!({
            "contents": [
                {"role": "user", "parts": [{"text": "Hello"}, {"text": "again"}]},
                {"role": "model", "parts": [{"text": "Hi there"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "list_dir", "args": {}}}]}
            ],
            "systemInstruction": {"parts": [{"text": "Be concise"}]}
        });
        let (msgs, instructions) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 3);
        assert_eq!(msgs[0]["role"], "user");
        assert_eq!(msgs[0]["content"], "Hello\nagain");
        assert_eq!(msgs[1]["role"], "assistant");
        assert_eq!(msgs[1]["content"], "Hi there");
        assert_eq!(msgs[2]["content"], "");
        assert_eq!(instructions.as_deref(), Some("Be concise"));
    }

    /// A legacy `/v1/completions` request carries its input on the top-level
    /// `prompt` field instead of a `messages` array. The path is an admitted
    /// inference endpoint, so the request creates a row and is deep-parsed,
    /// but every reader of this view answered `None` for it: the drained
    /// call kept `input_tokens` NULL and the recorded request carried no
    /// message at all. A string prompt is one user message; an array prompt
    /// is one message per element, because the batch API generates each
    /// completion independently.
    #[test]
    fn test_extract_messages_view_legacy_completion_prompt() {
        let single = serde_json::json!({
            "model": "gpt-3.5-turbo-instruct",
            "prompt": "The capital of France is",
            "max_tokens": 8,
            "stream": false
        });
        let (msgs, instructions) = extract_messages_view(&single).expect("a prompt is a message");
        assert_eq!(msgs.len(), 1);
        assert_eq!(msgs[0].get("role").and_then(|r| r.as_str()), Some("user"));
        assert_eq!(
            msgs[0].get("content").and_then(|c| c.as_str()),
            Some("The capital of France is")
        );
        assert!(instructions.is_none());

        let batch = serde_json::json!({
            "model": "gpt-3.5-turbo-instruct",
            "prompt": ["first", "second"]
        });
        let (msgs, _) = extract_messages_view(&batch).expect("a prompt array is a batch");
        assert_eq!(msgs.len(), 2);
        assert_eq!(
            msgs[1].get("content").and_then(|c| c.as_str()),
            Some("second")
        );

        // An empty prompt carries no message, like the Responses string
        // shorthand: a blank completion request is not a conversation turn.
        let empty = serde_json::json!({"model": "gpt-3.5-turbo-instruct", "prompt": ""});
        assert!(extract_messages_view(&empty).is_none());
    }

    #[test]
    fn test_extract_messages_view_gemini_no_system() {
        let body = serde_json::json!({
            "contents": [{"role": "user", "parts": [{"text": "Hi"}]}]
        });
        let (msgs, instructions) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 1);
        assert_eq!(instructions, None);
    }

    /// Parallel calls and responses retain their order, responses stay
    /// independent, and prose next to a response never contaminates its JSON.
    #[test]
    fn test_extract_messages_view_gemini_tool_parts_preserve_parallel_order() {
        let body = serde_json::json!({
            "contents": [
                {"role": "user", "parts": [{"text": "list the files"}]},
                {
                    "role": "model",
                    "parts": [
                        {"text": "let me check"},
                        {"functionCall": {"name": "list_dir", "args": {"path": "/tmp"}}},
                        {"functionCall": {"name": "read_file", "args": {"path": "/tmp/a"}}}
                    ]
                },
                {
                    "role": "user",
                    "parts": [
                        {"text": "results follow"},
                        {"functionResponse": {
                            "name": "list_dir",
                            "response": {"entries": ["a", "b"]}
                        }},
                        {"functionResponse": {
                            "name": "read_file",
                            "response": {"content": "a body"}
                        }},
                        {"text": "both returned"}
                    ]
                }
            ]
        });
        let (msgs, _) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 6);
        assert_eq!(msgs[0]["content"], "list the files");
        assert_eq!(msgs[1]["role"], "assistant");
        assert_eq!(msgs[1]["content"], "let me check");

        let calls = msgs[1]["tool_calls"].as_array().expect("tool_calls exist");
        assert_eq!(calls.len(), 2);
        assert_eq!(calls[0]["function"]["name"], "list_dir");
        assert_eq!(calls[0]["function"]["arguments"]["path"], "/tmp");
        assert_eq!(calls[1]["function"]["name"], "read_file");
        assert_eq!(calls[1]["function"]["arguments"]["path"], "/tmp/a");
        assert!(calls.iter().all(|call| call.get("id").is_none()));

        assert_eq!(msgs[2]["role"], "user");
        assert_eq!(msgs[2]["content"], "results follow");
        assert_eq!(msgs[3]["role"], "tool");
        assert_eq!(msgs[3]["name"], "list_dir");
        let first: serde_json::Value =
            serde_json::from_str(msgs[3]["content"].as_str().expect("content is a string"))
                .expect("the first response is standalone JSON");
        assert_eq!(first, serde_json::json!({"entries": ["a", "b"]}));
        assert!(msgs[3].get("tool_call_id").is_none());

        assert_eq!(msgs[4]["role"], "tool");
        assert_eq!(msgs[4]["name"], "read_file");
        let second: serde_json::Value =
            serde_json::from_str(msgs[4]["content"].as_str().expect("content is a string"))
                .expect("the second response is standalone JSON");
        assert_eq!(second, serde_json::json!({"content": "a body"}));
        assert!(msgs[4].get("tool_call_id").is_none());
        assert_eq!(msgs[5]["role"], "user");
        assert_eq!(msgs[5]["content"], "both returned");
    }

    #[test]
    fn test_extract_messages_view_gemini_text_between_calls_keeps_wire_order() {
        let body = serde_json::json!({
            "contents": [{"role": "model", "parts": [
                {"text": "first"},
                {"functionCall": {"name": "list_dir", "args": {}}},
                {"text": "second"},
                {"functionCall": {"name": "read_file", "args": {}}}
            ]}]
        });
        let (msgs, _) = extract_messages_view(&body).unwrap();
        assert_eq!(msgs.len(), 2);
        assert_eq!(msgs[0]["content"], "first");
        assert_eq!(msgs[0]["tool_calls"][0]["function"]["name"], "list_dir");
        assert_eq!(msgs[1]["content"], "second");
        assert_eq!(msgs[1]["tool_calls"][0]["function"]["name"], "read_file");
    }

    /// A tool-call-only assistant turn carries no text: its `content` must be
    /// an empty string (a null breaks the strict templates' concatenation the
    /// same way a missing key does), and binary parts contribute nothing.
    #[test]
    fn test_extract_messages_view_gemini_binary_only_content_is_dropped() {
        let body = serde_json::json!({
            "contents": [
                {"role": "user", "parts": [{"text": "look"}]},
                {
                    "role": "model",
                    "parts": [{"functionCall": {"name": "snap", "args": {}}}]
                },
                {
                    "role": "user",
                    "parts": [{"inlineData": {"mimeType": "image/png", "data": "aGk="}}]
                }
            ]
        });
        let (msgs, _) = extract_messages_view(&body).unwrap();
        assert_eq!(
            msgs.len(),
            2,
            "the binary-only content contributes no message"
        );
        assert_eq!(msgs[1]["role"], "assistant");
        assert_eq!(msgs[1]["content"], "");
        assert!(msgs[1]["tool_calls"].is_array());
    }
}
