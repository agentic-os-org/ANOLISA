//! Session-Start context injection (A-7).
//!
//! Assembles historical context for a new session by combining:
//! 1. Recent session summaries (from `facts/summary/*.md`)
//! 2. High-confidence facts from other categories
//!
//! Designed to be called at session start (e.g. by copilot-shell's
//! `autoRecallHook`) so the agent begins with awareness of past work.

use std::cmp::Ordering;
use std::collections::HashMap;
use std::os::fd::AsFd;
use std::path::Path;

use chrono::{DateTime, Utc};
use walkdir::WalkDir;

use super::memory_timestamp::{compare_created_at_descending, parse_created_at};
use crate::audit::AuditEntry;
use crate::error::Result;
use crate::safe_fs;
use crate::service::MemoryService;

const TOOL: &str = "memory_session_context";
const DEFAULT_LIMIT: usize = 5;
const HIGH_CONFIDENCE_THRESHOLD: f64 = 0.8;
const PREVIEW_BYTES: usize = 512;
const MAX_CONTEXT_BYTES: usize = 8192;

/// Build a session-start context string from recent session summaries and
/// high-confidence facts. Returns a markdown-formatted context suitable for
/// injection into the agent's system prompt. Both groups, including
/// headings, share 8 KiB. Each group keeps up to `limit` complete entries
/// in rank order, skipping entries that do not fit.
///
/// - `limit`: max number of recent session summaries to include (default 5)
pub fn memory_session_context(svc: &MemoryService, limit: Option<usize>) -> Result<String> {
    let limit = limit.unwrap_or(DEFAULT_LIMIT).max(1);

    // Collect all fact files with their frontmatter metadata.
    let mut summaries = ContextGroup::new("# Recent Sessions\n\n", limit);
    let mut high_confidence = ContextGroup::new("# Key Memories\n\n", limit);

    let facts_dir = svc.mount.root.join("facts");
    for entry in WalkDir::new(&facts_dir).follow_links(false).into_iter() {
        let entry = match entry {
            Ok(e) => e,
            Err(_) => continue,
        };
        if !entry.file_type().is_file() {
            continue;
        }
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("md") {
            continue;
        }
        // Compute mount-relative path
        let rel = match path.strip_prefix(&svc.mount.root) {
            Ok(r) => r.to_string_lossy().to_string(),
            Err(_) => continue,
        };
        if !rel.starts_with("facts/") {
            continue;
        }

        let content = match safe_fs::read_to_string(svc.mount.root_fd.as_fd(), Path::new(&rel)) {
            Ok(c) => c,
            Err(_) => continue,
        };

        let (fm, _body) = parse_frontmatter(&content);
        let category = fm.get("category").cloned().unwrap_or_default();
        let created_at = fm.get("created_at").cloned().unwrap_or_default();
        let title = fm.get("title").filter(|t| !t.is_empty()).unwrap_or(&rel);
        let confidence: f64 = fm
            .get("confidence")
            .and_then(|s| s.parse().ok())
            .unwrap_or(0.0);
        let is_summary = category == "summary";
        let group = if is_summary {
            &mut summaries
        } else if confidence >= HIGH_CONFIDENCE_THRESHOLD {
            &mut high_confidence
        } else {
            continue;
        };
        let session_id = if is_summary {
            fm.get("session_id").cloned().unwrap_or_default()
        } else {
            String::new()
        };

        // Discard metadata that cannot fit even before formatting. A summary
        // shows its session ID, while an ordinary fact shows its category.
        let label = if is_summary { &session_id } else { &category };
        if title.len() + created_at.len() + label.len() > MAX_CONTEXT_BYTES {
            continue;
        }

        let preview = take_preview(_body);
        let section = if is_summary {
            format!("## {title}\n_session: {session_id} | created: {created_at}_\n\n{preview}\n\n")
        } else {
            format!(
                "## [{category}] {title}\n_confidence: {confidence:.2} | created: {created_at}_\n\n{preview}\n\n"
            )
        };
        group.insert(FactEntry {
            section: section.into_boxed_str(),
            instant: parse_created_at(&created_at),
            created_at,
            path: rel,
            // Summary rank depends only on chronology and tie breakers.
            confidence: if is_summary { 0.0 } else { confidence },
            session_id,
        });
    }

    let mut out = String::new();
    summaries.append_to(&mut out);
    high_confidence.append_to(&mut out);

    if out.is_empty() {
        out.push_str("(no historical context available yet)");
    }

    svc.audit_log(AuditEntry::new(TOOL).bytes(out.len() as u64));
    Ok(out)
}

struct ContextGroup {
    heading: &'static str,
    limit: usize,
    by_size: HashMap<usize, Vec<FactEntry>>,
}

impl ContextGroup {
    fn new(heading: &'static str, limit: usize) -> Self {
        Self {
            heading,
            limit,
            by_size: HashMap::new(),
        }
    }

    fn insert(&mut self, entry: FactEntry) {
        // An entry can only fit if every higher-ranked entry of the same
        // size also fit. Bound each size separately: a shorter, lower-ranked
        // entry can still fit after the larger candidates stop fitting.
        let size = entry.section.len();
        let keep = self
            .limit
            .min((MAX_CONTEXT_BYTES - self.heading.len()) / size);
        if keep == 0 {
            return;
        }
        let entries = self.by_size.entry(size).or_default();
        let pos = entries.partition_point(|e| e.rank(&entry).is_lt());
        if pos < keep {
            if entries.len() == keep {
                entries.pop();
            }
            entries.insert(pos, entry);
        }
    }

