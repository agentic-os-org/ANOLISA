//! Serve subcommand — start the API server
//!
//! Linux: full eBPF server with SQLite, auth, health routes.
//! macOS: delegates to agentsight::local::server (trajectory viewer).

use structopt::StructOpt;

/// Start the AgentSight API server
#[derive(Debug, StructOpt, Clone)]
pub struct ServeCommand {
    /// Host to bind to
    #[structopt(long, default_value = "127.0.0.1")]
    pub host: String,

    /// Port to bind to
    #[structopt(long, default_value = "7396")]
    pub port: u16,

    /// Custom database path (Linux only)
    #[cfg(target_os = "linux")]
    #[structopt(long)]
    pub db: Option<String>,

    /// Existing private AW service state directory to import (Linux only)
    #[cfg(target_os = "linux")]
    #[structopt(long, requires = "aw-binary", parse(from_os_str))]
    pub aw_audit_state_dir: Option<std::path::PathBuf>,

    /// Absolute path to the trusted AW executable that owns audit export (Linux only)
    #[cfg(target_os = "linux")]
    #[structopt(long, requires = "aw-audit-state-dir", parse(from_os_str))]
    pub aw_binary: Option<std::path::PathBuf>,

    /// Path to JSON configuration file (Linux only)
    #[cfg(target_os = "linux")]
    #[structopt(long, default_value = super::DEFAULT_CONFIG_PATH)]
    pub config: String,

    /// Path to JSON configuration file.
    ///
    /// Optional here, unlike on Linux, and with no default: the Linux default
    /// lives under `/etc`, which an unprivileged macOS run cannot create, and
    /// warning about that on every start would be noise. Supply it to turn on
    /// features that need configuration, such as second-level labelling.
    #[cfg(not(target_os = "linux"))]
    #[structopt(long)]
    pub config: Option<String>,
}

impl ServeCommand {
    pub fn execute(&self) {
        let host = self.host.clone();
        let port = self.port;

        #[cfg(target_os = "linux")]
        {
            use agentsight::server::run_server;

            let mut server_config = match super::load_server_config_strict(&self.config) {
                Ok(config) => config,
                Err(error) => {
                    eprintln!("{error}");
                    std::process::exit(1);
                }
            };
            let db_path = self
                .db
                .as_ref()
                .map(std::path::PathBuf::from)
                .unwrap_or_else(|| server_config.storage.genai_path());
            if self.db.is_some() {
                server_config.storage.base_path = db_path
                    .parent()
                    .filter(|path| !path.as_os_str().is_empty())
                    .unwrap_or_else(|| std::path::Path::new("."))
                    .to_path_buf();
            }
            // Initialize logging before warning: standalone `serve` does not
            // register a logger, so a `log::warn!` before this point is lost.
            server_config.apply_verbose();
            let aw_audit = self
                .aw_binary
                .clone()
                .zip(self.aw_audit_state_dir.clone())
                .and_then(|(binary, state)| {
                    use agentsight::aw_audit::{Export, Worker};
                    match Export::new(binary, state)
                        .and_then(|export| Worker::start(export, &server_config.storage.base_path))
                    {
                        Ok(worker) => Some(worker),
                        Err(error) => {
                            log::warn!("AW audit import disabled: {error}");
                            None
                        }
                    }
                });
            let auth_config = server_config.server_auth;
            let storage_config = server_config.storage;
            // The health checker discovers agents with the same rules the
            // trace path uses, so the dashboard reports the agents this
            // installation actually tracks.
            let cmdline_rules = server_config.cmdline_rules;
            let judge_enabled = server_config.features.reuse_llm_judge_enabled;

            if let Some(dir) = db_path.parent() {
                agentsight::container::warn_if_data_dir_not_persistent(dir);
            }

            let config_path = std::path::PathBuf::from(&self.config);
            let result = actix_web::rt::System::new().block_on(async move {
                run_server(
                    &host,
                    port,
                    db_path,
                    auth_config,
                    storage_config,
                    judge_enabled,
                    cmdline_rules,
                    Some(config_path),
                )
                .await
            });
            drop(aw_audit);
            if let Err(error) = result {
                eprintln!("Server error: {error}");
                std::process::exit(1);
            }
        }

        #[cfg(not(target_os = "linux"))]
        {
            let mut config = match self.config.as_deref() {
                Some(config_path) => match super::load_server_config_strict(config_path) {
                    Ok(config) => config,
                    Err(error) => {
                        eprintln!("{error}");
                        std::process::exit(1);
                    }
                },
                None => {
                    let mut default_config = agentsight::config::AgentsightConfig::new();
                    default_config.storage.base_path = dirs::data_local_dir()
                        .unwrap_or_else(|| std::path::PathBuf::from("."))
                        .join("agentsight");
                    default_config
                }
            };
            let judge_enabled = config.features.reuse_llm_judge_enabled;
            let config_path = config.config_path.clone();
            let storage_config = config.storage;

            actix_web::rt::System::new().block_on(async move {
                if let Err(e) = agentsight::local::server::run_server(
                    &host,
                    port,
                    storage_config,
                    judge_enabled,
                    config_path,
                )
                .await
                {
                    eprintln!("Server error: {e}");
                    std::process::exit(1);
                }
            });
        }
    }
}
