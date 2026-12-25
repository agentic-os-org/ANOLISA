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

"""Regression tests for depth-independent patch exclusion pathspecs."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from swe_runner.run.workspace.git import get_git_revision
from swe_runner.run.workspace.patch_policy import REPO_EXCLUDE_RULES
from swe_runner.run.workspace.patches import extract_patch

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.*?) b/", re.MULTILINE)

NESTED_EXCLUDED_PATHS = (
    "sub/test/foo.py",
    "sub/tests/foo.py",
    "sub/testing/foo.py",
    "sub/test_helpers.py",
    "sub/conftest.py",
    "sub/docs/usage.rst",
    "sub/foo.patch",
    "sub/foo.diff",
    "sub/foo.log",
    "sub/requirements-dev.txt",
    "sub/pyproject.toml",
    "sub/build/generated.py",
    "sub/dist/bundle.js",
    "sub/htmlcov/index.html",
    "sub/.coverage",
    "sub/.openclaw/state.json",
    "sub/.runner/state.json",
    "sub/.local/state.json",
    "sub/foo.pyo",
    "sub/AGENTS.md",
    "sub/setup.py",
    "sub/Makefile",
    "sub/Dockerfile",
    "sub/package.json",
    "sub/foo.rej",
    "sub/foo.orig",
    "sub/foo.tmp",
    "sub/README.md",
    "sub/doc/guide.md",
    "sub/foo.pyc",
    "sub/foo.mo",
    "sub/foo.db",
    "sub/foo.sqlite",
    "sub/foo.sqlite3",
    "sub/pkg.egg-info/PKG-INFO",
    "sub/node_modules/pkg/index.js",
    "sub/.pytest_cache/state",
    "a/b/c/test/foo.py",
    "a/b/c/foo.patch",
)

ROOT_EXCLUDED_PATHS = (
    "tests/foo.py",
    "test/foo.py",
    "foo.patch",
    "foo.log",
    "requirements-dev.txt",
    "build/generated.py",
    ".runner/state.json",
    "foo.pyo",
    "foo.pyc",
    "locale.mo",
    "history.db",
    "history.sqlite",
    "history.sqlite3",
    "pkg.egg-info/PKG-INFO",
    "__pycache__/x.pyc",
    "build/lib/x.py",
    "setup.py",
    "Makefile",
    "Dockerfile",
    "package.json",
    "foo.rej",
    "foo.orig",
    "foo.tmp",
    "README.md",
    "docs/guide.md",
    "node_modules/pkg/index.js",
    ".pytest_cache/state",
)

KEPT_SOURCE_PATHS = (
    "sub/patches.py",
    "sub/logging_config.py",
    "sub/contest.py",
    "sub/testdata/foo.py",
    "sub/build_tools.py",
    "sub/foo.patch.py",
)


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-m", "initial")
    revision = get_git_revision(repo)
    assert revision is not None
    return revision


def _write(repo: Path, rel_path: str, content: str = "generated\n") -> None:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _changed_paths(repo: Path, base_revision: str) -> list[str]:
    patch = extract_patch(work_dir=repo, base_revision=base_revision)
    if patch is None:
        return []
    return sorted(_DIFF_HEADER_RE.findall(patch))


@pytest.mark.parametrize("rel_path", NESTED_EXCLUDED_PATHS)
def test_nested_excluded_paths_do_not_leak_into_patch(tmp_path: Path, rel_path: str) -> None:
    base_revision = _init_repo(tmp_path)
    _write(tmp_path, rel_path)
    (tmp_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    assert _changed_paths(tmp_path, base_revision) == ["app.py"]


def test_nested_excluded_paths_only_produce_no_patch(tmp_path: Path) -> None:
    base_revision = _init_repo(tmp_path)
    for rel_path in NESTED_EXCLUDED_PATHS:
        _write(tmp_path, rel_path)

    assert extract_patch(work_dir=tmp_path, base_revision=base_revision) is None


def test_root_excluded_paths_still_do_not_leak_into_patch(tmp_path: Path) -> None:
    base_revision = _init_repo(tmp_path)
    for rel_path in ROOT_EXCLUDED_PATHS:
        _write(tmp_path, rel_path)
    (tmp_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    assert _changed_paths(tmp_path, base_revision) == ["app.py"]


def test_source_files_with_similar_names_are_kept(tmp_path: Path) -> None:
    base_revision = _init_repo(tmp_path)
    for rel_path in KEPT_SOURCE_PATHS:
        _write(tmp_path, rel_path)

    assert _changed_paths(tmp_path, base_revision) == sorted(KEPT_SOURCE_PATHS)


def test_repo_exclude_rules_are_covered_at_root_and_nested(tmp_path: Path) -> None:
    base_revision = _init_repo(tmp_path)
    samples = {
        ".openclaw/": ".openclaw/state.json",
        ".runner/": ".runner/state.json",
        "AGENTS.md": "AGENTS.md",
        ".local/": ".local/state.json",
        "**/__pycache__/": "pkg/__pycache__/mod.cpython-312.pyc",
        "*.pyc": "pkg/mod.pyc",
        "*.pyo": "pkg/mod.pyo",
        "*.egg-info/": "pkg/mod.egg-info/PKG-INFO",
        "build/": "pkg/build/generated.py",
        "**/build/lib/": "pkg/build/lib/generated.py",
        "*.mo": "pkg/locale.mo",
        "*.db": "pkg/history.db",
        "*.sqlite": "pkg/history.sqlite",
        "*.sqlite3": "pkg/history.sqlite3",
    }
    assert set(samples) == {rule for rule in REPO_EXCLUDE_RULES if not rule.startswith("#")}
    for sample in samples.values():
        root_sample = sample.removeprefix("pkg/")
        _write(tmp_path, root_sample)
        _write(tmp_path, f"pkg/{root_sample}")
    (tmp_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    assert _changed_paths(tmp_path, base_revision) == ["app.py"]
