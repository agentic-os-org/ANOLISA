//! Application orchestration for CLI self-update.

use std::path::{Path, PathBuf};

use serde::Serialize;

use anolisa_core::central_log::{CentralLog, LogKind, LogRecord, LogStatus, Severity};
use anolisa_core::execution::{CommandOutcome, CommandOutcomeStatus, ExecutionIntent};
use anolisa_core::self_update::{self as core_self_update, ProgressFn};
use anolisa_core::transaction::mint_operation_id;
use anolisa_platform::pkg_query::{PackageQuery, PackageQueryError};
use anolisa_platform::pkg_transaction::{PackageTransaction, PackageTransactionError};
use anolisa_platform::privilege;
use anolisa_platform::rpm_query::RpmPackageQuery;
use anolisa_platform::rpm_transaction::RpmTransaction;

use crate::commands::common;
use crate::commands::telemetry::application::write_unit_file;
use crate::context::CliContext;
use crate::response::CliError;

use super::super::now_iso8601;

/// Typed input for one CLI self-update request.
pub(crate) struct SelfUpdateRequest<'a> {
    /// Manifest endpoint selected by the existing environment contract.
    pub(crate) endpoint_url: &'a str,
    /// Version of the currently running CLI binary.
    pub(crate) current_version: &'a str,
    /// Selects read-only preview or state-changing application.
    pub(crate) intent: ExecutionIntent,
}

/// Typed postcondition reported by an applied CLI self-update.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum SelfUpdateChange {
    /// The standalone CLI binary was replaced.
    BinaryReplaced {
        /// Version running before replacement.
        from: String,
        /// Release version installed by the binary updater.
        to: String,
    },
    /// Updating the RPM-owned CLI was delegated to the package manager.
    RpmUpdateDelegated {
        /// Owning RPM package.
        package: String,
        /// Installed version observed before the transaction.
        before_version: Option<String>,
        /// Installed version observed after the transaction.
        after_version: Option<String>,
    },
}

/// Applied self-update facts needed by the compatibility renderer and audit.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum SelfUpdateApplied {
    /// The standalone binary updater completed.
    Binary {
        /// Version running before replacement.
        from: String,
        /// Release version installed by the binary updater.
        to: String,
    },
    /// The package manager accepted the RPM-owned update request.
    RpmPackage {
        /// Version running before delegation.
        from: String,
        /// Version advertised by the release manifest.
        to: String,
        /// Owning RPM package.
        package: String,
        /// Installed version observed before the transaction.
        before_version: Option<String>,
        /// Installed version observed after the transaction.
        after_version: Option<String>,
    },
}

impl SelfUpdateApplied {
    fn change(&self) -> SelfUpdateChange {
        match self {
            Self::Binary { from, to } => SelfUpdateChange::BinaryReplaced {
                from: from.clone(),
                to: to.clone(),
            },
            Self::RpmPackage {
                package,
                before_version,
                after_version,
                ..
            } => SelfUpdateChange::RpmUpdateDelegated {
                package: package.clone(),
                before_version: before_version.clone(),
                after_version: after_version.clone(),
            },
        }
    }
}

/// Typed application result separating no-op, preview, and applied states.
#[derive(Debug)]
pub(crate) enum SelfUpdateApplicationOutcome {
    /// The running CLI already matches the latest manifest version.
    AlreadyLatest {
        /// Version shared by the running CLI and release manifest.
        version: String,
    },
    /// A newer release exists, but Plan intent authorizes no effects.
    Preview {
        /// Version currently running.
        from: String,
        /// Version advertised by the release manifest.
        to: String,
    },
    /// One binary or RPM apply path completed.
    Applied {
        /// Command-specific facts needed by the existing renderer.
        result: SelfUpdateApplied,
        /// Completed outcome with the durable audit ID when one was written.
        outcome: CommandOutcome<SelfUpdateChange>,
    },
}

/// Terminal self-update error plus non-terminal audit warnings.
#[derive(Debug)]
pub(crate) struct SelfUpdateApplicationError {
    /// Existing CLI error returned by the failed operation.
    pub(crate) error: CliError,
    /// Audit-write diagnostics rendered before the terminal error.
    pub(crate) warnings: Vec<String>,
}

