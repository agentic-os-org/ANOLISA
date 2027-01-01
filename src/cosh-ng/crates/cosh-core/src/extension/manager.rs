//! Extension catalog discovery and selected runtime contribution projection.

use std::collections::{BTreeMap, HashSet};
use std::path::{Path, PathBuf};

use super::config::{flatten_hook_groups, ExtensionHooks};
use super::manifest::parse_manifest;
use super::source::{
    content_digest, ManagedInstallationMetadata, ManagedSourceKind, SourceError, StoreLock,
    StorePaths, MANAGED_DIR, PAYLOAD_DIR, STAGING_DIR,
};
use super::state::{self, SourceSelection, SourceSelectionRecord, StateOrigin};
use super::variables::{hydrate_config, VariableContext};
use super::{
    Activation, DesiredState, EffectiveState, Extension, ExtensionDiagnostic, ExtensionHealth,
    ExtensionSourceKind, InstallMetadata, EXTENSION_CONFIG_FILENAME, INSTALL_METADATA_FILENAME,
    MANAGED_INSTALL_METADATA_FILENAME,
};

/// Discovers extension installations and builds the selected catalog snapshot.
pub struct ExtensionManager {
    extensions: Vec<Extension>,
    catalog_diagnostics: Vec<ExtensionDiagnostic>,
    unloaded_packages: BTreeMap<String, Vec<ExtensionDiagnostic>>,
    workspace_dir: PathBuf,
    user_dir_override: Option<PathBuf>,
    system_dirs_override: Option<Vec<PathBuf>>,
    state_dir_override: Option<PathBuf>,
    store_root_override: Option<PathBuf>,
}

impl ExtensionManager {
    /// Creates a manager for the current user and system extension roots.
    pub fn new(workspace_dir: PathBuf) -> Self {
        Self {
            extensions: Vec::new(),
            catalog_diagnostics: Vec::new(),
            unloaded_packages: BTreeMap::new(),
            workspace_dir,
            user_dir_override: None,
            system_dirs_override: None,
            state_dir_override: None,
            store_root_override: None,
        }
    }

    /// Creates an isolated manager that cannot read or write the real user state.
    #[cfg(test)]
    pub fn new_isolated(
        workspace_dir: PathBuf,
        user_dir: Option<PathBuf>,
        system_dir: Option<PathBuf>,
    ) -> Self {
        let state_dir_override = user_dir
            .as_ref()
            .and_then(|directory| directory.parent())
            .map(|parent| parent.join("states"))
            .or_else(|| Some(workspace_dir.join(".test-extension-states")));
        Self {
            extensions: Vec::new(),
            catalog_diagnostics: Vec::new(),
            unloaded_packages: BTreeMap::new(),
            store_root_override: Some(
                user_dir
                    .clone()
                    .unwrap_or_else(|| workspace_dir.join(".test-extension-store")),
            ),
            workspace_dir,
            user_dir_override: user_dir,
            system_dirs_override: system_dir.map(|directory| vec![directory]),
            state_dir_override,
        }
    }

    /// Creates an isolated manager with an explicit extension state directory.
    #[cfg(test)]
    pub fn new_isolated_with_state(
        workspace_dir: PathBuf,
        user_dir: Option<PathBuf>,
        system_dir: Option<PathBuf>,
        state_dir: PathBuf,
    ) -> Self {
        Self {
            extensions: Vec::new(),
            catalog_diagnostics: Vec::new(),
            unloaded_packages: BTreeMap::new(),
            store_root_override: Some(
                user_dir
                    .clone()
                    .unwrap_or_else(|| workspace_dir.join(".test-extension-store")),
            ),
            workspace_dir,
            user_dir_override: user_dir,
            system_dirs_override: system_dir.map(|directory| vec![directory]),
            state_dir_override: Some(state_dir),
        }
    }

    /// Creates an isolated manager with explicit system roots and state directory.
    #[cfg(test)]
    fn new_isolated_with_system_dirs(
        workspace_dir: PathBuf,
        user_dir: Option<PathBuf>,
        system_dirs: Vec<PathBuf>,
        state_dir: PathBuf,
    ) -> Self {
        Self {
            extensions: Vec::new(),
            catalog_diagnostics: Vec::new(),
            unloaded_packages: BTreeMap::new(),
            store_root_override: Some(
                user_dir
                    .clone()
                    .unwrap_or_else(|| workspace_dir.join(".test-extension-store")),
            ),
            workspace_dir,
            user_dir_override: user_dir,
            system_dirs_override: Some(system_dirs),
            state_dir_override: Some(state_dir),
        }
    }

    /// Rebuilds the selected catalog and runtime contribution snapshot.
    pub fn refresh(&mut self) {
        self.refresh_inner(None);
    }

    pub(crate) fn refresh_locked(&mut self, lock: &StoreLock) {
        self.refresh_inner(Some(lock));
    }

    pub(crate) fn lock_store(&self) -> Result<StoreLock, SourceError> {
        let store = match &self.store_root_override {
            Some(root) => StorePaths::new(root.clone()),
            None => StorePaths::for_current_user()?,
        };
        store.lock(super::installer::STORE_LOCK_TIMEOUT)
    }

    fn load_state_for_refresh(
        &self,
        lock: Option<&StoreLock>,
    ) -> Result<(state::LoadedExtensionState, Option<StoreLock>), state::ExtensionStateError> {
        let loaded = state::load(self.state_dir_override.as_deref())?;
        if loaded.origin == StateOrigin::Versioned || lock.is_some() {
            return Ok((loaded, None));
        }
        let owned_lock = self.lock_store()?;
        let loaded = state::load(self.state_dir_override.as_deref())?;
        Ok((loaded, Some(owned_lock)))
    }

