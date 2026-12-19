use std::os::fd::{AsFd, AsRawFd, BorrowedFd};
use std::path::Path;

use nix::errno::Errno;
use nix::fcntl::{AtFlags, OFlag};
use nix::sys::stat::Mode;
use nix::unistd::UnlinkatFlags;

use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::ns::paths::{relative_to_mount, resolve_path};
use crate::safe_fs;
use crate::service::MemoryService;

const TOOL: &str = "mem_remove";

/// Delete a file or directory.
/// - For directories, `recursive` MUST be true; otherwise `InvalidArgument`.
/// - The mount root and `.anolisa` meta dir cannot be targets (path resolver
///   already rejects the meta dir).
pub fn remove(svc: &MemoryService, path: &str, recursive: bool) -> Result<()> {
    let resolved = match resolve_path(&svc.mount, path) {
        Ok(p) => p,
        Err(e) => {
            svc.audit_log(
                AuditEntry::new(TOOL)
                    .path(path.to_string())
                    .error(e.to_string()),
            );
            return Err(e);
        }
    };

    let rel = relative_to_mount(&svc.mount, &resolved);
    let rel_path = Path::new(&rel);

    if let Err(e) = remove_in_root(
        svc.mount.root_fd.as_fd(),
        rel_path,
        &resolved,
        &rel,
        recursive,
    ) {
        svc.audit_log(AuditEntry::new(TOOL).path(rel).error(e.to_string()));
        return Err(e);
    }

    svc.audit_log(AuditEntry::new(TOOL).path(rel));
    Ok(())
}

/// Remove `rel_path` anchored to `root`:
/// 1. Open the parent directory via `safe_fs::open_in_root` (`RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS`).
/// 2. Classify the leaf via `fstatat(parent, name, AT_SYMLINK_NOFOLLOW)` so a
///    symlink is never followed or silently unlinked as a regular file.
/// 3. For directories, require `recursive` and delegate to `remove_dir_all_safe`;
///    for non-directories, unlink via `unlinkat(parent, name, NoRemoveDir)`.
fn remove_in_root(
    root: BorrowedFd<'_>,
    rel_path: &Path,
    resolved: &Path,
    rel: &str,
    recursive: bool,
) -> Result<()> {
    let name = rel_path
        .file_name()
        .ok_or_else(|| MemoryError::InvalidArgument(format!("'{rel}' has no file name")))?;
    let parent_path = rel_path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));

    let parent = safe_fs::open_in_root(
        root,
        parent_path,
        OFlag::O_PATH | OFlag::O_DIRECTORY,
        Mode::empty(),
    )
    .map_err(|e| match e {
        MemoryError::NotFound(_) => MemoryError::NotFound(rel.to_string()),
        MemoryError::PathOutsideMount(_) => MemoryError::PathOutsideMount(rel.to_string()),
        other => other,
    })?;

    let stat =
        match nix::sys::stat::fstatat(Some(parent.as_raw_fd()), name, AtFlags::AT_SYMLINK_NOFOLLOW)
        {
            Ok(st) => st,
            Err(Errno::ENOENT) => return Err(MemoryError::NotFound(rel.to_string())),
            Err(e) => return Err(std::io::Error::from_raw_os_error(e as i32).into()),
        };

    let ifmt = stat.st_mode & nix::libc::S_IFMT;
    if ifmt == nix::libc::S_IFLNK {
        return Err(MemoryError::PathOutsideMount(rel.to_string()));
    }

    if ifmt == nix::libc::S_IFDIR {
        if !recursive {
            return Err(MemoryError::InvalidArgument(format!(
                "'{rel}' is a directory; pass recursive=true to remove"
            )));
        }
        // Use sandboxed recursive delete that refuses to follow symlinks
        // inside the directory — std::fs::remove_dir_all would follow them
        // and could destroy targets outside the mount.
        safe_fs::remove_dir_all_safe(root, rel_path, resolved)?;
    } else {
        if rel.ends_with('/') {
            return Err(MemoryError::InvalidArgument(format!(
                "'{rel}' is not a directory"
            )));
        }
        nix::unistd::unlinkat(Some(parent.as_raw_fd()), name, UnlinkatFlags::NoRemoveDir).map_err(
            |e| match e {
                Errno::ENOENT => MemoryError::NotFound(rel.to_string()),
                other => MemoryError::Io(std::io::Error::from_raw_os_error(other as i32)),
            },
        )?;
    }

    Ok(())
}
