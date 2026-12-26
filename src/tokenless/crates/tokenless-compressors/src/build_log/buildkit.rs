//! Lossless compaction of completed steps in BuildKit plain-progress output.

use std::collections::HashMap;
use std::sync::LazyLock;

use regex::Regex;

use super::{LayoutEdit, saves_both, scope};

mod failure;

pub(super) const HEADER: &str = concat!(
    "BuildKit completed steps (template ID and TAB fields, expand numbered slots, ",
    "{{ and }} are literal braces in patterns): "
);
const MAX_FIELDS: usize = 24;

static DIGITS: LazyLock<Result<Regex, regex::Error>> = LazyLock::new(|| Regex::new(r"[0-9]+"));

#[derive(Clone, Copy, PartialEq, Eq)]
enum Status {
    Done,
    Cached,
    Paused,
}

struct Record<'a> {
    title: &'a str,
    literals: Vec<&'a str>,
    fields: Vec<&'a str>,
    status: Status,
    blank_after: bool,
}

pub(super) fn detect(sample: &[String]) -> bool {
    scope::detect_sampled(
        sample,
        |head| scope::skip_leading_preambles(head, is_preamble),
        is_build_header,
        |run| has_footer(run.iter().map(String::as_str)),
    )
}

fn is_preamble(line: &str) -> bool {
    line.starts_with("$ docker ")
        || scope::is_xtrace(line, &["docker"])
        || scope::is_exit_anchor(line)
}

fn is_build_header(line: &str) -> bool {
    scope::valid_line(line)
        && line.starts_with("#0 building with \"")
        && line.contains("\" instance using ")
        && line.ends_with(" driver")
}

fn is_number(value: &str) -> bool {
    !value.is_empty() && value.bytes().all(|byte| byte.is_ascii_digit())
}

fn step(line: &str) -> Option<(&str, &str)> {
    let (id, value) = line.strip_prefix('#')?.split_once(' ')?;
    (scope::valid_line(line) && is_number(id)).then_some((id, value))
}

fn done_seconds(value: &str) -> Option<&str> {
    let duration = value.strip_prefix("DONE ")?.strip_suffix('s')?;
    let (whole, fraction) = duration.split_once('.')?;
    (is_number(whole) && is_number(fraction)).then_some(duration)
}

fn has_footer<'a>(lines: impl DoubleEndedIterator<Item = &'a str>) -> bool {
    let mut rows = lines
        .rev()
        .map(|line| line.strip_suffix('\n').unwrap_or(line))
        .filter(|line| {
            !line.is_empty()
                && !line.starts_with("View build details: ")
                && !scope::is_exit_anchor(line)
        });
    let Some(tail) = rows.next() else {
        return false;
    };
    if failure::is_summary(tail) {
        return true;
    }
    let Some(last_done) = completed_step(tail) else {
        return false;
    };
    let Some(previous) = rows.next() else {
        return false;
    };
    let exporter = match step(previous) {
        Some((id, "resolving provenance for metadata file")) => {
            if id != last_done {
                return false;
            }
            let Some(exporter) = rows
                .next()
                .and_then(completed_step)
                .filter(|&id| id != last_done)
            else {
                return false;
            };
            exporter
        }
        _ if is_export_start(previous, last_done) => return true,
        _ => last_done,
    };
    rows.any(|line| is_export_start(line, exporter))
}

fn completed_step(line: &str) -> Option<&str> {
    let (id, value) = step(line)?;
    done_seconds(value).map(|_| id)
}

fn is_export_start(line: &str, exporter: &str) -> bool {
    step(line).is_some_and(|(id, title)| {
        id == exporter
            && (title.starts_with("exporting to ") || title.starts_with("exporting cache to "))
    })
}

