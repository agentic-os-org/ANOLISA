//! Two-stage Clean-Room compression for standard `git log` / `git show --stat` output.
//!
//! Stage 1 (strictly lossless, zero Stash) runs for small/medium logs
//! (`<= 10` commits, or `< 1,500` estimated tokens after Stage 1 cleanup)
//! and for callers without recovery or Stash (`LosslessOnly`). It preserves full
//! 40/64-character SHAs, decorations, `Merge:` parents, full author/email and
//! date strings, complete commit messages and trailers, and full file-change
//! sections while stripping ANSI SGR framing, redundant header labels, Git's
//! 4-space message indentation, and `--stat` column padding.
//!
//! Stage 2 (retrievable, single-key Stash) runs for large logs (`> 10`
//! commits and `>= 1,500` Stage 1 estimated tokens) when Stash and recovery
//! are available. It preserves full 40/64-character SHAs, single-author
//! hoisting, compact timestamps with preserved UTC offsets
//! (`YYYY-MM-DD HH:MM±HHMM` / `Z`, or `YYYY-MM-DD` for date-only inputs),
//! `Merge:` parents, full author/committer identities (`Name <email>`) and
//! `CommitDate` for `full` / `fuller` logs, complete subject paragraphs plus
//! unfolded key trailers (`Fixes:`, `Closes:`, `Revert`, `cherry picked from`,
//! review trailers, `BREAKING CHANGE:`, etc.), and all filenames in `--stat` /
//! `--numstat` / `--name-status` sections while storing the raw log in Stash.
//! A preview-before-stash gate requires at least 500 extra estimated tokens
//! saved over Stage 1, so marginal runs write zero Stash rows and fall back to
//! Stage 1 cleanly.

use std::fmt::Write as _;
use std::sync::LazyLock;

use regex::Regex;
use tokenless_ccr::{RecoveryMethod, StashStore, StashWrite, compute_key, recovery_instruction};
use tokenless_protocol::estimate_tokens;

use crate::Recoverability;
use crate::terminal_cleanup::clean_terminal;

mod parse;

use parse::{
    CommitEntry, FileSection, HeaderFormat, ParsedLog, StatRhs, StatSummary, detect_log,
    parse_cleaned_document,
};

/// Maximum commit count kept in Stage 1 (zero-Stash lossless) mode.
const LOSSLESS_MAX_COMMITS: usize = 10;

/// Minimum Stage 1 estimated token count required before considering Stage 2
/// body folding and Stash overhead.
const STAGE2_MIN_LOSSLESS_TOKENS: usize = 1_500;

/// Minimum extra estimated token savings Stage 2 must achieve over Stage 1
/// before paying Stash write and recovery-instruction overhead.
const MIN_RETRIEVABLE_SAVINGS_OVER_LOSSLESS: usize = 500;

// Colonless issue references need a target so ordinary prose like
// "Fixes a race condition" still folds. Share the same keyword list across
// local issues, full URLs and cross-repository owner/repo#number references.
static ISSUE_TRAILER: LazyLock<Result<Regex, regex::Error>> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i-u)^(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?|refs?)[ \t]+",
        r"(?:#|https?://|[a-z0-9-]+/[a-z0-9_.-]+#[0-9]+[.,;:!?)]?(?:[ \t]|$))",
    ))
});

/// Trailer prefixes retained verbatim during Stage 2 body folding.
/// Keep the fix, close, resolve and ref variants in sync with `ISSUE_TRAILER`.
const KEY_TRAILER_PREFIXES: &[&str] = &[
    "fixes:",
    "fix:",
    "fixed:",
    "closes:",
    "close:",
    "closed:",
    "resolves:",
    "resolve:",
    "resolved:",
    "refs:",
    "ref:",
    "supplements:",
    "breaking change:",
    "breaking-change:",
    "this reverts commit ",
    "(cherry picked from commit ",
    "cherry picked from commit ",
    "reverted-by:",
    "reviewed-by:",
    "acked-by:",
    "tested-by:",
    "reported-by:",
    "suggested-by:",
];

