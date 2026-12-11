//! Shared orchestration and per-canonical-Skill serialization for every Ledger consumer.

pub use commands::InitOptions;
pub(crate) use commands::{batch, require_batch_roots, with_key};

use crate::ledger::Ledger;
use crate::ledger::central::CentralPublisher;
use crate::ledger::content::Content;
use crate::ledger::storage::{Directory, EntryIdentity, MAX_RECORD_BYTES, missing, set_owner};
use crate::scanner::{ScanTree, ScannerRegistry, requested_names, scan_entry};
use crate::{
    DecisionAction, HashDiff, KeyStore, Manifest, ScanEntry, ScanStatus, SigningIdentity,
    SkillIdentity, SkillSecConfig, SkillSecError, check_deadline, io_error,
};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::os::unix::fs::MetadataExt as _;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, TryLockError, Weak};
use std::time::{Duration, Instant};

/// Authority established when the request was authorized; revalidated under the Skill lock.
#[derive(Debug, Clone)]
pub(crate) enum RootAccess {
    /// The caller must still own the verified directory.
    Owner(u32),
    /// The caller must still hold read and search access at execution time.
    Shared(crate::access::Caller),
}

/// Trusted mapping produced by the daemon's configured resolver, never decoded from RPC parameters.
#[derive(Debug, Clone)]
pub struct SkillRoot {
    /// Stable source identity shared by source and live aliases.
    pub identity: SkillIdentity,
    /// Physical directory supplied by the verified resolver or equal to the direct source path.
    pub io_dir: PathBuf,
    file_identity: Option<(u64, u64)>,
    resolution_error: Option<String>,
    host_backed: bool,
    access: Option<RootAccess>,
}

impl SkillRoot {
    /// Uses the canonical path directly when no `SkillFS` mapping applies.
    ///
    /// # Errors
    /// Rejects relative, ambiguous or traversal-containing paths.
    pub fn direct(path: impl AsRef<Path>) -> Result<Self, SkillSecError> {
        let identity = SkillIdentity::new(path)?;
        Ok(Self {
            io_dir: identity.path().into(),
            identity,
            file_identity: None,
            resolution_error: None,
            host_backed: true,
            access: None,
        })
    }

    /// Separates source identity from a physical path authenticated by the runtime resolver.
    ///
    /// # Errors
    /// Rejects an invalid physical path. The caller must authenticate the mapping before calling.
    pub fn resolved(identity: SkillIdentity, io_dir: PathBuf) -> Result<Self, SkillSecError> {
        SkillIdentity::new(&io_dir)?;
        Ok(Self {
            identity,
            io_dir,
            file_identity: None,
            resolution_error: None,
            host_backed: false,
            access: None,
        })
    }
    /// Preserves a per-Skill resolver failure in aggregate results without reading the FUSE view.
    pub fn unavailable(identity: SkillIdentity, message: String) -> Self {
        Self {
            io_dir: identity.path().into(),
            identity,
            file_identity: None,
            resolution_error: Some(message),
            host_backed: false,
            access: None,
        }
    }

    /// Pins the physical directory returned by an authenticated shared-path resolver.
    ///
    /// # Errors
    /// Rejects a replacement directory or unsafe traversal before accepting the mapping.
    pub fn with_file_identity(mut self, device: u64, inode: u64) -> Result<Self, SkillSecError> {
        self.file_identity = Some((device, inode));
        self.open_verified()?;
        Ok(self)
    }

    /// Pins the direct directory whose ownership authorized this request.
    ///
    /// The returned handle is the object the caller's access was evaluated on; every later
    /// operation reopens the path and rejects a replaced device or inode.
    ///
    /// # Errors
    /// Rejects an unavailable mapping or unsafe traversal.
    pub(crate) fn pin(&mut self) -> Result<Directory, SkillSecError> {
        let directory = self.open_verified()?;
        if self.file_identity.is_none() {
            let meta = directory
                .file
                .metadata()
                .map_err(|e| io_error(&self.io_dir, e))?;
            self.file_identity = Some((meta.dev(), meta.ino()));
        }
        Ok(directory)
    }

    /// Whether this root is the host directory itself rather than an authenticated mount view.
    pub(crate) fn host_backed(&self) -> bool {
        self.host_backed
    }

