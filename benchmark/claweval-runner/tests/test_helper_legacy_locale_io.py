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

"""Regression tests for legacy-locale Unicode output and child decoding."""

from __future__ import annotations

import collections
import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

RUNNER = Path(__file__).resolve().parents[1]
SCRIPTS = RUNNER / "scripts"
if str(RUNNER / "src") not in sys.path:
    sys.path.insert(0, str(RUNNER / "src"))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _legacy_env(encoding: str = "cp936") -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONIOENCODING": encoding,
    }


def _py311_version_info():
    version_info = collections.namedtuple(
        "version_info", "major minor micro releaselevel serial"
    )
    return version_info(3, 11, 0, "final", 0)


def _load_script(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    saved_version = sys.version_info
    if sys.version_info < (3, 11):
        sys.version_info = _py311_version_info()
    try:
        spec.loader.exec_module(module)
    finally:
        sys.version_info = saved_version
    return module


class _LegacyStream:
    def __init__(self, encoding: str) -> None:
        self.encoding = encoding
        self.errors = "strict"

    def reconfigure(self, **kwargs: object) -> None:
        if "encoding" in kwargs:
            self.encoding = str(kwargs["encoding"])
        if "errors" in kwargs:
            self.errors = str(kwargs["errors"])


@pytest.mark.parametrize(
    ("filename", "name"),
    [
        ("generate_trial_reports.py", "legacy_io_reports"),
        ("setup_env.py", "legacy_io_setup_env"),
        ("debug_task.py", "legacy_io_debug_task"),
    ],
)
@pytest.mark.parametrize(
    ("encoding", "expected"),
    [
        ("cp936", "utf-8"),
        ("cp1252", "utf-8"),
        ("ascii", "utf-8"),
        ("utf-16-le", "utf-16-le"),
        ("utf-8", "utf-8"),
    ],
)
def test_configure_stdio_safe_upgrades_legacy_encodings(
    filename: str,
    name: str,
    encoding: str,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script(name, filename)
    stdout = _LegacyStream(encoding)
    stderr = _LegacyStream(encoding)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    module._configure_stdio_safe()

    assert (stdout.encoding, stdout.errors) == (expected, "replace")
    assert (stderr.encoding, stderr.errors) == (expected, "replace")


@pytest.mark.parametrize("encoding", ["cp936", "cp1252", "ascii"])
def test_generate_trial_reports_unicode_path_under_legacy_locale(
    tmp_path: Path, encoding: str
) -> None:
    traces = tmp_path / "traces"
    tasks = tmp_path / "tasks"
    traces.mkdir()
    tasks.mkdir()
    output = tmp_path / "报告-😀"

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "generate_trial_reports.py"),
            "--no-llm",
            "--trace-dir",
            str(traces),
            "--tasks-dir",
            str(tasks),
            "--output-dir",
            str(output),
        ],
        env=_legacy_env(encoding),
        capture_output=True,
        timeout=60,
    )

    stderr = result.stderr.decode("utf-8", "replace")
    stdout = result.stdout.decode("utf-8", "replace")
    assert result.returncode == 0, stderr
    assert "UnicodeEncodeError" not in stderr and "Traceback" not in stderr
    assert str(output) in stdout


def test_setup_env_check_prints_unicode_under_cp936(tmp_path: Path) -> None:
    empty_bin = tmp_path / "bin"
    empty_bin.mkdir()
    missing = tmp_path / "missing.json"
    wrapper = (
        "import collections, runpy, sys\n"
        "if sys.version_info < (3, 11):\n"
        "    vi = collections.namedtuple('vi', 'major minor micro releaselevel serial')\n"
        "    sys.version_info = vi(3, 11, 0, 'final', 0)\n"
        "script = sys.argv[1]\n"
        "sys.argv = [script, *sys.argv[2:]]\n"
        "runpy.run_path(script, run_name='__main__')\n"
    )
    env = _legacy_env("cp936")
    env["PATH"] = str(empty_bin)
    env["HOME"] = str(tmp_path / "home")

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            wrapper,
            str(SCRIPTS / "setup_env.py"),
            "--check",
            "--config",
            str(missing),
        ],
        env=env,
        capture_output=True,
        timeout=120,
    )

    stdout = result.stdout.decode("utf-8", "replace")
    stderr = result.stderr.decode("utf-8", "replace")
    assert result.returncode in (1, 2), stderr
    assert "UnicodeEncodeError" not in stderr and "Traceback" not in stderr
    assert "ce-runner Environment Check" in stdout
    assert "✅" in stdout or "❌" in stdout


def test_setup_env_run_decodes_non_locale_child_bytes(tmp_path: Path) -> None:
    child = tmp_path / "child.py"
    child.write_text(
        "import sys\n"
        "sys.stdout.buffer.write(b'out ' + bytes([0xff, 0xfe, 0x80]) + b'\\n')\n"
        "sys.stderr.buffer.write(b'err ' + bytes([0xff]) + b'\\n')\n",
        encoding="utf-8",
    )
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import collections, importlib.util, sys\n"
        "vi = collections.namedtuple('vi', 'major minor micro releaselevel serial')\n"
        "sys.version_info = vi(3, 11, 0, 'final', 0)\n"
        "spec = importlib.util.spec_from_file_location('setup_env_io', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "module._configure_stdio_safe()\n"
        "result = module.run([sys.executable, sys.argv[2]], check=False)\n"
        "assert result.returncode == 0\n"
        "assert 'out ' in result.stdout and 'err ' in result.stderr\n"
        "print('CHILD_DECODED')\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(driver), str(SCRIPTS / "setup_env.py"), str(child)],
        env=_legacy_env("cp936"),
        capture_output=True,
        timeout=60,
    )

    stdout = result.stdout.decode("utf-8", "replace")
    stderr = result.stderr.decode("utf-8", "replace")
    assert result.returncode == 0, stderr
    assert "CHILD_DECODED" in stdout
    assert "UnicodeDecodeError" not in stderr and "Traceback" not in stderr


def test_register_mcp_cli_passes_utf8_decoding(monkeypatch: pytest.MonkeyPatch) -> None:
    from ce_runner import tool_injector

    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(tool_injector.subprocess, "run", fake_run)
    tool_injector.ToolInjector._register_mcp_cli(
        "demo", {"command": "python"}, config_path="/tmp/openclaw.json"
    )

    assert captured["text"] is True
    assert captured["encoding"] == "utf-8"
    assert captured["errors"] == "replace"


def test_register_mcp_cli_survives_non_locale_child_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_openclaw = bin_dir / "openclaw"
    fake_openclaw.write_text(
        "#!/bin/sh\nprintf '\\377\\376' >&1\nprintf '\\377' >&2\nexit 0\n",
        encoding="ascii",
    )
    fake_openclaw.chmod(fake_openclaw.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    config = tmp_path / "openclaw.json"
    config.write_text("{}\n", encoding="utf-8")

    from ce_runner import tool_injector

    tool_injector.ToolInjector._register_mcp_cli(
        "demo", {"command": "python"}, config_path=config
    )


def test_ensure_user_session_persistent_passes_utf8_decoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ce_runner import infra

    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout="Linger=yes\n", stderr="")

    monkeypatch.delenv("USER", raising=False)
    monkeypatch.setattr(
        infra.subprocess,
        "check_output",
        lambda *args, **kwargs: "tester\n",
    )
    monkeypatch.setattr(infra.subprocess, "run", fake_run)

    infra.ensure_user_session_persistent()

    assert captured["text"] is True
    assert captured["encoding"] == "utf-8"
    assert captured["errors"] == "replace"
