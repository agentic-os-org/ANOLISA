//! Apply-time walk for directory-tree read protection.
//!
//! Tree reads are classified by the accessed name, so a protected inode that
//! also has a name outside the tree stays readable through that name. Apply
//! rejects trees that already hold multiply-linked regular files; the BPF link
//! guard keeps bound processes from creating new outside names afterwards.
//! The same walk records every in-scope file identity, so existing mappings
//! made through bind aliases or symlinked spellings are found by inode
//! rather than only by their lexical `/proc/<pid>/maps` path.

use std::collections::HashSet;
use std::ffi::{CStr, CString, OsStr};
use std::io;
use std::mem::MaybeUninit;
use std::os::fd::{AsRawFd, FromRawFd, IntoRawFd, OwnedFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

use agentsight_enforcement_protocol::FileProtectionExclusionKind;

use super::file_protection_policy::NormalizedFileProtectionTarget;
use super::file_protection_resolver::HeldPath;
use super::inode_policy::userspace_dev_to_kernel;
use crate::BackendError;

/// Upper bound on visited entries so apply latency stays bounded under the lifecycle lock.
pub(super) const MAX_SCANNED_ENTRIES: usize = 100_000;

/// Walks a read-protected tree and returns the kernel `(dev, ino)` identity of
/// every regular file in its scope.
///
/// The walk starts from the held root, so it observes the target process mount
/// namespace and descends into submounts below the root. Symlinks are never
/// followed and subtree exclusions are skipped; an exact exclusion only exempts
/// its own entry.
///
/// # Errors
///
/// Returns [`BackendError::CompileFailure`] naming the first multiply-linked
/// file, an unreadable directory, or a tree larger than [`MAX_SCANNED_ENTRIES`].
pub(super) fn scan_read_tree(
    target: &NormalizedFileProtectionTarget,
    root: &HeldPath,
) -> Result<HashSet<(u32, u64)>, BackendError> {
    scan_held(target, root, MAX_SCANNED_ENTRIES)
}

/// 写入预检复用目标视图的有界遍历，但不引入只适用于读保护的硬链接限制。
pub(super) fn scan_write_tree(
    target: &NormalizedFileProtectionTarget,
    root: &HeldPath,
) -> Result<HashSet<(u32, u64)>, BackendError> {
    scan_held(target, root, MAX_SCANNED_ENTRIES)
}

fn scan_held(
    target: &NormalizedFileProtectionTarget,
    root: &HeldPath,
    limit: usize,
) -> Result<HashSet<(u32, u64)>, BackendError> {
    let root_fd = open_dir_at(root.handle().as_raw_fd(), c".")
        .map_err(|error| unverifiable(&target.path, Path::new(&target.path), &error))?;
    scan_fd(target, root_fd, limit)
}

#[cfg(test)]
fn scan(
    target: &NormalizedFileProtectionTarget,
    base: &Path,
    limit: usize,
) -> Result<HashSet<(u32, u64)>, BackendError> {
    let c_base = CString::new(base.as_os_str().as_bytes()).map_err(|_| {
        unverifiable(
            &target.path,
            base,
            &io::Error::from(io::ErrorKind::InvalidInput),
        )
    })?;
    let root_fd = open_dir_at(libc::AT_FDCWD, &c_base)
        .map_err(|error| unverifiable(&target.path, base, &error))?;
    scan_fd(target, root_fd, limit)
}

struct DirStream {
    dirp: *mut libc::DIR,
}

impl DirStream {
    fn from_fd(fd: OwnedFd) -> io::Result<Self> {
        let raw_fd = fd.into_raw_fd();
        // SAFETY: `raw_fd` is a valid, open directory file descriptor owned by this call.
        // On success `fdopendir` takes ownership; on failure we close `raw_fd` ourselves.
        let dirp = unsafe { libc::fdopendir(raw_fd) };
        if dirp.is_null() {
            let err = io::Error::last_os_error();
            // SAFETY: `fdopendir` failed so `raw_fd` is still owned by us.
            unsafe {
                libc::close(raw_fd);
            }
            return Err(err);
        }
        Ok(Self { dirp })
    }

    fn as_raw_fd(&self) -> RawFd {
        // SAFETY: `self.dirp` is a valid open `DIR*` stream.
        unsafe { libc::dirfd(self.dirp) }
    }

    fn next_entry(&mut self) -> io::Result<Option<CString>> {
        loop {
            set_errno(0);
            // SAFETY: `self.dirp` is a valid open `DIR*` stream exclusively borrowed by `&mut self`.
            let entry = unsafe { libc::readdir(self.dirp) };
            if entry.is_null() {
                let err = last_errno();
                if err == 0 {
                    return Ok(None);
                }
                return Err(io::Error::from_raw_os_error(err));
            }
            // SAFETY: `readdir` returned a non-null `dirent*` with a NUL-terminated `d_name`.
            let name = unsafe { CStr::from_ptr((*entry).d_name.as_ptr()) };
            if name.to_bytes() == b"." || name.to_bytes() == b".." {
                continue;
            }
            return Ok(Some(name.to_owned()));
        }
    }
}

impl Drop for DirStream {
    fn drop(&mut self) {
        // SAFETY: `self.dirp` was returned by `fdopendir` and has not been closed yet.
        unsafe {
            libc::closedir(self.dirp);
        }
    }
}

fn set_errno(value: libc::c_int) {
    // SAFETY: `__errno_location` returns a valid thread-local pointer to `errno`.
    unsafe {
        *libc::__errno_location() = value;
    }
}

fn last_errno() -> libc::c_int {
    // SAFETY: `__errno_location` returns a valid thread-local pointer to `errno`.
    unsafe { *libc::__errno_location() }
}

fn open_dir_at(dirfd: RawFd, name: &CStr) -> io::Result<OwnedFd> {
    let flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC;
    // SAFETY: `dirfd` is either `AT_FDCWD` or a valid open directory fd, and `name` is NUL-terminated.
    let fd = unsafe { libc::openat(dirfd, name.as_ptr(), flags) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `openat` returned a newly opened, valid file descriptor.
    Ok(unsafe { OwnedFd::from_raw_fd(fd) })
}

fn fstatat_nofollow(dirfd: RawFd, name: &CStr) -> io::Result<libc::stat> {
    let mut stat = MaybeUninit::<libc::stat>::uninit();
    // SAFETY: `dirfd` is a valid open directory fd, `name` is NUL-terminated, and `stat` is valid for writes.
    let rc = unsafe {
        libc::fstatat(
            dirfd,
            name.as_ptr(),
            stat.as_mut_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    if rc != 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: `fstatat` succeeded and initialized `stat`.
    Ok(unsafe { stat.assume_init() })
}

fn scan_fd(
    target: &NormalizedFileProtectionTarget,
    root_fd: OwnedFd,
    limit: usize,
) -> Result<HashSet<(u32, u64)>, BackendError> {
    let mut files = HashSet::new();
    let root_stream = DirStream::from_fd(root_fd)
        .map_err(|error| unverifiable(&target.path, Path::new(&target.path), &error))?;
    let mut stack = vec![(root_stream, PathBuf::from(&target.path))];
    let mut visited = 0usize;

    while let Some((dir, authored)) = stack.last_mut() {
        let name = match dir.next_entry() {
            Ok(Some(name)) => name,
            Ok(None) => {
                stack.pop();
                continue;
            }
            Err(error) => return Err(unverifiable(&target.path, authored, &error)),
        };

        visited += 1;
        if visited > limit {
            return Err(BackendError::CompileFailure(format!(
                "directory-tree protection for {:?} visits more than {limit} entries during preflight; narrow the target or exclude large subtrees",
                target.path
            )));
        }

        let entry_authored = authored.join(OsStr::from_bytes(name.to_bytes()));
        let (exact_excluded, subtree_excluded) = excluded(target, &entry_authored);
        if subtree_excluded {
            continue;
        }

        let dir_fd = dir.as_raw_fd();
        let stat = match fstatat_nofollow(dir_fd, &name) {
            Ok(stat) => stat,
            Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
            Err(error) => return Err(unverifiable(&target.path, &entry_authored, &error)),
        };

        let file_type = stat.st_mode & libc::S_IFMT;
        if file_type == libc::S_IFDIR {
            let child_fd = match open_dir_at(dir_fd, &name) {
                Ok(fd) => fd,
                // A subdirectory removed or swapped to a symlink/non-directory
                // between `fstatat` and `openat` must never be followed.
                Err(error)
                    if matches!(
                        error.raw_os_error(),
                        Some(libc::ENOENT | libc::ENOTDIR | libc::ELOOP)
                    ) =>
                {
                    continue;
                }
                Err(error) => return Err(unverifiable(&target.path, &entry_authored, &error)),
            };
            let child_stream = DirStream::from_fd(child_fd)
                .map_err(|error| unverifiable(&target.path, &entry_authored, &error))?;
            stack.push((child_stream, entry_authored));
        } else if file_type == libc::S_IFREG && !exact_excluded {
            if target.read && stat.st_nlink > 1 {
                return Err(BackendError::CompileFailure(format!(
                    "directory-tree read protection for {:?} cannot cover {:?}: the regular file has {} hard links, and a link outside the protected scope could bypass the protection; remove the extra links or exclude the entry",
                    target.path, entry_authored, stat.st_nlink
                )));
            }
            files.insert((userspace_dev_to_kernel(stat.st_dev), stat.st_ino));
        }
    }
    Ok(files)
}

fn excluded(target: &NormalizedFileProtectionTarget, path: &Path) -> (bool, bool) {
    let mut exact = false;
    for exclusion in &target.exclusions {
        let excluded = Path::new(&exclusion.path);
        match exclusion.kind {
            FileProtectionExclusionKind::DirectorySubtree if path.starts_with(excluded) => {
                return (true, true);
            }
            FileProtectionExclusionKind::ExactEntry if path == excluded => exact = true,
            _ => {}
        }
    }
    (exact, false)
}

fn unverifiable(root: &str, path: &Path, error: &io::Error) -> BackendError {
    BackendError::CompileFailure(format!(
        "directory-tree protection for {root:?} cannot inspect entries under {path:?}: {error}"
    ))
}

#[cfg(test)]
#[path = "file_protection_tree_scan_tests.rs"]
mod tests;
