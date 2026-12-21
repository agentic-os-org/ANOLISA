use std::io::{BufRead, BufReader, Write};
use std::os::unix::process::CommandExt;
use std::process::Stdio;
use std::time::Duration;

use serde_json::Value;

use super::CoshCoreAdapter;

pub(super) const REGISTRY_READ_TIMEOUT: Duration = Duration::from_secs(5);
pub(super) const REGISTRY_MUTATION_TIMEOUT: Duration = Duration::from_secs(120);
pub(super) const AUTH_CONFIGURE_TIMEOUT: Duration = Duration::from_secs(12);
pub(super) const AUTH_LOGOUT_TIMEOUT: Duration = Duration::from_secs(40);

pub(super) fn guard_auth_params(
    mut params: Value,
    guarded: bool,
) -> Result<Value, RegistryQueryError> {
    if guarded {
        if params.is_null() {
            params = Value::Object(serde_json::Map::new());
        }
        let Some(object) = params.as_object_mut() else {
            return Err(RegistryQueryError::Response {
                message: "auth registry params cannot carry guarded writes".into(),
                code: Some("guarded_writes_unsupported".into()),
                provider_updated: false,
            });
        };
        object.insert("guarded_writes".into(), Value::Bool(true));
    }
    Ok(params)
}

#[cfg(test)]
type ReaderSpawnCheck = fn(u32) -> std::io::Result<()>;

#[cfg(test)]
thread_local! {
    static READER_SPAWN_CHECK: std::cell::Cell<Option<ReaderSpawnCheck>> =
        const { std::cell::Cell::new(None) };
}

#[derive(Debug, Clone, PartialEq, Eq)]
/// Distinguishes registry protocol failures from transport failures.
pub(crate) enum RegistryQueryError {
    /// The request could not produce a valid, correlated registry response.
    Transport(String),
    /// The core returned a valid registry response that rejected the request.
    Response {
        message: String,
        code: Option<String>,
        provider_updated: bool,
    },
}

impl RegistryQueryError {
    /// Preserves the existing string-based adapter API for ordinary callers.
    pub(crate) fn into_message(self) -> String {
        match self {
            Self::Transport(message) | Self::Response { message, .. } => message,
        }
    }
}

impl CoshCoreAdapter {
    /// Routes registry requests through the live core, falling back before a runtime exists.
    pub fn registry_query(
        &self,
        domain: &str,
        action: &str,
        params: Value,
    ) -> Result<Value, String> {
        self.registry_query_classified(domain, action, params)
            .map_err(RegistryQueryError::into_message)
    }

    /// Returns a classified error for callers that may recover transport failures.
    pub(crate) fn registry_query_classified(
        &self,
        domain: &str,
        action: &str,
        mut params: Value,
    ) -> Result<Value, RegistryQueryError> {
        params = guard_auth_params(params, domain == "auth" && self.guarded_auth_writes)?;
        if domain == "auth"
            && matches!(
                action,
                "set_trial_preference"
                    | "state"
                    | "oauth_state"
                    | "oauth_commit_state"
                    | "oauth_login_start"
                    | "oauth_login_cancel"
            )
        {
            return self
                .runtime
                .registry_idle_query(action, params.clone(), || {
                    self.registry_query_short(domain, action, params)
                });
        }
        if domain == "auth" && matches!(action, "activate" | "oauth_logout") {
            return self
                .runtime
                .registry_idle_query(action, params.clone(), || {
                    self.registry_query_short(domain, action, params)
                });
        }
        if domain == "auth" && action == "activate_trial" {
            return self
                .runtime
                .registry_idle_query(action, params.clone(), || {
                    self.registry_query_short(domain, action, params)
                });
        }
        if let Some(result) = self
            .runtime
            .live_registry_query(domain, action, params.clone())
        {
            return result;
        }
        let result = self.registry_query_short(domain, action, params);
        if result.is_ok() {
            self.runtime.note_external_mutation(domain, action);
        }
        result
    }

