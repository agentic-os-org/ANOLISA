"""Targeted evaluation passes selected IDs to the real service and CLI."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from swe_runner import cli_commands
from swe_runner.cli import app
from swe_runner.evaluation import service


@pytest.fixture
def evaluation_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    calls = []
    environment_calls = []
    monkeypatch.setattr("swebench.run_evaluation", lambda **kwargs: calls.append((Path.cwd(), kwargs)))
    monkeypatch.setattr(service, "_install_swebench_rootless_copy_patch", lambda: environment_calls.append("patch"))
    monkeypatch.setattr(service, "_ensure_docker_host_for_rootless_context", lambda: environment_calls.append("docker"))
    monkeypatch.setattr(cli_commands, "setup_logging", lambda *args, **kwargs: None)
    predictions = tmp_path / "preds.json"
    predictions.write_text(
        json.dumps(
            {
                "i1": {"model_name_or_path": "org/model", "model_patch": "diff one"},
                "i2": {"model_name_or_path": "org/model", "model_patch": "diff two"},
                "empty": {"model_name_or_path": "org/model", "model_patch": ""},
            }
        ),
        encoding="utf-8",
    )
    return predictions, tmp_path / "out", calls, environment_calls


def test_service_selects_requested_order_and_deduplicates(evaluation_env):
    predictions, output, calls, environment_calls = evaluation_env
    original = predictions.read_bytes()
    previous = Path.cwd()
    service.run_evaluation(predictions, output, instance_ids=["i2", "i1", "i2"], workers=2, namespace=None)
    assert len(calls) == 1
    cwd, kwargs = calls[0]
    assert cwd == output
    assert kwargs["instance_ids"] == ["i2", "i1"]
    assert list(json.loads(Path(kwargs["predictions_path"]).read_text())) == ["i2", "i1"]
    assert kwargs["max_workers"] == 2
    assert kwargs["namespace"] is None
    assert environment_calls == ["patch", "docker"]
    assert predictions.read_bytes() == original
    assert Path.cwd() == previous


@pytest.mark.parametrize("requested", [["missing"], ["empty"], ["i1", "missing"], [], [""], ["  "], [None]])
def test_invalid_selection_precedes_harness_and_environment(evaluation_env, requested):
    predictions, output, calls, environment_calls = evaluation_env
    with pytest.raises(ValueError, match="[Ii]nstance|predictions"):
        service.run_evaluation(predictions, output, instance_ids=requested)
    assert calls == []
    assert environment_calls == []
    assert not output.exists()


def test_cli_selects_comma_separated_ids(evaluation_env):
    predictions, output, calls, _ = evaluation_env
    result = CliRunner().invoke(
        app,
        [
            "evaluate",
            "--predictions",
            str(predictions),
            "--output",
            str(output),
            "--instance-id",
            " i2, i1,i2 ",
            "--namespace",
            "none",
            "--run-id",
            "selected",
        ],
    )
    assert result.exit_code == 0, result.output
    assert calls[0][1]["instance_ids"] == ["i2", "i1"]
    assert calls[0][1]["run_id"] == "selected"
    assert calls[0][1]["namespace"] is None


@pytest.mark.parametrize("value", ["missing", "empty", "i1,missing", "", "i1,", ",i1"])
def test_cli_reports_invalid_selection_without_evaluation(evaluation_env, value):
    predictions, output, calls, environment_calls = evaluation_env
    result = CliRunner().invoke(
        app,
        [
            "evaluate",
            "--predictions",
            str(predictions),
            "--output",
            str(output),
            "-i",
            value,
        ],
    )
    assert result.exit_code == 1, result.output
    assert "instance" in result.output.lower() or "predictions" in result.output.lower()
    assert calls == []
    assert environment_calls == []


def test_default_evaluation_keeps_all_nonempty_predictions(evaluation_env):
    predictions, output, calls, _ = evaluation_env
    result = CliRunner().invoke(app, ["evaluate", "--predictions", str(predictions), "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert calls[0][1]["instance_ids"] == ["i1", "i2"]


def test_completed_patch_guard_applies_only_to_selected_instances(evaluation_env):
    from swebench.harness.constants import LOG_REPORT, RUN_EVALUATION_LOG_DIR

    predictions, output, calls, environment_calls = evaluation_env
    data = json.loads(predictions.read_text(encoding="utf-8"))
    data["i2"].update(instance_id="i2", model_name_or_path="org/model")
    predictions.write_text(json.dumps(data), encoding="utf-8")
    completed = output / RUN_EVALUATION_LOG_DIR / "trial" / "org__model" / "i2"
    completed.mkdir(parents=True)
    (completed / LOG_REPORT).write_text(json.dumps({"i2": {"resolved": True}}), encoding="utf-8")
    (completed / "patch.diff").write_text("old patch", encoding="utf-8")

    service.run_evaluation(predictions, output, instance_ids=["i1"], run_id="trial")
    assert calls[0][1]["instance_ids"] == ["i1"]
    published = output / "predictions.normalized.json"
    previous = published.read_bytes()
    environment_calls.clear()
    with pytest.raises(service.PredictionInputError, match="i2 differs"):
        service.run_evaluation(predictions, output, instance_ids=["i2"], run_id="trial")
    assert len(calls) == 1
    assert not environment_calls
    assert published.read_bytes() == previous


def test_different_selections_keep_independent_prediction_snapshots(evaluation_env):
    predictions, output, calls, _ = evaluation_env
    original = predictions.read_bytes()
    service.run_evaluation(predictions, output, instance_ids=["i1"])
    first = Path(calls[0][1]["predictions_path"])
    service.run_evaluation(predictions, output, instance_ids=["i2"])
    second = Path(calls[1][1]["predictions_path"])
    assert first != second
    assert list(json.loads(first.read_text(encoding="utf-8"))) == ["i1"]
    assert list(json.loads(second.read_text(encoding="utf-8"))) == ["i2"]
    assert predictions.read_bytes() == original


def test_model_consistency_check_only_considers_selected_predictions(evaluation_env):
    predictions, output, calls, _ = evaluation_env
    data = json.loads(predictions.read_text(encoding="utf-8"))
    data["i2"]["model_name_or_path"] = "other/model"
    predictions.write_text(json.dumps(data), encoding="utf-8")

    service.run_evaluation(predictions, output, instance_ids=["i2"])
    assert calls[0][1]["instance_ids"] == ["i2"]
    with pytest.raises(service.PredictionInputError):
        service.run_evaluation(predictions, output, instance_ids=["i1", "i2"])
    assert len(calls) == 1
