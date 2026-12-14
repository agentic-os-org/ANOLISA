//! Strict single-pass parser for standard `git log` / `git show --stat` output.
//!
//! Supports `medium`, `full`, `fuller`, and `short` commit header formats plus
//! optional `--stat` (with optional `--summary`), `--shortstat`, `--numstat`,
//! and `--name-status` file-change sections. Any unrecognized header, non-SGR
//! escape sequence, `--graph` prefix, `--name-only` tail, `gpg:` signature,
//! `Notes:` block, `diff --git` patch, or trailing output from a compound
//! command returns `None` so both detection and compression fail open cleanly.

use std::borrow::Cow;

use crate::terminal_cleanup::clean_terminal;

/// Maximum input bytes validated by [`super::VcsLogCompressor::detect`].
///
/// Detection runs a complete pass over the strict grammar up to 1 MiB so
/// compound outputs (such as `git log -n 2 && cargo check`) never preempt
/// downstream domain detectors while keeping detection work strictly bounded.
pub(super) const MAX_DETECT_BYTES: usize = 1024 * 1024;

/// Commit header layout detected for one entry.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum HeaderFormat {
    Short,
    Medium,
    Full,
    Fuller,
}

/// One file entry inside a `--stat` section.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) struct StatEntry<'a> {
    pub(super) path: &'a str,
    pub(super) rhs: StatRhs<'a>,
}

/// Right-hand side of a `--stat` file line after `" | "`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) enum StatRhs<'a> {
    Lines {
        count: &'a str,
        bars: Option<&'a str>,
    },
    Binary(&'a str),
    Unmerged,
}

/// Parsed summary footer from `--stat` or `--shortstat`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) struct StatSummary<'a> {
    pub(super) raw: &'a str,
    pub(super) files: &'a str,
    pub(super) insertions: Option<&'a str>,
    pub(super) deletions: Option<&'a str>,
}

/// One entry inside a `--numstat` section.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) struct NumStatEntry<'a> {
    pub(super) added: &'a str,
    pub(super) deleted: &'a str,
    pub(super) path: &'a str,
}

/// One entry inside a `--name-status` section.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) struct NameStatusEntry<'a> {
    pub(super) code: &'a str,
    pub(super) path: &'a str,
    pub(super) target: Option<&'a str>,
}

/// Optional per-commit file-change section following the commit message body.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) enum FileSection<'a> {
    Stat {
        entries: Vec<StatEntry<'a>>,
        summary: StatSummary<'a>,
        summary_modes: Vec<&'a str>,
    },
    ShortStat(StatSummary<'a>),
    NumStat(Vec<NumStatEntry<'a>>),
    NameStatus(Vec<NameStatusEntry<'a>>),
}

/// One parsed commit record in a `git log` document.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) struct CommitEntry<'a> {
    pub(super) sha: &'a str,
    pub(super) decorations: Option<&'a str>,
    pub(super) merge: Option<&'a str>,
    pub(super) author: &'a str,
    pub(super) date: Option<&'a str>,
    pub(super) commit: Option<&'a str>,
    pub(super) commit_date: Option<&'a str>,
    pub(super) format: HeaderFormat,
    pub(super) body_lines: Vec<&'a str>,
    pub(super) files: Option<FileSection<'a>>,
}

/// Complete parsed `git log` document.
#[derive(Debug, PartialEq, Eq)]
pub(super) struct ParsedLog<'a> {
    pub(super) commits: Vec<CommitEntry<'a>>,
}

/// Returns `true` when `input` conforms completely to the supported `git log`
/// grammar within [`MAX_DETECT_BYTES`].
#[must_use]
pub(super) fn detect_log(input: &str) -> bool {
    if input.is_empty() || input.len() > MAX_DETECT_BYTES {
        return false;
    }
    // Fast-path reject before any full-document scan (NUL check, ANSI cleanup,
    // or line allocation): every valid `git log` document starts with a
    // `commit <hex>` header line.
    let first_raw = input.split('\n').next().unwrap_or("");
    let first_clean = if first_raw.contains('\x1b') {
        let stripped = clean_terminal(first_raw);
        if stripped.contains('\x1b') {
            return false;
        }
        Cow::Owned(stripped)
    } else {
        Cow::Borrowed(first_raw)
    };
    let first_line = first_clean.strip_suffix('\r').unwrap_or(&first_clean);
    if first_line.contains('\r') || parse_commit_line(first_line).is_none() {
        return false;
    }
    if input.contains('\0') {
        return false;
    }

    let cleaned = if input.contains('\x1b') {
        let stripped = clean_terminal(input);
        if stripped.contains('\x1b') {
            return false;
        }
        Cow::Owned(stripped)
    } else {
        Cow::Borrowed(input)
    };
    parse_cleaned_document(&cleaned).is_some()
}

