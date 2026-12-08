//! Format and header parsers for Git, combined-merge, and bare unified diffs.

use std::borrow::Cow;

use super::ansi;

const GIT_META_PREFIXES: &[&str] = &[
    "index ",
    "--- ",
    "+++ ",
    "old mode ",
    "new mode ",
    "new file mode ",
    "deleted file mode ",
    "similarity index ",
    "dissimilarity index ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
];

const COMBINED_META_PREFIXES: &[&str] = &[
    "index ",
    "mode ",
    "--- ",
    "+++ ",
    "old mode ",
    "new mode ",
    "new file mode ",
    "deleted file mode ",
    "similarity index ",
    "dissimilarity index ",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
];

const GIT_IDENTITY_OR_DATE_HEADERS: &[&str] = &["Author:", "From:", "Tagger:", "Date:"];

const GIT_OTHER_PREAMBLE_HEADERS: &[&str] = &[
    "Merge:",
    "AuthorDate:",
    "Commit:",
    "CommitDate:",
    "Subject:",
    "To:",
    "Cc:",
    "Message-Id:",
    "Message-ID:",
    "In-Reply-To:",
    "References:",
    "MIME-Version:",
    "Content-Type:",
    "Content-Transfer-Encoding:",
];

/// Maximum number of leading `@` markers accepted in a combined hunk header.
const MAX_COMBINED_HUNK_ATS: usize = 64;

pub(super) fn is_eof_marker(line: &str) -> bool {
    line.trim_end_matches(['\r', '\n']) == "\\ No newline at end of file"
}

pub(super) fn is_blank_context(line: &str) -> bool {
    line == "\n" || line == "\r\n"
}

pub(super) fn is_git_meta_line(line: &str) -> bool {
    line.ends_with('\n')
        && GIT_META_PREFIXES
            .iter()
            .any(|prefix| line.starts_with(prefix))
}

pub(super) fn is_combined_meta_line(line: &str) -> bool {
    line.ends_with('\n')
        && COMBINED_META_PREFIXES
            .iter()
            .any(|prefix| line.starts_with(prefix))
}

pub(super) fn is_combined_diff_start(line: &str) -> bool {
    let stripped = ansi::strip_leading_sgr(line);
    stripped.starts_with("diff --cc ") || stripped.starts_with("diff --combined ")
}

/// Validates a complete, newline-terminated `Binary files <old> and <new> differ` line.
pub(super) fn is_git_binary_summary(line: &str) -> bool {
    if !line.ends_with('\n') {
        return false;
    }
    let trimmed = line.trim_end_matches(['\r', '\n']);
    let Some(rest) = trimmed.strip_prefix("Binary files ") else {
        return false;
    };
    let Some(paths) = rest.strip_suffix(" differ") else {
        return false;
    };
    paths
        .split_once(" and ")
        .is_some_and(|(left, right)| !left.is_empty() && !right.is_empty())
}

pub(super) fn is_submodule_notice(line: &str) -> bool {
    if !line.ends_with('\n') {
        return false;
    }
    let (cleaned, _) = ansi::clean_framing_line(line);
    let trimmed = cleaned.trim_end_matches(['\r', '\n']);
    let Some(rest) = trimmed.strip_prefix("Submodule ") else {
        return false;
    };
    rest.strip_suffix(" contains modified content")
        .or_else(|| rest.strip_suffix(" contains untracked content"))
        .is_some_and(|path| !path.is_empty())
}

