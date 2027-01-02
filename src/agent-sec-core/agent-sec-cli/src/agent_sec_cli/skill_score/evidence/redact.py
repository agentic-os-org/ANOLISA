"""Conservative secret redaction for judge-bound and persisted artifacts."""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from typing import Any

from agent_sec_cli.skill_score.contracts import ContractError

REDACTION_VERSION = "hybrid-redaction/v5"
_REDACTED = "[REDACTED]"
_MAX_ENCODED_DEPTH = 4
_MAX_ENCODED_BYTES = 1024 * 1024
_MAX_DEPTH = 128


def _compile(pattern: str, flags: int = 0) -> re.Pattern[str]:
    return re.compile(pattern, flags)


# Start only at a word segment, including camelCase and acronym boundaries.
# Keep the boundary case-sensitive even though the credential words are not.
_SENSITIVE_NAME = (
    r"(?:(?<![A-Za-z0-9])|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z]))"
    r"(?i:(?:api|secret|access|private|signing|encryption)[_. -]*key|"
    r"(?:api|access|refresh|session|auth|id)[_. -]*token|"
    r"(?:client|signing|webhook)[_. -]*secret|auth[_. -]*header|"
    r"(?:agentsecmodel|anthropic|openai)apikey|anthropicauthtoken|"
    r"(?:proxy[_. -]*)?authorization|(?:set[_. -]*)?cookie|"
    r"token|secret|password|passwd|passphrase|credentials?|bearer)"
)
_SENSITIVE_KEY = _compile(_SENSITIVE_NAME + r"\Z")
_ASSIGNMENT_PREFIX = (
    r"(?P<assignment>" + _SENSITIVE_NAME + r"""["']?"""
    r"[^\S\r\n\x1c-\x1e\x85\u2028\u2029]*+[:=]"
    r"[^\S\r\n\x1c-\x1e\x85\u2028\u2029]*+)"
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        _compile(
            # A truncated log consumes the rest once, without retrying every BEGIN.
            r"-----BEGIN (?P<kind>PGP PRIVATE KEY BLOCK|[A-Z0-9 ]*PRIVATE KEY)-----"
            r".*?(?:-----END (?P=kind)-----|\Z)",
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
        _compile(_ASSIGNMENT_PREFIX + r"(?P<value>[^\s,;\"'}]{4,})"),
    ),
    (
        "url_credentials",
        _compile(
            # After a glued prefix, try only the final scheme segment. Retrying
            # a full dotted scheme at every separator would be quadratic.
            r"(?:(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*+|(?<=[+.-])[a-z][a-z0-9]*+)"
            # A path, query or fragment after an IPv6 host or numeric port
            # may contain an email. An empty username cannot be a hostname.
            r"://(?!\[[^\s/@\]]++\](?::[0-9]++)?+[/?#])"
            r"(?:[^\s/:@]++:(?![0-9]++[/?#])|:)"
            # Allow raw /, ? and # in passwords but stop at the next ://
            # so adjacent URLs without credentials are scanned only once.
            r"(?!//)(?:[^\s:@]++|:(?!//))++@",
            re.IGNORECASE,
        ),
    ),
)

_SECRET_ENV_NAMES = (
    "AGENT_SEC_MODEL_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
)


def _is_sensitive_key(key: str) -> bool:
    # Preserve exact matches for fields with punctuation inside the name.
    canonical = re.sub(r"[^a-z0-9]", "", key.lower())
    return bool(
        _SENSITIVE_KEY.search(key.strip()) or _SENSITIVE_KEY.fullmatch(canonical)
    )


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

    return _process(value, check=False)


def assert_redacted(value: Any) -> None:
    """Check actual fields and decoded strings, including short or non-text secrets."""

    _process(value, check=True)


def _process(value: Any, *, check: bool) -> Any:
    try:
        return _redact_value(value, 0, 0, check)
    except RecursionError:
        # The JSON decoder may reach its own limit before the tree walk starts.
        raise ContractError("evidence exceeds redaction depth limit") from None


def _process_text(text: str, check: bool) -> str:
    if not check:
        return redact_text(text)
    markers = find_secret_markers(text)
    if markers:
        labels = ", ".join(markers)
        raise ContractError(f"secret material remains after redaction: {labels}")
    return text


class _NonFiniteNumber(ContractError):
    """A number in a serialized envelope has no finite JSON representation."""


def _finite_number(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise _NonFiniteNumber("non-finite number in serialized evidence")
    return number


def _redact_string(value: str, encoded_depth: int, depth: int, check: bool) -> str:
    raw = value.lstrip().removeprefix("\ufeff").lstrip()
    if raw.startswith(("{", "[", '"')):
        if len(value.encode("utf-8")) > _MAX_ENCODED_BYTES:
            if check:
                raise ContractError("serialized JSON redaction size limit")
            return "[OMITTED: serialized JSON redaction size limit]"
        try:
            decoded = json.loads(
                raw, parse_constant=_finite_number, parse_float=_finite_number
            )
        except _NonFiniteNumber:
            if check:
                raise
            # Do not fall back to matching escaped or short literals in malformed JSON.
            return json.dumps(_REDACTED, allow_nan=False)
        except ValueError:
            pass
        else:
            if encoded_depth >= _MAX_ENCODED_DEPTH:
                if check:
                    raise ContractError("serialized JSON redaction depth limit")
                return "[OMITTED: serialized JSON redaction depth limit]"
            # Tool metadata can contain JSON encoded inside another JSON string.
            # Sanitize the decoded fields, never regex-rewrite serialized JSON.
            cleaned = _redact_value(decoded, encoded_depth + 1, depth + 1, check)
            return (
                value
                if check
                else json.dumps(cleaned, ensure_ascii=False, allow_nan=False)
            )
    return _process_text(value, check)


def _redact_value(value: Any, encoded_depth: int, depth: int, check: bool) -> Any:
    if depth > _MAX_DEPTH:
        raise ContractError("evidence exceeds redaction depth limit")
    if isinstance(value, float) and not math.isfinite(value):
        raise ContractError("non-finite number in evidence")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _redact_string(value, encoded_depth, depth, check)
    if isinstance(value, list):
        return [_redact_value(item, encoded_depth, depth + 1, check) for item in value]
    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        next_suffix: dict[str, int] = {}
        # Evidence objects are typically dicts (O(1) lookup); materialize a set for other Mappings.
        original_keys = value if isinstance(value, dict) else set(value)
        for key, item in value.items():
            if not isinstance(key, str):
                raise ContractError("redaction only accepts string object keys")
            is_sensitive = _is_sensitive_key(key)
            if check and is_sensitive and item != _REDACTED:
                raise ContractError(
                    "secret material remains after redaction: credential_assignment"
                )
            safe_key = _process_text(key, check)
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
                _REDACTED
                if is_sensitive
                else _redact_value(item, encoded_depth, depth + 1, check)
            )
        return output
    raise ContractError("redaction only accepts JSON-like values")