fn numbered_instruction(title: &str) -> bool {
    let Some((label, instruction)) = title
        .strip_prefix('[')
        .and_then(|title| title.split_once("] "))
    else {
        return false;
    };
    !instruction.is_empty()
        && label
            .split_ascii_whitespace()
            .next_back()
            .and_then(|counter| counter.split_once('/'))
            .is_some_and(|(index, total)| is_number(index) && is_number(total))
}

fn record<'a>(lines: &[&'a str]) -> Option<(Record<'a>, usize)> {
    let [first, last, rest @ ..] = lines else {
        return None;
    };
    let (id, title) = step(scope::complete(first)?)?;
    let (result_id, result) = step(scope::complete(last)?)?;
    if id != result_id || !numbered_instruction(title) {
        return None;
    }
    let (status, duration) = if result == "CACHED" {
        (Status::Cached, None)
    } else if result == "..." {
        (Status::Paused, None)
    } else {
        (Status::Done, Some(done_seconds(result)?))
    };
    let mut literals = Vec::new();
    let mut fields = vec![id];
    let limit_without_duration = MAX_FIELDS - usize::from(duration.is_some());
    let mut start = 0;
    for digits in DIGITS.as_ref().ok()?.find_iter(title) {
        if fields.len() == limit_without_duration {
            return None;
        }
        literals.push(&title[start..digits.start()]);
        fields.push(digits.as_str());
        start = digits.end();
    }
    literals.push(&title[start..]);
    fields.extend(duration);
    let blank_after = rest.first() == Some(&"\n");
    Some((
        Record {
            title,
            literals,
            fields,
            status,
            blank_after,
        },
        2 + usize::from(blank_after),
    ))
}

