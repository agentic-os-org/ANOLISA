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

"""Missing or unreadable local --subset paths fail without a traceback."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.common.dataset_splits import local_dataset_files

runner = CliRunner()


def _write_preds(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "d"}}
    path.write_text(json.dumps(payload), encoding="utf-8")


def _missing_subsets(tmp_path: Path) -> dict[str, str]:
    blocker = tmp_path / "blocker"
    blocker.write_text("f", encoding="utf-8")
    return {
        "missing-dir": str(tmp_path / "missing-dir") + "/",
        "missing-json": str(tmp_path / "missing.json"),
        "missing-plain": str(tmp_path / "missing-plain"),
        "file-ancestor": str(blocker / "sub"),
    }


@pytest.mark.parametrize("kind", ["missing-dir", "missing-json", "missing-plain", "file-ancestor"])
def test_evaluate_rejects_missing_local_dataset_before_logging(tmp_path: Path, kind: str) -> None:
    preds = tmp_path / "preds.json"
    _write_preds(preds)
    out = tmp_path / "out"
    subset = _missing_subsets(tmp_path)[kind]
    with (
        patch("swe_runner.cli_commands.setup_logging", side_effect=AssertionError("unexpected setup_logging")),
        patch("swe_runner.cli_commands.run_patch_evaluation", side_effect=AssertionError("unexpected eval")),
    ):
        result = runner.invoke(app, ["evaluate", "--predictions", str(preds), "--subset", subset, "--output", str(out)])
    assert result.exit_code == 1
    assert "Local dataset path not found" in result.output
    assert "Traceback" not in result.output
    assert not (out / "evaluate" / "swe-runner.evaluate.log").exists()


@pytest.mark.parametrize("kind", ["missing-dir", "missing-json", "missing-plain", "file-ancestor"])
def test_run_rejects_missing_local_dataset_before_logging(tmp_path: Path, kind: str) -> None:
    out = tmp_path / "out"
    subset = _missing_subsets(tmp_path)[kind]
    with (
        patch("swe_runner.cli_commands.setup_logging", side_effect=AssertionError("unexpected setup_logging")),
        patch("swe_runner.cli_commands.RunSession", side_effect=AssertionError("unexpected RunSession")),
    ):
        result = runner.invoke(app, ["run", "--agent", "cosh", "--subset", subset, "--output", str(out)])
    assert result.exit_code == 1
    assert "Local dataset path not found" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("error", [FileNotFoundError("Couldn't find any data file"), PermissionError("denied")])
def test_evaluate_reports_dataset_oserror_without_traceback(tmp_path: Path, error: OSError) -> None:
    preds = tmp_path / "preds.json"
    _write_preds(preds)
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text('{"instance_id": "i1"}\n', encoding="utf-8")
    with (
        patch("swe_runner.cli_commands.setup_logging"),
        patch("swe_runner.cli_commands.run_patch_evaluation", side_effect=error),
    ):
        result = runner.invoke(
            app, ["evaluate", "--predictions", str(preds), "--subset", str(dataset), "--output", str(tmp_path)]
        )
    assert result.exit_code == 1
    assert str(error) in result.output
    assert "Traceback" not in result.output


def test_run_reports_dataset_oserror_without_traceback(tmp_path: Path) -> None:
    out = tmp_path / "out"
    error = FileNotFoundError("Couldn't find any data file")
    with (
        patch("swe_runner.cli_commands.setup_logging"),
        patch("swe_runner.cli_commands.RunSession") as session,
    ):
        session.return_value.execute.side_effect = error
        result = runner.invoke(app, ["run", "--agent", "cosh", "--subset", "lite", "--output", str(out)])
    assert result.exit_code == 1
    assert str(error) in result.output
    assert "Traceback" not in result.output


def test_local_dataset_files_keeps_hub_ids_and_globs(tmp_path: Path) -> None:
    assert local_dataset_files("lite", "test") == []
    assert local_dataset_files("org/custom-dataset", "test") == []
    pattern = tmp_path / "cases-*.jsonl"
    assert local_dataset_files(str(pattern), "test") == [pattern.resolve()]
