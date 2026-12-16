use anyhow::{Context, Result};
use rig_core::{
    client::CompletionClient,
    completion::{AssistantContent, CompletionModel, Message},
    providers::openai,
};
use std::sync::Arc;
use tokio::sync::Semaphore;

use super::recorder::{RecordParams, TrajectoryRecorder};
use super::types::*;

const CONNECT_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(10);
const DEFAULT_REQUEST_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(60);
const REQUEST_TIMEOUT_ENV: &str = "AGENTSIGHT_LLM_REQUEST_TIMEOUT_SECS";

/// One raw completion: the visible answer, the hidden reasoning some models
/// return on a separate field, and the usage counters. Reasoning is billed
/// inside `output_tokens`, so it has to travel with them to keep a recorded
/// step's message and its token metric explainable against each other.
struct RawCompletion {
    text: String,
    reasoning: Option<String>,
    input_tokens: u32,
    output_tokens: u32,
    /// Input tokens served from the provider's prompt cache.
    cached_tokens: u32,
    /// The share of `output_tokens` the provider attributes to reasoning.
    /// Recorded even when the reasoning text itself is withheld, so the gap
    /// between a short answer and a large `output_tokens` stays explainable.
    reasoning_tokens: u32,
}

pub struct LlmClient {
    base_url: String,
    api_key: String,
    model: String,
    temperature: Option<f64>,
    semaphore: Arc<Semaphore>,
    max_retries: u32,
    request_timeout: std::time::Duration,
    recorder: Option<Arc<TrajectoryRecorder>>,
}

impl LlmClient {
    /// Get the configured model name.
    pub fn model(&self) -> &str {
        &self.model
    }

    fn request_timeout_from_env() -> std::time::Duration {
        let Ok(value) = std::env::var(REQUEST_TIMEOUT_ENV) else {
            return DEFAULT_REQUEST_TIMEOUT;
        };
        match value.parse::<u64>() {
            Ok(seconds) if seconds > 0 => std::time::Duration::from_secs(seconds),
            _ => {
                tracing::warn!(
                    "Ignoring {REQUEST_TIMEOUT_ENV}={value:?}: expected a positive integer number of seconds"
                );
                DEFAULT_REQUEST_TIMEOUT
            }
        }
    }

    /// Build from OpenAI environment variables and `AGENTSIGHT_LLM_REQUEST_TIMEOUT_SECS`.
    pub fn from_env() -> Result<Self> {
        let base_url =
            std::env::var("OPENAI_BASE_URL").unwrap_or_else(|_| "https://api.openai.com/v1".into());
        let api_key = std::env::var("OPENAI_API_KEY").context("OPENAI_API_KEY not set")?;
        let model = std::env::var("OPENAI_MODEL").unwrap_or_else(|_| "gpt-4o".into());

        Ok(Self {
            base_url: base_url.trim_end_matches('/').into(),
            api_key,
            model,
            temperature: None,
            semaphore: Arc::new(Semaphore::new(5)),
            max_retries: 3,
            request_timeout: Self::request_timeout_from_env(),
            recorder: None,
        })
    }

    /// Use explicit provider settings and `AGENTSIGHT_LLM_REQUEST_TIMEOUT_SECS` when set.
    pub fn with_config(
        base_url: impl Into<String>,
        api_key: impl Into<String>,
        model: impl Into<String>,
    ) -> Self {
        Self {
            base_url: base_url.into().trim_end_matches('/').to_string(),
            api_key: api_key.into(),
            model: model.into(),
            temperature: None,
            semaphore: Arc::new(Semaphore::new(5)),
            max_retries: 3,
            request_timeout: Self::request_timeout_from_env(),
            recorder: None,
        }
    }

    pub fn set_model(&mut self, m: impl Into<String>) {
        self.model = m.into();
    }

    pub fn set_base_url(&mut self, url: impl Into<String>) {
        self.base_url = url.into().trim_end_matches('/').to_string();
    }

    pub fn set_api_key(&mut self, key: impl Into<String>) {
        self.api_key = key.into();
    }

    pub fn set_temperature(&mut self, t: f64) {
        self.temperature = Some(t);
    }

    pub fn set_concurrency(&mut self, n: usize) {
        self.semaphore = Arc::new(Semaphore::new(n));
    }

    /// Attach a trajectory recorder to capture all LLM calls.
    pub fn set_recorder(&mut self, recorder: Arc<TrajectoryRecorder>) {
        self.recorder = Some(recorder);
    }

