//! Path-resolution and inode helpers for `SkillFs`.
//!
//! Covers the conversions between FUSE virtual paths, store keys, and
//! physical filesystem paths, plus the `*at`-syscall parent-fd opener
//! used to sidestep `PATH_MAX`. The base helper [`SkillFs::source_base`]
//! folds in the in-place mount's `/proc/self/fd/{n}` rewrite so every
//! downstream resolver naturally bypasses the FUSE over-mount.

use skillfs_core::{SharedSkillStore, backing::BackingPath};
use std::borrow::Cow;
use std::os::fd::AsRawFd;
use std::path::{Path, PathBuf};

use fuser::{FUSE_ROOT_ID, FileType};

use super::SkillFs;
use crate::SkillLayout;
use crate::path::{PathType, is_hermes_management_path, is_skill_discover_path};
use crate::security::{
    inbox::{is_inbox_dir_name, is_valid_inbox_skill_name},
    lifecycle::is_reserved_lifecycle_name,
};

/// Selects whether installer-authorized live I/O targets a loaded skill or a
/// source-root candidate that has not entered the store yet.
#[derive(Clone, Copy)]
pub(super) enum FlatLiveDirKind {
    /// Resolve an existing skill through its stored manifest path.
    ExistingSkill,
    /// Resolve staging and pending-install candidates directly under source.
    SourceRootCandidate,
}

/// Prefer the mount's physical root (including its in-place fd alias), then
/// consult the roots registered during multi-source discovery.
pub(crate) fn source_root_for_path(
    primary: PathBuf,
    store: &SharedSkillStore,
    path: &Path,
) -> Option<PathBuf> {
    if path.starts_with(&primary) {
        return Some(primary);
    }
    store.read().source_root_for(path).map(Path::to_owned)
}

impl SkillFs {
    /// Return the base path for physical file access.
    ///
    /// In in-place mode returns `/proc/self/fd/{n}` (the pre-opened dirfd)
    /// so that reads bypass the FUSE mount layer.  Otherwise returns the
    /// plain source directory path.
    pub(super) fn source_base(&self) -> PathBuf {
        if let Some(fd) = &self.source_dirfd {
            use std::os::unix::io::AsRawFd;
            PathBuf::from(format!("/proc/self/fd/{}", fd.as_raw_fd()))
        } else {
            self.source.clone()
        }
    }

    pub(super) fn source_root_for(&self, path: &Path) -> Option<PathBuf> {
        source_root_for_path(self.source_base(), &self.store, path)
    }

    /// The selected root remains trusted even when its path uses a configured
    /// alias. Every component below it is opened without following links.
    pub(super) fn backing_root(&self, path: &Path) -> std::io::Result<PathBuf> {
        self.source_root_for(path)
            .or_else(|| {
                self.active_resolver
                    .as_ref()
                    .and_then(|r| {
                        [
                            Some(r.target_root()),
                            Some(r.source_root()),
                            r.central_backing_root(),
                        ]
                        .into_iter()
                        .flatten()
                        .find(|root| path.starts_with(root))
                    })
                    .map(Path::to_owned)
            })
            .ok_or_else(|| std::io::Error::from_raw_os_error(libc::EXDEV))
    }

    pub(super) fn open_backing_file(
        &self,
        path: &Path,
        flags: i32,
        mode: u32,
    ) -> std::io::Result<std::fs::File> {
        BackingPath::new(&self.backing_root(path)?, path).open(flags, mode)
    }

    /// Pin the parent of an already resolved backing path for leaf operations.
    pub(super) fn open_backing_parent(
        &self,
        path: &Path,
    ) -> std::io::Result<(std::fs::File, std::ffi::OsString)> {
        let root = self.backing_root(path)?;
        let (parent, leaf) = BackingPath::new(&root, path).open_parent()?;
        Ok((parent, leaf.to_owned()))
    }

