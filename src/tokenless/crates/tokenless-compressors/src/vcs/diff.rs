//! Two-stage compression for Git and bare unified diffs.
//!
//! Stage 1 performs lossless ANSI SGR cleanup (`TerminalCleanup`) without Stash
//! writes. Stage 2 applies per-file independent Stash folding (`DiffReduction`)
//! for Tier-1 lockfiles/codegen/minified assets, `GIT binary patch` base85
//! streams, generated-comment header files, and large whole-file deletions,
//! Stage 2 ANSI-only cleanup where applicable, and gated cost-aware context
//! cropping on non-folded sections (`>= 1,500` uncropped non-folded tokens and
//! `>= 250` extra net tokens saved) while preserving commit preambles,
//! metadata, combined merge sections, submodules, and all non-folded changed
//! lines verbatim.

use std::borrow::Cow;
use std::collections::{HashMap, HashSet};
use std::ops::Range;
use std::sync::LazyLock;

use regex::Regex;
use tokenless_ccr::{RecoveryMethod, StashStore, StashWrite, compute_key, recovery_instruction};
use tokenless_protocol::estimate_tokens;

mod ansi;
mod cost;
mod fold;
mod parse;

static HUNK_HEADER: LazyLock<Result<Regex, regex::Error>> =
    LazyLock::new(|| Regex::new(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$"));

const BASELINE_NOTICE: &str =
    "[Diff context reduced to 2 lines; all changes retained. Retrieve original for full context.]";
const OPTIMIZED_NOTICE: &str =
    "[Diff context reduced; all changes retained. Retrieve original for full context.]";

/// Minimum extra estimated token savings Stage 2 must achieve beyond Stage 1
/// lossless output (or raw input when Stage 1 does not run) before paying
/// wrapper and Stash recovery overhead for per-file folding or Stage 2-only
/// ANSI cleanup.
const MIN_RETRIEVABLE_SAVINGS_OVER_LOSSLESS: usize = 16;

/// Minimum estimated token size of uncropped non-folded sections (after ANSI
/// cleanup) required before Stage 2 crops unchanged diff context.
///
/// Aligns with `vcs::log`'s Stage 2 size floor so small and medium code diffs
/// stay verbatim (or Stage 1 ANSI-cleaned) instead of injecting Stash recovery
/// prompts for marginal context reductions. Per-file Stage 2 folding and
/// Stage 2 ANSI-only cleanup are gated separately.
const STAGE2_MIN_CONTEXT_CROP_TOKENS: usize = 1_500;

/// Minimum extra estimated token savings Stage 2 context cropping must achieve
/// over keeping non-folded sections uncropped (including top-level recovery
/// instruction and notice overhead).
const MIN_CONTEXT_CROP_SAVINGS_OVER_LOSSLESS: usize = 250;

/// Stable operations performed inside the diff domain.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DiffOperation {
    /// ANSI SGR presentation sequences were removed.
    TerminalCleanup,
    /// Unchanged diff context was reduced or large low-signal files were folded
    /// under the recovery policy.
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
    /// Failed Stash operations (writes or mid-batch rollback deletes) while
    /// producing the retrievable candidate.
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

/// Compresses Git and bare unified diffs using lossless cleanup, retrievable
/// context cropping, and per-file Stage 2 Stash folding.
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
    /// with zero Stash writes and zero file folding. Invalid or incomplete diffs
    /// fail open unchanged. When only the final hunk content line at EOF lacks a
    /// trailing newline (for example when a host trims trailing `\n` from `Bash`
    /// stdout), Stage 1 stays strict and fails open while retrievable Stage 2
    /// retains the trailing suffix after the last change contiguously (or folds
    /// the final eligible file with its exact received bytes stashed) and omits
    /// `[End diff]`. Emitted Stage 2 content (non-folded sections and folded
    /// headers) still enforces the zero-residual-SGR guard, while residual SGR
    /// inside a discarded folded body is allowed because the raw section is
    /// stashed verbatim. Colored EOF lines always fail open unless closed by a
    /// framing reset with non-empty payload on changed lines (so truncation
    /// after an internal reset such as `\x1b[32m+\x1b[m` always fails open).
    #[must_use]
    pub fn compress_with_recovery(
        &self,
        input: &str,
        stash: Option<&dyn StashStore>,
        recovery: &RecoveryMethod,
    ) -> DiffOutcome {
        let Some(parsed) = parse_diff(input, true) else {
            return unchanged_outcome(input, 0);
        };
        let stage1_eligible = parsed.ansi_stripped
            && !parsed.has_ambiguous_git_section
            && !parsed.has_unterminated_eof;
        let lossless_ops = stage1_eligible
            .then_some(DiffOperation::TerminalCleanup)
            .into_iter()
            .collect::<Vec<_>>();

        let Some(store) = stash.filter(|_| recovery.is_available()) else {
            return stage1_or_unchanged(input, parsed.stage1, stage1_eligible, lossless_ops, 0);
        };

        let cleaned: &str = if stage1_eligible {
            &parsed.stage1
        } else {
            input
        };
        let Some(plan) = build_stage2_plan(input, &parsed, cleaned, recovery) else {
            return stage1_or_unchanged(input, parsed.stage1, stage1_eligible, lossless_ops, 0);
        };

        // Deduplicate payloads by content key so repeated sections (for example
        // identical lockfile hunks in `git log -p`) stash once and mid-batch
        // rollback only ever deletes rows created by this call.
        let mut unique_stashes: Vec<(&str, &str)> = Vec::new();
        let mut seen_keys: HashSet<&str> = HashSet::new();
        if let (Some(key), Some(payload)) = (plan.top_key.as_deref(), plan.top_payload.as_deref())
            && seen_keys.insert(key)
        {
            unique_stashes.push((key, payload));
        }
        for (idx, fold_entry) in plan.folded.iter().enumerate() {
            if let Some((key, _)) = fold_entry.as_ref()
                && seen_keys.insert(key.as_str())
            {
                unique_stashes.push((key.as_str(), parsed.segments[idx].raw(input)));
            }
        }

        let mut stash_writes = Vec::with_capacity(unique_stashes.len());
        let mut key_overrides: HashMap<String, String> = HashMap::new();
        for (expected_key, payload) in unique_stashes {
            match store.stash(payload) {
                Ok(write) => {
                    if write.key != expected_key {
                        key_overrides.insert(expected_key.to_owned(), write.key.clone());
                    }
                    stash_writes.push(write);
                }
                Err(_) => {
                    let rollback_errors = rollback_created(store, &stash_writes);
                    return stage1_or_unchanged(
                        input,
                        parsed.stage1,
                        stage1_eligible,
                        lossless_ops,
                        1 + rollback_errors,
                    );
                }
            }
        }

        let output = if key_overrides.is_empty() {
            plan.preview
        } else {
            render_stage2_with_overrides(&parsed, &plan, recovery, &key_overrides)
        };
        let mut operations = Vec::new();
        if parsed.ansi_stripped {
            operations.push(DiffOperation::TerminalCleanup);
        }
        if plan.non_folded_cropped || plan.folded_count > 0 {
            operations.push(DiffOperation::Reduction);
        }
        let lossless_fallback = stage1_eligible.then_some(DiffLosslessCandidate {
            output: parsed.stage1,
            operations: lossless_ops,
        });
        DiffOutcome {
            output,
            operations,
            recoverability: crate::Recoverability::Retrievable,
            stash_writes,
            lossless_fallback,
            metrics: DiffMetrics::default(),
        }
    }
}

/// Reduces unchanged context lines in a supported diff while preserving metadata and edits.
///
/// Strips unambiguous diff-framing ANSI SGR sequences while preserving literal
/// escape sequences inside file content and preserving valid `GIT binary patch`
/// sections verbatim. Because `render` produces no Stash recovery key, it never
/// folds files, does not apply Stage 2's Stash/recovery size gates, and returns
/// `None` when a colored Git section retains any unexplained SGR sequence after
/// outer framing cleanup (such as `+` sign-split, custom `color.diff.*`,
/// whitespace highlighting, or literal escapes inside a colored Git diff), when
/// the final hunk content line lacks a trailing newline, when the input is not
/// a supported diff, or when cropping does not shrink it.
#[must_use]
pub fn render(input: &str) -> Option<String> {
    let parsed = parse_diff(input, true)?;
    (!parsed.has_ambiguous_git_section && !parsed.has_unterminated_eof)
        .then(|| render_unfolded_cropped(&parsed, true))
        .flatten()
}

struct FoldCandidate {
    /// Byte length of the cleaned header prefix at the start of `stage1_range`.
    header_len: usize,
    crlf: bool,
    spec: fold::FoldSpec,
}

enum SegmentRender {
    /// Unfolded Stage 2 rendering is byte-identical to `&stage1[stage1_range]`.
    SameAsStage1,
    /// Uncropped section whose Stage 2 output stripped Git `+` sign-split framing.
    Stage2Cleaned(String),
    /// Context-cropped section carrying both legacy (`U=2`) and cost-optimized views.
    Cropped {
        baseline: String,
        optimized: String,
        /// Uncropped Stage 2 text when Git `+` sign-split framing was stripped,
        /// allowing Stage 2 to keep the section uncropped with zero residual SGR
        /// if context cropping does not meet its net-savings gate.
        stage2_uncropped: Option<String>,
        baseline_cost: cost::Metrics,
        optimized_cost: cost::Metrics,
        optimized_changed: bool,
    },
}

struct Segment {
    raw_range: Range<usize>,
    stage1_range: Range<usize>,
    render: SegmentRender,
    ansi_stripped: bool,
    stage2_sign_split_stripped: bool,
    unterminated_eof: bool,
    header_residual_sgr: bool,
    body_residual_sgr_stage2: bool,
    fold: Option<FoldCandidate>,
}

impl Segment {
    fn raw<'a>(&self, input: &'a str) -> &'a str {
        input.get(self.raw_range.clone()).unwrap_or("")
    }

    fn stage1<'a>(&self, stage1: &'a str) -> &'a str {
        stage1.get(self.stage1_range.clone()).unwrap_or("")
    }

    fn unfolded_uncropped<'a>(&'a self, stage1: &'a str) -> &'a str {
        match &self.render {
            SegmentRender::SameAsStage1 => self.stage1(stage1),
            SegmentRender::Stage2Cleaned(text) => text.as_str(),
            SegmentRender::Cropped {
                stage2_uncropped: Some(text),
                ..
            } => text.as_str(),
            SegmentRender::Cropped {
                stage2_uncropped: None,
                ..
            } => self.stage1(stage1),
        }
    }

    fn unfolded_baseline<'a>(&'a self, stage1: &'a str) -> &'a str {
        match &self.render {
            SegmentRender::SameAsStage1 => self.stage1(stage1),
            SegmentRender::Stage2Cleaned(text) => text.as_str(),
            SegmentRender::Cropped { baseline, .. } => baseline.as_str(),
        }
    }

    fn unfolded_optimized<'a>(&'a self, stage1: &'a str) -> &'a str {
        match &self.render {
            SegmentRender::SameAsStage1 => self.stage1(stage1),
            SegmentRender::Stage2Cleaned(text) => text.as_str(),
            SegmentRender::Cropped { optimized, .. } => optimized.as_str(),
        }
    }

    fn has_stage2_residual_sgr(&self, is_folded: bool) -> bool {
        if is_folded {
            self.header_residual_sgr
        } else {
            self.header_residual_sgr || self.body_residual_sgr_stage2
        }
    }
}