/// Runs self-update with production system dependencies.
pub(super) fn run(
    request: SelfUpdateRequest<'_>,
    ctx: &CliContext,
    on_progress: Option<&ProgressFn>,
) -> Result<SelfUpdateApplicationOutcome, Box<SelfUpdateApplicationError>> {
    let ops = SystemSelfUpdateOps::default();
    let query = RpmPackageQuery::system();
    let txn = RpmTransaction::system();
    let mut result = run_application_with_deps(
        request,
        ctx,
        &ops,
        &query,
        &txn,
        privilege::is_root(),
        on_progress,
        &now_iso8601(),
    )?;
    if let SelfUpdateApplicationOutcome::Applied {
        result: SelfUpdateApplied::Binary { .. },
        outcome,
    } = &mut result
        && let Some(cli) = ops.updated_cli.borrow().as_deref()
        && let Some(warning) = refresh_resident_telemetry(cli, ctx)
    {
        let mut warnings = outcome.warnings().to_vec();
        warnings.push(warning);
        *outcome = CommandOutcome::new(
            outcome.status().clone(),
            outcome.operation_id().map(str::to_owned),
            outcome.changes().to_vec(),
            warnings,
        );
    }
    Ok(result)
}

// Refresh only a service this installation owns and that is currently
// running; never start a stopped service or change opt-out and offline image
// state.
fn refresh_resident_telemetry(cli: &Path, ctx: &CliContext) -> Option<String> {
    refresh_resident_telemetry_with(
        cli,
        ctx,
        privilege::is_root(),
        Path::new(anolisa_core::DISABLE_MARKER_PATH).exists(),
        std::process::Command::output,
    )
}

fn refresh_resident_telemetry_with(
    cli: &Path,
    ctx: &CliContext,
    is_root: bool,
    disabled: bool,
    mut execute: impl FnMut(&mut std::process::Command) -> std::io::Result<std::process::Output>,
) -> Option<String> {
    use std::process::Command;
    if !is_root || disabled {
        return None;
    }
    let active = execute(Command::new("systemctl").args([
        "is-active",
        "--quiet",
        "anolisa-telemetry.service",
    ]))
    .ok()?;
    if !active.status.success() {
        // The service is stopped or failed: nothing to restart, but a
        // CLI-only update may have just retired the worker the unit points
        // at, which would leave the next start executing a missing binary.
        // Repair only that reference; never start the service here.
        return repair_dangling_worker_unit(cli, ctx, &mut execute);
    }
    let unit = execute(Command::new("systemctl").args([
        "show",
        "anolisa-telemetry.service",
        "--property=ExecStart",
        "--value",
    ]));
    let unit = match unit {
        Ok(unit) if unit.status.success() => unit,
        _ => return Some("CLI updated, but telemetry service ownership could not be checked; run `anolisa telemetry enable` if this installation owns the service".to_string()),
    };
    let unit = String::from_utf8_lossy(&unit.stdout);
    let worker = cli.with_file_name("anolisa-telemetry");
    if !unit.contains(&format!("path={} ;", cli.display()))
        && !unit.contains(&format!("path={} ;", worker.display()))
    {
        return None;
    }
    let mut command = Command::new(cli);
    command.args(["--install-mode", "system"]);
    if let Some(prefix) = &ctx.prefix {
        command.arg("--prefix").arg(prefix);
    }
    command.args(["telemetry", "enable"]);
    match execute(&mut command) {
        Ok(output) if output.status.success() && output.stderr.is_empty() => None,
        Ok(output) => Some(format!(
            "CLI updated, but telemetry refresh needs attention ({}): {}; run `anolisa telemetry enable`",
            output.status,
            String::from_utf8_lossy(&output.stderr).trim()
        )),
        Err(error) => Some(format!(
            "CLI updated, but telemetry refresh failed: {error}; run `anolisa telemetry enable`"
        )),
    }
}

