//! Structural references for diagnostics echoed by the MSBuild console logger.

use std::collections::HashMap;
use std::ops::Range;
use std::sync::LazyLock;

use regex::Regex;

use super::{
    LayoutEdit, saves_both,
    scope::{MAX_EDITS, is_exit_anchor, is_fence_line},
};

const REPEAT_PREFIX: &str = "[MSBuild repeats diagnostic lines ";

#[derive(Clone, Copy, PartialEq, Eq)]
enum Severity {
    Warning,
    Error,
}

struct Footer {
    start: usize,
    warnings: usize,
    errors: usize,
}

struct Echo {
    line: usize,
    earlier: usize,
    indent: usize,
}

// Match only the logger's records. A host may append one exit status with
// blank padding. The renderer still receives the full input, including that tail.
fn logger_output<T: AsRef<str>>(lines: &[T]) -> &[T] {
    let mut tail = lines
        .iter()
        .enumerate()
        .rev()
        .map(|(index, line)| (index, line.as_ref().trim()))
        .filter(|(_, line)| !line.is_empty());
    match tail.next() {
        Some((_, last)) if is_exit_anchor(last) => {
            let end = tail.next().map_or(0, |(index, _)| index + 1);
            &lines[..end]
        }
        Some((end, _)) => &lines[..=end],
        None => &[],
    }
}

// A host can echo the command before the logger's two minimal runs.
// Keep the row in the original line array so edit indices remain absolute.
fn is_command(line: &str) -> bool {
    let Some(command) = ["$ ", "+ ", "++ "]
        .into_iter()
        .find_map(|prefix| line.strip_prefix(prefix))
    else {
        return false;
    };
    let mut words = command.split_ascii_whitespace();
    let Some(program) = words.next() else {
        return false;
    };
    program.eq_ignore_ascii_case("msbuild")
        || program.eq_ignore_ascii_case("msbuild.exe")
        || (program.eq_ignore_ascii_case("dotnet")
            && words
                .next()
                .is_some_and(|arg| arg.eq_ignore_ascii_case("msbuild")))
}

pub(super) fn detect(sample: &[String]) -> bool {
    let sample = logger_output(sample);
    let start = usize::from(sample.first().is_some_and(|line| is_command(line)));
    let sample = &sample[start..];
    let mut saw_diagnostic = false;
    let mut saw_summary = false;
    let mut saw_repeat = false;
    let mut diagnostics_only = true;
    for line in sample.iter().map(|line| line.trim()) {
        if line.is_empty() || line == "\0" {
            continue;
        }
        if diagnostic(line).is_some() {
            saw_diagnostic = true;
        } else {
            saw_summary |= summary_status(line);
            saw_repeat |= line.starts_with(REPEAT_PREFIX);
            diagnostics_only = diagnostics_only && literal_diagnostic(line).is_some();
        }
    }
    if !saw_diagnostic {
        return false;
    }
    if saw_summary || saw_repeat || diagnostics_only {
        return true;
    }

    // The status or separator can be outside both sample windows. Only use
    // the contiguous tail as a routing hint. The planner checks the full log.
    if let Some(gap) = sample.iter().rposition(|line| line == "\0") {
        let tail = &sample[gap + 1..];
        return summary_footer(tail).is_some() || clipped_tail(tail);
    }
    truncated_echo(sample)
}

fn clipped_tail(tail: &[String]) -> bool {
    let Some((last, rows)) = tail.split_last() else {
        return false;
    };
    // A cut can land in the source location before the diagnostic code.
    // Match the source through the opening parenthesis, ignoring line numbers.
    let prefix = last.split_inclusive('(').next().unwrap_or(last);
    let records = rows.iter().filter(|row| !row.trim().is_empty());
    let mut saw_record = false;
    let mut matched = false;
    for row in records {
        if !is_record(row) {
            return false;
        }
        saw_record = true;
        matched |= row.starts_with(prefix);
    }
    saw_record && !last.ends_with(']') && (matched || diagnostic_label(last).is_some())
}

// A cut-off copy no longer has its bracketed project suffix. Recognize it
// only after a full diagnostic block and the matching prefix of its echo.
// This keeps CSV detection from rewriting the partial log without granting
// the planner permission to replace any of its records.
fn truncated_echo(sample: &[String]) -> bool {
    let Some((last, rows)) = sample.split_last() else {
        return false;
    };
    let Some(split) = rows.iter().position(|line| line.trim().is_empty()) else {
        return false;
    };
    let first = &rows[..split];
    let echoed = &rows[split + 1..];
    first.starts_with(echoed)
        && first
            .get(echoed.len())
            .is_some_and(|next| next.starts_with(last.as_str()))
        && first.iter().all(|line| is_record(line))
}

