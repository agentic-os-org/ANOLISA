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

"""Check the classification counters with synthetic traces and an LLM stub.

No model service is contacted.
"""

import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def reports(monkeypatch: pytest.MonkeyPatch) -> Any:
    openai = types.ModuleType("openai")
    openai.OpenAI = object
    monkeypatch.setitem(sys.modules, "openai", openai)
    source = Path(__file__).parents[1] / "scripts" / "generate_trial_reports.py"
    monkeypatch.syspath_prepend(str(source.parent))
    spec = importlib.util.spec_from_file_location("fixture_trial_reports", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_report(
    reports: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    passed: bool,
    answer: str | Exception | None,
    finish_reason: str | None = None,
) -> dict[str, Any]:
    traces = tmp_path / "traces"
    traces.mkdir(exist_ok=True)
    task = tmp_path / "tasks" / "fixture-task"
    task.mkdir(parents=True)
    (task / "task.yaml").write_text("task_id: fixture-task\n", encoding="utf-8")
    trace = traces / "fixture-task_trial.jsonl"
    trace.write_text(
        json.dumps(
            {
                "type": "grading_result",
                "scores": {"completion": 0.0},
                "task_score": 1.0 if passed else 0.0,
                "passed": passed,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    output = tmp_path / "reports"

    def create(**kwargs: Any) -> Any:
        assert not passed, "passing trials must not request a failure classification"
        if isinstance(answer, Exception):
            raise answer
        choice = types.SimpleNamespace(message=types.SimpleNamespace(content=answer))
        if finish_reason is not None:
            choice.finish_reason = finish_reason
        return types.SimpleNamespace(choices=[choice])

    client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
    )
    monkeypatch.setattr(reports, "get_llm_client", lambda *args: client)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "generate_trial_reports",
            "--trace-dir",
            str(traces),
            "--tasks-dir",
            str(task.parent),
            "--output-dir",
            str(output),
            "--judge-model",
            "fixture-judge",
            "--judge-api-key",
            "fixture-only",
        ],
    )
    reports.main()
    assert sorted(p.name for p in output.glob("*.json")) == ["fixture-task_trial.json"]
    return json.loads((output / "fixture-task_trial.json").read_text(encoding="utf-8"))


def test_analyzer_preserves_report_on_interrupted_write(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    reports = tmp_path / "reports"
    reports.mkdir()
    prior = reports / "T001_a.json"
    prior.write_bytes(b'{"status":"fail"}')
    (tmp_path / "T001_a.jsonl").write_text(
        json.dumps({"type": "grading_result", "passed": True}), encoding="utf-8"
    )

    def interrupted(obj, stream, **kwargs):
        stream.write("{")
        raise OSError("disk full")

    monkeypatch.setattr(json, "dump", interrupted)
    with pytest.raises(OSError, match="disk full"):
        analyze.generate_reports(tmp_path, tmp_path, reports, "", "", "offline")
    assert prior.read_bytes() == b'{"status":"fail"}'
    assert list(reports.iterdir()) == [prior]


def test_trace_discovery_skips_directories_and_hidden_files(reports, monkeypatch, tmp_path):
    (tmp_path / "traces/ignored.jsonl").mkdir(parents=True)
    (tmp_path / "traces/.hidden.jsonl").touch()
    _run_report(reports, monkeypatch, tmp_path, True, None)


@pytest.mark.parametrize("answer", [
    RuntimeError("fixture service unavailable"), "not JSON", None, "[]", "null", "{}",
    '{"category":"other","key_reason_zh":"   "}',
    '{"category":"other","key_reason_zh":42}',
    '{"category":"unknown","key_reason_zh":"reason"}',
    '{"category":"tool_loop","category":"tool_error","key_reason_zh":"reason"}',
    '```json\n{"category":"other","key_reason_zh":"first","key_reason_zh":"last"}\n```',
])
def test_failed_llm_classification_is_counted_as_an_error(
    reports: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    answer: str | Exception | None,
) -> None:
    report = _run_report(reports, monkeypatch, tmp_path, False, answer)
    assert report["failure_classification"]["key_reason_zh"].startswith("LLM error:")
    assert "LLM classification: 0 ok, 1 errors" in capsys.readouterr().out
    assert report["status"] == "fail"
    assert report["task_score"] == 0.0


@pytest.mark.parametrize("separator", [" ", "\n"])
def test_fenced_classification(reports, monkeypatch, tmp_path, capsys, separator):
    result = {"category": "tool_error", "key_reason_zh": "fixture explanation"}
    answer = f"```json{separator}{json.dumps(result)}{separator}```"
    report = _run_report(reports, monkeypatch, tmp_path, False, answer)
    assert report["failure_classification"] == result
    assert "LLM classification: 1 ok, 0 errors" in capsys.readouterr().out


@pytest.mark.parametrize("invalid", [None, {"category": "other", "key_reason_zh": ""}])
def test_health_checks_classification_independently(reports, monkeypatch, tmp_path, capsys, invalid):
    monkeypatch.setattr(reports, "llm_classify_failure", lambda *args: invalid)
    _run_report(reports, monkeypatch, tmp_path, False, None)
    assert "LLM classification: 0 ok, 1 errors" in capsys.readouterr().out


def test_bad_optional_fields_keep_real_failure_evidence(reports, monkeypatch):
    grading = {
        "passed": False,
        "scores": {"bad": object(), "bool": False, "nan": float("nan"), "accuracy": 0.2},
        "judge_calls": [
            None, {"score": "0"}, {"score": False}, {"score": float("-inf")},
            {"score": 0.3, "rubric_preview": None, "reasoning": object()},
        ],
    }
    task = {
        "primary_dimensions": ["accuracy", None], "judge_rubric": None,
        "prompt": 1, "scoring_components": [object()],
    }
    end = {"wall_time_s": float("inf")}
    monkeypatch.setattr(reports, "load_task_info", lambda *args, **kw: task)
    monkeypatch.setattr(reports, "load_grading_result", lambda path: (grading, end))
    prompts = []

    def create(**kwargs):
        prompts.append(kwargs["messages"][0]["content"])
        return types.SimpleNamespace(choices=[])

    client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
    )
    monkeypatch.setattr(reports, "get_llm_client", lambda *args: client)
    settings = {"tasks_dir": ".", "judge_api_key": "", "judge_base_url": "", "judge_model_id": ""}
    _, report = reports.process_one_trace("fixture_trial.jsonl", settings, {})
    json.dumps(report, allow_nan=False)
    assert report["scores"] == {"accuracy": 0.2}
    assert report["wall_time_s"] is None
    assert report["task_scoring_components"] == []
    assert report["task_primary_dimensions"] == ["accuracy"]
    assert report["failure_reason"] == [
        {"judge_rubric": "", "reasoning": "", "score": 0.3},
        {"low_dimension_scores": {"accuracy": 0.2}},
        {"task_score": 0},
    ]
    assert len(prompts) == 1 and "accuracy" in prompts[0] and "Infinity" not in prompts[0]
    assert report["failure_classification"]["key_reason_zh"].startswith("LLM error:")
    assert reports.infer_failure_reason({"judge_calls": None}, None) == [{"task_score": 0}]


@pytest.mark.parametrize("category", ["other", "tool_error"])
def test_successful_classifications_including_other_are_counted_as_ok(
    reports: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    category: str,
) -> None:
    classification = {"category": category, "key_reason_zh": "fixture explanation"}
    report = _run_report(reports, monkeypatch, tmp_path, False, json.dumps(classification))
    assert report["failure_classification"] == classification
    assert "LLM classification: 1 ok, 0 errors" in capsys.readouterr().out


def test_passing_trial_does_not_increment_llm_health_counts(
    reports: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = _run_report(reports, monkeypatch, tmp_path, True, RuntimeError("must not call"))
    assert report["status"] == "succ"
    assert "failure_classification" not in report
    assert "LLM classification: 0 ok, 0 errors" in capsys.readouterr().out


@pytest.mark.parametrize(
    "invalid",
    [None, ["other"], {"category": ["other"]}, {"key_reason_zh": {"text": "bad"}}],
)
def test_invalid_saved_classification_is_local_to_one_trial(monkeypatch, invalid):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze
    import summarize_results

    trials = [
        {"trace": "notes_a.jsonl", "passed": False, "task_score": 0.25},
        {"trace": "notes_b.jsonl", "passed": False, "task_score": 0.5},
    ]
    data = [{"task_id": "notes", "trials": trials}]
    reports = {
        "notes_a.jsonl": {"status": "fail", "failure_classification": invalid},
        "notes_b.jsonl": {
            "status": "fail",
            "failure_classification": {"category": "other", "key_reason_zh": "late"},
        },
    }

    rows = summarize_results.build_table(data, reports)
    assert "Classification unavailable" in rows[1][-1]
    assert rows[2][-1] == "other | late"
    doc = analyze.build_structured_data(data, reports, "saved")
    assert doc["failure_distribution"] == {"other": 1}
    bad, valid = doc["tasks"][0]["trials"]
    assert "classification_error" in bad and "failure_category" not in bad
    assert bad["passed"] is False and bad["task_score"] == 0.25
    assert valid["failure_category"] == "other"


@pytest.mark.parametrize("language", ["json", " json", "\tjson", ""])
@pytest.mark.parametrize("delimiter", [" ", "\r", "\n"])
def test_analyzer_reuses_valid_fenced_judgments(tmp_path, monkeypatch, delimiter, language):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    (tmp_path / "T001_a.jsonl").write_text('{"type":"grading_result","passed":false}')
    out = tmp_path / "reports"
    calls = []
    verdict = {"category": "tool_error", "key_reason_zh": "timeout"}

    def create(**kwargs):
        calls.append(kwargs["model"])
        content = "```" + language + delimiter + json.dumps(verdict) + "```"
        message = types.SimpleNamespace(content=content)
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)])

    chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
    monkeypatch.setattr(analyze, "OpenAI", lambda **kw: types.SimpleNamespace(chat=chat))
    for _ in range(2):
        analyze.generate_reports(tmp_path, tmp_path, out, "", "", "offline")
    assert calls == ["offline"]
    assert json.loads((out / "T001_a.json").read_text())["failure_classification"] == verdict


