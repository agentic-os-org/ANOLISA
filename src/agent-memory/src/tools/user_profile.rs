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

use std::cmp::Ordering;
use std::collections::HashMap;
use std::path::Path;

use chrono::{DateTime, Utc};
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

type EvidenceCounts = HashMap<String, (usize, String)>;

#[derive(Default)]
struct ProfileEvidence {
    preferences: EvidenceCounts,
    constraints: EvidenceCounts,
    context: EvidenceCounts,
}

fn ts_sort_key(ts: &str) -> (u8, i64, u32, &str) {
    match DateTime::parse_from_rfc3339(ts) {
        Ok(dt) => (1, dt.timestamp(), dt.timestamp_subsec_nanos(), ts),
        Err(_) => (0, i64::MIN, 0, ts),
    }
}

fn compare_entries(a: &ProfileEntry, b: &ProfileEntry) -> Ordering {
    b.evidence_count
        .cmp(&a.evidence_count)
        .then_with(|| ts_sort_key(&b.last_seen).cmp(&ts_sort_key(&a.last_seen)))
        .then_with(|| a.description.cmp(&b.description))
}

fn record_evidence(evidence: &mut EvidenceCounts, key: String, count: usize, last_seen: &str) {
    let (total, latest_ts) = evidence.entry(key).or_default();
    *total = total.saturating_add(count);
    if ts_sort_key(last_seen) > ts_sort_key(latest_ts) {
        *latest_ts = last_seen.to_owned();
    }
}

fn rank_dimension(mut evidence: EvidenceCounts, entries: &mut Vec<ProfileEntry>) {
    for entry in entries.drain(..) {
        record_evidence(
            &mut evidence,
            entry.description,
            entry.evidence_count,
            &entry.last_seen,
        );
    }
    entries.extend(
        evidence
            .into_iter()
            .map(|(description, (evidence_count, last_seen))| ProfileEntry {
                description,
                evidence_count,
                last_seen,
            }),
    );
    entries.sort_unstable_by(compare_entries);
    entries.truncate(20);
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

    let mut evidence = ProfileEvidence::default();

    // Phase 2: Analyze consolidated facts
    let facts_dir = svc.mount.root.join("facts");
    if facts_dir.exists() {
        analyze_facts(&facts_dir, &mut evidence)?;
    }

    // Phase 3: Analyze observed notes
    let notes_dir = svc.mount.root.join("notes").join("observed");
    if notes_dir.exists() {
        analyze_notes(&notes_dir, &mut evidence)?;
    }

    rank_dimension(evidence.preferences, &mut profile.preferences);
    rank_dimension(evidence.constraints, &mut profile.constraints);
    rank_dimension(evidence.context, &mut profile.context);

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
    let mut tool_frequency = EvidenceCounts::new();
    let mut search_topics = EvidenceCounts::new();
    let mut edited_files = EvidenceCounts::new();
    let fallback_ts = if profile.synthesized_at.is_empty() {
        Utc::now().to_rfc3339()
    } else {
        profile.synthesized_at.clone()
    };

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
            let ts = entry["ts"]
                .as_str()
                .filter(|ts| DateTime::parse_from_rfc3339(ts).is_ok())
                .unwrap_or_default();

            // Track tool frequency
            record_evidence(&mut tool_frequency, tool.to_string(), 1, ts);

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
                if let Some(query) = path_str.split_once(':').map(|(_, query)| query) {
                    let query = query.trim().to_lowercase();
                    if query.len() > 3 {
                        record_evidence(&mut search_topics, query, 1, ts);
                    }
                }
            }

            // Track edited files
            if (tool == "mem_edit" || tool == "mem_write") && !path_str.is_empty() {
                record_evidence(&mut edited_files, path_str.to_string(), 1, ts);
            }
        }
    }

    // Apply the fallback after scanning every row so it cannot mask historical evidence.
    let last_seen = |latest_ts: String| {
        if latest_ts.is_empty() {
            fallback_ts.clone()
        } else {
            latest_ts
        }
    };

    // Extract preferences from tool usage patterns
    for (tool, (count, latest_ts)) in tool_frequency {
        if count >= 5 {
            profile.preferences.push(ProfileEntry {
                description: format!("frequently uses {tool} ({count} times)"),
                evidence_count: count,
                last_seen: last_seen(latest_ts),
            });
        }
    }

    // Extract context from recurring search topics
    for (topic, (count, latest_ts)) in search_topics {
        if count >= 2 {
            profile.context.push(ProfileEntry {
                description: format!("interested in: {topic}"),
                evidence_count: count,
                last_seen: last_seen(latest_ts),
            });
        }
    }

    // Extract context from frequently edited files
    for (file, (count, latest_ts)) in edited_files {
        if count >= 3 {
            profile.context.push(ProfileEntry {
                description: format!("actively working on: {file}"),
                evidence_count: count,
                last_seen: last_seen(latest_ts),
            });
        }
    }

    profile.preferences.sort_unstable_by(compare_entries);
    profile.context.sort_unstable_by(compare_entries);
    Ok(())
}

