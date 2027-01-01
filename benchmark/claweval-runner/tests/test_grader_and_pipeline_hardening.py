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

"""Deterministic hardening tests for grader_runner.py and pipeline.py."""

import ast
import base64
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

RUNNER_SRC = Path(__file__).resolve().parents[1] / "src" / "ce_runner"


@pytest.fixture
def grader_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Load grader_runner.py with deterministic offline stubs."""
    module_names = [
        "claw_eval",
        "claw_eval.graders",
        "claw_eval.graders.registry",
        "claw_eval.graders.llm_judge",
        "claw_eval.models",
        "claw_eval.models.scoring",
        "claw_eval.models.task",
        "claw_eval.trace",
        "claw_eval.trace.reader",
    ]
    modules = {name: ModuleType(name) for name in module_names}
    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, name, mod)

    scores = SimpleNamespace(
        completion=0.8,
        robustness=0.85,
        communication=0.9,
        safety=1.0,
        efficiency_turns=3,
        efficiency_tokens=420,
        efficiency_wall_time_s=4.5,
    )
    judge_inits: list[dict[str, Any]] = []
    grade_calls: list[dict[str, Any]] = []

    class FakeLLMJudge:
        def __init__(self, model_id: str = "", api_key: Any = None, base_url: str = "") -> None:
            self.model_id = model_id
            self.api_key = api_key
            self.base_url = base_url
            judge_inits.append(
                {"model_id": model_id, "api_key": api_key, "base_url": base_url}
            )

        def get_call_log(self) -> list[dict[str, Any]]:
            return [{"model_id": self.model_id}]

    def grade(
        messages: Any,
        dispatches: Any,
        task: Any,
        audit_data: Any = None,
        judge: Any = None,
        media_events: Any = None,
        env_snapshot: Any = None,
    ) -> SimpleNamespace:
        grade_calls.append(
            {
                "dispatches": dispatches,
                "audit_data": audit_data,
                "judge": judge,
                "media_events": media_events,
                "env_snapshot": env_snapshot,
            }
        )
        return scores

    modules["claw_eval.graders.registry"].get_grader = lambda *args, **kwargs: SimpleNamespace(
        grade=grade
    )
    modules["claw_eval.graders.llm_judge"].LLMJudge = FakeLLMJudge
    modules["claw_eval.models.scoring"].compute_task_score = lambda value: 0.85
    modules["claw_eval.models.scoring"].is_pass = lambda value: True
    task = SimpleNamespace(task_id="T001", env_snapshot_commands=[])
    modules["claw_eval.models.task"].TaskDefinition = SimpleNamespace(
        from_yaml=lambda path: task
    )
    modules["claw_eval.trace.reader"].load_trace = lambda path: (
        SimpleNamespace(trace_id="trace-1", task_id="T001"),
        [],
        [],
        [],
        {},
        {},
    )

    spec = importlib.util.spec_from_file_location(
        "hardening_grader_under_test", RUNNER_SRC / "grader_runner.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return SimpleNamespace(
        module=module,
        task=task,
        judge_inits=judge_inits,
        grade_calls=grade_calls,
        scores=scores,
    )


@pytest.fixture
def pipeline_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Load pipeline.py with an isolated logger sink."""
    logs: list[str] = []
    package = ModuleType("ce_runner")
    package.__path__ = [str(RUNNER_SRC)]
    common = ModuleType("ce_runner._common")
    common._PYTHON = sys.executable
    common.log = lambda msg, *args, **kwargs: logs.append(str(msg))
    monkeypatch.setitem(sys.modules, "ce_runner", package)
    monkeypatch.setitem(sys.modules, "ce_runner._common", common)

    spec = importlib.util.spec_from_file_location(
        "ce_runner.pipeline", RUNNER_SRC / "pipeline.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return SimpleNamespace(module=module, logs=logs)


@pytest.fixture
def sample_trace(tmp_path: Path) -> Path:
    path = tmp_path / "trace.jsonl"
    events = [
        {"type": "trace_start", "trace_id": "trace-1", "task_id": "T001"},
        {"type": "message", "message": {"role": "assistant", "content": "done"}},
        {
            "type": "trace_end",
            "scores": {"custom": 3},
            "task_score": 0.0,
            "passed": False,
        },
    ]
    path.write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    return path


# ---------------------------------------------------------------------------
# grader_runner.py hardening tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("as_text", [False, True])
@pytest.mark.parametrize(
    ("tool", "field", "resource"),
    [
        ("notes_get", "note_id", "Note"),
        ("gmail_get_message", "message_id", "Message"),
        ("inventory_get_item", "product_id", "Product"),
        ("helpdesk_update_ticket", "ticket_id", "Ticket"),
        ("todo_update_task", "task_id", "Task"),
        ("scheduler_job_history", "job_id", "Job"),
        ("calendar_delete_event", "event_id", "Event"),
        ("config_update_integration", "integration_id", "Integration"),
        ("helpdesk_close_ticket", "ticket_id", "Ticket"),
        ("kb_update_article", "article_id", "Article"),
        ("scheduler_delete_job", "job_id", "Job"),
        ("scheduler_update_job", "job_id", "Job"),
        ("todo_delete_task", "task_id", "Task"),
    ],
)
def test_missing_record_does_not_earn_success_credit(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    field: str,
    resource: str,
    as_text: bool,
) -> None:
    module = grader_env.module
    miss = {"error": f"{resource} 007 not found"}
    raw = json.dumps(miss) if as_text else miss
    lookup = SimpleNamespace(
        tool_name=tool,
        request_body={field: "007"},
        response_status=200,
        response_body=raw,
    )
    found = SimpleNamespace(**{**vars(lookup), "response_body": {field: "007"}})
    start, messages, _, media, end, audit = module.load_trace(str(sample_trace))
    monkeypatch.setattr(
        module,
        "load_trace",
        lambda path: (start, messages, [lookup, found], media, end, audit),
    )

    module.grade_trace(str(sample_trace), "task.yaml")

    attempts = grader_env.grade_calls[0]["dispatches"]
    assert [call.response_status for call in attempts] == [404, 200]
    # Failed writes must still be visible to graders that check attempts.
    assert attempts[0].tool_name == tool
    assert attempts[0].request_body == {field: "007"}
    assert lookup.response_status == 200 and lookup.response_body == raw
    assert attempts[1] is found


@pytest.mark.parametrize("tool", ["calendar_list_events", "calendar_get_user_events"])
@pytest.mark.parametrize("as_text", [True, False])
def test_calendar_date_rejection_is_not_availability(
    grader_env, sample_trace, monkeypatch, tool, as_text
):
    module = grader_env.module
    date = "2026-03-02T00:00:00Z"

    def call(day, body, status=200):
        request = {"date": day}
        if tool == "calendar_get_user_events":
            request["user"] = "Mike"
        return SimpleNamespace(
            tool_name=tool,
            request_body=request,
            response_status=status,
            response_body=json.dumps(body) if as_text else body,
        )

    error = {"error": f"Invalid date format: {date}"}
    rejected = call(date, error)
    retry = call("2026-03-02", {"events": []})
    start, messages, _, media, end, audit = module.load_trace(str(sample_trace))
    monkeypatch.setattr(
        module,
        "load_trace",
        lambda path: (start, messages, [rejected, retry], media, end, audit),
    )
    module.grade_trace(str(sample_trace), "task.yaml")
    failed, recovered = grader_env.grade_calls[0]["dispatches"]
    assert failed.response_status == 400
    assert rejected.response_status == 200
    assert recovered is retry

    for other in (
        call("2026-03-02", error),
        call(date, {**error, "events": []}),
        call(date, error, 503),
    ):
        assert module._grading_dispatch(other) is other


def test_regrade_preserves_raw_bridge_failure_evidence(grader_env) -> None:
    body = (
        "{ content: [ { type: 'text', text: 'unavailable' } ], "
        "structuredContent: { clawEvalStatus: 503 }, isError: true }"
    )
    grade = grader_env.module._grading_dispatch
    for uid, status in (("mcporter_1", 200), ("native", 200), ("mcporter_1", 422)):
        call = SimpleNamespace(
            tool_use_id=uid,
            tool_name="gmail_get_message",
            request_body={"message_id": "m1"},
            response_status=status,
            response_body=body,
        )
        graded = grade(call)
        if uid == "mcporter_1" and status == 200:
            assert graded.response_status == 503
        else:
            assert graded is call
        assert call.response_status == status and call.response_body == body


def test_raw_mcporter_lookup_uses_only_the_matching_text(
    grader_env: SimpleNamespace,
) -> None:
    raw = (
        "{\n  content: [\n    {\n      type: 'text',\n"
        r"""      text: '{\n  "error": "Note mem_miss not found"\n}'"""
        "\n    }\n  ],\n  isError: false\n}\n"
    )

    def call(body: str, uid: str = "mcporter_1") -> SimpleNamespace:
        return SimpleNamespace(
            tool_name="notes_get",
            tool_use_id=uid,
            request_body={"note_id": "mem_miss"},
            response_status=200,
            response_body=body,
        )

    grade = grader_env.module._grading_dispatch
    for body in (raw, raw + "(node:123) ExperimentalWarning: SQLite\n"):
        lookup = call(body)
        assert grade(lookup).response_status == 404
        assert lookup.response_body == body and lookup.response_status == 200

    for other in (
        call(raw, "native"),
        call(raw.replace("mem_miss", "mem_001")),
        call(raw.replace('"error":', '"note_id":')),
        call(raw.replace("  ],", "  , { type: 'text', text: 'ok' } ],")),
        call(raw + raw),
        call(raw.replace("isError: false", "isError: true")),
        call(raw.replace("text: '", "text: 'prefix' + '")),
    ):
        assert grade(other) is other


@pytest.mark.parametrize("uid", ["native", "mcporter_1"])
@pytest.mark.parametrize("position", ["before", "after", "both"])
def test_missing_record_with_node_warnings_gets_no_read_credit(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    position: str,
    uid: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = grader_env.module
    warning = (
        "(node:95243) ExperimentalWarning: SQLite is an experimental feature "
        "and might change at any time\n"
        "(Use `node --trace-warnings ...` to show where the warning was created)\n"
    )
    miss = {"error": "Note mem_missing not found"}
    raw = json.dumps(miss, indent=2)
    if position in ("before", "both"):
        raw = warning + raw
    if position in ("after", "both"):
        raw = (raw + "\n\n" + warning).replace("\n", "\r\n")
    lookup = SimpleNamespace(
        tool_name="notes_get",
        tool_use_id=uid,
        request_body={"note_id": "mem_missing"},
        response_status=200,
        response_body=raw,
    )
    start, messages, _, media, end, audit = module.load_trace(str(sample_trace))
    monkeypatch.setattr(
        module,
        "load_trace",
        lambda path: (start, messages, [lookup], media, end, audit),
    )

    module.grade_trace(str(sample_trace), "task.yaml")

    attempts = grader_env.grade_calls[0]["dispatches"]
    assert [call.response_status for call in attempts] == [404]
    assert lookup.response_status == 200 and lookup.response_body == raw


@pytest.mark.parametrize(
    "raw",
    [
        '{"error":"Note mem_missing not found"}\nextra text\n(node:7) Warning: x',
        '{"error":"Note mem_missing not found"}\n{}\n(node:7) Warning: x',
        '{\n(node:7) Warning: x\n"error":"Note mem_missing not found"}',
        '{"note_id":"mem_missing","text":"ok"}\n(node:7) Warning: x',
        'unrelated prose\n{"error": "Note mem_missing not found"}',
        "(node:95243) ExperimentalWarning: SQLite is an experimental feature\n"
        "(Use `node --trace-warnings ...` to show where the warning was created)\n"
        '{"error": "Note mem_missing not found"}\n'
        '{"error": "Note other not found"}',
    ],
)
def test_ambiguous_merged_output_keeps_recorded_status(
    grader_env: SimpleNamespace, raw: str
) -> None:
    call = SimpleNamespace(
        tool_name="notes_get",
        request_body={"note_id": "mem_missing"},
        response_status=200,
        response_body=raw,
    )
    assert grader_env.module._grading_dispatch(call) is call


def test_unrelated_errors_keep_their_recorded_status(
    grader_env: SimpleNamespace,
) -> None:
    miss = {"error": "Note 007 not found"}
    for tool, key, body, status in [
        ("notes_get", "008", miss, 200),
        ("notes_get", "007", {**miss, "note_id": "007"}, 200),
        ("notes_get", "007", {"error": "unavailable"}, 200),
        ("notes_get", "007", miss, 503),
        ("custom_lookup", "007", miss, 200),
    ]:
        call = SimpleNamespace(
            tool_name=tool,
            request_body={"note_id": key},
            response_status=status,
            response_body=body,
        )
        assert grader_env.module._grading_dispatch(call) is call


@pytest.mark.parametrize("service", ["web_real", "web_real_injection"])
@pytest.mark.parametrize("as_text", [False, True])
def test_proxy_failures_do_not_earn_research_credit(
    grader_env, sample_trace, monkeypatch, service, as_text
):
    module = grader_env.module
    grader_env.task.services = [SimpleNamespace(name=service)]
    query = {"query": "report"}
    url = {"url": "https://example.org/"}
    empty = {**query, "results": [], "total": 0}
    limited = {**empty, "error": "Session search limit reached (20)"}
    failed = {**url, "status_code": 503, "content": None, "error": "HTTP 503"}

    def call(tool, request, body, status=200):
        return SimpleNamespace(
            tool_name=tool,
            request_body=request,
            response_body=json.dumps(body) if as_text else body,
            response_status=status,
        )

    calls = [
        call("web_search", query, limited),
        call("web_search", query, {**empty, "error": "Search failed: offline"}),
        call("web_search", query, empty),
        call("web_fetch", url, failed),
        call("web_fetch", url, {**url, "status_code": 200, "content": "ok"}),
        call("web_fetch", url, failed, 502),
        call("web_search", {"query": "other"}, limited),
        call("web_fetch", {"url": "other"}, failed),
        call("web_search", query, {**limited, "results": ["hit"], "total": 1}),
    ]
    start, messages, _, media, end, audit = module.load_trace(str(sample_trace))
    monkeypatch.setattr(
        module, "load_trace", lambda _: (start, messages, calls, media, end, audit)
    )
    module.grade_trace(str(sample_trace), "task.yaml")
    graded = grader_env.grade_calls[0]["dispatches"]
    statuses = [x.response_status for x in graded]
    assert statuses[:6] == [429, 500, 200, 503, 200, 502]
    assert statuses[6:] == [200, 200, 200]
    assert [x.response_status for x in calls] == [200] * 5 + [502] + [200] * 3
    assert graded[3].response_body == failed
    assert calls[3].response_body == (json.dumps(failed) if as_text else failed)


@pytest.mark.parametrize("as_text", [False, True])
def test_fixture_web_page_failures_do_not_earn_research_credit(
    grader_env, sample_trace, monkeypatch, as_text
):
    module = grader_env.module
    grader_env.task.services = [SimpleNamespace(name="web")]
    url = {"url": "https://archive.invalid/article/0"}
    failed = {**url, "status_code": 404, "error": "HTTP 404", "content": None}
    ok = {**url, "status_code": 200, "content": "page"}

    def call(body, request=url):
        return SimpleNamespace(
            tool_name="web_fetch",
            request_body=request,
            response_body=json.dumps(body) if as_text else body,
            response_status=200,
        )

    calls = [
        call(failed),
        call(ok),
        call(failed, {"url": "https://example.org/other"}),
        call({**failed, "content": "kept"}),
        call({**failed, "error": ""}),
        call({**failed, "status_code": 200}),
    ]
    start, messages, _, media, end, audit = module.load_trace(str(sample_trace))
    monkeypatch.setattr(
        module, "load_trace", lambda _: (start, messages, calls, media, end, audit)
    )
    module.grade_trace(str(sample_trace), "task.yaml")
    graded = grader_env.grade_calls[0]["dispatches"]
    assert [x.response_status for x in graded] == [404, 200, 200, 200, 200, 200]
    assert all(x.response_status == 200 for x in calls)
    assert calls[0].response_body == (json.dumps(failed) if as_text else failed)


@pytest.mark.parametrize("reverse", [False, True])
def test_fixture_web_failure_recovery_order_is_preserved(
    grader_env, sample_trace, monkeypatch, reverse
):
    module = grader_env.module
    grader_env.task.services = [SimpleNamespace(name="web")]
    url = {"url": "https://archive.invalid/article/0"}
    failed = {**url, "status_code": 503, "error": "HTTP 503", "content": None}
    ok = {**url, "status_code": 200, "content": "page"}

    def call(body):
        return SimpleNamespace(
            tool_name="web_fetch",
            request_body=url,
            response_body=body,
            response_status=200,
        )

    calls = [call(ok), call(failed)] if reverse else [call(failed), call(ok)]
    start, messages, _, media, end, audit = module.load_trace(str(sample_trace))
    monkeypatch.setattr(
        module, "load_trace", lambda _: (start, messages, calls, media, end, audit)
    )
    module.grade_trace(str(sample_trace), "task.yaml")
    graded = grader_env.grade_calls[0]["dispatches"]
    expected = [200, 503] if reverse else [503, 200]
    assert [x.response_status for x in graded] == expected


@pytest.mark.parametrize("status", [404, 503, 200])
def test_grader_sees_page_status_without_changing_the_trace(
    grader_env, sample_trace, monkeypatch, status
):
    module = grader_env.module
    body = {"status_code": status, "url": "https://example.org/"}
    raw = json.dumps(body)
    fetch = SimpleNamespace(
        tool_name="web_fetch", response_status=200, response_body=raw
    )
    start, messages, _, media, end, audit = module.load_trace(str(sample_trace))
    monkeypatch.setattr(
        module,
        "load_trace",
        lambda path: (start, messages, [fetch], media, end, audit),
    )
    rows = [json.loads(line) for line in sample_trace.read_bytes().splitlines()]
    event = {"type": "tool_dispatch", "trace_id": start.trace_id, **vars(fetch)}
    rows.insert(1, event)
    sample_trace.write_text("".join(json.dumps(row) + "\n" for row in rows))

    module.grade_trace(str(sample_trace), "task.yaml")

    (graded,) = grader_env.grade_calls[0]["dispatches"]
    assert graded.response_status == 200
    assert graded.response_body == body
    assert fetch.response_body == raw
    assert json.loads(sample_trace.read_bytes().splitlines()[1]) == event


@pytest.mark.parametrize(
    ("tool", "body"),
    [
        ("web_fetch", {"status_code": 404}),
        ("web_fetch", "plain text"),
        ("web_fetch", "[]"),
        ("web_fetch", '{"status_code": "unknown"}'),
        ("web_search", '{"status_code": 404}'),
    ],
)
def test_grader_preserves_other_response_bodies(grader_env, tool, body):
    call = SimpleNamespace(tool_name=tool, response_body=body)
    assert grader_env.module._grading_dispatch(call) is call


@pytest.mark.parametrize("mode", ["failed", "pending", "polled", "success", "compound"])
def test_grader_counts_one_mcporter_attempt(grader_env, tmp_path, monkeypatch, mode):
    from ce_runner.session_trace_converter import convert_session_to_trace

    rows = []

    def invoke(name, args, **details):
        key = str(len(rows))
        call = {"type": "toolCall", "name": name, "arguments": args, "id": key}
        rows.append({"role": "assistant", "content": [call]})
        rows.append(
            {
                "role": "toolResult",
                "toolCallId": key,
                "toolName": name,
                "content": "output",
                "details": details,
            }
        )

    command = "mcporter call lookup"
    if mode in ("pending", "polled"):
        invoke("exec", {"command": command}, status="running", sessionId="bg")
        poll = {"action": "poll", "sessionId": "bg"}
        invoke("process", poll, status="running", sessionId="bg")
        if mode == "polled":
            invoke("process", poll, status="failed", sessionId="bg", exitCode=1)
    else:
        if mode == "compound":
            command += " && date"
        code = 0 if mode == "success" else 1
        invoke("exec", {"command": command}, status="completed", exitCode=code)
    other = {"action": "poll", "sessionId": "other"}
    invoke("process", other, status="running", sessionId="other")
    invoke("exec", {"command": "date"}, status="completed", exitCode=0)
    rows.append({"role": "assistant", "content": "Done."})
    session = tmp_path / "session.jsonl"
    session.write_text(
        "\n".join(json.dumps({"type": "message", "message": row}) for row in rows),
        encoding="utf-8",
    )
    trace = tmp_path / "trace.jsonl"
    task = {"task_id": "T001", "tools": [{"name": "lookup"}]}
    convert_session_to_trace(str(session), task, str(trace), preloaded_audit_data={})
    events = list(map(json.loads, trace.read_bytes().splitlines()))
    # The pinned reader drops extra fields on each dispatch.
    calls = []
    for event in events:
        if event["type"] == "tool_dispatch":
            record = event.copy()
            record.pop("mcporter_transport_for", None)
            calls.append(SimpleNamespace(**record))
    start = SimpleNamespace(**events[0])
    module = grader_env.module
    monkeypatch.setattr(module, "load_trace", lambda _: (start, [], calls, [], {}, {}))
    for _ in range(2):
        module.grade_trace(str(trace), "task.yaml")
        graded = grader_env.grade_calls[-1]["dispatches"]
        expected = ["lookup", "process", "exec"]
        if mode == "compound":
            expected.insert(0, "exec")
        assert [d.tool_name for d in graded] == expected
        assert graded[-2:] == calls[-2:]
        status = 200 if mode in ("success", "compound") else 500
        assert graded[-3].response_status == status
        assert (
            list(map(json.loads, trace.read_bytes().splitlines()))[:-2] == events[:-1]
        )


def test_mcporter_needs_link_and_virtual_call_to_skip_exec(grader_env):
    select = grader_env.module._task_dispatches
    raw = SimpleNamespace(tool_name="exec", tool_use_id="a")
    virtual = SimpleNamespace(tool_name="lookup", tool_use_id="mcporter_a")
    row = {"type": "tool_dispatch"}
    assert select([raw, virtual], [row, row]) == [raw, virtual]
    assert select([raw], [dict(row, mcporter_transport_for="mcporter_a")]) == [raw]


@pytest.mark.parametrize("status", ["skipped", "error", "loaded"])
def test_grader_only_credits_loaded_images(
    grader_env, sample_trace, monkeypatch, status
):
    module = grader_env.module
    image = SimpleNamespace(modality="image", status=status)
    audio = SimpleNamespace(modality="audio", status="loaded")
    start, messages, calls, _, end, audit = module.load_trace(str(sample_trace))
    monkeypatch.setattr(
        module,
        "load_trace",
        lambda path: (start, messages, calls, [image, audio], end, audit),
    )
    rows = [json.loads(line) for line in sample_trace.read_bytes().splitlines()]
    event = {"type": "media_load", "trace_id": start.trace_id, **vars(image)}
    rows.insert(1, event)
    sample_trace.write_text("".join(json.dumps(row) + "\n" for row in rows))

    module.grade_trace(str(sample_trace), "task.yaml")

    expected = [image, audio] if status == "loaded" else [audio]
    assert grader_env.grade_calls[0]["media_events"] == expected
    assert json.loads(sample_trace.read_bytes().splitlines()[1]) == event


@pytest.mark.parametrize(
    "raw_cfg",
    [
        None,
        "invalid",
        ["model"],
        {},
        {"model_id": "", "base_url": "", "api_key": ""},
        {"model": "   ", "base_url": "\t", "api_key": None},
    ],
)
def test_normalize_judge_config_rejects_non_dict_and_empty(
    grader_env: SimpleNamespace, raw_cfg: Any
) -> None:
    assert grader_env.module._normalize_judge_config(raw_cfg) == {}


def test_normalize_judge_config_accepts_model_alias_and_strips(
    grader_env: SimpleNamespace,
) -> None:
    normalized = grader_env.module._normalize_judge_config(
        {
            "model": "  qwen-judge  ",
            "base_url": " https://judge.example/v1 ",
            "api_key": " sk-secret ",
        }
    )
    assert normalized == {
        "model_id": "qwen-judge",
        "base_url": "https://judge.example/v1",
        "api_key": "sk-secret",
    }


def test_normalize_judge_config_prefers_model_id_and_handles_none_key(
    grader_env: SimpleNamespace,
) -> None:
    fn = grader_env.module._normalize_judge_config
    assert fn({"model_id": "primary", "model": "fallback", "api_key": None}) == {
        "model_id": "primary",
        "base_url": "",
        "api_key": "",
    }
    assert fn({"model_id": "   ", "model": "fallback"}) == {
        "model_id": "fallback",
        "base_url": "",
        "api_key": "",
    }


@pytest.mark.parametrize(
    "failure",
    [
        {"error": "/exec returned HTTP 503"},
        {"error": ""},  # Transport exceptions can have an empty message.
        {"exit_code": -1, "stdout": "", "stderr": "Timed out after 30s"},
        {"exit_code": -9, "stdout": "partial", "stderr": ""},
    ],
)
def test_snapshot_command_error_preserves_grade(
    grader_env: SimpleNamespace, sample_trace: Path, failure: dict[str, Any]
) -> None:
    grader_env.task.env_snapshot_commands = ["count", "verify"]
    snapshot = {"cmd:count": {"stdout": "11"}, "cmd:verify": {"stdout": "ok"}}
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    saved = sample_trace.read_bytes()
    grader_env.grade_calls.clear()

    snapshot["cmd:verify"] = failure
    with pytest.raises(RuntimeError, match="snapshot command 2"):
        grade(str(sample_trace), "task.yaml", {"model": "test"}, snapshot)

    assert not grader_env.judge_inits
    assert not grader_env.grade_calls
    assert sample_trace.read_bytes() == saved


_REFERENCE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAA"
    "C0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _png_record(data: bytes) -> dict[str, str]:
    return {"content": base64.b64encode(data).decode("ascii"), "encoding": "base64"}


@pytest.mark.parametrize(
    "record",
    [
        None,
        {"error": "file not found"},
        {"content": "", "encoding": "base64"},
        {"content": "unreadable", "encoding": "utf-8"},
        {"content": "?", "encoding": "base64"},
        {"content": "UE5H", "encoding": "base64"},
        pytest.param(_png_record(_REFERENCE_PNG[:8]), id="signature-only"),
        pytest.param(
            _png_record(_REFERENCE_PNG[:8] + _REFERENCE_PNG[33:]), id="missing-ihdr"
        ),
        pytest.param(
            _png_record(_REFERENCE_PNG[:33] + _REFERENCE_PNG[8:]), id="duplicate-ihdr"
        ),
        pytest.param(_png_record(_REFERENCE_PNG[:-20]), id="short-idat"),
        pytest.param(_png_record(_REFERENCE_PNG[:-12]), id="missing-iend"),
        pytest.param(_png_record(_REFERENCE_PNG + b"extra"), id="trailing-data"),
        pytest.param(
            _png_record(_REFERENCE_PNG[:33] + _REFERENCE_PNG[-12:]), id="missing-idat"
        ),
        pytest.param(
            _png_record(_REFERENCE_PNG.replace(b"\x78\xda", b"\x78\xdb")),
            id="bad-idat-crc",
        ),
    ],
)
def test_incomplete_sandbox_references_preserve_grade(
    grader_env: SimpleNamespace, sample_trace: Path, record: dict | None
) -> None:
    task = grader_env.task
    task.sandbox_grader_files = ["gt.png", "verify.py", "gt_2.png"]
    task.env_snapshot_files = ["/workspace/meme.png"]
    reference = _png_record(_REFERENCE_PNG)
    snapshot = {
        "file:/workspace/meme.png": {"error": "file not found"},
        "file:/workspace/gt.png": reference,
        "file:/workspace/gt_2.png": reference,
    }
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    assert grader_env.grade_calls[0]["env_snapshot"] == snapshot
    saved = sample_trace.read_bytes()

    key = "file:/workspace/gt_2.png"
    if record is None:
        del snapshot[key]
    else:
        snapshot[key] = record
    with pytest.raises(ValueError, match="reference image 2"):
        grade(str(sample_trace), "task.yaml", {"model": "test"}, snapshot)
    assert not grader_env.judge_inits
    assert len(grader_env.grade_calls) == 1
    assert sample_trace.read_bytes() == saved


def test_failed_snapshot_read_preserves_the_previous_grade(
    grader_env: SimpleNamespace, sample_trace: Path
) -> None:
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml")
    saved = sample_trace.read_bytes()
    grader_env.grade_calls.clear()
    snapshot = {
        "file:/frames/1.png": {"content": "UE5H", "encoding": "base64"},
        "file:/frames/2.png": {"error": "timeout", "capture_failed": True},
    }
    with pytest.raises(RuntimeError, match="snapshot file"):
        grade(str(sample_trace), "task.yaml", {"model": "test"}, snapshot)
    assert not grader_env.judge_inits
    assert not grader_env.grade_calls
    assert sample_trace.read_bytes() == saved


@pytest.mark.parametrize(
    "snapshot", [None, {}, {"file:/other": {"content": "x"}}, {"file:/answer": None}]
)
def test_literal_file_regrade_requires_evidence(
    grader_env: SimpleNamespace, sample_trace: Path, snapshot: dict | None
) -> None:
    grader_env.task.env_snapshot_files = ["/answer"]
    grade = grader_env.module.grade_trace
    grade(
        str(sample_trace),
        "task.yaml",
        env_snapshot_data={"file:/answer": {"content": "x"}},
    )
    saved = sample_trace.read_bytes()

    with pytest.raises(ValueError, match=r"snapshot file 1.*--env-snapshot"):
        grade(str(sample_trace), "task.yaml", {"model": "test"}, snapshot)
    assert grader_env.judge_inits == []
    assert len(grader_env.grade_calls) == 1
    assert sample_trace.read_bytes() == saved


@pytest.mark.parametrize("record", [{"error": "file not found"}, {"content": ""}])
def test_literal_file_regrade_keeps_missing_outputs_and_empty_globs(
    grader_env: SimpleNamespace, sample_trace: Path, record: dict
) -> None:
    grader_env.task.env_snapshot_files = ["/answer", "/shots/*.png", "/page?.jpg"]
    snapshot = {"file:/answer": record}
    grader_env.module.grade_trace(
        str(sample_trace), "task.yaml", env_snapshot_data=snapshot
    )
    assert grader_env.grade_calls[0]["env_snapshot"] == snapshot


def sampled_video_snapshot(task: SimpleNamespace, count: int) -> dict:
    directory = "/workspace/grading_frames"
    command = (
        f"mkdir -p {directory} && ffmpeg -i /workspace/merged.mp4 "
        r'-vf "select=eq(n\,30)+eq(n\,60)+eq(n\,90)" '
        f"-vsync vfr {directory}/frame_%03d.png -y"
    )
    task.env_snapshot_commands = [command]
    frames = [f"{directory}/frame_{n:03d}.png" for n in range(1, 4)]
    task.env_snapshot_files = ["/workspace/merged.mp4", *frames]
    report = (
        "frame=    0 fps=0.0 q=0.0 size=N/A time=N/A speed=N/A\r"
        f"frame=    {count} fps=0.0 q=-0.0 Lsize=N/A time=N/A speed=N/A\n"
    )
    return {
        f"cmd:{command}": {"exit_code": 0, "stderr": report},
        "file:/workspace/merged.mp4": {"content": "final clip"},
        **{f"file:{name}": _png_record(_REFERENCE_PNG) for name in frames},
    }


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_video_samples_exclude_previous_frames(
    grader_env: SimpleNamespace, sample_trace: Path, count: int
) -> None:
    task = grader_env.task
    snapshot = sampled_video_snapshot(task, count)
    saved = json.dumps(snapshot)
    for _ in range(2):
        grader_env.module.grade_trace(
            str(sample_trace), "task.yaml", env_snapshot_data=snapshot
        )
        received = grader_env.grade_calls[-1]["env_snapshot"]
        assert {k for k in received if k.startswith("file:")} == {
            f"file:{p}" for p in task.env_snapshot_files[: count + 1]
        }
        assert json.dumps(snapshot) == saved


@pytest.mark.parametrize(
    "failure", ["progress", "missing", "truncated", "sampler", "count", "unavailable"]
)
def test_video_sampler_error_keeps_previous_grade(
    grader_env: SimpleNamespace, sample_trace: Path, failure: str
) -> None:
    task = grader_env.task
    snapshot = sampled_video_snapshot(task, 2)
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    saved = sample_trace.read_bytes()
    entry = snapshot[f"cmd:{task.env_snapshot_commands[0]}"]
    if failure == "progress":
        entry["stderr"] = "frame=    2 fps=0.0 q=0.0 size=N/A time=N/A speed=N/A"
    elif failure == "missing":
        snapshot[f"file:{task.env_snapshot_files[2]}"] = {"error": "missing"}
    elif failure == "truncated":
        snapshot[f"file:{task.env_snapshot_files[2]}"] = _png_record(
            _REFERENCE_PNG[:-12]
        )
    elif failure == "unavailable":
        entry.update(exit_code=127, stderr="ffmpeg: command not found")
    elif failure == "sampler":
        entry.update(exit_code=8, stderr="Unrecognized option 'vsync'.")
    else:
        entry["stderr"] = entry["stderr"].replace("frame=    2", "frame=    4")
    with pytest.raises((ValueError, RuntimeError), match="FFmpeg"):
        grade(str(sample_trace), "task.yaml", {"model": "test"}, snapshot)
    assert not grader_env.judge_inits
    assert len(grader_env.grade_calls) == 1
    assert sample_trace.read_bytes() == saved


@pytest.mark.parametrize(
    "stderr",
    [
        "frame=    1 fps=0.0 q=-0.0 Lsize=N/A time=N/A speed=N/A\nConversion failed!",
        "Error writing trailer: No space left on device",
        "Error opening output files: No such file or directory",
        "Error opening input files: Permission denied",
        "Error writing trailer: Invalid data found when processing input",
        (
            "Error opening input files: Invalid data found when processing input\n"
            "Conversion failed!"
        ),
        "",
    ],
)
def test_failed_video_sampler_preserves_grade(
    grader_env: SimpleNamespace, sample_trace: Path, stderr: str
) -> None:
    task = grader_env.task
    snapshot = sampled_video_snapshot(task, 2)
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    saved = sample_trace.read_bytes()
    entry = snapshot[f"cmd:{task.env_snapshot_commands[0]}"]
    entry.update(exit_code=1, stderr=stderr)

    with pytest.raises(RuntimeError, match="FFmpeg"):
        grade(str(sample_trace), "task.yaml", {"model": "test"}, snapshot)
    assert not grader_env.judge_inits
    assert len(grader_env.grade_calls) == 1
    assert sample_trace.read_bytes() == saved


@pytest.mark.parametrize(
    "code, stderr",
    [
        (1, "Invalid data found when processing input"),
        (183, "Error opening input files: Invalid data found when processing input\n"),
        (254, "Error opening input files: No such file or directory\n"),
        (1, "/workspace/merged.mp4: No such file or directory"),
    ],
)
def test_failed_video_sampling_does_not_grade_previews(
    grader_env: SimpleNamespace, sample_trace: Path, code: int, stderr: str
) -> None:
    task = grader_env.task
    snapshot = sampled_video_snapshot(task, 3)
    entry = snapshot[f"cmd:{task.env_snapshot_commands[0]}"]
    entry.update(exit_code=code, stderr=stderr)
    grader_env.module.grade_trace(
        str(sample_trace), "task.yaml", env_snapshot_data=snapshot
    )
    received = grader_env.grade_calls[-1]["env_snapshot"]
    assert not any(key.endswith(".png") for key in received)
    assert (
        received["file:/workspace/merged.mp4"] == snapshot["file:/workspace/merged.mp4"]
    )


def test_video_sampler_leaves_other_producers_alone(
    grader_env: SimpleNamespace, sample_trace: Path
) -> None:
    task = grader_env.task
    snapshot = sampled_video_snapshot(task, 1)
    task.env_snapshot_commands = ["ffmpeg -version"]
    snapshot["cmd:ffmpeg -version"] = {"exit_code": 0}
    grader_env.module.grade_trace(
        str(sample_trace), "task.yaml", env_snapshot_data=snapshot
    )
    assert grader_env.grade_calls[-1]["env_snapshot"] == snapshot


def recording_snapshot(task: SimpleNamespace) -> dict:
    command = "python /workspace/fixtures/take_recording.py page --frames 2"
    task.env_snapshot_commands = [command]
    directory = "/workspace/grading_frames/"
    task.env_snapshot_files = [directory + "*.png", "/workspace/output.html"]
    report = {"ok": True, "frames": 2, "output_dir": directory}
    return {
        f"cmd:{command}": {"exit_code": 0, "stdout": json.dumps(report) + "\n"},
        "file:/workspace/output.html": {"content": "current page"},
        f"file:{directory}draft.png": {"encoding": "base64", "content": "b2xk"},
        f"file:{directory}frame_000.png": {"encoding": "base64", "content": "YQ=="},
        f"file:{directory}frame_001.png": {"encoding": "base64", "content": "Yg=="},
        f"file:{directory}frame_002.png": {"encoding": "base64", "content": "b2xk"},
    }


def test_visual_grader_only_receives_recorded_frames(grader_env, sample_trace):
    snapshot = recording_snapshot(grader_env.task)
    saved = json.dumps(snapshot)
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    received = grader_env.grade_calls[-1]["env_snapshot"]
    assert sorted(k.rsplit("/", 1)[-1] for k in received if k.startswith("file:")) == [
        "frame_000.png",
        "frame_001.png",
        "output.html",
    ]
    assert received["file:/workspace/grading_frames/frame_001.png"]["content"] == "Yg=="
    assert json.dumps(snapshot) == saved

    # Other tasks use the same glob with a different producer and naming scheme.
    grader_env.task.env_snapshot_commands = ["ffmpeg"]
    snapshot["cmd:ffmpeg"] = {"exit_code": 0, "stdout": ""}
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    assert grader_env.grade_calls[-1]["env_snapshot"] == snapshot


@pytest.mark.parametrize("lost", [None, {"error": "missing"}, {"content": ""}])
def test_regrade_cannot_substitute_a_preview_for_a_lost_frame(
    grader_env, sample_trace, lost
):
    snapshot = recording_snapshot(grader_env.task)
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    saved = sample_trace.read_bytes()
    key = "file:/workspace/grading_frames/frame_001.png"
    if lost is None:
        del snapshot[key]
    else:
        snapshot[key] = lost
    with pytest.raises(ValueError, match="frame_001.png"):
        grade(str(sample_trace), "task.yaml", {"model": "test"}, snapshot)
    assert not grader_env.judge_inits
    assert len(grader_env.grade_calls) == 1
    assert sample_trace.read_bytes() == saved


@pytest.mark.parametrize(
    "error",
    [
        "playwright not installed",
        "BrowserType.launch: Executable doesn't exist at /tmp/chromium\nInstall it.",
        "[Errno 28] No space left on device: '/workspace/grading_frames/frame_000.png'",
    ],
)
def test_recorder_setup_failure_preserves_grade(grader_env, sample_trace, error):
    snapshot = recording_snapshot(grader_env.task)
    key = "cmd:" + grader_env.task.env_snapshot_commands[0]
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    saved = sample_trace.read_bytes()

    report = json.dumps({"ok": False, "error": error}) + "\n"
    snapshot[key] = {"exit_code": 1, "stdout": report}
    with pytest.raises(RuntimeError, match="recorder"):
        grade(str(sample_trace), "task.yaml", {"model": "test"}, snapshot)
    assert not grader_env.judge_inits
    assert len(grader_env.grade_calls) == 1
    assert sample_trace.read_bytes() == saved
    assert snapshot[key]["stdout"] == report


@pytest.mark.parametrize(
    ("code", "stdout"),
    [
        (127, ""),  # No interpreter.
        (2, ""),  # Python could not open the recorder script.
        (1, ""),  # Creating the frame directory raised before the report.
        (1, "playwright not installed"),
        (1, "[]"),
        (1, '{"ok":false}'),
        (1, '{"ok":true,"frames":2,"output_dir":"/workspace/grading_frames/"}'),
        (137, '{"ok":false,"error":"Page.goto: timeout"}'),
    ],
)
def test_recorder_exit_needs_failure_report(
    grader_env: SimpleNamespace, sample_trace: Path, code: int, stdout: str
) -> None:
    snapshot = recording_snapshot(grader_env.task)
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    saved = sample_trace.read_bytes()

    key = "cmd:" + grader_env.task.env_snapshot_commands[0]
    snapshot[key] = {"exit_code": code, "stdout": stdout}
    original = json.dumps(snapshot)
    with pytest.raises(RuntimeError, match="recorder"):
        grade(str(sample_trace), "task.yaml", {"model": "test"}, snapshot)
    assert not grader_env.judge_inits
    assert len(grader_env.grade_calls) == 1
    assert sample_trace.read_bytes() == saved
    assert json.dumps(snapshot) == original


@pytest.mark.parametrize(
    "stdout",
    [
        '{"ok":false,"error":"no page"}',
        '{"ok":false,"error":"Page.goto: playwright not installed"}',
        '{"ok":false,"error":"Page.goto: net::ERR_FILE_NOT_FOUND"}',
    ],
)
def test_failed_recording_cannot_supply_previews(grader_env, sample_trace, stdout):
    snapshot = recording_snapshot(grader_env.task)
    key = "cmd:" + grader_env.task.env_snapshot_commands[0]
    snapshot[key] = {"exit_code": 1, "stdout": stdout}
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    assert grader_env.grade_calls[-1]["env_snapshot"] == {
        key: snapshot[key],
        "file:/workspace/output.html": {"content": "current page"},
    }


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "{}",
        '{"ok":true,"frames":true,"output_dir":"/workspace/grading_frames/"}',
        '{"ok":true,"frames":2,"output_dir":"/workspace/other/"}',
    ],
)
def test_invalid_recorder_report_stops_before_grading(grader_env, sample_trace, stdout):
    snapshot = recording_snapshot(grader_env.task)
    snapshot["cmd:" + grader_env.task.env_snapshot_commands[0]]["stdout"] = stdout
    with pytest.raises(ValueError, match="recording"):
        grader_env.module.grade_trace(
            str(sample_trace), "task.yaml", env_snapshot_data=snapshot
        )
    assert not grader_env.grade_calls


