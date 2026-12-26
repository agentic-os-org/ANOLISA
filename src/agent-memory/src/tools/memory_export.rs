//! Memory export — serialize the memory store to Anolisa Memory Archive (AMA) JSON.
//!
//! AMA format:
//! ```json
//! {
//!   "version": "1.0",
//!   "format": "anolisa-memory-archive",
//!   "exported_at": "<RFC3339>",
//!   "agent_id": "<MCP_CLIENT_NAME or unknown>",
//!   "user_id": "<user_id>",
//!   "total_memories": N,
//!   "memories": [{ "path", "frontmatter", "content" }],
//!   "tasks": [{ "path", "frontmatter", "content" }],
//!   "stats": { "by_category", "by_source", "total_bytes" }
//! }
//! ```

use std::collections::HashMap;
use std::os::fd::AsFd;

use chrono::Utc;
use serde::{Deserialize, Serialize};
use walkdir::WalkDir;

use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::service::MemoryService;

/// One exported memory entry.
#[derive(Debug, Serialize, Deserialize)]
pub struct ExportedMemory {
    /// Mount-relative path (e.g. "facts/lesson/01J5.md").
    pub path: String,
    /// Parsed frontmatter key-value pairs.
    pub frontmatter: HashMap<String, String>,
    /// Markdown body (after frontmatter).
    pub content: String,
}

/// Export statistics.
#[derive(Debug, Default, Serialize, Deserialize)]
pub struct ExportStats {
    pub by_category: HashMap<String, usize>,
    pub by_source: HashMap<String, usize>,
    pub total_bytes: u64,
}

/// The complete AMA export document.
#[derive(Debug, Serialize, Deserialize)]
pub struct AmaArchive {
    pub version: String,
    pub format: String,
    pub exported_at: String,
    pub agent_id: String,
    pub user_id: String,
    pub total_memories: usize,
    pub memories: Vec<ExportedMemory>,
    pub tasks: Vec<ExportedMemory>,
    pub stats: ExportStats,
}

/// Export filter options.
pub struct ExportFilter {
    /// Filter by category (e.g. "lesson", "interest"). None = all.
    pub category: Option<String>,
    /// Filter by source ("auto-consolidation", "manual-observe"). None = all.
    pub source: Option<String>,
    /// Include tasks in export. Default: true. When false, the `tasks/`
    /// subtree is excluded without traversing directories or reading files.
    pub include_tasks: bool,
}

impl Default for ExportFilter {
    fn default() -> Self {
        Self {
            category: None,
            source: None,
            include_tasks: true,
        }
    }
}

/// Read fields for filtering, and return a separate body only if the flat AMA
/// map can represent the header. Otherwise export the original Markdown whole.
pub(crate) fn parse_frontmatter(content: &str) -> (HashMap<String, String>, Option<&str>) {
    // Shared fence rule: a closing fence that ends the file (no trailing
    // newline) still closes the block, so such a file no longer exports with
    // an empty frontmatter map (GH-3580).
    let Some((fm_str, body)) = super::frontmatter::split(content) else {
        return (HashMap::new(), None);
    };
    parse_fields(fm_str, body)
}

fn parse_fields<'a>(fm_str: &str, body: &'a str) -> (HashMap<String, String>, Option<&'a str>) {
    let mut fm = HashMap::new();
    const ITEM: &str = "  - ";
    let mut lines = fm_str.lines().peekable();
    let mut items = Vec::new();
    let mut complete = true;
    while let Some(line) = lines.next() {
        if line.trim().is_empty() {
            continue;
        }
        if line.starts_with(ITEM) {
            // A list item without a preceding field is ordinary text.
            complete = false;
            continue;
        }
        let (key, value) = if let Some((key, value)) = line.split_once(": ") {
            (key, value.trim().to_owned())
        } else if let Some(key) = line.strip_suffix(':') {
            items.clear();
            while let Some(item) = lines.next_if(|line| line.starts_with(ITEM)) {
                items.push(item[ITEM.len()..].trim());
            }
            let json = serde_json::to_string(&items).unwrap_or_else(|_| "[]".to_owned());
            (key, json)
        } else {
            complete = false;
            continue;
        };
        if key.is_empty()
            || key.starts_with(char::is_whitespace)
            || key.starts_with('#')
            || key.starts_with("- ")
        {
            complete = false;
        }
        if fm.insert(key.trim().to_owned(), value).is_some() {
            // A map cannot retain both occurrences of a repeated label.
            complete = false;
        }
    }
    let body = (complete && !fm.is_empty()).then_some(body);
    (fm, body)
}

