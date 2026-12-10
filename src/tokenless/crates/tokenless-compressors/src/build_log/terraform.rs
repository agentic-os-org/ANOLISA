//! Share exact first detail paragraphs in complete Terraform source diagnostics.

use std::collections::HashMap;
use std::ops::Range;

use super::{LayoutEdit, saves_both, scope};
use crate::terminal_cleanup::clean_terminal;

const REFERENCE: &str = "[same detail as Terraform diagnostic #";

#[derive(Clone, Copy)]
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

struct Diagnostic<'a> {
    title: &'a str,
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

fn is_location(line: &str) -> bool {
    let Some((filename, position)) = line
        .strip_prefix("  on ")
        .and_then(|s| s.rsplit_once(" line "))
    else {
        return false;
    };
    let Some(position) = position.strip_suffix(':') else {
        return false;
    };
    let number = position
        .split_once(", in ")
        .map_or(position, |(number, _)| number);
    (filename.ends_with(".tf") || filename.ends_with(".tf.json")) && line_number(number)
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

pub(super) fn detect(sample: &[String], input: &str) -> bool {
    let signature = sample.iter().enumerate().any(|(start, title)| {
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
            line(1) == Some("") && line(location).is_some_and(is_location)
        })
    });
    if !signature || input.len() > scope::MAX_BYTES {
        return false;
    }
    // The compression path already cleaned the stream. Direct detection
    // can still receive colored diagnostics.
    let cleaned = input.contains('\x1b').then(|| clean_terminal(input));
    let input = cleaned.as_deref().unwrap_or(input);
    let lines = input.split_inclusive('\n').collect::<Vec<_>>();
    parse(&lines).is_some()
}

fn parse<'a>(lines: &[&'a str]) -> Option<(Frame, Vec<Diagnostic<'a>>)> {
    let lines = lines
        .iter()
        .map(|raw| {
            let (line, _) = split_ending(raw);
            scope::valid_line(line).then_some(line)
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
        let body = lines[start..end]
            .iter()
            .map(|line| frame.body(line))
            .collect::<Option<Vec<_>>>()?;
        let [title, "", source @ ..] = body.as_slice() else {
            return None;
        };
        let address = usize::from(source.first().is_some_and(|line| is_address(line)));
        let [location, rest @ ..] = &source[address..] else {
            return None;
        };
        if !is_title(title)
            || !is_location(location)
            || !rest.first().is_some_and(|line| is_snippet(line))
        {
            return None;
        }
        let after_snippet = rest.iter().position(|line| !is_snippet(line))?;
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
        let absolute_start = start + 3 + address + detail_start;
        diagnostics.push(Diagnostic {
            title,
            detail: absolute_start..absolute_start + detail_len,
        });

        cursor = next;
        while lines.get(cursor) == Some(&"") {
            cursor += 1;
        }
    }
    Some((frame, diagnostics))
}

pub(super) fn plan(lines: &[&str]) -> Vec<LayoutEdit> {
    let Some((frame, diagnostics)) = parse(lines) else {
        return Vec::new();
    };
    if diagnostics.iter().any(|diagnostic| {
        lines[diagnostic.detail.start]
            .strip_prefix(frame.detail_prefix())
            .is_some_and(|line| line.starts_with(REFERENCE))
    }) {
        // A second pass must keep the original ordinal references.
        return Vec::new();
    }
    let mut first_use = HashMap::new();
    let mut layouts = Vec::new();
    for (index, diagnostic) in diagnostics.into_iter().enumerate() {
        let detail = &lines[diagnostic.detail.clone()];
        // A shell can strip the final newline. Keep the terminator on
        // the reference, but compare all bytes inside the paragraph.
        let Some((last, preceding)) = detail.split_last() else {
            continue;
        };
        let (text, ending) = split_ending(last);
        let first = first_use
            .entry((diagnostic.title, preceding, text))
            .or_insert(index + 1);
        if *first == index + 1 {
            continue;
        }
        let replacement = format!("{}{REFERENCE}{first}]{ending}", frame.detail_prefix());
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