/// Repair a unit left pointing at the retired sibling worker while the
/// service was down.
///
/// A CLI-only update removes `anolisa-telemetry` beside the CLI. When the
/// service is not running, the restart branch above never runs, so the
/// unit's `ExecStart` would keep naming the deleted binary and the next
/// start would fail in a way `Restart=on-failure` cannot recover from. The
/// unit is rewritten through the same template `telemetry enable` uses (with
/// the worker gone it renders the CLI fallback verbs) and the manager is
/// reloaded so the cached unit is replaced. Nothing is started, restarted,
/// or enabled: a stopped service stays stopped, and the opt-out state is
/// untouched.
fn repair_dangling_worker_unit(
    cli: &Path,
    ctx: &CliContext,
    execute: &mut impl FnMut(&mut std::process::Command) -> std::io::Result<std::process::Output>,
) -> Option<String> {
    use std::process::Command;
    const RUN_ENABLE: &str = "run `anolisa telemetry enable` to repoint the telemetry unit";
    // A service that is not running and whose worker still exists is intact
    // (the normal stopped state of a dual-binary install); a unit naming a
    // different installation is not ours to touch.
    let unit = execute(Command::new("systemctl").args([
        "show",
        "anolisa-telemetry.service",
        "--property=ExecStart",
        "--value",
    ]));
    let unit = match unit {
        Ok(unit) if unit.status.success() => unit,
        // Without manager output there is no evidence of a dangling
        // reference, and the service is down, so there is nothing to repair.
        _ => return None,
    };
    let unit = String::from_utf8_lossy(&unit.stdout);
    let worker = cli.with_file_name("anolisa-telemetry");
    if !unit.contains(&format!("path={} ;", worker.display())) || worker.exists() {
        return None;
    }
    if let Err(error) = write_unit_file("anolisa update self", ctx, || Ok(cli.to_path_buf())) {
        return Some(format!(
            "CLI updated, but the telemetry unit still references the retired worker ({error}); {RUN_ENABLE}"
        ));
    }
    match execute(Command::new("systemctl").arg("daemon-reload")) {
        Ok(output) if output.status.success() => None,
        Ok(output) => Some(format!(
            "CLI updated, but systemctl daemon-reload failed ({}); {RUN_ENABLE}",
            output.status
        )),
        Err(error) => Some(format!(
            "CLI updated, but systemctl daemon-reload failed: {error}; {RUN_ENABLE}"
        )),
    }
}

/// Failed dependency-injected run with the evidence learned before failure.
#[derive(Debug)]
pub(crate) struct SelfUpdateFailure {
    /// Existing terminal CLI error.
    pub(crate) error: CliError,
    /// Structured facts retained for the failure audit.
    pub(crate) context: SelfUpdateFailureContext,
}

/// Structured facts accumulated before a failed self-update.
#[derive(Debug, Serialize)]
pub(crate) struct SelfUpdateFailureContext {
    pub(crate) current_version: String,
    /// A failed transaction may still move rpmdb; absent means unobserved.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) updated: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) latest_version: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) apply_mode: Option<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) package: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) rpm_version_before: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) rpm_version_after: Option<String>,
    /// Manifest endpoint reduced to the non-secret scheme and authority.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) endpoint: Option<String>,
    /// URLs removed from persisted failure text; never serialized.
    #[serde(skip)]
    pub(crate) sensitive_urls: Vec<String>,
}

impl SelfUpdateFailureContext {
    /// Starts failure tracking with only the running version and endpoint.
    pub(crate) fn new(current_version: &str, endpoint_url: &str) -> Self {
        Self {
            current_version: current_version.to_string(),
            updated: None,
            latest_version: None,
            apply_mode: None,
            package: None,
            rpm_version_before: None,
            rpm_version_after: None,
            endpoint: common::endpoint_without_credentials(endpoint_url),
            sensitive_urls: vec![endpoint_url.to_string()],
        }
    }
}

/// Effect-free or applied result returned by the dependency-injected runner.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(in crate::commands::tier1::update) enum SelfUpdateExecution {
    /// The release manifest matches the running version.
    AlreadyLatest {
        /// Version shared by the binary and manifest.
        version: String,
    },
    /// A newer version exists and Plan intent stopped before all effects.
    Preview {
        /// Version currently running.
        from: String,
        /// Version advertised by the release manifest.
        to: String,
    },
    /// One binary or package-manager update path completed.
    Applied(SelfUpdateApplied),
}

/// Host operations used by self-update application tests.
pub(crate) trait SelfUpdateOps {
    /// Fetches and compares the release manifest.
    fn check_update(
        &self,
        endpoint_url: &str,
        current_version: &str,
    ) -> Result<Option<core_self_update::ReleaseManifest>, core_self_update::SelfUpdateError>;

    /// Resolves the running executable only after Apply intent is established.
    fn resolve_current_exe(&self) -> Result<PathBuf, core_self_update::SelfUpdateError>;

    /// Applies the existing verified binary replacement path, refusing
    /// bundled contract paths that `check_contract` rejects.
    fn perform_binary_update(
        &self,
        artifact: &core_self_update::ReleaseArtifact,
        current_exe: &Path,
        on_progress: Option<&ProgressFn>,
        check_contract: &core_self_update::ContractCheck<'_>,
    ) -> Result<(), core_self_update::SelfUpdateError>;
}

#[derive(Default)]
struct SystemSelfUpdateOps {
    updated_cli: std::cell::RefCell<Option<PathBuf>>,
}

impl SelfUpdateOps for SystemSelfUpdateOps {
    fn check_update(
        &self,
        endpoint_url: &str,
        current_version: &str,
    ) -> Result<Option<core_self_update::ReleaseManifest>, core_self_update::SelfUpdateError> {
        core_self_update::check_update(endpoint_url, current_version)
    }

