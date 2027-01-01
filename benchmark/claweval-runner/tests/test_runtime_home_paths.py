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

"""Regression tests for home-directory expansion in runtime path helpers."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ce_runner import runtime_paths as rp

RELATIVE_HOMES = (".", "..", "relative", "relative/home", "C:relative", "nested/..")


def _set_home(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for key in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", value)


def test_valid_home_requires_an_absolute_path() -> None:
    for value in ("/", "/abs/home", "/tmp/home with space", "/tmp/home-dir"):
        assert rp._valid_home(value), value
    for value in ("", "   ", ".", "..", "relative", "relative/home", "C:relative", "~/home", "/abs\nhome", "/abs\x85home"):
        assert not rp._valid_home(value), value


def test_windows_unc_home_requires_complete_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rp.os, "name", "nt")
    for value in ("\\\\server\\share", "\\\\server\\share\\", "C:\\Users\\fixture"):
        assert rp._valid_home(value), value
    for value in ("\\\\server", "\\\\server\\", "\\\\", "\\\\\\share"):
        assert not rp._valid_home(value), value


def test_normalize_rejects_relative_home_expansion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for home in RELATIVE_HOMES:
        _set_home(monkeypatch, home)
        for raw in ("~/trace.jsonl", "~/nested/out.json", "~/./trace.jsonl"):
            with pytest.raises(ValueError, match="home directory"):
                rp.normalize_runtime_file_path(raw, label="--output")


def test_validate_runtime_file_path_rejects_relative_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    existing = tmp_path / "session.jsonl"
    existing.write_text("{}\n", encoding="utf-8")
    for home in RELATIVE_HOMES:
        _set_home(monkeypatch, home)
        for must_exist in (False, True):
            with pytest.raises(ValueError, match="home directory"):
                rp.validate_runtime_file_path("~/session.jsonl", label="--session", must_exist=must_exist)
            with pytest.raises(ValueError, match="home directory"):
                rp.validate_runtime_file_path("~/missing.jsonl", label="--session", must_exist=must_exist)


def test_validate_output_file_path_rejects_relative_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "input.jsonl"
    source.write_text("{}\n", encoding="utf-8")
    for home in RELATIVE_HOMES:
        _set_home(monkeypatch, home)
        for raw in ("~/output.jsonl", "~/nested/output.jsonl"):
            with pytest.raises(ValueError, match="home directory"):
                rp.validate_output_file_path(raw, source, label="--output")


def test_relative_home_cannot_alias_a_working_directory_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "input.jsonl"
    source.write_text("{}\n", encoding="utf-8")
    _set_home(monkeypatch, ".")
    with pytest.raises(ValueError, match="home directory"):
        rp.validate_output_file_path("~/input.jsonl", source, label="--output")
    with pytest.raises(ValueError, match="home directory"):
        rp.normalize_runtime_file_path("~/input.jsonl", label="--output")


def test_absolute_home_still_expands_for_every_helper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home dir"
    home.mkdir()
    _set_home(monkeypatch, str(home))
    for raw, expected in (
        ("~/trace.jsonl", home / "trace.jsonl"),
        ("~/nested/out.json", home / "nested" / "out.json"),
        ("~/ spaced.jsonl", home / " spaced.jsonl"),
    ):
        assert rp.normalize_runtime_file_path(raw, label="--output") == str(expected)
        assert rp.validate_runtime_file_path(raw, label="--output", must_exist=False) == expected
        assert rp.validate_output_file_path(raw, tmp_path / "source.jsonl", label="--output") == expected


def test_absolute_home_accepts_existing_and_missing_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _set_home(monkeypatch, str(home))
    existing = home / "existing.jsonl"
    existing.write_text("[]\n", encoding="utf-8")
    assert rp.validate_runtime_file_path("~/existing.jsonl", label="--session") == existing
    assert rp.validate_runtime_file_path("~/new.jsonl", label="--output", must_exist=False) == home / "new.jsonl"
    with pytest.raises(ValueError, match="not found"):
        rp.validate_runtime_file_path("~/new.jsonl", label="--session")


def test_literal_tilde_and_relative_paths_remain_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    _set_home(monkeypatch, str(home))
    assert rp.normalize_runtime_file_path("./~/t.jsonl", label="--output") == str(tmp_path / "~" / "t.jsonl")
    for raw in ("trace.jsonl", "nested/out.json", " spaced.jsonl "):
        assert rp.normalize_runtime_file_path(raw, label="--output") == raw


def test_blank_and_control_home_values_are_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for value in ("", "   ", "/tmp/bad\x85home", "/tmp/bad\nhome"):
        _set_home(monkeypatch, value)
        assert not rp._has_available_home()
        with pytest.raises(ValueError, match="home directory"):
            rp.normalize_runtime_file_path("~/trace.jsonl", label="--session")


def test_home_directory_targets_are_still_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _set_home(monkeypatch, str(home))
    for raw in ("~", "~/", "~/."):
        with pytest.raises(ValueError, match="directory"):
            rp.normalize_runtime_file_path(raw, label="--output")


def test_expanded_home_with_trailing_separator_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _set_home(monkeypatch, str(home))
    for raw in ("~/", "~/nested/"):
        with pytest.raises(ValueError, match="directory"):
            rp.normalize_runtime_file_path(raw, label="--output")


@pytest.mark.skipif(os.name == "nt", reason="pwd lookup is POSIX-only")
def test_named_user_home_must_be_absolute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pwd

    for pw_dir in ("relative-home", ".", ""):
        monkeypatch.setattr(pwd, "getpwnam", lambda name, value=pw_dir: SimpleNamespace(pw_dir=value))
        assert not rp._has_available_home("~fixture/x")
        with pytest.raises(ValueError, match="home directory"):
            rp.normalize_runtime_file_path("~fixture/x", label="--output")


@pytest.mark.skipif(os.name == "nt", reason="pwd lookup is POSIX-only")
def test_named_user_home_accepts_absolute_pw_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import pwd

    home = tmp_path / "fixture-home"
    home.mkdir()
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_dir=str(home)))
    assert rp._has_available_home("~fixture/x")
    assert rp.normalize_runtime_file_path("~fixture/x", label="--output") == str(home / "x")


def test_existing_cwd_file_is_not_accepted_through_relative_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "session.jsonl"
    existing.write_text("{}\n", encoding="utf-8")
    for home in RELATIVE_HOMES:
        _set_home(monkeypatch, home)
        with pytest.raises(ValueError, match="home directory"):
            rp.validate_runtime_file_path("~/session.jsonl", label="--session", must_exist=True)
        assert existing.read_text(encoding="utf-8") == "{}\n"


def test_absolute_home_output_alias_is_still_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _set_home(monkeypatch, str(home))
    source = home / "trace.jsonl"
    source.write_text("[]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="overwrite input"):
        rp.validate_output_file_path("~/trace.jsonl", source, label="--output")
    assert source.read_text(encoding="utf-8") == "[]\n"
