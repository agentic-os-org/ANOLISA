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

"""Regression tests for read-only OpenClaw workspace cleanup."""

from __future__ import annotations

import stat
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents.openclaw.adapter import clean_openclaw_workspace_root


def test_clean_workspace_removes_readonly_tree_and_stray_file(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    pack_dir = workspace / "repo" / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    idx = pack_dir / "pack-stale.idx"
    idx.write_text("stale", encoding="utf-8")
    idx.chmod(0o444)
    if sys.platform != "win32":
        pack_dir.chmod(0o555)
    clean_openclaw_workspace_root(workspace)
    assert not workspace.exists()

    stray = tmp_path / "stray-readonly"
    stray.write_text("ro", encoding="utf-8")
    stray.chmod(0o444)
    clean_openclaw_workspace_root(stray)
    assert not stray.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 0o000 directory semantics")
def test_clean_workspace_removes_nested_locked_dirs_and_preserves_symlink_target(tmp_path: Path) -> None:
    inner = tmp_path / "workspace" / "outer" / "inner"
    inner.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    outside.chmod(0o444)
    expected_mode = stat.S_IMODE(outside.stat().st_mode)
    (inner / "ext").symlink_to(outside)
    (inner / "a.txt").write_text("locked", encoding="utf-8")
    (inner / "a.txt").chmod(0o444)
    inner.chmod(0o000)
    inner.parent.chmod(0o000)
    try:
        clean_openclaw_workspace_root(tmp_path / "workspace")
        assert not (tmp_path / "workspace").exists()
        assert outside.read_text(encoding="utf-8") == "keep"
        assert stat.S_IMODE(outside.stat().st_mode) == expected_mode
    finally:
        outside.chmod(0o644)


def test_clean_workspace_stops_when_chmod_cannot_repair(tmp_path: Path) -> None:
    nested = tmp_path / "unrepairable" / "repo" / "file.txt"
    nested.parent.mkdir(parents=True)
    nested.write_text("x", encoding="utf-8")
    nested.chmod(0o444)
    try:
        with (
            patch("swe_runner.agents.openclaw.adapter.os.chmod", side_effect=PermissionError("denied")),
            patch(
                "swe_runner.agents.openclaw.adapter.shutil.rmtree",
                side_effect=lambda _p, onexc: onexc(lambda _x: None, str(nested), PermissionError("denied")),
            ) as mock_rmtree,
        ):
            clean_openclaw_workspace_root(tmp_path / "unrepairable")
        assert mock_rmtree.call_count == 1
    finally:
        nested.chmod(0o644)