    fn resolve_current_exe(&self) -> Result<PathBuf, core_self_update::SelfUpdateError> {
        core_self_update::resolve_current_exe()
    }

    fn perform_binary_update(
        &self,
        artifact: &core_self_update::ReleaseArtifact,
        current_exe: &Path,
        on_progress: Option<&ProgressFn>,
        check_contract: &core_self_update::ContractCheck<'_>,
    ) -> Result<(), core_self_update::SelfUpdateError> {
        core_self_update::perform_update_checked(
            artifact,
            current_exe,
            on_progress,
            check_contract,
        )?;
        // current_exe may resolve to the deleted old mapping after the
        // replacement, so keep the verified install path instead.
        *self.updated_cli.borrow_mut() = Some(current_exe.to_path_buf());
        Ok(())
    }
}

#[allow(clippy::too_many_arguments)]
/// Runs the typed application boundary with injectable host dependencies.
pub(crate) fn run_application_with_deps(
    request: SelfUpdateRequest<'_>,
    ctx: &CliContext,
    ops: &dyn SelfUpdateOps,
    query: &dyn PackageQuery,
    txn: &dyn PackageTransaction,
    is_root: bool,
    on_progress: Option<&ProgressFn>,
    started_at: &str,
) -> Result<SelfUpdateApplicationOutcome, Box<SelfUpdateApplicationError>> {
    let execution = match run_self_update_with_deps(
        request.endpoint_url,
        request.current_version,
        request.intent,
        ops,
        query,
        txn,
        is_root,
        on_progress,
    ) {
        Ok(execution) => execution,
        Err(failure) => {
            let log_result =
                append_self_update_log(ctx, started_at, request.intent, Err(failure.as_ref()));
            return Err(Box::new(SelfUpdateApplicationError {
                error: failure.error,
                warnings: log_result.warnings,
            }));
        }
    };

    match execution {
        SelfUpdateExecution::AlreadyLatest { version } => {
            Ok(SelfUpdateApplicationOutcome::AlreadyLatest { version })
        }
        SelfUpdateExecution::Preview { from, to } => {
            Ok(SelfUpdateApplicationOutcome::Preview { from, to })
        }
        SelfUpdateExecution::Applied(result) => {
            Ok(finish_applied(ctx, started_at, request.intent, &result))
        }
    }
}

fn finish_applied(
    ctx: &CliContext,
    started_at: &str,
    intent: ExecutionIntent,
    result: &SelfUpdateApplied,
) -> SelfUpdateApplicationOutcome {
    let execution = SelfUpdateExecution::Applied(result.clone());
    let log_result = append_self_update_log(ctx, started_at, intent, Ok(&execution));
    let change = result.change();
    SelfUpdateApplicationOutcome::Applied {
        result: result.clone(),
        outcome: CommandOutcome::new(
            CommandOutcomeStatus::Completed,
            log_result.operation_id,
            vec![change],
            log_result.warnings,
        ),
    }
}

#[allow(clippy::too_many_arguments)]
/// Runs manifest selection and the chosen apply path without audit projection.
pub(crate) fn run_self_update_with_deps(
    endpoint_url: &str,
    current_version: &str,
    intent: ExecutionIntent,
    ops: &dyn SelfUpdateOps,
    query: &dyn PackageQuery,
    txn: &dyn PackageTransaction,
    is_root: bool,
    on_progress: Option<&ProgressFn>,
) -> Result<SelfUpdateExecution, Box<SelfUpdateFailure>> {
    let mut context = SelfUpdateFailureContext::new(current_version, endpoint_url);
    match run_self_update_inner(
        endpoint_url,
        current_version,
        intent,
        ops,
        query,
        txn,
        is_root,
        on_progress,
        &mut context,
    ) {
        Ok(run) => Ok(run),
        Err(error) => Err(Box::new(SelfUpdateFailure { error, context })),
    }
}

