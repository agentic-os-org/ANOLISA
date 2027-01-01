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

"""Top-level orchestration for recording OpenClaw local session traces."""

import errno
import json
import logging
import os
import re
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from swe_runner.common.link_ancestors import reject_linked_ancestors
from swe_runner.common.path_validation import has_control_chars, is_link_or_junction
from swe_runner.trace_extraction.helpers import ExtractionError, resolve_trace_io_path, trace_directory_name
from swe_runner.trace_extraction.openclaw_jsonl import (
    DEFAULT_OPENCLAW_PROFILES_DIR,
    iter_openclaw_jsonl_traces,
    reconstruct_openclaw_jsonl_session,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_TRACE_OUTPUT_DIR = Path("traces")


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _validate_trace_window(start_ns: object, end_ns: object) -> tuple[int, int]:
    """Validate an explicit nanosecond window before scanning profiles."""
    for name, value in (("start_ns", start_ns), ("end_ns", end_ns)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer nanosecond timestamp, got {value!r}")
        if value < 0:
            raise ValueError(f"{name} must be non-negative, got {value}")
    if end_ns < start_ns:
        raise ValueError(f"end_ns must be >= start_ns, got start_ns={start_ns}, end_ns={end_ns}")
    return start_ns, end_ns


def _validate_session_instances(session_instances: dict[str, str] | None) -> None:
    """Reject unusable session keys and control characters in explicit bindings."""
    if session_instances is None:
        return
    if not isinstance(session_instances, dict):
        raise ValueError("session_instances must be a mapping of session IDs to instance IDs")
    for session_id, bound_instance in session_instances.items():
        if not isinstance(session_id, str) or not session_id.strip() or has_control_chars(session_id):
            raise ValueError("session_instances keys must be non-empty strings without control characters")
        if not isinstance(bound_instance, str) or not bound_instance.strip():
            continue
        if has_control_chars(bound_instance):
            raise ValueError(
                f"session_instances binding for {session_id!r} must not contain control characters"
            )


def _validate_id_sets(instance_ids: set[str] | None, session_ids: set[str] | None) -> None:
    """Validate optional instance and session selection sets before scanning."""
    for name, values in (("instance_ids", instance_ids), ("session_ids", session_ids)):
        if values is None:
            continue
        if not isinstance(values, (set, frozenset)):
            raise ValueError(f"{name} must be a set of strings")
        for value in values:
            if not isinstance(value, str) or not value.strip() or has_control_chars(value):
                raise ValueError(f"{name} entries must be non-empty strings without control characters")


# ---------------------------------------------------------------------------
# File-writing helpers (formerly recorder.py)
# ---------------------------------------------------------------------------


def _next_trace_file(issue_dir: Path) -> Path:
    """Return the next traceN.json path under an instance trace directory."""
    max_index = 0
    for path in issue_dir.glob("trace*.json"):
        match = re.fullmatch(r"trace(\d+)\.json", path.name)
        if match:
            max_index = max(max_index, int(match.group(1)))
    return issue_dir / f"trace{max_index + 1}.json"


def _publish_trace(staged: Path, target: Path) -> None:
    try:
        # A hard link is a single no-replace operation, including when an
        # older recorder writing directly to the destination is still running.
        os.link(staged, target)
        return
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS}:
            raise

    # Filesystems without hard links can still coordinate writers with an
    # exclusive directory reservation. A stranded reservation costs one number.
    reservation = target.with_name(f".{target.name}.pending")
    reservation.mkdir()
    try:
        if os.path.lexists(target):
            raise FileExistsError(target)
        staged.rename(target)
    finally:
        try:
            reservation.rmdir()
        except OSError as exc:
            # A stranded reservation only costs one number. A completed rename
            # must still be returned to the caller for rollback.
            logger.warning("Could not release trace reservation %s: %s", reservation, exc)


def _withdraw_trace(target: Path, staged: os.stat_result) -> None:
    """Withdraw our own publication without masking a later write failure."""
    try:
        current = target.lstat()
        if (
            not staged.st_ino
            or not os.path.samestat(staged, current)
            or staged.st_size != current.st_size
            or staged.st_mtime_ns != current.st_mtime_ns
        ):
            logger.warning("Could not verify trace ownership; inspect %s before retrying", target)
            return
        target.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning("Could not withdraw trace; inspect %s before retrying: %s", target, exc)


def _stage_trace(stack: ExitStack, issue_dir: Path, session_data: dict[str, Any]) -> Path:
    issue_dir.mkdir(parents=True, exist_ok=True)
    # An analyzer may enumerate trace*.json while serialization is in flight.
    # Close the complete document before it acquires a numbered name.
    scratch = stack.enter_context(tempfile.TemporaryDirectory(dir=issue_dir, prefix=".recording-"))
    staged = Path(scratch) / "session"
    with open(staged, "x", encoding="utf-8") as handle:
        json.dump(session_data, handle, indent=2, ensure_ascii=False, allow_nan=False)
        handle.flush()
        os.fsync(handle.fileno())
    return staged


def _publish_numbered_trace(issue_dir: Path, staged: Path, next_indices: dict[Path, int] | None = None) -> Path:
    index = next_indices.get(issue_dir) if next_indices is not None else None
    if index is None:
        index = int(_next_trace_file(issue_dir).stem.removeprefix("trace"))
    while True:
        trace_file = issue_dir / f"trace{index}.json"
        try:
            _publish_trace(staged, trace_file)
        except FileExistsError:
            index += 1
            continue
        if next_indices is not None:
            next_indices[issue_dir] = index + 1
        return trace_file


def _trace_issue_directory(resolved_root: Path, instance_id: str) -> Path:
    issue_dir = resolved_root / trace_directory_name(instance_id)
    reject_linked_ancestors(issue_dir, label="trace directory")
    if is_link_or_junction(issue_dir):
        raise ValueError(f"trace directory must not be a symlink or junction: {str(issue_dir)!r}")
    return issue_dir


def _write_trace_file(instance_id: str, trace_root: str | Path, session_data: dict[str, Any]) -> Path:
    """Write one session trace under the instance trace directory."""
    resolved_root = resolve_trace_io_path(trace_root, label="trace_root", expect_dir=True)
    issue_dir = _trace_issue_directory(resolved_root, instance_id)
    with ExitStack() as stack:
        return _publish_numbered_trace(issue_dir, _stage_trace(stack, issue_dir, session_data))


# ---------------------------------------------------------------------------
# Public orchestration API
# ---------------------------------------------------------------------------


class OpenClawJsonlTraceRecorder:
    """Trace recorder backed by local OpenClaw profile session JSONL transcripts."""

    def __init__(
        self,
        *,
        profiles_root: str | Path | None = DEFAULT_OPENCLAW_PROFILES_DIR,
        profile_dirs: Iterable[str | Path] | None = None,
    ) -> None:
        self._profiles_root = profiles_root
        # A retry or a later window must be able to scan the same profiles.
        self._profile_dirs = tuple(profile_dirs) if isinstance(profile_dirs, Iterator) else profile_dirs

    def record_window(
        self,
        *,
        start_ns: int,
        end_ns: int,
        trace_root: str | Path,
        instance_ids: set[str] | None = None,
        session_ids: set[str] | None = None,
        session_instances: dict[str, str] | None = None,
    ) -> list[Path]:
        """Record OpenClaw JSONL traces by explicit session id or time window."""
        _validate_trace_window(start_ns, end_ns)
        _validate_session_instances(session_instances)
        _validate_id_sets(instance_ids, session_ids)
        resolved_trace_root = resolve_trace_io_path(trace_root, label="trace_root", expect_dir=True)
        traces = iter_openclaw_jsonl_traces(
            profiles_root=self._profiles_root,
            profile_dirs=self._profile_dirs,
            start_ns=start_ns,
            end_ns=end_ns,
            instance_ids=instance_ids,
            session_ids=session_ids,
            _recording_refs=True,
        )
        # Check the whole selection before publishing even the first numbered
        # trace. A copied transcript can have its own inode and the same ID.
        bound_files: dict[str, str] = {}
        for trace_data in traces:
            # Local agent IDs can lose punctuation or be truncated. Prefer the
            # original task name when the runner recorded a session binding.
            session_id = trace_data.get("session_id")
            if session_instances and isinstance(session_id, str) and session_id in session_instances:
                bound_instance = session_instances[session_id]
                if isinstance(bound_instance, str) and bound_instance.strip():
                    if session_id in bound_files:
                        raise ExtractionError(
                            f"Multiple transcripts for session {session_id!r} bound to {bound_instance!r}: "
                            f"{bound_files[session_id]} and {trace_data['session_file']}. "
                            "Keep one transcript for this session and retry."
                        )
                    bound_files[session_id] = trace_data["session_file"]
                    trace_data["issue_id"] = bound_instance

        def reconstruct(summary: dict[str, Any]) -> dict[str, Any]:
            if not summary.get("_recording_summary"):
                return summary
            session_file = summary.get("session_file")
            if not isinstance(session_file, str):
                raise ExtractionError("OpenClaw session reference is missing its session_file")
            data = reconstruct_openclaw_jsonl_session(
                Path(session_file),
                session_ids=session_ids,
                instance_ids=instance_ids,
                window=(start_ns, end_ns),
            )
            # A replacement file can still match the selection under a sibling's ID.
            session_id = summary.get("session_id")
            if data is None or data.get("session_id") != session_id:
                raise ExtractionError(f"OpenClaw session changed while recording: {session_file}")
            if isinstance(session_id, str) and session_id in bound_files:
                data["issue_id"] = summary["issue_id"]
            return data

        # A time-window scan can also lose a session on the second read.
        # Publishing a prefix would leave duplicate traces for a later
        # directory scan after the user retries.
        pending: list[tuple[Path, Path]] = []
        with ExitStack() as stack:
            for summary in traces:
                data = reconstruct(summary)
                instance_id = data.get("issue_id")
                if not isinstance(instance_id, str) or not instance_id.strip():
                    continue
                if len(traces) == 1:
                    return [_write_trace_file(instance_id, resolved_trace_root, data)]
                issue_dir = _trace_issue_directory(resolved_trace_root, instance_id)
                pending.append((issue_dir, _stage_trace(stack, issue_dir, data)))
            # Scan each directory once per window. A hint is not a reservation:
            # concurrent writers can still take a number before publication.
            next_indices: dict[Path, int] = {}
            published: list[Path] = []
            with ExitStack() as rollback:
                for directory, path in pending:
                    # Both link and rename preserve the staged file's identity.
                    identity = path.stat()
                    target = _publish_numbered_trace(directory, path, next_indices)
                    rollback.callback(_withdraw_trace, target, identity)
                    published.append(target)
                rollback.pop_all()
            return published


def record_openclaw_jsonl_traces_in_window(
    start_ns: int,
    end_ns: int,
    profiles_root: str | Path | None = DEFAULT_OPENCLAW_PROFILES_DIR,
    profile_dirs: Iterable[str | Path] | None = None,
    trace_root: str | Path = DEFAULT_TRACE_OUTPUT_DIR,
    instance_ids: set[str] | None = None,
    session_ids: set[str] | None = None,
    session_instances: dict[str, str] | None = None,
) -> list[Path]:
    """Record OpenClaw session JSONL traces into runner trace JSON files."""
    _validate_trace_window(start_ns, end_ns)
    recorder = OpenClawJsonlTraceRecorder(profiles_root=profiles_root, profile_dirs=profile_dirs)
    return recorder.record_window(
        start_ns=start_ns,
        end_ns=end_ns,
        trace_root=trace_root,
        instance_ids=instance_ids,
        session_ids=session_ids,
        session_instances=session_instances,
    )
