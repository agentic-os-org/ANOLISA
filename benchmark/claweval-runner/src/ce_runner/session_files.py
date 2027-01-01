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
import math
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
    except (OSError, ValueError) as error:
        from ._common import log

        log(f"  [ERROR] Cannot inspect sessions in {directory}: {error}")
        return None


def _fingerprint(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.lstat()
    except (OSError, ValueError):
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


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"duplicate JSON field: {key!r}")
        fields[key] = value
    return fields


def read_session_id(path: Path) -> str:
    """Read only the OpenClaw header. Older transcripts start with messages."""
    try:
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if line.lstrip().startswith("{"):
                    header = json.loads(line, object_pairs_hook=_unique_fields)
                    if header.get("type") == "session":
                        value = header.get("id")
                        if isinstance(value, str):
                            return value
                    break
    except (OSError, ValueError, RecursionError):
        pass
    return ""


# Windows resolves device names even with an extension such as .jsonl.
_WINDOWS_DEVICES = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"{port}{digit}" for port in ("COM", "LPT") for digit in "123456789¹²³"),
}


def valid_session_id(session_id: object) -> bool:
    """Reject IDs that cannot name a direct <sessionId>.jsonl transcript."""
    return (
        isinstance(session_id, str)
        and bool(session_id)
        and session_id not in (".", "..")
        and session_id == session_id.strip()
        and session_id.isprintable()
        and not any(char in session_id for char in '/\\:<>\"|?*')
        and session_id.partition(".")[0].rstrip(" ").upper() not in _WINDOWS_DEVICES
        and not session_id.endswith(".trajectory")
    )


def _index_prefix(key: str) -> str:
    parts = key.split(":")
    return ":".join(parts[:3]) + ":" if len(parts) >= 3 else ""


def _index_state(directory: Path) -> dict[str, tuple[int | float, object]]:
    """Return usable sessions.json entries keyed by their index key."""
    try:
        with (directory / "sessions.json").open(encoding="utf-8-sig") as stream:
            index = json.load(stream, object_pairs_hook=_unique_fields)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(index, dict):
        return {}
    state = {}
    for key, entry in index.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        ts = entry.get("updatedAt")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            continue
        if isinstance(ts, float) and not math.isfinite(ts):
            continue
        if ts <= 0:
            continue
        if not _index_prefix(key):
            continue
        state[key] = (ts, entry.get("sessionId"))
    return state


def _index_entries(directory: Path) -> list[tuple[str, int | float, object]]:
    return [
        (_index_prefix(key), ts, sid)
        for key, (ts, sid) in _index_state(directory).items()
    ]


def _indexed_session_id(
    current: dict[str, tuple[int | float, object]],
    before: dict[str, tuple[int | float, object]] | None = None,
    key_prefix: str = "",
    *,
    after_ts: float = 0,
) -> tuple[bool, str]:
    """Return freshness and the unique newest matching ID, if any."""
    entries = []
    for key, (ts, sid) in current.items():
        if ts <= after_ts:
            continue
        if before is not None and before.get(key) == (ts, sid):
            continue
        if not isinstance(sid, str) or not valid_session_id(sid):
            continue
        entries.append((key, ts, sid))
    if not entries:
        return False, ""
    matching = [entry for entry in entries if entry[0].startswith(key_prefix)]
    if not matching:
        return True, ""
    if len({_index_prefix(key) for key, _, _ in matching}) != 1:
        return True, ""
    # Several index keys can name one session. Different IDs tied at
    # the latest timestamp cannot be distinguished by JSON key order.
    latest = max(ts for _, ts, _ in matching)
    ids = {sid for _, ts, sid in matching if ts == latest}
    return True, ids.pop() if len(ids) == 1 else ""


def _next_session_id(directory: Path, invalid_id: str) -> str:
    """Return the newest valid session ID when sessions.json names an invalid one."""
    if not isinstance(invalid_id, str):
        return ""
    entries = _index_entries(directory)
    invalid = [
        (ts, prefix)
        for prefix, ts, sid in entries
        if sid == invalid_id
    ]
    if not invalid:
        return ""
    prefix = max(invalid, key=lambda item: item[0])[1]
    candidates = [
        (ts, sid)
        for entry_prefix, ts, sid in entries
        if entry_prefix == prefix and isinstance(sid, str) and valid_session_id(sid)
    ]
    return max(candidates, default=(0, ""))[1]


