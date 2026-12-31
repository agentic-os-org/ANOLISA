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

import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.common.dataset_registry import get_dataset_name
from swe_runner.evaluation import PredictionInputError, run_evaluation, service

_LITE = json.dumps(get_dataset_name("lite"))


def _predictions(root: Path) -> Path:
    source = root / "preds.json"
    row = {"instance_id": "case-1", "model_name_or_path": "model", "model_patch": "diff\n"}
    source.write_text(json.dumps([row]), encoding="utf-8")
    return source


@pytest.mark.parametrize("kind", ["direct", "symlink", "hardlink", "separate"])
def test_latest_predictions_cannot_replace_grading_data(tmp_path: Path, kind: str) -> None:
    output = tmp_path / "evaluate"
    output.mkdir()
    latest = output / "predictions.normalized.json"
    original = b'[{"instance_id":"case-1","base_commit":"abc"}]'
    latest.write_bytes(original)
    dataset = tmp_path / "cases.json"
    if kind == "direct":
        dataset = latest
    elif kind == "separate":
        dataset.write_bytes(original)
    else:
        try:
            if kind == "symlink":
                dataset.symlink_to(latest)
            else:
                dataset.hardlink_to(latest)
        except OSError as exc:
            pytest.skip(str(exc))

    predictions = _predictions(tmp_path)
    with patch("swebench.run_evaluation") as backend:
        if kind == "separate":
            run_evaluation(predictions, output, subset=str(dataset))
            backend.assert_called_once()
            assert json.loads(latest.read_bytes())["case-1"]["model_patch"] == "diff\n"
        else:
            with pytest.raises(PredictionInputError, match="predictions.normalized.json.*--output"):
                run_evaluation(predictions, output, subset=str(dataset))
            backend.assert_not_called()
            assert list(output.iterdir()) == [latest]
            assert latest.read_bytes() == original
    assert dataset.read_bytes() == original


@pytest.mark.parametrize(
    "metadata",
    [
        '{"dataset": "other/tasks", "split": "test"}',
        f'{{"dataset": {_LITE}, "split": "dev"}}',
        f'{{"dataset": {_LITE}, "split": "test", "task_repo": "other/tasks"}}',
        f'\ufeff{{"dataset": {_LITE}, "split": "test"}}',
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


def test_retry_does_not_rewrite_shared_run_metadata(tmp_path: Path) -> None:
    source = _predictions(tmp_path)
    output = tmp_path / "evaluate"
    run = output / "logs/run_evaluation/retry"
    run.mkdir(parents=True)
    saved = tmp_path / "original.json"
    record = f'{{"dataset": {_LITE}, "split": "test"}}'.encode()
    saved.write_bytes(record)
    try:
        (run / "run.json").hardlink_to(saved)
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")

    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, ["evaluate", "-p", str(source), "-o", str(tmp_path), "--run-id", "retry"])

    assert result.exit_code == 1, result.output
    assert "run.json" in result.output and "--run-id" in result.output
    backend.assert_not_called()
    assert saved.read_bytes() == record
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
    if local:
        _write_cases(Path(dataset), [{"instance_id": "case-1"}])
    metadata = {"dataset": dataset, "split": "dev", "task_repo": None, "created_at": "2026-01-01"}
    (run / "run.json").write_text(json.dumps(metadata), encoding="utf-8")
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", subset, "--split", "dev", "--run-id", "manual"]
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.exception
    assert backend.call_args.kwargs["dataset_name"] == dataset
    assert backend.call_args.kwargs["split"] == "dev"


@pytest.mark.parametrize(
    ("selected", "other", "split"),
    [
        ("cases[1].parquet", "cases1.parquet", "test"),
        ("set[1]/tasks.parquet", "set1/tasks.parquet", "test"),
        ("cases[1]", "cases1/test.parquet", "test"),
        ("tasks", "tasks/dev1.parquet", "dev[1]"),
    ],
)
def test_evaluate_reads_the_parquet_file_it_fingerprints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected: str, other: str, split: str
) -> None:
    pytest.importorskip("swebench", minversion="5.0.0", reason="Single-file Parquet evaluation requires SWE-bench 5")
    from swebench.harness.utils import load_swebench_dataset

    monkeypatch.chdir(tmp_path)
    source = _predictions(tmp_path)
    dataset = tmp_path / selected
    if dataset.suffix != ".parquet":
        dataset /= f"{split}.parquet"
    for path, patch_text in [(dataset, "requested"), (tmp_path / other, "sibling")]:
        path.parent.mkdir(exist_ok=True)
        pq.write_table(pa.Table.from_pylist([{"instance_id": "case-1", "test_patch": patch_text}]), path)

    run = tmp_path / "evaluate/logs/run_evaluation/manual"
    loaded = []

    def read_dataset(*, dataset_name: str, split: str, instance_ids: list[str], **kwargs: object) -> None:
        loaded.extend(load_swebench_dataset(dataset_name, split, instance_ids))
        run.mkdir(parents=True, exist_ok=True)
        (run / "run.json").write_text(json.dumps({"dataset": dataset_name, "split": split}), encoding="utf-8")

    monkeypatch.setattr("swebench.run_evaluation", read_dataset)
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", selected, "--run-id", "manual"]
    args.extend(["--split", split])
    for _ in range(2):
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0, result.exception
    assert loaded == [{"instance_id": "case-1", "test_patch": "requested"}] * 2
    assert (run / "local-dataset.sha256").read_text() == hashlib.sha256(dataset.read_bytes()).hexdigest()

    dataset.write_bytes(b"changed")
    changed = CliRunner().invoke(app, args)
    assert changed.exit_code == 1 and "--run-id" in changed.output
    assert len(loaded) == 2


