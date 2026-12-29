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

"""Offline regression tests for propagating sandbox config_path into agent runs."""

from __future__ import annotations

import errno
import json
import os
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from ce_runner import agent, infra, sandbox


def _write_openclaw_config(
    path: Path,
    *,
    port: int = 18789,
    token: str = "test-token",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"gateway": {"mode": "local", "port": port, "auth": {"token": token}}}
        ),
        encoding="utf-8",
    )
    return path


def _install_fake_claw_eval(
    monkeypatch: pytest.MonkeyPatch,
    task_id: str,
) -> None:
    task_def = SimpleNamespace(
        task_id=task_id,
        sandbox_files=[],
        sandbox_grader_files=[],
        local_grader_files=[],
    )

    class _FakeRunner:
        def __init__(self, _cfg: object) -> None:
            pass

        def start_container(self, run_id: str) -> SimpleNamespace:
            return SimpleNamespace(sandbox_url="http://127.0.0.1:19999", run_id=run_id)

        def inject_files(self, *_a: object, **_kw: object) -> int:
            return 0

        def inject_grader_files(self, *_a: object, **_kw: object) -> int:
            return 0

        def stop_container(self, _handle: object) -> None:
            pass

    for mod_name in (
        "claw_eval",
        "claw_eval.config",
        "claw_eval.models",
        "claw_eval.models.task",
        "claw_eval.runner",
        "claw_eval.runner.sandbox_runner",
    ):
        monkeypatch.setitem(sys.modules, mod_name, ModuleType(mod_name))
    sys.modules["claw_eval.config"].SandboxConfig = lambda image: SimpleNamespace(
        image=image
    )
    sys.modules["claw_eval.models.task"].TaskDefinition = SimpleNamespace(
        from_yaml=lambda _path: task_def
    )
    sys.modules["claw_eval.runner.sandbox_runner"].SandboxRunner = _FakeRunner


def _redirect_tmp_agent_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = open

    def local_open(path, *args, **kwargs):
        p = Path(path)
        if p.parent == Path("/tmp") and p.name.startswith("openclaw_agent"):
            p = tmp_path / p.name
        return real_open(p, *args, **kwargs)

    monkeypatch.setattr(agent, "open", local_open, raising=False)


def _wire_sandbox_infra(
    monkeypatch: pytest.MonkeyPatch,
    *,
    agent_id: str = "claweval-T_CFG",
) -> dict[str, list[object]]:
    recorded: dict[str, list[object]] = {
        "configure_tools": [],
        "restart_gateway": [],
    }

    def fake_configure_tools(
        task_yaml: str,
        port_offset: int = 0,
        sandbox_url: str | None = None,
        config_path: str | None = None,
    ) -> tuple[str, None, SimpleNamespace]:
        recorded["configure_tools"].append(config_path)
        return agent_id, None, SimpleNamespace(
            agent_id=agent_id, config_path=config_path
        )

    def fake_restart_gateway(cfg_path: str, port: int) -> bool:
        recorded["restart_gateway"].append((cfg_path, port))
        return True

    monkeypatch.setattr(infra, "configure_tools", fake_configure_tools)
    monkeypatch.setattr(infra, "cleanup_mock_services", lambda: 0)
    monkeypatch.setattr(infra, "start_mock_services", lambda *_a, **_kw: None)
    monkeypatch.setattr(infra, "reset_services", lambda *_a, **_kw: None)
    monkeypatch.setattr(infra, "restart_gateway", fake_restart_gateway)
    monkeypatch.setattr(infra, "kill_mcp_bridges", lambda *_a, **_kw: 0)
    monkeypatch.setattr(sandbox, "collect_env_snapshot", lambda *_a, **_kw: {})
    return recorded


