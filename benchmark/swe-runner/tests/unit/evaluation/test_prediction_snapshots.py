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
import multiprocessing
import os
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
from swebench.harness.utils import get_predictions_from_file
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.evaluation.service import _saved_resolution_from_tests_status


def prediction(label: str) -> dict[str, str]:
    return {
        "instance_id": "example-1",
        "model_name_or_path": "model",
        "model_patch": f"diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+{label}\n",
    }


def evaluate(root: Path, label: str, run_id: str, before_read: Callable[[], None] | None = None) -> None:
    filename = root / f"{label}.json"
    record = prediction(label)
    filename.write_text(json.dumps({"example-1": record, "empty": None}), encoding="utf-8")

    def read_at_harness_boundary(
        *, predictions_path: str, dataset_name: str, split: str, instance_ids: list[str], **kwargs: object
    ) -> None:
        if before_read:
            before_read()
        rows = get_predictions_from_file(predictions_path, dataset_name, split)
        assert instance_ids == ["example-1"]
        observed = json.dumps({"path": predictions_path, "rows": rows})
        (root / f"{label}-read.json").write_text(observed, encoding="utf-8")

    with patch("swebench.run_evaluation", read_at_harness_boundary):
        result = CliRunner().invoke(
            app, ["evaluate", "--predictions", str(filename), "--output", str(root / "reports"), "--run-id", run_id]
        )
    assert result.exit_code == 0, result.exception


def test_overlapping_evaluations_read_their_own_predictions(tmp_path: Path) -> None:
    def run_second_cli() -> None:
        # Launch after the first CLI has selected its instances and before the
        # official loader opens its file. Independent processes have separate cwd.
        process = multiprocessing.get_context("spawn").Process(target=evaluate, args=(tmp_path, "second", "sweep-2"))
        process.start()
        try:
            process.join(45)
            assert process.exitcode == 0
        finally:
            if process.is_alive():
                process.terminate()
                process.join()

    evaluate(tmp_path, "first", "sweep-1", before_read=run_second_cli)
    for label in ("first", "second"):
        observed = json.loads((tmp_path / f"{label}-read.json").read_text(encoding="utf-8"))
        assert observed["rows"] == [prediction(label)]
        assert json.loads(Path(observed["path"]).read_text(encoding="utf-8")) == {"example-1": prediction(label)}
    latest = tmp_path / "reports/evaluate/predictions.normalized.json"
    assert json.loads(latest.read_text(encoding="utf-8")) == {"example-1": prediction("second")}


def test_rerunning_one_evaluation_id_retains_each_normalized_input(tmp_path: Path) -> None:
    for label in ("first", "second"):
        evaluate(tmp_path, label, "same-run-id")
    for label in ("first", "second"):
        observed = json.loads((tmp_path / f"{label}-read.json").read_text(encoding="utf-8"))
        assert observed["rows"] == [prediction(label)]
        assert json.loads(Path(observed["path"]).read_text(encoding="utf-8")) == {"example-1": prediction(label)}


@pytest.mark.parametrize("damage", ["different-patch", "truncated", "directory"])
def test_evaluate_rejects_a_damaged_snapshot_before_publishing(tmp_path: Path, damage: str) -> None:
    evaluate(tmp_path, "first", "initial")
    seen = json.loads((tmp_path / "first-read.json").read_text(encoding="utf-8"))
    snapshot = Path(seen["path"])
    original = snapshot.read_bytes()
    if damage == "directory":
        snapshot.unlink()
        snapshot.mkdir()
    else:
        damaged = original.replace(b"+first", b"+other") if damage == "different-patch" else original[:10]
        assert damaged != original
        snapshot.write_bytes(damaged)

    # A rejected rerun must leave the last successful publication intact.
    evaluate(tmp_path, "second", "another-run")
    latest = tmp_path / "reports/evaluate/predictions.normalized.json"
    previous = latest.read_bytes()
    source = tmp_path / "first.json"
    requested = source.read_bytes()
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(
            app, ["evaluate", "-p", str(source), "-o", str(tmp_path / "reports"), "--run-id", "rerun"]
        )
    backend.assert_not_called()
    assert result.exit_code == 1
    assert "prediction snapshot" in " ".join(result.output.split())
    assert "--output" in result.output.replace("\n", "")
    assert "Traceback" not in result.output
    assert source.read_bytes() == requested
    assert latest.read_bytes() == previous
    if damage == "directory":
        assert snapshot.is_dir()
    else:
        assert snapshot.read_bytes() == damaged


def test_identical_rerun_reuses_the_snapshot_and_refreshes_latest(tmp_path: Path) -> None:
    evaluate(tmp_path, "first", "initial")
    seen = json.loads((tmp_path / "first-read.json").read_text(encoding="utf-8"))
    snapshot = Path(seen["path"])
    os.utime(snapshot, (1000000000, 1000000000))
    before = snapshot.stat()
    evaluate(tmp_path, "second", "another-run")
    evaluate(tmp_path, "first", "rerun")
    rerun = json.loads((tmp_path / "first-read.json").read_text(encoding="utf-8"))
    assert rerun == seen
    assert snapshot.stat().st_mtime_ns == before.st_mtime_ns
    assert (tmp_path / "reports/evaluate/predictions.normalized.json").read_bytes() == snapshot.read_bytes()