    /// Schedules a safe-point snapshot reload after an out-of-band MCP
    /// mutation: `cosh-core mcp` subprocesses only touch on-disk state, and
    /// the live core rebuilds MCP tools solely during extension snapshot
    /// rebuilds, so without this the running agent would keep stale tools,
    /// connections, and credentials until the next restart.
    pub(crate) fn note_mcp_mutation(&self) {
        self.runtime.note_external_mutation("extensions", "reload");
    }

    fn registry_query_short(
        &self,
        domain: &str,
        action: &str,
        params: Value,
    ) -> Result<Value, RegistryQueryError> {
        let request_id = format!("reg-{}", std::process::id());
        let request = serde_json::json!({
            "type": "registry_request",
            "request_id": request_id,
            "domain": domain,
            "action": action,
            "params": params,
        });

        let request_json = serde_json::to_string(&request)
            .map_err(|error| RegistryQueryError::Transport(format!("serialize error: {error}")))?;

        let mut command = super::command_with_trusted_startup_path(&self.program);
        command
            .arg("--registry")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .process_group(0);

        // Forward the user's shell cwd so the registry-mode cosh-core
        // resolves the same project root as the headless runtime. Falls
        // back to the active session's workspace scope when the shell
        // cwd is unavailable (e.g. programmatic callers without a PTY).
        let workspace = self
            .shell_cwd
            .lock()
            .ok()
            .and_then(|guard| guard.clone())
            .or_else(|| {
                self.session
                    .lock()
                    .ok()
                    .and_then(|s| s.active_workspace_scope().map(str::to_string))
            });
        if let Some(workspace) = workspace {
            command.arg("--workspace").arg(workspace);
        }

        let mut child = command.spawn().map_err(|error| {
            RegistryQueryError::Transport(format!("failed to spawn cosh-core --registry: {error}"))
        })?;

        // Write request to stdin
        let write_result = child
            .stdin
            .as_mut()
            .ok_or_else(|| RegistryQueryError::Transport("failed to open stdin".to_string()))
            .and_then(|stdin| {
                writeln!(stdin, "{request_json}")
                    .map_err(|error| RegistryQueryError::Transport(format!("write error: {error}")))
            });
        if let Err(error) = write_result {
            super::terminate_and_reap_process(&mut child);
            return Err(error);
        }
        // Drop stdin to signal EOF.
        drop(child.stdin.take());

        // Read response from stdout with timeout
        let Some(stdout) = child.stdout.take() else {
            super::terminate_and_reap_process(&mut child);
            return Err(RegistryQueryError::Transport(
                "failed to open stdout".to_string(),
            ));
        };

        let (tx, rx) = std::sync::mpsc::channel();
        #[cfg(test)]
        let spawn_check = READER_SPAWN_CHECK
            .take()
            .map_or(Ok(()), |check| check(child.id()));
        #[cfg(not(test))]
        let spawn_check: std::io::Result<()> = Ok(());
        let reader_result = spawn_check.and_then(|()| {
            std::thread::Builder::new().spawn(move || {
                let reader = BufReader::new(stdout);
                for line in reader.lines() {
                    match line {
                        Ok(l) if !l.trim().is_empty() => {
                            let _ = tx.send(Ok(l));
                            return;
                        }
                        Ok(_) => continue,
                        Err(e) => {
                            let _ = tx.send(Err(format!("read error: {e}")));
                            return;
                        }
                    }
                }
                let _ = tx.send(Err("no response received (EOF)".to_string()));
            })
        });
        let reader_handle = match reader_result {
            Ok(handle) => handle,
            Err(_) => {
                super::terminate_and_reap_process(&mut child);
                return Err(RegistryQueryError::Transport(
                    "failed to start registry reader".into(),
                ));
            }
        };

        let response_line = match rx.recv_timeout(registry_timeout(domain, action)) {
            Ok(Ok(line)) => line,
            Ok(Err(e)) => {
                super::terminate_and_reap_process(&mut child);
                let _ = reader_handle.join();
                return Err(RegistryQueryError::Transport(e));
            }
            Err(_) => {
                super::terminate_and_reap_process(&mut child);
                let _ = reader_handle.join();
                return Err(RegistryQueryError::Transport(
                    "registry query timed out".to_string(),
                ));
            }
        };

        let _ = reader_handle.join();
        // The response already arrived, so the owner operation is finished.
        // Reaping stays bounded for every action: a core that never exits must
        // not hold the wizard (or the shell) open after delivering its answer.
        {
            use wait_timeout::ChildExt;
            let grace = if domain == "auth"
                && matches!(
                    action,
                    "configure" | "activate_trial" | "set_trial_preference" | "state"
                ) {
                Duration::from_millis(250)
            } else {
                Duration::from_secs(2)
            };
            if !matches!(child.wait_timeout(grace), Ok(Some(_))) {
                super::terminate_and_reap_process(&mut child);
            }
        }

        // Parse the response
        let resp: Value = serde_json::from_str(&response_line)
            .map_err(|error| RegistryQueryError::Transport(format!("parse error: {error}")))?;

        let success = resp
            .get("success")
            .and_then(|v| v.as_bool())
            .ok_or_else(|| {
                RegistryQueryError::Transport("registry response has no boolean success".into())
            })?;
        if success {
            Ok(resp.get("data").cloned().unwrap_or(Value::Null))
        } else {
            let error = resp
                .get("error")
                .and_then(|v| v.as_str())
                .unwrap_or("unknown error")
                .to_string();
            Err(RegistryQueryError::Response {
                message: error,
                provider_updated: resp["data"]["provider_updated"].as_bool() == Some(true),
                code: resp
                    .get("data")
                    .and_then(|data| data.get("error_code"))
                    .and_then(Value::as_str)
                    .map(str::to_string),
            })
        }
    }
}

