use std::os::fd::AsFd;
use std::path::Path;

use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::ns::paths::{relative_to_mount, resolve_path};
use crate::safe_fs;
use crate::service::MemoryService;

const TOOL: &str = "mem_mkdir";

fn audit_error(svc: &MemoryService, path: String, err: MemoryError) -> MemoryError {
    svc.audit_log(AuditEntry::new(TOOL).path(path).error(err.to_string()));
    err
}

/// Create a directory (creating parents as needed). Idempotent.
pub fn mkdir(svc: &MemoryService, path: &str) -> Result<()> {
    let resolved =
        resolve_path(&svc.mount, path).map_err(|e| audit_error(svc, path.to_string(), e))?;

    let rel = relative_to_mount(&svc.mount, &resolved);
    let rel_path = Path::new(&rel);

    // Guard against symlink traversal — std::fs::create_dir_all happily
    // follows symlinks, which would let mkdir create directories
    // outside the mount tree.
    safe_fs::assert_no_symlink_traversal(svc.mount.root_fd.as_fd(), rel_path)
        .map_err(|e| audit_error(svc, rel.clone(), e))?;

    match safe_fs::metadata(svc.mount.root_fd.as_fd(), rel_path) {
        Ok(meta) if meta.is_file() => {
            let err = MemoryError::InvalidArgument(format!("'{rel}' is a regular file"));
            return Err(audit_error(svc, rel, err));
        }
        Ok(_) => {}
        Err(MemoryError::NotFound(_)) => {}
        Err(e) => return Err(audit_error(svc, rel, e)),
    }

    safe_fs::create_dir_all_safe(svc.mount.root_fd.as_fd(), rel_path)
        .map_err(|e| audit_error(svc, rel.clone(), e))?;
    svc.audit_log(AuditEntry::new(TOOL).path(rel));
    Ok(())
}
