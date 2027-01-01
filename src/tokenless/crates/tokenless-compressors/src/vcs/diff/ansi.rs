//! Diff-framing-aware ANSI SGR cleanup that preserves literal file content.
//!
//! Unlike blind terminal cleanup, diff compression must never remove literal
//! escape sequences embedded inside source lines (for example test fixtures
//! added in `git diff --color=never` or `--color=always`). Every helper here
//! strips only presentation SGR sequences positioned on recognized diff framing.

use std::borrow::Cow;

use crate::terminal_cleanup::clean_terminal;

/// Identifies which diff tool emitted the section so framing cleanup only
/// strips SGR sequences that producer actually generates.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum DiffProducer {
    /// Git (`git diff`, `git show`, `git log -p`, `git format-patch`).
    Git,
    /// Bare unified diff (`diff -u`, `diff -ru` from GNU or BSD diffutils).
    BareUnified,
}

/// Byte length of one ANSI SGR sequence (`ESC [ <digits/;>* m`) at the start of `s`.
/// Deliberately `;`-only, unlike `terminal_cleanup`: the diff path keeps the
/// narrower grammar so a literal colon-form sequence in file content never
/// trips the residual-SGR gate (`contains_sgr`) or the framing cleanup.
pub(super) fn sgr_prefix_len(s: &str) -> Option<usize> {
    let body = s.strip_prefix("\x1b[")?;
    let params = body
        .bytes()
        .take_while(|b| b.is_ascii_digit() || *b == b';')
        .count();
    (body.as_bytes().get(params) == Some(&b'm')).then_some(2 + params + 1)
}

/// Returns true when `s` starts with an ANSI SGR sequence.
pub(super) fn has_leading_sgr(s: &str) -> bool {
    sgr_prefix_len(s).is_some()
}

/// Skips all leading ANSI SGR sequences at the start of `s`.
pub(super) fn strip_leading_sgr(mut s: &str) -> &str {
    while let Some(len) = sgr_prefix_len(s) {
        s = &s[len..];
    }
    s
}

/// Returns true when `s` is solely an ANSI SGR reset sequence (e.g. BSD `diff --color=always` EOF).
pub(super) fn is_bare_reset(s: &str) -> bool {
    matches!(s, "\x1b[m" | "\x1b[0m" | "\x1b[00m")
}

/// Strips all leading SGR sequences and returns `(rest, had_any_sgr, last_non_reset_sgr)`.
fn split_leading_sgr(mut s: &str) -> (&str, bool, Option<&str>) {
    let mut had_any = false;
    let mut last_open = None;
    while let Some(len) = sgr_prefix_len(s) {
        let seq = &s[..len];
        had_any = true;
        if is_reset_sgr(seq) {
            last_open = None;
        } else {
            last_open = Some(seq);
        }
        s = &s[len..];
    }
    (s, had_any, last_open)
}

fn is_reset_sgr(seq: &str) -> bool {
    matches!(seq, "\x1b[m" | "\x1b[0m" | "\x1b[00m")
}

fn split_line_ending(line: &str) -> (&str, &str) {
    if let Some(body) = line.strip_suffix("\r\n") {
        (body, "\r\n")
    } else if let Some(body) = line.strip_suffix('\n') {
        (body, "\n")
    } else if let Some(body) = line.strip_suffix('\r') {
        (body, "\r")
    } else {
        (line, "")
    }
}

/// Returns true when `raw` (ignoring an optional trailing `\r`) ends with an ANSI SGR reset.
pub(super) fn ends_with_reset_sgr(raw: &str) -> bool {
    let (body, _) = split_line_ending(raw);
    strip_one_trailing_reset(body).1
}

/// Strips at most one trailing SGR reset (`\x1b[m`, `\x1b[0m`, `\x1b[00m`).
fn strip_one_trailing_reset(body: &str) -> (&str, bool) {
    for reset in ["\x1b[m", "\x1b[0m", "\x1b[00m"] {
        if let Some(stripped) = body.strip_suffix(reset) {
            return (stripped, true);
        }
    }
    (body, false)
}