/// Parses an ANSI-cleaned `git log` document. Returns `None` on any syntax
/// mismatch, unsupported format, bare `\r`, or trailing non-log line.
#[must_use]
pub(super) fn parse_cleaned_document(cleaned: &str) -> Option<ParsedLog<'_>> {
    if cleaned.is_empty() {
        return None;
    }
    let trimmed = cleaned.strip_suffix('\n').unwrap_or(cleaned);
    let first_raw = trimmed.split('\n').next()?;
    let first_line = first_raw.strip_suffix('\r').unwrap_or(first_raw);
    if first_line.contains('\r') || parse_commit_line(first_line).is_none() {
        return None;
    }
    if cleaned.contains('\0') || cleaned.contains('\x1b') {
        return None;
    }

    let mut lines = Vec::new();
    for raw in trimmed.split('\n') {
        let line = raw.strip_suffix('\r').unwrap_or(raw);
        if line.contains('\r') {
            return None;
        }
        lines.push(line);
    }

    let mut commits = Vec::new();
    let mut idx = 0;

    while idx < lines.len() {
        let (sha, decorations) = parse_commit_line(lines[idx])?;
        idx += 1;

        let mut merge: Option<&str> = None;
        let mut author: Option<&str> = None;
        let mut date: Option<&str> = None;
        let mut author_date: Option<&str> = None;
        let mut commit: Option<&str> = None;
        let mut commit_date: Option<&str> = None;

        while idx < lines.len() && !lines[idx].is_empty() {
            let line = lines[idx];
            if let Some(rest) = strip_header_value(line, "Merge:") {
                if merge.is_some() || !is_merge_parents(rest) {
                    return None;
                }
                merge = Some(rest);
            } else if let Some(rest) = strip_header_value(line, "Author:") {
                if author.is_some() {
                    return None;
                }
                author = Some(rest);
            } else if let Some(rest) = strip_header_value(line, "AuthorDate:") {
                if author_date.is_some() || date.is_some() {
                    return None;
                }
                author_date = Some(rest);
            } else if let Some(rest) = strip_header_value(line, "Date:") {
                if date.is_some() || author_date.is_some() {
                    return None;
                }
                date = Some(rest);
            } else if let Some(rest) = strip_header_value(line, "Commit:") {
                if commit.is_some() {
                    return None;
                }
                commit = Some(rest);
            } else {
                let rest = strip_header_value(line, "CommitDate:")?;
                if commit_date.is_some() {
                    return None;
                }
                commit_date = Some(rest);
            }
            idx += 1;
        }

        let author = author?;
        let (format, effective_date) = match (date, author_date, commit, commit_date) {
            (Some(d), None, None, None) => (HeaderFormat::Medium, Some(d)),
            (None, None, None, None) => (HeaderFormat::Short, None),
            (None, None, Some(_), None) => (HeaderFormat::Full, None),
            (None, Some(ad), Some(_), Some(_)) => (HeaderFormat::Fuller, Some(ad)),
            _ => return None,
        };

        let mut body_lines = Vec::new();
        let mut files: Option<FileSection<'_>> = None;

        if idx < lines.len() {
            // Consume the blank separator line between headers and body/next commit.
            if !lines[idx].is_empty() {
                return None;
            }
            idx += 1;

            if idx < lines.len() && lines[idx].starts_with("    ") {
                while idx < lines.len() {
                    let Some(body_line) = lines[idx].strip_prefix("    ") else {
                        break;
                    };
                    body_lines.push(body_line);
                    idx += 1;
                }
                if format == HeaderFormat::Short && body_lines.len() > 1 {
                    return None;
                }

                // After body: EOF, or a blank line followed by next commit / file section / EOF.
                if idx < lines.len() {
                    if !lines[idx].is_empty() {
                        return None;
                    }
                    idx += 1;
                    if idx < lines.len() && !is_commit_line_prefix(lines[idx]) {
                        let (section, next_idx) = parse_file_section(&lines, idx)?;
                        files = Some(section);
                        idx = next_idx;
                        if idx < lines.len() {
                            if !lines[idx].is_empty() {
                                return None;
                            }
                            idx += 1;
                        }
                    }
                }
            } else if idx < lines.len() && !is_commit_line_prefix(lines[idx]) {
                // Empty commit message directly followed by a file-change section.
                let (section, next_idx) = parse_file_section(&lines, idx)?;
                files = Some(section);
                idx = next_idx;
                if idx < lines.len() {
                    if !lines[idx].is_empty() {
                        return None;
                    }
                    idx += 1;
                }
            }
        }

        // Guard against a single 2-line prose fragment with no Date/Commit and no body.
        if format == HeaderFormat::Short && body_lines.is_empty() && files.is_none() {
            // Only allow empty-message short commits when part of a multi-commit log.
            if commits.is_empty() && idx >= lines.len() {
                return None;
            }
        }

        commits.push(CommitEntry {
            sha,
            decorations,
            merge,
            author,
            date: effective_date,
            commit,
            commit_date,
            format,
            body_lines,
            files,
        });

        // Allow at most one trailing empty line at EOF (e.g. `git log -c --name-status`).
        if idx < lines.len() && lines[idx].is_empty() {
            if idx + 1 == lines.len() {
                idx += 1;
            } else {
                return None;
            }
        }
    }

    if commits.is_empty() {
        return None;
    }

    Some(ParsedLog { commits })
}

