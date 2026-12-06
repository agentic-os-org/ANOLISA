//! ATIF v1.7 data models — shared trajectory schema crate.
//!
//! Ported from AgentOpt's `atif/models.rs` (the authoritative ATIF v1.7
//! implementation). Schema follows:
//! <https://github.com/harbor-framework/harbor/blob/main/rfcs/0001-trajectory-format.md>
//!
//! This is a leaf crate (serde/serde_json only) and the single ATIF data model
//! for the workspace: the log collector (`agentsight-trajectory-collector`) and
//! the eBPF export path (`agentsight::atif`) both produce these types.

use serde::{Deserialize, Serialize};
use std::collections::HashMap;

pub const ATIF_SCHEMA_VERSION: &str = "ATIF-v1.7";

// ---------------------------------------------------------------------------
// ToolCall
// ---------------------------------------------------------------------------

/// A tool/function invocation made by the agent.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolCall {
    pub tool_call_id: String,
    pub function_name: String,
    #[serde(default)]
    pub arguments: serde_json::Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub extra: Option<HashMap<String, serde_json::Value>>,
}

// ---------------------------------------------------------------------------
// SubagentTrajectoryRef
// ---------------------------------------------------------------------------

/// Reference to a delegated subagent trajectory (ATIF v1.7).
///
/// Resolution: `trajectory_id` matches an embedded entry in the parent's
/// `subagent_trajectories` array; `trajectory_path` points at an external file.
/// At least one MUST be set. `session_id` is informational only (run-scoped).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SubagentTrajectoryRef {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub trajectory_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub trajectory_path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub extra: Option<HashMap<String, serde_json::Value>>,
}

// ---------------------------------------------------------------------------
// ObservationResult & Observation
// ---------------------------------------------------------------------------

/// Key under which a provider's out-of-band tool-failure flag is preserved in
/// [`ObservationResult::extra`]. ATIF has no typed status field, and folding the
/// flag into `content` would force consumers to re-derive failure by matching
/// error words in free text — which misfires on successful calls whose output
/// merely mentions "error".
pub const EXTRA_IS_ERROR: &str = "is_error";

/// Marks a system step as the complete prompt for the next request, replacing
/// prior system instructions. Unmarked system steps remain additive messages.
pub const EXTRA_SYSTEM_PROMPT_SNAPSHOT: &str = "system_prompt_snapshot";

/// Marks the start of a complete request's non-system context in [`Step::extra`].
/// Clear accumulated user, assistant and tool-result history before this step;
/// system instructions follow their separate snapshot convention. Replayed
/// messages carry [`Step::is_copied_context`] and do not represent new executions.
/// Without this marker, documents retain incremental conversation semantics.
pub const EXTRA_REQUEST_CONTEXT_SNAPSHOT: &str = "request_context_snapshot";

/// The outcome a tool-result envelope declares, when it declares one.
///
/// Providers disagree about how to spell the out-of-band failure flag: Anthropic
/// writes `is_error`, real agent traces carry the camelCase `isError`, and some
/// tools report `success` or an `error` status instead. Reading only one
/// spelling leaves the others indistinguishable from "declared nothing", which
/// [`ObservationResult::is_error`] documents as *unknown* — not as success — so
/// every consumer falls back to scanning free text for error words and a
/// successful call whose output merely mentions "no such file or directory"
/// turns into a reported failure.
///
/// Precedence: an explicit flag first, then `success`, and an `error` status
/// wins over either polarity — a payload that says `is_error: false` and
/// `status: error` contradicts itself, and both directions resolve towards the
/// failure. The interruption detector and the grader still hold their own
/// inline copies of this precedence and agree with it today; routing them
/// through this function is left to a follow-up so this change stays additive.
///
/// Returns `None` when the envelope declares nothing.
pub fn declared_tool_failure(envelope: &serde_json::Value) -> Option<bool> {
    let status_is_error = envelope
        .get("status")
        .and_then(|value| value.as_str())
        .is_some_and(|status| status.eq_ignore_ascii_case("error"));

    if let Some(is_error) = envelope
        .get(EXTRA_IS_ERROR)
        .or_else(|| envelope.get("isError"))
        .and_then(|value| value.as_bool())
    {
        return Some(is_error || status_is_error);
    }

    if let Some(success) = envelope.get("success").and_then(|value| value.as_bool()) {
        return Some(!success || status_is_error);
    }

    status_is_error.then_some(true)
}

