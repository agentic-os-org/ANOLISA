use std::path::Path;
use std::time::Instant;

use clap::Subcommand;

use cosh_platform::checkpoint::CkptClient;
use cosh_platform::detect::Distro;
use cosh_types::checkpoint::DEFAULT_SOCKET_PATH;
use cosh_types::error::{CoshError, ErrorCode};

use crate::{build_meta, build_meta_with_warning, print_failure, print_success};

#[derive(Subcommand)]
pub enum CheckpointCommands {
    /// Initialize a workspace for checkpointing
    Init {
        /// Workspace path
        #[arg(long)]
        workspace: String,
        /// Custom daemon socket path
        #[arg(long, default_value = DEFAULT_SOCKET_PATH)]
        socket: String,
    },
    /// Recover a workspace
    Recover {
        /// Workspace path
        #[arg(long)]
        workspace: String,
        /// Custom daemon socket path
        #[arg(long, default_value = DEFAULT_SOCKET_PATH)]
        socket: String,
    },
    /// Create a workspace checkpoint
    Create {
        /// Workspace path
        #[arg(long)]
        workspace: String,
        /// Snapshot ID (required)
        #[arg(long, short = 'i')]
        id: String,
        /// Checkpoint message
        #[arg(long, short)]
        message: Option<String>,
        /// JSON metadata string
        #[arg(long)]
        metadata: Option<String>,
        /// Custom daemon socket path
        #[arg(long, default_value = DEFAULT_SOCKET_PATH)]
        socket: String,
    },
    /// List checkpoints for a workspace
    List {
        /// Workspace path (optional, lists all if omitted)
        #[arg(long)]
        workspace: Option<String>,
        /// Custom daemon socket path
        #[arg(long, default_value = DEFAULT_SOCKET_PATH)]
        socket: String,
    },
    /// Restore (rollback) to a checkpoint
    Restore {
        /// Snapshot ID to restore to
        id: String,
        /// Workspace path
        #[arg(long)]
        workspace: String,
        /// Custom daemon socket path
        #[arg(long, default_value = DEFAULT_SOCKET_PATH)]
        socket: String,
    },
    /// Show checkpoint status
    Status {
        /// Workspace path (optional, shows all if omitted)
        #[arg(long)]
        workspace: Option<String>,
        /// Custom daemon socket path
        #[arg(long, default_value = DEFAULT_SOCKET_PATH)]
        socket: String,
    },
    /// Delete a snapshot
    Delete {
        /// Snapshot ID to delete
        #[arg(long, short = 's')]
        snapshot: String,
        /// Workspace path (optional)
        #[arg(long)]
        workspace: Option<String>,
        /// Force deletion without confirmation
        #[arg(long, default_value_t = false)]
        force: bool,
        /// Custom daemon socket path
        #[arg(long, default_value = DEFAULT_SOCKET_PATH)]
        socket: String,
    },
    /// Show diff between two snapshots
    Diff {
        /// Workspace path
        #[arg(long)]
        workspace: String,
        /// Source snapshot ID
        #[arg(long, short = 'f')]
        from: String,
        /// Target snapshot ID
        #[arg(long, short = 't')]
        to: String,
        /// Custom daemon socket path
        #[arg(long, default_value = DEFAULT_SOCKET_PATH)]
        socket: String,
    },
    /// Cleanup old snapshots
    Cleanup {
        /// Workspace path
        #[arg(long)]
        workspace: String,
        /// Number of snapshots to keep
        #[arg(long)]
        keep: Option<u32>,
        /// Custom daemon socket path
        #[arg(long, default_value = DEFAULT_SOCKET_PATH)]
        socket: String,
    },
}

/// Resolve a relative workspace path in the caller's directory.
///
/// The daemon would resolve it in its own working directory. Symlinks are kept,
/// because a registered workspace path can be one. Generated workspace IDs are
/// not paths, except for `init`, which always takes a directory. Blank values
/// are left for the daemon to reject.
fn resolve_workspace(action: &mut CheckpointCommands) -> Result<(), CoshError> {
    use CheckpointCommands::*;
    let accepts_id = !matches!(action, Init { .. });
    let workspace = match action {
        Init { workspace, .. }
        | Recover { workspace, .. }
        | Create { workspace, .. }
        | Restore { workspace, .. }
        | Diff { workspace, .. }
        | Cleanup { workspace, .. } => workspace,
        List { workspace, .. } | Status { workspace, .. } | Delete { workspace, .. } => {
            match workspace {
                Some(workspace) => workspace,
                None => return Ok(()),
            }
        }
    };
    if workspace.trim().is_empty()
        || Path::new(workspace).is_absolute()
        || (accepts_id && is_generated_workspace_id(workspace))
    {
        return Ok(());
    }
    let resolved = std::path::absolute(&*workspace)
        .ok()
        .and_then(|path| path.into_os_string().into_string().ok());
    match resolved {
        Some(path) => {
            *workspace = path;
            Ok(())
        }
        None => Err(CoshError::new(
            ErrorCode::InvalidInput,
            format!("cannot resolve relative workspace '{workspace}' in the current directory"),
            "checkpoint",
        )
        .with_hint("pass an absolute workspace path")
        .recoverable(false)),
    }
}

/// Matches the daemon's `ws-<6 hex digits>[-<number>]` workspace IDs. The number
/// is its `u32` collision counter: at least 2, without leading zeros.
fn is_generated_workspace_id(workspace: &str) -> bool {
    let Some(rest) = workspace.strip_prefix("ws-") else {
        return false;
    };
    let (hash, suffix) = rest.split_once('-').unwrap_or((rest, "2"));
    hash.len() == 6
        && hash.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        && suffix.bytes().all(|b| b.is_ascii_digit())
        && !suffix.starts_with('0')
        && suffix.parse::<u32>().is_ok_and(|counter| counter >= 2)
}

