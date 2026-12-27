#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for control characters in installer path arguments."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
OPENCLAW = ROOT / "ai/install-openclaw/scripts/install_openclaw.py"
VALIDATE_MCP = ROOT / "ai/setup-mcp/scripts/validate_mcp.py"
HERMES = ROOT / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")
VALID_PAYLOAD = json.dumps({"mcpServers": {"added": {"command": "uvx", "args": []}}})


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OpenClawPathControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load("install_openclaw_path_control", OPENCLAW)

    def test_config_path_rejects_control_characters(self) -> None:
        for bad in ("a\nb", "a\tb", "a\x7fb", "a\u0085b", "a\u0080b", os.fsdecode(b"a\x85b")):
            with self.subTest(bad=bad):
                with self.assertRaises(SystemExit) as raised:
                    self.installer.resolved_config_path(types.SimpleNamespace(config=bad))
                self.assertIn("control characters", str(raised.exception))

    def test_cli_rejects_control_characters_in_path_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = (
                ("--config", "a\nb"),
                ("--gateway-log", "a\x7fb"),
                ("--skills-extra-dir", "a\u0085b"),
                ("--gateway-log", os.fsdecode(b"a\x85b")),
            )
            for flag, bad in cases:
                with self.subTest(flag=flag):
                    result = subprocess.run(
                        [sys.executable, "-I", "-B", str(OPENCLAW), "--precheck-only", flag, bad],
                        cwd=str(root),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        timeout=15,
                        check=False,
                    )
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("control characters", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(list(root.iterdir()), [])


class ValidateMcpPathControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load("validate_mcp_path_control", VALIDATE_MCP)

    def _assert_exit(self, fn, args) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                fn(*args)
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("control characters", stderr.getvalue())

    def test_merge_and_check_reject_control_characters(self) -> None:
        for bad in ("a\nb", "a\tb", "a\x7fb", "a\u0085b", "a\u0080b", os.fsdecode(b"a\x85b")):
            with self.subTest(bad=bad):
                self._assert_exit(self.module.merge, (VALID_PAYLOAD, bad))
                self._assert_exit(self.module.check, (bad,))

    def test_cli_rejects_control_characters_without_creating_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for args in (
                ("--check", "a\nb"),
                (VALID_PAYLOAD, "--merge", "a\u0085b"),
                ("--check", os.fsdecode(b"a\x85b")),
            ):
                with self.subTest(args=args):
                    result = subprocess.run(
                        [sys.executable, "-I", "-B", str(VALIDATE_MCP), *args],
                        cwd=str(root),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        timeout=15,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("control characters", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            self.assertEqual(list(root.iterdir()), [])


@unittest.skipUnless(os.name == "posix" and BASH, "POSIX bash required")
class HermesPathControlTests(unittest.TestCase):
    def _run(
        self,
        args: list[str],
        *,
        extra_env: dict[str, str] | None = None,
        home_name: str = "home",
        include_python3: bool = True,
        inherit_path: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / home_name
            home.mkdir()
            stubs = root / "stubs"
            stubs.mkdir()
            names = [
                "apt-get", "brew", "curl", "dnf", "dpkg-query", "git", "npm",
                "node", "pkg", "rpm", "sudo", "uname", "uv", "wget", "yum",
            ]
            if include_python3:
                names.append("python3")
            for name in names:
                stub = stubs / name
                stub.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
                stub.chmod(0o755)
            path = str(stubs)
            if inherit_path:
                path = f"{path}:{os.environ.get('PATH', '/usr/bin:/bin')}"
            env = {
                "HOME": str(home),
                "PATH": path,
                "LC_ALL": "C",
            }
            if extra_env:
                env.update(extra_env)
            return subprocess.run(
                [BASH, str(HERMES), *args],
                cwd=str(home),
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )

    def test_path_options_reject_control_characters(self) -> None:
        cases = (
            ("--dir", "a\nb"),
            ("--hermes-home", "a\x7fb"),
            ("--branch", "a\u0085b"),
            ("--dir", os.fsdecode(b"a\x85b")),
        )
        for flag, bad in cases:
            with self.subTest(flag=flag):
                result = self._run([flag, bad])
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("control characters", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_environment_paths_reject_control_characters(self) -> None:
        for name, bad in (
            ("HERMES_HOME", "a\nb"),
            ("HERMES_INSTALL_DIR", "a\u0080b"),
            ("HERMES_HOME", os.fsdecode(b"a\x85b")),
        ):
            with self.subTest(name=name):
                result = self._run([], extra_env={name: bad})
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("control characters", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_derived_paths_from_home_reject_control_characters(self) -> None:
        for home_name in (os.fsdecode(b"home\x85"), "home\u0085"):
            with self.subTest(home_name=home_name):
                result = self._run([], home_name=home_name)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("control characters", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_non_ascii_paths_pass_without_iconv_or_python3(self) -> None:
        for flag, value in (("--dir", "目录"), ("--hermes-home", "café")):
            with self.subTest(flag=flag, value=value):
                result = self._run(
                    [flag, value],
                    include_python3=False,
                    inherit_path=False,
                )
                self.assertIn("Hermes Agent Installer", result.stdout)
                self.assertNotIn("control characters", result.stderr)
        result = self._run(
            ["--dir", os.fsdecode(b"a\x85b")],
            include_python3=False,
            inherit_path=False,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("control characters", result.stderr)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