pub(super) fn is_submodule_meta(meta: &[Cow<'_, str>]) -> bool {
    meta.iter().any(|line| {
        let trimmed = line.trim_end_matches(['\r', '\n']);
        matches!(
            trimmed,
            "new file mode 160000"
                | "deleted file mode 160000"
                | "old mode 160000"
                | "new mode 160000"
        ) || (trimmed.starts_with("index ") && trimmed.ends_with(" 160000"))
    })
}

pub(super) fn is_git_section_start(line: &str) -> bool {
    let stripped = ansi::strip_leading_sgr(line);
    stripped.starts_with("diff --git ") || is_combined_diff_start(line) || is_submodule_notice(line)
}

/// Validates a complete, newline-terminated Git commit, annotated tag, or
/// inline `git format-patch` header block ending at a blank separator line.
///
/// Requires at least one `Author:`, `From:`, `Tagger:`, or `Date:` header and
/// a newline-terminated blank separator line so both prose embedding
/// `diff --git ` and truncated header blocks fail open.
pub(super) fn parse_git_preamble_header(lines: &[&str], start: usize) -> Option<usize> {
    let raw_first = *lines.get(start)?;
    if !raw_first.ends_with('\n') {
        return None;
    }
    let (cleaned_first, _) = ansi::clean_commit_header_line(raw_first);
    let first = cleaned_first.trim_end_matches(['\r', '\n']);
    let is_format_patch = is_format_patch_from_line(first);
    if !is_format_patch && !is_commit_header_line(first) && !is_tag_header_line(first) {
        return None;
    }

    let mut i = start + 1;
    let mut has_identity_or_date = false;
    let mut seen_header = false;
    while i < lines.len() {
        let raw = lines[i];
        if !raw.ends_with('\n') {
            return None;
        }
        let (cleaned, _) = ansi::clean_framing_line(raw);
        let trimmed = cleaned.trim_end_matches(['\r', '\n']);
        if trimmed.is_empty() {
            return has_identity_or_date.then_some(i);
        }
        if has_header_prefix(trimmed, GIT_IDENTITY_OR_DATE_HEADERS) {
            has_identity_or_date = true;
            seen_header = true;
        } else if has_header_prefix(trimmed, GIT_OTHER_PREAMBLE_HEADERS)
            || (is_format_patch && seen_header && trimmed.starts_with([' ', '\t']))
        {
            seen_header = true;
        } else {
            return None;
        }
        i += 1;
    }
    // Reached EOF without the blank separator line that ends a Git header block.
    None
}

/// Advances across a validated Git preamble, its message body, and optional `--stat`,
/// returning cleaned lines where only framing SGR (commit header, framing headers,
/// and colored `--stat` bars) is stripped.
pub(super) fn parse_git_preamble<'a>(
    lines: &[&'a str],
    start: usize,
) -> Option<(usize, Vec<Cow<'a, str>>, bool)> {
    let header_end = parse_git_preamble_header(lines, start)?;
    let mut cleaned = Vec::new();
    let mut any_ansi = false;

    let (first_cleaned, first_colored) = ansi::clean_commit_header_line(lines[start]);
    let is_format_patch = is_format_patch_from_line(first_cleaned.trim_end_matches(['\r', '\n']));
    any_ansi |= first_colored;
    cleaned.push(first_cleaned);

    for &raw in &lines[start + 1..header_end] {
        let (line_cleaned, line_colored) = ansi::clean_framing_line(raw);
        any_ansi |= line_colored;
        cleaned.push(line_cleaned);
    }

    let body_start = header_end;
    let mut i = body_start;
    while i < lines.len() {
        if is_git_section_start(lines[i]) {
            break;
        }
        if i > start && parse_git_preamble_header(lines, i).is_some() {
            break;
        }
        if !lines[i].ends_with('\n') {
            return None;
        }
        i += 1;
    }

    let body_slice = &lines[body_start..i];
    // Clean `--stat` histogram bars only on `commit`/`tag` preambles (`git show`
    // / `git log`) whose leading header line is colored: Git indents their
    // message lines by 4 spaces, so 1-space-indented `--stat` rows cannot
    // collide with commit prose. By contrast, `git format-patch` leaves commit
    // messages unindented and omits a generated `---` tearline under `--no-stat`,
    // making a message-internal `---` + quoted colored diffstat wire-identical
    // to a generated `--stat` under `--color=always --ws-error-highlight=none`;
    // keep `format-patch` preamble bodies verbatim so messages are never mutated.
    let stat_range = if !is_format_patch && first_colored {
        find_trailing_stat_entries(body_slice)
    } else {
        None
    };
    for (offset, &raw) in body_slice.iter().enumerate() {
        if stat_range
            .as_ref()
            .is_some_and(|range| range.contains(&offset))
        {
            let (body_cleaned, bar_colored) = ansi::clean_stat_bar_line(raw);
            any_ansi |= bar_colored;
            cleaned.push(body_cleaned);
        } else {
            cleaned.push(Cow::Borrowed(raw));
        }
    }
    Some((i, cleaned, any_ansi))
}

/// Identifies contiguous 1-space-indented `--stat` file rows immediately above
/// a trailing Git summary line (` N file[s] changed...`), skipping optional
/// `--summary` mode/rename/copy/rewrite detail lines that follow the summary.
fn find_trailing_stat_entries(body: &[&str]) -> Option<std::ops::Range<usize>> {
    let mut summary_idx = body
        .iter()
        .rposition(|line| !line.trim_end_matches(['\r', '\n']).is_empty())?;
    while is_git_summary_detail_line(body[summary_idx]) {
        if summary_idx == 0 {
            return None;
        }
        summary_idx -= 1;
    }
    if !is_git_stat_summary_line(body[summary_idx]) {
        return None;
    }
    let mut entry_start = summary_idx;
    while entry_start > 0 && is_git_stat_entry_line(body[entry_start - 1]) {
        entry_start -= 1;
    }
    (entry_start < summary_idx).then_some(entry_start..summary_idx)
}

fn is_git_summary_detail_line(line: &str) -> bool {
    if line.contains('\x1b') {
        return false;
    }
    let trimmed = line.trim_end_matches(['\r', '\n']);
    [
        " create mode ",
        " delete mode ",
        " mode change ",
        " rename ",
        " copy ",
        " rewrite ",
    ]
    .iter()
    .any(|prefix| trimmed.starts_with(prefix))
}

fn is_git_stat_summary_line(line: &str) -> bool {
    if line.contains('\x1b') {
        return false;
    }
    let trimmed = line.trim_end_matches(['\r', '\n']);
    let Some(rest) = trimmed.strip_prefix(' ') else {
        return false;
    };
    let digits = rest.bytes().take_while(u8::is_ascii_digit).count();
    if digits == 0 {
        return false;
    }
    let after = &rest[digits..];
    after.starts_with(" file changed") || after.starts_with(" files changed")
}

fn is_git_stat_entry_line(line: &str) -> bool {
    let trimmed = line.trim_end_matches(['\r', '\n']);
    trimmed.starts_with(' ') && !trimmed.starts_with("  ") && trimmed.contains(" | ")
}

/// Parses an inline `git format-patch` trailing block: optional `base-commit:` /
/// `prerequisite-patch-id:` lines and/or `-- \n<git-version>\n`.
pub(super) fn parse_format_patch_footer<'a>(
    lines: &[&'a str],
    start: usize,
) -> Option<(usize, Vec<Cow<'a, str>>, bool)> {
    let mut i = start;
    while i < lines.len()
        && lines[i].ends_with('\n')
        && lines[i].trim_end_matches(['\r', '\n']).is_empty()
    {
        i += 1;
    }
    let base_start = i;
    while i < lines.len() && is_format_patch_base_line(lines[i], i + 1 == lines.len()) {
        i += 1;
    }
    let has_base = i > base_start;

    let mut has_signature = false;
    if let Some(&raw_marker) = lines.get(i) {
        let marker = raw_marker.trim_end_matches(['\r', '\n']);
        if raw_marker.ends_with('\n') && (marker == "-- " || marker == "--") {
            let raw_version = *lines.get(i + 1)?;
            // Hosts may strip trailing newlines from stdout; allow a missing
            // `\n` only on the final validated version line at EOF.
            if !raw_version.ends_with('\n') && i + 2 != lines.len() {
                return None;
            }
            if !is_git_version_line(raw_version.trim_end_matches(['\r', '\n'])) {
                return None;
            }
            has_signature = true;
            i += 2;
        }
    }
    if !has_base && !has_signature {
        return None;
    }
    while i < lines.len() {
        if !lines[i].ends_with('\n') {
            return None;
        }
        if !lines[i].trim_end_matches(['\r', '\n']).is_empty() {
            break;
        }
        i += 1;
    }
    if i == lines.len() || parse_git_preamble_header(lines, i).is_some() {
        let out = lines[start..i].iter().copied().map(Cow::Borrowed).collect();
        Some((i, out, false))
    } else {
        None
    }
}

/// Recognizes standard Git version lines (`major.minor[.patch...] [(Platform ...)]`),
/// such as `2.45.0`, `2.47.1.windows.1`, `2.45.0-rc1`, or `2.54.0 (Apple Git-157)`,
/// rejecting free-form signatures like `1.2 internal release team`.
fn is_git_version_line(version: &str) -> bool {
    let (core, paren) = match version.split_once(" (") {
        Some((core, paren)) => (core, Some(paren)),
        None => (version, None),
    };
    if let Some(paren) = paren
        && !paren
            .strip_suffix(')')
            .is_some_and(|inner| !inner.is_empty() && !inner.contains(['(', ')']))
    {
        return false;
    }
    let Some((major, rest)) = core.split_once('.') else {
        return false;
    };
    !major.is_empty()
        && major.bytes().all(|b| b.is_ascii_digit())
        && rest.bytes().next().is_some_and(|b| b.is_ascii_digit())
        && rest
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_' | b'+'))
}

fn is_format_patch_base_line(line: &str, at_eof: bool) -> bool {
    if !line.ends_with('\n') && !at_eof {
        return false;
    }
    let trimmed = line.trim_end_matches(['\r', '\n']);
    let rest = trimmed
        .strip_prefix("base-commit: ")
        .or_else(|| trimmed.strip_prefix("prerequisite-patch-id: "));
    rest.is_some_and(|hex| {
        (hex.len() == 40 || hex.len() == 64) && hex.bytes().all(|b| b.is_ascii_hexdigit())
    })
}

/// Parsed `diff --cc` or `diff --combined` section with Stage 1/2 metadata.
pub(super) struct CombinedSection<'a> {
    pub(super) end: usize,
    pub(super) lines: Vec<Cow<'a, str>>,
    pub(super) had_ansi: bool,
    pub(super) ambiguous: bool,
    pub(super) has_unterminated_eof: bool,
}

