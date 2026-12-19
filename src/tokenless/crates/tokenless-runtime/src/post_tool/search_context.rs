//! Numbered context searches returned by APIs. Shell commands and path lists
//! keep using the original search compressor. No filesystem lookup is needed.

use tokenless_protocol::estimate_tokens;

use super::content::{MAX_SCAN_LINES, line_is_search_hit, scan_prefix};

const HEADER: &str = "[Search results with context; all received rows retained; File= prefixes : matches and - context rows; -- group break]\n";

/// A record keeps the delimiter and the original number spelling in its suffix.
/// The first colon or -digits- ends the path. A path with its own -digits-
/// can look like context for a shorter filename. Validate the listing below.
fn record(line: &str) -> Option<(&str, &str)> {
    let bytes = line.as_bytes();
    for (i, separator) in line.match_indices([':', '-']) {
        let digits = bytes[i + 1..]
            .iter()
            .take_while(|b| b.is_ascii_digit())
            .count();
        if digits == 0 || bytes.get(i + 1 + digits) != Some(&bytes[i]) {
            if separator == ":" {
                return None;
            }
            continue;
        }
        let path = &line[..i];
        if !path.contains(['/', '.']) || path.trim() != path || path.chars().any(char::is_control) {
            return None;
        }
        return Some((path, &line[i..]));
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

pub(super) fn compress(input: &str) -> Option<String> {
    let mut output = String::from(HEADER);
    let mut last_header = None;
    let mut group_path = None;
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
            group_path = None;
            anchored = false;
            continue;
        }
        let (path, suffix) = record(body)?;
        if group_path != Some(path) {
            if group_path.is_some() && !anchored {
                return None;
            }
            anchored = false;
            group_path = Some(path);
        }
        if last_header != Some(path) {
            output.push_str("File=");
            output.push_str(&serde_json::to_string(path).ok()?);
            output.push('\n');
            last_header = Some(path);
        }
        anchored |= suffix.starts_with(':');
        // A hit in report.rs-2026-copy:1:text can look like context
        // for report.rs. Require a row that rules out an ordinary listing.
        if !has_context && suffix.starts_with('-') {
            has_context = !line_is_search_hit(body);
        }
        count += 1;
        output.push_str(&line[path.len()..]);
        if output.len() >= input.len() {
            return None;
        }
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