/// The `extra` map carrying a declared outcome, both polarities.
///
/// `false` is written as well as `true`: [`ObservationResult::is_error`] reads an
/// absent key as unknown, so dropping the negative polarity hands consumers a
/// flag-less payload and lets the text heuristic re-judge a call the provider
/// already declared successful.
pub fn is_error_extra(is_error: bool) -> HashMap<String, serde_json::Value> {
    HashMap::from([(
        EXTRA_IS_ERROR.to_string(),
        serde_json::Value::Bool(is_error),
    )])
}

/// Whether two identifiers name the same tool call.
///
/// Comparison first accepts the original identifiers case-insensitively. It
/// collapses `_` and `-` only when exactly one side contains a separator, which
/// covers the measured `call_cb113b8e…` → `callcb113b8e…` echo without merging
/// distinct IDs that both use punctuation (`call_a-1` vs `call_a_1`).
pub fn same_call_id(a: &str, b: &str) -> bool {
    if a.eq_ignore_ascii_case(b) {
        return true;
    }

    let has_separator = |s: &str| s.contains(['_', '-']);
    if has_separator(a) == has_separator(b) {
        return false;
    }

    let normalized = |s: &str| -> String {
        s.chars()
            .filter(|c| *c != '_' && *c != '-')
            .flat_map(char::to_lowercase)
            .collect()
    };
    normalized(a) == normalized(b)
}

/// Resolve an echoed tool-call ID against the original IDs in its scope.
///
/// An exact ID takes precedence over tolerant echoes. Without an exact match,
/// return an owner only when all matching candidates name the same original ID.
/// Repeated occurrences of that ID are allowed; distinct aliases are ambiguous.
/// Empty echoes and empty candidate IDs do not identify a call.
pub fn resolve_call_id<'a>(
    echo: &str,
    candidates: impl IntoIterator<Item = &'a str>,
) -> Option<&'a str> {
    if echo.is_empty() {
        return None;
    }
    let mut owner = None;
    let mut ambiguous = false;
    for candidate in candidates {
        if candidate == echo {
            return Some(candidate);
        }
        if !candidate.is_empty() && same_call_id(candidate, echo) {
            if owner.is_some_and(|previous| previous != candidate) {
                ambiguous = true;
            }
            owner = Some(candidate);
        }
    }
    if ambiguous {
        None
    } else {
        owner
    }
}

/// A single observation result from a tool call or action.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ObservationResult {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source_call_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub content: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub subagent_trajectory_ref: Option<Vec<SubagentTrajectoryRef>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub extra: Option<HashMap<String, serde_json::Value>>,
}

impl ObservationResult {
    /// Whether the tool call behind this result failed, as reported by the
    /// provider.
    ///
    /// `None` means the provider reported nothing, which is **not** the same as
    /// success — callers must treat it as unknown rather than passing.
    pub fn is_error(&self) -> Option<bool> {
        self.extra.as_ref()?.get(EXTRA_IS_ERROR)?.as_bool()
    }
}

/// Environment feedback/results after actions.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Observation {
    #[serde(default)]
    pub results: Vec<ObservationResult>,
}

// ---------------------------------------------------------------------------
// Metrics & FinalMetrics
// ---------------------------------------------------------------------------

/// LLM operational metrics for a single step.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Metrics {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prompt_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub completion_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cached_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cost_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub logprobs: Option<Vec<f64>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub completion_token_ids: Option<Vec<u64>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prompt_token_ids: Option<Vec<u64>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub extra: Option<HashMap<String, serde_json::Value>>,
}

/// Aggregate metrics for the entire trajectory.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FinalMetrics {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub total_prompt_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub total_completion_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub total_cached_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub total_cost_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub total_steps: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub extra: Option<HashMap<String, serde_json::Value>>,
}

// ---------------------------------------------------------------------------
// Agent
// ---------------------------------------------------------------------------

/// Agent configuration.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Agent {
    pub name: String,
    #[serde(default = "default_version")]
    pub version: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model_name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_definitions: Option<Vec<serde_json::Value>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub extra: Option<HashMap<String, serde_json::Value>>,
}

fn default_version() -> String {
    "unknown".into()
}

// ---------------------------------------------------------------------------
// Step
// ---------------------------------------------------------------------------

/// Allowed `source` values for a Step.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum StepSource {
    System,
    User,
    Agent,
}

impl StepSource {
    /// Wire representation, matching the `lowercase` serde renaming.
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::System => "system",
            Self::User => "user",
            Self::Agent => "agent",
        }
    }
}

