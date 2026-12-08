use std::ffi::{CStr, OsStr, OsString};
use std::fmt::Write as _;
use std::fs::{self, File};
use std::io::{ErrorKind, Read, Write};
use std::os::fd::{AsFd, AsRawFd, BorrowedFd, FromRawFd, IntoRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Component, Path, PathBuf};
use std::sync::Arc;

use anyhow::{bail, Context, Result};
use nix::errno::Errno;
use nix::fcntl::{open, openat, readlinkat, renameat2, AtFlags, OFlag, RenameFlags};
use nix::sys::stat::{fchmod, fstat, fstatat, mkdirat, Mode, SFlag};
use nix::unistd::{dup, fchown, unlinkat, Gid, Uid, UnlinkatFlags};
use tokio::process::Command;
use tracing::{info, warn};

const STAGING_PREFIX: &str = ".ws-ckpt-recover.";
const DISPLACED_PREFIX: &str = ".ws-ckpt-displaced.";
const MARKER_SUFFIX: &str = ".staging";
const MAX_MARKER_BYTES: usize = 512;
const MAX_HANDLE_SZ: usize = 128;
const FILEID_ROOT: libc::c_int = 0;
const FILEID_INVALID: libc::c_int = 0xff;

#[derive(Clone, Debug, PartialEq, Eq)]
struct FileHandle {
    handle_type: i32,
    bytes: Vec<u8>,
}

#[derive(Clone, Debug)]
struct DirIdentity {
    dev: u64,
    ino: u64,
    handle: Option<FileHandle>,
}

#[repr(C)]
struct RawFileHandle {
    handle_bytes: libc::c_uint,
    handle_type: libc::c_int,
    f_handle: [u8; MAX_HANDLE_SZ],
}

