//! Rooted file IO helpers backed by openat2(RESOLVE_BENEATH|RESOLVE_NO_SYMLINKS).
//!
//! `ns::paths::resolve_path` validates a string path is sandbox-safe AT
//! CHECK TIME, but between the check and the subsequent `fs::*` call an
//! attacker with write access to the mount tree could swap a component
//! for a symlink and escape — e.g. swap `notes/x` for a link to
//! `~/.ssh/id_rsa`, then have the model do `mem_read("notes/x")`.
//!
//! Tier A tools that open file content route through this module: every
//! open targets the mount's `root_fd` (opened once at startup with
//! O_PATH) and the kernel refuses to traverse `..` or any symlink. For
//! tools that don't open file contents (mkdir, remove, list traversal),
//! `assert_no_symlink_traversal` validates the resolved path doesn't
//! cross a symlink before the syscall — best-effort but closes the
//! common-case attack.
//!
//! Linux-only (the parent crate already is). Requires kernel ≥ 5.6 for
//! openat2 + ResolveFlag; AOS ships 6.x.

mod atomic;

pub use atomic::write_atomic;

use std::fs::{File, Metadata};
use std::io::{Read, Write};
use std::os::fd::{AsFd, AsRawFd, BorrowedFd, FromRawFd, OwnedFd};
use std::os::unix::fs::MetadataExt;
use std::path::Path;

use nix::fcntl::{Flock, FlockArg, OFlag, OpenHow, ResolveFlag, open, openat2};
use nix::sys::stat::Mode;

use crate::error::{MemoryError, Result};

/// Sandbox flags applied to every openat2 call: refuse to leave the root
/// (BENEATH) and refuse to follow ANY symlink on the way (NO_SYMLINKS).
fn safe_resolve() -> ResolveFlag {
    ResolveFlag::RESOLVE_BENEATH | ResolveFlag::RESOLVE_NO_SYMLINKS
}

/// Open the mount root for use as the `dirfd` of subsequent openat2
/// calls. `O_PATH` keeps the cost minimal — we don't read through it
/// directly, only resolve children against it.
pub fn open_root(path: &Path) -> Result<OwnedFd> {
    let raw = open(
        path,
        OFlag::O_PATH | OFlag::O_DIRECTORY | OFlag::O_CLOEXEC,
        Mode::empty(),
    )
    .map_err(|e| MemoryError::Other(format!("open root {}: {e}", path.display())))?;
    Ok(unsafe { OwnedFd::from_raw_fd(raw) })
}

/// openat2 itself returns a RawFd (nix 0.29); wrap it in an OwnedFd so
/// the drop closes the descriptor and we don't leak on early return.
fn openat2_owned(root: BorrowedFd<'_>, rel: &Path, how: OpenHow) -> Result<OwnedFd> {
    let raw = openat2(root.as_raw_fd(), rel, how).map_err(|e| translate_open_error(rel, e))?;
    Ok(unsafe { OwnedFd::from_raw_fd(raw) })
}

/// Resolve `rel` against `root` with sandbox flags, opening for the
/// requested access. The returned `File` borrows nothing from `root`;
/// dropping it closes the underlying fd.
pub(crate) fn open_in_root(
    root: BorrowedFd<'_>,
    rel: &Path,
    flags: OFlag,
    mode: Mode,
) -> Result<File> {
    let how = OpenHow::new()
        .flags(flags | OFlag::O_CLOEXEC)
        .mode(mode)
        .resolve(safe_resolve());
    let owned = openat2_owned(root, rel, how)?;
    Ok(File::from(owned))
}

/// Use a fresh open file description per operation so same-process callers
/// also contend. Never unlink this file while a mount is in use.
pub(crate) fn open_restore_lock(root: BorrowedFd<'_>, meta_dir: &Path) -> Result<File> {
    let rel = meta_dir.join(".restore.lock");
    let file = open_in_root(
        root,
        &rel,
        OFlag::O_RDWR | OFlag::O_CREAT | OFlag::O_NONBLOCK,
        Mode::from_bits_truncate(0o600),
    )?;
    if !file.metadata()?.is_file() {
        return Err(MemoryError::InvalidArgument(format!(
            "snapshot restore lock is not a regular file: {}",
            rel.display()
        )));
    }
    Ok(file)
}

