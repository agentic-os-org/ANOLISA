//! MEMORY.md index file management.
//!
//! Maintains a compact index file at the mount root (`MEMORY.md`) that lists
//! all memory entries with one-line descriptions. This enables:
//! - Fast context assembly without scanning the entire file tree
//! - A browsable "table of contents" for human users
//! - Compatibility with Claude Code's `.claude/memory/MEMORY.md` format
//!
//! Format (one line per entry, targeting 150 bytes):
//! ```markdown
//! - [title](relative-path) — one-line description
//! ```
//! Shorten display text to meet the entry target. Complete links take priority
//! when their paths require longer lines; the whole-file byte cap still applies.
//! Markdown delimiter escaping is not handled here; titles and paths containing
//! `](` or `)` can still prevent the existing parser from recovering the link.
//!
//! Capacity: ≤200 lines, ≤25KB. Entries are sorted by path (alphabetical)
//! and truncated when limits are reached. Run `mem_index_refresh` after
//! bulk writes to rebuild the index.

use std::os::fd::AsFd;
use std::path::Path;

use walkdir::WalkDir;

use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::service::MemoryService;

const INDEX_FILE: &str = "MEMORY.md";
const MAX_LINES: usize = 200;
const MAX_BYTES: usize = 25_600; // 25KB
const MAX_ENTRY_BYTES: usize = 150;
const MIN_LABEL_BYTES: usize = '…'.len_utf8();
const MIN_DESCRIPTION_BYTES: usize = 24;

/// A single entry in the MEMORY.md index.
#[derive(Debug, Clone)]
pub struct IndexEntry {
    pub title: String,
    pub path: String,
    pub description: String,
}

impl IndexEntry {
    /// Format as a MEMORY.md line: `- [title](path) — description`
    fn to_line(&self) -> String {
        let link_bytes = format!("- []({})", self.path).len();
        let display_budget = MAX_ENTRY_BYTES.saturating_sub(link_bytes);
        let separator_bytes = " — ".len();
        // Leave room for both fields when possible, while always keeping a label.
        let description_reserve = self
            .description
            .len()
            .min(MIN_DESCRIPTION_BYTES)
            .min(display_budget.saturating_sub(separator_bytes + 1));
        // Keep a visible label even when the path consumes the entry target.
        let title_budget = if display_budget == 0 {
            MIN_LABEL_BYTES
        } else if description_reserve > 0 {
            display_budget - separator_bytes - description_reserve
        } else {
            display_budget
        };
        let title = truncate_display(&self.title, title_budget);
        let description_budget = display_budget.saturating_sub(title.len() + separator_bytes);
        let description = truncate_display(&self.description, description_budget);
        if description.is_empty() {
            format!("- [{title}]({})", self.path)
        } else {
            format!("- [{title}]({}) — {description}", self.path)
        }
    }
}

fn truncate_display(text: &str, max_bytes: usize) -> String {
    if text.len() <= max_bytes {
        return text.to_string();
    }
    if max_bytes == 0 {
        return String::new();
    }
    let marker = if max_bytes >= '…'.len_utf8() {
        "…"
    } else {
        "."
    };
    let mut end = max_bytes - marker.len();
    while end > 0 && !text.is_char_boundary(end) {
        end -= 1;
    }
    format!("{}{marker}", &text[..end])
}

/// Parse the existing MEMORY.md index into entries.
pub fn parse_index(content: &str) -> Vec<IndexEntry> {
    let mut entries = Vec::new();
    for line in content.lines() {
        let line = line.trim();
        if !line.starts_with("- [") {
            continue;
        }
        // Format: - [title](path) — description
        let rest = &line[3..]; // skip "- ["
        if let Some(bracket_end) = rest.find("](") {
            let title = &rest[..bracket_end];
            let after_bracket = &rest[bracket_end + 2..];
            if let Some(paren_end) = after_bracket.find(')') {
                let path = &after_bracket[..paren_end];
                let suffix = &after_bracket[paren_end + 1..];
                let description = match suffix {
                    // Older writers left a separator on empty descriptions.
                    " —" | " -" => String::new(),
                    _ => suffix
                        .trim_start_matches(" — ")
                        .trim_start_matches(" - ")
                        .to_string(),
                };
                entries.push(IndexEntry {
                    title: title.to_string(),
                    path: path.to_string(),
                    description,
                });
            }
        }
    }
    entries
}

