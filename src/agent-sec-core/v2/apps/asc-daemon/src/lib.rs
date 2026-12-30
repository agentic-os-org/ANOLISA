//! Process bootstrap and composition root for the `AgentSecCore` V2 daemon.
//!
//! The binary installs PAP handlers with a root-managed authorization policy
//! and the `SQLite` Policy Repository. Scan lifecycle output uses
//! explicitly configured durable audit sinks and independent telemetry.

#![forbid(unsafe_code)]

mod actions;
mod intent;
pub use intent::intent_from_environment;
/// Trusted runtime authorization policy loading.
pub mod authorization;
mod host_cgroup;
mod kubernetes;
mod scope_discovery;
pub use scope_discovery::{ScopeDiscoveryJob, ScopeDiscoveryRegistry};
mod bootstrap;
pub use actions::{scan_application, skill_application, skill_task_scope};
mod cli;
/// Secret-gateway composition.
pub mod gateway;
mod reconciliation;
/// The security-event `SQLite` retention background service.
pub mod retention;
mod runtime;
mod signals;

pub use bootstrap::{BootstrapConfig, BootstrapError, default_service_config, serve};
pub use cli::{Cli, CliError, ParseOutcome};
pub use reconciliation::{
    FilePolicyBackend, start_policy_reconciliation_with_backend,
    start_policy_reconciliation_with_client, start_policy_reconciliation_with_gateway,
};
pub use retention::{
    RETENTION_JOIN_TIMEOUT, RetentionPass, RetentionReport, RetentionSchedule, RetentionTask,
    run_startup_catchup,
};
pub use runtime::{RuntimeError, run_with_shutdown_timeout};
pub use signals::{ProcessSignals, SignalError};

mod skill_worker;
/// Authenticated `SkillFS` integration owned by the daemon process.
pub mod skillfs;
pub use skill_worker::SkillWorker;
