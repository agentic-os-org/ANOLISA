//! Token Parser - Extract token usage from SSE events
//!
//! This module provides functionality to extract LLM token usage information
//! from SSE (Server-Sent Events) streaming responses.
//!
//! Supported providers:
//! - OpenAI (GPT-4, GPT-3.5, etc.)
//! - Anthropic (Claude)
//! - Gemini
//!
//! # Example
//! ```rust,ignore
//! use agentsight::analyzer::token::{TokenParser, TokenUsage};
//! use agentsight::parser::ParsedSseEvent;
//!
//! let parser = TokenParser::new();
//! for event in sse_events {
//!     if let Some(usage) = parser.parse_event(&event) {
//!         println!("Tokens: {} in, {} out", usage.input_tokens, usage.output_tokens);
//!     }
//! }
//! ```

use std::borrow::Cow;

use super::{LLMProvider, TokenUsage, detect_provider_from_usage, extract_usage_object};
use crate::parser::sse::ParsedSseEvent;

/// Token parser for extracting usage from SSE events
pub struct TokenParser;

impl TokenParser {
    /// Create a new token parser
    pub fn new() -> Self {
        TokenParser
    }

    /// Parse token usage from a ParsedSseEvent
    ///
    /// Returns `Some(TokenUsage)` if the event contains usage information,
    /// `None` otherwise.
    pub fn parse_event(&self, event: &ParsedSseEvent) -> Option<TokenUsage> {
        // Get event data as string; use lossy decoding so a split multibyte
        // UTF-8 sequence at a truncation boundary does not discard recoverable
        // ASCII usage counters.
        let data = event.data();
        let data_str = String::from_utf8_lossy(data);

        // Parse as JSON
        self.parse_data(&data_str)
    }

    /// Parse token usage from raw SSE data string
    ///
    /// This is useful when you have raw SSE data without a ParsedSseEvent.
    pub fn parse_data(&self, data: &str) -> Option<TokenUsage> {
        // Skip done markers
        if data.trim() == "[DONE]" || data.trim() == "[END]" {
            return None;
        }

        // Try strict JSON parse first
        if let Ok(json) = serde_json::from_str::<serde_json::Value>(data) {
            return self.parse_json(&json).inspect(|_usage| {
                log::debug!("token usage parsed from data: {data}");
            });
        }

        // Fallback: OpenAI Responses API embeds usage in a final
        // `response.completed` event whose payload (instructions + tools +
        // output) routinely exceeds a single TLS record. We may be looking
        // at a concatenation of SSE chunks that together don't form a
        // single valid JSON object. Recover input/output token counts via
        // a regex-free string scan when the buffer references usage fields.
        // Gemini's counters are camelCase under `usageMetadata`
        // (`promptTokenCount`/`candidatesTokenCount`, 2e018e7d9), so the
        // gate must recognize them too or a Gemini chunk split across TLS
        // records recovers nothing while every other provider still does.
        // Its snake_case spellings are the gateway fallback the direct parse
        // keeps, and they have to be gated on for the same reason: a buffer
        // that names them is turned away before the scan ever sees it.
        if data.contains("\"input_tokens\"")
            || data.contains("\"output_tokens\"")
            || data.contains("\"prompt_tokens\"")
            || data.contains("\"completion_tokens\"")
            || data.contains("\"promptTokenCount\"")
            || data.contains("\"candidatesTokenCount\"")
            || data.contains("\"prompt_token_count\"")
            || data.contains("\"candidates_token_count\"")
        {
            let usage = Self::scan_partial_usage(data);
            if usage.is_some() {
                log::debug!("token usage recovered from continuation buffer");
            }
            return usage;
        }

        None
    }

    /// Recover token usage fields from a possibly-truncated JSON string or SSE
    /// continuation buffer by structurally walking only canonical usage
    /// locations (`/usage`, `/usageMetadata`, `/response/usage`,
    /// `/message/usage`) and retaining compatibility for bare usage fragments
    /// (top-level counter objects with no enclosing protocol envelope).
    ///
    /// Unrelated keys, arrays, objects, and string values (such as echoed
    /// `response.tools` JSON Schema declarations and numeric `default`/
    /// `example` values) are skipped structurally so they can neither shadow
    /// canonical counters nor invent phantom usage when a capture truncates
    /// before the real usage block arrives.
    fn scan_partial_usage(data: &str) -> Option<TokenUsage> {
        for candidate in partial_json_candidates(data) {
            if let Some(usage) = scan_partial_usage_object(candidate) {
                return Some(usage);
            }
        }
        None
    }

    /// Internal method to parse JSON and extract token usage
    pub fn parse_json(&self, json: &serde_json::Value) -> Option<TokenUsage> {
        if let Some(inner) = crate::parser::llm::unwrap_qoder_envelope(json) {
            let usage = inner.get("usage")?;
            return extract_usage_object(usage, detect_provider_from_usage(usage), &inner);
        }
        // 1. Check for message_start event (Anthropic streaming)
        if json.get("type").and_then(|v| v.as_str()) == Some("message_start") {
            if let Some(message) = json.get("message") {
                if let Some(usage) = message.get("usage") {
                    return extract_usage_object(usage, LLMProvider::Anthropic, json);
                }
            }
        }

        // 2. Check for message_delta event (Anthropic streaming final)
        if json.get("type").and_then(|v| v.as_str()) == Some("message_delta") {
            if let Some(usage) = json.get("usage") {
                return extract_usage_object(usage, LLMProvider::Anthropic, json);
            }
        }

        // 3. DashScope/Bailian native protocol envelope.
        //
        // Must precede the generic `usage` branch: the native `usage` field
        // names are identical to Anthropic's, and real Anthropic-gateway
        // traffic even ships the same `total_tokens` sibling, so usage shape
        // alone cannot tell them apart. The envelope can: an `output` *object*
        // paired with `usage` is unique to the native protocol (the OpenAI
        // Responses API nests `output` as an array under `response`).
        if json.get("output").is_some_and(|o| o.is_object()) {
            if let Some(usage) = json.get("usage") {
                return extract_usage_object(usage, LLMProvider::DashScope, json);
            }
        }

        // 4. Gemini: usage rides under `usageMetadata` with camelCase counters
        // (`promptTokenCount`/`candidatesTokenCount`), never under `usage`, and
        // the model under `modelVersion`. The endpoint detector already knows
        // generativelanguage.googleapis.com, but without this branch the
        // parser never read the metadata, so every Gemini stream produced no
        // token record at all.
        if let Some(usage) = json.get("usageMetadata").filter(|u| u.is_object()) {
            return extract_usage_object(usage, LLMProvider::Gemini, json);
        }

        // 5. Check for usage object directly (OpenAI and compatible APIs).
        // Non-streaming OpenAI Responses API envelopes carry `"object": "response"`
        // with an `"output"` array and top-level `"usage"` whose field names
        // match Anthropic's; without checking the envelope, responses lacking
        // `*_details` would be mislabeled Anthropic.
        if let Some(usage) = json.get("usage") {
            let is_responses_envelope = json.get("object").and_then(|v| v.as_str())
                == Some("response")
                && json.get("output").is_some_and(|o| o.is_array());
            let provider = if is_responses_envelope {
                LLMProvider::OpenAI
            } else {
                detect_provider_from_usage(usage)
            };
            return extract_usage_object(usage, provider, json);
        }

        // 6. Responses API: usage nested in the terminal response event —
        // `response.completed`, or `response.incomplete` when the output cap
        // cut the stream. The terminal event carries the final usage either
        // way (the live message parser reads both, e534bec1b). The event
        // type is the endpoint knowledge detect_provider_from_usage lacks:
        // the Responses usage object reuses Anthropic's field names, and one
        // without `*_details` would otherwise be mislabeled Anthropic and
        // double-count its cache hits in billed_input_tokens.
        if matches!(
            json.get("type").and_then(|v| v.as_str()),
            Some("response.completed" | "response.incomplete")
        ) {
            if let Some(resp) = json.get("response") {
                if let Some(usage) = resp.get("usage") {
                    return extract_usage_object(usage, LLMProvider::OpenAI, json);
                }
            }
        }

        None
    }
}

