//! Lossless Stage 1 compression for standard English `git status` output.
//!
//! Strips ANSI SGR framing, Git CLI usage advice lines, and redundant trailing
//! reminders while preserving branch, upstream, rebase/merge/cherry-pick/revert/
//! bisect, stash, submodule, and conflict states verbatim. Groups three or more
//! plain paths sharing a directory and status code using shell brace syntax
//! only when doing so strictly reduces bytes. Any unrecognized or mixed line
//! fails open unchanged with zero Stash writes.

use std::borrow::Cow;
use std::collections::HashMap;

use tokenless_ccr::StashWrite;

use crate::Recoverability;
use crate::terminal_cleanup::clean_terminal;

/// Maximum input bytes validated by [`VcsStatusCompressor::detect`].
///
/// Detection runs a single streaming pass over the complete English
/// `git status` grammar up to this ceiling (1 MiB, roughly 15,000+ dirty
/// paths) and returns `false` for larger inputs. This keeps detection work
/// strictly bounded while guaranteeing that `detect` never claims a compound
/// document (`git status && ...`) that `compress` would reject.
const MAX_DETECT_BYTES: usize = 1024 * 1024;

const UNTRACKED_CACHED_LINE: &str =
    "but the results were cached, and subsequent runs may be faster.";

const STATUS_HELP_LINE: &str = "See 'git help status' for information on how to improve this.";

/// Minimum entries sharing `(status_code, parent_dir)` before brace grouping.
const MIN_PREFIX_GROUP_ENTRIES: usize = 3;

/// Stable operations performed inside the VCS status domain.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VcsStatusOperation {
    /// ANSI SGR presentation sequences were removed.
    TerminalCleanup,
    /// Redundant `git status` framing and advice were compacted losslessly.
    Reduction,
}

impl VcsStatusOperation {
    /// Returns the stable internal operation identifier.
    #[must_use]
    pub fn id(self) -> &'static str {
        match self {
            Self::TerminalCleanup => "terminal-cleanup",
            Self::Reduction => "vcs-status-reduction",
        }
    }
}

/// Complete result of one `git status` compression attempt.
#[derive(Debug, PartialEq, Eq)]
pub struct VcsStatusOutcome {
    /// Candidate selected inside the VCS status domain.
    pub output: String,
    /// Operations that shaped `output`, in execution order.
    pub operations: Vec<VcsStatusOperation>,
    /// Recovery state of `output` relative to the input.
    pub recoverability: Recoverability,
    /// Stash writes produced during compression (always empty in Stage 1).
    pub stash_writes: Vec<StashWrite>,
}

/// Compresses standard English `git status` output losslessly.
#[derive(Debug, Clone, Copy, Default)]
pub struct VcsStatusCompressor;

impl VcsStatusCompressor {
    /// Detects standard English `git status` output by validating the complete
    /// document grammar in a single bounded streaming pass up to 1 MiB
    /// (`MAX_DETECT_BYTES`).
    ///
    /// Inputs larger than 1 MiB return `false` immediately so detection stays
    /// strictly bounded and partial prefix/tail matches never preempt
    /// downstream domain detectors on compound outputs (such as
    /// `git status && cargo check`).
    #[must_use]
    pub fn detect(input: &str) -> bool {
        if input.is_empty() || input.len() > MAX_DETECT_BYTES {
            return false;
        }
        let trimmed = input.strip_suffix('\n').unwrap_or(input);
        let mut lines = trimmed.split('\n');
        let Some(raw_first) = lines.next() else {
            return false;
        };
        let Some(first) = clean_detect_line(raw_first) else {
            return false;
        };
        let Some(mut state) = GrammarState::start(&first, None) else {
            return false;
        };
        for raw in lines {
            let Some(line) = clean_detect_line(raw) else {
                return false;
            };
            if !state.step(&line, None) {
                return false;
            }
        }
        state.finish()
    }

