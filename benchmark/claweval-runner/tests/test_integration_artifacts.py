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

"""Drive the integration CLI with an isolated batch producer."""
import json
import os
import sys
from pathlib import Path

import pytest


@pytest.fixture
def integration(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "src"))
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import run_integration_test

    monkeypatch.setattr(run_integration_test, "TRACES_DIR", tmp_path)
    monkeypatch.setattr(
        run_integration_test, "_discover_tasks", lambda kind: ["T001", "T002"]
    )
    return run_integration_test


def _run_cli(integration, monkeypatch, mode, tasks="T001", trials=1):
    monkeypatch.setattr(sys, "argv", [
        "integration", "--mode", mode, "--tasks-string", tasks,
        "--trials", str(trials), "--no-pytest",
    ])
    with pytest.raises(SystemExit) as result:
        integration.main()
    return result.value.code


def _write_batch(run, results, summary, task_id="T001"):
    run.mkdir()
    trace = run / f"{task_id}_12345678.jsonl"
    trace.touch()
    files = [("batch_results.json", results), ("batch_summary.json", summary)]
    for filename, value in files:
        if value is not None:
            (run / filename).write_text(json.dumps(value), encoding="utf-8")
    return trace


@pytest.mark.parametrize(
    ("results", "summary", "trials", "exit_code"),
    [
        ([{"task_id": "T001", "trials": [{}]}], {"pass_hat_1": 1}, 1, 0),
        (None, {"pass_hat_1": 1}, 1, 1),
        ([{"task_id": "T001", "trials": [{}]}], None, 1, 1),
        (None, None, 1, 1),
        ([{"task_id": "T002", "trials": [{}]}], {"pass_hat_1": 1}, 1, 1),
        ([{"task_id": "T001", "trials": "x"}], {"pass_hat_1": 1}, 1, 1),
        ([{"task_id": "T001", "trials": [{}, {}]}, {"task_id": "extra", "trials": []}],
         {"pass_hat_2": 1}, 2, 0),
        ({"tasks": []}, {"pass_hat_1": 1}, 1, 1),
        ([{"task_id": "T001", "trials": [{}]}], ["pass_hat_1"], 1, 1),
        ([{"task_id": "T001", "trials": [{}]}], {"pass_hat_2": 1}, 1, 1),
        ([{"task_id": "T001", "trials": []}], {"pass_hat_1": 1}, 1, 1),
    ],
)
def test_integration_exit_for_batch_artifacts(
    tmp_path, monkeypatch, integration, results, summary, trials, exit_code
):
    trace = _write_batch(tmp_path / "openclaw_current", results, summary)
    monkeypatch.setattr(integration, "run_ce_runner_batch", lambda **kw: {"T001": trace})
    assert _run_cli(integration, monkeypatch, "ce-runner", trials=trials) == exit_code


RESULTS = [{"task_id": "T001", "trials": [{}]}]
SUMMARY = {"pass_hat_1": 1}


@pytest.mark.parametrize(("complete", "exit_code"), [(True, 0), (False, 1)])
def test_ignore_newer_unrelated_batch(
    tmp_path, monkeypatch, integration, complete, exit_code
):
    current = tmp_path / "openclaw_current"
    trace = _write_batch(current, RESULTS, SUMMARY if complete else None)
    _write_batch(tmp_path / "openclaw_other", RESULTS, None if complete else SUMMARY)
    os.utime(current, (1_000_000_000, 1_000_000_000))

    monkeypatch.setattr(integration, "run_ce_runner_batch", lambda **kw: {"T001": trace})
    assert _run_cli(integration, monkeypatch, "ce-runner") == exit_code


@pytest.mark.parametrize(
    ("mode", "native_summary", "ce_summary", "exit_code"),
    [
        ("native", SUMMARY, None, 0),
        ("both", None, SUMMARY, 1),
        ("both", SUMMARY, None, 1),
        ("both", SUMMARY, SUMMARY, 0),
    ],
)
def test_check_each_backend(
    tmp_path, monkeypatch, integration, mode, native_summary, ce_summary, exit_code
):
    tasks = tmp_path / "native-input" / "tasks"
    tasks.mkdir(parents=True)
    monkeypatch.setattr(integration, "_create_temp_tasks_dir", lambda ids: str(tasks))
    native = _write_batch(tmp_path / "model_26-12-18-17-30", RESULTS, native_summary)
    monkeypatch.setattr(integration, "run_native_batch", lambda **kw: {"T001": native})
    if mode == "both":
        ce = _write_batch(tmp_path / "openclaw_ce", RESULTS, ce_summary)
        monkeypatch.setattr(integration, "run_ce_runner_batch", lambda **kw: {"T001": ce})

    assert _run_cli(integration, monkeypatch, mode) == exit_code


def test_reject_mixed_batch_directories(tmp_path, monkeypatch, integration):
    results = [*RESULTS, {"task_id": "T002", "trials": [{}]}]
    first = _write_batch(tmp_path / "openclaw_first", results, SUMMARY)
    second = _write_batch(tmp_path / "openclaw_second", results, SUMMARY, "T002")
    traces = {"T001": first, "T002": second}
    monkeypatch.setattr(integration, "run_ce_runner_batch", lambda **kw: traces)
    assert _run_cli(integration, monkeypatch, "ce-runner", tasks="T001,T002") == 1


@pytest.mark.parametrize("traces", [{}, {"T001": None}])
def test_no_trace_cannot_use_another_batch(tmp_path, monkeypatch, integration, traces):
    _write_batch(tmp_path / "openclaw_other", RESULTS, SUMMARY)
    monkeypatch.setattr(integration, "run_ce_runner_batch", lambda **kw: traces)
    assert _run_cli(integration, monkeypatch, "ce-runner") == 1