/// Build a complete index by scanning all .md files in the mount.
pub fn build_index(svc: &MemoryService) -> Result<Vec<IndexEntry>> {
    let meta_dir = svc.mount.meta_dir.clone();
    let mut paths = Vec::new();

    for dir_entry in WalkDir::new(&svc.mount.root)
        .follow_links(false)
        .into_iter()
        .filter_entry(|e| !e.path().starts_with(&meta_dir))
    {
        let dir_entry = match dir_entry {
            Ok(e) => e,
            Err(_) => continue,
        };
        if !dir_entry.file_type().is_file() {
            continue;
        }
        let path = dir_entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("md") {
            continue;
        }
        let relative = path.strip_prefix(&svc.mount.root).unwrap_or(path);
        if relative != Path::new(INDEX_FILE) {
            paths.push(relative.as_os_str().to_owned());
        }
    }

    // Sort whole names so "a.md" comes before "a/b.md".
    // Fall back to the original stable display order for non-UTF-8 names.
    if paths.iter().all(|path| path.to_str().is_some()) {
        paths.sort_unstable();
    } else {
        paths.sort_by(|a, b| a.to_string_lossy().cmp(&b.to_string_lossy()));
    }

    let mut entries = Vec::with_capacity(paths.len().min(MAX_LINES));
    let root_fd = svc.mount.root_fd.as_fd();
    for path in paths {
        let content = match crate::safe_fs::read_to_string(root_fd, Path::new(&path)) {
            Ok(c) => c,
            Err(_) => continue,
        };

        let rel_path = path.to_string_lossy().into_owned();
        let (title, description) = extract_title_and_description(&content, &rel_path);

        entries.push(IndexEntry {
            title,
            path: rel_path,
            description,
        });
        // Only readable UTF-8 files consume slots in the index.
        if entries.len() == MAX_LINES {
            break;
        }
    }

    Ok(entries)
}

/// Write the index to MEMORY.md with capacity protection.
pub fn write_index(svc: &MemoryService, entries: &[IndexEntry]) -> Result<()> {
    write_index_with_count(svc, entries).map(|_| ())
}

fn write_index_with_count(svc: &MemoryService, entries: &[IndexEntry]) -> Result<usize> {
    let header = |count: usize| {
        format!(
            "# Memory Index\n\n\
             _Auto-generated index of {count} memories. Do not edit manually — use `mem_index_refresh`._\n\n"
        )
    };
    // Reserve the original header budget so the same entries still fit.
    let mut content = header(entries.len());
    let header_len = content.len();
    let mut written = 0;

    for entry in entries {
        let line = entry.to_line();
        // A long path must not hide later, shorter entries that still fit.
        if content.len() + line.len() + 1 > MAX_BYTES {
            continue;
        }
        content.push_str(&line);
        content.push('\n');
        written += 1;
    }
    if written != entries.len() {
        content.replace_range(..header_len, &header(written));
    }

    crate::safe_fs::write(
        svc.mount.root_fd.as_fd(),
        Path::new(INDEX_FILE),
        content.as_bytes(),
    )?;

    svc.audit_log(
        AuditEntry::new("mem_index_refresh")
            .path(INDEX_FILE.to_string())
            .bytes(content.len() as u64),
    );

    Ok(written)
}

/// Refresh MEMORY.md and return the number of entries written.
pub fn refresh_index(svc: &MemoryService) -> Result<usize> {
    let entries = build_index(svc)?;
    write_index_with_count(svc, &entries)
}

