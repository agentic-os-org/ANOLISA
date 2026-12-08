use asc_foundation_types::ResourceId;
use asc_policy_types::authoring::{PolicySource, source_serde};
use serde::{Deserialize, Serialize};

/// Create one Policy with a server-generated identity.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct CreatePolicyParams {
    /// Human-readable Policy name.
    pub policy_name: String,
    /// Complete authored Policy intent.
    #[serde(with = "source_serde")]
    pub template: PolicySource,
}

/// Update one existing Policy identity.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct UpdatePolicyParams {
    /// Existing Policy identity.
    pub policy_id: ResourceId,
    /// Human-readable Policy name.
    pub policy_name: String,
    /// Complete authored Policy intent.
    #[serde(with = "source_serde")]
    pub template: PolicySource,
}