def test_plain_split_keeps_directory_run_identity(tmp_path: Path) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / "tasks"
    dataset.mkdir()
    _write_cases(dataset / "test.parquet", [{"instance_id": "case-1"}])
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.exception
    assert backend.call_args.kwargs["dataset_name"] == str(dataset.resolve())


@pytest.mark.parametrize("directory", [False, True])
def test_reject_ambiguous_prior_parquet_run(tmp_path: Path, directory: bool) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / ("cases[1]" if directory else "cases[1].parquet")
    if directory:
        dataset.mkdir()
        (dataset / "test.parquet").touch()
    else:
        dataset.touch()
    run = tmp_path / "evaluate/logs/run_evaluation/manual"
    run.mkdir(parents=True)
    metadata = json.dumps({"dataset": str(dataset.resolve()), "split": "test"})
    (run / "run.json").write_text(metadata, encoding="utf-8")
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, args)
    assert result.exit_code == 1 and "--run-id" in result.output
    backend.assert_not_called()
    assert (run / "run.json").read_text(encoding="utf-8") == metadata
    assert not (tmp_path / "evaluate/predictions.normalized.json").exists()


@pytest.mark.parametrize(
    ("subset", "repo"),
    [
        ("lite", get_dataset_name("lite")),
        ("org/tasks", "org/tasks"),
        *[(name, get_dataset_name("full")) for name in ("SWE-bench", "swebench", "swe_bench")],
        *[
            (name, get_dataset_name("lite"))
            for name in ("swe-bench-lite", "SWEbench-Lite", "swe_bench_lite", "swe-bench_lite", "LITE")
        ],
    ],
)
def test_output_copy_cannot_shadow_hosted_dataset(tmp_path: Path, subset: str, repo: str) -> None:
    source = _predictions(tmp_path)
    output = tmp_path / "evaluate"
    local = output / repo
    local.mkdir(parents=True)
    _write_cases(local / "test.parquet", [{"instance_id": "case-1", "base_commit": "local"}])
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"{}")
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "--subset"]
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, [*args, subset])
        assert result.exit_code == 1, result.output
        assert repo in result.output and "--output" in result.output
        backend.assert_not_called()
        assert latest.read_bytes() == b"{}"
        assert not (output / "prediction-inputs").exists()

        # An explicit selection of the very same directory is unambiguous.
        result = CliRunner().invoke(app, [*args, str(local)])
        assert result.exit_code == 0, result.output
        assert backend.call_args.kwargs["dataset_name"] == str(local.resolve())


