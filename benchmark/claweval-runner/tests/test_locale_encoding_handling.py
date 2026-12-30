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

"""Regression tests for locale-independent UTF-8 output handling."""

from __future__ import annotations

import importlib.util
import locale
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

RUNNER_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = RUNNER_ROOT / "scripts"
RUNNER_SRC = RUNNER_ROOT / "src"
if str(RUNNER_SRC) not in sys.path:
    sys.path.insert(0, str(RUNNER_SRC))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _load_script(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _force_ascii_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(locale, "getencoding", lambda: "ascii")
    monkeypatch.setattr(
        locale, "getpreferredencoding", lambda do_setlocale=True: "ascii"
    )


def _run_python(code: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )


def test_setup_env_run_decodes_utf8_output_under_ascii_locale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_env = _load_script("encoding_setup_env_run", SCRIPTS / "setup_env.py")
    _force_ascii_locale(monkeypatch)
    child = (
        "import sys; "
        "sys.stdout.buffer.write('✅ ok\\n'.encode('utf-8')); "
        "sys.stderr.buffer.write('⚠ warn\\n'.encode('utf-8'))"
    )

    result = setup_env.run([sys.executable, "-c", child], check=False)

    assert result.returncode == 0
    assert result.stdout == "✅ ok\n"
    assert result.stderr == "⚠ warn\n"


def test_setup_env_run_replaces_invalid_child_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_env = _load_script("encoding_setup_env_bad", SCRIPTS / "setup_env.py")
    _force_ascii_locale(monkeypatch)
    child = "import sys; sys.stdout.buffer.write(b'ok\\xff\\n')"

    result = setup_env.run([sys.executable, "-c", child], check=False)

    assert result.returncode == 0
    assert result.stdout == "ok\ufffd\n"


def test_setup_env_ensure_uv_decodes_utf8_version(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_env = _load_script("encoding_setup_env_uv", SCRIPTS / "setup_env.py")
    _force_ascii_locale(monkeypatch)
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if cmd == ["uv", "--version"]:
            child = "import sys; sys.stdout.buffer.write(b'uv \\xff\\n')"
            return real_run([sys.executable, "-c", child], **kwargs)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    setup_env.ensure_uv()

    output = capsys.readouterr().out
    assert "uv detected: uv \ufffd" in output


def test_setup_env_check_handles_legacy_console_encoding(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "config-😀"
    config_dir.mkdir()
    config_path = config_dir / "missing.json"
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp936"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "setup_env.py"),
            "--check",
            "--config",
            str(config_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )

    assert "UnicodeEncodeError" not in result.stderr
    assert "Traceback" not in result.stderr
    assert "Checking prerequisites" in result.stdout


def test_generate_trial_reports_prints_unicode_paths_under_cp936(
    tmp_path: Path,
) -> None:
    trace_dir = tmp_path / "trace-😀"
    tasks_dir = tmp_path / "tasks-😀"
    output_dir = tmp_path / "out-😀"
    trace_dir.mkdir()
    tasks_dir.mkdir()
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp936"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "generate_trial_reports.py"),
            "--no-llm",
            "--trace-dir",
            str(trace_dir),
            "--tasks-dir",
            str(tasks_dir),
            "--output-dir",
            str(output_dir),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert "UnicodeEncodeError" not in result.stderr
    assert "Reports written to:" in result.stdout


def test_debug_task_configure_stdio_handles_legacy_encoding() -> None:
    code = (
        "import sys; "
        f"sys.path.insert(0, {str(SCRIPTS)!r}); "
        "import debug_task; "
        "debug_task._configure_stdio_safe(); "
        "print('→ ✓')"
    )
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp936"
    result = _run_python(code, env=env)

    assert result.returncode == 0, result.stderr
    assert "UnicodeEncodeError" not in result.stderr


def test_tool_injector_register_mcp_cli_decodes_utf8_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ce_runner import tool_injector

    _force_ascii_locale(monkeypatch)
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        assert cmd[0] == "openclaw"
        child = (
            "import sys; "
            "sys.stderr.buffer.write(b'\\xff failed\\n'); "
            "raise SystemExit(1)"
        )
        return real_run([sys.executable, "-c", child], **kwargs)

    monkeypatch.setattr(tool_injector, "subprocess", SimpleNamespace(run=fake_run))
    monkeypatch.setattr(tool_injector, "_openclaw_cli_env", lambda *_: os.environ.copy())
    messages: list[str] = []
    monkeypatch.setattr(tool_injector, "log", messages.append)

    tool_injector.ToolInjector._register_mcp_cli("srv", {"command": "x"})

    assert any("\ufffd failed" in message for message in messages)
