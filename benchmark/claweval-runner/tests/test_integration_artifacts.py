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
import subprocess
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


def test_pytest_timeout_reports_failed_phase(monkeypatch, capsys) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_integration_test as integration

    def time_out(command, *, cwd, timeout):
        assert command[1:3] == ["-m", "pytest"]
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(subprocess, "run", time_out)
    monkeypatch.setattr(sys, "argv", ["integration", "--pytest-only"])

    with pytest.raises(SystemExit) as error:
        integration.main()

    summary = capsys.readouterr()
    assert error.value.code == 1
    assert "pytest 超时" in summary.err
    assert "集成测试总结" in summary.out
    assert any(
        "Phase 3 (" in line and "失败" in line for line in summary.out.splitlines()
    )


def test_cleanup_failure_stops_before_starting_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_integration_test as integration

    traces = tmp_path / "traces"
    older = traces / "old"
    newer = traces / "new"
    older.mkdir(parents=True)
    newer.mkdir()
    os.utime(older, (100, 100))
    os.utime(newer, (200, 200))
    monkeypatch.setattr(integration, "TRACES_DIR", traces)
    monkeypatch.setattr(integration, "_discover_tasks", lambda kind: ["T001"])
    monkeypatch.setattr(
        integration, "run_ce_runner_batch",
        lambda **kwargs: pytest.fail("backend started after cleanup failure"),
    )

    def denied_remove(path, *, ignore_errors=False):
        assert path == older
        if not ignore_errors:
            raise PermissionError(f"fixture cannot remove {path}")

    monkeypatch.setattr(integration.shutil, "rmtree", denied_remove)
    monkeypatch.setattr(sys, "argv", [
        "integration", "--cleanup", "--keep-traces", "1",
        "--mode", "ce-runner", "--tasks-string", "T001", "--no-pytest",
    ])

    with pytest.raises(SystemExit) as error:
        integration.main()

    result = capsys.readouterr()
    assert error.value.code == 1
    assert "无法清理旧 trace" in result.err
    assert str(older) in result.err
    assert "Phase 1: 批量执行任务" not in result.out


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


def _run_cli(tmp_path, monkeypatch, mode, produce, *, tasks="T001", trials=1):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "src"))
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import run_integration_test as integration
    import run_task_compare

    monkeypatch.setattr(integration, "CLAW_EVAL_DIR", tmp_path)
    monkeypatch.setattr(integration, "TRACES_DIR", tmp_path / "traces")
    monkeypatch.setattr(run_task_compare, "CLAW_EVAL_DIR", tmp_path)
    monkeypatch.setattr(integration, "_discover_tasks", lambda kind: ["T001", "T002"])

    # Keep both batch helpers and their before/after trace lookups real.
    calls = []

    def run(cmd, cwd):
        calls.append(cmd[0])
        produce(cmd[0])
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", [
        "integration", "--mode", mode, "--tasks-string", tasks,
        "--trials", str(trials), "--no-pytest",
    ])
    with pytest.raises(SystemExit) as result:
        integration.main()
    expected = {
        "native": ["claw-eval"],
        "ce-runner": ["ce-runner"],
        "both": ["claw-eval", "ce-runner"],
    }
    assert calls == expected[mode]
    return result.value.code


def _write_batch(run, results, summary, task_id="T001"):
    run.mkdir(parents=True)
    (run / f"{task_id}_12345678.jsonl").write_bytes(b"{}\n")
    for filename, value in [("batch_results.json", results), ("batch_summary.json", summary)]:
        if value is not None:
            (run / filename).write_text(json.dumps(value), encoding="utf-8")


