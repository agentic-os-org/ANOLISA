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

"""Characterize the evidence consumed by both standalone report entry points."""

import codecs
import importlib.util
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import report_evidence


@pytest.fixture(params=["analyze", "generate_trial_reports"])
def reporter(request, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        f"report_fixture_{request.param}", SCRIPTS / f"{request.param}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_task_projection_and_truncation(reporter, tmp_path):
    task_dir = tmp_path / "folder-id"
    task_dir.mkdir()
    metadata = {
        "task_id": "declared-id",
        "task_name": "Invoice review",
        "category": "finance",
        "difficulty": "hard",
        "prompt": {"text": "\u8bc1\u636e" * 180, "unused": "private"},
        "scoring_components": [{"name": "accuracy", "weight": 1}],
        "judge_rubric": "Use the invoice evidence",
        "reference_solution": "s" * 320,
        "primary_dimensions": ["accuracy"],
        "unused": "not projected",
    }
    (task_dir / "task.yaml").write_text(yaml.safe_dump(metadata), encoding="utf-8")
    expected = {
        key: value for key, value in metadata.items() if key not in ("prompt", "unused")
    }
    expected["prompt"] = metadata["prompt"]["text"][:300]
    expected["reference_solution"] = "s" * 300
    assert reporter.load_task_info("folder-id", str(tmp_path)) == expected


def test_missing_task_fallback(reporter, tmp_path):
    assert reporter.load_task_info("missing", str(tmp_path)) == {
        "task_id": "missing",
        "error": "task.yaml not found",
    }


def test_defaults_use_requested_task_id(reporter, tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "task.yaml").write_text("task_name: title\n", encoding="utf-8")
    assert reporter.load_task_info("task", str(tmp_path)) == {
        "task_id": "task",
        "task_name": "title",
        "category": "",
        "difficulty": "",
        "prompt": "",
        "scoring_components": [],
        "judge_rubric": "",
        "reference_solution": "",
        "primary_dimensions": [],
    }


def test_latest_grading_and_trace_end_are_independent(reporter, tmp_path):
    grading = {"type": "grading_result", "passed": True, "scores": {"accuracy": 1}}
    trace_end = {"type": "trace_end", "total_turns": 12, "wall_time_s": 4.2}
    events = [
        {"type": "grading_result", "passed": False},
        {"type": "trace_end", "total_turns": 1},
        grading,
        {"type": "conversation", "messages": []},
        trace_end,
    ]
    trace = tmp_path / "trace.jsonl"
    trace.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    assert reporter.load_grading_result(str(trace)) == (grading, trace_end)


@pytest.mark.parametrize(
    "events,expected",
    [
        ([], (None, None)),
        ([{"type": "trace_start"}], (None, None)),
        (
            [{"type": "grading_result", "passed": False}],
            ({"type": "grading_result", "passed": False}, None),
        ),
        (
            [{"type": "trace_end", "total_turns": 0}],
            (None, {"type": "trace_end", "total_turns": 0}),
        ),
    ],
)
def test_absent_events(reporter, tmp_path, events, expected):
    trace = tmp_path / "trace.jsonl"
    trace.write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )
    assert reporter.load_grading_result(str(trace)) == expected