    fn refresh_inner(&mut self, lock: Option<&StoreLock>) {
        let loaded_state = self.load_state_for_refresh(lock);
        self.catalog_diagnostics.clear();
        self.unloaded_packages.clear();
        let mut candidates: BTreeMap<String, Vec<Extension>> = BTreeMap::new();
        let system_dirs = self
            .system_dirs_override
            .clone()
            .unwrap_or_else(super::system_extensions_dirs);
        for system_dir in canonical_unique_roots(system_dirs) {
            self.scan_directory(&system_dir, ExtensionSourceKind::System, &mut candidates);
        }
        let user_dirs = self
            .user_dir_override
            .clone()
            .map(|directory| vec![directory])
            .unwrap_or_else(super::user_extensions_dirs);
        for user_dir in canonical_unique_roots(user_dirs) {
            self.scan_managed_directory(&user_dir.join(MANAGED_DIR), &mut candidates);
            self.scan_directory(&user_dir, ExtensionSourceKind::Legacy, &mut candidates);
        }

        let (loaded_state, owned_lock) = match loaded_state {
            Ok(loaded) => loaded,
            Err(error) => {
                self.catalog_diagnostics
                    .push(ExtensionDiagnostic::new(error.code(), error.to_string()));
                self.extensions = candidates
                    .into_values()
                    .filter_map(|group| group.into_iter().next())
                    .map(|mut extension| {
                        extension.desired_state = DesiredState::Disabled;
                        extension.effective_state = EffectiveState::Disabled;
                        extension.is_active = false;
                        extension.health = ExtensionHealth::Broken;
                        extension.diagnostics.push(ExtensionDiagnostic::new(
                            error.code(),
                            "extension activation failed closed because state is unreadable",
                        ));
                        extension
                    })
                    .collect();
                return;
            }
        };
        let mut persisted_state = loaded_state.state;
        let compatibility_selection = loaded_state.origin != StateOrigin::Versioned;
        if compatibility_selection {
            // Non-versioned loads always borrow or acquire the store guard.
            let Some(lock) = lock.or(owned_lock.as_ref()) else {
                unreachable!("legacy state migration requires the store lock");
            };
            let mut migrated_selection = false;
            for (name, group) in &candidates {
                if has_source(group, ExtensionSourceKind::Legacy)
                    && has_source(group, ExtensionSourceKind::System)
                {
                    let source_identity = group
                        .iter()
                        .find(|extension| extension.source == ExtensionSourceKind::Legacy)
                        .map(|extension| extension.source_identity.clone())
                        .unwrap_or_default();
                    persisted_state.source_selections.insert(
                        name.clone(),
                        SourceSelectionRecord {
                            source: SourceSelection::User,
                            source_identity,
                        },
                    );
                    migrated_selection = true;
                    self.catalog_diagnostics.push(ExtensionDiagnostic::new(
                        "legacy_source_selection_migrated",
                        format!(
                            "preserved the legacy user-over-system selection for extension {name}"
                        ),
                    ));
                }
            }
            if let Err(error) =
                state::save(&persisted_state, self.state_dir_override.as_deref(), lock)
            {
                if loaded_state.origin == StateOrigin::Legacy || migrated_selection {
                    self.catalog_diagnostics
                        .push(ExtensionDiagnostic::new(error.code(), error.to_string()));
                    self.extensions = fail_closed_candidates(candidates, error.code());
                    return;
                }
                // Persisting the default document for a missing state file is
                // best-effort: no selection needs migrating, so the write
                // outcome must not change the read-only catalog projection.
                tracing::warn!(
                    "default extension state persistence skipped after write failure: {error:?}"
                );
            }
        }

        let mut resolved = Vec::new();
        for (name, mut group) in candidates {
            group.sort_by_key(|extension| {
                (
                    match extension.source {
                        ExtensionSourceKind::PathCopy
                        | ExtensionSourceKind::Link
                        | ExtensionSourceKind::GitHttps
                        | ExtensionSourceKind::Legacy => 0,
                        ExtensionSourceKind::System => 1,
                        ExtensionSourceKind::Conflict => 2,
                    },
                    extension.source_identity.clone(),
                )
            });
            let mut available_sources = Vec::new();
            let mut available_source_identities = BTreeMap::new();
            let system_source_identities = group
                .iter()
                .filter(|extension| extension.source == ExtensionSourceKind::System)
                .map(|extension| extension.source_identity.clone())
                .collect::<Vec<_>>();
            let system_source_conflict = system_source_identities.len() > 1;
            for extension in &group {
                if !available_sources.contains(&extension.source) {
                    available_sources.push(extension.source);
                }
                if system_source_conflict && extension.source == ExtensionSourceKind::System {
                    continue;
                }
                let key = match extension.source {
                    ExtensionSourceKind::PathCopy
                    | ExtensionSourceKind::Link
                    | ExtensionSourceKind::GitHttps
                    | ExtensionSourceKind::Legacy => "user",
                    ExtensionSourceKind::System => "system",
                    ExtensionSourceKind::Conflict => "conflict",
                };
                available_source_identities
                    .insert(key.to_string(), extension.source_identity.clone());
            }
            let selection = persisted_state.source_selections.get(&name);
            let exact_selection = selection.and_then(|selection| {
                group.iter().position(|extension| {
                    let source_matches = match selection.source {
                        SourceSelection::User => is_user_source(extension.source),
                        SourceSelection::System => extension.source == ExtensionSourceKind::System,
                    };
                    source_matches && extension.source_identity == selection.source_identity
                })
            });
            if let (Some(index), Some(selection)) = (exact_selection, selection) {
                let source_key = match selection.source {
                    SourceSelection::User => "user",
                    SourceSelection::System => "system",
                };
                available_source_identities
                    .insert(source_key.to_string(), group[index].source_identity.clone());
            }
            let selected_index = match exact_selection {
                Some(index) => Some(index),
                None if system_source_conflict => None,
                None if selection.is_none() && group.len() == 1 => Some(0),
                None => None,
            };

            let mut extension = match selected_index {
                Some(index) => group.remove(index),
                None if system_source_conflict => {
                    let mut conflict = group.remove(0);
                    conflict.source = ExtensionSourceKind::Conflict;
                    conflict.source_identity = format!("conflict:{name}");
                    conflict.health = ExtensionHealth::Conflict;
                    conflict.diagnostics.push(ExtensionDiagnostic::new(
                        "extension_system_source_conflict",
                        format!(
                            "extension {name} has multiple system installations: {}; uninstall all but one system installation before enabling it",
                            system_source_identities.join(", ")
                        ),
                    ));
                    conflict
                }
                None => {
                    let mut conflict = group.remove(0);
                    conflict.source = ExtensionSourceKind::Conflict;
                    conflict.source_identity = format!("conflict:{name}");
                    conflict.health = ExtensionHealth::Conflict;
                    conflict.diagnostics.push(ExtensionDiagnostic::new(
                        "extension_source_conflict",
                        format!(
                            "extension {name} has multiple sources; select user or system explicitly"
                        ),
                    ));
                    conflict
                }
            };
            if selection.is_some() && extension.source == ExtensionSourceKind::Conflict {
                extension.diagnostics.push(ExtensionDiagnostic::new(
                    "extension_source_selection_stale",
                    format!("saved source selection for {name} is no longer available"),
                ));
            }
            extension.available_sources = available_sources;
            extension.available_source_identities = available_source_identities;
            extension.desired_state = if persisted_state.disabled.contains(&name) {
                DesiredState::Disabled
            } else {
                DesiredState::Enabled
            };
            let can_activate = extension.desired_state == DesiredState::Enabled
                && matches!(
                    extension.health,
                    ExtensionHealth::Healthy | ExtensionHealth::Degraded
                );
            extension.is_active = can_activate;
            extension.effective_state = if can_activate {
                EffectiveState::Enabled
            } else {
                EffectiveState::Disabled
            };
            extension.activation = Activation::Immediate;
            resolved.push(extension);
        }
        self.extensions = resolved;
    }

    /// Returns active extension skill directories confined within each extension root.
    pub fn skill_dirs(&self) -> Vec<PathBuf> {
        self.extensions
            .iter()
            .filter(|extension| extension.is_active)
            .flat_map(|extension| {
                let canonical_root = extension.path.canonicalize().ok();
                extension
                    .config
                    .skills
                    .0
                    .iter()
                    .filter_map(move |skill_dir| {
                        if skill_dir.is_empty() || skill_dir.contains('\0') {
                            return None;
                        }
                        let raw = Path::new(skill_dir);
                        let candidate = if raw.is_absolute() {
                            // `hydrate_config` expands `${extensionPath}/...` to an absolute
                            // path; keep it only if it resolves inside the extension root.
                            if raw.components().any(|component| {
                                matches!(component, std::path::Component::ParentDir)
                            }) {
                                return None;
                            }
                            let root = canonical_root.as_ref()?;
                            let resolved = raw.canonicalize().ok()?;
                            if !resolved.starts_with(root) {
                                return None;
                            }
                            resolved
                        } else {
                            if skill_dir.contains('\\')
                                || raw.components().any(|component| {
                                    !matches!(component, std::path::Component::Normal(_))
                                })
                            {
                                return None;
                            }
                            let candidate = extension.path.join(raw);
                            if let (Some(root), Ok(resolved)) =
                                (&canonical_root, candidate.canonicalize())
                            {
                                if !resolved.starts_with(root) {
                                    return None;
                                }
                            }
                            candidate
                        };
                        Some(candidate)
                    })
            })
            .collect()
    }

    /// Collects active extension hook definitions.
    pub fn hook_definitions(&self) -> ExtensionHooks {
        let mut merged = ExtensionHooks::default();
        for extension in self
            .extensions
            .iter()
            .filter(|extension| extension.is_active)
        {
            merged.merge(&extension.config.hooks);
        }
        merged
    }

    /// Fingerprints the exact package content selected for this runtime snapshot.
    pub fn runtime_fingerprint(&self) -> Result<String, ExtensionDiagnostic> {
        let mut projection = Vec::new();
        for extension in self
            .extensions
            .iter()
            .filter(|extension| extension.is_active)
        {
            let digest = content_digest(&extension.path).map_err(|error| {
                ExtensionDiagnostic::new(
                    error.code(),
                    format!(
                        "failed to fingerprint runtime package {}: {error}",
                        extension.name
                    ),
                )
            })?;
            projection.push(serde_json::json!({
                "capability_fingerprint": extension.capability_fingerprint,
                "content_digest": digest,
                "name": extension.name,
                "source_identity": extension.source_identity,
            }));
        }
        super::identity::fingerprint_projection(serde_json::json!(projection)).map_err(|error| {
            ExtensionDiagnostic::new(
                "extension_generation_fingerprint_failed",
                format!("failed to fingerprint extension runtime generation: {error}"),
            )
        })
    }

