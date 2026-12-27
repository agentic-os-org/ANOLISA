# SPDX-License-Identifier: Apache-2.0
"""Raw single-byte C1 controls are rejected in installer HOME and Claude API keys."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLAUDE_SCRIPT = ROOT / "ai/install-claude-code/scripts/install-claude-code.sh"
HERMES_SCRIPT = ROOT / "ai/install-hermes/scripts/install.sh"
QWENPAW_SCRIPT = ROOT / "ai/install-qwenpaw/scripts/setup.sh"
OPENCLAW_SCRIPT = ROOT / "ai/install-openclaw/scripts/install_openclaw.py"
BASH = shutil.which("bash")
ENV_BIN = shutil.which("env")
HOME_ERROR = "HOME must not contain control characters"
RAW_C1 = (b"\x80", b"\x85", b"\x9f")
POSIX_TOOLS = (
    "bash", "cat", "chmod", "cp", "cut", "date", "dirname", "env", "grep", "id", "ln", "mkdir", "mktemp", "mv", "pwd", "rm", "sed", "sh", "sleep", "tr", "uname", "which",
)


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _write_canary_bin(bin_dir: Path, marker: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("apt-get", "dpkg-query", "dnf", "yum", "rpm", "curl", "wget", "git", "uv", "uname", "node", "npm", "qwenpaw", "sleep", "python3"):
        _write_exec(bin_dir / name, f'#!/bin/sh\necho "{name} $*" >> "{marker}"\nexit 99\n')


def _write_tools_dir(tools_dir: Path) -> None:
    tools_dir.mkdir(parents=True, exist_ok=True)
    for name in POSIX_TOOLS:
        resolved = shutil.which(name)
        if resolved:
            (tools_dir / name).symlink_to(resolved)


def _raw_home(root: Path, suffix: bytes) -> str:
    raw = os.path.join(os.fsencode(root), b"home" + suffix + b"line")
    os.mkdir(raw)
    return os.fsdecode(raw)


def _run_bash(script: Path, args: list[str], home: str, path_env: str, cwd: Path, extra_env: dict | None = None):
    assert BASH is not None
    env = {"PATH": path_env, "LC_ALL": "C", "HOME": home}
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [BASH, str(script), *args], cwd=cwd, env=env,
        capture_output=True, text=True, timeout=20, check=False,
    )


def _run_openclaw(home: str, cwd: Path):
    return subprocess.run(
        [sys.executable, "-I", "-B", str(OPENCLAW_SCRIPT), "--precheck-only", "--no-install-node", "--skip-gateway"],
        cwd=str(cwd), env={"PATH": os.defpath, "LC_ALL": "C", "HOME": home},
        capture_output=True, text=True, timeout=20, check=False,
    )


@unittest.skipUnless(os.name == "posix" and BASH and ENV_BIN, "POSIX bash and env are required")
class RawC1InstallerInputTests(unittest.TestCase):
    def test_raw_c1_home_rejected_before_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            tools_dir = root / "tools"
            _write_tools_dir(tools_dir)
            for raw in RAW_C1:
                home = _raw_home(root, raw)
                marker, bin_dir = root / f"marker-{raw.hex()}", root / f"bin-{raw.hex()}"
                _write_canary_bin(bin_dir, marker)
                path_env = f"{bin_dir}:{tools_dir}"
                for label, script, args, extra in (
                    ("claude-code", CLAUDE_SCRIPT, [], None),
                    ("hermes", HERMES_SCRIPT, [], {"HERMES_HOME": str(root / "hermes-home"), "HERMES_INSTALL_DIR": str(root / "hermes-agent")}),
                    ("qwenpaw", QWENPAW_SCRIPT, ["sk-fixture", "fixture-id", "fixture-secret"], None),
                ):
                    with self.subTest(installer=label, raw=raw.hex()):
                        marker.unlink(missing_ok=True)
                        res = _run_bash(script, args, home, path_env, root, extra)
                        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                        self.assertEqual(res.stdout, "", res.stdout)
                        self.assertIn(HOME_ERROR, res.stderr)
                        self.assertFalse(marker.exists(), f"side effect ran for {label}")
                with self.subTest(installer="openclaw", raw=raw.hex()):
                    res = _run_openclaw(home, root)
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertEqual(res.stdout, "", res.stdout)
                    self.assertIn(HOME_ERROR, res.stderr)

    def test_valid_utf8_home_still_passes_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            tools_dir = root / "tools"
            _write_tools_dir(tools_dir)
            for name in ("家-é", "café-测试"):
                home = root / name
                home.mkdir()
                marker, bin_dir = root / f"marker-{name}", root / f"bin-{name}"
                _write_canary_bin(bin_dir, marker)
                path_env = f"{bin_dir}:{tools_dir}"
                for label, script, args in (
                    ("claude-code", CLAUDE_SCRIPT, []),
                    ("hermes", HERMES_SCRIPT, []),
                    ("qwenpaw", QWENPAW_SCRIPT, ["sk-fixture", "fixture-id", "fixture-secret"]),
                ):
                    with self.subTest(installer=label, home=name):
                        marker.unlink(missing_ok=True)
                        res = _run_bash(script, args, str(home), path_env, root)
                        self.assertNotIn(HOME_ERROR, res.stderr)
                        self.assertTrue(marker.exists(), f"validation blocked {label}")
                with self.subTest(installer="openclaw", home=name):
                    res = _run_openclaw(str(home), root)
                    self.assertNotIn(HOME_ERROR, res.stderr)

    def test_claude_api_key_raw_c1_rejected_on_both_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home, bin_dir, tools_dir, python_bin, prefix = (
                root / "home", root / "bin", root / "tools", root / "python", root / "prefix",
            )
            for directory in (home, bin_dir, tools_dir, python_bin, prefix / "bin"):
                directory.mkdir(parents=True)
            (python_bin / "python3").symlink_to(sys.executable)
            _write_tools_dir(tools_dir)
            for name, body in (
                ("git", "exit 0"), ("tar", "exit 0"), ("gzip", "exit 0"), ("rpm", "exit 0"),
                ("curl", "exit 1"), ("node", "echo v22.0.0"),
                ("npm", 'case "$*" in "config get prefix") echo "$TEST_PREFIX" ;; esac'),
            ):
                _write_exec(bin_dir / name, "#!/bin/sh\n" + body + "\n")
            for raw in RAW_C1:
                key = os.fsdecode(b"secret-c1" + raw + b"tail")
                for with_python3 in (True, False):
                    with self.subTest(raw=raw.hex(), python3=with_python3):
                        shutil.rmtree(home / ".claude", ignore_errors=True)
                        path_env = f"{bin_dir}:{tools_dir}"
                        if with_python3:
                            path_env = f"{python_bin}:{path_env}"
                        res = subprocess.run(
                            [str(tools_dir / "bash"), str(CLAUDE_SCRIPT), "--config", "--skip-tokenless"],
                            env={
                                "HOME": str(home), "PATH": path_env, "TEST_PREFIX": str(prefix),
                                "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "CLAUDE_API_KEY": key,
                            },
                            input="",
                            text=True,
                            capture_output=True,
                            timeout=15,
                            check=False,
                        )
                        output = res.stdout + res.stderr
                        self.assertEqual(res.returncode, 1, output)
                        self.assertIn("control characters", output)
                        self.assertNotIn("secret-c1", output)
                        self.assertNotIn("Configuration written", res.stdout)
                        self.assertFalse((home / ".claude").exists())