pub(super) fn plan(lines: &[&str]) -> Vec<LayoutEdit> {
    // Adding references beside earlier ones would also expand the input's
    // literal markers when the new layout is decoded.
    if lines
        .iter()
        .any(|line| is_fence_line(line) || line.trim_start().starts_with(REPEAT_PREFIX))
    {
        return Vec::new();
    }
    let lines = logger_output(lines);
    if let Some(footer) = summary_footer(lines) {
        return plan_summary(lines, footer);
    }

    // The minimal console logger with Summary may emit two identical runs
    // separated by a blank line, without a status or totals footer.
    let start = usize::from(lines.first().is_some_and(|line| is_command(line)));
    let Some(split) = lines.iter().position(|line| line.trim().is_empty()) else {
        return Vec::new();
    };
    let first = &lines[start..split];
    let echoed = &lines[split + 1..];
    if first.is_empty() || first.len() != echoed.len() || !first.iter().all(|line| is_record(line))
    {
        return Vec::new();
    }
    let mut end = lines.len();
    if first != echoed {
        // A host can strip the final newline. The reference would restore it,
        // so verify the entire last record but leave it in the output.
        let last = first.len() - 1;
        if first[..last] != echoed[..last] || first[last].lines().next() != Some(echoed[last]) {
            return Vec::new();
        }
        end -= 1;
    }
    plan_echoes(lines, split + 1..end).unwrap_or_default()
}

fn plan_summary(lines: &[&str], footer: Footer) -> Vec<LayoutEdit> {
    let Some(status) = lines[..footer.start]
        .iter()
        .rposition(|line| summary_status(line.trim()))
    else {
        return Vec::new();
    };
    let rows = status + 1..footer.start;
    let mut warnings = 0;
    let mut errors = 0;
    // Literal diagnostics contribute to the totals, but are never numbered or
    // replaced. Require a separate earlier copy for every summary entry.
    let mut tasks = HashMap::<&str, usize>::new();
    for &line in &lines[rows.clone()] {
        let severity = diagnostic(line).or_else(|| {
            let severity = literal_diagnostic(line)?;
            *tasks.entry(line.trim_start_matches(' ')).or_default() += 1;
            Some(severity)
        });
        match severity {
            Some(Severity::Warning) => warnings += 1,
            Some(Severity::Error) => errors += 1,
            None => {}
        }
    }
    if (warnings, errors) != (footer.warnings, footer.errors) {
        return Vec::new();
    }
    if !tasks.is_empty() {
        for line in &lines[..status] {
            if let Some(remaining) = tasks.get_mut(line.trim_start_matches(' ')) {
                *remaining = remaining.saturating_sub(1);
            }
        }
        if tasks.values().any(|&remaining| remaining != 0) {
            return Vec::new();
        }
    }
    plan_echoes(lines, rows).unwrap_or_default()
}

fn plan_echoes(lines: &[&str], rows: Range<usize>) -> Option<Vec<LayoutEdit>> {
    // Identical rows can share a reference number, but each occurrence in
    // the summary still needs its own earlier copy, even across groups.
    let mut earlier = HashMap::new();
    for (ordinal, line) in lines[..rows.start]
        .iter()
        .filter(|line| diagnostic(line).is_some())
        .enumerate()
    {
        let (_, copies) = earlier
            .entry(line.trim_start_matches(' '))
            .or_insert((ordinal + 1, 0usize));
        *copies += 1;
    }

    let echoes = rows
        .filter(|&line| diagnostic(lines[line]).is_some())
        .map(|line| {
            let original = lines[line];
            let body = original.trim_start_matches(' ');
            let (ordinal, copies) = earlier.get_mut(body)?;
            *copies = copies.checked_sub(1)?;
            Some(Echo {
                line,
                earlier: *ordinal,
                indent: original.len() - body.len(),
            })
        })
        .collect::<Option<Vec<_>>>()?;

    Some(
        echoes
            .chunk_by(|left, right| right.line == left.line + 1 && left.indent == right.indent)
            .filter_map(|group| render_repeat(lines, group))
            .take(MAX_EDITS)
            .collect(),
    )
}

