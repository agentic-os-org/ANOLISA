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

"""Tests for scripts/check_openclaw_env.py."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_openclaw_env.py"


@pytest.fixture(scope="module")
def script_mod():
    spec = importlib.util.spec_from_file_location("test_check_openclaw_env", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["test_check_openclaw_env"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_missing_config_is_not_an_issue(script_mod, tmp_path):
    """A machine that never ran openclaw is clean, not artifact-polluted."""
    missing = tmp_path / "openclaw.json"
    with patch.object(script_mod, "OPENCLAW_CONFIG", missing):
        assert script_mod.check_config() == []


def test_config_with_claweval_agent_is_an_issue(script_mod, tmp_path):
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(
        '{"agents": {"list": [{"id": "claweval-t1"}]},'
        ' "mcp": {"servers": {}}, "tools": {}}'
    )
    with patch.object(script_mod, "OPENCLAW_CONFIG", cfg):
        issues = script_mod.check_config()
    assert any("claweval agents in config" in i for i in issues)


def test_fix_env_succeeds_when_config_absent(script_mod, tmp_path, capsys):
    """--fix must not report failure merely because openclaw.json is absent.

    Every destructive cleanup helper is patched: _fix_processes kills
    real processes and _fix_docker_containers removes real containers,
    so this test must never execute either for real. The call
    assertions pin that fix_env()'s path does reach them — which is
    exactly why an unpatched list is dangerous, not theoretical.
    """
    missing = tmp_path / "openclaw.json"
    with patch.object(script_mod, "OPENCLAW_CONFIG", missing), \
         patch.object(script_mod, "_fix_filesystem",
                      return_value=["removed workspace dir"]) as fix_fs, \
         patch.object(script_mod, "_fix_processes",
                      return_value=[]) as fix_procs, \
         patch.object(script_mod, "_fix_docker_containers",
                      return_value=[]) as fix_docker, \
         patch.object(script_mod, "check_filesystem", return_value=[]), \
         patch.object(script_mod, "check_processes", return_value=[]), \
         patch.object(script_mod, "check_docker_containers", return_value=[]):
        assert script_mod.fix_env() is True
        fix_fs.assert_called_once()
        fix_procs.assert_called_once()
        fix_docker.assert_called_once()
    out = capsys.readouterr().out
    assert "issue(s) remain" not in out


@pytest.mark.parametrize(
    ("remaining_issues", "exit_code", "message"),
    [
        (["leftover workspace"], 2, "Cleanup incomplete"),
        ([], 0, "Environment is now clean"),
    ],
    ids=["artifact-remains", "artifact-cleared"],
)
def test_main_fix_rechecks_when_no_cleanup_actions(
    script_mod, tmp_path, capsys, remaining_issues, exit_code, message
):
    with (
        patch.object(sys, "argv", [str(SCRIPT_PATH), "--fix"]),
        patch.object(script_mod, "OPENCLAW_CONFIG", tmp_path / "openclaw.json"),
        patch.object(script_mod, "_fix_filesystem", return_value=[]),
        patch.object(script_mod, "_fix_processes", return_value=[]),
        patch.object(script_mod, "_fix_docker_containers", return_value=[]),
        patch.object(
            script_mod,
            "check_filesystem",
            side_effect=[["leftover workspace"], remaining_issues],
        ) as check_fs,
        patch.object(script_mod, "check_processes", return_value=[]),
        patch.object(script_mod, "check_docker_containers", return_value=[]),
        pytest.raises(SystemExit) as exc,
    ):
        script_mod.main()

    assert exc.value.code == exit_code
    assert check_fs.call_count == 2
    assert message in capsys.readouterr().out


@pytest.mark.parametrize(
    "blank_args",
    [
        ["--config", ""],
        ["--config", "   "],
        ["--config="],
        ["-c", ""],
        ["-c", "\t "],
        ["--config", "", "--fix"],
        ["--config", "   ", "--fix"],
        ["--config=", "--fix"],
        ["-c", "", "--fix"],
    ],
)
def test_cli_rejects_blank_config_without_touching_default_or_env_profile(
    tmp_path: Path, blank_args: list[str]
):
    home = tmp_path / "home"
    default_dir = home / ".openclaw"
    default_cfg = default_dir / "openclaw.json"
    default_ws = default_dir / "workspace-claweval-t1"
    default_ws.mkdir(parents=True)
    polluted = (
        '{"agents": {"list": [{"id": "claweval-t1"}]},'
        ' "mcp": {"servers": {"ce-mock-t1": {}}}, "tools": {"profile": "minimal"}}\n'
    )
    default_cfg.write_text(polluted, encoding="utf-8")

    env_dir = tmp_path / "env-profile"
    env_cfg = env_dir / "openclaw.json"
    env_ws = env_dir / "workspace-claweval-t2"
    env_ws.mkdir(parents=True)
    env_cfg.write_text(polluted, encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "OPENCLAW_CONFIG": str(env_cfg),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
    )
    res = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *blank_args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert res.returncode == 2
    assert "--config must not be empty" in res.stderr
    assert "Checking" not in res.stdout
    assert default_cfg.read_text(encoding="utf-8") == polluted
    assert default_ws.is_dir()
    assert env_cfg.read_text(encoding="utf-8") == polluted
    assert env_ws.is_dir()


def test_main_rejects_nul_config_and_omitted_config_keeps_default_fallback(
    script_mod, tmp_path: Path, capsys
):
    with (
        patch.object(script_mod, "check_config") as check_cfg,
        patch.object(script_mod, "fix_env") as fix_fn,
        pytest.raises(SystemExit) as nul_exc,
    ):
        script_mod.main(["--config", "bad\x00openclaw.json", "--fix"])

    assert nul_exc.value.code == 2
    assert "NUL" in capsys.readouterr().err
    check_cfg.assert_not_called()
    fix_fn.assert_not_called()

    seen: list[object] = []
    with (
        patch.object(script_mod, "OPENCLAW_CONFIG", tmp_path / "openclaw.json"),
        patch.object(
            script_mod,
            "check_config",
            side_effect=lambda c=None: seen.append(c) or [],
        ),
        patch.object(script_mod, "check_filesystem", return_value=[]),
        patch.object(script_mod, "check_processes", return_value=[]),
        patch.object(script_mod, "check_docker_containers", return_value=[]),
        pytest.raises(SystemExit) as ok_exc,
    ):
        script_mod.main([])

    assert ok_exc.value.code == 0
    assert seen == [None]
