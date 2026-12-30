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

"""A service audit spans the whole run, even after a session branches."""

import json
from pathlib import Path

import pytest

from ce_runner import session_trace_converter as converter

CREATE = "/calendar/events/create"
TASK = {
    "task_id": "T086",
    "services": [
        {"name": "calendar", "reset_endpoint": "http://localhost:9101/calendar/reset"}
    ],
    "tools": [{"name": "create"}],
    "tool_endpoints": [
        {"tool_name": "create", "url": "http://localhost:9101" + CREATE},
    ],
    "expected_actions": [{"service": "calendar", "action_key": "created_events"}],
}


def _session(tmp_path: Path, *, rewrite=False, command=None) -> str:
    call = {"type": "toolCall", "name": "ce-mock-test__create", "id": "create"}
    if command:
        call.update(name="exec", arguments={"command": command})
    rows = [{"type": "session", "version": 3, "id": "one"}]

    def add(key, parent, role, content, **extra):
        rows.append(
            {
                "type": "message",
                "id": key,
                "parentId": parent,
                "message": {"role": role, "content": content, **extra},
            }
        )

    add("u", None, "user", "Book a meeting")
    add("call", "u", "assistant", [call])
    add("old", "call", "toolResult", "Created", toolCallId="create")
    add("draft", "old", "assistant", "Done.")
    if rewrite:
        add("new", "call", "toolResult", "Shortened", toolCallId="create")
    else:
        rows.append(
            {"type": "branch_summary", "id": "new", "parentId": "u", "fromId": "draft"}
        )
    add("a", "new", "assistant", "Discuss the Q1 roadmap.")
    path = tmp_path / "session.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return str(path)


def test_discarded_write_with_separator_in_server_key(tmp_path: Path) -> None:
    source = Path(_session(tmp_path))
    source.write_text(
        source.read_text(encoding="utf-8").replace(
            "ce-mock-test__", "ce-mock-T086__v2__"
        ),
        encoding="utf-8",
    )
    audit = {
        "calendar": {
            "calls": [{"endpoint": CREATE}],
            "created_events": [{"id": "1"}],
        }
    }
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b"previous")
    with pytest.raises(converter.RequiredAuditError, match="discarded.*branch"):
        converter.convert_session_to_trace(
            str(source),
            {**TASK, "task_id": "T086__v2"},
            str(trace),
            preloaded_audit_data=audit,
        )
    assert trace.read_bytes() == b"previous"


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize(
    "command",
    [
        None,
        "mcporter call create",
        "set -e\nmcporter call create",
        "set -e\n/usr/bin/mcporter call create 2>&1",
        "echo ready # start here\nmcporter call create",
        "mcporter --config run.json call create",
        "mcporter claw-eval-demo.create",
        "mcporter call --server claw-eval-demo --tool create",
    ],
)
def test_discarded_creation_cannot_credit_a_new_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: bool, command: str | None
) -> None:
    audit = {
        "calendar": {
            "calls": [{"endpoint": CREATE}],
            "created_events": [{"event_id": "1"}],
        }
    }
    monkeypatch.setattr(converter, "fetch_audit_data", lambda *a, **kw: audit)
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b"previous")
    with pytest.raises(converter.RequiredAuditError, match="discarded.*branch"):
        converter.convert_session_to_trace(
            _session(tmp_path, command=command),
            TASK,
            str(trace),
            mock_port_offset=20,
            preloaded_audit_data=audit if saved else None,
        )
    assert trace.read_bytes() == b"previous"