/// Validates and preserves one `diff --cc` or `diff --combined` section,
/// stripping only framing SGR sequences.
pub(super) fn parse_combined_section<'a>(
    lines: &[&'a str],
    start: usize,
) -> Option<CombinedSection<'a>> {
    let raw_start = *lines.get(start)?;
    if !raw_start.ends_with('\n') || !is_combined_diff_start(raw_start) {
        return None;
    }
    let mut cleaned = Vec::new();
    let (start_line, mut section_colored) = ansi::clean_framing_line(raw_start);
    let mut any_ansi = section_colored;
    cleaned.push(start_line);

    let mut cursor = start + 1;
    let meta_start = cleaned.len();
    while cursor < lines.len() {
        let raw = lines[cursor];
        let (line, line_colored) = ansi::clean_framing_line(raw);
        if line.trim_end() == "GIT binary patch" {
            return None;
        }
        if line.starts_with("Binary files ") {
            if !is_git_binary_summary(&line) {
                return None;
            }
            section_colored |= line_colored;
            any_ansi |= line_colored;
            cleaned.push(line);
            cursor += 1;
            let residual = section_colored && cleaned.iter().any(|l| ansi::contains_sgr(l));
            return Some(CombinedSection {
                end: cursor,
                lines: cleaned,
                had_ansi: any_ansi,
                ambiguous: residual,
                has_unterminated_eof: false,
            });
        }
        if is_combined_meta_line(&line) {
            section_colored |= line_colored;
            any_ansi |= line_colored;
            cleaned.push(line);
            cursor += 1;
        } else {
            break;
        }
    }

    let meta = &cleaned[meta_start..];
    let has_hunk =
        cursor < lines.len() && ansi::strip_leading_sgr(lines[cursor]).starts_with("@@@");
    if !has_hunk {
        let has = |prefix: &str| meta.iter().any(|l| l.starts_with(prefix));
        let has_headers = has("--- ") || has("+++ ");
        if has_headers
            || !(has("mode ")
                || has("new file mode ")
                || has("deleted file mode ")
                || (has("old mode ") && has("new mode "))
                || (has("rename from ") && has("rename to "))
                || (has("copy from ") && has("copy to ")))
        {
            return None;
        }
        let residual = section_colored && cleaned.iter().any(|l| ansi::contains_sgr(l));
        return Some(CombinedSection {
            end: cursor,
            lines: cleaned,
            had_ansi: any_ansi,
            ambiguous: residual,
            has_unterminated_eof: false,
        });
    }

    let first_hunk_at = count_leading_ats(ansi::strip_leading_sgr(lines[cursor]))?;
    let expected_parents = first_hunk_at - 1;
    let old_count = meta.iter().filter(|l| l.starts_with("--- ")).count();
    let new_count = meta.iter().filter(|l| l.starts_with("+++ ")).count();
    // `--combined-all-paths` emits one `--- ` line per parent instead of a single `--- `.
    if (old_count != 1 && old_count != expected_parents) || new_count != 1 {
        return None;
    }

    let mut saw_residual_sgr = cleaned.iter().any(|l| ansi::contains_sgr(l));
    let mut has_unterminated_eof = false;
    while cursor < lines.len() && ansi::strip_leading_sgr(lines[cursor]).starts_with("@@@") {
        let hunk = parse_combined_hunk(lines, cursor, &mut section_colored)?;
        any_ansi |= hunk.had_ansi;
        saw_residual_sgr |= hunk.ambiguous;
        has_unterminated_eof |= hunk.has_unterminated_eof;
        cleaned.extend(hunk.lines);
        cursor = hunk.end;
    }
    Some(CombinedSection {
        end: cursor,
        lines: cleaned,
        had_ansi: any_ansi,
        ambiguous: section_colored && saw_residual_sgr,
        has_unterminated_eof,
    })
}

