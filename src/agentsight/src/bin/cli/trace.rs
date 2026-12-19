//! Trace subcommand - agent activity tracing
//!
//! Linux: full eBPF-based tracing (probes → parser → aggregator → storage), or
//! trajectory collection only when `--no-ebpf` is passed.
//! macOS: trajectory collection only (JSONL file scanning → ATIF → SQLite).

use structopt::StructOpt;

/// Trace subcommand
#[derive(Debug, StructOpt, Clone)]
pub struct TraceCommand {
    /// Enable verbose/debug output.
    #[structopt(short, long)]
    pub verbose: bool,

    /// Run as daemon in background (Linux only)
    #[cfg(target_os = "linux")]
    #[structopt(long)]
    pub daemon: bool,
    /// PID file path for daemon mode (Linux only)
    #[cfg(target_os = "linux")]
    #[structopt(long, default_value = "/tmp/agentsight.pid")]
    pub pid_file: String,

    /// Enable file watch probe (monitors .jsonl file opens from traced processes)
    #[cfg(target_os = "linux")]
    #[structopt(long)]
    pub enable_filewatch: bool,

    /// Path to JSON configuration file (Linux only)
    #[cfg(target_os = "linux")]
    #[structopt(short, long, default_value = "/etc/agentsight/config.json")]
    pub config: String,

    /// Optional path to a JSON configuration file.
    #[cfg(not(target_os = "linux"))]
    #[structopt(short, long)]
    pub config: Option<String>,

    /// Skip eBPF probes and collect trajectories only (Linux only)
    ///
    /// Loading probes needs root or CAP_BPF/CAP_PERFMON, so an unprivileged run
    /// otherwise aborts at probe setup. Trajectory collection is pure user-space
    /// and keeps working. This flag implies trajectory collection regardless of
    /// `features.trajectory_collection.enabled`, since it is the only remaining
    /// data source in this mode.
    #[cfg(target_os = "linux")]
    #[structopt(long)]
    pub no_ebpf: bool,
}

impl TraceCommand {
    pub fn execute(&self) {
        #[cfg(target_os = "linux")]
        {
            self.execute_linux();
        }

        #[cfg(not(target_os = "linux"))]
        {
            let mut config = self
                .config
                .as_deref()
                .map(super::load_server_config)
                .unwrap_or_default();
            if self.config.is_none() {
                config.storage.base_path = dirs::data_local_dir()
                    .unwrap_or_else(|| std::path::PathBuf::from("."))
                    .join("agentsight");
            }
            agentsight::local::trace::run_local_trace(self.verbose, config);
        }
    }
}

// ─── Linux: eBPF + trajectory collector ──────────────────────────────────────

#[cfg(target_os = "linux")]
impl TraceCommand {
    fn execute_linux(&self) {
        if self.daemon {
            self.run_as_daemon();
            return;
        }

        self.run_selected_mode();
    }

    /// Dispatch to the eBPF pipeline or the probe-free trajectory collector.
    ///
    /// Shared by the foreground and daemon paths so `--no-ebpf` also applies
    /// when running in the background.
    fn run_selected_mode(&self) {
        if self.no_ebpf {
            self.run_trajectory_only();
        } else {
            self.run_tracing();
        }
    }

    /// Resolve relative CLI paths against `cwd` before `daemonize` switches working directory to `/tmp`.
    fn with_resolved_daemon_paths(&self, cwd: Option<&std::path::Path>) -> Self {
        let absolutize = |raw: &str| {
            let path = std::path::Path::new(raw);
            if path.is_absolute() {
                raw.to_string()
            } else if let Some(dir) = cwd {
                dir.join(path).to_string_lossy().into_owned()
            } else {
                raw.to_string()
            }
        };
        let mut resolved = self.clone();
        resolved.config = absolutize(&self.config);
        resolved.pid_file = absolutize(&self.pid_file);
        resolved
    }

    /// Run as daemon process
    fn run_as_daemon(&self) {
        use daemonize::Daemonize;

        let cwd = std::env::current_dir().ok();
        let resolved = self.with_resolved_daemon_paths(cwd.as_deref());

        println!("Starting agentsight in daemon mode...");
        println!("PID file: {}", resolved.pid_file);

        let daemonize = Daemonize::new()
            .pid_file(&resolved.pid_file)
            .chown_pid_file(true)
            .working_directory("/tmp");

        match daemonize.start() {
            Ok(_) => {
                resolved.run_selected_mode();
            }
            Err(e) => {
                eprintln!("Failed to daemonize: {e}");
                std::process::exit(1);
            }
        }
    }