@pytest.mark.parametrize(
    ("results", "summary", "trials", "exit_code"),
    [
        ([{"task_id": "T001", "trials": [{}]}], {"pass_hat_1": 1}, 1, 0),
        ([{"task_id": "T001", "trials": []}, {"task_id": "T001", "trials": [{}]}],
         {"pass_hat_1": 1}, 1, 1),
        ([{"task_id": "T001", "trials": [None]}], {"pass_hat_1": 1}, 1, 1),
        ([{"task_id": "T001", "trials": [{"trial": True}]}], {"pass_hat_1": 1}, 1, 1),
        ([{"task_id": "T001", "trials": [{"trial": 0}]}], {"pass_hat_1": 1}, 1, 1),
        ([{"task_id": "T001", "trials": [{"trial": 1}, {"trial": 1}]}], {"pass_hat_2": 1}, 2, 1),
        ([{"task_id": "T001", "trials": [{"trial": 1}, {}]}], {"pass_hat_2": 1}, 2, 1),
        ([{"task_id": "T001", "trials": [{"trial": 2}, {"trial": 1}]}], {"pass_hat_2": 1}, 2, 0),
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
    def produce(command):
        _write_batch(tmp_path / "traces" / "openclaw_current", results, summary)

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce, trials=trials) == exit_code


@pytest.mark.parametrize(
    ("mode", "marked", "entries", "rate", "estimate", "all_pass", "error"),
    [
        ("ce-runner", True, [{"passed": True}, {"passed": False}], 0.5, 1, 0, "pass_hat_k"),
        ("ce-runner", True, [{"passed": True}, {"passed": False}], 1, 0.25, 0, "pass_at_1"),
        ("ce-runner", True, [{}, {}], 0.5, 1, 0, "pass_hat_k"),
        ("ce-runner", True, [{}, {}], 0.5, 0.25, 1, "pass_hat_2"),
        ("ce-runner", True, [{}, {}], 0.5, 0.25, 0, None),
        ("ce-runner", True, [{"passed": True}, {"passed": False}], 0.5, 0.25, 0, None),
        ("ce-runner", False, [{"passed": True}, {"passed": False}], 0.5, 1, 0, None),
        ("native", True, [{"passed": True}, {"passed": False}], 0.5, 1, 0, None),
    ],
)
def test_integration_checks_task_pass_estimates(
    tmp_path, monkeypatch, capsys, mode, marked, entries, rate, estimate, all_pass, error
):
    def produce(command):
        row = {"task_id": "T001", "trials": entries, "pass_at_1": rate, "pass_hat_k": estimate}
        summary = {"trials_per_task": 2, "pass_at_2": 1, "pass_hat_2": all_pass}
        if marked:
            summary["trial_score_sum"] = "fsum"
        _write_batch(tmp_path / "traces" / "run", [row], summary)

    assert _run_cli(tmp_path, monkeypatch, mode, produce, trials=2) == int(error is not None)
    if error:
        assert error in capsys.readouterr().out


@pytest.mark.parametrize("value", [None, True, "1", 0.5, -1, 2])
def test_summary_rejects_impossible_pass_counts(tmp_path, monkeypatch, value):
    def produce(command):
        rows = [{"task_id": "T001", "trials": [{}, {}]}]
        _write_batch(tmp_path / "traces" / "run", rows, {"pass_hat_2": value})

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce, trials=2) == 1


@pytest.mark.parametrize("mode", ["ce-runner", "native"])
@pytest.mark.parametrize(
    ("trial", "summary", "problem"),
    [
        ('"passed":"false"', '"pass_hat_1":1', "passed"),
        ('"passed":0', '"pass_hat_1":1', "passed"),
        ('"passed":true,"error":false', '"pass_hat_1":1', "error"),
        (r'"passed":false,"pa\u0073sed":true', '"pass_hat_1":1', "duplicate"),
        ('"passed":true', '"pass_hat_1":0,"pass_hat_1":1', "duplicate"),
        ('"passed":null', '"pass_hat_1":1', None),
    ],
)
def test_integration_requires_unambiguous_pass_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    trial: str,
    summary: str,
    problem: str | None,
) -> None:
    def produce(command: str) -> None:
        run = tmp_path / "traces" / command
        _write_batch(run, None, None)
        results = '[{"task_id":"T001","trials":[{' + trial + "}]}]"
        (run / "batch_results.json").write_text(results, encoding="utf-8-sig")
        (run / "batch_summary.json").write_text(
            "{" + summary + "}", encoding="utf-8-sig"
        )

    status = _run_cli(tmp_path, monkeypatch, mode, produce)
    if problem is None:
        assert status == 0
    else:
        assert status == 1
        assert problem in capsys.readouterr().out


@pytest.mark.parametrize("extra", ["A_extra", "", None, 7])
def test_extra_task_identity_cannot_inflate_passes(tmp_path, monkeypatch, extra):
    def produce(command):
        rows = [{"task_id": task, "trials": [{}]} for task in ("T001", "A_extra", extra)]
        _write_batch(tmp_path / "traces" / "run", rows, {"pass_hat_1": 3})

    assert _run_cli(tmp_path, monkeypatch, "native", produce) == 1


@pytest.mark.parametrize("key", ["tasks", "total_tasks", "trials_per_task"])
@pytest.mark.parametrize("value", [2, True, 1.0, None, 1])
def test_declared_batch_dimensions(tmp_path, monkeypatch, key, value):
    def produce(command):
        rows = [{"task_id": "T001", "trials": [{}]}]
        _write_batch(tmp_path / "traces" / "run", rows, {"pass_hat_1": 1, key: value})

    status = _run_cli(tmp_path, monkeypatch, "ce-runner", produce)
    assert status == (0 if type(value) is int and value == 1 else 1)


@pytest.mark.parametrize("count", [0, 1, 2, True, None, 1.0])
@pytest.mark.parametrize("last", [{"passed": True}, {"error": "aborted"}])
def test_integration_counts_errored_tasks(tmp_path, monkeypatch, count, last):
    def produce(command):
        entries = [{"error": "timeout", "passed": True}, last]
        rows = [{"task_id": "T001", "trials": entries}]
        summary = {"pass_hat_2": 0, "pass_at_2": int("error" not in last), "errored": count}
        _write_batch(tmp_path / "traces" / "run", rows, summary)

    status = _run_cli(tmp_path, monkeypatch, "ce-runner", produce, trials=2)
    assert status == (0 if type(count) is int and count == 1 else 1)


