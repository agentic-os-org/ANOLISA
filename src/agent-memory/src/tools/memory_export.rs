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
    let mut fm = HashMap::new();

    // Shared fence rule: a closing fence that ends the file (no trailing
    // newline) still closes the block, so such a file no longer exports with
    // an empty frontmatter map (GH-3580).
    let Some((fm_str, body)) = super::frontmatter::split(content) else {
        return (fm, None);
    };
    // `mem_import` writes this body straight back behind a "---\n\n" fence
    // (`memory_import::reconstruct_markdown`), so the separator line `split`
    // leaves at the front of the body has to go. Keeping it made the exported
    // `content` start with a stray newline and every export -> import cycle —
    // the documented cross-agent migration — add one more blank line in front
    // of each memory, padding that `mem_export` counts into `total_bytes`,
    // `memory_summary` into its own `total_bytes`, and `mem_read` prints.
    let body = super::frontmatter::strip_separator(body);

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

        let rel_path = path
            .strip_prefix(&svc.mount.root)
            .unwrap_or(path)
            .to_string_lossy()
            .to_string();

        let mut content = std::fs::read_to_string(path)
            .map_err(|e| export_io_error(svc, &rel_path, "cannot read", e))?;

        let (frontmatter, body) = parse_frontmatter(&content);

        // Apply category filter
        if let Some(ref cat) = filter.category {
            let entry_cat = frontmatter.get("category").cloned().unwrap_or_default();
            // Also check path-based category (facts/<category>/...)
            let path_cat = rel_path.split('/').nth(1).unwrap_or("").to_string();
            if &entry_cat != cat && &path_cat != cat {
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

        let entries = if rel_path.starts_with("tasks/") {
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

    #[test]
    fn export_keeps_frontmatter_of_a_file_ending_at_its_fence() {
        // GH-3580: such a file used to export with an empty frontmatter map,
        // so the AMA archive lost id/category/source and a category filter
        // silently skipped the entry.
        let tmp = tempfile::tempdir().unwrap();
        let mut config = crate::config::AppConfig::default();
        config.memory.paths.base_dir = tmp.path().to_string_lossy().to_string();
        config.memory.index.enabled = false;
        config.memory.git.enabled = false;
        config.memory.mount.strategy = crate::mount::MountStrategyKind::Userland;
        config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().to_string();
        let svc = MemoryService::new(config).unwrap();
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

    /// An isolated service on a tempdir, with the subsystems that need a
    /// network or a kernel feature turned off (same shape as the other
    /// tool-level tests).
    fn setup() -> (tempfile::TempDir, MemoryService) {
        let tmp = tempfile::tempdir().unwrap();
        let mut config = crate::config::AppConfig::default();
        config.memory.paths.base_dir = tmp.path().to_string_lossy().to_string();
        config.memory.index.enabled = false;
        config.memory.git.enabled = false;
        config.memory.consolidation.enabled = false;
        config.memory.mount.strategy = crate::mount::MountStrategyKind::Userland;
        config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().to_string();
        let svc = MemoryService::new(config).unwrap();
        (tmp, svc)
    }

    #[test]
    fn parse_frontmatter_body_excludes_the_separator_line() {
        let content = "---\nid: abc123\ncategory: lesson\n---\n\nThis is the body.";
        let (fm, body) = parse_frontmatter(content);
        assert_eq!(fm.get("id").unwrap(), "abc123");
        // The blank line closing the frontmatter is a separator, not content.
        assert_eq!(body, "This is the body.");
    }

    #[test]
    fn export_import_cycles_do_not_grow_the_body() {
        let (_tmp, svc) = setup();
        svc.write(
            "notes/prefs.md",
            "---\ncategory: preference\ntitle: \"Prefs\"\n---\n\nThe user prefers tabs over spaces.\n",
            true,
        )
        .unwrap();
        let path = svc.mount.root.join("notes/prefs.md");

        // One warm-up cycle: re-import normalises the frontmatter key order,
        // which is a legitimate one-off rewrite, not growth.
        let json = memory_export(&svc, &ExportFilter::default()).unwrap();
        crate::tools::memory_import::memory_import(
            &svc,
            &json,
            crate::tools::memory_import::ImportStrategy::Merge,
            false,
        )
        .unwrap();
        let baseline = std::fs::read_to_string(&path).unwrap();

        for cycle in 1..=3 {
            let json = memory_export(&svc, &ExportFilter::default()).unwrap();
            let archive: AmaArchive = serde_json::from_str(&json).unwrap();
            let exported = archive
                .memories
                .iter()
                .find(|m| m.path == "notes/prefs.md")
                .unwrap_or_else(|| panic!("cycle {cycle}: notes/prefs.md missing from export"));
            assert_eq!(
                exported.content, "The user prefers tabs over spaces.\n",
                "cycle {cycle}: exported body must not carry the separator"
            );

            crate::tools::memory_import::memory_import(
                &svc,
                &json,
                crate::tools::memory_import::ImportStrategy::Merge,
                false,
            )
            .unwrap();
            let now = std::fs::read_to_string(&path).unwrap();
            assert_eq!(
                now, baseline,
                "cycle {cycle}: memory grew on re-import:\n{now}"
            );
        }
    }
}
