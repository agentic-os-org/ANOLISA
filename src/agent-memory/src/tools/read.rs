use std::io::Read;
use std::os::fd::AsFd;
use std::path::Path;

use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::ns::paths::{relative_to_mount, resolve_path};
use crate::safe_fs;
use crate::service::MemoryService;

const TOOL: &str = "mem_read";

pub(crate) fn read_limited<R: Read>(mut reader: R, cap: u64, rel: &str) -> Result<String> {
    let mut body = Vec::new();
    reader
        .by_ref()
        .take(cap.saturating_add(1))
        .read_to_end(&mut body)?;
    if body.len() as u64 > cap {
        return Err(MemoryError::InvalidArgument(format!(
            "file '{rel}' exceeds read limit: {} > {cap} bytes",
            body.len()
        )));
    }
    String::from_utf8(body).map_err(|error| {
        let invalid = std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            format!("file '{rel}' is not valid UTF-8 text: {error}"),
        );
        MemoryError::Io(invalid)
    })
}

/// Read a file's contents as UTF-8 text.
pub fn read(svc: &MemoryService, path: &str) -> Result<String> {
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

    // metadata() refuses to follow symlinks; if the path is a dir we
    // surface InvalidArgument rather than a noisy I/O error from read.
    let meta = match safe_fs::metadata(svc.mount.root_fd.as_fd(), rel_path) {
        Ok(m) => m,
        Err(e) => {
            svc.audit_log(AuditEntry::new(TOOL).path(rel).error(e.to_string()));
            return Err(e);
        }
    };
    if !meta.is_file() {
        let err = MemoryError::InvalidArgument(format!("'{rel}' is not a file"));
        svc.audit_log(AuditEntry::new(TOOL).path(rel).error(err.to_string()));
        return Err(err);
    }

    // Reject files exceeding the configured read cap to prevent multi-GB
    // blobs from exhausting memory in the JSON-RPC response.
    let cap = svc.config.memory.max_read_bytes;
    if meta.len() > cap {
        let err = MemoryError::InvalidArgument(format!(
            "file '{rel}' exceeds read limit: {} > {} bytes",
            meta.len(),
            cap
        ));
        svc.audit_log(AuditEntry::new(TOOL).path(rel).error(err.to_string()));
        return Err(err);
    }

    let result = safe_fs::open_read(svc.mount.root_fd.as_fd(), rel_path)
        .and_then(|file| read_limited(file, cap, &rel));
    let body = match result {
        Ok(b) => b,
        Err(e) => {
            svc.audit_log(AuditEntry::new(TOOL).path(rel).error(e.to_string()));
            return Err(e);
        }
    };
    let bytes = body.len() as u64;

    svc.audit_log(AuditEntry::new(TOOL).path(rel).bytes(bytes));

    Ok(body)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn bounded_read_accepts_file_at_cap() {
        let body = read_limited(Cursor::new(b"0123456789"), 10, "notes/a.md").unwrap();
        assert_eq!(body, "0123456789");
    }

    #[test]
    fn bounded_read_rejects_file_grown_past_cap() {
        let err = read_limited(Cursor::new(b"0123456789"), 5, "notes/a.md").unwrap_err();
        assert!(
            matches!(err, MemoryError::InvalidArgument(ref msg) if msg.contains("exceeds read limit")),
            "expected read-limit error, got {err:?}"
        );
    }

    #[test]
    fn bounded_read_accepts_empty_file_with_zero_cap() {
        assert_eq!(
            read_limited(Cursor::new(b""), 0, "notes/empty.md").unwrap(),
            ""
        );
    }

    #[test]
    fn bounded_read_rejects_non_utf8_text_and_names_file() {
        let err =
            read_limited(Cursor::new([0xff, 0xfe, 0x00, b'a']), 8, "notes/bin.dat").unwrap_err();
        assert!(
            matches!(&err, MemoryError::Io(io) if io.kind() == std::io::ErrorKind::InvalidData),
            "expected InvalidData error, got {err:?}"
        );
        let message = err.to_string();
        assert!(
            message.contains("UTF-8"),
            "message lost UTF-8 wording: {message}"
        );
        assert!(
            message.contains("notes/bin.dat"),
            "message lost the file name: {message}"
        );
    }

    #[test]
    fn bounded_read_reports_limit_when_cap_splits_utf8() {
        let err = read_limited(Cursor::new("éx".as_bytes()), 1, "notes/accent.md").unwrap_err();
        assert!(
            matches!(err, MemoryError::InvalidArgument(ref msg) if msg.contains("exceeds read limit")),
            "expected read-limit error, got {err:?}"
        );
    }
}
