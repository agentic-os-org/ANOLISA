//! Standalone AgentSight enforcement daemon.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

#[cfg(feature = "actplane")]
use agentsight_enforcer::ActPlaneBackend;
#[cfg(all(feature = "mock-backend", not(feature = "actplane")))]
use agentsight_enforcer::MockBackend;
use agentsight_enforcer::{EnforcementBackend, EnforcerService};

fn main() -> anyhow::Result<()> {
    init_logging();
    let socket_path = std::env::var("AGENTSIGHT_ENFORCER_SOCKET")
        .unwrap_or_else(|_| "/run/agentsight/enforcer.sock".into());
    #[cfg(feature = "cgroup-file-guard")]
    if std::env::var_os(agentsight_enforcer::cgroup_runtime::holder::WORKER_ENV).is_none()
        && let Some(config) = std::env::var_os("AGENTSIGHT_CGROUP_CONFIG")
    {
        let stop = termination_flag()?;
        agentsight_enforcer::cgroup_runtime::holder::serve(
            std::path::Path::new(&config),
            std::path::Path::new(&socket_path),
            stop.as_ref(),
        )?;
        return Ok(());
    }
    // Only the holder can install session policies. Never report a healthy PID fallback.
    if agentsight_enforcer::session_control::deployment_enabled()
        .map_err(|error| anyhow::anyhow!(error.message))?
    {
        anyhow::bail!("AGENTSIGHT_SESSION_ENABLED requires an AGENTSIGHT_CGROUP_CONFIG holder");
    }
    run(socket_path)
}

/// Installs a stderr logger so the daemon's lifecycle is visible in the
/// systemd journal. journald already timestamps each line, so the format
/// carries only level, target, and message. Defaults to `info`;
/// `RUST_LOG` overrides.
fn init_logging() {
    let mut builder = env_filter::Builder::new();
    match std::env::var("RUST_LOG") {
        Ok(spec) => {
            if let Err(error) = builder.try_parse(&spec) {
                eprintln!("agentsight-enforcer: invalid RUST_LOG={spec:?}: {error}");
                builder.filter_level(log::LevelFilter::Info);
            }
        }
        Err(_) => {
            builder.filter_level(log::LevelFilter::Info);
        }
    }
    let filter = builder.build();
    log::set_max_level(filter.filter());
    if let Err(error) = log::set_boxed_logger(Box::new(StderrLogger { filter })) {
        eprintln!("agentsight-enforcer: failed to install logger: {error}");
    }
}

struct StderrLogger {
    filter: env_filter::Filter,
}

impl log::Log for StderrLogger {
    fn enabled(&self, metadata: &log::Metadata) -> bool {
        self.filter.enabled(metadata)
    }

    fn log(&self, record: &log::Record) {
        // `matches` (not just `enabled`) so a `RUST_LOG=level/regex` message
        // filter is honored.
        if self.filter.matches(record) {
            eprintln!(
                "[{:5} {}] {}",
                record.level(),
                record.target(),
                record.args()
            );
        }
    }

    fn flush(&self) {}
}

fn termination_flag() -> anyhow::Result<Arc<AtomicBool>> {
    let stop = Arc::new(AtomicBool::new(false));
    let signal_stop = Arc::clone(&stop);
    ctrlc::set_handler(move || signal_stop.store(true, Ordering::Release))?;
    Ok(stop)
}

#[cfg(feature = "actplane")]
fn run(socket_path: String) -> anyhow::Result<()> {
    let stop = termination_flag()?;
    let backend = Arc::new(ActPlaneBackend::open()?);
    let health = backend.health()?;
    let profile = std::env::var("ACTPLANE_PINNED_PROFILE").ok();
    if let Some(message) =
        file_guard_startup_warning(profile.as_deref(), health.capabilities.file_delete_guard)
    {
        log::warn!("{message}");
    }
    serve_backend(&socket_path, backend, stop.as_ref())?;
    log::info!("agentsight-enforcer stopped");
    Ok(())
}

#[cfg(any(feature = "actplane", test))]
fn file_guard_startup_warning(profile: Option<&str>, available: bool) -> Option<String> {
    if available {
        return None;
    }
    // ready 只表示引擎可接收请求，不能据此承诺防误删能力；不改变 health 门控。
    Some(format!(
        "file_delete_guard=false (requested ACTPLANE_PINNED_PROFILE={}): \
         file deletion protection requires the agent-file-guard profile and active BPF-LSM. \
         Changing from credential-exfiltration disables credential-to-network blocking; \
         schedule pinned-engine reprovisioning before switching. \
         See the AgentSight deployment guide for prerequisites and activation steps",
        profile.unwrap_or("full")
    ))
}

