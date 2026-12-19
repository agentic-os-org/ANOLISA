use std::io::Read as _;
use std::os::fd::{AsFd, BorrowedFd};
use std::path::Path;

use nix::fcntl::OFlag;
use nix::sys::stat::Mode;

use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::ns::MountPoint;
use crate::ns::paths::{relative_to_mount, resolve_for_create};
use crate::safe_fs;
use crate::service::MemoryService;
use crate::session::SessionLogService;
use crate::session::paths::resolve_in_scratch;

const TOOL: &str = "mem_promote";

/// Copy a file from the active session's `scratch/` to the persistent Memory
/// Store. The source path is sandboxed against the session scratch root; the
/// destination is sandboxed against the mount root and must not already exist.
pub fn promote(svc: &MemoryService, session_path: &str, store_path: &str) -> Result<u64> {
    let audit_path = format!("{session_path} -> {store_path}");
    let session = match svc.session.as_ref() {
        Some(s) => s,
        None => {
            let err = MemoryError::NotImplemented(
                "session log unavailable; check MEMORY_SESSION_DIR / /run/anolisa permissions",
            );
            svc.audit_log(
                AuditEntry::new(TOOL)
                    .path(audit_path)
                    .error(err.to_string()),
            );
            return Err(err);
        }
    };

    match promote_in_root(
        session,
        session_path,
        store_path,
        &svc.mount,
        svc.config.memory.max_read_bytes,
    ) {
        Ok(bytes) => {
            svc.audit_log(AuditEntry::new(TOOL).path(audit_path).bytes(bytes));
            Ok(bytes)
        }
        Err(e) => {
            svc.audit_log(AuditEntry::new(TOOL).path(audit_path).error(e.to_string()));
            Err(e)
        }
    }
}

pub(crate) fn promote_in_root(
    session: &SessionLogService,
    session_path: &str,
    store_path: &str,
    mount: &MountPoint,
    max_bytes: u64,
) -> Result<u64> {
    let src_resolved = resolve_in_scratch(session, session_path)?;
    let src_rel = src_resolved
        .strip_prefix(session.scratch_root())
        .map_err(|_| MemoryError::PathOutsideMount(session_path.into()))?;

    // SAFETY: `session` keeps its `SessionBase` alive for the duration of this
    // call, so the directory descriptor remains open and valid.
    let base_fd = unsafe { BorrowedFd::borrow_raw(session.base().fd()) };
    let scratch_rel = Path::new(session.sid().as_str()).join("scratch");
    let scratch_dir = safe_fs::open_in_root(
        base_fd,
        &scratch_rel,
        OFlag::O_PATH | OFlag::O_DIRECTORY,
        Mode::empty(),
    )
    .map_err(|e| match e {
        MemoryError::PathOutsideMount(_) => MemoryError::PathOutsideMount(session_path.into()),
        other => other,
    })?;

    // Open source anchored to `scratch_dir` with O_NONBLOCK so a planted FIFO
    // cannot hang the worker, and RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS so no
    // symlink swap can read outside `scratch/`.
    let src_file = safe_fs::open_in_root(
        scratch_dir.as_fd(),
        src_rel,
        OFlag::O_RDONLY | OFlag::O_NONBLOCK,
        Mode::empty(),
    )
    .map_err(|e| match e {
        MemoryError::NotFound(_) => MemoryError::NotFound(session_path.into()),
        MemoryError::PathOutsideMount(_) => MemoryError::PathOutsideMount(session_path.into()),
        other => other,
    })?;

    let src_meta = src_file.metadata()?;
    if !src_meta.is_file() {
        return Err(MemoryError::InvalidArgument(format!(
            "scratch path '{session_path}' is not a file"
        )));
    }

    let src_size = src_meta.len();
    if src_size > max_bytes {
        return Err(MemoryError::InvalidArgument(format!(
            "scratch file '{session_path}' is {} bytes, exceeds promote limit of {} bytes",
            src_size, max_bytes
        )));
    }

    // Bounded read: cap to max_bytes + 1 so a concurrent writer appending to
    // the scratch file cannot cause unbounded memory allocation.
    let mut content = Vec::with_capacity(src_size.min(max_bytes) as usize);
    src_file
        .take(max_bytes.saturating_add(1))
        .read_to_end(&mut content)?;
    if content.len() as u64 > max_bytes {
        return Err(MemoryError::InvalidArgument(format!(
            "scratch file '{session_path}' grew to at least {} bytes during read, exceeds promote limit of {} bytes",
            content.len(),
            max_bytes
        )));
    }

    let dst = resolve_for_create(mount, store_path)?;
    let rel = relative_to_mount(mount, &dst);
    let rel_path = Path::new(&rel);

    if let Some(parent) = rel_path.parent().filter(|p| !p.as_os_str().is_empty()) {
        safe_fs::mkdir_all_in_root(mount.root_fd.as_fd(), parent, &rel)?;
    }

    // `write_create_new` uses openat2(O_CREAT|O_EXCL) anchored to `root_fd` and
    // unlinks the incomplete destination on write/flush failure (e.g. RLIMIT_FSIZE).
    safe_fs::write_create_new(mount.root_fd.as_fd(), rel_path, &content)
}
