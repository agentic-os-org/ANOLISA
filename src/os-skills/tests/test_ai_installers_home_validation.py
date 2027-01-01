# SPDX-License-Identifier: Apache-2.0
"""End-to-end tests for preflight HOME validation in AI bash installers."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLAUDE_SCRIPT = ROOT / "ai" / "install-claude-code" / "scripts" / "install-claude-code.sh"
HERMES_SCRIPT = ROOT / "ai" / "install-hermes" / "scripts" / "install.sh"
INSTALLERS = (("claude-code", CLAUDE_SCRIPT), ("hermes", HERMES_SCRIPT))
BASH = shutil.which("bash")
ENV_BIN = shutil.which("env")


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _write_canary_bin(bin_dir: Path, marker: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("apt-get", "dpkg-query", "dnf", "yum", "rpm", "curl", "wget", "git", "uv", "uname"):
        _write_exec(
            bin_dir / name,
            f'#!/bin/sh\necho "{name} $*" >> "{marker}"\nexit 99\n',
        )


@unittest.skipUnless(os.name == "posix" and BASH and ENV_BIN, "POSIX bash and env are required")
class TestAiInstallersHomeValidation(unittest.TestCase):
    def _run(
        self,
        script: Path,
        args: list[str],
        *,
        home: str | None,
        path_env: str,
        cwd: Path,
    ) -> subprocess.CompletedProcess[str]:
        assert BASH is not None and ENV_BIN is not None
        if home is None:
            env = {"PATH": path_env, "LC_ALL": "C", "HOME": str(cwd)}
            cmd = [ENV_BIN, "-u", "HOME", BASH, str(script), *args]
        else:
            env = {"PATH": path_env, "LC_ALL": "C", "HOME": home}
            cmd = [BASH, str(script), *args]
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def test_help_succeeds_even_with_unset_or_invalid_home(self) -> None:
        path_env = os.environ.get("PATH", "/usr/bin:/bin")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            regular_file = root / "not-a-dir"
            regular_file.write_text("file\n", encoding="utf-8")
            for label, script in INSTALLERS:
                for home in (None, "", "rel/dir", str(regular_file)):
                    for flag in ("-h", "--help"):
                        with self.subTest(installer=label, home=home, flag=flag):
                            res = self._run(script, [flag], home=home, path_env=path_env, cwd=root)
                            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                            self.assertIn("Usage:", res.stdout)

    def test_rejects_invalid_home_before_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            marker, bin_dir = root / "side_effects.log", root / "bin"
            _write_canary_bin(bin_dir, marker)
            path_env = f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"

            regular_file = root / "not-a-dir"
            regular_file.write_text("file\n", encoding="utf-8")
            dangling = root / "dangling-home"
            dangling.symlink_to(root / "missing-target")
            missing_dir = root / "does-not-exist"

            bad_cases = (
                ("unset", None, "HOME must be set"),
                ("empty", "", "HOME must be set"),
                ("relative", "rel/dir", "absolute path"),
                ("dot", ".", "absolute path"),
                ("regular-file", str(regular_file), "not a directory"),
                ("missing-dir", str(missing_dir), "not a directory"),
                ("dangling-symlink", str(dangling), "not a directory"),
            )
            before_entries = sorted(p.name for p in root.iterdir())

            for label, script in INSTALLERS:
                for case_name, home_val, expected in bad_cases:
                    with self.subTest(installer=label, case=case_name):
                        res = self._run(script, [], home=home_val, path_env=path_env, cwd=root)
                        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                        self.assertEqual(res.stdout, "", res.stdout)
                        self.assertIn(expected, res.stderr)
                        self.assertFalse(marker.exists(), f"side effect ran for {label}/{case_name}")
                        self.assertEqual(sorted(p.name for p in root.iterdir()), before_entries)

            res = self._run(
                HERMES_SCRIPT,
                ["--hermes-home", str(root / "h"), "--dir", str(root / "d")],
                home="",
                path_env=path_env,
                cwd=root,
            )
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertEqual(res.stdout, "", res.stdout)
            self.assertIn("HOME must be set", res.stderr)
            self.assertFalse(marker.exists())
            self.assertEqual(sorted(p.name for p in root.iterdir()), before_entries)

    def test_valid_home_directory_passes_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            real_home = root / "home"
            real_home.mkdir()
            spaced_home = root / "my home"
            spaced_home.mkdir()
            linked_home = root / "linked-home"
            linked_home.symlink_to(real_home)

            claude_bin = root / "claude-bin"
            claude_bin.mkdir()
            claude_marker = root / "claude-reached.log"
            _write_exec(
                claude_bin / "rpm",
                f'#!/bin/sh\nprintf "%s\\n" "$HOME" >> "{claude_marker}"\nexit 0\n',
            )

            hermes_bin = root / "hermes-bin"
            hermes_bin.mkdir()
            hermes_marker = root / "hermes-reached.log"
            _write_exec(
                hermes_bin / "uname",
                f'#!/bin/sh\nprintf "%s|%s\\n" "$HOME" "${{HERMES_HOME:-}}" >> "{hermes_marker}"\necho Linux\n',
            )
            _write_exec(hermes_bin / "curl", "#!/bin/sh\nexit 99\n")

            valid_cases = (
                ("dir", str(real_home), str(real_home / ".hermes")),
                ("trailing-slash", f"{real_home}/", str(real_home / ".hermes")),
                ("spaced-dir", str(spaced_home), str(spaced_home / ".hermes")),
                ("symlink-to-dir", str(linked_home), str(linked_home / ".hermes")),
            )

            for case_name, home_val, expected_hermes_home in valid_cases:
                with self.subTest(installer="claude-code", case=case_name):
                    claude_marker.unlink(missing_ok=True)
                    res = self._run(
                        CLAUDE_SCRIPT,
                        [],
                        home=home_val,
                        path_env=str(claude_bin),
                        cwd=root,
                    )
                    self.assertNotIn("Error: HOME", res.stderr)
                    self.assertIn("Claude Code Installer for Linux", res.stdout)
                    self.assertTrue(claude_marker.exists(), res.stdout + res.stderr)
                    self.assertEqual(
                        claude_marker.read_text(encoding="utf-8").splitlines()[0],
                        home_val,
                    )

                with self.subTest(installer="hermes", case=case_name):
                    hermes_marker.unlink(missing_ok=True)
                    res = self._run(
                        HERMES_SCRIPT,
                        [],
                        home=home_val,
                        path_env=str(hermes_bin),
                        cwd=root,
                    )
                    self.assertNotIn("Error: HOME", res.stderr)
                    self.assertIn("Hermes Agent Installer", res.stdout)
                    self.assertTrue(hermes_marker.exists(), res.stdout + res.stderr)
                    recorded_home, recorded_hermes_home = (
                        hermes_marker.read_text(encoding="utf-8").splitlines()[0].split("|", 1)
                    )
                    self.assertEqual(recorded_home, home_val)
                    self.assertEqual(recorded_hermes_home, expected_hermes_home)


if __name__ == "__main__":
    unittest.main(verbosity=2)