    /// Returns the selected catalog entries sorted by package identity.
    pub fn list(&self) -> &[Extension] {
        &self.extensions
    }

    /// Returns the most recently prepared install candidate from staging for `name`.
    ///
    /// Install consent fails closed while a required setting is unresolved, but
    /// the candidate is not published, so settings mutations that only consult
    /// the installed catalog can never configure it. Staging payloads were
    /// already validated by preflight and survive both the pre-consent window
    /// and the rollback after a rejected consent, so they are the authoritative
    /// source of the candidate's declared settings.
    ///
    /// Each preflight for the same name leaves its own staging entry. Committing
    /// one of them removes only that entry; older entries and their operation
    /// records stay in staging. Operation ids are random, so the newest
    /// `preparedAt` decides which candidate's declared settings apply; the
    /// operation id only breaks an exact timestamp tie.
    pub fn staged_extension(&self, name: &str) -> Option<Extension> {
        let store = match &self.store_root_override {
            Some(root) => StorePaths::new(root.clone()),
            None => StorePaths::for_current_user().ok()?,
        };
        let staging_root = store.root.join(STAGING_DIR);
        let entries = std::fs::read_dir(&staging_root).ok()?;
        let mut matches: Vec<(chrono::DateTime<chrono::Utc>, String, Extension)> = Vec::new();
        for entry in entries.flatten() {
            let staged = entry.path();
            if !staged.is_dir() {
                continue;
            }
            let operation_id = entry.file_name().to_string_lossy().into_owned();
            let Ok(operation) = super::installer::read_operation(&store, &operation_id) else {
                continue;
            };
            let Ok(bytes) = std::fs::read(staged.join(MANAGED_INSTALL_METADATA_FILENAME)) else {
                continue;
            };
            let Ok(metadata) = serde_json::from_slice::<ManagedInstallationMetadata>(&bytes) else {
                continue;
            };
            let source = match metadata.source_kind {
                ManagedSourceKind::PathCopy => ExtensionSourceKind::PathCopy,
                ManagedSourceKind::Link => ExtensionSourceKind::Link,
                ManagedSourceKind::GitHttps => ExtensionSourceKind::GitHttps,
            };
            let payload = staged.join(PAYLOAD_DIR);
            if !payload.join(EXTENSION_CONFIG_FILENAME).exists() {
                continue;
            }
            if let Ok(extension) = self.load_extension(&payload, source) {
                if extension.name == name {
                    matches.push((operation.prepared_at, operation_id, extension));
                }
            }
        }
        matches.sort_by(|left, right| right.0.cmp(&left.0).then_with(|| left.1.cmp(&right.1)));
        matches
            .into_iter()
            .map(|(_, _, extension)| extension)
            .next()
    }

    /// Returns mutable entries to the runtime snapshot validator.
    pub(crate) fn list_mut(&mut self) -> &mut [Extension] {
        &mut self.extensions
    }

    /// Returns the canonical workspace root used for runtime contributions.
    pub fn workspace_dir(&self) -> &Path {
        &self.workspace_dir
    }

    /// Returns catalog-wide diagnostics, including invalid packages and state migration.
    pub fn catalog_diagnostics(&self) -> &[ExtensionDiagnostic] {
        &self.catalog_diagnostics
    }

    /// Returns the catalog diagnostics raised while loading the named package
    /// directory, which is absent from [`Self::list`] when its manifest fails.
    pub fn unloaded_package_diagnostics(&self, name: &str) -> &[ExtensionDiagnostic] {
        self.unloaded_packages
            .get(name)
            .map(Vec::as_slice)
            .unwrap_or_default()
    }

    /// Persists desired enabled state and rebuilds the catalog projection.
    pub fn set_enabled(&mut self, name: &str, enabled: bool) -> Result<Extension, String> {
        let lock = self.lock_store().map_err(|error| error.to_string())?;
        self.set_enabled_locked(name, enabled, &lock)
    }

    pub(crate) fn set_enabled_locked(
        &mut self,
        name: &str,
        enabled: bool,
        lock: &StoreLock,
    ) -> Result<Extension, String> {
        if !self
            .extensions
            .iter()
            .any(|extension| extension.name == name)
        {
            return Err(format!("extension not found: {name}"));
        }
        state::set_enabled(name, enabled, self.state_dir_override.as_deref(), lock)
            .map_err(|error| error.to_string())?;
        self.refresh_locked(lock);
        self.extensions
            .iter()
            .find(|extension| extension.name == name)
            .cloned()
            .ok_or_else(|| format!("extension not found after state update: {name}"))
    }

    /// Persists an explicit source selection and rebuilds the catalog projection.
    pub fn select_source(
        &mut self,
        name: &str,
        selection: SourceSelection,
    ) -> Result<Extension, String> {
        let lock = self.lock_store().map_err(|error| error.to_string())?;
        self.select_source_locked(name, selection, &lock)
    }

    pub(crate) fn select_source_locked(
        &mut self,
        name: &str,
        selection: SourceSelection,
        lock: &StoreLock,
    ) -> Result<Extension, String> {
        if !self
            .extensions
            .iter()
            .any(|extension| extension.name == name)
        {
            return Err(format!("extension not found: {name}"));
        }
        let source_key = match selection {
            SourceSelection::User => "user",
            SourceSelection::System => "system",
        };
        let source_identity = self
            .extensions
            .iter()
            .find(|extension| extension.name == name)
            .and_then(|extension| extension.available_source_identities.get(source_key))
            .cloned()
            .ok_or_else(|| format!("extension source not found: {name}/{source_key}"))?;
        state::select_source(
            name,
            selection,
            &source_identity,
            self.state_dir_override.as_deref(),
            lock,
        )
        .map_err(|error| error.to_string())?;
        self.refresh_locked(lock);
        self.extensions
            .iter()
            .find(|extension| extension.name == name)
            .cloned()
            .ok_or_else(|| format!("extension not found after source selection: {name}"))
    }

    /// Releases a matching adapter-owned user selection, including after removal.
    pub fn clear_user_source(&mut self, name: &str, source_identity: &str) -> Result<(), String> {
        let lock = self.lock_store().map_err(|error| error.to_string())?;
        self.clear_user_source_locked(name, source_identity, &lock)
    }

    pub(crate) fn clear_user_source_locked(
        &mut self,
        name: &str,
        source_identity: &str,
        lock: &StoreLock,
    ) -> Result<(), String> {
        state::clear_user_source(
            name,
            source_identity,
            self.state_dir_override.as_deref(),
            lock,
        )
        .map_err(|error| error.to_string())?;
        self.refresh_locked(lock);
        Ok(())
    }

    /// Returns hook local names for compatibility cleanup in hook state.
    pub fn extension_hook_names(&self, extension_name: &str) -> HashSet<String> {
        let Some(extension) = self
            .extensions
            .iter()
            .find(|extension| extension.name == extension_name)
        else {
            return HashSet::new();
        };
        let mut names = HashSet::new();
        let groups = [
            &extension.config.hooks.pre_tool_use,
            &extension.config.hooks.post_tool_use,
            &extension.config.hooks.post_tool_use_failure,
            &extension.config.hooks.user_prompt_submit,
            &extension.config.hooks.session_start,
            &extension.config.hooks.stop,
            &extension.config.hooks.before_model,
            &extension.config.hooks.after_model,
        ];
        for group in groups {
            for definition in flatten_hook_groups(group) {
                if let Some(name) = definition.name {
                    names.insert(name);
                }
            }
        }
        names
    }

    /// Records a load failure against the scanned package directory name.
    ///
    /// A package whose manifest fails to load never reaches [`Self::list`], so the
    /// directory name is the only identity a caller can resolve it by; the
    /// diagnostic is still published through [`Self::catalog_diagnostics`].
    fn push_unloaded_package_diagnostic(&mut self, package: &str, diagnostic: ExtensionDiagnostic) {
        self.unloaded_packages
            .entry(package.to_string())
            .or_default()
            .push(diagnostic.clone());
        self.catalog_diagnostics.push(diagnostic);
    }

