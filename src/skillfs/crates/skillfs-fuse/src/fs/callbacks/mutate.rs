//! FUSE namespace-mutation callbacks: `mkdir`, `unlink`, `rmdir`, `rename`.

use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::time::Duration;

use fuser::{FileType, ReplyEmpty, ReplyEntry, Request};
use skillfs_core::{parser, store::adopt_directory_name};
use tracing::{debug, info, warn};

use super::super::SkillFs;
use crate::path::{
    PathType, SkillLayout, hermes_nested_marker_is_regular, hermes_nested_sync_eligible,
    is_hermes_management_path, is_skill_discover_path,
};
use crate::security::{MutationKind, SkillEvent, SkillEventAction, SkillEventKind};
use crate::sync::SyncEvent;
use crate::sys::{
    errno, fstatat_leaf, mkdirat_leaf, rename_noreplace, renameat2_leaf, unlinkat_leaf,
};

impl SkillFs {
    pub(in crate::fs) fn mkdir_impl(
        &mut self,
        req: &Request,
        parent: u64,
        name: &std::ffi::OsStr,
        mode: u32,
        umask: u32,
        reply: ReplyEntry,
    ) {
        let path_str = match self.build_fuse_path(parent, name) {
            Ok(p) => p,
            Err(err) => {
                reply.error(err);
                return;
            }
        };
        let path_type = self.parse_fuse_path(Path::new(&path_str));

        // L1: the inbox virtual root is always present — refuse to
        // shadow it with a real directory. The inbox-skill case lands
        // in the normal mkdir path below (it creates the physical
        // candidate `source/<skill>` and inserts a store placeholder).
        if matches!(path_type, PathType::InboxDir) {
            reply.error(libc::EEXIST);
            return;
        }
        if let PathType::InboxSkillDir { ref skill_name } = path_type {
            if !Self::is_inbox_skill_name_allowed(skill_name) {
                reply.error(libc::EACCES);
                return;
            }
        }
        if let PathType::InboxPassthrough { ref skill_name, .. } = path_type {
            if !Self::is_inbox_skill_name_allowed(skill_name) {
                reply.error(libc::ENOENT);
                return;
            }
        }

        // The skill-discover namespace is always read-only — mirror the
        // write/open/setattr/symlink/link guards (write.rs) so `mkdir`
        // cannot create (or inject a store placeholder for) the reserved
        // virtual name or mutate its physical backing tree.
        if let Some(errno) =
            self.enforce_skill_discover_readonly(req, &path_type, SkillEventKind::Create)
        {
            reply.error(errno);
            return;
        }

        // S3: refuse to mkdir on a reserved lifecycle namespace name. The
        // gate runs before `.skill-meta` enforcement so the lifecycle
        // boundary cannot be sidestepped by also matching `.skill-meta`.
        if let Some(errno) =
            self.enforce_lifecycle_reservation(&path_type, SkillEventKind::Create, req, None)
        {
            reply.error(errno);
            return;
        }

        // S1: refuse to create directories under `.skill-meta/**`.
        if let Some(errno) = self.enforce_skill_meta(&path_type, SkillEventKind::Create, req, None)
        {
            reply.error(errno);
            return;
        }

        // I4/H3: reject mkdir on hidden skills unless the path
        // matches the post-publish grace whitelist. SkillDir /
        // NestedSkillDir mkdir is not gated — creating a new skill
        // directory is the start of an install.
        {
            let reject = match &path_type {
                PathType::Passthrough {
                    skill_name,
                    relative_path,
                } => self.should_reject_hidden_write(skill_name, Some(relative_path)),
                PathType::NestedPassthrough {
                    category,
                    skill_name,
                    relative_path,
                } => self.should_reject_hermes_nested_hidden_write(
                    category,
                    skill_name,
                    Some(relative_path),
                ),
                _ => false,
            };
            if reject {
                self.emit_op_event_with_detail(
                    req,
                    &path_type,
                    SkillEventKind::Create,
                    SkillEventAction::Rejected,
                    Some(libc::ENOENT),
                    None,
                    Some("class=hidden_skill".to_string()),
                );
                reply.error(libc::ENOENT);
                return;
            }
        }

        let physical = match self.resolve_physical_path(&path_str) {
            Some(p) => p,
            None => {
                self.ro_warn("mkdir", &path_str);
                reply.error(libc::EROFS);
                return;
            }
        };

        debug!(parent, name = %name.to_string_lossy(), ?physical, "mkdir");

        // POSIX: directory permission bits shall be initialized from mode
        // and then masked by the process file-mode creation mask. The FUSE
        // protocol delivers both, so we honor them explicitly instead of
        // inheriting the FUSE daemon's own umask.
        let effective_mode = super::write::sanitize_mode_for_caller(mode & !umask, req.uid());
        let mut builder = std::fs::DirBuilder::new();
        builder.mode(effective_mode);
        let mut long_path = false;
        let mkdir_result = match builder.create(&physical) {
            Ok(()) => Ok(()),
            Err(e) if e.raw_os_error() == Some(libc::ENAMETOOLONG) => {
                long_path = true;
                self.open_backing_parent(&physical)
                    .and_then(|(parent, leaf)| mkdirat_leaf(&parent, &leaf, effective_mode))
            }
            Err(e) => Err(e),
        };
        match mkdir_result {
            Ok(()) => {
                // When the daemon runs as root (e.g. `--allow-other`), assign
                // newly created backing directories to the requesting caller
                // so an unprivileged client never creates root-owned dirs.
                if let Err(err) = self.chown_created_entry_to_caller(&physical, req) {
                    if long_path {
                        if let Ok((parent_fd, leaf)) = self.open_backing_parent(&physical) {
                            let _ = unlinkat_leaf(&parent_fd, &leaf, libc::AT_REMOVEDIR);
                        }
                    } else {
                        let _ = std::fs::remove_dir(&physical);
                    }
                    reply.error(err);
                    return;
                }
                let ino = self.inodes.allocate(&path_str, FileType::Directory, parent);
                self.inodes.remember(ino);
                let mut attr = if long_path {
                    self.open_backing_parent(&physical)
                        .ok()
                        .and_then(|(parent_fd, leaf)| fstatat_leaf(&parent_fd, &leaf, false).ok())
                        .map(|st| crate::attr::file_attr_from_stat(&st))
                        .unwrap_or_else(|| self.dir_attr())
                } else {
                    self.backing_metadata(&physical)
                        .map(|m| crate::attr::file_attr_from_metadata(&m))
                        .unwrap_or_else(|_| self.dir_attr())
                };
                attr.ino = ino;

                // If this is a skill-level directory, immediately add a placeholder
                // entry so the new skill appears in readdir/lookup right away.
                // The async Reparse (triggered when SKILL.md is later written) will
                // replace the placeholder with the real parsed entry.
                //
                // L1: a `mkdir /.skillfs-inbox/<skill>` is the install
                // entrance for a brand-new (or hidden / repaired)
                // skill. It maps to the same physical
                // `source/<skill>` candidate directory, so the store
                // placeholder also lands here — `scan -> resolve`
                // (triggered later by the install-complete sentinel)
                // can then surface the fully parsed skill at
                // `/skills/<skill>` if the resolver returns
                // `current` / `fallback`.
                let placeholder_skill = match &path_type {
                    PathType::SkillDir { skill_name } => Some(skill_name.clone()),
                    PathType::InboxSkillDir { skill_name }
                        if Self::is_inbox_skill_name_allowed(skill_name) =>
                    {
                        Some(skill_name.clone())
                    }
                    _ => None,
                };
                if let Some(skill_name) = placeholder_skill {
                    use skillfs_core::{ParseStatus, SkillEntry, SkillMetadata};
                    let placeholder = SkillEntry {
                        metadata: SkillMetadata {
                            name: skill_name.clone(),
                            ..SkillMetadata::default()
                        },
                        parameters: vec![],
                        returns: vec![],
                        body: String::new(),
                        parse_status: ParseStatus::Degraded(
                            "directory created, awaiting SKILL.md".to_string(),
                        ),
                        // Canonical source-root spelling: `physical`
                        // addresses the source through the in-place fd
                        // alias, and the store compares `source_path`
                        // spellings against the initial scan's real-root
                        // entries.
                        source_path: self.canonical_source_spelling(&physical).join("SKILL.md"),
                        last_modified: std::time::SystemTime::now(),
                    };
                    let staging_matcher = self.staging_matcher.clone();
                    let staging_root = |name: &str| {
                        staging_matcher
                            .as_ref()
                            .is_some_and(|m| m.is_staging_root(name))
                    };
                    match self
                        .store
                        .write()
                        .upsert_checked_replacing_staging(placeholder, &staging_root)
                    {
                        None => {
                            debug!(name = %skill_name, "mkdir: inserted placeholder into store");
                        }
                        Some(error) => {
                            warn!(
                                name = %skill_name,
                                dropped = %error.path.display(),
                                "mkdir: duplicate skill name — kept the lexicographically \
                                 smaller source path"
                            );
                        }
                    }
                }

                // D1.3-demo: a fresh skill dir or a sub-dir under an
                // existing skill triggers the debounced refresh. New
                // skills stay hidden until the controller's resolve
                // returns `current` / `fallback` because the resolver
                // treats "no entry" as hidden in demo mode (see
                // `SkillFs::resolve_skill_read`).
                //
                // L1: an inbox-side `mkdir` does NOT enqueue a
                // refresh on its own — installers are expected to
                // populate the candidate dir with multiple files and
                // then signal completion via the
                // `.install-complete` sentinel. Inbox sub-dir
                // mkdirs only enqueue when the sub-dir is the
                // sentinel itself (which is unusual but stays
                // consistent with the inbox observe rule).
                match &path_type {
                    PathType::SkillDir { skill_name } => {
                        self.observe_mutation(skill_name, None, MutationKind::Mkdir);
                    }
                    PathType::Passthrough {
                        skill_name,
                        relative_path,
                    } => {
                        self.observe_mutation(
                            skill_name,
                            Some(relative_path.as_path()),
                            MutationKind::Mkdir,
                        );
                    }
                    PathType::InboxPassthrough {
                        skill_name,
                        relative_path,
                    } => {
                        self.inbox_observe_install_complete(
                            skill_name,
                            relative_path.as_path(),
                            MutationKind::Mkdir,
                        );
                    }
                    PathType::NestedSkillDir {
                        category,
                        skill_name,
                    } => {
                        let nested_id = Self::hermes_skill_id(category, skill_name);
                        self.observe_mutation(&nested_id, None, MutationKind::Mkdir);
                    }
                    PathType::NestedPassthrough {
                        category,
                        skill_name,
                        relative_path,
                    } => {
                        let nested_id = Self::hermes_skill_id(category, skill_name);
                        self.observe_mutation(
                            &nested_id,
                            Some(relative_path.as_path()),
                            MutationKind::Mkdir,
                        );
                    }
                    _ => {}
                }

                reply.entry(&Duration::from_secs(1), &attr, 0);
            }
            Err(e) => {
                warn!(op = "mkdir", path = %path_str, error = %e, "mkdir failed");
                reply.error(errno(&e));
            }
        }
    }
    pub(in crate::fs) fn unlink_impl(
        &mut self,
        req: &Request,
        parent: u64,
        name: &std::ffi::OsStr,
        reply: ReplyEmpty,
    ) {
        let Ok(path_str) = self.build_fuse_path(parent, name) else {
            reply.error(libc::ENOENT);
            return;
        };
        let path_type = self.parse_fuse_path(Path::new(&path_str));
        let (skill_name_for_event, relative_for_event) = match &path_type {
            PathType::Passthrough {
                skill_name,
                relative_path,
            } => (Some(skill_name.clone()), Some(relative_path.clone())),
            PathType::SkillMd { skill_name } => {
                (Some(skill_name.clone()), Some(PathBuf::from("SKILL.md")))
            }
            PathType::SkillDir { skill_name } => (Some(skill_name.clone()), None),
            _ => (None, None),
        };

        // The skill-discover namespace is always read-only — mirror the
        // write/open/setattr/symlink/link guards (write.rs) so `unlink`
        // cannot delete the physical backing tree through the virtual
        // view.
        if let Some(errno) =
            self.enforce_skill_discover_readonly(req, &path_type, SkillEventKind::Delete)
        {
            reply.error(errno);
            return;
        }

        // S3: refuse to unlink under a reserved lifecycle namespace.
        if let Some(errno) =
            self.enforce_lifecycle_reservation(&path_type, SkillEventKind::Delete, req, None)
        {
            reply.error(errno);
            return;
        }

        // S1: refuse to unlink anything under `.skill-meta/**`.
        if let Some(errno) = self.enforce_skill_meta(&path_type, SkillEventKind::Delete, req, None)
        {
            reply.error(errno);
            return;
        }

        // I4/H3: reject unlink on hidden skills unless grace-allowed.
        {
            let reject = match &path_type {
                PathType::Passthrough {
                    skill_name,
                    relative_path,
                } => self.should_reject_hidden_write(skill_name, Some(relative_path)),
                PathType::SkillMd { skill_name } => {
                    self.should_reject_hidden_write(skill_name, Some(Path::new("SKILL.md")))
                }
                PathType::NestedPassthrough {
                    category,
                    skill_name,
                    relative_path,
                } => self.should_reject_hermes_nested_hidden_write(
                    category,
                    skill_name,
                    Some(relative_path),
                ),
                PathType::NestedSkillMd {
                    category,
                    skill_name,
                } => self.should_reject_hermes_nested_hidden_write(
                    category,
                    skill_name,
                    Some(Path::new("SKILL.md")),
                ),
                _ => false,
            };
            if reject {
                self.emit_op_event_with_detail(
                    req,
                    &path_type,
                    SkillEventKind::Delete,
                    SkillEventAction::Rejected,
                    Some(libc::ENOENT),
                    None,
                    Some("class=hidden_skill".to_string()),
                );
                reply.error(libc::ENOENT);
                return;
            }
        }

        let physical = match self.resolve_physical_path(&path_str) {
            Some(p) => p,
            None => {
                self.ro_warn("unlink", &path_str);
                self.emit_event(
                    SkillEvent::new(SkillEventKind::Delete)
                        .with_optional_skill_name(skill_name_for_event)
                        .with_optional_relative_path(relative_for_event)
                        .with_action(SkillEventAction::Rejected)
                        .with_errno(libc::EROFS)
                        .with_caller(req.uid(), req.gid()),
                );
                reply.error(libc::EROFS);
                return;
            }
        };

        debug!(parent, name = %name.to_string_lossy(), ?physical, "unlink");

        let unlink_result = match std::fs::remove_file(&physical) {
            Ok(()) => Ok(()),
            Err(e) if e.raw_os_error() == Some(libc::ENAMETOOLONG) => self
                .open_backing_parent(&physical)
                .and_then(|(parent, leaf)| unlinkat_leaf(&parent, &leaf, 0)),
            Err(e) => Err(e),
        };
        match unlink_result {
            Ok(()) => {
                // Remove inode mapping.
                if let Some(ino) = self.inodes.lookup_by_path(&path_str) {
                    self.inodes.remove(ino);
                }
                // Fast-path store sync: if deleting SKILL.md, remove it
                // from the store — but only when the deleted manifest
                // actually backs the entry. The store keys skills by
                // leaf name, so a losing same-leaf candidate (an inbox
                // install, or a flat in-place slot shadowed by a
                // categorized owner) must not drop the retained owner's
                // entry: its manifest is untouched and a fresh scan
                // re-discovers it.
                if let PathType::SkillMd { skill_name } = &path_type {
                    if self.store_entry_backs_manifest(skill_name, &physical) {
                        self.store.write().remove(skill_name);
                        info!(name = %skill_name, "sync: removed skill (SKILL.md deleted)");
                    } else {
                        info!(
                            name = %skill_name,
                            "sync: deleted manifest does not back the store entry — \
                             kept the retained owner"
                        );
                    }
                }
                // Hermes nested manifests share the leaf-keyed store, so
                // deleting the marker that backs the entry removes it from
                // the live store — the deletion-side twin of the create-side
                // registration. The removal stays ownership-gated like the
                // flat arm above: the store keys skills by leaf, so a losing
                // same-leaf candidate's unlink must not drop the retained
                // owner (its manifest is untouched and a fresh scan
                // re-discovers it).
                if let PathType::NestedSkillMd { skill_name, .. } = &path_type {
                    if self.store_entry_backs_manifest(skill_name, &physical) {
                        self.store.write().remove(skill_name);
                        info!(name = %skill_name, "sync: removed nested skill (SKILL.md deleted)");
                    } else {
                        info!(
                            name = %skill_name,
                            "sync: deleted nested manifest does not back the store entry — \
                             kept the retained owner"
                        );
                    }
                }
                // L1 inbox manifests (`/.skillfs-inbox/<skill>/SKILL.md`) share
                // the physical candidate directory with flat skills and are
                // already synced on direct create/write; unlinking the backing
                // manifest must likewise withdraw the live store entry without
                // disturbing a same-leaf winner owned by another path.
                self.sync_inbox_manifest_unlink(&path_type, &physical);
                // D1.3-demo: enqueue a refresh against the owning
                // skill so the controller can either install a fresh
                // decision (if any state remains) or hide the entry.
                //
                // L1: inbox unlinks only enqueue a refresh when the
                // leaf is the install-complete sentinel (e.g. the
                // installer is rolling back its own complete signal
                // mid-install). Plain candidate-file deletions during
                // an in-progress install must not run scan/resolve.
                match &path_type {
                    PathType::SkillMd { skill_name } => self.observe_mutation(
                        skill_name,
                        Some(Path::new("SKILL.md")),
                        MutationKind::Unlink,
                    ),
                    PathType::Passthrough {
                        skill_name,
                        relative_path,
                    } => self.observe_mutation(
                        skill_name,
                        Some(relative_path.as_path()),
                        MutationKind::Unlink,
                    ),
                    PathType::InboxPassthrough {
                        skill_name,
                        relative_path,
                    } => self.inbox_observe_install_complete(
                        skill_name,
                        relative_path.as_path(),
                        MutationKind::Unlink,
                    ),
                    PathType::NestedSkillMd {
                        category,
                        skill_name,
                    } => {
                        let nested_id = Self::hermes_skill_id(category, skill_name);
                        self.observe_mutation(
                            &nested_id,
                            Some(Path::new("SKILL.md")),
                            MutationKind::Unlink,
                        );
                    }
                    PathType::NestedPassthrough {
                        category,
                        skill_name,
                        relative_path,
                    } => {
                        let nested_id = Self::hermes_skill_id(category, skill_name);
                        self.observe_mutation(
                            &nested_id,
                            Some(relative_path.as_path()),
                            MutationKind::Unlink,
                        );
                    }
                    _ => {}
                }
                self.emit_event(
                    SkillEvent::new(SkillEventKind::Delete)
                        .with_optional_skill_name(skill_name_for_event)
                        .with_optional_relative_path(relative_for_event)
                        .with_action(SkillEventAction::Allowed)
                        .with_caller(req.uid(), req.gid()),
                );
                reply.ok();
            }
            Err(e) => {
                warn!(op = "unlink", path = %path_str, error = %e, "unlink failed");
                let err = errno(&e);
                self.emit_event(
                    SkillEvent::new(SkillEventKind::Delete)
                        .with_optional_skill_name(skill_name_for_event)
                        .with_optional_relative_path(relative_for_event)
                        .with_action(SkillEventAction::Failed)
                        .with_errno(err)
                        .with_caller(req.uid(), req.gid()),
                );
                reply.error(err);
            }
        }
    }
    pub(in crate::fs) fn rmdir_impl(
        &mut self,
        req: &Request,
        parent: u64,
        name: &std::ffi::OsStr,
        reply: ReplyEmpty,
    ) {
        let Ok(path_str) = self.build_fuse_path(parent, name) else {
            reply.error(libc::ENOENT);
            return;
        };
        let path_type = self.parse_fuse_path(Path::new(&path_str));

        // The skill-discover namespace is always read-only — mirror the
        // write/open/setattr/symlink/link guards (write.rs) so `rmdir`
        // cannot delete the physical backing tree through the virtual
        // view.
        if let Some(errno) =
            self.enforce_skill_discover_readonly(req, &path_type, SkillEventKind::Delete)
        {
            reply.error(errno);
            return;
        }

        // S3: refuse to rmdir a reserved lifecycle namespace or any
        // directory beneath one. The gate fires before any physical
        // resolution so the source tree is untouched.
        if let Some(errno) =
            self.enforce_lifecycle_reservation(&path_type, SkillEventKind::Delete, req, None)
        {
            reply.error(errno);
            return;
        }

        // S1: refuse to remove `.skill-meta/**` directories.
        if let Some(errno) = self.enforce_skill_meta(&path_type, SkillEventKind::Delete, req, None)
        {
            reply.error(errno);
            return;
        }

        // I4/H3: reject rmdir on hidden skills unless grace-allowed.
        {
            let reject = match &path_type {
                PathType::Passthrough {
                    skill_name,
                    relative_path,
                } => self.should_reject_hidden_write(skill_name, Some(relative_path)),
                PathType::SkillDir { skill_name } => {
                    self.should_reject_hidden_write(skill_name, None)
                }
                PathType::NestedPassthrough {
                    category,
                    skill_name,
                    relative_path,
                } => self.should_reject_hermes_nested_hidden_write(
                    category,
                    skill_name,
                    Some(relative_path),
                ),
                PathType::NestedSkillDir {
                    category,
                    skill_name,
                } => self.should_reject_hermes_nested_hidden_write(category, skill_name, None),
                _ => false,
            };
            if reject {
                self.emit_op_event_with_detail(
                    req,
                    &path_type,
                    SkillEventKind::Delete,
                    SkillEventAction::Rejected,
                    Some(libc::ENOENT),
                    None,
                    Some("class=hidden_skill".to_string()),
                );
                reply.error(libc::ENOENT);
                return;
            }
        }

        let physical = match self.resolve_physical_path(&path_str) {
            Some(p) => p,
            None => {
                self.ro_warn("rmdir", &path_str);
                reply.error(libc::EROFS);
                return;
            }
        };

        debug!(parent, name = %name.to_string_lossy(), ?physical, "rmdir");

        let rmdir_result = match std::fs::remove_dir(&physical) {
            Ok(()) => Ok(()),
            Err(e) if e.raw_os_error() == Some(libc::ENAMETOOLONG) => self
                .open_backing_parent(&physical)
                .and_then(|(parent, leaf)| unlinkat_leaf(&parent, &leaf, libc::AT_REMOVEDIR)),
            Err(e) => Err(e),
        };
        match rmdir_result {
            Ok(()) => {
                // Remove inode and all children.
                self.inodes.remove_recursive(&path_str);
                // Fast-path store sync: if removing a skill directory.
                // L1: inbox-side rmdir of `<inbox>/<skill>` removes the
                // physical `source/<skill>` candidate dir, so the store
                // entry should drop too — the live source for that
                // skill no longer exists.
                let removed_skill = match &path_type {
                    PathType::SkillDir { skill_name } | PathType::InboxSkillDir { skill_name } => {
                        // Ownership gate: the removed directory is only
                        // one candidate for the leaf key. When the store
                        // entry is backed by a different manifest (a
                        // categorized same-leaf owner retained by the
                        // duplicate-name rule), removing the losing
                        // candidate must not drop the retained owner —
                        // its manifest is untouched and a fresh scan
                        // re-discovers it.
                        if self.store_entry_backs_manifest(skill_name, &physical.join("SKILL.md")) {
                            self.store.write().remove(skill_name);
                            info!(name = %skill_name, "sync: removed skill (directory deleted)");
                            Some(skill_name.clone())
                        } else {
                            info!(
                                name = %skill_name,
                                "sync: removed directory does not back the store entry — \
                                 kept the retained owner"
                            );
                            None
                        }
                    }
                    _ => None,
                };
                // D1.3-demo: enqueue a refresh. For a removed skill
                // directory the resolve will typically fail (the dir
                // no longer exists) and the controller's
                // failed-resolve policy hides the entry, which lines
                // up with the store removal above.
                //
                // L1: an inbox-side rmdir of the candidate skill dir
                // tears down the runtime mapping the same way (the
                // resolve below will fail because the dir is gone, and
                // the controller's `HideOnFailure` default kicks in).
                // Inbox sub-dir rmdirs only enqueue when the leaf is
                // the install-complete sentinel.
                match &path_type {
                    PathType::SkillDir { .. } | PathType::InboxSkillDir { .. } => {
                        if let Some(name) = removed_skill {
                            self.observe_mutation(&name, None, MutationKind::Rmdir);
                        }
                    }
                    PathType::Passthrough {
                        skill_name,
                        relative_path,
                    } => self.observe_mutation(
                        skill_name,
                        Some(relative_path.as_path()),
                        MutationKind::Rmdir,
                    ),
                    PathType::InboxPassthrough {
                        skill_name,
                        relative_path,
                    } => self.inbox_observe_install_complete(
                        skill_name,
                        relative_path.as_path(),
                        MutationKind::Rmdir,
                    ),
                    PathType::NestedSkillDir {
                        category,
                        skill_name,
                    } => {
                        let nested_id = Self::hermes_skill_id(category, skill_name);
                        self.observe_mutation(&nested_id, None, MutationKind::Rmdir);
                    }
                    PathType::NestedPassthrough {
                        category,
                        skill_name,
                        relative_path,
                    } => {
                        let nested_id = Self::hermes_skill_id(category, skill_name);
                        self.observe_mutation(
                            &nested_id,
                            Some(relative_path.as_path()),
                            MutationKind::Rmdir,
                        );
                    }
                    _ => {}
                }
                reply.ok();
            }
            Err(e) => {
                warn!(op = "rmdir", path = %path_str, error = %e, "rmdir failed");
                reply.error(errno(&e));
            }
        }
    }
    pub(in crate::fs) fn rename_impl(
        &mut self,
        req: &Request,
        parent: u64,
        name: &std::ffi::OsStr,
        newparent: u64,
        newname: &std::ffi::OsStr,
        flags: u32,
        reply: ReplyEmpty,
    ) {
        // Phase 1 rename flag policy: only plain rename and `RENAME_NOREPLACE`
        // are supported. Any other bit (including `RENAME_EXCHANGE`,
        // `RENAME_WHITEOUT`, or unknown bits) must be rejected with `EINVAL`
        // so callers don't get a silent fall-through to plain rename.
        #[cfg(target_os = "linux")]
        const SUPPORTED_RENAME_FLAGS: u32 = libc::RENAME_NOREPLACE;
        #[cfg(not(target_os = "linux"))]
        const SUPPORTED_RENAME_FLAGS: u32 = 0;

        if flags & !SUPPORTED_RENAME_FLAGS != 0 {
            warn!(flags, "rename: rejecting unsupported flags");
            self.emit_event(
                SkillEvent::new(SkillEventKind::Rename)
                    .with_action(SkillEventAction::Failed)
                    .with_errno(libc::EINVAL)
                    .with_caller(req.uid(), req.gid())
                    .with_detail(format!("flags=0x{:x}", flags)),
            );
            reply.error(libc::EINVAL);
            return;
        }
        let no_replace = flags & SUPPORTED_RENAME_FLAGS != 0;

        let Ok(old_path) = self.build_fuse_path(parent, name) else {
            reply.error(libc::ENOENT);
            return;
        };
        let new_path = match self.build_fuse_path(newparent, newname) {
            Ok(p) => p,
            Err(err) => {
                reply.error(err);
                return;
            }
        };
        let old_path_type = self.parse_fuse_path(Path::new(&old_path));
        let new_path_type = self.parse_fuse_path(Path::new(&new_path));
        let (event_skill, event_relative) = match &old_path_type {
            PathType::Passthrough {
                skill_name,
                relative_path,
            } => (Some(skill_name.clone()), Some(relative_path.clone())),
            PathType::SkillMd { skill_name } => {
                (Some(skill_name.clone()), Some(PathBuf::from("SKILL.md")))
            }
            PathType::SkillDir { skill_name } => (Some(skill_name.clone()), None),
            _ => (None, None),
        };

        // The skill-discover namespace is always read-only — mirror the
        // write/open/setattr/symlink/link guards (write.rs) for both
        // sides of the rename so the physical backing tree can neither
        // be moved out from under the virtual view nor be replaced by a
        // rename onto the reserved name. This gate must fire before the
        // cross-namespace EXDEV short-circuit below: a skill-discover
        // path renamed to or from the inbox is still a mutation of the
        // read-only namespace, and answering it with EXDEV would make
        // `mv` fall back to copy+unlink against the read-only side,
        // leaving a partial target behind.
        if let Some(errno) =
            self.enforce_skill_discover_readonly(req, &old_path_type, SkillEventKind::Rename)
        {
            reply.error(errno);
            return;
        }
        if let Some(errno) =
            self.enforce_skill_discover_readonly(req, &new_path_type, SkillEventKind::Rename)
        {
            reply.error(errno);
            return;
        }

        // L1: cross-namespace renames between `/skills` and the
        // inbox would either silently rebind the same physical inode
        // under both namespaces or break the symmetry the inbox is
        // supposed to provide. Refuse with `EXDEV` so callers can
        // re-issue as create + write + unlink on each side.
        let old_is_inbox = matches!(
            old_path_type,
            PathType::InboxDir | PathType::InboxSkillDir { .. } | PathType::InboxPassthrough { .. }
        );
        let new_is_inbox = matches!(
            new_path_type,
            PathType::InboxDir | PathType::InboxSkillDir { .. } | PathType::InboxPassthrough { .. }
        );
        if old_is_inbox != new_is_inbox {
            warn!(
                old = %old_path,
                new = %new_path,
                "rename: refusing cross-namespace rename between inbox and /skills"
            );
            self.emit_event(
                SkillEvent::new(SkillEventKind::Rename)
                    .with_optional_skill_name(event_skill.clone())
                    .with_optional_relative_path(event_relative.clone())
                    .with_action(SkillEventAction::Rejected)
                    .with_errno(libc::EXDEV)
                    .with_caller(req.uid(), req.gid())
                    .with_detail(format!(
                        "class=cross_namespace_rename old={} new={}",
                        old_path, new_path
                    )),
            );
            reply.error(libc::EXDEV);
            return;
        }

        // L1: defense in depth — keep the inbox name shape rule on
        // both sides of an inbox-internal rename, so `mv inbox/foo
        // inbox/.git` cannot create `source/.git` and quietly drop
        // out of the inbox listing.
        for pt in [&old_path_type, &new_path_type] {
            match pt {
                PathType::InboxSkillDir { skill_name }
                | PathType::InboxPassthrough { skill_name, .. } => {
                    if !Self::is_inbox_skill_name_allowed(skill_name) {
                        self.emit_event(
                            SkillEvent::new(SkillEventKind::Rename)
                                .with_optional_skill_name(event_skill.clone())
                                .with_optional_relative_path(event_relative.clone())
                                .with_action(SkillEventAction::Rejected)
                                .with_errno(libc::EACCES)
                                .with_caller(req.uid(), req.gid())
                                .with_detail(format!(
                                    "class=invalid_inbox_skill_name skill={} old={} new={}",
                                    skill_name, old_path, new_path
                                )),
                        );
                        reply.error(libc::EACCES);
                        return;
                    }
                }
                _ => {}
            }
        }

        // S3: reject renames that source from or target a reserved
        // lifecycle namespace. Both sides are checked before physical
        // resolution so the source remains untouched on rejection.
        if let Some(errno) = self.enforce_lifecycle_reservation(
            &old_path_type,
            SkillEventKind::Rename,
            req,
            Some(new_path.clone()),
        ) {
            reply.error(errno);
            return;
        }
        if let Some(errno) = self.enforce_lifecycle_reservation(
            &new_path_type,
            SkillEventKind::Rename,
            req,
            Some(new_path.clone()),
        ) {
            reply.error(errno);
            return;
        }

        // S1: refuse renames that move out of `.skill-meta/**` (mutates the
        // protected metadata directory) or into `.skill-meta/**` (creates a
        // new entry inside it). The from-side check fires before any
        // physical resolution so the source remains untouched.
        if let Some(errno) = self.enforce_skill_meta(
            &old_path_type,
            SkillEventKind::Rename,
            req,
            Some(new_path.clone()),
        ) {
            reply.error(errno);
            return;
        }
        if let Some(errno) = self.enforce_skill_meta(
            &new_path_type,
            SkillEventKind::Rename,
            req,
            Some(new_path.clone()),
        ) {
            reply.error(errno);
            return;
        }

        // Refuse untrusted directory renames that shift a skill directory
        // carrying `.skill-meta` across skill-slot <-> passthrough depth
        // boundaries (preventing relocation into a wrapper subtree and back).
        let is_skill_slot = |pt: &PathType| {
            matches!(
                pt,
                PathType::SkillDir { .. }
                    | PathType::InboxSkillDir { .. }
                    | PathType::NestedSkillDir { .. }
            )
        };
        let is_passthrough_slot = |pt: &PathType| {
            matches!(
                pt,
                PathType::Passthrough { .. }
                    | PathType::InboxPassthrough { .. }
                    | PathType::NestedPassthrough { .. }
            )
        };
        let crosses_skill_meta_depth = (is_skill_slot(&old_path_type)
            && is_passthrough_slot(&new_path_type))
            || (is_passthrough_slot(&old_path_type) && is_skill_slot(&new_path_type));
        if crosses_skill_meta_depth
            && self.resolve_physical_path(&old_path).is_some_and(|p| {
                std::fs::symlink_metadata(p.join(crate::security::SKILL_META_DIR)).is_ok()
            })
            && !self.evaluate_trusted_writer(req).is_allowed()
        {
            self.emit_op_event_with_detail(
                req,
                &old_path_type,
                SkillEventKind::Rename,
                SkillEventAction::Rejected,
                Some(libc::EACCES),
                None,
                Some(format!(
                    "class=skill_meta_depth_shift old={old_path} new={new_path}"
                )),
            );
            reply.error(libc::EACCES);
            return;
        }

        // Passthrough labels can denote real directories as well as files.
        // Preserve directory moves while refusing non-directories in virtual
        // directory slots, with the errno used by create at the same slot.
        let virtual_slot_errno = match (&old_path_type, &new_path_type) {
            (
                PathType::SkillMd { .. }
                | PathType::Passthrough { .. }
                | PathType::NestedSkillMd { .. }
                | PathType::NestedPassthrough { .. }
                | PathType::HermesMeta { .. }
                | PathType::HermesMetaChild { .. }
                | PathType::CategoryPassthrough { .. },
                PathType::SkillDir { .. }
                | PathType::CategoryDir { .. }
                | PathType::Root
                | PathType::SkillsDir,
            ) => Some(libc::EROFS),
            (PathType::InboxPassthrough { .. }, PathType::InboxSkillDir { .. }) => {
                Some(libc::EISDIR)
            }
            _ => None,
        };
        if let Some(slot_errno) = virtual_slot_errno {
            // A cached entry's absolute physical path can exceed PATH_MAX.
            // Probe through its parent fd without following symlinks, and
            // propagate probe errors rather than allowing an untyped move.
            let Some(old_physical) = self.resolve_physical_path(&old_path) else {
                reply.error(libc::EROFS);
                return;
            };
            match self.backing_metadata(&old_physical) {
                Ok(meta) if !meta.is_dir() => {
                    self.ro_warn("rename", &new_path);
                    self.emit_op_event_with_detail(
                        req,
                        &old_path_type,
                        SkillEventKind::Rename,
                        SkillEventAction::Rejected,
                        Some(slot_errno),
                        None,
                        Some(format!(
                            "class=virtual_dir_slot old={old_path} new={new_path}"
                        )),
                    );
                    reply.error(slot_errno);
                    return;
                }
                Ok(_) => {}
                Err(e) => {
                    reply.error(errno(&e));
                    return;
                }
            }
        }

        // I4/H3: reject renames on hidden skills unless both sides
        // match the post-publish grace whitelist.
        //
        // I2 carve-out: a staging-root → skill-dir rename is the
        // install-completion mechanism. The destination name is
        // usually still ledger-hidden at rename time (the resolver has
        // not seen the new skill yet), so the hidden gate must not
        // fire on either side of that rename — the post-publish grace
        // session started right after the rename is what gates
        // follow-up mutations. (The staging validation block below
        // re-derives the same shape for its own checks.)
        let staging_install_rename = matches!(
            (&old_path_type, &new_path_type),
            (
                PathType::SkillDir { skill_name: old_name },
                PathType::SkillDir { .. },
            ) if self.is_staging_skill_root(old_name)
        ) || matches!(
            (&old_path_type, &new_path_type),
            (
                PathType::NestedSkillDir { skill_name: old_skill, .. },
                PathType::NestedSkillDir { .. },
            ) if self.is_staging_skill_root(old_skill)
        );
        // Hidden *sources* are always rejected, and so are hidden
        // *targets that already exist on disk*. A target side that
        // does not physically exist is the whole-skill rename /
        // store-sync flow: the new name has no resolver entry yet,
        // which `should_reject_hidden_write` would misread as
        // `Hidden` (a missing entry resolves hidden), so the free
        // target is only rejected when a physical skill directory is
        // actually being renamed onto.
        for (is_target_side, pt) in [(false, &old_path_type), (true, &new_path_type)] {
            let reject = match pt {
                PathType::Passthrough {
                    skill_name,
                    relative_path,
                } => self.should_reject_hidden_write(skill_name, Some(relative_path)),
                PathType::SkillMd { skill_name } => {
                    self.should_reject_hidden_write(skill_name, Some(Path::new("SKILL.md")))
                }
                PathType::SkillDir { skill_name } => {
                    !staging_install_rename
                        && self.should_reject_hidden_write(skill_name, None)
                        && (!is_target_side
                            || std::fs::symlink_metadata(self.skill_physical_dir(skill_name))
                                .is_ok())
                }
                PathType::NestedPassthrough {
                    category,
                    skill_name,
                    relative_path,
                } => self.should_reject_hermes_nested_hidden_write(
                    category,
                    skill_name,
                    Some(relative_path),
                ),
                PathType::NestedSkillMd {
                    category,
                    skill_name,
                } => self.should_reject_hermes_nested_hidden_write(
                    category,
                    skill_name,
                    Some(Path::new("SKILL.md")),
                ),
                PathType::NestedSkillDir {
                    category,
                    skill_name,
                } => {
                    !staging_install_rename
                        && self.should_reject_hermes_nested_hidden_write(category, skill_name, None)
                }
                _ => false,
            };
            if reject {
                self.emit_op_event_with_detail(
                    req,
                    pt,
                    SkillEventKind::Rename,
                    SkillEventAction::Rejected,
                    Some(libc::ENOENT),
                    None,
                    Some("class=hidden_skill".to_string()),
                );
                reply.error(libc::ENOENT);
                return;
            }
        }

        // I2/H3: staging-to-skill rename validation. When a staging root
        // is renamed to a skill directory, validate the target name
        // against sensitive namespaces and invalid skill name shapes.
        // Flat layout: SkillDir → SkillDir.
        // Hermes layout: NestedSkillDir → NestedSkillDir (any category
        // pair — the guard is the old side's leaf name, not the scope),
        // and staging roots in EITHER scope heading for a top-level
        // target, classified by NAME (see the H3 arm below for why the
        // type pairs alone cannot enumerate them).
        let is_staging_rename = if let Some(ref matcher) = self.staging_matcher {
            match (&old_path_type, &new_path_type) {
                (
                    PathType::SkillDir {
                        skill_name: old_name,
                    },
                    PathType::SkillDir {
                        skill_name: new_name,
                    },
                ) if matcher.is_staging_root(old_name) => {
                    if !crate::security::install::is_valid_staging_rename_target(new_name, matcher)
                    {
                        warn!(
                            old = %old_path,
                            new = %new_path,
                            "rename: rejecting staging rename to invalid target"
                        );
                        self.emit_event(
                            SkillEvent::new(SkillEventKind::Rename)
                                .with_optional_skill_name(event_skill.clone())
                                .with_optional_relative_path(event_relative.clone())
                                .with_action(SkillEventAction::Rejected)
                                .with_errno(libc::EACCES)
                                .with_caller(req.uid(), req.gid())
                                .with_detail(format!(
                                    "class=invalid_staging_rename_target old={} new={}",
                                    old_path, new_path
                                )),
                        );
                        reply.error(libc::EACCES);
                        return;
                    }
                    true
                }
                // H3: Hermes nested staging rename, any category pair.
                // The staging contract is keyed on the old side's leaf
                // name, so an intra-category move and a cross-category
                // move must be validated identically: requiring
                // old_cat == new_cat let `mv /apple/.openclaw-install-stage-x
                // /banana/.skill-meta` bypass the target validation
                // entirely.
                (
                    PathType::NestedSkillDir {
                        skill_name: old_skill,
                        ..
                    },
                    PathType::NestedSkillDir {
                        skill_name: new_skill,
                        ..
                    },
                ) if matcher.is_staging_root(old_skill) => {
                    if !crate::security::install::is_valid_staging_rename_target(new_skill, matcher)
                    {
                        warn!(
                            old = %old_path,
                            new = %new_path,
                            "rename: rejecting Hermes staging rename to invalid target"
                        );
                        self.emit_event(
                            SkillEvent::new(SkillEventKind::Rename)
                                .with_optional_skill_name(event_skill.clone())
                                .with_optional_relative_path(event_relative.clone())
                                .with_action(SkillEventAction::Rejected)
                                .with_errno(libc::EACCES)
                                .with_caller(req.uid(), req.gid())
                                .with_detail(format!(
                                    "class=invalid_staging_rename_target old={} new={}",
                                    old_path, new_path
                                )),
                        );
                        reply.error(libc::EACCES);
                        return;
                    }
                    true
                }
                // H3: Hermes top-level staging rename, classified by NAME
                // rather than by type pair. While a top-level staging root
                // is being populated it parses as a CategoryDir (no
                // SKILL.md yet — an interrupted install) and as a SkillDir
                // once the manifest has been written. The rename target
                // parses as a CategoryDir (non-in-place mount, or a name
                // that already exists as a directory), as a HermesMeta
                // (in-place mount, fresh name: the depth-1 in-place
                // rewrite classifies not-yet-existing entries as
                // top-level files), or as a NestedSkillDir (root →
                // category scope crossing: `/.openclaw-install-stage-x` →
                // `/apple/<name>`). A (SkillDir, SkillDir) pair is already
                // validated by the flat arm above and a nested → nested
                // pair by the arm above this one, so this arm observes
                // every other combination — including the category → root
                // crossing, where the SOURCE parses as a NestedSkillDir
                // under one of the three top-level target shapes:
                // `mv /apple/.openclaw-install-stage-x /.skill-meta`
                // matched no arm and let a sensitive name land at the
                // root, while a valid category → root completion never
                // received its install-complete signal. The staging
                // contract follows the old side's leaf name whatever
                // scope it lives in, so the nested source is validated
                // against the bare top-level target name and notified
                // with the bare top-level skill id (the notify match
                // below already keys CategoryDir/HermesMeta/SkillDir
                // targets on the bare name).
                (
                    PathType::SkillDir {
                        skill_name: old_name,
                    }
                    | PathType::CategoryDir { category: old_name }
                    | PathType::NestedSkillDir {
                        skill_name: old_name,
                        ..
                    },
                    PathType::SkillDir {
                        skill_name: new_name,
                    }
                    | PathType::CategoryDir { category: new_name }
                    | PathType::HermesMeta { name: new_name }
                    | PathType::NestedSkillDir {
                        skill_name: new_name,
                        ..
                    },
                ) if self.skill_layout == SkillLayout::Hermes
                    && matcher.is_staging_root(old_name) =>
                {
                    if !crate::security::install::is_valid_staging_rename_target(new_name, matcher)
                    {
                        warn!(
                            old = %old_path,
                            new = %new_path,
                            "rename: rejecting Hermes top-level staging rename to invalid target"
                        );
                        self.emit_event(
                            SkillEvent::new(SkillEventKind::Rename)
                                .with_optional_skill_name(event_skill.clone())
                                .with_optional_relative_path(event_relative.clone())
                                .with_action(SkillEventAction::Rejected)
                                .with_errno(libc::EACCES)
                                .with_caller(req.uid(), req.gid())
                                .with_detail(format!(
                                    "class=invalid_staging_rename_target old={} new={}",
                                    old_path, new_path
                                )),
                        );
                        reply.error(libc::EACCES);
                        return;
                    }
                    true
                }
                _ => false,
            }
        } else {
            false
        };

        let old_physical = match self.resolve_physical_path(&old_path) {
            Some(p) => p,
            None => {
                self.ro_warn("rename", &old_path);
                self.emit_event(
                    SkillEvent::new(SkillEventKind::Rename)
                        .with_optional_skill_name(event_skill.clone())
                        .with_optional_relative_path(event_relative.clone())
                        .with_action(SkillEventAction::Rejected)
                        .with_errno(libc::EROFS)
                        .with_caller(req.uid(), req.gid())
                        .with_detail(new_path.clone()),
                );
                reply.error(libc::EROFS);
                return;
            }
        };
        let resolved_new_physical = match self.resolve_physical_path(&new_path) {
            Some(p) => p,
            None => {
                self.ro_warn("rename", &new_path);
                self.emit_event(
                    SkillEvent::new(SkillEventKind::Rename)
                        .with_optional_skill_name(event_skill.clone())
                        .with_optional_relative_path(event_relative.clone())
                        .with_action(SkillEventAction::Rejected)
                        .with_errno(libc::EROFS)
                        .with_caller(req.uid(), req.gid())
                        .with_detail(new_path.clone()),
                );
                reply.error(libc::EROFS);
                return;
            }
        };
        let new_physical = match (&old_path_type, &new_path_type) {
            (
                PathType::SkillDir { .. },
                PathType::SkillDir {
                    skill_name: new_name,
                },
            ) if self.skill_layout == SkillLayout::Flat
                && self.flat_skill_source_path(new_name).is_none()
                && matches!(
                    std::fs::symlink_metadata(&resolved_new_physical),
                    Err(error) if error.kind() == std::io::ErrorKind::NotFound
                ) =>
            {
                old_physical
                    .parent()
                    .map(|parent| parent.join(new_name))
                    .unwrap_or(resolved_new_physical)
            }
            _ => resolved_new_physical,
        };

        // A category promotion claims the destination leaf even though the
        // inbox only treats the first component as a Skill name.
        if newname
            .to_str()
            .and_then(|name| self.packages.projected_package(name))
            .is_some()
            && self.source_root_for(&new_physical).is_some_and(|source| {
                skillfs_core::store::would_load_categorized_skill(
                    &source,
                    &old_physical,
                    &new_physical,
                )
            })
        {
            reply.error(libc::EROFS);
            return;
        }

        debug!(
            old = %old_path, new = %new_path,
            ?old_physical, ?new_physical,
            no_replace,
            "rename"
        );

        // POSIX rename(2) over hard links to the same backing object is a
        // successful no-op: both directory entries survive. Detect it by
        // object identity BEFORE the physical rename (the old path is gone
        // afterwards in every other case), because the post-rename inode
        // surgery below would otherwise evict the replaced name's mapping
        // even though that path is still live.
        let hardlink_noop = match (
            backing_object_identity(self, &old_physical),
            backing_object_identity(self, &new_physical),
        ) {
            (Some(old_id), Some(new_id)) => old_id == new_id,
            _ => false,
        };

        let rename_result = if no_replace {
            rename_noreplace(&old_physical, &new_physical)
        } else {
            std::fs::rename(&old_physical, &new_physical)
        };
        let rename_result = match rename_result {
            Ok(()) => Ok(()),
            Err(e) if e.raw_os_error() == Some(libc::ENAMETOOLONG) => self
                .open_backing_parent(&old_physical)
                .and_then(|(old_parent, old_leaf)| {
                    let (new_parent, new_leaf) = self.open_backing_parent(&new_physical)?;
                    let flags = if no_replace {
                        SUPPORTED_RENAME_FLAGS
                    } else {
                        0
                    };
                    renameat2_leaf(&old_parent, &old_leaf, &new_parent, &new_leaf, flags)
                }),
            Err(e) => Err(e),
        };

        match rename_result {
            Ok(()) => {
                if hardlink_noop {
                    // Same backing object: the physical rename was a no-op
                    // and both directory entries still resolve. Record the
                    // syscall for the audit trail and leave the inode map,
                    // store, staging notify, and mutation observe untouched
                    // — nothing on disk moved.
                    debug!(
                        old = %old_path, new = %new_path,
                        "rename: same-object hard link, mappings untouched"
                    );
                    self.emit_event(
                        SkillEvent::new(SkillEventKind::Rename)
                            .with_optional_skill_name(event_skill)
                            .with_optional_relative_path(event_relative)
                            .with_action(SkillEventAction::Allowed)
                            .with_caller(req.uid(), req.gid())
                            .with_detail(new_path.clone()),
                    );
                    reply.ok();
                    return;
                }

                // Update inode mappings.
                self.inodes.rename_path(&old_path, &new_path);

                // Store sync for skill-level renames. SkillDir is a flat
                // `/skills/<name>` rename; InboxSkillDir is an inbox-internal
                // rename of the physical `source/<name>` candidate (mkdir /
                // rmdir already sync inbox entries, so rename must too);
                // NestedSkillDir is the Hermes-layout equivalent, whose store
                // key is likewise the directory leaf name. Cross-namespace
                // (inbox <-> /skills) renames were rejected with EXDEV above,
                // so old and new are both in or both out of the inbox here.
                let old_type = old_path_type.clone();
                let mut new_type = new_path_type.clone();
                match (&old_type, &new_type) {
                    (
                        PathType::SkillDir {
                            skill_name: old_name,
                        }
                        | PathType::InboxSkillDir {
                            skill_name: old_name,
                        }
                        | PathType::NestedSkillDir {
                            skill_name: old_name,
                            ..
                        },
                        PathType::SkillDir {
                            skill_name: new_name,
                        }
                        | PathType::InboxSkillDir {
                            skill_name: new_name,
                        }
                        | PathType::NestedSkillDir {
                            skill_name: new_name,
                            ..
                        },
                    ) => {
                        // A same-leaf skill in another directory keeps its store key.
                        if !self
                            .store_entry_backs_manifest(old_name, &old_physical.join("SKILL.md"))
                        {
                            // Plain (never-activated) directory rename: the
                            // store holds no entry originating here, so
                            // leave it untouched — same stance as the
                            // sentinel-gated inbox activation flow.
                            info!(
                                old = %old_name, new = %new_name,
                                "sync: non-skill dir rename left the store untouched"
                            );
                        } else {
                            // Reuse the shared #3999 refresh helper so the
                            // rename keeps its invalid-dirname Degraded
                            // semantics (adopt_directory_name) instead of
                            // the previously inlined remove+upsert.
                            self.update_store_after_skill_rename(old_name, new_name, &new_physical);
                            info!(
                                old = %old_name, new = %new_name,
                                "sync: skill renamed (immediate store update)"
                            );
                        }
                    }
                    (
                        PathType::SkillDir { skill_name }
                        | PathType::InboxSkillDir { skill_name }
                        | PathType::NestedSkillDir { skill_name, .. },
                        PathType::Passthrough { .. }
                        | PathType::InboxPassthrough { .. }
                        | PathType::NestedPassthrough { .. },
                    ) => {
                        if self
                            .store_entry_backs_manifest(skill_name, &old_physical.join("SKILL.md"))
                        {
                            // Discovery stops at a skill's own marker; a
                            // directory moved inside it leaves the loadable set.
                            if self.source_root_for(&new_physical).is_some_and(|root| {
                                skillfs_core::store::is_loadable_categorized_skill(
                                    &root,
                                    &new_physical,
                                )
                            }) {
                                self.update_store_after_skill_rename(
                                    skill_name,
                                    newname.to_str().expect("validated destination name"),
                                    &new_physical,
                                );
                            } else {
                                self.store.write().remove(skill_name);
                            }
                        }
                    }
                    (
                        PathType::Passthrough { .. }
                        | PathType::NestedPassthrough { .. }
                        | PathType::CategoryPassthrough { .. }
                        | PathType::HermesMetaChild { .. },
                        PathType::SkillDir { .. }
                        | PathType::NestedSkillDir { .. }
                        | PathType::CategoryDir { .. }
                        | PathType::HermesMeta { .. },
                    )
                    | (
                        PathType::SkillDir { .. } | PathType::NestedSkillDir { .. },
                        PathType::CategoryDir { .. } | PathType::HermesMeta { .. },
                    ) => {
                        // A fresh Hermes root slot is not classified as a
                        // skill until the directory has landed. Inspect the
                        // destination rather than trusting its old label.
                        self.sync_promoted_skill(&old_physical, &new_physical);
                        if matches!(
                            new_type,
                            PathType::CategoryDir { .. } | PathType::HermesMeta { .. }
                        ) {
                            new_type = self.parse_fuse_path(Path::new(&new_path));
                        }
                    }
                    _ => {
                        // File-level rename inside a skill — trigger re-parse
                        // if SKILL.md is involved.
                        if let PathType::SkillMd { skill_name } = &new_type {
                            self.send_sync(SyncEvent::Reparse {
                                skill_name: skill_name.clone(),
                                source_path: new_physical.clone(),
                                max_skill_size: self.max_skill_size,
                            });
                        }
                        if let PathType::SkillMd { skill_name } = &old_type {
                            // Ownership gate (the removal-side twin of the
                            // directory-rename identity gate above): the
                            // renamed manifest only drops the key when it
                            // backs the stored entry; a losing same-leaf
                            // candidate's rename must leave the retained
                            // owner in place.
                            if self.store_entry_backs_manifest(skill_name, &old_physical) {
                                self.store.write().remove(skill_name);
                            }
                        }
                        // Hermes nested manifests: a rename onto a nested
                        // SKILL.md path re-parses it; a rename away drops
                        // the leaf entry. The drop stays identity-gated —
                        // the store keys nested skills by leaf, so another
                        // category (or a categorized flat source) may own
                        // the same key (the directory-rename arm's
                        // discipline above).
                        if let PathType::NestedSkillMd {
                            category,
                            skill_name,
                            ..
                        } = &new_type
                        {
                            if hermes_nested_sync_eligible(
                                self.staging_matcher.as_deref(),
                                category,
                                skill_name,
                                &new_physical,
                            ) {
                                self.send_sync(SyncEvent::Reparse {
                                    skill_name: skill_name.clone(),
                                    source_path: new_physical.clone(),
                                    max_skill_size: self.max_skill_size,
                                });
                            } else if !hermes_nested_marker_is_regular(&new_physical)
                                && self.store_entry_backs_manifest(skill_name, &new_physical)
                            {
                                // A non-regular marker replaced this
                                // destination's manifest, so the path no
                                // longer carries a loadable one: a fresh
                                // scan excludes the skill, and the live
                                // store must agree — withdraw the entry
                                // the destination identity backs. The
                                // ownership gate keeps a losing same-leaf
                                // candidate's replacement from dropping
                                // the retained owner, and dot/staging
                                // destinations (separate semantics, never
                                // synchronized from) back no entry. The
                                // physical rename itself is untouched.
                                self.store.write().remove(skill_name);
                                info!(
                                    name = %skill_name,
                                    "sync: non-regular marker replaced the nested manifest — \
                                     withdrew the store entry"
                                );
                            }
                        }
                        if let PathType::NestedSkillMd { skill_name, .. } = &old_type {
                            if self.store_entry_backs_manifest(skill_name, &old_physical) {
                                self.store.write().remove(skill_name);
                            }
                        }
                        // L1 inbox manifests: atomic editor saves
                        // (`SKILL.md.tmp` -> `SKILL.md`), rename-aways
                        // (`SKILL.md` -> `SKILL.md.bak`), and cross-candidate
                        // manifest renames land here as `InboxPassthrough`
                        // rather than `SkillMd`. Sync the live store identically
                        // to direct inbox manifest writes while keeping
                        // ownership-gated withdrawal and sentinel-only refresh
                        // observation intact.
                        self.sync_inbox_manifest_rename(
                            &old_type,
                            &old_physical,
                            &new_type,
                            &new_physical,
                        );
                    }
                }

                // I2/H3: staging-to-skill rename triggers exactly one
                // rename mutation notify (non-blocking enqueue).
                // The generic old/new observe pair below is skipped for
                // staging renames.
                if is_staging_rename {
                    let notify_id = match &new_type {
                        PathType::SkillDir {
                            skill_name: new_name,
                        } => Some(new_name.clone()),
                        // H3: Hermes nested staging rename — intra- or
                        // cross-category (the root → category completion).
                        PathType::NestedSkillDir {
                            category,
                            skill_name,
                        } => Some(Self::hermes_skill_id(category, skill_name)),
                        // H3: top-level staging IDs use the bare name.
                        // Category moves retain their pre-rename target
                        // labels, including HermesMeta for an in-place
                        // fresh slot; promotions reclassified as SkillDir
                        // are handled by the first arm above.
                        PathType::CategoryDir { category } => Some(category.clone()),
                        PathType::HermesMeta { name } => Some(name.clone()),
                        _ => None,
                    };
                    if let Some(ref id) = notify_id {
                        if let Some(ref staging_ctrl) = self.staging_controller {
                            staging_ctrl.emit_staging_rename_notify(id);
                        }
                        // I4: start post-publish grace session after staging rename.
                        if let Some(ref pp_ctrl) = self.post_publish_controller {
                            pp_ctrl.start_session_for_dir(
                                id,
                                new_physical.clone(),
                                crate::security::PostPublishSessionKind::StagingRename,
                            );
                        }
                    }
                }

                // D1.3-demo: rename observes both old and new owning
                // skill. If they're identical the controller's
                // per-skill debounce coalesces both relative paths; if
                // they differ the controller schedules independent
                // refreshes for each side.
                // L1: cross-namespace renames between inbox and
                // `/skills` were rejected above, so the old/new sides
                // here are either both inbox or both non-inbox. Inbox
                // renames feed `inbox_observe_install_complete` so
                // they only enqueue a refresh when the leaf is the
                // install-complete sentinel; non-inbox renames keep
                // the D1.3 per-mutation refresh.
                let old_skill_path = match &old_type {
                    PathType::SkillMd { skill_name } => {
                        Some((skill_name.clone(), Some(PathBuf::from("SKILL.md")), false))
                    }
                    PathType::Passthrough {
                        skill_name,
                        relative_path,
                    } => Some((skill_name.clone(), Some(relative_path.clone()), false)),
                    PathType::SkillDir { skill_name } => Some((skill_name.clone(), None, false)),
                    PathType::InboxPassthrough {
                        skill_name,
                        relative_path,
                    } => Some((skill_name.clone(), Some(relative_path.clone()), true)),
                    PathType::InboxSkillDir { skill_name } => {
                        Some((skill_name.clone(), None, true))
                    }
                    // H3: Hermes nested paths.
                    PathType::NestedSkillMd {
                        category,
                        skill_name,
                    } => Some((
                        Self::hermes_skill_id(category, skill_name),
                        Some(PathBuf::from("SKILL.md")),
                        false,
                    )),
                    PathType::NestedPassthrough {
                        category,
                        skill_name,
                        relative_path,
                    } => Some((
                        Self::hermes_skill_id(category, skill_name),
                        Some(relative_path.clone()),
                        false,
                    )),
                    PathType::NestedSkillDir {
                        category,
                        skill_name,
                    } => Some((Self::hermes_skill_id(category, skill_name), None, false)),
                    _ => None,
                };
                let new_skill_path = match &new_type {
                    PathType::SkillMd { skill_name } => {
                        Some((skill_name.clone(), Some(PathBuf::from("SKILL.md")), false))
                    }
                    PathType::Passthrough {
                        skill_name,
                        relative_path,
                    } => Some((skill_name.clone(), Some(relative_path.clone()), false)),
                    PathType::SkillDir { skill_name } => Some((skill_name.clone(), None, false)),
                    PathType::InboxPassthrough {
                        skill_name,
                        relative_path,
                    } => Some((skill_name.clone(), Some(relative_path.clone()), true)),
                    PathType::InboxSkillDir { skill_name } => {
                        Some((skill_name.clone(), None, true))
                    }
                    PathType::NestedSkillMd {
                        category,
                        skill_name,
                    } => Some((
                        Self::hermes_skill_id(category, skill_name),
                        Some(PathBuf::from("SKILL.md")),
                        false,
                    )),
                    PathType::NestedPassthrough {
                        category,
                        skill_name,
                        relative_path,
                    } => Some((
                        Self::hermes_skill_id(category, skill_name),
                        Some(relative_path.clone()),
                        false,
                    )),
                    PathType::NestedSkillDir {
                        category,
                        skill_name,
                    } => Some((Self::hermes_skill_id(category, skill_name), None, false)),
                    _ => None,
                };
                let observe_pair = |fs: &Self, skill: &str, rel: Option<&Path>, is_inbox: bool| {
                    if is_inbox {
                        if let Some(rel_path) = rel {
                            fs.inbox_observe_install_complete(
                                skill,
                                rel_path,
                                MutationKind::Rename,
                            );
                        }
                        // Inbox-skill-dir renames have no relative
                        // path; they intentionally do not enqueue a
                        // refresh on their own (the install-complete
                        // sentinel remains the trigger).
                    } else {
                        fs.observe_mutation(skill, rel, MutationKind::Rename);
                    }
                };
                // I2: staging renames already emitted exactly one
                // install-complete above; skip the generic pair.
                if !is_staging_rename {
                    if let Some((skill, rel, is_inbox)) = &old_skill_path {
                        observe_pair(self, skill, rel.as_deref(), *is_inbox);
                    }
                    if let Some((new_skill, new_rel, is_inbox)) = &new_skill_path {
                        observe_pair(self, new_skill, new_rel.as_deref(), *is_inbox);
                    }
                    // H3: a Hermes category rename moves the source directory
                    // of every nested skill inside it, so each moved skill
                    // gets the same old/new refresh pair a direct skill
                    // rename emits. Without these the resolver keeps only the
                    // pre-rename ids and the moved skills read as hidden. The
                    // leaf set is unchanged by the rename, so enumerating the
                    // landed directory yields exactly the moved skills.
                    if let (
                        PathType::CategoryDir {
                            category: old_category,
                        },
                        PathType::CategoryDir {
                            category: new_category,
                        }
                        | PathType::HermesMeta { name: new_category },
                    ) = (&old_type, &new_type)
                    {
                        // A management name (`.hub`, `.bundled_manifest`,
                        // `.no-bundled-skills`) is never a Skill container:
                        // renaming a category onto one leaves the skills in
                        // a management path, which takes no part in
                        // notify/activation. The same holds for any other
                        // dot-prefixed name: the resolver refuses dot
                        // components, the store loader skips them, and the
                        // listing hides them, so they are managed/reserved
                        // locations, not Skill containers.
                        //
                        // Both sides are judged independently. A hidden
                        // source still registers its leaves in a visible
                        // target, a hidden target only drops the visible
                        // source's old ids, and two hidden categories
                        // refresh nothing at all — no id is ever minted for
                        // or cleared from a namespace the daemon does not
                        // manage.
                        let old_is_notifiable = !is_hermes_management_path(old_category)
                            && !old_category.starts_with('.');
                        let new_is_notifiable = !is_hermes_management_path(new_category)
                            && !new_category.starts_with('.');
                        if old_is_notifiable || new_is_notifiable {
                            for leaf in Self::hermes_category_skill_leaves(&new_physical) {
                                if old_is_notifiable {
                                    self.observe_mutation(
                                        &Self::hermes_skill_id(old_category, &leaf),
                                        None,
                                        MutationKind::Rename,
                                    );
                                }
                                if new_is_notifiable {
                                    self.observe_mutation(
                                        &Self::hermes_skill_id(new_category, &leaf),
                                        None,
                                        MutationKind::Rename,
                                    );
                                }
                            }
                        }
                    }
                }
                self.emit_event(
                    SkillEvent::new(SkillEventKind::Rename)
                        .with_optional_skill_name(event_skill)
                        .with_optional_relative_path(event_relative)
                        .with_action(SkillEventAction::Allowed)
                        .with_caller(req.uid(), req.gid())
                        .with_detail(new_path.clone()),
                );
                reply.ok();
            }
            Err(e) => {
                warn!(
                    op = "rename", old = %old_path, new = %new_path,
                    error = %e, "rename failed"
                );
                let err = errno(&e);
                self.emit_event(
                    SkillEvent::new(SkillEventKind::Rename)
                        .with_optional_skill_name(event_skill)
                        .with_optional_relative_path(event_relative)
                        .with_action(SkillEventAction::Failed)
                        .with_errno(err)
                        .with_caller(req.uid(), req.gid())
                        .with_detail(new_path.clone()),
                );
                reply.error(err);
            }
        }
    }

