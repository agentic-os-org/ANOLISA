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

"""Hardening regression tests for terminal-runner OpenClawExternalAgent."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import stat
import sys
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest


def _reply(text: str, *, session_id: str = "sess-1") -> tuple[int, str, str]:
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


# ---------------------------------------------------------------------------
# 1. Safe integer env parsing, stderr cap, POSIX process-tree kill & retry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env_val", "expected"),
    [
        ("not-a-number", 42),
        ("0", 42),
        ("-5", 42),
        ("   ", 42),
        ("15", 15),
    ],
)
def test_parse_env_int_handles_malformed_and_out_of_range_values(
    runner: Any, monkeypatch: pytest.MonkeyPatch, env_val: str, expected: int
) -> None:
    monkeypatch.setenv("TEST_INT_GUARD", env_val)
    assert runner._parse_env_int("TEST_INT_GUARD", 42, minimum=1) == expected


def test_parse_env_int_allows_zero_when_minimum_is_zero(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "0")
    assert runner._parse_env_int("OPENCLAW_MAX_ITERATIONS", 5, minimum=0) == 0
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "-1")
    assert runner._parse_env_int("OPENCLAW_MAX_ITERATIONS", 5, minimum=0) == 5


def test_run_agent_loop_survives_invalid_env_integers(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCLAW_TIMEOUT", "abc")
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "-3")
    monkeypatch.setenv("DOCKER_EXEC_TIMEOUT", "NaN")

    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "env-bad"
    agent._harbor_container_id = "cid-1"
    seen_cmds: list[list[str]] = []
    replies = [_reply("```bash\necho ok\n```"), _reply("TASK_COMPLETE")]

    def fake_run(
        cmd: list[str], extra_env: Any = None, cancelled: Any = None
    ) -> tuple[int, str, str]:
        seen_cmds.append(list(cmd))
        return replies.pop(0)

    agent._sync_run_openclaw = fake_run
    env = types.SimpleNamespace(
        exec=AsyncMock(return_value=types.SimpleNamespace(exit_code=0, stdout="ok", stderr=""))
    )
    result = asyncio.run(agent._run_agent_loop("do work", env))
    assert result["returncode"] == 0
    assert seen_cmds[0][seen_cmds[0].index("--timeout") + 1] == "600"


@pytest.mark.parametrize("limit", ["1", "invalid"])
def test_trial_limits_bound_agent_loop(
    runner: Any, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "1" if limit == "invalid" else "3")
    agent = runner.OpenClawExternalAgent(
        extra_env={"OPENCLAW_MAX_ITERATIONS": limit, "OPENCLAW_TIMEOUT": "41"}
    )
    agent._profile_name = "trial-limits"
    invoke = AsyncMock(side_effect=[_reply("thinking"), _reply("thinking"), _reply("thinking")])
    monkeypatch.setattr(agent, "_run_openclaw", invoke)
    result = asyncio.run(agent._run_agent_loop("task", object()))
    assert result["stderr"] == "Max iterations reached"
    assert invoke.await_count == 1
    cmd = invoke.await_args.args[0]
    assert cmd[cmd.index("--timeout") + 1] == "41"
    assert os.environ["OPENCLAW_TIMEOUT"] == "6"


def test_trial_limits_reach_subprocess_guards(runner: Any) -> None:
    cmd = [sys.executable, "-c", "print('12345')"]
    run = runner.OpenClawExternalAgent._sync_run_openclaw
    rc, _, error = run(cmd, {"OPENCLAW_MAX_STDOUT_BYTES": "4"})
    assert rc != 0
    assert "stdout exceeded 4B" in error
    assert run(cmd)[0] == 0


def test_api_hang_with_zero_returncode_triggers_single_retry_and_recovers(
    runner: Any,
) -> None:
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "zero-hang"
    agent._harbor_container_id = "cid-1"
    replies = [
        (0, "", "\nOpenClaw: no stdout for 1s (likely API hang)\n"),
        _reply("```bash\necho recovered\n```"),
        _reply("TASK_COMPLETE"),
    ]
    calls = 0

    def fake_run(
        cmd: list[str], extra_env: Any = None, cancelled: Any = None
    ) -> tuple[int, str, str]:
        nonlocal calls
        calls += 1
        return replies.pop(0)

    agent._sync_run_openclaw = fake_run
    agent._env_exec = AsyncMock(
        return_value=types.SimpleNamespace(exit_code=0, stdout="recovered", stderr="")
    )
    result = asyncio.run(agent._run_agent_loop("task", object()))
    assert calls == 3
    assert result["returncode"] == 0
    assert len(result["harbor_executions"]) == 1


def test_repeated_zero_exit_api_hang_fails_with_nonzero_returncode(
    runner: Any,
) -> None:
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "zero-hang-twice"
    agent._harbor_container_id = "cid-1"
    hang = (0, "", "\nOpenClaw: no stdout for 1s (likely API hang)\n")
    replies = [hang, hang]
    calls = 0

    def fake_run(
        cmd: list[str], extra_env: Any = None, cancelled: Any = None
    ) -> tuple[int, str, str]:
        nonlocal calls
        calls += 1
        return replies.pop(0)

    agent._sync_run_openclaw = fake_run
    result = asyncio.run(agent._run_agent_loop("task", object()))
    assert calls == 2
    assert result["returncode"] == -1


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX fork and killpg")
def test_sync_run_openclaw_kills_descendant_process_group_on_timeout(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    monkeypatch.setattr(runner.OpenClawExternalAgent, "_OPENCLAW_TIMEOUT_SEC", 1)
    monkeypatch.setenv("OPENCLAW_TIMEOUT", "1")
    monkeypatch.setenv("OPENCLAW_NO_OUTPUT_TIMEOUT", "10")
    code = f"""