    fn scan_directory(
        &mut self,
        directory: &Path,
        source: ExtensionSourceKind,
        candidates: &mut BTreeMap<String, Vec<Extension>>,
    ) {
        let entries = match std::fs::read_dir(directory) {
            Ok(entries) => entries,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return,
            Err(error) => {
                self.catalog_diagnostics.push(ExtensionDiagnostic::new(
                    "extension_source_unreadable",
                    format!("failed to scan {}: {error}", directory.display()),
                ));
                return;
            }
        };
        for entry in entries.flatten() {
            if entry.file_name().to_string_lossy().starts_with('.') {
                continue;
            }
            let entry_path = entry.path();
            if !entry_path.is_dir() {
                continue;
            }
            let resolved_path = match entry_path.canonicalize() {
                Ok(path) => path,
                Err(error) => {
                    self.push_unloaded_package_diagnostic(
                        &entry.file_name().to_string_lossy(),
                        ExtensionDiagnostic::new(
                            "extension_path_unreadable",
                            format!("failed to resolve {}: {error}", entry_path.display()),
                        ),
                    );
                    continue;
                }
            };
            if !resolved_path.join(EXTENSION_CONFIG_FILENAME).exists() {
                continue;
            }
            match self.load_extension(&resolved_path, source) {
                Ok(extension) => insert_candidate(candidates, extension),
                Err(diagnostic) => self.push_unloaded_package_diagnostic(
                    &entry.file_name().to_string_lossy(),
                    diagnostic,
                ),
            }
        }
    }

    fn scan_managed_directory(
        &mut self,
        directory: &Path,
        candidates: &mut BTreeMap<String, Vec<Extension>>,
    ) {
        let entries = match std::fs::read_dir(directory) {
            Ok(entries) => entries,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return,
            Err(error) => {
                self.catalog_diagnostics.push(ExtensionDiagnostic::new(
                    "extension_managed_store_unreadable",
                    format!("failed to scan {}: {error}", directory.display()),
                ));
                return;
            }
        };
        for entry in entries.flatten() {
            let installation = entry.path();
            if !installation.is_dir() {
                continue;
            }
            match self.load_managed_extension(&installation) {
                Ok(extension) => insert_candidate(candidates, extension),
                Err(diagnostic) => {
                    if let Some(extension) =
                        self.broken_link_extension(&installation, diagnostic.clone())
                    {
                        insert_candidate(candidates, extension);
                    }
                    self.push_unloaded_package_diagnostic(
                        &installation
                            .file_name()
                            .map(|name| name.to_string_lossy())
                            .unwrap_or_default(),
                        diagnostic,
                    );
                }
            }
        }
    }

    fn broken_link_extension(
        &self,
        installation: &Path,
        diagnostic: ExtensionDiagnostic,
    ) -> Option<Extension> {
        let metadata = std::fs::read(installation.join(MANAGED_INSTALL_METADATA_FILENAME))
            .ok()
            .and_then(|bytes| serde_json::from_slice::<ManagedInstallationMetadata>(&bytes).ok())?;
        if metadata.source_kind != ManagedSourceKind::Link {
            return None;
        }
        Some(Extension {
            name: metadata.name.clone(),
            version: metadata.version.clone(),
            path: installation.join(PAYLOAD_DIR),
            is_active: false,
            config: super::ExtensionConfig {
                name: metadata.name.clone(),
                version: metadata.version.clone(),
                skills: super::config::SkillsDirs(Vec::new()),
                hooks: ExtensionHooks::default(),
            },
            install_metadata: None,
            managed_install_metadata: Some(metadata.clone()),
            schema_version: super::ManifestSchemaVersion::V1,
            source: ExtensionSourceKind::Link,
            source_identity: metadata.source_identity,
            available_sources: Vec::new(),
            available_source_identities: BTreeMap::new(),
            desired_state: DesiredState::Enabled,
            effective_state: EffectiveState::Disabled,
            activation: Activation::NextSession,
            health: ExtensionHealth::Broken,
            capability_fingerprint: metadata.capability_fingerprint,
            capabilities: Vec::new(),
            diagnostics: vec![diagnostic],
            settings: Vec::new(),
            contexts: Vec::new(),
            mcp_servers: Vec::new(),
            agent_directories: Vec::new(),
        })
    }

    fn load_managed_extension(
        &self,
        installation: &Path,
    ) -> Result<Extension, ExtensionDiagnostic> {
        let metadata_path = installation.join(MANAGED_INSTALL_METADATA_FILENAME);
        let metadata_content = std::fs::read_to_string(&metadata_path).map_err(|error| {
            ExtensionDiagnostic::new(
                "extension_install_metadata_unreadable",
                format!("failed to read {}: {error}", metadata_path.display()),
            )
        })?;
        let metadata: ManagedInstallationMetadata = serde_json::from_str(&metadata_content)
            .map_err(|error| {
                ExtensionDiagnostic::new(
                    "extension_install_metadata_invalid",
                    format!("failed to parse {}: {error}", metadata_path.display()),
                )
            })?;
        if metadata.schema_version != 1 {
            return Err(ExtensionDiagnostic::new(
                "extension_install_metadata_schema_unsupported",
                format!(
                    "unsupported installation metadata schema {} in {}",
                    metadata.schema_version,
                    metadata_path.display()
                ),
            ));
        }
        if installation.file_name().and_then(|name| name.to_str()) != Some(metadata.name.as_str()) {
            return Err(ExtensionDiagnostic::new(
                "extension_install_directory_mismatch",
                format!(
                    "managed directory {} does not match package identity {}",
                    installation.display(),
                    metadata.name
                ),
            ));
        }
        let payload = installation.join(PAYLOAD_DIR);
        let payload_type = std::fs::symlink_metadata(&payload).map_err(|error| {
            ExtensionDiagnostic::new(
                "extension_managed_payload_unreadable",
                format!("failed to inspect {}: {error}", payload.display()),
            )
        })?;
        let link_expected = metadata.source_kind == ManagedSourceKind::Link;
        if payload_type.file_type().is_symlink() != link_expected {
            return Err(ExtensionDiagnostic::new(
                "extension_managed_payload_type_mismatch",
                format!(
                    "managed payload type does not match {:?} metadata: {}",
                    metadata.source_kind,
                    payload.display()
                ),
            ));
        }
        let resolved_payload = payload.canonicalize().map_err(|error| {
            ExtensionDiagnostic::new(
                "extension_managed_payload_unreadable",
                format!("failed to resolve {}: {error}", payload.display()),
            )
        })?;
        let source = match metadata.source_kind {
            ManagedSourceKind::PathCopy => ExtensionSourceKind::PathCopy,
            ManagedSourceKind::Link => ExtensionSourceKind::Link,
            ManagedSourceKind::GitHttps => ExtensionSourceKind::GitHttps,
        };
        let mut extension = self.load_extension(&resolved_payload, source)?;
        let digest = content_digest(&resolved_payload).map_err(|error| {
            ExtensionDiagnostic::new(error.code(), format!("{}: {error}", payload.display()))
        })?;
        if metadata.source_kind == ManagedSourceKind::Link {
            if extension.name != metadata.name {
                extension.health = ExtensionHealth::Broken;
                extension.diagnostics.push(ExtensionDiagnostic::new(
                    "extension_link_identity_changed",
                    "linked package identity no longer matches its installation record",
                ));
            } else if extension.capability_fingerprint != metadata.capability_fingerprint {
                extension.health = ExtensionHealth::Broken;
                extension.diagnostics.push(ExtensionDiagnostic::new(
                    "extension_link_consent_stale",
                    "linked package capability fingerprint changed; reinstall the link to review consent",
                ));
            } else if extension.version != metadata.version || digest != metadata.content_digest {
                extension.health = ExtensionHealth::Degraded;
                extension.diagnostics.push(ExtensionDiagnostic::new(
                    "extension_link_stale",
                    "linked package content changed and requires a safe-point reload",
                ));
            }
        } else if extension.name != metadata.name
            || extension.version != metadata.version
            || extension.capability_fingerprint != metadata.capability_fingerprint
            || digest != metadata.content_digest
        {
            extension.health = ExtensionHealth::Broken;
            extension.diagnostics.push(ExtensionDiagnostic::new(
                "extension_managed_payload_changed",
                "managed payload no longer matches its committed installation metadata",
            ));
        }
        extension.source_identity = metadata.source_identity.clone();
        extension.managed_install_metadata = Some(metadata);
        Ok(extension)
    }