    /// Get a reference to the attached recorder, if any.
    pub fn recorder(&self) -> Option<&Arc<TrajectoryRecorder>> {
        self.recorder.as_ref()
    }

    /// Build a rig-core OpenAI Completions API client from current config.
    fn build_rig_client(&self) -> Result<openai::CompletionsClient> {
        let http_client = reqwest::Client::builder()
            .connect_timeout(CONNECT_TIMEOUT)
            .timeout(self.request_timeout)
            .build()
            .context("Failed to build LLM HTTP client")?;
        openai::Client::builder()
            .api_key(&self.api_key)
            .base_url(&self.base_url)
            .http_client(http_client)
            .build()
            .map(|c| c.completions_api())
            .map_err(|e| anyhow::anyhow!("Failed to build rig client: {e}"))
    }

    /// Convert our ChatMessage to rig-core Message.
    fn to_rig_messages(messages: &[ChatMessage]) -> Vec<Message> {
        messages
            .iter()
            .map(|m| match m.role.as_str() {
                "system" => Message::System {
                    content: m.content.clone(),
                },
                "assistant" => Message::Assistant {
                    id: None,
                    content: rig_core::OneOrMany::one(AssistantContent::text(&m.content)),
                },
                _ => Message::User {
                    content: rig_core::OneOrMany::one(rig_core::message::UserContent::text(
                        &m.content,
                    )),
                },
            })
            .collect()
    }

    pub async fn chat(&self, messages: Vec<ChatMessage>) -> Result<String> {
        self.call(messages, false, None).await
    }

    pub async fn chat_json(&self, messages: Vec<ChatMessage>) -> Result<String> {
        self.call(messages, true, None).await
    }

    /// Chat with a label for log attribution (e.g. "perf:fast_tool").
    pub async fn chat_labeled(&self, messages: Vec<ChatMessage>, label: &str) -> Result<String> {
        self.call(messages, false, Some(label)).await
    }

    /// Chat JSON with a label for log attribution.
    pub async fn chat_json_labeled(
        &self,
        messages: Vec<ChatMessage>,
        label: &str,
    ) -> Result<String> {
        self.call(messages, true, Some(label)).await
    }

    pub async fn chat_json_parsed<T: serde::de::DeserializeOwned>(
        &self,
        messages: Vec<ChatMessage>,
    ) -> Result<T> {
        self.chat_json_parsed_labeled(messages, None).await
    }

    /// Parse JSON response with a label for log attribution.
    pub async fn chat_json_parsed_labeled<T: serde::de::DeserializeOwned>(
        &self,
        messages: Vec<ChatMessage>,
        label: Option<&str>,
    ) -> Result<T> {
        const MAX_FIX_ATTEMPTS: usize = 2;

        let mut convo = messages;
        let mut raw = self.call(convo.clone(), true, label).await?;

        for attempt in 0..=MAX_FIX_ATTEMPTS {
            // Try direct parse first, then extract JSON from markdown/text wrapper.
            let cleaned = Self::extract_json(&raw);
            let err = match serde_json::from_str::<T>(&cleaned) {
                Ok(v) => return Ok(v),
                Err(e) => e,
            };

            let preview: String = cleaned.chars().take(300).collect();
            if attempt == MAX_FIX_ATTEMPTS {
                return Err(anyhow::anyhow!(err)).with_context(|| {
                    format!(
                        "JSON parse failed after {MAX_FIX_ATTEMPTS} fix attempts. Raw: {preview}"
                    )
                });
            }
            tracing::warn!(
                "JSON parse failed (fix attempt {}/{}): {err}; cleaned preview: {preview}",
                attempt + 1,
                MAX_FIX_ATTEMPTS
            );

            // Feed the concrete parse error back so the model knows exactly
            // what to fix (e.g. "missing field `intents`").
            convo.push(ChatMessage {
                role: "assistant".into(),
                content: raw.clone(),
            });
            convo.push(ChatMessage::user(format!(
                "你返回的 JSON 无法解析，解析错误：{err}。\
                 请严格遵循 system 提示中要求的顶层字段和 schema，\
                 修正上述错误后重新输出完整、合法的 JSON，不要包含任何解释或多余文本。"
            )));
            raw = self.call(convo.clone(), true, label).await?;
        }
        unreachable!("loop always returns")
    }