    /// Leaf names of the real nested skills directly under a Hermes category.
    ///
    /// A leaf counts only when it is a directory (no symlink following) with
    /// a regular `SKILL.md`, mirroring [`Self::hermes_nested_is_skill`]:
    /// plain category children (`docs/`, `README.md`) carry no skill
    /// semantics and must not produce skill-id refreshes. Dot-prefixed
    /// leaves are managed/reserved locations — the store loader skips them
    /// and the category listing hides them — so they are never managed
    /// Skills and are skipped here too.
    fn hermes_category_skill_leaves(category_dir: &Path) -> Vec<String> {
        let Ok(entries) = std::fs::read_dir(category_dir) else {
            return Vec::new();
        };
        let mut leaves: Vec<String> = entries
            .flatten()
            .filter(|entry| {
                entry
                    .file_type()
                    .map(|file_type| file_type.is_dir())
                    .unwrap_or(false)
                    && skillfs_core::store::has_regular_skill_md(&entry.path())
            })
            .filter_map(|entry| entry.file_name().to_str().map(str::to_string))
            .filter(|leaf| !leaf.starts_with('.'))
            .collect();
        leaves.sort();
        leaves
    }

    /// Synchronously refresh the store after a skill-directory rename.
    ///
    /// Drops the old store key and re-parses the `SKILL.md` under its new
    /// path; the *directory* name becomes the store key regardless of what
    /// the frontmatter says (the user may not have updated the `name:`
    /// field yet). Adoption goes through the shared
    /// [`skillfs_core::store::adopt_directory_name`], so renaming a valid
    /// skill to a non-conforming directory (e.g. `foo_bar`) degrades the
    /// entry exactly like the initial scan would, instead of inserting a
    /// cleanly parsed entry under an illegal name.
    ///
    /// The insert goes through `SkillStore::upsert_checked`: when the new
    /// leaf name is already owned by a skill in a different directory, the
    /// loaders' collision rule decides the winner — the store then matches
    /// what a fresh discovery scan of the same tree would produce — and the
    /// loser is reported (and logged) instead of being silently
    /// overwritten. The collision report is returned to the caller.
    fn update_store_after_skill_rename(
        &self,
        old_name: &str,
        new_name: &str,
        new_physical: &Path,
    ) -> Option<skillfs_core::store::LoadError> {
        let md_path = new_physical.join("SKILL.md");
        let root = self.source_root_for(&md_path)?;
        self.store.write().remove(old_name);
        // The mount's ceiling, not the default: reads, listings and the
        // sync-worker reparses all refuse over-limit manifests, so the
        // rename refresh must refuse exactly the same files.
        let new_entry =
            match parser::parse_managed_manifest(&root, &md_path, self.max_skill_size as usize) {
                Ok(entry) => entry,
                Err(_) => {
                    // SKILL.md not readable yet — insert a placeholder so the
                    // directory appears in readdir immediately.
                    use skillfs_core::{ParseStatus, SkillEntry, SkillMetadata};
                    SkillEntry {
                        metadata: SkillMetadata::default(),
                        parameters: vec![],
                        returns: vec![],
                        body: String::new(),
                        parse_status: ParseStatus::Degraded(
                            "renamed, awaiting SKILL.md update".to_string(),
                        ),
                        source_path: md_path,
                        last_modified: std::time::SystemTime::now(),
                    }
                }
            };
        self.insert_renamed_skill(new_entry, new_name)
    }

