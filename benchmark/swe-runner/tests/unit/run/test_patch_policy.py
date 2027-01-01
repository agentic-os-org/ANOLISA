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

from __future__ import annotations

import subprocess
from pathlib import Path

from swe_runner.run.workspace.git import cached_diff
from swe_runner.run.workspace.patch_policy import (
    PATCH_DIFF_EXCLUDE_PATHSPECS,
    REPO_EXCLUDE_RULES,
    clean_model_patch_diff,
)


def test_policy_keeps_repo_exclude_and_diff_pathspec_rules_in_one_place() -> None:
    assert ".openclaw/" in REPO_EXCLUDE_RULES
    assert "AGENTS.md" in REPO_EXCLUDE_RULES
    assert ":(exclude,glob).openclaw/**" in PATCH_DIFF_EXCLUDE_PATHSPECS
    assert ":(exclude,glob)AGENTS.md" in PATCH_DIFF_EXCLUDE_PATHSPECS


def test_every_root_anchored_exclude_also_applies_at_nested_depth() -> None:
    patterns = [spec.removeprefix(":(exclude,glob)") for spec in PATCH_DIFF_EXCLUDE_PATHSPECS]
    assert all(spec.startswith(":(exclude,glob)") for spec in PATCH_DIFF_EXCLUDE_PATHSPECS)
    assert len(patterns) == len(set(patterns))
    missing = [pattern for pattern in patterns if not pattern.startswith("**/") and f"**/{pattern}" not in patterns]
    assert missing == []


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def test_cached_diff_excludes_nested_policy_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    kept = "pkg/src/app.py"
    excluded = [
        "pkg/tests/test_app.py",
        "pkg/test/test_helper.py",
        "pkg/foo.patch",
        "pkg/build/lib/out.py",
        "pkg/pyproject.toml",
        "pkg/Makefile",
        "pkg/docs/guide.txt",
        "pkg/requirements.txt",
        "tests/test_root.py",
        "pyproject.toml",
    ]
    for rel in [kept, *excluded]:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("content\n", encoding="utf-8")
    _git(repo, "add", "-A")

    raw = cached_diff(repo, pathspecs=PATCH_DIFF_EXCLUDE_PATHSPECS)

    assert f"diff --git a/{kept} b/{kept}" in raw
    for rel in excluded:
        assert f"diff --git a/{rel} b/{rel}" not in raw


def test_clean_model_patch_diff_returns_none_for_empty_or_filtered_diff() -> None:
    assert clean_model_patch_diff("") is None
    assert (
        clean_model_patch_diff(
            "diff --git a/asset.bin b/asset.bin\n"
            "index 111..222 100644\n"
            "Binary files a/asset.bin and b/asset.bin differ\n"
        )
        is None
    )


def test_clean_model_patch_diff_strips_binary_only_sections_and_keeps_text_sections() -> None:
    cleaned = clean_model_patch_diff(
        "diff --git a/asset.bin b/asset.bin\n"
        "index 111..222 100644\n"
        "Binary files a/asset.bin and b/asset.bin differ\n"
        "diff --git a/foo.py b/foo.py\n"
        "index 111..222 100644\n"
        "--- a/foo.py\n"
        "+++ b/foo.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new"
    )

    assert cleaned is not None
    assert cleaned.endswith("\n")
    assert "asset.bin" not in cleaned
    assert "diff --git a/foo.py b/foo.py" in cleaned
    assert "+new" in cleaned


def test_clean_model_patch_diff_drops_new_root_helper_scripts_only() -> None:
    cleaned = clean_model_patch_diff(
        "diff --git a/test_fix.py b/test_fix.py\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/test_fix.py\n"
        "@@ -0,0 +1 @@\n"
        "+print('temporary')\n"
        "diff --git a/pkg/test_fix.py b/pkg/test_fix.py\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/pkg/test_fix.py\n"
        "@@ -0,0 +1 @@\n"
        "+print('project file')\n"
    )

    assert cleaned is not None
    assert "diff --git a/test_fix.py b/test_fix.py" not in cleaned
    assert "diff --git a/pkg/test_fix.py b/pkg/test_fix.py" in cleaned


def test_clean_model_patch_diff_strips_quoted_new_root_helper_scripts() -> None:
    cleaned = clean_model_patch_diff(
        'diff --git "a/test_fix.py" "b/test_fix.py"\n'
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        '+++ "b/test_fix.py"\n'
        "@@ -0,0 +1 @@\n"
        "+print('temporary')\n"
        'diff --git "a/pkg/test_fix.py" "b/pkg/test_fix.py"\n'
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        '+++ "b/pkg/test_fix.py"\n'
        "@@ -0,0 +1 @@\n"
        "+print('project file')\n"
    )

    assert cleaned is not None
    assert 'diff --git "a/test_fix.py" "b/test_fix.py"' not in cleaned
    assert 'diff --git "a/pkg/test_fix.py" "b/pkg/test_fix.py"' in cleaned


def test_clean_model_patch_diff_keeps_quoted_tracked_root_helper() -> None:
    patch = (
        'diff --git "a/test_fix.py" "b/test_fix.py"\n'
        "index 1111111..2222222 100644\n"
        '--- "a/test_fix.py"\n'
        '+++ "b/test_fix.py"\n'
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )

    assert clean_model_patch_diff(patch) == patch