#[expect(clippy::too_many_arguments)]
fn run_self_update_inner(
    endpoint_url: &str,
    current_version: &str,
    intent: ExecutionIntent,
    ops: &dyn SelfUpdateOps,
    query: &dyn PackageQuery,
    txn: &dyn PackageTransaction,
    is_root: bool,
    on_progress: Option<&ProgressFn>,
    context: &mut SelfUpdateFailureContext,
) -> Result<SelfUpdateExecution, CliError> {
    let manifest = match ops
        .check_update(endpoint_url, current_version)
        .map_err(|error| self_update_cli_err(error, context))?
    {
        None => {
            return Ok(SelfUpdateExecution::AlreadyLatest {
                version: current_version.to_string(),
            });
        }
        Some(manifest) => manifest,
    };
    context.latest_version = Some(manifest.version.clone());

    let os = core_self_update::current_os();
    let arch = core_self_update::current_arch();
    let artifact = manifest
        .artifact_for(os, arch)
        .ok_or_else(|| core_self_update::SelfUpdateError::NoArtifact {
            os: os.to_string(),
            arch: arch.to_string(),
        })
        .map_err(|error| self_update_cli_err(error, context))?;
    context.sensitive_urls.push(artifact.url.clone());

    if intent == ExecutionIntent::Plan {
        return Ok(SelfUpdateExecution::Preview {
            from: current_version.to_string(),
            to: manifest.version,
        });
    }

    let current_exe = ops
        .resolve_current_exe()
        .map_err(|error| self_update_cli_err(error, context))?;
    let applied = if let Some(package) = rpm_owner_for_current_exe(query, &current_exe)? {
        context.apply_mode = Some("rpm_package");
        context.package = Some(package.clone());
        if !is_root {
            return Err(CliError::Runtime {
                command: "update self".to_string(),
                reason: format!(
                    "updating RPM-owned anolisa package '{package}' requires root privileges; re-run with sudo: `sudo anolisa update self`"
                ),
            });
        }
        let before_version = installed_package_version_best_effort(query, &package);
        context.rpm_version_before = before_version.clone();
        if let Err(err) = txn.update(&[package.as_str()]) {
            context.rpm_version_after = installed_package_version_best_effort(query, &package);
            context.updated = match (&context.rpm_version_before, &context.rpm_version_after) {
                (Some(before), Some(after)) => Some(before != after),
                _ => None,
            };
            return Err(txn_err(err, "update self"));
        }
        let after_version = installed_package_version_best_effort(query, &package);
        SelfUpdateApplied::RpmPackage {
            from: current_version.to_string(),
            to: manifest.version,
            package,
            before_version,
            after_version,
        }
    } else {
        context.apply_mode = Some("binary");
        let check_contract = |_: &str, path: &Path| refuse_rpm_owned_contract(query, path);
        ops.perform_binary_update(artifact, &current_exe, on_progress, &check_contract)
            .map_err(|error| self_update_cli_err(error, context))?;
        SelfUpdateApplied::Binary {
            from: current_version.to_string(),
            to: manifest.version,
        }
    };

    Ok(SelfUpdateExecution::Applied(applied))
}

fn txn_err(err: PackageTransactionError, command: &str) -> CliError {
    match err {
        PackageTransactionError::CommandMissing { .. } => CliError::Runtime {
            command: command.to_string(),
            reason: "RPM transaction tool not found: cannot update an RPM-owned package. Install yum or dnf and retry".to_string(),
        },
        PackageTransactionError::PermissionDenied { command: bin } => {
            common::package_permission_error(command, &bin, "update")
        }
        PackageTransactionError::TransactionFailed { code, stderr, .. } => {
            common::package_transaction_failed_error(command, "update", code, &stderr)
        }
    }
}

fn installed_package_version_best_effort(
    query: &dyn PackageQuery,
    package: &str,
) -> Option<String> {
    query
        .query_installed(package)
        .ok()
        .flatten()
        .map(|info| info.version.to_string())
}

fn self_update_cli_err(
    error: core_self_update::SelfUpdateError,
    context: &SelfUpdateFailureContext,
) -> CliError {
    CliError::Runtime {
        command: "update self".to_string(),
        // The terminal reason gets the same URL hygiene the audit channel
        // applies (see append_self_update_log): FetchManifest's Display
        // embeds the full manifest endpoint, and an ANOLISA_UPDATE_URL
        // internal mirror can carry credentials in it. `update self`
        // renders this CliError verbatim on stderr.
        reason: common::redact_known_urls(&error.to_string(), &context.sensitive_urls),
    }
}

/// Refuse to overwrite a bundled contract that an RPM package owns.
///
/// Older component packages shipped these contracts themselves; erasing such
/// a package later would delete a contract the binary update installed. This
/// mirrors the quickstart installer's preflight for the same paths.
pub(in crate::commands::tier1::update) fn refuse_rpm_owned_contract(
    query: &dyn PackageQuery,
    path: &Path,
) -> Result<(), String> {
    let capability = path
        .to_str()
        .ok_or_else(|| "the contract path is not valid UTF-8".to_string())?;
    match query.what_provides_installed(capability) {
        Ok(packages) if packages.is_empty() => Ok(()),
        Ok(packages) => Err(format!(
            "it is owned by RPM package {}; upgrade that package before updating the CLI",
            packages.join(", ")
        )),
        Err(PackageQueryError::CommandMissing { .. }) => Ok(()),
        Err(error) => Err(format!("cannot determine whether it is RPM-owned: {error}")),
    }
}

