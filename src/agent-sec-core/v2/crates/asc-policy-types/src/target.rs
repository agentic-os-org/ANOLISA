//! Minimal target Adapter result and dispatchable plan contracts.

use serde::{Deserialize, Serialize};

/// Result of translating one complete immutable Binding snapshot.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TranslationOutcome {
    /// The Adapter produced a target plan that passed its static translation checks.
    Translated(TargetBindingPlan),
    /// A usable plan with source-level omissions for this target.
    Partial(TargetBindingPlan, Vec<crate::binding::SkippedStatement>),
    /// The target deterministically cannot express the Binding safely.
    Rejected(TranslationRejection),
}

/// Opaque target-specific Binding payload.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct TargetBindingPlan {
    /// Versioned target format understood by the matching target Client.
    pub format: String,
    /// Exact bytes retained with the Client's prepared request before any
    /// target mutation. Side-effect-free preparation may precede persistence.
    pub content: Vec<u8>,
}

/// Deterministic semantic rejection produced by a functioning Adapter.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TranslationRejection {
    /// Stable, specific code suitable for status projection and logs.
    pub code: String,
}

/// Internal Adapter failure distinct from a deterministic translation rejection.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
#[error("target Adapter failed with code {code}")]
pub struct AdapterFault {
    /// Stable internal failure code.
    pub code: String,
}

/// Stable endpoint/configuration reference plus Client-owned cleanup input.
/// Credentials must never be included. Identity equality uses route and id.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct TargetRef {
    pub route: String,
    pub id: String,
    pub cleanup: Vec<u8>,
}

impl TargetRef {
    pub fn same_identity(&self, other: &Self) -> bool {
        self.route == other.route && self.id == other.id
    }
}

/// Presence is evidence, not a live remote-state probe.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum Presence {
    Unknown,
    Present,
    Absent,
}

/// Exact, replayable, non-secret bytes returned by the Client.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct PreparedApply {
    pub target: TargetRef,
    pub format: String,
    pub content: Vec<u8>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum FailureKind {
    Retryable,
    Rejected,
}

/// Only bounded machine codes cross this boundary; no remote body or DSL.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Failure {
    pub kind: FailureKind,
    #[serde(deserialize_with = "deserialize_failure_code")]
    pub code: String,
}

impl Failure {
    /// The pinned file policy has been replaced; only withdrawal is allowed.
    pub const FILE_REVISION_SUPERSEDED: &str = "FILE_REVISION_SUPERSEDED";

    /// The enforcer could not verify the target instance during this attempt.
    pub const AGENTSIGHT_TARGET_IDENTITY_UNAVAILABLE: &str =
        "AGENTSIGHT_TARGET_IDENTITY_UNAVAILABLE";

    /// The queue declined the notification before a backend attempt started.
    #[must_use]
    pub fn is_queue_rejection(&self) -> bool {
        matches!(
            self.code.as_str(),
            "RECONCILE_QUEUE_FULL" | "RECONCILE_QUEUE_STOPPED"
        )
    }

    /// A competing installation may be gone at the next verified observation.
    /// Unlike a general retry, this never authorizes withdrawal of an older revision.
    #[must_use]
    pub fn is_target_conflict(&self) -> bool {
        matches!(
            self.code.as_str(),
            "AGENTSIGHT_BINDING_CONFLICT"
                | "AGENTSIGHT_CGROUP_BINDING_CONFLICT"
                | "AGENTSIGHT_REGISTRATION_CONFLICT"
        )
    }

    /// Whether a new reconciliation budget can succeed without changing the Policy.
    #[must_use]
    pub fn is_recoverable(&self) -> bool {
        let code = self.code.as_str();
        self.kind == FailureKind::Retryable
            || self.is_queue_rejection()
            || matches!(
                code,
                "RECONCILE_RETRY_EXHAUSTED"
                    // The same persisted target can succeed after the operator repairs the host.
                    | "AGENTSIGHT_AUTHENTICATION_FAILED"
                    | "AGENTSIGHT_ENDPOINT_MISMATCH"
                    | "AGENTSIGHT_INVALID_BASE_URL"
            )
            // The kernel interface or local state directory can become writable again.
            || (code.starts_with("LUA_LSM_") && code.ends_with("_PERMISSION_DENIED"))
    }

    pub fn new(kind: FailureKind, code: &str) -> Self {
        Self {
            kind,
            code: failure_code(code).to_owned(),
        }
    }
}

fn failure_code(code: &str) -> &str {
    if (1..=96).contains(&code.len())
        && code
            .bytes()
            .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_')
    {
        code
    } else {
        "RECONCILE_INTERNAL_ERROR"
    }
}

// Stored failures can predate normalization at the producer.
fn deserialize_failure_code<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<String, D::Error> {
    let code = String::deserialize(deserializer)?;
    Ok(failure_code(&code).to_owned())
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Observation {
    pub target: TargetRef,
    pub presence: Presence,
}

/// A failure may still contain useful confirmations from a partial operation.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct DeploymentReport {
    pub observations: Vec<Observation>,
    pub error: Option<Failure>,
}