struct ParsedDiff {
    stage1: String,
    segments: Vec<Segment>,
    ansi_stripped: bool,
    has_ambiguous_git_section: bool,
    has_unterminated_eof: bool,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum NonFoldedMode {
    /// Emit non-folded sections without context cropping (Stage 1 / Stage 2 cleanup only).
    Uncropped,
    /// Emit non-folded sections using baseline fixed-context (`U=2`) cropping.
    BaselineCropped,
    /// Emit non-folded sections using cost-optimized cropping.
    OptimizedCropped,
}

struct Stage2Plan<'a> {
    folded: Vec<Option<(String, String)>>,
    folded_count: usize,
    non_folded_mode: NonFoldedMode,
    non_folded_cropped: bool,
    top_key: Option<String>,
    top_payload: Option<Cow<'a, str>>,
    preview: String,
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
    stage1: String,
    stage1_eligible: bool,
    lossless_ops: Vec<DiffOperation>,
    stash_errors: usize,
) -> DiffOutcome {
    if !stage1_eligible || lossless_ops.is_empty() {
        return unchanged_outcome(input, stash_errors);
    }
    DiffOutcome {
        output: stage1,
        operations: lossless_ops,
        recoverability: crate::Recoverability::Lossless,
        stash_writes: Vec::new(),
        lossless_fallback: None,
        metrics: DiffMetrics { stash_errors },
    }
}