/// Validate that the workspace path exists on the local filesystem.
/// Returns a CheckpointNotFound error if the path does not exist.
fn validate_workspace_exists(workspace: &str) -> Result<(), CoshError> {
    if !Path::new(workspace).exists() {
        return Err(CoshError::new(
            ErrorCode::CheckpointNotFound,
            format!(
                "workspace '{}' does not exist on local filesystem",
                workspace
            ),
            "checkpoint",
        )
        .with_hint(
            "check workspace path or run 'cosh-cli checkpoint init --workspace <path>' first",
        )
        .recoverable(false));
    }
    Ok(())
}

pub fn run(mut action: CheckpointCommands, distro: &Distro, start: Instant) -> i32 {
    let dry_run = false;
    if let Err(e) = resolve_workspace(&mut action) {
        return print_failure(e, build_meta("checkpoint", distro, start, dry_run));
    }

    match action {
        CheckpointCommands::Init { workspace, socket } => {
            if let Err(e) = validate_workspace_exists(&workspace) {
                return print_failure(e, build_meta("checkpoint", distro, start, dry_run));
            }
            let client = CkptClient::new(&socket);
            match client.init(&workspace) {
                Ok(result) => {
                    print_success(result, build_meta("checkpoint", distro, start, dry_run))
                }
                Err(e) => print_failure(e, build_meta("checkpoint", distro, start, dry_run)),
            }
        }
        CheckpointCommands::Recover { workspace, socket } => {
            let client = CkptClient::new(&socket);
            match client.recover(&workspace) {
                Ok(mut result) => {
                    let meta = match result.warning.take() {
                        Some(warning) => {
                            build_meta_with_warning("checkpoint", distro, start, dry_run, &warning)
                        }
                        None => build_meta("checkpoint", distro, start, dry_run),
                    };
                    print_success(result, meta)
                }
                Err(e) => print_failure(e, build_meta("checkpoint", distro, start, dry_run)),
            }
        }
        CheckpointCommands::Create {
            workspace,
            id,
            message,
            metadata,
            socket,
        } => {
            if let Err(e) = validate_workspace_exists(&workspace) {
                return print_failure(e, build_meta("checkpoint", distro, start, dry_run));
            }
            let client = CkptClient::new(&socket);
            match client.create(
                &workspace,
                &id,
                message.as_deref(),
                metadata.as_deref(),
                false,
            ) {
                Ok(result) => {
                    print_success(result, build_meta("checkpoint", distro, start, dry_run))
                }
                Err(e) => print_failure(e, build_meta("checkpoint", distro, start, dry_run)),
            }
        }
        CheckpointCommands::List { workspace, socket } => {
            let client = CkptClient::new(&socket);
            match client.list(workspace.as_deref()) {
                Ok(result) => {
                    print_success(result, build_meta("checkpoint", distro, start, dry_run))
                }
                Err(e) => print_failure(e, build_meta("checkpoint", distro, start, dry_run)),
            }
        }
        CheckpointCommands::Restore {
            id,
            workspace,
            socket,
        } => {
            if let Err(e) = validate_workspace_exists(&workspace) {
                return print_failure(e, build_meta("checkpoint", distro, start, dry_run));
            }
            let client = CkptClient::new(&socket);
            match client.restore(&workspace, &id) {
                Ok(result) => {
                    print_success(result, build_meta("checkpoint", distro, start, dry_run))
                }
                Err(e) => print_failure(e, build_meta("checkpoint", distro, start, dry_run)),
            }
        }
        CheckpointCommands::Status { workspace, socket } => {
            let client = CkptClient::new(&socket);
            match client.status(workspace.as_deref()) {
                Ok(result) => {
                    print_success(result, build_meta("checkpoint", distro, start, dry_run))
                }
                Err(e) => print_failure(e, build_meta("checkpoint", distro, start, dry_run)),
            }
        }
        CheckpointCommands::Delete {
            snapshot,
            workspace,
            force,
            socket,
        } => {
            let client = CkptClient::new(&socket);
            match client.delete(workspace.as_deref(), &snapshot, force) {
                Ok(result) => {
                    print_success(result, build_meta("checkpoint", distro, start, dry_run))
                }
                Err(e) => print_failure(e, build_meta("checkpoint", distro, start, dry_run)),
            }
        }
        CheckpointCommands::Diff {
            workspace,
            from,
            to,
            socket,
        } => {
            if let Err(e) = validate_workspace_exists(&workspace) {
                return print_failure(e, build_meta("checkpoint", distro, start, dry_run));
            }
            let client = CkptClient::new(&socket);
            match client.diff(&workspace, &from, &to) {
                Ok(result) => {
                    print_success(result, build_meta("checkpoint", distro, start, dry_run))
                }
                Err(e) => print_failure(e, build_meta("checkpoint", distro, start, dry_run)),
            }
        }
        CheckpointCommands::Cleanup {
            workspace,
            keep,
            socket,
        } => {
            if let Err(e) = validate_workspace_exists(&workspace) {
                return print_failure(e, build_meta("checkpoint", distro, start, dry_run));
            }
            let client = CkptClient::new(&socket);
            match client.cleanup(&workspace, keep) {
                Ok(result) => {
                    print_success(result, build_meta("checkpoint", distro, start, dry_run))
                }
                Err(e) => print_failure(e, build_meta("checkpoint", distro, start, dry_run)),
            }
        }
    }
}