/// Validates a bare `diff -u` / `diff -ru` command header line.
pub(super) fn is_bare_diff_command_line(line: &str) -> bool {
    if !line.ends_with('\n') {
        return false;
    }
    let (cleaned, _) = ansi::clean_framing_line(line);
    let trimmed = cleaned.trim_end_matches(['\r', '\n']);
    if !trimmed.starts_with("diff -")
        || trimmed.starts_with("diff --git ")
        || trimmed.starts_with("diff --cc ")
        || trimmed.starts_with("diff --combined ")
    {
        return false;
    }
    let mut tokens = trimmed[5..].split_whitespace();
    let Some(first) = tokens.next() else {
        return false;
    };
    if !first.starts_with('-') || first.len() < 2 {
        return false;
    }
    let mut path_tokens = 0usize;
    for token in tokens {
        if !token.starts_with('-') {
            path_tokens += 1;
        }
    }
    path_tokens >= 2
}

/// Recognizes directory-diff status lines emitted alongside bare `diff -ru` output.
pub(super) fn is_bare_diff_note_line(line: &str) -> bool {
    if !line.ends_with('\n') {
        return false;
    }
    let (cleaned, _) = ansi::clean_framing_line(line);
    let trimmed = cleaned.trim_end_matches(['\r', '\n']);
    (trimmed.starts_with("Only in ") && trimmed.contains(": ")) || is_bare_binary_summary(trimmed)
}

