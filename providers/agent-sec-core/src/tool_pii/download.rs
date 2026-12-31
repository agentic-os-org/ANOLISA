//! Hide only the assignment key of a trusted download. The scanner still sees
//! the host, path, value (including independently recognizable secrets) and context.

use serde_json::Value;

const MARKER: &str = "?~";
// Equal byte lengths preserve size checks on the reconstructed result.
const KEYS: [(&str, &str); 3] = [
    ("token", "~url~"),
    ("access_token", "~signed_url~"),
    ("sig", "~s~"),
];

fn boundary(c: char) -> bool {
    c.is_ascii_whitespace() || c == '"'
}

fn unreserved(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b"-._~".contains(&b)
}

// Accept a deliberately small URL grammar. Match the entire authority verbatim
// and require one unambiguous query field. Everything else goes to the scanner.
fn download(word: &str, hosts: &[String]) -> Option<String> {
    let (base, query) = word.split_once('?')?;
    let (host, path) = base.strip_prefix("https://")?.split_once('/')?;
    let (key, value) = query.split_once('=')?;
    let (_, alias) = KEYS.iter().find(|(name, _)| *name == key)?;
    if value.is_empty()
        || !value.bytes().all(unreserved)
        || !path.bytes().all(|b| unreserved(b) || b == b'/')
        || !hosts.iter().any(|allowed| allowed == host)
    {
        return None;
    }
    Some(format!("{base}?{alias}={value}"))
}

// Transform decoded leaves once so all scans see the same links, even when
// JSON escapes the whitespace around them. A collision anywhere, including
// in an object key, disables substitution for the entire result.
pub(super) fn prepare(
    value: &Value,
    slot: Option<&str>,
    hosts: &[String],
) -> Option<(Value, Option<String>)> {
    if hosts.is_empty() || slot.is_some_and(|s| s.contains(MARKER)) {
        return None;
    }
    let raw = value.to_string();
    if raw.contains(MARKER) || !raw.contains("https://") {
        return None;
    }
    let mut result = value.clone();
    shield_leaves(&mut result, hosts);
    if result == *value {
        return None;
    }
    let projection = match slot {
        Some(s) if !value.is_string() && s == raw => Some(result.to_string()),
        Some(s) => shield(s, hosts),
        None => None,
    };
    Some((result, projection))
}

fn shield_leaves(value: &mut Value, hosts: &[String]) {
    match value {
        Value::String(text) => {
            if let Some(shielded) = shield(text, hosts) {
                *text = shielded;
            }
        }
        Value::Array(items) => items.iter_mut().for_each(|v| shield_leaves(v, hosts)),
        Value::Object(fields) => fields.values_mut().for_each(|v| shield_leaves(v, hosts)),
        _ => {}
    }
}

fn shield(text: &str, hosts: &[String]) -> Option<String> {
    if hosts.is_empty() || !text.contains("https://") || text.contains(MARKER) {
        return None;
    }
    let mut result = String::with_capacity(text.len());
    for part in text.split_inclusive(boundary) {
        let word = part.trim_end_matches(boundary);
        if let Some(masked) = download(word, hosts) {
            result.push_str(&masked);
            result.push_str(&part[word.len()..]);
        } else {
            result.push_str(part);
        }
    }
    (result != text).then_some(result)
}

fn marked(text: &str) -> impl Iterator<Item = &str> {
    text.split(boundary).filter(|word| word.contains(MARKER))
}

pub(super) fn restore(input: &str, mut masked: String) -> Result<String, &'static str> {
    if !input.contains(MARKER) && !masked.contains(MARKER) {
        return Ok(masked);
    }
    // Only restore keys on the same intact URLs, with identical order and count.
    // Never copy any secret or other value back from the unredacted result.
    if !marked(input).eq(marked(&masked)) {
        return Err("unsupported_pii_result");
    }
    for (key, alias) in KEYS {
        masked = masked.replace(&format!("?{alias}="), &format!("?{key}="));
    }
    Ok(masked)
}

#[cfg(test)]
#[path = "../../tests/pii/download.rs"]
mod tests;
