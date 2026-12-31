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

"""Regression tests for SWE batch progress markup, finalization consistency, and manifest safety."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from rich.console import Console
from rich.progress import Progress, TextColumn

from swe_runner.agents import PreparedAgentRun
from swe_runner.common.models import AgentResult, InstanceResult, Settings, SWEInstance
from swe_runner.run.execution.batch_progress import RichBatchProgress
from swe_runner.run.execution.finalization import finalize_instance_result
from swe_runner.run.io import input_manifest
from swe_runner.run.io import manifest_records


def _make_instance(instance_id: str = "inst-1") -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="example/repo",
        version="1.0",
        base_commit="abc123",
        problem_statement="Fix it",
        patch="",
        test_patch="",
    )


def _make_prepared(tmp_path: Path, cleanup: Mock | None = None, *, metadata: dict | None = None) -> PreparedAgentRun:
    return PreparedAgentRun(
        instance=_make_instance(),
        settings=Settings(output={"output_dir": tmp_path / "run"}),
        work_dir=tmp_path / "work",
        prompt="Fix it",
        timeout=60,
        max_turns=0,
        base_revision="base-rev",
        metadata=metadata or {},
        cleanup_callbacks=[cleanup] if cleanup is not None else [],
    )


def _make_result(instance_id: str, *, success: bool = True, duration: float = 1.0) -> InstanceResult:
    return InstanceResult(
        instance=_make_instance(instance_id),
        prediction=None,
        agent_result=AgentResult(raw_output="", patch=None, success=success, duration_seconds=duration),
        success=success,
    )


@pytest.mark.parametrize("instance_id", ["x[/bold]y", "a[red]b"])
def test_rich_batch_progress_escapes_markup_in_instance_id(instance_id: str) -> None:
    console = Console(force_terminal=False, width=120)
    progress = Progress(TextColumn("[progress.description]{task.description}"), console=console)
    with (
        patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress),
        RichBatchProgress(total_instances=1) as reporter,
    ):
        reporter.record_completion(_make_result(instance_id), workers=1)
        rendered = progress.make_tasks_table(progress.tasks)
        with console.capture() as capture:
            console.print(rendered)
    assert instance_id in capture.get()


def test_finalize_no_patch_clears_agent_success_and_records_error(tmp_path: Path) -> None:
    cleanup = Mock()
    agent_result = AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=1.2)
    with patch("swe_runner.run.execution.finalization.patches.extract_patch", return_value=None):
        result = finalize_instance_result(
            agent_name="openclaw",
            prepared=_make_prepared(tmp_path, cleanup),
            agent_result=agent_result,
        )
    assert result.success is False
    assert result.agent_result.success is False
    assert result.agent_result.error == "No patch produced"
    assert result.prediction is None
    cleanup.assert_called_once_with()


def test_finalize_patch_error_preserves_prior_agent_error(tmp_path: Path) -> None:
    cleanup = Mock()
    agent_result = AgentResult(
        raw_output="partial",
        patch=None,
        success=False,
        duration_seconds=2.0,
        error="agent timed out",
    )
    with patch(
        "swe_runner.run.execution.finalization.patches.extract_patch",
        side_effect=RuntimeError("git diff failed"),
    ):
        result = finalize_instance_result(
            agent_name="openclaw",
            prepared=_make_prepared(tmp_path, cleanup),
            agent_result=agent_result,
        )
    assert result.success is False
    assert result.agent_result.error == "agent timed out; Post-processing error: git diff failed"
    cleanup.assert_called_once_with()


def test_finalize_patch_error_without_prior_error_keeps_legacy_message(tmp_path: Path) -> None:
    cleanup = Mock()
    agent_result = AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=0.5)
    with patch(
        "swe_runner.run.execution.finalization.patches.extract_patch",
        side_effect=RuntimeError("boom"),
    ):
        result = finalize_instance_result(
            agent_name="openclaw",
            prepared=_make_prepared(tmp_path, cleanup),
            agent_result=agent_result,
        )
    assert result.agent_result.error == "Post-processing error: boom"
    cleanup.assert_called_once_with()


def test_find_repo_root_walks_up_to_git_marker(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    nested = repo / "a" / "b" / "c" / "d" / "mod.py"
    nested.parent.mkdir(parents=True)
    nested.write_text("# mod\n", encoding="utf-8")
    (repo / ".git").mkdir()
    assert input_manifest._find_repo_root(nested) == repo


def test_runner_git_info_does_not_pin_failed_git_lookup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(input_manifest, "_RUNNER_GIT_INFO_CACHE", None)
    monkeypatch.setattr(input_manifest, "_find_repo_root", lambda: tmp_path)
    calls = {"commit": 0, "status": 0}

    def fake_commit(_root: Path, timeout: int = 5) -> str | None:
        calls["commit"] += 1
        return None if calls["commit"] == 1 else "deadbeef"

    def fake_status(_root: Path, timeout: int = 5) -> str | None:
        calls["status"] += 1
        return None if calls["status"] == 1 else ""

    monkeypatch.setattr(input_manifest, "get_git_revision", fake_commit)
    monkeypatch.setattr(input_manifest, "get_git_status_porcelain", fake_status)

    first = input_manifest._runner_git_info()
    second = input_manifest._runner_git_info()
    third = input_manifest._runner_git_info()
    assert first["commit"] is None
    assert second["commit"] == "deadbeef"
    assert third is second
    assert calls["commit"] == 2


def test_write_input_manifest_rejects_nan_and_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        input_manifest,
        "_runner_git_info",
        lambda: {"repo_root": str(tmp_path), "commit": "rev", "dirty": False, "status_porcelain_sha256": "0" * 64},
    )
    prepared = _make_prepared(tmp_path, metadata={"bad_float": float("nan")})
    with pytest.raises(ValueError, match="Out of range float values"):
        input_manifest.write_input_manifest(tmp_path / "run", agent_name="cosh", prepared=prepared)

    outside = tmp_path / "outside"
    outside.mkdir()
    symlink_out = tmp_path / "link_run"
    symlink_out.symlink_to(outside)
    clean_prepared = _make_prepared(tmp_path, metadata={"score": 1.0})
    with pytest.raises(ValueError, match="symlink"):
        input_manifest.write_input_manifest(symlink_out, agent_name="cosh", prepared=clean_prepared)

    real_run = tmp_path / "real_run"
    target = input_manifest._manifest_path(real_run, clean_prepared.instance.instance_id)
    target.parent.mkdir(parents=True)
    target.symlink_to(outside / "secret.json")
    with pytest.raises(ValueError, match="symlink"):
        input_manifest.write_input_manifest(real_run, agent_name="cosh", prepared=clean_prepared)
    assert not (outside / "secret.json").exists()

    good_run = tmp_path / "good_run"
    written = input_manifest.write_input_manifest(good_run, agent_name="cosh", prepared=clean_prepared)
    assert json.loads(written.read_text(encoding="utf-8"))["metadata"]["score"] == 1.0


@pytest.mark.parametrize("kind", ["file", "directory", "broken"])
def test_file_records_report_links_as_absent(tmp_path: Path, kind: str) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    payload = outside / "config.json"
    payload.write_text('{"token": "fixture"}', encoding="utf-8")
    link = tmp_path / "config-link"
    if kind == "file":
        link.symlink_to(payload)
    elif kind == "directory":
        link.symlink_to(outside, target_is_directory=True)
    else:
        link.symlink_to(tmp_path / "missing-config")

    record = manifest_records.file_record(link)

    assert record["path"] == str(link)
    assert record["exists"] is False
    assert set(record) == {"path", "exists"}
    assert "sha256" not in record
    assert "bytes" not in record
    if kind == "file":
        assert payload.read_text(encoding="utf-8") == '{"token": "fixture"}'
    elif kind == "directory":
        assert outside.is_dir()
    else:
        assert not (tmp_path / "missing-config").exists()


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_redacted_config_records_only_regular_local_files(tmp_path: Path, encoding: str) -> None:
    local = tmp_path / "local.json"
    local.write_text('{"token": "fixture", "model": "safe"}', encoding=encoding)
    outside = tmp_path / "outside.json"
    outside.write_text('{"token": "external"}', encoding="utf-8")
    linked = tmp_path / "linked.json"
    linked.symlink_to(outside)

    local_record = manifest_records.redacted_json_file(local)
    linked_record = manifest_records.redacted_json_file(linked)

    assert local_record == {"token": "<redacted>", "model": "safe"}
    assert linked_record is None
    assert local.is_file()
    assert linked.is_symlink()
    assert outside.read_text(encoding="utf-8") == '{"token": "external"}'
    for key in ("token", "model"):
        assert key in local_record
    assert "external" not in json.dumps(local_record)


def test_regular_file_records_keep_digest_and_byte_count(tmp_path: Path) -> None:
    cases = [("short", b"abc"), ("unicode", "模型".encode("utf-8")), ("empty", b"")]
    for name, content in cases:
        path = tmp_path / name
        path.write_bytes(content)
        record = manifest_records.file_record(path)
        if len(content) > 1:
            assert record["exists"] is True
            assert record["bytes"] == len(content)
            assert record["sha256"] == hashlib.sha256(content).hexdigest()
        else:
            assert record["exists"] is True
            assert record["bytes"] == len(content)
        assert record["path"] == str(path)
        assert set(record) >= {"path", "exists", "bytes"}
        if content:
            assert record["sha256"]
        else:
            assert record["sha256"] == hashlib.sha256(b"").hexdigest()


def test_missing_config_and_missing_link_have_distinct_safe_shapes(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    link = tmp_path / "missing-link.json"
    link.symlink_to(missing)

    for candidate in (missing, link):
        file_result = manifest_records.file_record(candidate)
        json_result = manifest_records.redacted_json_file(candidate)
        if candidate == missing:
            assert file_result == {"path": str(candidate), "exists": False}
        else:
            assert file_result["exists"] is False
        assert json_result is None
        assert file_result["path"] == str(candidate)
        if candidate.is_symlink():
            assert candidate.is_symlink()
        else:
            assert not candidate.exists()


def test_tree_records_continue_to_omit_links_after_file_boundary_checks(tmp_path: Path) -> None:
    root = tmp_path / "profile"
    root.mkdir()
    local = root / "local.json"
    local.write_text('{"model": "safe"}', encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "external.json").write_text('{"token": "external"}', encoding="utf-8")
    (root / "external.json").symlink_to(outside / "external.json")
    (root / "external-dir").symlink_to(outside, target_is_directory=True)

    record = manifest_records.directory_tree_record(root)

    assert record["file_count"] == 1
    assert record["files"][0]["path"] == "local.json"
    assert record["files"][0]["bytes"] == len('{"model": "safe"}')
    assert record["files"][0]["sha256"] == hashlib.sha256(
        b'{"model": "safe"}'
    ).hexdigest()
    assert all(item["path"] == "local.json" for item in record["files"])
    assert not any("external" in item["path"] for item in record["files"])
    assert record["exists"] is True
    assert record["sha256"]
    for entry in record["files"]:
        assert entry["bytes"] > 0
        assert entry["path"].count("/") == 0


def test_regular_file_identity_check_rejects_a_changed_entry(tmp_path: Path) -> None:
    path = tmp_path / "config"
    path.write_text("before", encoding="utf-8")
    with patch.object(manifest_records, "_same_regular_file", return_value=False):
        with pytest.raises(OSError, match="not a regular file"):
            manifest_records._file_digest_and_size(path)
    assert path.read_text(encoding="utf-8") == "before"
    assert manifest_records.file_record(path)["exists"] is True
    assert manifest_records.redacted_json_file(path) is None
    assert path.stat().st_size == len("before")
    for candidate in (path, path.parent):
        assert candidate.exists()
    assert path.read_bytes() == b"before"
