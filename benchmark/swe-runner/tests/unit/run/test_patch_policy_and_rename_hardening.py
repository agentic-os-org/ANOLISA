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

import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.common.commands import CommandResult
from swe_runner.run.workspace.git import cached_diff, get_git_revision, stage_all
from swe_runner.run.workspace.patch_policy import clean_model_patch_diff
from swe_runner.run.workspace.patches import extract_patch

_VALID_FOO_DIFF = (
    "diff --git a/foo.py b/foo.py\n"
    "index 1111111..2222222 100644\n"
    "--- a/foo.py\n"
    "+++ b/foo.py\n"
    "@@ -1 +1 @@\n"
    "-old = 1\n"
    "+new = 2\n"
)


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo(repo: Path, files: dict[str, str] | None = None) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test User")
    initial_files = files or {"foo.py": "old = 1\n"}
    for rel_path, content in initial_files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-m", "initial")
    revision = get_git_revision(repo)
    assert revision is not None
    return revision


# ---------------------------------------------------------------------------
# cached_diff() config propagation & real git rename / copy / prefix tests
# ---------------------------------------------------------------------------


def test_cached_diff_propagates_prefix_and_rename_config_without_changing_args(tmp_path: Path) -> None:
    captured_args: list[tuple[str, ...]] = []
    captured_config: list[tuple[tuple[str, str], ...]] = []

    def fake_run_git(args: list[str], **kwargs: object) -> CommandResult:
        captured_args.append(tuple(args))
        config = kwargs.get("config", ())
        assert isinstance(config, tuple)
        captured_config.append(config)
        return CommandResult(args=("git", *args), returncode=0, stdout="ok\n", stderr="")

    with patch("swe_runner.run.workspace.git.run_git", side_effect=fake_run_git):
        result = cached_diff(tmp_path, base_revision="abc123", pathspecs=(":(exclude)tests/**",))

    assert result == "ok\n"
    assert captured_args == [
        (
            "diff",
            "--cached",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "abc123",
            "--",
            ".",
            ":(exclude)tests/**",
        )
    ]
    config_map = dict(captured_config[0])
    assert config_map["core.quotepath"] == "off"
    assert config_map["diff.noprefix"] == "false"
    assert config_map["diff.mnemonicPrefix"] == "false"
    assert config_map["diff.srcPrefix"] == "a/"
    assert config_map["diff.dstPrefix"] == "b/"
    assert config_map["diff.renames"] == "false"
    assert config_map["diff.submodule"] == "short"


def test_cached_diff_expands_pure_rename_under_diff_renames_true(tmp_path: Path) -> None:
    base_rev = _init_repo(tmp_path, {"old_mod.py": "alpha = 1\nbeta = 2\ngamma = 3\n"})
    _run_git(tmp_path, "config", "diff.renames", "true")
    (tmp_path / "old_mod.py").rename(tmp_path / "new_mod.py")
    stage_all(tmp_path)

    raw_git = _run_git(tmp_path, "diff", "--cached", base_rev).stdout
    assert "rename from old_mod.py" in raw_git
    assert "rename to new_mod.py" in raw_git

    diff = cached_diff(tmp_path, base_revision=base_rev)
    assert "rename from" not in diff
    assert "rename to" not in diff
    assert "diff --git a/old_mod.py b/old_mod.py" in diff
    assert "deleted file mode 100644" in diff
    assert "--- a/old_mod.py" in diff
    assert "+++ /dev/null" in diff
    assert "-alpha = 1" in diff
    assert "diff --git a/new_mod.py b/new_mod.py" in diff
    assert "new file mode 100644" in diff
    assert "--- /dev/null" in diff
    assert "+++ b/new_mod.py" in diff
    assert "+alpha = 1" in diff


def test_cached_diff_expands_rename_and_edit_under_diff_renames_true(tmp_path: Path) -> None:
    original = "".join(f"line_{idx} = {idx}\n" for idx in range(20))
    base_rev = _init_repo(tmp_path, {"old_mod.py": original})
    _run_git(tmp_path, "config", "diff.renames", "true")
    (tmp_path / "old_mod.py").unlink()
    (tmp_path / "new_mod.py").write_text(original + "line_20 = 20\n", encoding="utf-8")
    stage_all(tmp_path)

    raw_git = _run_git(tmp_path, "diff", "--cached", base_rev).stdout
    assert "rename from old_mod.py" in raw_git

    diff = cached_diff(tmp_path, base_revision=base_rev)
    assert "rename from" not in diff
    assert "rename to" not in diff
    assert "deleted file mode 100644" in diff
    assert "new file mode 100644" in diff
    assert "-line_0 = 0" in diff
    assert "+line_20 = 20" in diff


