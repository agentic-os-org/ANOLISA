//! Lossless layout for pytest's built-in verbose progress when Stash is unavailable.

use std::ops::Range;

use super::{LayoutEdit, SAMPLE_LINES_PER_END, classify::is_pytest_summary, saves_both, scope};

pub(super) const HEADER: &str = "Pytest PASSED records ([suffix,pad,progress] -> \
    path::suffix + ' PASSED' + pad spaces + '[' + progress + ']'): ";

struct Pass<'a> {
    file: &'a str,
    node_suffix: &'a str,
    padding: usize,
    progress: &'a str,
}

pub(super) fn plan(lines: &[&str], diagnostic_mask: &[bool]) -> Vec<LayoutEdit> {
    let Some(progress) = progress_span(lines) else {
        return Vec::new();
    };
    let mut edits = Vec::new();
    let mut cursor = progress.start;
    while cursor < progress.end && edits.len() < scope::MAX_EDITS {
        let remaining = cursor..progress.end;
        let newline = if lines[cursor].ends_with("\r\n") {
            "\r\n"
        } else {
            "\n"
        };
        match compact(
            &lines[remaining.clone()],
            &diagnostic_mask[remaining],
            newline,
        ) {
            Some((count, replacement)) => {
                let end = cursor + count;
                if saves_both(&lines[cursor..end].concat(), &replacement) {
                    edits.push(LayoutEdit {
                        start: cursor,
                        end,
                        replacement,
                    });
                }
                cursor = end;
            }
            None => cursor += 1,
        }
    }
    edits
}

pub(super) fn is_compacted(lines: &[&str]) -> bool {
    let mut fence = None;
    lines.iter().any(|raw| {
        let line = line_content(raw);
        !scope::step_fence(&mut fence, line) && scope::is_compacted_header(line, HEADER)
    })
}

fn progress_span(lines: &[&str]) -> Option<Range<usize>> {
    let mut head = lines
        .iter()
        .take(SAMPLE_LINES_PER_END)
        .map(|line| line_content(line))
        .enumerate()
        .skip_while(|(_, line)| is_preamble(line));
    let (first_index, first) = head.next()?;
    let collection = if is_collection_count(first) {
        first_index // pytest --no-header starts at the collection result.
    } else {
        if heading(first) != Some("test session starts") {
            return None;
        }
        head.take_while(|(_, line)| heading(line).is_none() && !scope::is_fence_line(line))
            .find(|(_, line)| is_collection_count(line))?
            .0
    };

    // Hosts may preserve the command echo, append a status, or trim the last
    // newline. Use the same bounded tail window as the build-log detector.
    let footer = lines
        .iter()
        .enumerate()
        .rev()
        .take(SAMPLE_LINES_PER_END)
        .find(|(_, raw)| {
            heading(line_content(raw))
                .is_some_and(|summary| is_pytest_summary(summary, &summary.to_ascii_lowercase()))
        })?
        .0;
    let start = collection + 1;
    let before_footer = lines.get(start..footer)?;
    if before_footer
        .iter()
        .any(|raw| heading(line_content(raw)) == Some("test session starts"))
    {
        return None;
    }
    // A section boundary can have a different line ending from progress rows.
    let end = before_footer
        .iter()
        .position(|raw| heading(line_content(raw)).is_some())
        .map_or(footer, |offset| start + offset);
    if lines[..end].iter().any(|line| scope::is_fence_line(line)) {
        return None;
    }
    // Expansion scans the entire result. A block or a truncated header in
    // captured stdout or a host trailer must never be decoded as our own.
    if lines
        .iter()
        .any(|line| line.starts_with("Pytest PASSED records ("))
    {
        return None;
    }
    Some(start..end)
}

fn line_content(raw: &str) -> &str {
    raw.strip_suffix("\r\n")
        .or_else(|| raw.strip_suffix('\n'))
        .unwrap_or(raw)
}

fn is_preamble(line: &str) -> bool {
    scope::valid_line(line)
        && (line.trim().is_empty()
            || line.starts_with("$ ")
            || scope::is_exit_anchor(line)
            || scope::is_xtrace(
                line,
                &[
                    "pytest",
                    "pytest.exe",
                    "py.test",
                    "python",
                    "python3",
                    "python.exe",
                    "py",
                ],
            ))
}

