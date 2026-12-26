use std::fs::OpenOptions;
use std::io::{self, Read};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};

use super::language::apply_language_value;
use super::parse::{parse_ai_env_value, parse_bool_value, parse_simple_config, parse_toml_config};
use super::trust::{load_project_trust_store, project_trust_store_path};
use super::CoshConfig;
use crate::types::CoshApprovalMode;

pub fn load_config() -> CoshConfig {
    let mut config = CoshConfig::default();

    if let Some(path) = config_read_file_path() {
        load_config_file_into(&path, &mut config);
    }
    if let Some(path) = project_trust_store_path() {
        if let Err(error) = load_project_trust_store(&mut config, &path) {
            tracing::error!("load project trust store failed: {error}");
        }
    }

    apply_env_overrides(&mut config);
    config
}

pub(crate) fn load_guidance_config() -> CoshConfig {
    let mut config = guidance_config_at(config_read_file_path().as_deref());
    apply_env_overrides(&mut config);
    config
}

fn guidance_config_at(path: Option<&Path>) -> CoshConfig {
    let mut config = CoshConfig::default();
    if let Some(content) = path.and_then(|path| read_config_text(path).ok()) {
        parse_simple_config(&content, &mut config);
        parse_toml_config(&content, &mut config);
    }
    config
}

#[cfg(test)]
library_tests! {
    mod guidance_tests {
        use super::*;

        #[test]
        fn guidance_config_bounds_reads_without_changing_supported_values() {
            let root = tempfile::tempdir().unwrap();
            let path = root.path().join("config.toml");
            let content = "[logging]\nlevel = 'trace'\n[shell.recommendations]\nenabled = false\n";
            std::fs::write(&path, content).unwrap();
            let config = guidance_config_at(Some(&path));
            assert_eq!(config.log_level, "trace");
            assert!(!config.recommendations.enabled);
            std::fs::write(&path, format!("{content}#{}", "x".repeat(256 * 1024))).unwrap();
            let config = guidance_config_at(Some(&path));
            assert_eq!(config.log_level, "info");
            assert_eq!(config.recommendations.enabled, CoshConfig::default().recommendations.enabled);
            let mut startup_config = CoshConfig::default();
            load_config_file_into(&path, &mut startup_config);
            assert_eq!(startup_config.log_level, "info");
            assert_eq!(
                startup_config.recommendations.enabled,
                CoshConfig::default().recommendations.enabled
            );
            std::fs::remove_file(&path).unwrap();
            nix::unistd::mkfifo(&path, nix::sys::stat::Mode::S_IRUSR | nix::sys::stat::Mode::S_IWUSR).unwrap();
            assert_eq!(guidance_config_at(Some(&path)).log_level, "info");
            let mut startup_config = CoshConfig::default();
            load_config_file_into(&path, &mut startup_config);
            assert_eq!(startup_config.log_level, "info");
            std::fs::remove_file(&path).unwrap();
            std::os::unix::fs::symlink("/dev/zero", &path).unwrap();
            assert_eq!(guidance_config_at(Some(&path)).log_level, "info");
            let mut startup_config = CoshConfig::default();
            load_config_file_into(&path, &mut startup_config);
            assert_eq!(startup_config.log_level, "info");
        }

        #[test]
        fn analysis_mode_env_follows_status_rules() {
            let _guard = crate::diagnostics::test_env::env_guard();
            let previous = std::env::var_os("COSH_SHELL_ANALYSIS_MODE");
            let mut config = CoshConfig {
                analysis_mode: "manual".into(),
                ..CoshConfig::default()
            };
            std::env::set_var("COSH_SHELL_ANALYSIS_MODE", "bogus");
            apply_env_overrides(&mut config);
            let invalid = config.analysis_mode.clone();
            std::env::set_var("COSH_SHELL_ANALYSIS_MODE", " Auto ");
            apply_env_overrides(&mut config);
            match previous {
                Some(value) => std::env::set_var("COSH_SHELL_ANALYSIS_MODE", value),
                None => std::env::remove_var("COSH_SHELL_ANALYSIS_MODE"),
            }
            assert_eq!(invalid, "manual", "an invalid env value must not mask config");
            assert_eq!(config.analysis_mode, "auto");
        }
    }
}