    fn sync_promoted_skill(&self, old_physical: &Path, new_physical: &Path) {
        if let Some(old_name) = old_physical.file_name().and_then(|name| name.to_str()) {
            if self.store_entry_backs_manifest(old_name, &old_physical.join("SKILL.md")) {
                self.store.write().remove(old_name);
            }
        }
        let Some(new_name) = new_physical.file_name().and_then(|name| name.to_str()) else {
            return;
        };
        let Some(source) = self.source_root_for(new_physical) else {
            return;
        };
        // Non-dot staging names retain their store identity for completion
        // renames, as in discovery. Listings keep those entries private.
        let loadable = if new_physical.parent() == Some(source.as_path()) {
            !new_name.starts_with('.') && skillfs_core::store::has_regular_skill_md(new_physical)
        } else {
            skillfs_core::store::is_loadable_categorized_skill(&source, new_physical)
        };
        if !loadable {
            return;
        }
        let md_path = new_physical.join("SKILL.md");
        match parser::parse_managed_manifest(&source, &md_path, self.max_skill_size as usize) {
            Ok(entry) => {
                self.insert_renamed_skill(entry, new_name);
            }
            Err(error) => {
                warn!(path = %md_path.display(), %error, "rename: promoted skill parse failed");
            }
        }
    }

