# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""BOM-tolerant header reader for ClawEval trace JSONL files.

``pipeline._grading_source()`` binds a trace's file identity and its declared
``trace_id`` from the first record before the grading subprocess runs. Windows
PowerShell 5 ``Set-Content -Encoding UTF8`` and several editors prepend a UTF-8
BOM, which a plain ``encoding="utf-8"`` read would leak into the first JSON
line and lose the trace identity. ``_read_grading_scores()`` decodes the same
trace inline because tests AST-extract that function on its own, and it applies
the same per-line BOM stripping.
"""

from __future__ import annotations

import json
import unicodedata
from typing import Any, BinaryIO

_UTF8_BOM = b"\xef\xbb\xbf"


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject repeated fields instead of silently keeping the last value."""
    fields: dict[str, Any] = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"duplicate JSON field: {key!r}")
        fields[key] = value
    return fields


def _valid_trace_id(value: object) -> str | None:
    """Return a usable trace identity or None when it cannot match a trace."""
    if not isinstance(value, str) or not value.strip():
        return None
    if any(unicodedata.category(char) == "Cc" for char in value):
        return None
    return value


def parse_trace_event(raw_line: bytes) -> dict[str, Any] | None:
    """Return the JSON object on one trace line, dropping a leading UTF-8 BOM.

    Repeated fields are rejected because a trace line is also parsed by
    ``_read_grading_scores`` with duplicate-key detection; accepting the last
    value here could bind a different trace identity than the grader reads.
    """
    if raw_line.startswith(_UTF8_BOM):
        raw_line = raw_line[len(_UTF8_BOM):]
    try:
        event = json.loads(
            raw_line.decode("utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_fields,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


def read_trace_header(handle: BinaryIO) -> tuple[str | None, bool]:
    """Read the first record and report its ``trace_id`` when it is a trace start.

    Returns ``(trace_id, is_trace_start)``; the pair is ``(None, False)`` for an
    empty file, a malformed header, a trace start without a usable string
    ``trace_id``, or a first record that is not ``trace_start``.
    """
    for raw_line in handle:
        if not raw_line.strip():
            continue
        event = parse_trace_event(raw_line)
        if event is None or event.get("type") != "trace_start":
            return None, False
        trace_id = _valid_trace_id(event.get("trace_id"))
        if trace_id is None:
            return None, False
        return trace_id, True
    return None, False
