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


def _session(tmp_path: Path, *, rewrite=False, mcporter=False) -> str:
    call = {"type": "toolCall", "name": "ce-mock-test__create", "id": "create"}
    if mcporter:
        call.update(name="exec", arguments={"command": "mcporter call create"})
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


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("mcporter", [True, False])
def test_discarded_creation_cannot_credit_a_new_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: bool, mcporter: bool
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
            _session(tmp_path, mcporter=mcporter),
            TASK,
            str(trace),
            mock_port_offset=20,
            preloaded_audit_data=audit if saved else None,
        )
    assert trace.read_bytes() == b"previous"


@pytest.mark.parametrize("saved", [True, False])
def test_gmail_sent_messages_check_discarded_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: bool
) -> None:
    task = {
        **TASK,
        "services": [
            {
                "name": "gmail",
                "reset_endpoint": "http://localhost:9100/gmail/reset",
            }
        ],
        "tool_endpoints": [
            {"tool_name": "create", "url": "http://localhost:9100/gmail/send"}
        ],
        "expected_actions": [{"service": "gmail", "action_key": "sent"}],
    }
    mail = {"to": "ops@company.com", "subject": "JOB-007"}
    call = {
        "endpoint": "/gmail/send",
        "response_body": {"status": "sent", "message": mail},
    }
    audit = {"gmail": {"sent_messages": [mail], "calls": [call]}}
    monkeypatch.setattr(converter, "fetch_audit_data", lambda *a, **kw: audit)
    trace = tmp_path / "trace.jsonl"

    def convert(rewrite):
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