def test_cached_diff_expands_copy_under_diff_renames_copies(tmp_path: Path) -> None:
    content = "".join(f"const_{idx} = {idx}\n" for idx in range(15))
    base_rev = _init_repo(tmp_path, {"src_mod.py": content})
    _run_git(tmp_path, "config", "diff.renames", "copies")
    # ``diff.renames=copies`` detects copies from files modified in the same diff.
    (tmp_path / "src_mod.py").write_text(content + "const_15 = 15\n", encoding="utf-8")
    (tmp_path / "copied_mod.py").write_text(content, encoding="utf-8")
    stage_all(tmp_path)

    raw_git = _run_git(tmp_path, "diff", "--cached", base_rev).stdout
    assert "copy from src_mod.py" in raw_git
    assert "copy to copied_mod.py" in raw_git

    diff = cached_diff(tmp_path, base_revision=base_rev)
    assert "copy from" not in diff
    assert "copy to" not in diff
    assert "diff --git a/copied_mod.py b/copied_mod.py" in diff
    assert "new file mode 100644" in diff
    assert "--- /dev/null" in diff
    assert "+++ b/copied_mod.py" in diff
    assert "+const_0 = 0" in diff


def _git_version() -> tuple[int, int]:
    output = subprocess.run(["git", "--version"], capture_output=True, text=True, check=True).stdout
    match = re.search(r"(\d+)\.(\d+)", output)
    if not match:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2)))


def test_cached_diff_overrides_custom_src_and_dst_prefixes(tmp_path: Path) -> None:
    base_rev = _init_repo(tmp_path, {"foo.py": "old = 1\n"})
    _run_git(tmp_path, "config", "diff.srcPrefix", "src/")
    _run_git(tmp_path, "config", "diff.dstPrefix", "dst/")
    (tmp_path / "foo.py").write_text("new = 2\n", encoding="utf-8")
    stage_all(tmp_path)

    raw_git = _run_git(tmp_path, "diff", "--cached", base_rev).stdout
    if _git_version() >= (2, 41):
        # ``diff.srcPrefix`` / ``diff.dstPrefix`` were added in Git 2.41.
        assert "diff --git src/foo.py dst/foo.py" in raw_git

    diff = cached_diff(tmp_path, base_revision=base_rev)
    assert "diff --git a/foo.py b/foo.py" in diff
    assert "--- a/foo.py" in diff
    assert "+++ b/foo.py" in diff
    assert "src/foo.py" not in diff
    assert "dst/foo.py" not in diff


def test_extract_patch_overrides_combined_hostile_diff_configs(tmp_path: Path) -> None:
    content = "".join(f"item_{idx} = {idx}\n" for idx in range(10))
    base_rev = _init_repo(tmp_path, {"alpha.py": content, "foo.py": "old = 1\n"})
    _run_git(tmp_path, "config", "diff.noprefix", "true")
    _run_git(tmp_path, "config", "diff.mnemonicPrefix", "true")
    _run_git(tmp_path, "config", "diff.srcPrefix", "src/")
    _run_git(tmp_path, "config", "diff.dstPrefix", "dst/")
    _run_git(tmp_path, "config", "diff.renames", "copies")

    (tmp_path / "alpha.py").rename(tmp_path / "beta.py")
    (tmp_path / "repro.py").write_text(content, encoding="utf-8")
    (tmp_path / "foo.py").write_text("new = 2\n", encoding="utf-8")

    result = extract_patch(work_dir=tmp_path, base_revision=base_rev)
    assert result is not None
    assert "diff --git a/foo.py b/foo.py" in result
    assert "diff --git a/alpha.py b/alpha.py" in result
    assert "diff --git a/beta.py b/beta.py" in result
    assert "rename from" not in result
    assert "copy from" not in result
    assert "repro.py" not in result
    assert "src/foo.py" not in result
    assert "dst/foo.py" not in result


# ---------------------------------------------------------------------------
# GIT binary patch stripping & false-positive resistance
# ---------------------------------------------------------------------------


