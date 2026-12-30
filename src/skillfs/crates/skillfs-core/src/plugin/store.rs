//! Index accepted packages and classify entries in their root views.

#[cfg(test)]
mod tests;

use std::collections::{BTreeMap, btree_map::Entry};
use std::ffi::OsStr;
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Component, Path, PathBuf};

use super::containment::{Kind, OpenError, Opened, PackageRoot};
use super::{LoadedPackage, PackageSkill, PluginError};
use crate::{SkillEntry, store::SkillStore};

/// Registry of accepted packages, keyed by their configured ID or manifest name.
#[derive(Debug, Default)]
pub struct PackageStore {
    packages: BTreeMap<String, LoadedPackage>,
    projections: BTreeMap<String, String>,
    roots: BTreeMap<PathBuf, String>,
    offline: bool,
}

impl PackageStore {
    /// Create an empty package registry.
    pub fn new() -> Self {
        Self::default()
    }

    /// Collect projections for a one-shot report without retaining Skill
    /// directory handles. Mounted views must use [Self::new].
    pub fn for_inspection() -> Self {
        Self {
            offline: true,
            ..Self::default()
        }
    }

    /// Register an accepted package without replacing an existing entry.
    ///
    /// If no explicit ID is supplied, use the package's manifest name.
    pub fn register(
        &mut self,
        package: LoadedPackage,
        id: Option<&str>,
    ) -> Result<(), PluginError> {
        let root = package.root.clone();
        self.register_with_root(package, id, &root)
    }

    /// Register under the absolute, lexically normalized root from the mount
    /// configuration. I/O stays anchored to the physical package descriptor.
    pub fn register_with_root(
        &mut self,
        mut package: LoadedPackage,
        id: Option<&str>,
        canonical_root: &Path,
    ) -> Result<(), PluginError> {
        let id = id.unwrap_or(&package.manifest.name);
        let mut components = Path::new(id).components();
        if id.is_empty()
            || id.len() > 255
            || id.starts_with('.')
            || id.contains(['/', '\\'])
            || id.chars().any(char::is_control)
            || !matches!(components.next(), Some(Component::Normal(_)))
            || components.next().is_some()
        {
            return Err(PluginError::InvalidPackageId(id.to_owned()));
        }
        match self.packages.entry(id.to_owned()) {
            Entry::Vacant(slot) => {
                if !canonical_root.is_absolute()
                    || self.roots.contains_key(canonical_root)
                    || self.roots.contains_key(&package.root)
                {
                    return Err(PluginError::ResolvePath {
                        path: canonical_root.to_owned(),
                        source: io::Error::new(
                            io::ErrorKind::InvalidInput,
                            "expected a unique absolute package root",
                        ),
                    });
                }
                for skill in &mut package.skills {
                    skill.canonical_dir = canonical_root.join("skills").join(&skill.name);
                    if self.offline {
                        continue;
                    }
                    // A deleted directory's inode can be reused immediately.
                    // Keep only its handle, without the whole ancestor chain.
                    let pin = skill
                        .open_verified(&package.descriptor)
                        .and_then(|dir| dir.file.try_clone())
                        .map_err(|source| PluginError::ResolvePath {
                            path: skill.canonical_dir.clone(),
                            source,
                        })?;
                    skill.pin = Some(pin);
                }
                self.roots.insert(canonical_root.to_owned(), id.to_owned());
                self.roots.insert(package.root.clone(), id.to_owned());
                slot.insert(package);
                Ok(())
            }
            Entry::Occupied(slot) => Err(PluginError::DuplicatePackageId {
                id: slot.key().clone(),
                existing: slot.get().root.clone(),
                incoming: package.root,
            }),
        }
    }

    /// Resolve only an accepted canonical directory. Unknown paths inside
    /// a managed root must not fall through to another resolver.
    pub fn resolve_skill(&self, canonical_skill_dir: &Path) -> io::Result<Option<&PackageSkill>> {
        let Some(id) = canonical_skill_dir
            .ancestors()
            .find_map(|p| self.roots.get(p))
        else {
            return Ok(None);
        };
        let package = self.get(id).ok_or(io::ErrorKind::NotFound)?;
        let name = canonical_skill_dir
            .file_name()
            .ok_or(io::ErrorKind::NotFound)?;
        let skill = package
            .skill(name)
            .filter(|s| s.canonical_dir.as_os_str() == canonical_skill_dir.as_os_str())
            .ok_or(io::ErrorKind::NotFound)?;
        package.checked_owner(&skill.directory)
    }

