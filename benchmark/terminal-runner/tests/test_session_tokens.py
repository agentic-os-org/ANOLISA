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

"""Check that only complete usage records advance the trial's token counters."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest


def _message(**usage: object) -> bytes:
    return json.dumps({"type": "message", "message": {"usage": usage}}).encode()


def _collect(runner: Any, root: Path, *rows: bytes) -> dict[str, Any] | None:
    path = root / "agents/main/sessions/trial.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\n".join(rows))
    return runner.OpenClawExternalAgent()._collect_session_tokens(
        str(root), "main", "trial"
    )


@pytest.mark.parametrize(
    "bad_row",
    [
        _message(input=1000, output="bad", totalTokens=10),
        _message(input=-1, output=1, totalTokens=10),
        _message(input=1, output=True, totalTokens=10),
        _message(input=1, output=1, totalTokens=True),
        _message(input=1.5, output=1, totalTokens=10),
        _message(input=float("nan"), output=1, totalTokens=10),
        b"[]",
        b'{"type":"message","message":["invalid"]}',
        b'{"type":"message","message":{"usage":"invalid"}}',
        b"\xff",
        b'{"type":"message",',
    ],
)
def test_rejected_row_changes_neither_totals_nor_deltas(
    runner: Any, tmp_path: Path, bad_row: bytes
) -> None:
    report = _collect(
        runner,
        tmp_path,
        _message(input=8, output=2, totalTokens=10),
        bad_row,
        _message(input=7, output=3, totalTokens=10),
    )
    assert report is not None
    assert report["num_rounds"] == 2
    assert report["total_input"] == 15
    assert report["total_output"] == 5
    assert report["total_tokens"] == 20
    assert report["avg_input_delta"] == -1
    rounds = report["rounds"]
    assert [r["round"] for r in rounds] == [1, 2]
    assert [r["input_delta"] for r in rounds] == [8, -1]
    assert [r["cumulative"] for r in rounds] == [10, 20]


def test_keep_existing_counter_defaults_and_total_gate(
    runner: Any, tmp_path: Path
) -> None:
    report = _collect(
        runner,
        tmp_path,
        _message(input=4.0, totalTokens=6),
        _message(input=20, output=3, totalTokens=0),
        _message(output=1, totalTokens=1),
    )
    assert report is not None
    assert report["num_rounds"] == 2
    assert report["total_tokens"] == 5
    assert report["final_input"] == 0


def test_no_usable_round_omits_report(runner: Any, tmp_path: Path) -> None:
    assert _collect(runner, tmp_path, _message(input=True, totalTokens=1)) is None


@pytest.mark.parametrize("usage_source", ["transcript", "cli", "both", "partial-transcript", "neither"])
def test_trial_populates_harbor_token_fields(runner: Any, usage_source: str) -> None:
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "fixture"
    counts = [
        {"input": 48, "cacheRead": 12, "cacheWrite": 5, "output": 7},
        {"input": 100, "cacheRead": 20, "output": 3},
    ]
    replies = ["```bash\nprintf done\n```", "TASK_COMPLETE"]

    def invoke(cmd: list[str], extra_env: Any) -> tuple[int, str, str]:
        index = 2 - len(replies)
        if index == 0 and usage_source in ("transcript", "both", "partial-transcript"):
            profile = cmd[cmd.index("--profile") + 1]
            session = Path.home() / f".openclaw-{profile}/agents/main/sessions/trial.jsonl"
            session.parent.mkdir(parents=True)
            rows = [_message(**row, totalTokens=sum(row.values())) for row in counts]
            if usage_source == "partial-transcript":
                rows[-1] = b'{"type":"message",'
            session.write_bytes(b"\n".join(rows))
        agent_meta: dict[str, Any] = {"sessionId": "trial"}
        if usage_source in ("cli", "both", "partial-transcript"):
            agent_meta["usage"] = counts[index]
        elif usage_source == "neither":
            agent_meta["usage"] = {"input": True, "output": -1}
        reply = {"meta": {"agentMeta": agent_meta}, "payloads": [{"text": replies.pop(0)}]}
        return 0, json.dumps(reply), ""

    agent._sync_run_openclaw = Mock(side_effect=invoke)
    agent._env_exec = AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout="done", stderr=""))
    context = SimpleNamespace(n_input_tokens=None, n_cache_tokens=None, n_output_tokens=None)
    asyncio.run(agent.run("Print done", object(), context))

    observed = (context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens)
    assert observed == ((None, None, None) if usage_source == "neither" else (180, 32, 10))
    if usage_source in ("transcript", "both"):
        assert context.metadata["session_tokens"]["total_input"] == 148
        assert context.metadata["session_tokens"]["total_tokens"] == 158
    elif usage_source == "partial-transcript":
        assert context.metadata["session_tokens"]["num_rounds"] == 1
    else:
        assert "session_tokens" not in context.metadata
