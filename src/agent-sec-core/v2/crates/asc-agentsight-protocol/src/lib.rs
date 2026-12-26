//! `AgentSight` file-protection wire types shared with the file-policy intent.

#![forbid(unsafe_code)]

pub use asc_file_policy::{
    FILE_PROTECTION_POLICY_VERSION, FileProtectionExclusion, FileProtectionExclusionKind,
    FileProtectionPolicy, FileProtectionTarget, FileProtectionTargetKind,
    FileProtectionTopologyMode, FileProtections,
};

/// Schema version for a process-tree Binding plan.
pub const AGENTSIGHT_BINDING_PLAN_SCHEMA_VERSION: u16 = 2;

/// Schema version for a Binding plan with a verified cgroup identity.
pub const AGENTSIGHT_CGROUP_BINDING_PLAN_SCHEMA_VERSION: u16 = 3;

/// Internal plan for one session in a cgroup. It cannot be sent to a cgroup-only endpoint.
pub const AGENTSIGHT_SESSION_BINDING_PLAN_SCHEMA_VERSION: u16 = 4;

/// Media type of the `AgentSight` version-1 file-protection payload.
pub const FILE_PROTECTION_POLICY_MEDIA_TYPE: &str =
    "application/vnd.agentsight.file-protection.v1+json";