@pytest.mark.parametrize(
    ("mode", "counts", "expected"),
    [
        ("ce-runner", {"errored": 1}, 0),
        ("ce-runner", {"errored": 0}, 1),
        ("ce-runner", {}, 0),
        ("native", {"errored": 0}, 0),
    ],
)
def test_integration_counts_task_error_when_trials_omit_it(
    tmp_path, monkeypatch, mode, counts, expected
):
    def produce(command):
        rows = [{"task_id": "T001", "error": "timeout", "trials": [{"passed": False}]}]
        _write_batch(tmp_path / "traces" / "run", rows, {"pass_hat_1": 0, **counts})

    assert _run_cli(tmp_path, monkeypatch, mode, produce) == expected


@pytest.mark.parametrize(
    ("mode", "marked", "retry", "expected"),
    [
        ("ce-runner", True, {"passed": True}, 1),
        ("ce-runner", True, {"passed": True, "error": "timeout"}, 0),
        ("ce-runner", True, {"passed": False}, 0),
        ("ce-runner", True, {}, 0),
        ("ce-runner", False, {"passed": True}, 0),
        ("native", True, {"passed": True}, 0),
    ],
)
def test_integration_checks_pass_before_inferring_missing_errors(
    tmp_path, monkeypatch, capsys, mode, marked, retry, expected
):
    def produce(command):
        trials = [{"error": "timeout"}, retry]
        rows = [{"task_id": "T001", "error": "timeout", "trials": trials}]
        summary = {"trials_per_task": 2, "errored": 1, "pass_hat_2": 0, "pass_at_2": 0}
        if marked:
            summary["trial_score_sum"] = "fsum"
        _write_batch(tmp_path / "traces" / "run", rows, summary)

    assert _run_cli(tmp_path, monkeypatch, mode, produce, trials=2) == expected
    if expected:
        assert "T001: task error disagrees with trials" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("mode", "task_error", "retry", "pass_at", "expected"),
    [
        ("ce-runner", "timeout", {"error": None, "passed": True}, 0, 1),
        ("ce-runner", "timeout", {"error": "", "passed": False}, 0, 1),
        ("ce-runner", None, {"error": "aborted"}, 0, 1),
        ("ce-runner", None, {"error": None, "passed": True}, 1, 0),
        ("ce-runner", "timeout", {"error": "aborted"}, 0, 0),
        ("ce-runner", None, {}, 0, 0),
        ("ce-runner", "timeout", {}, 0, 0),
        ("native", "timeout", {"error": None, "passed": True}, 0, 0),
    ],
)
def test_integration_checks_task_error(
    tmp_path, monkeypatch, capsys, mode, task_error, retry, pass_at, expected
):
    def produce(command):
        trials = [{"error": "timeout"}, retry]
        rows = [{"task_id": "T001", "error": task_error, "trials": trials}]
        summary = {
            "errored": 1,
            "pass_hat_2": 0,
            "pass_at_2": pass_at,
            "mean_pass_at_1": pass_at / 2,
        }
        _write_batch(tmp_path / "traces" / "run", rows, summary)

    status = _run_cli(tmp_path, monkeypatch, mode, produce, trials=2)
    assert status == expected
    if expected:
        assert "T001: task error disagrees with trials" in capsys.readouterr().out


def test_integration_rejects_phantom_errors(tmp_path, monkeypatch):
    def produce(command):
        rows = [{"task_id": "T001", "trials": [{"passed": False, "error": ""}]}]
        _write_batch(tmp_path / "traces" / "run", rows, {"pass_hat_1": 0, "errored": 1})

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce) == 1


def test_summary_count_includes_extra_native_tasks(tmp_path, monkeypatch):
    def produce(command):
        rows = [{"task_id": task, "trials": [{}]} for task in ("T001", "T001_extra")]
        _write_batch(tmp_path / "traces" / "run", rows, {"pass_hat_1": 2})

    assert _run_cli(tmp_path, monkeypatch, "native", produce) == 0


@pytest.mark.parametrize(
    ("entries", "pass_at", "pass_hat", "exit_code"),
    [
        ([{"passed": True}, {"passed": False}], 0, 0, 1),
        ([{"passed": True}, {"passed": False}], 1, 0, 0),
        ([{"passed": True, "error": "timeout"}, {"passed": False}], 1, 0, 1),
        ([{"passed": False}, {}], 1, 0, 0),
        ([{"passed": False}, {}], 0, 0, 0),
        ([{}, {}], 0, 1, 1),
        ([{}], 1, 0, 1),
        ([{}], True, 1, 1),
    ],
)
def test_integration_checks_any_pass_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entries: list[dict],
    pass_at: int,
    pass_hat: int,
    exit_code: int,
) -> None:
    trials = len(entries)
    key = f"pass_at_{trials}"

    def produce(command: str) -> None:
        rows = [{"task_id": "T001", "trials": entries}]
        summary = {key: pass_at, f"pass_hat_{trials}": pass_hat}
        _write_batch(tmp_path / "traces" / "run", rows, summary)

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce, trials=trials) == exit_code
    if exit_code:
        assert key in capsys.readouterr().out


