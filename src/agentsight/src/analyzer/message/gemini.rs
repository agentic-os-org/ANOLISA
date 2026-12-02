//! Google Gemini `generateContent` API parser
//!
//! This module parses request and response bodies for Google's
//! generative-language API. The model is carried by the URL, not the body:
//! `POST /v1beta/models/{model}:generateContent` (or
//! `:streamGenerateContent`, with `?alt=sse` when streaming), so callers pass
//! the name [`MessageParser::gemini_model_from_path`] read back into
//! [`GeminiParser::parse_request`].
//!
//! # Request format
//! ```json
//! {
//!   "systemInstruction": {"parts": [{"text": "Be concise"}]},
//!   "contents": [
//!     {"role": "user", "parts": [{"text": "Hi"}]},
//!     {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {}}}]},
//!     {"role": "user", "parts": [{"functionResponse": {"name": "lookup", "response": {}}}]}
//!   ],
//!   "generationConfig": {"temperature": 0.2, "maxOutputTokens": 64}
//! }
//! ```
//!
//! # Response format
//! `candidates[].content.parts[]` carries text and whole `functionCall`
//! objects (calls are not streamed as deltas), `candidates[].finishReason`
//! closes a candidate, and `usageMetadata` carries the counters. A streaming
//! response arrives as the same payload repeated per chunk, so
//! [`GeminiParser::parse_response`] also accepts a JSON array of them.
//!
//! [`MessageParser::gemini_model_from_path`]: super::MessageParser::gemini_model_from_path

use serde::{Deserialize, Serialize};

/// Deserialize an optional JSON array without rejecting the enclosing request
/// if an unexpected non-array wire value appears.
fn deserialize_optional_array<'de, D>(
    deserializer: D,
) -> Result<Option<Vec<serde_json::Value>>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    Ok(
        match Option::<serde_json::Value>::deserialize(deserializer)? {
            Some(serde_json::Value::Array(items)) => Some(items),
            _ => None,
        },
    )
}

/// Parse an exact finite `f64` integer within `int32` range as `i64`.
fn exact_f64_in_i32_range(v: f64) -> Option<i64> {
    (v.is_finite() && v.fract() == 0.0 && v >= f64::from(i32::MIN) && v <= f64::from(i32::MAX))
        .then_some(v as i64)
}

/// Deserialize an optional ProtoJSON integer field (`null`, integer, exact
/// integral float/exponent within `int32` such as `42.0` / `"4.2e1"`, or
/// decimal string such as `"42"`), falling back to `None` on unrecognized
/// shapes so an optional sampling hint never drops the typed request.
fn deserialize_optional_proto_i64<'de, D>(deserializer: D) -> Result<Option<i64>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    Ok(
        match Option::<serde_json::Value>::deserialize(deserializer)? {
            Some(serde_json::Value::Number(num)) => num
                .as_i64()
                .or_else(|| num.as_f64().and_then(exact_f64_in_i32_range)),
            Some(serde_json::Value::String(text)) => {
                let trimmed = text.trim();
                trimmed
                    .parse::<i64>()
                    .ok()
                    .or_else(|| trimmed.parse::<f64>().ok().and_then(exact_f64_in_i32_range))
            }
            _ => None,
        },
    )
}

/// Deserialize an optional ProtoJSON non-negative `u32` field (`null`,
/// integer, exact integral float/exponent in `0..=u32::MAX`, or decimal string
/// such as `"256"`), falling back to `None` on unrecognized shapes.
fn deserialize_optional_proto_u32<'de, D>(deserializer: D) -> Result<Option<u32>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let exact_u32 = |v: f64| -> Option<u32> {
        (v.is_finite() && v.fract() == 0.0 && v >= 0.0 && v <= f64::from(u32::MAX))
            .then_some(v as u32)
    };
    Ok(
        match Option::<serde_json::Value>::deserialize(deserializer)? {
            Some(serde_json::Value::Number(num)) => num
                .as_u64()
                .and_then(|v| u32::try_from(v).ok())
                .or_else(|| num.as_f64().and_then(exact_u32)),
            Some(serde_json::Value::String(text)) => {
                let trimmed = text.trim();
                trimmed
                    .parse::<u32>()
                    .ok()
                    .or_else(|| trimmed.parse::<f64>().ok().and_then(exact_u32))
            }
            _ => None,
        },
    )
}

/// Deserialize an optional ProtoJSON floating-point field (`null`, finite
/// number, or finite decimal string such as `"0.25"`), falling back to `None`
/// on non-finite or unrecognized values.
fn deserialize_optional_proto_f64<'de, D>(deserializer: D) -> Result<Option<f64>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    Ok(
        match Option::<serde_json::Value>::deserialize(deserializer)? {
            Some(serde_json::Value::Number(num)) => num.as_f64().filter(|v| v.is_finite()),
            Some(serde_json::Value::String(text)) => {
                text.trim().parse::<f64>().ok().filter(|v| v.is_finite())
            }
            _ => None,
        },
    )
}

// ============================================================================
// Gemini-specific request / response types
// ============================================================================

