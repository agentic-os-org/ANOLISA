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

"""Verify non-string task text metadata is projected as empty text."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
BAD = [None, 42, True, ["x"], {"name": "x"}]


def _load(name):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        f"text_metadata_{name}", SCRIPTS / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=["analyze", "generate_trial_reports"])
def reporter(request):
    return _load(request.param)


def _write_inputs(tmp_path, metadata):
    tasks = tmp_path / "tasks"
    (tasks / "calendar").mkdir(parents=True)
    (tasks / "calendar" / "task.yaml").write_text(
        yaml.safe_dump(metadata), encoding="utf-8"
    )
    traces = tmp_path / "traces"
    traces.mkdir()
    grading = {"type": "grading_result", "task_id": "calendar", "task_score": 0.25,
               "passed": False, "scores": {"accuracy": 0.25}}
    (traces / "calendar_ab12.jsonl").write_text(
        json.dumps(grading) + "\n", encoding="utf-8"
    )
    return tasks, traces


def _report(reporter, tmp_path, monkeypatch, metadata):
    tasks, traces = _write_inputs(tmp_path, metadata)
    reports = tmp_path / "reports"
    monkeypatch.setattr(
        reporter,
        "llm_classify_failure",
        lambda *args: {"category": "incomplete_response", "key_reason_zh": "incomplete"},
    )
    if reporter.__name__.endswith("generate_trial_reports"):
        _, report = reporter.process_one_trace(
            str(traces / "calendar_ab12.jsonl"),
            {"tasks_dir": str(tasks), "judge_api_key": "unused",
             "judge_base_url": "", "judge_model_id": "fixture"},
        )
        return report
    reporter.generate_reports(str(traces), str(tasks), str(reports), "", "", "")
    return json.loads((reports / "calendar_ab12.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("bad", BAD)
def test_non_string_text_metadata_is_empty_in_reports(
    reporter, tmp_path, monkeypatch, bad
):
    report = _report(reporter, tmp_path, monkeypatch, {
        "task_id": "calendar", "task_name": bad, "category": bad,
        "difficulty": bad, "judge_rubric": bad,
        "scoring_components": [{"name": "accuracy", "weight": 1}],
        "primary_dimensions": ["accuracy"],
    })
    assert report["status"] == "fail"
    assert report["task_name"] == ""
    assert report["task_judge_rubric"] == ""
    assert report["task_scoring_components"] == [{"name": "accuracy", "weight": 1}]
    assert report["task_primary_dimensions"] == ["accuracy"]


def test_valid_text_metadata_is_preserved(reporter, tmp_path, monkeypatch):
    report = _report(reporter, tmp_path, monkeypatch, {
        "task_id": "calendar", "task_name": "Check appointments",
        "category": "scheduling", "difficulty": "hard",
        "judge_rubric": "Use the calendar evidence",
        "scoring_components": [{"name": "accuracy", "weight": 1}],
        "primary_dimensions": ["accuracy"],
    })
    assert report["task_name"] == "Check appointments"
    assert report["task_judge_rubric"] == "Use the calendar evidence"
    assert report["task_scoring_components"] == [{"name": "accuracy", "weight": 1}]
    assert report["task_primary_dimensions"] == ["accuracy"]


def test_analyze_report_does_not_crash_on_null_judge_rubric(tmp_path, monkeypatch):
    analyze = _load("analyze")
    tasks, traces = _write_inputs(tmp_path, {
        "task_id": "calendar", "task_name": "Check appointments", "judge_rubric": None,
    })
    reports = tmp_path / "reports"
    monkeypatch.setattr(
        analyze,
        "llm_classify_failure",
        lambda *args: {"category": "incomplete_response", "key_reason_zh": "incomplete"},
    )
    analyze.generate_reports(str(traces), str(tasks), str(reports), "", "", "")
    report = json.loads((reports / "calendar_ab12.json").read_text(encoding="utf-8"))
    assert report["status"] == "fail"
    assert report["task_name"] == "Check appointments"
    assert report["task_judge_rubric"] == ""
