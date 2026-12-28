#!/usr/bin/env python3
"""Regression tests for kernel-dev path overrides and literal output.

build-kernel.sh accepted control characters in OUTPUT_DIR, WORK_DIR,
LOG_FILE and BOOT_CONFIG_DIR, and its status helpers printed every
message through echo -e, interpreting backslash escapes in paths and
tool output. These tests drive the real script and assert early
rejection plus literal output.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD_KERNEL_SH = ROOT / "devops/kernel-dev/scripts/build-kernel.sh"
BASH = shutil.which("bash") or "/bin/bash"

COLORS = (
    "GREEN='\\033[0;32m'\n"
    "RED='\\033[0;31m'\n"
    "YELLOW='\\033[1;33m'\n"
    "BLUE='\\033[0;34m'\n"
    "CYAN='\\033[0;36m'\n"
    "NC='\\033[0m'\n"
)


def _extract_line_function(source: str, name: str) -> str:
    for line in source.splitlines():
        if line.startswith(f"{name}() {{"):
            return line
    raise AssertionError(f"missing function {name}")


@unittest.skipUnless(os.name == "posix" and Path(BASH).is_file(), "POSIX bash required")
class BuildKernelLiteralOutputTests(unittest.TestCase):
    def _run_helpers(self, body: str) -> str:
        source = BUILD_KERNEL_SH.read_text(encoding="utf-8")
        helpers = "\n".join(
            _extract_line_function(source, name)
            for name in ("info", "success", "warn", "error", "step")
        )
        driver = "set -euo pipefail\n" + COLORS + helpers + "\n" + body
        result = subprocess.run(
            [BASH, "-c", driver],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_backslash_escapes_in_messages_are_printed_literally(self) -> None:
        output = self._run_helpers(
            "info 'out \\033[31mred'\n"
            "success 'ok \\cTAIL'\n"
            "warn 'warn \\nline'\n"
            "error 'err \\tcol'\n"
            "step 'step \\033[31mred'\n"
        )
        self.assertNotIn("\x1b[31m", output)
        self.assertIn("\x1b[0;34m[INFO]\x1b[0m out \\033[31mred\n", output)
        self.assertIn("\x1b[0;32m[✓]\x1b[0m ok \\cTAIL\n", output)
        self.assertIn("\x1b[1;33m[⚠]\x1b[0m warn \\nline\n", output)
        self.assertIn("\x1b[0;31m[✗]\x1b[0m err \\tcol\n", output)
        self.assertIn("\n\x1b[0;36m=== step \\033[31mred ===\x1b[0m\n", output)


@unittest.skipUnless(os.name == "posix" and Path(BASH).is_file(), "POSIX bash required")
class BuildKernelPathOverrideTests(unittest.TestCase):
    def _run_status(self, overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        for name in ("OUTPUT_DIR", "WORK_DIR", "LOG_FILE", "BOOT_CONFIG_DIR"):
            env.pop(name, None)
        env.update(overrides)
        return subprocess.run(
            [BASH, str(BUILD_KERNEL_SH), "status"],
            env=env,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )

    def test_control_char_path_overrides_are_rejected(self) -> None:
        for name in ("OUTPUT_DIR", "WORK_DIR", "LOG_FILE", "BOOT_CONFIG_DIR"):
            for value in (
                "bad\rINJECTED",
                "bad\x1b[31mINJECTED",
                "bad\tINJECTED",
                "bad\u0085INJECTED",
            ):
                with self.subTest(name=name, value=value):
                    proc = self._run_status({name: value})
                    output = proc.stdout + proc.stderr
                    self.assertNotEqual(proc.returncode, 0, output)
                    self.assertIn(
                        f"Path override {name} must not contain control characters",
                        output,
                    )
                    self.assertNotIn("INJECTED", output)

    def test_plain_path_overrides_still_run_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = self._run_status(
                {
                    "OUTPUT_DIR": str(root / "rpmbuild"),
                    "WORK_DIR": str(root / "upstream-kernel"),
                    "LOG_FILE": str(root / "build.log"),
                    "BOOT_CONFIG_DIR": str(root / "boot"),
                }
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Build Status", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
