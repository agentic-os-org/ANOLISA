//! Lossless-safe detection and passing-run compaction for Vitest test output.
//!
//! Recognizes Vitest banners (`RUN  v...`), spec/test rows, failure reports,
//! stdio headers, and summary footers without false-matching Jest, Pytest, or
//! generic logs. Long runs of passing/skipped Vitest specs are marked as
//! Stash-recoverable routine lines while every failure, assertion, diff, stack
//! frame, warning, `stderr |`/`stdout |` block, summary footer, and unknown
//! line stays verbatim.

use std::collections::HashSet;

use super::classify::is_failure_mode_anchor;
use super::scope::{self, MAX_LINE_BYTES, complete, plain, valid_line};
use super::{BuildLogMode, LineRole, RoutineFamily};

const MAX_FILE_INDENT: usize = 2;
const MAX_VERBOSE_INDENT: usize = 16;

pub(super) struct Plan {
    pub roles: Vec<LineRole>,
    pub run_starts: HashSet<usize>,
}

impl Plan {
    fn opaque(line_count: usize) -> Self {
        Self {
            roles: vec![LineRole::Unknown; line_count],
            run_starts: HashSet::new(),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Section {
    Normal,
    Stdio,
    FailedFile,
    FailureReport,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PassingKind {
    File,
    Verbose,
}

/// Detects a Vitest test log from a bounded head-and-tail sample.
pub(super) fn detect(sample: &[String]) -> bool {
    scope::detect_sampled(
        sample,
        |head| scope::skip_leading_preambles(head, is_static_preamble),
        is_log_head,
        has_strong_evidence,
    )
}

/// Classifies Vitest lines into Stash-recoverable passing runs and verbatim
/// diagnostics, stdio blocks, failure reports, and summary footers.
pub(super) fn plan(lines: &[&str], mode: BuildLogMode) -> Plan {
    let mut plan = Plan::opaque(lines.len());
    let mut open_fence = None;
    let mut section = Section::Normal;
    let mut seen_vitest_context = false;
    let mut previous_passing_kind: Option<PassingKind> = None;

    for (index, raw) in lines.iter().enumerate() {
        let raw_body = raw.strip_suffix('\n').unwrap_or(raw);
        if scope::step_fence(&mut open_fence, raw_body) {
            previous_passing_kind = None;
            continue;
        }
        let Some(line) = complete(raw) else {
            previous_passing_kind = None;
            continue;
        };
        if !plain(line) {
            previous_passing_kind = None;
            continue;
        }

        let trimmed = line.trim();

        match section {
            Section::FailureReport => {
                if is_unindented_summary_footer(line, trimmed) {
                    section = Section::Normal;
                    plan.roles[index] = LineRole::Summary;
                    seen_vitest_context = true;
                } else if is_run_banner(trimmed) {
                    section = Section::Normal;
                    plan.roles[index] = LineRole::Phase;
                    seen_vitest_context = true;
                } else {
                    plan.roles[index] = LineRole::Diagnostic;
                }
                previous_passing_kind = None;
                continue;
            }
            Section::Stdio | Section::FailedFile | Section::Normal => {}
        }

        if trimmed.is_empty() {
            if !matches!(section, Section::Stdio | Section::FailedFile) {
                section = Section::Normal;
            }
            plan.roles[index] = LineRole::Unknown;
            previous_passing_kind = None;
            continue;
        }
        if is_failure_banner(trimmed) || is_fail_header(trimmed) {
            section = Section::FailureReport;
            plan.roles[index] = LineRole::Diagnostic;
            previous_passing_kind = None;
            continue;
        }
        if is_stdio_header(trimmed) {
            section = Section::Stdio;
            plan.roles[index] = LineRole::Diagnostic;
            previous_passing_kind = None;
            continue;
        }
        let failing_file_boundary = if section == Section::Stdio {
            is_counted_failing_file_row(line)
        } else {
            is_failing_file_row(line)
        };
        if failing_file_boundary {
            section = Section::FailedFile;
            plan.roles[index] = LineRole::Diagnostic;
            seen_vitest_context = true;
            previous_passing_kind = None;
            continue;
        }
        if is_run_banner(trimmed) {
            section = Section::Normal;
            plan.roles[index] = LineRole::Phase;
            seen_vitest_context = true;
            previous_passing_kind = None;
            continue;
        }
        let summary_boundary = if matches!(section, Section::Stdio | Section::FailedFile) {
            is_unindented_summary_footer(line, trimmed)
        } else {
            is_summary_footer(trimmed)
        };
        if summary_boundary {
            section = Section::Normal;
            plan.roles[index] = LineRole::Summary;
            seen_vitest_context = true;
            previous_passing_kind = None;
            continue;
        }

        if section == Section::Stdio {
            plan.roles[index] = LineRole::Diagnostic;
            previous_passing_kind = None;
            continue;
        }
        if section == Section::FailedFile {
            if parse_passing_file_row(line).is_some() {
                section = Section::Normal;
            } else {
                plan.roles[index] = LineRole::Diagnostic;
                previous_passing_kind = None;
                continue;
            }
        }

        if is_explicit_diagnostic(trimmed, mode) {
            plan.roles[index] = LineRole::Diagnostic;
            previous_passing_kind = None;
            continue;
        }
        if is_phase_line(trimmed) {
            plan.roles[index] = LineRole::Phase;
            previous_passing_kind = None;
            continue;
        }

        let passing = parse_passing_file_row(line)
            .or_else(|| parse_verbose_passing_row(line, seen_vitest_context));
        if let Some(kind) = passing {
            if mode == BuildLogMode::DiagnosticFailure && has_failure_mode_fact_risk(trimmed) {
                plan.roles[index] = LineRole::Diagnostic;
                previous_passing_kind = None;
                continue;
            }
            if previous_passing_kind.is_some_and(|prev| prev != kind) {
                plan.run_starts.insert(index);
            }
            plan.roles[index] = LineRole::Routine(RoutineFamily::VitestPass);
            seen_vitest_context = true;
            previous_passing_kind = Some(kind);
            continue;
        }

        plan.roles[index] = LineRole::Unknown;
        previous_passing_kind = None;
    }

    plan
}

/// Prevents Vitest spec rows from falsely contributing weak Jest evidence when
/// a Vitest snippet is embedded inside Markdown fences or prose.
pub(super) fn is_vitest_spec_line(line: &str) -> bool {
    parse_passing_file_row(line).is_some()
        || parse_verbose_passing_row(line, false).is_some()
        || line
            .strip_prefix("✓ ")
            .or_else(|| line.strip_prefix("↓ "))
            .and_then(|rest| rest.rsplit_once(' '))
            .is_some_and(|(title, dur)| !title.trim().is_empty() && is_vitest_duration(dur))
}

fn leading_spaces(line: &str) -> usize {
    line.bytes().take_while(|&b| b == b' ').count()
}

fn is_static_preamble(line: &str) -> bool {
    if !valid_line(line) {
        return false;
    }
    let trimmed = line.trim();
    line.starts_with("$ ")
        || line.starts_with("> ")
        || scope::is_exit_anchor(trimmed)
        || scope::is_xtrace(
            line,
            &[
                "vitest", "npx", "pnpm", "yarn", "npm", "bun", "bunx", "node",
            ],
        )
}

fn is_log_head(line: &str) -> bool {
    if !valid_line(line) {
        return false;
    }
    let trimmed = line.trim();
    is_run_banner(trimmed)
        || parse_passing_file_row(line).is_some()
        || parse_verbose_passing_row(line, false).is_some()
        || is_failing_file_row(line)
        || is_stdio_header(trimmed)
        || is_failure_banner(trimmed)
        || is_fail_header(trimmed)
        || is_test_files_summary(trimmed)
}

fn has_strong_evidence(run: &[String]) -> bool {
    let mut has_banner = false;
    let mut has_test_files = false;
    let mut has_tests_summary = false;
    let mut has_detailed_duration = false;
    let mut has_failure_banner = false;
    let mut file_rows = 0usize;
    let mut verbose_rows = 0usize;

    for line in run {
        if !valid_line(line) {
            continue;
        }
        let trimmed = line.trim();
        has_banner |= is_run_banner(trimmed);
        has_test_files |= is_test_files_summary(trimmed);
        has_tests_summary |= is_tests_summary(trimmed);
        has_detailed_duration |= is_detailed_duration_summary(trimmed);
        has_failure_banner |= is_failure_banner(trimmed);
        if parse_passing_file_row(line).is_some() || is_counted_failing_file_row(line) {
            file_rows += 1;
        } else if parse_verbose_passing_row(line, false).is_some() {
            verbose_rows += 1;
        }
    }

    let has_any_row = file_rows > 0 || verbose_rows > 0;
    let has_any_summary = has_test_files || has_tests_summary || has_detailed_duration;
    (has_banner && (has_any_row || has_any_summary || has_failure_banner))
        || (has_test_files && (has_tests_summary || has_detailed_duration || has_any_row))
        || (has_detailed_duration && (has_tests_summary || has_any_row))
        || file_rows >= 2
}

fn is_run_banner(trimmed: &str) -> bool {
    if trimmed.len() > MAX_LINE_BYTES {
        return false;
    }
    let Some(rest) = trimmed
        .strip_prefix("RUN  v")
        .or_else(|| trimmed.strip_prefix("DEV  v"))
    else {
        return false;
    };
    let (version, tail) = rest
        .split_once(char::is_whitespace)
        .map_or((rest, ""), |(ver, tail)| (ver, tail.trim()));
    valid_semver(version) && (tail.is_empty() || !tail.contains('\0'))
}

fn is_phase_line(trimmed: &str) -> bool {
    trimmed.starts_with("$ ")
        || trimmed.starts_with("> ")
        || trimmed.starts_with("Coverage enabled with ")
        || trimmed.starts_with("Browser runner started")
        || trimmed.starts_with("Rerunning ")
        || trimmed == "Waiting for file changes..."
}

fn is_stdio_header(trimmed: &str) -> bool {
    trimmed
        .strip_prefix("stderr | ")
        .or_else(|| trimmed.strip_prefix("stdout | "))
        .is_some_and(|rest| !rest.trim().is_empty())
}

fn is_failure_banner(trimmed: &str) -> bool {
    trimmed.starts_with("⎯⎯⎯")
        && (trimmed.contains("Failed")
            || trimmed.contains("Unhandled")
            || trimmed.contains("Error"))
}

fn is_fail_header(trimmed: &str) -> bool {
    let Some(rest) = trimmed.strip_prefix("FAIL  ") else {
        return false;
    };
    let body = rest.trim_start();
    !body.is_empty() && (body.contains(" > ") || body.contains(" [ "))
}

fn is_explicit_diagnostic(trimmed: &str, mode: BuildLogMode) -> bool {
    trimmed.starts_with('×')
        || trimmed.starts_with('✕')
        || trimmed.starts_with('✗')
        || trimmed.starts_with('❯')
        || trimmed.starts_with('→')
        || trimmed.starts_with("FAIL ")
        || trimmed.starts_with("⎯⎯⎯")
        || trimmed == "- Expected"
        || trimmed == "+ Received"
        || trimmed.starts_with("AssertionError")
        || trimmed.starts_with("Serialized Error:")
        || trimmed.starts_with("Error:")
        || trimmed.starts_with("TypeError:")
        || trimmed.starts_with("ReferenceError:")
        || trimmed.starts_with("SyntaxError:")
        || trimmed.starts_with("RangeError:")
        || trimmed.starts_with("WARN ")
        || trimmed.starts_with("Warning:")
        || trimmed.starts_with("DEPRECATED")
        || (mode == BuildLogMode::DiagnosticFailure && is_failure_mode_anchor(trimmed))
}

fn is_counted_failing_file_row(line: &str) -> bool {
    if !valid_line(line) {
        return false;
    }
    let indent = leading_spaces(line);
    if indent > MAX_FILE_INDENT {
        return false;
    }
    let rest = &line[indent..];
    let Some(after_icon) = rest.strip_prefix("❯ ").or_else(|| rest.strip_prefix("× ")) else {
        return false;
    };
    let body = strip_project_tag(after_icon);
    split_file_row_counts(body).is_some_and(|(path_part, counts)| {
        is_plausible_counted_test_path(path_part) && counts_mention_test_total(counts)
    })
}

fn is_uncounted_suite_error_row(line: &str) -> bool {
    if !valid_line(line) {
        return false;
    }
    let indent = leading_spaces(line);
    if indent > MAX_FILE_INDENT {
        return false;
    }
    let rest = &line[indent..];
    let Some(after_icon) = rest.strip_prefix("❯ ") else {
        return false;
    };
    let body = strip_project_tag(after_icon).trim_end();
    is_plausible_test_path(body)
}

fn is_failing_file_row(line: &str) -> bool {
    is_counted_failing_file_row(line) || is_uncounted_suite_error_row(line)
}

fn parse_passing_file_row(line: &str) -> Option<PassingKind> {
    if !valid_line(line) {
        return None;
    }
    let indent = leading_spaces(line);
    if indent > MAX_FILE_INDENT {
        return None;
    }
    let rest = &line[indent..];
    let after_icon = rest
        .strip_prefix("✓ ")
        .or_else(|| rest.strip_prefix("↓ "))?;
    let body = strip_project_tag(after_icon);
    let (path_part, counts_str) = split_file_row_counts(body)?;
    if !is_plausible_counted_test_path(path_part) || !is_passing_counts(counts_str) {
        return None;
    }
    Some(PassingKind::File)
}

fn parse_verbose_passing_row(line: &str, allow_indented_tree: bool) -> Option<PassingKind> {
    if !valid_line(line) {
        return None;
    }
    let indent = leading_spaces(line);
    if indent > MAX_VERBOSE_INDENT {
        return None;
    }
    let rest = &line[indent..];
    let after_icon = rest
        .strip_prefix("✓ ")
        .or_else(|| rest.strip_prefix("↓ "))?;
    let body = strip_project_tag(after_icon);
    if indent <= MAX_FILE_INDENT
        && let Some((path_part, test_part)) = body.split_once(" > ")
        && is_plausible_test_path(path_part.trim_end())
        && !test_part.trim().is_empty()
    {
        return Some(PassingKind::Verbose);
    }
    if allow_indented_tree && indent >= 2 && !body.trim().is_empty() {
        return Some(PassingKind::Verbose);
    }
    None
}

fn is_valid_project_tag(tag: &str) -> bool {
    const MAX_PROJECT_TAG_BYTES: usize = 64;
    !tag.is_empty()
        && tag.len() <= MAX_PROJECT_TAG_BYTES
        && !tag.trim().is_empty()
        && !tag.chars().any(char::is_control)
        && !tag.contains(['|', '[', ']'])
}

fn strip_project_tag(rest: &str) -> &str {
    if let Some(after_bar) = rest.strip_prefix('|')
        && let Some((tag, tail)) = after_bar.split_once("| ")
        && is_valid_project_tag(tag)
    {
        return tail;
    }
    if let Some(after_bracket) = rest.strip_prefix('[')
        && let Some((tag, tail)) = after_bracket.split_once("] ")
        && is_valid_project_tag(tag)
    {
        return tail;
    }
    rest
}

fn split_file_row_counts(body: &str) -> Option<(&str, &str)> {
    let before_duration = if body.ends_with(')') {
        body
    } else {
        let (head, dur) = body.rsplit_once(' ')?;
        if !is_vitest_duration(dur) {
            return None;
        }
        head.trim_end_matches(' ')
    };
    let inner = before_duration.strip_suffix(')')?;
    let (path_part, counts) = inner.rsplit_once(" (")?;
    let path = path_part.trim_end_matches(' ');
    (!path.is_empty() && !counts.is_empty()).then_some((path, counts))
}

fn is_passing_counts(counts: &str) -> bool {
    let mut parts = counts.split(" | ");
    let Some(first) = parts.next() else {
        return false;
    };
    let Some((num, unit)) = first.split_once(' ') else {
        return false;
    };
    if !is_positive_count(num) || !matches!(unit, "test" | "tests") {
        return false;
    }
    parts.all(|segment| {
        segment
            .split_once(' ')
            .is_some_and(|(n, label)| is_positive_count(n) && matches!(label, "skipped" | "todo"))
    })
}

fn counts_mention_test_total(counts: &str) -> bool {
    counts
        .split(" | ")
        .next()
        .and_then(|first| first.split_once(' '))
        .is_some_and(|(n, unit)| is_count(n) && matches!(unit, "test" | "tests"))
}

fn is_unindented_summary_footer(line: &str, trimmed: &str) -> bool {
    leading_spaces(line) <= 1 && is_summary_footer(trimmed)
}

fn is_summary_footer(trimmed: &str) -> bool {
    is_test_files_summary(trimmed)
        || is_tests_summary(trimmed)
        || is_snapshots_summary(trimmed)
        || is_errors_summary(trimmed)
        || is_start_at_summary(trimmed)
        || is_duration_summary(trimmed)
        || is_transform_summary(trimmed)
        || scope::is_exit_anchor(trimmed)
}

fn is_test_files_summary(trimmed: &str) -> bool {
    trimmed
        .strip_prefix("Test Files  ")
        .is_some_and(|rest| is_summary_counts(rest.trim_start()))
}

fn is_tests_summary(trimmed: &str) -> bool {
    trimmed
        .strip_prefix("Tests  ")
        .is_some_and(|rest| is_summary_counts(rest.trim_start()))
}

fn is_snapshots_summary(trimmed: &str) -> bool {
    trimmed
        .strip_prefix("Snapshots  ")
        .is_some_and(|rest| is_summary_counts(rest.trim_start()))
}

fn is_errors_summary(trimmed: &str) -> bool {
    trimmed
        .strip_prefix("Errors  ")
        .and_then(|rest| rest.trim_start().split_once(' '))
        .is_some_and(|(n, label)| is_positive_count(n) && matches!(label, "error" | "errors"))
}

fn is_start_at_summary(trimmed: &str) -> bool {
    let Some(time) = trimmed.strip_prefix("Start at  ").map(str::trim_start) else {
        return false;
    };
    let mut parts = time.split(':');
    parts
        .next()
        .is_some_and(|h| h.len() == 2 && h.bytes().all(|b| b.is_ascii_digit()))
        && parts
            .next()
            .is_some_and(|m| m.len() == 2 && m.bytes().all(|b| b.is_ascii_digit()))
        && parts
            .next()
            .is_some_and(|s| s.len() == 2 && s.bytes().all(|b| b.is_ascii_digit()))
        && parts.next().is_none()
}

fn is_duration_summary(trimmed: &str) -> bool {
    let Some(rest) = trimmed.strip_prefix("Duration  ").map(str::trim_start) else {
        return false;
    };
    let (dur, detail) = rest
        .split_once(" (")
        .map_or((rest, None), |(d, detail)| (d.trim_end(), Some(detail)));
    is_vitest_duration(dur) && detail.is_none_or(|d| d.ends_with(')'))
}

fn is_detailed_duration_summary(trimmed: &str) -> bool {
    is_duration_summary(trimmed) && trimmed.contains("(transform ")
}

fn is_transform_summary(trimmed: &str) -> bool {
    let Some(rest) = trimmed.strip_prefix("Transform  ").map(str::trim_start) else {
        return false;
    };
    let dur = rest.split_whitespace().next().unwrap_or("");
    is_vitest_duration(dur)
}

fn is_summary_counts(rest: &str) -> bool {
    if rest == "no tests" {
        return true;
    }
    let body = if let Some(stripped) = rest.strip_suffix(')') {
        let Some((head, total)) = stripped.rsplit_once(" (") else {
            return false;
        };
        if !is_count(total) {
            return false;
        }
        head
    } else {
        rest
    };
    let mut saw_segment = false;
    for segment in body.split(" | ") {
        let Some((num, label)) = segment.trim().split_once(' ') else {
            return false;
        };
        if !is_count(num)
            || !matches!(
                label,
                "passed"
                    | "failed"
                    | "skipped"
                    | "todo"
                    | "errors"
                    | "error"
                    | "unmatched"
                    | "obsolete"
                    | "written"
                    | "updated"
                    | "unchecked"
                    | "total"
            )
        {
            return false;
        }
        saw_segment = true;
    }
    saw_segment
}

fn is_plausible_test_path(path: &str) -> bool {
    !path.is_empty()
        && !path.contains(" > ")
        && !path.chars().any(char::is_whitespace)
        && (path.contains('.') || path.contains('/') || path.contains('\\'))
}

fn is_plausible_counted_test_path(path: &str) -> bool {
    if path.is_empty()
        || path.contains(" > ")
        || path.starts_with(' ')
        || path.ends_with(' ')
        || path.contains('|')
        || (path.starts_with('[') && path.contains("] "))
        || path
            .chars()
            .any(|ch| ch.is_control() || (ch.is_whitespace() && ch != ' '))
    {
        return false;
    }
    if path.contains('/') || path.contains('\\') {
        return true;
    }
    path.rsplit_once('.').is_some_and(|(stem, ext)| {
        !stem.is_empty() && !ext.is_empty() && ext.bytes().all(|b| b.is_ascii_alphanumeric())
    })
}

fn is_vitest_duration(token: &str) -> bool {
    let seconds_part = if let Some((mins, rest)) = token.split_once("m ") {
        if !is_count(mins) {
            return false;
        }
        rest
    } else {
        token
    };
    let number = seconds_part
        .strip_suffix("ms")
        .or_else(|| seconds_part.strip_suffix('s'));
    let Some(number) = number else {
        return false;
    };
    let mut parts = number.split('.');
    parts.next().is_some_and(is_count)
        && parts.next().is_none_or(is_count)
        && parts.next().is_none()
}

fn is_count(value: &str) -> bool {
    !value.is_empty() && value.len() <= 12 && value.bytes().all(|b| b.is_ascii_digit())
}

fn is_positive_count(value: &str) -> bool {
    is_count(value) && value.bytes().any(|b| b != b'0')
}

fn valid_semver(version: &str) -> bool {
    let (release, build) = version
        .split_once('+')
        .map_or((version, None), |(rel, bld)| (rel, Some(bld)));
    let (base, prerelease) = release
        .split_once('-')
        .map_or((release, None), |(b, pre)| (b, Some(pre)));
    let mut numbers = base.split('.');
    for _ in 0..3 {
        if !numbers
            .next()
            .is_some_and(|n| is_count(n) && (n.len() == 1 || !n.starts_with('0')))
        {
            return false;
        }
    }
    if numbers.next().is_some() {
        return false;
    }
    let valid_ident = |value: &str| {
        !value.is_empty()
            && value.split('.').all(|part| {
                !part.is_empty() && part.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
            })
    };
    build.is_none_or(valid_ident) && prerelease.is_none_or(valid_ident)
}

/// Guards verbose passing test descriptions in `DiagnosticFailure` mode so lines
/// containing error/exception/location patterns that `FactInvariantGuard` tracks
/// are never omitted.
fn has_failure_mode_fact_risk(trimmed: &str) -> bool {
    if trimmed.contains("AssertionError")
        || trimmed.contains("panicked at ")
        || trimmed.contains("error[E")
        || trimmed.contains("error TS")
        || trimmed.contains("FAIL ")
        || trimmed.contains("--- FAIL: ")
        || trimmed.contains("FAILED ")
        || trimmed.contains(" ... FAILED")
        || trimmed.contains(" stdout ----")
        || trimmed.contains("***Failed")
        || trimmed.contains("***Timeout")
        || trimmed.contains("Error:")
        || trimmed.contains("Exception:")
    {
        return true;
    }
    let bytes = trimmed.as_bytes();
    for (idx, &byte) in bytes.iter().enumerate() {
        if byte == b':' && idx > 0 && bytes[idx + 1..].first().is_some_and(u8::is_ascii_digit) {
            return true;
        }
    }
    false
}
