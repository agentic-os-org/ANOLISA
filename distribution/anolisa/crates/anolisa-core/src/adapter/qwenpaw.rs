//! QwenPaw framework driver.
//!
//! QwenPaw keeps plugins under `<working dir>/plugins/<plugin_id>/` and owns
//! their lifecycle through its own CLI. ANOLISA runs installation in a private
//! profile and publishes the verified result with an exclusive rename, so
//! QwenPaw cannot replace an unrelated plugin in the live profile. A managed
//! upgrade preserves the previous tree in a backup. The live server must be
//! restarted to discover the new plugin.
//!
//! The working directory mirrors QwenPaw's own resolution:
//! `QWENPAW_WORKING_DIR`, else `COPAW_WORKING_DIR`, else `~/.copaw` when it
//! exists, else `~/.qwenpaw`. `QWENPAW_BIN` overrides the executable (used
//! by tests to point at a fake CLI). The installer's `bin/qwenpaw` wrapper
//! lives under `${QWENPAW_HOME:-~/.qwenpaw}/bin`, which is rarely on a
//! non-login PATH, so detection also probes that directory.

use std::path::{Path, PathBuf};
use std::time::Duration;

use super::AdapterError;
use super::claim::{
    AdapterClaim, CLAIM_SCHEMA_VERSION, ClaimResource, ClaimResourceKind, ClaimStatus,
    DRIVER_SCHEMA_VERSION, DriverPayload, QwenPawClaim, validate_plugin_id,
};
use super::driver::{
    AdapterBundle, AdapterCondition, AdapterConditionKind, AdapterOps, AdapterStatusReport,
    AdapterSummary, ClaimResourceRef, ConditionStatus, DetectResult, DisableReport, DriverCtx,
    DriverPlan, FrameworkCommand, FrameworkDriver, HostEnv, PreparedEnable, find_binary_in_path,
    is_executable,
};
use super::util::{bool_status, cli_failure_reason, display_command, now_iso8601};

/// `plugin install` copies the bundle and pip-installs its requirements
/// (QwenPaw allows 300s offline, 120s for a hot install over HTTP).
const INSTALL_TIMEOUT: Duration = Duration::from_secs(420);
/// Timeout for `plugin uninstall`.
const CLI_TIMEOUT: Duration = Duration::from_secs(120);

/// Resource ids used in QwenPaw receipts.
const RES_HOME: &str = "qwenpaw_home";
const RES_PLUGIN: &str = "qwenpaw_plugin";
/// Backup paths are journaled before moving existing user data.
const BACKUP_PURPOSE: &str = "qwenpaw_preserved_backup";

/// QwenPaw-native plugin manifest inside the bundle and the installed
/// plugin directory.
const MANIFEST: &str = "plugin.json";
/// A random receipt-bound marker, never inferred from the plugin id alone.
const OWNER_MARKER: &str = ".anolisa-qwenpaw-owner";

/// QwenPaw driver. Stateless; all per-operation context arrives via
/// [`DriverCtx`].
pub struct QwenPawDriver;

impl QwenPawDriver {
    /// Construct the driver.
    pub fn new() -> Self {
        Self
    }
}

impl Default for QwenPawDriver {
    fn default() -> Self {
        Self::new()
    }
}