/// Strips at most one leading SGR reset (`\x1b[m`, `\x1b[0m`, `\x1b[00m`).
fn strip_one_leading_reset(s: &str) -> (&str, bool) {
    for reset in ["\x1b[m", "\x1b[0m", "\x1b[00m"] {
        if let Some(stripped) = s.strip_prefix(reset) {
            return (stripped, true);
        }
    }
    (s, false)
}

/// Cleans a `commit <hex> (...)` header line only when Git colored its leading framing.
pub(super) fn clean_commit_header_line<'a>(line: &'a str) -> (Cow<'a, str>, bool) {
    if !has_leading_sgr(line) {
        return (Cow::Borrowed(line), false);
    }
    let cleaned = clean_terminal(line);
    let changed = cleaned != line;
    (Cow::Owned(cleaned), changed)
}

/// Cleans a colored `git show --stat` histogram (`path | 13 \x1b[32m+\x1b[m\x1b[31m-\x1b[m`).
pub(super) fn clean_stat_bar_line<'a>(line: &'a str) -> (Cow<'a, str>, bool) {
    if !line.contains('\x1b') {
        return (Cow::Borrowed(line), false);
    }
    let (body, ending) = split_line_ending(line);
    let Some(bar_pos) = body.rfind(" | ") else {
        return (Cow::Borrowed(line), false);
    };
    let after_bar = &body[bar_pos + 3..];
    let trimmed = after_bar.trim_start_matches(' ');
    let digits_len = trimmed.bytes().take_while(u8::is_ascii_digit).count();
    if digits_len == 0 {
        return (Cow::Borrowed(line), false);
    }
    let after_count = &trimmed[digits_len..];
    if !after_count.starts_with(' ') || !after_count.contains('\x1b') {
        return (Cow::Borrowed(line), false);
    }
    let cleaned_bars = clean_terminal(after_count);
    // Only strip when the tail after the numeric count is exclusively stat bars (`+`/`-`/spaces).
    if cleaned_bars
        .bytes()
        .all(|b| matches!(b, b' ' | b'+' | b'-'))
        && cleaned_bars.bytes().any(|b| matches!(b, b'+' | b'-'))
    {
        let prefix_len = body.len() - after_count.len();
        let mut out = String::with_capacity(line.len());
        out.push_str(&body[..prefix_len]);
        out.push_str(&cleaned_bars);
        out.push_str(ending);
        return (Cow::Owned(out), true);
    }
    (Cow::Borrowed(line), false)
}

/// Cleans a single framing/metadata line (leading SGRs + at most one trailing reset).
pub(super) fn clean_framing_line<'a>(line: &'a str) -> (Cow<'a, str>, bool) {
    let (body, ending) = split_line_ending(line);
    let (after_lead, had_lead, _) = split_leading_sgr(body);
    if !had_lead {
        return (Cow::Borrowed(line), false);
    }
    let (cleaned_body, _) = strip_one_trailing_reset(after_lead);
    let mut out = String::with_capacity(cleaned_body.len() + ending.len());
    out.push_str(cleaned_body);
    out.push_str(ending);
    (Cow::Owned(out), true)
}

/// Cleans a hunk header (`@@ ... @@` or `@@@ ... @@@`) when framed with leading SGR.
pub(super) fn clean_hunk_header_line<'a>(line: &'a str, at_count: usize) -> (Cow<'a, str>, bool) {
    let (body, ending) = split_line_ending(line);
    let (after_lead, had_lead, _) = split_leading_sgr(body);
    if !had_lead {
        return (Cow::Borrowed(line), false);
    }
    let Some(close_end) = find_hunk_marker_end(after_lead, at_count) else {
        return clean_framing_line(line);
    };
    let marker = &after_lead[..close_end];
    let (mut suffix, _) = strip_one_leading_reset(&after_lead[close_end..]);
    let mut out = String::with_capacity(after_lead.len() + ending.len());
    out.push_str(marker);
    if let Some(after_space) = suffix.strip_prefix(' ') {
        out.push(' ');
        // Git emits an extra reset right before the optional function-context text.
        if let Some(len) = sgr_prefix_len(after_space) {
            suffix = &after_space[len..];
        } else {
            suffix = after_space;
        }
    }
    let (suffix, _) = strip_one_trailing_reset(suffix);
    out.push_str(suffix);
    out.push_str(ending);
    (Cow::Owned(out), true)
}

