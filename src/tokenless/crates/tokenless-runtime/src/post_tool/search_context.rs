//! Numbered context searches returned by APIs. Shell commands and path lists
//! keep using the original search compressor. No filesystem lookup is needed.

use tokenless_protocol::estimate_tokens;

use super::content::{MAX_SCAN_LINES, line_is_search_hit, scan_prefix};

const HEADER: &str = "[Search results with context; all received rows retained; File= prefixes : matches and - context rows; -- group break]\n";

// The caller has already found a ':' or '-' delimiter.
fn numbered(suffix: &str) -> bool {
    let bytes = suffix.as_bytes();
    let digits = bytes[1..].iter().take_while(|b| b.is_ascii_digit()).count();
    digits > 0 && bytes.get(1 + digits) == Some(&bytes[0])
}

// With no separator, report.rs-2-7-text could be line 2 of report.rs
// or line 7 of the adjacent report.rs-2. Check both file orders.
fn also_context_for(path: &str, suffix: &str, neighbor: &str) -> bool {
    neighbor
        .strip_prefix(path)
        .and_then(|extra| suffix.strip_prefix(extra))
        .is_some_and(|rest| rest.starts_with('-') && numbered(rest))
}

/// A record keeps the delimiter and the original number spelling in its suffix.
/// The first colon or -digits- ends the path. A path with its own -digits-
/// can look like context for a shorter filename. Validate the listing below.
fn record(line: &str) -> Option<(&str, &str)> {
    for (i, separator) in line.match_indices([':', '-']) {
        let suffix = &line[i..];
        if !numbered(suffix) {
            if separator == ":" {
                return None;
            }
            continue;
        }
        let path = &line[..i];
        if !path.contains(['/', '.']) || path.trim() != path || path.chars().any(char::is_control) {
            return None;
        }
        return Some((path, suffix));
    }
    None
}

/// Inspect complete rows only. A long run of before-context can push its
/// first match outside the window. Only full validation may accept it.
pub(super) fn recognizes(input: &str) -> bool {
    if input.starts_with('\u{feff}') {
        return false;
    }
    let prefix = scan_prefix(input);
    let mut count = 0;
    let mut context = false;
    let mut hit = false;
    for line in prefix.split_inclusive('\n').take(MAX_SCAN_LINES) {
        if !line.ends_with('\n') && prefix.len() < input.len() {
            break;
        }
        let body = line.trim_ascii_end();
        if body == "--" {
            continue;
        }
        let Some((_, suffix)) = record(body) else {
            return false;
        };
        count += 1;
        context |= suffix.starts_with('-');
        hit |= suffix.starts_with(':');
        if count >= 3 && hit && context {
            return true;
        }
    }
    context && (prefix.len() < input.len() || count >= MAX_SCAN_LINES)
}

// record() already checked the delimiter and digits. Only compare numbers
// when a context row could also be a hit in a longer filename.
fn line_number(suffix: &str) -> Option<u64> {
    suffix[1..].split_once([':', '-'])?.0.parse().ok()
}

pub(super) fn compress(input: &str) -> Option<String> {
    let mut output = String::from(HEADER);
    let mut last_header = None;
    let mut group_path = None;
    let mut previous = None;
    let mut previous_ambiguous = false;
    let mut ambiguous_edge = false;
    let mut separated = false;
    let mut anchored = false;
    let mut has_context = false;
    let mut count = 0;
    for line in input.split_inclusive('\n') {
        let body = line
            .strip_suffix("\r\n")
            .or_else(|| line.strip_suffix('\n'))
            .unwrap_or(line);
        if body.chars().any(|c| c.is_control() && c != '\t') {
            return None;
        }
        if body == "--" {
            if !anchored {
                return None;
            }
            output.push_str(line);
            separated = true;
            group_path = None;
            anchored = false;
            continue;
        }
        let (path, suffix) = record(body)?;
        if group_path != Some(path) {
            if let Some(prior) = group_path
                && (!anchored
                    || also_context_for(prior, previous?, path)
                    || also_context_for(path, suffix, prior))
            {
                return None;
            }
            anchored = false;
            group_path = Some(path);
            ambiguous_edge |= previous_ambiguous;
            previous = None;
        }
        if last_header != Some(path) {
            output.push_str("File=");
            output.push_str(&serde_json::to_string(path).ok()?);
            output.push('\n');
            last_header = Some(path);
        }
        let context = suffix.starts_with('-');
        let ambiguous = context && line_is_search_hit(body);
        // Even a genuine context block can be followed by a hit in
        // report.rs-2026-copy:1:text without a group separator. Require
        // consecutive numbers at each ambiguous boundary, while still
        // allowing duplicate and overlapping rows elsewhere.
        if let Some(prior) = previous
            && (ambiguous || previous_ambiguous)
            && line_number(prior)?.checked_add(1)? != line_number(suffix)?
        {
            return None;
        }
        ambiguous_edge |= previous.is_none() && ambiguous;
        previous = Some(suffix);
        previous_ambiguous = ambiguous;
        anchored |= !context;
        has_context |= context && !ambiguous;
        count += 1;
        output.push_str(&line[path.len()..]);
        if output.len() >= input.len() {
            return None;
        }
    }
    // With group separators disabled even the next consecutive number
    // can start a different filename. Do not infer a file boundary from it.
    if !separated && (ambiguous_edge || previous_ambiguous) {
        return None;
    }
    (count >= 3 && has_context && anchored && estimate_tokens(&output) < estimate_tokens(input))
        .then_some(output)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn record_uses_the_first_anchor_without_guessing_past_it() {
        assert_eq!(
            record("db/migrate/2026-12-08_x.sql:1:y"),
            Some(("db/migrate/2026", "-12-08_x.sql:1:y"))
        );
        assert_eq!(
            record("logs/2026-12-08/app.log:12:x"),
            Some(("logs/2026", "-12-08/app.log:12:x"))
        );
        assert_eq!(record("dir/a.rs:01:x-3-y"), Some(("dir/a.rs", ":01:x-3-y")));
        for row in ["report-2024-05.md:7:t", "dir/a:b.rs:1:x", "a/b.rs"] {
            assert_eq!(record(row), None, "{row}");
        }
    }
}
