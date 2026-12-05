//! Unified Analyzer - high-level entry point for analysis
//!
//! This module provides a unified interface for analyzing parsed and aggregated data.
//! It combines AuditAnalyzer, TokenParser, and MessageParser into a single entry point.
//!
//! # Example
//! ```rust,ignore
//! use agentsight::analyzer::Analyzer;
//! use agentsight::aggregator::AggregatedResult;
//!
//! let analyzer = Analyzer::new();
//!
//! // Analyze aggregated result
//! for result in analyzer.analyze_aggregated(&aggregated_result) {
//!     match result {
//!         AnalysisResult::Audit(record) => { /* handle audit record */ }
//!         AnalysisResult::Token(record) => { /* handle token record */ }
//!         AnalysisResult::Message(msg) => { /* handle parsed API message */ }
//!     }
//! }
//! ```

#[path = "context.rs"]
mod context;
#[cfg(test)]
#[path = "context_tests.rs"]
mod context_tests;

use crate::aggregator::AggregatedResult;
use crate::analyzer::token::{merge_response_output_text, merge_response_tool_calls};
use crate::parser::sse::{ParsedSseEvent, SSEParser};
use crate::tokenizer::LlmTokenizer;
use crate::tokenizer::get_global_tokenizer;

use super::result::{MessageTokenCount, OutputTokenCount, TokenConsumptionBreakdown};
use super::token::UsageFoldState;
use super::{
    AnalysisResult, AuditAnalyzer, HttpContext, HttpRecord, MessageParser, ParsedApiMessage,
    TokenParser, TokenRecord, TokenUsage,
};

/// Token count result for request messages
#[derive(Debug, Clone)]
pub struct RequestTokenCount {
    /// Total input tokens
    pub total_tokens: usize,
    /// Token count by role (system, user, assistant, tool)
    pub by_role: std::collections::HashMap<String, usize>,
    /// Per-message token counts with role information
    pub per_message: Vec<MessageTokenCount>,
    /// Tool definitions token count
    pub tools_tokens: usize,
    /// System prompt token count
    pub system_prompt_tokens: usize,
}

/// Token count result for response content
#[derive(Debug, Clone)]
pub struct ResponseTokenCount {
    /// Total output tokens
    pub total_tokens: usize,
    /// Output token count by content type (text, reasoning, tool_calls)
    pub by_type: std::collections::HashMap<String, usize>,
    /// Per-content-block token counts
    pub per_block: Vec<OutputTokenCount>,
}

/// Request body → the message list the chat template consumes.
///
/// Both local extractors in this module used to recognize only the shapes they
/// were written against, so a request the capture pipeline understood was
/// counted as if it carried no messages at all. Share the parser-layer
/// request view so every protocol shape is counted the same way: OpenAI `messages`,
/// Responses `input` (array or string) with `instructions`, DashScope native
/// `input.messages`, and an Anthropic top-level `system`, which is prepended as
/// a system message because the template expects it inside the array.
fn request_messages(body: &serde_json::Value) -> Option<Vec<serde_json::Value>> {
    let (mut messages, instructions) = crate::parser::llm::extract_messages_view(body)?;
    if let Some(system) = instructions.filter(|text| !text.is_empty()) {
        messages.insert(0, serde_json::json!({"role": "system", "content": system}));
    }
    Some(messages)
}

/// Estimate input tokens for callers that retain their own empty-message semantics.
///
/// A failed render has no formatted output to carry the tool definitions, so the
/// raw fallback must count them alongside the messages.
pub(crate) fn estimate_input_tokens(
    mut messages: Vec<serde_json::Value>,
    tools_json: Option<Vec<serde_json::Value>>,
    tokenizer: &LlmTokenizer,
) -> usize {
    for msg in &mut messages {
        if let Some(tool_calls) = msg.get_mut("tool_calls").and_then(|tc| tc.as_array_mut()) {
            for tool_call in tool_calls {
                if let Some(function) = tool_call.get_mut("function") {
                    if let Some(args) = function.get("arguments").and_then(|a| a.as_str()) {
                        if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(args) {
                            function["arguments"] = parsed;
                        }
                    }
                }
            }
        }
    }

    match tokenizer.apply_chat_template_with_tools(&messages, tools_json.as_deref(), true) {
        Ok(formatted) => tokenizer.count(&formatted).unwrap_or(0),
        Err(e) => {
            log::warn!("Failed to apply chat template: {e}, falling back to raw count");
            messages
                .iter()
                .chain(tools_json.iter().flatten())
                .filter_map(|value| serde_json::to_string(value).ok())
                .map(|text| tokenizer.count(&text).unwrap_or(0))
                .sum()
        }
    }
}

/// Count tokens in a request JSON using the provided tokenizer and chat template
///
/// # Arguments
/// * `request_json` - The request JSON (OpenAI format with "messages" array)
/// * `tokenizer` - The tokenizer to use for counting
/// * `chat_template` - The chat template for formatting messages
///
/// # Returns
/// `Some(RequestTokenCount)` if successful, `None` if the request has no messages
///
/// # Example
/// ```rust,ignore
/// let request = serde_json::json!({
///     "model": "qwen3.5-plus",
///     "messages": [
///         {"role": "system", "content": "You are helpful"},
///         {"role": "user", "content": "Hello"}
///     ]
/// });
/// let count = count_request_tokens(&request, tokenizer.as_ref(), template.as_ref())?;
/// println!("Total: {} tokens", count.total_tokens);
/// ```
/// Provider for the manual token counters, decided by the request path.
///
/// A host-name substring is not the path: `POST /v1/messages` is Anthropic
/// even though it never spells "anthropic", and an Anthropic request through a
/// proxy carries no such word at all. The path-based detection the message
/// parser uses is authoritative, so every provider it names keeps its own
/// label: Gemini's `:generateContent` path falls through to this counter
/// whenever its terminal `usageMetadata` was not captured, and mapping it to
/// OpenAI made the token row disagree with the audit and genai rows for the
/// same call. The DashScope/Bailian native protocol is the fourth such case:
/// its path family is not one of the message parser's providers, but the genai
/// row already labels it `dashscope`, so a native call counted here must not
/// claim to be OpenAI. Anything else stays OpenAI, which is what an
/// unrecognised completion path speaks.
fn manual_provider_from_path(path: &str) -> &'static str {
    if crate::parser::llm::is_dashscope_native_path(path) {
        return "dashscope";
    }
    match crate::analyzer::message::MessageParser::detect_provider(path) {
        Some("anthropic") => "anthropic",
        Some("sysom") => "sysom",
        Some("gemini") => "gemini",
        _ => "openai",
    }
}

pub fn count_request_tokens(
    request_json: &serde_json::Value,
    tokenizer: &LlmTokenizer,
    chat_template: &LlmTokenizer,
) -> Option<RequestTokenCount> {
    // Extract messages
    let messages = request_messages(request_json)?;

    if messages.is_empty() {
        return None;
    }

    let mut by_role: std::collections::HashMap<String, usize> = std::collections::HashMap::new();
    let mut per_message: Vec<MessageTokenCount> = Vec::new();

    // Prepare messages for apply_chat_template
    let template_messages: Vec<serde_json::Value> = messages.to_vec();

    // Extract tools JSON array for passing to template
    let tools_json: Option<Vec<serde_json::Value>> =
        crate::parser::llm::extract_tools_view(request_json);

    // Count tool definitions separately (for informational breakdown). The
    // count is also folded into the first tool-role message below so the
    // per-message distribution covers it; the reported field keeps the
    // definition count itself.
    let tool_definition_tokens: usize = tools_json
        .as_ref()
        .map(|arr| {
            arr.iter()
                .filter_map(|t| serde_json::to_string(t).ok())
                .filter_map(|s| tokenizer.count(&s).ok())
                .sum()
        })
        .unwrap_or(0);
    let mut fold_into_tool_message = tool_definition_tokens;

    // Count per-message tokens: first calculate raw token counts, then distribute total_tokens by percentage
    // Step 1: Calculate raw token count for each message
    let mut raw_per_message: Vec<(String, usize)> = Vec::new();
    for msg in messages.iter() {
        // Count tokens by serializing entire message (includes content, reasoning_content, etc.)
        let mut tokens = serde_json::to_string(msg)
            .ok()
            .and_then(|s| tokenizer.count(&s).ok())
            .unwrap_or(0);
        let role = msg
            .get("role")
            .and_then(|r| r.as_str())
            .unwrap_or("unknown")
            .to_string();
        if role == "tool" {
            tokens += fold_into_tool_message;
            fold_into_tool_message = 0;
        }
        raw_per_message.push((role, tokens));
    }

    // Step 2: Calculate total raw tokens and distribute total_tokens by percentage
    let raw_total: usize = raw_per_message.iter().map(|(_, t)| *t).sum();

    // Use apply_chat_template_with_tools to format all messages WITH tools
    // This ensures the tools instruction text is included in the total count
    let tools_slice = tools_json.as_deref();
    let total_tokens =
        match chat_template.apply_chat_template_with_tools(&template_messages, tools_slice, true) {
            Ok(formatted) => tokenizer.count(&formatted).unwrap_or(0),
            Err(e) => {
                log::warn!("Failed to apply chat template with tools: {e}");
                // Fallback: count raw content + tools separately. The manual
                // counter's own fallback sums the serialized messages, and the
                // drain fallback answers the same way; this arm used to return
                // a plain 0, so a body the template cannot render (a content
                // block array, a role-less Responses replay item) recorded a
                // zero-input breakdown next to a counted output side. Tool
                // definitions that found no tool-role message to fold into are
                // added on top, so the fallback also covers the tools the
                // template never got to render.
                raw_total + fold_into_tool_message
            }
        };

    if raw_total > 0 {
        // Distribute total_tokens proportionally based on raw token percentages
        for (role, raw_tokens) in raw_per_message.iter() {
            let actual_tokens =
                ((*raw_tokens as f64 / raw_total as f64) * total_tokens as f64).round() as usize;
            *by_role.entry(role.clone()).or_insert(0) += actual_tokens;
            per_message.push(MessageTokenCount {
                role: role.clone(),
                tokens: actual_tokens,
            });
        }
    } else {
        // Fallback: if no raw tokens, just use zeros
        for (role, _) in raw_per_message.iter() {
            per_message.push(MessageTokenCount {
                role: role.clone(),
                tokens: 0,
            });
        }
    }
    let system_prompt_tokens = by_role.get("system").cloned().unwrap_or(0);
    Some(RequestTokenCount {
        total_tokens,
        by_role,
        per_message,
        tools_tokens: tool_definition_tokens,
        system_prompt_tokens,
    })
}

