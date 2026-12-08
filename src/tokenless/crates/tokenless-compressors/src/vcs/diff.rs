//! Two-stage compression for Git and bare unified diffs.
//!
//! Stage 1 performs lossless ANSI SGR cleanup (`TerminalCleanup`) without Stash
//! writes. Stage 2 applies cost-aware context cropping (`DiffReduction`) while
//! preserving commit preambles, metadata, combined merge sections, submodules,
//! and all changed lines verbatim.

use std::borrow::Cow;
use std::sync::LazyLock;

use regex::Regex;
use tokenless_ccr::{RecoveryMethod, StashStore, StashWrite, compute_key, recovery_instruction};
use tokenless_protocol::estimate_tokens;

mod ansi;
mod cost;
mod parse;

static HUNK_HEADER: LazyLock<Result<Regex, regex::Error>> =
    LazyLock::new(|| Regex::new(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$"));

const BASELINE_NOTICE: &str =
    "[Diff context reduced to 2 lines; all changes retained. Retrieve original for full context.]";
const OPTIMIZED_NOTICE: &str =
    "[Diff context reduced; all changes retained. Retrieve original for full context.]";

/// Minimum extra estimated token savings Stage 2 must achieve beyond a changed
/// Stage 1 lossless output before paying wrapper and Stash recovery overhead.
const MIN_RETRIEVABLE_SAVINGS_OVER_LOSSLESS: usize = 16;

/// Stable operations performed inside the diff domain.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DiffOperation {
    /// ANSI SGR presentation sequences were removed.
    TerminalCleanup,
    /// Unchanged diff context was reduced under the recovery policy.
    Reduction,
}

impl DiffOperation {
    /// Returns the stable internal operation identifier.
    #[must_use]
    pub fn id(self) -> &'static str {
        match self {
            Self::TerminalCleanup => "terminal-cleanup",
            Self::Reduction => "diff-reduction",
        }
    }
}

/// Observability produced during one diff compression attempt.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct DiffMetrics {
    /// Failed Stash writes while producing the retrievable candidate.
    pub stash_errors: usize,
}

/// Lossless Stage 1 diff candidate retained for error-path fallback.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DiffLosslessCandidate {
    /// Losslessly cleaned diff text without recovery markers.
    pub output: String,
    /// Lossless operations applied to produce `output`.
    pub operations: Vec<DiffOperation>,
}

/// Complete result of one diff compression attempt.
#[derive(Debug)]
pub struct DiffOutcome {
    /// Candidate selected inside the diff domain.
    pub output: String,
    /// Operations that shaped `output`, in execution order.
    pub operations: Vec<DiffOperation>,
    /// Recovery state of `output` relative to the input.
    pub recoverability: crate::Recoverability,
    /// Every tentative write performed while producing candidates.
    pub stash_writes: Vec<StashWrite>,
    /// Stage 1 lossless candidate available when Stage 2 is rejected on an error path.
    pub lossless_fallback: Option<DiffLosslessCandidate>,
    /// Metrics associated with the attempt.
    pub metrics: DiffMetrics,
}

/// Compresses Git and bare unified diffs using lossless cleanup and retrievable context cropping.
#[derive(Debug, Clone, Copy, Default)]
pub struct DiffCompressor;

impl DiffCompressor {
    /// Compresses `input` using shell-based Stash recovery when `stash` is provided.
    #[must_use]
    pub fn compress(&self, input: &str, stash: Option<&dyn StashStore>) -> DiffOutcome {
        self.compress_with_recovery(input, stash, &RecoveryMethod::Shell)
    }

    /// Compresses `input` under the caller's actual recovery method.
    ///
    /// When recovery or Stash is unavailable, only Stage 1 lossless cleanup runs
    /// with zero Stash writes. Invalid or incomplete diffs fail open unchanged.
    /// When only the final hunk content line at EOF lacks a trailing newline
    /// (for example when a host trims trailing `\n` from `Bash` stdout), Stage 1
    /// stays strict and fails open while retrievable Stage 2 (with the untouched
    /// original saved in Stash) retains the trailing suffix after the last change
    /// contiguously and omits `[End diff]`. Colored EOF lines still enforce the
    /// full Stage 2 zero-residual-SGR guard and fail open unless closed by a
    /// framing reset with non-empty payload on changed lines (so truncation after
    /// an internal reset such as `\x1b[32m+\x1b[m` always fails open).
    #[must_use]
    pub fn compress_with_recovery(
        &self,
        input: &str,
        stash: Option<&dyn StashStore>,
        recovery: &RecoveryMethod,
    ) -> DiffOutcome {
        let Some(parsed) = parse_and_render(input, true) else {
            return unchanged_outcome(input, 0);
        };
        let stage1_eligible = parsed.ansi_stripped
            && !parsed.has_ambiguous_git_section
            && !parsed.has_unterminated_eof;
        let cleaned = if stage1_eligible {
            parsed.stage1
        } else {
            input.to_owned()
        };
        let lossless_ops = stage1_eligible
            .then_some(DiffOperation::TerminalCleanup)
            .into_iter()
            .collect::<Vec<_>>();
        let (view, context_cropped) = if parsed.has_ambiguous_stage2_git {
            return stage1_or_unchanged(input, cleaned, lossless_ops, 0);
        } else if let Some(cropped) = parsed.cropped {
            (cropped, true)
        } else if let Some(cleanup_only) = parsed.stage2_cleanup_only {
            (cleanup_only, false)
        } else {
            return stage1_or_unchanged(input, cleaned, lossless_ops, 0);
        };

        let Some(store) = stash.filter(|_| recovery.is_available()) else {
            return stage1_or_unchanged(input, cleaned, lossless_ops, 0);
        };

        // When ANSI cleanup is involved (either Stage 1 already shrank the
        // input or Stage 2 strips ambiguous Git framing without Stage 1), avoid
        // writing to Stash unless Stage 2 delivers meaningful savings beyond
        // the Stage 1 output (or raw input when Stage 1 passed it through).
        if parsed.ansi_stripped || !context_cropped {
            let preview_key = compute_key(input.as_bytes());
            let preview_hint = recovery_instruction(&preview_key, recovery);
            let preview = format!("{preview_hint}\n{view}");
            if !saves_retrievable_over_lossless(&cleaned, &preview) {
                return stage1_or_unchanged(input, cleaned, lossless_ops, 0);
            }
        }

        match store.stash(input) {
            Ok(write) => {
                let hint = recovery_instruction(&write.key, recovery);
                let lossless_fallback = stage1_eligible.then_some(DiffLosslessCandidate {
                    output: cleaned,
                    operations: lossless_ops,
                });
                let mut operations = Vec::new();
                if parsed.ansi_stripped {
                    operations.push(DiffOperation::TerminalCleanup);
                }
                if context_cropped {
                    operations.push(DiffOperation::Reduction);
                }
                DiffOutcome {
                    output: format!("{hint}\n{view}"),
                    operations,
                    recoverability: crate::Recoverability::Retrievable,
                    stash_writes: vec![write],
                    lossless_fallback,
                    metrics: DiffMetrics::default(),
                }
            }
            Err(_) => stage1_or_unchanged(input, cleaned, lossless_ops, 1),
        }
    }
}