def test_aggregate_distinguishes_judge_outage_from_genuine_other(tmp_path, monkeypatch):
    scripts = Path(__file__).parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    import analyze

    traces = tmp_path / "run"
    traces.mkdir()
    trials = []
    for key in ("unavailable", "classified", "success"):
        name = f"notes_{key}.jsonl"
        passed = key == "success"
        trials.append({"trace": name, "passed": passed, "task_score": float(passed)})
        (traces / name).write_text(
            json.dumps(
                {
                    "type": "grading_result",
                    "passed": passed,
                    "task_score": float(passed),
                    "scores": {},
                    "judge_calls": [],
                }
            )
        )
    (traces / "batch_results.json").write_text(
        json.dumps(
            [
                {
                    "task_id": "notes",
                    "task_name": "Notes",
                    "difficulty": "easy",
                    "trials": trials,
                }
            ]
        )
    )
    # Sorted traces process the classified failure before the unavailable one.
    answers = iter(
        ['{"category":"other","key_reason_zh":"unfinished notes"}', "not JSON"]
    )

    def create(**kwargs):
        return types.SimpleNamespace(
            choices=[
                types.SimpleNamespace(
                    message=types.SimpleNamespace(content=next(answers))
                )
            ]
        )

    monkeypatch.setattr(
        analyze,
        "OpenAI",
        lambda **kw: types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
        ),
    )
    out = tmp_path / "reports"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "analyze",
            "--trace-dir",
            str(traces),
            "--output-dir",
            str(out),
            "--judge-model",
            "offline",
            "--judge-api-key",
            "fixture",
        ],
    )
    analyze.main()
    doc = json.loads((out / "run/report.json").read_text())
    assert doc["failure_distribution"] == {"other": 1}
    assert doc["summary"]["passed_trials"] == 1
    outage, valid, success = doc["tasks"][0]["trials"]
    assert "failure_category" not in outage and outage[
        "classification_error"
    ].startswith("LLM error:")
    assert valid["failure_category"] == "other"
    assert success["failure_category"] is None
    for filename in ("summary.csv", "summary.txt"):
        text = (out / "run" / filename).read_text()
        assert "Classification unavailable" in text and "other | unfinished notes" in text