/// Derived, multi-label classification of a [`Step`] for querying.
///
/// Not part of the ATIF wire format: `source` alone cannot express tool or
/// reasoning activity (both live *inside* an agent step), so these labels are
/// computed from the typed step fields by [`Step::categories`]. A single step
/// may carry several labels — an agent step can reason and call tools at once.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum StepCategory {
    UserInput,
    System,
    AgentMessage,
    Thinking,
    ToolCall,
    ToolResult,
}

impl StepCategory {
    /// Every category, in the order surfaced to API clients.
    pub const ALL: [StepCategory; 6] = [
        Self::UserInput,
        Self::System,
        Self::AgentMessage,
        Self::Thinking,
        Self::ToolCall,
        Self::ToolResult,
    ];

    /// Wire representation, matching the `snake_case` serde renaming.
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::UserInput => "user_input",
            Self::System => "system",
            Self::AgentMessage => "agent_message",
            Self::Thinking => "thinking",
            Self::ToolCall => "tool_call",
            Self::ToolResult => "tool_result",
        }
    }

    /// Parses a query-parameter token; `None` for an unknown category so
    /// callers can reject it rather than silently returning wrong results.
    pub fn parse(s: &str) -> Option<Self> {
        match s.trim() {
            "user_input" => Some(Self::UserInput),
            "system" => Some(Self::System),
            "agent_message" => Some(Self::AgentMessage),
            "thinking" => Some(Self::Thinking),
            "tool_call" => Some(Self::ToolCall),
            "tool_result" => Some(Self::ToolResult),
            _ => None,
        }
    }
}

/// Flatten a step message to the text consumers read.
///
/// ATIF v1.6+ types `StepObject.message` as `String | Array<ContentPart>`, the
/// array form being how a multimodal step carries its text and attachments. The
/// in-repo producers always write the string form, but the format is
/// interoperable, so a document from another producer — or a hand-written one —
/// used to fail the whole parse with "invalid type: sequence, expected a
/// string", losing every step rather than flattening one field. Non-string
/// values are flattened to their JSON text, the same result the analyzer-side
/// reader (`agentsight-opt`'s `de_step_message`) produces, so every reader of
/// this schema accepts the same documents.
///
/// An explicit `null` message means the producer recorded no text, not the
/// four-character string "null"; flatten it to the empty string, which is what
/// the analyzer-side reader's `None` conveys.
fn flatten_message(value: serde_json::Value) -> (String, bool) {
    match value {
        serde_json::Value::Null => (String::new(), false),
        serde_json::Value::String(text) => (text, false),
        other @ serde_json::Value::Array(_) => (other.to_string(), true),
        other => (other.to_string(), false),
    }
}

/// A single step in an ATIF trajectory.
#[derive(Debug, Clone, Serialize)]
pub struct Step {
    pub step_id: usize,
    pub source: StepSource,
    pub message: String,
    /// `true` when `message` was deserialized from a JSON array (ATIF v1.6+
    /// `Array<ContentPart>`), so callers can distinguish an empty or
    /// injected-only structured array (`[]`, `[{"type":"text",...}]`) from a
    /// literal user string containing `"[]"`.
    #[serde(skip)]
    pub message_is_content_parts: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub timestamp: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model_name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reasoning_effort: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reasoning_content: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_calls: Option<Vec<ToolCall>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub observation: Option<Observation>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub metrics: Option<Metrics>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub extra: Option<HashMap<String, serde_json::Value>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub llm_call_count: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub is_copied_context: Option<bool>,
}

impl<'de> Deserialize<'de> for Step {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        #[derive(Deserialize)]
        struct RawStep {
            step_id: usize,
            source: StepSource,
            #[serde(default)]
            message: serde_json::Value,
            timestamp: Option<String>,
            model_name: Option<String>,
            reasoning_effort: Option<serde_json::Value>,
            reasoning_content: Option<String>,
            tool_calls: Option<Vec<ToolCall>>,
            observation: Option<Observation>,
            metrics: Option<Metrics>,
            extra: Option<HashMap<String, serde_json::Value>>,
            llm_call_count: Option<u64>,
            is_copied_context: Option<bool>,
        }

        let raw = RawStep::deserialize(deserializer)?;
        let (message, message_is_content_parts) = flatten_message(raw.message);
        Ok(Self {
            step_id: raw.step_id,
            source: raw.source,
            message,
            message_is_content_parts,
            timestamp: raw.timestamp,
            model_name: raw.model_name,
            reasoning_effort: raw.reasoning_effort,
            reasoning_content: raw.reasoning_content,
            tool_calls: raw.tool_calls,
            observation: raw.observation,
            metrics: raw.metrics,
            extra: raw.extra,
            llm_call_count: raw.llm_call_count,
            is_copied_context: raw.is_copied_context,
        })
    }
}

