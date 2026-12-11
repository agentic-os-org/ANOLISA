use std::os::fd::AsFd;
use std::path::Path;

use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::ns::paths::{relative_to_mount, resolve_path};
use crate::safe_fs;
use crate::service::MemoryService;

const TOOL: &str = "mem_edit";

/// Replace exactly one occurrence, counting overlapping matches.
///
/// - `old_str` MUST occur exactly once in the file. Zero occurrences →
///   `InvalidArgument` error; multiple occurrences (including overlaps)
///   → ambiguity error.
/// - `new_str` may be empty (deletion).
pub fn edit(svc: &MemoryService, path: &str, old_str: &str, new_str: &str) -> Result<()> {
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

    if old_str.is_empty() {
        let err = MemoryError::InvalidArgument("old_str must not be empty".into());
        svc.audit_log(AuditEntry::new(TOOL).path(rel).error(err.to_string()));
        return Err(err);
    }

    // Held until return: covers the read, the match checks and the write,
    // so a concurrent mem_edit/mem_append/mem_write cannot be overwritten.
    let _lock = match super::write_lock::lock(svc) {
        Ok(l) => l,
        Err(e) => {
            svc.audit_log(AuditEntry::new(TOOL).path(rel).error(e.to_string()));
            return Err(e);
        }
    };

    // Size-check before slurping the file into RAM. mem_write/mem_append
    // are capped, but a file on disk can still exceed max_read_bytes if
    // populated by an external tool or by raising the write cap mid-flight.
    // Without this, an attacker who can grow the file (or operator who
    // dropped a multi-GB log into the mount) makes mem_edit OOM the
    // process. Use the same cap as mem_read for symmetry.
    let cap = svc.config.memory.max_read_bytes;
    if let Ok(meta) = safe_fs::metadata(svc.mount.root_fd.as_fd(), rel_path) {
        if meta.len() > cap {
            let err = MemoryError::InvalidArgument(format!(
                "file '{rel}' exceeds edit limit: {} > {} bytes",
                meta.len(),
                cap
            ));
            svc.audit_log(AuditEntry::new(TOOL).path(rel).error(err.to_string()));
            return Err(err);
        }
    }

    let body = match safe_fs::read_to_string(svc.mount.root_fd.as_fd(), rel_path) {
        Ok(b) => b,
        Err(e) => {
            svc.audit_log(AuditEntry::new(TOOL).path(rel).error(e.to_string()));
            return Err(e);
        }
    };
    let Some(first) = body.find(old_str) else {
        let err = MemoryError::InvalidArgument(format!("old_str not found in '{rel}'"));
        svc.audit_log(AuditEntry::new(TOOL).path(rel).error(err.to_string()));
        return Err(err);
    };
    // Search after the first character, not the whole match: a second
    // occurrence can overlap the first. old_str is nonempty, and advancing
    // by a character keeps the search on a UTF-8 boundary. Stop at the second
    // match because further matches cannot change the ambiguity decision.
    let next = first + old_str.chars().next().map_or(0, char::len_utf8);
    if body[next..].contains(old_str) {
        let err = MemoryError::InvalidArgument(format!(
            "old_str matches multiple occurrences in '{rel}' — provide more context to disambiguate"
        ));
        svc.audit_log(AuditEntry::new(TOOL).path(rel).error(err.to_string()));
        return Err(err);
    }

    let updated = body.replacen(old_str, new_str, 1);
    let bytes = match safe_fs::write_atomic(
        svc.mount.root_fd.as_fd(),
        Path::new(svc.mount.meta_dir_name()),
        rel_path,
        updated.as_bytes(),
    ) {
        Ok(n) => n,
        Err(e) => {
            svc.audit_log(AuditEntry::new(TOOL).path(rel).error(e.to_string()));
            return Err(e);
        }
    };

    svc.audit_log(AuditEntry::new(TOOL).path(rel).bytes(bytes));

    Ok(())
}
