//! Interruption detection rules applied to individual LLMCall events.
//!
//! # Online path (called immediately after each LLMCall is built)
//! `InterruptionDetector::detect(call)` checks a single call against all
//! single-call rules and returns any detected interruption events.
//!
//! # Tool-use path
//! `InterruptionDetector::detect_tool_use(tool)` inspects a `ToolUse` event
//! and returns a `tool_failure` interruption if the tool execution failed.

use super::types::{InterruptionEvent, InterruptionType};
use crate::genai::semantic::{LLMCall, MessagePart, ToolUse};

/// Whether the finish reason indicates a normal (non-truncated) end of generation.
///
/// `pause_turn` (Anthropic) means a long-running turn was paused by the server
/// and will be resumed by the client; the SSE stream itself completed normally,
/// so it must not be treated as truncation.
///
/// `refusal` (Anthropic) is the stop reason a safety classifier reports for a
/// declined answer; the API documents it as a normal `200` completion, not an
/// error, so the stream is complete and nothing was truncated.
///
/// `function_call` (OpenAI legacy function calling) is the predecessor of
/// `tool_calls`: the model finished its turn by emitting a function call and
/// the client executes it before asking again, so the stream completed
/// normally and must not be treated as truncation.
///
/// `other` and `language` (Gemini) are terminal stops the provider does not
/// explain further: the turn ended for a reason the enum has no specific value
/// for, or in an unsupported language. `finish_reason_unspecified` is the
/// enum's placeholder, reported when a gateway omits the reason altogether.
/// `image_other` is the image-generation counterpart of `other`: the picture
/// was abandoned for a reason the enum does not name, so it says nothing about
/// the transport either. `no_image` is the stop of a request that asked for a
/// picture and got none back — the answer was withheld, but the response
/// arrived whole, so it is a terminal stop and not a cut stream. None of them
/// says the stream was cut, so none of them is truncation. Stops that carry a
/// meaning the rule set has a better home for stay out of this list: a token
/// cap is rule 9, a safety stop is rule 6, a malformed, unexpected or
/// over-eager tool call is rule 6.5.
fn is_normal_finish(reason: Option<&str>) -> bool {
    /// The stop reasons a completed turn may report. Compared ASCII
    /// case-insensitively: the casing is the provider's, not the protocol's,
    /// and Gemini spells every one of them in upper case (`STOP`), which the
    /// detector stored verbatim and then failed to recognise.
    const NORMAL: &[&str] = &[
        "stop",
        "tool_calls",
        "function_call",
        "end_turn",
        "tool_use",
        "stop_sequence",
        "pause_turn",
        "refusal",
        "other",
        "language",
        "finish_reason_unspecified",
        "image_other",
        "no_image",
    ];
    reason.is_some_and(|reason| {
        NORMAL
            .iter()
            .any(|known| reason.eq_ignore_ascii_case(known))
    })
}

/// Whether the finish reason is a provider safety stop that withheld the answer.
///
/// OpenAI reports content_filter; Gemini reports safety, recitation, blocked
/// content, image safety, escalation, and prohibited-use policy stops.
/// Unknown, language, and malformed tool/response stops have other meanings.
/// GLM reports content moderation as sensitive. Match provider spellings
/// case-insensitively.
fn is_safety_stop_reason(reason: Option<&str>) -> bool {
    /// The safety-class finish reasons, lower-cased for comparison.
    const SAFETY: &[&str] = &[
        "safety",
        "recitation",
        "blocklist",
        "prohibited_content",
        "spii",
        "image_safety",
        "image_prohibited_content",
        "image_recitation",
        "escalation",
        "pup_limited_disabled",
        "sensitive",
    ];
    reason.is_some_and(|reason| {
        SAFETY
            .iter()
            .any(|known| reason.eq_ignore_ascii_case(known))
    })
}

/// Whether the finish reason indicates a token-limit stop (handled by rule 9).
///
/// Both spellings are in use: OpenAI and the DashScope native protocol report
/// `length`, Anthropic reports `max_tokens`.
fn is_token_limit_finish(reason: Option<&str>) -> bool {
    // Gemini reports the same cap as `MAX_TOKENS`; like the normal stop
    // reasons below it is matched case-insensitively.
    reason.is_some_and(|reason| {
        ["length", "max_tokens"]
            .iter()
            .any(|known| reason.eq_ignore_ascii_case(known))
    })
}

/// Structured error reported inside a `200` SSE body, if any.
///
/// An event's payload may arrive split over several `data:` lines — the SSE
/// grammar joins an event's data lines with a newline — so a pretty-printed or
/// wrapped error object never parses as a single line. Reading the lines one by
/// one therefore missed the error the provider streamed, and the call was
/// recorded without one. Each event's data lines are folded back into one
/// payload at its blank-line boundary, while the per-line attempt stays: a
/// payload that arrives whole must keep reading exactly as before.
fn structured_stream_error_text(raw_body: &str) -> Option<String> {
    if let Some(error) = structured_error_json_text(raw_body.trim()) {
        return Some(error);
    }

    let mut event_data = String::new();
    for line in raw_body.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            // A blank line ends the event: its payload is complete.
            if let Some(error) = structured_error_json_text(&event_data) {
                return Some(error);
            }
            event_data.clear();
            continue;
        }
        let payload = match trimmed.strip_prefix("data:") {
            Some(data) => data.trim(),
            // A comment line and the event's other fields (`id:`, `retry:`)
            // are not data: folding them in broke the payload they sit
            // next to.
            None if is_sse_non_data_line(trimmed) => continue,
            None => trimmed,
        };
        if payload.is_empty() || payload == "[DONE]" || payload.starts_with("event:") {
            continue;
        }
        if let Some(error) = structured_error_json_text(payload) {
            return Some(error);
        }
        if !event_data.is_empty() {
            event_data.push('\n');
        }
        event_data.push_str(payload);
    }
    structured_error_json_text(&event_data)
}

/// Whether an SSE line without a `data:` prefix is a comment (`:` first) or
/// one of the event's `id:` / `retry:` fields rather than a bare payload.
fn is_sse_non_data_line(line: &str) -> bool {
    line.starts_with(':') || line.starts_with("id:") || line.starts_with("retry:")
}

fn structured_error_json_text(candidate: &str) -> Option<String> {
    serde_json::from_str::<serde_json::Value>(candidate)
        .ok()
        .and_then(|value| structured_error_value_text(&value))
}

fn structured_error_value_text(value: &serde_json::Value) -> Option<String> {
    match value {
        serde_json::Value::Array(items) => items.iter().find_map(structured_error_value_text),
        serde_json::Value::Object(map) => {
            let event_type = map.get("type").and_then(|value| value.as_str());
            let is_error_event = event_type.is_some_and(|kind| {
                kind == "error" || kind.ends_with(".failed") || kind.ends_with(".error")
            });

            if let Some(error) = map.get("error").and_then(summarize_error_value) {
                return Some(error);
            }

            let response_error = map
                .get("response")
                .and_then(|response| response.get("error"))
                .and_then(summarize_error_value);
            if let Some(error) = response_error {
                return Some(error);
            }

            if is_error_event {
                return summarize_error_value(value);
            }

            None
        }
        _ => None,
    }
}

fn summarize_error_value(value: &serde_json::Value) -> Option<String> {
    match value {
        serde_json::Value::String(text) => {
            let trimmed = text.trim();
            if trimmed.is_empty() {
                None
            } else {
                Some(trimmed.to_string())
            }
        }
        serde_json::Value::Object(map) => {
            let text = ["type", "code", "status", "message"]
                .iter()
                .filter_map(|key| match map.get(*key) {
                    Some(serde_json::Value::String(s)) => {
                        let trimmed = s.trim();
                        (!trimmed.is_empty()).then(|| trimmed.to_string())
                    }
                    Some(serde_json::Value::Number(n)) if *key == "code" || *key == "status" => {
                        Some(n.to_string())
                    }
                    _ => None,
                })
                .collect::<Vec<_>>()
                .join(" ");
            if text.is_empty() { None } else { Some(text) }
        }
        _ => None,
    }
}

fn is_unauthorized_error_text(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    lower.contains("permission denied")
        || lower.contains("permission_denied")
        || lower.contains("forbidden")
        || lower.contains("sandbox")
        || lower.contains("not allowed")
        || lower.contains("access denied")
        || lower.contains("operation not permitted")
        || lower.contains("eperm")
        || lower.contains("eacces")
}

/// Checks for structured/specific tool-failure signals in free-form text.
///
/// Deliberately excludes generic words like "exception" or "failed" that
/// commonly appear in normal, non-error tool output (e.g. "handled the
/// exception gracefully"), which would otherwise cause false positives.
///
/// The `error:` prefix is kept: it is how the language runtimes announce a
/// command's own failure (`error: could not compile`, `Error: ECONNREFUSED`),
/// and it is the one signal the sibling scans of these same stored payloads
/// both read — the grader's `text_has_error_signal` and the grounding
/// classifier's `WEAK_ERROR_TOKENS`. Reading it only there meant one payload
/// was a `tool_failure` finding for the grader and no ToolFailure for the
/// detector.
fn text_has_tool_error_signal(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    lower.contains("traceback")
        || opens_with_an_exception(&lower)
        || mentions_failing_exit_code(&lower)
        || mentions_failing_http_status(text)
        || lower.contains("error:")
        || lower.contains("no such file or directory")
        || lower.contains("permission denied")
        || lower.contains("operation not permitted")
        || lower.contains("command not found")
        || lower.contains("eacces")
        || lower.contains("eperm")
        || lower.match_indices("\"status\"").any(|(index, field)| {
            lower[index + field.len()..]
                .trim_ascii_start()
                .strip_prefix(':')
                .is_some_and(|value| value.trim_ascii_start().starts_with("\"error\""))
        })
}

/// Whether the text opens with a JVM or SQL exception class name.
///
/// `traceback` is the Python spelling of "the tool crashed and this is why",
/// and the grounding classifier accepts the JVM/SQL spelling of the same
/// thing: `find_signature` returns R4 at High confidence for a payload that
/// *starts* with one of `outcome::EXCEPTION_MARKERS`, and the grader's
/// `text_has_error_signal` was aligned to it. This scan knew only the Python
/// one, so a call that died with its exception as the first line was a
/// certain failure in the classifier and produced no ToolFailure here.
///
/// The class name has to open the payload, the anchor the other two readers
/// apply: an exception the tool merely quotes deeper in its output describes
/// something it reported, not something it did. Leading whitespace is skipped
/// because output is routinely indented, and the comparison is
/// case-insensitive like the rest of this scan.
fn opens_with_an_exception(lower: &str) -> bool {
    /// The class names the grounding classifier reads, in
    /// `outcome::EXCEPTION_MARKERS`.
    const EXCEPTION_MARKERS: &[&str] = &["java.lang.", "NullPointerException", "SQLException"];
    let head = lower.trim_start();
    EXCEPTION_MARKERS.iter().any(|marker| {
        let marker = marker.to_ascii_lowercase();
        head.get(..marker.len())
            .is_some_and(|prefix| prefix == marker)
    })
}

/// Whether a line of the payload opens with an HTTP 4xx/5xx status.
///
/// A failed fetch reports itself this way when the tool printed the response
/// headers instead of an error string: a raw response and `curl -i` output
/// both start `HTTP/1.1 500 …`, and some wrappers drop the version. The
/// grader's `mentions_failing_http_status` and the grounding classifier's
/// `outcome::http_error_line` read the same shape, so a payload that both of
/// them grade a certain failure still produced no ToolFailure here.
///
/// The status has to open its line: a payload that merely mentions a code — a
/// URL, a changelog line, a sentence — is describing something else, the same
/// anchor the other two scans apply.
fn mentions_failing_http_status(text: &str) -> bool {
    text.lines().any(|line| {
        let trimmed = line.trim_start();
        let rest = trimmed
            .strip_prefix("HTTP/")
            .and_then(|after| after.split_once(' ').map(|(_, status)| status))
            .or_else(|| trimmed.strip_prefix("HTTP "));
        rest.is_some_and(|status| {
            let mut digits = status.chars();
            matches!(digits.next(), Some('4' | '5'))
                && digits.clone().take(2).all(|c| c.is_ascii_digit())
                && digits.count() >= 2
        })
    })
}

/// Spellings of a reported process exit status, compared case-insensitively.
///
/// The wording is the tool's choice, not a protocol field: a live capture
/// writes `(Command exited with code 1)` and another wrapper reports
/// `exit status 1`, neither of which spells `exit code`. The grader and the
/// grounding classifier read all three spellings for the same payloads, so a
/// scan that knew only the first missed a failed call on two of the three
/// capture formats.
const FAILING_EXIT_STATUS_MARKERS: &[&str] = &["exit code", "exited with code", "exit status"];