    fn load_extension(
        &self,
        extension_root: &Path,
        source: ExtensionSourceKind,
    ) -> Result<Extension, ExtensionDiagnostic> {
        let manifest_path = extension_root.join(EXTENSION_CONFIG_FILENAME);
        let content = std::fs::read_to_string(&manifest_path).map_err(|error| {
            ExtensionDiagnostic::new(
                "extension_manifest_unreadable",
                format!("failed to read {}: {error}", manifest_path.display()),
            )
        })?;
        let parsed = parse_manifest(&content, extension_root).map_err(|error| {
            ExtensionDiagnostic::new(
                error.code(),
                format!("{}: {error}", manifest_path.display()),
            )
        })?;
        let mut config = parsed.config;
        let context = VariableContext {
            extension_path: extension_root,
            workspace_path: &self.workspace_dir,
        };
        hydrate_config(&mut config, &context);

        let metadata_path = extension_root.join(INSTALL_METADATA_FILENAME);
        let install_metadata = if metadata_path.exists() {
            let metadata = std::fs::read_to_string(&metadata_path).map_err(|error| {
                ExtensionDiagnostic::new(
                    "extension_install_metadata_unreadable",
                    format!("failed to read {}: {error}", metadata_path.display()),
                )
            })?;
            Some(
                serde_json::from_str::<InstallMetadata>(&metadata).map_err(|error| {
                    ExtensionDiagnostic::new(
                        "extension_install_metadata_invalid",
                        format!("failed to parse {}: {error}", metadata_path.display()),
                    )
                })?,
            )
        } else {
            None
        };
        let health = if parsed.diagnostics.is_empty() {
            ExtensionHealth::Healthy
        } else {
            ExtensionHealth::Degraded
        };
        Ok(Extension {
            name: config.name.clone(),
            version: config.version.clone(),
            path: extension_root.to_path_buf(),
            is_active: false,
            config,
            install_metadata,
            managed_install_metadata: None,
            schema_version: parsed.schema_version,
            source,
            source_identity: extension_root.to_string_lossy().into_owned(),
            available_sources: vec![source],
            available_source_identities: BTreeMap::new(),
            desired_state: DesiredState::Enabled,
            effective_state: EffectiveState::Disabled,
            activation: Activation::Immediate,
            health,
            capability_fingerprint: parsed.capability_fingerprint,
            capabilities: parsed.capabilities,
            diagnostics: parsed.diagnostics,
            settings: parsed.settings,
            contexts: parsed.contexts,
            mcp_servers: parsed.mcp_servers,
            agent_directories: parsed.agent_directories,
        })
    }
}

fn canonical_unique_roots(directories: Vec<PathBuf>) -> Vec<PathBuf> {
    let mut seen = HashSet::new();
    directories
        .into_iter()
        .filter(|directory| {
            let identity = directory
                .canonicalize()
                .unwrap_or_else(|_| directory.clone());
            seen.insert(identity)
        })
        .collect()
}

fn insert_candidate(candidates: &mut BTreeMap<String, Vec<Extension>>, extension: Extension) {
    let group = candidates.entry(extension.name.clone()).or_default();
    if group.iter().any(|candidate| {
        candidate.source == extension.source
            && candidate.source_identity == extension.source_identity
    }) {
        return;
    }
    group.push(extension);
}

fn has_source(group: &[Extension], source: ExtensionSourceKind) -> bool {
    group.iter().any(|extension| extension.source == source)
}

fn is_user_source(source: ExtensionSourceKind) -> bool {
    matches!(
        source,
        ExtensionSourceKind::PathCopy
            | ExtensionSourceKind::Link
            | ExtensionSourceKind::GitHttps
            | ExtensionSourceKind::Legacy
    )
}

