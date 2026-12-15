//! Guardian receives host context and opaque references, never caller-selected permissions.

use serde::{Deserialize, Serialize};

/// A Cosh prompt scoped to one authenticated owner and run.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Task {
    /// Host session, used only for correlation.
    pub session_id: String,
    /// Fresh identifier created by Cosh before `UserPromptSubmit`.
    pub run_id: String,
    /// Canonical workspace at submission.
    pub cwd: String,
    /// User-supplied task, not retained in receipts.
    pub prompt: String,
}

/// Close only the turn named by this Cosh Stop event.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct End {
    /// Session that submitted the prompt.
    pub session_id: String,
    /// A delayed Stop must leave a newer turn intact.
    pub run_id: String,
}

/// The caller may observe a recommendation or delegate this approval.
#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    /// Leave the existing approval gate in place.
    Shadow,
    /// Apply a positive review to this handoff only.
    Auto,
}

/// Review an already accepted execution plan.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Review {
    /// Cosh session owning the accepted run.
    pub session_id: String,
    /// Opaque identifier of the immutable decision.
    pub decision_id: String,
    /// Host-selected review mode.
    pub mode: Mode,
}

/// Bounded, value-free disposition for the hook and receipt.
#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    /// All local checks and independent review passed.
    ApproveOnce,
    /// The reviewed action must stop. A new plan requires a new decision.
    Deny,
    /// A risk or uncertain user authorization requires confirmation.
    Ask,
    /// The run has no usable task binding.
    NoTask,
    /// Review was unavailable or returned invalid output.
    Unavailable,
}

/// The response must match the exact handoff before the hook can suppress its ask.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewResult {
    /// Reviewed decision.
    pub decision_id: String,
    /// Recommendation only. Shadow mode never applies it.
    pub outcome: Outcome,
}