@pytest.mark.parametrize("subset", ["SWEbench-Lite", "org/swebench"])
def test_harness_shorthand_preserves_clean_run_identity(tmp_path: Path, subset: str) -> None:
    source = _predictions(tmp_path)
    # The full benchmark must not shadow Lite or a similarly named custom repository.
    (tmp_path / "evaluate" / get_dataset_name("full")).mkdir(parents=True)
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "--subset", subset]
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert backend.call_args.kwargs["dataset_name"] == subset


def _write_cases(dataset: Path, rows: list[dict[str, Any]]) -> None:
    if dataset.suffix == ".parquet":
        pq.write_table(pa.Table.from_pylist(rows), dataset, row_group_size=1)
    elif dataset.suffix == ".jsonl":
        dataset.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    else:
        dataset.write_text(json.dumps(rows), encoding="utf-8")


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
@pytest.mark.parametrize("field", ["test_patch", "instance_id"])
def test_duplicate_grading_field_keeps_run_available(tmp_path: Path, suffix: str, field: str) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / f"tasks{suffix}"
    row = f'{{"{field}":"old","instance_id":"case-1","test_patch":"new"}}'
    dataset.write_text(f"[{row}]" if suffix == ".json" else row, encoding="utf-8")
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]

    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1, result.output
        assert "duplicate" in result.output.lower() and field in result.output
        backend.assert_not_called()
        assert not (tmp_path / "evaluate/logs/run_evaluation/manual").exists()

        _write_cases(dataset, [{"instance_id": "case-1", "test_patch": "new"}])
        assert CliRunner().invoke(app, args).exit_code == 0
        backend.assert_called_once()


@pytest.mark.parametrize("suffix", [".json", ".jsonl", ".parquet"])
def test_duplicate_dataset_rows_cannot_share_a_verdict(tmp_path: Path, suffix: str) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / f"tasks[1]{suffix}"
    first = {"instance_id": "case-1", "test_patch": "first"}
    second = {"instance_id": "case-1", "test_patch": "second"}
    other = {"instance_id": "case-2", "test_patch": "other"}
    _write_cases(dataset, [first, other, second])
    output = tmp_path / "evaluate"
    output.mkdir()
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"previous")
    run = output / "logs/run_evaluation/manual"
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]

    with patch("swebench.run_evaluation") as backend:
        rejected = CliRunner().invoke(app, args)
        assert rejected.exit_code == 1, rejected.output
        assert "duplicate" in rejected.output.lower() and "case-1" in rejected.output
        backend.assert_not_called()
        assert latest.read_bytes() == b"previous"
        assert not run.exists()
        assert not (output / "prediction-inputs").exists()

        # The same run ID works once the selected task is unique.
        _write_cases(dataset, [first, other, other])
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0, result.exception
        assert backend.call_args.kwargs["instance_ids"] == ["case-1"]