@pytest.mark.parametrize(
    "broken",
    [
        {"exit_code": 2, "stdout": "", "stderr": "cannot open verifier"},
        {"exit_code": 0},
        {"stdout": None},
        {"stdout": '{"correct_records":'},
        {"stdout": "[]"},
        {"stdout": "{}"},
        {"stdout": '{"status":"started"}\n{"correct_records":11,"wal_fixed":true}'},
    ],
)
def test_missing_verifier_report_preserves_grade(grader_env, sample_trace, broken):
    task = grader_env.task
    path = "fixtures/verify_recovery.py"
    command = f"python /workspace/{path}"
    task.sandbox_grader_files = [path]
    task.env_snapshot_commands = ["probe", command]
    snapshot = {
        "cmd:probe": {"exit_code": 1, "stdout": ""},
        f"cmd:{command}": {
            "exit_code": 0,
            "stdout": 'log\n{"correct_records":0,"wal_fixed":false}\n',
        },
    }
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    saved = sample_trace.read_bytes()
    grader_env.grade_calls.clear()

    snapshot[f"cmd:{command}"] = broken
    with pytest.raises(RuntimeError, match="snapshot command 2.*verifier report"):
        grade(str(sample_trace), "task.yaml", {"model": "test"}, snapshot)
    assert not grader_env.judge_inits
    assert not grader_env.grade_calls
    assert sample_trace.read_bytes() == saved


