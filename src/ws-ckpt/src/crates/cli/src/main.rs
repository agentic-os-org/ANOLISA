use std::collections::hash_map::RandomState;
use std::future::Future;
use std::hash::{BuildHasher, Hash, Hasher};
use std::io::{self, BufRead, Read, Write};
use std::path::{Path, PathBuf};
use std::process;
use std::sync::atomic::{AtomicU64, Ordering};

use anyhow::{Context, Result};
use clap::builder::{StringValueParser, TypedValueParser};
use clap::{ArgGroup, Args, Parser, Subcommand};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;

use ws_ckpt_common::{
    decode_payload, default_auto_cleanup_keep, encode_frame, escape_terminal_text,
    load_config_file, load_config_file_unvalidated, save_config_file, ChangeType, CleanupPreview,
    CleanupRetention, DaemonConfig, ErrorCode, GlobalConfigJson, PolicyFieldOp, RecoveryPreview,
    Request, Response, SnapshotListItem, SnapshotRef, StatusReport, WorkspacePolicyJson,
    ADVISORY_SNAPSHOT_LIMIT, CONFIG_FILE_PATH, DEFAULT_AUTO_CLEANUP,
    DEFAULT_AUTO_CLEANUP_INTERVAL_SECS, DEFAULT_HEALTH_CHECK_INTERVAL_SECS,
    DEFAULT_IMG_MAX_PERCENT, DEFAULT_IMG_SIZE_GB, DEFAULT_MOUNT_PATH, DEFAULT_SOCKET_PATH,
    GLOBAL_CONFIG_JSON_SCHEMA, MAX_FRAME_SIZE, MAX_LIST_PAGE_ITEMS, OVERVIEW_JSON_SCHEMA,
    WORKSPACE_TREE_JSON_SCHEMA,
};

use std::cell::RefCell;

mod checkpoint;
mod rollback;
mod workspace;

/// Backend-usage advisory threshold (percent); CLI-side since daemon returns raw bytes.
const ADVISORY_FS_USAGE_PCT: f64 = 90.0;
const ADVISORY_TIMEOUT: std::time::Duration = std::time::Duration::from_millis(30);
/// Watcher-health sidecar timeout for `status`: interactive, and the
/// daemon-side computation is a lock walk over registered workspaces, so
/// it gets more headroom than the post-command advisory poll.
const WATCHER_HEALTH_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(1);
const DEFAULT_LIST_PAGE_LIMIT: u32 = 1000;
/// Maximum attempts for a CLI auto-generated checkpoint ID when the daemon
/// reports `ErrorCode::SnapshotAlreadyExists`.
const AUTO_ID_MAX_ATTEMPTS: usize = 3;

// JSON output buffer: handlers stage their payload here so main() can wrap
// it with `elapsed_secs` and emit a single JSON object on stdout.
thread_local! {
    static JSON_OUTPUT: RefCell<Option<serde_json::Value>> = const { RefCell::new(None) };
}

fn emit_json(value: serde_json::Value) {
    JSON_OUTPUT.with(|buf| *buf.borrow_mut() = Some(value));
}

fn take_json_output() -> Option<serde_json::Value> {
    JSON_OUTPUT.with(|buf| buf.borrow_mut().take())
}

/// Write one already-rendered stdout body through the pipe policy.
///
/// A consumer that stops reading (`ws-ckpt status | head`) closes the pipe,
/// and `println!` panics on that EPIPE with exit 101 and a Rust backtrace.
/// A closed pipe is the normal end of a pipeline, so it is not an error; any
/// other write failure (a full disk behind a redirect) still is.
fn write_body(writer: &mut impl Write, rendered: &str) -> io::Result<()> {
    match writer
        .write_all(rendered.as_bytes())
        .and_then(|()| writer.flush())
    {
        Err(error) if error.kind() == io::ErrorKind::BrokenPipe => Ok(()),
        other => other,
    }
}

/// Write one already-rendered stdout body. See [`write_body`].
fn write_stdout(rendered: &str) -> Result<()> {
    write_body(&mut io::stdout().lock(), rendered)
        .map_err(|error| anyhow::anyhow!("cannot write to stdout: {error}"))
}

// Parse CLI value for `--auto-cleanup-keep`: integer -> Count mode, duration
// string (e.g. "30d", units s/m/h/d/w) -> Age mode. Mirrors TOML semantics in
// `CleanupRetention::deserialize`.
fn parse_cleanup_retention(s: &str) -> Result<CleanupRetention, String> {
    if let Ok(n) = s.parse::<u32>() {
        return Ok(CleanupRetention::Count(n));
    }
    CleanupRetention::age(s).map_err(|e| format!("invalid value '{}': {}", s, e))
}

#[derive(Parser)]
#[command(name = "ws-ckpt", version, about = "btrfs workspace snapshot manager")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

/// Arguments for `ws-ckpt config`. Scope (-g vs -w) is exclusive but optional;
/// when omitted, the command renders an overview (global + ws roll-up) — view-only.
///
/// `--reset` is per-workspace only (deletes that ws's `policy.toml`). The
/// interval/image flags are global-only; using them with `-w` is rejected
/// at runtime with a clear error.
#[derive(Args, Debug)]
#[command(group(
    ArgGroup::new("scope").args(["global", "workspace"]).required(false).multiple(false),
))]
struct ConfigArgs {
    /// Operate on /etc/ws-ckpt/config.toml (daemon-wide).
    #[arg(short = 'g', long = "global")]
    global: bool,

    /// Operate on this workspace's policy.toml override.
    #[arg(short = 'w', long = "workspace", value_parser = workspace_value_parser())]
    workspace: Option<String>,

    /// Per-workspace only: delete `policy.toml`, restoring inherit-global.
    #[arg(long, conflicts_with_all = ["enable_auto_cleanup", "disable_auto_cleanup", "auto_cleanup_keep", "auto_cleanup_interval", "health_check_interval", "img_size", "img_max_percent"])]
    reset: bool,

    /// Set periodic health diagnostic interval in seconds (0 disables diagnostics).
    /// The advisory cache still refreshes at the default interval when set to 0.
    /// Global-only.
    #[arg(long)]
    health_check_interval: Option<u64>,

    /// Set target image size in GiB, minimum 5 (image will be grown/shrunk at
    /// next daemon restart). Global-only.
    #[arg(long)]
    img_size: Option<u64>,

    /// Set initial-creation cap as percentage of host partition (0-100);
    /// only used on first bootstrap. Global-only.
    #[arg(long)]
    img_max_percent: Option<f64>,

    /// Enable periodic auto-cleanup.
    #[arg(long, conflicts_with = "disable_auto_cleanup")]
    enable_auto_cleanup: bool,

    /// Disable periodic auto-cleanup.
    #[arg(long, conflicts_with = "enable_auto_cleanup")]
    disable_auto_cleanup: bool,

    /// Set cleanup retention: integer (count mode, 0 = disabled) or duration
    /// like "30d" (age mode, units s/m/h/d/w).
    #[arg(long, value_parser = parse_cleanup_retention)]
    auto_cleanup_keep: Option<CleanupRetention>,

    /// Set auto-cleanup interval in seconds (0 disables the scheduler loop).
    /// Global-only — `-w` callers passing this are rejected.
    #[arg(long)]
    auto_cleanup_interval: Option<u64>,

    /// Output format: `text` (human-readable, default) or `json`. Programmatic
    /// consumers should use `json` — text is not a contract; the JSON shape is
    /// versioned by its `schema` field.
    #[arg(long, default_value = "text")]
    format: String,
}

#[derive(Subcommand)]
enum Commands {
    /// Start the ws-ckpt daemon (manual mode)
    Daemon {
        /// BtrfsLoop image mount point. BtrfsBase uses backend.btrfs-base.btrfs_mount.
        #[arg(long, default_value = DEFAULT_MOUNT_PATH)]
        mount_path: PathBuf,

        /// Unix socket path for IPC
        #[arg(long, default_value = DEFAULT_SOCKET_PATH)]
        socket: PathBuf,

        /// Log level
        #[arg(long, default_value = "info", value_parser = ["debug", "info", "warn", "error"])]
        log_level: String,
    },

    /// Initialize a workspace for btrfs snapshot management
    Init {
        /// Workspace directory path (absolute or relative to the caller's directory)
        #[arg(long, short = 'w', value_parser = workspace_value_parser())]
        workspace: String,
    },

    /// Create an independent workspace from a snapshot of another workspace
    Fork {
        /// Source workspace path or ID (absolute path, relative path, or workspace ID)
        #[arg(long, short = 'w', value_parser = workspace_value_parser())]
        workspace: String,

        /// Source snapshot (ID or unique prefix)
        #[arg(long = "snapshot", short = 's', value_parser = snapshot_id_value_parser())]
        snapshot: String,

        /// New workspace path; the parent directory must exist and the path must be absent
        #[arg(long)]
        destination: PathBuf,

        /// Output format: text or json (default: text)
        #[arg(long, default_value = "text", value_parser = ["text", "json"])]
        format: String,
    },

    /// Show which workspaces were forked from which snapshots
    Tree {
        /// Workspace path or ID (absolute path, relative path, or workspace ID)
        #[arg(long, short = 'w', value_parser = workspace_value_parser())]
        workspace: String,

        /// Show local checkpoint ancestry instead of workspace provenance
        #[arg(short = 's', long, value_parser = snapshot_id_value_parser())]
        snapshot: Option<String>,

        /// Walk to the root and show every descendant
        #[arg(long)]
        all: bool,

        /// Output format: text or json (default: text)
        #[arg(long, default_value = "text", value_parser = ["text", "json"])]
        format: String,
    },
    /// List registrations or delete a single fork
    Workspace {
        #[command(subcommand)]
        command: workspace::Command,
    },
    /// Mark a preferred fork, optionally pruning the rest of its tree
    Promote {
        /// Keep this fork at the original path and delete all other members
        #[arg(long)]
        prune_root: bool,
        #[command(flatten)]
        options: workspace::Options,
    },
    /// Create a checkpoint (readonly snapshot)
    Checkpoint {
        /// Workspace path or ID (absolute path, relative path, or workspace ID)
        #[arg(long, short = 'w', value_parser = workspace_value_parser())]
        workspace: String,

        /// Snapshot ID (auto-generated if omitted)
        #[arg(long = "snapshot", short = 's', conflicts_with = "legacy_id", value_parser = snapshot_id_value_parser())]
        snapshot: Option<String>,

        #[arg(long = "id", short = 'i', hide = true, value_parser = snapshot_id_value_parser())]
        legacy_id: Option<String>,

        /// Commit message describing the checkpoint
        #[arg(long, short = 'm')]
        message: Option<String>,

        /// Additional metadata as JSON string
        #[arg(long)]
        metadata: Option<String>,

        /// Use a registered workspace and an exact generation. Read the operation from stdin
        #[arg(long, requires = "json", conflicts_with_all = ["snapshot", "legacy_id", "message", "metadata"])]
        guarded: bool,

        /// Return a single versioned JSON result
        #[arg(long)]
        json: bool,

        /// Read the live generation for an exact registered path without creating a snapshot
        #[arg(long, requires = "guarded", conflicts_with = "result")]
        check: bool,

        /// Look up a guarded operation by workspace ID and the original stdin JSON
        #[arg(long, requires = "guarded")]
        result: bool,
    },

    /// Rollback workspace to a specific snapshot
    Rollback {
        /// Workspace path or ID. Guarded modes use the registered path, except --result uses the workspace ID
        #[arg(long, short = 'w', value_parser = workspace_value_parser())]
        workspace: String,

        /// Target snapshot (ID or prefix) — mutually exclusive with -n
        #[arg(long = "snapshot", short = 's', conflicts_with = "num_ancestors", value_parser = snapshot_id_value_parser())]
        to: Option<String>,

        /// Roll back N ancestors along parent chain — mutually exclusive with -s
        #[arg(long = "num-ancestors", short = 'n', conflicts_with = "to", value_parser = clap::value_parser!(u32).range(1..))]
        num_ancestors: Option<u32>,

        /// Preview file changes without executing rollback
        #[arg(long)]
        preview: bool,

        /// Use an exact guarded preview, confirmed execution, or durable result lookup
        #[arg(long, requires = "json", conflicts_with = "num_ancestors")]
        guarded: bool,

        /// Return a single versioned JSON result
        #[arg(long)]
        json: bool,

        /// Check the guarded protocol for a registered workspace path
        #[arg(long, requires = "guarded", conflicts_with_all = ["to", "preview", "result"])]
        check: bool,

        /// Query guarded evidence for a workspace ID and the operation read from stdin
        #[arg(long, requires = "guarded", conflicts_with_all = ["to", "preview"])]
        result: bool,
    },

    /// Delete a specific snapshot
    Delete {
        /// Workspace path or ID (optional; omit for global snapshot lookup)
        #[arg(long, short = 'w', value_parser = workspace_value_parser())]
        workspace: Option<String>,

        /// Complete snapshot ID (prefixes are not accepted)
        #[arg(long, short = 's', value_parser = snapshot_id_value_parser())]
        snapshot: String,

        /// Skip confirmation prompt
        #[arg(long)]
        force: bool,
    },

    /// List snapshots for a workspace (or all workspaces if omitted)
    List {
        /// Workspace path or ID (optional; omit to list all workspaces)
        #[arg(long, short = 'w', value_parser = workspace_value_parser())]
        workspace: Option<String>,

        /// Only snapshots recovered without their original metadata
        #[arg(long)]
        orphans: bool,

        /// Output format: table or json (default: table)
        #[arg(long, default_value = "table", value_parser = ["table", "json"])]
        format: String,

        /// Maximum snapshots to return in one page
        #[arg(long, value_parser = clap::value_parser!(u32).range(1..=MAX_LIST_PAGE_ITEMS as i64))]
        limit: Option<u32>,

        /// Opaque continuation token returned by a previous page
        #[arg(long)]
        cursor: Option<String>,

        /// List newest snapshots first. Repeat this option with a reverse cursor.
        #[arg(long)]
        reverse: bool,
    },

    /// Show diff between two snapshots, or between a snapshot and the current workspace
    Diff {
        /// Workspace path or ID (absolute path, relative path, or workspace ID)
        #[arg(long, short = 'w', value_parser = workspace_value_parser())]
        workspace: String,

        /// Source snapshot (ID or name)
        #[arg(long, short = 'f', value_parser = snapshot_id_value_parser())]
        from: String,

        /// Target snapshot (ID or name); omit to diff against current workspace
        #[arg(long, short = 't', value_parser = snapshot_id_value_parser())]
        to: Option<String>,

        /// Output format: text or json (default: text)
        #[arg(long, default_value = "text", value_parser = ["text", "json"])]
        format: String,
    },

    /// Show daemon and workspace status
    Status {
        /// Workspace path or ID (optional filter)
        #[arg(long, short = 'w', value_parser = workspace_value_parser())]
        workspace: Option<String>,

        /// Output format: table or json (default: table)
        #[arg(long, default_value = "table", value_parser = ["table", "json"])]
        format: String,
    },

    /// Clean up old snapshots, keeping the most recent ones
    Cleanup {
        /// Workspace path or ID (absolute path, relative path, or workspace ID)
        #[arg(long, short = 'w', value_parser = workspace_value_parser())]
        workspace: String,

        /// Number of recent unpinned snapshots to keep (default: 20)
        #[arg(long, default_value = "20")]
        keep: u32,

        /// Show what would be removed without deleting any snapshot
        #[arg(long)]
        preview: bool,
    },

    /// View or update daemon / per-workspace configuration.
    ///
    /// **Scope is required for any modification**: pass exactly one of
    /// `-g/--global` or `-w/--workspace` when setting flags or `--reset`.
    /// No scope = read-only overview (global cfg + per-ws override count);
    /// no scope + flags = hard error, so it's always obvious which layer
    /// a write lands on.
    Config(ConfigArgs),

    /// Trigger daemon to reload /etc/ws-ckpt/config.toml
    Reload,

    /// Recover workspace to a normal directory (undo init)
    Recover {
        /// Workspace path or ID
        #[arg(short, long, conflicts_with = "all", value_parser = workspace_value_parser())]
        workspace: Option<String>,

        /// Recover all registered workspaces
        #[arg(long, conflicts_with = "workspace")]
        all: bool,

        /// Skip interactive confirmation
        #[arg(long)]
        force: bool,
    },

    /// Remove a stale registration when its live subvolume is missing (no data restored)
    Unregister {
        /// Registered workspace path or ID
        #[arg(short, long, value_parser = workspace_value_parser())]
        workspace: String,
        /// Skip interactive confirmation
        #[arg(long)]
        force: bool,
    },

    /// Install or uninstall the ws-ckpt plugin for an agent runtime
    Plugin {
        #[command(subcommand)]
        action: PluginAction,
    },
}

#[derive(Subcommand, Debug)]
enum PluginAction {
    /// Install the ws-ckpt plugin into an agent runtime
    Install {
        /// Target runtime
        #[arg(long, short, default_value = "openclaw")]
        runtime: PluginRuntime,
    },
    /// Uninstall the ws-ckpt plugin from an agent runtime
    Uninstall {
        /// Target runtime
        #[arg(long, short, default_value = "openclaw")]
        runtime: PluginRuntime,
    },
}

#[derive(clap::ValueEnum, Clone, Debug)]
enum PluginRuntime {
    Openclaw,
    Hermes,
}

#[tokio::main]
async fn main() {
    let parse_start = std::time::Instant::now();
    let cli = Cli::try_parse().unwrap_or_else(|error| {
        if error.use_stderr() && checkpoint::ordinary_json_requested() {
            let mut output = checkpoint::preflight_failure(&error.to_string());
            output["elapsed_secs"] = serde_json::json!(parse_start.elapsed().as_secs_f64());
            println!("{output}");
            process::exit(error.exit_code());
        }
        error.exit()
    });
    let is_daemon = matches!(cli.command, Commands::Daemon { .. });
    let checkpoint_json = matches!(cli.command, Commands::Checkpoint { json: true, .. });
    let rollback_json = matches!(cli.command, Commands::Rollback { json: true, .. });

    let start = std::time::Instant::now();
    match run(cli).await {
        Ok(()) => {
            if !is_daemon {
                let elapsed = start.elapsed().as_secs_f64();
                // JSON mode: inject timing into buffered output; text mode: stderr.
                if let Some(mut data) = take_json_output() {
                    if let serde_json::Value::Object(map) = &mut data {
                        map.insert("elapsed_secs".to_string(), serde_json::json!(elapsed));
                    }
                    let rendered = format!("{}\n", serde_json::to_string_pretty(&data).unwrap());
                    if let Err(error) = write_stdout(&rendered) {
                        eprintln!("\x1b[31mError: {error:#}\x1b[0m");
                        process::exit(1);
                    }
                    if (rollback_json && !rollback::succeeded(&data))
                        || (checkpoint_json && !checkpoint::succeeded(&data))
                    {
                        process::exit(1);
                    }
                } else if let Err(error) = write_stdout(&format!("Completed in {:.3}s\n", elapsed))
                {
                    eprintln!("\x1b[31mError: {error:#}\x1b[0m");
                    process::exit(1);
                }
            }
            // Post-command soft advisory: best-effort, silent on failure.
            if !rollback_json && !checkpoint_json {
                print_health_advisory_if_needed().await;
            }
        }
        Err(e) => {
            let elapsed = start.elapsed().as_secs_f64();
            if let Some(mut data) = take_json_output() {
                if let serde_json::Value::Object(map) = &mut data {
                    map.insert("elapsed_secs".to_string(), serde_json::json!(elapsed));
                    map.insert("error".to_string(), serde_json::json!(format!("{:#}", e)));
                }
                // Errors go to stderr so stdout stays clean for pipes.
                eprintln!("{}", serde_json::to_string_pretty(&data).unwrap());
            } else if !is_daemon {
                eprintln!("Failed after {:.3}s", elapsed);
            }
            if !is_daemon {
                eprintln!("\x1b[31mError: {:#}\x1b[0m", e);
            } else {
                // Surface failure reason in daemon mode (captured by journald).
                eprintln!("ws-ckpt daemon failed to start: {:#}", e);
            }
            process::exit(1);
        }
    }
}

fn load_daemon_config(
    config_path: &std::path::Path,
    mount_path: PathBuf,
    socket: PathBuf,
    log_level: String,
) -> Result<DaemonConfig> {
    let file_config = load_config_file(config_path).with_context(|| {
        format!(
            "Failed to load {}; refusing default backend selection",
            config_path.display()
        )
    })?;
    Ok(DaemonConfig {
        mount_path,
        socket_path: socket,
        log_level,
        auto_cleanup: file_config.auto_cleanup.unwrap_or(DEFAULT_AUTO_CLEANUP),
        auto_cleanup_keep: file_config
            .auto_cleanup_keep
            .clone()
            .unwrap_or_else(default_auto_cleanup_keep),
        auto_cleanup_interval_secs: file_config
            .auto_cleanup_interval_secs
            .unwrap_or(DEFAULT_AUTO_CLEANUP_INTERVAL_SECS),
        health_check_interval_secs: file_config
            .health_check_interval_secs
            .unwrap_or(DEFAULT_HEALTH_CHECK_INTERVAL_SECS),
        backend_type: file_config.backend.r#type.clone(),
        btrfs_mount: file_config
            .backend
            .btrfs_base
            .as_ref()
            .and_then(|b| b.btrfs_mount.clone()),
        img_size: file_config
            .backend
            .btrfs_loop
            .as_ref()
            .and_then(|b| b.img_size)
            .unwrap_or(DEFAULT_IMG_SIZE_GB),
        img_max_percent: file_config
            .backend
            .btrfs_loop
            .as_ref()
            .and_then(|b| b.img_max_percent)
            .unwrap_or(DEFAULT_IMG_MAX_PERCENT * 100.0),
        min_free_bytes: 512 * 1024 * 1024,
        min_free_percent: 1.0,
    })
}

/// Whether `init` must still reach the daemon for a target this process
/// cannot see. The daemon restores a directory whose interrupted initialization
/// left only the `.pre-init-bak` sibling behind.
fn daemon_resolves_missing_init_target(workspace: &str) -> bool {
    std::fs::symlink_metadata(format!("{}.pre-init-bak", workspace.trim_end_matches('/'))).is_ok()
}