/// Stable operations performed inside the VCS log domain.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VcsLogOperation {
    /// ANSI SGR presentation sequences were removed.
    TerminalCleanup,
    /// `git log` framing, indentation, or multi-commit bodies were compacted.
    Reduction,
}

impl VcsLogOperation {
    /// Returns the stable internal operation identifier.
    #[must_use]
    pub fn id(self) -> &'static str {
        match self {
            Self::TerminalCleanup => "terminal-cleanup",
            Self::Reduction => "vcs-log-reduction",
        }
    }
}

/// Observability produced during one VCS log compression attempt.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct VcsLogMetrics {
    /// Failed Stash write operations while producing a retrievable candidate.
    pub stash_errors: usize,
}

/// Complete result of one `git log` compression attempt.
#[derive(Debug, PartialEq, Eq)]
pub struct VcsLogOutcome {
    /// Candidate selected inside the VCS log domain.
    pub output: String,
    /// Operations that shaped `output`, in execution order.
    pub operations: Vec<VcsLogOperation>,
    /// Recovery state of `output` relative to the input.
    pub recoverability: Recoverability,
    /// Stash writes produced during compression (empty in Stage 1).
    pub stash_writes: Vec<StashWrite>,
    /// Metrics associated with the attempt.
    pub metrics: VcsLogMetrics,
}

/// Compresses standard `git log` / `git show --stat` output in two stages.
#[derive(Debug, Clone, Copy, Default)]
pub struct VcsLogCompressor;

impl VcsLogCompressor {
    /// Detects standard `git log` output by validating the complete document
    /// grammar in a bounded pass up to 1 MiB.
    ///
    /// Returns `false` for inputs larger than 1 MiB, `--graph`, `--name-only`,
    /// `--raw`, `gpg:` signature blocks, `Notes:`, `git log -p` patches,
    /// malformed escapes, or trailing output from compound commands.
    #[must_use]
    pub fn detect(input: &str) -> bool {
        detect_log(input)
    }

    /// Compresses `input` using shell-based Stash recovery when `stash` is provided.
    #[must_use]
    pub fn compress(&self, input: &str, stash: Option<&dyn StashStore>) -> VcsLogOutcome {
        self.compress_with_recovery(input, stash, &RecoveryMethod::Shell)
    }