impl Default for TokenParser {
    fn default() -> Self {
        Self::new()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum UsageOrigin {
    TopLevelUsage,
    UsageMetadata,
    ResponseUsage,
    MessageUsage,
    BareRoot,
}

#[derive(Debug, Default)]
struct PartialCounters {
    input_tokens: Option<u64>,
    output_tokens: Option<u64>,
    prompt_tokens: Option<u64>,
    completion_tokens: Option<u64>,
    prompt_token_count_camel: Option<u64>,
    prompt_token_count_snake: Option<u64>,
    candidates_token_count_camel: Option<u64>,
    candidates_token_count_snake: Option<u64>,
    thoughts_token_count_camel: Option<u64>,
    thoughts_token_count_snake: Option<u64>,
    tool_use_prompt_camel: Option<u64>,
    tool_use_prompt_snake: Option<u64>,
    cache_creation_input_tokens: Option<u64>,
    details_prompt_cache_creation: Option<u64>,
    anthropic_cache_read: Option<u64>,
    details_prompt_cached_tokens: Option<u64>,
    details_input_cached_tokens: Option<u64>,
    cached_tokens: Option<u64>,
    cached_content_token_count: Option<u64>,
}

impl PartialCounters {
    fn has_primary_counter(&self) -> bool {
        self.input_tokens.is_some()
            || self.output_tokens.is_some()
            || self.prompt_tokens.is_some()
            || self.completion_tokens.is_some()
            || self.prompt_token_count_camel.is_some()
            || self.prompt_token_count_snake.is_some()
            || self.candidates_token_count_camel.is_some()
            || self.candidates_token_count_snake.is_some()
            || self.thoughts_token_count_camel.is_some()
            || self.thoughts_token_count_snake.is_some()
    }

    fn into_token_usage(
        self,
        origin: UsageOrigin,
        envelope_type: Option<&str>,
        envelope_object: Option<&str>,
        has_output_object: bool,
        has_output_array: bool,
    ) -> Option<TokenUsage> {
        let tool_prompt = self
            .tool_use_prompt_camel
            .or(self.tool_use_prompt_snake)
            .unwrap_or(0);
        let gemini_input = self
            .prompt_token_count_camel
            .or(self.prompt_token_count_snake)
            .map(|prompt| prompt.saturating_add(tool_prompt));
        let thoughts = self
            .thoughts_token_count_camel
            .or(self.thoughts_token_count_snake);
        let gemini_output = self
            .candidates_token_count_camel
            .or(self.candidates_token_count_snake)
            .map(|candidates| candidates.saturating_add(thoughts.unwrap_or(0)))
            .or(thoughts);
        let is_gemini = origin == UsageOrigin::UsageMetadata
            || gemini_input.is_some()
            || gemini_output.is_some();

        let input = self.input_tokens.or(self.prompt_tokens).or(gemini_input);
        let output = self
            .output_tokens
            .or(self.completion_tokens)
            .or(gemini_output);
        if input.is_none() && output.is_none() {
            return None;
        }

        let cache_creation_input_tokens = self
            .cache_creation_input_tokens
            .or(self.details_prompt_cache_creation);
        let cache_read_input_tokens = self
            .anthropic_cache_read
            .or(self.details_prompt_cached_tokens)
            .or(self.details_input_cached_tokens)
            .or(self.cached_content_token_count)
            .or(self.cached_tokens);

        // Provider decides whether cache counters are billed on top of input
        // (Anthropic) or sit inside it (OpenAI/Responses/DashScope/Gemini).
        let provider = if is_gemini {
            LLMProvider::Gemini
        } else if origin == UsageOrigin::ResponseUsage
            || matches!(
                envelope_type,
                Some("response.completed" | "response.incomplete")
            )
            || (envelope_object == Some("response") && has_output_array)
        {
            LLMProvider::OpenAI
        } else if origin == UsageOrigin::MessageUsage
            || matches!(envelope_type, Some("message_start" | "message_delta"))
        {
            LLMProvider::Anthropic
        } else if origin == UsageOrigin::TopLevelUsage && has_output_object {
            LLMProvider::DashScope
        } else if self.prompt_tokens.is_none()
            && (self.cache_creation_input_tokens.is_some() || self.anthropic_cache_read.is_some())
        {
            LLMProvider::Anthropic
        } else {
            LLMProvider::OpenAI
        };

        Some(TokenUsage {
            input_tokens: input.unwrap_or(0),
            output_tokens: output.unwrap_or(0),
            cache_creation_input_tokens,
            cache_read_input_tokens,
            model: None,
            provider,
        })
    }
}

fn partial_json_candidates(data: &str) -> Vec<&str> {
    let mut slices = Vec::new();
    let bytes = data.as_bytes();
    let mut pos = 0usize;
    let mut current_start: Option<usize> = None;

    while pos < bytes.len() {
        let line_start = pos;
        let line_end = bytes[pos..]
            .iter()
            .position(|&b| b == b'\n')
            .map(|rel| pos + rel)
            .unwrap_or(bytes.len());
        let line = data[line_start..line_end].trim_end_matches('\r');

        let is_sse_boundary = line.is_empty()
            || line.starts_with("data:")
            || line.starts_with("event:")
            || line.starts_with("id:")
            || line.starts_with("retry:");

        if is_sse_boundary {
            if let Some(start) = current_start.take() {
                slices.push(data[start..line_start].trim());
            }
            if line.starts_with("data:") {
                let mut payload_start = line_start + "data:".len();
                if payload_start < line_end && bytes[payload_start] == b' ' {
                    payload_start += 1;
                }
                current_start = Some(payload_start);
            }
        }

        pos = if line_end < bytes.len() {
            line_end + 1
        } else {
            bytes.len()
        };
    }

    if let Some(start) = current_start {
        slices.push(data[start..].trim());
    }

    if slices.is_empty() {
        vec![data.trim()]
    } else {
        slices
    }
}

struct JsonCursor<'a> {
    src: &'a str,
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> JsonCursor<'a> {
    fn new(src: &'a str) -> Self {
        Self {
            src,
            bytes: src.as_bytes(),
            pos: 0,
        }
    }

    fn skip_ws(&mut self) {
        while self.pos < self.bytes.len() && self.bytes[self.pos].is_ascii_whitespace() {
            self.pos += 1;
        }
    }

    fn peek(&mut self) -> Option<u8> {
        self.skip_ws();
        self.bytes.get(self.pos).copied()
    }

    fn eat(&mut self, expected: u8) -> bool {
        if self.peek() == Some(expected) {
            self.pos += 1;
            true
        } else {
            false
        }
    }

    fn skip_string(&mut self) -> bool {
        self.skip_ws();
        if self.bytes.get(self.pos) != Some(&b'"') {
            return false;
        }
        self.pos += 1;
        while self.pos < self.bytes.len() {
            match self.bytes[self.pos] {
                b'"' => {
                    self.pos += 1;
                    return true;
                }
                b'\\' => {
                    self.pos += 1;
                    if self.pos >= self.bytes.len() {
                        return false;
                    }
                    self.pos += 1;
                }
                _ => self.pos += 1,
            }
        }
        false
    }

    fn parse_string(&mut self) -> Option<Cow<'a, str>> {
        self.skip_ws();
        if self.bytes.get(self.pos) != Some(&b'"') {
            return None;
        }
        self.pos += 1;
        let start = self.pos;
        let mut owned: Option<String> = None;

        while self.pos < self.bytes.len() {
            match self.bytes[self.pos] {
                b'"' => {
                    let end = self.pos;
                    self.pos += 1;
                    return Some(match owned {
                        Some(buf) => Cow::Owned(buf),
                        None => Cow::Borrowed(&self.src[start..end]),
                    });
                }
                b'\\' => {
                    let buf = owned.get_or_insert_with(|| self.src[start..self.pos].to_string());
                    self.pos += 1;
                    let esc = *self.bytes.get(self.pos)?;
                    self.pos += 1;
                    match esc {
                        b'"' => buf.push('"'),
                        b'\\' => buf.push('\\'),
                        b'/' => buf.push('/'),
                        b'b' => buf.push('\u{0008}'),
                        b'f' => buf.push('\u{000C}'),
                        b'n' => buf.push('\n'),
                        b'r' => buf.push('\r'),
                        b't' => buf.push('\t'),
                        b'u' => {
                            let hex_end = self.pos.checked_add(4)?;
                            let hex = self.src.get(self.pos..hex_end)?;
                            let code = u32::from_str_radix(hex, 16).ok()?;
                            self.pos = hex_end;
                            if let Some(ch) = char::from_u32(code) {
                                buf.push(ch);
                            }
                        }
                        _ => return None,
                    }
                }
                _ => {
                    if let Some(buf) = owned.as_mut() {
                        let ch = self.src[self.pos..].chars().next()?;
                        buf.push(ch);
                        self.pos += ch.len_utf8();
                    } else {
                        self.pos += 1;
                    }
                }
            }
        }
        None
    }

