//! Alibaba Cloud credentials are identified by documented assignment names.

use crate::models::{ScanError, Severity, check_deadline};
use fancy_regex::Regex;
use std::ops::Range;
use std::time::Instant;

pub(crate) const PROVIDER: &str = "alibaba_cloud";
pub(crate) const SECRET_MASK: &str = "[REDACTED_SECRET]";

#[derive(Clone, Copy)]
pub(crate) enum Kind {
    AccessKeyId,
    AccessKeySecret,
    SecurityToken,
    BearerToken,
    ModelStudioApiKey,
}

impl Kind {
    pub(crate) const fn name(self) -> &'static str {
        match self {
            Self::AccessKeyId => "access_key_id",
            Self::AccessKeySecret => "access_key_secret",
            Self::SecurityToken => "security_token",
            Self::BearerToken => "bearer_token",
            Self::ModelStudioApiKey => "model_studio_api_key",
        }
    }

    pub(crate) const fn finding_type(self) -> &'static str {
        match self {
            Self::AccessKeyId => "aliyun_access_key_id",
            Self::AccessKeySecret => "aliyun_access_key_secret",
            Self::SecurityToken => "generic_secret_field",
            Self::BearerToken => "bearer_token",
            Self::ModelStudioApiKey => "api_key",
        }
    }

    pub(crate) const fn severity(self) -> Severity {
        match self {
            Self::AccessKeyId => Severity::Warn,
            _ => Severity::Deny,
        }
    }

    pub(crate) const fn mask(self) -> Option<&'static str> {
        match self {
            Self::AccessKeyId => None,
            Self::AccessKeySecret => Some(SECRET_MASK),
            Self::SecurityToken | Self::BearerToken => Some("[REDACTED_TOKEN]"),
            Self::ModelStudioApiKey => Some("[REDACTED_API_KEY]"),
        }
    }
}

use Kind::{AccessKeyId, AccessKeySecret, BearerToken, ModelStudioApiKey, SecurityToken};

// Scope and official sources: ANOLISA #2146, approved Rust V2 assignment table.
const ALIASES: &[(&str, Kind)] = &[
    ("ALIBABA_CLOUD_ACCESS_KEY_ID", AccessKeyId),
    ("ALIBABA_CLOUD_ACCESS_KEY_SECRET", AccessKeySecret),
    ("ALIBABA_CLOUD_SECURITY_TOKEN", SecurityToken),
    ("ALIBABA_CLOUD_BEARER_TOKEN", BearerToken),
    ("ALIBABACLOUD_ACCESS_KEY_ID", AccessKeyId),
    ("ALIBABACLOUD_ACCESS_KEY_SECRET", AccessKeySecret),
    ("ALIBABACLOUD_SECURITY_TOKEN", SecurityToken),
    ("ALICLOUD_ACCESS_KEY_ID", AccessKeyId),
    ("ALICLOUD_ACCESS_KEY_SECRET", AccessKeySecret),
    ("ALICLOUD_SECURITY_TOKEN", SecurityToken),
    ("ALICLOUD_ACCESS_KEY", AccessKeyId),
    ("ALICLOUD_SECRET_KEY", AccessKeySecret),
    ("ALICLOUD_ACCESS_KEY_STS_TOKEN", SecurityToken),
    ("OSS_ACCESS_KEY_ID", AccessKeyId),
    ("OSS_ACCESS_KEY_SECRET", AccessKeySecret),
    ("OSS_SESSION_TOKEN", SecurityToken),
    ("OSS_SECURITY_TOKEN", SecurityToken),
    ("ALIYUN_ACCESS_KEY_ID", AccessKeyId),
    ("ALIYUN_ACCESS_KEY_SECRET", AccessKeySecret),
    ("ALIYUN_SECURITY_TOKEN", SecurityToken),
    ("DASHSCOPE_API_KEY", ModelStudioApiKey),
];

pub(crate) fn role(name: &str) -> Option<Kind> {
    ALIASES
        .iter()
        .find_map(|&(alias, role)| (alias == name).then_some(role))
}

pub(crate) fn known_audit_pair(finding_type: &str, credential_kind: &str) -> bool {
    [
        AccessKeyId,
        AccessKeySecret,
        SecurityToken,
        BearerToken,
        ModelStudioApiKey,
    ]
    .into_iter()
    .any(|kind| kind.finding_type() == finding_type && kind.name() == credential_kind)
}