async fn run(cli: Cli) -> Result<()> {
    match cli.command {
        Commands::Daemon {
            mount_path,
            socket,
            log_level,
        } => {
            let config = load_daemon_config(
                std::path::Path::new(CONFIG_FILE_PATH),
                mount_path,
                socket,
                log_level,
            )?;
            ws_ckpt_daemon::run_daemon(config).await?;
        }
        Commands::Init { workspace } => {
            let workspace = resolve_init_workspace_arg(&workspace)?;
            // Catch a plain missing path here so the caller gets that answer
            // instead of the daemon's namespace-scoped one, which has to hedge
            // about shared volumes. symlink_metadata, not exists(): a dangling
            // workspace symlink is the daemon's re-init recovery path. Only
            // NotFound is conclusive — the daemon is privileged and may reach
            // paths this process cannot stat, so any other error goes to it.
            // An interrupted initialization is not a plain missing path: the
            // daemon owns the backup-only recovery decision.
            if let Err(e) = std::fs::symlink_metadata(&workspace) {
                if e.kind() == std::io::ErrorKind::NotFound
                    && !daemon_resolves_missing_init_target(&workspace)
                {
                    anyhow::bail!("path does not exist: {}", workspace);
                }
            }
            let request = Request::Init { workspace };
            let response = send_request_to_daemon(&request).await?;
            handle_response(response, &request).await?;
        }
        Commands::Fork {
            workspace,
            snapshot,
            destination,
            format,
        } => {
            let destination = destination
                .to_str()
                .context("destination is not valid UTF-8")?;
            let request = Request::Fork {
                workspace: resolve_workspace_arg(&workspace)?,
                snapshot,
                destination: resolve_path_arg_from(
                    std::env::current_dir().ok().as_deref(),
                    destination,
                    false,
                )?,
            };
            let response = send_request_to_daemon(&request).await?;
            match response {
                Response::ForkOk {
                    ws_id,
                    path,
                    source_ws_id,
                    source_snapshot_id,
                    initial_snapshot_id,
                    warnings,
                } => {
                    // Buffered like every other command: printing here would
                    // leave the shared buffer empty, and `main` would then add
                    // its timing line, so stdout would no longer parse as one
                    // JSON document.
                    if format == "json" {
                        emit_json(serde_json::json!({
                            "schema": "ws-ckpt/fork/v1",
                            "ws_id": ws_id,
                            "path": path,
                            "source": {
                                "ws_id": source_ws_id,
                                "snapshot_id": source_snapshot_id,
                            },
                            "initial_snapshot_id": initial_snapshot_id,
                            "warnings": warnings,
                        }));
                    } else {
                        println!(
                            "\x1b[32m✓ Workspace forked: {}\x1b[0m",
                            escape_terminal_text(&ws_id)
                        );
                        println!("  Path: {}", escape_terminal_text(&path));
                        println!(
                            "  Forked from: {}/{}",
                            escape_terminal_text(&source_ws_id),
                            escape_terminal_text(&source_snapshot_id)
                        );
                        println!(
                            "  Initial checkpoint: {}",
                            escape_terminal_text(&initial_snapshot_id)
                        );
                        for warning in &warnings {
                            eprintln!("\x1b[33m! {}\x1b[0m", escape_terminal_text(warning));
                        }
                    }
                }
                other => handle_response(other, &request).await?,
            }
        }
        Commands::Workspace { command } => workspace::run(command).await?,
        Commands::Promote {
            prune_root,
            options,
        } => workspace::promote(options, prune_root).await?,
        Commands::Tree {
            workspace,
            snapshot: Some(snapshot),
            all,
            format,
        } => {
            workspace::snapshots(resolve_workspace_arg(&workspace)?, snapshot, all, &format)
                .await?;
        }
        Commands::Tree {
            workspace,
            snapshot: None,
            all,
            format,
        } => {
            let request = Request::WorkspaceTree {
                workspace: resolve_workspace_arg(&workspace)?,
                all,
            };
            let response = send_request_to_daemon(&request).await?;
            match response {
                Response::WorkspaceTreeOk {
                    target_ws_id,
                    root_ws_id,
                    nodes,
                    warnings,
                } => {
                    if format == "json" {
                        emit_json(serde_json::json!({
                            "schema": WORKSPACE_TREE_JSON_SCHEMA,
                            "all": all,
                            "target_ws_id": target_ws_id,
                            "root_ws_id": root_ws_id,
                            "nodes": nodes
                                .iter()
                                .map(|node| serde_json::json!({
                                    "ws_id": node.ws_id,
                                    "path": node.path,
                                    "depth": node.depth,
                                    "source": node.source_ws_id.as_ref().map(|source| serde_json::json!({
                                        "ws_id": source,
                                        "snapshot_id": node.source_snapshot_id,
                                        "registered": node.source_registered,
                                        "available": node.source_available,
                                    })),
                                    "target": node.target,
                                    "reconnected_from": node.reconnected_from,
                                    "retained_at": node.retained_at,
                                    "recovery_pending": node.recovery_pending,
                                    "snapshot_count": node.snapshot_count,
                                }))
                                .collect::<Vec<_>>(),
                            "warnings": warnings,
                        }));
                    } else {
                        println!(
                            "\x1b[1mWorkspace forks\x1b[0m (root: {})",
                            escape_terminal_text(&root_ws_id)
                        );
                        for node in &nodes {
                            let indent = "  ".repeat(node.depth as usize);
                            let marker = if node.target { " *" } else { "" };
                            let source = workspace::describe(node);
                            println!(
                                "{}- {} {}{}{}",
                                indent,
                                escape_terminal_text(&node.ws_id),
                                escape_terminal_text(&node.path),
                                source,
                                marker
                            );
                        }
                        for warning in &warnings {
                            println!("warning: {}", escape_terminal_text(warning));
                        }
                    }
                }
                other => handle_response(other, &request).await?,
            }
        }
        Commands::Checkpoint {
            workspace,
            snapshot,
            legacy_id,
            message,
            metadata,
            guarded,
            json,
            check,
            result,
        } => {
            if guarded {
                emit_json(checkpoint::run_json(&workspace, check, result).await);
                return Ok(());
            }
            let explicit_id = match (snapshot, legacy_id) {
                (_, Some(legacy)) => {
                    eprintln!("Warning: --id/-i is deprecated, use --snapshot/-s instead");
                    Some(legacy)
                }
                (Some(s), _) => Some(s),
                (None, None) => None,
            };
            let workspace = checkpoint::prepare(&workspace, metadata.as_deref());
            if json {
                emit_json(
                    checkpoint::ordinary_json(workspace, explicit_id, message, metadata).await,
                );
                return Ok(());
            }
            let (request, response) = execute_checkpoint_request(
                workspace?,
                explicit_id,
                message,
                metadata,
                generate_auto_id,
                |request| async move { send_request_to_daemon(&request).await },
            )
            .await?;
            handle_response(response, &request).await?;
        }
        Commands::Rollback {
            workspace,
            to,
            num_ancestors,
            preview,
            guarded,
            json,
            check,
            result,
        } => {
            if json {
                let mode = if check {
                    rollback::Mode::Check
                } else if result {
                    rollback::Mode::Result
                } else if preview {
                    rollback::Mode::Preview
                } else {
                    rollback::Mode::Execute
                };
                emit_json(
                    rollback::run_json(
                        if guarded && !result {
                            resolve_guarded_registration_arg(&workspace)
                        } else {
                            resolve_workspace_arg(&workspace)
                        },
                        to,
                        num_ancestors,
                        guarded,
                        mode,
                    )
                    .await,
                );
                return Ok(());
            }
            if to.is_none() && num_ancestors.is_none() {
                anyhow::bail!("either --snapshot/-s or --num-ancestors/-n must be specified");
            }
            if preview {
                let request = Request::RollbackPreview {
                    workspace: resolve_workspace_arg(&workspace)?,
                    to,
                    num_ancestors,
                };
                let response = send_request_to_daemon(&request).await?;
                handle_rollback_preview_response(response)?;
            } else {
                let request = Request::Rollback {
                    workspace: resolve_workspace_arg(&workspace)?,
                    to,
                    num_ancestors,
                };
                let response = send_request_to_daemon(&request).await?;
                handle_response(response, &request).await?;
            }
        }
        Commands::Delete {
            workspace,
            snapshot,
            force,
        } => {
            let request = Request::Delete {
                workspace: workspace
                    .as_deref()
                    .map(resolve_workspace_arg)
                    .transpose()?,
                snapshot,
                force,
            };
            let response = send_request_to_daemon(&request).await?;
            handle_response(response, &request).await?;
        }
        Commands::List {
            workspace,
            format,
            orphans,
            limit,
            cursor,
            reverse,
        } => {
            let workspace = workspace
                .as_deref()
                .map(resolve_workspace_arg)
                .transpose()?;
            let explicit_page = limit.is_some() || cursor.is_some();
            let page_limit = limit.unwrap_or(DEFAULT_LIST_PAGE_LIMIT);
            let request_page = |cursor| {
                if reverse {
                    Request::ListPageReverse {
                        orphans_only: orphans,
                        workspace: workspace.clone(),
                        limit: page_limit,
                        cursor,
                    }
                } else {
                    Request::ListPage {
                        orphans_only: orphans,
                        workspace: workspace.clone(),
                        limit: page_limit,
                        cursor,
                    }
                }
            };
            if explicit_page {
                let response = send_request_to_daemon(&request_page(cursor)).await?;
                handle_list_page_response(response, &format, true)?;
            } else {
                let mut all = Vec::new();
                let mut next_cursor = None;
                loop {
                    let response =
                        send_request_to_daemon(&request_page(next_cursor.take())).await?;
                    next_cursor = accept_list_page(&mut all, response)?;
                    if next_cursor.is_none() {
                        break;
                    }
                }
                render_snapshot_list(all, None, &format, false)?;
            }
        }
        Commands::Diff {
            workspace,
            from,
            to,
            format,
        } => {
            let request = Request::Diff {
                workspace: resolve_workspace_arg(&workspace)?,
                from,
                to,
            };

            let response = send_request_to_daemon(&request).await?;
            handle_diff_response(response, &format)?;
        }
        Commands::Status { workspace, format } => {
            let request = Request::Status {
                workspace: workspace
                    .as_deref()
                    .map(resolve_workspace_arg)
                    .transpose()?,
            };
            let response = send_request_to_daemon(&request).await?;
            // Watcher health rides a sidecar request so the bincode status
            // layout stays byte-compatible with older daemons and the
            // cosh-ng mirror (#7592 review). An older daemon fails the
            // request and the section is simply omitted.
            let watcher_health = fetch_watcher_health().await;
            // A missing sidecar means unknown, never a claim that recovery is complete.
            let provenance = match tokio::time::timeout(
                WATCHER_HEALTH_TIMEOUT,
                try_send_request_to_daemon_silent(&Request::WorkspaceList),
            )
            .await
            {
                Ok(Ok(Response::WorkspaceListOk { nodes })) => Some(nodes),
                _ => None,
            };
            handle_status_response(response, &format, watcher_health, provenance.as_deref())?;
        }
        Commands::Cleanup {
            workspace,
            keep,
            preview: true,
        } => {
            let request = Request::CleanupPreview {
                workspace: resolve_workspace_arg(&workspace)?,
                keep: Some(keep),
            };
            // An older daemon closes the connection. Never fall back to Cleanup.
            let response = send_request_to_daemon(&request).await.context(
                "Cleanup preview failed and no snapshot was deleted; \
                 the daemon may be too old to support it",
            )?;
            handle_cleanup_preview_response(response)?;
        }
        Commands::Cleanup {
            workspace,
            keep,
            preview: false,
        } => {
            let request = Request::Cleanup {
                workspace: resolve_workspace_arg(&workspace)?,
                keep: Some(keep),
            };
            let response = send_request_to_daemon(&request).await?;
            handle_cleanup_response(response)?;
        }
        Commands::Config(args) => {
            handle_config_command(args).await?;
        }
        Commands::Reload => {
            handle_reload().await?;
        }
        Commands::Recover {
            workspace,
            all,
            force,
        } => {
            handle_recover(workspace, all, force).await?;
        }
        Commands::Unregister { workspace, force } => {
            handle_unregister(&workspace, force).await?;
        }
        Commands::Plugin { action } => {
            handle_plugin(action)?;
        }
    }
    Ok(())
}

/// Get the socket path from env or default
fn get_socket_path() -> PathBuf {
    std::env::var("WS_CKPT_SOCKET")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from(DEFAULT_SOCKET_PATH))
}

/// Reject blank workspace selectors and expand the caller's `.` and `..`.
fn workspace_value_parser() -> impl TypedValueParser<Value = String> {
    StringValueParser::new().try_map(|s: String| {
        if s.trim().is_empty() {
            return Err("workspace argument must not be empty or whitespace".to_owned());
        }
        if matches!(s.as_str(), "." | "..") {
            // These refer to the CLI's physical working directory. Only resolve
            // these two selectors: a named final symlink can be the registration.
            let path = std::fs::canonicalize(&s).map_err(|error| {
                format!("cannot resolve workspace {s:?} from current directory: {error}")
            })?;
            return path
                .into_os_string()
                .into_string()
                .map_err(|_| "workspace path is not valid UTF-8".to_owned());
        }
        Ok(s)
    })
}

/// Snapshot id becomes a path component; blanks and `/\`/`.`/`..` would
/// produce records the lookup paths can't address.
fn snapshot_id_value_parser() -> impl TypedValueParser<Value = String> {
    StringValueParser::new().try_map(|s: String| {
        if s.trim().is_empty() {
            return Err("snapshot id must not be empty or whitespace");
        }
        if s.contains('/') || s.contains('\\') || s == "." || s == ".." {
            return Err("snapshot id must not contain path separators or be '.'/'..'");
        }
        Ok(s)
    })
}

/// Generate a unique auto checkpoint ID with a timestamp prefix and 48-bit
/// random hex suffix (`ckpt-YYYYMMDDTHHmmss.fff-xxxxxxxxxxxx`).
fn generate_auto_id() -> String {
    let now = chrono::Utc::now();
    format!(
        "{}-{:012x}",
        now.format("ckpt-%Y%m%dT%H%M%S%.3f"),
        auto_id_suffix(now)
    )
}

fn auto_id_suffix(now: chrono::DateTime<chrono::Utc>) -> u64 {
    let mut bytes = [0u8; 8];
    if std::fs::File::open("/dev/urandom")
        .and_then(|mut file| file.read_exact(&mut bytes[..6]))
        .is_ok()
    {
        return u64::from_le_bytes(bytes);
    }
    auto_id_fallback_suffix(now)
}

fn auto_id_fallback_suffix(now: chrono::DateTime<chrono::Utc>) -> u64 {
    static FALLBACK_SEQ: AtomicU64 = AtomicU64::new(0);
    let seq = FALLBACK_SEQ.fetch_add(1, Ordering::Relaxed);
    let mut hasher = RandomState::new().build_hasher();
    process::id().hash(&mut hasher);
    seq.hash(&mut hasher);
    now.timestamp_subsec_nanos().hash(&mut hasher);
    hasher.finish() & 0x0000_ffff_ffff_ffff
}

/// Send a checkpoint request, retrying with a fresh auto-generated ID when the
/// caller omitted `--snapshot`/`--id` and the daemon reports a collision.
///
/// Explicit snapshot IDs are sent once without retry so duplicate caller IDs
/// keep failing with `ErrorCode::SnapshotAlreadyExists`.
async fn execute_checkpoint_request<G, S, Fut, E>(
    workspace: String,
    explicit_id: Option<String>,
    message: Option<String>,
    metadata: Option<String>,
    mut generate_id: G,
    mut send: S,
) -> Result<(Request, Response), E>
where
    G: FnMut() -> String,
    S: FnMut(Request) -> Fut,
    Fut: Future<Output = Result<Response, E>>,
{
    if let Some(id) = explicit_id {
        let request = Request::Checkpoint {
            workspace,
            id,
            message,
            metadata,
            pin: false,
        };
        let response = send(request.clone()).await?;
        return Ok((request, response));
    }

    let mut attempt = 0;
    loop {
        attempt += 1;
        let request = Request::Checkpoint {
            workspace: workspace.clone(),
            id: generate_id(),
            message: message.clone(),
            metadata: metadata.clone(),
            pin: false,
        };
        let response = send(request.clone()).await?;
        let is_collision = matches!(
            response,
            Response::Error {
                code: ErrorCode::SnapshotAlreadyExists,
                ..
            }
        );
        if !is_collision || attempt >= AUTO_ID_MAX_ATTEMPTS {
            return Ok((request, response));
        }
    }
}

const ADAPTER_RELATIVE_ROOT: &str = "anolisa/adapters/ws-ckpt";
const STANDALONE_ADAPTER_RELATIVE_ROOT: &str = "ws-ckpt/adapters";
const SYSTEM_ADAPTER_DATA_DIRS: [&str; 2] = ["/usr/share", "/usr/local/share"];

fn executable_install_prefix(path: &Path) -> Option<&Path> {
    let bin = path.parent()?;
    if bin.file_name()? == "bin" {
        bin.parent()
    } else {
        None
    }
}

fn plugin_adapter_roots(
    home: Option<&Path>,
    executable: Option<&Path>,
    target_dir: Option<&Path>,
    system_data_dirs: &[PathBuf],
) -> Vec<PathBuf> {
    let mut roots = Vec::new();
    if let Some(prefix) = target_dir {
        for relative in [ADAPTER_RELATIVE_ROOT, STANDALONE_ADAPTER_RELATIVE_ROOT] {
            roots.push(prefix.join("share").join(relative));
        }
    }
    if let Some(prefix) = executable.and_then(executable_install_prefix) {
        // Prefer the independent resources installed alongside this binary.
        let root = prefix.join("share").join(STANDALONE_ADAPTER_RELATIVE_ROOT);
        if !roots.contains(&root) {
            roots.push(root);
        }
    }
    roots.extend(
        system_data_dirs
            .iter()
            .map(|data_dir| data_dir.join(ADAPTER_RELATIVE_ROOT)),
    );
    if let Some(home) = home {
        roots.push(home.join(".local/share").join(ADAPTER_RELATIVE_ROOT));
    }
    // The binary prefix permits namespaced installations outside /usr/local.
    if let Some(prefix) = executable.and_then(executable_install_prefix) {
        let root = prefix.join("share").join(ADAPTER_RELATIVE_ROOT);
        if !roots.contains(&root) {
            roots.push(root);
        }
    }
    for data_dir in system_data_dirs {
        let root = data_dir.join(STANDALONE_ADAPTER_RELATIVE_ROOT);
        if !roots.contains(&root) {
            roots.push(root);
        }
    }
    roots
}

fn plugin_script_prefix<'a>(adapter_dir: &Path, executable: Option<&'a Path>) -> Option<&'a Path> {
    let prefix = executable.and_then(executable_install_prefix)?;
    let adapter_root = adapter_dir.parent()?;
    let standard_prefix = prefix == Path::new("/usr") || prefix == Path::new("/usr/local");
    if adapter_root == prefix.join("share").join(STANDALONE_ADAPTER_RELATIVE_ROOT)
        || (!standard_prefix && adapter_root == prefix.join("share").join(ADAPTER_RELATIVE_ROOT))
    {
        Some(prefix)
    } else {
        None
    }
}

fn plugin_script_command(script: &Path, adapter_dir: &Path) -> std::process::Command {
    let mut command = std::process::Command::new("bash");
    command.arg(script);
    if std::env::var_os("ANOLISA_TARGET_DIR").is_none() {
        let executable = std::env::current_exe().ok();
        if let Some(prefix) = plugin_script_prefix(adapter_dir, executable.as_deref()) {
            // The adapter scripts use this prefix to find its plugin and skill payloads.
            command.env("ANOLISA_TARGET_DIR", prefix);
        }
    }
    command
}

fn resolve_plugin_adapter_dir(
    runtime_dir: &str,
    required_scripts: &[&str],
    adapter_roots: &[PathBuf],
) -> Result<PathBuf> {
    let candidates = adapter_roots
        .iter()
        .map(|root| root.join(runtime_dir))
        .collect::<Vec<_>>();

    if let Some(candidate) = candidates.iter().find(|candidate| {
        required_scripts
            .iter()
            .all(|script| candidate.join(script).is_file())
    }) {
        return Ok(candidate.clone());
    }

    let searched = candidates
        .iter()
        .flat_map(|candidate| {
            required_scripts
                .iter()
                .map(move |script| format!("  - {}", candidate.join(script).display()))
        })
        .collect::<Vec<_>>()
        .join("\n");
    anyhow::bail!(
        "cannot find a complete ws-ckpt {runtime_dir} adapter; searched:\n{searched}\nis ws-ckpt installed?"
    )
}

fn handle_plugin(action: PluginAction) -> Result<()> {
    let home = std::env::var_os("HOME")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from);
    let executable = std::env::current_exe().ok();
    let target_dir = std::env::var_os("ANOLISA_TARGET_DIR")
        .filter(|value| !value.is_empty())
        .map(PathBuf::from);
    let system_data_dirs = SYSTEM_ADAPTER_DATA_DIRS.map(PathBuf::from);
    let adapter_roots = plugin_adapter_roots(
        home.as_deref(),
        executable.as_deref(),
        target_dir.as_deref(),
        &system_data_dirs,
    );
    handle_plugin_with_adapter_roots(action, &adapter_roots)
}

#[cfg(test)]
fn handle_plugin_with_adapter_root(action: PluginAction, adapter_root: &Path) -> Result<()> {
    handle_plugin_with_adapter_roots(action, &[adapter_root.to_path_buf()])
}

fn handle_plugin_with_adapter_roots(action: PluginAction, adapter_roots: &[PathBuf]) -> Result<()> {
    let (runtime, runtime_dir) = match &action {
        PluginAction::Install { runtime } | PluginAction::Uninstall { runtime } => match runtime {
            PluginRuntime::Openclaw => (runtime, "openclaw"),
            PluginRuntime::Hermes => (runtime, "hermes"),
        },
    };

    let action_script = match &action {
        PluginAction::Install { .. } => format!("install-{runtime_dir}.sh"),
        PluginAction::Uninstall { .. } => format!("uninstall-{runtime_dir}.sh"),
    };
    let detect_script = format!("detect-{runtime_dir}.sh");
    let required_scripts = match (&action, runtime) {
        (PluginAction::Install { .. }, PluginRuntime::Openclaw) => vec![
            detect_script.as_str(),
            action_script.as_str(),
            "lib-discover.sh",
            "lib-openclaw.sh",
        ],
        (PluginAction::Uninstall { .. }, PluginRuntime::Openclaw) => {
            vec![action_script.as_str(), "lib-openclaw.sh"]
        }
        (PluginAction::Install { .. }, PluginRuntime::Hermes) => vec![
            detect_script.as_str(),
            action_script.as_str(),
            "lib-discover.sh",
        ],
        (PluginAction::Uninstall { .. }, PluginRuntime::Hermes) => {
            vec![action_script.as_str()]
        }
    };
    let adapter_dir = resolve_plugin_adapter_dir(runtime_dir, &required_scripts, adapter_roots)?;

    if let PluginAction::Install { .. } = &action {
        let detect_script = adapter_dir.join(detect_script);
        let detect_code = plugin_script_command(&detect_script, &adapter_dir)
            .status()
            .with_context(|| format!("failed to run {}", detect_script.display()))?
            .code()
            .unwrap_or(-1);
        match detect_code {
            0 => match runtime {
                PluginRuntime::Openclaw => {
                    // Reinstall also reconciles the tool allowlist after configuration drift.
                    eprintln!("openclaw plugin already installed; refreshing configuration");
                }
                PluginRuntime::Hermes => {
                    eprintln!("hermes plugin already installed");
                    return Ok(());
                }
            },
            1 => {}
            2 => anyhow::bail!("missing prerequisites for {runtime:?}"),
            _ => anyhow::bail!("detect failed for {runtime:?} (exit {detect_code})"),
        }
    }

    let script_path = adapter_dir.join(&action_script);
    let status = plugin_script_command(&script_path, &adapter_dir)
        .status()
        .with_context(|| format!("failed to run {}", script_path.display()))?;

    if !status.success() {
        let verb = match action {
            PluginAction::Install { .. } => "install",
            PluginAction::Uninstall { .. } => "uninstall",
        };
        anyhow::bail!(
            "{verb} failed for {runtime:?} (exit {})",
            status.code().unwrap_or(-1)
        );
    }
    Ok(())
}

/// Resolve workspace identifier: convert filesystem paths to absolute,
/// pass workspace IDs through unchanged.
///
/// IMPORTANT: We must NOT follow symlinks here. With symlink-based workspaces,
/// the user-facing path is a symlink (e.g. `/tmp/test-ws -> /mnt/btrfs-workspace/ws-xxx`).
/// The daemon registers the symlink path, so we must preserve it.
///
/// `workspace_value_parser` has already rejected blanks and expanded standalone
/// `.` and `..` in the caller's directory.
///
/// A relative selector must be resolved here or not sent at all: the daemon
/// canonicalizes a relative selector in its own working directory, so an
/// unresolved name can select a different workspace than the caller meant.
fn resolve_workspace_arg(workspace: &str) -> Result<String> {
    resolve_workspace_arg_from(std::env::current_dir().ok().as_deref(), workspace)
}

/// Resolve a guarded registration path without following registration symlinks.
fn resolve_guarded_registration_arg(workspace: &str) -> Result<String> {
    let resolved = resolve_workspace_arg(workspace)?;
    if std::path::Path::new(workspace).is_absolute() {
        return Ok(resolved);
    }
    // Exact registration lookup compares strings. Remove redundant dots in
    // caller-relative paths, retaining parents for the daemon to reject.
    let path: std::path::PathBuf = std::path::Path::new(&resolved).components().collect();
    path.into_os_string()
        .into_string()
        .map_err(|_| anyhow::anyhow!("workspace path is not valid UTF-8"))
}

/// [`resolve_workspace_arg`] against an explicit working directory, so the
/// conversion is testable without depending on the test process's directory.
fn resolve_workspace_arg_from(cwd: Option<&std::path::Path>, workspace: &str) -> Result<String> {
    // Only the daemon's generated ID format passes through as an ID. A bare
    // `ws-` name outside that format (e.g. `ws-project`) is a relative
    // directory like any other separator-free name such as `relws`; treating
    // it as an ID would fail daemon lookup for a directory the caller can see.
    if is_generated_ws_id(workspace) {
        return Ok(workspace.to_string());
    }
    resolve_path_arg_from(cwd, workspace, true)
}

/// Whether a selector matches the daemon's generated workspace ID format:
/// `ws-` plus six lowercase hex digits (the SHA-256 path-hash prefix),
/// optionally followed by a decimal collision suffix (`-2`, `-3`, ...).
///
/// Mirrors `generate_ws_id_base` and the collision-counter loop in the
/// daemon's `workspace_mgr`; CLI and daemon always ship the same version.
/// The grammar excludes path separators, so a match is a single component.
fn is_generated_ws_id(workspace: &str) -> bool {
    let Some(rest) = workspace.strip_prefix("ws-") else {
        return false;
    };
    let (hash, suffix) = match rest.split_once('-') {
        Some((hash, suffix)) => (hash, Some(suffix)),
        None => (rest, None),
    };
    if hash.len() != 6 || !hash.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
        return false;
    }
    match suffix {
        // The collision counter is a u32 rendered without leading zeros,
        // starting at 2 (the daemon's canonical workspace ID grammar).
        Some(suffix) => {
            !suffix.is_empty()
                && suffix.bytes().all(|b| b.is_ascii_digit())
                && !suffix.starts_with('0')
                && suffix.parse::<u32>().is_ok_and(|value| value >= 2)
        }
        None => true,
    }
}

/// Resolve an init target as a filesystem path, including bare `ws-*` names.
fn resolve_init_workspace_arg(workspace: &str) -> Result<String> {
    resolve_init_workspace_arg_from(std::env::current_dir().ok().as_deref(), workspace)
}

/// [`resolve_init_workspace_arg`] against an explicit working directory.
fn resolve_init_workspace_arg_from(
    cwd: Option<&std::path::Path>,
    workspace: &str,
) -> Result<String> {
    resolve_path_arg_from(cwd, workspace, false)
}

fn resolve_path_arg_from(
    cwd: Option<&std::path::Path>,
    workspace: &str,
    allow_workspace_id: bool,
) -> Result<String> {
    let path = std::path::Path::new(workspace);
    // Convert to absolute path WITHOUT following symlinks.
    if path.is_absolute() {
        return Ok(workspace.to_string());
    }
    let cwd = cwd.ok_or_else(|| {
        anyhow::anyhow!(
            "cannot resolve relative workspace {workspace:?}: the current directory is unavailable"
        )
    })?;
    // A lossy conversion would replace unreadable bytes with U+FFFD and name a
    // different, valid directory, so refuse the selector instead.
    cwd.join(workspace)
        .into_os_string()
        .into_string()
        .map_err(|_| {
            let guidance = if allow_workspace_id {
                "pass an absolute path or a workspace ID"
            } else {
                "pass an absolute path"
            };
            anyhow::anyhow!(
                "cannot resolve relative workspace {workspace:?}: the current directory is not valid UTF-8; {guidance}"
            )
        })
}