    /// Make an overlong backing pathname usable by path-based filesystem calls.
    /// The caller keeps the returned parent fd alive while using its alias.
    pub(super) fn backing_leaf_path<'a>(
        &self,
        path: &'a Path,
    ) -> std::io::Result<(Option<std::fs::File>, Cow<'a, Path>)> {
        if path.as_os_str().len() < libc::PATH_MAX as usize {
            return Ok((None, Cow::Borrowed(path)));
        }
        let (parent, leaf) = self.open_backing_parent(path)?;
        let alias = PathBuf::from(format!("/proc/self/fd/{}", parent.as_raw_fd())).join(leaf);
        Ok((Some(parent), Cow::Owned(alias)))
    }

    pub(super) fn backing_metadata(&self, path: &Path) -> std::io::Result<std::fs::Metadata> {
        self.open_backing_file(path, libc::O_PATH, 0)?.metadata()
    }

    pub(super) fn read_backing_link(&self, path: &Path) -> std::io::Result<PathBuf> {
        let root = self.backing_root(path)?;
        let (parent, name) = BackingPath::new(&root, path).open_parent()?;
        std::fs::read_link(Path::new(&format!("/proc/self/fd/{}", parent.as_raw_fd())).join(name))
    }

    // Keep the fd alive while DirEntry::path() addresses an entry through its fd alias.
    pub(super) fn read_backing_dir(
        &self,
        path: &Path,
    ) -> std::io::Result<(std::fs::File, std::fs::ReadDir)> {
        let dir = self.open_backing_file(path, libc::O_RDONLY | libc::O_DIRECTORY, 0)?;
        let entries = std::fs::read_dir(format!("/proc/self/fd/{}", dir.as_raw_fd()))?;
        Ok((dir, entries))
    }

    /// FUSE inode path prefix for a skill dir.
    ///
    /// In normal mode → `/skills/{name}`; in in-place mode → `/{name}`.
    pub(super) fn skill_inode_path(&self, skill_name: &str) -> String {
        if self.in_place {
            format!("/{}", skill_name)
        } else {
            format!("/skills/{}", skill_name)
        }
    }

    /// Inode for the skills directory (the parent of individual skill dirs).
    ///
    /// Single resolution point for every `/skills` inode lookup (metadata
    /// callbacks, root readdir, parent references): reallocates when the
    /// kernel has FORGETten the dentry, so callers never receive the root
    /// id or a dangling constant for a live directory.
    pub(super) fn skills_dir_ino(&self) -> u64 {
        if self.in_place {
            FUSE_ROOT_ID
        } else {
            // `2` (the pre-fix fallback) is a dangling constant: ino
            // allocation is monotonic and never reused, so it maps to
            // nothing or to an unrelated inode.
            self.inodes.lookup_by_path("/skills").unwrap_or_else(|| {
                self.inodes
                    .allocate("/skills", FileType::Directory, FUSE_ROOT_ID)
            })
        }
    }

    /// Resolve the physical directory containing a skill's files.
    ///
    /// Hermes top-level slots are independent of categorized skills with
    /// the same leaf name. Only Flat uses the store to locate the owner.
    pub(super) fn skill_physical_dir(&self, skill_name: &str) -> PathBuf {
        let flat_slot = self.source_base().join(skill_name);
        if self.skill_layout == SkillLayout::Hermes {
            return flat_slot;
        }
        if let Some(path) = self.flat_skill_source_path(skill_name) {
            if let Some(dir) = path.parent() {
                let physical = self
                    .activation_fd_path(dir)
                    .unwrap_or_else(|| dir.to_path_buf());
                // In-place authoring without activation has a direct path to an
                // existing root slot even when a category owns the store key.
                if self.in_place
                    && self.active_resolver.is_none()
                    && physical != flat_slot
                    && flat_slot.is_dir()
                {
                    return flat_slot;
                }
                return physical;
            }
        }
        flat_slot
    }

    /// The in-place mount's `/proc/self/fd/{n}` spelling of the source
    /// root, when the pre-opened dirfd exists.
    pub(super) fn source_alias_root(&self) -> Option<PathBuf> {
        self.source_dirfd.as_ref().map(|fd| {
            use std::os::unix::io::AsRawFd;
            PathBuf::from(format!("/proc/self/fd/{}", fd.as_raw_fd()))
        })
    }

    /// Address a source path through the pre-opened fd in-place.
    /// Separate backing-root paths need no rewrite.
    pub(super) fn activation_fd_path(&self, path: &Path) -> Option<PathBuf> {
        let root = self.source_alias_root()?;
        let relative = path.strip_prefix(&self.source).ok()?;
        Some(root.join(relative))
    }

    /// Rewrite a physical path's in-place fd alias back to the canonical
    /// source-root spelling.
    ///
    /// Write-path I/O addresses the source through [`Self::source_base`]
    /// (the pre-opened `/proc/self/fd/{n}` dirfd) so it bypasses the FUSE
    /// over-mount, but the store keys and compares entries by
    /// `source_path`, and the initial scan records the real source-root
    /// spelling. Inserting the fd spelling would make one manifest look
    /// like two different sources: the duplicate-name rule would compare
    /// `/home/.../SKILL.md` against `/proc/self/fd/N/SKILL.md` and drop
    /// or steal the post-write refresh by alias ordering, so the live
    /// store would diverge from a fresh discovery scan. Store identity
    /// and ordering always use the canonical spelling; only the I/O keeps
    /// the fd alias.
    pub(super) fn canonical_source_spelling(&self, physical: &Path) -> PathBuf {
        if let Some(alias) = self.source_alias_root() {
            if let Ok(rest) = physical.strip_prefix(&alias) {
                return self.source.join(rest);
            }
        }
        physical.to_path_buf()
    }

    /// Resolve the live directory used by flat installer-authorized I/O.
    pub(super) fn flat_live_dir(&self, skill_name: &str, kind: FlatLiveDirKind) -> PathBuf {
        match kind {
            FlatLiveDirKind::ExistingSkill => self.skill_physical_dir(skill_name),
            FlatLiveDirKind::SourceRootCandidate => self.source_base().join(skill_name),
        }
    }

    /// Resolve the physical directory for an inbox skill candidate
    /// regardless of [`crate::security::ActiveSkillResolver`] visibility.
    /// The inbox is the install / repair entrance for hidden skills; it
    /// must keep working even when the runtime view at `/skills/<skill>`
    /// is hidden or pointed at a snapshot.
    pub(super) fn inbox_skill_dir(&self, skill_name: &str) -> PathBuf {
        self.source_base().join(skill_name)
    }

    /// Returns `true` when `name` is an acceptable inbox skill-name top
    /// segment.
    ///
    /// The inbox enumerates the source root and maps
    /// `/.skillfs-inbox/<name>` to `source/<name>`. To match the
    /// "inbox = skill install / repair entrance" contract — and to keep
    /// the namespace from leaking arbitrary source-root directories —
    /// we admit only names the canonical SkillFS validator
    /// (`skillfs-core::parser::validate_name`) would accept: kebab-case
    /// (`[a-z0-9-]+`), no leading/trailing hyphen, length ≤ 64. This
    /// rejects every dot-prefixed entry (`.git`, `.skill-meta`,
    /// `.skillfs-inbox`, lifecycle reserved roots, `.cache`, …) plus
    /// uppercase / underscored / dotted names that the loader would
    /// also refuse to surface as a skill. `skill-discover` happens to
    /// match the kebab-case shape, so it is rejected explicitly.
    pub(super) fn is_inbox_skill_name_allowed(name: &str) -> bool {
        if !is_valid_inbox_skill_name(name) {
            return false;
        }
        if is_skill_discover_path(name) {
            return false;
        }
        // Lifecycle reserved roots are dot-prefixed and already excluded
        // by `is_valid_inbox_skill_name`, but keep the explicit check so
        // a future relaxation cannot accidentally let `.staging` through.
        if is_reserved_lifecycle_name(name) {
            return false;
        }
        // Same defense in depth for the inbox name itself.
        if is_inbox_dir_name(name) {
            return false;
        }
        true
    }

    /// Resolve the Flat view's SKILL.md through the store's leaf owner.
    pub(super) fn flat_skill_source_path(&self, skill_name: &str) -> Option<PathBuf> {
        let store = self.store.read();
        store.get(skill_name).map(|e| e.source_path.clone())
    }

    /// Return the list of skill names to show in /skills (default view).
    ///
    /// Include unassigned skills without persisting view changes; explicit
    /// secondary assignments stay hidden. Without a config, return all skills.
    pub(super) fn primary_skill_names(&self) -> Vec<String> {
        if let Some(cfg) = &self.views_config {
            cfg.effective_default_skills(&self.store.read())
        } else {
            let store = self.store.read();
            store.list().iter().map(|s| s.to_string()).collect()
        }
    }

    /// Build the canonical FUSE path from a parent inode and child name.
    pub(super) fn build_fuse_path(
        &self,
        parent: u64,
        name: &std::ffi::OsStr,
    ) -> Result<String, i32> {
        let parent_path = self.inodes.get_path(parent).ok_or(libc::ENOENT)?;
        let name_str = name.to_str().ok_or(libc::EINVAL)?;
        if parent_path == "/" {
            Ok(format!("/{}", name_str))
        } else {
            Ok(format!("{}/{}", parent_path, name_str))
        }
    }

    /// Resolve a FUSE virtual path to the underlying physical path.
    ///
    /// Uses `source_base()` (which goes through `/proc/self/fd/{n}` in
    /// in-place mode) so that all I/O bypasses the FUSE layer.
    pub(super) fn resolve_physical_path(&self, fuse_path: &str) -> Option<PathBuf> {
        match self.parse_fuse_path(Path::new(fuse_path)) {
            PathType::SkillDir { skill_name } => Some(self.skill_physical_dir(&skill_name)),
            PathType::SkillMd { skill_name } => {
                Some(self.skill_physical_dir(&skill_name).join("SKILL.md"))
            }
            PathType::Passthrough {
                skill_name,
                relative_path,
            } => Some(self.skill_physical_dir(&skill_name).join(&relative_path)),
            // L1 inbox virtual mapping: `<inbox>/<skill>/<rel>` shares
            // the physical layout with the live source candidate
            // directory. The inbox root itself has no physical backing
            // (it is purely virtual).
            PathType::InboxSkillDir { skill_name } => Some(self.source_base().join(&skill_name)),
            PathType::InboxPassthrough {
                skill_name,
                relative_path,
            } => Some(self.source_base().join(&skill_name).join(&relative_path)),
            PathType::HermesMeta { name } => Some(self.source_base().join(&name)),
            PathType::HermesMetaChild {
                name,
                relative_path,
            }
            | PathType::CategoryPassthrough {
                name,
                relative_path,
            } => Some(self.source_base().join(&name).join(&relative_path)),
            PathType::CategoryDir { category } => Some(self.source_base().join(&category)),
            PathType::NestedSkillDir {
                category,
                skill_name,
            } => Some(self.source_base().join(&category).join(&skill_name)),
            PathType::NestedSkillMd {
                category,
                skill_name,
            } => Some(
                self.source_base()
                    .join(&category)
                    .join(&skill_name)
                    .join("SKILL.md"),
            ),
            PathType::NestedPassthrough {
                category,
                skill_name,
                relative_path,
            } => Some(
                self.source_base()
                    .join(&category)
                    .join(&skill_name)
                    .join(&relative_path),
            ),
            _ => None,
        }
    }

    pub(super) fn is_staging_skill_root(&self, skill_name: &str) -> bool {
        self.staging_matcher.as_ref().is_some_and(|m| {
            if m.is_staging_root(skill_name) {
                return true;
            }
            // H3: Hermes nested ID — both components name a top-level
            // directory of the workspace, so both are checked against the
            // staging patterns. A PrefixStar pattern matches the whole ID
            // through its category prefix, but an Exact pattern
            // (".pip-staging" is a documented example) matches only the
            // category; checking nothing but the leaf let a nested skill
            // staged inside it escape the staging exemption (the hidden
            // write gate, raw SKILL.md serving, and listing filters all
            // route through this helper).
            if skill_name.contains('/') {
                return skill_name.split('/').any(|c| m.is_staging_root(c));
            }
            false
        })
    }

    /// I2: whether a store entry is installer-private staging content.
    ///
    /// The loader enforces no staging rule of its own — it skips only
    /// dot-prefixed top-level directories, while the staging validator
    /// accepts non-dot patterns — so a staging root pre-seeded on disk
    /// (an installer that stages before the mount, or the residue of a
    /// crashed install) is scanned in as a category and its nested
    /// skills enter the store under their bare leaf names. Matching the
    /// pattern against the leaf alone then lets the staged half-install
    /// surface in the ordinary views; the entry is staging-private when
    /// either the adopted name or the category it was scanned under
    /// names a staging root. Write-path mutations inside a staging root
    /// never reach the store: the observe dispatcher drops them first
    /// (H3), so the category record of a scan-loaded entry is the
    /// authoritative staging signal for the listing surfaces.
    ///
    /// The caller supplies the borrowed store — this predicate must
    /// never acquire the store lock itself. A nested read on this
    /// fair lock can block behind a queued writer while the writer
    /// waits for the outer guard to drop.
    /// Callers that do not already hold a guard take one before
    /// filtering the names.
    pub(super) fn store_entry_is_staging_private(
        &self,
        store: &skillfs_core::store::SkillStore,
        name: &str,
    ) -> bool {
        self.staging_matcher.as_ref().is_some_and(|m| {
            if m.is_staging_root(name) {
                return true;
            }
            store
                .category_of(name)
                .is_some_and(|category| m.is_staging_root(category))
        })
    }

    pub(super) fn is_pending_install(&self, skill_name: &str) -> bool {
        let ctrl = match self.pending_install_controller.as_ref() {
            Some(c) => c,
            None => return false,
        };
        if !ctrl.is_pending(skill_name) {
            return false;
        }
        if let Some(ref resolver) = self.active_resolver {
            if resolver.get(skill_name).is_some() {
                ctrl.clear_if_activated(skill_name);
                return false;
            }
        }
        true
    }

    pub(super) fn should_reject_hidden_write(
        &self,
        skill_name: &str,
        relative_path: Option<&std::path::Path>,
    ) -> bool {
        use crate::fs::read_resolution::ReadResolution;
        let (_, resolution, live_dir) = self.resolve_skill_open_pinned(skill_name);
        if !matches!(resolution, ReadResolution::Hidden) {
            return false;
        }
        if self.is_staging_skill_root(skill_name) || self.is_pending_install(skill_name) {
            return false;
        }
        !self.is_post_publish_grace_allowed_in(skill_name, live_dir.as_deref(), relative_path)
    }

    /// Whether a top-level Hermes root entry must be hidden from the ordinary
    /// view.
    ///
    /// The Hermes root listing is the physical workspace, so the filters the
    /// flat `/skills` listing applies have to run here as well: reserved
    /// lifecycle roots (S3), installer staging roots (I2),
    /// activation-hidden skills (D1.1), and dot-prefixed directories the
    /// store loader skips (they are never managed Skills). Only skill-shaped
    /// leaves are gated by activation. The directory callbacks separately
    /// filter entries that are unreachable in the current mount mode.
    pub(super) fn hermes_root_entry_is_hidden(
        &self,
        name: &str,
        physical: &std::path::Path,
    ) -> bool {
        use crate::fs::read_resolution::ReadResolution;
        if is_reserved_lifecycle_name(name) {
            return true;
        }
        if let Some(ref matcher) = self.staging_matcher {
            if matcher.is_staging_root(name) {
                return true;
            }
        }
        // The store loader skips dot-prefixed directories, so they are never
        // managed Skills and the flat `/skills` listing cannot surface them.
        // A hidden directory that carries SKILL.md would otherwise parse as
        // a top-level skill and be listed while the store holds no entry for
        // it (non-in-place reads answer ENOENT). Hide it like the flat
        // listing does; plain dot content and management paths (`.hub`,
        // `.bundled_manifest`, …) keep their existing rules.
        if name.starts_with('.')
            && !is_hermes_management_path(name)
            && skillfs_core::store::has_regular_skill_md(physical)
        {
            return true;
        }
        self.active_resolver.is_some()
            && skillfs_core::store::has_regular_skill_md(physical)
            && matches!(self.resolve_skill_read(name), ReadResolution::Hidden)
    }

    /// Hidden-write gate for a Hermes nested path (`category/skill/...`).
    ///
    /// Mirrors [`Self::should_reject_hidden_write`] but resolves through
    /// [`Self::resolve_hermes_nested_read`] so it honors nested-skill
    /// activation. Crucially, non-skill category children (a directory
    /// without `SKILL.md`, e.g. `apple/docs`) are plain passthrough and are
    /// never rejected — otherwise the flat resolver would treat the synthetic
    /// id `apple/docs` as an unknown (hidden) skill and block creating new
    /// files like `apple/docs/new.txt` while still allowing reads/appends.
    pub(super) fn should_reject_hermes_nested_hidden_write(
        &self,
        category: &str,
        skill_name: &str,
        relative_path: Option<&std::path::Path>,
    ) -> bool {
        use crate::fs::read_resolution::ReadResolution;
        if !self.hermes_nested_is_skill(category, skill_name) {
            return false;
        }
        if !matches!(
            self.resolve_hermes_nested_read(category, skill_name),
            ReadResolution::Hidden
        ) {
            return false;
        }
        let nid = Self::hermes_skill_id(category, skill_name);
        if self.is_staging_skill_root(&nid) || self.is_pending_install(&nid) {
            return false;
        }
        !self.is_post_publish_grace_allowed(&nid, relative_path)
    }

    pub(super) fn is_post_publish_grace_allowed(
        &self,
        skill_name: &str,
        relative_path: Option<&std::path::Path>,
    ) -> bool {
        let live_dir = self.source_base().join(skill_name);
        self.is_post_publish_grace_allowed_in(skill_name, Some(&live_dir), relative_path)
    }

    /// Match a grace session against the live directory pinned by the callback.
    pub(super) fn is_post_publish_grace_allowed_in(
        &self,
        skill_name: &str,
        live_dir: Option<&Path>,
        relative_path: Option<&Path>,
    ) -> bool {
        let (Some(ctrl), Some(live_dir)) = (&self.post_publish_controller, live_dir) else {
            return false;
        };
        let matches = |dir: &Path| match relative_path {
            Some(relative) => ctrl.is_grace_allowed_for_dir(skill_name, dir, relative),
            None => ctrl.has_active_session_for_dir(skill_name, dir),
        };
        if matches(live_dir) {
            return true;
        }

        // An in-place mount can address the same owner through its source fd.
        let canonical = self.canonical_source_spelling(live_dir);
        if canonical != live_dir && matches(&canonical) {
            return true;
        }
        if let Ok(relative) = canonical.strip_prefix(&self.source) {
            let fd_alias = self.source_base().join(relative);
            if fd_alias != live_dir && matches(&fd_alias) {
                return true;
            }
        }

        // Pending completion can also use the daemon's backing root.
        self.active_resolver.as_ref().is_some_and(|resolver| {
            let target = resolver.target_root();
            if let Ok(relative) = canonical.strip_prefix(&self.source) {
                matches(&target.join(relative))
            } else if let Ok(relative) = canonical.strip_prefix(target) {
                matches(&self.source_base().join(relative)) || matches(&self.source.join(relative))
            } else {
                false
            }
        })
    }

    /// Canonical Hermes skill id: `"category/skill"`.
    pub(super) fn hermes_skill_id(category: &str, skill_name: &str) -> String {
        format!("{}/{}", category, skill_name)
    }

    /// Physical source dir for a Hermes nested skill leaf.
    pub(super) fn hermes_skill_physical_dir(&self, category: &str, skill_name: &str) -> PathBuf {
        self.source_base().join(category).join(skill_name)
    }

    /// Whether `<category>/<skill_name>` is a real Hermes nested skill
    /// leaf — i.e. a directory that physically contains `SKILL.md`.
    ///
    /// The Hermes parser is purely lexical and classifies *every*
    /// second-level entry as a nested skill, but only directories with a
    /// `SKILL.md` are actual skills. Plain files/dirs under a category
    /// (e.g. `apple/docs/readme.txt`) are category passthrough and must
    /// never enter activation gating. The probe hits the physical source
    /// via `source_base()` so it bypasses the FUSE over-mount in in-place
    /// mode.
    ///
    /// Uses the shared no-follow regular-file `SKILL.md` predicate so path
    /// classification, store discovery, activation enumeration, and the
    /// resolver all agree on what a Skill is (a symlinked or non-regular
    /// `SKILL.md` is not a marker).
    pub(super) fn hermes_nested_is_skill(&self, category: &str, skill_name: &str) -> bool {
        skillfs_core::store::has_regular_skill_md(
            &self.hermes_skill_physical_dir(category, skill_name),
        )
    }

    /// Whether the direct category child `<category>/<name>` physically
    /// exists and is NOT a directory (a plain file or symlink).
    ///
    /// A skill is always a directory, so a non-directory child under a
    /// category (e.g. `apple/README.md`) can never be a nested skill and
    /// must be served as ordinary passthrough. A missing child returns
    /// `false` so it stays on the nested-skill path (surfacing `ENOENT`
    /// via the normal directory checks rather than being mis-served).
    pub(super) fn hermes_category_child_is_file(&self, category: &str, name: &str) -> bool {
        std::fs::symlink_metadata(self.source_base().join(category).join(name))
            .map(|m| !m.is_dir())
            .unwrap_or(false)
    }

    /// Whether `<name>` is a real top-level Hermes skill — i.e. a
    /// directory directly under the source root that physically contains
    /// `SKILL.md`. Real Hermes workspaces mix top-level skills
    /// (`skill/SKILL.md`) with categorized nested skills
    /// (`category/skill/SKILL.md`); the lexical parser classifies every
    /// top-level entry as a category container, so callers reclassify a
    /// top-level skill back into the flat skill path types.
    ///
    /// Uses the shared no-follow regular-file `SKILL.md` predicate: a
    /// directory whose only `SKILL.md` is a symlink or other non-regular
    /// object is a category (its real nested Skills resolve), consistent
    /// with store discovery and the resolver — never a phantom top-level
    /// Skill that has no activation key and would fail closed to hidden.
    pub(super) fn hermes_is_top_level_skill(&self, name: &str) -> bool {
        skillfs_core::store::has_regular_skill_md(&self.source_base().join(name))
    }
}

