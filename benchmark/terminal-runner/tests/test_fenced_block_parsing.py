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


@pytest.mark.parametrize(
    ("source", "indent", "fence"),
    [
        ("payload", "  ", "~~~"),
        ("finalAssistantVisibleText", "   ", "```"),
        ("finalAssistantRawText", " ", "````"),
    ],
)
def test_indented_fence_keeps_heredoc_terminator_at_column_one(
    runner: Any, source: str, indent: str, fence: str
) -> None:
    command = "cat <<'EOF'\nresult\n    nested\nEOF\nprintf checked"
    lines = [f"{fence}bash", *command.splitlines(), fence]
    text = "\r\n".join(indent + line for line in lines)
    reply = (
        {"payloads": [{"text": text}]}
        if source == "payload"
        else {"meta": {source: text}}
    )
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "indented-fence"
    agent._run_openclaw = AsyncMock(
        side_effect=[(0, json.dumps(reply), ""), _reply("TASK_COMPLETE")]
    )
    execute = AsyncMock(return_value=types.SimpleNamespace(return_code=0))
    environment = types.SimpleNamespace(exec=execute)
    result = asyncio.run(agent._run_agent_loop("task", environment))
    execute.assert_awaited_once_with(command)
    assert result["returncode"] == 0
    assert result["harbor_executions"][0]["command"] == command


def test_each_fence_removes_only_its_own_leading_spaces(runner: Any) -> None:
    text = (
        "1. Write the file\n"
        "   ```sh\n   cat <<'EOF'\n x\n   \titem \n    \nEOF\n   ```\n"
        " ```bash\n printf done```\n"
        "~~~bash\n  printf next\n~~~"
    )
    assert runner.OpenClawExternalAgent._extract_commands_from_text(text) == [
        "cat <<'EOF'\nx\n\titem \n \nEOF",
        "printf done",
        "  printf next",
    ]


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
    "reference",
    [
        "[report](https://example.org/status#TASK_COMPLETE)",
        "[notes](../docs/TASK_COMPLETE.md)",
        "[notes][log]\n\n[log]: ../TASK_COMPLETE.md\n\nMore",
        '[notes][log]\n\n[log]: report.md "TASK_COMPLETE"\n\nMore',
        "[notes][log]\n\n  [log]: <logs/TASK_COMPLETE flag.txt>\n\nMore",
        '[results](report.md "TASK_COMPLETE")',
        "[log](results(2)/TASK_COMPLETE.txt)",
        "[trace](<reports/TASK_COMPLETE flag.txt>)",
    ],
)
def test_link_target_does_not_complete_a_trial(
    runner: Any, monkeypatch: pytest.MonkeyPatch, reference: str
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "4")
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "linked-report"
    agent._run_openclaw = AsyncMock(
        side_effect=[
            _reply("```bash\nprintf first\n```"),
            _reply(f"See {reference}. Still checking."),
            _reply("```bash\nprintf second\n```"),
            _reply("TASK_COMPLETE"),
        ]
    )
    execute = AsyncMock(return_value=types.SimpleNamespace(return_code=0))
    result = asyncio.run(
        agent._run_agent_loop("task", types.SimpleNamespace(exec=execute))
    )
    assert result["returncode"] == 0
    assert [row["command"] for row in result["harbor_executions"]] == [
        "printf first",
        "printf second",
    ]


@pytest.mark.parametrize(
    ("text", "done"),
    [
        ("[TASK_COMPLETE](report.md)", True),
        ("[log]: report.md\n\nTASK_COMPLETE", True),
        ("[TASK_COMPLETE][log]\n\n[log]: report.md", True),
        ("[log]: report.md TASK_COMPLETE", True),
        ("[log](TASK_COMPLETE.md) Done. TASK_COMPLETE", True),
        ("[log](not-ready) TASK_COMPLETE", True),
        ("TASK_[COMPLETE](report.md)", False),
        ("TASK_COMPLETE: [false](details.md)", False),
        ("[report](missing-close TASK_COMPLETE", True),
        ("Read `[TASK_COMPLETE](details.md)`.", False),
    ],
)
def test_visible_status_survives_link_parsing(
    runner: Any, text: str, done: bool
) -> None:
    assert runner._has_affirmative_task_complete(text) is done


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
