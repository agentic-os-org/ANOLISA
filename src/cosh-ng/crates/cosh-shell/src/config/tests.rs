use std::path::PathBuf;

use crate::types::CoshApprovalMode;

use super::hook_feedback::{
    hook_feedback_store_path_in_dir, read_hook_feedback_from_store_path,
    write_hook_feedback_entries_to_store_path, write_hook_feedback_to_store_path,
};
use super::language::{language_setting_from_config_content, write_language_config_to_path};
use super::load::{
    config_read_file_path_for_home, copilot_shell_cosh_dir_at, load_config_file_into,
    parse_recommendations_environment_override,
};
use super::parse::{parse_simple_config, parse_toml_config};
use super::trust::{
    add_consented_project_hook_to_store_path, load_project_trust_store,
    project_trust_store_path_in_dir, read_consented_project_hooks_from_store_path,
    remove_consented_project_hook_from_store_path, write_consented_project_hooks_to_store_path,
};
use super::{
    parse_language_setting, ConsentedProjectHook, CoshConfig, HealthServiceExpectedState,
    HookFeedbackPreference, LanguageSetting,
};

fn temp_config_path(label: &str) -> PathBuf {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("clock")
        .as_nanos();
    std::env::temp_dir()
        .join(format!(
            "cosh-shell-config-{label}-{}-{nanos}",
            std::process::id()
        ))
        .join(".copilot-shell/config.toml")
}

fn temp_home_path(label: &str) -> PathBuf {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("clock")
        .as_nanos();
    std::env::temp_dir().join(format!(
        "cosh-shell-home-{label}-{}-{nanos}",
        std::process::id()
    ))
}

#[test]
fn default_config_values() {
    let cfg = CoshConfig::default();
    assert_eq!(cfg.shell_default, "auto");
    assert_eq!(cfg.shell_integration, "enhanced");
    assert!(cfg.login_identity, "R2 default is on (flip-on gate passed)");
    assert_eq!(cfg.analysis_mode, "smart");
    assert_eq!(cfg.approval_mode, CoshApprovalMode::Auto);
    assert_eq!(cfg.adapter_default, "cosh-core");
    assert_eq!(cfg.language, "auto");
    assert!(cfg.startup_banner);
    assert!(!cfg.startup_hooks);
    assert!(!cfg.debug);
    assert!(cfg.ai_enabled);
    assert!(cfg.health.enabled);
    assert_eq!(cfg.health.role, None);
    assert!(!cfg.health.memory_sensitive);
    assert_eq!(cfg.health.critical_mounts, vec!["/"]);
    assert!(!cfg.health.verbose);
    assert!(cfg.health.services.is_empty());
    assert!(cfg.trusted_project_roots.is_empty());
    assert!(cfg.readonly.disabled.is_empty());
    assert!(cfg.readonly.overrides.is_empty());
    assert!(cfg.recommendations.enabled);
    assert!(!cfg.recommendations.bash_history);
}

#[test]
fn recommendation_environment_override_is_separate_from_config_default() {
    assert_eq!(
        parse_recommendations_environment_override(Some("1")),
        Some(true)
    );
    assert_eq!(
        parse_recommendations_environment_override(Some("0")),
        Some(false)
    );
    assert_eq!(
        parse_recommendations_environment_override(Some("invalid")),
        None
    );
    assert_eq!(parse_recommendations_environment_override(None), None);
}

#[test]
fn parse_recommendation_config() {
    let mut cfg = CoshConfig::default();
    parse_toml_config(
        r#"
[shell.recommendations]
enabled = false
bash_history = true
"#,
        &mut cfg,
    );

    assert!(!cfg.recommendations.enabled);
    assert!(cfg.recommendations.bash_history);
}

#[test]
fn top_level_recommendations_table_does_not_extend_shared_config_schema() {
    let mut cfg = CoshConfig::default();
    parse_toml_config(
        "[recommendations]\nenabled = false\nbash_history = true\n",
        &mut cfg,
    );

    assert!(cfg.recommendations.enabled);
    assert!(!cfg.recommendations.bash_history);
}

/// `[logging].level` is the authoritative log-level key shared with
/// cosh-core; coverage for the shell side lives in
/// tests/config_logging_level.rs via the public load_config() path,
/// keeping the lib/bin overlap ceiling unchanged.

#[test]
fn config_read_path_prefers_shared_copilot_shell_config() {
    let home = temp_home_path("shared-config-wins");
    let shared = home.join(".copilot-shell/config.toml");
    let legacy = home.join(".config/cosh/config.toml");
    std::fs::create_dir_all(shared.parent().unwrap()).expect("shared dir");
    std::fs::create_dir_all(legacy.parent().unwrap()).expect("legacy dir");
    std::fs::write(&shared, "[ui]\nlanguage = \"en-US\"\n").expect("shared config");
    std::fs::write(&legacy, "[ui]\nlanguage = \"zh-CN\"\n").expect("legacy config");

    assert_eq!(config_read_file_path_for_home(&home), shared);

    let _ = std::fs::remove_dir_all(&home);
}

#[test]
fn config_read_path_ignores_legacy_cosh_config() {
    let home = temp_home_path("legacy-config-ignored");
    let legacy = home.join(".config/cosh/config.toml");
    std::fs::create_dir_all(legacy.parent().unwrap()).expect("legacy dir");
    std::fs::write(&legacy, "[ui]\nlanguage = \"zh-CN\"\n").expect("legacy config");

    assert_eq!(
        config_read_file_path_for_home(&home),
        home.join(".copilot-shell/config.toml")
    );

    let _ = std::fs::remove_dir_all(&home);
}

