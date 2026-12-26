//! Lossless compaction of unindented pipe tables inside mixed responses.
//!
//! For standalone tables (#9125), extract `compact` into tokenless-compressors
//! and share it. Paragraph boundaries and scan limits stay in the mixed route.

use tokenless_protocol::estimate_tokens;

/// Count Markdown lines even inside regions the LF scanner skips. A bare
/// CR on a fence or HTML line can hide a block boundary, including a close
/// that turns the next visible fence into an opener. Earlier tables and
/// ordinary terminal progress redraws remain eligible.
pub(super) fn opening_limit(window: &str) -> usize {
    let mut lines = 0;
    let mut end = 0;
    for raw in window.split_inclusive('\n') {
        if lines >= super::MAX_SCAN_LINES {
            break;
        }
        let line = raw.strip_suffix("\r\n").unwrap_or(raw);
        let extra = line.matches('\r').count();
        if extra > 0 && (line.contains("```") || line.contains("~~~") || line.contains('<')) {
            break;
        }
        lines += 1 + extra;
        end += raw.len();
    }
    end
}

/// A list item can start a fence on a later line. Its opener and closer
/// are indented relative to the item, so only one of them might look
/// like a top-level fence. In that case the next example can look like
/// ordinary prose. Stop considering tables at the first ambiguous fence.
pub(super) fn list_fence(line: &str, saw_list: &mut bool) -> bool {
    // A progress redraw can put the list marker after a bare CR.
    // Keep the delimiter so an empty list item still counts.
    line.split_inclusive('\r')
        .any(|part| list_fence_on_line(part, saw_list))
}

fn list_fence_on_line(line: &str, saw_list: &mut bool) -> bool {
    let text = line.trim_start_matches([' ', '\t']);
    if *saw_list && text.len() < line.len() && super::opening_fence(text).is_some() {
        return true;
    }
    let Some((marker, rest)) = text.split_once([' ', '\t', '\r', '\n']) else {
        return false;
    };
    let ordered = marker
        .strip_suffix(['.', ')'])
        .is_some_and(|n| (1..=9).contains(&n.len()) && n.bytes().all(|b| b.is_ascii_digit()));
    if ordered || matches!(marker, "-" | "*" | "+") {
        *saw_list = true;
        return super::opening_fence(rest.trim_start_matches([' ', '\t'])).is_some();
    }
    false
}

/// A log priority such as `<6>` cannot open an HTML block. A closed comment
/// occupies only this line. For ordinary tags a following blank line ends
/// the block, but raw text elements and declarations may span blank lines.
pub(super) fn may_span_html(line: &str, following: &str) -> bool {
    let Some(tag) = line.strip_prefix('<') else {
        return false;
    };
    if let Some(comment) = tag.strip_prefix("!--") {
        return !comment.contains("-->");
    }
    if tag.starts_with(['!', '?']) {
        return true;
    }
    let name = tag.strip_prefix('/').unwrap_or(tag);
    if !name.as_bytes().first().is_some_and(u8::is_ascii_alphabetic) {
        return false;
    }
    ["script", "pre", "style", "textarea"].iter().any(|raw| {
        tag.get(..raw.len())
            .is_some_and(|start| start.eq_ignore_ascii_case(raw))
    }) || following
        .lines()
        .next()
        .is_none_or(|next| !next.trim_matches([' ', '\t']).is_empty())
}

/// Start at a document or paragraph boundary. Require a *complete* blank
/// line or actual EOF after the last pipe row. Adjacent prose can still be
/// a GFM body row, and the end of the scan window is not a terminator.
pub(super) fn block(prefix: &str, start: usize, complete: bool) -> Option<&str> {
    let before = &prefix[..start];
    if !before.is_empty()
        && !before
            .strip_suffix('\n')?
            .rsplit('\n')
            .next()?
            .trim_matches([' ', '\t', '\r'])
            .is_empty()
    {
        return None;
    }

    let rest = &prefix[start..];
    let mut end = 0;
    let mut rows = 0;
    for line in rest.split_inclusive('\n') {
        if !line.starts_with('|') {
            if line.ends_with('\n') && line.trim_matches([' ', '\t', '\r', '\n']).is_empty() {
                break;
            }
            return None;
        }
        end += line.len();
        rows += 1;
    }
    if rows < 3 || (end == rest.len() && !complete) {
        return None;
    }
    // Leave standalone tables to the whole-document route, even when
    // they exceed its line budget.
    if before.trim_ascii_start().is_empty() && rest[end..].trim_ascii_start().is_empty() {
        return None;
    }
    Some(&rest[..end])
}

/// Trim only ASCII spaces. Trimming Unicode whitespace loses cell text,
/// and removing padding after a backslash can escape the next separator.
pub(super) fn compact(table: &str) -> Option<String> {
    let mut out = String::with_capacity(table.len());
    let mut columns = 0;
    for (index, raw) in table.split_inclusive('\n').enumerate() {
        let line = raw
            .strip_suffix("\r\n")
            .or_else(|| raw.strip_suffix('\n'))
            .unwrap_or(raw);
        let row = line.trim_end_matches(' ');
        if !row.ends_with('|') || row.bytes().any(|b| b.is_ascii_control()) {
            return None;
        }
        out.push('|');
        let mut start = 1;
        let mut count = 0;
        for (pipe, _) in row.match_indices('|').skip(1) {
            let source = &row[start..pipe];
            if source.ends_with('\\') {
                // Renderers disagree on runs of backslashes before a pipe.
                if source.ends_with("\\\\") {
                    return None;
                }
                continue;
            }
            let cell = source.trim_matches(' ');
            if cell.ends_with('\\') {
                return None;
            }
            if index == 1 {
                let middle = cell.strip_prefix(':').unwrap_or(cell);
                let hyphens = middle.strip_suffix(':').unwrap_or(middle);
                if hyphens.len() < 3 || !hyphens.bytes().all(|c| c == b'-') {
                    return None;
                }
                if cell.starts_with(':') {
                    out.push(':');
                }
                out.push_str("---");
                if cell.ends_with(':') {
                    out.push(':');
                }
            } else {
                out.push_str(cell);
            }
            out.push('|');
            start = pipe + 1;
            count += 1;
        }
        if start != row.len() || count < 2 || (index != 0 && count != columns) {
            return None;
        }
        columns = count;
        // Spaces after the closing pipe belong to the line, outside the cells.
        out.push_str(&raw[row.len()..]);
    }
    // Every removal above is an ASCII space or hyphen.
    (out.len() < table.len() && estimate_tokens(&out) < estimate_tokens(table)).then_some(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn true_eof_ends_the_last_row_without_a_newline() {
        for nl in ["\n", "\r\n"] {
            let intro = format!("Report{nl}{nl}");
            let table = format!("|  ID  |   name   |{nl}|:-------|------:|{nl}|  01  |  value  |");
            let input = format!("{intro}{table}");
            assert_eq!(block(&input, intro.len(), false), None);
            let body = block(&input, intro.len(), true).unwrap();
            assert_eq!(body, table);
            assert_eq!(
                compact(body).unwrap(),
                format!("|ID|name|{nl}|:---|---:|{nl}|01|value|")
            );
        }
    }

    #[test]
    fn keeps_nonbreaking_spaces_and_the_line_tail_after_the_pipe() {
        let table =
            "|   \u{a0}ID\u{a0}   |     name    |   \n|:--------|--------:|  \n|  1  | a | ";
        assert_eq!(
            compact(table).unwrap(),
            "|\u{a0}ID\u{a0}|name|   \n|:---|---:|  \n|1|a| "
        );
    }
}