/// Wrapper a live capture puts in front of the marker, as in
/// `(Command exited with code 1)`.
const FAILING_EXIT_STATUS_WRAPPER: &str = "Command ";

/// Whether any reported exit status carries a non-zero value.
///
/// A zero status is the success spelling a passing command's output routinely
/// carries ("60 passing (exit code 0)"), and Anthropic's `is_error` is
/// optional while `content` may be a plain string, so that success spelling
/// reaches the bare-text scan with no explicit flag to vouch for it — the
/// bare `exit code` substring flagged it. Only a non-zero status is a failure
/// signal; the status may be separated by spaces, a colon, or an equals sign,
/// and more than one wording reports it.
///
/// The marker has to *report* the status: it must open its line, optionally
/// inside the parenthetical and `Command ` wrapper a live capture uses, the
/// same anchor the grader's scan and the grounding classifier apply
/// (`outcome::reported_exit_code`). A payload that merely quotes the wording —
/// a file the agent read, a log line — describes something else, and reading
/// it as this call's status recorded a ToolFailure for a successful `Read`.
fn mentions_failing_exit_code(text: &str) -> bool {
    text.lines().any(reports_failing_exit_status)
}

/// Whether one line reports a non-zero exit status.
fn reports_failing_exit_status(line: &str) -> bool {
    let mut rest = line.trim_start();
    if let Some(after_paren) = rest.strip_prefix('(') {
        rest = after_paren;
    }
    if let Some(head) = rest.get(..FAILING_EXIT_STATUS_WRAPPER.len()) {
        if head.eq_ignore_ascii_case(FAILING_EXIT_STATUS_WRAPPER) {
            rest = &rest[FAILING_EXIT_STATUS_WRAPPER.len()..];
        }
    }
    let lower = rest.to_ascii_lowercase();
    FAILING_EXIT_STATUS_MARKERS.iter().any(|marker| {
        lower.strip_prefix(marker).is_some_and(|after| {
            let status = after.trim_start_matches([' ', ':', '=']);
            status.starts_with(|c: char| c.is_ascii_digit() && c != '0')
        })
    })
}

fn tool_response_failure_text(value: &serde_json::Value) -> Option<String> {
    match value {
        serde_json::Value::String(text) => {
            let trimmed = text.trim();
            if trimmed.is_empty() {
                return None;
            }
            // A payload that is entirely valid JSON is read through its parsed
            // form. Scanning the encoded text again would re-judge a result
            // that declares success by its free-form content — the object arm
            // already trusts that flag — and could also match words that only
            // appear in a key or an escape.
            if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(trimmed) {
                return tool_response_failure_text(&parsed);
            }
            if text_has_tool_error_signal(trimmed) {
                Some(trimmed.to_string())
            } else {
                None
            }
        }
        serde_json::Value::Array(items) => items.iter().find_map(tool_response_failure_text),
        serde_json::Value::Object(map) => {
            let status_is_error = map
                .get("status")
                .and_then(|value| value.as_str())
                .is_some_and(|status| status.eq_ignore_ascii_case("error"));

            // Precedence matches `agentsight_atif::declared_tool_failure` and
            // `grader::evidence::declared_failure`: `is_error` / `isError`
            // first, then `success`, with `status == "error"` overriding either
            // polarity towards failure.
            let declared_error = if let Some(is_error) = map
                .get("is_error")
                .or_else(|| map.get("isError"))
                .and_then(|value| value.as_bool())
            {
                Some(is_error || status_is_error)
            } else if let Some(success) = map.get("success").and_then(|value| value.as_bool()) {
                Some(!success || status_is_error)
            } else {
                status_is_error.then_some(true)
            };

            // An explicit success flag settles the question. The content of a
            // successful result is free-form output that may legitimately
            // mention an exit code, a traceback or a missing path, so it must
            // not be read as a failure. Only an error status can contradict
            // the flag.
            if declared_error == Some(false) {
                return None;
            }

            let explicit_error = declared_error == Some(true);

            let nested_error = [
                "error", "message", "content", "output", "response", "details",
            ]
            .iter()
            .filter_map(|key| map.get(*key))
            .find_map(tool_response_failure_text);

            if let Some(error) = nested_error {
                return Some(error);
            }

            if explicit_error {
                return Some(value.to_string());
            }

            map.values().find_map(tool_response_failure_text)
        }
        _ => None,
    }
}

fn traced_tool_failure(call: &LLMCall) -> Option<(&'static str, Option<String>, String)> {
    // Only the trailing run of tool-result messages belongs to the turn this
    // call answers. Earlier results stay in the replayed history, and scanning
    // them blamed every later call for a failure that was already handled
    // (unified stamps each call's interruption_type from this event).
    // Slice the trailing run in forward chronological order so multi-message
    // parallel tool batches (OpenAI `role: "tool"` and Responses
    // `function_call_output`) report the first failing tool in the turn rather
    // than the last.
    let trailing_start = call
        .request
        .messages
        .iter()
        .rposition(|message| {
            !message
                .parts
                .iter()
                .any(|part| matches!(part, MessagePart::ToolCallResponse { .. }))
        })
        .map_or(0, |idx| idx + 1);
    let request_parts = call.request.messages[trailing_start..]
        .iter()
        .flat_map(|message| message.parts.iter());
    let response_parts = call
        .response
        .messages
        .iter()
        .flat_map(|message| message.parts.iter());

    request_parts.chain(response_parts).find_map(|part| {
        if let MessagePart::ToolCallResponse { id, response } = part {
            tool_response_failure_text(response)
                .map(|error| ("tool_call_response", id.clone(), error))
        } else {
            None
        }
    })
}

/// Configuration for the interruption detector
pub struct DetectorConfig {
    /// Ratio of output_tokens / max_tokens that triggers token_limit (default: 0.95)
    pub token_limit_ratio: f64,
    /// Minimum call duration to consider sse_truncated (avoid fast-fail false positives)
    pub sse_min_duration_ns: u64,
    /// Call duration threshold that triggers slow_response (default: 120 seconds)
    pub slow_response_ns_threshold: u64,
}

impl Default for DetectorConfig {
    fn default() -> Self {
        DetectorConfig {
            token_limit_ratio: 0.95,
            sse_min_duration_ns: 1_000_000_000, // 1 second
            slow_response_ns_threshold: 120_000_000_000, // 120 seconds
        }
    }
}

pub struct InterruptionDetector {
    pub config: DetectorConfig,
    /// When false, `detect` returns an empty vector without doing any work.
    /// Used to gate the interruption-detection feature via `agentsight.json`.
    enabled: bool,
}

impl Default for InterruptionDetector {
    fn default() -> Self {
        Self::new(DetectorConfig::default())
    }
}

impl InterruptionDetector {
    pub fn new(config: DetectorConfig) -> Self {
        InterruptionDetector {
            config,
            enabled: true,
        }
    }

    /// Create a disabled detector.
    ///
    /// `detect` returns an empty vector and consumes no meaningful memory.
    pub fn disabled() -> Self {
        InterruptionDetector {
            config: DetectorConfig::default(),
            enabled: false,
        }
    }