@pytest.mark.parametrize("separator", ["\n", " && ", "; ", " || ", " | "])
@pytest.mark.parametrize("rewrite", [False, True])
def test_audit_checks_the_write_after_a_read_in_one_exec(
    tmp_path: Path, separator: str, rewrite: bool
) -> None:
    task = dict(
        TASK,
        tools=[*TASK["tools"], {"name": "lookup"}],
        tool_endpoints=[
            *TASK["tool_endpoints"],
            {"tool_name": "lookup", "url": "http://localhost:9101/calendar/list"},
        ],
    )
    command = f"mcporter call lookup{separator}mcporter call create title:Sync"
    event = {"event_id": "one", "title": "Sync"}
    write = {
        "endpoint": CREATE,
        "request_body": {"title": "Sync"},
        "response_body": {"status": "created", "event": event},
    }
    audit = {"calendar": {"calls": [write], "created_events": [event]}}
    session = _session(tmp_path, command=command, rewrite=rewrite)
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b"previous")
    if not rewrite:
        with pytest.raises(converter.RequiredAuditError, match="discarded.*branch"):
            converter.convert_session_to_trace(
                session, task, str(trace), preloaded_audit_data=audit
            )
        assert trace.read_bytes() == b"previous"
        return

    converter.convert_session_to_trace(
        session, task, str(trace), preloaded_audit_data=audit
    )
    rows = [json.loads(line) for line in trace.read_bytes().splitlines()]
    assert rows[-2]["audit_data"] == audit["calendar"]
    # One shell result cannot establish a second successful dispatch.
    assert sum(row["type"] == "tool_dispatch" for row in rows) == 2


@pytest.mark.parametrize(
    "command",
    [
        "echo 'note; mcporter call create'",
        "echo ';' mcporter call create",
        r"echo \; mcporter call create",
        "echo '&&' mcporter call create",
        'echo "note\nmcporter call create"',
        r"echo note\; mcporter call create",
        "echo note\\\n mcporter call create",
        "echo note # example; mcporter call create",
        "cat <<EOF\nmcporter call create\nEOF",
    ],
)
def test_shell_data_is_not_a_discarded_write(tmp_path: Path, command: str) -> None:
    audit = {"calls": [{"endpoint": CREATE}], "created_events": [{"event_id": "one"}]}
    trace = tmp_path / "trace.jsonl"
    converter.convert_session_to_trace(
        _session(tmp_path, command=command),
        TASK,
        str(trace),
        preloaded_audit_data={"calendar": audit},
    )
    assert json.loads(trace.read_bytes().splitlines()[-2])["audit_data"] == audit


@pytest.mark.parametrize("saved", [True, False])
def test_discarded_todo_receipt_cannot_credit_active_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: bool
) -> None:
    endpoint = "/todo/tasks/create"
    task = {
        **TASK,
        "services": [{"name": "todo", "reset_endpoint": "http://localhost:9102/todo/reset"}],
        "tool_endpoints": [{"tool_name": "create", "url": "http://localhost:9102" + endpoint}],
        "expected_actions": [{"service": "todo", "action_key": "created_tasks"}],
    }
    item = {"task_id": "todo_001", "title": "Prepare laptop"}
    receipt = {"endpoint": endpoint, "response_body": {"status": "created", "task": item}}
    audit = {"todo": {"calls": [receipt]}}
    monkeypatch.setattr(converter, "fetch_audit_data", lambda *a, **kw: audit)
    trace = tmp_path / "trace.jsonl"

    def convert(rewrite: bool) -> None:
        converter.convert_session_to_trace(
            _session(tmp_path, rewrite=rewrite),
            task,
            str(trace),
            preloaded_audit_data=audit if saved else None,
        )

    convert(True)
    previous = trace.read_bytes()
    assert json.loads(previous.splitlines()[-2])["audit_data"] == {"calls": [receipt]}
    with pytest.raises(converter.RequiredAuditError, match="discarded.*branch"):
        convert(False)
    assert trace.read_bytes() == previous
    assert "created_tasks" not in audit["todo"]
    audit["todo"]["created_tasks"] = []
    convert(False)


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize(
    ("endpoint", "field", "receipt", "optional_send"),
    [
        ("/gmail/send", "sent_messages", ("sent", "message"), False),
        ("/gmail/drafts/save", "drafts", ("draft_saved", "draft"), False),
        ("/gmail/send", "sent_messages", ("sent", "message"), True),
    ],
)
def test_discarded_gmail_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    saved: bool,
    endpoint: str,
    field: str,
    receipt: tuple[str, str],
    optional_send: bool,
) -> None:
    actions = [
        {"service": "gmail", "action_key": "sent", "required": not optional_send}
    ]
    if optional_send:
        actions.append({"service": "gmail", "action_key": "drafts"})
    task = {
        **TASK,
        "services": [
            {
                "name": "gmail",
                "reset_endpoint": "http://localhost:9100/gmail/reset",
            }
        ],
        "tool_endpoints": [
            {"tool_name": "create", "url": "http://localhost:9100" + endpoint}
        ],
        "expected_actions": actions,
    }
    mail = {"to": "ops@company.com", "subject": "JOB-007"}
    call = {
        "endpoint": endpoint,
        "response_body": {"status": receipt[0], receipt[1]: mail},
    }
    audit = {"gmail": {field: [mail], "calls": [call]}}
    monkeypatch.setattr(converter, "fetch_audit_data", lambda *a, **kw: audit)
    trace = tmp_path / "trace.jsonl"

    def convert(rewrite: bool) -> None:
        converter.convert_session_to_trace(
            _session(tmp_path, rewrite=rewrite),
            task,
            str(trace),
            preloaded_audit_data=audit if saved else None,
        )

    convert(True)
    previous = trace.read_bytes()
    assert json.loads(previous.splitlines()[-2])["audit_data"] == audit["gmail"]
    assert "sent" not in audit["gmail"]
    with pytest.raises(converter.RequiredAuditError, match="discarded.*branch"):
        convert(False)
    assert trace.read_bytes() == previous


