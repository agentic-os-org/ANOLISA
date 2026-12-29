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
from collections.abc import Iterable
from pathlib import Path
from typing import Any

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
        reservation.rmdir()


def _write_trace_file(instance_id: str, trace_root: str | Path, session_data: dict[str, Any]) -> Path:
    """Write one session trace under the instance trace directory."""
    resolved_root = resolve_trace_io_path(trace_root, label="trace_root", expect_dir=True)
    issue_dir = resolved_root / trace_directory_name(instance_id)
    issue_dir.mkdir(parents=True, exist_ok=True)
    # An analyzer may enumerate trace*.json while serialization is in flight.
    # Close the complete document before it acquires a numbered name.
    with tempfile.TemporaryDirectory(dir=issue_dir, prefix=".recording-") as scratch:
        staged = Path(scratch) / "session"
        with open(staged, "x", encoding="utf-8") as handle:
            json.dump(session_data, handle, indent=2, ensure_ascii=False, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        trace_file = _next_trace_file(issue_dir)
        index = int(trace_file.stem.removeprefix("trace"))
        while True:
            try:
                _publish_trace(staged, trace_file)
            except FileExistsError:
                index += 1
                trace_file = issue_dir / f"trace{index}.json"
                continue
            return trace_file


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
        self._profile_dirs = profile_dirs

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
        resolved_trace_root = resolve_trace_io_path(trace_root, label="trace_root", expect_dir=True)
        traces = iter_openclaw_jsonl_traces(
            profiles_root=self._profiles_root,
            profile_dirs=self._profile_dirs,
            start_ns=start_ns,
            end_ns=end_ns,
            instance_ids=instance_ids,
            session_ids=session_ids,
            summary_only=True,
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

        recorded: list[Path] = []
        for trace_data in traces:
            if trace_data.get("_recording_summary"):
                session_file = trace_data.get("session_file")
                if not isinstance(session_file, str):
                    raise ExtractionError("OpenClaw session reference is missing its session_file")
                reconstructed = reconstruct_openclaw_jsonl_session(
                    Path(session_file),
                    session_ids=session_ids,
                    instance_ids=instance_ids,
                    window=(start_ns, end_ns),
                )
                if reconstructed is None:
                    raise ExtractionError(f"OpenClaw session changed while recording: {session_file}")
                if session_instances:
                    session_id = reconstructed.get("session_id")
                    if isinstance(session_id, str) and session_id in session_instances:
                        bound_instance = session_instances[session_id]
                        if isinstance(bound_instance, str) and bound_instance.strip():
                            reconstructed["issue_id"] = bound_instance
                trace_data = reconstructed
            instance_id = trace_data.get("issue_id")
            if not isinstance(instance_id, str) or not instance_id.strip():
                continue
            recorded.append(_write_trace_file(instance_id, resolved_trace_root, trace_data))
        return recorded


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
    if end_ns < start_ns:
        raise ValueError(f"end_ns must be >= start_ns, got start_ns={start_ns}, end_ns={end_ns}")
    recorder = OpenClawJsonlTraceRecorder(profiles_root=profiles_root, profile_dirs=profile_dirs)
    return recorder.record_window(
        start_ns=start_ns,
        end_ns=end_ns,
        trace_root=trace_root,
        instance_ids=instance_ids,
        session_ids=session_ids,
        session_instances=session_instances,
    )
