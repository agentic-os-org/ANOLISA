"""Alibaba Cloud documented credential assignment detection helpers."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum

from agent_sec_cli.pii_checker.models import PiiSeverity

ALIYUN_PROVIDER = "alibaba_cloud"
ALIYUN_SECRET_MASK = "[REDACTED_SECRET]"
ALIYUN_TOKEN_MASK = "[REDACTED_TOKEN]"
ALIYUN_API_KEY_MASK = "[REDACTED_API_KEY]"
_MAX_PLACEHOLDER_LEN = 96


class AliyunCredentialKind(StrEnum):
    """Documented Alibaba Cloud credential kinds matching Rust V2."""

    ACCESS_KEY_ID = "access_key_id"
    ACCESS_KEY_SECRET = "access_key_secret"
    SECURITY_TOKEN = "security_token"
    BEARER_TOKEN = "bearer_token"
    MODEL_STUDIO_API_KEY = "model_studio_api_key"

    @property
    def finding_type(self) -> str:
        """Return the built-in PII finding type for this credential kind."""
        return _KIND_SPECS[self].finding_type

    @property
    def severity(self) -> str:
        """Return the finding severity for this credential kind."""
        return _KIND_SPECS[self].severity

    @property
    def full_mask(self) -> str | None:
        """Return the fixed full-value redaction mask, if any."""
        return _KIND_SPECS[self].full_mask


@dataclass(frozen=True, slots=True)
class _AliyunKindSpec:
    finding_type: str
    severity: str
    full_mask: str | None


@dataclass(frozen=True, slots=True)
class AliyunAssignment:
    """Parsed Alibaba Cloud credential assignment value span."""

    kind: AliyunCredentialKind
    span: tuple[int, int]
    is_placeholder: bool


_KIND_SPECS: dict[AliyunCredentialKind, _AliyunKindSpec] = {
    AliyunCredentialKind.ACCESS_KEY_ID: _AliyunKindSpec(
        finding_type="aliyun_access_key_id",
        severity=PiiSeverity.WARN.value,
        full_mask=None,
    ),
    AliyunCredentialKind.ACCESS_KEY_SECRET: _AliyunKindSpec(
        finding_type="aliyun_access_key_secret",
        severity=PiiSeverity.DENY.value,
        full_mask=ALIYUN_SECRET_MASK,
    ),
    AliyunCredentialKind.SECURITY_TOKEN: _AliyunKindSpec(
        finding_type="generic_secret_field",
        severity=PiiSeverity.DENY.value,
        full_mask=ALIYUN_TOKEN_MASK,
    ),
    AliyunCredentialKind.BEARER_TOKEN: _AliyunKindSpec(
        finding_type="bearer_token",
        severity=PiiSeverity.DENY.value,
        full_mask=ALIYUN_TOKEN_MASK,
    ),
    AliyunCredentialKind.MODEL_STUDIO_API_KEY: _AliyunKindSpec(
        finding_type="api_key",
        severity=PiiSeverity.DENY.value,
        full_mask=ALIYUN_API_KEY_MASK,
    ),
}

# Keep in sync with V2 asc-capability-pii-scan/src/aliyun.rs ALIASES.
ALIYUN_CREDENTIAL_ALIASES: dict[str, AliyunCredentialKind] = {
    "ALIBABA_CLOUD_ACCESS_KEY_ID": AliyunCredentialKind.ACCESS_KEY_ID,
    "ALIBABA_CLOUD_ACCESS_KEY_SECRET": AliyunCredentialKind.ACCESS_KEY_SECRET,
    "ALIBABA_CLOUD_SECURITY_TOKEN": AliyunCredentialKind.SECURITY_TOKEN,
    "ALIBABA_CLOUD_BEARER_TOKEN": AliyunCredentialKind.BEARER_TOKEN,
    "ALIBABACLOUD_ACCESS_KEY_ID": AliyunCredentialKind.ACCESS_KEY_ID,
    "ALIBABACLOUD_ACCESS_KEY_SECRET": AliyunCredentialKind.ACCESS_KEY_SECRET,
    "ALIBABACLOUD_SECURITY_TOKEN": AliyunCredentialKind.SECURITY_TOKEN,
    "ALICLOUD_ACCESS_KEY_ID": AliyunCredentialKind.ACCESS_KEY_ID,
    "ALICLOUD_ACCESS_KEY_SECRET": AliyunCredentialKind.ACCESS_KEY_SECRET,
    "ALICLOUD_SECURITY_TOKEN": AliyunCredentialKind.SECURITY_TOKEN,
    "ALICLOUD_ACCESS_KEY": AliyunCredentialKind.ACCESS_KEY_ID,
    "ALICLOUD_SECRET_KEY": AliyunCredentialKind.ACCESS_KEY_SECRET,
    "ALICLOUD_ACCESS_KEY_STS_TOKEN": AliyunCredentialKind.SECURITY_TOKEN,
    "OSS_ACCESS_KEY_ID": AliyunCredentialKind.ACCESS_KEY_ID,
    "OSS_ACCESS_KEY_SECRET": AliyunCredentialKind.ACCESS_KEY_SECRET,
    "OSS_SESSION_TOKEN": AliyunCredentialKind.SECURITY_TOKEN,
    "OSS_SECURITY_TOKEN": AliyunCredentialKind.SECURITY_TOKEN,
    "ALIYUN_ACCESS_KEY_ID": AliyunCredentialKind.ACCESS_KEY_ID,
    "ALIYUN_ACCESS_KEY_SECRET": AliyunCredentialKind.ACCESS_KEY_SECRET,
    "ALIYUN_SECURITY_TOKEN": AliyunCredentialKind.SECURITY_TOKEN,
    "DASHSCOPE_API_KEY": AliyunCredentialKind.MODEL_STUDIO_API_KEY,
}

_ALIYUN_ASSIGNMENT_RE = re.compile(
    r"(" + "|".join(ALIYUN_CREDENTIAL_ALIASES) + r")[ \t]*=[ \t]*"
)

_ALIYUN_PLACEHOLDER_MARKERS = frozenset(
    {
        "example",
        "dummy",
        "test",
        "sample",
        "placeholder",
        "changeme",
        "change_me",
        "replace_me",
        "access_key",
        "access_key_id",
        "access_key_secret",
        "security_token",
        "sts_token",
        "bearer_token",
        "api_key",
        "dashscope_api_key",
        "secret_key",
        "token",
        "secret",
    }
)


def _is_variable_reference(value: str) -> bool:
    """Return whether *value* is a shell variable reference ($VAR or ${VAR})."""
    if not value.startswith("$"):
        return False
    name = value[1:]
    if name.startswith("{") and name.endswith("}"):
        name = name[1:-1]
    if not name:
        return False
    first = name[0]
    if not (first == "_" or (first.isascii() and first.isalpha())):
        return False
    return all(ch == "_" or (ch.isascii() and ch.isalnum()) for ch in name[1:])


def is_aliyun_placeholder(value: str) -> bool:
    """Return whether an Alibaba Cloud assignment value is a non-secret placeholder."""
    trimmed = value.strip()
    if not trimmed or _is_variable_reference(trimmed):
        return True
    if len(trimmed) > _MAX_PLACEHOLDER_LEN:
        return False
    marker = (
        trimmed[1:-1] if trimmed.startswith("<") and trimmed.endswith(">") else trimmed
    )
    if not marker.isascii():
        return False
    marker = marker.lower().replace("-", "_").replace(" ", "_")
    marker = marker.removeprefix("your_").removesuffix("_here")
    return marker in _ALIYUN_PLACEHOLDER_MARKERS


def _is_aliyun_assignment_start(text: str, start: int) -> bool:
    """Return whether an alias match begins at a valid assignment boundary."""
    if start == 0:
        return True
    prev = text[start - 1]
    return not (prev == "_" or prev.isalnum() or prev in ".-$:")


def _parse_aliyun_assignment_value(
    text: str, start: int
) -> tuple[tuple[int, int] | None, int]:
    """Parse an assignment RHS value starting at *start*.

    Returns ``(span, next_pos)``. Unclosed quotes stop at the first line break
    so malformed assignments never trigger repeated scans over remaining text.
    """
    length = len(text)
    if start >= length:
        return None, length

    first = text[start]
    if first in {"'", '"'}:
        quote = first
        value_start = start + 1
        escaped = False
        for pos in range(value_start, length):
            ch = text[pos]
            if ch in {"\r", "\n"}:
                return None, pos
            if ch == quote and not escaped:
                return (value_start, pos), pos + 1
            escaped = quote == '"' and ch == "\\" and not escaped
        return None, length

    if first == "<":
        for pos in range(start, length):
            ch = text[pos]
            if ch == ">":
                next_pos = pos + 1
                span = (
                    (start, next_pos)
                    if is_aliyun_placeholder(text[start:next_pos])
                    else None
                )
                return span, next_pos
            if ch.isspace() or pos - start > _MAX_PLACEHOLDER_LEN:
                return None, pos
        return None, length

    for pos in range(start, length):
        ch = text[pos]
        if ch.isspace() or ch in ";|&<>'\"":
            span = (start, pos) if ch not in {"'", '"'} else None
            return span, pos
    return (start, length), length


def iter_aliyun_assignments(text: str) -> Iterator[AliyunAssignment]:
    """Yield parsed Alibaba Cloud credential assignments in source order."""
    pos = 0
    while True:
        match = _ALIYUN_ASSIGNMENT_RE.search(text, pos)
        if match is None:
            break
        pos = match.end()
        if not _is_aliyun_assignment_start(text, match.start(1)):
            continue
        span, next_pos = _parse_aliyun_assignment_value(text, match.end())
        pos = next_pos
        if span is None:
            continue
        kind = ALIYUN_CREDENTIAL_ALIASES[match.group(1)]
        yield AliyunAssignment(
            kind=kind,
            span=span,
            is_placeholder=is_aliyun_placeholder(text[span[0] : span[1]]),
        )
