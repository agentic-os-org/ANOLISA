use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::git_repo::LogEntry;
use crate::ns::paths::{relative_to_mount, resolve_path};
use crate::service::MemoryService;

const TOOL: &str = "mem_log";

/// Return recent git commits for this mount, optionally filtered by path.
/// Errors with NotImplemented when git isn't enabled in config.
pub fn mem_log(svc: &MemoryService, limit: usize, path: Option<&str>) -> Result<Vec<LogEntry>> {
    let raw_audit_path = match path {
        None | Some("") | Some(".") => "",
        Some(raw) => raw,
    };

    let git = match svc.git.as_ref() {
        Some(g) => g,
        None => {
            let err = MemoryError::NotImplemented(
                "git versioning is disabled; set [memory.git].enabled = true",
            );
            svc.audit_log(
                AuditEntry::new(TOOL)
                    .path(raw_audit_path)
                    .error(err.to_string()),
            );
            return Err(err);
        }
    };

    let filter_rel = match path {
        None | Some("") | Some(".") => None,
        Some(raw) => match resolve_path(&svc.mount, raw) {
            Ok(resolved) => Some(relative_to_mount(&svc.mount, &resolved)),
            Err(e) => {
                svc.audit_log(
                    AuditEntry::new(TOOL)
                        .path(raw.to_string())
                        .error(e.to_string()),
                );
                return Err(e);
            }
        },
    };

    let audit_path = filter_rel.as_deref().unwrap_or("");
    match crate::git_repo::log(&git.root, limit.max(1), filter_rel.as_deref()) {
        Ok(entries) => {
            svc.audit_log(
                AuditEntry::new(TOOL)
                    .path(audit_path)
                    .bytes(entries.len() as u64),
            );
            Ok(entries)
        }
        Err(e) => {
            svc.audit_log(AuditEntry::new(TOOL).path(audit_path).error(e.to_string()));
            Err(e)
        }
    }
}
