//! Read-only package access anchored to the root accepted by the loader.

use std::fs::{File, Metadata};
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Component, Path, PathBuf};
use std::sync::Arc;

use super::containment::{Kind, OpenError, Opened, ReadError};
use super::{LoadedPackage, is_package_root_entry_visible};

/// A logical package entry after applying component discovery and root filters.
pub enum PackageNode<'a> {
    /// A directory, including the virtual list of accepted Skills.
    Directory,
    /// Original JSON pinned at validation time.
    Json(&'a [u8]),
    /// A discovered document for the mount's read-time transform pipeline.
    Skill(PackageDocument<'a>),
    /// A regular resource with its no-follow metadata.
    Resource(PackageResource<'a>),
    /// Raw target for resolution in the mounted namespace.
    Link(PathBuf),
}

fn absent() -> io::Error {
    io::Error::from_raw_os_error(libc::ENOENT)
}

fn single_link(count: impl Into<u64>) -> io::Result<()> {
    if count.into() > 1 {
        return Err(io::Error::from_raw_os_error(libc::EPERM));
    }
    Ok(())
}

/// Resource lookup does not require read permission on the file.
pub struct PackageResource<'a> {
    /// Metadata from the verified parent directory.
    pub stat: libc::stat,
    package: &'a LoadedPackage,
    relative: PathBuf,
}

impl PackageResource<'_> {
    /// Recheck the opened file because the name can change after lookup.
    pub fn open(self) -> io::Result<File> {
        let entry = self
            .package
            .descriptor
            .direct(&self.relative, Kind::RegularFile)?;
        self.package.check_opened(&entry).map_err(|_| absent())?;
        single_link(entry.file.metadata()?.nlink())?;
        entry.file.try_clone()
    }
}

/// A discovered Skill whose document can change after discovery.
pub struct PackageDocument<'a> {
    package: &'a LoadedPackage,
    relative: PathBuf,
}

impl PackageDocument<'_> {
    fn open(&self) -> io::Result<(Arc<Opened>, Metadata)> {
        let root = &self.package.descriptor;
        // A document link may leave its Skill. Check both its parent and
        // the actual target anchored to the same opened directory.
        let parent = root.direct(self.relative.parent().ok_or_else(absent)?, Kind::Directory)?;
        self.package.check_opened(&parent).map_err(|_| absent())?;
        let entry = root
            .open_below(&parent, Path::new("SKILL.md"), Kind::RegularFile)
            .map_err(OpenError::into_io)?;
        if entry.path != self.package.root.join(&self.relative) {
            self.package.check_opened(&entry).map_err(|_| absent())?;
        }
        let metadata = entry.file.metadata()?;
        single_link(metadata.nlink())?;
        Ok((entry, metadata))
    }

    /// Inspect the current target of a validated document link.
    pub fn metadata(&self) -> io::Result<Metadata> {
        self.open().map(|(_, metadata)| metadata)
    }

    /// Read bounded UTF-8 and the metadata of the same opened file.
    pub fn read(&self) -> io::Result<(String, Metadata)> {
        let (entry, _) = self.open()?;
        let (bytes, metadata) = entry
            .read_regular(&self.package.descriptor)
            .map_err(|error| match error {
                ReadError::TooLarge => io::Error::from_raw_os_error(libc::EFBIG),
                ReadError::Io(e) => e,
            })?;
        let raw =
            String::from_utf8(bytes).map_err(|_| io::Error::from_raw_os_error(libc::EILSEQ))?;
        Ok((raw, metadata))
    }
}

impl LoadedPackage {
    /// Reject regular files with additional names anywhere on the host.
    /// Walk real directories only, including hidden payloads and extensions.
    pub fn check_single_links(&self) -> io::Result<()> {
        let root = &self.descriptor;
        let mut pending = vec![PathBuf::new()];
        while let Some(path) = pending.pop() {
            let dir = root.direct(&path, Kind::Directory)?;
            for name in dir.names(root)? {
                let stat = dir.stat_child(Path::new(&name))?;
                match stat.st_mode & libc::S_IFMT {
                    libc::S_IFDIR => pending.push(path.join(name)),
                    libc::S_IFREG if stat.st_nlink > 1 => {
                        return Err(io::Error::other(format!(
                            "hard-linked package file {:?}",
                            path.join(name)
                        )));
                    }
                    _ => {}
                }
            }
        }
        Ok(())
    }

