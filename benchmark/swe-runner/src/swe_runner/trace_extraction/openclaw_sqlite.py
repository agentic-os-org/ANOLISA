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

"""Token accounting read from OpenClaw's own SQLite transcript store.

OpenClaw 2026.8.2 writes no session JSONL, so the JSONL reader in
:mod:`swe_runner.trace_extraction.openclaw_jsonl` cannot see these runs at all.
This module reads the same numbers the agent itself recorded, from two
independent places in one store, and reports whether they agree -- a schema
change that moved or renamed a field then shows up as a disagreement instead of
as a plausible wrong total.

The headline metric is ``prompt_tokens`` (``input + cacheRead``), and it is
meaningless without ``requests`` alongside it: a context-compression arm lowers
the tokens per request while often needing more requests, so a per-request
saving and a higher end-to-end total are not contradictory. Any report that
quotes one number without the other invites the wrong conclusion.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote_from_bytes

from swe_runner.agents.openclaw.profile import active_profile_dirs
from swe_runner.common.path_validation import has_control_chars, resolve_directory_path, resolve_file_path

logger = logging.getLogger(__name__)

# Layout observed under a runner-managed profile:
#   <profile>/agents/<agent_id>/agent/openclaw-agent.sqlite
_STORE_PATH = "agent/openclaw-agent.sqlite"
AGENT_STORE_GLOB = f"agents/*/{_STORE_PATH}"
_SQLITE_MAGIC = b"SQLite format 3\x00"

# OpenClaw bounds both the stored frame and its original UTF-8 payload.
_MAX_EVENT_BYTES = 4 * 1024 * 1024
# Both events carry an identical session total; either alone is enough to
# cross-check the per-turn sum, and reading both guards against one being absent
# on an aborted run.
_AGGREGATE_EVENT_TYPES = ("model.completed", "trace.artifacts")


class SqliteUsageError(Exception):
    """Raised when a store cannot be read as an OpenClaw transcript."""


_DUPLICATE = object()


class _DuplicateFieldError(SqliteUsageError):
    """A field used to select or account for a billing event is ambiguous."""


def _event_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # Defer rejection until a field is used. Repeated keys in tool payloads
    # and unrelated event metadata do not affect token accounting.
    fields: dict[str, object] = {}
    for key, value in pairs:
        fields[key] = _DUPLICATE if key in fields else value
    return fields


def _event_field(fields: dict[str, object], key: str) -> object:
    value = fields.get(key)
    if value is _DUPLICATE:
        raise _DuplicateFieldError(f"duplicate billing field {key!r}")
    return value


def _load_event_json(event_json: object) -> dict[str, object] | None:
    """Decode one stored event, skipping malformed or deeply nested JSON.

    Python 3.12 raises RecursionError for deeply nested JSON; newer versions
    may parse it, so both paths skip the unusable row instead of aborting the
    whole usage report.
    """
    try:
        # json.loads handles the UTF-8 BOM for SQLite BLOBs but rejects it in TEXT.
        if isinstance(event_json, str):
            event_json = event_json.removeprefix("\ufeff")
        event = json.loads(event_json, object_pairs_hook=_event_fields)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(event, dict):
        return None
    return event


def _as_int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _billing_int(usage: dict[str, object], key: str) -> int:
    value = _event_field(usage, key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise SqliteUsageError(f"missing or invalid required billing field: {key}")
    return value


@dataclass(frozen=True)
class TurnUsage:
    """One assistant reply's token usage, in transcript order."""

    seq: int
    model: str | None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int

    @property
    def prompt_tokens(self) -> int:
        """Tokens the provider had to read for this turn, cached or not."""
        return self.input_tokens + self.cache_read_tokens