/// File writers may overlap each other, but not a restore or reclaim.
/// Contention returns a retryable error without waiting for the holder.
pub(crate) fn guard_file_write(root: BorrowedFd<'_>, meta_dir: &Path) -> Result<Flock<File>> {
    let file = open_restore_lock(root, meta_dir)?;
    Flock::lock(file, FlockArg::LockSharedNonblock).map_err(|(_, error)| {
        if error == nix::errno::Errno::EWOULDBLOCK {
            MemoryError::Other("snapshot restore or reclaim in progress; retry the write".into())
        } else {
            MemoryError::Other(format!("lock memory write: {error}"))
        }
    })
}

fn translate_open_error(rel: &Path, e: nix::errno::Errno) -> MemoryError {
    use nix::errno::Errno;
    match e {
        Errno::ENOENT => MemoryError::NotFound(rel.display().to_string()),
        Errno::EEXIST => MemoryError::AlreadyExists(rel.display().to_string()),
        // ELOOP / EXDEV / E2BIG are what the kernel uses to signal a
        // resolve constraint was hit (symlink, mount crossing, etc).
        // Map them to PathOutsideMount so the caller's audit log makes
        // the security intent obvious.
        Errno::ELOOP | Errno::EXDEV => MemoryError::PathOutsideMount(rel.display().to_string()),
        other => MemoryError::Other(format!("openat2 {}: {other}", rel.display())),
    }
}

pub fn read_to_string(root: BorrowedFd<'_>, rel: &Path) -> Result<String> {
    let mut f = open_in_root(root, rel, OFlag::O_RDONLY, Mode::empty())?;
    let mut s = String::new();
    f.read_to_string(&mut s)?;
    Ok(s)
}

/// Open a file for streaming read. Used by grep so we can iterate lines
/// without buffering the whole file.
pub fn open_read(root: BorrowedFd<'_>, rel: &Path) -> Result<File> {
    open_in_root(root, rel, OFlag::O_RDONLY, Mode::empty())
}

/// Write the file's full content. Creates if missing; truncates if
/// present. Use `write_create_new` when `overwrite=false` semantics are
/// required.
pub fn write(root: BorrowedFd<'_>, rel: &Path, content: &[u8]) -> Result<u64> {
    let mut f = open_in_root(
        root,
        rel,
        OFlag::O_WRONLY | OFlag::O_CREAT | OFlag::O_TRUNC,
        Mode::from_bits_truncate(0o644),
    )?;
    f.write_all(content)?;
    f.flush()?;
    Ok(content.len() as u64)
}

/// Write only if the file doesn't exist; fails with `AlreadyExists`
/// otherwise. This is the create-new semantic mem_write wants when
/// `overwrite=false`.
///
/// On a write or flush error, remove the incomplete file so the caller can
/// retry. If cleanup also fails, report both errors. This does not make
/// writes atomically visible or clean up after process termination.
pub fn write_create_new(root: BorrowedFd<'_>, rel: &Path, content: &[u8]) -> Result<u64> {
    // Hold the parent through cleanup: an ordinary directory rename must not
    // redirect removal to a different tree at the former parent pathname.
    let parent_path = rel
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let name = rel.file_name().ok_or_else(|| {
        MemoryError::InvalidArgument(format!("'{}' has no file name", rel.display()))
    })?;
    // Splitting off the leaf must not turn `new/` or `new/.` into a file
    // creation: these spellings require a directory in the original path.
    if rel
        .as_os_str()
        .as_encoded_bytes()
        .rsplit(|b| *b == b'/')
        .next()
        != Some(name.as_encoded_bytes())
    {
        return Err(MemoryError::InvalidArgument(format!(
            "'{}' does not end in a file name",
            rel.display()
        )));
    }
    let name = Path::new(name);
    let parent = open_in_root(
        root,
        parent_path,
        OFlag::O_PATH | OFlag::O_DIRECTORY,
        Mode::empty(),
    )?;
    let mut f = open_in_root(
        parent.as_fd(),
        name,
        OFlag::O_WRONLY | OFlag::O_CREAT | OFlag::O_EXCL,
        Mode::from_bits_truncate(0o644),
    )?;
    if let Err(error) = f.write_all(content).and_then(|()| f.flush()) {
        if let Err(cleanup) = remove_failed_creation(&parent, name, &f) {
            return Err(MemoryError::Other(format!(
                "create '{}': {error}; removing incomplete file failed: {cleanup}",
                rel.display()
            )));
        }
        return Err(MemoryError::Io(error));
    }
    Ok(content.len() as u64)
}