@pytest.mark.parametrize(
    ("entries", "any_pass", "mean", "exit_code"),
    [
        ([{"passed": True}, {"passed": False}], 1, 1, 1),
        ([{"passed": True}, {"error": "timeout", "passed": True}], 1, 0.5, 0),
        ([{}, {}], 1, 0, 1),
        ([{}, {}], 1, 0.5, 0),
        ([{}, {}], None, 0.25, 1),
        ([{}, {}], None, False, 1),
        ([{"passed": True}, {}, {"passed": False}], 1, 1 - 2 / 3, 0),
    ],
)
def test_integration_checks_single_attempt_rate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entries: list[dict],
    any_pass: int | None,
    mean: float,
    exit_code: int,
) -> None:
    trials = len(entries)

    def produce(command: str) -> None:
        rows = [{"task_id": "T001", "trials": entries}]
        summary = {f"pass_hat_{trials}": 0, "mean_pass_at_1": mean}
        if any_pass is not None:
            summary[f"pass_at_{trials}"] = any_pass
        _write_batch(tmp_path / "traces" / command, rows, summary)

    status = _run_cli(tmp_path, monkeypatch, "ce-runner", produce, trials=trials)
    assert status == exit_code
    if exit_code:
        assert "mean_pass_at_1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("mode", "field", "literal", "problem"),
    [
        ("ce-runner", "input_tokens", "true", "input_tokens"),
        ("native", "output_tokens", "-1", "output_tokens"),
        ("ce-runner", "input_tokens", "9007199254740992.5", "input_tokens"),
        ("native", "wall_time_s", "-0.5", "wall_time_s"),
        ("ce-runner", "other", "[1e400]", "non-finite"),
        ("native", "input_tokens", "9007199254740993.0", None),
        ("ce-runner", "wall_time_s", "null", None),
    ],
)
def test_integration_checks_trial_usage_without_summary_totals(
    tmp_path, monkeypatch, capsys, mode, field, literal, problem
):
    def produce(command):
        run = tmp_path / "traces" / command
        row = {"task_id": "T001", "trials": [{"error": "timeout", field: "VALUE"}]}
        _write_batch(run, [row], {"pass_hat_1": 0})
        # Preserve numeric literals which would round in a Python float.
        (run / "batch_results.json").write_text(
            json.dumps([row]).replace('"VALUE"', literal), encoding="utf-8"
        )

    assert _run_cli(tmp_path, monkeypatch, mode, produce) == int(problem is not None)
    if problem:
        assert problem in capsys.readouterr().out


@pytest.mark.parametrize(
    ("mode", "marker", "seconds", "total", "problem"),
    [
        ("ce-runner", "trial_score_sum", 1, 1, "total_wall_time_s"),
        ("ce-runner", "trial_score_sum", 1, 3.5, None),
        ("ce-runner", "task_mean_sum", 1, 4, "total_wall_time_s"),
        ("ce-runner", "task_mean_sum", None, 1, "total_wall_time_s"),
        ("ce-runner", "task_mean_sum", None, 4, None),
        ("ce-runner", "trial_score_sum", True, 3.5, "task[0].trials[1].wall_time_s"),
        ("ce-runner", "trial_score_sum", 1, None, "total_wall_time_s"),
        ("ce-runner", "mean_pass_at_1", 1, 1, "total_wall_time_s"),
        ("ce-runner", None, 1, 1, None),
        ("native", "trial_score_sum", 1, 1, None),
    ],
)
def test_integration_checks_batch_wall_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    marker: str | None,
    seconds: float | None,
    total: float | None,
    problem: str | None,
) -> None:
    def produce(command: str) -> None:
        entries = [
            {"error": "timeout", "wall_time_s": 2.5},
            {"passed": True, "wall_time_s": seconds},
        ]
        rows = [{"task_id": "T001", "trials": entries}]
        summary = {"trials_per_task": 2, "pass_hat_2": 0, "total_wall_time_s": total}
        if marker:
            summary[marker] = 0.5 if marker == "mean_pass_at_1" else "fsum"
        _write_batch(tmp_path / "traces" / command, rows, summary)

    status = _run_cli(tmp_path, monkeypatch, mode, produce, trials=2)
    assert status == int(problem is not None)
    if problem:
        assert problem in capsys.readouterr().out


@pytest.mark.parametrize(("total", "expected"), [(2, 1), (5, 0)])
def test_integration_bounds_wall_time_with_extra_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, total: int, expected: int
) -> None:
    def produce(command: str) -> None:
        rows = [
            {"task_id": "extra", "trials": [{"wall_time_s": 2}]},
            {"task_id": "T001", "error": "timeout", "trials": [{"wall_time_s": 3}]},
        ]
        summary = {
            "pass_hat_1": 0,
            "trial_score_sum": "fsum",
            "total_wall_time_s": total,
        }
        _write_batch(tmp_path / "traces" / command, rows, summary)

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce) == expected


