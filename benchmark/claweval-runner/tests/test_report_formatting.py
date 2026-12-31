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

import csv
import importlib.util
import json
import ntpath
import posixpath
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.mark.parametrize("setting", ["relative", "absolute", "default", "empty", "missing", "explicit"])
def test_summary_cli_uses_only_configured_trace_root(tmp_path: Path, setting: str) -> None:
    config_dir = tmp_path / "claw-eval"
    config_dir.mkdir()
    trace_name = "traces" if setting == "default" else "evidence"
    intended = config_dir / trace_name
    config = config_dir / "config.yaml"
    value = intended.as_posix() if setting == "absolute" else trace_name
    config.write_text(
        "defaults: {}\n" if setting == "default" else f"defaults:\n  trace_dir: {json.dumps(value)}\n"
    )

    def write_batch(root: Path, task_id: str) -> Path:
        run = root / "run"
        run.mkdir(parents=True)
        path = run / "batch_results.json"
        task = {"task_id": task_id, "task_name": "example", "difficulty": "easy", "trials": [{}]}
        path.write_text(json.dumps([task]))
        return path

    write_batch(tmp_path / trace_name, "unrelated")
    if setting == "empty":
        intended.mkdir()
    elif setting != "missing":
        write_batch(intended, "selected")
    command = [
        sys.executable, str(SCRIPTS / "summarize_results.py"),
        "--config", str(config), "--format", "csv",
    ]
    if setting in {"empty", "missing"}:
        write_batch(config_dir / "traces", "fallback")
    if setting == "explicit":
        command.extend(["--input", str(write_batch(tmp_path / "overrides", "explicit"))])
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    if setting in {"empty", "missing"}:
        assert result.returncode != 0
        assert str(intended) in result.stderr
        assert not result.stdout
    else:
        assert result.returncode == 0, result.stderr
        expected = "explicit" if setting == "explicit" else "selected"
        assert list(csv.reader(result.stdout.splitlines()))[1][0] == expected


@pytest.mark.parametrize("configured", ["  evidence  ", "   "])
def test_summary_and_analysis_select_same_configured_batch(tmp_path, configured):
    config = tmp_path / "config.yaml"
    config.write_text(f"defaults:\n  trace_dir: {json.dumps(configured)}\n")
    for directory, task in [(configured, "stale"), (configured.strip() or "traces", "live")]:
        target = tmp_path / directory / "run"
        target.mkdir(parents=True)
        (target / "batch_results.json").write_text(
            json.dumps([{"task_id": task, "trials": [{}]}])
        )
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "summarize_results.py"), "-c", str(config), "-f", "csv"],
        capture_output=True, text=True, check=True,
    )
    assert list(csv.reader(result.stdout.splitlines()))[1][0] == "live"


