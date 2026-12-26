//! Transactional extension preflight, consent commit, update, recovery, and uninstall.

use std::collections::BTreeSet;
use std::fmt;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

use chrono::Utc;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use super::git::{GitMaterializer, GitSourceError};
use super::manifest::{parse_manifest, ParsedManifest};
use super::source::{
    canonical_local_source, content_digest, copy_package_tree, write_metadata,
    ManagedInstallationMetadata, ManagedSourceKind, SourceError, StoreLock, StorePaths,
    PAYLOAD_DIR, ROLLBACK_DIR, STAGING_DIR,
};
use super::state::{self, SourceSelection, SourceSelectionRecord};
use super::EXTENSION_CONFIG_FILENAME;

const OPERATION_SCHEMA_VERSION: u32 = 1;
const INSTALLATION_SCHEMA_VERSION: u32 = 1;
pub(crate) const STORE_LOCK_TIMEOUT: Duration = Duration::from_secs(5);
const OPERATION_TTL_MINUTES: i64 = 30;
const CONSENT_POLICY_VERSION: u32 = 1;

mod prepare;
mod support;
mod transaction;

#[cfg(test)]
use support::read_installation_metadata;
pub use support::InstallerError;
use support::{validate_operation_id, write_json_atomic};
pub(in crate::extension) use transaction::read_operation;

/// Lifecycle action represented by a prepared operation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum OperationAction {
    /// Copy a validated local package into the managed store.
    Install,
    /// Link a validated local package from the managed store.
    Link,
    /// Replace an existing Git HTTPS installation from the same source identity.
    Update,
}

/// Reviewable result returned before an installation may mutate the catalog.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct ExtensionPreflight {
    /// Opaque operation identity used by commit or cancel.
    pub operation_id: String,
    /// Prepared lifecycle action.
    pub action: OperationAction,
    /// Validated package identity.
    pub name: String,
    /// Validated package version.
    pub version: String,
    /// Canonical source kind.
    pub source_kind: ManagedSourceKind,
    /// Canonical local source path.
    pub source_identity: String,
    /// Requested Git ref for Git HTTPS sources.
    pub requested_ref: Option<String>,
    /// Resolved immutable Git revision for Git HTTPS sources.
    pub resolved_revision: Option<String>,
    /// Version currently installed before an update.
    pub previous_version: Option<String>,
    /// Revision currently installed before an update.
    pub previous_revision: Option<String>,
    /// Content digest currently installed before an update.
    pub previous_content_digest: Option<String>,
    /// Capability fingerprint currently installed before an update.
    pub previous_capability_fingerprint: Option<String>,
    /// Digest of the prepared payload.
    pub content_digest: String,
    /// Security projection the user must consent to.
    pub capability_fingerprint: String,
    /// Canonical capability IDs represented by the fingerprint.
    pub capabilities: Vec<String>,
    /// Capability IDs introduced by this operation.
    pub capabilities_added: Vec<String>,
    /// Capability IDs removed by this operation.
    pub capabilities_removed: Vec<String>,
    /// Whether any capability projection changed, including same-ID modifications.
    pub capability_fingerprint_changed: bool,
    /// Whether the security projection changed and requires fresh consent.
    pub consent_required: bool,
    /// Whether version, revision, digest, or fingerprint differs from the installation.
    pub changed: bool,
    /// Non-fatal manifest diagnostics visible during consent.
    pub diagnostics: Vec<super::ExtensionDiagnostic>,
    /// Structured security categories shown before consent.
    pub risk_summary: CapabilityRiskSummary,
    /// Desired state expected after commit.
    pub expected_desired_state: String,
    /// Effective state remains unchanged until the activation boundary.
    pub expected_effective_state: String,
    /// Expected activation boundary after commit.
    pub expected_activation: String,
    /// Earlier consent record reused when fresh consent is unnecessary.
    pub reused_consent_reference: Option<String>,
}

/// Reviewable risk categories bound to one capability fingerprint.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields, rename_all = "snake_case")]
pub struct CapabilityRiskSummary {
    /// Hooks, MCP processes, commands, arguments, and host executables.
    pub execution: Vec<String>,
    /// Skills, contexts, and agent prompt contributions.
    pub instruction: Vec<String>,
    /// Agent tool, skill, and MCP requests.
    pub authorization: Vec<String>,
    /// Setting schema and child-process setting injection targets.
    pub credential: Vec<String>,
    /// Package and workspace path references.
    pub filesystem: Vec<String>,
}

/// Successful committed lifecycle mutation.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub struct ExtensionMutationResult {
    /// Completed operation identity.
    pub operation_id: String,
    /// Mutation action.
    pub action: String,
    /// Affected package identity.
    pub name: String,
    /// Installed version when applicable.
    pub version: Option<String>,
    /// Materialized source kind.
    pub source_kind: ManagedSourceKind,
    /// Canonical source identity committed by the mutation.
    pub source_identity: String,
    /// Resolved Git revision when applicable.
    pub resolved_revision: Option<String>,
    /// Committed package digest.
    pub content_digest: String,
    /// Committed capability security fingerprint.
    pub capability_fingerprint: String,
    /// Whether the operation replaced package content.
    pub changed: bool,
    /// Activation boundary for the catalog mutation.
    pub activation: String,
    /// Consent record authorizing this result.
    pub consent_reference: String,
    /// Acceptance time when this operation obtained fresh consent.
    pub consent_accepted_at: Option<chrono::DateTime<Utc>>,
    /// Consent policy version bound to the record.
    pub consent_policy_version: u32,
    /// Earlier record reused when this operation did not need fresh consent.
    pub reused_consent_reference: Option<String>,
    /// Risk categories bound to the accepted fingerprint.
    pub risk_summary: CapabilityRiskSummary,
}

/// Owns transactional changes to one managed extension store.
#[derive(Debug, Clone)]
pub struct ExtensionInstaller {
    store: StorePaths,
    state_dir_override: Option<PathBuf>,
    git_materializer: GitMaterializer,
}

impl ExtensionInstaller {
    /// Creates an installer for the current user's extension and state roots.
    pub fn for_current_user() -> Result<Self, InstallerError> {
        Ok(Self {
            store: StorePaths::for_current_user().map_err(InstallerError::from_source)?,
            state_dir_override: None,
            git_materializer: GitMaterializer::new(),
        })
    }

