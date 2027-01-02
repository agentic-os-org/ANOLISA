use std::os::fd::AsFd;
use std::path::Path;

use walkdir::WalkDir;

use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::index::extractor::is_indexable;
use crate::ns::paths::relative_to_mount;
use crate::safe_fs;
use crate::service::MemoryService;

use super::memory_sovereignty::resolve_configured_agent_scope;

const TOOL: &str = "memory_get_context";
const PER_FILE_PREVIEW_BYTES: usize = 256;
const TOKEN_TO_BYTES: usize = 4;

/// Tier B: build a compact context summary by concatenating previews of the
/// most recently modified text files in the mount, capped to roughly
/// `max_tokens * 4` bytes.
///
/// Operates in two regimes depending on `[memory].agent_scope`:
/// - Unscoped (`"shared"` or empty): walks the file tree directly without
///   hitting the index, sorts by mtime descending, and emits markdown sections.
/// - Scoped (`"isolated"` or `"filter"`): requires `[memory.index].enabled = true`
///   and derives a path allowlist from `IndexHandle::scoped_paths` (`files.agent_id`),
///   failing closed if the index is disabled or `MCP_CLIENT_NAME` is missing/invalid.
///   Under scoped modes, newly written files become visible once indexed.
pub fn memory_get_context(svc: &MemoryService, max_tokens: usize) -> Result<String> {
    let client_name = std::env::var("MCP_CLIENT_NAME").ok();
    memory_get_context_with_client(svc, max_tokens, client_name.as_deref())
}

fn memory_get_context_with_client(
    svc: &MemoryService,
    max_tokens: usize,
    client_name: Option<&str>,
) -> Result<String> {
    let scope = resolve_configured_agent_scope(svc, client_name, TOOL)?;
    let allowed_paths = if let Some(scope_str) = scope.as_deref() {
        let index = svc.index.as_ref().ok_or_else(|| {
            MemoryError::NotImplemented(
                "scoped memory_get_context requires [memory.index].enabled = true; \
                 enable the index or set [memory].agent_scope = \"shared\"",
            )
        })?;
        index.scoped_paths(Some(scope_str))?
    } else {
        None
    };

    let max_bytes = max_tokens.saturating_mul(TOKEN_TO_BYTES);
    let meta_dir = svc.mount.meta_dir.clone();

    // Collect candidates with mtime. WalkDir gives us absolute paths;
    // we compute the mount-relative form early so we can route the actual
    // read through safe_fs (openat2 RESOLVE_BENEATH|RESOLVE_NO_SYMLINKS),
    // closing the symlink-swap TOCTOU window that std::fs::read_to_string
    // would leave open.
    let mut entries: Vec<(std::time::SystemTime, String, u64)> = Vec::new();
    let root = svc.mount.root.clone();
    for entry in WalkDir::new(&svc.mount.root)
        .follow_links(false)
        .into_iter()
        // Skip the OS-managed meta dir (.anolisa/) and the git mirror
        // (.git/) — neither is user memory. `.git/` was previously
        // leaked here (only the index worker excluded it), surfacing
        // git internals like `.git/logs/HEAD` as context. Share the
        // predicate with the worker via safe_fs::is_under_git.
        .filter_entry(|e| {
            !e.path().starts_with(&meta_dir) && !crate::safe_fs::is_under_git(e.path(), &root)
        })
    {
        let entry = match entry {
            Ok(e) => e,
            Err(_) => continue,
        };
        if !entry.file_type().is_file() {
            continue;
        }
        let rel = relative_to_mount(&svc.mount, entry.path());
        if let Some(allowed) = allowed_paths.as_ref() {
            if !allowed.contains(&rel) {
                continue;
            }
        }
        let meta = match entry.metadata() {
            Ok(m) => m,
            Err(_) => continue,
        };
        if !is_indexable(Path::new(&rel), meta.len()) {
            continue;
        }
        let mtime = meta.modified().unwrap_or(std::time::UNIX_EPOCH);
        entries.push((mtime, rel, meta.len()));
    }

    // Newest first (descending by mtime).
    entries.sort_by_key(|e| std::cmp::Reverse(e.0));

    let mut out = String::new();
    let mut bytes_used = 0;
    for (_, rel, _size) in entries {
        if bytes_used >= max_bytes {
            break;
        }
        let body = match safe_fs::read_to_string(svc.mount.root_fd.as_fd(), Path::new(&rel)) {
            Ok(b) => b,
            Err(_) => continue,
        };
        let preview = take_chars(&body, PER_FILE_PREVIEW_BYTES);

        let section = format!(
            "## {rel}\n\n{preview}{ellipsis}\n\n",
            ellipsis = if body.len() > preview.len() {
                "…"
            } else {
                ""
            }
        );
        if bytes_used + section.len() > max_bytes {
            // Truncate this last section to fit
            let remaining = max_bytes.saturating_sub(bytes_used);
            if remaining > 0 {
                out.push_str(&take_chars(&section, remaining));
            }
            break;
        }
        out.push_str(&section);
        bytes_used += section.len();
    }

    if out.is_empty() {
        out.push_str("(no memory files yet)");
    }

    svc.audit_log(AuditEntry::new(TOOL).bytes(out.len() as u64));
    Ok(out)
}

