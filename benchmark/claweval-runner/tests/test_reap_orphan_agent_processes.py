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

"""Regression tests for orphan agent reaping, gateway stop safety, and env config path validation."""

from __future__ import annotations

import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))


def _ps_output(lines: list[str]) -> MagicMock:
    result = MagicMock()
    result.returncode = 0
    result.stdout = "  PID  PPID  PGID COMMAND\n" + "\n".join(lines) + "\n"
    return result


class TestReapOrphanAgentMatching:
    """Strict argv matching in reap_orphan_agent_processes()."""

    def test_reaps_real_openclaw_agent_invocations_and_mcp_bridges(self) -> None:
        from ce_runner.infra import reap_orphan_agent_processes

        lines = [
            "101 1 101 openclaw agent --session-id claweval-t1 --message hi",
            "102 1 102 /usr/local/bin/openclaw agent --agent claweval-t2 --timeout 600",
            "103 1 103 node /usr/lib/openclaw/openclaw.mjs agent --session-id claweval-t3",
            "104 1 104 env FOO=1 openclaw agent --session-id claweval-t4",
            "105 1 105 /usr/bin/env -u HTTP_PROXY BAR=2 node /usr/lib/openclaw/openclaw.mjs agent --agent claweval-t5",
            (
                "106 1 106 node --input-type=module --eval "
                '\'import { readFileSync } from "node:fs"; await import(pathToFileURL(process.argv[1]).href);\' '
                "-- /usr/lib/node_modules/openclaw/openclaw.mjs agent --session-id claweval-t6 --message /tmp/p/message.txt"
            ),
            (
                "107 1 107 node --input-type=module --eval "
                'import { readFileSync } from "node:fs"; '
                'const value = process.argv.indexOf("--message") + 1; '
                "await import(pathToFileURL(process.argv[1]).href); "
                "-- /usr/lib/node_modules/openclaw/openclaw.mjs agent --session-id claweval-t7 --message /tmp/p/message.txt"
            ),
            "108 1 108 openclaw --profile dev agent --session-id claweval-t8",
            "109 1 109 python -m ce_runner.mcp_mock_services --task-yaml /abs/t1.yaml",
            "110 1 110 python -m ce_runner.mcp_sandbox_tools --task-yaml /abs/t2.yaml",
        ]
        with patch("ce_runner.infra.subprocess.run", return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            reap_orphan_agent_processes()

        killed = {c.args[0] for c in mock_killpg.call_args_list}
        assert killed == {101, 102, 103, 104, 105, 106, 107, 108, 109, 110}
        assert all(c.args[1] == signal.SIGTERM for c in mock_killpg.call_args_list)
        mock_kill.assert_not_called()

    def test_spares_openclaw_gateway_with_marker_in_config_path(self) -> None:
        from ce_runner.infra import reap_orphan_agent_processes

        lines = [
            "201 1 201 openclaw gateway --config /tmp/claweval-iso/openclaw.json",
            "202 1 202 node /usr/lib/openclaw/openclaw.mjs gateway --config /tmp/claweval-iso/openclaw.json",
            (
                "203 1 203 node --input-type=module --eval 'import(process.argv[1])' "
                "-- /usr/lib/openclaw/openclaw.mjs gateway --config /tmp/claweval-iso/openclaw.json"
            ),
            "204 1 204 openclaw --config /tmp/claweval-iso/openclaw.json gateway",
            "205 1 205 openclaw --profile agent gateway --config /tmp/claweval-iso/openclaw.json",
            "206 1 206 env OPENCLAW_CONFIG=/tmp/claweval-iso/openclaw.json openclaw gateway",
            "207 1 207 openclaw agents delete claweval-t1 --force",
            "208 1 208 /opt/claweval-dev/bin/openclaw agent --session-id user-main",
            "209 1 209 openclaw agent --session-id claweval-t9",
        ]
        with patch("ce_runner.infra.subprocess.run", return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            reap_orphan_agent_processes()

        killed = {c.args[0] for c in mock_killpg.call_args_list}
        assert killed == {209}
        mock_kill.assert_not_called()

    @pytest.mark.parametrize("blank_markers", [[""], [" "], ["   "], ["", "   ", "\t"], []])
    def test_blank_markers_never_match_gateway_or_agents(self, blank_markers: list[str]) -> None:
        from ce_runner.infra import reap_orphan_agent_processes

        lines = [
            "301 1 301 openclaw gateway",
            "302 1 302 openclaw gateway   --config /tmp/claweval-iso/openclaw.json",
            "303 1 303 openclaw agent --session-id claweval-t1",
        ]
        with patch("ce_runner.infra.subprocess.run", return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            reap_orphan_agent_processes(markers=blank_markers)

        mock_killpg.assert_not_called()
        mock_kill.assert_not_called()

    def test_mixed_blank_and_valid_markers_only_match_valid_marker_on_agent(self) -> None:
        from ce_runner.infra import reap_orphan_agent_processes

        lines = [
            "310 1 310 openclaw gateway --config /tmp/claweval-iso/openclaw.json",
            "311 1 311 openclaw agent --session-id user-main",
            "312 1 312 openclaw agent --session-id claweval-t1",
        ]
        with patch("ce_runner.infra.subprocess.run", return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            reap_orphan_agent_processes(markers=["", "   ", "claweval-"])

        killed = {c.args[0] for c in mock_killpg.call_args_list}
        assert killed == {312}
        mock_kill.assert_not_called()

    def test_spares_host_tools_editors_and_test_runners(self) -> None:
        from ce_runner.infra import kill_mcp_bridges, reap_orphan_agent_processes

        lines = [
            "401 1 401 tail -f /home/user/.openclaw/agents/claweval-t001/sessions/run.jsonl",
            "402 1 402 vim /home/user/.openclaw/workspace-claweval-t001/notes.txt",
            "403 1 403 grep error /home/user/.openclaw/agents/claweval-t001/run.log",
            "404 1 404 cat /home/user/.openclaw/agents/claweval-t001/sessions/run.jsonl",
            "405 1 405 less /home/user/.openclaw/agents/claweval-t001/sessions/run.jsonl",
            "406 1 406 python -m pytest -k openclaw_claweval-t1",
            "407 1 407 python -m unittest -k openclaw_claweval-t1",
            '408 1 408 grep "openclaw agent --session-id claweval-t1" /var/log/runner.log',
            '409 1 409 node -e "console.log(\'openclaw agent claweval-t1\')"',
            "410 1 410 grep ce_runner.mcp_mock_services /var/log/runner.log",
            "411 1 411 python -m pytest -k ce_runner.mcp_mock_services",
            "412 1 412 openclaw agent --session-id claweval-real",
        ]
        with patch("ce_runner.infra.subprocess.run", return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            reap_orphan_agent_processes()
            reaped_bridges = kill_mcp_bridges()

        killed = {c.args[0] for c in mock_killpg.call_args_list}
        assert killed == {412}
        assert reaped_bridges == 0
        mock_kill.assert_not_called()

    def test_orphans_only_and_shared_pgid_spare_gateway_with_marker_and_active_sibling(self) -> None:
        from ce_runner.infra import reap_orphan_agent_processes

        lines = [
            "300 1 300 openclaw gateway --config /tmp/claweval-iso/openclaw.json",
            "501 1 300 openclaw agent --session-id claweval-t1",
            "502 501 300 python orphan_child.py",
            "503 300 300 openclaw agent --session-id claweval-t2",
            "504 1 300 tail -f /home/user/.openclaw/agents/claweval-t1/run.log",
        ]
        with patch("ce_runner.infra.subprocess.run", return_value=_ps_output(lines)), \
             patch("ce_runner.infra.os.getpid", return_value=99999), \
             patch("ce_runner.infra.os.getpgrp", return_value=77777, create=True), \
             patch("ce_runner.infra.os.killpg", create=True) as mock_killpg, \
             patch("ce_runner.infra.os.kill") as mock_kill:
            reap_orphan_agent_processes(orphans_only=True)

        mock_killpg.assert_not_called()
        killed = {c.args[0] for c in mock_kill.call_args_list}
        assert killed == {501, 502}
        assert all(c.args[1] == signal.SIGTERM for c in mock_kill.call_args_list)


class TestStopGatewayResilience:
    """stop_gateway() logs warnings and returns cleanly on subprocess/OS errors."""

    @pytest.mark.parametrize(
        ("exc", "expected_fragment"),
        [
            (subprocess.TimeoutExpired(cmd=["openclaw", "gateway", "stop"], timeout=30), "timed out"),
            (FileNotFoundError("openclaw not found"), "failed"),
            (PermissionError("permission denied"), "failed"),
        ],
    )
    def test_stop_gateway_handles_subprocess_and_os_errors(
        self, exc: Exception, expected_fragment: str
    ) -> None:
        from ce_runner import infra

        logs: list[str] = []
        with patch.object(infra, "_gateway_env", return_value={}), \
             patch.object(infra.subprocess, "run", side_effect=exc), \
             patch.object(infra, "log", side_effect=logs.append), \
             patch.object(infra.time, "sleep") as mock_sleep:
            infra.stop_gateway()

        assert any("[WARN]" in msg and expected_fragment in msg for msg in logs)
        mock_sleep.assert_not_called()

    def test_stop_gateway_nonzero_exit_warns_and_sleeps(self) -> None:
        from ce_runner import infra

        logs: list[str] = []
        fake_res = SimpleNamespace(returncode=1, stderr=b"unit inactive\n")
        with patch.object(infra, "_gateway_env", return_value={}), \
             patch.object(infra.subprocess, "run", return_value=fake_res), \
             patch.object(infra, "log", side_effect=logs.append), \
             patch.object(infra.time, "sleep") as mock_sleep:
            infra.stop_gateway()

        assert any("[WARN]" in msg and "code 1" in msg and "unit inactive" in msg for msg in logs)
        mock_sleep.assert_called_once_with(2)


class TestResolveConfigPathControlWhitespace:
    """_resolve_config_path() rejects control-whitespace OPENCLAW_CONFIG values."""

    @pytest.mark.parametrize("bad_env", ["\n", "\r", "\t", "\x85", " \n "])
    def test_rejects_control_whitespace_only_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_env: str
    ) -> None:
        from ce_runner import infra

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setattr(infra, "OPENCLAW_CONFIG", infra._INITIAL_OPENCLAW_CONFIG)
        monkeypatch.setenv("OPENCLAW_CONFIG", bad_env)

        with pytest.raises(ValueError, match="control characters"):
            infra._resolve_config_path()

    @pytest.mark.parametrize("blank_env", ["", "   "])
    def test_plain_blank_env_still_falls_back_to_default_home_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank_env: str
    ) -> None:
        from ce_runner import infra

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setattr(infra, "OPENCLAW_CONFIG", infra._INITIAL_OPENCLAW_CONFIG)
        monkeypatch.setenv("OPENCLAW_CONFIG", blank_env)

        assert infra._resolve_config_path() == str(Path.home() / ".openclaw" / "openclaw.json")

    def test_nonblank_env_with_literal_spaces_is_preserved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ce_runner import infra

        spaced = tmp_path / "iso state " / "openclaw.json"
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setattr(infra, "OPENCLAW_CONFIG", infra._INITIAL_OPENCLAW_CONFIG)
        monkeypatch.setenv("OPENCLAW_CONFIG", str(spaced))

        assert infra._resolve_config_path() == str(spaced)