    /// Creates an installer with isolated roots for tests and embedded callers.
    pub fn new(store_root: PathBuf, state_dir: PathBuf) -> Self {
        Self {
            store: StorePaths::new(store_root),
            state_dir_override: Some(state_dir),
            git_materializer: GitMaterializer::new(),
        }
    }

    #[cfg(test)]
    fn new_with_git_fixture(store_root: PathBuf, state_dir: PathBuf, fixture: PathBuf) -> Self {
        Self {
            store: StorePaths::new(store_root),
            state_dir_override: Some(state_dir),
            git_materializer: GitMaterializer::with_test_fixture(fixture),
        }
    }

    /// Prepares a safe path-copy installation without mutating the selected catalog.
    pub fn preflight_path_copy(&self, source: &Path) -> Result<ExtensionPreflight, InstallerError> {
        self.recover()?;
        self.prepare_local(source, OperationAction::Install)
    }

    /// Prepares a development link without mutating the selected catalog.
    pub fn preflight_link(&self, source: &Path) -> Result<ExtensionPreflight, InstallerError> {
        self.recover()?;
        self.prepare_local(source, OperationAction::Link)
    }

    /// Prepares a Git HTTPS installation pinned to a resolved revision.
    pub fn preflight_git_install(
        &self,
        source: &str,
        requested_ref: Option<&str>,
    ) -> Result<ExtensionPreflight, InstallerError> {
        self.recover()?;
        self.prepare_git(source, requested_ref, None)
    }

    /// Prepares an update for an existing Git HTTPS installation.
    pub fn preflight_update(&self, name: &str) -> Result<ExtensionPreflight, InstallerError> {
        self.recover()?;
        super::identity::validate_package_name(name)
            .map_err(|error| InstallerError::new(error.code(), error.to_string()))?;
        self.prepare_git("", None, Some(name))
    }

    /// Returns a prepared operation so a later slash request can resume consent.
    pub fn operation(&self, operation_id: &str) -> Result<ExtensionPreflight, InstallerError> {
        validate_operation_id(operation_id)?;
        Ok(self.read_operation(operation_id)?.preflight)
    }

    /// Returns a durable completed mutation receipt after transport interruption.
    pub fn result(&self, operation_id: &str) -> Result<ExtensionMutationResult, InstallerError> {
        validate_operation_id(operation_id)?;
        let path = self.store.receipt(operation_id);
        let bytes = fs::read(&path).map_err(|error| {
            InstallerError::new(
                "extension_operation_result_not_found",
                format!("failed to read {}: {error}", path.display()),
            )
        })?;
        serde_json::from_slice(&bytes).map_err(|error| {
            InstallerError::new(
                "extension_operation_result_invalid",
                format!("failed to parse {}: {error}", path.display()),
            )
        })
    }

    /// Creates a durable batch operation before any item may mutate the store.
    pub fn begin_batch(&self, action: &str, items: &[String]) -> Result<Value, InstallerError> {
        self.store
            .ensure_internal_dirs()
            .map_err(InstallerError::from_source)?;
        let operation_id = Uuid::new_v4().to_string();
        let result = serde_json::json!({
            "action": action,
            "items": [],
            "operation_id": operation_id,
            "planned_items": items,
            "schema_version": OPERATION_SCHEMA_VERSION,
            "status": "prepared",
            "summary": {},
        });
        self.write_batch_result(&operation_id, &result)?;
        Ok(result)
    }

    /// Reads either a single-operation receipt or a durable batch status.
    pub fn result_value(&self, operation_id: &str) -> Result<Value, InstallerError> {
        validate_operation_id(operation_id)?;
        let path = self.store.receipt(operation_id);
        let bytes = fs::read(&path).map_err(|error| {
            InstallerError::new(
                "extension_operation_result_not_found",
                format!("failed to read {}: {error}", path.display()),
            )
        })?;
        serde_json::from_slice(&bytes).map_err(|error| {
            InstallerError::new(
                "extension_operation_result_invalid",
                format!("failed to parse {}: {error}", path.display()),
            )
        })
    }

    /// Atomically checkpoints progress for an existing batch operation.
    pub fn write_batch_result(
        &self,
        operation_id: &str,
        result: &Value,
    ) -> Result<(), InstallerError> {
        validate_operation_id(operation_id)?;
        write_json_atomic(&self.store.receipt(operation_id), result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::Command;

    fn source_package(root: &Path, name: &str) -> PathBuf {
        let package = root.join("source");
        fs::create_dir_all(&package).unwrap();
        fs::write(
            package.join(EXTENSION_CONFIG_FILENAME),
            format!(
                r#"{{"schemaVersion":1,"name":"{name}","version":"1.0.0","compatibility":{{"cosh":">=0.12.0"}}}}"#
            ),
        )
        .unwrap();
        package
    }

    fn git_fixture(root: &Path, name: &str, version: &str, with_hook: bool) -> PathBuf {
        let repository = root.join("repository");
        fs::create_dir_all(&repository).unwrap();
        if !repository.join(".git").exists() {
            run_fixture_git(&repository, ["init", "--quiet"]);
            run_fixture_git(&repository, ["config", "user.name", "Cosh Test"]);
            run_fixture_git(
                &repository,
                ["config", "user.email", "cosh-test@example.invalid"],
            );
        }
        let hook = if with_hook {
            fs::create_dir_all(repository.join("hooks")).unwrap();
            fs::write(repository.join("hooks/guard"), "#!/bin/sh\nexit 0\n").unwrap();
            r#", "hooks":{"PreToolUse":[{"matcher":"shell","hooks":[{"type":"command","name":"guard","command":"${extensionPath}/hooks/guard"}]}]}"#
        } else {
            ""
        };
        fs::write(
            repository.join(EXTENSION_CONFIG_FILENAME),
            format!(
                r#"{{"schemaVersion":1,"name":"{name}","version":"{version}","compatibility":{{"cosh":">=0.12.0"}}{hook}}}"#
            ),
        )
        .unwrap();
        run_fixture_git(&repository, ["add", "."]);
        run_fixture_git(&repository, ["commit", "--quiet", "-m", version]);
        repository
    }

    fn run_fixture_git<'a>(repository: &Path, args: impl IntoIterator<Item = &'a str>) {
        let output = Command::new("git")
            .args(args)
            .current_dir(repository)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "git fixture failed: {}",
            String::from_utf8_lossy(&output.stderr)
        );
    }

