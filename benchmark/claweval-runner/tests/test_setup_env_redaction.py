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

"""Regression tests for masking URL credentials in setup_env command logs."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
SETUP_ENV_SCRIPT = SCRIPTS_DIR / "setup_env.py"


def _load_setup_env(name: str = "setup_env_redaction") -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SETUP_ENV_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_redact_text_masks_userinfo_and_credential_parameters() -> None:
    setup_env = _load_setup_env()

    text = (
        "connect https://user:secret@api.example.com/v1?region=west&token=abc"
        "&api%5Fkey=xyz#sig=signature"
    )

    redacted = setup_env._redact_text(text)

    assert redacted == (
        "connect https://***@api.example.com/v1?region=west&token=***"
        "&api%5Fkey=***#sig=***"
    )
    assert "secret" not in redacted
    assert "token=abc" not in redacted
    assert "signature" not in redacted


def test_redact_text_leaves_plain_text_and_safe_urls_unchanged() -> None:
    setup_env = _load_setup_env()

    text = "installed https://example.com/v1?region=west and done"

    assert setup_env._redact_text(text) == text


def test_verbose_run_masks_credentials_but_passes_original_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_setup_env("setup_env_redaction_verbose")
    monkeypatch.setattr(setup_env, "VERBOSE", True)
    received: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        received.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="configured https://user:secret@api.example.com/v1\n",
            stderr="",
        )

    monkeypatch.setattr(setup_env.subprocess, "run", fake_run)

    setup_env.run(
        ["python", "configure_model.py", "--base-url", "https://user:secret@api.example.com/v1"]
    )

    output = capsys.readouterr().out
    assert received == [
        ["python", "configure_model.py", "--base-url", "https://user:secret@api.example.com/v1"]
    ]
    assert "https://***@api.example.com/v1" in output
    assert "user:secret" not in output
    assert "secret" not in output


def test_failed_run_masks_command_stdout_and_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_setup_env("setup_env_redaction_failure")
    monkeypatch.setattr(setup_env, "VERBOSE", False)

    def fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="request used https://user:secret@api.example.com/v1?api_key=leaked\n",
            stderr="failed: https://user:secret@api.example.com/v1?token=leaked2\n",
        )

    monkeypatch.setattr(setup_env.subprocess, "run", fake_run)

    with pytest.raises(SystemExit) as excinfo:
        setup_env.run(
            ["python", "configure_model.py", "--base-url", "https://user:secret@api.example.com/v1"]
        )

    output = capsys.readouterr().out
    assert excinfo.value.code == 1
    assert "https://***@api.example.com/v1" in output
    assert "api_key=***" in output
    assert "token=***" in output
    assert "user:secret" not in output
    assert "leaked" not in output


def test_timeout_masks_command_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_setup_env("setup_env_redaction_timeout")

    def fake_run(cmd, **_kwargs):
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(setup_env.subprocess, "run", fake_run)

    with pytest.raises(SystemExit) as excinfo:
        setup_env.run(
            ["python", "configure_model.py", "--base-url", "https://user:secret@api.example.com/v1"],
            timeout=5,
        )

    output = capsys.readouterr().out
    assert excinfo.value.code == 1
    assert "https://***@api.example.com/v1" in output
    assert "user:secret" not in output
    assert "secret" not in output