/// Count tokens in response SSE chunks using the provided tokenizer
///
/// This function applies the Qwen ChatML template format to the response content
/// for accurate token counting, including special tokens like:
/// - `<|im_start|>assistant\n` - response start
/// - `<think>\n...\n</think>\n\n` - reasoning content wrapper  
/// - `<|im_end|>` - response end
/// - Tool call XML format markers
///
/// # Arguments
/// * `response_jsons` - Array of SSE response chunks (each line parsed as JSON)
/// * `tokenizer` - The tokenizer to use for counting
///
/// # Returns
/// `Some(ResponseTokenCount)` if successful, `None` if no content found
///
/// # Example
/// ```rust,ignore
/// // Read response file line by line and parse each line as JSON
/// let lines: Vec<serde_json::Value> = content.lines()
///     .filter_map(|line| serde_json::from_str(line).ok())
///     .collect();
/// let count = count_response_tokens(&lines, tokenizer.as_ref())?;
/// println!("Total: {} tokens", count.total_tokens);
/// ```
pub fn count_response_tokens(
    response_jsons: &[serde_json::Value],
    tokenizer: &LlmTokenizer,
) -> Option<ResponseTokenCount> {
    let mut by_type: std::collections::HashMap<String, usize> = std::collections::HashMap::new();
    let mut per_block: Vec<OutputTokenCount> = Vec::new();

    // Accumulate content from all SSE chunks. The shared merge counts each
    // delta once and reads the Responses closing events only as a fallback,
    // so a complete capture is not counted two or three times.
    let (all_content, all_reasoning, _) = merge_response_output_text(response_jsons);
    let tool_calls = merge_response_tool_calls(response_jsons);

    let mut has_content = false;

    // NOTE: API output token count includes:
    // - Model-generated text markers like <think>...</think> (these ARE counted)
    // - NOT special control tokens like <|im_start|>, <|im_end|> (these are NOT counted)

    // Add reasoning content with <think> wrapper (model generates these markers)
    if !all_reasoning.is_empty() {
        has_content = true;

        // Format: <think>\n{reasoning}\n</think>\n\n
        let reasoning_with_tags = format!("<think>\n{all_reasoning}\n</think>\n\n");
        let tokens = tokenizer
            .count(&reasoning_with_tags)
            .unwrap_or(all_reasoning.len() / 4);
        *by_type.entry("reasoning".to_string()).or_insert(0) += tokens;
        per_block.push(OutputTokenCount {
            content_type: "reasoning".to_string(),
            tokens,
        });
    }

    // Add text content
    if !all_content.is_empty() {
        has_content = true;

        let tokens = tokenizer
            .count(&all_content)
            .unwrap_or(all_content.len() / 4);
        *by_type.entry("text".to_string()).or_insert(0) += tokens;
        per_block.push(OutputTokenCount {
            content_type: "text".to_string(),
            tokens,
        });
    }

    // Each protocol call is complete before rendering its Qwen template.
    if !tool_calls.is_empty() {
        for aggregated in &tool_calls {
            // Now parse the aggregated "name: arguments" string
            let (name, arguments) = if let Some(pos) = aggregated.find(": ") {
                (&aggregated[..pos], &aggregated[pos + 2..])
            } else if let Some(pos) = aggregated.find(':') {
                // Handle case where there's no space after colon
                (&aggregated[..pos], &aggregated[pos + 1..])
            } else {
                ("", aggregated.as_str())
            };

            // Build Qwen tool_call template format:
            // <tool_call>
            // <function={name}>
            // <parameter={arg_name}>
            // {arg_value}
            // </parameter>
            // </function>
            // </tool_call>
            let mut tool_call_str = String::new();
            tool_call_str.push_str("<tool_call>\n<function=");
            tool_call_str.push_str(name);
            tool_call_str.push_str(">\n");

            // Parse arguments JSON and format each parameter
            if let Ok(args_json) = serde_json::from_str::<serde_json::Value>(arguments) {
                if let Some(obj) = args_json.as_object() {
                    for (arg_name, arg_value) in obj {
                        tool_call_str.push_str("<parameter=");
                        tool_call_str.push_str(arg_name);
                        tool_call_str.push_str(">\n");
                        // Format value: if string use as-is, otherwise use JSON
                        let value_str = if let Some(s) = arg_value.as_str() {
                            s.to_string()
                        } else {
                            arg_value.to_string()
                        };
                        tool_call_str.push_str(&value_str);
                        tool_call_str.push_str("\n</parameter>\n");
                    }
                }
            } else {
                // Fallback: use raw arguments string
                tool_call_str.push_str(arguments);
                tool_call_str.push('\n');
            }

            tool_call_str.push_str("</function>\n</tool_call>");

            let tokens = tokenizer
                .count(&tool_call_str)
                .unwrap_or(tool_call_str.len() / 4);
            *by_type.entry("tool_calls".to_string()).or_insert(0) += tokens;
            per_block.push(OutputTokenCount {
                content_type: "tool_calls".to_string(),
                tokens,
            });
        }

        has_content = true;
    }

    if has_content {
        let total_tokens: usize = by_type.values().sum();
        Some(ResponseTokenCount {
            total_tokens,
            by_type,
            per_block,
        })
    } else {
        None
    }
}

/// Unified analyzer for extracting records from parsed/aggregated data
///
/// This analyzer provides a unified entry point for analysis, combining:
/// - `AuditAnalyzer`: Extracts audit records from aggregated results
/// - `TokenParser`: Extracts token usage from SSE events
/// - `MessageParser`: Parses LLM API request/response bodies
/// - Optional tokenizer for computing prompt token counts
pub struct Analyzer {
    audit: AuditAnalyzer,
    token: TokenParser,
    message: MessageParser,
    /// Optional tokenizer for computing prompt token counts
    tokenizer: Option<LlmTokenizer>,
    /// Optional chat template for formatting messages
    chat_template: Option<LlmTokenizer>,
}

impl Default for Analyzer {
    fn default() -> Self {
        Self::new()
    }
}

impl Analyzer {
    /// Create a new unified analyzer without tokenizer
    pub fn new() -> Self {
        Analyzer {
            audit: AuditAnalyzer::new(),
            token: TokenParser::new(),
            message: MessageParser::new(),
            tokenizer: None,
            chat_template: None,
        }
    }

    /// Create a new unified analyzer with tokenizer for prompt token counting
    ///
    /// # Arguments
    /// * `tokenizer` - The tokenizer to use for computing prompt token counts
    /// * `chat_template` - The chat template to use for formatting messages
    ///
    /// # Example
    /// ```rust,ignore
    /// use agentsight::analyzer::Analyzer;
    /// use agentsight::tokenizer::{QwenTokenizer, ChatTemplateType};
    ///
    /// let tokenizer = QwenTokenizer::from_file("/path/to/tokenizer.json", "Qwen3.5")?;
    /// let chat_template = ChatTemplateType::Qwen.create_template();
    /// let analyzer = Analyzer::with_tokenizer(Box::new(tokenizer), chat_template);
    /// ```
    pub fn with_tokenizer(tokenizer: LlmTokenizer, chat_template: LlmTokenizer) -> Self {
        Analyzer {
            audit: AuditAnalyzer::new(),
            token: TokenParser::new(),
            message: MessageParser::new(),
            tokenizer: Some(tokenizer),
            chat_template: Some(chat_template),
        }
    }

    /// Analyze an aggregated result
    ///
    /// Returns `AnalysisResult::Audit` for LLM calls and process actions,
    /// `AnalysisResult::Token` for SSE streams containing token usage,
    /// `AnalysisResult::Message` for parsed LLM API request/response bodies,
    /// and `AnalysisResult::HttpContext` carrying the raw HTTP exchange.
    pub fn analyze_aggregated(&self, result: &AggregatedResult) -> Vec<AnalysisResult> {
        if let Some(metadata) = context::resource_abandonment(result) {
            return metadata;
        }
        if let AggregatedResult::Abandoned { reason, partial } = result {
            let mut results = self.analyze_aggregated(partial);
            results.push(AnalysisResult::Abandoned(*reason));
            return results;
        }
        let timer = crate::runtime_metrics::StageTimer::start("analyzer");
        log::debug!("Analyzing aggregated result({})", result.result_type());
        let mut results = Vec::new();

        // 1. Audit analysis for process actions (non-HTTP)
        if let AggregatedResult::ProcessComplete(_process) = result {
            if let Some(record) = self.audit.analyze(result) {
                results.push(AnalysisResult::Audit(record));
            }
            timer.record_outputs(results.len());
            return results;
        }

        let is_non_inference_operation = match result {
            AggregatedResult::HttpComplete(pair) | AggregatedResult::SseComplete(pair) => {
                crate::parser::llm::is_non_inference_operation(
                    &pair.request.method,
                    &pair.request.path,
                )
            }
            AggregatedResult::RequestOnly { request, .. } => {
                crate::parser::llm::is_non_inference_operation(&request.method, &request.path)
            }
            AggregatedResult::Http2StreamComplete(stream) => {
                crate::parser::llm::is_non_inference_operation(&stream.method(), &stream.path())
            }
            _ => false,
        };

        // 2. Token analysis - extract from SSE events or non-streaming JSON body
        let mut token_result = if is_non_inference_operation {
            None
        } else {
            match result {
                AggregatedResult::SseComplete(pair) => {
                    let pid = pair.request.source_event.pid;
                    let comm = pair.request.source_event.comm_str();
                    self.extract_token_from_sse(
                        &pair.response.sse_events,
                        pair.response.sse_continuation_bytes.as_deref(),
                        pid,
                        &comm,
                    )
                }
                AggregatedResult::ResponseOnly { response, .. }
                    if !response.sse_events.is_empty() =>
                {
                    let pid = response.pid();
                    let comm = response.parsed.source_event.comm_str();
                    self.extract_token_from_sse(
                        &response.sse_events,
                        response.sse_continuation_bytes.as_deref(),
                        pid,
                        &comm,
                    )
                }
                AggregatedResult::HttpComplete(pair) => {
                    let pid = pair.request.source_event.pid;
                    let comm = pair.request.source_event.comm_str();
                    self.extract_token_from_json_body(
                        pair.response.parsed.json_body().as_ref(),
                        pid,
                        &comm,
                    )
                }
                AggregatedResult::Http2StreamComplete(stream) => {
                    let pid = stream.pid();
                    let comm = stream.comm();
                    if let Some(events) = &stream.reduced_sse_events {
                        self.extract_token_from_sse(events, None, pid, &comm)
                    } else {
                        self.extract_token_from_json_body(
                            stream.response_json_body().as_ref(),
                            pid,
                            &comm,
                        )
                    }
                }
                _ => None,
            }
        };

        // 5. Token consumption analysis - breakdown by message role
        // This runs for any HTTP request with messages (not just SSE responses)
        // if let Some(breakdown) = self.analyze_token_consumption(result) {
        //     results.push(AnalysisResult::TokenConsumption(breakdown));
        // }

        // 3. Message analysis - parse LLM API request/response bodies
        if !is_non_inference_operation {
            if let Some(msg_result) = self.extract_message_from_http(result) {
                results.push(msg_result);
            }
        }

        // 4. HTTP data export - extract raw HTTP request/response data
        if let Some(http_record) = self.extract_http_record(result) {
            if !is_non_inference_operation && token_result.is_none() && http_record.is_sse {
                if let Some(body) = &http_record.response_body {
                    // Reduced HTTP/2 SSE streams now flow through
                    // `extract_token_from_sse` above, leaving this fallback for
                    // raw HTTP/2 SSE bodies without `reduced_sse_events` (or
                    // streams where the primary path produced no usage). It
                    // must merge like every other SSE path: Anthropic splits
                    // usage across `message_start` and `message_delta`, whose
                    // explicitly reported input/cache values are authoritative,
                    // then ends with a usage-free `message_stop`.
                    if let Ok(events) = serde_json::from_str::<Vec<serde_json::Value>>(body) {
                        let parser = TokenParser::new();
                        let mut state = UsageFoldState::default();
                        for event in &events {
                            state.note_event_metadata(event);
                            if let Some(parsed) = parser.parse_json(event) {
                                state.merge_from_event(parsed, event);
                            }
                        }
                        let usage = state.into_usage();
                        token_result = usage
                            .map(|usage| {
                                TokenRecord::new(
                                    http_record.pid,
                                    http_record.comm.clone(),
                                    usage.provider.to_string(),
                                    usage.input_tokens,
                                    usage.output_tokens,
                                )
                                .with_model(usage.model.clone().unwrap_or_default())
                                .with_cache_tokens(
                                    usage.cache_creation_input_tokens.unwrap_or(0),
                                    usage.cache_read_input_tokens.unwrap_or(0),
                                )
                            })
                            // This site runs only because the primary
                            // extraction already returned `None`, and both
                            // extractors refuse an all-zero usage. Without the
                            // same guard a zero-placeholder stream reappears
                            // here as a bogus zero row in the token database.
                            .filter(|record| record.total_tokens() > 0);
                    }
                }
            }

            // Backfill the model name from the request body (DashScope/Bailian
            // native) or Gemini URL path when the response does not carry one.
            if let Some(record) = token_result.as_mut() {
                if record.model.as_deref().unwrap_or_default().is_empty() {
                    if let Some(model) = http_record
                        .request_body
                        .as_deref()
                        .and_then(Self::model_from_request_body)
                        .or_else(|| {
                            MessageParser::gemini_model_from_path(&http_record.path)
                                .map(str::to_owned)
                        })
                    {
                        record.model = Some(model);
                    }
                }
            }

            // Extract audit from HttpRecord (only for SSE responses / LLM calls)
            // Pass token_result so audit record gets populated token counts
            if let Some(audit_record) = self.audit.analyze_http(&http_record, token_result.as_ref())
            {
                results.push(AnalysisResult::Audit(audit_record));
            }

            // The legacy path has always persisted every HTTP record, so the
            // context keeps its pre-serialized bodies and raw retention.
            results.push(AnalysisResult::HttpContext(HttpContext::new(
                true,
                http_record,
                None,
                None,
            )));
        }

        if let Some(record) = token_result {
            results.push(AnalysisResult::Token(record));
        } else if !is_non_inference_operation {
            // Fallback: manually compute tokens using get_global_tokenizer
            if let Some(record) = self.compute_tokens_manually(result) {
                results.push(AnalysisResult::Token(record));
            }
        }

        timer.record_outputs(results.len());
        results
    }

