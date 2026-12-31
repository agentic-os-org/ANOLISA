"""Reject installer HOME and data paths that resolve to the filesystem root."""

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
ROOT_HOMES = ("/", "//", "///", "/.", "/./", "/..", "/tmp/..")


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _canary_bin(bin_dir: Path, marker: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in (
        "apt-get", "dpkg-query", "dnf", "yum", "rpm", "curl", "wget",
        "git", "uv", "uname", "node", "npm", "sleep", "sudo",
    ):
        _write_exec(
            bin_dir / name,
            f'#!/bin/sh\necho "{name} $*" >> "{marker}"\nexit 99\n',
        )


@unittest.skipUnless(os.name == "posix" and BASH and ENV_BIN, "requires POSIX bash")
class InstallerHomeRootTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.marker = self.root / "side_effects.log"
        self.bin_dir = self.root / "bin"
        _canary_bin(self.bin_dir, self.marker)
        self.path_env = f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"
        self.home = self.root / "home"
        self.home.mkdir()

    def run_bash(
        self,
        script: Path,
        args: list[str],
        home: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = {"PATH": self.path_env, "LC_ALL": "C", "HOME": home}
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(BASH), str(script), *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def run_openclaw(self, home: str, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-B", str(OPENCLAW_SCRIPT), *args],
            cwd=str(self.root),
            env={"PATH": os.defpath, "LC_ALL": "C", "HOME": home},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def test_bash_installers_reject_root_home_before_side_effects(self) -> None:
        for label, script, args in (
            ("claude-code", CLAUDE_SCRIPT, []),
            ("hermes", HERMES_SCRIPT, []),
            ("qwenpaw", QWENPAW_SCRIPT, ["sk-fixture", "fixture-id", "fixture-secret"]),
        ):
            for home in ROOT_HOMES:
                with self.subTest(installer=label, home=home):
                    self.marker.unlink(missing_ok=True)
                    result = self.run_bash(script, args, home)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(result.stdout, "", result.stdout)
                    self.assertIn("HOME must not resolve to /", result.stderr)
                    self.assertFalse(self.marker.exists(), f"side effect ran for {label}")

    def test_openclaw_rejects_root_home_before_precheck(self) -> None:
        args = ["--precheck-only", "--no-install-node", "--skip-gateway"]
        for home in ROOT_HOMES:
            with self.subTest(home=home):
                result = self.run_openclaw(home, args)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "", result.stdout)
                self.assertIn("HOME must not resolve to /", result.stderr)
        self.assertEqual([entry.name for entry in self.home.iterdir()], [])

    def test_help_still_works_with_root_home(self) -> None:
        for label, script in (
            ("claude-code", CLAUDE_SCRIPT),
            ("hermes", HERMES_SCRIPT),
            ("qwenpaw", QWENPAW_SCRIPT),
        ):
            with self.subTest(installer=label):
                result = self.run_bash(script, ["--help"], "/")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("HOME must not resolve", result.stderr)
        result = self.run_openclaw("/", ["--help"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("usage:", result.stdout.lower())

    def test_valid_home_passes_installer_preflight(self) -> None:
        claude_bin = self.root / "claude-bin"
        claude_bin.mkdir()
        _write_exec(
            claude_bin / "rpm",
            f'#!/bin/sh\nprintf "%s\\n" "$HOME" >> "{self.marker}"\nexit 0\n',
        )
        result = subprocess.run(
            [str(BASH), str(CLAUDE_SCRIPT)],
            cwd=self.root,
            env={"PATH": str(claude_bin), "LC_ALL": "C", "HOME": str(self.home)},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertNotIn("HOME must not resolve", result.stderr)
        self.assertTrue(self.marker.exists(), result.stdout + result.stderr)

        hermes_bin = self.root / "hermes-bin"
        hermes_bin.mkdir()
        _write_exec(
            hermes_bin / "uname",
            f'#!/bin/sh\nprintf "%s\\n" "$HOME" >> "{self.marker}"\necho Linux\n',
        )
        _write_exec(hermes_bin / "curl", "#!/bin/sh\nexit 99\n")
        self.marker.unlink(missing_ok=True)
        result = subprocess.run(
            [str(BASH), str(HERMES_SCRIPT)],
            cwd=self.root,
            env={"PATH": str(hermes_bin), "LC_ALL": "C", "HOME": str(self.home)},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertNotIn("HOME must not resolve", result.stderr)
        self.assertTrue(self.marker.exists(), result.stdout + result.stderr)

        self.marker.unlink(missing_ok=True)
        result = self.run_bash(
            QWENPAW_SCRIPT,
            ["sk-fixture", "fixture-id", "fixture-secret"],
            str(self.home),
        )
        self.assertNotIn("HOME must not resolve", result.stderr)
        self.assertTrue(self.marker.exists(), result.stdout + result.stderr)

        result = self.run_openclaw(
            str(self.home),
            ["--precheck-only", "--no-install-node", "--skip-gateway"],
        )
        self.assertNotIn("HOME must not resolve", result.stderr)

    def test_hermes_rejects_root_data_and_install_paths(self) -> None:
        cases = (
            ("--hermes-home", "/", "HERMES_HOME"),
            ("--hermes-home", "//", "HERMES_HOME"),
            ("--hermes-home", "/tmp/..", "HERMES_HOME"),
            ("--hermes-home", "/nonexistent/..", "HERMES_HOME"),
            ("--dir", "/", "INSTALL_DIR"),
            ("--dir", "//", "INSTALL_DIR"),
            ("--dir", "/tmp/..", "INSTALL_DIR"),
            ("--dir", "/nonexistent/..", "INSTALL_DIR"),
        )
        for flag, value, name in cases:
            with self.subTest(flag=flag, value=value):
                self.marker.unlink(missing_ok=True)
                result = self.run_bash(
                    HERMES_SCRIPT, [flag, value], str(self.home)
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "", result.stdout)
                self.assertIn(f"{name} must not resolve to /", result.stderr)
                self.assertFalse(self.marker.exists())
        for name in ("HERMES_HOME", "HERMES_INSTALL_DIR"):
            with self.subTest(env=name):
                self.marker.unlink(missing_ok=True)
                result = self.run_bash(
                    HERMES_SCRIPT, [], str(self.home), extra_env={name: "/"}
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("must not resolve to /", result.stderr)
                self.assertFalse(self.marker.exists())
        self.marker.unlink(missing_ok=True)
        result = self.run_bash(
            HERMES_SCRIPT,
            ["--hermes-home", str(self.root / "h"), "--dir", str(self.root / "d")],
            str(self.home),
        )
        self.assertNotIn("must not resolve to /", result.stderr)
        self.assertTrue(self.marker.exists(), result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
