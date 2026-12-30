#![forbid(unsafe_code)]
//! Offline external Provider messages and view contracts.
//!
//! This library neither runs commands nor authenticates an Adapter or Provider.
//! A successful check yields candidate effects, never a Core receipt or proof of
//! adoption. Trusted Hosts retain execution, budget and audit responsibilities.

mod approval_input;
mod exact_input;
mod gate;
mod identity;
mod parsing;
mod protocol;
pub mod view;

pub use approval_input::approval_input_matches;
pub use gate::{EventGate, GateKind, MutationSlot};
pub use identity::{IdentityContext, LinuxProcess, Provenance};
pub use parsing::parse as decode_json;
pub use protocol::{
    Description, Outcome, Protocol, ProviderEvidence, Reply, Request, ValidatedConfig,
};

/// Experimental external protocol, separate from Core's canonical wire records.
pub const VERSION: &str = "aw-provider/v1alpha2";
/// Maximum encoded request or response size; Hosts may impose a smaller limit.
pub const MAX_MESSAGE_BYTES: usize = 1024 * 1024;
/// Maximum JSON nesting depth, including opaque private and native values.
pub const MAX_DEPTH: usize = 32;
/// Bundled request schema for Provider implementers and offline tooling.
pub const REQUEST_SCHEMA: &str = include_str!("../schemas/request-v1alpha2.schema.json");
/// Bundled response schema; correlation and effect checks also require a request.
pub const RESPONSE_SCHEMA: &str = include_str!("../schemas/response-v1alpha2.schema.json");

/// Terminal states that release resources reserved by a tool approval.
#[derive(Clone, Copy, Debug, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ReleaseOutcome {
    /// The presenter rejected the request.
    Denied,
    /// The caller, presenter or approval snapshot is no longer available.
    Cancelled,
    /// The approval deadline elapsed.
    Expired,
}

/// Errors omit message bodies, configuration values and untrusted diagnostics.
#[derive(Debug, thiserror::Error)]
pub enum Error {
    /// A message or capability relationship violates the protocol.
    #[error("invalid AW Provider contract: {0}")]
    Invalid(&'static str),
    /// Bundled schemas could not be compiled without external resources.
    #[error("invalid bundled AW Provider schema")]
    InvalidSchema,
    /// A Provider advertised a different process protocol version.
    #[error("AW Provider protocol version mismatch (expected {VERSION})")]
    VersionMismatch,
    /// A valid, correlated Provider error; it is not a successful policy block.
    #[error("AW Provider reported a method failure")]
    ProviderFailure {
        /// Validated machine code, retained for caller-controlled diagnostics.
        code: String,
    },
}