fn rpm_owner_for_current_exe(
    query: &dyn PackageQuery,
    current_exe: &Path,
) -> Result<Option<String>, CliError> {
    let capability = current_exe.to_str().ok_or_else(|| CliError::Runtime {
        command: "update self".to_string(),
        reason: format!(
            "current executable path is not valid UTF-8: {}",
            current_exe.display()
        ),
    })?;

    match query.what_provides_installed(capability) {
        Ok(packages) => match packages.as_slice() {
            [] => Ok(None),
            [package] => Ok(Some(package.clone())),
            _ => Err(CliError::Runtime {
                command: "update self".to_string(),
                reason: format!(
                    "current executable '{}' is provided by multiple RPM packages ({}); refusing to choose one for self-update",
                    current_exe.display(),
                    packages.join(", ")
                ),
            }),
        },
        Err(PackageQueryError::CommandMissing { .. }) => Ok(None),
        Err(error) => Err(CliError::Runtime {
            command: "update self".to_string(),
            reason: format!(
                "cannot determine whether current executable '{}' is RPM-owned: {error}",
                current_exe.display()
            ),
        }),
    }
}

#[derive(Serialize)]
struct SelfUpdateAuditDetails {
    current_version: String,
    latest_version: String,
    update_available: bool,
    updated: bool,
    apply_mode: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    package: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    rpm_version_before: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    rpm_version_after: Option<String>,
}

fn build_audit_details(execution: &SelfUpdateExecution) -> SelfUpdateAuditDetails {
    let (
        current_version,
        latest_version,
        update_available,
        updated,
        apply_mode,
        package,
        rpm_version_before,
        rpm_version_after,
    ) = match execution {
        SelfUpdateExecution::AlreadyLatest { version } => (
            version.clone(),
            version.clone(),
            false,
            false,
            "none",
            None,
            None,
            None,
        ),
        SelfUpdateExecution::Preview { from, to } => (
            from.clone(),
            to.clone(),
            true,
            false,
            "none",
            None,
            None,
            None,
        ),
        SelfUpdateExecution::Applied(SelfUpdateApplied::Binary { from, to }) => (
            from.clone(),
            to.clone(),
            true,
            true,
            "binary",
            None,
            None,
            None,
        ),
        SelfUpdateExecution::Applied(SelfUpdateApplied::RpmPackage {
            from,
            to,
            package,
            before_version,
            after_version,
        }) => (
            from.clone(),
            to.clone(),
            true,
            before_version
                .as_ref()
                .zip(after_version.as_ref())
                .is_some_and(|(before, after)| before != after),
            "rpm_package",
            Some(package.clone()),
            before_version.clone(),
            after_version.clone(),
        ),
    };

    SelfUpdateAuditDetails {
        current_version,
        latest_version,
        update_available,
        updated,
        apply_mode,
        package,
        rpm_version_before,
        rpm_version_after,
    }
}

#[derive(Default)]
/// Result of the best-effort central-log append.
pub(crate) struct SelfUpdateLogResult {
    /// Durable ID only when the central-log append succeeded.
    pub(crate) operation_id: Option<String>,
    /// Non-terminal audit diagnostics emitted by the command renderer.
    pub(crate) warnings: Vec<String>,
}

