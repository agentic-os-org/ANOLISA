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

import json
import os
from pathlib import Path

import pytest

from swe_runner.agents.openclaw.config import load_openclaw_config, resolve_openclaw_config_path_from_env
from swe_runner.common.dataset_registry import expand_home_path
from swe_runner.common.path_validation import resolve_io_path


@pytest.mark.skipif(os.name != "nt", reason="Windows ~user expansion")
@pytest.mark.parametrize("raw", ["~alice", "~alice/foo", "~alice\\foo"])
def test_windows_tilde_user_paths_anchor_to_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.chdir(tmp_path)
    expected = tmp_path / Path(raw)
    assert expand_home_path(raw) == expected
    assert resolve_io_path(raw, label="x") == expected


@pytest.mark.skipif(os.name != "nt", reason="Windows literal ~user config")
def test_windows_openclaw_config_reads_literal_tilde_user_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    literal = tmp_path / "~alice" / "openclaw.json"
    literal.parent.mkdir()
    literal.write_text(json.dumps({"gateway": {"port": 18789}}), encoding="utf-8")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "~alice/openclaw.json")
    assert resolve_openclaw_config_path_from_env() == literal
    assert load_openclaw_config() == {"gateway": {"port": 18789}}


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
        assert expand_home_path(raw) == home / "foo"
        assert resolve_io_path(raw, label="x") == home / "foo"


@pytest.mark.skipif(os.name == "nt", reason="POSIX backslash literal")
def test_posix_tilde_backslash_anchors_to_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    expected = tmp_path / "~\\foo"
    assert expand_home_path("~\\foo") == expected
    assert resolve_io_path("~\\foo", label="x") == expected


@pytest.mark.skipif(os.name == "nt", reason="POSIX passwd lookup")
def test_posix_unknown_tilde_user_still_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    raw = "~this-user-should-not-exist-xyz/foo"
    with pytest.raises(ValueError):
        expand_home_path(raw)
    with pytest.raises(ValueError):
        resolve_io_path(raw, label="x")