    /// Run the actual tracing logic using AgentSight
    fn run_tracing(&self) {
        use agentsight::{AgentSight, AgentsightConfig};

        // Build AgentSight config (empty target_pids means trace all processes).
        // Note: `traceEnabled=false` from agentsight.json does NOT stop the agent
        // — token consumption (LLM call) data must always be collected by default.
        // The toggle only affects the SLS upload layer (LogtailExporter): when
        // traceEnabled=false, conversation content fields (gen_ai.input.messages /
        // gen_ai.output.messages) are dropped from uploaded records, but token
        // metadata (model, provider, token counts, etc.) is still uploaded.
        let config = AgentsightConfig::new()
            .set_verbose(self.verbose)
            .set_enable_filewatch(self.enable_filewatch)
            .set_config_path(std::path::PathBuf::from(&self.config));

        // Create AgentSight (auto-attaches probes and starts polling)
        let mut sight = match AgentSight::new(config) {
            Ok(s) => s,
            Err(e) => {
                eprintln!("Failed to create AgentSight: {e:#}");
                std::process::exit(1);
            }
        };

        // Register Ctrl+C handler for graceful shutdown.
        // This ensures AgentSight is dropped normally, which triggers
        // Storage::drop → WAL checkpoint, flushing data to the main db file.
        let running = sight.running_flag();
        ctrlc::set_handler(move || {
            log::info!("Ctrl+C received, shutting down gracefully...");
            running.store(false, std::sync::atomic::Ordering::SeqCst);
        })
        .expect("Failed to set Ctrl+C handler");

        // Run event loop (blocks until running flag is set to false)
        match sight.run() {
            Ok(count) => {
                println!("\nReceived {count} events total");
                println!("Token usage data saved. Use 'agentsight token' to query.");
            }
            Err(e) => {
                eprintln!("Error during tracing: {e}");
                std::process::exit(1);
            }
        }
        // `sight` drops here → Storage::drop → checkpoint
    }

