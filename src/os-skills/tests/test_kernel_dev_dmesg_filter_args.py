#!/usr/bin/env python3
"""Regression tests for dmesg_filter.sh argument validation and filter errors."""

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
    / "examples"
    / "dmesg_filter.sh"
)
BASH = shutil.which("bash")


def _write_exec(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


@unittest.skipUnless(BASH, "requires bash")
class DmesgFilterArgumentTests(unittest.TestCase):
    def _run(
        self,
        root: Path,
        dmesg_body: str,
        *args: str,
        custom_stubs: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        bindir = root / "bin"
        bindir.mkdir(exist_ok=True)
        marker = root / "dmesg.called"
        _write_exec(bindir / "dmesg", dmesg_body)
        for name, body in (custom_stubs or {}).items():
            _write_exec(bindir / name, body)
        env = {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "HOME": str(root),
            "LC_ALL": "C",
            "MARKER": str(marker),
        }
        proc = subprocess.run(
            [BASH, str(SCRIPT), *args],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return proc, marker

    def test_invalid_module_names_exit_before_running_dmesg(self) -> None:
        for module in ("", "foo.bar", "foo[", "hello_module|evil", "hello module", "-bad"):
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                proc, marker = self._run(
                    Path(tmp),
                    f'#!/bin/sh\ntouch "$MARKER"\necho "fooXbar: unrelated dot match"\n',
                    module,
                    "10",
                    "No recent logs found",
                )
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("Invalid module name", proc.stderr)
                self.assertIn("Usage: dmesg_filter.sh", proc.stderr)
                self.assertFalse(marker.exists(), "dmesg must not run for invalid module")

    def test_invalid_limits_exit_before_running_dmesg(self) -> None:
        for limit in ("", "0", "00", "01", "-1", "abc", "1.5", " 5", "2147483648", "99999999999"):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as tmp:
                proc, marker = self._run(
                    Path(tmp),
                    '#!/bin/sh\ntouch "$MARKER"\necho "hello_module: real log"\n',
                    "hello_module",
                    limit,
                    "No recent logs found",
                )
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("Invalid line limit", proc.stderr)
                self.assertIn("Usage: dmesg_filter.sh", proc.stderr)
                self.assertFalse(marker.exists(), "dmesg must not run for invalid limit")

    def test_valid_module_and_limit_still_filter_logs(self) -> None:
        body = (
            "#!/bin/sh\n"
            "printf '[ 1.0] hello_module: entry-1\\n'\n"
            "printf '[ 2.0] hello_module: entry-2\\n'\n"
            "printf '[ 3.0] other: noise\\n'\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            proc, _ = self._run(
                Path(tmp), body, "hello_module", "10", "No recent logs found",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("entry-1", proc.stdout)
            self.assertIn("entry-2", proc.stdout)
            self.assertNotIn("noise", proc.stdout)
            self.assertNotIn("No recent logs found", proc.stdout)

    def test_dashed_module_matches_raw_and_normalized_tokens(self) -> None:
        body = (
            "#!/bin/sh\n"
            "printf '[ 1.0] my-mod: raw dashed diagnostic\\n'\n"
            "printf '[ 2.0] my_mod: normalized underscore diagnostic\\n'\n"
            "printf '[ 3.0] MY-MOD: uppercase raw diagnostic\\n'\n"
            "printf '[ 4.0] MY_MOD: uppercase normalized diagnostic\\n'\n"
            "printf '[ 5.0] my_mod2: numeric neighbor noise\\n'\n"
            "printf '[ 6.0] prefix_my_mod: prefix neighbor noise\\n'\n"
            "printf '[ 7.0] my-mod-v2: hyphen neighbor noise\\n'\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            proc, _ = self._run(
                Path(tmp), body, "my-mod", "10", "No recent logs found",
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for expected in ("raw dashed diagnostic", "normalized underscore diagnostic",
                         "uppercase raw diagnostic", "uppercase normalized diagnostic"):
            self.assertIn(expected, proc.stdout)
        for excluded in ("numeric neighbor noise", "prefix neighbor noise",
                         "hyphen neighbor noise", "No recent logs found"):
            self.assertNotIn(excluded, proc.stdout)

    def test_filter_pipeline_failure_is_reported_and_not_masked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, _ = self._run(
                Path(tmp),
                '#!/bin/sh\necho "hello_module: real log"\n',
                "hello_module",
                "10",
                "No recent logs found",
                custom_stubs={"awk": "exit 7\n"},
            )
        self.assertEqual(proc.returncode, 7, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("Failed to filter kernel logs (pipeline exited 7)", proc.stderr)
        self.assertNotIn("No recent logs found", proc.stdout)


if __name__ == "__main__":
    unittest.main()
