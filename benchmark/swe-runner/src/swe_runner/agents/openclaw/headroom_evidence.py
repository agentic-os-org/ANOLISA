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

"""Headroom context-engine evidence collection for OpenClaw runs.

Headroom emits no markers on stdout, so unlike the tokenless collector this one
cannot corroborate activation from ``raw_output``. Agent-side state -- an enabled
plugin entry, an installed extension, the exclusive context-engine slot -- proves
only that the arm was configured; an arm can satisfy all of it and still route
nowhere near the proxy, in which case it is a second baseline wearing the label
of a treatment. Activation therefore requires proxy-side counters to have moved.

The agent's own trajectory would be the natural corroboration, but OpenClaw
2026.8.2 writes no ``.trajectory.jsonl`` at all (its runtime events live in
SQLite, where the ``plugins`` payload arrives pre-truncated). That probe is kept
for older profiles and reported as unobservable rather than false when the file
is absent, because a missing probe is not a negative result.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path
from typing import Any
from urllib.parse import quote_from_bytes

from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts
from swe_runner.agents.openclaw.evidence_probes import (
    dir_probe,
    plugin_config_probe,
    plugin_trajectory_probe,
    read_session_jsonl,
    safe_is_file,
    session_message_role,
    string_bool,
    write_evidence_json,
)
from swe_runner.common.path_validation import resolve_io_path
from swe_runner.run.io.artifacts import RunArtifacts
from swe_runner.trace_extraction.helpers import ExtractionError, parse_recorded_time

logger = logging.getLogger(__name__)

_UNOBSERVABLE = "unobservable"
_DECIMAL_EPOCH_RE = re.compile(r"^-?(?:\d+\.\d+|\d+(?:\.\d+)?[eE][+-]?\d+)$")

_HEADROOM_PLUGIN_ID = "headroom"
_CONTEXT_ENGINE_SLOT_VALUE = "headroom"
# Declared in the plugin manifest under contracts.tools; its presence in a session
# is independent proof the plugin reached tool registration.
_HEADROOM_TOOL_NAME = "headroom_retrieve"
# OpenClaw bounds both the stored frame and its original UTF-8 payload.
_MAX_EVENT_BYTES = 4 * 1024 * 1024


def _count_session_items(items: Iterable[dict[str, Any]]) -> tuple[int, int, int]:
    line_count = 0
    tool_call_count = 0
    headroom_tool_call_count = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        line_count += 1
        message = item.get("message")
        if not isinstance(message, dict) or session_message_role(item, message) != "assistant":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "toolCall":
                continue
            tool_call_count += 1
            if part.get("name") == _HEADROOM_TOOL_NAME:
                headroom_tool_call_count += 1
    return line_count, tool_call_count, headroom_tool_call_count


def _decimal_to_ns(dec: Decimal, *, assume_ns: bool) -> int | None:
    if not dec.is_finite():
        return None
    if dec.adjusted() > 25:
        return None
    if assume_ns:
        return int(dec)
    integer_digits = 1 if (dec == 0 or abs(dec) < 1) else dec.adjusted() + 1
    if integer_digits <= 10:
        return int(dec * Decimal(1_000_000_000))
    if integer_digits <= 13:
        return int(dec * Decimal(1_000_000))
    if integer_digits <= 16:
        return int(dec * Decimal(1_000))
    return int(dec)


def _first_present_id(item: dict[str, Any], primary: str, alias: str) -> object:
    if primary in item and item[primary] is not None:
        return item[primary]
    return item.get(alias)


def _parse_time_ns(value: object, *, assume_ns: bool = False) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if assume_ns:
            return value
        value = str(value)
    elif isinstance(value, float):
        if not isfinite(value):
            return None
        try:
            return _decimal_to_ns(Decimal(str(value)), assume_ns=assume_ns)
        except InvalidOperation:
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip()
    if _DECIMAL_EPOCH_RE.match(normalized):
        try:
            return _decimal_to_ns(Decimal(normalized), assume_ns=assume_ns)
        except InvalidOperation:
            return None
    try:
        if assume_ns and normalized.removeprefix("-").isdigit():
            return int(normalized)
        return parse_recorded_time(normalized)
    except (ExtractionError, ValueError):
        return None


def _parse_metadata_ns(metadata: Mapping[str, str], ns_key: str, iso_key: str) -> int | None:
    ns = _parse_time_ns(metadata.get(ns_key), assume_ns=True)
    return ns if ns is not None else _parse_time_ns(metadata.get(iso_key))


def _extract_event_timestamp_ns(item: dict[str, Any], row_timestamp: object, *, row_is_ns: bool = False) -> int | None:
    for key in ("timestamp_ns", "timestampNs", "created_at_ns", "createdAtNs"):
        parsed = _parse_time_ns(item.get(key), assume_ns=True)
        if parsed is not None:
            return parsed
    for key in ("timestamp", "created_at", "createdAt", "time"):
        parsed = _parse_time_ns(item.get(key))
        if parsed is not None:
            return parsed
    return _parse_time_ns(row_timestamp, assume_ns=row_is_ns)


def _matches_optional_id(actual: object, expected: str | None) -> bool:
    expected_normalized = expected.strip() if isinstance(expected, str) else ""
    if not expected_normalized or actual is None:
        return True
    if not isinstance(actual, str):
        return False
    normalized = actual.strip()
    return not normalized or normalized == expected_normalized


def _decode_sqlite_text(raw: bytes) -> str | bytes:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


def _quote_sqlite_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _unpack_sqlite_event(frame: object, size: object) -> bytes | None:
    if not isinstance(frame, bytes) or not 0 < len(frame) <= _MAX_EVENT_BYTES:
        return None
    if type(size) is not int or not 0 < size <= _MAX_EVENT_BYTES:
        return None
    try:
        from compression import zstd
    except ImportError:
        return None

    try:
        options = {zstd.DecompressionParameter.window_log_max: _MAX_EVENT_BYTES.bit_length() - 1}
        decoder = zstd.ZstdDecompressor(options=options)
        raw = decoder.decompress(frame, max_length=size + 1)
    except zstd.ZstdError:
        return None
    if not isinstance(raw, bytes) or len(raw) != size or not decoder.eof or decoder.unused_data:
        return None
    return raw


def _read_sqlite_session_events(
    store: Path,
    *,
    session_id: str,
    agent_id: str | None,
    instance_id: str | None,
    window_start_ns: int | None,
    window_end_ns: int | None,
) -> tuple[list[dict[str, Any]], bool] | None:
    try:
        uri = f"file:{quote_from_bytes(bytes(store))}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.text_factory = _decode_sqlite_text
            # table_info omits generated identity and timestamp columns.
            columns = connection.execute("SELECT * FROM transcript_events LIMIT 0").description or ()
            col_lookup = {column[0].lower(): column[0] for column in columns}
            has_event_json = "event_json" in col_lookup
            has_event_zstd = "event_zstd" in col_lookup
            if "session_id" not in col_lookup or not (has_event_json or has_event_zstd):
                return None

            event_json_expr = _quote_sqlite_ident(col_lookup["event_json"]) if has_event_json else "NULL"
            # Prefer plain JSON. Return an empty blob for invalid frames so they
            # fail validation without copying an oversized value into Python.
            packed_expr = "NULL"
            size_expr = "NULL"
            if has_event_zstd:
                zstd_col = _quote_sqlite_ident(col_lookup["event_zstd"])
                skip_packed = (
                    f"{event_json_expr} IS NOT NULL OR {zstd_col} IS NULL"
                    if has_event_json
                    else f"{zstd_col} IS NULL"
                )
                packed_expr = (
                    f"CASE WHEN {skip_packed} THEN NULL "
                    f"WHEN typeof({zstd_col}) = 'blob' AND length({zstd_col}) <= {_MAX_EVENT_BYTES} "
                    f"THEN {zstd_col} ELSE X'' END"
                )
                if "event_utf8_bytes" in col_lookup:
                    size_col = _quote_sqlite_ident(col_lookup["event_utf8_bytes"])
                    size_expr = f"CASE WHEN typeof({size_col}) = 'integer' THEN {size_col} ELSE NULL END"

            extra_cols = [
                opt_col
                for opt_col in ("agent_id", "instance_id", "created_at_ns", "timestamp_ns", "created_at", "timestamp")
                if opt_col in col_lookup
            ]
            select_exprs = [
                event_json_expr,
                packed_expr,
                size_expr,
                *(_quote_sqlite_ident(col_lookup[col]) for col in extra_cols),
            ]
            order_expr = _quote_sqlite_ident(col_lookup["seq"]) if "seq" in col_lookup else "rowid"
            quoted_select = ", ".join(select_exprs)
            session_col = _quote_sqlite_ident(col_lookup["session_id"])
            # Match the exact transcript ID even with numeric affinity or
            # a case-insensitive collation on the store's session column.
            query = (
                f"SELECT {quoted_select} FROM transcript_events "
                f"WHERE typeof({session_col}) = 'text' AND {session_col} COLLATE BINARY = ? ORDER BY {order_expr}"
            )
            records = connection.execute(query, (session_id,)).fetchall()
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None

    if not records:
        return None

    extra_index = {name: idx for idx, name in enumerate(extra_cols, start=3)}
    matched_items: list[dict[str, Any]] = []
    partial = False
    has_window = window_start_ns is not None or window_end_ns is not None

    for record in records:
        row_agent = record[extra_index["agent_id"]] if "agent_id" in extra_index else None
        row_instance = record[extra_index["instance_id"]] if "instance_id" in extra_index else None
        if not _matches_optional_id(row_agent, agent_id) or not _matches_optional_id(row_instance, instance_id):
            continue

        raw_event, frame, size = record[0], record[1], record[2]
        if frame is not None:
            raw_event = _unpack_sqlite_event(frame, size)
            if raw_event is None:
                partial = True
                continue
        try:
            if isinstance(raw_event, (bytes, bytearray, memoryview)):
                raw_event = bytes(raw_event).decode("utf-8-sig")
            elif isinstance(raw_event, str):
                raw_event = raw_event.removeprefix("\ufeff")
            item = json.loads(raw_event)
        except (ValueError, TypeError, RecursionError):
            partial = True
            continue
        if not isinstance(item, dict):
            partial = True
            continue

        ev_session = _first_present_id(item, "session_id", "sessionId")
        if not _matches_optional_id(ev_session, session_id):
            continue
        ev_agent = _first_present_id(item, "agent_id", "agentId")
        ev_instance = _first_present_id(item, "instance_id", "instanceId")
        if not _matches_optional_id(ev_agent, agent_id) or not _matches_optional_id(ev_instance, instance_id):
            continue

        if has_window:
            event_ts = _extract_event_timestamp_ns(item, None)
            if event_ts is None:
                for ts_col in ("created_at_ns", "timestamp_ns", "created_at", "timestamp"):
                    if ts_col in extra_index and record[extra_index[ts_col]] is not None:
                        candidate = _parse_time_ns(
                            record[extra_index[ts_col]],
                            assume_ns=ts_col.endswith("_ns"),
                        )
                        if candidate is not None:
                            event_ts = candidate
                            break
            if event_ts is None:
                continue
            if window_start_ns is not None and event_ts < window_start_ns:
                continue
            if window_end_ns is not None and event_ts > window_end_ns:
                continue

        matched_items.append(item)

    if not matched_items:
        return ([], True) if partial else None
    return matched_items, partial


def _summarize_session_jsonl(
    path: Path | None,
    store: Path | None,
    session_id: str,
    *,
    agent_id: str | None = None,
    instance_id: str | None = None,
    window_start_ns: int | None = None,
    window_end_ns: int | None = None,
) -> dict[str, object]:
    jsonl_result = read_session_jsonl(path, session_id=session_id, agent_id=agent_id, instance_id=instance_id)
    summary: dict[str, object] = {
        "path": str(path) if path is not None else None,
        "exists": jsonl_result.exists,
        "source": "unobservable",
        "observation_status": "unobservable",
        "line_count": None,
        "tool_call_count": None,
        "headroom_tool_call_count": None,
    }
    if jsonl_result.status == "clean":
        line_count, tool_call_count, headroom_calls = _count_session_items(jsonl_result.items)
        summary.update(
            source="jsonl",
            observation_status="observed",
            line_count=line_count,
            tool_call_count=tool_call_count,
            headroom_tool_call_count=headroom_calls,
        )
        return summary

    if jsonl_result.status == "partial":
        line_count, tool_call_count, headroom_calls = _count_session_items(jsonl_result.items)
        summary.update(
            source="jsonl",
            observation_status="partial",
            line_count=line_count if line_count > 0 else None,
            tool_call_count=tool_call_count if tool_call_count > 0 else None,
            headroom_tool_call_count=headroom_calls if headroom_calls > 0 else None,
        )
        return summary

    if store is not None and session_id and safe_is_file(store):
        sqlite_result = _read_sqlite_session_events(
            store,
            session_id=session_id,
            agent_id=agent_id,
            instance_id=instance_id,
            window_start_ns=window_start_ns,
            window_end_ns=window_end_ns,
        )
        if sqlite_result is not None:
            matched_items, sqlite_partial = sqlite_result
            line_count, tool_call_count, headroom_calls = _count_session_items(matched_items)
            if sqlite_partial:
                summary.update(
                    source="sqlite",
                    observation_status="partial",
                    path=str(store),
                    exists=True,
                    line_count=line_count if line_count > 0 else None,
                    tool_call_count=tool_call_count if tool_call_count > 0 else None,
                    headroom_tool_call_count=headroom_calls if headroom_calls > 0 else None,
                )
            else:
                summary.update(
                    source="sqlite",
                    observation_status="observed",
                    path=str(store),
                    exists=True,
                    line_count=line_count,
                    tool_call_count=tool_call_count,
                    headroom_tool_call_count=headroom_calls,
                )
    return summary


def _tristate(value: bool | None) -> str:
    """Render a probe result, keeping "could not observe" distinct from "false"."""
    return _UNOBSERVABLE if value is None else string_bool(value)


def write_headroom_evidence(
    *,
    output_dir: Path | str,
    instance_id: str,
    metadata: dict[str, str],
    proxy_delta: dict[str, object] | None = None,
    workers: int = 1,
) -> dict[str, str]:
    """Write Headroom activation evidence and return OpenClaw metadata updates.

    ``proxy_delta`` comes from :func:`~swe_runner.agents.openclaw.headroom_proxy.
    proxy_compression_delta` and is the only behavioural signal available; without
    it the arm cannot be called active, only configured.
    """
    resolved_output_dir = resolve_io_path(output_dir, label="output_dir")
    run_artifacts = RunArtifacts.from_metadata(metadata)
    openclaw_artifacts = OpenClawArtifacts.from_metadata(metadata)
    config_path = openclaw_artifacts.config_file_path
    agent_id = run_artifacts.agent_id
    session_id = (run_artifacts.session_id or "").strip()
    session_file = openclaw_artifacts.session_file(agent_id, session_id)
    trajectory_file = openclaw_artifacts.trajectory_file(agent_id, session_id)
    plugin_extension_dir = openclaw_artifacts.plugin_extension_dir(_HEADROOM_PLUGIN_ID)

    config = plugin_config_probe(config_path, _HEADROOM_PLUGIN_ID)
    plugin_extension = dir_probe(plugin_extension_dir)
    trajectory = plugin_trajectory_probe(trajectory_file, _HEADROOM_PLUGIN_ID)
    store = openclaw_artifacts.agent_sqlite_store(agent_id)
    window_start_ns = _parse_metadata_ns(metadata, "started_at_ns", "started_at")
    window_end_ns = _parse_metadata_ns(metadata, "ended_at_ns", "ended_at")
    session = _summarize_session_jsonl(
        session_file,
        store,
        session_id,
        agent_id=agent_id,
        instance_id=instance_id,
        window_start_ns=window_start_ns,
        window_end_ns=window_end_ns,
    )

    config_enabled = config.get("entry_enabled") is True
    context_engine_active = config.get("context_engine_slot") == _CONTEXT_ENGINE_SLOT_VALUE
    profile_extension_present = bool(
        plugin_extension["exists"] and (plugin_extension["manifest_exists"] or plugin_extension["package_exists"])
    )
    # Absent trajectory file means the probe could not run, not that the plugin
    # failed to load; conflating the two reported every OpenClaw 2026.8.2 run as
    # a load failure while the plugin was demonstrably live.
    plugin_loaded: bool | None
    if not trajectory.get("exists"):
        plugin_loaded = None
    else:
        plugin_loaded = bool(trajectory.get("status") == "loaded" or trajectory.get("imported") is True)

    single_worker = isinstance(workers, int) and not isinstance(workers, bool) and workers == 1
    delta = dict(proxy_delta) if isinstance(proxy_delta, dict) else {}
    delta["attribution_scope"] = "instance" if single_worker else "arm"
    # 并发运行的全局计数不能证明这个实例发生了压缩。
    proxy_traffic_observed = single_worker and delta.get("traffic_observed") is True
    proxy_compression_observed = single_worker and delta.get("compression_observed") is True
    configured = bool(config_enabled and context_engine_active and profile_extension_present)
    strong = bool(configured and proxy_compression_observed)

    evidence = {
        "schema_version": 2,
        "instance_id": instance_id,
        "plugin_id": _HEADROOM_PLUGIN_ID,
        "strong": strong,
        "reasons": {
            "config_enabled": config_enabled,
            "context_engine_active": context_engine_active,
            "profile_extension_present": profile_extension_present,
            "plugin_loaded": plugin_loaded,
            "proxy_traffic_observed": proxy_traffic_observed,
            "proxy_compression_observed": proxy_compression_observed,
            "headroom_tool_call_count": session.get("headroom_tool_call_count"),
        },
        "config": config,
        "profile_extension": plugin_extension,
        "trajectory": trajectory,
        "session": session,
        "proxy": delta or None,
    }

    evidence_path = write_evidence_json(resolved_output_dir, "openclaw-headroom-evidence", instance_id, evidence)

    logger.info(
        "OPENCLAW_HEADROOM_EVIDENCE instance=%s strong=%s configured=%s proxy_traffic=%s "
        "proxy_compressed=%s plugin_loaded=%s file=%s",
        instance_id,
        strong,
        configured,
        proxy_traffic_observed,
        proxy_compression_observed,
        _tristate(plugin_loaded),
        evidence_path,
    )
    if configured and not proxy_traffic_observed:
        # Loud on purpose: this is the shape of an arm that quietly became a
        # duplicate of the baseline, and it is invisible in the run summary.
        before = delta.get("before")
        logger.error(
            "OPENCLAW_HEADROOM_NO_PROXY_TRAFFIC instance=%s proxy=%s",
            instance_id,
            before.get("proxy_url") if isinstance(before, dict) else None,
        )

    return {
        "openclaw_headroom_evidence_path": str(evidence_path) if evidence_path is not None else "",
        "openclaw_headroom_evidence_strong": string_bool(strong),
        "openclaw_headroom_plugin_loaded": _tristate(plugin_loaded),
        "openclaw_headroom_context_engine_active": string_bool(context_engine_active),
        "openclaw_headroom_proxy_traffic_observed": string_bool(proxy_traffic_observed),
        "openclaw_headroom_proxy_compression_observed": string_bool(proxy_compression_observed),
    }