    fn insert_renamed_skill(
        &self,
        mut new_entry: skillfs_core::SkillEntry,
        new_name: &str,
    ) -> Option<skillfs_core::store::LoadError> {
        // The backing layout can change between rename validation and refresh.
        if self.packages.projected_package(new_name).is_some() {
            return None;
        }
        adopt_directory_name(&mut new_entry, new_name);
        // Rename parsing records the manifest under the write path's
        // physical spelling, which addresses the source through the
        // in-place fd alias. Store identity and ordering must use the
        // canonical source-root spelling the initial scan recorded, or
        // the duplicate-name rule would compare one manifest's alias and
        // real spellings as two different sources.
        new_entry.source_path = self.canonical_source_spelling(&new_entry.source_path);
        let staging_matcher = self.staging_matcher.clone();
        let staging_root = |name: &str| {
            staging_matcher
                .as_ref()
                .is_some_and(|m| m.is_staging_root(name))
        };
        let collision = self
            .store
            .write()
            .upsert_checked_replacing_staging(new_entry, &staging_root);
        if let Some(error) = &collision {
            warn!(
                name = %new_name,
                dropped = %error.path.display(),
                "rename: duplicate skill name — kept the lexicographically smaller source path"
            );
        }
        collision
    }

    /// Whether the store entry keyed by `skill_name` is backed by the
    /// manifest at `manifest_physical`, accounting for the in-place fd alias.
    fn store_entry_backs_manifest(&self, skill_name: &str, manifest_physical: &Path) -> bool {
        let store = self.store.read();
        let Some(entry) = store.get(skill_name) else {
            return false;
        };
        self.canonical_source_spelling(&entry.source_path)
            == self.canonical_source_spelling(manifest_physical)
    }

