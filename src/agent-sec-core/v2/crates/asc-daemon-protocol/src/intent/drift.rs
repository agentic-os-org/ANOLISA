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

/// Correlation supplied by the hook. It is retained locally and excluded from model input.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ObservationContext {
    /// Native adapter name.
    pub host: String,
    /// Native conversation identifier.
    pub session_id: String,
    /// Native action identifier if available.
    pub tool_use_id: Option<String>,
    /// Revision of the task snapshot used for this action.
    pub task_revision: String,
}

impl ObservationContext {
    /// Checks the metadata placed in the local history.
    pub fn is_valid(&self) -> bool {
        matches!(self.host.as_str(), "cosh" | "qoder")
            && identifier(&self.session_id)
            && self.tool_use_id.as_deref().is_none_or(identifier)
            && self.task_revision.len() == 64
            && self
                .task_revision
                .bytes()
                .all(|byte| byte.is_ascii_hexdigit())
    }

    /// Checks Cosh per-turn metadata before it can be used as a journal key.
    pub fn is_cosh_turn(&self, run_id: &str) -> bool {
        self.host == "cosh" && self.is_valid() && identifier(run_id)
    }
}

fn identifier(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.' | b':'))
}

/// Enqueues a screened task and action for background observation.
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ObserveParams<State> {
    /// Shared drift state schema version.
    pub format_version: String,
    /// Screened task and action snapshot.
    pub state: State,
    /// Owner-local correlation metadata.
    pub context: ObservationContext,
}

/// Response after admission to the bounded observation queue.
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ObservationAccepted {
    /// Server-generated identifier used to retrieve the result.
    pub observation_id: String,
}

/// Owner-scoped observation lookup.
#[derive(Debug, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ObservationsParams {
    /// Restrict the lookup to one observation.
    pub observation_id: Option<String>,
    /// Restrict the lookup to a native session.
    pub session_id: Option<String>,
}

/// Lifecycle status of an admitted observation.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum ObservationStatus<Judgment> {
    /// The worker has yet to finish the check.
    Pending,
    /// The check finished, including evidence reconciliation.
    Complete {
        /// Time waiting for worker capacity.
        queue_ms: u64,
        /// Time in the worker after dequeue.
        check_ms: u64,
        /// Advisory semantic judgment.
        result: Judgment,
    },
    /// No judgment was available.
    Failed {
        /// Stable error category.
        code: String,
    },
}

/// Entry in the caller's bounded, daemon-local observation history.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Observation<Judgment> {
    /// Server-generated observation identifier.
    pub observation_id: String,
    /// Native correlation supplied by the caller.
    pub context: ObservationContext,
    /// Trajectory lane, omitted for legacy observations.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trajectory_check: Option<TrajectoryCheck>,
    /// Scope and retained steps of a post-action audit.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub audit_window: Option<AuditCoverage>,
    /// Whether this pre-action result has a locally verified conflict.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub verified_conflict: bool,
    /// Current outcome.
    #[serde(flatten)]
    pub outcome: ObservationStatus<Judgment>,
}

/// The evidence scope of a post-action review.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AuditCoverage {
    /// Last journal event at the window cutoff.
    pub through_sequence: u64,
    /// Earlier returned reads as (proposal, receipt) pairs. Paths remain private.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub prior_reads: Vec<(u64, u64)>,
    /// Proposal sequences and the native outcomes known at the cutoff.
    pub steps: Vec<AuditReceipt>,
    /// Some observed actions or outcomes were omitted or unavailable.
    pub incomplete: bool,
}

/// The host outcome recorded for a step included in an audit.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AuditReceipt {
    /// Sequence at which the proposal was registered.
    pub id: u64,
    /// Sequence at which the host outcome was reported, when known.
    pub outcome_sequence: Option<u64>,
    /// Host-reported outcome, when known.
    pub outcome: Option<String>,
}

/// Version of the Cosh trajectory event envelope.
pub const TRAJECTORY_VERSION: &str = "asc.intent.trajectory.request.v2";

/// An event from the host hook. Raw tool output is never included.
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TrajectoryParams<State> {
    /// Wire schema version.
    pub format_version: String,
    /// Local task and session correlation.
    pub context: ObservationContext,
    /// The host turn identifier, required for outcome correlation.
    pub run_id: String,
    /// Host working directory used to scope resource comparisons.
    pub cwd: String,
    /// Transition reported by the hook.
    pub event: TrajectoryEvent<State>,
}

/// Supported transitions for one host turn.
#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum TrajectoryEvent<State> {
    /// A screened proposal arrived before the tool ran.
    Proposed {
        /// Digest of the host-reported tool input.
        fingerprint: String,
        /// Screened task and current action.
        state: Box<State>,
        /// Wait for the pre-action judgment before continuing.
        synchronous: bool,
        /// Schedule post-action trajectory audits for this turn.
        audit: bool,
    },
    /// No safe projection was available. Never attach the rejected input.
    Omitted {
        /// Keep audit coverage even if this is the first event.
        audit: bool,
    },
    /// A tool emitted a return or failure event.
    Outcome {
        /// Digest of the host-reported tool input.
        fingerprint: String,
        /// Whether this is the host's explicit failure event.
        failed: bool,
        /// Recover audit intent when the proposal never reached the daemon.
        #[serde(default)]
        audit: bool,
    },
    /// Submit the current audit window at the end of a turn.
    Flush,
}

/// Classification of a trajectory observation.
#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TrajectoryCheck {
    /// Synchronous judgment of one proposed action.
    PreAction,
    /// Asynchronous review of the observed actions in a window.
    Audit,
}

/// Acknowledgement of a local event, optionally carrying a scheduled audit or a pre-action result.
#[derive(Debug, Default, Serialize, Deserialize)]
pub struct TrajectoryReply<Judgment> {
    /// Owner-scoped observation identifier.
    pub observation_id: Option<String>,
    /// Immediate advisory judgment when a pre-action check completed.
    pub result: Option<Judgment>,
    /// The daemon verified an explicit condition and the pending tool effect.
    #[serde(default)]
    pub verified_conflict: bool,
}