#[test]
fn copilot_shell_cosh_dir_follows_cosh_home_and_falls_back_to_home() {
    let home = PathBuf::from("/tmp/cosh-shell-home");
    assert_eq!(
        copilot_shell_cosh_dir_at(
            Some(std::ffi::OsStr::new("/tmp/cosh-home")),
            Some(home.clone())
        ),
        Some(PathBuf::from("/tmp/cosh-home/cosh"))
    );
    assert_eq!(
        copilot_shell_cosh_dir_at(Some(std::ffi::OsStr::new("")), Some(home.clone())),
        Some(home.join(".copilot-shell/cosh"))
    );
    assert_eq!(
        copilot_shell_cosh_dir_at(None, Some(home.clone())),
        Some(home.join(".copilot-shell/cosh"))
    );
    assert_eq!(copilot_shell_cosh_dir_at(None, None), None);
}

#[test]
fn cosh_state_paths_use_copilot_shell_cosh_dir() {
    let home = temp_home_path("cosh-state-paths");
    let cosh_dir = home.join(".copilot-shell/cosh");

    assert_eq!(
        project_trust_store_path_in_dir(&cosh_dir),
        home.join(".copilot-shell/cosh/trusted-project-hooks")
    );
    assert_eq!(
        hook_feedback_store_path_in_dir(&cosh_dir),
        home.join(".copilot-shell/cosh/hook-feedback")
    );
}

#[test]
fn parse_language_setting_accepts_canonical_values_and_aliases() {
    assert_eq!(
        parse_language_setting("auto").map(LanguageSetting::as_config_value),
        Some("auto")
    );
    assert_eq!(
        parse_language_setting("en_US").map(LanguageSetting::as_config_value),
        Some("en-US")
    );
    assert_eq!(
        parse_language_setting("zh-Hans").map(LanguageSetting::as_config_value),
        Some("zh-CN")
    );
    assert_eq!(parse_language_setting("fr-FR"), None);
}

#[test]
fn language_setting_from_config_content_tracks_explicit_auto() {
    let content = r#"
[ui]
language = "auto"
"#;
    assert_eq!(
        language_setting_from_config_content(content).as_deref(),
        Some("auto")
    );
}

#[test]
fn language_setting_from_config_content_reads_simple_value() {
    let content = "ui.language = en-US\n";
    assert_eq!(
        language_setting_from_config_content(content).as_deref(),
        Some("en-US")
    );
}

#[test]
fn language_setting_from_config_content_ignores_invalid_language() {
    let content = r#"
[ui]
language = "fr-FR"
"#;
    assert_eq!(language_setting_from_config_content(content), None);
}

#[test]
fn parse_simple_key_value() {
    let content = r#"
shell.default = "zsh"
shell.integration = enhanced
shell.login_identity = off
shell.analysis_mode = conservative
shell.approval_mode = recommend
shell.adapter_default = "qwen"
ui.language = zh-CN
"#;
    let mut cfg = CoshConfig::default();
    parse_simple_config(content, &mut cfg);
    assert_eq!(cfg.shell_default, "zsh");
    assert_eq!(cfg.shell_integration, "enhanced");
    // #R2: dotted `shell.login_identity` parses the rollback (default is on, so
    // parsing `off` must flip it).
    assert!(
        !cfg.login_identity,
        "shell.login_identity = off must disable R2"
    );
    assert_eq!(cfg.analysis_mode, "conservative");
    assert_eq!(cfg.approval_mode, CoshApprovalMode::Recommend);
    assert_eq!(cfg.adapter_default, "qwen");
    assert_eq!(cfg.language, "zh-CN");

    for value in ["balanced", "strict", "suggest"] {
        let mut simple = CoshConfig::default();
        parse_simple_config(&format!("shell.approval_mode = {value}\n"), &mut simple);
        assert_eq!(simple.approval_mode, CoshApprovalMode::Recommend);

        let mut toml = CoshConfig::default();
        parse_toml_config(
            &format!("[shell]\napproval_mode = \"{value}\"\n"),
            &mut toml,
        );
        assert_eq!(toml.approval_mode, CoshApprovalMode::Recommend);
    }

    let mut config = CoshConfig {
        approval_mode: CoshApprovalMode::Trust,
        ..Default::default()
    };
    parse_simple_config("shell.approval_mode = invalid\n", &mut config);
    assert_eq!(config.approval_mode, CoshApprovalMode::Recommend);
}

#[test]
fn parse_ignores_comments_and_blank_lines() {
    let content = "# this is a comment\n\nshell.default = fish\n";
    let mut cfg = CoshConfig::default();
    parse_simple_config(content, &mut cfg);
    assert_eq!(cfg.shell_default, "fish");
    assert_eq!(cfg.analysis_mode, "smart");
}

// Every key `apply_simple_config_line` recognizes must also count as
// consumable content for the doctor. The dispatch and the consumable check
// share one implementation, so this list only has to pin the keys that
// existed when the check stopped drifting (the doctor used to miss
// `shell.integration` and `shell.login_identity`). Library-only so the
// shared lib/bin test inventory does not grow.
library_tests! {
#[test]
fn simple_config_content_consumable_covers_legacy_keys() {
    use super::parse::simple_config_content_consumable;
    for key in [
        "shell.default",
        "shell.integration",
        "shell.status_symbols",
        "shell.login_identity",
        "shell.analysis_mode",
        "shell.approval_mode",
        "shell.adapter_default",
        "shell.input_wait_timeout_secs",
        "shell.trusted_command",
        "shell.trusted_project_root",
        "ui.language",
        "ui.startup_banner",
        "ui.startup_hooks",
        "ui.debug",
        "ui.log_level",
        "logging.level",
        "health.enabled",
        "health.role",
        "health.memory_sensitive",
        "health.pressure_notices",
        "health.network_capacity_notices",
        "health.fs_event_notices",
        "health.host_event_notices",
        "health.maintenance.enabled",
        "health.maintenance.reason",
        "health.maintenance.until_epoch_seconds",
        "health.verbose",
    ] {
        let content = format!("{key} = value\n");
        assert!(
            simple_config_content_consumable(&content),
            "legacy key {key} must be consumable"
        );
    }
    assert!(simple_config_content_consumable(""));
    assert!(simple_config_content_consumable("# comment\n\n"));
    assert!(!simple_config_content_consumable("unknown.key = value\n"));
    assert!(!simple_config_content_consumable(
        "this = = not valid toml\n"
    ));
    assert!(!simple_config_content_consumable("not a config line\n"));
}
}

