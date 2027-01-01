# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests for terminal-runner setup.sh argument and ref handling."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parent / "setup.sh"


def _run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = dict(os.environ)
    if env:
        merged.update(env)
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        input="",
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
        env=merged,
    )


class TerminalRunnerSetupScriptTests(unittest.TestCase):
    """Verify setup.sh exits before side effects on help and invalid input."""

    def test_help_prints_usage_without_creating_environment(self) -> None:
        for args in (["-h"], ["--help"], ["-h", "--help"]):
            with self.subTest(args=args):
                result = _run(args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Usage: ./scripts/setup.sh", result.stdout)
                self.assertIn("HARBOR_REF", result.stdout)
                self.assertIn("v0.15.0", result.stdout)
                self.assertFalse((SCRIPT.parent.parent / ".venv").exists())

    def test_unknown_arguments_fail_before_any_side_effects(self) -> None:
        for args in (["--bogus"], ["--", "extra"], ["--", "--help"]):
            with self.subTest(args=args):
                result = _run(args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("unexpected argument", result.stderr)
                self.assertIn("Usage: ./scripts/setup.sh", result.stderr)
                self.assertFalse((SCRIPT.parent.parent / ".venv").exists())

    def test_mixed_help_and_unknown_arguments_fail(self) -> None:
        for args in (["--help", "--bogus"], ["--bogus", "--help"], ["-h", "extra"]):
            with self.subTest(args=args):
                result = _run(args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("unexpected argument", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertFalse((SCRIPT.parent.parent / ".venv").exists())

    def test_invalid_refs_fail_before_any_side_effects(self) -> None:
        cases = (
            ("HARBOR_REF", "-oops"),
            ("HARBOR_REF", "v0.15.0 extra"),
            ("DATASET_REF", "-main"),
            ("DATASET_REF", "main\n"),
        )
        for name, value in cases:
            with self.subTest(name=name, value=value):
                result = _run([], {name: value})
                self.assertEqual(result.returncode, 2)
                self.assertIn(name, result.stderr)
                self.assertFalse((SCRIPT.parent.parent / ".venv").exists())

    def test_invalid_urls_and_conda_env_fail_before_any_side_effects(self) -> None:
        cases = (
            ("HARBOR_URL", "--upload-pack=touch /tmp/harbor-pwned"),
            ("HARBOR_URL", "-oops"),
            ("HARBOR_URL", "https://example.com/harbor.git extra"),
            ("DATASET_URL", "--upload-pack=touch /tmp/dataset-pwned"),
            ("DATASET_URL", "https://example.com/dataset.git\n"),
            ("CONDA_ENV_NAME", "-y"),
            ("CONDA_ENV_NAME", "terminal runner"),
        )
        for name, value in cases:
            with self.subTest(name=name, value=value):
                result = _run([], {name: value})
                self.assertEqual(result.returncode, 2)
                self.assertIn(name, result.stderr)
                self.assertFalse((SCRIPT.parent.parent / ".venv").exists())

    def test_shell_syntax_is_valid(self) -> None:
        result = subprocess.run(
            ["bash", "-n", str(SCRIPT)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
