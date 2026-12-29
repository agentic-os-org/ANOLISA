//! Directories around the files of a raw replay, recorded before the replay
//! touches the disk so that a rollback can put the layout back.

use std::collections::BTreeSet;
use std::fs;
use std::io;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt, fchown};
use std::path::{Path, PathBuf};

use anolisa_core::path_safety::lexical_roots;
use anolisa_platform::fs_layout::FsLayout;

/// The deepest owned root containing `path`, which no cleanup may remove.
///
/// Owned roots can nest (user mode places `libexec_dir` inside `lib_dir`), so
/// the nearest one is the boundary, not just any.
pub(super) fn owned_boundary<'l>(layout: &'l FsLayout, path: &Path) -> Option<&'l Path> {
    lexical_roots(layout)
        .into_iter()
        .filter(|root| path.starts_with(root))
        .max_by_key(|root| root.components().count())
}

struct DirAttributes {
    path: PathBuf,
    mode: u32,
    uid: u32,
    gid: u32,
}

/// Directories below the owned roots as they were before a replay.
#[derive(Default)]
pub(super) struct ReplayDirs {
    /// Parents of the prior files, outermost first.
    existing: Vec<DirAttributes>,
    /// Parents that placing the incoming files has to create, outermost first.
    absent: Vec<PathBuf>,
}

impl ReplayDirs {
    pub(super) fn capture<'p>(
        layout: &FsLayout,
        prior: impl Iterator<Item = &'p Path>,
        incoming: impl Iterator<Item = &'p Path>,
    ) -> Self {
        let existing = parents_below_roots(layout, prior)
            .into_iter()
            .filter_map(|path| {
                let meta = fs::symlink_metadata(&path).ok()?;
                meta.is_dir().then(|| DirAttributes {
                    mode: meta.mode() & 0o7777,
                    uid: meta.uid(),
                    gid: meta.gid(),
                    path,
                })
            })
            .collect();
        let absent = parents_below_roots(layout, incoming)
            .into_iter()
            .filter(|path| !path.is_dir())
            .collect();
        Self { existing, absent }
    }

    /// Remove the directories the replay created and recreate the ones it
    /// pruned. Call after the placed files are gone and before the prior files
    /// are restored. Directories that are still there are not touched.
    pub(super) fn restore(&self) -> Vec<String> {
        for dir in self.absent.iter().rev() {
            // Refuses anything but an empty directory.
            let _ = fs::remove_dir(dir);
        }
        let mut warnings = Vec::new();
        for dir in &self.existing {
            match fs::DirBuilder::new().mode(0o700).create(&dir.path) {
                Ok(()) => {
                    if let Err(err) = dir.apply() {
                        warnings.push(format!(
                            "recreated {} but could not restore its owner {}:{} and mode {:04o}: {err}",
                            dir.path.display(),
                            dir.uid,
                            dir.gid,
                            dir.mode
                        ));
                    }
                }
                Err(err) if err.kind() == io::ErrorKind::AlreadyExists => {}
                Err(err) => warnings.push(format!(
                    "failed to recreate directory {}: {err}",
                    dir.path.display()
                )),
            }
        }
        warnings
    }
}

impl DirAttributes {
    /// Works on a descriptor, so a symlink swapped in for the new directory is
    /// refused instead of followed.
    fn apply(&self) -> io::Result<()> {
        let dir = fs::OpenOptions::new()
            .read(true)
            .custom_flags(nix::libc::O_DIRECTORY | nix::libc::O_NOFOLLOW)
            .open(&self.path)?;
        let created = dir.metadata()?;
        let owner = if (created.uid(), created.gid()) == (self.uid, self.gid) {
            Ok(())
        } else {
            fchown(&dir, Some(self.uid), Some(self.gid))
        };
        // Set-id bits belong to the original owner; without it, keep the rest.
        let mode = if owner.is_ok() {
            self.mode
        } else {
            self.mode & 0o1777
        };
        dir.set_permissions(fs::Permissions::from_mode(mode))?;
        owner
    }
}

/// Every directory between the given files and their owned root, outermost
/// first and without the root itself.
fn parents_below_roots<'p>(
    layout: &FsLayout,
    files: impl Iterator<Item = &'p Path>,
) -> BTreeSet<PathBuf> {
    let mut dirs = BTreeSet::new();
    for parent in files.filter_map(Path::parent) {
        if let Some(root) = owned_boundary(layout, parent) {
            dirs.extend(
                parent
                    .ancestors()
                    .take_while(|dir| *dir != root)
                    .map(Path::to_path_buf),
            );
        }
    }
    dirs
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn restore_recreates_pruned_directories_with_their_attributes() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let root = fs::canonicalize(tmp.path()).expect("root");
        let layout = FsLayout::system(Some(root));
        let outer = layout.datadir.join("demo");
        let inner = outer.join("res");
        let created = layout.datadir.join("fresh/sub");
        fs::create_dir_all(&inner).expect("prior dirs");
        if nix::unistd::geteuid().is_root() {
            std::os::unix::fs::chown(&inner, Some(4321), Some(8765)).expect("chown");
        }
        fs::set_permissions(&outer, fs::Permissions::from_mode(0o750)).expect("mode");
        fs::set_permissions(&inner, fs::Permissions::from_mode(0o1711)).expect("mode");
        let attributes = |path: &Path| {
            let meta = fs::metadata(path).expect("metadata");
            (meta.mode(), meta.uid(), meta.gid())
        };
        let before = [attributes(&outer), attributes(&inner)];

        let dirs = ReplayDirs::capture(
            &layout,
            [inner.join("data").as_path()].into_iter(),
            [created.join("data").as_path(), outer.join("res").as_path()].into_iter(),
        );
        fs::remove_dir_all(&outer).expect("prune");
        fs::create_dir_all(&created).expect("placement");
        let kept = layout.datadir.join("fresh/user.txt");
        fs::write(&kept, b"mine").expect("user file");

        assert_eq!(dirs.restore(), Vec::<String>::new());
        assert_eq!([attributes(&outer), attributes(&inner)], before);
        assert!(!created.exists());
        assert!(kept.is_file());
    }
}