fn take_chars(s: &str, max_bytes: usize) -> String {
    if s.len() <= max_bytes {
        return s.to_string();
    }
    // Find a safe char boundary at or below max_bytes
    let mut idx = max_bytes;
    while idx > 0 && !s.is_char_boundary(idx) {
        idx -= 1;
    }
    s[..idx].to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::AppConfig;

    fn indexed_service_in(base: &Path, agent_scope: &str, index_enabled: bool) -> MemoryService {
        let mut config = AppConfig::default();
        config.global.user_id = "tester".to_string();
        config.memory.paths.base_dir = base.to_string_lossy().to_string();
        config.memory.session.base_dir = base.join("sessions").to_string_lossy().to_string();
        config.memory.mount.strategy = crate::mount::MountStrategyKind::Userland;
        config.memory.index.enabled = index_enabled;
        config.memory.git.enabled = false;
        config.memory.consolidation.enabled = false;
        config.memory.agent_scope = agent_scope.to_string();
        MemoryService::new(config).unwrap()
    }

    fn write_and_index(svc: &MemoryService, path: &str, content: &str, agent_id: Option<&str>) {
        svc.write(path, content, true).unwrap();
        let index = svc.index.as_ref().expect("index enabled");
        index
            .reindex_file(path, content, 1, content.len() as u64, agent_id)
            .unwrap();
    }

    #[test]
    fn memory_get_context_isolated_hides_other_agent_and_unscoped_notes() {
        let tmp = tempfile::tempdir().unwrap();
        let svc = indexed_service_in(tmp.path(), "isolated", true);

        write_and_index(
            &svc,
            "notes/alpha.md",
            "alpha secret codename zephyr",
            Some("alpha"),
        );
        write_and_index(
            &svc,
            "notes/beta.md",
            "beta secret codename quasar",
            Some("beta"),
        );
        write_and_index(&svc, "notes/shared.md", "unscoped shared note", None);

        let ctx = memory_get_context_with_client(&svc, 2048, Some("alpha")).unwrap();
        assert!(ctx.contains("zephyr"), "missing alpha note: {ctx}");
        assert!(!ctx.contains("quasar"), "leaked beta note: {ctx}");
        assert!(
            !ctx.contains("unscoped shared note"),
            "leaked unscoped note: {ctx}"
        );
    }

    #[test]
    fn memory_get_context_filter_keeps_own_and_unscoped_but_hides_other_agent() {
        let tmp = tempfile::tempdir().unwrap();
        let svc = indexed_service_in(tmp.path(), "filter", true);

        write_and_index(&svc, "notes/alpha.md", "alpha filter body", Some("alpha"));
        write_and_index(&svc, "notes/beta.md", "beta secret quasar", Some("beta"));
        write_and_index(&svc, "notes/shared.md", "shared filter body", None);

        let ctx = memory_get_context_with_client(&svc, 2048, Some("alpha")).unwrap();
        assert!(ctx.contains("alpha filter body"), "missing alpha: {ctx}");
        assert!(ctx.contains("shared filter body"), "missing shared: {ctx}");
        assert!(!ctx.contains("quasar"), "leaked beta note: {ctx}");
    }

    #[test]
    fn memory_get_context_fails_closed_when_scoped_identity_or_index_unavailable() {
        let tmp = tempfile::tempdir().unwrap();
        let svc_indexed = indexed_service_in(tmp.path(), "isolated", true);
        write_and_index(
            &svc_indexed,
            "notes/beta.md",
            "beta secret quasar",
            Some("beta"),
        );

        let err_missing = memory_get_context_with_client(&svc_indexed, 2048, None).unwrap_err();
        assert!(matches!(err_missing, MemoryError::InvalidArgument(_)));

        let tmp2 = tempfile::tempdir().unwrap();
        let svc_no_idx = indexed_service_in(tmp2.path(), "isolated", false);
        svc_no_idx
            .write("notes/beta.md", "beta secret quasar", true)
            .unwrap();
        let err_no_idx =
            memory_get_context_with_client(&svc_no_idx, 2048, Some("alpha")).unwrap_err();
        assert!(matches!(err_no_idx, MemoryError::NotImplemented(_)));
    }
}