pub(crate) fn assignment_pattern() -> Result<Regex, ScanError> {
    let names = ALIASES.iter().map(|(name, _)| *name).collect::<Vec<_>>();
    Regex::new(&format!(r"({})[ \t]*=[ \t]*", names.join("|")))
        .map_err(|_| ScanError::InvalidBuiltin)
}

pub(crate) struct ValueSpan {
    pub(crate) contents: Option<Range<usize>>,
    pub(crate) next: usize,
}

// Stop at a line break on unclosed quotes, so repeated malformed assignments
// never cause repeated searches across the remaining input.
pub(crate) fn assignment_value(
    input: &str,
    start: usize,
    deadline: Option<Instant>,
) -> Result<ValueSpan, ScanError> {
    let tail = &input[start..];
    let quote = tail
        .starts_with(['\'', '"'])
        .then(|| tail.as_bytes()[0] as char);
    let angle = tail.starts_with('<');
    let value_start = start + usize::from(quote.is_some());
    let mut escaped = false;
    for (offset, ch) in input[value_start..].char_indices() {
        let end = value_start + offset;
        if offset % 1024 < 4 {
            check_deadline(deadline)?;
        }
        if let Some(quote) = quote {
            if matches!(ch, '\r' | '\n') {
                return Ok(ValueSpan {
                    contents: None,
                    next: end,
                });
            }
            if ch == quote && !escaped {
                return Ok(ValueSpan {
                    contents: Some(value_start..end),
                    next: end + 1,
                });
            }
            escaped = quote == '"' && ch == '\\' && !escaped;
        } else if angle {
            if ch == '>' {
                let next = end + 1;
                let contents = placeholder(&input[start..next]).then_some(start..next);
                return Ok(ValueSpan { contents, next });
            }
            if ch.is_whitespace() || offset > 96 {
                return Ok(ValueSpan {
                    contents: None,
                    next: end,
                });
            }
        } else if ch.is_whitespace() || matches!(ch, ';' | '|' | '&' | '<' | '>' | '\'' | '"') {
            // AW also scans the compact JSON envelope. Its closing string
            // delimiter must leave the same value span as the decoded text.
            let json_end = ch == '"'
                && input.starts_with(['{', '['])
                && !input[..end].ends_with('\\')
                && input[end + 1..].starts_with([',', '}', ']']);
            let contents = (json_end || !matches!(ch, '\'' | '"')).then_some(value_start..end);
            return Ok(ValueSpan {
                contents,
                next: end,
            });
        }
    }
    Ok(ValueSpan {
        contents: (quote.is_none() && !angle).then_some(value_start..input.len()),
        next: input.len(),
    })
}

pub(crate) fn placeholder(value: &str) -> bool {
    if crate::redact::is_mask(value) {
        return true;
    }
    let value = value.trim();
    if value.is_empty() || variable_reference(value) {
        return true;
    }
    if value.len() > 96 {
        return false;
    }
    let marker = value
        .strip_prefix('<')
        .and_then(|inner| inner.strip_suffix('>'))
        .unwrap_or(value);
    let marker = marker.to_ascii_lowercase().replace(['-', ' '], "_");
    let marker = marker.strip_prefix("your_").unwrap_or(&marker);
    let marker = marker.strip_suffix("_here").unwrap_or(marker);
    matches!(
        marker,
        "example"
            | "dummy"
            | "test"
            | "sample"
            | "placeholder"
            | "changeme"
            | "change_me"
            | "replace_me"
            | "access_key"
            | "access_key_id"
            | "access_key_secret"
            | "security_token"
            | "sts_token"
            | "bearer_token"
            | "api_key"
            | "dashscope_api_key"
            | "secret_key"
            | "token"
            | "secret"
    )
}

fn variable_reference(value: &str) -> bool {
    let Some(name) = value.strip_prefix('$') else {
        return false;
    };
    let name = name
        .strip_prefix('{')
        .and_then(|inner| inner.strip_suffix('}'))
        .unwrap_or(name);
    let mut bytes = name.bytes();
    bytes
        .next()
        .is_some_and(|b| b == b'_' || b.is_ascii_alphabetic())
        && bytes.all(|b| b == b'_' || b.is_ascii_alphanumeric())
}