    /// Collect trajectories without loading eBPF probes.
    ///
    /// Mirrors the macOS trace path (agent JSONL sessions → ATIF →
    /// `trajectories.db`) so unprivileged Linux sandboxes still produce
    /// trajectory data. Blocks until Ctrl+C.
    fn run_trajectory_only(&self) {
        use agentsight::AgentsightConfig;
        use agentsight::database::{
            DatabaseAccess, DatabaseCoverage, DatabaseId, DatabaseManager, DatabaseRole,
            DatabaseSpec,
        };
        use agentsight_sqlite_lifecycle::LifecycleError;
        use agentsight_trajectory_collector::{
            CollectorConfig, TrajectoryStore, run_collector_loop,
        };
        use std::sync::Arc;
        use std::sync::atomic::{AtomicBool, Ordering};
        use std::time::Duration;

        let config_path = std::path::PathBuf::from(&self.config);
        let mut config = AgentsightConfig::new()
            .set_verbose(self.verbose)
            .set_config_path(config_path.clone());
        // Scan interval and directories still come from the config file.
        // `ensure_default_agents_config` only materialises the default file; an
        // unprivileged run cannot write /etc/agentsight, and the load result
        // below reports whether any config was picked up.
        let _ = agentsight::config::ensure_default_agents_config(&config_path);
        let load_result = config.load_from_file(&config_path);
        config.apply_verbose();
        if let Err(e) = load_result {
            log::warn!("Config {config_path:?} unavailable ({e}); using built-in defaults");
        }

        let Some(db_path) = Self::resolve_trajectory_db_path(config.storage.trajectory_path())
        else {
            eprintln!(
                "Failed to open a writable trajectories.db in either the shared \
                 directory or $HOME; pass a writable HOME or grant write access."
            );
            std::process::exit(1);
        };
        // Warn about the directory the trajectory db will actually live in
        // (the shared dir or the $HOME fallback), not the unused default.
        if let Some(dir) = db_path.parent() {
            agentsight::container::warn_if_data_dir_not_persistent(dir);
        }

        let collector_config = CollectorConfig {
            scan_interval_secs: config.features.trajectory_scan_interval_secs,
            scan_dirs: config
                .features
                .trajectory_scan_dirs
                .as_ref()
                .map(|dirs| dirs.iter().map(std::path::PathBuf::from).collect()),
            maintenance: agentsight_trajectory_collector::TrajectoryMaintenancePolicy {
                retention_days: config.storage.trajectories.retention_days,
                max_db_size_mb: config.storage.trajectories.max_db_size_mb,
            },
        };

        // `run_collector_loop` treats the flag as "keep running", so Ctrl+C
        // clears it instead of setting it.
        let running = Arc::new(AtomicBool::new(true));
        let stop = Arc::clone(&running);
        // A missing handler only costs the graceful stop, so the collector still
        // runs; say so instead of aborting a working collection.
        if let Err(e) = ctrlc::set_handler(move || {
            stop.store(false, Ordering::SeqCst);
        }) {
            eprintln!("Could not install the Ctrl+C handler ({e}); stop with SIGTERM instead.");
        }

        // Printed rather than logged: the collector is the only output of this
        // mode, and the log level may suppress info records.
        println!("eBPF disabled (--no-ebpf): collecting trajectories only.");
        println!(
            "Database: {} (scan interval {}s)",
            db_path.display(),
            collector_config.scan_interval_secs
        );
        // `serve` derives trajectories.db from the --db directory, so a
        // non-default location has to be passed through explicitly.
        if let Some(dir) = db_path.parent() {
            println!(
                "View with: agentsight serve --db {}/genai_events.db",
                dir.display()
            );
        }
        println!("Press Ctrl+C to stop.");

        let manager = match DatabaseManager::new(
            DatabaseRole::Trace,
            [DatabaseSpec::new(
                DatabaseId::Trajectories,
                &db_path,
                DatabaseAccess::ReadWrite,
                DatabaseCoverage::Partial,
            )],
        ) {
            Ok(manager) => manager,
            Err(error) => {
                eprintln!("Failed to register trajectory database: {error}");
                std::process::exit(1);
            }
        };
        let store = match manager
            .open_read_write(DatabaseId::Trajectories, TrajectoryStore::new_with_path)
        {
            Ok(store) => Arc::new(store),
            Err(error) => {
                eprintln!(
                    "Failed to open trajectory store at {}: {error}",
                    db_path.display()
                );
                std::process::exit(1);
            }
        };
        if config.storage.trajectories.check_interval_secs > 0 {
            let target = Arc::clone(&store);
            let policy = collector_config.maintenance;
            let budget = Arc::new(agentsight::storage_budget::StorageBudget::new(
                config.config_path.clone(),
                &config.storage,
            ));
            let job = manager
                .maintenance_job(
                    DatabaseId::Trajectories,
                    Duration::from_secs(config.storage.trajectories.check_interval_secs),
                    move || {
                        let mut effective = policy;
                        effective.max_db_size_mb = budget
                            .effective_limit_mb(DatabaseId::Trajectories, policy.max_db_size_mb);
                        target.maintain(effective).map(|_| ()).map_err(|error| {
                            LifecycleError::MaintenanceJobFailed(error.to_string())
                        })
                    },
                )
                .and_then(|job| manager.start_maintenance(vec![job]));
            if let Err(error) = job {
                eprintln!("Failed to start trajectory maintenance: {error}");
                std::process::exit(1);
            }
        }
        run_collector_loop(store, &collector_config, &running);
        if let Err(error) = manager.stop_maintenance() {
            log::warn!("Trajectory maintenance worker shutdown failed: {error}");
        }
    }

    /// Pick a writable location for `trajectories.db`.
    ///
    /// Prefers the shared directory so `agentsight serve` finds the file without
    /// extra flags, then falls back to `$HOME/.local/share/agentsight` for
    /// unprivileged runs. Returns `None` when neither can be opened.
    fn resolve_trajectory_db_path(
        configured_path: std::path::PathBuf,
    ) -> Option<std::path::PathBuf> {
        // The `private` flag marks the home-directory fallback: it is the only
        // candidate whose parents may be traversable by other local users.
        let mut candidates = vec![(configured_path, false)];
        if let Some(home) = std::env::var_os("HOME") {
            candidates.push((
                std::path::PathBuf::from(home)
                    .join(".local/share/agentsight")
                    .join("trajectories.db"),
                true,
            ));
        }

        candidates
            .into_iter()
            .find(|(path, private)| Self::prepare_trajectory_db(path, *private))
            .map(|(path, _)| path)
    }