fn render_repeat(lines: &[&str], group: &[Echo]) -> Option<LayoutEdit> {
    let first = group.first()?;
    let end = group.last()?.line + 1;
    let original = lines[first.line..end].concat();
    // Each reference carries its source record's line ending when expanded.
    let ending = if lines[first.line].ends_with("\r\n") {
        "\r\n"
    } else if lines[first.line].ends_with('\n') {
        "\n"
    } else {
        return None;
    };
    let references = group
        .iter()
        .map(|echo| echo.earlier.to_string())
        .collect::<Vec<_>>()
        .join(",");
    let replacement = format!(
        "{REPEAT_PREFIX}{references} with {} leading spaces.]{ending}",
        first.indent
    );
    saves_both(&original, &replacement).then_some(LayoutEdit {
        start: first.line,
        end,
        replacement,
    })
}

fn summary_status(line: &str) -> bool {
    matches!(
        line,
        "Build succeeded." | "Build FAILED." | "已成功生成。" | "生成失败。"
    )
}

fn summary_footer(lines: &[impl AsRef<str>]) -> Option<Footer> {
    let mut tail = lines
        .iter()
        .enumerate()
        .rev()
        .map(|(index, line)| (index, line.as_ref().trim()))
        .filter(|(_, line)| !line.is_empty());
    let (_, time) = tail.next()?;
    if !(time.starts_with("Time Elapsed ") || time.starts_with("已用时间 ")) {
        return None;
    }
    let (_, errors) = tail.next()?;
    let (start, warnings) = tail.next()?;
    Some(Footer {
        start,
        warnings: summary_count(warnings, " Warning(s)", " 个警告")?,
        errors: summary_count(errors, " Error(s)", " 个错误")?,
    })
}

fn summary_count(line: &str, english: &str, chinese: &str) -> Option<usize> {
    line.strip_suffix(english)
        .or_else(|| line.strip_suffix(chinese))?
        .parse()
        .ok()
}

fn is_record(line: &str) -> bool {
    diagnostic(line).is_some() || literal_diagnostic(line).is_some()
}

// MSBuild can name the engine or a project as the source instead of
// appending a bracketed path. Warning and Error tasks may omit Code.
fn literal_diagnostic(line: &str) -> Option<Severity> {
    if !line.contains(": warning ") && !line.contains(": error ") {
        return None;
    }
    static LITERAL: LazyLock<Result<Regex, regex::Error>> = LazyLock::new(|| {
        Regex::new(concat!(
            r"^(?: *MSBUILD : (warning|error) MSB[0-9]{4}|",
            r"[^[:cntrl:]]+(?i-u:\.[a-z0-9]*proj)(?: |\([0-9]+,[0-9]+\)): ",
            r"(warning|error) (?:[A-Z]+[0-9]+)?): [^[:cntrl:]]+$"
        ))
    });
    let row = LITERAL
        .as_ref()
        .ok()?
        .captures(line.trim_end_matches(['\r', '\n']))?;
    match row.get(1).or_else(|| row.get(2))?.as_str() {
        "warning" => Some(Severity::Warning),
        "error" => Some(Severity::Error),
        _ => None,
    }
}

fn diagnostic(line: &str) -> Option<Severity> {
    let line = line.trim_end_matches(['\r', '\n']);
    let (body, project) = line.strip_suffix(']')?.rsplit_once(" [")?;
    // MSBuild preserves the project spelling supplied on Windows. Only the
    // suffix check ignores case; matching an echo still compares every byte.
    let suffix = project.as_bytes().last_chunk::<4>()?;
    if !(suffix.eq_ignore_ascii_case(b"proj") || suffix.eq_ignore_ascii_case(b".sln"))
        || line.bytes().any(|byte| byte.is_ascii_control())
    {
        return None;
    }
    diagnostic_label(body)
}

fn diagnostic_label(body: &str) -> Option<Severity> {
    // A logger may prefix the source with "worker: ". Count that diagnostic
    // exactly once so every later ordinal still refers to the same line.
    body.match_indices(": ").find_map(|(start, separator)| {
        if start == 0 {
            return None;
        }
        let (label, _) = body[start + separator.len()..].split_once(": ")?;
        let (level, code) = label.split_once(' ')?;
        let digits = code.trim_start_matches(|c: char| c.is_ascii_uppercase());
        if digits.is_empty() || digits == code || !digits.bytes().all(|byte| byte.is_ascii_digit())
        {
            return None;
        }
        match level {
            "warning" => Some(Severity::Warning),
            "error" => Some(Severity::Error),
            _ => None,
        }
    })
}

#[cfg(test)]
mod tests;