#[test]
fn parse_boolean_fields() {
    let content = "ui.startup_banner = false\nui.startup_hooks = true\nui.debug = on\n";
    let mut cfg = CoshConfig::default();
    parse_simple_config(content, &mut cfg);
    assert!(!cfg.startup_banner);
    assert!(cfg.startup_hooks);
    assert!(cfg.debug);
}

// #2161: both config forms must reach `input_wait_timeout_secs`; invalid
// values are treat-as-unset (built-in default), never 0/disabled.
#[test]
fn parse_input_wait_timeout_simple_key() {
    let mut cfg = CoshConfig::default();
    parse_simple_config("shell.input_wait_timeout_secs = 15\n", &mut cfg);
    assert_eq!(cfg.input_wait_timeout_secs, 15);

    let mut cfg = CoshConfig::default();
    parse_simple_config("shell.input_wait_timeout_secs = 0\n", &mut cfg);
    assert_eq!(cfg.input_wait_timeout_secs, 0);

    let mut cfg = CoshConfig::default();
    parse_simple_config("shell.input_wait_timeout_secs = nonsense\n", &mut cfg);
    assert_eq!(cfg.input_wait_timeout_secs, 120);
}

#[test]
fn parse_input_wait_timeout_shell_table() {
    let mut cfg = CoshConfig::default();
    parse_toml_config("[shell]\ninput_wait_timeout_secs = 15\n", &mut cfg);
    assert_eq!(cfg.input_wait_timeout_secs, 15);

    let mut cfg = CoshConfig::default();
    parse_toml_config("[shell]\ninput_wait_timeout_secs = 0\n", &mut cfg);
    assert_eq!(cfg.input_wait_timeout_secs, 0);

    // Negative and non-integer values are treat-as-unset.
    let mut cfg = CoshConfig::default();
    parse_toml_config("[shell]\ninput_wait_timeout_secs = -5\n", &mut cfg);
    assert_eq!(cfg.input_wait_timeout_secs, 120);

    let mut cfg = CoshConfig::default();
    parse_toml_config("[shell]\ninput_wait_timeout_secs = \"soon\"\n", &mut cfg);
    assert_eq!(cfg.input_wait_timeout_secs, 120);
}

#[test]
fn parse_toml_ui_language_and_booleans() {
    let content = r#"
[ui]
language = "en-US"
startup_banner = false
startup_hooks = true
debug = true
"#;
    let mut cfg = CoshConfig::default();
    parse_toml_config(content, &mut cfg);
    assert_eq!(cfg.language, "en-US");
    assert!(!cfg.startup_banner);
    assert!(cfg.startup_hooks);
    assert!(cfg.debug);
}

#[test]
fn parse_toml_adapter_default() {
    let content = r#"
[shell]
adapter_default = "qwen"
login_identity = false
"#;
    let mut cfg = CoshConfig::default();
    parse_toml_config(content, &mut cfg);
    assert_eq!(cfg.adapter_default, "qwen");
    // #R2: the canonical `[shell]` table form must honour the rollback
    // `login_identity = false` (native TOML bool), not only the dotted key.
    assert!(
        !cfg.login_identity,
        "[shell] table login_identity = false must disable R2"
    );
}

#[test]
fn parse_simple_health_flags() {
    let content = r#"
health.enabled = false
health.role = mysql-primary
health.memory_sensitive = true
health.verbose = on
"#;
    let mut cfg = CoshConfig::default();
    parse_simple_config(content, &mut cfg);

    assert!(!cfg.health.enabled);
    assert_eq!(cfg.health.role.as_deref(), Some("mysql-primary"));
    assert!(cfg.health.memory_sensitive);
    assert!(cfg.health.verbose);
    assert_eq!(cfg.health.critical_mounts, vec!["/"]);
    assert!(cfg.health.services.is_empty());
}

#[test]
fn pressure_notices_defaults_off_and_parses_in_both_formats() {
    assert!(!CoshConfig::default().health.pressure_notices);
    let mut cfg = CoshConfig::default();
    parse_simple_config("health.pressure_notices = true\n", &mut cfg);
    assert!(cfg.health.pressure_notices);
    let mut cfg = CoshConfig::default();
    parse_toml_config("[health]\npressure_notices = true\n", &mut cfg);
    assert!(cfg.health.pressure_notices);
    let mut cfg = CoshConfig::default();
    parse_toml_config("[health]\npressure_notices = false\n", &mut cfg);
    assert!(!cfg.health.pressure_notices);
}

#[test]
fn network_capacity_notices_defaults_off_and_parses_in_both_formats() {
    assert!(!CoshConfig::default().health.network_capacity_notices);
    let mut cfg = CoshConfig::default();
    parse_simple_config("health.network_capacity_notices = true\n", &mut cfg);
    assert!(cfg.health.network_capacity_notices);
    let mut cfg = CoshConfig::default();
    parse_toml_config("[health]\nnetwork_capacity_notices = true\n", &mut cfg);
    assert!(cfg.health.network_capacity_notices);
}

