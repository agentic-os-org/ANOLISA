#!/usr/bin/env python3
"""Regression tests for dmesg failure handling in kernel-dev example Makefiles."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

EXAMPLES_DIR = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "examples"
)
SCRIPT = EXAMPLES_DIR / "dmesg_filter.sh"
MODULES = ("hello_module", "param_module", "proc_module", "char_device")
BASH = shutil.which("bash")
MAKE = shutil.which("make")


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


class KernelDevExampleDmesgFailureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        if not BASH:
            raise unittest.SkipTest("bash not available")

    def _run_script(self, root: Path, dmesg_body: str, *args: str) -> subprocess.CompletedProcess[str]:
        bindir = root / "bin"
        bindir.mkdir(exist_ok=True)
        _write_exec(bindir / "dmesg", dmesg_body)
        env = {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "HOME": str(root),
            "LC_ALL": "C",
        }
        return subprocess.run(
            [BASH, str(SCRIPT), *args],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_dmesg_failure_reports_error_and_exit_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run_script(
                Path(tmp),
                "#!/bin/sh\necho 'dmesg: read kernel buffer failed' >&2\nexit 2\n",
                "hello_module",
                "10",
                "No recent logs found",
            )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("Failed to read kernel logs (dmesg exited 2)", proc.stderr)
        self.assertIn("dmesg: read kernel buffer failed", proc.stderr)

    def test_dmesg_success_filters_and_caps_matching_lines(self) -> None:
        body = (
            "#!/bin/sh\n"
            "printf '[ 1.0] hello_module: entry-1\\n'\n"
            "printf '[ 2.0] hello_module2: noise\\n'\n"
            "printf '[ 3.0] hello_module: entry-2\\n'\n"
            "printf '[ 4.0] hello_module: entry-3\\n'\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run_script(Path(tmp), body, "hello_module", "2", "No recent logs found")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("entry-2", proc.stdout)
        self.assertIn("entry-3", proc.stdout)
        self.assertNotIn("entry-1", proc.stdout)
        self.assertNotIn("noise", proc.stdout)
        self.assertNotIn("No recent logs found", proc.stdout)

    def test_dmesg_empty_success_prints_empty_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run_script(
                Path(tmp),
                "#!/bin/sh\nexit 0\n",
                "hello_module",
                "10",
                "No recent logs found",
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "No recent logs found")

    def test_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run_script(Path(tmp), "#!/bin/sh\nexit 0\n", "hello_module")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("Usage: dmesg_filter.sh", proc.stderr)

    @unittest.skipIf(MAKE is None, "make not available")
    def test_make_status_rejects_invalid_module_name_before_dmesg(self) -> None:
        for module in ("foo.bar", "foo["):
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bindir = root / "bin"
                bindir.mkdir()
                marker = root / "dmesg.called"
                _write_exec(bindir / "lsmod", "#!/bin/sh\necho 'hello_module 16384 0'\n")
                _write_exec(
                    bindir / "dmesg",
                    '#!/bin/sh\ntouch "$MARKER"\necho "fooXbar: unrelated dot match"\n',
                )
                env = {
                    **os.environ,
                    "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
                    "LC_ALL": "C",
                    "MARKER": str(marker),
                }
                proc = subprocess.run(
                    [
                        MAKE,
                        "-C",
                        str(EXAMPLES_DIR / "hello_module"),
                        f"KERNEL_DIR={root / 'kbuild'}",
                        "status",
                        f"MODULE_NAME={module}",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                output = proc.stdout + proc.stderr
                self.assertNotEqual(proc.returncode, 0, output)
                self.assertIn("Invalid module name", proc.stderr)
                self.assertFalse(marker.exists(), "dmesg must not run for invalid module")

    @unittest.skipIf(MAKE is None, "make not available")
    def test_make_status_and_log_fail_when_dmesg_fails(self) -> None:
        for module in MODULES:
            for target, empty_message in (
                ("status", "No recent logs found"),
                ("log", "No logs found"),
            ):
                with self.subTest(module=module, target=target), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    bindir = root / "bin"
                    bindir.mkdir()
                    _write_exec(bindir / "lsmod", f"#!/bin/sh\necho '{module} 16384 0'\n")
                    _write_exec(
                        bindir / "dmesg",
                        "#!/bin/sh\necho 'dmesg: read kernel buffer failed' >&2\nexit 2\n",
                    )
                    env = {
                        **os.environ,
                        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
                        "LC_ALL": "C",
                    }
                    proc = subprocess.run(
                        [
                            MAKE,
                            "-C",
                            str(EXAMPLES_DIR / module),
                            f"KERNEL_DIR={root / 'kbuild'}",
                            target,
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    output = proc.stdout + proc.stderr
                    self.assertNotEqual(proc.returncode, 0, output)
                    self.assertIn("Failed to read kernel logs (dmesg exited 2)", proc.stderr)
                    self.assertNotIn(empty_message, proc.stdout)


if __name__ == "__main__":
    unittest.main()