@pytest.mark.parametrize("wall_time_s", [float("inf"), 10**400])
def test_invalid_trace_end_fields_become_null_in_reports(
    reporter, tmp_path, monkeypatch, wall_time_s
):
    tasks = tmp_path / "tasks"
    traces = tmp_path / "traces"
    reports = tmp_path / "reports"
    task_dir = tasks / "task"
    task_dir.mkdir(parents=True)
    traces.mkdir()
    (task_dir / "task.yaml").write_text("task_id: task\n", encoding="utf-8")
    events = [
        {
            "type": "grading_result",
            "task_id": "task",
            "passed": False,
            "task_score": 0.25,
        },
        {"type": "trace_end", "total_turns": True, "wall_time_s": wall_time_s},
    ]
    (traces / "task_ab12.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )

    def classify(task_info, grading, trace_end, *args):
        assert trace_end["total_turns"] is None
        assert trace_end["wall_time_s"] is None
        return {"category": "tool_error", "key_reason_zh": "invalid timing"}

    monkeypatch.setattr(reporter, "llm_classify_failure", classify)
    if reporter.__name__.endswith("generate_trial_reports"):
        _, report = reporter.process_one_trace(
            str(traces / "task_ab12.jsonl"),
            {
                "tasks_dir": str(tasks),
                "judge_api_key": "unused",
                "judge_base_url": "",
                "judge_model_id": "fixture",
            },
        )
    else:
        reporter.generate_reports(
            str(traces), str(tasks), str(reports), "unused", "", "fixture"
        )
        report = json.loads((reports / "task_ab12.json").read_text())
    assert report["total_turns"] is None
    assert report["wall_time_s"] is None


@pytest.mark.parametrize("wall_time_s", [float("inf"), 10**400])
@pytest.mark.parametrize("reporter", ["analyze"], indirect=True)
def test_analyze_repairs_invalid_trace_end_cache_without_regrading(
    reporter, tmp_path, monkeypatch, wall_time_s
):
    tasks = tmp_path / "tasks"
    traces = tmp_path / "traces"
    reports = tmp_path / "reports"
    task_dir = tasks / "task"
    task_dir.mkdir(parents=True)
    traces.mkdir()
    (task_dir / "task.yaml").write_text("task_id: task\n", encoding="utf-8")
    grading = {
        "type": "grading_result",
        "task_id": "task",
        "passed": False,
        "task_score": 0.25,
    }
    raw_trace_end = {
        "type": "trace_end",
        "total_turns": True,
        "wall_time_s": wall_time_s,
    }
    (traces / "task_ab12.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in (grading, raw_trace_end)),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        reporter,
        "llm_classify_failure",
        lambda *args: {"category": "tool_error", "key_reason_zh": "cached"},
    )
    reporter.generate_reports(str(traces), str(tasks), str(reports), "unused", "", "fixture")
    report_path = reports / "task_ab12.json"
    report = json.loads(report_path.read_text())
    task_info = reporter._report_metadata(reporter.load_task_info("task", str(tasks)))
    raw_key = hashlib.sha256(
        json.dumps(
            [task_info, grading, raw_trace_end, "", "fixture"], sort_keys=True
        ).encode()
    ).hexdigest()
    report["evidence_sha256"] = raw_key
    report["total_turns"] = True
    report["wall_time_s"] = wall_time_s
    report_path.write_text(json.dumps(report), encoding="utf-8")

    def unexpected_regrade(*args):
        pytest.fail("cached failure classification was regraded")

    monkeypatch.setattr(reporter, "llm_classify_failure", unexpected_regrade)
    reporter.generate_reports(str(traces), str(tasks), str(reports), "unused", "", "fixture")
    repaired = json.loads(report_path.read_text())
    assert repaired["total_turns"] is None
    assert repaired["wall_time_s"] is None
    assert repaired["evidence_sha256"] != raw_key


@pytest.mark.parametrize("content", ["not JSON\n", "\n"])
def test_invalid_trace_propagates_json_error(reporter, tmp_path, content):
    trace = tmp_path / "trace.jsonl"
    trace.write_text(content, encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        reporter.load_grading_result(str(trace))


def test_leading_utf8_bom_preserves_grading_result(reporter, tmp_path):
    grading = {"type": "grading_result", "task_id": "t1", "passed": True}
    trace_end = {"type": "trace_end", "total_turns": 2}
    body = "".join(json.dumps(event) + "\n" for event in (grading, trace_end))
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(codecs.BOM_UTF8 + body.encode("utf-8"))
    assert reporter.load_grading_result(str(trace)) == (grading, trace_end)


def test_interior_utf8_bom_propagates_json_error(reporter, tmp_path):
    first = json.dumps({"type": "trace_start"}) + "\n"
    second = json.dumps({"type": "grading_result", "passed": True}) + "\n"
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(
        first.encode("utf-8") + codecs.BOM_UTF8 + second.encode("utf-8")
    )
    with pytest.raises(json.JSONDecodeError):
        reporter.load_grading_result(str(trace))


@pytest.mark.parametrize("entry", ["analyze.py", "generate_trial_reports.py"])
@pytest.mark.parametrize("with_bom", [False, True])
def test_report_commands_accept_leading_utf8_bom(
    tmp_path: Path, entry: str, with_bom: bool
) -> None:
    traces = tmp_path / "traces"
    traces.mkdir()
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    config = tmp_path / "config.yaml"
    config.write_text("defaults: {}\n", encoding="utf-8")
    trial = {"trace": "T001_a.jsonl", "passed": True, "task_score": 1}
    (traces / "batch_results.json").write_text(
        json.dumps(
            [{"task_id": "T001", "avg_score": 1, "avg_passed": True, "trials": [trial]}]
        ),
        encoding="utf-8",
    )
    events = [
        {"type": "trace_start", "task_id": "T001", "trace_id": "a"},
        {"type": "trace_end", "trace_id": "a"},
        {
            "type": "grading_result",
            "task_id": "T001",
            "trace_id": "a",
            "passed": True,
            "task_score": 1,
        },
    ]
    raw = b"".join(json.dumps(event).encode() + b"\n" for event in events)
    (traces / "T001_a.jsonl").write_bytes(
        (codecs.BOM_UTF8 if with_bom else b"") + raw
    )
    output = tmp_path / "output"
    command = [
        sys.executable,
        str(SCRIPTS / entry),
        "--config",
        str(config),
        "--tasks-dir",
        str(tasks),
        "--trace-dir",
        str(traces),
        "--output-dir",
        str(output),
    ]
    if entry == "generate_trial_reports.py":
        command.append("--no-llm")
    else:
        command.extend(["--judge-model", "fixture", "--judge-api-key", "fixture"])

    run = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)

    assert run.returncode == 0, run.stderr
    reports = list(output.rglob("T001_a.json"))
    assert len(reports) == 1
    report = json.loads(reports[0].read_text(encoding="utf-8"))
    assert report["status"] == "succ"
    assert report["trace_file"] == "T001_a.jsonl"


def test_missing_trace_propagates_file_error(reporter, tmp_path):
    with pytest.raises(FileNotFoundError):
        reporter.load_grading_result(str(tmp_path / "absent.jsonl"))


def test_invalid_yaml_propagates_parse_error(reporter, tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "task.yaml").write_text("task_name: [\n", encoding="utf-8")
    with pytest.raises(yaml.YAMLError):
        reporter.load_task_info("task", str(tmp_path))


def test_task_index_skips_undecodable_unselected_manifest(reporter, tmp_path):
    selected_dir = tmp_path / "renamed"
    selected_dir.mkdir()
    (selected_dir / "task.yaml").write_text(
        "task_id: keep\ntask_name: Valid\n", encoding="utf-8"
    )
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    (other_dir / "task.yaml").write_bytes(b"task_name: \xff\n")

    indexed = reporter.index_report_tasks(str(tmp_path), {"keep"})

    assert indexed["keep"]["task_id"] == "keep"
    assert indexed["keep"]["task_name"] == "Valid"


def test_task_index_propagates_undecodable_selected_manifest(reporter, tmp_path):
    selected_dir = tmp_path / "keep"
    selected_dir.mkdir()
    (selected_dir / "task.yaml").write_bytes(b"task_name: \xff\n")

    with pytest.raises(UnicodeDecodeError):
        reporter.index_report_tasks(str(tmp_path), {"keep"})


def test_caller_specific_classification_policy_is_retained(reporter):
    grading = {"task_score": 0.1, "judge_calls": []}
    scores = {"accuracy": 0.1, "presentation": 0.2, "efficiency_tokens": 0}
    if reporter.__name__.endswith("generate_trial_reports"):
        reasons = reporter.infer_failure_reason(grading, scores, ["accuracy"])
        assert {"low_dimension_scores": {"accuracy": 0.1}} in reasons
        assert any(
            reason.get("ignored_dimensions") == {"presentation": 0.2}
            for reason in reasons
        )
    else:
        assert {
            "low_dimension_scores": {"accuracy": 0.1, "presentation": 0.2}
        } in reporter.infer_failure_reason(grading, scores)


@pytest.mark.parametrize("entry", ["analyze.py", "generate_trial_reports.py"])
def test_standalone_help_imports(entry):
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / entry), "--help"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "--trace-dir" in result.stdout