impl Step {
    /// Derived query labels for this step; see [`StepCategory`].
    ///
    /// Multi-label by design: an agent step that reasons and then calls a tool
    /// yields `agent_message`/`thinking`/`tool_call` together, so filtering on
    /// any one of them finds it. Labels are emitted in [`StepCategory::ALL`]
    /// order for stable output.
    pub fn categories(&self) -> Vec<StepCategory> {
        let mut out = Vec::new();
        match self.source {
            StepSource::User => out.push(StepCategory::UserInput),
            StepSource::System => out.push(StepCategory::System),
            StepSource::Agent => {
                // Blank agent turns (pure tool dispatch, empty completion)
                // carry no message worth surfacing as `agent_message`.
                if !self.message.trim().is_empty() {
                    out.push(StepCategory::AgentMessage);
                }
            }
        }
        if self.has_reasoning() {
            out.push(StepCategory::Thinking);
        }
        if self.has_tool_calls() {
            out.push(StepCategory::ToolCall);
        }
        if self.has_observation() {
            out.push(StepCategory::ToolResult);
        }
        out
    }

    /// Whether this step carries non-blank reasoning content.
    pub fn has_reasoning(&self) -> bool {
        self.reasoning_content
            .as_ref()
            .is_some_and(|r| !r.trim().is_empty())
    }

    /// Whether this step dispatched at least one tool call.
    pub fn has_tool_calls(&self) -> bool {
        self.tool_calls.as_ref().is_some_and(|tc| !tc.is_empty())
    }

    /// Whether this step carries at least one observation result.
    ///
    /// An `Observation` with an empty `results` vector conveys nothing, so it
    /// does not count as a tool result.
    pub fn has_observation(&self) -> bool {
        self.observation
            .as_ref()
            .is_some_and(|o| !o.results.is_empty())
    }

    /// Names of the functions invoked by this step, in call order.
    pub fn tool_names(&self) -> Vec<&str> {
        self.tool_calls
            .as_deref()
            .unwrap_or_default()
            .iter()
            .map(|tc| tc.function_name.as_str())
            .collect()
    }
}

// ---------------------------------------------------------------------------
// Trajectory (root)
// ---------------------------------------------------------------------------

/// Root-level ATIF trajectory object.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AtifTrajectory {
    #[serde(default = "default_schema_version")]
    pub schema_version: String,
    pub agent: Agent,
    #[serde(default)]
    pub steps: Vec<Step>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub trajectory_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub notes: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub final_metrics: Option<FinalMetrics>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub continued_trajectory_ref: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub subagent_trajectories: Option<Vec<AtifTrajectory>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub extra: Option<HashMap<String, serde_json::Value>>,
}

fn default_schema_version() -> String {
    ATIF_SCHEMA_VERSION.into()
}

impl AtifTrajectory {
    /// Serialize with absent optional fields omitted and JSON payloads preserved.
    ///
    /// # Errors
    /// Returns a `serde_json` error if serialization fails.
    pub fn to_json_value(&self) -> serde_json::Result<serde_json::Value> {
        serde_json::to_value(self)
    }

    /// Validate step_id sequences (1-based, contiguous) in this trajectory and
    /// in every embedded subagent trajectory.
    ///
    /// Each trajectory numbers its own steps from 1, so a child is validated
    /// independently of its parent and siblings.
    ///
    /// # Errors
    /// Returns a message describing the first out-of-sequence step. Nested
    /// failures name the trajectory that owns the step.
    pub fn validate_step_ids(&self) -> Result<(), String> {
        self.validate_step_ids_in("")
    }

    fn validate_step_ids_in(&self, context: &str) -> Result<(), String> {
        for (i, step) in self.steps.iter().enumerate() {
            if step.step_id != i + 1 {
                return Err(format!(
                    "{context}Step at index {} has step_id={}, expected {}",
                    i,
                    step.step_id,
                    i + 1
                ));
            }
        }
        for (index, child) in self.subagent_trajectories.iter().flatten().enumerate() {
            let label = match child.trajectory_id.as_deref() {
                Some(id) if !id.trim().is_empty() => id.to_string(),
                _ => format!("#{index}"),
            };
            child.validate_step_ids_in(&format!("{context}Subagent trajectory {label}: "))?;
        }
        Ok(())
    }
}