library_tests! {
#[test]
fn fs_and_host_event_notices_default_off_and_parse_in_both_formats() {
    assert!(!CoshConfig::default().health.fs_event_notices);
    assert!(!CoshConfig::default().health.host_event_notices);
    let mut cfg = CoshConfig::default();
    parse_simple_config("health.fs_event_notices = true\n", &mut cfg);
    assert!(cfg.health.fs_event_notices);
    let mut cfg = CoshConfig::default();
    parse_toml_config("[health]\nfs_event_notices = true\n", &mut cfg);
    assert!(cfg.health.fs_event_notices);
    let mut cfg = CoshConfig::default();
    parse_simple_config("health.host_event_notices = true\n", &mut cfg);
    assert!(cfg.health.host_event_notices);
    let mut cfg = CoshConfig::default();
    parse_toml_config("[health]\nhost_event_notices = true\n", &mut cfg);
    assert!(cfg.health.host_event_notices);
    let mut cfg = CoshConfig::default();
    parse_toml_config(
        "[health]\nfs_event_notices = false\nhost_event_notices = false\n",
        &mut cfg,
    );
    assert!(!cfg.health.fs_event_notices);
    assert!(!cfg.health.host_event_notices);
}
}

#[test]
fn maintenance_window_parses_and_gates_by_epoch() {
    assert!(!CoshConfig::default().health.maintenance_active(1000));
    let mut cfg = CoshConfig::default();
    parse_toml_config(
        "[health.maintenance]\nenabled = true\nreason = \"drill\"\nuntil_epoch_seconds = 2000\n",
        &mut cfg,
    );
    assert!(cfg.health.maintenance.enabled);
    assert_eq!(cfg.health.maintenance.reason, "drill");
    assert_eq!(cfg.health.maintenance.until_epoch_seconds, Some(2000));
    assert!(cfg.health.maintenance_active(1999));
    assert!(!cfg.health.maintenance_active(2000));
    assert!(!cfg.health.maintenance_active(2001));
    let mut open = CoshConfig::default();
    parse_simple_config(
        "health.maintenance.enabled = true\nhealth.maintenance.reason = planned\n",
        &mut open,
    );
    assert!(open.health.maintenance_active(u64::MAX));
    let mut legacy = CoshConfig::default();
    parse_simple_config(
        "health.maintenance.enabled = true\nhealth.maintenance.until_epoch_seconds = 50\n",
        &mut legacy,
    );
    assert!(legacy.health.maintenance_active(49));
    assert!(!legacy.health.maintenance_active(50));
}

#[test]
fn parse_toml_health_config() {
    let content = r#"
[health]
enabled = true
role = "mysql-primary"
memory_sensitive = true
critical_mounts = ["/", "/data"]
verbose = false

[[health.services]]
name = "mysql"
expected = "active"

[[health.services]]
name = "backup-worker"
expected = "inactive"
"#;
    let mut cfg = CoshConfig::default();
    parse_toml_config(content, &mut cfg);

    assert!(cfg.health.enabled);
    assert_eq!(cfg.health.role.as_deref(), Some("mysql-primary"));
    assert!(cfg.health.memory_sensitive);
    assert_eq!(cfg.health.critical_mounts, vec!["/", "/data"]);
    assert!(!cfg.health.verbose);
    assert_eq!(cfg.health.services.len(), 2);
    assert_eq!(cfg.health.services[0].name, "mysql");
    assert_eq!(
        cfg.health.services[0].expected,
        HealthServiceExpectedState::Active
    );
    assert_eq!(cfg.health.services[1].name, "backup-worker");
    assert_eq!(
        cfg.health.services[1].expected,
        HealthServiceExpectedState::Inactive
    );
}

#[test]
fn parse_toml_health_services_ignore_invalid_entries() {
    let content = r#"
[health]
critical_mounts = []

[[health.services]]
name = ""
expected = "active"

[[health.services]]
name = "redis"
expected = "unexpected"
"#;
    let mut cfg = CoshConfig::default();
    parse_toml_config(content, &mut cfg);

    assert_eq!(cfg.health.critical_mounts, vec!["/"]);
    assert_eq!(cfg.health.services.len(), 1);
    assert_eq!(cfg.health.services[0].name, "redis");
    assert_eq!(
        cfg.health.services[0].expected,
        HealthServiceExpectedState::Active
    );
}

#[test]
fn write_language_config_creates_minimal_toml_and_reload_reads_it() {
    let path = temp_config_path("create-language");
    let _ = std::fs::remove_file(&path);
    let _ = std::fs::remove_dir_all(path.parent().unwrap());

    write_language_config_to_path(&path, "zh-CN").expect("write language");

    let content = std::fs::read_to_string(&path).expect("read config");
    assert!(content.contains("[ui]"), "{content}");
    assert!(content.contains("language = \"zh-CN\""), "{content}");
    let mut cfg = CoshConfig::default();
    load_config_file_into(&path, &mut cfg);
    assert_eq!(cfg.language, "zh-CN");

    let _ = std::fs::remove_dir_all(path.parent().unwrap().parent().unwrap());
}

#[test]
fn write_language_config_updates_toml_and_preserves_unrelated_values() {
    let path = temp_config_path("update-language");
    std::fs::create_dir_all(path.parent().unwrap()).expect("create config dir");
    std::fs::write(
        &path,
        r#"
[shell]
adapter_default = "qwen"

[ui]
startup_banner = false
language = "auto"
"#,
    )
    .expect("write existing config");

    write_language_config_to_path(&path, "en").expect("update language");

    let content = std::fs::read_to_string(&path).expect("read config");
    assert!(content.contains("[shell]"), "{content}");
    assert!(content.contains("adapter_default = \"qwen\""), "{content}");
    assert!(content.contains("startup_banner = false"), "{content}");
    assert!(content.contains("language = \"en-US\""), "{content}");
    let mut cfg = CoshConfig::default();
    load_config_file_into(&path, &mut cfg);
    assert_eq!(cfg.language, "en-US");

    let _ = std::fs::remove_dir_all(path.parent().unwrap().parent().unwrap());
}

