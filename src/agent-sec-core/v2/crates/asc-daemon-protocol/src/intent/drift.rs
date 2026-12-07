//! Versioned daemon request envelope for the intent drift check.

use serde::{Deserialize, Serialize};

/// Request schema for checking a caller-supplied task and effective action.
pub const REQUEST_VERSION: &str = "asc.intent.drift.request.v2";

/// Versioned request enclosing the task state for the intent drift check.
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DriftParams<State> {
    /// Version of this request schema.
    pub format_version: String,
    /// The task and effective action state.
    pub state: State,
}