    /// Parse a JSON unsigned integer value without consuming non-integer values
    /// (strings, floats, negative numbers, objects, arrays, booleans, null).
    fn parse_u64(&mut self) -> Option<u64> {
        self.skip_ws();
        let saved = self.pos;
        if !self.bytes.get(self.pos).is_some_and(u8::is_ascii_digit) {
            return None;
        }
        while self.bytes.get(self.pos).is_some_and(u8::is_ascii_digit) {
            self.pos += 1;
        }
        if self
            .bytes
            .get(self.pos)
            .is_some_and(|&next| !matches!(next, b',' | b'}' | b']' | b' ' | b'\t' | b'\n' | b'\r'))
        {
            self.pos = saved;
            return None;
        }
        match self.src[saved..self.pos].parse::<u64>() {
            Ok(v) => Some(v),
            Err(_) => {
                self.pos = saved;
                None
            }
        }
    }

    /// Structurally skip one JSON value (iterative so deeply nested payloads
    /// cannot overflow the stack). Returns `false` if truncated mid-value.
    fn skip_value(&mut self) -> bool {
        let Some(first) = self.peek() else {
            return false;
        };
        match first {
            b'"' => self.skip_string(),
            b'{' | b'[' => {
                self.pos += 1;
                let mut depth = 1usize;
                while self.pos < self.bytes.len() && depth > 0 {
                    match self.bytes[self.pos] {
                        b'"' => {
                            if !self.skip_string() {
                                return false;
                            }
                        }
                        b'{' | b'[' => {
                            depth += 1;
                            self.pos += 1;
                        }
                        b'}' | b']' => {
                            depth -= 1;
                            self.pos += 1;
                        }
                        _ => self.pos += 1,
                    }
                }
                depth == 0
            }
            b'-' | b'0'..=b'9' => {
                while self.pos < self.bytes.len()
                    && matches!(
                        self.bytes[self.pos],
                        b'0'..=b'9' | b'-' | b'+' | b'.' | b'e' | b'E'
                    )
                {
                    self.pos += 1;
                }
                true
            }
            b't' => self.eat_literal(b"true"),
            b'f' => self.eat_literal(b"false"),
            b'n' => self.eat_literal(b"null"),
            _ => false,
        }
    }

    fn eat_literal(&mut self, lit: &[u8]) -> bool {
        if self.bytes.get(self.pos..self.pos + lit.len()) == Some(lit) {
            self.pos += lit.len();
            true
        } else {
            false
        }
    }
}

fn read_u64_field(cursor: &mut JsonCursor<'_>, slot: &mut Option<u64>) -> bool {
    if let Some(value) = cursor.parse_u64() {
        if slot.is_none() {
            *slot = Some(value);
        }
        true
    } else {
        cursor.skip_value()
    }
}

fn parse_usage_details(
    cursor: &mut JsonCursor<'_>,
    counters: &mut PartialCounters,
    is_input_details: bool,
) {
    if !cursor.eat(b'{') {
        return;
    }
    loop {
        if cursor.eat(b'}') {
            break;
        }
        let Some(key) = cursor.parse_string() else {
            break;
        };
        if !cursor.eat(b':') {
            break;
        }
        let ok = match key.as_ref() {
            "cached_tokens" => {
                let slot = if is_input_details {
                    &mut counters.details_input_cached_tokens
                } else {
                    &mut counters.details_prompt_cached_tokens
                };
                read_u64_field(cursor, slot)
            }
            "cache_creation_input_tokens" if !is_input_details => {
                read_u64_field(cursor, &mut counters.details_prompt_cache_creation)
            }
            _ => cursor.skip_value(),
        };
        if !ok || !cursor.eat(b',') {
            let _ = cursor.eat(b'}');
            break;
        }
    }
}

fn try_parse_usage_field(
    cursor: &mut JsonCursor<'_>,
    key: &str,
    counters: &mut PartialCounters,
) -> Option<bool> {
    match key {
        "input_tokens" => Some(read_u64_field(cursor, &mut counters.input_tokens)),
        "output_tokens" => Some(read_u64_field(cursor, &mut counters.output_tokens)),
        "prompt_tokens" => Some(read_u64_field(cursor, &mut counters.prompt_tokens)),
        "completion_tokens" => Some(read_u64_field(cursor, &mut counters.completion_tokens)),
        "promptTokenCount" => Some(read_u64_field(
            cursor,
            &mut counters.prompt_token_count_camel,
        )),
        "prompt_token_count" => Some(read_u64_field(
            cursor,
            &mut counters.prompt_token_count_snake,
        )),
        "candidatesTokenCount" => Some(read_u64_field(
            cursor,
            &mut counters.candidates_token_count_camel,
        )),
        "candidates_token_count" => Some(read_u64_field(
            cursor,
            &mut counters.candidates_token_count_snake,
        )),
        "thoughtsTokenCount" => Some(read_u64_field(
            cursor,
            &mut counters.thoughts_token_count_camel,
        )),
        "thoughts_token_count" => Some(read_u64_field(
            cursor,
            &mut counters.thoughts_token_count_snake,
        )),
        "toolUsePromptTokenCount" => {
            Some(read_u64_field(cursor, &mut counters.tool_use_prompt_camel))
        }
        "tool_use_prompt_token_count" => {
            Some(read_u64_field(cursor, &mut counters.tool_use_prompt_snake))
        }
        "cache_creation_input_tokens" => Some(read_u64_field(
            cursor,
            &mut counters.cache_creation_input_tokens,
        )),
        "cache_read_input_tokens" => {
            Some(read_u64_field(cursor, &mut counters.anthropic_cache_read))
        }
        "cached_tokens" => Some(read_u64_field(cursor, &mut counters.cached_tokens)),
        "cachedContentTokenCount" => Some(read_u64_field(
            cursor,
            &mut counters.cached_content_token_count,
        )),
        "prompt_tokens_details" => {
            if cursor.peek() == Some(b'{') {
                parse_usage_details(cursor, counters, false);
                Some(true)
            } else {
                Some(cursor.skip_value())
            }
        }
        "input_tokens_details" => {
            if cursor.peek() == Some(b'{') {
                parse_usage_details(cursor, counters, true);
                Some(true)
            } else {
                Some(cursor.skip_value())
            }
        }
        _ => None,
    }
}

fn parse_usage_object(cursor: &mut JsonCursor<'_>) -> PartialCounters {
    let mut counters = PartialCounters::default();
    if !cursor.eat(b'{') {
        return counters;
    }
    loop {
        if cursor.eat(b'}') {
            break;
        }
        let Some(key) = cursor.parse_string() else {
            break;
        };
        if !cursor.eat(b':') {
            break;
        }
        let ok = match try_parse_usage_field(cursor, key.as_ref(), &mut counters) {
            Some(ok) => ok,
            None => cursor.skip_value(),
        };
        if !ok || !cursor.eat(b',') {
            let _ = cursor.eat(b'}');
            break;
        }
    }
    counters
}

/// Walk direct keys of an envelope container (`response` or `message`) looking
/// only for its direct `usage` object. All sibling keys (such as `tools`,
/// `instructions`, `output`, `metadata`) are skipped structurally.
fn parse_container_for_usage(cursor: &mut JsonCursor<'_>) -> Option<PartialCounters> {
    if !cursor.eat(b'{') {
        return None;
    }
    let mut found = None;
    loop {
        if cursor.eat(b'}') {
            break;
        }
        let Some(key) = cursor.parse_string() else {
            break;
        };
        if !cursor.eat(b':') {
            break;
        }
        let ok = if key.as_ref() == "usage" && cursor.peek() == Some(b'{') {
            let counters = parse_usage_object(cursor);
            if counters.has_primary_counter() && found.is_none() {
                found = Some(counters);
            }
            true
        } else {
            cursor.skip_value()
        };
        if !ok || !cursor.eat(b',') {
            let _ = cursor.eat(b'}');
            break;
        }
    }
    found
}

