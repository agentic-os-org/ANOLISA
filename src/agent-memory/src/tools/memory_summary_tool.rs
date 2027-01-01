//! Memory summary — provide a structured overview of all stored memories.
//!
//! Corresponds to Dreaming V3's "Memory Summary" page: users can see
//! what the system remembers, how memories were created (auto vs manual),
//! and which topics/categories dominate.

use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap};

use chrono::{DateTime, Utc};
use serde::Serialize;
use walkdir::WalkDir;

use crate::audit::AuditEntry;
use crate::error::Result;
use crate::service::MemoryService;

use super::memory_timestamp::{compare_created_at_descending, parse_created_at};

/// One entry in the recent memories list.
#[derive(Debug, Serialize)]
pub struct MemorySummaryEntry {
    pub path: String,
    pub title: String,
    pub category: String,
    pub source: String,
    pub created_at: String,
}

// The normal display order puts the least desirable entry at the top of
// the max-heap. The scan index preserves the old stable sort on exact ties.
struct RecentCandidate {
    time: Option<DateTime<Utc>>,
    scan_index: usize,
    entry: MemorySummaryEntry,
}

impl RecentCandidate {
    fn key(&self) -> (&Option<DateTime<Utc>>, &str, &str) {
        (&self.time, &self.entry.created_at, &self.entry.path)
    }
}

impl Ord for RecentCandidate {
    fn cmp(&self, other: &Self) -> Ordering {
        compare_created_at_descending(self.key(), other.key())
            .then_with(|| self.scan_index.cmp(&other.scan_index))
    }
}

impl PartialOrd for RecentCandidate {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl PartialEq for RecentCandidate {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}

impl Eq for RecentCandidate {}

/// Structured memory overview.
#[derive(Debug, Serialize)]
pub struct MemorySummary {
    /// Total memory files found.
    pub total_memories: usize,
    /// Created by auto-consolidation or auto-capture.
    pub auto_created: usize,
    /// Created by manual memory_observe or mem_write.
    pub manual_created: usize,
    /// Source unknown (no `source` field in frontmatter).
    pub unknown_source: usize,
    /// Count per category (e.g. "lesson" → 5).
    pub by_category: HashMap<String, usize>,
    /// Count per source (e.g. "auto-consolidation" → 12).
    pub by_source: HashMap<String, usize>,
    /// Most frequently occurring concepts (from frontmatter `concepts` field).
    pub top_concepts: Vec<(String, usize)>,
    /// Most frequently referenced files (from frontmatter `files` field).
    pub top_files: Vec<(String, usize)>,
    /// Most recent memories (up to `limit`).
    pub recent_memories: Vec<MemorySummaryEntry>,
    /// Total bytes of all memory files.
    pub total_bytes: u64,
}

#[derive(Default)]
struct SummaryScalars<'a> {
    source: Option<&'a str>,
    category: Option<&'a str>,
    created_at: Option<&'a str>,
    title: Option<&'a str>,
}

/// Borrow the four scalar fields that contribute to a summary.
fn parse_summary_scalars(content: &str) -> SummaryScalars<'_> {
    let mut fields = SummaryScalars::default();
    // Retain the summary's scalar fence and quoting rules. AMA list fields
    // use their own rules for CRLF, block items and quoted entries.
    let Some((header, _)) = content
        .strip_prefix("---\n")
        .and_then(|rest| rest.split_once("\n---"))
    else {
        return fields;
    };

    for line in header.lines() {
        let Some((key, value)) = line.split_once(": ") else {
            continue;
        };
        let field = match key.trim() {
            "source" => &mut fields.source,
            "category" => &mut fields.category,
            "created_at" => &mut fields.created_at,
            "title" => &mut fields.title,
            _ => continue,
        };
        *field = Some(value.trim().trim_matches('"'));
    }

    fields
}

/// Extract a list value from frontmatter (e.g. concepts: ["a", "b"]).
fn parse_frontmatter_list(fm: &HashMap<String, String>, key: &str) -> Vec<String> {
    let Some(val) = fm.get(key) else {
        return Vec::new();
    };
    // Export normalizes block lists to JSON arrays. Decode those and inline
    // JSON arrays before the legacy fallback so commas and escapes stay in items.
    if let Ok(items) = serde_json::from_str::<Vec<String>>(val) {
        return items.into_iter().filter(|item| !item.is_empty()).collect();
    }
    // Preserve support for legacy unquoted and single-quoted inline lists.
    let inner = val.trim_start_matches('[').trim_end_matches(']');
    inner
        .split(',')
        .map(|s| s.trim().trim_matches('"').trim_matches('\'').to_string())
        .filter(|s| !s.is_empty())
        .collect()
}

