//! Opt-in external storage for authenticated package mappings. Transport wiring remains gated
//! until `SkillFS` supports external state; ordinary roots retain their existing file/xattr contract.

use crate::ledger::{
    Ledger,
    storage::{Directory, MAX_RECORD_BYTES},
};
use crate::service::merge;
use crate::{
    DecisionAction, SkillIdentity, SkillRoot, SkillSecError, SkillSecService, UserDecision,
};
use serde_json::{Value, json};
use std::os::unix::fs::MetadataExt as _;
use std::path::{Path, PathBuf};
use std::time::Instant;

impl SkillRoot {
    /// Binds an authenticated, inode-pinned resolver mapping to operator-provisioned state.
    /// This is a composition API, never a field accepted from an untrusted RPC request.
    ///
    /// # Errors
    /// Rejects unpinned mappings, overlapping trees, links, unsafe owners and writable state.
    pub fn with_external_state(mut self, state: impl AsRef<Path>) -> Result<Self, SkillSecError> {
        let state = SkillIdentity::new(state)?;
        if self.file_identity.is_none() {
            return Err(SkillSecError::Invalid(
                "external state requires an authenticated pinned mapping".into(),
            ));
        }
        for source in [self.identity.path(), self.io_dir.as_path()] {
            if source.starts_with(state.path()) || state.path().starts_with(source) {
                return Err(SkillSecError::Invalid(
                    "external state overlaps the source".into(),
                ));
            }
        }
        let directory = Directory::open(state.path())?;
        let state_meta = directory
            .file
            .metadata()
            .map_err(|e| crate::io_error(state.path(), e))?;
        // Lexical separation does not detect a bind-mounted alias of a source ancestor.
        for ancestor in self.io_dir.ancestors() {
            let source = Directory::open(ancestor)?;
            let meta = source
                .file
                .metadata()
                .map_err(|e| crate::io_error(ancestor, e))?;
            if (meta.dev(), meta.ino()) == (state_meta.dev(), state_meta.ino()) {
                return Err(SkillSecError::Invalid(
                    "external state aliases a source ancestor".into(),
                ));
            }
        }
        validate_directory(&directory)?;
        self.external_state = Some(state.path().to_owned());
        Ok(self)
    }

    /// Absolute per-Skill state directory derived from the complete canonical UTF-8 identity.
    #[must_use]
    pub fn external_state_directory(&self) -> Option<PathBuf> {
        self.external_state.as_ref().map(|state| {
            state.join(
                crate::integrity::digest(self.identity.path().to_string_lossy().as_bytes())
                    .trim_start_matches("sha256:"),
            )
        })
    }

    pub(crate) fn verify_external_aliases(
        &self,
        source: &Directory,
        deadline: Instant,
    ) -> Result<(), SkillSecError> {
        fn walk(
            source: &Directory,
            depth: usize,
            remaining: &mut usize,
            deadline: Instant,
        ) -> Result<(), SkillSecError> {
            if depth > 32 {
                return Err(SkillSecError::Invalid(
                    "external source exceeds directory depth".into(),
                ));
            }
            for name in source.names(deadline)? {
                if *remaining == 0 {
                    return Err(SkillSecError::Invalid(
                        "external source exceeds entry limit".into(),
                    ));
                }
                *remaining -= 1;
                if matches!(name.as_str(), ".skill-meta" | ".git") {
                    continue;
                }
                let stat = rustix::fs::statat(
                    &source.file,
                    name.as_str(),
                    rustix::fs::AtFlags::SYMLINK_NOFOLLOW,
                )
                .map_err(|e| crate::io_error(source.path.join(&name), e))?;
                match rustix::fs::FileType::from_raw_mode(stat.st_mode) {
                    rustix::fs::FileType::RegularFile if stat.st_nlink != 1 => {
                        return Err(SkillSecError::Integrity(
                            "external source contains shared file aliases".into(),
                        ));
                    }
                    rustix::fs::FileType::Directory => {
                        walk(&source.child(&name, false)?, depth + 1, remaining, deadline)?;
                    }
                    _ => {}
                }
            }
            Ok(())
        }
        if self.external_state.is_none() {
            return Ok(());
        }
        walk(source, 0, &mut 100_000, deadline)
    }

