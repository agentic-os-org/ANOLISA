//! Central secret redaction for provider, hook, and session persistence boundaries.

use std::sync::OnceLock;

use regex::Regex;
use serde::Serialize;
use serde_json::Value;

mod private_key;

use private_key::{private_key_marker_range, redact_private_key_blocks};

use crate::provider::{Message, MessageContent, MessageContentBlock};

#[cfg(test)]
thread_local! {
    static REDACTION_WORK: std::cell::Cell<(usize, usize, usize)> = const { std::cell::Cell::new((0, 0, 0)) };
}

#[cfg(test)]
pub(crate) fn redaction_work(reset: bool) -> (usize, usize, usize) {
    REDACTION_WORK.with(|work| {
        let current = work.get();
        if reset {
            work.set((0, 0, 0));
        }
        current
    })
}

#[cfg(test)]
fn record_work(intervals: usize, aliases: usize, bytes: usize) {
    let current = redaction_work(false);
    REDACTION_WORK.with(|work| {
        work.set((
            current.0 + intervals,
            current.1 + aliases,
            current.2 + bytes,
        ))
    });
}

pub(crate) fn redact_text(text: &str) -> String {
    let (redacted, private_key_block) = redact_text_patterns(text);
    if private_key_block {
        return redacted;
    }
    if let Ok(mut value @ (Value::Object(_) | Value::Array(_))) =
        serde_json::from_str::<Value>(text)
    {
        let sensitive =
            redact_json_text_value(&mut value, |key| redact_text_patterns(key).0, redact_text);
        return if !sensitive && redacted == text {
            text.to_string()
        } else {
            serde_json::to_string(&value).unwrap_or_default()
        };
    }
    redacted
}