@pytest.mark.parametrize(
    ("suffix", "data"),
    [
        (".json", '\ufeff[{"instance_id":"case-1"}]'),
        (".jsonl", '\ufeff{"instance_id":"case-1"}\n'),
        (".jsonl", '{"instance_id":"case-1"}\n\n'),
        (".jsonl", ' \t\r\n{"instance_id":"case-1"}\r\n'),
        (".jsonl", '{"instance_id":"case-1","problem_statement":"start\u2028end"}\n'),
    ],
)
def test_unreadable_dataset_does_not_bind_run_id(tmp_path: Path, suffix: str, data: str) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / f"tasks{suffix}"
    dataset.write_bytes(data.encode("utf-8"))
    output = tmp_path / "evaluate"
    output.mkdir()
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"previous")
    run = output / "logs/run_evaluation/manual"
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]

    with patch("swebench.run_evaluation") as backend:
        rejected = CliRunner().invoke(app, args)
        assert rejected.exit_code == 1, rejected.output
        assert "dataset" in rejected.output and "BOM" in rejected.output
        backend.assert_not_called()
        assert latest.read_bytes() == b"previous"
        assert not run.exists()
        assert not (output / "prediction-inputs").exists()

        _write_cases(dataset, [{"instance_id": "case-1", "problem_statement": "start\u2028end"}])
        retry = CliRunner().invoke(app, args)
        assert retry.exit_code == 0, retry.exception
        backend.assert_called_once()
        assert (run / "local-dataset.sha256").read_text() == hashlib.sha256(dataset.read_bytes()).hexdigest()


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
@pytest.mark.parametrize("bad_id", [["case-2"], {"id": "case-2"}])
def test_unhashable_dataset_id_keeps_run_available(tmp_path: Path, suffix: str, bad_id: object) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / f"tasks{suffix}"
    selected = {"instance_id": "case-1"}
    _write_cases(dataset, [selected, {"instance_id": bad_id}])
    output = tmp_path / "evaluate"
    output.mkdir()
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"previous")
    run = output / "logs/run_evaluation/manual"
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]

    with patch("swebench.run_evaluation") as backend:
        rejected = CliRunner().invoke(app, args)
        assert rejected.exit_code == 1, rejected.output
        assert "instance_id" in rejected.output and "row 2" in rejected.output
        backend.assert_not_called()
        assert latest.read_bytes() == b"previous"
        assert not run.exists()
        assert not (output / "prediction-inputs").exists()

        # SWE-bench can still filter out unselected scalar IDs.
        _write_cases(dataset, [selected, {"instance_id": None}, {"instance_id": 2}])
        retry = CliRunner().invoke(app, args)
        assert retry.exit_code == 0, retry.exception
        backend.assert_called_once()
        assert backend.call_args.kwargs["instance_ids"] == ["case-1"]
        assert (run / "local-dataset.sha256").read_text() == hashlib.sha256(dataset.read_bytes()).hexdigest()


@pytest.mark.parametrize("suffix", [".json", ".jsonl", ".parquet"])
def test_missing_selected_row_does_not_bind_run_id(tmp_path: Path, suffix: str) -> None:
    source = _predictions(tmp_path)
    first = json.loads(source.read_bytes())[0]
    source.write_text(json.dumps([first, {**first, "instance_id": "case-2"}]), encoding="utf-8")
    dataset = tmp_path / f"tasks{suffix}"
    rows = [{"instance_id": "case-1"}, {"instance_id": "unselected"}]
    _write_cases(dataset, rows)
    output = tmp_path / "evaluate"
    output.mkdir()
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"previous")
    run = output / "logs/run_evaluation/manual"
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]

    with patch("swebench.run_evaluation") as backend:
        rejected = CliRunner().invoke(app, args)
        assert rejected.exit_code == 1, rejected.output
        assert "missing" in rejected.output.lower() and "case-2" in rejected.output
        backend.assert_not_called()
        assert not run.exists()
        assert not (output / "prediction-inputs").exists()
        assert latest.read_bytes() == b"previous"

        _write_cases(dataset, [*rows, {"instance_id": "case-2"}])
        retry = CliRunner().invoke(app, args)
        assert retry.exit_code == 0, retry.exception
        backend.assert_called_once()
        assert backend.call_args.kwargs["instance_ids"] == ["case-1", "case-2"]
        assert (run / "local-dataset.sha256").read_text() == hashlib.sha256(dataset.read_bytes()).hexdigest()


@pytest.mark.parametrize("new_id", ["case-2", "missing-case"])
def test_resume_checks_newly_selected_ids_in_unchanged_dataset(tmp_path: Path, new_id: str) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / "tasks.jsonl"
    _write_cases(dataset, [{"instance_id": k} for k in ("case-1", "case-2", "case-2")])
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]
    with patch("swebench.run_evaluation") as backend:
        assert CliRunner().invoke(app, args).exit_code == 0
        latest = tmp_path / "evaluate/predictions.normalized.json"
        saved = latest.read_bytes()
        digest = tmp_path / "evaluate/logs/run_evaluation/manual/local-dataset.sha256"
        saved_digest = digest.read_bytes()
        source.write_bytes(source.read_bytes().replace(b"case-1", new_id.encode()))
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1 and new_id in result.output
        backend.assert_called_once()
        assert latest.read_bytes() == saved
        assert digest.read_bytes() == saved_digest