    pub(crate) fn open_verified(&self) -> Result<Directory, SkillSecError> {
        if [self.identity.path(), self.io_dir.as_path()]
            .iter()
            .any(|path| {
                path.components()
                    .any(|part| part.as_os_str() == ".skill-meta")
            })
        {
            return Err(SkillSecError::Invalid(
                "Skill root must be outside reserved Ledger metadata".into(),
            ));
        }
        if let Some(message) = &self.resolution_error {
            return Err(SkillSecError::Integrity(message.clone()));
        }
        let directory = Directory::open(&self.io_dir)?;
        if let Some(expected) = self.file_identity {
            let meta = directory
                .file
                .metadata()
                .map_err(|e| io_error(&self.io_dir, e))?;
            if (meta.dev(), meta.ino()) != expected {
                return Err(SkillSecError::Integrity(
                    "resolved Skill directory identity changed".into(),
                ));
            }
        }
        Ok(directory)
    }

    pub(crate) fn verify_mapping(&self) -> Result<(), SkillSecError> {
        if self.file_identity.is_some() || self.resolution_error.is_some() {
            self.open_verified()?;
        }
        Ok(())
    }

    /// Records the authority the request was authorized with so execution can recheck it.
    pub(crate) fn authorize(&mut self, access: RootAccess) {
        self.access = Some(access);
    }

    /// Re-evaluates the carried authority on the verified directory after the lock wait.
    ///
    /// The check must run on the descriptor every operation consumes, so an ownership
    /// transfer or revoked shared access during the queue denies before any I/O or state
    /// change rather than relying on the earlier preparation verdict.
    ///
    /// # Errors
    /// Denies a directory that is no longer owned or accessible, and propagates descriptor
    /// or deadline failures.
    pub(crate) fn revalidate(
        &self,
        directory: &Directory,
        deadline: Instant,
    ) -> Result<(), SkillSecError> {
        match &self.access {
            None => Ok(()),
            Some(RootAccess::Owner(uid)) => {
                let owner = directory
                    .file
                    .metadata()
                    .map_err(|e| io_error(&self.io_dir, e))?
                    .uid();
                if owner == *uid {
                    Ok(())
                } else {
                    Err(SkillSecError::OwnershipDenied(self.identity.clone()))
                }
            }
            Some(RootAccess::Shared(caller)) => {
                if crate::access::readable(directory, caller, deadline)? {
                    Ok(())
                } else {
                    Err(SkillSecError::OwnershipDenied(self.identity.clone()))
                }
            }
        }
    }
}

/// Scanner selection and explicit rescanning, independent of transport defaults.
#[derive(Debug, Clone, Default)]
pub struct ScanOptions {
    /// None or empty selects the two built-ins; custom scanners remain import-only.
    pub scanners: Option<Vec<String>>,
    /// Replaces existing results even when content is unchanged.
    pub force: bool,
}

/// One daemon-owned service, shared by CLI actions and background actors.
pub struct SkillSecService {
    pub(crate) config: Mutex<SkillSecConfig>,
    config_path: Option<PathBuf>,
    central: Option<CentralPublisher>,
    pub(crate) registry: ScannerRegistry,
    key_initialization: Mutex<()>,
    pub(crate) active_requests: std::sync::atomic::AtomicUsize,
    locks: Mutex<BTreeMap<SkillIdentity, Weak<Mutex<()>>>>,
}

impl SkillSecService {
    /// Opens explicitly provisioned private state without initializing or replacing a key.
    ///
    /// # Errors
    /// Rejects unsafe state paths and permissions.
    pub fn new(config: SkillSecConfig, registry: ScannerRegistry) -> Result<Self, SkillSecError> {
        config.validate()?;
        let key_store = KeyStore::open(&config.state_dir)?;
        // Crash recovery, once per process: an interrupted initialize can strand a full private key in a `.key-` temporary that
        // nothing else reclaims. The sweep is age-guarded, so it never races
        // a concurrent initializer's in-flight temporary.
        key_store.reclaim_temporaries(Instant::now() + Duration::from_secs(5))?;
        Ok(Self {
            config: Mutex::new(config),
            config_path: None,
            central: None,
            registry,
            key_initialization: Mutex::new(()),
            active_requests: std::sync::atomic::AtomicUsize::new(0),
            locks: Mutex::new(BTreeMap::new()),
        })
    }

