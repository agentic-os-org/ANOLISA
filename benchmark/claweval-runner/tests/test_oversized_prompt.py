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

"""An oversized CLI invocation must not silently change how a trial is graded."""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ce_runner import agent, batch_runner, run_task
from tests.test_batch_resume import _make_batch_args, _make_task_dir, _patch_batch_env


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(agent, "_agent_sessions_dir", lambda _: str(sessions))
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(sessions))
    monkeypatch.setattr(
        "ce_runner._common._agent_sessions_dir", lambda _: str(sessions)
    )
    monkeypatch.setattr(agent, "_tls", SimpleNamespace())
    gateway = Mock(side_effect=AssertionError("unexpected HTTP fallback"))
    monkeypatch.setattr(agent, "_run_first_turn_via_api", gateway)

    def local_open(path, *args, **kwargs):
        if str(path).startswith("/tmp/openclaw_agent_"):
            path = tmp_path / Path(path).name
        return open(path, *args, **kwargs)

    monkeypatch.setattr(agent, "open", local_open, raising=False)
    monkeypatch.setattr(agent, "_terminate_process_group", lambda _: None)
    return gateway


def task(tmp_path, text, **files):
    for name, body in files.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    path = tmp_path / "task.yaml"
    path.write_text(
        json.dumps(
            {"prompt": {"text": text, "attachments": list(files)}}, ensure_ascii=False
        ),
        encoding="utf-8",
    )
    return str(path)


def too_big(*args, **kwargs):
    raise OSError(errno.E2BIG, "Argument list too long")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux per-argument limit")
def test_real_exec_limit_with_large_attachment(tmp_path, monkeypatch, isolated):
    text = "a" * (32 * os.sysconf("SC_PAGE_SIZE") + 1024)
    yaml = task(tmp_path, "summarize", **{"report.txt": text})
    # The real kernel rejects the first exec. Only the file-backed launch
    # can reach this stub, which records every executed turn.
    stub = tmp_path / "openclaw"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import sys, json\n"
        "from pathlib import Path\n"
        "record = Path(__file__).with_name('calls')\n"
        "source = Path(sys.argv[sys.argv.index('--message-file')+1])\n"
        "with record.open('a') as f:\n"
        "    f.write(json.dumps([sys.argv[1:],source.read_text()])+'\\n')\n"
        "Path(__file__).with_name('sessions').joinpath('trial.jsonl').write_text('{}\\n')\n"
        "print('{}')\n",
        encoding="utf-8",
    )
    stub.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert agent.run_agent("trial", yaml, 30, "bench") == str(
        tmp_path / "sessions/trial.jsonl"
    )
    args, body = json.loads((tmp_path / "calls").read_text())
    assert body == "summarize\n\n--- attachment: report.txt ---\n" + text
    assert args == [
        "agent",
        "--session-id",
        "trial",
        "--message-file",
        args[4],
        "--thinking",
        "high",
        "--timeout",
        "30",
        "--json",
        "--agent",
        "bench",
    ]
    assert not Path(args[4]).exists()
    assert not agent.last_agent_error()
    isolated.assert_not_called()


@pytest.mark.skipif(shutil.which("node") is None, reason="npm CLI needs Node.js")
def test_pinned_npm_entry_receives_literal_prompt(tmp_path, monkeypatch, isolated):
    entry = tmp_path / "openclaw.mjs"
    entry.with_name("package.json").write_text(
        json.dumps({"name": "openclaw", "version": "2026.4.22"})
    )
    entry.write_text(
        'import { writeFileSync } from "node:fs";\n'
        'writeFileSync(new URL("argv.json", import.meta.url), JSON.stringify(process.argv.slice(2)));\n'
        'writeFileSync(new URL("sessions/trial.jsonl", import.meta.url), "{}\\n");\n'
        'console.log("{}");\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(shutil, "which", lambda _: str(entry))
    popen = subprocess.Popen

    def launch(cmd, **kwargs):
        if cmd[0] == "openclaw":
            too_big()
        return popen(cmd, **kwargs)

    monkeypatch.setattr(agent.subprocess, "Popen", launch)
    text = "你好😺" * 26000 + '\n" $literal ; --agent'
    assert agent.run_agent("trial", task(tmp_path, text), 20, "bench") == str(
        tmp_path / "sessions/trial.jsonl"
    )
    assert json.loads((tmp_path / "argv.json").read_text(encoding="utf-8")) == [
        "agent",
        "--session-id",
        "trial",
        "--message",
        text,
        "--thinking",
        "high",
        "--timeout",
        "20",
        "--json",
        "--agent",
        "bench",
    ]
    isolated.assert_not_called()


@pytest.mark.parametrize("followup", [False, True])
def test_preserve_expanded_text_and_session(tmp_path, monkeypatch, isolated, followup):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    message = "你好" * 25000
    files = []
    calls = []

    def launch(cmd, *, stdout, **kwargs):
        calls.append(cmd)
        if "--message" in cmd:
            if not followup:
                (tmp_path / "a.txt").unlink()
            too_big()
        path = Path(cmd[cmd.index("--message-file") + 1])
        files.append(path)
        expected = (
            message
            if followup
            else "read\n\n--- attachment: a.txt ---\n"
            + message
            + "\n\n--- attachment: b.txt ---\ntail"
        )
        assert path.read_bytes() == expected.encode()
        assert cmd[cmd.index("--thinking") + 1] == "high"
        assert cmd[cmd.index("--session-id") + 1] == "actual"
        assert cmd[cmd.index("--timeout") + 1] == "24"
        assert "--agent" not in cmd

        def communicate(timeout):
            assert path.is_file() and timeout == 84
            (tmp_path / "sessions/actual.jsonl").write_text("{}\n")
            json.dump({}, stdout)

        return SimpleNamespace(returncode=0, communicate=communicate)

    monkeypatch.setattr(agent.subprocess, "Popen", launch)
    if followup:
        result = agent._run_agent_continue("trial", message, 24, transcript_id="actual")
    else:
        yaml = task(tmp_path, "read", **{"a.txt": message, "b.txt": "tail"})
        result = agent.run_agent("actual", yaml, 24)
    assert result == str(tmp_path / "sessions/actual.jsonl")
    assert len(calls) == 2 and len(files) == 1 and not files[0].exists()
    assert not agent.last_agent_error()
    isolated.assert_not_called()


@pytest.mark.parametrize(
    "failure", ["rejected", "timeout", "nonzero", "missing", "aborted"]
)
def test_file_launch_failure_never_replays_or_accepts_stale_output(
    tmp_path, monkeypatch, isolated, failure
):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    session = tmp_path / "sessions/trial.jsonl"
    session.write_text("old")
    paths = []

    def launch(cmd, *, stdout, **kw):
        if "--message" in cmd:
            too_big()
        paths.append(Path(cmd[cmd.index("--message-file") + 1]))
        if failure == "rejected":
            too_big()

        def communicate(timeout):
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, timeout)
            if failure == "aborted":
                session.write_text("partial")
            json.dump({"result": {"meta": {"aborted": failure == "aborted"}}}, stdout)

        return SimpleNamespace(
            returncode=7 if failure == "nonzero" else 0,
            pid=99999,
            communicate=communicate,
            wait=lambda **kw: 0,
        )

    def gone(pid):
        raise ProcessLookupError(pid)

    monkeypatch.setattr(agent.os, "getpgid", gone, raising=False)
    monkeypatch.setattr(agent.os, "killpg", lambda *args: None, raising=False)
    monkeypatch.setattr(agent.subprocess, "Popen", launch)
    assert agent.run_agent("trial", task(tmp_path, "input"), 10) == ""
    expected = {
        "rejected": "cli_argument_list_too_long",
        "timeout": "cli_timeout_after_70s",
        "nonzero": "cli_exit_7",
        "missing": "session_file_missing",
        "aborted": "cli_turn_aborted",
    }
    assert agent.last_agent_error().startswith(expected[failure])
    assert len(paths) == 1 and not paths[0].exists()
    isolated.assert_not_called()


