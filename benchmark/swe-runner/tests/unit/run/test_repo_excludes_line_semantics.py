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

"""Regression tests for Git line and pattern semantics in ``.git/info/exclude``."""

from __future__ import annotations

from pathlib import Path

import pytest

from swe_runner.run.workspace.patch_policy import REPO_EXCLUDE_RULES
from swe_runner.run.workspace.repo_excludes import install_repo_exclude_rules


def _exclude_path(repo: Path) -> Path:
    path = repo / ".git" / "info" / "exclude"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@pytest.mark.parametrize(
    "existing",
    [
        b" *.pyc\n",
        b"*.pyc\t\n",
        b"*.pyc\r*.pyo\r",
        b"*.pyc\x0b\n",
        b"*.pyc\x0c\n",
        b"*.pyc\x1c\n",
        b"*.pyc\r\r\n",
        b"*.pyc\\ \n",
        b"*.pyo\n\xef\xbb\xbf*.pyc\n",
    ],
    ids=[
        "leading-space",
        "trailing-tab",
        "bare-cr",
        "vertical-tab",
        "form-feed",
        "record-sep",
        "double-cr",
        "escaped-space",
        "bom-not-first",
    ],
)
def test_non_matching_existing_line_does_not_suppress_rule(tmp_path: Path, existing: bytes) -> None:
    exclude = _exclude_path(tmp_path)
    exclude.write_bytes(existing)

    install_repo_exclude_rules(tmp_path, instance_id="inst")

    lines = exclude.read_bytes().split(b"\n")
    for rule in REPO_EXCLUDE_RULES:
        assert rule.encode("utf-8") in lines, rule
    assert existing in exclude.read_bytes()


@pytest.mark.parametrize(
    "existing",
    [
        b"*.pyc\n",
        b"*.pyc\r\n",
        b"*.pyc\r",
        b"*.pyc\n*.pyo\n",
        b"*.pyc   \n",
    ],
    ids=["lf", "crlf", "bare-cr", "multiple", "trailing-space"],
)
def test_matching_existing_lines_keep_installer_idempotent(tmp_path: Path, existing: bytes) -> None:
    exclude = _exclude_path(tmp_path)
    exclude.write_bytes(existing)

    install_repo_exclude_rules(tmp_path, instance_id="inst")
    first = exclude.read_bytes()
    install_repo_exclude_rules(tmp_path, instance_id="inst")

    assert exclude.read_bytes() == first
    assert first.count(b"*.pyc") == 1
    assert b"\n*.pyc\n" not in first


def test_bom_existing_rule_is_not_duplicated(tmp_path: Path) -> None:
    exclude = _exclude_path(tmp_path)
    exclude.write_bytes(b"\xef\xbb\xbf*.pyc\n")
    install_repo_exclude_rules(tmp_path, instance_id="inst")
    assert exclude.read_bytes().count(b"*.pyc") == 1
    for rule in REPO_EXCLUDE_RULES:
        if rule != "*.pyc":
            assert rule.encode("utf-8") in exclude.read_bytes().split(b"\n")


def test_nul_terminated_existing_rule_is_not_duplicated(tmp_path: Path) -> None:
    exclude = _exclude_path(tmp_path)
    exclude.write_bytes(b"*.pyc\x00junk\n")
    install_repo_exclude_rules(tmp_path, instance_id="inst")
    assert exclude.read_bytes().count(b"*.pyc") == 1
    for rule in REPO_EXCLUDE_RULES:
        if rule != "*.pyc":
            assert rule.encode("utf-8") in exclude.read_bytes().split(b"\n")