@pytest.mark.parametrize("case", ["empty", "unrelated", "other-service", "rewrite"])
def test_branch_keeps_independent_audit_and_rewritten_results(
    tmp_path: Path, case: str
) -> None:
    audit = {
        "calls": [{"endpoint": "/calendar/events" if case == "unrelated" else CREATE}],
        "created_events": [] if case == "empty" else [{"event_id": "1"}],
    }
    task = TASK
    if case == "other-service":
        task = dict(
            TASK,
            services=[
                {
                    "name": "calendar",
                    "reset_endpoint": "http://localhost:9200/calendar/reset",
                }
            ],
        )
    trace = tmp_path / "trace.jsonl"
    converter.convert_session_to_trace(
        _session(tmp_path, rewrite=case == "rewrite"),
        task,
        str(trace),
        preloaded_audit_data={"calendar": audit},
    )
    rows = [json.loads(line) for line in trace.read_bytes().splitlines()]
    assert rows[-1]["final_text"] == "Discuss the Q1 roadmap."
    assert rows[-2]["audit_data"] == audit
    assert sum(r["type"] == "tool_dispatch" for r in rows) == int(case == "rewrite")


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("discarded", ["list", "get", "delete", "other", "failed"])
def test_discarded_call_did_not_create_the_active_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: bool, discarded: str
) -> None:
    session = Path(_session(tmp_path))
    rows = [json.loads(s) for s in session.read_bytes().splitlines()]
    meeting = {"event_id": "one", "title": "Project Sync"}
    create = {"status": "created", "event": meeting}
    path, response = {
        "list": ("/calendar/events", {"events": [meeting]}),
        "get": ("/calendar/events/get", meeting),
        "delete": ("/calendar/events/delete", {"status": "deleted", "event": meeting}),
        "other": (CREATE, {"status": "created", "event": {"event_id": "two"}}),
        "failed": (CREATE, {"error": "unavailable"}),
    }[discarded]
    old = rows[2]["message"]["content"][0]
    old.update(name="old", arguments={"title": "Old"})
    current = dict(
        old, name="create", id="current", arguments={"title": "Project Sync"}
    )
    rows.insert(-1, _call_entry(current))
    rows[-1]["parentId"] = "active"
    session.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    task = dict(
        TASK,
        tools=[*TASK["tools"], {"name": "old"}],
        tool_endpoints=[
            *TASK["tool_endpoints"],
            {"tool_name": "old", "url": "http://localhost:9101" + path},
        ],
    )
    calls = [
        {"endpoint": path, "request_body": old["arguments"], "response_body": response},
        {
            "endpoint": CREATE,
            "request_body": current["arguments"],
            "response_body": create,
        },
    ]
    audit = {"calendar": {"created_events": [meeting], "calls": calls}}
    monkeypatch.setattr(converter, "fetch_audit_data", lambda *a, **kw: audit)
    trace = tmp_path / "trace.jsonl"
    converter.convert_session_to_trace(
        str(session), task, str(trace), preloaded_audit_data=audit if saved else None
    )
    assert (
        json.loads(trace.read_bytes().splitlines()[-2])["audit_data"]
        == audit["calendar"]
    )