@pytest.mark.parametrize(
    ("mode", "fields", "problem"),
    [
        (
            "ce-runner",
            {"trial_score_sum": "fsum", "task_mean_sum": "fsu", "avg_score": 0.1},
            "task_mean_sum",
        ),
        ("ce-runner", {"trial_score_sum": None}, "trial_score_sum"),
        ("ce-runner", {"task_mean_sum": "fsum", "avg_score": 0.1}, "avg_score"),
        ("native", {"trial_score_sum": None, "avg_score": 0.1}, None),
    ],
)
def test_integration_checks_sum_markers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    fields: dict,
    problem: str | None,
) -> None:
    def produce(command: str) -> None:
        rows = [{"task_id": "T001", "trials": [{"task_score": 0.8, "passed": True}]}]
        summary = {"trials_per_task": 1, "pass_hat_1": 1, **fields}
        _write_batch(tmp_path / "traces" / command, rows, summary)

    assert _run_cli(tmp_path, monkeypatch, mode, produce) == (1 if problem else 0)
    if problem:
        assert problem in capsys.readouterr().out


@pytest.mark.parametrize(("average", "exit_code"), [(0.8, 0), (1.0, 1)])
def test_integration_checks_batch_score_even_when_all_trials_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    average: float,
    exit_code: int,
) -> None:
    def produce(command: str) -> None:
        rows = [{"task_id": "T001", "trials": [{"task_score": 0.8, "passed": True}]}]
        summary = {
            "trials_per_task": 1,
            "pass_hat_1": 1,
            "pass_at_1": 1,
            "mean_pass_at_1": 1.0,
            "trial_score_sum": "fsum",
            "task_mean_sum": "fsum",
            "avg_score": average,
        }
        _write_batch(tmp_path / "traces" / command, rows, summary)

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce) == exit_code
    if exit_code:
        assert "avg_score disagrees" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("field", "partial"),
    [("avg_score", False), ("avg_passed", False), ("avg_score", True)],
)
def test_integration_rejects_swapped_task_grades(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    field: str,
    partial: bool,
) -> None:
    def produce(command: str) -> None:
        first = {"task_id": "T001", "trials": [{"passed": True, "task_score": 0.8}]}
        second = {"task_id": "T002", "trials": [{"passed": False, "task_score": 0.2}]}
        first[field], second[field] = (0.2, 0.8) if field == "avg_score" else (False, True)
        summary = {"pass_hat_1": 1, "pass_at_1": 1, "trial_score_sum": "fsum"}
        if partial:
            del first["trials"][0]["task_score"]
        else:
            summary["avg_score"] = 0.5
        run = tmp_path / "traces" / command
        _write_batch(run, [first, second], summary)
        (run / "T002_12345678.jsonl").write_bytes(b"{}\n")

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce, tasks="T001,T002") == 1
    task = "T002" if partial else "T001"
    assert f"{field} disagrees with trials for task '{task}'" in capsys.readouterr().out


def test_integration_checks_task_verdict_without_individual_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def produce(command: str) -> None:
        task = {"task_id": "T001", "trials": [{}], "avg_score": 0.2, "avg_passed": True}
        summary = {"pass_hat_1": 0, "trial_score_sum": "fsum"}
        _write_batch(tmp_path / "traces" / command, [task], summary)

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce) == 1
    assert "avg_passed disagrees with avg_score for task 'T001'" in capsys.readouterr().out


def test_integration_checks_rounded_task_grade_after_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def produce(command: str) -> None:
        row = {
            "task_id": "T001",
            "trials": [{"task_score": 0.74996}, {"error": "timeout", "task_score": 0}],
            "avg_score": 0.75,
            "avg_passed": True,
        }
        summary = {"pass_hat_2": 0, "trial_score_sum": "fsum"}
        _write_batch(tmp_path / "traces" / command, [row], summary)

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce, trials=2) == 0


@pytest.mark.parametrize(
    ("average", "exit_code"), [(0.7501, 0), (0.75, 1), (0.7334, 1)]
)
def test_integration_weights_unrounded_task_means_equally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, average: float, exit_code: int
) -> None:
    def produce(command: str) -> None:
        rows = [
            {
                "task_id": "T001",
                "trials": [
                    {"task_score": 0.80004},
                    {"error": "timeout", "task_score": 0},
                ],
            },
            {"task_id": "T002", "trials": [{"task_score": 0.70014}] * 2},
        ]
        # Averaging the three scores gives 0.7334. Rounding each task gives 0.75.
        summary = {
            "pass_hat_2": 0,
            "trial_score_sum": "fsum",
            "task_mean_sum": "fsum",
            "avg_score": average,
        }
        run = tmp_path / "traces" / command
        _write_batch(run, rows, summary)
        (run / "T002_12345678.jsonl").write_bytes(b"{}\n")

    assert _run_cli(
        tmp_path, monkeypatch, "ce-runner", produce, tasks="T001,T002", trials=2
    ) == exit_code