pub(crate) fn redact_log_stream(text: &str) -> String {
    // A PEM block can span several structured records and plain lines.
    let pem_filtered;
    let text = if text.contains("-----") {
        pem_filtered = redact_private_key_blocks(text).0;
        pem_filtered.as_str()
    } else {
        text
    };
    const REDACTED_VALUE: &str = "\"<redacted>\"";
    static JSON_PARTS: OnceLock<Regex> = OnceLock::new();
    let parts = JSON_PARTS.get_or_init(|| {
        Regex::new(r#"\{|\[|("(?:\\[^\r\n]|[^"\\\r\n])*")(?:([ \t\r\n]*:)|(?m:[ \t]*\r?$))"#)
            .unwrap_or_else(|_| unreachable!("static JSON pattern must compile"))
    });
    let mut filtered = String::new();
    let mut records = Vec::new();
    let mut marker = String::new();
    let mut cursor = 0;
    let mut scanned_through = 0;
    for captures in parts.captures_iter(text) {
        let Some(part) = captures.get(0) else {
            continue;
        };
        if part.start() < scanned_through {
            continue;
        }
        let (start, end, replacement) = match (captures.get(1), captures.get(2)) {
            (Some(key), Some(_)) => {
                let Ok(name) = serde_json::from_str::<String>(key.as_str()) else {
                    continue;
                };
                let sensitive = is_sensitive_key(&name)
                    || sensitive_assignment_pattern().is_match(&format!("{name}=x"));
                let line = text[part.end()..].split(['\r', '\n']).next().unwrap_or("");
                let value = line.trim_start();
                if !sensitive && !value.starts_with('"') {
                    continue;
                }
                let line_end = part.end() + line.len();
                let start = line_end - value.len();
                let mut stream = serde_json::Deserializer::from_str(value).into_iter::<Value>();
                let parsed = stream.next();
                let end = if matches!(&parsed, Some(Ok(_))) {
                    start + stream.byte_offset()
                } else {
                    line_end
                };
                let replacement = if sensitive {
                    REDACTED_VALUE.to_string()
                } else {
                    let Some(Ok(Value::String(decoded))) = parsed else {
                        continue;
                    };
                    scanned_through = end;
                    let redacted = redact_log_json_string(&decoded);
                    if redacted == decoded {
                        continue;
                    }
                    serde_json::to_string(&redacted).unwrap_or_else(|_| REDACTED_VALUE.to_string())
                };
                let field = &text[part.start()..start];
                (part.start(), end, format!("{field}{replacement}"))
            }
            (Some(quoted), None) => {
                let Ok(decoded) = serde_json::from_str::<String>(quoted.as_str()) else {
                    continue;
                };
                let redacted = redact_log_json_string(&decoded);
                if redacted == decoded {
                    continue;
                }
                let replacement =
                    serde_json::to_string(&redacted).unwrap_or_else(|_| REDACTED_VALUE.to_string());
                (quoted.start(), quoted.end(), replacement)
            }
            _ => {
                let start = part.start();
                let mut stream =
                    serde_json::Deserializer::from_str(&text[start..]).into_iter::<Value>();
                let Some(Ok(mut record @ (Value::Object(_) | Value::Array(_)))) = stream.next()
                else {
                    continue;
                };
                scanned_through = start + stream.byte_offset();
                if !redact_json_text_value(
                    &mut record,
                    redact_log_json_string,
                    redact_log_json_string,
                ) {
                    continue;
                }
                let replacement =
                    serde_json::to_string(&record).unwrap_or_else(|_| REDACTED_VALUE.to_string());
                (start, scanned_through, replacement)
            }
        };
        if records.is_empty() {
            for index in 0.. {
                marker = format!("\0cosh-log-record-{index}\0");
                if !text.contains(&marker) {
                    break;
                }
            }
        }
        filtered.push_str(&text[cursor..start]);
        filtered.push_str(&marker);
        filtered.push_str(&records.len().to_string());
        filtered.push('\0');
        records.push(replacement);
        cursor = end;
        scanned_through = end;
    }
    if records.is_empty() {
        return redact_text(text);
    }
    filtered.push_str(&text[cursor..]);
    // Only restore records that the surrounding raw text did not redact.
    let redacted = redact_text_patterns(&filtered).0;
    let mut pieces = redacted.split(&marker);
    let mut output = pieces.next().unwrap_or_default().to_string();
    for piece in pieces {
        let (index, rest) = piece.split_once('\0').unwrap_or(("", piece));
        if let Some(record) = index
            .parse::<usize>()
            .ok()
            .and_then(|index| records.get(index))
        {
            output.push_str(record);
        }
        output.push_str(rest);
    }
    output
}

fn redact_log_json_string(text: &str) -> String {
    let redacted = redact_log_stream(text);
    // A raw header match in the serialized value could consume adjacent fields.
    if redacted != text
        && serde_json::to_string(&redacted)
            .is_ok_and(|encoded| redact_text_patterns(&encoded).0 != encoded)
    {
        return "<redacted>".to_string();
    }
    redacted
}

fn redact_json_text_value(
    value: &mut Value,
    redact_key: fn(&str) -> String,
    redact_string: fn(&str) -> String,
) -> bool {
    match value {
        Value::Object(values) => {
            let reserved: std::collections::HashSet<_> = values.keys().cloned().collect();
            let mut sensitive = false;
            let mut next_suffix = std::collections::HashMap::new();
            for (key, mut value) in std::mem::take(values) {
                let mut safe_key = redact_key(&key);
                if safe_key != key {
                    sensitive = true;
                    let base = safe_key.clone();
                    let suffix = next_suffix.entry(base.clone()).or_insert(0usize);
                    while reserved.contains(&safe_key) || values.contains_key(&safe_key) {
                        #[cfg(test)]
                        record_work(0, 1, 0);
                        *suffix += 1;
                        safe_key = format!("{base}-{suffix}");
                    }
                }
                if is_sensitive_key(&key)
                    || sensitive_assignment_pattern().is_match(&format!("{key}=x"))
                {
                    value = Value::String("<redacted>".to_string());
                    sensitive = true;
                } else {
                    sensitive |= redact_json_text_value(&mut value, redact_key, redact_string);
                }
                values.insert(safe_key, value);
            }
            sensitive
        }
        Value::Array(values) => {
            let mut sensitive = false;
            for value in values {
                sensitive |= redact_json_text_value(value, redact_key, redact_string);
            }
            sensitive
        }
        Value::String(text) => {
            let redacted = redact_string(text);
            let sensitive = redacted.as_str() != text.as_str();
            *text = redacted;
            sensitive
        }
        Value::Null | Value::Bool(_) | Value::Number(_) => false,
    }
}

fn redact_text_patterns(text: &str) -> (String, bool) {
    let (mut redacted, private_key_block) = redact_private_key_blocks(text);
    if private_key_block
        && matches!(
            serde_json::from_str::<Value>(text),
            Ok(Value::Object(_) | Value::Array(_))
        )
    {
        return (redacted, true);
    }
    for (pattern, replacement) in [
        (cookie_header_pattern(), "$prefix<redacted>"),
        (authorization_pattern(), "$prefix$scheme <redacted>"),
        (bearer_pattern(), "$prefix<redacted>"),
        (url_password_pattern(), "$prefix<redacted>@"),
        (sensitive_flag_pattern(), "$prefix<redacted>"),
        (sensitive_assignment_pattern(), "$prefix<redacted>"),
        (github_token_pattern(), "<redacted>"),
        (opaque_token_pattern(), "<redacted>"),
        (jwt_pattern(), "<redacted>"),
        (aws_access_key_pattern(), "$prefix<redacted>"),
        (alibaba_access_key_pattern(), "<redacted>"),
    ] {
        redacted = pattern.replace_all(&redacted, replacement).into_owned();
    }
    (redacted, private_key_block)
}

/// Returns whether text matches a redaction rule or private-key end marker.
pub(crate) fn contains_sensitive_text(text: &str) -> bool {
    text.lines()
        .any(|line| private_key_marker_range(line, "-----END ").is_some())
        || redact_text(text) != text
}

pub(crate) fn redact_value(value: &mut Value) {
    match value {
        Value::Object(values) => {
            for (key, value) in values {
                if is_sensitive_key(key) {
                    *value = Value::String("<redacted>".to_string());
                } else {
                    redact_value(value);
                }
            }
        }
        Value::Array(values) => {
            for value in values {
                redact_value(value);
            }
        }
        Value::String(text) => *text = redact_text(text),
        Value::Null | Value::Bool(_) | Value::Number(_) => {}
    }
}

pub(crate) fn to_redacted_json<T: Serialize>(value: &T) -> String {
    let Ok(mut value) = serde_json::to_value(value) else {
        return String::new();
    };
    redact_value(&mut value);
    serde_json::to_string(&value).unwrap_or_default()
}

/// Hook payload subtrees holding tool declarations. These are JSON Schema —
/// a property named `api_key` is a *declaration*, not a secret, so key-based
/// redaction would replace the property object with `"<redacted>"` and hand
/// the model (or the hook) a corrupt schema. Both the canonical
/// `llm_request.config.tools` and the legacy `llm_request.tools` positions are
/// listed so hook output written against either survives intact.
pub(crate) const TOOL_DECLARATION_PATHS: &[&[&str]] = &[
    &["llm_request", "config", "tools"],
    &["llm_request", "tools"],
];

/// Like [`to_redacted_json`], but applies structure-preserving redaction to the
/// subtrees at `schema_paths` instead of key-based redaction. Paths that are
/// absent are ignored, so this is safe to use for every hook event.
pub(crate) fn to_redacted_json_with_schemas<T: Serialize>(
    value: &T,
    schema_paths: &[&[&str]],
) -> String {
    let Ok(mut value) = serde_json::to_value(value) else {
        return String::new();
    };
    redact_value_with_schemas(&mut value, schema_paths);
    serde_json::to_string(&value).unwrap_or_default()
}

pub(crate) fn redact_value_with_schemas(value: &mut Value, schema_paths: &[&[&str]]) {
    let detached: Vec<Option<Value>> = schema_paths
        .iter()
        .map(|path| detach_path(value, path))
        .collect();

    redact_value(value);

    for (path, subtree) in schema_paths.iter().zip(detached) {
        if let Some(mut subtree) = subtree {
            redact_schema_value(&mut subtree);
            reattach_path(value, path, subtree);
        }
    }
}

/// Structure-preserving redaction: scrubs secret *shapes* out of string leaves
/// but never replaces a value because its key name looks sensitive.
fn redact_schema_value(value: &mut Value) {
    match value {
        Value::Object(values) => {
            for value in values.values_mut() {
                redact_schema_value(value);
            }
        }
        Value::Array(values) => {
            for value in values {
                redact_schema_value(value);
            }
        }
        Value::String(text) => *text = redact_text(text),
        Value::Null | Value::Bool(_) | Value::Number(_) => {}
    }
}

/// Removes the subtree at `path`, leaving `Null` behind so [`reattach_path`]
/// can find the slot again after the surrounding value has been redacted.
fn detach_path(value: &mut Value, path: &[&str]) -> Option<Value> {
    let mut cursor = value;
    for key in path {
        cursor = cursor.as_object_mut()?.get_mut(*key)?;
    }
    (!cursor.is_null()).then(|| cursor.take())
}

fn reattach_path(value: &mut Value, path: &[&str], subtree: Value) {
    let mut cursor = value;
    for key in path {
        let Some(next) = cursor.as_object_mut().and_then(|map| map.get_mut(*key)) else {
            return;
        };
        cursor = next;
    }
    *cursor = subtree;
}

pub(crate) fn redact_messages(messages: &mut [Message]) {
    for message in messages {
        redact_message(message);
    }
}

fn redact_message(message: &mut Message) {
    match &mut message.content {
        MessageContent::Text(text) => *text = redact_text(text),
        MessageContent::Blocks(blocks) => {
            for block in blocks {
                match block {
                    MessageContentBlock::Text { text } => *text = redact_text(text),
                    MessageContentBlock::ToolResult { content, .. } => {
                        *content = redact_text(content);
                    }
                }
            }
        }
    }

    if let Some(reasoning) = &mut message.reasoning_content {
        *reasoning = redact_text(reasoning);
    }

    if let Some(tool_calls) = &mut message.tool_calls {
        for tool_call in tool_calls {
            tool_call.function.arguments = redact_json_or_text(&tool_call.function.arguments);
        }
    }
}

pub(crate) fn redact_json_or_text(text: &str) -> String {
    let Ok(mut value) = serde_json::from_str::<Value>(text) else {
        return redact_text(text);
    };
    redact_value(&mut value);
    serde_json::to_string(&value).unwrap_or_else(|_| redact_text(text))
}

/// Exact-match, not substring: `tokenizer` and `api_key_id`-style keys
/// contain secret-looking fragments but are not secrets, so the platform
/// redactor's substring needles (SENSITIVE_KEY_NEEDLES) cannot be reused
/// here verbatim. Extend this set only with names that are unambiguous
/// secrets — keep in sync with cosh-platform/src/audit/redact.rs.
fn is_sensitive_key(key: &str) -> bool {
    let normalized = key
        .chars()
        .filter(|ch| ch.is_ascii_alphanumeric())
        .flat_map(char::to_lowercase)
        .collect::<String>();
    matches!(
        normalized.as_str(),
        "password"
            | "passwd"
            | "passphrase"
            | "token"
            | "accesstoken"
            | "refreshtoken"
            | "idtoken"
            | "sessiontoken"
            | "authtoken"
            | "secret"
            | "secretkey"
            | "secretaccesskey"
            | "clientsecret"
            | "privatekey"
            | "apikey"
            | "accesskey"
            | "accesskeyid"
            | "accesskeysecret"
            | "securitytoken"
            | "ststoken"
            | "awssecretaccesskey"
            | "awsaccesskeyid"
            | "openaiapikey"
            | "dashscopeapikey"
            | "githubtoken"
            | "credentials"
            | "credential"
            | "bearer"
            | "authorization"
            | "cookie"
            | "setcookie"
    )
}

fn cookie_header_pattern() -> &'static Regex {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN.get_or_init(|| {
        // The pattern is a compile-time constant covered by the tests below.
        Regex::new(r"(?im)(?P<prefix>\b(?:set-cookie|cookie)\s*:\s*)[^\r\n]*")
            .unwrap_or_else(|_| unreachable!("static cookie pattern must compile"))
    })
}