    /// Compresses `input` when it parses as a complete English `git status`
    /// document and the compacted form is strictly smaller in bytes.
    ///
    /// Fails open unchanged on `--short`/`--porcelain`, non-English locales,
    /// malformed escape sequences, `git status -v` diffs, literal brace-group
    /// filenames (`dir/{a,b}`), paths with leading/trailing whitespace,
    /// untracked/ignored paths colliding with compact section headers or
    /// footers, or trailing non-status lines. Handles LF, CRLF, and
    /// host-trimmed inputs lacking a trailing `\n`.
    #[must_use]
    pub fn compress(&self, input: &str) -> VcsStatusOutcome {
        if input.is_empty() || input.contains('\0') {
            return unchanged_outcome(input);
        }

        let cleaned = clean_terminal(input);
        let ansi_stripped = cleaned != input;
        // Reject non-SGR or malformed escape sequences left behind by `clean_terminal`.
        if cleaned.contains('\x1b') {
            return unchanged_outcome(input);
        }

        let Some(doc) = parse_document(&cleaned) else {
            return unchanged_outcome(input);
        };
        if has_ambiguous_path(&doc) {
            return unchanged_outcome(input);
        }

        let rendered = render_document(&doc, input.ends_with('\n'));
        if rendered == input || rendered.len() >= input.len() {
            return unchanged_outcome(input);
        }

        let reduction_changed = rendered != cleaned;
        let mut operations = Vec::with_capacity(2);
        if ansi_stripped {
            operations.push(VcsStatusOperation::TerminalCleanup);
        }
        if reduction_changed {
            operations.push(VcsStatusOperation::Reduction);
        }
        if operations.is_empty() {
            return unchanged_outcome(input);
        }

        VcsStatusOutcome {
            output: rendered,
            operations,
            recoverability: Recoverability::Lossless,
            stash_writes: Vec::new(),
        }
    }
}

fn unchanged_outcome(input: &str) -> VcsStatusOutcome {
    VcsStatusOutcome {
        output: input.to_owned(),
        operations: Vec::new(),
        recoverability: Recoverability::Lossless,
        stash_writes: Vec::new(),
    }
}

fn clean_detect_line(raw: &str) -> Option<Cow<'_, str>> {
    if raw.contains('\0') {
        return None;
    }
    let stripped = if raw.contains('\x1b') {
        let cleaned = clean_terminal(raw);
        if cleaned.contains('\x1b') {
            return None;
        }
        Cow::Owned(cleaned)
    } else {
        Cow::Borrowed(raw)
    };
    let line = match stripped {
        Cow::Borrowed(s) => Cow::Borrowed(s.strip_suffix('\r').unwrap_or(s)),
        Cow::Owned(mut s) => {
            if s.ends_with('\r') {
                s.pop();
            }
            Cow::Owned(s)
        }
    };
    if line.contains('\r') {
        return None;
    }
    Some(line)
}