    /// Read the top-level `model` field of an LLM request body.
    fn model_from_request_body(body: &str) -> Option<String> {
        serde_json::from_str::<serde_json::Value>(body)
            .ok()?
            .get("model")?
            .as_str()
            .filter(|m| !m.is_empty())
            .map(|m| m.to_string())
    }

    /// Extract parsed API message from HTTP request/response bodies
    fn extract_message_from_http(&self, result: &AggregatedResult) -> Option<AnalysisResult> {
        // eBPF capture feeds every HTTPS connection through this pipeline, so
        // non-LLM traffic (e.g. MCP server requests) lands here too.
        // parse_by_path would reject it anyway, but only after logging a
        // per-request diagnostic; filter up front to keep such traffic out of
        // the message parse path entirely.
        if !Self::should_parse_message(result) {
            return None;
        }
        match result {
            AggregatedResult::HttpComplete(pair) => {
                let req_body = pair.request.json_body().or_else(|| {
                    MessageParser::decode_request_body(&pair.request.path, pair.request.body())
                });
                let resp_body = pair.response.parsed.json_body();
                self.analyze_message(&pair.request.path, req_body.as_ref(), resp_body.as_ref())
            }
            AggregatedResult::SseComplete(pair) => {
                let req_body = pair.request.json_body().or_else(|| {
                    MessageParser::decode_request_body(&pair.request.path, pair.request.body())
                });
                // For SSE responses, parse from SSE events
                self.analyze_message_with_sse(
                    &pair.request.path,
                    req_body.as_ref(),
                    &pair.response.sse_events,
                )
            }
            AggregatedResult::RequestOnly { request, .. } => {
                let req_body = request
                    .json_body()
                    .or_else(|| MessageParser::decode_request_body(&request.path, request.body()));
                self.analyze_message(&request.path, req_body.as_ref(), None)
            }
            AggregatedResult::Http2StreamComplete(stream) => {
                let path = stream.path();
                if path.is_empty() {
                    return None;
                }
                let req_body = stream.request_json_body().or_else(|| {
                    MessageParser::decode_request_body(&path, stream.request_body_str()?.as_bytes())
                });
                if let Some(sse_json) = stream.response_sse_json_array() {
                    return self
                        .message
                        .parse_by_path(&path, req_body.as_ref(), Some(&sse_json))
                        .map(AnalysisResult::Message);
                }
                let resp_body = stream.response_json_body();
                self.analyze_message(&path, req_body.as_ref(), resp_body.as_ref())
            }
            AggregatedResult::Abandoned { partial, .. } => self.extract_message_from_http(partial),
            AggregatedResult::ResponseOnly { .. }
            | AggregatedResult::ProcessComplete(_)
            | AggregatedResult::Http2Frames { .. } => None,
        }
    }

    /// Whether the aggregated result's request path belongs to a known LLM
    /// provider and is therefore worth message parsing.
    ///
    /// Unlike `GenAIBuilder::build_llm_call`, no `is_sse` exception is needed
    /// here: the predicate is `MessageParser::is_llm_api_path`, i.e.
    /// `detect_provider(path).is_some()`, which is the same provider set
    /// `parse_by_path` dispatches on. Any SSE stream it rejects could
    /// therefore never have produced a parsed message. The genai SSE fallback
    /// consumes the `HttpRecord` built elsewhere in `analyze_aggregated` and is
    /// unaffected by this filter.
    fn should_parse_message(result: &AggregatedResult) -> bool {
        match result {
            AggregatedResult::Abandoned { partial, .. } => Self::should_parse_message(partial),
            AggregatedResult::HttpComplete(pair) | AggregatedResult::SseComplete(pair) => {
                MessageParser::is_llm_api_path(&pair.request.path)
            }
            AggregatedResult::RequestOnly { request, .. } => {
                MessageParser::is_llm_api_path(&request.path)
            }
            AggregatedResult::Http2StreamComplete(stream) => {
                MessageParser::is_llm_api_path(&stream.path())
            }
            // Variants without a request path never reach message parsing.
            AggregatedResult::ResponseOnly { .. }
            | AggregatedResult::ProcessComplete(_)
            | AggregatedResult::Http2Frames { .. } => false,
        }
    }

    /// Parse API message from HTTP request body and SSE events
    ///
    /// This method parses LLM API request body and SSE response events
    /// to reconstruct the complete message.
    pub fn analyze_message_with_sse(
        &self,
        path: &str,
        request_body: Option<&serde_json::Value>,
        sse_events: &[ParsedSseEvent],
    ) -> Option<AnalysisResult> {
        self.message
            .parse_by_path_with_sse(path, request_body, sse_events)
            .map(AnalysisResult::Message)
    }

    /// Extract token usage from SSE events by merging field-by-field.
    ///
    /// Anthropic (and Anthropic-compatible proxies) split token usage across
    /// events: `message_start` carries `input_tokens` plus the cache counters,
    /// while the terminal `message_delta` carries only `output_tokens`. Some
    /// proxies additionally emit a zero-placeholder `message_start` or drop it
    /// entirely. Picking a single event therefore yields a bogus zero total, so
    /// we merge every parseable event, taking the max of each cumulative
    /// counter. OpenAI/Gemini pack all fields into one event, so the merge is a
    /// no-op for them.
    fn extract_token_from_sse(
        &self,
        sse_events: &[ParsedSseEvent],
        continuation_bytes: Option<&[u8]>,
        pid: u32,
        comm: &str,
    ) -> Option<TokenRecord> {
        let mut state = UsageFoldState::default();
        for event in sse_events {
            let handled_json = event.with_json(|json| {
                let Some(event_json) = json else {
                    return false;
                };
                state.note_event_metadata(event_json);
                if let Some(parsed) = self.token.parse_json(event_json) {
                    state.merge_from_event(parsed, event_json);
                }
                true
            });
            if !handled_json {
                if let Some(parsed) = self.token.parse_event(event) {
                    state.merge_unframed(parsed);
                }
            }
        }

        // The continuation buffer holds the bytes of events a TLS record split,
        // and a split event produces no `ParsedSseEvent` of its own. Its usage
        // therefore has to be merged into what the events yielded, not used
        // only as a replacement for "nothing at all": Anthropic splits its
        // counters across events (`message_start` carries input plus the cache
        // counters and a placeholder `output_tokens` of 1, the terminal
        // `message_delta` carries the final usage), so a split that lands on
        // the terminal event left preliminary counts in place while the bytes
        // that would correct them sat unread in the same call. The fold state
        // preserves cumulative counters while locking explicit authoritative
        // `message_delta` input/cache fields against stale continuation prefixes.
        let usage = self.merge_continuation_usage_with_state(state, continuation_bytes)?;

        let record = TokenRecord::new(
            pid,
            comm.to_string(),
            usage.provider.to_string(),
            usage.input_tokens,
            usage.output_tokens,
        )
        .with_model(usage.model.clone().unwrap_or_default())
        .with_cache_tokens(
            usage.cache_creation_input_tokens.unwrap_or(0),
            usage.cache_read_input_tokens.unwrap_or(0),
        );

        // NOTE: tool_calls and reasoning_content extraction from SSE events
        // is handled in genai::builder via direct SSE response body parsing.

        if record.total_tokens() == 0 {
            return None;
        }

        Some(record)
    }

    /// Merge usage recovered from SSE TLS-split continuation bytes into `state`.
    pub(super) fn merge_continuation_usage_with_state(
        &self,
        mut state: UsageFoldState,
        continuation_bytes: Option<&[u8]>,
    ) -> Option<TokenUsage> {
        let Some(extra) = continuation_bytes else {
            return state.into_usage();
        };
        let parsed_message_delta_count = state.message_delta_count;
        let mut cont_message_delta_seen = 0usize;
        // Re-parse with the legacy SSEParser, which concatenates
        // multi-line `data:` fields — what the OpenAI Responses API's
        // final `response.completed` event needs when its payload exceeds
        // a single record.
        let text = String::from_utf8_lossy(extra);
        let reassembled = SSEParser::parse_stream(&text);
        // Any bytes after the last blank line — whether an incomplete line
        // in `reassembled.remaining` or complete lines of an un-terminated
        // frame ending at `\n` — were never emitted into `reassembled.events`.
        // Frame that un-emitted tail first as `data:` events, and otherwise
        // scan only that unframed tail so already-parsed events are never
        // re-scanned while line-boundary and mid-line split tails merge.
        let unframed_tail = unframed_sse_tail(&text);
        let tail = (!unframed_tail.trim().is_empty())
            .then(|| SSEParser::parse_stream(&format!("{unframed_tail}\n\n")));
        let tail_events = tail.as_ref().map(|t| t.events.as_slice()).unwrap_or(&[]);

        for event in reassembled.events.iter().chain(tail_events.iter()) {
            let Some(parsed) = self.token.parse_data(&event.data) else {
                continue;
            };
            let event_json = serde_json::from_str::<serde_json::Value>(&event.data).ok();
            state.merge_continuation_event(
                parsed,
                event_json.as_ref(),
                parsed_message_delta_count,
                &mut cont_message_delta_seen,
            );
        }

        if !unframed_tail.trim().is_empty() && tail_events.is_empty() {
            if let Some(parsed) = self.token.parse_data(unframed_tail) {
                state.merge_unframed(parsed);
            }
        }

        if state.usage.is_none() {
            log::debug!(
                "[merge_continuation_usage] continuation buffer scan miss: len={} reassembled_events={}",
                extra.len(),
                reassembled.events.len(),
            );
        }

        state.into_usage()
    }

    fn extract_token_from_json_body(
        &self,
        json: Option<&serde_json::Value>,
        pid: u32,
        comm: &str,
    ) -> Option<TokenRecord> {
        let json = json?;
        let usage = self.token.parse_json(json)?;
        let record = TokenRecord::new(
            pid,
            comm.to_string(),
            usage.provider.to_string(),
            usage.input_tokens,
            usage.output_tokens,
        )
        .with_model(usage.model.unwrap_or_default())
        .with_cache_tokens(
            usage.cache_creation_input_tokens.unwrap_or(0),
            usage.cache_read_input_tokens.unwrap_or(0),
        );
        if record.total_tokens() > 0 {
            Some(record)
        } else {
            None
        }
    }

    /// Manually compute token counts using get_global_tokenizer
    ///
    /// This method is called when token extraction from SSE events fails.
    /// It uses the global tokenizer to compute input and output tokens
    /// from the request messages and response content.
    ///
    /// If the analyzer was created without a tokenizer (the `tokenizer`
    /// feature is disabled), the fallback is skipped to avoid triggering
    /// downloads/loads of large tokenizer models.
    pub(super) fn compute_tokens_manually(&self, result: &AggregatedResult) -> Option<TokenRecord> {
        self.tokenizer.as_ref()?;

        // Extract context from the aggregated result.
        // Both SseComplete and Http2StreamComplete are unified into
        // Vec<serde_json::Value> chunks to avoid a method-local enum
        // (which cbindgen 0.27 cannot parse).
        let (pid, comm, request_json, sse_chunks, path) = match result {
            AggregatedResult::SseComplete(pair) => {
                let chunks: Vec<serde_json::Value> = pair
                    .response
                    .sse_events
                    .iter()
                    .filter_map(|e| e.json_body())
                    .collect();
                (
                    pair.request.source_event.pid,
                    pair.request.source_event.comm_str(),
                    pair.request.json_body(),
                    chunks,
                    pair.request.path.clone(),
                )
            }
            AggregatedResult::Http2StreamComplete(stream) => {
                let chunks = stream
                    .response_sse_json_array()
                    .and_then(|v| v.as_array().cloned())
                    .unwrap_or_default();
                (
                    stream.pid(),
                    stream.comm(),
                    stream.request_json_body(),
                    chunks,
                    stream.path(),
                )
            }
            _ => return None,
        };

        // Get request JSON
        let request_json_ref = request_json.as_ref()?;

        self.compute_tokens_from_json(pid, &comm, &path, request_json_ref, &sse_chunks)
    }