class TestSandboxConfigPathForwarding:
    """execute_task_sandbox forwards active_config_path into agent entrypoints."""

    @pytest.mark.parametrize("use_user_agent", [False, True])
    def test_execute_task_sandbox_forwards_explicit_config_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        use_user_agent: bool,
    ) -> None:
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        task_yaml = task_dir / "task.yaml"
        ua_block = "user_agent:\n  enabled: true\n  max_rounds: 2\n" if use_user_agent else ""
        task_yaml.write_text(
            f"task_id: T_CFG\nprompt:\n  text: hello\n{ua_block}",
            encoding="utf-8",
        )
        trace_dir = tmp_path / "traces"
        trace_dir.mkdir()

        trap_cfg = _write_openclaw_config(tmp_path / "ambient" / "openclaw.json", port=18001)
        custom_cfg = _write_openclaw_config(tmp_path / "isolated" / "openclaw.json", port=19002)
        monkeypatch.setenv("OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(trap_cfg))

        _install_fake_claw_eval(monkeypatch, "T_CFG")
        recorded = _wire_sandbox_infra(monkeypatch, agent_id="claweval-t_cfg")

        session = tmp_path / "session.jsonl"
        session.write_text('{"type":"message"}\n', encoding="utf-8")

        captured: list[tuple[str, dict[str, object]]] = []

        def fake_run_agent(*args: object, **kwargs: object) -> str:
            captured.append(("run_agent", dict(kwargs)))
            return str(session)

        def fake_run_agent_ua(*args: object, **kwargs: object) -> str:
            captured.append(("run_agent_with_user_agent", dict(kwargs)))
            return str(session)

        monkeypatch.setattr(sandbox, "run_agent", fake_run_agent)
        monkeypatch.setattr(sandbox, "run_agent_with_user_agent", fake_run_agent_ua)

        res = sandbox.execute_task_sandbox(
            str(task_yaml),
            str(task_dir),
            str(trace_dir),
            model_config={},
            gateway_port=19002,
            ua_config={"api_key": "ua-key"} if use_user_agent else None,
            config_path=str(custom_cfg),
        )

        assert "error" not in res, res
        assert recorded["configure_tools"] == [str(custom_cfg)]
        assert recorded["restart_gateway"] == [(str(custom_cfg), 19002)]
        expected_fn = "run_agent_with_user_agent" if use_user_agent else "run_agent"
        assert len(captured) == 1
        assert captured[0][0] == expected_fn
        assert captured[0][1]["config_path"] == str(custom_cfg)

    @pytest.mark.parametrize("use_user_agent", [False, True])
    def test_execute_task_sandbox_default_none_preserves_legacy_stubs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        use_user_agent: bool,
    ) -> None:
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        task_yaml = task_dir / "task.yaml"
        ua_block = "user_agent:\n  enabled: true\n  max_rounds: 2\n" if use_user_agent else ""
        task_yaml.write_text(
            f"task_id: T_LEGACY\nprompt:\n  text: hello\n{ua_block}",
            encoding="utf-8",
        )
        trace_dir = tmp_path / "traces"
        trace_dir.mkdir()

        ambient_cfg = _write_openclaw_config(tmp_path / "ambient" / "openclaw.json")
        monkeypatch.setenv("OPENCLAW_CONFIG", str(ambient_cfg))

        _install_fake_claw_eval(monkeypatch, "T_LEGACY")
        _wire_sandbox_infra(monkeypatch, agent_id="claweval-t_legacy")

        session = tmp_path / "session.jsonl"
        session.write_text('{"type":"message"}\n', encoding="utf-8")

        called: list[str] = []

        # Strict legacy signatures without a config_path parameter.
        def strict_run_agent(
            session_id: str,
            task_path: str,
            timeout: int,
            agent_id: str | None = None,
        ) -> str:
            called.append("run_agent")
            return str(session)

        def strict_run_agent_ua(
            session_id: str,
            task_path: str,
            timeout: int,
            ua_config: dict,
            agent_id: str | None = None,
            *,
            progress: object = None,
        ) -> str:
            called.append("run_agent_with_user_agent")
            return str(session)

        monkeypatch.setattr(sandbox, "run_agent", strict_run_agent)
        monkeypatch.setattr(sandbox, "run_agent_with_user_agent", strict_run_agent_ua)

        res = sandbox.execute_task_sandbox(
            str(task_yaml),
            str(task_dir),
            str(trace_dir),
            model_config={},
            gateway_port=18789,
            ua_config={"api_key": "ua-key"} if use_user_agent else None,
        )

        assert "error" not in res, res
        assert called == [
            "run_agent_with_user_agent" if use_user_agent else "run_agent"
        ]

    def test_execute_task_sandbox_end_to_end_isolated_cli_agent_and_sessions(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Full offline sandbox -> real run_agent -> isolated CLI env + sessions dir."""
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        task_yaml = task_dir / "task.yaml"
        task_yaml.write_text(
            "task_id: T_E2E\nprompt:\n  text: Run isolated check\n",
            encoding="utf-8",
        )
        trace_dir = tmp_path / "traces"
        trace_dir.mkdir()

        trap_home = tmp_path / "trap_home"
        trap_cfg = _write_openclaw_config(trap_home / ".openclaw" / "openclaw.json", port=18001)
        trap_sessions = trap_cfg.parent / "agents" / "claweval-t_e2e" / "sessions"
        trap_sessions.mkdir(parents=True)
        (trap_sessions / "stale.jsonl").write_text('{"stale":true}\n', encoding="utf-8")

        custom_cfg = _write_openclaw_config(tmp_path / "isolated_profile" / "openclaw.json", port=19777)
        expected_sessions = custom_cfg.parent / "agents" / "claweval-t_e2e" / "sessions"

        monkeypatch.setenv("HOME", str(trap_home))
        monkeypatch.setenv("OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setenv("OPENCLAW_HOME", str(trap_home))
        monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(trap_cfg))
        monkeypatch.setenv("OPENCLAW_STATE_DIR", str(trap_cfg.parent))
        monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setattr(agent, "_tls", threading.local())
        monkeypatch.setattr(agent, "_terminate_process_group", lambda _p: None)
        _redirect_tmp_agent_logs(tmp_path, monkeypatch)

        _install_fake_claw_eval(monkeypatch, "T_E2E")
        _wire_sandbox_infra(monkeypatch, agent_id="claweval-T_E2E")

        seen_envs: list[dict[str, str]] = []

        def fake_popen(cmd, *, stdout, stderr, env, **kwargs):
            seen_envs.append(dict(env))
            state_dir = Path(env["OPENCLAW_STATE_DIR"])
            sid = cmd[cmd.index("--session-id") + 1]
            agent_name = cmd[cmd.index("--agent") + 1].lower()
            sdir = state_dir / "agents" / agent_name / "sessions"
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / f"{sid}.jsonl").write_text(
                json.dumps(
                    {
                        "type": "message",
                        "message": {"role": "assistant", "content": "isolated ok"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            json.dump({"result": {"meta": {"agentMeta": {"sessionId": sid}}}}, stdout)
            return SimpleNamespace(returncode=0, communicate=lambda **kw: None)

        monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)

        res = sandbox.execute_task_sandbox(
            str(task_yaml),
            str(task_dir),
            str(trace_dir),
            model_config={},
            gateway_port=19777,
            config_path=str(custom_cfg),
        )

        assert "error" not in res, res
        assert len(seen_envs) == 1
        env = seen_envs[0]
        assert env["OPENCLAW_CONFIG"] == os.path.abspath(custom_cfg)
        assert env["OPENCLAW_CONFIG_PATH"] == os.path.abspath(custom_cfg)
        assert env["OPENCLAW_STATE_DIR"] == os.path.abspath(custom_cfg.parent)
        assert "OPENCLAW_HOME" not in env
        assert Path(res["session_file"]).parent == expected_sessions
        assert Path(res["session_file"]).is_file()


class TestAgentConfigPathIsolation:
    """Explicit config_path isolates CLI env, gateway credentials, and sessions dir."""

    @pytest.mark.parametrize("agent_id", ["claweval-T42", None])
    def test_run_agent_cli_pins_env_and_discovers_isolated_session(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        agent_id: str | None,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text(
            "task_id: T42\nprompt:\n  text: ping isolated\n", encoding="utf-8"
        )

        trap_cfg = _write_openclaw_config(tmp_path / "trap" / "openclaw.json")
        rel_custom = "./profile-cli/openclaw.json"
        custom_cfg = _write_openclaw_config(Path(os.path.abspath(rel_custom)))
        expected_agent = (agent_id or "main").lower()
        expected_sessions = custom_cfg.parent / "agents" / expected_agent / "sessions"

        monkeypatch.setenv("OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(trap_cfg))
        monkeypatch.setenv("OPENCLAW_STATE_DIR", str(trap_cfg.parent))
        monkeypatch.setenv("OPENCLAW_HOME", str(tmp_path / "trap_home"))
        monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setattr(agent, "SESSIONS_DIR", str(tmp_path / "trap_sessions"))
        monkeypatch.setattr(agent, "_tls", threading.local())
        monkeypatch.setattr(agent, "_terminate_process_group", lambda _p: None)
        _redirect_tmp_agent_logs(tmp_path, monkeypatch)

        seen_env: list[dict[str, str]] = []

        def fake_popen(cmd, *, stdout, stderr, env, **kwargs):
            seen_env.append(dict(env))
            state_dir = Path(env["OPENCLAW_STATE_DIR"])
            sdir = state_dir / "agents" / expected_agent / "sessions"
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "sess-iso.jsonl").write_text(
                '{"type":"message","message":{"role":"assistant","content":"ok"}}\n',
                encoding="utf-8",
            )
            json.dump(
                {"result": {"meta": {"agentMeta": {"sessionId": "sess-iso"}}}}, stdout
            )
            return SimpleNamespace(returncode=0, communicate=lambda **kw: None)

        monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)

        session_file = agent.run_agent(
            "sess-iso",
            str(task_yaml),
            timeout=30,
            agent_id=agent_id,
            config_path=rel_custom,
        )

        assert session_file == str(expected_sessions / "sess-iso.jsonl")
        assert len(seen_env) == 1
        assert seen_env[0]["OPENCLAW_CONFIG"] == os.path.abspath(custom_cfg)
        assert seen_env[0]["OPENCLAW_CONFIG_PATH"] == os.path.abspath(custom_cfg)
        assert seen_env[0]["OPENCLAW_STATE_DIR"] == os.path.abspath(custom_cfg.parent)
        assert "OPENCLAW_HOME" not in seen_env[0]
        assert os.environ["OPENCLAW_HOME"] == str(tmp_path / "trap_home")

    def test_agent_cli_e2big_fallback_uses_explicit_config_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        trap_cfg = _write_openclaw_config(tmp_path / "trap" / "openclaw.json")
        custom_cfg = _write_openclaw_config(tmp_path / "e2big-iso" / "openclaw.json")
        monkeypatch.setenv("OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setenv("OPENCLAW_HOME", str(tmp_path / "trap_home"))
        monkeypatch.setattr(agent, "_pinned_cli_entry", lambda: None)

        seen: list[dict[str, str]] = []
        fake_proc = SimpleNamespace(returncode=0)

        def fake_popen(cmd, **kwargs):
            seen.append(dict(kwargs["env"]))
            if len(seen) == 1:
                raise OSError(errno.E2BIG, "Argument list too long")
            return fake_proc

        monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)
        with agent._agent_cli(
            "sess-big",
            "long prompt",
            30,
            "claweval-t1",
            str(tmp_path / "res.json"),
            str(tmp_path / "err.log"),
            config_path=custom_cfg,
        ) as proc:
            assert proc is fake_proc

        assert len(seen) == 2
        for env in seen:
            assert env["OPENCLAW_CONFIG"] == os.path.abspath(custom_cfg)
            assert env["OPENCLAW_CONFIG_PATH"] == os.path.abspath(custom_cfg)
            assert env["OPENCLAW_STATE_DIR"] == os.path.abspath(custom_cfg.parent)
            assert "OPENCLAW_HOME" not in env

    @pytest.mark.parametrize("agent_id", ["claweval-M10", None])
    def test_multimodal_first_turn_reads_custom_gateway_and_isolated_sessions(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        agent_id: str | None,
    ) -> None:
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        img = task_dir / "shot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n")
        task_yaml = task_dir / "task.yaml"
        task_yaml.write_text(
            "task_id: M10\nprompt:\n  text: inspect\n  attachments:\n    - shot.png\n",
            encoding="utf-8",
        )

        trap_cfg = _write_openclaw_config(
            tmp_path / "trap" / "openclaw.json", port=18001, token="trap-token"
        )
        custom_cfg = _write_openclaw_config(
            tmp_path / "iso-mm" / "openclaw.json", port=19432, token="iso-secret-tok"
        )
        expected_agent = (agent_id or "main").lower()
        iso_sessions = custom_cfg.parent / "agents" / expected_agent / "sessions"
        iso_sessions.mkdir(parents=True)

        monkeypatch.setenv("OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setattr(agent, "SESSIONS_DIR", str(tmp_path / "trap_sessions"))
        monkeypatch.setattr(agent, "_tls", threading.local())
        monkeypatch.setattr(
            agent, "time", SimpleNamespace(monotonic=lambda: 1.0, sleep=lambda _: None)
        )

        seen_requests: list[tuple[str, str]] = []
        real_client = httpx.Client

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append((str(request.url), request.headers["authorization"]))
            (iso_sessions / "mm-turn.jsonl").write_text(
                '{"type":"message","message":{"role":"assistant","content":"saw image"}}\n',
                encoding="utf-8",
            )
            (iso_sessions / "sessions.json").write_text(
                json.dumps(
                    {
                        f"agent:{expected_agent}:openai:turn": {
                            "updatedAt": 100,
                            "sessionId": "mm-turn",
                        }
                    }
                ),
                encoding="utf-8",
            )
            return httpx.Response(200, content=b"data: [DONE]\n\n")

        monkeypatch.setattr(
            agent.httpx,
            "Client",
            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        )

        session_file = agent.run_agent(
            "mm-sess",
            str(task_yaml),
            timeout=30,
            agent_id=agent_id,
            config_path=str(custom_cfg),
        )

        assert session_file == str(iso_sessions / "mm-turn.jsonl")
        assert seen_requests == [
            (
                "http://127.0.0.1:19432/v1/chat/completions",
                "Bearer iso-secret-tok",
            )
        ]
        assert agent.last_agent_error() == ""

    @pytest.mark.parametrize("bad_cfg", ["", "   ", "bad\nopenclaw.json"])
    def test_multimodal_invalid_explicit_config_path_fails_cleanly_without_http(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        bad_cfg: str,
    ) -> None:
        factory = Mock(side_effect=AssertionError("HTTP client must not be created"))
        monkeypatch.setattr(agent.httpx, "Client", factory)
        monkeypatch.setattr(agent, "_tls", threading.local())

        out = agent._run_first_turn_via_api(
            "describe",
            [],
            [],
            30,
            "claweval-m1",
            str(tmp_path),
            config_path=bad_cfg,
        )

        assert out == ""
        assert agent.last_agent_error().startswith("http_config_error:")
        factory.assert_not_called()

    def test_user_agent_dialogue_propagates_config_path_across_all_turns(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text(
            "task_id: C99\n"
            "prompt:\n  text: Ask user for date\n"
            "user_agent:\n  enabled: true\n  persona: terse\n  max_rounds: 3\n",
            encoding="utf-8",
        )
        trap_cfg = _write_openclaw_config(tmp_path / "trap" / "openclaw.json")
        custom_cfg = _write_openclaw_config(tmp_path / "iso-ua" / "openclaw.json")
        iso_sessions = custom_cfg.parent / "agents" / "claweval-c99" / "sessions"

        monkeypatch.setenv("OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setenv("OPENCLAW_HOME", str(tmp_path / "trap_home"))
        monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setattr(agent, "_tls", threading.local())
        monkeypatch.setattr(agent, "_terminate_process_group", lambda _p: None)
        _redirect_tmp_agent_logs(tmp_path, monkeypatch)

        ua_replies = Mock(side_effect=["Tomorrow at 3pm", None])
        monkeypatch.setattr(agent, "_call_user_agent_llm", ua_replies)

        seen_turns: list[tuple[str, dict[str, str]]] = []

        def fake_popen(cmd, *, stdout, stderr, env, **kwargs):
            message = cmd[cmd.index("--message") + 1]
            turn = "continue" if message.startswith("[user_agent]") else "first"
            seen_turns.append((turn, dict(env)))
            state_dir = Path(env["OPENCLAW_STATE_DIR"])
            sdir = state_dir / "agents" / "claweval-c99" / "sessions"
            sdir.mkdir(parents=True, exist_ok=True)
            transcript = sdir / "c99-trial.jsonl"
            reply_text = "Which time?" if turn == "first" else "Scheduled for 3pm."
            with transcript.open("a", encoding="utf-8") as stream:
                for role, text in [("user", message), ("assistant", reply_text)]:
                    stream.write(
                        json.dumps(
                            {
                                "type": "message",
                                "message": {
                                    "role": role,
                                    "content": [{"type": "text", "text": text}],
                                },
                            }
                        )
                        + "\n"
                    )
            json.dump(
                {"result": {"meta": {"agentMeta": {"sessionId": "c99-trial"}}}}, stdout
            )
            return SimpleNamespace(returncode=0, communicate=lambda **kw: None)

        monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)

        progress = agent.DialogueProgress()
        session_file = agent.run_agent_with_user_agent(
            "c99-trial",
            str(task_yaml),
            timeout=30,
            ua_config={"api_key": "offline"},
            agent_id="claweval-C99",
            progress=progress,
            config_path=str(custom_cfg),
        )

        assert session_file == str(iso_sessions / "c99-trial.jsonl")
        assert progress.done is True
        assert progress.rounds == 1
        assert [turn for turn, _ in seen_turns] == ["first", "continue"]
        for _turn, env in seen_turns:
            assert env["OPENCLAW_CONFIG"] == os.path.abspath(custom_cfg)
            assert env["OPENCLAW_CONFIG_PATH"] == os.path.abspath(custom_cfg)
            assert env["OPENCLAW_STATE_DIR"] == os.path.abspath(custom_cfg.parent)
            assert "OPENCLAW_HOME" not in env

    def test_user_agent_default_none_preserves_strict_agent_stubs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text(
            "task_id: C_STRICT\n"
            "prompt:\n  text: hi\n"
            "user_agent:\n  enabled: true\n  max_rounds: 2\n",
            encoding="utf-8",
        )
        transcript = tmp_path / "trial.jsonl"
        transcript.write_text(
            '{"type":"message","message":{"role":"assistant","content":"Need info?"}}\n',
            encoding="utf-8",
        )
        calls: list[str] = []

        def strict_run_agent(
            session_id: str,
            task_path: str,
            timeout: int,
            agent_id: str | None = None,
        ) -> str:
            calls.append("first")
            return str(transcript)

        def strict_continue(
            session_id: str,
            message: str,
            timeout: int,
            agent_id: str | None = None,
            *,
            transcript_id: str | None = None,
        ) -> str:
            calls.append("continue")
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(
                    '{"type":"message","message":{"role":"user","content":"details"}}\n'
                    '{"type":"message","message":{"role":"assistant","content":"done"}}\n'
                )
            return str(transcript)

        monkeypatch.setattr(agent, "run_agent", strict_run_agent)
        monkeypatch.setattr(agent, "_run_agent_continue", strict_continue)
        monkeypatch.setattr(
            agent, "_call_user_agent_llm", Mock(side_effect=["details", None])
        )

        out = agent.run_agent_with_user_agent(
            "strict-sid", str(task_yaml), 15, {}, agent_id="claweval-c_strict"
        )

        assert out == str(transcript)
        assert calls == ["first", "continue"]

    def test_resolve_agent_sessions_dir_honors_module_override_and_monkeypatches(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        env_cfg = _write_openclaw_config(tmp_path / "env_profile" / "openclaw.json")
        mod_cfg = _write_openclaw_config(tmp_path / "mod_profile" / "openclaw.json")
        explicit_cfg = _write_openclaw_config(tmp_path / "explicit_profile" / "openclaw.json")

        monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))

        # 1. Explicit config_path overrides env, module override, and SESSIONS_DIR.
        monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(mod_cfg))
        monkeypatch.setattr(agent, "SESSIONS_DIR", str(tmp_path / "custom_sessions"))
        assert agent._resolve_agent_sessions_dir("claweval-T7", explicit_cfg) == str(
            explicit_cfg.parent / "agents" / "claweval-t7" / "sessions"
        )
        assert agent._resolve_agent_sessions_dir(None, explicit_cfg) == str(
            explicit_cfg.parent / "agents" / "main" / "sessions"
        )

        # 2. Module-level agent.OPENCLAW_CONFIG override beats env OPENCLAW_CONFIG
        #    for agent_id sessions, while explicit agent.SESSIONS_DIR still wins for None.
        assert agent._resolve_agent_sessions_dir("claweval-T7") == str(
            mod_cfg.parent / "agents" / "claweval-t7" / "sessions"
        )
        assert agent._resolve_agent_sessions_dir(None) == str(
            tmp_path / "custom_sessions"
        )

        # 3. Explicit agent._agent_sessions_dir monkeypatch still wins when config_path is None.
        patched_dir = str(tmp_path / "patched_agent_sessions")
        monkeypatch.setattr(agent, "_agent_sessions_dir", lambda _aid: patched_dir)
        assert agent._resolve_agent_sessions_dir("claweval-T7") == patched_dir
        # Even with _agent_sessions_dir monkeypatched, explicit config_path still isolates.
        assert agent._resolve_agent_sessions_dir("claweval-T7", explicit_cfg) == str(
            explicit_cfg.parent / "agents" / "claweval-t7" / "sessions"
        )

    @pytest.mark.parametrize("agent_id", ["claweval-T88", None])
    def test_run_agent_continue_uses_explicit_config_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        agent_id: str | None,
    ) -> None:
        trap_cfg = _write_openclaw_config(tmp_path / "trap" / "openclaw.json")
        custom_cfg = _write_openclaw_config(tmp_path / "iso-cont" / "openclaw.json")
        expected_agent = (agent_id or "main").lower()
        iso_sessions = custom_cfg.parent / "agents" / expected_agent / "sessions"
        iso_sessions.mkdir(parents=True)
        transcript = iso_sessions / "turn-1.jsonl"
        transcript.write_text(
            '{"type":"message","message":{"role":"assistant","content":"first"}}\n',
            encoding="utf-8",
        )

        monkeypatch.setenv("OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setenv("OPENCLAW_HOME", str(tmp_path / "trap_home"))
        monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(trap_cfg))
        monkeypatch.setattr(agent, "SESSIONS_DIR", str(tmp_path / "trap_sessions"))
        monkeypatch.setattr(agent, "_tls", threading.local())
        monkeypatch.setattr(agent, "_terminate_process_group", lambda _p: None)
        _redirect_tmp_agent_logs(tmp_path, monkeypatch)

        seen_envs: list[dict[str, str]] = []

        def fake_popen(cmd, *, stdout, stderr, env, **kwargs):
            seen_envs.append(dict(env))
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(
                    '{"type":"message","message":{"role":"assistant","content":"second"}}\n'
                )
            json.dump(
                {"result": {"meta": {"agentMeta": {"sessionId": "turn-1"}}}}, stdout
            )
            return SimpleNamespace(returncode=0, communicate=lambda **kw: None)

        monkeypatch.setattr(agent.subprocess, "Popen", fake_popen)

        out = agent._run_agent_continue(
            "trial-88",
            "[user_agent]\nfollow up",
            timeout=20,
            agent_id=agent_id,
            transcript_id="turn-1",
            config_path=str(custom_cfg),
        )

        assert out == str(transcript)
        assert len(seen_envs) == 1
        assert seen_envs[0]["OPENCLAW_CONFIG"] == os.path.abspath(custom_cfg)
        assert seen_envs[0]["OPENCLAW_CONFIG_PATH"] == os.path.abspath(custom_cfg)
        assert seen_envs[0]["OPENCLAW_STATE_DIR"] == os.path.abspath(custom_cfg.parent)
        assert "OPENCLAW_HOME" not in seen_envs[0]

    def test_sandbox_tilde_config_path_expands_and_forwards_to_agent(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake_home = tmp_path / "fake_home"
        expected_cfg = _write_openclaw_config(
            fake_home / "custom-sandbox" / "openclaw.json", port=19111
        )
        trap_cfg = _write_openclaw_config(tmp_path / "trap" / "openclaw.json")

        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("OPENCLAW_CONFIG", str(trap_cfg))

        task_dir = tmp_path / "task"
        task_dir.mkdir()
        task_yaml = task_dir / "task.yaml"
        task_yaml.write_text(
            "task_id: T_TILDE\nprompt:\n  text: check tilde\n", encoding="utf-8"
        )
        trace_dir = tmp_path / "traces"
        trace_dir.mkdir()

        _install_fake_claw_eval(monkeypatch, "T_TILDE")
        recorded = _wire_sandbox_infra(monkeypatch, agent_id="claweval-t_tilde")

        session = tmp_path / "session.jsonl"
        session.write_text('{"type":"message"}\n', encoding="utf-8")
        captured: list[dict[str, object]] = []

        def fake_run_agent(*args: object, **kwargs: object) -> str:
            captured.append(dict(kwargs))
            return str(session)

        monkeypatch.setattr(sandbox, "run_agent", fake_run_agent)

        res = sandbox.execute_task_sandbox(
            str(task_yaml),
            str(task_dir),
            str(trace_dir),
            model_config={},
            gateway_port=19111,
            config_path="~/custom-sandbox/openclaw.json",
        )

        assert "error" not in res, res
        assert recorded["configure_tools"] == [str(expected_cfg)]
        assert recorded["restart_gateway"] == [(str(expected_cfg), 19111)]
        assert len(captured) == 1
        assert captured[0]["config_path"] == str(expected_cfg)