    /// Whether an inbox manifest at `manifest_physical` is a regular file (not
    /// a symlink or special file), with the `ENAMETOOLONG` dirfd fallback.
    fn inbox_manifest_is_regular(&self, manifest_physical: &Path) -> bool {
        let meta = match std::fs::symlink_metadata(manifest_physical) {
            Err(e) if e.raw_os_error() == Some(libc::ENAMETOOLONG) => {
                self.backing_metadata(manifest_physical)
            }
            result => result,
        };
        meta.is_ok_and(|m| m.file_type().is_file())
    }

    /// Withdraw a live store entry when `unlink` deletes its backing inbox
    /// manifest (`/.skillfs-inbox/<skill>/SKILL.md`).
    fn sync_inbox_manifest_unlink(&self, path_type: &PathType, physical: &Path) {
        let Some(skill_name) = inbox_manifest_skill_name(path_type) else {
            return;
        };
        if self.store_entry_backs_manifest(skill_name, physical) {
            self.store.write().remove(skill_name);
            info!(name = %skill_name, "sync: removed inbox skill (SKILL.md deleted)");
        } else {
            info!(
                name = %skill_name,
                "sync: deleted inbox manifest does not back the store entry — \
                 kept the retained owner"
            );
        }
    }

    /// Synchronize the live store after a file-level rename involving an inbox
    /// manifest (`/.skillfs-inbox/<skill>/SKILL.md`).
    ///
    /// - A rename onto a regular inbox manifest enqueues a bounded
    ///   `SyncEvent::Reparse` for the physical inbox candidate path (matching
    ///   direct writes/creates in `write.rs`).
    /// - A rename of a non-regular file (e.g., symlink) over a backed inbox
    ///   manifest withdraws the stale store entry so the live store agrees
    ///   with a fresh discovery scan.
    /// - A rename away from a backed inbox manifest withdraws the source store
    ///   entry only when `store_entry_backs_manifest()` confirms ownership.
    fn sync_inbox_manifest_rename(
        &self,
        old_type: &PathType,
        old_physical: &Path,
        new_type: &PathType,
        new_physical: &Path,
    ) {
        if let Some(skill_name) = inbox_manifest_skill_name(new_type) {
            if self.inbox_manifest_is_regular(new_physical) {
                self.send_sync(SyncEvent::Reparse {
                    skill_name: skill_name.to_string(),
                    source_path: self.inbox_skill_dir(skill_name).join("SKILL.md"),
                    max_skill_size: self.max_skill_size,
                });
            } else if self.store_entry_backs_manifest(skill_name, new_physical) {
                self.store.write().remove(skill_name);
                info!(
                    name = %skill_name,
                    "sync: non-regular marker replaced the inbox manifest — \
                     withdrew the store entry"
                );
            }
        }
        if let Some(skill_name) = inbox_manifest_skill_name(old_type) {
            if self.canonical_source_spelling(old_physical)
                != self.canonical_source_spelling(new_physical)
                && self.store_entry_backs_manifest(skill_name, old_physical)
            {
                self.store.write().remove(skill_name);
                info!(
                    name = %skill_name,
                    "sync: removed inbox skill (SKILL.md renamed away)"
                );
            }
        }
    }