import os, time
pid = os.fork()
if pid == 0:
    with open({str(pid_file)!r}, "w") as f:
        f.write(str(os.getpid()))
    time.sleep(30)
    os._exit(0)
os.write(1, b"started\\n")
time.sleep(30)
"""
    rc, stdout, _ = runner.OpenClawExternalAgent._sync_run_openclaw(
        [sys.executable, "-c", code]
    )
    assert rc == -signal.SIGKILL
    assert stdout == "started\n"
    assert pid_file.is_file()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())

    # Give kernel a brief moment to finalize SIGKILL delivery to the process group
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert not alive, f"descendant pid {grandchild_pid} leaked after timeout"


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX pipes/select")
def test_sync_run_openclaw_enforces_stderr_byte_cap(
    runner: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(runner.OpenClawExternalAgent, "_OPENCLAW_TIMEOUT_SEC", 10)
    monkeypatch.setenv("OPENCLAW_TIMEOUT", "10")
    monkeypatch.setenv("OPENCLAW_NO_OUTPUT_TIMEOUT", "10")
    monkeypatch.setenv("OPENCLAW_MAX_STDERR_BYTES", "16384")
    code = "import os; os.write(1, b'ok'); [os.write(2, b'e' * 8192) for _ in range(100)]"
    rc, _, stderr = runner.OpenClawExternalAgent._sync_run_openclaw(
        [sys.executable, "-c", code]
    )
    assert rc != 0 or "stderr exceeded" in caplog.text
    assert 16384 < len(stderr) <= 16384 + 16384
    assert "stderr exceeded" in caplog.text


# ---------------------------------------------------------------------------
# 2. Host config isolation, null/malformed JSON tolerance & 0o600 permissions
# ---------------------------------------------------------------------------


def test_host_config_null_fields_bom_and_private_permissions(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    oc_dir = tmp_path / ".openclaw"
    oc_dir.mkdir()
    # BOM + null nested sections + non-dict provider entry
    host_cfg = {
        "agents": None,
        "models": {"providers": {"broken": "not-a-dict", "empty": {"apiKey": ""}}},
    }
    (oc_dir / "openclaw.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps(host_cfg).encode("utf-8")
    )

    models_dir = oc_dir / "agents" / "main" / "agent"
    models_dir.mkdir(parents=True)
    (models_dir / "models.json").write_text(
        json.dumps({"providers": {"ok": {"apiKey": "sk-secret"}, "bad": None}}),
        encoding="utf-8",
    )

    monkeypatch.setenv("CUSTOM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("CUSTOM_API_KEY", "sk-injected")

    agent = runner.OpenClawExternalAgent(model_name="custom/my-model")
    agent._profile_name = "cfg-null"
    agent._harbor_container_id = "cid-1"
    replies = [_reply("```bash\necho hi\n```"), _reply("TASK_COMPLETE")]
    agent._sync_run_openclaw = lambda cmd, env=None, cancelled=None: replies.pop(0)
    agent._env_exec = AsyncMock(
        return_value=types.SimpleNamespace(exit_code=0, stdout="hi", stderr="")
    )

    result = asyncio.run(agent._run_agent_loop("task", object()))
    assert result["returncode"] == 0

    trial_cfg_path = Path(result["openclaw_profile_dir"]) / "openclaw.json"
    trial_models_path = (
        Path(result["openclaw_profile_dir"]) / "agents" / "main" / "agent" / "models.json"
    )
    trial_cfg = json.loads(trial_cfg_path.read_text(encoding="utf-8"))
    assert trial_cfg["agents"]["defaults"]["sandbox"] == {"mode": "off"}
    assert trial_cfg["models"]["providers"]["custom"]["apiKey"] == "sk-injected"
    assert "broken" not in trial_cfg["models"]["providers"]

    trial_models = json.loads(trial_models_path.read_text(encoding="utf-8"))
    assert list(trial_models["providers"]) == ["ok", "custom"]
    assert trial_models["providers"]["custom"] == trial_cfg["models"]["providers"]["custom"]

    if os.name == "posix":
        assert stat.S_IMODE(trial_cfg_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(trial_models_path.stat().st_mode) == 0o600


@pytest.mark.parametrize("config", [
    "{corrupt-json",
    '{"ignored":' + "[" * 1500 + "]" * 1500 + "}",
    '{"ignored":' + "9" * 5000 + "}",
    '{"ignored":' + "[" * 600 + "]" * 600 + "}",
], ids=["syntax", "nesting", "integer", "copy"])
@pytest.mark.parametrize("relative", ["openclaw.json", "agents/main/agent/models.json"])
def test_malformed_host_openclaw_json_falls_back_cleanly(
    runner: Any, tmp_path: Path, config: str, relative: str
) -> None:
    oc_dir = tmp_path / ".openclaw"
    source = oc_dir / relative
    source.parent.mkdir(parents=True)
    source.write_text(config, encoding="utf-8")

    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "cfg-corrupt"
    agent._harbor_container_id = "cid-1"
    replies = [_reply("```bash\necho ok\n```"), _reply("TASK_COMPLETE")]
    agent._sync_run_openclaw = lambda cmd, env=None, cancelled=None: replies.pop(0)
    agent._env_exec = AsyncMock(
        return_value=types.SimpleNamespace(exit_code=0, stdout="ok", stderr="")
    )
    result = asyncio.run(agent._run_agent_loop("task", object()))
    assert result["returncode"] == 0
    assert source.read_text(encoding="utf-8") == config


# ---------------------------------------------------------------------------
# 3. Tool calls, fenced bash blocks, multi-brace JSON & TASK_COMPLETE guard
# ---------------------------------------------------------------------------


def test_extract_toolcall_commands_handles_json_string_args_and_function_wrapper(
    runner: Any,
) -> None:
    parsed = {
        "payloads": [
            {
                "content": [
                    {
                        "type": "toolCall",
                        "name": "exec",
                        "arguments": '{"command": "ls -la /app"}',
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "exec",
                            "arguments": '{"command": "cat /etc/os-release"}',
                        },
                    },
                    {
                        "type": "toolCall",
                        "name": "exec",
                        "arguments": "{not-valid-json",
                    },
                ]
            }
        ],
        "meta": {
            "tool_calls": [
                {"name": "exec", "arguments": '{"command": "uname -a"}'},
                {"function": {"name": "exec", "arguments": {"command": "id"}}},
            ]
        },
    }
    cmds = runner.OpenClawExternalAgent._extract_toolcall_commands(parsed)
    assert cmds == ["ls -la /app", "cat /etc/os-release", "uname -a", "id"]


def test_extract_commands_from_text_handles_crlf_indent_uppercase_and_single_line(
    runner: Any,
) -> None:
    text = (
        "Step 1:\r\n"
        "  ```BASH\r\n"
        "echo one\r\n"
        "  ```\r\n"
        "```sh\nls /app```\n"
        "```Shell\n"
        "printf two\n"
        "```\n"
    )
    cmds = runner.OpenClawExternalAgent._extract_commands_from_text(text)
    assert cmds == ["echo one", "ls /app", "printf two"]


def test_try_parse_json_recovers_response_after_brace_bearing_log_prefix(
    runner: Any,
) -> None:
    noisy = (
        "[warn] retrying transport {attempt: 1}\n"
        '{"debug": true}\n'
        '{"meta": {"agentMeta": {"sessionId": "s42"}}, "payloads": [{"text": "TASK_COMPLETE"}]}\n'
        "[info] footer {done}\n"
    )
    parsed = runner.OpenClawExternalAgent._try_parse_json(noisy)
    assert parsed is not None
    assert parsed["meta"]["agentMeta"]["sessionId"] == "s42"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("TASK_COMPLETE", True),
        ("TASK_COMPLETE: false", False),
        ("Status: task_complete = FALSE", False),
        ('{"TASK_COMPLETE": false}', False),
        ('{"TASK_COMPLETE":\n\ntrue}', True),
        ('{"TASK_COMPLETE":\n\n0.01}', True),
        ('{"TASK_COMPLETE":\n\nfalse}\n\nTASK_COMPLETE', True),
        ('{"TASK_COMPLETE":\n\nfalse}\n\n`TASK_COMPLETE`', False),
        ("TASK_COMPLETE\n\n> Status: false", True),
        ('{"TASK_COMPLETE": 0.01}', True),
        ('{"TASK_COMPLETE": -0.1e-3}', True),
        ('{"TASK_COMPLETE": 1e-999}', True),
        ("TASK_COMPLETE: 0.01.", True),
        ("TASK_COMPLETE: -0.001e-3. Done.", True),
        ("TASK_COMPLETE: 0. I checked again. TASK_COMPLETE", True),
        ('{"TASK_COMPLETE": -0.00e-1}\nTASK_COMPLETE', True),
        ('TASK_COMPLETE: "false"', False),
        ("TASK_COMPLETE: true", True),
        ("TASK_COMPLETE: pending_review", True),
        ("TASK_COMPLETE is pending. Checked again. TASK_COMPLETE", True),
        ("TASK_COMPLETE: in progress\nTASK_COMPLETE", True),
        ("**TASK_COMPLETE**: **true**", True),
        ("TASK_COMPLETE: _true_", True),
        ("TASK_COMPLETE: __0.01__", True),
        ("TASK_COMPLETE: _false_positive_", True),
        ("TASK_COMPLETE: __false_", True),
        ("TASK_COMPLETE: _no_. Checked again. TASK_COMPLETE", True),
        ("**TASK_COMPLETE:** false", False),
        ("TASK_COMPLETE: `false`", False),
        ("TASK_COMPLETE: **null**.\nTASK_COMPLETE", True),
        ("Read `TASK_COMPLETE: true` first.", False),
        ("TASK_COMPLETE:\nfalse\nTASK_COMPLETE", True),
        ("TASK_COMPLETE\nNo further work.", True),
        ("TASK_COMPLETE: false. Checked again. TASK_COMPLETE", True),
        ("The expected marker is `TASK_COMPLETE`. Still testing.", False),
        ("> TASK_COMPLETE", False),
        ("The literal is ``echo `TASK_COMPLETE` ``.", False),
        ("The log says `status:\nTASK_COMPLETE`. Still testing.", False),
        ("Read ``status:\n`flag` TASK_COMPLETE`` first.", False),
        ("Read `TASK_COMPLETE\nexample` first.", False),
        ("Read `status:\nTASK_COMPLETE` first. TASK_COMPLETE", True),
        ("Unclosed `sample\n\nTASK_COMPLETE\nend`", True),
        ("> Example `status:\nTASK_COMPLETE\n> end`", True),
        ("Checked `status`. TASK_COMPLETE", True),
        ("~~TASK_COMPLETE~~", False),
        ("~~TASK_COMPLETE: `true`~~", False),
        ("~~`old` TASK_COMPLETE~~", False),
        ("~~TASK_COMPLETE: `true`~~ Rechecked. TASK_COMPLETE", True),
        ("~~Done: task_complete~~ Still checking.", False),
        ("~~Old status:\nTASK_COMPLETE~~", False),
        ("~~TASK_COMPLETE~~ Rechecked. TASK_COMPLETE", True),
        ("~~Old status\n\nTASK_COMPLETE\nend~~", True),
        (r"\~~TASK_COMPLETE~~", True),
        ("`~~` TASK_COMPLETE `~~`", True),
        ("~~old~~ TASK_COMPLETE ~~other~~", True),
        ("All checks passed.\nTASK_COMPLETE.", True),
        ("Do NOT output TASK_COMPLETE yet, still verifying.", False),
        ("I cannot say TASK_COMPLETE before running tests.", False),
        ("Never emit TASK_COMPLETE without checking.", False),
        ("I didn't skip the tests. TASK_COMPLETE", True),
        ("I won't make more edits; TASK_COMPLETE", True),
        ("```bash\necho TASK_COMPLETE\n```", False),
        ("Remember not to say TASK_COMPLETE early.\nTASK_COMPLETE", True),
        ("I couldn't report TASK_COMPLETE earlier. All checks pass. TASK_COMPLETE", True),
        ("I did not say TASK_COMPLETE earlier; TASK_COMPLETE", True),
        ("Do not say TASK_COMPLETE. Never emit TASK_COMPLETE before testing.", False),
        ("TASK_COMPLETE is true.", True),
        ("TASK_COMPLETE is false.\nTASK_COMPLETE", True),
        ("TASK_COMPLETE? I cannot confirm TASK_COMPLETE yet.", False),
        ("I cannot say TASK_COMPLETE. Never emit TASK_COMPLETE early. TASK_COMPLETE", True),
        ("Do not say TASK_COMPLETE. TASK_COMPLETE: false", False),
        ("Do not say TASK_COMPLETE. The example is `TASK_COMPLETE`.", False),
        ("I cannot report\nTASK_COMPLETE yet. Now verified. TASK_COMPLETE", True),
        ("I did not need another build\nTASK_COMPLETE", True),
        ("I did not need the report\nTASK_COMPLETE", True),
        ("Do not output\n\nTASK_COMPLETE", True),
        ("I cannot report\n> an example\nTASK_COMPLETE", True),
        ("I cannot report\n```text\nexample\n```\nTASK_COMPLETE", True),
        ("I cannot report\nTASK_COMPLETE yet.\nTASK_COMPLETE = false", False),
        ("Do not emit TASK_COMPLETE.\nNever report\nTASK_COMPLETE yet.", False),
    ],
)
def test_has_affirmative_task_complete_rejects_negated_and_code_mentions(
    runner: Any, text: str, expected: bool
) -> None:
    assert runner._has_affirmative_task_complete(text) is expected


@pytest.mark.parametrize("intermediate", [
    "TASK_COMPLETE: pending",
    "TASK_COMPLETE is still pending.",
    "TASK_COMPLETE = INCOMPLETE",
    "TASK_COMPLETE: **in progress**",
    "TASK_COMPLETE is not yet true.",
    "TASK_COMPLETE is false. Still verifying.",
    "TASK_COMPLETE is **false**",
    "TASK_COMPLETE is not true.",
    "TASK_COMPLETE isn't true yet.",
    "TASK_COMPLETE is still false.",
    "TASK_COMPLETE is `false`.",
    "TASK_COMPLETE: false",
    "TASK_COMPLETE = FALSE",
    "**TASK_COMPLETE**: false",
    "**TASK_COMPLETE:** no",
    "TASK_COMPLETE: **false**",
    "TASK_COMPLETE: _false_",
    "**TASK_COMPLETE**: __no__",
    "TASK_COMPLETE = ___NULL___",
    "TASK_COMPLETE: _-0.00e-1_. Still checking.",
    "TASK_COMPLETE: _`false`_",
    "TASK_COMPLETE: `false`",
    "TASK_COMPLETE = `-0.0`",
    '{"TASK_COMPLETE": 0}',
    '{"TASK_COMPLETE": -0}',
    '{"TASK_COMPLETE": 0.0}',
    '{"TASK_COMPLETE": 0E+3}',
    '{"TASK_COMPLETE": -0.00e-1}',
    "TASK_COMPLETE: 0. I still need to run step 2.",
    "TASK_COMPLETE = 0.0.",
    "TASK_COMPLETE: -0.00e-1.\nRunning step 2 next.",
    'TASK_COMPLETE: null',
    '{"TASK_COMPLETE":\n  false}',
    '{"TASK_COMPLETE":\n\n  false}',
    '{"TASK_COMPLETE"\n \n : 0}',
    '{"TASK_COMPLETE":\r\n \r\nnull}',
    '{"TASK_COMPLETE"\r\n : null}',
    'TASK_COMPLETE =\n  0',
    'TASK_COMPLETE = no',
    "I won't say TASK_COMPLETE until step 2 passes.",
    "I shouldn’t emit TASK_COMPLETE yet.",
    "I can’t report TASK_COMPLETE before checking.",
    "Don't say TASK_COMPLETE yet.",
    "Do NOT say TASK_COMPLETE yet; I need to run step 2.",
    "Do NOT output\nTASK_COMPLETE yet. Step 2 remains.",
    "I was told not to emit\nTASK_COMPLETE yet.",
    "I cannot\r\n  report TASK_COMPLETE before step 2.",
    "I won’t\nsay\n**TASK_COMPLETE** until the checks pass.",
    "The log contained `TASK_COMPLETE`. I still need to run step 2.",
    "The log contained `status:\nTASK_COMPLETE`. I still need to run step 2.",
    "> TASK_COMPLETE\nThat was the example. Running step 2 next.",
    "~~TASK_COMPLETE~~ I still need to run step 2.",
])
def test_negated_task_complete_reprompts_instead_of_exiting_early(
    runner: Any, monkeypatch: pytest.MonkeyPatch, intermediate: str
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "5")
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "negated-complete"
    agent._harbor_container_id = "cid-1"
    replies = [
        _reply("```bash\necho step1\n```"),
        _reply(intermediate),
        _reply("```bash\necho step2\n```"),
        _reply("TASK_COMPLETE"),
    ]
    agent._sync_run_openclaw = lambda cmd, env=None, cancelled=None: replies.pop(0)
    agent._env_exec = AsyncMock(
        return_value=types.SimpleNamespace(exit_code=0, stdout="ok", stderr="")
    )
    result = asyncio.run(agent._run_agent_loop("task", object()))
    assert result["returncode"] == 0
    assert [e["command"] for e in result["harbor_executions"]] == [
        "echo step1",
        "echo step2",
    ]


# ---------------------------------------------------------------------------
# 4. Extended heredoc forms & herestring immunity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header",
    [
        "cat <<EOF > /tmp/a.txt",
        'cat <<"EOF" > /tmp/a.txt',
        "cat <<\\EOF > /tmp/a.txt",
        "cat <<-EOF > /tmp/a.txt",
        "cat <<-'END-SCRIPT' > /tmp/a.txt",
    ],
)
def test_auto_skill_recognizes_all_heredoc_forms_without_leaking_body(
    runner: Any, tmp_path: Path, header: str
) -> None:
    marker = "END-SCRIPT" if "END-SCRIPT" in header else "EOF"
    indent = "\t" if "<<-" in header else ""
    solve_path = tmp_path / "demo-task" / "solution" / "solve.sh"
    solve_path.parent.mkdir(parents=True)
    solve_path.write_text(
        f"#!/bin/bash\n{header}\nbody_line_1\nbody_line_2\n{indent}{marker}\necho finished\n",
        encoding="utf-8",
    )
    hint = runner.OpenClawExternalAgent._auto_skill_from_solve(str(solve_path))
    assert "Write /tmp/a.txt with heredoc:" in hint
    assert "`body_line_1`" not in hint
    assert "`body_line_2`" not in hint
    assert "`echo finished`" in hint


@pytest.mark.parametrize(
    ("operator", "body", "end", "expected"),
    [
        ("<<", "\tEOF\n  EOF\nEOF \n\tdata", "EOF", "\tEOF\n  EOF\nEOF \n\tdata"),
        ("<<-", "\t  EOF\n\tEOF \n\t\tdata", "\tEOF", "  EOF\nEOF \ndata"),
    ],
    ids=["plain", "strip-tabs"],
)
def test_auto_skill_respects_heredoc_whitespace(
    runner: Any, tmp_path: Path, operator: str, body: str, end: str, expected: str
) -> None:
    solve_path = tmp_path / "solve.sh"
    solve_path.write_text(
        f"cat {operator}'EOF' > out.txt\n{body}\n{end}\necho done\n",
        encoding="utf-8",
    )

    hint = runner.OpenClawExternalAgent._auto_skill_from_solve(str(solve_path))

    assert f"1. Write out.txt with heredoc:\n{expected}\n2. `echo done`" in hint


def test_herestring_is_not_mistaken_for_heredoc(runner: Any, tmp_path: Path) -> None:
    solve_path = tmp_path / "herestring-task" / "solution" / "solve.sh"
    solve_path.parent.mkdir(parents=True)
    solve_path.write_text(
        "#!/bin/bash\nread -r val <<< \"hello\"\necho next_cmd\n",
        encoding="utf-8",
    )
    hint = runner.OpenClawExternalAgent._auto_skill_from_solve(str(solve_path))
    assert "with heredoc" not in hint
    assert "`echo next_cmd`" in hint


# ---------------------------------------------------------------------------
# 5. Container discovery boundary matching & task scoping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env_name", "expected"),
    [
        ("mytask__abc", "current"),
        ("mytask__absent", None),
        ("mytask", None),
    ],
)
def test_sessionless_trial_uses_its_own_container(
    runner: Any, monkeypatch: pytest.MonkeyPatch, env_name: str, expected: str | None
) -> None:
    rows = [
        b"older mytask__abc2-main-1",
        b"current mytask__abc-main-1",
    ]
    agent = runner.OpenClawExternalAgent()
    agent._task_name = "mytask"
    environment = types.SimpleNamespace(environment_name=env_name)
    for order in (rows, rows[::-1]):
        listing = types.SimpleNamespace(
            returncode=0, communicate=AsyncMock(return_value=(b"\n".join(order), b""))
        )
        inspected = types.SimpleNamespace(
            returncode=0, communicate=AsyncMock(return_value=(b"", b""))
        )
        docker = AsyncMock(side_effect=[listing, inspected])
        monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", docker)
        assert asyncio.run(agent._detect_harbor_container(environment)) == expected


@pytest.mark.parametrize("workdir", ["/workspace/project", None, ""])
def test_initial_prompt_matches_harbor_workdir(
    runner: Any, monkeypatch: pytest.MonkeyPatch, workdir: str | None
) -> None:
    agent = runner.OpenClawExternalAgent()
    env = types.SimpleNamespace(
        session_id="trial",
        task_env_config=types.SimpleNamespace(workdir=workdir),
    )
    monkeypatch.setattr(agent, "_detect_harbor_container", AsyncMock(return_value="cid"))
    monkeypatch.setattr(agent, "_validate_docker_container", AsyncMock())
    monkeypatch.setattr(agent, "_sync_run_openclaw", lambda cmd, env, cancelled: (0, "", ""))
    image, directory = [
        types.SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(value, b"")))
        for value in (b"fixture-image\n", b"/image-default\n")
    ]
    inspect = AsyncMock(side_effect=[image, directory])
    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", inspect)

    asyncio.run(agent.setup(env))

    prompt = agent._build_initial_instruction("task", "cid")
    assert f"Image: fixture-image | Workdir: {workdir or '/image-default'}\n" in prompt


def test_detect_harbor_container_avoids_prefix_and_empty_session_hijack(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker_output = (
        b"aaa111 harbor_trial-10-main-1\n"
        b"bbb222 harbor_trial-1-main-1\n"
        b"ccc333 othertask__xyz-main-1\n"
        b"ddd444 mytask__abc-main-1\n"
    )

    class _FakeProc:
        def __init__(self, out: bytes, rc: int = 0) -> None:
            self._out = out
            self.returncode = rc

        async def communicate(self) -> tuple[bytes, bytes]:
            return self._out, b""

    async def fake_exec(*cmd: str, **kwargs: Any) -> _FakeProc:
        if cmd[:2] == ("docker", "ps"):
            return _FakeProc(docker_output, 0)
        return _FakeProc(b"", 0)

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", fake_exec)

    agent = runner.OpenClawExternalAgent()
    agent._task_name = "mytask"

    # Boundary match picks trial-1 (bbb222), not trial-10 (aaa111)
    cid = asyncio.run(
        agent._detect_harbor_container(types.SimpleNamespace(session_id="trial-1"))
    )
    assert cid == "bbb222"

    # Unknown session_id returns None instead of hijacking another container
    missing = asyncio.run(
        agent._detect_harbor_container(types.SimpleNamespace(session_id="trial-999"))
    )
    assert missing is None

    # Empty session_id uses task-scoped fallback -> ddd444 (mytask__), not ccc333 (othertask__)
    fallback = asyncio.run(
        agent._detect_harbor_container(types.SimpleNamespace(session_id=""))
    )
    assert fallback == "ddd444"


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["trial-1-db-1", "trial-1-main-1"], "trial-1-main-1"),
        (["trial-1-main-1", "trial-1-db-1"], "trial-1-main-1"),
        (["trial-1-db-1"], None),
        (["trial-1-main-1", "trial-1-main-2"], None),
        (["trial-1_main_1"], "trial-1_main_1"),
        (["trial-1"], "trial-1"),
    ],
)
def test_session_selects_main_service(
    runner: Any, monkeypatch: pytest.MonkeyPatch, names: list[str], expected: str | None
) -> None:
    rows = "\n".join(f"{name} /{name}" for name in names).encode()
    listing = types.SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(rows, b"")))
    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", AsyncMock(return_value=listing))
    agent = runner.OpenClawExternalAgent()
    environment = types.SimpleNamespace(session_id="trial-1")
    assert asyncio.run(agent._detect_harbor_container(environment)) == expected


@pytest.mark.parametrize(
    ("session", "expected"),
    [
        (None, None),
        ("", None),
        ("-task", None),
        (".trial", None),
        ("x" * 65, None),
        ("x" * 64, "x" * 64),
        ("trial.1", "trial_1"),
    ],
)
def test_setup_produces_valid_cli_profile(
    runner: Any, monkeypatch: pytest.MonkeyPatch, session: str | None, expected: str | None
) -> None:
    agent = runner.OpenClawExternalAgent()
    env = types.SimpleNamespace(environment_name="task__abc", session_id=session)
    detect = AsyncMock(return_value="container")
    monkeypatch.setattr(agent, "_detect_harbor_container", detect)
    monkeypatch.setattr(agent, "_sync_run_openclaw", lambda cmd, env, cancelled: (0, "", ""))
    monkeypatch.setattr(agent, "_validate_docker_container", AsyncMock())
    monkeypatch.setattr(agent, "_setup_container_info", AsyncMock())

    asyncio.run(agent.setup(env))

    detect.assert_awaited_once_with(env)
    assert env.session_id == session
    if expected is None:
        assert agent._profile_name.startswith("task_")
        assert len(agent._profile_name) == 13
    else:
        assert agent._profile_name == expected


@pytest.mark.parametrize(
    ("session", "project"),
    [
        ("task__abc", "task__abc"),
        ("task__AbC123x", "task__abc123x"),
        ("Release.2__AbC", "release-2__abc"),
        ("_Task__Ab", "0_task__ab"),
    ],
)
def test_harbor_compose_project_selection(
    runner: Any, monkeypatch: pytest.MonkeyPatch, session: str, project: str
) -> None:
    agent = runner.OpenClawExternalAgent()
    env = types.SimpleNamespace(session_id=session)
    rows = [
        f"other prefix-{project}-main-1",
        f"db {project}-db-1",
        f"current /{project}-main-1",
    ]
    for names, expected in (
        (rows, "current"),
        (rows[::-1], "current"),
        (rows + [f"duplicate {project}-main-2"], None),
    ):
        output = "\n".join(names).encode()
        listing = types.SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(output, b"")))
        monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", AsyncMock(return_value=listing))
        assert asyncio.run(agent._detect_harbor_container(env)) == expected


@pytest.mark.parametrize("session", ["task__abc", None])
def test_failed_docker_listing_cannot_select_a_partial_match(
    runner: Any, monkeypatch: pytest.MonkeyPatch, session: str | None
) -> None:
    agent = runner.OpenClawExternalAgent()
    env = types.SimpleNamespace(session_id=session, environment_name="task__abc")
    listing = types.SimpleNamespace(
        returncode=1,
        communicate=AsyncMock(return_value=(b"first task__abc-main-1\n", b"listing failed")),
    )
    inspected = types.SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
    docker = AsyncMock(side_effect=[listing, inspected])
    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", docker)
    assert asyncio.run(agent._detect_harbor_container(env)) is None
    assert docker.await_count == 1


@pytest.mark.parametrize("name", ["Release.2__AbC", "Release.2"])
@pytest.mark.parametrize("suffix", ["-main-1", "_main_1"])
def test_sessionless_compose_names(
    runner: Any, monkeypatch: pytest.MonkeyPatch, name: str, suffix: str
) -> None:
    agent = runner.OpenClawExternalAgent()
    agent._task_name = "Release.2"
    env = types.SimpleNamespace(environment_name=name)
    rows = [f"current release-2__abc{suffix}", "side release-2__abc-db-1"]
    for extra, expected in [
        ([], "current"),
        (["other release-2__abcd-main-1"], "current" if "__" in name else None),
        (["second release-2__abc-main-2"], None),
    ]:
        output = "\n".join(rows + extra).encode()
        listing = types.SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(output, b"")))
        inspect = types.SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
        docker = AsyncMock(side_effect=[listing, inspect])
        monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", docker)
        assert asyncio.run(agent._detect_harbor_container(env)) == expected


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999", "0.25"])
@pytest.mark.parametrize("relative", ["openclaw.json", "agents/main/agent/models.json"])
def test_trial_profiles_only_write_finite_numbers(
    runner: Any, tmp_path: Path, number: str, relative: str
) -> None:
    source = tmp_path / ".openclaw" / relative
    source.parent.mkdir(parents=True)
    raw = '{"agents":{"defaults":{"temperature":' + number + '}}}'
    source.write_text(raw, encoding="utf-8")
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "finite"
    agent._run_openclaw = AsyncMock(return_value=(1, "", "fixture end"))
    result = asyncio.run(agent._run_agent_loop("task", object()))
    trial = Path(result["openclaw_profile_dir"]) / relative
    if number == "0.25":
        data = json.loads(trial.read_text(encoding="utf-8"))
        assert data["agents"]["defaults"]["temperature"] == 0.25
    elif relative == "openclaw.json":
        data = json.loads(trial.read_text(encoding="utf-8"))
        assert "temperature" not in data["agents"]["defaults"]
    else:
        assert not trial.exists()
    assert source.read_text(encoding="utf-8") == raw


@pytest.mark.parametrize("name", ["", "   ", None])
def test_unidentified_trial_does_not_adopt_another_container(
    runner: Any, monkeypatch: pytest.MonkeyPatch, name: str | None
) -> None:
    agent = runner.OpenClawExternalAgent()
    env = types.SimpleNamespace(environment_name=name, session_id=None)
    output = b"other unrelated__abc-main-1\n"
    listing = types.SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(output, b"")))
    inspect = types.SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
    docker = AsyncMock(side_effect=[listing, inspect])
    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", docker)
    assert asyncio.run(agent._detect_harbor_container(env)) is None
    assert docker.await_count <= 1
