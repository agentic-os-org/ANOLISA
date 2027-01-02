//! Compact the exact passing records emitted by the Node.js TAP reporter.

use super::{LayoutEdit, SAMPLE_LINES_PER_END, saves_both, scope};

const VERSION: &str = "TAP version 13";
const HEADER: &str = "Node TAP passing tests (number, duration_ms, name):";
const HEADER_NO_TYPE: &str =
    "Node TAP passing tests without type lines (number, duration_ms, name):";
const MIN_RECORD_LINES: usize = 5;
const FOOTER_COUNTS: [&str; 8] = [
    "1..",
    "# tests ",
    "# suites ",
    "# pass ",
    "# fail ",
    "# cancelled ",
    "# skipped ",
    "# todo ",
];

#[derive(Clone, Copy, PartialEq, Eq)]
enum RecordLayout {
    DurationOnly,
    WithType,
}

impl RecordLayout {
    fn header(self) -> &'static str {
        match self {
            Self::DurationOnly => HEADER_NO_TYPE,
            Self::WithType => HEADER,
        }
    }

    fn line_count(self) -> usize {
        MIN_RECORD_LINES + usize::from(self == Self::WithType)
    }
}

pub(super) fn detect(sample: &[String]) -> bool {
    scope::detect_sampled(
        sample,
        preamble_len,
        |line| line.trim_end_matches('\r') == VERSION,
        |run| find_footer(run.len(), |index| run[index].trim_end_matches('\r')).is_some(),
    )
}

pub(super) fn plan(lines: &[&str], diagnostic_mask: &[bool]) -> Vec<LayoutEdit> {
    let head = preamble_len(lines);
    let newline = match lines.get(head) {
        Some(&"TAP version 13\n") => "\n",
        Some(&"TAP version 13\r\n") => "\r\n",
        _ => return Vec::new(),
    };
    let Some(footer_start) = find_footer(lines.len(), |index| {
        let raw = lines[index];
        // A host can drop the final newline, while all preceding rows must
        // keep the reporter's line ending for deterministic reconstruction.
        raw.strip_suffix(newline)
            .or_else(|| (index + 1 == lines.len() && !raw.ends_with('\n')).then_some(raw))
            .unwrap_or_default()
    })
    .filter(|&footer| footer > head) else {
        return Vec::new();
    };
    // Expansion reads the whole response, including host text after the
    // footer. A literal header there would be indistinguishable from ours.
    if lines[footer_start..]
        .iter()
        .any(|line| line.starts_with(HEADER) || line.starts_with(HEADER_NO_TYPE))
    {
        return Vec::new();
    }
    let body = &lines[..footer_start];
    if body[head + 1..].iter().any(|raw| {
        let line = raw.trim_start().trim_end_matches(['\r', '\n']);
        scope::is_fence_line(line)
            || line.starts_with(HEADER)
            || line.starts_with(HEADER_NO_TYPE)
            || line.starts_with("Bail out!")
            || line == VERSION
    }) {
        return Vec::new();
    }

    let mut edits = Vec::new();
    let mut index = head + 1;
    while index < body.len() && edits.len() < scope::MAX_EDITS {
        let start = index;
        let mut output = String::new();
        let mut original_bytes = 0;
        let mut group_layout = None;
        let mut row_count = 0;
        for _ in 0..scope::MAX_ROWS {
            let Some((layout, fields)) = passing_record(&body[index..], newline) else {
                break;
            };
            if group_layout.is_some_and(|current| current != layout) {
                break;
            }
            let span = index..index + layout.line_count();
            if diagnostic_mask[span.clone()].iter().any(|&masked| masked) {
                break;
            }
            let record_bytes = body[span.clone()]
                .iter()
                .map(|line| line.len())
                .sum::<usize>();
            if original_bytes + record_bytes > scope::MAX_BYTES {
                break;
            }
            let Ok(encoded) = serde_json::to_string(&fields) else {
                break;
            };
            group_layout = Some(layout);
            row_count += 1;
            output.push_str(&encoded);
            output.push_str(newline);
            original_bytes += record_bytes;
            index = span.end;
        }
        let Some(layout) = group_layout else {
            index += 1;
            continue;
        };
        let output = format!(
            r#"{} {{"rows":{row_count}}}{newline}{output}"#,
            layout.header()
        );
        if saves_both(&body[start..index].concat(), &output) {
            edits.push(LayoutEdit {
                start,
                end: index,
                replacement: output,
            });
        }
    }
    edits
}

