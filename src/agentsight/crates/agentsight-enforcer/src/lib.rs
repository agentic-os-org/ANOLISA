//! Privileged enforcement service for AgentSight.

#[cfg(feature = "actplane")]
mod actplane;
mod backend;
#[cfg(feature = "cgroup-file-guard")]
pub mod cgroup_file_guard;
pub mod cgroup_object_channel;
#[cfg(feature = "cgroup-file-guard")]
pub mod cgroup_runtime;
#[cfg(any(feature = "actplane", feature = "mock-backend"))]
mod event_hub;
#[cfg(feature = "mock-backend")]
mod mock;
mod service;
pub mod session_control;
#[cfg(feature = "cgroup-session-guard")]
pub mod session_guard;

#[cfg(feature = "actplane")]
pub use actplane::{ActPlaneBackend, compile_credential_exfiltration_policy};
pub use backend::{BackendError, EnforcementBackend, SubscriberClass};
#[cfg(any(feature = "actplane", feature = "mock-backend"))]
pub use event_hub::EventHub;
#[cfg(feature = "mock-backend")]
pub use mock::MockBackend;
pub use service::{EnforcerService, ServiceError};