pub(super) fn extension_mutation_requires_reload(domain: &str, action: &str) -> bool {
    domain == "extensions"
        && matches!(
            action,
            "enable"
                | "disable"
                | "select-source"
                | "settings-set"
                | "settings-unset"
                | "commit"
                | "update-all-commit"
                | "uninstall"
                | "recover"
                | "reload"
        )
}

pub(super) fn registry_timeout(domain: &str, action: &str) -> Duration {
    if domain == "auth" && action == "oauth_logout" {
        return AUTH_LOGOUT_TIMEOUT;
    }
    if domain == "auth" && matches!(action, "configure" | "activate_trial") {
        return AUTH_CONFIGURE_TIMEOUT;
    }
    let long_running_extension_action = extension_mutation_requires_reload(domain, action)
        || (domain == "extensions"
            && matches!(
                action,
                "install-preflight"
                    | "link-preflight"
                    | "update-preflight"
                    | "update-all-preflight"
                    | "doctor"
                    | "new"
            ));
    if long_running_extension_action {
        REGISTRY_MUTATION_TIMEOUT
    } else {
        REGISTRY_READ_TIMEOUT
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use nix::libc;
    use std::cell::Cell;
    use std::os::unix::fs::PermissionsExt;

    thread_local! {
        static SPAWNED_PID: Cell<u32> = const { Cell::new(0) };
    }

    #[test]
    fn trial_preference_reply_does_not_wait_for_a_lingering_short_child() {
        let dir = tempfile::tempdir().unwrap();
        let script = dir.path().join("trial-registry.sh");
        std::fs::write(&script, "#!/bin/sh\nread -r request\nprintf '%s\\n' '{\"success\":true,\"data\":{\"saved\":true}}'\nexec sleep 2\n").unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
        let adapter = CoshCoreAdapter::new(script.to_string_lossy(), false);
        let start = std::time::Instant::now();
        let result = adapter.registry_query_classified(
            "auth",
            "set_trial_preference",
            serde_json::json!({"auto_use":false}),
        );
        assert_eq!(result, Ok(serde_json::json!({"saved":true})));
        assert!(start.elapsed() < Duration::from_secs(1));
    }

    #[test]
    fn ecs_builtin_activate_trial_keeps_its_reply_and_reaps_a_lingering_child() {
        let dir = tempfile::tempdir().unwrap();
        let script = dir.path().join("registry.sh");
        std::fs::write(
            &script,
            r#"#!/bin/sh
read -r request
printf '%s\n' "$$" > "$0.pid"
printf '%s\n' '{"success":true,"data":{"activated":true}}'
exec sleep 3
"#,
        )
        .unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
        let adapter = CoshCoreAdapter::new(script.to_string_lossy(), false);
        let start = std::time::Instant::now();
        let result = adapter.registry_query_classified("auth", "activate_trial", Value::Null);
        assert!(start.elapsed() < Duration::from_secs(2));
        assert_eq!(result, Ok(serde_json::json!({"activated": true})));
        let pid: i32 = std::fs::read_to_string(dir.path().join("registry.sh.pid"))
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        assert_eq!(
            unsafe { libc::waitpid(pid, std::ptr::null_mut(), libc::WNOHANG) },
            -1
        );
        assert_eq!(
            std::io::Error::last_os_error().raw_os_error(),
            Some(libc::ECHILD)
        );
    }

    #[test]
    fn completed_configure_keeps_its_reply_and_reaps_a_lingering_child() {
        let dir = tempfile::tempdir().unwrap();
        let script = dir.path().join("registry.sh");
        std::fs::write(
            &script,
            r#"#!/bin/sh
read -r request
printf '%s\n' "$$" > "$0.pid"
printf '%s\n' '{"success":true,"data":{"saved":true}}'
exec sleep 60
"#,
        )
        .unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
        let adapter = CoshCoreAdapter::new(script.to_string_lossy(), false);
        let start = std::time::Instant::now();
        let result = adapter.registry_query_classified("auth", "configure", Value::Null);
        assert!(start.elapsed() < Duration::from_secs(2));
        assert_eq!(result, Ok(serde_json::json!({"saved": true})));
        let pid: i32 = std::fs::read_to_string(dir.path().join("registry.sh.pid"))
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        assert_eq!(
            unsafe { libc::waitpid(pid, std::ptr::null_mut(), libc::WNOHANG) },
            -1
        );
        assert_eq!(
            std::io::Error::last_os_error().raw_os_error(),
            Some(libc::ECHILD)
        );
    }

    #[test]
    fn reader_spawn_failure_reaps_child_before_returning_transport_error() {
        let dir = tempfile::tempdir().unwrap();
        let script = dir.path().join("registry.sh");
        std::fs::write(&script, "#!/bin/sh\nread -r request\nexec sleep 60\n").unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
        let adapter = CoshCoreAdapter::new(script.to_string_lossy(), false);
        READER_SPAWN_CHECK.set(Some(|pid| {
            SPAWNED_PID.set(pid);
            Err(std::io::Error::other("private fixture detail"))
        }));
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            adapter.registry_query_classified("auth", "configure", Value::Null)
        }));
        READER_SPAWN_CHECK.set(None);
        let pid = SPAWNED_PID.get() as i32;
        assert!(pid > 0, "failure must happen after the child is spawned");
        let waited = unsafe { libc::waitpid(pid, std::ptr::null_mut(), libc::WNOHANG) };
        let reaped =
            waited == -1 && std::io::Error::last_os_error().raw_os_error() == Some(libc::ECHILD);
        // Keep the RED run leak-free too, without hiding the missing production reap.
        if waited == 0 {
            unsafe {
                libc::kill(-pid, libc::SIGKILL);
                libc::waitpid(pid, std::ptr::null_mut(), 0);
            }
        }
        assert!(
            reaped,
            "registry must reap the child before returning or unwinding"
        );
        assert_eq!(
            result.expect("thread creation failure must not panic"),
            Err(RegistryQueryError::Transport(
                "failed to start registry reader".into()
            ))
        );
    }
}