    /// Compresses `input` under the caller's actual recovery method.
    ///
    /// Logs with `<= 10` commits, logs under `1,500` Stage 1 estimated tokens,
    /// or any log when Stash/recovery is unavailable stay in strictly lossless
    /// Stage 1 with zero Stash writes. Larger logs with available recovery
    /// attempt Stage 2 summary compaction, previewing net savings (`>= 500`
    /// extra tokens) before writing Stash and staying in Stage 1 if the extra
    /// savings do not justify the recovery wrapper. If the Stash write fails,
    /// the compressor returns its Stage 1 candidate with
    /// `metrics.stash_errors = 1` so runtime entrypoints can surface the
    /// storage failure (`RuntimeError::StashWrite`) consistently with other
    /// Stash-backed domains.
    #[must_use]
    pub fn compress_with_recovery(
        &self,
        input: &str,
        stash: Option<&dyn StashStore>,
        recovery: &RecoveryMethod,
    ) -> VcsLogOutcome {
        if input.is_empty() || input.contains('\0') {
            return unchanged_outcome(input, 0);
        }

        let cleaned = clean_terminal(input);
        let ansi_stripped = cleaned != input;
        if cleaned.contains('\x1b') {
            return unchanged_outcome(input, 0);
        }

        let Some(parsed) = parse_cleaned_document(&cleaned) else {
            return unchanged_outcome(input, 0);
        };

        let trailing_newline = input.ends_with('\n');
        let stage1_rendered = render_stage1(&parsed, trailing_newline);
        let stage1_usable = stage1_rendered != input && stage1_rendered.len() < input.len();
        let stage1_ops = collect_operations(ansi_stripped, stage1_rendered != cleaned);

        let stage1_baseline: &str = if stage1_usable && !stage1_ops.is_empty() {
            &stage1_rendered
        } else {
            input
        };

        if parsed.commits.len() > LOSSLESS_MAX_COMMITS
            && estimate_tokens(stage1_baseline) >= STAGE2_MIN_LOSSLESS_TOKENS
            && let Some(store) = stash.filter(|_| recovery.is_available())
        {
            let preview_key = compute_key(input.as_bytes());
            let stage2_preview = render_stage2(&parsed, &preview_key, recovery, trailing_newline);
            if saves_retrievable_over_lossless(stage1_baseline, &stage2_preview) {
                match store.stash(input) {
                    Ok(write) => {
                        let output = if write.key == preview_key {
                            stage2_preview
                        } else {
                            render_stage2(&parsed, &write.key, recovery, trailing_newline)
                        };
                        let ops = collect_operations(ansi_stripped, output != cleaned);
                        if !ops.is_empty() && output.len() < input.len() {
                            return VcsLogOutcome {
                                output,
                                operations: ops,
                                recoverability: Recoverability::Retrievable,
                                stash_writes: vec![write],
                                metrics: VcsLogMetrics { stash_errors: 0 },
                            };
                        }
                        if write.created {
                            let _ = store.delete(&write.key, write.generation);
                        }
                    }
                    Err(_) => {
                        return stage1_or_unchanged(
                            input,
                            stage1_rendered,
                            stage1_usable,
                            stage1_ops,
                            1,
                        );
                    }
                }
            }
        }

        stage1_or_unchanged(input, stage1_rendered, stage1_usable, stage1_ops, 0)
    }
}

fn unchanged_outcome(input: &str, stash_errors: usize) -> VcsLogOutcome {
    VcsLogOutcome {
        output: input.to_string(),
        operations: Vec::new(),
        recoverability: Recoverability::Lossless,
        stash_writes: Vec::new(),
        metrics: VcsLogMetrics { stash_errors },
    }
}

fn stage1_or_unchanged(
    input: &str,
    stage1_rendered: String,
    stage1_usable: bool,
    stage1_ops: Vec<VcsLogOperation>,
    stash_errors: usize,
) -> VcsLogOutcome {
    if stage1_usable && !stage1_ops.is_empty() {
        VcsLogOutcome {
            output: stage1_rendered,
            operations: stage1_ops,
            recoverability: Recoverability::Lossless,
            stash_writes: Vec::new(),
            metrics: VcsLogMetrics { stash_errors },
        }
    } else {
        unchanged_outcome(input, stash_errors)
    }
}

fn collect_operations(ansi_stripped: bool, reduction_changed: bool) -> Vec<VcsLogOperation> {
    let mut ops = Vec::with_capacity(2);
    if ansi_stripped {
        ops.push(VcsLogOperation::TerminalCleanup);
    }
    if reduction_changed {
        ops.push(VcsLogOperation::Reduction);
    }
    ops
}

fn saves_retrievable_over_lossless(lossless: &str, retrievable: &str) -> bool {
    retrievable.len() < lossless.len()
        && retrievable.chars().count() < lossless.chars().count()
        && estimate_tokens(lossless).saturating_sub(estimate_tokens(retrievable))
            >= MIN_RETRIEVABLE_SAVINGS_OVER_LOSSLESS
}

fn render_stage1(parsed: &ParsedLog<'_>, trailing_newline: bool) -> String {
    let mut out = String::new();
    for (idx, commit) in parsed.commits.iter().enumerate() {
        if idx > 0 {
            out.push('\n');
        }
        render_stage1_header(&mut out, commit);
        for line in &commit.body_lines {
            out.push('\n');
            out.push_str(line);
        }
        if let Some(files) = &commit.files {
            out.push('\n');
            render_stage1_files(&mut out, files);
        }
        out.push('\n');
    }
    if !trailing_newline && out.ends_with('\n') {
        out.pop();
    }
    out
}

