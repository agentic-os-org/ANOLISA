//! Read-only package namespace, shared by lookup, open and directory listing.

use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;

use fuser::{FUSE_ROOT_ID, FileAttr, FileType, Request};
use skillfs_core::plugin::PackageNode;

use super::SkillFs;
use crate::path::PathType;
use crate::security::{SKILL_META_DIR, SkillEventKind};
use crate::{attr::file_attr_from_stat, symlink_policy, sys::errno};

type Entries = Vec<(u64, FileType, String)>;

/// The backing path is always package-relative. A flat projection has
/// a shallower link boundary, so links cannot leave the projected Skill.
#[derive(Clone, Copy)]
pub(super) struct PackagePath<'a> {
    pub(super) id: &'a str,
    pub(super) relative: &'a Path,
    pub(super) link_path: &'a Path,
}

impl SkillFs {
    pub(super) fn package_path<'a>(&'a self, path: &'a str) -> Option<PackagePath<'a>> {
        self.packages.iter().next()?;
        if let Some(rest) = path.strip_prefix("/skills/") {
            let (name, child) = rest.split_once('/').unwrap_or((rest, ""));
            return Some(PackagePath {
                id: self.packages.projected_package(name)?,
                relative: Path::new(&path[1..]),
                link_path: Path::new(child),
            });
        }
        let rest = if path == "/plugins" {
            ""
        } else {
            path.strip_prefix("/plugins/")?
        };
        let (id, relative) = rest.split_once('/').unwrap_or((rest, ""));
        let relative = Path::new(relative);
        Some(PackagePath {
            id,
            relative,
            link_path: relative,
        })
    }

    pub(super) fn projected_inbox_path(&self, path: &str) -> bool {
        path.strip_prefix("/.skillfs-inbox/")
            .and_then(|rest| rest.split('/').next())
            .is_some_and(|name| self.packages.projected_package(name).is_some())
    }

    pub(super) fn package_readonly(&self, ino: u64, name: Option<&OsStr>) -> bool {
        if self.packages.iter().next().is_none() {
            return false;
        }
        let path = match name {
            Some(name) => self.build_fuse_path(ino, name).ok(),
            None => self.inodes.get_path(ino),
        };
        path.is_some_and(|path| {
            self.package_path(&path).is_some() || self.projected_inbox_path(&path)
        })
    }

    // A named operation can create a hidden entry without a successful
    // lookup. Apply the reserved metadata policy before the read-only gate.
    pub(super) fn package_mutation(
        &self,
        req: &Request,
        operation: SkillEventKind,
        entries: &[(u64, &OsStr)],
    ) -> Option<i32> {
        if !entries
            .iter()
            .any(|&(ino, name)| self.package_readonly(ino, Some(name)))
        {
            return None;
        }
        for &(parent, name) in entries {
            if name == SKILL_META_DIR {
                let path = PathType::Passthrough {
                    skill_name: self.inodes.get_path(parent).unwrap_or_default(),
                    relative_path: name.into(),
                };
                if let Some(err) = self.enforce_skill_meta(&path, operation, req, None) {
                    return Some(err);
                }
            }
        }
        Some(libc::EROFS)
    }

    pub(super) fn package_node(&self, path: PackagePath<'_>) -> Result<PackageNode<'_>, i32> {
        if path.id.is_empty() {
            return Ok(PackageNode::Directory);
        }
        let package = self.packages.get(path.id).ok_or(libc::ENOENT)?;
        let node = package.lookup_node(path.relative).map_err(|e| errno(&e))?;
        match node {
            PackageNode::Link(ref target)
                if !symlink_policy::target_stays_in_view(path.link_path, target) =>
            {
                Err(libc::EPERM)
            }
            _ => Ok(node),
        }
    }

    pub(super) fn package_attr(&self, path: PackagePath<'_>) -> Result<FileAttr, i32> {
        let mut attr = match self.package_node(path)? {
            PackageNode::Directory => self.dir_attr(),
            PackageNode::Json(bytes) => self.virtual_file_attr(bytes.len() as u64),
            PackageNode::Resource(file) => file_attr_from_stat(&file.stat),
            PackageNode::Skill(doc) => {
                let size = self
                    .transform_cache
                    .package_size(path, &doc, &self.transform_pipeline)
                    .map_err(|e| errno(&e))?;
                self.virtual_file_attr(size)
            }
            PackageNode::Link(target) => {
                let mut attr = self.virtual_file_attr(target.as_os_str().as_bytes().len() as u64);
                attr.kind = FileType::Symlink;
                attr
            }
        };
        attr.perm &= 0o555;
        Ok(attr)
    }

    pub(super) fn root_entries(&self) -> Entries {
        let mut entries = vec![
            (FUSE_ROOT_ID, FileType::Directory, ".".to_owned()),
            (FUSE_ROOT_ID, FileType::Directory, "..".to_owned()),
            (
                self.skills_dir_ino(),
                FileType::Directory,
                "skills".to_owned(),
            ),
        ];
        if !self.package_only {
            let ino = self
                .inodes
                .allocate("/.skillfs-inbox", FileType::Directory, FUSE_ROOT_ID);
            entries.push((ino, FileType::Directory, ".skillfs-inbox".to_owned()));
        }
        if self.package_path("/plugins").is_some() {
            entries.push((
                self.inodes.readdir_ino("/plugins"),
                FileType::Directory,
                "plugins".to_owned(),
            ));
        }
        entries
    }

    pub(super) fn package_entries(
        &self,
        ino: u64,
        path: &str,
        key: PackagePath<'_>,
        req: &Request,
    ) -> Result<Entries, i32> {
        let parent = self.inodes.get(ino).ok_or(libc::ENOENT)?.parent;
        let mut entries = vec![
            (ino, FileType::Directory, ".".to_owned()),
            (parent, FileType::Directory, "..".to_owned()),
        ];
        let names = if key.id.is_empty() {
            self.packages.iter().map(|(id, _)| id.to_owned()).collect()
        } else {
            self.packages
                .get(key.id)
                .ok_or(libc::ENOENT)?
                .child_names(key.relative)
                .map_err(|e| errno(&e))?
        };
        for name in names {
            if name == SKILL_META_DIR && !self.should_show_skill_meta_in_listing(path, req) {
                continue;
            }
            let child = format!("{path}/{name}");
            let Some(key) = self.package_path(&child) else {
                continue;
            };
            let kind = match self.package_node(key) {
                Ok(PackageNode::Directory) => FileType::Directory,
                Ok(PackageNode::Link(_)) => FileType::Symlink,
                Ok(_) => FileType::RegularFile,
                // Only missing entries and explicit policy denials are hidden.
                Err(libc::ENOENT | libc::EPERM) => continue,
                Err(e) => return Err(e),
            };
            entries.push((self.inodes.readdir_ino(&child), kind, name));
        }
        Ok(entries)
    }
}
