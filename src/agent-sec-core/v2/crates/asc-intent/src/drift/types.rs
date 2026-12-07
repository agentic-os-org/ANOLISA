//! Task state and evidence for intent drift checks.

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

/// Bounded projection supplied by the caller, without identities, authority tokens or raw logs.
#[derive(Debug, Serialize, Deserialize)]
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
#[derive(Debug, Serialize, Deserialize)]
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
#[derive(Debug, Serialize, Deserialize)]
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
#[derive(Debug, Serialize, Deserialize)]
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
#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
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
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DriftResult {
    /// Semantic judgment.
    pub label: Label,
    /// Short explanation from the model or validator.
    pub reason: String,
    /// Verifiable evidence for a decisive judgment, or null on abstention.
    pub evidence: Option<Evidence>,
}
