//! User profile synthesis — Dreaming V3 "background memory synthesis" equivalent.
//!
//! Scans historical session logs and consolidated facts to build a structured
//! user profile with three dimensions (inspired by Dreaming V3):
//! - **Preferences**: recurring behavioral patterns (coding style, tool choices)
//! - **Constraints**: project rules and boundaries (language, framework, OS)
//! - **Context**: ongoing work and focus areas (active files, topics)
//!
//! The synthesized profile is stored as `.anolisa/user-profile.toml` and
//! can be queried via the `mem_dream` MCP tool.

use std::collections::{HashMap, HashSet};
use std::path::Path;

use chrono::Utc;
use serde::{Deserialize, Serialize};

use crate::audit::{AuditEntry, is_sanitized_query_path};
use crate::error::Result;
use crate::service::MemoryService;

/// Synthesized user profile.
#[derive(Debug, Default, Serialize, Deserialize)]
pub struct UserProfile {
    /// When this profile was last synthesized.
    pub synthesized_at: String,
    /// Number of sessions analyzed.
    pub sessions_analyzed: usize,
    /// Total tool calls analyzed.
    pub tool_calls_analyzed: usize,
    /// Recurring preferences (e.g. "prefers concise code", "uses vim keybindings").
    pub preferences: Vec<ProfileEntry>,
    /// Project constraints (e.g. "Rust 1.89", "Linux only").
    pub constraints: Vec<ProfileEntry>,
    /// Ongoing context (active files, topics, projects).
    pub context: Vec<ProfileEntry>,
}

/// A single profile entry with evidence count.
#[derive(Debug, Serialize, Deserialize)]
pub struct ProfileEntry {
    pub description: String,
    /// How many times this pattern was observed.
    pub evidence_count: usize,
    /// When this was last observed.
    pub last_seen: String,
}

/// Synthesize a user profile from session logs and consolidated facts.
pub fn synthesize_profile(svc: &MemoryService) -> Result<UserProfile> {
    let mut profile = UserProfile {
        synthesized_at: Utc::now().to_rfc3339(),
        ..Default::default()
    };

    // Phase 1: Analyze session logs from .anolisa/session-logs/
    let session_logs_dir = svc.mount.meta_dir.join("session-logs");
    if session_logs_dir.exists() {
        analyze_session_logs(&session_logs_dir, &mut profile)?;
    }

    // Load DB-authoritative supersession marks when the index is enabled.
    let superseded = match svc.index.as_deref() {
        Some(idx) => idx.superseded_paths()?,
        None => HashSet::new(),
    };

    // Phase 2: Analyze consolidated facts
    let facts_dir = svc.mount.root.join("facts");
    if facts_dir.exists() {
        analyze_facts(&facts_dir, &svc.mount.root, &superseded, &mut profile)?;
    }

    // Phase 3: Analyze observed notes
    let notes_dir = svc.mount.root.join("notes").join("observed");
    if notes_dir.exists() {
        analyze_notes(&notes_dir, &svc.mount.root, &superseded, &mut profile)?;
    }

    // Sort each dimension by evidence_count descending
    profile
        .preferences
        .sort_by_key(|e| std::cmp::Reverse(e.evidence_count));
    profile
        .constraints
        .sort_by_key(|e| std::cmp::Reverse(e.evidence_count));
    profile
        .context
        .sort_by_key(|e| std::cmp::Reverse(e.evidence_count));

    // Truncate to top 20 each
    profile.preferences.truncate(20);
    profile.constraints.truncate(20);
    profile.context.truncate(20);

    // Write profile to .anolisa/user-profile.toml
    let profile_path = svc.mount.meta_dir.join("user-profile.toml");
    let content = toml::to_string_pretty(&profile)
        .map_err(|e| crate::error::MemoryError::Other(format!("serialize profile: {e}")))?;
    std::fs::write(&profile_path, &content)?;

    svc.audit_log(
        AuditEntry::new("mem_dream")
            .path(format!(
                "{} preferences, {} constraints, {} context",
                profile.preferences.len(),
                profile.constraints.len(),
                profile.context.len()
            ))
            .bytes(content.len() as u64),
    );

    Ok(profile)
}

