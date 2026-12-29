//! CLI subcommand modules for agentsight binary
//!
//! Linux-only subcommands: token, cache, audit, discover, interruption,
//! metrics, skill-metrics, summary, dashboard
//! Cross-platform: serve, trace and check-writes (Unix).

#[cfg(target_os = "linux")]
pub mod audit;
#[cfg(target_os = "linux")]
pub mod aw_audit;
#[cfg(target_os = "linux")]
pub mod cache;
#[cfg(unix)]
pub mod check_writes;
#[cfg(all(feature = "server", target_os = "linux"))]
pub mod dashboard;
#[cfg(target_os = "linux")]
pub mod discover;
#[cfg(target_os = "linux")]
pub mod interruption;
#[cfg(target_os = "linux")]
pub mod metrics;
#[cfg(feature = "server")]
pub mod serve;
#[cfg(target_os = "linux")]
pub mod skill_metrics;
#[cfg(target_os = "linux")]
pub mod summary;
#[cfg(target_os = "linux")]
pub mod token;
#[cfg(any(target_os = "linux", feature = "server"))]
pub mod trace;

/// Print `value` as pretty JSON to stdout, the `--json` output contract shared
/// by the machine-facing subcommands (`discover`, `token`, …).
///
/// The payloads are plain `#[derive(Serialize)]` structs over `String` / `Vec`
/// / integers with no non-string map keys and no custom `Serialize` impls, so
/// `to_string_pretty` is infallible here — we assert that invariant with
/// `expect` rather than carry an unreachable error arm.
#[cfg(target_os = "linux")]
pub fn print_json<T: serde::Serialize>(value: &T) {
    let json =
        serde_json::to_string_pretty(value).expect("agent-facing JSON payload must serialize");
    println!("{json}");
}

/// Default configuration file path (shared by trace / serve / dashboard).
#[cfg(all(feature = "server", target_os = "linux"))]
pub const DEFAULT_CONFIG_PATH: &str = "/etc/agentsight/config.json";

#[cfg(feature = "server")]
fn is_malformed_json_file(path: &std::path::Path) -> bool {
    let Ok(content) = std::fs::read_to_string(path) else {
        return false;
    };
    let normalized = content.strip_prefix('\u{feff}').unwrap_or(&content);
    serde_json::from_str::<serde_json::Value>(normalized).is_err()
}

/// Loads the server configuration for `serve`, failing on semantically invalid
/// JSON configs while preserving the documented malformed-JSON fallback.
///
/// Standalone `serve` loads configuration before initializing the logger, so
/// fallback warnings are written to stderr in addition to `log::warn!` to avoid
/// silently dropping diagnostics.
#[cfg(feature = "server")]
pub fn try_load_server_config(
    config_path: &str,
) -> anyhow::Result<agentsight::config::AgentsightConfig> {
    use agentsight::config::{AgentsightConfig, ensure_default_agents_config};

    let path = std::path::Path::new(config_path);
    let mut config = AgentsightConfig::new().set_config_path(path.to_path_buf());

    if let Err(e) = ensure_default_agents_config(path) {
        eprintln!(
            "Warning: Failed to ensure default config at {config_path:?}: {e}, using defaults"
        );
        log::warn!("Failed to ensure default config at {config_path:?}: {e}, using defaults");
        return Ok(config);
    }

    if let Err(e) = config.load_from_file(path) {
        if is_malformed_json_file(path) {
            eprintln!("Warning: Failed to load config from {config_path:?}: {e}, using defaults");
            log::warn!("Failed to load config from {config_path:?}: {e}, using defaults");
            return Ok(config);
        }
        return Err(e);
    }

    Ok(config)
}

/// Loads the server configuration, falling back to safe defaults.
///
/// Not Linux-only: every function it calls is platform-independent, and the
/// macOS viewer needs the same flags to decide what it may switch on.
#[cfg(feature = "server")]
pub fn load_server_config(config_path: &str) -> agentsight::config::AgentsightConfig {
    match try_load_server_config(config_path) {
        Ok(config) => config,
        Err(e) => {
            eprintln!("Warning: Failed to load config from {config_path:?}: {e}, using defaults");
            log::warn!("Failed to load config from {config_path:?}: {e}, using defaults");
            agentsight::config::AgentsightConfig::new()
                .set_config_path(std::path::PathBuf::from(config_path))
        }
    }
}

/// Parse period string into TimePeriod
#[cfg(target_os = "linux")]
pub fn parse_period(s: &str) -> agentsight::TimePeriod {
    match s {
        "today" => agentsight::TimePeriod::Today,
        "yesterday" => agentsight::TimePeriod::Yesterday,
        "week" => agentsight::TimePeriod::Week,
        "last_week" => agentsight::TimePeriod::LastWeek,
        "month" => agentsight::TimePeriod::Month,
        "last_month" => agentsight::TimePeriod::LastMonth,
        _ => agentsight::TimePeriod::Today,
    }
}