fn preamble_len<T: AsRef<str>>(lines: &[T]) -> usize {
    let head = &lines[..lines.len().min(SAMPLE_LINES_PER_END)];
    let start = head.iter().take_while(|s| is_preamble(s.as_ref())).count();
    // npm prints the lifecycle label and script together. Accepting arbitrary
    // "> " lines here would also treat quoted documentation as a preamble.
    if let [label, script, rest @ ..] = &head[start..]
        && is_npm_test(label.as_ref(), script.as_ref())
    {
        let blanks = rest
            .iter()
            .take_while(|s| matches!(s.as_ref(), "" | "\n" | "\r" | "\r\n"))
            .count();
        return start + 2 + blanks;
    }
    start
}

fn is_npm_test(label: &str, script: &str) -> bool {
    let label = label.trim_end_matches(['\r', '\n']);
    let script = script.trim_end_matches(['\r', '\n']);
    if !scope::valid_line(label) || !scope::valid_line(script) {
        return false;
    }
    let versioned = label
        .strip_prefix("> ")
        .and_then(|s| s.strip_suffix(" test"))
        .and_then(|s| s.rsplit_once('@'))
        .is_some_and(|(name, version)| {
            !name.is_empty()
                && !name.contains(char::is_whitespace)
                && version.starts_with(|ch: char| ch.is_ascii_digit())
                && !version.contains(char::is_whitespace)
        });
    (label == "> test" || versioned)
        && (script == "> node --test" || script.starts_with("> node --test "))
}

fn is_preamble(raw: &str) -> bool {
    let line = raw.trim_end_matches(['\r', '\n']);
    scope::valid_line(line)
        && (line.trim().is_empty()
            || line.starts_with("$ ")
            || scope::is_exit_anchor(line)
            || scope::is_xtrace(line, &["node", "nodejs", "node.exe"]))
}

fn find_footer<'a>(line_count: usize, line: impl Fn(usize) -> &'a str) -> Option<usize> {
    let footer_lines = FOOTER_COUNTS.len() + 1;
    let first = line_count.saturating_sub(SAMPLE_LINES_PER_END);
    let last = line_count.checked_sub(footer_lines)?;
    // Host annotations may follow the complete reporter footer. Look only
    // inside the same bounded tail window used for sampled detection.
    (first..=last)
        .rev()
        .find(|&start| has_footer((start..start + footer_lines).rev().map(&line)))
}

fn has_footer<'a>(mut tail: impl Iterator<Item = &'a str>) -> bool {
    tail.next()
        .and_then(|line| line.strip_prefix("# duration_ms "))
        .is_some_and(decimal)
        && FOOTER_COUNTS.iter().rev().all(|prefix| {
            tail.next()
                .and_then(|line| line.strip_prefix(prefix))
                .is_some_and(digits)
        })
}

type PassFields<'a> = (&'a str, &'a str, &'a str);

fn passing_record<'a>(rows: &[&'a str], newline: &str) -> Option<(RecordLayout, PassFields<'a>)> {
    let raw: [&str; MIN_RECORD_LINES] = rows.get(..MIN_RECORD_LINES)?.try_into().ok()?;
    let [
        Some(header),
        Some(result),
        Some("  ---"),
        Some(time),
        Some(last_field),
    ] = raw.map(|line| {
        line.strip_suffix(newline)
            .filter(|body| scope::valid_line(body))
    })
    else {
        return None;
    };
    let layout = match last_field {
        "  ..." => RecordLayout::DurationOnly,
        "  type: 'test'" if rows.get(MIN_RECORD_LINES)?.strip_suffix(newline) == Some("  ...") => {
            RecordLayout::WithType
        }
        _ => return None,
    };
    let name = header.strip_prefix("# Subtest: ")?;
    let (number, reported_name) = result.strip_prefix("ok ")?.split_once(" - ")?;
    let duration = time.strip_prefix("  duration_ms: ")?;
    (!name.trim().is_empty()
        && !name.contains(" #")
        && name == reported_name
        && digits(number)
        && !number.starts_with('0')
        && decimal(duration))
    .then_some((layout, (number, duration, name)))
}

fn digits(value: &str) -> bool {
    !value.is_empty() && value.bytes().all(|byte| byte.is_ascii_digit())
}

fn decimal(value: &str) -> bool {
    match value.split_once('.') {
        Some((whole, fraction)) => digits(whole) && digits(fraction),
        None => digits(value),
    }
}

#[cfg(test)]
mod tests;