impl FrameworkDriver for QwenPawDriver {
    fn name(&self) -> &'static str {
        "qwenpaw"
    }

    fn detect(&self, env: &HostEnv) -> DetectResult {
        match locate_qwenpaw(env.user_home.as_deref()) {
            Some(path) => DetectResult {
                detected: true,
                reason: format!("qwenpaw CLI found at {}", path.display()),
            },
            None => {
                let home_note = qwenpaw_home(env.user_home.as_deref())
                    .filter(|h| h.exists())
                    .map(|h| {
                        format!(
                            " (working dir {} exists but CLI is not on PATH)",
                            h.display()
                        )
                    })
                    .unwrap_or_default();
                DetectResult {
                    detected: false,
                    reason: format!("qwenpaw CLI not found on PATH{home_note}"),
                }
            }
        }
    }

    fn probe_bundle(&self, resource_root: &Path, declared_entry: Option<&str>) -> bool {
        resource_root
            .join(declared_entry.unwrap_or(MANIFEST))
            .is_file()
    }

    fn allowed_external_roots(&self, ctx: &DriverCtx) -> Vec<PathBuf> {
        // The CLI writes only under the working directory. Also allow both
        // default locations so a receipt stays verifiable after `~/.copaw`
        // appears or disappears.
        let mut roots: Vec<PathBuf> = qwenpaw_home(ctx.user_home.as_deref()).into_iter().collect();
        if let Some(home) = ctx.user_home.as_deref() {
            for default in [".qwenpaw", ".copaw"] {
                let path = home.join(default);
                if !roots.contains(&path) {
                    roots.push(path);
                }
            }
        }
        roots
    }

    fn read_bundle(&self, ctx: &DriverCtx) -> Result<AdapterBundle, AdapterError> {
        let root = &ctx.resource_root;
        if !root.is_dir() {
            return Err(AdapterError::BundleInvalid {
                root: root.clone(),
                reason: "resource root does not exist or is not a directory".to_string(),
            });
        }
        // QwenPaw installs the plugin under the id written in plugin.json,
        // so the receipt must carry that id — never a guessed one.
        let manifest = root.join(ctx.declared_bundle_entry.as_deref().unwrap_or(MANIFEST));
        let bytes = std::fs::read(&manifest).map_err(|source| AdapterError::Io {
            path: manifest.clone(),
            source,
        })?;
        let plugin_id = parse_manifest_id(&bytes).ok_or_else(|| AdapterError::BundleInvalid {
            root: root.clone(),
            reason: format!(
                "{} is not a QwenPaw plugin manifest with a non-empty \"id\"",
                manifest.display()
            ),
        })?;
        // QwenPaw additionally updates each agent's configuration for tool
        // plugins. Those writes would be lost with an isolated profile, so do
        // not claim success for a plugin whose install needs that side effect.
        let manifest_json: serde_json::Value =
            serde_json::from_slice(&bytes).map_err(|error| AdapterError::BundleInvalid {
                root: root.clone(),
                reason: format!("invalid QwenPaw manifest: {error}"),
            })?;
        if manifest_json
            .get("meta")
            .and_then(|meta| meta.get("tool_name"))
            .is_some_and(|value| !value.is_null() && value.as_str() != Some(""))
        {
            return Err(AdapterError::BundleInvalid {
                root: root.clone(),
                reason: "QwenPaw tool plugins require agent configuration changes that cannot be safely staged".to_string(),
            });
        }
        if let Some(declared) = ctx
            .declared_plugin_id
            .as_deref()
            .filter(|id| !id.is_empty())
            && declared != plugin_id
        {
            return Err(AdapterError::BundleInvalid {
                root: root.clone(),
                reason: format!(
                    "manifest declares plugin_id '{declared}' but {} has id '{plugin_id}'",
                    manifest.display()
                ),
            });
        }
        Ok(AdapterBundle {
            resource_root: root.clone(),
            plugin_id: Some(plugin_id),
        })
    }

    fn plan_enable(
        &self,
        bundle: &AdapterBundle,
        ctx: &DriverCtx,
    ) -> Result<DriverPlan, AdapterError> {
        let home = require_enable_home(ctx)?;
        let plugin_id = require_plugin_id(bundle)?;
        validate_plugin_id(&plugin_id)?;
        let preview = home.join("plugins").join(".anolisa-qwenpaw-stage-<unique>");
        let install_cmd =
            build_install_cmd(&preview, ctx.user_home.as_deref(), &bundle.resource_root);
        Ok(DriverPlan {
            framework: self.name().to_string(),
            component: ctx.component.clone(),
            actions: vec![format!(
                "stage qwenpaw plugin '{plugin_id}' from {} and publish it into {}/plugins/{plugin_id}; retain any owned previous tree as a backup",
                bundle.resource_root.display(),
                home.display(),
            )],
            register_command: Some(display_command(&install_cmd)),
        })
    }

    fn prepare_enable(
        &self,
        bundle: &AdapterBundle,
        ctx: &DriverCtx,
    ) -> Result<(AdapterClaim, PreparedEnable), AdapterError> {
        let home = require_enable_home(ctx)?;
        let plugin_id = require_plugin_id(bundle)?;
        validate_plugin_id(&plugin_id)?;
        let resources = vec![
            ClaimResource {
                id: RES_HOME.to_string(),
                purpose: "qwenpaw_home".to_string(),
                kind: ClaimResourceKind::ExternalPath { path: home.clone() },
            },
            ClaimResource {
                id: RES_PLUGIN.to_string(),
                purpose: "qwenpaw_plugin_dir".to_string(),
                kind: ClaimResourceKind::ExternalPath {
                    path: home.join("plugins").join(&plugin_id),
                },
            },
        ];
        Ok((
            AdapterClaim {
                claim_schema: CLAIM_SCHEMA_VERSION,
                component: ctx.component.clone(),
                framework: self.name().to_string(),
                plugin_id: Some(plugin_id),
                adapter_type: ctx.adapter_type.clone(),
                enabled_at: now_iso8601(),
                resource_root: bundle.resource_root.clone(),
                bundle_digest: None,
                source_revision: None,
                materialized_files: Vec::new(),
                driver_schema: DRIVER_SCHEMA_VERSION,
                status: ClaimStatus::Enabled,
                notices: Vec::new(),
                resources,
                driver_payload: DriverPayload::QwenPaw(QwenPawClaim {
                    home_resource: RES_HOME.to_string(),
                    plugin_resource: RES_PLUGIN.to_string(),
                    ownership_token: Some(uuid::Uuid::new_v4().to_string()),
                    never_published: true,
                }),
            },
            PreparedEnable::None,
        ))
    }

    fn preserve_reenable_facts(
        &self,
        prior: &AdapterClaim,
        next: &mut AdapterClaim,
    ) -> Result<(), AdapterError> {
        if prior.plugin_id != next.plugin_id || plugin_dir(prior) != plugin_dir(next) {
            return Err(qwenpaw_error(
                "the existing receipt names a different QwenPaw plugin or profile; disable it before changing profiles",
            ));
        }
        if let (DriverPayload::QwenPaw(old), DriverPayload::QwenPaw(new)) =
            (&prior.driver_payload, &mut next.driver_payload)
        {
            if old.ownership_token.is_some() {
                new.ownership_token.clone_from(&old.ownership_token);
            }
            // A retry must not erase evidence of a prior publication attempt.
            new.never_published = old.never_published;
        }
        // Previously preserved directories remain user's data and must never
        // be treated as disposable cleanup, even after another re-enable.
        next.resources.extend(
            prior
                .resources
                .iter()
                .filter(|resource| resource.purpose == BACKUP_PURPOSE)
                .cloned(),
        );
        Ok(())
    }

    fn validate_prepared_enable(&self, claim: &AdapterClaim) -> Result<(), AdapterError> {
        let dir = plugin_dir(claim).ok_or_else(|| AdapterError::FrameworkCli {
            program: qwenpaw_bin(),
            reason: "receipt has no QwenPaw plugin directory".to_string(),
        })?;
        let token = ownership_token(claim)?;
        owned_directory_identity(&dir, token)?;
        Ok(())
    }

    fn apply_enable(
        &self,
        claim: &mut AdapterClaim,
        _prepared: &PreparedEnable,
        ctx: &DriverCtx,
        progress: &mut dyn super::driver::EnableProgress,
    ) -> Result<(), AdapterError> {
        let home = require_enable_home(ctx)?;
        let plugin_id = claim
            .plugin_id
            .clone()
            .ok_or_else(|| AdapterError::BundleInvalid {
                root: claim.resource_root.clone(),
                reason: "qwenpaw receipt has no plugin id".to_string(),
            })?;
        validate_plugin_id(&plugin_id)?;
        self.validate_prepared_enable(claim)?;
        let parent = home.join("plugins");
        let staging = ctx
            .ops
            .create_private_dir(&parent, ".anolisa-qwenpaw-stage-")?;
        let outcome =
            install_from_private_profile(claim, ctx, &home, &plugin_id, &staging, progress);
        let cleanup = ctx.ops.remove_tree(&staging);
        match (outcome, cleanup) {
            (Ok(backup), cleanup) => {
                let intent_path = parent
                    .join(".plugin-intents")
                    .join(format!("{plugin_id}.json"));
                let intent_cleanup = ctx.ops.remove_path(&intent_path);
                use crate::manifest::{AdapterNotice, NoticeLevel, NoticeWhen};
                let mut text = match backup {
                    Some(path) => format!(
                        "The previous QwenPaw plugin and its files were preserved at {}. Restart QwenPaw to load the new plugin.",
                        path.display()
                    ),
                    None => "Restart QwenPaw to load the new plugin.".to_string(),
                };
                if let Err(error) = intent_cleanup {
                    text.push_str(&format!(
                        " The QwenPaw uninstall intent at {} could not be removed; remove it before restarting QwenPaw: {error}",
                        intent_path.display()
                    ));
                }
                if let Err(error) = cleanup {
                    text.push_str(&format!(
                        " The temporary profile at {} could not be removed: {error}",
                        staging.display()
                    ));
                }
                claim.notices.push(AdapterNotice {
                    when: NoticeWhen::PostEnable,
                    level: NoticeLevel::Warning,
                    text,
                    command: None,
                });
                Ok(())
            }
            (Err(error), Ok(_)) => Err(error),
            (Err(error), Err(cleanup)) => Err(AdapterError::FrameworkCli {
                program: qwenpaw_bin(),
                reason: format!("{error}; could not remove private staging directory: {cleanup}"),
            }),
        }
    }

    fn status(
        &self,
        claim: &AdapterClaim,
        ctx: &DriverCtx,
    ) -> Result<AdapterStatusReport, AdapterError> {
        let detect = self.detect(&HostEnv {
            user_home: ctx.user_home.clone(),
        });
        let mut conditions = vec![AdapterCondition {
            kind: AdapterConditionKind::FrameworkDetected,
            status: bool_status(detect.detected),
            reason: Some(detect.reason.clone()),
            resource: None,
        }];

        let plugin_ref = Some(ClaimResourceRef {
            id: RES_PLUGIN.to_string(),
        });
        // The installed manifest is the registry: QwenPaw scans
        // <working dir>/plugins at startup and `plugin list` is the same
        // directory scan, so status does not need the CLI.
        let plugin_registered = match (claim.plugin_id.as_deref(), plugin_dir(claim)) {
            (Some(plugin_id), Some(dir)) => match installed_id(ctx.ops, &dir.join(MANIFEST)) {
                Ok(installed) => {
                    let owned = ownership_token(claim)
                        .and_then(|token| owned_directory_identity(&dir, token))
                        .is_ok_and(|identity| identity.is_some());
                    let registered = installed.as_deref() == Some(plugin_id) && owned;
                    conditions.push(AdapterCondition {
                        kind: AdapterConditionKind::PluginRegistered,
                        status: bool_status(registered),
                        reason: (!registered).then(|| match installed {
                            Some(other) if other == plugin_id => format!(
                                "{} has no verified ANOLISA ownership marker",
                                dir.display()
                            ),
                            Some(other) => format!("{} belongs to plugin '{other}'", dir.display()),
                            None => format!("{} has no plugin manifest", dir.display()),
                        }),
                        resource: plugin_ref,
                    });
                    conditions.push(AdapterCondition {
                        kind: AdapterConditionKind::VerificationSupported,
                        status: ConditionStatus::True,
                        reason: None,
                        resource: None,
                    });
                    bool_status(registered)
                }
                Err(err) => {
                    conditions.push(AdapterCondition {
                        kind: AdapterConditionKind::PluginRegistered,
                        status: ConditionStatus::Unknown,
                        reason: Some(format!("cannot read {}: {err}", dir.display())),
                        resource: plugin_ref,
                    });
                    conditions.push(AdapterCondition {
                        kind: AdapterConditionKind::VerificationSupported,
                        status: ConditionStatus::False,
                        reason: Some("installed plugin manifest unreadable".to_string()),
                        resource: None,
                    });
                    ConditionStatus::Unknown
                }
            },
            _ => {
                conditions.push(AdapterCondition {
                    kind: AdapterConditionKind::PluginRegistered,
                    status: ConditionStatus::Unknown,
                    reason: Some("receipt has no plugin id or plugin resource".to_string()),
                    resource: None,
                });
                conditions.push(AdapterCondition {
                    kind: AdapterConditionKind::VerificationSupported,
                    status: ConditionStatus::False,
                    reason: Some("receipt is incomplete".to_string()),
                    resource: None,
                });
                ConditionStatus::Unknown
            }
        };

        let summary = if claim.status == ClaimStatus::CleanupFailed {
            AdapterSummary::CleanupFailed
        } else if !detect.detected {
            AdapterSummary::Degraded
        } else {
            match plugin_registered {
                ConditionStatus::True => AdapterSummary::Healthy,
                ConditionStatus::False => AdapterSummary::Degraded,
                ConditionStatus::Unknown => AdapterSummary::Unknown,
            }
        };
        Ok(AdapterStatusReport {
            summary,
            conditions,
        })
    }

    fn disable(
        &self,
        claim: &AdapterClaim,
        ctx: &DriverCtx,
    ) -> Result<DisableReport, AdapterError> {
        let Some(plugin_id) = claim.plugin_id.clone() else {
            return Ok(completed_disable(
                claim,
                vec!["receipt records no plugin to uninstall".to_string()],
            ));
        };
        // prepare_enable records both paths, so a receipt without them is
        // damaged: keep it rather than orphan an installed plugin.
        let (Some(home), Some(dir)) = (claim_home(claim), plugin_dir(claim)) else {
            return Ok(DisableReport {
                cleanup_complete: false,
                messages: vec![
                    "receipt does not record the qwenpaw working and plugin directories; \
                     receipt kept for inspection"
                        .to_string(),
                ],
            });
        };
        validate_plugin_id(&plugin_id)?;
        // This flag is cleared durably before the first live rename. A
        // directory created by another installer needs no cleanup from us.
        if matches!(
            &claim.driver_payload,
            DriverPayload::QwenPaw(payload) if payload.never_published
        ) {
            return Ok(completed_disable(
                claim,
                vec!["QwenPaw plugin was never published; no plugin cleanup is needed".to_string()],
            ));
        }
        let identity = match ownership_token(claim) {
            Ok(token) => owned_directory_identity(&dir, token),
            // Legacy receipts cannot authorize CLI or filesystem removal, but
            // can be released after the operator removes the live tree.
            Err(_)
                if std::fs::symlink_metadata(&dir)
                    .is_err_and(|error| error.kind() == std::io::ErrorKind::NotFound) =>
            {
                Ok(None)
            }
            Err(error) => Err(error),
        };
        match identity {
            Ok(Some(_)) => {}
            Ok(None) => {
                let message = format!(
                    "QwenPaw plugin directory {} is already absent; restart any running QwenPaw server to unload a previously loaded plugin",
                    dir.display()
                );
                return Ok(completed_disable(claim, vec![message]));
            }
            Err(error) => {
                return Ok(DisableReport {
                    cleanup_complete: false,
                    messages: vec![format!(
                        "QwenPaw plugin ownership could not be verified; nothing was removed: {error}"
                    )],
                });
            }
        }
        if locate_qwenpaw(ctx.user_home.as_deref()).is_none() {
            // Deleting the directory under a running QwenPaw would leave the
            // plugin loaded; keep the receipt so cleanup can be retried.
            return Ok(DisableReport {
                cleanup_complete: false,
                messages: vec![
                    "qwenpaw CLI not found on PATH; receipt kept so cleanup can be retried"
                        .to_string(),
                ],
            });
        }

        let mut messages = Vec::new();
        let uninstall_cmd = build_uninstall_cmd(&home, ctx.user_home.as_deref(), &plugin_id);
        match ctx.ops.run_framework_cli(uninstall_cmd) {
            Ok(output) if output.success() => {}
            Ok(output) => messages.push(cli_failure_reason("plugin uninstall", &output)),
            Err(err) => messages.push(format!("'plugin uninstall' could not run: {err}")),
        }
        // The CLI reports failures on stdout and still exits 0, so only the
        // manifest being gone proves QwenPaw unloaded the plugin; otherwise a
        // running QwenPaw may still have it loaded, so keep the directory and
        // the receipt for a retry.
        if installed_id(ctx.ops, &dir.join(MANIFEST))?.is_some() {
            messages.push(format!(
                "qwenpaw plugin directory {} kept; receipt kept so cleanup can be retried",
                dir.display()
            ));
            return Ok(DisableReport {
                cleanup_complete: false,
                messages,
            });
        }
        messages.push(format!("uninstalled qwenpaw plugin '{plugin_id}'"));
        let mut cleanup_complete = true;
        match ctx.ops.remove_tree(&dir) {
            Ok(true) => messages.push(format!(
                "removed qwenpaw plugin directory {}",
                dir.display()
            )),
            Ok(false) => messages.push(format!(
                "qwenpaw plugin directory {} already absent",
                dir.display()
            )),
            Err(err) => {
                cleanup_complete = false;
                messages.push(format!(
                    "failed to remove qwenpaw plugin directory {}: {err}",
                    dir.display()
                ));
            }
        }
        Ok(if cleanup_complete {
            completed_disable(claim, messages)
        } else {
            DisableReport {
                cleanup_complete: false,
                messages,
            }
        })
    }
}

