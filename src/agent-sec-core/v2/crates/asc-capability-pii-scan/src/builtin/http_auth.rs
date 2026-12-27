//! Same-line HTTP credentials. The header pattern consumes only the prefix so
//! quoted Digest parameters can be parsed without regex backtracking.

use super::{Candidate, Captures, ScanError, Text, candidate, check_deadline};
use base64::{
    Engine as _,
    engine::general_purpose::{STANDARD, STANDARD_NO_PAD},
};
use std::collections::BTreeMap;
use std::time::Instant;

pub(super) fn credential<'a>(
    text: &Text<'a>,
    captures: &Captures<'_>,
    position: &mut usize,
    deadline: Option<Instant>,
) -> Result<Option<Candidate<'a>>, ScanError> {
    let scheme = captures.get(1).ok_or(ScanError::Matching)?.as_str();
    let start = *position;
    let tail = &text.input[start..];
    let len = if scheme.eq_ignore_ascii_case("digest") {
        digest_len(tail, deadline)?
    } else {
        token_len(tail, scheme.eq_ignore_ascii_case("basic"))
    };
    let Some(len) = len else { return Ok(None) };
    *position += len;
    let mut found = candidate(
        text,
        start..*position,
        "bearer_token",
        0.92,
        BTreeMap::new(),
    );
    // Even a short visible prefix can disclose a Basic username. Mask the
    // entire payload in both client evidence and redacted output.
    found.full_mask = Some("[REDACTED_TOKEN]");
    Ok(Some(found))
}

fn token_len(tail: &str, basic: bool) -> Option<usize> {
    let end = tail
        .find(|c: char| !c.is_ascii_alphanumeric() && !"+/=".contains(c))
        .unwrap_or(tail.len());
    let token = &tail[..end];
    if token.len() < 4
        || tail[end..]
            .chars()
            .next()
            .is_some_and(|c| c == '-' || super::token_word(c))
    {
        return None;
    }
    let engine = if token.ends_with('=') {
        STANDARD
    } else {
        STANDARD_NO_PAD
    };
    let decoded = engine.decode(token).ok()?;
    if basic {
        // Require the user/password separator, including for short pairs.
        (decoded.len() > 1 && decoded.contains(&b':') && !decoded.iter().any(u8::is_ascii_control))
            .then_some(end)
    } else {
        // A word following "Negotiate" is often prose, not a ticket.
        let body = token.trim_end_matches('=');
        let ticket = token.bytes().any(|b| !b.is_ascii_alphabetic())
            || (body.bytes().skip(1).any(|b| b.is_ascii_uppercase())
                && body.bytes().any(|b| b.is_ascii_lowercase()));
        (end >= 8 && ticket && !placeholder(body) && !body.bytes().all(|b| b == body.as_bytes()[0]))
            .then_some(end)
    }
}

fn placeholder(value: &str) -> bool {
    let value = value.trim();
    value.is_empty()
        || value.starts_with(['<', '$', '{', '[', '*'])
        || value.eq_ignore_ascii_case("redacted")
        || value.eq_ignore_ascii_case("placeholder")
}

fn digest_len(input: &str, deadline: Option<Instant>) -> Result<Option<usize>, ScanError> {
    const PARAMETERS: &[&str] = &[
        "realm",
        "nonce",
        "uri",
        "algorithm",
        "cnonce",
        "opaque",
        "qop",
        "nc",
        "userhash",
    ];
    let mut rest = input;
    let mut end = 0;
    let mut credential = false;
    loop {
        check_deadline(deadline)?;
        let key_end = rest
            .find(|c: char| !c.is_ascii_alphanumeric() && c != '*')
            .unwrap_or(rest.len());
        let key = &rest[..key_end];
        // Stop before unrelated comma-separated log fields.
        let identity = ["username", "username*", "response"]
            .iter()
            .any(|s| key.eq_ignore_ascii_case(s));
        if !identity && !PARAMETERS.iter().any(|s| key.eq_ignore_ascii_case(s)) {
            break;
        }
        let Some(value) = rest[key_end..]
            .trim_start_matches([' ', '\t'])
            .strip_prefix('=')
        else {
            break;
        };
        let value = value.trim_start_matches([' ', '\t']);
        let Some((contents, after)) = parameter(value, key.ends_with('*'), deadline)? else {
            break;
        };
        credential |= identity && !placeholder(contents);
        end = input.len() - after.len();
        let Some(next) = after.trim_start_matches([' ', '\t']).strip_prefix(',') else {
            break;
        };
        rest = next.trim_start_matches([' ', '\t']);
    }
    Ok(credential.then_some(end))
}

// JSON strings and double-quoted curl arguments escape the HTTP quotes once.
// Count backslashes so an escaped quote or comma cannot expose the suffix.
fn parameter(
    input: &str,
    extended: bool,
    deadline: Option<Instant>,
) -> Result<Option<(&str, &str)>, ScanError> {
    let delimiter = if input.starts_with("\\\"") {
        2
    } else if input.starts_with('"') {
        1
    } else {
        let end = input
            .find(|c: char| {
                !(c.is_ascii_alphanumeric() || "-._~+/=*%:".contains(c) || (extended && c == '\''))
            })
            .unwrap_or(input.len());
        return Ok((end > 0).then(|| input.split_at(end)));
    };
    let mut slashes = 0;
    let rest = &input[delimiter..];
    for (index, byte) in rest.bytes().enumerate() {
        if index % 4096 == 0 {
            check_deadline(deadline)?;
        }
        match byte {
            b'\r' | b'\n' => break,
            b'\\' => slashes += 1,
            b'"' if slashes % (2 * delimiter) == delimiter - 1 => {
                return Ok(Some((&rest[..index + 1 - delimiter], &rest[index + 1..])));
            }
            _ => slashes = 0,
        }
    }
    Ok(None)
}