@pytest.mark.parametrize("suffix", [".json", ".jsonl", ".parquet"])
def test_local_dataset_revision_cannot_reuse_a_pass(tmp_path: Path, suffix: str) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / f"tasks{suffix}"
    _write_cases(dataset, [{"instance_id": "case-1", "test_patch": "v1"}])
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

        _write_cases(dataset, [{"instance_id": "case-1", "test_patch": "v2"}])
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


def test_directory_resume_binds_only_the_selected_parquet_split(tmp_path: Path) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / "tasks"
    dataset.mkdir()
    split = dataset / "dev.parquet"
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--split", "dev", "--run-id"]
    output = tmp_path / "evaluate"
    run = output / "logs/run_evaluation/manual"
    with patch("swebench.run_evaluation") as backend:
        _write_cases(split, [{"instance_id": "other"}])
        missing = CliRunner().invoke(app, [*args, "manual"])
        assert missing.exit_code == 1 and "case-1" in missing.output
        backend.assert_not_called()
        assert not run.exists()

        _write_cases(split, [{"instance_id": "case-1", "test_patch": "v1"}])
        first = CliRunner().invoke(app, [*args, "manual"])
        assert first.exit_code == 0, first.exception
        assert backend.call_args.kwargs["dataset_name"] == str(dataset.resolve())
        digest = run / "local-dataset.sha256"
        original = hashlib.sha256(split.read_bytes()).hexdigest()
        assert digest.read_text() == original
        case = run / "model/case-1"
        case.mkdir(parents=True)
        (case / "report.json").write_bytes(b'{"case-1": {"resolved": true}}')
        (case / "patch.diff").write_bytes(b"diff\n")
        (run / "run.json").write_text(json.dumps({"dataset": str(dataset.resolve()), "split": "dev"}))

        _write_cases(dataset / "test.parquet", [{"instance_id": "other"}])
        repeat = CliRunner().invoke(app, [*args, "manual"])
        assert repeat.exit_code == 0, repeat.exception
        _write_cases(split, [{"instance_id": "case-1", "test_patch": "v2"}])
        latest = output / "predictions.normalized.json"
        latest.write_bytes(b"previous result")
        changed = CliRunner().invoke(app, [*args, "manual"])
        assert changed.exit_code == 1 and "--run-id" in changed.output
        assert backend.call_count == 2
        assert digest.read_text() == original
        assert latest.read_bytes() == b"previous result"
        fresh = CliRunner().invoke(app, [*args, "fresh"])
        assert fresh.exit_code == 0, fresh.exception


@pytest.mark.parametrize("damage", ["missing-source", "bad-digest", "directory", "other-source"])
def test_unverifiable_local_dataset_does_not_replace_record(tmp_path: Path, damage: str) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / "cases.json"
    _write_cases(dataset, [{"instance_id": "case-1"}])
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(dataset), "--run-id", "manual"]
    run = tmp_path / "evaluate/logs/run_evaluation/manual"
    with patch("swebench.run_evaluation") as backend:
        assert CliRunner().invoke(app, args).exit_code == 0
        record = run / "local-dataset.sha256"
        if damage == "missing-source":
            previous = record.read_bytes()
            dataset.unlink()
        elif damage == "other-source":
            args[args.index(str(dataset))] = "lite"  # Older harnesses leave no run.json.
        elif damage == "bad-digest":
            record.write_bytes(b"truncated")
        else:
            record.unlink()
            record.mkdir()
        result = CliRunner().invoke(app, args)
        expected = "Local dataset path not found" if damage == "missing-source" else "--run-id"
        assert result.exit_code == 1 and expected in result.output
        if damage == "missing-source":
            assert record.read_bytes() == previous
        assert backend.call_count == 1
        if damage == "bad-digest":
            assert record.read_bytes() == b"truncated"


@pytest.mark.parametrize("directory", [False, True])
def test_do_not_certify_an_old_local_run_with_todays_data(tmp_path: Path, directory: bool) -> None:
    source = _predictions(tmp_path)
    dataset = tmp_path / ("cases" if directory else "cases.json")
    if directory:
        dataset.mkdir()
    _write_cases(dataset / "test.parquet" if directory else dataset, [{"instance_id": "case-1"}])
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
    _write_cases(dataset, [{"instance_id": "case-1"}])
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