fn strip_single_cr(raw: &str) -> Option<&str> {
    let line = raw.strip_suffix('\r').unwrap_or(raw);
    (!line.contains('\r')).then_some(line)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum SectionKind {
    Staged,
    Unmerged,
    Unstaged,
    Untracked,
    Ignored,
}

impl SectionKind {
    fn from_header(line: &str) -> Option<Self> {
        match line {
            "Changes to be committed:" => Some(Self::Staged),
            "Unmerged paths:" => Some(Self::Unmerged),
            "Changes not staged for commit:" => Some(Self::Unstaged),
            "Untracked files:" => Some(Self::Untracked),
            "Ignored files:" => Some(Self::Ignored),
            _ => None,
        }
    }

    fn compact_header(self) -> &'static str {
        match self {
            Self::Staged => "Staged:",
            Self::Unmerged => "Unmerged:",
            Self::Unstaged => "Unstaged:",
            Self::Untracked => "Untracked:",
            Self::Ignored => "Ignored:",
        }
    }

    fn bit(self) -> u8 {
        match self {
            Self::Staged => 1 << 0,
            Self::Unmerged => 1 << 1,
            Self::Unstaged => 1 << 2,
            Self::Untracked => 1 << 3,
            Self::Ignored => 1 << 4,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
enum ShortCode {
    Modified,
    Added,
    Deleted,
    Renamed,
    Copied,
    Typechange,
}

impl ShortCode {
    fn as_char(self) -> char {
        match self {
            Self::Modified => 'M',
            Self::Added => 'A',
            Self::Deleted => 'D',
            Self::Renamed => 'R',
            Self::Copied => 'C',
            Self::Typechange => 'T',
        }
    }

    fn groupable(self) -> bool {
        !matches!(self, Self::Renamed | Self::Copied)
    }
}

enum SectionEntry<'a> {
    Coded { code: ShortCode, path: &'a str },
    Unmerged { label: &'a str, path: &'a str },
    Path(&'a str),
}

struct Section<'a> {
    kind: SectionKind,
    entries: Vec<SectionEntry<'a>>,
}

struct StatusDocument<'a> {
    preamble: Vec<&'a str>,
    sections: Vec<Section<'a>>,
    footers: Vec<&'a str>,
}

/// Single-pass streaming grammar state machine shared by `detect` (zero-alloc
/// validation) and `compress` (AST construction), keeping both in exact lockstep.
struct GrammarState {
    seen_sections: u8,
    has_continuation: bool,
    expect_diverged_counts: bool,
    expect_untracked_cached: bool,
    allow_rebase_todo: bool,
    in_footer: bool,
    in_advice: bool,
    active_section: Option<(SectionKind, bool)>,
}

impl GrammarState {
    fn start<'a>(first: &'a str, doc: Option<&mut StatusDocument<'a>>) -> Option<Self> {
        if !is_opening_line(first) {
            return None;
        }
        if let Some(doc) = doc {
            doc.preamble.push(first);
        }
        Some(Self {
            seen_sections: 0,
            has_continuation: false,
            expect_diverged_counts: false,
            expect_untracked_cached: false,
            allow_rebase_todo: false,
            in_footer: false,
            in_advice: false,
            active_section: None,
        })
    }

    fn step<'a>(&mut self, line: &'a str, mut doc: Option<&mut StatusDocument<'a>>) -> bool {
        if self.in_advice {
            // Wrapped multi-line Git advice stays indented with two leading
            // spaces until its closing `)`.
            if !line.starts_with("  ") || line.trim().is_empty() {
                return false;
            }
            if line.ends_with(')') {
                self.in_advice = false;
            }
            return true;
        }

        if let Some((kind, has_entries)) = self.active_section {
            if !has_entries && starts_advice_line(line) {
                self.in_advice = !line.ends_with(')');
                return true;
            }
            if let Some(body) = line.strip_prefix('\t') {
                let Some(entry) = parse_section_entry(kind, body) else {
                    return false;
                };
                if let Some(doc) = doc.as_mut()
                    && let Some(section) = doc.sections.last_mut()
                {
                    section.entries.push(entry);
                }
                self.active_section = Some((kind, true));
                return true;
            }
            if !has_entries {
                return false;
            }
            self.active_section = None;
            if line.is_empty() {
                return true;
            }
            // A non-empty, non-tab line after a populated section closes that
            // section and falls through to outer document grammar.
        }

        if line.is_empty() {
            if self.expect_diverged_counts || self.expect_untracked_cached {
                return false;
            }
            self.allow_rebase_todo = false;
            return true;
        }

        if self.expect_diverged_counts {
            if !is_diverged_counts_line(line) {
                return false;
            }
            if let Some(doc) = doc {
                doc.preamble.push(line);
            }
            self.expect_diverged_counts = false;
            self.has_continuation = true;
            return true;
        }

        if self.expect_untracked_cached {
            if line != UNTRACKED_CACHED_LINE {
                return false;
            }
            if let Some(doc) = doc {
                doc.footers.push(line);
            }
            self.expect_untracked_cached = false;
            self.has_continuation = true;
            return true;
        }

        if !self.in_footer
            && let Some(kind) = SectionKind::from_header(line)
        {
            if self.seen_sections & kind.bit() != 0 {
                return false;
            }
            self.seen_sections |= kind.bit();
            self.has_continuation = true;
            self.allow_rebase_todo = false;
            self.active_section = Some((kind, false));
            if let Some(doc) = doc {
                doc.sections.push(Section {
                    kind,
                    entries: Vec::new(),
                });
            }
            return true;
        }

        if self.seen_sections == 0 && !self.in_footer {
            if starts_advice_line(line) {
                self.allow_rebase_todo = false;
                self.in_advice = !line.ends_with(')');
                return true;
            }
            if self.allow_rebase_todo && is_rebase_todo_line(line) {
                if let Some(doc) = doc {
                    doc.preamble.push(line);
                }
                self.has_continuation = true;
                return true;
            }
            if is_diverged_header_line(line) {
                if let Some(doc) = doc {
                    doc.preamble.push(line);
                }
                self.expect_diverged_counts = true;
                self.has_continuation = true;
                self.allow_rebase_todo = false;
                return true;
            }
            if is_rebase_todo_header(line) {
                if let Some(doc) = doc {
                    doc.preamble.push(line);
                }
                self.has_continuation = true;
                self.allow_rebase_todo = true;
                return true;
            }
            if is_semantic_preamble_line(line) {
                if let Some(doc) = doc {
                    doc.preamble.push(line);
                }
                self.has_continuation = true;
                self.allow_rebase_todo = false;
                return true;
            }
        }

        if is_redundant_footer(line, self.seen_sections) {
            self.has_continuation = true;
            self.in_footer = true;
            return true;
        }

        if is_untracked_cached_timing_line(line) {
            if let Some(doc) = doc {
                doc.footers.push(line);
            }
            self.expect_untracked_cached = true;
            self.has_continuation = true;
            self.in_footer = true;
            return true;
        }

        if is_semantic_footer_line(line, self.seen_sections) {
            if let Some(doc) = doc {
                doc.footers.push(line);
            }
            self.has_continuation = true;
            self.in_footer = true;
            return true;
        }

        false
    }

    fn finish(self) -> bool {
        !self.in_advice
            && !self.expect_diverged_counts
            && !self.expect_untracked_cached
            && self.has_continuation
            && !matches!(self.active_section, Some((_, false)))
    }
}