library_tests! {
#[test]
fn write_language_config_preserves_open_reader_snapshot() {
    use std::io::Read;

    let dir = tempfile::tempdir().expect("config directory");
    let path = dir.path().join("config.toml");
    let original = "[ai]\nactive_provider = \"keep\"\n\n[ui]\nlanguage = \"auto\"\n";
    std::fs::write(&path, original).expect("seed config");
    let mut reader = std::fs::File::open(&path).expect("open current config");

    write_language_config_to_path(&path, "zh-CN").expect("save language");

    let mut snapshot = String::new();
    reader.read_to_string(&mut snapshot).expect("read snapshot");
    assert_eq!(snapshot, original);
    let current = std::fs::read_to_string(&path).expect("read current config");
    let current: toml::Value = current.parse().expect("valid TOML");
    assert_eq!(current["ai"]["active_provider"].as_str(), Some("keep"));
    assert_eq!(current["ui"]["language"].as_str(), Some("zh-CN"));
}

#[test]
fn write_language_config_concurrently_keeps_provider_values() {
    use std::sync::Barrier;

    let dir = tempfile::tempdir().expect("config directory");
    let path = dir.path().join("config.toml");
    let original = "[ai]\nactive_provider = \"keep\"\n[ai.providers.keep]\nmodel = \"marker\"\n[ui]\nlanguage = \"en-US\"\n";
    std::fs::write(&path, original).expect("seed config");
    let expected: toml::Value = original.parse().expect("valid seed");
    let start = Barrier::new(3);

    std::thread::scope(|scope| {
        for language in ["auto", "zh-CN"] {
            let (path, start) = (&path, &start);
            scope.spawn(move || {
                start.wait();
                for _ in 0..32 {
                    write_language_config_to_path(path, language).expect("save language");
                }
            });
        }
        start.wait();
        for _ in 0..128 {
            let content = std::fs::read_to_string(&path).expect("read current config");
            let current: toml::Value = content.parse().expect("valid TOML");
            assert_eq!(current.get("ai"), expected.get("ai"));
        }
    });

    let content = std::fs::read_to_string(&path).expect("read final config");
    let current: toml::Value = content.parse().expect("valid final TOML");
    assert_eq!(current.get("ai"), expected.get("ai"));
    assert!(matches!(
        current["ui"]["language"].as_str(),
        Some("auto" | "zh-CN")
    ));
}

#[test]
fn write_language_config_refuses_to_save_without_shared_lock() {
    let dir = tempfile::tempdir().expect("config directory");
    let path = dir.path().join("config.toml");
    let original = "[ai]\nactive_provider = \"keep\"\n";
    std::fs::write(&path, original).expect("seed config");
    std::fs::create_dir(dir.path().join(".config.toml.lock")).expect("unavailable lock");

    let error = write_language_config_to_path(&path, "auto").expect_err("require the config lock");
    assert!(error.contains("config lock"), "{error}");
    assert_eq!(
        std::fs::read_to_string(path).expect("read config"),
        original
    );
}

#[test]
fn write_language_config_initializes_a_missing_symlink_target() {
    let dir = tempfile::tempdir().expect("config directory");
    let path = dir.path().join("config.toml");
    let target = dir.path().join("dotfiles.toml");
    std::os::unix::fs::symlink("dotfiles.toml", &path).expect("link config");

    write_language_config_to_path(&path, "en-US").expect("save via symlink");

    assert!(path.is_symlink());
    let content = std::fs::read_to_string(target).expect("read target");
    let config: toml::Value = content.parse().expect("valid TOML");
    assert_eq!(config["ui"]["language"].as_str(), Some("en-US"));
}

#[test]
fn write_language_config_rejects_a_symlink_with_directory_syntax() {
    for destination in ["settings.toml/", "settings.toml/."] {
        let dir = tempfile::tempdir().expect("config directory");
        let path = dir.path().join("config.toml");
        let target = dir.path().join("settings.toml");
        let original = "[ui]\nlanguage = \"auto\"\n";
        std::fs::write(&target, original).expect("seed config");
        std::os::unix::fs::symlink(destination, &path).expect("link config");

        assert!(write_language_config_to_path(&path, "en-US").is_err(), "{destination}");
        assert_eq!(std::fs::read_to_string(&target).expect("read target"), original);
    }
}

#[test]
fn write_language_config_reads_the_latest_snapshot_through_a_symlink() {
    use nix::fcntl::{Flock, FlockArg};
    use std::sync::mpsc::{channel, RecvTimeoutError};
    use std::time::Duration;

    let dir = tempfile::tempdir().expect("config directory");
    let intermediate_dir = tempfile::tempdir().expect("intermediate directory");
    let alias_dir = tempfile::tempdir().expect("alias directory");
    let target = dir.path().join("config.toml");
    let intermediate = intermediate_dir.path().join("config.toml");
    let alias = alias_dir.path().join("config.toml");
    std::os::unix::fs::symlink(&target, &intermediate).expect("link config");
    std::os::unix::fs::symlink(&intermediate, &alias).expect("link alias");

    for (lock_dir, language) in [(dir.path(), "en-US"), (intermediate_dir.path(), "zh-CN")] {
        std::fs::write(&target, "[ai]\nactive_provider = \"old\"\n").expect("seed config");
        let lock = std::fs::File::create(lock_dir.join(".config.toml.lock")).expect("open lock");
        let lock = Flock::lock(lock, FlockArg::LockExclusive).expect("hold config lock");
        let (started, starting) = channel();
        let (finished, finishing) = channel();

        std::thread::scope(|scope| {
            let alias = &alias;
            scope.spawn(move || {
                started.send(()).expect("signal start");
                let result = write_language_config_to_path(alias, language);
                finished.send(result).expect("signal result");
            });
            starting.recv().expect("writer started");
            let early = finishing.recv_timeout(Duration::from_millis(250));
            std::fs::write(&target, "[ai]\nactive_provider = \"new\"\n").expect("update provider");
            drop(lock);
            assert_eq!(
                early,
                Err(RecvTimeoutError::Timeout),
                "save must wait for {}",
                lock_dir.display()
            );
            finishing
                .recv()
                .expect("writer ended")
                .expect("save language");
        });

        let content = std::fs::read_to_string(&target).expect("read target");
        let config: toml::Value = content.parse().expect("valid TOML");
        assert_eq!(config["ai"]["active_provider"].as_str(), Some("new"));
        assert_eq!(config["ui"]["language"].as_str(), Some(language));
    }
}
}