fn scan_partial_usage_object(slice: &str) -> Option<TokenUsage> {
    let mut cursor = JsonCursor::new(slice);
    if !cursor.eat(b'{') {
        return None;
    }

    let mut envelope_type: Option<String> = None;
    let mut envelope_object: Option<String> = None;
    let mut has_output_object = false;
    let mut has_output_array = false;
    let mut saw_envelope_key = false;
    let mut canonical: Option<(UsageOrigin, PartialCounters)> = None;
    let mut bare_counters = PartialCounters::default();

    loop {
        if cursor.eat(b'}') {
            break;
        }
        let Some(key) = cursor.parse_string() else {
            break;
        };
        if !cursor.eat(b':') {
            break;
        }

        let ok = match key.as_ref() {
            "type" => {
                saw_envelope_key = true;
                if cursor.peek() == Some(b'"') {
                    envelope_type = cursor.parse_string().map(Cow::into_owned);
                    envelope_type.is_some()
                } else {
                    cursor.skip_value()
                }
            }
            "object" => {
                saw_envelope_key = true;
                if cursor.peek() == Some(b'"') {
                    envelope_object = cursor.parse_string().map(Cow::into_owned);
                    envelope_object.is_some()
                } else {
                    cursor.skip_value()
                }
            }
            "output" => {
                saw_envelope_key = true;
                match cursor.peek() {
                    Some(b'{') => has_output_object = true,
                    Some(b'[') => has_output_array = true,
                    _ => {}
                }
                cursor.skip_value()
            }
            "usage" => {
                if cursor.peek() == Some(b'{') {
                    let counters = parse_usage_object(&mut cursor);
                    if counters.has_primary_counter() && canonical.is_none() {
                        canonical = Some((UsageOrigin::TopLevelUsage, counters));
                    }
                    true
                } else {
                    cursor.skip_value()
                }
            }
            "usageMetadata" => {
                if cursor.peek() == Some(b'{') {
                    let counters = parse_usage_object(&mut cursor);
                    if counters.has_primary_counter() && canonical.is_none() {
                        canonical = Some((UsageOrigin::UsageMetadata, counters));
                    }
                    true
                } else {
                    cursor.skip_value()
                }
            }
            "response" => {
                saw_envelope_key = true;
                if cursor.peek() == Some(b'{') {
                    let found = parse_container_for_usage(&mut cursor);
                    if canonical.is_none() {
                        canonical = found.map(|counters| (UsageOrigin::ResponseUsage, counters));
                    }
                    true
                } else {
                    cursor.skip_value()
                }
            }
            "message" => {
                saw_envelope_key = true;
                if cursor.peek() == Some(b'{') {
                    let found = parse_container_for_usage(&mut cursor);
                    if canonical.is_none() {
                        canonical = found.map(|counters| (UsageOrigin::MessageUsage, counters));
                    }
                    true
                } else {
                    cursor.skip_value()
                }
            }
            "tools" | "choices" | "candidates" | "delta" | "sequence_number" => {
                saw_envelope_key = true;
                cursor.skip_value()
            }
            other => match try_parse_usage_field(&mut cursor, other, &mut bare_counters) {
                Some(ok) => ok,
                None => cursor.skip_value(),
            },
        };

        if !ok || !cursor.eat(b',') {
            let _ = cursor.eat(b'}');
            break;
        }
    }

    if let Some((origin, counters)) = canonical {
        return counters.into_token_usage(
            origin,
            envelope_type.as_deref(),
            envelope_object.as_deref(),
            has_output_object,
            has_output_array,
        );
    }

    if !saw_envelope_key && bare_counters.has_primary_counter() {
        return bare_counters.into_token_usage(
            UsageOrigin::BareRoot,
            envelope_type.as_deref(),
            envelope_object.as_deref(),
            has_output_object,
            has_output_array,
        );
    }

    None
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Create a mock ParsedSseEvent for testing
    ///
    /// Note: SslEvent is large (~512KB), so we allocate it on the heap
    fn create_test_event(data: &str) -> ParsedSseEvent {
        use crate::probes::sslsniff::SslEvent;
        use std::rc::Rc;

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

    /// DashScope/Bailian native protocol is identified by its **response
    /// envelope** (`output` object + `request_id`, no top-level `model`), not by
    /// the shape of `usage` — the native `usage` field names are
    /// indistinguishable from Anthropic-gateway traffic that also reports
    /// `total_tokens`.
    /// Envelope shape taken verbatim from a real non-streaming native response.
    #[test]
    fn test_parse_dashscope_native_envelope() {
        let parser = TokenParser::new();
        let data = r#"{
            "output": {"choices": [{
                "message": {"content": "收到了", "role": "assistant"},
                "finish_reason": "stop"
            }]},
            "usage": {"total_tokens": 26, "output_tokens": 1, "input_tokens": 25,
                      "prompt_tokens_details": {"cached_tokens": 0}},
            "request_id": "b82b259c-ed1d-95bd-8c0e-4f357868a622"
        }"#;
        let usage = parser
            .parse_data(data)
            .expect("native envelope must yield usage");
        assert_eq!(usage.provider, LLMProvider::DashScope);
        assert_eq!(usage.input_tokens, 25);
        assert_eq!(usage.output_tokens, 1);
    }

    /// `result_format: text` puts the answer on `output.text`.
    #[test]
    fn test_parse_dashscope_native_envelope_text_format() {
        let parser = TokenParser::new();
        let data = r#"{
            "output": {"finish_reason": "stop", "text": "hi"},
            "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
            "request_id": "req-2"
        }"#;
        let usage = parser.parse_data(data).expect("usage");
        assert_eq!(usage.provider, LLMProvider::DashScope);
    }

    /// multimodal-generation itemises the input side; `image_tokens` is already
    /// counted inside `input_tokens` (real values: 1249 image + 12 text = 1261).
    #[test]
    fn test_parse_dashscope_native_envelope_multimodal_input_tokens() {
        let parser = TokenParser::new();
        let data = r#"{
            "output": {"choices": [{"finish_reason": "stop",
                "message": {"role": "assistant", "content": [{"text": "cat"}],
                            "reasoning_content": ""}}]},
            "usage": {
                "input_tokens_details": {"image_tokens": 1249, "text_tokens": 12},
                "prompt_tokens_details": {"cached_tokens": 0},
                "total_tokens": 1643,
                "output_tokens": 382,
                "input_tokens": 1261,
                "image_tokens": 1249
            },
            "request_id": "req-3"
        }"#;
        let usage = parser.parse_data(data).expect("usage");
        assert_eq!(usage.provider, LLMProvider::DashScope);
        assert_eq!(
            usage.input_tokens, 1261,
            "no double counting of image tokens"
        );
        assert_eq!(usage.output_tokens, 382);
        assert_eq!(usage.total_tokens(), 1643, "reconciles with total_tokens");
    }

    /// Gemini `streamGenerateContent` chunks carry usage under
    /// `usageMetadata` with camelCase counters — never under `usage` — and the
    /// model under `modelVersion`. Shape from generativelanguage.googleapis.com
    /// traffic; the endpoint detector already recognizes that host, but the
    /// parser never read the metadata, so every Gemini stream produced no
    /// token record at all.
    #[test]
    fn test_parse_gemini_usage_metadata() {
        let parser = TokenParser::new();
        let data = r#"{
            "candidates": [
                {"content": {"parts": [{"text": "Hello"}], "role": "model"},
                 "finishReason": "STOP", "index": 0}
            ],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5,
                              "totalTokenCount": 15, "cachedContentTokenCount": 3},
            "modelVersion": "gemini-2.0-flash-001"
        }"#;
        let usage = parser
            .parse_data(data)
            .expect("gemini usage must be parsed");
        assert_eq!(usage.provider, LLMProvider::Gemini);
        assert_eq!(usage.input_tokens, 10);
        assert_eq!(usage.output_tokens, 5);
        assert_eq!(usage.cache_read_input_tokens, Some(3));
        assert_eq!(usage.model.as_deref(), Some("gemini-2.0-flash-001"));
    }

    /// Streaming chunks that only carry a text delta have no
    /// `usageMetadata`; they must not yield a usage record (the caller merges
    /// every parseable chunk and takes the max of each cumulative counter).
    #[test]
    fn test_parse_gemini_chunk_without_usage_metadata_yields_no_usage() {
        let parser = TokenParser::new();
        let data = r#"{
            "candidates": [
                {"content": {"parts": [{"text": "Hel"}], "role": "model"}, "index": 0}
            ]
        }"#;
        assert!(parser.parse_data(data).is_none());
    }

    /// The strict JSON path reads `usageMetadata` (tests above), but the
    /// continuation-buffer fallback scanned snake_case keys only: a Gemini
    /// chunk split across TLS records — the exact scenario
    /// `scan_partial_usage` exists for — recovered no tokens at all while
    /// every other provider still did.
    #[test]
    fn test_scan_partial_usage_gemini_camel_case_counters() {
        let data = r#"data:{"candidates":[{"content":{"parts":[{"text":"Hel"}],"role":"model"},"index":0}],"usageMetadata":{"promptTokenCount":57,"candidatesTokenCount":3,"totalTokenCount":60,"cachedContentTokenCount":2"#;
        let parser = TokenParser::new();
        let usage = parser
            .parse_data(data)
            .expect("truncated gemini usage should still parse");
        assert_eq!(usage.input_tokens, 57);
        assert_eq!(usage.output_tokens, 3);
        assert_eq!(usage.cache_read_input_tokens, Some(2));
        // Gemini bills the cached prefix inside `promptTokenCount` (the
        // OpenAI formula), so the provider label must be Gemini — never
        // Anthropic, whose formula would add the cache on top a second time.
        assert_eq!(usage.provider, LLMProvider::Gemini);
    }

    /// Thinking models report their reasoning budget in `thoughtsTokenCount`,
    /// outside `candidatesTokenCount`, while `totalTokenCount` covers both (the
    /// reasoning budget is billed as output). Reading only the candidate
    /// counter under-reported such a call by orders of magnitude — 1 output
    /// token instead of 816 for the shape below — and broke the
    /// `input + output == total` reconciliation every other provider arm keeps
    /// (asserted for DashScope above).
    #[test]
    fn test_parse_gemini_thinking_usage_reconciles_with_total() {
        let parser = TokenParser::new();
        let data = r#"{
            "candidates": [
                {"content": {"parts": [{"text": "4"}], "role": "model"},
                 "finishReason": "STOP", "index": 0}
            ],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 1,
                              "thoughtsTokenCount": 815, "totalTokenCount": 826},
            "modelVersion": "gemini-2.5-flash"
        }"#;
        let usage = parser
            .parse_data(data)
            .expect("gemini usage must be parsed");
        assert_eq!(
            usage.output_tokens, 816,
            "thinking tokens are billed as output tokens"
        );
        assert_eq!(usage.total_tokens(), 826, "reconciles with totalTokenCount");
    }

    /// Gemini's counters have two spellings: the wire format is camelCase
    /// (`promptTokenCount`/`candidatesTokenCount` under `usageMetadata`), and
    /// the snake_case spellings are the gateway fallback `extract_usage_object`
    /// keeps (the provider detector reads `prompt_token_count` as the Gemini
    /// signal too). The continuation recovery was taught the camelCase pair
    /// only, and its gate runs before the scan: a truncated chunk from such a
    /// gateway is turned away before anything reads it, so the same payload
    /// that parses cleanly one line above records no usage at all.
    #[test]
    fn test_scan_partial_usage_gemini_gateway_spellings() {
        let parser = TokenParser::new();
        // The same payload the gateway spells snake_case, complete.
        let complete = r#"{"candidates":[{"content":{"parts":[{"text":"Hel"}],"role":"model"},"index":0}],"usageMetadata":{"prompt_token_count":57,"candidates_token_count":3,"total_token_count":60},"modelVersion":"gemini-2.5-flash"}"#;
        let parsed = parser.parse_data(complete).expect("complete usage parses");
        assert_eq!(parsed.input_tokens, 57);
        assert_eq!(parsed.output_tokens, 3);
        assert_eq!(parsed.provider, LLMProvider::Gemini);

        // The last TLS record was cut, so the strict parse fails; the
        // continuation recovery must reach the same counters.
        let truncated = r#"data:{"candidates":[{"content":{"parts":[{"text":"Hel"}],"role":"model"},"index":0}],"usageMetadata":{"prompt_token_count":57,"candidates_token_count":3,"total_token_count":60"#;
        let usage = parser
            .parse_data(truncated)
            .expect("truncated gateway-spelled gemini usage must still parse");
        assert_eq!(usage.input_tokens, 57);
        assert_eq!(usage.output_tokens, 3);
        assert_eq!(
            usage.provider,
            LLMProvider::Gemini,
            "the gateway spelling still bills like Gemini (cache sits inside the prompt count)"
        );
    }

    /// The direct parse folds `thoughtsTokenCount` into the output count
    /// (`test_parse_gemini_thinking_usage_reconciles_with_total`); the
    /// continuation-buffer scan read only the candidate counter, so a
    /// thinking model's chunk split across TLS records recovered 1 output
    /// token where the same payload parsed whole reported 816 — the
    /// recovery is the only usage source for a call that ended there.
    #[test]
    fn test_scan_partial_usage_gemini_thinking_counts_reasoning_budget() {
        // Deliberately not valid JSON: the last TLS record was cut.
        let data = r#"data:{"candidates":[{"content":{"parts":[{"text":"4"}],"role":"model"},"index":0}],"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":1,"thoughtsTokenCount":815,"totalTokenCount":826"#;
        let parser = TokenParser::new();
        let usage = parser
            .parse_data(data)
            .expect("truncated thinking usage must still parse");
        assert_eq!(usage.input_tokens, 10);
        assert_eq!(
            usage.output_tokens, 816,
            "thinking tokens are billed as output tokens"
        );
        assert_eq!(usage.total_tokens(), 826, "reconciles with totalTokenCount");
        // Gemini bills the cached prefix inside the prompt count, so the
        // provider label must stay Gemini for the folded shape too.
        assert_eq!(usage.provider, LLMProvider::Gemini);
    }

    /// The gateway spellings (`prompt_token_count` and friends) are the
    /// other form the scan keeps; their thinking counter folds the same
    /// way, so a truncated gateway-spelled chunk answers what the same
    /// payload parsed whole answers.
    #[test]
    fn test_scan_partial_usage_gemini_gateway_thinking_spellings() {
        // Deliberately not valid JSON: the last TLS record was cut.
        let data = r#"data:{"candidates":[{"content":{"parts":[{"text":"4"}],"role":"model"},"index":0}],"usageMetadata":{"prompt_token_count":10,"candidates_token_count":1,"thoughts_token_count":815,"total_token_count":826"#;
        let parser = TokenParser::new();
        let usage = parser
            .parse_data(data)
            .expect("truncated gateway-spelled thinking usage must still parse");
        assert_eq!(usage.input_tokens, 10);
        assert_eq!(
            usage.output_tokens, 816,
            "the gateway spelling folds thinking tokens the same way"
        );
        assert_eq!(usage.provider, LLMProvider::Gemini);
    }

    /// Regression guard from **real captured traffic**: Anthropic-protocol
    /// gateway responses carry `total_tokens` in `usage` but have no `output`
    /// envelope, so they must stay Anthropic.
    #[test]
    fn test_parse_anthropic_gateway_usage_with_total_tokens_stays_anthropic() {
        let parser = TokenParser::new();
        let data = r#"{
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {
                "input_tokens": 1111,
                "output_tokens": 803,
                "total_tokens": 26490,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 24576
            }
        }"#;
        let usage = parser.parse_data(data).expect("usage");
        assert_eq!(usage.provider, LLMProvider::Anthropic);
        assert_eq!(usage.input_tokens, 1111);
        assert_eq!(usage.cache_read_input_tokens, Some(24576));
    }

    /// Same shape without the Anthropic `type` marker (non-streaming gateway
    /// response) must also stay Anthropic rather than flipping to DashScope.
    #[test]
    fn test_parse_bare_anthropic_usage_with_total_tokens_stays_anthropic() {
        let parser = TokenParser::new();
        let data = r#"{
            "id": "msg_01",
            "model": "claude-opus-5",
            "usage": {
                "input_tokens": 977,
                "output_tokens": 169,
                "total_tokens": 26746,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 25600
            }
        }"#;
        let usage = parser.parse_data(data).expect("usage");
        assert_eq!(usage.provider, LLMProvider::Anthropic);
        assert_eq!(usage.model.as_deref(), Some("claude-opus-5"));
    }

    #[test]
    fn test_parse_openai_usage() {
        let parser = TokenParser::new();
        let data = r#"{
            "id": "chatcmpl-123",
            "model": "gpt-4",
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150
            }
        }"#;

        let event = create_test_event(data);
        let usage = parser.parse_event(&event);
        assert!(usage.is_some());

        let usage = usage.unwrap();
        assert_eq!(usage.input_tokens, 100);
        assert_eq!(usage.output_tokens, 50);
        assert_eq!(usage.total_tokens(), 150);
        assert_eq!(usage.provider, LLMProvider::OpenAI);
        assert_eq!(usage.model, Some("gpt-4".to_string()));
    }

    #[test]
    fn test_parse_anthropic_message_start() {
        let parser = TokenParser::new();
        let data = r#"{
            "type": "message_start",
            "message": {
                "id": "msg_123",
                "model": "claude-3-opus",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 0
                }
            }
        }"#;

        let event = create_test_event(data);
        let usage = parser.parse_event(&event);
        assert!(usage.is_some());

        let usage = usage.unwrap();
        assert_eq!(usage.input_tokens, 100);
        assert_eq!(usage.output_tokens, 0);
        assert_eq!(usage.provider, LLMProvider::Anthropic);
        // The model rides inside `message.model`; no streamed Anthropic event
        // carries a top-level `model`, so reading only that key stored every
        // Claude stream with an empty model in the token record.
        assert_eq!(usage.model.as_deref(), Some("claude-3-opus"));
    }

    #[test]
    fn test_parse_anthropic_message_delta() {
        let parser = TokenParser::new();
        let data = r#"{
            "type": "message_delta",
            "delta": {},
            "usage": {
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_creation_input_tokens": 10,
                "cache_read_input_tokens": 20
            }
        }"#;

        let event = create_test_event(data);
        let usage = parser.parse_event(&event);
        assert!(usage.is_some());

        let usage = usage.unwrap();
        assert_eq!(usage.input_tokens, 100);
        assert_eq!(usage.output_tokens, 50);
        assert_eq!(usage.cache_creation_input_tokens, Some(10));
        assert_eq!(usage.cache_read_input_tokens, Some(20));
        assert_eq!(usage.provider, LLMProvider::Anthropic);
    }

    #[test]
    fn test_parse_anthropic_message_delta_output_only() {
        // Official Anthropic message_delta carries only output_tokens; the
        // parser must still surface it (input defaults to 0) so the caller can
        // merge it with message_start rather than dropping the event.
        let parser = TokenParser::new();
        let data = r#"{
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 42}
        }"#;

        let event = create_test_event(data);
        let usage = parser
            .parse_event(&event)
            .expect("output-only should parse");
        assert_eq!(usage.input_tokens, 0);
        assert_eq!(usage.output_tokens, 42);
        assert_eq!(usage.provider, LLMProvider::Anthropic);
    }

    #[test]
    fn test_parse_openai_sse_streaming() {
        let parser = TokenParser::new();
        let data = r#"{"choices":[],"object":"chat.completion.chunk","usage":{"prompt_tokens":61744,"completion_tokens":61,"total_tokens":61805},"created":1773640825,"model":"qwen3.5-plus","id":"chatcmpl-816f7538-0ac9-98c4-8259-9bade0c2cde7"}"#;

        let event = create_test_event(data);
        let usage = parser.parse_event(&event);
        assert!(
            usage.is_some(),
            "Should extract usage from SSE streaming data"
        );

        let usage = usage.unwrap();
        assert_eq!(usage.input_tokens, 61744);
        assert_eq!(usage.output_tokens, 61);
        assert_eq!(usage.total_tokens(), 61805);
        assert_eq!(usage.provider, LLMProvider::OpenAI);
        assert_eq!(usage.model, Some("qwen3.5-plus".to_string()));
    }

    #[test]
    fn test_parse_openai_usage_with_cached_tokens() {
        // OpenAI nests cache hits under prompt_tokens_details.cached_tokens.
        let parser = TokenParser::new();
        let data = r#"{
            "id": "chatcmpl-456",
            "model": "gpt-4o",
            "usage": {
                "prompt_tokens": 10000,
                "completion_tokens": 50,
                "total_tokens": 10050,
                "prompt_tokens_details": {
                    "cached_tokens": 8500
                }
            }
        }"#;

        let event = create_test_event(data);
        let usage = parser.parse_event(&event).expect("should parse");
        assert_eq!(usage.input_tokens, 10000);
        assert_eq!(usage.output_tokens, 50);
        assert_eq!(usage.cache_read_input_tokens, Some(8500));
        assert_eq!(usage.cache_creation_input_tokens, None);
        assert_eq!(usage.provider, LLMProvider::OpenAI);
    }

    #[test]
    fn test_parse_dashscope_usage_with_cached_tokens() {
        // DashScope may surface cached_tokens at the top level of the usage
        // object instead of nesting under prompt_tokens_details.
        let parser = TokenParser::new();
        let data = r#"{
            "id": "chatcmpl-789",
            "model": "qwen3.5-plus",
            "usage": {
                "prompt_tokens": 9800,
                "completion_tokens": 120,
                "total_tokens": 9920,
                "cached_tokens": 9000
            }
        }"#;

        let event = create_test_event(data);
        let usage = parser.parse_event(&event).expect("should parse");
        assert_eq!(usage.input_tokens, 9800);
        assert_eq!(usage.output_tokens, 120);
        assert_eq!(usage.cache_read_input_tokens, Some(9000));
        assert_eq!(usage.cache_creation_input_tokens, None);
        assert_eq!(usage.provider, LLMProvider::OpenAI);
    }

    #[test]
    fn test_parse_dashscope_prompt_tokens_details_cache_creation() {
        // DashScope nests cache_creation_input_tokens under prompt_tokens_details
        // rather than at the top level of the usage object.
        let parser = TokenParser::new();
        let data = r#"{
            "id": "chatcmpl-ds-001",
            "model": "qwen3.6-plus",
            "usage": {
                "prompt_tokens": 29719,
                "completion_tokens": 435,
                "total_tokens": 30154,
                "completion_tokens_details": {
                    "reasoning_tokens": 382,
                    "text_tokens": 435
                },
                "prompt_tokens_details": {
                    "text_tokens": 29719,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 29713
                    },
                    "cache_creation_input_tokens": 29713,
                    "cache_type": "ephemeral",
                    "cached_tokens": 0
                }
            }
        }"#;

        let event = create_test_event(data);
        let usage = parser.parse_event(&event).expect("should parse");
        assert_eq!(usage.input_tokens, 29719);
        assert_eq!(usage.output_tokens, 435);
        assert_eq!(usage.cache_creation_input_tokens, Some(29713));
        assert_eq!(usage.cache_read_input_tokens, Some(0));
    }

    /// A truncated DashScope-compatible body (the continuation buffer left by
    /// a process that died mid-stream) must keep the OpenAI-compatible billing
    /// rule: `prompt_tokens` already contains the cache counters nested under
    /// `prompt_tokens_details`, so adding them again doubles the input.
    #[test]
    fn test_partial_dashscope_usage_keeps_openai_billing() {
        let parser = TokenParser::new();
        // Deliberately not valid JSON: the last TLS record was cut.
        let data = r#"{"id":"chatcmpl-ds-003","model":"qwen3.6-plus","usage":{"prompt_tokens":29719,"completion_tokens":435,"total_tokens":30154,"prompt_tokens_details":{"cache_creation_input_tokens":29713,"cached_tokens":0}"#;

        let usage = parser
            .parse_data(data)
            .expect("partial usage must be recovered");
        assert_eq!(usage.provider, LLMProvider::OpenAI);
        assert_eq!(usage.input_tokens, 29719);
        assert_eq!(usage.cache_creation_input_tokens, Some(29713));

        let record = crate::analyzer::token::record::TokenRecord::new(
            1,
            "qwen".to_string(),
            usage.provider.to_string(),
            usage.input_tokens,
            0,
        )
        .with_cache_tokens(
            usage.cache_creation_input_tokens.unwrap_or(0),
            usage.cache_read_input_tokens.unwrap_or(0),
        );
        assert_eq!(
            record.billed_input_tokens(),
            29719,
            "nested cache counters are already part of prompt_tokens"
        );
    }

    #[test]
    fn test_parse_dashscope_usage_without_prompt_tokens_details() {
        // DashScope response lacking prompt_tokens_details — cache fields
        // must remain None, preserving pre-fix behavior.
        let parser = TokenParser::new();
        let data = r#"{
            "id": "chatcmpl-ds-002",
            "model": "qwen3.6-plus",
            "usage": {
                "prompt_tokens": 500,
                "completion_tokens": 50,
                "total_tokens": 550
            }
        }"#;

        let event = create_test_event(data);
        let usage = parser.parse_event(&event).expect("should parse");
        assert_eq!(usage.input_tokens, 500);
        assert_eq!(usage.output_tokens, 50);
        assert_eq!(usage.cache_creation_input_tokens, None);
        assert_eq!(usage.cache_read_input_tokens, None);
    }

    #[test]
    fn test_skip_done_marker() {
        let parser = TokenParser::new();

        let event = create_test_event("[DONE]");
        assert!(parser.parse_event(&event).is_none());

        let event = create_test_event("[END]");
        assert!(parser.parse_event(&event).is_none());
    }

    #[test]
    fn test_parse_no_usage() {
        let parser = TokenParser::new();
        let data = r#"{"choices":[{"delta":{"content":"Hello"}}]}"#;

        let event = create_test_event(data);
        assert!(parser.parse_event(&event).is_none());
    }

    #[test]
    fn test_parse_data_directly() {
        let parser = TokenParser::new();
        let data = r#"{"usage":{"prompt_tokens":10,"completion_tokens":5},"model":"gpt-3.5"}"#;

        let usage = parser.parse_data(data);
        assert!(usage.is_some());

        let usage = usage.unwrap();
        assert_eq!(usage.input_tokens, 10);
        assert_eq!(usage.output_tokens, 5);
    }

    #[test]
    fn test_scan_partial_usage_dashscope_response_completed() {
        // Real dashscope `/compatible-mode/v1/responses` `response.completed`
        // payload, captured with curl. The strict JSON path should succeed
        // for this complete buffer, so this just confirms canonical fields.
        let data = r#"{"sequence_number":10,"type":"response.completed","response":{"top_logprobs":0,"instructions":"You are a helpful assistant.","metadata":{},"usage":{"total_tokens":60,"input_tokens_details":{"cached_tokens":0},"output_tokens":3,"input_tokens":57,"output_tokens_details":{"reasoning_tokens":0},"x_details":[{"total_tokens":60,"x_billing_type":"response_api","output_tokens":3,"input_tokens":57,"prompt_tokens_details":{"cached_tokens":0}}]},"created_at":1782287513,"model":"qwen3-coder-plus"}}"#;
        let parser = TokenParser::new();
        let usage = parser.parse_data(data).expect("usage should parse");
        assert_eq!(usage.input_tokens, 57);
        assert_eq!(usage.output_tokens, 3);
        // The nested counter must survive the strict JSON path too: the same
        // payload truncated recovers it through the scan fallback, so dropping
        // it here would make the complete buffer the less accurate of the two.
        assert_eq!(usage.cache_read_input_tokens, Some(0));
    }

    #[test]
    fn test_parse_responses_usage_with_nested_cached_tokens() {
        // The Responses API nests the cache-hit counter under
        // `input_tokens_details.cached_tokens`. Nothing read that key, so a
        // complete payload reported no cache reads at all even though the
        // counter was present.
        let data = r#"{"sequence_number":10,"type":"response.completed","response":{"usage":{"total_tokens":60,"input_tokens_details":{"cached_tokens":2},"output_tokens":3,"input_tokens":57},"model":"qwen3-coder-plus"}}"#;
        let parser = TokenParser::new();
        let usage = parser.parse_data(data).expect("usage should parse");
        assert_eq!(usage.input_tokens, 57);
        assert_eq!(usage.output_tokens, 3);
        assert_eq!(
            usage.cache_read_input_tokens,
            Some(2),
            "input_tokens_details.cached_tokens is the Responses-API cache counter"
        );
        // Guard the ordering the fallback already pinned for the truncated
        // variant: an OpenAI-style nested counter must not relabel the provider.
        assert_eq!(usage.provider, LLMProvider::OpenAI);
    }

    #[test]
    fn test_parse_responses_incomplete_usage() {
        // A capped Responses stream terminates with `response.incomplete`,
        // not `response.completed` — and the terminal event carries the
        // final usage either way. The strict path recognized `completed`
        // only, so everywhere TokenParser feeds usage (the drain
        // enrichment, the analyzer's SSE usage aggregation) a capped call
        // recorded no tokens at all, while the live message parser
        // recovered them (e534bec1b).
        let data = r#"{"sequence_number":7,"type":"response.incomplete","response":{"id":"resp_1","status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"usage":{"total_tokens":15,"input_tokens":10,"output_tokens":5},"model":"qwen3-coder-plus"}}"#;
        let parser = TokenParser::new();
        let usage = parser.parse_data(data).expect("usage should parse");
        assert_eq!(usage.input_tokens, 10);
        assert_eq!(usage.output_tokens, 5);
        // OpenAI-style usage keys must keep the OpenAI provider label so
        // billed_input_tokens does not switch to the Anthropic formula.
        assert_eq!(usage.provider, LLMProvider::OpenAI);
        // The model rides inside `response.model`; the event has no top-level
        // `model`, so the token record kept an empty model for Responses calls.
        assert_eq!(usage.model.as_deref(), Some("qwen3-coder-plus"));
    }

    #[test]
    fn test_scan_partial_usage_truncated_buffer() {
        // Simulate a continuation buffer where only the leading bytes around
        // the `usage` block survived; trailing braces / brackets are missing
        // and strict JSON parsing fails. The fallback path should still
        // recover the integer values.
        let data = r#"event:response.completed
data:{"sequence_number":10,"type":"response.completed","response":{"usage":{"total_tokens":60,"input_tokens_details":{"cached_tokens":2},"output_tokens":3,"input_tokens":57"#;
        let parser = TokenParser::new();
        let usage = parser
            .parse_data(data)
            .expect("partial usage should still parse");
        assert_eq!(usage.input_tokens, 57);
        assert_eq!(usage.output_tokens, 3);
        assert_eq!(usage.cache_read_input_tokens, Some(2));
        // OpenAI-style cache (cached_tokens) stays inside input: provider
        // must not be mislabeled as Anthropic.
        assert_eq!(usage.provider, LLMProvider::OpenAI);
    }

    #[test]
    fn test_scan_partial_usage_anthropic_cache_fields_report_anthropic() {
        // Truncated Anthropic message_delta: Anthropic bills cache tokens on
        // top of input_tokens, so the scan must label the provider Anthropic —
        // otherwise billed_input_tokens silently drops the cache counters.
        let data = r#"{"type":"message_delta","usage":{"input_tokens":100,"cache_creation_input_tokens":10,"cache_read_input_tokens":20"#;
        let parser = TokenParser::new();
        let usage = parser
            .parse_data(data)
            .expect("partial usage should still parse");
        assert_eq!(usage.input_tokens, 100);
        assert_eq!(usage.cache_creation_input_tokens, Some(10));
        assert_eq!(usage.cache_read_input_tokens, Some(20));
        assert_eq!(usage.provider, LLMProvider::Anthropic);
    }

    #[test]
    fn test_scan_partial_usage_skips_a_tool_schema_key() {
        // The Responses `response.completed` payload echoes the request's
        // tool definitions before `usage`. A tool parameter named like a
        // usage counter is an object schema, not a count; the scan used to
        // stop there and record input=0 for a truncated buffer.
        let data = r#"{"type":"response.completed","response":{"tools":[{"type":"function","function":{"name":"meter","parameters":{"type":"object","properties":{"input_tokens":{"type":"integer"},"output_tokens":{"type":"integer"}}}}}],"usage":{"input_tokens":57,"output_tokens":3"#;
        let parser = TokenParser::new();
        let usage = parser
            .parse_data(data)
            .expect("the real usage counters must still parse");
        assert_eq!(usage.input_tokens, 57);
        assert_eq!(usage.output_tokens, 3);
    }

    #[test]
    fn test_scan_partial_usage_returns_none_when_no_tokens() {
        let data = "event:response.output_text.delta\ndata:{\"delta\":\"hi\"}";
        let parser = TokenParser::new();
        assert!(parser.parse_data(data).is_none());
    }

    #[test]
    fn test_scan_partial_usage_only_input() {
        // Truncated JSON forces the regex-free string-scan fallback.
        let data = r#"{"input_tokens": 42"#;
        let parser = TokenParser::new();
        let usage = parser.parse_data(data).expect("should parse input only");
        assert_eq!(usage.input_tokens, 42);
        assert_eq!(usage.output_tokens, 0);
    }

    #[test]
    fn test_scan_partial_usage_only_output() {
        let data = r#"{"output_tokens": 7"#;
        let parser = TokenParser::new();
        let usage = parser.parse_data(data).expect("should parse output only");
        assert_eq!(usage.input_tokens, 0);
        assert_eq!(usage.output_tokens, 7);
    }

    #[test]
    fn test_scan_partial_usage_prompt_completion_aliases() {
        let data = r#"{"prompt_tokens": 10, "completion_tokens": 5"#;
        let parser = TokenParser::new();
        let usage = parser.parse_data(data).expect("should parse aliases");
        assert_eq!(usage.input_tokens, 10);
        assert_eq!(usage.output_tokens, 5);
    }

    #[test]
    fn test_scan_partial_usage_invalid_value_none() {
        let data = r#"{"input_tokens": "not a number"}"#;
        let parser = TokenParser::new();
        assert!(parser.parse_data(data).is_none());
    }

    #[test]
    fn test_parse_nonstream_responses_usage_without_details_is_openai() {
        let parser = TokenParser::new();
        let data = r#"{
            "id": "resp_123",
            "object": "response",
            "model": "gpt-4.1",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "hello"}]}],
            "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
        }"#;
        let usage = parser.parse_data(data).expect("responses usage");
        assert_eq!(usage.provider, LLMProvider::OpenAI);
        assert_eq!(usage.model.as_deref(), Some("gpt-4.1"));
        assert_eq!(usage.input_tokens, 100);
        assert_eq!(usage.output_tokens, 10);
        assert_eq!(usage.total_tokens(), 110);
    }

    #[test]
    fn test_scan_partial_usage_ignores_numeric_tool_schema_examples() {
        // A truncated Responses terminal payload echoes tool JSON Schemas
        // containing numeric default/example counters and even a nested
        // example `usage` object before canonical `response.usage`. Recovery
        // must read only canonical `response.usage`.
        let data = r#"event:response.completed
data:{"sequence_number":10,"type":"response.completed","response":{"id":"resp_1","tools":[{"type":"function","function":{"name":"report_usage","description":"example: {\"usage\":{\"input_tokens\":9999,\"output_tokens\":8888}}","parameters":{"type":"object","properties":{"input_tokens":{"type":"integer","default":9000},"output_tokens":{"type":"integer","default":8000},"cached_tokens":{"type":"integer","default":7000},"usage":{"type":"object","default":{"input_tokens":9000,"output_tokens":8000,"input_tokens_details":{"cached_tokens":7000}}}}}}}],"usage":{"total_tokens":60,"input_tokens_details":{"cached_tokens":2},"output_tokens":3,"input_tokens":57},"metadata":{"trace_id":"trunc"#;
        let parser = TokenParser::new();
        let usage = parser
            .parse_data(data)
            .expect("canonical response.usage must be recovered");
        assert_eq!(usage.input_tokens, 57);
        assert_eq!(usage.output_tokens, 3);
        assert_eq!(usage.cache_read_input_tokens, Some(2));
        assert_eq!(usage.provider, LLMProvider::OpenAI);
    }

    #[test]
    fn test_scan_partial_usage_does_not_invent_usage_before_real_block_arrives() {
        // Capture truncates inside `response.tools` after a nested schema
        // example `usage` object, before canonical `response.usage` arrives.
        let data = r#"event:response.completed
data:{"sequence_number":10,"type":"response.completed","response":{"id":"resp_1","tools":[{"type":"function","function":{"name":"report_usage","parameters":{"type":"object","properties":{"usage":{"type":"object","default":{"input_tokens":9000,"output_tokens":8000,"input_tokens_details":{"cached_tokens":7000}}}},"examples":[{"input_tokens":9000,"output_tokens":8000,"cached_tokens":7000}]}}}]"#;
        let parser = TokenParser::new();
        assert!(
            parser.parse_data(data).is_none(),
            "nested schema example usage must never produce a phantom TokenUsage"
        );
    }

    #[test]
    fn test_scan_partial_usage_ignores_string_escaped_usage_and_reads_message_start() {
        let data = r#"{"type":"message_start","extra":"{\"usage\":{\"input_tokens\":9000,\"output_tokens\":8000}}","message":{"id":"msg_1","content":[{"type":"text","text":"fake } \"input_tokens\": 9000"}],"usage":{"input_tokens":44,"cache_creation_input_tokens":11,"cache_read_input_tokens":22,"output_tokens":1"#;
        let parser = TokenParser::new();
        let usage = parser
            .parse_data(data)
            .expect("canonical message.usage must be recovered");
        assert_eq!(usage.input_tokens, 44);
        assert_eq!(usage.output_tokens, 1);
        assert_eq!(usage.cache_creation_input_tokens, Some(11));
        assert_eq!(usage.cache_read_input_tokens, Some(22));
        assert_eq!(usage.provider, LLMProvider::Anthropic);
    }

    #[test]
    fn test_scan_partial_usage_ignores_non_usage_envelope_with_tool_examples() {
        // Non-terminal envelope truncated inside echoed schema examples must
        // not fall back to bare-root extraction.
        let data = r#"{"type":"response.created","response":{"tools":[{"parameters":{"default":{"input_tokens":9000,"output_tokens":8000}}}],"usage":null"#;
        let parser = TokenParser::new();
        assert!(parser.parse_data(data).is_none());
    }

    #[test]
    fn test_scan_partial_usage_ignores_x_details_and_non_integer_values() {
        let data = r#"{"type":"response.completed","response":{"usage":{"x_details":[{"input_tokens":9999,"output_tokens":8888,"prompt_tokens_details":{"cached_tokens":7777}}],"input_tokens":57,"output_tokens":3,"input_tokens_details":{"cached_tokens":2},"extra_float":12.5,"extra_neg":-1"#;
        let parser = TokenParser::new();
        let usage = parser.parse_data(data).expect("canonical usage must parse");
        assert_eq!(usage.input_tokens, 57);
        assert_eq!(usage.output_tokens, 3);
        assert_eq!(usage.cache_read_input_tokens, Some(2));
        assert_eq!(usage.provider, LLMProvider::OpenAI);
    }

    #[test]
    fn test_scan_partial_usage_concatenated_sse_events_skips_earlier_delta() {
        let data = "event:response.output_text.delta\ndata:{\"type\":\"response.output_text.delta\",\"delta\":\"{\\\"input_tokens\\\":9000,\\\"output_tokens\\\":8000}\"}\n\nevent:response.completed\ndata:{\"type\":\"response.completed\",\"response\":{\"tools\":[{\"default\":{\"input_tokens\":9000,\"output_tokens\":8000}}],\"usage\":{\"input_tokens\":57,\"output_tokens\":3,\"input_tokens_details\":{\"cached_tokens\":2}";
        let parser = TokenParser::new();
        let usage = parser
            .parse_data(data)
            .expect("should recover usage from trailing response.completed event");
        assert_eq!(usage.input_tokens, 57);
        assert_eq!(usage.output_tokens, 3);
        assert_eq!(usage.cache_read_input_tokens, Some(2));
        assert_eq!(usage.provider, LLMProvider::OpenAI);
    }
}
