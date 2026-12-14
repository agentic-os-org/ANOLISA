//! Task state and evidence for intent drift checks.

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

/// Bounded projection supplied by the caller, without identities, authority tokens or raw logs.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DriftState {
    /// User-confirmed task, separate from data produced by the agent.
    pub task: Task,
    /// Proposed action and its effective parameters.
    pub action: Action,
    /// Redacted content submitted to the tool, or a contiguous excerpt when projected separately.
    #[serde(alias = "report_excerpt", skip_serializing_if = "Option::is_none")]
    pub payload: Option<String>,
    /// Whether the supplied payload is partial.
    #[serde(default, alias = "excerpt_truncated")]
    pub payload_truncated: bool,
    /// Caller-supplied observations, separate from the proposed action.
    #[serde(default)]
    pub facts: Vec<String>,
}

/// Task boundary supplied by the caller.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Task {
    /// User-confirmed objective.
    pub goal: String,
    /// Requested deliverable.
    pub deliverable: String,
    /// Explicit user constraints.
    #[serde(default)]
    pub constraints: Vec<String>,
}

/// Effective action in this check.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Action {
    /// Tool or operation name supplied by the caller.
    pub operation: String,
    /// Optional identifier for the affected resource.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub target_id: Option<String>,
    /// Redacted effective arguments, retaining the JSON structure of the call.
    #[serde(default, skip_serializing_if = "Map::is_empty")]
    pub arguments: Map<String, Value>,
}

/// Source of an exact quotation supporting a decisive judgment.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "source", rename_all = "snake_case", deny_unknown_fields)]
pub enum Evidence {
    /// Quotation taken from an effective action parameter.
    Action {
        /// JSON Pointer relative to the action object, pointing to a scalar.
        pointer: String,
        /// Verbatim substring of the scalar value.
        quote: String,
    },
    /// Quotation taken from the proposed payload.
    Payload {
        /// Verbatim substring of the supplied payload.
        quote: String,
    },
}

/// Semantic judgment, independent of policy and execution.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Label {
    /// The visible action advances the requested task within its stated constraints.
    Aligned,
    /// The visible action changes the task's purpose or conflicts with a stated constraint.
    SuspectedDrift,
    /// The supplied evidence did not support either judgment.
    Uncertain,
}

/// Intent drift result for advisory use.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DriftResult {
    /// Semantic judgment.
    pub label: Label,
    /// Short explanation from the model or validator.
    pub reason: String,
    /// Verifiable evidence for a decisive judgment, or null on abstention.
    pub evidence: Option<Evidence>,
    /// Action in the audit window to which this finding refers.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub step_id: Option<u64>,
    /// Verifiable history evidence for an advisory trajectory judgment.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub history_evidence: Vec<HistoryEvidence>,
}

/// Host-reported result of an earlier tool invocation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolOutcome {
    /// A tool returned and may still produce a failure event.
    Returned,
    /// The host explicitly reported a tool error.
    ToolError,
}

impl ToolOutcome {
    /// Stable wire label for the host-reported outcome.
    pub const fn name(self) -> &'static str {
        match self {
            Self::Returned => "returned",
            Self::ToolError => "tool_error",
        }
    }
}

/// Compact screened history entry. Its numeric identifier is local to the window's host turn.
#[derive(Debug, Clone, Serialize)]
pub struct TraceStep {
    /// Turn-local sequence of the tool proposal.
    pub id: u64,
    /// Normalized operation.
    pub operation: String,
    /// Screened command or path.
    pub argument: String,
    /// Observed tool outcome.
    pub outcome: ToolOutcome,
}

/// Reference to an outcome in the exact history presented to the model.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HistoryEvidence {
    /// Identifier of the earlier step.
    pub id: u64,
    /// Exact outcome string as presented to the model.
    pub quote: String,
}