@dataclass
class SessionUsage:
    """Token totals for one OpenClaw session, plus the agent's own aggregate."""

    store_path: str
    session_id: str
    turns: list[TurnUsage] = field(default_factory=list)
    reported: dict[str, int] | None = None

    @property
    def requests(self) -> int:
        return len(self.turns)

    @property
    def input_tokens(self) -> int:
        return sum(turn.input_tokens for turn in self.turns)

    @property
    def output_tokens(self) -> int:
        return sum(turn.output_tokens for turn in self.turns)

    @property
    def cache_read_tokens(self) -> int:
        return sum(turn.cache_read_tokens for turn in self.turns)

    @property
    def cache_write_tokens(self) -> int:
        return sum(turn.cache_write_tokens for turn in self.turns)

    @property
    def prompt_tokens(self) -> int:
        """Total prompt volume: report with :attr:`requests` or not at all."""
        return self.input_tokens + self.cache_read_tokens

    @property
    def billing_totals(self) -> dict[str, int]:
        """The three required counters shared by both SQLite event formats."""
        return {"input": self.input_tokens, "output": self.output_tokens, "cacheRead": self.cache_read_tokens}

    @property
    def aggregate_agrees(self) -> bool | None:
        """Whether the per-turn sum matches the session aggregate event.

        ``None`` when the run recorded no aggregate (an aborted session), which
        is missing corroboration rather than a mismatch.
        """
        if self.reported is None:
            return None
        return all(self.reported.get(key) == value for key, value in self.billing_totals.items())

    def to_dict(self) -> dict[str, object]:
        """Return the JSON form used in run reports."""
        return {
            "store_path": self.store_path,
            "session_id": self.session_id,
            "requests": self.requests,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "prompt_tokens": self.prompt_tokens,
            "reported_aggregate": self.reported,
            "aggregate_agrees": self.aggregate_agrees,
            "turns": [
                {
                    "seq": turn.seq,
                    "model": turn.model,
                    "input_tokens": turn.input_tokens,
                    "output_tokens": turn.output_tokens,
                    "cache_read_tokens": turn.cache_read_tokens,
                    "cache_write_tokens": turn.cache_write_tokens,
                    "prompt_tokens": turn.prompt_tokens,
                }
                for turn in self.turns
            ],
        }


def _unpack_turn(frame: object, size: object, store: Path) -> str:
    error = f"invalid event_zstd in OpenClaw agent store {store}"
    if not isinstance(frame, bytes) or not 0 < len(frame) <= _MAX_EVENT_BYTES:
        raise SqliteUsageError(error)
    if type(size) is not int or not 0 < size <= _MAX_EVENT_BYTES:
        raise SqliteUsageError(error)
    try:
        from compression import zstd
    except ImportError as exc:
        raise SqliteUsageError(f"event_zstd in {store} requires Python 3.14+ with compression.zstd") from exc

    try:
        options = {zstd.DecompressionParameter.window_log_max: _MAX_EVENT_BYTES.bit_length() - 1}
        decoder = zstd.ZstdDecompressor(options=options)
        raw = decoder.decompress(frame, max_length=size + 1)
        if len(raw) != size or not decoder.eof or decoder.unused_data:
            raise SqliteUsageError(error)
        return raw.decode("utf-8")
    except (zstd.ZstdError, UnicodeDecodeError) as exc:
        raise SqliteUsageError(error) from exc