fn parse_document(cleaned: &str) -> Option<StatusDocument<'_>> {
    let trimmed = cleaned.strip_suffix('\n').unwrap_or(cleaned);
    let mut lines = trimmed.split('\n');
    let raw_first = lines.next()?;
    let first = strip_single_cr(raw_first)?;
    let mut doc = StatusDocument {
        preamble: Vec::new(),
        sections: Vec::new(),
        footers: Vec::new(),
    };
    let mut state = GrammarState::start(first, Some(&mut doc))?;
    for raw in lines {
        let line = strip_single_cr(raw)?;
        if !state.step(line, Some(&mut doc)) {
            return None;
        }
    }
    state.finish().then_some(doc)
}

fn parse_section_entry<'a>(kind: SectionKind, body: &'a str) -> Option<SectionEntry<'a>> {
    match kind {
        SectionKind::Staged | SectionKind::Unstaged => parse_coded_entry(body),
        SectionKind::Unmerged => parse_unmerged_entry(body),
        SectionKind::Untracked | SectionKind::Ignored => {
            if body.is_empty() || body.trim().is_empty() || body.chars().any(char::is_control) {
                return None;
            }
            Some(SectionEntry::Path(body))
        }
    }
}

/// Strips a fixed-width padded English `wt-status.c` label prefix without
/// trimming leading spaces that belong to the filename itself.
fn strip_fixed_label<'a>(body: &'a str, padded_prefix: &str) -> Option<&'a str> {
    let path = body.strip_prefix(padded_prefix)?;
    if path.is_empty() || path.chars().any(char::is_control) {
        return None;
    }
    Some(path)
}

fn parse_coded_entry(body: &str) -> Option<SectionEntry<'_>> {
    // Git `wt-status.c` pads every staged/unstaged label to 12 columns.
    // Both sections can emit all six labels (e.g. `git add -N` produces
    // unstaged `new file:` and `renamed:` entries).
    const CODED_LABELS: &[(&str, ShortCode)] = &[
        ("modified:   ", ShortCode::Modified),
        ("new file:   ", ShortCode::Added),
        ("deleted:    ", ShortCode::Deleted),
        ("renamed:    ", ShortCode::Renamed),
        ("copied:     ", ShortCode::Copied),
        ("typechange: ", ShortCode::Typechange),
    ];

    for &(padded_prefix, code) in CODED_LABELS {
        if let Some(path) = strip_fixed_label(body, padded_prefix) {
            if matches!(code, ShortCode::Renamed | ShortCode::Copied) {
                let (from, to) = path.split_once(" -> ")?;
                if from.is_empty() || to.is_empty() {
                    return None;
                }
            }
            return Some(SectionEntry::Coded { code, path });
        }
    }
    None
}