pub(super) fn is_bare_binary_line(line: &str) -> bool {
    if !line.ends_with('\n') {
        return false;
    }
    let (cleaned, _) = ansi::clean_framing_line(line);
    is_bare_binary_summary(cleaned.trim_end_matches(['\r', '\n']))
}

fn is_bare_binary_summary(trimmed: &str) -> bool {
    let rest = trimmed
        .strip_prefix("Binary files ")
        .or_else(|| trimmed.strip_prefix("Files "));
    let Some(rest) = rest else {
        return false;
    };
    let Some(paths) = rest.strip_suffix(" differ") else {
        return false;
    };
    paths
        .split_once(" and ")
        .is_some_and(|(left, right)| !left.is_empty() && !right.is_empty())
}

pub(super) fn is_bare_unified_start(line: &str) -> bool {
    (line.ends_with('\n') && ansi::strip_leading_sgr(line).starts_with("--- "))
        || is_bare_diff_command_line(line)
        || is_bare_diff_note_line(line)
}

fn is_commit_header_line(trimmed: &str) -> bool {
    let Some(rest) = trimmed.strip_prefix("commit ") else {
        return false;
    };
    let hex_len = rest.bytes().take_while(u8::is_ascii_hexdigit).count();
    if !(7..=64).contains(&hex_len) {
        return false;
    }
    let mut tail = &rest[hex_len..];
    while !tail.is_empty() {
        let Some(after_open) = tail.strip_prefix(" (") else {
            return false;
        };
        let Some(close) = after_open.find(')') else {
            return false;
        };
        if close == 0 {
            return false;
        }
        tail = &after_open[close + 1..];
    }
    true
}