    pub(crate) fn open_ledger(
        &self,
        source: &Directory,
        create: bool,
    ) -> Result<Option<Ledger>, SkillSecError> {
        let Some(state) = &self.external_state else {
            return Ledger::open(source, create);
        };
        let root = Directory::open(state)?;
        validate_directory(&root)?;
        let path = self
            .external_state_directory()
            .ok_or_else(|| SkillSecError::Invalid("missing external state".into()))?;
        let name = path
            .file_name()
            .and_then(|name| name.to_str())
            .ok_or_else(|| SkillSecError::Invalid("invalid external identity".into()))?;
        let selected = match root.child(name, create) {
            Ok(selected) => selected,
            Err(error) if !create && crate::ledger::storage::missing(&error) => return Ok(None),
            Err(error) => return Err(error),
        };
        validate_directory(&selected)?;
        // Validate each existing directory before creating anything beneath it.
        let meta = match selected.child(".skill-meta", create) {
            Ok(meta) => meta,
            Err(error) if !create && crate::ledger::storage::missing(&error) => return Ok(None),
            Err(error) => return Err(error),
        };
        validate_directory(&meta)?;
        let versions = meta.child("versions", create)?;
        validate_directory(&versions)?;
        Ok(Some(Ledger {
            external: true,
            meta,
            versions,
        }))
    }

    pub(crate) fn required_ledger(&self, source: &Directory) -> Result<Ledger, SkillSecError> {
        self.open_ledger(source, true)?
            .ok_or_else(|| SkillSecError::Integrity("missing ledger".into()))
    }
}

fn validate_directory(directory: &Directory) -> Result<(), SkillSecError> {
    directory.verify_path()?;
    let meta = directory
        .file
        .metadata()
        .map_err(|e| crate::io_error(&directory.path, e))?;
    if meta.uid() != rustix::process::geteuid().as_raw() || meta.mode() & 0o022 != 0 {
        return Err(SkillSecError::Integrity(
            "external state requires service ownership and no group/other writes".into(),
        ));
    }
    Ok(())
}

/// Checks every snapshot entry before capture; the workload cannot race verified bytes.
pub(crate) fn validate_snapshot(root: &Directory, deadline: Instant) -> Result<(), SkillSecError> {
    fn walk(
        root: &Directory,
        depth: usize,
        remaining: &mut usize,
        deadline: Instant,
    ) -> Result<(), SkillSecError> {
        validate_directory(root)?;
        if depth > 32 {
            return Err(SkillSecError::Invalid(
                "snapshot exceeds directory depth".into(),
            ));
        }
        for name in root.names(deadline)? {
            if *remaining == 0 {
                return Err(SkillSecError::Invalid(
                    "snapshot exceeds entry limit".into(),
                ));
            }
            *remaining -= 1;
            let stat = rustix::fs::statat(
                &root.file,
                name.as_str(),
                rustix::fs::AtFlags::SYMLINK_NOFOLLOW,
            )
            .map_err(|e| crate::io_error(root.path.join(&name), e))?;
            if stat.st_uid != rustix::process::geteuid().as_raw() || stat.st_mode & 0o022 != 0 {
                return Err(SkillSecError::Integrity(
                    "unsafe external snapshot owner or permissions".into(),
                ));
            }
            match rustix::fs::FileType::from_raw_mode(stat.st_mode) {
                rustix::fs::FileType::Directory => {
                    walk(&root.child(&name, false)?, depth + 1, remaining, deadline)?;
                }
                rustix::fs::FileType::RegularFile if stat.st_nlink == 1 => {}
                _ => {
                    return Err(SkillSecError::Integrity(
                        "external snapshot contains shared aliases or special entries".into(),
                    ));
                }
            }
        }
        Ok(())
    }
    walk(root, 0, &mut 100_000, deadline)
}

fn read_generation(ledger: &Ledger, deadline: Instant) -> Result<Option<Vec<u8>>, SkillSecError> {
    match ledger
        .meta
        .read("refresh-pending.json", MAX_RECORD_BYTES, deadline)
    {
        Ok(bytes) => Ok(Some(bytes)),
        Err(error) if crate::ledger::storage::missing(&error) => Ok(None),
        Err(error) => Err(error),
    }
}

