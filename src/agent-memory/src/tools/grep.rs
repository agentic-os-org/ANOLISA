use std::io::{BufRead, BufReader, ErrorKind};
use std::os::fd::AsFd;
use std::path::Path;

use globset::{Glob, GlobMatcher};
use regex::Regex;
use serde::Serialize;
use walkdir::WalkDir;

use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::ns::paths::{relative_to_mount, resolve_path};
use crate::safe_fs;
use crate::service::MemoryService;

const TOOL: &str = "mem_grep";
const DEFAULT_MAX_HITS: usize = 200;
const MAX_LINE_LEN: usize = 4096;
const MAX_DEPTH: usize = 16;

#[derive(Debug, Clone, Default)]
pub struct GrepOptions {
    /// Directory to search under. Empty / "." means mount root.
    pub dir: String,
    /// Optional file glob (e.g. `**/*.md`).
    pub r#type: Option<String>,
    /// Maximum number of matches to return; defaults to 200.
    pub max: Option<usize>,
    /// Case-insensitive search.
    pub case_insensitive: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct GrepHit {
    pub path: String,
    pub line: usize,
    pub text: String,
}

/// Regex search across files under `opts.dir`. The `.anolisa` meta dir is
/// always excluded; non-UTF8 lines are skipped.
pub fn grep(svc: &MemoryService, pattern: &str, opts: GrepOptions) -> Result<Vec<GrepHit>> {
    if pattern.is_empty() {
        let err = MemoryError::InvalidArgument("empty pattern".into());
        svc.audit_log(AuditEntry::new(TOOL).error(err.to_string()));
        return Err(err);
    }

    let dir = if opts.dir.is_empty() || opts.dir == "." {
        svc.mount.root.clone()
    } else {
        match resolve_path(&svc.mount, &opts.dir) {
            Ok(p) => p,
            Err(e) => {
                svc.audit_log(
                    AuditEntry::new(TOOL)
                        .path(opts.dir.clone())
                        .error(e.to_string()),
                );
                return Err(e);
            }
        }
    };

    if !dir.is_dir() {
        let rel = relative_to_mount(&svc.mount, &dir);
        let err = MemoryError::InvalidArgument(format!("'{rel}' is not a directory"));
        svc.audit_log(AuditEntry::new(TOOL).path(rel).error(err.to_string()));
        return Err(err);
    }

    let re_src = if opts.case_insensitive {
        format!("(?i){pattern}")
    } else {
        pattern.to_string()
    };
    let re = Regex::new(&re_src)?;

    let glob_matcher: Option<GlobMatcher> = match opts.r#type.as_deref() {
        Some(g) => Some(Glob::new(g)?.compile_matcher()),
        None => None,
    };

    let max = opts.max.unwrap_or(DEFAULT_MAX_HITS);
    if max == 0 {
        // Avoid scanning the tree and never exceed a zero-hit cap; inputs
        // above have already been validated.
        svc.audit_log(
            AuditEntry::new(TOOL)
                .path(relative_to_mount(&svc.mount, &dir))
                .bytes(0),
        );
        return Ok(Vec::new());
    }
    let meta_dir = svc.mount.root.join(svc.mount.meta_dir_name());
    let mut hits = Vec::new();

    'outer: for entry in WalkDir::new(&dir)
        .max_depth(MAX_DEPTH)
        .into_iter()
        .filter_entry(|e| !e.path().starts_with(&meta_dir))
    {
        let entry = match entry {
            Ok(e) => e,
            Err(_) => continue,
        };
        if !entry.file_type().is_file() {
            continue;
        }

        let rel_path = relative_to_mount(&svc.mount, entry.path());

        if let Some(m) = &glob_matcher {
            if !m.is_match(&rel_path) {
                continue;
            }
        }

        // walkdir gives us absolute paths; route the open through
        // safe_fs so symlink swaps between entry discovery and open
        // cannot leak file content from outside the mount.
        let f = match safe_fs::open_read(svc.mount.root_fd.as_fd(), Path::new(&rel_path)) {
            Ok(f) => f,
            Err(_) => continue,
        };
        let reader = BufReader::new(f);
        for (idx, line_result) in reader.lines().enumerate() {
            let mut line = match line_result {
                Ok(l) => l,
                Err(e) if e.kind() == ErrorKind::InvalidData => continue,
                Err(_) => break,
            };
            if line.len() > MAX_LINE_LEN {
                // String::truncate panics when the cut lands inside a
                // multi-byte UTF-8 sequence, so walk back to the nearest
                // char boundary: a single long CJK line would otherwise
                // panic the worker on an ordinary grep call.
                let mut cut = MAX_LINE_LEN;
                while !line.is_char_boundary(cut) {
                    cut -= 1;
                }
                line.truncate(cut);
            }
            if re.is_match(&line) {
                // Truncation keeps the original allocation. Copy only the
                // visible prefix when the line buffer exceeds the hit limit.
                let line = if line.capacity() > MAX_LINE_LEN {
                    line.as_str().to_owned()
                } else {
                    line
                };
                hits.push(GrepHit {
                    path: rel_path.clone(),
                    line: idx + 1,
                    text: line,
                });
                if hits.len() >= max {
                    break 'outer;
                }
            }
        }
    }