/// Send a request to the daemon via Unix Socket and receive a response
async fn send_request_to_daemon(request: &Request) -> Result<Response> {
    match send_request(request, configured_peer_uid()?).await {
        Ok(response) => Ok(response),
        Err(IpcFailure::Connect(error)) => match error.kind() {
            io::ErrorKind::NotFound => {
                eprintln!("\x1b[31m\u{2717} Daemon is not running.\x1b[0m");
                eprintln!("  Start the systemd service `ws-ckpt`, or its daemon container.");
                process::exit(1);
            }
            io::ErrorKind::ConnectionRefused => {
                eprintln!(
                    "\x1b[33m\u{26a0} Daemon is starting up. Please retry in a few seconds.\x1b[0m"
                );
                process::exit(1);
            }
            _ => Err(IpcFailure::Connect(error).into_error()),
        },
        Err(error) => Err(error.into_error()),
    }
}

enum IpcFailure {
    Connect(io::Error),
    BeforeSend(anyhow::Error),
    PossiblyApplied(anyhow::Error),
}

impl IpcFailure {
    fn into_error(self) -> anyhow::Error {
        match self {
            Self::Connect(error) => anyhow::Error::new(error).context(format!(
                "Failed to connect to ws-ckpt daemon ({})",
                get_socket_path().display()
            )),
            Self::BeforeSend(error) | Self::PossiblyApplied(error) => error,
        }
    }
}

fn effective_uid() -> Result<u32> {
    // The credentials on a local socket pair describe the process that created it.
    let (stream, _peer) = UnixStream::pair()?;
    Ok(stream.peer_cred()?.uid())
}

fn configured_peer_uid() -> Result<Option<u32>> {
    (std::env::var("WS_CKPT_REQUIRE_TRUSTED_PEER").as_deref() == Ok("1"))
        .then(effective_uid)
        .transpose()
}

fn verify_peer(stream: &UnixStream, caller_uid: u32) -> Result<()> {
    let uid = stream
        .peer_cred()
        .context("read ws-ckpt peer credentials")?
        .uid();
    anyhow::ensure!(
        uid == 0 || uid == caller_uid,
        "untrusted ws-ckpt socket peer UID {uid}"
    );
    Ok(())
}

async fn send_request(
    request: &Request,
    trusted_peer_uid: Option<u32>,
) -> std::result::Result<Response, IpcFailure> {
    let mut stream = UnixStream::connect(get_socket_path())
        .await
        .map_err(IpcFailure::Connect)?;
    if let Some(uid) = trusted_peer_uid {
        verify_peer(&stream, uid).map_err(IpcFailure::BeforeSend)?;
    }

    let frame = encode_frame(request).map_err(|error| IpcFailure::BeforeSend(error.into()))?;
    // write_all can fail after transmitting part of the request.
    exchange_frame(&mut stream, &frame)
        .await
        .map_err(IpcFailure::PossiblyApplied)
}

async fn exchange_frame(stream: &mut UnixStream, frame: &[u8]) -> Result<Response> {
    stream
        .write_all(frame)
        .await
        .context("failed to send request")?;
    let len = stream
        .read_u32_le()
        .await
        .context("failed to read response length")?;
    anyhow::ensure!(
        len <= MAX_FRAME_SIZE,
        "Response frame too large: {len} bytes (max {MAX_FRAME_SIZE})"
    );
    let mut payload = vec![0; len as usize];
    stream
        .read_exact(&mut payload)
        .await
        .context("failed to read response payload")?;
    Ok(decode_payload(&payload)?)
}

/// Best-effort pre-view reload. `None` = global only; `Some(ws)` = global + that ws.
/// Global daemon config reload is root-only, so non-root callers skip it to avoid
/// spurious permission-denied warnings on read-only workspace config views.
async fn try_reload_daemon_for_view(workspace: Option<&str>) {
    use std::os::unix::fs::MetadataExt;
    if std::fs::metadata("/proc/self").is_ok_and(|meta| meta.uid() == 0) {
        silent_reload(&Request::ReloadGlobalConfig).await;
    }
    if let Some(ws) = workspace {
        // The view request below reports an unresolvable selector; the
        // best-effort reload must not send it unresolved.
        if let Ok(workspace) = resolve_workspace_arg(ws) {
            silent_reload(&Request::ReloadWorkspacePolicy { workspace }).await;
        }
    }
}

async fn silent_reload(req: &Request) {
    match try_send_request_to_daemon_silent(req).await {
        Ok(Response::ReloadConfigOk { .. }) | Err(_) => {}
        Ok(Response::Error { message, .. }) => {
            eprintln!(
                "\x1b[33m\u{26a0} View may be stale: daemon reload failed: {}\x1b[0m",
                escape_terminal_text(&message)
            );
        }
        Ok(_) => {}
    }
}

/// Silent IPC: errors bubble up so the caller can ignore them; never `process::exit`.
async fn try_send_request_to_daemon_silent(request: &Request) -> Result<Response> {
    send_request(request, configured_peer_uid()?)
        .await
        .map_err(IpcFailure::into_error)
}

/// Emit a best-effort advisory to stderr when any threshold is crossed.
/// Silent on timeout/IPC error; `fs_total_bytes == 0` skips only the fs warning.
async fn print_health_advisory_if_needed() {
    let (over_limit_workspace_count, fs_total_bytes, fs_used_bytes) = match tokio::time::timeout(
        ADVISORY_TIMEOUT,
        try_send_request_to_daemon_silent(&Request::HealthAdvisory),
    )
    .await
    {
        Ok(Ok(Response::HealthAdvisoryOk {
            over_limit_workspace_count,
            fs_total_bytes,
            fs_used_bytes,
        })) => (over_limit_workspace_count, fs_total_bytes, fs_used_bytes),
        _ => return,
    };

    let snapshot_warning: Option<String> = if over_limit_workspace_count > 0 {
        Some(format!(
            "{} workspace(s) have more than {} snapshots. Run `ws-ckpt status` to see details",
            over_limit_workspace_count, ADVISORY_SNAPSHOT_LIMIT
        ))
    } else {
        None
    };

    let fs_warning: Option<String> = if fs_total_bytes > 0 {
        let pct = (fs_used_bytes as f64 / fs_total_bytes as f64) * 100.0;
        if pct > ADVISORY_FS_USAGE_PCT {
            Some(format!(
                "btrfs backend usage above {}% (current: {:.1}%)",
                ADVISORY_FS_USAGE_PCT, pct
            ))
        } else {
            None
        }
    } else {
        None
    };

    if snapshot_warning.is_none() && fs_warning.is_none() {
        return;
    }

    eprintln!();
    if let Some(msg) = &snapshot_warning {
        eprintln!("\x1b[33m\u{26a0} Warning: {}.\x1b[0m", msg);
    }
    if let Some(msg) = &fs_warning {
        eprintln!("\x1b[33m\u{26a0} Warning: {}.\x1b[0m", msg);
    }
    eprintln!();
    eprintln!("\x1b[33m  Manual cleanup:   ws-ckpt cleanup -w <workspace> --keep <N>\x1b[0m");
    eprintln!("\x1b[33m  Or enable auto-cleanup for all workspaces:\x1b[0m");
    eprintln!("\x1b[33m      ws-ckpt config -g --enable-auto-cleanup \\\x1b[0m");
    eprintln!("\x1b[33m                        --auto-cleanup-keep <NUM|DURATION> \\\x1b[0m");
    eprintln!("\x1b[33m                        --auto-cleanup-interval <SECONDS>\x1b[0m");
    eprintln!("\x1b[33m  Suggested values:\x1b[0m");
    eprintln!("\x1b[33m      ws-ckpt config -g --enable-auto-cleanup --auto-cleanup-keep 1000 --auto-cleanup-interval 86400\x1b[0m");
}

/// Handle the response, printing formatted output.
/// If ConfirmationRequired, prompt user and re-send with force=true.
async fn handle_response(response: Response, original_request: &Request) -> Result<()> {
    match response {
        Response::InitOk { ws_id } => {
            println!(
                "\x1b[32m✓ Workspace initialized: {}\x1b[0m",
                escape_terminal_text(&ws_id)
            );
        }
        Response::CheckpointOk { snapshot_id } => {
            println!(
                "\x1b[32m✓ Checkpoint created: {}\x1b[0m",
                escape_terminal_text(&snapshot_id)
            );
        }
        Response::RollbackOk { from, to } => {
            println!(
                "\x1b[32m✓ Rolled back workspace {} to snapshot: {}\x1b[0m",
                escape_terminal_text(&from),
                escape_terminal_text(&to)
            );
        }
        Response::DeleteOk { target } => {
            println!(
                "\x1b[32m✓ Deleted: {}\x1b[0m",
                escape_terminal_text(&target)
            );
        }
        Response::RecoverWithWarning { workspace, warning } => {
            print_recovery_warning(&warning);
            println!("Workspace recovered: {}", escape_terminal_text(&workspace));
        }
        Response::RecoverOk { workspace } => {
            println!(
                "\x1b[32m\u{2713} Workspace recovered: {}\x1b[0m",
                escape_terminal_text(&workspace)
            );
        }
        Response::Error {
            code: ErrorCode::ConfirmationRequired,
            message,
        } => {
            eprintln!("\x1b[33m⚠ {}\x1b[0m", message);
            eprint!("Confirm operation? [y/N]: ");
            io::stderr().flush()?;

            let stdin = io::stdin();
            let mut line = String::new();
            stdin.lock().read_line(&mut line)?;

            if line.trim().eq_ignore_ascii_case("y") {
                // Re-send with force=true
                let force_request = match original_request {
                    Request::Delete {
                        workspace,
                        snapshot,
                        ..
                    } => Request::Delete {
                        workspace: workspace.clone(),
                        snapshot: snapshot.clone(),
                        force: true,
                    },
                    _ => {
                        anyhow::bail!("unexpected ConfirmationRequired for non-delete request");
                    }
                };
                let response = send_request_to_daemon(&force_request).await?;
                Box::pin(handle_response(response, &force_request)).await?;
            } else {
                println!("Operation cancelled");
            }
        }
        Response::Error {
            code: ErrorCode::SnapshotAlreadyExists,
            message,
        } => {
            eprintln!("\x1b[31m✗ {}\x1b[0m", message);
            eprintln!("  Please use a different snapshot ID.");
            process::exit(1);
        }
        Response::Error {
            code: ErrorCode::DiskSpaceInsufficient,
            message,
        } => {
            eprintln!("\x1b[31m\u{2717} {}\x1b[0m", message);
            eprintln!("  Use 'ws-ckpt delete' to remove old snapshots, or free disk space.");
            process::exit(1);
        }
        Response::Error {
            code: ErrorCode::SnapshotNotFound,
            message,
        } => {
            eprintln!("\x1b[31m✗ {}\x1b[0m", message);
            eprintln!("  Use 'ws-ckpt list' to view available snapshots.");
            process::exit(1);
        }
        Response::Error {
            code: ErrorCode::WorkspaceNotFound,
            message,
        } => {
            eprintln!("\x1b[31m✗ {}\x1b[0m", message);
            eprintln!("  Use 'ws-ckpt init' to initialize, or 'ws-ckpt list' to view workspaces.");
            process::exit(1);
        }
        Response::Error {
            code: ErrorCode::CwdOccupied,
            message,
        } => {
            eprintln!("\x1b[31m✗ {}\x1b[0m", message);
            eprintln!(
                "  Tip: inspect each PID above with `ps -fp <PID>`, then cd them out or kill."
            );
            eprintln!(
                "  (cwd may be a bind-mount alias of the workspace, not the workspace path.)"
            );
            process::exit(1);
        }
        Response::Error {
            code: ErrorCode::CwdScanFailed,
            message,
        } => {
            eprintln!("\x1b[31m✗ {}\x1b[0m", message);
            eprintln!("  This is typically transient — retry the command.");
            process::exit(1);
        }
        Response::Error { code, message } => {
            eprintln!("\x1b[31mError [{:?}]: {}\x1b[0m", code, message);
            process::exit(1);
        }
        Response::CheckpointSkipped { reason } => {
            eprintln!("\x1b[33m\u{26a0} {}\x1b[0m", reason);
        }
        _ => {
            // Phase 2 responses are handled by dedicated functions
            eprintln!("\x1b[33mUnexpected response type\x1b[0m");
        }
    }
    Ok(())
}

fn accept_list_page(all: &mut Vec<SnapshotListItem>, response: Response) -> Result<Option<String>> {
    match response {
        Response::ListPageOk {
            snapshots,
            next_cursor,
        } => {
            all.extend(snapshots);
            Ok(next_cursor)
        }
        Response::Error { code, message } => anyhow::bail!("list failed [{code:?}]: {message}"),
        _ => anyhow::bail!("unexpected response type while listing snapshots"),
    }
}

fn snapshot_item_json(item: &SnapshotListItem) -> Result<serde_json::Value> {
    match item {
        SnapshotListItem::Full(entry) => Ok(serde_json::to_value(entry)?),
        SnapshotListItem::Summary(summary) => Ok(serde_json::json!({
            "id": summary.id,
            "workspace": summary.workspace,
            "meta": {
                "created_at": summary.created_at,
                "pinned": summary.pinned,
                "missing": summary.missing,
            },
            "detail": "summary",
            "omitted_fields": summary.omitted_fields,
        })),
    }
}

fn render_snapshot_list(
    snapshots: Vec<SnapshotListItem>,
    next_cursor: Option<String>,
    format: &str,
    explicit_page: bool,
) -> Result<()> {
    if format == "json" {
        let values = snapshots
            .iter()
            .map(snapshot_item_json)
            .collect::<Result<Vec<_>>>()?;
        if explicit_page {
            emit_json(serde_json::json!({
                "snapshots": values,
                "next_cursor": next_cursor,
            }));
        } else {
            emit_json(serde_json::Value::Array(values));
        }
        return Ok(());
    }

    write_snapshot_table(&mut io::stdout().lock(), &snapshots, next_cursor.as_deref())
}

fn write_snapshot_table(
    writer: &mut impl Write,
    snapshots: &[SnapshotListItem],
    next_cursor: Option<&str>,
) -> Result<()> {
    if snapshots.is_empty() {
        writeln!(writer, "No snapshots found.")?;
        if let Some(cursor) = next_cursor {
            writeln!(writer, "Next cursor: {cursor}")?;
        }
        return Ok(());
    }

    let hdr_ws = "WORKSPACE";
    let hdr_snap = "SNAPSHOT";
    let offset_secs = chrono::Local::now().offset().local_minus_utc();
    let sign = if offset_secs >= 0 { '+' } else { '-' };
    let h = offset_secs.abs() / 3600;
    let m = (offset_secs.abs() % 3600) / 60;
    let local_offset = if m == 0 {
        format!("{sign}{h}")
    } else {
        format!("{sign}{h}:{m:02}")
    };
    let hdr_date_owned = format!("CREATED (UTC{local_offset})");
    let hdr_date = hdr_date_owned.as_str();
    let hdr_msg = "MESSAGE";
    let rows: Vec<_> = snapshots
        .iter()
        .map(|item| {
            let (workspace, id, created_at, pinned, message) = match item {
                SnapshotListItem::Full(entry) => (
                    entry.workspace.as_str(),
                    if entry.meta.missing {
                        format!("{} [MISSING]", entry.id)
                    } else {
                        entry.id.clone()
                    },
                    entry.meta.created_at,
                    entry.meta.pinned,
                    entry.meta.message.as_deref().unwrap_or("-").to_string(),
                ),
                SnapshotListItem::Summary(summary) => (
                    summary.workspace.as_str(),
                    format!(
                        "{}{} [SUMMARY]",
                        summary.id,
                        if summary.missing { " [MISSING]" } else { "" }
                    ),
                    summary.created_at,
                    summary.pinned,
                    format!("details omitted: {}", summary.omitted_fields.join(", ")),
                ),
            };
            (
                escape_terminal_text(workspace),
                escape_terminal_text(&id),
                created_at,
                pinned,
                escape_terminal_text(&message),
            )
        })
        .collect();
    let w_ws = rows
        .iter()
        .map(|row| row.0.chars().count())
        .max()
        .unwrap_or(0)
        .max(hdr_ws.len());
    let w_snap = rows
        .iter()
        .map(|row| row.1.chars().count())
        .max()
        .unwrap_or(0)
        .max(hdr_snap.len());
    let w_date = 19_usize.max(hdr_date.len());
    writeln!(
        writer,
        "{:<w_ws$} {:<w_snap$} {:<w_date$} PINNED {}",
        hdr_ws, hdr_snap, hdr_date, hdr_msg,
    )?;
    writeln!(
        writer,
        "{}",
        "-".repeat(w_ws + w_snap + w_date + hdr_msg.len() + 10)
    )?;
    for (workspace, id, created_at, pinned, message) in &rows {
        writeln!(
            writer,
            "{:<w_ws$} {:<w_snap$} {:<w_date$} {:<6} {}",
            workspace,
            id,
            created_at
                .with_timezone(&chrono::Local)
                .format("%Y-%m-%d %H:%M:%S"),
            pinned,
            message,
        )?;
    }
    writeln!(writer, "\nTotal: {} snapshot(s)", snapshots.len())?;
    if let Some(cursor) = next_cursor {
        writeln!(
            writer,
            "More snapshots are available. Next cursor: {cursor}"
        )?;
    }
    Ok(())
}

fn handle_list_page_response(response: Response, format: &str, explicit_page: bool) -> Result<()> {
    match response {
        Response::ListPageOk {
            snapshots,
            next_cursor,
        } => render_snapshot_list(snapshots, next_cursor, format, explicit_page),
        Response::Error { code, message } => anyhow::bail!("list failed [{code:?}]: {message}"),
        _ => anyhow::bail!("unexpected response type while listing snapshots"),
    }
}

/// Handle DiffOk response, formatting diff entries.
fn handle_diff_response(response: Response, format: &str) -> Result<()> {
    match response {
        Response::DiffOk { changes } => {
            if format == "json" {
                emit_json(serde_json::json!({ "changes": changes }));
            } else {
                print_diff_entries(&changes);
            }
        }
        Response::Error { code, message } => {
            eprintln!("\x1b[31mError [{:?}]: {}\x1b[0m", code, message);
            process::exit(1);
        }
        _ => anyhow::bail!("unexpected response type while reading diff"),
    }
    Ok(())
}

/// Handle RollbackPreviewOk response, formatting the rollback diff summary.
fn handle_rollback_preview_response(response: Response) -> Result<()> {
    match response {
        Response::RollbackPreviewOk { to, changes } => {
            println!("\x1b[1mRollback preview (no changes applied)\x1b[0m");
            println!("Target snapshot: {}\n", to);
            println!("Changes since target snapshot (rollback will revert these):");
            print_diff_entries(&changes);
        }
        Response::Error { code, message } => {
            eprintln!("\x1b[31mError [{:?}]: {}\x1b[0m", code, message);
            process::exit(1);
        }
        _ => anyhow::bail!("unexpected response type while reading rollback preview"),
    }
    Ok(())
}

fn print_diff_entries(changes: &[ws_ckpt_common::DiffEntry]) {
    if changes.is_empty() {
        println!("No differences found.");
        return;
    }

    for entry in changes {
        println!("{}", format_diff_entry(entry));
    }
    println!("\n{} change(s)", changes.len());
}

fn format_diff_entry(entry: &ws_ckpt_common::DiffEntry) -> String {
    let marker = match entry.change_type {
        ChangeType::Added => "\x1b[32m+",
        ChangeType::Deleted => "\x1b[31m-",
        ChangeType::Modified => "\x1b[33mM",
        ChangeType::Renamed => "\x1b[36mR",
    };
    let detail = entry
        .detail
        .as_deref()
        .map(|detail| format!(" ({})", escape_terminal_text(detail)))
        .unwrap_or_default();
    format!(
        "{}  {}{}\x1b[0m",
        marker,
        escape_terminal_text(&entry.path),
        detail
    )
}

fn print_recovery_warning(warning: &str) {
    if let Some(formatted) = warning.strip_prefix('\n') {
        eprintln!("WARNING: {formatted}");
    } else {
        // Older daemons may interpolate raw paths into the warning.
        eprintln!("WARNING: {}", escape_terminal_text(warning));
    }
}

/// Handle StatusOk response, formatting the status report.
/// Fetch watcher health from the daemon. `None` on any error, timeout, or
/// older daemon (which cannot decode the request and drops the
/// connection): the caller then omits the section instead of failing
/// `status`.
async fn fetch_watcher_health() -> Option<(Vec<String>, u64)> {
    match tokio::time::timeout(
        WATCHER_HEALTH_TIMEOUT,
        try_send_request_to_daemon_silent(&Request::WatcherHealth),
    )
    .await
    {
        Ok(Ok(Response::WatcherHealthOk {
            workspaces_without_watcher,
            watcher_queue_overflows,
        })) => Some((workspaces_without_watcher, watcher_queue_overflows)),
        _ => None,
    }
}

/// Restrict the global watcher-health sidecar to the workspaces the status
/// report actually covers.
///
/// The sidecar request carries no scope parameter (its shape is
/// wire-frozen: `Request::WatcherHealth` is a unit variant), so the daemon
/// answers with every registered workspace's watcher state. A scoped
/// `status --workspace A` must not import unrelated workspaces' failures:
/// with healthy A and degraded B it used to list only A under
/// `workspaces` but B under `workspaces_without_watcher` (#7592 review).
/// For a global report the filter is the identity — both lists enumerate
/// the same registered workspaces.
fn scope_watcher_health_to_report(
    health: Option<(Vec<String>, u64)>,
    report: &StatusReport,
) -> Option<(Vec<String>, u64)> {
    health.map(|(workspaces_without_watcher, watcher_queue_overflows)| {
        let scoped: Vec<String> = workspaces_without_watcher
            .into_iter()
            .filter(|degraded| report.workspaces.iter().any(|ws| &ws.ws_id == degraded))
            .collect();
        (scoped, watcher_queue_overflows)
    })
}

/// Handle StatusOk response.
///
/// `watcher_health` is the sidecar data from [`fetch_watcher_health`];
/// `None` means the daemon did not answer it (older daemon or timeout) and
/// the watcher section is omitted.
fn handle_status_response(
    response: Response,
    format: &str,
    watcher_health: Option<(Vec<String>, u64)>,
    provenance: Option<&[ws_ckpt_common::WorkspaceTreeNode]>,
) -> Result<()> {
    match response {
        Response::StatusOk { report } => {
            // Scope the global sidecar to the workspaces this report covers
            // before rendering (#7592 review).
            let watcher_health = scope_watcher_health_to_report(watcher_health, &report);
            if format == "json" {
                let mut value = serde_json::to_value(&report)?;
                if let (Some(nodes), Some(items)) = (provenance, value["workspaces"].as_array_mut())
                {
                    for item in items {
                        if let Some(node) = nodes.iter().find(|n| item["ws_id"] == n.ws_id) {
                            item["provenance"] = serde_json::to_value(node)?;
                        }
                    }
                }
                if let Some((workspaces_without_watcher, watcher_queue_overflows)) = &watcher_health
                {
                    value["workspaces_without_watcher"] =
                        serde_json::json!(workspaces_without_watcher);
                    value["watcher_queue_overflows"] = serde_json::json!(watcher_queue_overflows);
                }
                emit_json(value);
            } else {
                // Render the report first: `println!` panics on EPIPE, so
                // `ws-ckpt status | head` exited 101 with a Rust panic instead
                // of ending the pipeline.
                use std::fmt::Write as _;
                let mut rendered = String::new();
                let _ = writeln!(&mut rendered, "\x1b[1mDaemon Status\x1b[0m");
                let _ = writeln!(&mut rendered, "  Uptime: {} seconds", report.uptime_secs);
                let _ = writeln!(
                    &mut rendered,
                    "  Filesystem: {:.2} GB used / {:.2} GB total",
                    report.fs_used_bytes as f64 / 1_073_741_824.0,
                    report.fs_total_bytes as f64 / 1_073_741_824.0,
                );
                let _ = writeln!(&mut rendered);
                if report.workspaces.is_empty() {
                    let _ = writeln!(&mut rendered, "  No workspaces registered.");
                } else {
                    let _ = writeln!(
                        &mut rendered,
                        "  {:<25} {:<40} SNAPSHOTS",
                        "WORKSPACE", "PATH"
                    );
                    let _ = writeln!(&mut rendered, "  {}", "-".repeat(75));
                    for ws in &report.workspaces {
                        let _ = writeln!(
                            &mut rendered,
                            "  {:<25} {:<40} {}",
                            escape_terminal_text(&ws.ws_id),
                            escape_terminal_text(&ws.path),
                            ws.snapshot_count
                        );
                        if let Some(node) =
                            provenance.and_then(|nodes| nodes.iter().find(|n| n.ws_id == ws.ws_id))
                        {
                            let details = workspace::describe(node);
                            if !details.is_empty() {
                                let _ = writeln!(&mut rendered, "  {details}");
                            }
                        }
                    }
                    let _ = writeln!(
                        &mut rendered,
                        "\n  Total: {} workspace(s)",
                        report.workspaces.len()
                    );
                }
                if let Some((workspaces_without_watcher, watcher_queue_overflows)) = &watcher_health
                {
                    if !workspaces_without_watcher.is_empty() {
                        let _ = writeln!(
                            &mut rendered,
                            "\x1b[33m  Watcher: {} workspace(s) run without a live file \
                             watcher (change detection degraded): {}\x1b[0m",
                            workspaces_without_watcher.len(),
                            escape_terminal_text(&workspaces_without_watcher.join(", "))
                        );
                    }
                    if *watcher_queue_overflows > 0 {
                        let _ = writeln!(
                            &mut rendered,
                            "\x1b[33m  Watcher: the shared inotify queue overflowed {} \
                             time(s); dropped events forced quiescence re-checks\x1b[0m",
                            watcher_queue_overflows
                        );
                    }
                }
                write_stdout(&rendered)?;
            }
        }
        Response::Error { code, message } => {
            eprintln!("\x1b[31mError [{:?}]: {}\x1b[0m", code, message);
            process::exit(1);
        }
        _ => {
            eprintln!("\x1b[33mUnexpected response type\x1b[0m");
        }
    }
    Ok(())
}