@pytest.mark.parametrize("invalid", [{}, {"category": "tool_error", "key_reason_zh": []}])
def test_analysis_retries_incomplete_classification(tmp_path, monkeypatch, invalid):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    (tmp_path / "T001_a.jsonl").write_text(
        json.dumps({"type": "grading_result", "passed": False, "scores": {}}), encoding="utf-8"
    )
    reports = tmp_path / "reports"
    valid = {"category": "tool_error", "key_reason_zh": "timeout"}
    responses = iter([invalid, valid])
    monkeypatch.setattr(analyze, "llm_classify_failure", lambda *args: next(responses))
    for _ in range(3):
        analyze.generate_reports(tmp_path, tmp_path, reports, "", "", "offline")
    saved = json.loads((reports / "T001_a.json").read_bytes())
    assert saved["failure_classification"] == valid


@pytest.mark.parametrize("reason", ["length", "content_filter", "stop"])
def test_report_checks_completion_before_accepting_json(reports, monkeypatch, tmp_path, capsys, reason):
    answer = '{"category":"tool_error","key_reason_zh":"timeout"}'
    report = _run_report(reports, monkeypatch, tmp_path, False, answer, reason)
    assert report["status"] == "fail" and report["task_score"] == 0
    classification = report["failure_classification"]
    output = capsys.readouterr().out
    if reason == "stop":
        assert classification == json.loads(answer)
        assert "LLM classification: 1 ok, 0 errors" in output
    else:
        assert classification["key_reason_zh"].startswith("LLM error:")
        assert "LLM classification: 0 ok, 1 errors" in output