/// Appends one applied or failed self-update audit unless intent is Plan.
pub(crate) fn append_self_update_log(
    ctx: &CliContext,
    started_at: &str,
    intent: ExecutionIntent,
    outcome: Result<&SelfUpdateExecution, &SelfUpdateFailure>,
) -> SelfUpdateLogResult {
    if intent == ExecutionIntent::Plan {
        return SelfUpdateLogResult::default();
    }

    let (severity, status, message, objects, details) = match outcome {
        Ok(execution) => {
            let data = build_audit_details(execution);
            let (message, objects) = match execution {
                SelfUpdateExecution::AlreadyLatest { .. } | SelfUpdateExecution::Preview { .. } => {
                    return SelfUpdateLogResult::default();
                }
                SelfUpdateExecution::Applied(SelfUpdateApplied::Binary { .. }) => (
                    format!(
                        "updated the anolisa CLI binary {} → {}",
                        data.current_version, data.latest_version
                    ),
                    Vec::new(),
                ),
                SelfUpdateExecution::Applied(SelfUpdateApplied::RpmPackage {
                    package,
                    before_version,
                    after_version,
                    ..
                }) => (
                    format!(
                        "delegated the anolisa CLI self-update to dnf package '{package}'; \
                         installed RPM version {} → {} (release manifest advertises {})",
                        before_version.as_deref().unwrap_or("unknown"),
                        after_version.as_deref().unwrap_or("unconfirmed"),
                        data.latest_version,
                    ),
                    vec![package.clone()],
                ),
            };
            (
                Severity::Info,
                LogStatus::Ok,
                message,
                objects,
                serde_json::to_value(&data).unwrap_or_default(),
            )
        }
        Err(failure) => (
            Severity::Error,
            LogStatus::Failed,
            format!(
                "anolisa CLI self-update failed: {}",
                common::redact_known_urls(&failure.error.reason(), &failure.context.sensitive_urls)
            ),
            failure.context.package.clone().into_iter().collect(),
            serde_json::to_value(&failure.context).unwrap_or_default(),
        ),
    };

    let operation_id = mint_operation_id("update-self");
    let layout = common::resolve_layout(ctx);
    let log = CentralLog::open(layout.central_log.clone());
    let record = LogRecord {
        kind: LogKind::Operation,
        operation_id: Some(operation_id.clone()),
        command: "update self".to_string(),
        source: "anolisa-cli".to_string(),
        component: None,
        severity,
        message,
        actor: "cli".to_string(),
        install_mode: Some(ctx.install_mode.as_str().to_string()),
        started_at: started_at.to_string(),
        finished_at: Some(now_iso8601()),
        status: Some(status),
        objects,
        backup_ids: Vec::new(),
        warnings: Vec::new(),
        details,
    };
    match log.append(&record) {
        Ok(()) => SelfUpdateLogResult {
            operation_id: Some(operation_id),
            warnings: Vec::new(),
        },
        Err(error) => SelfUpdateLogResult {
            operation_id: None,
            warnings: vec![format!("failed to write central log: {error}")],
        },
    }
}

#[cfg(all(test, unix))]
mod telemetry_refresh_tests {
    use super::*;
    use std::os::unix::process::ExitStatusExt;
    use std::process::{Command, Output};

    fn output(code: i32, stdout: &str, stderr: &str) -> Output {
        Output {
            status: std::process::ExitStatus::from_raw(code << 8),
            stdout: stdout.as_bytes().to_vec(),
            stderr: stderr.as_bytes().to_vec(),
        }
    }

    #[test]
    fn refresh_uses_saved_install_path_and_only_restarts_its_own_active_service() {
        let sandbox = crate::test_support::TestSandbox::new();
        let ctx = sandbox.context(crate::context::InstallMode::System);
        let cli = Path::new("/opt/anolisa/bin/anolisa");
        for owned in [
            cli,
            Path::new("/opt/anolisa/bin/anolisa-telemetry"),
            Path::new("/other/bin/anolisa"),
        ] {
            let mut calls = Vec::new();
            let result = refresh_resident_telemetry_with(cli, &ctx, true, false, |command| {
                calls.push(command.get_program().to_os_string());
                match calls.len() {
                    1 => Ok(output(0, "", "")),
                    2 => Ok(output(
                        0,
                        &format!("{{ path={} ; argv[]=... }}", owned.display()),
                        "",
                    )),
                    3 => {
                        assert_eq!(command.get_program(), cli);
                        assert!(command.get_args().any(|arg| arg == "enable"));
                        Ok(output(0, "", ""))
                    }
                    _ => panic!("unexpected command"),
                }
            });
            assert!(result.is_none());
            assert_eq!(
                calls.len(),
                if owned == Path::new("/other/bin/anolisa") {
                    2
                } else {
                    3
                }
            );
        }
    }

    #[test]
    fn refresh_preserves_opt_out_and_inactive_services_and_reports_restart_failures() {
        let sandbox = crate::test_support::TestSandbox::new();
        let ctx = sandbox.context(crate::context::InstallMode::System);
        let cli = Path::new("/opt/anolisa/bin/anolisa");
        for (is_root, disabled) in [(false, false), (true, true)] {
            assert!(
                refresh_resident_telemetry_with(cli, &ctx, is_root, disabled, |_| panic!(
                    "must not run"
                ))
                .is_none()
            );
        }
        assert!(
            refresh_resident_telemetry_with(cli, &ctx, true, false, |_| Ok(output(3, "", "")))
                .is_none()
        );
        let mut calls = 0;
        let warning = refresh_resident_telemetry_with(cli, &ctx, true, false, |_: &mut Command| {
            calls += 1;
            Ok(match calls {
                1 => output(0, "", ""),
                2 => output(0, "{ path=/opt/anolisa/bin/anolisa ; argv[]=... }", ""),
                _ => output(1, "", "restart failed"),
            })
        })
        .unwrap();
        assert!(warning.contains("restart failed"));
        assert!(warning.contains("CLI updated"));
    }