fn render_stage1_header(out: &mut String, commit: &CommitEntry<'_>) {
    out.push_str("commit ");
    out.push_str(commit.sha);
    if let Some(decorations) = commit.decorations {
        out.push_str(decorations);
    }
    if let Some(merge) = commit.merge {
        let _ = write!(out, " | Merge: {merge}");
    }
    match commit.format {
        HeaderFormat::Short => {
            let _ = write!(out, " | {}", commit.author);
        }
        HeaderFormat::Medium => {
            let _ = write!(out, " | {}", commit.author);
            if let Some(date) = commit.date {
                let _ = write!(out, " | {date}");
            }
        }
        HeaderFormat::Full => {
            let _ = write!(out, " | Author: {}", commit.author);
            if let Some(committer) = commit.commit {
                let _ = write!(out, " | Commit: {committer}");
            }
        }
        HeaderFormat::Fuller => {
            let _ = write!(out, " | Author: {}", commit.author);
            if let Some(author_date) = commit.date {
                let _ = write!(out, " ({author_date})");
            }
            if let Some(committer) = commit.commit {
                let _ = write!(out, " | Commit: {committer}");
            }
            if let Some(commit_date) = commit.commit_date {
                let _ = write!(out, " ({commit_date})");
            }
        }
    }
}

fn render_stage1_files(out: &mut String, files: &FileSection<'_>) {
    match files {
        FileSection::Stat {
            entries,
            summary,
            summary_modes,
        } => {
            for entry in entries {
                out.push('\n');
                out.push_str(entry.path);
                out.push_str(" | ");
                match entry.rhs {
                    StatRhs::Lines { count, bars } => {
                        out.push_str(count);
                        if let Some(bars) = bars {
                            out.push(' ');
                            out.push_str(bars);
                        }
                    }
                    StatRhs::Binary(bin) => out.push_str(bin),
                    StatRhs::Unmerged => out.push_str("Unmerged"),
                }
            }
            out.push('\n');
            out.push_str(summary.raw);
            for mode in summary_modes {
                out.push('\n');
                out.push_str(mode);
            }
        }
        FileSection::ShortStat(summary) => {
            out.push('\n');
            out.push_str(summary.raw);
        }
        FileSection::NumStat(entries) => {
            for entry in entries {
                let _ = write!(out, "\n{}\t{}\t{}", entry.added, entry.deleted, entry.path);
            }
        }
        FileSection::NameStatus(entries) => {
            for entry in entries {
                if let Some(target) = entry.target {
                    let _ = write!(out, "\n{}\t{}\t{target}", entry.code, entry.path);
                } else {
                    let _ = write!(out, "\n{}\t{}", entry.code, entry.path);
                }
            }
        }
    }
}

