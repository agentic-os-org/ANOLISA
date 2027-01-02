mod failure;
pub use failure::{DispatchState, ProviderFailure, ProviderFailureKind};

pub mod mock;
pub mod observe;
pub mod openai_compat;
pub mod profile;
pub mod sysom;
pub mod token_limits;

use std::fmt;
use std::pin::Pin;
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use futures::future::BoxFuture;
use futures::Stream;
use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Message {
    pub role: String,
    pub content: MessageContent,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_call_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_calls: Option<Vec<ToolCallInfo>>,
    /// Reasoning of an assistant turn. DeepSeek rejects a history that drops
    /// it once tools are declared.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning_content: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolCallInfo {
    pub id: String,
    #[serde(rename = "type")]
    pub call_type: String,
    pub function: ToolCallFunction,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolCallFunction {
    pub name: String,
    pub arguments: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(untagged)]
pub enum MessageContent {
    Text(String),
    Blocks(Vec<MessageContentBlock>),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "type")]
pub enum MessageContentBlock {
    #[serde(rename = "text")]
    Text { text: String },
    #[serde(rename = "tool_result")]
    ToolResult {
        tool_use_id: String,
        content: String,
        #[serde(default)]
        is_error: bool,
    },
}

impl MessageContent {
    /// Extract the full text content, joining blocks if necessary.
    pub fn as_text(&self) -> String {
        match self {
            MessageContent::Text(s) => s.clone(),
            MessageContent::Blocks(blocks) => blocks
                .iter()
                .map(|b| match b {
                    MessageContentBlock::Text { text } => text.as_str(),
                    MessageContentBlock::ToolResult { content, .. } => content.as_str(),
                })
                .collect::<Vec<_>>()
                .join("\n"),
        }
    }
}

impl Message {
    pub fn user(content: &str) -> Self {
        Self {
            role: "user".to_string(),
            content: MessageContent::Text(content.to_string()),
            tool_call_id: None,
            name: None,
            tool_calls: None,
            reasoning_content: None,
        }
    }

    pub fn assistant(content: &str) -> Self {
        Self {
            role: "assistant".to_string(),
            content: MessageContent::Text(content.to_string()),
            tool_call_id: None,
            name: None,
            tool_calls: None,
            reasoning_content: None,
        }
    }

    pub fn assistant_with_tool_calls(content: &str, tool_calls: Vec<ToolCallInfo>) -> Self {
        Self {
            role: "assistant".to_string(),
            content: MessageContent::Text(content.to_string()),
            tool_call_id: None,
            name: None,
            tool_calls: if tool_calls.is_empty() {
                None
            } else {
                Some(tool_calls)
            },
            reasoning_content: None,
        }
    }

    pub fn with_reasoning(mut self, reasoning: &str) -> Self {
        self.reasoning_content = (!reasoning.is_empty()).then(|| reasoning.to_string());
        self
    }

    pub fn system(content: &str) -> Self {
        Self {
            role: "system".to_string(),
            content: MessageContent::Text(content.to_string()),
            tool_call_id: None,
            name: None,
            tool_calls: None,
            reasoning_content: None,
        }
    }

    pub fn tool_result(tool_call_id: &str, content: &str, _is_error: bool) -> Self {
        Self {
            role: "tool".to_string(),
            content: MessageContent::Text(content.to_string()),
            tool_call_id: Some(tool_call_id.to_string()),
            name: None,
            tool_calls: None,
            reasoning_content: None,
        }
    }
}