fn parse_unmerged_entry(body: &str) -> Option<SectionEntry<'_>> {
    // Git `wt-status.c` pads every unmerged conflict label to 17 columns.
    const UNMERGED_LABELS: &[(&str, &str)] = &[
        ("both modified:   ", "both modified:"),
        ("both added:      ", "both added:"),
        ("both deleted:    ", "both deleted:"),
        ("deleted by us:   ", "deleted by us:"),
        ("deleted by them: ", "deleted by them:"),
        ("added by us:     ", "added by us:"),
        ("added by them:   ", "added by them:"),
    ];

    for &(padded_prefix, label) in UNMERGED_LABELS {
        if let Some(path) = strip_fixed_label(body, padded_prefix) {
            return Some(SectionEntry::Unmerged { label, path });
        }
    }
    None
}

/// Returns `true` when any entry cannot be represented unambiguously in compact
/// form:
/// - a groupable entry carries literal `{...,...}` (including unclosed `{...,...`)
///   that visually collides with generated shell brace groups,
/// - any path has leading or trailing whitespace that loses Git's fixed-column
///   or `\t` delimiter once headers are compacted, or
/// - an untracked/ignored plain path matches a compact section header or
///   footer line that would terminate the section visually once `\t` and blank
///   lines are removed.
fn has_ambiguous_path(doc: &StatusDocument<'_>) -> bool {
    doc.sections.iter().any(|section| {
        section.entries.iter().any(|entry| match *entry {
            SectionEntry::Coded { code, path } => {
                has_edge_whitespace_for_coded(code, path)
                    || (code.groupable() && has_brace_group_syntax(path))
            }
            SectionEntry::Unmerged { path, .. } => has_edge_whitespace(path),
            SectionEntry::Path(path) => {
                has_edge_whitespace(path)
                    || has_brace_group_syntax(path)
                    || collides_with_compact_framing(path)
            }
        })
    })
}

fn collides_with_compact_framing(path: &str) -> bool {
    matches!(
        path,
        "Staged:" | "Unmerged:" | "Unstaged:" | "Untracked:" | "Ignored:" | UNTRACKED_CACHED_LINE
    ) || is_always_valid_footer_line(path)
        || is_clean_tree_footer_line(path)
        || is_untracked_cached_timing_line(path)
}

fn has_edge_whitespace(path: &str) -> bool {
    path.starts_with(char::is_whitespace) || path.ends_with(char::is_whitespace)
}

fn has_edge_whitespace_for_coded(code: ShortCode, path: &str) -> bool {
    if matches!(code, ShortCode::Renamed | ShortCode::Copied) {
        path.split_once(" -> ")
            .is_none_or(|(from, to)| has_edge_whitespace(from) || has_edge_whitespace(to))
    } else {
        has_edge_whitespace(path)
    }
}

/// Returns `true` when `path` contains a literal `{...,...}` or unclosed
/// `{...,...` span that visually resembles a generated shell brace group.
fn has_brace_group_syntax(path: &str) -> bool {
    let mut depth = 0usize;
    let mut comma_at_depth = false;
    for ch in path.chars() {
        match ch {
            '{' => depth += 1,
            ',' if depth > 0 => comma_at_depth = true,
            '}' if depth > 0 => {
                if comma_at_depth {
                    return true;
                }
                depth -= 1;
            }
            _ => {}
        }
    }
    depth > 0 && comma_at_depth
}

fn is_opening_line(line: &str) -> bool {
    if line == "Not currently on any branch." {
        return true;
    }
    for prefix in [
        "On branch ",
        "HEAD detached at ",
        "HEAD detached from ",
        "interactive rebase in progress; onto ",
        "rebase in progress; onto ",
    ] {
        if let Some(rest) = line.strip_prefix(prefix) {
            return !rest.is_empty() && !rest.bytes().any(|b| b.is_ascii_whitespace());
        }
    }
    false
}