def _save_split(path: Path, keys: list[str], revision: str) -> None:
    from datasets import Dataset

    rows = [{"instance_id": key, "test_patch": revision if key == "case-1" else "same"} for key in keys]
    Dataset(pa.Table.from_pylist(rows), fingerprint="fixture").save_to_disk(str(path), num_shards=2)


@pytest.mark.parametrize("member", ["test.parquet", "test/state.json", "test/dataset_info.json", "shard"])
@pytest.mark.parametrize("destination", ["model.eval.json", "predictions.normalized.json"])
def test_evaluation_outputs_cannot_replace_split_files(tmp_path: Path, member: str, destination: str) -> None:
    root = tmp_path / "tasks"
    root.mkdir()
    output = tmp_path / "evaluate"
    output.mkdir()
    target = output / destination
    if member == "test.parquet":
        selected = root / member
        pq.write_table(pa.table({"instance_id": ["case-1"]}), selected)
    else:
        _save_split(root / "test", ["other", "case-1"], "first")
        selected = sorted((root / "test").glob("*.arrow"))[-1] if member == "shard" else root / member
    original = selected.read_bytes()
    if destination == "predictions.normalized.json":
        selected.rename(target)
        selected.symlink_to(target)
    else:
        target.hardlink_to(selected)

    with patch("swebench.run_evaluation") as backend:
        with pytest.raises(PredictionInputError, match="--output"):
            run_evaluation(_predictions(tmp_path), output, subset=str(root))
        backend.assert_not_called()
    assert selected.read_bytes() == original
    assert not (output / ".report-owners").exists()
    assert not list(output.rglob("local-dataset.sha256"))


def test_saved_split_checks_shards_before_reusing_a_verdict(tmp_path: Path) -> None:
    pytest.importorskip("swebench", minversion="5.0.0")
    from swebench.harness.utils import load_swebench_dataset

    source = _predictions(tmp_path)
    root = tmp_path / "tasks"
    output = tmp_path / "evaluate"
    run = output / "logs/run_evaluation/manual"
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(root), "--split", "dev", "--run-id"]
    keys = ["other", "case-1"]
    _save_split(root / "dev", keys, "first")
    assert load_swebench_dataset(str(root), "dev", ["case-1"])[0]["test_patch"] == "first"
    with patch("swebench.run_evaluation") as backend:
        first = CliRunner().invoke(app, [*args, "manual"])
        assert first.exit_code == 0, first.exception
        case = run / "model/case-1"
        case.mkdir(parents=True)
        (case / "report.json").write_bytes(b'{"case-1": {"resolved": true}}')
        (case / "patch.diff").write_bytes(b"diff\n")
        (run / "run.json").write_text(json.dumps({"dataset": str(root), "split": "dev"}))
        _save_split(root / "test", keys, "unrelated")
        (root / "dev/cache-unused.arrow").write_bytes(b"unrelated")
        again = CliRunner().invoke(app, [*args, "manual"])
        assert again.exit_code == 0, again.exception

        # A restored shard can differ even with the original state and fingerprint.
        _save_split(tmp_path / "replacement", keys, "other")
        shard = sorted((tmp_path / "replacement").glob("data-*.arrow"))[-1]
        (root / "dev" / shard.name).write_bytes(shard.read_bytes())
        assert load_swebench_dataset(str(root), "dev", ["case-1"])[0]["test_patch"] == "other"
        latest = output / "predictions.normalized.json"
        latest.write_bytes(b"preserve")
        changed = CliRunner().invoke(app, [*args, "manual"])
        assert changed.exit_code == 1 and "--run-id" in changed.output
        assert latest.read_bytes() == b"preserve" and backend.call_count == 2
        fresh = CliRunner().invoke(app, [*args, "fresh"])
        assert fresh.exit_code == 0, fresh.exception