fn remove_failed_creation(parent: &File, name: &Path, created: &File) -> Result<()> {
    use nix::errno::Errno;
    use nix::fcntl::AtFlags;
    use nix::unistd::{UnlinkatFlags, unlinkat};

    let stat =
        match nix::sys::stat::fstatat(Some(parent.as_raw_fd()), name, AtFlags::AT_SYMLINK_NOFOLLOW)
        {
            Ok(stat) => stat,
            Err(Errno::ENOENT) => return Ok(()),
            Err(error) => return Err(error.into()),
        };
    let metadata = created.metadata()?;
    // A destination already replaced by another operation is no longer ours.
    // This check is best effort; callers still need to serialize external
    // renames of the same leaf against writes and their failure cleanup.
    if stat.st_dev != metadata.dev() || stat.st_ino != metadata.ino() {
        return Ok(());
    }
    match unlinkat(Some(parent.as_raw_fd()), name, UnlinkatFlags::NoRemoveDir) {
        Ok(()) | Err(Errno::ENOENT) => Ok(()),
        Err(error) => Err(error.into()),
    }
}

#[cfg(test)]
mod create_cleanup_tests;

pub fn append(root: BorrowedFd<'_>, rel: &Path, content: &[u8]) -> Result<u64> {
    let mut f = open_in_root(
        root,
        rel,
        OFlag::O_WRONLY | OFlag::O_CREAT | OFlag::O_APPEND,
        Mode::from_bits_truncate(0o644),
    )?;
    f.write_all(content)?;
    f.flush()?;
    Ok(content.len() as u64)
}

/// `stat`-equivalent that refuses to traverse symlinks. Returns
/// `NotFound` if the path doesn't exist, `PathOutsideMount` if a
/// component is a symlink.
pub fn metadata(root: BorrowedFd<'_>, rel: &Path) -> Result<Metadata> {
    let how = OpenHow::new()
        .flags(OFlag::O_PATH | OFlag::O_CLOEXEC)
        .resolve(safe_resolve());
    let owned = openat2_owned(root, rel, how)?;
    let f = File::from(owned);
    Ok(f.metadata()?)
}

pub fn exists(root: BorrowedFd<'_>, rel: &Path) -> bool {
    metadata(root, rel).is_ok()
}

/// Reject paths under a `.git/` directory at the mount root. Git internal
/// files (HEAD, refs, COMMIT_EDITMSG, logs/) are OS-managed, not user
/// memory, and must be excluded from indexing and context assembly just
/// like the `.anolisa/` meta dir. Shared by the index worker and
/// `memory_get_context` so the reserved-path set stays consistent.
pub fn is_under_git(path: &Path, root: &Path) -> bool {
    path.strip_prefix(root)
        .ok()
        .and_then(|rel| rel.components().next())
        .map(|c| c.as_os_str() == ".git")
        .unwrap_or(false)
}

