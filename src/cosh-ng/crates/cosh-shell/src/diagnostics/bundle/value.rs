//! Where a redacted `KEY=value` secret ends in diagnostics text.

/// Returns the end of the value that starts at `content_start` for the key
/// that starts at `key_start`. Only a URL query parameter also ends at `&`;
/// in a plain assignment `&` can be part of the secret and stays redacted.
pub(super) fn value_end(
    input: &str,
    key_start: usize,
    content_start: usize,
    quote: Option<u8>,
) -> usize {
    let in_query = in_url_query(input, key_start);
    // Inside a JSON string the first unescaped `"` ends the string, so the
    // wider redaction must not swallow it.
    let json = quote.is_none() && in_json_string(input, key_start);
    let mut escaped = false;
    input[content_start..]
        .find(|ch: char| {
            let string_end = json && !escaped && ch == '"';
            escaped = json && !escaped && ch == '\\';
            quote.map_or(
                ch.is_whitespace()
                    || matches!(ch, ',' | '}')
                    || (in_query && ch == '&')
                    || string_end,
                |q| ch as u8 == q,
            )
        })
        .map_or(input.len(), |end| content_start + end)
}

/// True when `key_start` is inside a string value of a log line that is
/// valid JSON. Other `{`-led lines have no trusted string boundary.
fn in_json_string(input: &str, key_start: usize) -> bool {
    let line_start = input[..key_start].rfind('\n').map_or(0, |index| index + 1);
    let line_end = input[key_start..]
        .find('\n')
        .map_or(input.len(), |index| key_start + index);
    let line = &input[line_start..key_start];
    if !line.trim_start().starts_with('{') || !is_json(&input[line_start..line_end]) {
        return false;
    }
    let (mut inside, mut escaped) = (false, false);
    for byte in line.bytes() {
        match byte {
            _ if escaped => escaped = false,
            b'\\' => escaped = true,
            b'"' => inside = !inside,
            _ => {}
        }
    }
    inside
}

/// Checks JSON syntax with an explicit stack instead of recursion, so a
/// deeply nested sibling field cannot hit a parser depth limit and drop the
/// string boundary.
fn is_json(line: &str) -> bool {
    let bytes = line.as_bytes();
    let mut stack = Vec::new();
    // `next`: b'v' value, b'k' key, b':' colon, b',' comma or closer.
    let (mut at, mut next, mut can_close) = (0, b'v', false);
    while at < bytes.len() {
        let (start, byte) = (at, bytes[at]);
        at += 1;
        match byte {
            // JSON whitespace is only space, tab, LF and CR (RFC 8259).
            b' ' | b'\t' | b'\n' | b'\r' => continue,
            b'{' | b'[' if next == b'v' => {
                // `}` and `]` are two bytes after `{` and `[`.
                stack.push(byte + 2);
                (next, can_close) = (if byte == b'{' { b'k' } else { b'v' }, true);
                continue;
            }
            b'}' | b']' if (next == b',' || can_close) && stack.pop() == Some(byte) => next = b',',
            b':' if next == b':' => next = b'v',
            b',' if next == b',' && !stack.is_empty() => {
                next = if stack.last() == Some(&b'}') {
                    b'k'
                } else {
                    b'v'
                };
            }
            b'"' if matches!(next, b'v' | b'k') => {
                let mut escaped = false;
                while at < bytes.len() && (escaped || bytes[at] != b'"') {
                    escaped = !escaped && bytes[at] == b'\\';
                    at += 1;
                }
                at += 1;
                if at > bytes.len() || serde_json::from_str::<String>(&line[start..at]).is_err() {
                    return false;
                }
                next = if next == b'k' { b':' } else { b',' };
            }
            _ if next == b'v' => {
                while at < bytes.len() && !b" \t\r\n,:]}".contains(&bytes[at]) {
                    at += 1;
                }
                if serde_json::from_str::<serde_json::Value>(&line[start..at]).is_err() {
                    return false;
                }
                next = b',';
            }
            _ => return false,
        }
        can_close = false;
    }
    stack.is_empty() && next == b','
}

fn in_url_query(input: &str, key_start: usize) -> bool {
    let bytes = input.as_bytes();
    let mut name_start = key_start;
    while name_start > 0
        && matches!(
            bytes[name_start - 1],
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'_' | b'-'
        )
    {
        name_start -= 1;
    }
    if name_start == 0 || !matches!(bytes[name_start - 1], b'?' | b'&') {
        return false;
    }
    // Take the token before the name, ending at characters a raw URL cannot
    // contain. A `,`, `;` or `#` in it leaves the boundary ambiguous (a query
    // value, a fragment or a new log field), so keep the wider redaction
    // rather than guess.
    let token_start = input[..name_start]
        .rfind(|ch: char| {
            ch.is_whitespace() || matches!(ch, '"' | '`' | '<' | '>' | '{' | '}' | '|' | '\\' | '^')
        })
        .map_or(0, |index| {
            index + input[index..].chars().next().map_or(1, char::len_utf8)
        });
    let token = &input[token_start..name_start];
    if token.contains([';', '#']) {
        return false;
    }
    // A comma is ambiguous in a raw log line, but inside a JSON string
    // value it belongs to the same URL unless a field-like segment
    // follows it.
    if token.contains(',') && !json_string_url(bytes, token_start, token) {
        return false;
    }
    // Require a URL (scheme, or absolute path optionally after a
    // `field=`/`field:` prefix) whose query started in this token.
    token.split_once('?').is_some_and(|(head, _)| {
        head.contains("://")
            || head.find('/').is_some_and(|slash| {
                slash == 0 || head[..slash].ends_with(['=', ':', '(', '[', '\''])
            })
    })
}

/// True when the token is a JSON string value (opening quote after
/// a colon, comma, bracket or brace) and no comma in it starts a
/// field-like name=value or name:value segment, so commas stay in
/// the query.
fn json_string_url(bytes: &[u8], token_start: usize, token: &str) -> bool {
    if token_start == 0 || bytes[token_start - 1] != b'"' {
        return false;
    }
    let mut before = token_start - 1;
    while before > 0 && matches!(bytes[before - 1], b' ' | b'\t') {
        before -= 1;
    }
    if before == 0 || !matches!(bytes[before - 1], b':' | b',' | b'[' | b'{') {
        return false;
    }
    !token.split(',').skip(1).any(|part| {
        let name_len = part
            .find(|ch: char| !(ch.is_ascii_alphanumeric() || matches!(ch, '_' | '-')))
            .unwrap_or(part.len());
        name_len > 0 && part[name_len..].starts_with(['=', ':'])
    })
}