/// Returns `true` when `line` opens a parenthesized Git CLI advice block.
///
/// Matches an explicit English subset from Git `wt-status.c` / `remote.c`; any
/// unrecognized advice line causes the whole document to fail open unchanged.
fn starts_advice_line(line: &str) -> bool {
    const ADVICE_PREFIXES: &[&str] = &[
        "  (use ",
        "  (fix conflicts",
        "  (all conflicts",
        "  (commit or discard",
        "  (or \"git",
        "  (run \"git",
        "  (Once your working directory is clean, run \"git ",
    ];
    ADVICE_PREFIXES
        .iter()
        .any(|prefix| line.starts_with(prefix))
}

fn is_diverged_header_line(line: &str) -> bool {
    line.starts_with("Your branch and '") && line.ends_with("' have diverged,")
}

fn is_diverged_counts_line(line: &str) -> bool {
    line.starts_with("and have ") && line.ends_with(" different commits each, respectively.")
}

fn is_rebase_todo_header(line: &str) -> bool {
    (line.starts_with("Last command done (")
        || line.starts_with("Last commands done (")
        || line.starts_with("Next command to do (")
        || line.starts_with("Next commands to do ("))
        && line.ends_with("):")
}

fn is_rebase_todo_line(line: &str) -> bool {
    (line.starts_with("   ") && !line.trim().is_empty())
        || (line.starts_with("  (see more in file ") && line.ends_with(')'))
}

/// Matches an explicit English subset of preamble lines emitted by Git
/// `wt-status.c` and `remote.c`. Unrecognized lines from newer Git releases
/// fail open unchanged rather than risking lossy or misparsed output; extend
/// this allowlist alongside `wt-status.c` / `remote.c` fixture tests.
fn is_semantic_preamble_line(line: &str) -> bool {
    matches!(
        line,
        "No commits yet"
            | "Initial commit"
            | "You have unmerged paths."
            | "All conflicts fixed but you are still merging."
            | "No commands done."
            | "No commands remaining."
            | "You are in the middle of an am session."
            | "The current patch is empty."
            | "You are currently rebasing."
            | "You are currently editing a commit during a rebase."
            | "You are currently splitting a commit during a rebase."
            | "Cherry-pick currently in progress."
            | "Revert currently in progress."
            | "You can use '--no-ahead-behind' to avoid this."
    ) || line.starts_with("Your branch is up to date with '")
        || line.starts_with("Your branch is up-to-date with '")
        || line.starts_with("Your branch is ahead of '")
        || line.starts_with("Your branch is behind '")
        || line.starts_with("Your branch is based on '")
        || (line.starts_with("Your branch and '")
            && line.ends_with("' refer to different commits."))
        || line.starts_with("You are currently rebasing ")
        || line.starts_with("You are currently editing a commit while rebasing ")
        || line.starts_with("You are currently splitting a commit while rebasing ")
        || line.starts_with("You are currently cherry-picking ")
        || line.starts_with("You are currently reverting ")
        || line.starts_with("You are currently bisecting")
        || line.starts_with("You are in a sparse checkout")
        || is_git_timing_line(line, " seconds to compute the branch ahead/behind values.")
}

fn is_redundant_footer(line: &str, seen_sections: u8) -> bool {
    let has_staged = seen_sections & SectionKind::Staged.bit() != 0;
    let has_unstaged_or_unmerged =
        seen_sections & (SectionKind::Unstaged.bit() | SectionKind::Unmerged.bit()) != 0;
    let has_untracked = seen_sections & SectionKind::Untracked.bit() != 0;

    if !has_staged
        && has_unstaged_or_unmerged
        && matches!(
            line,
            "no changes added to commit (use \"git add\" and/or \"git commit -a\")"
                | "no changes added to commit"
        )
    {
        return true;
    }
    !has_staged
        && !has_unstaged_or_unmerged
        && has_untracked
        && matches!(
            line,
            "nothing added to commit but untracked files present (use \"git add\" to track)"
                | "nothing added to commit but untracked files present"
        )
}