    /// Online detection: inspect a single completed LLMCall.
    ///
    /// Detection priority (higher = checked first):
    ///   1. AuthError       — 401/403
    ///   2. RateLimit       — 429
    ///   3. NetworkTimeout  — 408/504
    ///   4. ServiceUnavailable — 502/503 / overloaded, or a provider
    ///                        server-pressure finish reason (DeepSeek's
    ///                        `insufficient_system_resource`)
    ///   5. ContextOverflow — keywords in error body
    ///   5.5. ResourceExhaustion — quota/billing keywords
    ///   6. SafetyFilter    — finish_reason is a provider safety stop
    ///                        (`content_filter`, or Gemini's `SAFETY` family)
    ///   6.5. StateMachineError — protocol/state keywords, or a provider
    ///                        malformed-tool-call finish reason
    ///   7. LlmError        — generic HTTP >= 400 fallback
    ///   8. SseTruncated    — SSE stream ended prematurely
    ///   9. TokenLimit      — finish_reason == "length" + ratio
    ///  10. ContextOverflow via finish_reason heuristic
    ///  11. EmptyResponse   — HTTP 200 but no output messages
    ///  12. SlowResponse    — successful but duration > threshold
    pub fn detect(&self, call: &LLMCall) -> Vec<InterruptionEvent> {
        if !self.enabled {
            return Vec::new();
        }

        let mut events = Vec::new();

        let session_id = call.metadata.get("session_id").cloned();
        let trace_id = call.metadata.get("response_id").cloned();
        let conversation_id = call.metadata.get("conversation_id").cloned();
        let call_id = Some(call.call_id.clone());
        let pid = Some(call.pid);
        let agent_name = call.agent_name.clone();

        let status_code: u16 = call
            .metadata
            .get("status_code")
            .and_then(|s| s.parse().ok())
            .unwrap_or(200);

        let is_sse = call
            .metadata
            .get("is_sse")
            .map(|s| s == "true")
            .unwrap_or(false);
        let response_body = call.response.raw_body.as_deref().unwrap_or("");
        let stream_error = if status_code < 400 {
            if is_sse {
                structured_stream_error_text(response_body)
            } else {
                structured_error_json_text(response_body.trim())
            }
        } else {
            None
        };
        let effective_error = call.error.as_deref().or(stream_error.as_deref());
        let error_text = effective_error.unwrap_or("");
        let structured_error = error_text.to_ascii_lowercase();
        let response_error_body = if status_code >= 400 {
            response_body
        } else {
            ""
        };
        let combined_error = format!("{error_text} {response_error_body}").to_ascii_lowercase();

        // Bound here rather than at the safety-filter rule below: the
        // context-overflow rule needs it too, and it has to run before the
        // stream rules that read the same value.
        // Multi-choice responses (`n > 1`) carry one message per choice; the
        // last choice is decisive, matching the turn-terminal probe in
        // `call_builder` and the SSE aggregation that takes the final chunk.
        let finish_reason = call
            .response
            .messages
            .last()
            .and_then(|m| m.finish_reason.as_deref());

        let is_context_overflow = combined_error.contains("context_length_exceeded")
            || combined_error.contains("maximum context length")
            || combined_error.contains("context window")
            || combined_error.contains("context_length")
            || combined_error.contains("reduce the length")
            || combined_error.contains("prompt is too long")
            || combined_error.contains("input is too long")
            || combined_error.contains("tokens_limit_reached")
            || combined_error.contains("context limit")
            || combined_error.contains("exceeds the model")
            // Anthropic reports a generation that filled the context window as
            // a terminal stop reason of its own ("treat the response as
            // truncated"): the answer was cut at the window boundary, not by
            // the stream, so it is a context overflow and not `sse_truncated`.
            || finish_reason
                .is_some_and(|reason| reason.eq_ignore_ascii_case("model_context_window_exceeded"))
            // HTTP 413 from some gateways
            || status_code == 413;

        // ── 1. AuthError (401/403 / invalid_api_key) ──────────────────────────
        if status_code == 401
            || status_code == 403
            || combined_error.contains("invalid_api_key")
            || combined_error.contains("authentication")
            || combined_error.contains("unauthorized")
            || combined_error.contains("invalid x-api-key")
        {
            let detail = serde_json::json!({
                "model": call.model,
                "status_code": status_code,
                "error": effective_error,
            });
            events.push(InterruptionEvent::new(
                InterruptionType::AuthError,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
            return events;
        }

        // OpenAI and Azure OpenAI report a hard quota exhaustion as HTTP 429
        // with `insufficient_quota`. That is a billing limit rather than a
        // per-minute one, so rule 5.5 owns the wording and rule 2 must not
        // answer first.
        let is_hard_quota_exhaustion = combined_error.contains("insufficient_quota")
            || combined_error.contains("insufficient quota")
            || combined_error.contains("exceeded your current quota");

        // ── 2. RateLimit (429 / rate_limit) ────────────────────────────────────
        if !is_hard_quota_exhaustion
            && (status_code == 429
                || combined_error.contains("rate_limit")
                || combined_error.contains("rate limit")
                || combined_error.contains("too many requests"))
        {
            let detail = serde_json::json!({
                "model": call.model,
                "status_code": status_code,
                "error": effective_error,
            });
            events.push(InterruptionEvent::new(
                InterruptionType::RateLimit,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
            return events;
        }

        // ── 3. NetworkTimeout (408/504 / timeout) ─────────────────────────────
        if status_code == 408
            || status_code == 504
            || structured_error.contains("timeout")
            || structured_error.contains("timed out")
            || structured_error.contains("deadline exceeded")
        {
            let detail = serde_json::json!({
                "model": call.model,
                "status_code": status_code,
                "error": effective_error,
            });
            events.push(InterruptionEvent::new(
                InterruptionType::NetworkTimeout,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
            return events;
        }

        // ── 4. ServiceUnavailable (502/503 / overloaded) ──────────────────────
        // DeepSeek reports the same server pressure as a terminal finish
        // reason (`insufficient_system_resource`, its documented value for a
        // server short of system resources) on an otherwise clean 200
        // response rather than as an error body — the same shape Gemini uses
        // for `MALFORMED_FUNCTION_CALL` — so the reason is read here,
        // case-insensitively like the other finish-reason arms. Without this
        // arm a streamed stop fell to rule 8 and was reported as a transport
        // cut, and a non-streamed one produced no event at all.
        if status_code == 502
            || status_code == 503
            || combined_error.contains("overloaded")
            || combined_error.contains("service_unavailable")
            || combined_error.contains("server is overloaded")
            || combined_error.contains("model is overloaded")
            || finish_reason
                .is_some_and(|reason| reason.eq_ignore_ascii_case("insufficient_system_resource"))
        {
            let detail = serde_json::json!({
                "model": call.model,
                "status_code": status_code,
                "error": effective_error,
                "finish_reason": finish_reason,
            });
            events.push(InterruptionEvent::new(
                InterruptionType::ServiceUnavailable,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
            return events;
        }

        // ── 5. Context overflow ───────────────────────────────────────────────
        // 必须在 LlmError 之前检查，避免 400 + context 关键字被通用规则吞掉
        if is_context_overflow {
            let detail = serde_json::json!({
                "model": call.model,
                "status_code": status_code,
                "error": effective_error,
                "input_tokens": call.token_usage.as_ref().map(|u| u.input_tokens),
            });
            events.push(InterruptionEvent::new(
                InterruptionType::ContextOverflow,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
            return events; // context overflow supersedes all other rules
        }

        // ── 5.5 Resource exhaustion (quota / billing / spending limits) ───
        // Distinct from per-minute rate limiting (Rule 2): these are harder
        // limits that typically require user action (upgrade plan, add credits).
        let is_resource_exhaustion = status_code == 402
            || combined_error.contains("quota")
            || combined_error.contains("billing")
            || combined_error.contains("insufficient")
            || combined_error.contains("usage_limit")
            || combined_error.contains("daily limit")
            || combined_error.contains("monthly limit")
            || combined_error.contains("spending limit")
            || combined_error.contains("credit")
            || combined_error.contains("exhausted")
            || combined_error.contains("allowance");
        if is_resource_exhaustion {
            let detail = serde_json::json!({
                "model": call.model,
                "status_code": status_code,
                "error": effective_error,
            });
            events.push(InterruptionEvent::new(
                InterruptionType::ResourceExhaustion,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
            return events;
        }

        // ── 6. SafetyFilter (finish_reason == "content_filter") ───────────────
        // 必须在 LlmError 之前检查：部分厂商对 content_filter 返回 200 + finish_reason
        // Gemini 用自己的一套安全类 finishReason（见 is_safety_stop_reason），
        // 同样在 200 响应里表示「供应商安全策略拦下了这次生成」而非流被截断。
        let is_content_filter =
            finish_reason.is_some_and(|reason| reason.eq_ignore_ascii_case("content_filter"));
        if is_content_filter || is_safety_stop_reason(finish_reason) {
            let detail = serde_json::json!({
                "model": call.model,
                "finish_reason": finish_reason,
                "error": effective_error,
            });
            events.push(InterruptionEvent::new(
                InterruptionType::SafetyFilter,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
            return events;
        }

        // ── 6.5 State machine / protocol error ──────────────────────────────
        // Agent received a response that violates expected protocol state,
        // e.g. malformed response structure or invalid state transition.
        // Gemini reports invalid tool calls and malformed responses as terminal
        // reasons rather than error bodies; classify those as protocol failures.
        let is_state_error = combined_error.contains("invalid state")
            || combined_error.contains("protocol error")
            || combined_error.contains("malformed")
            || combined_error.contains("unexpected response")
            || combined_error.contains("invalid transition")
            || combined_error.contains("parse error")
            || combined_error.contains("deserialization")
            || finish_reason.is_some_and(|reason| {
                [
                    "malformed_function_call",
                    "unexpected_tool_call",
                    "missing_thought_signature",
                    "malformed_response",
                    "too_many_tool_calls",
                ]
                .iter()
                .any(|known| reason.eq_ignore_ascii_case(known))
            });
        if is_state_error {
            let detail = serde_json::json!({
                "model": call.model,
                "status_code": status_code,
                "error": effective_error,
                "finish_reason": finish_reason,
            });
            events.push(InterruptionEvent::new(
                InterruptionType::StateMachineError,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
            return events;
        }

        // ── 7. LLM error (non-context HTTP/API errors) ────────────────────────
        // 通用兜底：所有 HTTP >= 400 且未被上述规则匹配的错误
        if status_code >= 400 || call.error.is_some() || stream_error.is_some() {
            let detail = serde_json::json!({
                "status_code": status_code,
                "error": effective_error,
                "model": call.model,
            });
            events.push(InterruptionEvent::new(
                InterruptionType::LlmError,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
            return events;
        }

        // ── 8. SSE truncated ──────────────────────────────────────────────────
        // 严格条件：SSE 流 + 持续时间 >= 阈值 + 无正常终止标志 + 非 token-limit
        // 正常终止标志：finish_reason 为
        // stop/tool_calls/function_call/end_turn/tool_use/stop_sequence/pause_turn/refusal
        // 以及 Gemini 的 other/language/finish_reason_unspecified（终止了但没有
        // 更具体的归类，不代表流被截断）
        // token-limit (length/max_tokens) 由 rule 9 单独处理（rule 10 只处理
        // `length` 下的输入溢出启发式）
        if is_sse
            && !is_normal_finish(finish_reason)
            && !is_token_limit_finish(finish_reason)
            && call.duration_ns >= self.config.sse_min_duration_ns
        {
            let detail = serde_json::json!({
                "model": call.model,
                "duration_ms": call.duration_ns / 1_000_000,
                "sse_event_count": call.metadata.get("sse_event_count"),
            });
            events.push(InterruptionEvent::new(
                InterruptionType::SseTruncated,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
        }

        // ── 9. Token limit (output capped by max_tokens) ──────────────────────
        if is_token_limit_finish(finish_reason) {
            // A cap of 0 is "no cap" — a lenient gateway accepts
            // `max_tokens: 0` and the request parser stores it verbatim —
            // not a limit the output can be measured against: dividing by it
            // makes the ratio +inf, which passed the threshold
            // unconditionally and fabricated a TokenLimit whose detail
            // serialised the ratio as JSON `null`. The same "zero disables"
            // reading the runtime limits config uses.
            if let Some(max_tokens) = call.request.max_tokens.filter(|&cap| cap > 0) {
                if let Some(usage) = &call.token_usage {
                    let ratio = usage.output_tokens as f64 / max_tokens as f64;
                    if ratio >= self.config.token_limit_ratio {
                        let detail = serde_json::json!({
                            "model": call.model,
                            "output_tokens": usage.output_tokens,
                            "max_tokens": max_tokens,
                            "ratio": ratio,
                        });
                        events.push(InterruptionEvent::new(
                            InterruptionType::TokenLimit,
                            session_id.clone(),
                            trace_id.clone(),
                            conversation_id.clone(),
                            call_id.clone(),
                            pid,
                            agent_name.clone(),
                            call.end_timestamp_ns as i64,
                            Some(detail),
                        ));
                    }
                }
            }
        }

        // ── 10. Context overflow via finish_reason (200 response, input overflow)
        // 有些模型在输入超出上下文窗口时仍返回 200 + finish_reason="length"。
        // 通过 input_tokens >> max_tokens 启发式判定（input > max_tokens * 4）
        if finish_reason.is_some_and(|reason| reason.eq_ignore_ascii_case("length")) {
            if let Some(usage) = &call.token_usage {
                // Same guard as rule 9: a zero cap means "no cap", and with
                // no cap `input > max_tokens * 4` held for any input at all,
                // fabricating a ContextOverflow for every `length` finish a
                // lenient gateway answered with `max_tokens: 0`.
                if let Some(max_tokens) = call.request.max_tokens.filter(|&cap| cap > 0) {
                    // If input tokens are much larger than the output cap, this
                    // is almost certainly a context-length issue, not output truncation.
                    // Widen before multiplying: a large (but legal) max_tokens
                    // overflows u32, and the wrap can make any input look
                    // oversized (or hide a real overflow).
                    if u64::from(usage.input_tokens) > u64::from(max_tokens) * 4 {
                        let detail = serde_json::json!({
                            "model": call.model,
                            "input_tokens": usage.input_tokens,
                            "max_tokens": max_tokens,
                            "finish_reason": "length",
                            "note": "input_tokens >> max_tokens suggests context overflow",
                        });
                        events.push(InterruptionEvent::new(
                            InterruptionType::ContextOverflow,
                            session_id.clone(),
                            trace_id.clone(),
                            conversation_id.clone(),
                            call_id.clone(),
                            pid,
                            agent_name.clone(),
                            call.end_timestamp_ns as i64,
                            Some(detail),
                        ));
                    }
                }
            }
        }

        // ── 11. Tool failure from traced tool_result/tool_call_response ─────────
        // Some agents include actual tool execution results in the next LLMCall
        // request history.  Detect failed tool results directly from that trace
        // data even when no standalone ToolUse event is emitted.
        if events.is_empty() {
            if let Some((source, tool_use_id, error)) = traced_tool_failure(call) {
                let itype = if is_unauthorized_error_text(&error) {
                    InterruptionType::UnauthorizedAction
                } else {
                    InterruptionType::ToolFailure
                };
                let detail = serde_json::json!({
                    "model": call.model,
                    "source": source,
                    "tool_use_id": tool_use_id,
                    "error": error,
                });
                events.push(InterruptionEvent::new(
                    itype,
                    session_id.clone(),
                    trace_id.clone(),
                    conversation_id.clone(),
                    call_id.clone(),
                    pid,
                    agent_name.clone(),
                    call.end_timestamp_ns as i64,
                    Some(detail),
                ));
            }
        }

        // ── 12. Slow response (successful call but duration exceeds threshold) ─
        // Catches cases where the LLM eventually succeeded but took unusually
        // long, degrading user experience.  This intentionally runs before
        // EmptyResponse so long-running calls are reported as latency issues.
        if events.is_empty()
            && status_code < 400
            && call.error.is_none()
            && stream_error.is_none()
            && call.duration_ns >= self.config.slow_response_ns_threshold
        {
            let detail = serde_json::json!({
                "model": call.model,
                "duration_ms": call.duration_ns / 1_000_000,
                "threshold_ms": self.config.slow_response_ns_threshold / 1_000_000,
            });
            events.push(InterruptionEvent::new(
                InterruptionType::SlowResponse,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
        }

        // ── 13. Empty response (200 OK but no output messages and no error) ─────
        // Catches cases where the LLM returned an empty body or zero messages
        // without any error signal — the call “succeeded” but produced nothing useful.
        if events.is_empty()
            && status_code < 400
            && call.error.is_none()
            && stream_error.is_none()
            && call.response.messages.is_empty()
        {
            let detail = serde_json::json!({
                "model": call.model,
                "duration_ms": call.duration_ns / 1_000_000,
                "note": "HTTP 200 but no output messages",
            });
            events.push(InterruptionEvent::new(
                InterruptionType::EmptyResponse,
                session_id.clone(),
                trace_id.clone(),
                conversation_id.clone(),
                call_id.clone(),
                pid,
                agent_name.clone(),
                call.end_timestamp_ns as i64,
                Some(detail),
            ));
        }

        events
    }

    /// Inspect a `ToolUse` event and return a `tool_failure` or
    /// `unauthorized_action` interruption if the tool execution failed.
    ///
    /// When the failure error message contains permission-related keywords
    /// (permission denied, sandbox, forbidden, etc.), the event is classified
    /// as `UnauthorizedAction`; otherwise it falls back to `ToolFailure`.
    pub fn detect_tool_use(
        &self,
        tool: &ToolUse,
        session_id: Option<String>,
        conversation_id: Option<String>,
    ) -> Vec<InterruptionEvent> {
        if !self.enabled || tool.success {
            return Vec::new();
        }

        // Classify permission-related tool failures as UnauthorizedAction
        let error_lower = tool.error.as_deref().unwrap_or("").to_ascii_lowercase();
        let is_unauthorized = is_unauthorized_error_text(&error_lower);

        let itype = if is_unauthorized {
            InterruptionType::UnauthorizedAction
        } else {
            InterruptionType::ToolFailure
        };

        let detail = serde_json::json!({
            "tool_name": tool.tool_name,
            "tool_use_id": tool.tool_use_id,
            "error": tool.error,
            "duration_ms": tool.duration_ns.map(|d| d / 1_000_000),
        });
        vec![InterruptionEvent::new(
            itype,
            session_id,
            None,
            conversation_id,
            None,
            Some(tool.pid),
            None,
            tool.timestamp_ns as i64,
            Some(detail),
        )]
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::genai::semantic::*;
    use std::collections::HashMap;

    fn make_base_call() -> LLMCall {
        LLMCall {
            call_id: "call-001".to_string(),
            start_timestamp_ns: 1_000_000_000,
            end_timestamp_ns: 2_000_000_000,
            duration_ns: 1_000_000_000,
            provider: "openai".to_string(),
            model: "gpt-4".to_string(),
            request: LLMRequest {
                messages: vec![],
                temperature: None,
                max_tokens: None,
                frequency_penalty: None,
                presence_penalty: None,
                top_p: None,
                top_k: None,
                seed: None,
                stop_sequences: None,
                stream: false,
                tools: None,
                raw_body: None,
            },
            response: LLMResponse {
                messages: vec![],
                streamed: false,
                raw_body: None,
            },
            token_usage: None,
            error: None,
            pid: 1234,
            process_name: "agent".to_string(),
            agent_name: Some("TestAgent".to_string()),
            metadata: HashMap::from([("status_code".to_string(), "200".to_string())]),
        }
    }

    #[test]
    fn test_no_interruption_for_normal_call() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "Hello".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(events.is_empty());
    }

    #[test]
    fn test_detect_context_overflow_keyword() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.error = Some("context_length_exceeded".to_string());
        call.metadata
            .insert("status_code".to_string(), "400".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ContextOverflow
        );
    }

    #[test]
    fn test_detect_context_overflow_http_413() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "413".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ContextOverflow
        );
    }

    #[test]
    fn test_detect_context_overflow_response_body() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "400".to_string());
        // 修复后从 call.response.raw_body 读取响应体
        call.response.raw_body = Some("maximum context length is 128k".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ContextOverflow
        );
    }

    #[test]
    fn test_detect_llm_error_http_500() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "500".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::LlmError);
    }

    #[test]
    fn test_detect_llm_error_with_error_field() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.error = Some("internal_server_error".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::LlmError);
    }

    #[test]
    fn test_detect_sse_truncated() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000; // > 1 second min
        // response.messages is empty
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::SseTruncated);
    }

    #[test]
    fn test_no_sse_truncated_short_duration() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 500_000_000; // < 1 second min
        // Add messages to prevent EmptyResponse from firing
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(events.is_empty());
    }

    /// Anthropic reports a generation that filled the context window as a
    /// terminal `stop_reason` of its own. The stream completed — the answer was
    /// cut at the window boundary — so it is a context overflow, not a
    /// truncated stream, and before this it was the only stop reason in neither
    /// list: rule 8 reported SseTruncated (High) and the real type was lost.
    #[test]
    fn test_model_context_window_exceeded_is_context_overflow() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 5_000_000_000; // > 1 second min
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("model_context_window_exceeded".to_string()),
        }];
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ContextOverflow
        );
    }

    /// Gemini reports every finish reason in upper case (`STOP`, `MAX_TOKENS`,
    /// `SAFETY`), and `finish_reason` is stored exactly as the wire carried it.
    /// The detector compared it against lower-case spellings only, so a Gemini
    /// stream that ended normally matched no normal-stop spelling and rule 8
    /// reported `sse_truncated` (High) on every completed generation.
    #[test]
    fn test_gemini_uppercase_stop_is_a_normal_finish() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 5_000_000_000; // > 1 second min
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "4".to_string(),
            }],
            name: None,
            finish_reason: Some("STOP".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events.is_empty(),
            "a complete Gemini answer must not report an interruption, got {events:?}"
        );
    }

    /// The token-limit spelling is cased by the provider too: Gemini answers
    /// `MAX_TOKENS` where OpenAI answers `length`. Rule 8 must skip it (rule 9
    /// owns it) and rule 9 must still fire on the ratio.
    #[test]
    fn test_gemini_uppercase_max_tokens_is_a_token_limit() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 5_000_000_000;
        call.request.max_tokens = Some(4096);
        call.token_usage = Some(TokenUsage {
            input_tokens: 1000,
            output_tokens: 3900, // 3900/4096 = 0.952 >= 0.95
            total_tokens: 4900,
            cache_creation_input_tokens: None,
            cache_read_input_tokens: None,
        });
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "partial".to_string(),
            }],
            name: None,
            finish_reason: Some("MAX_TOKENS".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::TokenLimit),
            "an upper-case MAX_TOKENS stop must report TokenLimit, got {events:?}"
        );
    }

