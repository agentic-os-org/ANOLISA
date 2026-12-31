//! Effective worker settings used when reapplying a managed mount.

use std::error::Error;
use std::ffi::OsString;
use std::path::{Path, PathBuf};

use clap::Parser;
use skillfs_fuse::security::control_socket::resolve_default_control_socket_endpoint;
use skillfs_fuse::security::{DEFAULT_AUDIT_QUEUE_CAPACITY, DecisionCommand, SecurityConfig};

use super::ManagedState;
use crate::{Cli, Commands, Mount};

type Result<T> = std::result::Result<T, Box<dyn Error>>;

pub(super) fn matches(
    active: &ManagedState,
    active_cwd: &Path,
    request_args: &[String],
    security: Option<&str>,
    snapshot: &Path,
) -> Result<bool> {
    let config = if let Some(request) = security {
        // Old positional instances replayed a mutable security file.
        if active.fsname.is_none() || !snapshot.try_exists()? {
            return Ok(false);
        }
        let frozen = skillfs_core::startup_io::read_config(snapshot)?;
        let requested: toml::Value = toml::from_str(request)?;
        if requested != toml::from_str::<toml::Value>(&frozen)? {
            return Ok(false);
        }
        requested.try_into()?
    } else {
        SecurityConfig::default()
    };
    Ok(worker_options(&active.worker_args, active_cwd, &config)?
        == worker_options(request_args, &std::env::current_dir()?, &config)?)
}

#[derive(Debug, PartialEq, Eq)]
struct WorkerOptions {
    mount: Mount,
    verbose: bool,
    log_file: Option<OsString>,
    decision: Option<(DecisionCommand, PathBuf)>,
    // Keep OS filename bytes, including a trailing slash that changes a file open.
    paths: Vec<Option<OsString>>,
}

fn worker_options(argv: &[String], cwd: &Path, config: &SecurityConfig) -> Result<WorkerOptions> {
    let cli =
        Cli::try_parse_from(std::iter::once("skillfs").chain(argv.iter().map(String::as_str)))?;
    let Commands::Mount(mut mount) = cli.command else {
        return Err("expected a recorded mount command".into());
    };
    mount.apply_config(config);
    let decision = match mount.decision_command.take() {
        Some(raw) => Some((DecisionCommand::parse(&raw)?, cwd.to_owned())),
        None => None,
    };

    // Source order, input mode and canonical mountpoint are matched by ManagedState.
    // Security TOML can contain relative paths. Mount-file roots are always absolute.
    mount.config = mount
        .config
        .take()
        .filter(|_| mount.source.is_some())
        .map(|_| cwd.to_owned());
    mount.source = None;
    mount.mountpoint = None;
    mount.foreground = false;
    mount.managed = false;
    if mount.audit_log.is_none() {
        mount.audit_queue_capacity = 0;
    } else if mount.audit_queue_capacity == 0 {
        mount.audit_queue_capacity = DEFAULT_AUDIT_QUEUE_CAPACITY;
    }
    if mount.control_socket.is_none()
        && mount.trusted_peer_exe.is_some()
        && mount.trusted_peer_key_file.is_none()
    {
        mount.control_socket = Some(resolve_default_control_socket_endpoint()?);
    }
    // In authenticated mode the notify endpoint must be absolute and normalized.
    let notify = mount.notify_socket.take().map(|p| {
        if mount.notify_auth_key_file.is_some() {
            p
        } else {
            cwd.join(p)
        }
    });
    let mut paths: Vec<_> = [
        mount.pid_file.take(),
        mount.audit_log.take(),
        mount.events_log.take(),
        mount.activation_events_log.take(),
        mount.ledger_backing_root.take(),
        mount.control_socket.take(),
        mount.trusted_peer_exe.take(),
        mount.trusted_writer_exe.take(),
    ]
    .into_iter()
    .map(|path| path.map(|p| cwd.join(p).into_os_string()))
    .collect();
    paths.extend(
        [
            notify,
            mount.notify_auth_key_file.take(),
            mount.trusted_peer_key_file.take(),
            mount.skill_discover_root.take(),
        ]
        .map(|path| path.map(PathBuf::into_os_string)),
    );

    Ok(WorkerOptions {
        mount,
        verbose: cli.verbose,
        log_file: cli.log_file.map(|p| cwd.join(p).into_os_string()),
        decision,
        paths,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn both_input_modes_compare_worker_log_level_and_filename() {
        let config = SecurityConfig::default();
        let cwd = Path::new("/start");
        for target in ["/source /mount", "--config /run/mount.toml"] {
            let request = |extra: &str, dir: &Path| {
                let raw = format!("mount {target} {extra}");
                let argv = raw
                    .split_whitespace()
                    .map(str::to_owned)
                    .collect::<Vec<_>>();
                worker_options(&argv, dir, &config).unwrap()
            };
            let initial = request("--log-file logs-{pid}", cwd);
            assert_eq!(
                initial,
                request("--log-file=/start/logs-{pid}", Path::new("/elsewhere"))
            );
            assert_ne!(initial, request("--verbose --log-file logs-{pid}", cwd));
            assert_ne!(initial, request("--log-file worker-{pid}", cwd));
            assert_ne!(
                initial,
                request("--log-file logs-{pid}", Path::new("/elsewhere"))
            );
        }
    }

    #[test]
    fn positional_reuse_compares_effective_mount_options() {
        let config = SecurityConfig::default();
        let positional_options = |args: &[String], cwd: &Path| worker_options(args, cwd, &config);
        let args = |raw: &str| {
            raw.split_whitespace()
                .map(str::to_owned)
                .collect::<Vec<_>>()
        };
        let before = Path::new("/start");
        let after = Path::new("/other");
        let original = positional_options(
            &args("mount /source /mount --foreground --read-only"),
            before,
        )
        .unwrap();
        assert_eq!(
            original,
            positional_options(
                &args("mount --managed --read-only --skill-layout auto --activation-mode off --activation-reload-mode off /src-alias /mnt-alias"),
                after
            )
            .unwrap()
        );
        let capacity = |number: &str| {
            positional_options(
                &args(&format!(
                    "mount /source /mount --audit-log /audit --audit-queue-capacity {number}"
                )),
                before,
            )
            .unwrap()
        };
        assert_eq!(capacity("08"), capacity("8"));
        assert_ne!(capacity("8"), capacity("9"));
        for option in ["", "--allow-other", "--read-only --security"] {
            assert_ne!(
                original,
                positional_options(&args(&format!("mount /source /mount {option}")), after)
                    .unwrap()
            );
        }
        for context in ["--config /run/security.toml", "--decision-command ./scan"] {
            let command = args(&format!("mount /source /mount {context}"));
            assert_ne!(
                positional_options(&command, before).unwrap(),
                positional_options(&command, after).unwrap()
            );
        }
        let relative = args("mount /source /mount --audit-log events.jsonl");
        let absolute = args("mount /source /mount --audit-log /start/events.jsonl");
        assert_ne!(
            positional_options(&relative, before).unwrap(),
            positional_options(&relative, after).unwrap()
        );
        assert_eq!(
            positional_options(&relative, before).unwrap(),
            positional_options(&absolute, after).unwrap()
        );
    }
}