fn find_hunk_marker_end(line: &str, at_count: usize) -> Option<usize> {
    if at_count < 2 || line.len() <= at_count + 1 {
        return None;
    }
    let bytes = line.as_bytes();
    if !bytes[..at_count].iter().all(|&b| b == b'@') || bytes[at_count] != b' ' {
        return None;
    }
    let rest = &bytes[at_count + 1..];
    let needed = at_count + 1;
    if rest.len() < needed {
        return None;
    }
    (0..=rest.len() - needed)
        .find(|&i| rest[i] == b' ' && rest[i + 1..i + needed].iter().all(|&b| b == b'@'))
        .map(|i| at_count + 1 + i + needed)
}

/// Returns true when `s` contains any ANSI SGR escape sequence (`ESC [ <digits/;>* m`).
///
/// Used after tentative outer framing cleanup on a colored `DiffProducer::Git`
/// section: any residual SGR sequence cannot be distinguished reliably from
/// custom `color.diff.*` framing, `--ws-error-highlight=*` framing, or literal
/// file bytes, so Stage 1 (`Lossless`, no Stash) and public `render()` pass the
/// diff through intact instead of emitting a half-cleaned patch.
/// Deliberately `;`-only for the same reason as `sgr_prefix_len` above: a
/// literal colon-form sequence in file content must not trip this gate.
pub(super) fn contains_sgr(mut s: &str) -> bool {
    while let Some(pos) = s.find('\x1b') {
        let tail = &s[pos..];
        if sgr_prefix_len(tail).is_some() {
            return true;
        }
        s = &tail[1..];
    }
    false
}

/// Returns true when every non-empty colored `+` line in `raw_lines` uses Git's
/// default `--ws-error-highlight=new` sign-split framing (`<open>+<reset><open>`).
///
/// Used only in Stage 2 (retrievable, with the original stashed) so Stage 1
/// never strips sequences that could be literal bytes under `--ws-error-highlight=none`.
pub(super) fn hunk_uses_git_plus_sign_split(raw_lines: &[&str]) -> bool {
    let mut saw_split = false;
    for &raw in raw_lines {
        let (body, _) = split_line_ending(raw);
        let (after_lead, had_lead, open_sgr) = split_leading_sgr(body);
        if !had_lead {
            continue;
        }
        let Some(open) = open_sgr else {
            continue;
        };
        let Some(after_plus) = after_lead.strip_prefix('+') else {
            continue;
        };
        let (payload, _) = strip_one_trailing_reset(after_plus);
        if payload.is_empty() {
            continue;
        }
        // Git emits `\x1b[41m+<spaces>\x1b[m` for a trailing blank/whitespace
        // line at EOF under default `--ws-error-highlight=new`.
        if open == "\x1b[41m" && payload.bytes().all(|b| matches!(b, b' ' | b'\t' | b'\r')) {
            continue;
        }
        if let (after_reset, true) = strip_one_leading_reset(payload) {
            if after_reset.starts_with(open) {
                saw_split = true;
                continue;
            }
            // Git emits `<open>+<reset>\x1b[41m<spaces>` for a whitespace-only added line.
            if after_reset.starts_with("\x1b[41m") {
                continue;
            }
        }
        return false;
    }
    saw_split
}

