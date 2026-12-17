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