fn is_tag_header_line(trimmed: &str) -> bool {
    let Some(rest) = trimmed.strip_prefix("tag ") else {
        return false;
    };
    !rest.is_empty() && !rest.bytes().any(|b| b.is_ascii_whitespace())
}

fn is_format_patch_from_line(trimmed: &str) -> bool {
    let Some(rest) = trimmed.strip_prefix("From ") else {
        return false;
    };
    let hex_len = rest.bytes().take_while(u8::is_ascii_hexdigit).count();
    if hex_len != 40 && hex_len != 64 {
        return false;
    }
    let Some(after_space) = rest[hex_len..].strip_prefix(' ') else {
        return false;
    };
    !after_space.trim().is_empty()
}

fn has_header_prefix(trimmed: &str, prefixes: &[&str]) -> bool {
    prefixes.iter().any(|prefix| {
        trimmed
            .strip_prefix(prefix)
            .is_some_and(|rest| rest.is_empty() || rest.starts_with([' ', '\t']))
    })
}

fn count_leading_ats(line: &str) -> Option<usize> {
    let at_count = line.bytes().take_while(|&b| b == b'@').count();
    (3..=MAX_COMBINED_HUNK_ATS)
        .contains(&at_count)
        .then_some(at_count)
}

fn parse_hunk_range(token: &str, sign: char) -> Option<usize> {
    let rest = token.strip_prefix(sign)?;
    let (start_str, count_str) = match rest.split_once(',') {
        Some((start, count)) => (start, Some(count)),
        None => (rest, None),
    };
    let start = start_str.parse::<usize>().ok()?;
    let count = match count_str {
        Some(c) => c.parse::<usize>().ok()?,
        None => 1,
    };
    if count > 0 && start == 0 {
        return None;
    }
    Some(count)
}

fn parse_combined_hunk_header(line: &str) -> Option<(usize, Vec<usize>, usize)> {
    if !line.ends_with('\n') {
        return None;
    }
    let trimmed = line.trim_end_matches(['\r', '\n']);
    let at_count = count_leading_ats(trimmed)?;
    let parents = at_count - 1;
    let after_open = trimmed[at_count..].strip_prefix(' ')?;
    let close_pos = find_combined_closing(after_open, at_count)?;
    let ranges_str = &after_open[..close_pos];
    let mut tokens = ranges_str.split(' ');
    let mut parent_counts = Vec::with_capacity(parents);
    for _ in 0..parents {
        parent_counts.push(parse_hunk_range(tokens.next()?, '-')?);
    }
    let result_count = parse_hunk_range(tokens.next()?, '+')?;
    if tokens.next().is_some() {
        return None;
    }
    Some((parents, parent_counts, result_count))
}

fn find_combined_closing(text: &str, at_count: usize) -> Option<usize> {
    let bytes = text.as_bytes();
    let needed = at_count + 1;
    if bytes.len() < needed {
        return None;
    }
    (0..=bytes.len() - needed)
        .find(|&i| bytes[i] == b' ' && bytes[i + 1..i + needed].iter().all(|&b| b == b'@'))
}

fn record_combined_prefix(
    prefix: &[u8],
    parent_actual: &mut [usize],
    parent_counts: &[usize],
    result_actual: &mut usize,
    result_count: usize,
) -> Option<bool> {
    let mut saw_minus = false;
    let mut saw_plus = false;
    for &byte in prefix {
        match byte {
            b' ' => {}
            b'-' => saw_minus = true,
            b'+' => saw_plus = true,
            _ => return None,
        }
    }
    if saw_minus && saw_plus {
        return None;
    }
    // Git combined diffs place `-` only for parents containing a deleted line;
    // retained/added lines belong to the result and to parents marked with ` `.
    if saw_minus {
        for (actual, &byte) in parent_actual.iter_mut().zip(prefix) {
            if byte == b'-' {
                *actual += 1;
            }
        }
    } else {
        *result_actual += 1;
        for (actual, &byte) in parent_actual.iter_mut().zip(prefix) {
            if byte == b' ' {
                *actual += 1;
            }
        }
    }
    if *result_actual > result_count
        || parent_actual
            .iter()
            .zip(parent_counts)
            .any(|(actual, expected)| actual > expected)
    {
        return None;
    }
    Some(saw_minus || saw_plus)
}

