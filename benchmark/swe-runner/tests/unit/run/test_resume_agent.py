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

"""A shared output directory must never mix SWE predictions from different agents."""

import json
import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.common.models import AgentResult, InstanceResult, Prediction, SWEInstance
from swe_runner.run.execution.orchestrator import Orchestrator
from swe_runner.run.io.output_store import RunOutputStore, RunResumeError


def _files(root: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_resume_preserves_predictions_before_preparing_new_cases(tmp_path: Path, sample_instance: SWEInstance) -> None:
    store = RunOutputStore(tmp_path)
    store.save_instance_result(
        InstanceResult(
            instance=sample_instance,
            prediction=Prediction(
                instance_id=sample_instance.instance_id, model_name_or_path="cosh", model_patch="diff"
            ),
            agent_result=AgentResult(raw_output="", patch="diff", success=True, duration_seconds=1),
            success=True,
        )
    )
    original = _files(tmp_path)
    agent = Mock()
    agent.name = "cosh"
    assert Orchestrator(agent).run_batch([sample_instance], tmp_path) == []

    agent.name = "openclaw"
    new = sample_instance.model_copy(update={"instance_id": "new"})
    with (
        patch.object(Orchestrator, "_run_prepared_batch", return_value=[]),
        pytest.raises(ValueError, match="--output"),
    ):
        Orchestrator(agent).run_batch([sample_instance, new], tmp_path)
    agent.prepare_batch.assert_not_called()
    assert _files(tmp_path) == original


@pytest.mark.parametrize(
    ("relative_path", "payload"),
    [
        ("results/old.json", {"instance_id": "old", "agent_name": "cosh", "success": False}),
        (
            "results/team/project/case-1.json",
            {"instance_id": "team/project/case-1", "agent_name": "cosh", "success": False},
        ),
        ("preds.json", {"old": {"model_name_or_path": "cosh"}}),
        ("preds.json", [{"instance_id": "old", "model_name_or_path": "cosh", "model_patch": "diff"}]),
        ("run_metadata.json", {"agent_name": "cosh"}),
        ("run_metadata.json", {"agent_name": "openclaw", "agent_names": ["openclaw", "cosh"]}),
        ("input-manifests/old/input_manifest.json", {"agent_name": "cosh"}),
    ],
)
@pytest.mark.parametrize("mode", ["resume", "retry_failed", "redo"])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_reject_foreign_artifacts_even_for_disjoint_cases(
    tmp_path: Path,
    sample_instance: SWEInstance,
    relative_path: str,
    payload: dict[str, object],
    mode: str,
    encoding: str,
) -> None:
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding=encoding)
    original = _files(tmp_path)
    agent = Mock()
    agent.name = "openclaw"
    orchestrator = Orchestrator(agent, retry_failed=mode == "retry_failed", redo=mode == "redo")
    with (
        patch.object(Orchestrator, "_run_prepared_batch", return_value=[]),
        pytest.raises(ValueError, match="--output"),
    ):
        orchestrator.run_batch([sample_instance], tmp_path)
    agent.prepare_batch.assert_not_called()
    assert _files(tmp_path) == original


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_nested_resume_ignores_foreign_backup(tmp_path: Path, sample_instance: SWEInstance, encoding: str) -> None:
    instance_id = "team/project/case-1"
    result = tmp_path / "results" / f"{instance_id}.json"
    result.parent.mkdir(parents=True)
    payload = {"instance_id": instance_id, "agent_name": "cosh", "success": True}
    result.write_text(json.dumps(payload), encoding=encoding)
    result.with_name("backup.json").write_text(json.dumps({**payload, "agent_name": "openclaw"}), encoding="utf-8")
    agent = Mock()
    agent.name = "cosh"
    case = sample_instance.model_copy(update={"instance_id": instance_id})
    assert Orchestrator(agent, retry_failed=True).run_batch([case], tmp_path) == []
    agent.prepare_batch.assert_not_called()


def test_legacy_output_without_agent_still_resumes(tmp_path: Path, sample_instance: SWEInstance) -> None:
    results = tmp_path / "results"
    results.mkdir()
    (results / "old.json").write_text(json.dumps({"instance_id": sample_instance.instance_id}), encoding="utf-8")
    (results / "broken.json").write_bytes(b"\xff")
    (tmp_path / "preds.json").write_text('{"old": {"model_name_or_path": null}}', encoding="utf-8")
    agent = Mock()
    agent.name = "cosh"
    assert Orchestrator(agent).run_batch([sample_instance], tmp_path) == []
    agent.prepare_batch.assert_not_called()


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_cli_rejects_foreign_output_before_truncating_log(tmp_path: Path, encoding: str) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / "run_metadata.json").write_text('{"agent_name": "cosh"}', encoding=encoding)
    (run / "swe-runner.run.log").write_bytes(b"previous log")
    original = _files(tmp_path)
    with patch("swe_runner.cli_commands.RunSession") as session:
        result = CliRunner().invoke(app, ["run", "--agent", "openclaw", "--output", str(tmp_path)])
    assert result.exit_code == 1
    assert "--output" in result.output
    session.assert_not_called()
    assert _files(tmp_path) == original


@pytest.mark.parametrize("mode", [[], ["--redo"], ["--retry-failed"]])
def test_cli_preserves_log_on_ambiguous_run_metadata(tmp_path: Path, mode: list[str]) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / "run_metadata.json").write_text('{"agent_name":"openclaw","agent_name":"cosh"}', encoding="utf-8-sig")
    (run / "swe-runner.run.log").write_bytes(b"previous log")
    original = _files(tmp_path)

    with patch("swe_runner.cli_commands.RunSession") as session:
        result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--output", str(tmp_path), *mode])

    assert result.exit_code == 1
    assert "run_metadata.json" in result.output and "duplicate" in result.output
    session.assert_not_called()
    assert _files(tmp_path) == original


