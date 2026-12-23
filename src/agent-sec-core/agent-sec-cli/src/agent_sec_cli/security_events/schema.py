"""SecurityEvent pydantic model — the canonical event envelope."""

import os
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from agent_sec_cli.utils.timestamp import normalize_iso_to_utc_iso
from pydantic import BaseModel, Field, field_validator


def extract_verdict(details: dict[str, Any]) -> str | None:
    """Return the event verdict embedded in *details*, if present."""
    direct = details.get("verdict")
    if isinstance(direct, str):
        return direct

    result = details.get("result")
    if isinstance(result, dict):
        nested = result.get("verdict")
        if isinstance(nested, str):
            return nested

    return None


def result_text(value: Any) -> str:
    """Render a ``details`` value the way summary output has always printed it.

    Strings pass through unchanged; ``None`` and booleans use Python's
    ``str()`` spelling so a present-but-null field keeps its own bucket instead
    of falling back to a default.
    """
    if isinstance(value, str):
        return value
    if value is None:
        return "None"
    if isinstance(value, bool):
        return "True" if value else "False"
    return str(value)


def result_counter_key(result: dict[str, Any], key: str, default: str) -> str:
    """Return ``result[key]`` as a hashable, sortable counter key.

    A missing key falls back to *default*; a present key is rendered through
    :func:`result_text` so ``None`` and containers cannot break ``sorted()``.
    """
    if key not in result:
        return default
    return result_text(result[key])


def result_int(value: Any) -> int:
    """Return *value* when it is a real integer, otherwise ``0``.

    Booleans are rejected even though ``bool`` subclasses ``int`` so a ``true``
    flag cannot masquerade as a rule count.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def result_is_zero(result: dict[str, Any], key: str) -> bool:
    """Return whether ``result[key]`` reads as zero for legacy verify events.

    A missing key counts as zero; a present-but-null or non-numeric value does
    not, matching the v2 summary rules.
    """
    if key not in result:
        return True
    value = result[key]
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value == 0
    return False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_uuid() -> str:
    return str(uuid.uuid4())


class SecurityEvent(BaseModel):
    """Single security event to be persisted as a JSONL record.

    Required fields (caller must supply):
        event_type  — e.g. sandbox_prehook, hardening_scan, hardening_fix, …
        category    — action category used for grouping
        details     — backend-specific structured data

    Auto-filled fields:
        result      — succeeded (default) | failed
        trace_id    — injected by middleware (empty string until then)
        timestamp   — ISO-8601
        event_id    — UUID
        pid / uid   — current process identity
        session_id  — optional session correlation
        run_id      — optional agent run/turn correlation
        call_id     — optional LLM call correlation
        tool_call_id — optional tool call correlation
    """

    event_type: str
    category: str
    details: dict[str, Any]
    result: Literal["succeeded", "failed"] = "succeeded"
    trace_id: str = ""
    timestamp: str = Field(default_factory=_now_iso)
    event_id: str = Field(default_factory=_new_uuid)
    pid: int = Field(default_factory=os.getpid)
    uid: int = Field(default_factory=os.getuid)
    session_id: str | None = None
    run_id: str | None = None
    call_id: str | None = None
    tool_call_id: str | None = None

    @field_validator("timestamp")
    @classmethod
    def _normalize_timestamp(cls, value: str) -> str:
        if not value:
            return _now_iso()
        # Keep JSONL and SQLite writers aligned: SecurityEvent timestamps are stored as UTC.
        return normalize_iso_to_utc_iso(value, field_name="timestamp")

    def to_dict(self) -> dict[str, Any]:
        """Return a plain ``dict`` suitable for ``json.dumps``."""
        d = self.model_dump()
        # Return keys in the canonical order expected by callers.
        return {
            "event_id": d["event_id"],
            "event_type": d["event_type"],
            "category": d["category"],
            "result": d["result"],
            "timestamp": d["timestamp"],
            "trace_id": d["trace_id"],
            "pid": d["pid"],
            "uid": d["uid"],
            "session_id": d["session_id"],
            "run_id": d["run_id"],
            "call_id": d["call_id"],
            "tool_call_id": d["tool_call_id"],
            "details": d["details"],
        }
