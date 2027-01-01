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

"""Reject writes that traverse a linked ancestor directory."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from swe_runner.agents.openclaw import sandbox as sandbox_mod
from swe_runner.agents.openclaw.evidence_probes import write_evidence_json
from swe_runner.common import link_ancestors
from swe_runner.common.logging_config import setup_logging
from swe_runner.run.workspace.repo_excludes import install_repo_exclude_rules


def _junction(link: Path, target: Path) -> None:
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


def test_find_linked_ancestor_reports_matching_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    linked = tmp_path / "linked"
    target = linked / "nested" / "file.txt"
    monkeypatch.setattr(link_ancestors, "is_link_or_junction", lambda path: path == linked)
    assert link_ancestors.find_linked_ancestor(target) == linked
    with pytest.raises(ValueError, match="symlink or junction ancestor"):
        link_ancestors.reject_linked_ancestors(target, label="output path")


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS directory junctions are Windows-only")
def test_evidence_writer_rejects_linked_ancestor(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = tmp_path / "linked"
    _junction(linked, outside)
    output_dir = linked / "evidence-out"
    result = write_evidence_json(output_dir, "openclaw-headroom-evidence", "case-1", {"instance_id": "case-1"})
    assert result is None
    assert not (outside / "evidence-out").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS directory junctions are Windows-only")
def test_setup_logging_rejects_linked_ancestor(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = tmp_path / "linked"
    _junction(linked, outside)
    with pytest.raises(ValueError, match="symlink or junction ancestor"):
        setup_logging(linked / "logs")
    assert not (outside / "logs").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS directory junctions are Windows-only")
def test_repo_excludes_rejects_linked_repo_ancestor(tmp_path: Path) -> None:
    outside_repo = tmp_path / "outside" / "repo"
    (outside_repo / ".git" / "info").mkdir(parents=True)
    linked = tmp_path / "linked"
    _junction(linked, tmp_path / "outside")
    with pytest.raises(ValueError, match="symlink or junction ancestor"):
        install_repo_exclude_rules(linked / "repo", instance_id="case-1")
    assert not (outside_repo / ".git" / "info" / "exclude").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS directory junctions are Windows-only")
def test_repo_excludes_rejects_junction_git_directory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside_git = tmp_path / "outside-git"
    outside_git.mkdir()
    _junction(repo / ".git", outside_git)
    with pytest.raises(ValueError, match="repo .git directory must not be a symlink or junction"):
        install_repo_exclude_rules(repo, instance_id="case-1")
    assert not (outside_git / "info").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS directory junctions are Windows-only")
def test_sandbox_atomic_writes_reject_linked_ancestor(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = tmp_path / "linked"
    _junction(linked, outside)
    target = linked / "nested" / "config.json"
    with pytest.raises(ValueError, match="symlink or junction ancestor"):
        sandbox_mod._atomic_write_text(target, "{}")
    source = tmp_path / "source.bin"
    source.write_bytes(b"binary")
    with pytest.raises(ValueError, match="symlink or junction ancestor"):
        sandbox_mod._copy_binary_atomically(source, target)
    assert not (outside / "nested").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS directory junctions are Windows-only")
def test_trace_recorder_rejects_linked_trace_destination(tmp_path: Path) -> None:
    from swe_runner.trace_extraction import recording

    outside = tmp_path / "outside"
    outside.mkdir()
    linked = tmp_path / "linked"
    _junction(linked, outside)
    with pytest.raises(ValueError, match="symlink or junction ancestor"):
        recording._write_trace_file("case-1", linked, {"instance_id": "case-1"})
    assert not (outside / "case-1").exists()

    root = tmp_path / "traces"
    root.mkdir()
    junction_issue = root / "case-1"
    _junction(junction_issue, outside)
    with pytest.raises(ValueError, match="trace directory must not be a symlink or junction"):
        recording._write_trace_file("case-1", root, {"instance_id": "case-1"})
    assert list(outside.iterdir()) == []
    with pytest.raises(ValueError, match="trace directory must not be a symlink or junction"):
        recording._trace_issue_directory(root, "case-1")


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS directory junctions are Windows-only")
def test_trace_record_window_rejects_linked_trace_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from swe_runner.trace_extraction import recording

    outside = tmp_path / "outside"
    outside.mkdir()
    linked = tmp_path / "linked"
    _junction(linked, outside)
    monkeypatch.setattr(
        recording,
        "iter_openclaw_jsonl_traces",
        lambda **kwargs: [{"issue_id": "case-1"}, {"issue_id": "case-2"}],
    )
    recorder = recording.OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
    with pytest.raises(ValueError, match="symlink or junction ancestor"):
        recorder.record_window(start_ns=0, end_ns=1, trace_root=linked)
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS directory junctions are Windows-only")
def test_relative_write_under_junction_cwd_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    linked = tmp_path / "linked"
    _junction(linked, outside)
    monkeypatch.chdir(linked / "sub")
    with pytest.raises(ValueError, match="symlink or junction ancestor"):
        sandbox_mod._atomic_write_text(Path("written.txt"), "data")
    assert not (outside / "sub" / "written.txt").exists()
    assert link_ancestors.find_linked_ancestor(Path("written.txt")) == linked