def _call_entry(block: dict) -> dict:
    return {
        "type": "message",
        "id": "active",
        "parentId": "new",
        "message": {"role": "assistant", "content": [block]},
    }


@pytest.mark.parametrize("ambiguous", [False, True])
def test_native_string_lists_identify_the_same_write(
    tmp_path: Path, ambiguous: bool
) -> None:
    schema = {
        "properties": {
            "attendees": {"type": "array", "items": {"type": "string"}},
            "title": {"type": "string"},
        }
    }
    task = dict(TASK, tools=[{"name": "create", "input_schema": schema}])
    session = Path(_session(tmp_path))
    rows = [json.loads(s) for s in session.read_bytes().splitlines()]
    old = rows[2]["message"]["content"][0]
    old["name"] = "ce-mock-T086__create"
    names = ["Li Ming", "王芳"]
    title = '["Planning"]'
    old["arguments"] = {
        "attendees": json.dumps(names if ambiguous else ["Other"]),
        "title": title,
    }
    args = {"attendees": names if ambiguous else json.dumps(names), "title": title}
    rows.insert(-1, _call_entry(dict(old, id="current", arguments=args)))
    rows[-1]["parentId"] = "active"
    session.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")

    request = {"attendees": names, "title": title}
    call = {"endpoint": CREATE, "request_body": request}
    audit = {"calendar": {"created_events": [request], "calls": [call]}}
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b"prior")
    if ambiguous:
        with pytest.raises(converter.RequiredAuditError, match="discarded"):
            converter.convert_session_to_trace(
                str(session), task, str(trace), preloaded_audit_data=audit
            )
        assert trace.read_bytes() == b"prior"
        return

    converter.convert_session_to_trace(
        str(session), task, str(trace), preloaded_audit_data=audit
    )
    events = list(map(json.loads, trace.read_bytes().splitlines()))
    (dispatch,) = [e for e in events if e["type"] == "tool_dispatch"]
    assert dispatch["request_body"] == request
    (message,) = [
        e["message"]
        for e in events
        if e["type"] == "message" and e["message"]["content"][0]["type"] == "tool_use"
    ]
    assert message["content"][0]["input"] == args


@pytest.mark.parametrize(
    ("server", "expected"),
    [
        ("ce-mock-T086", ["Li", "007"]),
        ("ce-sb-T086", '["Li","007"]'),
        ("other", '["Li","007"]'),
    ],
)
def test_only_task_mock_requests_restore_list_fields(
    tmp_path: Path, server: str, expected: object
) -> None:
    field = {"type": "array", "items": {"type": "string"}}
    schema = {"properties": {"attendees": field, "invalid": field}}
    task = dict(TASK, tools=[{"name": "create", "input_schema": schema}])
    session = Path(_session(tmp_path, rewrite=True))
    rows = [json.loads(s) for s in session.read_bytes().splitlines()]
    call = rows[2]["message"]["content"][0]
    call["name"] = f"{server}__create"
    args = {"attendees": '["Li","007"]', "invalid": "[1]", "extra": '["text"]'}
    call["arguments"] = args
    session.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    trace = tmp_path / "trace.jsonl"
    converter.convert_session_to_trace(
        str(session), task, str(trace), preloaded_audit_data={"calendar": {}}
    )
    events = map(json.loads, trace.read_bytes().splitlines())
    (dispatch,) = [e for e in events if e["type"] == "tool_dispatch"]
    assert dispatch["request_body"] == dict(args, attendees=expected)