/// Strips one Git `+` sign-split (`<reset><open>`) from an outer-cleaned Stage 1
/// line for Stage 2 retrievable output, returning `None` when not applicable.
pub(super) fn strip_git_plus_sign_split<'a>(
    raw: &str,
    cleaned_stage1: &'a str,
) -> Option<Cow<'a, str>> {
    let (body, _) = split_line_ending(raw);
    let (_, had_lead, open_sgr) = split_leading_sgr(body);
    if !had_lead {
        return None;
    }
    let open = open_sgr?;
    let after_plus = cleaned_stage1.strip_prefix('+')?;
    let (after_reset, true) = strip_one_leading_reset(after_plus) else {
        return None;
    };
    let rest = after_reset.strip_prefix(open)?;
    let mut out = String::with_capacity(1 + rest.len());
    out.push('+');
    out.push_str(rest);
    Some(Cow::Owned(out))
}

/// Cleans unambiguous outer framing SGR on a hunk body line while preserving
/// all literal SGR bytes inside file content.
///
/// `prefix_cols` is `1` for unified hunks (` `, `+`, `-`) and `parents` for combined hunks.
/// Producer-specific behavior:
/// - `DiffProducer::Git`: strips at most one trailing `\x1b[m` on unprefixed context
///   lines in colored sections (Git appends one reset even when the payload itself ends
///   with literal `\x1b[m`), plus outer leading SGR and at most one trailing reset on
///   prefixed changed lines. Mid-line sequences (including Git `+` sign-splits and
///   `\x1b[m\x1b[41m` whitespace highlights) stay untouched in Stage 1.
/// - `DiffProducer::BareUnified`: leaves context lines untouched verbatim (GNU and BSD
///   `diff --color=always` do not wrap context lines) and strips only outer leading SGR
///   plus at most one trailing reset on colored changed lines.
pub(super) fn clean_hunk_body_line<'a>(
    line: &'a str,
    prefix_cols: usize,
    section_colored: bool,
    producer: DiffProducer,
) -> (Cow<'a, str>, bool) {
    let (body, ending) = split_line_ending(line);
    let (after_lead, had_lead, _) = split_leading_sgr(body);

    if after_lead.is_empty() {
        if had_lead {
            return (Cow::Owned(ending.to_owned()), true);
        }
        return (Cow::Borrowed(line), false);
    }

    if after_lead.starts_with("\\ No newline at end of file") {
        // Git emits `\ No newline at end of file\x1b[m\n` (no leading SGR,
        // single trailing reset) in colored diffs.
        let (cleaned_body, had_trailing) =
            if had_lead || (section_colored && producer == DiffProducer::Git) {
                strip_one_trailing_reset(after_lead)
            } else {
                (after_lead, false)
            };
        if !had_lead && !had_trailing {
            return (Cow::Borrowed(line), false);
        }
        let mut out = String::with_capacity(cleaned_body.len() + ending.len());
        out.push_str(cleaned_body);
        out.push_str(ending);
        return (Cow::Owned(out), true);
    }

    if !had_lead {
        // GNU/BSD `diff --color=always` and uncolored diffs never wrap context lines.
        if !section_colored || producer != DiffProducer::Git {
            return (Cow::Borrowed(line), false);
        }
        // In `git diff --color=always`, unchanged context lines carry no leading
        // SGR and append a single trailing `\x1b[m` reset before `\n`.
        if let Some(stripped) = body.strip_suffix("\x1b[m") {
            let mut out = String::with_capacity(stripped.len() + ending.len());
            out.push_str(stripped);
            out.push_str(ending);
            return (Cow::Owned(out), true);
        }
        return (Cow::Borrowed(line), false);
    }

    if after_lead.len() < prefix_cols {
        return (Cow::Borrowed(line), false);
    }
    let prefix_bytes = &after_lead.as_bytes()[..prefix_cols];
    if !prefix_bytes
        .iter()
        .all(|&b| matches!(b, b' ' | b'+' | b'-'))
    {
        return (Cow::Borrowed(line), false);
    }
    let sign_prefix = &after_lead[..prefix_cols];
    let (payload, _) = strip_one_trailing_reset(&after_lead[prefix_cols..]);

    let mut out = String::with_capacity(sign_prefix.len() + payload.len() + ending.len());
    out.push_str(sign_prefix);
    out.push_str(payload);
    out.push_str(ending);
    (Cow::Owned(out), true)
}
