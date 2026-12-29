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

/// Loads the server configuration, falling back to safe defaults.
///
/// Not Linux-only: every function it calls is platform-independent, and the
/// macOS viewer needs the same flags to decide what it may switch on.
#[cfg(feature = "server")]
pub fn load_server_config(config_path: &str) -> agentsight::config::AgentsightConfig {
    use agentsight::config::{AgentsightConfig, ensure_default_agents_config};

    let path = std::path::Path::new(config_path);
    let mut config = AgentsightConfig::new().set_config_path(path.to_path_buf());

    if let Err(e) = ensure_default_agents_config(path) {
        log::warn!("Failed to ensure default config at {config_path:?}: {e}, using defaults");
        return config;
    }

    if let Err(e) = config.load_from_file(path) {
        log::warn!("Failed to load config from {config_path:?}: {e}, using defaults");
    }

    config
}

/// Strict configuration loader for `agentsight serve`.
///
/// - Missing file: creates the embedded default config and loads it.
/// - Malformed JSON syntax: follows the documented degraded fallback (logs
///   warning, keeps file untouched without `.bak`, uses embedded defaults).
/// - Valid non-object JSON (`[]`, `42`, `"hello"`, ...) or invalid config
///   schema: returns `Configuration error: ... rejected by schema: ...`
///   without modifying the file or creating a backup.
#[cfg(feature = "server")]
pub fn load_server_config_strict(
    config_path: &str,
) -> anyhow::Result<agentsight::config::AgentsightConfig> {
    use agentsight::config::{
        AgentsightConfig, CURRENT_SCHEMA_VERSION, ensure_default_agents_config,
        extract_schema_version_str, strip_leading_bom, validate_config_document_shape,
    };

    let path = std::path::Path::new(config_path);
    let mut config = AgentsightConfig::new().set_config_path(path.to_path_buf());

    if !path.exists() {
        ensure_default_agents_config(path).map_err(|e| {
            anyhow::anyhow!("Configuration error: failed to initialize {config_path:?}: {e}")
        })?;
        config.load_from_file(path).map_err(|e| {
            anyhow::anyhow!("Configuration error: {config_path:?} rejected by schema: {e}")
        })?;
        return Ok(config);
    }

    validate_config_document_shape(path)?;

    let raw = std::fs::read_to_string(path)
        .map_err(|e| anyhow::anyhow!("Configuration error: failed to read {config_path:?}: {e}"))?;
    let normalized = strip_leading_bom(&raw);

    if serde_json::from_str::<serde_json::Value>(normalized).is_err() {
        if let Err(e) = config.load_from_file(path) {
            log::warn!("Failed to load config from {config_path:?}: {e}, using defaults");
        }
        return Ok(config);
    }

    if extract_schema_version_str(normalized) >= Some(CURRENT_SCHEMA_VERSION) {
        config.load_from_json(normalized).map_err(|e| {
            anyhow::anyhow!("Configuration error: {config_path:?} rejected by schema: {e}")
        })?;
        return Ok(config);
    }

    ensure_default_agents_config(path).map_err(|e| {
        anyhow::anyhow!("Configuration error: {config_path:?} rejected by schema: {e}")
    })?;
    config.load_from_file(path).map_err(|e| {
        anyhow::anyhow!("Configuration error: {config_path:?} rejected by schema: {e}")
    })?;
    Ok(config)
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
    use super::{hours_ago_ns, load_server_config, load_server_config_strict};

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
    fn load_server_config_strict_rejects_non_object_and_invalid_schema_without_rewriting() {
        let dir =
            std::env::temp_dir().join(format!("agentsight-strict-config-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();

        for (name, body) in [
            ("array.json", "[]"),
            ("array_str.json", r#"["x"]"#),
            ("number.json", "42"),
            ("string.json", r#""hello""#),
            (
                "bad_storage.json",
                r#"{"schema_version": 7, "storage": {"max_total_size_mb": 8}}"#,
            ),
        ] {
            let path = dir.join(name);
            std::fs::write(&path, body).unwrap();
            let err = load_server_config_strict(path.to_str().unwrap()).unwrap_err();
            let msg = err.to_string();
            assert!(msg.contains("Configuration error"), "{name}: {msg}");
            assert!(msg.contains("rejected by schema"), "{name}: {msg}");
            assert_eq!(std::fs::read_to_string(&path).unwrap(), body);
            let backup_prefix = format!("{name}.bak.");
            let backups = std::fs::read_dir(&dir)
                .unwrap()
                .filter_map(Result::ok)
                .filter(|e| e.file_name().to_string_lossy().starts_with(&backup_prefix))
                .count();
            assert_eq!(backups, 0, "{name} must not create backup");
        }

        // Malformed JSON syntax still degrades to defaults without error.
        let malformed_path = dir.join("malformed.json");
        let malformed = "{ not valid json";
        std::fs::write(&malformed_path, malformed).unwrap();
        let cfg = load_server_config_strict(malformed_path.to_str().unwrap()).unwrap();
        assert_eq!(cfg.config_path.as_deref(), Some(malformed_path.as_path()));
        assert_eq!(std::fs::read_to_string(&malformed_path).unwrap(), malformed);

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