fn authorization_pattern() -> &'static Regex {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN.get_or_init(|| {
        // The pattern is a compile-time constant covered by the tests below.
        Regex::new(
            r"(?i)(?P<prefix>\bauthorization\s*(?::|=)\s*)(?P<scheme>bearer|basic|token)?\s*(?P<value>[^\s,;&]+)",
        )
        .unwrap_or_else(|_| unreachable!("static authorization pattern must compile"))
    })
}

fn bearer_pattern() -> &'static Regex {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN.get_or_init(|| {
        // The pattern is a compile-time constant covered by the tests below.
        Regex::new(r"(?i)(?P<prefix>\bbearer\s+)[A-Za-z0-9._~+/=-]+")
            .unwrap_or_else(|_| unreachable!("static bearer pattern must compile"))
    })
}

fn url_password_pattern() -> &'static Regex {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN.get_or_init(|| {
        // The pattern is a compile-time constant covered by the tests below.
        Regex::new(r"(?i)(?P<prefix>\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)[^@/\s]+@")
            .unwrap_or_else(|_| unreachable!("static URL password pattern must compile"))
    })
}

fn sensitive_flag_pattern() -> &'static Regex {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN.get_or_init(|| {
        // The pattern is a compile-time constant covered by the tests below.
        Regex::new(
            r#"(?ix)
            (?P<prefix>
                (?:^|\s)
                --(?:password|passwd|passphrase|token|access[_-]?token|refresh[_-]?token|
                     id[_-]?token|secret|secret[_-]?key|secret[_-]?access[_-]?key|
                     private[_-]?key|auth[_-]?token|session[_-]?token|credentials?|bearer|
                     client[_-]?secret|api[_-]?key|apikey|access[_-]?key|
                     access[_-]?key[_-]?secret|security[_-]?token|authorization)
                (?:=|\s+)
            )
            (?:
                "(?:\\(?:\r?\n|[^\r\n])|[^"\\])*(?:"|$)|
                '[^']*(?:'|$)|
                \\(?:\r?\n|[^\r\n])|
                [^\s;&|()<>"'\\]
            )+
            "#,
        )
        .unwrap_or_else(|_| unreachable!("static sensitive flag pattern must compile"))
    })
}