def _read_turns(connection: sqlite3.Connection, store_path: Path) -> tuple[str, list[TurnUsage]]:
    session_id: object = None
    turns: list[TurnUsage] = []
    description = connection.execute("SELECT * FROM transcript_events LIMIT 0").description or ()
    columns = {col[0].lower() for col in description}
    # Prefer plain JSON. Return an empty blob for invalid frames so they
    # fail validation without copying an oversized value into Python.
    packed = "NULL, NULL"
    if "event_zstd" in columns:
        size = "event_utf8_bytes" if "event_utf8_bytes" in columns else "NULL"
        packed = (
            "CASE WHEN event_json IS NOT NULL OR event_zstd IS NULL THEN NULL "
            f"WHEN typeof(event_zstd) = 'blob' AND length(event_zstd) <= {_MAX_EVENT_BYTES} "
            f"THEN event_zstd ELSE X'' END, {size}"
        )
    query = f"SELECT session_id, seq, event_json, {packed} FROM transcript_events ORDER BY seq"  # noqa: S608
    for raw_session_id, seq, event_json, frame, size in connection.execute(query):
        if frame is not None:
            event_json = _unpack_turn(frame, size, store_path)
        event = _load_event_json(event_json)
        # Metadata can quote a complete reply. Legacy turns omit the type.
        if event is None or event.get("type", "message") not in ("message", _DUPLICATE):
            continue
        message = _event_field(event, "message")
        if not isinstance(message, dict) or _event_field(message, "role") != "assistant":
            continue
        usage = _event_field(message, "usage")
        if not isinstance(usage, dict):
            continue
        # Reject a duplicate type only when it could change the request count.
        _event_field(event, "type")
        if not isinstance(raw_session_id, str) or not raw_session_id.strip():
            raise SqliteUsageError(f"missing or invalid session_id in OpenClaw agent store {store_path}")
        if not turns:
            session_id = raw_session_id
        elif session_id != raw_session_id:
            raise SqliteUsageError(f"multiple billed sessions in OpenClaw agent store {store_path}")
        # The query orders a single billed session by seq. Repeated usage
        # amounts are fine, but the same turn must not be billed twice.
        if type(seq) is not int or seq < 0:
            raise SqliteUsageError(f"invalid billed sequence in OpenClaw agent store {store_path}")
        if turns and turns[-1].seq == seq:
            raise SqliteUsageError(f"duplicate billed sequence {seq} in OpenClaw agent store {store_path}")
        model = _event_field(message, "model")
        turns.append(
            TurnUsage(
                seq=seq,
                model=model if isinstance(model, str) else None,
                input_tokens=_billing_int(usage, "input"),
                output_tokens=_billing_int(usage, "output"),
                cache_read_tokens=_billing_int(usage, "cacheRead"),
                cache_write_tokens=_as_int(_event_field(usage, "cacheWrite")),
            )
        )
    return session_id if isinstance(session_id, str) else "", turns


def _read_aggregate(connection: sqlite3.Connection, session_id: str, expected: dict[str, int]) -> dict[str, int] | None:
    """Validate in-scope aggregates and return the first disagreement, if any."""
    first = None
    conflict = None
    # Older stores lack session IDs. Without a billed turn, keep checking
    # all aggregates so nonzero usage still contradicts an empty transcript.
    # SQLite column names ignore ASCII case. A zero-row query also lists
    # generated columns, which PRAGMA table_info omits.
    columns = connection.execute("SELECT * FROM trajectory_runtime_events LIMIT 0").description or ()
    if session_id and any(column[0].lower() == "session_id" for column in columns):
        # Match the exact text ID used by _read_turns, even if the column
        # applies a numeric affinity or a case-insensitive collation.
        events = connection.execute(
            "SELECT event_json FROM trajectory_runtime_events "
            "WHERE typeof(session_id) = 'text' AND session_id COLLATE BINARY = ? ORDER BY rowid",
            (session_id,),
        )
    else:
        events = connection.execute("SELECT event_json FROM trajectory_runtime_events ORDER BY rowid")
    for (event_json,) in events:
        event = _load_event_json(event_json)
        if event is None:
            continue
        if _event_field(event, "type") not in _AGGREGATE_EVENT_TYPES:
            continue
        data = _event_field(event, "data")
        usage = _event_field(data, "usage") if isinstance(data, dict) else None
        if not isinstance(usage, dict):
            continue
        # The aggregate event names the sum "total" while per-turn rows call it
        # "totalTokens"; keep the source spelling so a future rename is visible.
        reported = {
            "input": _billing_int(usage, "input"),
            "output": _billing_int(usage, "output"),
            "cacheRead": _billing_int(usage, "cacheRead"),
            "total": _as_int(_event_field(usage, "total")),
        }
        if any(reported[key] != value for key, value in expected.items()):
            if conflict is None:
                conflict = reported
        elif first is None:
            first = reported
    return conflict if conflict is not None else first