/// A Gemini `generateContent` request body.
///
/// `model` and `stream` are not on the wire: both are derived from the request
/// path (`/models/{model}:streamGenerateContent`), which is the only place
/// Gemini names them.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GeminiRequest {
    /// Model name read from the request path (e.g. "gemini-2.5-pro").
    /// Not on the wire: filled in by [`GeminiParser::parse_request`].
    #[serde(default)]
    pub model: String,

    /// Conversation turns; `role` is `user` or `model`
    #[serde(default)]
    pub contents: Vec<GeminiContent>,

    /// System prompt, carried outside `contents`
    #[serde(
        default,
        rename = "systemInstruction",
        alias = "system_instruction",
        skip_serializing_if = "Option::is_none"
    )]
    pub system_instruction: Option<GeminiContent>,

    /// Tool declarations available to the model (`functionDeclarations`,
    /// `googleSearch`, `codeExecution`, ...)
    #[serde(
        default,
        deserialize_with = "deserialize_optional_array",
        skip_serializing_if = "Option::is_none"
    )]
    pub tools: Option<Vec<serde_json::Value>>,

    /// Sampling and output controls
    #[serde(
        default,
        rename = "generationConfig",
        alias = "generation_config",
        skip_serializing_if = "Option::is_none"
    )]
    pub generation_config: Option<GeminiGenerationConfig>,

    /// Whether the path action is `:streamGenerateContent`.
    /// Not on the wire: filled in by [`GeminiParser::parse_request`].
    #[serde(default)]
    pub stream: bool,
}

/// One Gemini conversation turn (`contents[]` entry)
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GeminiContent {
    /// `user` or `model`; absent for `systemInstruction`
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role: Option<String>,

    /// Ordered content parts
    #[serde(default)]
    pub parts: Vec<GeminiPart>,
}

/// One content part.
///
/// Gemini marks the payload with a key rather than a `type` discriminator, so
/// every shape is optional and unknown keys are ignored: an unmodeled part
/// (e.g. `executableCode`) must not fail the whole exchange.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GeminiPart {
    /// Plain text
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,

    /// Marks a text part as model reasoning (`thought: true`)
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub thought: Option<bool>,

    /// A tool call the model issued
    #[serde(
        default,
        rename = "functionCall",
        skip_serializing_if = "Option::is_none"
    )]
    pub function_call: Option<GeminiFunctionCall>,

    /// A tool result the application sent back
    #[serde(
        default,
        rename = "functionResponse",
        skip_serializing_if = "Option::is_none"
    )]
    pub function_response: Option<GeminiFunctionResponse>,

    /// Inline binary payload (image/audio); kept opaque
    #[serde(
        default,
        rename = "inlineData",
        skip_serializing_if = "Option::is_none"
    )]
    pub inline_data: Option<serde_json::Value>,

    /// File reference (`fileData`); kept opaque
    #[serde(default, rename = "fileData", skip_serializing_if = "Option::is_none")]
    pub file_data: Option<serde_json::Value>,
}

/// A Gemini tool call: the tool name plus its argument object
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GeminiFunctionCall {
    /// Optional provider call ID, shared by a call and its response.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,

    /// Tool name
    #[serde(default)]
    pub name: String,

    /// Argument object as the model produced it
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub args: Option<serde_json::Value>,
}

/// A Gemini tool result.
///
/// The API allows either a `response` object or a `parts` array; both are kept
/// raw because the response is caller-defined.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GeminiFunctionResponse {
    /// Optional provider call ID, shared by a call and its response.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,

    /// Tool name this result belongs to
    #[serde(default)]
    pub name: String,

    /// Result object
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub response: Option<serde_json::Value>,
}

/// Gemini `generationConfig` sampling and output controls
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GeminiGenerationConfig {
    /// Sampling temperature
    #[serde(
        default,
        deserialize_with = "deserialize_optional_proto_f64",
        skip_serializing_if = "Option::is_none"
    )]
    pub temperature: Option<f64>,

    /// Output token cap
    #[serde(
        default,
        rename = "maxOutputTokens",
        alias = "max_output_tokens",
        deserialize_with = "deserialize_optional_proto_u32",
        skip_serializing_if = "Option::is_none"
    )]
    pub max_output_tokens: Option<u32>,

    /// Nucleus sampling
    #[serde(
        default,
        rename = "topP",
        alias = "top_p",
        deserialize_with = "deserialize_optional_proto_f64",
        skip_serializing_if = "Option::is_none"
    )]
    pub top_p: Option<f64>,

    /// Top-k sampling
    #[serde(
        default,
        rename = "topK",
        alias = "top_k",
        deserialize_with = "deserialize_optional_proto_u32",
        skip_serializing_if = "Option::is_none"
    )]
    pub top_k: Option<u32>,

    /// Frequency penalty
    #[serde(
        default,
        rename = "frequencyPenalty",
        alias = "frequency_penalty",
        deserialize_with = "deserialize_optional_proto_f64",
        skip_serializing_if = "Option::is_none"
    )]
    pub frequency_penalty: Option<f64>,

    /// Presence penalty
    #[serde(
        default,
        rename = "presencePenalty",
        alias = "presence_penalty",
        deserialize_with = "deserialize_optional_proto_f64",
        skip_serializing_if = "Option::is_none"
    )]
    pub presence_penalty: Option<f64>,

    /// Deterministic sampling seed
    #[serde(
        default,
        deserialize_with = "deserialize_optional_proto_i64",
        skip_serializing_if = "Option::is_none"
    )]
    pub seed: Option<i64>,

    /// Number of candidates to return
    #[serde(
        default,
        rename = "candidateCount",
        alias = "candidate_count",
        deserialize_with = "deserialize_optional_proto_u32",
        skip_serializing_if = "Option::is_none"
    )]
    pub candidate_count: Option<u32>,

    /// Stop sequences
    #[serde(
        default,
        rename = "stopSequences",
        alias = "stop_sequences",
        skip_serializing_if = "Option::is_none"
    )]
    pub stop_sequences: Option<Vec<String>>,
}