#[cfg(all(feature = "mock-backend", not(feature = "actplane")))]
fn run(socket_path: String) -> anyhow::Result<()> {
    log::warn!("agentsight-enforcer is using the mock backend; kernel operations are not enforced");
    let stop = termination_flag()?;
    serve_backend(&socket_path, Arc::new(MockBackend::new()), stop.as_ref())?;
    log::info!("agentsight-enforcer stopped");
    Ok(())
}

fn serve_backend<B: EnforcementBackend>(
    socket: &str,
    backend: Arc<B>,
    stop: &AtomicBool,
) -> anyhow::Result<()> {
    #[cfg(feature = "cgroup-file-guard")]
    if let Some(value) = std::env::var_os(agentsight_enforcer::cgroup_runtime::holder::WORKER_ENV) {
        use agentsight_enforcer::cgroup_runtime::{CgroupBackend, CgroupRelay, holder};
        anyhow::ensure!(
            value == "1" && std::env::var_os("AGENTSIGHT_CGROUP_CONFIG").is_none(),
            "invalid internal worker mode"
        );
        let uid = std::env::var(holder::TRUSTED_UID_ENV)?.parse::<u32>()?;
        let relay = CgroupRelay::from_parent()?;
        let service =
            EnforcerService::bind(socket, Arc::new(CgroupBackend::new(backend, relay)), None)?
                .with_trusted_uid(uid);
        log::info!("enforcer worker listening on {socket}; Sight parent owns cgroup execution");
        service.serve_until(stop)?;
        return Ok(());
    }
    if let Some(path) = std::env::var_os("AGENTSIGHT_CGROUP_CONFIG") {
        anyhow::bail!(
            "AGENTSIGHT_CGROUP_CONFIG={path:?} requires the cgroup-file-guard holder entry; no fallback execution is permitted"
        );
    }
    let service = EnforcerService::bind(socket, backend, None)?;
    log::info!("agentsight-enforcer listening on {socket}");
    service.serve_until(stop)?;
    Ok(())
}

#[cfg(not(any(feature = "mock-backend", feature = "actplane")))]
compile_error!("agentsight-enforcer requires the mock-backend or actplane feature");

#[cfg(test)]
mod tests {
    use super::*;
    use log::Log as _;

    #[test]
    fn unavailable_file_guard_reports_profile_and_activation_requirements() {
        let message = file_guard_startup_warning(Some("credential-exfiltration"), false)
            .expect("missing capability must be visible");
        assert!(message.contains("file_delete_guard=false"));
        assert!(message.contains("ACTPLANE_PINNED_PROFILE=credential-exfiltration"));
        assert!(message.contains("agent-file-guard"));
        assert!(message.contains("active BPF-LSM"));
        assert!(!message.contains("initial PID namespace"));
        assert!(message.contains("disables credential-to-network blocking"));
        assert!(message.contains("pinned-engine reprovisioning"));
    }

    #[test]
    fn available_file_guard_does_not_emit_activation_warning() {
        assert!(file_guard_startup_warning(Some("agent-file-guard"), true).is_none());
    }

    #[test]
    fn missing_profile_variable_reports_the_full_default() {
        let message = file_guard_startup_warning(None, false).expect("missing capability");
        assert!(message.contains("ACTPLANE_PINNED_PROFILE=full"));
    }

    #[test]
    fn stderr_logger_delegates_enabled_to_filter() {
        let filter = env_filter::Builder::new()
            .filter_level(log::LevelFilter::Info)
            .build();
        let logger = StderrLogger { filter };
        // The log! fast path checks max_level and calls log() directly, so
        // enabled()/flush() are only reachable via explicit calls; pin the
        // delegation contract here.
        let info = log::Metadata::builder()
            .level(log::Level::Info)
            .target("enforcer")
            .build();
        assert!(logger.enabled(&info));
        let debug = log::Metadata::builder()
            .level(log::Level::Debug)
            .target("enforcer")
            .build();
        assert!(!logger.enabled(&debug));
        logger.flush();
    }
}