fn rollback_created(store: &dyn StashStore, writes: &[StashWrite]) -> usize {
    let mut delete_errors = 0;
    for write in writes {
        if write.created && store.delete(&write.key, write.generation).is_err() {
            delete_errors += 1;
        }
    }
    delete_errors
}

fn saves_tokens_over(baseline: &str, candidate: &str, min_token_savings: usize) -> bool {
    candidate.len() < baseline.len()
        && candidate.chars().count() < baseline.chars().count()
        && estimate_tokens(baseline).saturating_sub(estimate_tokens(candidate)) >= min_token_savings
}

fn render_unfolded_cropped(parsed: &ParsedDiff, optimize: bool) -> Option<String> {
    let mut baseline_changed = false;
    let mut optimized_changed = false;
    let mut baseline_cost = cost::Metrics::measure(BASELINE_NOTICE);
    let mut optimized_cost = cost::Metrics::measure(OPTIMIZED_NOTICE);

    for seg in &parsed.segments {
        if let SegmentRender::Cropped {
            baseline_cost: b_cost,
            optimized_cost: o_cost,
            optimized_changed: o_changed,
            ..
        } = &seg.render
        {
            baseline_changed = true;
            optimized_changed |= *o_changed;
            baseline_cost = baseline_cost + *b_cost;
            optimized_cost = optimized_cost + *o_cost;
        }
    }

    let (notice, use_optimized) = if !optimize {
        if !baseline_changed {
            return None;
        }
        (BASELINE_NOTICE, false)
    } else if !optimized_changed {
        return None;
    } else if optimized_cost.no_larger_than(baseline_cost) {
        (OPTIMIZED_NOTICE, true)
    } else {
        (BASELINE_NOTICE, false)
    };

    let footer = if parsed.has_unterminated_eof {
        ""
    } else {
        "\n[End diff]"
    };
    let mut out = String::with_capacity(parsed.stage1.len() + notice.len() + footer.len() + 1);
    out.push_str(notice);
    out.push('\n');
    for seg in &parsed.segments {
        if use_optimized {
            out.push_str(seg.unfolded_optimized(&parsed.stage1));
        } else {
            out.push_str(seg.unfolded_baseline(&parsed.stage1));
        }
    }
    out.push_str(footer);
    Some(out)
}

fn build_stage2_plan<'a>(
    input: &'a str,
    parsed: &ParsedDiff,
    cleaned: &str,
    recovery: &RecoveryMethod,
) -> Option<Stage2Plan<'a>> {
    let mut folded: Vec<Option<(String, String)>> = Vec::with_capacity(parsed.segments.len());
    let mut folded_count = 0usize;

    for seg in &parsed.segments {
        let entry = seg.fold.as_ref().and_then(|candidate| {
            if seg.header_residual_sgr {
                return None;
            }
            let raw = seg.raw(input);
            let preview_key = compute_key(raw.as_bytes());
            let ending = if seg.unterminated_eof {
                ""
            } else if candidate.crlf {
                "\r\n"
            } else {
                "\n"
            };
            let stub = fold::render_stub(&candidate.spec, &preview_key, recovery, ending);
            let unfolded = seg.unfolded_optimized(&parsed.stage1);
            let unfolded_body = unfolded.get(candidate.header_len..).unwrap_or("");
            fold::saves_enough_to_fold(unfolded_body, &stub).then_some((preview_key, stub))
        });
        if entry.is_some() {
            folded_count += 1;
        }
        folded.push(entry);
    }

    // Fail open on Stage 2 if any emitted framing/body retains unexplained SGR.
    for (seg, fold_entry) in parsed.segments.iter().zip(&folded) {
        if seg.has_stage2_residual_sgr(fold_entry.is_some()) {
            return None;
        }
    }

    let mut non_folded_optimized_changed = false;
    let mut non_folded_sign_split = false;
    let mut non_folded_ansi_stripped = false;
    let mut non_folded_unterminated_eof = false;
    let mut non_folded_uncropped_cost = cost::Metrics::default();
    let mut baseline_cost = cost::Metrics::default();
    let mut optimized_cost = cost::Metrics::default();

    for (seg, fold_entry) in parsed.segments.iter().zip(&folded) {
        if fold_entry.is_some() {
            continue;
        }
        non_folded_sign_split |= seg.stage2_sign_split_stripped;
        non_folded_ansi_stripped |= seg.ansi_stripped;
        non_folded_unterminated_eof |= seg.unterminated_eof;
        non_folded_uncropped_cost = non_folded_uncropped_cost
            + cost::Metrics::measure(seg.unfolded_uncropped(&parsed.stage1));
        if let SegmentRender::Cropped {
            baseline_cost: b_cost,
            optimized_cost: o_cost,
            optimized_changed,
            ..
        } = &seg.render
        {
            non_folded_optimized_changed |= *optimized_changed;
            baseline_cost = baseline_cost + *b_cost;
            optimized_cost = optimized_cost + *o_cost;
        }
    }

    let non_folded_stage2_cleanup =
        non_folded_sign_split || (non_folded_ansi_stripped && non_folded_unterminated_eof);
    if folded_count == 0 && !non_folded_optimized_changed && !non_folded_stage2_cleanup {
        return None;
    }

    // Assemble the raw payload of non-folded sections only when Stage 2 alters
    // at least one non-folded section (cropping or Stage 2-only ANSI cleanup).
    let build_top_payload = || -> Cow<'a, str> {
        if folded_count == 0 {
            Cow::Borrowed(input)
        } else {
            let mut combined = String::new();
            for (seg, fold_entry) in parsed.segments.iter().zip(&folded) {
                if fold_entry.is_none() {
                    combined.push_str(seg.raw(input));
                }
            }
            Cow::Owned(combined)
        }
    };

    let uncropped_top = non_folded_stage2_cleanup.then(|| {
        let payload = build_top_payload();
        let key = compute_key(payload.as_bytes());
        (key, payload)
    });
    let uncropped_preview = (folded_count > 0 || non_folded_stage2_cleanup).then(|| {
        render_stage2_view(
            parsed,
            &folded,
            folded_count,
            NonFoldedMode::Uncropped,
            uncropped_top.as_ref().map(|(key, _)| key.as_str()),
            recovery,
        )
    });
    let uncropped_viable = uncropped_preview.as_deref().is_some_and(|preview| {
        saves_tokens_over(cleaned, preview, MIN_RETRIEVABLE_SAVINGS_OVER_LOSSLESS)
    });

    // Gate Stage 2 context cropping of non-folded sections on both uncropped
    // non-folded token volume (`>= STAGE2_MIN_CONTEXT_CROP_TOKENS`) and net
    // extra savings (`>= MIN_CONTEXT_CROP_SAVINGS_OVER_LOSSLESS`) over keeping
    // non-folded sections uncropped, so small/medium code diffs and marginal
    // crops alongside folded files skip context cropping with zero Stash writes.
    let non_folded_tokens = non_folded_uncropped_cost.weight.div_ceil(4);
    if non_folded_optimized_changed && non_folded_tokens >= STAGE2_MIN_CONTEXT_CROP_TOKENS {
        let (b_notice_cost, o_notice_cost) = if folded_count == 0 {
            (
                cost::Metrics::measure(BASELINE_NOTICE),
                cost::Metrics::measure(OPTIMIZED_NOTICE),
            )
        } else {
            (cost::Metrics::default(), cost::Metrics::default())
        };
        let cropped_mode =
            if (optimized_cost + o_notice_cost).no_larger_than(baseline_cost + b_notice_cost) {
                NonFoldedMode::OptimizedCropped
            } else {
                NonFoldedMode::BaselineCropped
            };
        let (top_key, top_payload) = match uncropped_top.as_ref() {
            Some((key, payload)) => (key.clone(), payload.clone()),
            None => {
                let payload = build_top_payload();
                let key = compute_key(payload.as_bytes());
                (key, payload)
            }
        };
        let cropped_preview = render_stage2_view(
            parsed,
            &folded,
            folded_count,
            cropped_mode,
            Some(top_key.as_str()),
            recovery,
        );
        let crop_baseline = if uncropped_viable {
            uncropped_preview.as_deref().unwrap_or(cleaned)
        } else {
            cleaned
        };
        if saves_tokens_over(
            crop_baseline,
            &cropped_preview,
            MIN_CONTEXT_CROP_SAVINGS_OVER_LOSSLESS,
        ) {
            return Some(Stage2Plan {
                folded,
                folded_count,
                non_folded_mode: cropped_mode,
                non_folded_cropped: true,
                top_key: Some(top_key),
                top_payload: Some(top_payload),
                preview: cropped_preview,
            });
        }
    }

    if uncropped_viable && let Some(preview) = uncropped_preview {
        let (top_key, top_payload) = match uncropped_top {
            Some((key, payload)) => (Some(key), Some(payload)),
            None => (None, None),
        };
        return Some(Stage2Plan {
            folded,
            folded_count,
            non_folded_mode: NonFoldedMode::Uncropped,
            non_folded_cropped: false,
            top_key,
            top_payload,
            preview,
        });
    }

    None
}