fn render_stage2(
    parsed: &ParsedLog<'_>,
    key: &str,
    recovery: &RecoveryMethod,
    trailing_newline: bool,
) -> String {
    let has_committer = parsed
        .commits
        .iter()
        .any(|c| c.commit.is_some() || c.commit_date.is_some());
    let author_labels: Vec<&str> = parsed
        .commits
        .iter()
        .map(|c| {
            if has_committer {
                c.author.trim()
            } else {
                extract_author_name(c.author)
            }
        })
        .collect();
    let hoisted_author = single_author_identity(&parsed.commits).map(|raw| {
        if has_committer {
            raw
        } else {
            extract_author_name(raw)
        }
    });
    let emails_folded = !has_committer
        && parsed
            .commits
            .iter()
            .zip(&author_labels)
            .any(|(c, label)| c.author.trim() != *label);

    let parsed_dates: Vec<Option<ParsedDate>> = parsed
        .commits
        .iter()
        .map(|c| c.date.and_then(parse_git_date))
        .collect();
    let parsed_commit_dates: Vec<Option<ParsedDate>> = parsed
        .commits
        .iter()
        .map(|c| c.commit_date.and_then(parse_git_date))
        .collect();

    let has_files = parsed.commits.iter().any(|c| c.files.is_some());
    let has_merges = parsed.commits.iter().any(|c| c.merge.is_some());
    let has_timestamps = parsed
        .commits
        .iter()
        .any(|c| c.date.is_some() || c.commit_date.is_some());
    let mut out = String::new();
    out.push_str(&recovery_instruction(key, recovery));
    let folded_parts = if emails_folded {
        "prose bodies, author emails, and boilerplate trailers (Signed-off-by/Assisted-by/Co-Authored-By)"
    } else {
        "prose bodies and boilerplate trailers (Signed-off-by/Assisted-by/Co-Authored-By)"
    };
    let merge_note = if has_merges { ", Merge parents" } else { "" };
    let identity_note = if has_committer {
        ", full author/committer identities"
    } else {
        ""
    };
    let time_note = if has_timestamps {
        ", timestamps (minute+offset)"
    } else {
        ""
    };
    let preserved_extra = if has_files { ", and file lists" } else { "" };
    let _ = write!(
        out,
        "\n[git log: {} commits; {folded_parts} folded; all commits, full SHAs{merge_note}{identity_note}{time_note}, subjects, Fixes/Closes/Resolves/Refs/Supplements/Revert/Cherry-pick/Review/BREAKING trailers{preserved_extra} preserved.]\n",
        parsed.commits.len()
    );
    if let Some(author) = hoisted_author {
        let _ = writeln!(out, "Author: {author}");
    }

    for (idx, commit) in parsed.commits.iter().enumerate() {
        let (subject, body_start) = commit_subject_and_body_start(&commit.body_lines);
        out.push_str(commit.sha);
        if let Some(decorations) = commit.decorations {
            out.push_str(decorations);
        }
        if let Some(date_str) = commit.date {
            out.push(' ');
            match &parsed_dates[idx] {
                Some(d) => d.write_to(&mut out),
                None => out.push_str(date_str),
            }
        }
        if hoisted_author.is_none() {
            out.push(' ');
            out.push_str(author_labels[idx]);
        }
        if let Some(subject) = subject {
            out.push_str(": ");
            out.push_str(&subject);
        }
        out.push('\n');

        if let Some(merge) = commit.merge {
            let _ = writeln!(out, "  Merge: {merge}");
        }
        if let Some(committer) = commit.commit {
            out.push_str("  Commit: ");
            out.push_str(committer.trim());
            if let Some(cdate_str) = commit.commit_date {
                out.push(' ');
                match &parsed_commit_dates[idx] {
                    Some(d) => d.write_to(&mut out),
                    None => out.push_str(cdate_str),
                }
            }
            out.push('\n');
        } else if let Some(cdate_str) = commit.commit_date {
            out.push_str("  CommitDate: ");
            match &parsed_commit_dates[idx] {
                Some(d) => d.write_to(&mut out),
                None => out.push_str(cdate_str),
            }
            out.push('\n');
        }
        for trailer in key_trailers(&commit.body_lines[body_start..]) {
            let _ = writeln!(out, "  {trailer}");
        }
        if let Some(files) = &commit.files {
            render_stage2_files(&mut out, files);
        }
    }

    if !trailing_newline && out.ends_with('\n') {
        out.pop();
    }
    out
}