/// Query the kernel exportfs file handle for an open directory descriptor via
/// `name_to_handle_at(..., AT_EMPTY_PATH)`. Unlike a bare `(dev, ino)` pair,
/// exportfs file handles carry the kernel inode generation (or monotonic btrfs
/// objectid) so a recycled inode after delete+recreate produces a distinct
/// handle. Returns `None` on filesystems that do not support export handles
/// (for example `overlayfs` without `index=on`), allowing callers to fail
/// closed instead of guessing ownership.
fn dir_file_handle_fd(raw_fd: libc::c_int) -> Option<FileHandle> {
    let mut raw = RawFileHandle {
        handle_bytes: MAX_HANDLE_SZ as libc::c_uint,
        handle_type: 0,
        f_handle: [0u8; MAX_HANDLE_SZ],
    };
    let mut mount_id: libc::c_int = 0;
    // SAFETY: `raw_fd` is a valid open file descriptor, `c""` is NUL-terminated,
    // `raw.handle_bytes` matches the capacity of `raw.f_handle`, and `mount_id`
    // is a valid out-pointer.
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

fn dir_identity_from_fd(fd: BorrowedFd<'_>) -> std::io::Result<DirIdentity> {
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

fn dir_identity_matches(current: &DirIdentity, expected: &DirIdentity) -> bool {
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
/// `O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC`. Rejects relative paths, `..`
/// segments, and any symlink or non-directory ancestor, returning a pinned
/// directory descriptor that cannot be redirected by later ancestor swaps.
fn open_nofollow_dir(path: &Path) -> Result<OwnedFd> {
    if !path.is_absolute() {
        bail!("cannot recover: parent path {path:?} must be absolute");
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
                bail!("cannot recover: parent path {path:?} must not contain '..'");
            }
            Component::Prefix(_) => {
                bail!("cannot recover: unsupported prefix in parent path {path:?}");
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
                        "cannot recover: refusing to follow symlink component {seg:?} in parent path {path:?}"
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
                                "cannot recover: refusing to follow symlink component {seg:?} in parent path {path:?}"
                            )
                        } else {
                            anyhow::anyhow!(
                                "cannot recover: non-directory component {seg:?} in parent path {path:?}"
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

/// Inspect a child directory relative to a pinned `parent_fd` without
/// following symlinks and without requiring read permission
/// (`O_PATH | O_DIRECTORY | O_NOFOLLOW`), returning its `(dev, ino)` and
/// optional kernel file handle from the same open descriptor.
fn inspect_dir_at(parent_fd: BorrowedFd<'_>, name: &OsStr) -> std::io::Result<DirIdentity> {
    let raw = openat(
        Some(parent_fd.as_raw_fd()),
        name,
        OFlag::O_PATH | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        Mode::empty(),
    )
    .map_err(std::io::Error::from)?;
    // SAFETY: `openat` just returned a newly created owned file descriptor.
    let dir_fd = unsafe { OwnedFd::from_raw_fd(raw) };
    dir_identity_from_fd(dir_fd.as_fd())
}

/// Inspect a directory without following symlinks and without requiring read
/// permission (`O_PATH | O_DIRECTORY | O_NOFOLLOW`), returning its `(dev, ino)`
/// and optional kernel file handle from the same open descriptor.
#[cfg(test)]
fn inspect_dir(path: &Path) -> std::io::Result<DirIdentity> {
    let raw = open(
        path,
        OFlag::O_PATH | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        Mode::empty(),
    )
    .map_err(std::io::Error::from)?;
    // SAFETY: `open` just returned a newly created owned file descriptor.
    let dir_fd = unsafe { OwnedFd::from_raw_fd(raw) };
    dir_identity_from_fd(dir_fd.as_fd())
}

fn matches_dir_identity_at(
    parent_fd: BorrowedFd<'_>,
    name: &OsStr,
    expected: &DirIdentity,
) -> bool {
    let Ok(current) = inspect_dir_at(parent_fd, name) else {
        return false;
    };
    dir_identity_matches(&current, expected)
}

/// Read directory entries `(name, d_type)` from an owned directory fd using
/// `fdopendir` / `readdir`, closing the stream on drop without touching any
/// path strings.
fn read_dir_entries_fd(dir_fd: OwnedFd) -> std::io::Result<Vec<(OsString, u8)>> {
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

/// Restore owner read/write/traverse bits on an already-opened directory tree
/// using descriptor-based `fchmod` + `openat(O_DIRECTORY | O_NOFOLLOW)`, so
/// restrictive workspace modes (for example `0555`) cannot prevent cleanup and
/// symlinks are never followed.
#[cfg(test)]
fn make_dirs_writable_fd(dir_fd: OwnedFd) {
    let Ok(st) = fstat(dir_fd.as_raw_fd()) else {
        return;
    };
    if !SFlag::from_bits_truncate(st.st_mode).contains(SFlag::S_IFDIR) {
        return;
    }
    let mode_bits = st.st_mode & 0o7777;
    if mode_bits & 0o700 != 0o700 {
        let _ = fchmod(
            dir_fd.as_raw_fd(),
            Mode::from_bits_truncate(mode_bits | 0o700),
        );
    }
    let Ok(dup_raw) = dup(dir_fd.as_raw_fd()) else {
        return;
    };
    // SAFETY: `dup` just returned a newly created owned file descriptor.
    let dup_fd = unsafe { OwnedFd::from_raw_fd(dup_raw) };
    let Ok(entries) = read_dir_entries_fd(dup_fd) else {
        return;
    };
    for (name, d_type) in entries {
        if d_type == libc::DT_DIR || d_type == libc::DT_UNKNOWN {
            make_dirs_writable_at(dir_fd.as_fd(), &name);
        }
    }
}

#[cfg(test)]
fn make_dirs_writable_at(parent_fd: BorrowedFd<'_>, name: &OsStr) {
    let Ok(raw) = openat(
        Some(parent_fd.as_raw_fd()),
        name,
        OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        Mode::empty(),
    ) else {
        return;
    };
    // SAFETY: `openat` just returned a newly created owned file descriptor.
    make_dirs_writable_fd(unsafe { OwnedFd::from_raw_fd(raw) });
}

#[cfg(test)]
fn make_dirs_writable(root: &Path) {
    let Ok(raw) = open(
        root,
        OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        Mode::empty(),
    ) else {
        return;
    };
    // SAFETY: `open` just returned a newly created owned file descriptor.
    make_dirs_writable_fd(unsafe { OwnedFd::from_raw_fd(raw) });
}

/// Recursively remove a child directory pinned under `parent_fd` using only
/// `openat(O_DIRECTORY | O_NOFOLLOW)` and `unlinkat`, never following symlinks
/// and never re-traversing ancestor paths from `/`.
fn remove_dir_all_at(parent_fd: BorrowedFd<'_>, name: &OsStr) -> std::io::Result<()> {
    let raw = openat(
        Some(parent_fd.as_raw_fd()),
        name,
        OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        Mode::empty(),
    )
    .map_err(std::io::Error::from)?;
    // SAFETY: `openat` just returned a newly created owned file descriptor.
    let dir_fd = unsafe { OwnedFd::from_raw_fd(raw) };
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
            remove_dir_all_at(dir_fd.as_fd(), &child_name)?;
        } else {
            match unlinkat(
                Some(dir_fd.as_raw_fd()),
                child_name.as_os_str(),
                UnlinkatFlags::NoRemoveDir,
            ) {
                Ok(()) => {}
                Err(Errno::EISDIR | Errno::EPERM) => {
                    remove_dir_all_at(dir_fd.as_fd(), &child_name)?;
                }
                Err(Errno::ENOENT) => {}
                Err(e) => return Err(std::io::Error::from(e)),
            }
        }
    }
    drop(dir_fd);
    unlinkat(Some(parent_fd.as_raw_fd()), name, UnlinkatFlags::RemoveDir)
        .map_err(std::io::Error::from)
}

fn random_staging_suffix() -> std::io::Result<String> {
    let mut buf = [0u8; 8];
    let mut filled = 0;
    while filled < buf.len() {
        // SAFETY: `buf[filled..]` is a valid writable slice of length `buf.len() - filled`.
        let rc = unsafe {
            libc::getrandom(
                buf[filled..].as_mut_ptr().cast::<libc::c_void>(),
                buf.len() - filled,
                0,
            )
        };
        if rc < 0 {
            let err = std::io::Error::last_os_error();
            if err.kind() == ErrorKind::Interrupted {
                continue;
            }
            return Err(err);
        }
        filled += rc as usize;
    }
    Ok(hex::encode(buf))
}

/// Injectively encode `ws_id` using only ASCII alphanumeric, `-`, and `_xx`
/// escapes so `.` is reserved as an unambiguous delimiter between the complete
/// workspace ID and the random suffix (preventing `ws-abcdef` from matching
/// `ws-abcdef-2`).
fn encode_ws_id(ws_id: &str) -> String {
    if ws_id.is_empty() {
        return "_".to_string();
    }
    let mut encoded = String::with_capacity(ws_id.len());
    for &b in ws_id.as_bytes() {
        if b.is_ascii_alphanumeric() || b == b'-' {
            encoded.push(b as char);
        } else {
            let _ = write!(encoded, "_{b:02x}");
        }
    }
    encoded
}

fn staging_dir_prefix(ws_id: &str) -> String {
    format!("{STAGING_PREFIX}{}.", encode_ws_id(ws_id))
}

#[cfg(test)]
fn marker_path_for(staging_path: &Path) -> Result<PathBuf> {
    let mut name = staging_path
        .file_name()
        .context("staging path has no file name")?
        .to_os_string();
    name.push(MARKER_SUFFIX);
    Ok(staging_path.with_file_name(name))
}

/// Cleanup guard for our own staging directory and its companion `.staging`
/// ownership marker, pinned to a validated `parent_fd` so ancestor symlink
/// swaps cannot redirect creation, metadata updates, publication, or cleanup.
struct StagedDir {
    parent_fd: Arc<OwnedFd>,
    name: OsString,
    path: PathBuf,
    identity: DirIdentity,
    marker_name: Option<OsString>,
    marker: Option<PathBuf>,
    active: bool,
}

impl StagedDir {
    #[cfg(test)]
    fn create(parent: &Path, ws_id: &str) -> Result<Self> {
        let parent_fd = Arc::new(open_nofollow_dir(parent)?);
        Self::create_in(parent_fd, parent, ws_id)
    }

    fn create_in(parent_fd: Arc<OwnedFd>, parent: &Path, ws_id: &str) -> Result<Self> {
        let dir_prefix = staging_dir_prefix(ws_id);
        let mut created_name = None;
        for _ in 0..16 {
            let suffix = random_staging_suffix()
                .with_context(|| format!("failed to generate staging suffix for {parent:?}"))?;
            let candidate = OsString::from(format!("{dir_prefix}{suffix}"));
            match mkdirat(
                Some(parent_fd.as_raw_fd()),
                candidate.as_os_str(),
                Mode::from_bits_truncate(0o700),
            ) {
                Ok(()) => {
                    created_name = Some(candidate);
                    break;
                }
                Err(Errno::EEXIST) => continue,
                Err(e) => {
                    return Err(anyhow::Error::new(e)).with_context(|| {
                        format!("failed to create recovery staging dir in {parent:?}")
                    });
                }
            }
        }
        let name = created_name.with_context(|| {
            format!("failed to create unique recovery staging dir in {parent:?}")
        })?;
        let path = parent.join(&name);
        let identity = inspect_dir_at(parent_fd.as_fd(), &name).map_err(|e| {
            let _ = remove_dir_all_at(parent_fd.as_fd(), &name);
            anyhow::Error::new(e)
                .context(format!("failed to inspect recovery staging dir {path:?}"))
        })?;
        // Only emit a `.staging` sweep marker when the filesystem provides a
        // generation-bearing export handle; otherwise fail closed on crash
        // leftovers rather than relying on a bare inode number that can alias
        // a recycled inode.
        let (marker_name, marker) = if let Some(handle) = &identity.handle {
            let mut m_name = name.clone();
            m_name.push(MARKER_SUFFIX);
            let m_path = parent.join(&m_name);
            let encoded_id = encode_ws_id(ws_id);
            let write_result = openat(
                Some(parent_fd.as_raw_fd()),
                m_name.as_os_str(),
                OFlag::O_WRONLY
                    | OFlag::O_CREAT
                    | OFlag::O_EXCL
                    | OFlag::O_NOFOLLOW
                    | OFlag::O_CLOEXEC,
                Mode::from_bits_truncate(0o600),
            )
            .map_err(std::io::Error::from)
            .and_then(|raw_fd| {
                // SAFETY: `openat` just returned a newly created owned file descriptor.
                let mut f = unsafe { File::from_raw_fd(raw_fd) };
                write!(
                    f,
                    "{encoded_id}\n{}\n{}:{}\n",
                    identity.ino,
                    handle.handle_type,
                    hex::encode(&handle.bytes)
                )
            });
            if let Err(e) = write_result {
                let _ = unlinkat(
                    Some(parent_fd.as_raw_fd()),
                    m_name.as_os_str(),
                    UnlinkatFlags::NoRemoveDir,
                );
                let _ = remove_dir_all_at(parent_fd.as_fd(), &name);
                return Err(e).with_context(|| {
                    format!(
                        "failed to write recovery staging marker {}",
                        m_path.display()
                    )
                });
            }
            (Some(m_name), Some(m_path))
        } else {
            (None, None)
        };
        Ok(Self {
            parent_fd,
            name,
            path,
            identity,
            marker_name,
            marker,
            active: true,
        })
    }

    fn path(&self) -> &Path {
        &self.path
    }

    fn name(&self) -> &OsStr {
        &self.name
    }

    fn parent_fd(&self) -> BorrowedFd<'_> {
        self.parent_fd.as_fd()
    }

    fn remove_marker(&self) -> Result<()> {
        let Some(marker_name) = &self.marker_name else {
            return Ok(());
        };
        match unlinkat(
            Some(self.parent_fd.as_raw_fd()),
            marker_name.as_os_str(),
            UnlinkatFlags::NoRemoveDir,
        ) {
            Ok(()) | Err(Errno::ENOENT) => Ok(()),
            Err(e) => Err(anyhow::Error::new(e)).with_context(|| {
                format!(
                    "failed to remove recovery staging marker {}",
                    self.marker
                        .as_deref()
                        .unwrap_or_else(|| Path::new(marker_name))
                        .display()
                )
            }),
        }
    }

    fn keep(mut self) -> PathBuf {
        if let Some(marker_name) = self.marker_name.take() {
            let _ = unlinkat(
                Some(self.parent_fd.as_raw_fd()),
                marker_name.as_os_str(),
                UnlinkatFlags::NoRemoveDir,
            );
        }
        self.marker = None;
        self.active = false;
        self.path.clone()
    }
}

impl Drop for StagedDir {
    fn drop(&mut self) {
        if self.active {
            self.active = false;
            if let Some(marker_name) = self.marker_name.take() {
                let _ = unlinkat(
                    Some(self.parent_fd.as_raw_fd()),
                    marker_name.as_os_str(),
                    UnlinkatFlags::NoRemoveDir,
                );
            }
            self.marker = None;
            if matches_dir_identity_at(self.parent_fd.as_fd(), &self.name, &self.identity) {
                let _ = remove_dir_all_at(self.parent_fd.as_fd(), &self.name);
            }
        }
    }
}

/// Move a displaced external entry out of the staging namespace (best-effort,
/// never overwriting an existing target) and return its retained path. Even if
/// the rename fails, the staging marker was already removed before EXCHANGE so
/// future stale-staging sweeps will never reclaim it.
fn retain_displaced(staging: StagedDir) -> PathBuf {
    let parent_fd = Arc::clone(&staging.parent_fd);
    let old_name = staging.name.clone();
    let displaced = staging.keep();
    if let Some(name) = old_name.to_str() {
        if let Some(rest) = name.strip_prefix(STAGING_PREFIX) {
            let new_name = format!("{DISPLACED_PREFIX}{rest}");
            let retained = displaced.with_file_name(&new_name);
            if renameat2(
                Some(parent_fd.as_raw_fd()),
                old_name.as_os_str(),
                Some(parent_fd.as_raw_fd()),
                OsStr::new(&new_name),
                RenameFlags::RENAME_NOREPLACE,
            )
            .is_ok()
            {
                return retained;
            }
        }
    }
    displaced
}

/// Match `.ws-ckpt-recover.<encoded_ws_id>.<rand>.staging` strictly on the
/// complete encoded workspace ID and return the paired staging directory name.
fn staging_dir_name_for_marker(file_name: &str, expected_encoded_id: &str) -> Option<String> {
    let stem = file_name.strip_suffix(MARKER_SUFFIX)?;
    let rest = stem.strip_prefix(STAGING_PREFIX)?;
    let (id_part, rand_part) = rest.split_once('.')?;
    if id_part != expected_encoded_id || rand_part.is_empty() || rand_part.contains('.') {
        return None;
    }
    Some(stem.to_string())
}

/// Read a companion `.staging` ownership marker relative to a pinned
/// `parent_fd` without following symlinks or blocking on non-regular files,
/// returning the recorded staging `(ino, handle)` only if its encoded
/// workspace ID matches `expected_encoded_id` and it carries a non-empty valid
/// export file handle.
fn read_staging_marker_at(
    parent_fd: BorrowedFd<'_>,
    marker_name: &OsStr,
    expected_encoded_id: &str,
) -> Option<(u64, FileHandle)> {
    let raw_fd = openat(
        Some(parent_fd.as_raw_fd()),
        marker_name,
        OFlag::O_RDONLY | OFlag::O_NOFOLLOW | OFlag::O_NONBLOCK | OFlag::O_CLOEXEC,
        Mode::empty(),
    )
    .ok()?;
    // SAFETY: `openat` just returned a newly created owned file descriptor.
    let file = unsafe { File::from_raw_fd(raw_fd) };
    let meta = file.metadata().ok()?;
    if !meta.is_file() || meta.len() > MAX_MARKER_BYTES as u64 {
        return None;
    }
    let mut raw = Vec::new();
    file.take((MAX_MARKER_BYTES + 1) as u64)
        .read_to_end(&mut raw)
        .ok()?;
    if raw.len() > MAX_MARKER_BYTES {
        return None;
    }
    let text = std::str::from_utf8(&raw).ok()?;
    let mut lines = text.lines();
    let recorded_id = lines.next()?;
    let ino = lines.next()?;
    let handle_line = lines.next()?;
    if lines.next().is_some() || recorded_id != expected_encoded_id {
        return None;
    }
    let ino: u64 = ino.parse().ok()?;
    let (handle_type, handle_hex) = handle_line.split_once(':')?;
    let handle_type: i32 = handle_type.parse().ok()?;
    if handle_type == FILEID_ROOT || handle_type == FILEID_INVALID {
        return None;
    }
    let bytes = hex::decode(handle_hex).ok()?;
    if bytes.is_empty() || bytes.len() > MAX_HANDLE_SZ {
        return None;
    }
    Some((ino, FileHandle { handle_type, bytes }))
}

/// Best-effort sweep of orphaned staging directories belonging to `ws_id` left
/// behind in `parent_fd` if the daemon died before publication. Only entries
/// proven by a matching `.staging` ownership marker with the exact complete
/// workspace ID, same-filesystem inode, AND matching kernel export file handle
/// (preventing recycled-inode aliasing) are removed; unmarked directories,
/// displaced foreign entries, symlinks, mountpoints, recycled-inode
/// replacements, and sibling workspaces (such as `ws-abcdef-2` when recovering
/// `ws-abcdef`) are never touched.
fn cleanup_stale_staging_at(parent_fd: BorrowedFd<'_>, parent_display: &Path, ws_id: &str) {
    let encoded_id = encode_ws_id(ws_id);
    let Ok(parent_st) = fstat(parent_fd.as_raw_fd()) else {
        return;
    };
    let parent_dev = parent_st.st_dev;
    let Ok(dup_raw) = dup(parent_fd.as_raw_fd()) else {
        return;
    };
    // SAFETY: `dup` just returned a newly created owned file descriptor.
    let dup_fd = unsafe { OwnedFd::from_raw_fd(dup_raw) };
    let Ok(entries) = read_dir_entries_fd(dup_fd) else {
        return;
    };
    let mut candidates = Vec::new();
    for (entry_name, d_type) in entries {
        let Some(name_str) = entry_name.to_str() else {
            continue;
        };
        let Some(dir_name) = staging_dir_name_for_marker(name_str, &encoded_id) else {
            continue;
        };
        if d_type == libc::DT_REG || d_type == libc::DT_UNKNOWN {
            candidates.push((entry_name, OsString::from(dir_name)));
        }
    }

    for (marker_name, dir_name) in candidates {
        let Some((expected_ino, expected_handle)) =
            read_staging_marker_at(parent_fd, &marker_name, &encoded_id)
        else {
            continue;
        };
        let stale_display = parent_display.join(&dir_name);
        let marker_display = parent_display.join(&marker_name);
        match inspect_dir_at(parent_fd, &dir_name) {
            Ok(cur)
                if cur.dev == parent_dev
                    && cur.ino == expected_ino
                    && cur.handle.as_ref() == Some(&expected_handle) =>
            {
                if let Err(e) = remove_dir_all_at(parent_fd, &dir_name) {
                    warn!(
                        "failed to clean up stale recovery staging dir {}: {e}",
                        stale_display.display()
                    );
                } else {
                    let _ = unlinkat(
                        Some(parent_fd.as_raw_fd()),
                        marker_name.as_os_str(),
                        UnlinkatFlags::NoRemoveDir,
                    );
                    info!(
                        "cleaned up stale recovery staging dir {}",
                        stale_display.display()
                    );
                }
            }
            Ok(_) => {
                warn!(
                    "skipping recovery path {} whose identity no longer matches marker {}",
                    stale_display.display(),
                    marker_display.display()
                );
                let _ = unlinkat(
                    Some(parent_fd.as_raw_fd()),
                    marker_name.as_os_str(),
                    UnlinkatFlags::NoRemoveDir,
                );
            }
            Err(e) if e.kind() == ErrorKind::NotFound => {
                let _ = unlinkat(
                    Some(parent_fd.as_raw_fd()),
                    marker_name.as_os_str(),
                    UnlinkatFlags::NoRemoveDir,
                );
            }
            Err(e) if matches!(e.raw_os_error(), Some(libc::ELOOP | libc::ENOTDIR)) => {
                warn!(
                    "skipping non-directory recovery path {} for marker {}",
                    stale_display.display(),
                    marker_display.display()
                );
                let _ = unlinkat(
                    Some(parent_fd.as_raw_fd()),
                    marker_name.as_os_str(),
                    UnlinkatFlags::NoRemoveDir,
                );
            }
            Err(e) => {
                warn!(
                    "failed to inspect stale recovery staging dir {}: {e}",
                    stale_display.display()
                );
            }
        }
    }
}

#[cfg(test)]
fn cleanup_stale_staging(parent: &Path, ws_id: &str) {
    if let Ok(parent_fd) = open_nofollow_dir(parent) {
        cleanup_stale_staging_at(parent_fd.as_fd(), parent, ws_id);
    }
}

/// Return the managed link's identity relative to `parent_fd`, or `None` for a
/// vacant destination.
fn managed_link_at(
    parent_fd: BorrowedFd<'_>,
    ws_name: &OsStr,
    display_path: &Path,
    source: &Path,
) -> Result<Option<(u64, u64)>> {
    match fstatat(
        Some(parent_fd.as_raw_fd()),
        ws_name,
        AtFlags::AT_SYMLINK_NOFOLLOW,
    ) {
        Ok(st) => {
            let file_type = SFlag::from_bits_truncate(st.st_mode);
            if file_type.contains(SFlag::S_IFLNK) {
                let raw_target = readlinkat(Some(parent_fd.as_raw_fd()), ws_name)
                    .with_context(|| format!("failed to readlink {display_path:?}"))?;
                let target_path = PathBuf::from(raw_target);
                let resolved = if target_path.is_absolute() {
                    target_path
                } else {
                    display_path
                        .parent()
                        .unwrap_or_else(|| Path::new("/"))
                        .join(target_path)
                };
                match resolved.canonicalize() {
                    Ok(target) if target == source => Ok(Some((st.st_dev, st.st_ino))),
                    Ok(_) | Err(_) => {
                        bail!("cannot recover: {display_path:?} points to a different workspace")
                    }
                }
            } else {
                let kind = if file_type.contains(SFlag::S_IFDIR) {
                    "a regular directory"
                } else {
                    "occupied"
                };
                bail!(
                    "cannot recover: {} is {kind}, not a workspace symlink; move or rename it first to avoid data loss",
                    display_path.display()
                );
            }
        }
        Err(Errno::ENOENT) => Ok(None),
        Err(e) => Err(anyhow::Error::new(e))
            .with_context(|| format!("failed to inspect {display_path:?}")),
    }
}

/// Open the staged recovery directory relative to `staging.parent_fd()` with
/// `O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC` and verify its `(dev, ino, handle)`
/// against `staging.identity`. Fails closed if the staging directory was
/// replaced with a symlink or another directory, or removed.
fn open_verified_staging_fd(staging: &StagedDir, action: &str) -> Result<OwnedFd> {
    let raw_fd = openat(
        Some(staging.parent_fd().as_raw_fd()),
        staging.name(),
        OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC,
        Mode::empty(),
    )
    .map_err(|e| {
        anyhow::Error::new(e).context(format!(
            "staging directory {} was replaced or removed during recovery; refusing to {action}",
            staging.path().display()
        ))
    })?;
    // SAFETY: `openat` just returned a newly created owned file descriptor.
    let dir_fd = unsafe { OwnedFd::from_raw_fd(raw_fd) };
    let current = dir_identity_from_fd(dir_fd.as_fd()).with_context(|| {
        format!(
            "failed to verify staging directory identity at {}",
            staging.path().display()
        )
    })?;
    if !dir_identity_matches(&current, &staging.identity) {
        bail!(
            "staging directory {} was replaced during recovery; refusing to {action}",
            staging.path().display()
        );
    }
    Ok(dir_fd)
}

/// Re-walk `parent` from `/` with `O_DIRECTORY | O_NOFOLLOW` and verify it
/// still resolves to the exact pinned parent directory (`expected`). Fails
/// closed if the parent path was renamed, recreated, removed, or replaced with
/// a symlink while recovery was running.
fn verify_parent_path_identity(parent: &Path, expected: &DirIdentity) -> Result<()> {
    let current_fd = open_nofollow_dir(parent).with_context(|| {
        format!(
            "parent directory {parent:?} changed or became invalid during recovery; aborting publication so workspace and snapshots are preserved for retry"
        )
    })?;
    let current = dir_identity_from_fd(current_fd.as_fd())
        .with_context(|| format!("failed to verify parent directory identity at {parent:?}"))?;
    if !dir_identity_matches(&current, expected) {
        bail!(
            "parent directory {parent:?} was replaced during recovery; aborting publication so workspace and snapshots are preserved for retry"
        );
    }
    Ok(())
}

/// Apply the source subvolume's ownership and permissions onto the staging
/// directory via an open `O_DIRECTORY | O_NOFOLLOW` descriptor verified against
/// `staging.identity`. Fails closed if the staging directory was replaced with
/// a symlink or another directory while `rsync` ran.
fn apply_staged_metadata(staging: &StagedDir, meta: &fs::Metadata) -> Result<()> {
    let dir_fd = open_verified_staging_fd(staging, "apply metadata")?;
    if let Err(e) = fchown(
        dir_fd.as_raw_fd(),
        Some(Uid::from_raw(meta.uid())),
        Some(Gid::from_raw(meta.gid())),
    ) {
        warn!(
            "failed to restore ownership on {}: {}",
            staging.path().display(),
            e
        );
    }
    if let Err(e) = fchmod(
        dir_fd.as_raw_fd(),
        Mode::from_bits_truncate(meta.permissions().mode() & 0o7777),
    ) {
        warn!(
            "failed to restore permissions on {}: {}",
            staging.path().display(),
            e
        );
    }
    Ok(())
}

fn publish(staging: StagedDir, ws_name: &OsStr, path: &Path, source: &Path) -> Result<()> {
    publish_at(
        staging,
        ws_name,
        path,
        source,
        |parent_fd, from_name, to_name, flags| {
            renameat2(
                Some(parent_fd.as_raw_fd()),
                from_name,
                Some(parent_fd.as_raw_fd()),
                to_name,
                flags,
            )
        },
    )
}

#[cfg(test)]
fn publish_with<F>(staging: StagedDir, path: &Path, source: &Path, mut exchange: F) -> Result<()>
where
    F: FnMut(&Path, &Path, RenameFlags) -> std::result::Result<(), Errno>,
{
    let ws_name = path
        .file_name()
        .context("workspace path has no file name")?
        .to_os_string();
    let staging_path = staging.path().to_path_buf();
    publish_at(
        staging,
        &ws_name,
        path,
        source,
        |_pfd, _from, _to, flags| exchange(&staging_path, path, flags),
    )
}

fn publish_at<F>(
    staging: StagedDir,
    ws_name: &OsStr,
    path: &Path,
    source: &Path,
    mut exchange: F,
) -> Result<()>
where
    F: FnMut(BorrowedFd<'_>, &OsStr, &OsStr, RenameFlags) -> std::result::Result<(), Errno>,
{
    let parent_fd = Arc::clone(&staging.parent_fd);
    let staging_name = staging.name.clone();
    let staged_identity = staging.identity.clone();
    if !matches_dir_identity_at(parent_fd.as_fd(), &staging_name, &staged_identity) {
        bail!(
            "staging directory {} was replaced before publication; aborting recovery",
            staging.path().display()
        );
    }
    let link = managed_link_at(parent_fd.as_fd(), ws_name, path, source)?;
    let flags = if link.is_some() {
        RenameFlags::RENAME_EXCHANGE
    } else {
        RenameFlags::RENAME_NOREPLACE
    };
    // Disarm stale-staging cleanup BEFORE any exchange can place a foreign
    // entry at `staging.path()`.
    staging.remove_marker()?;
    match exchange(parent_fd.as_fd(), &staging_name, ws_name, flags) {
        Ok(()) => (),
        // Unlink + rename would expose a gap and can strand the workspace.
        Err(Errno::ENOSYS | Errno::EINVAL) => {
            bail!("filesystem does not support atomic recovery publication at {path:?}")
        }
        Err(e) => return Err(e).with_context(|| format!("failed to publish recovery at {path:?}")),
    }
    if let Some(identity) = link {
        // EXCHANGE has no inode predicate. If a different entry raced the
        // validation, put it back instead of deleting somebody else's data.
        let unlink = fstatat(
            Some(parent_fd.as_raw_fd()),
            staging_name.as_os_str(),
            AtFlags::AT_SYMLINK_NOFOLLOW,
        )
        .map_err(std::io::Error::from)
        .and_then(|st| {
            let is_symlink = SFlag::from_bits_truncate(st.st_mode).contains(SFlag::S_IFLNK);
            if (st.st_dev, st.st_ino) != identity || !is_symlink {
                return Err(std::io::Error::other(
                    "destination changed during publication",
                ));
            }
            unlinkat(
                Some(parent_fd.as_raw_fd()),
                staging_name.as_os_str(),
                UnlinkatFlags::NoRemoveDir,
            )
            .map_err(std::io::Error::from)
        });
        if let Err(e) = unlink {
            if let Err(undo) = exchange(
                parent_fd.as_fd(),
                &staging_name,
                ws_name,
                RenameFlags::RENAME_EXCHANGE,
            ) {
                let displaced = retain_displaced(staging);
                return Err(undo).with_context(|| format!("failed to undo recovery publication at {path:?} after {e}; displaced entry retained at {displaced:?}"));
            }
            // Only clean up the directory we staged, even if the destination
            // was replaced a second time while the exchange was being undone.
            if !matches_dir_identity_at(parent_fd.as_fd(), &staging_name, &staged_identity) {
                let displaced = retain_displaced(staging);
                bail!("destination changed again during recovery; displaced entry retained at {displaced:?}");
            }
            return Err(e).context("recovery publication was rolled back");
        }
    }
    // The staging name is now vacant and no longer ours to clean up.
    let _ = staging.keep();
    Ok(())
}

/// Run `rsync` with its working directory pinned to the verified staging
/// directory descriptor (`fchdir(staging_fd)`) and destination `.`, so the copy
/// writes directly into the exact staged inode that `publish` will promote even
/// if ancestor directories are renamed or replaced concurrently.
async fn run_rsync_into_fd(source: &Path, staging_fd: OwnedFd, path: &Path) -> Result<()> {
    let raw_staging_fd = staging_fd.as_raw_fd();
    let mut cmd = Command::new("rsync");
    cmd.args(["-aHAX", "--sparse", "--delete", "--"])
        .arg(source.join(""))
        .arg(".")
        .kill_on_drop(true);
    // SAFETY: `fchdir` is async-signal-safe and `raw_staging_fd` stays open in
    // the parent until `spawn()` finishes; `O_CLOEXEC` closes the descriptor in
    // the child on `execve` while preserving the child's pinned CWD.
    unsafe {
        cmd.pre_exec(move || {
            if libc::fchdir(raw_staging_fd) != 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = cmd.spawn().context("failed to run rsync")?;
    drop(staging_fd);
    let status = child.wait().await.context("failed to wait for rsync")?;
    if !status.success() {
        bail!(
            "rsync failed restoring {source:?} -> {path:?}, exit: {:?}; workspace and snapshots preserved for retry",
            status.code()
        );
    }
    Ok(())
}

pub(super) async fn restore(ws_id: &str, subvol: &Path, path: &Path) -> Result<()> {
    restore_with_hooks(ws_id, subvol, path, |_| Ok(()), || Ok(())).await
}

async fn restore_with_hooks<F1, F2>(
    ws_id: &str,
    subvol: &Path,
    path: &Path,
    before_copy: F1,
    before_publish: F2,
) -> Result<()>
where
    F1: FnOnce(&Path) -> Result<()>,
    F2: FnOnce() -> Result<()>,
{
    let ws_id_owned = ws_id.to_string();
    let subvol_owned = subvol.to_path_buf();
    let path_owned = path.to_path_buf();
    let (source, meta, parent, parent_identity, ws_name, staging) =
        tokio::task::spawn_blocking(move || -> Result<_> {
            let source = subvol_owned.canonicalize().with_context(|| format!(
                "cannot recover: subvolume {subvol_owned:?} is missing or unreadable; no data was restored. If it was deleted, use `ws-ckpt unregister -w {path_owned:?} --force` to remove only the registration while retaining backups and snapshots"
            ))?;
            let parent = path_owned
                .parent()
                .context("workspace has no parent directory")?
                .to_path_buf();
            let ws_name = path_owned
                .file_name()
                .context("workspace path has no file name")?
                .to_os_string();
            let parent_fd = Arc::new(open_nofollow_dir(&parent)?);
            let parent_identity = dir_identity_from_fd(parent_fd.as_fd())
                .with_context(|| format!("failed to inspect parent directory {parent:?}"))?;
            managed_link_at(parent_fd.as_fd(), &ws_name, &path_owned, &source)?;
            let meta = fs::metadata(&source)?;
            cleanup_stale_staging_at(parent_fd.as_fd(), &parent, &ws_id_owned);
            let staging = StagedDir::create_in(parent_fd, &parent, &ws_id_owned)
                .with_context(|| format!("failed to stage recovery beside {path_owned:?}"))?;
            Ok((source, meta, parent, parent_identity, ws_name, staging))
        })
        .await
        .context("recovery staging task failed")??;

    let staged_display_path = staging.path().to_path_buf();
    if let Err(e) = before_copy(&staged_display_path) {
        let _ = tokio::task::spawn_blocking(move || drop(staging)).await;
        return Err(e);
    }

    let staging_fd = match verify_parent_path_identity(&parent, &parent_identity)
        .and_then(|()| open_verified_staging_fd(&staging, "copy workspace contents"))
    {
        Ok(fd) => fd,
        Err(e) => {
            let _ = tokio::task::spawn_blocking(move || drop(staging)).await;
            return Err(e);
        }
    };

    if let Err(e) = run_rsync_into_fd(&source, staging_fd, path).await {
        let _ = tokio::task::spawn_blocking(move || drop(staging)).await;
        return Err(e);
    }

    if let Err(e) = before_publish() {
        let _ = tokio::task::spawn_blocking(move || drop(staging)).await;
        return Err(e);
    }

    let path_owned = path.to_path_buf();
    tokio::task::spawn_blocking(move || -> Result<()> {
        verify_parent_path_identity(&parent, &parent_identity)?;
        apply_staged_metadata(&staging, &meta)?;
        publish(staging, &ws_name, &path_owned, &source)
    })
    .await
    .context("recovery publication task failed")??;

    info!("restored workspace contents to {}", path.display());
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    fn make_staged(parent: &Path, ws_id: &str) -> StagedDir {
        let staged = StagedDir::create(parent, ws_id).unwrap();
        fs::write(staged.path().join("staged.txt"), "recovered").unwrap();
        staged
    }

    /// Simulate SIGKILL mid-rsync by disarming `Drop` while leaving both the
    /// staging directory and its optional `.staging` marker file on disk.
    fn abandon_as_crash(mut staged: StagedDir) -> (PathBuf, Option<PathBuf>) {
        staged.active = false;
        staged.marker_name = None;
        let dir = staged.path.clone();
        let marker = staged.marker.take();
        (dir, marker)
    }

    fn displaced_path_for(staged_path: &Path) -> PathBuf {
        let name = staged_path.file_name().unwrap().to_str().unwrap();
        let rest = name.strip_prefix(STAGING_PREFIX).unwrap();
        staged_path.with_file_name(format!("{DISPLACED_PREFIX}{rest}"))
    }

    #[test]
    fn publish_rolls_back_and_cleans_staging_on_identity_mismatch() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("subvol");
        fs::create_dir(&source).unwrap();
        let ws = tmp.path().join("workspace");
        symlink(&source, &ws).unwrap();

        let staging = make_staged(tmp.path(), "ws-abc123");
        let staged_path = staging.path().to_path_buf();
        let marker_path = staging.marker.clone();
        let foreign = tmp.path().join("foreign-entry");
        fs::create_dir(&foreign).unwrap();
        fs::write(foreign.join("precious.txt"), "keep-me").unwrap();

        let mut calls = 0usize;
        let err = publish_with(staging, &ws, &source, |from, to, flags| {
            calls += 1;
            if calls == 1 {
                assert_eq!(flags, RenameFlags::RENAME_EXCHANGE);
                // Simulate a third party replacing the managed symlink right
                // after managed_link() validated it and before RENAME_EXCHANGE.
                fs::remove_file(to).unwrap();
                fs::rename(&foreign, to).unwrap();
            }
            renameat2(None, from, None, to, flags)
        })
        .unwrap_err();

        assert_eq!(calls, 2);
        assert!(err.to_string().contains("rolled back"), "{err:#}");
        assert!(ws.is_dir() && !fs::symlink_metadata(&ws).unwrap().is_symlink());
        assert_eq!(
            fs::read_to_string(ws.join("precious.txt")).unwrap(),
            "keep-me"
        );
        assert!(!staged_path.exists(), "staging dir should be cleaned up");
        if let Some(marker) = marker_path {
            assert!(!marker.exists(), "staging marker should be cleaned up");
        }
    }

    #[test]
    fn publish_keeps_displaced_entry_when_undo_exchange_fails() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("subvol");
        fs::create_dir(&source).unwrap();
        let ws = tmp.path().join("workspace");
        symlink(&source, &ws).unwrap();

        let staging = make_staged(tmp.path(), "ws-abc123");
        let staged_path = staging.path().to_path_buf();
        let marker_path = staging.marker.clone();
        let retained_path = displaced_path_for(&staged_path);
        let foreign = tmp.path().join("foreign-entry");
        fs::create_dir(&foreign).unwrap();
        fs::write(foreign.join("precious.txt"), "do-not-delete").unwrap();

        let mut calls = 0usize;
        let err = publish_with(staging, &ws, &source, |from, to, flags| {
            calls += 1;
            if calls == 1 {
                fs::remove_file(to).unwrap();
                fs::rename(&foreign, to).unwrap();
                renameat2(None, from, None, to, flags)
            } else {
                Err(Errno::EIO)
            }
        })
        .unwrap_err();

        assert_eq!(calls, 2);
        assert!(
            err.to_string().contains("displaced entry retained"),
            "{err:#}"
        );
        assert!(
            err.to_string()
                .contains(&retained_path.display().to_string()),
            "{err:#}"
        );
        assert!(
            !staged_path.exists(),
            "displaced entry moved out of staging prefix"
        );
        if let Some(marker) = marker_path {
            assert!(!marker.exists(), "staging marker removed before exchange");
        }
        assert_eq!(
            fs::read_to_string(retained_path.join("precious.txt")).unwrap(),
            "do-not-delete"
        );
    }

    #[test]
    fn publish_keeps_displaced_entry_when_destination_changes_again_during_undo() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("subvol");
        fs::create_dir(&source).unwrap();
        let ws = tmp.path().join("workspace");
        symlink(&source, &ws).unwrap();

        let staging = make_staged(tmp.path(), "ws-abc123");
        let staged_path = staging.path().to_path_buf();
        let marker_path = staging.marker.clone();
        let retained_path = displaced_path_for(&staged_path);
        let foreign_a = tmp.path().join("foreign-a");
        fs::create_dir(&foreign_a).unwrap();
        fs::write(foreign_a.join("a.txt"), "first").unwrap();
        let foreign_b = tmp.path().join("foreign-b");
        fs::create_dir(&foreign_b).unwrap();
        fs::write(foreign_b.join("b.txt"), "second").unwrap();

        let mut calls = 0usize;
        let err = publish_with(staging, &ws, &source, |from, to, flags| {
            calls += 1;
            if calls == 1 {
                fs::remove_file(to).unwrap();
                fs::rename(&foreign_a, to).unwrap();
            } else if calls == 2 {
                // Before undo exchange, the destination changes a second time,
                // so undo brings foreign_b (not our staged dir) to staged_path.
                fs::remove_dir_all(to).unwrap();
                fs::rename(&foreign_b, to).unwrap();
            }
            renameat2(None, from, None, to, flags)
        })
        .unwrap_err();

        assert_eq!(calls, 2);
        assert!(
            err.to_string()
                .contains("destination changed again during recovery"),
            "{err:#}"
        );
        assert_eq!(fs::read_to_string(ws.join("a.txt")).unwrap(), "first");
        assert!(!staged_path.exists());
        if let Some(marker) = marker_path {
            assert!(!marker.exists());
        }
        assert_eq!(
            fs::read_to_string(retained_path.join("b.txt")).unwrap(),
            "second"
        );
    }

    #[tokio::test]
    async fn retry_after_undo_enoent_preserves_retained_foreign_entry() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("subvol");
        fs::create_dir(&source).unwrap();
        fs::write(source.join("workspace.txt"), "subvol-data").unwrap();
        let ws = tmp.path().join("workspace");
        symlink(&source, &ws).unwrap();

        let staging = make_staged(tmp.path(), "ws-abcdef");
        let staged_path = staging.path().to_path_buf();
        let retained_path = displaced_path_for(&staged_path);
        let foreign = tmp.path().join("foreign-entry");
        fs::create_dir(&foreign).unwrap();
        fs::write(foreign.join("external.txt"), "must-survive-retry").unwrap();
        let moved_away = tmp.path().join("moved-away");

        // Reproduce an undo EXCHANGE ENOENT using real renameat2 calls:
        // 1. Concurrent replacement takes `ws` before the first EXCHANGE.
        // 2. First EXCHANGE puts our staged dir at `ws` and `foreign` at `staged_path`.
        // 3. Another actor moves `ws` away before the undo EXCHANGE, so undo fails ENOENT.
        let mut calls = 0usize;
        let err = publish_with(staging, &ws, &source, |from, to, flags| {
            calls += 1;
            if calls == 1 {
                fs::remove_file(to).unwrap();
                fs::rename(&foreign, to).unwrap();
            } else if calls == 2 {
                fs::rename(to, &moved_away).unwrap();
            }
            renameat2(None, from, None, to, flags)
        })
        .unwrap_err();
        assert_eq!(calls, 2);
        assert!(
            err.to_string().contains("displaced entry retained"),
            "{err:#}"
        );
        assert!(!ws.exists(), "destination should now be vacant");
        assert_eq!(
            fs::read_to_string(retained_path.join("external.txt")).unwrap(),
            "must-survive-retry"
        );

        // Retrying restore() accepts the now-vacant destination and runs stale
        // cleanup; the retained external directory must remain untouched.
        restore("ws-abcdef", &source, &ws).await.unwrap();
        assert_eq!(
            fs::read_to_string(ws.join("workspace.txt")).unwrap(),
            "subvol-data"
        );
        assert_eq!(
            fs::read_to_string(retained_path.join("external.txt")).unwrap(),
            "must-survive-retry"
        );
    }

    #[tokio::test]
    async fn retry_preserves_retained_foreign_entry_even_when_displaced_rename_is_blocked() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("subvol");
        fs::create_dir(&source).unwrap();
        fs::write(source.join("workspace.txt"), "subvol-data").unwrap();
        let ws = tmp.path().join("workspace");
        symlink(&source, &ws).unwrap();

        let staging = make_staged(tmp.path(), "ws-abcdef");
        let staged_path = staging.path().to_path_buf();
        let blocked_target = displaced_path_for(&staged_path);
        // Occupy the `.ws-ckpt-displaced.*` target so `retain_displaced` must
        // keep the foreign directory under its original `.ws-ckpt-recover.*` name.
        fs::create_dir(&blocked_target).unwrap();
        let foreign = tmp.path().join("foreign-entry");
        fs::create_dir(&foreign).unwrap();
        fs::write(foreign.join("external.txt"), "still-must-survive").unwrap();
        let moved_away = tmp.path().join("moved-away");

        let mut calls = 0usize;
        let err = publish_with(staging, &ws, &source, |from, to, flags| {
            calls += 1;
            if calls == 1 {
                fs::remove_file(to).unwrap();
                fs::rename(&foreign, to).unwrap();
            } else if calls == 2 {
                fs::rename(to, &moved_away).unwrap();
            }
            renameat2(None, from, None, to, flags)
        })
        .unwrap_err();
        assert!(
            err.to_string().contains("displaced entry retained"),
            "{err:#}"
        );
        assert_eq!(
            fs::read_to_string(staged_path.join("external.txt")).unwrap(),
            "still-must-survive"
        );

        // Even though the foreign directory stayed under `.ws-ckpt-recover.*`,
        // its `.staging` marker was removed before EXCHANGE, so retry leaves it intact.
        restore("ws-abcdef", &source, &ws).await.unwrap();
        assert_eq!(
            fs::read_to_string(ws.join("workspace.txt")).unwrap(),
            "subvol-data"
        );
        assert_eq!(
            fs::read_to_string(staged_path.join("external.txt")).unwrap(),
            "still-must-survive"
        );
    }

    #[test]
    fn publish_fails_closed_on_enosys_and_einval() {
        for errno in [Errno::ENOSYS, Errno::EINVAL] {
            let tmp = tempfile::tempdir().unwrap();
            let source = tmp.path().join("subvol");
            fs::create_dir(&source).unwrap();
            let ws = tmp.path().join("workspace");
            symlink(&source, &ws).unwrap();

            let staging = make_staged(tmp.path(), "ws-abc123");
            let staged_path = staging.path().to_path_buf();
            let marker_path = staging.marker.clone();
            let err =
                publish_with(staging, &ws, &source, |_from, _to, _flags| Err(errno)).unwrap_err();

            assert!(
                err.to_string()
                    .contains("does not support atomic recovery publication"),
                "{errno}: {err:#}"
            );
            assert!(fs::symlink_metadata(&ws).unwrap().is_symlink());
            assert_eq!(ws.canonicalize().unwrap(), source.canonicalize().unwrap());
            assert!(!staged_path.exists(), "staging dir should be cleaned up");
            if let Some(marker) = marker_path {
                assert!(!marker.exists(), "staging marker should be cleaned up");
            }
        }
    }

    #[test]
    fn cleanup_stale_staging_matches_complete_id_and_verified_identity_only() {
        let tmp = tempfile::tempdir().unwrap();
        let supports_handles = inspect_dir(tmp.path()).unwrap().handle.is_some();

        // 1. Genuine crashed staging dir for `ws-abcdef` (with restrictive modes).
        let (stale_base, stale_base_marker) =
            abandon_as_crash(make_staged(tmp.path(), "ws-abcdef"));
        let nested = stale_base.join("ro-subdir");
        fs::create_dir_all(&nested).unwrap();
        fs::write(nested.join("partial.txt"), "leftover").unwrap();
        fs::set_permissions(&nested, fs::Permissions::from_mode(0o555)).unwrap();
        fs::set_permissions(&stale_base, fs::Permissions::from_mode(0o555)).unwrap();

        // 2. Suffixed sibling workspace `ws-abcdef-2` must NOT match `ws-abcdef`.
        let (stale_suffixed, stale_suffixed_marker) =
            abandon_as_crash(make_staged(tmp.path(), "ws-abcdef-2"));
        fs::write(stale_suffixed.join("sibling.txt"), "keep-variant-2").unwrap();

        // 3. Another unrelated workspace `ws-def456`.
        let (other_ws, other_ws_marker) = abandon_as_crash(make_staged(tmp.path(), "ws-def456"));
        fs::write(other_ws.join("keep.txt"), "other").unwrap();

        // 4. Unmarked directory under `ws-abcdef`'s prefix must never be swept.
        let unmarked = tmp
            .path()
            .join(format!("{}unmarked", staging_dir_prefix("ws-abcdef")));
        fs::create_dir(&unmarked).unwrap();
        fs::write(unmarked.join("external.txt"), "unmarked-safe").unwrap();

        // 5. Different-inode replacement must never be deleted (only clear stale marker).
        let (replaced_dir, replaced_marker) =
            abandon_as_crash(make_staged(tmp.path(), "ws-abcdef"));
        let foreign_replacement = tmp.path().join("foreign-swap");
        fs::create_dir(&foreign_replacement).unwrap();
        fs::write(foreign_replacement.join("foreign.txt"), "wrong-inode").unwrap();
        fs::remove_dir_all(&replaced_dir).unwrap();
        fs::rename(&foreign_replacement, &replaced_dir).unwrap();

        // 6. Same-path delete+recreate (exercises real inode reuse on ext4/xfs)
        //    must preserve the replacement directory and clear the stale marker.
        let (recreated_dir, recreated_marker) =
            abandon_as_crash(make_staged(tmp.path(), "ws-abcdef"));
        fs::remove_dir_all(&recreated_dir).unwrap();
        fs::create_dir(&recreated_dir).unwrap();
        fs::write(recreated_dir.join("unrelated.txt"), "recreated-safe").unwrap();

        // 7. Explicit same-inode / stale-generation replacement (deterministic
        //    even on filesystems like tmpfs/btrfs that do not recycle inodes).
        let same_ino_dir = tmp
            .path()
            .join(format!("{}sameino1", staging_dir_prefix("ws-abcdef")));
        fs::create_dir(&same_ino_dir).unwrap();
        fs::write(same_ino_dir.join("precious.txt"), "same-inode-safe").unwrap();
        let same_ino_id = inspect_dir(&same_ino_dir).unwrap();
        let same_ino_marker = marker_path_for(&same_ino_dir).unwrap();
        let (stale_type, stale_bytes) = match &same_ino_id.handle {
            Some(handle) => {
                let mut mutated = handle.bytes.clone();
                if let Some(last) = mutated.last_mut() {
                    *last ^= 0xff;
                }
                (handle.handle_type, mutated)
            }
            None => (1, vec![0xde, 0xad, 0xbe, 0xef]),
        };
        fs::write(
            &same_ino_marker,
            format!(
                "{}\n{}\n{}:{}\n",
                encode_ws_id("ws-abcdef"),
                same_ino_id.ino,
                stale_type,
                hex::encode(&stale_bytes)
            ),
        )
        .unwrap();

        // 8. Legacy/incomplete inode-only marker (without file handle) must fail
        //    closed and preserve the directory.
        let legacy_dir = tmp
            .path()
            .join(format!("{}legacy01", staging_dir_prefix("ws-abcdef")));
        fs::create_dir(&legacy_dir).unwrap();
        fs::write(legacy_dir.join("keep.txt"), "legacy-marker-safe").unwrap();
        let legacy_meta = fs::symlink_metadata(&legacy_dir).unwrap();
        let legacy_marker = marker_path_for(&legacy_dir).unwrap();
        fs::write(
            &legacy_marker,
            format!("{}\n{}\n", encode_ws_id("ws-abcdef"), legacy_meta.ino()),
        )
        .unwrap();

        // 9. Symlink staging directory + marker must never be followed.
        let outside = tmp.path().join("outside-target");
        fs::create_dir(&outside).unwrap();
        fs::write(outside.join("safe.txt"), "untouched").unwrap();
        let sym_dir = tmp
            .path()
            .join(format!("{}symlink1", staging_dir_prefix("ws-abcdef")));
        symlink(&outside, &sym_dir).unwrap();
        let sym_marker = marker_path_for(&sym_dir).unwrap();
        let outside_id = inspect_dir(&outside).unwrap();
        if let Some(handle) = &outside_id.handle {
            fs::write(
                &sym_marker,
                format!(
                    "{}\n{}\n{}:{}\n",
                    encode_ws_id("ws-abcdef"),
                    outside_id.ino,
                    handle.handle_type,
                    hex::encode(&handle.bytes)
                ),
            )
            .unwrap();
        }

        cleanup_stale_staging(tmp.path(), "ws-abcdef");

        if supports_handles {
            assert!(
                !stale_base.exists(),
                "matching crashed dir should be removed"
            );
            assert!(
                !stale_base_marker.as_ref().unwrap().exists(),
                "matching crashed marker should be removed"
            );
            assert!(stale_suffixed_marker.as_ref().unwrap().exists());
            assert!(other_ws_marker.as_ref().unwrap().exists());
            assert!(
                !replaced_marker.as_ref().unwrap().exists(),
                "different-inode marker should be cleared"
            );
            assert!(
                !recreated_marker.as_ref().unwrap().exists(),
                "recreated-dir marker should be cleared"
            );
            assert!(!sym_marker.exists(), "symlink marker should be cleared");
        } else {
            assert!(stale_base_marker.is_none());
            // Restore writable bits so tempdir cleanup succeeds on non-handle FS.
            make_dirs_writable(&stale_base);
        }

        assert_eq!(
            fs::read_to_string(stale_suffixed.join("sibling.txt")).unwrap(),
            "keep-variant-2"
        );
        assert_eq!(
            fs::read_to_string(other_ws.join("keep.txt")).unwrap(),
            "other"
        );
        assert_eq!(
            fs::read_to_string(unmarked.join("external.txt")).unwrap(),
            "unmarked-safe"
        );
        assert_eq!(
            fs::read_to_string(replaced_dir.join("foreign.txt")).unwrap(),
            "wrong-inode"
        );
        assert_eq!(
            fs::read_to_string(recreated_dir.join("unrelated.txt")).unwrap(),
            "recreated-safe"
        );
        assert_eq!(
            fs::read_to_string(same_ino_dir.join("precious.txt")).unwrap(),
            "same-inode-safe"
        );
        assert!(
            !same_ino_marker.exists(),
            "same-inode stale-handle marker should be cleared"
        );
        assert_eq!(
            fs::read_to_string(legacy_dir.join("keep.txt")).unwrap(),
            "legacy-marker-safe"
        );
        assert!(fs::symlink_metadata(&sym_dir).unwrap().is_symlink());
        assert_eq!(
            fs::read_to_string(outside.join("safe.txt")).unwrap(),
            "untouched"
        );

        // Sweeping `ws-abcdef-2` reclaims only its own crashed staging dir.
        cleanup_stale_staging(tmp.path(), "ws-abcdef-2");
        if supports_handles {
            assert!(!stale_suffixed.exists());
            assert!(!stale_suffixed_marker.as_ref().unwrap().exists());
        }
        assert_eq!(
            fs::read_to_string(other_ws.join("keep.txt")).unwrap(),
            "other"
        );
    }

    #[tokio::test]
    async fn restore_rejects_symlinked_parent_and_grandparent_directories() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("subvol");
        fs::create_dir(&source).unwrap();
        fs::write(source.join("payload.txt"), "recovered").unwrap();

        // Case 1: direct parent is a symlink pointing outside.
        let outside = tmp.path().join("outside-etc");
        fs::create_dir(&outside).unwrap();
        let link_parent = tmp.path().join("link-parent");
        symlink(&outside, &link_parent).unwrap();
        let ws = link_parent.join("workspace");

        let err = restore("ws-symparent", &source, &ws).await.unwrap_err();
        assert!(err.to_string().contains("symlink"), "{err:#}");
        assert_eq!(
            fs::read_dir(&outside).unwrap().count(),
            0,
            "outside target directory must not receive staging dirs or workspace"
        );

        // Case 2: grandparent is a symlink pointing outside.
        let outside_sub = outside.join("sub");
        fs::create_dir(&outside_sub).unwrap();
        let ws_nested = link_parent.join("sub").join("workspace");
        let err = restore("ws-symgrand", &source, &ws_nested)
            .await
            .unwrap_err();
        assert!(err.to_string().contains("symlink"), "{err:#}");
        assert_eq!(
            fs::read_dir(&outside_sub).unwrap().count(),
            0,
            "outside nested directory must remain untouched"
        );
    }

    #[test]
    fn apply_staged_metadata_rejects_symlink_and_dir_swaps_without_chmodding_target() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("source");
        fs::create_dir(&source).unwrap();
        fs::set_permissions(&source, fs::Permissions::from_mode(0o755)).unwrap();
        let source_meta = fs::metadata(&source).unwrap();

        // Case 1: attacker replaces staging dir with a symlink to a sensitive file.
        let secret = tmp.path().join("secret-file");
        fs::write(&secret, "root-secret").unwrap();
        fs::set_permissions(&secret, fs::Permissions::from_mode(0o600)).unwrap();

        let staging = make_staged(tmp.path(), "ws-swap-link");
        let staged_path = staging.path().to_path_buf();
        fs::remove_dir_all(&staged_path).unwrap();
        symlink(&secret, &staged_path).unwrap();

        let err = apply_staged_metadata(&staging, &source_meta).unwrap_err();
        assert!(err.to_string().contains("replaced"), "{err:#}");
        assert_eq!(
            fs::symlink_metadata(&secret).unwrap().permissions().mode() & 0o777,
            0o600,
            "symlink target must not be chmodded"
        );
        // Drop must not delete the symlink or target.
        drop(staging);
        assert!(fs::symlink_metadata(&staged_path).unwrap().is_symlink());
        assert_eq!(fs::read_to_string(&secret).unwrap(), "root-secret");

        // Case 2: attacker replaces staging dir with a different regular directory.
        let staging2 = make_staged(tmp.path(), "ws-swap-dir");
        let staged_path2 = staging2.path().to_path_buf();
        let swapped = tmp.path().join("foreign-dir");
        fs::create_dir(&swapped).unwrap();
        fs::set_permissions(&swapped, fs::Permissions::from_mode(0o700)).unwrap();
        fs::remove_dir_all(&staged_path2).unwrap();
        fs::rename(&swapped, &staged_path2).unwrap();

        let err = apply_staged_metadata(&staging2, &source_meta).unwrap_err();
        assert!(err.to_string().contains("replaced"), "{err:#}");
        assert_eq!(
            fs::symlink_metadata(&staged_path2)
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o700,
            "swapped directory must not be chmodded"
        );
        drop(staging2);
        assert!(
            staged_path2.is_dir(),
            "swapped directory must not be deleted"
        );
    }

    #[test]
    fn make_dirs_writable_does_not_follow_symlinks() {
        let tmp = tempfile::tempdir().unwrap();
        let outside_ro = tmp.path().join("outside-ro");
        fs::create_dir(&outside_ro).unwrap();
        fs::set_permissions(&outside_ro, fs::Permissions::from_mode(0o500)).unwrap();

        let tree = tmp.path().join("tree");
        fs::create_dir(&tree).unwrap();
        symlink(&outside_ro, tree.join("link-out")).unwrap();

        make_dirs_writable(&tree);
        let mode = fs::symlink_metadata(&outside_ro)
            .unwrap()
            .permissions()
            .mode()
            & 0o777;
        // Restore writable bit before tempdir cleanup.
        fs::set_permissions(&outside_ro, fs::Permissions::from_mode(0o700)).unwrap();
        assert_eq!(mode, 0o500, "symlinked directory must not be chmodded");
    }

    #[tokio::test]
    async fn restore_aborts_when_parent_is_renamed_and_recreated_before_copy() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("subvol");
        fs::create_dir(&source).unwrap();
        fs::write(source.join("payload.txt"), "important-data").unwrap();

        let parent = tmp.path().join("parent");
        let parent_moved = tmp.path().join("parent-moved");
        fs::create_dir(&parent).unwrap();
        let ws = parent.join("workspace");
        symlink(&source, &ws).unwrap();

        let parent_for_hook = parent.clone();
        let moved_for_hook = parent_moved.clone();
        let err = restore_with_hooks(
            "ws-rename-precopy",
            &source,
            &ws,
            move |_staged| {
                fs::rename(&parent_for_hook, &moved_for_hook)?;
                fs::create_dir(&parent_for_hook)?;
                Ok(())
            },
            || Ok(()),
        )
        .await
        .unwrap_err();

        assert!(
            err.to_string().contains("parent directory") && err.to_string().contains("replaced"),
            "{err:#}"
        );
        assert_eq!(
            fs::read_dir(&parent).unwrap().count(),
            0,
            "recreated parent must not receive a stranded staging dir or workspace"
        );
        let moved_ws = parent_moved.join("workspace");
        assert!(
            fs::symlink_metadata(&moved_ws).unwrap().is_symlink(),
            "original managed symlink in moved parent must remain intact"
        );
        assert_eq!(
            fs::read_dir(&parent_moved).unwrap().count(),
            1,
            "staged directory and marker in moved parent must be cleaned up"
        );
        assert_eq!(
            fs::read_to_string(source.join("payload.txt")).unwrap(),
            "important-data"
        );
    }

    #[tokio::test]
    async fn restore_aborts_without_publishing_when_parent_is_renamed_and_recreated_during_copy() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("subvol");
        fs::create_dir(&source).unwrap();
        fs::write(source.join("payload.txt"), "important-data").unwrap();

        let parent = tmp.path().join("parent");
        let parent_moved = tmp.path().join("parent-moved");
        fs::create_dir(&parent).unwrap();
        let ws = parent.join("workspace");
        symlink(&source, &ws).unwrap();

        let parent_for_hook = parent.clone();
        let moved_for_hook = parent_moved.clone();
        let err = restore_with_hooks(
            "ws-rename-midcopy",
            &source,
            &ws,
            |_| Ok(()),
            move || {
                fs::rename(&parent_for_hook, &moved_for_hook)?;
                fs::create_dir(&parent_for_hook)?;
                Ok(())
            },
        )
        .await
        .unwrap_err();

        assert!(
            err.to_string().contains("parent directory") && err.to_string().contains("replaced"),
            "{err:#}"
        );
        assert_eq!(
            fs::read_dir(&parent).unwrap().count(),
            0,
            "recreated parent must remain untouched"
        );
        let moved_ws = parent_moved.join("workspace");
        assert!(
            fs::symlink_metadata(&moved_ws).unwrap().is_symlink(),
            "original managed symlink must not be replaced when parent changed"
        );
        assert_eq!(
            fs::read_dir(&parent_moved).unwrap().count(),
            1,
            "staged copy and marker in moved parent must be cleaned up on abort"
        );
        assert_eq!(
            fs::read_to_string(source.join("payload.txt")).unwrap(),
            "important-data"
        );
    }

    #[tokio::test]
    async fn restore_aborts_before_copy_if_staging_dir_is_swapped_with_symlink() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("subvol");
        fs::create_dir(&source).unwrap();
        fs::write(source.join("payload.txt"), "important-data").unwrap();

        let outside = tmp.path().join("outside-target");
        fs::create_dir(&outside).unwrap();

        let parent = tmp.path().join("parent");
        fs::create_dir(&parent).unwrap();
        let ws = parent.join("workspace");
        symlink(&source, &ws).unwrap();

        let outside_for_hook = outside.clone();
        let err = restore_with_hooks(
            "ws-swap-precopy",
            &source,
            &ws,
            move |staged| {
                fs::remove_dir_all(staged)?;
                symlink(&outside_for_hook, staged)?;
                Ok(())
            },
            || Ok(()),
        )
        .await
        .unwrap_err();

        assert!(err.to_string().contains("replaced"), "{err:#}");
        assert_eq!(
            fs::read_dir(&outside).unwrap().count(),
            0,
            "symlink target must not receive copied workspace contents"
        );
        assert!(fs::symlink_metadata(&ws).unwrap().is_symlink());
    }
}