fn stage2_notice(
    folded_count: usize,
    non_folded_mode: NonFoldedMode,
    has_top_key: bool,
) -> Option<Cow<'static, str>> {
    if folded_count == 0 {
        return match non_folded_mode {
            NonFoldedMode::Uncropped => None,
            NonFoldedMode::BaselineCropped => Some(Cow::Borrowed(BASELINE_NOTICE)),
            NonFoldedMode::OptimizedCropped => Some(Cow::Borrowed(OPTIMIZED_NOTICE)),
        };
    }
    let noun = if folded_count == 1 {
        "large section"
    } else {
        "large sections"
    };
    if non_folded_mode != NonFoldedMode::Uncropped {
        Some(Cow::Owned(format!(
            "[Diff context reduced; {folded_count} {noun} folded. Retrieve top key for full code context or per-file key for folded sections.]"
        )))
    } else if has_top_key {
        Some(Cow::Owned(format!(
            "[{folded_count} {noun} folded; ANSI styling removed. Retrieve top key for original non-folded diff or per-file key for folded sections.]"
        )))
    } else {
        Some(Cow::Owned(format!(
            "[{folded_count} {noun} folded; retrieve per file if needed.]"
        )))
    }
}

fn render_stage2_view(
    parsed: &ParsedDiff,
    folded: &[Option<(String, String)>],
    folded_count: usize,
    non_folded_mode: NonFoldedMode,
    top_key: Option<&str>,
    recovery: &RecoveryMethod,
) -> String {
    let mut out = String::new();
    if let Some(key) = top_key {
        out.push_str(&recovery_instruction(key, recovery));
        out.push('\n');
    }
    let notice = stage2_notice(folded_count, non_folded_mode, top_key.is_some());
    let has_notice = notice.is_some();
    if let Some(notice) = notice {
        out.push_str(&notice);
        out.push('\n');
    }
    for (seg, fold_entry) in parsed.segments.iter().zip(folded) {
        if let Some((_, stub)) = fold_entry {
            if let Some(candidate) = &seg.fold {
                let stage1_sec = seg.stage1(&parsed.stage1);
                out.push_str(stage1_sec.get(..candidate.header_len).unwrap_or(""));
            }
            out.push_str(stub);
        } else {
            match non_folded_mode {
                NonFoldedMode::Uncropped => out.push_str(seg.unfolded_uncropped(&parsed.stage1)),
                NonFoldedMode::BaselineCropped => {
                    out.push_str(seg.unfolded_baseline(&parsed.stage1));
                }
                NonFoldedMode::OptimizedCropped => {
                    out.push_str(seg.unfolded_optimized(&parsed.stage1));
                }
            }
        }
    }
    if has_notice && !parsed.has_unterminated_eof {
        out.push_str("\n[End diff]");
    }
    out
}