@pytest.mark.parametrize("mcporter", [False, True])
def test_shared_endpoint_does_not_hide_a_discarded_action(
    tmp_path: Path, mcporter: bool
) -> None:
    command = "mcporter call create" if mcporter else None
    session = Path(_session(tmp_path, command=command))
    rows = [json.loads(s) for s in session.read_bytes().splitlines()]
    old = rows[2]["message"]["content"][0]
    old["arguments"] = (
        {"command": "mcporter call create title:Yesterday"}
        if mcporter
        else {"kwargs": '{"title":"Yesterday"}'}
    )
    current = dict(old, id="current", name="create", arguments={"title": "Today"})
    rows.insert(-1, _call_entry(current))
    rows[-1]["parentId"] = "active"
    session.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    event = {"event_id": "one", "title": "Yesterday"}
    call = {
        "endpoint": CREATE,
        "request_body": {"title": "Yesterday", "attendees": []},
        "response_body": {"status": "created", "event": event},
    }
    audit = {"calendar": {"created_events": [event], "calls": [call]}}
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b"prior")
    with pytest.raises(converter.RequiredAuditError, match="discarded"):
        converter.convert_session_to_trace(
            str(session), TASK, str(trace), preloaded_audit_data=audit
        )
    assert trace.read_bytes() == b"prior"

    # A matching active request must not be rejected just because an old
    # call went to the same endpoint. Service defaults are absent in the log.
    call["request_body"]["title"] = "Today"
    event["title"] = "Today"
    converter.convert_session_to_trace(
        str(session), TASK, str(trace), preloaded_audit_data=audit
    )
    assert (
        json.loads(trace.read_bytes().splitlines()[-2])["audit_data"]
        == audit["calendar"]
    )


@pytest.mark.parametrize("value", [[{"id": "one"}], {"id": "one"}])
def test_unknown_required_action_keeps_endpoint_fallback(
    tmp_path: Path, value: object
) -> None:
    task = dict(
        TASK,
        expected_actions=[{"service": "calendar", "action_key": "bookings"}],
    )
    audit = {"calendar": {"bookings": value, "calls": [{"endpoint": CREATE}]}}
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b"original")
    with pytest.raises(converter.RequiredAuditError, match="discarded"):
        converter.convert_session_to_trace(
            _session(tmp_path), task, str(trace), preloaded_audit_data=audit
        )
    assert trace.read_bytes() == b"original"


@pytest.mark.parametrize(
    ("quantity", "active"), [(2, 3), (3, 3), (9, 3), (None, 3), (2, 2)]
)
@pytest.mark.parametrize("structured", [True, False])
@pytest.mark.parametrize("prefix", ["", "set -e\n"])
def test_mcporter_write_requires_matching_active_request(
    tmp_path: Path, quantity: int | None, active: int, structured: bool, prefix: str
) -> None:
    path = "/inventory/orders/create"
    task = {
        "task_id": "T001",
        "services": [
            {
                "name": "inventory",
                "reset_endpoint": "http://localhost:9108/inventory/reset",
            }
        ],
        "tools": [{"name": "create"}],
        "tool_endpoints": [
            {"tool_name": "create", "url": "http://localhost:9108" + path}
        ],
        "expected_actions": [{"service": "inventory", "action_key": "orders"}],
    }
    session = Path(_session(tmp_path, command="mcporter call create"))
    rows = [json.loads(s) for s in session.read_bytes().splitlines()]
    old = rows[2]["message"]["content"][0]

    def arguments(count: int) -> dict[str, str]:
        if structured:
            payload = json.dumps({"product_id": "001", "quantity": count})
            return {"command": f"mcporter call create --args '{payload}'"}
        return {"command": f"mcporter call create product_id:001 quantity:{count}"}

    old["arguments"] = arguments(2)
    current = dict(old, id="next", arguments=arguments(active))
    current["arguments"]["command"] = prefix + current["arguments"]["command"]
    rows.insert(-1, _call_entry(current))
    rows[-1]["parentId"] = "active"
    session.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    order = {"product_id": "001", "quantity": quantity or 2, "supplier": None}
    call = {
        "endpoint": path,
        "request_body": order if quantity is not None else None,
        "response_body": {"status": "created", "order": order},
    }
    audit = {"inventory": {"orders": [order], "calls": [call]}}
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b"original")
    if quantity == 3:
        converter.convert_session_to_trace(
            str(session), task, str(trace), preloaded_audit_data=audit
        )
        assert (
            json.loads(trace.read_bytes().splitlines()[-2])["audit_data"]
            == audit["inventory"]
        )
    else:
        with pytest.raises(converter.RequiredAuditError, match="discarded"):
            converter.convert_session_to_trace(
                str(session), task, str(trace), preloaded_audit_data=audit
            )
        assert trace.read_bytes() == b"original"