    /// Return the owner of a mounted package path, including resource
    /// aliases. Ordinary links are resolved by the mounted namespace.
    pub fn skill_owner(&self, id: &str, relative: &Path) -> io::Result<Option<&PackageSkill>> {
        let package = self.get(id).ok_or(io::ErrorKind::NotFound)?;
        let physical = match package.physical(relative) {
            Ok(path) => path,
            // Unknown names still go through normal lookup and write rules.
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e),
        };
        // SKILL.md may change its link target. PackageDocument checks the
        // actual target when it opens the file.
        package.checked_owner(&package.root.join(physical))
    }

    /// Claim a flat name and return its validated entry for the view index.
    ///
    /// Package roots never become writable backing roots of the flat store.
    /// Only the accepted metadata enters its view and discovery index.
    pub fn project(
        &mut self,
        id: &str,
        name: &str,
        store: &SkillStore,
    ) -> Result<SkillEntry, PluginError> {
        let skill = self
            .get(id)
            .and_then(|package| package.skill(name.as_ref()))
            .ok_or_else(|| PluginError::MissingPackageSkill {
                id: id.to_owned(),
                name: name.to_owned(),
            })?;
        let existing = if name == "skill-discover" {
            Some("the virtual /skills/skill-discover entry".to_owned())
        } else if let Some(owner) = self.projected_package(name) {
            Some(format!("package '{owner}'"))
        } else {
            store
                .get(name)
                .map(|e| format!("source '{}'", e.source_path.display()))
        };
        if let Some(existing) = existing {
            return Err(PluginError::ProjectionConflict {
                id: id.to_owned(),
                name: name.to_owned(),
                existing,
            });
        }
        let entry = skill.to_skill_entry();
        self.projections.insert(name.to_owned(), id.to_owned());
        Ok(entry)
    }

    /// Package owning this flat Skill name until remount.
    pub fn projected_package(&self, name: &str) -> Option<&str> {
        self.projections.get(name).map(String::as_str)
    }

    /// Get an accepted package by its registered ID.
    pub fn get(&self, id: &str) -> Option<&LoadedPackage> {
        self.packages.get(id)
    }

    /// Iterate over all accepted packages in ID order.
    pub fn iter(&self) -> impl Iterator<Item = (&str, &LoadedPackage)> {
        self.packages
            .iter()
            .map(|(id, package)| (id.as_str(), package))
    }
}

impl LoadedPackage {
    // Discovery sorts accepted Skills by logical directory name.
    pub(super) fn skill(&self, name: &OsStr) -> Option<&PackageSkill> {
        let index = self
            .skills
            .binary_search_by(|s| OsStr::new(&s.name).cmp(name))
            .ok()?;
        self.skills.get(index)
    }

    fn owner(&self, path: &Path) -> io::Result<Option<&PackageSkill>> {
        let mut owners = path
            .ancestors()
            .filter_map(|p| self.skill_directories.get(p))
            .flatten();
        let Some(index) = owners.next() else {
            return Ok(None);
        };
        let skill = self.skills.get(*index).ok_or(io::ErrorKind::InvalidData)?;
        if owners.next().is_some() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "ambiguous Skill ownership",
            ));
        }
        Ok(Some(skill))
    }

    fn checked_owner(&self, path: &Path) -> io::Result<Option<&PackageSkill>> {
        let Some(skill) = self.owner(path)? else {
            return Ok(None);
        };
        skill.open_verified(&self.descriptor)?;
        Ok(Some(skill))
    }

    // A name can change between lookup and open. Check the directory in
    // the opened file's own descriptor chain before returning any bytes.
    pub(super) fn check_opened(&self, entry: &Opened) -> io::Result<()> {
        if let Some(skill) = self.owner(&entry.path)? {
            let dir = entry
                .ancestor(&skill.directory)
                .ok_or(io::ErrorKind::NotFound)?;
            skill.verify(dir)?;
        }
        Ok(())
    }
}

impl PackageSkill {
    // Resolve the logical name again to catch a retargeted directory link.
    fn open_verified(&self, root: &PackageRoot) -> io::Result<std::sync::Arc<Opened>> {
        let dir = root
            .open_entry(&Path::new("skills").join(&self.name), Kind::Directory)
            .map_err(OpenError::into_io)?;
        self.verify(&dir)?;
        Ok(dir)
    }

    fn verify(&self, dir: &Opened) -> io::Result<()> {
        let meta = dir.file.metadata()?;
        if dir.path != self.directory || (meta.dev(), meta.ino()) != (self.device, self.inode) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Skill directory changed",
            ));
        }
        Ok(())
    }
}

/// Decide whether a package's top-level entry is visible in its package view.
///
/// Standard entries use the kind and discovery state captured by the loader.
/// Dot-prefixed entries and non-standard extension directories are hidden.
pub fn is_package_root_entry_visible(pkg: &LoadedPackage, name: &str, is_dir: bool) -> bool {
    if name.starts_with('.') {
        return false;
    }
    match name {
        "plugin.json" => return !is_dir,
        "mcp.json" => return !is_dir && pkg.mcp_bytes().is_some(),
        "skills" => return is_dir && pkg.has_skills_dir,
        _ if !is_dir => return true,
        _ => {}
    }
    visible_directory(&pkg.manifest, name)
}

pub(super) fn visible_directory(manifest: &super::PluginManifest, name: &str) -> bool {
    !manifest
        .extensions
        .as_ref()
        .is_some_and(|fields| fields.contains_key(name))
        && !is_reverse_domain(name)
}

fn is_reverse_domain(name: &str) -> bool {
    name.contains('.')
        && name.split('.').all(|part| {
            !part.is_empty()
                && part
                    .bytes()
                    .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
        })
}