    pub(super) fn compute_tokens_from_json(
        &self,
        pid: u32,
        comm: &str,
        path: &str,
        request_json_ref: &serde_json::Value,
        sse_chunks: &[serde_json::Value],
    ) -> Option<TokenRecord> {
        self.tokenizer.as_ref()?;

        // Extract model name from request body or Gemini inference URL path.
        let model = request_json_ref
            .get("model")
            .and_then(|m| m.as_str())
            .filter(|m| !m.is_empty())
            .or_else(|| MessageParser::gemini_model_from_path(path))
            .unwrap_or("unknown");

        // Try to get tokenizer for the model
        let tokenizer = match get_global_tokenizer(model) {
            Ok(t) => t,
            Err(e) => {
                log::debug!("Failed to get tokenizer for model '{model}': {e}");
                return None;
            }
        };

        // Extract provider from path
        let provider = manual_provider_from_path(path);

        let input_tokens = match request_messages(request_json_ref) {
            Some(messages) if messages.is_empty() => 0,
            Some(messages) => estimate_input_tokens(
                messages,
                crate::parser::llm::extract_tools_view(request_json_ref),
                &tokenizer,
            ) as u64,
            None => 0,
        };

        // Count output tokens from SSE events content. The shared merge counts
        // each delta once and reads the Responses closing events only as a
        // fallback, so a complete capture is not counted two or three times.
        let output_tokens = {
            let (all_content, all_reasoning, all_tool_calls) =
                merge_response_output_text(sse_chunks);

            let mut total = 0u64;

            // Count reasoning tokens
            if !all_reasoning.is_empty() {
                let reasoning_with_tags = format!("<think>\n{all_reasoning}\n</think>\n\n");
                total += tokenizer.count(&reasoning_with_tags).unwrap_or(0) as u64;
            }

            // Count text tokens
            if !all_content.is_empty() {
                total += tokenizer.count(&all_content).unwrap_or(0) as u64;
            }

            // Count tool call tokens
            if !all_tool_calls.is_empty() {
                let aggregated_tool_calls = all_tool_calls.join("");
                total += tokenizer.count(&aggregated_tool_calls).unwrap_or(0) as u64;
            }

            total
        };

        // Create TokenRecord
        let record = TokenRecord::new(
            pid,
            comm.to_string(),
            provider.to_string(),
            input_tokens,
            output_tokens,
        )
        .with_model(model.to_string());

        Some(record)
    }

    /// Extract HTTP request/response record from an aggregated result
    ///
    /// Exports the raw HTTP exchange data including method, path, headers,
    /// body, status code, and SSE event payloads for persistence.
    fn extract_http_record(&self, result: &AggregatedResult) -> Option<HttpRecord> {
        match result {
            AggregatedResult::HttpComplete(pair) => {
                let req = &pair.request;
                let resp = &pair.response;

                let request_body = req
                    .json_body()
                    .or_else(|| MessageParser::decode_request_body(&req.path, req.body()))
                    .map(|v| serde_json::to_string(&v).unwrap_or_default())
                    .or_else(|| {
                        let body = req.body();
                        if body.is_empty() {
                            None
                        } else {
                            Some(String::from_utf8_lossy(body).to_string())
                        }
                    });

                let response_body = resp
                    .parsed
                    .json_body()
                    .map(|v| serde_json::to_string(&v).unwrap_or_default())
                    .or_else(|| {
                        let body_str = resp.parsed.body_str_decompressed();
                        if body_str.is_empty() {
                            None
                        } else {
                            Some(body_str)
                        }
                    });

                Some(HttpRecord {
                    timestamp_ns: req.source_event.timestamp_ns,
                    pid: req.source_event.pid,
                    comm: req.source_event.comm_str(),
                    method: req.method.clone(),
                    path: req.path.clone(),
                    status_code: resp.status_code(),
                    request_headers: serde_json::to_string(&req.headers).unwrap_or_default(),
                    request_body,
                    response_headers: serde_json::to_string(&resp.parsed.headers)
                        .unwrap_or_default(),
                    response_body,
                    duration_ns: resp
                        .end_timestamp_ns()
                        .saturating_sub(req.source_event.timestamp_ns),
                    first_output_timestamp_ns: None,
                    is_sse: false,
                    sse_event_count: 0,
                })
            }
            AggregatedResult::SseComplete(pair) => {
                let req = &pair.request;
                let resp = &pair.response;

                let request_body = req
                    .json_body()
                    .or_else(|| MessageParser::decode_request_body(&req.path, req.body()))
                    .map(|v| serde_json::to_string(&v).unwrap_or_default())
                    .or_else(|| {
                        let body = req.body();
                        if body.is_empty() {
                            None
                        } else {
                            Some(String::from_utf8_lossy(body).to_string())
                        }
                    });

                // For SSE responses, aggregate all SSE event JSON payloads
                let sse_json_bodies = resp.json_body();
                let response_body = if sse_json_bodies.is_empty() {
                    None
                } else {
                    serde_json::to_string(&sse_json_bodies).ok()
                };

                Some(HttpRecord {
                    timestamp_ns: req.source_event.timestamp_ns,
                    pid: req.source_event.pid,
                    comm: req.source_event.comm_str(),
                    method: req.method.clone(),
                    path: req.path.clone(),
                    status_code: resp.status_code(),
                    request_headers: serde_json::to_string(&req.headers).unwrap_or_default(),
                    request_body,
                    response_headers: serde_json::to_string(&resp.parsed.headers)
                        .unwrap_or_default(),
                    response_body,
                    duration_ns: resp
                        .end_timestamp_ns()
                        .saturating_sub(req.source_event.timestamp_ns),
                    first_output_timestamp_ns: resp.first_output_timestamp_ns(),
                    is_sse: true,
                    sse_event_count: resp.sse_event_count(),
                })
            }
            AggregatedResult::RequestOnly { request, .. } => {
                let request_body = request
                    .json_body()
                    .or_else(|| MessageParser::decode_request_body(&request.path, request.body()))
                    .map(|v| serde_json::to_string(&v).unwrap_or_default())
                    .or_else(|| {
                        let body = request.body();
                        if body.is_empty() {
                            None
                        } else {
                            Some(String::from_utf8_lossy(body).to_string())
                        }
                    });

                Some(HttpRecord {
                    timestamp_ns: request.source_event.timestamp_ns,
                    pid: request.source_event.pid,
                    comm: request.source_event.comm_str(),
                    method: request.method.clone(),
                    path: request.path.clone(),
                    status_code: 0,
                    request_headers: serde_json::to_string(&request.headers).unwrap_or_default(),
                    request_body,
                    response_headers: String::new(),
                    response_body: None,
                    duration_ns: 0,
                    first_output_timestamp_ns: None,
                    is_sse: false,
                    sse_event_count: 0,
                })
            }
            AggregatedResult::Http2StreamComplete(stream) => {
                let request_body = stream.request_body_str().map(|body| {
                    MessageParser::decode_request_body(&stream.path(), body.as_bytes())
                        .map_or(body, |value| value.to_string())
                });

                // Try SSE parsing first, fallback to regular text if it fails
                // This is more robust than checking content-type header (which may fail due to HPACK)
                let parsed_sse_json = stream.response_sse_json_array();
                let sse_event_count = stream.response_sse_event_count();
                let response_body = if let Some(sse_json) = parsed_sse_json.as_ref() {
                    // Successfully parsed as SSE
                    Some(serde_json::to_string(sse_json).unwrap_or_default())
                } else {
                    // Not SSE, try regular JSON or raw text
                    stream
                        .response_json_body()
                        .map(|v| serde_json::to_string(&v).unwrap_or_default())
                        .or_else(|| stream.response_body_str())
                };
                let is_sse = stream.is_response_sse() || sse_event_count > 0;

                Some(HttpRecord {
                    timestamp_ns: stream.start_timestamp_ns,
                    pid: stream.pid(),
                    comm: stream.comm(),
                    method: stream.method(),
                    path: stream.path(),
                    status_code: stream.status_code(),
                    request_headers: stream.request_headers_json(),
                    request_body,
                    response_headers: stream.response_headers_json(),
                    response_body,
                    duration_ns: stream
                        .end_timestamp_ns
                        .saturating_sub(stream.start_timestamp_ns),
                    first_output_timestamp_ns: if is_sse {
                        stream.first_output_timestamp_ns()
                    } else {
                        None
                    },
                    is_sse,
                    sse_event_count,
                })
            }
            // ProcessComplete and ResponseOnly don't have request info, skip
            _ => None,
        }
    }

    /// Analyze an SSE event for token usage
    ///
    /// Returns `TokenUsage` if the event contains usage information.
    /// Use `analyze_sse_event_full` to get a complete `TokenRecord`.
    pub fn analyze_sse_event(&self, event: &ParsedSseEvent) -> Option<TokenUsage> {
        self.token.parse_event(event)
    }

    /// Analyze an SSE event and build a complete TokenRecord
    ///
    /// This method extracts token usage and combines it with process metadata
    /// to create a complete record suitable for storage.
    pub fn analyze_sse_event_full(
        &self,
        event: &ParsedSseEvent,
        pid: u32,
        comm: &str,
    ) -> Option<TokenRecord> {
        let usage = self.token.parse_event(event)?;

        Some(
            TokenRecord::new(
                pid,
                comm.to_string(),
                usage.provider.to_string(),
                usage.input_tokens,
                usage.output_tokens,
            )
            .with_model(usage.model.clone().unwrap_or_default())
            .with_cache_tokens(
                usage.cache_creation_input_tokens.unwrap_or(0),
                usage.cache_read_input_tokens.unwrap_or(0),
            ),
        )
    }

    /// Analyze an SSE event and return AnalysisResult
    ///
    /// Convenience method that wraps the result in `AnalysisResult::Token`.
    pub fn analyze_sse_as_result(
        &self,
        event: &ParsedSseEvent,
        pid: u32,
        comm: &str,
    ) -> Option<AnalysisResult> {
        self.analyze_sse_event_full(event, pid, comm)
            .map(AnalysisResult::Token)
    }

    /// Get reference to the audit analyzer
    pub fn audit_analyzer(&self) -> &AuditAnalyzer {
        &self.audit
    }

    /// Get reference to the token parser
    pub fn token_parser(&self) -> &TokenParser {
        &self.token
    }

    /// Get reference to the message parser
    pub fn message_parser(&self) -> &MessageParser {
        &self.message
    }

    /// Parse API message from HTTP request/response bodies
    ///
    /// This method parses LLM API request and response bodies based on the
    /// HTTP path to detect the provider (OpenAI or Anthropic).
    ///
    /// # Arguments
    /// * `path` - The HTTP request path (e.g., "/v1/chat/completions")
    /// * `request_body` - Optional JSON body from the HTTP request
    /// * `response_body` - Optional JSON body from the HTTP response
    ///
    /// # Returns
    /// * `Some(AnalysisResult::Message)` if parsing succeeds
    /// * `None` if the path doesn't match a known LLM API endpoint
    pub fn analyze_message(
        &self,
        path: &str,
        request_body: Option<&serde_json::Value>,
        response_body: Option<&serde_json::Value>,
    ) -> Option<AnalysisResult> {
        self.message
            .parse_by_path(path, request_body, response_body)
            .map(AnalysisResult::Message)
    }

    /// Parse API message and return the raw ParsedApiMessage
    ///
    /// Use this method when you need direct access to the parsed message
    /// without the AnalysisResult wrapper.
    pub fn parse_message(
        &self,
        path: &str,
        request_body: Option<&serde_json::Value>,
        response_body: Option<&serde_json::Value>,
    ) -> Option<ParsedApiMessage> {
        self.message
            .parse_by_path(path, request_body, response_body)
    }

