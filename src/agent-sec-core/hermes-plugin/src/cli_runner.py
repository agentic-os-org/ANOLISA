"""Subprocess wrapper for calling agent-sec-cli — fail-open, never raises."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any

from .pii_text import (  # noqa: TID252 - standalone plugin package
    _break_cycles,
)
from .pii_text import (  # noqa: TID252 - standalone plugin package
    json_dumps as _json_dumps,
)

_OBSERVABILITY_SENSITIVE_KEYS = {
    "prompt",
    "user_input",
    "system_prompt",
    "messages",
    "response",
    "parameters",
    "result",
    "error",
    "tool_calls",
}
_DROP = object()


@dataclass
class CliResult:
    """Result of an agent-sec-cli subprocess invocation."""

    stdout: str
    stderr: str
    exit_code: int


def call_agent_sec_cli(
    args: list[str],
    timeout: float = 10.0,
    stdin: str | None = None,
    trace_context: dict[str, str] | None = None,
) -> CliResult:
    """Call agent-sec-cli as a subprocess.

    - Never raises exceptions (fail-open principle)
    - On timeout → CliResult("", "timed out", 124)
    - On other errors → CliResult("", str(e), 1)
    """
    try:
        final_args = _with_trace_context(args, trace_context)
        proc = subprocess.run(
            ["agent-sec-cli", *final_args],
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return CliResult(
            stdout=proc.stdout,
            stderr=proc.stderr,
            exit_code=proc.returncode,
        )
    except subprocess.TimeoutExpired:
        return CliResult(stdout="", stderr="timed out", exit_code=124)
    except Exception as e:
        return CliResult(stdout="", stderr=str(e), exit_code=1)


_TRACE_FIELD_SPECS = (
    ("trace_id", ("trace_id", "traceId")),
    ("session_id", ("session_id", "sessionId")),
    ("run_id", ("run_id", "runId")),
    ("call_id", ("call_id", "callId")),
    ("tool_call_id", ("tool_call_id", "toolCallId", "tool_use_id", "toolUseId")),
)


def trace_context(data: dict[str, Any]) -> dict[str, str]:
    """Build agent-sec-cli trace context from Hermes hook kwargs."""
    context: dict[str, str] = {"agent_name": "hermes"}
    if not isinstance(data, dict):
        return context
    for output_key, input_keys in _TRACE_FIELD_SPECS:
        for input_key in input_keys:
            value = data.get(input_key)
            if isinstance(value, str) and value.strip():
                context[output_key] = value.strip()
                break
    return context


def _redact_text_for_observability(text: str, timeout: float) -> str | None:
    result = call_agent_sec_cli(
        [
            "scan-pii",
            "--stdin",
            "--format",
            "json",
            "--redact-output",
            "--source",
            "observability",
        ],
        timeout=timeout,
        stdin=text,
    )
    if result.exit_code != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    redacted_text = data.get("redacted_text")
    return redacted_text if isinstance(redacted_text, str) else None


def _redact_sensitive_value(
    value: Any,
    timeout: float,
    cache: dict[str, Any] | None = None,
) -> Any:
    if value is None:
        return None

    try:
        serialized = value if isinstance(value, str) else _json_dumps(value)
    except (TypeError, ValueError):
        return _DROP
    cache_key = f"{type(value).__name__}:{serialized}"
    if cache is not None and cache_key in cache:
        return cache[cache_key]

    redacted = _redact_text_for_observability(serialized, timeout)
    if redacted is None:
        safe_value: Any = _DROP
    elif isinstance(value, str):
        safe_value = redacted
    else:
        try:
            safe_value = json.loads(redacted)
        except (json.JSONDecodeError, ValueError):
            safe_value = redacted

    if cache is not None:
        cache[cache_key] = safe_value
    return safe_value


def _redact_observability_value(
    value: Any,
    timeout: float,
    cache: dict[str, Any] | None = None,
    seen: set[int] | None = None,
) -> Any:
    if seen is None:
        seen = set()
    if isinstance(value, dict):
        obj_id = id(value)
        if obj_id in seen:
            return "<circular>"
        seen.add(obj_id)
        try:
            redacted: dict[str, Any] = {}
            for key, item in value.items():
                if key in _OBSERVABILITY_SENSITIVE_KEYS:
                    safe_item = _redact_sensitive_value(item, timeout, cache)
                else:
                    safe_item = _redact_observability_value(item, timeout, cache, seen)
                if safe_item is not _DROP:
                    redacted[key] = safe_item
            return redacted
        finally:
            seen.remove(obj_id)
    if isinstance(value, (list, tuple)):
        obj_id = id(value)
        if obj_id in seen:
            return "<circular>"
        seen.add(obj_id)
        try:
            return [
                item
                for item in (
                    _redact_observability_value(item, timeout, cache, seen)
                    for item in value
                )
                if item is not _DROP
            ]
        finally:
            seen.remove(obj_id)
    return value


def _redact_observability_record(
    record: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    safe_record = dict(record)
    metrics = safe_record.get("metrics")
    if isinstance(metrics, dict):
        cache: dict[str, Any] = {}
        safe_record["metrics"] = _redact_observability_value(
            metrics, timeout, cache, set()
        )
    return safe_record


def _json_default(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _serialize_observability_record(record: dict[str, Any]) -> str:
    try:
        return json.dumps(
            record,
            ensure_ascii=False,
            separators=(",", ":"),
            default=_json_default,
        )
    except ValueError:
        return json.dumps(
            _break_cycles(record, set()),
            ensure_ascii=False,
            separators=(",", ":"),
            default=_json_default,
        )


def _with_trace_context(
    args: list[str],
    context: dict[str, str] | None,
) -> list[str]:
    if not context:
        return args
    return [
        "--trace-context",
        json.dumps(context, ensure_ascii=False, separators=(",", ":")),
        *args,
    ]


def record_hermes_observability(
    record: dict[str, Any],
    timeout: float = 5.0,
) -> CliResult:
    """Emit one Hermes observability record via agent-sec-cli stdin."""
    safe_record = _redact_observability_record(record, timeout)
    return call_agent_sec_cli(
        ["observability", "record", "--format", "json", "--stdin"],
        timeout=timeout,
        stdin=_serialize_observability_record(safe_record),
    )