// ---------------------------------------------------------------------------
// Validator
// ---------------------------------------------------------------------------

/// Validate an ATIF trajectory from a JSON string.
///
/// # Errors
/// Returns a message on parse failure, schema mismatch, or bad step ids.
pub fn validate_trajectory_str(json: &str) -> Result<AtifTrajectory, String> {
    let data: serde_json::Value = serde_json::from_str(json).map_err(|e| e.to_string())?;
    let trajectory: AtifTrajectory =
        serde_json::from_value(data).map_err(|e| format!("Schema validation failed: {e}"))?;
    trajectory.validate_step_ids()?;
    Ok(trajectory)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn minimal_trajectory() -> AtifTrajectory {
        AtifTrajectory {
            schema_version: ATIF_SCHEMA_VERSION.into(),
            agent: Agent {
                name: "qoder".into(),
                version: "unknown".into(),
                model_name: Some("qwen-max".into()),
                tool_definitions: None,
                extra: None,
            },
            steps: vec![Step {
                step_id: 1,
                source: StepSource::User,
                message: "hello".into(),
                timestamp: Some("2026-07-25T00:00:00Z".into()),
                model_name: None,
                reasoning_effort: None,
                reasoning_content: None,
                tool_calls: None,
                observation: None,
                metrics: None,
                extra: None,
                llm_call_count: None,
                is_copied_context: None,
                message_is_content_parts: false,
            }],
            session_id: Some("s-1".into()),
            trajectory_id: None,
            notes: None,
            final_metrics: None,
            continued_trajectory_ref: None,
            subagent_trajectories: None,
            extra: None,
        }
    }

    #[test]
    fn declared_failure_reads_every_spelling_and_lets_error_status_win() {
        // The three spellings the pipeline serves, both polarities. A missing
        // answer is None (unknown), never an implicit success.
        let cases = [
            (serde_json::json!({"is_error": true}), Some(true)),
            (serde_json::json!({"is_error": false}), Some(false)),
            (serde_json::json!({"isError": true}), Some(true)),
            (serde_json::json!({"isError": false}), Some(false)),
            (serde_json::json!({"success": false}), Some(true)),
            (serde_json::json!({"success": true}), Some(false)),
            (serde_json::json!({"status": "error"}), Some(true)),
            (serde_json::json!({"status": "ERROR"}), Some(true)),
            (serde_json::json!({"status": "complete"}), None),
            (serde_json::json!({"content": "done"}), None),
        ];
        for (payload, expected) in cases {
            assert_eq!(
                declared_tool_failure(&payload),
                expected,
                "payload {payload}"
            );
        }

        // An explicit success contradicted by an error status resolves towards
        // the failure, matching the detector and the grader.
        assert_eq!(
            declared_tool_failure(&serde_json::json!({"is_error": false, "status": "error"})),
            Some(true)
        );
        assert_eq!(
            declared_tool_failure(&serde_json::json!({"success": true, "status": "error"})),
            Some(true)
        );
    }

    #[test]
    fn is_error_extra_keeps_the_success_polarity() {
        for flag in [true, false] {
            let extra = is_error_extra(flag);
            assert_eq!(
                extra.get(EXTRA_IS_ERROR),
                Some(&serde_json::Value::Bool(flag))
            );
        }
        // `false` must be written rather than omitted: absent means unknown,
        // and the text heuristic would re-judge a declared success.
        assert!(is_error_extra(false).contains_key(EXTRA_IS_ERROR));
    }

    #[test]
    fn call_id_matching_only_tolerates_one_sided_separator_loss() {
        assert!(same_call_id("CALL_abc", "call_ABC"));
        assert!(same_call_id("call_47ad96", "call47ad96"));
        assert!(same_call_id("call47ad96", "call-47ad96"));

        assert!(!same_call_id("call_a-1", "call_a_1"));
        assert!(!same_call_id("call-a-b", "call_a_b"));
        assert!(!same_call_id("call_abc", "call_def"));
    }

    #[test]
    fn schema_version_constant() {
        assert_eq!(ATIF_SCHEMA_VERSION, "ATIF-v1.7");
    }

    #[test]
    fn explicit_null_message_is_absent_not_the_text_null() {
        // A producer that serializes an absent message as JSON null must not
        // hand consumers the four-character string "null", which would read as
        // a fabricated user turn and be written back on the next round trip.
        let json = r#"{
            "agent": {"name": "a"},
            "steps": [{"step_id": 1, "source": "user", "message": null}]
        }"#;
        let traj: AtifTrajectory = serde_json::from_str(json).expect("null message parses");
        assert_eq!(traj.steps[0].message, "");

        let round_trip = serde_json::to_value(&traj).expect("trajectory serializes");
        assert_eq!(round_trip["steps"][0]["message"], "");
    }

    #[test]
    fn serialize_skips_none_fields() {
        let traj = minimal_trajectory();
        let json = serde_json::to_string(&traj).unwrap();
        assert!(!json.contains("trajectory_id"));
        assert!(!json.contains("reasoning_content"));
        assert!(json.contains("\"source\":\"user\""));
    }

    #[test]
    fn roundtrip_and_validate() {
        let traj = minimal_trajectory();
        let json = serde_json::to_string(&traj).unwrap();
        let parsed = validate_trajectory_str(&json).unwrap();
        assert_eq!(parsed.schema_version, ATIF_SCHEMA_VERSION);
        assert_eq!(parsed.session_id.as_deref(), Some("s-1"));
        assert_eq!(parsed.steps.len(), 1);
    }

    /// ATIF v1.6+ types `StepObject.message` as `String | Array<ContentPart>`,
    /// the array form being how a multimodal step carries its text and
    /// attachments. In-repo producers write the string form, but the format is
    /// interoperable: a document from another producer used to fail the whole
    /// parse with "invalid type: sequence, expected a string", losing every
    /// step of the trajectory rather than flattening one field.
    #[test]
    fn accepts_the_content_part_message_union() {
        let json = r#"{
            "schema_version": "ATIF-v1.7",
            "session_id": "s-union",
            "agent": {"name": "qoder", "version": "unknown"},
            "steps": [{
                "step_id": 1,
                "source": "user",
                "timestamp": "2026-01-01T00:00:00Z",
                "message": [
                    {"type": "text", "text": "What is in this image?"},
                    {"type": "image", "source": {"media_type": "image/png", "path": "a.png"}}
                ]
            }]
        }"#;
        let parsed =
            validate_trajectory_str(json).expect("the v1.6+ content-part message must validate");
        assert!(
            parsed.steps[0].message.contains("What is in this image?"),
            "the text part must survive the flattening: {:?}",
            parsed.steps[0].message
        );
    }

    /// The string form stays the canonical shape: it parses untouched and is
    /// what serialization writes back, so consumers never re-encode a document
    /// they only read.
    #[test]
    fn the_string_message_writes_back_unchanged() {
        let mut traj = minimal_trajectory();
        traj.steps[0].message = "plain text".into();
        let json = serde_json::to_string(&traj).unwrap();
        assert!(json.contains(r#""message":"plain text""#));
        let parsed = validate_trajectory_str(&json).unwrap();
        assert_eq!(parsed.steps[0].message, "plain text");
    }

    #[test]
    fn validate_rejects_bad_step_ids() {
        let mut traj = minimal_trajectory();
        traj.steps[0].step_id = 5;
        assert!(traj.validate_step_ids().is_err());
    }

    fn atif_json(trajectory_id: &str, step_ids: &[u64], subagents: &[String]) -> String {
        let steps = step_ids
            .iter()
            .map(|id| format!(r#"{{"step_id": {id}, "source": "user", "message": "synthetic"}}"#))
            .collect::<Vec<_>>()
            .join(", ");
        let children = if subagents.is_empty() {
            String::new()
        } else {
            format!(r#", "subagent_trajectories": [{}]"#, subagents.join(", "))
        };
        format!(
            r#"{{"schema_version": "ATIF-v1.7", "session_id": "synthetic-run",
                "trajectory_id": "{trajectory_id}",
                "agent": {{"name": "fixture", "version": "fixture"}},
                "steps": [{steps}]{children}}}"#
        )
    }

    /// A root sequence that is valid says nothing about the sequences embedded
    /// under it: the SDK imports and consumes subagent trajectories as ordinary
    /// trajectories, so a child that starts at 2 has to be rejected too.
    #[test]
    fn validate_rejects_a_child_that_does_not_start_at_one() {
        let json = atif_json("parent", &[1], &[atif_json("child", &[2], &[])]);
        let error = validate_trajectory_str(&json).expect_err("a child starting at 2 must fail");
        assert!(
            error.contains("child"),
            "the error must name the offending trajectory: {error}"
        );
    }

    #[test]
    fn validate_rejects_a_grandchild_gap() {
        let grandchild = atif_json("grandchild", &[1, 3], &[]);
        let child = atif_json("child", &[1], &[grandchild]);
        let json = atif_json("parent", &[1], &[child]);
        let error = validate_trajectory_str(&json).expect_err("a grandchild gap must fail");
        assert!(
            error.contains("grandchild"),
            "the error must name the offending trajectory: {error}"
        );
    }

    #[test]
    fn validate_rejects_an_invalid_later_sibling() {
        let json = atif_json(
            "parent",
            &[1],
            &[
                atif_json("first", &[1], &[]),
                atif_json("second", &[1, 2, 4], &[]),
            ],
        );
        let error = validate_trajectory_str(&json).expect_err("the later sibling must fail");
        assert!(
            error.contains("second"),
            "the error must name the offending trajectory: {error}"
        );
    }

    #[test]
    fn validate_accepts_nested_and_independently_numbered_trajectories() {
        let grandchild = atif_json("grandchild", &[1], &[]);
        let json = atif_json(
            "parent",
            &[1, 2],
            &[
                atif_json("child", &[1, 2], &[grandchild]),
                atif_json("sibling", &[1, 2, 3], &[]),
            ],
        );
        validate_trajectory_str(&json).expect("each trajectory numbers its own steps from 1");
    }

    #[test]
    fn json_value_omits_unset_metadata_and_roundtrips() {
        let value = minimal_trajectory().to_json_value().unwrap();
        assert!(value.get("trajectory_id").is_none());
        assert!(value["agent"].get("tool_definitions").is_none());
        assert!(value["steps"][0].get("reasoning_content").is_none());
        let parsed = validate_trajectory_str(&value.to_string()).unwrap();
        assert_eq!(parsed.steps[0].message, "hello");
        assert_eq!(parsed.session_id.as_deref(), Some("s-1"));
    }

    // ─── Derived step categories ─────────────────────────────────────────

    /// A bare step with everything optional left unset.
    fn bare_step(source: StepSource) -> Step {
        Step {
            step_id: 1,
            source,
            message: String::new(),
            timestamp: None,
            model_name: None,
            reasoning_effort: None,
            reasoning_content: None,
            tool_calls: None,
            observation: None,
            metrics: None,
            extra: None,
            llm_call_count: None,
            is_copied_context: None,
            message_is_content_parts: false,
        }
    }

    fn tool_call(name: &str) -> ToolCall {
        ToolCall {
            tool_call_id: "tc-1".into(),
            function_name: name.into(),
            arguments: serde_json::json!({}),
            extra: None,
        }
    }

    #[test]
    fn category_user_input() {
        let mut step = bare_step(StepSource::User);
        step.message = "list files".into();
        assert_eq!(step.categories(), vec![StepCategory::UserInput]);
    }

    #[test]
    fn category_system() {
        let mut step = bare_step(StepSource::System);
        step.message = "you are a helpful assistant".into();
        assert_eq!(step.categories(), vec![StepCategory::System]);
    }

    #[test]
    fn category_agent_message() {
        let mut step = bare_step(StepSource::Agent);
        step.message = "Only a.txt exists.".into();
        assert_eq!(step.categories(), vec![StepCategory::AgentMessage]);
    }

    #[test]
    fn category_thinking() {
        let mut step = bare_step(StepSource::Agent);
        step.reasoning_content = Some("need to run ls".into());
        assert_eq!(step.categories(), vec![StepCategory::Thinking]);
    }

    #[test]
    fn category_tool_call() {
        let mut step = bare_step(StepSource::Agent);
        step.tool_calls = Some(vec![tool_call("bash")]);
        assert_eq!(step.categories(), vec![StepCategory::ToolCall]);
        assert_eq!(step.tool_names(), vec!["bash"]);
    }

    #[test]
    fn category_tool_result() {
        let mut step = bare_step(StepSource::User);
        step.observation = Some(Observation {
            results: vec![ObservationResult {
                source_call_id: Some("tc-1".into()),
                content: Some(serde_json::json!("a.txt")),
                subagent_trajectory_ref: None,
                extra: None,
            }],
        });
        // A tool result arrives on a user-role turn, so both labels apply.
        assert_eq!(
            step.categories(),
            vec![StepCategory::UserInput, StepCategory::ToolResult]
        );
    }

    #[test]
    fn categories_are_multi_label() {
        let mut step = bare_step(StepSource::Agent);
        step.message = "Let me check.".into();
        step.reasoning_content = Some("need to run ls".into());
        step.tool_calls = Some(vec![tool_call("bash"), tool_call("read")]);
        assert_eq!(
            step.categories(),
            vec![
                StepCategory::AgentMessage,
                StepCategory::Thinking,
                StepCategory::ToolCall,
            ]
        );
        assert_eq!(step.tool_names(), vec!["bash", "read"]);
    }

    #[test]
    fn blank_agent_message_is_not_a_category() {
        let mut step = bare_step(StepSource::Agent);
        step.message = "   \n\t ".into();
        step.tool_calls = Some(vec![tool_call("bash")]);
        // Pure tool dispatch: no readable message, so no `agent_message`.
        assert_eq!(step.categories(), vec![StepCategory::ToolCall]);
    }

    #[test]
    fn blank_reasoning_is_not_thinking() {
        let mut step = bare_step(StepSource::Agent);
        step.message = "done".into();
        step.reasoning_content = Some("  ".into());
        assert_eq!(step.categories(), vec![StepCategory::AgentMessage]);
        assert!(!step.has_reasoning());
    }

    #[test]
    fn empty_collections_are_not_categories() {
        let mut step = bare_step(StepSource::Agent);
        step.message = "done".into();
        step.tool_calls = Some(Vec::new());
        step.observation = Some(Observation {
            results: Vec::new(),
        });
        // Present-but-empty conveys nothing.
        assert_eq!(step.categories(), vec![StepCategory::AgentMessage]);
        assert!(!step.has_tool_calls());
        assert!(!step.has_observation());
        assert!(step.tool_names().is_empty());
    }

    #[test]
    fn category_parse_roundtrip() {
        for category in StepCategory::ALL {
            assert_eq!(StepCategory::parse(category.as_str()), Some(category));
        }
        assert_eq!(
            StepCategory::parse(" tool_call "),
            Some(StepCategory::ToolCall)
        );
        assert_eq!(StepCategory::parse("assistant"), None);
        assert_eq!(StepCategory::parse(""), None);
    }

    #[test]
    fn category_wire_names_match_serde() {
        // `as_str` must agree with the snake_case serde renaming, since clients
        // filter using the values they see in responses.
        for category in StepCategory::ALL {
            let json = serde_json::to_string(&category).unwrap();
            assert_eq!(json, format!("\"{}\"", category.as_str()));
        }
    }

    #[test]
    fn step_source_wire_names_match_serde() {
        for source in [StepSource::System, StepSource::User, StepSource::Agent] {
            let json = serde_json::to_string(&source).unwrap();
            assert_eq!(json, format!("\"{}\"", source.as_str()));
        }
    }
}

#[cfg(test)]
mod resolution_tests {
    use super::resolve_call_id;
    #[test]
    fn exact_ids_win_in_either_iteration_order() {
        for ids in [["call_x", "callx"], ["callx", "call_x"]] {
            assert_eq!(resolve_call_id("callx", ids), Some("callx"));
        }
        assert_eq!(resolve_call_id("CALL", ["call", "CALL"]), Some("CALL"));
    }
    #[test]
    fn only_unique_nonempty_aliases_can_resolve() {
        assert_eq!(resolve_call_id("callx", ["call_x", "call-x"]), None);
        assert_eq!(
            resolve_call_id("callx", ["call_x", "call_x"]),
            Some("call_x")
        );
        assert_eq!(resolve_call_id("", [""]), None);
        assert_eq!(resolve_call_id("unknown", ["call_x"]), None);
    }

    #[test]
    fn message_is_content_parts_distinguishes_array_from_literal_json_string() {
        let literal_empty_array: super::Step =
            serde_json::from_str(r#"{"step_id": 1, "source": "user", "message": "[]"}"#).unwrap();
        assert_eq!(literal_empty_array.message, "[]");
        assert!(!literal_empty_array.message_is_content_parts);

        let actual_empty_array: super::Step =
            serde_json::from_str(r#"{"step_id": 2, "source": "user", "message": []}"#).unwrap();
        assert_eq!(actual_empty_array.message, "[]");
        assert!(actual_empty_array.message_is_content_parts);

        let structured_parts: super::Step = serde_json::from_str(
            r#"{"step_id": 3, "source": "user", "message": [{"type":"text","text":"hi"}]}"#,
        )
        .unwrap();
        assert!(structured_parts.message_is_content_parts);
        let serialized = serde_json::to_string(&structured_parts).unwrap();
        assert!(
            !serialized.contains("message_is_content_parts"),
            "runtime flag must stay skipped on serialization: {serialized}"
        );
    }
}