@pytest.mark.parametrize("reason", ["stop", "length", "content_filter"])
def test_analysis_retries_ambiguous_judge_reply(tmp_path, monkeypatch, reason):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    name = "T001_a.jsonl"
    grade = {"type": "grading_result", "passed": False, "task_score": 0.2}
    (tmp_path / name).write_text(json.dumps(grade), encoding="utf-8")
    out = tmp_path / "reports"
    data = [{"task_id": "T001", "trials": [{"trace": name, "passed": False, "task_score": 0.2}]}]
    duplicate = '{"category":"tool_loop","category":"tool_error","key_reason_zh":"reason"}'
    valid = '{"category":"tool_error","key_reason_zh":"reason"}'
    replies = [
        (reason, duplicate if reason == "stop" else valid),
        ("stop", '{"category":"other","key_reason_zh":"valid"}'),
    ]

    def create(**kwargs):
        finish, text = replies.pop(0)
        choice = types.SimpleNamespace(finish_reason=finish, message=types.SimpleNamespace(content=text))
        return types.SimpleNamespace(choices=[choice])

    chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
    monkeypatch.setattr(analyze, "OpenAI", lambda **kw: types.SimpleNamespace(chat=chat))
    for expected in ({}, {"other": 1}, {"other": 1}):
        analyze.generate_reports(tmp_path, tmp_path, out, "", "", "offline")
        saved = analyze.load_reports(out)
        result = analyze.build_structured_data(data, saved, "fixture")
        assert result["failure_distribution"] == expected
        trial = result["tasks"][0]["trials"][0]
        assert ("classification_error" in trial) == (not expected)
        assert trial["passed"] is False and trial["task_score"] == 0.2


