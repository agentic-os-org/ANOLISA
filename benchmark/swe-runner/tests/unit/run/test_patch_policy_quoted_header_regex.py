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

"""Regression tests for the quoted diff-header pattern in patch_policy."""

from __future__ import annotations

import warnings
from pathlib import Path

from swe_runner.run.workspace import patch_policy
from swe_runner.run.workspace.patch_policy import (
    _QUOTED_DIFF_HEADER_RE,
    _extract_new_or_relocated_dest_path,
)

SOURCE_PATH = Path(patch_policy.__file__)


def test_module_source_compiles_without_syntax_warnings() -> None:
    source = SOURCE_PATH.read_text(encoding="utf-8")
    with warnings.catch_warnings():
        warnings.simplefilter("error", SyntaxWarning)
        compile(source, str(SOURCE_PATH), "exec")


def test_quoted_diff_header_is_a_raw_pattern_with_trailing_whitespace_anchor() -> None:
    pattern = _QUOTED_DIFF_HEADER_RE.pattern
    assert pattern.startswith("^diff --git ")
    assert pattern.endswith(r"\s*$")
    assert "\\s" in pattern


def test_quoted_diff_header_matches_quoted_paths_and_trailing_tabs() -> None:
    match = _QUOTED_DIFF_HEADER_RE.match('diff --git "a/pkg/app.py" "b/pkg/app.py"\t ')
    assert match is not None
    assert match.group(1) == "pkg/app.py"
    assert match.group(2) == "pkg/app.py"


def test_quoted_diff_header_rejects_unquoted_and_extra_trailing_tokens() -> None:
    assert _QUOTED_DIFF_HEADER_RE.match("diff --git a/pkg/app.py b/pkg/app.py") is None
    assert _QUOTED_DIFF_HEADER_RE.match('diff --git "a/pkg/app.py" "b/pkg/app.py" extra') is None


def test_new_quoted_file_header_still_yields_destination_path() -> None:
    header_lines = [
        'diff --git "a/pkg/new file.py" "b/pkg/new file.py"',
        "new file mode 100644",
        "index 0000000..1111111",
        "--- /dev/null",
        '+++ "b/pkg/new file.py"',
    ]
    assert _extract_new_or_relocated_dest_path(header_lines) == "pkg/new file.py"
