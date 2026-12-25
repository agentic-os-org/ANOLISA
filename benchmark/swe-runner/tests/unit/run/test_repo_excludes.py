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

from pathlib import Path

import pytest

from swe_runner.run.workspace.patch_policy import REPO_EXCLUDE_RULES
from swe_runner.run.workspace.repo_excludes import install_repo_exclude_rules


def test_installs_expected_entries_into_info_exclude(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git" / "info").mkdir(parents=True)

    install_repo_exclude_rules(repo, instance_id="django__django-1")

    exclude = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    for pattern in REPO_EXCLUDE_RULES:
        assert pattern in exclude, f"expected {pattern!r} in exclude file"


def test_preserves_existing_entries_and_is_idempotent(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    info_dir = repo / ".git" / "info"
    info_dir.mkdir(parents=True)
    exclude_path = info_dir / "exclude"
    exclude_path.write_text("# existing user rule\nmy_private_notes.md\n", encoding="utf-8")

    install_repo_exclude_rules(repo, instance_id="inst")
    first = exclude_path.read_text(encoding="utf-8")
    install_repo_exclude_rules(repo, instance_id="inst")
    second = exclude_path.read_text(encoding="utf-8")

    assert first == second, "second call must be a no-op"
    assert "my_private_notes.md" in first
    assert "build/" in first


def test_skips_silently_when_not_a_git_repo(tmp_path: Path) -> None:
    repo = tmp_path / "not-a-repo"
    repo.mkdir()

    install_repo_exclude_rules(repo, instance_id="inst")

    assert not (repo / ".git").exists()


@pytest.mark.parametrize(
    "original",
    [b"# caf\xe9 user rule\n/my/notes\n", b"# caf\xe9 user rule"],
    ids=["trailing-newline", "no-trailing-newline"],
)
def test_preserves_non_utf8_existing_entries(tmp_path: Path, original: bytes) -> None:
    repo = tmp_path / "repo"
    info_dir = repo / ".git" / "info"
    info_dir.mkdir(parents=True)
    exclude_path = info_dir / "exclude"
    exclude_path.write_bytes(original)

    install_repo_exclude_rules(repo, instance_id="inst")

    data = exclude_path.read_bytes()
    assert data.startswith(original)
    lines = data.splitlines()
    assert all(pattern.encode("utf-8") in lines for pattern in REPO_EXCLUDE_RULES)
    install_repo_exclude_rules(repo, instance_id="inst")
    assert exclude_path.read_bytes() == data


@pytest.mark.parametrize(
    ("existing_line", "recognized"),
    [
        (b"*.pyo\n", True),
        (b"*.pyo\r\n", True),
        (b"*.pyo \n", True),
        (b"*.pyo\x00ignored\n", True),
        (b"*.pyo\t\n", False),
        (b"*.pyo\x1c\n", False),
        (b"*.pyo\\ \n", False),
    ],
    ids=[
        "plain",
        "crlf",
        "trailing-space",
        "nul-terminated",
        "trailing-tab",
        "control-char",
        "escaped-trailing-space",
    ],
)
def test_rule_matching_matches_git_line_handling(
    tmp_path: Path, existing_line: bytes, recognized: bool
) -> None:
    repo = tmp_path / "repo"
    info_dir = repo / ".git" / "info"
    info_dir.mkdir(parents=True)
    exclude_path = info_dir / "exclude"
    exclude_path.write_bytes(existing_line)

    install_repo_exclude_rules(repo, instance_id="inst")

    first = exclude_path.read_bytes()
    assert first.startswith(existing_line)
    appended = first[len(existing_line):].splitlines()
    assert (b"*.pyo" not in appended) is recognized
    install_repo_exclude_rules(repo, instance_id="inst")
    assert exclude_path.read_bytes() == first


def test_bare_cr_does_not_split_rules_and_bom_prefix_is_ignored(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    info_dir = repo / ".git" / "info"
    info_dir.mkdir(parents=True)
    exclude_path = info_dir / "exclude"
    existing = b"\xef\xbb\xbf.runner/\n*.pyc\r*.pyo\n .local/\n"
    exclude_path.write_bytes(existing)

    install_repo_exclude_rules(repo, instance_id="inst")

    data = exclude_path.read_bytes()
    assert data.startswith(existing)
    appended = data[len(existing):].splitlines()
    assert b".runner/" not in appended
    assert b"*.pyc" in appended
    assert b"*.pyo" in appended
    assert b".local/" in appended
    install_repo_exclude_rules(repo, instance_id="inst")
    assert exclude_path.read_bytes() == data
def test_leading_whitespace_existing_line_does_not_suppress_rule(tmp_path: Path) -> None:
    exclude_path = tmp_path / ".git" / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True)
    exclude_path.write_bytes(b" *.pyc\n*.pyo\t\n")
    install_repo_exclude_rules(tmp_path, instance_id="inst")
    lines = exclude_path.read_bytes().split(b"\n")
    for rule in (b"*.pyc", b"*.pyo"):
        assert rule in lines
    for original in (b" *.pyc", b"*.pyo\t"):
        assert original in lines


def test_crlf_existing_rule_stays_idempotent(tmp_path: Path) -> None:
    exclude_path = tmp_path / ".git" / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True)
    exclude_path.write_bytes(b"*.pyc\r\n")
    install_repo_exclude_rules(tmp_path, instance_id="inst")
    first = exclude_path.read_bytes()
    install_repo_exclude_rules(tmp_path, instance_id="inst")
    assert exclude_path.read_bytes() == first
    assert first.count(b"*.pyc") == 1
    for rule in REPO_EXCLUDE_RULES:
        if rule != "*.pyc":
            assert rule.encode("utf-8") in first.split(b"\n")


def test_trailing_space_existing_rule_is_equivalent(tmp_path: Path) -> None:
    exclude_path = tmp_path / ".git" / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True)
    exclude_path.write_bytes(b"*.pyc   \n")
    install_repo_exclude_rules(tmp_path, instance_id="inst")
    lines = exclude_path.read_bytes().split(b"\n")
    assert b"*.pyc" not in lines
    for rule in REPO_EXCLUDE_RULES:
        if rule != "*.pyc":
            assert rule.encode("utf-8") in lines


def test_existing_rule_without_trailing_newline_is_preserved(tmp_path: Path) -> None:
    exclude_path = tmp_path / ".git" / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True)
    exclude_path.write_bytes(b"# legacy comment\n*.pyc")
    install_repo_exclude_rules(tmp_path, instance_id="inst")
    data = exclude_path.read_bytes()
    assert data.startswith(b"# legacy comment\n*.pyc\n")
    for rule in REPO_EXCLUDE_RULES:
        assert rule.encode("utf-8") in data.split(b"\n")