fn is_semantic_footer_line(line: &str, seen_sections: u8) -> bool {
    if is_always_valid_footer_line(line) {
        return true;
    }
    let has_non_ignored_sections = seen_sections & !SectionKind::Ignored.bit() != 0;
    !has_non_ignored_sections && is_clean_tree_footer_line(line)
}

fn is_always_valid_footer_line(line: &str) -> bool {
    is_stash_count_line(line)
        || is_git_timing_line(line, " seconds to enumerate untracked files.")
        || matches!(
            line,
            "Untracked files not listed (use -u option to show untracked files)"
                | "Untracked files not listed"
                | STATUS_HELP_LINE
        )
}

fn is_clean_tree_footer_line(line: &str) -> bool {
    matches!(
        line,
        "nothing to commit, working tree clean"
            | "nothing to commit (create/copy files and use \"git add\" to track)"
            | "nothing to commit (use -u to show untracked files)"
            | "nothing to commit (working directory clean)"
            | "nothing to commit"
            | "No changes"
    )
}

fn is_untracked_cached_timing_line(line: &str) -> bool {
    is_git_timing_line(line, " seconds to enumerate untracked files,")
}

fn is_git_timing_line(line: &str, suffix: &str) -> bool {
    let Some(rest) = line.strip_prefix("It took ") else {
        return false;
    };
    let Some(num) = rest.strip_suffix(suffix) else {
        return false;
    };
    let Some((whole, frac)) = num.split_once('.') else {
        return false;
    };
    !whole.is_empty()
        && whole.bytes().all(|b| b.is_ascii_digit())
        && frac.len() == 2
        && frac.bytes().all(|b| b.is_ascii_digit())
}

fn is_stash_count_line(line: &str) -> bool {
    let Some(rest) = line.strip_prefix("Your stash currently has ") else {
        return false;
    };
    let Some((count, suffix)) = rest.split_once(' ') else {
        return false;
    };
    !count.is_empty()
        && count.bytes().all(|b| b.is_ascii_digit())
        && matches!(suffix, "entry" | "entries")
}

fn render_document(doc: &StatusDocument<'_>, trailing_newline: bool) -> String {
    let mut out = String::new();
    let mut first_line = true;

    for &line in &doc.preamble {
        push_line(&mut out, &mut first_line, line);
    }
    for section in &doc.sections {
        push_line(&mut out, &mut first_line, section.kind.compact_header());
        render_section_entries(&mut out, &mut first_line, section);
    }
    for &line in &doc.footers {
        push_line(&mut out, &mut first_line, line);
    }

    if trailing_newline && !out.is_empty() {
        out.push('\n');
    }
    out
}

fn push_line(out: &mut String, first_line: &mut bool, line: &str) {
    if !*first_line {
        out.push('\n');
    }
    *first_line = false;
    out.push_str(line);
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
struct GroupKey<'a> {
    code: Option<ShortCode>,
    dir: &'a str,
}