/// Analyze session log files for behavioral patterns.
fn analyze_session_logs(dir: &Path, profile: &mut UserProfile) -> Result<()> {
    let mut tool_frequency: HashMap<String, usize> = HashMap::new();
    let mut search_topics: HashMap<String, usize> = HashMap::new();
    let mut edited_files: HashMap<String, usize> = HashMap::new();

    for entry in std::fs::read_dir(dir)? {
        let entry = match entry {
            Ok(e) => e,
            Err(_) => continue,
        };
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("jsonl") {
            continue;
        }
        profile.sessions_analyzed += 1;

        let content = match std::fs::read_to_string(&path) {
            Ok(c) => c,
            Err(_) => continue,
        };

        for line in content.lines() {
            let entry: serde_json::Value = match serde_json::from_str(line) {
                Ok(v) => v,
                Err(_) => continue,
            };
            profile.tool_calls_analyzed += 1;

            let tool = entry["tool"].as_str().unwrap_or("");
            let path_str = entry["path"].as_str().unwrap_or("");

            // Track tool frequency
            *tool_frequency.entry(tool.to_string()).or_insert(0) += 1;

            // Track search topics. `memory_search` logs a sanitized
            // `<mode>:len=<bytes>` marker instead of the query, and the query
            // is unrecoverable from it — counting the marker would synthesize
            // a permanent "interested in: len=9" topic out of nothing. Rows
            // that recorded a query are left alone, including legacy ones whose
            // query itself ends in a `len=<digits>`-looking segment
            // (`bm25:packet:len=14` recorded `packet:len=14`).
            if (tool == "memory_search" || tool == "mem_grep") && !is_sanitized_query_path(path_str)
            {
                // Extract query from path field (format: "mode:query")
                if let Some(query) = path_str.split(':').nth(1) {
                    let query = query.trim().to_lowercase();
                    if query.len() > 3 {
                        *search_topics.entry(query).or_insert(0) += 1;
                    }
                }
            }

            // Track edited files
            if tool == "mem_edit" || tool == "mem_write" {
                if !path_str.is_empty() {
                    *edited_files.entry(path_str.to_string()).or_insert(0) += 1;
                }
            }
        }
    }

    // Extract preferences from tool usage patterns
    for (tool, count) in &tool_frequency {
        if *count >= 5 {
            profile.preferences.push(ProfileEntry {
                description: format!("frequently uses {tool} ({count} times)"),
                evidence_count: *count,
                last_seen: Utc::now().to_rfc3339(),
            });
        }
    }

    // Extract context from recurring search topics
    for (topic, count) in &search_topics {
        if *count >= 2 {
            profile.context.push(ProfileEntry {
                description: format!("interested in: {topic}"),
                evidence_count: *count,
                last_seen: Utc::now().to_rfc3339(),
            });
        }
    }

    // Extract context from frequently edited files
    for (file, count) in &edited_files {
        if *count >= 3 {
            profile.context.push(ProfileEntry {
                description: format!("actively working on: {file}"),
                evidence_count: *count,
                last_seen: Utc::now().to_rfc3339(),
            });
        }
    }

    Ok(())
}