/// Calculate nanosecond timestamp for N hours ago
#[cfg(target_os = "linux")]
pub fn hours_ago_ns(hours: u64) -> u64 {
    // A pre-epoch realtime clock degrades to 0 (the `epoch_nanos` family
    // contract) instead of unwrapping the elapsed-time error.
    let now = agentsight::utils::epoch_nanos(std::time::SystemTime::now());
    // Saturate so an absurd --last (up to u64::MAX) degrades to "everything"
    // (a zero start) instead of overflowing: the nanosecond product leaves u64
    // above ~5.12 million hours, and a debug build aborts on the multiply.
    now.saturating_sub(hours.saturating_mul(3_600_000_000_000))
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::{hours_ago_ns, load_server_config};

    #[test]
    fn load_server_config_retains_the_runtime_path() {
        let dir = std::env::temp_dir().join(format!(
            "agentsight-server-config-path-{}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("config.json");

        let config = load_server_config(path.to_str().unwrap());

        assert_eq!(config.config_path.as_deref(), Some(path.as_path()));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn hours_ago_saturates_for_absurd_hours() {
        // 5_124_096 hours is the first value whose nanosecond product leaves
        // u64; asking for a window wider than the recorded history must clamp
        // to "everything" rather than overflow.
        assert_eq!(hours_ago_ns(5_124_096), 0);
        assert_eq!(hours_ago_ns(u64::MAX), 0);

        // A normal window still starts in the past, and stays ordered.
        assert!(hours_ago_ns(24) > 0);
        assert!(hours_ago_ns(48) < hours_ago_ns(24));
    }
}

#[cfg(all(test, feature = "server"))]
mod server_config_tests {
    use super::try_load_server_config;

    #[test]
    fn try_load_server_config_rejects_semantically_invalid_json_with_setting_name() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.json");
        let content = serde_json::json!({
            "schema_version": agentsight::config::CURRENT_SCHEMA_VERSION,
            "storage": {
                "base_path": dir.path(),
                "max_total_size_mb": 8,
                "primary": { "retention_days": 7 }
            },
            "server": {
                "auth": { "enabled": false }
            }
        });
        std::fs::write(&path, serde_json::to_string_pretty(&content).unwrap()).unwrap();

        let err = try_load_server_config(path.to_str().unwrap()).unwrap_err();
        let msg = format!("{err:#}");
        assert!(
            msg.contains("max_total_size_mb"),
            "expected diagnostic to name max_total_size_mb, got: {msg}"
        );
    }

    #[test]
    fn try_load_server_config_rejects_obsolete_schema_5_key_without_rewriting_file() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.json");
        let original = serde_json::json!({
            "schema_version": 5,
            "storage": {
                "base_path": dir.path(),
                "primary": {
                    "retention_days": 7,
                    "check_interval_inserts": 5
                }
            },
            "server": {
                "auth": { "enabled": false }
            }
        });
        let raw = serde_json::to_string_pretty(&original).unwrap();
        std::fs::write(&path, &raw).unwrap();

        let err = try_load_server_config(path.to_str().unwrap()).unwrap_err();
        let msg = format!("{err:#}");
        assert!(
            msg.contains("check_interval_inserts"),
            "expected diagnostic to name check_interval_inserts, got: {msg}"
        );
        assert_eq!(std::fs::read_to_string(&path).unwrap(), raw);
    }

    #[test]
    fn try_load_server_config_keeps_documented_malformed_json_fallback() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.json");
        let malformed = "{ not valid json";
        std::fs::write(&path, malformed).unwrap();

        let config = try_load_server_config(path.to_str().unwrap()).unwrap();
        assert_eq!(config.config_path.as_deref(), Some(path.as_path()));
        assert_eq!(std::fs::read_to_string(&path).unwrap(), malformed);
    }

    #[test]
    fn try_load_server_config_preserves_valid_retention_and_auth_settings() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.json");
        let content = serde_json::json!({
            "schema_version": agentsight::config::CURRENT_SCHEMA_VERSION,
            "storage": {
                "base_path": dir.path(),
                "max_total_size_mb": 100,
                "primary": { "retention_days": 7 }
            },
            "server": {
                "auth": { "enabled": false }
            }
        });
        std::fs::write(&path, serde_json::to_string_pretty(&content).unwrap()).unwrap();

        let config = try_load_server_config(path.to_str().unwrap()).unwrap();
        assert_eq!(config.storage.primary.retention_days, 7);
        assert!(!config.server_auth.enabled);
        assert_eq!(config.storage.max_total_size_mb, 100);
    }
}