/// Probe a path to confirm no symlink lies anywhere on the resolution
/// path. Used by `mkdir` / `remove` (which still go through `std::fs`
/// because openat2 has no recursive-rm primitive) to short-circuit
/// symlink attacks before they reach the unsandboxed syscall.
///
/// If the path doesn't exist yet, walks the longest existing prefix.
pub fn assert_no_symlink_traversal(root: BorrowedFd<'_>, rel: &Path) -> Result<()> {
    use std::path::Component;

    let mut probe = std::path::PathBuf::new();
    for comp in rel.components() {
        let seg = match comp {
            Component::Normal(s) => s,
            _ => return Err(MemoryError::PathOutsideMount(rel.display().to_string())),
        };
        probe.push(seg);
        let how = OpenHow::new()
            .flags(OFlag::O_PATH | OFlag::O_CLOEXEC)
            .resolve(safe_resolve());
        match openat2(root.as_raw_fd(), probe.as_path(), how) {
            Ok(raw_fd) => {
                // Wrap so Drop closes the path fd before next iter.
                let _owned = unsafe { OwnedFd::from_raw_fd(raw_fd) };
            }
            Err(nix::errno::Errno::ENOENT) => {
                // This component doesn't exist — the rest of the path is
                // therefore "fresh", nothing more to validate.
                return Ok(());
            }
            Err(e) => return Err(translate_open_error(&probe, e)),
        }
    }
    Ok(())
}

/// Anchor a relative path's parent directory via `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS)`
/// and unlink the final component via `unlinkat`, preventing TOCTOU symlink swaps
/// on the parent or leaf.
fn unlink_in_root(
    root: BorrowedFd<'_>,
    rel: &Path,
    flags: nix::unistd::UnlinkatFlags,
) -> Result<()> {
    use nix::errno::Errno;
    use nix::fcntl::AtFlags;
    use nix::unistd::{UnlinkatFlags, unlinkat};

    let parent_path = rel
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let name = rel.file_name().ok_or_else(|| {
        MemoryError::InvalidArgument(format!("'{}' has no leaf name", rel.display()))
    })?;
    let parent = open_in_root(
        root,
        parent_path,
        OFlag::O_PATH | OFlag::O_DIRECTORY,
        Mode::empty(),
    )?;
    if matches!(flags, UnlinkatFlags::NoRemoveDir) {
        let stat =
            nix::sys::stat::fstatat(Some(parent.as_raw_fd()), name, AtFlags::AT_SYMLINK_NOFOLLOW)
                .map_err(|e| match e {
                Errno::ENOENT => MemoryError::NotFound(rel.display().to_string()),
                other => MemoryError::Other(format!("fstatat {}: {other}", rel.display())),
            })?;
        if (stat.st_mode & nix::libc::S_IFMT) == nix::libc::S_IFLNK {
            return Err(MemoryError::PathOutsideMount(rel.display().to_string()));
        }
    }
    unlinkat(Some(parent.as_raw_fd()), name, flags).map_err(|e| match e {
        Errno::ENOENT => MemoryError::NotFound(rel.display().to_string()),
        other => MemoryError::Io(std::io::Error::from(other)),
    })
}

/// Remove a single file anchored to `root`, refusing symlink traversal on any
/// parent component or a symlink leaf.
pub fn remove_file_safe(root: BorrowedFd<'_>, rel: &Path) -> Result<()> {
    unlink_in_root(root, rel, nix::unistd::UnlinkatFlags::NoRemoveDir)
}