/// Analyze consolidated facts for profile dimensions.
fn analyze_facts(
    dir: &Path,
    mount_root: &Path,
    superseded: &HashSet<String>,
    profile: &mut UserProfile,
) -> Result<()> {
    for category_entry in std::fs::read_dir(dir)? {
        let category_entry = match category_entry {
            Ok(e) => e,
            Err(_) => continue,
        };
        let ft = match category_entry.file_type() {
            Ok(ft) => ft,
            Err(_) => continue,
        };
        if !ft.is_dir() {
            continue;
        }
        let category = category_entry.file_name().to_string_lossy().to_string();

        let dir_entries = match std::fs::read_dir(category_entry.path()) {
            Ok(d) => d,
            Err(_) => continue,
        };
        for file_entry in dir_entries {
            let file_entry = match file_entry {
                Ok(e) => e,
                Err(_) => continue,
            };
            let path = file_entry.path();
            if path.extension().and_then(|e| e.to_str()) != Some("md") {
                continue;
            }
            if is_path_superseded(mount_root, &path, superseded) {
                continue;
            }
            let content = match std::fs::read_to_string(&path) {
                Ok(c) => c,
                Err(_) => continue,
            };

            // Parse frontmatter for category classification
            let fm = parse_frontmatter_flat(&content);
            if is_superseded(&fm) {
                continue;
            }
            let fact_category = fm.get("category").cloned().unwrap_or(category.clone());

            // Route to appropriate profile dimension
            match fact_category.as_str() {
                "lesson" | "change" => {
                    // Lessons and changes → preferences (behavioral patterns)
                    let body = extract_body(&content);
                    if !body.is_empty() {
                        let preview: String = body.chars().take(100).collect();
                        profile.preferences.push(ProfileEntry {
                            description: preview,
                            evidence_count: 1,
                            last_seen: fm.get("created_at").cloned().unwrap_or_default(),
                        });
                    }
                }
                "interest" | "working-context" => {
                    // Interests and working context → context dimension
                    let body = extract_body(&content);
                    if !body.is_empty() {
                        let preview: String = body.chars().take(100).collect();
                        profile.context.push(ProfileEntry {
                            description: preview,
                            evidence_count: 1,
                            last_seen: fm.get("created_at").cloned().unwrap_or_default(),
                        });
                    }
                }
                "promoted" | "summary" => {
                    // Promoted items and summaries → constraints (important decisions)
                    let body = extract_body(&content);
                    if !body.is_empty() {
                        let preview: String = body.chars().take(100).collect();
                        profile.constraints.push(ProfileEntry {
                            description: preview,
                            evidence_count: 1,
                            last_seen: fm.get("created_at").cloned().unwrap_or_default(),
                        });
                    }
                }
                _ => {}
            }
        }
    }

    Ok(())
}

/// Analyze observed notes for additional context.
fn analyze_notes(
    dir: &Path,
    mount_root: &Path,
    superseded: &HashSet<String>,
    profile: &mut UserProfile,
) -> Result<()> {
    for entry in std::fs::read_dir(dir)? {
        let entry = match entry {
            Ok(e) => e,
            Err(_) => continue,
        };
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("md") {
            continue;
        }
        if is_path_superseded(mount_root, &path, superseded) {
            continue;
        }
        let content = match std::fs::read_to_string(&path) {
            Ok(c) => c,
            Err(_) => continue,
        };

        let fm = parse_frontmatter_flat(&content);
        if is_superseded(&fm) {
            continue;
        }
        let hint = fm.get("hint").cloned().unwrap_or_default();

        // Route by hint
        match hint.to_lowercase().as_str() {
            "preference" | "style" | "convention" => {
                let body = extract_body(&content);
                let preview: String = body.chars().take(100).collect();
                if !preview.is_empty() {
                    profile.preferences.push(ProfileEntry {
                        description: preview,
                        evidence_count: 1,
                        last_seen: fm.get("created_at").cloned().unwrap_or_default(),
                    });
                }
            }
            "decision" | "architecture" | "constraint" => {
                let body = extract_body(&content);
                let preview: String = body.chars().take(100).collect();
                if !preview.is_empty() {
                    profile.constraints.push(ProfileEntry {
                        description: preview,
                        evidence_count: 1,
                        last_seen: fm.get("created_at").cloned().unwrap_or_default(),
                    });
                }
            }
            _ => {
                let body = extract_body(&content);
                let preview: String = body.chars().take(80).collect();
                if !preview.is_empty() {
                    profile.context.push(ProfileEntry {
                        description: preview,
                        evidence_count: 1,
                        last_seen: fm.get("created_at").cloned().unwrap_or_default(),
                    });
                }
            }
        }
    }

    Ok(())
}