fn fail_closed_candidates(
    candidates: BTreeMap<String, Vec<Extension>>,
    diagnostic_code: &str,
) -> Vec<Extension> {
    candidates
        .into_values()
        .filter_map(|group| group.into_iter().next())
        .map(|mut extension| {
            extension.desired_state = DesiredState::Disabled;
            extension.effective_state = EffectiveState::Disabled;
            extension.is_active = false;
            extension.health = ExtensionHealth::Broken;
            extension.diagnostics.push(ExtensionDiagnostic::new(
                diagnostic_code,
                "extension activation failed closed because state migration could not persist",
            ));
            extension
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::extension::installer::ExtensionInstaller;
    use std::fs;

    fn save_state_fixture(states: &Path, state: &state::ExtensionState) {
        let lock = StorePaths::new(states.join("fixture-store"))
            .lock(super::super::installer::STORE_LOCK_TIMEOUT)
            .unwrap();
        state::save(state, Some(states), &lock).unwrap();
    }

    fn create_extension(directory: &Path, entry: &str, manifest: &str) -> PathBuf {
        let root = directory.join(entry);
        fs::create_dir_all(&root).unwrap();
        fs::write(root.join(EXTENSION_CONFIG_FILENAME), manifest).unwrap();
        root
    }

    fn roots() -> (tempfile::TempDir, PathBuf, PathBuf, PathBuf) {
        let temporary = tempfile::tempdir().unwrap();
        let user = temporary.path().join("user");
        let system = temporary.path().join("system");
        let states = temporary.path().join("states");
        fs::create_dir_all(&user).unwrap();
        fs::create_dir_all(&system).unwrap();
        (temporary, user, system, states)
    }

    #[test]
    fn legacy_migration_preserves_state_while_the_store_is_locked() {
        let (_temporary, user, system, states) = roots();
        create_extension(
            &user,
            "example.ops",
            r#"{"schemaVersion":1,"name":"example.ops","version":"1.0.0","compatibility":{"cosh":">=0.12.0"}}"#,
        );
        fs::create_dir(&states).unwrap();
        let path = states.join(crate::state::EXTENSIONS_STATE);
        let original = br#"{"disabled":["example.ops"]}"#;
        fs::write(&path, original).unwrap();
        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user.clone()),
            Some(system),
            states.clone(),
        );
        let lock = StorePaths::new(user)
            .lock(super::super::installer::STORE_LOCK_TIMEOUT)
            .unwrap();

        manager.refresh();
        assert_eq!(fs::read(&path).unwrap(), original);
        assert_eq!(manager.list()[0].health, ExtensionHealth::Broken);
        assert!(manager
            .catalog_diagnostics()
            .iter()
            .any(|diagnostic| { diagnostic.code == "extension_store_lock_timeout" }));

        drop(lock);
        manager.refresh();
        assert_eq!(manager.list()[0].desired_state, DesiredState::Disabled);
        let loaded = state::load(Some(&states)).unwrap();
        assert_eq!(loaded.origin, StateOrigin::Versioned);
        assert!(loaded.state.disabled.contains("example.ops"));
    }

    #[test]
    fn loads_legacy_extension_and_preserves_runtime_projection() {
        let (_temporary, user, system, states) = roots();
        create_extension(
            &user,
            "my-ext",
            r#"{"name":"my-ext","version":"1.0.0","skills":[]}"#,
        );
        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user),
            Some(system),
            states,
        );
        manager.refresh();
        assert_eq!(manager.list().len(), 1);
        assert_eq!(manager.list()[0].name, "my-ext");
        assert!(manager.list()[0].is_active);
        assert_eq!(manager.list()[0].health, ExtensionHealth::Degraded);
    }

    #[test]
    fn discovers_distinct_extensions_from_all_system_roots() {
        let temporary = tempfile::tempdir().unwrap();
        let first_system = temporary.path().join("system-a");
        let second_system = temporary.path().join("system-b");
        let user = temporary.path().join("user");
        let states = temporary.path().join("states");
        fs::create_dir_all(&first_system).unwrap();
        fs::create_dir_all(&second_system).unwrap();
        fs::create_dir_all(&user).unwrap();
        save_state_fixture(&states, &state::ExtensionState::default());
        create_extension(
            &first_system,
            "zeta",
            r#"{"name":"zeta","version":"1.0.0","skills":[]}"#,
        );
        create_extension(
            &second_system,
            "alpha",
            r#"{
                "schemaVersion": 1,
                "name": "alpha",
                "version": "2.0.0",
                "compatibility": {"cosh": ">=0.12.0"},
                "hooks": {
                    "BeforeModel": [{
                        "hooks": [{
                            "type": "command",
                            "name": "raw-guard",
                            "command": "/usr/bin/true"
                        }]
                    }]
                }
            }"#,
        );

        let mut manager = ExtensionManager::new_isolated_with_system_dirs(
            PathBuf::from("/workspace"),
            Some(user),
            vec![first_system, second_system],
            states,
        );
        manager.refresh();

        assert_eq!(
            manager
                .list()
                .iter()
                .map(|extension| extension.name.as_str())
                .collect::<Vec<_>>(),
            vec!["alpha", "zeta"]
        );
        assert!(manager.list().iter().all(|extension| {
            extension.source == ExtensionSourceKind::System && extension.is_active
        }));
        assert!(
            flatten_hook_groups(&manager.hook_definitions().before_model)
                .iter()
                .any(|hook| hook.name.as_deref() == Some("raw-guard"))
        );
    }

    #[test]
    fn staged_extension_resolves_only_prepared_candidates() {
        let (_temporary, user, system, states) = roots();
        let source = tempfile::tempdir().unwrap();
        fs::write(
            source.path().join(EXTENSION_CONFIG_FILENAME),
            r#"{
                "schemaVersion":1,
                "name":"example.required",
                "version":"1.0.0",
                "compatibility":{"cosh":">=0.12.0"},
                "settings":[{
                    "key":"apiKey",
                    "type":"string",
                    "description":"required key",
                    "required":true
                }]
            }"#,
        )
        .unwrap();
        let installer = ExtensionInstaller::new(user.clone(), states.clone());
        let preflight = installer.preflight_path_copy(source.path()).unwrap();

        // A staged package without an owning operation record is ignored.
        let orphan = StorePaths::new(user.clone()).staging(&uuid::Uuid::new_v4().to_string());
        fs::create_dir_all(orphan.join(PAYLOAD_DIR)).unwrap();
        fs::write(
            orphan.join(PAYLOAD_DIR).join(EXTENSION_CONFIG_FILENAME),
            r#"{"schemaVersion":1,"name":"example.orphan","version":"1.0.0","compatibility":{"cosh":">=0.12.0"}}"#,
        )
        .unwrap();

        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user.clone()),
            Some(system),
            states.clone(),
        );
        manager.refresh();
        assert!(manager.list().is_empty());

        let staged = manager
            .staged_extension("example.required")
            .expect("prepared candidate is resolvable");
        assert_eq!(staged.name, "example.required");
        assert_eq!(staged.source, ExtensionSourceKind::PathCopy);
        assert_eq!(staged.settings.len(), 1);
        assert!(staged.settings[0].required);
        assert!(
            manager.staged_extension("example.orphan").is_none(),
            "staging without an operation record must not resolve"
        );
        assert!(manager.staged_extension("example.missing").is_none());

        installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        manager.refresh();
        assert!(
            manager.staged_extension("example.required").is_none(),
            "committed staging must no longer resolve"
        );
        assert_eq!(manager.list()[0].name, "example.required");
    }

    #[test]
    fn staged_extension_prefers_most_recently_prepared_candidate() {
        let (_temporary, user, system, states) = roots();
        let source = tempfile::tempdir().unwrap();
        fs::write(
            source.path().join(EXTENSION_CONFIG_FILENAME),
            r#"{
                "schemaVersion":1,
                "name":"example.required",
                "version":"1.0.0",
                "compatibility":{"cosh":">=0.12.0"},
                "settings":[{
                    "key":"apiKey",
                    "type":"string",
                    "description":"old key",
                    "required":true
                }]
            }"#,
        )
        .unwrap();
        let installer = ExtensionInstaller::new(user.clone(), states.clone());
        let older = installer.preflight_path_copy(source.path()).unwrap();

        fs::write(
            source.path().join(EXTENSION_CONFIG_FILENAME),
            r#"{
                "schemaVersion":1,
                "name":"example.required",
                "version":"1.1.0",
                "compatibility":{"cosh":">=0.12.0"},
                "settings":[{
                    "key":"token",
                    "type":"string",
                    "description":"new key",
                    "required":true
                }]
            }"#,
        )
        .unwrap();
        let newer = installer.preflight_path_copy(source.path()).unwrap();
        assert_ne!(older.operation_id, newer.operation_id);

        // Pin the preparation order so the result never depends on UUID order.
        let older_path = StorePaths::new(user.clone()).operation(&older.operation_id);
        let mut record: serde_json::Value =
            serde_json::from_slice(&fs::read(&older_path).unwrap()).unwrap();
        record["preparedAt"] = serde_json::Value::String(
            (chrono::Utc::now() - chrono::Duration::minutes(5)).to_rfc3339(),
        );
        fs::write(&older_path, serde_json::to_vec(&record).unwrap()).unwrap();

        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user.clone()),
            Some(system),
            states,
        );
        manager.refresh();
        assert!(manager.list().is_empty());

        let staged = manager
            .staged_extension("example.required")
            .expect("prepared candidate is resolvable");
        assert_eq!(staged.version, "1.1.0");
        assert_eq!(staged.settings.len(), 1);
        assert_eq!(staged.settings[0].key, "token");
    }

    #[cfg(unix)]
    #[test]
    fn canonical_system_root_alias_is_scanned_once() {
        let temporary = tempfile::tempdir().unwrap();
        let system = temporary.path().join("system");
        let system_alias = temporary.path().join("system-alias");
        let user = temporary.path().join("user");
        let states = temporary.path().join("states");
        fs::create_dir_all(&system).unwrap();
        fs::create_dir_all(&user).unwrap();
        std::os::unix::fs::symlink(&system, &system_alias).unwrap();
        save_state_fixture(&states, &state::ExtensionState::default());
        create_extension(
            &system,
            "shared",
            r#"{"name":"shared","version":"1.0.0","skills":[]}"#,
        );

        let mut manager = ExtensionManager::new_isolated_with_system_dirs(
            PathBuf::from("/workspace"),
            Some(user),
            vec![system_alias, system],
            states,
        );
        manager.refresh();

        assert_eq!(manager.list().len(), 1);
        assert_eq!(manager.list()[0].source, ExtensionSourceKind::System);
        assert!(manager.list()[0].is_active);
    }

    #[cfg(unix)]
    #[test]
    fn canonical_system_installation_alias_is_discovered_once() {
        let temporary = tempfile::tempdir().unwrap();
        let first_system = temporary.path().join("system-a");
        let second_system = temporary.path().join("system-b");
        let payloads = temporary.path().join("payloads");
        let user = temporary.path().join("user");
        let states = temporary.path().join("states");
        fs::create_dir_all(&first_system).unwrap();
        fs::create_dir_all(&second_system).unwrap();
        fs::create_dir_all(&payloads).unwrap();
        fs::create_dir_all(&user).unwrap();
        save_state_fixture(&states, &state::ExtensionState::default());
        let shared = create_extension(
            &payloads,
            "shared",
            r#"{"name":"shared","version":"1.0.0","skills":[]}"#,
        );
        std::os::unix::fs::symlink(&shared, first_system.join("shared")).unwrap();
        std::os::unix::fs::symlink(&shared, second_system.join("shared")).unwrap();

        let mut manager = ExtensionManager::new_isolated_with_system_dirs(
            PathBuf::from("/workspace"),
            Some(user),
            vec![first_system, second_system],
            states,
        );
        manager.refresh();

        assert_eq!(manager.list().len(), 1);
        assert_eq!(manager.list()[0].source, ExtensionSourceKind::System);
        assert!(manager.list()[0].is_active);
    }

    #[test]
    fn duplicate_system_identity_fails_closed_without_exact_selection() {
        let temporary = tempfile::tempdir().unwrap();
        let first_system = temporary.path().join("system-a");
        let second_system = temporary.path().join("system-b");
        let user = temporary.path().join("user");
        let states = temporary.path().join("states");
        fs::create_dir_all(&first_system).unwrap();
        fs::create_dir_all(&second_system).unwrap();
        fs::create_dir_all(&user).unwrap();
        save_state_fixture(&states, &state::ExtensionState::default());
        let first_installation = create_extension(
            &first_system,
            "shared",
            r#"{"name":"shared","version":"1.0.0","skills":[]}"#,
        )
        .canonicalize()
        .unwrap();
        let second_installation = create_extension(
            &second_system,
            "shared",
            r#"{"name":"shared","version":"2.0.0","skills":[]}"#,
        )
        .canonicalize()
        .unwrap();

        let mut manager = ExtensionManager::new_isolated_with_system_dirs(
            PathBuf::from("/workspace"),
            Some(user),
            vec![first_system, second_system],
            states,
        );
        manager.refresh();

        let extension = &manager.list()[0];
        assert_eq!(extension.source, ExtensionSourceKind::Conflict);
        assert_eq!(extension.health, ExtensionHealth::Conflict);
        assert_eq!(extension.effective_state, EffectiveState::Disabled);
        assert!(!extension.is_active);
        assert_eq!(
            extension.available_sources,
            vec![ExtensionSourceKind::System]
        );
        assert!(!extension.available_source_identities.contains_key("system"));
        let diagnostic = extension
            .diagnostics
            .iter()
            .find(|diagnostic| diagnostic.code == "extension_system_source_conflict")
            .unwrap();
        assert!(diagnostic
            .message
            .contains(&first_installation.to_string_lossy().into_owned()));
        assert!(diagnostic
            .message
            .contains(&second_installation.to_string_lossy().into_owned()));
        assert!(diagnostic.message.contains("uninstall all but one"));
        assert!(manager
            .select_source("shared", SourceSelection::System)
            .unwrap_err()
            .contains("extension source not found"));
    }

    #[test]
    fn duplicate_system_identity_honors_exact_persisted_selection() {
        let temporary = tempfile::tempdir().unwrap();
        let first_system = temporary.path().join("system-a");
        let second_system = temporary.path().join("system-b");
        let user = temporary.path().join("user");
        let states = temporary.path().join("states");
        fs::create_dir_all(&first_system).unwrap();
        fs::create_dir_all(&second_system).unwrap();
        fs::create_dir_all(&user).unwrap();
        create_extension(
            &first_system,
            "shared",
            r#"{"name":"shared","version":"1.0.0","skills":[]}"#,
        );
        let selected_identity = create_extension(
            &second_system,
            "shared",
            r#"{"name":"shared","version":"2.0.0","skills":[]}"#,
        )
        .canonicalize()
        .unwrap()
        .to_string_lossy()
        .into_owned();
        let mut extension_state = state::ExtensionState::default();
        extension_state.source_selections.insert(
            "shared".to_string(),
            SourceSelectionRecord {
                source: SourceSelection::System,
                source_identity: selected_identity,
            },
        );
        save_state_fixture(&states, &extension_state);

        let mut manager = ExtensionManager::new_isolated_with_system_dirs(
            PathBuf::from("/workspace"),
            Some(user),
            vec![first_system, second_system],
            states,
        );
        manager.refresh();

        let extension = &manager.list()[0];
        assert_eq!(extension.version, "2.0.0");
        assert_eq!(extension.source, ExtensionSourceKind::System);
        assert!(extension.is_active);
        assert_eq!(
            extension.available_source_identities.get("system"),
            Some(&extension.path.to_string_lossy().into_owned())
        );
        assert!(!extension
            .diagnostics
            .iter()
            .any(|diagnostic| diagnostic.code == "extension_system_source_conflict"));
    }

    #[test]
    fn duplicate_system_identity_preserves_exact_user_selection() {
        let temporary = tempfile::tempdir().unwrap();
        let first_system = temporary.path().join("system-a");
        let second_system = temporary.path().join("system-b");
        let user = temporary.path().join("user");
        let states = temporary.path().join("states");
        fs::create_dir_all(&first_system).unwrap();
        fs::create_dir_all(&second_system).unwrap();
        fs::create_dir_all(&user).unwrap();
        create_extension(
            &first_system,
            "shared",
            r#"{"name":"shared","version":"1.0.0","skills":[]}"#,
        );
        create_extension(
            &second_system,
            "shared",
            r#"{"name":"shared","version":"2.0.0","skills":[]}"#,
        );
        let selected_identity = create_extension(
            &user,
            "shared",
            r#"{"name":"shared","version":"3.0.0","skills":[]}"#,
        )
        .canonicalize()
        .unwrap()
        .to_string_lossy()
        .into_owned();
        let mut extension_state = state::ExtensionState::default();
        extension_state.source_selections.insert(
            "shared".to_string(),
            SourceSelectionRecord {
                source: SourceSelection::User,
                source_identity: selected_identity,
            },
        );
        save_state_fixture(&states, &extension_state);

        let mut manager = ExtensionManager::new_isolated_with_system_dirs(
            PathBuf::from("/workspace"),
            Some(user),
            vec![first_system, second_system],
            states,
        );
        manager.refresh();

        let extension = &manager.list()[0];
        assert_eq!(extension.version, "3.0.0");
        assert_eq!(extension.source, ExtensionSourceKind::Legacy);
        assert!(extension.is_active);
        assert!(!extension.diagnostics.iter().any(|diagnostic| {
            matches!(
                diagnostic.code.as_str(),
                "extension_system_source_conflict" | "extension_source_selection_stale"
            )
        }));
    }

    #[test]
    fn migrates_existing_user_over_system_conflict_once() {
        let (_temporary, user, system, states) = roots();
        create_extension(
            &user,
            "shared",
            r#"{"name":"shared","version":"2.0.0","skills":[]}"#,
        );
        create_extension(
            &system,
            "shared",
            r#"{"name":"shared","version":"1.0.0","skills":[]}"#,
        );
        let expected_user_identity = user
            .join("shared")
            .canonicalize()
            .unwrap()
            .to_string_lossy()
            .into_owned();
        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user),
            Some(system),
            states.clone(),
        );
        manager.refresh();
        assert_eq!(manager.list()[0].version, "2.0.0");
        assert_eq!(manager.list()[0].source, ExtensionSourceKind::Legacy);
        assert!(manager
            .catalog_diagnostics()
            .iter()
            .any(|diagnostic| diagnostic.code == "legacy_source_selection_migrated"));
        let loaded = state::load(Some(&states)).unwrap();
        assert_eq!(loaded.origin, StateOrigin::Versioned);
        assert_eq!(
            loaded.state.source_selections.get("shared"),
            Some(&SourceSelectionRecord {
                source: SourceSelection::User,
                source_identity: expected_user_identity,
            })
        );
    }

    #[test]
    fn new_conflict_fails_closed_without_selection() {
        let (_temporary, user, system, states) = roots();
        save_state_fixture(&states, &state::ExtensionState::default());
        create_extension(
            &user,
            "shared",
            r#"{"name":"shared","version":"2.0.0","skills":[]}"#,
        );
        create_extension(
            &system,
            "shared",
            r#"{"name":"shared","version":"1.0.0","skills":[]}"#,
        );
        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user),
            Some(system),
            states,
        );
        manager.refresh();
        let extension = &manager.list()[0];
        assert_eq!(extension.health, ExtensionHealth::Conflict);
        assert_eq!(extension.effective_state, EffectiveState::Disabled);
        assert!(!extension.is_active);
    }

    #[test]
    fn corrupt_state_fails_closed() {
        let (_temporary, user, system, states) = roots();
        create_extension(
            &user,
            "example",
            r#"{"name":"example","version":"1.0.0","skills":[]}"#,
        );
        fs::create_dir_all(&states).unwrap();
        fs::write(states.join(crate::state::EXTENSIONS_STATE), "not json").unwrap();
        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user),
            Some(system),
            states,
        );
        manager.refresh();
        assert_eq!(manager.list()[0].health, ExtensionHealth::Broken);
        assert!(!manager.list()[0].is_active);
    }

    #[test]
    fn missing_state_list_ignores_blocked_default_write() {
        let (_temporary, user, system, states) = roots();
        create_extension(
            &system,
            "example.ops",
            r#"{"name":"example.ops","version":"1.0.0","skills":[]}"#,
        );
        fs::create_dir_all(&states).unwrap();
        fs::create_dir(states.join(format!(".{}.tmp", crate::state::EXTENSIONS_STATE))).unwrap();
        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user),
            Some(system),
            states,
        );
        manager.refresh();
        let extension = &manager.list()[0];
        assert_eq!(extension.desired_state, DesiredState::Enabled);
        assert_eq!(extension.health, ExtensionHealth::Degraded);
        assert!(extension.is_active);
        assert!(!manager
            .catalog_diagnostics()
            .iter()
            .any(|diagnostic| { diagnostic.code == "extension_state_write_failed" }));
    }

    #[test]
    fn migrated_legacy_selection_write_failure_fails_closed() {
        let (_temporary, user, system, states) = roots();
        create_extension(
            &user,
            "shared",
            r#"{"name":"shared","version":"2.0.0","skills":[]}"#,
        );
        create_extension(
            &system,
            "shared",
            r#"{"name":"shared","version":"1.0.0","skills":[]}"#,
        );
        fs::create_dir_all(&states).unwrap();
        fs::create_dir(states.join(format!(".{}.tmp", crate::state::EXTENSIONS_STATE))).unwrap();
        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user),
            Some(system),
            states,
        );
        manager.refresh();
        let extension = &manager.list()[0];
        assert_eq!(extension.desired_state, DesiredState::Disabled);
        assert_eq!(extension.health, ExtensionHealth::Broken);
        assert!(!extension.is_active);
        assert!(manager
            .catalog_diagnostics()
            .iter()
            .any(|diagnostic| diagnostic.code == "extension_state_write_failed"));
    }

    #[test]
    fn legacy_schema_migration_write_failure_fails_closed() {
        let (_temporary, user, system, states) = roots();
        create_extension(
            &user,
            "example.ops",
            r#"{"name":"example.ops","version":"1.0.0","skills":[]}"#,
        );
        fs::create_dir_all(&states).unwrap();
        fs::write(
            states.join(crate::state::EXTENSIONS_STATE),
            r#"{"disabled":["example.ops"]}"#,
        )
        .unwrap();
        fs::create_dir(states.join(format!(".{}.tmp", crate::state::EXTENSIONS_STATE))).unwrap();
        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user),
            Some(system),
            states,
        );
        manager.refresh();
        let extension = &manager.list()[0];
        assert_eq!(extension.desired_state, DesiredState::Disabled);
        assert_eq!(extension.health, ExtensionHealth::Broken);
        assert!(manager
            .catalog_diagnostics()
            .iter()
            .any(|diagnostic| diagnostic.code == "extension_state_write_failed"));
    }

    #[cfg(unix)]
    #[test]
    fn linked_content_change_is_stale_but_capability_change_requires_consent() {
        let temporary = tempfile::tempdir().unwrap();
        let source = temporary.path().join("source");
        let user = temporary.path().join("extensions");
        let system = temporary.path().join("system");
        let states = temporary.path().join("states");
        fs::create_dir_all(&source).unwrap();
        fs::create_dir_all(&system).unwrap();
        fs::write(
            source.join(EXTENSION_CONFIG_FILENAME),
            r#"{
                "schemaVersion": 1,
                "name": "example.dev",
                "version": "1.0.0",
                "compatibility": {"cosh": ">=0.12.0"}
            }"#,
        )
        .unwrap();
        fs::write(source.join("README.md"), "one").unwrap();
        let installer = ExtensionInstaller::new(user.clone(), states.clone());
        let preflight = installer.preflight_link(&source).unwrap();
        installer
            .commit(&preflight.operation_id, &preflight.capability_fingerprint)
            .unwrap();
        let mut manager = ExtensionManager::new_isolated_with_state(
            temporary.path().join("workspace"),
            Some(user),
            Some(system),
            states,
        );

        fs::write(source.join("README.md"), "two").unwrap();
        manager.refresh();
        let extension = &manager.list()[0];
        assert_eq!(extension.health, ExtensionHealth::Degraded);
        assert!(extension.is_active);
        assert!(extension
            .diagnostics
            .iter()
            .any(|diagnostic| diagnostic.code == "extension_link_stale"));

        fs::write(
            source.join(EXTENSION_CONFIG_FILENAME),
            r#"{
                "schemaVersion": 1,
                "name": "example.dev",
                "version": "1.0.0",
                "compatibility": {"cosh": ">=0.12.0"},
                "hooks": {
                    "BeforeModel": [{
                        "hooks": [{
                            "type": "command",
                            "name": "guard",
                            "command": "/usr/bin/true"
                        }]
                    }]
                }
            }"#,
        )
        .unwrap();
        manager.refresh();
        let extension = &manager.list()[0];
        assert_eq!(extension.health, ExtensionHealth::Broken);
        assert!(!extension.is_active);
        assert!(extension
            .diagnostics
            .iter()
            .any(|diagnostic| diagnostic.code == "extension_link_consent_stale"));

        fs::remove_dir_all(&source).unwrap();
        manager.refresh();
        let extension = &manager.list()[0];
        assert_eq!(extension.name, "example.dev");
        assert_eq!(extension.source, ExtensionSourceKind::Link);
        assert_eq!(extension.health, ExtensionHealth::Broken);
        assert!(!extension.is_active);
        assert!(extension
            .diagnostics
            .iter()
            .any(|diagnostic| diagnostic.code == "extension_managed_payload_unreadable"));
    }

    #[test]
    fn desired_state_round_trip_controls_effective_state() {
        let (_temporary, user, system, states) = roots();
        create_extension(
            &user,
            "example",
            r#"{"name":"example","version":"1.0.0","skills":[]}"#,
        );
        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user),
            Some(system),
            states,
        );
        manager.refresh();
        let disabled = manager.set_enabled("example", false).unwrap();
        assert_eq!(disabled.desired_state, DesiredState::Disabled);
        assert_eq!(disabled.effective_state, EffectiveState::Disabled);
        let enabled = manager.set_enabled("example", true).unwrap();
        assert_eq!(enabled.desired_state, DesiredState::Enabled);
        assert_eq!(enabled.effective_state, EffectiveState::Enabled);
    }

    #[test]
    fn v1_mcp_capability_is_healthy_before_runtime_validation() {
        let (_temporary, user, system, states) = roots();
        create_extension(
            &user,
            "example",
            r#"{
                "schemaVersion":1,
                "name":"example.ops",
                "version":"1.0.0",
                "compatibility":{"cosh":">=0.12.0"},
                "mcpServers":{"inventory":{"transport":"stdio","command":"inventory-mcp"}}
            }"#,
        );
        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user),
            Some(system),
            states,
        );
        manager.refresh();
        let extension = &manager.list()[0];
        assert_eq!(extension.health, ExtensionHealth::Healthy);
        assert!(extension.is_active);
        assert!(extension.diagnostics.is_empty());
        assert_eq!(extension.mcp_servers.len(), 1);
    }

    #[test]
    fn skill_dirs_keeps_hydrated_in_root_paths_and_drops_escapes() {
        let (temporary, user, system, states) = roots();
        let ext_dir = user.join("example");
        let in_root_skills = ext_dir.join("skills");
        let outside_skills = temporary.path().join("outside-skills");
        fs::create_dir_all(&in_root_skills).unwrap();
        fs::create_dir_all(&outside_skills).unwrap();

        create_extension(
            &user,
            "example",
            r#"{"name":"example","version":"1.0.0","skills":["${extensionPath}/skills"]}"#,
        );
        let mut manager = ExtensionManager::new_isolated_with_state(
            PathBuf::from("/workspace"),
            Some(user),
            Some(system),
            states,
        );
        manager.refresh();

        // Hydrated `${extensionPath}/skills` is an absolute path inside the
        // extension root and must be returned by `skill_dirs()`.
        let expected = in_root_skills.canonicalize().unwrap();
        assert_eq!(manager.skill_dirs(), vec![expected.clone()]);

        // Injecting an out-of-root absolute path and a parent-traversal path
        // into the hydrated config must both be dropped.
        manager.extensions[0]
            .config
            .skills
            .0
            .push(outside_skills.to_string_lossy().into_owned());
        manager.extensions[0]
            .config
            .skills
            .0
            .push("../outside-skills".to_string());
        assert_eq!(manager.skill_dirs(), vec![expected]);
    }
}