@pytest.mark.parametrize("evidence", ["changed", "line-endings", "missing", "directory"])
def test_resume_checks_completed_patch_before_publishing(tmp_path: Path, evidence: str) -> None:
    output = tmp_path / "out/evaluate"
    completed = output / "logs/run_evaluation/manual/org__model/example-1"
    completed.mkdir(parents=True)
    report = completed / "report.json"
    report.write_text('{"example-1": {"resolved": true}}', encoding="utf-8")
    saved = completed / "patch.diff"
    requested = dict(prediction("new"), model_name_or_path="org/model")
    if evidence == "changed":
        saved.write_bytes(prediction("old")["model_patch"].encode())
    elif evidence == "line-endings":
        saved.write_bytes(requested["model_patch"].replace("\n", "\r\n").encode())
    elif evidence == "directory":
        saved.mkdir()

    # A conflict in the second row must also stop the fresh first row.
    source = tmp_path / "preds.json"
    fresh = dict(requested, instance_id="pending")
    source.write_text(json.dumps([fresh, requested]), encoding="utf-8")
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"{}")
    before = {path: path.read_bytes() for path in (source, latest, report, saved) if path.is_file()}
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(
            app, ["evaluate", "-p", str(source), "-o", str(output.parent), "--run-id", "manual"]
        )

    assert result.exit_code == 1, result.output
    assert "example-1" in result.output and "--run-id" in result.output
    backend.assert_not_called()
    assert not (output / "prediction-inputs").exists()
    assert all(path.read_bytes() == contents for path, contents in before.items())


@pytest.mark.parametrize("name", ["patch.diff", "run_instance.log", "eval.sh", "test_output.txt"])
@pytest.mark.parametrize("link", ["hardlink", "symlink"])
def test_retry_preserves_another_runs_completed_patch(tmp_path: Path, name: str, link: str) -> None:
    output = tmp_path / "out/evaluate"
    logs = output / "logs/run_evaluation"
    done = logs / "done/org__model/example-1"
    pending = logs / "retry/org__model/example-1"
    done.mkdir(parents=True)
    pending.mkdir(parents=True)
    (done / "report.json").write_text('{"example-1": {"resolved": true}}', encoding="utf-8")
    original = done / "patch.diff"
    old = prediction("old")["model_patch"].encode()
    original.write_bytes(old)
    try:
        if link == "hardlink":
            (pending / name).hardlink_to(original)
        else:
            (pending / name).symlink_to(original)
    except OSError as exc:
        pytest.skip(f"{link} unavailable: {exc}")

    source = tmp_path / "preds.json"
    row = dict(prediction("new"), model_name_or_path="org/model")
    source.write_text(json.dumps([row]), encoding="utf-8")
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"{}")
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(app, ["evaluate", "-p", str(source), "-o", str(output.parent), "--run-id", "retry"])

    assert result.exit_code == 1, result.output
    assert name in result.output and "example-1" in result.output
    backend.assert_not_called()
    assert original.read_bytes() == old
    assert latest.read_bytes() == b"{}"
    assert not (output / "prediction-inputs").exists()


@pytest.mark.parametrize("resolved", [True, False])
def test_resume_allows_matching_completion_and_unfinished_work(tmp_path: Path, resolved: bool) -> None:
    output = tmp_path / "out/evaluate"
    model = output / "logs/run_evaluation/manual/model"
    for name in ("example-1", "pending", "unrequested"):
        directory = model / name
        directory.mkdir(parents=True)
        if name != "pending":
            (directory / "report.json").write_text(json.dumps({name: {"resolved": resolved}}), encoding="utf-8")
        label = "same" if name == "example-1" else "old"
        (directory / "patch.diff").write_bytes(prediction(label)["model_patch"].encode())

    source = tmp_path / "preds.json"
    rows = [prediction("same"), dict(prediction("updated"), instance_id="pending")]
    source.write_text(json.dumps(rows), encoding="utf-8")
    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(
            app, ["evaluate", "-p", str(source), "-o", str(output.parent), "--run-id", "manual"]
        )

    assert result.exit_code == 0, result.exception
    assert backend.call_args.kwargs["instance_ids"] == ["example-1", "pending"]
    assert backend.call_args.kwargs["run_id"] == "manual"


def test_saved_resolution_helper_matches_swebench_full_rule() -> None:
    failing_regression = {
        "FAIL_TO_PASS": {"success": ["test_bug"], "failure": []},
        "PASS_TO_PASS": {"success": [], "failure": ["test_regression"]},
    }
    assert _saved_resolution_from_tests_status(failing_regression) is False
    assert _saved_resolution_from_tests_status(
        {
            "FAIL_TO_PASS": {"success": ["test_bug"], "failure": []},
            "PASS_TO_PASS": {"success": ["test_regression"], "failure": []},
        }
    ) is True
    assert _saved_resolution_from_tests_status(
        {
            "FAIL_TO_PASS": {"success": [], "failure": []},
            "PASS_TO_PASS": {"success": [], "failure": []},
        }
    ) is True
    assert _saved_resolution_from_tests_status({"FAIL_TO_PASS": {"success": []}}) is None
    assert _saved_resolution_from_tests_status("not-a-dict") is None