@pytest.mark.parametrize(
    ("entry", "selected"),
    [
        ("analyze.py", None),
        ("generate_trial_reports.py", None),
        ("generate_trial_reports.py", "invoice.jsonl"),
    ],
)
def test_report_commands_preserve_jsonl_inside_task_ids(
    tmp_path: Path, entry: str, selected: str | None
) -> None:
    traces = tmp_path / "traces"
    traces.mkdir()
    tasks = tmp_path / "tasks"
    output = tmp_path / "output"
    reports = output
    trial_id = "abcd1234"
    results = {"invoice.json": 1.0, "invoice.jsonl": 0.8}
    for task_id, score in results.items():
        task = tasks / task_id
        task.mkdir(parents=True)
        (task / "task.yaml").write_text(
            f"task_id: {task_id}\ntask_name: Import {task_id}\n", encoding="utf-8"
        )
        (traces / f"{task_id}_{trial_id}.jsonl").write_text(
            json.dumps(
                {
                    "type": "grading_result",
                    "task_id": task_id,
                    "task_score": score,
                    "passed": True,
                }
            )
            + "\n",
            encoding="utf-8",
        )

    command = [
        sys.executable,
        str(SCRIPTS / entry),
        "--trace-dir",
        str(traces),
        "--tasks-dir",
        str(tasks),
        "--output-dir",
        str(output),
        "--judge-api-key",
        "fixture-key",
        "--judge-model",
        "fixture-model",
    ]
    if entry == "analyze.py":
        (traces / "batch_results.json").write_text("[]", encoding="utf-8")
        reports = output / traces.name / "reports"
    if selected is not None:
        command.extend(["--task-id", selected])

    run = subprocess.run(
        command, capture_output=True, text=True, timeout=20, check=False
    )
    assert run.returncode == 0, run.stderr
    expected_ids = {selected} if selected is not None else set(results)
    assert {path.name for path in reports.glob("*.json")} == {
        f"{task_id}_{trial_id}.json" for task_id in expected_ids
    }
    for task_id in expected_ids:
        report = json.loads(
            (reports / f"{task_id}_{trial_id}.json").read_text(encoding="utf-8")
        )
        assert report["trace_file"] == f"{task_id}_{trial_id}.jsonl"
        assert report["task_id"] == task_id
        assert report["task_name"] == f"Import {task_id}"
        assert report["trial_id"] == trial_id
        assert report["task_score"] == results[task_id]