impl SkillSecService {
    /// Binds exact local package directories from trusted daemon configuration before serving.
    /// The original direct-root ownership checks remain in force; no RPC may choose state paths.
    ///
    /// # Errors
    /// Rejects unsafe state, duplicate roots and overlapping sources. Missing sources remain
    /// unavailable until a restart establishes their directory identity.
    pub fn with_external_activation(
        mut self,
        state: &Path,
        skills: &[SkillIdentity],
    ) -> Result<Self, SkillSecError> {
        if skills.is_empty() || skills.len() > 1024 {
            return Err(SkillSecError::Invalid(
                "configure 1..1024 external Skills".into(),
            ));
        }
        let state = Directory::open(state)?;
        validate_directory(&state)?;
        for (index, identity) in skills.iter().enumerate() {
            if skills[..index].iter().any(|other| {
                identity.path().starts_with(other.path())
                    || other.path().starts_with(identity.path())
            }) {
                return Err(SkillSecError::Invalid(
                    "external Skill directories must be disjoint".into(),
                ));
            }
            if self.external_roots.contains_key(identity) {
                return Err(SkillSecError::Invalid("duplicate external Skill".into()));
            }
            let exact = crate::ManagedSkillDir::exact(identity)?;
            if state.path.starts_with(identity.path()) || identity.path().starts_with(&state.path) {
                return Err(SkillSecError::Invalid(
                    "external state overlaps the source".into(),
                ));
            }
            let mut root = SkillRoot::direct(identity.path())?;
            let root = match root.pin() {
                Ok(_) => root.with_external_state(&state.path)?,
                Err(error @ SkillSecError::Io { .. })
                    if crate::ledger::storage::missing(&error) =>
                {
                    // A missing package must not disable unrelated Skills. It cannot silently
                    // acquire a new inode later: a restart must establish its trusted binding.
                    let mut unavailable =
                        SkillRoot::unavailable(identity.clone(), error.to_string());
                    unavailable.external_state = Some(state.path.clone());
                    unavailable
                }
                Err(error) => return Err(error),
            };
            if root.file_identity.is_some()
                && self
                    .external_roots
                    .values()
                    .any(|bound| bound.file_identity == root.file_identity)
            {
                return Err(SkillSecError::Invalid(
                    "external Skill directories alias the same physical directory".into(),
                ));
            }
            self.external_roots.insert(identity.clone(), root);
            let config = self
                .config
                .get_mut()
                .map_err(|_| SkillSecError::Invalid("configuration lock poisoned".into()))?;
            if !config.managed_skill_dirs.contains(&exact) {
                config.managed_skill_dirs.push(exact);
            }
        }
        Ok(self)
    }

    pub(crate) fn bind_external(&self, root: SkillRoot) -> Result<SkillRoot, SkillSecError> {
        let Some(bound) = self.external_roots.get(&root.identity) else {
            return Ok(root);
        };
        if bound.io_dir != root.io_dir {
            return Err(SkillSecError::Invalid(
                "external package binding differs from the resolver mapping".into(),
            ));
        }
        bound.verify_mapping()?;
        Ok(bound.clone())
    }

    /// Selects an already approved immutable snapshot without restoring files into the package.
    ///
    /// # Errors
    /// Rejects missing, unapproved or damaged versions; publication errors remain in the result.
    pub fn select_external_version(
        &self,
        root: &SkillRoot,
        selector: Option<&str>,
        reason: Option<&str>,
        deadline: Instant,
    ) -> Result<Value, SkillSecError> {
        if root.external_state.is_none() {
            return Err(SkillSecError::Invalid(
                "external selection requires external state".into(),
            ));
        }
        self.with_locked_root(root, deadline, |source, key| {
            let ledger = root.required_ledger(source)?;
            let latest = ledger
                .latest(key, &root.identity, true, deadline)?
                .ok_or_else(|| SkillSecError::Invalid("no trusted versions".into()))?;
            let id = selector.ok_or_else(|| {
                SkillSecError::Invalid("external rollback requires an explicit version".into())
            })?;
            let selected = ledger.version(id, key, &root.identity, deadline)?;
            if !matches!(
                selected.scan_status,
                crate::ScanStatus::Pass | crate::ScanStatus::Warn
            ) && !selected.user_decision.as_ref().is_some_and(|d| {
                matches!(
                    d.action,
                    DecisionAction::Allow | DecisionAction::AlwaysAllow | DecisionAction::Rollback
                )
            }) {
                return Err(SkillSecError::Invalid(
                    "snapshot has not been approved".into(),
                ));
            }
            if selected
                .user_decision
                .as_ref()
                .is_some_and(|d| d.action == DecisionAction::Block)
            {
                return Err(SkillSecError::Invalid("snapshot is revoked".into()));
            }
            let content = ledger.snapshot(&selected, deadline)?;
            let mut manifest = selected;
            manifest.version_id = ledger.next_id(Some(&latest), deadline)?;
            manifest.previous_version_id = Some(latest.version_id);
            manifest.previous_manifest_signature = latest.signature.map(|s| s.value);
            manifest.user_decision = Some(UserDecision {
                action: DecisionAction::Rollback,
                target_version_id: Some(id.into()),
                reason: reason.map(str::to_owned),
            });
            merge(&mut manifest, Vec::new());
            key.sign_manifest(&mut manifest)?;
            ledger.commit(&manifest, &content, true, deadline, || {
                root.verify_mapping()
            })?;
            let activation =
                crate::service::activation::refresh_locked(&ledger, source, key, root, deadline);
            Ok(crate::service::activation::decision_payload(
                &manifest,
                &activation,
                true,
            ))
        })
    }

