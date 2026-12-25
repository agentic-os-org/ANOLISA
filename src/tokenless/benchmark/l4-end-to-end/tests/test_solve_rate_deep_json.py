# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

"""Regression tests for unreadable JSON documents in analyze_solve_rate.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "assets" / "scripts" / "analyze_solve_rate.py"
)
DEEP_NESTING_DEPTH = sys.getrecursionlimit() * 50


def _load_module():
    spec = importlib.util.spec_from_file_location("analyze_solve_rate_deep", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _deep_document() -> str:
    return "[" * DEEP_NESTING_DEPTH + "]" * DEEP_NESTING_DEPTH


def _deep_document_recurses() -> bool:
    # CPython 3.12's JSON decoder raises RecursionError past several times the
    # recursion limit, while newer interpreters decode the same nesting into
    # lists. The tests follow the interpreter's outcome, like
    # tests/test_hook_utils_categories.py.
    try:
        json.loads(_deep_document())
    except RecursionError:
        return True
    return False


DEEP_DOCUMENT_RECURSES = _deep_document_recurses()


@pytest.mark.skipif(
    not DEEP_DOCUMENT_RECURSES, reason="this interpreter decodes the nesting"
)
def test_deep_document_exceeds_interpreter_recursion_limit() -> None:
    with pytest.raises(RecursionError):
        json.loads(_deep_document())


def test_selected_tasks_skips_deep_selection_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    selection = tmp_path / "selection.json"
    selection.write_text(_deep_document(), encoding="utf-8")

    assert module.selected_tasks(str(run_dir)) == (None, False)
    warning = capsys.readouterr().err
    assert "selection document" in warning
    assert str(selection) in warning


def test_selected_tasks_falls_back_to_metadata_after_deep_selection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (tmp_path / "selection.json").write_text(_deep_document(), encoding="utf-8")
    metadata = run_dir / "run_metadata.json"
    metadata.write_text(
        json.dumps({"instance_ids": ["a", "b"], "ended_at": "2026-12-01T00:00:00Z"}),
        encoding="utf-8",
    )

    assert module.selected_tasks(str(run_dir)) == ({"a", "b"}, True)
    warning = capsys.readouterr().err
    assert "selection document" in warning
    assert str(tmp_path / "selection.json") in warning


def test_selected_tasks_skips_non_object_selection_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (tmp_path / "selection.json").write_text("[1, 2]", encoding="utf-8")

    assert module.selected_tasks(str(run_dir)) == (None, False)
    assert "skipping non-object selection document" in capsys.readouterr().err


def test_submitted_task_ids_returns_none_for_deep_predictions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    preds = tmp_path / "preds.json"
    preds.write_text(_deep_document(), encoding="utf-8")

    if DEEP_DOCUMENT_RECURSES:
        assert module.submitted_task_ids(str(tmp_path)) is None
        warning = capsys.readouterr().err
        assert "skipping unreadable predictions document" in warning
        assert str(preds) in warning
    else:
        assert module.submitted_task_ids(str(tmp_path)) == set()


def test_submitted_task_ids_returns_none_for_oversized_integer_literal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    preds = tmp_path / "preds.json"
    preds.write_text('{"instance_ids": 1' + "0" * 5000 + "}", encoding="utf-8")

    assert module.submitted_task_ids(str(tmp_path)) is None
    assert "skipping unreadable predictions document" in capsys.readouterr().err


def test_submitted_task_ids_warns_for_unsupported_shape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    preds = tmp_path / "preds.json"
    preds.write_text("null", encoding="utf-8")

    assert module.submitted_task_ids(str(tmp_path)) is None
    warning = capsys.readouterr().err
    assert "skipping predictions document with unsupported shape" in warning
    assert str(preds) in warning


def test_submitted_task_ids_keeps_valid_ids_from_mixed_list(tmp_path: Path) -> None:
    module = _load_module()
    (tmp_path / "preds.json").write_text(
        json.dumps(
            [
                {"instance_id": "a"},
                42,
                "junk",
                {"instance_id": "b"},
                {"instance_id": 7},
                {"instance_id": ""},
            ]
        ),
        encoding="utf-8",
    )

    assert module.submitted_task_ids(str(tmp_path)) == {"a", "b"}


def test_mixed_prediction_list_keeps_submitted_patch_unscored(tmp_path: Path) -> None:
    module = _load_module()
    runs = tmp_path / "runs"
    evals = tmp_path / "evals"
    arm = runs / "host1/out/repeat-1/arm-a"
    (arm / "run").mkdir(parents=True)
    (arm / "selection.json").write_text(
        json.dumps({"instance_ids": ["a", "b"]}), encoding="utf-8"
    )
    preds = arm / "run/preds.json"
    preds.write_text(
        json.dumps([{"instance_id": "a", "model_patch": "diff"}, 42]),
        encoding="utf-8",
    )
    evaluation = evals / "host1/eval/repeat-1-arm-a"
    (evaluation / "evaluate").mkdir(parents=True)
    (evaluation / "evaluate/model.run.json").write_text(
        json.dumps({"resolved_ids": []}), encoding="utf-8"
    )
    digest = hashlib.sha256(preds.read_bytes()).hexdigest()
    (evaluation / ".eval-complete").write_text(f"{digest} run\n", encoding="utf-8")

    cells = module.load_reports(str(evals), str(runs))

    assert len(cells) == 1
    assert cells[0]["evaluation_status"] == "incomplete"
    assert cells[0]["unscored"] == ["a"]
    assert cells[0]["unresolved"] == ["b"]
    assert cells[0]["resolved"] == []


def test_load_reports_skips_unreadable_report_with_diagnostic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    evaluation = tmp_path / "evals/host1/repeat-1-arm-a"
    (evaluation / "evaluate").mkdir(parents=True)
    report = evaluation / "evaluate/model.run.json"
    report.write_text(_deep_document(), encoding="utf-8")

    assert module.load_reports(str(tmp_path / "evals"), allow_legacy=True) == []
    warning = capsys.readouterr().err
    assert "evaluation report" in warning
    assert str(report) in warning


def test_load_reports_skips_non_object_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_module()
    evaluation = tmp_path / "evals/host1/repeat-1-arm-a"
    (evaluation / "evaluate").mkdir(parents=True)
    report = evaluation / "evaluate/model.run.json"
    report.write_text("[]", encoding="utf-8")

    assert module.load_reports(str(tmp_path / "evals"), allow_legacy=True) == []
    assert "skipping non-object evaluation report" in capsys.readouterr().err


def _invalid_predictions_arm(tmp_path: Path, contents: str) -> Path:
    arm = tmp_path / "host1/out/repeat-1/arm-a"
    (arm / "run").mkdir(parents=True)
    (arm / "selection.json").write_text(
        json.dumps({"instance_ids": ["a"], "attempt_complete": True}),
        encoding="utf-8",
    )
    preds = arm / "run/preds.json"
    preds.write_text(contents, encoding="utf-8")
    return preds


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param('{"ids": 1' + "0" * 5000 + "}", id="oversized-integer"),
        pytest.param("null", id="wrong-shape"),
    ],
)
def test_unscored_cells_rejects_invalid_predictions(
    tmp_path: Path, contents: str
) -> None:
    module = _load_module()
    preds = _invalid_predictions_arm(tmp_path, contents)

    with pytest.raises(SystemExit) as excinfo:
        list(module.unscored_cells(str(tmp_path), None, set()))
    assert str(excinfo.value) == f"invalid predictions document: {preds}"


@pytest.mark.skipif(
    not DEEP_DOCUMENT_RECURSES, reason="this interpreter decodes the nesting"
)
def test_unscored_cells_rejects_deep_predictions(tmp_path: Path) -> None:
    module = _load_module()
    preds = _invalid_predictions_arm(tmp_path, _deep_document())

    with pytest.raises(SystemExit) as excinfo:
        list(module.unscored_cells(str(tmp_path), None, set()))
    assert str(excinfo.value) == f"invalid predictions document: {preds}"
