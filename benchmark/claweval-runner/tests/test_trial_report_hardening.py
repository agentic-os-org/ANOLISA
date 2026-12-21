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

"""Regression tests for malformed grading/task inputs and LLM classification parsing."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "generate_trial_reports.py"


@pytest.fixture
def reporter(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("hardened_trial_reporter", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_client(content: object, *, empty_choices: bool = False) -> SimpleNamespace:
    choices = (
        []
        if empty_choices
        else [SimpleNamespace(message=SimpleNamespace(content=content))]
    )
    response = SimpleNamespace(choices=choices)
    return SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=lambda **kwargs: response)
        )
    )


def test_infer_failure_reason_tolerates_malformed_judge_calls_scores_and_dimensions(
    reporter: ModuleType,
) -> None:
    grading = {
        "task_score": 0.2,
        "judge_calls": [
            None,
            "not-a-dict",
            {"score": None, "rubric_preview": None, "reasoning": None},
            {"score": False, "rubric_preview": "bool score", "reasoning": "ignore"},
            {"score": float("nan"), "rubric_preview": "nan score"},
            {"score": "0.1", "rubric_preview": "string score"},
            {"score": 0.25, "rubric_preview": None, "reasoning": 123},
        ],
    }
    scores = {
        "correctness": 0.25,
        "bool_dim": False,
        "nan_dim": float("nan"),
        "inf_dim": float("-inf"),
        "null_dim": None,
        "communication": 0.1,
        "efficiency_turns": 0.0,
    }

    reasons = reporter.infer_failure_reason(grading, scores, ["correctness", 123, None])

    assert reasons[0] == {"judge_rubric": "", "score": 0.25, "reasoning": ""}
    assert {"low_dimension_scores": {"correctness": 0.25}} in reasons
    assert any(
        item.get("ignored_dimensions") == {"communication": 0.1} for item in reasons
    )
    assert reasons[-1] == {"task_score": 0.2}

    assert reporter.infer_failure_reason(
        {"judge_calls": None, "task_score": 0}, None, None
    ) == [{"task_score": 0}]
    assert reporter.infer_failure_reason(None, {"huge": 10**400}, None) == [
        {"task_score": 0}
    ]
    assert reporter._finite_number(10**400) is None
    assert reporter.infer_failure_reason(
        {"task_score": 0.3}, {"communication": 0.2}, None
    ) == [{"low_dimension_scores": {"communication": 0.2}}, {"task_score": 0.3}]
    only_ignored = reporter.infer_failure_reason(
        {"task_score": 0.4}, {"communication": 0.2}, ["correctness"]
    )
    assert all("low_dimension_scores" not in item for item in only_ignored)
    assert any(
        item.get("ignored_dimensions") == {"communication": 0.2}
        for item in only_ignored
    )


def test_llm_classify_failure_handles_malformed_pre_api_inputs_and_fenced_json(
    reporter: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_prompts: list[str] = []

    def _create(**kwargs: object) -> SimpleNamespace:
        messages = kwargs["messages"]
        assert isinstance(messages, list)
        captured_prompts.append(str(messages[0]["content"]))
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='```{"category": "tool_error", "key_reason_zh": "工具调用参数错误"}```'
                    )
                )
            ]
        )

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_create))
    )
    monkeypatch.setattr(
        reporter, "get_llm_client", lambda api_key, base_url: fake_client
    )

    result = reporter.llm_classify_failure(
        task_info={
            "task_id": "T01",
            "prompt": None,
            "judge_rubric": None,
            "primary_dimensions": ["correctness", None, 42],
        },
        grading={
            "scores": {"communication": 0.1, "unserializable": object()},
            "judge_calls": [
                {"score": None, "rubric_preview": None},
                {"score": 0.1, "rubric_preview": None},
            ],
            "task_score": 0.1,
        },
        trace_end={"wall_time_s": None, "total_turns": 2},
        api_key="k",
        base_url="http://example.invalid",
        model_id="m",
    )

    assert result == {"category": "tool_error", "key_reason_zh": "工具调用参数错误"}
    assert "Wall time: 0s" in captured_prompts[0]
    assert "NOT relevant to this task" in captured_prompts[0]
    assert "communication: 0.1" in captured_prompts[0]


@pytest.mark.parametrize(
    ("content", "empty_choices"),
    [
        ('["not", "a", "dict"]', False),
        ('"just a string"', False),
        ("null", False),
        ('{"category": "invented_category", "key_reason_zh": "未知分类"}', False),
        ('{"category": "tool_error", "key_reason_zh": "   "}', False),
        ('{"category": "tool_error"}', False),
        (None, False),
        ("   ", False),
        ("", True),
    ],
)
def test_llm_classify_failure_rejects_malformed_llm_payloads_as_error_sentinel(
    reporter: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    content: object,
    empty_choices: bool,
) -> None:
    monkeypatch.setattr(
        reporter,
        "get_llm_client",
        lambda api_key, base_url: _fake_client(content, empty_choices=empty_choices),
    )

    task_info: dict[str, object] = {"task_id": "T01"}
    if not empty_choices:
        task_info["primary_dimensions"] = ["correctness"]
    result = reporter.llm_classify_failure(
        task_info=task_info,
        grading={"scores": {"correctness": 0.0}, "task_score": 0.0},
        trace_end={"wall_time_s": 5, "total_turns": 1},
        api_key="k",
        base_url="http://example.invalid",
        model_id="m",
    )

    assert isinstance(result, dict)
    assert result["category"] == "other"
    assert result["key_reason_zh"].startswith("LLM error:")


@pytest.mark.parametrize(
    "payload",
    [
        '```json\n{"category": "tool_error", "key_reason_zh": "输出包含 ``` 代码块"}',
        '```json{"category": "tool_error", "key_reason_zh": "单行紧贴标签"}```',
        '```JSON {"category": "tool_error", "key_reason_zh": "单行带空格标签"}```',
    ],
)
def test_strip_markdown_fence_handles_single_line_tags_and_embedded_backticks(
    reporter: ModuleType,
    payload: str,
) -> None:
    parsed = reporter._parse_classification_response(payload)
    assert parsed["category"] == "tool_error"
    assert parsed["key_reason_zh"]


def test_strip_markdown_fence_does_not_strip_numeric_json_as_language_tag(
    reporter: ModuleType,
) -> None:
    with pytest.raises(TypeError, match="expected JSON object, got int"):
        reporter._parse_classification_response("```123```")


def test_process_one_trace_rejects_truthy_string_passed_as_error_and_strict_bool(
    reporter: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks = tmp_path / "tasks"
    task_dir = tasks / "T01_demo"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text(
        "task_id: T01_demo\ntask_name: Demo\n",
        encoding="utf-8",
    )
    trace = tmp_path / "T01_demo_trial1.jsonl"
    trace.write_text(
        json.dumps(
            {
                "type": "grading_result",
                "passed": "false",
                "task_score": 0.0,
                "scores": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _, report = reporter.process_one_trace(
        str(trace),
        {"tasks_dir": str(tasks), "classify_failures": False},
    )

    assert report["status"] == "error"
    assert report["scores"] == {}
    assert "passed must be a boolean" in report["failure_reason"][0]["message"]

    monkeypatch.setattr(reporter, "grading_error", lambda *args: None)
    _, direct_report = reporter.process_one_trace(
        str(trace),
        {"tasks_dir": str(tasks), "classify_failures": False},
    )
    assert direct_report["status"] == "fail"


def test_process_one_trace_handles_null_scores_judge_calls_rubric_and_dimensions(
    reporter: ModuleType,
    tmp_path: Path,
) -> None:
    tasks = tmp_path / "tasks"
    task_dir = tasks / "T01_demo"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text(
        "task_id: T01_demo\ntask_name: Demo\n"
        "primary_dimensions: null\njudge_rubric: null\n",
        encoding="utf-8",
    )
    trace = tmp_path / "T01_demo_trial1.jsonl"
    trace.write_text(
        json.dumps(
            {
                "type": "grading_result",
                "passed": False,
                "task_score": 0.0,
                "scores": None,
                "judge_calls": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _, report = reporter.process_one_trace(
        str(trace),
        {"tasks_dir": str(tasks), "classify_failures": False},
    )

    assert report["status"] == "fail"
    assert report["scores"] == {}
    assert report["task_judge_rubric"] == ""
    assert report["task_primary_dimensions"] == []
    assert report["failure_reason"] == [{"task_score": 0.0}]


@pytest.mark.parametrize(
    "bad_classification",
    [
        ["unexpected-list"],
        {},
        {"category": "other", "key_reason_zh": ""},
        {"category": "other", "key_reason_zh": "   "},
        {"category": "other", "key_reason_zh": None},
        {"category": "invented_category", "key_reason_zh": "未知分类"},
        {"category": "other", "key_reason_zh": "LLM error: timeout"},
    ],
)
def test_main_skips_jsonl_dirs_and_hidden_files_and_counts_invalid_fc_as_error(
    reporter: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_classification: object,
) -> None:
    traces = tmp_path / "traces"
    tasks = tmp_path / "tasks"
    output = tmp_path / "reports"
    (traces / "dir_named.jsonl").mkdir(parents=True)
    (traces / ".hidden_trial.jsonl").write_text(
        json.dumps({"type": "grading_result", "passed": True, "task_score": 1.0})
        + "\n",
        encoding="utf-8",
    )
    task_dir = tasks / "T01_demo"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text(
        "task_id: T01_demo\ntask_name: Demo\n", encoding="utf-8"
    )
    (traces / "T01_demo_trial1.jsonl").write_text(
        json.dumps(
            {"type": "grading_result", "passed": False, "task_score": 0.0, "scores": {}}
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        reporter, "llm_classify_failure", lambda *args: bad_classification
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(SCRIPT),
            "--trace-dir",
            str(traces),
            "--tasks-dir",
            str(tasks),
            "--output-dir",
            str(output),
            "--judge-api-key",
            "test-key",
            "--judge-model",
            "test-model",
        ],
    )

    reporter.main()
    stdout = capsys.readouterr().out
    assert "Found 1 trace files" in stdout
    assert "Done: 0 succ, 1 fail, 0 error" in stdout
    assert "LLM classification: 0 ok, 1 errors" in stdout
    assert sorted(p.name for p in output.glob("*.json")) == ["T01_demo_trial1.json"]
