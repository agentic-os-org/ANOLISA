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

"""Regression tests for forwarding and honoring MODEL_BASE_URL / MODEL_ID env vars."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
SETUP_ENV_SCRIPT = SCRIPTS_DIR / "setup_env.py"
CONFIGURE_MODEL_SCRIPT = SCRIPTS_DIR / "configure_model.py"


def _load_script(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_configure_model(
    *args: str,
    env_overrides: dict[str, str | None] | None = None,
    stdin_text: str = "",
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in ("MODEL_API_KEY", "MODEL_BASE_URL", "MODEL_ID", "JUDGE_MODEL_ID"):
        env.pop(key, None)
    if env_overrides:
        for key, value in env_overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return subprocess.run(
        [sys.executable, str(CONFIGURE_MODEL_SCRIPT), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
    )


def test_setup_model_config_forwards_model_base_url_and_updates_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_env = _load_script("setup_env_model_cfg_fwd", SETUP_ENV_SCRIPT)
    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs):
        captured_cmds.append(cmd)
        # Execute the real configure_model.py against tmp_path to verify end-to-end output.
        return subprocess.run(
            [sys.executable, cmd[1], "--config-dir", str(tmp_path), *cmd[2:]],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    monkeypatch.setattr(setup_env, "_venv_python", lambda: Path(sys.executable))
    monkeypatch.setattr(setup_env, "run", fake_run)
    monkeypatch.setenv("MODEL_API_KEY", "  sk-custom-key  ")
    monkeypatch.setenv("MODEL_BASE_URL", "  https://api.example.com/v1  ")
    monkeypatch.setenv("MODEL_ID", "  gpt-4o  ")
    monkeypatch.setenv("JUDGE_MODEL_ID", "  gpt-4.1  ")

    setup_env.setup_model_config()

    assert len(captured_cmds) == 1
    assert captured_cmds[0][2:] == [
        "--non-interactive",
        "--base-url", "https://api.example.com/v1",
        "--model-id", "gpt-4o",
        "--judge-model-id", "gpt-4.1",
    ]
    saved = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["model"]["api_key"] == "sk-custom-key"
    assert saved["model"]["base_url"] == "https://api.example.com/v1"
    assert saved["model"]["model_id"] == "gpt-4o"
    assert saved["judge"]["base_url"] == "https://api.example.com/v1"
    assert saved["judge"]["model_id"] == "gpt-4.1"
    assert saved["user_agent_model"]["base_url"] == "https://api.example.com/v1"
    assert saved["user_agent_model"]["model_id"] == "gpt-4o"


@pytest.mark.parametrize("raw_key", [None, "", "   \t "])
def test_setup_model_config_skips_missing_or_blank_api_key(
    monkeypatch: pytest.MonkeyPatch, raw_key: str | None
) -> None:
    setup_env = _load_script("setup_env_model_cfg_skip", SETUP_ENV_SCRIPT)
    called = False

    def fake_run(_cmd: list[str], **_kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(setup_env, "run", fake_run)
    if raw_key is None:
        monkeypatch.delenv("MODEL_API_KEY", raising=False)
    else:
        monkeypatch.setenv("MODEL_API_KEY", raw_key)
    monkeypatch.setenv("MODEL_BASE_URL", "https://api.example.com/v1")

    setup_env.setup_model_config()
    assert not called


def test_setup_model_config_omits_blank_optional_env_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_env = _load_script("setup_env_model_cfg_blank_opt", SETUP_ENV_SCRIPT)
    captured_cmds: list[list[str]] = []

    monkeypatch.setattr(setup_env, "_venv_python", lambda: Path(sys.executable))
    monkeypatch.setattr(setup_env, "run", lambda cmd, **_kw: captured_cmds.append(cmd))
    monkeypatch.setenv("MODEL_API_KEY", "sk-only-key")
    monkeypatch.setenv("MODEL_BASE_URL", "   ")
    monkeypatch.setenv("MODEL_ID", "\t")
    monkeypatch.setenv("JUDGE_MODEL_ID", " ")

    setup_env.setup_model_config()
    assert len(captured_cmds) == 1
    assert captured_cmds[0][2:] == ["--non-interactive"]


def test_configure_model_cli_honors_env_fallbacks_and_cli_precedence(
    tmp_path: Path,
) -> None:
    env_dir = tmp_path / "env_only"
    res = _run_configure_model(
        "--config-dir", str(env_dir),
        "--api-key", "sk-env-test",
        env_overrides={
            "MODEL_BASE_URL": "  https://env.example.com/v1  ",
            "MODEL_ID": "  env-model  ",
            "JUDGE_MODEL_ID": "  env-judge  ",
        },
    )
    assert res.returncode == 0, res.stderr
    saved = yaml.safe_load((env_dir / "config.yaml").read_text(encoding="utf-8"))
    assert saved["model"]["base_url"] == "https://env.example.com/v1"
    assert saved["model"]["model_id"] == "env-model"
    assert saved["judge"]["base_url"] == "https://env.example.com/v1"
    assert saved["judge"]["model_id"] == "env-judge"
    assert saved["user_agent_model"]["base_url"] == "https://env.example.com/v1"
    assert saved["user_agent_model"]["model_id"] == "env-model"

    cli_dir = tmp_path / "cli_wins"
    res_cli = _run_configure_model(
        "--config-dir", str(cli_dir),
        "--api-key", "sk-cli-test",
        "--base-url", "https://cli.example.com/v1",
        "--model-id", "cli-model",
        "--judge-model-id", "cli-judge",
        env_overrides={
            "MODEL_BASE_URL": "https://env.example.com/v1",
            "MODEL_ID": "env-model",
            "JUDGE_MODEL_ID": "env-judge",
        },
    )
    assert res_cli.returncode == 0, res_cli.stderr
    saved_cli = yaml.safe_load((cli_dir / "config.yaml").read_text(encoding="utf-8"))
    assert saved_cli["model"]["base_url"] == "https://cli.example.com/v1"
    assert saved_cli["model"]["model_id"] == "cli-model"
    assert saved_cli["judge"]["base_url"] == "https://cli.example.com/v1"
    assert saved_cli["judge"]["model_id"] == "cli-judge"
    assert saved_cli["user_agent_model"]["base_url"] == "https://cli.example.com/v1"
    assert saved_cli["user_agent_model"]["model_id"] == "cli-model"


def test_configure_model_interactive_uses_env_defaults_on_empty_prompts(
    tmp_path: Path,
) -> None:
    answers = "\n".join(["sk-interactive", "y", "", "", "", "", "", ""]) + "\n"
    res = _run_configure_model(
        "--config-dir", str(tmp_path),
        stdin_text=answers,
        env_overrides={
            "MODEL_BASE_URL": "  https://interactive.example.com/v1  ",
            "MODEL_ID": "  interactive-model  ",
            "JUDGE_MODEL_ID": "  interactive-judge  ",
        },
    )
    assert res.returncode == 0, res.stderr
    saved = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["model"]["base_url"] == "https://interactive.example.com/v1"
    assert saved["model"]["model_id"] == "interactive-model"
    assert saved["judge"]["base_url"] == "https://interactive.example.com/v1"
    assert saved["judge"]["model_id"] == "interactive-judge"
    assert saved["user_agent_model"]["base_url"] == "https://interactive.example.com/v1"
    assert saved["user_agent_model"]["model_id"] == "interactive-model"


def test_setup_model_config_failure_does_not_print_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_script("setup_env_model_cfg_failure", SETUP_ENV_SCRIPT)
    (tmp_path / "config.yaml").write_text(
        "model:\n  api_key: a\n  api_key: b\n", encoding="utf-8"
    )
    real_run = setup_env.run

    def run_in_tmp(cmd: list[str], **kwargs):
        return real_run([*cmd, "--config-dir", str(tmp_path)], **kwargs)

    monkeypatch.setattr(setup_env, "_venv_python", lambda: Path(sys.executable))
    monkeypatch.setattr(setup_env, "run", run_in_tmp)
    monkeypatch.setattr(setup_env, "VERBOSE", True)
    monkeypatch.setenv("MODEL_API_KEY", "sk-must-stay-private")
    with pytest.raises(SystemExit):
        setup_env.setup_model_config()
    output = "".join(capsys.readouterr())
    assert "COMMAND FAILED" in output
    assert "duplicate key" in output
    assert "sk-must-stay-private" not in output


def test_configure_model_non_interactive_reads_key_from_env(tmp_path: Path) -> None:
    for name, args, expected in (
        ("env", (), "sk-env"),
        ("flag", ("--api-key", "sk-flag"), "sk-flag"),
    ):
        res = _run_configure_model(
            "--non-interactive", "--config-dir", str(tmp_path / name), *args,
            env_overrides={"MODEL_API_KEY": "  sk-env  "},
        )
        assert res.returncode == 0, res.stderr
        saved = yaml.safe_load((tmp_path / name / "config.yaml").read_text(encoding="utf-8"))
        for role in ("model", "judge", "user_agent_model"):
            assert saved[role]["api_key"] == expected
        assert "sk-" not in res.stdout + res.stderr


@pytest.mark.parametrize("args", [("--api-key", ""), ("--non-interactive", "--api-key", " "), ("--model-id", "m")])
def test_configure_model_does_not_replace_a_missing_flag_with_the_env_key(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    res = _run_configure_model(
        "--config-dir", str(tmp_path), *args, env_overrides={"MODEL_API_KEY": "sk-env"},
    )
    assert res.returncode == 1
    assert "--api-key is required" in res.stderr
    assert not (tmp_path / "config.yaml").exists()


@pytest.mark.parametrize("key", [None, "  "])
def test_configure_model_non_interactive_requires_a_key(tmp_path: Path, key: str | None) -> None:
    res = _run_configure_model(
        "--non-interactive", "--config-dir", str(tmp_path),
        env_overrides={"MODEL_API_KEY": key}, stdin_text="sk-typed\n",
    )
    assert res.returncode == 1
    assert "MODEL_API_KEY is required" in res.stderr
    assert not (tmp_path / "config.yaml").exists()
