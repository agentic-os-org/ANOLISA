use std::os::fd::AsFd;
use std::path::Path;

use crate::audit::AuditEntry;
use crate::error::Result;
use crate::ns::paths::{relative_to_mount, resolve_path};
use crate::safe_fs;
use crate::service::MemoryService;

const TOOL: &str = "mem_mkdir";

/// Create a directory (creating parents as needed). Idempotent.
pub fn mkdir(svc: &MemoryService, path: &str) -> Result<()> {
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

    if let Err(e) = safe_fs::mkdir_all_in_root(svc.mount.root_fd.as_fd(), rel_path, &rel) {
        svc.audit_log(AuditEntry::new(TOOL).path(rel).error(e.to_string()));
        return Err(e);
    }

    svc.audit_log(AuditEntry::new(TOOL).path(rel));
    Ok(())
}