def test_clean_strips_git_binary_patch_literal_section_and_keeps_text() -> None:
    binary_section = (
        "diff --git a/asset.bin b/asset.bin\n"
        "new file mode 100644\n"
        "index 0000000000000000000000000000000000000000..e69de29bb2d1d6434b8b29ae775ad8c2e48c5391\n"
        "GIT binary patch\n"
        "literal 12\n"
        "TcmZQzU|<0R00004000040RR91\n"
        "\n"
        "literal 0\n"
        "HcmV?d00001\n"
        "\n"
    )
    cleaned = clean_model_patch_diff(binary_section + _VALID_FOO_DIFF)
    assert cleaned == _VALID_FOO_DIFF


def test_clean_strips_git_binary_patch_delta_section_and_returns_none_when_only_binary() -> None:
    delta_only = (
        "diff --git a/asset.bin b/asset.bin\n"
        "index 1111111111111111111111111111111111111111..2222222222222222222222222222222222222222 100644\n"
        "GIT binary patch\n"
        "delta 10\n"
        "RcmZQzU|<0R000040RR91\n"
        "\n"
        "delta 10\n"
        "RcmZQzU|<0R000040RR91\n"
        "\n"
    )
    assert clean_model_patch_diff(delta_only) is None


def test_clean_preserves_text_diff_containing_git_binary_patch_in_hunk_body() -> None:
    text_diff_mentioning_binary = (
        "diff --git a/parser.py b/parser.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/parser.py\n"
        "+++ b/parser.py\n"
        "@@ -1,3 +1,6 @@\n"
        " GIT binary patch\n"
        "-Binary files a/x and b/x differ\n"
        "+GIT binary patch\n"
        "+literal 12\n"
        '+MARKER = "GIT binary patch"\n'
    )
    cleaned = clean_model_patch_diff(text_diff_mentioning_binary)
    assert cleaned == text_diff_mentioning_binary


def test_clean_strips_real_git_diff_binary_output(tmp_path: Path) -> None:
    base_rev = _init_repo(tmp_path, {"foo.py": "old = 1\n"})
    (tmp_path / "payload.bin").write_bytes(bytes(range(256)))
    (tmp_path / "foo.py").write_text("new = 2\n", encoding="utf-8")
    stage_all(tmp_path)

    raw_binary_diff = _run_git(tmp_path, "diff", "--cached", "--binary", base_rev).stdout
    assert "GIT binary patch" in raw_binary_diff

    cleaned = clean_model_patch_diff(raw_binary_diff)
    assert cleaned is not None
    assert "GIT binary patch" not in cleaned
    assert "payload.bin" not in cleaned
    assert "diff --git a/foo.py b/foo.py" in cleaned
    assert "+new = 2" in cleaned


# ---------------------------------------------------------------------------
# Gitlink (mode 160000 / Subproject commit) stripping & false-positive resistance
# ---------------------------------------------------------------------------


def test_clean_strips_new_gitlink_mode_160000_section() -> None:
    new_gitlink = (
        "diff --git a/vendor/sub b/vendor/sub\n"
        "new file mode 160000\n"
        "index 0000000..e69de29\n"
        "--- /dev/null\n"
        "+++ b/vendor/sub\n"
        "@@ -0,0 +1 @@\n"
        "+Subproject commit e69de29bb2d1d6434b8b29ae775ad8c2e48c5391\n"
    )
    assert clean_model_patch_diff(new_gitlink) is None
    assert clean_model_patch_diff(new_gitlink + _VALID_FOO_DIFF) == _VALID_FOO_DIFF


def test_clean_strips_deleted_gitlink_mode_160000_section() -> None:
    deleted_gitlink = (
        "diff --git a/vendor/sub b/vendor/sub\n"
        "deleted file mode 160000\n"
        "index e69de29..0000000\n"
        "--- a/vendor/sub\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-Subproject commit e69de29bb2d1d6434b8b29ae775ad8c2e48c5391\n"
    )
    assert clean_model_patch_diff(deleted_gitlink) is None
    assert clean_model_patch_diff(_VALID_FOO_DIFF + deleted_gitlink) == _VALID_FOO_DIFF