fn render_stage2_with_overrides(
    parsed: &ParsedDiff,
    plan: &Stage2Plan<'_>,
    recovery: &RecoveryMethod,
    overrides: &HashMap<String, String>,
) -> String {
    let remapped_top = plan
        .top_key
        .as_deref()
        .map(|k| overrides.get(k).map_or(k, String::as_str));
    let remapped_folded: Vec<Option<(String, String)>> = parsed
        .segments
        .iter()
        .zip(&plan.folded)
        .map(|(seg, entry)| {
            let (old_key, old_stub) = entry.as_ref()?;
            let Some(new_key) = overrides.get(old_key) else {
                return Some((old_key.clone(), old_stub.clone()));
            };
            let candidate = seg.fold.as_ref()?;
            let ending = if seg.unterminated_eof {
                ""
            } else if candidate.crlf {
                "\r\n"
            } else {
                "\n"
            };
            let new_stub = fold::render_stub(&candidate.spec, new_key, recovery, ending);
            Some((new_key.clone(), new_stub))
        })
        .collect();
    render_stage2_view(
        parsed,
        &remapped_folded,
        plan.folded_count,
        plan.non_folded_mode,
        remapped_top,
        recovery,
    )
}

fn git_section_path(header: &str, old: &str, new: &str, mode: fold::FileMode) -> Option<Vec<u8>> {
    // Callers have checked the --- / +++ prefixes. Git appends a tab to
    // unquoted paths containing spaces; spaces themselves belong to the path.
    let old = old[4..].trim_end_matches(['\r', '\n']);
    let new = new[4..].trim_end_matches(['\r', '\n']);
    let old = old.strip_suffix('\t').unwrap_or(old);
    let new = new.strip_suffix('\t').unwrap_or(new);
    let header_paths = header
        .trim_end_matches(['\r', '\n'])
        .strip_prefix("diff --git ")?;
    let matches_header = |old: &str, new: &str| {
        header_paths
            .strip_prefix(old)
            .and_then(|rest| rest.strip_prefix(' '))
            == Some(new)
    };

    // With no prefixes, Git lists the same path twice in the diff header,
    // including when one of the file headers is /dev/null.
    let unprefixed = match mode {
        fold::FileMode::Modified if old == new => Some(old),
        fold::FileMode::New if old == "/dev/null" => Some(new),
        fold::FileMode::Deleted if new == "/dev/null" => Some(old),
        _ => None,
    };
    if let Some(path) = unprefixed
        && matches_header(path, path)
    {
        let path = decode_git_path(path)?;
        return (!path.is_empty() && !path.starts_with(b"/")).then_some(path);
    }

    match mode {
        fold::FileMode::Modified => {
            if !matches_header(old, new) {
                return None;
            }
            let (old_dec, new_dec) = (decode_git_path(old)?, decode_git_path(new)?);
            let old_rel = old_dec.strip_prefix(b"a/")?;
            let new_rel = new_dec.strip_prefix(b"b/")?;
            (!old_rel.is_empty() && old_rel == new_rel).then(|| old_rel.to_vec())
        }
        fold::FileMode::New => {
            if old != "/dev/null" {
                return None;
            }
            let expected_old = swap_git_path_side(new, 'b', 'a')?;
            if !matches_header(&expected_old, new) {
                return None;
            }
            let new_dec = decode_git_path(new)?;
            let new_rel = new_dec.strip_prefix(b"b/")?;
            (!new_rel.is_empty()).then(|| new_rel.to_vec())
        }
        fold::FileMode::Deleted => {
            if new != "/dev/null" {
                return None;
            }
            let expected_new = swap_git_path_side(old, 'a', 'b')?;
            if !matches_header(old, &expected_new) {
                return None;
            }
            let old_dec = decode_git_path(old)?;
            let old_rel = old_dec.strip_prefix(b"a/")?;
            (!old_rel.is_empty()).then(|| old_rel.to_vec())
        }
    }
}

