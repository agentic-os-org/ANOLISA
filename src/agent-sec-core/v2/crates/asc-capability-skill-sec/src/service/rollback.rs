//! A private rollback intent makes interrupted source replacement recoverable on restart.

use super::activation::decision_payload;
use super::{
    SkillRoot, SkillSecService, canonicalize_entries, check_locked, merge, prepare, refresh_locked,
    validate_skill,
};
use crate::ledger::{
    Ledger,
    content::Content,
    storage::{Directory, MAX_RECORD_BYTES, missing},
};
use crate::scanner::ScanTree;
use crate::{
    DecisionAction, Manifest, SigningIdentity, SkillIdentity, SkillSecError, check_deadline,
    io_error,
};
use crate::{FileHashes, UserDecision};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::os::unix::fs::MetadataExt as _;
use std::path::PathBuf;
use std::time::{Duration, Instant};

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct RollbackIntent {
    identity: SkillIdentity,
    io_dir: PathBuf,
    backup_name: String,
    backup_hashes: FileHashes,
    backup_links: std::collections::BTreeMap<String, String>,
    version_id: String,
    manifest_hash: String,
    replace_started: bool,
}

impl SkillSecService {
    /// Restores an explicit trusted version or the currently active version, with a recovery backup.
    ///
    /// Scanning uses the same captured snapshot that is restored. If replacement or commit fails
    /// before a matching signed version is published, the original regular-file tree is restored.
    ///
    /// # Errors
    /// Rejects untrusted targets, unsafe paths, changed source content, backup and commit failures.
    pub fn rollback(
        &self,
        root: &SkillRoot,
        selector: Option<&str>,
        reason: Option<&str>,
        deadline: Instant,
    ) -> Result<Value, SkillSecError> {
        if root.external_state.is_some() {
            return self.select_external_version(root, selector, reason, deadline);
        }
        self.with_locked_root(root, deadline, |directory, key| {
            self.recover_rollback(root, directory, key, deadline)?;
            validate_skill(directory)?;
            let ledger = root.required_ledger(directory)?;
            let id = rollback_target(&ledger, directory, key, root, selector, deadline)?;
            let selected = ledger.version(&id, key, &root.identity, deadline)?;
            let content = ledger.snapshot(&selected, deadline)?;
            let original = ScanTree::open(&root.io_dir, deadline)?;
            let backup = Content::capture_backup(directory, deadline)?;
            let links = source_links(directory, deadline)?;
            let (mut manifest, _, new_version) = prepare(&ledger, root, key, &content, deadline)?;
            let snapshot_path = ledger.versions.path.join(format!("{id}.snapshot"));
            let snapshot_tree = ScanTree::open(&snapshot_path, deadline)?;
            let (staging_dir, tree) =
                content.scan_tree(&self.config()?.state_dir, &snapshot_tree, deadline)?;
            let mut entries = self.registry.scan_tree(
                &tree,
                &crate::scanner::DEFAULT_SCANNERS.map(String::from),
                deadline,
            )?;
            if entries.is_empty() {
                return Err(SkillSecError::Scanner(
                    "rollback requires built-in scan results".into(),
                ));
            }
            canonicalize_entries(&mut entries, staging_dir.path(), root)?;
            merge(&mut manifest, entries);
            manifest.user_decision = Some(UserDecision {
                action: DecisionAction::Rollback,
                target_version_id: Some(id),
                reason: reason.map(str::to_owned),
            });
            key.sign_manifest(&mut manifest)?;
            let mut intent = self.begin_rollback(root, &ledger, &backup, &manifest, deadline)?;

            if let Err(error) = backup.unchanged(directory, &original, deadline) {
                self.remove_intent(root, Instant::now() + Duration::from_secs(5))?;
                // The backup is retained: it may be the only copy of the
                // tree's unrecorded state, and an aborted attempt is exactly
                // the recovery state an operator may still want to inspect.
                return Err(error);
            }
            if source_links(directory, deadline)? != links || intent.backup_links != links {
                self.remove_intent(root, Instant::now() + Duration::from_secs(5))?;
                return Err(SkillSecError::Integrity(
                    "source links changed before rollback".into(),
                ));
            }
            intent.replace_started = true;
            self.write_intent(root, &intent, true)?;
            let outcome = (|| {
                replace_root(directory, &content, deadline)?;
                let restored = ScanTree::open(&root.io_dir, deadline)?;
                ledger.commit(&manifest, &content, new_version, deadline, || {
                    content.unchanged(directory, &restored, deadline)
                })
            })();
            if let Err(error) = outcome {
                let recovery_deadline = Instant::now() + Duration::from_secs(60);
                // A signed version is the commit point, even if latest's atomic replacement failed.
                // Keep its intent for reconciliation instead of undoing a committed rollback.
                if !committed(&intent, &ledger, key, root, recovery_deadline)
                    && let Err(recovery) =
                        self.recover_rollback(root, directory, key, recovery_deadline)
                {
                    return Err(SkillSecError::Integrity(format!(
                        "{error}; rollback recovery required: {recovery}"
                    )));
                }
                return Err(error);
            }
            self.remove_intent(root, deadline)?;
            // The backup of the pre-rollback tree is deliberately retained:
            // it can be the only copy of unrecorded changes, nested metadata
            // or link text not present in the signed snapshot, and the
            // rollbackBackup path in the result names it for inspection.
            let activation = refresh_locked(&ledger, directory, key, root, deadline);
            let mut result = decision_payload(&manifest, &activation, true);
            result["rollbackBackup"] = json!(
                root.identity
                    .path()
                    .join(".skill-meta/backups")
                    .join(intent.backup_name)
            );
            Ok(result)
        })
    }