def test_clean_strips_modified_gitlink_index_160000_section() -> None:
    modified_gitlink = (
        "diff --git a/vendor/sub b/vendor/sub\n"
        "index 1111111..2222222 160000\n"
        "--- a/vendor/sub\n"
        "+++ b/vendor/sub\n"
        "@@ -1 +1 @@\n"
        "-Subproject commit 1111111111111111111111111111111111111111\n"
        "+Subproject commit 2222222222222222222222222222222222222222\n"
    )
    assert clean_model_patch_diff(modified_gitlink) is None
    assert clean_model_patch_diff(modified_gitlink + _VALID_FOO_DIFF) == _VALID_FOO_DIFF


def test_clean_strips_mode_transition_old_or_new_mode_160000() -> None:
    old_gitlink = (
        "diff --git a/sub b/sub\n"
        "old mode 160000\n"
        "new mode 100644\n"
        "index 1111111..2222222\n"
        "--- a/sub\n"
        "+++ b/sub\n"
        "@@ -1 +1 @@\n"
        "-Subproject commit 1111111111111111111111111111111111111111\n"
        "+plain text\n"
    )
    new_gitlink = (
        "diff --git a/sub2 b/sub2\n"
        "old mode 100644\n"
        "new mode 160000\n"
        "index 1111111..2222222\n"
        "--- a/sub2\n"
        "+++ b/sub2\n"
        "@@ -1 +1 @@\n"
        "-plain text\n"
        "+Subproject commit 2222222222222222222222222222222222222222\n"
    )
    assert clean_model_patch_diff(old_gitlink + new_gitlink + _VALID_FOO_DIFF) == _VALID_FOO_DIFF


def test_clean_strips_minimal_subproject_commit_hunk_without_mode_header() -> None:
    minimal_gitlink = (
        "diff --git a/vendor/sub b/vendor/sub\n"
        "--- a/vendor/sub\n"
        "+++ b/vendor/sub\n"
        "@@ -1 +1 @@\n"
        "-Subproject commit 1111111111111111111111111111111111111111\n"
        "+Subproject commit 2222222222222222222222222222222222222222-dirty\n"
    )
    assert clean_model_patch_diff(minimal_gitlink) is None
    assert clean_model_patch_diff(minimal_gitlink + _VALID_FOO_DIFF) == _VALID_FOO_DIFF


def test_clean_preserves_text_diff_mentioning_gitlink_and_subproject_commit_in_hunk() -> None:
    # 1) Regular tracked source file mentioning mode 160000 and Subproject commit
    source_diff = (
        "diff --git a/git_parser.py b/git_parser.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/git_parser.py\n"
        "+++ b/git_parser.py\n"
        "@@ -1,2 +1,5 @@\n"
        " def parse():\n"
        "+    new file mode 160000\n"
        "+    index 1111111..2222222 160000\n"
        "+Subproject commit 1111111111111111111111111111111111111111\n"
        "     return True\n"
    )
    # 2) Regular new text file (mode 100644) whose single line looks like Subproject commit
    fixture_diff = (
        "diff --git a/pkg/sample.txt b/pkg/sample.txt\n"
        "new file mode 100644\n"
        "index 0000000..1234567\n"
        "--- /dev/null\n"
        "+++ b/pkg/sample.txt\n"
        "@@ -0,0 +1 @@\n"
        "+Subproject commit 1111111111111111111111111111111111111111\n"
    )
    # 3) Minimal multi-line text diff without mode/index header containing Subproject commit
    minimal_text_diff = (
        "diff --git a/notes.txt b/notes.txt\n"
        "--- a/notes.txt\n"
        "+++ b/notes.txt\n"
        "@@ -1,2 +1,3 @@\n"
        " header\n"
        "+Subproject commit 1111111111111111111111111111111111111111\n"
        " footer\n"
    )
    combined = source_diff + fixture_diff + minimal_text_diff
    assert clean_model_patch_diff(combined) == combined


def test_extract_patch_strips_real_nested_git_repo_gitlink(tmp_path: Path) -> None:
    base_rev = _init_repo(tmp_path, {"foo.py": "old = 1\n"})
    nested = tmp_path / "nested_sub"
    _init_repo(nested, {"inner.py": "x = 1\n"})
    (tmp_path / "foo.py").write_text("new = 2\n", encoding="utf-8")

    result = extract_patch(work_dir=tmp_path, base_revision=base_rev)
    assert result is not None
    assert "nested_sub" not in result
    assert "160000" not in result
    assert "Subproject commit" not in result
    assert "diff --git a/foo.py b/foo.py" in result
    assert "+new = 2" in result