fn is_commit_line_prefix(line: &str) -> bool {
    parse_commit_line(line).is_some()
}

fn parse_commit_line(line: &str) -> Option<(&str, Option<&str>)> {
    let rest = line.strip_prefix("commit ")?;
    let hex_len = rest.bytes().take_while(|b| is_lower_hex(*b)).count();
    if !(7..=64).contains(&hex_len) {
        return None;
    }
    let sha = &rest[..hex_len];
    let tail = &rest[hex_len..];
    if tail.is_empty() {
        return Some((sha, None));
    }
    // Decorations such as ` (HEAD -> main, tag: v1.0)` or `-m` ` (from <parent>)`.
    if tail.starts_with(" (") && tail.ends_with(')') && tail.len() > 3 {
        return Some((sha, Some(tail)));
    }
    None
}

fn is_lower_hex(byte: u8) -> bool {
    byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)
}

fn strip_header_value<'a>(line: &'a str, key: &str) -> Option<&'a str> {
    let rest = line.strip_prefix(key)?;
    if !rest.starts_with(' ') {
        return None;
    }
    let trimmed = rest.trim_start_matches(' ');
    if trimmed.is_empty() {
        return None;
    }
    Some(trimmed)
}

fn is_merge_parents(value: &str) -> bool {
    let mut count = 0usize;
    for part in value.split_ascii_whitespace() {
        if !(7..=64).contains(&part.len()) || !part.bytes().all(is_lower_hex) {
            return false;
        }
        count += 1;
    }
    count >= 2
}

fn parse_file_section<'a>(lines: &[&'a str], start: usize) -> Option<(FileSection<'a>, usize)> {
    let first = *lines.get(start)?;
    if first.starts_with(' ') {
        if let Some(summary) = parse_stat_summary(first) {
            let (summary_modes, next_idx) = parse_summary_modes(lines, start + 1);
            if summary_modes.is_empty() {
                return Some((FileSection::ShortStat(summary), next_idx));
            }
            return Some((
                FileSection::Stat {
                    entries: Vec::new(),
                    summary,
                    summary_modes,
                },
                next_idx,
            ));
        }
        if parse_stat_entry(first).is_some() {
            return parse_stat_section(lines, start);
        }
        return None;
    }
    if parse_numstat_entry(first).is_some() {
        let mut entries = Vec::new();
        let mut idx = start;
        while idx < lines.len() && !lines[idx].is_empty() {
            entries.push(parse_numstat_entry(lines[idx])?);
            idx += 1;
        }
        return Some((FileSection::NumStat(entries), idx));
    }
    if parse_name_status_entry(first).is_some() {
        let mut entries = Vec::new();
        let mut idx = start;
        while idx < lines.len() && !lines[idx].is_empty() {
            entries.push(parse_name_status_entry(lines[idx])?);
            idx += 1;
        }
        return Some((FileSection::NameStatus(entries), idx));
    }
    None
}

fn parse_stat_section<'a>(lines: &[&'a str], start: usize) -> Option<(FileSection<'a>, usize)> {
    let mut entries = Vec::new();
    let mut idx = start;
    while idx < lines.len() && !lines[idx].is_empty() {
        let line = lines[idx];
        if let Some(summary) = parse_stat_summary(line) {
            let (summary_modes, next_idx) = parse_summary_modes(lines, idx + 1);
            return Some((
                FileSection::Stat {
                    entries,
                    summary,
                    summary_modes,
                },
                next_idx,
            ));
        }
        entries.push(parse_stat_entry(line)?);
        idx += 1;
    }
    // Truncated `--stat` without closing `N file(s) changed...` summary line fails open.
    None
}

