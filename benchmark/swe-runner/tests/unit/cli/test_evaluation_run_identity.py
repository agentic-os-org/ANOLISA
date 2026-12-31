"""Automatic evaluation IDs are also namespaces for SWE-bench completion reports."""

import datetime
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from swe_runner import cli_commands
from swe_runner.cli import app


def test_default_evaluations_do_not_resume_other_predictions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FrozenClock(datetime.datetime):
        @classmethod
        def now(cls, tz: datetime.tzinfo | None = None) -> datetime.datetime:
            return cls(2026, 1, 8, 12, 3, 4, tzinfo=tz)

    monkeypatch.setattr(cli_commands, "datetime", SimpleNamespace(datetime=FrozenClock))
    evaluated = []
    ids = []

    def evaluate(
        predictions: Path, output: Path, *, run_id: str, **kwargs: object
    ) -> None:
        ids.append(run_id)
        row = json.loads(predictions.read_text(encoding="utf-8"))[0]
        # SWE-bench looks for a completion report under run/model/instance.
        report = (
            output
            / "logs"
            / run_id
            / row["model_name_or_path"]
            / row["instance_id"]
            / "report.json"
        )
        if report.exists():
            return
        report.parent.mkdir(parents=True)
        report.write_text(json.dumps({"patch": row["model_patch"]}), encoding="utf-8")
        evaluated.append(row["model_patch"])

    monkeypatch.setattr(cli_commands, "run_patch_evaluation", evaluate)
    runner = CliRunner()
    predictions = tmp_path / "predictions.json"
    args = [
        "evaluate",
        "--output",
        str(tmp_path / "out"),
        "--predictions",
        str(predictions),
    ]

    def submit(patch: str, *extra: str) -> None:
        predictions.write_text(
            json.dumps(
                [
                    {
                        "instance_id": "same-task",
                        "model_name_or_path": "same-model",
                        "model_patch": patch,
                    }
                ]
            ),
            encoding="utf-8",
        )
        result = runner.invoke(app, [*args, *extra])
        assert result.exit_code == 0, result.exception

    submit("first")
    submit("second")
    submit("resume-me", "--run-id", "manual")
    submit("resume-me", "--run-id", "manual")

    assert evaluated == ["first", "second", "resume-me"]
    assert len(set(ids[:2])) == 2
    assert ids[2:] == ["manual", "manual"]