@pytest.mark.parametrize("display", ["short", "log", "diff"])
def test_extract_patch_ignores_nested_repository_under_submodule_display(tmp_path: Path, display: str) -> None:
    base_rev = _init_repo(tmp_path, {"foo.py": "old = 1\n"})
    _init_repo(tmp_path / "bundle", {"other.py": "unrelated = 1\n"})
    _run_git(tmp_path, "config", "diff.submodule", display)

    assert extract_patch(work_dir=tmp_path, base_revision=base_rev) is None

    # A source edit in the outer project must still be captured without the
    # nested repository's gitlink or its files leaking into the prediction.
    (tmp_path / "foo.py").write_text("new = 2\n", encoding="utf-8")
    patch = extract_patch(work_dir=tmp_path, base_revision=base_rev)
    assert patch is not None
    assert "diff --git a/foo.py b/foo.py" in patch
    assert "+new = 2" in patch
    assert "bundle" not in patch
    assert "160000" not in patch
    assert "Subproject commit" not in patch


def test_extract_patch_ignores_nested_repository_with_submodule_diff(tmp_path: Path) -> None:
    """A top-level diff.submodule=diff config must not inline nested files."""
    base_rev = _init_repo(tmp_path, {"foo.py": "old = 1\n"})
    _init_repo(tmp_path / "bundle", {"other.py": "unrelated = 1\n"})
    _run_git(tmp_path, "config", "diff.submodule", "diff")

    patch = extract_patch(work_dir=tmp_path, base_revision=base_rev)
    assert patch is None


# ---------------------------------------------------------------------------
# Root-helper stripping hardening (copy to / rename to / --- /dev/null)
# ---------------------------------------------------------------------------


def test_clean_strips_root_helper_created_via_copy_to() -> None:
    copied_with_hunk = (
        "diff --git a/pkg/app.py b/repro.py\n"
        "similarity index 90%\n"
        "copy from pkg/app.py\n"
        "copy to repro.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/pkg/app.py\n"
        "+++ b/repro.py\n"
        "@@ -1 +1,2 @@\n"
        " x = 1\n"
        "+print(x)\n"
    )
    copied_identical = (
        "diff --git a/pkg/app.py b/debug.py\n"
        "similarity index 100%\n"
        "copy from pkg/app.py\n"
        "copy to debug.py\n"
    )
    cleaned = clean_model_patch_diff(copied_with_hunk + copied_identical + _VALID_FOO_DIFF)
    assert cleaned == _VALID_FOO_DIFF


def test_clean_strips_root_helper_created_via_rename_to() -> None:
    renamed_with_hunk = (
        "diff --git a/pkg/tmp.py b/verify_fix.py\n"
        "similarity index 85%\n"
        "rename from pkg/tmp.py\n"
        "rename to verify_fix.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/pkg/tmp.py\n"
        "+++ b/verify_fix.py\n"
        "@@ -1 +1 @@\n"
        "-a = 1\n"
        "+a = 2\n"
    )
    renamed_identical = (
        "diff --git a/pkg/tmp2.py b/test_local.py\n"
        "similarity index 100%\n"
        "rename from pkg/tmp2.py\n"
        "rename to test_local.py\n"
    )
    cleaned = clean_model_patch_diff(renamed_with_hunk + renamed_identical + _VALID_FOO_DIFF)
    assert cleaned == _VALID_FOO_DIFF


def test_clean_strips_root_helper_created_via_dev_null_without_new_file_mode() -> None:
    dev_null_helper = (
        "diff --git a/repro.py b/repro.py\n"
        "--- /dev/null\n"
        "+++ b/repro.py\n"
        "@@ -0,0 +1 @@\n"
        "+print('repro')\n"
    )
    empty_new_helper = (
        "diff --git a/verify_empty.py b/verify_empty.py\n"
        "new file mode 100644\n"
        "index 0000000..e69de29\n"
    )
    assert clean_model_patch_diff(dev_null_helper + empty_new_helper) is None
    assert clean_model_patch_diff(dev_null_helper + empty_new_helper + _VALID_FOO_DIFF) == _VALID_FOO_DIFF