def test_analysis_rebuilds_ambiguous_cached_report(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    grade = {"type": "grading_result", "passed": True, "scores": {}}
    (tmp_path / "T001_a.jsonl").write_text(json.dumps(grade), encoding="utf-8")
    reports = tmp_path / "reports"
    analyze.generate_reports(tmp_path, tmp_path, reports, "", "", "offline")
    path = reports / "T001_a.json"
    valid = path.read_text(encoding="utf-8")
    # The last status and the evidence hash still match the current run.
    path.write_text('{"status":"fail",' + valid[1:], encoding="utf-8")

    analyze.generate_reports(tmp_path, tmp_path, reports, "", "", "offline")
    assert path.read_text(encoding="utf-8") == valid


@pytest.mark.parametrize("target", ["T001", "T002"])
def test_analysis_rebuilds_deeply_nested_report(tmp_path, monkeypatch, capsys, target):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    calls = []

    def classify(*args):
        calls.append(1)
        return {"category": "tool_error", "key_reason_zh": "timeout"}

    monkeypatch.setattr(analyze, "llm_classify_failure", classify)
    for task in ("T001", "T002"):
        grade = {"type": "grading_result", "passed": task == "T001", "scores": {}}
        (tmp_path / f"{task}_a.jsonl").write_text(json.dumps(grade), encoding="utf-8")
    reports = tmp_path / "reports"
    args = (tmp_path, tmp_path, reports, "", "", "offline")
    analyze.generate_reports(*args)
    path = reports / f"{target}_a.json"
    original = path.read_bytes()
    calls.clear()

    # Simulate a decoder limit on one file without assuming a stack depth.
    marker = '{"metadata": []}'
    path.write_text(marker, encoding="utf-8")
    loads = json.loads

    def decode(text, **kwargs):
        if text == marker:
            raise RecursionError("too deeply nested")
        return loads(text, **kwargs)

    monkeypatch.setattr(json, "loads", decode)
    assert analyze.generate_reports(*args) == 2
    assert f"Skipping {path}: too deeply nested" in capsys.readouterr().err
    assert path.read_bytes() == original
    assert calls == ([1] if target == "T002" else [])


def test_analysis_matches_standalone_scores_for_archived_grades(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze
    import generate_trial_reports

    trace = tmp_path / "T001_a.jsonl"
    trace.write_text(
        '{"type":"grading_result","passed":true,"task_score":1e400,'
        '"scores":{"quality":0.75,"absent":null,"flag":true,"huge":1e400}}\n',
        encoding="utf-8",
    )
    _, single = generate_trial_reports.process_one_trace(
        str(trace), {"tasks_dir": str(tmp_path)}
    )
    output = tmp_path / "reports"
    for _ in range(2):
        analyze.generate_reports(tmp_path, tmp_path, output, "", "", "offline")
        report = json.loads((output / "T001_a.json").read_bytes())
        assert report["task_score"] == single["task_score"] == 0
        assert report["scores"] == single["scores"] == {"quality": 0.75}
        assert report["status"] == "succ"
        json.dumps(report, allow_nan=False)


@pytest.mark.parametrize("legacy_key_matches", [True, False])
def test_normalized_archive_retains_only_matching_legacy_classification(
    tmp_path, monkeypatch, legacy_key_matches
):
    import hashlib

    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    grading = {"type": "grading_result", "passed": False,
               "task_score": None, "scores": {"quality": 0.25, "absent": None}}
    trace = tmp_path / "T001_a.jsonl"
    trace.write_text(json.dumps(grading), encoding="utf-8")
    classified = {"category": "tool_error", "key_reason_zh": "cached result"}
    new_classification = {"category": "other", "key_reason_zh": "reclassified"}
    evidence = [analyze.load_task_info("T001", str(tmp_path)), grading, None, "", "offline"]
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    output = tmp_path / "reports"
    output.mkdir()
    saved = output / "T001_a.json"
    saved.write_text(json.dumps({
        "trace_file": trace.name, "status": "fail",
        "evidence_sha256": digest if legacy_key_matches else "different-evidence",
        "task_score": None, "scores": grading["scores"],
        "failure_classification": classified,
    }), encoding="utf-8")
    calls = []

    def classify(*args):
        calls.append(1)
        return new_classification

    monkeypatch.setattr(analyze, "llm_classify_failure", classify)
    for _ in range(2):
        analyze.generate_reports(tmp_path, tmp_path, output, "", "", "offline")
    result = json.loads(saved.read_bytes())
    assert result["scores"] == {"quality": 0.25}
    assert result["task_score"] == 0
    assert result["failure_classification"] == (
        classified if legacy_key_matches else new_classification
    )
    assert calls == ([] if legacy_key_matches else [1])


def test_analysis_counts_cached_verdicts_without_reclassifying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    reports = tmp_path / "reports"
    calls = []

    def classify(*args):
        calls.append(1)
        return {"category": "tool_error", "key_reason_zh": "timeout"}

    monkeypatch.setattr(analyze, "llm_classify_failure", classify)
    for index in range(20):
        grade = {"type": "grading_result", "passed": index != 0, "scores": {}}
        (tmp_path / f"T{index:03}_a.jsonl").write_text(json.dumps(grade), encoding="utf-8")

    def run() -> str:
        analyze.generate_reports(tmp_path, tmp_path, reports, "", "", "offline")
        return capsys.readouterr().out

    expected = "[20/20] succ=19, fail=1, err=0"
    assert expected in run()
    stamps = {path: path.stat().st_mtime_ns for path in reports.glob("*.json")}
    assert expected in run()
    (tmp_path / "T020_b.jsonl").write_text('{"type":"trace_start"}', encoding="utf-8")
    output = run()
    assert "[20/21] succ=19, fail=1, err=0" in output
    assert "[21/21] succ=19, fail=1, err=1" in output
    assert len(calls) == 1
    assert len(stamps) == 20
    assert all(path.stat().st_mtime_ns == stamp for path, stamp in stamps.items())

    stale = reports / "T001_a.json"
    cached = json.loads(stale.read_bytes())
    cached["status"] = "fail"
    stale.write_text(json.dumps(cached), encoding="utf-8")
    assert "[21/21] succ=19, fail=1, err=1" in run()
    assert json.loads(stale.read_bytes())["status"] == "succ"
    assert len(calls) == 1


@pytest.mark.parametrize("primary", [["completion", "robustness"], []])
def test_analysis_uses_task_dimensions_for_evidence_and_prompt(tmp_path, monkeypatch, primary):
    import hashlib

    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    task = tmp_path / "M016"
    task.mkdir()
    (task / "task.yaml").write_text(json.dumps({"task_id": "M016", "primary_dimensions": primary}))
    scores = {"completion": 0.25, "communication": 0.0, "robustness": 0.5}
    grade = {"type": "grading_result", "passed": False, "scores": scores, "task_score": 0.3}
    (tmp_path / "M016_a.jsonl").write_text(json.dumps(grade))
    out = tmp_path / "reports"
    out.mkdir()
    path = out / "M016_a.json"
    prompts = []

    def create(**kwargs):
        prompts.append(kwargs["messages"][0]["content"])
        message = types.SimpleNamespace(content='{"category":"other","key_reason_zh":"fixture"}')
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)])

    chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
    monkeypatch.setattr(analyze, "OpenAI", lambda **kw: types.SimpleNamespace(chat=chat))

    if primary:
        # The previous cache key included the manifest but ignored it in the prompt.
        info = analyze.load_task_info("M016", str(tmp_path))
        evidence = json.dumps([info, grade, None, "", "offline"], sort_keys=True).encode()
        path.write_text(json.dumps({
            "trace_file": "M016_a.jsonl", "status": "fail",
            "evidence_sha256": hashlib.sha256(evidence).hexdigest(),
            "failure_classification": {"category": "other", "key_reason_zh": "stale"},
        }))

    for _ in range(2):
        analyze.generate_reports(tmp_path, tmp_path, out, "", "", "offline")
    assert len(prompts) == 1
    report = json.loads(path.read_text())
    assert report["scores"] == scores and report["task_score"] == 0.3
    low = {"completion": 0.25}
    if primary:
        assert any(item.get("ignored_dimensions") == {"communication": 0.0}
                   for item in report["failure_reason"])
    else:
        low["communication"] = 0.0
    assert {"low_dimension_scores": low} in report["failure_reason"]
    section = prompts[0].split("## Low Dimension Scores")[1].splitlines()[1]
    assert json.loads(section) == low