#[cfg(test)]
library_tests! {
mod message_tests {
    use super::{Message, ToolCallFunction, ToolCallInfo};

    #[test]
    fn constructors_preserve_runtime_content() {
        let secret = "api_key=sk-runtime-secret-value";
        assert_eq!(Message::user(secret).content.as_text(), secret);
        assert_eq!(Message::assistant(secret).content.as_text(), secret);
        assert_eq!(Message::system(secret).content.as_text(), secret);
        assert_eq!(
            Message::tool_result("tool-1", secret, false)
                .content
                .as_text(),
            secret
        );

        let message = Message::assistant_with_tool_calls(
            secret,
            vec![ToolCallInfo {
                id: "tool-1".to_string(),
                call_type: "function".to_string(),
                function: ToolCallFunction {
                    name: "write_file".to_string(),
                    arguments: format!(r#"{{"content":"{secret}"}}"#),
                },
            }],
        );
        assert_eq!(message.content.as_text(), secret);
        assert!(message.tool_calls.unwrap()[0]
            .function
            .arguments
            .contains(secret));
    }
}
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolDeclaration {
    pub name: String,
    pub description: String,
    pub parameters: Value,
}

#[derive(Debug, Clone)]
pub struct GenerateConfig {
    pub model: String,
    pub max_tokens: u32,
    pub temperature: Option<f64>,
    pub include_usage: bool,
    pub extra_params: Option<serde_json::Value>,
}

impl Default for GenerateConfig {
    fn default() -> Self {
        Self {
            model: "mock".to_string(),
            max_tokens: 4096,
            temperature: None,
            include_usage: false,
            extra_params: None,
        }
    }
}

/// A transient provider failure that `generate` is about to retry after
/// waiting for `delay`; `attempt` is the number of the upcoming attempt.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProviderRetry {
    pub attempt: u32,
    pub delay: Duration,
}

/// Notified before a provider waits to retry a transient failure.
///
/// The notification is async so a sink that serialises writes behind a lock
/// can hold that lock across the write; awaiting the notification keeps the
/// wait record ordered before anything the retried attempt produces.
#[derive(Clone)]
pub struct RetryNotifier(Arc<dyn Fn(ProviderRetry) -> BoxFuture<'static, ()> + Send + Sync>);

impl RetryNotifier {
    pub fn new(
        notify: impl Fn(ProviderRetry) -> BoxFuture<'static, ()> + Send + Sync + 'static,
    ) -> Self {
        Self(Arc::new(notify))
    }

    pub(crate) async fn notify(&self, retry: ProviderRetry) {
        (self.0)(retry).await;
    }
}

impl fmt::Debug for RetryNotifier {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.pad("RetryNotifier")
    }
}

/// Task-level context for retrying transient provider failures.
///
/// Kept out of [`GenerateConfig`] so that construction of that struct keeps
/// its original shape for every caller.
#[derive(Debug, Clone, Default)]
pub struct RetryContext {
    /// Absolute deadline of the task this request belongs to, when the caller
    /// bounds one. A retry wait that cannot finish before it fails the request
    /// at once with the original provider error instead of sleeping into the
    /// deadline and reporting a timeout.
    pub deadline: Option<tokio::time::Instant>,
    /// Receives each wait before a transient failure is retried. Absent for
    /// callers that have no progress channel to report to.
    pub retry_notifier: Option<RetryNotifier>,
}

/// Request fields an OpenAI-compatible backend may honor as the output cap.
///
/// Both are clamped: a backend that ignores one may still honor the other, so
/// leaving either unbounded would let the real request outspend the reserve.
const OUTPUT_CAP_FIELDS: [&str; 2] = ["max_tokens", "max_completion_tokens"];

/// Drop assistant reasoning from an outgoing history. Only DeepSeek takes it
/// back; a history recorded there can be resumed on another endpoint, which may
/// reject the unknown field.
pub(crate) fn strip_reasoning(body: &mut Value) {
    if let Some(history) = body.get_mut("messages").and_then(Value::as_array_mut) {
        for message in history.iter_mut().filter_map(Value::as_object_mut) {
            message.remove("reasoning_content");
        }
    }
}

/// Rejects `extra_params` keys that would replace fields the builder owns.
///
/// `extra_params` exists so a deployment can pass model-specific extensions
/// (`enable_thinking`, `top_p`, ...). It must not become a way to replace the
/// conversation, the tool declarations, or the transport/protocol controls the
/// program constructed, so conflicts are an explicit error naming every
/// offending key rather than a silent merge or a silent drop.
///
/// Output-cap aliases are deliberately *not* owned fields: they are merged and
/// then clamped by [`clamp_output_cap_fields`], preserving #2240 semantics.
/// Sampling knobs such as `temperature` stay overridable because they are model
/// parameters, not request structure.
pub(crate) fn reject_owned_field_overrides(
    owned: &[&str],
    extra: Option<&Value>,
) -> Result<(), String> {
    let Some(extra) = extra.and_then(Value::as_object) else {
        return Ok(());
    };
    let conflicts: Vec<&str> = owned
        .iter()
        .filter(|field| extra.contains_key(**field))
        .copied()
        .collect();
    if conflicts.is_empty() {
        return Ok(());
    }
    Err(format!(
        "extra_params must not override program-owned request fields: {}",
        conflicts.join(", ")
    ))
}

/// Clamps every output-cap field already present in a serialized request body
/// to `max_tokens`.
///
/// Request builders merge user-supplied `extra_params` into the body, and that
/// merge can replace the resolved cap (`extra_params.max_tokens = 65536` while
/// the compaction budget reserved 16K). Because the reserve `O` and this cap
/// come from one resolver, a request permitted to exceed it would reintroduce
/// the context-overflow mismatch. Call this *last*, after every merge, so the
/// serialized value is authoritative.
///
/// A field that is absent stays absent — adding an alias could break a backend
/// that rejects unknown fields. A lower explicit value is preserved (asking for
/// less than the reserve is always safe); anything higher, or any non-numeric
/// value, is replaced by `max_tokens`.
pub(crate) fn clamp_output_cap_fields(body: &mut Value, max_tokens: u32) {
    let Some(object) = body.as_object_mut() else {
        return;
    };
    for field in OUTPUT_CAP_FIELDS {
        let Some(value) = object.get_mut(field) else {
            continue;
        };
        let within_cap = value
            .as_u64()
            .is_some_and(|requested| requested <= u64::from(max_tokens));
        if !within_cap {
            *value = Value::from(max_tokens);
        }
    }
}

#[derive(Debug, Clone)]
pub enum GenerateEvent {
    RequestAccepted,
    TextDelta(String),
    ToolCallStart {
        index: u32,
        id: String,
        name: String,
    },
    ToolCallDelta {
        index: u32,
        arguments_delta: String,
    },
    ToolCallEnd {
        index: u32,
    },
    ThinkingDelta(String),
    Usage {
        prompt_tokens: u32,
        completion_tokens: u32,
        total_tokens: u32,
        cached_tokens: u32,
    },
    /// The provider stopped before the reply was complete. `MessageEnd` follows.
    Incomplete(IncompleteReason),
    MessageEnd,
    Cancelled,
    Error(String),
    ProviderFailure(ProviderFailure),
}

/// Why a provider ended a reply the model had not finished.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum IncompleteReason {
    /// The output token limit cut the reply short.
    OutputLimit,
    /// A provider content filter withheld the rest.
    ContentFilter,
}