    /// Analyze AggregatedResult and extract token consumption breakdown
    ///
    /// This is a convenience method that combines extract_token_data and
    /// compute_token_consumption into a single call.
    pub fn analyze_token_consumption(
        &self,
        result: &AggregatedResult,
    ) -> Option<TokenConsumptionBreakdown> {
        // Extract context (pid, comm) from the aggregated result (SseComplete only)
        let (pid, comm, request_json, response_jsons, path) = match result {
            AggregatedResult::SseComplete(pair) => (
                pair.request.source_event.pid,
                pair.request.source_event.comm_str(),
                pair.request.json_body(),
                // For SSE responses, get all SSE event JSONs for aggregation
                {
                    let mut res = pair.response.parsed.json_body().map_or(vec![], |x| vec![x]);
                    res.extend(pair.response.json_body());
                    res
                },
                pair.request.path.clone(),
            ),
            _ => return None,
        };

        // Get tokenizer and chat template
        let (tokenizer, chat_template) = match (&self.tokenizer, &self.chat_template) {
            (Some(t), Some(ct)) => (t, ct),
            _ => {
                log::warn!(
                    "Tokenizer or chat template not available, cannot compute accurate token consumption"
                );
                return None;
            }
        };

        // Get request JSON reference
        let request_json_ref = request_json.as_ref()?;

        // Extract model
        let model = request_json_ref
            .get("model")
            .and_then(|m| m.as_str())
            .unwrap_or("unknown")
            .to_string();

        // Extract provider from path
        let provider = manual_provider_from_path(&path).to_string();

        // Count request tokens
        let request_count = count_request_tokens(request_json_ref, tokenizer, chat_template)?;

        // Count response tokens
        let response_count = count_response_tokens(&response_jsons, tokenizer)?;

        // Build TokenConsumptionBreakdown from request and response counts
        Some(TokenConsumptionBreakdown {
            timestamp_ns: std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos() as u64)
                .unwrap_or(0),
            pid,
            comm,
            provider,
            model,
            total_input_tokens: request_count.total_tokens,
            total_output_tokens: response_count.total_tokens,
            by_role: request_count.by_role,
            per_message: request_count.per_message,
            tools_tokens: request_count.tools_tokens,
            system_prompt_tokens: request_count.system_prompt_tokens,
            output_by_type: response_count.by_type,
            output_per_block: response_count.per_block,
        })
    }
}

/// Return the slice of an SSE text buffer starting right after the last blank
/// line (or after any leading UTF-8 BOM if no blank line occurred), capturing
/// both incomplete final lines and newline-terminated unframed trailing events.
fn unframed_sse_tail(buffer: &str) -> &str {
    let bytes = buffer.as_bytes();
    let mut pos = usize::from(buffer.starts_with('\u{feff}')) * 3;
    let mut last_blank_end = pos;
    while let Some(rel) = memchr::memchr2(b'\r', b'\n', &bytes[pos..]) {
        let line_len = rel;
        let term_len = if bytes[pos + rel] == b'\r' && bytes.get(pos + rel + 1) == Some(&b'\n') {
            2
        } else {
            1
        };
        pos += line_len + term_len;
        if line_len == 0 {
            last_blank_end = pos;
        }
    }
    &buffer[last_blank_end..]
}

#[cfg(test)]
mod tests {
    /// The manual counters labelled every `/v1/messages` call openai, and
    /// `billed_input_tokens` only adds cache counters for Anthropic, so those
    /// records under-reported their cache usage.
    /// `detect_provider` names four providers; the manual-counter map moved
    /// only two of them. A Gemini generation path that lost its terminal
    /// `usageMetadata` falls through to the manual counter, and its record was
    /// then labelled openai while the audit and the genai row label the same
    /// path gemini — one call with two identities, and Gemini traffic counted
    /// under the OpenAI provider.
    #[test]
    fn manual_provider_maps_every_detected_provider() {
        for path in [
            "/v1beta/models/gemini-2.5-pro:generateContent",
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            "/v1/projects/p/locations/l/publishers/google/models/gemini-2.5-pro:streamGenerateContent",
        ] {
            assert_eq!(
                crate::analyzer::message::MessageParser::detect_provider(path),
                Some("gemini"),
                "{path} must be a detected provider"
            );
            assert_eq!(
                manual_provider_from_path(path),
                "gemini",
                "{path} is detected as gemini but the manual counter labels it otherwise"
            );
        }
    }

    /// The native DashScope path family is not one of the message parser's
    /// providers, but the genai row labels it `dashscope`. A native stream
    /// whose usage was not captured is counted by the manual counter, which
    /// used to label it openai — the same two-identities drift as the Gemini
    /// arm, one protocol further out.
    #[test]
    fn manual_provider_names_the_dashscope_native_family() {
        for path in [
            "/api/v1/services/aigc/text-generation/generation",
            "/api/v1/services/aigc/multimodal-generation/generation",
        ] {
            assert_eq!(manual_provider_from_path(path), "dashscope", "{path}");
        }
        // An OpenAI-compatible completion path through the same host is not
        // the native protocol and keeps the OpenAI label.
        assert_eq!(
            manual_provider_from_path("/compatible-mode/v1/chat/completions"),
            "openai"
        );
    }

    #[test]
    fn manual_provider_follows_the_path_not_the_host_name() {
        assert_eq!(manual_provider_from_path("/v1/messages"), "anthropic");
        assert_eq!(
            manual_provider_from_path("https://api.anthropic.com/v1/messages"),
            "anthropic"
        );
        assert_eq!(manual_provider_from_path("/proxy/v1/messages"), "anthropic");
        assert_eq!(manual_provider_from_path("/v1/chat/completions"), "openai");
        assert_eq!(manual_provider_from_path("/v1/responses"), "openai");
        assert_eq!(manual_provider_from_path("/anything"), "openai");
    }

    use super::*;
    use crate::probes::sslsniff::SslEvent;
    use std::rc::Rc;

