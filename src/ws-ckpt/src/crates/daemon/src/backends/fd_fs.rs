use std::ffi::{CStr, OsStr, OsString};
use std::os::fd::{AsFd, AsRawFd, BorrowedFd, FromRawFd, IntoRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::path::{Component, Path};

use anyhow::{bail, Context, Result};
use nix::errno::Errno;
use nix::fcntl::{open, openat, renameat2, AtFlags, OFlag, RenameFlags};
use nix::sys::stat::{fchmod, fstat, fstatat, Mode, SFlag};
use nix::unistd::{dup, unlinkat, UnlinkatFlags};

pub(crate) const MAX_HANDLE_SZ: usize = 128;
pub(crate) const FILEID_ROOT: libc::c_int = 0;
pub(crate) const FILEID_INVALID: libc::c_int = 0xff;

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct FileHandle {
    pub(crate) handle_type: i32,
    pub(crate) bytes: Vec<u8>,
}

#[derive(Clone, Debug)]
pub(crate) struct DirIdentity {
    pub(crate) dev: u64,
    pub(crate) ino: u64,
    pub(crate) handle: Option<FileHandle>,
}

#[repr(C)]
struct RawFileHandle {
    handle_bytes: libc::c_uint,
    handle_type: libc::c_int,
    f_handle: [u8; MAX_HANDLE_SZ],
}

/// Query the kernel exportfs file handle for an open directory descriptor via
/// `name_to_handle_at(..., AT_EMPTY_PATH)` so recycled inodes produce distinct
/// identities on filesystems that support export handles.
pub(crate) fn dir_file_handle_fd(raw_fd: libc::c_int) -> Option<FileHandle> {
    let mut raw = RawFileHandle {
        handle_bytes: MAX_HANDLE_SZ as libc::c_uint,
        handle_type: 0,
        f_handle: [0u8; MAX_HANDLE_SZ],
    };
    let mut mount_id: libc::c_int = 0;
    // SAFETY: `raw_fd` is a valid open file descriptor, `c""` is NUL-terminated,
    // `raw.handle_bytes` matches `raw.f_handle.len()`, and `mount_id` is a valid
    // out-pointer.
    let rc = unsafe {
        libc::syscall(
            libc::SYS_name_to_handle_at,
            raw_fd,
            c"".as_ptr(),
            &mut raw as *mut RawFileHandle,
            &mut mount_id as *mut libc::c_int,
            libc::AT_EMPTY_PATH,
        )
    };
    if rc != 0 {
        return None;
    }
    let len = raw.handle_bytes as usize;
    if len == 0
        || len > MAX_HANDLE_SZ
        || raw.handle_type == FILEID_ROOT
        || raw.handle_type == FILEID_INVALID
    {
        return None;
    }
    Some(FileHandle {
        handle_type: raw.handle_type,
        bytes: raw.f_handle[..len].to_vec(),
    })
}

pub(crate) fn dir_identity_from_fd(fd: BorrowedFd<'_>) -> std::io::Result<DirIdentity> {
    let st = fstat(fd.as_raw_fd()).map_err(std::io::Error::from)?;
    if !SFlag::from_bits_truncate(st.st_mode).contains(SFlag::S_IFDIR) {
        return Err(std::io::Error::from_raw_os_error(libc::ENOTDIR));
    }
    let handle = dir_file_handle_fd(fd.as_raw_fd());
    Ok(DirIdentity {
        dev: st.st_dev,
        ino: st.st_ino,
        handle,
    })
}

pub(crate) fn dir_identity_matches(current: &DirIdentity, expected: &DirIdentity) -> bool {
    if current.dev != expected.dev || current.ino != expected.ino {
        return false;
    }
    match (&expected.handle, &current.handle) {
        (Some(exp), Some(cur)) => exp == cur,
        (None, None) => true,
        _ => false,
    }
}

/// Walk an absolute directory path from `/` opening each component with
/// `O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC`. Rejects relative paths,
/// `..` segments, and any symlink or non-directory ancestor.
pub(crate) fn open_nofollow_dir(path: &Path) -> Result<OwnedFd> {
    if !path.is_absolute() {
        bail!("workspace parent path {path:?} must be absolute");
    }
    let root_raw = open(
        "/",
        OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_CLOEXEC,
        Mode::empty(),
    )
    .with_context(|| format!("failed to open root directory while validating {path:?}"))?;
    // SAFETY: `open` just returned a newly created owned file descriptor.
    let mut cur = unsafe { OwnedFd::from_raw_fd(root_raw) };

    for component in path.components() {
        match component {
            Component::RootDir | Component::CurDir => {}
            Component::ParentDir => {
                bail!("workspace parent path {path:?} must not contain '..'");
            }
            Component::Prefix(_) => {
                bail!("unsupported prefix in workspace parent path {path:?}");
            }
            Component::Normal(seg) => {
                let next_raw = openat(
                    Some(cur.as_raw_fd()),
                    seg,
                    OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
                    Mode::empty(),
                )
                .map_err(|e| match e {
                    Errno::ELOOP => anyhow::anyhow!(
                        "refusing to follow symlink component {seg:?} in parent path {path:?}"
                    ),
                    Errno::ENOTDIR => {
                        let is_symlink = fstatat(
                            Some(cur.as_raw_fd()),
                            seg,
                            AtFlags::AT_SYMLINK_NOFOLLOW,
                        )
                        .is_ok_and(|st| {
                            SFlag::from_bits_truncate(st.st_mode).contains(SFlag::S_IFLNK)
                        });
                        if is_symlink {
                            anyhow::anyhow!(
                                "refusing to follow symlink component {seg:?} in parent path {path:?}"
                            )
                        } else {
                            anyhow::anyhow!(
                                "non-directory component {seg:?} in parent path {path:?}"
                            )
                        }
                    }
                    other => anyhow::Error::new(other).context(format!(
                        "failed to open directory component {seg:?} in parent path {path:?}"
                    )),
                })?;
                // SAFETY: `openat` just returned a newly created owned file descriptor.
                cur = unsafe { OwnedFd::from_raw_fd(next_raw) };
            }
        }
    }
    Ok(cur)
}

/// Read directory entries `(name, d_type)` from an owned directory descriptor
/// using `fdopendir` / `readdir`, closing the stream on drop without touching
/// any path strings.
pub(crate) fn read_dir_entries_fd(dir_fd: OwnedFd) -> std::io::Result<Vec<(OsString, u8)>> {
    struct DirGuard(*mut libc::DIR);
    impl Drop for DirGuard {
        fn drop(&mut self) {
            if !self.0.is_null() {
                // SAFETY: `self.0` was returned by `fdopendir` and has not been closed yet.
                unsafe {
                    libc::closedir(self.0);
                }
            }
        }
    }

    let raw_fd = dir_fd.into_raw_fd();
    // SAFETY: `raw_fd` is a valid owned directory descriptor; on success
    // `fdopendir` takes ownership and `DirGuard::drop` closes it.
    let dir_ptr = unsafe { libc::fdopendir(raw_fd) };
    if dir_ptr.is_null() {
        let err = std::io::Error::last_os_error();
        // SAFETY: `fdopendir` failed, so we still own `raw_fd`.
        unsafe {
            libc::close(raw_fd);
        }
        return Err(err);
    }
    let guard = DirGuard(dir_ptr);
    let mut entries = Vec::new();
    loop {
        // SAFETY: clearing errno before `readdir` distinguishes EOF from error.
        unsafe {
            *libc::__errno_location() = 0;
        }
        // SAFETY: `guard.0` is a valid open `DIR *`.
        let entry = unsafe { libc::readdir(guard.0) };
        if entry.is_null() {
            let err = std::io::Error::last_os_error();
            if err.raw_os_error() == Some(0) {
                break;
            }
            return Err(err);
        }
        // SAFETY: `entry` is non-null and `d_name` is NUL-terminated.
        let (name_bytes, d_type) = unsafe {
            let cstr = CStr::from_ptr((*entry).d_name.as_ptr());
            (cstr.to_bytes(), (*entry).d_type)
        };
        if name_bytes == b"." || name_bytes == b".." {
            continue;
        }
        entries.push((OsStr::from_bytes(name_bytes).to_os_string(), d_type));
    }
    Ok(entries)
}

/// Recursively remove all entries inside an already-opened directory descriptor
/// using only `openat(O_DIRECTORY | O_NOFOLLOW)` and `unlinkat`, never
/// following symlinks and never reopening the root directory by name.
pub(crate) fn remove_dir_contents_fd(dir_fd: BorrowedFd<'_>) -> std::io::Result<()> {
    let st = fstat(dir_fd.as_raw_fd()).map_err(std::io::Error::from)?;
    let mode_bits = st.st_mode & 0o7777;
    if mode_bits & 0o700 != 0o700 {
        let _ = fchmod(
            dir_fd.as_raw_fd(),
            Mode::from_bits_truncate(mode_bits | 0o700),
        );
    }
    let dup_raw = dup(dir_fd.as_raw_fd()).map_err(std::io::Error::from)?;
    // SAFETY: `dup` just returned a newly created owned file descriptor.
    let dup_fd = unsafe { OwnedFd::from_raw_fd(dup_raw) };
    let entries = read_dir_entries_fd(dup_fd)?;
    for (child_name, d_type) in entries {
        if d_type == libc::DT_DIR {
            remove_dir_all_at(dir_fd, &child_name)?;
        } else {
            match unlinkat(
                Some(dir_fd.as_raw_fd()),
                child_name.as_os_str(),
                UnlinkatFlags::NoRemoveDir,
            ) {
                Ok(()) => {}
                Err(Errno::EISDIR | Errno::EPERM) => {
                    remove_dir_all_at(dir_fd, &child_name)?;
                }
                Err(Errno::ENOENT) => {}
                Err(e) => return Err(std::io::Error::from(e)),
            }
        }
    }
    Ok(())
}

/// Recursively remove a child directory pinned under `parent_fd` using only
/// `openat(O_DIRECTORY | O_NOFOLLOW)` and `unlinkat`, never following symlinks
/// and never re-traversing ancestor paths from `/`.
pub(crate) fn remove_dir_all_at(parent_fd: BorrowedFd<'_>, name: &OsStr) -> std::io::Result<()> {
    let raw = openat(
        Some(parent_fd.as_raw_fd()),
        name,
        OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        Mode::empty(),
    )
    .map_err(std::io::Error::from)?;
    // SAFETY: `openat` just returned a newly created owned file descriptor.
    let dir_fd = unsafe { OwnedFd::from_raw_fd(raw) };
    remove_dir_contents_fd(dir_fd.as_fd())?;
    drop(dir_fd);
    unlinkat(Some(parent_fd.as_raw_fd()), name, UnlinkatFlags::RemoveDir)
        .map_err(std::io::Error::from)
}

/// Open `name` under `parent_fd`, verify its [`DirIdentity`] matches
/// `expected`, recursively empty the verified descriptor directly (never
/// reopening `name` for content deletion), re-verify `name` still refers to
/// `expected`, and finally unlink the empty directory entry.
pub(crate) fn remove_verified_dir_all_at(
    parent_fd: BorrowedFd<'_>,
    name: &OsStr,
    expected: &DirIdentity,
) -> Result<()> {
    remove_verified_dir_all_at_with_hook(parent_fd, name, expected, || {})
}

fn remove_verified_dir_all_at_with_hook<F>(
    parent_fd: BorrowedFd<'_>,
    name: &OsStr,
    expected: &DirIdentity,
    after_initial_verify: F,
) -> Result<()>
where
    F: FnOnce(),
{
    let raw = openat(
        Some(parent_fd.as_raw_fd()),
        name,
        OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        Mode::empty(),
    )
    .with_context(|| format!("failed to open verified directory {name:?} for removal"))?;
    // SAFETY: `openat` just returned a newly created owned file descriptor.
    let dir_fd = unsafe { OwnedFd::from_raw_fd(raw) };
    let current = dir_identity_from_fd(dir_fd.as_fd())
        .with_context(|| format!("failed to inspect directory {name:?} before removal"))?;
    if !dir_identity_matches(&current, expected) {
        bail!("directory {name:?} changed identity before removal; refusing to delete");
    }

    after_initial_verify();

    // Empty contents strictly through the already-verified descriptor so a
    // concurrent swap of `name` can never cause contents of a replacement
    // directory to be deleted.
    remove_dir_contents_fd(dir_fd.as_fd())
        .with_context(|| format!("failed to remove contents of verified directory {name:?}"))?;

    // Re-verify that `name` still resolves to the exact verified directory
    // before removing the directory entry itself. Even if a swap occurred in
    // the sub-microsecond window before `unlinkat(..., RemoveDir)`, `RemoveDir`
    // refuses non-empty directories (`ENOTEMPTY`) and non-directories (`ENOTDIR`).
    let check_raw = openat(
        Some(parent_fd.as_raw_fd()),
        name,
        OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        Mode::empty(),
    )
    .with_context(|| format!("directory {name:?} disappeared or changed before final rmdir"))?;
    // SAFETY: `openat` just returned a newly created owned file descriptor.
    let check_fd = unsafe { OwnedFd::from_raw_fd(check_raw) };
    let final_id = dir_identity_from_fd(check_fd.as_fd())
        .with_context(|| format!("failed to re-inspect directory {name:?} before final rmdir"))?;
    if !dir_identity_matches(&final_id, expected) {
        bail!("directory {name:?} changed identity during removal; refusing final rmdir");
    }
    drop(check_fd);
    drop(dir_fd);

    unlinkat(Some(parent_fd.as_raw_fd()), name, UnlinkatFlags::RemoveDir)
        .with_context(|| format!("failed to unlink verified directory {name:?}"))?;
    Ok(())
}

pub(crate) fn dir_is_empty_at(parent_fd: BorrowedFd<'_>, name: &OsStr) -> std::io::Result<bool> {
    let raw = openat(
        Some(parent_fd.as_raw_fd()),
        name,
        OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        Mode::empty(),
    )
    .map_err(std::io::Error::from)?;
    // SAFETY: `openat` just returned a newly created owned file descriptor.
    let dir_fd = unsafe { OwnedFd::from_raw_fd(raw) };
    Ok(read_dir_entries_fd(dir_fd)?.is_empty())
}

/// Fail-closed wrapper around `renameat2(..., RENAME_NOREPLACE)`. Never falls
/// back to a non-atomic `stat` + `renameat` sequence when the kernel or
/// filesystem reports `ENOSYS` or `EINVAL`.
pub(crate) fn rename_noreplace_with<F>(from: &OsStr, to: &OsStr, mut rename_fn: F) -> Result<()>
where
    F: FnMut(&OsStr, &OsStr, RenameFlags) -> std::result::Result<(), Errno>,
{
    match rename_fn(from, to, RenameFlags::RENAME_NOREPLACE) {
        Ok(()) => Ok(()),
        Err(Errno::ENOSYS | Errno::EINVAL) => {
            bail!(
                "filesystem does not support atomic RENAME_NOREPLACE for {from:?} -> {to:?}; refusing non-atomic fallback"
            )
        }
        Err(e) => Err(anyhow::Error::new(e)),
    }
}

pub(crate) fn rename_noreplace_at(
    parent_fd: BorrowedFd<'_>,
    from: &OsStr,
    to: &OsStr,
) -> Result<()> {
    rename_noreplace_with(from, to, |src, dst, flags| {
        renameat2(
            Some(parent_fd.as_raw_fd()),
            src,
            Some(parent_fd.as_raw_fd()),
            dst,
            flags,
        )
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use tempfile::tempdir;

    #[test]
    fn remove_verified_dir_all_at_refuses_swapped_directory() {
        let root = tempdir().unwrap();
        let original = root.path().join("target");
        fs::create_dir_all(original.join("sub")).unwrap();
        fs::write(original.join("sub/old.txt"), "old").unwrap();

        let parent_fd = open_nofollow_dir(root.path()).unwrap();
        let orig_fd = open_nofollow_dir(&original).unwrap();
        let orig_id = dir_identity_from_fd(orig_fd.as_fd()).unwrap();
        drop(orig_fd);

        // Swap `target` with a completely different directory holding valuable data.
        let displaced = root.path().join("displaced");
        fs::rename(&original, &displaced).unwrap();
        fs::create_dir_all(original.join("nested")).unwrap();
        fs::write(original.join("nested/keep.txt"), "precious").unwrap();

        let err = remove_verified_dir_all_at(parent_fd.as_fd(), OsStr::new("target"), &orig_id)
            .expect_err("swapped directory must be refused");
        assert!(
            err.to_string().contains("changed identity"),
            "unexpected error: {err:#}"
        );
        assert_eq!(
            fs::read_to_string(original.join("nested/keep.txt")).unwrap(),
            "precious",
            "replacement directory contents must remain intact"
        );
    }

    #[test]
    fn remove_verified_dir_all_at_removes_matching_directory() {
        let root = tempdir().unwrap();
        let target = root.path().join("target");
        fs::create_dir_all(target.join("nested")).unwrap();
        fs::write(target.join("nested/file.txt"), "bye").unwrap();

        let parent_fd = open_nofollow_dir(root.path()).unwrap();
        let target_fd = open_nofollow_dir(&target).unwrap();
        let target_id = dir_identity_from_fd(target_fd.as_fd()).unwrap();
        drop(target_fd);

        remove_verified_dir_all_at(parent_fd.as_fd(), OsStr::new("target"), &target_id).unwrap();
        assert!(!target.exists());
    }

    #[test]
    fn remove_verified_dir_all_at_preserves_replacement_swapped_after_initial_verify() {
        let root = tempdir().unwrap();
        let original = root.path().join("target");
        fs::create_dir_all(original.join("sub")).unwrap();
        fs::write(original.join("sub/old.txt"), "old").unwrap();

        let parent_fd = open_nofollow_dir(root.path()).unwrap();
        let orig_fd = open_nofollow_dir(&original).unwrap();
        let orig_id = dir_identity_from_fd(orig_fd.as_fd()).unwrap();
        drop(orig_fd);

        let displaced = root.path().join("displaced");
        let err = remove_verified_dir_all_at_with_hook(
            parent_fd.as_fd(),
            OsStr::new("target"),
            &orig_id,
            || {
                // Simulate a swap occurring immediately after initial identity verification
                // (at the former second-open boundary).
                fs::rename(&original, &displaced).unwrap();
                fs::create_dir_all(original.join("nested")).unwrap();
                fs::write(original.join("nested/keep.txt"), "precious").unwrap();
            },
        )
        .expect_err("mid-removal swap must fail before final rmdir");
        assert!(
            err.to_string().contains("changed identity during removal"),
            "unexpected error: {err:#}"
        );
        // Only the verified original directory was emptied; the replacement tree stays intact.
        assert!(!displaced.join("sub/old.txt").exists());
        assert_eq!(
            fs::read_to_string(original.join("nested/keep.txt")).unwrap(),
            "precious",
            "replacement directory contents must never be deleted"
        );
    }
}