@pytest.fixture(params=["analyze", "summarize_results"])
def entrypoint(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        f"report_format_{request.param}", SCRIPTS / f"{request.param}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_score_boundaries_survive_table_and_csv(entrypoint: ModuleType) -> None:
    probability = (1 / 8) ** 8
    data = [
        {
            "task_id": "A",
            "avg_score": 0.7499,
            "avg_passed": False,
            "trials": [{"task_score": 0.7499, "passed": False, "wall_time_s": 0.7499}],
        },
        {"task_id": "B", "pass_at_1": 1 / 8, "pass_hat_k": probability},
        {"task_id": "C", "pass_at_1": 0.999, "pass_hat_k": 0.001},
    ]
    build = getattr(entrypoint, "build_summary_table", None) or entrypoint.build_table
    table = build(data)
    assert "0.7499" in entrypoint.render_table(table)
    a, b, c = csv.DictReader(entrypoint.render_csv(table).splitlines())
    assert a["Task Score"] == a["Avg Score"] == "0.7499"
    assert a["Passed"] == a["Overall"] == "N"
    assert a["Wall Time(s)"] == "0.75"
    assert float(b["PassHatK"]) == probability
    assert c["Pass@1"] == "0.999"
    assert c["PassHatK"] == "0.001"


def test_task_only_archive_keeps_outcomes_in_summary(entrypoint: ModuleType) -> None:
    data = [
        {"task_id": "placeholder", "trials": []},
        {
            "task_id": "finished",
            "task_name": "Finished task",
            "difficulty": "hard",
            "avg_passed": True,
            "avg_score": 0.875,
            "pass_at_1": 1,
            "pass_hat_k": 1,
        },
        {"task_id": "failed", "avg_passed": False, "avg_score": 0, "trials": []},
        {"task_id": "score-only", "avg_score": 0, "trials": []},
        {"task_id": "worker-error", "error": "worker timed out", "trials": []},
    ]
    entrypoint.validate_pass_flags(data)
    build = getattr(entrypoint, "build_summary_table", None) or entrypoint.build_table
    rows = list(csv.DictReader(entrypoint.render_csv(build(data)).splitlines()))
    assert [row["Task ID"] for row in rows] == [
        "failed",
        "finished",
        "score-only",
        "worker-error",
    ]
    assert [row["Overall"] for row in rows] == ["N", "Y", "N/A", "ERROR"]
    assert [row["Avg Score"] for row in rows[:3]] == ["0", "0.88", "0"]
    assert rows[1]["Task Name"] == "Finished task"
    assert rows[1]["Difficulty"] == "hard"
    assert rows[1]["Pass@1"] == rows[1]["PassHatK"] == "1"
    assert rows[3]["Failure Reason"] == "worker timed out"
    assert all(not row["Trial"] and not row["Trial ID"] and not row["Passed"] for row in rows)


@pytest.mark.parametrize("host_path", [ntpath, posixpath], ids=["windows", "posix"])
@pytest.mark.parametrize(
    "prefix",
    [
        "C:\\run\\",
        "\\\\server\\share\\run\\",
        "//server/share/run/",
        "/run/",
        "//work/",
    ],
)
def test_archive_paths_retain_failure_evidence(
    entrypoint: ModuleType,
    prefix: str,
    host_path: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import report_formatting

    # Exercise the reporting host's parser without replacing os.path for pytest.
    monkeypatch.setattr(report_formatting, "os", SimpleNamespace(path=host_path))
    name = "T001_abc123.jsonl"
    trial = {"trace": prefix + name, "passed": False}
    data = [{"task_id": "T001", "trials": [trial]}]
    reports = {
        name: {
            "status": "fail",
            "failure_classification": {
                "category": "tool_error",
                "key_reason_zh": "timeout",
            },
        }
    }
    builder = getattr(entrypoint, "build_summary_table", None) or entrypoint.build_table
    table = builder(data, reports)
    row = table[1]
    assert row[4] == "abc123"
    assert row[-1] == "tool_error | timeout"
    summary = next(csv.DictReader(entrypoint.render_csv(table).splitlines()))
    assert summary["Trial ID"] == "abc123"
    assert summary["Failure Reason"] == "tool_error | timeout"
    if hasattr(entrypoint, "build_structured_data"):
        result = entrypoint.build_structured_data(data, reports, "archived")
        assert result["failure_distribution"] == {"tool_error": 1}
        assert result["tasks"][0]["trials"][0]["failure_reason"] == "timeout"


@pytest.mark.parametrize("entrypoint", ["analyze", "summarize_results"], indirect=True)
def test_trial_id_mismatch_does_not_attach_saved_failure(entrypoint: ModuleType) -> None:
    data = [
        {
            "task_id": "T001",
            "trials": [
                {
                    "trace": "T001_clock_a1b2c3d4.jsonl",
                    "passed": False,
                    "task_score": 0.25,
                }
            ],
        }
    ]
    reports = {
        "T001_clock_a1b2c3d4.jsonl": {
            "task_id": "T001",
            "trial_id": "feedbeef",
            "status": "fail",
            "task_score": 0.25,
            "failure_classification": {
                "category": "tool_error",
                "key_reason_zh": "diagnosis from another trial",
            },
        }
    }
    builder = getattr(entrypoint, "build_summary_table", None) or entrypoint.build_table
    rows = builder(data, reports)
    assert rows[1][-1] == "N/A"
    reports["T001_clock_a1b2c3d4.jsonl"]["trial_id"] = "a1b2c3d4"
    rows = builder(data, reports)
    assert rows[1][-1] == "tool_error | diagnosis from another trial"


@pytest.mark.parametrize("report_variant", ["matching", "legacy"])
def test_structured_report_counts_matching_and_legacy_diagnostics(
    report_variant: str,
) -> None:
    path = Path(__file__).parents[1] / "scripts" / "analyze.py"
    spec = importlib.util.spec_from_file_location("analyze_for_report_matching", path)
    assert spec and spec.loader
    analyze = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analyze)
    data = [{
        "task_id": "T001",
        "trials": [{
            "trace": "T001_clock_a1b2c3d4.jsonl",
            "passed": False,
            "task_score": 0.25,
        }],
    }]
    report = {
        "task_id": "T001",
        "status": "fail",
        "task_score": 0.25,
        "failure_classification": {"category": "tool_error", "key_reason_zh": "timeout"},
    }
    if report_variant == "matching":
        report["trial_id"] = "a1b2c3d4"
    result = analyze.build_structured_data(
        data, {"T001_clock_a1b2c3d4.jsonl": report}, "archived"
    )
    assert result["failure_distribution"] == {"tool_error": 1}
    assert result["tasks"][0]["trials"][0]["failure_category"] == "tool_error"


def test_structured_report_ignores_mismatched_trial_diagnostic() -> None:
    path = Path(__file__).parents[1] / "scripts" / "analyze.py"
    spec = importlib.util.spec_from_file_location("analyze_for_report_mismatch", path)
    assert spec and spec.loader
    analyze = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analyze)
    data = [{
        "task_id": "T001",
        "trials": [{
            "trace": "T001_clock_a1b2c3d4.jsonl",
            "passed": False,
            "task_score": 0.25,
        }],
    }]
    result = analyze.build_structured_data(
        data,
        {
            "T001_clock_a1b2c3d4.jsonl": {
                "task_id": "T001",
                "trial_id": "feedbeef",
                "status": "fail",
                "task_score": 0.25,
                "failure_classification": {
                    "category": "tool_error",
                    "key_reason_zh": "foreign trial",
                },
            }
        },
        "archived",
    )
    trial = result["tasks"][0]["trials"][0]
    assert result["failure_distribution"] == {}
    assert "failure_category" not in trial
    assert trial["task_score"] == 0.25
    assert trial["passed"] is False