    fn begin_rollback(
        &self,
        root: &SkillRoot,
        ledger: &Ledger,
        backup: &Content,
        manifest: &Manifest,
        deadline: Instant,
    ) -> Result<RollbackIntent, SkillSecError> {
        let backups = ledger.meta.child("backups", true)?;
        let name = crate::ledger::storage::nonce("rollback-")?;
        let destination = backups.fresh_child(&name)?;
        backup.write(&destination, deadline)?;
        let hashes = backup.hashes();
        if Content::capture_backup(&destination, deadline)?.hashes() != hashes {
            return Err(SkillSecError::Integrity(
                "rollback backup changed during creation".into(),
            ));
        }
        let links = source_links(&Directory::open(&root.io_dir)?, deadline)?;
        restore_links(&destination, &links, deadline)?;
        let intent = RollbackIntent {
            identity: root.identity.clone(),
            io_dir: root.io_dir.clone(),
            backup_name: name,
            backup_hashes: hashes,
            backup_links: links,
            version_id: manifest.version_id.clone(),
            manifest_hash: manifest.manifest_hash.clone(),
            replace_started: false,
        };
        self.write_intent(root, &intent, false)?;
        Ok(intent)
    }

    pub(super) fn recover_rollback(
        &self,
        root: &SkillRoot,
        directory: &Directory,
        key: &SigningIdentity,
        deadline: Instant,
    ) -> Result<bool, SkillSecError> {
        if root.external_state.is_some() {
            return Ok(false);
        }
        // No intent: backups are retained. Absence of an intent alone is not
        // proof that a backup is disposable — a successful rollback also
        // removes its intent, and its retained backup is exactly the
        // inspection copy the design keeps. Crash leftovers are left for the
        // explicit, operator-authorized cleanup in `backups`.
        let Some(intent) = self.read_intent(root, deadline)? else {
            return Ok(false);
        };
        if intent.identity != root.identity
            || intent.io_dir != root.io_dir
            || !valid_backup_name(&intent.backup_name)
        {
            return Err(SkillSecError::Integrity(
                "rollback intent does not match the resolved Skill".into(),
            ));
        }
        if !intent.replace_started {
            // The replacement never began, so the live tree was never touched
            // by this rollback — nothing to undo, and the intent alone is
            // dropped. Its backup is still retained: replace_started=false
            // proves this rollback did not begin replacing files, but it does
            // not prove the live tree still duplicates the backup — an
            // external editor can change live files between the crash and
            // this reconcile, so the copy may be the only record of the
            // pre-edit tree and stays available for inspection.
            self.remove_intent(root, deadline)?;
            return Ok(true);
        }
        let ledger = root.required_ledger(directory)?;
        if committed(&intent, &ledger, key, root, deadline) {
            let manifest = ledger.version(&intent.version_id, key, &root.identity, deadline)?;
            ledger
                .meta
                .write_atomic("latest.json", &serde_json::to_vec(&manifest)?, true)?;
        } else {
            let backup = ledger
                .meta
                .child("backups", false)?
                .child(&intent.backup_name, false)?;
            let content = Content::capture_backup(&backup, deadline)?;
            if content.hashes() != intent.backup_hashes
                || source_links(&backup, deadline)? != intent.backup_links
            {
                return Err(SkillSecError::Integrity(
                    "rollback backup is damaged; source was not overwritten".into(),
                ));
            }
            replace_root(directory, &content, deadline)?;
            restore_links(directory, &intent.backup_links, deadline)?;
        }
        self.remove_intent(root, deadline)?;
        // Whether the interrupted rollback was completed (committed) or undone
        // (source restored), the backup is retained: recovery may not have
        // been the outcome the operator wanted, and this copy is the only
        // record of the tree that was replaced.
        Ok(true)
    }

    /// Lists retained rollback backups and removes only explicitly named copies.
    ///
    /// Retention is never implicit: rollback, recovery and reconcile keep every
    /// backup because a copy can be the only record of unrecorded changes. This
    /// operation is therefore the sole deletion path, and only removes names the
    /// operator passes after inspecting the listing it returns. The backup named
    /// by the live rollback intent is active recovery state and is refused.
    ///
    /// The listing and the deletion path share one name rule: `backups` holds
    /// only name-valid `rollback-<64 hex digits>` entries, and the copy named by
    /// a live rollback intent is still refused when removed. Other directory
    /// entries (external tools, crash leftovers, hand-made files) are reported
    /// under `unrecognized` and are not deletable through this command.
    ///
    /// # Errors
    /// Rejects invalid backup names, ledger I/O failures, and, when removal is
    /// requested, a live intent that cannot be read or does not match this
    /// Skill. A read-only listing degrades to `liveBackup: null` plus an
    /// `intentError` diagnostic instead of failing, because damaged intent
    /// metadata must not close this sole cleanup entry point; removal stays
    /// fail-closed since an unreadable intent cannot prove a target is not
    /// active recovery state.
    pub fn backups(
        &self,
        root: &SkillRoot,
        remove: &[String],
        deadline: Instant,
    ) -> Result<Value, SkillSecError> {
        self.with_locked_directory(root, deadline, |directory| {
            let backups = match root.open_ledger(directory, false)? {
                Some(ledger) => match ledger.meta.child("backups", false) {
                    Ok(backups) => Some(backups),
                    Err(error) if missing(&error) => None,
                    Err(error) => return Err(error),
                },
                None => None,
            };
            let mut entries = match &backups {
                Some(backups) => backups.names(deadline)?,
                None => Vec::new(),
            };
            entries.sort();
            let (mut retained, unrecognized): (Vec<String>, Vec<String>) = entries
                .into_iter()
                .partition(|name| valid_backup_name(name));
            let (live, intent_error) = match self.live_backup_name(root, deadline) {
                Ok(live) => (live, None),
                Err(error @ SkillSecError::Timeout) => return Err(error),
                Err(error) if !remove.is_empty() => return Err(error),
                Err(error) => (None, Some(error.to_string())),
            };
            let mut removed = Vec::new();
            if !remove.is_empty() {
                for name in remove {
                    if !valid_backup_name(name) {
                        return Err(SkillSecError::Invalid(
                            "rollback backup names must be rollback-<64 lowercase hex digits>, \
                             exactly as listed"
                                .into(),
                        ));
                    }
                }
                if let Some(live) = &live
                    && remove.iter().any(|name| name == live)
                {
                    return Err(SkillSecError::Integrity(
                        "rollback backup is referenced by a live rollback intent".into(),
                    ));
                }
                if let Some(backups) = &backups {
                    for name in remove {
                        if retained.contains(name) {
                            backups.remove_child(name, deadline)?;
                            removed.push(name.clone());
                            // Drop the name as soon as it is deleted so a repeated
                            // request cannot report a second removal for one copy.
                            retained.retain(|retained_name| retained_name != name);
                        }
                    }
                }
            }
            let mut result = json!({
                "command": "backups",
                "canonicalSkillDir": root.identity,
                "skillName": root.identity.name(),
                "backups": retained,
                "unrecognized": unrecognized,
                "removed": removed,
                "liveBackup": live,
            });
            if let Some(error) = intent_error {
                result["intentError"] = json!(error);
            }
            Ok(result)
        })
    }

