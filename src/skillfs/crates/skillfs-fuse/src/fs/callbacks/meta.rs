//! FUSE metadata callbacks: `lookup`, `getattr`, `access`, `statfs`.

use std::path::Path;
use std::time::Duration;

use fuser::{FUSE_ROOT_ID, FileType, ReplyAttr, ReplyEmpty, ReplyEntry, ReplyStatfs, Request};
use tracing::debug;

use super::super::SkillFs;
use super::super::read_resolution::ReadResolution;
use crate::attr::file_attr_from_metadata;
use crate::path::{PathType, is_skill_discover_path};
use crate::security::{SkillEventKind, lifecycle::is_reserved_lifecycle_name};
use crate::sys::errno;

impl SkillFs {
    // The kernel shares positive entries across callers. A trusted lookup
    // of the reserved root must not make it visible to another process.
    fn hermes_root_attr_ttl(&self, path_type: &PathType, req: &Request) -> Option<Duration> {
        match self.is_trusted_skill_meta_access(path_type, req) {
            Some(false) => None,
            Some(true) => Some(Duration::ZERO),
            None => Some(Duration::from_secs(1)),
        }
    }

    pub(in crate::fs) fn lookup_impl(
        &mut self,
        _req: &Request,
        parent: u64,
        name: &std::ffi::OsStr,
        reply: ReplyEntry,
    ) {
        let Ok(path_str) = self.build_fuse_path(parent, name) else {
            reply.error(libc::ENOENT);
            return;
        };
        debug!(parent, ?name, "lookup");
        if (self.package_only && path_str == "/.skillfs-inbox")
            || self.projected_inbox_name(&path_str).is_some()
        {
            return reply.error(libc::ENOENT);
        }
        if let Some(key) = self.package_path(&path_str) {
            if name == crate::security::SKILL_META_DIR
                && !self.should_show_skill_meta_in_listing(&path_str, _req)
            {
                return reply.error(libc::ENOENT);
            }
            return match self.package_attr(key) {
                Ok(mut attr) => {
                    attr.ino = self.inodes.allocate(&path_str, attr.kind, parent);
                    self.inodes.remember(attr.ino);
                    reply.entry(&Duration::ZERO, &attr, 0);
                }
                Err(e) => reply.error(e),
            };
        }
        let path = Path::new(&path_str);
        let path_type = self.parse_fuse_path(path);

        match path_type {
            PathType::Root => {
                let attr = self.dir_attr();
                self.inodes.remember(FUSE_ROOT_ID);
                reply.entry(&Duration::from_secs(1), &attr, 0);
            }
            PathType::SkillsDir => {
                // In-place mode: root acts as skills dir — return root attrs.
                // Single resolution point for the /skills inode (shared with
                // root readdir and parent lookups): reallocates after a
                // kernel FORGET instead of collapsing the view onto the root
                // inode.
                let ino = self.skills_dir_ino();
                let mut attr = self.dir_attr();
                attr.ino = ino;
                self.inodes.remember(ino);
                reply.entry(&Duration::from_secs(1), &attr, 0);
            }
            PathType::SkillDir { skill_name } => {
                // S3: lifecycle namespaces are hidden from ordinary lookup.
                if is_reserved_lifecycle_name(&skill_name) {
                    reply.error(libc::ENOENT);
                    return;
                }
                // I2: staging roots are installer-private workspaces.
                // They are hidden from /skills readdir but must remain
                // accessible for lookup so installers can write inside
                // them through the FUSE mount. Check the physical dir
                // directly instead of the store.
                if self.is_staging_skill_root(&skill_name) || self.is_pending_install(&skill_name) {
                    let physical = self.source_base().join(&skill_name);
                    if self
                        .backing_metadata(&physical)
                        .is_ok_and(|meta| meta.is_dir())
                    {
                        let ino = self.inodes.allocate(&path_str, FileType::Directory, parent);
                        self.inodes.remember(ino);
                        let mut attr = self.dir_attr();
                        attr.ino = ino;
                        reply.entry(&Duration::from_secs(1), &attr, 0);
                    } else {
                        reply.error(libc::ENOENT);
                    }
                    return;
                }
                // D1.1: ledger-hidden skills surface as ENOENT on direct
                // probes, exactly as if the skill did not exist.
                // I4: post-publish grace bypasses the hidden gate so
                // installers can traverse the skill directory to reach
                // whitelisted files within the grace window.
                // Trusted writers can traverse hidden skill dirs so
                // exact-path `.skill-meta` access works.
                let (_, resolution, live_dir) = self.resolve_skill_open_pinned(&skill_name);
                if matches!(resolution, ReadResolution::Hidden)
                    && !self.is_post_publish_grace_allowed_in(
                        &skill_name,
                        live_dir.as_deref(),
                        None,
                    )
                    && !self.evaluate_trusted_writer(_req).is_allowed()
                {
                    // A direct lookup of a ledger-hidden skill is a real
                    // security denial (best-effort runtime metric).
                    self.metric_policy_denied();
                    reply.error(libc::ENOENT);
                    return;
                }
                let exists = skill_name == "skill-discover" || {
                    let store = self.store.read();
                    store.get(&skill_name).is_some()
                };
                if exists {
                    let ino = self.inodes.allocate(&path_str, FileType::Directory, parent);
                    self.inodes.remember(ino);
                    let mut attr = self.dir_attr();
                    attr.ino = ino;
                    reply.entry(&Duration::from_secs(1), &attr, 0);
                } else {
                    reply.error(libc::ENOENT);
                }
            }
            PathType::SkillMd { skill_name } => {
                // S3: lifecycle namespaces are hidden, including their
                // virtual `SKILL.md`. The boundary holds even if a caller
                // bypasses readdir and probes the path directly.
                if is_reserved_lifecycle_name(&skill_name) {
                    reply.error(libc::ENOENT);
                    return;
                }
                // I2: staging roots serve SKILL.md as a raw physical
                // file, not through the compiler/resolver.
                // Pending installs use the same raw physical path.
                if self.is_staging_skill_root(&skill_name) || self.is_pending_install(&skill_name) {
                    let physical = self.source_base().join(&skill_name).join("SKILL.md");
                    match self.backing_metadata(&physical) {
                        Ok(meta) => {
                            let ino =
                                self.inodes
                                    .allocate(&path_str, FileType::RegularFile, parent);
                            self.inodes.remember(ino);
                            let mut attr = file_attr_from_metadata(&meta);
                            attr.ino = ino;
                            reply.entry(&Duration::from_secs(1), &attr, 0);
                        }
                        Err(e) => reply.error(errno(&e)),
                    }
                    return;
                }
                match self.transformed_skill_attr(&skill_name, None) {
                    Some(mut attr) => {
                        let ino = self
                            .inodes
                            .allocate(&path_str, FileType::RegularFile, parent);
                        self.inodes.remember(ino);
                        attr.ino = ino;
                        reply.entry(&Duration::from_secs(1), &attr, 0);
                    }
                    None => reply.error(libc::ENOENT),
                }
            }
            PathType::Passthrough {
                skill_name,
                relative_path,
            } => {
                // Hermes exposes only the generated SKILL.md under virtual discovery.
                if self.package_only
                    || (self.skill_layout == crate::SkillLayout::Hermes
                        && is_skill_discover_path(&skill_name))
                {
                    return reply.error(libc::ENOENT);
                }
                // S3: lifecycle namespaces are hidden — every descendant
                // of a reserved root is treated as if it does not exist,
                // even if it is physically present in the source tree.
                if is_reserved_lifecycle_name(&skill_name) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let pt = PathType::Passthrough {
                    skill_name: skill_name.clone(),
                    relative_path: relative_path.clone(),
                };
                match self.is_trusted_skill_meta_access(&pt, _req) {
                    Some(false) => {
                        reply.error(libc::ENOENT);
                        return;
                    }
                    Some(true) => {
                        let physical_path =
                            self.skill_physical_dir(&skill_name).join(&relative_path);
                        match self.backing_metadata(&physical_path) {
                            Ok(meta) => {
                                let mut attr = file_attr_from_metadata(&meta);
                                let ino = self.inodes.allocate(&path_str, attr.kind, parent);
                                self.inodes.remember(ino);
                                attr.ino = ino;
                                reply.entry(&Duration::from_secs(1), &attr, 0);
                            }
                            Err(e) => reply.error(errno(&e)),
                        }
                        return;
                    }
                    None => {}
                }
                // I2: staging roots use the physical source dir
                // directly, bypassing the active resolver.
                // Pending installs use the same bypass.
                // D1.1: hidden skills also hide their passthrough
                // descendants. For fallback skills we resolve against
                // the snapshot dir so the kernel sees the snapshot's
                // tree (sizes, types, file presence) — direct lookups
                // of files that exist only in the live source surface
                // as ENOENT, matching the contract that snapshots are
                // the read-side ground truth.
                let Some((read_dir, _)) =
                    self.flat_passthrough_read_dir(&skill_name, Some(&relative_path))
                else {
                    return reply.error(libc::ENOENT);
                };
                let physical_path = read_dir.join(&relative_path);
                // Use symlink_metadata so a passthrough symlink is reported
                // with FileType::Symlink rather than collapsed onto its
                // target. The kernel issues readlink() afterwards if it
                // wants to follow the link.
                match self.backing_metadata(&physical_path) {
                    Ok(meta) => {
                        let mut attr = file_attr_from_metadata(&meta);
                        let ino = self.inodes.allocate(&path_str, attr.kind, parent);
                        self.inodes.remember(ino);
                        attr.ino = ino;
                        reply.entry(&Duration::from_secs(1), &attr, 0);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::InboxDir => {
                // Virtual inbox root. Always present, regardless of
                // active resolver state, so installers can repair
                // hidden / new skills even when `/skills` does not
                // expose them.
                let ino = self.inodes.lookup_by_path(&path_str).unwrap_or_else(|| {
                    self.inodes.allocate(&path_str, FileType::Directory, parent)
                });
                self.inodes.remember(ino);
                let mut attr = self.dir_attr();
                attr.ino = ino;
                reply.entry(&Duration::from_secs(1), &attr, 0);
            }
            PathType::InboxSkillDir { skill_name } => {
                if !Self::is_inbox_skill_name_allowed(&skill_name) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let physical = self.inbox_skill_dir(&skill_name);
                match self.backing_metadata(&physical) {
                    Ok(meta) if meta.is_dir() => {
                        let ino = self.inodes.allocate(&path_str, FileType::Directory, parent);
                        self.inodes.remember(ino);
                        let mut attr = file_attr_from_metadata(&meta);
                        attr.ino = ino;
                        reply.entry(&Duration::from_secs(1), &attr, 0);
                    }
                    Ok(_) => reply.error(libc::ENOTDIR),
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::InboxPassthrough {
                skill_name,
                relative_path,
            } => {
                if !Self::is_inbox_skill_name_allowed(&skill_name) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let ipt = PathType::InboxPassthrough {
                    skill_name: skill_name.clone(),
                    relative_path: relative_path.clone(),
                };
                if self.is_trusted_skill_meta_access(&ipt, _req) == Some(false) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let physical = self.inbox_skill_dir(&skill_name).join(&relative_path);
                match self.backing_metadata(&physical) {
                    Ok(meta) => {
                        let mut attr = file_attr_from_metadata(&meta);
                        let ino = self.inodes.allocate(&path_str, attr.kind, parent);
                        self.inodes.remember(ino);
                        attr.ino = ino;
                        reply.entry(&Duration::from_secs(1), &attr, 0);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::HermesMeta { ref name } => {
                let Some(ttl) = self.hermes_root_attr_ttl(&path_type, _req) else {
                    return reply.error(libc::ENOENT);
                };
                let physical = self.source_base().join(name);
                match self.backing_metadata(&physical) {
                    Ok(meta) => {
                        let mut attr = file_attr_from_metadata(&meta);
                        let ino = self.inodes.allocate(&path_str, attr.kind, parent);
                        self.inodes.remember(ino);
                        attr.ino = ino;
                        reply.entry(&ttl, &attr, 0);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::HermesMetaChild {
                ref name,
                ref relative_path,
            }
            | PathType::CategoryPassthrough {
                ref name,
                ref relative_path,
            } => {
                if self.is_trusted_skill_meta_access(&path_type, _req) == Some(false) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let physical = self.source_base().join(name).join(relative_path);
                match self.backing_metadata(&physical) {
                    Ok(meta) => {
                        let mut attr = file_attr_from_metadata(&meta);
                        let ino = self.inodes.allocate(&path_str, attr.kind, parent);
                        self.inodes.remember(ino);
                        attr.ino = ino;
                        reply.entry(&Duration::from_secs(1), &attr, 0);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::CategoryDir { ref category } => {
                let Some(ttl) = self.hermes_root_attr_ttl(&path_type, _req) else {
                    return reply.error(libc::ENOENT);
                };
                let physical = self.source_base().join(category);
                if self.backing_metadata(&physical).is_ok_and(|m| m.is_dir()) {
                    let ino = self.inodes.allocate(&path_str, FileType::Directory, parent);
                    self.inodes.remember(ino);
                    let mut attr = self.dir_attr();
                    attr.ino = ino;
                    reply.entry(&ttl, &attr, 0);
                } else {
                    reply.error(libc::ENOENT);
                }
            }
            PathType::NestedSkillDir {
                ref category,
                ref skill_name,
            } => {
                // H3: staging and pending install bypass for nested
                // skill lookup.
                let nested_id = Self::hermes_skill_id(category, skill_name);
                if !self.is_staging_skill_root(&nested_id)
                    && !self.is_pending_install(&nested_id)
                    && matches!(
                        self.resolve_hermes_nested_read(category, skill_name),
                        crate::fs::read_resolution::ReadResolution::Hidden
                    )
                    && !self.evaluate_trusted_writer(_req).is_allowed()
                {
                    reply.error(libc::ENOENT);
                    return;
                }
                let physical = self
                    .hermes_nested_skill_read_dir(category, skill_name)
                    .unwrap_or_else(|| self.source_base().join(category).join(skill_name));
                if self.backing_metadata(&physical).is_ok_and(|m| m.is_dir()) {
                    let ino = self.inodes.allocate(&path_str, FileType::Directory, parent);
                    self.inodes.remember(ino);
                    let mut attr = self.dir_attr();
                    attr.ino = ino;
                    reply.entry(&Duration::from_secs(1), &attr, 0);
                } else {
                    reply.error(libc::ENOENT);
                }
            }
            PathType::NestedSkillMd {
                ref category,
                ref skill_name,
            } => {
                let nested_id = Self::hermes_skill_id(category, skill_name);
                // Staging / pending nested SKILL.md is a raw physical file.
                if self.is_staging_skill_root(&nested_id) || self.is_pending_install(&nested_id) {
                    let physical = self
                        .source_base()
                        .join(category)
                        .join(skill_name)
                        .join("SKILL.md");
                    match self.backing_metadata(&physical) {
                        Ok(meta) => {
                            let ino =
                                self.inodes
                                    .allocate(&path_str, FileType::RegularFile, parent);
                            self.inodes.remember(ino);
                            let mut attr = file_attr_from_metadata(&meta);
                            attr.ino = ino;
                            reply.entry(&Duration::from_secs(1), &attr, 0);
                        }
                        Err(e) => reply.error(errno(&e)),
                    }
                    return;
                }
                match self.transformed_skill_attr(skill_name, Some(category)) {
                    Some(mut attr) => {
                        let ino = self
                            .inodes
                            .allocate(&path_str, FileType::RegularFile, parent);
                        self.inodes.remember(ino);
                        attr.ino = ino;
                        reply.entry(&Duration::from_secs(1), &attr, 0);
                    }
                    None => reply.error(libc::ENOENT),
                }
            }
            PathType::NestedPassthrough {
                ref category,
                ref skill_name,
                ref relative_path,
            } => {
                let npt = PathType::NestedPassthrough {
                    category: category.clone(),
                    skill_name: skill_name.clone(),
                    relative_path: relative_path.clone(),
                };
                match self.is_trusted_skill_meta_access(&npt, _req) {
                    Some(false) => {
                        reply.error(libc::ENOENT);
                        return;
                    }
                    Some(true) => {
                        let physical_path = self
                            .hermes_skill_physical_dir(category, skill_name)
                            .join(relative_path);
                        match self.backing_metadata(&physical_path) {
                            Ok(meta) => {
                                let mut attr = file_attr_from_metadata(&meta);
                                let ino = self.inodes.allocate(&path_str, attr.kind, parent);
                                self.inodes.remember(ino);
                                attr.ino = ino;
                                reply.entry(&Duration::from_secs(1), &attr, 0);
                            }
                            Err(e) => reply.error(errno(&e)),
                        }
                        return;
                    }
                    None => {}
                }
                // I4: route through the shared nested read resolver so
                // staging, pending, and post-publish grace paths resolve
                // against the live source exactly like the access()
                // callbacks, instead of the snapshot view.
                let physical = match self.nested_access_read_path(
                    category,
                    skill_name,
                    Some(relative_path.as_path()),
                ) {
                    Some(p) => p,
                    None => {
                        reply.error(libc::ENOENT);
                        return;
                    }
                };
                match self.backing_metadata(&physical) {
                    Ok(meta) => {
                        let mut attr = file_attr_from_metadata(&meta);
                        let ino = self.inodes.allocate(&path_str, attr.kind, parent);
                        self.inodes.remember(ino);
                        attr.ino = ino;
                        reply.entry(&Duration::from_secs(1), &attr, 0);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::Invalid => reply.error(libc::ENOENT),
        }
    }

    pub(in crate::fs) fn getattr_impl(
        &mut self,
        _req: &Request,
        ino: u64,
        fh: Option<u64>,
        reply: ReplyAttr,
    ) {
        debug!(ino, ?fh, "getattr");

        if ino == FUSE_ROOT_ID {
            reply.attr(&Duration::from_secs(1), &self.dir_attr());
            return;
        }

        let path = match self.inodes.get_path(ino) {
            Some(p) => p,
            None => {
                // Open-after-unlink fast path. The path mapping was torn
                // down by `unlink()` but the FUSE handle still references
                // a valid open fd. The kernel's `vfs_fstat` path does NOT
                // set `FUSE_GETATTR_FH`, so the `fh` argument is `None`
                // here even when the caller invoked `fstat` on an open
                // descriptor; we therefore scan handles by ino as well.
                // `file.metadata()` is `fstat(fd)` and works post-unlink,
                // so SKILL.md virtual-size handling is preserved by the
                // path-based branches below for any caller that still has
                // a live path mapping.
                let by_fh = fh.and_then(|h| {
                    self.handles
                        .with_handle(h, |entry| entry.file.as_ref().map(|f| f.metadata()))
                });
                let meta_result = match by_fh {
                    Some(Some(r)) => Some(r),
                    _ => self.handles.with_handle_for_ino(ino, |f| f.metadata()),
                };
                if let Some(meta_result) = meta_result {
                    match meta_result {
                        Ok(meta) => {
                            let mut attr = file_attr_from_metadata(&meta);
                            attr.ino = ino;
                            reply.attr(&Duration::from_secs(1), &attr);
                            return;
                        }
                        Err(e) => {
                            reply.error(errno(&e));
                            return;
                        }
                    }
                }
                reply.error(libc::ENOENT);
                return;
            }
        };

        if let Some(key) = self.package_path(&path) {
            // A vanished document can still have readers that fstat before
            // reading. Keep lookup and new opens tied to the live package.
            let attr = match self.package_attr(key) {
                Err(libc::ENOENT) => self
                    .handles
                    .captured_size(ino, fh)
                    .map(|size| self.virtual_file_attr(size))
                    .ok_or(libc::ENOENT),
                result => result,
            };
            return match attr {
                Ok(mut attr) => {
                    attr.ino = ino;
                    reply.attr(&Duration::ZERO, &attr);
                }
                Err(e) => reply.error(e),
            };
        }
        let path_type = self.parse_fuse_path(Path::new(&path));

        match path_type {
            PathType::Root | PathType::SkillsDir => {
                reply.attr(&Duration::from_secs(1), &self.dir_attr());
            }
            PathType::SkillDir { skill_name } => {
                // I2: staging roots are accessible for getattr so
                // installers can stat the directory during writes.
                // Pending installs use the same bypass.
                if self.is_staging_skill_root(&skill_name) || self.is_pending_install(&skill_name) {
                    let physical = self.source_base().join(&skill_name);
                    if self
                        .backing_metadata(&physical)
                        .is_ok_and(|meta| meta.is_dir())
                    {
                        reply.attr(&Duration::from_secs(1), &self.dir_attr());
                    } else {
                        reply.error(libc::ENOENT);
                    }
                    return;
                }
                let (_, resolution, live_dir) = self.resolve_skill_open_pinned(&skill_name);
                if matches!(resolution, ReadResolution::Hidden)
                    && !self.is_post_publish_grace_allowed_in(
                        &skill_name,
                        live_dir.as_deref(),
                        None,
                    )
                    && !self.evaluate_trusted_writer(_req).is_allowed()
                {
                    reply.error(libc::ENOENT);
                    return;
                }
                reply.attr(&Duration::from_secs(1), &self.dir_attr());
            }
            PathType::SkillMd { skill_name } => {
                // I2: staging roots serve SKILL.md as a raw physical file.
                // Pending installs use the same bypass.
                if self.is_staging_skill_root(&skill_name) || self.is_pending_install(&skill_name) {
                    let physical = self.source_base().join(&skill_name).join("SKILL.md");
                    match self.backing_metadata(&physical) {
                        Ok(meta) => {
                            let mut attr = file_attr_from_metadata(&meta);
                            attr.ino = ino;
                            reply.attr(&Duration::from_secs(1), &attr);
                        }
                        Err(e) => reply.error(errno(&e)),
                    }
                    return;
                }
                match self.transformed_skill_attr(&skill_name, None) {
                    Some(mut attr) => {
                        attr.ino = ino;
                        reply.attr(&Duration::from_secs(1), &attr);
                    }
                    None => reply.error(libc::ENOENT),
                }
            }
            PathType::Passthrough {
                skill_name,
                relative_path,
            } => {
                let pt = PathType::Passthrough {
                    skill_name: skill_name.clone(),
                    relative_path: relative_path.clone(),
                };
                match self.is_trusted_skill_meta_access(&pt, _req) {
                    Some(false) => {
                        reply.error(libc::ENOENT);
                        return;
                    }
                    Some(true) => {
                        let physical_path =
                            self.skill_physical_dir(&skill_name).join(&relative_path);
                        match self.backing_metadata(&physical_path) {
                            Ok(meta) => {
                                let mut attr = file_attr_from_metadata(&meta);
                                attr.ino = ino;
                                reply.attr(&Duration::from_secs(1), &attr);
                            }
                            Err(e) => reply.error(errno(&e)),
                        }
                        return;
                    }
                    None => {}
                }
                // I2: staging roots use the physical source dir
                // directly, bypassing the active resolver.
                // Pending installs use the same bypass.
                // D1.1: hidden / snapshot resolution. Hidden surfaces
                // ENOENT; snapshot redirects attr resolution to the
                // snapshot tree so size/type/mtime match the bytes the
                // kernel will receive on the next read.
                let Some((read_dir, _)) =
                    self.flat_passthrough_read_dir(&skill_name, Some(&relative_path))
                else {
                    return reply.error(libc::ENOENT);
                };
                let physical_path = read_dir.join(&relative_path);
                // symlink_metadata preserves FileType::Symlink for passthrough
                // links; regular file/directory attrs remain unchanged.
                match self.backing_metadata(&physical_path) {
                    Ok(meta) => {
                        // file_attr_from_metadata sets ino=0; the kernel
                        // matches getattr to the inode it cached from
                        // lookup, so we must restore the SkillFS-allocated
                        // inode here to avoid (dev, ino) collisions that
                        // confuse tools like `rm -r` ("Circular directory
                        // structure" warnings).
                        let mut attr = file_attr_from_metadata(&meta);
                        attr.ino = ino;
                        reply.attr(&Duration::from_secs(1), &attr);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::InboxDir => {
                reply.attr(&Duration::from_secs(1), &self.dir_attr());
            }
            PathType::InboxSkillDir { skill_name } => {
                if !Self::is_inbox_skill_name_allowed(&skill_name) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let physical = self.inbox_skill_dir(&skill_name);
                match self.backing_metadata(&physical) {
                    Ok(meta) => {
                        let mut attr = file_attr_from_metadata(&meta);
                        attr.ino = ino;
                        reply.attr(&Duration::from_secs(1), &attr);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::InboxPassthrough {
                skill_name,
                relative_path,
            } => {
                if !Self::is_inbox_skill_name_allowed(&skill_name) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let ipt = PathType::InboxPassthrough {
                    skill_name: skill_name.clone(),
                    relative_path: relative_path.clone(),
                };
                if self.is_trusted_skill_meta_access(&ipt, _req) == Some(false) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let physical = self.inbox_skill_dir(&skill_name).join(&relative_path);
                match self.backing_metadata(&physical) {
                    Ok(meta) => {
                        let mut attr = file_attr_from_metadata(&meta);
                        attr.ino = ino;
                        reply.attr(&Duration::from_secs(1), &attr);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::HermesMeta { ref name } | PathType::CategoryDir { category: ref name } => {
                let Some(ttl) = self.hermes_root_attr_ttl(&path_type, _req) else {
                    return reply.error(libc::ENOENT);
                };
                let physical = self.source_base().join(name);
                match self.backing_metadata(&physical) {
                    Ok(meta) => {
                        let mut attr = file_attr_from_metadata(&meta);
                        attr.ino = ino;
                        reply.attr(&ttl, &attr);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::HermesMetaChild {
                ref name,
                ref relative_path,
            }
            | PathType::CategoryPassthrough {
                ref name,
                ref relative_path,
            } => {
                if self.is_trusted_skill_meta_access(&path_type, _req) == Some(false) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let physical = self.source_base().join(name).join(relative_path);
                match self.backing_metadata(&physical) {
                    Ok(meta) => {
                        let mut attr = file_attr_from_metadata(&meta);
                        attr.ino = ino;
                        reply.attr(&Duration::from_secs(1), &attr);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::NestedSkillDir {
                ref category,
                ref skill_name,
            } => {
                let nid = Self::hermes_skill_id(category, skill_name);
                if !self.is_staging_skill_root(&nid)
                    && !self.is_pending_install(&nid)
                    && matches!(
                        self.resolve_hermes_nested_read(category, skill_name),
                        crate::fs::read_resolution::ReadResolution::Hidden
                    )
                {
                    reply.error(libc::ENOENT);
                    return;
                }
                let physical = self
                    .hermes_nested_skill_read_dir(category, skill_name)
                    .unwrap_or_else(|| self.source_base().join(category).join(skill_name));
                match self.backing_metadata(&physical) {
                    Ok(meta) => {
                        let mut attr = file_attr_from_metadata(&meta);
                        attr.ino = ino;
                        reply.attr(&Duration::from_secs(1), &attr);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::NestedSkillMd {
                ref category,
                ref skill_name,
            } => {
                let nid = Self::hermes_skill_id(category, skill_name);
                // Staging / pending nested SKILL.md is a raw physical file.
                if self.is_staging_skill_root(&nid) || self.is_pending_install(&nid) {
                    let physical = self
                        .source_base()
                        .join(category)
                        .join(skill_name)
                        .join("SKILL.md");
                    match self.backing_metadata(&physical) {
                        Ok(meta) => {
                            let mut attr = file_attr_from_metadata(&meta);
                            attr.ino = ino;
                            reply.attr(&Duration::from_secs(1), &attr);
                        }
                        Err(e) => reply.error(errno(&e)),
                    }
                    return;
                }
                match self.transformed_skill_attr(skill_name, Some(category)) {
                    Some(mut attr) => {
                        attr.ino = ino;
                        reply.attr(&Duration::from_secs(1), &attr);
                    }
                    None => reply.error(libc::ENOENT),
                }
            }
            PathType::NestedPassthrough {
                ref category,
                ref skill_name,
                ref relative_path,
            } => {
                let npt = PathType::NestedPassthrough {
                    category: category.clone(),
                    skill_name: skill_name.clone(),
                    relative_path: relative_path.clone(),
                };
                match self.is_trusted_skill_meta_access(&npt, _req) {
                    Some(false) => {
                        reply.error(libc::ENOENT);
                        return;
                    }
                    Some(true) => {
                        let physical_path = self
                            .hermes_skill_physical_dir(category, skill_name)
                            .join(relative_path);
                        match self.backing_metadata(&physical_path) {
                            Ok(meta) => {
                                let mut attr = file_attr_from_metadata(&meta);
                                attr.ino = ino;
                                reply.attr(&Duration::from_secs(1), &attr);
                            }
                            Err(e) => reply.error(errno(&e)),
                        }
                        return;
                    }
                    None => {}
                }
                // I4: route through the shared nested read resolver so
                // staging, pending, and post-publish grace paths resolve
                // against the live source exactly like the access()
                // callbacks, instead of the snapshot view.
                let physical = match self.nested_access_read_path(
                    category,
                    skill_name,
                    Some(relative_path.as_path()),
                ) {
                    Some(p) => p,
                    None => {
                        reply.error(libc::ENOENT);
                        return;
                    }
                };
                match self.backing_metadata(&physical) {
                    Ok(meta) => {
                        let mut attr = file_attr_from_metadata(&meta);
                        attr.ino = ino;
                        reply.attr(&Duration::from_secs(1), &attr);
                    }
                    Err(e) => reply.error(errno(&e)),
                }
            }
            PathType::Invalid => reply.error(libc::ENOENT),
        }
    }

    pub(in crate::fs) fn statfs_impl(&mut self, _req: &Request, _ino: u64, reply: ReplyStatfs) {
        let source = self.source_base();
        // Build the syscall path from the raw OS bytes: a lossy UTF-8
        // conversion would make `statvfs` address a different (usually
        // nonexistent) path whenever the source root contains a byte that is
        // not valid UTF-8.
        let c_path = match crate::sys::cstring_from_os_str(source.as_os_str()) {
            Ok(p) => p,
            Err(_) => return reply.error(libc::EINVAL),
        };

        let mut stat: libc::statvfs = unsafe { std::mem::zeroed() };
        let ret = unsafe { libc::statvfs(c_path.as_ptr(), &mut stat) };

        if ret != 0 {
            let e = std::io::Error::last_os_error();
            return reply.error(errno(&e));
        }

        reply.statfs(
            stat.f_blocks,
            stat.f_bfree,
            stat.f_bavail,
            stat.f_files,
            stat.f_ffree,
            stat.f_bsize as u32,
            stat.f_namemax as u32,
            stat.f_frsize as u32,
        );
    }

    fn check_activated_access_result(
        &self,
        read_path: &Path,
        write_path: &Path,
        mask: i32,
        req: &Request,
    ) -> i32 {
        if mask == libc::F_OK {
            return self.check_physical_access_result(read_path, mask, req);
        }

        let read_mask = mask & (libc::R_OK | libc::X_OK);
        if read_mask != 0 {
            let result = self.check_physical_access_result(read_path, read_mask, req);
            if result != 0 {
                return result;
            }
        }

        if (mask & libc::W_OK) != 0 {
            return self.check_physical_access_result(write_path, libc::W_OK, req);
        }

        0
    }

    /// Physical directory a **read** of `skill_name` must be served from:
    /// staging/pending candidates and post-publish grace paths read the
    /// live source; every other path follows the D1.1 resolver (live
    /// source, trusted snapshot, or hidden). Shared by `access`,
    /// `readlink`, and the xattr read callbacks (`getxattr`/`listxattr`)
    /// so all of them agree on what a read observes.
    pub(in crate::fs) fn flat_access_read_path(
        &self,
        skill_name: &str,
        relative_path: Option<&Path>,
    ) -> Option<std::path::PathBuf> {
        let (dir, _) = self.flat_passthrough_read_dir(skill_name, relative_path)?;
        Some(match relative_path {
            Some(relative) => dir.join(relative),
            None => dir,
        })
    }

    /// Hermes counterpart of [`Self::flat_access_read_path`]: staging,
    /// pending, and grace paths read the live nested skill directory,
    /// everything else follows the D1.1 resolver.
    pub(in crate::fs) fn nested_access_read_path(
        &self,
        category: &str,
        skill_name: &str,
        relative_path: Option<&Path>,
    ) -> Option<std::path::PathBuf> {
        let nested_id = Self::hermes_skill_id(category, skill_name);
        let live_dir = self.source_base().join(category).join(skill_name);
        if self.is_staging_skill_root(&nested_id)
            || self.is_pending_install(&nested_id)
            || relative_path.is_some_and(|relative| {
                self.is_post_publish_grace_allowed(&nested_id, Some(relative))
            })
        {
            return Some(match relative_path {
                Some(relative) => live_dir.join(relative),
                None => live_dir,
            });
        }

        self.hermes_nested_skill_read_dir(category, skill_name)
            .map(|dir| match relative_path {
                Some(relative) => dir.join(relative),
                None => dir,
            })
    }

    pub(in crate::fs) fn access_impl(
        &mut self,
        req: &Request,
        ino: u64,
        mask: i32,
        reply: ReplyEmpty,
    ) {
        let valid_bits = libc::F_OK | libc::R_OK | libc::W_OK | libc::X_OK;
        if mask & !valid_bits != 0 {
            return reply.error(libc::EINVAL);
        }

        let path = match self.inodes.get_path(ino) {
            Some(p) => p,
            None => return reply.error(libc::ENOENT),
        };

        if let Some(key) = self.package_path(&path) {
            return match self.package_attr(key) {
                Err(e) => reply.error(e),
                Ok(_) if mask & libc::W_OK != 0 => reply.error(libc::EROFS),
                Ok(attr) if mask & libc::X_OK != 0 && attr.perm & 0o111 == 0 => {
                    reply.error(libc::EACCES)
                }
                Ok(_) => reply.ok(),
            };
        }
        let path_type = self.parse_fuse_path(Path::new(&path));

        match path_type {
            PathType::Root | PathType::SkillsDir | PathType::InboxDir => {
                if (mask & libc::W_OK) != 0 {
                    reply.error(libc::EACCES);
                } else {
                    reply.ok();
                }
            }
            PathType::SkillDir { skill_name } => {
                if !self.is_staging_skill_root(&skill_name) && !self.is_pending_install(&skill_name)
                {
                    let (_, resolution, live_dir) = self.resolve_skill_open_pinned(&skill_name);
                    if matches!(resolution, ReadResolution::Hidden)
                        && !self.is_post_publish_grace_allowed_in(
                            &skill_name,
                            live_dir.as_deref(),
                            None,
                        )
                        && !self.evaluate_trusted_writer(req).is_allowed()
                    {
                        return reply.error(libc::ENOENT);
                    }
                }
                // All visible skill directories: virtual semantics
                // F_OK/R_OK/X_OK succeed, W_OK denied
                if (mask & libc::W_OK) != 0 {
                    reply.error(libc::EACCES);
                } else {
                    reply.ok();
                }
            }
            PathType::InboxSkillDir { ref skill_name } => {
                if !Self::is_inbox_skill_name_allowed(skill_name) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let dir_path = self.inbox_skill_dir(skill_name);
                let result = self.check_physical_access_result(&dir_path, mask, req);
                if result == 0 {
                    reply.ok();
                } else {
                    reply.error(result);
                }
            }
            PathType::InboxPassthrough {
                ref skill_name,
                ref relative_path,
            } => {
                if !Self::is_inbox_skill_name_allowed(skill_name) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let ipt = PathType::InboxPassthrough {
                    skill_name: skill_name.clone(),
                    relative_path: relative_path.clone(),
                };
                match self.is_trusted_skill_meta_access(&ipt, req) {
                    Some(false) => {
                        reply.error(libc::ENOENT);
                        return;
                    }
                    Some(true) => {
                        let file_path = self.inbox_skill_dir(skill_name).join(relative_path);
                        let result = self.check_physical_access_result(&file_path, mask, req);
                        if result == 0 {
                            reply.ok();
                        } else {
                            reply.error(result);
                        }
                        return;
                    }
                    None => {}
                }
                if (mask & libc::W_OK) != 0 {
                    if let Some(errno) = self.enforce_skill_meta(
                        &ipt,
                        SkillEventKind::Metadata,
                        req,
                        Some(format!("access mask=0x{:x}", mask)),
                    ) {
                        reply.error(errno);
                        return;
                    }
                }
                let file_path = self.inbox_skill_dir(skill_name).join(relative_path);
                let result = self.check_physical_access_result(&file_path, mask, req);
                if result == 0 {
                    reply.ok();
                } else {
                    reply.error(result);
                }
            }
            PathType::SkillMd { ref skill_name } => {
                if is_skill_discover_path(skill_name) {
                    if (mask & (libc::W_OK | libc::X_OK)) != 0 {
                        reply.error(libc::EACCES);
                    } else {
                        reply.ok();
                    }
                } else {
                    let live_path = self.skill_physical_dir(skill_name).join("SKILL.md");
                    let read_path =
                        match self.flat_access_read_path(skill_name, Some(Path::new("SKILL.md"))) {
                            Some(path) => path,
                            None => return reply.error(libc::ENOENT),
                        };
                    let result =
                        self.check_activated_access_result(&read_path, &live_path, mask, req);
                    if result == 0 {
                        reply.ok();
                    } else {
                        reply.error(result);
                    }
                }
            }
            PathType::Passthrough {
                ref skill_name,
                ref relative_path,
            } => {
                if is_skill_discover_path(skill_name) {
                    if (mask & (libc::W_OK | libc::X_OK)) != 0 {
                        reply.error(libc::EACCES);
                    } else {
                        reply.ok();
                    }
                } else {
                    let pt = PathType::Passthrough {
                        skill_name: skill_name.clone(),
                        relative_path: relative_path.clone(),
                    };
                    match self.is_trusted_skill_meta_access(&pt, req) {
                        Some(false) => {
                            reply.error(libc::ENOENT);
                            return;
                        }
                        Some(true) => {
                            let file_path = self.skill_physical_dir(skill_name).join(relative_path);
                            let result = self.check_physical_access_result(&file_path, mask, req);
                            if result == 0 {
                                reply.ok();
                            } else {
                                reply.error(result);
                            }
                            return;
                        }
                        None => {}
                    }
                    // S1: deny W_OK on `.skill-meta/**`. R_OK/X_OK/F_OK
                    // still defer to the underlying physical permissions.
                    if (mask & libc::W_OK) != 0 {
                        if let Some(errno) = self.enforce_skill_meta(
                            &pt,
                            SkillEventKind::Metadata,
                            req,
                            Some(format!("access mask=0x{:x}", mask)),
                        ) {
                            reply.error(errno);
                            return;
                        }
                    }
                    let live_path = self.skill_physical_dir(skill_name).join(relative_path);
                    let read_path = match self
                        .flat_access_read_path(skill_name, Some(relative_path.as_path()))
                    {
                        Some(path) => path,
                        None => return reply.error(libc::ENOENT),
                    };
                    let result =
                        self.check_activated_access_result(&read_path, &live_path, mask, req);
                    if result == 0 {
                        reply.ok();
                    } else {
                        reply.error(result);
                    }
                }
            }
            PathType::HermesMeta { .. }
            | PathType::HermesMetaChild { .. }
            | PathType::CategoryPassthrough { .. }
            | PathType::CategoryDir { .. } => {
                if self.is_trusted_skill_meta_access(&path_type, req) == Some(false) {
                    reply.error(libc::ENOENT);
                    return;
                }
                let physical = match self.resolve_physical_path(&path) {
                    Some(p) => p,
                    None => return reply.error(libc::ENOENT),
                };
                let result = self.check_physical_access_result(&physical, mask, req);
                if result == 0 {
                    reply.ok();
                } else {
                    reply.error(result);
                }
            }
            PathType::NestedSkillDir {
                ref category,
                ref skill_name,
            } => {
                let live_path = self.source_base().join(category).join(skill_name);
                let read_path = match self.nested_access_read_path(category, skill_name, None) {
                    Some(path) => path,
                    None => return reply.error(libc::ENOENT),
                };
                let result = self.check_activated_access_result(&read_path, &live_path, mask, req);
                if result == 0 {
                    reply.ok();
                } else {
                    reply.error(result);
                }
            }
            PathType::NestedSkillMd {
                ref category,
                ref skill_name,
            } => {
                let relative_path = Path::new("SKILL.md");
                let live_path = self
                    .source_base()
                    .join(category)
                    .join(skill_name)
                    .join(relative_path);
                let read_path =
                    match self.nested_access_read_path(category, skill_name, Some(relative_path)) {
                        Some(path) => path,
                        None => return reply.error(libc::ENOENT),
                    };
                let result = self.check_activated_access_result(&read_path, &live_path, mask, req);
                if result == 0 {
                    reply.ok();
                } else {
                    reply.error(result);
                }
            }
            PathType::NestedPassthrough {
                ref category,
                ref skill_name,
                ref relative_path,
            } => {
                let npt = PathType::NestedPassthrough {
                    category: category.clone(),
                    skill_name: skill_name.clone(),
                    relative_path: relative_path.clone(),
                };
                match self.is_trusted_skill_meta_access(&npt, req) {
                    Some(false) => {
                        reply.error(libc::ENOENT);
                        return;
                    }
                    Some(true) => {
                        let file_path = self
                            .hermes_skill_physical_dir(category, skill_name)
                            .join(relative_path);
                        let result = self.check_physical_access_result(&file_path, mask, req);
                        if result == 0 {
                            reply.ok();
                        } else {
                            reply.error(result);
                        }
                        return;
                    }
                    None => {}
                }
                if (mask & libc::W_OK) != 0 {
                    if let Some(errno) = self.enforce_skill_meta(
                        &npt,
                        SkillEventKind::Metadata,
                        req,
                        Some(format!("access mask=0x{:x}", mask)),
                    ) {
                        reply.error(errno);
                        return;
                    }
                }
                let live_path = self
                    .source_base()
                    .join(category)
                    .join(skill_name)
                    .join(relative_path);
                let read_path = match self.nested_access_read_path(
                    category,
                    skill_name,
                    Some(relative_path.as_path()),
                ) {
                    Some(path) => path,
                    None => return reply.error(libc::ENOENT),
                };
                let result = self.check_activated_access_result(&read_path, &live_path, mask, req);
                if result == 0 {
                    reply.ok();
                } else {
                    reply.error(result);
                }
            }
            PathType::Invalid => {
                reply.error(libc::ENOENT);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, store::SkillStore};

    use super::*;
    use crate::security::{
        PostPublishGraceController, PostPublishSessionKind, PostPublishWritePattern, StagingConfig,
        StagingMatcher, StagingPattern,
    };

    #[test]
    fn flat_access_separates_categorized_grace_from_staging_candidates() {
        let source = tempfile::tempdir().expect("source tempdir");
        let skill_dir = source.path().join("catalog/demo");
        std::fs::create_dir_all(skill_dir.join(".clawhub")).expect("categorized skill directories");
        std::fs::write(
            skill_dir.join("SKILL.md"),
            "---\nname: demo\ndescription: categorized\n---\nbody\n",
        )
        .expect("categorized SKILL.md");

        let mut store = SkillStore::new();
        store.load_from_directory(source.path(), &ParseConfig::default());
        let grace = PostPublishGraceController::new(
            Duration::from_secs(5),
            vec![PostPublishWritePattern::PrefixRecursive(
                ".clawhub".to_string(),
            )],
        );
        grace.start_session("demo", PostPublishSessionKind::StagingRename);
        let staging = Arc::new(StagingMatcher::new(StagingConfig {
            patterns: vec![StagingPattern::Exact(".staging-demo".to_string())],
            ..StagingConfig::default()
        }));
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            Arc::new(RwLock::new(store)),
            false,
        )
        .with_post_publish_controller(grace.clone())
        .with_staging_matcher(staging);

        assert_eq!(
            fs.flat_access_read_path("demo", Some(Path::new(".clawhub/origin.json"))),
            Some(skill_dir.join(".clawhub/origin.json"))
        );
        assert_eq!(
            fs.flat_access_read_path(".staging-demo", Some(Path::new("SKILL.md"))),
            Some(source.path().join(".staging-demo/SKILL.md"))
        );

        grace.shutdown();
    }
}