    /// Initializes the current system key without touching any Skill or scanning a baseline.
    ///
    /// # Errors
    /// Propagates unsafe existing key/state and persistence errors.
    pub fn initialize(&self) -> Result<Value, SkillSecError> {
        self.initialize_with_deadline(Instant::now() + Duration::from_secs(30))
    }

    /// Initializes keys within the caller deadline, without replacing current trust.
    ///
    /// # Errors
    /// Rejects unsafe keys and exhausted deadlines.
    pub fn initialize_with_deadline(&self, deadline: Instant) -> Result<Value, SkillSecError> {
        let _initialization = timed_lock(&self.key_initialization, deadline)?;
        let store = KeyStore::open(&self.config()?.state_dir)?;
        let created = match store.load() {
            Ok(_) => false,
            Err(error) if missing(&error) => true,
            Err(error) => return Err(error),
        };
        let key = store.initialize()?;
        Ok(json!({"initialized":true,"keyFingerprint":key.fingerprint(),"keyCreated":created}))
    }

    /// Uses the same system configuration file loaded by daemon composition for exact-path memory.
    ///
    /// # Errors
    /// Rejects invalid absolute configuration paths.
    pub fn with_config_path(mut self, path: PathBuf) -> Result<Self, SkillSecError> {
        SkillIdentity::new(&path)?;
        self.config_path = Some(path);
        Ok(self)
    }

    /// Enables administrator-configured central publication; the embedded Ledger
    /// stays authoritative and failures surface in each activation result.
    #[must_use]
    pub fn with_central_store(mut self, publisher: CentralPublisher) -> Self {
        self.central = Some(publisher);
        self
    }

    pub(crate) fn central_store(&self) -> Option<&CentralPublisher> {
        self.central.as_ref()
    }

    pub(crate) fn config(&self) -> Result<SkillSecConfig, SkillSecError> {
        Ok(self.config.lock().map_err(|_| poisoned())?.clone())
    }

    /// Configured scanner inventory for CLI discovery and status.
    pub fn scanners(&self) -> &ScannerRegistry {
        &self.registry
    }

    /// Validates scanner selection before initializing keys, then commits scanned staged bytes.
    ///
    /// # Errors
    /// Rejects invalid selection, unsafe keys or paths, insufficient coverage, changes and deadlines.
    pub fn scan(
        &self,
        root: &SkillRoot,
        options: &ScanOptions,
        deadline: Instant,
    ) -> Result<Value, SkillSecError> {
        let requested = requested_names(options.scanners.as_deref())?;
        let key = self.initialize_with_deadline(deadline)?;
        Ok(with_key(
            self.scan_selected(root, &requested, options.force, deadline)?,
            &key,
        ))
    }

    // Public operations validate selection before key changes; baseline reuses this per-Skill body.
    fn scan_selected(
        &self,
        root: &SkillRoot,
        requested: &[String],
        force: bool,
        deadline: Instant,
    ) -> Result<Value, SkillSecError> {
        self.with_locked_root(root, deadline, |directory, key| {
            self.recover_rollback(root, directory, key, deadline)?;
            validate_skill(directory)?;
            let ledger = required_ledger(directory)?;
            // Preserve a complete signed commit interrupted before latest.json publication.
            ledger.repair_latest(key, &root.identity, deadline)?;
            let content = Content::capture(directory, false, deadline)?;
            let original = ScanTree::open(&root.io_dir, deadline)?;
            let (mut manifest, state, new_version) =
                prepare(&ledger, root, key, &content, deadline)?;
            let to_run: Vec<_> = requested
                .iter()
                .filter(|name| {
                    force || new_version || !manifest.scans.iter().any(|s| &s.scanner == *name)
                })
                .cloned()
                .collect();
            if to_run.is_empty() {
                content.unchanged(directory, &original, deadline)?;
                let mut result = self.noop(root, &manifest, requested, deadline);
                result["activation"] = refresh_locked(
                    self.central_store(),
                    &ledger,
                    directory,
                    key,
                    root,
                    deadline,
                );
                return Ok(result);
            }
            let (staging_dir, tree) =
                content.scan_tree(&self.config()?.state_dir, &original, deadline)?;
            let mut entries = self.registry.scan_tree(&tree, &to_run, deadline)?;
            if entries.is_empty() {
                if new_version {
                    return Err(SkillSecError::Scanner(
                        "cannot establish trust without scanner results".into(),
                    ));
                }
                content.unchanged(directory, &original, deadline)?;
                let mut result = self.noop(root, &manifest, &to_run, deadline);
                result["activation"] = refresh_locked(
                    self.central_store(),
                    &ledger,
                    directory,
                    key,
                    root,
                    deadline,
                );
                return Ok(result);
            }
            canonicalize_entries(&mut entries, staging_dir.path(), root)?;
            let scanners_run: Vec<_> = entries.iter().map(|s| s.scanner.clone()).collect();
            merge(&mut manifest, entries);
            key.sign_manifest(&mut manifest)?;
            ledger.commit(&manifest, &content, new_version, deadline, || {
                content.unchanged(directory, &original, deadline)
            })?;
            let skipped: Vec<_> = requested
                .iter()
                .filter(|name| !to_run.contains(name))
                .cloned()
                .collect();
            let mut result = scan_payload(&manifest, new_version, &scanners_run, "scanned");
            self.remember(root, &mut result, deadline);
            result["skippedScanners"] = json!(skipped);
            recovery_event(&mut result, state, "scan", &manifest, &scanners_run);
            result["activation"] = refresh_locked(
                self.central_store(),
                &ledger,
                directory,
                key,
                root,
                deadline,
            );
            Ok(result)
        })
    }