/// Reduces unchanged context lines in a supported diff while preserving metadata and edits.
///
/// Strips unambiguous diff-framing ANSI SGR sequences while preserving literal
/// escape sequences inside file content. Because `render` produces no Stash
/// recovery key, it returns `None` when a colored Git section retains any
/// unexplained SGR sequence after outer framing cleanup (such as `+`
/// sign-split, custom `color.diff.*`, whitespace highlighting, or literal
/// escapes inside a colored Git diff), when the final hunk content line lacks a
/// trailing newline, when the input is not a supported diff, or when cropping
/// does not shrink it.
#[must_use]
pub fn render(input: &str) -> Option<String> {
    let parsed = parse_and_render(input, true)?;
    (!parsed.has_ambiguous_git_section && !parsed.has_unterminated_eof)
        .then_some(parsed.cropped)
        .flatten()
}

struct ParsedDiff {
    stage1: String,
    ansi_stripped: bool,
    has_ambiguous_git_section: bool,
    has_ambiguous_stage2_git: bool,
    has_unterminated_eof: bool,
    cropped: Option<String>,
    stage2_cleanup_only: Option<String>,
}

fn unchanged_outcome(input: &str, stash_errors: usize) -> DiffOutcome {
    DiffOutcome {
        output: input.to_owned(),
        operations: Vec::new(),
        recoverability: crate::Recoverability::Lossless,
        stash_writes: Vec::new(),
        lossless_fallback: None,
        metrics: DiffMetrics { stash_errors },
    }
}

fn stage1_or_unchanged(
    input: &str,
    cleaned: String,
    lossless_ops: Vec<DiffOperation>,
    stash_errors: usize,
) -> DiffOutcome {
    if lossless_ops.is_empty() {
        return unchanged_outcome(input, stash_errors);
    }
    DiffOutcome {
        output: cleaned,
        operations: lossless_ops,
        recoverability: crate::Recoverability::Lossless,
        stash_writes: Vec::new(),
        lossless_fallback: None,
        metrics: DiffMetrics { stash_errors },
    }
}

fn saves_retrievable_over_lossless(lossless: &str, retrievable: &str) -> bool {
    retrievable.len() < lossless.len()
        && retrievable.chars().count() < lossless.chars().count()
        && estimate_tokens(lossless).saturating_sub(estimate_tokens(retrievable))
            >= MIN_RETRIEVABLE_SAVINGS_OVER_LOSSLESS
}

fn same_file_paths(header: &str, old: &str, new: &str) -> bool {
    // Callers have checked the --- / +++ prefixes. Git appends a tab to
    // unquoted paths containing spaces; spaces themselves belong to the path.
    let old = old[4..].trim_end_matches(['\r', '\n']);
    let new = new[4..].trim_end_matches(['\r', '\n']);
    let old = old.strip_suffix('\t').unwrap_or(old);
    let new = new.strip_suffix('\t').unwrap_or(new);
    // Using the complete metadata paths avoids ambiguous spaces or " b/"
    // inside a filename. Preserve all original headers when rendering.
    if header.trim_end_matches(['\r', '\n']) != format!("diff --git {old} {new}") {
        return false;
    }
    let (Some(old), Some(new)) = (decode_git_path(old), decode_git_path(new)) else {
        return false;
    };
    match (old.strip_prefix(b"a/"), new.strip_prefix(b"b/")) {
        (Some(old), Some(new)) => !old.is_empty() && old == new,
        _ => false,
    }
}

fn decode_git_path(path: &str) -> Option<Vec<u8>> {
    let quoted = path.starts_with('"');
    let path = if quoted {
        path.strip_prefix('"')?.strip_suffix('"')?
    } else {
        path
    };
    let mut bytes = path.bytes();
    let mut decoded = Vec::with_capacity(path.len());
    while let Some(byte) = bytes.next() {
        let byte = match byte {
            b'\\' if quoted => match bytes.next()? {
                b'"' => b'"',
                b'\\' => b'\\',
                b'a' => 7,
                b'b' => 8,
                b't' => b'\t',
                b'n' => b'\n',
                b'v' => 11,
                b'f' => 12,
                b'r' => b'\r',
                first @ b'0'..=b'3' => {
                    let second = bytes.next()?;
                    let third = bytes.next()?;
                    if !(b'0'..=b'7').contains(&second) || !(b'0'..=b'7').contains(&third) {
                        return None;
                    }
                    (first - b'0') * 64 + (second - b'0') * 8 + (third - b'0')
                }
                _ => return None,
            },
            b'"' | b'\\' => return None,
            byte if byte.is_ascii_control() => return None,
            byte => byte,
        };
        if byte == 0 {
            return None;
        }
        decoded.push(byte);
    }
    Some(decoded)
}

