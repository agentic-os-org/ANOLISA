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

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        f"task_id_validation_{name}", SCRIPTS / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("task_id", [None, "", "  ", "\t\n", 1, True, ["A"]])
def test_rejects_missing_or_blank_task_id(tmp_path, monkeypatch, task_id):
    module = _load("report_formatting", monkeypatch)
    data = [{"task_id": task_id, "avg_passed": True, "trials": [{"passed": True}]}]
    with pytest.raises(ValueError, match=r"task\[0\]\.task_id"):
        module.validate_pass_flags(data)


def test_keeps_exact_valid_task_ids_distinct(monkeypatch):
    module = _load("report_formatting", monkeypatch)
    data = [
        {"task_id": " A ", "trials": []},
        {"task_id": "a", "trials": []},
        {"task_id": "A", "trials": []},
    ]
    module.validate_pass_flags(data)
    with pytest.raises(ValueError, match="duplicate task_id"):
        module.validate_pass_flags([{"task_id": "A"}, {"task_id": "A"}])


def test_summary_cli_rejects_blank_task_id_and_preserves_output(tmp_path, monkeypatch):
    module = _load("summarize_results", monkeypatch)
    batch = tmp_path / "batch"
    batch.mkdir()
    (batch / "batch_results.json").write_text(
        json.dumps([{"task_id": "  ", "avg_passed": True, "trials": [{"passed": True}]}]),
        encoding="utf-8",
    )
    destination = tmp_path / "summary.txt"
    destination.write_bytes(b"previous export")
    monkeypatch.setattr(
        sys, "argv",
        ["summarize_results.py", "--input", str(batch / "batch_results.json"),
         "--output", str(destination)],
    )
    with pytest.raises(SystemExit) as error:
        module.main()
    assert "task[0].task_id" in str(error.value)
    assert destination.read_bytes() == b"previous export"


def test_analyze_rejects_blank_task_id_and_preserves_exports(tmp_path, monkeypatch):
    module = _load("analyze", monkeypatch)
    batch = tmp_path / "batch"
    batch.mkdir()
    (batch / "batch_results.json").write_text(
        json.dumps([{"task_id": "  ", "avg_passed": True, "trials": [{"passed": True}]}]),
        encoding="utf-8",
    )
    output = tmp_path / "results"
    target = output / "batch"
    target.mkdir(parents=True)
    names = ("summary.txt", "summary.csv", "report.json", "batch_summary.json")
    for name in names:
        (target / name).write_bytes(b"previous export")
    settings = {
        "trace_dir": str(batch),
        "tasks_dir": str(tmp_path),
        "judge_api_key": "",
        "judge_model_id": "",
    }
    monkeypatch.setattr(module, "load_config", lambda *args: settings)
    monkeypatch.setattr(sys, "argv", ["analyze.py", "-t", str(batch), "-o", str(output)])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert "task[0].task_id" in str(error.value)
    for name in names:
        assert (target / name).read_bytes() == b"previous export"