    /// A request with `max_tokens: 0` — which a lenient gateway accepts and
    /// the request parser stores verbatim (`openai_parse` copies the value
    /// through `as_u64`) — means "no cap", not a cap of zero. Rule 9 divided
    /// by it anyway: a `length` finish produced ratio `+inf`, which passed the
    /// 0.95 threshold unconditionally and fabricated a TokenLimit whose
    /// detail serialised the ratio as JSON `null`; rule 10's
    /// `input > max_tokens * 4` then held for any input at all and fabricated
    /// a ContextOverflow on top, blaming the context window for a call the
    /// gateway simply did not cap. Zero gates both rules, the same
    /// "zero disables" reading the runtime limits config already uses.
    #[test]
    fn a_zero_max_tokens_cap_limits_nothing() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.max_tokens = Some(0);
        call.token_usage = Some(TokenUsage {
            input_tokens: 100,
            output_tokens: 50,
            total_tokens: 150,
            cache_creation_input_tokens: None,
            cache_read_input_tokens: None,
        });
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "partial".to_string(),
            }],
            name: None,
            finish_reason: Some("length".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::TokenLimit),
            "a zero cap is no cap, so no output-ratio limit can be claimed, got {events:?}"
        );
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::ContextOverflow),
            "a zero cap is no cap, so no input overflow can be claimed, got {events:?}"
        );

        // The same rules still fire under a real cap: an output ratio past
        // the threshold and an input beyond four times the cap.
        call.request.max_tokens = Some(100);
        call.token_usage = Some(TokenUsage {
            input_tokens: 500,
            output_tokens: 96, // 96/100 = 0.96 >= 0.95
            total_tokens: 596,
            cache_creation_input_tokens: None,
            cache_read_input_tokens: None,
        });
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::TokenLimit),
            "a positive cap still reports the output limit, got {events:?}"
        );
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::ContextOverflow),
            "a positive cap still reports the input overflow heuristic, got {events:?}"
        );
    }

    /// Gemini turns a generation away with a safety-class `finishReason`
    /// instead of a `content_filter` spelling: `SAFETY` (prompt or answer
    /// blocked by a safety policy) and its siblings `RECITATION`, `BLOCKLIST`,
    /// `PROHIBITED_CONTENT`, `SPII` and `IMAGE_SAFETY`. Folding the case only
    /// taught the detector the upper-case spelling of the words it already
    /// knew, so these stops matched no rule and fell through to rule 8, which
    /// reported a truncated stream (High) for a response the provider had
    /// delivered in full and deliberately withheld. They are safety stops:
    /// rule 6 owns them and rule 8 must not see them.
    #[test]
    fn test_gemini_safety_stop_is_a_safety_filter() {
        for reason in [
            "SAFETY",
            "RECITATION",
            "BLOCKLIST",
            "PROHIBITED_CONTENT",
            "SPII",
            "IMAGE_SAFETY",
            "IMAGE_PROHIBITED_CONTENT",
            "IMAGE_RECITATION",
            "ESCALATION",
            "PUP_LIMITED_DISABLED",
        ] {
            let detector = InterruptionDetector::default();
            let mut call = make_base_call();
            call.metadata
                .insert("is_sse".to_string(), "true".to_string());
            call.duration_ns = 2_000_000_000;
            call.response.messages = vec![OutputMessage {
                role: "assistant".to_string(),
                parts: vec![],
                name: None,
                finish_reason: Some(reason.to_string()),
            }];
            let events = detector.detect(&call);
            assert!(
                events
                    .iter()
                    .any(|e| e.interruption_type == InterruptionType::SafetyFilter),
                "{reason} is a safety stop and must report SafetyFilter, got {events:?}"
            );
            assert!(
                events
                    .iter()
                    .all(|e| e.interruption_type != InterruptionType::SseTruncated),
                "{reason} arrives on a complete stream and must not report \
                 SseTruncated, got {events:?}"
            );
        }
    }

    /// GLM (Zhipu) rides the OpenAI-compatible protocol and reports a content
    /// moderation stop as finish_reason `sensitive`. It matched no list, so an
    /// SSE 200 stream fell through to rule 8 and reported `sse_truncated`
    /// (high) — the exact mislabel the Gemini safety family was fixed for.
    /// The stop is the provider's safety policy, not the transport: rule 6
    /// owns it, and the detail keeps the provider's own spelling.
    #[test]
    fn test_glm_sensitive_stop_is_a_safety_filter() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("sensitive".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::SafetyFilter),
            "a GLM sensitive stop must report SafetyFilter, got {events:?}"
        );
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::SseTruncated),
            "the stream completed; moderation withheld the answer, got {events:?}"
        );
    }

    /// The safety stop is a property of the last choice, like every other
    /// finish-reason rule: an earlier choice that was blocked does not make a
    /// response whose final choice finished normally a safety filter.
    #[test]
    fn test_safety_stop_follows_the_last_choice() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.messages = vec![
            OutputMessage {
                role: "assistant".to_string(),
                parts: vec![],
                name: None,
                finish_reason: Some("SAFETY".to_string()),
            },
            OutputMessage {
                role: "assistant".to_string(),
                parts: vec![],
                name: None,
                finish_reason: Some("STOP".to_string()),
            },
        ];
        assert!(
            detector.detect(&call).is_empty(),
            "a normal last choice must not inherit the first choice's safety stop"
        );
    }

    /// Gemini's invalid tool-call and response finish reasons are protocol
    /// failures, not truncated streams. Rule 6.5 retains the original reason.
    #[test]
    fn test_gemini_invalid_completion_is_a_state_machine_error() {
        let detector = InterruptionDetector::default();
        for reason in [
            "MALFORMED_FUNCTION_CALL",
            "UNEXPECTED_TOOL_CALL",
            "MISSING_THOUGHT_SIGNATURE",
            "MALFORMED_RESPONSE",
            "TOO_MANY_TOOL_CALLS",
        ] {
            let mut call = make_base_call();
            call.metadata
                .insert("is_sse".to_string(), "true".to_string());
            call.duration_ns = 2_000_000_000;
            call.response.messages = vec![OutputMessage {
                role: "assistant".to_string(),
                parts: vec![],
                name: None,
                finish_reason: Some(reason.to_string()),
            }];
            let events = detector.detect(&call);
            assert!(
                events
                    .iter()
                    .any(|e| e.interruption_type == InterruptionType::StateMachineError),
                "{reason} is a protocol error, got {events:?}"
            );
            assert!(
                events
                    .iter()
                    .all(|e| e.interruption_type != InterruptionType::SseTruncated),
                "{reason} is a complete provider response, got {events:?}"
            );
        }
    }

    /// DeepSeek ends an otherwise successful 200 SSE stream with the finish
    /// reason `insufficient_system_resource` — its documented value for a
    /// server under pressure (insufficient system resources). The reason
    /// matched no list: not a normal finish, not a token limit, not a safety
    /// stop, so rule 8 answered `sse_truncated` (high) and blamed the
    /// transport for a stop the provider had chosen deliberately, while the
    /// same reason on a non-streamed response produced no event at all.
    /// Server pressure is what rule 4 already owns for the `overloaded`
    /// wordings, so the finish reason is read there, keyed case-insensitively
    /// like the other finish-reason arms.
    #[test]
    fn test_deepseek_resource_stop_is_service_pressure() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("insufficient_system_resource".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::ServiceUnavailable),
            "a server-pressure stop is service unavailability, got {events:?}"
        );
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::SseTruncated),
            "the provider ended the stream deliberately; it was not cut, got {events:?}"
        );

        // The same stop on a non-streamed response must not be dropped: the
        // pressure is a property of the finish reason, not of the transport.
        let mut call = make_base_call();
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("insufficient_system_resource".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::ServiceUnavailable),
            "a non-SSE response reports the same pressure stop, got {events:?}"
        );
    }

    /// Gemini's `OTHER` and `LANGUAGE` are generation stops of their own: the
    /// provider finished the turn and declined to say more (`OTHER`), or the
    /// requested language is unsupported (`LANGUAGE`). Neither is a token cap
    /// and neither says the stream was cut, so rule 8 reported `sse_truncated`
    /// (high) on a stream that had ended. They are terminal stops without a
    /// more specific rule, the same way the whitelist already treats
    /// `stop_sequence`. The enum's own placeholder
    /// (`FINISH_REASON_UNSPECIFIED`, reported when a gateway omits the reason)
    /// belongs in that class too: "the provider gave no reason" is not
    /// evidence of truncation.
    #[test]
    fn test_gemini_unspecific_stop_is_not_truncation() {
        for reason in ["OTHER", "LANGUAGE", "FINISH_REASON_UNSPECIFIED"] {
            let detector = InterruptionDetector::default();
            let mut call = make_base_call();
            call.metadata
                .insert("is_sse".to_string(), "true".to_string());
            call.duration_ns = 2_000_000_000;
            call.response.messages = vec![OutputMessage {
                role: "assistant".to_string(),
                parts: vec![],
                name: None,
                finish_reason: Some(reason.to_string()),
            }];
            let events = detector.detect(&call);
            assert!(
                events
                    .iter()
                    .all(|e| e.interruption_type != InterruptionType::SseTruncated),
                "{reason} is a terminal stop, not a cut stream, got {events:?}"
            );
        }
    }

    /// Gemini's enum also names two image-generation stops that are neither a
    /// safety decision nor a transport cut. `IMAGE_OTHER` is the image
    /// counterpart of the already-whitelisted `OTHER`, and `NO_IMAGE` says the
    /// request asked for a picture and got none back on a response that
    /// arrived whole. Both were in none of the lists, so they fell through to
    /// rule 8 and were reported as a truncated stream (High).
    #[test]
    fn test_gemini_image_terminal_stops_are_not_truncation() {
        for reason in ["IMAGE_OTHER", "NO_IMAGE"] {
            let detector = InterruptionDetector::default();
            let mut call = make_base_call();
            call.metadata
                .insert("is_sse".to_string(), "true".to_string());
            call.duration_ns = 2_000_000_000;
            call.response.messages = vec![OutputMessage {
                role: "assistant".to_string(),
                parts: vec![],
                name: None,
                finish_reason: Some(reason.to_string()),
            }];
            let events = detector.detect(&call);
            assert!(
                events
                    .iter()
                    .all(|e| e.interruption_type != InterruptionType::SseTruncated),
                "{reason} is a terminal stop, not a cut stream, got {events:?}"
            );
        }
    }

    /// The builder records `incomplete` on every output message when the
    /// capture was abandoned mid-turn — the call stopped being observed before
    /// the provider finished (process exited, buffer evicted, budget exceeded)
    /// — and `abandon_reason` says which. The stream really was cut, so
    /// `sse_truncated` is the right verdict, but it has to fire from the
    /// metadata rather than from the finish-reason lists: the word is not a
    /// provider stop reason, so a fix that whitelists it would suppress the
    /// one report that is correct. This pins the two together.
    #[test]
    fn test_incomplete_capture_still_reports_truncation() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.metadata
            .insert("incomplete".to_string(), "true".to_string());
        call.metadata
            .insert("abandon_reason".to_string(), "evicted".to_string());
        call.duration_ns = 2_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("incomplete".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::SseTruncated),
            "an abandoned capture is a cut stream and must stay flagged, got {events:?}"
        );
    }

    /// The detail keeps the provider's own spelling: a dashboard reader has to
    /// tell `SAFETY` from `RECITATION`, and rule 6 used to hard-code the
    /// OpenAI word for every provider.
    #[test]
    fn test_safety_filter_detail_keeps_the_reported_reason() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("RECITATION".to_string()),
        }];
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        let detail: serde_json::Value = serde_json::from_str(
            events[0]
                .detail
                .as_deref()
                .expect("the event carries a detail payload"),
        )
        .expect("the detail payload is JSON");
        assert_eq!(
            detail["finish_reason"], "RECITATION",
            "the detail must keep the provider's finish reason, got {detail}"
        );
    }

    /// The same stop reason on a call that did not stream reaches the same
    /// classification, and in particular never reads as a truncated stream.
    #[test]
    fn test_context_window_exceeded_is_not_stream_truncation() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.duration_ns = 5_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("model_context_window_exceeded".to_string()),
        }];
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ContextOverflow
        );
    }

    #[test]
    fn test_detect_token_limit() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.max_tokens = Some(4096);
        call.token_usage = Some(TokenUsage {
            input_tokens: 1000,
            output_tokens: 3900, // 3900/4096 = 0.952 >= 0.95
            total_tokens: 4900,
            cache_creation_input_tokens: None,
            cache_read_input_tokens: None,
        });
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("length".to_string()),
        }];
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::TokenLimit);
    }

    #[test]
    fn test_detect_token_limit_for_anthropic_spelling() {
        // Anthropic reports the same cap with `stop_reason: "max_tokens"`.
        // Rule 8 intentionally excludes token-limit stops, so with rule 9
        // matching only `length` the call produced no interruption at all.
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.max_tokens = Some(4096);
        call.token_usage = Some(TokenUsage {
            input_tokens: 1000,
            output_tokens: 3900, // 3900/4096 = 0.952 >= 0.95
            total_tokens: 4900,
            cache_creation_input_tokens: None,
            cache_read_input_tokens: None,
        });
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("max_tokens".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::TokenLimit),
            "an Anthropic max_tokens stop must report TokenLimit"
        );
    }

    #[test]
    fn test_no_token_limit_below_ratio() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.max_tokens = Some(4096);
        call.token_usage = Some(TokenUsage {
            input_tokens: 1000,
            output_tokens: 2000, // 2000/4096 = 0.488 < 0.95
            total_tokens: 3000,
            cache_creation_input_tokens: None,
            cache_read_input_tokens: None,
        });
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("length".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(events.is_empty());
    }

    #[test]
    fn test_detect_context_overflow_via_finish_reason() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.max_tokens = Some(4096);
        call.token_usage = Some(TokenUsage {
            input_tokens: 20000, // >> 4096 * 4 = 16384
            output_tokens: 100,
            total_tokens: 20100,
            cache_creation_input_tokens: None,
            cache_read_input_tokens: None,
        });
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("length".to_string()),
        }];
        let events = detector.detect(&call);
        // Should have context_overflow (from rule 5)
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::ContextOverflow)
        );
    }

    #[test]
    fn test_finish_reason_overflow_check_does_not_wrap_on_large_max_tokens() {
        // max_tokens is a u32 parsed straight from the request body. Multiplying
        // it by 4 in u32 wraps: 1_500_000_000 * 4 == 1_705_032_704, which is
        // larger than the tiny input below, so the wrap fabricates a
        // ContextOverflow for a request whose input is nowhere near the cap.
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.max_tokens = Some(1_500_000_000);
        call.token_usage = Some(TokenUsage {
            input_tokens: 100,
            output_tokens: 10,
            total_tokens: 110,
            cache_creation_input_tokens: None,
            cache_read_input_tokens: None,
        });
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("length".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            !events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::ContextOverflow),
            "input 100 is far below the 6e9-token cap; the wrap must not flag overflow"
        );
    }

    #[test]
    fn test_context_overflow_supersedes_llm_error() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "400".to_string());
        call.error = Some("context_length_exceeded: max 128000 tokens".to_string());
        let events = detector.detect(&call);
        // Should be context_overflow, NOT llm_error
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ContextOverflow
        );
    }

    #[test]
    fn test_event_metadata_fields() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "500".to_string());
        call.metadata
            .insert("session_id".to_string(), "sess-abc".to_string());
        call.metadata
            .insert("response_id".to_string(), "trace-xyz".to_string());
        call.metadata
            .insert("conversation_id".to_string(), "conv-123".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].session_id, Some("sess-abc".to_string()));
        assert_eq!(events[0].trace_id, Some("trace-xyz".to_string()));
        assert_eq!(events[0].conversation_id, Some("conv-123".to_string()));
        assert_eq!(events[0].call_id, Some("call-001".to_string()));
        assert_eq!(events[0].pid, Some(1234));
        assert_eq!(events[0].agent_name, Some("TestAgent".to_string()));
    }

    #[test]
    fn test_custom_config() {
        let config = DetectorConfig {
            token_limit_ratio: 0.8,
            sse_min_duration_ns: 500_000_000,
            slow_response_ns_threshold: 120_000_000_000,
        };
        let detector = InterruptionDetector::new(config);
        let mut call = make_base_call();
        call.request.max_tokens = Some(100);
        call.token_usage = Some(TokenUsage {
            input_tokens: 10,
            output_tokens: 85, // 85/100 = 0.85 >= 0.8 (custom ratio)
            total_tokens: 95,
            cache_creation_input_tokens: None,
            cache_read_input_tokens: None,
        });
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("length".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::TokenLimit)
        );
    }

    // ── 新增类型的测试 ──────────────────────────────────────────────────────

    #[test]
    fn test_detect_auth_error_401() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "401".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::AuthError);
    }

    #[test]
    fn test_detect_auth_error_403() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "403".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::AuthError);
    }

    #[test]
    fn test_detect_auth_error_invalid_api_key() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.error = Some("invalid_api_key".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::AuthError);
    }

    #[test]
    fn test_detect_rate_limit_429() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "429".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::RateLimit);
    }

    #[test]
    fn test_detect_rate_limit_error_keyword() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.error = Some("rate_limit_exceeded".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::RateLimit);
    }

    #[test]
    fn test_detect_network_timeout_504() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "504".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::NetworkTimeout
        );
    }

    #[test]
    fn test_detect_network_timeout_error_keyword() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.error = Some("request timeout".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::NetworkTimeout
        );
    }

    #[test]
    fn test_ignores_timeout_text_in_successful_response_body() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.raw_body = Some(
            r#"{"content":"Run journalctl -u app | grep -i \"timeout\" to inspect timeout logs."}"#
                .to_string(),
        );
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);

        assert!(events.is_empty());
    }

    #[test]
    fn test_ignores_auth_text_in_successful_response_body() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.raw_body = Some(
            r#"{"content":"Use rejectUnauthorized:false only for local TLS smoke tests."}"#
                .to_string(),
        );
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);

        assert!(events.is_empty());
    }

    #[test]
    fn test_ignores_rate_limit_text_in_successful_response_body() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.raw_body = Some(
            r#"{"content":"Document rate limit and too many requests troubleshooting steps."}"#
                .to_string(),
        );
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);

        assert!(events.is_empty());
    }

    #[test]
    fn test_ignores_service_unavailable_text_in_successful_response_body() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.raw_body = Some(
            r#"{"content":"Explain service_unavailable and overloaded model symptoms."}"#
                .to_string(),
        );
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);

        assert!(events.is_empty());
    }

    #[test]
    fn test_ignores_context_overflow_text_in_successful_response_body() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.raw_body = Some(
            r#"{"content":"Compare context window, input is too long, and prompt is too long errors."}"#
                .to_string(),
        );
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);

        assert!(events.is_empty());
    }

    #[test]
    fn test_detects_anthropic_sse_error_event_in_200_stream() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 500_000_000;
        call.response.raw_body = Some(
            "event: error\n\
             data: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n\n"
                .to_string(),
        );

        let events = detector.detect(&call);

        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ServiceUnavailable
        );
    }

    #[test]
    fn test_detects_structured_sse_error_object_in_200_stream() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 100_000_000;
        call.response.raw_body =
            Some(r#"data: {"error":{"message":"upstream failed before completion"}}"#.to_string());

        let events = detector.detect(&call);

        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::LlmError);
    }

    #[test]
    fn test_detects_structured_json_error_in_non_sse_200_response() {
        let detector = InterruptionDetector::default();

        let mut rate_limit = make_base_call();
        rate_limit.duration_ns = 100_000_000;
        rate_limit.response.raw_body = Some(
            r#"{"error":{"type":"rate_limit_error","message":"Rate limit exceeded"}}"#.to_string(),
        );
        let events = detector.detect(&rate_limit);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::RateLimit);

        let mut generic = make_base_call();
        generic.duration_ns = 100_000_000;
        generic.response.raw_body =
            Some(r#"{"error":{"message":"upstream failed before completion"}}"#.to_string());
        let events = detector.detect(&generic);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::LlmError);

        // Normal non-SSE 200 completion with explicit `"error": null` must stay clean.
        let mut ok_null_error = make_base_call();
        ok_null_error.duration_ns = 100_000_000;
        ok_null_error.response.raw_body =
            Some(r#"{"id":"resp_1","error":null,"output":[]}"#.to_string());
        ok_null_error.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];
        assert!(detector.detect(&ok_null_error).is_empty());
    }

    /// The SSE grammar joins an event's `data:` lines with a newline, so a
    /// pretty-printed or wrapped payload arrives split and no single line
    /// parses. Reading the lines one by one lost the error the provider
    /// streamed: the call was recorded as an ordinary success.
    #[test]
    fn test_detects_a_sse_error_split_over_data_lines() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 100_000_000;
        call.response.raw_body = Some(
            "event: error\n\
             data: {\n\
             data:   \"error\": {\n\
             data:     \"message\": \"upstream failed before completion\",\n\
             data:     \"type\": \"server_error\"\n\
             data:   }\n\
             data: }\n\n"
                .to_string(),
        );

        let events = detector.detect(&call);

        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::LlmError);
    }

    /// An event may also carry `id:` and `retry:` fields and comment lines
    /// (`:` first), none of which are data. Folding them into the payload
    /// broke the split error object again, so the call read as a success.
    #[test]
    fn test_detects_a_split_sse_error_among_non_data_lines() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 100_000_000;
        call.response.raw_body = Some(
            ": keep-alive\n\
             event: error\n\
             id: 7\n\
             retry: 3000\n\
             data: {\n\
             data:   \"error\": {\n\
             data:     \"message\": \"upstream failed before completion\",\n\
             data:     \"type\": \"server_error\"\n\
             data:   }\n\
             data: }\n\n"
                .to_string(),
        );

        let events = detector.detect(&call);

        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::LlmError);
    }

    #[test]
    fn test_detects_sse_error_with_numeric_code_status_and_null_top_level_error() {
        let detector = InterruptionDetector::default();

        // Gemini-style error object with numeric HTTP/gRPC code + status string and no `message`.
        let mut gemini_call = make_base_call();
        gemini_call
            .metadata
            .insert("is_sse".to_string(), "true".to_string());
        gemini_call.duration_ns = 100_000_000;
        gemini_call.response.raw_body = Some(
            "data: {\"error\":{\"code\":429,\"status\":\"RESOURCE_EXHAUSTED\"}}\n\n".to_string(),
        );
        let gemini_events = detector.detect(&gemini_call);
        assert_eq!(gemini_events.len(), 1);
        assert_eq!(
            gemini_events[0].interruption_type,
            InterruptionType::ResourceExhaustion
        );

        // Numeric code alone still surfaces as an LLM error rather than disappearing.
        let mut numeric_call = make_base_call();
        numeric_call
            .metadata
            .insert("is_sse".to_string(), "true".to_string());
        numeric_call.duration_ns = 100_000_000;
        numeric_call.response.raw_body = Some("data: {\"error\":{\"code\":503}}\n\n".to_string());
        let numeric_events = detector.detect(&numeric_call);
        assert_eq!(numeric_events.len(), 1);
        assert_eq!(
            numeric_events[0].interruption_type,
            InterruptionType::LlmError
        );

        // Null top-level `"error": null` must not short-circuit nested `response.error`.
        let mut null_err_call = make_base_call();
        null_err_call
            .metadata
            .insert("is_sse".to_string(), "true".to_string());
        null_err_call.duration_ns = 100_000_000;
        null_err_call.response.raw_body = Some(
            "data: {\"type\":\"response.failed\",\"error\":null,\"response\":{\"error\":{\"code\":\"rate_limit_exceeded\",\"message\":\"Rate limit exceeded\"}}}\n\n"
                .to_string(),
        );
        let null_err_events = detector.detect(&null_err_call);
        assert_eq!(null_err_events.len(), 1);
        assert_eq!(
            null_err_events[0].interruption_type,
            InterruptionType::RateLimit
        );
    }

    #[test]
    fn test_detect_service_unavailable_503() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "503".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ServiceUnavailable
        );
    }

    #[test]
    fn test_detect_service_unavailable_error_keyword() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.error = Some("model is overloaded".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ServiceUnavailable
        );
    }

    #[test]
    fn test_detect_safety_filter() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("content_filter".to_string()),
        }];
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::SafetyFilter);
    }

    #[test]
    fn test_safety_filter_not_fired_on_normal_stop() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(events.is_empty());
    }

    #[test]
    fn test_sse_truncated_with_normal_finish_not_fired() {
        // SSE 流有正常终止标志（finish_reason=stop）不应被判为截断
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::SseTruncated)
        );
    }

    #[test]
    fn test_sse_truncated_with_tool_calls_finish_not_fired() {
        // SSE 流 finish_reason=tool_calls 是正常终止
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("tool_calls".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::SseTruncated)
        );
    }

    #[test]
    fn test_sse_tool_use_not_truncated() {
        // SSE + finish_reason="tool_use" → 不产生 SseTruncated
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("tool_use".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::SseTruncated),
            "tool_use should not trigger SseTruncated"
        );
    }

    #[test]
    fn test_sse_stop_sequence_not_truncated() {
        // SSE + finish_reason="stop_sequence" → 不产生 SseTruncated
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("stop_sequence".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::SseTruncated),
            "stop_sequence should not trigger SseTruncated"
        );
    }

    #[test]
    fn test_pause_turn_sse_not_reported_as_truncated() {
        // SSE + finish_reason="pause_turn"（Anthropic 长轮次暂停，流是完整的）
        // → 不产生 SseTruncated
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("pause_turn".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::SseTruncated),
            "pause_turn should not trigger SseTruncated"
        );
    }

    #[test]
    fn test_refusal_sse_not_reported_as_truncated() {
        // SSE + finish_reason="refusal"（Anthropic 安全分类器拒绝回答，官方文档
        // 说明它是正常的 200 完成）→ 流是完整的，不产生 SseTruncated
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("refusal".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::SseTruncated),
            "a refusal is a normal completion and must not trigger SseTruncated"
        );
    }

    #[test]
    fn test_function_call_sse_not_reported_as_truncated() {
        // SSE + finish_reason="function_call"（旧版 function-calling 协议：
        // 模型以发起一次函数调用正常结束回合，客户端执行后发起新请求，
        // "tool_calls" 的前身）→ 流是完整的，不产生 SseTruncated
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("function_call".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::SseTruncated),
            "a legacy function_call finish is a normal completion and must not trigger SseTruncated"
        );
    }

    #[test]
    fn test_sse_unknown_finish_reason_still_truncated() {
        // 守护 #1023 原行为：SSE + 非白名单 finish_reason（None 场景由
        // test_detect_sse_truncated 覆盖，这里覆盖 Some(未知值)）仍报 SseTruncated
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("some_unknown_reason".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::SseTruncated),
            "non-whitelisted finish_reason should still trigger SseTruncated"
        );
    }

    #[test]
    fn test_sse_length_not_truncated_but_token_limit_fires() {
        // SSE + finish_reason="length" → 不产生 SseTruncated
        // 但 rule 9 的 TokenLimit 逻辑仍正常触发
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        call.request.max_tokens = Some(4096);
        call.token_usage = Some(TokenUsage {
            input_tokens: 1000,
            output_tokens: 3900, // 3900/4096 = 0.952 >= 0.95
            total_tokens: 4900,
            cache_creation_input_tokens: None,
            cache_read_input_tokens: None,
        });
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("length".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .all(|e| e.interruption_type != InterruptionType::SseTruncated),
            "length should not trigger SseTruncated (handled by rule 9/10)"
        );
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::TokenLimit),
            "length should still trigger TokenLimit via rule 9"
        );
    }

    #[test]
    fn test_sse_none_finish_still_truncated() {
        // SSE + finish_reason=None + duration > sse_min_duration → 仍产生 SseTruncated
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("is_sse".to_string(), "true".to_string());
        call.duration_ns = 2_000_000_000;
        // response.messages is empty → finish_reason = None
        let events = detector.detect(&call);
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::SseTruncated),
            "None finish_reason with SSE should still trigger SseTruncated"
        );
    }

    #[test]
    fn test_auth_error_takes_priority_over_llm_error() {
        // 401 应被归类为 AuthError 而非 LlmError
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "401".to_string());
        call.error = Some("unauthorized".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::AuthError);
    }

    #[test]
    fn test_rate_limit_takes_priority_over_llm_error() {
        // 429 应被归类为 RateLimit 而非 LlmError
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "429".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::RateLimit);
    }

    #[test]
    fn test_response_body_bug_fix() {
        // 验证从 call.response.raw_body 读取响应体（非 metadata）
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "400".to_string());
        call.response.raw_body = Some("context_length_exceeded".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ContextOverflow
        );
    }

    #[test]
    fn test_disabled_detector_is_disabled() {
        let detector = InterruptionDetector::disabled();
        assert!(!detector.enabled);
    }

    // ── Rule 11: traced tool_result/tool_call_response ─────────────────────────

    #[test]
    fn test_detect_tool_failure_from_traced_tool_result() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![InputMessage {
            role: "user".to_string(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("toolu-read-missing".to_string()),
                response: serde_json::json!({
                    "status": "error",
                    "tool": "read",
                    "error": "ENOENT: no such file or directory, access '/tmp/missing'"
                }),
            }],
            name: None,
        }];

        let events = detector.detect(&call);

        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
        let detail: serde_json::Value =
            serde_json::from_str(events[0].detail.as_ref().unwrap()).unwrap();
        assert_eq!(detail["tool_use_id"], "toolu-read-missing");
        assert_eq!(detail["source"], "tool_call_response");
    }

    #[test]
    fn test_detect_unauthorized_action_from_traced_tool_result() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![InputMessage {
            role: "user".to_string(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("toolu-denied".to_string()),
                response: serde_json::json!({
                    "type": "tool_result",
                    "is_error": true,
                    "content": "Permission denied: cannot write to /etc"
                }),
            }],
            name: None,
        }];

        let events = detector.detect(&call);

        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::UnauthorizedAction
        );
    }

    /// A failure that has already been answered stays in the replayed request
    /// history. Scanning the whole history re-reported it for every later
    /// call, stamping those calls with a `tool_failure` they did not have.
    #[test]
    fn test_historical_tool_failure_is_not_reported_for_a_later_call() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![
            InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::Text {
                    content: "inspect the file".to_string(),
                }],
                name: None,
            },
            InputMessage {
                role: "assistant".to_string(),
                parts: vec![MessagePart::ToolCall {
                    id: Some("call_old".to_string()),
                    name: "read".to_string(),
                    arguments: None,
                }],
                name: None,
            },
            InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("call_old".to_string()),
                    response: serde_json::json!({
                        "is_error": true,
                        "content": "ENOENT: no such file or directory"
                    }),
                }],
                name: None,
            },
            InputMessage {
                role: "assistant".to_string(),
                parts: vec![MessagePart::ToolCall {
                    id: Some("call_new".to_string()),
                    name: "read".to_string(),
                    arguments: None,
                }],
                name: None,
            },
            InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("call_new".to_string()),
                    response: serde_json::json!({
                        "is_error": false,
                        "content": "ok"
                    }),
                }],
                name: None,
            },
        ];

        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "the file is missing".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);
        assert!(
            events.is_empty(),
            "the answered failure must not follow the call: {events:?}"
        );
    }

    /// Parallel results arrive as one trailing message; a failure in any of
    /// them still belongs to the call being answered.
    #[test]
    fn test_trailing_parallel_tool_failure_is_still_reported() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![InputMessage {
            role: "user".to_string(),
            parts: vec![
                MessagePart::ToolCallResponse {
                    id: Some("call_a".to_string()),
                    response: serde_json::json!({"is_error": true, "content": "ENOENT"}),
                },
                MessagePart::ToolCallResponse {
                    id: Some("call_b".to_string()),
                    response: serde_json::json!({"is_error": false, "content": "ok"}),
                },
            ],
            name: None,
        }];

        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
        let detail: serde_json::Value =
            serde_json::from_str(events[0].detail.as_ref().unwrap()).unwrap();
        assert_eq!(detail["tool_use_id"], "call_a");
    }

    #[test]
    fn test_successful_tool_result_is_not_a_failure() {
        // A result that declares success keeps its content, and command
        // output legitimately mentions an exit code.
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![InputMessage {
            role: "user".to_string(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("toolu-bash".to_string()),
                response: serde_json::json!({
                    "type": "tool_result",
                    "is_error": false,
                    "content": "command finished with exit code 0"
                }),
            }],
            name: None,
        }];
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "done".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);
        assert!(events.is_empty(), "unexpected events: {events:?}");

        // The failure flag still wins over the same content.
        call.request.messages[0].parts = vec![MessagePart::ToolCallResponse {
            id: Some("toolu-bash".to_string()),
            response: serde_json::json!({
                "type": "tool_result",
                "is_error": true,
                "content": "command finished with exit code 1"
            }),
        }];
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
    }

    #[test]
    fn a_json_string_tool_result_that_reports_success_is_not_a_failure() {
        // A tool result can ride as a JSON-encoded string: the Responses API
        // copies `function_call_output.output` through unchanged, and an MCP
        // result is often serialized as `{"content":…,"isError":false}` text.
        // The explicit success flag has to settle the question for that shape
        // too; scanning the encoded text afterwards turns ordinary output that
        // mentions a missing path into a ToolFailure.
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![InputMessage {
            role: "user".to_string(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("toolu-mcp".to_string()),
                response: serde_json::json!(
                    r#"{"content":[{"type":"text","text":"grep: no such file or directory"}],"isError":false}"#
                ),
            }],
            name: None,
        }];
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "noted".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);
        assert!(
            events.is_empty(),
            "a successful JSON tool result is not a failure: {events:?}"
        );

        // The same payload with the failure flag still reports the failure.
        call.request.messages[0].parts = vec![MessagePart::ToolCallResponse {
            id: Some("toolu-mcp".to_string()),
            response: serde_json::json!(
                r#"{"content":[{"type":"text","text":"grep: no such file or directory"}],"isError":true}"#
            ),
        }];
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
    }

    #[test]
    fn an_unflagged_exit_code_zero_output_is_not_a_tool_failure() {
        // Anthropic's `is_error` is optional (it defaults to false) and a
        // tool_result may carry its output as a plain string, so a successful
        // command's result reaches the detector with neither an explicit flag
        // nor an object shape: just `Value::String("... exit code 0")`. The
        // bare `exit code` substring flagged exactly that success spelling.
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![InputMessage {
            role: "user".to_string(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("toolu-tests".to_string()),
                response: serde_json::json!("npm test\n\n60 passing (exit code 0)"),
            }],
            name: None,
        }];
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "all green".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(
            events.is_empty(),
            "a successful command's exit code 0 output is not a failure: {events:?}"
        );

        // The same shape nested under `content` (a tool_result whose payload
        // was wrapped as an object but still reports no explicit outcome)
        // must stay clean too.
        call.request.messages[0].parts = vec![MessagePart::ToolCallResponse {
            id: Some("toolu-tests".to_string()),
            response: serde_json::json!({"content": "make check\n(exit code 0)"}),
        }];
        let events = detector.detect(&call);
        assert!(
            events.is_empty(),
            "an object-wrapped exit code 0 output is not a failure: {events:?}"
        );
    }

    #[test]
    fn a_nonzero_exit_code_still_signals_tool_failure() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![InputMessage {
            role: "user".to_string(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("toolu-build".to_string()),
                response: serde_json::json!("make build\nexit code 2"),
            }],
            name: None,
        }];
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "checking".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);

        // 127 (command not found by exit status) and a trailing success
        // mention after an earlier failure both keep the signal: only the
        // zero status itself is the success spelling.
        for payload in [
            "sh -c missing-tool\nexit code 127",
            "first run\nexit code 1\nrerun\nexit code 0",
        ] {
            call.request.messages[0].parts = vec![MessagePart::ToolCallResponse {
                id: Some("toolu-build".to_string()),
                response: serde_json::json!(payload),
            }];
            let events = detector.detect(&call);
            assert_eq!(
                events.len(),
                1,
                "a non-zero exit status must keep the failure signal: {payload}"
            );
            assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
        }
    }

    /// A JVM tool that crashes with its exception as the payload's first line
    /// is this call's own failure, and both sibling readers of the same stored
    /// payload grade it that way: the grounding classifier reads a payload
    /// that *opens* with one of the class names (`outcome::EXCEPTION_MARKERS`)
    /// as R4 at High confidence, and the grader's `text_has_error_signal` now
    /// reads the same anchor. This scan knew a Python traceback but none of
    /// those class names, so one record was a certain failure in the
    /// classifier and a clean tool result here: no ToolFailure was recorded
    /// for the call that crashed.
    ///
    /// The class name counts only where it opens the payload, the anchor the
    /// other two readers apply: an exception the tool merely quotes deeper in
    /// its output describes something else.
    #[test]
    fn an_exception_that_opens_the_payload_is_a_tool_failure() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "running the query".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        for payload in [
            "java.lang.NullPointerException: Cannot invoke \"java.util.List.size()\" because \"rows\" is null",
            "NullPointerException: rows is null",
            "SQLException: no suitable driver found",
            "  java.lang.IllegalStateException: closed",
        ] {
            call.request.messages = vec![InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("toolu-jvm".to_string()),
                    response: serde_json::json!(payload),
                }],
                name: None,
            }];
            let events = detector.detect(&call);
            assert_eq!(
                events.len(),
                1,
                "an exception that opens the payload is a tool failure: {payload}"
            );
            assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
        }

        // Quoted deeper in the output it belongs to something the tool merely
        // reported, so it stays clean.
        call.request.messages = vec![InputMessage {
            role: "user".to_string(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("toolu-jvm".to_string()),
                response: serde_json::json!(
                    "result ok; tool method invocation failed, java.lang.NullPointerException at Foo.bar"
                ),
            }],
            name: None,
        }];
        let events = detector.detect(&call);
        assert!(
            events.is_empty(),
            "an exception quoted inside the payload is not a failure: {events:?}"
        );
    }

    /// The exit-status and HTTP-status-line signals the grader and the
    /// grounding classifier read are read here too, so one stored payload
    /// cannot be a `tool_failure` finding in one reader and a clean result
    /// here. Before this scan learned them, a failed fetch that printed
    /// `HTTP/1.1 500` and a command that reported `(Command exited with code
    /// 2)` scored `tool_use` 0.45 in the grader while the detector recorded no
    /// interruption for the same bytes.
    ///
    /// The `EPERM` prose spelling is absent here on purpose: the
    /// unauthorized-action scan already reads it and classifies such a refusal
    /// as `UnauthorizedAction`, which this scan must not override.
    #[test]
    fn the_sibling_failure_spellings_are_read_here_too() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "running the command".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        for payload in [
            "make check\n(Command exited with code 2)",
            "make: *** aborted\nexit status 1",
            "curl -i https://example.test/x\nHTTP/1.1 500 Internal Server Error",
            "HTTP 502",
        ] {
            call.request.messages = vec![InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("toolu-sibling".to_string()),
                    response: serde_json::json!(payload),
                }],
                name: None,
            }];
            let events = detector.detect(&call);
            assert_eq!(
                events.len(),
                1,
                "a failure spelling the siblings read must be a ToolFailure: {payload}"
            );
            assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
        }

        // The success spellings of the same shapes stay clean, and so does a
        // code merely mentioned inside a line rather than opening it.
        for payload in [
            "make check\n(Command exited with code 0)",
            "done\nexit status 0",
            "HTTP/1.1 200 OK",
            "retried after HTTP/1.1 503; final attempt HTTP/1.1 200 OK",
        ] {
            call.request.messages[0].parts = vec![MessagePart::ToolCallResponse {
                id: Some("toolu-sibling".to_string()),
                response: serde_json::json!(payload),
            }];
            let events = detector.detect(&call);
            assert!(
                events.is_empty(),
                "a success spelling is not a failure: {payload}: {events:?}"
            );
        }
    }

    /// A payload that merely quotes the exit-status wording — a file the agent
    /// read, a log line, a comment — describes something else, not this
    /// call's status. The grader's scan and the grounding classifier anchor
    /// the marker to a line that reports it (`outcome::reported_exit_code`),
    /// while this scan matched the wording anywhere: a successful `Read` of a
    /// file carrying `exit code 1` in a sentence recorded a ToolFailure here
    /// for the same bytes the classifier judged a clean result.
    #[test]
    fn a_quoted_exit_status_is_not_a_tool_failure() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "read the build notes".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        for payload in [
            "# build notes\nrun with exit code 1 to reproduce",
            "// Exit code 255 is returned when ssh fails.\nfn main() {}",
            "notes: the previous run exited with code 2, then recovered",
        ] {
            call.request.messages = vec![InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("toolu-quoted".to_string()),
                    response: serde_json::json!(payload),
                }],
                name: None,
            }];
            let events = detector.detect(&call);
            assert!(
                events.is_empty(),
                "a quoted exit status is not this call's failure: {payload}: {events:?}"
            );
        }

        // The reported forms keep firing, with the wrapper and separators a
        // live capture uses.
        for payload in [
            "make check\nexit code 1",
            "make check\n(Command exited with code 2)",
            "build stopped\nExit status: 101",
        ] {
            call.request.messages[0].parts = vec![MessagePart::ToolCallResponse {
                id: Some("toolu-quoted".to_string()),
                response: serde_json::json!(payload),
            }];
            let events = detector.detect(&call);
            assert_eq!(
                events.len(),
                1,
                "a reported exit status is a ToolFailure: {payload}"
            );
            assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
        }
    }

    /// A tool that reports its own failure with the `error:` prefix the
    /// language runtimes print (`error: could not compile`, `Error: ...`) is a
    /// `ToolFailure` for the detector. The grader's twin scan
    /// (`text_has_error_signal`) and the grounding classifier's
    /// `WEAK_ERROR_TOKENS` both read that spelling; this scan did not, so the
    /// same stored payload got a `tool_failure` finding from the grader and
    /// scored `tool_use` 0.45 while no ToolFailure interruption was recorded.
    #[test]
    fn an_error_prefixed_tool_output_signals_a_tool_failure() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![InputMessage {
            role: "user".to_string(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("toolu-cargo".to_string()),
                response: serde_json::json!(
                    "cargo build --offline\nerror: could not compile `agentsight`"
                ),
            }],
            name: None,
        }];
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "checking the build".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);
        assert_eq!(events.len(), 1, "unexpected events: {events:?}");
        assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);

        // The same spelling at the start of the payload, and the capitalised
        // `Error:` the runtimes also print, must read the same way.
        for payload in [
            "error: unknown argument '--frobnicate'",
            "Error: connect ECONNREFUSED 127.0.0.1:6443",
        ] {
            call.request.messages[0].parts = vec![MessagePart::ToolCallResponse {
                id: Some("toolu-cargo".to_string()),
                response: serde_json::json!(payload),
            }];
            let events = detector.detect(&call);
            assert_eq!(
                events.len(),
                1,
                "unexpected events for {payload}: {events:?}"
            );
            assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
        }
    }

    /// The `error:` arm must not turn a passing run's own summary into a
    /// failure: it reports how many checks failed, which is not an outcome of
    /// this call.
    #[test]
    fn a_passing_run_summary_is_not_a_tool_failure() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "noted".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        for payload in [
            "test result: ok. 30 passed; 0 failed",
            "60 passing, 2 pending",
        ] {
            call.request.messages = vec![InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("toolu-notes".to_string()),
                    response: serde_json::json!(payload),
                }],
                name: None,
            }];
            let events = detector.detect(&call);
            assert!(
                events.is_empty(),
                "ordinary output is not a tool failure ({payload}): {events:?}"
            );
        }
    }

    // ── Rule 11: EmptyResponse ─────────────────────────────────────────────────

    #[test]
    fn test_detect_empty_response() {
        // HTTP 200, no messages, no error → EmptyResponse
        let detector = InterruptionDetector::default();
        let call = make_base_call();
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::EmptyResponse);
    }

    #[test]
    fn test_no_empty_response_when_messages_present() {
        // HTTP 200 with output messages → no EmptyResponse
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "ok".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(events.is_empty());
    }

    #[test]
    fn test_no_empty_response_when_error_present() {
        // HTTP 200 but with error field → LlmError, not EmptyResponse
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.error = Some("some_error".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::LlmError);
    }

    #[test]
    fn test_no_empty_response_when_http_error() {
        // HTTP >= 400, no messages → LlmError, not EmptyResponse
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "500".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::LlmError);
    }

    // ── detect_tool_use ────────────────────────────────────────────────────────

    fn make_base_tool_use() -> ToolUse {
        ToolUse {
            tool_use_id: "tu-001".to_string(),
            timestamp_ns: 1_000_000_000,
            tool_name: "bash".to_string(),
            arguments: serde_json::json!({"cmd": "ls"}),
            result: None,
            duration_ns: Some(500_000_000),
            success: true,
            error: None,
            parent_llm_call_id: Some("call-001".to_string()),
            pid: 1234,
        }
    }

    #[test]
    fn test_detect_tool_use_failure() {
        let detector = InterruptionDetector::default();
        let mut tool = make_base_tool_use();
        tool.success = false;
        tool.error = Some("command exited with code 1".to_string());

        let events = detector.detect_tool_use(
            &tool,
            Some("sess-1".to_string()),
            Some("conv-1".to_string()),
        );
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
        assert_eq!(events[0].session_id, Some("sess-1".to_string()));
        assert_eq!(events[0].conversation_id, Some("conv-1".to_string()));
        assert_eq!(events[0].pid, Some(1234));
        // Verify detail contains tool info
        let detail: serde_json::Value =
            serde_json::from_str(events[0].detail.as_ref().unwrap()).unwrap();
        assert_eq!(detail["tool_name"], "bash");
        assert_eq!(detail["error"], "command exited with code 1");
    }

    #[test]
    fn test_detect_tool_use_success_no_event() {
        let detector = InterruptionDetector::default();
        let tool = make_base_tool_use();
        let events = detector.detect_tool_use(&tool, None, None);
        assert!(events.is_empty());
    }

    #[test]
    fn test_detect_tool_use_disabled_detector() {
        let detector = InterruptionDetector::disabled();
        let mut tool = make_base_tool_use();
        tool.success = false;
        tool.error = Some("error".to_string());
        let events = detector.detect_tool_use(&tool, None, None);
        assert!(events.is_empty());
    }

    #[test]
    fn test_detect_tool_use_failure_no_error_message() {
        // Tool failed but no error message — still produces event
        let detector = InterruptionDetector::default();
        let mut tool = make_base_tool_use();
        tool.success = false;
        tool.error = None;

        let events = detector.detect_tool_use(&tool, None, Some("conv-2".to_string()));
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
    }

    // ── Rule 5.5: ResourceExhaustion ─────────────────────────────────────────

    #[test]
    fn test_detect_resource_exhaustion_quota() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.error = Some("quota exceeded for this month".to_string());
        call.metadata
            .insert("status_code".to_string(), "402".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ResourceExhaustion
        );
    }

    #[test]
    fn test_detect_resource_exhaustion_billing() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.error = Some("billing limit reached".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ResourceExhaustion
        );
    }

    #[test]
    fn test_detect_resource_exhaustion_400() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "400".to_string());
        call.response.raw_body = Some("insufficient credits to complete this request".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ResourceExhaustion
        );
    }

    #[test]
    fn test_detect_insufficient_quota_at_429() {
        // OpenAI and Azure OpenAI report a hard quota exhaustion as HTTP 429
        // with `insufficient_quota`; that is a billing limit, not a per-minute
        // rate limit, and rule 2 used to classify it as one.
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "429".to_string());
        call.response.raw_body = Some(
            r#"{"error":{"message":"You exceeded your current quota, please check your plan and billing details.","type":"insufficient_quota","code":"insufficient_quota"}}"#
                .to_string(),
        );
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::ResourceExhaustion
        );
    }

    #[test]
    fn test_detect_plain_429_stays_a_rate_limit() {
        // A retryable per-minute limit that merely mentions quota must keep
        // its own type: only the hard exhaustion wording is reclassified.
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "429".to_string());
        call.response.raw_body = Some(
            r#"{"error":{"message":"Rate limit reached for gpt-4 in organization org-x on requests per min. Quota exceeded for quota metric 'requests'.","type":"rate_limit_exceeded"}}"#
                .to_string(),
        );
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::RateLimit);
    }

    // ── Rule 6.5: StateMachineError ─────────────────────────────────────────

    #[test]
    fn test_detect_state_machine_error_malformed() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.error = Some("malformed response from upstream".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::StateMachineError
        );
    }

    #[test]
    fn test_detect_state_machine_error_protocol() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.metadata
            .insert("status_code".to_string(), "500".to_string());
        call.error = Some("protocol error: unexpected response format".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::StateMachineError
        );
    }

    // ── Rule 12: SlowResponse ────────────────────────────────────────────────

    #[test]
    fn test_detect_slow_response() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.duration_ns = 150_000_000_000; // 150s > 120s threshold
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "ok".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::SlowResponse);
    }

    #[test]
    fn test_no_slow_response_below_threshold() {
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.duration_ns = 60_000_000_000; // 60s < 120s threshold
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "ok".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];
        let events = detector.detect(&call);
        assert!(events.is_empty());
    }

    #[test]
    fn test_no_slow_response_when_error_present() {
        // Error calls should be classified by error rules, not SlowResponse
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.duration_ns = 200_000_000_000;
        call.error = Some("some error".to_string());
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::LlmError);
    }

    #[test]
    fn test_detect_slow_response_custom_threshold() {
        let config = DetectorConfig {
            token_limit_ratio: 0.95,
            sse_min_duration_ns: 1_000_000_000,
            slow_response_ns_threshold: 30_000_000_000, // 30s
        };
        let detector = InterruptionDetector::new(config);
        let mut call = make_base_call();
        call.duration_ns = 45_000_000_000; // 45s > 30s custom threshold
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::SlowResponse);
    }

    // ── detect_tool_use: UnauthorizedAction ───────────────────────────────

    #[test]
    fn test_detect_unauthorized_action_permission_denied() {
        let detector = InterruptionDetector::default();
        let mut tool = make_base_tool_use();
        tool.success = false;
        tool.error = Some("Permission denied: cannot write to /etc".to_string());

        let events = detector.detect_tool_use(&tool, None, Some("conv-1".to_string()));
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::UnauthorizedAction
        );
    }

    #[test]
    fn test_detect_unauthorized_action_sandbox() {
        let detector = InterruptionDetector::default();
        let mut tool = make_base_tool_use();
        tool.success = false;
        tool.error = Some("sandbox violation: network access denied".to_string());

        let events = detector.detect_tool_use(&tool, None, None);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::UnauthorizedAction
        );
    }

    #[test]
    fn test_detect_unauthorized_action_eacces() {
        let detector = InterruptionDetector::default();
        let mut tool = make_base_tool_use();
        tool.success = false;
        tool.error = Some("EACCES: operation not permitted".to_string());

        let events = detector.detect_tool_use(&tool, None, None);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::UnauthorizedAction
        );
    }

    #[test]
    fn test_tool_failure_not_unauthorized_for_generic_error() {
        // Generic errors should remain ToolFailure, not UnauthorizedAction
        let detector = InterruptionDetector::default();
        let mut tool = make_base_tool_use();
        tool.success = false;
        tool.error = Some("command exited with code 1".to_string());

        let events = detector.detect_tool_use(&tool, None, None);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
    }
    #[test]
    fn multi_choice_uses_the_last_finish_reason() {
        // OpenAI's `n > 1` responses carry one message per choice and the
        // pipeline treats the last choice as decisive (call_builder's
        // turn-terminal probe does the same). Reading only the first choice
        // missed a cap on the last one and reported an earlier safety stop as
        // the outcome of a call that finished normally.
        let detector = InterruptionDetector::default();
        let mut capped = make_base_call();
        capped
            .metadata
            .insert("is_sse".to_string(), "true".to_string());
        capped.duration_ns = 2_000_000_000;
        capped.request.max_tokens = Some(4096);
        capped.token_usage = Some(TokenUsage {
            input_tokens: 100,
            output_tokens: 3900,
            total_tokens: 4000,
            cache_creation_input_tokens: None,
            cache_read_input_tokens: None,
        });
        capped.response.messages = vec![
            OutputMessage {
                role: "assistant".to_string(),
                parts: vec![],
                name: None,
                finish_reason: Some("stop".to_string()),
            },
            OutputMessage {
                role: "assistant".to_string(),
                parts: vec![],
                name: None,
                finish_reason: Some("length".to_string()),
            },
        ];
        let events = detector.detect(&capped);
        assert!(
            events
                .iter()
                .any(|e| e.interruption_type == InterruptionType::TokenLimit),
            "the capped last choice must raise TokenLimit"
        );

        let mut normal = make_base_call();
        normal.response.messages = vec![
            OutputMessage {
                role: "assistant".to_string(),
                parts: vec![],
                name: None,
                finish_reason: Some("content_filter".to_string()),
            },
            OutputMessage {
                role: "assistant".to_string(),
                parts: vec![],
                name: None,
                finish_reason: Some("stop".to_string()),
            },
        ];
        assert!(
            detector.detect(&normal).is_empty(),
            "a normal last choice must not inherit the first choice's safety stop"
        );
    }

    #[test]
    fn test_trailing_multi_message_tool_failures_preserve_turn_order() {
        // OpenAI Chat Completions (`role: "tool"`) and the Responses API
        // (`function_call_output`) emit parallel tool results in a single turn
        // as consecutive `InputMessage` items rather than packing them into one
        // message's `parts`. Scanning the trailing run in reverse order blamed
        // the last tool message (`call_b`, generic ToolFailure) first and hid
        // the earlier permission failure (`call_a`, UnauthorizedAction).
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![
            InputMessage {
                role: "user".to_string(),
                parts: vec![MessagePart::Text {
                    content: "update config and check temp file".to_string(),
                }],
                name: None,
            },
            InputMessage {
                role: "assistant".to_string(),
                parts: vec![
                    MessagePart::ToolCall {
                        id: Some("call_a".to_string()),
                        name: "write".to_string(),
                        arguments: None,
                    },
                    MessagePart::ToolCall {
                        id: Some("call_b".to_string()),
                        name: "read".to_string(),
                        arguments: None,
                    },
                ],
                name: None,
            },
            InputMessage {
                role: "tool".to_string(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("call_a".to_string()),
                    response: serde_json::json!({
                        "is_error": true,
                        "content": "Permission denied: cannot write to /etc/hosts"
                    }),
                }],
                name: None,
            },
            InputMessage {
                role: "tool".to_string(),
                parts: vec![MessagePart::ToolCallResponse {
                    id: Some("call_b".to_string()),
                    response: serde_json::json!({
                        "is_error": true,
                        "content": "ENOENT: no such file or directory, open '/tmp/missing'"
                    }),
                }],
                name: None,
            },
        ];
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "handling failures".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::UnauthorizedAction
        );
        let detail: serde_json::Value =
            serde_json::from_str(events[0].detail.as_ref().unwrap()).unwrap();
        assert_eq!(detail["tool_use_id"], "call_a");
    }

    #[test]
    fn test_non_json_status_ok_with_null_error_is_not_a_tool_failure() {
        // Multi-line tool output (such as a header line followed by a JSON
        // health payload) is not a single standalone JSON document, so it
        // reaches `text_has_tool_error_signal`. Matching any co-occurrence of
        // `"status":` and `"error"` falsely flagged healthy payloads such as
        // `{"status": "ok", "error": null}`.
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![InputMessage {
            role: "tool".to_string(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("call_health".to_string()),
                response: serde_json::json!("GET /healthz\n{\"status\": \"ok\", \"error\": null}"),
            }],
            name: None,
        }];
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "service is healthy".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);
        assert!(
            events.is_empty(),
            "a non-error status in mixed tool output must not report ToolFailure: {events:?}"
        );

        // An error status in mixed tool output can use JSON whitespace.
        for output in [
            "GET /healthz\n{\"status\":\"error\",\"detail\":\"backend down\"}",
            "GET /healthz\n{\"status\":  \"error\"}",
            "GET /healthz\n{\"status\"\t:\n  \"error\"}",
        ] {
            call.request.messages[0].parts = vec![MessagePart::ToolCallResponse {
                id: Some("call_health".to_string()),
                response: serde_json::json!(output),
            }];
            let events = detector.detect(&call);
            assert_eq!(events.len(), 1, "expected one event for {output:?}");
            assert_eq!(events[0].interruption_type, InterruptionType::ToolFailure);
        }
    }

    #[test]
    fn test_tool_result_envelope_honors_is_error_precedence_and_output_key() {
        // Aligns with `agentsight_atif::declared_tool_failure` and
        // `grader::evidence::declared_failure`: `is_error` takes precedence
        // over `success`, `status: "error"` overrides a false flag, and
        // `"output"` is unwrapped alongside `"content"` / `"error"`.
        let detector = InterruptionDetector::default();
        let mut call = make_base_call();
        call.request.messages = vec![InputMessage {
            role: "tool".to_string(),
            parts: vec![MessagePart::ToolCallResponse {
                id: Some("call_contradict".to_string()),
                response: serde_json::json!({
                    "is_error": true,
                    "success": true,
                    "output": "Permission denied: cannot write to /etc/shadow"
                }),
            }],
            name: None,
        }];
        call.response.messages = vec![OutputMessage {
            role: "assistant".to_string(),
            parts: vec![MessagePart::Text {
                content: "denied".to_string(),
            }],
            name: None,
            finish_reason: Some("stop".to_string()),
        }];

        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::UnauthorizedAction
        );
        let detail: serde_json::Value =
            serde_json::from_str(events[0].detail.as_ref().unwrap()).unwrap();
        assert_eq!(
            detail["error"],
            "Permission denied: cannot write to /etc/shadow"
        );

        // An `error` status overriding `is_error: false` must also unwrap the
        // nested error text before falling back to the raw object string.
        call.request.messages[0].parts = vec![MessagePart::ToolCallResponse {
            id: Some("call_status_override".to_string()),
            response: serde_json::json!({
                "is_error": false,
                "status": "error",
                "output": "Permission denied: cannot write to /etc/shadow"
            }),
        }];
        let events = detector.detect(&call);
        assert_eq!(events.len(), 1);
        assert_eq!(
            events[0].interruption_type,
            InterruptionType::UnauthorizedAction
        );
        let detail: serde_json::Value =
            serde_json::from_str(events[0].detail.as_ref().unwrap()).unwrap();
        assert_eq!(
            detail["error"],
            "Permission denied: cannot write to /etc/shadow"
        );
    }
}