fn render_stage2_files(out: &mut String, files: &FileSection<'_>) {
    match files {
        FileSection::Stat {
            entries,
            summary,
            summary_modes,
        } => {
            out.push_str("  [");
            write_compact_summary(out, summary);
            out.push(']');
            if !entries.is_empty() {
                out.push(' ');
                for (i, entry) in entries.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    out.push_str(entry.path);
                    match entry.rhs {
                        StatRhs::Lines { count, .. } => {
                            let _ = write!(out, " ({count})");
                        }
                        StatRhs::Binary(bin) => {
                            let _ = write!(out, " ({bin})");
                        }
                        StatRhs::Unmerged => out.push_str(" (Unmerged)"),
                    }
                }
            }
            out.push('\n');
            for mode in summary_modes {
                let _ = writeln!(out, "  {mode}");
            }
        }
        FileSection::ShortStat(summary) => {
            out.push_str("  [");
            write_compact_summary(out, summary);
            out.push_str("]\n");
        }
        FileSection::NumStat(entries) => {
            out.push_str("  files: ");
            for (i, entry) in entries.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                if entry.added == "-" && entry.deleted == "-" {
                    let _ = write!(out, "{} (Bin)", entry.path);
                } else {
                    let _ = write!(out, "{} (+{}/-{})", entry.path, entry.added, entry.deleted);
                }
            }
            out.push('\n');
        }
        FileSection::NameStatus(entries) => {
            out.push_str("  files: ");
            for (i, entry) in entries.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                if let Some(target) = entry.target {
                    let _ = write!(out, "{} {} -> {target}", entry.code, entry.path);
                } else {
                    let _ = write!(out, "{} {}", entry.code, entry.path);
                }
            }
            out.push('\n');
        }
    }
}

fn write_compact_summary(out: &mut String, summary: &StatSummary<'_>) {
    let unit = if summary.files == "1" {
        "file"
    } else {
        "files"
    };
    let _ = write!(out, "{} {unit}", summary.files);
    match (summary.insertions, summary.deletions) {
        (Some(ins), Some(del)) => {
            let _ = write!(out, ", +{ins}/-{del}");
        }
        (Some(ins), None) => {
            let _ = write!(out, ", +{ins}");
        }
        (None, Some(del)) => {
            let _ = write!(out, ", -{del}");
        }
        (None, None) => {}
    }
}

fn extract_author_name(author: &str) -> &str {
    if let Some((name, rest)) = author.rsplit_once(" <")
        && rest.ends_with('>')
        && !name.trim().is_empty()
    {
        return name.trim();
    }
    author.trim()
}

/// Returns the shared raw author identity only when every commit carries the
/// exact same trimmed `Author:` value (including email), preventing distinct
/// identities that share a display name from collapsing into one hoisted header.
fn single_author_identity<'a>(commits: &[CommitEntry<'a>]) -> Option<&'a str> {
    let first = commits.first()?.author.trim();
    if first.is_empty() {
        return None;
    }
    commits
        .iter()
        .all(|c| c.author.trim() == first)
        .then_some(first)
}

/// Unfolds the first non-empty paragraph as Git's `%s` subject and returns the
/// index immediately following that paragraph.
fn commit_subject_and_body_start(body_lines: &[&str]) -> (Option<String>, usize) {
    let Some(start) = body_lines.iter().position(|line| !line.trim().is_empty()) else {
        return (None, body_lines.len());
    };
    let mut subject = String::new();
    let mut idx = start;
    while idx < body_lines.len() {
        let trimmed = body_lines[idx].trim();
        if trimmed.is_empty() {
            break;
        }
        if !subject.is_empty() {
            subject.push(' ');
        }
        subject.push_str(trimmed);
        idx += 1;
    }
    (Some(subject), idx)
}

/// Git writes the selected parent of a merge revert on a second line at
/// the same indentation. Both lines use full object IDs or `--reference`.
fn is_merge_revert_parent(first: &str, next: &str) -> bool {
    let Some(merge) = first
        .strip_prefix("This reverts commit ")
        .and_then(|s| s.strip_suffix(", reversing"))
    else {
        return false;
    };
    let Some(parent) = next
        .strip_prefix("changes made to ")
        .and_then(|s| s.strip_suffix('.'))
    else {
        return false;
    };

    let is_hex = |s: &str| s.bytes().all(|b| b.is_ascii_hexdigit());
    let is_reference = |s: &str| {
        s.split_once(" (").is_some_and(|(oid, rest)| {
            (4..=64).contains(&oid.len())
                && is_hex(oid)
                && rest
                    .strip_suffix(')')
                    .and_then(|s| s.rsplit_once(", "))
                    .is_some_and(|(_, date)| date.len() == 10 && parse_git_date(date).is_some())
        })
    };
    (matches!(merge.len(), 40 | 64)
        && parent.len() == merge.len()
        && is_hex(merge)
        && is_hex(parent))
        || (is_reference(merge) && is_reference(parent))
}

