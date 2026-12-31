//! Restrict a program and its children with a static Landlock file access policy.

#![forbid(unsafe_code)]

#[cfg(target_os = "linux")]
mod launch;
#[cfg(target_os = "linux")]
mod policy;
#[cfg(target_os = "linux")]
mod projection;
#[cfg(target_os = "linux")]
mod report;

#[cfg(target_os = "linux")]
pub use launch::{Launch, ProbeReport, exec, exec_best_effort, open_status_pipe, probe};
#[cfg(target_os = "linux")]
pub use report::{
    Decision, Diagnostic, DiagnosticKind, FailureStage, Installation, KernelLimitation, Mode,
    Operation, ProjectedRule, Report, ReportError,
};

#[cfg(target_os = "linux")]
const MAX_PATHS: usize = 512;

/// Failure to prepare the policy, install the ruleset, or execute the target.
#[derive(Debug, thiserror::Error)]
pub enum LandlockError {
    /// The input or launch configuration is invalid or has no applicable file rules.
    #[error("{0}")]
    Invalid(String),
    /// Strict projection cannot guarantee all of the Cedar file restrictions.
    #[cfg(target_os = "linux")]
    #[error("cannot fully project Landlock file restrictions:\n{0}")]
    UnenforcedRestrictions(String),
    /// A Cedar policy failed the shared schema or syntax checks.
    #[error(transparent)]
    Cedar(#[from] asc_policy_cedar::CedarError),
    /// A Cedar source envelope could not be decoded.
    #[cfg(target_os = "linux")]
    #[error(transparent)]
    Json(#[from] serde_json::Error),
    /// The required kernel ruleset could not be installed in full.
    #[cfg(target_os = "linux")]
    #[error("cannot fully enforce Landlock ruleset: {0}")]
    Kernel(String),
    /// Querying the kernel's Landlock ABI failed.
    #[cfg(target_os = "linux")]
    #[error("cannot fully enforce Landlock ruleset: {message}")]
    AbiQuery {
        /// Description of the observed Landlock status.
        message: &'static str,
        /// Error returned by the ABI query syscall.
        #[source]
        source: std::io::Error,
    },
    /// A Landlock operation failed while preparing or applying the ruleset.
    #[cfg(target_os = "linux")]
    #[error("cannot fully enforce Landlock ruleset: {0}")]
    Ruleset(#[from] landlock::RulesetError),
    /// A filesystem or process-control operation failed.
    #[cfg(target_os = "linux")]
    #[error(transparent)]
    Io(#[from] std::io::Error),
    /// A Linux filesystem operation failed.
    #[cfg(target_os = "linux")]
    #[error(transparent)]
    Fs(#[from] rustix::io::Errno),
}

#[cfg(target_os = "linux")]
fn invalid(message: impl std::fmt::Display) -> LandlockError {
    LandlockError::Invalid(message.to_string())
}

#[cfg(target_os = "linux")]
fn validate_path(path: &str) -> Result<(), LandlockError> {
    if !path.starts_with('/')
        || path.contains(['\0', '*', '?', '[', ']', '{', '}', '\\'])
        || (path != "/" && path.ends_with('/'))
        || path.contains("//")
        || path.split('/').any(|part| matches!(part, "." | ".."))
    {
        return Err(invalid(format!(
            "expected a canonical absolute path: {path}"
        )));
    }
    Ok(())
}
