# SPDX-License-Identifier: Apache-2.0
"""AI installers reject control characters in HOME before side effects."""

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
BAD_HOMES = ("home\nline", "home\x7fline", "home\u0085line")


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _write_canary_bin(bin_dir: Path, marker: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in (
        "apt-get", "dpkg-query", "dnf", "yum", "rpm", "curl", "wget",
        "git", "uv", "uname", "node", "npm", "qwenpaw", "sleep", "python3",
    ):
        _write_exec(
            bin_dir / name,
            f'#!/bin/sh\necho "{name} $*" >> "{marker}"\nexit 99\n',
        )


@unittest.skipUnless(os.name == "posix" and BASH and ENV_BIN, "POSIX bash and env are required")
class TestAiInstallersHomeControlChars(unittest.TestCase):
    def _run_bash(
        self,
        script: Path,
        args: list[str],
        *,
        home: str,
        path_env: str,
        cwd: Path,
    ) -> subprocess.CompletedProcess[str]:
        assert BASH is not None
        return subprocess.run(
            [BASH, str(script), *args],
            cwd=cwd,
            env={"PATH": path_env, "LC_ALL": "C", "HOME": home},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def test_bash_installers_reject_control_character_home_before_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            marker, bin_dir = root / "side_effects.log", root / "bin"
            _write_canary_bin(bin_dir, marker)
            path_env = f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"
            for bad_name in BAD_HOMES:
                home = root / bad_name
                home.mkdir()
                for label, script, args in (
                    ("claude-code", CLAUDE_SCRIPT, []),
                    ("hermes", HERMES_SCRIPT, []),
                    ("qwenpaw", QWENPAW_SCRIPT, ["sk-fixture", "fixture-id", "fixture-secret"]),
                ):
                    with self.subTest(installer=label, home=repr(bad_name)):
                        marker.unlink(missing_ok=True)
                        res = self._run_bash(
                            script, args, home=str(home), path_env=path_env, cwd=root
                        )
                        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                        self.assertEqual(res.stdout, "", res.stdout)
                        self.assertIn("HOME must not contain control characters", res.stderr)
                        self.assertFalse(marker.exists(), f"side effect ran for {label}")

    def test_openclaw_rejects_control_character_home_before_precheck(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            for bad_name in BAD_HOMES:
                home = root / bad_name
                home.mkdir()
                with self.subTest(home=repr(bad_name)):
                    res = subprocess.run(
                        [
                            sys.executable, "-I", "-B", str(OPENCLAW_SCRIPT),
                            "--precheck-only", "--no-install-node", "--skip-gateway",
                        ],
                        cwd=str(root),
                        env={"PATH": os.defpath, "LC_ALL": "C", "HOME": str(home)},
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertEqual(res.stdout, "", res.stdout)
                    self.assertIn("HOME must not contain control characters", res.stderr)

    def test_help_still_works_with_control_character_home(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "home\nline"
            home.mkdir()
            path_env = os.environ.get("PATH", "/usr/bin:/bin")
            for label, script in (
                ("claude-code", CLAUDE_SCRIPT),
                ("hermes", HERMES_SCRIPT),
                ("qwenpaw", QWENPAW_SCRIPT),
            ):
                expected = "用法:" if label == "qwenpaw" else "Usage:"
                for flag in ("-h", "--help"):
                    with self.subTest(installer=label, flag=flag):
                        res = self._run_bash(
                            script, [flag], home=str(home), path_env=path_env, cwd=root
                        )
                        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                        self.assertIn(expected, res.stdout + res.stderr)
            res = subprocess.run(
                [sys.executable, "-I", "-B", str(OPENCLAW_SCRIPT), "--help"],
                cwd=str(root),
                env={"PATH": os.defpath, "LC_ALL": "C", "HOME": str(home)},
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("usage:", res.stdout.lower())


if __name__ == "__main__":
    unittest.main()
