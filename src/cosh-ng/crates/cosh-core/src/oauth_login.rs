//! Private browser login task admission.

use serde_json::json;
use std::io::Write;

#[cfg(any(target_os = "linux", target_os = "macos", test))]
mod task;

#[cfg(any(target_os = "linux", target_os = "macos", test))]
static TASK_CANCEL: std::sync::OnceLock<tokio::sync::watch::Sender<bool>> =
    std::sync::OnceLock::new();

pub(crate) const LIVE_ADMITTED: bool = cfg!(all(
    feature = "oauth-pre",
    any(target_os = "linux", target_os = "macos")
));

pub(crate) fn cancel_active_task() -> bool {
    #[cfg(any(target_os = "linux", target_os = "macos", test))]
    if let Some(cancel) = TASK_CANCEL.get() {
        return cancel.send(true).is_ok();
    }
    false
}

fn emit(value: serde_json::Value) {
    let mut out = std::io::stdout();
    let _ = writeln!(out, "{value}");
    let _ = out.flush();
}

fn local_login_available() -> bool {
    cfg!(any(target_os = "linux", target_os = "macos"))
        && std::env::var_os("SSH_CONNECTION").is_none()
        && std::env::var_os("SSH_TTY").is_none()
}

pub(crate) async fn run_private(workspace: &std::path::Path) {
    #[cfg(test)]
    if task::fixture_available() {
        task::run(workspace).await;
        return;
    }
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    if LIVE_ADMITTED && local_login_available() {
        task::run(workspace).await;
        return;
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    let _ = workspace;
    let code = if local_login_available() {
        "Cosh.OAuth.Unavailable"
    } else {
        "Cosh.OAuth.BrowserUnavailable"
    };
    emit(json!({"phase":"failed","code":code}));
}

#[cfg(test)]
mod tests {
    #[test]
    fn remote_session_cannot_start_browser_login() {
        let _lock = crate::sls::tests::ENV_TEST_MUTEX
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        let _ssh = crate::sls::tests::EnvVarGuard::set("SSH_CONNECTION", "synthetic-remote");
        assert!(!super::local_login_available());
        assert_eq!(
            super::LIVE_ADMITTED,
            cfg!(all(
                feature = "oauth-pre",
                any(target_os = "linux", target_os = "macos")
            ))
        );
    }
}