    /// Validates imported findings before initializing keys and certifying captured content.
    ///
    /// # Errors
    /// Rejects invalid findings, keys, paths, changed content and expired execution deadlines.
    pub fn certify(
        &self,
        root: &SkillRoot,
        scanner: &str,
        version: Option<&str>,
        findings: &Value,
        deadline: Instant,
    ) -> Result<Value, SkillSecError> {
        let parsed = self.registry.parse_external(scanner, findings)?;
        let key_status = self.initialize_with_deadline(deadline)?;
        let result = self.with_locked_root(root, deadline, |directory, key| {
            self.recover_rollback(root, directory, key, deadline)?;
            validate_skill(directory)?;
            let ledger = required_ledger(directory)?;
            let content = Content::capture(directory, false, deadline)?;
            let original = ScanTree::open(&root.io_dir, deadline)?;
            let (mut manifest, state, new_version) =
                prepare(&ledger, root, key, &content, deadline)?;
            let mut entries = vec![scan_entry(
                scanner.into(),
                version.unwrap_or("unknown").into(),
                parsed.findings,
            )];
            canonicalize_entries(&mut entries, &root.io_dir, root)?;
            merge(&mut manifest, entries);
            key.sign_manifest(&mut manifest)?;
            ledger.commit(&manifest, &content, new_version, deadline, || {
                content.unchanged(directory, &original, deadline)
            })?;
            let scanners_run = vec![scanner.to_owned()];
            let mut result = scan_payload(&manifest, new_version, &scanners_run, "scanned");
            if !parsed.warnings.is_empty() {
                result["warnings"] = json!(parsed.warnings);
            }
            self.remember(root, &mut result, deadline);
            recovery_event(&mut result, state, "certify", &manifest, &scanners_run);
            result["activation"] = refresh_locked(
                self.central_store(),
                &ledger,
                directory,
                key,
                root,
                deadline,
            );
            Ok(result)
        })?;
        Ok(with_key(result, &key_status))
    }

    /// Returns none/pass/warn/deny/drifted/tampered without requiring a snapshot.
    ///
    /// # Errors
    /// Reports unavailable keys for existing history, inaccessible source content and deadlines.
    pub fn check(&self, root: &SkillRoot, deadline: Instant) -> Result<Value, SkillSecError> {
        self.with_locked_directory(root, deadline, |directory| {
            validate_skill(directory)?;
            let empty = Ledger::open(directory, false).and_then(|ledger| match ledger {
                Some(ledger) => ledger_has_history(&ledger, deadline).map(|present| !present),
                None => Ok(true),
            });
            match empty {
                Ok(true) => {
                    let mut result = safe_metadata(root);
                    result["status"] = json!("none");
                    return Ok(result);
                }
                Err(SkillSecError::Timeout) => return Err(SkillSecError::Timeout),
                _ => {}
            }
            let key = KeyStore::open(&self.config()?.state_dir)?.load()?;
            check_locked(directory, &key, root, deadline)
        })
    }