@pytest.mark.parametrize("keys", [["other", "another"], ["case-1", "case-1"]])
def test_saved_split_requires_one_selected_row_across_shards(tmp_path: Path, keys: list[str]) -> None:
    source = _predictions(tmp_path)
    root = tmp_path / "tasks"
    _save_split(root / "test", keys, "first")
    args = ["evaluate", "-p", str(source), "-o", str(tmp_path), "-s", str(root), "--run-id", "manual"]
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1 and "case-1" in result.output
        backend.assert_not_called()
        assert not (tmp_path / "evaluate/logs/run_evaluation/manual").exists()
        _write_cases(root / "test.parquet", [{"instance_id": "case-1"}])
        preferred = CliRunner().invoke(app, args)
        assert preferred.exit_code == 0, preferred.exception
        backend.assert_called_once()


@pytest.mark.parametrize("destination", ["model.one.json", "predictions.normalized.json"])
@pytest.mark.parametrize("linked", [False, True])
def test_discovered_json_source_is_separate_from_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, destination: str, linked: bool
) -> None:
    monkeypatch.setattr("datasets.config.HF_DATASETS_CACHE", tmp_path / "cache")
    output = tmp_path / "evaluate"
    output.mkdir()
    source = output / destination
    original = b'[{"instance_id":"case-1","base_commit":"original"}]'
    source.write_bytes(original)
    root = output
    if linked:
        root = tmp_path / "tasks"
        root.mkdir()
        (root / "rows.json").symlink_to(source)

    with patch("swebench.run_evaluation") as backend:
        with pytest.raises(PredictionInputError, match="--output"):
            run_evaluation(_predictions(tmp_path), output, subset=str(root), split="train", run_id="one")
        backend.assert_not_called()
    assert source.read_bytes() == original
    assert not (output / "prediction-inputs").exists()
    assert not list(output.rglob("local-dataset.sha256"))


def test_discovered_split_checks_input_before_reusing_a_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from swebench.harness.utils import load_swebench_dataset

    monkeypatch.setattr("datasets.config.HF_DATASETS_CACHE", tmp_path / "cache")
    root = tmp_path / "tasks"
    data = root / "data"
    data.mkdir(parents=True)
    shard = data / "test-00000-of-00001.parquet"
    _write_cases(shard, [{"instance_id": "case-1", "test_patch": "old"}])
    args = ["evaluate", "-p", str(_predictions(tmp_path)), "-o", str(tmp_path), "-s", str(root), "--run-id"]
    run = tmp_path / "evaluate/logs/run_evaluation/manual"
    with patch("swebench.run_evaluation") as backend:
        first = CliRunner().invoke(app, [*args, "manual"])
        assert first.exit_code == 0, first.exception
        case = run / "model/case-1"
        case.mkdir(parents=True)
        (case / "report.json").write_bytes(b'{"case-1": {"resolved": true}}')
        (case / "patch.diff").write_bytes(b"diff\n")
        (run / "run.json").write_text(json.dumps({"dataset": str(root), "split": "test"}))
        _write_cases(data / "train.parquet", [{"instance_id": "other", "test_patch": "train"}])
        again = CliRunner().invoke(app, [*args, "manual"])
        assert again.exit_code == 0, again.exception

        _write_cases(shard, [{"instance_id": "case-1", "test_patch": "replacement"}])
        assert load_swebench_dataset(str(root), "test", ["case-1"])[0]["test_patch"] == "replacement"
        changed = CliRunner().invoke(app, [*args, "manual"])
        assert changed.exit_code == 1 and "--run-id" in changed.output
        assert backend.call_count == 2
        fresh = CliRunner().invoke(app, [*args, "fresh"])
        assert fresh.exit_code == 0, fresh.exception


def test_discovered_split_rejects_duplicate_ids_across_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("datasets.config.HF_DATASETS_CACHE", tmp_path / "cache")
    root = tmp_path / "tasks"
    root.mkdir()
    for i in range(2):
        _write_cases(root / f"test-{i:05d}-of-00002.parquet", [{"instance_id": "case-1"}])
    args = ["evaluate", "-p", str(_predictions(tmp_path)), "-o", str(tmp_path), "-s", str(root), "--run-id", "manual"]
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1 and "case-1" in result.output
        backend.assert_not_called()
        assert not (tmp_path / "evaluate/logs/run_evaluation/manual").exists()