/// Only a first, unpublished install with just the two profile references
/// can drop its receipt without any filesystem cleanup. Unknown publication
/// history, backups and extra resources stay on the fully checked path.
pub(super) fn unpublished_plugin_location(claim: &AdapterClaim) -> Option<(&str, &Path)> {
    let DriverPayload::QwenPaw(payload) = &claim.driver_payload else {
        return None;
    };
    if claim.framework != "qwenpaw"
        || claim.claim_schema != CLAIM_SCHEMA_VERSION
        || claim.driver_schema != DRIVER_SCHEMA_VERSION
        || !payload.never_published
        || payload.home_resource != RES_HOME
        || payload.plugin_resource != RES_PLUGIN
        || claim.resources.len() != 2
        || !claim.materialized_files.is_empty()
        || ownership_token(claim).is_err()
    {
        return None;
    }
    let ClaimResourceKind::ExternalPath { path } = &claim.resource(RES_PLUGIN)?.kind else {
        return None;
    };
    let expected = claim_home(claim)?
        .join("plugins")
        .join(claim.plugin_id.as_ref()?);
    (path == &expected).then_some((RES_PLUGIN, path.as_path()))
}

fn completed_disable(claim: &AdapterClaim, mut messages: Vec<String>) -> DisableReport {
    // The manager will remove the receipt. Report its recorded backup paths
    // before dropping the only record of copies intentionally left on disk.
    for resource in &claim.resources {
        if resource.purpose == BACKUP_PURPOSE
            && let ClaimResourceKind::ExternalPath { path } = &resource.kind
        {
            messages.push(format!(
                "QwenPaw backup location left untouched: {}",
                path.display()
            ));
        }
    }
    DisableReport {
        cleanup_complete: true,
        messages,
    }
}