/// Print a CleanupPreviewOk response.
fn handle_cleanup_preview_response(response: Response) -> Result<()> {
    match response {
        Response::CleanupPreviewOk { preview } => write_stdout(&format_cleanup_preview(&preview)),
        Response::Error { code, message } => {
            anyhow::bail!("Cleanup preview failed [{code:?}]: {message}")
        }
        _ => anyhow::bail!("unexpected response type while reading cleanup preview"),
    }
}

fn format_cleanup_preview(preview: &CleanupPreview) -> String {
    let describe = |snapshot: &SnapshotRef| {
        format!(
            "{}  {}",
            escape_terminal_text(&snapshot.id),
            snapshot
                .created_at
                .with_timezone(&chrono::Local)
                .format("%Y-%m-%d %H:%M:%S")
        )
    };
    let mut lines = vec![
        "\x1b[1mCleanup preview (no snapshots deleted)\x1b[0m".to_string(),
        format!("Workspace: {}", escape_terminal_text(&preview.ws_id)),
        String::new(),
        format!("Would remove {} snapshot(s)", preview.remove_count),
    ];
    if !preview.remove.is_empty() {
        lines.extend(
            preview
                .remove
                .iter()
                .map(|snapshot| format!("  - {}", describe(snapshot))),
        );
        let hidden = preview
            .remove_count
            .saturating_sub(preview.remove.len() as u64);
        if hidden > 0 {
            lines.push(format!("  ... and {hidden} newer snapshot(s)"));
        }
    }
    lines.push(format!(
        "Would keep {} unpinned snapshot(s) (--keep {})",
        preview.retain_count, preview.keep
    ));
    if let Some(oldest) = &preview.oldest_retained {
        lines.push(format!("  oldest kept: {}", describe(oldest)));
    }
    lines.push(format!(
        "Skipped: {} pinned (always kept), {} missing (already gone from storage)",
        preview.pinned_count, preview.missing_count
    ));
    lines.push(String::new());
    lines.push(
        "This reflects the current snapshots. Cleanup selects them again when it runs.\n".into(),
    );
    lines.join("\n")
}

/// Handle CleanupOk response.
fn handle_cleanup_response(response: Response) -> Result<()> {
    match response {
        Response::CleanupOk { removed } => {
            if removed.is_empty() {
                println!("\x1b[32m\u{2713} No snapshots needed cleanup.\x1b[0m");
            } else {
                println!(
                    "\x1b[32m\u{2713} Cleaned up {} snapshot(s):\x1b[0m",
                    removed.len()
                );
                for snap in &removed {
                    println!("  - {}", snap);
                }
            }
        }
        Response::Error { code, message } => {
            eprintln!("\x1b[31mError [{:?}]: {}\x1b[0m", code, message);
            process::exit(1);
        }
        _ => {
            eprintln!("\x1b[33mUnexpected response type\x1b[0m");
        }
    }
    Ok(())
}

/// Top-level dispatcher for `ws-ckpt config`. Decides global vs per-ws based
/// on the (clap-enforced) ArgGroup, then routes to the appropriate handler.
async fn handle_config_command(args: ConfigArgs) -> Result<()> {
    let format = parse_output_format(&args.format)?;
    let auto_cleanup = match (args.enable_auto_cleanup, args.disable_auto_cleanup) {
        (true, _) => Some(true),
        (_, true) => Some(false),
        _ => None,
    };
    let any_update = auto_cleanup.is_some()
        || args.auto_cleanup_keep.is_some()
        || args.auto_cleanup_interval.is_some()
        || args.health_check_interval.is_some()
        || args.img_size.is_some()
        || args.img_max_percent.is_some();

    if args.global {
        if args.reset {
            anyhow::bail!("--reset is only valid with -w/--workspace");
        }
        if any_update {
            handle_global_config_update(
                args.health_check_interval,
                args.img_size,
                args.img_max_percent,
                auto_cleanup,
                args.auto_cleanup_keep,
                args.auto_cleanup_interval,
                format,
            )
            .await?;
        } else {
            handle_global_config_view(format).await?;
        }
        return Ok(());
    }

    // No scope: overview (view-only). Updates need an explicit scope.
    if args.workspace.is_none() {
        if args.reset || any_update {
            anyhow::bail!("specify -g (global) or -w <ws> (per-workspace) to make changes");
        }
        handle_config_overview_view(format).await?;
        return Ok(());
    }

    let ws = args
        .workspace
        .clone()
        .expect("workspace is Some in this branch");

    if args.reset {
        handle_workspace_config_reset(&ws, format).await?;
        return Ok(());
    }

    // Per-ws: reject global-only fields up front so the user gets a clear
    // error instead of a silently dropped flag.
    if args.auto_cleanup_interval.is_some() {
        anyhow::bail!("--auto-cleanup-interval is global-only; use `-g` (interval is daemon-wide)");
    }
    if args.health_check_interval.is_some() {
        anyhow::bail!("--health-check-interval is global-only; use `-g`");
    }
    if args.img_size.is_some() {
        anyhow::bail!("--img-size is global-only; use `-g`");
    }
    if args.img_max_percent.is_some() {
        anyhow::bail!("--img-max-percent is global-only; use `-g`");
    }

    if !any_update {
        handle_workspace_config_view(&ws, format).await?;
    } else {
        handle_workspace_config_update(&ws, auto_cleanup, args.auto_cleanup_keep, format).await?;
    }
    Ok(())
}

/// Per-ws view: queries the daemon for `effective / local / global` and
/// renders all three columns (or JSON).
async fn handle_workspace_config_view(workspace: &str, format: OutputFormat) -> Result<()> {
    // Align daemon snapshot with on-disk config.toml + this ws's policy.toml.
    try_reload_daemon_for_view(Some(workspace)).await;
    let req = Request::GetWorkspacePolicy {
        workspace: resolve_workspace_arg(workspace)?,
    };
    let resp = send_request_to_daemon(&req).await?;
    print_workspace_policy_response_formatted(resp, format)
}

/// Per-ws update: send each user-mentioned field as `PolicyFieldOp::Set`,
/// leave the rest `Unchanged`. The daemon does the read-modify-write
/// atomically under the per-ws lock (no CLI-side GET), so concurrent
/// `--enable-auto-cleanup` and `--auto-cleanup-keep N` can't lose updates.
async fn handle_workspace_config_update(
    workspace: &str,
    auto_cleanup: Option<bool>,
    auto_cleanup_keep: Option<CleanupRetention>,
    format: OutputFormat,
) -> Result<()> {
    let asked_enable = auto_cleanup == Some(true);
    let supplied_keep = auto_cleanup_keep.is_some();
    let req = Request::PatchWorkspacePolicy {
        workspace: resolve_workspace_arg(workspace)?,
        auto_cleanup: match auto_cleanup {
            Some(v) => PolicyFieldOp::Set(v),
            None => PolicyFieldOp::Unchanged,
        },
        auto_cleanup_keep: match auto_cleanup_keep {
            Some(v) => PolicyFieldOp::Set(v),
            None => PolicyFieldOp::Unchanged,
        },
    };
    let resp = send_request_to_daemon(&req).await?;

    if let Response::WorkspacePolicyOk {
        ref effective,
        ref local,
        ..
    } = resp
    {
        if let Some(msg) = disabled_warning_for(asked_enable, supplied_keep, effective, local) {
            eprintln!("\x1b[33m\u{26a0} Warning: {}\x1b[0m", msg);
        }
    }
    print_workspace_policy_response_formatted(resp, format)
}

/// Warn when the user touched any policy field but the result is still
/// effective-disabled. Names whichever layer(s) cause it (cleanup off,
/// keep=0, or both), so the fix hint points at the right knob.
fn disabled_warning_for(
    asked_enable: bool,
    supplied_keep: bool,
    effective: &ws_ckpt_common::EffectivePolicy,
    local: &ws_ckpt_common::WorkspacePolicy,
) -> Option<String> {
    if !(asked_enable || supplied_keep) || !effective.is_disabled() {
        return None;
    }
    let mut reasons: Vec<String> = Vec::new();
    if !effective.auto_cleanup {
        let local_off = local.auto_cleanup == Some(false);
        reasons.push(if local_off {
            "local auto_cleanup is false (override with `--enable-auto-cleanup` on this command)".to_string()
        } else {
            "global auto_cleanup is false (pass `--enable-auto-cleanup` here for a per-ws override, or `ws-ckpt config -g --enable-auto-cleanup` to flip it globally)".to_string()
        });
    }
    if effective.auto_cleanup_keep.is_disabled() {
        let local_keep_off = local
            .auto_cleanup_keep
            .as_ref()
            .map(|k| k.is_disabled())
            .unwrap_or(false);
        reasons.push(if local_keep_off {
            format!(
                "local auto_cleanup_keep is {} (override with `--auto-cleanup-keep <N>`, N >= 1)",
                format_retention(local.auto_cleanup_keep.as_ref().unwrap())
            )
        } else {
            format!(
                "global auto_cleanup_keep is {} (pass `--auto-cleanup-keep <N>` here, or `ws-ckpt config -g --auto-cleanup-keep N`)",
                format_retention(&effective.auto_cleanup_keep)
            )
        });
    }
    Some(format!(
        "auto-cleanup is still effectively disabled — {}.",
        reasons.join("; ")
    ))
}

/// Per-ws reset: delete `policy.toml` for this workspace.
async fn handle_workspace_config_reset(workspace: &str, format: OutputFormat) -> Result<()> {
    let req = Request::ResetWorkspacePolicy {
        workspace: resolve_workspace_arg(workspace)?,
    };
    let resp = send_request_to_daemon(&req).await?;
    print_workspace_policy_response_formatted(resp, format)
}

fn print_policy_field(name: &str, effective: &str, local: Option<String>, global: &str) {
    let local_str = match local {
        Some(s) => s,
        None => "(inherit)".to_string(),
    };
    println!(
        "  {:<22} effective={:<14} local={:<14} global={}",
        name, effective, local_str, global
    );
}

fn format_retention(r: &CleanupRetention) -> String {
    match r {
        CleanupRetention::Count(n) => n.to_string(),
        CleanupRetention::Age { raw, .. } => format!("\"{}\"", raw),
    }
}

// ── Output format flag ──────────────────────────────────────────────────
//
// The JSON output struct types themselves live in `ws_ckpt_common`
// (mirrors how `SnapshotEntry` / `ConfigReport` etc. live there and are
// dumped by `list --format json` / `status --format json`). Keeping the
// schemas there means:
//   - cli stays free of a direct `serde` dep (derive happens in common)
//   - future Rust tools / tests can share the same versioned schema
//     definitions without round-tripping JSON

/// Output-format flag value. A typo like `--format jso` is rejected at the
/// CLI boundary rather than silently falling back to text.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum OutputFormat {
    Text,
    Json,
}

fn parse_output_format(s: &str) -> Result<OutputFormat> {
    match s {
        "text" => Ok(OutputFormat::Text),
        "json" => Ok(OutputFormat::Json),
        other => anyhow::bail!(
            "unknown --format value: {:?} (expected `text` or `json`)",
            other
        ),
    }
}

/// Print a `Response::WorkspacePolicyOk` (or surface a daemon error)
/// according to the requested output format.
fn print_workspace_policy_response_formatted(resp: Response, format: OutputFormat) -> Result<()> {
    match resp {
        Response::WorkspacePolicyOk {
            ws_id,
            effective,
            local,
            global,
        } => match format {
            OutputFormat::Text => {
                println!("\x1b[1mWorkspace policy: {}\x1b[0m", ws_id);
                print_policy_field(
                    "auto_cleanup",
                    &effective.auto_cleanup.to_string(),
                    local.auto_cleanup.map(|b| b.to_string()),
                    &global.auto_cleanup.to_string(),
                );
                print_policy_field(
                    "auto_cleanup_keep",
                    &format_retention(&effective.auto_cleanup_keep),
                    local.auto_cleanup_keep.as_ref().map(format_retention),
                    &format_retention(&global.auto_cleanup_keep),
                );
                println!(
                    "  auto_cleanup_interval: (global-only) — see `ws-ckpt config -g` to view"
                );
                Ok(())
            }
            OutputFormat::Json => {
                let json = WorkspacePolicyJson::from_views(ws_id, &effective, &local, &global);
                emit_json(serde_json::to_value(&json)?);
                Ok(())
            }
        },
        Response::Error { code, message } => {
            anyhow::bail!("[{:?}] {}", code, message);
        }
        other => anyhow::bail!("Unexpected response from daemon: {:?}", other),
    }
}

/// View current global configuration. Triggers a best-effort daemon reload
/// first so what we read from disk also matches what daemon is using; if the
/// daemon is offline we still render from file (no daemon required).
async fn handle_global_config_view(format: OutputFormat) -> Result<()> {
    try_reload_daemon_for_view(None).await;
    let path = std::path::Path::new(CONFIG_FILE_PATH);
    let fc = load_config_file(path).map_err(|e| anyhow::anyhow!("Failed to read config: {}", e))?;
    render_global_config_file(&fc, format)
}

fn render_global_config_file(fc: &ws_ckpt_common::FileConfig, format: OutputFormat) -> Result<()> {
    let auto_cleanup = fc.auto_cleanup.unwrap_or(DEFAULT_AUTO_CLEANUP);
    let keep = fc
        .auto_cleanup_keep
        .clone()
        .unwrap_or_else(default_auto_cleanup_keep);
    let interval = fc
        .auto_cleanup_interval_secs
        .unwrap_or(DEFAULT_AUTO_CLEANUP_INTERVAL_SECS);
    let health = fc
        .health_check_interval_secs
        .unwrap_or(DEFAULT_HEALTH_CHECK_INTERVAL_SECS);
    let btrfs_loop = fc.backend.btrfs_loop.as_ref();
    let img_size = btrfs_loop
        .and_then(|b| b.img_size)
        .unwrap_or(DEFAULT_IMG_SIZE_GB);
    let img_max = btrfs_loop
        .and_then(|b| b.img_max_percent)
        .unwrap_or(DEFAULT_IMG_MAX_PERCENT * 100.0);

    if format == OutputFormat::Json {
        let json = GlobalConfigJson {
            schema: GLOBAL_CONFIG_JSON_SCHEMA,
            config_file: CONFIG_FILE_PATH.to_string(),
            mount_path: DEFAULT_MOUNT_PATH.to_string(),
            socket_path: DEFAULT_SOCKET_PATH.to_string(),
            auto_cleanup,
            auto_cleanup_keep: (&keep).into(),
            auto_cleanup_is_disabled: !auto_cleanup || keep.is_disabled(),
            auto_cleanup_interval_secs: interval,
            health_check_interval_secs: health,
            img_size_gb: img_size,
            img_max_percent: img_max,
        };
        emit_json(serde_json::to_value(&json)?);
        return Ok(());
    }

    let keep_display = match &keep {
        CleanupRetention::Count(n) => format!("{} (count mode)", n),
        CleanupRetention::Age { raw, .. } => format!("\"{}\" (age mode)", raw),
    };

    println!("\x1b[1mDaemon Configuration\x1b[0m");
    println!("  Config file:             {}", CONFIG_FILE_PATH);
    println!(
        "  Mount path:              {} (default)",
        DEFAULT_MOUNT_PATH
    );
    println!(
        "  Socket path:             {} (default)",
        DEFAULT_SOCKET_PATH
    );
    println!(
        "  Auto-cleanup:            {}{}",
        if auto_cleanup { "enabled" } else { "disabled" },
        if fc.auto_cleanup.is_none() {
            " (default)"
        } else {
            ""
        }
    );
    println!(
        "  Auto-cleanup keep:       {}{}",
        keep_display,
        if fc.auto_cleanup_keep.is_none() {
            " (default)"
        } else {
            ""
        }
    );
    println!(
        "  Auto-cleanup interval:   {}s ({}m){}",
        interval,
        interval / 60,
        if fc.auto_cleanup_interval_secs.is_none() {
            " (default)"
        } else {
            ""
        }
    );
    println!(
        "  Health-check interval:   {}s ({}m){}",
        health,
        health / 60,
        if fc.health_check_interval_secs.is_none() {
            " (default)"
        } else {
            ""
        }
    );
    println!(
        "  Image size:              {} GB{}",
        img_size,
        if btrfs_loop.and_then(|b| b.img_size).is_none() {
            " (default)"
        } else {
            ""
        }
    );
    println!(
        "  Image max percent:       {}%{}",
        img_max,
        if btrfs_loop.and_then(|b| b.img_max_percent).is_none() {
            " (default)"
        } else {
            ""
        }
    );
    Ok(())
}

/// `ws-ckpt config` (no scope): global cfg + ws roll-up. View-only.
async fn handle_config_overview_view(format: OutputFormat) -> Result<()> {
    try_reload_daemon_for_view(None).await;
    let resp = send_request_to_daemon(&Request::ConfigOverview).await?;
    let (config, ws_total, ws_with_override) = match resp {
        Response::ConfigOverviewOk {
            config,
            ws_total,
            ws_with_override,
        } => (config, ws_total, ws_with_override),
        Response::Error { code, message } => anyhow::bail!("[{:?}] {}", code, message),
        other => anyhow::bail!("Unexpected response from daemon: {:?}", other),
    };
    let inherit = ws_total.saturating_sub(ws_with_override);

    if format == OutputFormat::Json {
        let json = serde_json::json!({
            "schema": OVERVIEW_JSON_SCHEMA,
            "config_file": CONFIG_FILE_PATH,
            "global": config,
            "workspaces": {
                "total": ws_total,
                "with_override": ws_with_override,
                "inherit_global": inherit,
            },
        });
        emit_json(json);
        return Ok(());
    }

    println!("\x1b[1mDaemon Configuration\x1b[0m");
    println!("  Config file:             {}", CONFIG_FILE_PATH);
    println!("  Mount path:              {}", config.mount_path);
    println!("  Socket path:             {}", config.socket_path);
    println!(
        "  Auto-cleanup:            {}",
        if config.auto_cleanup {
            "enabled"
        } else {
            "disabled"
        }
    );
    println!(
        "  Auto-cleanup keep:       {}",
        format_retention(&config.auto_cleanup_keep)
    );
    println!(
        "  Auto-cleanup interval:   {}s ({}m)",
        config.auto_cleanup_interval_secs,
        config.auto_cleanup_interval_secs / 60
    );
    println!(
        "  Health-check interval:   {}s ({}m)",
        config.health_check_interval_secs,
        config.health_check_interval_secs / 60
    );
    println!("  Image size:              {} GB", config.img_size);
    println!("  Image max percent:       {}%", config.img_max_percent);
    println!();
    println!("\x1b[1mWorkspaces\x1b[0m");
    println!("  Total:                   {}", ws_total);
    println!("  With local override:     {}", ws_with_override);
    println!("  Inherit global:          {}", inherit);
    if ws_with_override > 0 {
        println!("\nUse `ws-ckpt config -w <ws>` to inspect a specific workspace.");
    }
    Ok(())
}

/// Update global configuration: write to config file + notify daemon to reload.
async fn handle_global_config_update(
    health_check_interval: Option<u64>,
    img_size: Option<u64>,
    img_max_percent: Option<f64>,
    auto_cleanup: Option<bool>,
    auto_cleanup_keep: Option<CleanupRetention>,
    auto_cleanup_interval_secs: Option<u64>,
    format: OutputFormat,
) -> Result<()> {
    let path = std::path::Path::new(CONFIG_FILE_PATH);

    // Parse without range validation so this update can repair an
    // out-of-range value; save_config_file validates the result.
    let mut fc = load_config_file_unvalidated(path)
        .map_err(|e| anyhow::anyhow!("Failed to read config: {}", e))?;

    // Apply updates
    if let Some(interval) = health_check_interval {
        fc.health_check_interval_secs = Some(interval);
    }
    if let Some(v) = auto_cleanup {
        fc.auto_cleanup = Some(v);
    }
    if let Some(v) = auto_cleanup_keep {
        fc.auto_cleanup_keep = Some(v);
    }
    if let Some(v) = auto_cleanup_interval_secs {
        fc.auto_cleanup_interval_secs = Some(v);
    }
    // Record whether any btrfs-loop image settings are being changed,
    // as these only take effect at daemon bootstrap (not on reload).
    let has_img_settings = img_size.is_some() || img_max_percent.is_some();

    // Handle btrfs-loop settings
    if has_img_settings {
        let mut bl = fc.backend.btrfs_loop.unwrap_or_default();
        if let Some(s) = img_size {
            bl.img_size = Some(s);
        }
        if let Some(c) = img_max_percent {
            bl.img_max_percent = Some(c);
        }
        fc.backend.btrfs_loop = Some(bl);
    }

    // Save
    save_config_file(path, &fc).map_err(|e| anyhow::anyhow!("Failed to save config: {}", e))?;

    // JSON mode: keep stdout a single parseable payload (the post-update
    // config) by routing status/advisory lines to stderr.
    let status_sink: fn(std::fmt::Arguments<'_>) = if format == OutputFormat::Json {
        |args| eprintln!("{}", args)
    } else {
        |args| println!("{}", args)
    };
    status_sink(format_args!(
        "\x1b[32m\u{2713} Configuration saved to {}\x1b[0m",
        CONFIG_FILE_PATH
    ));

    let reply = send_request_to_daemon(&Request::ReloadGlobalConfig).await;
    confirm_global_reload(&fc, reply, format)?;
    status_sink(format_args!(
        "\x1b[32m\u{2713} Daemon reloaded configuration\x1b[0m"
    ));
    if has_img_settings {
        status_sink(format_args!(
            "\x1b[33m\u{26a0} Note: btrfs-loop image settings (img-size, img-max-percent) require daemon restart to take effect.\x1b[0m"
        ));
    }
    Ok(())
}

fn confirm_global_reload(
    saved: &ws_ckpt_common::FileConfig,
    reply: Result<Response>,
    format: OutputFormat,
) -> Result<()> {
    // main sends the staged JSON to stderr on error. Keep the saved settings
    // available for diagnostics without issuing a second reload to read them.
    if format == OutputFormat::Json {
        match &reply {
            Ok(Response::ReloadConfigOk { config, .. }) => {
                emit_json(serde_json::to_value(config_report_to_global_json(config))?);
            }
            _ => render_global_config_file(saved, format)?,
        }
    }

    let landed = match reply
        .context("could not confirm the daemon reloaded the saved global configuration")?
    {
        Response::ReloadConfigOk {
            file: Some(file), ..
        } => file,
        Response::ReloadConfigOk { file: None, .. } => {
            anyhow::bail!("daemon did not confirm reading the global configuration file")
        }
        Response::Error { message, .. } => anyhow::bail!("daemon reload failed: {message}"),
        _ => anyhow::bail!("unexpected response to global configuration reload"),
    };
    let unlanded = unlanded_global_settings(saved, &landed);
    if !unlanded.is_empty() {
        anyhow::bail!(
            "daemon did not load the settings written to {}:\n  {}\n\
             The daemon reloads its own view of that path — if it runs in a \
             separate container or mount namespace, {} must be on a volume \
             shared with this CLI.",
            CONFIG_FILE_PATH,
            unlanded.join("\n  "),
            CONFIG_FILE_PATH
        );
    }
    Ok(())
}