/// A Gemini `generateContent` response body
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GeminiResponse {
    /// Provider response id, when the gateway sends one
    #[serde(
        default,
        rename = "responseId",
        skip_serializing_if = "Option::is_none"
    )]
    pub response_id: Option<String>,

    /// Model version the provider actually served
    #[serde(
        default,
        rename = "modelVersion",
        skip_serializing_if = "Option::is_none"
    )]
    pub model_version: Option<String>,

    /// One entry per candidate
    #[serde(default)]
    pub candidates: Vec<GeminiCandidate>,

    /// Token counters
    #[serde(
        default,
        rename = "usageMetadata",
        skip_serializing_if = "Option::is_none"
    )]
    pub usage_metadata: Option<GeminiUsageMetadata>,
}

/// One Gemini response candidate
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GeminiCandidate {
    /// Completion content
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub content: Option<GeminiContent>,

    /// Why the candidate stopped (`STOP`, `MAX_TOKENS`, `SAFETY`, ...)
    #[serde(
        default,
        rename = "finishReason",
        skip_serializing_if = "Option::is_none"
    )]
    pub finish_reason: Option<String>,

    /// Candidate position in the response
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub index: Option<u32>,
}

impl GeminiResponse {
    /// Finish reason of the last candidate, when it reports one.
    ///
    /// Gemini answers with one candidate unless `candidateCount > 1`; the
    /// pipeline treats the last choice as decisive, matching the SSE
    /// aggregation that takes the final chunk's reason.
    pub fn finish_reason(&self) -> Option<&str> {
        self.candidates
            .iter()
            .rev()
            .find_map(|candidate| candidate.finish_reason.as_deref())
            .filter(|reason| !reason.is_empty())
    }
}

/// Gemini `usageMetadata` counters
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct GeminiUsageMetadata {
    /// Prompt tokens (`promptTokenCount`)
    #[serde(default, rename = "promptTokenCount")]
    pub prompt_token_count: u64,

    /// Generated tokens (`candidatesTokenCount`)
    #[serde(default, rename = "candidatesTokenCount")]
    pub candidates_token_count: u64,

    /// Total billed tokens (`totalTokenCount`)
    #[serde(default, rename = "totalTokenCount")]
    pub total_token_count: u64,

    /// Prompt tokens served from a cache (`cachedContentTokenCount`)
    #[serde(
        default,
        rename = "cachedContentTokenCount",
        skip_serializing_if = "Option::is_none"
    )]
    pub cached_content_token_count: Option<u64>,
}

// ============================================================================
// GeminiParser
// ============================================================================

