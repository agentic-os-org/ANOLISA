//! Keep Go test events in order while sharing exact package literals.

use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

use regex::{Match, Regex};
use serde_json::Value;

use super::{LayoutEdit, saves_both, scope};

pub(super) const HEADER: &str = "Go test JSONL packages (1-based Package IDs): ";

// Go's TestEvent serializer puts Time (when present), Action, then Package.
// The action grammar excludes hyphenated Go build and tool events.
static PREFIX: LazyLock<Result<Regex, regex::Error>> = LazyLock::new(|| {
    Regex::new(r#"^\{(?:"Time":"[^"\\]+",)?"Action":"([a-z]+)","Package":("(?:[^"\\]|\\.)+")"#)
});

struct Event<'a> {
    action: &'a str,
    package: Match<'a>,
    diagnostic: bool,
}

fn event(line: &str) -> Option<Event<'_>> {
    if !line.starts_with('{') || !scope::valid_line(line) {
        return None;
    }
    let fields = PREFIX.as_ref().ok()?.captures(line)?;
    let action = fields.get(1)?.as_str();
    if !matches!(
        action,
        "start" | "run" | "pause" | "cont" | "pass" | "bench" | "fail" | "output" | "skip"
    ) {
        return None;
    }
    let parsed = serde_json::from_str::<Value>(line).ok()?;
    let diagnostic = action == "fail"
        || (action == "output"
            && matches!(
                parsed.get("OutputType").and_then(Value::as_str),
                Some("error" | "error-continue")
            ));
    Some(Event {
        action,
        package: fields.get(2)?,
        diagnostic,
    })
}

fn is_build_event(line: &str) -> bool {
    // Go serializes BuildEvents with ImportPath first. Skip them during
    // detection, including package-less build errors with an empty path.
    if !line.starts_with(r#"{"ImportPath":"#) {
        return false;
    }
    let Ok(record) = serde_json::from_str::<Value>(line) else {
        return false;
    };
    record["ImportPath"].is_string()
        && match record["Action"].as_str() {
            Some("build-output") => record["Output"].is_string(),
            Some("build-fail") => true,
            _ => false,
        }
}

pub(super) fn detect(input: &str) -> bool {
    let head = &input[..input.floor_char_boundary(scope::MAX_BYTES)];
    let mut records = head
        .split_inclusive('\n')
        .map_while(|line| line.strip_suffix('\n'))
        .filter(|line| !line.trim().is_empty())
        .map(|line| line.strip_suffix('\r').unwrap_or(line))
        .filter(|line| !is_build_event(line));
    records
        .next()
        .and_then(event)
        .is_some_and(|event| event.action == "start")
        && records.next().and_then(event).is_some()
}

fn unfenced_records<'a, 'text>(
    lines: &'a [&'text str],
) -> impl Iterator<Item = Option<&'text str>> + 'a {
    let mut fence = None;
    lines.iter().map(move |&raw| {
        let body = raw.strip_suffix('\n').unwrap_or(raw);
        let body = body.strip_suffix('\r').unwrap_or(body);
        (!scope::step_fence(&mut fence, body)).then_some(body)
    })
}

pub(super) fn plan(lines: &[&str], diagnostic_mask: &[bool]) -> Vec<LayoutEdit> {
    if scope::is_compacted(lines, HEADER) {
        return Vec::new();
    }
    // Older Go versions use ordinary output events for diagnostics. A
    // failure can arrive after its output and after other packages' events,
    // so collect failed packages before editing any rows. A complete final
    // failure without LF can protect earlier output but stays unedited itself.
    let failed: HashSet<_> = unfenced_records(lines)
        .flatten()
        .filter(|line| line.contains(r#""Action":"fail""#))
        .filter_map(event)
        .filter(|event| event.action == "fail")
        .map(|event| event.package.as_str())
        .collect();
    let records = unfenced_records(lines).zip(diagnostic_mask);
    let mut edits = Vec::new();
    let mut block = Vec::new();
    let mut start = 0;
    let mut bytes = 0;
    for (index, ((record, &diagnostic), &raw)) in records.zip(lines).enumerate() {
        let entry = if diagnostic || !raw.ends_with('\n') {
            None
        } else {
            record.and_then(event)
        };
        if entry.is_none() || block.len() == scope::MAX_ROWS || bytes + raw.len() > scope::MAX_BYTES
        {
            if let Some(edit) = render(lines, start, &block) {
                edits.push(edit);
                if edits.len() == scope::MAX_EDITS {
                    return edits;
                }
            }
            block.clear();
            bytes = 0;
        }
        if let Some(entry) = entry {
            if block.is_empty() {
                start = index;
            }
            // Protected native rows can share a block with adjacent events.
            // Keep their string-valued Package intact without splitting it.
            let keep = entry.diagnostic
                || (entry.action == "output" && failed.contains(entry.package.as_str()));
            block.push((!keep).then_some(entry.package));
            bytes += raw.len();
        }
    }
    if let Some(edit) = render(lines, start, &block) {
        edits.push(edit);
    }
    edits
}

fn render(lines: &[&str], start: usize, block: &[Option<Match<'_>>]) -> Option<LayoutEdit> {
    if block.len() < 2 {
        return None;
    }
    let mut counts = HashMap::new();
    for package in block.iter().flatten() {
        *counts.entry(package.as_str()).or_insert(0) += 1;
    }
    let mut ids = HashMap::new();
    let mut literals = Vec::new();
    for package in block.iter().flatten().map(Match::as_str) {
        if ids.contains_key(package) {
            continue;
        }
        let id = (literals.len() + 1).to_string();
        let count = counts[package];
        // Include the dictionary entry and comma in each package's byte cost.
        if count * id.len() + package.len() + 1 < count * package.len() {
            ids.insert(package, id);
            literals.push(package);
        }
    }
    if literals.is_empty() {
        return None;
    }
    let end = start + block.len();
    let original = &lines[start..end];
    let mut replacement = format!(
        "{HEADER}{{\"rows\":{},\"packages\":[{}]}}\n",
        block.len(),
        literals.join(",")
    );
    for (&line, package) in original.iter().zip(block) {
        if let Some(package) = package
            && let Some(id) = ids.get(package.as_str())
        {
            replacement.push_str(&line[..package.start()]);
            replacement.push_str(id);
            replacement.push_str(&line[package.end()..]);
        } else {
            replacement.push_str(line);
        }
    }
    saves_both(&original.concat(), &replacement).then_some(LayoutEdit {
        start,
        end,
        replacement,
    })
}

#[cfg(test)]
mod tests;
