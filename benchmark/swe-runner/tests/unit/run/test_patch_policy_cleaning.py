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

"""Regression tests for cleaning staged Git diffs."""

from __future__ import annotations

import pytest

from swe_runner.run.workspace import patch_policy as policy

clean = policy.clean_model_patch_diff


@pytest.mark.parametrize(
    ("quoted", "expected"),
    [
        (r'"caf\303\251\t\"a\"\\b.py"', 'café\t"a"\\b.py'),
        (r'"雪\012\377"', "雪\n\udcff"),
        (r'"\\144ebug.py"', r"\144ebug.py"),
        (r"\144ebug.py", r"\144ebug.py"),
    ],
)
def test_git_path_escapes_are_bytes_only_inside_quotes(quoted, expected):
    assert policy._unquote_git_path(quoted) == expected


@pytest.mark.parametrize(
    "header",
    [
        r'diff --git "a/\144ebug.py" "b/\144ebug.py"',
        r'diff --git "a/old\tname" b/debug.py',
        r'diff --git a/old name "b/verify_my\tfix.py"',
        "diff --git c/repro.py i/repro.py",
        "diff --git a/./repro.py b/./repro.py",
        "diff --git debug.py debug.py",
        'diff --git "verify_雪.py" "verify_雪.py"',
        "diff --git a/verify_ice cream.py b/verify_ice cream.py",
    ],
)
def test_empty_new_helper_uses_diff_header(header):
    assert clean(f"{header}\r\nnew file mode 100644\r\nindex 0000000..e69de29") is None


@pytest.mark.parametrize(
    ("header", "dest", "keep"),
    [
        (r'"a/\144ebug.py" "b/\144ebug.py"', r'"b/\144ebug.py"', False),
        ("a/./debug.py b/./debug.py", '"b/./debug.py"', False),
        ("c/debug.py i/debug.py", "i/debug.py", False),
        (r'"c/verify_a\tb.py" "i/verify_a\tb.py"', r'"i/verify_a\tb.py"', False),
        ('"verify_a\tb.py" "verify_a\tb.py"', '"verify_a\tb.py"\t', False),
        ('"a/debug.py\tmore" "b/debug.py\tmore"', '"b/debug.py\tmore"\t', True),
        ("c/i/debug.py i/i/debug.py", "i/i/debug.py", True),
        ("i/debug.py i/debug.py", "i/debug.py", True),
        ("./debug.py ./debug.py", "./debug.py", False),
        ("debug.py debug.py", "debug.py", False),
        ("b/debug.py b/debug.py", "b/debug.py", True),
        ("a/pkg/debug.py b/pkg/debug.py", "b/pkg/debug.py", True),
        (r'"a/verify_dir\057debug.py" "b/verify_dir\057debug.py"', r'"b/verify_dir\057debug.py"', True),
        ("a/verify_a b/other.py b/verify_a b/other.py", "b/verify_a b/other.py\t", True),
        ("a/verify_雪 day.py b/verify_雪 day.py", "b/verify_雪 day.py\t", False),
    ],
)
def test_new_file_uses_actual_destination(header, dest, keep):
    patch = f"diff --git {header}\n--- /dev/null\n+++ {dest}\n@@ -0,0 +1 @@\n+data\n"
    assert clean(patch) == (patch if keep else None)


@pytest.mark.parametrize("operation", ["copy", "rename"])
@pytest.mark.parametrize(
    ("dest", "keep"),
    [
        (r'"\162epro.py"', False),
        ('"././run_tests.py"', False),
        ("./pkg/verify_fix.py", True),
        ("debug.py ", True),
        ("debug.py\u2028notes", True),
        ("name\u2028new mode 160000", True),
        ("name\u2028GIT binary patch", True),
    ],
)
def test_relocated_destination(operation, dest, keep):
    target = '"b/' + dest[1:] if dest.startswith('"') else "b/" + dest
    patch = (
        f"diff --git a/source {target}\n"
        f"similarity index 100%\n{operation} from source\n{operation} to {dest}\n"
    )
    assert clean(patch) == (patch if keep else None)


@pytest.mark.parametrize(
    "name",
    ["debug.py ", "folder b/debug.py", "pkg/test_fix.py", "verify_ice cream.py "],
)
def test_empty_new_nonhelper_preserves_spaces(name):
    patch = f"diff --git a/{name} b/{name}\nnew file mode 100644\nindex 0000000..e69de29\n"
    assert clean(patch) == patch


