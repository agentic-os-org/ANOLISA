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


@pytest.mark.parametrize("field", ["model_patch", "instance_id", "model_name_or_path"])
def test_evaluate_rejects_unpaired_surrogates_before_publication(
    tmp_path: Path, mocker: MockerFixture, field: str
) -> None:
    source = tmp_path / "preds.jsonl"
    source.write_text(json.dumps({**_PRED_I1, field: "bad\ud800"}), encoding="ascii")
    output = tmp_path / "output"
    output.mkdir()
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"{}")
    backend = mocker.patch("swebench.run_evaluation")

    with pytest.raises(PredictionInputError, match=field + ".*UTF-8"):
        run_evaluation(source, output)
    backend.assert_not_called()
    assert list(output.iterdir()) == [latest]
    assert latest.read_bytes() == b"{}"


def test_evaluate_preserves_paired_surrogates(tmp_path: Path, mocker: MockerFixture) -> None:
    source = tmp_path / "preds.json"
    row = dict(_PRED_I1, model_patch="+\U0001f680")
    source.write_text(json.dumps([row]), encoding="ascii")
    backend = mocker.patch("swebench.run_evaluation")
    run_evaluation(source, tmp_path / "output")
    snapshot = Path(backend.call_args.kwargs["predictions_path"])
    assert json.loads(snapshot.read_bytes()) == {"i1": row}


def test_evaluate_checks_models_only_for_submitted_patches(tmp_path: Path, mocker: MockerFixture) -> None:
    path = tmp_path / "input.json"
    skipped = dict(_PRED_I1, instance_id="skipped", model_name_or_path="openclaw", model_patch=" ")
    path.write_text(json.dumps([skipped, _PRED_I1, _PRED_I2]), encoding="utf-8")
    backend = mocker.patch("swebench.run_evaluation")
    run_evaluation(path, tmp_path / "output")
    assert backend.call_args.kwargs["instance_ids"] == ["i1", "i2"]
    snapshot = Path(backend.call_args.kwargs["predictions_path"])
    assert json.loads(snapshot.read_text(encoding="utf-8")) == {"i1": _PRED_I1, "i2": _PRED_I2}


@pytest.mark.parametrize("kind", ["predictions", "dataset", "hardlink", "symlink"])
def test_summary_cannot_overwrite_grading_inputs(tmp_path: Path, mocker: MockerFixture, kind: str) -> None:
    output = tmp_path / "out/evaluate"
    output.mkdir(parents=True)
    report = output / "org__model.dev.json"
    source = report if kind == "predictions" else tmp_path / "preds.json"
    dataset = report if kind == "dataset" else tmp_path / "cases.json"
    source.write_text(json.dumps([dict(_PRED_I1, model_name_or_path="org/model")]), encoding="utf-8")
    dataset.write_bytes(b'[{"instance_id": "i1"}]')
    try:
        if kind == "hardlink":
            report.hardlink_to(dataset)
        elif kind == "symlink":
            report.symlink_to(source)
    except OSError as exc:
        pytest.skip(f"Cannot create {kind} on this filesystem: {exc}")
    before = source.read_bytes(), dataset.read_bytes()
    backend = mocker.patch("swebench.run_evaluation")

    args = ["evaluate", "-p", str(source), "-s", str(dataset), "-o", str(output.parent), "--run-id", "dev"]
    result = CliRunner().invoke(app, args)

    assert result.exit_code == 1, result.output
    assert "report" in result.output and "--run-id" in result.output
    backend.assert_not_called()
    assert (source.read_bytes(), dataset.read_bytes()) == before
    assert not (output / "prediction-inputs").exists()
    assert not (output / "logs/run_evaluation/dev").exists()


@pytest.mark.parametrize("run_id", ["normalized", "Normalized"])
def test_summary_cannot_replace_the_latest_predictions(tmp_path: Path, mocker: MockerFixture, run_id: str) -> None:
    source = tmp_path / "preds.json"
    source.write_text(json.dumps([dict(_PRED_I1, model_name_or_path="predictions")]), encoding="utf-8")
    backend = mocker.patch("swebench.run_evaluation")

    with pytest.raises(PredictionInputError, match=r"predictions\.normalized\.json"):
        run_evaluation(source, tmp_path, run_id=run_id)
    backend.assert_not_called()
    assert not (tmp_path / "predictions.normalized.json").exists()