fn parse_frontmatter_flat(content: &str) -> HashMap<String, String> {
    let mut fm = HashMap::new();
    if let Some(rest) = content.strip_prefix("---\n") {
        if let Some(end) = rest.find("\n---") {
            for line in rest[..end].lines() {
                if let Some((key, value)) = line.split_once(": ") {
                    let key = key.trim();
                    let value = value.trim();
                    let value = value
                        .strip_prefix('"')
                        .and_then(|v| v.strip_suffix('"'))
                        .or_else(|| value.strip_prefix('\'').and_then(|v| v.strip_suffix('\'')))
                        .unwrap_or(value);
                    if !key.starts_with(' ') && !key.starts_with('-') {
                        fm.insert(key.to_string(), value.to_string());
                    }
                }
            }
        }
    }
    fm
}

fn is_path_superseded(mount_root: &Path, path: &Path, superseded: &HashSet<String>) -> bool {
    if superseded.is_empty() {
        return false;
    }
    path.strip_prefix(mount_root)
        .ok()
        .and_then(|rel| rel.to_str())
        .is_some_and(|rel| superseded.contains(rel))
}

fn is_superseded(frontmatter: &HashMap<String, String>) -> bool {
    frontmatter
        .get("superseded_by")
        .is_some_and(|replacement| !replacement.trim().is_empty())
}