    fn read_intent(
        &self,
        root: &SkillRoot,
        deadline: Instant,
    ) -> Result<Option<RollbackIntent>, SkillSecError> {
        let state = Directory::open(&self.config()?.state_dir)?;
        match state.read(&intent_name(root), MAX_RECORD_BYTES, deadline) {
            Ok(bytes) => Ok(Some(serde_json::from_slice(&bytes)?)),
            Err(error) if missing(&error) => Ok(None),
            Err(error) => Err(error),
        }
    }

    /// Returns the backup a live rollback intent names, refusing a foreign intent.
    fn live_backup_name(
        &self,
        root: &SkillRoot,
        deadline: Instant,
    ) -> Result<Option<String>, SkillSecError> {
        let Some(intent) = self.read_intent(root, deadline)? else {
            return Ok(None);
        };
        if intent.identity != root.identity
            || intent.io_dir != root.io_dir
            || !valid_backup_name(&intent.backup_name)
        {
            return Err(SkillSecError::Integrity(
                "rollback intent does not match the resolved Skill".into(),
            ));
        }
        Ok(Some(intent.backup_name))
    }

    fn write_intent(
        &self,
        root: &SkillRoot,
        intent: &RollbackIntent,
        replace: bool,
    ) -> Result<(), SkillSecError> {
        let bytes = serde_json::to_vec(intent)?;
        if u64::try_from(bytes.len()).unwrap_or(u64::MAX) > MAX_RECORD_BYTES {
            return Err(SkillSecError::Invalid(
                "rollback recovery record exceeds 8 MiB".into(),
            ));
        }
        Directory::open(&self.config()?.state_dir)?.write_atomic(
            &intent_name(root),
            &bytes,
            replace,
        )?;
        Ok(())
    }

    fn remove_intent(&self, root: &SkillRoot, deadline: Instant) -> Result<(), SkillSecError> {
        Directory::open(&self.config()?.state_dir)?.remove_child(&intent_name(root), deadline)
    }
}

fn committed(
    intent: &RollbackIntent,
    ledger: &Ledger,
    key: &SigningIdentity,
    root: &SkillRoot,
    deadline: Instant,
) -> bool {
    ledger
        .version(&intent.version_id, key, &root.identity, deadline)
        .is_ok_and(|manifest| {
            manifest.manifest_hash == intent.manifest_hash
                && ledger.snapshot(&manifest, deadline).is_ok()
        })
}

fn intent_name(root: &SkillRoot) -> String {
    format!(
        ".rollback-{}.json",
        crate::integrity::digest(root.identity.path().to_string_lossy().as_bytes())
            .trim_start_matches("sha256:")
    )
}

fn valid_backup_name(name: &str) -> bool {
    // Copies are written with the lowercase hex digest, so an uppercase
    // spelling could never match a listed name; reject it instead of
    // validating it and then silently removing nothing.
    name.strip_prefix("rollback-").is_some_and(|suffix| {
        suffix.len() == 64
            && suffix
                .bytes()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
    })
}

fn replace_root(
    directory: &Directory,
    content: &Content,
    deadline: Instant,
) -> Result<(), SkillSecError> {
    directory.verify_path()?;
    for name in directory.names(deadline)? {
        if !matches!(name.as_str(), ".git" | ".skill-meta") {
            directory.remove_child(&name, deadline)?;
        }
    }
    // A root daemon must not turn a user's editable source into root-owned restored files.
    let owner = directory
        .file
        .metadata()
        .map_err(|e| io_error(&directory.path, e))?
        .uid();
    content.write_owned(directory, deadline, Some(owner))
}

fn rollback_target(
    ledger: &Ledger,
    directory: &Directory,
    key: &SigningIdentity,
    root: &SkillRoot,
    selector: Option<&str>,
    deadline: Instant,
) -> Result<String, SkillSecError> {
    if let Some(selector) = selector {
        return Ok(selector.into());
    }
    let status = check_locked(directory, key, root, deadline)?;
    let exposure = crate::activation::summary(Some(ledger), key, root, &status, deadline)?;
    exposure["activeVersionId"]
        .as_str()
        .map(str::to_owned)
        .ok_or_else(|| {
            SkillSecError::Integrity(
                "cannot choose rollback target without an active version".into(),
            )
        })
}