@pytest.mark.parametrize("with_reports", [False, True])
def test_trial_rows_keep_order_and_summary_cells(
    entrypoint: ModuleType, with_reports: bool
) -> None:
    data = [
        {
            "task_id": "T002",
            "task_name": "No trials",
            "difficulty": "hard",
            "trials": [],
        },
        {
            "task_id": "T001",
            "task_name": "邮件,整理",
            "difficulty": "easy",
            "avg_score": 0.75,
            "pass_at_1": 0.5,
            "pass_hat_k": 0,
            "avg_passed": True,
            "trials": [
                {
                    "trace": "traces/T001_abc123.jsonl",
                    "input_tokens": 10,
                    "output_tokens": 2.0,
                    "model_time_s": 1.125,
                    "completion": 1.0,
                    "task_score": 0.5,
                    "passed": False,
                },
                {"trace": "T001_def456.jsonl", "input_tokens": 20, "passed": True},
            ],
        },
    ]
    reports = (
        {
            "T001_abc123.jsonl": {
                "failure_classification": {
                    "category": "tool_error",
                    "key_reason_zh": "一,二，三",
                }
            }
        }
        if with_reports
        else {}
    )
    builder = getattr(entrypoint, "build_summary_table", None) or entrypoint.build_table
    rows = builder(data, reports)
    expected = [
        [
            "T001",
            "邮件,整理",
            "easy",
            "#1",
            "abc123",
            "10",
            "2",
            "1.12",
            "N/A",
            "N/A",
            "N/A",
            "1",
            "N/A",
            "N/A",
            "N/A",
            "0.50",
            "N",
            "0.75",
            "0.50",
            "0",
            "Y",
        ],
        [
            "",
            "",
            "",
            "#2",
            "def456",
            "20",
            "N/A",
            "N/A",
            "N/A",
            "N/A",
            "N/A",
            "N/A",
            "N/A",
            "N/A",
            "N/A",
            "N/A",
            "Y",
            "",
            "",
            "",
            "",
        ],
    ]
    if with_reports:
        expected[0].append("tool_error | 一,二，三")
        expected[1].append("N/A")
    assert rows[1:] == expected
    assert len(rows[0]) == 22 if with_reports else len(rows[0]) == 21
    assert rows[0][:5] == ["Task ID", "Task Name", "Difficulty", "Trial", "Trial ID"]
    assert entrypoint.render_csv(rows).startswith(
        "Task ID,Task Name,Difficulty,Trial,Trial ID,"
    )


@pytest.mark.parametrize(
    ("numbers", "labels"),
    [
        ((2, 3), ("#2", "#3")),  # Trial 1 is pending a retry.
        ((3, 1), ("#3", "#1")),
        ((0, 1), ("#1", "#2")),
        ((True, 3), ("#1", "#2")),
        ((2, 2), ("#1", "#2")),
        ((None, 3), ("#1", "#2")),
    ],
)
def test_trial_labels_preserve_scores_and_first_row_summary(
    entrypoint: ModuleType, numbers: tuple[int | None, int], labels: tuple[str, str]
) -> None:
    task = {
        "task_id": "T002",
        "avg_score": 0.60,
        "trials": [
            {"trial": numbers[0], "task_score": 0.92},
            {"trial": numbers[1], "task_score": 0.28},
        ],
    }
    builder = getattr(entrypoint, "build_summary_table", None) or entrypoint.build_table
    header, *rows = builder([task])
    columns = [
        header.index(name) for name in ("Task ID", "Trial", "Task Score", "Avg Score")
    ]
    assert [[row[i] for i in columns] for row in rows] == [
        ["T002", labels[0], "0.92", "0.60"],
        ["", labels[1], "0.28", ""],
    ]
    if hasattr(entrypoint, "build_structured_data"):
        result = entrypoint.build_structured_data([task], {}, "partial")
        trials = result["tasks"][0]["trials"]
        assert [(trial["trial"], trial["task_score"]) for trial in trials] == [
            (int(labels[0][1:]), 0.92),
            (int(labels[1][1:]), 0.28),
        ]
        assert [trial["trial_id"] for trial in trials] == ["", ""]


def test_table_rendering_matches_existing_bytes(entrypoint: ModuleType) -> None:
    rows = [["task", "score"], ["T001", "0.25"], ["T002", "N/A"]]
    expected = (
        "+------+-------+\n| task | score |\n+------+-------+\n"
        "| T001 | 0.25  |\n+------+-------+\n| T002 | N/A   |\n+------+-------+"
    )
    assert entrypoint.render_table(rows) == expected


def test_table_pads_by_display_columns(entrypoint: ModuleType) -> None:
    rows = [["Task", "State"], ["查天气", "完成！"], ["Cafe\u0301", "OK"]]
    border = "+--------+--------+"
    assert entrypoint.render_table(rows).split("\n") == [
        border,
        "| Task   | State  |",
        border,
        "| 查天气 | 完成！ |",
        border,
        "| Cafe\u0301   | OK     |",
        border,
    ]
    assert (
        entrypoint.render_csv(rows)
        == "Task,State\r\n查天气,完成！\r\nCafe\u0301,OK\r\n"
    )