def test_batch_records_retryable_error_without_grading(tmp_path, monkeypatch, isolated):
    tasks, traces = tmp_path / "tasks", tmp_path / "traces"
    _make_task_dir(tasks, "T001", "T001")
    traces.mkdir()
    _patch_batch_env(
        monkeypatch,
        executed_calls=[],
        setup_chunks=[],
        gateway_calls=[],
        score_by_call={},
    )
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(traces))
    monkeypatch.setattr(batch_runner, "run_agent", agent.run_agent)
    monkeypatch.setattr(agent.subprocess, "Popen", too_big)
    grader = Mock(side_effect=AssertionError("cannot grade a rejected turn"))
    monkeypatch.setattr(batch_runner, "convert_and_grade_sandbox", grader)
    batch_runner.run_batch(
        _make_batch_args(tasks),
        get_judge_config=lambda _: {
            "model": "judge",
            "api_key": "test",
            "base_url": "offline",
        },
        get_model_config=lambda _: {
            "model_id": "model",
            "api_key": "test",
            "base_url": "offline",
        },
        get_user_agent_config=lambda _: {},
        discover_tasks=run_task.discover_tasks,
    )
    grader.assert_not_called()
    isolated.assert_not_called()
    checkpoint = json.loads(
        (traces / "batch_checkpoint.json").read_text(encoding="utf-8")
    )
    trial = checkpoint["entries"][0]["trial"]
    assert trial["error"] == "agent failed: cli_argument_list_too_long"
    assert not trial["passed"]
    retained, pending = batch_runner.load_resume_state(
        traces, ["T001"], 1, retry_failed=True
    )
    assert not retained and pending == {"T001": [1]}


@pytest.mark.parametrize("followup", [False, True])
def test_other_launch_errors_propagate(tmp_path, monkeypatch, isolated, followup):
    def missing(*args, **kwargs):
        raise FileNotFoundError(errno.ENOENT, "openclaw")

    monkeypatch.setattr(agent.subprocess, "Popen", missing)
    with pytest.raises(FileNotFoundError):
        if followup:
            agent._run_agent_continue("trial", "again", 10)
        else:
            agent.run_agent("trial", task(tmp_path, "prompt"), 10)
    isolated.assert_not_called()


def test_started_cli_is_never_replayed(tmp_path, monkeypatch, isolated):
    def launch(cmd, **kwargs):
        kwargs["stderr"].write("argument list too long")
        return SimpleNamespace(returncode=1, communicate=lambda timeout: None)

    monkeypatch.setattr(agent.subprocess, "Popen", launch)
    assert agent.run_agent("trial", task(tmp_path, "prompt"), 10) == ""
    assert agent.last_agent_error().startswith("cli_exit_1")
    isolated.assert_not_called()


def test_image_prompt_still_uses_gateway(tmp_path, monkeypatch, isolated):
    isolated.side_effect = None
    isolated.return_value = "image-session.jsonl"
    monkeypatch.setattr(agent.subprocess, "Popen", too_big)
    yaml = task(tmp_path, "describe", **{"image.png": "image"})
    assert agent.run_agent("trial", yaml, 10, "bench") == "image-session.jsonl"
    isolated.assert_called_once_with(
        "describe", ["image.png"], [], 10, "bench", str(tmp_path)
    )
