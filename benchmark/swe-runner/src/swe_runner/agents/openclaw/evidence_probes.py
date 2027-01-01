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

"""Plugin-agnostic filesystem and trace probes shared by OpenClaw evidence writers.

Evidence answers one question: did the plugin under test actually engage? A run
that silently loaded nothing looks identical to a run that loaded everything
unless each precondition is recorded separately, so these probes always emit a
result rather than raising, and record the path they inspected.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from swe_runner.agents.openclaw.identifiers import safe_session_component
from swe_runner.common.dataset_json import loads_unique_json
from swe_runner.common.link_ancestors import find_linked_ancestor
from swe_runner.common.path_validation import has_control_chars, is_link_or_junction, resolve_io_path

logger = logging.getLogger(__name__)


def string_bool(value: bool) -> str:
    """Render a bool for the string-only run metadata map."""
    return "true" if value else "false"


def session_message_role(item: dict[str, Any], message: dict[str, Any]) -> str | None:
    """Ignore quoted metadata and keep legacy tool calls without a role."""
    if item.get("type", "message") != "message":
        return None
    role = message.get("role", item.get("role", "assistant"))
    if not isinstance(role, str) or item.get("role", role) != role:
        return None
    return role


def safe_int(value: object, default: int = 0) -> int:
    """Coerce a probe counter back to int after round-tripping through ``object``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def safe_is_file(path: Path | None) -> bool:
    """Return whether ``path`` is an accessible regular file without raising on OS errors."""
    if path is None:
        return False
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_stat(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except OSError:
        return None


def _safe_is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return False


def _safe_realpath(path: Path, *, exists: bool, is_symlink: bool) -> str | None:
    if not (exists or is_symlink):
        return None
    try:
        return str(path.resolve(strict=False))
    except (OSError, RuntimeError):
        return None


@dataclass(frozen=True, slots=True)
class JsonlReadResult:
    """Structured outcome of reading a JSONL file without hiding open or partial failures."""

    exists: bool
    status: Literal["missing", "unreadable", "partial", "clean"]
    items: tuple[dict[str, Any], ...]
    malformed_lines: int = 0
    read_error: bool = False


def _json_line_records(path: Path) -> Iterator[dict[str, Any] | None]:
    """Stream nonblank records, using None for each malformed record."""
    with path.open("rb") as handle:
        while raw_line := handle.readline():
            if isinstance(raw_line, bytes) and raw_line.startswith(b"\xef\xbb\xbf"):
                raw_line = raw_line[3:]
            elif isinstance(raw_line, str) and raw_line.startswith("\ufeff"):
                raw_line = raw_line[1:]
            if not raw_line.strip():
                continue
            try:
                line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
                item = loads_unique_json(line, source=str(path), decoder=json.loads)
            except (ValueError, RecursionError):
                yield None
                continue
            yield item if isinstance(item, dict) else None


def read_json_lines(path: Path | None) -> JsonlReadResult:
    """Report incomplete session evidence separately from an empty session."""
    if path is None or not safe_is_file(path):
        return JsonlReadResult(exists=False, status="missing", items=())
    items: list[dict[str, Any]] = []
    malformed_lines = 0
    try:
        for item in _json_line_records(path):
            if item is None:
                malformed_lines += 1
            else:
                items.append(item)
    except (OSError, UnicodeDecodeError):
        return JsonlReadResult(
            exists=True,
            status="partial" if items or malformed_lines else "unreadable",
            items=tuple(items),
            malformed_lines=malformed_lines,
            read_error=True,
        )
    return JsonlReadResult(
        exists=True,
        status="partial" if malformed_lines else "clean",
        items=tuple(items),
        malformed_lines=malformed_lines,
    )


def _id_conflicts(actual: object, expected: str | None) -> bool:
    if not expected or actual is None:
        return False
    return not isinstance(actual, str) or actual.strip() not in ("", expected)


def matches_session_ids(
    item: dict[str, Any], *, session_id: str | None, agent_id: str | None, instance_id: str | None
) -> bool:
    """Every supplied spelling must agree with the requested run."""
    expected = {
        "session_id": session_id,
        "sessionId": session_id,
        "agent_id": agent_id,
        "agentId": agent_id,
        "instance_id": instance_id,
        "instanceId": instance_id,
    }
    return not any(_id_conflicts(item.get(key), wanted) for key, wanted in expected.items())


def read_session_jsonl(
    path: Path | None, *, session_id: str | None, agent_id: str | None, instance_id: str | None
) -> JsonlReadResult:
    """Keep session evidence scoped to the run even when transcripts share a file."""
    result = read_json_lines(path)
    selected = []
    in_session = True
    for item in result.items:
        # A header scopes subsequent untagged turns. An event ID only
        # identifies that event and must never switch sessions.
        if item.get("type") == "session" and session_id:
            header = item.get("id")
            if header not in (None, ""):
                in_session = header == session_id
        if not in_session:
            continue
        if not matches_session_ids(item, session_id=session_id, agent_id=agent_id, instance_id=instance_id):
            continue
        selected.append(item)

    if len(selected) == len(result.items):
        return result
    return replace(result, status="partial", items=tuple(selected))


def iter_json_line_objects(path: Path | None) -> Iterator[dict[str, Any]]:
    """Let trajectory probes stop at the first match without reading the tail."""
    if path is None or not safe_is_file(path):
        return
    try:
        for item in _json_line_records(path):
            if item is not None:
                yield item
    except (OSError, UnicodeDecodeError):
        return


def file_probe(path: Path | None) -> dict[str, object]:
    """Describe a file, distinguishing a missing path from a dangling symlink."""
    if path is None:
        return {"path": None, "exists": False, "is_symlink": False, "realpath": None, "size": None}
    is_symlink, stat_result = _safe_is_symlink(path), _safe_stat(path)
    is_file = stat_result is not None and stat.S_ISREG(stat_result.st_mode)
    return {
        "path": str(path),
        "exists": is_file,
        "is_symlink": is_symlink,
        "realpath": _safe_realpath(path, exists=stat_result is not None, is_symlink=is_symlink),
        "size": stat_result.st_size if is_file and stat_result is not None else None,
    }


def dir_probe(path: Path | None) -> dict[str, object]:
    """Describe an OpenClaw extension directory and its plugin manifests."""
    if path is None:
        return {
            "path": None,
            "exists": False,
            "is_symlink": False,
            "realpath": None,
            "manifest_exists": False,
            "package_exists": False,
        }
    is_symlink, stat_result = _safe_is_symlink(path), _safe_stat(path)
    is_dir = stat_result is not None and stat.S_ISDIR(stat_result.st_mode)
    return {
        "path": str(path),
        "exists": is_dir,
        "is_symlink": is_symlink,
        "realpath": _safe_realpath(path, exists=stat_result is not None, is_symlink=is_symlink),
        "manifest_exists": safe_is_file(path / "openclaw.plugin.json") if is_dir else False,
        "package_exists": safe_is_file(path / "package.json") if is_dir else False,
    }


def read_json_file(path: Path | None) -> dict[str, object]:
    """Read a JSON object file into a probe result, tolerating absence and corruption."""
    exists = safe_is_file(path)
    summary: dict[str, object] = {
        "path": str(path) if path is not None else None,
        "exists": exists,
        "content": None,
    }
    if path is None or not exists:
        return summary
    try:
        content = loads_unique_json(path.read_text(encoding="utf-8-sig"), source=str(path), decoder=json.loads)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return summary
    if isinstance(content, dict):
        summary["content"] = content
    return summary


def plugin_config_probe(config_path: Path | None, plugin_id: str) -> dict[str, object]:
    """Report how one plugin is declared in a per-instance OpenClaw config.

    ``context_engine_slot`` is included because OpenClaw admits a single context
    engine: a plugin can be enabled yet inert if another plugin holds the slot.
    """
    exists = safe_is_file(config_path)
    summary: dict[str, object] = {
        "path": str(config_path) if config_path is not None else None,
        "exists": exists,
        "entry_enabled": None,
        "allow_present": None,
        "allow_contains_plugin": None,
        "context_engine_slot": None,
    }
    if config_path is None or not exists:
        return summary
    try:
        config = loads_unique_json(config_path.read_text(encoding="utf-8-sig"), source=str(config_path), decoder=json.loads)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return summary
    if not isinstance(config, dict):
        return summary

    plugins = config.get("plugins")
    if not isinstance(plugins, dict):
        summary["allow_present"] = False
        return summary

    entries = plugins.get("entries")
    entry = entries.get(plugin_id) if isinstance(entries, dict) else None
    if isinstance(entry, dict):
        summary["entry_enabled"] = entry.get("enabled") is True

    allow = plugins.get("allow")
    summary["allow_present"] = "allow" in plugins
    if isinstance(allow, list):
        summary["allow_contains_plugin"] = plugin_id in allow

    slots = plugins.get("slots")
    if isinstance(slots, dict):
        summary["context_engine_slot"] = slots.get("contextEngine")
    return summary


def plugin_trajectory_probe(path: Path | None, plugin_id: str) -> dict[str, object]:
    """Extract one plugin's load status from an OpenClaw trajectory file.

    This is the agent's own account of what it imported, so it is the strongest
    available signal that a plugin was live rather than merely configured.
    """
    summary: dict[str, object] = {
        "path": str(path) if path is not None else None,
        "exists": safe_is_file(path),
        "imported": None,
        "status": None,
        "activated": None,
        "explicitly_enabled": None,
    }

    for item in iter_json_line_objects(path):
        if item.get("type") != "trace.metadata":
            continue
        data = item.get("data")
        plugins = data.get("plugins") if isinstance(data, dict) else None
        imported = plugins.get("importedRuntimePluginIds") if isinstance(plugins, dict) else None
        if isinstance(imported, list):
            summary["imported"] = plugin_id in imported
        entries = plugins.get("entries") if isinstance(plugins, dict) else None
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("id") != plugin_id:
                continue
            summary["status"] = entry.get("status")
            summary["activated"] = entry.get("activated")
            summary["explicitly_enabled"] = entry.get("explicitlyEnabled")
            return summary
    return summary


def _resolve_evidence_path(evidence_dir: Path, instance_id: str) -> Path:
    stem = safe_session_component(instance_id)
    primary = evidence_dir / f"{stem}.json"
    if _safe_is_symlink(primary):
        return primary

    stat_result = _safe_stat(primary)
    needs_disambiguation = False
    if stat_result is not None and stat.S_ISDIR(stat_result.st_mode):
        needs_disambiguation = True
    elif stat_result is not None and stat.S_ISREG(stat_result.st_mode):
        existing = read_json_file(primary).get("content")
        if isinstance(existing, dict):
            existing_id = existing.get("instance_id")
            if existing_id is not None and existing_id != instance_id:
                needs_disambiguation = True

    if not needs_disambiguation:
        return primary
    digest = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:8]
    return evidence_dir / f"{stem}-{digest}.json"


