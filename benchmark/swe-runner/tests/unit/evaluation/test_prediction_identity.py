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

"""Only predictions with an unambiguous task identity reach SWE-bench."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.evaluation import _load_normalized_predictions

FIRST = {"instance_id": "A", "model_name_or_path": "fixture", "model_patch": "first"}
RETRY = {**FIRST, "model_patch": "retry"}
SECOND = {**FIRST, "instance_id": "B", "model_patch": "second"}


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (json.dumps({"A": SECOND, "B": FIRST}), "instance_id"),
        (json.dumps({"A": FIRST, "B": RETRY}), "instance_id"),
        (json.dumps({"A": {"model_patch": "missing ID"}}), "instance_id"),
        (r'{"A":{"instance_id":"A","model_patch":"x"},"\u0041":null}', "Duplicate"),
        (r'{"A":{"instance_id":"B","instance_id":"A","model_patch":"x"}}', "Duplicate"),
        (json.dumps([{"instance_id": ["A"], "model_patch": "x"}]), "instance_id"),
    ],
)
def test_ambiguous_prediction_identity_is_rejected(tmp_path: Path, raw: str, error: str) -> None:
    path = tmp_path / "preds.json"
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        _load_normalized_predictions(path)


@pytest.mark.parametrize("suffix", ["json", "jsonl"])
@pytest.mark.parametrize("reverse", [False, True])
def test_one_nonempty_patch_per_task_independent_of_row_order(tmp_path: Path, suffix: str, reverse: bool) -> None:
    path = tmp_path / f"preds.{suffix}"

    def write_rows(rows: list[dict[str, str]]) -> None:
        if reverse:
            rows.reverse()
        raw = json.dumps(rows) if suffix == "json" else "\n".join(json.dumps(row) for row in rows)
        path.write_text(raw, encoding="utf-8")

    write_rows([FIRST, SECOND, RETRY])
    with pytest.raises(ValueError, match="Duplicate.*A"):
        _load_normalized_predictions(path)

    write_rows([FIRST, SECOND, {**RETRY, "model_patch": ""}])
    assert _load_normalized_predictions(path) == {"A": FIRST, "B": SECOND}


@pytest.mark.parametrize(
    ("suffix", "raw"),
    [
        ("json", r'{"\u4e2d\u6587": {"instance_id": "中文", "model_patch": "first"}}'),
        ("jsonl", '{"instance_id": "中文", "model_patch": "first"}'),
    ],
)
def test_utf8_ids_survive_normalization(tmp_path: Path, suffix: str, raw: str) -> None:
    path = tmp_path / f"preds.{suffix}"
    path.write_text(raw, encoding="utf-8")
    assert _load_normalized_predictions(path) == {"中文": {"instance_id": "中文", "model_patch": "first"}}


def test_cli_rejects_swapped_ids_before_replacing_evaluation_input(tmp_path: Path) -> None:
    source = tmp_path / "preds.json"
    original = json.dumps({"A": SECOND, "B": FIRST}).encode()
    source.write_bytes(original)
    normalized = tmp_path / "evaluate" / "predictions.normalized.json"
    normalized.parent.mkdir()
    normalized.write_bytes(b"previous evaluation")

    with (
        patch("swe_runner.cli_commands.setup_logging"),
        patch("swe_runner.evaluation.service._install_swebench_rootless_copy_patch") as install,
        patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context"),
        patch("swebench.run_evaluation") as run,
    ):
        result = CliRunner().invoke(app, ["evaluate", "--predictions", str(source), "--output", str(tmp_path)])

    assert result.exit_code == 1
    assert "instance_id" in result.output
    assert "Traceback" not in result.output
    install.assert_not_called()
    run.assert_not_called()
    assert source.read_bytes() == original
    assert normalized.read_bytes() == b"previous evaluation"