def _decode_store_text(raw: bytes) -> str | None:
    # SQLite can store invalid UTF-8 as TEXT. Treat it as missing rather
    # than repairing bytes that could change an event or session identity.
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _resolve_sqlite_path(value: Path | str, *, label: str, expect_dir: bool) -> Path:
    try:
        return (
            resolve_directory_path(value, label=label)
            if expect_dir
            else resolve_file_path(value, label=label)
        )
    except ValueError as exc:
        raise SqliteUsageError(f"invalid {label}: {exc}") from exc


def read_store_usage(store_path: Path | str) -> SessionUsage:
    """Read token usage from one ``openclaw-agent.sqlite``.

    Raises:
        SqliteUsageError: The file is not readable as an OpenClaw agent store,
            for instance because the transcript table is absent, or contains
            billed turns from multiple sessions that cannot be attributed to one.
    """
    resolved_store = _resolve_sqlite_path(store_path, label="store_path", expect_dir=False)
    uri = f"file:{quote_from_bytes(bytes(resolved_store))}?mode=ro"
    try:
        # SQLite's transaction context does not close the underlying file.
        with closing(sqlite3.connect(uri, uri=True)) as connection, connection:
            connection.text_factory = _decode_store_text
            # In legacy mode sqlite3 releases the snapshot when the first
            # cursor is exhausted. Pin it until we have read the aggregate.
            if not connection.in_transaction:
                connection.execute("BEGIN")
            session_id, turns = _read_turns(connection, resolved_store)
            usage = SessionUsage(store_path=str(resolved_store), session_id=session_id, turns=turns)
            usage.reported = _read_aggregate(connection, session_id, usage.billing_totals)
    except (sqlite3.Error, _DuplicateFieldError) as exc:
        raise SqliteUsageError(f"cannot read OpenClaw agent store {resolved_store}: {exc}") from exc

    if usage.aggregate_agrees is False:
        # Loud rather than fatal: the numbers are still reportable, but they can
        # no longer be presented as corroborated by two independent readings.
        logger.error(
            "OPENCLAW_SQLITE_USAGE_MISMATCH store=%s per_turn=input:%s,output:%s,cacheRead:%s reported=%s",
            resolved_store,
            usage.input_tokens,
            usage.output_tokens,
            usage.cache_read_tokens,
            usage.reported,
        )
    return usage