/// Create `rel` and any missing parent directories anchored to `root` via
/// `mkdirat` + `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS)`.
///
/// Unlike `std::fs::create_dir_all`, this never resolves through an unanchored
/// pathname or traverses symlinks even under concurrent directory swaps.
pub fn create_dir_all_safe(root: BorrowedFd<'_>, rel: &Path) -> Result<()> {
    use nix::errno::Errno;
    use std::path::Component;

    let mut cur: Option<OwnedFd> = None;
    let mut traversed = std::path::PathBuf::new();
    for comp in rel.components() {
        let seg = match comp {
            Component::Normal(s) => s,
            _ => return Err(MemoryError::PathOutsideMount(rel.display().to_string())),
        };
        traversed.push(seg);
        let dir_fd = match cur.as_ref() {
            Some(fd) => fd.as_fd(),
            None => root,
        };
        let c_seg =
            std::ffi::CString::new(std::os::unix::ffi::OsStrExt::as_bytes(seg)).map_err(|_| {
                MemoryError::InvalidArgument(format!("interior NUL in '{}'", rel.display()))
            })?;
        let rc = unsafe { nix::libc::mkdirat(dir_fd.as_raw_fd(), c_seg.as_ptr(), 0o755) };
        if rc != 0 {
            let err = std::io::Error::last_os_error();
            if err.raw_os_error() != Some(nix::libc::EEXIST) {
                return Err(MemoryError::Io(err));
            }
        }
        let how = OpenHow::new()
            .flags(OFlag::O_PATH | OFlag::O_DIRECTORY | OFlag::O_CLOEXEC)
            .resolve(safe_resolve());
        match openat2(dir_fd.as_raw_fd(), Path::new(seg), how) {
            Ok(raw_fd) => {
                cur = Some(unsafe { OwnedFd::from_raw_fd(raw_fd) });
            }
            Err(Errno::ENOTDIR) => {
                return Err(MemoryError::InvalidArgument(format!(
                    "'{}' is a regular file",
                    traversed.display()
                )));
            }
            Err(e) => return Err(translate_open_error(&traversed, e)),
        }
    }
    Ok(())
}

/// Recursively remove a directory, refusing to follow any symlink found
/// inside it. `std::fs::remove_dir_all` follows symlinks, which means a
/// symlink inside the target dir pointing outside the mount would destroy
/// the link target. This function instead:
/// 1. Walks directory contents using `openat2` (RESOLVE_BENEATH) to open
///    each entry, so symlink traversal is blocked at kernel level.
/// 2. For each entry, checks if it's a symlink → reject with `PathOutsideMount`.
/// 3. Removes files and subdirectories via `unlinkat` anchored to the held
///    parent directory descriptor.
/// 4. Finally removes the now-empty top-level directory via anchored `unlinkat`.
pub fn remove_dir_all_safe(root: BorrowedFd<'_>, rel: &Path, abs: &Path) -> Result<()> {
    remove_dir_all_recursive(root, rel, abs, false)?;
    unlink_in_root(root, rel, nix::unistd::UnlinkatFlags::RemoveDir)
}

/// Remove restore-owned staging, temporarily granting owner write/search on readable
/// directories. Call only for disposable staging, never retained trash or live
/// user content. Restore directory modes even if recursive deletion fails.
pub(crate) fn remove_restore_staging(root: BorrowedFd<'_>, rel: &Path, abs: &Path) -> Result<()> {
    remove_dir_all_recursive(root, rel, abs, true)?;
    unlink_in_root(root, rel, nix::unistd::UnlinkatFlags::RemoveDir)
}