def test_can_refresh_a_distinct_report_with_the_same_basename(tmp_path: Path, mocker: MockerFixture) -> None:
    output = tmp_path / "out"
    output.mkdir()
    source = tmp_path / "org__model.dev.json"
    row = dict(_PRED_I1, model_name_or_path="org/model")
    source.write_text(json.dumps([row]), encoding="utf-8")
    report = output / source.name
    report.write_bytes(b"{}")

    def report_only(*, run_id: str, **_kwargs: object) -> None:
        from swebench.harness.reporting import make_run_report

        make_run_report({"i1": row}, [{"instance_id": "i1"}], run_id)

    mocker.patch("swebench.run_evaluation", side_effect=report_only)
    run_evaluation(source, output, run_id="dev")

    assert json.loads(report.read_bytes())["submitted_instances"] == 1
    assert json.loads(source.read_bytes()) == [row]


@pytest.mark.parametrize("shape", ["list", "mapping", "jsonl"])
def test_parallel_container_names_must_be_distinct(tmp_path: Path, mocker: MockerFixture, shape: str) -> None:
    rows = [dict(_PRED_I1, instance_id="demo__Lib-1"), dict(_PRED_I2, instance_id="demo__lib-1")]
    source = tmp_path / ("preds.jsonl" if shape == "jsonl" else "preds.json")
    if shape == "jsonl":
        payload = "\n".join(map(json.dumps, rows))
    else:
        payload = json.dumps({row["instance_id"]: row for row in rows} if shape == "mapping" else rows)
    source.write_text(payload, encoding="utf-8")
    output = tmp_path / "out/evaluate"
    output.mkdir(parents=True)
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"{}")
    backend = mocker.patch("swebench.run_evaluation")
    probe = mocker.patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context")

    result = CliRunner().invoke(app, ["evaluate", "-p", str(source), "-o", str(output.parent), "-w", "2"])

    assert result.exit_code == 1, result.output
    assert "demo__Lib-1" in result.output and "demo__lib-1" in result.output
    assert "--workers 1" in result.output
    assert not (output / "prediction-inputs").exists()
    assert latest.read_bytes() == b"{}"
    probe.assert_not_called()
    backend.assert_not_called()


@pytest.mark.parametrize(("workers", "patch"), [(1, "other patch"), (2, " ")])
def test_parallel_container_check_keeps_usable_ids(
    tmp_path: Path, mocker: MockerFixture, workers: int, patch: str
) -> None:
    rows = [dict(_PRED_I1, instance_id="Repo-1"), dict(_PRED_I2, instance_id="repo-1", model_patch=patch)]
    path = tmp_path / "preds.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    backend = mocker.patch("swebench.run_evaluation")
    mocker.patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context")

    mocker.patch("swe_runner.evaluation.service._case_insensitive_logs", return_value=False)
    run_evaluation(path, tmp_path / "out", workers=workers)

    assert backend.call_args.kwargs["instance_ids"] == (["Repo-1", "repo-1"] if patch.strip() else ["Repo-1"])


def test_serial_log_probe_failure_is_retryable(tmp_path: Path, mocker: MockerFixture) -> None:
    source = tmp_path / "preds.json"
    rows = [dict(_PRED_I1, instance_id="Repo-1"), dict(_PRED_I2, instance_id="repo-1")]
    source.write_text(json.dumps(rows), encoding="utf-8")
    output = tmp_path / "out"
    backend = mocker.patch("swebench.run_evaluation")
    mocker.patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context")
    probe = mocker.patch("swe_runner.evaluation.service.tempfile.NamedTemporaryFile", side_effect=PermissionError())

    with pytest.raises(PredictionInputError, match="case sensitivity"):
        run_evaluation(source, output, workers=1)
    backend.assert_not_called()
    assert not (output / "predictions.normalized.json").exists()
    mocker.stop(probe)

    source.write_text(json.dumps(rows[:1]), encoding="utf-8")
    run_evaluation(source, output, workers=1)
    assert backend.call_args.kwargs["instance_ids"] == ["Repo-1"]


def test_serial_case_collision_preserves_grading_inputs(tmp_path: Path, mocker: MockerFixture) -> None:
    source = tmp_path / "preds.json"
    rows = [dict(_PRED_I1, instance_id="demo__Lib-1"), dict(_PRED_I2, instance_id="demo__lib-1")]
    source.write_text(json.dumps(rows), encoding="utf-8")
    output = tmp_path / "out/evaluate"
    output.mkdir(parents=True)
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"{}")
    backend = mocker.patch("swebench.run_evaluation")
    probe = mocker.patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context")

    result = CliRunner().invoke(app, ["evaluate", "-p", str(source), "-o", str(output.parent), "-w", "1"])

    if not (output / "PREDICTIONS.NORMALIZED.JSON").exists():
        assert result.exit_code == 0, result.output
        assert backend.call_args.kwargs["instance_ids"] == ["demo__Lib-1", "demo__lib-1"]
        return
    assert result.exit_code == 1, result.output
    assert "demo__Lib-1" in result.output and "demo__lib-1" in result.output
    assert "report.json" in result.output and "separate run IDs" in result.output
    assert latest.read_bytes() == b"{}"
    assert not (output / "prediction-inputs").exists()
    assert not (output / "logs").exists()
    assert not (output / ".report-owners").exists()
    assert not list(output.glob(".swe-case-*"))
    backend.assert_not_called()
    probe.assert_not_called()