def test_archived_failure_requires_compatible_trial_verdict(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze
    import summarize_results

    trials = [
        {"trace": "notes_a.jsonl", "passed": True},
        {"trace": "notes_b.jsonl", "passed": False, "error": "timeout"},
        {"trace": "notes_c.jsonl", "passed": False},
        {"trace": "notes_d.jsonl"},
        {"trace": "notes_e.jsonl", "passed": False},
    ]
    data = [{"task_id": "notes", "trials": trials}]
    saved = {
        "status": "fail",
        "failure_classification": {"category": "tool_error", "key_reason_zh": "late"},
    }
    reports = {trial["trace"]: saved for trial in trials}
    reports["notes_e.jsonl"] = {"status": "succ"}
    doc = analyze.build_structured_data(data, reports, "archive")
    assert doc["failure_distribution"] == {"tool_error": 2}
    passed, errored, failed, legacy, stale = doc["tasks"][0]["trials"]
    assert "failure_category" not in passed and "failure_category" not in stale
    assert "failure_category" not in errored and errored["error"] == "timeout"
    assert failed["failure_category"] == legacy["failure_category"] == "tool_error"
    rows = summarize_results.build_table(data, reports)
    assert [row[-1] for row in rows[1:]] == [
        "N/A", "timeout", "tool_error | late", "tool_error | late", "N/A",
    ]


@pytest.mark.parametrize(
    ("trial_scores", "saved_scores", "compatible"),
    [
        ({"task_score": 0.65}, {"task_score": 0}, False),
        (
            {"task_score": 0.4, "completion": 0.25, "robustness": 1},
            {"task_score": 0.4, "scores": {"completion": 0.5, "robustness": 0}},
            False,
        ),
        ({"robustness": 1}, {"scores": {"robustness": 0}}, False),
        ({"communication": 0}, {"scores": {"communication": 1}}, False),
        ({"safety": 1}, {"scores": {"safety": 0}}, False),
        ({"task_score": 0.4}, {"task_score": 0.4}, True),
        ({"completion": 0.25}, {"scores": {"robustness": 1}}, True),
        ({"safety": 1.0}, {"scores": {"safety": 1}}, True),
        ({"completion": 0.25}, {"scores": None}, True),
        ({"task_score": None}, {"task_score": 0.4}, True),
    ],
)
def test_archived_diagnosis_matches_recorded_scores(
    monkeypatch, trial_scores, saved_scores, compatible
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze
    import summarize_results

    trace = "notes_a.jsonl"
    trial = {"trace": trace, "passed": False, **trial_scores}
    data = [{"task_id": "notes", "trials": [trial]}]
    reports = {
        trace: {
            "status": "fail",
            "failure_classification": {
                "category": "tool_error",
                "key_reason_zh": "late",
            },
            **saved_scores,
        }
    }

    doc = analyze.build_structured_data(data, reports, "archive")
    result = doc["tasks"][0]["trials"][0]
    assert doc["failure_distribution"] == ({"tool_error": 1} if compatible else {})
    assert ("failure_reason" in result) is compatible
    assert result["passed"] is False
    assert all(result[key] == value for key, value in trial_scores.items())
    rows = summarize_results.build_table(data, reports)
    assert rows[1][-1] == ("tool_error | late" if compatible else "N/A")


def test_report_errors_keep_their_diagnostic_despite_placeholder_score(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import summarize_results

    trial = {"trace": "notes_a.jsonl", "passed": False, "task_score": 0.4}
    report = {
        "status": "error",
        "task_score": 0,
        "failure_reason": [{"message": "Conflicting trace_id at line 2"}],
    }
    rows = summarize_results.build_table(
        [{"task_id": "notes", "trials": [trial]}], {"notes_a.jsonl": report}
    )
    assert rows[1][-1] == "Conflicting trace_id at line 2"


@pytest.mark.parametrize(
    "extra", ["judge_rubric: null", "scoring_components: [2026-10-01]", "task_name: 2026-10-01"]
)
def test_analysis_handles_optional_yaml_metadata_before_cache_lookup(
    tmp_path, monkeypatch, extra
):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    task = tmp_path / "T001"
    task.mkdir()
    (task / "task.yaml").write_text("task_id: T001\n" + extra + "\n")
    (tmp_path / "T001_a.jsonl").write_text('{"type":"grading_result","passed":false}')
    classified = []
    out = tmp_path / "reports"

    def classify(*args):
        classified.append(args[0]["task_id"])
        return {"category": "other", "key_reason_zh": "fixture"}

    monkeypatch.setattr(analyze, "llm_classify_failure", classify)
    for _ in range(2):
        analyze.generate_reports(tmp_path, tmp_path, out, "", "", "offline")
    result = json.loads((out / "T001_a.json").read_text())
    assert result["task_judge_rubric"] == ""
    assert result["task_scoring_components"] == []
    assert result["status"] == "fail"
    assert classified == ["T001"]


@pytest.mark.parametrize(
    "stale",
    [
        {"task_name": "Mail"},
        {"task_judge_rubric": "Read email"},
        {"task_scoring_components": [{"weight": True}]},
        {"task_primary_dimensions": ["safety"]},
    ],
)
def test_cached_task_metadata_matches_the_rubric(tmp_path, monkeypatch, stale):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    task = tmp_path / "T001"
    task.mkdir()
    (task / "task.yaml").write_text(
        "task_id: T001\ntask_name: Calendar\nprimary_dimensions: [completion]\n"
        "scoring_components: [{weight: 1}]\njudge_rubric: " + "x" * 510,
        encoding="utf-8",
    )
    (tmp_path / "T001_a.jsonl").write_text(
        '{"type":"grading_result","passed":false,"task_score":0.1}', encoding="utf-8"
    )
    output = tmp_path / "reports"
    args = (tmp_path, tmp_path, output, "", "", "offline")
    diagnosis = {"category": "tool_error", "key_reason_zh": "timeout"}
    monkeypatch.setattr(analyze, "llm_classify_failure", lambda *a: diagnosis)
    analyze.generate_reports(*args)
    path = output / "T001_a.json"
    original = json.loads(path.read_bytes())
    assert original["task_judge_rubric"] == "x" * 500
    path.write_text(json.dumps({**original, **stale}), encoding="utf-8")
    monkeypatch.setattr(analyze, "llm_classify_failure", lambda *a: pytest.fail("extra call"))
    analyze.generate_reports(*args)
    assert json.dumps(json.loads(path.read_bytes()), sort_keys=True) == json.dumps(original, sort_keys=True)
    monkeypatch.setattr(analyze, "write_report_atomically", lambda *a: pytest.fail("extra write"))
    analyze.generate_reports(*args)


@pytest.mark.parametrize(
    "stale",
    [
        {"task_id": "T002"},
        {"task_name": "another task"},
        {"failure_reason": [{"task_score": 1, "low_dimension_scores": {"safety": 0}}]},
        {"failure_reason": [{"task_score": False}]},
        {"failure_reason": None},
        {"trial_id": "b"},
        {"task_score": 0.9},
        {"task_score": False},
        {"scores": {"completion": True}},
        {"scores": {"completion": 0.5}},
        {"scores": {}},
    ],
)
@pytest.mark.parametrize("passed", [False, True])
def test_repair_report_projection_without_reclassifying(tmp_path, monkeypatch, stale, passed):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import analyze

    trace = tmp_path / "T001_a.jsonl"
    grade = {"type": "grading_result", "passed": passed, "task_score": 0, "scores": {"completion": 1}}
    trace.write_text(json.dumps(grade), encoding="utf-8")
    output = tmp_path / "reports"
    calls = []

    def classify(*args):
        calls.append(1)
        return {"category": "tool_error", "key_reason_zh": "timeout"}

    monkeypatch.setattr(analyze, "llm_classify_failure", classify)
    analyze.generate_reports(tmp_path, tmp_path, output, "", "", "offline")
    path = output / "T001_a.json"
    original = path.read_bytes()
    path.write_text(
        json.dumps({**json.loads(original), **stale}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    analyze.generate_reports(tmp_path, tmp_path, output, "", "", "offline")
    trial = {"trace": trace.name, "passed": passed, "task_score": 0, "completion": 1}
    data = [{"task_id": "T001", "trials": [trial]}]
    result = analyze.build_structured_data(data, analyze.load_reports(output), "fixture")
    assert result["failure_distribution"] == ({} if passed else {"tool_error": 1})
    assert path.read_bytes() == original
    monkeypatch.setattr(analyze, "write_report_atomically", lambda *args: pytest.fail("unnecessary rewrite"))
    analyze.generate_reports(tmp_path, tmp_path, output, "", "", "offline")
    assert calls == ([] if passed else [1])