pub(super) fn load_config_file_into(path: &Path, config: &mut CoshConfig) {
    match read_config_text(path) {
        Ok(content) => {
            parse_simple_config(&content, config);
            parse_toml_config(&content, config);
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => {
            tracing::warn!(
                target: "cosh_config",
                path = %path.display(),
                error = ?error,
                "read shell config failed"
            );
        }
    }
}

pub(super) fn read_config_text(path: &Path) -> io::Result<String> {
    const LIMIT: u64 = 256 * 1024;
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(nix::libc::O_NONBLOCK | nix::libc::O_NOFOLLOW | nix::libc::O_CLOEXEC)
        .open(path)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() || metadata.len() > LIMIT {
        return Err(io::Error::from_raw_os_error(nix::libc::EFBIG));
    }
    let mut content = String::new();
    file.take(LIMIT + 1).read_to_string(&mut content)?;
    if content.len() as u64 > LIMIT {
        return Err(io::Error::from_raw_os_error(nix::libc::EFBIG));
    }
    Ok(content)
}

pub(super) fn config_file_path() -> Option<PathBuf> {
    dirs_next_or_home().map(|d| d.join(".copilot-shell/config.toml"))
}

pub(super) fn config_read_file_path() -> Option<PathBuf> {
    config_file_path()
}

#[cfg(test)]
pub(super) fn config_read_file_path_for_home(home: &Path) -> PathBuf {
    home.join(".copilot-shell/config.toml")
}

/// User state root, `<COSH_HOME>/cosh` or `~/.copilot-shell/cosh`. `COSH_HOME`
/// relocates the root the same way `cosh-core::state::states_dir` does, so one
/// state root never shares guide, trust or hook-feedback state with another.
/// An empty value falls back to HOME.
pub(super) fn copilot_shell_cosh_dir() -> Option<PathBuf> {
    copilot_shell_cosh_dir_at(
        std::env::var_os("COSH_HOME").as_deref(),
        dirs_next_or_home(),
    )
}

fn copilot_shell_cosh_dir_at(
    cosh_home: Option<&std::ffi::OsStr>,
    home: Option<PathBuf>,
) -> Option<PathBuf> {
    match cosh_home.filter(|value| !value.is_empty()) {
        Some(value) => Some(PathBuf::from(value).join("cosh")),
        None => home.map(|d| d.join(".copilot-shell/cosh")),
    }
}

pub(super) fn dirs_next_or_home() -> Option<PathBuf> {
    std::env::var("HOME").ok().map(PathBuf::from)
}

fn apply_env_overrides(config: &mut CoshConfig) {
    if let Ok(value) = std::env::var("COSH_SHELL_INTEGRATION") {
        config.shell_integration = value;
    }
    if let Ok(v) = std::env::var("COSH_SHELL_STATUS_SYMBOLS") {
        config.status_symbols = parse_bool_value(&v);
    }
    if let Ok(v) = std::env::var("COSH_SHELL_LOGIN_IDENTITY") {
        config.login_identity = parse_bool_value(&v);
    }
    if let Some(mode) = std::env::var("COSH_SHELL_ANALYSIS_MODE")
        .ok()
        .and_then(|v| super::shell_prefs::parse_analysis_mode(&v))
    {
        config.analysis_mode = mode.to_string();
    }
    if let Ok(v) = std::env::var("COSH_SHELL_APPROVAL_MODE") {
        config.approval_mode = CoshApprovalMode::from_config(&v);
    }
    if let Ok(v) = std::env::var("COSH_SHELL_INPUT_WAIT_TIMEOUT_SECS") {
        if let Ok(secs) = v.trim().parse::<u64>() {
            config.input_wait_timeout_secs = secs;
        }
    }
    if let Ok(v) = std::env::var("COSH_SHELL_DEFAULT_SHELL") {
        config.shell_default = v;
    }
    if let Ok(v) = std::env::var("COSH_SHELL_ADAPTER") {
        config.adapter_default = v;
    } else if let Ok(v) = std::env::var("COSH_SHELL_ADAPTER_DEFAULT") {
        config.adapter_default = v;
    }
    if let Ok(v) = std::env::var("COSH_SHELL_AI") {
        config.ai_enabled = parse_ai_env_value(&v);
    }
    if let Ok(v) = std::env::var("COSH_SHELL_DEBUG") {
        config.debug = parse_bool_value(&v);
    }
    if let Ok(v) = std::env::var("COSH_LOG") {
        config.log_level = v;
    }
    // debug: true → map to "debug" level if log_level was not explicitly set
    if config.debug && config.log_level == "info" {
        config.log_level = "debug".to_string();
    }
    if let Ok(v) = std::env::var("COSH_SHELL_LANG") {
        apply_language_value(config, &v);
    }
    if let Ok(v) = std::env::var("COSH_RECOMMENDATIONS_BASH_HISTORY") {
        config.recommendations.bash_history = parse_bool_value(&v);
    }
}

pub(crate) fn parse_recommendations_environment_override(value: Option<&str>) -> Option<bool> {
    match value?.trim().to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "on" => Some(true),
        "0" | "false" | "no" | "off" => Some(false),
        _ => None,
    }
}
