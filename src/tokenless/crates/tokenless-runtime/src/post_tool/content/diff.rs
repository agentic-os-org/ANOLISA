use super::MAX_SCAN_LINES;

const COMBINED_META_PREFIXES: &[&str] = &[
    "index ",
    "mode ",
    "old mode ",
    "new mode ",
    "new file mode ",
    "deleted file mode ",
    "--- ",
    "Binary files ",
    "similarity index ",
    "dissimilarity index ",
    "rename from ",
    "copy from ",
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

/// Skips leading ANSI SGR (`ESC [ ... m`) sequences so colored diff headers match.
/// Deliberately `;`-only: Git's own framing is always `;`-form, so a literal
/// colon-form sequence in file content must not be treated as framing.
pub(super) fn strip_leading_sgr(mut line: &str) -> &str {
    while let Some(body) = line.strip_prefix("\x1b[") {
        let params = body
            .bytes()
            .take_while(|b| b.is_ascii_digit() || *b == b';')
            .count();
        if body.as_bytes().get(params) == Some(&b'm') {
            line = &body[params + 1..];
        } else {
            break;
        }
    }
    line
}

/// Returns true when `scan` opens with a validated Git commit, tag, or mbox
/// (`git format-patch`) header block followed by a blank separator line.
///
/// Intentionally used only as a negative guard in `browser_snapshot` routing,
/// not inside `is_diff`: calling it from `is_diff` would misclassify plain
/// `git log` / `git show --stat` outputs (without `-p`) as `ContentType::Diff`.
/// Diffs whose preamble + `--stat` exceed the 64 KiB prefix before the first
/// `diff --git ` remain a bounded-prefix miss (such outputs already spill to
/// disk in host agents before PostTool text replacement).
pub(super) fn has_git_preamble(scan: &str) -> bool {
    let mut lines = scan.lines();
    let Some(raw_first) = lines.next() else {
        return false;
    };
    let first = strip_leading_sgr(raw_first);
    let is_format_patch = is_mbox_from_line(first);
    if !is_format_patch && !is_commit_line(first) && !is_tag_line(first) {
        return false;
    }

    let mut has_identity_or_date = false;
    let mut seen_header = false;
    for raw in lines {
        let line = strip_leading_sgr(raw);
        if line.is_empty() {
            return has_identity_or_date;
        }
        if has_header_prefix(line, GIT_IDENTITY_OR_DATE_HEADERS) {
            has_identity_or_date = true;
            seen_header = true;
        } else if has_header_prefix(line, GIT_OTHER_PREAMBLE_HEADERS)
            || (is_format_patch && seen_header && line.starts_with([' ', '\t']))
        {
            seen_header = true;
        } else {
            return false;
        }
    }
    false
}

pub(super) fn is_diff(scan: &str) -> bool {
    let lines: Vec<&str> = scan.lines().collect();
    // Unified diff without git framing: a ---/+++ header pair followed by at
    // least one hunk header within the leading line budget, OR an adjacent
    // `---` / `+++` / `@@ -` triple anywhere in the bounded 64 KiB prefix
    // (for example `diff -ru` after >200 `Only in ...` lines).
    let mut minus_header = false;
    let mut plus_header = false;
    let mut hunks = 0;
    for (idx, raw) in lines.iter().enumerate() {
        let line = strip_leading_sgr(raw);
        if line.starts_with("diff --git ") {
            return true;
        }
        if (line.starts_with("diff --cc ") || line.starts_with("diff --combined "))
            && lines
                .get(idx + 1)
                .is_some_and(|next| is_combined_meta_line(strip_leading_sgr(next)))
        {
            return true;
        }
        if line.starts_with("--- ")
            && !line[4..].trim().is_empty()
            && lines.get(idx + 1).is_some_and(|next| {
                let n = strip_leading_sgr(next);
                n.starts_with("+++ ") && !n[4..].trim().is_empty()
            })
            && lines
                .get(idx + 2)
                .is_some_and(|hunk| strip_leading_sgr(hunk).starts_with("@@ -"))
        {
            return true;
        }
        if idx < MAX_SCAN_LINES {
            if line.starts_with("--- ") {
                minus_header = true;
            } else if line.starts_with("+++ ") {
                plus_header = true;
            } else if line.starts_with("@@ -") {
                hunks += 1;
            }
        }
    }
    minus_header && plus_header && hunks >= 1
}

fn is_combined_meta_line(line: &str) -> bool {
    COMBINED_META_PREFIXES
        .iter()
        .any(|prefix| line.starts_with(prefix))
}

fn is_commit_line(line: &str) -> bool {
    let Some(rest) = line.strip_prefix("commit ") else {
        return false;
    };
    let hex_len = rest.bytes().take_while(u8::is_ascii_hexdigit).count();
    if !(7..=64).contains(&hex_len) {
        return false;
    }
    let tail = strip_leading_sgr(&rest[hex_len..]);
    tail.is_empty() || tail.starts_with(" (")
}

fn is_tag_line(line: &str) -> bool {
    let Some(rest) = line.strip_prefix("tag ") else {
        return false;
    };
    let clean_rest = rest
        .split('\x1b')
        .next()
        .unwrap_or("")
        .trim_end_matches(['\r', '\n']);
    !clean_rest.is_empty() && !clean_rest.bytes().any(|b| b.is_ascii_whitespace())
}

fn is_mbox_from_line(line: &str) -> bool {
    let Some(rest) = line.strip_prefix("From ") else {
        return false;
    };
    let hex_len = rest.bytes().take_while(u8::is_ascii_hexdigit).count();
    (hex_len == 40 || hex_len == 64)
        && rest[hex_len..].starts_with(' ')
        && !rest[hex_len + 1..].trim().is_empty()
}

fn has_header_prefix(line: &str, prefixes: &[&str]) -> bool {
    prefixes.iter().any(|prefix| {
        line.strip_prefix(prefix)
            .is_some_and(|rest| rest.is_empty() || rest.starts_with([' ', '\t']))
    })
}