def _agent_dirs(profile_dir: Path) -> list[Path]:
    """List agent directories while keeping scan failures visible."""
    try:
        return sorted((profile_dir / "agents").iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []


def _store_lstat(store: Path) -> os.stat_result | None:
    """Return the store slot's own metadata, or None when the slot is absent."""
    try:
        return store.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _read_store_magic(store: Path) -> bytes:
    """Read the fixed SQLite header without modifying the candidate file."""
    try:
        with store.open("rb") as handle:
            return handle.read(len(_SQLITE_MAGIC))
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return b""


def _is_sqlite_store_candidate(store: Path) -> bool:
    """Tell a real SQLite store apart from a report, link, or directory."""
    info = _store_lstat(store)
    if info is None:
        return False
    if stat.S_ISLNK(info.st_mode):
        try:
            info = store.stat()
        except (FileNotFoundError, NotADirectoryError):
            return False
    if not stat.S_ISREG(info.st_mode):
        return False
    return _read_store_magic(store) == _SQLITE_MAGIC


def find_agent_stores(profile_dir: Path | str) -> list[Path]:
    """Return the agent SQLite stores inside one OpenClaw profile directory."""
    resolved_profile_dir = _resolve_sqlite_path(profile_dir, label="profile_dir", expect_dir=True)
    stores = []
    for agent in _agent_dirs(resolved_profile_dir):
        store = agent / _STORE_PATH
        if _is_sqlite_store_candidate(store):
            stores.append(store)
    return stores


def _store_identity(store: Path) -> tuple[int, int] | Path:
    """Identify a store across links without trusting its path name."""
    info = store.stat()
    return (info.st_dev, info.st_ino) if info.st_ino else store.resolve(strict=True)


def read_profiles_usage(profiles_root: Path | str) -> dict[str, SessionUsage]:
    """Map original instance IDs to usage from their active profiles.

    Raises:
        SqliteUsageError: The root is missing or contains no profiles, or a
            profile does not contain exactly one agent store of its own.
    """
    resolved_root = _resolve_sqlite_path(profiles_root, label="profiles_root", expect_dir=True)
    try:
        if not resolved_root.is_dir():
            raise SqliteUsageError(f"profiles root not found: {resolved_root}")
        entries = active_profile_dirs(resolved_root)
    except (OSError, ValueError) as exc:
        raise SqliteUsageError(f"cannot access profiles root {resolved_root}: {exc}") from exc

    usages: dict[str, SessionUsage] = {}
    owners: dict[tuple[int, int] | Path, str] = {}
    for instance_id, profile_dir in entries.items():
        try:
            stores = find_agent_stores(profile_dir)
        except OSError as exc:
            raise SqliteUsageError(f"cannot scan profile {profile_dir}: {exc}") from exc
        if not stores:
            raise SqliteUsageError(f"no agent SQLite store under profile {profile_dir}")
        if len(stores) > 1:
            raise SqliteUsageError(
                f"profile {profile_dir} holds {len(stores)} agent stores; per-instance attribution needs exactly one"
            )
        store = stores[0]
        # Distinct profile names need not mean distinct measurements. Follow
        # symlinks and catch hard links without comparing session IDs or usage.
        try:
            identity = _store_identity(store)
        except OSError as exc:
            raise SqliteUsageError(f"cannot identify agent store {store}: {exc}") from exc
        owner = owners.setdefault(identity, instance_id)
        if owner != instance_id:
            raise SqliteUsageError(f"profiles {owner!r} and {instance_id!r} refer to the same SQLite store")
        usages[instance_id] = read_store_usage(store)
    if not usages:
        raise SqliteUsageError(f"no profiles under profiles root: {resolved_root}")
    return usages


def validate_report_arm(arm: str) -> str:
    """Validate the arm label recorded in a token usage report."""
    if not isinstance(arm, str) or has_control_chars(arm) or not arm.strip():
        raise ValueError("arm must be a non-empty string without control characters")
    return arm


def build_usage_report(*, arm: str, profiles_root: Path | str) -> dict[str, object]:
    """Build the per-arm token report that downstream comparisons are computed from."""
    validated_arm = validate_report_arm(arm)
    resolved_root = _resolve_sqlite_path(profiles_root, label="profiles_root", expect_dir=True)
    usages = read_profiles_usage(resolved_root)
    instances = {instance_id: usage.to_dict() for instance_id, usage in sorted(usages.items())}
    return {
        "schema_version": 1,
        "arm": validated_arm,
        "profiles_root": str(resolved_root),
        # metric_definition travels with the numbers on purpose: the same totals
        # support opposite readings depending on whether requests are shown.
        "metric_definition": {
            "prompt_tokens": "sum over assistant turns of (usage.input + usage.cacheRead)",
            "requests": "assistant turns carrying a usage record",
            "note": "prompt_tokens is only interpretable together with requests",
        },
        "totals": {
            "instances": len(usages),
            "requests": sum(usage.requests for usage in usages.values()),
            "input_tokens": sum(usage.input_tokens for usage in usages.values()),
            "output_tokens": sum(usage.output_tokens for usage in usages.values()),
            "cache_read_tokens": sum(usage.cache_read_tokens for usage in usages.values()),
            "cache_write_tokens": sum(usage.cache_write_tokens for usage in usages.values()),
            "prompt_tokens": sum(usage.prompt_tokens for usage in usages.values()),
            "instances_with_disagreeing_aggregate": sorted(
                instance_id for instance_id, usage in usages.items() if usage.aggregate_agrees is False
            ),
            "instances_without_aggregate": sorted(
                instance_id for instance_id, usage in usages.items() if usage.aggregate_agrees is None
            ),
        },
        "instances": instances,
    }