/// Export the memory store to AMA JSON format.
///
/// Returns an error if an included directory cannot be traversed or a Markdown
/// file cannot be read as UTF-8, rather than returning an incomplete archive.
/// A missing mount root is an error, not an empty store. Failures are audited
/// best-effort; an unavailable store may also prevent persisting the audit.
pub fn memory_export(svc: &MemoryService, filter: &ExportFilter) -> Result<String> {
    let mut memories = Vec::new();
    let mut tasks = Vec::new();
    let mut stats = ExportStats::default();

    let meta_dir = svc.mount.meta_dir.clone();
    let tasks_dir = svc.mount.root.join("tasks");

    for entry in WalkDir::new(&svc.mount.root)
        .follow_links(false)
        .into_iter()
        .filter_entry(|e| {
            // Prune excluded subtrees before descent so their I/O failures
            // cannot prevent exporting the requested memories.
            !e.path().starts_with(&meta_dir)
                && (filter.include_tasks || !e.path().starts_with(&tasks_dir))
        })
    {
        let entry = entry.map_err(|e| {
            let path = e.path().unwrap_or(&svc.mount.root);
            let relative = path.strip_prefix(&svc.mount.root).unwrap_or(path);
            let relative = if relative.as_os_str().is_empty() {
                ".".into()
            } else {
                relative.to_string_lossy().into_owned()
            };
            let kind = e.io_error().map_or(std::io::ErrorKind::Other, |e| e.kind());
            let operation = if relative == "." && kind == std::io::ErrorKind::NotFound {
                "mount root is missing"
            } else {
                "scan failed"
            };
            export_io_error(svc, &relative, operation, std::io::Error::new(kind, e))
        })?;
        if !entry.file_type().is_file() {
            continue;
        }
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("md") {
            continue;
        }

        let rel = path.strip_prefix(&svc.mount.root).unwrap_or(path);
        let rel_path = rel.to_string_lossy().to_string();

        // Read via the mount root fd with openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS)
        // so a file or ancestor swapped for a symlink after WalkDir discovery cannot
        // exfiltrate files outside the mount. Pass the raw `rel` bytes rather than
        // lossy `rel_path` so non-UTF-8 filenames still resolve.
        let mut content = match crate::safe_fs::read_to_string(svc.mount.root_fd.as_fd(), rel) {
            Ok(c) => c,
            Err(MemoryError::Io(e)) => {
                return Err(export_io_error(svc, &rel_path, "cannot read", e));
            }
            Err(MemoryError::NotFound(_)) => {
                return Err(export_io_error(
                    svc,
                    &rel_path,
                    "cannot read",
                    std::io::Error::from_raw_os_error(nix::errno::Errno::ENOENT as i32),
                ));
            }
            Err(e) => {
                svc.audit_log(
                    AuditEntry::new("mem_export")
                        .path(&rel_path)
                        .error(e.to_string()),
                );
                return Err(e);
            }
        };

        let is_task = rel_path.starts_with("tasks/");
        let (frontmatter, body) = if is_task {
            // Preserve the existing export behavior for other Markdown under
            // tasks/, including files whose closing fence ends at EOF.
            match super::frontmatter::split_task(&content) {
                Some((header, body)) => parse_fields(header, body),
                None => parse_frontmatter(&content),
            }
        } else {
            parse_frontmatter(&content)
        };

        // Apply category filter
        if let Some(ref cat) = filter.category {
            // Only facts/<category>/... encodes a category in the path.
            let path_cat = rel_path
                .strip_prefix("facts/")
                .and_then(|path| path.split_once('/'))
                .map(|(category, _)| category);
            if frontmatter.get("category") != Some(cat) && path_cat != Some(cat.as_str()) {
                continue;
            }
        }

        // Apply source filter
        if let Some(ref src) = filter.source {
            let entry_source = frontmatter.get("source").cloned().unwrap_or_default();
            if &entry_source != src {
                continue;
            }
        }

        let entries = if is_task {
            &mut tasks
        } else {
            if let Some(cat) = frontmatter.get("category") {
                *stats.by_category.entry(cat.clone()).or_insert(0) += 1;
            }
            if let Some(src) = frontmatter.get("source") {
                *stats.by_source.entry(src.clone()).or_insert(0) += 1;
            }
            stats.total_bytes += content.len() as u64;
            &mut memories
        };
        let fields = if let Some(body) = body {
            let header_len = content.len() - body.len();
            content.drain(..header_len);
            frontmatter
        } else {
            // An empty field map tells even older importers to write content verbatim.
            HashMap::new()
        };
        entries.push(ExportedMemory {
            path: rel_path,
            frontmatter: fields,
            content,
        });
    }

    let agent_id = std::env::var("MCP_CLIENT_NAME").unwrap_or_else(|_| "unknown".into());

    let archive = AmaArchive {
        version: "1.0".into(),
        format: "anolisa-memory-archive".into(),
        exported_at: Utc::now().to_rfc3339(),
        agent_id,
        user_id: svc.config.global.user_id.clone(),
        total_memories: memories.len(),
        memories,
        tasks,
        stats,
    };

    let json = serde_json::to_string_pretty(&archive)
        .map_err(|e| crate::error::MemoryError::Other(format!("export serialize: {e}")))?;

    svc.audit_log(
        AuditEntry::new("mem_export")
            .path(format!("{} memories", archive.total_memories))
            .bytes(json.len() as u64),
    );

    Ok(json)
}