/// A prompt-level safety block (`promptFeedback.blockReason`), when present
/// and non-empty. Google's response shape uses this instead of a candidate
/// when the input itself was refused.
///
/// Only the safety-class spellings are surfaced. `OTHER` means the prompt was
/// refused for an unstated reason and `BLOCK_REASON_UNSPECIFIED` says nothing;
/// carrying either as a finish reason would make the detector read the call as
/// a normal stop (`other`) or a truncated stream. They keep the pre-existing
/// empty-response behaviour instead of being recorded as a success.
pub(crate) fn safety_prompt_block_reason(body: &serde_json::Value) -> Option<&str> {
    /// Gemini's `BlockReason` values that name a safety policy.
    const SAFETY_BLOCK_REASONS: &[&str] =
        &["SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "IMAGE_SAFETY"];
    body.pointer("/promptFeedback/blockReason")
        .and_then(serde_json::Value::as_str)
        .filter(|reason| {
            SAFETY_BLOCK_REASONS
                .iter()
                .any(|known| reason.eq_ignore_ascii_case(known))
        })
}

/// Parser for Google's Gemini `generateContent` API
pub struct GeminiParser;

impl GeminiParser {
    /// Returns `true` if the path is a Gemini inference action.
    ///
    /// Delegates to [`MessageParser::gemini_model_from_path`] so the parser
    /// gate and `detect_provider`/`is_llm_api_path` cannot drift apart:
    /// `:countTokens` shares the URL shape but is not an inference call.
    ///
    /// [`MessageParser::gemini_model_from_path`]: super::MessageParser::gemini_model_from_path
    pub fn matches_path(path: &str) -> bool {
        super::MessageParser::gemini_model_from_path(path).is_some()
    }

    /// Parse a Gemini request body.
    ///
    /// `model` and `stream` cannot be read from the body; the caller supplies
    /// them from the request path. Returns `None` unless the body carries the
    /// `contents` array every generation request needs.
    pub fn parse_request(
        body: &serde_json::Value,
        model: &str,
        stream: bool,
    ) -> Option<GeminiRequest> {
        if !body
            .get("contents")
            .is_some_and(serde_json::Value::is_array)
        {
            log::trace!("Gemini request has no contents array");
            return None;
        }
        let mut request: GeminiRequest = serde_json::from_value(body.clone())
            .map_err(|e| log::trace!("Failed to parse Gemini request: {e}"))
            .ok()?;
        request.model = model.to_string();
        request.stream = stream;
        log::debug!(
            "Parsed Gemini request: model={}, contents={}, stream={}",
            request.model,
            request.contents.len(),
            request.stream,
        );
        Some(request)
    }

    /// Parse a Gemini response body.
    ///
    /// Accepts the single-object answer of `:generateContent` and the JSON
    /// array of chunk payloads that `parse_by_path_with_sse` reduces a
    /// `:streamGenerateContent` stream to.
    pub fn parse_response(body: &serde_json::Value) -> Option<GeminiResponse> {
        if let Some(chunks) = body.as_array() {
            return Self::aggregate_sse_chunks(chunks);
        }
        // A prompt blocked by a safety filter has no candidates and may carry
        // no usage metadata; its only answer signal is `promptFeedback`.
        if body.get("candidates").is_none()
            && body.get("usageMetadata").is_none()
            && safety_prompt_block_reason(body).is_none()
        {
            return None;
        }
        let mut response: GeminiResponse = serde_json::from_value(body.clone())
            .map_err(|e| log::trace!("Failed to parse Gemini response: {e}"))
            .ok()?;
        // Surface the block as a candidate finish reason so the call carries a
        // reason the interruption detector can classify (the provider blocks
        // the prompt, not a candidate, and sends no candidates at all).
        if response.candidates.is_empty()
            && let Some(reason) = safety_prompt_block_reason(body)
        {
            response.candidates.push(GeminiCandidate {
                finish_reason: Some(reason.to_string()),
                ..Default::default()
            });
        }
        log::debug!(
            "Parsed Gemini response: candidates={}, finish_reason={:?}",
            response.candidates.len(),
            response.finish_reason(),
        );
        Some(response)
    }

    /// Merge the chunk payloads of a `streamGenerateContent` stream.
    ///
    /// Each chunk repeats the response envelope with one increment: text parts
    /// carry the delta (`parts[].text`), function calls arrive as whole
    /// objects, only the terminal chunk carries a `finishReason`, and
    /// `usageMetadata` is a cumulative snapshot. Candidates are merged by
    /// `index` (position when absent) so a multi-candidate stream keeps its
    /// choices apart. Returns `None` when no chunk is Gemini-shaped, leaving
    /// the other providers' parsers to try.
    fn aggregate_sse_chunks(chunks: &[serde_json::Value]) -> Option<GeminiResponse> {
        let mut merged = GeminiResponse::default();
        let mut saw_gemini = false;
        let mut prompt_block: Option<String> = None;
        // Gemini repeats a candidate's parts, `functionCall` included, as
        // whole objects in every chunk. A call is identified by its candidate
        // and its position in the chunk's `parts` array; the last value per
        // slot folds the repeats. Keying by value instead would merge two
        // genuinely distinct calls that happen to share name and arguments.
        let mut call_slots: std::collections::HashMap<(usize, usize), usize> =
            std::collections::HashMap::new();

        for chunk in chunks {
            if let Some(reason) = safety_prompt_block_reason(chunk) {
                saw_gemini = true;
                prompt_block = Some(reason.to_string());
            }
            if merged.response_id.is_none() {
                merged.response_id = chunk
                    .get("responseId")
                    .and_then(serde_json::Value::as_str)
                    .filter(|id| !id.is_empty())
                    .map(str::to_string);
            }
            if let Some(version) = chunk
                .get("modelVersion")
                .and_then(serde_json::Value::as_str)
                .filter(|version| !version.is_empty())
            {
                merged.model_version = Some(version.to_string());
            }
            if let Some(usage) = chunk.get("usageMetadata") {
                saw_gemini = true;
                merged.usage_metadata = serde_json::from_value(usage.clone())
                    .ok()
                    .or(merged.usage_metadata);
            }
            let Some(candidates) = chunk.get("candidates").and_then(|c| c.as_array()) else {
                continue;
            };
            saw_gemini = true;
            for (position, candidate) in candidates.iter().enumerate() {
                // `index` is wire data, so it is never used to size the
                // vector: candidates arrive contiguously from slot 0 and a
                // far-away index would otherwise reserve one slot per
                // position below it. An index that is not the next free slot
                // cannot be a position of this response, and one past `u32`
                // does not fit the field that reports it, so both are dropped.
                let index = match candidate.get("index").and_then(serde_json::Value::as_u64) {
                    Some(index) => {
                        let fits = usize::try_from(index)
                            .ok()
                            .filter(|index| *index <= u32::MAX as usize)
                            .filter(|index| *index <= merged.candidates.len());
                        match fits {
                            Some(index) => index,
                            None => continue,
                        }
                    }
                    // Earlier skipped out-of-range candidates leave `merged.candidates`
                    // shorter than `position`; clamp so an unindexed follower appends contiguously.
                    None => position.min(merged.candidates.len()),
                };
                if index == merged.candidates.len() {
                    merged.candidates.push(GeminiCandidate::default());
                }
                let slot = &mut merged.candidates[index];
                if slot.index.is_none() {
                    slot.index = Some(index as u32);
                }
                if let Some(reason) = candidate
                    .get("finishReason")
                    .and_then(serde_json::Value::as_str)
                    .filter(|reason| !reason.is_empty())
                {
                    slot.finish_reason = Some(reason.to_string());
                }
                if let Some(role) = candidate
                    .get("content")
                    .and_then(|content| content.get("role"))
                    .and_then(serde_json::Value::as_str)
                {
                    let entry = slot.content.get_or_insert_with(GeminiContent::default);
                    if entry.role.is_none() {
                        entry.role = Some(role.to_string());
                    }
                }
                let Some(parts) = candidate
                    .get("content")
                    .and_then(|content| content.get("parts"))
                    .and_then(serde_json::Value::as_array)
                else {
                    continue;
                };
                let entry = slot.content.get_or_insert_with(GeminiContent::default);
                for (part_pos, part) in parts.iter().enumerate() {
                    let Ok(part) = serde_json::from_value::<GeminiPart>(part.clone()) else {
                        continue;
                    };
                    if part.function_call.is_some() {
                        if let Some(&existing) = call_slots.get(&(index, part_pos)) {
                            // The same whole call repeated by this chunk.
                            entry.parts[existing] = part;
                            continue;
                        }
                        call_slots.insert((index, part_pos), entry.parts.len());
                    }
                    entry.parts.push(part);
                }
            }
        }

        if !saw_gemini {
            return None;
        }
        // A slot only allocated to hold a position with no content and no
        // finish reason of its own is not an answer.
        merged
            .candidates
            .retain(|candidate| candidate.content.is_some() || candidate.finish_reason.is_some());
        // A prompt block never names a candidate, so carry it as the answer's
        // finish reason for the interruption detector, like the single-body
        // path above.
        if merged.candidates.is_empty()
            && let Some(reason) = prompt_block
        {
            merged.candidates.push(GeminiCandidate {
                finish_reason: Some(reason),
                ..Default::default()
            });
        }
        Some(merged)
    }
}

impl Default for GeminiParser {
    fn default() -> Self {
        Self
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matches_the_generation_actions_only() {
        assert!(GeminiParser::matches_path(
            "/v1beta/models/gemini-2.5-pro:generateContent"
        ));
        assert!(GeminiParser::matches_path(
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
        ));
        assert!(GeminiParser::matches_path(
            "/v1/projects/p/locations/us-central1/publishers/google/models/gemini-2.5-pro:generateContent"
        ));
        // Token counting shares the URL shape but is not an inference call.
        assert!(!GeminiParser::matches_path(
            "/v1beta/models/gemini-2.5-pro:countTokens"
        ));
        assert!(!GeminiParser::matches_path("/v1/chat/completions"));
    }

    #[test]
    fn parses_a_request_with_contents_system_and_tools() {
        let body = serde_json::json!({
            "systemInstruction": {"parts": [{"text": "Be concise"}]},
            "contents": [
                {"role": "user", "parts": [{"text": "Hi"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {"q": "x"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "lookup", "response": {"ok": true}}}]}
            ],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 64,
                "topP": 0.9,
                "topK": 5,
                "candidateCount": 1,
                "stopSequences": ["END"]
            }
        });

        let request = GeminiParser::parse_request(&body, "gemini-2.5-pro", false)
            .expect("Gemini request parses");

        assert_eq!(request.model, "gemini-2.5-pro");
        assert!(!request.stream);
        assert_eq!(request.contents.len(), 3);
        assert_eq!(request.contents[0].role.as_deref(), Some("user"));
        assert_eq!(request.contents[0].parts[0].text.as_deref(), Some("Hi"));
        let call = request.contents[1].parts[0]
            .function_call
            .as_ref()
            .expect("functionCall is kept");
        assert_eq!(call.name, "lookup");
        assert_eq!(call.args.as_ref(), Some(&serde_json::json!({"q": "x"})));
        let result = request.contents[2].parts[0]
            .function_response
            .as_ref()
            .expect("functionResponse is kept");
        assert_eq!(result.name, "lookup");
        assert_eq!(
            result.response.as_ref(),
            Some(&serde_json::json!({"ok": true}))
        );
        let system = request
            .system_instruction
            .as_ref()
            .expect("systemInstruction is kept");
        assert_eq!(system.parts[0].text.as_deref(), Some("Be concise"));
        let config = request
            .generation_config
            .as_ref()
            .expect("generationConfig is kept");
        assert_eq!(config.temperature, Some(0.2));
        assert_eq!(config.max_output_tokens, Some(64));
        assert_eq!(config.top_p, Some(0.9));
        assert_eq!(config.top_k, Some(5));
        assert_eq!(config.candidate_count, Some(1));
        assert_eq!(
            config.stop_sequences.as_deref(),
            Some(&["END".to_string()][..])
        );
    }

    #[test]
    fn parses_request_tool_declarations_and_penalties_and_seed() {
        let body = serde_json::json!({
            "contents": [{"role": "user", "parts": [{"text": "search logs"}]}],
            "tools": [
                {
                    "functionDeclarations": [{
                        "name": "grep_logs",
                        "description": "Search application logs",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {"pattern": {"type": "STRING"}}
                        }
                    }]
                },
                {"googleSearch": {}}
            ],
            "generationConfig": {
                "temperature": 0.4,
                "maxOutputTokens": 256,
                "topP": 0.85,
                "topK": 32,
                "frequencyPenalty": 0.15,
                "presencePenalty": 0.25,
                "seed": 42,
                "stopSequences": ["DONE"]
            }
        });

        let request = GeminiParser::parse_request(&body, "gemini-2.5-pro", true)
            .expect("Gemini request with tools and penalties parses");

        assert!(request.stream);
        let tools = request.tools.as_ref().expect("tools array is kept");
        assert_eq!(tools.len(), 2);
        assert_eq!(tools[0]["functionDeclarations"][0]["name"], "grep_logs");
        assert_eq!(tools[1], serde_json::json!({"googleSearch": {}}));

        let config = request
            .generation_config
            .as_ref()
            .expect("generationConfig is kept");
        assert_eq!(config.frequency_penalty, Some(0.15));
        assert_eq!(config.presence_penalty, Some(0.25));
        assert_eq!(config.seed, Some(42));

        // Round-trip serialization keeps the camelCase wire field names.
        let round_trip = serde_json::to_value(&request).expect("serializes");
        assert_eq!(round_trip["tools"].as_array().map(Vec::len), Some(2));
        assert_eq!(round_trip["generationConfig"]["frequencyPenalty"], 0.15);
        assert_eq!(round_trip["generationConfig"]["presencePenalty"], 0.25);
        assert_eq!(round_trip["generationConfig"]["seed"], 42);

        // Explicit null fields remain None instead of failing request parsing.
        let nullable = serde_json::json!({
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "tools": null,
            "generationConfig": {
                "frequencyPenalty": null,
                "presencePenalty": null,
                "seed": null
            }
        });
        let parsed_nullable = GeminiParser::parse_request(&nullable, "gemini-2.5-flash", false)
            .expect("explicit nulls parse cleanly");
        assert!(parsed_nullable.tools.is_none());
        let nullable_cfg = parsed_nullable.generation_config.as_ref().unwrap();
        assert_eq!(nullable_cfg.frequency_penalty, None);
        assert_eq!(nullable_cfg.presence_penalty, None);
        assert_eq!(nullable_cfg.seed, None);

        // ProtoJSON allows decimal strings and integral float/exponent forms
        // (e.g. `"maxOutputTokens": "256"`, `"seed": "4.2e1"`, `"seed": 42.0`),
        // as well as original snake_case protobuf field names.
        let quoted = serde_json::json!({
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "tools": [{"googleSearch": {}}],
            "generationConfig": {
                "temperature": "0.3",
                "maxOutputTokens": "256",
                "topK": "40",
                "frequencyPenalty": "0.15",
                "presencePenalty": "-0.25",
                "seed": "4.2e1"
            }
        });
        let parsed_quoted = GeminiParser::parse_request(&quoted, "gemini-2.5-pro", true)
            .expect("ProtoJSON string-encoded config fields must parse");
        assert!(parsed_quoted.stream);
        assert_eq!(parsed_quoted.tools.as_ref().map(Vec::len), Some(1));
        let quoted_cfg = parsed_quoted.generation_config.as_ref().unwrap();
        assert_eq!(quoted_cfg.temperature, Some(0.3));
        assert_eq!(quoted_cfg.max_output_tokens, Some(256));
        assert_eq!(quoted_cfg.top_k, Some(40));
        assert_eq!(quoted_cfg.frequency_penalty, Some(0.15));
        assert_eq!(quoted_cfg.presence_penalty, Some(-0.25));
        assert_eq!(quoted_cfg.seed, Some(42));

        let snake_case = serde_json::json!({
            "system_instruction": {"parts": [{"text": "Be concise"}]},
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "generation_config": {
                "max_output_tokens": 128.0,
                "frequency_penalty": "0.2",
                "presence_penalty": "0.4",
                "seed": 42.0
            }
        });
        let parsed_snake = GeminiParser::parse_request(&snake_case, "gemini-2.5-pro", true)
            .expect("snake_case protobuf aliases must parse");
        assert_eq!(
            parsed_snake
                .system_instruction
                .as_ref()
                .and_then(|s| s.parts[0].text.as_deref()),
            Some("Be concise")
        );
        let snake_cfg = parsed_snake.generation_config.as_ref().unwrap();
        assert_eq!(snake_cfg.max_output_tokens, Some(128));
        assert_eq!(snake_cfg.frequency_penalty, Some(0.2));
        assert_eq!(snake_cfg.presence_penalty, Some(0.4));
        assert_eq!(snake_cfg.seed, Some(42));

        let malformed_optional = serde_json::json!({
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "tools": {"unexpected": true},
            "generationConfig": {
                "temperature": 0.5,
                "maxOutputTokens": "not-a-cap",
                "frequencyPenalty": "NaN",
                "seed": "42.5"
            }
        });
        let parsed_degraded =
            GeminiParser::parse_request(&malformed_optional, "gemini-2.5-pro", true)
                .expect("malformed optional hints must not discard the typed request");
        assert!(parsed_degraded.stream);
        assert!(parsed_degraded.tools.is_none());
        let degraded_cfg = parsed_degraded.generation_config.as_ref().unwrap();
        assert_eq!(degraded_cfg.temperature, Some(0.5));
        assert_eq!(degraded_cfg.max_output_tokens, None);
        assert_eq!(degraded_cfg.frequency_penalty, None);
        assert_eq!(degraded_cfg.seed, None);
    }

    #[test]
    fn a_body_without_contents_is_not_a_gemini_request() {
        let body = serde_json::json!({"model": "gpt-4", "messages": []});
        assert!(GeminiParser::parse_request(&body, "gemini-2.5-pro", false).is_none());
        // A `contents` field of the wrong shape must not be claimed either.
        let body = serde_json::json!({"contents": "hello"});
        assert!(GeminiParser::parse_request(&body, "gemini-2.5-pro", false).is_none());
    }

    #[test]
    fn parses_a_non_streaming_response() {
        let body = serde_json::json!({
            "candidates": [{
                "content": {"role": "model", "parts": [
                    {"text": "4"},
                    {"functionCall": {"name": "lookup", "args": {"q": "x"}}}
                ]},
                "finishReason": "STOP",
                "index": 0
            }],
            "usageMetadata": {
                "promptTokenCount": 10,
                "candidatesTokenCount": 2,
                "totalTokenCount": 12
            },
            "responseId": "resp-gemini",
            "modelVersion": "gemini-2.5-flash"
        });

        let response = GeminiParser::parse_response(&body).expect("Gemini response parses");

        assert_eq!(response.response_id.as_deref(), Some("resp-gemini"));
        assert_eq!(response.model_version.as_deref(), Some("gemini-2.5-flash"));
        assert_eq!(response.finish_reason(), Some("STOP"));
        let content = response.candidates[0]
            .content
            .as_ref()
            .expect("candidate content");
        assert_eq!(content.parts[0].text.as_deref(), Some("4"));
        assert_eq!(
            content.parts[1]
                .function_call
                .as_ref()
                .expect("function call")
                .name,
            "lookup"
        );
        let usage = response.usage_metadata.expect("usage");
        assert_eq!(usage.prompt_token_count, 10);
        assert_eq!(usage.candidates_token_count, 2);
        assert_eq!(usage.total_token_count, 12);
    }

    #[test]
    fn the_last_candidate_finish_reason_is_decisive() {
        let body = serde_json::json!({"candidates": [
            {"content": {"parts": [{"text": "a"}]}, "finishReason": "SAFETY", "index": 0},
            {"content": {"parts": [{"text": "b"}]}, "finishReason": "STOP", "index": 1}
        ]});
        let response = GeminiParser::parse_response(&body).expect("response");
        assert_eq!(response.finish_reason(), Some("STOP"));
    }

    /// A prompt blocked by a safety filter answers with `promptFeedback`
    /// (`blockReason`) and no candidates. The parser read neither field, so
    /// the call had no finish reason and the detector reported it as an
    /// `empty_response` instead of `safety_filter`.
    #[test]
    fn prompt_feedback_block_surfaces_as_a_safety_finish_reason() {
        let blocked = serde_json::json!({
            "promptFeedback": {"blockReason": "SAFETY"},
            "usageMetadata": {"promptTokenCount": 7, "totalTokenCount": 7},
            "responseId": "resp-blocked"
        });
        let response = GeminiParser::parse_response(&blocked).expect("a prompt block must parse");
        assert_eq!(response.finish_reason(), Some("SAFETY"));
        assert_eq!(response.candidates.len(), 1);
        assert!(response.candidates[0].content.is_none());

        // No usage metadata: the body is still a Gemini answer.
        let bare = serde_json::json!({"promptFeedback": {"blockReason": "BLOCKLIST"}});
        let response = GeminiParser::parse_response(&bare).expect("a bare prompt block must parse");
        assert_eq!(response.finish_reason(), Some("BLOCKLIST"));

        let image = serde_json::json!({"promptFeedback": {"blockReason": "IMAGE_SAFETY"}});
        let response =
            GeminiParser::parse_response(&image).expect("an image safety block must parse");
        assert_eq!(response.finish_reason(), Some("IMAGE_SAFETY"));

        let chunks = serde_json::json!([
            {"promptFeedback": {"blockReason": "SAFETY"}},
            {"usageMetadata": {"promptTokenCount": 7, "totalTokenCount": 7}}
        ]);
        let response = GeminiParser::parse_response(&chunks).expect("stream block aggregates");
        assert_eq!(response.finish_reason(), Some("SAFETY"));
        assert_eq!(response.candidates.len(), 1);

        // An empty promptFeedback carries no block and must not turn an
        // unrelated body into a Gemini response.
        assert!(GeminiParser::parse_response(&serde_json::json!({"promptFeedback": {}})).is_none());
    }

    /// `OTHER` and `BLOCK_REASON_UNSPECIFIED` are prompt blocks too, but they
    /// do not name a safety policy. Carrying them as a finish reason would
    /// make the detector read the call as a normal stop (`other`) or a
    /// truncated stream, turning a withheld answer into a silent success.
    /// They keep the pre-existing empty-response behaviour.
    #[test]
    fn non_safety_prompt_block_keeps_the_empty_response_behaviour() {
        // With usage metadata the body is still parseable, as before this
        // fix, but no candidate or finish reason is synthesized.
        let other = serde_json::json!({
            "promptFeedback": {"blockReason": "OTHER"},
            "usageMetadata": {"promptTokenCount": 7, "totalTokenCount": 7}
        });
        let response =
            GeminiParser::parse_response(&other).expect("usage metadata keeps it parseable");
        assert!(response.candidates.is_empty());
        assert_eq!(response.finish_reason(), None);

        // Without a Gemini-shaped sibling field the body is not a Gemini
        // answer, exactly as before the safety fix.
        assert!(
            GeminiParser::parse_response(&serde_json::json!({
                "promptFeedback": {"blockReason": "BLOCK_REASON_UNSPECIFIED"}
            }))
            .is_none()
        );

        // A non-safety block must not mask a later safety block in a stream.
        let chunks = serde_json::json!([
            {"promptFeedback": {"blockReason": "OTHER"}},
            {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}},
            {"usageMetadata": {"promptTokenCount": 7, "totalTokenCount": 7}}
        ]);
        let response = GeminiParser::parse_response(&chunks).expect("stream block aggregates");
        assert_eq!(response.finish_reason(), Some("PROHIBITED_CONTENT"));
    }

    #[test]
    fn aggregates_streaming_chunks_into_one_response() {
        let chunks = serde_json::json!([
            {"candidates": [{"content": {"role": "model", "parts": [{"text": "hel"}]}, "index": 0}]},
            {"candidates": [{"content": {"role": "model", "parts": [{"text": "lo"}]}, "index": 0}]},
            {"candidates": [{"content": {"role": "model", "parts": [
                {"functionCall": {"name": "lookup", "args": {"q": "x"}}}
            ]}, "finishReason": "STOP", "index": 0}],
             "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 2, "totalTokenCount": 11},
             "responseId": "resp-stream"}
        ]);

        let response = GeminiParser::parse_response(&chunks).expect("stream aggregates");

        assert_eq!(response.candidates.len(), 1);
        assert_eq!(response.finish_reason(), Some("STOP"));
        let parts = &response.candidates[0]
            .content
            .as_ref()
            .expect("merged content")
            .parts;
        let text: String = parts
            .iter()
            .filter_map(|part| part.text.as_deref())
            .collect();
        assert_eq!(text, "hello");
        assert_eq!(
            parts[2]
                .function_call
                .as_ref()
                .map(|call| call.name.as_str()),
            Some("lookup")
        );
        assert_eq!(
            response.usage_metadata.expect("usage").prompt_token_count,
            9
        );
        assert_eq!(response.response_id.as_deref(), Some("resp-stream"));
    }

    /// Gemini's `streamGenerateContent` repeats a candidate's parts as whole
    /// objects, `functionCall` included: a call that arrives in two chunks is
    /// the same call, not two. The aggregate appended every copy, so a
    /// streamed call was described once per chunk; `tool_call_ids_json` then
    /// persisted the same id several times and tool-result pairing saw
    /// phantom calls. Fold a call by its candidate and part position, the
    /// rule the token-side merger already applies to the same stream.
    #[test]
    fn a_repeated_function_call_in_a_stream_is_kept_once() {
        let chunks = serde_json::json!([
            {"candidates": [{"content": {"role": "model", "parts": [
                {"text": "calling"},
                {"functionCall": {"id": "call-1", "name": "lookup", "args": {"q": "x"}}}
            ]}, "index": 0}]},
            {"candidates": [{"content": {"role": "model", "parts": [
                {"text": " the tool"},
                {"functionCall": {"id": "call-1", "name": "lookup", "args": {"q": "x"}}}
            ]}, "finishReason": "STOP", "index": 0}]}
        ]);

        let response = GeminiParser::parse_response(&chunks).expect("stream aggregates");
        let parts = &response.candidates[0]
            .content
            .as_ref()
            .expect("merged content")
            .parts;

        let calls: Vec<&GeminiFunctionCall> = parts
            .iter()
            .filter_map(|part| part.function_call.as_ref())
            .collect();
        assert_eq!(
            calls.len(),
            1,
            "a call repeated by the stream must be recorded once: {parts:?}"
        );
        assert_eq!(calls[0].id.as_deref(), Some("call-1"));

        let text: String = parts
            .iter()
            .filter_map(|part| part.text.as_deref())
            .collect();
        assert_eq!(text, "calling the tool");
    }

    /// Folding is positional, not by value: two genuinely distinct calls that
    /// happen to carry the same name and arguments remain two calls.
    #[test]
    fn two_identical_calls_at_different_positions_are_kept() {
        let call = serde_json::json!({"functionCall": {"name": "lookup", "args": {"q": "x"}}});
        let chunks = serde_json::json!([
            {"candidates": [{"content": {"parts": [call, call]}, "index": 0}]},
            {"candidates": [{"content": {"parts": [call, call]}, "finishReason": "STOP", "index": 0}]}
        ]);

        let response = GeminiParser::parse_response(&chunks).expect("stream aggregates");
        let parts = &response.candidates[0]
            .content
            .as_ref()
            .expect("merged content")
            .parts;
        let calls = parts
            .iter()
            .filter(|part| part.function_call.is_some())
            .count();
        assert_eq!(calls, 2, "distinct part positions stay distinct: {parts:?}");
    }

    /// A stream candidate's `index` is wire data, not a position this reader
    /// may allocate up to. Gemini numbers candidates contiguously from 0, so
    /// an index that is not the next free slot is not a position of this
    /// response; growing the vector to it let a few dozen bytes of traffic
    /// reserve one default candidate per position below it.
    #[test]
    fn a_non_contiguous_candidate_index_is_skipped_not_allocated() {
        let chunks = serde_json::json!([
            {"candidates": [
                {"content": {"parts": [{"text": "a"}]}, "index": 0},
                {"content": {"parts": [{"text": "b"}]}, "index": 64}
            ]}
        ]);

        let response = GeminiParser::parse_response(&chunks).expect("stream aggregates");

        assert_eq!(
            response.candidates.len(),
            1,
            "the contiguous candidate is kept and the far index is not materialized"
        );
        let text: String = response.candidates[0]
            .content
            .as_ref()
            .expect("merged content")
            .parts
            .iter()
            .filter_map(|part| part.text.as_deref())
            .collect();
        assert_eq!(text, "a");
    }

    #[test]
    fn unindexed_candidate_after_skipped_index_does_not_panic() {
        let chunks = serde_json::json!([
            {"candidates": [
                {"content": {"parts": [{"text": "skip"}]}, "index": 5},
                {"content": {"parts": [{"text": "kept"}]}}
            ]}
        ]);

        let response = GeminiParser::parse_response(&chunks).expect("stream aggregates");

        assert_eq!(response.candidates.len(), 1);
        let text: String = response.candidates[0]
            .content
            .as_ref()
            .expect("merged content")
            .parts
            .iter()
            .filter_map(|part| part.text.as_deref())
            .collect();
        assert_eq!(text, "kept");
    }

    #[test]
    fn a_stream_keeps_its_candidates_apart_and_takes_the_last_reason() {
        let chunks = serde_json::json!([
            {"candidates": [
                {"content": {"parts": [{"text": "a"}]}, "index": 0},
                {"content": {"parts": [{"text": "b"}]}, "index": 1}
            ]},
            {"candidates": [
                {"content": {"parts": [{"text": "!"}]}, "finishReason": "SAFETY", "index": 0},
                {"content": {"parts": [{"text": "?"}]}, "finishReason": "STOP", "index": 1}
            ]}
        ]);

        let response = GeminiParser::parse_response(&chunks).expect("stream aggregates");
        assert_eq!(response.candidates.len(), 2);
        assert_eq!(
            response.finish_reason(),
            Some("STOP"),
            "the last candidate's reason is decisive"
        );
        let texts: Vec<String> = response
            .candidates
            .iter()
            .map(|candidate| {
                candidate
                    .content
                    .as_ref()
                    .map(|content| {
                        content
                            .parts
                            .iter()
                            .filter_map(|part| part.text.as_deref())
                            .collect()
                    })
                    .unwrap_or_default()
            })
            .collect();
        assert_eq!(texts, vec!["a!".to_string(), "b?".to_string()]);
    }

    #[test]
    fn a_foreign_body_is_not_a_gemini_response() {
        assert!(GeminiParser::parse_response(&serde_json::json!({"id": "chatcmpl-1"})).is_none());
        assert!(GeminiParser::parse_response(&serde_json::json!([{"id": "1"}])).is_none());
    }
}