/// Fields where the config file just written differs from the one the daemon
/// parsed, rendered as `field: file has X, daemon has Y`.
///
/// Compares the two files rather than file-against-effective-runtime so that
/// `img_size` and `img_max_percent` are covered too: those apply at bootstrap
/// only, so no post-reload runtime view can tell a daemon that read them from
/// one that never saw the file.
fn unlanded_global_settings(
    saved: &ws_ckpt_common::FileConfig,
    landed: &ws_ckpt_common::FileConfig,
) -> Vec<String> {
    /// Renders an unset optional as `unset` so the two sides stay comparable.
    fn shown<T: std::fmt::Display>(v: Option<T>) -> String {
        v.map_or_else(|| "unset".to_string(), |v| v.to_string())
    }

    // Whole-struct equality is the gate, not the per-field list below. A field
    // added to FileConfig later is caught by `==` before anyone remembers to
    // extend this function; the per-field lines only make the failure legible.
    if saved == landed {
        return Vec::new();
    }

    let mut unlanded = Vec::new();
    if saved.auto_cleanup != landed.auto_cleanup {
        unlanded.push(format!(
            "auto-cleanup: file has {}, daemon has {}",
            shown(saved.auto_cleanup),
            shown(landed.auto_cleanup)
        ));
    }
    if saved.auto_cleanup_keep != landed.auto_cleanup_keep {
        unlanded.push(format!(
            "auto-cleanup-keep: file has {}, daemon has {}",
            shown(saved.auto_cleanup_keep.as_ref().map(format_retention)),
            shown(landed.auto_cleanup_keep.as_ref().map(format_retention))
        ));
    }
    if saved.auto_cleanup_interval_secs != landed.auto_cleanup_interval_secs {
        unlanded.push(format!(
            "auto-cleanup-interval: file has {}, daemon has {}",
            shown(saved.auto_cleanup_interval_secs),
            shown(landed.auto_cleanup_interval_secs)
        ));
    }
    if saved.health_check_interval_secs != landed.health_check_interval_secs {
        unlanded.push(format!(
            "health-check-interval: file has {}, daemon has {}",
            shown(saved.health_check_interval_secs),
            shown(landed.health_check_interval_secs)
        ));
    }
    if saved.backend.r#type != landed.backend.r#type {
        unlanded.push(format!(
            "backend type: file has {}, daemon has {}",
            saved.backend.r#type, landed.backend.r#type
        ));
    }
    let saved_loop = saved.backend.btrfs_loop.as_ref();
    let landed_loop = landed.backend.btrfs_loop.as_ref();
    let saved_mount = saved
        .backend
        .btrfs_base
        .as_ref()
        .and_then(|base| base.btrfs_mount.as_deref());
    let landed_mount = landed
        .backend
        .btrfs_base
        .as_ref()
        .and_then(|base| base.btrfs_mount.as_deref());
    if saved_mount != landed_mount {
        unlanded.push(format!(
            "backend btrfs_mount: file has {}, daemon has {}",
            shown(saved_mount.map(|path| path.display())),
            shown(landed_mount.map(|path| path.display()))
        ));
    }
    let (saved_size, landed_size) = (
        saved_loop.and_then(|b| b.img_size),
        landed_loop.and_then(|b| b.img_size),
    );
    if saved_size != landed_size {
        unlanded.push(format!(
            "img-size: file has {}, daemon has {}",
            shown(saved_size),
            shown(landed_size)
        ));
    }
    let (saved_pct, landed_pct) = (
        saved_loop.and_then(|b| b.img_max_percent),
        landed_loop.and_then(|b| b.img_max_percent),
    );
    if saved_pct != landed_pct {
        unlanded.push(format!(
            "img-max-percent: file has {}, daemon has {}",
            shown(saved_pct),
            shown(landed_pct)
        ));
    }
    // The `==` gate above already proved the two differ; if none of the known
    // fields account for it, the difference is in a field this build does not
    // know about. Still surface something rather than an empty list.
    if unlanded.is_empty() {
        unlanded.push("config file contents differ (unrecognized field)".to_string());
    }
    unlanded
}

/// Render a daemon-returned [`ConfigReport`] as the same [`GlobalConfigJson`]
/// schema that `config -g --format json` emits. Used by `-g update` to emit
/// the post-reload state on stdout without a follow-up `Config` IPC.
fn config_report_to_global_json(cr: &ws_ckpt_common::ConfigReport) -> GlobalConfigJson {
    GlobalConfigJson {
        schema: GLOBAL_CONFIG_JSON_SCHEMA,
        config_file: CONFIG_FILE_PATH.to_string(),
        mount_path: cr.mount_path.clone(),
        socket_path: cr.socket_path.clone(),
        auto_cleanup: cr.auto_cleanup,
        auto_cleanup_keep: (&cr.auto_cleanup_keep).into(),
        auto_cleanup_is_disabled: !cr.auto_cleanup || cr.auto_cleanup_keep.is_disabled(),
        auto_cleanup_interval_secs: cr.auto_cleanup_interval_secs,
        health_check_interval_secs: cr.health_check_interval_secs,
        img_size_gb: cr.img_size,
        img_max_percent: cr.img_max_percent,
    }
}

/// Handle `ws-ckpt reload` (also used by systemd `ExecReload=`): send
/// `Request::ReloadConfig` IPC. If the daemon is not running,
/// `send_request_to_daemon` exits 1 with a red message.
async fn handle_reload() -> Result<()> {
    match send_request_to_daemon(&Request::ReloadConfig).await? {
        Response::ReloadConfigOk { .. } => {
            println!("\x1b[32m\u{2713} Daemon reloaded configuration\x1b[0m");
            Ok(())
        }
        Response::Error { code, message } => {
            anyhow::bail!(
                "Daemon reload failed [{:?}]: {}",
                code,
                escape_terminal_text(&message)
            );
        }
        other => anyhow::bail!("Unexpected response from daemon: {:?}", other),
    }
}

async fn handle_unregister(workspace: &str, force: bool) -> Result<()> {
    let workspace = resolve_workspace_arg(workspace)?;
    if !force {
        println!("Remove the registration for {} only if its live subvolume is missing. No data will be restored; snapshots, backups, and snapshot metadata are retained.", escape_terminal_text(&workspace));
        eprint!("Proceed? [y/N] ");
        io::stderr().flush()?;
        let mut line = String::new();
        io::stdin().lock().read_line(&mut line)?;
        if !matches!(line.trim(), "y" | "Y") {
            println!("Operation cancelled.");
            return Ok(());
        }
    }
    match send_request_to_daemon(&Request::Unregister { workspace }).await? {
        Response::UnregisterOk {
            workspace,
            retained_paths,
        } => {
            println!(
                "Registration removed: {}. The live subvolume was missing; no data was restored.",
                escape_terminal_text(&workspace)
            );
            let retained_paths = retained_paths
                .iter()
                .map(|path| escape_terminal_text(path))
                .collect::<Vec<_>>();
            println!(
                "Retained recovery locations (if present): {}",
                retained_paths.join(", ")
            );
            println!("Restore or create the workspace directory before running init again.");
        }
        Response::Error { code, message } => anyhow::bail!("Error [{:?}]: {}", code, message),
        response => anyhow::bail!("unexpected unregister response: {:?}", response),
    }
    Ok(())
}

// Every destructive recovery uses daemon-resolved metadata, including --force.
async fn preview_recovery(workspace: String) -> Result<RecoveryPreview> {
    let response = send_request_to_daemon(&Request::RecoverPreview { workspace })
        .await
        .context("Cannot preview recovery; ensure the daemon supports recovery preview")?;
    recovery_preview_from_response(response)
}

fn recovery_preview_from_response(response: Response) -> Result<RecoveryPreview> {
    match response {
        Response::RecoverPreviewOk { preview } => Ok(preview),
        Response::Error { code, message } => {
            anyhow::bail!("Recovery preview failed [{code:?}]: {message}")
        }
        _ => anyhow::bail!("Daemon did not return a recovery preview; upgrade/restart the daemon before recovering"),
    }
}

/// Handle recover command: single workspace or all workspaces.
async fn handle_recover(workspace: Option<String>, all: bool, force: bool) -> Result<()> {
    if workspace.is_none() && !all {
        eprintln!("\x1b[31mError: either --workspace/-w or --all must be specified\x1b[0m");
        process::exit(1);
    }

    if all {
        // Batch mode: get all workspaces via Status
        let status_req = Request::Status { workspace: None };
        let status_resp = send_request_to_daemon(&status_req).await?;
        let workspaces = match status_resp {
            Response::StatusOk { report } => report.workspaces,
            Response::Error { code, message } => {
                eprintln!("\x1b[31mError [{:?}]: {}\x1b[0m", code, message);
                process::exit(1);
            }
            _ => {
                eprintln!("\x1b[33mUnexpected response type\x1b[0m");
                process::exit(1);
            }
        };

        if workspaces.is_empty() {
            println!("No workspaces to recover.");
            return Ok(());
        }

        let mut previews = Vec::with_capacity(workspaces.len());
        for ws in &workspaces {
            previews.push(preview_recovery(ws.ws_id.clone()).await?);
        }
        if !force {
            println!("Recovering {} workspace(s):", previews.len());
            for preview in &previews {
                println!(
                    "  {} ({} snapshots)",
                    escape_terminal_text(&preview.registration_path),
                    preview.snapshot_count
                );
            }
            println!(
                "This will delete all snapshots and restore all workspaces to normal directories.\n\
                 WARNING: ws-ckpt does NOT check for processes with cwd inside any workspace before recover.\n\
                 Any such process will have its working directory silently invalidated — verify yourself\n\
                 (e.g. lsof +D <ws>, or ls -l /proc/*/cwd) before confirming."
            );
            eprint!("Proceed? [y/N] ");
            io::stderr().flush()?;
            let stdin = io::stdin();
            let mut line = String::new();
            stdin.lock().read_line(&mut line)?;
            if line.trim() != "y" && line.trim() != "Y" {
                println!("Operation cancelled.");
                return Ok(());
            }
        }

        let mut failed: usize = 0;
        for preview in &previews {
            let req = Request::RecoverConfirmed {
                preview: preview.clone(),
            };
            let resp = send_request_to_daemon(&req).await?;
            match resp {
                Response::RecoverWithWarning { workspace, warning } => {
                    print_recovery_warning(&warning);
                    println!("Workspace recovered: {}", escape_terminal_text(&workspace));
                }
                Response::RecoverOk { workspace } => {
                    println!("Workspace recovered: {}", escape_terminal_text(&workspace));
                }
                Response::Error { code, message } => {
                    eprintln!(
                        "\x1b[31mError [{:?}] recovering {}: {}\x1b[0m",
                        code,
                        escape_terminal_text(&preview.registration_path),
                        message
                    );
                    failed += 1;
                }
                _ => {
                    eprintln!(
                        "\x1b[33mUnexpected response for {}\x1b[0m",
                        escape_terminal_text(&preview.registration_path)
                    );
                    failed += 1;
                }
            }
        }
        if failed == 0 {
            println!("All workspaces recovered.");
        } else {
            // RPM %preun and other automation chain destructive cleanup off
            // this exit code; a partially failed batch must not look successful.
            let summary = format!(
                "Recover failed for {}/{} workspace(s). See the errors above for recovery steps.",
                failed,
                workspaces.len(),
            );
            eprintln!("\x1b[31m{}\x1b[0m", summary);
            process::exit(1);
        }
    } else {
        // Single workspace mode
        let ws_arg = resolve_workspace_arg(workspace.as_deref().unwrap())?;

        let preview = preview_recovery(ws_arg).await?;

        if !force {
            println!(
                "Workspace: {} ({} snapshots)",
                escape_terminal_text(&preview.registration_path),
                preview.snapshot_count
            );
            println!(
                "This restores a registered workspace and deletes its snapshots. For interrupted, unregistered init, it restores the pre-init backup and retains migrated storage for inspection.\n\
                 WARNING: ws-ckpt does NOT check for processes with cwd inside the workspace before recover.\n\
                 Any such process will have its working directory silently invalidated — verify yourself\n\
                 (e.g. lsof +D <ws>, or ls -l /proc/*/cwd) before confirming."
            );
            eprint!("Proceed? [y/N] ");
            io::stderr().flush()?;
            let stdin = io::stdin();
            let mut line = String::new();
            stdin.lock().read_line(&mut line)?;
            if line.trim() != "y" && line.trim() != "Y" {
                println!("Operation cancelled.");
                return Ok(());
            }
        }

        let req = Request::RecoverConfirmed { preview };
        let resp = send_request_to_daemon(&req).await?;
        match resp {
            Response::RecoverWithWarning { workspace, warning } => {
                print_recovery_warning(&warning);
                println!("Workspace recovered: {}", escape_terminal_text(&workspace));
            }
            Response::RecoverOk { workspace } => {
                println!(
                    "\x1b[32m\u{2713} Workspace recovered: {}\x1b[0m",
                    escape_terminal_text(&workspace)
                );
            }
            Response::Error { code, message } => {
                eprintln!("\x1b[31mError [{:?}]: {}\x1b[0m", code, message);
                process::exit(1);
            }
            _ => {
                eprintln!("\x1b[33mUnexpected response type\x1b[0m");
                process::exit(1);
            }
        }
    }

    Ok(())
}

#[cfg(test)]
mod pipe_tests {
    use std::io::{self, Write};

    struct Pipe(std::io::Result<usize>);

    impl Write for Pipe {
        fn write(&mut self, _buf: &[u8]) -> io::Result<usize> {
            match &self.0 {
                Ok(written) => Ok(*written),
                Err(error) => Err(io::Error::new(error.kind(), "write failed")),
            }
        }

        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn closed_stdout_is_a_normal_pipeline_end() {
        let mut pipe = Pipe(Err(io::Error::from(io::ErrorKind::BrokenPipe)));
        assert!(super::write_body(&mut pipe, "Daemon Status\n").is_ok());
    }

    #[test]
    fn other_stdout_failures_stay_errors() {
        let mut pipe = Pipe(Err(io::Error::from(io::ErrorKind::Other)));
        let error = super::write_body(&mut pipe, "Daemon Status\n").unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::Other);
    }
}

#[cfg(test)]
mod tests {
    struct ConfigFixture(std::path::PathBuf);

    impl ConfigFixture {
        fn new() -> Self {
            let unique = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos();
            let root = std::env::temp_dir().join(format!(
                "ws-ckpt-daemon-config-{}-{unique}",
                std::process::id()
            ));
            std::fs::create_dir(&root).unwrap();
            Self(root)
        }
    }

    impl Drop for ConfigFixture {
        fn drop(&mut self) {
            let _ = std::fs::remove_file(self.0.join("config.toml"));
            let _ = std::fs::remove_dir(&self.0);
        }
    }

    #[test]
    fn daemon_entry_loads_mount_pin_and_preserves_explicit_runtime_arguments() {
        let temp = ConfigFixture::new();
        let path = temp.0.join("config.toml");
        std::fs::write(&path, "[backend]\ntype = 'btrfs-base'\n[backend.btrfs-base]\nbtrfs_mount = '/mnt/chosen mount'\n[backend.btrfs-loop]\nimg_size = 16\n").unwrap();
        let config = super::load_daemon_config(
            &path,
            "/loop-override".into(),
            "/socket-override".into(),
            "debug".into(),
        )
        .unwrap();
        assert_eq!(
            config.btrfs_mount.as_deref(),
            Some(std::path::Path::new("/mnt/chosen mount"))
        );
        assert_eq!(config.backend_type, "btrfs-base");
        assert_eq!(config.mount_path, std::path::Path::new("/loop-override"));
        assert_eq!(config.socket_path, std::path::Path::new("/socket-override"));
        assert_eq!(config.log_level, "debug");
        assert_eq!(config.img_size, 16);
    }

    #[test]
    fn daemon_entry_defaults_only_when_config_is_missing() {
        let temp = ConfigFixture::new();
        let path = temp.0.join("config.toml");
        let load =
            || super::load_daemon_config(&path, "/loop".into(), "/socket".into(), "info".into());
        assert!(load().unwrap().btrfs_mount.is_none());
        for content in [
            "invalid = [toml",
            "[backend.btrfs-base]\nbtrfs_mount = 'relative'\n",
        ] {
            std::fs::write(&path, content).unwrap();
            assert!(
                format!("{:#}", load().unwrap_err()).contains("refusing default backend selection")
            );
        }
    }

    use super::*;
    use clap::Parser;

    #[test]
    fn diff_display_escapes_path_and_rename_detail_controls() {
        let entry = ws_ckpt_common::DiffEntry {
            path: "new\nline\t\r\x1b[2J".into(),
            change_type: ChangeType::Renamed,
            detail: Some("old\x1b]0;title\x07\nline → new\nline\t\r\x1b[2J".into()),
        };
        assert_eq!(
            format_diff_entry(&entry),
            "\x1b[36mR  new\\nline\\t\\r\\u{1b}[2J (old\\u{1b}]0;title\\u{7}\\nline → new\\nline\\t\\r\\u{1b}[2J)\x1b[0m"
        );
    }

    #[test]
    fn diff_display_preserves_spaces_unicode_and_change_markers() {
        for (change_type, marker) in [
            (ChangeType::Added, "\x1b[32m+"),
            (ChangeType::Deleted, "\x1b[31m-"),
            (ChangeType::Modified, "\x1b[33mM"),
            (ChangeType::Renamed, "\x1b[36mR"),
        ] {
            let entry = ws_ckpt_common::DiffEntry {
                path: "目录/file with spaces.txt".into(),
                change_type,
                detail: Some("old name → new name".into()),
            };
            assert_eq!(
                format_diff_entry(&entry),
                format!("{marker}  目录/file with spaces.txt (old name → new name)\x1b[0m")
            );
        }
    }

    #[test]
    fn diff_display_distinguishes_literal_escape_names() {
        let literal = ws_ckpt_common::DiffEntry {
            path: r"file\n".into(),
            change_type: ChangeType::Added,
            detail: None,
        };
        let control = ws_ckpt_common::DiffEntry {
            path: "file\n".into(),
            change_type: ChangeType::Added,
            detail: None,
        };
        assert_eq!(format_diff_entry(&literal), "\x1b[32m+  file\\\\n\x1b[0m");
        assert_eq!(format_diff_entry(&control), "\x1b[32m+  file\\n\x1b[0m");
    }

    fn report_for(ws_ids: &[&str]) -> ws_ckpt_common::StatusReport {
        ws_ckpt_common::StatusReport {
            uptime_secs: 1,
            workspaces: ws_ids
                .iter()
                .map(|ws_id| ws_ckpt_common::WorkspaceInfo {
                    ws_id: (*ws_id).to_string(),
                    path: format!("/tmp/{ws_id}"),
                    snapshot_count: 0,
                })
                .collect(),
            fs_total_bytes: 1000,
            fs_used_bytes: 500,
        }
    }

    #[test]
    fn scoped_status_does_not_import_unrelated_watcher_failures() {
        // #7592 review: `status --workspace ws-a` reports only ws-a, so a
        // globally degraded ws-b must not appear under
        // `workspaces_without_watcher`.
        let report = report_for(&["ws-a"]);
        assert_eq!(
            scope_watcher_health_to_report(Some((vec!["ws-b".to_string()], 2)), &report),
            Some((vec![], 2)),
            "unrelated workspaces must be filtered out of the scoped output"
        );
        // The scoped workspace's own degradation stays visible...
        assert_eq!(
            scope_watcher_health_to_report(
                Some((vec!["ws-a".to_string(), "ws-b".to_string()], 2)),
                &report
            ),
            Some((vec!["ws-a".to_string()], 2)),
            "the scoped workspace's own degradation must stay visible"
        );
        // ...and a missing sidecar (older daemon) stays missing.
        assert_eq!(scope_watcher_health_to_report(None, &report), None);
    }

    #[test]
    fn global_status_keeps_every_watcher_failure() {
        // A global report covers every registered workspace, so the filter
        // must be the identity there.
        let report = report_for(&["ws-a", "ws-b"]);
        assert_eq!(
            scope_watcher_health_to_report(
                Some((vec!["ws-a".to_string(), "ws-b".to_string()], 1)),
                &report
            ),
            Some((vec!["ws-a".to_string(), "ws-b".to_string()], 1)),
        );
    }

    fn assert_existing_plugin_install_behavior(
        runtime: PluginRuntime,
        runtime_dir: &str,
        expect_install: bool,
    ) {
        let adapter_root = std::env::temp_dir().join(format!(
            "ws-ckpt-{runtime_dir}-existing-{}",
            std::process::id()
        ));
        let adapter_dir = adapter_root.join(runtime_dir);
        let marker = adapter_dir.join("install-ran");
        let _ = std::fs::remove_dir_all(&adapter_root);
        std::fs::create_dir_all(&adapter_dir).unwrap();
        std::fs::write(
            adapter_dir.join(format!("detect-{runtime_dir}.sh")),
            "exit 0\n",
        )
        .unwrap();
        std::fs::write(
            adapter_dir.join(format!("install-{runtime_dir}.sh")),
            "#!/bin/bash\n: > \"${0%/*}/install-ran\"\n",
        )
        .unwrap();
        std::fs::write(adapter_dir.join("lib-discover.sh"), "").unwrap();
        if let PluginRuntime::Openclaw = &runtime {
            std::fs::write(adapter_dir.join("lib-openclaw.sh"), "").unwrap();
        }

        let result =
            handle_plugin_with_adapter_root(PluginAction::Install { runtime }, &adapter_root);
        let install_ran = marker.is_file();
        let _ = std::fs::remove_dir_all(&adapter_root);

        result.unwrap();
        assert_eq!(install_ran, expect_install);
    }

    #[test]
    fn openclaw_install_refreshes_an_existing_plugin() {
        assert_existing_plugin_install_behavior(PluginRuntime::Openclaw, "openclaw", true);
    }

    #[test]
    fn hermes_install_keeps_existing_plugin() {
        assert_existing_plugin_install_behavior(PluginRuntime::Hermes, "hermes", false);
    }

    #[test]
    fn plugin_adapter_roots_cover_supported_install_locations() {
        assert_eq!(
            plugin_adapter_roots(
                Some(Path::new("/home/test")),
                Some(Path::new("/opt/custom/bin/ws-ckpt")),
                None,
                &SYSTEM_ADAPTER_DATA_DIRS.map(PathBuf::from),
            ),
            vec![
                PathBuf::from("/opt/custom/share/ws-ckpt/adapters"),
                PathBuf::from("/usr/share/anolisa/adapters/ws-ckpt"),
                PathBuf::from("/usr/local/share/anolisa/adapters/ws-ckpt"),
                PathBuf::from("/home/test/.local/share/anolisa/adapters/ws-ckpt"),
                PathBuf::from("/opt/custom/share/anolisa/adapters/ws-ckpt"),
                PathBuf::from("/usr/share/ws-ckpt/adapters"),
                PathBuf::from("/usr/local/share/ws-ckpt/adapters"),
            ]
        );
    }

    #[test]
    fn plugin_adapter_roots_include_explicit_target_dir() {
        let roots = plugin_adapter_roots(
            None,
            None,
            Some(Path::new("/opt/custom")),
            &SYSTEM_ADAPTER_DATA_DIRS.map(PathBuf::from),
        );
        assert_eq!(
            &roots[..2],
            &[
                PathBuf::from("/opt/custom/share/anolisa/adapters/ws-ckpt"),
                PathBuf::from("/opt/custom/share/ws-ckpt/adapters"),
            ]
        );
    }

    #[test]
    fn plugin_script_prefix_keeps_standalone_payload_with_the_local_binary() {
        let executable = Path::new("/usr/local/bin/ws-ckpt");
        assert_eq!(
            plugin_script_prefix(
                Path::new("/usr/local/share/ws-ckpt/adapters/openclaw"),
                Some(executable),
            ),
            Some(Path::new("/usr/local"))
        );
        assert_eq!(
            plugin_script_prefix(
                Path::new("/usr/local/share/anolisa/adapters/ws-ckpt/openclaw"),
                Some(executable),
            ),
            None
        );
    }

    #[test]
    fn plugin_adapter_resolution_prefers_standalone_and_falls_back_to_anolisa() {
        let prefix =
            std::env::temp_dir().join(format!("ws-ckpt-independent-prefix-{}", std::process::id()));
        let executable = prefix.join("bin/ws-ckpt");
        let root = prefix.join("share/ws-ckpt/adapters");
        let runtime = root.join("hermes");
        let system_data_dir = prefix.join("system/share");
        let system_runtime = system_data_dir.join(ADAPTER_RELATIVE_ROOT).join("hermes");
        let _ = std::fs::remove_dir_all(&prefix);
        for adapter in [&runtime, &system_runtime] {
            std::fs::create_dir_all(adapter).unwrap();
            std::fs::write(adapter.join("detect-hermes.sh"), "").unwrap();
            std::fs::write(adapter.join("install-hermes.sh"), "").unwrap();
        }
        let roots = plugin_adapter_roots(None, Some(&executable), None, &[system_data_dir]);
        let selected = resolve_plugin_adapter_dir(
            "hermes",
            &["detect-hermes.sh", "install-hermes.sh"],
            &roots,
        )
        .unwrap();
        assert_eq!(selected, runtime);
        assert_eq!(
            plugin_script_prefix(&selected, Some(&executable)),
            Some(prefix.as_path())
        );
        std::fs::remove_dir_all(&runtime).unwrap();
        let fallback = resolve_plugin_adapter_dir(
            "hermes",
            &["detect-hermes.sh", "install-hermes.sh"],
            &roots,
        )
        .unwrap();
        assert_eq!(fallback, system_runtime);
        assert_eq!(plugin_script_prefix(&fallback, Some(&executable)), None);
        std::fs::remove_dir_all(&prefix).unwrap();
    }

    #[test]
    fn plugin_adapter_resolution_uses_first_complete_candidate() {
        let test_root =
            std::env::temp_dir().join(format!("ws-ckpt-adapter-resolution-{}", std::process::id()));
        let first = test_root.join("first");
        let second = test_root.join("second");
        let first_runtime = first.join("openclaw");
        let second_runtime = second.join("openclaw");
        let _ = std::fs::remove_dir_all(&test_root);
        std::fs::create_dir_all(&first_runtime).unwrap();
        std::fs::create_dir_all(&second_runtime).unwrap();
        std::fs::write(first_runtime.join("install-openclaw.sh"), "").unwrap();
        std::fs::write(second_runtime.join("detect-openclaw.sh"), "").unwrap();
        std::fs::write(second_runtime.join("install-openclaw.sh"), "").unwrap();

        let roots = vec![first.clone(), second.clone()];
        let scripts = ["detect-openclaw.sh", "install-openclaw.sh"];
        assert_eq!(
            resolve_plugin_adapter_dir("openclaw", &scripts, &roots).unwrap(),
            second_runtime
        );

        std::fs::write(first_runtime.join("detect-openclaw.sh"), "").unwrap();
        assert_eq!(
            resolve_plugin_adapter_dir("openclaw", &scripts, &roots).unwrap(),
            first_runtime
        );
        std::fs::remove_dir_all(test_root).unwrap();
    }

