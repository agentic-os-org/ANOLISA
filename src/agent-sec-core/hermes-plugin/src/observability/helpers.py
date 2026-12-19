from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any


def compact_record(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if value is not None}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def non_empty_string(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if value is None or isinstance(
        value,
        (bool, bytes, bytearray, memoryview, dict, list, tuple, set, frozenset),
    ):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    text = str(value).strip()
    if text:
        return text
    return None