fn parse_summary_modes<'a>(lines: &[&'a str], start: usize) -> (Vec<&'a str>, usize) {
    let mut modes = Vec::new();
    let mut idx = start;
    while idx < lines.len() && !lines[idx].is_empty() {
        let Some(trimmed) = lines[idx].strip_prefix(' ') else {
            break;
        };
        if is_summary_mode_line(trimmed) {
            modes.push(trimmed);
            idx += 1;
        } else {
            break;
        }
    }
    (modes, idx)
}

fn is_summary_mode_line(line: &str) -> bool {
    line.starts_with("create mode ")
        || line.starts_with("delete mode ")
        || line.starts_with("mode change ")
        || line.starts_with("rename ")
        || line.starts_with("copy ")
        || line.starts_with("rewrite ")
}

fn parse_stat_entry(line: &str) -> Option<StatEntry<'_>> {
    let rest = line.strip_prefix(' ')?;
    let (left, right) = rest.rsplit_once(" | ")?;
    let path = left.trim_end_matches(' ');
    if path.is_empty() {
        return None;
    }
    let rhs_trimmed = right.trim_start_matches(' ');
    let rhs = parse_stat_rhs(rhs_trimmed)?;
    Some(StatEntry { path, rhs })
}

fn parse_stat_rhs(rhs: &str) -> Option<StatRhs<'_>> {
    if rhs == "Unmerged" {
        return Some(StatRhs::Unmerged);
    }
    if let Some(bin_rest) = rhs.strip_prefix("Bin ") {
        let (before, after_bytes) = bin_rest.split_once(" -> ")?;
        let after = after_bytes.strip_suffix(" bytes")?;
        if is_ascii_digits(before) && is_ascii_digits(after) {
            return Some(StatRhs::Binary(rhs));
        }
        return None;
    }
    if let Some((count, bars)) = rhs.split_once(' ') {
        if is_ascii_digits(count)
            && !bars.is_empty()
            && bars.bytes().all(|b| b == b'+' || b == b'-')
        {
            return Some(StatRhs::Lines {
                count,
                bars: Some(bars),
            });
        }
        return None;
    }
    if is_ascii_digits(rhs) {
        return Some(StatRhs::Lines {
            count: rhs,
            bars: None,
        });
    }
    None
}

fn parse_stat_summary(line: &str) -> Option<StatSummary<'_>> {
    let trimmed = line.strip_prefix(' ')?;
    let mut parts = trimmed.split(", ");
    let first = parts.next()?;
    let files = first
        .strip_suffix(" files changed")
        .or_else(|| first.strip_suffix(" file changed"))?;
    if !is_ascii_digits(files) {
        return None;
    }

    let mut insertions = None;
    let mut deletions = None;
    for part in parts {
        if let Some(n) = part
            .strip_suffix(" insertions(+)")
            .or_else(|| part.strip_suffix(" insertion(+)"))
        {
            if insertions.is_some() || !is_ascii_digits(n) {
                return None;
            }
            insertions = Some(n);
        } else {
            let n = part
                .strip_suffix(" deletions(-)")
                .or_else(|| part.strip_suffix(" deletion(-)"))?;
            if deletions.is_some() || !is_ascii_digits(n) {
                return None;
            }
            deletions = Some(n);
        }
    }

    Some(StatSummary {
        raw: trimmed,
        files,
        insertions,
        deletions,
    })
}

fn parse_numstat_entry(line: &str) -> Option<NumStatEntry<'_>> {
    let mut parts = line.split('\t');
    let added = parts.next()?;
    let deleted = parts.next()?;
    let path = parts.next()?;
    if parts.next().is_some() || path.is_empty() {
        return None;
    }
    let valid_counts =
        (added == "-" && deleted == "-") || (is_ascii_digits(added) && is_ascii_digits(deleted));
    if !valid_counts {
        return None;
    }
    Some(NumStatEntry {
        added,
        deleted,
        path,
    })
}

fn parse_name_status_entry(line: &str) -> Option<NameStatusEntry<'_>> {
    let mut parts = line.split('\t');
    let code = parts.next()?;
    let path = parts.next()?;
    let target = parts.next();
    if parts.next().is_some() || path.is_empty() {
        return None;
    }
    let bytes = code.as_bytes();
    let first = *bytes.first()?;
    if matches!(first, b'R' | b'C') {
        if bytes.len() > 4 || !bytes[1..].iter().all(u8::is_ascii_digit) {
            return None;
        }
        let dest = target?;
        if dest.is_empty() {
            return None;
        }
        return Some(NameStatusEntry {
            code,
            path,
            target: Some(dest),
        });
    }
    if bytes.len() == 1
        && matches!(first, b'A' | b'D' | b'M' | b'T' | b'U' | b'X' | b'B')
        && target.is_none()
    {
        return Some(NameStatusEntry {
            code,
            path,
            target: None,
        });
    }
    None
}

fn is_ascii_digits(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())
}
