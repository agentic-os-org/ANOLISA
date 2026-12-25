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

"""Regression tests for nested repositories without a commit during patch extraction."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.run.workspace.git import get_git_revision
from swe_runner.run.workspace.patches import extract_patch


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    command = [
        "git", "-C", str(repo),
        "-c", "init.defaultBranch=main",
        "-c", "commit.gpgsign=false",
        "-c", "core.autocrlf=false",
        "-c", "user.email=test@example.com",
        "-c", "user.name=Test User",
        *args,
    ]
    return subprocess.run(command, capture_output=True, text=True, check=True)


def _init_repo(repo: Path, files: dict[str, str] | None = None) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")
    for rel_path, content in (files or {"app.py": "VALUE = 1\n"}).items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-m", "initial")
    revision = get_git_revision(repo)
    assert revision is not None
    return revision


def _init_nested_repo(path: Path, *, commit: bool) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _run_git(path, "init")
    if commit:
        (path / "inner.py").write_text("INNER = 1\n", encoding="utf-8")
        _run_git(path, "add", "-A")
        _run_git(path, "commit", "-m", "inner")


def _assert_app_patch(patch: str | None, path: str = "app.py") -> None:
    assert patch is not None
    assert f"diff --git a/{path} b/{path}" in patch
    assert "+VALUE = 2" in patch


def _assert_not_in_patch(patch: str, values: tuple[str, ...]) -> None:
    for value in values:
        assert value not in patch


@pytest.mark.parametrize(
    ("nested_path", "files", "edited"),
    [
        ("scratch", None, "app.py"),
        ("pkg/scratch", None, "app.py"),
        ("pkg/my scratch", None, "app.py"),
        ("scratch[1]", None, "app.py"),
        ("-scratch", None, "app.py"),
        ("scratch-测试", None, "app.py"),
        ("pkg/scratch", {"pkg/app.py": "VALUE = 1\n"}, "pkg/app.py"),
        ("scratch", None, None),
    ],
)
def test_unborn_nested_repo_does_not_discard_real_edits(
    tmp_path: Path, nested_path: str, files: dict[str, str] | None, edited: str | None
) -> None:
    base_revision = _init_repo(tmp_path, files)
    _init_nested_repo(tmp_path / nested_path, commit=False)
    if edited is None:
        (tmp_path / nested_path / "notes.txt").write_text("scratch\n", encoding="utf-8")
        assert extract_patch(work_dir=tmp_path, base_revision=base_revision) is None
        return
    (tmp_path / edited).write_text("VALUE = 2\n", encoding="utf-8")

    patch = extract_patch(work_dir=tmp_path, base_revision=base_revision)

    _assert_app_patch(patch, edited)
    assert nested_path not in patch


def test_mixed_committed_and_unborn_nested_repos_keep_real_edits(tmp_path: Path) -> None:
    base_revision = _init_repo(tmp_path)
    for nested_path in ("scratch", "pkg/scratch"):
        _init_nested_repo(tmp_path / nested_path, commit=False)
    _init_nested_repo(tmp_path / "vendor" / "sub", commit=True)
    (tmp_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    patch = extract_patch(work_dir=tmp_path, base_revision=base_revision)

    _assert_app_patch(patch)
    _assert_not_in_patch(patch, ("scratch", "vendor/sub", "Subproject commit"))


def test_unborn_nested_repo_with_ignored_files_keeps_real_edits(tmp_path: Path) -> None:
    base_revision = _init_repo(tmp_path, {"app.py": "VALUE = 1\n", ".gitignore": "ignored/\n*.log\n"})
    (tmp_path / ".git" / "info" / "exclude").write_text("excluded/\n", encoding="utf-8")
    _init_nested_repo(tmp_path / "scratch", commit=False)
    for rel_path in ("ignored/cache.txt", "excluded/secret.txt", "debug.log"):
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("ignored\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    patch = extract_patch(work_dir=tmp_path, base_revision=base_revision)

    _assert_app_patch(patch)
    _assert_not_in_patch(patch, ("scratch", "ignored/", "excluded/", "debug.log"))


def test_ignored_unborn_nested_repos_use_fallback_staging(tmp_path: Path) -> None:
    base_revision = _init_repo(tmp_path, {"app.py": "VALUE = 1\n", ".gitignore": "ignored/\n"})
    (tmp_path / ".git" / "info" / "exclude").write_text("excluded/\n", encoding="utf-8")
    _init_nested_repo(tmp_path / "ignored" / "scratch", commit=False)
    _init_nested_repo(tmp_path / "excluded" / "scratch", commit=False)
    (tmp_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    patch = extract_patch(work_dir=tmp_path, base_revision=base_revision)

    _assert_app_patch(patch)
    _assert_not_in_patch(patch, ("ignored/scratch", "excluded/scratch"))


@pytest.mark.parametrize("mode", ["broken", "unborn", "committed"])
def test_git_file_nested_repo_does_not_break_staging(tmp_path: Path, mode: str) -> None:
    repo = tmp_path / "repo"
    base_revision = _init_repo(repo)
    nested = repo / "nested"
    if mode == "broken":
        nested.mkdir()
        (nested / ".git").write_text("gitdir: ../missing-gitdir\n", encoding="utf-8")
    else:
        _run_git(tmp_path, "init", "--separate-git-dir", str(tmp_path / "nested-gitdir"), str(nested))
        if mode == "committed":
            (nested / "inner.py").write_text("INNER = 1\n", encoding="utf-8")
            _run_git(nested, "add", "-A")
            _run_git(nested, "commit", "-m", "inner")
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    patch = extract_patch(work_dir=repo, base_revision=base_revision)

    _assert_app_patch(patch)
    _assert_not_in_patch(patch, ("nested", "Subproject commit"))


def test_extract_patch_from_subdirectory_work_dir(tmp_path: Path) -> None:
    base_revision = _init_repo(tmp_path, {"sub/app.py": "VALUE = 1\n"})
    _init_nested_repo(tmp_path / "scratch", commit=False)
    (tmp_path / "sub" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    patch = extract_patch(work_dir=tmp_path / "sub", base_revision=base_revision)

    _assert_app_patch(patch, "sub/app.py")
    assert "scratch" not in patch


def test_permission_error_on_git_probe_does_not_propagate(tmp_path: Path) -> None:
    base_revision = _init_repo(tmp_path)
    _init_nested_repo(tmp_path / "scratch", commit=False)
    (tmp_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    with patch.object(Path, "exists", side_effect=PermissionError("denied")):
        result = extract_patch(work_dir=tmp_path, base_revision=base_revision)

    _assert_app_patch(result)
