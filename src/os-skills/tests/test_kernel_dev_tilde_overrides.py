# SPDX-License-Identifier: Apache-2.0
"""Regression tests for tilde expansion in kernel-dev path overrides."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "devops" / "kernel-dev"
SCRIPTS_DIR = SKILL_DIR / "scripts"
PACKAGES_SH = SCRIPTS_DIR / "packages.sh"
CHECK_ENV_SH = SCRIPTS_DIR / "check-env.sh"
BASH = shutil.which("bash")
KERNEL_VER = "9.9.9-fake"


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


@unittest.skipUnless(BASH, "requires Bash")
class TestKernelDevTildeOverrides(unittest.TestCase):
    def _source_packages(self, env_overrides: dict, expression: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            packages = root / "packages.sh"
            shutil.copy(PACKAGES_SH, packages)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(root / "home"),
                "LC_ALL": "C",
            }
            for key, value in env_overrides.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
            script = f'source "$1"\n{expression}\n'
            return subprocess.run(
                [BASH, "-c", script, "_", str(packages)],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(root),
                timeout=15,
                check=False,
            )

    def test_build_dir_tilde_slash_expands_to_home(self) -> None:
        proc = self._source_packages(
            {"HOME": "/home/tester", "KERNEL_BUILD_DIR": "~/kbuild"},
            'printf "%s\\n" "$KERNEL_BUILD_DIR"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "/home/tester/kbuild\n")

    def test_build_dir_tilde_alone_expands_to_home(self) -> None:
        proc = self._source_packages(
            {"HOME": "/home/tester", "KERNEL_BUILD_DIR": "~"},
            'printf "%s\\n" "$KERNEL_BUILD_DIR"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "/home/tester\n")

    def test_os_release_tilde_slash_expands_to_home(self) -> None:
        proc = self._source_packages(
            {"HOME": "/home/tester", "OS_RELEASE_FILE": "~/os-release"},
            'printf "%s\\n" "$OS_RELEASE_FILE"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "/home/tester/os-release\n")

    def test_os_release_tilde_alone_expands_to_home(self) -> None:
        proc = self._source_packages(
            {"HOME": "/home/tester", "OS_RELEASE_FILE": "~"},
            'printf "%s\\n" "$OS_RELEASE_FILE"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "/home/tester\n")

    def test_named_user_tilde_and_inner_tilde_stay_literal(self) -> None:
        proc = self._source_packages(
            {
                "HOME": "/home/tester",
                "KERNEL_BUILD_DIR": "~root/kbuild",
                "OS_RELEASE_FILE": "/opt/~/os-release",
            },
            'printf "%s\\n%s\\n" "$KERNEL_BUILD_DIR" "$OS_RELEASE_FILE"',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "~root/kbuild\n/opt/~/os-release\n")

    def test_missing_or_empty_home_keeps_literal_tilde(self) -> None:
        for home in (None, ""):
            with self.subTest(home=home):
                proc = self._source_packages(
                    {"HOME": home, "KERNEL_BUILD_DIR": "~/kbuild"},
                    'printf "%s\\n" "$KERNEL_BUILD_DIR"',
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, "~/kbuild\n")

    def test_unset_overrides_stay_unset(self) -> None:
        proc = self._source_packages(
            {"HOME": "/home/tester", "KERNEL_BUILD_DIR": None, "OS_RELEASE_FILE": None},
            'if [ -n "${KERNEL_BUILD_DIR+x}" ] || [ -n "${OS_RELEASE_FILE+x}" ]; then echo SET; else echo UNSET; fi',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "UNSET\n")

    def test_trailing_newline_survives_expansion_for_control_char_checks(self) -> None:
        proc = self._source_packages(
            {"HOME": "/home/tester", "KERNEL_BUILD_DIR": "~/kbuild\n"},
            'printf "%s" "$KERNEL_BUILD_DIR" | od -An -tx1',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("0a", proc.stdout.split())


@unittest.skipUnless(BASH, "requires Bash")
class TestKernelDevTildeOverridesInScripts(unittest.TestCase):
    def _run_check_env(self, home: Path, env_overrides: dict) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            _write_exe(
                fake_bin / "uname",
                f'#!/bin/sh\ncase "$1" in\n-m) echo x86_64 ;;\n-r) echo {KERNEL_VER} ;;\nesac\n',
            )
            _write_exe(fake_bin / "rpm", "#!/bin/sh\necho 1.0.0\nexit 0\n")
            _write_exe(fake_bin / "gcc", "#!/bin/sh\necho 'gcc (fake) 12.0'\n")
            shutil.copy(SCRIPTS_DIR / "packages.sh", root / "packages.sh")
            (root / "packages.sh").chmod(0o644)
            patched_script = root / "check-env.sh"
            text = CHECK_ENV_SH.read_text(encoding="utf-8").replace(
                'BUILD_DIR="/lib/modules/$KERNEL_VER/build"',
                f'BUILD_DIR="{root}/lib/modules/$KERNEL_VER/build"',
            )
            _write_exe(patched_script, text)
            for tool in ("bash", "dirname", "grep", "cut", "head", "readlink"):
                (fake_bin / tool).symlink_to(shutil.which(tool))
            env = {
                "PATH": str(fake_bin),
                "HOME": str(home),
                "LC_ALL": "C",
            }
            env.update(env_overrides)
            return subprocess.run(
                [BASH, str(patched_script)],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(root),
                timeout=15,
                check=False,
            )

    def test_check_env_expands_tilde_build_dir_and_os_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "home"
            kbuild = home / "kbuild"
            kbuild.mkdir(parents=True)
            (kbuild / "Makefile").write_text("all:\n", encoding="utf-8")
            (home / "os-release").write_text(
                'NAME="Alinux 4"\nID=alinux\nVERSION_ID=4\n', encoding="utf-8"
            )
            proc = self._run_check_env(
                home,
                {"KERNEL_BUILD_DIR": "~/kbuild", "OS_RELEASE_FILE": "~/os-release"},
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"{kbuild} -> ", proc.stdout)
        self.assertIn("Alinux 4", proc.stdout)
        self.assertNotIn("Not Alinux4 system", proc.stdout)
        self.assertNotIn("(not found)", proc.stdout)

    def test_check_env_rejects_tilde_build_dir_with_trailing_newline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "home"
            (home / "kbuild").mkdir(parents=True)
            (home / "kbuild" / "Makefile").write_text("all:\n", encoding="utf-8")
            proc = self._run_check_env(home, {"KERNEL_BUILD_DIR": "~/kbuild\n"})
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(
            "Kernel build directory path must not contain newlines or control characters",
            proc.stdout,
        )


if __name__ == "__main__":
    unittest.main()
