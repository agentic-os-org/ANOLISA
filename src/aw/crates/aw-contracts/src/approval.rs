//! Single-use approval of a held logical tool call. The execution owner retains
//! the pending snapshot and authenticates and consumes its response once.

pub mod acp;
mod json_snapshot;

use crate::{canonical, require, Error, Registry};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;

/// Wire version shared by the request and response.
pub const VERSION: &str = "aw-approval/v1alpha1";

/// Source of a single-use approval.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum ApprovalEvent {
    /// An admitted pre-tool step requested approval.
    #[serde(rename = "tool.before")]
    ToolBefore,
    /// The native framework requested permission.
    #[serde(rename = "permission.request")]
    PermissionRequest,
}

/// Owner-captured logical call as presented to the user.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ApprovalToolCall {
    /// Native identifier within the session.
    pub tool_call_id: String,
    /// Tool name at the approval boundary.
    pub name: String,
    /// Original framework name when available.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub native_name: Option<String>,
    /// Exact JSON text, including quotes for string-valued native inputs.
    pub raw_input_json: String,
    /// Effective absolute directory, or explicit null for directory-independent tools.
    #[serde(deserialize_with = "Option::deserialize")]
    pub cwd: Option<String>,
    /// Native permission categories and requested values, when available.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub requested_permissions: Option<BTreeMap<String, Vec<String>>>,
}

/// Wire fields of one pending call. Validate incoming wire data with the registry.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ApprovalRequest {
    /// Contract revision.
    pub version: String,
    /// Fresh identifier allocated by the execution owner.
    pub request_id: String,
    /// Hook that suspended this call.
    pub event: ApprovalEvent,
    /// AW instance holding the call.
    pub instance_id: String,
    /// Native session that owns the call.
    pub session_id: String,
    /// Digest of the configuration admitted for this call.
    pub config_revision: String,
    /// Snapshot captured before waiting.
    pub tool_call: ApprovalToolCall,
    /// Machine-readable policy or native reason, when available.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason_code: Option<String>,
    /// Explanation suitable for the presenter, when available.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    /// Exclusive deadline in Unix milliseconds.
    pub expires_at_ms: u64,
}

/// Decision returned by the authenticated presenter.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalDecision {
    /// Resume the held call subject to native authorization.
    AllowOnce,
    /// Stop this call.
    RejectOnce,
    /// End the pending request without a selection.
    Cancelled,
}

/// Host response correlated to an owner-held request.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ApprovalResponse {
    /// Contract revision.
    pub version: String,
    /// Identifier from the presented request.
    pub request_id: String,
    /// User decision for this call.
    pub decision: ApprovalDecision,
}

fn native_input(request: &Value) -> Result<Value, Error> {
    let snapshot = request["toolCall"]["rawInputJson"]
        .as_str()
        .ok_or(Error::InvalidDocument)?;
    json_snapshot::parse(snapshot)
}

impl Registry {
    /// Decodes the checked wire envelope for an AW presenter or execution owner.
    ///
    /// # Errors
    /// Rejects invalid request fields and invalid native input snapshots.
    pub fn validate_approval_request(&self, request: &Value) -> Result<ApprovalRequest, Error> {
        self.validate("approval-request-v1alpha1", request)?;
        native_input(request)?;
        ApprovalRequest::deserialize(request).map_err(|_| Error::InvalidDocument)
    }

    /// Validates a request and hashes its exact snapshot for Service or audit.
    ///
    /// # Errors
    /// Rejects invalid envelopes or malformed, oversized or ambiguous native input.
    pub fn approval_request_digest(&self, request: &Value) -> Result<String, Error> {
        let bytes = self.validated_bytes("approval-request-v1alpha1", request)?;
        native_input(request)?;
        Ok(canonical::digest(&bytes))
    }

    /// Checks an answer against the owner's pending request and exclusive deadline.
    ///
    /// # Errors
    /// Rejects invalid messages, mismatched identifiers and expired requests.
    pub fn approval_outcome(
        &self,
        request: &Value,
        response: &Value,
        now_ms: u64,
    ) -> Result<ApprovalDecision, Error> {
        self.validate("approval-request-v1alpha1", request)?;
        native_input(request)?;
        self.validate("approval-response-v1alpha1", response)?;
        let reply = ApprovalResponse::deserialize(response).map_err(|_| Error::InvalidDocument)?;
        require(
            request["requestId"] == reply.request_id,
            "approval response does not identify the pending request",
        )?;
        require(
            request["expiresAtMs"]
                .as_u64()
                .is_some_and(|end| now_ms < end),
            "approval request expired",
        )?;
        Ok(reply.decision)
    }
}