def _validate_evidence_subdir(subdir: str) -> str:
    separators = tuple(sep for sep in ("/", "\\", ":", os.sep, os.altsep) if sep)
    if (
        not isinstance(subdir, str)
        or not subdir.strip()
        or has_control_chars(subdir)
        or subdir in {".", ".."}
        or any(sep in subdir for sep in separators)
    ):
        raise ValueError(f"evidence subdir must be a single safe directory name: {subdir!r}")
    return subdir


def write_evidence_json(
    output_dir: Path | str,
    subdir: str,
    instance_id: str,
    evidence: Mapping[str, Any],
) -> Path | None:
    """Atomically write an evidence JSON file without following symlinks or junctions."""
    resolved_output_dir = resolve_io_path(output_dir, label="output_dir")
    validated_subdir = _validate_evidence_subdir(subdir)
    if is_link_or_junction(resolved_output_dir):
        logger.warning("Refusing to write evidence into linked output directory: %s", resolved_output_dir)
        return None
    evidence_dir = resolved_output_dir / validated_subdir
    if is_link_or_junction(evidence_dir):
        logger.warning("Refusing to write evidence into linked evidence directory: %s", evidence_dir)
        return None
    linked_ancestor = find_linked_ancestor(evidence_dir)
    if linked_ancestor is not None:
        logger.warning("Refusing to write evidence through linked ancestor: %s", linked_ancestor)
        return None

    tmp_path: Path | None = None
    try:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        if is_link_or_junction(evidence_dir) or not evidence_dir.is_dir():
            raise OSError(f"evidence directory is not a regular directory: {evidence_dir}")
        target = _resolve_evidence_path(evidence_dir, instance_id)
        serialized = json.dumps(dict(evidence), indent=2, allow_nan=False)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=evidence_dir,
            prefix=f".{target.stem}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(serialized)
            handle.flush()
        os.replace(tmp_path, target)
        tmp_path = None
        return target
    except OSError as exc:
        logger.warning("Failed to write OpenClaw evidence for %s under %s: %s", instance_id, evidence_dir, exc)
        return None
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