#[test]
fn write_language_config_persists_auto_literal() {
    let path = temp_config_path("auto-language");
    let _ = std::fs::remove_file(&path);
    let _ = std::fs::remove_dir_all(path.parent().unwrap());

    write_language_config_to_path(&path, "auto").expect("write auto language");

    let content = std::fs::read_to_string(&path).expect("read config");
    assert!(content.contains("language = \"auto\""), "{content}");
    let mut cfg = CoshConfig::default();
    load_config_file_into(&path, &mut cfg);
    assert_eq!(cfg.language, "auto");

    let _ = std::fs::remove_dir_all(path.parent().unwrap().parent().unwrap());
}

#[test]
fn write_language_config_refuses_invalid_or_simple_config() {
    let path = temp_config_path("invalid-language");
    std::fs::create_dir_all(path.parent().unwrap()).expect("create config dir");
    std::fs::write(&path, "ui.language = zh-CN\n").expect("write simple config");

    let err = write_language_config_to_path(&path, "zh-CN").expect_err("reject invalid TOML");
    assert!(err.contains("edit ui.language manually"), "{err}");
    let content = std::fs::read_to_string(&path).expect("read config");
    assert_eq!(content, "ui.language = zh-CN\n");
    let err = write_language_config_to_path(&path, "fr-FR").expect_err("reject language");
    assert!(err.contains("supported: auto, en-US, zh-CN"), "{err}");

    let _ = std::fs::remove_dir_all(path.parent().unwrap().parent().unwrap());
}

#[test]
fn parse_unknown_keys_ignored() {
    let content = "unknown.key = value\nshell.default = dash\n";
    let mut cfg = CoshConfig::default();
    parse_simple_config(content, &mut cfg);
    assert_eq!(cfg.shell_default, "dash");
}

#[test]
fn parse_trusted_commands_accumulates() {
    let content = r#"
shell.trusted_command = "npm test"
shell.trusted_command = "make"
shell.trusted_command = "cargo build"
"#;
    let mut cfg = CoshConfig::default();
    parse_simple_config(content, &mut cfg);
    assert_eq!(cfg.trusted_commands.len(), 3);
    assert_eq!(cfg.trusted_commands[0], "npm test");
    assert_eq!(cfg.trusted_commands[1], "make");
    assert_eq!(cfg.trusted_commands[2], "cargo build");
}

#[test]
fn parse_trusted_command_ignores_empty() {
    let content = "shell.trusted_command = \"\"\nshell.trusted_command = \"git status\"\n";
    let mut cfg = CoshConfig::default();
    parse_simple_config(content, &mut cfg);
    assert_eq!(cfg.trusted_commands.len(), 1);
    assert_eq!(cfg.trusted_commands[0], "git status");
}

#[test]
fn parse_trusted_project_roots_accumulates() {
    let content = r#"
shell.trusted_project_root = "/work/app"
shell.trusted_project_root = "/work/lib"
shell.trusted_project_root = ""
"#;
    let mut cfg = CoshConfig::default();
    parse_simple_config(content, &mut cfg);
    assert_eq!(cfg.trusted_project_roots.len(), 2);
    assert_eq!(cfg.trusted_project_roots[0], PathBuf::from("/work/app"));
    assert_eq!(cfg.trusted_project_roots[1], PathBuf::from("/work/lib"));
}

#[test]
fn parse_toml_trusted_project_roots() {
    let content = r#"
[shell]
trusted_project_roots = ["/work/app", "/work/lib"]
"#;
    let mut cfg = CoshConfig::default();
    parse_toml_config(content, &mut cfg);
    assert_eq!(cfg.trusted_project_roots.len(), 2);
    assert_eq!(cfg.trusted_project_roots[0], PathBuf::from("/work/app"));
    assert_eq!(cfg.trusted_project_roots[1], PathBuf::from("/work/lib"));
    assert!(cfg.readonly.errors.is_empty(), "{:?}", cfg.readonly.errors);
}

