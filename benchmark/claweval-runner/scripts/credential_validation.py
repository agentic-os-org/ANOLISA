"""Shared validation for model credential fields in runner scripts."""

from __future__ import annotations

import unicodedata


class CredentialError(ValueError):
    """A credential field contains unsupported characters."""


def clean_credential(field: str, value: object) -> str:
    """Trim outer spaces and reject control, format, surrogate, or inner whitespace characters."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise CredentialError(f"{field} must be a string, got {type(value).__name__}")
    if not value.strip(" \t\r\n"):
        return ""
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs") for ch in value):
        raise CredentialError(
            f"{field} must not contain whitespace, control, or format characters"
        )
    cleaned = value.strip()
    if any(ch.isspace() for ch in cleaned):
        raise CredentialError(
            f"{field} must not contain whitespace, control, or format characters"
        )
    return cleaned
