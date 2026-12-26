"""Shared validation for model credential fields in runner scripts."""

from __future__ import annotations

import unicodedata


class CredentialError(ValueError):
    """A credential field contains unsupported characters."""


def clean_credential(field: str, value: object) -> str:
    """Trim edges and reject internal whitespace or control/format characters."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise CredentialError(f"{field} must be a string, got {type(value).__name__}")
    cleaned = value.strip()
    if any(
        ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf", "Cs")
        for ch in cleaned
    ):
        raise CredentialError(
            f"{field} must not contain whitespace, control, or format characters"
        )
    return cleaned