#[test]
fn project_trust_store_adds_dedupes_and_removes_canonical_roots() {
    let root = std::env::temp_dir().join("cosh-shell-trust-store-project");
    let nested = root.join("nested");
    let other = std::env::temp_dir().join("cosh-shell-trust-store-other");
    let store =
        std::env::temp_dir().join(format!("cosh-shell-trust-store-{}.txt", std::process::id()));
    let _ = std::fs::remove_dir_all(&root);
    let _ = std::fs::remove_dir_all(&other);
    let _ = std::fs::remove_file(&store);
    std::fs::create_dir_all(&nested).expect("create nested");
    std::fs::create_dir_all(&other).expect("create other");

    add_consented_project_hook_to_store_path(&store, &root, None).expect("trust root");
    add_consented_project_hook_to_store_path(&store, &nested.join(".."), None)
        .expect("dedupe root");
    add_consented_project_hook_to_store_path(&store, &other, None).expect("trust other");

    let roots = store_roots(&store);
    assert_eq!(roots.len(), 2, "{roots:?}");
    assert!(roots.contains(&root.canonicalize().expect("canonical root")));
    assert!(roots.contains(&other.canonicalize().expect("canonical other")));

    remove_consented_project_hook_from_store_path(&store, &nested.join(".."))
        .expect("untrust root");
    let roots = store_roots(&store);
    assert_eq!(roots, vec![other.canonicalize().expect("canonical other")]);

    let _ = std::fs::remove_dir_all(&root);
    let _ = std::fs::remove_dir_all(&other);
    let _ = std::fs::remove_file(&store);

    assert_corrupted_project_trust_store_is_reported();
    #[cfg(unix)]
    assert_trust_store_atomic_write_preserves_permissions();
}

#[test]
fn load_project_trust_store_records_consented_hooks_not_policy_roots() {
    let store = std::env::temp_dir().join(format!(
        "cosh-shell-trust-store-load-{}.txt",
        std::process::id()
    ));
    let _ = std::fs::remove_file(&store);
    std::fs::write(&store, "# comment\n/work/app\n\n/work/lib\n").expect("write store");

    let mut cfg = CoshConfig::default();
    load_project_trust_store(&mut cfg, &store).expect("load store");

    assert_eq!(cfg.consented_project_hooks.len(), 2);
    assert_eq!(
        cfg.consented_project_hooks[0].root,
        PathBuf::from("/work/app")
    );
    assert_eq!(
        cfg.consented_project_hooks[1].root,
        PathBuf::from("/work/lib")
    );
    assert_eq!(cfg.consented_project_hooks[0].digest, None);
    // Legacy path-only entries must not silently become trusted content.
    assert!(cfg.trusted_project_roots.is_empty());

    let _ = std::fs::remove_file(&store);
}

/// Reads the store and projects it to roots for path-level assertions.
fn store_roots(store: &std::path::Path) -> Vec<PathBuf> {
    read_consented_project_hooks_from_store_path(store)
        .expect("read store")
        .into_iter()
        .map(|entry| entry.root)
        .collect()
}

#[test]
fn clear_project_trust_store_path_keeps_empty_store_file() {
    let store = std::env::temp_dir().join(format!(
        "cosh-shell-trust-store-clear-{}.txt",
        std::process::id()
    ));
    let _ = std::fs::remove_file(&store);
    std::fs::write(&store, "/work/app\n/work/lib\n").expect("write store");

    write_consented_project_hooks_to_store_path(&store, &[]).expect("clear store");

    let roots = store_roots(&store);
    assert!(roots.is_empty(), "{roots:?}");
    let content = std::fs::read_to_string(&store).expect("read store");
    assert!(content.contains("cosh-shell trusted project hook roots"));

    let _ = std::fs::remove_file(&store);
}

fn assert_corrupted_project_trust_store_is_reported() {
    let store = std::env::temp_dir().join(format!(
        "cosh-shell-trust-store-corrupt-{}.txt",
        std::process::id()
    ));
    let _ = std::fs::remove_file(&store);
    std::fs::write(&store, b"/work/app\n\xff\n").expect("write corrupt store");

    let error = read_consented_project_hooks_from_store_path(&store)
        .expect_err("invalid UTF-8 must not become an empty trust set");
    assert!(error.contains("not valid UTF-8"), "{error}");
    let mut cfg = CoshConfig::default();
    assert!(load_project_trust_store(&mut cfg, &store).is_err());
    assert!(cfg.consented_project_hooks.is_empty());

    let _ = std::fs::remove_file(&store);
}