// BuildKit repeats the instruction when a paused step resumes. Keep every
// occurrence in order, but only compact a block that resolves all pauses.
fn pauses_resolved(records: &[Record<'_>]) -> bool {
    let mut pending = HashMap::new();
    for record in records {
        let id = record.fields[0];
        if let Some(title) = pending.remove(id)
            && title != record.title
        {
            return false;
        }
        if record.status == Status::Paused {
            pending.insert(id, record.title);
        }
    }
    pending.is_empty()
}

pub(super) fn plan(lines: &[&str], diagnostic_mask: &[bool]) -> Vec<LayoutEdit> {
    // Expansion reads the whole transcript. Even a fenced example or a
    // header with trailing whitespace could be mistaken for a new block.
    if lines
        .iter()
        .any(|line| line.contains('\r') || line.starts_with(HEADER))
        || !has_footer(lines.iter().copied())
    {
        return Vec::new();
    }
    let mut edits = Vec::new();
    let mut open_fence = None;
    let mut index = 0;
    let failure = failure::context(lines);
    while index < lines.len() && edits.len() < scope::MAX_EDITS {
        if scope::step_fence(&mut open_fence, lines[index].trim_end_matches('\n')) {
            index += 1;
            continue;
        }
        let start = index;
        let mut records = Vec::new();
        let mut bytes = 0;
        for _ in 0..scope::MAX_ROWS {
            let Some((record, length)) = record(&lines[index..]) else {
                break;
            };
            let span = index..index + length;
            let candidate_bytes = lines[span.clone()]
                .iter()
                .map(|line| line.len())
                .sum::<usize>();
            if bytes + candidate_bytes > scope::MAX_BYTES
                || diagnostic_mask[span.clone()]
                    .iter()
                    .any(|&protected| protected)
            {
                break;
            }
            bytes += candidate_bytes;
            records.push(record);
            index = span.end;
        }
        if records.is_empty() {
            index += 1;
            continue;
        }
        let context = if edits.is_empty() {
            failure.as_ref()
        } else {
            None
        };
        if records.len() > 1
            && pauses_resolved(&records)
            && let Some(replacement) =
                smaller_rendering(&lines[start..index].concat(), &records, context)
        {
            edits.push(LayoutEdit {
                start,
                end: index,
                replacement,
            });
        }
    }
    edits
}

fn smaller_rendering(
    original: &str,
    records: &[Record<'_>],
    context: Option<&failure::Context<'_>>,
) -> Option<String> {
    let digit_templates = render(records, context);
    if saves_both(original, &digit_templates) {
        return Some(digit_templates);
    }

    // For builds whose instructions differ, share the step and outcome layout
    // and store the complete instruction as a field.
    let title_records = records
        .iter()
        .map(|record| {
            let mut fields = vec![record.fields[0], record.title];
            if record.status == Status::Done {
                fields.push(record.fields[record.fields.len() - 1]);
            }
            Record {
                title: record.title,
                literals: vec!["", ""],
                fields,
                status: record.status,
                blank_after: record.blank_after,
            }
        })
        .collect::<Vec<_>>();
    let title_templates = render(&title_records, context);
    saves_both(original, &title_templates).then_some(title_templates)
}

fn render(records: &[Record<'_>], context: Option<&failure::Context<'_>>) -> String {
    let mut groups: Vec<Vec<&Record<'_>>> = Vec::new();
    let ids = records
        .iter()
        .map(|record| {
            if let Some(id) = groups.iter().position(|group| {
                let first = group[0];
                record.literals == first.literals
                    && record.status == first.status
                    && record.blank_after == first.blank_after
            }) {
                groups[id].push(record);
                id
            } else {
                groups.push(vec![record]);
                groups.len() - 1
            }
        })
        .collect::<Vec<_>>();
    let (patterns, columns): (Vec<_>, Vec<_>) =
        groups.iter().map(|group| render_pattern(group)).unzip();
    let mut header = serde_json::Map::new();
    if let Some(context) = context {
        context.add_to(&mut header);
    }
    header.insert("rows".into(), records.len().into());
    header.insert("templates".into(), serde_json::json!(patterns));
    let mut output = format!("{HEADER}{}\n", serde_json::Value::Object(header));
    for (record, id) in records.iter().zip(ids) {
        output.push_str(&id.to_string());
        for &column in &columns[id] {
            output.push('\t');
            output.push_str(record.fields[column]);
        }
        output.push('\n');
    }
    output
}

fn render_pattern(group: &[&Record<'_>]) -> (String, Vec<usize>) {
    let first = group[0];
    let mut pattern = String::from("#");
    let mut columns = Vec::new();
    write_field(&mut pattern, &mut columns, group, 0);
    pattern.push(' ');
    for (index, literal) in first.literals.iter().enumerate() {
        write_literal(&mut pattern, literal);
        if index + 1 < first.literals.len() {
            write_field(&mut pattern, &mut columns, group, index + 1);
        }
    }
    pattern.push_str("\n#");
    write_field(&mut pattern, &mut columns, group, 0);
    match first.status {
        Status::Paused => pattern.push_str(" ...\n"),
        Status::Cached => pattern.push_str(" CACHED\n"),
        Status::Done => {
            pattern.push_str(" DONE ");
            write_field(&mut pattern, &mut columns, group, first.fields.len() - 1);
            pattern.push_str("s\n");
        }
    }
    if first.blank_after {
        pattern.push('\n');
    }
    (pattern, columns)
}

fn write_literal(pattern: &mut String, literal: &str) {
    for ch in literal.chars() {
        if matches!(ch, '{' | '}') {
            pattern.push(ch);
        }
        pattern.push(ch);
    }
}

fn write_field(
    pattern: &mut String,
    columns: &mut Vec<usize>,
    group: &[&Record<'_>],
    column: usize,
) {
    let first = group[0].fields[column];
    if group.iter().all(|record| record.fields[column] == first) {
        write_literal(pattern, first);
        return;
    }
    let slot = columns
        .iter()
        .position(|&candidate| {
            group
                .iter()
                .all(|record| record.fields[candidate] == record.fields[column])
        })
        .unwrap_or_else(|| {
            columns.push(column);
            columns.len() - 1
        });
    pattern.push('{');
    pattern.push_str(&slot.to_string());
    pattern.push('}');
}

#[cfg(test)]
mod tests;
