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

    pub(super) fn projected_inbox_name<'a>(&self, path: &'a str) -> Option<&'a str> {
        path.strip_prefix("/.skillfs-inbox/")?
            .split('/')
            .next()
            .filter(|name| self.packages.projected_package(name).is_some())
    }

    fn check_package_identity(&self, id: &str, relative: &Path) -> Result<(), i32> {
        if !id.is_empty() {
            self.packages
                .skill_owner(id, relative)
                .map_err(|_| libc::ENOENT)?;
        }
        Ok(())
    }

    // A projection keeps its slot when the package directory changes. Never
    // let a failed identity check fall through to a same-name legacy source.
    pub(super) fn projection_visible(&self, name: &str) -> bool {
        self.packages.projected_package(name).is_none_or(|id| {
            self.check_package_identity(id, &Path::new("skills").join(name))
                .is_ok()
        })
    }

    pub(super) fn package_errno(
        &self,
        ino: u64,
        name: Option<&OsStr>,
        visible_errno: i32,
    ) -> Option<i32> {
        self.packages.iter().next()?;
        let path = match name {
            Some(name) => self.build_fuse_path(ino, name).ok()?,
            None => self.inodes.get_path(ino)?,
        };
        let visible = if let Some(key) = self.package_path(&path) {
            self.check_package_identity(key.id, key.relative).is_ok()
        } else {
            self.projection_visible(self.projected_inbox_name(&path)?)
        };
        Some(if visible { visible_errno } else { libc::ENOENT })
    }

    // A named operation can create a hidden entry without a successful
    // lookup. Apply the reserved metadata policy before the read-only gate.
    pub(super) fn package_mutation(
        &self,
        req: &Request,
        operation: SkillEventKind,
        entries: &[(u64, &OsStr)],
    ) -> Option<i32> {
        let mut readonly = false;
        for &(ino, name) in entries {
            if let Some(err) = self.package_errno(ino, Some(name), libc::EROFS) {
                if err == libc::ENOENT {
                    return Some(err);
                }
                readonly = true;
            }
        }
        if !readonly {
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
        self.check_package_identity(path.id, path.relative)?;
        let package = self.packages.get(path.id).ok_or(libc::ENOENT)?;
        let node = package.lookup_node(path.relative).map_err(|e| errno(&e))?;
        if let PackageNode::Link(target) = &node {
            if !symlink_policy::target_stays_in_view(path.link_path, target) {
                return Err(libc::EPERM);
            }
            // The kernel resolves ordinary links in the logical package
            // namespace, including links below a relocated Skill directory.
            if let Some(relative) = symlink_policy::resolve_same_skill_relative(
                path.relative.parent().ok_or(libc::ENOENT)?,
                target,
            ) {
                self.check_package_identity(path.id, &relative)?;
            }
        }
        Ok(node)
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
            self.check_package_identity(key.id, key.relative)?;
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

#[cfg(test)]
mod tests {
    use std::fs;
    use std::os::unix::fs::symlink;
    use std::sync::Arc;

    use parking_lot::RwLock;
    use skillfs_core::plugin::{PackageStore, load_package};
    use skillfs_core::store::SkillStore;
    use skillfs_core::transform::TransformPipeline;

    use super::*;

    #[test]
    fn replaced_directory_hides_both_views_and_aliases() -> Result<(), Box<dyn std::error::Error>> {
        let temp = tempfile::tempdir()?;
        let root = temp.path();
        let mut packages = PackageStore::new();
        for id in ["reports", "other"] {
            let dir = root.join(id);
            fs::create_dir_all(dir.join("skills"))?;
            fs::create_dir(dir.join("payload"))?;
            fs::write(
                dir.join("plugin.json"),
                r#"{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json","name":"reports"}"#,
            )?;
            fs::write(
                dir.join("payload/SKILL.md"),
                "---\nname: demo\ndescription: Demo description\n---\n",
            )?;
            symlink("../payload", dir.join("skills/demo"))?;
            symlink("skills/demo/SKILL.md", dir.join("alias"))?;
            symlink("SKILL.md", dir.join("payload/local"))?;
            packages.register(
                load_package(&dir, None).package.ok_or("bad fixture")?,
                Some(id),
            )?;
        }
        let mut store = SkillStore::new();
        store.upsert(packages.project("reports", "demo", &store)?);
        let fs = SkillFs::new_with_pipeline_and_staging(
            root.join("mount"),
            root.join("reports"),
            Arc::new(RwLock::new(store)),
            false,
            TransformPipeline::empty(),
            None,
            Arc::new(packages),
            None,
        );
        let lookup = |path: &str| {
            fs.package_path(path)
                .ok_or(libc::ENOENT)
                .and_then(|key| fs.package_node(key))
                .map(|_| ())
        };
        let paths = [
            "/skills/demo",
            "/skills/demo/local",
            "/plugins/reports/skills/demo/SKILL.md",
            "/plugins/reports/payload",
            "/plugins/reports/alias",
        ];
        let ino = fs
            .inodes
            .allocate("/skills/demo", FileType::Directory, FUSE_ROOT_ID);
        let create = || fs.package_errno(ino, Some(OsStr::new("new")), libc::EROFS);
        for path in paths {
            assert_eq!(lookup(path), Ok(()), "{path}");
        }
        assert_eq!(create(), Some(libc::EROFS));
        assert!(fs.get_skill_discover_content().contains("Demo description"));
        assert!(fs.listed_skill_names(true).iter().any(|n| n == "demo"));

        fs::rename(root.join("reports/payload"), root.join("old"))?;
        fs::create_dir(root.join("reports/payload"))?;
        fs::write(root.join("reports/payload/SKILL.md"), "replacement")?;
        for path in paths {
            assert_eq!(lookup(path), Err(libc::ENOENT), "{path}");
        }
        assert_eq!(create(), Some(libc::ENOENT));
        assert!(!fs.get_skill_discover_content().contains("Demo description"));
        assert!(!fs.listed_skill_names(true).iter().any(|n| n == "demo"));
        assert_eq!(lookup("/plugins/other/skills/demo/SKILL.md"), Ok(()));
        Ok(())
    }
}
