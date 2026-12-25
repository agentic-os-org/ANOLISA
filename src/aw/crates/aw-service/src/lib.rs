//! Linux local service for prepared Providers, shared event lifetimes and durable metadata.
//! Native Adapters supply capabilities and retain scheduling and effect adoption.

mod audit;
mod client;
pub mod deadline;
mod endpoint;
mod ipc;
mod runtime;
mod server;
mod wire;

pub mod agentsight;
pub mod audit_export;
pub mod inspect;
pub mod launch_service;
pub mod public_projection;

pub use client::Client;
pub use endpoint::connect_same_user;
pub use runtime::process::Process as ProcessIdentity;
pub use server::Server;
pub use wire::{
    Availability, Binding, CallbackWindow, Capabilities, EventHandle, Identity, LifecyclePhase,
    Operation, RegistrationCommand, RegistrationHandle, RegistrationKey, RegistrationOwner,
    RegistrationRequest, Request, Response, ResultStatus, RunOutcome, SdkControl, SdkIntent,
    REGISTRATION_VERSION, SDK_CONTROL_VERSION, SDK_VERSION, SESSION_HOOK_VERSION, VERSION,
};

/// Maximum applicable enabled steps across all events in one service binding.
pub const MAX_STEPS_PER_BINDING: usize = 64;

/// Service boundary failure; remote messages contain only stable error codes.
#[derive(Debug, thiserror::Error)]
pub enum Error {
    /// Local transport, filesystem or operating-system failure.
    #[error("AW service I/O: {0}")]
    Io(#[from] std::io::Error),
    /// Static desired configuration was rejected before service startup.
    #[error(transparent)]
    Configuration(#[from] aw_config::Error),
    /// Client or server contract validation failed.
    #[error("AW service: {0}")]
    Rejected(String),
    /// A rejected operation has durable evidence even though no result was returned.
    #[error("AW service: {code} (audit {audit_key})")]
    Attempt {
        /// Stable rejection code.
        code: String,
        /// Queryable durable attempt key.
        audit_key: String,
    },
}

pub(crate) type Result<T> = std::result::Result<T, Error>;

pub(crate) fn rejected(code: &str) -> Error {
    Error::Rejected(code.into())
}