fn render_section_entries(out: &mut String, first_line: &mut bool, section: &Section<'_>) {
    if section.kind == SectionKind::Unmerged {
        for entry in &section.entries {
            if let SectionEntry::Unmerged { label, path } = entry {
                push_newline(out, first_line);
                out.push_str(label);
                out.push(' ');
                out.push_str(path);
            }
        }
        return;
    }

    // Preserve first-seen order in `buckets` while looking up keys in O(1).
    struct GroupBucket<'a> {
        key: GroupKey<'a>,
        leaves: Vec<&'a str>,
        ungrouped_bytes: usize,
        emitted: bool,
        use_grouped: bool,
    }

    let mut buckets: Vec<GroupBucket<'_>> = Vec::new();
    let mut bucket_index: HashMap<GroupKey<'_>, usize> = HashMap::new();
    let mut entry_bucket: Vec<Option<usize>> = Vec::with_capacity(section.entries.len());

    for entry in &section.entries {
        let Some((key, leaf)) = entry_group_key(entry) else {
            entry_bucket.push(None);
            continue;
        };
        let line_len = single_entry_len(entry);
        if let Some(&bucket_idx) = bucket_index.get(&key) {
            let bucket = &mut buckets[bucket_idx];
            bucket.leaves.push(leaf);
            bucket.ungrouped_bytes += 1 + line_len;
            entry_bucket.push(Some(bucket_idx));
        } else {
            let bucket_idx = buckets.len();
            bucket_index.insert(key, bucket_idx);
            buckets.push(GroupBucket {
                key,
                leaves: vec![leaf],
                ungrouped_bytes: line_len,
                emitted: false,
                use_grouped: false,
            });
            entry_bucket.push(Some(bucket_idx));
        }
    }

    for bucket in &mut buckets {
        if bucket.leaves.len() >= MIN_PREFIX_GROUP_ENTRIES {
            let prefix_len = bucket.key.code.map_or(0, |_| 2) + bucket.key.dir.len();
            let leaves_len: usize = bucket.leaves.iter().map(|leaf| leaf.len()).sum();
            let grouped_len = prefix_len + 2 + leaves_len + (bucket.leaves.len() - 1);
            bucket.use_grouped = grouped_len < bucket.ungrouped_bytes;
        }
    }

    for (entry, bucket_opt) in section.entries.iter().zip(entry_bucket) {
        if let Some(bucket_idx) = bucket_opt
            && buckets[bucket_idx].use_grouped
        {
            if buckets[bucket_idx].emitted {
                continue;
            }
            buckets[bucket_idx].emitted = true;
            let bucket = &buckets[bucket_idx];
            push_newline(out, first_line);
            if let Some(code) = bucket.key.code {
                out.push(code.as_char());
                out.push(' ');
            }
            out.push_str(bucket.key.dir);
            out.push('{');
            for (i, leaf) in bucket.leaves.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push_str(leaf);
            }
            out.push('}');
            continue;
        }

        push_newline(out, first_line);
        match entry {
            SectionEntry::Coded { code, path } => {
                out.push(code.as_char());
                out.push(' ');
                out.push_str(path);
            }
            SectionEntry::Path(path) => out.push_str(path),
            SectionEntry::Unmerged { label, path } => {
                out.push_str(label);
                out.push(' ');
                out.push_str(path);
            }
        }
    }
}

fn push_newline(out: &mut String, first_line: &mut bool) {
    if !*first_line {
        out.push('\n');
    }
    *first_line = false;
}

fn single_entry_len(entry: &SectionEntry<'_>) -> usize {
    match entry {
        SectionEntry::Coded { path, .. } => 2 + path.len(),
        SectionEntry::Path(path) => path.len(),
        SectionEntry::Unmerged { label, path } => label.len() + 1 + path.len(),
    }
}

fn entry_group_key<'a>(entry: &SectionEntry<'a>) -> Option<(GroupKey<'a>, &'a str)> {
    let (code, path) = match *entry {
        SectionEntry::Coded { code, path } if code.groupable() => (Some(code), path),
        SectionEntry::Path(path) => (None, path),
        _ => return None,
    };
    let (dir, leaf) = split_safe_groupable_path(path)?;
    Some((GroupKey { code, dir }, leaf))
}

/// Splits `path` into `(parent_dir_with_slash, leaf)` when both components can
/// be represented unambiguously inside shell brace syntax `dir/{a,b,c}`.
fn split_safe_groupable_path(path: &str) -> Option<(&str, &str)> {
    if path.starts_with('"') || !is_brace_safe(path) {
        return None;
    }
    let trimmed = path.strip_suffix('/').unwrap_or(path);
    let slash_idx = trimmed.rfind('/')?;
    let dir = &path[..=slash_idx];
    let leaf = &path[slash_idx + 1..];
    // Reject `[`/`]` in leaves so glob character classes like `log/[ab].tmp`
    // stay single-line, while preserving grouping inside framework route dirs
    // such as `app/users/[id]/{layout.tsx,loading.tsx,page.tsx}`.
    if dir.is_empty() || leaf.is_empty() || leaf == "/" || leaf.contains(['[', ']']) {
        return None;
    }
    Some((dir, leaf))
}

fn is_brace_safe(path: &str) -> bool {
    !path.chars().any(|ch| {
        ch.is_whitespace()
            || ch.is_control()
            || matches!(
                ch,
                '{' | '}' | ',' | ':' | '"' | '\'' | '\\' | '(' | ')' | '*' | '?'
            )
    })
}