    #[test]
    fn plugin_install_skips_adapter_missing_sourced_helper() {
        let test_root = std::env::temp_dir().join(format!(
            "ws-ckpt-adapter-helper-resolution-{}",
            std::process::id()
        ));
        let first_runtime = test_root.join("first/openclaw");
        let second_runtime = test_root.join("second/openclaw");
        let _ = std::fs::remove_dir_all(&test_root);

        for adapter_dir in [&first_runtime, &second_runtime] {
            std::fs::create_dir_all(adapter_dir).unwrap();
            std::fs::write(adapter_dir.join("detect-openclaw.sh"), "exit 1\n").unwrap();
            std::fs::write(
                adapter_dir.join("install-openclaw.sh"),
                "#!/bin/bash\n: > \"${0%/*}/install-ran\"\n",
            )
            .unwrap();
            std::fs::write(adapter_dir.join("lib-discover.sh"), "").unwrap();
        }
        std::fs::write(second_runtime.join("lib-openclaw.sh"), "").unwrap();

        let roots = vec![test_root.join("first"), test_root.join("second")];
        let result = handle_plugin_with_adapter_roots(
            PluginAction::Install {
                runtime: PluginRuntime::Openclaw,
            },
            &roots,
        );
        let first_install_ran = first_runtime.join("install-ran").is_file();
        let second_install_ran = second_runtime.join("install-ran").is_file();
        let _ = std::fs::remove_dir_all(&test_root);

        result.unwrap();
        assert!(!first_install_ran);
        assert!(second_install_ran);
    }

    #[test]
    fn plugin_adapter_resolution_reports_all_searched_paths() {
        let roots = vec![PathBuf::from("/first"), PathBuf::from("/second")];
        let scripts = ["detect-hermes.sh", "install-hermes.sh"];
        let error = resolve_plugin_adapter_dir("hermes", &scripts, &roots)
            .unwrap_err()
            .to_string();

        for expected in [
            "/first/hermes/detect-hermes.sh",
            "/first/hermes/install-hermes.sh",
            "/second/hermes/detect-hermes.sh",
            "/second/hermes/install-hermes.sh",
        ] {
            assert!(error.contains(expected), "missing {expected} in {error}");
        }
    }

    // ── Subcommand basic parsing ──

    #[test]
    fn parse_daemon_default() {
        let cli = Cli::try_parse_from(["ws-ckpt", "daemon"]).unwrap();
        match cli.command {
            Commands::Daemon {
                mount_path,
                socket,
                log_level,
            } => {
                assert_eq!(mount_path, PathBuf::from(DEFAULT_MOUNT_PATH));
                assert_eq!(socket, PathBuf::from(DEFAULT_SOCKET_PATH));
                assert_eq!(log_level, "info");
            }
            _ => panic!("expected Daemon"),
        }
    }

    #[test]
    fn parse_daemon_accepts_documented_log_levels() {
        for level in ["debug", "info", "warn", "error"] {
            let cli = Cli::try_parse_from(["ws-ckpt", "daemon", "--log-level", level]).unwrap();
            match cli.command {
                Commands::Daemon { log_level, .. } => assert_eq!(log_level, level),
                _ => panic!("expected Daemon"),
            }
        }
    }

    #[test]
    fn parse_daemon_rejects_undocumented_log_levels() {
        for level in ["warning", "3", "trace", "INFO", "", "ws_ckpt=debug"] {
            let err = Cli::try_parse_from(["ws-ckpt", "daemon", "--log-level", level])
                .err()
                .unwrap_or_else(|| panic!("expected parse error for log level {level:?}"));
            assert_eq!(err.kind(), clap::error::ErrorKind::InvalidValue);
        }
    }

    #[test]
    fn parse_init() {
        let cli = Cli::try_parse_from(["ws-ckpt", "init", "--workspace", "/tmp/test"]).unwrap();
        match cli.command {
            Commands::Init { workspace } => assert_eq!(workspace, "/tmp/test"),
            _ => panic!("expected Init"),
        }
    }