#[derive(Default)]
struct ResidualSgr {
    stage1: bool,
    stage2: bool,
}

struct RenderState {
    stage1: String,
    ansi_stripped: bool,
    stage2_sign_split_stripped: bool,
    has_ambiguous_git_section: bool,
    has_ambiguous_stage2_git: bool,
    has_unterminated_eof: bool,
    baseline: String,
    output: String,
    baseline_cost: cost::Metrics,
    output_cost: cost::Metrics,
    baseline_changed: bool,
    changed: bool,
    optimize: bool,
}

impl RenderState {
    fn new(optimize: bool, input_len: usize) -> Self {
        Self {
            stage1: String::with_capacity(input_len),
            ansi_stripped: false,
            stage2_sign_split_stripped: false,
            has_ambiguous_git_section: false,
            has_ambiguous_stage2_git: false,
            has_unterminated_eof: false,
            baseline: String::new(),
            output: String::new(),
            baseline_cost: cost::Metrics::measure(BASELINE_NOTICE),
            output_cost: cost::Metrics::measure(OPTIMIZED_NOTICE),
            baseline_changed: false,
            changed: false,
            optimize,
        }
    }

    fn push_verbatim_line(&mut self, line: &str, was_ansi: bool) {
        self.ansi_stripped |= was_ansi;
        self.stage1.push_str(line);
        self.baseline.push_str(line);
        self.output.push_str(line);
    }