/// Extracts recognized key trailers from post-subject body lines, unfolding
/// RFC-822 indented continuation lines into single-line records.
fn key_trailers(rest_lines: &[&str]) -> Vec<String> {
    let mut out = Vec::new();
    let mut idx = 0;
    while idx < rest_lines.len() {
        let raw = rest_lines[idx];
        let trimmed = raw.trim();
        if trimmed.is_empty() || !is_key_trailer(trimmed) {
            idx += 1;
            continue;
        }
        let base_indent = leading_ws_bytes(raw);
        let mut unfolded = trimmed.to_owned();
        idx += 1;
        while idx < rest_lines.len() {
            let next_raw = rest_lines[idx];
            let next_trimmed = next_raw.trim();
            let indent = leading_ws_bytes(next_raw);
            if !next_trimmed.is_empty()
                && (indent > base_indent
                    || (indent == base_indent && is_merge_revert_parent(&unfolded, next_trimmed)))
            {
                unfolded.push(' ');
                unfolded.push_str(next_trimmed);
                idx += 1;
            } else {
                break;
            }
        }
        out.push(unfolded);
    }
    out
}

fn leading_ws_bytes(line: &str) -> usize {
    line.bytes()
        .take_while(|b| matches!(b, b' ' | b'\t'))
        .count()
}