// Backups retain link text without following targets. Special files are rejected before mutation.
fn source_links(
    root: &Directory,
    deadline: Instant,
) -> Result<std::collections::BTreeMap<String, String>, SkillSecError> {
    fn walk(
        root: &Directory,
        prefix: &str,
        depth: usize,
        remaining: &mut usize,
        links: &mut std::collections::BTreeMap<String, String>,
        deadline: Instant,
    ) -> Result<(), SkillSecError> {
        if depth > 32 {
            return Err(SkillSecError::Invalid(
                "rollback tree exceeds depth limit".into(),
            ));
        }
        for name in root.names(deadline)? {
            check_deadline(deadline)?;
            if depth == 0 && matches!(name.as_str(), ".git" | ".skill-meta") {
                continue;
            }
            *remaining = remaining.checked_sub(1).ok_or_else(|| {
                SkillSecError::Invalid("rollback tree exceeds entry limit".into())
            })?;
            let path = if prefix.is_empty() {
                name.clone()
            } else {
                format!("{prefix}/{name}")
            };
            let stat = rustix::fs::statat(
                &root.file,
                name.as_str(),
                rustix::fs::AtFlags::SYMLINK_NOFOLLOW,
            )
            .map_err(|e| io_error(root.path.join(&name), e))?;
            match rustix::fs::FileType::from_raw_mode(stat.st_mode) {
                rustix::fs::FileType::Directory => walk(
                    &root.child(&name, false)?,
                    &path,
                    depth + 1,
                    remaining,
                    links,
                    deadline,
                )?,
                rustix::fs::FileType::RegularFile => {}
                rustix::fs::FileType::Symlink => {
                    let target = rustix::fs::readlinkat(&root.file, name.as_str(), Vec::new())
                        .map_err(|e| io_error(root.path.join(&name), e))?;
                    let target = target.to_str().map_err(|_| {
                        SkillSecError::Invalid("rollback link target is not UTF-8".into())
                    })?;
                    if links.len() >= 2000 || target.len() > 4096 {
                        return Err(SkillSecError::Invalid(
                            "rollback link backup exceeds limit".into(),
                        ));
                    }
                    links.insert(path, target.into());
                }
                _ => {
                    return Err(SkillSecError::Invalid(
                        "rollback source contains a special file".into(),
                    ));
                }
            }
        }
        root.verify_path()
    }
    let mut links = std::collections::BTreeMap::new();
    walk(root, "", 0, &mut 14000, &mut links, deadline)?;
    Ok(links)
}