// ---------------------------------------------------------------------------
// Pure helpers (no spawning) — unit-testable
// ---------------------------------------------------------------------------

/// `QWENPAW_BIN` override, else `qwenpaw`.
fn qwenpaw_bin() -> String {
    std::env::var("QWENPAW_BIN")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "qwenpaw".to_string())
}

/// Non-empty value of an environment variable with trailing slashes trimmed.
fn env_path(key: &str) -> Option<PathBuf> {
    let value = std::env::var_os(key)?;
    let value = value.to_string_lossy();
    let trimmed = value.trim_end_matches('/');
    (!trimmed.is_empty()).then(|| PathBuf::from(trimmed))
}

/// QwenPaw working directory, resolved exactly like QwenPaw's `constant.py`:
/// `QWENPAW_WORKING_DIR`, else `COPAW_WORKING_DIR`, else `~/.copaw` when it
/// is a directory, else `~/.qwenpaw`.
fn qwenpaw_home(user_home: Option<&Path>) -> Option<PathBuf> {
    if let Some(dir) = env_path("QWENPAW_WORKING_DIR").or_else(|| env_path("COPAW_WORKING_DIR")) {
        return Some(dir);
    }
    let home = user_home?;
    let copaw = home.join(".copaw");
    Some(if copaw.is_dir() {
        copaw
    } else {
        home.join(".qwenpaw")
    })
}

/// Directories the installer's `bin/qwenpaw` wrapper commonly lives in.
fn path_prepend(user_home: Option<&Path>) -> Vec<PathBuf> {
    let mut dirs = Vec::new();
    if let Some(dir) = env_path("QWENPAW_HOME") {
        dirs.push(dir.join("bin"));
    } else if let Some(home) = user_home {
        dirs.push(home.join(".qwenpaw").join("bin"));
    }
    if let Some(home) = user_home {
        dirs.push(home.join(".local").join("bin"));
    }
    dirs.push(PathBuf::from("/usr/local/bin"));
    dirs
}

/// Locate the CLI on `PATH` or in one of the [`path_prepend`] directories.
fn locate_qwenpaw(user_home: Option<&Path>) -> Option<PathBuf> {
    let bin = qwenpaw_bin();
    find_binary_in_path(&bin).or_else(|| {
        path_prepend(user_home)
            .into_iter()
            .map(|dir| dir.join(&bin))
            .find(|candidate| candidate.is_file() && is_executable(candidate))
    })
}

/// Build a `qwenpaw` command pinned to `home`. `COPAW_WORKING_DIR` is
/// dropped so the child cannot resolve a different working directory than
/// the one the receipt claims.
fn base_cmd(
    home: &Path,
    user_home: Option<&Path>,
    args: Vec<String>,
    timeout: Duration,
) -> FrameworkCommand {
    FrameworkCommand {
        program: qwenpaw_bin(),
        args,
        stdin: None,
        env_set: vec![(
            "QWENPAW_WORKING_DIR".to_string(),
            home.to_string_lossy().into_owned(),
        )],
        env_remove: vec!["COPAW_WORKING_DIR".to_string()],
        path_prepend: path_prepend(user_home),
        timeout,
    }
}

/// Build `qwenpaw plugin install <resource_root>` for a private profile.
fn build_install_cmd(
    home: &Path,
    user_home: Option<&Path>,
    resource_root: &Path,
) -> FrameworkCommand {
    let mut cmd = base_cmd(
        home,
        user_home,
        vec![
            "plugin".to_string(),
            "install".to_string(),
            resource_root.to_string_lossy().into_owned(),
        ],
        INSTALL_TIMEOUT,
    );
    // QwenPaw loads project .env defaults for standalone installs. Keep
    // those defaults from selecting a live runtime in the staging child.
    cmd.env_set
        .push(("QWENPAW_RUNTIME_ID".to_string(), String::new()));
    cmd
}

/// Build `qwenpaw plugin uninstall <plugin_id>`, answering its confirmation
/// prompt on stdin.
fn build_uninstall_cmd(home: &Path, user_home: Option<&Path>, plugin_id: &str) -> FrameworkCommand {
    let mut cmd = base_cmd(
        home,
        user_home,
        vec![
            "plugin".to_string(),
            "uninstall".to_string(),
            plugin_id.to_string(),
        ],
        CLI_TIMEOUT,
    );
    cmd.stdin = Some(b"y\n".to_vec());
    cmd
}

/// Non-empty `id` of a QwenPaw `plugin.json`.
fn parse_manifest_id(bytes: &[u8]) -> Option<String> {
    #[derive(serde::Deserialize)]
    struct PluginManifest {
        id: Option<String>,
    }
    serde_json::from_slice::<PluginManifest>(bytes)
        .ok()?
        .id
        .filter(|id| !id.is_empty())
}

/// Plugin id recorded by an installed manifest, `None` when the manifest is
/// absent or not a QwenPaw plugin manifest.
fn installed_id(ops: &dyn AdapterOps, manifest: &Path) -> Result<Option<String>, AdapterError> {
    Ok(ops
        .read_file(manifest)?
        .and_then(|bytes| parse_manifest_id(&bytes)))
}

/// Files `qwenpaw plugin install` copies verbatim from the bundle. Verified
/// against QwenPaw 2.2.0, which copies the bundle directory as-is; re-verify
/// when a QwenPaw release starts rewriting any of them. Subdirectories are
/// not compared.
const BUNDLE_FILES: [&str; 3] = [MANIFEST, "plugin.py", "requirements.txt"];