    /// Audits every reserved version, parent signature and optionally snapshot content.
    ///
    /// # Errors
    /// Reports unavailable keys, unsafe directories or deadlines outside per-artifact findings.
    pub fn audit(
        &self,
        root: &SkillRoot,
        verify_snapshots: bool,
        deadline: Instant,
    ) -> Result<Value, SkillSecError> {
        self.with_locked_directory(root, deadline, |directory| {
            validate_skill(directory)?;
            match Ledger::open(directory, false)? {
                Some(ledger) if ledger_has_history(&ledger, deadline)? => {
                    let key = KeyStore::open(&self.config()?.state_dir)?.load()?;
                    ledger.audit(&key, &root.identity, verify_snapshots, deadline)
                }
                _ => Ok(json!({"canonicalSkillDir":root.identity,"skillName":root.identity.name(),"valid":true,"versions_checked":0,"errors":[],"message":"No versions found — nothing to audit"})),
            }
        })
    }

    /// Exports a trusted version into an existing, empty directory owned by the authenticated caller.
    ///
    /// The CLI creates the directory as its own user; the daemon never creates arbitrary parents.
    /// `caller_uid` must come from peer credentials, never request JSON.
    ///
    /// # Errors
    /// Rejects unsafe destinations, untrusted versions/snapshots, failed writes and expired deadlines.
    pub fn export(
        &self,
        root: &SkillRoot,
        selector: &str,
        output: &Path,
        caller_uid: u32,
        deadline: Instant,
    ) -> Result<Value, SkillSecError> {
        SkillIdentity::new(output)?;
        if output.starts_with(&root.io_dir) || output.starts_with(&self.config()?.state_dir) {
            return Err(SkillSecError::Invalid(
                "export must be outside Skill and daemon state".into(),
            ));
        }
        let destination = Directory::open(output)?;
        let meta = destination
            .file
            .metadata()
            .map_err(|e| io_error(output, e))?;
        if meta.uid() != caller_uid
            || meta.mode() & 0o022 != 0
            || !destination.names(deadline)?.is_empty()
        {
            return Err(SkillSecError::Invalid(
                "export directory must be empty, caller-owned and not group/world writable".into(),
            ));
        }
        self.with_skill(root, deadline, |directory, key| {
            let ledger = Ledger::open(directory, false)?.ok_or_else(|| SkillSecError::Integrity("Skill has no versions".into()))?;
            let selected;
            let selector = if selector == "active" {
                let status = check_locked(directory, key, root, deadline)?;
                let summary = crate::activation::summary(Some(&ledger), key, root, &status, deadline)?;
                selected = summary["activeVersionId"].as_str().ok_or_else(|| SkillSecError::Integrity("Skill has no active version".into()))?.to_owned();
                selected.as_str()
            } else { selector };
            let manifest = if selector == "latest" {
                ledger.latest(key, &root.identity, true, deadline)?.ok_or_else(|| SkillSecError::Integrity("Skill has no latest version".into()))?
            } else { ledger.version(selector, key, &root.identity, deadline)? };
            let content = ledger.snapshot(&manifest, deadline)?;
            // Artifacts this invocation created, paired with the filesystem
            // identity observed at creation. The cleanup below removes only
            // entries still carrying a recorded identity: a competing export
            // that raced past the empty-destination check owns the names it
            // created (fresh_child and the NOREPLACE write_atomic fail with
            // EEXIST instead of claiming them), so its output — partial or
            // complete — is never deleted by this call's error path.
            let mut created: Vec<(&'static str, EntryIdentity)> = Vec::new();
            let outcome = (|| {
                let snapshot = destination.fresh_child("snapshot")?;
                if let Ok(identity) = EntryIdentity::of(&snapshot.file, &snapshot.path) {
                    created.push(("snapshot", identity));
                }
                content.write_owned(&snapshot, deadline, Some(caller_uid))?;
                if Content::capture(&snapshot, true, deadline)?.hashes() != manifest.file_hashes {
                    return Err(SkillSecError::Integrity("export content changed during creation".into()));
                }
                let record = destination.write_atomic("manifest.json", &serde_json::to_vec(&manifest)?, false)?;
                if let Ok(identity) = EntryIdentity::of(&record, &output.join("manifest.json")) {
                    created.push(("manifest.json", identity));
                }
                set_owner(&record, caller_uid, &output.join("manifest.json"))?;
                let report = destination.write_atomic("findings.json", &serde_json::to_vec(&findings(&manifest))?, false)?;
                if let Ok(identity) = EntryIdentity::of(&report, &output.join("findings.json")) {
                    created.push(("findings.json", identity));
                }
                set_owner(&report, caller_uid, &output.join("findings.json"))?;
                destination.verify_path()?;
                Ok(json!({"canonicalSkillDir":root.identity,"skillName":root.identity.name(),"versionId":manifest.version_id,
                    "output":output,"snapshot":output.join("snapshot"),"manifest":output.join("manifest.json"),"findings":output.join("findings.json")}))
            })();
            if outcome.is_err() {
                // A failed export must not leave a partial tree that blocks
                // the same --output with the "must be empty" guard. Removals
                // go through the pinned directory handle, so they clean up
                // the entries this call created even if the path was swapped;
                // each removal is identity-checked so artifacts owned by a
                // competing writer survive, and failures are swallowed so the
                // original error is returned.
                let cleanup = Instant::now() + Duration::from_secs(5);
                while let Some((name, identity)) = created.pop() {
                    let _ = destination.remove_child_if_same(name, &identity, cleanup);
                }
            }
            outcome
        })
    }

    pub(crate) fn with_skill<T>(
        &self,
        root: &SkillRoot,
        deadline: Instant,
        operation: impl FnOnce(&Directory, &SigningIdentity) -> Result<T, SkillSecError>,
    ) -> Result<T, SkillSecError> {
        self.with_locked_root(root, deadline, |directory, key| {
            validate_skill(directory)?;
            operation(directory, key)
        })
    }

    fn with_locked_root<T>(
        &self,
        root: &SkillRoot,
        deadline: Instant,
        operation: impl FnOnce(&Directory, &SigningIdentity) -> Result<T, SkillSecError>,
    ) -> Result<T, SkillSecError> {
        self.with_locked_directory(root, deadline, |directory| {
            let key = KeyStore::open(&self.config()?.state_dir)?.load()?;
            operation(directory, &key)
        })
    }

    fn with_locked_directory<T>(
        &self,
        root: &SkillRoot,
        deadline: Instant,
        operation: impl FnOnce(&Directory) -> Result<T, SkillSecError>,
    ) -> Result<T, SkillSecError> {
        let lock = self.skill_lock(&root.identity)?;
        let _guard = timed_lock(&lock, deadline)?;
        check_deadline(deadline)?;
        let directory = root.open_verified()?;
        root.revalidate(&directory, deadline)?;
        operation(&directory)
    }

    fn skill_lock(&self, identity: &SkillIdentity) -> Result<Arc<Mutex<()>>, SkillSecError> {
        let mut locks = self.locks.lock().map_err(|_| poisoned())?;
        locks.retain(|_, value| value.strong_count() != 0);
        if let Some(lock) = locks.get(identity).and_then(Weak::upgrade) {
            return Ok(lock);
        }
        let lock = Arc::new(Mutex::new(()));
        locks.insert(identity.clone(), Arc::downgrade(&lock));
        Ok(lock)
    }

    fn remember(&self, root: &SkillRoot, result: &mut Value, deadline: Instant) {
        let Some(path) = &self.config_path else {
            return;
        };
        let saved = (|| {
            let mut config = timed_lock(&self.config, deadline)?;
            let exact = !root.host_backed;
            let entry = crate::ManagedSkillDir::exact(&root.identity)?;
            if config.managed_skill_dirs.iter().any(|pattern| {
                if exact {
                    pattern == &entry
                } else {
                    pattern.contains(&root.identity)
                }
            }) {
                return Ok(());
            }
            for pattern in crate::config::remember(path, &root.identity, exact, deadline)? {
                if !config.managed_skill_dirs.contains(&pattern) {
                    config.managed_skill_dirs.push(pattern);
                }
            }
            Ok::<_, SkillSecError>(())
        })();
        if let Err(error) = saved {
            let warning =
                format!("Skill was processed but managedSkillDirs could not be saved: {error}");
            if !result["warnings"].is_array() {
                result["warnings"] = json!([]);
            }
            if let Some(warnings) = result["warnings"].as_array_mut() {
                warnings.push(json!(warning));
            }
        }
    }

    fn noop(
        &self,
        root: &SkillRoot,
        manifest: &Manifest,
        skipped: &[String],
        deadline: Instant,
    ) -> Value {
        let mut result = scan_payload(manifest, false, &[], "noop");
        result["skippedScanners"] = json!(skipped);
        self.remember(root, &mut result, deadline);
        result
    }
}

pub(crate) fn timed_lock<T>(
    lock: &Mutex<T>,
    deadline: Instant,
) -> Result<MutexGuard<'_, T>, SkillSecError> {
    loop {
        check_deadline(deadline)?;
        match lock.try_lock() {
            Ok(guard) => return Ok(guard),
            Err(TryLockError::WouldBlock) => std::thread::sleep(Duration::from_millis(5)),
            Err(TryLockError::Poisoned(_)) => return Err(poisoned()),
        }
    }
}

