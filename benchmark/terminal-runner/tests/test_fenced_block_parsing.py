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

"""Regression tests for fenced code block extraction and TASK_COMPLETE detection."""

from __future__ import annotations

import asyncio
import json
import types
from typing import Any
from unittest.mock import AsyncMock

import pytest


def _reply(text: str, *, session_id: str = "fence-session") -> tuple[int, str, str]:
    return (
        0,
        json.dumps(
            {
                "meta": {"agentMeta": {"sessionId": session_id}},
                "payloads": [{"text": text}],
            }
        ),
        "",
    )


def test_extract_preserves_midline_triple_backticks_in_shell_commands(
    runner: Any,
) -> None:
    cmd1 = "printf '```json\\n{\"ok\": true}\\n```\\n' > /app/report.md"
    cmd2 = 'echo "```" > /app/fence.txt'
    text = f"```bash\n{cmd1}\n```\n\n```sh\n{cmd2}\n```\n"

    cmds = runner.OpenClawExternalAgent._extract_commands_from_text(text)
    assert cmds == [cmd1, cmd2]


@pytest.mark.parametrize("fence", ["````", "~~~", "~~~~"])
def test_extract_supports_extended_and_tilde_shell_fences_with_nested_backticks(
    runner: Any, fence: str
) -> None:
    heredoc = (
        "cat <<'EOF' > /app/README.md\n" "```python\n" 'print("hello")\n' "```\n" "EOF"
    )
    text = f"Write the guide:\n{fence}bash\n{heredoc}\n{fence}\n"

    cmds = runner.OpenClawExternalAgent._extract_commands_from_text(text)
    assert cmds == [heredoc]


def test_extract_ignores_nested_bash_inside_non_shell_fence(runner: Any) -> None:
    text = (
        "Here is documentation only:\n"
        "````markdown\n"
        "Example command:\n"
        "```bash\n"
        "rm -rf /important\n"
        "```\n"
        "````\n"
        "~~~markdown\n"
        "```sh\n"
        "echo should-not-run\n"
        "```\n"
        "~~~\n"
    )

    cmds = runner.OpenClawExternalAgent._extract_commands_from_text(text)
    assert cmds == []


def test_extract_checks_shell_language_token_and_closing_fence_rules(
    runner: Any,
) -> None:
    text = (
        "```shellcheck\n"
        "echo ignored-lang\n"
        "```\n"
        '```bash title="step-1"\n'
        "echo with-info\n"
        "````\n"
        "```bash\n"
        "echo truncated-without-close\n"
    )

    cmds = runner.OpenClawExternalAgent._extract_commands_from_text(text)
    assert cmds == ["echo with-info"]


def test_extract_does_not_close_on_escaped_trailing_backticks(runner: Any) -> None:
    text = "```bash\necho \\```\necho after\n```\n"

    cmds = runner.OpenClawExternalAgent._extract_commands_from_text(text)
    assert cmds == ["echo \\```\necho after"]


def test_extract_preserves_trailing_tildes_and_multiline_trailing_backticks(
    runner: Any,
) -> None:
    text = (
        "~~~bash\n"
        "echo ~~~\n"
        "~~~\n"
        "```bash\n"
        "cat <<'EOF' > /app/notes.txt\n"
        "literal suffix ```\n"
        "EOF\n"
        "```\n"
    )

    cmds = runner.OpenClawExternalAgent._extract_commands_from_text(text)
    assert cmds == [
        "echo ~~~",
        "cat <<'EOF' > /app/notes.txt\nliteral suffix ```\nEOF",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "````bash\ncat <<'EOF' > /app/GUIDE.md\n```\nTASK_COMPLETE\n```\nEOF\n````\n",
            False,
        ),
        (
            "~~~bash\necho TASK_COMPLETE\n~~~\n",
            False,
        ),
        (
            "```bash\necho TASK_COMPLETE",
            False,
        ),
        (
            "Use ```TASK_COMPLETE``` only when finished.",
            False,
        ),
        (
            "```bash\necho done\n```\nTASK_COMPLETE\n",
            True,
        ),
        (
            "~~~sh\necho done\n~~~\nAll steps finished. TASK_COMPLETE",
            True,
        ),
    ],
)
def test_task_complete_ignores_nested_tilde_and_unclosed_fences(
    runner: Any, text: str, expected: bool
) -> None:
    assert runner._has_affirmative_task_complete(text) is expected


