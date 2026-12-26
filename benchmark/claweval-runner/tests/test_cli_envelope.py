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

"""The CLI outcome must survive diagnostics around the JSON reply."""

import json
import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any, TextIO

import pytest

from ce_runner import agent

Trial = tuple[Callable[..., str], Path]


@pytest.fixture
def trial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Trial:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    task = tmp_path / "task.yaml"
    task.write_text("task_id: T001\nprompt: Book the meeting\n", encoding="utf-8")
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(sessions))
    monkeypatch.setattr(agent, "_terminate_process_group", lambda _: None)
    monkeypatch.setattr(agent, "_tls", SimpleNamespace())

    def local_open(path: str | Path, *args: Any, **kwargs: Any) -> IO[Any]:
        path = Path(path)
        if path.parent == Path("/tmp"):
            path = tmp_path / path.name
        return open(path, *args, **kwargs)

    monkeypatch.setattr(agent, "open", local_open, raising=False)

    def run(output: str, followup: bool = False, sibling: bool = False) -> str:
        def cli(cmd: list[str], *, stdout: TextIO, **kwargs: Any) -> SimpleNamespace:
            # The CLI may append an answer before failing. In that case
            # there is fresh evidence even with no failure in the JSONL.
            msg = {"role": "assistant", "content": "Meeting booked"}
            row = json.dumps({"type": "message", "message": msg}) + "\n"
            with (sessions / "turn.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(row)
            if sibling:
                other = sessions / "other.jsonl"
                other.write_text("different task\n", encoding="utf-8")
                os.utime(other, (2000000000, 2000000000))
            stdout.write(output)
            return SimpleNamespace(returncode=0, communicate=lambda **kw: None)

        monkeypatch.setattr(agent.subprocess, "Popen", cli)
        if followup:
            return agent._run_agent_continue("turn", "Friday", 10)
        return agent.run_agent("requested", str(task), 10)

    return run, sessions / "turn.jsonl"


@pytest.mark.parametrize("followup", [False, True])
@pytest.mark.parametrize("wrapped", [True, False])
@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ({"aborted": True}, "cli_turn_aborted"),
        ({"stopReason": "error"}, "cli_turn_error"),
        ({"error": {"kind": "context_overflow"}}, "cli_turn_error"),
    ],
)
def test_logged_failure_stops_before_using_partial_answer(
    trial: Trial, followup: bool, wrapped: bool, outcome: dict, reason: str
) -> None:
    run, transcript = trial
    reply = {"meta": {"agentMeta": {"sessionId": "turn"}, **outcome}, "payloads": []}
    body = json.dumps({"result": reply} if wrapped else reply, indent=2)
    warning = json.dumps({"level": "warn", "meta": {"plugin": "calendar"}})
    output = f"Loading extensions\n{warning}\n{body}\n[plugin] closed\n"
    result = run(output, followup)
    assert "Meeting booked" in transcript.read_text(encoding="utf-8")
    assert result == ""
    assert agent.last_agent_error() == reason


def test_logged_success_keeps_returned_id_and_ignores_nested_examples(
    trial: Trial,
) -> None:
    run, transcript = trial
    warning = {"level": "warn", "example": {"meta": {"aborted": True}}}
    reply = {"meta": {"agentMeta": {"sessionId": "turn"}}, "payloads": [{"text": "OK"}]}
    output = "\n".join([json.dumps(warning, indent=2), json.dumps(reply), "cleanup"])
    assert run(output, sibling=True) == str(transcript)
    assert agent.last_agent_error() == ""


@pytest.mark.parametrize(
    "output",
    [
        "",
        "legacy output",
        'warning: {"meta":{"aborted":true}}',
        '{"level":"warn","meta":{"stopReason":"error"}}',
        '[{"meta":{"aborted":true}}]',
        '{"level":"warn","details":\n{"meta":{"aborted":true}}}\n',
        '{"meta":{"agentMeta":{"sessionId":"turn"}},"payloads":[{"isError":true}]}',
    ],
)
def test_diagnostic_is_not_an_agent_failure(trial: Trial, output: str) -> None:
    run, transcript = trial
    assert run(output) == str(transcript)
    assert agent.last_agent_error() == ""
