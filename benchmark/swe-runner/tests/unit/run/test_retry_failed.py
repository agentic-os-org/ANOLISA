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

"""Retry unsuccessful saved runs while preserving successful benchmark work."""

import json
import os
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.common.models import AgentResult, InstanceResult, OutputConfig, Prediction, Settings, SWEInstance
from swe_runner.run.execution.orchestrator import Orchestrator
from swe_runner.run.io.input_manifest import dataset_row_digest
from swe_runner.run.io.output_store import RunOutputStore, RunResumeError
from swe_runner.run.io.report import RunReport
from swe_runner.run.session import RunSession


def test_load_successful_result_ids_requires_explicit_true(tmp_path: Path) -> None:
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    for instance_id, success in [("ok", True), ("failed", False), ("string", "true"), ("number", 1), ("missing", None)]:
        (results_dir / f"{instance_id}.json").write_text(json.dumps({"instance_id": instance_id, "success": success}))
    (results_dir / "invalid.json").write_text("{broken")

    store = RunOutputStore(tmp_path)

    assert store.load_attempted_instance_ids(successful_only=True) == {"ok"}
    assert store.load_attempted_instance_ids() == {"ok", "failed", "string", "number", "missing"}


def test_retry_failed_runs_failed_and_new_instances(tmp_path: Path, sample_instance: SWEInstance) -> None:
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "ok.json").write_text('{"instance_id":"ok","success":true}')
    (results_dir / "failed.json").write_text('{"instance_id":"failed","success":false}')
    (results_dir / "unknown.json").write_text('{"instance_id":"unknown"}')
    instances = [
        sample_instance.model_copy(update={"instance_id": value}) for value in ["ok", "failed", "unknown", "new"]
    ]
    agent = Mock()
    agent.name = "fake"
    orchestrator = Orchestrator(agent, retry_failed=True, progress_factory=lambda total: nullcontext(Mock()))
    result = InstanceResult(
        instance=sample_instance,
        prediction=None,
        agent_result=AgentResult(raw_output="", patch=None, success=False, duration_seconds=0),
        success=False,
    )

    with patch.object(orchestrator, "run_single", return_value=result) as run_single:
        results = orchestrator.run_batch(instances, tmp_path)

    assert len(results) == 3
    assert {call.args[0].instance_id for call in run_single.call_args_list} == {"failed", "unknown", "new"}
    assert [item.instance_id for item in agent.prepare_batch.call_args.args[0]] == ["failed", "unknown", "new"]
    agent.post_batch.assert_called_once_with()
    assert json.loads((results_dir / "ok.json").read_text())["success"] is True


@pytest.mark.parametrize("retry_failed", [False, True])
@pytest.mark.parametrize("case", ["ok", "team/project/ok"])
def test_incomplete_resume_scan_stops_before_agent_setup(
    tmp_path: Path, sample_instance: SWEInstance, case: str, retry_failed: bool
) -> None:
    instance = sample_instance.model_copy(update={"instance_id": case})
    marker = tmp_path / "results" / f"{case}.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"instance_id": case, "success": True}), encoding="utf-8")
    saved = marker.read_bytes()
    agent = Mock()
    agent.name = "fake"
    runner = Orchestrator(agent, retry_failed=retry_failed)
    scan = os.scandir

    def fail_listing(directory):
        if Path(directory) == marker.parent:
            raise PermissionError("listing denied")
        return scan(directory)

    with (
        patch("os.scandir", side_effect=fail_listing),
        patch.object(runner, "run_single") as worker,
        pytest.raises(OSError, match="listing denied") as error,
    ):
        runner.run_batch([instance], tmp_path)
    assert str(marker.parent) in str(error.value)
    agent.prepare_batch.assert_not_called()
    worker.assert_not_called()
    assert marker.read_bytes() == saved
    assert runner.run_batch([instance], tmp_path) == []
    agent.prepare_batch.assert_not_called()


def test_invalid_results_directory_is_not_an_empty_run(tmp_path: Path, sample_instance: SWEInstance) -> None:
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "results").write_text("not a directory", encoding="utf-8")
    agent = Mock()
    agent.name = "cosh"
    with (
        patch("swe_runner.run.session.check_agent_environment"),
        patch("swe_runner.run.session.get_agent", return_value=agent),
        patch("swe_runner.run.session.load_dataset", return_value=[sample_instance]),
        patch.object(Orchestrator, "run_single", side_effect=AssertionError),
    ):
        result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--output", str(tmp_path)])
    assert result.exit_code == 1
    assert "Cannot scan saved results" in result.output
    agent.prepare_batch.assert_not_called()


def test_retry_failed_conflicts_with_redo() -> None:
    with pytest.raises(ValueError, match="mutually exclusive"):
        Orchestrator(Mock(), redo=True, retry_failed=True)
    with pytest.raises(ValueError, match="mutually exclusive"):
        RunSession(Settings(), redo=True, retry_failed=True)


def test_cli_retry_failed_reaches_session(tmp_path: Path) -> None:
    with patch("swe_runner.cli_commands.RunSession") as session:
        session.return_value.execute.return_value = RunReport(succeeded=0, failed=0, total=0, instance_ids=[])
        result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--retry-failed", "--output", str(tmp_path)])

    assert result.exit_code == 0
    assert session.call_args.kwargs["retry_failed"] is True