fn is_key_trailer(line: &str) -> bool {
    KEY_TRAILER_PREFIXES.iter().any(|prefix| {
        line.len() >= prefix.len()
            && line.is_char_boundary(prefix.len())
            && line[..prefix.len()].eq_ignore_ascii_case(prefix)
    }) || ISSUE_TRAILER.as_ref().is_ok_and(|re| re.is_match(line))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum TzOffset {
    UtcZ,
    Fixed { neg: bool, hours: u8, minutes: u8 },
}

impl TzOffset {
    fn write_to(self, out: &mut String) {
        match self {
            Self::UtcZ => out.push('Z'),
            Self::Fixed {
                neg,
                hours,
                minutes,
            } => {
                let sign = if neg { '-' } else { '+' };
                let _ = write!(out, "{sign}{hours:02}{minutes:02}");
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct ParsedDate {
    year: u16,
    month: u8,
    day: u8,
    time_hm: Option<(u8, u8)>,
    offset: Option<TzOffset>,
}

impl ParsedDate {
    fn write_to(self, out: &mut String) {
        let _ = write!(out, "{:04}-{:02}-{:02}", self.year, self.month, self.day);
        if let Some((hour, minute)) = self.time_hm {
            let _ = write!(out, " {hour:02}:{minute:02}");
            if let Some(offset) = self.offset {
                offset.write_to(out);
            }
        }
    }
}

fn parse_git_date(raw: &str) -> Option<ParsedDate> {
    let s = raw.trim();
    // ISO / ISO-strict / short: `2026-12-08`, `2026-12-08 14:51:40 +0800`,
    // `2026-12-08T14:51:40+08:00`, `2026-12-08T14:51:40Z`
    if s.len() >= 10 && s.as_bytes().get(4) == Some(&b'-') && s.as_bytes().get(7) == Some(&b'-') {
        let year: u16 = s.get(0..4)?.parse().ok()?;
        let month: u8 = s.get(5..7)?.parse().ok()?;
        let day: u8 = s.get(8..10)?.parse().ok()?;
        if !valid_ymd(year, month, day) {
            return None;
        }
        let rest = &s[10..];
        if rest.is_empty() {
            return Some(ParsedDate {
                year,
                month,
                day,
                time_hm: None,
                offset: None,
            });
        }
        let after_sep = rest.strip_prefix(' ').or_else(|| rest.strip_prefix('T'))?;
        let (hm, tz_tail) = parse_hms_prefix(after_sep)?;
        let offset = if tz_tail.is_empty() {
            None
        } else if let Some(tz_str) = tz_tail.strip_prefix(' ') {
            Some(parse_tz_offset(tz_str)?)
        } else {
            Some(parse_tz_offset(tz_tail)?)
        };
        return Some(ParsedDate {
            year,
            month,
            day,
            time_hm: Some(hm),
            offset,
        });
    }

    let tokens: Vec<&str> = s.split_ascii_whitespace().collect();
    if !(5..=6).contains(&tokens.len()) {
        return None;
    }

    // RFC2822 (`--date=rfc`): `Tue, 8 Dec 2026 14:51:40 +0800`
    if tokens[0].ends_with(',') {
        let day: u8 = tokens[1].parse().ok()?;
        let month = parse_month(tokens[2])?;
        let year: u16 = tokens[3].parse().ok()?;
        let (hm, tail) = parse_hms_prefix(tokens[4])?;
        if !tail.is_empty() || !valid_ymd(year, month, day) {
            return None;
        }
        let offset = if tokens.len() == 6 {
            Some(parse_tz_offset(tokens[5])?)
        } else {
            None
        };
        return Some(ParsedDate {
            year,
            month,
            day,
            time_hm: Some(hm),
            offset,
        });
    }

    // Git default / local: `Tue Dec 8 14:51:40 2026 [+0800]`
    let month = parse_month(tokens[1])?;
    let day: u8 = tokens[2].parse().ok()?;
    let (hm, tail) = parse_hms_prefix(tokens[3])?;
    let year: u16 = tokens[4].parse().ok()?;
    if !tail.is_empty() || !valid_ymd(year, month, day) {
        return None;
    }
    let offset = if tokens.len() == 6 {
        Some(parse_tz_offset(tokens[5])?)
    } else {
        None
    };
    Some(ParsedDate {
        year,
        month,
        day,
        time_hm: Some(hm),
        offset,
    })
}

fn parse_tz_offset(s: &str) -> Option<TzOffset> {
    if matches!(s, "Z" | "z") {
        return Some(TzOffset::UtcZ);
    }
    let bytes = s.as_bytes();
    let neg = match bytes.first() {
        Some(b'+') => false,
        Some(b'-') => true,
        _ => return None,
    };
    let (hh_str, mm_str) = match bytes.len() {
        5 => (s.get(1..3)?, s.get(3..5)?),
        6 if bytes[3] == b':' => (s.get(1..3)?, s.get(4..6)?),
        _ => return None,
    };
    let hours: u8 = hh_str.parse().ok()?;
    let minutes: u8 = mm_str.parse().ok()?;
    if hours <= 23 && minutes <= 59 {
        Some(TzOffset::Fixed {
            neg,
            hours,
            minutes,
        })
    } else {
        None
    }
}

fn parse_month(s: &str) -> Option<u8> {
    match s {
        "Jan" => Some(1),
        "Feb" => Some(2),
        "Mar" => Some(3),
        "Apr" => Some(4),
        "May" => Some(5),
        "Jun" => Some(6),
        "Jul" => Some(7),
        "Aug" => Some(8),
        "Sep" => Some(9),
        "Oct" => Some(10),
        "Nov" => Some(11),
        "Dec" => Some(12),
        _ => None,
    }
}

fn parse_hms_prefix(s: &str) -> Option<((u8, u8), &str)> {
    if s.len() < 8 || s.as_bytes().get(2) != Some(&b':') || s.as_bytes().get(5) != Some(&b':') {
        return None;
    }
    let hour: u8 = s.get(0..2)?.parse().ok()?;
    let minute: u8 = s.get(3..5)?.parse().ok()?;
    let second: u8 = s.get(6..8)?.parse().ok()?;
    if hour <= 23 && minute <= 59 && second <= 60 {
        Some(((hour, minute), &s[8..]))
    } else {
        None
    }
}

fn valid_ymd(year: u16, month: u8, day: u8) -> bool {
    (1970..=9999).contains(&year) && (1..=12).contains(&month) && (1..=31).contains(&day)
}