/// Infer a category only from a fact stored below its category directory.
fn category_from_path(rel_path: &str) -> Option<&str> {
    let mut components = rel_path.split('/');
    match (components.next(), components.next(), components.next()) {
        (Some("facts"), Some(category), Some(_)) => Some(category),
        _ => None,
    }
}

/// Generate a memory summary by scanning the mount root.
pub fn memory_summary(svc: &MemoryService, recent_limit: usize) -> Result<MemorySummary> {
    let meta_dir = svc.mount.meta_dir.clone();
    let mut summary = MemorySummary {
        total_memories: 0,
        auto_created: 0,
        manual_created: 0,
        unknown_source: 0,
        by_category: HashMap::new(),
        by_source: HashMap::new(),
        top_concepts: Vec::new(),
        top_files: Vec::new(),
        recent_memories: Vec::new(),
        total_bytes: 0,
    };

    let mut concept_counts: HashMap<String, usize> = HashMap::new();
    let mut file_counts: HashMap<String, usize> = HashMap::new();
    let mut recent = BinaryHeap::<RecentCandidate>::new();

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

        let rel_path = path
            .strip_prefix(&svc.mount.root)
            .unwrap_or(path)
            .to_string_lossy()
            .to_string();

        // Skip non-memory files (MEMORY.md index, README.md, etc.)
        if rel_path == "MEMORY.md" || rel_path == "README.md" {
            continue;
        }

        let content = match std::fs::read_to_string(path) {
            Ok(c) => c,
            Err(_) => continue,
        };

        let meta = dir_entry.metadata().ok();
        let file_size = meta.as_ref().map(|m| m.len()).unwrap_or(0);
        summary.total_bytes += file_size;
        summary.total_memories += 1;

        let fields = parse_summary_scalars(&content);

        // Source tracking
        let source = fields.source.unwrap_or_default();
        match source {
            "auto-consolidation" | "auto-capture" => summary.auto_created += 1,
            "manual-observe" | "manual-write" => summary.manual_created += 1,
            _ => summary.unknown_source += 1,
        }
        if !source.is_empty() {
            *summary.by_source.entry(source.to_owned()).or_insert(0) += 1;
        }

        // Category tracking
        // Only the facts storage layout encodes a category in the path.
        let category = fields
            .category
            .or_else(|| category_from_path(&rel_path))
            .unwrap_or("uncategorized");
        *summary.by_category.entry(category.to_owned()).or_insert(0) += 1;

        // Import writes JSON arrays as block lists; use the export reader for
        // these fields without changing the scalar summary field semantics.
        let (list_frontmatter, _) = super::memory_export::parse_frontmatter(&content);

        // Concept tracking
        for concept in parse_frontmatter_list(&list_frontmatter, "concepts") {
            *concept_counts.entry(concept).or_insert(0) += 1;
        }

        // File reference tracking
        for file_ref in parse_frontmatter_list(&list_frontmatter, "files") {
            *file_counts.entry(file_ref).or_insert(0) += 1;
        }

        if recent_limit == 0 {
            continue;
        }

        // Compare borrowed fields before copying a potentially long title.
        let created_at = fields.created_at.unwrap_or_default();
        let time = parse_created_at(created_at);
        if recent.len() == recent_limit {
            let key = (&time, created_at, rel_path.as_str());
            if recent
                .peek()
                .is_some_and(|last| !compare_created_at_descending(key, last.key()).is_lt())
            {
                continue;
            }
            recent.pop();
        }
        recent.push(RecentCandidate {
            time,
            scan_index: summary.total_memories,
            entry: MemorySummaryEntry {
                title: fields.title.unwrap_or(&rel_path).to_owned(),
                category: category.to_owned(),
                path: rel_path,
                source: source.to_owned(),
                created_at: created_at.to_owned(),
            },
        });
    }

    summary.recent_memories = recent
        .into_sorted_vec()
        .into_iter()
        .map(|candidate| candidate.entry)
        .collect();

    // Top concepts (sorted by count descending)
    let mut concepts: Vec<(String, usize)> = concept_counts.into_iter().collect();
    concepts.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
    summary.top_concepts = concepts.into_iter().take(10).collect();

    // Top files (sorted by count descending)
    let mut files: Vec<(String, usize)> = file_counts.into_iter().collect();
    files.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
    summary.top_files = files.into_iter().take(10).collect();

    svc.audit_log(
        AuditEntry::new("memory_summary")
            .path(format!("{} memories", summary.total_memories))
            .bytes(summary.total_bytes),
    );

    Ok(summary)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tied_concepts_and_files_rank_by_name() {
        let temp = tempfile::tempdir().unwrap();
        let mut config = crate::config::AppConfig::default();
        config.memory.paths.base_dir = temp.path().to_string_lossy().into_owned();
        config.memory.index.enabled = false;
        config.memory.git.enabled = false;
        config.memory.consolidation.enabled = false;
        config.memory.session.base_dir =
            temp.path().join("sessions").to_string_lossy().into_owned();
        let svc = MemoryService::new(config).unwrap();
        for index in (1..=12).rev() {
            std::fs::write(
                svc.mount.root.join(format!("memory-{index}.md")),
                format!("---\nconcepts: [c{index:02}]\nfiles: [src/f{index:02}.rs]\n---\nBody\n"),
            )
            .unwrap();
        }
        for index in 1..=2 {
            std::fs::write(
                svc.mount.root.join(format!("popular-{index}.md")),
                "---\nconcepts: [z-popular]\nfiles: [src/z-popular.rs]\n---\nBody\n",
            )
            .unwrap();
        }
        let summary = memory_summary(&svc, 3).unwrap();
        let expected_concepts: Vec<_> = std::iter::once(("z-popular".to_string(), 2))
            .chain((1..=9).map(|index| (format!("c{index:02}"), 1)))
            .collect();
        let expected_files: Vec<_> = std::iter::once(("src/z-popular.rs".to_string(), 2))
            .chain((1..=9).map(|index| (format!("src/f{index:02}.rs"), 1)))
            .collect();
        assert_eq!(summary.top_concepts, expected_concepts);
        assert_eq!(summary.top_files, expected_files);
        assert_eq!(summary.total_memories, 14);
        assert_eq!(summary.recent_memories.len(), 3);
    }

    #[test]
    fn parse_summary_scalars_keeps_legacy_field_rules() {
        let content = concat!(
            "---\nid: abc\ncategory: lesson\n  source: auto-consolidation\n",
            "- source: ignored\ntitle: Earlier\n",
            "title: \"Test: title\"\ncreated_at: 2026-12-01\n",
            "---\nsource: body-only\ntitle: body-only",
        );
        let fields = parse_summary_scalars(content);
        assert_eq!(fields.category, Some("lesson"));
        assert_eq!(fields.source, Some("auto-consolidation"));
        assert_eq!(fields.title, Some("Test: title"));
        assert_eq!(fields.created_at, Some("2026-12-01"));
    }

    #[test]
    fn parse_summary_scalars_requires_legacy_fences() {
        let plain = "# Just a heading\ntitle: Body only";
        let crlf = "---\r\ntitle: Legacy scalar reader skips CRLF\r\n---\r\n";
        let incomplete = "---\ntitle: No closing fence\n";
        for content in [plain, crlf, incomplete] {
            assert_eq!(parse_summary_scalars(content).title, None);
        }
        assert_eq!(
            parse_summary_scalars("---\ntitle: \"\"\n---").title,
            Some("")
        );
    }

    #[test]
    fn parse_list_values() {
        let mut fm = HashMap::new();
        fm.insert(
            "concepts".into(),
            "[\"rust\", \"memory\", \"safety\"]".into(),
        );
        let list = parse_frontmatter_list(&fm, "concepts");
        assert_eq!(list, vec!["rust", "memory", "safety"]);
    }

    #[test]
    fn parse_list_empty() {
        let fm = HashMap::new();
        let list = parse_frontmatter_list(&fm, "concepts");
        assert!(list.is_empty());
    }
}