    fn create_test_event(data: &str) -> ParsedSseEvent {
        // The event stores only its data payload; the `data:` field prefix is
        // part of the wire format, not the parsed event contents.
        let data = data.strip_prefix("data: ").unwrap_or(data);
        let ssl_event = Rc::new(SslEvent {
            source: 0,
            timestamp_ns: 1234567890,
            delta_ns: 0,
            pid: 1234,
            tid: 5678,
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
    fn test_extract_token_from_json_body_openai() {
        let analyzer = Analyzer::new();
        let json = serde_json::json!({
            "id": "chatcmpl-test",
            "model": "gpt-4o",
            "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        });
        let result = analyzer.extract_token_from_json_body(Some(&json), 1234, "test");
        assert!(result.is_some());
        let record = result.unwrap();
        assert_eq!(record.input_tokens, 10);
        assert_eq!(record.output_tokens, 5);
    }

    #[test]
    fn test_extract_token_from_json_body_none() {
        let analyzer = Analyzer::new();
        assert!(
            analyzer
                .extract_token_from_json_body(None, 1234, "test")
                .is_none()
        );
    }

    #[test]
    fn test_extract_token_from_json_body_no_usage() {
        let analyzer = Analyzer::new();
        let json = serde_json::json!({"id": "test", "choices": []});
        assert!(
            analyzer
                .extract_token_from_json_body(Some(&json), 1234, "test")
                .is_none()
        );
    }

    #[test]
    fn test_analyze_http2_stream_complete_extracts_tokens() {
        use crate::aggregator::{Http2Stream, StreamId};
        use crate::parser::{Http2FrameType, ParsedHttp2Frame};
        use crate::probes::sslsniff::SslEvent;
        use std::rc::Rc;

        let analyzer = Analyzer::new();

        let response_body = serde_json::json!({
            "id": "chatcmpl-h2-test",
            "model": "gpt-4o",
            "choices": [{"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28}
        });
        let body_bytes = serde_json::to_vec(&response_body).unwrap();

        let ssl_event = Rc::new(SslEvent {
            source: 0,
            timestamp_ns: 1_000_000_000,
            delta_ns: 0,
            pid: 2000,
            tid: 2000,
            uid: 0,
            len: body_bytes.len() as u32,
            rw: 0,
            comm: "python3".to_string(),
            buf: body_bytes.clone(),
            is_handshake: false,
            ssl_ptr: 0x5000,
        });

        let request_body =
            b"{\"model\":\"gpt-4o\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}";
        let req_event = Rc::new(SslEvent {
            source: 0,
            timestamp_ns: 900_000_000,
            delta_ns: 0,
            pid: 2000,
            tid: 2000,
            uid: 0,
            len: request_body.len() as u32,
            rw: 1,
            comm: "python3".to_string(),
            buf: request_body.to_vec(),
            is_handshake: false,
            ssl_ptr: 0x5000,
        });

        use crate::aggregator::ConnectionId;
        let mut stream = Http2Stream::new(
            StreamId {
                connection_id: ConnectionId {
                    pid: 2000,
                    ssl_ptr: 0x5000,
                },
                stream_id: 1,
            },
            900_000_000,
        );
        stream.request_headers = Some(ParsedHttp2Frame {
            frame_type: Http2FrameType::Headers,
            flags: 0x4,
            stream_id: 1,
            payload_offset: 0,
            payload_len: 0,
            source_event: Rc::clone(&req_event),
        });
        stream.decoded_request_headers = Some(vec![
            (":method".to_string(), "POST".to_string()),
            (":path".to_string(), "/v1/chat/completions".to_string()),
            ("content-type".to_string(), "application/json".to_string()),
        ]);
        stream.request_data_frames.push(ParsedHttp2Frame {
            frame_type: Http2FrameType::Data,
            flags: 0x1,
            stream_id: 1,
            payload_offset: 0,
            payload_len: request_body.len(),
            source_event: req_event,
        });
        stream.response_headers = Some(ParsedHttp2Frame {
            frame_type: Http2FrameType::Headers,
            flags: 0x4,
            stream_id: 1,
            payload_offset: 0,
            payload_len: 0,
            source_event: Rc::clone(&ssl_event),
        });
        stream.decoded_response_headers = Some(vec![
            (":status".to_string(), "200".to_string()),
            ("content-type".to_string(), "application/json".to_string()),
        ]);
        stream.response_data_frames.push(ParsedHttp2Frame {
            frame_type: Http2FrameType::Data,
            flags: 0x1,
            stream_id: 1,
            payload_offset: 0,
            payload_len: body_bytes.len(),
            source_event: ssl_event,
        });
        stream.request_complete = true;
        stream.response_complete = true;
        stream.end_timestamp_ns = 1_100_000_000;

        let agg = AggregatedResult::Http2StreamComplete(stream);
        let results = analyzer.analyze_aggregated(&agg);

        let token_result = results
            .iter()
            .find(|r| matches!(r, AnalysisResult::Token(_)));
        assert!(
            token_result.is_some(),
            "Http2StreamComplete with usage should produce a TokenRecord"
        );
        if let Some(AnalysisResult::Token(record)) = token_result {
            assert_eq!(record.input_tokens, 20);
            assert_eq!(record.output_tokens, 8);
        }
    }

    /// Build a minimal `Http2Stream` with an SSE-formatted response body
    /// (`data: {...}\n\n`) so `response_sse_json_array()` detects it as SSE.
    fn build_sse_http2_stream(
        path: &str,
        request_body: &[u8],
        sse_chunk: Option<&serde_json::Value>,
    ) -> crate::aggregator::Http2Stream {
        let response_body = sse_chunk.map_or_else(
            || "data: [DONE]\n\n".to_string(),
            |chunk| format!("data: {chunk}\n\ndata: [DONE]\n\n"),
        );
        build_http2_stream(
            path,
            request_body,
            response_body.into_bytes(),
            "text/event-stream",
        )
    }

    fn build_http2_stream(
        path: &str,
        request_body: &[u8],
        body_bytes: Vec<u8>,
        content_type: &str,
    ) -> crate::aggregator::Http2Stream {
        use crate::aggregator::{ConnectionId, Http2Stream, StreamId};
        use crate::parser::{Http2FrameType, ParsedHttp2Frame};
        use crate::probes::sslsniff::SslEvent;
        use std::rc::Rc;

        let ssl_event = Rc::new(SslEvent {
            source: 0,
            timestamp_ns: 1_000_000_000,
            delta_ns: 0,
            pid: 3000,
            tid: 3000,
            uid: 0,
            len: body_bytes.len() as u32,
            rw: 0,
            comm: "python3".to_string(),
            buf: body_bytes.clone(),
            is_handshake: false,
            ssl_ptr: 0x6000,
        });

        let req_event = Rc::new(SslEvent {
            source: 0,
            timestamp_ns: 900_000_000,
            delta_ns: 0,
            pid: 3000,
            tid: 3000,
            uid: 0,
            len: request_body.len() as u32,
            rw: 1,
            comm: "python3".to_string(),
            buf: request_body.to_vec(),
            is_handshake: false,
            ssl_ptr: 0x6000,
        });

        let mut stream = Http2Stream::new(
            StreamId {
                connection_id: ConnectionId {
                    pid: 3000,
                    ssl_ptr: 0x6000,
                },
                stream_id: 1,
            },
            900_000_000,
        );
        stream.request_headers = Some(ParsedHttp2Frame {
            frame_type: Http2FrameType::Headers,
            flags: 0x4,
            stream_id: 1,
            payload_offset: 0,
            payload_len: 0,
            source_event: Rc::clone(&req_event),
        });
        stream.decoded_request_headers = Some(vec![
            (":method".to_string(), "POST".to_string()),
            (":path".to_string(), path.to_string()),
            ("content-type".to_string(), "application/json".to_string()),
        ]);
        stream.request_data_frames.push(ParsedHttp2Frame {
            frame_type: Http2FrameType::Data,
            flags: 0x1,
            stream_id: 1,
            payload_offset: 0,
            payload_len: request_body.len(),
            source_event: req_event,
        });
        stream.response_headers = Some(ParsedHttp2Frame {
            frame_type: Http2FrameType::Headers,
            flags: 0x4,
            stream_id: 1,
            payload_offset: 0,
            payload_len: 0,
            source_event: Rc::clone(&ssl_event),
        });
        stream.decoded_response_headers = Some(vec![
            (":status".to_string(), "200".to_string()),
            ("content-type".to_string(), content_type.to_string()),
        ]);
        stream.response_data_frames.push(ParsedHttp2Frame {
            frame_type: Http2FrameType::Data,
            flags: 0x1,
            stream_id: 1,
            payload_offset: 0,
            payload_len: body_bytes.len(),
            source_event: ssl_event,
        });
        stream.request_complete = true;
        stream.response_complete = true;
        stream.end_timestamp_ns = 1_100_000_000;
        stream
    }
    fn analyze_http2_record(
        analyzer: &Analyzer,
        stream: crate::aggregator::Http2Stream,
    ) -> HttpRecord {
        analyzer
            .analyze_aggregated(&AggregatedResult::Http2StreamComplete(stream))
            .into_iter()
            .find_map(|result| match result {
                AnalysisResult::HttpContext(context) => Some(context.http),
                _ => None,
            })
            .expect("Analyzer must emit HttpContext")
    }

    #[test]
    fn http2_responses_retrieval_sse_usage_is_not_counted_again() {
        let analyzer = Analyzer::new();
        let stored_response = serde_json::json!({
            "id": "resp_h2",
            "object": "response",
            "model": "gpt-4o",
            "usage": {
                "input_tokens": 20,
                "output_tokens": 8,
                "total_tokens": 28,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0}
            }
        });
        let stream =
            build_sse_http2_stream("/v1/responses/resp_h2", br#"{}"#, Some(&stored_response));

        let results = analyzer.analyze_aggregated(&AggregatedResult::Http2StreamComplete(stream));
        assert!(
            results.iter().all(|result| !matches!(
                result,
                AnalysisResult::Token(_) | AnalysisResult::Audit(_)
            )),
            "HTTP/2 SSE recovery must not turn a retrieval into a second call: {results:?}"
        );
        assert!(results.iter().any(|result| matches!(
            result,
            AnalysisResult::HttpContext(context) if context.http.path == "/v1/responses/resp_h2"
        )));
    }

    /// An HTTP/2 SSE stream splits Anthropic usage across events and ends with a
    /// usage-free `message_stop`. Parsing only the last event therefore produced
    /// no token record at all, so h2 streaming calls were missing from the token
    /// database while the same call's genai trace showed the right usage.
    #[test]
    fn http2_sse_token_record_merges_usage_across_events() {
        let analyzer = Analyzer::new();
        let request_body = br#"{"model":"claude-sonnet-4-5","max_tokens":1024,"messages":[{"role":"user","content":"hi"}]}"#;
        let body = concat!(
            "data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":19480,",
            "\"cache_creation_input_tokens\":100,\"cache_read_input_tokens\":20565,\"output_tokens\":0}}}\n\n",
            "data: {\"type\":\"content_block_delta\",\"delta\":{\"type\":\"text_delta\",\"text\":\"hi\"}}\n\n",
            "data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},",
            "\"usage\":{\"input_tokens\":6,\"output_tokens\":105,\"cache_creation_input_tokens\":100,\"cache_read_input_tokens\":20565}}\n\n",
            "data: {\"type\":\"message_stop\"}\n\n"
        );
        let stream = build_http2_stream(
            "/v1/messages",
            request_body,
            body.as_bytes().to_vec(),
            "text/event-stream",
        );

        let record = analyzer
            .analyze_aggregated(&AggregatedResult::Http2StreamComplete(stream))
            .into_iter()
            .find_map(|result| match result {
                AnalysisResult::Token(record) => Some(record),
                _ => None,
            })
            .expect("an Anthropic h2 SSE stream must yield a merged TokenRecord");

        assert_eq!(
            record.input_tokens, 6,
            "input comes from final message_delta"
        );
        assert_eq!(record.output_tokens, 105, "output comes from message_delta");
        assert_eq!(record.cache_creation_tokens, Some(100));
        assert_eq!(record.cache_read_tokens, Some(20565));
        assert_eq!(record.total_tokens(), 20776);
        assert_eq!(record.provider, "anthropic");
    }

    /// The h2 SSE fallback runs exactly when the primary extraction returned
    /// `None`, so it must apply the same all-zero guard as
    /// `extract_token_from_sse` and `extract_token_from_json_body`. A stream
    /// whose only parseable usage is zeroed (a proxy's zero-placeholder
    /// `message_start` plus an aborted terminal `message_delta`) was rejected by
    /// the primary extraction and then re-created here, leaving a bogus
    /// zero-token row in the token database.
    #[test]
    fn http2_sse_zero_usage_does_not_produce_a_token_record() {
        let analyzer = Analyzer::new();
        let request_body = br#"{"model":"claude-sonnet-4-5","max_tokens":1024,"messages":[{"role":"user","content":"hi"}]}"#;
        let body = concat!(
            "data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":0,",
            "\"output_tokens\":0}}}\n\n",
            "data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},",
            "\"usage\":{\"output_tokens\":0}}\n\n",
            "data: {\"type\":\"message_stop\"}\n\n"
        );
        let stream = build_http2_stream(
            "/v1/messages",
            request_body,
            body.as_bytes().to_vec(),
            "text/event-stream",
        );

        let results = analyzer.analyze_aggregated(&AggregatedResult::Http2StreamComplete(stream));
        assert!(
            !results
                .iter()
                .any(|result| matches!(result, AnalysisResult::Token(_))),
            "an all-zero h2 SSE usage must not yield a TokenRecord: {results:?}"
        );
    }

    #[test]
    fn first_output_timestamp_propagates_from_http2_to_latency_metrics() {
        use crate::genai::{GenAIBuilder, GenAISemanticEvent};
        use crate::response_map::ResponseSessionMapper;
        use std::collections::HashMap;

        let analyzer = Analyzer::new();
        let request_body =
            br#"{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}"#;
        let chunk = serde_json::json!({
            "id": "chatcmpl-h2-propagation",
            "model": "gpt-4o",
            "choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]
        });
        let stream = build_sse_http2_stream("/v1/chat/completions", request_body, Some(&chunk));
        let results = analyzer.analyze_aggregated(&AggregatedResult::Http2StreamComplete(stream));

        let http = results
            .iter()
            .find_map(|result| match result {
                AnalysisResult::HttpContext(context) => Some(&context.http),
                _ => None,
            })
            .expect("Analyzer must emit HttpContext");
        assert_eq!(http.first_output_timestamp_ns, Some(1_000_000_000));
        assert!(http.is_sse);

        let builder = GenAIBuilder::new();
        let mapper = ResponseSessionMapper::new();
        let cache = HashMap::<u32, String>::new();
        let (built, pending) = builder.build_with_pending(&results, &mapper, &cache);
        let call = built
            .events
            .into_iter()
            .find_map(|event| match event {
                GenAISemanticEvent::LLMCall(call) => Some(call),
                _ => None,
            })
            .expect("GenAIBuilder must emit LLMCall");
        assert_eq!(
            call.metadata.get("first_output_timestamp_ns"),
            Some(&"1000000000".to_string())
        );

        let event = GenAISemanticEvent::LLMCall(call);
        let path = std::env::temp_dir().join(format!(
            "agentsight_analyzer_latency_{}.db",
            std::process::id()
        ));
        let _ = std::fs::remove_file(&path);
        let store = crate::storage::sqlite::genai::GenAISqliteStore::new_with_path(
            &path,
            crate::config::PeriodicStoragePolicy::default(),
        )
        .unwrap();
        if let Some(info) = pending.as_ref() {
            store.insert_pending(info).unwrap();
        }
        store.complete_pending(&event).unwrap();

        let metrics = store.get_latency_metrics(0, 2_000_000_000, None).unwrap();
        assert_eq!(metrics.len(), 1);
        assert_eq!(metrics[0].streaming_call_count, 1);
        assert_eq!(
            metrics[0].ttft_ms.as_ref().map(|metric| metric.p50),
            Some(100.0)
        );

        drop(store);
        let _ = std::fs::remove_file(path);
    }

    /// Regression for #3129: a native DashScope streaming call carries its
    /// streaming switch in the `X-DashScope-SSE` request header, not the body
    /// "stream" field, so the pending row is inserted with is_sse=0. The
    /// observed value must be backfilled by `complete_pending`, otherwise
    /// `streaming_call_count` misses every native streaming call.
    #[test]
    fn native_dashscope_sse_backfills_is_sse_end_to_end() {
        use crate::genai::{GenAIBuilder, GenAISemanticEvent};
        use crate::response_map::ResponseSessionMapper;
        use std::collections::HashMap;

        let analyzer = Analyzer::new();
        // Native DashScope body: no top-level "stream" field.
        let request_body = br#"{"model":"qwen-flash","input":{"messages":[{"role":"user","content":"hi"}]},"parameters":{"incremental_output":true,"result_format":"message"}}"#;
        let chunk = serde_json::json!({
            "output": {"choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}]},
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            "request_id": "native-sse-e2e"
        });
        let stream = build_sse_http2_stream(
            "/api/v1/services/aigc/text-generation/generation",
            request_body,
            Some(&chunk),
        );
        let results = analyzer.analyze_aggregated(&AggregatedResult::Http2StreamComplete(stream));
        let http = results
            .iter()
            .find_map(|result| match result {
                AnalysisResult::HttpContext(context) => Some(&context.http),
                _ => None,
            })
            .expect("Analyzer must emit HttpContext");
        assert!(http.is_sse, "native SSE response must be observed");

        let builder = GenAIBuilder::new();
        let mapper = ResponseSessionMapper::new();
        let cache = HashMap::<u32, String>::new();
        let (built, pending) = builder.build_with_pending(&results, &mapper, &cache);
        // The request body has no "stream" field — the pending row captures
        // the request-side view (is_sse=false), the #3129 starting state.
        assert_eq!(pending.as_ref().map(|p| p.is_sse), Some(false));

        let event = built
            .events
            .into_iter()
            .find(|event| matches!(event, GenAISemanticEvent::LLMCall(_)))
            .expect("GenAIBuilder must emit LLMCall");

        let path =
            std::env::temp_dir().join(format!("agentsight_native_sse_{}.db", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let store = crate::storage::sqlite::genai::GenAISqliteStore::new_with_path(
            &path,
            crate::config::PeriodicStoragePolicy::default(),
        )
        .unwrap();
        if let Some(info) = pending.as_ref() {
            store.insert_pending(info).unwrap();
        }
        store.complete_pending(&event).unwrap();

        let metrics = store.get_latency_metrics(0, 2_000_000_000, None).unwrap();
        assert_eq!(metrics.len(), 1);
        assert_eq!(
            metrics[0].streaming_call_count, 1,
            "native streaming call must be counted after is_sse backfill (#3129)"
        );

        drop(store);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn test_extract_message_from_http_parses_openai_sse_request() {
        // SSE-shaped OpenAI response: branch A now delegates to parse_by_path
        // (restored), so the request body is parsed even though the OpenAI
        // parser does not deep-parse the SSE response array — that part is
        // still reconstructed by genai::GenAIBuilder's SSE fallback.
        let analyzer = Analyzer::new();
        let request_body = br#"{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}"#;
        let chunk = serde_json::json!({
            "id": "chatcmpl-h2-sse",
            "model": "gpt-4o",
            "choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]
        });
        let stream = build_sse_http2_stream("/v1/chat/completions", request_body, Some(&chunk));

        let agg = AggregatedResult::Http2StreamComplete(stream);
        let result = analyzer.extract_message_from_http(&agg);
        assert!(result.is_some());
    }

    #[test]
    fn test_extract_message_from_http_still_parses_sysom_sse() {
        // SysOM's llmParamString/tool_use envelope has no HttpRecord-based
        // fallback, so branch A must keep deep-parsing it even over SSE.
        let analyzer = Analyzer::new();
        let params = serde_json::json!({
            "model": "qwen3-coder-plus",
            "messages": [{"role": "user", "content": "hi"}]
        });
        let request_body_val = serde_json::json!({"llmParamString": params.to_string()});
        let request_body = request_body_val.to_string().into_bytes();
        let chunk = serde_json::json!({
            "choices": [{"message": {"content": "hi", "tool_use": null}}]
        });
        let stream = build_sse_http2_stream(
            "/api/v1/copilot/generate_copilot",
            &request_body,
            Some(&chunk),
        );

        let agg = AggregatedResult::Http2StreamComplete(stream);
        let result = analyzer.extract_message_from_http(&agg);
        match result {
            Some(AnalysisResult::Message(ParsedApiMessage::SysomMessage {
                response: Some(resp),
                ..
            })) => {
                assert_eq!(resp.choices[0].message.content, "hi");
            }
            other => panic!("expected SysomMessage with response, got {other:?}"),
        }
    }

    #[test]
    fn test_should_parse_message_rejects_non_llm_path() {
        // MCP servers stream JSON-RPC over percent-encoded paths like the one
        // below. The discriminating point is the pre-filter branch itself:
        // parse_by_path returned None for such paths even before the filter
        // existed, so only a direct assertion on should_parse_message can
        // fail if the filter is removed.
        let analyzer = Analyzer::new();
        let request_body = br#"{"jsonrpc":"2.0","method":"tools/list","id":1}"#;
        let chunk = serde_json::json!({"jsonrpc": "2.0", "id": 1, "result": {}});
        let stream = build_sse_http2_stream(
            "/@modelcontextprotocol%2fserver-everything",
            request_body,
            Some(&chunk),
        );
        let agg = AggregatedResult::Http2StreamComplete(stream);

        assert!(!Analyzer::should_parse_message(&agg));
        assert!(analyzer.extract_message_from_http(&agg).is_none());

        // Positive control: the same filter must pass LLM paths (SSE
        // included), otherwise it would silently drop provider traffic.
        let llm_stream = build_sse_http2_stream(
            "/v1/chat/completions",
            br#"{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}"#,
            Some(&serde_json::json!({"id": "chatcmpl-1"})),
        );
        assert!(Analyzer::should_parse_message(
            &AggregatedResult::Http2StreamComplete(llm_stream)
        ));
    }

    #[test]
    fn http2_sse_without_observable_output_remains_streaming() {
        let analyzer = Analyzer::new();
        let request_body =
            br#"{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}"#;
        let stream = build_sse_http2_stream("/v1/chat/completions", request_body, None);

        let http = analyze_http2_record(&analyzer, stream);

        assert!(http.is_sse);
        assert_eq!(http.first_output_timestamp_ns, None);
        assert_eq!(http.sse_event_count, 1);
    }

    #[test]
    fn http2_metadata_only_sse_keeps_streaming_identity_without_first_output() {
        let analyzer = Analyzer::new();
        let request_body =
            br#"{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}"#;
        let stream = build_sse_http2_stream(
            "/v1/chat/completions",
            request_body,
            Some(&serde_json::json!({"type": "response.created"})),
        );

        let http = analyze_http2_record(&analyzer, stream);

        assert!(http.is_sse);
        assert_eq!(http.first_output_timestamp_ns, None);
        assert_eq!(http.sse_event_count, 2);
    }

    #[test]
    fn http2_ordinary_json_response_is_not_streaming() {
        let analyzer = Analyzer::new();
        let request_body =
            br#"{"model":"gpt-4o","stream":false,"messages":[{"role":"user","content":"hi"}]}"#;
        let stream = build_http2_stream(
            "/v1/chat/completions",
            request_body,
            br#"{"id":"non-sse","choices":[]}"#.to_vec(),
            "application/json",
        );

        let http = analyze_http2_record(&analyzer, stream);

        assert!(!http.is_sse);
        assert_eq!(http.first_output_timestamp_ns, None);
        assert_eq!(http.sse_event_count, 0);
    }

    #[test]
    fn test_extract_token_from_json_body_zero_tokens() {
        let analyzer = Analyzer::new();
        let json = serde_json::json!({
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        });
        assert!(
            analyzer
                .extract_token_from_json_body(Some(&json), 1234, "test")
                .is_none()
        );
    }

    #[test]
    fn test_extract_token_from_sse_continuation_buffer() {
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            "data: {\"type\":\"response.output_text.delta\"}",
        )];
        let continuation = br#"event:response.completed
data:{"usage":{"input_tokens":57,"output_tokens":3}}"#;
        let record = analyzer
            .extract_token_from_sse(&events, Some(continuation), 1234, "test")
            .expect("should recover from continuation buffer");
        assert_eq!(record.input_tokens, 57);
        assert_eq!(record.output_tokens, 3);
    }

    #[test]
    fn test_extract_token_from_sse_events_only_no_usage() {
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            "data: {\"type\":\"response.output_text.delta\"}",
        )];
        assert!(
            analyzer
                .extract_token_from_sse(&events, None, 1234, "test")
                .is_none()
        );
    }

    #[test]
    fn test_extract_token_from_sse_continuation_buffer_scan_fallback() {
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            "data: {\"type\":\"response.output_text.delta\"}",
        )];
        // Truncated JSON that is neither valid JSON nor well-formed SSE, but
        // still carries token fields. This exercises the regex-free scan
        // fallback (lines 633-642).
        let continuation = b"{\"input_tokens\":57,\"output_tokens\":3";
        let record = analyzer
            .extract_token_from_sse(&events, Some(continuation), 1234, "test")
            .expect("should recover via partial scan");
        assert_eq!(record.input_tokens, 57);
        assert_eq!(record.output_tokens, 3);
    }

    #[test]
    fn test_extract_token_from_sse_keeps_partial_event_scan_fallback() {
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            r#"{"usage":{"input_tokens":57,"output_tokens":3"#,
        )];
        let record = analyzer
            .extract_token_from_sse(&events, None, 1234, "test")
            .expect("partial SSE event should retain scanned token usage");
        assert_eq!(record.input_tokens, 57);
        assert_eq!(record.output_tokens, 3);
    }

    #[test]
    fn test_extract_token_from_sse_continuation_no_usage_returns_none() {
        // Continuation buffer with no parseable token data at all.
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            "data: {\"type\":\"response.output_text.delta\"}",
        )];
        let continuation = b"event: response.completed\ndata: {\"id\":\"resp_001\"}\n\n";
        let result = analyzer.extract_token_from_sse(&events, Some(continuation), 1234, "test");
        assert!(result.is_none(), "should return None when no usage found");
    }

    #[test]
    fn test_extract_token_from_sse_anthropic_official_merges_start_and_delta() {
        // DashScope's terminal message_delta carries the final four usage
        // counters; message_start provides the provisional input snapshot.
        let analyzer = Analyzer::new();
        let events = vec![
            create_test_event(
                "data: {\"type\":\"message_start\",\"message\":{\"model\":\"claude-sonnet-4-5\",\"usage\":{\"input_tokens\":1234,\"output_tokens\":1}}}",
            ),
            create_test_event(
                "data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"input_tokens\":1234,\"output_tokens\":42,\"cache_creation_input_tokens\":5678,\"cache_read_input_tokens\":90}}",
            ),
        ];
        let record = analyzer
            .extract_token_from_sse(&events, None, 1234, "test")
            .expect("should merge start + delta");
        assert_eq!(record.input_tokens, 1234);
        assert_eq!(record.output_tokens, 42);
        assert_eq!(record.cache_creation_tokens, Some(5678));
        assert_eq!(record.cache_read_tokens, Some(90));
    }

    #[test]
    fn test_extract_token_from_sse_uses_dashscope_terminal_input() {
        let analyzer = Analyzer::new();
        let events = vec![
            create_test_event(
                "{\"type\":\"message_start\",\"message\":{\"model\":\"qwen3.7-max\",\"usage\":{\"input_tokens\":19247,\"output_tokens\":0}}}",
            ),
            create_test_event(
                "{\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"input_tokens\":6,\"output_tokens\":241,\"cache_creation_input_tokens\":20351,\"cache_read_input_tokens\":0}}",
            ),
        ];

        let record = analyzer
            .extract_token_from_sse(&events, None, 1234, "openclaw")
            .expect("final Anthropic-compatible usage must produce a record");
        assert_eq!(record.input_tokens, 6);
        assert_eq!(record.output_tokens, 241);
        assert_eq!(record.cache_creation_tokens, Some(20351));
        assert_eq!(record.total_tokens(), 20598);
    }

    /// Anthropic splits its counters across events, and the terminal one can be
    /// split by a TLS record — in which case it produces no `ParsedSseEvent` and
    /// its bytes exist only in the continuation buffer. That buffer used to be
    /// consulted only when *no* event yielded usage, so the terminal event's
    /// real count was invisible whenever the earlier `message_start` had already
    /// supplied the placeholder `output_tokens: 1`.
    #[test]
    fn a_split_terminal_usage_event_is_merged_into_the_partial_counters() {
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            "data: {\"type\":\"message_start\",\"message\":{\"model\":\"claude-sonnet-4-5\",\"usage\":{\"input_tokens\":1234,\"output_tokens\":1}}}",
        )];
        // The tail of the terminal event, as the aggregator buffered it: the
        // parser keeps no cross-read remainder, so these bytes arrive as RawData.
        let continuation = b"data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":42}}\n\n";

        let record = analyzer
            .extract_token_from_sse(&events, Some(continuation), 1234, "test")
            .expect("the split terminal event must still produce a record");

        assert_eq!(record.input_tokens, 1234);
        assert_eq!(record.output_tokens, 42);
    }

    #[test]
    fn a_continuation_terminal_delta_replaces_preliminary_input() {
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            "{\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":19247,\"output_tokens\":0}}}",
        )];
        let continuation = b"data: {\"type\":\"message_delta\",\"usage\":{\"input_tokens\":6,\"output_tokens\":241,\"cache_creation_input_tokens\":20351}}\n\n";

        let record = analyzer
            .extract_token_from_sse(&events, Some(continuation), 1234, "test")
            .expect("the event usage must be kept");

        assert_eq!(record.input_tokens, 6);
        assert_eq!(record.output_tokens, 241);
        assert_eq!(record.total_tokens(), 20598);
    }

    #[test]
    fn unterminated_continuation_terminal_delta_merges_with_start() {
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            "data: {\"type\":\"message_start\",\"message\":{\"model\":\"claude-sonnet-4-5\",\"usage\":{\"input_tokens\":1234,\"output_tokens\":1}}}",
        )];
        // Stream ended after message_delta before a trailing `\n\n` separator:
        // `SSEParser::parse_stream` leaves this in `reassembled.remaining`.
        let continuation = b"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"input_tokens\":6,\"output_tokens\":42,\"cache_creation_input_tokens\":500}}";

        let record = analyzer
            .extract_token_from_sse(&events, Some(continuation), 1234, "test")
            .expect("unterminated terminal delta in remaining must merge");

        assert_eq!(record.input_tokens, 6);
        assert_eq!(record.output_tokens, 42);
        assert_eq!(record.cache_creation_tokens, Some(500));
    }

    #[test]
    fn truncated_continuation_delta_raises_placeholder_output_tokens() {
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            "data: {\"type\":\"message_start\",\"message\":{\"model\":\"claude-sonnet-4-5\",\"usage\":{\"input_tokens\":1234,\"output_tokens\":1}}}",
        )];
        // Truncated JSON inside the un-delimited tail of continuation_bytes.
        let continuation = b"event: message_delta\ndata: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":42";

        let record = analyzer
            .extract_token_from_sse(&events, Some(continuation), 1234, "test")
            .expect("truncated tail delta in remaining must update output_tokens");

        assert_eq!(record.input_tokens, 1234);
        assert_eq!(record.output_tokens, 42);
    }

    #[test]
    fn newline_terminated_unframed_delta_without_prior_usage_recovers_tokens() {
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            "data: {\"type\":\"content_block_delta\",\"delta\":{\"text\":\"hi\"}}",
        )];
        // Single trailing `\n` without the blank `\n\n` terminator: `parse_stream`
        // consumes the line yet leaves both `events` and `remaining` empty.
        let continuation =
            b"event: message_delta\ndata: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":42}}\n";

        let record = analyzer
            .extract_token_from_sse(&events, Some(continuation), 1234, "test")
            .expect("newline-terminated unframed tail must still yield usage");

        assert_eq!(record.input_tokens, 0);
        assert_eq!(record.output_tokens, 42);
    }

    #[test]
    fn newline_terminated_unframed_delta_merges_with_start() {
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            "data: {\"type\":\"message_start\",\"message\":{\"model\":\"claude-sonnet-4-5\",\"usage\":{\"input_tokens\":1234,\"output_tokens\":1}}}",
        )];
        let continuation = b"event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":1234,\"output_tokens\":1}}}\n\nevent: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"input_tokens\":6,\"output_tokens\":42}}\n";

        let record = analyzer
            .extract_token_from_sse(&events, Some(continuation), 1234, "test")
            .expect("newline-terminated unframed delta after prior frame must merge");

        assert_eq!(record.input_tokens, 6);
        assert_eq!(record.output_tokens, 42);
    }

    #[test]
    fn test_extract_token_from_sse_anthropic_no_message_start() {
        // Dialect B: proxy strips message_start entirely; only message_delta
        // (output-only) survives. Must still yield output_tokens rather than
        // being dropped by a mandatory input_tokens requirement.
        let analyzer = Analyzer::new();
        let events = vec![create_test_event(
            "data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":42}}",
        )];
        let record = analyzer
            .extract_token_from_sse(&events, None, 1234, "test")
            .expect("output-only delta should still produce a record");
        assert_eq!(record.input_tokens, 0);
        assert_eq!(record.output_tokens, 42);
    }

    #[test]
    fn test_extract_token_from_sse_anthropic_zero_placeholder_start() {
        // Dialect C: proxy sends a zero-placeholder message_start followed by
        // the real output in message_delta. The zero start must not mask the
        // delta's output_tokens.
        let analyzer = Analyzer::new();
        let events = vec![
            create_test_event(
                "data: {\"type\":\"message_start\",\"message\":{\"model\":\"claude-sonnet-4-5\",\"usage\":{\"input_tokens\":0,\"output_tokens\":0}}}",
            ),
            create_test_event(
                "data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":42}}",
            ),
        ];
        let record = analyzer
            .extract_token_from_sse(&events, None, 1234, "test")
            .expect("zero placeholder must not mask delta output");
        assert_eq!(record.input_tokens, 0);
        assert_eq!(record.output_tokens, 42);
    }

    #[test]
    fn test_analyze_aggregated_response_only_with_sse() {
        use crate::aggregator::{AggregatedResponse, ConnectionId};
        use crate::parser::http::ParsedResponse;

        let analyzer = Analyzer::new();

        let resp_buf = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n";
        let ssl_event = Rc::new(SslEvent {
            source: 0,
            timestamp_ns: 1_000_000_000,
            delta_ns: 0,
            pid: 3000,
            tid: 3000,
            uid: 0,
            len: resp_buf.len() as u32,
            rw: 0,
            comm: "python3".to_string(),
            buf: resp_buf.to_vec(),
            is_handshake: false,
            ssl_ptr: 0x9000,
        });

        let parsed_response = ParsedResponse {
            version: 11,
            status_code: 200,
            reason: "OK".to_string(),
            headers: std::collections::HashMap::new(),
            body_offset: 0,
            body_len: 0,
            source_event: ssl_event,
        };

        let mut aggregated_response = AggregatedResponse::from_parsed(parsed_response);
        let usage_event =
            create_test_event("data: {\"usage\":{\"prompt_tokens\":42,\"completion_tokens\":7}}");
        aggregated_response.set_sse_events(vec![usage_event]);

        let result = AggregatedResult::ResponseOnly {
            connection_id: ConnectionId {
                pid: 3000,
                ssl_ptr: 0x9000,
            },
            response: aggregated_response,
        };

        let results = analyzer.analyze_aggregated(&result);
        let token_result = results
            .iter()
            .find(|r| matches!(r, AnalysisResult::Token(_)));
        assert!(
            token_result.is_some(),
            "ResponseOnly with SSE usage should produce a TokenRecord"
        );
        if let Some(AnalysisResult::Token(record)) = token_result {
            assert_eq!(record.input_tokens, 42);
            assert_eq!(record.output_tokens, 7);
        }
    }

    /// Anthropic carries the system prompt outside the messages array; the
    /// template only sees the array, so the request used to be counted without
    /// its system prompt.
    #[test]
    fn request_messages_includes_the_anthropic_system_prompt() {
        let body = serde_json::json!({
            "model": "claude-x",
            "system": "SYSPROMPT",
            "messages": [{"role": "user", "content": "hi"}]
        });
        let messages = request_messages(&body).expect("messages exist");
        assert_eq!(messages.len(), 2);
        assert_eq!(messages[0]["role"], "system");
        assert_eq!(messages[0]["content"], "SYSPROMPT");
        assert_eq!(messages[1]["content"], "hi");
    }

    /// DashScope's native protocol wraps the messages under `input`; the local
    /// extractors only looked at a top-level `messages`, so such a request
    /// produced no count at all.
    #[test]
    fn request_messages_reads_dashscope_native_input_messages() {
        let body = serde_json::json!({
            "model": "qwen-flash",
            "input": {"messages": [{"role": "user", "content": "hi"}]},
            "parameters": {"incremental_output": true, "result_format": "message"}
        });
        let messages = request_messages(&body).expect("input.messages exists");
        assert_eq!(messages.len(), 1);
        assert_eq!(messages[0]["role"], "user");
        assert_eq!(messages[0]["content"], "hi");
    }

    /// Guard: the shapes the extractors already handled keep theirs.
    #[test]
    fn request_messages_keeps_the_existing_shapes() {
        let chat = serde_json::json!({"messages": [{"role": "user", "content": "a"}]});
        assert_eq!(request_messages(&chat).map(|m| m.len()), Some(1));

        let responses = serde_json::json!({
            "input": [{"role": "user", "content": "b"}],
            "instructions": "INSTR"
        });
        let messages = request_messages(&responses).expect("input array");
        assert_eq!(messages[0]["role"], "system");
        assert_eq!(messages[0]["content"], "INSTR");
        assert_eq!(messages[1]["content"], "b");

        assert!(request_messages(&serde_json::json!({"model": "x"})).is_none());
    }

    /// Minimal word-level tokenizer so the manual counters run without the
    /// network or the real Qwen tokenizer, which is not vendored here.
    fn fixture_word_level_tokenizer(suffix: &str) -> LlmTokenizer {
        let dir = std::env::temp_dir().join(format!(
            "agentsight_analyzer_fixture_{suffix}_{}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).expect("create fixture dir");
        let tokenizer_path = dir.join("tokenizer.json");
        let config_path = dir.join("tokenizer_config.json");
        std::fs::write(
            &tokenizer_path,
            r#"{
  "version": "1.0",
  "truncation": null,
  "padding": null,
  "added_tokens": [],
  "normalizer": null,
  "pre_tokenizer": {"type": "Whitespace"},
  "post_processor": null,
  "decoder": null,
  "model": {"type": "WordLevel", "vocab": {"[UNK]": 0}, "unk_token": "[UNK]"}
}"#,
        )
        .expect("write tokenizer.json");
        std::fs::write(
            &config_path,
            r#"{
  "tokenizer_class": "PreTrainedTokenizerFast",
  "chat_template": "{% for message in messages %}{{ message['role'] + '\n' + message['content'] + '\n' }}{% endfor %}",
  "bos_token": null,
  "eos_token": null,
  "unk_token": "[UNK]",
  "model_max_length": 32768
}"#,
        )
        .expect("write tokenizer config");
        LlmTokenizer::from_file(&tokenizer_path, &config_path).expect("fixture tokenizer loads")
    }

    /// A Responses turn whose output is a function call must be counted: the
    /// extractor recognised none of the protocol's function-call events, so
    /// `by_type["tool_calls"]` stayed absent and a tool-only turn counted as
    /// producing nothing. `count_response_tokens` is the consumer that fixes
    /// the `name: arguments` shape the fragments must reconstruct.
    #[test]
    fn count_response_tokens_counts_responses_function_calls() {
        let tokenizer = fixture_word_level_tokenizer("responses_fc");
        let response_jsons = vec![
            serde_json::json!({
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "read_file",
                },
            }),
            serde_json::json!({
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_1",
                "output_index": 0,
                "delta": "{\"path\":",
            }),
            serde_json::json!({
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_1",
                "output_index": 0,
                "delta": "\"/tmp/a.md\"}",
            }),
        ];

        let count = count_response_tokens(&response_jsons, &tokenizer).expect("count");

        assert!(
            count.by_type.get("tool_calls").copied().unwrap_or(0) > 0,
            "the Responses function call must be counted, got {:?}",
            count.by_type
        );
        assert!(
            count.total_tokens > 0,
            "a tool-only Responses turn must not count as zero output tokens"
        );
    }

    /// Parallel Responses function calls are announced by separate
    /// `response.output_item.added` events with their own deltas. The
    /// counter used to join every fragment into ONE `name: arguments`
    /// string, so the second call's announcement landed inside the first
    /// call's arguments: the concatenated JSON failed to parse, the render
    /// fell back to raw text, and every name after the first was lost.
    /// Two identical calls must count exactly twice one call.
    #[test]
    fn count_response_tokens_counts_parallel_tool_calls_separately() {
        let tokenizer = fixture_word_level_tokenizer("responses_parallel");

        let added = |name: &str, id: &str| {
            serde_json::json!({
                "type": "response.output_item.added",
                "output_index": if id == "fc_1" { 0 } else { 1 },
                "item": {
                    "type": "function_call",
                    "id": id,
                    "call_id": id,
                    "name": name,
                },
            })
        };
        let delta = |fragment: &str, id: &str| {
            serde_json::json!({
                "type": "response.function_call_arguments.delta",
                "item_id": id,
                "output_index": if id == "fc_1" { 0 } else { 1 },
                "delta": fragment,
            })
        };

        let one_call = vec![added("read_file", "fc_1"), delta("{\"cmd\":\"a\"}", "fc_1")];
        let single =
            count_response_tokens(&one_call, &tokenizer).expect("single call must be countable");
        let single_tool_tokens = single
            .by_type
            .get("tool_calls")
            .copied()
            .expect("the single call must render a tool_calls block");

        let two_calls = vec![
            added("read_file", "fc_1"),
            delta("{\"cmd\":\"a\"}", "fc_1"),
            added("write_file", "fc_2"),
            delta("{\"cmd\":\"b\"}", "fc_2"),
        ];
        let double = count_response_tokens(&two_calls, &tokenizer)
            .expect("parallel calls must be countable");

        assert_eq!(
            double.by_type.get("tool_calls").copied(),
            Some(2 * single_tool_tokens),
            "two identical calls must count exactly twice one call, got {:?} vs {}",
            double.by_type,
            single_tool_tokens
        );
        assert_eq!(
            double
                .per_block
                .iter()
                .filter(|b| b.content_type == "tool_calls")
                .count(),
            2
        );
    }
}