fn export_io_error(
    svc: &MemoryService,
    path: &str,
    operation: &str,
    source: std::io::Error,
) -> MemoryError {
    let error = MemoryError::Io(std::io::Error::new(
        source.kind(),
        format!("mem_export: {operation} '{path}': {source}"),
    ));
    svc.audit_log(
        AuditEntry::new("mem_export")
            .path(path)
            .error(error.to_string()),
    );
    error
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_frontmatter_with_yaml() {
        let content = "---\nid: abc123\ncategory: lesson\nsource: auto-consolidation\n---\n\nThis is the body.";
        let (fm, body) = parse_frontmatter(content);
        assert_eq!(fm.get("id").unwrap(), "abc123");
        assert_eq!(fm.get("category").unwrap(), "lesson");
        assert_eq!(fm.get("source").unwrap(), "auto-consolidation");
        assert_eq!(body.unwrap().trim(), "This is the body.");
    }

    #[test]
    fn parse_frontmatter_without() {
        let content = "Just plain markdown content.";
        let (fm, body) = parse_frontmatter(content);
        assert!(fm.is_empty());
        assert!(body.is_none());
    }

    #[test]
    fn parse_frontmatter_closing_fence_without_trailing_newline() {
        // GH-3580: the fence closes the block even when it ends the file.
        let content = "---\nid: abc123\ncategory: lesson\n---";
        let (fm, body) = parse_frontmatter(content);
        assert_eq!(fm.get("id").unwrap(), "abc123");
        assert_eq!(fm.get("category").unwrap(), "lesson");
        assert_eq!(body, Some(""));
    }

    #[test]
    fn parse_frontmatter_crlf_closing_fence() {
        let content = "---\nid: abc123\r\n---\r\nbody\r\n";
        let (fm, body) = parse_frontmatter(content);
        assert_eq!(fm.get("id").unwrap(), "abc123");
        assert_eq!(body, Some("body\r\n"));
    }

    fn setup() -> (tempfile::TempDir, MemoryService) {
        let tmp = tempfile::tempdir().unwrap();
        let mut config = crate::config::AppConfig::default();
        config.memory.paths.base_dir = tmp.path().to_string_lossy().to_string();
        config.memory.index.enabled = false;
        config.memory.git.enabled = false;
        config.memory.mount.strategy = crate::mount::MountStrategyKind::Userland;
        config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().to_string();
        let svc = MemoryService::new(config).unwrap();
        (tmp, svc)
    }

    #[test]
    fn category_filter_uses_only_fact_directories_and_explicit_metadata() {
        let (_tmp, svc) = setup();
        svc.write("facts/lesson/one.md", "fact", false).unwrap();
        svc.write("notes/lesson/two.md", "unrelated", false)
            .unwrap();
        svc.write(
            "notes/other/three.md",
            "---\ncategory: lesson\n---\nmanual",
            false,
        )
        .unwrap();
        let filter = ExportFilter {
            category: Some("lesson".into()),
            ..Default::default()
        };
        let archive: serde_json::Value =
            serde_json::from_str(&memory_export(&svc, &filter).unwrap()).unwrap();
        let mut paths: Vec<_> = archive["memories"]
            .as_array()
            .unwrap()
            .iter()
            .map(|m| m["path"].as_str().unwrap())
            .collect();
        paths.sort_unstable();
        assert_eq!(paths, ["facts/lesson/one.md", "notes/other/three.md"]);
        assert_eq!(archive["total_memories"], 2);

        let all = memory_export(&svc, &ExportFilter::default()).unwrap();
        assert!(all.contains("notes/lesson/two.md"));
    }

    #[test]
    fn export_keeps_frontmatter_of_a_file_ending_at_its_fence() {
        // GH-3580: such a file used to export with an empty frontmatter map,
        // so the AMA archive lost id/category/source and a category filter
        // silently skipped the entry.
        let (_tmp, svc) = setup();
        svc.write(
            "notes/fenced.md",
            "---\nid: abc123\ncategory: lesson\nsource: manual-observe\n---",
            false,
        )
        .unwrap();

        let value: serde_json::Value =
            serde_json::from_str(&memory_export(&svc, &ExportFilter::default()).unwrap()).unwrap();
        let entry = value["memories"]
            .as_array()
            .unwrap()
            .iter()
            .find(|m| m["path"] == "notes/fenced.md")
            .expect("the fenced file must be exported");
        assert_eq!(entry["frontmatter"]["id"], "abc123");
        assert_eq!(entry["frontmatter"]["category"], "lesson");
        assert_eq!(entry["frontmatter"]["source"], "manual-observe");
        assert_eq!(entry["content"], "");

        // The category filter reads that same map.
        let filtered = memory_export(
            &svc,
            &ExportFilter {
                category: Some("lesson".into()),
                ..Default::default()
            },
        )
        .unwrap();
        assert!(
            filtered.contains("notes/fenced.md"),
            "a lesson file must survive --category lesson: {filtered}"
        );
    }

    #[test]
    fn parse_frontmatter_with_list() {
        let content = "---\ntitle: Test\nnext_steps:\n  - Step 1\n  - Step 2\n---\nBody";
        let (fm, body) = parse_frontmatter(content);
        assert_eq!(fm.get("title").unwrap(), "Test");
        assert!(fm.contains_key("next_steps"));
        assert_eq!(body, Some("Body"));
    }

    #[test]
    fn export_skips_symlink_entries_during_walk() {
        // WalkDir with follow_links(false) skips symlink entries before read;
        // safe_fs::read_to_string closes the post-walk TOCTOU window (covered
        // directly by tests/safe_fs_tests.rs).
        let (tmp, svc) = setup();
        svc.write("notes/real.md", "real content", false).unwrap();

        let outside_dir = tmp.path().join("outside-secret-dir");
        std::fs::create_dir_all(&outside_dir).unwrap();
        let outside_file = outside_dir.join("secret.md");
        std::fs::write(&outside_file, "TOP_SECRET_OUTSIDE").unwrap();

        std::os::unix::fs::symlink(&outside_file, svc.mount.root.join("notes/link.md")).unwrap();
        std::os::unix::fs::symlink(&outside_dir, svc.mount.root.join("linked-dir")).unwrap();

        let exported = memory_export(&svc, &ExportFilter::default()).unwrap();
        assert!(exported.contains("real content"));
        assert!(
            !exported.contains("TOP_SECRET_OUTSIDE"),
            "symlink targets outside the mount must never be exported: {exported}"
        );
    }

    #[test]
    fn export_reports_io_error_for_non_utf8_markdown() {
        let (_tmp, svc) = setup();
        std::fs::create_dir_all(svc.mount.root.join("notes")).unwrap();
        std::fs::write(svc.mount.root.join("notes/bad.md"), [0xff, 0xfe, 0xfd]).unwrap();

        let err = memory_export(&svc, &ExportFilter::default()).unwrap_err();
        assert!(
            matches!(err, MemoryError::Io(ref io_err) if io_err.to_string().contains("mem_export: cannot read 'notes/bad.md'")),
            "expected wrapped mem_export I/O error, got {err:?}"
        );
    }

    #[test]
    fn export_handles_non_utf8_markdown_filename() {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;

        let (_tmp, svc) = setup();
        let notes_dir = svc.mount.root.join("notes");
        std::fs::create_dir_all(&notes_dir).unwrap();
        let raw_name = OsStr::from_bytes(&[b'n', b'o', b't', b'e', 0xff, b'.', b'm', b'd']);
        std::fs::write(notes_dir.join(raw_name), "non-utf8 name content").unwrap();

        let exported = memory_export(&svc, &ExportFilter::default()).unwrap();
        assert!(
            exported.contains("non-utf8 name content"),
            "non-UTF-8 filename must still export: {exported}"
        );
    }
}