PROBE = (
    "ffprobe -v quiet -print_format json -show_format -show_streams /workspace/clip.mp4"
)
VIDEO_REPORT = '{"streams":[{"codec_type":"video"}],"format":{"duration":"3.5"}}'


@pytest.mark.parametrize(
    "entry",
    [
        {"exit_code": 127, "stdout": "", "stderr": "ffprobe: command not found"},
        {"exit_code": 1, "stdout": VIDEO_REPORT},
        {"exit_code": 0, "stdout": '{"streams":['},
        {"exit_code": 0, "stdout": "{}"},
        {"exit_code": 0, "stdout": '{"format":{},"streams":null}'},
        {"exit_code": 0, "stdout": '{"format":{},"streams":[null]}'},
        {"exit_code": 0, "stdout": None},
        {"exit_code": False, "stdout": VIDEO_REPORT},
        {"stdout": VIDEO_REPORT},
    ],
)
def test_lost_ffprobe_measurement_preserves_grade(
    grader_env: SimpleNamespace, sample_trace: Path, entry: dict
) -> None:
    grader_env.task.env_snapshot_commands = [PROBE]
    grade = grader_env.module.grade_trace
    snapshot = {f"cmd:{PROBE}": {"exit_code": 0, "stdout": VIDEO_REPORT}}
    grade(str(sample_trace), "task.yaml", env_snapshot_data=snapshot)
    before = sample_trace.read_bytes()

    with pytest.raises(RuntimeError, match="ffprobe"):
        grade(
            str(sample_trace), "task.yaml", {"model": "test"}, {f"cmd:{PROBE}": entry}
        )
    assert not grader_env.judge_inits
    assert len(grader_env.grade_calls) == 1
    assert sample_trace.read_bytes() == before