#[cfg(unix)]
fn assert_trust_store_atomic_write_preserves_permissions() {
    use std::os::unix::fs::{symlink, PermissionsExt};

    let dir = std::env::temp_dir().join(format!(
        "cosh-shell-trust-store-atomic-{}",
        std::process::id()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("create temp dir");
    let store = dir.join("trusted-project-hooks");
    std::fs::write(&store, "/work/old\n").expect("seed store");
    std::fs::set_permissions(&store, std::fs::Permissions::from_mode(0o640))
        .expect("set store mode");

    let digest = format!("sha256:{}", "a".repeat(64));
    write_consented_project_hooks_to_store_path(
        &store,
        &[ConsentedProjectHook {
            root: PathBuf::from("/work/new"),
            digest: Some(digest.clone()),
        }],
    )
    .expect("atomic update");

    let mode = std::fs::metadata(&store)
        .expect("stat store")
        .permissions()
        .mode()
        & 0o7777;
    assert_eq!(mode, 0o640);
    let entries = read_consented_project_hooks_from_store_path(&store).expect("read updated store");
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0].root, PathBuf::from("/work/new"));
    assert_eq!(entries[0].digest.as_deref(), Some(digest.as_str()));
    let content = std::fs::read_to_string(&store).expect("read store content");
    assert!(content.contains("# cosh-project-hook-v2 ["), "{content:?}");
    assert!(content.lines().all(|line| line.starts_with('#')));

    let link = dir.join("trusted-project-hooks-link");
    symlink(&store, &link).expect("create symlink");
    let error = write_consented_project_hooks_to_store_path(&link, &[])
        .expect_err("symlink target must not be replaced");
    assert!(error.contains("symbolic link"), "{error}");
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn hook_feedback_store_overwrites_key_and_ignores_invalid_entries() {
    let store = std::env::temp_dir().join(format!(
        "cosh-shell-hook-feedback-store-{}.txt",
        std::process::id()
    ));
    let _ = std::fs::remove_file(&store);
    std::fs::write(
        &store,
        "# comment\nbad-line\nloud\tmemory:bad\nnoisy\tmemory:old\n",
    )
    .expect("write malformed store");

    let mut noisy = HookFeedbackPreference::minimal("memory:pressure:free", "noisy");
    noisy.topic = "memory".to_string();
    noisy.entity_key = "system-memory".to_string();
    noisy.severity = "critical".to_string();
    noisy.command_intent = "free".to_string();
    noisy.recorded_at_ms = 100;
    noisy.window_ms = 600000;
    write_hook_feedback_to_store_path(&store, noisy).expect("write noisy feedback");
    let mut useful = HookFeedbackPreference::minimal("memory:pressure:free", "useful");
    useful.topic = "memory".to_string();
    useful.entity_key = "system-memory".to_string();
    useful.severity = "critical".to_string();
    useful.command_intent = "free".to_string();
    useful.recorded_at_ms = 200;
    useful.window_ms = 600000;
    write_hook_feedback_to_store_path(&store, useful).expect("overwrite feedback");

    let entries = read_hook_feedback_from_store_path(&store);
    assert_eq!(entries.len(), 2, "{entries:?}");
    assert_eq!(entries[0].suppression_key, "memory:old");
    assert_eq!(entries[0].label, "noisy");
    assert_eq!(entries[1].suppression_key, "memory:pressure:free");
    assert_eq!(entries[1].label, "useful");
    assert_eq!(entries[1].topic, "memory");
    assert_eq!(entries[1].entity_key, "system-memory");
    assert_eq!(entries[1].severity, "critical");
    assert_eq!(entries[1].command_intent, "free");
    assert_eq!(entries[1].recorded_at_ms, 200);
    assert_eq!(entries[1].window_ms, 600000);
    let content = std::fs::read_to_string(&store).expect("read feedback store");
    assert!(
        content.contains("format: label<TAB>suppression_key<TAB>key=value"),
        "{content}"
    );
    assert!(content.contains("topic=memory"), "{content}");
    assert!(content.contains("entity=system-memory"), "{content}");
    assert!(content.contains("severity=critical"), "{content}");
    assert!(content.contains("intent=free"), "{content}");
    assert!(content.contains("recorded_at_ms=200"), "{content}");
    assert!(content.contains("window_ms=600000"), "{content}");
    assert!(!content.contains("bad-line"), "{content}");
    assert!(!content.contains("loud\tmemory:bad"), "{content}");

    let _ = std::fs::remove_file(&store);
}

#[test]
fn clear_hook_feedback_store_path_keeps_empty_store_file() {
    let store = std::env::temp_dir().join(format!(
        "cosh-shell-hook-feedback-clear-{}.txt",
        std::process::id()
    ));
    let _ = std::fs::remove_file(&store);
    std::fs::write(&store, "noisy\tmemory:pressure:free\n").expect("write store");

    write_hook_feedback_entries_to_store_path(&store, &[]).expect("clear feedback store");

    let entries = read_hook_feedback_from_store_path(&store);
    assert!(entries.is_empty(), "{entries:?}");
    let content = std::fs::read_to_string(&store).expect("read store");
    assert!(content.contains("cosh-shell hook feedback"));

    let _ = std::fs::remove_file(&store);
}

#[test]
fn parse_toml_readonly_dsl_adds_generic_override_and_disabled_rules() {
    let content = r#"
[shell]
readonly_disabled = ["git branch", "docker inspect"]

[shell.readonly.mytool]
type = "generic"
short_flags = "v"
long_flags = ["--verbose"]
value_flags = [["-n", 10], { flag = "--count", max = 10 }]
deny_flags = ["--write"]
path_mode = "required"
bare_number_max = 5
"#;
    let mut cfg = CoshConfig::default();
    parse_toml_config(content, &mut cfg);

    assert_eq!(cfg.readonly.disabled.len(), 2);
    assert_eq!(cfg.readonly.disabled[0].command, "git");
    assert_eq!(
        cfg.readonly.disabled[0].subcommand.as_deref(),
        Some("branch")
    );
    assert_eq!(cfg.readonly.overrides.len(), 1);
    assert_eq!(cfg.readonly.overrides[0].command, "mytool");
    assert!(cfg.readonly.errors.is_empty(), "{:?}", cfg.readonly.errors);
}

#[test]
fn parse_toml_readonly_dsl_adds_subcommand_override() {
    let content = r#"
[shell.readonly.safegit]
type = "subcommand"
deny_args = ["-c"]

[shell.readonly.safegit.subcommands.status]
type = "generic"
long_flags = ["--short"]
path_mode = "none"
"#;
    let mut cfg = CoshConfig::default();
    parse_toml_config(content, &mut cfg);

    assert_eq!(cfg.readonly.overrides.len(), 1);
    assert!(cfg.readonly.errors.is_empty(), "{:?}", cfg.readonly.errors);
}

#[test]
fn parse_toml_readonly_dsl_records_invalid_rules_fail_closed() {
    let content = r#"
[shell.readonly.bad]
type = "generic"
path_mode = "somewhere"
"#;
    let mut cfg = CoshConfig::default();
    parse_toml_config(content, &mut cfg);

    assert!(cfg.readonly.overrides.is_empty());
    assert_eq!(cfg.readonly.errors.len(), 1);
}

#[test]
fn parse_toml_readonly_dsl_records_parse_error_fail_closed() {
    let content = r#"
[shell]
readonly_disabled = [

[shell.readonly.bad]
type = "bare"
"#;
    let mut cfg = CoshConfig::default();
    parse_toml_config(content, &mut cfg);

    assert!(cfg.readonly.disabled.is_empty());
    assert!(cfg.readonly.overrides.is_empty());
    assert_eq!(cfg.readonly.errors.len(), 1);
}