fn restore_links(
    root: &Directory,
    links: &std::collections::BTreeMap<String, String>,
    deadline: Instant,
) -> Result<(), SkillSecError> {
    for (path, target) in links {
        check_deadline(deadline)?;
        let mut pieces = path.split('/').peekable();
        let mut directory = Directory::open(&root.path)?;
        while let Some(name) = pieces.next() {
            if name.is_empty()
                || matches!(name, "." | "..")
                || (directory.path == root.path && matches!(name, ".git" | ".skill-meta"))
            {
                return Err(SkillSecError::Integrity(
                    "invalid rollback link path".into(),
                ));
            }
            if pieces.peek().is_some() {
                directory = directory.child(name, false)?;
            } else {
                rustix::fs::symlinkat(target.as_str(), &directory.file, name)
                    .map_err(|e| io_error(directory.path.join(name), e))?;
                directory.sync()?;
            }
        }
    }
    root.verify_path()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::KeyStore;
    use crate::service::required_ledger;
    use crate::service::tests::{deadline, fixture};
    use std::fs;
    use std::os::unix::fs::symlink;

    #[test]
    fn reconcile_keeps_backups_that_no_intent_references() {
        // A backup with no live intent is not provably disposable: a
        // successful rollback also removes its intent while deliberately
        // retaining the backup as the inspection copy of the replaced tree,
        // and a crash between commit and intent cleanup is indistinguishable
        // from that. Absence of an intent alone must never select a backup
        // for deletion — explicit, operator-authorized cleanup is the only
        // path that may remove one.
        let (_temp, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        let backups = root.io_dir.join(".skill-meta/backups");
        let retained = backups.join(format!("rollback-{}", "0".repeat(64)));
        fs::create_dir_all(&retained).unwrap();
        fs::write(retained.join("run.sh"), "retained recovery copy").unwrap();

        service.reconcile(&root, deadline()).unwrap();

        assert!(
            retained.join("run.sh").exists(),
            "a backup with no intent must survive reconcile (it may be a \
             successful rollback's deliberately retained inspection copy)"
        );
    }

    #[test]
    fn a_successful_rollbacks_backup_survives_later_reconciles() {
        // The reviewer-requested invariant: after a committed rollback the
        // intent is gone but the backup stays, and repeated reconciles with
        // no intent keep it — it can be the only copy of unrecorded changes
        // that were in the replaced tree.
        let (_temp, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        fs::write(root.io_dir.join("run.sh"), "edited before rollback\n").unwrap();
        let result = service
            .decide(
                &root,
                DecisionAction::Rollback,
                Some("v000001"),
                None,
                deadline(),
            )
            .unwrap();
        let backup = PathBuf::from(result["rollbackBackup"].as_str().unwrap());
        assert!(
            backup.join("run.sh").exists(),
            "a successful rollback retains its backup for inspection"
        );
        assert_eq!(
            fs::read_to_string(backup.join("run.sh")).unwrap(),
            "edited before rollback\n"
        );

        service.reconcile(&root, deadline()).unwrap();
        service.reconcile(&root, deadline()).unwrap();

        assert!(
            backup.join("run.sh").exists(),
            "the retained backup must survive later reconciles with no intent"
        );
    }

    #[test]
    fn reconcile_restores_interrupted_root_even_without_skill_md() {
        let (_temp, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        let directory = Directory::open(&root.io_dir).unwrap();
        let ledger = required_ledger(&directory).unwrap();
        let key = KeyStore::open(&service.config().unwrap().state_dir)
            .unwrap()
            .load()
            .unwrap();
        fs::create_dir_all(root.io_dir.join("nested/.git")).unwrap();
        fs::write(root.io_dir.join("nested/.git/config"), "nested metadata").unwrap();
        symlink("config", root.io_dir.join("nested/.git/link")).unwrap();
        let backup = Content::capture_backup(&directory, deadline()).unwrap();
        let mut manifest = ledger
            .latest(&key, &root.identity, true, deadline())
            .unwrap()
            .unwrap();
        manifest.version_id = "v000002".into();
        key.sign_manifest(&mut manifest).unwrap();
        symlink("run.sh", root.io_dir.join("shortcut")).unwrap();
        let mut intent = service
            .begin_rollback(&root, &ledger, &backup, &manifest, deadline())
            .unwrap();
        intent.backup_links = source_links(&directory, deadline()).unwrap();
        intent.replace_started = true;
        Directory::open(&service.config().unwrap().state_dir)
            .unwrap()
            .write_atomic(
                &intent_name(&root),
                &serde_json::to_vec(&intent).unwrap(),
                true,
            )
            .unwrap();
        fs::remove_file(root.io_dir.join("SKILL.md")).unwrap();
        fs::remove_dir_all(root.io_dir.join("nested")).unwrap();
        fs::remove_file(root.io_dir.join("shortcut")).unwrap();
        fs::write(root.io_dir.join("run.sh"), "partial replacement").unwrap();
        let recovered = service.reconcile(&root, deadline()).unwrap();
        assert_eq!(recovered["rollbackRecovered"], true);
        assert_eq!(
            fs::read_to_string(root.io_dir.join("run.sh")).unwrap(),
            "echo safe\n"
        );
        assert_eq!(
            fs::read_link(root.io_dir.join("shortcut")).unwrap(),
            PathBuf::from("run.sh")
        );
        assert!(root.io_dir.join("SKILL.md").exists());
        assert_eq!(
            fs::read_to_string(root.io_dir.join("nested/.git/config")).unwrap(),
            "nested metadata"
        );
        assert_eq!(
            fs::read_link(root.io_dir.join("nested/.git/link")).unwrap(),
            PathBuf::from("config")
        );
        assert!(
            !service
                .config()
                .unwrap()
                .state_dir
                .join(intent_name(&root))
                .exists()
        );
    }

    #[test]
    fn prepared_intent_does_not_undo_later_edits_and_corrupt_backup_is_refused() {
        let (_temp, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        let directory = Directory::open(&root.io_dir).unwrap();
        let ledger = required_ledger(&directory).unwrap();
        let key = KeyStore::open(&service.config().unwrap().state_dir)
            .unwrap()
            .load()
            .unwrap();
        let backup = Content::capture_backup(&directory, deadline()).unwrap();
        let mut manifest = ledger
            .latest(&key, &root.identity, true, deadline())
            .unwrap()
            .unwrap();
        manifest.version_id = "v000002".into();
        key.sign_manifest(&mut manifest).unwrap();
        let intent = service
            .begin_rollback(&root, &ledger, &backup, &manifest, deadline())
            .unwrap();
        fs::write(root.io_dir.join("run.sh"), "later edits").unwrap();
        service.reconcile(&root, deadline()).unwrap();
        assert_eq!(
            fs::read_to_string(root.io_dir.join("run.sh")).unwrap(),
            "later edits"
        );
        // The never-started intent is dropped, but its backup stays: the
        // prepared flag proves this rollback never replaced files, not that
        // the live tree still duplicates the copy (the edit above already
        // diverged them), so the pre-edit tree remains inspectable.
        assert!(
            !service
                .config()
                .unwrap()
                .state_dir
                .join(intent_name(&root))
                .exists()
        );
        let retained = ledger
            .meta
            .path
            .join("backups")
            .join(&intent.backup_name)
            .join("run.sh");
        assert!(
            retained.exists(),
            "a prepared intent's backup must stay available for inspection"
        );
        let mut intent = service
            .begin_rollback(&root, &ledger, &backup, &manifest, deadline())
            .unwrap();
        intent.replace_started = true;
        Directory::open(&service.config().unwrap().state_dir)
            .unwrap()
            .write_atomic(
                &intent_name(&root),
                &serde_json::to_vec(&intent).unwrap(),
                true,
            )
            .unwrap();
        fs::write(
            ledger
                .meta
                .path
                .join("backups")
                .join(&intent.backup_name)
                .join("run.sh"),
            "damaged",
        )
        .unwrap();
        assert!(service.reconcile(&root, deadline()).is_err());
        assert_eq!(
            fs::read_to_string(root.io_dir.join("run.sh")).unwrap(),
            "later edits"
        );
        assert!(
            service
                .config()
                .unwrap()
                .state_dir
                .join(intent_name(&root))
                .exists()
        );
    }

    /// The reviewer's exact counterexample: a prepared backup can hold the
    /// only copy of an unrecorded tree. Certify A, edit the source to an
    /// unrecorded B, begin a rollback (backup captures B, replacement never
    /// starts), then an external editor changes the live tree to C before
    /// reconcile. Reconcile must leave C live and B inspectable in the
    /// retained backup — the prepared flag alone cannot prove the live tree
    /// still duplicates the backup.
    #[test]
    fn a_prepared_backups_unrecorded_tree_survives_later_edits_and_reconcile() {
        let (_temp, service, root) = fixture();
        // Certify A.
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        let directory = Directory::open(&root.io_dir).unwrap();
        let ledger = required_ledger(&directory).unwrap();
        let key = KeyStore::open(&service.config().unwrap().state_dir)
            .unwrap()
            .load()
            .unwrap();
        // Unrecorded B: edit the source after the signed version.
        fs::write(root.io_dir.join("run.sh"), "unrecorded B").unwrap();
        let backup = Content::capture_backup(&directory, deadline()).unwrap();
        let mut manifest = ledger
            .latest(&key, &root.identity, true, deadline())
            .unwrap()
            .unwrap();
        manifest.version_id = "v000002".into();
        key.sign_manifest(&mut manifest).unwrap();
        // The prepared intent persists a backup of B; replacement never began.
        let intent = service
            .begin_rollback(&root, &ledger, &backup, &manifest, deadline())
            .unwrap();
        // External editor changes live to C while the daemon is down.
        fs::write(root.io_dir.join("run.sh"), "external C").unwrap();

        service.reconcile(&root, deadline()).unwrap();

        assert_eq!(
            fs::read_to_string(root.io_dir.join("run.sh")).unwrap(),
            "external C",
            "a never-started rollback must not undo later external edits"
        );
        assert!(
            !service
                .config()
                .unwrap()
                .state_dir
                .join(intent_name(&root))
                .exists(),
            "the prepared intent itself is dropped"
        );
        assert_eq!(
            fs::read_to_string(
                ledger
                    .meta
                    .path
                    .join("backups")
                    .join(&intent.backup_name)
                    .join("run.sh")
            )
            .unwrap(),
            "unrecorded B",
            "the backup is the only copy of the unrecorded tree and must stay inspectable"
        );
    }

    #[test]
    fn committed_rollback_repairs_latest_without_restoring_backup() {
        let (_temp, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        let directory = Directory::open(&root.io_dir).unwrap();
        let ledger = required_ledger(&directory).unwrap();
        let key = KeyStore::open(&service.config().unwrap().state_dir)
            .unwrap()
            .load()
            .unwrap();
        let backup = Content::capture_backup(&directory, deadline()).unwrap();
        let manifest = ledger
            .latest(&key, &root.identity, true, deadline())
            .unwrap()
            .unwrap();
        let mut intent = service
            .begin_rollback(&root, &ledger, &backup, &manifest, deadline())
            .unwrap();
        intent.replace_started = true;
        Directory::open(&service.config().unwrap().state_dir)
            .unwrap()
            .write_atomic(
                &intent_name(&root),
                &serde_json::to_vec(&intent).unwrap(),
                true,
            )
            .unwrap();
        fs::remove_file(ledger.meta.path.join("latest.json")).unwrap();
        fs::write(root.io_dir.join("run.sh"), "after commit edit").unwrap();
        service.reconcile(&root, deadline()).unwrap();
        assert_eq!(
            fs::read_to_string(root.io_dir.join("run.sh")).unwrap(),
            "after commit edit"
        );
        assert_eq!(
            ledger
                .latest(&key, &root.identity, true, deadline())
                .unwrap()
                .unwrap(),
            manifest
        );
    }

    #[test]
    fn explicit_cleanup_lists_and_removes_only_named_backups() {
        let (_temp, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        fs::write(root.io_dir.join("run.sh"), "edited before rollback\n").unwrap();
        let result = service
            .decide(
                &root,
                DecisionAction::Rollback,
                Some("v000001"),
                None,
                deadline(),
            )
            .unwrap();
        let backup = PathBuf::from(result["rollbackBackup"].as_str().unwrap());
        let name = backup.file_name().unwrap().to_str().unwrap().to_owned();
        assert!(backup.join("run.sh").exists());

        let listed = service.backups(&root, &[], deadline()).unwrap();
        assert_eq!(listed["backups"], json!([name.clone()]));
        assert_eq!(listed["removed"], json!([]));
        assert!(listed["liveBackup"].is_null());

        let cleaned = service
            .backups(&root, std::slice::from_ref(&name), deadline())
            .unwrap();
        assert_eq!(cleaned["removed"], json!([name]));
        assert_eq!(cleaned["backups"], json!([]));
        assert!(!backup.exists());
    }

    #[test]
    fn explicit_cleanup_reports_a_repeated_name_once_per_deletion() {
        for copies in 1..=3 {
            let (_temp, service, root) = fixture();
            service
                .certify(&root, "fixture", None, &json!([]), deadline())
                .unwrap();
            fs::write(root.io_dir.join("run.sh"), "edited before rollback\n").unwrap();
            let result = service
                .decide(
                    &root,
                    DecisionAction::Rollback,
                    Some("v000001"),
                    None,
                    deadline(),
                )
                .unwrap();
            let backup = PathBuf::from(result["rollbackBackup"].as_str().unwrap());
            let name = backup.file_name().unwrap().to_str().unwrap().to_owned();
            let requested = vec![name.clone(); copies];

            let cleaned = service.backups(&root, &requested, deadline()).unwrap();
            assert_eq!(
                cleaned["removed"],
                json!([name.clone()]),
                "{copies} duplicate request(s) must report one removal"
            );
            assert_eq!(cleaned["backups"], json!([]));
            assert!(!backup.exists());
        }
    }

    #[test]
    fn explicit_cleanup_keeps_request_order_and_untouched_copies() {
        let (_temp, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        fs::write(root.io_dir.join("run.sh"), "edited before rollback\n").unwrap();
        let result = service
            .decide(
                &root,
                DecisionAction::Rollback,
                Some("v000001"),
                None,
                deadline(),
            )
            .unwrap();
        let backup = PathBuf::from(result["rollbackBackup"].as_str().unwrap());
        let real = backup.file_name().unwrap().to_str().unwrap().to_owned();
        let directory = Directory::open(&root.io_dir).unwrap();
        let ledger = required_ledger(&directory).unwrap();
        let backups = ledger.meta.child("backups", false).unwrap();
        let synthetic = format!("rollback-{}", "1".repeat(64));
        let untouched = format!("rollback-{}", "2".repeat(64));
        backups.fresh_child(&synthetic).unwrap();
        backups.fresh_child(&untouched).unwrap();

        let cleaned = service
            .backups(
                &root,
                &[real.clone(), synthetic.clone(), real.clone()],
                deadline(),
            )
            .unwrap();
        assert_eq!(cleaned["removed"], json!([real.clone(), synthetic.clone()]));
        assert_eq!(cleaned["backups"], json!([untouched.clone()]));
        assert!(!backup.exists());
        assert!(!backups.path.join(&synthetic).exists());
        assert!(backups.path.join(&untouched).exists());
    }

    #[test]
    fn listing_reports_unrecognized_entries_but_only_removable_names() {
        // Listing and deletion share one name rule: a stray entry (external
        // tool, crash leftover, hand-made file) must not be advertised as a
        // backup the operator can remove, yet it stays visible for diagnosis.
        let (_temp, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        fs::write(root.io_dir.join("run.sh"), "edited before rollback\n").unwrap();
        let result = service
            .decide(
                &root,
                DecisionAction::Rollback,
                Some("v000001"),
                None,
                deadline(),
            )
            .unwrap();
        let backup = PathBuf::from(result["rollbackBackup"].as_str().unwrap());
        let name = backup.file_name().unwrap().to_str().unwrap().to_owned();
        let backups = root.io_dir.join(".skill-meta/backups");
        fs::write(backups.join("stray.txt"), "x").unwrap();

        let listed = service.backups(&root, &[], deadline()).unwrap();
        assert_eq!(listed["backups"], json!([name.clone()]));
        assert_eq!(listed["unrecognized"], json!(["stray.txt"]));

        let refused = service
            .backups(&root, &["stray.txt".to_owned()], deadline())
            .unwrap_err();
        assert!(matches!(refused, SkillSecError::Invalid(_)));
        assert!(backups.join("stray.txt").exists());

        let cleaned = service
            .backups(&root, std::slice::from_ref(&name), deadline())
            .unwrap();
        assert_eq!(cleaned["removed"], json!([name]));
        assert_eq!(cleaned["backups"], json!([]));
        assert_eq!(cleaned["unrecognized"], json!(["stray.txt"]));
        assert!(!backup.exists());
        assert!(backups.join("stray.txt").exists());
    }

    #[test]
    fn explicit_cleanup_rejects_uppercase_backup_names() {
        // An uppercase spelling of a listed name must fail loudly: matching it
        // case-sensitively would return success, removed=[], and leave the copy
        // on disk, which an operator would read as a completed cleanup.
        let (_temp, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        fs::write(root.io_dir.join("run.sh"), "edited before rollback\n").unwrap();
        let result = service
            .decide(
                &root,
                DecisionAction::Rollback,
                Some("v000001"),
                None,
                deadline(),
            )
            .unwrap();
        let backup = PathBuf::from(result["rollbackBackup"].as_str().unwrap());
        let name = backup.file_name().unwrap().to_str().unwrap().to_owned();
        let uppercase = format!(
            "rollback-{}",
            name.strip_prefix("rollback-").unwrap().to_ascii_uppercase()
        );
        assert_ne!(uppercase, name);

        let refused = service
            .backups(&root, std::slice::from_ref(&uppercase), deadline())
            .unwrap_err();
        assert!(
            matches!(&refused, SkillSecError::Invalid(message) if message.contains("lowercase")),
            "{refused:?}"
        );
        assert!(
            backup.join("run.sh").exists(),
            "the copy must remain on disk"
        );

        let cleaned = service
            .backups(&root, std::slice::from_ref(&name), deadline())
            .unwrap();
        assert_eq!(cleaned["removed"], json!([name]));
        assert!(!backup.exists());
    }

    #[test]
    fn explicit_cleanup_refuses_live_intent_and_unexpected_names() {
        let (_temp, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        let directory = Directory::open(&root.io_dir).unwrap();
        let ledger = required_ledger(&directory).unwrap();
        let key = KeyStore::open(&service.config().unwrap().state_dir)
            .unwrap()
            .load()
            .unwrap();
        let backup = Content::capture_backup(&directory, deadline()).unwrap();
        let mut manifest = ledger
            .latest(&key, &root.identity, true, deadline())
            .unwrap()
            .unwrap();
        manifest.version_id = "v000002".into();
        key.sign_manifest(&mut manifest).unwrap();
        let intent = service
            .begin_rollback(&root, &ledger, &backup, &manifest, deadline())
            .unwrap();
        let backups = ledger.meta.child("backups", false).unwrap();
        assert!(backups.path.join(&intent.backup_name).exists());

        let refused = service
            .backups(&root, std::slice::from_ref(&intent.backup_name), deadline())
            .unwrap_err();
        assert!(matches!(refused, SkillSecError::Integrity(_)));
        assert!(
            backups.path.join(&intent.backup_name).exists(),
            "the live intent's copy is active recovery state"
        );

        for name in ["", "rollback-short", "snapshot-0000", "../backups"] {
            assert!(
                service
                    .backups(&root, &[name.to_owned()], deadline())
                    .is_err(),
                "{name}"
            );
        }
        let uppercase_live = format!(
            "rollback-{}",
            intent
                .backup_name
                .strip_prefix("rollback-")
                .unwrap()
                .to_ascii_uppercase()
        );
        assert!(
            service
                .backups(&root, std::slice::from_ref(&uppercase_live), deadline())
                .is_err(),
            "an uppercase spelling cannot be used to bypass the live-intent refusal"
        );
        assert!(
            backups.path.join(&intent.backup_name).exists(),
            "the live intent's copy survives the rejected uppercase spelling"
        );

        // An older, unreferenced copy can be removed even while recovery state exists.
        let older = format!("rollback-{}", "0".repeat(64));
        backups.fresh_child(&older).unwrap();
        let cleaned = service
            .backups(&root, std::slice::from_ref(&older), deadline())
            .unwrap();
        assert_eq!(cleaned["removed"], json!([older.clone()]));
        assert_eq!(cleaned["backups"], json!([intent.backup_name.clone()]));
        assert!(!backups.path.join(&older).exists());
        assert!(backups.path.join(&intent.backup_name).exists());

        let listed = service.backups(&root, &[], deadline()).unwrap();
        assert_eq!(listed["liveBackup"], json!(intent.backup_name));
    }

    #[test]
    fn corrupt_intent_degrades_only_readonly_listing() {
        let (_temp, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        fs::write(root.io_dir.join("run.sh"), "edited before rollback\n").unwrap();
        let result = service
            .decide(
                &root,
                DecisionAction::Rollback,
                Some("v000001"),
                None,
                deadline(),
            )
            .unwrap();
        let backup = PathBuf::from(result["rollbackBackup"].as_str().unwrap());
        let name = backup.file_name().unwrap().to_str().unwrap().to_owned();
        let intact = fs::read(backup.join("run.sh")).unwrap();
        let state = service.config().unwrap().state_dir;
        // A truncated record exercises the deserialization path this entry
        // point must survive without closing read-only listing.
        let corrupted = b"{\"broken\":";
        let intent_path = state.join(intent_name(&root));
        fs::write(&intent_path, corrupted).unwrap();

        let listed = service.backups(&root, &[], deadline()).unwrap();
        assert_eq!(listed["backups"], json!([name.clone()]));
        assert_eq!(listed["removed"], json!([]));
        assert!(listed.get("liveBackup").is_some());
        assert!(listed["liveBackup"].is_null());
        assert!(
            listed["intentError"]
                .as_str()
                .is_some_and(|error| error.contains("invalid SkillSec metadata")),
            "{listed}"
        );

        // Removal stays fail-closed: an unreadable intent cannot prove
        // the target copy is not active recovery state.
        let refused = service
            .backups(&root, std::slice::from_ref(&name), deadline())
            .unwrap_err();
        assert!(matches!(refused, SkillSecError::Json(_)));
        assert_eq!(fs::read(&intent_path).unwrap(), corrupted);
        assert_eq!(fs::read(backup.join("run.sh")).unwrap(), intact);
        assert!(backup.exists());
    }

    #[test]
    fn unknown_field_and_foreign_intent_degrade_only_readonly_listing() {
        let (temporary, service, root) = fixture();
        service
            .certify(&root, "fixture", None, &json!([]), deadline())
            .unwrap();
        let directory = Directory::open(&root.io_dir).unwrap();
        let ledger = required_ledger(&directory).unwrap();
        let key = KeyStore::open(&service.config().unwrap().state_dir)
            .unwrap()
            .load()
            .unwrap();
        let backup = Content::capture_backup(&directory, deadline()).unwrap();
        let mut manifest = ledger
            .latest(&key, &root.identity, true, deadline())
            .unwrap()
            .unwrap();
        manifest.version_id = "v000002".into();
        key.sign_manifest(&mut manifest).unwrap();
        let intent = service
            .begin_rollback(&root, &ledger, &backup, &manifest, deadline())
            .unwrap();
        let intent_path = service.config().unwrap().state_dir.join(intent_name(&root));
        let stored = ledger
            .meta
            .path
            .join("backups")
            .join(&intent.backup_name)
            .join("run.sh");
        let intact = fs::read(&stored).unwrap();
        let valid = serde_json::to_vec(&intent).unwrap();

        // An otherwise valid intent plus an unknown field exercises strict
        // unknown-field rejection rather than a missing-field path.
        let mut unknown = serde_json::from_slice::<serde_json::Value>(&valid).unwrap();
        unknown["unexpected"] = json!(true);
        let unknown = serde_json::to_vec(&unknown).unwrap();
        fs::write(&intent_path, &unknown).unwrap();
        let listed = service.backups(&root, &[], deadline()).unwrap();
        assert_eq!(listed["backups"], json!([intent.backup_name.clone()]));
        assert_eq!(listed["removed"], json!([]));
        assert!(listed.get("liveBackup").is_some());
        assert!(listed["liveBackup"].is_null());
        assert!(
            listed["intentError"].as_str().is_some_and(|error| {
                error.contains("invalid SkillSec metadata") && error.contains("unknown field")
            }),
            "{listed}"
        );
        let refused = service
            .backups(&root, std::slice::from_ref(&intent.backup_name), deadline())
            .unwrap_err();
        assert!(matches!(refused, SkillSecError::Json(_)));
        assert_eq!(fs::read(&intent_path).unwrap(), unknown);
        assert_eq!(fs::read(&stored).unwrap(), intact);

        // A decodable record for another Skill is still not this Skill's intent.
        let mut foreign = serde_json::from_slice::<serde_json::Value>(&valid).unwrap();
        foreign["identity"] = json!(temporary.path().join("other-skill").to_str().unwrap());
        let foreign = serde_json::to_vec(&foreign).unwrap();
        fs::write(&intent_path, &foreign).unwrap();
        let listed = service.backups(&root, &[], deadline()).unwrap();
        assert_eq!(listed["backups"], json!([intent.backup_name.clone()]));
        assert_eq!(listed["removed"], json!([]));
        assert!(listed.get("liveBackup").is_some());
        assert!(listed["liveBackup"].is_null());
        assert!(
            listed["intentError"]
                .as_str()
                .is_some_and(|error| error.contains("does not match the resolved Skill")),
            "{listed}"
        );
        let refused = service
            .backups(&root, std::slice::from_ref(&intent.backup_name), deadline())
            .unwrap_err();
        assert!(matches!(refused, SkillSecError::Integrity(_)));
        assert_eq!(fs::read(&intent_path).unwrap(), foreign);
        assert_eq!(fs::read(&stored).unwrap(), intact);
    }
}
