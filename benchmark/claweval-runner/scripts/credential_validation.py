"""Single-line validation for model credentials in runner scripts.

Callers use an empty result to select defaults or inherit another role's
settings. A malformed field must raise before it can trigger that fallback.
"""

from __future__ import annotations

import unicodedata

_FORBIDDEN_CATEGORIES = {
    "Cc",  # Control
    "Cf",  # Format
    "Cs",  # Surrogate
    "Zl",  # Line separator
    "Zp",  # Paragraph separator
}
_CHARACTER_ERROR = "must not contain whitespace, control, or format characters"


class CredentialError(ValueError):
    """A credential field has an unsupported type or character."""


def _credential_text(field: str, value: object) -> str:
    """Preserve null and blank inputs without coercing YAML scalars to text."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise CredentialError(f"{field} must be a string, got {type(value).__name__}")

    # Only this legacy set may include controls in an otherwise blank field.
    if not value.strip(" \t\r\n"):
        return ""
    return value


def _has_forbidden_characters(text: str) -> bool:
    """Inspect the original text because strip() also removes line breaks."""
    for character in text:
        if unicodedata.category(character) in _FORBIDDEN_CATEGORIES:
            return True
    return False


def clean_credential(field: str, value: object) -> str:
    """Trim outer spaces, preserving the exact spelling of nonblank values.

    Pass the untrimmed value and a trusted field label. Diagnostics identify
    the field without echoing the value.
    """
    text = _credential_text(field, value)
    if not text:
        return ""
    if _has_forbidden_characters(text):
        raise CredentialError(f"{field} {_CHARACTER_ERROR}")

    # With line breaks excluded, only space separators can be padding.
    cleaned = text.strip()
    if any(character.isspace() for character in cleaned):
        raise CredentialError(f"{field} {_CHARACTER_ERROR}")
    return cleaned