fn parse_combined_hunk<'a>(
    lines: &[&'a str],
    start: usize,
    section_colored: &mut bool,
) -> Option<CombinedSection<'a>> {
    let raw_header = *lines.get(start)?;
    let at_count = count_leading_ats(ansi::strip_leading_sgr(raw_header))?;
    let (cleaned_header, header_colored) = ansi::clean_hunk_header_line(raw_header, at_count);
    *section_colored |= header_colored;
    let mut any_ansi = header_colored;
    let mut saw_residual_sgr = ansi::contains_sgr(&cleaned_header);

    let (parents, parent_counts, result_count) = parse_combined_hunk_header(&cleaned_header)?;
    let mut out = vec![cleaned_header];
    let mut parent_actual = vec![0usize; parents];
    let mut result_actual = 0usize;
    let mut cursor = start + 1;
    let mut has_change = false;
    let mut last_had_content = false;
    let mut last_had_eof_marker = false;
    let mut has_unterminated_eof = false;

    while parent_actual != parent_counts || result_actual != result_count {
        let raw = *lines.get(cursor)?;
        let is_unterminated_eof = cursor + 1 == lines.len() && !raw.ends_with('\n');
        if is_unterminated_eof
            && (*section_colored || ansi::has_leading_sgr(raw))
            && !ansi::ends_with_reset_sgr(raw)
        {
            // In a colored Git combined hunk, every complete line closes with an
            // SGR reset; an unclosed final line is mid-line truncated.
            return None;
        }
        let (line, line_colored) =
            ansi::clean_hunk_body_line(raw, parents, *section_colored, ansi::DiffProducer::Git);
        *section_colored |= line_colored;
        any_ansi |= line_colored;
        saw_residual_sgr |= ansi::contains_sgr(&line);

        if is_eof_marker(&line) {
            if !last_had_content || last_had_eof_marker {
                return None;
            }
            last_had_eof_marker = true;
            out.push(line);
            cursor += 1;
            continue;
        }
        if is_blank_context(&line) {
            result_actual += 1;
            for actual in &mut parent_actual {
                *actual += 1;
            }
            if result_actual > result_count
                || parent_actual
                    .iter()
                    .zip(&parent_counts)
                    .any(|(actual, expected)| actual > expected)
            {
                return None;
            }
            last_had_content = true;
            last_had_eof_marker = false;
            out.push(line);
            cursor += 1;
            continue;
        }
        if is_unterminated_eof {
            let trimmed_cr = line.strip_suffix('\r').unwrap_or(&line);
            if trimmed_cr.len() < parents {
                return None;
            }
            let prefix = &trimmed_cr.as_bytes()[..parents];
            let is_change = record_combined_prefix(
                prefix,
                &mut parent_actual,
                &parent_counts,
                &mut result_actual,
                result_count,
            )?;
            // Reject colored changed EOF lines whose payload is empty after
            // stripping framing (e.g. truncation right after `\x1b[32m +\x1b[m`).
            if *section_colored && is_change && trimmed_cr.len() == parents {
                return None;
            }
            has_change |= is_change;
            last_had_content = true;
            last_had_eof_marker = false;
            has_unterminated_eof = true;
            out.push(line);
            cursor += 1;
            continue;
        }
        if !line.ends_with('\n') || line.len() <= parents {
            return None;
        }
        let is_change = record_combined_prefix(
            &line.as_bytes()[..parents],
            &mut parent_actual,
            &parent_counts,
            &mut result_actual,
            result_count,
        )?;
        has_change |= is_change;
        last_had_content = true;
        last_had_eof_marker = false;
        out.push(line);
        cursor += 1;
    }

    if cursor < lines.len() {
        let (candidate_eof, eof_colored) = ansi::clean_hunk_body_line(
            lines[cursor],
            parents,
            *section_colored,
            ansi::DiffProducer::Git,
        );
        if is_eof_marker(&candidate_eof) {
            if !last_had_content || last_had_eof_marker {
                return None;
            }
            *section_colored |= eof_colored;
            any_ansi |= eof_colored;
            out.push(candidate_eof);
            cursor += 1;
        }
    }
    has_change.then_some(CombinedSection {
        end: cursor,
        lines: out,
        had_ansi: any_ansi,
        ambiguous: saw_residual_sgr,
        has_unterminated_eof,
    })
}