#[cfg(test)]
mod tests {
    use std::os::fd::AsRawFd;
    use std::sync::Arc;

    use parking_lot::RwLock;
    use skillfs_core::{ParseConfig, store::SkillStore};

    use super::*;

    #[test]
    fn build_fuse_path_distinguishes_invalid_child_from_missing_parent() {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;

        let source = tempfile::tempdir().unwrap();
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            Arc::new(RwLock::new(SkillStore::new())),
            false,
        );
        let invalid = OsStr::from_bytes(b"note-\xff");
        assert_eq!(fs.build_fuse_path(FUSE_ROOT_ID, invalid), Err(libc::EINVAL));
        assert_eq!(fs.build_fuse_path(u64::MAX, invalid), Err(libc::ENOENT));
        assert_eq!(
            fs.build_fuse_path(FUSE_ROOT_ID, OsStr::new("note-\u{fffd}")),
            Ok("/note-\u{fffd}".to_owned())
        );
    }

    #[test]
    fn skills_dir_ino_survives_kernel_forget() {
        // Kernel dentry reclaim sends FORGET, which releases the /skills
        // path mapping. Resolution must reallocate — reverting this single
        // point (or any former caller) to the old unwrap_or(FUSE_ROOT_ID/2)
        // fallbacks makes this test fail: the view would collapse onto the
        // root inode or a dangling constant.
        let source = tempfile::tempdir().expect("source tempdir");
        let store = SkillStore::new();
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            Arc::new(RwLock::new(store)),
            false,
        );

        let first = fs.skills_dir_ino();
        assert_ne!(first, FUSE_ROOT_ID);

        // Simulate the kernel lifecycle: entry remembered, then forgotten.
        fs.inodes.remember(first);
        fs.inodes.forget(first, 1);
        assert_eq!(fs.inodes.lookup_by_path("/skills"), None);

        let second = fs.skills_dir_ino();
        assert_ne!(second, first, "forgotten ino must not be handed back");
        assert_ne!(
            second, FUSE_ROOT_ID,
            "skills view must not collapse to root"
        );
        assert_ne!(second, 2, "the old dangling constant must not come back");
        assert_eq!(
            fs.inodes.lookup_by_path("/skills"),
            Some(second),
            "reallocated inode must rebind the path"
        );
    }

    #[test]
    fn flat_paths_and_grace_use_the_stored_categorized_source_dir() {
        let source = tempfile::tempdir().expect("source tempdir");
        let skill_dir = source.path().join("catalog/demo");
        std::fs::create_dir_all(&skill_dir).expect("categorized skill dir");
        std::fs::write(
            skill_dir.join("SKILL.md"),
            "---\nname: demo\ndescription: categorized\n---\nbody\n",
        )
        .expect("categorized SKILL.md");
        std::fs::write(skill_dir.join("notes.txt"), "notes").expect("passthrough file");

        let mut store = SkillStore::new();
        store.load_from_directory(source.path(), &ParseConfig::default());
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            Arc::new(RwLock::new(store)),
            false,
        );

        assert_eq!(
            fs.resolve_physical_path("/skills/demo"),
            Some(skill_dir.clone())
        );
        assert_eq!(
            fs.resolve_physical_path("/skills/demo/SKILL.md"),
            Some(skill_dir.join("SKILL.md"))
        );
        assert_eq!(
            fs.resolve_physical_path("/skills/demo/notes.txt"),
            Some(skill_dir.join("notes.txt"))
        );
        assert_eq!(
            fs.resolve_physical_path("/skills/new-skill"),
            Some(source.path().join("new-skill"))
        );
        assert_eq!(
            fs.flat_live_dir("demo", FlatLiveDirKind::ExistingSkill),
            skill_dir
        );
        // Grace targets loaded skills, while staging/pending candidates retain
        // their direct source-root mapping.
        assert_eq!(
            fs.flat_live_dir("demo", FlatLiveDirKind::SourceRootCandidate),
            source.path().join("demo")
        );

        let backing = fs
            .resolve_physical_path("/skills/demo/notes.txt")
            .expect("resolve categorized backing path");
        let (parent, leaf) = fs
            .open_backing_parent(&backing)
            .expect("open categorized parent");
        assert_eq!(leaf, "notes.txt");
        let fd_path = PathBuf::from(format!("/proc/self/fd/{}", parent.as_raw_fd()));
        assert_eq!(
            std::fs::canonicalize(fd_path).expect("canonical parent fd"),
            std::fs::canonicalize(&skill_dir).expect("canonical skill dir")
        );
    }

    #[test]
    fn hidden_top_level_skill_dir_is_not_a_visible_root_entry() {
        let source = tempfile::tempdir().expect("source tempdir");
        let hidden = source.path().join(".hidden-skill");
        std::fs::create_dir_all(&hidden).expect("hidden dir");
        std::fs::write(
            hidden.join("SKILL.md"),
            "---\nname: h\ndescription: x\n---\n",
        )
        .unwrap();

        let mut store = SkillStore::new();
        store.load_from_directory(source.path(), &ParseConfig::default());
        let shared: skillfs_core::SharedSkillStore = Arc::new(RwLock::new(store));
        let fs = SkillFs::new(
            source.path().join("mount"),
            source.path().to_path_buf(),
            shared,
            true,
        );
        assert!(
            fs.hermes_root_entry_is_hidden(".hidden-skill", &hidden),
            "predicate must hide a dot-prefixed skill dir"
        );
        // Reverse: management paths and ordinary entries stay visible.
        assert!(!fs.hermes_root_entry_is_hidden(".hub", &hidden));
    }

    #[test]
    fn in_place_grace_matches_directory_aliases_and_rejects_the_new_owner() {
        use crate::security::{
            ActiveSkillResolver, ActiveTarget, PostPublishGraceController, PostPublishSessionKind,
            PostPublishWritePattern,
        };
        use std::time::Duration;

        let source = tempfile::tempdir().expect("source");
        let target = tempfile::tempdir().expect("daemon backing root");
        let old_dir = source.path().join("cat_b/demo");
        let new_dir = source.path().join("cat_a/demo");
        let store = Arc::new(RwLock::new(SkillStore::new()));
        let load = |dir: &Path| {
            std::fs::create_dir_all(dir).expect("categorized skill directory");
            let manifest = dir.join("SKILL.md");
            std::fs::write(&manifest, "---\nname: demo\ndescription: skill\n---\n")
                .expect("write manifest");
            let entry = skillfs_core::parser::parse_skill_file(&manifest).expect("load manifest");
            store.write().upsert(entry);
        };
        load(&old_dir);
        let resolver = Arc::new(
            ActiveSkillResolver::new(source.path())
                .with_store(store.clone())
                .with_target_root(target.path()),
        );
        let daemon_dir = target.path().join("cat_b/demo");
        resolver.set(
            "demo",
            ActiveTarget::Snapshot {
                snapshot_dir: daemon_dir.join(".skill-meta/versions/v1.snapshot"),
                version: "v1".to_string(),
            },
        );
        let grace = PostPublishGraceController::new(
            Duration::from_secs(30),
            vec![PostPublishWritePattern::parse(".clawhub/**").expect("grace pattern")],
        );
        let fs = SkillFs::new(
            source.path().to_path_buf(),
            source.path().to_path_buf(),
            store.clone(),
            true,
        )
        .with_active_resolver(resolver.clone())
        .with_post_publish_controller(grace.clone());

        let relative = Path::new(".clawhub/info");
        let (_, _, live_dir) = fs.resolve_skill_open_pinned("demo");
        let fd_dir = fs.source_base().join("cat_b/demo");
        assert!(fd_dir.starts_with("/proc/self/fd"));
        assert_eq!(live_dir.as_deref(), Some(fd_dir.as_path()));
        assert_eq!(
            std::fs::canonicalize(&fd_dir).expect("open source fd"),
            old_dir
        );

        for owner in [&old_dir, &fd_dir, &daemon_dir] {
            grace.start_session_for_dir(
                "demo",
                owner.clone(),
                PostPublishSessionKind::StagingRename,
            );
            let (read_dir, _) = fs
                .flat_passthrough_read_dir("demo", Some(relative))
                .expect("the pinned live directory has grace");
            assert_eq!(read_dir, fd_dir);
        }
        grace.start_session_for_dir("demo", old_dir, PostPublishSessionKind::StagingRename);
        assert!(fs.is_post_publish_grace_allowed_in("demo", Some(&daemon_dir), Some(relative)));

        load(&new_dir);
        assert!(
            fs.flat_passthrough_read_dir("demo", Some(relative))
                .is_none()
        );
        resolver.forget("demo");
        let (_, _, live_dir) = fs.resolve_skill_open_pinned("demo");
        assert_eq!(live_dir, Some(fs.source_base().join("cat_a/demo")));
        assert!(
            fs.flat_passthrough_read_dir("demo", Some(relative))
                .is_none()
        );
    }
}