    fn append_to(self, out: &mut String) {
        let mut entries: Vec<_> = self.by_size.into_values().flatten().collect();
        entries.sort_unstable_by(FactEntry::rank);
        let mut heading = self.heading;
        let mut written = 0;
        for entry in entries {
            if out.len() + heading.len() + entry.section.len() > MAX_CONTEXT_BYTES {
                continue;
            }
            out.push_str(heading);
            out.push_str(&entry.section);
            heading = "";
            written += 1;
            if written == self.limit || out.len() == MAX_CONTEXT_BYTES {
                break;
            }
        }
    }
}

struct FactEntry {
    section: Box<str>,
    instant: Option<DateTime<Utc>>,
    created_at: String,
    path: String,
    confidence: f64,
    session_id: String,
}

impl FactEntry {
    fn rank(&self, other: &Self) -> Ordering {
        other.confidence.total_cmp(&self.confidence).then_with(|| {
            compare_created_at_descending(
                (&self.instant, &self.created_at, &self.session_id),
                (&other.instant, &other.created_at, &other.session_id),
            )
            .then_with(|| self.path.cmp(&other.path))
        })
    }
}

/// Parse YAML-like frontmatter from a markdown string.
/// Returns (frontmatter_map, body).
fn parse_frontmatter(content: &str) -> (HashMap<String, String>, &str) {
    let mut fm = HashMap::new();
    if let Some(rest) = content.strip_prefix("---\n") {
        if let Some(end) = rest.find("\n---\n") {
            let fm_str = &rest[..end];
            let body = &rest[end + 5..];
            for line in fm_str.lines() {
                if let Some(item) = line.strip_prefix("  - ") {
                    // List item — skip for flat parsing
                    let _ = item;
                    continue;
                }
                if let Some((key, value)) = line.split_once(": ") {
                    let value = unquote_yaml(value.trim());
                    fm.insert(key.trim().to_string(), value);
                } else if let Some(key) = line.strip_suffix(':') {
                    fm.insert(key.trim().to_string(), String::new());
                }
            }
            return (fm, body);
        }
    }
    (fm, content)
}

/// Strip YAML double-quotes from a frontmatter value.
fn unquote_yaml(s: &str) -> String {
    if s.starts_with('"') && s.ends_with('"') && s.len() >= 2 {
        s[1..s.len() - 1]
            .replace("\\\"", "\"")
            .replace("\\\\", "\\")
    } else {
        s.to_string()
    }
}

/// Take up to PREVIEW_BYTES of body text, then mark any truncation.
fn take_preview(s: &str) -> String {
    // The blank line after the frontmatter must not displace visible text.
    let s = s.trim();
    if s.len() <= PREVIEW_BYTES {
        return s.to_string();
    }
    let mut idx = PREVIEW_BYTES;
    while idx > 0 && !s.is_char_boundary(idx) {
        idx -= 1;
    }
    let mut out = s[..idx].trim_end().to_string();
    out.push('…');
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_frontmatter_extracts_fields() {
        let content = "---\nid: 01J\nsession_id: ses-1\ncategory: summary\ntitle: \"Test session\"\ncreated_at: 2026-06-25T10:00:00Z\nconfidence: 0.9\n---\n\nSession body text here.";
        let (fm, body) = parse_frontmatter(content);
        assert_eq!(fm.get("category").unwrap(), "summary");
        assert_eq!(fm.get("title").unwrap(), "Test session");
        assert_eq!(fm.get("session_id").unwrap(), "ses-1");
        assert!(body.contains("Session body text"));
    }

    #[test]
    fn parse_frontmatter_no_frontmatter() {
        let content = "Just a body without frontmatter.";
        let (fm, body) = parse_frontmatter(content);
        assert!(fm.is_empty());
        assert_eq!(body, content);
    }

    #[test]
    fn take_preview_truncates_safely() {
        let long = "a".repeat(1000);
        let preview = take_preview(&long);
        assert_eq!(preview, format!("{}…", "a".repeat(PREVIEW_BYTES)));
    }

    #[test]
    fn take_preview_counts_visible_text_before_truncating() {
        let prefix = "a".repeat(PREVIEW_BYTES - "数".len());
        assert_eq!(
            take_preview(&format!("\n{prefix}数\n")),
            format!("{prefix}数")
        );
        assert_eq!(
            take_preview(&format!("\n{prefix}🧩\n")),
            format!("{prefix}…")
        );
        assert_eq!(take_preview(&" ".repeat(PREVIEW_BYTES + 1)), "");
    }

    #[test]
    fn take_preview_short_unchanged() {
        let short = "short text";
        assert_eq!(take_preview(short), short);
    }

    #[test]
    fn selection_bounds_each_rendered_size_without_losing_shorter_fallbacks() {
        for limit in [2, usize::MAX] {
            let mut group = ContextGroup::new("H", limit);
            for id in (0..100).rev() {
                let section = match id {
                    0 => "a".repeat(MAX_CONTEXT_BYTES - 3),
                    1..=49 => "b".repeat(4096),
                    _ => format!("{id}"),
                };
                group.insert(FactEntry {
                    section: section.into_boxed_str(),
                    instant: None,
                    created_at: String::new(),
                    path: format!("{id:02}"),
                    confidence: 1.0,
                    session_id: String::new(),
                });
            }
            assert_eq!(group.by_size[&4096].len(), 1);
            assert_eq!(group.by_size[&2].len(), limit.min(50));

            let mut out = String::new();
            group.append_to(&mut out);
            assert_eq!(out, format!("H{}50", "a".repeat(MAX_CONTEXT_BYTES - 3)));
        }
    }
}
