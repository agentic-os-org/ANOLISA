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

"""Unit tests for repo exclude destination helper validation."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from swe_runner.run.workspace import repo_excludes


def test_lstat_or_none_returns_none_for_missing_path(tmp_path: Path) -> None:
    assert repo_excludes._lstat_or_none(tmp_path / "missing") is None


def test_lstat_or_none_returns_entry_for_existing_path(tmp_path: Path) -> None:
    path = tmp_path / "file.txt"
    path.write_text("data", encoding="utf-8")
    entry = repo_excludes._lstat_or_none(path)
    assert entry is not None
    assert stat.S_ISREG(entry.st_mode)


def test_lstat_or_none_wraps_os_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_lstat(path: object) -> object:
        raise OSError("denied")

    monkeypatch.setattr(repo_excludes.os, "lstat", broken_lstat)
    with pytest.raises(ValueError, match="Cannot inspect path component"):
        repo_excludes._lstat_or_none(tmp_path / "file")


def test_git_directory_returns_directory_for_plain_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git" / "info").mkdir(parents=True)
    assert repo_excludes._git_directory(repo, instance_id="inst") == repo / ".git"


def test_git_directory_skips_regular_git_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
    assert repo_excludes._git_directory(repo, instance_id="inst") is None


def test_git_directory_skips_missing_entry(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert repo_excludes._git_directory(repo, instance_id="inst") is None


def test_git_info_directory_accepts_regular_directory(tmp_path: Path) -> None:
    git_dir = tmp_path / "repo" / ".git"
    info = git_dir / "info"
    info.mkdir(parents=True)
    assert repo_excludes._git_info_directory(git_dir) == info


def test_git_info_directory_accepts_missing_directory(tmp_path: Path) -> None:
    git_dir = tmp_path / "repo" / ".git"
    git_dir.mkdir(parents=True)
    assert repo_excludes._git_info_directory(git_dir) == git_dir / "info"


def test_existing_exclude_entry_returns_none_when_missing(tmp_path: Path) -> None:
    assert repo_excludes._existing_exclude_entry(tmp_path / "exclude") is None


def test_existing_exclude_entry_returns_regular_entry(tmp_path: Path) -> None:
    path = tmp_path / "exclude"
    path.write_text("rule\n", encoding="utf-8")
    entry = repo_excludes._existing_exclude_entry(path)
    assert entry is not None
    assert stat.S_ISREG(entry.st_mode)


def test_existing_exclude_entry_rejects_non_regular_file(tmp_path: Path) -> None:
    path = tmp_path / "exclude"
    path.mkdir()
    with pytest.raises(ValueError, match="must be a regular file"):
        repo_excludes._existing_exclude_entry(path)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO support")
def test_existing_exclude_entry_rejects_fifo(tmp_path: Path) -> None:
    path = tmp_path / "exclude"
    os.mkfifo(path)
    with pytest.raises(ValueError, match="must be a regular file"):
        repo_excludes._existing_exclude_entry(path)


def test_lstat_or_none_returns_none_for_multiple_missing_paths(tmp_path: Path) -> None:
    for name in ("a", "b", "nested/c"):
        assert repo_excludes._lstat_or_none(tmp_path / name) is None


def test_git_directory_returns_directory_for_multiple_plain_checkouts(tmp_path: Path) -> None:
    for name in ("one", "two", "three"):
        repo = tmp_path / name
        (repo / ".git" / "info").mkdir(parents=True)
        assert repo_excludes._git_directory(repo, instance_id="inst") == repo / ".git"


def test_git_directory_skips_multiple_git_file_pointers(tmp_path: Path) -> None:
    for name in ("one", "two", "three"):
        repo = tmp_path / name
        repo.mkdir()
        (repo / ".git").write_text(f"gitdir: /elsewhere/{name}\n", encoding="utf-8")
        assert repo_excludes._git_directory(repo, instance_id="inst") is None


def test_git_info_directory_accepts_missing_for_multiple_repos(tmp_path: Path) -> None:
    for name in ("one", "two", "three"):
        git_dir = tmp_path / name / ".git"
        git_dir.mkdir(parents=True)
        assert repo_excludes._git_info_directory(git_dir) == git_dir / "info"


def test_existing_exclude_entry_returns_none_for_multiple_missing_paths(tmp_path: Path) -> None:
    for name in ("a", "b", "nested/c"):
        assert repo_excludes._existing_exclude_entry(tmp_path / name) is None


def test_existing_exclude_entry_accepts_multiple_regular_files(tmp_path: Path) -> None:
    for name in ("a", "b", "c"):
        path = tmp_path / name
        path.write_text("rule\n", encoding="utf-8")
        entry = repo_excludes._existing_exclude_entry(path)
        assert entry is not None
        assert stat.S_ISREG(entry.st_mode)


def test_existing_exclude_entry_rejects_multiple_directories(tmp_path: Path) -> None:
    for name in ("a", "b", "c"):
        path = tmp_path / name
        path.mkdir()
        with pytest.raises(ValueError, match="must be a regular file"):
            repo_excludes._existing_exclude_entry(path)


def test_lstat_or_none_wraps_errors_for_multiple_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_lstat(path: object) -> object:
        raise OSError("denied")

    monkeypatch.setattr(repo_excludes.os, "lstat", broken_lstat)
    for name in ("a", "b", "c"):
        with pytest.raises(ValueError, match="Cannot inspect path component"):
            repo_excludes._lstat_or_none(tmp_path / name)