/// Update a single entry in the index (upsert).
/// Called after memory_observe or mem_write to keep the index current.
pub fn update_index_entry(svc: &MemoryService, entry: &IndexEntry) -> Result<()> {
    let mut entries =
        match crate::safe_fs::read_to_string(svc.mount.root_fd.as_fd(), Path::new(INDEX_FILE)) {
            Ok(content) => parse_index(&content),
            Err(MemoryError::NotFound(_)) => Vec::new(),
            Err(err) => return Err(err),
        };

    // Upsert: replace if path matches, otherwise append
    if let Some(pos) = entries.iter().position(|e| e.path == entry.path) {
        entries[pos] = entry.clone();
    } else {
        entries.push(entry.clone());
    }

    // Enforce capacity
    entries.truncate(MAX_LINES);

    write_index(svc, &entries)
}

/// Remove an entry from the index by path.
pub fn remove_index_entry(svc: &MemoryService, path: &str) -> Result<()> {
    let content =
        match crate::safe_fs::read_to_string(svc.mount.root_fd.as_fd(), Path::new(INDEX_FILE)) {
            Ok(content) => content,
            Err(MemoryError::NotFound(_)) => return Ok(()),
            Err(err) => return Err(err),
        };
    let entries: Vec<IndexEntry> = parse_index(&content)
        .into_iter()
        .filter(|e| e.path != path)
        .collect();

    write_index(svc, &entries)
}