pub(crate) fn poisoned() -> SkillSecError {
    SkillSecError::Integrity("service lock poisoned; restart and reconcile".into())
}

fn validate_skill(directory: &Directory) -> Result<(), SkillSecError> {
    let stat = rustix::fs::statat(
        &directory.file,
        "SKILL.md",
        rustix::fs::AtFlags::SYMLINK_NOFOLLOW,
    )
    .map_err(|e| io_error(directory.path.join("SKILL.md"), e))?;
    if rustix::fs::FileType::from_raw_mode(stat.st_mode) != rustix::fs::FileType::RegularFile {
        return Err(SkillSecError::Invalid(
            "Skill requires a regular SKILL.md".into(),
        ));
    }
    Ok(())
}

fn required_ledger(directory: &Directory) -> Result<Ledger, SkillSecError> {
    Ledger::open(directory, true)?
        .ok_or_else(|| SkillSecError::Integrity("failed to create ledger directories".into()))
}

fn ledger_has_history(ledger: &Ledger, deadline: Instant) -> Result<bool, SkillSecError> {
    if !ledger.ids(deadline)?.is_empty() {
        return Ok(true);
    }
    match ledger.meta.read("latest.json", MAX_RECORD_BYTES, deadline) {
        Ok(_) => Ok(true),
        Err(error) if missing(&error) => Ok(false),
        Err(error) => Err(error),
    }
}

