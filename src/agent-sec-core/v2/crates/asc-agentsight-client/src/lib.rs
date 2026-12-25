//! Independent `AgentSight` deployment Client for `AgentSecCore` V2.
//!
//! The Client consumes the versioned target plan emitted by the `AgentSight`
//! Adapter. Process deployments use the server HTTP API. Diagnostics also
//! read live Bindings from the private enforcer socket. Verified Kubernetes
//! containers use the private cgroup control socket. Neither route reads
//! Binding repository state, owns reconciliation, or translates policy snapshots.
//! Its `TargetDeploymentClient` implementation prepares stable requests and
//! wraps AgentSight-specific replacement/partial-result semantics.

#![forbid(unsafe_code)]

mod client;
mod process;
mod transport;

pub use client::{
    AGENTSIGHT_PREPARED_APPLY_FORMAT, AgentSightClient, AgentSightClientError,
    AgentSightClientErrorKind, AgentSightClientFactory, CGROUP_ROUTE, CgroupClient,
    CgroupRegistration, DEFAULT_AGENTSIGHT_ROUTE, DEFAULT_ENFORCER_SOCKET, FileDenial,
    ProcessFileQuery,
};
pub use process::{ProcProcessIdentityResolver, ProcessIdentityError, ProcessIdentityResolver};
pub use transport::{
    AgentSightClientConfigError, AgentSightHttpMethod, AgentSightHttpRequest,
    AgentSightHttpResponse, AgentSightTransport, AgentSightTransportError, UreqAgentSightTransport,
};

/// Default `AgentSight` API root from the integration contract.
pub const DEFAULT_AGENTSIGHT_BASE_URL: &str = "http://127.0.0.1:7396/api";
/// Default `AgentSight` dashboard Bearer-token location.
pub const DEFAULT_AGENTSIGHT_TOKEN_FILE: &str = "/var/log/sysak/.agentsight/.dashboard_token";
/// `AgentSight` enforcement health endpoint relative to the API root.
pub const ENFORCEMENT_HEALTH_PATH: &str = "/enforcement/health";
/// `AgentSight` general enforcement Binding endpoint relative to the API root.
pub const ENFORCEMENT_BINDINGS_PATH: &str = "/enforcement/bindings";