    /// Retries a pending reload using the consumer's authenticated transport callback.
    /// The callback receives only canonical identity, runs outside the Skill lock, and must
    /// acknowledge installation of the latest mapping in both views. No target is sent.
    ///
    /// # Errors
    /// Rejects ordinary roots, unsafe state and deadlines. Lost acknowledgements remain durable.
    pub fn refresh_external(
        &self,
        root: &SkillRoot,
        deadline: Instant,
        reload: impl FnOnce(&SkillIdentity) -> Result<bool, SkillSecError>,
    ) -> Result<Value, SkillSecError> {
        if root.external_state.is_none() {
            return Err(SkillSecError::Invalid(
                "external refresh requires external state".into(),
            ));
        }
        let before = self.with_locked_root(root, deadline, |source, _| {
            let ledger = root.required_ledger(source)?;
            Ok((
                ledger
                    .meta
                    .read("activation.json", MAX_RECORD_BYTES, deadline)?,
                read_generation(&ledger, deadline)?,
            ))
        })?;
        // The consumer can query the decision provider here without deadlocking on this Skill.
        let ack = reload(&root.identity);
        self.with_locked_root(root, deadline, |source, _| {
            let ledger = root.required_ledger(source)?;
            let current = ledger.meta.read("activation.json", MAX_RECORD_BYTES, deadline)?;
            let generation = read_generation(&ledger, deadline)?;
            let confirmed = matches!(ack, Ok(true)) && before == (current, generation);
            if confirmed { ledger.meta.remove_child("refresh-pending.json", deadline)?; }
            // Another refresh may already have confirmed this publication while our callback
            // was in flight. Report durable state, rather than resurrecting pending in output.
            let pending = read_generation(&ledger, deadline)?.is_some();
            Ok(json!({"canonicalSkillDir":root.identity,"refreshPending":pending,"activationPending":pending,"refreshError":ack.err().map(|e| e.to_string())}))
        })
    }

    /// Read-only external provider boundary; queries never publish or trigger a reload.
    /// This opt-in extension deliberately leaves the legacy provider protocol unchanged.
    ///
    /// # Errors
    /// Rejects legacy mappings; invalid state is returned as an explicit hidden decision.
    pub fn external_decision(
        &self,
        root: &SkillRoot,
        deadline: Instant,
    ) -> Result<Value, SkillSecError> {
        if root.external_state.is_none() {
            return Err(SkillSecError::Invalid(
                "external provider contract is required".into(),
            ));
        }
        let decision = self.with_locked_root(root, deadline, |source, key| {
            let ledger = root
                .open_ledger(source, false)?
                .ok_or_else(|| SkillSecError::Integrity("external ledger is missing".into()))?;
            ledger.latest(key, &root.identity, true, deadline)?;
            let record: crate::activation::ActivationContract = serde_json::from_slice(
                &ledger
                    .meta
                    .read("activation.json", MAX_RECORD_BYTES, deadline)?,
            )?;
            if record.schema_version != 1 {
                return Err(SkillSecError::Invalid(
                    "unsupported activation schema".into(),
                ));
            }
            let status = crate::service::check_locked(source, key, root, deadline)?;
            let selected = crate::activation::summary(Some(&ledger), key, root, &status, deadline)?;
            let target = selected["target"]
                .as_str()
                .filter(|t| *t != crate::activation::PENDING_TARGET);
            if record.target.as_deref() != target {
                return Err(SkillSecError::Integrity(
                    "activation differs from trusted selection".into(),
                ));
            }
            Ok((record.target, read_generation(&ledger, deadline)?.is_some()))
        });
        if matches!(decision, Err(SkillSecError::Timeout)) {
            return Err(SkillSecError::Timeout);
        }
        let (target, refresh_pending) = decision.unwrap_or((None, true));
        Ok(
            json!({"canonicalSkillDir":root.identity,"decision":if target.is_some() {"fallback"} else {"hidden"},"targetKind":if target.is_some() {json!("relative_to_state_dir")} else {Value::Null}, "target":target,"refreshPending":refresh_pending}),
        )
    }
}

#[cfg(test)]
mod tests;
