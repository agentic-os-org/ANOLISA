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

"""Symlink and file-type validation for repo exclude installation."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from swe_runner.run.workspace.patch_policy import REPO_EXCLUDE_RULES
from swe_runner.run.workspace.repo_excludes import install_repo_exclude_rules


def _make_checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git" / "info").mkdir(parents=True)
    return repo


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_git_directory_symlink_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "info").mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="repo .git directory must not be a symlink"):
        install_repo_exclude_rules(repo, instance_id="inst")

    assert not (outside / "info" / "exclude").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_git_directory_symlink_does_not_modify_target(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    info = outside / "info"
    info.mkdir(parents=True)
    exclude = info / "exclude"
    exclude.write_text("existing\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError):
        install_repo_exclude_rules(repo, instance_id="inst")

    assert exclude.read_text(encoding="utf-8") == "existing\n"


def test_git_file_is_still_skipped(tmp_path: Path) -> None:
    repo = tmp_path / "worktree"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: /repo/.git/worktrees/wt\n", encoding="utf-8")

    install_repo_exclude_rules(repo, instance_id="inst")

    assert (repo / ".git").read_text(encoding="utf-8") == "gitdir: /repo/.git/worktrees/wt\n"


def test_missing_git_directory_is_skipped(tmp_path: Path) -> None:
    repo = tmp_path / "plain"
    repo.mkdir()

    install_repo_exclude_rules(repo, instance_id="inst")

    assert list(repo.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_info_directory_symlink_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    repo = tmp_path / "repo"
    git_dir = repo / ".git"
    git_dir.mkdir(parents=True)
    (git_dir / "info").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="git info directory must not be a symlink"):
        install_repo_exclude_rules(repo, instance_id="inst")

    assert list(outside.iterdir()) == []


def test_info_path_that_is_a_file_is_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "info").write_text("not a directory", encoding="utf-8")

    with pytest.raises(ValueError, match="git info path must be a directory"):
        install_repo_exclude_rules(repo, instance_id="inst")


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_existing_exclude_symlink_is_rejected(tmp_path: Path) -> None:
    repo = _make_checkout(tmp_path)
    target = tmp_path / "target.txt"
    target.write_text("keep\n", encoding="utf-8")
    exclude = repo / ".git" / "info" / "exclude"
    exclude.symlink_to(target)

    with pytest.raises(ValueError, match="git exclude file must not be a symlink"):
        install_repo_exclude_rules(repo, instance_id="inst")

    assert target.read_text(encoding="utf-8") == "keep\n"


def test_existing_exclude_directory_is_rejected(tmp_path: Path) -> None:
    repo = _make_checkout(tmp_path)
    exclude = repo / ".git" / "info" / "exclude"
    exclude.mkdir()

    with pytest.raises(ValueError, match="git exclude file must be a regular file"):
        install_repo_exclude_rules(repo, instance_id="inst")


def test_existing_exclude_hard_link_is_rejected(tmp_path: Path) -> None:
    repo = _make_checkout(tmp_path)
    other = tmp_path / "other.txt"
    other.write_text("shared\n", encoding="utf-8")
    exclude = repo / ".git" / "info" / "exclude"
    os.link(other, exclude)

    with pytest.raises(ValueError, match="git exclude file must not be a hard link"):
        install_repo_exclude_rules(repo, instance_id="inst")

    assert other.read_text(encoding="utf-8") == "shared\n"


def test_regular_exclude_is_still_updated(tmp_path: Path) -> None:
    repo = _make_checkout(tmp_path)
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text("existing-rule\n", encoding="utf-8")

    install_repo_exclude_rules(repo, instance_id="inst")

    text = exclude.read_text(encoding="utf-8")
    assert "existing-rule" in text
    for rule in REPO_EXCLUDE_RULES:
        assert rule in text