    #[test]
    fn repair_retargets_a_dangling_worker_unit_without_starting_anything() {
        let sandbox = crate::test_support::TestSandbox::new();
        let ctx = sandbox.context(crate::context::InstallMode::System);
        // The updated CLI exists; a CLI-only update retired its sibling
        // worker while the service was down, so the unit is dangling.
        let cli = sandbox.root().join("bin/anolisa");
        std::fs::create_dir_all(cli.parent().unwrap()).unwrap();
        std::fs::write(&cli, "#!/bin/sh\n").unwrap();
        let worker_path = format!(
            "{{ path={} ; argv[]=... }}",
            cli.with_file_name("anolisa-telemetry").display()
        );
        let mut calls = Vec::new();
        let result = refresh_resident_telemetry_with(&cli, &ctx, true, false, |command| {
            calls.push(command.get_program().to_os_string());
            match calls.len() {
                1 => Ok(output(3, "", "")), // is-active: stopped
                2 => Ok(output(0, &worker_path, "")),
                3 => {
                    // Reload the manager so the cached unit is replaced; the
                    // service must never be started or restarted here.
                    assert!(command.get_args().any(|arg| arg == "daemon-reload"));
                    Ok(output(0, "", ""))
                }
                _ => panic!("unexpected command"),
            }
        });
        assert!(result.is_none());
        assert_eq!(calls.len(), 3);
        let unit = std::fs::read_to_string(
            ctx.layout()
                .systemd_unit_dir
                .join("anolisa-telemetry.service"),
        )
        .unwrap();
        // With the worker gone, the rewrite falls back to the CLI verbs.
        assert!(
            unit.contains(&format!(
                "ExecStart=\"{}\" telemetry upload --loop",
                cli.display()
            )),
            "unit was not retargeted to the CLI fallback: {unit}"
        );
    }

    #[test]
    fn repair_leaves_a_stopped_service_with_its_worker_untouched() {
        let sandbox = crate::test_support::TestSandbox::new();
        let ctx = sandbox.context(crate::context::InstallMode::System);
        let cli = sandbox.root().join("bin/anolisa");
        std::fs::create_dir_all(cli.parent().unwrap()).unwrap();
        std::fs::write(&cli, "#!/bin/sh\n").unwrap();
        // The worker is still present (a normal stopped dual-binary install)
        // and the unit is owned by this installation: nothing to repair.
        let worker = cli.with_file_name("anolisa-telemetry");
        std::fs::write(&worker, "#!/bin/sh\n").unwrap();
        let worker_path = format!("{{ path={} ; argv[]=... }}", worker.display());
        let mut calls = 0;
        let result = refresh_resident_telemetry_with(&cli, &ctx, true, false, |_: &mut Command| {
            calls += 1;
            Ok(match calls {
                1 => output(3, "", ""), // is-active: stopped
                2 => output(0, &worker_path, ""),
                _ => panic!("unexpected command"),
            })
        });
        assert!(result.is_none());
        assert!(
            !ctx.layout()
                .systemd_unit_dir
                .join("anolisa-telemetry.service")
                .exists()
        );
    }

    #[test]
    fn repair_reports_a_failed_daemon_reload_after_the_rewrite() {
        let sandbox = crate::test_support::TestSandbox::new();
        let ctx = sandbox.context(crate::context::InstallMode::System);
        let cli = sandbox.root().join("bin/anolisa");
        std::fs::create_dir_all(cli.parent().unwrap()).unwrap();
        std::fs::write(&cli, "#!/bin/sh\n").unwrap();
        let worker_path = format!(
            "{{ path={} ; argv[]=... }}",
            cli.with_file_name("anolisa-telemetry").display()
        );
        let mut calls = 0;
        let warning =
            refresh_resident_telemetry_with(&cli, &ctx, true, false, |_: &mut Command| {
                calls += 1;
                Ok(match calls {
                    1 => output(3, "", ""),
                    2 => output(0, &worker_path, ""),
                    _ => output(1, "", ""), // daemon-reload fails
                })
            })
            .unwrap();
        assert!(warning.contains("daemon-reload failed"));
        assert!(warning.contains("anolisa telemetry enable"));
    }
}
