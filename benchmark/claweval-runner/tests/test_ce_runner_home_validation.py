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

"""Regression tests for relative home directories in ce_runner path helpers."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ce_runner import _common, infra, skill_generator, worker_paths


@pytest.mark.parametrize("home_value", [".", "relative-home", "\\\\server"])
def test_relative_or_incomplete_home_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home_value: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", home_value)
    monkeypatch.setenv("USERPROFILE", home_value)
    monkeypatch.delenv("HOMEPATH", raising=False)
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    cwd_config = tmp_path / ".openclaw" / "openclaw.json"
    cwd_config.parent.mkdir()
    cwd_config.write_text("{}", encoding="utf-8")

    assert not worker_paths.has_available_home("~")
    assert not _common._has_available_home("~")
    assert not skill_generator._has_available_home("~")

    with pytest.raises(ValueError, match="home directory"):
        worker_paths.expand_worker_path("~/openclaw.json", label="cfg")
    with pytest.raises(ValueError, match="home directory"):
        worker_paths.resolve_openclaw_config_target()
    with pytest.raises(ValueError, match="home directory"):
        _common._expand_common_path("~/.openclaw/openclaw.json", label="OPENCLAW_CONFIG")
    with pytest.raises(ValueError, match="home directory"):
        _common._resolve_openclaw_config_path()
    with pytest.raises(ValueError, match="home directory"):
        infra._resolve_config_path()
    with pytest.raises(ValueError, match="home directory"):
        skill_generator._expand_openclaw_path("~/.openclaw", label="state")
    assert cwd_config.read_text(encoding="utf-8") == "{}"


def test_absolute_home_still_expands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("HOMEPATH", raising=False)
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)

    assert worker_paths.has_available_home("~")
    assert _common._has_available_home("~")
    assert skill_generator._has_available_home("~")
    assert worker_paths.expand_worker_path("~/openclaw.json", label="cfg") == home / "openclaw.json"
    assert Path(_common._expand_common_path("~/.openclaw/openclaw.json", label="cfg")) == home / ".openclaw" / "openclaw.json"
    assert skill_generator._expand_openclaw_path("~/.openclaw", label="state") == home / ".openclaw"


@pytest.mark.skipif(os.name != "nt", reason="Windows UNC home layout")
def test_windows_complete_unc_home_stays_usable(monkeypatch: pytest.MonkeyPatch) -> None:
    unc_home = "\\\\server\\share"
    monkeypatch.setenv("USERPROFILE", unc_home)
    monkeypatch.delenv("HOMEPATH", raising=False)
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOME", raising=False)

    assert worker_paths.has_available_home("~")
    assert _common._has_available_home("~")
    assert skill_generator._has_available_home("~")


@pytest.mark.skipif(os.name != "nt", reason="Windows HOMEPATH/HOMEDRIVE layout")
def test_windows_homepath_with_drive_stays_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    drive, homepath = os.path.splitdrive(str(home))
    assert drive and homepath
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv("USERPROFILE", raising=False)
    monkeypatch.setenv("HOMEDRIVE", drive)
    monkeypatch.setenv("HOMEPATH", homepath)

    assert worker_paths.has_available_home("~")
    assert _common._has_available_home("~")
    assert skill_generator._has_available_home("~")
    assert worker_paths.expand_worker_path("~/openclaw.json", label="cfg") == home / "openclaw.json"