    fn push_verbatim_cows(&mut self, lines: &[Cow<'_, str>], was_ansi: bool) {
        self.ansi_stripped |= was_ansi;
        for line in lines {
            self.stage1.push_str(line);
            self.baseline.push_str(line);
            self.output.push_str(line);
        }
    }

    fn finish(self) -> ParsedDiff {
        // Never stamp a completion footer onto an input whose final hunk line
        // lacked a trailing newline.
        let footer = if self.has_unterminated_eof {
            ""
        } else {
            "\n[End diff]"
        };
        let cropped = if !self.optimize {
            self.baseline_changed
                .then(|| format!("{BASELINE_NOTICE}\n{}{footer}", self.baseline))
        } else if !self.changed {
            None
        } else if self.output_cost.no_larger_than(self.baseline_cost) {
            Some(format!("{OPTIMIZED_NOTICE}\n{}{footer}", self.output))
        } else {
            Some(format!("{BASELINE_NOTICE}\n{}{footer}", self.baseline))
        };
        let stage2_cleanup_only = (cropped.is_none()
            && (self.stage2_sign_split_stripped
                || (self.ansi_stripped && self.has_unterminated_eof)))
            .then_some(self.output);
        ParsedDiff {
            stage1: self.stage1,
            ansi_stripped: self.ansi_stripped,
            has_ambiguous_git_section: self.has_ambiguous_git_section,
            has_ambiguous_stage2_git: self.has_ambiguous_stage2_git,
            has_unterminated_eof: self.has_unterminated_eof,
            cropped,
            stage2_cleanup_only,
        }
    }

    fn process_git_section(
        &mut self,
        lines: &[&str],
        start: usize,
        header: &Regex,
    ) -> Option<usize> {
        let raw_start = *lines.get(start)?;
        if !raw_start.ends_with('\n') {
            return None;
        }
        let (start_line, mut section_colored) = ansi::clean_framing_line(raw_start);
        if !start_line.starts_with("diff --git ") {
            return None;
        }
        let mut header_lines = vec![start_line];
        let mut cursor = start + 1;
        while cursor < lines.len() {
            let raw = lines[cursor];
            let (line, line_colored) = ansi::clean_framing_line(raw);
            // Encoded binary patches are not parsed; preserve the received output.
            if line.trim_end() == "GIT binary patch" {
                return None;
            }
            if line.starts_with("Binary files ") {
                if !parse::is_git_binary_summary(&line) {
                    return None;
                }
                let meta = &header_lines[1..];
                if meta
                    .iter()
                    .any(|l| l.starts_with("--- ") || l.starts_with("+++ "))
                {
                    return None;
                }
                section_colored |= line_colored;
                header_lines.push(line);
                if section_colored && header_lines.iter().any(|l| ansi::contains_sgr(l)) {
                    self.has_ambiguous_git_section = true;
                    self.has_ambiguous_stage2_git = true;
                }
                self.push_verbatim_cows(&header_lines, section_colored);
                return Some(cursor + 1);
            }
            if parse::is_git_meta_line(&line) {
                section_colored |= line_colored;
                header_lines.push(line);
                cursor += 1;
            } else {
                break;
            }
        }

        let meta = &header_lines[1..];
        let old: Vec<&str> = meta
            .iter()
            .filter(|l| l.starts_with("--- "))
            .map(Cow::as_ref)
            .collect();
        let new: Vec<&str> = meta
            .iter()
            .filter(|l| l.starts_with("+++ "))
            .map(Cow::as_ref)
            .collect();
        let has_hunk =
            cursor < lines.len() && ansi::strip_leading_sgr(lines[cursor]).starts_with("@@ ");
        if !has_hunk {
            let has = |prefix: &str| meta.iter().any(|l| l.starts_with(prefix));
            if !old.is_empty()
                || !new.is_empty()
                || !(has("new file mode ")
                    || has("deleted file mode ")
                    || (has("old mode ") && has("new mode "))
                    || (has("rename from ") && has("rename to "))
                    || (has("copy from ") && has("copy to ")))
            {
                return None;
            }
            if section_colored && header_lines.iter().any(|l| ansi::contains_sgr(l)) {
                self.has_ambiguous_git_section = true;
                self.has_ambiguous_stage2_git = true;
            }
            self.push_verbatim_cows(&header_lines, section_colored);
            return Some(cursor);
        }

        if old.len() != 1 || new.len() != 1 {
            return None;
        }
        let special = parse::is_submodule_meta(meta)
            || meta.iter().any(|l| {
                ["new file mode ", "deleted file mode ", "rename ", "copy "]
                    .iter()
                    .any(|p| l.starts_with(p))
            });
        let eligible = !special && same_file_paths(&header_lines[0], old[0], new[0]);
        let header_residual_sgr = header_lines.iter().any(|l| ansi::contains_sgr(l));
        let mut residual_sgr = ResidualSgr {
            stage1: header_residual_sgr,
            stage2: header_residual_sgr,
        };
        self.push_verbatim_cows(&header_lines, section_colored);
        let end = self.process_unified_hunks(
            lines,
            cursor,
            eligible,
            &mut section_colored,
            header,
            ansi::DiffProducer::Git,
            &mut residual_sgr,
        )?;
        if section_colored {
            self.has_ambiguous_git_section |= residual_sgr.stage1;
            self.has_ambiguous_stage2_git |= residual_sgr.stage2;
        }
        Some(end)
    }

    fn process_bare_unified_file(
        &mut self,
        lines: &[&str],
        start: usize,
        header: &Regex,
        section_colored: &mut bool,
    ) -> Option<usize> {
        let raw_old = *lines.get(start)?;
        let raw_new = *lines.get(start + 1)?;
        let raw_first_hunk = *lines.get(start + 2)?;
        if !raw_old.ends_with('\n') || !raw_new.ends_with('\n') || !raw_first_hunk.ends_with('\n') {
            return None;
        }
        let (old, old_colored) = ansi::clean_framing_line(raw_old);
        let (new, new_colored) = ansi::clean_framing_line(raw_new);
        if !old.starts_with("--- ")
            || old[4..].trim_end_matches(['\r', '\n']).is_empty()
            || !new.starts_with("+++ ")
            || new[4..].trim_end_matches(['\r', '\n']).is_empty()
            || !ansi::strip_leading_sgr(raw_first_hunk).starts_with("@@ ")
        {
            return None;
        }
        *section_colored |= old_colored || new_colored;
        self.push_verbatim_line(&old, old_colored);
        self.push_verbatim_line(&new, new_colored);
        let mut ignored_residual_sgr = ResidualSgr::default();
        self.process_unified_hunks(
            lines,
            start + 2,
            true,
            section_colored,
            header,
            ansi::DiffProducer::BareUnified,
            &mut ignored_residual_sgr,
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn process_unified_hunks(
        &mut self,
        lines: &[&str],
        mut cursor: usize,
        eligible: bool,
        section_colored: &mut bool,
        header: &Regex,
        producer: ansi::DiffProducer,
        residual_sgr: &mut ResidualSgr,
    ) -> Option<usize> {
        let mut parsed_any = false;
        while cursor < lines.len() && ansi::strip_leading_sgr(lines[cursor]).starts_with("@@ ") {
            parsed_any = true;
            let raw_header = lines[cursor];
            if !raw_header.ends_with('\n') {
                return None;
            }
            let (cleaned_header, header_colored) = ansi::clean_hunk_header_line(raw_header, 2);
            *section_colored |= header_colored;
            self.ansi_stripped |= header_colored;
            let header_has_sgr = ansi::contains_sgr(&cleaned_header);
            residual_sgr.stage1 |= header_has_sgr;
            residual_sgr.stage2 |= header_has_sgr;

            let (old_start, old_count, new_start, new_count, suffix_start) = {
                let c = header.captures(cleaned_header.trim_end_matches(['\r', '\n']))?;
                let old_start = c[1].parse::<usize>().ok()?;
                let new_start = c[3].parse::<usize>().ok()?;
                let old_count = c
                    .get(2)
                    .map_or(Some(1), |m| m.as_str().parse::<usize>().ok())?;
                let new_count = c
                    .get(4)
                    .map_or(Some(1), |m| m.as_str().parse::<usize>().ok())?;
                let suffix_start = c.get(5)?.start();
                (old_start, old_count, new_start, new_count, suffix_start)
            };
            if (old_count > 0 && old_start == 0) || (new_count > 0 && new_start == 0) {
                return None;
            }

            // Collect Stage 1 framing-cleaned lines for this hunk: index 0 is the
            // header, followed by each validated body line and optional EOF marker.
            let mut hunk_lines: Vec<Cow<'_, str>> = vec![cleaned_header];
            // Store each physical content line with its optional EOF marker.
            let mut units: Vec<cost::HunkUnit> = Vec::new();
            let mut old_actual = 0usize;
            let mut new_actual = 0usize;
            let mut unterminated_eof = false;
            cursor += 1;
            let body_start = cursor;

            while old_actual < old_count || new_actual < new_count {
                let raw = *lines.get(cursor)?;
                let idx = hunk_lines.len();
                let is_unterminated_eof = cursor + 1 == lines.len() && !raw.ends_with('\n');
                if is_unterminated_eof {
                    // For colored diffs whose final `\n` was trimmed by a host,
                    // require the final colored line to close with a framing SGR
                    // reset so mid-line colored truncation fails open before
                    // cleanup. Uncolored context lines in bare unified diffs
                    // carry no SGR framing and stay verbatim.
                    let needs_closing_reset = match producer {
                        ansi::DiffProducer::Git => *section_colored || ansi::has_leading_sgr(raw),
                        ansi::DiffProducer::BareUnified => ansi::has_leading_sgr(raw),
                    };
                    if needs_closing_reset && !ansi::ends_with_reset_sgr(raw) {
                        return None;
                    }
                    let (line, line_colored) =
                        ansi::clean_hunk_body_line(raw, 1, *section_colored, producer);
                    *section_colored |= line_colored;
                    self.ansi_stripped |= line_colored;
                    residual_sgr.stage1 |= ansi::contains_sgr(&line);

                    let trimmed_cr = line.strip_suffix('\r').unwrap_or(&line);
                    let kind = match trimmed_cr.as_bytes().first() {
                        Some(b' ') => {
                            old_actual += 1;
                            new_actual += 1;
                            cost::LineKind::Context
                        }
                        Some(b'-') => {
                            // Reject empty-payload colored `-` at EOF so
                            // truncation after an internal reset fails open.
                            if *section_colored && trimmed_cr.len() == 1 {
                                return None;
                            }
                            old_actual += 1;
                            cost::LineKind::Deleted
                        }
                        Some(b'+') => {
                            // Reject empty-payload colored `+` at EOF so
                            // truncation right after `\x1b[32m+\x1b[m` always
                            // fails open instead of rendering a lone `+`.
                            if *section_colored && trimmed_cr.len() == 1 {
                                return None;
                            }
                            new_actual += 1;
                            cost::LineKind::Added
                        }
                        _ => return None,
                    };
                    units.push(cost::HunkUnit {
                        start: idx,
                        end: idx + 1,
                        kind,
                    });
                    hunk_lines.push(line);
                    unterminated_eof = true;
                    self.has_unterminated_eof = true;
                } else {
                    let (line, line_colored) =
                        ansi::clean_hunk_body_line(raw, 1, *section_colored, producer);
                    *section_colored |= line_colored;
                    self.ansi_stripped |= line_colored;
                    residual_sgr.stage1 |= ansi::contains_sgr(&line);

                    if parse::is_blank_context(&line) {
                        old_actual += 1;
                        new_actual += 1;
                        units.push(cost::HunkUnit {
                            start: idx,
                            end: idx + 1,
                            kind: cost::LineKind::Context,
                        });
                        hunk_lines.push(line);
                    } else {
                        match line.as_bytes().first() {
                            // Patch content lines always end with a newline; a missing
                            // final newline in the source is encoded on the next line.
                            Some(b' ') if line.ends_with('\n') => {
                                old_actual += 1;
                                new_actual += 1;
                                units.push(cost::HunkUnit {
                                    start: idx,
                                    end: idx + 1,
                                    kind: cost::LineKind::Context,
                                });
                                hunk_lines.push(line);
                            }
                            Some(b'-') if line.ends_with('\n') => {
                                old_actual += 1;
                                units.push(cost::HunkUnit {
                                    start: idx,
                                    end: idx + 1,
                                    kind: cost::LineKind::Deleted,
                                });
                                hunk_lines.push(line);
                            }
                            Some(b'+') if line.ends_with('\n') => {
                                new_actual += 1;
                                units.push(cost::HunkUnit {
                                    start: idx,
                                    end: idx + 1,
                                    kind: cost::LineKind::Added,
                                });
                                hunk_lines.push(line);
                            }
                            Some(b'\\') if parse::is_eof_marker(&line) => {
                                let last = units.last_mut()?;
                                if last.end != last.start + 1 {
                                    return None;
                                }
                                last.end = idx + 1;
                                hunk_lines.push(line);
                            }
                            _ => return None,
                        }
                    }
                }
                if old_actual > old_count || new_actual > new_count {
                    return None;
                }
                cursor += 1;
            }
            let body_end = cursor;
            if cursor < lines.len() {
                let (candidate_eof, eof_colored) =
                    ansi::clean_hunk_body_line(lines[cursor], 1, *section_colored, producer);
                if parse::is_eof_marker(&candidate_eof) {
                    let last = units.last_mut()?;
                    if last.end != last.start + 1 {
                        return None;
                    }
                    *section_colored |= eof_colored;
                    self.ansi_stripped |= eof_colored;
                    let idx = hunk_lines.len();
                    last.end = idx + 1;
                    hunk_lines.push(candidate_eof);
                    cursor += 1;
                }
            }

            if !units
                .iter()
                .any(|unit| unit.kind != cost::LineKind::Context)
            {
                return None;
            }

            // Stage 1 always retains the complete outer-framing-cleaned hunk verbatim.
            for line in &hunk_lines {
                self.stage1.push_str(line);
            }

            // Stage 2 (retrievable, with the untouched original stashed) may also
            // strip Git's default `+` sign-split framing when every non-empty colored
            // `+` line in this hunk uses `<open>+<reset><open>`.
            let stage2_lines: Vec<Cow<'_, str>> = if producer == ansi::DiffProducer::Git
                && ansi::hunk_uses_git_plus_sign_split(&lines[body_start..body_end])
            {
                let mut out = Vec::with_capacity(hunk_lines.len());
                out.push(Cow::Borrowed(hunk_lines[0].as_ref()));
                for (offset, s1) in hunk_lines[1..].iter().enumerate() {
                    let raw_idx = body_start + offset;
                    if raw_idx < body_end
                        && let Some(stripped) =
                            ansi::strip_git_plus_sign_split(lines[raw_idx], s1.as_ref())
                    {
                        self.stage2_sign_split_stripped = true;
                        out.push(stripped);
                    } else {
                        out.push(Cow::Borrowed(s1.as_ref()));
                    }
                }
                out
            } else {
                hunk_lines
                    .iter()
                    .map(|l| Cow::Borrowed(l.as_ref()))
                    .collect()
            };
            let hunk_strs: Vec<&str> = stage2_lines.iter().map(Cow::as_ref).collect();
            if unterminated_eof
                && *section_colored
                && units
                    .last()
                    .is_some_and(|unit| unit.kind != cost::LineKind::Context)
                && hunk_strs
                    .last()
                    .is_some_and(|last| last.strip_suffix('\r').unwrap_or(last).len() <= 1)
            {
                return None;
            }
            if hunk_strs[1..].iter().any(|l| ansi::contains_sgr(l)) {
                residual_sgr.stage2 = true;
            }

            let mut keep: Vec<_> = (0..units.len())
                .map(|i| {
                    units[i.saturating_sub(2)..(i + 3).min(units.len())]
                        .iter()
                        .any(|unit| unit.kind != cost::LineKind::Context)
                })
                .collect();
            // Pin the trailing suffix from the final change through an
            // unterminated EOF line so the tail is never cropped away and
            // splitting never produces a change-less hunk that `git apply`
            // rejects as corrupt.
            if unterminated_eof
                && let Some(last_change) = units
                    .iter()
                    .rposition(|unit| unit.kind != cost::LineKind::Context)
            {
                for flag in &mut keep[last_change..] {
                    *flag = true;
                }
            }
            if !eligible || keep.iter().all(|v| *v) {
                for line in &hunk_strs {
                    self.baseline.push_str(line);
                    self.output.push_str(line);
                }
                continue;
            }
            let h = hunk_strs[0];
            let suffix = &h.trim_end_matches(['\r', '\n'])[suffix_start..];
            let original: String = hunk_strs.iter().copied().collect();
            let costs = cost::prefix_costs(&hunk_strs, &units);
            let original_cost = cost::Metrics::measure(h) + costs[units.len()];
            let mut legacy = String::new();
            let mut legacy_cost = cost::Metrics::default();
            // Coordinates of the next old/new line, including zero-length sides.
            let mut old_pos = old_start.checked_add(usize::from(old_count == 0))?;
            let mut new_pos = new_start.checked_add(usize::from(new_count == 0))?;
            let mut i = 0;
            while i < units.len() {
                let a = i;
                let old_begin = old_pos;
                let new_begin = new_pos;
                let retained = keep[i];
                while i < units.len() && keep[i] == retained {
                    let unit = units[i];
                    old_pos =
                        old_pos.checked_add(usize::from(unit.kind != cost::LineKind::Added))?;
                    new_pos =
                        new_pos.checked_add(usize::from(unit.kind != cost::LineKind::Deleted))?;
                    i += 1;
                }
                if retained {
                    let oc = old_pos - old_begin;
                    let nc = new_pos - new_begin;
                    let os = old_begin - usize::from(oc == 0);
                    let ns = new_begin - usize::from(nc == 0);
                    let ending = if h.ends_with("\r\n") { "\r\n" } else { "\n" };
                    let head = format!("@@ -{os},{oc} +{ns},{nc} @@{suffix}{ending}");
                    legacy_cost =
                        legacy_cost + cost::Metrics::measure(&head) + (costs[i] - costs[a]);
                    legacy.push_str(&head);
                    legacy.extend(hunk_strs[units[a].start..units[i - 1].end].iter().copied());
                }
            }
            self.baseline.push_str(&legacy);
            self.baseline_cost = self.baseline_cost + legacy_cost;
            self.baseline_changed = true;
            if self.optimize {
                let (optimized, optimized_cost) = cost::optimize(
                    &hunk_strs,
                    &units,
                    &keep,
                    [old_start, old_count, new_start, new_count],
                    suffix,
                    if h.ends_with("\r\n") { "\r\n" } else { "\n" },
                    &costs,
                );
                // An equal-cost raw hunk keeps the most context and its exact bytes.
                let mut selected = original.as_str();
                let mut selected_cost = original_cost;
                for (candidate, candidate_cost) in [
                    (optimized.as_str(), optimized_cost),
                    (legacy.as_str(), legacy_cost),
                ] {
                    if candidate_cost.no_larger_than(original_cost)
                        && candidate_cost.weight < selected_cost.weight
                    {
                        selected = candidate;
                        selected_cost = candidate_cost;
                    }
                }
                self.changed |= selected != original;
                self.output.push_str(selected);
                self.output_cost = self.output_cost + selected_cost;
            }
        }
        parsed_any.then_some(cursor)
    }
}

fn parse_and_render(input: &str, optimize: bool) -> Option<ParsedDiff> {
    let lines: Vec<_> = input.split_inclusive('\n').collect();
    let first = *lines.first()?;
    let header = HUNK_HEADER.as_ref().ok()?;
    let mut state = RenderState::new(optimize, input.len());
    if parse::is_git_section_start(first) || parse::parse_git_preamble_header(&lines, 0).is_some() {
        parse_git_document(&lines, &mut state, header)?;
    } else if parse::is_bare_unified_start(first) {
        parse_bare_unified_document(&lines, &mut state, header)?;
    } else {
        return None;
    }
    Some(state.finish())
}

fn parse_git_document(lines: &[&str], state: &mut RenderState, header: &Regex) -> Option<()> {
    let mut cursor = 0usize;
    let mut has_diff_section = false;
    let mut saw_format_patch = false;
    while cursor < lines.len() {
        let line = lines[cursor];
        let stripped = ansi::strip_leading_sgr(line);
        if stripped.starts_with("diff --git ") {
            cursor = state.process_git_section(lines, cursor, header)?;
            has_diff_section = true;
        } else if parse::is_combined_diff_start(line) {
            let combined = parse::parse_combined_section(lines, cursor)?;
            state.has_ambiguous_git_section |= combined.ambiguous;
            state.has_ambiguous_stage2_git |= combined.ambiguous;
            state.has_unterminated_eof |= combined.has_unterminated_eof;
            state.push_verbatim_cows(&combined.lines, combined.had_ansi);
            cursor = combined.end;
            has_diff_section = true;
        } else if parse::is_submodule_notice(line) {
            let (cleaned, had_ansi) = ansi::clean_framing_line(line);
            state.push_verbatim_line(&cleaned, had_ansi);
            cursor += 1;
        } else if let Some((end, cleaned, had_ansi)) = parse::parse_git_preamble(lines, cursor) {
            saw_format_patch |= stripped.starts_with("From ");
            state.push_verbatim_cows(&cleaned, had_ansi);
            cursor = end;
        } else if saw_format_patch
            && let Some((end, cleaned, had_ansi)) = parse::parse_format_patch_footer(lines, cursor)
        {
            state.push_verbatim_cows(&cleaned, had_ansi);
            cursor = end;
        } else if line.ends_with('\n') && line.trim_end_matches(['\r', '\n']).is_empty() {
            let mut next = cursor + 1;
            while next < lines.len()
                && lines[next].ends_with('\n')
                && lines[next].trim_end_matches(['\r', '\n']).is_empty()
            {
                next += 1;
            }
            if next < lines.len() && parse::parse_git_preamble_header(lines, next).is_some() {
                for &blank in &lines[cursor..next] {
                    state.push_verbatim_line(blank, false);
                }
                cursor = next;
            } else {
                return None;
            }
        } else if cursor + 1 == lines.len() && state.ansi_stripped && ansi::is_bare_reset(line) {
            cursor += 1;
        } else {
            return None;
        }
    }
    has_diff_section.then_some(())
}

fn parse_bare_unified_document(
    lines: &[&str],
    state: &mut RenderState,
    header: &Regex,
) -> Option<()> {
    let mut cursor = 0usize;
    let mut has_diff_section = false;
    let mut any_section_colored = false;
    while cursor < lines.len() {
        let line = lines[cursor];
        let mut section_colored = false;
        if parse::is_bare_diff_command_line(line) {
            let (cmd_cleaned, cmd_colored) = ansi::clean_framing_line(line);
            section_colored |= cmd_colored;
            let next = *lines.get(cursor + 1)?;
            if parse::is_bare_binary_line(next) {
                let (bin_cleaned, bin_colored) = ansi::clean_framing_line(next);
                state.push_verbatim_line(&cmd_cleaned, cmd_colored);
                state.push_verbatim_line(&bin_cleaned, bin_colored);
                any_section_colored |= cmd_colored || bin_colored;
                cursor += 2;
            } else if next.ends_with('\n') && ansi::strip_leading_sgr(next).starts_with("--- ") {
                state.push_verbatim_line(&cmd_cleaned, cmd_colored);
                cursor = state.process_bare_unified_file(
                    lines,
                    cursor + 1,
                    header,
                    &mut section_colored,
                )?;
                any_section_colored |= section_colored;
                has_diff_section = true;
            } else {
                return None;
            }
        } else if parse::is_bare_diff_note_line(line) {
            let (note_cleaned, note_colored) = ansi::clean_framing_line(line);
            state.push_verbatim_line(&note_cleaned, note_colored);
            any_section_colored |= note_colored;
            cursor += 1;
        } else if line.ends_with('\n') && ansi::strip_leading_sgr(line).starts_with("--- ") {
            cursor =
                state.process_bare_unified_file(lines, cursor, header, &mut section_colored)?;
            any_section_colored |= section_colored;
            has_diff_section = true;
        } else if cursor + 1 == lines.len() && any_section_colored && ansi::is_bare_reset(line) {
            // BSD `diff -u --color=always` terminates with a trailing reset after the final `\n`.
            cursor += 1;
        } else {
            return None;
        }
    }
    has_diff_section.then_some(())
}

#[cfg(test)]
fn render_impl(input: &str, optimize: bool) -> Option<String> {
    parse_and_render(input, optimize)?.cropped
}

#[cfg(test)]
mod tests {
    use super::*;
    const HEAD: &str = "diff --git a/f b/f\nindex 123..456 100644\n--- a/f\n+++ b/f\n";
    #[test]
    fn recalculates_and_splits_hunks() {
        let input = format!(
            "{HEAD}@@ -1,11 +1,11 @@ function\n a\n b\n-old\n+new\n c\n d\n e\n f\n g\n-before\n+after\n h\n i\n"
        );
        let out = render_impl(&input, false).unwrap();
        assert!(out.contains(
            "@@ -1,5 +1,5 @@ function\n a\n b\n-old\n+new\n c\n d\n@@ -7,5 +7,5 @@ function\n"
        ));
        assert!(!out.contains(" e\n"));
    }
    #[test]
    fn keeps_eof_markers_crlf_and_header_like_changes() {
        let input = format!(
            "{HEAD}@@ -1,4 +1,4 @@\n a\n b\n c\n--- old\n\\ No newline at end of file\n+++ new\n\\ No newline at end of file"
        );
        let out = render_impl(&input, false).unwrap();
        assert!(out.contains(
            "--- old\n\\ No newline at end of file\n+++ new\n\\ No newline at end of file"
        ));
        assert!(out.contains("@@ -2,3 +2,3 @@"));
        let crlf = input.replace('\n', "\r\n");
        assert!(
            render_impl(&crlf, false)
                .unwrap()
                .contains("@@ -2,3 +2,3 @@\r\n b\r\n")
        );
        for input in [&input, &crlf] {
            assert!(
                render(input)
                    .unwrap()
                    .contains("\\ No newline at end of file")
            );
        }
    }
    #[test]
    fn rejects_unterminated_content_lines_even_when_counts_match() {
        let context = format!(" {}\n", "unchanged context ".repeat(10)).repeat(10);
        for (counts, body) in [
            ("-1,10 +1,11", "+new complete value\n"),
            ("-1,11 +1,10", "-old complete value\n"),
            (
                "-1,12 +1,12",
                "-old complete value\n+new complete value\n unchanged complete value\n",
            ),
        ] {
            let input = format!("{HEAD}@@ {counts} @@\n{context}{body}");
            for input in [input.clone(), input.replace('\n', "\r\n")] {
                assert!(render(&input).is_some());
                for removed_bytes in [1, 10] {
                    let truncated = &input[..input.len() - removed_bytes];
                    assert!(render(truncated).is_none(), "{truncated}");
                }
            }
        }
    }
    #[test]
    fn rejects_incomplete_input_and_detached_markers() {
        for body in [
            "@@ -1,4 +1,4 @@\n a\n b\n c\n-old\n",
            "@@ -1 +1 @@\n\\ No newline at end of file\n-old\n+new\n",
            "@@ -1 +1 @@\n-old\n+new\ntruncated\n",
        ] {
            assert!(render(&format!("{HEAD}{body}")).is_none());
        }
    }
    #[test]
    fn special_and_metadata_only_sections_are_unchanged() {
        let input = format!("{HEAD}@@ -1,4 +1,4 @@\n a\n b\n c\n-old\n+new\n");
        for section in [
            "diff --git a/bin b/bin\nindex 123..456 100644\nBinary files a/bin and b/bin differ\n",
            "diff --git a/x b/x\nold mode 100644\nnew mode 100755\n",
            "diff --git a/a b/b\nsimilarity index 100%\nrename from a\nrename to b\n",
        ] {
            assert!(
                render(&format!("{input}{section}"))
                    .unwrap()
                    .strip_suffix("\n[End diff]")
                    .unwrap()
                    .ends_with(section)
            );
        }
        let special = input.replace("a/f", "i/f").replace("b/f", "w/f");
        assert!(render(&special).is_none());
    }

    #[test]
    fn decodes_git_paths_without_losing_bytes() {
        for (encoded, expected) in [
            ("a/user settings.py ", b"a/user settings.py ".as_slice()),
            ("a/中文", "a/中文".as_bytes()),
            (r#""a/\344\270\255\346\226\207""#, "a/中文".as_bytes()),
            (r#""a/\a\b\t\n\v\f\r\"\\""#, b"a/\x07\x08\t\n\x0b\x0c\r\"\\"),
            (r#""a/\377\200""#, b"a/\xff\x80"),
        ] {
            assert_eq!(decode_git_path(encoded).as_deref(), Some(expected));
        }
        for malformed in [
            r#""a/unclosed"#,
            r#""a/\q""#,
            r#""a/\12""#,
            r#""a/\400""#,
            r#""a/\089""#,
            r#""a/\000""#,
            r#""a/inner"quote""#,
            r#"a/unquoted\slash"#,
            "a/raw\tcontrol",
        ] {
            assert_eq!(decode_git_path(malformed), None, "{malformed:?}");
        }
    }

    #[test]
    fn crops_special_paths_and_preserves_headers() {
        let body = "@@ -1,4 +1,4 @@\n a\n b\n c\n-old\n+new\n";
        for (old, new, separator) in [
            ("a/user settings.py", "b/user settings.py", "\t"),
            ("a/trailing ", "b/trailing ", "\t"),
            ("a/dir b/name", "b/dir b/name", "\t"),
            ("a/中文", "b/中文", ""),
            (r#""a/f""#, r#""b/f""#, ""),
            (r#""a/\377""#, r#""b/\377""#, ""),
        ] {
            let head =
                format!("diff --git {old} {new}\n--- {old}{separator}\n+++ {new}{separator}\n");
            let out = render(&format!("{head}{body}")).unwrap();
            assert!(out.contains(&head));
            assert!(out.contains("@@ -2,3 +2,3 @@\n b\n c\n-old\n+new\n"));
        }
    }

    #[test]
    fn invalid_paths_pass_through_without_blocking_other_files() {
        let body = "@@ -1,4 +1,4 @@\n a\n b\n c\n-old\n+new\n";
        for head in [
            "diff --git a/x b/x\n--- a/x\n+++ b/y\n",
            "diff --git a/x b/y\n--- a/x\n+++ b/y\n",
            "diff --git a/x b/x extra\n--- a/x\n+++ b/x\n",
            "diff --git a/x b/x\n--- a/x\t\t\n+++ b/x\n",
            "diff --git \"a/\\q\" \"b/\\q\"\n--- \"a/\\q\"\n+++ \"b/\\q\"\n",
            "diff --git \"a/\\376\" \"b/\\377\"\n--- \"a/\\376\"\n+++ \"b/\\377\"\n",
        ] {
            let section = format!("{head}{body}");
            assert_eq!(render(&section), None);
            let out = render(&format!("{HEAD}{body}{section}")).unwrap();
            assert!(
                out.strip_suffix("\n[End diff]")
                    .unwrap()
                    .ends_with(&section)
            );
        }
    }

    #[test]
    fn local_expansion_keeps_raw_hunk_while_other_hunk_shrinks() {
        let first = "@@ -1,11 +1,11 @@ function\n a\n b\n-old\n+new\n c\n d\n e\n f\n g\n-before\n+after\n h\n i\n";
        let second = format!(
            "@@ -20,5 +20,5 @@ function\n {}\n b\n c\n d\n-old\n+new\n",
            "context".repeat(60)
        );
        let input = format!("{HEAD}{first}{second}");
        let out = render(&input).unwrap();
        assert!(out.contains(first));
        assert!(!out.contains(&"context".repeat(60)));
        let baseline = render_impl(&input, false).unwrap();
        assert!(cost::Metrics::measure(&out).no_larger_than(cost::Metrics::measure(&baseline)));
        assert!(out.contains("@@ -22,3 +22,3 @@ function"));
    }

    #[test]
    fn no_effective_hunk_change_does_not_add_wrapper() {
        let input = format!(
            "{HEAD}@@ -1,11 +1,11 @@ function\n a\n b\n-old\n+new\n c\n d\n e\n f\n g\n-before\n+after\n h\n i\n"
        );
        assert_eq!(render(&input), None);
    }

    #[test]
    fn shared_parse_keeps_the_whole_diff_character_guard() {
        let input = format!(
            "{HEAD}@@ -1,12 +1,12 @@ {}\n {}\n a\n b\n-old\n+new\n c\n d\n {}\n e\n f\n-before\n+after\n g\n h\n",
            "中文".repeat(50),
            "x".repeat(300),
            "x".repeat(150),
        );
        // Merging saves a CJK-heavy header but retains more ASCII characters.
        // The complete fixed-context view must still win the character guard.
        let baseline = render_impl(&input, false).unwrap();
        assert_eq!(render(&input), Some(baseline));
    }
}
