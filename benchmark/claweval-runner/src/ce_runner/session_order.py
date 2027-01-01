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

"""Shared OpenClaw session timestamps and dialogue ordering."""

import json
import re
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, TypeVar


def normalize_timestamp(ts: str) -> str:
    """Normalize timestamp format: convert 'Z' suffix to '+00:00'."""
    if ts and ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    return ts


def _session_timestamp(event: dict) -> str:
    ts = event.get("timestamp")
    if not ts and isinstance(event.get("message"), dict):
        ts = event["message"].get("timestamp")
        # Pi messages record Unix milliseconds. Keep the ISO envelope
        # authoritative and avoid a host-local or float seconds conversion.
        if type(ts) in (int, float):
            try:
                return (_EPOCH + timedelta(milliseconds=ts)).isoformat()
            except (OverflowError, ValueError):
                return ""
    return ts if isinstance(ts, str) else ""


_ISO_TIME_AND_TZ_RE = re.compile(
    r"^\d{4}(?:-\d{2}-\d{2}|\d{4}|-?W\d{2}(?:-?\d)?)[^\d]([^Zz+-]+)"
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ZERO_FRACTION = Decimal(0)
_MIN_UTC = datetime.min.replace(tzinfo=UTC)


def _event_time(ts: str) -> tuple[datetime, Decimal] | None:
    """Return a full-precision UTC ordering key for an ISO timestamp.

    Offset-free timestamps are interpreted as UTC, independent of the host.
    Retains arbitrary fractional-second digits beyond datetime's microsecond
    truncation so sub-microsecond instants never collapse into ties.
    """
    if not ts:
        return None
    normalized = normalize_timestamp(ts)
    try:
        instant = datetime.fromisoformat(normalized)
    except ValueError:
        return None

    frac = _ZERO_FRACTION
    match = _ISO_TIME_AND_TZ_RE.match(normalized)
    if match is not None:
        time_part = match.group(1)
        sep_idx = time_part.find(".")
        if sep_idx == -1:
            sep_idx = time_part.find(",")
        if sep_idx != -1:
            frac = Decimal("0." + time_part[sep_idx + 1 :])
    elif instant.microsecond:
        frac = Decimal(instant.microsecond) / Decimal(1_000_000)

    try:
        if instant.tzinfo is not None:
            offset = instant.utcoffset() or timedelta(0)
            whole_offset = timedelta(days=offset.days, seconds=offset.seconds)
            utc_whole = instant.replace(microsecond=0, tzinfo=UTC) - whole_offset
            if offset.microseconds:
                frac -= Decimal(offset.microseconds) / Decimal(1_000_000)
                if frac < 0:
                    utc_whole -= timedelta(seconds=1)
                    frac += Decimal(1)
        else:
            utc_whole = instant.replace(microsecond=0, tzinfo=UTC)
    except OverflowError:
        return None
    return utc_whole, frac


def _event_sort_key(event: dict) -> tuple[int, datetime, Decimal]:
    """Order timed events by full-precision UTC instant, untimed events last."""
    instant = _event_time(event["timestamp"])
    if instant is None:
        return (1, _MIN_UTC, _ZERO_FRACTION)
    return (0, instant[0], instant[1])


T = TypeVar("T")


class InvalidHistory(ValueError):
    """The conversation cannot be recovered from a partial read."""


class InvalidBranch(InvalidHistory):
    """A linked transcript cannot establish its active history."""


class SessionBoundary:
    """Check the original event order before branch selection can hide a join."""

    def __init__(self) -> None:
        self.headers = 0
        self.seen_message = False

    def observe(self, event: dict) -> str | None:
        kind = event.get("type", "message")
        if kind == "session":
            self.headers += 1
            if self.headers == 2:
                return "second session header"
            if self.headers == 1 and self.seen_message:
                return "message before session header"
        elif kind == "message" and isinstance(event.get("message"), dict):
            self.seen_message = True
        return None


def active_entries(
    records: Iterable[dict], project: Callable[[dict], T]
) -> Iterator[T]:
    """Follow OpenClaw's last entry back to the root before ordering by time.

    A transcript rewrite appends a replacement suffix with new entry IDs.
    Keep only the fields each reader needs. Flat logs still stream directly.
    """
    linked = None
    entries: dict[str, tuple[str | None, T]] = {}
    leaf = None
    for event in records:
        if event.get("type") == "session":
            yield project(event)
            continue
        if linked is None:
            linked = "parentId" in event
        if linked != ("parentId" in event):
            raise InvalidBranch("Mixed linked and unlinked session entries")
        if not linked:
            yield project(event)
            continue

        key, parent = event.get("id"), event["parentId"]
        if not isinstance(key, str) or not key or key in entries:
            raise InvalidBranch("Missing or duplicate session entry ID")
        # OpenClaw appends parents before children. This also rules out cycles.
        if parent is not None and (
            not isinstance(parent, str) or parent not in entries
        ):
            raise InvalidBranch("Invalid session parent ID")
        entries[key] = parent, project(event)
        leaf = key

    branch = []
    while leaf is not None:
        leaf, value = entries[leaf]
        branch.append(value)
    yield from reversed(branch)


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


def decode_event(line: str, line_number: int) -> Any:
    """Reject repeated fields before a session or trace loses evidence."""

    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            # Even the key could contain private tool or message data.
            raise InvalidHistory(f"Duplicate JSON field at line {line_number}")
        return fields

    return json.loads(
        line, object_pairs_hook=unique_fields, parse_constant=_reject_constant
    )


def decode_session_event(line: str, line_number: int) -> Any:
    """Older sessions omit the message tag. Explicit event types take precedence."""
    try:
        event = decode_event(line, line_number)
    except InvalidHistory:
        raise  # Keep the duplicate-field diagnostic.
    except (ValueError, RecursionError):
        # Plain diagnostics may be interleaved with events. A damaged
        # object can hide a new prompt or change the active branch.
        if line.lstrip().startswith("{"):
            raise InvalidHistory(f"Invalid session JSON object at line {line_number}") from None
        raise
    if isinstance(event, dict) and isinstance(event.get("message"), dict):
        event.setdefault("type", "message")
    return event


def _dialogue_records(path: str) -> Iterator[dict]:
    boundary = SessionBoundary()
    with open(path, encoding="utf-8-sig") as stream:
        for number, line in enumerate(stream, start=1):
            try:
                event = decode_session_event(line, number)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if problem := boundary.observe(event):
                raise InvalidHistory(f"{problem.capitalize()} at line {number}")
            yield event


def _dialogue_fields(msg: dict) -> dict:
    """Keep text and tool-call markers without the associated media or arguments."""
    content = msg.get("content")
    if isinstance(content, list):
        blocks = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                blocks.append({"type": "text", "text": block["text"]})
            elif block.get("type") == "toolCall":
                blocks.append({"type": "toolCall"})
        content = blocks
    return {
        "role": msg["role"],
        "stopReason": msg.get("stopReason"),
        "timestamp": msg.get("timestamp"),
        "content": content if isinstance(content, (str, list)) else None,
    }


def dialogue_messages(
    path: str, *, compact: bool = False
) -> Iterator[tuple[tuple[datetime, Decimal] | None, dict]]:
    """Yield full dialogue messages unless only text and turn state are needed."""

    def dialogue(event: dict) -> dict | None:
        msg = event.get("message")
        if (
            event.get("type") == "message"
            and isinstance(msg, dict)
            and msg.get("role") in ("user", "assistant")
        ):
            # Flat logs stream. Linked logs hold each projection until the
            # final parent chain is known, including abandoned branches.
            if compact and "parentId" in event:
                return {"timestamp": event.get("timestamp"), "message": _dialogue_fields(msg)}
            return event
        return None

    for event in active_entries(_dialogue_records(path), dialogue):
        if event is not None:
            yield _event_time(_session_timestamp(event)), event["message"]


# A length stop can leave visible text even though the reply is incomplete.
INTERRUPTED_STOP_REASONS = ("aborted", "error", "length")
# A tool request is expected mid-turn, but cannot be the final reply.
FAILED_STOP_REASONS = (*INTERRUPTED_STOP_REASONS, "toolUse")


class FailedTurn(ValueError):
    """The current assistant turn ended before a reply was completed."""


def failed_stop_reason(msg: dict) -> str | None:
    reason = msg.get("stopReason")
    if msg.get("role") == "assistant" and reason in FAILED_STOP_REASONS:
        return reason
    return None


def message_text(msg: dict) -> str | None:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"] for block in content
            if isinstance(block, dict) and block.get("type") == "text"
            and isinstance(block.get("text"), str) and block["text"]
        ) or None
    return None


def latest_value(
    path: str,
    select: Callable[[dict], T | None],
    default: T,
    on_error: Callable[[Exception], None] | None = None,
    *,
    compact: bool = False,
) -> T:
    """Track both orders in one pass in case a late row lacks a timestamp.

    None skips a message. An empty reply and a false tool flag are updates.
    Use compact only for selectors that need text, stop reasons and tool presence.
    """
    last = latest = default
    latest_time = None
    timed = True
    try:
        for instant, msg in dialogue_messages(path, compact=compact):
            if instant is None:
                timed = False
            value = select(msg)
            if value is None:
                continue
            last = value
            if instant is not None and (latest_time is None or instant >= latest_time):
                latest_time, latest = instant, value
    except (OSError, ValueError) as exc:
        if on_error is not None:
            on_error(exc)
        return default if isinstance(exc, InvalidHistory) else last
    return latest if timed else last