fn swap_git_path_side(token: &str, from: char, to: char) -> Option<String> {
    if let Some(rest) = token.strip_prefix('"') {
        let after_side = rest.strip_prefix(from)?.strip_prefix('/')?;
        Some(format!("\"{to}/{after_side}"))
    } else {
        let after_side = token.strip_prefix(from)?.strip_prefix('/')?;
        Some(format!("{to}/{after_side}"))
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

struct HunkBatchResult {
    end: usize,
    render: SegmentRender,
    stage2_sign_split_stripped: bool,
    unterminated_eof: bool,
    added: usize,
    deleted: usize,
    body_lines: usize,
    first_hunk_starts_at_new_line_1: bool,
    has_generated_header: bool,
}

struct RenderState {
    line_offsets: Vec<usize>,
    stage1: String,
    segments: Vec<Segment>,
    ansi_stripped: bool,
    has_ambiguous_git_section: bool,
    has_unterminated_eof: bool,
    optimize: bool,
}

impl RenderState {
    fn new(lines: &[&str], optimize: bool, input_len: usize) -> Self {
        let mut line_offsets = Vec::with_capacity(lines.len() + 1);
        let mut offset = 0usize;
        for line in lines {
            line_offsets.push(offset);
            offset += line.len();
        }
        line_offsets.push(offset);
        Self {
            line_offsets,
            stage1: String::with_capacity(input_len),
            segments: Vec::new(),
            ansi_stripped: false,
            has_ambiguous_git_section: false,
            has_unterminated_eof: false,
            optimize,
        }
    }

    fn byte_range(&self, line_start: usize, line_end: usize) -> Range<usize> {
        let start = self.line_offsets.get(line_start).copied().unwrap_or(0);
        let end = self.line_offsets.get(line_end).copied().unwrap_or(start);
        start..end
    }

    fn push_or_coalesce_verbatim(
        &mut self,
        raw_range: Range<usize>,
        stage1_range: Range<usize>,
        was_ansi: bool,
        ambiguous: bool,
        unterminated_eof: bool,
    ) {
        if let Some(prev) = self.segments.last_mut()
            && matches!(prev.render, SegmentRender::SameAsStage1)
            && prev.fold.is_none()
            && !prev.stage2_sign_split_stripped
            && !prev.body_residual_sgr_stage2
            && prev.raw_range.end == raw_range.start
            && prev.stage1_range.end == stage1_range.start
        {
            prev.raw_range.end = raw_range.end;
            prev.stage1_range.end = stage1_range.end;
            prev.ansi_stripped |= was_ansi;
            prev.unterminated_eof |= unterminated_eof;
            prev.header_residual_sgr |= ambiguous;
            return;
        }
        self.segments.push(Segment {
            raw_range,
            stage1_range,
            render: SegmentRender::SameAsStage1,
            ansi_stripped: was_ansi,
            stage2_sign_split_stripped: false,
            unterminated_eof,
            header_residual_sgr: ambiguous,
            body_residual_sgr_stage2: false,
            fold: None,
        });
    }

    fn push_verbatim_line_segment(
        &mut self,
        line_start: usize,
        line_end: usize,
        line: &str,
        was_ansi: bool,
    ) {
        self.ansi_stripped |= was_ansi;
        let stage1_start = self.stage1.len();
        self.stage1.push_str(line);
        let stage1_end = self.stage1.len();
        self.push_or_coalesce_verbatim(
            self.byte_range(line_start, line_end),
            stage1_start..stage1_end,
            was_ansi,
            false,
            false,
        );
    }

    fn push_verbatim_cows_segment(
        &mut self,
        line_start: usize,
        line_end: usize,
        lines: &[Cow<'_, str>],
        was_ansi: bool,
        ambiguous: bool,
        unterminated_eof: bool,
    ) {
        self.ansi_stripped |= was_ansi;
        self.has_ambiguous_git_section |= ambiguous;
        self.has_unterminated_eof |= unterminated_eof;
        let stage1_start = self.stage1.len();
        for line in lines {
            self.stage1.push_str(line);
        }
        let stage1_end = self.stage1.len();
        self.push_or_coalesce_verbatim(
            self.byte_range(line_start, line_end),
            stage1_start..stage1_end,
            was_ansi,
            ambiguous,
            unterminated_eof,
        );
    }

    fn push_discarded_raw(&mut self, line_start: usize, line_end: usize) {
        let pos = self.stage1.len();
        self.segments.push(Segment {
            raw_range: self.byte_range(line_start, line_end),
            stage1_range: pos..pos,
            render: SegmentRender::SameAsStage1,
            ansi_stripped: false,
            stage2_sign_split_stripped: false,
            unterminated_eof: false,
            header_residual_sgr: false,
            body_residual_sgr_stage2: false,
            fold: None,
        });
    }

    fn finish(self) -> ParsedDiff {
        ParsedDiff {
            stage1: self.stage1,
            segments: self.segments,
            ansi_stripped: self.ansi_stripped,
            has_ambiguous_git_section: self.has_ambiguous_git_section,
            has_unterminated_eof: self.has_unterminated_eof,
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
            if line.ends_with('\n') && line.trim_end_matches(['\r', '\n']) == "GIT binary patch" {
                let meta = &header_lines[1..];
                if meta
                    .iter()
                    .any(|l| l.starts_with("--- ") || l.starts_with("+++ "))
                {
                    return None;
                }
                section_colored |= line_colored;
                header_lines.push(line);
                let (end, first, second) = fold::parse_git_binary_patch(lines, cursor + 1)?;
                let header_residual =
                    section_colored && header_lines.iter().any(|l| ansi::contains_sgr(l));
                self.ansi_stripped |= section_colored;
                self.has_ambiguous_git_section |= header_residual;
                let stage1_start = self.stage1.len();
                for hdr in &header_lines {
                    self.stage1.push_str(hdr);
                }
                let header_len = self.stage1.len() - stage1_start;
                for &raw_body in &lines[cursor + 1..end] {
                    self.stage1.push_str(raw_body);
                }
                let stage1_end = self.stage1.len();
                let crlf = header_lines[0].ends_with("\r\n");
                self.segments.push(Segment {
                    raw_range: self.byte_range(start, end),
                    stage1_range: stage1_start..stage1_end,
                    render: SegmentRender::SameAsStage1,
                    ansi_stripped: section_colored,
                    stage2_sign_split_stripped: false,
                    unterminated_eof: false,
                    header_residual_sgr: header_residual,
                    body_residual_sgr_stage2: false,
                    fold: Some(FoldCandidate {
                        header_len,
                        crlf,
                        spec: fold::FoldSpec::BinaryPatch { first, second },
                    }),
                });
                return Some(end);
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
                let ambiguous =
                    section_colored && header_lines.iter().any(|l| ansi::contains_sgr(l));
                self.push_verbatim_cows_segment(
                    start,
                    cursor + 1,
                    &header_lines,
                    section_colored,
                    ambiguous,
                    false,
                );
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
            let ambiguous = section_colored && header_lines.iter().any(|l| ansi::contains_sgr(l));
            self.push_verbatim_cows_segment(
                start,
                cursor,
                &header_lines,
                section_colored,
                ambiguous,
                false,
            );
            return Some(cursor);
        }

        if old.len() != 1 || new.len() != 1 {
            return None;
        }
        let is_submodule = parse::is_submodule_meta(meta);
        let has_new = meta.iter().any(|l| l.starts_with("new file mode "));
        let has_deleted = meta.iter().any(|l| l.starts_with("deleted file mode "));
        let has_rename_or_copy = meta
            .iter()
            .any(|l| l.starts_with("rename ") || l.starts_with("copy "));
        let file_mode = if is_submodule || has_rename_or_copy || (has_new && has_deleted) {
            None
        } else if has_new {
            Some(fold::FileMode::New)
        } else if has_deleted {
            Some(fold::FileMode::Deleted)
        } else {
            Some(fold::FileMode::Modified)
        };
        let decoded_path =
            file_mode.and_then(|mode| git_section_path(&header_lines[0], old[0], new[0], mode));
        let eligible_for_cropping =
            file_mode == Some(fold::FileMode::Modified) && decoded_path.is_some();

        let header_has_sgr = header_lines.iter().any(|l| ansi::contains_sgr(l));
        let mut residual_sgr = ResidualSgr {
            stage1: header_has_sgr,
            stage2: false,
        };
        let stage1_start = self.stage1.len();
        for hdr in &header_lines {
            self.stage1.push_str(hdr);
        }
        let header_len = self.stage1.len() - stage1_start;
        let crlf = header_lines[0].ends_with("\r\n");

        let batch = self.process_unified_hunks(
            lines,
            cursor,
            eligible_for_cropping,
            &mut section_colored,
            header,
            ansi::DiffProducer::Git,
            &mut residual_sgr,
            &header_lines,
            file_mode.is_some() && decoded_path.is_some(),
        )?;
        let stage1_end = self.stage1.len();
        self.ansi_stripped |= section_colored;
        if section_colored {
            self.has_ambiguous_git_section |= residual_sgr.stage1;
        }
        let fold = match (file_mode, decoded_path.as_deref()) {
            (Some(mode), Some(path)) => {
                let stats = fold::TextSectionStats {
                    added: batch.added,
                    deleted: batch.deleted,
                    body_lines: batch.body_lines,
                    first_hunk_starts_at_new_line_1: batch.first_hunk_starts_at_new_line_1,
                    has_generated_header: batch.has_generated_header,
                };
                fold::classify_text_section(path, mode, &stats).map(|spec| FoldCandidate {
                    header_len,
                    crlf,
                    spec,
                })
            }
            _ => None,
        };
        self.segments.push(Segment {
            raw_range: self.byte_range(start, batch.end),
            stage1_range: stage1_start..stage1_end,
            render: batch.render,
            ansi_stripped: section_colored,
            stage2_sign_split_stripped: batch.stage2_sign_split_stripped,
            unterminated_eof: batch.unterminated_eof,
            header_residual_sgr: section_colored && header_has_sgr,
            body_residual_sgr_stage2: section_colored && residual_sgr.stage2,
            fold,
        });
        Some(batch.end)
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
        let header_lines = [old, new];
        let stage1_start = self.stage1.len();
        for hdr in &header_lines {
            self.stage1.push_str(hdr);
        }
        let mut ignored_residual_sgr = ResidualSgr::default();
        let batch = self.process_unified_hunks(
            lines,
            start + 2,
            true,
            section_colored,
            header,
            ansi::DiffProducer::BareUnified,
            &mut ignored_residual_sgr,
            &header_lines,
            false,
        )?;
        let stage1_end = self.stage1.len();
        self.ansi_stripped |= *section_colored;
        self.segments.push(Segment {
            raw_range: self.byte_range(start, batch.end),
            stage1_range: stage1_start..stage1_end,
            render: batch.render,
            ansi_stripped: *section_colored,
            stage2_sign_split_stripped: batch.stage2_sign_split_stripped,
            unterminated_eof: batch.unterminated_eof,
            header_residual_sgr: false,
            body_residual_sgr_stage2: false,
            fold: None,
        });
        Some(batch.end)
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
        header_lines: &[Cow<'_, str>],
        collect_fold_stats: bool,
    ) -> Option<HunkBatchResult> {
        let mut parsed_any = false;
        let mut hunk_index = 0usize;
        let mut first_hunk_starts_at_new_line_1 = false;
        let mut total_added = 0usize;
        let mut total_deleted = 0usize;
        let mut total_body_lines = 0usize;
        let mut has_generated_header = false;

        let mut sec_baseline = String::new();
        let mut sec_optimized = String::new();
        let mut sec_stage2_uncropped = String::new();
        let mut sec_baseline_cost = cost::Metrics::default();
        let mut sec_optimized_cost = cost::Metrics::default();
        let mut sec_baseline_changed = false;
        let mut sec_optimized_changed = false;
        let mut sec_sign_split_stripped = false;
        let mut sec_unterminated_eof = false;
        let mut initialized_crop_buffers = false;
        let mut initialized_uncropped = false;

        // Materialize section-level baseline/optimized buffers lazily once a
        // hunk actually crops or strips Stage 2 sign-splits, avoiding extra
        // copies of large unmodified lockfile/generated sections.
        let stage1_hunks_start = self.stage1.len();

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
            if hunk_index == 0 {
                first_hunk_starts_at_new_line_1 = new_start == 1 && new_count > 0;
            }
            let collect_top_lines =
                collect_fold_stats && hunk_index == 0 && first_hunk_starts_at_new_line_1;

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
                    sec_unterminated_eof = true;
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

            let stage1_before_this_hunk = self.stage1.len();
            // Stage 1 always retains the complete outer-framing-cleaned hunk verbatim.
            for line in &hunk_lines {
                self.stage1.push_str(line);
            }

            // Stage 2 (retrievable, with the untouched original stashed) may also
            // strip Git's default `+` sign-split framing when every non-empty colored
            // `+` line in this hunk uses `<open>+<reset><open>`.
            let mut hunk_sign_split_stripped = false;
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
                        hunk_sign_split_stripped = true;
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
            sec_sign_split_stripped |= hunk_sign_split_stripped;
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

            if collect_fold_stats {
                total_body_lines += units.len();
                for unit in &units {
                    match unit.kind {
                        cost::LineKind::Added => total_added += 1,
                        cost::LineKind::Deleted => total_deleted += 1,
                        cost::LineKind::Context => {}
                    }
                }
                if collect_top_lines {
                    has_generated_header = fold::has_generated_header(
                        units
                            .iter()
                            .filter(|unit| unit.kind != cost::LineKind::Deleted)
                            .take(fold::GENERATED_HEADER_SCAN_LINES)
                            .map(|unit| {
                                let trimmed = hunk_strs[unit.start].trim_end_matches(['\r', '\n']);
                                trimmed
                                    .strip_prefix('+')
                                    .or_else(|| trimmed.strip_prefix(' '))
                                    .unwrap_or(trimmed)
                            }),
                    );
                }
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
            let hunk_will_crop = eligible && !keep.iter().all(|v| *v);
            if !initialized_crop_buffers && hunk_will_crop {
                if initialized_uncropped {
                    sec_baseline.push_str(&sec_stage2_uncropped);
                    sec_optimized.push_str(&sec_stage2_uncropped);
                } else {
                    for hdr in header_lines {
                        sec_baseline.push_str(hdr);
                        sec_optimized.push_str(hdr);
                    }
                    if let Some(prev_hunks) =
                        self.stage1.get(stage1_hunks_start..stage1_before_this_hunk)
                    {
                        sec_baseline.push_str(prev_hunks);
                        sec_optimized.push_str(prev_hunks);
                    }
                }
                initialized_crop_buffers = true;
            }
            if !initialized_uncropped && hunk_sign_split_stripped {
                for hdr in header_lines {
                    sec_stage2_uncropped.push_str(hdr);
                }
                if let Some(prev_hunks) =
                    self.stage1.get(stage1_hunks_start..stage1_before_this_hunk)
                {
                    sec_stage2_uncropped.push_str(prev_hunks);
                }
                initialized_uncropped = true;
            }
            if initialized_uncropped {
                for line in &hunk_strs {
                    sec_stage2_uncropped.push_str(line);
                }
            }
            if !hunk_will_crop {
                if initialized_crop_buffers {
                    for line in &hunk_strs {
                        sec_baseline.push_str(line);
                        sec_optimized.push_str(line);
                    }
                }
                hunk_index += 1;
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
            sec_baseline.push_str(&legacy);
            sec_baseline_cost = sec_baseline_cost + legacy_cost;
            sec_baseline_changed = true;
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
                sec_optimized_changed |= selected != original;
                sec_optimized.push_str(selected);
                sec_optimized_cost = sec_optimized_cost + selected_cost;
            }
            hunk_index += 1;
        }
        if !parsed_any {
            return None;
        }
        let render = if sec_baseline_changed {
            SegmentRender::Cropped {
                baseline: sec_baseline,
                optimized: sec_optimized,
                stage2_uncropped: initialized_uncropped.then_some(sec_stage2_uncropped),
                baseline_cost: sec_baseline_cost,
                optimized_cost: sec_optimized_cost,
                optimized_changed: sec_optimized_changed,
            }
        } else if initialized_uncropped {
            SegmentRender::Stage2Cleaned(sec_stage2_uncropped)
        } else {
            SegmentRender::SameAsStage1
        };
        Some(HunkBatchResult {
            end: cursor,
            render,
            stage2_sign_split_stripped: sec_sign_split_stripped,
            unterminated_eof: sec_unterminated_eof,
            added: total_added,
            deleted: total_deleted,
            body_lines: total_body_lines,
            first_hunk_starts_at_new_line_1,
            has_generated_header,
        })
    }
}

fn parse_diff(input: &str, optimize: bool) -> Option<ParsedDiff> {
    let lines: Vec<_> = input.split_inclusive('\n').collect();
    let first = *lines.first()?;
    let header = HUNK_HEADER.as_ref().ok()?;
    let mut state = RenderState::new(&lines, optimize, input.len());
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
            state.push_verbatim_cows_segment(
                cursor,
                combined.end,
                &combined.lines,
                combined.had_ansi,
                combined.ambiguous,
                combined.has_unterminated_eof,
            );
            cursor = combined.end;
            has_diff_section = true;
        } else if parse::is_submodule_notice(line) {
            let (cleaned, had_ansi) = ansi::clean_framing_line(line);
            state.push_verbatim_line_segment(cursor, cursor + 1, &cleaned, had_ansi);
            cursor += 1;
        } else if let Some((end, cleaned, had_ansi)) = parse::parse_git_preamble(lines, cursor) {
            saw_format_patch |= stripped.starts_with("From ");
            state.push_verbatim_cows_segment(cursor, end, &cleaned, had_ansi, false, false);
            cursor = end;
        } else if saw_format_patch
            && let Some((end, cleaned, had_ansi)) = parse::parse_format_patch_footer(lines, cursor)
        {
            state.push_verbatim_cows_segment(cursor, end, &cleaned, had_ansi, false, false);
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
                let blanks: Vec<Cow<'_, str>> = lines[cursor..next]
                    .iter()
                    .copied()
                    .map(Cow::Borrowed)
                    .collect();
                state.push_verbatim_cows_segment(cursor, next, &blanks, false, false, false);
                cursor = next;
            } else {
                return None;
            }
        } else if cursor + 1 == lines.len() && state.ansi_stripped && ansi::is_bare_reset(line) {
            state.push_discarded_raw(cursor, cursor + 1);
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
                state.push_verbatim_cows_segment(
                    cursor,
                    cursor + 2,
                    &[cmd_cleaned, bin_cleaned],
                    cmd_colored || bin_colored,
                    false,
                    false,
                );
                any_section_colored |= cmd_colored || bin_colored;
                cursor += 2;
            } else if next.ends_with('\n') && ansi::strip_leading_sgr(next).starts_with("--- ") {
                state.push_verbatim_line_segment(cursor, cursor + 1, &cmd_cleaned, cmd_colored);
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
            state.push_verbatim_line_segment(cursor, cursor + 1, &note_cleaned, note_colored);
            any_section_colored |= note_colored;
            cursor += 1;
        } else if line.ends_with('\n') && ansi::strip_leading_sgr(line).starts_with("--- ") {
            cursor =
                state.process_bare_unified_file(lines, cursor, header, &mut section_colored)?;
            any_section_colored |= section_colored;
            has_diff_section = true;
        } else if cursor + 1 == lines.len() && any_section_colored && ansi::is_bare_reset(line) {
            // BSD `diff -u --color=always` terminates with a trailing reset after the final `\n`.
            state.push_discarded_raw(cursor, cursor + 1);
            cursor += 1;
        } else {
            return None;
        }
    }
    has_diff_section.then_some(())
}

#[cfg(test)]
fn render_impl(input: &str, optimize: bool) -> Option<String> {
    let parsed = parse_diff(input, optimize)?;
    render_unfolded_cropped(&parsed, optimize)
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

    #[test]
    fn coalesces_consecutive_bare_diff_only_in_verbatim_segments() {
        let mut input = String::from("--- a/app.rs\n+++ b/app.rs\n@@ -1,12 +1,12 @@\n");
        for i in 1..=10 {
            input.push_str(&format!(" ctx_{i:02}\n"));
        }
        input.push_str("-old\n+new\n tail\n");
        for i in 0..500 {
            input.push_str(&format!("Only in dir_a: file_{i:04}.txt\n"));
        }
        let parsed = parse_diff(&input, true).unwrap();
        // 1 cropped file segment + 1 coalesced verbatim segment for all 500 `Only in` lines.
        assert_eq!(parsed.segments.len(), 2);
        assert_eq!(parsed.stage1, input);
    }
}