fn prepare(
    ledger: &Ledger,
    root: &SkillRoot,
    key: &SigningIdentity,
    content: &Content,
    deadline: Instant,
) -> Result<(Manifest, &'static str, bool), SkillSecError> {
    let hashes = content.hashes();
    let state = match ledger.latest(key, &root.identity, true, deadline) {
        Ok(Some(manifest)) if manifest.file_hashes == hashes => {
            return Ok((manifest, "verified_signed", false));
        }
        Ok(Some(_)) => "drifted",
        Ok(None) => "missing",
        Err(SkillSecError::Timeout) => return Err(SkillSecError::Timeout),
        Err(_) => "tampered",
    };
    let previous = ledger.newest(key, &root.identity, true, deadline)?;
    let mut manifest = Manifest::initial(root.identity.clone(), hashes);
    manifest.version_id = ledger.next_id(previous.as_ref(), deadline)?;
    if let Some(previous) = previous {
        manifest.previous_version_id = Some(previous.version_id);
        manifest.previous_manifest_signature = previous.signature.map(|s| s.value);
        manifest.user_decision = previous
            .user_decision
            .filter(|d| d.action == DecisionAction::AlwaysAllow);
    }
    Ok((manifest, state, true))
}

pub(crate) fn merge(manifest: &mut Manifest, entries: Vec<ScanEntry>) {
    let incoming: BTreeSet<_> = entries.iter().map(|e| e.scanner.clone()).collect();
    let mut seen = BTreeSet::new();
    manifest
        .scans
        .retain(|e| !incoming.contains(&e.scanner) && seen.insert(e.scanner.clone()));
    for entry in entries {
        if seen.insert(entry.scanner.clone()) {
            manifest.scans.push(entry);
        }
    }
    manifest.scan_status = manifest
        .scans
        .iter()
        .map(|s| s.status)
        .max()
        .unwrap_or(ScanStatus::None);
    manifest.updated_at = chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Micros, true);
}

pub(crate) fn findings(manifest: &Manifest) -> Value {
    json!(
        manifest
            .scans
            .iter()
            .flat_map(|s| &s.findings)
            .collect::<Vec<_>>()
    )
}