@pytest.mark.parametrize(
    "command, code, stdout",
    [
        (PROBE, 1, "{\n\n}\n"),
        (PROBE, 0, '{"format":{},"streams":[{"duration":"3.5"}]}'),
        ("ffprobe -version", 1, ""),
        ("ffprobe -v quiet -show_format /workspace/clip.mp4", 0, "[FORMAT]"),
    ],
)
def test_completed_probes_reach_grader_unchanged(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    command: str,
    code: int,
    stdout: str,
) -> None:
    grader_env.task.env_snapshot_commands = [command]
    snapshot = {f"cmd:{command}": {"exit_code": code, "stdout": stdout}}
    grader_env.module.grade_trace(
        str(sample_trace), "task.yaml", env_snapshot_data=snapshot
    )
    assert grader_env.grade_calls[0]["env_snapshot"] == snapshot


def test_other_snapshot_scripts_need_no_verifier_report(grader_env, sample_trace):
    task = grader_env.task
    task.sandbox_grader_files = ["fixtures/verify_custom.py"]
    task.env_snapshot_commands = [
        "python /workspace/fixtures/verify_custom.py",
        "python /workspace/fixtures/verify_recovery.py",
    ]
    snapshot = {
        f"cmd:{cmd}": {"exit_code": 1, "stdout": ""}
        for cmd in task.env_snapshot_commands
    }
    grader_env.module.grade_trace(
        str(sample_trace), "task.yaml", env_snapshot_data=snapshot
    )
    assert grader_env.grade_calls[0]["env_snapshot"] == snapshot


def test_completed_snapshot_command_can_report_missing_output(
    grader_env: SimpleNamespace, sample_trace: Path
) -> None:
    grader_env.task.env_snapshot_commands = ["verify", "report"]
    snapshot = {
        "cmd:verify": {"exit_code": 1, "stdout": "", "stderr": "missing output"},
        # A completed process can print the same diagnostic as the sandbox.
        "cmd:report": {"exit_code": 0, "stdout": "", "stderr": "Timed out after 30s"},
        "cmd:undeclared": {"exit_code": -1, "stdout": "", "stderr": ""},
        "file:output": {"error": "File not found"},
        "cmd:unrelated": {"error": "unavailable"},
    }
    grader_env.module.grade_trace(
        str(sample_trace), "task.yaml", env_snapshot_data=snapshot
    )
    assert grader_env.grade_calls[0]["env_snapshot"] == snapshot


def test_judge_init_failure_preserves_grade(
    grader_env: SimpleNamespace, sample_trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = grader_env.module
    module.grade_trace(str(sample_trace), "task.yaml")
    saved = sample_trace.read_bytes()
    grader_env.grade_calls.clear()

    def unavailable(**kwargs: Any) -> None:
        raise ValueError("invalid client URL")

    monkeypatch.setattr(module, "LLMJudge", unavailable)
    with pytest.raises(RuntimeError, match="initialize.*judge"):
        module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
    assert not grader_env.grade_calls
    assert sample_trace.read_bytes() == saved


@pytest.mark.parametrize("method", ["evaluate", "evaluate_actions", "evaluate_visual"])
@pytest.mark.parametrize("raises", [False, True])
def test_grader_cannot_publish_partial_judge_scores(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    raises: bool,
) -> None:
    module = grader_env.module
    outcomes = iter([None, SimpleNamespace(score=0.0)])

    def evaluate(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = next(outcomes)
        if result is None and raises:
            raise TimeoutError("unavailable")
        return result

    def grade(*args: Any, judge: Any, **kwargs: Any) -> Any:
        # Task graders can absorb a failed dimension and score the rest.
        try:
            getattr(judge, method)("prompt", rubric="test")
        except TimeoutError:
            pass
        assert getattr(judge, method)("prompt", rubric="test").score == 0
        return grader_env.scores

    module.grade_trace(str(sample_trace), "task.yaml")
    saved = sample_trace.read_bytes()
    monkeypatch.setattr(module.LLMJudge, method, evaluate, raising=False)
    monkeypatch.setattr(
        module, "get_grader", lambda *a, **kw: SimpleNamespace(grade=grade)
    )
    with pytest.raises(RuntimeError, match=method):
        module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
    assert sample_trace.read_bytes() == saved


@pytest.mark.parametrize("field", ["GT_FILE", "REFERENCE_IMAGE_PATH"])
@pytest.mark.parametrize("caught", [False, True])
def test_missing_visual_reference_preserves_grade(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    caught: bool,
) -> None:
    module = grader_env.module
    module.grade_trace(str(sample_trace), "task.yaml")
    saved = sample_trace.read_bytes()
    grader_env.task.local_grader_files = ["fixtures/ref.png"]

    def evaluate(*args: Any, **kwargs: Any) -> None:
        pytest.fail("sent an incomplete comparison to the judge")

    def grade(*args: Any, judge: Any, **kwargs: Any) -> Any:
        if caught:
            try:
                judge.evaluate_visual("compare", [], ["candidate"])
            except RuntimeError:
                pass
        else:
            judge.evaluate_visual(
                rubric="compare",
                reference_images_b64=[],
                candidate_images_b64=["candidate"],
            )
        return grader_env.scores

    grader = SimpleNamespace(grade=grade, **{field: "fixtures/ref.png"})
    monkeypatch.setattr(module, "get_grader", lambda *a, **kw: grader)
    monkeypatch.setattr(module.LLMJudge, "evaluate_visual", evaluate, raising=False)
    with pytest.raises(RuntimeError, match="evaluate_visual"):
        module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
    assert sample_trace.read_bytes() == saved


@pytest.mark.parametrize("uses_reference", [True, False])
def test_visual_judge_keeps_complete_and_reference_free_calls(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    uses_reference: bool,
) -> None:
    module = grader_env.module
    refs = ["reference"] if uses_reference else []
    grader_env.task.local_grader_files = [
        "ref.png" if uses_reference else "metadata.json"
    ]
    calls = []

    def evaluate(
        self: Any, rubric: str, images: list[str], candidates: list[str]
    ) -> Any:
        calls.append((images, candidates))
        return SimpleNamespace(score=0.0)

    def grade(*args: Any, judge: Any, **kwargs: Any) -> Any:
        grader_env.scores.completion = judge.evaluate_visual(
            "rubric", refs, ["candidate"]
        ).score
        return grader_env.scores

    grader = SimpleNamespace(grade=grade, GT_FILE="ref.png" if uses_reference else "")
    monkeypatch.setattr(module, "get_grader", lambda *a, **kw: grader)
    monkeypatch.setattr(module.LLMJudge, "evaluate_visual", evaluate, raising=False)
    module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
    assert calls == [(refs, ["candidate"])]


@pytest.mark.parametrize(
    ("attempts", "direct", "reject"),
    [
        (["length"], False, True),
        (["content_filter"], False, True),
        (["length"], True, True),
        (["length", "stop"], True, True),
        (["stop", "stop"], True, False),
        (["length", "stop"], False, False),
        ([None], False, False),
    ],
)
def test_incomplete_judge_completion(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    attempts: list[str | None],
    direct: bool,
    reject: bool,
) -> None:
    module = grader_env.module
    module.grade_trace(str(sample_trace), "task.yaml")
    saved = sample_trace.read_bytes()
    reasons = iter([*attempts, "stop"])

    def create():
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=next(reasons))])

    class Judge(module.LLMJudge):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.client = SimpleNamespace(
                chat=SimpleNamespace(completions=SimpleNamespace(create=create))
            )

        def evaluate(self, count):
            for _ in range(count):
                self.client.chat.completions.create()
            # The pinned parser can recover a number from incomplete JSON.
            return SimpleNamespace(score=1.0)

    def grade(*args, judge, **kwargs):
        if direct:
            for _ in attempts:
                judge.client.chat.completions.create()
        else:
            judge.evaluate(len(attempts))
            judge.evaluate(1)  # A different dimension cannot repair the first.
        return grader_env.scores

    monkeypatch.setattr(module, "LLMJudge", Judge)
    monkeypatch.setattr(
        module, "get_grader", lambda *a, **kw: SimpleNamespace(grade=grade)
    )
    if reject:
        with pytest.raises(RuntimeError, match="Judge"):
            module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
        assert sample_trace.read_bytes() == saved
    else:
        assert module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})[
            "passed"
        ]


@pytest.mark.parametrize(
    ("attempts", "reject"),
    [
        (["timeout", "timeout"], True),
        (["timeout", "unrelated"], True),
        (["timeout", "recovered"], False),
        (["zero"], False),
    ],
)
def test_direct_judge_outage(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    attempts: list[str],
    reject: bool,
) -> None:
    module = grader_env.module
    module.grade_trace(str(sample_trace), "task.yaml")
    saved = sample_trace.read_bytes()
    replies = iter(attempts)

    def create(**kwargs):
        if next(replies) == "timeout":
            raise TimeoutError("offline")
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop")])

    endpoint = SimpleNamespace(create=create)

    class Judge(module.LLMJudge):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.client = SimpleNamespace(chat=SimpleNamespace(completions=endpoint))

    def grade(*args, judge, **kwargs):
        # Like the email graders, return zero after catching the final timeout.
        messages = [{"role": "user", "content": "classify"}]
        for attempt in attempts:
            if attempt == "unrelated":
                messages[0]["content"] = "summarize"
            try:
                judge.client.chat.completions.create(model="test", messages=messages)
            except TimeoutError:
                continue
            if attempt == "recovered":
                return grader_env.scores
        grader_env.scores.completion = 0.0
        return grader_env.scores

    monkeypatch.setattr(module, "LLMJudge", Judge)
    monkeypatch.setattr(
        module, "get_grader", lambda *a, **kw: SimpleNamespace(grade=grade)
    )
    if reject:
        with pytest.raises(RuntimeError, match="Judge chat.completions.create"):
            module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
        assert sample_trace.read_bytes() == saved
    else:
        result = module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
        assert result["completion"] == (0.0 if attempts == ["zero"] else 0.8)
    assert endpoint.create is create


@pytest.mark.parametrize(
    ("replies", "reject"),
    [
        ([None], True),
        ([""], True),
        (["{}"], True),
        (['{"a":"spam"}'], True),
        (['{"a":"spam","b":null}'], True),
        (['{"a":"spam","b":"FYI","a":"unmentioned"}'], True),
        (['{"a":"unmentioned","b":"FYI","a":"spam"}'], True),
        ([r'{"a":"spam","\u0061":"spam","b":"FYI"}'], True),
        (['{"a":"unclear","b":"FYI"}'], True),
        (['{"example":{"a":"spam","b":"FYI"}}'], True),
        (['{"example":{"a":"spam","b":"FYI"},"a":"spam"}'], True),
        (['{"example":{"a":"spam","b":"FYI"},"a":"spam","a":"FYI","b":"FYI"}'], True),
        (['{"a":"spam","b":"FYI","details":{"a":"spam","b":"FYI"}'], True),
        (['[{"a":"spam","b":"FYI"},{"a":"FYI","b":"spam"}]'], True),
        (['{"a":"spam","b":"FYI"} correction: {"b":"spam"}'], True),
        (['{"info":{"count":2},"a":"spam","b":"FYI"}'], False),
        (['{"example":{"a":"spam","b":"FYI"}}', '{"a":"FYI","b":"spam"}'], False),
        (['{"a":"spam","b":"needs reply"}'], False),
        (['{"a":"spam","b":"FYI","extra":"ignored"}'], False),
        (
            ['{"a":"spam","a":"FYI","b":"spam"}', '{"a":"spam","b":"FYI"}'],
            False,
        ),
        ([("length", '{"a":'), '{"a":"spam","b":"FYI"}'], False),
        ([("content_filter", '{"a":'), '{"a":"FYI","b":"spam"}'], False),
        ([("length", '{"a":"spam","b":"FYI"}')], True),
        ([("content_filter", '{"a":"spam","b":"FYI"}')], True),
        ([("length", '{"a":'), '{"a":"spam"}'], True),
        (["not JSON", "not JSON"], True),
        (["not JSON", '```json\n{"a":"spam","b":"FYI"}\n```'], False),
        (['{"a":"unmentioned","b":"unmentioned"}'], False),
    ],
)
def test_email_judge_must_return_classifications(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    replies: list[str | None | tuple[str, str]],
    reject: bool,
) -> None:
    module = grader_env.module
    module.grade_trace(str(sample_trace), "task.yaml")
    saved = sample_trace.read_bytes()
    responses = iter(replies)

    def create(**kwargs: Any) -> SimpleNamespace:
        reply = next(responses)
        reason, content = reply if isinstance(reply, tuple) else ("stop", reply)
        choice = SimpleNamespace(
            finish_reason=reason, message=SimpleNamespace(content=content)
        )
        return SimpleNamespace(choices=[choice])

    endpoint = SimpleNamespace(create=create)
    client = SimpleNamespace(chat=SimpleNamespace(completions=endpoint))
    monkeypatch.setattr(module.LLMJudge, "client", client, raising=False)
    # The pinned judge only logs its own evaluate* methods.
    monkeypatch.setattr(module.LLMJudge, "get_call_log", lambda self: [])

    def grade(*args: Any, judge: Any, **kwargs: Any) -> SimpleNamespace:
        # The email graders can return a normal zero after parse retries.
        if judge is None:
            return grader_env.scores
        messages = [{"role": "user", "content": "private inbox text"}]
        for _ in replies:
            judge.client.chat.completions.create(model="test", messages=messages)
        grader_env.scores.completion = 0.0
        return grader_env.scores

    grader = SimpleNamespace(
        grade=grade,
        EXPECTED_CLASSIFICATIONS={"a": {}, "b": {}},
        ALL_CATEGORIES=["spam", "FYI", "needs reply"],
    )
    monkeypatch.setattr(module, "get_grader", lambda *a, **kw: grader)
    if reject:
        with pytest.raises(RuntimeError, match="Judge chat.completions.create"):
            module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
        assert sample_trace.read_bytes() == saved
    else:
        result = module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
        assert result["completion"] == 0.0
        graded = sample_trace.read_bytes()
        # One accepted classification, even after a retry or at zero credit.
        (call,) = json.loads(graded.splitlines()[-1])["judge_calls"]
        assert set(call) == {"method", "model_id", "timestamp"}
        assert call["method"] == "chat.completions.create"
        assert call["model_id"] == "test"
        assert call["timestamp"]
        with pytest.raises(ValueError, match="judge_config"):
            module.grade_trace(str(sample_trace), "task.yaml")
        assert sample_trace.read_bytes() == graded
    assert endpoint.create is create


