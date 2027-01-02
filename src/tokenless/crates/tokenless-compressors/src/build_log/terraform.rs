//! Share exact first detail paragraphs in complete Terraform source diagnostics.

use std::collections::HashMap;
use std::ops::Range;

use super::{LayoutEdit, LogPass, saves_both, scope};
use crate::terminal_cleanup::clean_terminal;

const REFERENCE: &str = "[same detail as Terraform diagnostic #";
const SOURCE_REFERENCE: &str = "[detail from this file:";
const GLOBAL_REFERENCE: &str = "[detail at line ";

#[derive(Debug, Clone, Copy)]
enum Frame {
    Plain,
    Boxed,
}

impl Frame {
    fn body(self, line: &str) -> Option<&str> {
        match self {
            Self::Plain => {
                // A plain record can include trailing paragraphs. Swallowing a
                // boxed diagnostic there would shift every later reference.
                let boxed_title = line.strip_prefix("│ ").is_some_and(is_title);
                (!boxed_title && !matches!(line, "╷" | "╵")).then_some(line)
            }
            Self::Boxed => line
                .strip_prefix("│ ")
                .or_else(|| (line == "│").then_some("")),
        }
    }

    fn detail_prefix(self) -> &'static str {
        match self {
            Self::Plain => "",
            Self::Boxed => "│ ",
        }
    }
}

#[derive(Debug)]
pub(super) struct Parsed {
    frame: Frame,
    diagnostics: Vec<Diagnostic>,
}

#[derive(Debug, Eq, Hash, PartialEq)]
struct Source {
    file: String,
    line: u32,
}

#[derive(Debug)]
struct Diagnostic {
    title_line: usize,
    source: Option<Source>,
    detail: Range<usize>,
}

fn split_ending(line: &str) -> (&str, &str) {
    if let Some(text) = line.strip_suffix("\r\n") {
        (text, "\r\n")
    } else if let Some(text) = line.strip_suffix('\n') {
        (text, "\n")
    } else {
        (line, "")
    }
}

fn is_title(line: &str) -> bool {
    line.strip_prefix("Error: ")
        .or_else(|| line.strip_prefix("Warning: "))
        .is_some_and(|title| !title.trim().is_empty())
}

fn location_parts(line: &str) -> Option<(&str, &str)> {
    let (filename, position) = line.strip_prefix("  on ")?.rsplit_once(" line ")?;
    let position = position.strip_suffix(':')?;
    let number = position
        .split_once(", in ")
        .map_or(position, |(number, _)| number);
    ((filename.ends_with(".tf") || filename.ends_with(".tf.json")) && line_number(number))
        .then_some((filename, number))
}

fn line_number(value: &str) -> bool {
    !value.is_empty() && value.bytes().all(|byte| byte.is_ascii_digit())
}

fn is_snippet(line: &str) -> bool {
    line.trim_start_matches(' ')
        .split_once(':')
        .is_some_and(|(number, _)| line_number(number))
}

fn is_address(line: &str) -> bool {
    line.strip_prefix("  with ")
        .and_then(|address| address.strip_suffix(','))
        .is_some_and(|address| !address.trim().is_empty())
}

// Treat only the first byte-order mark as framing. Keep the original rows
// for rendering so neither the mark nor any later U+FEFF is lost.
fn unmark_first(index: usize, line: &str) -> &str {
    if index == 0 {
        line.strip_prefix('\u{feff}').unwrap_or(line)
    } else {
        line
    }
}