def test_saved_split_missing_shard_does_not_bind_run(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    _save_split(root / "test", ["other", "case-1"], "first")
    next((root / "test").glob("data-*.arrow")).unlink()
    args = ["evaluate", "-p", str(_predictions(tmp_path)), "-o", str(tmp_path), "-s", str(root), "--run-id", "manual"]
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1 and "--split" in result.output
        backend.assert_not_called()
        assert not (tmp_path / "evaluate/logs/run_evaluation/manual").exists()


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_text_dataset_one_pass(tmp_path: Path, suffix: str, newline: str) -> None:
    source = tmp_path / f"tasks{suffix}"
    records = [
        json.dumps({"instance_id": name, "meta": {"body": '雪"\\},[' * 30000}}, ensure_ascii=False)
        for name in ["first", "last"]
    ]
    data = newline.join(records) + newline
    if suffix == ".json":
        data = "[" + ("," + newline).join(records) + "]" + newline
    source.write_bytes(data.encode())
    report = tmp_path / "grading.json"
    opened = []
    original = Path.open

    def track(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == source:
            opened.append(path)
        return original(path, *args, **kwargs)

    for _ in range(2):
        opened.clear()
        with patch.object(Path, "open", track):
            service._check_local_dataset(report, "check", str(source), "test", {"last"})
        assert opened == [source]
    digest = tmp_path / "logs/run_evaluation/check/local-dataset.sha256"
    assert digest.read_bytes() == hashlib.sha256(data.encode()).hexdigest().encode()
    source.write_bytes(data.replace("first", "other").encode())
    with pytest.raises(PredictionInputError, match="has changed"):
        service._check_local_dataset(report, "check", str(source), "test", {"last"})


def test_array_yields_before_reading_the_tail(tmp_path: Path) -> None:
    source = tmp_path / "tasks.json"
    # A multibyte value and an escaped quote span several reads.
    row = json.dumps({"instance_id": "last", "text": '雪"\\' * 50000}, ensure_ascii=False)
    source.write_text('[{"instance_id":"first"},' + row + "]", encoding="utf-8")
    consumed = []
    ids = service._local_instance_ids(source, update=lambda b: consumed.append(len(b)))
    assert next(ids) == "first"
    assert sum(consumed) < source.stat().st_size
    assert list(ids) == ["last"]
    assert sum(consumed) == source.stat().st_size


@pytest.mark.parametrize(
    "tail",
    [
        ",]", "] []", '{"instance_id":"other"}]', ",null]", ",", "",
        ',{"instance_id":"other","nested":{"a":1,"a":2}}]',
        ',{"instance_id":"selected"}]',
    ],
)
def test_array_validates_tail_before_binding_run(tmp_path: Path, tail: str) -> None:
    source = tmp_path / "tasks.json"
    source.write_text('[{"instance_id":"selected"}' + " " * 70000 + tail, encoding="utf-8")
    with pytest.raises(PredictionInputError):
        service._check_local_dataset(tmp_path / "grading.json", "check", str(source), "test", {"selected"})
    assert not list(tmp_path.rglob("local-dataset.sha256"))


@pytest.mark.parametrize("value", ["null", "false", "42", "-1.25e+3", '"task"', "[]", '[{"id":1}]'])
def test_json_non_object_row_has_dataset_diagnostic(tmp_path: Path, value: str) -> None:
    source = tmp_path / "tasks.json"
    # Include a number whose exponent continues in the next input block.
    prefix = '[{"instance_id":"first"},'
    for start in ["[", prefix.ljust(65532)]:
        source.write_text(start + value + "]", encoding="utf-8")
        with pytest.raises(PredictionInputError, match="Cannot read instance IDs") as error:
            list(service._local_instance_ids(source))
        assert "JSONL" not in str(error.value)


@pytest.mark.parametrize("data", ["[nul]", "[nullx]", "[1e]", "[", '[{"instance_id":"i"},]'])
def test_json_invalid_row_keeps_parse_diagnostic(tmp_path: Path, data: str) -> None:
    source = tmp_path / "tasks.json"
    source.write_text(data, encoding="utf-8")
    with pytest.raises(PredictionInputError, match="Cannot parse the local dataset") as error:
        list(service._local_instance_ids(source))
    assert isinstance(error.value.__cause__, json.JSONDecodeError)
