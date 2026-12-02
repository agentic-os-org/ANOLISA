use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use super::super::contract::OAuthError;

pub(super) fn browser_program() -> Option<&'static str> {
    if std::env::var_os("SSH_CONNECTION").is_some() || std::env::var_os("SSH_TTY").is_some() {
        return None;
    }
    #[cfg(target_os = "macos")]
    {
        Some("/usr/bin/open")
    }
    #[cfg(target_os = "linux")]
    {
        (std::env::var_os("DISPLAY").is_some() || std::env::var_os("WAYLAND_DISPLAY").is_some())
            .then_some("xdg-open")
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    {
        None
    }
}

pub(super) fn run_handoff_with_cancel(
    program: &str,
    url: &str,
    deadline: Instant,
    cancel: Option<tokio::sync::watch::Receiver<bool>>,
) -> Result<(), OAuthError> {
    let cancelled = || cancel.as_ref().is_some_and(|cancel| *cancel.borrow());
    if cancelled() {
        return Err(OAuthError::Cancelled);
    }
    if Instant::now() >= deadline {
        return Err(OAuthError::CallbackTimeout);
    }
    let mut child = Command::new(program)
        .arg(url)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| OAuthError::BrowserUnavailable)?;
    let result = loop {
        if cancelled() {
            break Err(OAuthError::Cancelled);
        }
        if Instant::now() >= deadline {
            break Err(OAuthError::BrowserUnavailable);
        }
        match child.try_wait() {
            Ok(Some(status)) if status.success() => break Ok(()),
            Ok(Some(_)) | Err(_) => break Err(OAuthError::BrowserUnavailable),
            Ok(None) => std::thread::sleep(Duration::from_millis(20)),
        }
    };
    if child.try_wait().ok().flatten().is_none() {
        let _ = child.kill();
    }
    let _ = child.wait();
    result
}