    /// `EROFS` gate for the always-read-only `skill-discover` virtual
    /// namespace on the namespace-mutation callbacks, mirroring the guard
    /// `write.rs` already applies to `write`/`create`/`setattr` and
    /// `link.rs` to `symlink`/`link`. `resolve_physical_path` maps every
    /// skill-discover FUSE path onto `source/skill-discover/...`, so an
    /// unguarded mkdir/unlink/rmdir/rename would mutate that physical tree
    /// through the read-only virtual view.
    ///
    /// Every rejection leaves a `Rejected`/`EROFS` audit record tagged
    /// `class=skill_discover` — the label the `symlink`/`link` gates in
    /// `link.rs` already emit for the same namespace — so
    /// mkdir/unlink/rmdir/rename probes against the read-only tree are
    /// visible to audit consumers instead of failing silently.
    fn enforce_skill_discover_readonly(
        &self,
        req: &Request,
        path_type: &PathType,
        kind: SkillEventKind,
    ) -> Option<i32> {
        match path_type {
            PathType::SkillMd { skill_name }
            | PathType::SkillDir { skill_name }
            | PathType::Passthrough { skill_name, .. }
                if is_skill_discover_path(skill_name) =>
            {
                self.emit_op_event_with_detail(
                    req,
                    path_type,
                    kind,
                    SkillEventAction::Rejected,
                    Some(libc::EROFS),
                    None,
                    Some("class=skill_discover".to_string()),
                );
                Some(libc::EROFS)
            }
            _ => None,
        }
    }
}

/// Returns the candidate skill name when `path_type` addresses an inbox
/// skill's root `SKILL.md` manifest (`/.skillfs-inbox/<skill>/SKILL.md`).
///
/// Nested files such as `/.skillfs-inbox/<skill>/sub/SKILL.md` and non-manifest
/// files such as `/.skillfs-inbox/<skill>/SKILL.md.tmp` or `.install-complete`
/// return `None`.
fn inbox_manifest_skill_name(path_type: &PathType) -> Option<&str> {
    match path_type {
        PathType::InboxPassthrough {
            skill_name,
            relative_path,
        } if relative_path == Path::new("SKILL.md") => Some(skill_name.as_str()),
        _ => None,
    }
}