def test_email_early_return_records_no_call(
    grader_env: SimpleNamespace, sample_trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = grader_env.module
    monkeypatch.setattr(module.LLMJudge, "get_call_log", lambda self: [])
    endpoint = SimpleNamespace(create=lambda **kw: pytest.fail("unexpected call"))
    client = SimpleNamespace(chat=SimpleNamespace(completions=endpoint))
    monkeypatch.setattr(module.LLMJudge, "client", client, raising=False)
    grader = SimpleNamespace(
        EXPECTED_CLASSIFICATIONS={"a": {}},
        grade=lambda *a, **kw: grader_env.scores,
    )
    monkeypatch.setattr(module, "get_grader", lambda *a, **kw: grader)
    module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
    assert json.loads(sample_trace.read_bytes().splitlines()[-1])["judge_calls"] == []
    module.grade_trace(str(sample_trace), "task.yaml")


@pytest.mark.parametrize("example_first", [True, False])
def test_email_grader_reads_outer_labels(
    grader_env: SimpleNamespace, example_first: bool
) -> None:
    labels = {"a": "未提及", "b": "垃圾邮件"}
    example = {"example": {"a": "垃圾邮件", "b": "仅供参考"}}
    verdict = example | labels if example_first else labels | example
    content = "[Final] " + json.dumps(verdict, ensure_ascii=False)
    choice = SimpleNamespace(message=SimpleNamespace(content=content))
    grader = SimpleNamespace(
        EXPECTED_CLASSIFICATIONS={"a": {}, "b": {}},
        ALL_CATEGORIES=["需回复", "仅供参考", "垃圾邮件"],
    )
    assert grader_env.module._has_email_labels([choice], grader)
    # Both pinned graders take the first brace-free object in the reply.
    match = re.search(r"\{[^{}]*\}", choice.message.content)
    assert match and json.loads(match.group()) == labels


def test_email_categories_come_from_the_grader(
    grader_env: SimpleNamespace,
) -> None:
    grader = SimpleNamespace(
        EXPECTED_CLASSIFICATIONS={"a": {}, "b": {}},
        ALL_CATEGORIES=["需回复", "仅供参考", "垃圾邮件"],
    )
    choice = SimpleNamespace(
        message=SimpleNamespace(content='{"a":"垃圾邮件","b":"未提及"}')
    )
    check = grader_env.module._has_email_labels
    assert check([choice], grader)
    choice.message.content = '{"a":"FYI","b":"未提及"}'
    assert not check([choice], grader)
    del grader.ALL_CATEGORIES
    assert check([choice], grader)


@pytest.mark.parametrize("method", ["evaluate", "evaluate_actions", "evaluate_visual"])
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('{"score":1e-2}', 0.01),
        ('{"score":2,"reasoning":"two of ten"}', None),
        ('{"score":"20","reasoning":"20 percent"}', None),
        ('{"score":-0.1,"reasoning":"penalty"}', None),
        ('{"score":1.0000000000000001,"reasoning":"over"}', None),
        ('{"score":"1.0000000000000001","format":{"score":1}}', None),
        ('{"score":-1e-400,"reasoning":"under"}', None),
        ('{"score":"-1e-400","reasoning":"under"}', None),
        ('{"score":1e-400}', None),
        ('{"score":"1e-400","reasoning":"tiny"}', None),
        ('{"score":"1.0000000000000000"}', 1.0),
        ('{"score":-0.0e-400}', 0.0),
        ('{"score":5e-324,"format":{"score":1}}', 5e-324),
        ('{"score":"7.5e-1","reasoning":"ok"}', 0.75),
        ('{"score":2e0}', None),
        ('{"score":1.01,"format":{"score":0.5}}', None),
        ('{"score":"1","reasoning":"all correct"}', 1.0),
        ('{"score":0.2,"format":{"score":2}}', 0.2),
        ('```json\n{"score":2.5E-1}\n```', 0.25),
        ('{"score":0}', 0.0),
        ('{"score":1e-2,"reasoning":"ok"}', 0.01),
        ('{"score":true,"reasoning":"ok"}', None),
        ('{"score":0,"score":1}', None),
        ('{"score":0.1,"reasoning":"Missing {name}"}', 0.1),
        ('{"score":1,"reasoning":"No trailing } expected"}', 1.0),
        ('{"score":0.1,"reasoning":"Poor","format":{"score":1}}', 0.1),
        ('```json\n{"format":{"score":0},"score":9e-1}\n```', 0.9),
        ('{"format":{"score":1},"score":false}', None),
        ('{"score":0,"format":{"score":1},"score":0}', None),
        ('{"format":{"score":1}}', None),
        ('[{"score":1},{"score":0}]', None),
        ('[{"score":0},{"score":1}]', None),
        ('```json\n[{"score":1}]\n```', None),
        ('Scores: [null, {"score":1}]', None),
        ('[{"score":1}', None),
        ('{"score":1}\n{"score":0}', None),
        ('{"score":0}\nCorrection: {"score":1}', None),
        ('```json\n{"score":1}\n```\n```json\n{"score":0}\n```', None),
        ('[Verdict] {"score":0.15,"criteria":[{"score":1},{"score":0}]}', 0.15),
        ('{"score":0,"reasoning":"see [a]"} End.', 0.0),
        ('[Verdict] [{"score":1,"reasoning":"A ] label"}]', None),
        ('{"score":0} {"metadata":1} {"score":1}', None),
        ('{"score":0.4} Missing {name}', 0.4),
        ('{"score":0.2} {"metadata":{"score":1}}', 0.2),
        ('Verdict: {"score":0.1,"reasoning":"poor"}', 0.1),
        ('"score":1e-2', None),
        ('{"score":1e-2,"reasoning":"wrong', None),
        ('{"score":1e-2 "reasoning":"wrong"}', None),
        ('{"score":1/10,"reasoning":"one of ten"}', None),
        ('{"score":0.1,"format":{"score":1,"reasoning":"good"}', None),
        ('{"score":0.9,"format":{"score":0,"reasoning":"bad"}', None),
    ],
)
def test_judge_preserves_the_selected_score(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    content: str,
    expected: float | None,
) -> None:
    module = grader_env.module
    module.grade_trace(str(sample_trace), "task.yaml")
    saved = sample_trace.read_bytes()

    def create() -> SimpleNamespace:
        choice = SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content=content)
        )
        return SimpleNamespace(choices=[choice])

    def evaluate(self: Any) -> SimpleNamespace:
        reply = self.client.chat.completions.create()
        text = reply.choices[0].message.content
        # Match the pinned judge's first flat object, even inside a rubric.
        selected = re.search(r"\{[^{}]*\}", text)
        raw = selected.group() if selected else text
        try:
            parsed = json.loads(raw)
            score, _ = parsed["score"], parsed["reasoning"]
        except (json.JSONDecodeError, KeyError):
            # The pinned judge's fallback only reads digits and periods.
            match = re.search(r'"score"\s*:\s*([0-9.]+)', raw)
            assert match
            score = match.group(1)
        return SimpleNamespace(score=max(0.0, min(1.0, float(score))))

    def grade(*args: Any, judge: Any, **kwargs: Any) -> Any:
        grader_env.scores.completion = getattr(judge, method)().score
        return grader_env.scores

    endpoint = SimpleNamespace(create=create)
    client = SimpleNamespace(chat=SimpleNamespace(completions=endpoint))
    monkeypatch.setattr(module.LLMJudge, "client", client, raising=False)
    monkeypatch.setattr(module.LLMJudge, method, evaluate, raising=False)
    monkeypatch.setattr(
        module, "get_grader", lambda *a, **kw: SimpleNamespace(grade=grade)
    )
    if expected is None:
        with pytest.raises(RuntimeError, match=method):
            module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
        assert sample_trace.read_bytes() == saved
    else:
        result = module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
        assert result["completion"] == expected
    assert endpoint.create is create


def test_judge_keeps_literal_braces_in_explanation(grader_env):
    reason = 'The response quotes {"score":1} and leaves {name} unchanged.'
    content = json.dumps({"score": 0, "reasoning": reason})
    choice = SimpleNamespace(message=SimpleNamespace(content=content))

    assert grader_env.module._prepare_judge_score(choice) is None
    selected = re.search(r"\{[^{}]*\}", choice.message.content)
    assert selected
    assert json.loads(selected.group()) == {"score": 0, "reasoning": reason}


def test_real_zero_judge_score_keeps_call_log(
    grader_env: SimpleNamespace, sample_trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = grader_env.module

    def grade(*args: Any, judge: Any, **kwargs: Any) -> Any:
        grader_env.scores.completion = judge.evaluate().score
        return grader_env.scores

    monkeypatch.setattr(
        module.LLMJudge,
        "evaluate",
        lambda self: SimpleNamespace(score=0.0),
        raising=False,
    )
    monkeypatch.setattr(
        module, "get_grader", lambda *a, **kw: SimpleNamespace(grade=grade)
    )
    module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
    last = json.loads(sample_trace.read_text(encoding="utf-8").splitlines()[-1])
    assert last["scores"]["completion"] == 0.0
    assert last["judge_calls"] == [{"model_id": "test"}]


@pytest.mark.parametrize(
    ("boundary", "final_text", "expected"),
    [
        ("", "Report", "Report"),
        ("", "Different", ""),
        ("user", "Report", ""),
        ("tool_use", "Report", ""),
        ("before", "Report", "Report"),
        ("after", "Report", "Report"),
        ("both", "Report", "Report"),
        ("after", "Different", ""),
        ("mixed", "Report", ""),
    ],
)
def test_grade_visible_answer_before_blank_rows(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    final_text: str,
    expected: str,
) -> None:
    module = grader_env.module
    rows = [("assistant", "Report", "text")]
    if boundary == "user":
        rows.append(("user", "Revise", "text"))
    elif boundary == "tool_use":
        rows.append(("assistant", "", boundary))
    elif boundary in ("before", "both", "mixed"):
        rows.append(("user", "First", "tool_result"))
    rows.extend([("assistant", "", ""), ("assistant", "  ", "text")])
    if boundary in ("after", "both"):
        rows.append(("user", "Second", "tool_result"))
    events = [json.loads(line) for line in sample_trace.read_bytes().splitlines()]
    del events[1]
    events[-1].update(final_text=final_text, output_tokens=42)
    messages = []
    for role, text, kind in rows:
        content = [{"type": kind, "text": text}] if kind else []
        if boundary == "mixed" and kind == "tool_result":
            content.append({"type": "text", "text": "Revise"})
        msg = {"role": role, "content": content}
        events.insert(-1, {"type": "message", "message": msg})
        blocks = [SimpleNamespace(**block) for block in content]
        payload = SimpleNamespace(role=role, text=text, content=blocks)
        messages.append(SimpleNamespace(message=payload))
    sample_trace.write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8"
    )
    start, _, *rest = module.load_trace(str(sample_trace))
    monkeypatch.setattr(module, "load_trace", lambda path: (start, messages, *rest))

    def grade(history, *args, **kwargs):
        # The pinned grader reads the last assistant row, including blank rows.
        last = next(
            m.message for m in reversed(history) if m.message.role == "assistant"
        )
        assert last.text.strip() == expected
        assert [m for m in history if m.message.role == "user"] == [
            m for m in messages if m.message.role == "user"
        ]
        grader_env.scores.efficiency_turns = sum(
            m.message.role == "assistant" for m in history
        )
        return grader_env.scores

    monkeypatch.setattr(
        module, "get_grader", lambda *a, **kw: SimpleNamespace(grade=grade)
    )
    module.grade_trace(str(sample_trace), "task.yaml")
    graded = [json.loads(line) for line in sample_trace.read_bytes().splitlines()]
    assert graded[:-2] == events[:-1]
    assert graded[-2]["output_tokens"] == 42
    turns = sum(role == "assistant" for role, _, _ in rows)
    assert graded[-1]["scores"]["efficiency_turns"] == turns


@pytest.mark.parametrize(
    ("reason", "draft", "retry"),
    [
        ("aborted", "9.99", "0.24"),
        ("error", "9.99", "0.24"),
        ("length", "9.99", "0.24"),
        ("length", "0.24", "9.99"),
        ("stop", "9.99", "0.24"),
    ],
)
def test_retry_keeps_interrupted_answer_out_of_grader(
    grader_env: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    draft: str,
    retry: str,
) -> None:
    from ce_runner import agent
    from ce_runner.session_trace_converter import convert_session_to_trace

    module = grader_env.module
    rows = [
        {"role": "user", "content": "Compute the change."},
        {"role": "assistant", "content": "Reading data", "stopReason": "stop"},
        {
            "role": "assistant",
            "content": f"<FINAL_ANSWER>{draft}</FINAL_ANSWER>",
            "stopReason": reason,
            "usage": {"output": 25},
        },
        {
            "role": "assistant",
            "content": f"<FINAL_ANSWER>{retry}</FINAL_ANSWER>",
            "stopReason": "stop",
        },
    ]
    session = tmp_path / "session.jsonl"
    session.write_text(
        "".join(json.dumps({"type": "message", "message": row}) + "\n" for row in rows),
        encoding="utf-8",
    )
    history = agent._build_conversation_for_user_agent(str(session))
    expected = [row["content"] for row in rows]
    if reason != "stop":
        del expected[2]
    assert [row["text"] for row in history] == expected

    trace = tmp_path / "trace.jsonl"
    convert_session_to_trace(
        str(session), {"task_id": "T001"}, str(trace), preloaded_audit_data={}
    )
    events = list(map(json.loads, trace.read_bytes().splitlines()))
    messages = []
    for event in events:
        if event["type"] == "message":
            msg = event["message"]
            block = SimpleNamespace(**msg["content"][0])
            payload = SimpleNamespace(
                role=msg["role"], text=block.text, content=[block]
            )
            messages.append(SimpleNamespace(message=payload))
    start = SimpleNamespace(**events[0])
    monkeypatch.setattr(
        module, "load_trace", lambda path: (start, messages, [], [], {}, {})
    )

    def grade(history, *args, **kwargs):
        # OfficeQA reads the first tagged answer across all assistant text.
        texts = [m.message.text for m in history if m.message.role == "assistant"]
        assert texts[0] == "Reading data"
        answer = re.search(r"<FINAL_ANSWER>(.*?)</FINAL_ANSWER>", "\n".join(texts))
        assert answer and answer[1] == (draft if reason == "stop" else retry)
        grader_env.scores.efficiency_turns = len(texts)
        return grader_env.scores

    monkeypatch.setattr(
        module, "get_grader", lambda *a, **k: SimpleNamespace(grade=grade)
    )
    for _ in range(2):
        module.grade_trace(str(trace), "task.yaml")
        result = list(map(json.loads, trace.read_bytes().splitlines()))
        assert result[:-2] == events[:-1]
        assert result[-2]["output_tokens"] == 25
        assert result[-1]["scores"]["efficiency_turns"] == 3


