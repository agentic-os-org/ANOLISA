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

"""The no-stdout guard must not replay an OpenClaw turn received on stderr."""

import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

TIMEOUT = "no stdout for 1s (likely API hang)"
COMMAND = "```bash\nprintf ok\n```"
DONE = json.dumps({"payloads": [{"text": "TASK_COMPLETE"}]})


def run_trial(runner, first, *, previous=False, recover=False):
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "stderr-reply"
    agent._harbor_container_id = "trial"
    agent._env_exec = AsyncMock(
        return_value=SimpleNamespace(exit_code=0, stdout="ok", stderr="")
    )
    calls = []
    command = (0, json.dumps({"payloads": [{"text": COMMAND}]}), "")

    def launch(cmd, env, cancelled):
        calls.append(cmd)
        if previous and len(calls) == 1:
            return command
        if len(calls) == 1 + int(previous):
            return first() if callable(first) else first
        if recover and len(calls) == 2:
            return command
        return (0, DONE, "")

    agent._sync_run_openclaw = launch
    result = asyncio.run(agent._run_agent_loop("fixture", object()))
    context = SimpleNamespace()
    agent._populate_context(context, result)
    return result, context.metadata, calls, agent._env_exec.await_count


@pytest.mark.skipif(
    os.name != "posix", reason="subprocess pipe selectors require POSIX"
)
def test_live_pipe_guard_keeps_reply_without_resubmitting_trial(runner):
    reply = {
        "payloads": [{"text": COMMAND}],
        "meta": {"agentMeta": {"sessionId": "turn-one"}},
    }
    source = (
        "import sys,time\n"
        f"print({json.dumps(reply)!r},file=sys.stderr,flush=True)\n"
        "time.sleep(10)\n"
    )

    def timed_out():
        return runner.OpenClawExternalAgent._sync_run_openclaw(
            [sys.executable, "-c", source]
        )

    result, meta, calls, executions = run_trial(runner, timed_out, recover=True)
    assert len(calls) == 1
    assert result["returncode"] != 0 and executions == 0
    assert result["parsed_json"] == reply
    assert meta["openclaw"]["session_id"] == "turn-one"
    assert TIMEOUT in meta["stderr"]


@pytest.mark.parametrize("code", [0, -9])
@pytest.mark.parametrize(
    "reply",
    [
        {"payloads": [{"text": "TASK_COMPLETE"}]},
        {"meta": {"finalAssistantVisibleText": COMMAND}},
        {
            "meta": {
                "toolCalls": [{"name": "exec", "arguments": {"command": "printf ok"}}]
            }
        },
        {"payloads": [{"text": "not available", "isError": True}]},
    ],
)
def test_late_timeout_does_not_replay_or_accept_a_reply_after_a_completed_command(
    runner, reply, code
):
    diagnostic = json.dumps(reply) + "\n" + TIMEOUT + "\n"
    result, meta, calls, executions = run_trial(
        runner, (code, "", diagnostic), previous=True
    )
    assert len(calls) == 2
    assert executions == 1
    assert meta["exit_code"] != 0
    assert meta["iterations"] == 2
    assert result["parsed_json"] == reply
    assert meta["stderr"] == diagnostic
    assert [item["command"] for item in meta["harbor_executions"]] == ["printf ok"]


@pytest.mark.parametrize(
    "noise", ["", '{"level":"warn","meta":{"retry":1}}', '{"payloads":[{"text":"  "}]}']
)
def test_no_reply_still_gets_one_retry(runner, noise):
    result, _, calls, executions = run_trial(
        runner, (-9, "", noise + "\n" + TIMEOUT), recover=True
    )
    assert result["returncode"] == 0
    assert calls[0] == calls[1]
    assert len(calls) == 3 and executions == 1


def test_good_stderr_reply_without_a_timeout_still_reaches_harbor(runner):
    reply = json.dumps({"payloads": [{"text": COMMAND}]})
    result, _, calls, executions = run_trial(runner, (0, "", reply))
    assert result["returncode"] == 0
    assert len(calls) == 2 and executions == 1
