use std::os::fd::{AsFd, BorrowedFd};
use std::path::{Component, Path, PathBuf};

use nix::fcntl::OFlag;
use nix::sys::stat::Mode;

use super::service::SessionLogService;
use crate::error::{MemoryError, Result};
use crate::safe_fs;

/// Resolve a path inside `<session>/scratch/`. Same defense-in-depth rules as
/// the mount sandbox: relative only, no `..`, no `.`, no null bytes; no access
/// to the session root (meta.toml / log.jsonl) — only `scratch/`.
///
/// Every existing relative prefix is probed through a `SessionBase`-anchored
/// descriptor on `<sid>/scratch` using `RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS`,
/// rejecting external, ancestor, intra-scratch, and dangling symlinks uniformly
/// as `PathOutsideMount` without exposing a host existence oracle.
pub fn resolve_in_scratch(session: &SessionLogService, raw: &str) -> Result<PathBuf> {
    if raw.is_empty() {
        return Err(MemoryError::InvalidArgument("empty session path".into()));
    }
    let p = Path::new(raw);
    if p.is_absolute() {
        return Err(MemoryError::PathOutsideMount(raw.into()));
    }

    let mut segments = Vec::new();
    for comp in p.components() {
        match comp {
            Component::Normal(seg) => {
                let s = seg.to_str().ok_or_else(|| {
                    MemoryError::InvalidArgument(format!("non-utf8 segment in '{raw}'"))
                })?;
                if s.is_empty() || s.contains('\0') {
                    return Err(MemoryError::InvalidArgument(format!(
                        "invalid segment in '{raw}'"
                    )));
                }
                segments.push(seg);
            }
            Component::CurDir => {
                return Err(MemoryError::InvalidArgument(format!(
                    "'.' not allowed in '{raw}'"
                )));
            }
            Component::ParentDir => return Err(MemoryError::PathOutsideMount(raw.into())),
            Component::RootDir | Component::Prefix(_) => {
                return Err(MemoryError::PathOutsideMount(raw.into()));
            }
        }
    }

    // SAFETY: `session` owns its `SessionBase` for the duration of this borrow,
    // keeping the underlying directory descriptor open and valid.
    let base_fd = unsafe { BorrowedFd::borrow_raw(session.base().fd()) };
    let scratch_rel = Path::new(session.sid().as_str()).join("scratch");
    let scratch_dir = safe_fs::open_in_root(
        base_fd,
        &scratch_rel,
        OFlag::O_PATH | OFlag::O_DIRECTORY,
        Mode::empty(),
    )
    .map_err(|e| match e {
        MemoryError::PathOutsideMount(_) => MemoryError::PathOutsideMount(raw.into()),
        other => other,
    })?;

    let mut probe = PathBuf::new();
    for seg in segments {
        probe.push(seg);
        match safe_fs::metadata(scratch_dir.as_fd(), &probe) {
            Ok(meta) => {
                if !meta.is_dir() {
                    break;
                }
            }
            Err(MemoryError::NotFound(_)) => break,
            Err(MemoryError::PathOutsideMount(_)) => {
                return Err(MemoryError::PathOutsideMount(raw.into()));
            }
            Err(e) => return Err(e),
        }
    }

    Ok(session.scratch_root().join(p))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::session::{SessionId, SessionLogService};
    use tempfile::tempdir;

    fn setup() -> (tempfile::TempDir, SessionLogService) {
        let tmp = tempdir().unwrap();
        let svc = SessionLogService::start(
            tmp.path(),
            SessionId::from_string("ses_test").unwrap(),
            "alice",
            Some("test"),
            "user-alice",
            None,
        )
        .unwrap();
        (tmp, svc)
    }

    #[test]
    fn rejects_absolute() {
        let (_t, s) = setup();
        assert!(matches!(
            resolve_in_scratch(&s, "/etc/passwd"),
            Err(MemoryError::PathOutsideMount(_))
        ));
    }

    #[test]
    fn rejects_parent() {
        let (_t, s) = setup();
        assert!(matches!(
            resolve_in_scratch(&s, "../meta.toml"),
            Err(MemoryError::PathOutsideMount(_))
        ));
    }

    #[test]
    fn allows_normal() {
        let (_t, s) = setup();
        let p = resolve_in_scratch(&s, "draft/note.md").unwrap();
        assert!(p.starts_with(s.scratch_root()));
    }
}