fn sensitive_assignment_pattern() -> &'static Regex {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN.get_or_init(|| {
        // The pattern is a compile-time constant covered by the tests below.
        Regex::new(
            r#"(?ix)
            (?P<prefix>
                ["']?
                (?:alibaba[_-]?cloud[_-]?access[_-]?key[_-]?id|
                   aws[_-]?access[_-]?key[_-]?id|access[_-]?key[_-]?id|
                   aws[_-]?secret[_-]?access[_-]?key|access[_-]?key[_-]?secret|
                   access[_-]?key|
                   secret[_-]?access[_-]?key|secret[_-]?key|private[_-]?key|
                   session[_-]?token|auth[_-]?token|credentials?|bearer|
                   dashscope[_-]?api[_-]?key|openai[_-]?api[_-]?key|
                   client[_-]?secret|security[_-]?token|refresh[_-]?token|
                   access[_-]?token|github[_-]?token|id[_-]?token|
                   password|passphrase|passwd|api[_-]?key|apikey|token|secret)
                ["']?
                \s*(?:\+?=|:)\s*
            )
            (?:
                "(?:\\(?:\r?\n|[^\r\n])|[^"\\])*(?:"|$)|
                '[^']*(?:'|$)|
                \\(?:\r?\n|[^\r\n])|
                [^\s;&|()<>"'\\]
            )+
            "#,
        )
        .unwrap_or_else(|_| unreachable!("static sensitive assignment pattern must compile"))
    })
}