/// Why the installed directory does not hold the source bundle, if it does not.
fn installed_bundle_mismatch(
    ops: &dyn AdapterOps,
    source_root: &Path,
    installed_dir: &Path,
    plugin_id: &str,
) -> Result<Option<String>, AdapterError> {
    let manifest = installed_dir.join(MANIFEST);
    if installed_id(ops, &manifest)?.as_deref() != Some(plugin_id) {
        return Ok(Some(format!(
            "{} does not describe plugin '{plugin_id}'",
            manifest.display()
        )));
    }
    for file in BUNDLE_FILES {
        if ops.read_file(&source_root.join(file))? != ops.read_file(&installed_dir.join(file))? {
            return Ok(Some(format!(
                "{} does not match the source bundle",
                installed_dir.join(file).display()
            )));
        }
    }
    Ok(None)
}

fn ownership_token(claim: &AdapterClaim) -> Result<&str, AdapterError> {
    let DriverPayload::QwenPaw(payload) = &claim.driver_payload else {
        return Err(qwenpaw_error("receipt has no QwenPaw ownership data"));
    };
    let token = payload.ownership_token.as_deref().ok_or_else(|| {
        qwenpaw_error("legacy QwenPaw receipt cannot prove plugin ownership; move the plugin aside before enabling")
    })?;
    uuid::Uuid::parse_str(token).map_err(|_| qwenpaw_error("invalid QwenPaw ownership token"))?;
    Ok(token)
}

fn qwenpaw_error(reason: impl Into<String>) -> AdapterError {
    AdapterError::FrameworkCli {
        program: qwenpaw_bin(),
        reason: reason.into(),
    }
}

/// A symlink or an unmarked directory is never taken as owned merely because
/// it has the same plugin id. Open the marker without following symlinks and
/// bound the read, including when a hostile entry is a FIFO.
#[cfg(unix)]
fn owned_directory_identity(dir: &Path, token: &str) -> Result<Option<(u64, u64)>, AdapterError> {
    use std::io::Read;
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};

    let meta = match std::fs::symlink_metadata(dir) {
        Ok(meta) => meta,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(source) => {
            return Err(AdapterError::Io {
                path: dir.to_path_buf(),
                source,
            });
        }
    };
    if !meta.file_type().is_dir() {
        return Err(qwenpaw_error(format!(
            "refusing to replace non-directory or symlink at {}; move it aside and retry",
            dir.display()
        )));
    }
    let marker = dir.join(OWNER_MARKER);
    let file = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(nix::libc::O_NOFOLLOW | nix::libc::O_NONBLOCK)
        .open(&marker)
        .map_err(|_| {
            qwenpaw_error(format!(
                "refusing to replace unowned QwenPaw plugin at {}; move it aside and retry",
                dir.display()
            ))
        })?;
    if !file
        .metadata()
        .map_err(|source| AdapterError::Io {
            path: marker.clone(),
            source,
        })?
        .file_type()
        .is_file()
    {
        return Err(qwenpaw_error(format!(
            "invalid ownership marker in {}",
            dir.display()
        )));
    }
    let mut value = Vec::new();
    file.take(129)
        .read_to_end(&mut value)
        .map_err(|source| AdapterError::Io {
            path: marker,
            source,
        })?;
    if value != token.as_bytes() {
        return Err(qwenpaw_error(format!(
            "refusing to replace unowned QwenPaw plugin at {}; move it aside and retry",
            dir.display()
        )));
    }
    let after = std::fs::symlink_metadata(dir).map_err(|source| AdapterError::Io {
        path: dir.to_path_buf(),
        source,
    })?;
    if !after.file_type().is_dir() || (meta.dev(), meta.ino()) != (after.dev(), after.ino()) {
        return Err(qwenpaw_error(format!(
            "QwenPaw plugin changed while checking {}",
            dir.display()
        )));
    }
    Ok(Some((meta.dev(), meta.ino())))
}

#[cfg(not(unix))]
fn owned_directory_identity(dir: &Path, _token: &str) -> Result<Option<(u64, u64)>, AdapterError> {
    Err(qwenpaw_error(format!(
        "safe QwenPaw directory ownership checks are unsupported on this platform: {}",
        dir.display()
    )))
}

fn restore_backup(ops: &dyn AdapterOps, backup: &Path, target: &Path) -> (bool, String) {
    match ops.rename_dir_noreplace(backup, target) {
        Ok(()) => {
            if let Some(parent) = backup.parent() {
                let _ = ops.remove_path(parent);
            }
            (true, "the previous plugin was restored".to_string())
        }
        Err(error) => (
            false,
            format!(
                "the previous entry remains at {}; restore it manually: {error}",
                backup.display()
            ),
        ),
    }
}

/// Run QwenPaw only against a fresh profile, then publish the verified tree
/// without allowing either the CLI or rename to overwrite a live entry.
fn install_from_private_profile(
    claim: &mut AdapterClaim,
    ctx: &DriverCtx,
    home: &Path,
    plugin_id: &str,
    staging: &Path,
    progress: &mut dyn super::driver::EnableProgress,
) -> Result<Option<PathBuf>, AdapterError> {
    let token = ownership_token(claim)?.to_string();
    let cmd = build_install_cmd(staging, ctx.user_home.as_deref(), &claim.resource_root);
    let output = ctx.ops.run_framework_cli(cmd)?;
    if !output.success() {
        return Err(qwenpaw_error(cli_failure_reason("plugin install", &output)));
    }
    let staged = staging.join("plugins").join(plugin_id);
    if let Some(reason) =
        installed_bundle_mismatch(ctx.ops, &claim.resource_root, &staged, plugin_id)?
    {
        let hint = output
            .stderr
            .lines()
            .chain(output.stdout.lines())
            .map(str::trim)
            .rfind(|line| !line.is_empty())
            .unwrap_or("no output");
        return Err(qwenpaw_error(format!(
            "'plugin install' exited 0 but {reason}: {hint}"
        )));
    }
    let metadata = std::fs::symlink_metadata(&staged).map_err(|source| AdapterError::Io {
        path: staged.clone(),
        source,
    })?;
    if !metadata.file_type().is_dir() {
        return Err(qwenpaw_error(
            "QwenPaw staged a symlink or a non-directory plugin",
        ));
    }
    ctx.ops
        .write_file(&staged.join(OWNER_MARKER), token.as_bytes())?;
    let staged_id = owned_directory_identity(&staged, &token)?
        .ok_or_else(|| qwenpaw_error("QwenPaw staged plugin disappeared"))?;

    let parent = home.join("plugins");
    let target = parent.join(plugin_id);
    let mut backup = None;
    let mut backup_resource = None;
    let existing = owned_directory_identity(&target, &token)?;
    if let DriverPayload::QwenPaw(payload) = &mut claim.driver_payload
        && payload.never_published
    {
        // A crash immediately after rename could leave a loaded plugin even
        // if its directory is later removed, so persist uncertainty first.
        payload.never_published = false;
        progress.persist_claim(claim)?;
    }
    if let Some(expected) = existing {
        let backup_root = ctx
            .ops
            .create_private_dir(&parent, ".anolisa-qwenpaw-backup-")?;
        let saved = backup_root.join(plugin_id);
        let resource_id = format!("qwenpaw_backup_{}", uuid::Uuid::new_v4());
        claim.resources.push(ClaimResource {
            id: resource_id.clone(),
            purpose: BACKUP_PURPOSE.to_string(),
            kind: ClaimResourceKind::ExternalPath {
                path: saved.clone(),
            },
        });
        // Record the recovery location before moving the original tree, so
        // an interrupted process does not leave an undiscoverable backup.
        if let Err(error) = progress.persist_claim(claim) {
            claim
                .resources
                .retain(|resource| resource.id != resource_id);
            let _ = ctx.ops.remove_path(&backup_root);
            return Err(error);
        }
        if let Err(error) = ctx.ops.rename_dir_noreplace(&target, &saved) {
            claim
                .resources
                .retain(|resource| resource.id != resource_id);
            let _ = ctx.ops.remove_path(&backup_root);
            return Err(error);
        }
        match owned_directory_identity(&saved, &token) {
            Ok(Some(actual)) if actual == expected => {
                backup = Some(saved);
                backup_resource = Some(resource_id);
            }
            result => {
                let (restored, restore) = restore_backup(ctx.ops, &saved, &target);
                if restored {
                    claim
                        .resources
                        .retain(|resource| resource.id != resource_id);
                }
                return Err(qwenpaw_error(format!(
                    "QwenPaw plugin changed during backup ({result:?}); {restore}"
                )));
            }
        }
    }
    if let Err(error) = ctx.ops.rename_dir_noreplace(&staged, &target) {
        let (restored, recovery) = backup
            .as_deref()
            .map(|saved| restore_backup(ctx.ops, saved, &target))
            .unwrap_or_else(|| {
                (
                    false,
                    "the existing destination was left unchanged".to_string(),
                )
            });
        if restored && let Some(resource_id) = backup_resource {
            claim
                .resources
                .retain(|resource| resource.id != resource_id);
        }
        return Err(qwenpaw_error(format!(
            "could not publish QwenPaw plugin: {error}; {recovery}"
        )));
    }
    match owned_directory_identity(&target, &token) {
        Ok(Some(actual)) if actual == staged_id => {}
        result => {
            let preserved = backup
                .as_ref()
                .map(|path| format!("; previous plugin remains at {}", path.display()))
                .unwrap_or_default();
            return Err(qwenpaw_error(format!(
                "published QwenPaw plugin changed ({result:?}){preserved}"
            )));
        }
    }
    let mismatch = installed_bundle_mismatch(ctx.ops, &claim.resource_root, &target, plugin_id)
        .map_err(|error| {
            qwenpaw_error(format!(
                "could not verify published QwenPaw plugin: {error}{}",
                backup
                    .as_ref()
                    .map(|path| format!("; previous plugin remains at {}", path.display()))
                    .unwrap_or_default()
            ))
        })?;
    if let Some(reason) = mismatch {
        let preserved = backup
            .as_ref()
            .map(|path| format!("; previous plugin remains at {}", path.display()))
            .unwrap_or_default();
        return Err(qwenpaw_error(format!(
            "published QwenPaw plugin failed verification: {reason}{preserved}"
        )));
    }
    Ok(backup)
}

