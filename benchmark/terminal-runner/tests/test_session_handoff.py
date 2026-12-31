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

"""Follow the transcript named by each OpenClaw reply through Harbor."""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

COMMAND = "```bash\nprintf ok\n```"


def _reply(
    sid: str | None, text: str = COMMAND, *, fail: bool = False
) -> tuple[int, str, str]:
    meta: dict[str, Any] = {"agentMeta": {"model": "offline"}}
    if sid is not None:
        meta["agentMeta"]["sessionId"] = sid
    if fail:
        meta["stopReason"] = "error"
    return 0, json.dumps({"meta": meta, "payloads": [{"text": text}]}), ""


def _run(
    runner: Any,
    turns: list[tuple[int, str, str]],
    *,
    missing: bool = False,
    failed: bool = False,
) -> tuple[list[str | None], dict]:
    adapter = runner.OpenClawExternalAgent()
    adapter._profile_name = "handoff"
    env = SimpleNamespace(
        exec=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="ok"))
    )
    context = SimpleNamespace()
    resumed = []

    async def invoke(cmd: list[str], *_args: Any) -> tuple[int, str, str]:
        if not resumed:
            profile = cmd[cmd.index("--profile") + 1]
            folder = (
                Path.home() / f".openclaw-{profile}" / "agents" / "main" / "sessions"
            )
            folder.mkdir(parents=True, exist_ok=True)
            for sid, count in [("start", 4), ("next", 28), ("other", 98)]:
                if missing and sid == "next":
                    continue
                usage = {"input": count, "output": 2, "totalTokens": count + 2}
                row = {
                    "type": "message",
                    "message": {"role": "assistant", "usage": usage},
                }
                path = folder / f"{sid}.jsonl"
                path.write_text(json.dumps(row) + "\n", encoding="utf-8")
                os.utime(path, (count, count))
        sid = cmd[cmd.index("--session-id") + 1] if "--session-id" in cmd else None
        resumed.append(sid)
        return turns[len(resumed) - 1]

    adapter._run_openclaw = invoke
    task = adapter.run("test", env, context)
    if failed:
        with pytest.raises(RuntimeError, match="OpenClaw execution failed"):
            asyncio.run(task)
    else:
        asyncio.run(task)
    assert context.metadata["iterations"] == len(turns)
    assert context.metadata["stdout"] == turns[-1][1]
    return resumed, context.metadata


@pytest.mark.parametrize("last", ["next", None, "   "])
def test_each_followup_uses_the_last_reported_id(runner: Any, last: str | None) -> None:
    resumed, meta = _run(
        runner, [_reply("start"), _reply(" next "), _reply(last, "TASK_COMPLETE")]
    )
    assert resumed == [None, "start", "next"]
    # Harbor describes the final reply verbatim, including an absent ID.
    assert meta["openclaw"]["session_id"] == ((last or "").strip() or None)
    assert meta["session_tokens"]["session_file"] == "next.jsonl"
    assert meta["session_tokens"]["total_tokens"] == 30
    assert len(meta["harbor_executions"]) == 2
    assert meta["final_message"] == "TASK_COMPLETE"


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_final_turn_switch_does_not_borrow_the_first_transcript(
    runner: Any, failed: bool, missing: bool
) -> None:
    resumed, meta = _run(
        runner,
        [_reply("start"), _reply("next", "TASK_COMPLETE", fail=failed)],
        failed=failed,
        missing=missing,
    )
    assert resumed == [None, "start"]
    assert meta["openclaw"]["session_id"] == "next"
    assert len(meta["harbor_executions"]) == 1
    if missing:
        assert "session_tokens" not in meta
    else:
        assert meta["session_tokens"]["total_tokens"] == 30
        assert meta["session_tokens"]["session_file"] == "next.jsonl"


@pytest.mark.parametrize("middle", [None, "", " \t ", "start"])
def test_no_change_keeps_context_and_exact_transcript(
    runner: Any, middle: str | None
) -> None:
    resumed, meta = _run(
        runner, [_reply("start"), _reply(middle), _reply(None, "TASK_COMPLETE")]
    )
    assert resumed == [None, "start", "start"]
    assert meta["openclaw"]["session_id"] is None
    assert meta["session_tokens"]["total_tokens"] == 6
    assert "sessionId" not in json.loads(meta["stdout"])["meta"]["agentMeta"]


def test_missing_ids_keep_legacy_newest_file_selection(runner: Any) -> None:
    resumed, meta = _run(runner, [_reply(None), _reply(None, "TASK_COMPLETE")])
    assert resumed == [None, None]
    assert meta["openclaw"]["session_id"] is None
    assert meta["session_tokens"]["session_file"] == "other.jsonl"


def test_session_can_be_established_after_first_turn(runner: Any) -> None:
    resumed, meta = _run(
        runner, [_reply(None), _reply("start"), _reply("start", "TASK_COMPLETE")]
    )
    assert resumed == [None, None, "start"]
    assert meta["openclaw"]["session_id"] == "start"
    assert meta["session_tokens"]["total_tokens"] == 6


def test_transport_failure_keeps_the_id_used_for_the_last_call(runner: Any) -> None:
    resumed, meta = _run(
        runner,
        [_reply("start"), _reply("next"), (1, "", "provider offline")],
        failed=True,
    )
    assert resumed == [None, "start", "next"]
    assert "openclaw" not in meta
    assert meta["session_tokens"]["session_file"] == "next.jsonl"
    assert meta["stderr"] == "provider offline"
    assert "final_message" not in meta


@pytest.mark.parametrize("invalid", ["bad\x00id", "bad\ud800id", "bad\udcffid"])
def test_unusable_session_cannot_replace_active_transcript(runner: Any, invalid: str) -> None:
    resumed, meta = _run(
        runner, [_reply("start"), _reply(invalid), _reply(invalid, "TASK_COMPLETE")]
    )
    assert resumed == [None, "start", "start"]
    assert meta["openclaw"]["session_id"] is None
    assert meta["session_tokens"]["session_file"] == "start.jsonl"
    assert meta["session_tokens"]["total_tokens"] == 6
    assert json.loads(meta["stdout"])["meta"]["agentMeta"]["sessionId"] == invalid