def test_table_uses_cell_relative_tab_stops(entrypoint: ModuleType) -> None:
    rows = [
        ["Task", "Reason"],
        ["查\tA\nCafe\u0301\tB", "a\t\tC"],
        ["12345678\tD", "OK"],
    ]
    expanded = [
        ["Task", "Reason"],
        ["查      A\nCafe\u0301    B", "a" + " " * 15 + "C"],
        ["12345678        D", "OK"],
    ]
    assert entrypoint.render_table(rows) == entrypoint.render_table(expanded)
    assert entrypoint.render_csv(rows) == (
        'Task,Reason\r\n"查\tA\nCafe\u0301\tB",a\t\tC\r\n12345678\tD,OK\r\n'
    )


def test_table_keeps_continuations_in_their_columns(entrypoint: ModuleType) -> None:
    rows = [
        ["Task", "Trial", "Reason"],
        ["查天气\r\nCafe\u0301", "#1", "retry\n\n超时\r"],
        ["", "#2", "OK"],
    ]
    border = "+--------+-------+--------+"
    assert entrypoint.render_table(rows).split("\n") == [
        border,
        "| Task   | Trial | Reason |",
        border,
        "| 查天气 | #1    | retry  |",
        "| Cafe\u0301   |       |        |",
        "|        |       | 超时   |",
        "|        |       |        |",
        border,
        "|        | #2    | OK     |",
        border,
    ]


def test_csv_rendering_preserves_quoting_and_newlines(entrypoint: ModuleType) -> None:
    rows = [["Task", "Reason"], ["T001", 'comma, quote" and\n新行']]
    assert (
        entrypoint.render_csv(rows)
        == 'Task,Reason\r\nT001,"comma, quote"" and\n新行"\r\n'
    )


@pytest.mark.parametrize(
    "report, expected",
    [
        ({}, "N/A"),
        ({"status": "succ"}, "-"),
        (
            {
                "failure_reason": [
                    {"reasoning": "one"},
                    {"message": "two"},
                    {"message": "three"},
                ]
            },
            "one; two",
        ),
        ({"failure_reason": ["unstructured"]}, "unknown"),
    ],
)
def test_failure_fallbacks_remain_stable(
    entrypoint: ModuleType, report: dict, expected: str
) -> None:
    assert entrypoint.extract_failure_info(report) == expected


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("avg_passed", "false"), ("avg_passed", 1), ("passed", "false"), ("passed", 0),
        ("error", {}), ("error", True), ("trial.error", []), ("trial.error", 1),
    ],
)
def test_invalid_batch_pass_flags_preserve_previous_summary(
    entrypoint: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    invalid: object,
) -> None:
    trace = tmp_path / "batch"
    trace.mkdir()
    trial = {"passed": False, "task_score": 0}
    task = {"task_id": "second", "avg_passed": False, "trials": [trial]}
    if field in ("avg_passed", "error"):
        task[field] = invalid
    elif field == "trial.error":
        field = "error"
        trial[field] = invalid
    else:
        trial[field] = invalid
    batch = [
        {"task_id": "first", "avg_passed": True, "trials": [{"passed": True}]},
        task,
    ]
    _expect_rejected_archive(entrypoint, trace, tmp_path, monkeypatch, batch, field)


@pytest.mark.parametrize(
    ("batch", "field"),
    [
        ({}, "array"),
        ("", "array"),
        (None, "array"),
        ([None], "task"),
        ([{"task_id": "T001", "trials": {}}], "trials"),
        ([{"task_id": "T001", "trials": [False]}], "trials"),
    ],
)
def test_invalid_batch_containers_preserve_previous_summary(
    entrypoint: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    batch: object,
    field: str,
) -> None:
    trace = tmp_path / "batch"
    trace.mkdir()
    _expect_rejected_archive(entrypoint, trace, tmp_path, monkeypatch, batch, field)


def _expect_rejected_archive(
    entrypoint: ModuleType,
    trace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    batch: object,
    field: str,
) -> None:
    source = trace / "batch_results.json"
    source.write_text(json.dumps(batch), encoding="utf-8")
    output = tmp_path / "results"
    previous = output / trace.name / "summary.csv"
    previous.parent.mkdir(parents=True)
    previous.write_bytes(b"previous summary")
    if hasattr(entrypoint, "build_summary_table"):
        argv = ["analyze.py", "--trace-dir", str(trace), "--output-dir", str(output)]
    else:
        argv = [
            "summarize_results.py",
            "--input",
            str(source),
            "--format",
            "csv",
            "--output",
            str(previous),
        ]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit, match=field):
        entrypoint.main()
    assert previous.read_bytes() == b"previous summary"
    assert list(previous.parent.iterdir()) == [previous]
    assert json.loads(source.read_text(encoding="utf-8")) == batch