def test_clean_preserves_tracked_root_helper_edit_deletion_and_rename_to_package_path() -> None:
    # 1) Tracked root helper edited in place, even with misleading hunk lines
    tracked_edit = (
        "diff --git a/run_test.py b/run_test.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/run_test.py\n"
        "+++ b/run_test.py\n"
        "@@ -1 +1,5 @@\n"
        " print('existing')\n"
        "+new file mode 100644\n"
        "+--- /dev/null\n"
        "+copy to run_test.py\n"
        "+rename to run_test.py\n"
    )
    # 2) Tracked root helper deleted
    tracked_delete = (
        "diff --git a/repro.py b/repro.py\n"
        "deleted file mode 100644\n"
        "index 1111111..0000000\n"
        "--- a/repro.py\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-print('obsolete')\n"
    )
    # 3) Root helper renamed into a real package path
    renamed_to_pkg = (
        "diff --git a/run_test.py b/pkg/runner.py\n"
        "similarity index 100%\n"
        "rename from run_test.py\n"
        "rename to pkg/runner.py\n"
    )
    # 4) File copied into a subdirectory (not root-level)
    copied_to_subdir = (
        "diff --git a/foo.py b/pkg/repro.py\n"
        "similarity index 100%\n"
        "copy from foo.py\n"
        "copy to pkg/repro.py\n"
    )
    combined = tracked_edit + tracked_delete + renamed_to_pkg + copied_to_subdir
    assert clean_model_patch_diff(combined) == combined


# ---------------------------------------------------------------------------
# Trailing newline canonicalization & end-to-end GNU patch -p1 round-trip
# ---------------------------------------------------------------------------


def test_clean_trailing_newline_and_whitespace_canonicalization() -> None:
    assert clean_model_patch_diff("   \n\t\n") is None

    no_trailing_nl = _VALID_FOO_DIFF.rstrip("\n")
    cleaned = clean_model_patch_diff(no_trailing_nl)
    assert cleaned == _VALID_FOO_DIFF
    assert cleaned.endswith("\n")
    assert not cleaned.endswith("\n\n")

    trailing_stripped = (
        _VALID_FOO_DIFF
        + "diff --git a/repro.py b/repro.py\n"
        + "--- /dev/null\n"
        + "+++ b/repro.py\n"
        + "@@ -0,0 +1 @@\n"
        + "+print('tmp')"
    )
    assert clean_model_patch_diff(trailing_stripped) == _VALID_FOO_DIFF


@pytest.fixture
def gnu_patch() -> str:
    # macOS ships a non-GNU patch and Homebrew installs GNU patch as gpatch.
    for name in ("patch", "gpatch"):
        binary = shutil.which(name)
        if binary is None:
            continue
        version = subprocess.run([binary, "--version"], capture_output=True, timeout=5)
        if version.returncode == 0 and version.stdout.startswith(b"GNU patch "):
            return binary
    pytest.skip("GNU patch not available as patch or gpatch on PATH")


