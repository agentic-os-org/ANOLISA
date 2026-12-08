"""Conservative secret redaction for judge-bound and persisted artifacts."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from typing import Any

from agent_sec_cli.skill_score.contracts import ContractError

REDACTION_VERSION = "hybrid-redaction/v5"
_REDACTED = "[REDACTED]"
_MAX_ENCODED_DEPTH = 4
_MAX_ENCODED_BYTES = 1024 * 1024


def _compile(pattern: str, flags: int = 0) -> re.Pattern[str]:
    return re.compile(pattern, flags)


_ASSIGNMENT_PREFIX = (
    r"(?P<assignment>(?<![A-Za-z0-9_])[\"']?(?:agent_sec_model_api_key|anthropic_api_key|anthropic_auth_token|"
    r"openai_api_key|api[_-]?(?:key|token)|"
    r"access[_-]?token|refresh[_-]?token|session[_-]?token|client[_-]?secret|"
    r"authorization|proxy[_-]?authorization|cookie|set[_-]?cookie|token|secret|"
    r"password|passwd)[\"']?(?![A-Za-z0-9_])"
    r"[^\S\r\n\x1c-\x1e\x85\u2028\u2029]*+[:=]"
    r"[^\S\r\n\x1c-\x1e\x85\u2028\u2029]*+)"
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        _compile(
            r"-----BEGIN(?: [A-Z0-9]+)? PRIVATE KEY-----.*?"
            r"-----END(?: [A-Z0-9]+)? PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    (
        "credential_assignment",
        _compile(
            # Mask the whole quoted literal before matching any header text it contains.
            # Disjoint escape and literal branches consume the value without backtracking,
            # and an optional trailing backslash before EOL/EOF lets unclosed or
            # multi-line quoted literals fail closed in linear time.
            _ASSIGNMENT_PREFIX
            + r'(?:"(?P<dq_value>(?:[^"\\\r\n]|\\[^\r\n])*+(?:\\(?=\r|\n|$))?+)(?P<dq_close>"|(?=\r|\n|$))'
            + r"|'(?P<sq_value>(?:[^'\\\r\n]|\\[^\r\n])*+(?:\\(?=\r|\n|$))?+)(?P<sq_close>'|(?=\r|\n|$)))",
            re.IGNORECASE,
        ),
    ),
    (
        "authorization_header",
        _compile(
            r"\b(?:proxy-)?authorization[^\S\r\n]*:[^\S\r\n]*[^\r\n]+",
            re.IGNORECASE,
        ),
    ),
    (
        "cookie_header",
        _compile(
            r"\b(?:set-cookie|cookie)[^\S\r\n]*:[^\S\r\n]*[^\r\n]+",
            re.IGNORECASE,
        ),
    ),
    (
        "bearer_token",
        _compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    ),
    ("anthropic_api_key", _compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}\b")),
    ("openai_api_key", _compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}\b")),
    ("github_token", _compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", _compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    (
        "jwt",
        _compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    ),
    (
        "credential_assignment",
        _compile(_ASSIGNMENT_PREFIX + r"(?P<value>[^\s,;\"'}]{4,})", re.IGNORECASE),
    ),
    (
        "url_credentials",
        _compile(r"\bhttps?://[^\s/:@]+:[^\s/@]+@", re.IGNORECASE),
    ),
)

_SENSITIVE_KEY_NAMES = frozenset(
    {
        "authorization",
        "proxyauthorization",
        "cookie",
        "setcookie",
        "apikey",
        "apitoken",
        "agentsecmodelapikey",
        "anthropicapikey",
        "anthropicauthtoken",
        "openaiapikey",
        "token",
        "accesstoken",
        "refreshtoken",
        "sessiontoken",
        "password",
        "passwd",
        "secret",
        "clientsecret",
        "credential",
        "credentials",
    }
)
_SECRET_ENV_NAMES = (
    "AGENT_SEC_MODEL_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
)


def _canonical_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _quoted_assignment_parts(
    match: re.Match[str],
) -> tuple[str, str, bool] | None:
    groups = match.groupdict()
    if groups.get("dq_value") is not None:
        return '"', groups["dq_value"], bool(groups["dq_close"])
    if groups.get("sq_value") is not None:
        return "'", groups["sq_value"], bool(groups["sq_close"])
    return None


def _literal_assignment(match: re.Match[str]) -> bool:
    """A credential variable name is not evidence that its source expression is a secret."""
    quoted = _quoted_assignment_parts(match)
    if quoted is not None:
        _, quoted_value, is_closed = quoted
        if quoted_value.upper() == _REDACTED:
            return False
        # Fail closed on non-empty unterminated or multi-line quoted values.
        return len(quoted_value) >= 4 if is_closed else len(quoted_value) >= 1
    value = match["value"]
    if any(character in value for character in "()[]"):
        return False
    if "." in value and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", value):
        return False
    # Bare values also occur in dotenv files and runtime logs; do not assume they are variables.
    return True


def _redact_assignment(match: re.Match[str]) -> str:
    if not _literal_assignment(match):
        return match[0]
    # Persisted task fixtures must remain parseable after removing the secret value.
    quoted = _quoted_assignment_parts(match)
    quote = quoted[0] if quoted is not None else '"'
    return f"{match['assignment']}{quote}{_REDACTED}{quote}"


def find_secret_markers(text: str) -> list[str]:
    """Return secret-shape labels without returning the matched secret text."""

    if not isinstance(text, str):
        raise ContractError("secret scan input must be text")
    markers = [
        name
        for name, pattern in _SECRET_PATTERNS
        if any(
            name != "credential_assignment" or _literal_assignment(match)
            for match in pattern.finditer(text)
        )
    ]
    for variable in _SECRET_ENV_NAMES:
        value = os.environ.get(variable)
        if value and len(value) >= 4 and value in text:
            markers.append(f"environment:{variable.lower()}")
    return list(dict.fromkeys(markers))


def redact_text(text: str) -> str:
    """Replace common secret shapes without preserving secret fragments."""

    if not isinstance(text, str):
        raise ContractError("redaction input must be text")
    redacted = text
    secrets = {
        value
        for variable in _SECRET_ENV_NAMES
        if len(value := os.environ.get(variable, "")) >= 4
    }
    for value in sorted(secrets, key=lambda item: (-len(item), item)):
        redacted = redacted.replace(value, _REDACTED)
    for name, pattern in _SECRET_PATTERNS:
        if name == "credential_assignment":
            redacted = pattern.sub(_redact_assignment, redacted)
        else:
            redacted = pattern.sub(_REDACTED, redacted)
    return redacted


def redact_value(value: Any) -> Any:
    """Return a redacted copy of JSON-like data and reject unsupported values."""

    return _redact_value(value, 0)


def _redact_string(value: str, encoded_depth: int) -> str:
    if value.lstrip().startswith(("{", "[", '"')):
        if len(value.encode("utf-8")) > _MAX_ENCODED_BYTES:
            return "[OMITTED: serialized JSON redaction size limit]"
        try:
            decoded = json.loads(value)
        except (ValueError, RecursionError):
            pass
        else:
            if encoded_depth >= _MAX_ENCODED_DEPTH:
                return "[OMITTED: serialized JSON redaction depth limit]"
            # Tool metadata can contain JSON encoded inside another JSON string.
            # Sanitize the decoded fields, never regex-rewrite serialized JSON.
            return json.dumps(
                _redact_value(decoded, encoded_depth + 1), ensure_ascii=False
            )
    return redact_text(value)


def _redact_value(value: Any, encoded_depth: int) -> Any:

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _redact_string(value, encoded_depth)
    if isinstance(value, list):
        return [_redact_value(item, encoded_depth) for item in value]
    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        next_suffix: dict[str, int] = {}
        # Evidence objects are typically dicts (O(1) lookup); materialize a set for other Mappings.
        original_keys = value if isinstance(value, dict) else set(value)
        for key, item in value.items():
            if not isinstance(key, str):
                raise ContractError("redaction only accepts string object keys")
            is_sensitive = _canonical_key(key) in _SENSITIVE_KEY_NAMES
            safe_key = redact_text(key)
            if safe_key != key and (safe_key in original_keys or safe_key in output):
                # Reserve original keys so later unchanged entries keep their names.
                base = safe_key
                index = next_suffix.get(base, 2)
                safe_key = f"{base}#{index}"
                while safe_key in original_keys or safe_key in output:
                    index += 1
                    safe_key = f"{base}#{index}"
                next_suffix[base] = index + 1
            output[safe_key] = (
                _REDACTED if is_sensitive else _redact_value(item, encoded_depth)
            )
        return output
    raise ContractError("redaction only accepts JSON-like values")


def assert_redacted(value: Any) -> None:
    """Reject JSON-like data that still contains a recognizable secret shape."""

    try:
        serialized = (
            value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        )
    except (TypeError, ValueError) as exc:
        raise ContractError("redaction validation requires JSON-like data") from exc
    markers = find_secret_markers(serialized)
    if markers:
        labels = ", ".join(markers)
        raise ContractError(f"secret material remains after redaction: {labels}")
