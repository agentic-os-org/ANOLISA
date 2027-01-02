//! Keep Go test events in order while sharing exact package literals.

use std::borrow::Cow;
use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

use regex::{Match, Regex};
use serde_json::Value;

use super::{LayoutEdit, saves_both, scope};
use crate::terminal_cleanup::clean_terminal;

pub(super) const HEADER: &str = "Go test JSONL packages (1-based Package IDs): ";

// Go's TestEvent serializer puts Time (when present), Action, then Package.
// The action grammar excludes hyphenated Go build and tool events.
static PREFIX: LazyLock<Result<Regex, regex::Error>> = LazyLock::new(|| {
    Regex::new(r#"^\{(?:"Time":"[^"\\]+",)?"Action":"([a-z]+)","Package":("(?:[^"\\]|\\.)+")"#)
});

// Native events are flat. Borrow their common fields rather than building
// a map per row. Unusual shapes fall back to the original parser below.
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct NativeEvent<'a> {
    #[serde(rename = "Time")]
    _time: Option<&'a str>,
    #[serde(rename = "Action")]
    _action: &'a str,
    #[serde(rename = "Package")]
    _package: &'a str,
    #[serde(rename = "Test")]
    _test: Option<&'a str>,
    #[serde(rename = "Elapsed")]
    _elapsed: Option<f64>,
    #[serde(rename = "Output")]
    _output: Option<String>,
    #[serde(rename = "OutputType")]
    output_type: Option<&'a str>,
}

fn diagnostic_output(line: &str) -> Option<bool> {
    let parsed;
    let kind = match serde_json::from_str::<NativeEvent<'_>>(line) {
        Ok(event) => event.output_type,
        Err(_) => {
            // Accept extensions and escaped keys without skipping validation
            // of late fields or changing how duplicate keys are resolved.
            parsed = serde_json::from_str::<Value>(line).ok()?;
            parsed.get("OutputType").and_then(Value::as_str)
        }
    };
    Some(matches!(kind, Some("error" | "error-continue")))
}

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
    let is_error = diagnostic_output(line)?;
    let diagnostic = action == "fail" || (action == "output" && is_error);
    Some(Event {
        action,
        package: fields.get(2)?,
        diagnostic,
    })
}

// The route recognizes Go after SGR cleanup, but layout edits use raw rows.
// Read failure evidence in the same view as detection. Never edit a styled
// row or take its byte offsets from the cleaned text.
fn failure_evidence(line: &str) -> Option<Cow<'_, str>> {
    if line.contains('\x1b') {
        return failed_package(&clean_terminal(line)).map(|name| Cow::Owned(name.to_owned()));
    }
    failed_package(line).map(Cow::Borrowed)
}

fn failed_package(line: &str) -> Option<&str> {
    if !line.contains(r#""Action":"fail""#) {
        return None;
    }
    if line.len() > scope::MAX_LINE_BYTES {
        // An oversized Test name can push a fail row past the edit limit.
        // Use the native prefix only to protect output. Never parse the
        // unbounded suffix or make the oversized row eligible for edits.
        let fields = PREFIX.as_ref().ok()?.captures(line)?;
        return (fields.get(1)?.as_str() == "fail").then_some(fields.get(2)?.as_str());
    }
    let entry = event(line)?;
    (entry.action == "fail").then_some(entry.package.as_str())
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
        .filter_map(failure_evidence)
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