@pytest.mark.parametrize("mode", [[], ["--redo"], ["--retry-failed"]])
def test_cli_preserves_log_on_ambiguous_manifest(tmp_path: Path, mode: list[str]) -> None:
    run = tmp_path / "run"
    manifest = run / "input-manifests" / "old" / "input_manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"agent_name":"openclaw","agent_name":"cosh"}', encoding="utf-8-sig")
    (run / "swe-runner.run.log").write_bytes(b"previous log")
    original = _files(tmp_path)

    with patch("swe_runner.cli_commands.RunSession") as session:
        result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--output", str(tmp_path), *mode])

    assert result.exit_code == 1
    assert "input_manifest.json" in result.output and "duplicate" in result.output
    session.assert_not_called()
    assert _files(tmp_path) == original


def test_cli_preserves_log_when_result_scan_fails(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / "results").write_bytes(b"not a directory")
    (run / "swe-runner.run.log").write_bytes(b"previous log")
    original = _files(tmp_path)
    with patch("swe_runner.cli_commands.RunSession") as session:
        result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--output", str(tmp_path)])
    assert result.exit_code == 1
    assert "Cannot scan saved results" in result.output
    session.assert_not_called()
    assert _files(tmp_path) == original


@pytest.mark.parametrize(
    "document",
    [
        '{"case":{"model_name_or_path":"openclaw"},"case":{"model_name_or_path":"cosh"}}',
        '{"case":{"model_name_or_path":"openclaw","model_name_or_path":"cosh"}}',
        '[{"instance_id":"case","model_patch":"one"},{"instance_id":"case","model_patch":"two"}]',
    ],
)
def test_cli_refuses_ambiguous_predictions_before_starting(tmp_path: Path, document: str) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / "preds.json").write_text(document, encoding="utf-8")
    (run / "swe-runner.run.log").write_bytes(b"previous log")
    original = _files(tmp_path)

    with patch("swe_runner.cli_commands.RunSession") as session:
        result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--output", str(tmp_path)])

    assert result.exit_code == 1
    assert "preds.json" in result.output
    assert "duplicate" in result.output
    assert "--output" in result.output
    session.assert_not_called()
    assert _files(tmp_path) == original


def test_cli_preserves_log_when_predictions_cannot_be_read(tmp_path: Path) -> None:
    run = tmp_path / "run"
    (run / "preds.json").mkdir(parents=True)
    (run / "swe-runner.run.log").write_bytes(b"previous log")
    with patch("swe_runner.cli_commands.RunSession") as session:
        result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--output", str(tmp_path)])
    assert result.exit_code == 1
    assert "Cannot check saved run" in result.output
    session.assert_not_called()
    assert (run / "swe-runner.run.log").read_bytes() == b"previous log"


def test_cli_preserves_log_when_manifest_root_is_not_a_directory(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / "input-manifests").write_bytes(b"not a directory")
    (run / "swe-runner.run.log").write_bytes(b"previous log")
    original = _files(tmp_path)
    with patch("swe_runner.cli_commands.RunSession") as session:
        result = CliRunner().invoke(app, ["run", "--agent", "openclaw", "--redo", "--output", str(tmp_path)])
    assert result.exit_code == 1
    assert "Cannot check saved run" in result.output
    session.assert_not_called()
    assert _files(tmp_path) == original


@pytest.mark.parametrize("partial", [False, True], ids=["open", "after-first-entry"])
def test_manifest_listing_error_stops_before_batch_preparation(
    tmp_path: Path, sample_instance: SWEInstance, partial: bool
) -> None:
    root = tmp_path / "input-manifests"
    first = root / "first"
    first.mkdir(parents=True)
    (first / "input_manifest.json").write_text('{"agent_name":"openclaw"}', encoding="utf-8")
    agent = Mock()
    agent.name = "openclaw"
    original_scan = os.scandir

    def incomplete() -> Iterator[os.DirEntry[str]]:
        with original_scan(root) as entries:
            yield next(entries)
        raise OSError("cannot list manifests")

    def scan(path: Path) -> Iterator[os.DirEntry[str]]:
        if Path(path) != root:
            return original_scan(path)
        if not partial:
            raise PermissionError("cannot list manifests")
        entries = MagicMock()
        entries.__enter__.return_value = entries
        entries.__iter__.return_value = incomplete()
        return entries

    with (
        patch("os.scandir", side_effect=scan),
        patch.object(Orchestrator, "_run_prepared_batch", return_value=[]),
        pytest.raises(RunResumeError, match="cannot list manifests"),
    ):
        Orchestrator(agent, retry_failed=True).run_batch([sample_instance], tmp_path)
    agent.prepare_batch.assert_not_called()


def test_resume_ignores_missing_manifests_but_still_checks_results(tmp_path: Path) -> None:
    root = tmp_path / "input-manifests"
    (root / "unfinished").mkdir(parents=True)
    (root / "note.txt").write_text("not a manifest", encoding="utf-8")
    store = RunOutputStore(tmp_path)
    store.results_dir.mkdir()
    (store.results_dir / "old.json").write_text('{"instance_id": "old", "agent_name": "cosh"}', encoding="utf-8")
    assert store.check_resume("cosh") == {"old"}
    with pytest.raises(RunResumeError, match="--output"):
        store.check_resume("openclaw")