@pytest.mark.parametrize(
    ("trial", "expected"),
    [
        ({"task_score": False}, 1),
        ({"task_score": "0.0"}, 1),
        ({"task_score": []}, 1),
        ({"task_score": None}, 0),
        ({"task_score": 0.9}, 0),
        ({"error": "timeout", "task_score": False}, 0),
    ],
)
def test_missing_trial_grade_cannot_hide_an_invalid_sibling(
    tmp_path, monkeypatch, capsys, trial, expected
):
    def produce(command):
        row = {"task_id": "T001", "trials": [{}, trial], "avg_score": 0.9, "avg_passed": True}
        summary = {"trial_score_sum": "fsum", "pass_hat_2": 0, "avg_score": 0.9}
        _write_batch(tmp_path / "traces" / command, [row], summary)

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce, trials=2) == expected
    if expected:
        assert "invalid task_score for task 'T001'" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("mode", "marked", "trial"),
    [
        ("native", True, {"task_score": 0.8}),
        ("ce-runner", False, {"task_score": 0.8}),
        ("ce-runner", True, {}),
    ],
)
def test_integration_skips_unverifiable_batch_score(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    marked: bool,
    trial: dict,
) -> None:
    def produce(command: str) -> None:
        rows = [{"task_id": "T001", "trials": [trial], "avg_score": 1.0, "avg_passed": True}]
        summary = {"pass_hat_1": 1, "avg_score": 1.0}
        if marked:
            summary["trial_score_sum"] = "fsum"
        _write_batch(tmp_path / "traces" / command, rows, summary)

    assert _run_cli(tmp_path, monkeypatch, mode, produce) == 0


@pytest.mark.parametrize(("pass_at", "exit_code"), [(1, 1), (2, 0)])
def test_native_extra_cannot_hide_mixed_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pass_at: int, exit_code: int
) -> None:
    def produce(command: str) -> None:
        rows = [
            {"task_id": "T001", "trials": [{"passed": True}, {"passed": False}]},
            {"task_id": "T001_extra", "trials": [{}, {}]},
        ]
        # Only the extra task can have passed both trials.
        summary = {"pass_at_2": pass_at, "pass_hat_2": 1}
        _write_batch(tmp_path / "traces" / "native", rows, summary)

    assert _run_cli(tmp_path, monkeypatch, "native", produce, trials=2) == exit_code


@pytest.mark.parametrize(
    ("second", "error", "exit_code"),
    [
        ("first/./pass.jsonl", None, 1),
        ("other/pass.jsonl", None, 0),
        ("first/pass.jsonl", "timeout", 0),
    ],
)
def test_native_batch_checks_shared_trace_paths(tmp_path, monkeypatch, second, error, exit_code):
    def produce(command):
        rows = [
            {"task_id": "T001", "trials": [{"trace": "first/pass.jsonl", "passed": True}]},
            {"task_id": "T002", "trials": [{"trace": second, "passed": True, "error": error}]},
        ]
        run = tmp_path / "traces" / "native"
        _write_batch(run, rows, {"pass_hat_1": 1 if error else 2})
        (run / "T002_12345678.jsonl").write_bytes(b"{}\n")

    assert _run_cli(tmp_path, monkeypatch, "native", produce, tasks="T001,T002") == exit_code


def test_native_batch_accepts_unnumbered_success_and_zero_based_error(tmp_path, monkeypatch):
    def produce(command):
        rows = [{"task_id": "T001", "trials": [{"trial": 0, "error": "timeout"}, {}]}]
        _write_batch(tmp_path / "traces" / "native", rows, {"pass_hat_2": 0})

    assert _run_cli(tmp_path, monkeypatch, "native", produce, trials=2) == 0


RESULTS = [{"task_id": "T001", "trials": [{}]}]
SUMMARY = {"pass_hat_1": 1}


@pytest.mark.parametrize("mode", ["native", "ce-runner", "both"])
def test_no_new_trace_rejects_complete_prior_batch(tmp_path, monkeypatch, capsys, mode):
    _write_batch(tmp_path / "traces" / "openclaw_prior", RESULTS, SUMMARY)
    assert _run_cli(tmp_path, monkeypatch, mode, lambda command: None) == 1
    # Phase 1 already fails here. Phase 2 must not report the old batch as valid.
    lines = capsys.readouterr().out.splitlines()
    assert any("Phase 2 (" in line and "失败" in line for line in lines)


def test_empty_trace_cannot_validate_complete_batch(tmp_path, monkeypatch):
    def produce(command):
        current = tmp_path / "traces" / "openclaw_current"
        _write_batch(current, RESULTS, SUMMARY)
        (current / "T001_12345678.jsonl").write_bytes(b"")

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce) == 1


@pytest.mark.parametrize(("complete", "exit_code"), [(True, 0), (False, 1)])
def test_ignore_newer_unrelated_batch(tmp_path, monkeypatch, complete, exit_code):
    traces = tmp_path / "traces"
    _write_batch(traces / "openclaw_other", RESULTS, None if complete else SUMMARY)

    def produce(command):
        current = traces / "openclaw_current"
        _write_batch(current, RESULTS, SUMMARY if complete else None)
        os.utime(current, (1_000_000_000, 1_000_000_000))

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce) == exit_code


@pytest.mark.parametrize(
    ("mode", "native_summary", "ce_summary", "exit_code"),
    [
        ("native", SUMMARY, None, 0),
        ("both", None, SUMMARY, 1),
        ("both", SUMMARY, None, 1),
        ("both", SUMMARY, SUMMARY, 0),
    ],
)
def test_check_each_backend(tmp_path, monkeypatch, mode, native_summary, ce_summary, exit_code):
    traces = tmp_path / "traces"

    def produce(command):
        if command == "claw-eval":
            _write_batch(traces / "model_native", RESULTS, native_summary)
        else:
            _write_batch(traces / "openclaw_ce", RESULTS, ce_summary)

    assert _run_cli(tmp_path, monkeypatch, mode, produce) == exit_code