def test_archive_keeps_unknown_and_boolean_pass_flags(
    entrypoint: ModuleType,
) -> None:
    data = [
        {"task_id": "T001", "trials": [{}]},
        {"task_id": "T002", "avg_passed": None, "trials": [{"passed": None}]},
        {"task_id": "T003", "avg_passed": False, "trials": [{"passed": False}]},
        {"task_id": "T004", "avg_passed": True, "trials": [{"passed": True}]},
    ]
    entrypoint.validate_pass_flags(data)
    assert entrypoint.count_passed_tasks(data) == 1


def test_offline_report_cli_uses_shared_formats(
    entrypoint: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace_dir = tmp_path / "traces" / "batch"
    trace_dir.mkdir(parents=True)
    task = {
        "task_id": "T001",
        "task_name": "邮件整理",
        "difficulty": "easy",
        "avg_score": 0.75,
        "avg_passed": True,
        "trials": [{"trace": "T001_abc123.jsonl", "task_score": 0.75, "passed": True}],
    }
    input_file = trace_dir / "batch_results.json"
    input_file.write_text(json.dumps([task]), encoding="utf-8")
    output = tmp_path / "results"
    if hasattr(entrypoint, "build_summary_table"):
        monkeypatch.setattr(
            entrypoint,
            "load_config",
            lambda *args: {
                "trace_dir": str(trace_dir),
                "tasks_dir": str(tmp_path),
                "judge_api_key": "offline",
                "judge_model_id": "offline-model",
                "judge_base_url": "",
            },
        )
        monkeypatch.setattr(entrypoint, "generate_reports", lambda **kwargs: None)
        monkeypatch.setattr(
            sys,
            "argv",
            ["analyze.py", "--trace-dir", str(trace_dir), "--output-dir", str(output)],
        )
        entrypoint.main()
        csv_path = output / "batch" / "summary.csv"
        assert (output / "batch" / "summary.txt").is_file()
        assert (output / "batch" / "report.json").is_file()
    else:
        csv_path = tmp_path / "summary.csv"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "summarize_results.py",
                "--input",
                str(input_file),
                "--format",
                "csv",
                "--output",
                str(csv_path),
            ],
        )
        entrypoint.main()
    assert "邮件整理" in csv_path.read_text(encoding="utf-8")
    assert "abc123" in csv_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("bad_kind", ["invalid_utf8", "directory"])
def test_load_reports_isolates_unreadable_json(
    entrypoint: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_kind: str,
) -> None:
    bad = tmp_path / "broken.json"
    if bad_kind == "directory":
        bad.mkdir()
    else:
        bad.write_bytes(b'{"trace_file":"cut-\xe2\x82')
    valid = {"trace_file": "good.jsonl", "reason": "超时"}
    (tmp_path / "good.json").write_text(
        json.dumps(valid, ensure_ascii=False), encoding="utf-8"
    )

    assert entrypoint.load_reports(str(tmp_path)) == {"good.jsonl": valid}
    warning = capsys.readouterr().err
    assert "broken.json" in warning
    assert "good.json" not in warning