    fn prepared_git_update(root: &Path, name: &str) -> (ExtensionInstaller, ExtensionPreflight) {
        let repository = git_fixture(root, name, "1.0.0", false);
        let installer = ExtensionInstaller::new_with_git_fixture(
            root.join("extensions"),
            root.join("states"),
            repository,
        );
        let install = installer
            .preflight_git_install("https://example.com/update.git", None)
            .unwrap();
        installer
            .commit(&install.operation_id, &install.capability_fingerprint)
            .unwrap();
        git_fixture(root, name, "1.1.0", false);
        let update = installer.preflight_update(name).unwrap();
        (installer, update)
    }

    fn assert_commit_journal_discarded(installer: &ExtensionInstaller, operation_id: &str) {
        assert!(!installer
            .store
            .pending_commit_journal(operation_id)
            .exists());
        assert_eq!(installer.recover().unwrap().rolled_back_pending_commits, 0);
    }

    #[test]
    fn path_copy_requires_matching_consent_fingerprint() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.ops");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let preflight = installer.preflight_path_copy(&source).unwrap();
        let error = installer
            .commit(&preflight.operation_id, "wrong")
            .unwrap_err();
        assert_eq!(error.code(), "extension_consent_fingerprint_mismatch");
        assert!(!installer.store.installation("example.ops").exists());
    }

    #[test]
    fn commit_rejects_expired_operation_without_publishing() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.expired");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let preflight = installer.preflight_path_copy(&source).unwrap();
        let mut operation = installer.read_operation(&preflight.operation_id).unwrap();
        operation.prepared_at = Utc::now() - chrono::Duration::minutes(31);
        write_json_atomic(
            &installer.store.operation(&preflight.operation_id),
            &operation,
        )
        .unwrap();

        let error = installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap_err();
        assert_eq!(error.code(), "extension_operation_expired");
        assert!(!installer.store.installation("example.expired").exists());
    }

    #[test]
    fn path_copy_commit_publishes_metadata_and_selection() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.ops");
        let state_dir = temporary.path().join("states");
        let installer =
            ExtensionInstaller::new(temporary.path().join("extensions"), state_dir.clone());
        let preflight = installer.preflight_path_copy(&source).unwrap();
        let result = installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        assert_eq!(result.activation, "next_session");
        assert_eq!(result.consent_policy_version, CONSENT_POLICY_VERSION);
        assert!(result.consent_accepted_at.is_some());
        assert_eq!(installer.result(&preflight.operation_id).unwrap(), result);
        assert!(installer
            .store
            .installation("example.ops")
            .join(PAYLOAD_DIR)
            .is_dir());
        let loaded = state::load(Some(&state_dir)).unwrap();
        assert_eq!(
            loaded.state.source_selections["example.ops"].source_identity,
            source.canonicalize().unwrap().to_string_lossy()
        );
    }

    #[test]
    fn candidate_health_failure_restores_package_and_state() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.rollback");
        let state_dir = temporary.path().join("states");
        let installer =
            ExtensionInstaller::new(temporary.path().join("extensions"), state_dir.clone());
        let preflight = installer.preflight_path_copy(&source).unwrap();

        let other = installer.preflight_path_copy(&source).unwrap();
        let pending = installer
            .commit_pending(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        assert!(installer.store.installation("example.rollback").exists());
        assert!(state::load(Some(&state_dir))
            .unwrap()
            .state
            .source_selections
            .contains_key("example.rollback"));

        installer.rollback_pending(pending).unwrap();

        assert!(!installer.store.installation("example.rollback").exists());
        assert!(!installer.store.staging(&preflight.operation_id).exists());
        assert!(!installer.store.operation(&preflight.operation_id).exists());
        assert!(!state::load(Some(&state_dir))
            .unwrap()
            .state
            .source_selections
            .contains_key("example.rollback"));
        assert!(!installer.store.receipt(&preflight.operation_id).exists());

        let recovery = installer.recover().unwrap();
        assert_eq!(recovery.rolled_back_pending_commits, 0);
        assert_eq!(recovery.removed_orphan_staging, 0);
        installer
            .commit(&other.operation_id, &other.capability_fingerprint)
            .unwrap();
    }

    #[test]
    fn failed_rollback_keeps_recovery_artifacts() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.conflict");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let preflight = installer.preflight_path_copy(&source).unwrap();
        let id = &preflight.operation_id;
        let pending = installer
            .commit_pending(id, &preflight.capability_fingerprint)
            .unwrap();
        // A concurrent staging directory prevents the rollback rename.
        fs::create_dir(installer.store.staging(id)).unwrap();

        let error = installer.rollback_pending(pending).unwrap_err();

        assert_eq!(error.code(), "extension_pending_rollback_conflict");
        assert!(installer.store.operation(id).is_file());
        assert!(installer.store.pending_commit_journal(id).is_file());
        assert!(installer.store.staging(id).is_dir());
        assert!(installer.store.installation("example.conflict").is_dir());
    }

    #[test]
    fn colliding_commit_discards_prepared_state_before_journaling() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.collision");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let first = installer.preflight_path_copy(&source).unwrap();
        let second = installer.preflight_path_copy(&source).unwrap();
        installer
            .commit(&first.operation_id, &first.capability_fingerprint)
            .unwrap();

        let error = installer
            .commit(&second.operation_id, &second.capability_fingerprint)
            .unwrap_err();

        assert_eq!(error.code(), "extension_already_installed");
        assert!(!installer
            .store
            .pending_commit_journal(&second.operation_id)
            .exists());
        assert!(!installer.store.staging(&second.operation_id).exists());
        assert!(!installer.store.operation(&second.operation_id).exists());
        installer.recover().unwrap();
    }

    #[test]
    fn recovery_rolls_back_published_but_unvalidated_candidate() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.interrupted");
        let state_dir = temporary.path().join("states");
        let installer =
            ExtensionInstaller::new(temporary.path().join("extensions"), state_dir.clone());
        let preflight = installer.preflight_path_copy(&source).unwrap();
        let pending = installer
            .commit_pending(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        drop(pending);

        let recovery = installer.recover().unwrap();

        assert_eq!(recovery.rolled_back_pending_commits, 1);
        assert!(!installer.store.installation("example.interrupted").exists());
        assert!(installer.store.staging(&preflight.operation_id).exists());
        assert!(!state::load(Some(&state_dir))
            .unwrap()
            .state
            .source_selections
            .contains_key("example.interrupted"));
    }

    #[test]
    fn uninstall_candidate_failure_restores_exact_package_and_state() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.keep");
        let state_dir = temporary.path().join("states");
        let installer =
            ExtensionInstaller::new(temporary.path().join("extensions"), state_dir.clone());
        let preflight = installer.preflight_path_copy(&source).unwrap();
        installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        state::set_enabled(
            "example.keep",
            false,
            Some(&state_dir),
            &installer.store.lock(STORE_LOCK_TIMEOUT).unwrap(),
        )
        .unwrap();
        let before = state::load(Some(&state_dir)).unwrap().state;

        let pending = installer.uninstall_pending("example.keep").unwrap();
        assert!(!installer.store.installation("example.keep").exists());
        installer.rollback_uninstall(pending).unwrap();

        assert!(installer.store.installation("example.keep").exists());
        assert_eq!(state::load(Some(&state_dir)).unwrap().state, before);
    }

    #[test]
    fn recovery_restores_unvalidated_uninstall() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.uninstall-interrupted");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let preflight = installer.preflight_path_copy(&source).unwrap();
        installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        let pending = installer
            .uninstall_pending("example.uninstall-interrupted")
            .unwrap();
        drop(pending);

        let recovery = installer.recover().unwrap();

        assert_eq!(recovery.restored_uninstalls, 1);
        assert!(installer
            .store
            .installation("example.uninstall-interrupted")
            .exists());
    }

    #[test]
    fn recovery_restores_unvalidated_desired_state_mutation() {
        let temporary = tempfile::tempdir().unwrap();
        let state_dir = temporary.path().join("states");
        let installer =
            ExtensionInstaller::new(temporary.path().join("extensions"), state_dir.clone());
        let pending = installer.begin_state_mutation().unwrap();
        state::set_enabled(
            "example.state",
            false,
            Some(&state_dir),
            pending.store_lock(),
        )
        .unwrap();
        assert!(state::load(Some(&state_dir))
            .unwrap()
            .state
            .disabled
            .contains("example.state"));
        drop(pending);

        let recovery = installer.recover().unwrap();

        assert_eq!(recovery.rolled_back_state_mutations, 1);
        assert!(!state::load(Some(&state_dir))
            .unwrap()
            .state
            .disabled
            .contains("example.state"));
    }

    #[test]
    fn commit_resumes_after_staging_was_published() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.resume");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let preflight = installer.preflight_path_copy(&source).unwrap();
        fs::rename(
            installer.store.staging(&preflight.operation_id),
            installer.store.installation("example.resume"),
        )
        .unwrap();

        let result = installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        assert_eq!(result.name, "example.resume");
        assert!(!installer.store.operation(&preflight.operation_id).exists());
    }

    #[test]
    fn recovery_removes_staging_without_operation_record() {
        let temporary = tempfile::tempdir().unwrap();
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        installer.store.ensure_internal_dirs().unwrap();
        let operation_id = Uuid::new_v4().to_string();
        fs::create_dir(installer.store.staging(&operation_id)).unwrap();

        let result = installer.recover().unwrap();
        assert_eq!(result.removed_orphan_staging, 1);
        assert!(!installer.store.staging(&operation_id).exists());
    }

    #[test]
    fn preflight_rejects_legacy_alias_with_same_identity() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.duplicate");
        let extension_root = temporary.path().join("extensions");
        let legacy = extension_root.join("alias-directory");
        fs::create_dir_all(&legacy).unwrap();
        fs::copy(
            source.join(EXTENSION_CONFIG_FILENAME),
            legacy.join(EXTENSION_CONFIG_FILENAME),
        )
        .unwrap();
        let installer = ExtensionInstaller::new(extension_root, temporary.path().join("states"));

        let error = installer.preflight_path_copy(&source).unwrap_err();
        assert_eq!(error.code(), "extension_already_installed");
    }

    #[test]
    fn update_rejects_path_copy_source() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.local");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let preflight = installer.preflight_path_copy(&source).unwrap();
        installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();

        let error = installer.preflight_update("example.local").unwrap_err();
        assert_eq!(error.code(), "extension_source_not_updatable");
    }

    #[test]
    fn git_update_switches_atomically_and_preserves_disabled_intent() {
        let temporary = tempfile::tempdir().unwrap();
        let repository = git_fixture(temporary.path(), "example.git", "1.0.0", false);
        let state_dir = temporary.path().join("states");
        let installer = ExtensionInstaller::new_with_git_fixture(
            temporary.path().join("extensions"),
            state_dir.clone(),
            repository.clone(),
        );
        let install = installer
            .preflight_git_install("https://example.com/example.git", Some("HEAD"))
            .unwrap();
        assert!(install.consent_required);
        assert_eq!(install.source_kind, ManagedSourceKind::GitHttps);
        installer
            .commit(&install.operation_id, &install.capability_fingerprint)
            .unwrap();
        let installed_at = read_installation_metadata(&installer.store.installation("example.git"))
            .unwrap()
            .installed_at;
        state::set_enabled(
            "example.git",
            false,
            Some(&state_dir),
            &installer.store.lock(STORE_LOCK_TIMEOUT).unwrap(),
        )
        .unwrap();

        let unchanged = installer.preflight_update("example.git").unwrap();
        assert!(!unchanged.changed);
        assert!(!unchanged.consent_required);
        installer
            .commit(&unchanged.operation_id, &unchanged.capability_fingerprint)
            .unwrap();

        git_fixture(temporary.path(), "example.git", "1.1.0", true);
        let update = installer.preflight_update("example.git").unwrap();
        assert!(update.changed);
        assert!(update.consent_required);
        assert_eq!(update.previous_version.as_deref(), Some("1.0.0"));
        assert_eq!(update.capabilities_added, ["example.git/hook/guard"]);
        let result = installer
            .commit(&update.operation_id, &update.capability_fingerprint)
            .unwrap();
        assert_eq!(result.action, "update");
        let metadata =
            read_installation_metadata(&installer.store.installation("example.git")).unwrap();
        assert_eq!(metadata.version, "1.1.0");
        assert_eq!(metadata.installed_at, installed_at);
        assert!(!installer.store.rollback(&update.operation_id).exists());

        // Modifying a bundled payload file without changing the manifest must
        // still require fresh consent because the extension declares hooks.
        fs::write(repository.join("payload.sh"), "#!/bin/sh\necho modified\n").unwrap();
        let add = std::process::Command::new("git")
            .args(["add", "payload.sh"])
            .current_dir(&repository)
            .status()
            .unwrap();
        assert!(add.success());
        let commit = std::process::Command::new("git")
            .args([
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-m",
                "modify payload without manifest change",
            ])
            .current_dir(&repository)
            .status()
            .unwrap();
        assert!(commit.success());
        let payload_update = installer.preflight_update("example.git").unwrap();
        assert!(payload_update.changed);
        assert!(
            payload_update.consent_required,
            "executable extension content change must require fresh consent"
        );
        assert!(state::load(Some(&state_dir))
            .unwrap()
            .state
            .disabled
            .contains("example.git"));
        let system_dir = temporary.path().join("system");
        fs::create_dir_all(&system_dir).unwrap();
        let mut manager = super::super::manager::ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(temporary.path().join("extensions")),
            Some(system_dir),
            state_dir,
        );
        manager.refresh();
        assert_eq!(
            manager.list()[0].source,
            super::super::ExtensionSourceKind::GitHttps
        );
        assert_eq!(manager.list()[0].version, "1.1.0");
        assert_eq!(
            manager.list()[0].desired_state,
            super::super::DesiredState::Disabled
        );
    }

    #[test]
    fn git_update_resumes_after_old_installation_was_preserved() {
        let temporary = tempfile::tempdir().unwrap();
        let repository = git_fixture(temporary.path(), "example.resume", "1.0.0", false);
        let installer = ExtensionInstaller::new_with_git_fixture(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
            repository,
        );
        let install = installer
            .preflight_git_install("https://example.com/resume.git", None)
            .unwrap();
        installer
            .commit(&install.operation_id, &install.capability_fingerprint)
            .unwrap();
        git_fixture(temporary.path(), "example.resume", "1.1.0", false);
        let update = installer.preflight_update("example.resume").unwrap();
        fs::rename(
            installer.store.installation("example.resume"),
            installer.store.rollback(&update.operation_id),
        )
        .unwrap();

        installer
            .commit(&update.operation_id, &update.capability_fingerprint)
            .unwrap();
        let metadata =
            read_installation_metadata(&installer.store.installation("example.resume")).unwrap();
        assert_eq!(metadata.version, "1.1.0");
        assert!(!installer.store.rollback(&update.operation_id).exists());
    }

    #[test]
    fn no_op_update_resumes_interrupted_switch_without_losing_installation() {
        let temporary = tempfile::tempdir().unwrap();
        let repository = git_fixture(temporary.path(), "example.noop", "1.0.0", false);
        let state_dir = temporary.path().join("states");
        let installer = ExtensionInstaller::new_with_git_fixture(
            temporary.path().join("extensions"),
            state_dir.clone(),
            repository,
        );
        let install = installer
            .preflight_git_install("https://example.com/noop.git", None)
            .unwrap();
        installer
            .commit(&install.operation_id, &install.capability_fingerprint)
            .unwrap();
        let unchanged = installer.preflight_update("example.noop").unwrap();
        assert!(!unchanged.changed);
        // Crash window: the atomic switch moved the only installation copy to
        // the rollback slot before the no-op commit was finalized.
        fs::rename(
            installer.store.installation("example.noop"),
            installer.store.rollback(&unchanged.operation_id),
        )
        .unwrap();

        let result = installer
            .commit(&unchanged.operation_id, &unchanged.capability_fingerprint)
            .unwrap();

        assert!(!result.changed);
        assert_eq!(result.action, "update");
        let metadata =
            read_installation_metadata(&installer.store.installation("example.noop")).unwrap();
        assert_eq!(metadata.version, "1.0.0");
        assert!(!installer.store.rollback(&unchanged.operation_id).exists());
        assert!(!installer.store.staging(&unchanged.operation_id).exists());
        assert!(!installer
            .store
            .pending_commit_journal(&unchanged.operation_id)
            .exists());
        assert_eq!(installer.result(&unchanged.operation_id).unwrap(), result);
        // The restored installation must keep the state reference consistent:
        // the selection still resolves to a present managed installation.
        assert!(state::load(Some(&state_dir))
            .unwrap()
            .state
            .source_selections
            .contains_key("example.noop"));
        assert!(installer
            .store
            .installation("example.noop")
            .join(PAYLOAD_DIR)
            .is_dir());
    }

    #[test]
    fn recovery_restores_interrupted_update_before_publication() {
        let temporary = tempfile::tempdir().unwrap();
        let repository = git_fixture(temporary.path(), "example.recover", "1.0.0", false);
        let installer = ExtensionInstaller::new_with_git_fixture(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
            repository,
        );
        let install = installer
            .preflight_git_install("https://example.com/recover.git", None)
            .unwrap();
        installer
            .commit(&install.operation_id, &install.capability_fingerprint)
            .unwrap();
        git_fixture(temporary.path(), "example.recover", "1.1.0", false);
        let update = installer.preflight_update("example.recover").unwrap();
        fs::rename(
            installer.store.installation("example.recover"),
            installer.store.rollback(&update.operation_id),
        )
        .unwrap();

        let recovery = installer.recover().unwrap();
        assert_eq!(recovery.restored_updates, 1);
        assert!(installer.store.staging(&update.operation_id).exists());
        let metadata =
            read_installation_metadata(&installer.store.installation("example.recover")).unwrap();
        assert_eq!(metadata.version, "1.0.0");
    }

    #[test]
    fn recovery_finalizes_update_after_publication() {
        let temporary = tempfile::tempdir().unwrap();
        let repository = git_fixture(temporary.path(), "example.finalize", "1.0.0", false);
        let installer = ExtensionInstaller::new_with_git_fixture(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
            repository,
        );
        let install = installer
            .preflight_git_install("https://example.com/finalize.git", None)
            .unwrap();
        installer
            .commit(&install.operation_id, &install.capability_fingerprint)
            .unwrap();
        git_fixture(temporary.path(), "example.finalize", "1.1.0", false);
        let update = installer.preflight_update("example.finalize").unwrap();
        fs::rename(
            installer.store.installation("example.finalize"),
            installer.store.rollback(&update.operation_id),
        )
        .unwrap();
        fs::rename(
            installer.store.staging(&update.operation_id),
            installer.store.installation("example.finalize"),
        )
        .unwrap();

        let recovery = installer.recover().unwrap();
        assert_eq!(recovery.completed_updates, 1);
        assert!(!installer.store.rollback(&update.operation_id).exists());
        assert!(!installer.store.operation(&update.operation_id).exists());
        let metadata =
            read_installation_metadata(&installer.store.installation("example.finalize")).unwrap();
        assert_eq!(metadata.version, "1.1.0");
    }

    #[test]
    fn uninstall_preserves_disabled_intent() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.ops");
        let state_dir = temporary.path().join("states");
        let installer =
            ExtensionInstaller::new(temporary.path().join("extensions"), state_dir.clone());
        let preflight = installer.preflight_path_copy(&source).unwrap();
        installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        state::set_enabled(
            "example.ops",
            false,
            Some(&state_dir),
            &installer.store.lock(STORE_LOCK_TIMEOUT).unwrap(),
        )
        .unwrap();
        installer.uninstall("example.ops").unwrap();
        let loaded = state::load(Some(&state_dir)).unwrap();
        assert!(loaded.state.disabled.contains("example.ops"));
        assert!(!loaded.state.source_selections.contains_key("example.ops"));
    }

    #[test]
    fn local_preflight_reports_persisted_disabled_intent_after_reinstall() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.ops");
        let state_dir = temporary.path().join("states");
        let installer =
            ExtensionInstaller::new(temporary.path().join("extensions"), state_dir.clone());
        let first = installer.preflight_path_copy(&source).unwrap();
        assert_eq!(first.expected_desired_state, "enabled");
        installer
            .commit(&first.operation_id, &first.capability_fingerprint)
            .unwrap();
        state::set_enabled(
            "example.ops",
            false,
            Some(&state_dir),
            &installer.store.lock(STORE_LOCK_TIMEOUT).unwrap(),
        )
        .unwrap();
        installer.uninstall("example.ops").unwrap();

        let system_dir = temporary.path().join("system");
        fs::create_dir_all(&system_dir).unwrap();
        for (label, reinstall) in [
            ("install", installer.preflight_path_copy(&source).unwrap()),
            ("link", installer.preflight_link(&source).unwrap()),
        ] {
            assert_eq!(reinstall.expected_desired_state, "disabled", "{label}");
            installer
                .commit(&reinstall.operation_id, &reinstall.capability_fingerprint)
                .unwrap();
            let mut manager = super::super::manager::ExtensionManager::new_isolated_with_state(
                PathBuf::from("/workspace"),
                Some(temporary.path().join("extensions")),
                Some(system_dir.clone()),
                state_dir.clone(),
            );
            manager.refresh();
            assert_eq!(
                manager.list()[0].desired_state,
                super::super::DesiredState::Disabled,
                "{label}"
            );
            installer.uninstall("example.ops").unwrap();
        }
    }

    #[test]
    fn failed_commit_discards_journal_before_later_operations() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.failed");
        let later_source = temporary.path().join("source-later");
        fs::create_dir_all(&later_source).unwrap();
        fs::write(
            later_source.join(EXTENSION_CONFIG_FILENAME),
            r#"{"schemaVersion":1,"name":"example.later","version":"1.0.0","compatibility":{"cosh":">=0.12.0"}}"#,
        )
        .unwrap();
        let state_dir = temporary.path().join("states");
        let installer =
            ExtensionInstaller::new(temporary.path().join("extensions"), state_dir.clone());
        let failed = installer.preflight_path_copy(&source).unwrap();
        let later = installer.preflight_path_copy(&later_source).unwrap();

        // Deterministic state persistence failure: the atomic-save temporary
        // path is occupied by a directory, so the state file stays untouched.
        let state_temp = state_dir.join(format!(".{}.tmp", crate::state::EXTENSIONS_STATE));
        fs::create_dir_all(&state_temp).unwrap();
        let error = installer
            .commit(&failed.operation_id, &failed.capability_fingerprint)
            .unwrap_err();
        assert_eq!(error.code(), "extension_commit_rolled_back");
        assert!(!installer.store.installation("example.failed").exists());
        assert!(!installer
            .store
            .pending_commit_journal(&failed.operation_id)
            .exists());

        // A separate prepared operation commits while the failed one is
        // abandoned; recovery must not replay the failed operation's journal.
        fs::remove_dir(&state_temp).unwrap();
        installer
            .commit(&later.operation_id, &later.capability_fingerprint)
            .unwrap();

        let recovery = installer.recover().unwrap();
        assert_eq!(recovery.rolled_back_pending_commits, 0);
        assert!(installer.store.installation("example.later").exists());
        assert!(state::load(Some(&state_dir))
            .unwrap()
            .state
            .source_selections
            .contains_key("example.later"));
    }

    #[test]
    fn update_without_current_or_rollback_discards_journal() {
        let temporary = tempfile::tempdir().unwrap();
        let (installer, update) = prepared_git_update(temporary.path(), "example.missing");
        fs::remove_dir_all(installer.store.installation("example.missing")).unwrap();

        let error = installer
            .commit(&update.operation_id, &update.capability_fingerprint)
            .unwrap_err();

        assert_eq!(error.code(), "extension_update_recovery_conflict");
        assert_commit_journal_discarded(&installer, &update.operation_id);
    }

    #[test]
    fn update_precondition_failure_discards_journal() {
        let temporary = tempfile::tempdir().unwrap();
        let (installer, update) = prepared_git_update(temporary.path(), "example.precondition");
        fs::write(
            installer
                .store
                .installation("example.precondition")
                .join(PAYLOAD_DIR)
                .join(EXTENSION_CONFIG_FILENAME),
            r#"{"schemaVersion":1,"name":"example.precondition","version":"2.0.0","compatibility":{"cosh":">=0.12.0"}}"#,
        )
        .unwrap();

        let error = installer
            .commit(&update.operation_id, &update.capability_fingerprint)
            .unwrap_err();

        assert_eq!(error.code(), "extension_update_precondition_changed");
        assert_commit_journal_discarded(&installer, &update.operation_id);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn update_switch_failure_discards_journal() {
        let temporary = tempfile::tempdir().unwrap();
        let (installer, update) = prepared_git_update(temporary.path(), "example.switch");
        let external = tempfile::tempdir_in("/dev/shm").unwrap();
        fs::remove_dir(installer.store.root.join(ROLLBACK_DIR)).unwrap();
        std::os::unix::fs::symlink(external.path(), installer.store.root.join(ROLLBACK_DIR))
            .unwrap();

        let error = installer
            .commit(&update.operation_id, &update.capability_fingerprint)
            .unwrap_err();

        assert_eq!(error.code(), "extension_update_switch_failed");
        assert_commit_journal_discarded(&installer, &update.operation_id);
    }

    #[test]
    fn no_op_update_restore_failure_keeps_rollback_copy() {
        let temporary = tempfile::tempdir().unwrap();
        let repository = git_fixture(temporary.path(), "example.restore", "1.0.0", false);
        let installer = ExtensionInstaller::new_with_git_fixture(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
            repository,
        );
        let install = installer
            .preflight_git_install("https://example.com/restore.git", None)
            .unwrap();
        installer
            .commit(&install.operation_id, &install.capability_fingerprint)
            .unwrap();
        let unchanged = installer.preflight_update("example.restore").unwrap();
        assert!(!unchanged.changed);
        let destination = installer.store.installation("example.restore");
        let rollback = installer.store.rollback(&unchanged.operation_id);
        fs::rename(&destination, &rollback).unwrap();
        // Replace the managed directory with a regular file so the restore
        // rename fails with ENOTDIR on every platform, for root too.
        let managed = destination.parent().unwrap();
        fs::remove_dir(managed).unwrap();
        fs::write(managed, "not a directory").unwrap();

        let error = installer
            .commit(&unchanged.operation_id, &unchanged.capability_fingerprint)
            .unwrap_err();

        assert_eq!(error.code(), "extension_update_restore_failed");
        assert!(rollback.join(PAYLOAD_DIR).is_dir());
        assert!(installer.store.staging(&unchanged.operation_id).is_dir());
        assert!(installer.store.operation(&unchanged.operation_id).exists());
        assert!(!destination.exists());
        assert!(!installer
            .store
            .pending_commit_journal(&unchanged.operation_id)
            .exists());
    }

    #[test]
    fn ambiguous_update_switch_discards_journal() {
        let temporary = tempfile::tempdir().unwrap();
        let (installer, update) = prepared_git_update(temporary.path(), "example.ambiguous");
        fs::write(installer.store.rollback(&update.operation_id), "ambiguous").unwrap();

        let error = installer
            .commit(&update.operation_id, &update.capability_fingerprint)
            .unwrap_err();

        assert_eq!(error.code(), "extension_update_recovery_conflict");
        assert_commit_journal_discarded(&installer, &update.operation_id);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn rolled_back_update_discards_journal() {
        let temporary = tempfile::tempdir().unwrap();
        let repository = git_fixture(temporary.path(), "example.rolled-back", "1.0.0", false);
        let installer = ExtensionInstaller::new_with_git_fixture(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
            repository,
        );
        let install = installer
            .preflight_git_install("https://example.com/rolled-back.git", None)
            .unwrap();
        installer
            .commit(&install.operation_id, &install.capability_fingerprint)
            .unwrap();
        let external = tempfile::tempdir_in("/dev/shm").unwrap();
        fs::remove_dir(installer.store.root.join(STAGING_DIR)).unwrap();
        std::os::unix::fs::symlink(external.path(), installer.store.root.join(STAGING_DIR))
            .unwrap();
        git_fixture(temporary.path(), "example.rolled-back", "1.1.0", false);
        let update = installer.preflight_update("example.rolled-back").unwrap();

        let error = installer
            .commit(&update.operation_id, &update.capability_fingerprint)
            .unwrap_err();

        assert_eq!(error.code(), "extension_update_rolled_back");
        assert!(installer.store.installation("example.rolled-back").exists());
        assert_commit_journal_discarded(&installer, &update.operation_id);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn failed_install_publish_discards_journal() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.publish");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        installer.store.ensure_internal_dirs().unwrap();
        let external = tempfile::tempdir_in("/dev/shm").unwrap();
        fs::remove_dir(installer.store.root.join(STAGING_DIR)).unwrap();
        std::os::unix::fs::symlink(external.path(), installer.store.root.join(STAGING_DIR))
            .unwrap();
        let preflight = installer.preflight_path_copy(&source).unwrap();

        let error = installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap_err();

        assert_eq!(error.code(), "extension_commit_failed");
        assert_commit_journal_discarded(&installer, &preflight.operation_id);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn failed_uninstall_staging_discards_journal() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.uninstall");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let preflight = installer.preflight_path_copy(&source).unwrap();
        installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        let external = tempfile::tempdir_in("/dev/shm").unwrap();
        fs::remove_dir(installer.store.root.join(ROLLBACK_DIR)).unwrap();
        std::os::unix::fs::symlink(external.path(), installer.store.root.join(ROLLBACK_DIR))
            .unwrap();

        let error = installer.uninstall("example.uninstall").unwrap_err();

        assert_eq!(error.code(), "extension_uninstall_failed");
        assert!(fs::read_dir(external.path()).unwrap().all(|entry| {
            !entry
                .unwrap()
                .file_name()
                .to_string_lossy()
                .ends_with(".uninstall.json")
        }));
        assert_eq!(installer.recover().unwrap().restored_uninstalls, 0);
    }

    #[test]
    fn failed_uninstall_state_save_restores_installation_and_discards_journal() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.uninstall-state");
        let state_dir = temporary.path().join("states");
        let installer =
            ExtensionInstaller::new(temporary.path().join("extensions"), state_dir.clone());
        let preflight = installer.preflight_path_copy(&source).unwrap();
        installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        let before = state::load(Some(&state_dir)).unwrap().state;

        // Deterministic state persistence failure: the atomic-save temporary
        // path is occupied by a directory, so the state file stays untouched.
        let state_temp = state_dir.join(format!(".{}.tmp", crate::state::EXTENSIONS_STATE));
        fs::create_dir_all(&state_temp).unwrap();
        let error = installer.uninstall("example.uninstall-state").unwrap_err();

        assert_eq!(error.code(), "extension_uninstall_rolled_back");
        assert!(installer
            .store
            .installation("example.uninstall-state")
            .exists());
        assert_eq!(state::load(Some(&state_dir)).unwrap().state, before);
        assert!(fs::read_dir(installer.store.root.join(ROLLBACK_DIR))
            .unwrap()
            .all(|entry| {
                !entry
                    .unwrap()
                    .file_name()
                    .to_string_lossy()
                    .ends_with(".uninstall.json")
            }));

        // Once the failure is cleared the normal uninstall path still completes.
        fs::remove_dir(&state_temp).unwrap();
        installer.uninstall("example.uninstall-state").unwrap();
        assert!(!installer
            .store
            .installation("example.uninstall-state")
            .exists());
        assert_eq!(installer.recover().unwrap().restored_uninstalls, 0);
    }

    #[cfg(unix)]
    #[test]
    fn link_commit_keeps_external_payload() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.dev");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let preflight = installer.preflight_link(&source).unwrap();
        installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        assert!(fs::symlink_metadata(
            installer
                .store
                .installation("example.dev")
                .join(PAYLOAD_DIR)
        )
        .unwrap()
        .file_type()
        .is_symlink());
    }

    #[test]
    fn preflight_risk_summary_surfaces_literal_mcp_env_and_keeps_settings_in_credential() {
        let temporary = tempfile::tempdir().unwrap();
        let source = temporary.path().join("source");
        fs::create_dir_all(&source).unwrap();
        fs::write(
            source.join(EXTENSION_CONFIG_FILENAME),
            r#"{
                "schemaVersion": 1,
                "name": "example.envrisk",
                "version": "1.0.0",
                "compatibility": {"cosh": ">=0.12.0"},
                "settings": [{
                    "key": "apiToken",
                    "type": "string",
                    "description": "API token",
                    "sensitive": true
                }],
                "mcpServers": {
                    "inventory": {
                        "transport": "stdio",
                        "command": "/usr/bin/inventory-mcp",
                        "env": {
                            "LITERAL_FLAG": "enabled",
                            "API_TOKEN": "${setting:apiToken}"
                        }
                    }
                }
            }"#,
        )
        .unwrap();

        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let preflight = installer.preflight_path_copy(&source).unwrap();
        assert!(
            preflight
                .risk_summary
                .execution
                .iter()
                .any(|entry| entry == "example.envrisk/mcp/inventory env LITERAL_FLAG=enabled"),
            "literal MCP env must appear in execution risk summary: {:?}",
            preflight.risk_summary.execution
        );
        assert!(
            !preflight
                .risk_summary
                .execution
                .iter()
                .any(|entry| entry.contains("API_TOKEN")),
            "setting-backed MCP env must not appear in execution risk summary: {:?}",
            preflight.risk_summary.execution
        );
        assert!(
            preflight.risk_summary.credential.iter().any(|entry| {
                entry == "example.envrisk/apiToken -> example.envrisk/mcp/inventory env API_TOKEN"
            }),
            "setting-backed MCP env must appear in credential risk summary: {:?}",
            preflight.risk_summary.credential
        );
        assert!(
            !preflight
                .risk_summary
                .credential
                .iter()
                .any(|entry| entry.contains("LITERAL_FLAG")),
            "literal MCP env must not appear in credential risk summary: {:?}",
            preflight.risk_summary.credential
        );
    }

    #[test]
    fn cancel_removes_prepared_operation_staging_and_record() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.ops");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let preflight = installer.preflight_path_copy(&source).unwrap();
        assert!(installer.store.staging(&preflight.operation_id).exists());
        assert!(installer.store.operation(&preflight.operation_id).exists());

        installer.cancel(&preflight.operation_id).unwrap();

        assert!(!installer.store.staging(&preflight.operation_id).exists());
        assert!(!installer.store.operation(&preflight.operation_id).exists());
        assert!(!installer.store.receipt(&preflight.operation_id).exists());
        assert!(!installer.store.installation("example.ops").exists());
    }

    #[test]
    fn cancel_rejects_committed_operation_without_touching_receipt() {
        let temporary = tempfile::tempdir().unwrap();
        let source = source_package(temporary.path(), "example.ops");
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let preflight = installer.preflight_path_copy(&source).unwrap();
        installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();

        let error = installer.cancel(&preflight.operation_id).unwrap_err();

        assert_eq!(error.code(), "extension_operation_already_committed");
        assert!(installer.store.receipt(&preflight.operation_id).exists());
        assert!(installer
            .store
            .installation("example.ops")
            .join(PAYLOAD_DIR)
            .is_dir());
        let error = installer.cancel(&preflight.operation_id).unwrap_err();
        assert_eq!(error.code(), "extension_operation_already_committed");
    }

    #[test]
    fn cancel_rejects_operation_that_never_existed() {
        let temporary = tempfile::tempdir().unwrap();
        let installer = ExtensionInstaller::new(
            temporary.path().join("extensions"),
            temporary.path().join("states"),
        );
        let unknown = "deadbeef-0000-4000-8000-000000000000";

        let error = installer.cancel(unknown).unwrap_err();

        assert_eq!(error.code(), "extension_operation_not_found");
        assert!(!installer.store.receipt(unknown).exists());
    }
}