impl IncompleteReason {
    pub(crate) fn from_finish_reason(reason: &str) -> Option<Self> {
        match reason {
            "length" => Some(Self::OutputLimit),
            "content_filter" => Some(Self::ContentFilter),
            _ => None,
        }
    }

    /// Stable error code for frontends, scripts and audit records.
    pub fn code(self) -> &'static str {
        match self {
            Self::OutputLimit => "response_truncated",
            Self::ContentFilter => "response_filtered",
        }
    }

    pub fn message(self) -> &'static str {
        match self {
            Self::OutputLimit => {
                "the reply is incomplete: the model reached its output token limit; \
                 ask it to continue or narrow the request"
            }
            Self::ContentFilter => {
                "the reply is incomplete: the provider's content filter stopped it"
            }
        }
    }
}

/// Highest tool-call index a provider may report within one message.
///
/// Consumers size per-call state by index (`Vec` slots keyed by position), so an
/// unbounded index turns one malformed frame into a multi-billion-entry
/// allocation. No real turn issues more than a few dozen parallel calls, so
/// anything past this limit is a protocol violation rather than a large message.
pub const MAX_TOOL_CALL_INDEX: u32 = 127;

impl GenerateEvent {
    /// The tool-call index this event addresses, if it addresses one.
    ///
    /// Lets a consumer bound-check every index-bearing event in one place
    /// instead of repeating the guard in each match arm.
    pub fn tool_call_index(&self) -> Option<u32> {
        match self {
            Self::ToolCallStart { index, .. }
            | Self::ToolCallDelta { index, .. }
            | Self::ToolCallEnd { index } => Some(*index),
            _ => None,
        }
    }
}

