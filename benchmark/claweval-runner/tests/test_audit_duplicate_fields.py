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

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from ce_runner import session_trace_converter as converter

RUNNER = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "duplicate_calendar_audit.json"


def test_saved_audit_data_rejects_duplicate_fields(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="duplicate field 'created_events'"):
        converter._load_audit_data(FIXTURE)


def test_saved_audit_data_allows_empty_lists_and_separate_action_objects(
    tmp_path: Path,
) -> None:
    audit = tmp_path / "audit.json"
    audit.write_text(
        json.dumps(
            {
                "calendar": {
                    "created_events": [],
                    "actions": [
                        {"title": "first", "start_time": "2026-03-10T15:00:00"},
                        {"title": "second", "start_time": "2026-03-10T16:00:00"},
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = converter._load_audit_data(audit)
    assert loaded["calendar"]["created_events"] == []
    assert len(loaded["calendar"]["actions"]) == 2


def test_duplicate_saved_audit_does_not_replace_prior_trace(tmp_path: Path) -> None:
    session = tmp_path / "session.jsonl"
    session.write_text(
        json.dumps({"type": "message", "message": {"role": "user", "content": []}}),
        encoding="utf-8",
    )
    task = tmp_path / "task.yaml"
    task.write_text("task_id: T086\nprompt: test\nexpected_actions:\n- service: calendar\n", encoding="utf-8")
    trace = tmp_path / "trace.jsonl"
    trace.write_text('{"type":"previous"}\n', encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ce_runner.session_trace_converter",
            "--session",
            str(session),
            "--task-yaml",
            str(task),
            "--output",
            str(trace),
            "--audit-data",
            str(FIXTURE),
        ],
        cwd=RUNNER,
        env={
            **os.environ,
            "PYTHONUTF8": "1",
            "PYTHONPATH": os.pathsep.join(
                part for part in (os.environ.get("PYTHONPATH"), str(RUNNER / "src")) if part
            ),
        },
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert result.returncode != 0
    assert "duplicate field 'created_events'" in result.stderr
    assert trace.read_text(encoding="utf-8") == '{"type":"previous"}\n'


def test_live_required_audit_response_rejects_duplicate_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = {
        "task_id": "T086",
        "services": [
            {"name": "calendar", "reset_endpoint": "http://127.0.0.1:9102/calendar/reset"}
        ],
        "expected_actions": [{"service": "calendar", "required": True}],
    }
    response = httpx.Response(
        200,
        request=httpx.Request("GET", "http://127.0.0.1:9102/calendar/audit"),
        content=(
            b'{"created_events":[{"title":"Project Sync"}],'
            b'"created_events":[]}'
        ),
    )
    monkeypatch.setattr(converter.httpx, "get", lambda *args, **kwargs: response)
    with pytest.raises(converter.RequiredAuditError, match="duplicate field 'created_events'"):
        converter.fetch_audit_data(task)


def test_live_required_audit_response_allows_empty_lists_and_separate_objects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = {
        "task_id": "T086",
        "services": [
            {"name": "calendar", "reset_endpoint": "http://127.0.0.1:9102/calendar/reset"}
        ],
        "expected_actions": [{"service": "calendar", "required": True}],
    }
    response = httpx.Response(
        200,
        request=httpx.Request("GET", "http://127.0.0.1:9102/calendar/audit"),
        content=b'{"created_events":[],"actions":[{"id":1},{"id":2}]}',
    )
    monkeypatch.setattr(converter.httpx, "get", lambda *args, **kwargs: response)
    audit = converter.fetch_audit_data(task)
    assert audit["calendar"]["created_events"] == []
    assert len(audit["calendar"]["actions"]) == 2