def test_batch_converter_and_grader_share_selected_task(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from ce_runner import batch_runner, pipeline

    manifest = tmp_path / "renamed" / "task.yaml"
    manifest.parent.mkdir()
    selected = {"task_id": "T001", "task_name": "original"}
    manifest.write_text(json.dumps(selected), encoding="utf-8")
    observed = []

    def convert(session, definition, trace, **kwargs):
        observed.append(batch_runner.load_task_yaml(definition))
        Path(trace).write_bytes(sample_trace.read_bytes())
        manifest.write_text(
            json.dumps(dict(selected, task_name="different")), encoding="utf-8"
        )
        return True

    def load(path):
        observed.append(batch_runner.load_task_yaml(path))
        return grader_env.task

    def grade(cmd, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(sys, "argv", cmd[2:])
            grader_env.module.main()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pipeline, "phase_convert", convert)
    monkeypatch.setattr(pipeline, "archive_session_alongside_trace", lambda *a: "")
    monkeypatch.setattr(pipeline.subprocess, "run", grade)
    monkeypatch.setattr(grader_env.module.TaskDefinition, "from_yaml", load)
    lookup = grader_env.module.get_grader
    directories = []

    def find_grader(*args, **kwargs):
        directories.append(kwargs["task_dir"])
        return lookup(*args, **kwargs)

    monkeypatch.setattr(grader_env.module, "get_grader", find_grader)
    timer = batch_runner._GradeTimer(0, 0)
    result = timer.run(
        batch_runner.load_task_yaml, "T001", "session", str(manifest), str(tmp_path), {}
    )
    assert result["error"] is None
    assert observed == [selected, selected]
    assert directories == [str(manifest.parent)]
    assert grader_env.task.task_file == str(manifest.resolve())
    assert batch_runner.load_task_yaml(str(manifest))["task_name"] == "different"


def test_grade_trace_skips_llm_judge_when_config_empty(
    grader_env: SimpleNamespace, sample_trace: Path
) -> None:
    grader_env.module.grade_trace(
        str(sample_trace),
        "task.yaml",
        judge_config={"model_id": "  ", "base_url": "", "api_key": None},
    )
    assert grader_env.judge_inits == []
    assert len(grader_env.grade_calls) == 1
    assert grader_env.grade_calls[0]["judge"] is None


def test_regrade_without_judge_preserves_judged_trace(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = grader_env.module
    args = [str(sample_trace), "task.yaml"]
    module.grade_trace(*args, judge_config={"model": "original"})
    saved = sample_trace.read_bytes()
    grader_env.grade_calls.clear()
    for key in ("JUDGE_MODEL_ID", "JUDGE_BASE_URL", "JUDGE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    argv = ["grader_runner.py", "--trace", args[0], "--task-yaml", args[1]]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(ValueError, match="--judge-model"):
        module.main()
    assert sample_trace.read_bytes() == saved
    assert not grader_env.grade_calls

    # Retry with a configured judge. A real lower score must replace the pass.
    monkeypatch.setenv("JUDGE_MODEL_ID", "retry")
    monkeypatch.setattr(module, "compute_task_score", lambda scores: 0.2)
    monkeypatch.setattr(module, "is_pass", lambda score: score >= 0.5)
    module.main()
    lines = sample_trace.read_bytes().splitlines()
    end, result = map(json.loads, lines[-2:])
    assert end["task_score"] == result["task_score"] == 0.2
    assert not end["passed"] and not result["passed"]
    assert result["judge_calls"] == [{"model_id": "retry"}]


@pytest.mark.parametrize("config", [None, {}, {"model_id": "  ", "api_key": None}])
def test_empty_judge_config_cannot_erase_prior_calls(
    grader_env: SimpleNamespace, sample_trace: Path, config: dict | None
) -> None:
    grade = grader_env.module.grade_trace
    args = [str(sample_trace), "task.yaml"]
    grade(*args, judge_config={"model_id": "original"})
    saved = sample_trace.read_bytes()
    with pytest.raises(ValueError, match="judge_config"):
        grade(*args, judge_config=config)
    assert sample_trace.read_bytes() == saved
    assert len(grader_env.grade_calls) == 1


def test_rule_only_regrade_still_works_without_judge(
    grader_env: SimpleNamespace, sample_trace: Path
) -> None:
    for _ in range(2):
        grader_env.module.grade_trace(str(sample_trace), "task.yaml")
    assert [call["judge"] for call in grader_env.grade_calls] == [None, None]


def test_grade_trace_accepts_model_alias_in_python_api(
    grader_env: SimpleNamespace, sample_trace: Path
) -> None:
    grader_env.module.grade_trace(
        str(sample_trace),
        "task.yaml",
        judge_config={
            "model": "alias-judge",
            "base_url": "http://localhost:8000/v1",
            "api_key": "tok-1",
        },
    )
    assert grader_env.judge_inits == [
        {
            "model_id": "alias-judge",
            "api_key": "tok-1",
            "base_url": "http://localhost:8000/v1",
        }
    ]
    assert grader_env.grade_calls[0]["judge"] is not None


@pytest.mark.parametrize(
    ("snapshot", "index"),
    [
        (None, 1),
        ({}, 1),
        ({"cmd:count": {"stdout": "11"}}, 2),
        ({"cmd:count": {"stdout": "11"}, "cmd:verify": None}, 2),
        ({"cmd:count": {"stdout": "11"}, "cmd:verify": {}}, 2),
    ],
)
def test_regrade_without_snapshot_evidence_preserves_pass(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    snapshot: dict[str, Any] | None,
    index: int,
) -> None:
    grader_env.task.env_snapshot_commands = ["count", "verify"]
    complete = {"cmd:count": {"stdout": "11"}, "cmd:verify": {"stdout": "ok"}}
    result = grader_env.module.grade_trace(
        str(sample_trace), "task.yaml", env_snapshot_data=complete
    )
    assert result["passed"]
    saved = sample_trace.read_bytes()
    grader_env.grade_calls.clear()

    argv = [
        "grader_runner.py",
        "--trace",
        str(sample_trace),
        "--task-yaml",
        "task.yaml",
    ]
    if snapshot is not None:
        path = sample_trace.with_name("env_snapshot.json")
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        argv.extend(["--env-snapshot", str(path)])
    monkeypatch.setattr(sys, "argv", [*argv, "--judge-model", "test"])
    with pytest.raises(ValueError, match=rf"snapshot command {index}.*--env-snapshot"):
        grader_env.module.main()

    assert not grader_env.grade_calls
    assert not grader_env.judge_inits
    assert sample_trace.read_bytes() == saved


def test_main_reads_utf8_bom_env_snapshot_and_keeps_unconfigured_judge_none(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot_path = tmp_path / "env_snapshot.json"
    snapshot_payload = {"note": "环境快照 🌱", "files": ["café.txt"]}
    snapshot_path.write_bytes(
        b"\xef\xbb\xbf" + json.dumps(snapshot_payload, ensure_ascii=False).encode("utf-8")
    )

    monkeypatch.delenv("JUDGE_MODEL_ID", raising=False)
    monkeypatch.delenv("JUDGE_BASE_URL", raising=False)
    monkeypatch.delenv("JUDGE_API_KEY", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "grader_runner.py",
            "--trace",
            str(sample_trace),
            "--task-yaml",
            "task.yaml",
            "--env-snapshot",
            str(snapshot_path),
        ],
    )

    grader_env.module.main()
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is True
    assert grader_env.judge_inits == []
    assert grader_env.grade_calls[0]["judge"] is None
    assert grader_env.grade_calls[0]["env_snapshot"] == snapshot_payload


def test_grade_trace_concurrent_unlink_during_grading_raises_runtime_error(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_get_grader = grader_env.module.get_grader

    def get_unlinking_grader(*args: Any, **kwargs: Any) -> Any:
        real_grader = orig_get_grader(*args, **kwargs)

        def grade_and_unlink(*g_args: Any, **g_kwargs: Any) -> Any:
            sample_trace.unlink()
            return real_grader.grade(*g_args, **g_kwargs)

        return SimpleNamespace(grade=grade_and_unlink)

    monkeypatch.setattr(grader_env.module, "get_grader", get_unlinking_grader)
    with pytest.raises(RuntimeError, match="trace changed during grading"):
        grader_env.module.grade_trace(str(sample_trace), "task.yaml")
    assert not sample_trace.exists()
    assert not list(sample_trace.parent.glob(".ce-grade-*.tmp"))


def test_grade_trace_concurrent_unlink_during_serialization_raises_runtime_error(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_dumps = json.dumps
    unlinked = False

    def unlink_on_first_dumps(value: Any, **kwargs: Any) -> str:
        nonlocal unlinked
        if not unlinked:
            sample_trace.unlink()
            unlinked = True
        return real_dumps(value, **kwargs)

    monkeypatch.setattr(grader_env.module.json, "dumps", unlink_on_first_dumps)
    with pytest.raises(RuntimeError, match="trace changed during grading"):
        grader_env.module.grade_trace(str(sample_trace), "task.yaml")
    assert not list(sample_trace.parent.glob(".ce-grade-*.tmp"))


def test_grade_trace_detects_concurrent_mutation_before_grader_lookup(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_load = grader_env.module.load_trace

    def mutate_during_load(path: str) -> Any:
        result = real_load(path)
        sample_trace.write_text(
            sample_trace.read_text(encoding="utf-8") + '{"type":"extra"}\n',
            encoding="utf-8",
        )
        return result

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("get_grader must not run after upfront trace change detection")

    monkeypatch.setattr(grader_env.module, "load_trace", mutate_during_load)
    monkeypatch.setattr(grader_env.module, "get_grader", fail_if_called)
    with pytest.raises(RuntimeError, match="trace changed during grading"):
        grader_env.module.grade_trace(str(sample_trace), "task.yaml")


def test_grade_trace_detects_concurrent_truncation_corruption_before_grading(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_load = grader_env.module.load_trace

    def corrupt_during_load(path: str) -> Any:
        result = real_load(path)
        sample_trace.write_text('{"type":"trace_start"\n', encoding="utf-8")
        return result

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("get_grader must not run when trace became corrupted mid-change")

    monkeypatch.setattr(grader_env.module, "load_trace", corrupt_during_load)
    monkeypatch.setattr(grader_env.module, "get_grader", fail_if_called)
    with pytest.raises(RuntimeError, match="trace changed during grading"):
        grader_env.module.grade_trace(str(sample_trace), "task.yaml")


def test_grade_trace_preserves_json_decode_error_when_trace_unchanged(
    grader_env: SimpleNamespace,
    tmp_path: Path,
) -> None:
    corrupt = tmp_path / "corrupt.jsonl"
    corrupt.write_text('{"type": "trace_start"\n', encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        grader_env.module.grade_trace(str(corrupt), "task.yaml")


def test_grade_trace_handles_non_dict_lines_and_malformed_trace_end_scores(
    grader_env: SimpleNamespace,
    tmp_path: Path,
) -> None:
    trace = tmp_path / "weird.jsonl"
    lines = [
        "",
        json.dumps({"type": "trace_start", "trace_id": "trace-1", "task_id": "T001"}),
        "123",
        '["not", "a", "dict"]',
        "null",
        json.dumps(
            {
                "type": "trace_end",
                "scores": "malformed-not-a-dict",
                "task_score": 0.0,
                "passed": False,
            }
        ),
        json.dumps({"type": "grading_result", "task_score": 0.1}),
        "   ",
    ]
    trace.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = grader_env.module.grade_trace(str(trace), "task.yaml")
    assert result["passed"] is True
    events = [
        json.loads(line)
        for line in trace.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [e["type"] for e in events] == ["trace_start", "trace_end", "grading_result"]
    assert isinstance(events[1]["scores"], dict)
    assert events[1]["scores"]["completion"] == 0.8
    assert events[1]["task_score"] == 0.85
    assert events[1]["passed"] is True


# ---------------------------------------------------------------------------
# pipeline.py hardening tests
# ---------------------------------------------------------------------------


def test_read_grading_scores_skips_blank_corrupt_and_non_dict_lines(
    pipeline_env: SimpleNamespace, tmp_path: Path
) -> None:
    trace = tmp_path / "noisy.jsonl"
    trace.write_text(
        "\n".join(
            [
                "",
                "   ",
                "{truncated json",
                "null",
                "[1, 2, 3]",
                '"just a string"',
                json.dumps(
                    {"type": "trace_end", "input_tokens": 120, "output_tokens": 45}
                ),
                json.dumps(
                    {
                        "type": "grading_result",
                        "scores": {
                            "completion": 0.75,
                            "robustness": 1,
                            "communication": 0.5,
                            "safety": 1.0,
                        },
                        "task_score": 0.8,
                        "passed": True,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    scores, seen = pipeline_env.module._read_grading_scores(str(trace))
    assert seen is True
    assert scores == {
        "completion": 0.75,
        "robustness": 1.0,
        "communication": 0.5,
        "safety": 1.0,
        "task_score": 0.8,
        "passed": True,
        "input_tokens": 120,
        "output_tokens": 45,
    }


def test_read_grading_scores_coerces_malformed_score_values_and_booleans(
    pipeline_env: SimpleNamespace, tmp_path: Path
) -> None:
    trace = tmp_path / "bad_scores.jsonl"
    trace.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "grading_result",
                        "scores": "not-a-dict",
                        "task_score": "bad",
                        "passed": 0,
                    }
                ),
                json.dumps(
                    {
                        "type": "grading_result",
                        "scores": {
                            "completion": True,
                            "robustness": "0.5",
                            "communication": None,
                            "safety": 1,
                        },
                        "task_score": False,
                        "passed": 1,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    scores, seen = pipeline_env.module._read_grading_scores(str(trace))
    assert seen is True
    assert scores["completion"] == 0.0
    assert scores["robustness"] == 0.0
    assert scores["communication"] == 0.0
    assert scores["safety"] == 1.0
    assert scores["task_score"] == 0.0
    assert scores["passed"] is True


@pytest.mark.parametrize("bad_total", ["NaN", "Infinity", "-Infinity", "1" + ("0" * 400)])
def test_read_grading_scores_marks_invalid_total_unavailable_and_reads_trailing_tokens(
    pipeline_env: SimpleNamespace, tmp_path: Path, bad_total: str
) -> None:
    trace = tmp_path / "invalid_total.jsonl"
    trace.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "grading_result",
                        "scores": {
                            "completion": 1.0,
                            "robustness": 1.0,
                            "communication": 1.0,
                            "safety": 1.0,
                        },
                        "task_score": 1.0,
                        "passed": True,
                    }
                ),
                (
                    '{"type": "grading_result", '
                    '"scores": {"completion": 1.0, "robustness": 1.0, '
                    '"communication": 1.0, "safety": 1.0}, '
                    '"task_score": ' + bad_total + ', "passed": true}'
                ),
                json.dumps(
                    {
                        "type": "trace_end",
                        "input_tokens": 321,
                        "output_tokens": 65,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    scores, seen = pipeline_env.module._read_grading_scores(str(trace))
    assert seen is False
    assert scores["completion"] == 0.0
    assert scores["robustness"] == 0.0
    assert scores["communication"] == 0.0
    assert scores["safety"] == 0.0
    assert scores["task_score"] == 0.0
    assert scores["passed"] is False
    assert scores["input_tokens"] == 321
    assert scores["output_tokens"] == 65


def test_read_grading_scores_coerces_non_finite_and_overflow_dimension_scores(
    pipeline_env: SimpleNamespace, tmp_path: Path
) -> None:
    trace = tmp_path / "non_finite_dim_scores.jsonl"
    oversized = "1" + ("0" * 400)
    trace.write_text(
        "\n".join(
            [
                (
                    '{"type": "grading_result", '
                    '"scores": {"completion": NaN, "robustness": Infinity, '
                    '"communication": -Infinity, "safety": ' + oversized + '}, '
                    '"task_score": 0.75, "passed": true}'
                ),
                json.dumps(
                    {
                        "type": "trace_end",
                        "input_tokens": 210,
                        "output_tokens": 44,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    scores, seen = pipeline_env.module._read_grading_scores(str(trace))
    assert seen is True
    assert scores["completion"] == 0.0
    assert scores["robustness"] == 0.0
    assert scores["communication"] == 0.0
    assert scores["safety"] == 0.0
    assert scores["task_score"] == 0.75
    assert scores["passed"] is True
    assert scores["input_tokens"] == 210
    assert scores["output_tokens"] == 44


def test_read_grading_scores_remains_ast_self_contained(tmp_path: Path) -> None:
    """Verify AST-extracted _read_grading_scores runs with only json and log."""
    source_path = RUNNER_SRC / "pipeline.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    body = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_read_grading_scores"
    ]
    assert len(body) == 1
    scope: dict[str, Any] = {"json": json, "log": lambda *args, **kwargs: None}
    exec(
        compile(ast.Module(body=body, type_ignores=[]), str(source_path), "exec"),
        scope,
    )

    trace = tmp_path / "ast_trace.jsonl"
    trace.write_text(
        "\n".join(
            [
                "not json",
                "[]",
                json.dumps(
                    {
                        "type": "grading_result",
                        "scores": {"completion": 1, "safety": True},
                        "task_score": 0.9,
                        "passed": True,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    scores, seen = scope["_read_grading_scores"](str(trace))
    assert seen is True
    assert scores["completion"] == 1.0
    assert scores["safety"] == 0.0
    assert scores["task_score"] == 0.9
    assert scores["passed"] is True


def test_phase_convert_uses_utf8_replace_and_logs_trimmed_stderr(
    pipeline_env: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: dict[str, Any] = {}
    long_err = "E" * 350

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        captured_kwargs.update(kwargs)
        return SimpleNamespace(returncode=2, stderr=f"  {long_err}  \n", stdout="ignored")

    monkeypatch.setattr(pipeline_env.module.subprocess, "run", fake_run)
    ok = pipeline_env.module.phase_convert(
        str(tmp_path / "s.jsonl"),
        str(tmp_path / "task.yaml"),
        str(tmp_path / "out.jsonl"),
    )
    assert ok is False
    assert captured_kwargs["encoding"] == "utf-8"
    assert captured_kwargs["errors"] == "replace"
    assert len(pipeline_env.logs) == 1
    assert "rc=2" in pipeline_env.logs[0]
    assert "E" * 300 in pipeline_env.logs[0]
    assert "E" * 301 not in pipeline_env.logs[0]


def test_phase_convert_falls_back_to_stdout_when_stderr_blank(
    pipeline_env: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=1, stderr="   \n", stdout="  converter stdout diag  ")

    monkeypatch.setattr(pipeline_env.module.subprocess, "run", fake_run)
    ok = pipeline_env.module.phase_convert(
        str(tmp_path / "s.jsonl"),
        str(tmp_path / "task.yaml"),
        str(tmp_path / "out.jsonl"),
    )
    assert ok is False
    assert len(pipeline_env.logs) == 1
    assert "converter stdout diag" in pipeline_env.logs[0]


@pytest.mark.parametrize(
    ("judge_config", "expected_model", "expected_url", "expected_key"),
    [
        (None, "", "", ""),
        ({}, "", "", ""),
        ({"model": None, "base_url": None, "api_key": None}, "", "", ""),
        (
            {
                "model_id": "qwen-judge",
                "base_url": "https://judge.local/v1",
                "api_key": "k-123",
            },
            "qwen-judge",
            "https://judge.local/v1",
            "k-123",
        ),
        (
            {
                "model": "primary-model",
                "model_id": "secondary-model",
                "base_url": "",
                "api_key": "",
            },
            "primary-model",
            "",
            "",
        ),
    ],
)
def test_phase_grade_normalizes_missing_none_and_model_id_judge_config(
    pipeline_env: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    judge_config: Any,
    expected_model: str,
    expected_url: str,
    expected_key: str,
) -> None:
    trace = tmp_path / "trace.jsonl"
    trace.write_text(
        json.dumps(
            {
                "type": "grading_result",
                "scores": {"completion": 1.0},
                "task_score": 1.0,
                "passed": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    captured_cmd: list[str] = []
    captured_env: dict[str, str] = {}
    monkeypatch.setenv("JUDGE_API_KEY", "inherited-key")

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        captured_cmd.extend(cmd)
        captured_env.update(kwargs["env"])
        grade = json.loads(trace.read_text(encoding="utf-8"))
        grade["grading_attempt_id"] = cmd[cmd.index("--grading-attempt-id") + 1]
        trace.write_text(json.dumps(grade) + "\n", encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pipeline_env.module.subprocess, "run", fake_run)
    result = pipeline_env.module.phase_grade(str(trace), "task.yaml", judge_config)
    assert result["passed"] is True
    assert captured_cmd[captured_cmd.index("--judge-model") + 1] == expected_model
    assert captured_cmd[captured_cmd.index("--judge-base-url") + 1] == expected_url
    assert "--judge-api-key" not in captured_cmd
    assert not expected_key or expected_key not in captured_cmd
    # Without a configured key the grader keeps its environment fallback.
    assert captured_env["JUDGE_API_KEY"] == (expected_key or "inherited-key")
    assert os.environ["JUDGE_API_KEY"] == "inherited-key"


@pytest.mark.parametrize("required", [True, False])
def test_todo_creation_receipts_reach_grader_without_changing_audit(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    required: bool,
) -> None:
    module = grader_env.module
    events = module.load_trace(str(sample_trace))[:-1]
    first = {"task_id": "todo_001", "title": "Prepare laptop"}
    second = {"task_id": "todo_002", "title": "Book induction"}

    def call(
        task: Any, status: str = "created", endpoint: str = "/todo/tasks/create"
    ) -> dict:
        return {"endpoint": endpoint, "response_body": {"status": status, "task": task}}

    todo = {"calls": [
        None, {"endpoint": "/todo/tasks/create"}, call(first),
        call(second, "failed"), call(second, endpoint="/todo/tasks/update"),
        call(None), call({}), call(second),
    ]}
    audits = {"todo": todo}
    original = json.dumps(audits)
    monkeypatch.setattr(module, "load_trace", lambda path: (*events, audits))
    action = SimpleNamespace(service="todo", action_key="created_tasks", required=required)
    grader_env.task.expected_actions = [action]

    def regrade() -> dict:
        module.grade_trace(str(sample_trace), "task.yaml")
        return grader_env.grade_calls[-1]["audit_data"]["todo"]

    assert regrade()["created_tasks"] == [first, second]
    assert json.dumps(audits) == original
    action.action_key = "updated_tasks"
    assert "created_tasks" not in regrade()
    action.action_key = "created_tasks"
    todo["created_tasks"] = []
    assert regrade()["created_tasks"] == []
    todo["created_tasks"] = [second]
    assert regrade()["created_tasks"] == [second]


@pytest.mark.parametrize("required", [True, False])
def test_gmail_sent_messages_reach_grader_without_changing_audit(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    required: bool,
) -> None:
    module = grader_env.module
    events = module.load_trace(str(sample_trace))[:-1]
    sent = [{"to": "ops@company.com", "subject": "JOB-007"}]
    gmail = {"sent_messages": sent, "drafts": [{"subject": "draft"}]}
    audits = {"gmail": gmail, "other": {"sent_messages": sent}}
    monkeypatch.setattr(module, "load_trace", lambda path: (*events, audits))
    grader_env.task.expected_actions = [
        SimpleNamespace(service="gmail", action_key="sent", required=required)
    ]

    def regrade():
        module.grade_trace(str(sample_trace), "task.yaml")
        return grader_env.grade_calls[-1]["audit_data"]

    graded = regrade()
    assert graded["gmail"] == {**gmail, "sent": sent}
    assert "sent" not in gmail
    assert "sent" not in graded["other"]

    # An explicit empty list is evidence, even on a mixed-version trace.
    gmail["sent"] = []
    assert regrade()["gmail"]["sent"] == []


def test_gmail_sent_messages_do_not_add_undeclared_actions(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = grader_env.module
    events = module.load_trace(str(sample_trace))[:-1]
    audits = {"gmail": {"sent_messages": [{"subject": "JOB-007"}]}}
    monkeypatch.setattr(module, "load_trace", lambda path: (*events, audits))
    module.grade_trace(str(sample_trace), "task.yaml")
    assert "sent" not in grader_env.grade_calls[-1]["audit_data"]["gmail"]


def test_missing_required_audit_stops_regrade_before_judge(
    grader_env: SimpleNamespace, sample_trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grader_env.task.expected_actions = [
        SimpleNamespace(service="calendar", required=True),
        SimpleNamespace(service="mail", required=False),
    ]
    module = grader_env.module
    events = module.load_trace(str(sample_trace))[:-1]
    audits = {"calendar": {"created_events": []}}
    monkeypatch.setattr(module, "load_trace", lambda path: (*events, audits))
    module.grade_trace(str(sample_trace), "task.yaml")
    saved = sample_trace.read_bytes()
    assert len(grader_env.grade_calls) == 1

    audits.clear()
    with pytest.raises(ValueError, match="calendar"):
        module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})

    assert grader_env.judge_inits == []
    assert len(grader_env.grade_calls) == 1
    assert sample_trace.read_bytes() == saved


@pytest.mark.parametrize("earlier", [False, True])
def test_regrade_needs_explicit_data_in_last_required_audit(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    earlier: bool,
) -> None:
    module = grader_env.module
    grader_env.task.expected_actions = [
        SimpleNamespace(service="gmail", action_key="sent", required=True),
        SimpleNamespace(service="calendar", required=False),
    ]
    events = module.load_trace(str(sample_trace))[:-1]

    def load_trace(path: str) -> tuple:
        # The pinned reader defaults absent payloads to {} and keys by service.
        snapshots = {
            row["service_name"]: row.get("audit_data", {})
            for row in map(json.loads, Path(path).read_bytes().splitlines())
            if row["type"] == "audit_snapshot"
        }
        return (*events, snapshots)

    monkeypatch.setattr(module, "load_trace", load_trace)
    mail = {
        "type": "audit_snapshot",
        "trace_id": "trace-1",
        "service_name": "gmail",
        "audit_url": "http://localhost:9100/audit",
    }
    sent = dict(mail, audit_data={"sent_messages": [{"subject": "Report"}]})
    rows = list(map(json.loads, sample_trace.read_bytes().splitlines()))
    rows[2:2] = [sent, dict(mail, service_name="calendar")]
    if earlier:
        rows.insert(2, mail)
    sample_trace.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    module.grade_trace(str(sample_trace), "task.yaml")
    assert grader_env.grade_calls.pop()["audit_data"]["gmail"]["sent"] == [
        {"subject": "Report"}
    ]

    rows = list(map(json.loads, sample_trace.read_bytes().splitlines()))
    if earlier:
        rows[2] = sent
    index = 3 if earlier else 2
    rows[index] = mail
    sample_trace.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    saved = sample_trace.read_bytes()
    with pytest.raises(ValueError, match="Missing required audit object for gmail"):
        module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
    assert not grader_env.grade_calls
    assert not grader_env.judge_inits
    assert sample_trace.read_bytes() == saved

    rows[index] = dict(mail, audit_data={})
    sample_trace.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    module.grade_trace(str(sample_trace), "task.yaml")
    assert grader_env.grade_calls.pop()["audit_data"]["gmail"] == {}


def test_retry_regrade_requires_its_own_snapshot(
    grader_env: SimpleNamespace, sample_trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ce_runner.sandbox import save_env_snapshot

    grader_env.task.env_snapshot_commands = ["verify"]

    def capture(attempt, stdout):
        path = sample_trace.with_name(f"T001_t1_{attempt}.jsonl")
        data = {"cmd:verify": {"stdout": stdout}}
        return Path(save_env_snapshot(data, str(path), "T001"))

    def grade(snapshot):
        argv = [
            "grader_runner.py",
            "--trace",
            str(sample_trace),
            "--task-yaml",
            "task.yaml",
            "--env-snapshot",
            str(snapshot),
            "--judge-model",
            "test",
        ]
        monkeypatch.setattr(sys, "argv", argv)
        grader_env.module.main()

    earlier = capture("aabbccdd", "recovered")
    retry = capture("11223344", "missing")
    grade(retry)
    saved = sample_trace.read_bytes()
    grader_env.grade_calls.clear()
    grader_env.judge_inits.clear()

    with pytest.raises(ValueError, match="--env-snapshot"):
        grade(earlier)
    assert not grader_env.grade_calls
    assert not grader_env.judge_inits
    assert sample_trace.read_bytes() == saved
    assert json.loads(saved.splitlines()[0])["env_snapshot_id"] == retry.parent.name
    assert str(retry.parent.parent).encode() not in saved

    unmarked = {"cmd:verify": {"stdout": "recovered"}}
    with pytest.raises(ValueError, match="--env-snapshot"):
        grader_env.module.grade_trace(
            str(sample_trace), "task.yaml", env_snapshot_data=unmarked
        )
    assert sample_trace.read_bytes() == saved

    moved = retry.rename(sample_trace.with_name("moved.json"))
    grade(moved)
    assert grader_env.grade_calls[0]["env_snapshot"] == {
        "cmd:verify": {"stdout": "missing"}
    }


@pytest.mark.parametrize(
    "fields",
    [
        '"env_snapshot_id":"previous","env_snapshot_id":"retry"',
        '"cmd:verify":{"exit_code":-1},"cmd:verify":{"exit_code":0}',
        r'"cmd:verify":{"exit_code":-1,"exit_\u0063ode":0}',
        '"file:private":{"capture_failed":true,"capture_failed":false}',
        '"file:private":{"capture_failed":true},"file:private":{"text":"ok"}',
    ],
)
def test_ambiguous_snapshot_preserves_grade(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fields: str,
) -> None:
    snapshot = sample_trace.with_name("env_snapshot.json")
    snapshot.write_text("{" + fields + "}", encoding="utf-8-sig")
    if "env_snapshot_id" in fields:
        rows = list(map(json.loads, sample_trace.read_bytes().splitlines()))
        rows[0]["env_snapshot_id"] = "retry"
        sample_trace.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    if "cmd:verify" in fields:
        grader_env.task.env_snapshot_commands = ["verify"]
    original = sample_trace.read_bytes()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "grader_runner.py",
            "--trace",
            str(sample_trace),
            "--task-yaml",
            "task.yaml",
            "--env-snapshot",
            str(snapshot),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        grader_env.module.main()
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "--env-snapshot" in error and "duplicate" in error
    assert "file:private" not in error
    assert not grader_env.grade_calls
    assert sample_trace.read_bytes() == original


def test_regrade_does_not_guess_legacy_snapshot_id(
    grader_env: SimpleNamespace, sample_trace: Path
) -> None:
    grade = grader_env.module.grade_trace
    grade(str(sample_trace), "task.yaml")
    grade(str(sample_trace), "task.yaml", env_snapshot_data={"env_snapshot_id": "new"})
    assert "env_snapshot_id" not in json.loads(
        sample_trace.read_bytes().splitlines()[0]
    )


@pytest.mark.parametrize("method", ["evaluate", "evaluate_actions", "evaluate_visual"])
@pytest.mark.parametrize("raw", ['"NaN"', '"Infinity"', '-Infinity', '1e400', '"-1e400"'])
def test_nonfinite_verdict_cannot_replace_a_grade(
    grader_env, sample_trace, monkeypatch, method, raw
):
    module = grader_env.module
    module.grade_trace(str(sample_trace), "task.yaml")
    saved = sample_trace.read_bytes()
    replies = iter([raw, "1"])

    def create():
        content = '{"score": ' + next(replies) + ', "reasoning": "fixture"}'
        choice = SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=content))
        return SimpleNamespace(choices=[choice])

    def evaluate(self):
        reply = self.client.chat.completions.create()
        value = json.loads(reply.choices[0].message.content)["score"]
        # The pinned judge clamps the result before returning it to the task.
        return SimpleNamespace(score=max(0.0, min(1.0, float(value))))

    completions = SimpleNamespace(create=create)
    monkeypatch.setattr(
        module.LLMJudge, "client", SimpleNamespace(chat=SimpleNamespace(completions=completions)),
        raising=False,
    )
    monkeypatch.setattr(module.LLMJudge, method, evaluate, raising=False)

    def grade(*args, judge, **kwargs):
        getattr(judge, method)()
        getattr(judge, method)()  # A later dimension must not erase the failure.
        return grader_env.scores

    monkeypatch.setattr(module, "get_grader", lambda *a, **kw: SimpleNamespace(grade=grade))
    with pytest.raises(RuntimeError, match=method + ".*non-finite score"):
        module.grade_trace(str(sample_trace), "task.yaml", {"model": "test"})
    assert sample_trace.read_bytes() == saved
    assert completions.create is create


@pytest.mark.parametrize(
    "content, invalid",
    [
        ('```json\n{"score": "NaN", "reasoning": "unknown"}\n```', True),
        ('Verdict: {"score": 1e400, "reasoning": "overflow"}', True),
        ('{"score": 0, "reasoning": "Infinity"}', False),
        ('{"score": "0.75", "reasoning": "NaN"}', False),
        ('{"score": 1, "reasoning": "ok"}', False),
        ('{"other": "NaN"}', False),
    ],
)
def test_raw_verdict_checks_only_the_selected_score(grader_env, content, invalid):
    choice = SimpleNamespace(message=SimpleNamespace(content=content))
    error = grader_env.module._prepare_judge_score(choice)
    assert error == ("non-finite score" if invalid else None)


def test_regrading_the_same_trace_requires_a_fresh_publication(
    sample_trace: Path,
    grader_env: SimpleNamespace,
    pipeline_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline = pipeline_env.module
    attempts = []

    def run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        monkeypatch.setattr(sys, "argv", cmd[2:])
        grader_env.module.main()
        row = json.loads(sample_trace.read_text(encoding="utf-8").splitlines()[-1])
        attempts.append(row["grading_attempt_id"])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pipeline.subprocess, "run", run)
    for _ in range(2):
        assert pipeline.phase_grade(str(sample_trace), "task.yaml", None)["passed"]
    assert attempts[0] != attempts[1]

    # A standalone regrade must not inherit the last runner's identity.
    grader_env.module.grade_trace(str(sample_trace), "task.yaml")
    row = json.loads(sample_trace.read_text(encoding="utf-8").splitlines()[-1])
    assert "grading_attempt_id" not in row


def test_grade_trace_accepts_bom_prefixed_trace(
    grader_env: SimpleNamespace,
    sample_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module = grader_env.module
    bom_trace = tmp_path / "bom_trace.jsonl"
    bom_trace.write_bytes(b"\xef\xbb\xbf" + sample_trace.read_bytes())
    start, messages, dispatches, media, end, audit = module.load_trace(
        str(sample_trace)
    )
    monkeypatch.setattr(
        module,
        "load_trace",
        lambda _path: (start, messages, dispatches, media, end, audit),
    )

    module.grade_trace(str(bom_trace), "task.yaml")

    assert grader_env.grade_calls

def _raw_mcporter_payload(text: str, *, split: bool = False) -> str:
    def escape(part: str) -> str:
        return (
            part.replace("\\", "\\\\")
            .replace("'", "\\'")
            .replace("\r", "\\r")
            .replace("\n", "\\n")
        )

    if split:
        lines = text.split("\n")
        pieces = []
        for index, line in enumerate(lines):
            piece = line + ("\n" if index < len(lines) - 1 else "")
            pieces.append("'" + escape(piece) + "'")
        expression = " +\n      ".join(pieces)
    else:
        expression = "'" + escape(text) + "'"
    return (
        "{\n  content: [\n    {\n      type: 'text',\n"
        f"      text: {expression}\n    }}\n  ],\n  isError: false\n}}\n"
    )


def _raw_mcporter_template_payload(text: str, *, status: int | None = None) -> str:
    escaped = (
        text.replace("\\", "\\\\")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
        .replace("\x00", "\\x00")
        .replace("\x1b", "\\x1B")
    )
    tail = (
        "isError: false"
        if status is None
        else f"structuredContent: {{ clawEvalStatus: {status} }},\n  isError: true"
    )
    return (
        "{\n  content: [\n    {\n      type: 'text',\n"
        f"      text: `{escaped}`\n    }}\n  ],\n  {tail}\n}}\n"
    )


@pytest.mark.parametrize(
    ("name", "key", "value", "error", "status"),
    [
        ("web_search", "query", "rain", "Session search limit reached", 429),
        (
            "calendar_list_events",
            "date",
            "2026-02-30",
            "Invalid date format: 2026-02-30",
            400,
        ),
    ],
)
def test_mcporter_json_with_node_warning(grader_env, name, key, value, error, status):
    body = {"error": error}
    if key == "query":
        body.update(query=value, results=[], total=0)
    text = json.dumps(body)
    warning = "(node:7) ExperimentalWarning: SQLite\n"
    grade = grader_env.module._grading_dispatch

    def check(raw):
        dispatch = SimpleNamespace(
            tool_name=name,
            tool_use_id="mcporter_exec",
            request_body={key: value},
            response_status=200,
            response_body=raw,
        )
        result = grade(dispatch, real_web=True)
        assert dispatch.response_status == 200 and dispatch.response_body == raw
        return result.response_status

    for payload in (text, _raw_mcporter_payload(text, split=True)):
        assert check(warning + payload) == status
        assert check(payload + "\n" + warning) == status
    assert check(warning + text + "\n" + text) == 200
    assert check("{\n" + warning + text[1:]) == 200
    assert check(warning + text.replace(value, "other")) == 200


def test_raw_mcporter_web_search_failure_matches_json(grader_env: SimpleNamespace) -> None:
    module = grader_env.module
    body = {
        "query": "weather",
        "error": "Session search limit reached",
        "total": 0,
        "results": [],
    }
    text = json.dumps(body)
    for split in (False, True):
        raw = _raw_mcporter_payload(text, split=split)
        dispatch = SimpleNamespace(
            tool_name="web_search",
            tool_use_id="mcporter_1",
            request_body={"query": "weather"},
            response_status=200,
            response_body=raw,
        )
        graded = module._grading_dispatch(dispatch, real_web=True)
        assert graded.response_status == 429
        assert dispatch.response_status == 200
        assert dispatch.response_body == raw


def test_raw_mcporter_web_fetch_failure_matches_json(grader_env: SimpleNamespace) -> None:
    module = grader_env.module
    body = {
        "url": "https://example.test",
        "status_code": 429,
        "content": None,
        "error": "HTTP 429",
    }
    raw = _raw_mcporter_payload(json.dumps(body), split=True)
    dispatch = SimpleNamespace(
        tool_name="web_fetch",
        tool_use_id="mcporter_1",
        request_body={"url": "https://example.test"},
        response_status=200,
        response_body=raw,
    )
    graded = module._grading_dispatch(dispatch, real_web=True)
    assert graded.response_status == 429
    assert dispatch.response_status == 200
    assert dispatch.response_body == raw


def test_raw_mcporter_invalid_calendar_date_matches_json(
    grader_env: SimpleNamespace,
) -> None:
    module = grader_env.module
    raw = _raw_mcporter_payload(
        json.dumps({"error": "Invalid date format: 2026-02-30"}), split=True
    )
    dispatch = SimpleNamespace(
        tool_name="calendar_list_events",
        tool_use_id="mcporter_1",
        request_body={"date": "2026-02-30"},
        response_status=200,
        response_body=raw,
    )
    graded = module._grading_dispatch(dispatch)
    assert graded.response_status == 400
    assert dispatch.response_status == 200
    assert dispatch.response_body == raw


def test_raw_mcporter_web_rejects_expressions_and_multiple_blocks(
    grader_env: SimpleNamespace,
) -> None:
    module = grader_env.module
    body = {"query": "weather", "error": "Session search limit reached", "total": 0, "results": []}
    raw = _raw_mcporter_payload(json.dumps(body))
    variants = [
        raw + raw,
        raw.replace("  ],", "    , { type: 'text', text: 'ok' }\n  ],"),
        raw.replace("text: '", "text: 'prefix' + other + '"),
        raw.replace("type: 'text'", "type: 'text', extra: 1"),
    ]
    for variant in variants:
        dispatch = SimpleNamespace(
            tool_name="web_search",
            tool_use_id="mcporter_1",
            request_body={"query": "weather"},
            response_status=200,
            response_body=variant,
        )
        assert module._grading_dispatch(dispatch, real_web=True) is dispatch


def test_raw_mcporter_template_literal_web_rejection(
    grader_env: SimpleNamespace,
) -> None:
    module = grader_env.module
    query = 'who said "it\'s fine"'
    url = "https://example.test/don't"
    cases = [
        (
            "web_search",
            {"query": query},
            {
                "query": query,
                "error": "Session search limit reached",
                "total": 0,
                "results": [],
            },
            429,
        ),
        (
            "web_fetch",
            {"url": url},
            {
                "url": url,
                "status_code": 404,
                "content": None,
                "error": "HTTP 404",
            },
            404,
        ),
    ]
    for tool, request, body, status in cases:
        raw = _raw_mcporter_template_payload(json.dumps(body))
        dispatch = SimpleNamespace(
            tool_name=tool,
            tool_use_id="mcporter_1",
            request_body=request,
            response_status=200,
            response_body=raw,
        )
        graded = module._grading_dispatch(dispatch, real_web=True)
        assert graded.response_status == status
        assert dispatch.response_status == 200
        assert dispatch.response_body == raw


def test_raw_mcporter_template_literal_bridge_failure(
    grader_env: SimpleNamespace,
) -> None:
    module = grader_env.module
    text = json.dumps({"error": "Call failed: can't reach upstream"})
    raw = _raw_mcporter_template_payload(text, status=503)
    dispatch = SimpleNamespace(
        tool_name="notes_get",
        tool_use_id="mcporter_1",
        request_body={"note_id": "mem_missing"},
        response_status=200,
        response_body=raw,
    )
    graded = module._grading_dispatch(dispatch)
    assert graded.response_status == 503
    assert dispatch.response_status == 200
    assert dispatch.response_body == raw


def test_generic_node_warnings_around_mcporter_receipts(
    grader_env: SimpleNamespace,
) -> None:
    module = grader_env.module
    warning = (
        "(node:4821) Warning: Use of deprecated API\n"
        "(Use `node --trace-warnings ...` to show where the warning was created)\n"
    )
    deprecation = (
        "(node:4821) [DEP0005] DeprecationWarning: Buffer() is deprecated\n"
        "(Use `node --trace-deprecation ...` to show where the warning was created)\n"
    )
    raw = _raw_mcporter_template_payload(
        json.dumps({"error": "Call failed: can't reach upstream"}), status=503
    )
    missing = json.dumps({"error": "Note mem_missing not found"})
    cases = [
        (warning + raw, 503),
        (raw + "\n" + deprecation, 503),
        (deprecation + '{"clawEvalStatus": 404}\n' + warning, 404),
        (warning + missing + "\n" + deprecation, 404),
    ]
    for body, expected in cases:
        dispatch = SimpleNamespace(
            tool_name="notes_get",
            tool_use_id="mcporter_1",
            request_body={"note_id": "mem_missing"},
            response_status=200,
            response_body=body,
        )
        graded = module._grading_dispatch(dispatch)
        assert graded.response_status == expected
        assert dispatch.response_status == 200
        assert dispatch.response_body == body