/// External path recorded in the receipt under `resource`.
fn external_path(claim: &AdapterClaim, resource: &str) -> Option<PathBuf> {
    match &claim.resource(resource)?.kind {
        ClaimResourceKind::ExternalPath { path } => Some(path.clone()),
        _ => None,
    }
}

/// Installed plugin directory recorded in the receipt.
fn plugin_dir(claim: &AdapterClaim) -> Option<PathBuf> {
    let DriverPayload::QwenPaw(payload) = &claim.driver_payload else {
        return None;
    };
    external_path(claim, &payload.plugin_resource)
}

/// Working directory recorded in the receipt. The ambient resolution follows
/// the environment and whether `~/.copaw` exists, both of which may have
/// changed since enable, so disable must not re-resolve it.
fn claim_home(claim: &AdapterClaim) -> Option<PathBuf> {
    let DriverPayload::QwenPaw(payload) = &claim.driver_payload else {
        return None;
    };
    external_path(claim, &payload.home_resource)
}

/// Plugin id from a bundle, or [`AdapterError::BundleInvalid`] when none
/// is resolvable.
fn require_plugin_id(bundle: &AdapterBundle) -> Result<String, AdapterError> {
    bundle
        .plugin_id
        .clone()
        .ok_or_else(|| AdapterError::BundleInvalid {
            root: bundle.resource_root.clone(),
            reason: "no plugin id in plugin.json".to_string(),
        })
}

