//! Share repeated profile literals in Cargo's native compiler-artifact events.

use std::collections::HashMap;
use std::sync::LazyLock;

use regex::Regex;
use serde::Deserialize;
use serde::de::IgnoredAny;
use serde_json::Deserializer;

use super::{LayoutEdit, saves_both, scope};

pub(super) const HEADER: &str = "Cargo artifact profiles (1-based profile IDs): ";

#[derive(Deserialize)]
struct Message<'a> {
    reason: &'a str,
    // Escaped IDs cannot borrow the decoded text. Only validate it here.
    // Rendering copies the original bytes around the profile literal.
    package_id: Option<String>,
    filenames: Option<Vec<IgnoredAny>>,
    profile: Option<IgnoredAny>,
}

struct Profile<'a> {
    start: usize,
    literal: &'a str,
}

enum Record<'a> {
    Artifact(Profile<'a>),
    Verbatim,
}

impl<'a> Record<'a> {
    fn profile(&self) -> Option<&Profile<'a>> {
        match self {
            Self::Artifact(profile) => Some(profile),
            Self::Verbatim => None,
        }
    }
}

fn profile_literal(line: &str) -> Option<&str> {
    // Walk the validated object's top-level members. The streaming decoder's
    // byte offsets retain the literal text without a Cargo-wide JSON feature.
    let mut members = line.strip_prefix('{')?.trim_start();
    loop {
        let mut keys = Deserializer::from_str(members).into_iter::<String>();
        let key = keys.next()?.ok()?;
        let value = members[keys.byte_offset()..]
            .trim_start()
            .strip_prefix(':')?
            .trim_start();
        let mut values = Deserializer::from_str(value).into_iter::<IgnoredAny>();
        values.next()?.ok()?;
        let end = values.byte_offset();
        if key == "profile" {
            return Some(&value[..end]);
        }
        members = value[end..].trim_start().strip_prefix(',')?.trim_start();
    }
}

fn record(line: &str) -> Option<Record<'_>> {
    if !line.starts_with(r#"{"reason":"#) {
        return None;
    }
    let message: Message<'_> = serde_json::from_str(line).ok()?;
    match message.reason {
        "compiler-artifact" => {
            if message.package_id?.is_empty()
                || message.filenames.is_none()
                || message.profile.is_none()
            {
                return None;
            }
            let literal = profile_literal(line)?;
            if !literal.starts_with('{') {
                return None;
            }
            let start = literal.as_ptr() as usize - line.as_ptr() as usize;
            Some(Record::Artifact(Profile { start, literal }))
        }
        "compiler-message" | "build-script-executed" | "build-finished" => Some(Record::Verbatim),
        _ => None,
    }
}

// Cargo writes these right-aligned status lines to stderr. When the host
// combines both streams they may also separate the first two JSON events.
fn is_progress(line: &str) -> bool {
    static PACKAGE: LazyLock<Result<Regex, regex::Error>> = LazyLock::new(|| {
        Regex::new(concat!(
            r"^[\w-]+ v[0-9]+\.[0-9]+\.[0-9]+",
            r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?(?: \(.+\))?$",
        ))
    });
    let Some(package) = line
        .strip_prefix("    Checking ")
        .or_else(|| line.strip_prefix("   Compiling "))
    else {
        return false;
    };
    scope::valid_line(line) && PACKAGE.as_ref().is_ok_and(|re| re.is_match(package))
}

pub(super) fn detect(input: &str) -> bool {
    // Only detection consumes the mark. The planner leaves the marked
    // first row verbatim so no dictionary can displace the leading BOM.
    let input = input.strip_prefix('\u{feff}').unwrap_or(input);
    let head = &input[..input.floor_char_boundary(scope::MAX_BYTES)];
    let mut records = head
        .split_inclusive('\n')
        .map_while(|line| line.strip_suffix('\n'))
        .map(|line| line.strip_suffix('\r').unwrap_or(line))
        .filter(|line| !line.trim().is_empty() && !is_progress(line))
        .map_while(record);
    let Some(first) = records.next() else {
        return false;
    };
    // Leave a single artifact to the ordinary JSON document route.
    records.any(|row| first.profile().is_some() || row.profile().is_some())
}

pub(super) fn plan(lines: &[&str], diagnostic_mask: &[bool]) -> Vec<LayoutEdit> {
    if scope::is_compacted(lines, HEADER) {
        return Vec::new();
    }
    let mut edits = Vec::new();
    let mut rows = Vec::new();
    let mut start = 0;
    let mut bytes = 0;
    let mut fence = None;
    for (index, (&raw, &diagnostic)) in lines.iter().zip(diagnostic_mask).enumerate() {
        let body = raw.strip_suffix('\n').unwrap_or(raw);
        let body = body.strip_suffix('\r').unwrap_or(body);
        let fenced = scope::step_fence(&mut fence, body);
        let entry = (!fenced && !diagnostic && raw.ends_with('\n') && scope::valid_line(body))
            .then(|| record(body))
            .flatten();
        if entry.is_none() || rows.len() == scope::MAX_ROWS || bytes + raw.len() > scope::MAX_BYTES
        {
            if let Some(edit) = render(lines, start, &rows) {
                edits.push(edit);
                if edits.len() == scope::MAX_EDITS {
                    return edits;
                }
            }
            rows.clear();
            bytes = 0;
        }
        if let Some(entry) = entry {
            if rows.is_empty() {
                start = index;
            }
            rows.push(entry);
            bytes += raw.len();
        }
    }
    if let Some(edit) = render(lines, start, &rows) {
        edits.push(edit);
    }
    edits
}

fn render(lines: &[&str], start: usize, rows: &[Record<'_>]) -> Option<LayoutEdit> {
    let mut counts = HashMap::new();
    for profile in rows.iter().filter_map(Record::profile) {
        *counts.entry(profile.literal).or_insert(0_usize) += 1;
    }

    let mut ids = HashMap::new();
    let mut profiles = Vec::new();
    for profile in rows.iter().filter_map(Record::profile) {
        let literal = profile.literal;
        if ids.contains_key(literal) {
            continue;
        }
        let id = (profiles.len() + 1).to_string();
        let count = counts[literal];
        // Count the raw object and its separator in the header as well.
        if count * id.len() + literal.len() + 1 < count * literal.len() {
            ids.insert(literal, id);
            profiles.push(literal);
        }
    }
    if profiles.is_empty() {
        return None;
    }

    let end = start + rows.len();
    let original = &lines[start..end];
    let mut replacement = format!(
        "{HEADER}{{\"rows\":{},\"profiles\":[{}]}}\n",
        rows.len(),
        profiles.join(",")
    );
    for (&line, row) in original.iter().zip(rows) {
        if let Some(profile) = row.profile()
            && let Some(id) = ids.get(profile.literal)
        {
            replacement.push_str(&line[..profile.start]);
            replacement.push_str(id);
            replacement.push_str(&line[profile.start + profile.literal.len()..]);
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