    #[test]
    fn parse_fork() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "fork",
            "-w",
            "/tmp/source",
            "-s",
            "snap-1",
            "--destination",
            "/tmp/forked",
            "--format",
            "json",
        ])
        .unwrap();
        match cli.command {
            Commands::Fork {
                workspace,
                snapshot,
                destination,
                format,
            } => {
                assert_eq!(workspace, "/tmp/source");
                assert_eq!(snapshot, "snap-1");
                assert_eq!(destination, PathBuf::from("/tmp/forked"));
                assert_eq!(format, "json");
            }
            _ => panic!("expected Fork"),
        }
    }

    #[test]
    fn parse_tree() {
        let cli = Cli::try_parse_from(["ws-ckpt", "tree", "-w", "/tmp/forked", "--all"]).unwrap();
        match cli.command {
            Commands::Tree {
                workspace,
                all,
                snapshot: None,
                format,
            } => {
                assert_eq!(workspace, "/tmp/forked");
                assert!(all);
                assert_eq!(format, "text");
            }
            _ => panic!("expected Tree"),
        }

        let cli = Cli::try_parse_from(["ws-ckpt", "tree", "-w", "/tmp/forked", "--format", "json"])
            .unwrap();
        match cli.command {
            Commands::Tree { all, format, .. } => {
                assert!(!all);
                assert_eq!(format, "json");
            }
            _ => panic!("expected Tree"),
        }
    }

    #[test]
    fn parse_rejects_empty_or_whitespace_workspace_on_every_subcommand() {
        let subcommands: &[&[&str]] = &[
            &["init", "-w"],
            &["checkpoint", "-w"],
            &["rollback", "-w"],
            &["delete", "-w"],
            &["list", "-w"],
            &["diff", "-w"],
            &["status", "-w"],
            &["cleanup", "-w"],
            &["recover", "-w"],
            &["fork", "-w"],
        ];
        // Trailing args needed to satisfy required-flag validation for some
        // subcommands. Tested independently for each blank value.
        let trailing: &[(&str, &[&str])] = &[
            ("init", &[]),
            ("checkpoint", &["-s", "snap-1"]),
            ("rollback", &["-s", "snap-1"]),
            ("delete", &["-s", "snap-1"]),
            ("list", &[]),
            ("diff", &["-f", "a", "-t", "b"]),
            ("status", &[]),
            ("cleanup", &[]),
            ("recover", &[]),
            ("fork", &["-s", "snap-1", "--destination", "/tmp/forked"]),
        ];
        for blank in ["", "   ", "\t"] {
            for sub in subcommands {
                let name = sub[0];
                let extra = trailing
                    .iter()
                    .find(|(n, _)| *n == name)
                    .map(|(_, a)| *a)
                    .unwrap_or(&[]);
                let mut argv: Vec<&str> = vec!["ws-ckpt"];
                argv.extend_from_slice(sub);
                argv.push(blank);
                argv.extend_from_slice(extra);
                let err = Cli::try_parse_from(&argv)
                    .err()
                    .unwrap_or_else(|| panic!("expected parse error for argv: {:?}", argv));
                assert_eq!(
                    err.kind(),
                    clap::error::ErrorKind::ValueValidation,
                    "argv {:?} should fail with ValueValidation, got {:?}",
                    argv,
                    err.kind()
                );
            }
        }
    }

    #[test]
    fn parse_accepts_non_blank_workspace() {
        // Sanity: non-blank values still parse.
        Cli::try_parse_from(["ws-ckpt", "init", "-w", "ws-abc"]).unwrap();
        Cli::try_parse_from(["ws-ckpt", "init", "-w", "/foo"]).unwrap();
        Cli::try_parse_from(["ws-ckpt", "init", "-w", "  abc  "]).unwrap();
    }

    #[test]
    fn resolve_workspace_arg_passes_through_non_empty() {
        assert_eq!(resolve_workspace_arg("ws-abc123").unwrap(), "ws-abc123");
        assert_eq!(resolve_workspace_arg("/abs/path").unwrap(), "/abs/path");
    }

    #[test]
    fn resolve_workspace_arg_resolves_bare_relative_path() {
        let cwd = std::env::current_dir().unwrap();
        assert_eq!(
            resolve_workspace_arg("relws").unwrap(),
            cwd.join("relws").to_string_lossy()
        );
        assert_eq!(
            resolve_workspace_arg("./relws").unwrap(),
            cwd.join("./relws").to_string_lossy()
        );
        assert_eq!(resolve_workspace_arg("ws-abc123").unwrap(), "ws-abc123");
    }

    /// A working directory that is not valid UTF-8 cannot become a daemon
    /// selector. A lossy conversion would replace each unreadable byte with
    /// U+FFFD and name a different, valid directory, so the relative selector
    /// is refused before any request is sent.
    #[test]
    fn resolve_workspace_arg_rejects_unrepresentable_directory() {
        use std::os::unix::ffi::OsStrExt as _;

        let cwd = std::path::PathBuf::from(std::ffi::OsStr::from_bytes(b"/tmp/b\xffd"));
        let error = resolve_workspace_arg_from(Some(&cwd), "relws").unwrap_err();
        assert!(error.to_string().contains("not valid UTF-8"), "{error:#}");
        assert!(
            error
                .to_string()
                .contains("pass an absolute path or a workspace ID"),
            "{error:#}"
        );
        assert!(!error.to_string().contains('\u{fffd}'), "{error:#}");
        let dotted = resolve_workspace_arg_from(Some(&cwd), "./relws")
            .unwrap_err()
            .to_string();
        assert!(dotted.contains("not valid UTF-8"), "{dotted}");
        // Selectors that never touch the working directory still resolve.
        assert_eq!(
            resolve_workspace_arg_from(Some(&cwd), "ws-abc123").unwrap(),
            "ws-abc123"
        );
        assert_eq!(
            resolve_workspace_arg_from(Some(&cwd), "/abs/path").unwrap(),
            "/abs/path"
        );
    }

    #[test]
    fn resolve_workspace_arg_rejects_relative_selector_without_cwd() {
        let error = resolve_workspace_arg_from(None, "relws").unwrap_err();
        assert!(
            error
                .to_string()
                .contains("the current directory is unavailable"),
            "{error:#}"
        );
        assert_eq!(
            resolve_workspace_arg_from(None, "/abs/path").unwrap(),
            "/abs/path"
        );
        assert_eq!(
            resolve_workspace_arg_from(None, "ws-abc123").unwrap(),
            "ws-abc123"
        );
    }

    /// A bare `ws-` name outside the generated ID format is a relative
    /// directory (#14518): it must resolve against the caller's cwd instead
    /// of passing through as a workspace ID the daemon cannot find.
    #[test]
    fn resolve_workspace_arg_treats_non_id_ws_names_as_paths() {
        let cwd = std::path::PathBuf::from("/tmp/caller");
        for name in [
            "ws-project",
            "ws-demo",
            "ws-",
            "ws-abc12",
            "ws-abc1234",
            "ws-ABC123",
            "ws-abc12g",
            "ws-abc123-",
            "ws-abc123-x",
            "ws-abc123-0",
            "ws-abc123-1",
            "ws-abc123-00",
            "ws-abc123-01",
            "ws-abc123-02",
            "ws-abc123-2-extra",
            "ws-abc123-+2",
            "ws-abc123-4294967296",
            "ws-abc123/sub",
        ] {
            assert_eq!(
                resolve_workspace_arg_from(Some(&cwd), name).unwrap(),
                format!("/tmp/caller/{name}"),
                "{name} should resolve as a relative path"
            );
        }
        // Without a cwd the name takes the relative-path error, not ID
        // passthrough.
        let error = resolve_workspace_arg_from(None, "ws-project").unwrap_err();
        assert!(
            error
                .to_string()
                .contains("the current directory is unavailable"),
            "{error:#}"
        );
    }

    #[test]
    fn resolve_workspace_arg_passes_generated_ids_and_collision_suffixes() {
        let cwd = std::path::PathBuf::from("/tmp/caller");
        for id in [
            "ws-abc123",
            "ws-000000",
            "ws-abcdef",
            "ws-abc123-2",
            "ws-abc123-42",
            "ws-abc123-4294967295",
        ] {
            assert_eq!(
                resolve_workspace_arg_from(Some(&cwd), id).unwrap(),
                id,
                "{id} should pass through as a workspace ID"
            );
        }
    }

    #[test]
    fn resolve_init_workspace_arg_treats_ws_names_as_paths() {
        let cwd = std::path::PathBuf::from("/tmp/caller");
        assert_eq!(
            resolve_init_workspace_arg_from(Some(&cwd), "ws-abc123").unwrap(),
            "/tmp/caller/ws-abc123"
        );
        assert_eq!(
            resolve_init_workspace_arg_from(Some(&cwd), "/abs/path").unwrap(),
            "/abs/path"
        );
    }

    #[test]
    fn resolve_init_workspace_arg_rejects_unrepresentable_directory() {
        use std::os::unix::ffi::OsStrExt as _;

        let cwd = std::path::PathBuf::from(std::ffi::OsStr::from_bytes(b"/tmp/b\xffd"));
        let error = resolve_init_workspace_arg_from(Some(&cwd), "ws-abc123").unwrap_err();
        assert!(error.to_string().contains("not valid UTF-8"), "{error:#}");
        assert!(
            error.to_string().contains("pass an absolute path"),
            "{error:#}"
        );
        assert!(!error.to_string().contains("workspace ID"), "{error:#}");
        assert!(!error.to_string().contains('\u{fffd}'), "{error:#}");
    }

    #[test]
    fn resolve_init_workspace_arg_rejects_relative_selector_without_cwd() {
        let error = resolve_init_workspace_arg_from(None, "ws-abc123").unwrap_err();
        assert!(
            error
                .to_string()
                .contains("the current directory is unavailable"),
            "{error:#}"
        );
        assert_eq!(
            resolve_init_workspace_arg_from(None, "/abs/path").unwrap(),
            "/abs/path"
        );
    }

    #[test]
    fn parse_checkpoint_full() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "checkpoint",
            "--workspace",
            "/tmp/test",
            "--snapshot",
            "msg1-step0",
            "-m",
            "save point",
            "--metadata",
            r#"{"key":"value"}"#,
        ])
        .unwrap();
        match cli.command {
            Commands::Checkpoint {
                workspace,
                snapshot,
                message,
                metadata,
                ..
            } => {
                assert_eq!(workspace, "/tmp/test");
                assert_eq!(snapshot.as_deref(), Some("msg1-step0"));
                assert_eq!(message.as_deref(), Some("save point"));
                assert_eq!(metadata.as_deref(), Some(r#"{"key":"value"}"#));
            }
            _ => panic!("expected Checkpoint"),
        }
    }

    #[test]
    fn parse_checkpoint_minimal() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "checkpoint",
            "--workspace",
            "/ws",
            "--snapshot",
            "snap-1",
        ])
        .unwrap();
        match cli.command {
            Commands::Checkpoint {
                snapshot,
                message,
                metadata,
                ..
            } => {
                assert_eq!(snapshot.as_deref(), Some("snap-1"));
                assert!(message.is_none());
                assert!(metadata.is_none());
            }
            _ => panic!("expected Checkpoint"),
        }
    }

    #[test]
    fn parse_checkpoint_short_message_flag() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "checkpoint",
            "--workspace",
            "/ws",
            "--snapshot",
            "snap-1",
            "-m",
            "备注",
        ])
        .unwrap();
        match cli.command {
            Commands::Checkpoint { message, .. } => {
                assert_eq!(message.as_deref(), Some("备注"));
            }
            _ => panic!("expected Checkpoint"),
        }
    }

    #[test]
    fn parse_rejects_empty_or_whitespace_checkpoint_id() {
        for blank in ["", " ", "   ", "\t"] {
            let err = Cli::try_parse_from(["ws-ckpt", "checkpoint", "-w", "/ws", "-s", blank])
                .err()
                .unwrap_or_else(|| panic!("expected parse error for id {:?}", blank));
            assert_eq!(
                err.kind(),
                clap::error::ErrorKind::ValueValidation,
                "id {:?} should fail with ValueValidation, got {:?}",
                blank,
                err.kind()
            );
        }
    }

    #[test]
    fn parse_rejects_checkpoint_id_with_path_separators() {
        for bad in ["foo/bar", "..", ".", "a\\b", "/abs"] {
            let err = Cli::try_parse_from(["ws-ckpt", "checkpoint", "-w", "/ws", "-s", bad])
                .err()
                .unwrap_or_else(|| panic!("expected parse error for id {:?}", bad));
            assert_eq!(
                err.kind(),
                clap::error::ErrorKind::ValueValidation,
                "id {:?} should fail with ValueValidation, got {:?}",
                bad,
                err.kind()
            );
        }
    }

    #[test]
    fn parse_accepts_reasonable_checkpoint_ids() {
        for good in ["snap-1", "msg1-step2", "before-refactor", "v1.2.3"] {
            Cli::try_parse_from(["ws-ckpt", "checkpoint", "-w", "/ws", "-s", good])
                .unwrap_or_else(|_| panic!("expected acceptance for id {:?}", good));
        }
    }

    #[test]
    fn parse_checkpoint_accepts_snapshot_and_legacy_id_flags() {
        // Primary: --snapshot / -s → snapshot field
        let cli =
            Cli::try_parse_from(["ws-ckpt", "checkpoint", "-w", "/ws", "--snapshot", "snap-1"])
                .unwrap();
        match &cli.command {
            Commands::Checkpoint {
                snapshot,
                legacy_id,
                ..
            } => {
                assert_eq!(snapshot.as_deref(), Some("snap-1"));
                assert!(legacy_id.is_none());
            }
            _ => panic!("expected Checkpoint"),
        }

        let cli =
            Cli::try_parse_from(["ws-ckpt", "checkpoint", "-w", "/ws", "-s", "snap-2"]).unwrap();
        match &cli.command {
            Commands::Checkpoint {
                snapshot,
                legacy_id,
                ..
            } => {
                assert_eq!(snapshot.as_deref(), Some("snap-2"));
                assert!(legacy_id.is_none());
            }
            _ => panic!("expected Checkpoint"),
        }

        // Legacy alias: --id / -i → legacy_id field (still parses correctly).
        let cli =
            Cli::try_parse_from(["ws-ckpt", "checkpoint", "-w", "/ws", "--id", "snap-3"]).unwrap();
        match &cli.command {
            Commands::Checkpoint {
                snapshot,
                legacy_id,
                ..
            } => {
                assert!(snapshot.is_none());
                assert_eq!(legacy_id.as_deref(), Some("snap-3"));
            }
            _ => panic!("expected Checkpoint"),
        }

        let cli =
            Cli::try_parse_from(["ws-ckpt", "checkpoint", "-w", "/ws", "-i", "snap-4"]).unwrap();
        match &cli.command {
            Commands::Checkpoint {
                snapshot,
                legacy_id,
                ..
            } => {
                assert!(snapshot.is_none());
                assert_eq!(legacy_id.as_deref(), Some("snap-4"));
            }
            _ => panic!("expected Checkpoint"),
        }
    }

    #[test]
    fn parse_checkpoint_rejects_both_snapshot_and_id() {
        let result = Cli::try_parse_from([
            "ws-ckpt",
            "checkpoint",
            "-w",
            "/ws",
            "--snapshot",
            "snap-1",
            "--id",
            "snap-2",
        ]);
        assert!(
            result.is_err(),
            "--snapshot and --id should be mutually exclusive"
        );
    }

    // Cases that go through `snapshot_id_value_parser`. Each row is
    // (label, args-with-`SNAP`-placeholder); `SNAP` is replaced per bad value.
    fn snapshot_arg_invocations() -> Vec<(&'static str, Vec<&'static str>)> {
        vec![
            (
                "rollback -s",
                vec!["ws-ckpt", "rollback", "-w", "/ws", "-s", "SNAP"],
            ),
            (
                "delete -s",
                vec!["ws-ckpt", "delete", "-w", "/ws", "-s", "SNAP"],
            ),
            (
                "diff -f",
                vec!["ws-ckpt", "diff", "-w", "/ws", "-f", "SNAP", "-t", "ok"],
            ),
            (
                "diff -t",
                vec!["ws-ckpt", "diff", "-w", "/ws", "-f", "ok", "-t", "SNAP"],
            ),
        ]
    }

    #[test]
    fn parse_rejects_empty_or_whitespace_snapshot_args() {
        for (label, template) in snapshot_arg_invocations() {
            for blank in ["", " ", "   ", "\t"] {
                let args: Vec<&str> = template
                    .iter()
                    .map(|a| if *a == "SNAP" { blank } else { *a })
                    .collect();
                let err = Cli::try_parse_from(&args).err().unwrap_or_else(|| {
                    panic!("{}: expected parse error for blank {:?}", label, blank)
                });
                assert_eq!(
                    err.kind(),
                    clap::error::ErrorKind::ValueValidation,
                    "{}: blank {:?} should fail with ValueValidation, got {:?}",
                    label,
                    blank,
                    err.kind()
                );
            }
        }
    }

    #[test]
    fn parse_rejects_path_traversal_snapshot_args() {
        for (label, template) in snapshot_arg_invocations() {
            for bad in ["foo/bar", "..", ".", "a\\b", "/abs"] {
                let args: Vec<&str> = template
                    .iter()
                    .map(|a| if *a == "SNAP" { bad } else { *a })
                    .collect();
                let err = Cli::try_parse_from(&args).err().unwrap_or_else(|| {
                    panic!("{}: expected parse error for value {:?}", label, bad)
                });
                assert_eq!(
                    err.kind(),
                    clap::error::ErrorKind::ValueValidation,
                    "{}: value {:?} should fail with ValueValidation, got {:?}",
                    label,
                    bad,
                    err.kind()
                );
            }
        }
    }

    #[test]
    fn parse_rollback() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "rollback",
            "--workspace",
            "/tmp/test",
            "--snapshot",
            "msg1-step1",
        ])
        .unwrap();
        match cli.command {
            Commands::Rollback {
                workspace,
                to,
                num_ancestors,
                preview,
                ..
            } => {
                assert_eq!(workspace, "/tmp/test");
                assert_eq!(to.as_deref(), Some("msg1-step1"));
                assert_eq!(num_ancestors, None);
                assert!(!preview);
            }
            _ => panic!("expected Rollback"),
        }
    }

    #[test]
    fn parse_rollback_num_ancestors() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "rollback",
            "--workspace",
            "/tmp/test",
            "--num-ancestors",
            "3",
        ])
        .unwrap();
        match cli.command {
            Commands::Rollback {
                workspace,
                to,
                num_ancestors,
                preview,
                ..
            } => {
                assert_eq!(workspace, "/tmp/test");
                assert_eq!(to, None);
                assert_eq!(num_ancestors, Some(3));
                assert!(!preview);
            }
            _ => panic!("expected Rollback"),
        }
    }

    #[test]
    fn parse_rollback_preview() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "rollback",
            "--workspace",
            "/tmp/test",
            "--snapshot",
            "msg1-step1",
            "--preview",
        ])
        .unwrap();
        match cli.command {
            Commands::Rollback {
                workspace,
                to,
                preview,
                ..
            } => {
                assert_eq!(workspace, "/tmp/test");
                assert_eq!(to.as_deref(), Some("msg1-step1"));
                assert!(preview);
            }
            _ => panic!("expected Rollback"),
        }
    }

    #[test]
    fn parse_delete_default_no_force() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "delete",
            "--workspace",
            "/ws",
            "--snapshot",
            "abc123",
        ])
        .unwrap();
        match cli.command {
            Commands::Delete {
                workspace,
                snapshot,
                force,
            } => {
                assert_eq!(workspace.as_deref(), Some("/ws"));
                assert_eq!(snapshot, "abc123");
                assert!(!force, "force should default to false");
            }
            _ => panic!("expected Delete"),
        }
    }

    #[test]
    fn parse_delete_with_force() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "delete",
            "-w",
            "/ws",
            "--snapshot",
            "abc123",
            "--force",
        ])
        .unwrap();
        match cli.command {
            Commands::Delete {
                workspace, force, ..
            } => {
                assert_eq!(workspace.as_deref(), Some("/ws"));
                assert!(force);
            }
            _ => panic!("expected Delete"),
        }
    }

    #[test]
    fn parse_delete_short_snapshot_flag() {
        let cli = Cli::try_parse_from(["ws-ckpt", "delete", "-w", "/ws", "-s", "abc123"]).unwrap();
        match cli.command {
            Commands::Delete {
                workspace,
                snapshot,
                force,
            } => {
                assert_eq!(workspace.as_deref(), Some("/ws"));
                assert_eq!(snapshot, "abc123");
                assert!(!force);
            }
            _ => panic!("expected Delete"),
        }
    }

    #[test]
    fn delete_missing_snapshot_fails() {
        let result = Cli::try_parse_from(["ws-ckpt", "delete", "--workspace", "/ws"]);
        assert!(result.is_err(), "delete without --snapshot should fail");
    }

    #[test]
    fn delete_without_workspace_parses_ok() {
        let cli = Cli::try_parse_from(["ws-ckpt", "delete", "--snapshot", "abc"]).unwrap();
        match cli.command {
            Commands::Delete {
                workspace,
                snapshot,
                ..
            } => {
                assert!(workspace.is_none());
                assert_eq!(snapshot, "abc");
            }
            _ => panic!("expected Delete"),
        }
    }

    // ── Error cases ──

    #[test]
    fn init_missing_workspace_fails() {
        let result = Cli::try_parse_from(["ws-ckpt", "init"]);
        assert!(result.is_err(), "init without --workspace should fail");
    }

    #[test]
    fn checkpoint_missing_workspace_fails() {
        let result = Cli::try_parse_from(["ws-ckpt", "checkpoint", "--snapshot", "snap-1"]);
        assert!(
            result.is_err(),
            "checkpoint without --workspace should fail"
        );
    }

    #[test]
    fn checkpoint_missing_snapshot_parses_as_none() {
        let cli = Cli::try_parse_from(["ws-ckpt", "checkpoint", "--workspace", "/ws"]).unwrap();
        match cli.command {
            Commands::Checkpoint {
                snapshot,
                legacy_id,
                ..
            } => {
                assert!(snapshot.is_none());
                assert!(legacy_id.is_none());
            }
            _ => panic!("expected Checkpoint"),
        }
    }

    #[test]
    fn generate_auto_id_matches_expected_format() {
        let id = generate_auto_id();
        assert!(
            id.starts_with("ckpt-"),
            "auto id should start with ckpt- prefix"
        );
        assert_eq!(
            id.len(),
            "ckpt-YYYYMMDDTHHmmss.fff-xxxxxxxxxxxx".len(),
            "auto id {:?} has unexpected length",
            id
        );
        let timestamp = &id[5..24];
        assert!(
            timestamp
                .chars()
                .all(|c| c.is_ascii_digit() || c == 'T' || c == '.'),
            "auto id timestamp {:?} contains unexpected characters",
            timestamp
        );
        assert_eq!(
            id.as_bytes()[24],
            b'-',
            "auto id {:?} missing suffix separator",
            id
        );
        let suffix = &id[25..];
        assert_eq!(suffix.len(), 12);
        assert!(
            suffix
                .chars()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()),
            "auto id suffix {:?} must be lowercase hex",
            suffix
        );
        assert_eq!(
            ws_ckpt_common::validate_snapshot_id(&id),
            Ok(()),
            "auto id {:?} must pass snapshot ID validation",
            id
        );
    }

    #[test]
    fn generate_auto_id_produces_unique_ids_under_burst() {
        use std::collections::HashSet;
        use std::sync::{Arc, Barrier};

        let threads = 16;
        let per_thread = 8;
        let barrier = Arc::new(Barrier::new(threads));
        let mut handles = Vec::with_capacity(threads);
        for _ in 0..threads {
            let barrier = Arc::clone(&barrier);
            handles.push(std::thread::spawn(move || {
                barrier.wait();
                (0..per_thread)
                    .map(|_| generate_auto_id())
                    .collect::<Vec<_>>()
            }));
        }

        let mut ids = HashSet::with_capacity(threads * per_thread);
        for handle in handles {
            for id in handle.join().unwrap() {
                assert!(ids.insert(id), "duplicate auto-generated checkpoint ID");
            }
        }
        assert_eq!(ids.len(), threads * per_thread);
    }

    #[test]
    fn auto_id_fallback_suffix_varies_within_same_timestamp() {
        use std::collections::HashSet;

        let fixed = chrono::Utc::now();
        let mut seen = HashSet::new();
        for _ in 0..64 {
            let suffix = auto_id_fallback_suffix(fixed);
            assert!(suffix <= 0x0000_ffff_ffff_ffff);
            assert!(seen.insert(suffix), "duplicate fallback suffix");
        }
    }

    #[tokio::test]
    async fn execute_checkpoint_retries_auto_id_on_collision() {
        use std::collections::VecDeque;

        let mut candidates = VecDeque::from([
            "ckpt-dup-1".to_string(),
            "ckpt-dup-2".to_string(),
            "ckpt-fresh-3".to_string(),
        ]);
        let mut sent = Vec::new();
        let (request, response) = execute_checkpoint_request(
            "/tmp/ws-demo".to_string(),
            None,
            Some("auto msg".to_string()),
            Some(r#"{"k":1}"#.to_string()),
            || candidates.pop_front().expect("candidate ID"),
            |req| {
                let attempt = sent.len() + 1;
                let id = match &req {
                    Request::Checkpoint {
                        workspace,
                        id,
                        message,
                        metadata,
                        pin,
                    } => {
                        assert_eq!(workspace, "/tmp/ws-demo");
                        assert_eq!(message.as_deref(), Some("auto msg"));
                        assert_eq!(metadata.as_deref(), Some(r#"{"k":1}"#));
                        assert!(!pin);
                        id.clone()
                    }
                    other => panic!("unexpected request: {other:?}"),
                };
                sent.push(id.clone());
                async move {
                    if attempt < 3 {
                        anyhow::Ok(Response::Error {
                            code: ErrorCode::SnapshotAlreadyExists,
                            message: format!("snapshot id '{id}' already exists in workspace"),
                        })
                    } else {
                        Ok(Response::CheckpointOk { snapshot_id: id })
                    }
                }
            },
        )
        .await
        .unwrap();

        assert_eq!(sent, vec!["ckpt-dup-1", "ckpt-dup-2", "ckpt-fresh-3"]);
        assert!(matches!(
            request,
            Request::Checkpoint { id, .. } if id == "ckpt-fresh-3"
        ));
        assert!(matches!(
            response,
            Response::CheckpointOk { snapshot_id } if snapshot_id == "ckpt-fresh-3"
        ));
    }

    #[tokio::test]
    async fn execute_checkpoint_bounds_auto_id_retries() {
        let mut generated = 0usize;
        let mut attempts = 0usize;
        let (_, response) = execute_checkpoint_request(
            "/tmp/ws-demo".to_string(),
            None,
            None,
            None,
            || {
                generated += 1;
                format!("ckpt-collide-{generated}")
            },
            |_| {
                attempts += 1;
                async move {
                    anyhow::Ok(Response::Error {
                        code: ErrorCode::SnapshotAlreadyExists,
                        message: "already exists".to_string(),
                    })
                }
            },
        )
        .await
        .unwrap();

        assert_eq!(generated, AUTO_ID_MAX_ATTEMPTS);
        assert_eq!(attempts, AUTO_ID_MAX_ATTEMPTS);
        assert!(matches!(
            response,
            Response::Error {
                code: ErrorCode::SnapshotAlreadyExists,
                ..
            }
        ));
    }

    #[tokio::test]
    async fn execute_checkpoint_does_not_retry_explicit_id() {
        let mut generated = 0usize;
        let mut attempts = 0usize;
        let (request, response) = execute_checkpoint_request(
            "/tmp/ws-demo".to_string(),
            Some("user-snap".to_string()),
            None,
            None,
            || {
                generated += 1;
                "unexpected-auto".to_string()
            },
            |_| {
                attempts += 1;
                async move {
                    anyhow::Ok(Response::Error {
                        code: ErrorCode::SnapshotAlreadyExists,
                        message: "snapshot id 'user-snap' already exists in workspace".to_string(),
                    })
                }
            },
        )
        .await
        .unwrap();

        assert_eq!(generated, 0);
        assert_eq!(attempts, 1);
        assert!(matches!(
            request,
            Request::Checkpoint { id, .. } if id == "user-snap"
        ));
        assert!(matches!(
            response,
            Response::Error {
                code: ErrorCode::SnapshotAlreadyExists,
                ..
            }
        ));
    }

    #[tokio::test]
    async fn execute_checkpoint_does_not_retry_other_errors_or_ipc_failures() {
        for reply in [
            Response::Error {
                code: ErrorCode::WriteLockConflict,
                message: "active write".to_string(),
            },
            Response::Error {
                code: ErrorCode::DiskSpaceInsufficient,
                message: "no space".to_string(),
            },
            Response::Error {
                code: ErrorCode::WorkspaceNotFound,
                message: "not found".to_string(),
            },
            Response::CheckpointSkipped {
                reason: "Empty workspace, no snapshot created.".to_string(),
            },
        ] {
            let mut attempts = 0usize;
            let (_, response) = execute_checkpoint_request(
                "/tmp/ws-demo".to_string(),
                None,
                None,
                None,
                || "ckpt-auto-1".to_string(),
                |_| {
                    attempts += 1;
                    let reply = reply.clone();
                    async move { anyhow::Ok(reply) }
                },
            )
            .await
            .unwrap();
            assert_eq!(attempts, 1);
            assert_eq!(format!("{response:?}"), format!("{reply:?}"));
        }

        let mut ipc_attempts = 0usize;
        let err = execute_checkpoint_request(
            "/tmp/ws-demo".to_string(),
            None,
            None,
            None,
            || "ckpt-auto-1".to_string(),
            |_| {
                ipc_attempts += 1;
                async move { Err(anyhow::anyhow!("ipc disconnected")) }
            },
        )
        .await
        .unwrap_err();
        assert_eq!(ipc_attempts, 1);
        assert!(err.to_string().contains("ipc disconnected"));
    }

    #[test]
    fn rollback_missing_both_target_and_ancestors_parses_but_fields_none() {
        let cli = Cli::try_parse_from(["ws-ckpt", "rollback", "--workspace", "/ws"]).unwrap();
        match cli.command {
            Commands::Rollback {
                to, num_ancestors, ..
            } => {
                assert!(to.is_none());
                assert!(num_ancestors.is_none());
            }
            _ => panic!("expected Rollback"),
        }
    }

    // ── Metadata JSON validation ──
    // Note: clap accepts --metadata as a raw string. JSON validation happens
    // at runtime in the run() function via serde_json::from_str, not at parse time.
    // So both valid and invalid JSON will parse successfully at the clap level.

    #[test]
    fn metadata_valid_json_parses() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "checkpoint",
            "--workspace",
            "/ws",
            "--snapshot",
            "snap-1",
            "--metadata",
            r#"{"key":"value"}"#,
        ])
        .unwrap();
        match cli.command {
            Commands::Checkpoint { metadata, .. } => {
                let json_str = metadata.unwrap();
                // Verify it's valid JSON
                let v: serde_json::Value = serde_json::from_str(&json_str).unwrap();
                assert_eq!(v["key"], "value");
            }
            _ => panic!("expected Checkpoint"),
        }
    }

    #[test]
    fn metadata_invalid_json_parsed_but_invalid() {
        // clap will accept the string, but serde_json::from_str should fail
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "checkpoint",
            "--workspace",
            "/ws",
            "--snapshot",
            "snap-1",
            "--metadata",
            "not-json",
        ])
        .unwrap();
        match cli.command {
            Commands::Checkpoint { metadata, .. } => {
                let json_str = metadata.unwrap();
                let result = serde_json::from_str::<serde_json::Value>(&json_str);
                assert!(result.is_err(), "invalid JSON should fail to parse");
            }
            _ => panic!("expected Checkpoint"),
        }
    }

    // ── handle_response: DeleteOk output branching ──

    #[tokio::test]
    async fn delete_ok_snapshot_shows_deleted_message() {
        let response = Response::DeleteOk {
            target: "msg1-step0".to_string(),
        };
        let request = Request::Delete {
            workspace: Some("/ws".to_string()),
            snapshot: "msg1-step0".to_string(),
            force: false,
        };
        let result = handle_response(response, &request).await;
        assert!(result.is_ok());
    }

    // ── Phase 2 CLI parsing tests ──

    #[test]
    fn parse_list() {
        let cli = Cli::try_parse_from(["ws-ckpt", "list", "--workspace", "/tmp/test"]).unwrap();
        match cli.command {
            Commands::List {
                workspace, format, ..
            } => {
                assert_eq!(workspace.as_deref(), Some("/tmp/test"));
                assert_eq!(format, "table"); // default
            }
            _ => panic!("expected List"),
        }
    }

    #[test]
    fn parse_list_orphans_with_and_without_workspace() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "list",
            "-w",
            "/ws",
            "--orphans",
            "--format",
            "json",
        ])
        .unwrap();
        assert!(
            matches!(cli.command, Commands::List { workspace: Some(ws), orphans: true, format, .. } if ws == "/ws" && format == "json")
        );
        let cli = Cli::try_parse_from(["ws-ckpt", "list", "--orphans"]).unwrap();
        assert!(matches!(
            cli.command,
            Commands::List {
                workspace: None,
                orphans: true,
                ..
            }
        ));
    }

    #[test]
    fn parse_list_pagination() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "list",
            "--limit",
            "10",
            "--cursor",
            "opaque-cursor",
            "--format",
            "json",
        ])
        .unwrap();
        assert!(matches!(
            cli.command,
            Commands::List {
                format,
                limit: Some(10),
                cursor: Some(cursor),
                ..
            } if format == "json" && cursor == "opaque-cursor"
        ));
        assert!(Cli::try_parse_from(["ws-ckpt", "list", "--limit", "0"]).is_err());
        assert!(Cli::try_parse_from(["ws-ckpt", "list", "--offset", "20"]).is_err());
        let cli = Cli::try_parse_from(["ws-ckpt", "list", "--cursor", "next"]).unwrap();
        assert!(matches!(
            cli.command,
            Commands::List {
                limit: None,
                cursor: Some(cursor),
                ..
            } if cursor == "next"
        ));
    }

    fn control_snapshot_items() -> Vec<SnapshotListItem> {
        let created_at = chrono::DateTime::from_timestamp(1_700_000_000, 0).unwrap();
        vec![
            SnapshotListItem::Full(ws_ckpt_common::SnapshotEntry {
                id: "evil\nINJECTED-ROW\t\u{1b}[31m\u{85}".into(),
                workspace: "/tmp/工作区\nforged\tpath\\n".into(),
                meta: ws_ckpt_common::SnapshotMeta {
                    created_at,
                    pinned: false,
                    missing: true,
                    message: Some("note\r\nforged\t\u{7f}\\n".into()),
                    metadata: None,
                    parent_id: None,
                    child_ids: vec![],
                },
            }),
            SnapshotListItem::Summary(ws_ckpt_common::SnapshotSummary {
                id: "tab\there".into(),
                workspace: "/tmp/short".into(),
                created_at,
                pinned: true,
                missing: true,
                omitted_fields: vec!["message\nforged".into()],
            }),
            SnapshotListItem::Full(ws_ckpt_common::SnapshotEntry {
                id: "normal".into(),
                workspace: "/tmp/normal".into(),
                meta: ws_ckpt_common::SnapshotMeta {
                    created_at,
                    pinned: false,
                    missing: false,
                    message: None,
                    metadata: None,
                    parent_id: None,
                    child_ids: vec![],
                },
            }),
        ]
    }

    #[test]
    fn list_table_escapes_controls_and_aligns_escaped_columns() {
        let mut output = Vec::new();
        write_snapshot_table(&mut output, &control_snapshot_items(), Some("next-page")).unwrap();
        let output = String::from_utf8(output).unwrap();
        assert!(!output.chars().any(|c| c.is_control() && c != '\n'));
        let lines: Vec<_> = output.lines().collect();
        assert_eq!(lines.len(), 8, "{output}");
        assert!(lines[2].contains(r"/tmp/工作区\nforged\tpath\\n"));
        assert!(lines[2].contains(r"evil\nINJECTED-ROW\t\u{1b}[31m\u{85} [MISSING]"));
        assert!(lines[2].ends_with(r"note\r\nforged\t\u{7f}\\n"));
        assert!(lines[3].contains(r"tab\there [MISSING] [SUMMARY]"));
        assert!(lines[3].ends_with(r"details omitted: message\nforged"));
        assert!(lines[4].ends_with("false  -"));
        assert_eq!(lines[6], "Total: 3 snapshot(s)");
        assert_eq!(
            lines[7],
            "More snapshots are available. Next cursor: next-page"
        );

        let snapshot_column = lines[0].find("SNAPSHOT").unwrap();
        let date_column = lines[0].find("CREATED").unwrap();
        for (row, id) in lines[2..5].iter().zip([r"evil\n", r"tab\there", "normal"]) {
            let snapshot_text: String = row.chars().skip(snapshot_column).collect();
            assert!(snapshot_text.starts_with(id), "{row}");
            let date_start = row
                .find(
                    &chrono::DateTime::from_timestamp(1_700_000_000, 0)
                        .unwrap()
                        .with_timezone(&chrono::Local)
                        .format("%Y-%m-%d")
                        .to_string(),
                )
                .unwrap();
            assert_eq!(row[..date_start].chars().count(), date_column);
        }
    }

    #[test]
    fn list_json_preserves_control_fields_in_full_and_summary_entries() {
        for explicit_page in [false, true] {
            let _ = take_json_output();
            let snapshots = control_snapshot_items();
            let expected: Vec<_> = snapshots
                .iter()
                .map(|item| snapshot_item_json(item).unwrap())
                .collect();
            render_snapshot_list(snapshots, Some("next".into()), "json", explicit_page).unwrap();
            let output = take_json_output().unwrap();
            let entries = if explicit_page {
                assert_eq!(output["next_cursor"], "next");
                &output["snapshots"]
            } else {
                &output
            };
            assert_eq!(entries, &serde_json::Value::Array(expected));
            assert_eq!(entries[0]["id"], "evil\nINJECTED-ROW\t\u{1b}[31m\u{85}");
            assert_eq!(entries[0]["workspace"], "/tmp/工作区\nforged\tpath\\n");
            assert_eq!(entries[0]["meta"]["message"], "note\r\nforged\t\u{7f}\\n");
            assert_eq!(entries[1]["id"], "tab\there");
            let encoded = serde_json::to_string(&output).unwrap();
            assert!(!encoded.contains('\n'));
            assert!(encoded.contains(r"evil\nINJECTED-ROW\t"));
        }
    }

    #[test]
    fn aggregate_list_combines_pages_into_one_json_array() {
        let _ = take_json_output();
        let first = SnapshotListItem::Summary(ws_ckpt_common::SnapshotSummary {
            id: "s1".into(),
            workspace: "/ws".into(),
            created_at: chrono::Utc::now(),
            pinned: false,
            missing: false,
            omitted_fields: vec!["message".into()],
        });
        let second = SnapshotListItem::Summary(ws_ckpt_common::SnapshotSummary {
            id: "s2".into(),
            workspace: "/ws".into(),
            created_at: chrono::Utc::now(),
            pinned: false,
            missing: false,
            omitted_fields: vec!["metadata".into()],
        });
        let mut all = Vec::new();
        assert_eq!(
            accept_list_page(
                &mut all,
                Response::ListPageOk {
                    snapshots: vec![first],
                    next_cursor: Some("next".into()),
                },
            )
            .unwrap()
            .as_deref(),
            Some("next")
        );
        assert_eq!(
            accept_list_page(
                &mut all,
                Response::ListPageOk {
                    snapshots: vec![second],
                    next_cursor: None,
                },
            )
            .unwrap(),
            None
        );
        render_snapshot_list(all, None, "json", false).unwrap();
        let output = take_json_output().expect("single JSON output");
        assert_eq!(output.as_array().map(Vec::len), Some(2));
    }

    #[test]
    fn aggregate_list_failure_does_not_emit_partial_json() {
        let _ = take_json_output();
        let summary = SnapshotListItem::Summary(ws_ckpt_common::SnapshotSummary {
            id: "s1".into(),
            workspace: "/ws".into(),
            created_at: chrono::Utc::now(),
            pinned: false,
            missing: false,
            omitted_fields: vec!["message".into()],
        });
        let mut all = Vec::new();
        let cursor = accept_list_page(
            &mut all,
            Response::ListPageOk {
                snapshots: vec![summary],
                next_cursor: Some("next".into()),
            },
        )
        .unwrap();
        assert_eq!(cursor.as_deref(), Some("next"));
        let error = accept_list_page(
            &mut all,
            Response::Error {
                code: ErrorCode::InternalError,
                message: "later page failed".into(),
            },
        )
        .unwrap_err();
        assert!(error.to_string().contains("later page failed"));
        assert!(take_json_output().is_none());
    }

    #[test]
    fn summary_json_preserves_metadata_paths_and_detail_marker() {
        let _ = take_json_output();
        let created_at = chrono::Utc::now();
        render_snapshot_list(
            vec![
                SnapshotListItem::Full(ws_ckpt_common::SnapshotEntry {
                    id: "s-full".into(),
                    workspace: "/ws".into(),
                    meta: ws_ckpt_common::SnapshotMeta {
                        created_at,
                        pinned: true,
                        missing: false,
                        message: None,
                        metadata: None,
                        parent_id: None,
                        child_ids: vec![],
                    },
                }),
                SnapshotListItem::Summary(ws_ckpt_common::SnapshotSummary {
                    id: "s-large".into(),
                    workspace: "/ws".into(),
                    created_at,
                    pinned: true,
                    missing: false,
                    omitted_fields: vec![
                        "message".into(),
                        "metadata".into(),
                        "parent_id".into(),
                        "child_ids".into(),
                    ],
                }),
            ],
            None,
            "json",
            false,
        )
        .unwrap();
        let output = take_json_output().unwrap();
        assert_eq!(output[1]["detail"], "summary");
        for field in ["created_at", "pinned", "missing"] {
            assert_eq!(output[0]["meta"][field], output[1]["meta"][field]);
            assert!(output[1].get(field).is_none());
        }
        assert_eq!(
            output[1]["meta"]["created_at"],
            serde_json::to_value(created_at).unwrap()
        );
        assert_eq!(output[1]["meta"]["pinned"], true);
        assert_eq!(output[1]["meta"]["missing"], false);
        for field in ["message", "metadata", "parent_id", "child_ids"] {
            assert!(output[1]["meta"].get(field).is_none());
            assert!(output[1]["omitted_fields"]
                .as_array()
                .unwrap()
                .contains(&serde_json::json!(field)));
        }
    }

    #[test]
    fn parse_list_rejects_invalid_format() {
        let error = Cli::try_parse_from(["ws-ckpt", "list", "--format", "jso"])
            .err()
            .expect("invalid list format must be rejected");
        assert!(error.to_string().contains("invalid value 'jso'"));
    }

    #[test]
    fn parse_list_json_format() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "list",
            "--workspace",
            "/tmp/test",
            "--format",
            "json",
        ])
        .unwrap();
        match cli.command {
            Commands::List { format, .. } => {
                assert_eq!(format, "json");
            }
            _ => panic!("expected List"),
        }
    }

    #[test]
    fn parse_diff() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "diff",
            "--workspace",
            "/tmp/test",
            "--from",
            "msg1-step0",
            "--to",
            "msg2-step0",
        ])
        .unwrap();
        match cli.command {
            Commands::Diff {
                workspace,
                from,
                to,
                format,
            } => {
                assert_eq!(workspace, "/tmp/test");
                assert_eq!(from, "msg1-step0");
                assert_eq!(to, Some("msg2-step0".to_string()));
                assert_eq!(format, "text");
            }
            _ => panic!("expected Diff"),
        }
    }

    #[test]
    fn parse_diff_json_against_live() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "diff",
            "-w",
            "/tmp/test",
            "--from",
            "snapshot-1",
            "--format",
            "json",
        ])
        .unwrap();
        assert!(matches!(cli.command, Commands::Diff { to: None, format, .. } if format == "json"));
    }

    #[test]
    fn parse_diff_rejects_invalid_format() {
        let error = Cli::try_parse_from([
            "ws-ckpt",
            "diff",
            "-w",
            "/tmp/test",
            "--from",
            "snapshot-1",
            "--format",
            "jso",
        ])
        .err()
        .expect("invalid diff format must be rejected");
        assert_eq!(error.kind(), clap::error::ErrorKind::InvalidValue);
    }

    #[test]
    fn parse_status() {
        let cli = Cli::try_parse_from(["ws-ckpt", "status"]).unwrap();
        match cli.command {
            Commands::Status { workspace, format } => {
                assert!(workspace.is_none());
                assert_eq!(format, "table");
            }
            _ => panic!("expected Status"),
        }
    }

    #[test]
    fn parse_status_with_workspace() {
        let cli = Cli::try_parse_from(["ws-ckpt", "status", "--workspace", "/tmp/ws"]).unwrap();
        match cli.command {
            Commands::Status { workspace, format } => {
                assert_eq!(workspace.as_deref(), Some("/tmp/ws"));
                assert_eq!(format, "table");
            }
            _ => panic!("expected Status"),
        }
    }

    #[test]
    fn parse_status_rejects_invalid_format() {
        let error = Cli::try_parse_from(["ws-ckpt", "status", "--format", "jso"])
            .err()
            .expect("invalid status format must be rejected");
        assert!(error.to_string().contains("invalid value 'jso'"));
    }

    #[test]
    fn parse_status_json_format() {
        let cli = Cli::try_parse_from(["ws-ckpt", "status", "--format", "json"]).unwrap();
        match cli.command {
            Commands::Status { format, .. } => {
                assert_eq!(format, "json");
            }
            _ => panic!("expected Status"),
        }
    }

    #[test]
    fn parse_cleanup() {
        let cli = Cli::try_parse_from(["ws-ckpt", "cleanup", "--workspace", "/tmp/test"]).unwrap();
        match cli.command {
            Commands::Cleanup {
                workspace,
                keep,
                preview,
            } => {
                assert_eq!(workspace, "/tmp/test");
                assert_eq!(keep, 20); // default
                assert!(!preview);
            }
            _ => panic!("expected Cleanup"),
        }
    }

    #[test]
    fn parse_cleanup_with_keep() {
        let cli = Cli::try_parse_from([
            "ws-ckpt",
            "cleanup",
            "--workspace",
            "/tmp/test",
            "--keep",
            "5",
        ])
        .unwrap();
        match cli.command {
            Commands::Cleanup { keep, .. } => {
                assert_eq!(keep, 5);
            }
            _ => panic!("expected Cleanup"),
        }
    }

    #[test]
    fn list_without_workspace_parses_ok() {
        let cli = Cli::try_parse_from(["ws-ckpt", "list"]).unwrap();
        match cli.command {
            Commands::List {
                workspace,
                format,
                reverse,
                ..
            } => {
                assert!(workspace.is_none());
                assert_eq!(format, "table");
                assert!(!reverse);
            }
            _ => panic!("expected List"),
        }
    }

    #[test]
    fn list_parses_reverse_with_a_continuation() {
        let command = Cli::try_parse_from([
            "ws-ckpt",
            "list",
            "--reverse",
            "--limit",
            "20",
            "--cursor",
            "opaque",
        ])
        .unwrap();
        assert!(matches!(
            command.command,
            Commands::List { reverse: true, limit: Some(20), cursor: Some(cursor), .. }
                if cursor == "opaque"
        ));
    }

    #[test]
    fn diff_missing_from_fails() {
        let result = Cli::try_parse_from([
            "ws-ckpt",
            "diff",
            "--workspace",
            "/ws",
            "--to",
            "msg1-step0",
        ]);
        assert!(result.is_err(), "diff without --from should fail");
    }

    #[test]
    fn cleanup_missing_workspace_fails() {
        let result = Cli::try_parse_from(["ws-ckpt", "cleanup"]);
        assert!(result.is_err(), "cleanup without --workspace should fail");
    }

    fn parse_config_args(argv: &[&str]) -> ConfigArgs {
        let cli = Cli::try_parse_from(argv).expect("config args should parse");
        match cli.command {
            Commands::Config(a) => a,
            _ => panic!("expected Config"),
        }
    }

    #[test]
    fn parse_config_no_scope_is_overview() {
        // `ws-ckpt config` (no -g/-w, no flags) parses successfully — it's the
        // view-only overview. Update flags without scope are rejected at
        // runtime, not by clap.
        let args = parse_config_args(&["ws-ckpt", "config"]);
        assert!(!args.global);
        assert!(args.workspace.is_none());
    }

    #[test]
    fn parse_config_global_and_workspace_conflict() {
        let result = Cli::try_parse_from(["ws-ckpt", "config", "-g", "-w", "/tmp/ws"]);
        assert!(
            result.is_err(),
            "-g and -w should be mutually exclusive (ArgGroup)"
        );
    }

    #[test]
    fn parse_config_global_view() {
        let args = parse_config_args(&["ws-ckpt", "config", "-g"]);
        assert!(args.global);
        assert!(args.workspace.is_none());
        assert!(args.health_check_interval.is_none());
    }

    #[test]
    fn parse_config_global_with_all_flags() {
        let args = parse_config_args(&[
            "ws-ckpt",
            "config",
            "-g",
            "--health-check-interval",
            "120",
            "--img-size",
            "30",
            "--img-max-percent",
            "40",
        ]);
        assert!(args.global);
        assert_eq!(args.health_check_interval, Some(120));
        assert_eq!(args.img_size, Some(30));
        assert_eq!(args.img_max_percent, Some(40.0));
    }

    #[test]
    fn parse_reload() {
        let cli = Cli::try_parse_from(["ws-ckpt", "reload"]).unwrap();
        assert!(matches!(cli.command, Commands::Reload));
    }

    #[test]
    fn parse_reload_rejects_args() {
        let result = Cli::try_parse_from(["ws-ckpt", "reload", "--foo"]);
        assert!(result.is_err(), "reload should accept no arguments");
    }

    #[test]
    fn parse_config_global_enable_auto_cleanup() {
        let args = parse_config_args(&["ws-ckpt", "config", "-g", "--enable-auto-cleanup"]);
        assert!(args.enable_auto_cleanup);
        assert!(!args.disable_auto_cleanup);
    }

    #[test]
    fn parse_config_global_disable_auto_cleanup() {
        let args = parse_config_args(&["ws-ckpt", "config", "-g", "--disable-auto-cleanup"]);
        assert!(!args.enable_auto_cleanup);
        assert!(args.disable_auto_cleanup);
    }

    #[test]
    fn parse_config_enable_disable_conflict() {
        let result = Cli::try_parse_from([
            "ws-ckpt",
            "config",
            "-g",
            "--enable-auto-cleanup",
            "--disable-auto-cleanup",
        ]);
        assert!(
            result.is_err(),
            "--enable-auto-cleanup and --disable-auto-cleanup must be mutually exclusive"
        );
    }

    #[test]
    fn parse_config_auto_cleanup_keep_count() {
        let args = parse_config_args(&["ws-ckpt", "config", "-g", "--auto-cleanup-keep", "20"]);
        assert_eq!(args.auto_cleanup_keep, Some(CleanupRetention::Count(20)));
    }

    #[test]
    fn parse_config_auto_cleanup_keep_zero_disables() {
        let args = parse_config_args(&["ws-ckpt", "config", "-g", "--auto-cleanup-keep", "0"]);
        let keep = args.auto_cleanup_keep.expect("keep should be set");
        assert!(keep.is_disabled());
        assert_eq!(keep, CleanupRetention::Count(0));
    }

    #[test]
    fn parse_config_auto_cleanup_keep_age() {
        let args = parse_config_args(&["ws-ckpt", "config", "-g", "--auto-cleanup-keep", "30d"]);
        match args.auto_cleanup_keep {
            Some(CleanupRetention::Age { raw, secs }) => {
                assert_eq!(raw, "30d");
                assert_eq!(secs, 30 * 24 * 3600);
            }
            other => panic!("expected Age variant, got {:?}", other),
        }
    }

    #[test]
    fn parse_config_auto_cleanup_keep_invalid() {
        let result = Cli::try_parse_from(["ws-ckpt", "config", "-g", "--auto-cleanup-keep", "abc"]);
        assert!(
            result.is_err(),
            "non-numeric value without duration unit should be rejected"
        );
    }

    #[test]
    fn parse_config_auto_cleanup_interval() {
        let args =
            parse_config_args(&["ws-ckpt", "config", "-g", "--auto-cleanup-interval", "3600"]);
        assert_eq!(args.auto_cleanup_interval, Some(3600));
    }

    #[test]
    fn parse_config_workspace_view() {
        let args = parse_config_args(&["ws-ckpt", "config", "-w", "/tmp/proj"]);
        assert!(!args.global);
        assert_eq!(args.workspace.as_deref(), Some("/tmp/proj"));
        assert!(!args.reset);
    }

    #[test]
    fn parse_config_workspace_reset() {
        let args = parse_config_args(&["ws-ckpt", "config", "-w", "/tmp/proj", "--reset"]);
        assert!(args.reset);
        assert_eq!(args.workspace.as_deref(), Some("/tmp/proj"));
    }

    #[test]
    fn parse_config_workspace_set_keep() {
        let args = parse_config_args(&[
            "ws-ckpt",
            "config",
            "-w",
            "/tmp/proj",
            "--auto-cleanup-keep",
            "5",
        ]);
        assert_eq!(args.auto_cleanup_keep, Some(CleanupRetention::Count(5)));
    }

    #[test]
    fn parse_config_reset_conflicts_with_other_updates() {
        let result = Cli::try_parse_from([
            "ws-ckpt",
            "config",
            "-w",
            "/tmp/proj",
            "--reset",
            "--auto-cleanup-keep",
            "5",
        ]);
        assert!(
            result.is_err(),
            "--reset must conflict with other update flags"
        );
    }

    #[test]
    fn parse_config_format_defaults_to_text() {
        let args = parse_config_args(&["ws-ckpt", "config", "-g"]);
        assert_eq!(args.format, "text");
        assert_eq!(
            parse_output_format(&args.format).unwrap(),
            OutputFormat::Text
        );
    }

    #[test]
    fn parse_config_format_json_accepted() {
        let args = parse_config_args(&["ws-ckpt", "config", "-g", "--format", "json"]);
        assert_eq!(args.format, "json");
        assert_eq!(
            parse_output_format(&args.format).unwrap(),
            OutputFormat::Json
        );
    }

    #[test]
    fn parse_output_format_rejects_typo() {
        // Anything other than text/json must fail loudly — a silent
        // fallback to text would break plugin scripts that asked for JSON.
        assert!(parse_output_format("jso").is_err());
        assert!(parse_output_format("YAML").is_err());
        assert!(parse_output_format("").is_err());
    }

    #[test]
    fn workspace_policy_json_schema_is_versioned() {
        // The `schema` field lets consumers reject an unknown version. This
        // pins v1: a deliberate shape change must also bump this assert, so
        // an accidental field rename is caught here.
        use ws_ckpt_common::{EffectivePolicy, GlobalPolicySnapshot, WorkspacePolicy};
        let effective = EffectivePolicy {
            auto_cleanup: true,
            auto_cleanup_keep: CleanupRetention::Count(5),
        };
        let local = WorkspacePolicy::default();
        let global = GlobalPolicySnapshot {
            auto_cleanup: true,
            auto_cleanup_keep: CleanupRetention::Count(20),
        };
        let json =
            WorkspacePolicyJson::from_views("ws-test".to_string(), &effective, &local, &global);
        let s = serde_json::to_string(&json).unwrap();
        assert!(s.contains(r#""schema":"ws-ckpt-policy/v1""#));
        // Tagged retention (consumer can match on `mode`, no number-vs-
        // string discrimination needed).
        assert!(s.contains(r#""mode":"count""#));
        assert!(s.contains(r#""count":5"#));
        // is_disabled pre-computed on the wire.
        assert!(s.contains(r#""is_disabled":false"#));
    }

    #[test]
    fn workspace_policy_json_age_retention_emits_tagged_form() {
        use ws_ckpt_common::{EffectivePolicy, GlobalPolicySnapshot, WorkspacePolicy};
        let effective = EffectivePolicy {
            auto_cleanup: true,
            auto_cleanup_keep: CleanupRetention::age("30d").unwrap(),
        };
        let local = WorkspacePolicy::default();
        let global = GlobalPolicySnapshot {
            auto_cleanup: true,
            auto_cleanup_keep: CleanupRetention::Count(20),
        };
        let json =
            WorkspacePolicyJson::from_views("ws-test".to_string(), &effective, &local, &global);
        let s = serde_json::to_string(&json).unwrap();
        assert!(s.contains(r#""mode":"age""#));
        assert!(s.contains(r#""raw":"30d""#));
        assert!(s.contains(r#""secs":2592000"#));
    }

    #[test]
    fn workspace_policy_json_count_zero_is_disabled() {
        // Regression: openclaw rendered `Count(0)` as "0" with no disabled
        // marker, though the scheduler skips it. Pre-computing is_disabled
        // via from_views(... &effective ...) walks the production path,
        // so a future regression that breaks `is_disabled()` would fail
        // here too — not just the wire format.
        use ws_ckpt_common::{EffectivePolicy, GlobalPolicySnapshot, WorkspacePolicy};
        let effective = EffectivePolicy {
            auto_cleanup: true,
            auto_cleanup_keep: CleanupRetention::Count(0),
        };
        let local = WorkspacePolicy::default();
        let global = GlobalPolicySnapshot {
            auto_cleanup: true,
            auto_cleanup_keep: CleanupRetention::Count(0),
        };
        let json =
            WorkspacePolicyJson::from_views("ws-test".to_string(), &effective, &local, &global);
        let s = serde_json::to_string(&json).unwrap();
        assert!(s.contains(r#""mode":"count""#));
        assert!(s.contains(r#""count":0"#));
        // Critical: is_disabled MUST be true even though auto_cleanup=true,
        // because keep is Count(0). That's the whole bug this prevents.
        assert!(s.contains(r#""is_disabled":true"#));
    }

    #[test]
    fn parse_unregister_requires_workspace_and_keeps_force_optional() {
        assert!(Cli::try_parse_from(["ws-ckpt", "unregister"]).is_err());
        let cli =
            Cli::try_parse_from(["ws-ckpt", "unregister", "-w", "/tmp/ws", "--force"]).unwrap();
        assert!(
            matches!(cli.command, Commands::Unregister { workspace, force: true } if workspace == "/tmp/ws")
        );
    }

    #[test]
    fn recovery_confirmation_uses_daemon_identity_and_refuses_missing_preview() {
        let preview = RecoveryPreview {
            ws_id: Some("ws-actual".into()),
            registration_path: "/real-parent/repo".into(),
            snapshot_count: 19,
            confirmation_digest: [7; 32],
        };
        let received = recovery_preview_from_response(Response::RecoverPreviewOk {
            preview: preview.clone(),
        })
        .unwrap();
        assert_eq!(received, preview);
        assert!(recovery_preview_from_response(Response::RecoverOk {
            workspace: "/alias-parent/repo".into(),
        })
        .unwrap_err()
        .to_string()
        .contains("upgrade/restart"));
        assert!(recovery_preview_from_response(Response::Error {
            code: ErrorCode::WorkspaceNotFound,
            message: "registration disappeared".into(),
        })
        .unwrap_err()
        .to_string()
        .contains("registration disappeared"));
    }

    // ── Recover CLI parsing tests ──

    #[test]
    fn parse_recover_with_workspace() {
        let cli =
            Cli::try_parse_from(["ws-ckpt", "recover", "--workspace", "/tmp/my-project"]).unwrap();
        match cli.command {
            Commands::Recover {
                workspace,
                all,
                force,
            } => {
                assert_eq!(workspace.as_deref(), Some("/tmp/my-project"));
                assert!(!all);
                assert!(!force);
            }
            _ => panic!("expected Recover"),
        }
    }

    #[test]
    fn parse_recover_with_short_workspace() {
        let cli = Cli::try_parse_from(["ws-ckpt", "recover", "-w", "/tmp/ws"]).unwrap();
        match cli.command {
            Commands::Recover { workspace, .. } => {
                assert_eq!(workspace.as_deref(), Some("/tmp/ws"));
            }
            _ => panic!("expected Recover"),
        }
    }

    #[test]
    fn parse_recover_all() {
        let cli = Cli::try_parse_from(["ws-ckpt", "recover", "--all"]).unwrap();
        match cli.command {
            Commands::Recover {
                workspace,
                all,
                force,
            } => {
                assert!(workspace.is_none());
                assert!(all);
                assert!(!force);
            }
            _ => panic!("expected Recover"),
        }
    }

    #[test]
    fn parse_recover_all_force() {
        let cli = Cli::try_parse_from(["ws-ckpt", "recover", "--all", "--force"]).unwrap();
        match cli.command {
            Commands::Recover {
                workspace,
                all,
                force,
            } => {
                assert!(workspace.is_none());
                assert!(all);
                assert!(force);
            }
            _ => panic!("expected Recover"),
        }
    }

    #[test]
    fn parse_recover_no_args_parses_ok() {
        // No args is valid at parse time; runtime validates
        let cli = Cli::try_parse_from(["ws-ckpt", "recover"]).unwrap();
        match cli.command {
            Commands::Recover {
                workspace,
                all,
                force,
            } => {
                assert!(workspace.is_none());
                assert!(!all);
                assert!(!force);
            }
            _ => panic!("expected Recover"),
        }
    }

    #[test]
    fn parse_recover_workspace_and_all_conflicts() {
        let result = Cli::try_parse_from(["ws-ckpt", "recover", "--workspace", "/ws", "--all"]);
        assert!(result.is_err(), "--workspace and --all should conflict");
    }

    #[test]
    fn parse_recover_workspace_force() {
        let cli = Cli::try_parse_from(["ws-ckpt", "recover", "-w", "/tmp/ws", "--force"]).unwrap();
        match cli.command {
            Commands::Recover {
                workspace,
                all,
                force,
            } => {
                assert_eq!(workspace.as_deref(), Some("/tmp/ws"));
                assert!(!all);
                assert!(force);
            }
            _ => panic!("expected Recover"),
        }
    }

    // ── unlanded_global_settings: `config -g` write must actually reach the daemon ──

    fn img_config(
        img_size: Option<u64>,
        img_max_percent: Option<f64>,
    ) -> ws_ckpt_common::FileConfig {
        ws_ckpt_common::FileConfig {
            backend: ws_ckpt_common::BackendConfig {
                btrfs_loop: Some(ws_ckpt_common::BtrfsLoopConfig {
                    img_size,
                    img_max_percent,
                }),
                ..Default::default()
            },
            ..Default::default()
        }
    }

    #[tokio::test]
    async fn global_reload_fails_if_peer_reads_request_then_disconnects() {
        let (mut client, mut peer) = UnixStream::pair().unwrap();
        let frame = encode_frame(&Request::ReloadGlobalConfig).unwrap();
        let disconnect = async move {
            let length = peer.read_u32_le().await.unwrap();
            let mut payload = vec![0; length as usize];
            peer.read_exact(&mut payload).await.unwrap();
            assert!(matches!(
                decode_payload(&payload).unwrap(),
                Request::ReloadGlobalConfig
            ));
        };
        let (reply, ()) = tokio::join!(exchange_frame(&mut client, &frame), disconnect);
        let saved = img_config(Some(47), None);
        let err = confirm_global_reload(&saved, reply, OutputFormat::Json).unwrap_err();
        assert!(format!("{err:#}").contains("failed to read response length"));
        assert_eq!(take_json_output().unwrap()["img_size_gb"], 47);
    }

    #[test]
    fn global_reload_requires_the_daemons_copy_of_the_saved_file() {
        let saved = img_config(Some(47), None);
        let ack = |file| {
            Ok(Response::ReloadConfigOk {
                config: ws_ckpt_common::ConfigReport {
                    mount_path: "/mnt/ckpt".into(),
                    socket_path: "/run/ckpt.sock".into(),
                    log_level: "info".into(),
                    auto_cleanup: false,
                    auto_cleanup_keep: CleanupRetention::Count(20),
                    auto_cleanup_interval_secs: 600,
                    health_check_interval_secs: 60,
                    // The live image size takes effect only at the next bootstrap.
                    img_size: 30,
                    img_max_percent: 40.0,
                },
                file,
            })
        };
        confirm_global_reload(&saved, ack(Some(saved.clone())), OutputFormat::Json).unwrap();
        assert_eq!(take_json_output().unwrap()["img_size_gb"], 30);

        for (reply, expected) in [
            (ack(None), "did not confirm reading"),
            (ack(Some(img_config(Some(30), None))), "img-size"),
            (
                Ok(Response::CleanupOk { removed: vec![] }),
                "unexpected response",
            ),
            (
                Ok(Response::Error {
                    code: ErrorCode::InternalError,
                    message: "cannot read config".into(),
                }),
                "cannot read config",
            ),
        ] {
            let err = confirm_global_reload(&saved, reply, OutputFormat::Text).unwrap_err();
            assert!(err.to_string().contains(expected), "{err:#}");
        }
    }

    #[test]
    fn no_unlanded_settings_when_daemon_reloaded_same_file() {
        let saved = ws_ckpt_common::FileConfig {
            auto_cleanup: Some(true),
            auto_cleanup_keep: Some(CleanupRetention::Count(3)),
            health_check_interval_secs: Some(30),
            ..Default::default()
        };
        assert!(unlanded_global_settings(&saved, &saved).is_empty());
    }

    #[test]
    fn btrfs_pin_only_difference_names_saved_and_daemon_values() {
        let pin = |path: &str| ws_ckpt_common::FileConfig {
            backend: ws_ckpt_common::BackendConfig {
                btrfs_base: Some(ws_ckpt_common::BtrfsBaseConfig {
                    btrfs_mount: Some(PathBuf::from(path)),
                }),
                ..Default::default()
            },
            ..Default::default()
        };
        let saved = pin("/data mount");
        let unset = ws_ckpt_common::FileConfig::default();
        assert_eq!(
            unlanded_global_settings(&saved, &unset),
            ["backend btrfs_mount: file has /data mount, daemon has unset"]
        );
        assert_eq!(
            unlanded_global_settings(&unset, &saved),
            ["backend btrfs_mount: file has unset, daemon has /data mount"]
        );
        assert_eq!(
            unlanded_global_settings(&saved, &pin("/old")),
            ["backend btrfs_mount: file has /data mount, daemon has /old"]
        );
        assert!(unlanded_global_settings(&saved, &saved).is_empty());
    }

    #[test]
    fn unlanded_settings_reported_when_daemon_never_saw_the_file() {
        // Sidecar case: daemon's own /etc/ws-ckpt/config.toml is absent, so it
        // reloads into built-in defaults while the CLI wrote a real policy.
        let saved = ws_ckpt_common::FileConfig {
            auto_cleanup: Some(true),
            auto_cleanup_keep: Some(CleanupRetention::Count(3)),
            auto_cleanup_interval_secs: Some(600),
            health_check_interval_secs: Some(30),
            ..Default::default()
        };
        let unlanded = unlanded_global_settings(&saved, &ws_ckpt_common::FileConfig::default());
        assert_eq!(unlanded.len(), 4, "got: {:?}", unlanded);
        assert!(unlanded[0].starts_with("auto-cleanup: file has true, daemon has unset"));
    }

    #[test]
    fn img_only_write_is_reported_when_daemon_never_saw_the_file() {
        // Bootstrap-only settings are the case a runtime view cannot catch: the
        // daemon would keep the running image size either way.
        let saved = img_config(Some(64), Some(75.0));
        let unlanded = unlanded_global_settings(&saved, &ws_ckpt_common::FileConfig::default());
        assert_eq!(unlanded.len(), 2, "got: {:?}", unlanded);
        assert!(unlanded[0].starts_with("img-size: file has 64, daemon has unset"));
    }

    #[test]
    fn img_write_the_daemon_read_is_not_reported() {
        let saved = img_config(Some(64), None);
        assert!(unlanded_global_settings(&saved, &saved).is_empty());
    }

    #[test]
    fn age_retention_compares_by_value() {
        let saved = ws_ckpt_common::FileConfig {
            auto_cleanup_keep: Some(CleanupRetention::age("30d").unwrap()),
            ..Default::default()
        };
        assert!(unlanded_global_settings(&saved, &saved).is_empty());

        let stale = ws_ckpt_common::FileConfig {
            auto_cleanup_keep: Some(CleanupRetention::age("7d").unwrap()),
            ..Default::default()
        };
        assert_eq!(unlanded_global_settings(&saved, &stale).len(), 1);
    }

    // ── disabled_warning_for: warn whenever the user touched a policy field but effective stays disabled ──

    fn eff(cleanup: bool, keep: CleanupRetention) -> ws_ckpt_common::EffectivePolicy {
        ws_ckpt_common::EffectivePolicy {
            auto_cleanup: cleanup,
            auto_cleanup_keep: keep,
        }
    }

    #[test]
    fn warn_enable_only_when_global_keep_is_zero() {
        // Old gate: --enable-auto-cleanup, no --keep, global keep is 0.
        let e = eff(true, CleanupRetention::Count(0));
        let l = ws_ckpt_common::WorkspacePolicy::default();
        let msg = disabled_warning_for(true, false, &e, &l).expect("warning expected");
        assert!(
            msg.contains("global auto_cleanup_keep is 0"),
            "got: {}",
            msg
        );
    }

    #[test]
    fn warn_enable_with_keep_zero_supplied() {
        // #5: --enable-auto-cleanup --auto-cleanup-keep 0 must still warn.
        let e = eff(true, CleanupRetention::Count(0));
        let l = ws_ckpt_common::WorkspacePolicy {
            auto_cleanup: Some(true),
            auto_cleanup_keep: Some(CleanupRetention::Count(0)),
        };
        let msg = disabled_warning_for(true, true, &e, &l).expect("warning expected");
        assert!(msg.contains("local auto_cleanup_keep is 0"), "got: {}", msg);
    }

    #[test]
    fn warn_keep_only_when_global_cleanup_is_off() {
        // #6: --auto-cleanup-keep 5 alone, global cleanup is false.
        let e = eff(false, CleanupRetention::Count(5));
        let l = ws_ckpt_common::WorkspacePolicy {
            auto_cleanup: None,
            auto_cleanup_keep: Some(CleanupRetention::Count(5)),
        };
        let msg = disabled_warning_for(false, true, &e, &l).expect("warning expected");
        assert!(msg.contains("global auto_cleanup is false"), "got: {}", msg);
    }

    #[test]
    fn no_warn_when_effective_active() {
        let e = eff(true, CleanupRetention::Count(20));
        let l = ws_ckpt_common::WorkspacePolicy {
            auto_cleanup: Some(true),
            auto_cleanup_keep: Some(CleanupRetention::Count(20)),
        };
        assert!(disabled_warning_for(true, true, &e, &l).is_none());
    }

    #[test]
    fn no_warn_when_user_supplied_nothing() {
        // Daemon view alone (no PATCH fields) must not produce a warning.
        let e = eff(false, CleanupRetention::Count(0));
        let l = ws_ckpt_common::WorkspacePolicy::default();
        assert!(disabled_warning_for(false, false, &e, &l).is_none());
    }

    #[test]
    fn init_daemon_resolves_only_interrupted_initializations() {
        // A bare `ws-*` name is still a caller-relative path, not a registry ID.
        assert!(!daemon_resolves_missing_init_target("ws-abc123"));
        // Any other name is a path, like anything that contains a separator.
        assert!(!daemon_resolves_missing_init_target("myws"));
        assert!(!daemon_resolves_missing_init_target("ws-abc123/sub"));
        assert!(!daemon_resolves_missing_init_target("sub\\ws-abc123"));

        let dir =
            std::env::temp_dir().join(format!("ws-ckpt-init-precheck-unit-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let original = dir.join("ws").to_str().unwrap().to_owned();
        assert!(!daemon_resolves_missing_init_target(&original));
        // The daemon's `backup_path_for` ignores trailing slashes.
        std::fs::create_dir(format!("{original}.pre-init-bak")).unwrap();
        assert!(daemon_resolves_missing_init_target(&original));
        assert!(daemon_resolves_missing_init_target(&format!("{original}/")));
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