class SessionSnapshot:
    """Compare transcripts against the agent directory before a request."""

    def __init__(self, directory: Path):
        self.directory = directory
        self._index_before = _index_state(directory)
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

    def _changed(self) -> list[tuple[Path, int, str]]:
        changed = []
        for path in _transcripts(self.directory) or []:
            mtime = self._changed_mtime(path)
            if mtime is not None:
                changed.append((path, mtime, read_session_id(path)))
        return changed

    def _direct(self, session_id: str) -> Path | None:
        if not valid_session_id(session_id):
            return None
        path = self.directory / f"{session_id}.jsonl"
        if path.parent != self.directory or path.name != f"{session_id}.jsonl":
            return None
        return path

    def by_id(self, session_id: str) -> str:
        """Prefer the reported ID only if its transcript actually changed."""
        path = self._direct(session_id)
        if path is None:
            session_id = _next_session_id(self.directory, session_id)
            path = self._direct(session_id)
            if path is None:
                return ""
        if self._changed_mtime(path) is not None:
            recorded = read_session_id(path)
            if not recorded or recorded == session_id:
                return str(path)
        matches = [
            candidate
            for candidate, _, recorded in self._changed()
            if recorded and recorded == session_id
        ]
        return str(matches[0]) if len(matches) == 1 else ""

    def cli_fallback(
        self, expected: str, *, allow_generated: bool, first_turn: bool
    ) -> str:
        # OpenClaw can store the transcript under a custom sessionFile.
        # A newer sibling is not evidence for this request.
        direct = self._direct(expected)
        if direct is None:
            return ""
        changed = self._changed()
        matches = [
            path
            for path, _, recorded in changed
            if recorded and recorded == expected
        ]
        if matches:
            return str(matches[0]) if len(matches) == 1 else ""
        if not first_turn:
            return ""
        if any(
            path == direct and recorded and recorded != expected
            for path, _, recorded in changed
        ):
            return ""
        fallback = [
            (path, recorded)
            for path, _, recorded in changed
            if allow_generated or not recorded
        ]
        if len({recorded for _, recorded in fallback if recorded}) > 1:
            return ""
        return str(fallback[0][0]) if len(fallback) == 1 else ""

    def latest_after(self, key_prefix: str, after_ts: float) -> str:
        """Poll only indexed transcripts newer than the request watermark."""
        _, expected = _indexed_session_id(
            _index_state(self.directory), key_prefix=key_prefix, after_ts=after_ts
        )
        return self.by_id(expected) if expected else ""

    def latest(self, key_prefix: str = "") -> str:
        """Fall back to a changed transcript when the gateway assigns a new ID."""
        current = _index_state(self.directory)
        has_fresh, expected = _indexed_session_id(
            current, self._index_before, key_prefix
        )
        if has_fresh and not expected:
            return ""
        if expected and not valid_session_id(expected):
            return ""
        changed = self._changed()
        if expected:
            if any(recorded and recorded != expected for _, _, recorded in changed):
                return ""
            matched = self.by_id(expected)
            if matched:
                return matched
            # An append can still identify a legacy custom transcript, but
            # the gateway may have rotated the index during this request.
            if len(changed) != 1:
                return ""
            path, _, recorded = changed[0]
            if recorded or not self._before or path not in self._before:
                return ""
            if path.stem != expected and any(
                sid == path.stem
                for index in (self._index_before, current)
                for _, sid in index.values()
            ):
                return ""
            return str(path)
        if len({recorded for _, _, recorded in changed if recorded}) > 1:
            return ""
        recorded = [
            (mtime, str(path))
            for path, mtime, session_id in changed
            if session_id
        ]
        candidates = recorded or [
            (mtime, str(path))
            for path, mtime, session_id in changed
            if not session_id
        ]
        return max(candidates, default=(0, ""))[1]
