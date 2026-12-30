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

"""Unit tests verifying archive_session_alongside_trace() rejects linked sessions dirs."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from ce_runner.pipeline import archive_session_alongside_trace


def test_archive_session_rejects_symlinked_sessions_dir(tmp_path: Path) -> None:
    session = tmp_path / "sess.jsonl"
    session.write_text('{"type":"session"}\n', encoding="utf-8")
    trace = tmp_path / "traces" / "T001.jsonl"
    trace.parent.mkdir()
    trace.write_text("{}\n", encoding="utf-8")
    sessions_dir = trace.parent / "sessions"
    sessions_dir.mkdir()

    real_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self == sessions_dir:
            return True
        return real_is_symlink(self)

    with patch.object(Path, "is_symlink", fake_is_symlink):
        archived = archive_session_alongside_trace(str(session), str(trace))

    assert archived == ""
    assert not (sessions_dir / "T001.session.jsonl").exists()
