//! Transport-independent daemon identity, authorization, and PAP orchestration.

#![forbid(unsafe_code)]

mod authorization;
pub use asc_policy_types::denial::Denial;
pub use authorization::{
    AuthorizationError, AuthorizationEvaluator, AuthorizationReceiptSink, AuthorizationService,
};
mod observability;
pub use observability::{ObservabilityService, ObservabilitySink, ObservabilityWriteError};
mod action;
mod gateway;
pub use gateway::{GatewayAdministration, GatewayFailure, GatewayFailureKind};
mod identity;
pub mod intent;
pub use action::ActionService;
mod pap;
pub mod scope_discovery;

pub use identity::{
    PeerCredentials, Principal, PrincipalPolicy, PrincipalPolicyError, PrincipalRole,
    RootManagedPrincipalPolicy,
};
pub use pap::{
    EnqueueError, NotFoundResource, PolicyAdministration, PolicyAdministrationError,
    PolicyInputError, ResourcePage,
};

/// Authorized, transport-independent query services and persistence ports.
pub mod query;
