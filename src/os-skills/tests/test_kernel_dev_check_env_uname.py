"""Regression tests for uname probe handling in kernel-dev check-env.sh."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "check-env.sh"
)
PACKAGES = SCRIPT.with_name("packages.sh")
KERNEL_VER = "9.9.9-fake"


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


class CheckEnvUnameProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file() or not PACKAGES.is_file():
            raise unittest.SkipTest("kernel-dev check-env scripts are missing")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run_check_env(
        self,
        *,
        machine_out: str = "x86_64\n",
        machine_rc: int = 0,
        release_out: str = f"{KERNEL_VER}\n",
        release_rc: int = 0,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            build_dir = root / "build"
            build_dir.mkdir()
            (build_dir / "Makefile").write_text("all:\n", encoding="utf-8")
            os_release = root / "os-release"
            os_release.write_text("ID=alinux\nVERSION_ID=4.0\n", encoding="utf-8")

            def stub(name: str, body: str) -> None:
                _write_exe(bin_dir / name, "#!/bin/sh\n" + body)

            stub(
                "uname",
                'case "$1" in\n'
                f'-m) printf "%s" "{machine_out}"; exit {machine_rc} ;;\n'
                f'-r) printf "%s" "{release_out}"; exit {release_rc} ;;\n'
                "esac\nexit 1\n",
            )
            stub("rpm", 'printf "1.0.0\\n"\nexit 0\n')
            stub("dpkg-query", 'printf "amd64 ok installed\\n"\nexit 0\n')
            stub("dpkg", 'printf "amd64\\n"\nexit 0\n')
            stub("apt-get", "exit 0\n")
            stub("gcc", 'printf "gcc (fake) 12.0\\n"\nexit 0\n')

            env = os.environ.copy()
            env.update(
                {
                    "LC_ALL": "C",
                    "PATH": str(bin_dir) + os.pathsep + env.get("PATH", ""),
                    "OS_RELEASE_FILE": str(os_release),
                    "KERNEL_BUILD_DIR": str(build_dir),
                }
            )
            return subprocess.run(
                [self.bash, str(SCRIPT)],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )

    def test_valid_environment_still_succeeds(self) -> None:
        proc = self._run_check_env()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("All dependencies are installed!", proc.stdout)

    def test_failed_machine_probe_reports_error(self) -> None:
        proc = self._run_check_env(machine_out="", machine_rc=1)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "failed to detect host architecture (uname -m failed)",
            proc.stderr,
        )
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_multiline_machine_output_is_rejected(self) -> None:
        proc = self._run_check_env(machine_out="x86_64\nINJECTED")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("invalid host architecture from uname -m", proc.stderr)
        self.assertNotIn("INJECTED", proc.stdout)
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_control_character_in_machine_output_is_rejected(self) -> None:
        proc = self._run_check_env(machine_out="x86_64\tINJECTED")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("invalid host architecture from uname -m", proc.stderr)
        self.assertNotIn("INJECTED", proc.stdout)
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_c1_control_in_machine_output_is_rejected(self) -> None:
        proc = self._run_check_env(machine_out="x86_64\u0085INJECTED")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("invalid host architecture from uname -m", proc.stderr)
        self.assertNotIn("INJECTED", proc.stdout)
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_empty_machine_output_is_rejected(self) -> None:
        proc = self._run_check_env(machine_out="")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("invalid host architecture from uname -m", proc.stderr)
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_crlf_probe_outputs_are_accepted(self) -> None:
        proc = self._run_check_env(
            machine_out="x86_64\r\n",
            release_out=f"{KERNEL_VER}\r\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Architecture: x86_64", proc.stdout)
        self.assertIn(f"Kernel:       {KERNEL_VER}", proc.stdout)
        self.assertIn("All dependencies are installed!", proc.stdout)

    def test_extra_trailing_newlines_are_rejected(self) -> None:
        with self.subTest(probe="architecture"):
            proc = self._run_check_env(machine_out="x86_64\n\n")
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("invalid host architecture from uname -m", proc.stderr)
            self.assertNotIn("All dependencies are installed!", proc.stdout)
        with self.subTest(probe="release"):
            proc = self._run_check_env(release_out=f"{KERNEL_VER}\n\n")
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("invalid running kernel version from uname -r", proc.stderr)
            self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_empty_release_output_is_rejected(self) -> None:
        proc = self._run_check_env(release_out="")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("invalid running kernel version from uname -r", proc.stderr)
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_failed_release_probe_with_plausible_output_is_rejected(self) -> None:
        proc = self._run_check_env(release_out=KERNEL_VER, release_rc=1)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "failed to detect running kernel version (uname -r failed)",
            proc.stderr,
        )
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_failed_release_probe_without_output_reports_probe_failure(self) -> None:
        proc = self._run_check_env(release_out="", release_rc=1)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "failed to detect running kernel version (uname -r failed)",
            proc.stderr,
        )
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_invalid_release_output_is_rejected(self) -> None:
        proc = self._run_check_env(release_out="bad release")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("invalid running kernel version from uname -r", proc.stderr)
        self.assertNotIn("All dependencies are installed!", proc.stdout)

    def test_multiline_release_output_is_rejected(self) -> None:
        proc = self._run_check_env(release_out=f"{KERNEL_VER}\nINJECTED")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("invalid running kernel version from uname -r", proc.stderr)
        self.assertNotIn("All dependencies are installed!", proc.stdout)


if __name__ == "__main__":
    unittest.main()
