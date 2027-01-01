//! Trusted PDP provenance retained by the daemon for authorization receipts.

use serde::Serialize;

use crate::identifiers::{ResourceId, Revision};

/// A Cedar statement is unique only within its original policy revision.
#[derive(Debug, PartialEq, Eq, Serialize)]
pub struct DenialRule {
    /// The request view evaluated by Cedar.
    pub action: &'static str,
    /// PAP policy identity.
    pub policy_id: ResourceId,
    /// Content revision of the policy.
    pub revision: Revision,
    /// Cedar parser ID before selection and namespacing.
    pub statement_id: String,
    /// Optional audit label, excluded from decisions and local user event views.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rule_id: Option<String>,
}

/// The daemon pairs this evidence with the decision's reason and policy version.
#[derive(Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "reason_code", rename_all = "snake_case")]
pub enum Denial {
    /// One or more determining forbids overrode any permits.
    ExplicitForbid {
        /// Each determining rule and the action it blocked.
        matched_rules: Vec<DenialRule>,
        /// Additional references beyond the receipt budget.
        omitted_rules: usize,
    },
    /// No grant for a required permission or any alternative invocation view.
    MissingPermission {
        /// Any of these actions could satisfy the missing grant.
        actions: &'static [&'static str],
    },
    /// Evaluation failed closed. Failed rules did not establish a match.
    EvaluationError {
        /// Statements for which Cedar reported an evaluation error.
        failed_rules: Vec<DenialRule>,
        /// Additional references beyond the receipt budget.
        omitted_rules: usize,
    },
    /// The launch sandbox cannot enforce the requested policy.
    UnsupportedProjection,
    /// Command replacements conflict or cannot form a valid launch.
    InvalidTransform,
    /// The requested execution constraints prevent launch.
    ExecutionRestriction,
}
