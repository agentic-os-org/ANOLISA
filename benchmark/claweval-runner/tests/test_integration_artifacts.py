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
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("passed", [True, False])
def test_pytest_only_works_without_a_task_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    passed: bool,
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_integration_test as integration

    monkeypatch.setattr(integration, "CLAW_EVAL_DIR", tmp_path / "missing")
    monkeypatch.setattr(integration.time, "sleep", lambda _: pytest.fail("no gateway"))
    calls = []

    def run(verbose, report_file):
        calls.append((verbose, report_file))
        return passed

    monkeypatch.setattr(integration, "_run_pytest", run)
    argv = ["integration", "--pytest-only", "--verbose", "--report", "run.json"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as error:
        integration.main()
    assert calls == [(True, "run.json")]
    assert error.value.code == (0 if passed else 1)
    output = capsys.readouterr().out
    skipped = [line for line in output.splitlines() if "Phase 1 (" in line or "Phase 2 (" in line]
    assert len(skipped) == 2
    assert all("跳过" in line for line in skipped)


def test_integration_rejects_skipping_every_phase(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_integration_test as integration

    monkeypatch.setattr(integration, "_discover_tasks", lambda kind: ["T001"])
    monkeypatch.setattr(sys, "argv", ["integration", "--pytest-only", "--no-pytest"])
    with pytest.raises(SystemExit) as error:
        integration.main()
    assert error.value.code == 2
    assert "全部通过" not in capsys.readouterr().out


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
def test_integration_exit_for_batch_artifacts(tmp_path, monkeypatch, results, summary, trials, exit_code):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "src"))
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import run_integration_test as integration

    run = tmp_path / "openclaw_current"
    run.mkdir()
    trace = run / "T001_12345678.jsonl"
    trace.touch()
    for filename, value in [("batch_results.json", results), ("batch_summary.json", summary)]:
        if value is not None:
            (run / filename).write_text(json.dumps(value), encoding="utf-8")

    monkeypatch.setattr(integration, "TRACES_DIR", tmp_path)
    monkeypatch.setattr(integration, "_discover_tasks", lambda kind: ["T001"])
    monkeypatch.setattr(integration, "run_ce_runner_batch", lambda **kwargs: {"T001": trace})
    monkeypatch.setattr(sys, "argv", [
        "integration", "--mode", "ce-runner", "--tasks-string", "T001",
        "--trials", str(trials), "--no-pytest",
    ])
    with pytest.raises(SystemExit) as result:
        integration.main()
    assert result.value.code == exit_code


@pytest.mark.parametrize(
    "selection",
    [
        ["--tasks-string", ""],
        ["--tasks-string", " , "],
        ["--range", ""],
        ["--count", "-1"],
    ],
)
def test_invalid_selection_stops_before_cleanup_or_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: list[str]
) -> None:
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import run_integration_test as integration

    calls = []
    monkeypatch.setattr(integration, "TRACES_DIR", tmp_path)
    monkeypatch.setattr(integration, "_discover_tasks", lambda kind: ["T001", "T002"])
    monkeypatch.setattr(
        integration, "_cleanup_old_traces", lambda **kw: calls.append("cleanup")
    )

    def run(**kwargs):
        calls.append(kwargs["task_ids"])
        return {}

    monkeypatch.setattr(integration, "run_ce_runner_batch", run)
    argv = ["integration", "--mode", "ce-runner", "--cleanup", "--no-pytest"]
    monkeypatch.setattr(sys, "argv", [*argv, *selection])
    with pytest.raises(SystemExit) as error:
        integration.main()
    assert calls == []
    assert error.value.code != 0


@pytest.mark.parametrize(
    ("selection", "expected"),
    [
        ([], [1, 2, 3, 4, 5]),
        (["--count", "0"], [1, 2, 3, 4, 5, 6]),
        (["--range", "2-3"], [2, 3]),
        (["--tasks-string", "T002"], [2]),
    ],
)
def test_integration_preserves_explicit_and_default_selection(
    monkeypatch: pytest.MonkeyPatch, selection: list[str], expected: list[int]
) -> None:
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import run_integration_test as integration

    tasks = [f"T{i:03d}" for i in range(1, 7)]
    monkeypatch.setattr(integration, "_discover_tasks", lambda kind: tasks)

    selected = []

    def capture(**kwargs):
        selected.extend(kwargs["task_ids"])
        return {}

    monkeypatch.setattr(integration, "run_ce_runner_batch", capture)
    argv = ["integration", "--mode", "ce-runner", "--no-pytest"]
    monkeypatch.setattr(sys, "argv", [*argv, *selection])
    with pytest.raises(SystemExit):
        integration.main()
    assert selected == [f"T{i:03d}" for i in expected]
