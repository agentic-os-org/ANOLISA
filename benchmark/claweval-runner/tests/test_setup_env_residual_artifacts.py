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

"""Residual ce-runner artifact checks must agree across setup and cleanup scripts."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Self
from unittest.mock import MagicMock, patch

import pytest

RUNNER_ROOT = Path(__file__).resolve().parents[1]
SETUP_ENV_SCRIPT = RUNNER_ROOT / "scripts" / "setup_env.py"
CHECK_ENV_SCRIPT = RUNNER_ROOT / "scripts" / "check_openclaw_env.py"


def _load_script(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_openclaw_config(
    path: Path, *, mcp_servers: dict[str, dict[str, str]] | None = None
) -> None:
    payload: dict[str, object] = {
        "gateway": {
            "port": 18789,
            "auth": {"token": "fixture"},
            "http": {"endpoints": {"chatCompletions": {"enabled": True}}},
        }
    }
    if mcp_servers is not None:
        payload["mcp"] = {"servers": mcp_servers}
    path.write_text(json.dumps(payload), encoding="utf-8")


def _prepare_claw_eval(tmp_path: Path) -> Path:
    claw_eval = tmp_path / "claw-eval"
    task = claw_eval / "tasks" / "T001"
    task.mkdir(parents=True)
    (claw_eval / "pyproject.toml").write_text(
        "[project]\nname = 'fixture'\n", encoding="utf-8"
    )
    (task / "task.yaml").write_text("task_id: T001\n", encoding="utf-8")
    (claw_eval / "config.yaml").write_text(
        "model:\n  api_key: k\n  base_url: u\n  model_id: m\n"
        "judge:\n  api_key: k\n  base_url: u\n  model_id: m\n",
        encoding="utf-8",
    )
    return claw_eval


class _FreeSocket:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def setsockopt(self, *args: object) -> None:
        return None

    def bind(self, *args: object) -> None:
        return None


def _run_check_mode(
    setup_env: ModuleType, config: Path, claw_eval: Path
) -> None:
    with (
        patch.object(setup_env, "CLAW_EVAL_DIR", claw_eval),
        patch.object(setup_env, "CLAW_EVAL_TASKS_DIR", claw_eval / "tasks"),
        patch.object(setup_env, "check_prerequisites", return_value=([], [])),
        patch.object(setup_env, "_scan_missing_fixtures", return_value={}),
        patch("shutil.which", return_value="/usr/bin/fake"),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ),
        patch("httpx.get", return_value=SimpleNamespace(status_code=200)),
        patch("socket.socket", return_value=_FreeSocket()),
        patch("importlib.import_module", return_value=MagicMock()),
        patch.dict(
            sys.modules,
            {
                "ce_runner.preflight": SimpleNamespace(
                    check_openclaw_plugins=list, check_docker=list
                )
            },
        ),
    ):
        setup_env.run_check_mode(config_path=config)


@pytest.mark.parametrize(
    ("model", "judge", "environment", "missing"),
    [
        ("{}", "{}", {"MODEL_ID": "agent", "JUDGE_MODEL_ID": "judge"}, None),
        ("{}", "{model_id: j}", {"MODEL_MODEL_ID": "wrong"}, "model"),
        ("{model_id: '  '}", "{model_id: j}", {"MODEL_ID": "  "}, "model"),
        ("{model_id: m}", "{model_id: '  '}", {}, "judge"),
        ("{model_id: true}", "{model_id: j}", {}, "model"),
        ("{model_id: m}", "{model_id: .inf}", {}, "judge"),
        ("{model_id: 0}", "{model_id: '  '}", {"JUDGE_MODEL_ID": "j"}, None),
    ],
)
def test_setup_check_uses_runner_model_ids(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    judge: str,
    environment: dict[str, str],
    missing: str | None,
) -> None:
    setup_env = _load_script("setup_env_model_ids", SETUP_ENV_SCRIPT)
    config = tmp_path / "openclaw.json"
    _write_openclaw_config(config)
    claw_eval = _prepare_claw_eval(tmp_path)
    (claw_eval / "config.yaml").write_text(f"model: {model}\njudge: {judge}\n", encoding="utf-8")
    for variable in ("MODEL_ID", "MODEL_MODEL_ID", "JUDGE_MODEL_ID"):
        monkeypatch.delenv(variable, raising=False)
    for prefix in ("MODEL", "JUDGE"):
        monkeypatch.setenv(f"{prefix}_API_KEY", "fixture")
        monkeypatch.setenv(f"{prefix}_BASE_URL", "https://example.org")
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(SystemExit) as exit_info:
        _run_check_mode(setup_env, config, claw_eval)

    output = capsys.readouterr().out
    assert exit_info.value.code == (1 if missing else 0), output
    if missing:
        assert f"{missing} config missing: ['model_id']" in output
    else:
        assert "Model + judge config complete" in output


def test_setup_check_rejects_repeated_model_config_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_script("setup_env_duplicate_config", SETUP_ENV_SCRIPT)
    config = tmp_path / "openclaw.json"
    _write_openclaw_config(config)
    claw_eval = _prepare_claw_eval(tmp_path)
    model_config = claw_eval / "config.yaml"
    text = (
        "model:\n  api_key: fixture-first\n  api_key: fixture-second\n"
        "  base_url: https://example.org\n  model_id: m\n"
        "judge:\n  api_key: fixture\n  base_url: https://example.org\n  model_id: j\n"
    )
    model_config.write_text(text, encoding="utf-8")

    with pytest.raises(SystemExit) as exit_info:
        _run_check_mode(setup_env, config, claw_eval)

    output = capsys.readouterr().out
    assert exit_info.value.code == 1, output
    assert "duplicate key at line 3, column 3 (first used at line 2)" in output
    assert "Model + judge config complete" not in output
    for private_text in ("api_key", "fixture-first", "fixture-second"):
        assert private_text not in output
    assert model_config.read_text(encoding="utf-8") == text


def test_setup_env_check_reports_residual_agent_dirs_and_mcporter_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_script("setup_env_residual_dirs", SETUP_ENV_SCRIPT)
    openclaw_dir = tmp_path / "openclaw"
    (openclaw_dir / "agents" / "claweval-T001").mkdir(parents=True)
    (openclaw_dir / "mcporter").mkdir(parents=True)
    (openclaw_dir / "mcporter" / "claw-eval-T001.json").write_text(
        "{}", encoding="utf-8"
    )
    config = openclaw_dir / "openclaw.json"
    _write_openclaw_config(config)
    claw_eval = _prepare_claw_eval(tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        _run_check_mode(setup_env, config, claw_eval)

    assert exc_info.value.code == 1
    output = capsys.readouterr().out
    quoted = shlex.quote(str(config))
    assert "Residual agent dirs: 1 found" in output
    assert "Residual mcporter configs: 1 found" in output
    assert f"Fix: python scripts/check_openclaw_env.py --config {quoted} --fix" in output
    assert "No residual artifacts" not in output


def test_setup_env_check_ignores_unrelated_agent_and_mcporter_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_script("setup_env_residual_unrelated", SETUP_ENV_SCRIPT)
    openclaw_dir = tmp_path / "openclaw"
    (openclaw_dir / "agents" / "main").mkdir(parents=True)
    (openclaw_dir / "mcporter").mkdir(parents=True)
    (openclaw_dir / "mcporter" / "user.json").write_text("{}", encoding="utf-8")
    (openclaw_dir / "workspace-other").mkdir()
    config = openclaw_dir / "openclaw.json"
    _write_openclaw_config(config)
    claw_eval = _prepare_claw_eval(tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        _run_check_mode(setup_env, config, claw_eval)

    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    assert "No residual artifacts" in output
    assert "Residual agent dirs" not in output
    assert "Residual mcporter configs" not in output


@pytest.mark.parametrize("has_residual", [False, True])
def test_setup_check_reads_bom_prefixed_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], has_residual: bool
) -> None:
    setup_env = _load_script("setup_env_bom", SETUP_ENV_SCRIPT)
    config = tmp_path / "openclaw.json"
    servers = {"ce-mock-test": {"command": "python"}} if has_residual else None
    _write_openclaw_config(config, mcp_servers=servers)
    config.write_bytes(b"\xef\xbb\xbf" + config.read_bytes())
    original = config.read_bytes()

    with pytest.raises(SystemExit) as exc_info:
        _run_check_mode(setup_env, config, _prepare_claw_eval(tmp_path))

    output = capsys.readouterr().out
    assert "openclaw config well-formed" in output
    assert "Gateway healthy (port 18789)" in output
    assert config.read_bytes() == original
    if has_residual:
        assert exc_info.value.code == 1
        assert "Residual MCP servers: ['ce-mock-test']" in output
        assert "No residual artifacts" not in output
    else:
        assert exc_info.value.code == 0
        assert "No residual artifacts" in output


def test_setup_check_rejects_malformed_json_after_bom(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_script("setup_env_invalid_bom", SETUP_ENV_SCRIPT)
    config = tmp_path / "openclaw.json"
    config.write_text('{"gateway":', encoding="utf-8-sig")

    with pytest.raises(SystemExit) as exc_info:
        _run_check_mode(setup_env, config, _prepare_claw_eval(tmp_path))

    output = capsys.readouterr().out
    assert exc_info.value.code == 1
    assert "openclaw config unreadable" in output
    assert "Gateway healthy" not in output


def test_setup_env_check_flags_mixed_case_mcp_server(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_script("setup_env_residual_mcp_case", SETUP_ENV_SCRIPT)
    openclaw_dir = tmp_path / "openclaw"
    openclaw_dir.mkdir()
    config = openclaw_dir / "openclaw.json"
    _write_openclaw_config(
        config, mcp_servers={"CE-MOCK-Upper": {"command": "python"}}
    )
    claw_eval = _prepare_claw_eval(tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        _run_check_mode(setup_env, config, claw_eval)

    assert exc_info.value.code == 1
    output = capsys.readouterr().out
    assert "Residual MCP servers: ['CE-MOCK-Upper']" in output
    assert "No residual artifacts" not in output


def test_check_openclaw_env_flags_and_removes_mixed_case_mcp_servers(
    tmp_path: Path,
) -> None:
    check_env = _load_script("check_env_mcp_case", CHECK_ENV_SCRIPT)
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "CE-MOCK-Upper": {"command": "python"},
                        "Claw-Eval-Mixed": {"command": "python"},
                        "Ce-Sb-Mixed": {"command": "python"},
                        "user-server": {"command": "python"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    issues = check_env.check_config(config_path)
    assert "mcp.server 'CE-MOCK-Upper' still present" in issues
    assert "mcp.server 'Claw-Eval-Mixed' still present" in issues
    assert "mcp.server 'Ce-Sb-Mixed' still present" in issues
    assert not any("user-server" in issue for issue in issues)

    config = json.loads(config_path.read_text(encoding="utf-8"))
    removed = check_env._fix_mcp_servers(config)
    assert sorted(removed) == ["CE-MOCK-Upper", "Ce-Sb-Mixed", "Claw-Eval-Mixed"]
    assert list(config["mcp"]["servers"]) == ["user-server"]


def _run_check_env_cli(
    tmp_path: Path, config: Path, *extra_args: str
) -> subprocess.CompletedProcess[str]:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir(exist_ok=True)
    env = {
        "PATH": str(empty_bin),
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    if os.environ.get("SYSTEMROOT"):
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return subprocess.run(
        [sys.executable, str(CHECK_ENV_SCRIPT), "--config", str(config), *extra_args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )


def test_check_openclaw_env_cli_reports_mixed_case_mcp_server(
    tmp_path: Path,
) -> None:
    config = tmp_path / "openclaw.json"
    config.write_text(
        json.dumps({"mcp": {"servers": {"CE-MOCK-Upper": {"command": "python"}}}}),
        encoding="utf-8",
    )

    result = _run_check_env_cli(tmp_path, config)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "mcp.server 'CE-MOCK-Upper' still present" in result.stdout
    assert "Environment is clean" not in result.stdout


def test_check_openclaw_env_cli_fix_removes_mixed_case_mcp_server(
    tmp_path: Path,
) -> None:
    config = tmp_path / "openclaw.json"
    config.write_text(
        json.dumps({"mcp": {"servers": {"CE-MOCK-Upper": {"command": "python"}}}}),
        encoding="utf-8",
    )

    result = _run_check_env_cli(tmp_path, config, "--fix")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Environment is now clean" in result.stdout
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["mcp"]["servers"] == {}