fn github_token_pattern() -> &'static Regex {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN.get_or_init(|| {
        // The pattern is a compile-time constant covered by the tests below.
        Regex::new(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")
            .unwrap_or_else(|_| unreachable!("static GitHub token pattern must compile"))
    })
}

fn opaque_token_pattern() -> &'static Regex {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN.get_or_init(|| {
        // The pattern is a compile-time constant covered by the tests below.
        Regex::new(
            r"\b(?:sk-[A-Za-z0-9_-]{10,}|sk_(?:live|test)_[A-Za-z0-9]{10,}|glpat-[A-Za-z0-9_-]{10,}|npm_[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b",
        )
        .unwrap_or_else(|_| unreachable!("static opaque token pattern must compile"))
    })
}

fn jwt_pattern() -> &'static Regex {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN.get_or_init(|| {
        // The pattern is a compile-time constant covered by the tests below.
        Regex::new(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b")
            .unwrap_or_else(|_| unreachable!("static JWT pattern must compile"))
    })
}

fn aws_access_key_pattern() -> &'static Regex {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN.get_or_init(|| {
        // The pattern is a compile-time constant covered by the tests below.
        Regex::new(r"\b(?P<prefix>AKIA|ASIA)[A-Z0-9]{16}\b")
            .unwrap_or_else(|_| unreachable!("static AWS access key pattern must compile"))
    })
}