pub(super) fn detect(sample: &[String], input: &str, pass: LogPass) -> Option<Parsed> {
    let signature = sample.iter().enumerate().any(|(start, title)| {
        let title = unmark_first(start, title);
        [Frame::Plain, Frame::Boxed].into_iter().any(|frame| {
            if !frame.body(title).is_some_and(is_title) {
                return false;
            }
            let line = |offset: usize| {
                sample
                    .get(start + offset)
                    .and_then(|line| frame.body(line.as_str()))
            };
            let location = 2 + usize::from(line(2).is_some_and(is_address));
            line(1) == Some("") && line(location).and_then(location_parts).is_some()
        })
    });
    if !signature || input.len() > scope::MAX_BYTES {
        return None;
    }
    // PostTool removes one BOM for the probe but passes the original
    // stream to compression. A second BOM is content. Only the probe
    // can still need terminal cleanup.
    let cleaned;
    let input = match pass {
        LogPass::Probe if input.contains('\x1b') => {
            cleaned = clean_terminal(input);
            &cleaned
        }
        LogPass::Probe => input,
        LogPass::Compress => input.strip_prefix('\u{feff}').unwrap_or(input),
    };
    let mut lines = input
        .split_inclusive('\n')
        .map(|raw| {
            let (line, _) = split_ending(raw);
            (line.len() <= scope::MAX_LINE_BYTES).then_some(line)
        })
        .collect::<Option<Vec<_>>>()?;
    let mut cursor = lines.iter().position(|line| !line.is_empty())?;
    let frame = if lines[cursor] == "╷" {
        Frame::Boxed
    } else {
        Frame::Plain
    };
    let mut diagnostics = Vec::new();

    while cursor < lines.len() {
        let (start, end, next) = match frame {
            Frame::Plain => {
                let end = lines[cursor + 1..]
                    .iter()
                    .position(|line| is_title(line))
                    .map_or(lines.len(), |offset| cursor + 1 + offset);
                (cursor, end, end)
            }
            Frame::Boxed => {
                if lines[cursor] != "╷" {
                    return None;
                }
                let start = cursor + 1;
                let end = start + lines[start..].iter().position(|&line| line == "╵")?;
                (start, end, end + 1)
            }
        };
        for line in &mut lines[start..end] {
            *line = frame.body(line)?;
        }
        let body = &lines[start..end];
        let [title, "", source @ ..] = body else {
            return None;
        };
        let address = usize::from(source.first().is_some_and(|line| is_address(line)));
        let [location, rest @ ..] = &source[address..] else {
            return None;
        };
        let (filename, number) = location_parts(location)?;
        if !is_title(title) || !rest.first().is_some_and(|line| is_snippet(line)) {
            return None;
        }
        let after_snippet = rest.iter().position(|line| !is_snippet(line))?;
        // Terraform echoes source tabs verbatim. Only allow them in the
        // numbered excerpt, never in a detail that looks like a source line.
        let header_len = body.len() - rest.len();
        if body[..header_len]
            .iter()
            .chain(&rest[after_snippet..])
            .any(|line| !scope::plain(line))
            || rest[..after_snippet]
                .iter()
                .any(|line| line.chars().any(|ch| ch != '\t' && ch.is_control()))
        {
            return None;
        }
        let gap = if rest[after_snippet] == "    ├────────────────"
        {
            let values_start = after_snippet + 1;
            let count = rest[values_start..]
                .iter()
                .take_while(|line| line.starts_with("    │ "))
                .count();
            if count == 0 {
                return None;
            }
            values_start + count
        } else {
            after_snippet
        };
        if rest.get(gap) != Some(&"") {
            return None;
        }
        let detail_start = gap + 1;
        // Plain output can carry a following status line or another paragraph.
        // Only share the first paragraph and retain the suffix at its location.
        let detail_len = rest[detail_start..]
            .iter()
            .take_while(|line| !line.is_empty())
            .count();
        if detail_len == 0 {
            return None;
        }
        let absolute_start = start + header_len + detail_start;
        // Probing needs only the syntax. Keep the exact file name for
        // comparison during compression, never for interpolation.
        let source = match pass {
            LogPass::Probe => None,
            LogPass::Compress => number.parse().ok().map(|line| Source {
                file: filename.to_owned(),
                line,
            }),
        };
        diagnostics.push(Diagnostic {
            title_line: start,
            source,
            detail: absolute_start..absolute_start + detail_len,
        });

        cursor = next;
        while lines.get(cursor) == Some(&"") {
            cursor += 1;
        }
    }
    Some(Parsed { frame, diagnostics })
}

// Detection validated the entire cleaned stream. Its line indices refer
// directly to the rows rendered by the build-log compressor.
pub(super) fn plan(lines: &[&str], parsed: Parsed) -> Vec<LayoutEdit> {
    let Parsed { frame, diagnostics } = parsed;
    if diagnostics.iter().any(|diagnostic| {
        lines[diagnostic.detail.start]
            .strip_prefix(frame.detail_prefix())
            .is_some_and(|line| {
                line.starts_with(REFERENCE)
                    || line.starts_with(SOURCE_REFERENCE)
                    || line.starts_with(GLOBAL_REFERENCE)
            })
    }) {
        // A second pass must keep the original references.
        return Vec::new();
    }
    // Count the entire stream first. Even a later diagnostic with a
    // different severity or title can make a source location ambiguous.
    let mut counts = HashMap::new();
    let mut line_counts = HashMap::new();
    for source in diagnostics.iter().filter_map(|d| d.source.as_ref()) {
        *counts.entry(source).or_insert(0usize) += 1;
        *line_counts.entry(source.line).or_insert(0usize) += 1;
    }
    let mut first_use = HashMap::new();
    let mut layouts = Vec::new();
    for (index, diagnostic) in diagnostics.iter().enumerate() {
        let detail = &lines[diagnostic.detail.clone()];
        // A shell can strip the final newline. Keep the terminator on
        // the reference, but compare all bytes inside the paragraph.
        let Some((last, preceding)) = detail.split_last() else {
            continue;
        };
        let (text, ending) = split_ending(last);
        let (title, _) = split_ending(lines[diagnostic.title_line]);
        let title = unmark_first(diagnostic.title_line, title);
        let first = *first_use.entry((title, preceding, text)).or_insert(index);
        if first == index {
            continue;
        }
        let prefix = frame.detail_prefix();
        let mut replacement = format!("{prefix}{REFERENCE}{}]{ending}", first + 1);
        // Across files, use a line number only if it identifies a single
        // diagnostic in the whole stream. Never interpolate the file name.
        if let (Some(target), Some(current)) = (&diagnostics[first].source, &diagnostic.source)
            && counts.get(target) == Some(&1)
            && (target.file == current.file || line_counts.get(&target.line) == Some(&1))
            && (1..=999_999).contains(&target.line)
        {
            let marker = if target.file == current.file {
                SOURCE_REFERENCE
            } else {
                GLOBAL_REFERENCE
            };
            let direct = format!("{prefix}{marker}{}]{ending}", target.line);
            if saves_both(&replacement, &direct) {
                replacement = direct;
            }
        }
        if saves_both(&detail.concat(), &replacement) {
            layouts.push(LayoutEdit {
                start: diagnostic.detail.start,
                end: diagnostic.detail.end,
                replacement,
            });
            if layouts.len() == scope::MAX_EDITS {
                break;
            }
        }
    }
    layouts
}

#[cfg(test)]
mod tests;