/// `(dev, ino)` identity of a physical path, with the long-path fallback.
///
/// rename(2) over hard links to one object is a POSIX no-op: both names
/// survive and the kernel reports success, so the inode-map surgery that
/// a real replacement needs must not run. The kernel's VFS short-circuits
/// same-inode renames before they reach FUSE, but SkillFS assigns
/// per-path FUSE inodes to hard links, so a rename whose two names hold
/// *distinct* FUSE inodes CAN reach this daemon with a single backing
/// object — the caller must recognize it by identity, and the old path is
/// gone after the rename, so the probe runs before it.
fn backing_object_identity(fs: &SkillFs, physical: &Path) -> Option<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;

    let meta = match std::fs::symlink_metadata(physical) {
        Err(e) if e.raw_os_error() == Some(libc::ENAMETOOLONG) => fs.backing_metadata(physical),
        result => result,
    }
    .ok()?;
    Some((meta.dev(), meta.ino()))
}

#[cfg(test)]
mod tests {
    use std::path::Path;
    use std::sync::Arc;

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, ParseStatus, store::SkillStore};

    use super::*;

    fn write_skill(dir: &Path, frontmatter_name: &str) {
        std::fs::create_dir_all(dir).expect("skill dir");
        std::fs::write(
            dir.join("SKILL.md"),
            format!("---\nname: {frontmatter_name}\ndescription: demo\n---\nbody\n"),
        )
        .expect("SKILL.md");
    }

    fn write_sized_skill(dir: &Path, name: &str, total_len: usize) {
        std::fs::create_dir_all(dir).expect("skill dir");
        let mut content = format!("---\nname: {name}\ndescription: sized\n---\n");
        content.push_str(&"a".repeat(total_len.saturating_sub(content.len())));
        std::fs::write(dir.join("SKILL.md"), content).expect("SKILL.md");
    }

    #[test]
    fn rename_refresh_helper_refuses_over_ceiling_manifests() {
        // Pins the refresh helper's own parse ceiling in isolation: whatever
        // triggers update_store_after_skill_rename, the refresh must refuse
        // exactly what the reads and the sync-worker reparses refuse. The
        // full rename chain — rename_impl's store_entry_backs_manifest
        // guard included — is covered by the real-FUSE-mount tests in
        // tests/rename_ceiling_tests.rs; that guard means a manifest the
        // loader refused (no store entry) never reaches this refresh
        // through a real rename.
        let source = tempfile::tempdir().expect("source tempdir");
        write_sized_skill(&source.path().join("big-skill"), "big-skill", 96 * 1024);

        let config = ParseConfig {
            max_skill_size: 64 * 1024,
            ..ParseConfig::default()
        };
        let mut store = SkillStore::new();
        store.load_from_directory(source.path(), &config);
        assert!(
            store.get("big-skill").is_none(),
            "the loader must refuse the over-ceiling manifest up front"
        );

        let shared = Arc::new(RwLock::new(store));
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            shared.clone(),
            false,
        )
        .with_max_skill_size(64 * 1024);

        std::fs::rename(
            source.path().join("big-skill"),
            source.path().join("renamed-skill"),
        )
        .expect("physical rename");
        fs.update_store_after_skill_rename(
            "big-skill",
            "renamed-skill",
            &source.path().join("renamed-skill"),
        );

        let guard = shared.read();
        let entry = guard.get("renamed-skill").expect("renamed store entry");
        assert!(
            !entry.parse_status.is_ok(),
            "an over-ceiling manifest must not be fully parsed into the store, got {:?}",
            entry.parse_status
        );
        assert!(
            entry.body.is_empty(),
            "the over-ceiling body must not be retained"
        );
    }

    #[test]
    fn rename_refresh_helper_keeps_legal_manifests_under_a_raised_ceiling() {
        // The raised-ceiling arm of the helper's parse ceiling: a manifest
        // that is legal under the configured ceiling must survive the
        // refresh fully parsed (the default ceiling degraded a legal skill
        // forever — this refresh is the only store update for a rename).
        // The real-callback arm lives in tests/rename_ceiling_tests.rs.
        let source = tempfile::tempdir().expect("source tempdir");
        write_sized_skill(&source.path().join("big-skill"), "big-skill", 1536 * 1024);

        let config = ParseConfig {
            max_skill_size: 2048 * 1024,
            ..ParseConfig::default()
        };
        let mut store = SkillStore::new();
        store.load_from_directory(source.path(), &config);
        assert!(store.get("big-skill").expect("loaded").parse_status.is_ok());

        let shared = Arc::new(RwLock::new(store));
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            shared.clone(),
            false,
        )
        .with_max_skill_size(2048 * 1024);

        std::fs::rename(
            source.path().join("big-skill"),
            source.path().join("renamed-skill"),
        )
        .expect("physical rename");
        fs.update_store_after_skill_rename(
            "big-skill",
            "renamed-skill",
            &source.path().join("renamed-skill"),
        );

        let guard = shared.read();
        let entry = guard.get("renamed-skill").expect("renamed store entry");
        assert!(
            entry.parse_status.is_ok(),
            "a manifest legal under the raised ceiling must stay fully parsed, got {:?}",
            entry.parse_status
        );
        assert!(entry.body.len() > 1024 * 1024);
    }

    #[test]
    fn skill_dir_rename_to_invalid_name_degrades_entry() {
        let source = tempfile::tempdir().expect("source tempdir");
        write_skill(&source.path().join("good-skill"), "good-skill");
        // The post-rename tree: the same valid frontmatter now sits under
        // a directory whose name violates the grammar.
        write_skill(&source.path().join("foo_bar"), "good-skill");

        let mut store = SkillStore::new();
        store.load_from_directory(source.path(), &ParseConfig::default());
        assert!(
            store
                .get("good-skill")
                .expect("loaded before rename")
                .parse_status
                .is_ok()
        );

        let shared = Arc::new(RwLock::new(store));
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            shared.clone(),
            false,
        );

        fs.update_store_after_skill_rename("good-skill", "foo_bar", &source.path().join("foo_bar"));

        let guard = shared.read();
        assert!(guard.get("good-skill").is_none(), "old store key removed");
        let entry = guard.get("foo_bar").expect("renamed store entry");
        assert_eq!(entry.metadata.name, "foo_bar");
        assert!(
            matches!(&entry.parse_status, ParseStatus::Degraded(msg)
                if msg.contains("foo_bar") && msg.contains("kebab")),
            "rename to a non-conforming directory must degrade the entry, got {:?}",
            entry.parse_status
        );
    }

    #[test]
    fn skill_dir_rename_without_skill_md_keeps_degradation() {
        let source = tempfile::tempdir().expect("source tempdir");
        write_skill(&source.path().join("good-skill"), "good-skill");
        // SKILL.md not yet present under the renamed directory: the
        // placeholder must still adopt the directory identity and carry
        // the directory-name degradation alongside its own reason.
        std::fs::create_dir_all(source.path().join("foo_bar")).expect("renamed dir");

        let mut store = SkillStore::new();
        store.load_from_directory(source.path(), &ParseConfig::default());

        let shared = Arc::new(RwLock::new(store));
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            shared.clone(),
            false,
        );

        fs.update_store_after_skill_rename("good-skill", "foo_bar", &source.path().join("foo_bar"));

        let guard = shared.read();
        let entry = guard.get("foo_bar").expect("placeholder store entry");
        assert_eq!(entry.metadata.name, "foo_bar");
        assert!(
            matches!(&entry.parse_status, ParseStatus::Degraded(msg)
                if msg.contains("awaiting SKILL.md") && msg.contains("foo_bar")),
            "placeholder must merge the directory-name issue, got {:?}",
            entry.parse_status
        );
    }

    #[test]
    fn rename_onto_another_directorys_leaf_keeps_the_discovery_winner() {
        // ee514e2b4 ("surface cross-category name clashes") made same-leaf
        // collisions loud at discovery: the lexicographically smaller source
        // path keeps the key and the loser is reported as a LoadError. The
        // rename store sync inserts with a blind upsert, so renaming a skill
        // onto another directory's leaf name silently steals that key — the
        // shadowed skill vanishes from /skills, sls list/validate, and
        // skill-discover, and the live store diverges from what a remount
        // would re-discover.
        let source = tempfile::tempdir().expect("source tempdir");
        write_skill(&source.path().join("apple/notes"), "notes");
        write_skill(&source.path().join("banana/alpha"), "alpha");

        let mut store = SkillStore::new();
        store.load_from_directory(source.path(), &ParseConfig::default());
        assert_eq!(
            store.get("notes").expect("discovered").source_path,
            source.path().join("apple/notes/SKILL.md")
        );

        let shared = Arc::new(RwLock::new(store));
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            shared.clone(),
            false,
        );

        // The physical rename already happened: alpha's directory (its
        // manifest not yet updated) now sits at banana/notes.
        write_skill(&source.path().join("banana/notes"), "alpha");

        fs.update_store_after_skill_rename("alpha", "notes", &source.path().join("banana/notes"));

        let guard = shared.read();
        assert!(guard.get("alpha").is_none(), "old store key removed");
        assert_eq!(
            guard.get("notes").expect("colliding key").source_path,
            source.path().join("apple/notes/SKILL.md"),
            "the discovery winner must keep the key: a rename onto another \
             directory's leaf name must not silently steal it"
        );
    }

    #[test]
    fn rename_onto_another_directorys_leaf_reports_the_stolen_name() {
        // The mirror direction of the collision rule: the renamed skill's
        // source path is lexicographically smaller, so it takes the key —
        // the same winner a remount would re-discover — but the collision
        // must be reported, never silent.
        let source = tempfile::tempdir().expect("source tempdir");
        write_skill(&source.path().join("zeta/notes"), "notes");
        write_skill(&source.path().join("apple/alpha"), "alpha");

        let mut store = SkillStore::new();
        store.load_from_directory(source.path(), &ParseConfig::default());

        let shared = Arc::new(RwLock::new(store));
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            shared.clone(),
            false,
        );

        write_skill(&source.path().join("apple/notes"), "alpha");

        let report = fs.update_store_after_skill_rename(
            "alpha",
            "notes",
            &source.path().join("apple/notes"),
        );

        let guard = shared.read();
        assert_eq!(
            guard.get("notes").expect("winner").source_path,
            source.path().join("apple/notes/SKILL.md"),
            "the lexicographically smaller renamed skill wins the key"
        );
        let report = report.expect("collision report");
        assert!(
            report.error.contains("duplicate skill name 'notes'"),
            "report must name the duplicate, got: {}",
            report.error
        );
    }

    #[test]
    fn canonical_source_spelling_rewrites_the_in_place_fd_alias() {
        // Store identity and ordering run on `source_path` spellings, and
        // the initial scan records the real source root. The write paths
        // address the source through the in-place fd alias, so the alias
        // must be rewritten back before any store comparison — otherwise
        // one manifest's two spellings look like colliding sources.
        let source = tempfile::tempdir().expect("source tempdir");
        write_skill(&source.path().join("notes"), "notes");
        let shared = Arc::new(RwLock::new(SkillStore::new()));
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            shared,
            true,
        );

        let alias_root = fs.source_alias_root().expect("in-place dirfd alias");
        assert_eq!(
            fs.canonical_source_spelling(&alias_root.join("notes/SKILL.md")),
            source.path().join("notes/SKILL.md"),
            "the fd alias must rewrite to the canonical source spelling"
        );
        // A path outside the alias passes through untouched.
        let outside = source.path().join("elsewhere/SKILL.md");
        assert_eq!(fs.canonical_source_spelling(&outside), outside);
    }

    #[test]
    fn store_entry_backs_manifest_matches_only_the_owning_candidate() {
        // Discovery keeps the lexicographically smaller source path for a
        // same-leaf collision; the removal paths must therefore verify
        // that the manifest they are removing backs the stored entry
        // before dropping the key — in either spelling of the source
        // root (real path for the initial scan, fd alias for write-path
        // I/O in an in-place mount).
        let source = tempfile::tempdir().expect("source tempdir");
        write_skill(&source.path().join("apple/notes"), "notes");
        write_skill(&source.path().join("notes"), "notes");

        let mut store = SkillStore::new();
        store.load_from_directory(source.path(), &ParseConfig::default());
        assert_eq!(
            store.get("notes").expect("owner").source_path,
            source.path().join("apple/notes/SKILL.md"),
            "discovery keeps the lexicographically smaller source path"
        );

        let shared = Arc::new(RwLock::new(store));
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            shared,
            true,
        );
        let alias_root = fs.source_alias_root().expect("in-place dirfd alias");

        // The categorized owner's manifest backs the entry, in both
        // spellings; the losing flat candidate — the one reachable at
        // `/<leaf>` through an in-place mount — does not.
        assert!(
            fs.store_entry_backs_manifest("notes", &source.path().join("apple/notes/SKILL.md"))
        );
        assert!(
            fs.store_entry_backs_manifest("notes", &alias_root.join("apple/notes/SKILL.md")),
            "the fd alias spelling of the owner's manifest must also match"
        );
        assert!(!fs.store_entry_backs_manifest("notes", &source.path().join("notes/SKILL.md")));
        assert!(
            !fs.store_entry_backs_manifest("notes", &alias_root.join("notes/SKILL.md")),
            "the losing candidate's fd-alias spelling must not match"
        );
        assert!(!fs.store_entry_backs_manifest("absent", &source.path().join("x/SKILL.md")));
    }

    fn identity_fixture() -> (tempfile::TempDir, SkillFs) {
        let dir = tempfile::tempdir().expect("tempdir");
        let fs = SkillFs::new(
            dir.path().join("mount"),
            dir.path().to_path_buf(),
            Arc::new(RwLock::new(SkillStore::new())),
            false,
        );
        (dir, fs)
    }

    #[test]
    fn same_backing_object_is_detected_for_hard_links() {
        let (dir, fs) = identity_fixture();
        let a = dir.path().join("a");
        let b = dir.path().join("b");
        std::fs::write(&a, b"x").expect("file a");
        std::fs::hard_link(&a, &b).expect("hard link a b");

        let a_id = backing_object_identity(&fs, &a).expect("identity a");
        let b_id = backing_object_identity(&fs, &b).expect("identity b");
        assert!(a_id == b_id, "two names for one object must be recognized");
    }

    #[test]
    fn distinct_objects_are_not_confused() {
        let (dir, fs) = identity_fixture();
        let a = dir.path().join("a");
        let b = dir.path().join("b");
        let d = dir.path().join("d");
        std::fs::write(&a, b"x").expect("file a");
        std::fs::write(&b, b"y").expect("file b");
        std::fs::create_dir(&d).expect("dir d");

        let a_id = backing_object_identity(&fs, &a).expect("identity a");
        let b_id = backing_object_identity(&fs, &b).expect("identity b");
        let d_id = backing_object_identity(&fs, &d).expect("identity d");
        assert!(a_id != b_id);
        assert!(a_id != d_id);
    }

    #[test]
    fn a_replaced_file_is_not_the_same_object() {
        // The ordinary replacement case: rename over an unrelated file
        // must NOT be treated as a no-op.
        let (dir, fs) = identity_fixture();
        let a = dir.path().join("a");
        let b = dir.path().join("b");
        std::fs::write(&a, b"x").expect("file a");
        std::fs::write(&b, b"y").expect("file b");
        let a_id = backing_object_identity(&fs, &a).expect("identity a");
        let b_id = backing_object_identity(&fs, &b).expect("identity b");
        assert!(a_id != b_id);
    }

    /// Build a directory chain whose leaf files push the absolute path
    /// past `PATH_MAX` while the deepest directory itself stays openable,
    /// the exact shape the rename fallback and (now) the identity probe
    /// must handle via parent-dir fds.
    fn deep_dir_with_overlong_leaves(root: &Path) -> (std::path::PathBuf, String, String) {
        let mut deep = root.to_path_buf();
        loop {
            let next = deep.join("d".repeat(200));
            // Descend as deep as the directory path itself allows; the
            // ~240-char leaves then push the file paths past PATH_MAX.
            if next.as_os_str().len() >= libc::PATH_MAX as usize {
                break;
            }
            std::fs::create_dir(&next).expect("deep mkdir");
            deep = next;
        }
        let leaf_a = "s".repeat(240);
        let leaf_b = "l".repeat(240);
        assert!(
            deep.join(&leaf_a).as_os_str().len() >= libc::PATH_MAX as usize,
            "the leaf's absolute path must exceed PATH_MAX"
        );
        assert!(
            deep.as_os_str().len() < libc::PATH_MAX as usize,
            "the deepest directory must stay openable by absolute path"
        );
        (deep, leaf_a, leaf_b)
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn identity_survives_beyond_path_max() {
        use std::io::Write;
        use std::os::unix::io::AsRawFd;

        let (dir, fs) = identity_fixture();
        let (deep, leaf_a, leaf_b) = deep_dir_with_overlong_leaves(dir.path());

        // Create the file and its hard-link alias through the parent dir
        // fd: the absolute paths cannot be used for that (ENAMETOOLONG).
        let parent = std::fs::File::open(&deep).expect("open deep parent");
        {
            let mut f = crate::sys::openat_leaf(
                &parent,
                std::ffi::OsStr::new(&leaf_a),
                libc::O_CREAT | libc::O_WRONLY | libc::O_TRUNC,
                0o644,
            )
            .expect("create leaf a via dirfd");
            f.write_all(b"shared").expect("write leaf a");
        }
        let ca = crate::sys::cstring_from_os_str(std::ffi::OsStr::new(&leaf_a)).unwrap();
        let cb = crate::sys::cstring_from_os_str(std::ffi::OsStr::new(&leaf_b)).unwrap();
        let rc = unsafe {
            libc::linkat(
                parent.as_raw_fd(),
                ca.as_ptr(),
                parent.as_raw_fd(),
                cb.as_ptr(),
                0,
            )
        };
        assert_eq!(rc, 0, "linkat through the dirfd must succeed");

        // Sanity: the plain absolute paths really are beyond PATH_MAX —
        // this is the condition that used to blind the identity probe.
        assert!(std::fs::symlink_metadata(deep.join(&leaf_a)).is_err());
        assert!(std::fs::symlink_metadata(deep.join(&leaf_b)).is_err());

        // The dirfd fallback recognizes both names as one object.
        let a_id = backing_object_identity(&fs, &deep.join(&leaf_a))
            .expect("identity beyond PATH_MAX for leaf a");
        let b_id = backing_object_identity(&fs, &deep.join(&leaf_b))
            .expect("identity beyond PATH_MAX for leaf b");
        assert_eq!(a_id, b_id, "the alias pair must share one identity");

        // And a distinct deep file is still distinguished.
        let leaf_c = "c".repeat(240);
        {
            let mut f = crate::sys::openat_leaf(
                &parent,
                std::ffi::OsStr::new(&leaf_c),
                libc::O_CREAT | libc::O_WRONLY | libc::O_TRUNC,
                0o644,
            )
            .expect("create leaf c via dirfd");
            f.write_all(b"other").expect("write leaf c");
        }
        let c_id = backing_object_identity(&fs, &deep.join(&leaf_c))
            .expect("identity beyond PATH_MAX for leaf c");
        assert_ne!(a_id, c_id);
    }

    #[test]
    fn inbox_manifest_skill_name_matches_only_root_manifest() {
        assert_eq!(
            inbox_manifest_skill_name(&PathType::InboxPassthrough {
                skill_name: "demo".to_string(),
                relative_path: PathBuf::from("SKILL.md"),
            }),
            Some("demo")
        );
        for non_manifest in [
            PathType::InboxPassthrough {
                skill_name: "demo".to_string(),
                relative_path: PathBuf::from("SKILL.md.tmp"),
            },
            PathType::InboxPassthrough {
                skill_name: "demo".to_string(),
                relative_path: PathBuf::from("sub/SKILL.md"),
            },
            PathType::InboxPassthrough {
                skill_name: "demo".to_string(),
                relative_path: PathBuf::from(".install-complete"),
            },
            PathType::InboxSkillDir {
                skill_name: "demo".to_string(),
            },
            PathType::SkillMd {
                skill_name: "demo".to_string(),
            },
        ] {
            assert_eq!(
                inbox_manifest_skill_name(&non_manifest),
                None,
                "{non_manifest:?} must not match as an inbox root manifest"
            );
        }
    }

    #[test]
    fn sync_inbox_manifest_helpers_handle_atomic_rename_unlink_ownership_and_in_place() {
        for in_place in [false, true] {
            let source = tempfile::tempdir().expect("source tempdir");
            write_skill(&source.path().join("demo"), "demo");
            // A categorized winner (`alpha/dup`) shadows flat `dup`.
            write_skill(&source.path().join("alpha/dup"), "dup");
            write_skill(&source.path().join("dup"), "dup");

            let mut store = SkillStore::new();
            store.load_from_directory(source.path(), &ParseConfig::default());
            assert_eq!(
                store.get("dup").expect("dup loaded").source_path,
                source.path().join("alpha/dup/SKILL.md")
            );

            let shared = Arc::new(RwLock::new(store));
            let mountpoint = if in_place {
                source.path().to_path_buf()
            } else {
                source.path().join("mount")
            };
            let fs = SkillFs::new(
                mountpoint,
                source.path().to_path_buf(),
                shared.clone(),
                in_place,
            );
            let demo_md = fs.inbox_skill_dir("demo").join("SKILL.md");
            let demo_tmp = fs.inbox_skill_dir("demo").join("SKILL.md.tmp");
            let demo_bak = fs.inbox_skill_dir("demo").join("SKILL.md.bak");
            let dup_md = fs.inbox_skill_dir("dup").join("SKILL.md");

            // 1. Atomic replacement onto `demo/SKILL.md` reparses updated metadata
            //    and preserves canonical source_path even in in-place mode.
            std::fs::write(
                &demo_tmp,
                "---\nname: demo\ndescription: updated via helper\n---\nnew body\n",
            )
            .expect("write tmp");
            std::fs::rename(&demo_tmp, &demo_md).expect("rename over SKILL.md");
            fs.sync_inbox_manifest_rename(
                &PathType::InboxPassthrough {
                    skill_name: "demo".into(),
                    relative_path: PathBuf::from("SKILL.md.tmp"),
                },
                &demo_tmp,
                &PathType::InboxPassthrough {
                    skill_name: "demo".into(),
                    relative_path: PathBuf::from("SKILL.md"),
                },
                &demo_md,
            );
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
            while shared
                .read()
                .get("demo")
                .is_none_or(|e| e.metadata.description != "updated via helper")
            {
                assert!(
                    std::time::Instant::now() < deadline,
                    "in_place={in_place}: sync worker did not reparse updated inbox manifest"
                );
                std::thread::sleep(std::time::Duration::from_millis(20));
            }
            assert_eq!(
                shared.read().get("demo").unwrap().source_path,
                source.path().join("demo/SKILL.md"),
                "in_place={in_place}: reparsed entry must keep canonical source spelling"
            );

            // 2. Non-regular marker (symlink) replacing `demo/SKILL.md` withdraws
            //    the backed entry instead of leaving stale data.
            std::fs::write(fs.inbox_skill_dir("demo").join("target.md"), "not regular").unwrap();
            std::os::unix::fs::symlink("target.md", &demo_tmp).unwrap();
            std::fs::rename(&demo_tmp, &demo_md).unwrap();
            fs.sync_inbox_manifest_rename(
                &PathType::InboxPassthrough {
                    skill_name: "demo".into(),
                    relative_path: PathBuf::from("SKILL.md.tmp"),
                },
                &demo_tmp,
                &PathType::InboxPassthrough {
                    skill_name: "demo".into(),
                    relative_path: PathBuf::from("SKILL.md"),
                },
                &demo_md,
            );
            assert!(
                shared.read().get("demo").is_none(),
                "in_place={in_place}: symlink replacing inbox SKILL.md must withdraw store entry"
            );

            // 3. Re-seed `demo`, then rename away -> withdraws backed entry.
            std::fs::remove_file(&demo_md).unwrap();
            write_skill(&source.path().join("demo"), "demo");
            let mut reloaded = SkillStore::new();
            reloaded.load_from_directory(source.path(), &ParseConfig::default());
            *shared.write() = reloaded;
            std::fs::rename(&demo_md, &demo_bak).unwrap();
            fs.sync_inbox_manifest_rename(
                &PathType::InboxPassthrough {
                    skill_name: "demo".into(),
                    relative_path: PathBuf::from("SKILL.md"),
                },
                &demo_md,
                &PathType::InboxPassthrough {
                    skill_name: "demo".into(),
                    relative_path: PathBuf::from("SKILL.md.bak"),
                },
                &demo_bak,
            );
            assert!(
                shared.read().get("demo").is_none(),
                "in_place={in_place}: renaming inbox SKILL.md away must withdraw store entry"
            );

            // 4. Unlinking the losing `dup/SKILL.md` spares categorized `alpha/dup`.
            std::fs::remove_file(&dup_md).unwrap();
            fs.sync_inbox_manifest_unlink(
                &PathType::InboxPassthrough {
                    skill_name: "dup".into(),
                    relative_path: PathBuf::from("SKILL.md"),
                },
                &dup_md,
            );
            assert_eq!(
                shared
                    .read()
                    .get("dup")
                    .expect("categorized owner must survive")
                    .source_path,
                source.path().join("alpha/dup/SKILL.md")
            );
        }
    }
}
