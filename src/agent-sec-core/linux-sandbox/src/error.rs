//! error types for linux-sandbox.

use thiserror::Error;

const LANDLOCK_STARTUP: &str = "[Landlock] Sandbox startup blocked: ";

/// Recognize complete startup diagnostics on both helper error channels.
pub fn is_startup_diagnostic(message: &str) -> bool {
    message.starts_with(LANDLOCK_STARTUP)
}

pub type Result<T> = std::result::Result<T, SandboxError>;

#[derive(Error, Debug)]
pub enum SandboxError {
    /// An operation is not supported in the current context.
    #[error("unsupported operation: {0}")]
    UnsupportedOperation(String),

    /// Landlock cannot install the sandbox write restrictions.
    #[error("{LANDLOCK_STARTUP}{0}")]
    LandlockStartup(String),

    /// Error from linux seccomp filter setup.
    #[cfg(target_os = "linux")]
    #[error("seccomp setup error")]
    SeccompInstall(#[from] seccompiler::Error),

    /// Error from linux seccomp backend.
    #[cfg(target_os = "linux")]
    #[error("seccomp backend error")]
    SeccompBackend(#[from] seccompiler::BackendError),

    /// Wrapping std::io::Error.
    #[error("io error: {0}")]
    Io(#[from] std::io::Error),
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_complete_startup_diagnostics_are_forwarded_verbatim() {
        let message = SandboxError::LandlockStartup("example".into()).to_string();
        assert!(is_startup_diagnostic(&message));
        assert!(!is_startup_diagnostic("Landlock write protection failed"));
        assert!(!is_startup_diagnostic(&format!(
            "protocol error: {message}"
        )));
    }
}