/// Extract cached token count from a usage JSON object.
///
/// Lookup order: `prompt_tokens_details.cached_tokens` → top-level `cached_tokens`.
/// Returns 0 when neither path is present.
pub(crate) fn extract_cached_tokens(usage: &serde_json::Map<String, Value>) -> u32 {
    usage
        .get("prompt_tokens_details")
        .and_then(|d| d.get("cached_tokens"))
        .and_then(|v| v.as_u64())
        .or_else(|| usage.get("cached_tokens").and_then(|v| v.as_u64()))
        .unwrap_or(0) as u32
}

pub type GenerateStream = Pin<Box<dyn Stream<Item = GenerateEvent> + Send>>;

#[async_trait]
pub trait ContentGenerator: Send + Sync {
    /// Produce a stream of events for one LLM turn.
    ///
    /// # Observability contract
    ///
    /// An implementation that talks to a real network endpoint **must** report
    /// its traffic through [`observe`], at three points:
    ///
    /// 1. [`observe::tap_request`] before sending the request body.
    /// 2. [`observe::tap_response_head`] once the response status is known.
    /// 3. [`observe::tap_response_chunk`] for every chunk received.
    ///
    /// This is not optional bookkeeping. cosh-ng terminates TLS in-process via
    /// rustls, so an external observer can read nothing off the wire and these
    /// calls are the only way LLM traffic becomes visible; a provider that skips
    /// them silently contributes no token accounting, and nothing fails loudly to
    /// say so. See `provider::observe` for why the taps exist and
    /// `openai_compat`/`sysom` for the two existing call patterns.
    ///
    /// Implementations backed by fixtures rather than a network (such as
    /// `MockProvider`) must **not** tap: doing so would report test data as real
    /// traffic.
    async fn generate(
        &self,
        messages: &[Message],
        tools: &[ToolDeclaration],
        config: &GenerateConfig,
    ) -> Result<GenerateStream, String>;

    /// Produce a stream for one LLM turn under the task's retry context.
    ///
    /// A provider that retries transient failures uses `retry` to bound each
    /// wait to the task deadline and to report it; [`generate`](Self::generate)
    /// is the same request without that context. The default ignores `retry`,
    /// so a provider that wraps another one must override this method and
    /// forward the context, or the wrapped provider retries without a deadline
    /// or wait records.
    async fn generate_with_retry(
        &self,
        messages: &[Message],
        tools: &[ToolDeclaration],
        config: &GenerateConfig,
        _retry: &RetryContext,
    ) -> Result<GenerateStream, String> {
        self.generate(messages, tools, config).await
    }

    fn cancel(&self);

    /// Whether the history sent back must include assistant reasoning.
    fn replays_reasoning(&self) -> bool {
        false
    }

    /// Context window guaranteed by this provider for the selected model.
    fn model_context_window(&self, _model: &str) -> Option<u64> {
        None
    }

    /// Login generation this provider's credential source is bound to, if any.
    fn auth_generation(&self) -> Option<u64> {
        None
    }

    /// Local history domain of this provider's OAuth login, if any.
    fn auth_domain(&self) -> Option<&str> {
        None
    }
}
