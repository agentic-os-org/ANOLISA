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

"""Keep a resumed evaluation and its harness on the same saved verdicts."""

import json
import multiprocessing
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.common.logging_config import log_filename
from swe_runner.evaluation import PredictionInputError, run_evaluation, service


def _input(root: Path, label: str, model: str = "demo") -> Path:
    path = root / f"{label}.json"
    record = {"instance_id": "sample-1", "model_name_or_path": model, "model_patch": label}
    path.write_text(json.dumps([record]), encoding="utf-8")
    return path


def _contend(root: Path) -> None:
    source = _input(root, "different-patch")
    with patch("swebench.run_evaluation") as backend:
        args = ["evaluate", "-p", str(source), "-o", str(root), "--run-id", "manual"]
        result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    assert "manual" in result.output and "--run-id" in result.output
    backend.assert_not_called()


def test_same_run_rejected_until_harness_returns(tmp_path: Path) -> None:
    output = tmp_path / "evaluate"
    source = _input(tmp_path, "original")

    def evaluate(**kwargs: object) -> None:
        # The official harness skips any instance with a completed report.
        # A second writer here could invalidate the first patch check.
        latest = output / "predictions.normalized.json"
        before = latest.read_bytes()
        snapshots = set((output / "prediction-inputs").iterdir())
        other = multiprocessing.get_context("spawn").Process(target=_contend, args=(tmp_path,))
        other.start()
        try:
            other.join(90)
            assert other.exitcode == 0
        finally:
            if other.is_alive():
                other.terminate()
                other.join()
        assert latest.read_bytes() == before
        assert set((output / "prediction-inputs").iterdir()) == snapshots

    with patch("swebench.run_evaluation", evaluate):
        run_evaluation(source, output, run_id="manual")
    with patch("swebench.run_evaluation") as retry:
        run_evaluation(source, output, run_id="manual")
        retry.assert_called_once()


def test_rejected_cli_does_not_open_a_log_under_the_active_harness(tmp_path: Path) -> None:
    source = _input(tmp_path, "original")
    output = tmp_path / "first"
    log = output / "second" / "evaluate" / log_filename("evaluate")
    log.parent.mkdir(parents=True)
    log.write_bytes(b"previous")

    def overlap(**kwargs: object) -> None:
        assert Path.cwd() == output
        args = ["evaluate", "-p", str(source), "-o", "second", "--run-id", "other"]
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1 and "already active" in result.output
        assert log.read_bytes() == b"previous"
        # Relative paths are unsafe to inspect until the first call restores cwd.
        result = CliRunner().invoke(app, ["evaluate", "-p", "missing.json"])
        assert result.exit_code == 1 and "already active" in result.output

    with patch("swebench.run_evaluation", overlap):
        run_evaluation(source, output)


def test_cli_reserves_the_process_before_setting_up_logging(tmp_path: Path) -> None:
    source = _input(tmp_path, "original")
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path)]

    def overlap(*args: object, **kwargs: object) -> None:
        with pytest.raises(PredictionInputError, match="nested.*already active"):
            run_evaluation(source, tmp_path / "nested", run_id="nested")

    with patch("swe_runner.cli_commands.setup_logging", overlap), patch("swebench.run_evaluation") as backend:
        failed = CliRunner().invoke(app, ["evaluate", "-p", str(tmp_path / "absent")])
        assert failed.exit_code == 1 and "not found" in failed.output
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0, result.exception
        backend.assert_called_once()
        assert not (tmp_path / "nested").exists()


def test_reservation_precedes_resume_checks_for_all_models(tmp_path: Path) -> None:
    source = _input(tmp_path, "original")
    second = _input(tmp_path, "other-patch", model="different-model")
    output = tmp_path / "evaluate"
    check = service._verify_run_dataset

    def interleave(directory: Path, run_id: str, dataset_name: str, split: str) -> None:
        # Different models still share the run's dataset and split.
        with patch.object(service, "_verify_run_dataset") as verify:
            with pytest.raises(PredictionInputError, match="manual.*already active"):
                run_evaluation(second, output, run_id="manual")
            verify.assert_not_called()
        check(directory, run_id, dataset_name, split)

    with patch.object(service, "_verify_run_dataset", interleave), patch("swebench.run_evaluation") as backend:
        run_evaluation(source, output, run_id="manual")
        backend.assert_called_once()


def test_harness_failure_releases_run_and_preserves_error(tmp_path: Path) -> None:
    source = _input(tmp_path, "retry")
    output = tmp_path / "evaluate"
    with (
        patch("swebench.run_evaluation", side_effect=PermissionError("grading failed")),
        pytest.raises(PermissionError, match="grading failed"),
    ):
        run_evaluation(source, output, run_id="manual")
    with patch("swebench.run_evaluation") as backend:
        run_evaluation(source, output, run_id="manual")
        backend.assert_called_once()


def test_unavailable_lock_does_not_publish_predictions(tmp_path: Path) -> None:
    output = tmp_path / "evaluate"
    output.mkdir()
    marker = output / ".evaluation-locks"
    marker.write_bytes(b"existing file")
    with patch("swebench.run_evaluation") as backend:
        with pytest.raises(PredictionInputError, match="lock.*manual"):
            run_evaluation(_input(tmp_path, "unused"), output, run_id="manual")
        backend.assert_not_called()
    assert marker.read_bytes() == b"existing file"
    assert not (output / "predictions.normalized.json").exists()
    assert not (output / "prediction-inputs").exists()
