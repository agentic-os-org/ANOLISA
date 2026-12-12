//! Structural references for diagnostics echoed by the MSBuild console logger.

use std::collections::HashMap;
use std::ops::Range;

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

struct Summary {
    rows: Range<usize>,
    warnings: usize,
    errors: usize,
}

struct Echo {
    line: usize,
    earlier: usize,
    indent: usize,
}

pub(super) fn detect(sample: &[String]) -> bool {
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
            diagnostics_only = false;
        }
    }
    saw_diagnostic && (saw_summary || saw_repeat || diagnostics_only)
}

pub(super) fn plan(lines: &[&str]) -> Vec<LayoutEdit> {
    if lines.iter().any(|line| is_fence_line(line)) {
        return Vec::new();
    }
    if let Some(summary) = finished_summary(lines) {
        return plan_summary(lines, summary);
    }

    // The minimal console logger with Summary may emit two identical runs
    // separated by a blank line, without a status or totals footer.
    let Some(split) = lines.iter().position(|line| line.trim().is_empty()) else {
        return Vec::new();
    };
    let end = lines.len();
    if split == 0
        || lines[..split] != lines[split + 1..]
        || !lines[..split].iter().all(|line| diagnostic(line).is_some())
    {
        return Vec::new();
    }
    plan_echoes(lines, split + 1..end).unwrap_or_default()
}

fn plan_summary(lines: &[&str], summary: Summary) -> Vec<LayoutEdit> {
    let mut warnings = 0;
    let mut errors = 0;
    for &line in &lines[summary.rows.clone()] {
        match diagnostic(line) {
            Some(Severity::Warning) => warnings += 1,
            Some(Severity::Error) => errors += 1,
            None => {}
        }
    }
    if (warnings, errors) != (summary.warnings, summary.errors) {
        return Vec::new();
    }
    plan_echoes(lines, summary.rows).unwrap_or_default()
}

fn plan_echoes(lines: &[&str], rows: Range<usize>) -> Option<Vec<LayoutEdit>> {
    let earlier = lines[..rows.start]
        .iter()
        .filter(|line| diagnostic(line).is_some())
        .enumerate()
        .fold(HashMap::new(), |mut references, (ordinal, line)| {
            references
                .entry(line.trim_start_matches(' '))
                .or_insert(ordinal + 1);
            references
        });

    let echoes = rows
        .filter(|&line| diagnostic(lines[line]).is_some())
        .map(|line| {
            let original = lines[line];
            let body = original.trim_start_matches(' ');
            let &earlier = earlier.get(body)?;
            Some(Echo {
                line,
                earlier,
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

fn finished_summary(lines: &[&str]) -> Option<Summary> {
    let mut tail = lines
        .iter()
        .enumerate()
        .rev()
        .map(|(index, line)| (index, line.trim()))
        .filter(|(_, line)| !line.is_empty());
    let (_, last) = tail.next()?;
    let time = if is_exit_anchor(last) {
        tail.next()?.1
    } else {
        last
    };
    if !(time.starts_with("Time Elapsed ") || time.starts_with("已用时间 ")) {
        return None;
    }
    let (_, errors) = tail.next()?;
    let (end, warnings) = tail.next()?;
    let start = lines[..end]
        .iter()
        .rposition(|line| summary_status(line.trim()))?
        + 1;
    Some(Summary {
        rows: start..end,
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

fn diagnostic(line: &str) -> Option<Severity> {
    let line = line.trim_end_matches(['\r', '\n']).trim_start_matches(' ');
    let (source, body) = line.split_once(": ")?;
    if source.is_empty() || line.bytes().any(|byte| byte.is_ascii_control()) {
        return None;
    }
    let (level, message) = body.split_once(' ')?;
    let level = match level {
        "warning" => Severity::Warning,
        "error" => Severity::Error,
        _ => return None,
    };
    let (code, message) = message.split_once(": ")?;
    let digits_at = code.bytes().position(|byte| byte.is_ascii_digit())?;
    if digits_at == 0
        || !code[..digits_at]
            .bytes()
            .all(|byte| byte.is_ascii_uppercase())
        || !code[digits_at..].bytes().all(|byte| byte.is_ascii_digit())
    {
        return None;
    }
    let (_, project) = message.rsplit_once(" [")?;
    project
        .strip_suffix(']')
        .filter(|path| path.ends_with("proj") || path.ends_with(".sln"))
        .map(|_| level)
}

#[cfg(test)]
mod tests;
