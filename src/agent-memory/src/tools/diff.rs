use std::os::fd::AsFd;
use std::path::Path;

use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::ns::paths::{relative_to_mount, resolve_path};
use crate::safe_fs;
use crate::service::MemoryService;

const TOOL: &str = "mem_diff";

/// Return a unified-diff string between two files. Both must exist and be
/// UTF-8 text.
pub fn diff(svc: &MemoryService, path1: &str, path2: &str) -> Result<String> {
    let r1 = match resolve_path(&svc.mount, path1) {
        Ok(p) => p,
        Err(e) => {
            svc.audit_log(
                AuditEntry::new(TOOL)
                    .path(path1.to_string())
                    .error(e.to_string()),
            );
            return Err(e);
        }
    };
    let r2 = match resolve_path(&svc.mount, path2) {
        Ok(p) => p,
        Err(e) => {
            svc.audit_log(
                AuditEntry::new(TOOL)
                    .path(path2.to_string())
                    .error(e.to_string()),
            );
            return Err(e);
        }
    };

    let rel1 = relative_to_mount(&svc.mount, &r1);
    let rel2 = relative_to_mount(&svc.mount, &r2);

    let body1 = read_diff_input(svc, &rel1)?;
    let body2 = read_diff_input(svc, &rel2)?;
    let mut options = diffy::DiffOptions::new();
    options
        .set_original_filename(rel1.clone())
        .set_modified_filename(rel2.clone());
    let patch = options.create_patch(&body1, &body2);
    let mut formatted = patch.to_string();
    if rel1.contains(&['\n', '\t', '\r'][..]) || rel2.contains(&['\n', '\t', '\r'][..]) {
        // diffy 0.4 escapes these filename characters as backslash + the
        // literal control, while its parser expects the printable escape.
        // NUL is excluded because it cannot occur in a filesystem path.
        // An empty patch gives the exact header prefix, including any embedded
        // newlines, so only filenames are repaired and hunks stay untouched.
        let headers = options.create_patch("", "").to_string();
        let repaired = headers
            .replace("\\\n", "\\n")
            .replace("\\\t", "\\t")
            .replace("\\\r", "\\r");
        let hunks = match formatted.strip_prefix(&headers) {
            Some(hunks) => hunks,
            None => {
                let err = MemoryError::Other("diff formatter returned inconsistent headers".into());
                svc.audit_log(
                    AuditEntry::new(TOOL)
                        .path(format!("{rel1} <-> {rel2}"))
                        .error(err.to_string()),
                );
                return Err(err);
            }
        };
        formatted = format!("{repaired}{hunks}");
    }

    svc.audit_log(
        AuditEntry::new(TOOL)
            .path(format!("{rel1} <-> {rel2}"))
            .bytes(formatted.len() as u64),
    );

    Ok(formatted)
}

fn read_diff_input(svc: &MemoryService, rel: &str) -> Result<String> {
    let rel_path = Path::new(rel);
    let meta = match safe_fs::metadata(svc.mount.root_fd.as_fd(), rel_path) {
        Ok(m) => m,
        Err(e) => {
            svc.audit_log(
                AuditEntry::new(TOOL)
                    .path(rel.to_string())
                    .error(e.to_string()),
            );
            return Err(e);
        }
    };
    if !meta.is_file() {
        let err = MemoryError::InvalidArgument(format!("'{rel}' is not a file"));
        svc.audit_log(
            AuditEntry::new(TOOL)
                .path(rel.to_string())
                .error(err.to_string()),
        );
        return Err(err);
    }

    let cap = svc.config.memory.max_read_bytes;
    if meta.len() > cap {
        let err = MemoryError::InvalidArgument(format!(
            "file '{rel}' exceeds read limit: {} > {} bytes",
            meta.len(),
            cap
        ));
        svc.audit_log(
            AuditEntry::new(TOOL)
                .path(rel.to_string())
                .error(err.to_string()),
        );
        return Err(err);
    }

    match safe_fs::read_to_string(svc.mount.root_fd.as_fd(), rel_path) {
        Ok(b) => Ok(b),
        Err(e) => {
            svc.audit_log(
                AuditEntry::new(TOOL)
                    .path(rel.to_string())
                    .error(e.to_string()),
            );
            Err(e)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn setup(max_read_bytes: u64) -> (tempfile::TempDir, MemoryService) {
        let tmp = tempfile::tempdir().unwrap();
        let mut config = crate::config::AppConfig::default();
        config.memory.paths.base_dir = tmp.path().to_string_lossy().to_string();
        config.memory.index.enabled = false;
        config.memory.git.enabled = false;
        config.memory.mount.strategy = crate::mount::MountStrategyKind::Userland;
        config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().to_string();
        config.memory.max_read_bytes = max_read_bytes;
        let svc = MemoryService::new(config).unwrap();
        (tmp, svc)
    }

    #[test]
    fn diff_rejects_file_exceeding_max_read_bytes() {
        let (_tmp, svc) = setup(16);
        svc.write("notes/small.md", "hello\n", false).unwrap();
        svc.write("notes/large.md", &"x".repeat(32), false).unwrap();

        let err1 = diff(&svc, "notes/large.md", "notes/small.md").unwrap_err();
        assert!(
            matches!(err1, MemoryError::InvalidArgument(ref msg) if msg.contains("exceeds read limit")),
            "expected InvalidArgument read limit error for path1, got {err1:?}"
        );

        let err2 = diff(&svc, "notes/small.md", "notes/large.md").unwrap_err();
        assert!(
            matches!(err2, MemoryError::InvalidArgument(ref msg) if msg.contains("exceeds read limit")),
            "expected InvalidArgument read limit error for path2, got {err2:?}"
        );
    }

    #[test]
    fn diff_rejects_directory_as_invalid_argument() {
        let (_tmp, svc) = setup(1024);
        svc.write("notes/a.md", "hello\n", false).unwrap();

        let err = diff(&svc, "notes", "notes/a.md").unwrap_err();
        assert!(
            matches!(err, MemoryError::InvalidArgument(ref msg) if msg.contains("is not a file")),
            "expected InvalidArgument for directory input, got {err:?}"
        );
    }

    #[test]
    fn diff_allows_files_within_max_read_bytes() {
        let (_tmp, svc) = setup(64);
        svc.write("notes/a.md", "line1\n", false).unwrap();
        svc.write("notes/b.md", "line2\n", false).unwrap();

        let patch = diff(&svc, "notes/a.md", "notes/b.md").unwrap();
        assert!(patch.contains("-line1"));
        assert!(patch.contains("+line2"));
    }
}