def test_reject_mixed_batch_directories(tmp_path, monkeypatch):
    results = [*RESULTS, {"task_id": "T002", "trials": [{}]}]
    traces = tmp_path / "traces"

    def produce(command):
        _write_batch(traces / "openclaw_first", results, SUMMARY)
        _write_batch(traces / "openclaw_second", results, SUMMARY, "T002")

    assert _run_cli(tmp_path, monkeypatch, "ce-runner", produce, tasks="T001,T002") == 1


@pytest.mark.parametrize(
    "selection",
    [
        ["--tasks-string", ""],
        ["--tasks-string", " , "],
        ["--range", ""],
        ["--count", "-1"],
        ["--parallel", "0"],
        ["--timeout", "-1"],
        ["--trials", "0"],
        ["--keep-traces", "-1"],
        ["--tasks-string", "T001, T002, T001 "],
        ["--tasks-string", "T001", "--typ", "T"],
        ["--tasks-string", "T001", "--cou=5"],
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
        (["--range", "2-3"], [1, 2]),
        (["--typ", "T", "--range", "1-1"], [1]),
        (["--type=T", "--range", "1-1"], [1]),
        (["--tasks-string", "T002"], [2]),
        (["--tasks-string", "T002", "--trials", "2", "--keep-traces", "0"], [2]),
    ],
)
def test_integration_preserves_explicit_and_default_selection(
    monkeypatch: pytest.MonkeyPatch, selection: list[str], expected: list[int]
) -> None:
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "scripts"))
    import run_integration_test as integration

    tasks = [f"T{i:03d}" for i in range(1, 7)]
    monkeypatch.setattr(
        integration, "_discover_tasks",
        lambda kind: ["C001", *tasks] if kind is None else tasks,
    )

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


@pytest.mark.parametrize(
    ("results", "requested", "trials", "native", "pass_hat", "expected"),
    [
        # #15919 repro: a failed trial rules out all-pass, while 0 remains valid.
        (
            [{"task_id": "T001", "trials": [{"passed": True}, {"passed": False}]}],
            ["T001"],
            2,
            False,
            1,
            False,
        ),
        (
            [{"task_id": "T001", "trials": [{"passed": True}, {"passed": False}]}],
            ["T001"],
            2,
            False,
            0,
            True,
        ),
        # Execution errors rule out all-pass even with a retained passed=True flag.
        (
            [{"task_id": "T001", "trials": [{"passed": True, "error": "timeout"}, {"passed": True}]}],
            ["T001"],
            2,
            False,
            1,
            False,
        ),
        (
            [{"task_id": "T001", "trials": [{"passed": True, "error": "timeout"}, {"passed": True}]}],
            ["T001"],
            2,
            False,
            0,
            True,
        ),
        (
            [{"task_id": "T001", "error": "worker crash", "trials": [{"passed": True}, {"passed": True}]}],
            ["T001"],
            2,
            False,
            1,
            False,
        ),
        # All-passing trials require pass_hat to reflect them.
        (
            [{"task_id": "T001", "trials": [{"passed": True}, {"passed": True}]}],
            ["T001"],
            2,
            False,
            1,
            True,
        ),
        (
            [{"task_id": "T001", "trials": [{"passed": True}, {"passed": True}]}],
            ["T001"],
            2,
            False,
            0,
            False,
        ),
        # Unknown outcomes remain undecided; a single failure still rules out all-pass.
        (
            [{"task_id": "T001", "trials": [{"passed": True}, {}]}],
            ["T001"],
            2,
            False,
            0,
            True,
        ),
        (
            [{"task_id": "T001", "trials": [{"passed": True}, {}]}],
            ["T001"],
            2,
            False,
            1,
            True,
        ),
        (
            [{"task_id": "T001", "trials": [{"passed": False}, {}]}],
            ["T001"],
            2,
            False,
            1,
            False,
        ),
        # Unrequested native tasks stay undecided (contribute 0..1 each).
        (
            [
                {"task_id": "T001", "trials": [{"passed": True}, {"passed": False}]},
                {"task_id": "T001_extra", "trials": [{"passed": True}, {"passed": True}]},
            ],
            ["T001"],
            2,
            True,
            1,
            True,
        ),
        (
            [
                {"task_id": "T001", "trials": [{"passed": True}, {"passed": False}]},
                {"task_id": "T001_extra", "trials": [{"passed": True}, {"passed": True}]},
            ],
            ["T001"],
            2,
            True,
            2,
            False,
        ),
        (
            [
                {"task_id": "T001", "trials": [{"passed": True}, {"passed": True}]},
                {"task_id": "T001_extra", "trials": [{"passed": False}, {"passed": False}]},
            ],
            ["T001"],
            2,
            True,
            0,
            False,
        ),
    ],
)
def test_check_batch_artifacts_bounds_pass_hat_by_recorded_trials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    results: list[dict],
    requested: list[str],
    trials: int,
    native: bool,
    pass_hat: int,
    expected: bool,
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_integration_test as integration

    (tmp_path / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")
    (tmp_path / "batch_summary.json").write_text(
        json.dumps({f"pass_hat_{trials}": pass_hat}), encoding="utf-8"
    )
    assert (
        integration._check_batch_artifacts(tmp_path, requested, trials, native=native)
        is expected
    )


@pytest.mark.parametrize("bad_args", [
    ["--config", ""], ["--config", "   "], ["--config", "bad\x00.yaml"],
    ["--report", ""], ["--report", "   "], ["--report", "bad\x00.json"],
    ["--tasks-string", "../escape"], ["--tasks-string", "T001\x00"],
])
def test_invalid_paths_stop_before_cleanup_or_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_args: list[str]
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_integration_test as integration
    calls: list[str] = []
    monkeypatch.setattr(integration, "TRACES_DIR", tmp_path)
    monkeypatch.setattr(integration, "_discover_tasks", lambda kind: ["T001"])
    monkeypatch.setattr(integration, "_cleanup_old_traces", lambda **kw: calls.append("cleanup"))
    monkeypatch.setattr(integration, "run_ce_runner_batch", lambda **kw: calls.append("run") or {})
    monkeypatch.setattr(sys, "argv", ["integration", "--mode", "ce-runner", "--cleanup", "--no-pytest", *bad_args])
    with pytest.raises(SystemExit) as error:
        integration.main()
    assert error.value.code == 2 and calls == []


@pytest.mark.parametrize("kind", ["direct", "relative", "hardlink", "symlink", "separate"])
def test_pytest_report_preserves_integration_config(tmp_path, monkeypatch, capsys, kind):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_integration_test as integration

    monkeypatch.setattr(integration, "_REPO_ROOT", tmp_path)
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)
    config = tmp_path / "config.yaml"
    config.write_bytes(b"defaults: {}")
    report = tmp_path / "report.json"
    if kind == "direct":
        report = config
    elif kind == "relative":
        report = Path("..") / config.name
    elif kind == "separate":
        report.write_bytes(config.read_bytes())
    else:
        try:
            if kind == "hardlink":
                report.hardlink_to(config)
            else:
                report.symlink_to(config)
        except OSError as exc:
            pytest.skip(str(exc))

    calls = []
    monkeypatch.setattr(integration, "_select_tasks", lambda *a, **kw: [])
    monkeypatch.setattr(integration, "_cleanup_old_traces", lambda **kw: calls.append("cleanup"))
    monkeypatch.setattr(integration, "_run_pytest", lambda **kw: calls.append("pytest") or True)
    monkeypatch.setattr(sys, "argv", [
        "integration", "--pytest-only", "--cleanup", "--config", str(config), "--report", str(report)
    ])
    with pytest.raises(SystemExit) as error:
        integration.main()
    if kind == "separate":
        assert error.value.code == 0
        assert calls == ["cleanup", "pytest"]
    else:
        assert error.value.code == 2
        assert calls == []
        message = capsys.readouterr().err
        assert "--report" in message and "--config" in message
    assert config.read_bytes() == b"defaults: {}"