def _raise_recursion_when_loading(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """Inject RecursionError for target without relying on JSON depth limits."""
    original_load = json.load
    loaded: list[str] = []
    target_path = target.resolve()

    def load(stream, *args, **kwargs):
        name = getattr(stream, "name", None)
        if name is not None:
            loaded.append(Path(name).name)
            if Path(name).resolve() == target_path:
                raise RecursionError(
                    "maximum recursion depth exceeded while decoding a JSON object"
                )
        return original_load(stream, *args, **kwargs)

    monkeypatch.setattr(json, "load", load)
    return loaded


def _run_cli(entrypoint: ModuleType) -> None:
    try:
        entrypoint.main()
    except SystemExit as error:
        assert error.code in (None, 0), error.code


def test_load_reports_isolates_deeply_nested_json(
    entrypoint: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nested = tmp_path / "nested.json"
    nested.write_text(json.dumps({"trace_file": "nested.jsonl"}), encoding="utf-8")
    valid = {"trace_file": "good.jsonl", "status": "succ"}
    (tmp_path / "good.json").write_text(json.dumps(valid), encoding="utf-8")
    loaded = _raise_recursion_when_loading(nested, monkeypatch)

    assert entrypoint.load_reports(str(tmp_path)) == {"good.jsonl": valid}
    assert sorted(loaded) == ["good.json", "nested.json"]
    warning = capsys.readouterr().err
    assert "Skipping" in warning and "nested.json" in warning
    assert "maximum recursion depth exceeded" in warning
    assert "good.json" not in warning


def test_report_cli_keeps_readable_report_next_to_nested_json(
    entrypoint: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = {
        "task_id": "T001",
        "task_name": "Nested report",
        "difficulty": "easy",
        "avg_passed": False,
        "trials": [{"trace": "T001_abc.jsonl", "passed": False, "task_score": 0}],
    }
    report = {
        "trace_file": "T001_abc.jsonl",
        "status": "fail",
        "failure_classification": {
            "category": "tool_error",
            "key_reason_zh": "timeout",
        },
    }
    if hasattr(entrypoint, "build_summary_table"):
        trace_dir = tmp_path / "traces" / "batch"
        trace_dir.mkdir(parents=True)
        (trace_dir / "batch_results.json").write_text(
            json.dumps([task]), encoding="utf-8"
        )
        output = tmp_path / "results"
        reports = output / "batch" / "reports"
        reports.mkdir(parents=True)
        monkeypatch.setattr(
            entrypoint,
            "load_config",
            lambda *args: {
                "trace_dir": str(trace_dir),
                "tasks_dir": str(tmp_path),
                "judge_api_key": "offline",
                "judge_model_id": "offline-model",
                "judge_base_url": "",
            },
        )
        monkeypatch.setattr(entrypoint, "generate_reports", lambda **kwargs: None)
        argv = [
            "analyze.py",
            "--trace-dir",
            str(trace_dir),
            "--output-dir",
            str(output),
        ]
    else:
        batch = tmp_path / "batch_results.json"
        batch.write_text(json.dumps([task]), encoding="utf-8")
        reports = tmp_path / "reports"
        reports.mkdir()
        argv = [
            "summarize_results.py",
            "--input",
            str(batch),
            "--report-dir",
            str(reports),
        ]
    (reports / "good.json").write_text(json.dumps(report), encoding="utf-8")
    nested = reports / "nested.json"
    nested.write_text(json.dumps({"trace_file": "nested.jsonl"}), encoding="utf-8")
    loaded = _raise_recursion_when_loading(nested, monkeypatch)
    monkeypatch.setattr(sys, "argv", argv)

    _run_cli(entrypoint)

    assert "nested.json" in loaded and "good.json" in loaded
    captured = capsys.readouterr()
    assert "nested.json" in captured.err
    assert "good.json" not in captured.err
    assert "maximum recursion depth exceeded" in captured.err
    assert "tool_error | timeout" in captured.out


@pytest.mark.parametrize(
    "payload",
    [
        '{"trace_file":"ok.jsonl","trace_file":"other.jsonl"}',
        '{"trace_file":"bad.jsonl","failure_classification":'
        '{"category":"other","category":"tool_error"}}',
    ],
)
def test_ambiguous_trial_does_not_override_evidence(
    entrypoint: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], payload: str
) -> None:
    valid = {"trace_file": "ok.jsonl", "status": "succ"}
    (tmp_path / "ok.json").write_text(json.dumps(valid), encoding="utf-8")
    (tmp_path / "broken.json").write_text(payload, encoding="utf-8")

    assert entrypoint.load_reports(str(tmp_path)) == {"ok.jsonl": valid}
    warning = capsys.readouterr().err
    assert "broken.json" in warning and "duplicate field" in warning


def test_load_reports_skips_non_object_json(
    entrypoint: ModuleType, tmp_path: Path
) -> None:
    (tmp_path / "batch_results.json").write_text("[]\n", encoding="utf-8")
    (tmp_path / "T001_abc.json").write_text(
        json.dumps({"trace_file": "T001_abc.jsonl", "score": 1.0}),
        encoding="utf-8",
    )

    reports = entrypoint.load_reports(str(tmp_path))

    assert reports == {"T001_abc.jsonl": {"trace_file": "T001_abc.jsonl", "score": 1.0}}


@pytest.mark.parametrize("key", [None, "", "  ", ["bad"], {"name": "bad"}, 7, True])
def test_load_reports_warns_on_invalid_key(
    entrypoint: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    key: object,
) -> None:
    valid = {"trace_file": "good.jsonl", "score": 1.0}
    (tmp_path / "good.json").write_text(json.dumps(valid), encoding="utf-8")
    (tmp_path / "bad.json").write_text(
        json.dumps({"trace_file": key}), encoding="utf-8"
    )
    (tmp_path / "metadata.json").write_text("{}", encoding="utf-8")

    assert entrypoint.load_reports(str(tmp_path)) == {"good.jsonl": valid}
    warning = capsys.readouterr().err
    assert "bad.json" in warning and "trace_file" in warning
    assert "metadata.json" not in warning


@pytest.mark.parametrize("entrypoint", ["summarize_results"], indirect=True)
def test_load_reports_collects_only_valid_sources(
    entrypoint: ModuleType, tmp_path: Path
) -> None:
    valid = {"trace_file": " good.jsonl "}
    good = tmp_path / "good.json"
    good.write_text(json.dumps(valid), encoding="utf-8")
    (tmp_path / "metadata.json").write_text("{}", encoding="utf-8")
    for index, key in enumerate([None, 7, "", "  "]):
        path = tmp_path / f"bad-{index}.json"
        path.write_text(json.dumps({"trace_file": key}), encoding="utf-8")

    sources: list[Path] = []
    reports = entrypoint.load_reports(str(tmp_path), sources=sources)

    assert reports == {" good.jsonl ": valid}
    assert sources == [good]


@pytest.mark.parametrize("error", [None, "", "timeout"])
def test_batch_error_markers_keep_recorded_meaning(entrypoint, error):
    trial = {"error": error, "passed": True}
    task = {"task_id": "T001", "error": error, "avg_passed": True, "trials": [trial]}
    entrypoint.validate_pass_flags([task])
    assert entrypoint.count_passed_tasks([task]) == int(not error)
    assert entrypoint.count_passed_trials([trial]) == int(not error)


def test_trial_verdict_matches_pass_count_when_execution_failed(entrypoint: ModuleType) -> None:
    data = [
        {
            "task_id": "T001",
            "trials": [
                {"passed": True, "error": "runner timed out"},
                {"passed": False, "error": "worker failed"},
                {"passed": None, "error": "trace lost"},
                {"passed": True, "error": ""},
                {"passed": False},
                {"passed": None},
            ],
        }
    ]
    build = getattr(entrypoint, "build_summary_table", None) or entrypoint.build_table
    header, *rows = build(data)
    assert [row[header.index("Passed")] for row in rows] == ["N", "N", "N/A", "Y", "N", "N/A"]
    assert rows[0][header.index("Failure Reason")] == "runner timed out"
    assert entrypoint.count_passed_trials(data[0]["trials"]) == 1


@pytest.mark.parametrize("entrypoint", ["analyze"], indirect=True)
def test_structured_report_never_credits_an_errored_trial(entrypoint: ModuleType) -> None:
    report = entrypoint.build_structured_data(
        [{"task_id": "T001", "trials": [
            {"passed": True, "error": "runner timed out"},
            {"passed": True},
        ]}],
        {},
        "batch",
    )
    trials = report["tasks"][0]["trials"]
    assert trials[0]["error"] == "runner timed out"
    assert trials[0]["passed"] is False
    assert trials[1]["passed"] is True
    assert report["summary"]["passed_trials"] == 1


@pytest.mark.parametrize(
    ("batch", "field"),
    [
        ([{"avg_passed": True, "trials": [{"passed": True}]}], r"task\[0\]\.task_id"),
        ([{"task_id": None, "avg_passed": True, "trials": [{"passed": True}]}], r"task\[0\]\.task_id"),
        ([{"task_id": "", "avg_passed": True, "trials": [{"passed": True}]}], r"task\[0\]\.task_id"),
        ([{"task_id": "  ", "avg_passed": True, "trials": [{"passed": True}]}], r"task\[0\]\.task_id"),
        ([{"task_id": "\t\n", "avg_passed": True, "trials": [{"passed": True}]}], r"task\[0\]\.task_id"),
        ([{"task_id": 123, "avg_passed": True, "trials": [{"passed": True}]}], r"task\[0\]\.task_id"),
        ([{"task_id": True, "avg_passed": True, "trials": [{"passed": True}]}], r"task\[0\]\.task_id"),
        ([{"task_id": ["T001"], "avg_passed": True, "trials": [{"passed": True}]}], r"task\[0\]\.task_id"),
        (
            [
                {"task_id": "T001", "trials": []},
                {"task_id": "  ", "avg_passed": True, "trials": [{"passed": True}]},
            ],
            r"task\[1\]\.task_id",
        ),
    ],
)
def test_unidentified_tasks_rejected_and_preserve_previous_summary(
    entrypoint: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    batch: object,
    field: str,
) -> None:
    trace = tmp_path / "batch"
    trace.mkdir()
    _expect_rejected_archive(entrypoint, trace, tmp_path, monkeypatch, batch, field)


@pytest.mark.parametrize(
    "field", ["task_id", "task_name", "difficulty", "error", "trial.error", "trial.trace"]
)
def test_unencodable_archive_text(entrypoint, tmp_path, monkeypatch, field):
    trace = tmp_path / "batch"
    trace.mkdir()
    trial = {"passed": False}
    task = {"task_id": "good", "trials": [trial]}
    if field.startswith("trial."):
        name = field.split(".")[1]
        trial[name] = "bad\udc00"
        location = rf"task\[0\]\.trials\[0\]\.{name}"
    else:
        task[field] = "bad\ud800"
        location = rf"task\[0\]\.{field}"
    _expect_rejected_archive(entrypoint, trace, tmp_path, monkeypatch, [task], location)


def test_valid_task_ids_preserved_exact_without_trimming_or_case_folding(
    entrypoint: ModuleType,
) -> None:
    data = [
        {"task_id": "T001", "avg_passed": True, "trials": [{"passed": True}]},
        {"task_id": "t001", "avg_passed": False, "trials": [{"passed": False}]},
        {"task_id": " T001 ", "avg_passed": True, "trials": [{"passed": True}]},
    ]
    entrypoint.validate_pass_flags(data)
    build = getattr(entrypoint, "build_summary_table", None) or entrypoint.build_table
    rows = list(csv.DictReader(entrypoint.render_csv(build(data)).splitlines()))
    header_ids = [row["Task ID"] for row in rows if row["Task ID"]]
    assert header_ids == [" T001 ", "T001", "t001"]

    with pytest.raises(ValueError, match="duplicate task_id:  T001 "):
        entrypoint.validate_pass_flags(
            [
                {"task_id": " T001 ", "trials": []},
                {"task_id": " T001 ", "trials": []},
            ]
        )


@pytest.mark.parametrize("invalid", [False, 0, [], {"file": "T002_a.jsonl"}])
def test_bad_trace_rejected_before_export(entrypoint, tmp_path, monkeypatch, invalid):
    trace = tmp_path / "batch"
    trace.mkdir()
    batch = [{"task_id": "T001", "trials": [{"trace": None}, {"trace": invalid}]}]
    _expect_rejected_archive(
        entrypoint, trace, tmp_path, monkeypatch, batch, r"task\[0\]\.trials\[1\]\.trace"
    )


def test_shared_trace_uses_the_recorded_platform(entrypoint: ModuleType) -> None:
    trials = [{"trace": r"C:\run\a.jsonl"}, {"trace_file": "C:/run/a.jsonl"}]
    with pytest.raises(ValueError, match=r"shared trace.*T001\.trials\[0\].*T001\.trials\[1\]"):
        entrypoint.validate_pass_flags([{"task_id": "T001", "trials": trials}])

    # On POSIX a backslash can be part of the file name.
    trials = [{"trace": r"/run/a\b.jsonl"}, {"trace": "/run/a/b.jsonl"}]
    entrypoint.validate_pass_flags([{"task_id": "T001", "trials": trials}])


def test_null_trace_keeps_trial_like_missing_trace(entrypoint: ModuleType) -> None:
    batch = [
        {
            "task_id": "T001",
            "trials": [
                {"trace": None, "passed": False, "error": "worker timed out"},
                {"trace": "T001_abc123.jsonl", "passed": True},
            ],
        }
    ]
    missing = [
        {
            "task_id": "T001",
            "trials": [
                {"passed": False, "error": "worker timed out"},
                {"trace": "T001_abc123.jsonl", "passed": True},
            ],
        }
    ]
    entrypoint.validate_pass_flags(batch)
    build = getattr(entrypoint, "build_summary_table", None) or entrypoint.build_table
    rows = build(batch)
    assert rows == build(missing)
    assert entrypoint.extract_trial_hash(None) == ""

    header, *trial_rows = rows
    assert [row[header.index("Trial ID")] for row in trial_rows] == ["", "abc123"]
    assert trial_rows[0][header.index("Passed")] == "N"
    assert trial_rows[0][header.index("Failure Reason")] == "worker timed out"
    assert trial_rows[1][header.index("Passed")] == "Y"

    parsed = list(csv.DictReader(entrypoint.render_csv(rows).splitlines()))
    assert [row["Trial ID"] for row in parsed] == ["", "abc123"]
    assert parsed[0]["Failure Reason"] == "worker timed out"


@pytest.mark.parametrize("malformed", [False, 0, [], {}])
def test_trace_filename_rejects_malformed_non_none_values(entrypoint: ModuleType, malformed: Any) -> None:
    with pytest.raises(TypeError):
        entrypoint.extract_trial_hash(malformed)


@pytest.mark.parametrize("entrypoint", ["analyze"], indirect=True)
def test_structured_report_keeps_null_trace_trial(entrypoint: ModuleType) -> None:
    report = entrypoint.build_structured_data(
        [
            {
                "task_id": "T001",
                "trials": [
                    {"trace": None, "passed": False, "error": "worker timed out"},
                    {"trace": "T001_abc123.jsonl", "passed": True},
                ],
            }
        ],
        {},
        "batch",
    )
    trials = report["tasks"][0]["trials"]
    assert trials[0]["trial_id"] == ""
    assert trials[0]["error"] == "worker timed out"
    assert trials[0]["passed"] is False
    assert trials[1]["trial_id"] == "abc123"
    assert trials[1]["passed"] is True


def test_fmt_handles_nonfinite_floats(entrypoint: ModuleType) -> None:
    data = [
        {
            "task_id": "T001",
            "avg_score": float("nan"),
            "trials": [
                {
                    "task_score": float("nan"),
                    "wall_time_s": float("inf"),
                },
                {
                    "task_score": float("-inf"),
                    "wall_time_s": 1e7,
                },
            ],
        }
    ]
    build = getattr(entrypoint, "build_summary_table", None) or entrypoint.build_table
    rows = list(csv.DictReader(entrypoint.render_csv(build(data)).splitlines()))
    assert rows[0]["Avg Score"] == "nan"
    assert rows[0]["Task Score"] == "nan"
    assert rows[0]["Wall Time(s)"] == "inf"
    assert rows[1]["Task Score"] == "-inf"
    assert rows[1]["Wall Time(s)"] == "10000000.00"


@pytest.mark.parametrize("identified", [False, True])
def test_same_filename_across_tasks_needs_an_explicit_task_id(
    entrypoint: ModuleType, identified: bool
) -> None:
    batch = [
        {"task_id": task, "trials": [{"trace": f"{task}/trial_a.jsonl", "passed": False}]}
        for task in ("T001", "T002")
    ]
    report = {
        "status": "fail",
        "failure_classification": {"category": "tool_error", "key_reason_zh": "timeout"},
    }
    if identified:
        report["task_id"] = "T002"
    reports = {"trial_a.jsonl": report}
    build = getattr(entrypoint, "build_summary_table", None) or entrypoint.build_table
    rows = build(batch, reports)
    assert "timeout" not in rows[1][-1]
    assert ("timeout" in rows[2][-1]) is identified
    if hasattr(entrypoint, "build_structured_data"):
        result = entrypoint.build_structured_data(batch, reports, "archive")
        assert result["failure_distribution"] == ({"tool_error": 1} if identified else {})