    svc.audit_log(
        AuditEntry::new(TOOL)
            .path(relative_to_mount(&svc.mount, &dir))
            .bytes(hits.len() as u64),
    );

    Ok(hits)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::AppConfig;
    use tempfile::tempdir;

    fn setup() -> (tempfile::TempDir, MemoryService) {
        let tmp = tempdir().unwrap();
        let mut config = AppConfig::default();
        config.memory.paths.base_dir = tmp.path().to_string_lossy().to_string();
        config.memory.index.enabled = false;
        config.memory.git.enabled = false;
        config.memory.consolidation.enabled = false;
        config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().to_string();
        let svc = MemoryService::new(config).unwrap();
        (tmp, svc)
    }

    #[test]
    fn grep_does_not_retain_full_line_buffers_for_clipped_hits() {
        let (_tmp, svc) = setup();
        let line = "x".repeat(MAX_LINE_LEN * 16);
        let content = format!("{line}\nother\n{line}\n{line}");
        svc.write("notes/long.log", &content, false).unwrap();

        let hits = grep(&svc, "^x", GrepOptions::default()).unwrap();
        assert_eq!(hits.len(), 3);
        for (hit, number) in hits.iter().zip([1, 3, 4]) {
            assert_eq!(hit.path, "notes/long.log");
            assert_eq!(hit.line, number);
            assert_eq!(hit.text, &line[..MAX_LINE_LEN]);
        }

        // Leave room for allocator rounding. All three prefixes together
        // should retain less memory than one of the original lines.
        let retained: usize = hits.iter().map(|hit| hit.text.capacity()).sum();
        assert!(retained < line.len(), "retained {retained} bytes");
    }

    /// A single line that crosses MAX_LINE_LEN inside a multi-byte UTF-8
    /// sequence must be clipped, not panic String::truncate's char-boundary
    /// assertion: `grep` runs on ordinary user files, so `mem_grep` used to
    /// panic the worker on any long CJK line.
    #[test]
    fn grep_clips_an_oversized_multibyte_line_instead_of_panicking() {
        let (_tmp, svc) = setup();
        let notes = svc.mount.root.join("notes");
        std::fs::create_dir_all(&notes).unwrap();
        // 3000 * 3 bytes = 9000 bytes, all multi-byte: the 4096-byte cap
        // lands mid-character.
        std::fs::write(notes.join("cjk.md"), "中".repeat(3000)).unwrap();

        let hits = grep(
            &svc,
            "中",
            GrepOptions {
                dir: "notes".into(),
                ..Default::default()
            },
        )
        .expect("grep must not panic on a mid-character line cap");
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].text.chars().count(), MAX_LINE_LEN / 3);
    }

    #[test]
    fn grep_honors_zero_max_without_returning_matches() {
        let (_tmp, svc) = setup();
        svc.write("notes/a.md", "needle one\nneedle two\n", false)
            .unwrap();
        svc.write("notes/b.md", "needle three\n", false).unwrap();

        let hits = grep(
            &svc,
            "needle",
            GrepOptions {
                dir: "notes".into(),
                max: Some(0),
                ..Default::default()
            },
        )
        .expect("max=0 must succeed with an empty hit list");
        assert!(hits.is_empty(), "expected 0 hits for max=0, got {hits:?}");

        let grep_entries: Vec<serde_json::Value> = svc
            .session
            .as_ref()
            .unwrap()
            .read_log()
            .unwrap()
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .filter(|entry: &serde_json::Value| entry["tool"] == "mem_grep")
            .collect();
        assert_eq!(grep_entries.len(), 1);
        assert_eq!(grep_entries[0]["ok"], true);
        assert_eq!(grep_entries[0]["path"], "notes");
        assert_eq!(grep_entries[0]["bytes"], 0);

        let one = grep(
            &svc,
            "needle",
            GrepOptions {
                dir: "notes".into(),
                max: Some(1),
                ..Default::default()
            },
        )
        .unwrap();
        assert_eq!(one.len(), 1);
    }

    #[test]
    fn grep_zero_max_still_validates_inputs() {
        let (_tmp, svc) = setup();
        svc.write("notes/a.md", "needle\n", false).unwrap();

        assert!(matches!(
            grep(
                &svc,
                "",
                GrepOptions {
                    max: Some(0),
                    ..Default::default()
                }
            ),
            Err(MemoryError::InvalidArgument(_))
        ));
        assert!(matches!(
            grep(
                &svc,
                "needle",
                GrepOptions {
                    dir: "notes/a.md".into(),
                    max: Some(0),
                    ..Default::default()
                }
            ),
            Err(MemoryError::InvalidArgument(_))
        ));
        assert!(matches!(
            grep(
                &svc,
                "[unclosed",
                GrepOptions {
                    max: Some(0),
                    ..Default::default()
                }
            ),
            Err(MemoryError::Regex(_))
        ));
        assert!(matches!(
            grep(
                &svc,
                "needle",
                GrepOptions {
                    r#type: Some("[unclosed".into()),
                    max: Some(0),
                    ..Default::default()
                }
            ),
            Err(MemoryError::Glob(_))
        ));
    }
}