@pytest.mark.parametrize("case", ["task", "team/project/task"])
@pytest.mark.parametrize("damaged", [b'{"instance_id":', b"\xff", b'{"instance_id":"task ","success":true}'])
def test_cli_retries_damaged_current_result_despite_legacy_success(
    tmp_path: Path, sample_instance: SWEInstance, case: str, damaged: bytes
) -> None:
    instance = sample_instance.model_copy(update={"instance_id": case})
    store = RunOutputStore(tmp_path / "run")
    current = store.results_dir / f"{case}.json"
    current.parent.mkdir(parents=True)
    current.write_bytes(damaged)
    backup = store.results_dir / "old.json"
    backup.write_text(json.dumps({"instance_id": case, "success": True, "agent_name": "cosh"}), encoding="utf-8")
    original = backup.read_bytes()
    agent = Mock()
    agent.name = "cosh"

    def run_once(selected: SWEInstance, output_dir: Path) -> InstanceResult:
        result = InstanceResult(
            instance=selected,
            prediction=Prediction(instance_id=case, model_name_or_path="cosh", model_patch="replacement"),
            agent_result=AgentResult(raw_output="", patch="replacement", success=True, duration_seconds=1),
            success=True,
        )
        RunOutputStore(output_dir).save_instance_result(result)
        return result

    with (
        patch("swe_runner.run.session.check_agent_environment"),
        patch("swe_runner.run.session.get_agent", return_value=agent),
        patch("swe_runner.run.session.load_dataset", return_value=[instance]),
        patch.object(Orchestrator, "run_single", side_effect=run_once) as worker,
    ):
        result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--output", str(tmp_path), "--retry-failed"])

    assert result.exit_code == 0, result.output
    worker.assert_called_once_with(instance, store.output_dir)
    assert json.loads(store.predictions_path.read_bytes())[case]["model_patch"] == "replacement"
    assert json.loads(current.read_bytes())["success"] is True
    assert backup.read_bytes() == original


def test_cli_rejects_conflicting_resume_modes_before_session(tmp_path: Path) -> None:
    with patch("swe_runner.cli_commands.RunSession") as session:
        result = CliRunner().invoke(
            app, ["run", "--agent", "cosh", "--redo", "--retry-failed", "--output", str(tmp_path)]
        )

    assert result.exit_code == 1
    assert "mutually exclusive" in result.output
    session.assert_not_called()


def test_session_forwards_retry_failed_to_orchestrator(tmp_path: Path, sample_instance: SWEInstance) -> None:
    settings = Settings(output=OutputConfig(output_dir=tmp_path))
    session = RunSession(settings, retry_failed=True)
    with (
        patch("swe_runner.run.session.check_agent_environment"),
        patch("swe_runner.run.session.get_agent", return_value=Mock()),
        patch("swe_runner.run.session.load_dataset", return_value=[sample_instance]),
        patch("swe_runner.run.session.Orchestrator") as orchestrator,
    ):
        orchestrator.return_value.run_batch.return_value = []
        session.execute()

    assert orchestrator.call_args.kwargs["retry_failed"] is True


@pytest.mark.parametrize("case", ["case", "team/project/case"])
def test_retry_failed_uses_written_result_over_legacy_success(
    tmp_path: Path, sample_instance: SWEInstance, case: str
) -> None:
    store = RunOutputStore(tmp_path)
    instance = sample_instance.model_copy(update={"instance_id": case})
    agent = Mock()
    agent.name = "cosh"
    legacy = tmp_path / "results/legacy.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps({"instance_id": case, "success": True}), encoding="utf-8")
    original = legacy.read_bytes()
    assert store.load_attempted_instance_ids(successful_only=True) == {case}

    def run_attempt(patch_text: str | None, *, redo: bool) -> None:
        runner = Orchestrator(
            agent,
            redo=redo,
            retry_failed=not redo,
            progress_factory=lambda total: nullcontext(Mock()),
            on_result=store.save_instance_result,
        )
        result = InstanceResult(
            instance=instance,
            success=bool(patch_text),
            prediction=Prediction(instance_id=case, model_name_or_path="cosh", model_patch=patch_text)
            if patch_text
            else None,
            agent_result=AgentResult(raw_output="", patch=patch_text, success=bool(patch_text), duration_seconds=1),
        )
        with patch.object(runner, "run_single", return_value=result) as worker:
            assert runner.run_batch([instance], tmp_path) == [result]
            worker.assert_called_once()

    store.write_prediction(Prediction(instance_id=case, model_name_or_path="cosh", model_patch="old"))
    run_attempt(None, redo=True)
    assert json.loads(store.predictions_path.read_bytes()) == {}
    assert store.load_attempted_instance_ids() == {case}
    assert store.load_attempted_instance_ids(successful_only=True) == set()
    run_attempt("replacement", redo=False)
    assert json.loads(store.predictions_path.read_bytes())[case]["model_patch"] == "replacement"
    assert store.check_resume("cosh", successful_only=True, candidates=[instance]) == {case}
    assert legacy.read_bytes() == original


def test_current_result_owns_row_check_but_all_results_must_match_agent(
    tmp_path: Path, sample_instance: SWEInstance
) -> None:
    store = RunOutputStore(tmp_path)
    instance = sample_instance.model_copy(update={"instance_id": "current"})
    store.results_dir.mkdir()
    current = store.results_dir / "current.json"
    legacy = store.results_dir / "legacy.json"
    summary = {"instance_id": "current", "success": True, "row_sha256": dataset_row_digest(instance)}
    current.write_text(json.dumps(summary), encoding="utf-8")
    legacy.write_text('{"instance_id":"current","success":true,"row_sha256":"old"}', encoding="utf-8")
    assert store.check_resume("cosh", candidates=[instance]) == {"current"}
    legacy.write_text('{"instance_id":"current","agent_name":"other"}', encoding="utf-8")
    with pytest.raises(RunResumeError, match="other"):
        store.check_resume("cosh", successful_only=True, candidates=[instance])