pub(crate) fn manifest_metadata(manifest: &Manifest) -> Value {
    json!({"canonicalSkillDir":manifest.canonical_skill_dir,"skillName":manifest.skill_name,
        "versionId":manifest.version_id,"createdAt":manifest.created_at,"updatedAt":manifest.updated_at,
        "fileCount":manifest.file_hashes.len(),"manifestHash":manifest.manifest_hash,"userDecision":crate::activation::decision_value(manifest.user_decision.as_ref())})
}

fn safe_metadata(root: &SkillRoot) -> Value {
    json!({"canonicalSkillDir":root.identity,"skillName":root.identity.name(),"versionId":null,
        "createdAt":null,"updatedAt":null,"fileCount":null,"manifestHash":null,"userDecision":null})
}

fn scan_payload(
    manifest: &Manifest,
    new_version: bool,
    scanners: &[String],
    status: &str,
) -> Value {
    let mut value = manifest_metadata(manifest);
    if let Some(object) = value.as_object_mut() {
        object.remove("userDecision");
    }
    value["status"] = json!(status);
    value["scanStatus"] = json!(manifest.scan_status);
    value["newVersion"] = json!(new_version);
    value["scannersRun"] = json!(scanners);
    value
}

fn recovery_event(
    result: &mut Value,
    state: &str,
    operation: &str,
    manifest: &Manifest,
    scanners: &[String],
) {
    if state == "tampered" {
        result["auditEvents"] = json!([{"type":"tampered_recovered","operation":operation,
            "fromStatus":"tampered","toStatus":manifest.scan_status,"versionId":manifest.version_id,
            "manifestHash":manifest.manifest_hash,"scannersRun":scanners}]);
    }
}

fn canonicalize_entries(
    entries: &mut Vec<ScanEntry>,
    stage: &Path,
    root: &SkillRoot,
) -> Result<(), SkillSecError> {
    let mut value = serde_json::to_value(&*entries)?;
    canonicalize(
        &mut value,
        &stage.to_string_lossy(),
        &root.identity.path().to_string_lossy(),
    );
    canonicalize(
        &mut value,
        &root.io_dir.to_string_lossy(),
        &root.identity.path().to_string_lossy(),
    );
    *entries = serde_json::from_value(value)?;
    Ok(())
}

fn canonicalize(value: &mut Value, physical: &str, canonical: &str) {
    match value {
        Value::String(text) => *text = text.replace(physical, canonical),
        Value::Array(items) => items
            .iter_mut()
            .for_each(|item| canonicalize(item, physical, canonical)),
        Value::Object(items) => items
            .values_mut()
            .for_each(|item| canonicalize(item, physical, canonical)),
        _ => {}
    }
}

#[cfg(test)]
pub(crate) mod tests;

fn check_locked(
    directory: &Directory,
    key: &SigningIdentity,
    root: &SkillRoot,
    deadline: Instant,
) -> Result<Value, SkillSecError> {
    let mut result = safe_metadata(root);
    let loaded = Ledger::open(directory, false).and_then(|ledger| match ledger {
        Some(ledger) => ledger.latest(key, &root.identity, false, deadline),
        None => Ok(None),
    });
    let manifest = match loaded {
        Ok(Some(manifest)) => manifest,
        Ok(None) => {
            result["status"] = json!("none");
            return Ok(result);
        }
        Err(SkillSecError::Timeout) => return Err(SkillSecError::Timeout),
        Err(_) => {
            check_deadline(deadline)?;
            result["status"] = json!("tampered");
            result["reason"] = json!("manifest missing, unauthenticated or inconsistent");
            return Ok(result);
        }
    };
    result = manifest_metadata(&manifest);
    let diff = HashDiff::between(
        &manifest.file_hashes,
        &Content::capture(directory, false, deadline)?.hashes(),
    );
    if diff.matches {
        result["status"] = json!(manifest.scan_status);
        if matches!(manifest.scan_status, ScanStatus::Warn | ScanStatus::Deny) {
            result["findings"] = findings(&manifest);
        }
    } else {
        result["status"] = json!("drifted");
        result["added"] = json!(diff.added);
        result["removed"] = json!(diff.removed);
        result["modified"] = json!(diff.modified);
    }
    Ok(result)
}

mod activation;
mod administration;
mod commands;
mod display;
mod rollback;
use activation::refresh_locked;