/// A managed runtime routes plugin install to its live API regardless of
/// the working directory. Reject it before planning or saving a receipt.
fn require_enable_home(ctx: &DriverCtx) -> Result<PathBuf, AdapterError> {
    if std::env::var_os("QWENPAW_RUNTIME_ID").is_some_and(|id| !id.is_empty()) {
        return Err(qwenpaw_error(
            "QWENPAW_RUNTIME_ID selects a live API that bypasses offline staging. Run adapter enable outside the managed QwenPaw runtime.",
        ));
    }
    qwenpaw_home(ctx.user_home.as_deref()).ok_or_else(|| AdapterError::FrameworkCli {
        program: qwenpaw_bin(),
        reason: "cannot resolve QwenPaw working directory (no $HOME and no QWENPAW_WORKING_DIR)"
            .to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::{OsStr, OsString};
    use std::sync::{Mutex, MutexGuard};

    const ENV_KEYS: [&str; 5] = [
        "QWENPAW_RUNTIME_ID",
        "QWENPAW_BIN",
        "QWENPAW_WORKING_DIR",
        "COPAW_WORKING_DIR",
        "QWENPAW_HOME",
    ];
    static ENV_LOCK: Mutex<()> = Mutex::new(());

    struct EnvGuard {
        _lock: MutexGuard<'static, ()>,
        saved: [(&'static str, Option<OsString>); ENV_KEYS.len()],
    }

    impl EnvGuard {
        fn acquire() -> Self {
            let lock = ENV_LOCK
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            let saved = ENV_KEYS.map(|key| (key, std::env::var_os(key)));
            // SAFETY: every QwenPaw unit test that reads or mutates these
            // process-wide variables holds ENV_LOCK.
            unsafe {
                for key in ENV_KEYS {
                    std::env::remove_var(key);
                }
            }
            Self { _lock: lock, saved }
        }

        fn set(&self, key: &'static str, value: impl AsRef<OsStr>) {
            assert!(ENV_KEYS.contains(&key));
            // SAFETY: this guard holds ENV_LOCK.
            unsafe { std::env::set_var(key, value) }
        }
    }

    impl Drop for EnvGuard {
        fn drop(&mut self) {
            // SAFETY: the lock remains held while restoring the original
            // process environment for the next test.
            unsafe {
                for (key, value) in &self.saved {
                    match value {
                        Some(value) => std::env::set_var(key, value),
                        None => std::env::remove_var(key),
                    }
                }
            }
        }
    }

    #[test]
    fn working_dir_resolution_matches_qwenpaw() {
        let env = EnvGuard::acquire();
        let home = tempfile::tempdir().expect("tempdir");
        assert_eq!(
            qwenpaw_home(Some(home.path())),
            Some(home.path().join(".qwenpaw"))
        );
        std::fs::create_dir(home.path().join(".copaw")).expect("mkdir");
        assert_eq!(
            qwenpaw_home(Some(home.path())),
            Some(home.path().join(".copaw"))
        );
        env.set("COPAW_WORKING_DIR", "/opt/copaw/");
        assert_eq!(
            qwenpaw_home(Some(home.path())),
            Some(PathBuf::from("/opt/copaw"))
        );
        env.set("QWENPAW_WORKING_DIR", "/opt/qwenpaw");
        assert_eq!(
            qwenpaw_home(Some(home.path())),
            Some(PathBuf::from("/opt/qwenpaw"))
        );
        env.set("QWENPAW_WORKING_DIR", "");
        assert_eq!(
            qwenpaw_home(Some(home.path())),
            Some(PathBuf::from("/opt/copaw"))
        );
        env.set("COPAW_WORKING_DIR", "");
        assert_eq!(qwenpaw_home(None), None);
    }

    #[test]
    fn install_cmd_pins_working_dir_without_forcing_overwrite() {
        let env = EnvGuard::acquire();
        env.set("QWENPAW_HOME", "/opt/qwenpaw-venv");
        let cmd = build_install_cmd(
            Path::new("/home/alice/.qwenpaw"),
            Some(Path::new("/home/alice")),
            Path::new("/usr/share/anolisa/adapters/tokenless/qwenpaw"),
        );
        assert_eq!(cmd.program, "qwenpaw");
        assert_eq!(
            cmd.args,
            vec![
                "plugin",
                "install",
                "/usr/share/anolisa/adapters/tokenless/qwenpaw"
            ]
        );
        assert_eq!(
            cmd.env_set,
            vec![
                (
                    "QWENPAW_WORKING_DIR".to_string(),
                    "/home/alice/.qwenpaw".to_string()
                ),
                ("QWENPAW_RUNTIME_ID".to_string(), String::new())
            ]
        );
        assert_eq!(cmd.env_remove, vec!["COPAW_WORKING_DIR"]);
        assert_eq!(
            cmd.path_prepend,
            vec![
                PathBuf::from("/opt/qwenpaw-venv/bin"),
                PathBuf::from("/home/alice/.local/bin"),
                PathBuf::from("/usr/local/bin"),
            ]
        );
        assert_eq!(cmd.timeout, INSTALL_TIMEOUT);
        assert!(cmd.stdin.is_none());
    }

    #[test]
    fn uninstall_cmd_answers_confirmation() {
        let env = EnvGuard::acquire();
        env.set("QWENPAW_BIN", "/opt/bin/qwenpaw");
        let cmd = build_uninstall_cmd(
            Path::new("/home/alice/.qwenpaw"),
            Some(Path::new("/home/alice")),
            "tokenless",
        );
        assert_eq!(cmd.program, "/opt/bin/qwenpaw");
        assert_eq!(cmd.args, vec!["plugin", "uninstall", "tokenless"]);
        assert_eq!(cmd.stdin.as_deref(), Some(&b"y\n"[..]));
        assert_eq!(
            cmd.path_prepend[0],
            PathBuf::from("/home/alice/.qwenpaw/bin")
        );
    }

    #[test]
    fn manifest_id_requires_non_empty_id() {
        assert_eq!(
            parse_manifest_id(br#"{"id":"tokenless","version":"1.0.0"}"#).as_deref(),
            Some("tokenless")
        );
        assert_eq!(parse_manifest_id(br#"{"id":""}"#), None);
        assert_eq!(parse_manifest_id(br#"{"name":"x"}"#), None);
        assert_eq!(parse_manifest_id(b"not json"), None);
    }

    #[test]
    fn read_bundle_rejects_declared_id_mismatch() {
        use crate::adapter::driver::{AdapterOps, CliOutput};

        struct StubOps;
        impl AdapterOps for StubOps {
            fn run_framework_cli(&self, _: FrameworkCommand) -> Result<CliOutput, AdapterError> {
                unimplemented!()
            }
            fn copy_tree(&self, _: &Path, _: &Path) -> Result<(), AdapterError> {
                unimplemented!()
            }
            fn copy_file(&self, _: &Path, _: &Path) -> Result<(), AdapterError> {
                unimplemented!()
            }
            fn remove_tree(&self, _: &Path) -> Result<bool, AdapterError> {
                unimplemented!()
            }
            fn write_file(&self, _: &Path, _: &[u8]) -> Result<(), AdapterError> {
                unimplemented!()
            }
            fn create_symlink(&self, _: &Path, _: &Path) -> Result<(), AdapterError> {
                unimplemented!()
            }
            fn read_file(&self, _: &Path) -> Result<Option<Vec<u8>>, AdapterError> {
                unimplemented!()
            }
        }

        let _env = EnvGuard::acquire();
        let dir = tempfile::tempdir().expect("tempdir");
        std::fs::write(dir.path().join(MANIFEST), br#"{"id":"tokenless"}"#).expect("write");
        let layout = anolisa_platform::fs_layout::FsLayout::user(dir.path().join("home"));
        let ops = StubOps;
        let mut ctx = DriverCtx {
            component: "tokenless".to_string(),
            framework: "qwenpaw".to_string(),
            layout: &layout,
            resource_root: dir.path().to_path_buf(),
            user_home: Some(dir.path().join("home")),
            declared_plugin_id: Some("other".to_string()),
            requested_profiles: Vec::new(),
            adapter_type: Some("plugin".to_string()),
            declared_skills: Vec::new(),
            declared_config: Vec::new(),
            declared_bundle_entry: Some(MANIFEST.to_string()),
            framework_version_req: None,
            allow_unsafe_plugin_install: false,
            no_accept_capabilities: false,
            dry_run: true,
            ops: &ops,
        };
        let err = QwenPawDriver::new()
            .read_bundle(&ctx)
            .expect_err("mismatch must be rejected");
        assert!(matches!(err, AdapterError::BundleInvalid { .. }), "{err:?}");

        ctx.declared_plugin_id = Some("tokenless".to_string());
        let bundle = QwenPawDriver::new().read_bundle(&ctx).expect("bundle");
        assert_eq!(bundle.plugin_id.as_deref(), Some("tokenless"));
        let plan = QwenPawDriver::new()
            .plan_enable(&bundle, &ctx)
            .expect("plan");
        let expected_home = dir.path().join("home").join(".qwenpaw");
        assert_eq!(
            plan.register_command.as_deref(),
            Some(
                format!(
                    "QWENPAW_WORKING_DIR={} QWENPAW_RUNTIME_ID= qwenpaw plugin install {}",
                    expected_home
                        .join("plugins/.anolisa-qwenpaw-stage-<unique>")
                        .display(),
                    dir.path().display()
                )
                .as_str()
            )
        );
        let (claim, _) = QwenPawDriver::new()
            .prepare_enable(&bundle, &ctx)
            .expect("claim");
        assert_eq!(
            plugin_dir(&claim),
            Some(expected_home.join("plugins").join("tokenless"))
        );
        std::fs::write(
            dir.path().join(MANIFEST),
            br#"{"id":"tokenless","meta":{"tool_name":"example"}}"#,
        )
        .expect("write tool plugin manifest");
        let err = QwenPawDriver::new()
            .read_bundle(&ctx)
            .expect_err("tool plugins need agent configuration outside the isolated profile");
        assert!(err.to_string().contains("agent configuration"), "{err}");
    }

    #[cfg(unix)]
    #[test]
    fn failed_publication_restores_or_reports_the_preserved_backup() {
        use crate::adapter::driver::{CliOutput, EnableProgress};
        use std::cell::Cell;
        use std::rc::Rc;

        struct FaultOps {
            staged: PathBuf,
            destination: PathBuf,
            competitor: bool,
            publication_journaled: Rc<Cell<bool>>,
        }
        impl AdapterOps for FaultOps {
            fn run_framework_cli(&self, _: FrameworkCommand) -> Result<CliOutput, AdapterError> {
                Ok(CliOutput {
                    status: Some(0),
                    timed_out: false,
                    stdout: String::new(),
                    stderr: String::new(),
                })
            }
            fn copy_tree(&self, _: &Path, _: &Path) -> Result<(), AdapterError> {
                unreachable!()
            }
            fn copy_file(&self, _: &Path, _: &Path) -> Result<(), AdapterError> {
                unreachable!()
            }
            fn remove_tree(&self, _: &Path) -> Result<bool, AdapterError> {
                unreachable!()
            }
            fn create_symlink(&self, _: &Path, _: &Path) -> Result<(), AdapterError> {
                unreachable!()
            }
            fn create_private_dir(
                &self,
                parent: &Path,
                prefix: &str,
            ) -> Result<PathBuf, AdapterError> {
                tempfile::Builder::new()
                    .prefix(prefix)
                    .tempdir_in(parent)
                    .map(tempfile::TempDir::keep)
                    .map_err(|source| AdapterError::Io {
                        path: parent.to_path_buf(),
                        source,
                    })
            }
            fn remove_path(&self, path: &Path) -> Result<bool, AdapterError> {
                std::fs::remove_dir(path)
                    .map(|()| true)
                    .map_err(|source| AdapterError::Io {
                        path: path.to_path_buf(),
                        source,
                    })
            }
            fn rename_dir_noreplace(&self, source: &Path, dest: &Path) -> Result<(), AdapterError> {
                assert!(
                    self.publication_journaled.get(),
                    "publication uncertainty must be persisted before any live rename"
                );
                if source == self.staged {
                    if self.competitor {
                        std::fs::create_dir(&self.destination).unwrap();
                        std::fs::write(self.destination.join("foreign"), b"new data").unwrap();
                    }
                    return Err(AdapterError::Io {
                        path: dest.to_path_buf(),
                        source: std::io::Error::other("injected publication failure"),
                    });
                }
                super::super::link_transaction::rename(source, dest, false).map_err(|source| {
                    AdapterError::Io {
                        path: dest.to_path_buf(),
                        source,
                    }
                })
            }
            fn write_file(&self, path: &Path, contents: &[u8]) -> Result<(), AdapterError> {
                std::fs::write(path, contents).map_err(|source| AdapterError::Io {
                    path: path.to_path_buf(),
                    source,
                })
            }
            fn read_file(&self, path: &Path) -> Result<Option<Vec<u8>>, AdapterError> {
                match std::fs::read(path) {
                    Ok(bytes) => Ok(Some(bytes)),
                    Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(None),
                    Err(source) => Err(AdapterError::Io {
                        path: path.to_path_buf(),
                        source,
                    }),
                }
            }
        }
        struct Recorder {
            original: PathBuf,
            journal: Option<AdapterClaim>,
            publication_journaled: Rc<Cell<bool>>,
        }
        impl EnableProgress for Recorder {
            fn persist_claim(&mut self, claim: &AdapterClaim) -> Result<(), AdapterError> {
                assert!(
                    self.original.join("user-data").is_file(),
                    "journal precedes the move"
                );
                if matches!(
                    &claim.driver_payload,
                    DriverPayload::QwenPaw(payload) if !payload.never_published
                ) {
                    self.publication_journaled.set(true);
                }
                self.journal = Some(claim.clone());
                Ok(())
            }
        }

        let _env = EnvGuard::acquire();
        for competitor in [false, true] {
            let temp = tempfile::tempdir().unwrap();
            let user_home = temp.path().join("user");
            let home = user_home.join(".qwenpaw");
            let parent = home.join("plugins");
            let target = parent.join("tokenless");
            let staging = parent.join(".stage");
            let staged = staging.join("plugins/tokenless");
            let source = temp.path().join("bundle");
            std::fs::create_dir_all(&staged).unwrap();
            std::fs::create_dir_all(&target).unwrap();
            std::fs::create_dir_all(&source).unwrap();
            for (file, bytes) in [
                (MANIFEST, br#"{"id":"tokenless"}"#.as_slice()),
                ("plugin.py", b"plugin".as_slice()),
                ("requirements.txt", b"requirements".as_slice()),
            ] {
                std::fs::write(source.join(file), bytes).unwrap();
                std::fs::write(staged.join(file), bytes).unwrap();
            }
            let publication_journaled = Rc::new(Cell::new(false));
            let ops = FaultOps {
                staged,
                destination: target.clone(),
                competitor,
                publication_journaled: Rc::clone(&publication_journaled),
            };
            let layout = anolisa_platform::fs_layout::FsLayout::user(user_home.clone());
            let ctx = DriverCtx {
                component: "tokenless".into(),
                framework: "qwenpaw".into(),
                layout: &layout,
                resource_root: source.clone(),
                user_home: Some(user_home),
                declared_plugin_id: None,
                requested_profiles: Vec::new(),
                adapter_type: None,
                declared_skills: Vec::new(),
                declared_config: Vec::new(),
                declared_bundle_entry: None,
                framework_version_req: None,
                allow_unsafe_plugin_install: false,
                no_accept_capabilities: false,
                dry_run: false,
                ops: &ops,
            };
            let bundle = AdapterBundle {
                resource_root: source,
                plugin_id: Some("tokenless".into()),
            };
            let (mut claim, _) = QwenPawDriver::new().prepare_enable(&bundle, &ctx).unwrap();
            std::fs::write(target.join(OWNER_MARKER), ownership_token(&claim).unwrap()).unwrap();
            std::fs::write(target.join("user-data"), b"old data").unwrap();
            let mut progress = Recorder {
                original: target.clone(),
                journal: None,
                publication_journaled,
            };
            let error = install_from_private_profile(
                &mut claim,
                &ctx,
                &home,
                "tokenless",
                &staging,
                &mut progress,
            )
            .expect_err("publication is fault-injected");
            let journal = progress
                .journal
                .expect("backup location was persisted before the move");
            let backup = journal
                .resources
                .iter()
                .find_map(|resource| match &resource.kind {
                    ClaimResourceKind::ExternalPath { path }
                        if resource.purpose == BACKUP_PURPOSE =>
                    {
                        Some(path)
                    }
                    _ => None,
                })
                .expect("backup resource");
            if competitor {
                assert_eq!(std::fs::read(target.join("foreign")).unwrap(), b"new data");
                assert_eq!(
                    std::fs::read(backup.join("user-data")).unwrap(),
                    b"old data"
                );
                assert!(error.to_string().contains(&backup.display().to_string()));
                assert!(
                    claim
                        .resources
                        .iter()
                        .any(|resource| resource.purpose == BACKUP_PURPOSE)
                );
            } else {
                assert_eq!(
                    std::fs::read(target.join("user-data")).unwrap(),
                    b"old data"
                );
                assert!(error.to_string().contains("previous plugin was restored"));
                assert!(
                    !claim
                        .resources
                        .iter()
                        .any(|resource| resource.purpose == BACKUP_PURPOSE)
                );
            }
        }
    }
}