/// Precondition invariant: no symlink should exist inside the mount at
/// any time. The model has no symlink creation primitive, and any path
/// capable of introducing symlinks (snapshot restore, git checkout) must
/// filter them at its own entry point before content reaches the mount.
///
/// TOCTOU hardening: dirent enumeration is anchored to a kernel fd from
/// `openat2` (RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS) — never the absolute
/// path — so symlink swaps between probe and removal are impossible.
/// `fdopendir` lists names; `fstatat(parent_fd, name, AT_SYMLINK_NOFOLLOW)`
/// classifies each entry without traversing symlinks; `unlinkat` removes
/// by parent-fd + name with no path re-resolution.
fn remove_dir_all_recursive(
    root: BorrowedFd<'_>,
    rel: &Path,
    abs: &Path,
    staging: bool,
) -> Result<()> {
    use std::os::unix::ffi::OsStrExt;

    // Open the parent directory as O_RDONLY so we can fdopendir it.
    // O_PATH cannot be used as the dirfd of fdopendir(3) on Linux.
    let parent_how = OpenHow::new()
        .flags(OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_CLOEXEC)
        .resolve(safe_resolve());
    let parent_fd = openat2_owned(root, rel, parent_how)?;

    // chmod the held inode rather than a re-resolved path. This permission
    // exception belongs only to disposable restore staging; ordinary removal
    // still observes the user's read-only modes.
    use nix::sys::stat::{Mode, fchmod, fstat};
    let original = if staging {
        Some(
            fstat(parent_fd.as_raw_fd())
                .map_err(|e| {
                    MemoryError::Other(format!("read restore staging mode {}: {e}", rel.display()))
                })?
                .st_mode
                & 0o7777,
        )
    } else {
        None
    };
    let restore_mode = original.filter(|mode| mode & 0o300 != 0o300);
    if let Some(mode) = restore_mode {
        fchmod(
            parent_fd.as_raw_fd(),
            Mode::from_bits_truncate(mode | 0o300),
        )
        .map_err(|e| {
            MemoryError::Other(format!(
                "make restore staging {} removable: {e}",
                rel.display()
            ))
        })?;
    }
    let result = (|| {
        // Snapshot dirents into a Vec so we can drop the Dir handle (and its
        // dirent buffer) before recursing. Without this, deep trees keep one
        // Dir open per stack frame and can exhaust RLIMIT_NOFILE.
        let entries: Vec<(std::ffi::OsString, nix::libc::mode_t)> = {
            // fdopendir consumes the fd, so dup it: we still need parent_fd
            // as the anchor for fstatat / unlinkat below.
            let dir_fd = parent_fd
                .try_clone()
                .map_err(|e| MemoryError::Other(format!("dup parent fd {}: {e}", rel.display())))?;
            let mut dir = nix::dir::Dir::from(dir_fd)
                .map_err(|e| MemoryError::Other(format!("fdopendir {}: {e}", rel.display())))?;

            let mut out = Vec::new();
            for entry_res in dir.iter() {
                let entry = entry_res
                    .map_err(|e| MemoryError::Other(format!("readdir {}: {e}", rel.display())))?;
                let name_bytes = entry.file_name().to_bytes();
                if name_bytes == b"." || name_bytes == b".." {
                    continue;
                }
                let name_os = std::ffi::OsStr::from_bytes(name_bytes).to_os_string();

                // Classify via fstatat anchored at parent_fd, never via path.
                // AT_SYMLINK_NOFOLLOW: lstat semantics — never traverses a link.
                let stat = nix::sys::stat::fstatat(
                    Some(parent_fd.as_raw_fd()),
                    name_os.as_os_str(),
                    nix::fcntl::AtFlags::AT_SYMLINK_NOFOLLOW,
                )
                .map_err(|e| {
                    MemoryError::Other(format!("fstatat {}: {e}", rel.join(&name_os).display()))
                })?;
                out.push((name_os, stat.st_mode));
            }
            out
            // `dir` drops here, releasing the dup'd fd before we recurse.
        };

        for (name_os, mode) in entries {
            let child_rel = rel.join(&name_os);
            let ifmt = mode & nix::libc::S_IFMT;

            if ifmt == nix::libc::S_IFLNK {
                return Err(MemoryError::PathOutsideMount(
                    child_rel.display().to_string(),
                ));
            }
            if ifmt == nix::libc::S_IFDIR {
                let child_abs = abs.join(&name_os);
                remove_dir_all_recursive(root, &child_rel, &child_abs, staging)?;
                nix::unistd::unlinkat(
                    Some(parent_fd.as_raw_fd()),
                    name_os.as_os_str(),
                    nix::unistd::UnlinkatFlags::RemoveDir,
                )
                .map_err(|e| {
                    MemoryError::Other(format!("unlinkat dir {}: {e}", child_rel.display()))
                })?;
            } else {
                nix::unistd::unlinkat(
                    Some(parent_fd.as_raw_fd()),
                    name_os.as_os_str(),
                    nix::unistd::UnlinkatFlags::NoRemoveDir,
                )
                .map_err(|e| {
                    MemoryError::Other(format!("unlinkat file {}: {e}", child_rel.display()))
                })?;
            }
        }
        Ok(())
    })();
    if let Some(mode) = restore_mode {
        fchmod(parent_fd.as_raw_fd(), Mode::from_bits_truncate(mode)).map_err(|e| {
            MemoryError::Other(format!(
                "restore staging mode {} after cleanup ({result:?}): {e}",
                rel.display()
            ))
        })?;
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::fd::AsFd;
    use std::os::unix::fs::symlink;
    use tempfile::tempdir;

    #[test]
    fn read_write_roundtrip() {
        let tmp = tempdir().unwrap();
        let root = open_root(tmp.path()).unwrap();
        write(root.as_fd(), Path::new("a.md"), b"hello").unwrap();
        assert_eq!(
            read_to_string(root.as_fd(), Path::new("a.md")).unwrap(),
            "hello"
        );
    }

    #[test]
    fn write_create_new_refuses_existing() {
        let tmp = tempdir().unwrap();
        let root = open_root(tmp.path()).unwrap();
        write_create_new(root.as_fd(), Path::new("a.md"), b"v1").unwrap();
        let err = write_create_new(root.as_fd(), Path::new("a.md"), b"v2").unwrap_err();
        assert!(matches!(err, MemoryError::AlreadyExists(_)));
    }

    #[test]
    fn read_refuses_symlink_target() {
        let tmp = tempdir().unwrap();
        let outside = tempdir().unwrap();
        let secret = outside.path().join("secret.txt");
        std::fs::write(&secret, "TOP_SECRET").unwrap();

        let root = open_root(tmp.path()).unwrap();
        symlink(&secret, tmp.path().join("leak")).unwrap();

        let err = read_to_string(root.as_fd(), Path::new("leak")).unwrap_err();
        assert!(
            matches!(err, MemoryError::PathOutsideMount(_)),
            "expected PathOutsideMount, got {err:?}"
        );
    }

    #[test]
    fn write_refuses_symlink_parent() {
        let tmp = tempdir().unwrap();
        let outside = tempdir().unwrap();
        std::fs::create_dir(outside.path().join("victim")).unwrap();

        let root = open_root(tmp.path()).unwrap();
        symlink(outside.path().join("victim"), tmp.path().join("dir")).unwrap();

        let err = write(root.as_fd(), Path::new("dir/file.md"), b"escape").unwrap_err();
        assert!(matches!(err, MemoryError::PathOutsideMount(_)));
    }

    #[test]
    fn parent_dotdot_is_refused() {
        let tmp = tempdir().unwrap();
        let root = open_root(tmp.path()).unwrap();
        // openat2 with BENEATH refuses any path containing `..`.
        let err = read_to_string(root.as_fd(), Path::new("../etc/passwd")).unwrap_err();
        assert!(
            matches!(
                err,
                MemoryError::PathOutsideMount(_) | MemoryError::Other(_)
            ),
            "got {err:?}"
        );
    }

    #[test]
    fn assert_no_symlink_traversal_passes_for_normal_paths() {
        let tmp = tempdir().unwrap();
        let root = open_root(tmp.path()).unwrap();
        std::fs::create_dir(tmp.path().join("notes")).unwrap();
        std::fs::write(tmp.path().join("notes/x.md"), "x").unwrap();
        assert!(assert_no_symlink_traversal(root.as_fd(), Path::new("notes/x.md")).is_ok());
        // Non-existing leaf is OK (mkdir/write target before creation).
        assert!(assert_no_symlink_traversal(root.as_fd(), Path::new("notes/new.md")).is_ok());
    }

    #[test]
    fn assert_no_symlink_traversal_catches_symlink_dir() {
        let tmp = tempdir().unwrap();
        let outside = tempdir().unwrap();
        symlink(outside.path(), tmp.path().join("link")).unwrap();
        let root = open_root(tmp.path()).unwrap();
        let err = assert_no_symlink_traversal(root.as_fd(), Path::new("link/file.md")).unwrap_err();
        assert!(matches!(err, MemoryError::PathOutsideMount(_)));
    }

    #[test]
    fn staging_cleanup_restores_modes_on_error_and_keeps_ordinary_removal_strict() {
        use std::os::unix::fs::PermissionsExt;
        if nix::unistd::geteuid().is_root() {
            return;
        }
        for mode in [0o500, 0o444, 0o644] {
            let tmp = tempdir().unwrap();
            let outside = tempdir().unwrap();
            let root = open_root(tmp.path()).unwrap();
            let ordinary = tmp.path().join("ordinary");
            let staging = tmp.path().join("staging");
            std::fs::create_dir(&ordinary).unwrap();
            std::fs::create_dir(&staging).unwrap();
            std::fs::write(ordinary.join("keep.md"), "keep").unwrap();
            std::fs::write(outside.path().join("keep.md"), "outside").unwrap();
            symlink(outside.path(), staging.join("link")).unwrap();
            for directory in [&ordinary, &staging] {
                std::fs::set_permissions(directory, std::fs::Permissions::from_mode(mode)).unwrap();
            }
            let ordinary_result =
                remove_dir_all_safe(root.as_fd(), Path::new("ordinary"), &ordinary);
            let staging_result =
                remove_restore_staging(root.as_fd(), Path::new("staging"), &staging);
            let restored_mode = std::fs::metadata(&staging).unwrap().permissions().mode() & 0o777;
            for directory in [&ordinary, &staging] {
                std::fs::set_permissions(directory, std::fs::Permissions::from_mode(0o700))
                    .unwrap();
            }
            assert!(ordinary_result.is_err());
            assert!(matches!(
                staging_result,
                Err(MemoryError::PathOutsideMount(_))
            ));
            assert_eq!(restored_mode, mode);
            assert_eq!(
                std::fs::read_to_string(ordinary.join("keep.md")).unwrap(),
                "keep"
            );
            assert_eq!(
                std::fs::read_to_string(outside.path().join("keep.md")).unwrap(),
                "outside"
            );
        }
    }

    #[test]
    fn create_dir_all_safe_handles_nested_idempotent_file_and_symlink() {
        let tmp = tempdir().unwrap();
        let outside = tempdir().unwrap();
        let root = open_root(tmp.path()).unwrap();

        create_dir_all_safe(root.as_fd(), Path::new("a/b/c")).unwrap();
        assert!(tmp.path().join("a/b/c").is_dir());
        // Idempotent when already existing.
        create_dir_all_safe(root.as_fd(), Path::new("a/b/c")).unwrap();

        // Regular file in the path returns InvalidArgument.
        write(root.as_fd(), Path::new("a/file.md"), b"x").unwrap();
        let err = create_dir_all_safe(root.as_fd(), Path::new("a/file.md/sub")).unwrap_err();
        assert!(matches!(err, MemoryError::InvalidArgument(_)));

        // Symlink component returns PathOutsideMount without creating outside dirs.
        symlink(outside.path(), tmp.path().join("link")).unwrap();
        let err = create_dir_all_safe(root.as_fd(), Path::new("link/escaped")).unwrap_err();
        assert!(matches!(err, MemoryError::PathOutsideMount(_)));
        assert!(!outside.path().join("escaped").exists());
    }

    #[test]
    fn remove_file_safe_and_dir_all_safe_anchor_to_root() {
        let tmp = tempdir().unwrap();
        let outside = tempdir().unwrap();
        let secret = outside.path().join("secret.txt");
        std::fs::write(&secret, "keep").unwrap();
        let root = open_root(tmp.path()).unwrap();

        create_dir_all_safe(root.as_fd(), Path::new("sub/deep")).unwrap();
        write(root.as_fd(), Path::new("sub/deep/f.md"), b"data").unwrap();
        remove_file_safe(root.as_fd(), Path::new("sub/deep/f.md")).unwrap();
        assert!(!tmp.path().join("sub/deep/f.md").exists());

        // Symlink leaf is rejected without touching target.
        symlink(&secret, tmp.path().join("sub/link.md")).unwrap();
        let err = remove_file_safe(root.as_fd(), Path::new("sub/link.md")).unwrap_err();
        assert!(matches!(err, MemoryError::PathOutsideMount(_)));
        assert!(secret.exists());
        std::fs::remove_file(tmp.path().join("sub/link.md")).unwrap();

        // Anchored recursive directory removal removes nested tree and top-level dir.
        remove_dir_all_safe(root.as_fd(), Path::new("sub"), &tmp.path().join("sub")).unwrap();
        assert!(!tmp.path().join("sub").exists());
    }
}