/// Extract title and one-line description from markdown frontmatter.
fn extract_title_and_description(content: &str, fallback_path: &str) -> (String, String) {
    let mut title = fallback_path.to_string();
    let mut description = String::new();

    if let Some(rest) = content.strip_prefix("---\n") {
        if let Some(end) = rest.find("\n---") {
            let fm = &rest[..end];
            for line in fm.lines() {
                if let Some((key, value)) = line.split_once(": ") {
                    match key.trim() {
                        "title" => title = value.trim().trim_matches('"').to_string(),
                        "hint" | "description" => {
                            description = value.trim().trim_matches('"').to_string();
                        }
                        "category" if description.is_empty() => {
                            description = format!("[{}]", value.trim());
                        }
                        _ => {}
                    }
                }
            }
        }
    }

    // Fallback description: first line of body
    if description.is_empty() {
        let body = content
            .find("\n---\n")
            .map(|pos| &content[pos + 5..])
            .unwrap_or(content);
        let first_line = body.lines().find(|l| !l.trim().is_empty()).unwrap_or("");
        description = first_line.chars().take(80).collect::<String>();
    }

    (title, description)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_index_basic() {
        let content = "# Memory Index\n\n- [My Title](path/to/file.md) — A description\n- [Another](other.md) — Second entry\n";
        let entries = parse_index(content);
        assert_eq!(entries.len(), 2);
        assert_eq!(entries[0].title, "My Title");
        assert_eq!(entries[0].path, "path/to/file.md");
        assert_eq!(entries[0].description, "A description");
        assert_eq!(entries[1].title, "Another");
    }

    #[test]
    fn parse_index_empty() {
        let entries = parse_index("# Memory Index\n\n_No entries yet._\n");
        assert!(entries.is_empty());
    }

    #[test]
    fn index_entry_truncates_long_lines() {
        let entry = IndexEntry {
            title: "A very long title that goes on and on".into(),
            path: "path/to/file.md".into(),
            description: "A".repeat(200),
        };
        let line = entry.to_line();
        assert!(line.len() <= MAX_ENTRY_BYTES);
    }

    #[test]
    fn index_entry_keeps_long_ascii_title_link() {
        let entry = IndexEntry {
            title: "A".repeat(200),
            path: "notes/ascii.md".into(),
            description: "A short description".into(),
        };
        let line = entry.to_line();
        assert!(line.len() <= MAX_ENTRY_BYTES, "{line}");
        let parsed = parse_index(&line);
        assert_eq!(parsed.len(), 1, "long title broke the link: {line}");
        assert_eq!(parsed[0].path, entry.path);
        assert!(parsed[0].title.ends_with('…'));
        assert_eq!(parsed[0].description, entry.description);
    }

    #[test]
    fn index_entry_keeps_long_utf8_title_link() {
        let entry = IndexEntry {
            title: "记".repeat(80),
            path: "notes/chinese.md".into(),
            description: "中文说明".into(),
        };
        let line = entry.to_line();
        assert!(line.len() <= MAX_ENTRY_BYTES, "{line}");
        let parsed = parse_index(&line);
        assert_eq!(parsed.len(), 1, "UTF-8 title broke the link: {line}");
        assert_eq!(parsed[0].path, entry.path);
        assert!(parsed[0].title.starts_with('记'));
        assert!(parsed[0].title.ends_with('…'));
        assert_eq!(parsed[0].description, entry.description);
    }

    #[test]
    fn index_entry_keeps_path_beyond_line_target() {
        let entry = IndexEntry {
            title: "Long path".into(),
            path: format!("notes/{}.md", "p".repeat(170)),
            description: "Description".into(),
        };
        let line = entry.to_line();
        assert!(line.len() > MAX_ENTRY_BYTES);
        let parsed = parse_index(&line);
        assert_eq!(parsed.len(), 1, "long path broke the link: {line}");
        assert_eq!(parsed[0].path, entry.path);
        assert!(!parsed[0].title.is_empty());
    }

    #[test]
    fn index_entry_keeps_utf8_label_at_tiny_display_budgets() {
        // Six bytes form the empty link; at least one byte must remain for a label.
        for path_bytes in [137, 138, 139, 142, 143, 144] {
            let entry = IndexEntry {
                title: "记忆标题".into(),
                path: "p".repeat(path_bytes),
                description: "中文说明".into(),
            };
            let line = entry.to_line();
            let parsed = parse_index(&line);
            assert_eq!(parsed.len(), 1, "tiny budget broke the link: {line}");
            assert_eq!(parsed[0].path, entry.path);
            assert!(!parsed[0].title.is_empty());
            if path_bytes < MAX_ENTRY_BYTES - "- []()".len() {
                assert!(line.len() <= MAX_ENTRY_BYTES, "{line}");
            }
        }
    }

    #[test]
    fn empty_descriptions_round_trip_without_separators() {
        for suffix in ["", " — ", " - "] {
            let mut entries = parse_index(&format!("- [Short title](notes/short.md){suffix}"));
            for _ in 0..3 {
                assert!(
                    entries[0].description.is_empty(),
                    "legacy suffix: {suffix:?}"
                );
                let line = entries[0].to_line();
                assert_eq!(line, "- [Short title](notes/short.md)");
                entries = parse_index(&line);
            }
        }
    }

    fn setup_index_service() -> (tempfile::TempDir, MemoryService) {
        let temporary = tempfile::tempdir().unwrap();
        let mut config = crate::config::AppConfig::default();
        config.memory.paths.base_dir = temporary.path().to_string_lossy().into_owned();
        config.memory.session.base_dir = temporary
            .path()
            .join("sessions")
            .to_string_lossy()
            .into_owned();
        config.memory.mount.strategy = crate::mount::MountStrategyKind::Userland;
        config.memory.index.enabled = false;
        config.memory.git.enabled = false;
        config.memory.cgroup.enabled = false;
        config.memory.consolidation.enabled = false;
        let service = MemoryService::new(config).unwrap();
        (temporary, service)
    }

    #[test]
    fn index_helpers_retain_long_title_targets() {
        let (_temporary, service) = setup_index_service();
        let original = IndexEntry {
            title: "A".repeat(200),
            path: "notes/original.md".into(),
            description: "Original memory".into(),
        };
        write_index(&service, std::slice::from_ref(&original)).unwrap();
        let added = IndexEntry {
            title: "New memory".into(),
            path: "notes/new.md".into(),
            description: "Another memory".into(),
        };
        update_index_entry(&service, &added).unwrap();
        let content = service.read(INDEX_FILE).unwrap();
        let updated = parse_index(&content);
        assert_eq!(updated.len(), 2, "upsert lost an existing link: {content}");
        assert!(updated.iter().any(|entry| entry.path == original.path));
        assert!(updated.iter().any(|entry| entry.path == added.path));

        remove_index_entry(&service, &added.path).unwrap();
        let remaining = parse_index(&service.read(INDEX_FILE).unwrap());
        assert_eq!(remaining.len(), 1);
        assert_eq!(remaining[0].path, original.path);
    }

    #[test]
    fn index_limit_applies_to_readable_files_in_display_path_order() {
        let (_temporary, service) = setup_index_service();
        for i in (1..=MAX_LINES).rev() {
            service
                .write(&format!("1-{i:03}.md"), "Body", false)
                .unwrap();
        }
        std::fs::write(service.mount.root.join("0-bad.md"), [0xff]).unwrap();
        service.write("0/tree.md", "Nested", false).unwrap();
        service.write("0.md", "Flat", false).unwrap();

        let entries = build_index(&service).unwrap();
        let mut expected = vec!["0.md".to_string(), "0/tree.md".to_string()];
        expected.extend((1..=MAX_LINES - 2).map(|i| format!("1-{i:03}.md")));
        let paths: Vec<_> = entries.into_iter().map(|entry| entry.path).collect();
        assert_eq!(paths, expected);
    }

    #[cfg(unix)]
    #[test]
    fn index_orders_non_utf8_names_by_display_path() {
        use std::os::unix::ffi::OsStrExt;

        let (_temporary, service) = setup_index_service();
        let raw = std::ffi::OsStr::from_bytes(b"0-\x80.md");
        std::fs::write(service.mount.root.join(raw), "Raw name").unwrap();
        service.write("0-é.md", "UTF-8 name", false).unwrap();

        let entries = build_index(&service).unwrap();
        assert_eq!(entries[0].path, "0-é.md");
        assert_eq!(entries[1].path, "0-\u{fffd}.md");
        assert_eq!(entries[1].description, "Raw name");
    }

    #[test]
    fn refresh_counts_only_entries_that_fit() {
        let (_temporary, service) = setup_index_service();
        let note = format!("---\ntitle: {}\n---\n\nDetails\n", "A".repeat(200));
        for i in 0..MAX_LINES {
            service.write(&format!("{i:03}.md"), &note, false).unwrap();
        }

        let reported = refresh_index(&service).unwrap();
        let content = service.read(INDEX_FILE).unwrap();
        let written = parse_index(&content).len();
        assert!(written > 0 && written < MAX_LINES);
        assert_eq!(reported, written);
        assert!(content.contains(&format!("index of {written} memories.")));
    }

    #[test]
    fn long_link_entries_still_obey_global_byte_cap() {
        let (_temporary, service) = setup_index_service();
        let segment = "p".repeat(200);
        let entries: Vec<_> = (0..MAX_LINES)
            .map(|index| IndexEntry {
                title: format!("Memory {index}"),
                path: format!("notes/{segment}/{segment}/{index}.md"),
                description: "Description".into(),
            })
            .collect();
        write_index(&service, &entries).unwrap();
        let content = service.read(INDEX_FILE).unwrap();
        assert!(content.len() <= MAX_BYTES);
        let parsed = parse_index(&content);
        assert!(!parsed.is_empty(), "no complete links were emitted");
        assert!(
            parsed.len() < entries.len(),
            "byte cap did not stop long entries"
        );
        for entry in parsed {
            assert!(entries.iter().any(|original| original.path == entry.path));
        }
    }

    #[test]
    fn oversized_entry_does_not_hide_later_short_entries() {
        let (_temporary, service) = setup_index_service();
        let mut entries: Vec<_> = (0..7)
            .map(|index| IndexEntry {
                title: "Long path".into(),
                path: format!("notes/a{index}/{}.md", "p".repeat(3900)),
                description: "Description".into(),
            })
            .collect();
        let short = IndexEntry {
            title: "Short memory".into(),
            path: "notes/z.md".into(),
            description: "Still fits after the oversized entry".into(),
        };
        entries.push(short.clone());
        write_index(&service, &entries).unwrap();
        let content = service.read(INDEX_FILE).unwrap();
        assert!(content.len() <= MAX_BYTES);
        let parsed = parse_index(&content);
        assert!(
            parsed.len() < entries.len(),
            "all long entries unexpectedly fit"
        );
        assert!(parsed.iter().any(|entry| entry.path == short.path));
        assert!(content.contains(&format!("index of {} memories.", parsed.len())));
    }

    #[test]
    fn extract_title_from_frontmatter() {
        let content = "---\ntitle: \"JWT Auth Decision\"\ncategory: project\n---\nWe chose JWT for mobile support.";
        let (title, desc) = extract_title_and_description(content, "fallback.md");
        assert_eq!(title, "JWT Auth Decision");
        assert_eq!(desc, "[project]");
    }

    #[test]
    fn extract_title_fallback_to_path() {
        let content = "Just plain markdown content here.";
        let (title, desc) = extract_title_and_description(content, "notes/observed/abc.md");
        assert_eq!(title, "notes/observed/abc.md");
        assert_eq!(desc, "Just plain markdown content here.");
    }

    #[test]
    fn index_operations_reject_symlinked_index_file() {
        use std::os::unix::fs::symlink;

        let (_temporary, service) = setup_index_service();
        let outside = tempfile::tempdir().unwrap();
        let target = outside.path().join("outside.md");
        std::fs::write(&target, "sentinel").unwrap();
        symlink(&target, service.mount.root.join(INDEX_FILE)).unwrap();

        let entry = IndexEntry {
            title: "Note".into(),
            path: "notes/a.md".into(),
            description: "desc".into(),
        };
        assert!(matches!(
            write_index(&service, std::slice::from_ref(&entry)),
            Err(MemoryError::PathOutsideMount(_))
        ));
        assert!(matches!(
            update_index_entry(&service, &entry),
            Err(MemoryError::PathOutsideMount(_))
        ));
        assert!(matches!(
            remove_index_entry(&service, "notes/a.md"),
            Err(MemoryError::PathOutsideMount(_))
        ));
        assert_eq!(std::fs::read_to_string(&target).unwrap(), "sentinel");
    }

    #[test]
    fn build_index_skips_symlinks_and_reads_non_utf8_names() {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;
        use std::os::unix::fs::symlink;

        let (_temporary, service) = setup_index_service();
        let outside = tempfile::tempdir().unwrap();
        let external = outside.path().join("external.md");
        std::fs::write(&external, "---\ntitle: External\n---\noutside").unwrap();

        let notes_dir = service.mount.root.join("notes");
        std::fs::create_dir_all(&notes_dir).unwrap();
        symlink(&external, notes_dir.join("linked.md")).unwrap();

        let non_utf8_name = OsStr::from_bytes(b"note-\xff.md");
        std::fs::write(
            notes_dir.join(non_utf8_name),
            "---\ntitle: NonUtf8\n---\nvalid body",
        )
        .unwrap();

        let entries = build_index(&service).unwrap();
        assert!(entries.iter().any(|e| e.title == "NonUtf8"));
        assert!(!entries.iter().any(|e| e.title == "External"));
        assert!(!entries.iter().any(|e| e.path.ends_with("linked.md")));
    }
}