fn heading(line: &str) -> Option<&str> {
    // pytest shortens the separators to a single '=' when the summary
    // exceeds the terminal width. Keep the same boundary for diagnostics.
    let inner = line.strip_prefix('=')?.strip_suffix('=')?;
    let title = inner.trim_matches('=');
    let padded = title.starts_with(' ') && title.ends_with(' ');
    let wide = inner.starts_with("==") && inner.ends_with("==");
    let text = title.trim();
    ((wide || padded) && !text.is_empty()).then_some(text)
}

fn is_collection_count(line: &str) -> bool {
    let line = line.strip_prefix("collecting ... ").unwrap_or(line);
    let Some(rest) = line.strip_prefix("collected ") else {
        return false;
    };
    let mut fields = rest.split(" / ").map(|field| {
        let (count, unit) = field.split_once(' ')?;
        count.parse::<usize>().ok().map(|_| unit)
    });
    matches!(fields.next(), Some(Some("item" | "items")))
        && fields.all(|kind| {
            matches!(
                kind,
                Some("error" | "errors" | "deselected" | "selected" | "skipped")
            )
        })
}

fn compact(lines: &[&str], mask: &[bool], newline: &str) -> Option<(usize, String)> {
    let first = parse_pass(lines.first()?, newline)?;
    let mut records = String::new();
    let mut count = 0;
    let mut bytes = 0;
    for (&line, &diagnostic) in lines.iter().zip(mask).take(scope::MAX_ROWS) {
        if diagnostic || bytes + line.len() > scope::MAX_BYTES {
            break;
        }
        let Some(pass) = parse_pass(line, newline).filter(|pass| pass.file == first.file) else {
            break;
        };
        let fields =
            serde_json::to_string(&(pass.node_suffix, pass.padding, pass.progress)).ok()?;
        records.push_str(&fields);
        records.push_str(newline);
        count += 1;
        bytes += line.len();
    }
    if count == 0 {
        return None;
    }
    let path = serde_json::to_string(first.file).ok()?;
    Some((
        count,
        format!(r#"{HEADER}{{"path":{path},"rows":{count}}}{newline}{records}"#),
    ))
}

fn valid_progress(progress: &str) -> bool {
    if let Some(percent) = progress.strip_suffix('%') {
        let digits = percent.trim_start_matches(' ');
        return progress.len() <= 4
            && digits.bytes().all(|byte| byte.is_ascii_digit())
            && digits.parse::<u8>().is_ok_and(|value| value <= 100);
    }

    // In count mode pytest right-aligns the current index to the width
    // of the selected total. Keep those spaces inside the progress field.
    let Some((current, total)) = progress.split_once('/') else {
        return false;
    };
    if current.len() != total.len() {
        return false;
    }
    let count = |digits: &str| {
        if digits.starts_with('0') || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
            return None;
        }
        digits.parse::<u64>().ok()
    };
    matches!(
        (count(current.trim_start_matches(' ')), count(total)),
        (Some(index), Some(size)) if index <= size
    )
}

fn parse_pass<'a>(line: &'a str, newline: &str) -> Option<Pass<'a>> {
    let body = line.strip_suffix(newline)?;
    if !scope::valid_line(body) {
        return None;
    }
    let (before_progress, progress) = body.strip_suffix(']')?.rsplit_once('[')?;
    if !valid_progress(progress) {
        return None;
    }
    let status = before_progress.trim_end_matches(' ');
    let padding = before_progress.len() - status.len();
    if padding == 0 {
        return None;
    }
    let node_id = status.strip_suffix(" PASSED")?;
    let (file_base, node_suffix) = node_id.split_once(".py::")?;
    if file_base.trim().is_empty() || node_suffix.trim().is_empty() {
        return None;
    }
    Some(Pass {
        file: &node_id[..file_base.len() + ".py".len()],
        node_suffix,
        padding,
        progress,
    })
}

#[cfg(test)]
mod tests;