    /// Report whether `path` can host the trajectory database.
    ///
    /// This only prepares filesystem access; `DatabaseManager` performs the
    /// actual SQLite open and schema initialization. Private fallback paths use
    /// `0700` directories and `0600` files because trajectories contain complete
    /// conversations.
    fn prepare_trajectory_db(path: &std::path::Path, private: bool) -> bool {
        use std::fs::{DirBuilder, OpenOptions, Permissions};
        use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};

        let Some(parent) = path.parent() else {
            return false;
        };

        let created = if private {
            DirBuilder::new().recursive(true).mode(0o700).create(parent)
        } else {
            std::fs::create_dir_all(parent)
        };
        if let Err(error) = created {
            log::warn!("Trajectory DB directory {parent:?} unusable: {error}");
            return false;
        }

        let dir_file = match OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC)
            .open(parent)
        {
            Ok(file) => file,
            Err(error) => {
                log::warn!("Trajectory DB directory {parent:?} rejected: {error}");
                return false;
            }
        };
        let Ok(dir_meta) = dir_file.metadata() else {
            return false;
        };
        if private {
            if dir_meta.uid() != unsafe { libc::geteuid() } {
                log::warn!("Refusing trajectory DB directory {parent:?} owned by another UID");
                return false;
            }
            if let Err(error) = dir_file.set_permissions(Permissions::from_mode(0o700)) {
                log::warn!("Could not restrict {parent:?} to 0700: {error}");
                return false;
            }
        }

        let mut options = OpenOptions::new();
        options
            .create(true)
            .append(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK);
        if private {
            options.mode(0o600);
        }
        let file = match options.open(path) {
            Ok(file) => file,
            Err(error) => {
                log::warn!("Trajectory DB {path:?} unusable: {error}");
                return false;
            }
        };
        let Ok(meta) = file.metadata() else {
            return false;
        };
        if !meta.is_file() || meta.nlink() != 1 {
            log::warn!("Refusing non-regular or hardlinked trajectory DB {path:?}");
            return false;
        }
        if private {
            if meta.uid() != unsafe { libc::geteuid() } {
                log::warn!("Refusing trajectory DB {path:?} owned by another UID");
                return false;
            }
            if let Err(error) = file.set_permissions(Permissions::from_mode(0o600)) {
                log::warn!("Could not restrict {path:?} to 0600: {error}");
                return false;
            }
        }
        true
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::TraceCommand;
    use std::os::unix::fs::{PermissionsExt, symlink};

    #[test]
    fn prepare_trajectory_db_refuses_symlinks_without_chmod_or_creation() {
        let dir = tempfile::tempdir().unwrap();
        let victim = dir.path().join("victim.db");
        std::fs::write(&victim, "keep").unwrap();
        std::fs::set_permissions(&victim, std::fs::Permissions::from_mode(0o644)).unwrap();

        let file_link = dir.path().join("trajectories.db");
        symlink(&victim, &file_link).unwrap();
        assert!(!TraceCommand::prepare_trajectory_db(&file_link, true));
        assert_eq!(
            std::fs::metadata(&victim).unwrap().permissions().mode() & 0o777,
            0o644
        );

        let real_subdir = dir.path().join("real");
        std::fs::create_dir(&real_subdir).unwrap();
        let dir_link = dir.path().join("linked-dir");
        symlink(&real_subdir, &dir_link).unwrap();
        assert!(!TraceCommand::prepare_trajectory_db(
            &dir_link.join("trajectories.db"),
            true
        ));
        assert!(!real_subdir.join("trajectories.db").exists());

        let regular = dir.path().join("ok").join("trajectories.db");
        assert!(TraceCommand::prepare_trajectory_db(&regular, true));
        assert_eq!(
            std::fs::metadata(&regular).unwrap().permissions().mode() & 0o777,
            0o600
        );
    }
}
