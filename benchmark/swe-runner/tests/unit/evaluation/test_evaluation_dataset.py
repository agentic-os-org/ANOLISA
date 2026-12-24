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

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.common.dataset_registry import get_dataset_name

_LITE = json.dumps(get_dataset_name("lite"))


def _predictions(root: Path) -> Path:
    source = root / "preds.json"
    row = {"instance_id": "case-1", "model_name_or_path": "model", "model_patch": "diff\n"}
    source.write_text(json.dumps([row]), encoding="utf-8")
    return source


@pytest.mark.parametrize(
    "metadata",
    [
        '{"dataset": "other/tasks", "split": "test"}',
        f'{{"dataset": {_LITE}, "split": "dev"}}',
        f'{{"dataset": {_LITE}, "split": "test", "task_repo": "other/tasks"}}',
        f'{{"dataset": {_LITE}}}',
        "null",
        # A matching last value cannot identify the source of the saved pass.
        f'{{"dataset": "other/tasks", "dataset": {_LITE}, "split": "test"}}',
        f'{{"dataset": {_LITE}, "split": "dev", "split": "test"}}',
        f'{{"dataset": {_LITE}, "split": "test", "task_repo": "other/tasks", "task_repo": null}}',
    ],
)
def test_reject_incompatible_run_before_reusing_identical_patch(tmp_path: Path, metadata: str) -> None:
    source = _predictions(tmp_path)
    output = tmp_path / "evaluate"
    run = output / "logs/run_evaluation/manual"
    case = run / "model/case-1"
    case.mkdir(parents=True)
    (case / "report.json").write_bytes(b'{"case-1": {"resolved": true}}')
    (case / "patch.diff").write_bytes(b"diff\n")
    (run / "run.json").write_text(metadata, encoding="utf-8")
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"{}")
    saved = {path: path.read_bytes() for path in run.rglob("*") if path.is_file()}

    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, ["evaluate", "-p", str(source), "-o", str(tmp_path), "--run-id", "manual"])

    assert result.exit_code == 1, result.output
    assert "run.json" in result.output and "--run-id" in result.output
    backend.assert_not_called()
    assert {path: path.read_bytes() for path in saved} == saved
    assert latest.read_bytes() == b"{}"
    assert not (output / "prediction-inputs").exists()


@pytest.mark.parametrize("record", [b"{", b"\xff", b'{"dataset": "other/tasks", "split": "test"}'])
def test_protect_run_metadata_even_without_overlapping_reports(tmp_path: Path, record: bytes) -> None:
    source = _predictions(tmp_path)
    run = tmp_path / "evaluate/logs/run_evaluation/manual"
    run.mkdir(parents=True)
    (run / "run.json").write_bytes(record)
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "--run-id"]
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, [*args, "manual"])
        assert result.exit_code == 1 and "--run-id" in result.output
        backend.assert_not_called()
        assert (run / "run.json").read_bytes() == record
        fresh = CliRunner().invoke(app, [*args, "fresh"])
        assert fresh.exit_code == 0, fresh.exception
        assert backend.call_count == 1


@pytest.mark.parametrize("local", [False, True])
def test_resume_compares_the_dataset_passed_to_the_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    source = _predictions(tmp_path)
    run = tmp_path / "evaluate/logs/run_evaluation/manual"
    run.mkdir(parents=True)
    subset = "./tasks.json" if local else "lite"
    dataset = str(Path(subset).resolve()) if local else get_dataset_name(subset)
    metadata = {"dataset": dataset, "split": "dev", "task_repo": None, "created_at": "2026-01-01"}
    (run / "run.json").write_text(json.dumps(metadata), encoding="utf-8")
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", subset, "--split", "dev", "--run-id", "manual"]
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.exception
    assert backend.call_args.kwargs["dataset_name"] == dataset
    assert backend.call_args.kwargs["split"] == "dev"


@pytest.mark.parametrize("suffix", [".json", ".jsonl", ".parquet"])
def test_local_dataset_revision_cannot_reuse_a_pass(tmp_path: Path, suffix: str) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / f"tasks{suffix}"
    # The backend is stubbed here: all three file formats must be compared as bytes.
    dataset.write_bytes(b'{"instance_id":"case-1","test_patch":"v1"}')
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id"]
    output = tmp_path / "evaluate"
    run = output / "logs/run_evaluation/manual"
    with patch("swebench.run_evaluation") as backend:
        first = CliRunner().invoke(app, [*args, "manual"])
        assert first.exit_code == 0, first.exception
        case = run / "model/case-1"
        case.mkdir(parents=True)
        (case / "report.json").write_bytes(b'{"case-1": {"resolved": true}}')
        (case / "patch.diff").write_bytes(b"diff\n")
        (run / "run.json").write_text(json.dumps({"dataset": str(dataset.resolve()), "split": "test"}))
        repeat = CliRunner().invoke(app, [*args, "manual"])
        assert repeat.exit_code == 0, repeat.exception
        assert backend.call_count == 2

        dataset.write_bytes(dataset.read_bytes().replace(b"v1", b"v2"))
        latest = output / "predictions.normalized.json"
        latest.write_bytes(b"previous result")
        saved = {path: path.read_bytes() for path in run.rglob("*") if path.is_file()}
        changed = CliRunner().invoke(app, [*args, "manual"])
        assert changed.exit_code == 1, changed.output
        assert "dataset" in changed.output and "--run-id" in changed.output
        assert backend.call_count == 2
        assert latest.read_bytes() == b"previous result"
        assert {path: path.read_bytes() for path in saved} == saved
        fresh = CliRunner().invoke(app, [*args, "fresh"])
        assert fresh.exit_code == 0, fresh.exception
        assert backend.call_count == 3


@pytest.mark.parametrize("damage", ["missing-source", "bad-digest", "directory", "other-source"])
def test_unverifiable_local_dataset_does_not_replace_record(tmp_path: Path, damage: str) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / "cases.json"
    dataset.write_bytes(b"[]")
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]
    run = tmp_path / "evaluate/logs/run_evaluation/manual"
    with patch("swebench.run_evaluation") as backend:
        assert CliRunner().invoke(app, args).exit_code == 0
        record = run / "local-dataset.sha256"
        if damage == "missing-source":
            dataset.unlink()
        elif damage == "other-source":
            args[args.index(str(dataset))] = "lite"  # Older harnesses leave no run.json.
        elif damage == "bad-digest":
            record.write_bytes(b"truncated")
        else:
            record.unlink()
            record.mkdir()
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1 and "--run-id" in result.output
        assert backend.call_count == 1
        if damage == "bad-digest":
            assert record.read_bytes() == b"truncated"


def test_do_not_certify_an_old_local_run_with_todays_data(tmp_path: Path) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / "cases.json"
    dataset.write_bytes(b"[]")
    run = tmp_path / "evaluate/logs/run_evaluation/manual"
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"dataset": str(dataset.resolve()), "split": "test"}))
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]
    with patch("swebench.run_evaluation") as backend:
        assert CliRunner().invoke(app, args).exit_code == 0
        backend.assert_called_once()
    assert not (run / "local-dataset.sha256").exists()


def test_concurrent_local_run_keeps_the_first_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / "cases.json"
    dataset.write_bytes(b"[]")
    record = tmp_path / "evaluate/logs/run_evaluation/manual/local-dataset.sha256"
    original_open = Path.open

    def start_another_run(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if path == record and mode == "xb":
            record.write_bytes(b"0" * 64)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", start_another_run)
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, args)
    assert result.exit_code == 1 and "--run-id" in result.output
    backend.assert_not_called()
    assert record.read_bytes() == b"0" * 64