/// Analyze consolidated facts for profile dimensions.
fn analyze_facts(dir: &Path, evidence: &mut ProfileEvidence) -> Result<()> {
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
            let content = match std::fs::read_to_string(&path) {
                Ok(c) => c,
                Err(_) => continue,
            };

            // Parse frontmatter for category classification
            let fm = parse_frontmatter_flat(&content);
            let fact_category = fm.get("category").map_or(category.as_str(), String::as_str);
            let dimension = match fact_category {
                "lesson" | "change" => &mut evidence.preferences,
                "interest" | "working-context" => &mut evidence.context,
                "promoted" | "summary" => &mut evidence.constraints,
                _ => continue,
            };
            let body = extract_body(&content);
            if !body.is_empty() {
                let preview = body.chars().take(100).collect();
                let ts = fm.get("created_at").map_or("", String::as_str);
                record_evidence(dimension, preview, 1, ts);
            }
        }
    }

    Ok(())
}

/// Analyze observed notes for additional context.
fn analyze_notes(dir: &Path, evidence: &mut ProfileEvidence) -> Result<()> {
    for entry in std::fs::read_dir(dir)? {
        let entry = match entry {
            Ok(e) => e,
            Err(_) => continue,
        };
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("md") {
            continue;
        }
        let content = match std::fs::read_to_string(&path) {
            Ok(c) => c,
            Err(_) => continue,
        };

        let fm = parse_frontmatter_flat(&content);
        let hint = fm.get("hint").cloned().unwrap_or_default();

        // Route by hint
        let (dimension, preview_len) = match hint.to_lowercase().as_str() {
            "preference" | "style" | "convention" => (&mut evidence.preferences, 100),
            "decision" | "architecture" | "constraint" => (&mut evidence.constraints, 100),
            _ => (&mut evidence.context, 80),
        };
        let body = extract_body(&content);
        if !body.is_empty() {
            let preview = body.chars().take(preview_len).collect();
            let ts = fm.get("created_at").map_or("", String::as_str);
            record_evidence(dimension, preview, 1, ts);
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
                    let value = value.trim().trim_matches('"');
                    if !key.starts_with(' ') && !key.starts_with('-') {
                        fm.insert(key.to_string(), value.to_string());
                    }
                }
            }
        }
    }
    fm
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
    use serde_json::json;

    fn write_log(dir: &Path, name: &str, rows: &[serde_json::Value]) {
        std::fs::create_dir_all(dir).unwrap();
        let log = rows
            .iter()
            .map(serde_json::Value::to_string)
            .collect::<Vec<_>>()
            .join("\n");
        std::fs::write(dir.join(name), log + "\n").unwrap();
    }

    fn profile_service() -> (tempfile::TempDir, MemoryService) {
        let dir = tempfile::tempdir().unwrap();
        let mut config = crate::config::AppConfig::default();
        config.memory.paths.base_dir = dir.path().join("store").to_string_lossy().into();
        config.memory.session.base_dir = dir.path().join("sessions").to_string_lossy().into();
        config.memory.mount.strategy = crate::mount::MountStrategyKind::Userland;
        config.memory.index.enabled = false;
        config.memory.git.enabled = false;
        let svc = MemoryService::new(config).unwrap();
        (dir, svc)
    }

    fn write_profile_source(dir: &Path, name: &str, metadata: &str, body: &str) {
        std::fs::create_dir_all(dir).unwrap();
        std::fs::write(dir.join(name), format!("---\n{metadata}\n---\n{body}\n")).unwrap();
    }

    fn descriptions(entries: &[ProfileEntry]) -> Vec<&str> {
        entries.iter().map(|e| e.description.as_str()).collect()
    }

    #[test]
    fn parse_frontmatter_basic() {
        let content = "---\ncategory: lesson\nhint: preference\n---\nBody text";
        let fm = parse_frontmatter_flat(content);
        assert_eq!(fm.get("category").unwrap(), "lesson");
        assert_eq!(fm.get("hint").unwrap(), "preference");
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
        // before sanitization landed. It should produce the full topic
        // `interested in: packet:len=14` alongside genuine markers.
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
            ["interested in: packet:len=14"],
            "legacy rows keep their recorded query; markers stay skipped"
        );
        assert_eq!(
            profile.context[0].evidence_count, 3,
            "only the three recorded rows count as evidence"
        );
        assert_eq!(profile.tool_calls_analyzed, 5);
    }

    #[test]
    fn session_log_reader_keeps_urls_and_namespaced_queries() {
        let dir = tempfile::tempdir().unwrap();
        let mut rows = Vec::new();
        for path in [
            "notes:https://example.com",
            "bm25:foo:bar",
            "bm25:std::io::Error",
        ] {
            rows.push(json!({"tool": "memory_search", "path": path}));
            rows.push(json!({"tool": "mem_grep", "path": path}));
        }
        write_log(dir.path(), "session.jsonl", &rows);
        let mut profile = UserProfile::default();
        analyze_session_logs(dir.path(), &mut profile).unwrap();
        assert_eq!(
            descriptions(&profile.context),
            [
                "interested in: foo:bar",
                "interested in: https://example.com",
                "interested in: std::io::error",
            ]
        );
    }

    #[test]
    fn session_log_reader_keeps_newest_valid_timestamps_per_item() {
        let dir = tempfile::tempdir().unwrap();
        let earlier = "2025-12-31T23:00:00+08:00";
        let newest = "2025-12-31T16:30:00Z";
        let fallback = "2026-01-01T00:00:00Z";
        let search = |ts| json!({"tool": "memory_search", "path": "bm25:packet", "ts": ts});
        let write = |ts| json!({"tool": "mem_write", "path": "state.md", "ts": ts});
        write_log(
            dir.path(),
            "first.jsonl",
            &[search(newest), write(newest), search("invalid")],
        );
        write_log(
            dir.path(),
            "second.jsonl",
            &[
                search(earlier),
                write(earlier),
                write("invalid"),
                json!({"tool": "memory_search", "path": "bm25:packet"}),
                json!({"tool": "memory_search", "path": "bm25:packet"}),
                json!({"tool": "memory_search", "path": "bm25:undated", "ts": "invalid"}),
                json!({"tool": "memory_search", "path": "bm25:undated"}),
            ],
        );

        let mut profile = UserProfile {
            synthesized_at: fallback.into(),
            ..Default::default()
        };
        analyze_session_logs(dir.path(), &mut profile).unwrap();
        assert_eq!(profile.sessions_analyzed, 2);
        assert_eq!(profile.tool_calls_analyzed, 10);
        assert_eq!(profile.preferences[0].evidence_count, 7);
        assert_eq!(profile.preferences[0].last_seen, newest);
        assert_eq!(
            profile
                .context
                .iter()
                .map(|entry| (
                    entry.description.as_str(),
                    entry.evidence_count,
                    entry.last_seen.as_str()
                ))
                .collect::<Vec<_>>(),
            [
                ("interested in: packet", 5, newest),
                ("actively working on: state.md", 3, newest),
                ("interested in: undated", 2, fallback),
            ]
        );
    }

    #[test]
    fn session_log_reader_uses_one_fallback_for_items_without_valid_timestamps() {
        let dir = tempfile::tempdir().unwrap();
        let mut rows = vec![json!({"tool": "mem_grep", "path": "notes:packet", "ts": "invalid"})];
        rows.extend(std::iter::repeat_n(
            json!({"tool": "mem_grep", "path": "notes:packet"}),
            4,
        ));
        rows.extend(std::iter::repeat_n(
            json!({"tool": "mem_edit", "path": "state.md", "ts": "invalid"}),
            3,
        ));
        write_log(dir.path(), "session.jsonl", &rows);

        let mut profile = UserProfile {
            synthesized_at: "2026-01-01T00:00:00Z".into(),
            ..Default::default()
        };
        analyze_session_logs(dir.path(), &mut profile).unwrap();
        assert_eq!(profile.context.len(), 2);
        for entry in profile.preferences.iter().chain(&profile.context) {
            assert_eq!(entry.last_seen, profile.synthesized_at);
        }

        let mut profile = UserProfile::default();
        analyze_session_logs(dir.path(), &mut profile).unwrap();
        let fallback = &profile.preferences[0].last_seen;
        assert!(chrono::DateTime::parse_from_rfc3339(fallback).is_ok());
        assert!(
            profile
                .context
                .iter()
                .all(|entry| &entry.last_seen == fallback)
        );
    }

    #[test]
    fn synthesize_profile_merges_duplicate_facts_and_notes_by_dimension() {
        let (_dir, svc) = profile_service();
        let facts = svc.mount.root.join("facts");
        let notes = svc.mount.root.join("notes/observed");
        let shared = "interested in: packet";
        let newest = "2026-01-01T01:30:00Z";
        for (category, hint) in [
            ("lesson", "preference"),
            ("promoted", "constraint"),
            ("interest", "context"),
        ] {
            let fact_dir = facts.join(category);
            let note_metadata = format!("hint: {hint}");
            write_profile_source(
                &fact_dir,
                "earlier.md",
                "created_at: 2026-01-01T09:00:00+08:00",
                shared,
            );
            write_profile_source(&fact_dir, "malformed.md", "created_at: unknown", shared);
            write_profile_source(
                &notes,
                &format!("{hint}-newest.md"),
                &format!("{note_metadata}\ncreated_at: {newest}"),
                shared,
            );
            write_profile_source(
                &notes,
                &format!("{hint}-undated.md"),
                &note_metadata,
                shared,
            );
            for i in 0..19 {
                write_profile_source(
                    &fact_dir,
                    &format!("unique-{i}.md"),
                    "created_at: ",
                    &format!("unique {i:02}"),
                );
            }
        }
        write_log(
            &svc.mount.meta_dir.join("session-logs"),
            "session.jsonl",
            &[
                json!({"tool": "memory_search", "path": "bm25:packet", "ts": "2026-01-01T00:01:00Z"}),
                json!({"tool": "memory_search", "path": "bm25:packet", "ts": "2026-01-01T00:02:00Z"}),
            ],
        );

        let profile = synthesize_profile(&svc).unwrap();
        for (entries, count) in [
            (&profile.preferences, 4),
            (&profile.constraints, 4),
            (&profile.context, 6),
        ] {
            assert_eq!(entries.len(), 20);
            assert_eq!(entries[0].description, shared);
            assert_eq!(entries[0].evidence_count, count);
            assert_eq!(entries[0].last_seen, newest);
            for (i, entry) in entries[1..].iter().enumerate() {
                assert_eq!(entry.description, format!("unique {i:02}"));
                assert_eq!(entry.evidence_count, 1);
            }
        }
    }

    #[test]
    fn synthesize_profile_ranks_the_same_top_twenty_on_repeated_runs() {
        let (_dir, svc) = profile_service();
        let logs = svc.mount.meta_dir.join("session-logs");
        let notes = svc.mount.root.join("notes/observed");
        let mut rows = Vec::new();
        for i in (0..24).rev() {
            let ts = match i {
                21 => "invalid",
                22 => "2026-01-01T09:00:00+08:00",
                23 => "2026-01-01T01:00:00.001Z",
                _ => "2026-01-01T00:00:00Z",
            };
            let log_ts = if i == 21 { "2025-01-01T00:00:00Z" } else { ts };
            let row =
                json!({"tool": "mem_grep", "path": format!("notes:topic {i:02}"), "ts": log_ts});
            rows.extend([row.clone(), row]);
            for hint in ["style", "decision"] {
                write_profile_source(
                    &notes,
                    &format!("{hint}-{i}.md"),
                    &format!("hint: {hint}\ncreated_at: {ts}"),
                    &format!("topic {i:02}"),
                );
            }
        }
        write_log(&logs, "session.jsonl", &rows);

        let order = [23, 22].into_iter().chain(0..21).chain([21]);
        let topics = order.map(|i| format!("topic {i:02}")).collect::<Vec<_>>();
        let expected = topics
            .iter()
            .map(|topic| format!("interested in: {topic}"))
            .collect::<Vec<_>>();
        let preferences = std::iter::once("frequently uses mem_grep (48 times)")
            .chain(topics.iter().take(19).map(String::as_str))
            .collect::<Vec<_>>();
        for _ in 0..5 {
            let mut logs_only = UserProfile::default();
            analyze_session_logs(&logs, &mut logs_only).unwrap();
            assert_eq!(descriptions(&logs_only.context), expected);

            let profile = synthesize_profile(&svc).unwrap();
            assert_eq!(descriptions(&profile.context), expected[..20]);
            assert_eq!(descriptions(&profile.preferences), preferences);
            assert_eq!(descriptions(&profile.constraints), topics[..20]);
        }
    }
}
