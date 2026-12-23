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

"""One SWE-bench summary must represent a single model."""

import json
from pathlib import Path

import pytest
from pytest_mock import MockerFixture
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.evaluation import PredictionInputError, run_evaluation

_PRED_I1 = {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff --git"}
_PRED_I2 = {"instance_id": "i2", "model_name_or_path": "cosh", "model_patch": "diff --git b"}


@pytest.mark.parametrize(
    ("shape", "first", "second"),
    [("list", "cosh", "openclaw"), ("mapping", "openclaw", "cosh"), ("jsonl", "lab/model", "lab__model")],
)
def test_evaluate_rejects_mixed_models_before_replacing_report(
    tmp_path: Path, mocker: MockerFixture, shape: str, first: str, second: str
) -> None:
    rows = [dict(_PRED_I1, model_name_or_path=first), dict(_PRED_I2, model_name_or_path=second)]
    source = tmp_path / ("preds.jsonl" if shape == "jsonl" else "preds.json")
    if shape == "jsonl":
        payload = "\n".join(map(json.dumps, rows))
    elif shape == "mapping":
        payload = json.dumps({row["instance_id"]: row for row in rows})
    else:
        payload = json.dumps(rows)
    source.write_text(payload, encoding="utf-8")
    output = tmp_path / "out/evaluate"
    output.mkdir(parents=True)
    summary = output / f"{first.replace('/', '__')}.saved.json"
    summary.write_bytes(b'{"resolved_ids": []}')
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"{}")
    backend = mocker.patch("swebench.run_evaluation")
    probe = mocker.patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context")

    result = CliRunner().invoke(app, ["evaluate", "-p", str(source), "-o", str(output.parent), "--run-id", "saved"])

    assert result.exit_code == 1, result.output
    assert "model_name_or_path" in result.output and "i1" in result.output and "i2" in result.output
    assert "separately" in result.output
    probe.assert_not_called()
    backend.assert_not_called()
    assert latest.read_bytes() == b"{}"
    assert summary.read_bytes() == b'{"resolved_ids": []}'
    assert not (output / "prediction-inputs").exists()


@pytest.mark.parametrize("model", [None, " ", 3, ["cosh"]])
def test_evaluate_requires_a_model_for_each_usable_patch(tmp_path: Path, mocker: MockerFixture, model: object) -> None:
    path = tmp_path / "input.json"
    path.write_text(json.dumps([_PRED_I1, dict(_PRED_I2, model_name_or_path=model)]), encoding="utf-8")
    mocker.patch("swebench.run_evaluation")
    with pytest.raises(PredictionInputError, match="model_name_or_path.*i2"):
        run_evaluation(path, tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_evaluate_checks_models_only_for_submitted_patches(tmp_path: Path, mocker: MockerFixture) -> None:
    path = tmp_path / "input.json"
    skipped = dict(_PRED_I1, instance_id="skipped", model_name_or_path="openclaw", model_patch=" ")
    path.write_text(json.dumps([skipped, _PRED_I1, _PRED_I2]), encoding="utf-8")
    backend = mocker.patch("swebench.run_evaluation")
    run_evaluation(path, tmp_path / "output")
    assert backend.call_args.kwargs["instance_ids"] == ["i1", "i2"]
    snapshot = Path(backend.call_args.kwargs["predictions_path"])
    assert json.loads(snapshot.read_text(encoding="utf-8")) == {"i1": _PRED_I1, "i2": _PRED_I2}