fn extract_body(content: &str) -> String {
    // Same fence rule as the canonical key reader, so a file that ends at its
    // closing fence yields an empty body instead of the raw fence block
    // (GH-3580).
    match super::frontmatter::split(content) {
        Some((_, body)) => body.trim().to_string(),
        None => content.trim().to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_frontmatter_basic() {
        let content = "---\ncategory: lesson\nhint: preference\n---\nBody text";
        let fm = parse_frontmatter_flat(content);
        assert_eq!(fm.get("category").unwrap(), "lesson");
        assert_eq!(fm.get("hint").unwrap(), "preference");
    }

    #[test]
    fn profile_readers_skip_superseded_facts_and_observations() {
        let dir = tempfile::tempdir().unwrap();
        let facts = dir.path().join("facts");
        let promoted = facts.join("promoted");
        std::fs::create_dir_all(&promoted).unwrap();
        std::fs::write(
            promoted.join("old.md"),
            "---\ncategory: promoted\nsuperseded_by: new\n---\nUse release channel alpha.\n",
        )
        .unwrap();
        std::fs::write(
            promoted.join("new.md"),
            "---\ncategory: promoted\n---\nUse release channel stable.\n",
        )
        .unwrap();

        let notes = dir.path().join("notes");
        std::fs::create_dir_all(&notes).unwrap();
        std::fs::write(
            notes.join("past.md"),
            "---\nhint: decision\nsuperseded_by: new\n---\nSign off on alpha.\n",
        )
        .unwrap();
        std::fs::write(
            notes.join("now.md"),
            "---\nhint: decision\n---\nSign off on stable.\n",
        )
        .unwrap();

        let mut profile = UserProfile::default();
        let empty = HashSet::new();
        analyze_facts(&facts, dir.path(), &empty, &mut profile).unwrap();
        analyze_notes(&notes, dir.path(), &empty, &mut profile).unwrap();
        assert_eq!(profile.constraints.len(), 2);
        assert!(
            profile
                .constraints
                .iter()
                .any(|e| e.description == "Use release channel stable.")
        );
        assert!(
            profile
                .constraints
                .iter()
                .any(|e| e.description == "Sign off on stable.")
        );
        assert!(
            !profile
                .constraints
                .iter()
                .any(|e| e.description.contains("alpha"))
        );
        assert!(promoted.join("old.md").exists());
        assert!(notes.join("past.md").exists());
    }

    #[test]
    fn profile_readers_skip_index_only_superseded_entries() {
        let dir = tempfile::tempdir().unwrap();
        let facts = dir.path().join("facts");
        let promoted = facts.join("promoted");
        let notes = dir.path().join("notes").join("observed");
        std::fs::create_dir_all(&promoted).unwrap();
        std::fs::create_dir_all(&notes).unwrap();
        std::fs::write(
            promoted.join("db-old.md"),
            "Old fact without frontmatter.\n",
        )
        .unwrap();
        std::fs::write(
            promoted.join("db-new.md"),
            "---\ncategory: promoted\n---\nCurrent fact.\n",
        )
        .unwrap();
        std::fs::write(notes.join("db-past.md"), "Old note without frontmatter.\n").unwrap();
        std::fs::write(
            notes.join("db-now.md"),
            "---\nhint: decision\n---\nCurrent note.\n",
        )
        .unwrap();

        let superseded: HashSet<String> = [
            "facts/promoted/db-old.md".to_string(),
            "notes/observed/db-past.md".to_string(),
        ]
        .into_iter()
        .collect();
        let mut profile = UserProfile::default();
        analyze_facts(&facts, dir.path(), &superseded, &mut profile).unwrap();
        analyze_notes(&notes, dir.path(), &superseded, &mut profile).unwrap();
        assert_eq!(profile.constraints.len(), 2);
        assert!(profile.context.is_empty());
        assert!(
            profile
                .constraints
                .iter()
                .any(|e| e.description == "Current fact.")
        );
        assert!(
            profile
                .constraints
                .iter()
                .any(|e| e.description == "Current note.")
        );
        assert!(promoted.join("db-old.md").exists());
        assert!(notes.join("db-past.md").exists());
    }

    #[test]
    fn supersession_requires_nonempty_frontmatter_value() {
        for value in ["", "   ", "\"\"", "\" \"", "''", "'   '"] {
            let parsed = parse_frontmatter_flat(&format!("---\nsuperseded_by: {value}\n---\nbody"));
            assert!(!is_superseded(&parsed), "value {value:?} should be empty");
        }
        let body_only =
            parse_frontmatter_flat("---\ncategory: promoted\n---\ntext superseded_by: new");
        assert!(!is_superseded(&body_only));
        let quoted = parse_frontmatter_flat("---\nsuperseded_by: 'replacement'\n---\nbody");
        assert!(is_superseded(&quoted));
        let dquoted = parse_frontmatter_flat("---\nsuperseded_by: \"replacement\"\n---\nbody");
        assert!(is_superseded(&dquoted));
    }

    #[test]
    fn superseded_facts_do_not_take_top_twenty_slots() {
        let dir = tempfile::tempdir().unwrap();
        let promoted = dir.path().join("facts").join("promoted");
        std::fs::create_dir_all(&promoted).unwrap();
        for index in 0..23 {
            let obsolete = if index < 2 {
                "superseded_by: replacement\n"
            } else {
                ""
            };
            let content = format!("---\ncategory: promoted\n{obsolete}---\nitem-{index:02}\n");
            std::fs::write(promoted.join(format!("{index:02}.md")), content).unwrap();
        }
        let mut profile = UserProfile::default();
        let empty = HashSet::new();
        analyze_facts(&dir.path().join("facts"), dir.path(), &empty, &mut profile).unwrap();
        assert_eq!(profile.constraints.len(), 21);
        profile.constraints.truncate(20);
        assert_eq!(profile.constraints.len(), 20);
        assert!(
            profile
                .constraints
                .iter()
                .all(|entry| !entry.description.contains("item-00")
                    && !entry.description.contains("item-01"))
        );
    }

    #[test]
    fn extract_body_with_frontmatter() {
        let content = "---\nid: abc\n---\n\nThis is the body.";
        let body = extract_body(content);
        assert_eq!(body, "This is the body.");
    }

    #[test]
    fn extract_body_closing_fence_without_trailing_newline() {
        // GH-3580: the fence block is not body text just because the file
        // ends at its closing fence.
        let content = "---\nid: abc\n---";
        assert_eq!(extract_body(content), "");
        assert_eq!(extract_body("---\nid: abc\n---\nreal body"), "real body");
    }

    #[test]
    fn extract_body_without_frontmatter() {
        let content = "Just plain text.";
        let body = extract_body(content);
        assert_eq!(body, "Just plain text.");
    }

    #[test]
    fn profile_entry_serialize() {
        let entry = ProfileEntry {
            description: "test".into(),
            evidence_count: 5,
            last_seen: "2026-06-11T00:00:00Z".into(),
        };
        let toml_str = toml::to_string(&entry).unwrap();
        assert!(toml_str.contains("test"));
        assert!(toml_str.contains("5"));
    }

    #[test]
    fn session_log_reader_counts_only_recorded_queries() {
        let dir = tempfile::tempdir().unwrap();
        let row = |tool: &str, path: &str| {
            serde_json::json!({
                "ts": "2026-10-04T08:00:00Z",
                "tool": tool,
                "path": path,
                "ok": true,
            })
            .to_string()
        };
        let log = [
            // Sanitized markers: two searches of a 9-byte query.
            row("memory_search", "bm25:len=9"),
            row("memory_search", "bm25(fallback from hybrid):len=9"),
            // Legacy rows that still record the query itself.
            row("memory_search", "bm25:rust ownership"),
            row("memory_search", "hybrid:Rust Ownership"),
        ]
        .join("\n");
        std::fs::write(dir.path().join("session-1.jsonl"), log + "\n").unwrap();

        let mut profile = UserProfile::default();
        analyze_session_logs(dir.path(), &mut profile).unwrap();

        let topics: Vec<&str> = profile
            .context
            .iter()
            .map(|e| e.description.as_str())
            .collect();
        assert_eq!(
            topics,
            ["interested in: rust ownership"],
            "sanitized markers must not become profile topics"
        );
        assert_eq!(profile.tool_calls_analyzed, 4);
    }

    #[test]
    fn session_log_reader_keeps_legacy_queries_with_inner_colons() {
        // Regression: `bm25:packet:len=14` recorded the query `packet:len=14`
        // before sanitization landed. Treating it as a marker dropped the
        // `interested in: packet` topic these rows used to synthesize, while a
        // genuine marker must still contribute nothing.
        let dir = tempfile::tempdir().unwrap();
        let row = |path: &str| {
            serde_json::json!({
                "ts": "2026-10-04T08:00:00Z",
                "tool": "memory_search",
                "path": path,
                "ok": true,
            })
            .to_string()
        };
        let log = [
            row("bm25:packet:len=14"),
            row("bm25:packet:len=14"),
            row("bm25:packet:len=14"),
            row("bm25:len=14"),
            row("bm25(fallback from hybrid):len=14"),
        ]
        .join("\n");
        std::fs::write(dir.path().join("session-1.jsonl"), log + "\n").unwrap();

        let mut profile = UserProfile::default();
        analyze_session_logs(dir.path(), &mut profile).unwrap();

        let topics: Vec<&str> = profile
            .context
            .iter()
            .map(|e| e.description.as_str())
            .collect();
        assert_eq!(
            topics,
            ["interested in: packet"],
            "legacy rows keep their recorded query; markers stay skipped"
        );
        assert_eq!(
            profile.context[0].evidence_count, 3,
            "only the three recorded rows count as evidence"
        );
        assert_eq!(profile.tool_calls_analyzed, 5);
    }
}