def test_integration_config_and_report_reject_dir_and_blank_home_and_keep_dot_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_integration_test as integration
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", "   ")
    monkeypatch.setenv("USERPROFILE", "   ")
    for bad in (["--config", "~/c.yaml"], ["--report", "~/r.json"], ["--config", str(tmp_path)], ["--report", str(tmp_path)]):
        monkeypatch.setattr(sys, "argv", ["integration", "--pytest-only", *bad])
        with pytest.raises(SystemExit) as error:
            integration.main()
        assert error.value.code == 2
    captured: list[str | None] = []
    monkeypatch.setattr(integration, "_run_pytest", lambda verbose, report_file: captured.append(report_file) or True)
    monkeypatch.setattr(sys, "argv", ["integration", "--pytest-only", "--report", "./~/rep.json"])
    with pytest.raises(SystemExit) as error:
        integration.main()
    assert error.value.code == 0 and captured == [str(tmp_path / "~" / "rep.json")]


@pytest.mark.parametrize(
    "report_rel",
    [
        "pyproject.toml/out.json",
        "pyproject.toml/nested/out.json",
        "pyproject.toml/",
        "pyproject.toml/.",
    ],
)
def test_report_with_non_directory_ancestor_stops_before_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    report_rel: str,
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_integration_test as integration

    blocker = tmp_path / "pyproject.toml"
    blocker.write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    calls: list[str] = []
    monkeypatch.setattr(integration, "TRACES_DIR", tmp_path / "traces")
    monkeypatch.setattr(integration, "_cleanup_old_traces", lambda **kw: calls.append("cleanup"))
    monkeypatch.setattr(
        integration, "_run_pytest", lambda verbose, report_file: calls.append("pytest") or True
    )
    monkeypatch.setattr(
        sys, "argv", ["integration", "--pytest-only", "--cleanup", "--report", report_rel]
    )

    with pytest.raises(SystemExit) as error:
        integration.main()

    assert error.value.code == 2
    assert calls == []
    assert "--report" in capsys.readouterr().err
