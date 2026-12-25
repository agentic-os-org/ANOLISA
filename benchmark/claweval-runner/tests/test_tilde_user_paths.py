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

"""Regression tests for literal ~user paths on Windows and ~\\ on POSIX."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import comparison_paths  # noqa: E402
import config_paths  # noqa: E402
import probe_paths  # noqa: E402
from ce_runner import grader_paths  # noqa: E402


@pytest.mark.skipif(os.name != "nt", reason="Windows ~user expansion")
@pytest.mark.parametrize("raw", ["~alice", "~alice/foo", "~alice\\foo"])
def test_windows_tilde_user_paths_anchor_to_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.chdir(tmp_path)
    expected = tmp_path / Path(raw)
    assert comparison_paths.expand_validated_path(raw, label="x") == expected
    assert config_paths.expand_config_path(raw, label="x") == expected
    assert probe_paths.expand_config_path(raw) == expected
    assert Path(grader_paths.normalize_grader_file_path(raw, label="x")) == expected


@pytest.mark.skipif(os.name != "nt", reason="Windows current-user tilde expansion")
def test_windows_current_user_tilde_still_expands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)
    for raw in ("~/foo", "~\\foo"):
        assert comparison_paths.expand_validated_path(raw, label="x") == home / "foo"
        assert config_paths.expand_config_path(raw, label="x") == home / "foo"
        assert probe_paths.expand_config_path(raw) == home / "foo"
        assert Path(grader_paths.normalize_grader_file_path(raw, label="x")) == home / "foo"


@pytest.mark.skipif(os.name == "nt", reason="POSIX backslash literal")
def test_posix_tilde_backslash_anchors_to_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    expected = tmp_path / "~\\foo"
    assert comparison_paths.expand_validated_path("~\\foo", label="x") == expected
    assert config_paths.expand_config_path("~\\foo", label="x") == expected
    assert probe_paths.expand_config_path("~\\foo") == expected
    assert Path(grader_paths.normalize_grader_file_path("~\\foo", label="x")) == expected


@pytest.mark.skipif(os.name == "nt", reason="POSIX passwd lookup")
def test_posix_unknown_tilde_user_still_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    raw = "~this-user-should-not-exist-xyz/foo"
    with pytest.raises(ValueError):
        comparison_paths.expand_validated_path(raw, label="x")
    with pytest.raises(ValueError):
        config_paths.expand_config_path(raw, label="x")
    with pytest.raises(ValueError):
        probe_paths.expand_config_path(raw)
    with pytest.raises(ValueError):
        grader_paths.normalize_grader_file_path(raw, label="x")