fn alibaba_access_key_pattern() -> &'static Regex {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN.get_or_init(|| {
        // The pattern is a compile-time constant covered by the tests below.
        Regex::new(r"\bLTAI[A-Za-z0-9]{12,32}\b")
            .unwrap_or_else(|_| unreachable!("static Alibaba access key pattern must compile"))
    })
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::{redact_text, redact_value};

    #[test]
    fn redacts_common_secret_shapes() {
        let input = concat!(
            "Bearer bearer-value ",
            "ALIBABA_CLOUD_ACCESS_KEY_ID=LTAIexampleaccesskey ",
            "OPENAI_API_KEY=sk-example-secret ",
            "--password hunter2 ",
            "AKIA1234567890ABCDEF ",
            "LTAI5tExampleAccessKey ",
            "ghp_abcdefghijklmnopqrstuvwxyz123456 ",
            "https://user:url-password@example.test/path"
        );

        let redacted = redact_text(input);

        for secret in [
            "bearer-value",
            "LTAIexampleaccesskey",
            "sk-example-secret",
            "hunter2",
            "AKIA1234567890ABCDEF",
            "LTAI5tExampleAccessKey",
            "ghp_",
            "url-password",
        ] {
            assert!(!redacted.contains(secret), "{redacted}");
        }
    }

    library_tests! {
        #[test]
        fn redacts_shell_append_assignments() {
            for input in [
                "API_KEY+=append-secret",
                "TOKEN+=\"append-secret\"",
                "PASSWORD+='append-secret'",
            ] {
                let redacted = redact_text(input);
                assert!(!redacted.contains("append-secret"), "{redacted}");
            }
        }
    }

    #[test]
    fn redacts_sensitive_json_keys_and_nested_strings() {
        let mut value = json!({
            "api_key": "short-value",
            "nested": {
                "command": "curl --token command-secret",
                "safe": "visible"
            }
        });

        redact_value(&mut value);

        assert_eq!(value["api_key"], "<redacted>");
        assert_eq!(value["nested"]["safe"], "visible");
        assert!(!value.to_string().contains("short-value"));
        assert!(!value.to_string().contains("command-secret"));
    }

    #[test]
    fn removes_private_key_body() {
        let input = concat!(
            "before\n",
            "-----BEGIN PRIVATE KEY-----\n",
            "private-body\n",
            "-----END PRIVATE KEY-----\n",
            "after"
        );

        assert_eq!(
            redact_text(input),
            "before\n<redacted private key block>\nafter"
        );
    }

    #[test]
    fn preserves_content_after_private_key_end_marker() {
        let input = concat!(
            "-----BEGIN PRIVATE KEY-----\n",
            "private-body\n",
            "-----END PRIVATE KEY-----' --token token-value"
        );

        let redacted = redact_text(input);

        assert_eq!(redacted, "<redacted private key block>' --token <redacted>");
    }

    #[test]
    fn redacts_common_compound_secret_json_keys() {
        // All of these JSON keys returned false from is_sensitive_key
        // before — the values leaked into hook payloads and persisted
        // tool-call arguments.
        let mut value = serde_json::json!({
            "auth_token": "AUTHLEAK123",
            "session_token": "SESSLEAK456",
            "secret_key": "django-insecure-1a2b3c",
            "private_key": "RAWKEYLEAK",
            "access_key": "AKIDLEAK",
            "credentials": "user:pass-leak",
            "bearer": "bearer-leak-9",
        });
        redact_value(&mut value);
        for leaked in [
            "AUTHLEAK123",
            "SESSLEAK456",
            "django-insecure-1a2b3c",
            "RAWKEYLEAK",
            "AKIDLEAK",
            "user:pass-leak",
            "bearer-leak-9",
        ] {
            assert!(!value.to_string().contains(leaked), "leaked {leaked}");
        }
        assert_eq!(value["auth_token"], "<redacted>");
        assert_eq!(value["secret_key"], "<redacted>");
    }

    #[test]
    fn json_key_precision_is_preserved_for_lookalikes() {
        // Exact-match semantics must survive the extension: keys that merely
        // contain secret-looking fragments stay visible.
        let mut value = serde_json::json!({
            "tokenizer": "bert-base-uncased",
            "api_key_id_shape": "not-a-secret",
            "safe": "visible",
        });
        redact_value(&mut value);
        assert_eq!(value["tokenizer"], "bert-base-uncased");
        assert_eq!(value["api_key_id_shape"], "not-a-secret");
        assert_eq!(value["safe"], "visible");
    }

    #[test]
    fn redacts_json_secret_keys_inside_tool_call_arguments() {
        // The session-persistence path: redact_json_or_text parses tool-call
        // arguments as JSON and runs redact_value over the object.
        let out = super::redact_json_or_text(r#"{"auth_token":"AUTHLEAK123","region":"cn"}"#);
        assert!(!out.contains("AUTHLEAK123"), "leaked: {out}");
        assert!(out.contains("<redacted>"), "must mark: {out}");
        assert!(out.contains("cn"), "non-secret fields kept: {out}");
    }
}
