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

"""The model needs the end of a long command result to act on a failure."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest


def _trial(runner, tmp_path, monkeypatch, results, *, echo=None):
    agent = runner.OpenClawExternalAgent(logs_dir=tmp_path / "logs")
    agent._profile_name = "checks"
    agent._harbor_container_id = "trial"
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "3")
    if echo:
        monkeypatch.setenv(f"OPENCLAW_MAX_{echo}_BYTES", "8192")
    commands = [f"make check-{i}" for i in range(len(results))]
    prompts = []

    def invoke(argv, *args):
        prompts.append(argv[argv.index("--message") + 1])
        if len(prompts) == 1:
            text = "\n".join("```bash\n" + command + "\n```" for command in commands)
        elif len(prompts) == 2 and "FAIL: missing index" in prompts[-1]:
            text = "```bash\nmake index\n```"
        else:
            text = "TASK_COMPLETE"
        reply = {"payloads": [{"text": text}]}
        if echo:
            reply["meta"] = {"finalPromptText": prompts[-1]}
        raw = json.dumps(reply, ensure_ascii=False)
        return (0, "", raw) if echo == "STDERR" else (0, raw, "")

    monkeypatch.setattr(agent, "_sync_run_openclaw", invoke)
    execute = AsyncMock(
        side_effect=[
            *results,
            SimpleNamespace(return_code=0, stdout="rebuilt", stderr=""),
        ]
    )
    context = SimpleNamespace()
    asyncio.run(agent.run("Check the index", SimpleNamespace(exec=execute), context))
    return prompts, context.metadata["harbor_executions"]


@pytest.mark.parametrize(
    ("stream", "limit", "record_limit"), [("stdout", 2000, 5000), ("stderr", 500, 1000)]
)
@pytest.mark.parametrize("over", [1, 6000])
def test_tail_can_drive_a_repair_without_changing_execution_history(
    runner, tmp_path, monkeypatch, stream, limit, record_limit, over
):
    start, end = "START: validation\n", "\nFAIL: missing index"
    value = start + "." * (limit + over - len(start) - len(end)) + end
    result = SimpleNamespace(return_code=2, stdout="", stderr="")
    setattr(result, stream, value)
    prompts, records = _trial(runner, tmp_path, monkeypatch, [result])
    assert [item["command"] for item in records] == ["make check-0", "make index"]
    assert records[0][stream] == value[:record_limit]
    assert records[0]["returncode"] == 2
    feedback = prompts[1]
    assert start in feedback and end in feedback
    assert feedback.count("[truncated]") == 1
    excerpt = feedback[feedback.index(start) : feedback.index(end) + len(end)]
    assert len(excerpt) <= limit
    assert "rebuilt" in prompts[2] and end not in prompts[2]


@pytest.mark.parametrize("length", [0, 499, 500])
def test_fitting_results_keep_original_text(runner, tmp_path, monkeypatch, length):
    out, err = "界" * (1500 + length), "é" * length
    prompts, records = _trial(
        runner,
        tmp_path,
        monkeypatch,
        [SimpleNamespace(return_code=0, stdout=out, stderr=err)],
    )
    assert f"Output:\n{out}\nErrors:\n{err}" in prompts[1]
    assert "[truncated]" not in prompts[1]
    assert records[0]["stdout"] == out and records[0]["stderr"] == err


def test_nul_separators_survive_feedback_and_history(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two records must not turn into a single filename or a repair instruction.
    out, err = "a.txt\x00b.txt\x00", "FAIL:\x00 missing index"
    prompts, records = _trial(
        runner,
        tmp_path,
        monkeypatch,
        [SimpleNamespace(return_code=0, stdout=out, stderr=err)],
    )
    assert len(prompts) == 2
    assert "\x00" not in prompts[1]
    assert "Output:\na.txt␀b.txt␀\nErrors:\nFAIL:␀ missing index" in prompts[1]
    saved = json.loads(json.dumps(records))
    assert saved[0]["stdout"] == out
    assert saved[0]["stderr"] == err


@pytest.mark.parametrize("echo", ["STDOUT", "STDERR"])
def test_nul_rendering_counts_toward_echo_budget(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, echo: str
) -> None:
    out = "first\x00" + "\x00" * 5000 + "last\x00"
    result = SimpleNamespace(return_code=0, stdout=out, stderr="")
    prompts, records = _trial(runner, tmp_path, monkeypatch, [result] * 2, echo=echo)
    feedback = prompts[1]
    assert feedback.count("first␀") == feedback.count("last␀") == 2
    assert "\x00" not in feedback
    assert len(json.dumps(feedback, ensure_ascii=False).encode()) < 8192
    assert records[0]["stdout"] == out[:5000]


@pytest.mark.parametrize("echo", ["STDOUT", "STDERR", None])
def test_tails_survive_shared_byte_budget(runner, tmp_path, monkeypatch, echo):
    count = 6 if echo else 30
    results = [
        SimpleNamespace(
            return_code=i,
            stdout=f"out-{i}:" + "界" * 6200 + f":last-out-{i}!",
            stderr=f"err-{i}:" + '"\n\\' * 710 + f":last-err-{i}!",
        )
        for i in range(count)
    ]
    prompts, records = _trial(runner, tmp_path, monkeypatch, results, echo=echo)
    assert len(prompts) == 2
    feedback = prompts[1]
    assert len(feedback.encode()) <= 131071
    if echo:
        assert len(json.dumps(feedback, ensure_ascii=False).encode()) < 8192
    assert "\ufffd" not in feedback
    assert feedback.count("[truncated]") == 2 * count
    for i, record in enumerate(records):
        assert f"Command: make check-{i}\nExit code: {i}\nOutput:\nout-{i}:" in feedback
        assert f":last-out-{i}!\nErrors:\nerr-{i}:" in feedback
        assert f":last-err-{i}!" in feedback
        assert record["stdout"] == results[i].stdout[:5000]
        assert record["stderr"] == results[i].stderr[:1000]


@pytest.mark.parametrize("reverse", [False, True])
def test_uneven_encoded_widths_do_not_repeat_the_marker(
    runner, tmp_path, monkeypatch, reverse
):
    left, right = "a" * 4000, "🟢" * 4000
    if reverse:
        left, right = right, left
    result = SimpleNamespace(
        return_code=0, stdout="FIRST" + left + right + "LAST", stderr=""
    )
    prompts, _ = _trial(runner, tmp_path, monkeypatch, [result, result], echo="STDOUT")
    assert prompts[1].count("[truncated]") == 2
    assert prompts[1].count("FIRST") == prompts[1].count("LAST") == 2
    assert len(prompts[1].encode()) < 8192


@pytest.mark.parametrize("echo", [None, "STDOUT", "STDERR"])
def test_surrogate_output_can_reach_the_next_turn(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, echo: str | None
) -> None:
    out, err = "file-\udcff.txt", "bad \ud800 line"
    prompts, records = _trial(
        runner, tmp_path, monkeypatch,
        [SimpleNamespace(return_code=1, stdout=out, stderr=err)], echo=echo,
    )
    assert len(prompts) == 2
    prompts[1].encode("utf-8")
    assert r"file-\udcff.txt" in prompts[1]
    assert r"bad \ud800 line" in prompts[1]
    assert records[0]["stdout"] == out
    assert records[0]["stderr"] == err
