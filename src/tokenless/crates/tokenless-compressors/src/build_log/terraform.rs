//! Share exact detail paragraphs in complete Terraform source diagnostics.

use std::collections::HashMap;
use std::ops::Range;

use super::{LayoutEdit, scope};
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
            Self::Plain => Some(line),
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
    line.strip_prefix(' ')
        .and_then(|line| line.trim_start_matches(' ').split_once(':'))
        .is_some_and(|(number, _)| line_number(number))
}

pub(super) fn detect(sample: &[String], input: &str) -> bool {
    let signature = sample.windows(3).any(|lines| {
        [Frame::Plain, Frame::Boxed].into_iter().any(|frame| {
            frame.body(&lines[0]).is_some_and(is_title)
                && frame.body(&lines[1]) == Some("")
                && frame.body(&lines[2]).is_some_and(is_location)
        })
    });
    if !signature || input.len() > scope::MAX_BYTES {
        return false;
    }
    let cleaned = clean_terminal(input);
    let lines = cleaned.split_inclusive('\n').collect::<Vec<_>>();
    parse(&lines).is_some()
}

fn parse<'a>(lines: &[&'a str]) -> Option<(Frame, Vec<Diagnostic<'a>>)> {
    let lines = lines
        .iter()
        .map(|raw| {
            let line = raw.trim_end_matches(['\r', '\n']);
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
        let [title, "", location, rest @ ..] = body.as_slice() else {
            return None;
        };
        if !is_title(title)
            || !is_location(location)
            || !rest.first().is_some_and(|line| is_snippet(line))
        {
            return None;
        }
        let after_snippet = rest.iter().position(|line| !is_snippet(line))?;
        if !rest[after_snippet].is_empty() {
            return None;
        }
        let detail_start = after_snippet + 1;
        let detail_end = rest.iter().rposition(|line| !line.is_empty())? + 1;
        if detail_start >= detail_end || rest[detail_start].is_empty() {
            return None;
        }
        diagnostics.push(Diagnostic {
            title,
            detail: (start + 3 + detail_start)..(start + 3 + detail_end),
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
    let mut first_use = HashMap::new();
    let mut layouts = Vec::new();
    for (index, diagnostic) in diagnostics.into_iter().enumerate() {
        let detail = &lines[diagnostic.detail.clone()];
        if detail[0]
            .strip_prefix(frame.detail_prefix())
            .is_some_and(|line| line.starts_with(REFERENCE))
        {
            // A second pass must keep the original ordinal references.
            return Vec::new();
        }
        let first = first_use
            .entry((diagnostic.title, detail))
            .or_insert(index + 1);
        if *first == index + 1 {
            continue;
        }
        let last = detail[detail.len() - 1];
        let ending = if last.ends_with("\r\n") {
            "\r\n"
        } else if last.ends_with('\n') {
            "\n"
        } else {
            ""
        };
        layouts.push(LayoutEdit {
            start: diagnostic.detail.start,
            end: diagnostic.detail.end,
            replacement: format!("{}{REFERENCE}{first}]{ending}", frame.detail_prefix()),
        });
    }
    layouts
}

#[cfg(test)]
mod tests;