@pytest.mark.parametrize(
    ("tests_status", "resolved", "accepted"),
    [
        (
            {
                "FAIL_TO_PASS": {"success": ["test_bug"], "failure": []},
                "PASS_TO_PASS": {"success": [], "failure": ["test_regression"]},
            },
            True,
            False,
        ),
        (
            {
                "FAIL_TO_PASS": {"success": ["test_bug"], "failure": []},
                "PASS_TO_PASS": {"success": [], "failure": ["test_regression"]},
            },
            False,
            True,
        ),
        (
            {
                "FAIL_TO_PASS": {"success": ["test_bug"], "failure": []},
                "PASS_TO_PASS": {"success": ["test_regression"], "failure": []},
            },
            True,
            True,
        ),
        (
            {
                "FAIL_TO_PASS": {"success": ["test_bug"], "failure": []},
                "PASS_TO_PASS": {"success": ["test_regression"], "failure": []},
            },
            False,
            False,
        ),
        (
            {
                "FAIL_TO_PASS": {"success": ["test_bug"], "failure": ["test_other"]},
                "PASS_TO_PASS": {"success": ["test_regression"], "failure": []},
            },
            False,
            True,
        ),
        (
            {
                "FAIL_TO_PASS": {"success": ["test_bug"], "failure": ["test_other"]},
                "PASS_TO_PASS": {"success": ["test_regression"], "failure": []},
            },
            True,
            False,
        ),
        (
            {
                "FAIL_TO_PASS": {"success": [], "failure": []},
                "PASS_TO_PASS": {"success": [], "failure": []},
            },
            True,
            True,
        ),
        ("not-a-dict", True, False),
        ({"FAIL_TO_PASS": {"success": ["test_bug"]}}, True, False),
        (
            {
                "FAIL_TO_PASS": {"success": [1], "failure": []},
                "PASS_TO_PASS": {"success": [], "failure": []},
            },
            True,
            False,
        ),
    ],
)
def test_resume_requires_saved_resolution_to_match_tests_status(
    tmp_path: Path, tests_status: object, resolved: bool, accepted: bool
) -> None:
    output = tmp_path / "out/evaluate"
    directory = output / "logs/run_evaluation/manual/model/example-1"
    directory.mkdir(parents=True)
    row = prediction("same")
    report = directory / "report.json"
    report.write_text(
        json.dumps({"example-1": {"resolved": resolved, "tests_status": tests_status}}),
        encoding="utf-8",
    )
    (directory / "patch.diff").write_text(row["model_patch"], encoding="utf-8", newline="")
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"{}")
    source = tmp_path / "preds.json"
    source.write_text(json.dumps([row]), encoding="utf-8")

    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(
            app, ["evaluate", "-p", str(source), "-o", str(output.parent), "--run-id", "manual"]
        )

    if accepted:
        assert result.exit_code == 0, result.exception
        assert backend.called
    else:
        assert result.exit_code == 1, result.output
        assert "example-1" in result.output and "--run-id" in result.output
        assert "report.json" in result.output
        backend.assert_not_called()
        assert latest.read_bytes() == b"{}"
        assert not (output / "prediction-inputs").exists()


@pytest.mark.parametrize(
    "record",
    [
        b"",
        b"\xff",
        b'{"example-1":',
        b'\xef\xbb\xbf{"example-1":{"resolved":true}}',
        b'{"example-1":{"resolved":1}}',
        b'{"example-1":{"resolved":false,"resolved":true}}',
        b'{"example-1":{"resolved":true},"example-1":{"resolved":false}}',
        b'{"other":{"resolved":true}}',
        b'{"example-1":{"resolved":"false"}}',
        b'{"example-1":null}',
        b'{"example-1":{}}',
    ],
)
def test_resume_refuses_unusable_completion_before_dispatch(tmp_path: Path, record: bytes) -> None:
    output = tmp_path / "out/evaluate"
    directory = output / "logs/run_evaluation/manual/model/example-1"
    directory.mkdir(parents=True)
    report = directory / "report.json"
    report.write_bytes(record)
    row = prediction("same")
    (directory / "patch.diff").write_text(row["model_patch"], encoding="utf-8", newline="")
    latest = output / "predictions.normalized.json"
    latest.write_bytes(b"{}")
    source = tmp_path / "preds.json"
    source.write_text(json.dumps([row]), encoding="utf-8")

    with patch("swebench.run_evaluation") as backend:
        result = CliRunner().invoke(
            app, ["evaluate", "-p", str(source), "-o", str(output.parent), "--run-id", "manual"]
        )

    assert result.exit_code == 1, result.output
    assert "example-1" in result.output and "--run-id" in result.output
    assert "report.json" in result.output
    backend.assert_not_called()
    assert latest.read_bytes() == b"{}"
    assert report.read_bytes() == record
    assert not (output / "prediction-inputs").exists()