@pytest.mark.parametrize("swap", [False, True])
def test_generated_report_uses_declared_task_rubric(
    reporter, tmp_path, monkeypatch, swap
):
    tasks = tmp_path / "tasks"
    traces = tmp_path / "traces"
    reports = tmp_path / "reports"
    traces.mkdir()
    for folder, identity, title in (
        ("renamed", "calendar", "Check appointments"),
        ("calendar" if swap else "other", "notes", "Search notes"),
    ):
        directory = tasks / folder
        directory.mkdir(parents=True)
        (directory / "task.yaml").write_text(
            yaml.safe_dump(
                {
                    "task_id": identity,
                    "task_name": title,
                    "judge_rubric": title,
                }
            )
        )
    trace = traces / "calendar_ab12.jsonl"
    trace.write_text(
        json.dumps(
            {
                "type": "grading_result",
                "task_id": "calendar",
                "task_score": 0.25,
                "passed": False,
            }
        )
    )
    captured = []

    def classify(task_info, *args):
        captured.append(task_info.get("judge_rubric", ""))
        return {"category": "incomplete_response", "key_reason_zh": "incomplete"}

    monkeypatch.setattr(reporter, "llm_classify_failure", classify)
    if reporter.__name__.endswith("generate_trial_reports"):
        _, report = reporter.process_one_trace(
            str(trace),
            {
                "tasks_dir": str(tasks),
                "judge_api_key": "unused",
                "judge_base_url": "",
                "judge_model_id": "fixture",
            },
        )
    else:
        reporter.generate_reports(
            str(traces), str(tasks), str(reports), "unused", "", "fixture"
        )
        report = json.loads((reports / "calendar_ab12.json").read_text())
    assert report["task_name"] == "Check appointments"
    assert report["task_judge_rubric"] == "Check appointments"
    assert captured == ["Check appointments"]