def test_end_to_end_extract_patch_applies_cleanly_with_gnu_patch_p1(tmp_path: Path, gnu_patch: str) -> None:
    repo = tmp_path / "work"
    pure_move_content = "".join(f"pure_{idx} = {idx}\n" for idx in range(12))
    move_edit_content = "".join(f"edit_{idx} = {idx}\n" for idx in range(12))
    template_content = "".join(f"tmpl_{idx} = {idx}\n" for idx in range(12))
    base_rev = _init_repo(
        repo,
        {
            "pure_move.py": pure_move_content,
            "move_edit.py": move_edit_content,
            "template.py": template_content,
            "app.py": "VERSION = 1\n",
        },
    )

    # Configure hostile user/repo git diff settings.
    _run_git(repo, "config", "diff.renames", "copies")
    _run_git(repo, "config", "diff.srcPrefix", "src/")
    _run_git(repo, "config", "diff.dstPrefix", "dst/")
    _run_git(repo, "config", "diff.noprefix", "true")
    _run_git(repo, "config", "diff.mnemonicPrefix", "true")

    # 1) Pure rename-only move
    (repo / "pure_move.py").rename(repo / "moved_only.py")
    # 2) Rename + edit
    (repo / "move_edit.py").unlink()
    (repo / "moved_and_edited.py").write_text(move_edit_content + "edit_12 = 12\n", encoding="utf-8")
    # 3) Copy from modified source (triggers ``copy from`` / ``copy to`` under ``diff.renames=copies``)
    (repo / "template.py").write_text(template_content + "tmpl_12 = 12\n", encoding="utf-8")
    (repo / "copied_module.py").write_text(template_content, encoding="utf-8")
    # 4) Binary file
    (repo / "payload.bin").write_bytes(b"\x00\x01\x02\x03\xffBINARY\x00")
    # 5) Nested git repository (gitlink 160000)
    _init_repo(repo / "nested_lib", {"lib.py": "LIB = True\n"})
    # 6) Ad-hoc root helper scripts
    (repo / "repro.py").write_text(template_content, encoding="utf-8")
    (repo / "verify_patch.py").write_text("print('check')\n", encoding="utf-8")
    # 7) Normal tracked source edit
    (repo / "app.py").write_text("VERSION = 2\n", encoding="utf-8")

    extracted = extract_patch(work_dir=repo, base_revision=base_rev)
    assert extracted is not None
    assert extracted.endswith("\n")
    assert "rename from" not in extracted
    assert "rename to" not in extracted
    assert "copy from" not in extracted
    assert "copy to" not in extracted
    assert "payload.bin" not in extracted
    assert "GIT binary patch" not in extracted
    assert "Binary files" not in extracted
    assert "nested_lib" not in extracted
    assert "Subproject commit" not in extracted
    assert "160000" not in extracted
    assert "repro.py" not in extracted
    assert "verify_patch.py" not in extracted
    assert "diff --git a/app.py b/app.py" in extracted

    # Apply to a clean checkout using real GNU `patch -p1`.
    clean_checkout = tmp_path / "clean"
    subprocess.run(["git", "clone", str(repo), str(clean_checkout)], capture_output=True, text=True, check=True)
    _run_git(clean_checkout, "checkout", base_rev)

    patch_file = tmp_path / "pred.patch"
    patch_file.write_text(extracted, encoding="utf-8", newline="\n")

    patch_proc = subprocess.run(
        [gnu_patch, "-p1", "--batch", "--forward", "-i", str(patch_file)],
        cwd=str(clean_checkout),
        capture_output=True,
        text=True,
        check=False,
    )
    assert patch_proc.returncode == 0, f"patch -p1 failed:\nstdout:\n{patch_proc.stdout}\nstderr:\n{patch_proc.stderr}"

    assert not (clean_checkout / "pure_move.py").exists()
    assert (clean_checkout / "moved_only.py").read_text(encoding="utf-8") == pure_move_content
    assert not (clean_checkout / "move_edit.py").exists()
    assert (clean_checkout / "moved_and_edited.py").read_text(encoding="utf-8") == move_edit_content + "edit_12 = 12\n"
    assert (clean_checkout / "template.py").read_text(encoding="utf-8") == template_content + "tmpl_12 = 12\n"
    assert (clean_checkout / "copied_module.py").read_text(encoding="utf-8") == template_content
    assert (clean_checkout / "app.py").read_text(encoding="utf-8") == "VERSION = 2\n"
    assert not (clean_checkout / "payload.bin").exists()
    assert not (clean_checkout / "nested_lib").exists()
    assert not (clean_checkout / "repro.py").exists()
    assert not (clean_checkout / "verify_patch.py").exists()


def test_extract_patch_with_unborn_nested_repo_applies_to_clean_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "work"
    base_rev = _init_repo(repo, {"app.py": "VERSION = 1\n"})
    nested = repo / "pkg" / "scratch"
    nested.mkdir(parents=True)
    _run_git(nested, "init")
    (repo / "app.py").write_text("VERSION = 2\n", encoding="utf-8")

    extracted = extract_patch(work_dir=repo, base_revision=base_rev)

    assert extracted is not None
    assert "diff --git a/app.py b/app.py" in extracted
    assert "pkg/scratch" not in extracted

    clean_checkout = tmp_path / "clean"
    subprocess.run(["git", "clone", str(repo), str(clean_checkout)], capture_output=True, text=True, check=True)
    _run_git(clean_checkout, "checkout", base_rev)
    patch_file = tmp_path / "pred.patch"
    patch_file.write_text(extracted, encoding="utf-8", newline="\n")
    _run_git(clean_checkout, "apply", str(patch_file))
    assert (clean_checkout / "app.py").read_text(encoding="utf-8") == "VERSION = 2\n"