    // A fixed Skill directory may be linked into a hidden payload. Resolve
    // descendants from its accepted physical directory, keeping all other
    // symlinks visible to the client as links.
    pub(super) fn physical(&self, path: &Path) -> io::Result<PathBuf> {
        if path
            .components()
            .any(|part| !matches!(part, Component::Normal(_)))
        {
            return Err(absent());
        }
        if let Ok(rest) = path.strip_prefix("skills") {
            if !self.has_skills_dir {
                return Err(absent());
            }
            let mut parts = rest.components();
            if let Some(name) = parts.next() {
                let skill = self.skill(name.as_os_str()).ok_or_else(absent)?;
                return Ok(skill
                    .directory
                    .strip_prefix(&self.root)
                    .map_err(|_| absent())?
                    .join(parts.as_path()));
            }
        } else if let Some(top) = path.components().next() {
            let name = top.as_os_str().to_str().ok_or_else(absent)?;
            if !is_package_root_entry_visible(self, name, path.components().count() > 1) {
                return Err(absent());
            }
        }
        Ok(path.to_path_buf())
    }

    /// Classify a package-relative entry without reading file contents.
    pub fn lookup_node(&self, path: &Path) -> io::Result<PackageNode<'_>> {
        let root = &self.descriptor;
        let relative = self.physical(path)?;
        if path.as_os_str().is_empty() || path == Path::new("skills") {
            return Ok(PackageNode::Directory);
        }
        let json = match path.to_str() {
            Some("plugin.json") => Some(self.manifest_bytes()),
            Some("mcp.json") => self.mcp_bytes(),
            _ => None,
        };
        if let Some(bytes) = json {
            return Ok(PackageNode::Json(bytes));
        }
        if path.starts_with("skills")
            && path.components().count() == 3
            && path.ends_with("SKILL.md")
        {
            return Ok(PackageNode::Skill(PackageDocument {
                package: self,
                relative,
            }));
        }
        let parent = root.direct(relative.parent().ok_or_else(absent)?, Kind::Directory)?;
        let name = Path::new(relative.file_name().ok_or_else(absent)?);
        let stat = parent.stat_child(name)?;
        parent.check_path(&self.root)?;
        let kind = stat.st_mode & libc::S_IFMT;
        if path.components().count() == 1 {
            let directory = kind == libc::S_IFDIR
                || (kind == libc::S_IFLNK && root.open_entry(&relative, Kind::Directory).is_ok());
            if !is_package_root_entry_visible(self, name.to_str().ok_or_else(absent)?, directory) {
                return Err(absent());
            }
        }
        match kind {
            libc::S_IFDIR => Ok(PackageNode::Directory),
            libc::S_IFLNK => {
                let target = parent.read_link(name)?;
                parent.check_path(&self.root)?;
                Ok(PackageNode::Link(target))
            }
            libc::S_IFREG => {
                single_link(stat.st_nlink)?;
                Ok(PackageNode::Resource(PackageResource {
                    stat,
                    package: self,
                    relative,
                }))
            }
            _ => Err(absent()),
        }
    }

    /// Candidate children for listing. Resolve each through [Self::lookup_node]
    /// before returning it to a client.
    pub fn child_names(&self, path: &Path) -> io::Result<Vec<String>> {
        let relative = self.physical(path)?;
        if path == Path::new("skills") {
            return Ok(self.skills.iter().map(|s| s.name.clone()).collect());
        }
        let dir = self.descriptor.direct(&relative, Kind::Directory)?;
        self.check_opened(&dir).map_err(|_| absent())?;
        let mut names: Vec<_> = dir
            .names(&self.descriptor)?
            .into_iter()
            .filter_map(|n| n.into_string().ok())
            .collect();
        if path.as_os_str().is_empty() {
            names.push("plugin.json".to_owned());
            if self.mcp_bytes().is_some() {
                names.push("mcp.json".to_owned());
            }
            if self.has_skills_dir {
                names.push("skills".to_owned());
            }
            names.sort_unstable();
            names.dedup();
        }
        Ok(names)
    }
}
