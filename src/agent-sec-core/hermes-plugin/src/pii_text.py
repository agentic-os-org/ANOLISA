"""Shared PII scan text helpers for Hermes plugin integrations."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def _break_cycles(value: Any, seen: set[int]) -> Any:
    if isinstance(value, dict):
        obj_id = id(value)
        if obj_id in seen:
            return "<circular>"
        seen.add(obj_id)
        try:
            return {str(key): _break_cycles(item, seen) for key, item in value.items()}
        finally:
            seen.remove(obj_id)
    if isinstance(value, (list, tuple)):
        obj_id = id(value)
        if obj_id in seen:
            return "<circular>"
        seen.add(obj_id)
        try:
            return [_break_cycles(item, seen) for item in value]
        finally:
            seen.remove(obj_id)
    return value


def json_dumps(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            default=str,
        )
    except ValueError:
        return json.dumps(
            _break_cycles(value, set()),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            default=str,
        )


def value_to_text(value: Any) -> str:
    """Convert a hook value to the exact text sent to scan-pii."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json_dumps(value)
    except (TypeError, ValueError):
        return str(value)


def text_sha256(text: str) -> str:
    """Return the scan-pii audit hash for *text*."""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def extract_user_text(messages: Any, values: dict[str, Any]) -> str:
    """Extract only the current user input from Hermes hook payloads."""
    if isinstance(values, dict):
        for key in ("user_message", "user_input", "prompt"):
            value = values.get(key)
            extracted = _content_to_text(value)
            if extracted.strip():
                return extracted

    if not isinstance(messages, (list, tuple)):
        return ""

    for message in reversed(messages):
        role = _message_value(message, "role")
        if not isinstance(role, str) or role.strip().lower() != "user":
            continue
        return _content_to_text(_message_value(message, "content"))
    return ""


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return _block_to_text(content)
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for item in content:
            part = _block_to_text(item)
            if part:
                parts.append(part)
        return "\n".join(parts)
    return ""


def _block_to_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    text = _message_value(item, "text")
    if isinstance(text, str):
        return text
    if isinstance(text, dict):
        nested = text.get("value")
        if isinstance(nested, str):
            return nested
    nested_content = _message_value(item, "content")
    if isinstance(nested_content, str):
        return nested_content
    return ""


def _message_value(message: Any, key: str) -> Any:
    if isinstance(message, dict):
        return message.get(key)
    return getattr(message, key, None)
