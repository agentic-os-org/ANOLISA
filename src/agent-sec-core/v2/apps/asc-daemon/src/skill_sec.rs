//! Process-owned `SkillSec` configuration, independent of user HOME.

mod defaults;

use asc_capability_skill_sec::scanner::{ScannerConfig, ScannerRegistry};
use asc_capability_skill_sec::{
    ManagedSkillDir, SkillIdentity, SkillSecConfig, SkillSecError, SkillSecService,
};
use asc_daemon::skillfs::SkillFsConfig;
use serde::Deserialize;
use std::collections::BTreeMap;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::Arc;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Settings {
    #[serde(default = "default_state")]
    state_dir: PathBuf,
    #[serde(default)]
    managed_skill_dirs: Vec<ManagedSkillDir>,
    #[serde(default = "defaults_enabled")]
    enable_default_skill_dirs: bool,
    #[serde(default)]
    scanners: Vec<ScannerConfig>,
    #[serde(default)]
    parsers: BTreeMap<String, String>,
    #[serde(default)]
    skillfs: Option<SkillFsConfig>,
    /// Opt-in ownership isolation. Absent in an installed configuration means disabled, and an
    /// older binary rejects this key at startup instead of silently ignoring the administrator's
    /// isolation requirement.
    #[serde(default)]
    ownership_isolation: bool,
    #[serde(default)]
    external_activation: Option<ExternalActivation>,
    #[serde(default)]
    external_refresh_proposal_socket: Option<PathBuf>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ExternalActivation {
    state_root: PathBuf,
    skill_dirs: Vec<SkillIdentity>,
}

fn default_state() -> PathBuf {
    PathBuf::from("/var/lib/agent-sec/skillsec")
}

fn defaults_enabled() -> bool {
    true
}

type StartedSkillSec = (Arc<SkillSecService>, Option<SkillFsConfig>, Option<PathBuf>);

pub(super) fn start(config: Option<&Path>) -> Result<StartedSkillSec, StartupError> {
    if rustix::process::geteuid().as_raw() != 0 {
        return Err(StartupError::RootRequired);
    }
    let settings = if let Some(path) = config {
        read_settings(path)?
    } else {
        let path = Path::new("/etc/agent-sec/skillsec.json");
        match read_settings(path) {
            Ok(settings) => settings,
            Err(StartupError::Guard(SkillSecError::Io { source: error, .. }))
                if error.kind() == io::ErrorKind::NotFound =>
            {
                Settings {
                    state_dir: default_state(),
                    managed_skill_dirs: Vec::new(),
                    enable_default_skill_dirs: true,
                    scanners: Vec::new(),
                    parsers: BTreeMap::new(),
                    skillfs: None,
                    ownership_isolation: false,
                    external_activation: None,
                    external_refresh_proposal_socket: None,
                }
            }
            Err(error) => return Err(error),
        }
    };
    if settings
        .skillfs
        .as_ref()
        .is_some_and(|s| s.auth_key_file == settings.state_dir.join("signing-key.pk8"))
    {
        return Err(StartupError::UnsafePath);
    }
    asc_capability_skill_sec::config::prepare_private_state(&settings.state_dir)?;
    let default_skill_dirs = if settings.enable_default_skill_dirs {
        defaults::directories(Path::new("/etc/passwd"))?
    } else {
        Vec::new()
    };
    let mut service = SkillSecService::new(
        SkillSecConfig {
            state_dir: settings.state_dir,
            managed_skill_dirs: settings.managed_skill_dirs,
            default_skill_dirs,
            ownership_isolation: settings.ownership_isolation,
        },
        ScannerRegistry::new(settings.scanners, settings.parsers)?,
    )?
    .with_config_path(
        config
            .unwrap_or_else(|| Path::new("/etc/agent-sec/skillsec.json"))
            .to_path_buf(),
    )?;
    if let Some(external) = settings.external_activation {
        // A configured direct source must not accidentally refer to a mounted visible view.
        if settings.skillfs.as_ref().is_some_and(|fs| {
            fs.mounts.iter().any(|mount| {
                [&mount.canonical_root, &mount.live_root]
                    .iter()
                    .any(|root| {
                        external.state_root.starts_with(root)
                            || root.starts_with(&external.state_root)
                            || external.skill_dirs.iter().any(|skill| {
                                skill.path().starts_with(root) || root.starts_with(skill.path())
                            })
                    })
            })
        }) {
            return Err(StartupError::UnsafePath);
        }
        service = service.with_external_activation(&external.state_root, &external.skill_dirs)?;
    }
    if settings
        .external_refresh_proposal_socket
        .as_ref()
        .is_some_and(|path| !path.is_absolute())
    {
        return Err(StartupError::UnsafePath);
    }
    Ok((
        Arc::new(service),
        settings.skillfs,
        settings.external_refresh_proposal_socket,
    ))
}

fn read_settings(path: &Path) -> Result<Settings, StartupError> {
    Ok(serde_json::from_value(
        asc_capability_skill_sec::config::read_system_config(path)?,
    )?)
}

#[derive(Debug, thiserror::Error)]
pub(super) enum StartupError {
    #[error("SkillSec system daemon must run as root")]
    RootRequired,
    #[error("unsafe SkillSec configuration or private state path")]
    UnsafePath,
    #[error(transparent)]
    Io(#[from] io::Error),
    #[error("invalid SkillSec system configuration: {0}")]
    Json(#[from] serde_json::Error),
    #[error(transparent)]
    Guard(#[from] SkillSecError),
}

impl From<asc_action_types::SkillSecInputError> for StartupError {
    fn from(error: asc_action_types::SkillSecInputError) -> Self {
        Self::Guard(error.into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Frozen copy of the pre-isolation configuration schema. A released old binary parses this
    /// shape strictly, so this fixture proves the downgrade refusal instead of inferring it from
    /// the current schema's type checks.
    #[allow(dead_code)]
    #[derive(Deserialize)]
    #[serde(rename_all = "camelCase", deny_unknown_fields)]
    struct PreIsolationSettings {
        #[serde(default = "default_state")]
        state_dir: PathBuf,
        #[serde(default)]
        managed_skill_dirs: Vec<ManagedSkillDir>,
        #[serde(default = "defaults_enabled")]
        enable_default_skill_dirs: bool,
        #[serde(default)]
        scanners: Vec<ScannerConfig>,
        #[serde(default)]
        parsers: BTreeMap<String, String>,
        #[serde(default)]
        skillfs: Option<SkillFsConfig>,
    }

    #[test]
    fn external_activation_is_explicit_strict_and_uses_exact_identities() {
        assert!(
            serde_json::from_str::<Settings>("{}")
                .unwrap()
                .external_activation
                .is_none()
        );
        let configured = r#"{"externalActivation":{"stateRoot":"/state/external","skillDirs":["/srv/plugin/skills/demo"]}}"#;
        let settings = serde_json::from_str::<Settings>(configured).unwrap();
        let external = settings.external_activation.unwrap();
        assert_eq!(external.state_root, Path::new("/state/external"));
        assert_eq!(
            external.skill_dirs[0].path(),
            Path::new("/srv/plugin/skills/demo")
        );
        assert!(serde_json::from_str::<PreIsolationSettings>(configured).is_err());
        assert!(
            serde_json::from_str::<Settings>(
                r#"{"externalActivation":{"stateRoot":"/state","skillDirs":["relative"]}}"#
            )
            .is_err()
        );
        assert!(serde_json::from_str::<Settings>(r#"{"externalActivation":{"stateRoot":"/state","skillDirs":[],"physicalDir":"/untrusted"}}"#).is_err());
    }

    #[test]
    fn ownership_isolation_is_off_by_default_and_explicitly_opt_in() {
        assert!(
            !serde_json::from_str::<Settings>("{}")
                .unwrap()
                .ownership_isolation
        );
        assert!(
            serde_json::from_str::<Settings>(r#"{"ownershipIsolation":true}"#)
                .unwrap()
                .ownership_isolation
        );
        // The current schema is type-strict: a null value is rejected, not read as false.
        assert!(serde_json::from_str::<Settings>(r#"{"ownershipIsolation":null}"#).is_err());
    }

    #[test]
    fn frozen_pre_isolation_schema_accepts_baseline_and_rejects_the_new_key() {
        let baseline = r#"{"stateDir":"/var/lib/agent-sec/skillsec","managedSkillDirs":[],"enableDefaultSkillDirs":true,"scanners":[],"parsers":{},"skillfs":null}"#;
        assert!(serde_json::from_str::<PreIsolationSettings>(baseline).is_ok());
        let isolated = format!(
            "{},{}",
            &baseline[..baseline.len() - 1],
            r#""ownershipIsolation":true}"#
        );
        assert!(serde_json::from_str::<PreIsolationSettings>(isolated.as_str()).is_err());
    }
}