@pytest.mark.parametrize("reporter", ["generate_trial_reports"], indirect=True)
def test_trial_report_directory_is_literal(
    reporter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    traces = tmp_path / "trial[ab]"
    reports = tmp_path / "reports"
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    for directory, task in [(traces, "expected"), (tmp_path / "triala", "unrelated")]:
        directory.mkdir()
        grading = {"type": "grading_result", "task_id": task, "passed": False}
        (directory / f"{task}_0000.jsonl").write_text(json.dumps(grading))

    (traces / ".hidden_0000.jsonl").write_text("{}")
    inputs = []
    judged = []
    load = reporter.load_grading_result

    def record_input(path: str) -> tuple:
        inputs.append(Path(path))
        return load(path)

    def classify(task_info: dict, *args: object) -> dict:
        judged.append(task_info["task_id"])
        return {"category": "tool_error"}

    monkeypatch.setattr(reporter, "load_grading_result", record_input)
    monkeypatch.setattr(reporter, "llm_classify_failure", classify)
    monkeypatch.setattr(sys, "argv", [
        "generate_trial_reports.py", "--trace-dir", str(traces),
        "--tasks-dir", str(tasks), "--output-dir", str(reports),
        "--judge-model", "fixture", "--judge-api-key", "unused",
    ])
    reporter.main()

    assert inputs == [traces / "expected_0000.jsonl"]
    assert judged == ["expected"]
    assert list(reports.iterdir()) == [reports / "expected_0000.json"]
    assert json.loads((reports / "expected_0000.json").read_text())["task_id"] == "expected"


@pytest.mark.parametrize(
    ("invalid_fields", "expected_field"),
    [
        ({"task_id": "notes", "passed": True}, "task_id"),
        ({"task_id": "notes", "passed": False}, "task_id"),
        ({"passed": "false"}, "passed"),
        ({"passed": 1}, "passed"),
        ({"passed": 0}, "passed"),
        ({"passed": None}, "passed"),
        ({}, "passed"),
    ],
)
def test_invalid_grade_is_isolated(
    reporter: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_fields: dict[str, object],
    expected_field: str,
) -> None:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    reports = tmp_path / "reports"
    traces = tmp_path / "traces"
    traces.mkdir()
    for name, fields in (
        ("calendar", invalid_fields),
        ("notes", {"task_id": "notes", "passed": True}),
        ("legacy", {"passed": True}),
    ):
        grade = {
            "type": "grading_result",
            "task_score": 1,
            "scores": {"accuracy": 1},
            **fields,
        }
        (traces / f"{name}_ab12.jsonl").write_text(json.dumps(grade))

    def unexpected_call(*args: object) -> None:
        pytest.fail("An invalid grade must not reach the classifier")

    monkeypatch.setattr(reporter, "llm_classify_failure", unexpected_call)
    if hasattr(reporter, "process_one_trace"):
        settings = {
            "tasks_dir": str(tasks),
            "judge_api_key": "unused",
            "judge_base_url": "",
            "judge_model_id": "fixture",
        }
        results = {
            path.stem: reporter.process_one_trace(str(path), settings)[1]
            for path in traces.glob("*.jsonl")
        }
    else:
        args = (str(traces), str(tasks), str(reports), "unused", "", "fixture")
        reporter.generate_reports(*args)
        # Simulate an older reader caching a success for the same evidence.
        cached = reports / "calendar_ab12.json"
        cached.write_text(
            json.dumps({**json.loads(cached.read_text()), "status": "succ"})
        )
        reporter.generate_reports(*args)
        results = {p.stem: json.loads(p.read_text()) for p in reports.glob("*.json")}

    assert results["notes_ab12"]["status"] == results["legacy_ab12"]["status"] == "succ"
    bad = results["calendar_ab12"]
    assert bad["status"] == "error"
    assert bad["scores"] == {} and bad["task_score"] == 0
    assert expected_field in bad["failure_reason"][0]["message"]


@pytest.mark.parametrize(
    ("entry", "encoding"),
    [
        ("analyze.py", "ascii"),
        ("generate_trial_reports.py", "ascii"),
        ("generate_trial_reports.py", "utf-16-le"),
    ],
)
def test_utf8_configured_report_directories(
    tmp_path: Path, entry: str, encoding: str
) -> None:
    config = tmp_path / "配置" / "config.yaml"
    traces = config.parent / "轨迹"
    task = config.parent / "任务" / "T001"
    traces.mkdir(parents=True)
    task.mkdir(parents=True)
    config.write_text(
        "defaults:\n  trace_dir: 轨迹\n  tasks_dir: 任务\n", encoding="utf-8"
    )
    (task / "task.yaml").write_text("task_name: 邮件\n", encoding="utf-8")
    (traces / "batch_results.json").write_text("[]", encoding="utf-8")
    (traces / "T001_abc.jsonl").write_text(
        '{"type":"grading_result","task_id":"T001","passed":true,"task_score":1}\n',
        encoding="utf-8",
    )
    output = tmp_path / "报告"
    args = [sys.executable, str(SCRIPTS / entry), "--config", str(config)]
    args.extend(["--output-dir", str(output)])
    if entry == "analyze.py":
        # This passing trace never needs classification.
        args.extend(["--judge-api-key", "unused", "--judge-model", "unused"])
        output = output / traces.name / "reports"
    else:
        args.append("--no-llm")

    result = subprocess.run(
        args,
        cwd=tmp_path,
        env={
            **os.environ,
            "LC_ALL": "C",
            "PYTHONCOERCECLOCALE": "0",
            "PYTHONUTF8": "0",
            "PYTHONIOENCODING": encoding,
        },
        capture_output=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    expected = "utf-8" if encoding == "ascii" else encoding
    assert str(output) in result.stdout.decode(expected)
    report = json.loads((output / "T001_abc.json").read_text(encoding="utf-8"))
    assert report["task_name"] == "邮件"
    assert (report["status"], report["task_score"]) == ("succ", 1)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX C locale")
@pytest.mark.parametrize("entry", ["analyze.py", "generate_trial_reports.py"])
@pytest.mark.parametrize("conversation", ["hello", "你好 😀"], ids=["ascii", "utf8"])
def test_cli_reads_utf8_trace_under_ascii_locale(tmp_path, entry, conversation):
    traces = tmp_path / "traces"
    traces.mkdir()
    output = tmp_path / ("reports" if conversation == "hello" else "报告")
    name = "T001_example_abc123"
    events = [
        {"type": "conversation", "messages": [{"role": "assistant", "content": conversation}]},
        {
            "type": "grading_result",
            "task_id": "T001_example",
            "passed": True,
            "task_score": 1,
        },
        {"type": "trace_end", "total_turns": 1},
    ]
    (traces / f"{name}.jsonl").write_text(
        "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events),
        encoding="utf-8",
    )
    (traces / "batch_results.json").write_text("[]", encoding="utf-8")
    args = [
        sys.executable,
        str(SCRIPTS / entry),
        "--trace-dir", str(traces),
        "--tasks-dir", str(tmp_path / "tasks"),
        "--output-dir", str(output),
    ]
    report_dir = output
    if entry == "analyze.py":
        # A passing trace does not classify failures or call a judge.
        args.extend([
            "--judge-api-key", "unused",
            "--judge-model", "unused",
            "--judge-base-url", "http://127.0.0.1:1",
        ])
        report_dir = output / traces.name / "reports"
    else:
        args.append("--no-llm")
    result = subprocess.run(
        args,
        cwd=tmp_path,
        env={
            **os.environ,
            "LC_ALL": "C",
            "PYTHONCOERCECLOCALE": "0",
            "PYTHONUTF8": "0",
            "PYTHONIOENCODING": "utf-8",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert str(report_dir) in result.stdout
    report = json.loads((report_dir / f"{name}.json").read_text(encoding="utf-8"))
    assert (report["status"], report["task_score"]) == ("succ", 1)


@pytest.mark.parametrize("passed", [True, False])
@pytest.mark.parametrize(
    ("field", "matching", "foreign"),
    [
        ("trace_id", "B", "A"),
        ("trace_id", 1, True),
        ("trace_id", False, 0),
        ("trace_id", 1, 1.0),
        ("task_id", "calendar", "notes"),
    ],
)
def test_conflicting_trial_ids_do_not_reuse_scores_or_call_judge(
    reporter: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    passed: bool,
    field: str,
    matching: object,
    foreign: object,
) -> None:
    traces = tmp_path / "traces"
    traces.mkdir()
    reports = tmp_path / "reports"
    trace = traces / "calendar_ab12.jsonl"
    grade = {
        "type": "grading_result", "task_id": "calendar",
        "trace_id": matching if field == "trace_id" else "B",
        "passed": passed, "task_score": 0.75, "scores": {"accuracy": 1},
    }

    def write_trial(header_id: object) -> None:
        events = [
            {"type": "trace_start", field: header_id},
            {"type": "trace_end", "total_turns": 2},
            grade,
        ]
        trace.write_text("".join(json.dumps(event) + "\n" for event in events))

    def report() -> dict:
        if hasattr(reporter, "process_one_trace"):
            settings = {
                "tasks_dir": str(tmp_path), "judge_api_key": "unused",
                "judge_base_url": "", "judge_model_id": "fixture",
            }
            return reporter.process_one_trace(str(trace), settings)[1]
        reporter.generate_reports(str(traces), str(tmp_path), str(reports), "", "", "")
        return json.loads((reports / "calendar_ab12.json").read_text())

    def unexpected_call(*args: object) -> None:
        pytest.fail("Conflicting trial evidence must not reach the classifier")

    monkeypatch.setattr(reporter, "llm_classify_failure", unexpected_call)
    if passed:
        # Prime the analysis cache. Only the header changes, not the grade or end.
        write_trial(matching)
        assert report()["status"] == "succ"

    write_trial(foreign)
    original = trace.read_bytes()
    result = report()
    assert result["status"] == "error"
    assert result["task_score"] == 0 and result["scores"] == {}
    assert field in result["failure_reason"][0]["message"]
    assert trace.read_bytes() == original

    if passed:
        write_trial(matching)
        assert report()["task_score"] == 0.75


def test_legacy_grade_cannot_pass_under_another_task_name(
    reporter: ModuleType, tmp_path: Path
) -> None:
    trace = tmp_path / "calendar_week_ab12.jsonl"
    trace.write_text(
        '{"type":"trace_start","task_id":"calendar"}\n'
        '{"type":"grading_result","passed":true}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="task_id at line 1"):
        reporter.load_grading_result(str(trace))


def test_matching_regrade_cannot_hide_a_foreign_trace_end(reporter, tmp_path):
    trace = tmp_path / "trial.jsonl"
    events = [
        {"type": "message", "trace_id": "A"},
        {"type": "trace_end", "trace_id": "B"},
        {"type": "grading_result", "trace_id": "A", "passed": True},
    ]
    trace.write_text("".join(json.dumps(event) + "\n" for event in events))
    with pytest.raises(ValueError, match="trace_id at line 2"):
        reporter.load_grading_result(str(trace))


@pytest.mark.parametrize(
    "raw",
    [
        '{"type":"grading_result","passed":false,"passed":true,"task_score":0}',
        '{"type":"grading_result","passed":true,"passed":false,"task_score":1}',
    ],
)
def test_duplicate_fields_in_one_trace_event_are_rejected(reporter, tmp_path, raw):
    trace = tmp_path / "trial.jsonl"
    trace.write_text(raw + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"duplicate field 'passed'.*line 1"):
        reporter.load_grading_result(str(trace))


@pytest.mark.parametrize(
    "raw",
    [
        '{"type":"grading_result","task_id":"calendar","passed":false,"passed":true,"task_score":0}',
        '{"type":"grading_result","task_id":"calendar","passed":true,"passed":false,"task_score":1}',
    ],
)
def test_contradictory_verdict_in_one_event_is_a_trial_error(
    reporter, tmp_path, monkeypatch, raw
):
    traces = tmp_path / "traces"
    traces.mkdir()
    reports = tmp_path / "reports"
    trace = traces / "calendar_ab12.jsonl"

    def report():
        if hasattr(reporter, "process_one_trace"):
            settings = {
                "tasks_dir": str(tmp_path), "judge_api_key": "unused",
                "judge_base_url": "", "judge_model_id": "fixture",
            }
            return reporter.process_one_trace(str(trace), settings)[1]
        reporter.generate_reports(str(traces), str(tmp_path), str(reports), "", "", "")
        return json.loads((reports / "calendar_ab12.json").read_text())

    def unexpected_call(*args):
        pytest.fail("An ambiguous grading event must not reach the classifier")

    monkeypatch.setattr(reporter, "llm_classify_failure", unexpected_call)
    valid = {"type": "grading_result", "task_id": "calendar",
             "passed": True, "task_score": 0.75}
    trace.write_text(json.dumps(valid) + "\n", encoding="utf-8")
    assert report()["status"] == "succ"
    trace.write_text(raw + "\n", encoding="utf-8")

    result = report()

    assert result["status"] == "error"
    assert result["task_score"] == 0 and result["scores"] == {}
    assert "duplicate field 'passed'" in result["failure_reason"][0]["message"]


def test_separate_grading_events_still_use_the_last_verdict(reporter, tmp_path):
    trace = tmp_path / "trial.jsonl"
    trace.write_text(
        "\n".join([
            json.dumps({"type": "grading_result", "passed": False}),
            json.dumps({"type": "grading_result", "passed": True}),
        ]) + "\n",
        encoding="utf-8",
    )
    grading, _ = reporter.load_grading_result(str(trace))
    assert grading["passed"] is True


@pytest.mark.parametrize("bad", [None, "accuracy", {"accuracy": 1}, 42])
def test_non_list_task_metadata_becomes_empty_lists_in_reports(
    reporter, tmp_path, monkeypatch, bad
):
    tasks = tmp_path / "tasks"
    traces = tmp_path / "traces"
    reports = tmp_path / "reports"
    traces.mkdir()
    (tasks / "calendar").mkdir(parents=True)
    (tasks / "calendar" / "task.yaml").write_text(
        yaml.safe_dump(
            {
                "task_id": "calendar",
                "task_name": "Check appointments",
                "scoring_components": bad,
                "primary_dimensions": bad,
                "judge_rubric": "check",
            }
        ),
        encoding="utf-8",
    )
    trace = traces / "calendar_ab12.jsonl"
    trace.write_text(
        json.dumps(
            {
                "type": "grading_result",
                "task_id": "calendar",
                "task_score": 0.25,
                "passed": False,
                "scores": {"accuracy": 0.25},
            }
        )
    )
    monkeypatch.setattr(
        reporter,
        "llm_classify_failure",
        lambda *args: {"category": "incomplete_response", "key_reason_zh": "incomplete"},
    )
    if reporter.__name__.endswith("generate_trial_reports"):
        _, report = reporter.process_one_trace(
            str(trace),
            {
                "tasks_dir": str(tasks),
                "judge_api_key": "unused",
                "judge_base_url": "",
                "judge_model_id": "fixture",
            },
        )
    else:
        reporter.generate_reports(str(traces), str(tasks), str(reports), "", "", "")
        report = json.loads((reports / "calendar_ab12.json").read_text(encoding="utf-8"))
    assert report["task_scoring_components"] == []
    assert report["task_primary_dimensions"] == []


def test_task_metadata_lists_drop_blank_and_non_string_dimensions(reporter, tmp_path):
    task_dir = tmp_path / "tasks" / "calendar"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text(
        yaml.safe_dump(
            {
                "task_id": "calendar",
                "scoring_components": [{"name": "accuracy", "weight": 1}],
                "primary_dimensions": [
                    "accuracy",
                    "",
                    "   ",
                    None,
                    7,
                    {"name": "bad"},
                    "communication",
                ],
            }
        ),
        encoding="utf-8",
    )
    info = reporter.load_task_info("calendar", str(tmp_path / "tasks"))
    assert info["scoring_components"] == [{"name": "accuracy", "weight": 1}]
    assert info["primary_dimensions"] == ["accuracy", "communication"]


@pytest.mark.parametrize("bad", [None, 42, True, ["x"], {"name": "x"}])
def test_non_string_text_metadata_is_projected_as_empty_text(tmp_path, bad):
    task_dir = tmp_path / "calendar"
    task_dir.mkdir()
    (task_dir / "task.yaml").write_text(
        yaml.safe_dump(
            {
                "task_id": "calendar",
                "task_name": bad,
                "category": bad,
                "difficulty": bad,
                "judge_rubric": bad,
            }
        ),
        encoding="utf-8",
    )
    info = report_evidence.load_task_info("calendar", str(tmp_path))
    assert info["task_name"] == ""
    assert info["category"] == ""
    assert info["difficulty"] == ""
    assert info["judge_rubric"] == ""


@pytest.fixture
def report_trial(reporter, tmp_path, monkeypatch):
    traces = tmp_path / "traces"
    traces.mkdir()
    reports = tmp_path / "reports"
    trace = traces / "calendar_ab12.jsonl"

    def report(*events: dict) -> dict:
        trace.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        original = trace.read_bytes()
        if hasattr(reporter, "process_one_trace"):
            settings = {
                "tasks_dir": str(tmp_path), "judge_api_key": "unused",
                "judge_base_url": "", "judge_model_id": "fixture",
            }
            result = reporter.process_one_trace(str(trace), settings)[1]
        else:
            reporter.generate_reports(str(traces), str(tmp_path), str(reports), "", "", "")
            result = json.loads((reports / "calendar_ab12.json").read_bytes())
        assert trace.read_bytes() == original
        return result

    def unexpected_call(*args, **kwargs):
        pytest.fail("Invalid trials must not reach the classifier")

    monkeypatch.setattr(reporter, "llm_classify_failure", unexpected_call)
    return report


@pytest.mark.parametrize("passed", [True, False])
@pytest.mark.parametrize(
    ("prefix", "reason"),
    [
        ([{"type": "trace_end", "failure_modes": ["TimeoutError: private detail"]}], "trace_end.failure_modes"),
        ([{"type": "trace_start", "trace_id": "A"}] * 2, "second trace_start"),
        ([{"type": "trace_start"}] * 2, "second trace_start"),
        ([{"type": "message"}, {"type": "trace_start"}], "before trace_start"),
        ([{"type": "grading_result"}, {"type": "trace_start"}], "before trace_start"),
        ([{"type": "trace_end"}, {"type": "trace_start"}], "before trace_start"),
        (
            [{"type": "trace_end"}, {"type": "message", "message": {"role": "user"}}],
            "message after trace_end",
        ),
        (
            [{"type": "trace_end"}, {"type": "grading_result"}, {"type": "tool_dispatch"}],
            "tool_dispatch after trace_end",
        ),
    ],
)
def test_invalid_trial_overrides_archived_grade(
    report_trial,
    passed: bool,
    prefix: list[dict],
    reason: str,
) -> None:
    report = report_trial
    grade = {
        "type": "grading_result", "passed": passed, "task_score": 0.9 if passed else 0.2,
        "scores": {"completion": 0.7}, "failure_modes": ["incomplete_answer"],
    }
    end = {"type": "trace_end", "failure_modes": []}

    if passed:
        assert report(end, grade)["status"] == "succ"
        # The final end and grade still match the cached report.
        assert report(*prefix, end, grade)["status"] == "error"

    result = report(*prefix, grade)
    assert result["status"] == "error"
    assert result["task_score"] == 0 and result["scores"] == {}
    assert reason in result["failure_reason"][0]["message"]
    assert "private detail" not in json.dumps(result)
    if passed:
        assert report(end, grade)["task_score"] == 0.9


@pytest.mark.parametrize("kind", ["message", "tool_dispatch", "audit_snapshot", "media_load", "compact"])
def test_grade_must_cover_latest_execution(report_trial, kind):
    report = report_trial
    grade = {"type": "grading_result", "passed": True, "task_score": 0.95, "scores": {}}
    assert report(grade, {"type": "note"})["status"] == "succ"
    event = {"type": kind, "message": {"role": "user", "content": "private follow-up"}}
    end = {"type": "trace_end"}
    for result in (report(grade, event), report(grade, event, end)):
        assert result["status"] == "error"
        assert result["task_score"] == 0
        assert "after grading_result" in result["failure_reason"][0]["message"]
        assert "private follow-up" not in json.dumps(result)
    assert report(dict(grade, passed=False), event)["status"] == "error"
    fresh = report(grade, event, end, dict(grade, task_score=0.6))
    assert fresh["status"] == "succ" and fresh["task_score"] == 0.6