TEXT = (
    "diff --git a/debug.py b/debug.py\n"
    "index 1111111..2222222 100644\n"
    "--- a/debug.py\n+++ b/debug.py\n@@ -1 +1 @@\n-old\n+new\n"
)
MODE = "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
BINARY = "diff --git a/pic b/pic\nBinary files a/pic and b/pic differ\n"
HELPER = "diff --git a/repro.py b/repro.py\nnew file mode 100644\nindex 0000000..e69de29\n"


@pytest.mark.parametrize("files", ["", "--- a/pic\n+++ b/pic\n"])
@pytest.mark.parametrize(
    "marker",
    [
        "Binary files a/pic and b/pic differ\n",
        "GIT binary patch\nliteral 0\nHcmV?d00001\n\n",
    ],
)
def test_binary_marker_with_or_without_file_headers(files, marker):
    patch = "diff --git a/pic b/pic\nold mode 100644\nnew mode 100755\n" + files + marker
    assert clean(TEXT + patch.replace("\n", "\r\n") + MODE) == TEXT + MODE
    assert clean(patch.rstrip("\n")) is None


def test_content_that_looks_like_patch_metadata_is_preserved():
    patch = (
        "diff --git a/file b/file\n--- a/file\n+++ b/file\n"
        "@@ -1,2 +1,6 @@\n"
        " diff --git a/context b/context\n"
        "-diff --git a/old b/old\n"
        "+diff --git a/repro.py b/repro.py\n"
        "+new file mode 100644\n"
        "+Binary files a/pic and b/pic differ\n"
        "+GIT binary patch\n"
        "+Subproject commit 1234567\n"
    )
    assert clean(BINARY + patch + HELPER) == patch


@pytest.mark.parametrize(
    "metadata",
    [
        "new file mode 160000",
        "deleted file mode 160000",
        "old mode 160000\nnew mode 100644",
        "old mode 100644\nnew mode 160000",
        "index 1234567..abcdef0 160000",
        "--- a/lib\n+++ b/lib\n@@ -1 +1 @@\n-Subproject commit 1234567\n+Subproject commit abcdef0-dirty",
        "--- /dev/null\n+++ b/lib\n@@ -0,0 +1 @@\n+Subproject commit 1234567",
        "--- a/lib\n+++ /dev/null\n@@ -1 +0,0 @@\n-Subproject commit 1234567",
    ],
)
def test_gitlink_sections(metadata):
    patch = ("diff --git a/lib b/lib\n" + metadata).replace("\n", "\r\n")
    assert clean(TEXT + patch) == TEXT


def test_header_only_sections_do_not_count_as_changes():
    empty = "diff --git a/empty b/empty\r\n\r\n"
    assert clean(empty + TEXT + empty) == TEXT
    assert clean(empty.rstrip()) is None


def test_preamble_only_survives_with_a_retained_change():
    preamble = " 1 file changed, 1 insertion(+)\n\n"
    assert clean(preamble + HELPER + TEXT) == preamble + TEXT
    assert clean(preamble + BINARY + HELPER) is None


@pytest.mark.parametrize("patch", ["", " \n\r\n", BINARY + HELPER])
def test_no_changes(patch):
    assert clean(patch) is None


@pytest.mark.parametrize("rule", [rule for rule in policy.REPO_EXCLUDE_RULES if not rule.startswith("#")])
def test_staged_tooling_files_have_recursive_exclusions(rule):
    # Ignore rules cannot protect tracked files or linked worktrees.
    pattern = rule.removeprefix("**/")
    if pattern.endswith("/"):
        pattern += "**"
    assert f":(exclude,glob)**/{pattern}" in policy.PATCH_DIFF_EXCLUDE_PATHSPECS


def test_root_pathspecs_have_recursive_siblings():
    globs = {spec.removeprefix(":(exclude,glob)") for spec in policy.PATCH_DIFF_EXCLUDE_PATHSPECS}
    for pattern in globs:
        if not pattern.startswith("**/"):
            assert "**/" + pattern in globs


def test_worktree_mnemonic_prefix_new_helper_is_stripped():
    patch = (
        "diff --git i/repro.py w/repro.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ w/repro.py\n"
        "@@ -0,0 +1 @@\n"
        "+data\n"
    )
    assert clean(patch) is None


def test_no_prefix_b_directory_is_not_a_root_helper():
    patch = (
        "diff --git b/verify_fix.py b/verify_fix.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/verify_fix.py\n"
        "@@ -0,0 +1 @@\n"
        "+data\n"
    )
    assert clean(patch) == patch


def test_no_prefix_root_helper_is_stripped():
    patch = (
        "diff --git verify_fix.py verify_fix.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ verify_fix.py\n"
        "@@ -0,0 +1 @@\n"
        "+data\n"
    )
    assert clean(patch) is None
