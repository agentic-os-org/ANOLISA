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

"""Identify transcripts written during a single OpenClaw request."""

import json
import stat
from pathlib import Path


def _transcripts(directory: Path) -> list[Path] | None:
    try:
        return [
            path
            for path in directory.iterdir()
            if path.name.endswith(".jsonl")
            and not path.name.endswith(".trajectory.jsonl")
        ]
    except FileNotFoundError:
        return []
    except OSError as error:
        from ._common import log

        log(f"  [ERROR] Cannot inspect sessions in {directory}: {error}")
        return None


def _fingerprint(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (
        info.st_mtime_ns,
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_ctime_ns,
    )


def read_session_id(path: Path) -> str:
    """Read only the OpenClaw header. Older transcripts start with messages."""
    try:
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if line.lstrip().startswith("{"):
                    header = json.loads(line)
                    if header.get("type") == "session":
                        value = header.get("id")
                        if isinstance(value, str):
                            return value
                    break
    except (OSError, ValueError, RecursionError):
        pass
    return ""


class SessionSnapshot:
    """Compare transcripts against the agent directory before a request."""

    def __init__(self, directory: Path):
        self.directory = directory
        paths = _transcripts(directory)
        self._before = (
            {path: _fingerprint(path) for path in paths} if paths is not None else None
        )

    def _changed_mtime(self, path: Path) -> int | None:
        if self._before is None:
            return None
        state = _fingerprint(path)
        if state is None:
            return None
        # An unreadable file before the request is not evidence of a new file.
        if path in self._before and self._before[path] in (None, state):
            return None
        return state[0]

    def by_id(self, session_id: str) -> str:
        """Prefer the reported ID only if its transcript actually changed."""
        path = self.directory / f"{session_id}.jsonl"
        if (
            not session_id
            or path.parent != self.directory
            or path.name.endswith(".trajectory.jsonl")
        ):
            return ""
        return str(path) if self._changed_mtime(path) is not None else ""

    def cli_fallback(
        self, expected: str, *, allow_generated: bool, first_turn: bool
    ) -> str:
        # OpenClaw can store the transcript under a custom sessionFile.
        # A newer sibling is not evidence for this request.
        matches = []
        fallback = []
        for path in _transcripts(self.directory) or []:
            if self._changed_mtime(path) is None:
                continue
            recorded = read_session_id(path)
            if recorded and recorded == expected:
                matches.append(path)
            elif first_turn and (allow_generated or not recorded):
                fallback.append(path)
        candidates = matches or fallback
        return str(candidates[0]) if len(candidates) == 1 else ""

    def latest(self) -> str:
        """Fall back to a changed transcript when the gateway assigns a new ID."""
        candidates = (
            (mtime, str(path))
            for path in _transcripts(self.directory) or []
            if (mtime := self._changed_mtime(path)) is not None
        )
        return max(candidates, default=(0, ""))[1]