    /// Extract JSON from LLM output that may be wrapped in markdown code fences
    /// or surrounded by extra text.
    fn extract_json(raw: &str) -> String {
        let trimmed = raw.trim();

        // Extract an explicit fenced ```json ... ``` block anywhere in the
        // response (multi-line Markdown fences never occur inside valid JSON
        // strings, where newlines must be escaped).
        fn extract_json_fence(raw: &str) -> Option<&str> {
            let mut line_start = 0;
            while line_start < raw.len() {
                let line_end = raw[line_start..]
                    .find('\n')
                    .map(|idx| line_start + idx)
                    .unwrap_or(raw.len());
                let trimmed_line = raw[line_start..line_end].trim();
                if let Some(tag) = trimmed_line.strip_prefix("```") {
                    if tag.trim().eq_ignore_ascii_case("json") && line_end < raw.len() {
                        let body_start = line_end + 1;
                        let mut cursor = body_start;
                        while cursor <= raw.len() {
                            let end = raw[cursor..]
                                .find('\n')
                                .map(|idx| cursor + idx)
                                .unwrap_or(raw.len());
                            if raw[cursor..end].trim() == "```" {
                                return Some(raw[body_start..cursor].trim());
                            }
                            if end == raw.len() {
                                break;
                            }
                            cursor = end + 1;
                        }
                    }
                }
                if line_end == raw.len() {
                    break;
                }
                line_start = line_end + 1;
            }
            None
        }

        // Strip a leading markdown code fence (` ```json ... ``` ` or ` ``` ... ``` `).
        let stripped = if let Some(rest) = trimmed.strip_prefix("```") {
            let after_tag = if let Some((first_line, tail)) = rest.split_once('\n') {
                if first_line
                    .trim()
                    .chars()
                    .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-')
                {
                    tail
                } else {
                    rest
                }
            } else {
                rest.trim_start_matches("json").trim_start_matches("JSON")
            };
            after_tag.trim_end_matches("```").trim()
        } else if !trimmed.starts_with('{') && !trimmed.starts_with('[') {
            extract_json_fence(trimmed).unwrap_or(trimmed)
        } else {
            trimmed
        };

        // Stream decoding identifies the end of the first complete value,
        // respecting nesting and escaped delimiters inside JSON strings.
        fn parse_prefix(raw: &str) -> Result<(&str, serde_json::Value), serde_json::Error> {
            let mut values =
                serde_json::Deserializer::from_str(raw).into_iter::<serde_json::Value>();
            match values.next() {
                Some(Ok(value)) => Ok((&raw[..values.byte_offset()], value)),
                Some(Err(err)) => Err(err),
                None => Err(serde::de::Error::custom("empty input")),
            }
        }

        fn contains_object(value: &serde_json::Value) -> bool {
            match value {
                serde_json::Value::Object(_) => true,
                serde_json::Value::Array(items) => items.iter().any(contains_object),
                _ => false,
            }
        }

        fn looks_like_unquoted_object_key(inner: &str) -> bool {
            let Some(&first) = inner.as_bytes().first() else {
                return false;
            };
            if !(first.is_ascii_alphabetic() || first == b'_') {
                return false;
            }
            let key_len = inner
                .bytes()
                .take_while(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
                .count();
            inner[key_len..].trim_start().starts_with(':')
        }

        fn looks_like_json_container(tail: &str, err: &serde_json::Error) -> bool {
            if err.is_eof() {
                return true;
            }
            let first = tail.as_bytes()[0];
            let inner = tail[1..].trim_start();
            match first {
                b'{' => {
                    matches!(inner.as_bytes().first(), Some(b'"' | b'}'))
                        || looks_like_unquoted_object_key(inner)
                }
                b'[' => {
                    let mut cur = inner;
                    while cur.starts_with('[') {
                        match parse_prefix(cur) {
                            Ok((elem, value)) => {
                                if contains_object(&value) {
                                    return true;
                                }
                                return matches!(
                                    cur[elem.len()..].trim_start().as_bytes().first(),
                                    Some(b',' | b']') | None
                                );
                            }
                            Err(inner_err) if inner_err.is_eof() => return true,
                            Err(_) => cur = cur[1..].trim_start(),
                        }
                    }
                    if cur.starts_with('{') {
                        return true;
                    }
                    if let Ok((elem, _)) = parse_prefix(cur) {
                        return matches!(
                            cur[elem.len()..].trim_start().as_bytes().first(),
                            Some(b',' | b']') | None
                        );
                    }
                    false
                }
                _ => false,
            }
        }

        /// If `raw` begins with a balanced bracketed prose label such as
        /// `[Analysis]` or `[See [1]]` (containing no `{` before the outermost
        /// `]` closes), return the byte offset right after that closing `]`.
        fn leading_prose_bracket_end(raw: &str) -> Option<usize> {
            let mut depth = 0usize;
            for (idx, ch) in raw.char_indices() {
                match ch {
                    '[' => depth += 1,
                    ']' => {
                        depth = depth.saturating_sub(1);
                        if depth == 0 {
                            return Some(idx + 1);
                        }
                    }
                    '{' => return None,
                    _ => {}
                }
            }
            None
        }

        /// If `raw` begins with a complete single-line Markdown link such as
        /// `[1, 2 and 3](#references)`, return the byte offset after `)`.
        fn markdown_link_end(raw: &str) -> Option<usize> {
            let label_end = leading_prose_bracket_end(raw)?;
            let rest = raw[label_end..].strip_prefix('(')?;
            let mut depth = 1usize;
            for (idx, ch) in rest.char_indices() {
                match ch {
                    '\n' => return None,
                    '(' => depth += 1,
                    ')' => {
                        depth -= 1;
                        if depth == 0 {
                            return (idx > 0).then_some(label_end + 1 + idx + 1);
                        }
                    }
                    _ => {}
                }
            }
            None
        }

        if stripped.starts_with('{') {
            // An invalid root goes to the repair path; never silently promote
            // a valid nested object out of an incomplete outer document.
            return parse_prefix(stripped)
                .map(|(slice, _)| slice)
                .unwrap_or(stripped)
                .to_string();
        }
        let mut offset = 0;
        if stripped.starts_with('[') {
            match parse_prefix(stripped) {
                Ok((slice, _)) => return slice.to_string(),
                Err(err) => {
                    // A closed prose label (e.g. `[Analysis] {...}` or
                    // `[See [1]] {...}`) can precede the actual JSON payload,
                    // while a malformed JSON array root goes to repair.
                    if looks_like_json_container(stripped, &err) {
                        return stripped.to_string();
                    }
                    let Some(label_end) = leading_prose_bracket_end(stripped) else {
                        return stripped.to_string();
                    };
                    offset = label_end;
                    if let Some(fenced) = extract_json_fence(stripped[offset..].trim_start()) {
                        return parse_prefix(fenced)
                            .map(|(slice, _)| slice)
                            .unwrap_or(fenced)
                            .to_string();
                    }
                }
            }
        }

        let mut fallback_array: Option<&str> = None;
        while let Some(rel) = stripped[offset..].find(['{', '[']) {
            let start = offset + rel;
            let tail = &stripped[start..];
            if tail.starts_with('[') {
                if let Some(link_len) = markdown_link_end(tail) {
                    offset = start + link_len;
                    continue;
                }
            }
            match parse_prefix(tail) {
                Ok((slice, value)) => {
                    if value.is_object() || contains_object(&value) {
                        return slice.to_string();
                    }
                    // Keep incidental primitive arrays (e.g. "Result [1,2]: {...}"
                    // or "Analysis [1]: [{...}]") only as a fallback when no
                    // object or object-array follows.
                    fallback_array.get_or_insert(slice);
                    offset = start + slice.len();
                }
                Err(err) => {
                    if looks_like_json_container(tail, &err) {
                        // Do not skip past an incomplete or malformed JSON
                        // container and promote an inner value out of it.
                        return tail.to_string();
                    }
                    offset = start + 1;
                }
            }
        }

        fallback_array.unwrap_or(stripped).to_string()
    }

    /// Call the LLM with retry on empty/truncated responses.
    ///
    /// Reasoning models (glm-5.2, deepseek-r1, …) can spend all output tokens on
    /// `reasoning_content`, leaving `content` empty.  We detect this and retry
    /// with an explicit `max_tokens` budget so the model allocates tokens to the
    /// actual answer.
    async fn call(
        &self,
        messages: Vec<ChatMessage>,
        json_mode: bool,
        label: Option<&str>,
    ) -> Result<String> {
        let _permit = self.semaphore.acquire().await?;

        let client = self.build_rig_client()?;
        let rig_messages = Self::to_rig_messages(&messages);
        let tag = label.unwrap_or("llm");

        let mut last_err = None;
        for attempt in 0..=self.max_retries {
            if attempt > 0 {
                let delay = std::time::Duration::from_millis(500 * 2u64.pow(attempt - 1));
                tracing::debug!(
                    "[{tag}] Retry {attempt}/{} after {delay:?}",
                    self.max_retries
                );
                tokio::time::sleep(delay).await;
            }

            // On retry after empty/truncated response, escalate max_tokens.
            let max_tokens = if attempt == 0 {
                None
            } else {
                Some(16384u64 * attempt as u64)
            };

            // Per attempt, so a recorded step's duration covers only its own
            // request rather than every preceding failed one.
            let start_ts = chrono::Utc::now().to_rfc3339();
            match self
                .do_request(&client, &rig_messages, json_mode, max_tokens, tag)
                .await
            {
                Ok(raw) => {
                    let empty = raw.text.trim().is_empty();
                    // Record before deciding whether to retry: a discarded
                    // attempt still burned (and is billed for) its tokens, and
                    // an empty answer means it spent all of them on reasoning —
                    // exactly the case a trajectory has to be able to explain.
                    self.record_attempt(&messages, &raw, &start_ts, label, tag);
                    if !empty {
                        return Ok(raw.text);
                    }
                    tracing::warn!(
                        "[{tag}] LLM returned empty content (attempt {attempt}/{}), will retry with max_tokens",
                        self.max_retries
                    );
                    last_err = Some(anyhow::anyhow!(
                        "LLM returned empty content (reasoning model token exhaustion suspected)"
                    ));
                }
                Err(e) => {
                    tracing::warn!("[{tag}] LLM call attempt {attempt} failed: {e:#}");
                    last_err = Some(e);
                }
            }
        }

        Err(last_err.unwrap_or_else(|| anyhow::anyhow!("LLM call failed with no recorded error")))
    }

    /// Append one attempt — successful or discarded — to the trajectory.
    fn record_attempt(
        &self,
        messages: &[ChatMessage],
        raw: &RawCompletion,
        start_ts: &str,
        label: Option<&str>,
        tag: &str,
    ) {
        let Some(ref recorder) = self.recorder else {
            return;
        };
        recorder.record(RecordParams {
            messages,
            response: &raw.text,
            reasoning: raw.reasoning.as_deref(),
            model: &self.model,
            input_tokens: raw.input_tokens,
            output_tokens: raw.output_tokens,
            cached_tokens: raw.cached_tokens,
            reasoning_tokens: raw.reasoning_tokens,
            start_ts,
            end_ts: &chrono::Utc::now().to_rfc3339(),
            label,
        });
        tracing::debug!("[{tag}] Recorded LLM call ({} calls total)", recorder.len());
    }

    async fn do_request(
        &self,
        client: &openai::CompletionsClient,
        messages: &[Message],
        json_mode: bool,
        max_tokens: Option<u64>,
        tag: &str,
    ) -> Result<RawCompletion> {
        let model = client.completion_model(&self.model);

        // Split messages: system → preamble, rest → chat_history, last → prompt
        let (preamble, history, prompt) = Self::split_messages(messages);

        // Build request using the builder
        let mut builder = model.completion_request(prompt);

        if let Some(p) = preamble {
            builder = builder.preamble(p);
        }

        for msg in history {
            builder = builder.message(msg);
        }

        if let Some(temp) = self.temperature {
            builder = builder.temperature(temp);
        }

        if let Some(mt) = max_tokens {
            builder = builder.max_tokens(mt);
        }

        // Add JSON mode via additional_params if needed
        if json_mode {
            builder = builder.additional_params(serde_json::json!({
                "response_format": { "type": "json_object" }
            }));
        }

        let response = builder
            .send()
            .await
            .map_err(|e| anyhow::Error::new(e).context("Completion failed"))?;

        let input_tokens = response.usage.input_tokens as u32;
        let output_tokens = response.usage.output_tokens as u32;
        let cached_tokens = response.usage.cached_input_tokens as u32;
        let reasoning_tokens = response.usage.reasoning_tokens as u32;

        // Log token usage
        tracing::debug!(
            "[{tag}] Tokens: input={} (cached {}) output={} (reasoning {}) total={}",
            input_tokens,
            cached_tokens,
            output_tokens,
            reasoning_tokens,
            response.usage.total_tokens
        );

        // Extract text from response
        let text = response
            .choice
            .iter()
            .filter_map(|c| match c {
                AssistantContent::Text(t) => Some(t.text.as_str()),
                _ => None,
            })
            .collect::<Vec<_>>()
            .join("");

        // Hidden reasoning, if the provider exposes it. Kept (not just logged)
        // because it is what the gap between `text` and `output_tokens` is
        // spent on — dropping it makes recorded trajectories unexplainable.
        let reasoning_parts: Vec<String> = response
            .choice
            .iter()
            .filter_map(|c| match c {
                AssistantContent::Reasoning(r) => Some(r.display_text()),
                _ => None,
            })
            .filter(|t| !t.is_empty())
            .collect();
        let reasoning = (!reasoning_parts.is_empty()).then(|| reasoning_parts.join("\n"));

        if let Some(ref r) = reasoning {
            tracing::debug!("[{tag}] Reasoning ({} chars):\n{}", r.chars().count(), r);
        }

        Ok(RawCompletion {
            text,
            reasoning,
            input_tokens,
            output_tokens,
            cached_tokens,
            reasoning_tokens,
        })
    }

    /// Split messages into (preamble, history, prompt).
    /// - First system message becomes preamble
    /// - Last message becomes the prompt
    /// - Everything in between becomes history
    fn split_messages(messages: &[Message]) -> (Option<String>, Vec<Message>, Message) {
        let mut preamble = None;
        let mut history = Vec::new();

        for (i, msg) in messages.iter().enumerate() {
            if i == 0 {
                if let Message::System { content } = msg {
                    preamble = Some(content.clone());
                    continue;
                }
            }
            if i < messages.len() - 1 {
                history.push(msg.clone());
            }
        }

        let prompt = messages.last().cloned().unwrap_or(Message::User {
            content: rig_core::OneOrMany::one(rig_core::message::UserContent::text("")),
        });

        (preamble, history, prompt)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rig_core::message::UserContent;

    #[test]
    fn extracts_json_from_wrapped_text() {
        assert_eq!(
            LlmClient::extract_json("```json\n{\"a\":1}\n```"),
            "{\"a\":1}"
        );
        assert_eq!(
            LlmClient::extract_json("prefix {\"a\":1} suffix"),
            "{\"a\":1}"
        );
        assert_eq!(LlmClient::extract_json("text [1,2] tail"), "[1,2]");
        assert_eq!(
            LlmClient::extract_json("[{\"session_id\":\"a\"},{\"session_id\":\"b\"}]"),
            "[{\"session_id\":\"a\"},{\"session_id\":\"b\"}]"
        );
        assert_eq!(LlmClient::extract_json(" no json "), "no json");
    }

    #[test]
    fn wrapped_object_arrays_keep_their_top_level_shape() {
        for raw in [
            r#"Here is the ranking: [{"session_id":"a","relevance":"high","reason":"first fixture match"},{"session_id":"b","relevance":"medium","reason":"second fixture match"}]"#,
            "Here is the ranking:\n```json\n[{\"session_id\":\"a\",\"relevance\":\"high\",\"reason\":\"first fixture match\"},{\"session_id\":\"b\",\"relevance\":\"medium\",\"reason\":\"second fixture match\"}]\n```\n",
        ] {
            let cleaned = LlmClient::extract_json(raw);
            let items: Vec<serde_json::Value> = serde_json::from_str(&cleaned)
                .expect("text wrappers must not turn an array into inner objects");
            assert_eq!(items.len(), 2);
            assert_eq!(items[0]["session_id"], "a");
            assert_eq!(items[1]["session_id"], "b");
        }
    }

    #[test]
    fn wrapped_objects_keep_their_nested_array() {
        let cleaned = LlmClient::extract_json(r#"Result: {"items":[1,2]} afterword"#);
        let object: serde_json::Value = serde_json::from_str(&cleaned).unwrap();
        assert_eq!(object["items"], serde_json::json!([1, 2]));
    }

    #[test]
    fn incidental_bracketed_prose_does_not_replace_a_wrapped_object() {
        let cleaned = LlmClient::extract_json(r#"Result [section]: {"items":[1,2]} afterword"#);
        let object: serde_json::Value = serde_json::from_str(&cleaned).unwrap();
        assert_eq!(object["items"], serde_json::json!([1, 2]));
    }

    #[test]
    fn literal_json_arrays_in_prose_keep_the_previous_object_precedence() {
        for raw in [r#"Result [1,2]: {"a":1}"#, r#"Result []: {"a":1}"#] {
            let object: serde_json::Value =
                serde_json::from_str(&LlmClient::extract_json(raw)).unwrap();
            assert_eq!(object, serde_json::json!({"a": 1}));
        }
    }

    #[test]
    fn wrapped_json_quotes_keep_literal_braces_and_brackets() {
        let raw = r#"Here is the ranking: [{"session_id":"a","reason":"literal [note] and {example}"},{"session_id":"b"}]"#;
        let items: Vec<serde_json::Value> =
            serde_json::from_str(&LlmClient::extract_json(raw)).unwrap();
        assert_eq!(items[0]["reason"], "literal [note] and {example}");
        assert_eq!(items.len(), 2);
        let raw = r#"Result: {"items":[1,2],"note":"[literal] {literal}"} afterword"#;
        let object: serde_json::Value =
            serde_json::from_str(&LlmClient::extract_json(raw)).unwrap();
        assert_eq!(object["note"], "[literal] {literal}");
    }

    #[test]
    fn unmatched_brackets_in_prose_preserve_the_object_fallback() {
        let raw = r#"Previous ] then [note: {"a":1}"#;
        assert_eq!(LlmClient::extract_json(raw), r#"{"a":1}"#);
        assert_eq!(
            LlmClient::extract_json("no JSON response"),
            "no JSON response"
        );
    }

    #[test]
    fn prose_citations_and_braces_before_arrays_or_objects_preserve_payload() {
        for raw in [
            r#"Analysis [1]: [{"a":1},{"b":2}]"#,
            r#"Analysis [section]: [{"a":1},{"b":2}]"#,
            r#"[Analysis] [{"a":1},{"b":2}]"#,
            r#"[See [1]] [{"a":1},{"b":2}]"#,
            r#"Note {v1}: [{"a":1},{"b":2}]"#,
            "Schema {v1} [step 1]:\n```json\n[{\"a\":1},{\"b\":2}]\n```\nTrailing [3].",
        ] {
            let items: Vec<serde_json::Value> = serde_json::from_str(&LlmClient::extract_json(raw))
                .unwrap_or_else(|e| panic!("failed for `{raw}`: {e}"));
            assert_eq!(
                items,
                vec![serde_json::json!({"a": 1}), serde_json::json!({"b": 2})]
            );
        }

        for raw in [
            r#"Note {v1}: {"ok":true}"#,
            r#"The schema uses {braces} and [[links]]: {"ok":true}"#,
            r#"[See [1]] {"ok":true}"#,
            r#"Note [1 step]: {"ok":true}"#,
            "See [1, 2 and 3](#references).\n{\"ok\":true}",
            "Schema {v1}:\n```Json\n{\"ok\":true}\n```",
        ] {
            let object: serde_json::Value = serde_json::from_str(&LlmClient::extract_json(raw))
                .unwrap_or_else(|e| panic!("failed for `{raw}`: {e}"));
            assert_eq!(object, serde_json::json!({"ok": true}));
        }

        // A valid leading JSON array (including `[]`) or explicit ```json```
        // fenced empty array is the root document and must not be replaced by
        // citations or trailing example objects.
        for empty_array_raw in [
            "[]\nExample: {\"results\":[{\"session_id\":\"a\",\"relevance\":\"high\"}]}",
            "Result [See [1]]:\n```json\n[]\n```",
            "Results:\n```json\n[]\n```\nExample: {\"results\":[{\"session_id\":\"a\"}]}",
        ] {
            assert_eq!(
                LlmClient::extract_json(empty_array_raw),
                "[]",
                "failed for `{empty_array_raw}`"
            );
        }

        // Prose labels before a primitive JSON array no longer hide the array.
        assert_eq!(
            LlmClient::extract_json("Summary [step 1]: [1, 2, 3]\nReferences: [4]."),
            "[1, 2, 3]"
        );

        // Incomplete or malformed wrapped JSON documents must still fail
        // parsing so the repair loop runs instead of promoting an inner value
        // or an earlier incidental citation like `[1]`.
        for malformed in [
            r#"Result: {"items":[{"id":1}]"#,
            r#"Result: [{"id":1}"#,
            r#"Note [1]: {"items":[{"id":1}]"#,
            r#"Result [1]: [{"id":1}, {"id":2}"#,
            r#"Result: {"a": 1, "b": invalid, "c": {"d": 2}}"#,
            r#"Result: {summary: {"goal":"Use the example"}, "outcome":"Done"}"#,
            r#"Result: [[{"id":1}] {"id":2}]"#,
            r#"Result: [[{"session_id":"a","relevance":"high"}], invalid]"#,
            r#"Result: [[[{"id":1}], invalid], {"ok":true}]"#,
            r#"[[1, 2], invalid] {"ok":true}"#,
        ] {
            let cleaned = LlmClient::extract_json(malformed);
            assert!(
                serde_json::from_str::<serde_json::Value>(&cleaned).is_err(),
                "malformed input `{malformed}` must not extract as valid JSON: `{cleaned}`"
            );
        }
    }

    #[test]
    fn splits_system_history_and_prompt() {
        let messages = vec![
            Message::System {
                content: "system".into(),
            },
            Message::User {
                content: rig_core::OneOrMany::one(UserContent::text("u1")),
            },
            Message::Assistant {
                id: None,
                content: rig_core::OneOrMany::one(AssistantContent::text("a1")),
            },
            Message::User {
                content: rig_core::OneOrMany::one(UserContent::text("u2")),
            },
        ];

        let (preamble, history, prompt) = LlmClient::split_messages(&messages);
        assert_eq!(preamble.as_deref(), Some("system"));
        assert_eq!(history.len(), 2);
        assert!(matches!(prompt, Message::User { .. }));
    }

    #[test]
    fn split_messages_defaults_to_empty_user_prompt() {
        let (preamble, history, prompt) = LlmClient::split_messages(&[]);
        assert!(preamble.is_none());
        assert!(history.is_empty());
        assert!(matches!(prompt, Message::User { .. }));
    }

    #[test]
    fn mutates_model_and_attaches_recorder() {
        let mut client = LlmClient::with_config("http://localhost/v1/", "key", "old-model");
        client.set_model("new-model");
        client.set_base_url("http://localhost:8080/v1/");
        client.set_api_key("new-key");
        client.set_temperature(0.0);
        client.set_concurrency(1);
        assert_eq!(client.model(), "new-model");

        let recorder = Arc::new(TrajectoryRecorder::new("new-model", "session-1"));
        client.set_recorder(Arc::clone(&recorder));
        assert!(client.recorder().is_some());
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn stalled_provider_body_times_out_and_a_fresh_retry_succeeds() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/v1", listener.local_addr().unwrap());
        let attempts = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let server_attempts = Arc::clone(&attempts);
        let body = serde_json::json!({
            "id":"fixture-completion", "object":"chat.completion", "created":0, "model":"fixture-model",
            "choices":[{"index":0, "finish_reason":"stop", "message":{"role":"assistant", "content":"late answer"}}],
            "usage":{"prompt_tokens":10,"completion_tokens":20,"total_tokens":30}
        })
        .to_string();
        let headers = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        );
        let server = tokio::spawn(async move {
            for _ in 0..2 {
                let (mut stream, _) = listener.accept().await.unwrap();
                let attempt = server_attempts.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                let headers = headers.clone();
                let body = body.clone();
                tokio::spawn(async move {
                    use tokio::io::{AsyncReadExt, AsyncWriteExt};

                    let mut request = [0; 8192];
                    let bytes_read = stream.read(&mut request).await.unwrap();
                    assert!(bytes_read > 0, "the provider request must arrive");
                    stream.write_all(headers.as_bytes()).await.unwrap();
                    if attempt == 0 {
                        let split = body.len() / 2;
                        stream.write_all(&body.as_bytes()[..split]).await.unwrap();
                        // Without a body deadline, the outer test timeout must fail.
                        tokio::time::sleep(std::time::Duration::from_secs(60)).await;
                    } else {
                        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
                        stream.write_all(body.as_bytes()).await.unwrap();
                    }
                });
            }
        });
        let mut client = LlmClient::with_config(url, "fixture-placeholder", "fixture-model");
        client.max_retries = 1;
        client.request_timeout = std::time::Duration::from_millis(100);

        let result = tokio::time::timeout(
            std::time::Duration::from_secs(2),
            client.chat(vec![ChatMessage::user(
                "Answer after a stalled first response",
            )]),
        )
        .await;
        server.abort();
        let text = result
            .expect("the stalled body and retry must stay within separate request timeouts")
            .expect("the fresh retry must complete");
        assert_eq!(text, "late answer");
        assert_eq!(attempts.load(std::sync::atomic::Ordering::Relaxed), 2);
    }
}