@pytest.mark.parametrize(
    "intermediate",
    [
        "<!-- TASK_COMPLETE -->\nStill checking.",
        "Still checking. <!-- TASK_COMPLETE -->",
        "Checking the next case.\n  <!--\nTASK_COMPLETE\n  -->",
        "<!-- Example only\n```bash\nprintf example\n```\n-->\nStill checking.",
        "<!-- Unfinished example\n~~~sh\nprintf example\n~~~\nTASK_COMPLETE",
    ],
)
def test_trial_ignores_examples_inside_comment_blocks(
    runner: Any, monkeypatch: pytest.MonkeyPatch, intermediate: str
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "4")
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "comment-block"
    agent._harbor_container_id = "trial"
    replies = iter(
        [
            _reply("```bash\nprintf first\n```"),
            _reply(intermediate),
            _reply("```bash\nprintf second\n```"),
            _reply("TASK_COMPLETE"),
        ]
    )
    agent._sync_run_openclaw = lambda *args, **kwargs: next(replies)
    agent._env_exec = AsyncMock(
        return_value=types.SimpleNamespace(exit_code=0, stdout="ok", stderr="")
    )
    result = asyncio.run(agent._run_agent_loop("task", object()))
    assert result["returncode"] == 0
    assert [e["command"] for e in result["harbor_executions"]] == [
        "printf first",
        "printf second",
    ]
    assert result["iterations"] == 4


@pytest.mark.parametrize(
    "text",
    [
        "Still checking. <!--\n```bash\nprintf example\n```\n-->",
        "Still checking. <!--\n\nTASK_COMPLETE\n-->",
        "Notes. <!-- first --> More. <!--\nTASK_COMPLETE",
        "Notes. <!-- `sample\n\nTASK_COMPLETE\n` -->",
        "Notes. `unmatched\n\nExample <!--`\n~~~sh\nprintf hidden\n~~~\n-->",
    ],
)
def test_comment_after_prose_hides_examples(runner: Any, text: str) -> None:
    assert runner.OpenClawExternalAgent._extract_commands_from_text(text) == []
    assert not runner._has_affirmative_task_complete(text)


def test_comment_after_prose_preserves_visible_text_and_fences(runner: Any) -> None:
    command = "printf '<!--'"
    text = (
        "Example. <!--\n~~~sh\nprintf example\n~~~\n--> TASK_COMPLETE\n"
        f"```bash\n{command}\n```"
    )
    assert runner.OpenClawExternalAgent._extract_commands_from_text(text) == [command]
    assert runner._has_affirmative_task_complete(text)
    assert runner._has_affirmative_task_complete("TASK_COMPLETE <!--\nnotes")


@pytest.mark.parametrize(
    "literal",
    ["`<!--`", "`wrapped\nexample <!--`", "`wrapped <!--\nexample`"],
)
def test_inline_comment_delimiter_stays_literal(runner: Any, literal: str) -> None:
    text = f"See {literal}. TASK_COMPLETE\n```sh\nprintf visible\n```"
    assert runner._has_affirmative_task_complete(text)
    assert runner.OpenClawExternalAgent._extract_commands_from_text(text) == [
        "printf visible"
    ]


def test_comment_examples_do_not_hide_real_commands_or_completion(runner: Any) -> None:
    command = "cat <<'EOF'\n<!-- TASK_COMPLETE -->\nEOF"
    text = f"<!-- example -->\n~~~bash\n{command}\n~~~\nTASK_COMPLETE"
    assert runner.OpenClawExternalAgent._extract_commands_from_text(text) == [command]
    assert runner._has_affirmative_task_complete(text)
    assert runner._has_affirmative_task_complete("<!-- ignore --> TASK_COMPLETE")
    assert not runner._has_affirmative_task_complete(
        "<!-- note --> <!-- TASK_COMPLETE -->"
    )


def test_agent_loop_executes_four_backtick_heredoc_containing_task_complete(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "5")
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "fence-heredoc"
    agent._harbor_container_id = "cid-1"

    heredoc = "cat <<'EOF' > /app/GUIDE.md\n" "```\n" "TASK_COMPLETE\n" "```\n" "EOF"
    replies = [
        _reply("```bash\necho init\n```"),
        _reply(f"````bash\n{heredoc}\n````"),
        _reply("TASK_COMPLETE"),
    ]
    agent._sync_run_openclaw = lambda cmd, env=None, cancelled=None: replies.pop(0)
    agent._env_exec = AsyncMock(
        return_value=types.SimpleNamespace(exit_code=0, stdout="ok", stderr="")
    )

    result = asyncio.run(agent._run_agent_loop("write guide", object()))
    assert result["returncode"] == 0
    assert [entry["command"] for entry in result["harbor_executions"]] == [
        "echo init",
        heredoc,
    ]


def test_agent_loop_reprompts_instead_of_completing_on_unclosed_fence(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "5")
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "fence-unclosed"
    agent._harbor_container_id = "cid-1"

    replies = [
        _reply("```bash\necho step1\n```"),
        _reply("```bash\necho TASK_COMPLETE"),
        _reply("```bash\necho step2\n```"),
        _reply("TASK_COMPLETE"),
    ]
    agent._sync_run_openclaw = lambda cmd, env=None, cancelled=None: replies.pop(0)
    agent._env_exec = AsyncMock(
        return_value=types.SimpleNamespace(exit_code=0, stdout="ok", stderr="")
    )

    result = asyncio.run(agent._run_agent_loop("complete task", object()))
    assert result["returncode"] == 0
    assert [entry["command"] for entry in result["harbor_executions"]] == [
        "echo step1",
        "echo step2",
    ]