@pytest.mark.parametrize(
    ("model", "run_id", "other_model", "other_run"),
    [("agent.v2", "test", "agent", "v2.test"), ("org/model", "test", "org__model", "test")],
)
def test_report_belongs_to_its_original_model_and_run(
    tmp_path: Path, mocker: MockerFixture, model: str, run_id: str, other_model: str, other_run: str
) -> None:
    from swebench.harness.reporting import make_run_report

    output = tmp_path / "out"
    source = tmp_path / "preds.json"

    def report_only(*, predictions_path: str, run_id: str, **_kwargs: object) -> None:
        predictions = json.loads(Path(predictions_path).read_bytes())
        make_run_report(predictions, [{"instance_id": "i1"}, {"instance_id": "i2"}], run_id)

    backend = mocker.patch("swebench.run_evaluation", side_effect=report_only)
    source.write_text(json.dumps([dict(_PRED_I1, model_name_or_path=model)]), encoding="utf-8")
    run_evaluation(source, output, run_id=run_id)
    run_evaluation(source, output, run_id=run_id)
    report = output / f"{model.replace('/', '__')}.{run_id}.json"
    latest = output / "predictions.normalized.json"
    before = report.read_bytes(), latest.read_bytes()

    source.write_text(json.dumps([dict(_PRED_I2, model_name_or_path=other_model)]), encoding="utf-8")
    with pytest.raises(PredictionInputError, match="report.*--run-id"):
        run_evaluation(source, output, run_id=other_run)
    assert backend.call_count == 2
    assert (report.read_bytes(), latest.read_bytes()) == before

    run_evaluation(source, output, run_id="separate")
    assert report.read_bytes() == before[0]
    assert backend.call_count == 3


def test_harness_report_can_mix_a_verdict_and_worker_error(tmp_path: Path, mocker: MockerFixture) -> None:
    from swebench.harness.constants import LOG_REPORT, RUN_EVALUATION_LOG_DIR
    from swebench.harness.reporting import make_run_report

    def report_only(*, predictions_path: str, run_id: str, **_kwargs: object) -> Path:
        predictions = json.loads(Path(predictions_path).read_bytes())
        verdict = RUN_EVALUATION_LOG_DIR / run_id / "cosh" / "i1" / LOG_REPORT
        verdict.parent.mkdir(parents=True, exist_ok=True)
        verdict.write_text('{"i1":{"resolved":false}}', encoding="utf-8")
        rows = [{"instance_id": key} for key in ("i1", "i2", "unsubmitted")]
        return make_run_report(predictions, rows, run_id)

    source = tmp_path / "preds.json"
    source.write_text(json.dumps([_PRED_I1, _PRED_I2]), encoding="utf-8")
    mocker.patch("swebench.run_evaluation", side_effect=report_only)
    run_evaluation(source, tmp_path / "out", run_id="mixed")
    report = json.loads((tmp_path / "out/cosh.mixed.json").read_bytes())
    assert report["unresolved_ids"] == ["i1"]
    assert report["error_ids"] == ["i2"]
    assert report["incomplete_ids"] == ["unsubmitted"]



def test_interrupted_evaluation_keeps_its_report_name(tmp_path: Path, mocker: MockerFixture) -> None:
    source = tmp_path / "preds.json"
    dataset = tmp_path / "cases.json"
    dataset.write_bytes(b'[{"instance_id": "i1"}]')
    output = tmp_path / "out"
    source.write_text(json.dumps([dict(_PRED_I1, model_name_or_path="agent.v2")]), encoding="utf-8")
    backend = mocker.patch("swebench.run_evaluation", side_effect=RuntimeError("interrupted"))
    with pytest.raises(RuntimeError, match="interrupted"):
        run_evaluation(source, output, run_id="test")
    assert not (output / "agent.v2.test.json").exists()

    source.write_text(json.dumps([dict(_PRED_I1, model_name_or_path="agent")]), encoding="utf-8")
    with pytest.raises(PredictionInputError, match="report"):
        run_evaluation(source, output, run_id="v2.test", subset=str(dataset))
    assert not (output / "logs/run_evaluation/v2.test").exists()

    record = output / ".report-owners/agent.v2.test.json"
    record.write_bytes(b"")
    with pytest.raises(PredictionInputError, match="report"):
        run_evaluation(source, output, run_id="v2.test")
    assert record.read_bytes() == b""
    backend.assert_called_once()
