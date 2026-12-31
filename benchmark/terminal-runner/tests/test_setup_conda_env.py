"""Regression tests for conda environment detection in scripts/setup.sh."""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path
import tempfile

SETUP = Path(__file__).resolve().parents[1] / "scripts" / "setup.sh"
BASH = shutil.which("bash") or "/bin/bash"


@unittest.skipUnless(os.name == "posix" and Path(BASH).exists(), "POSIX bash required")
class SetupCondaEnvDetectionTests(unittest.TestCase):
    def _extract_conda_block(self) -> str:
        text = SETUP.read_text(encoding="utf-8").replace("\r\n", "\n")
        start_marker = "        if ! conda env list"
        if start_marker not in text:
            start_marker = '        CONDA_ENVS="$(conda env list)"'
        start = text.index(start_marker)
        end = text.index('        echo "==> Activating conda env', start)
        return text[start:end]

    def _run_block(self, env_name: str, conda_output: str, conda_rc: int = 0) -> tuple[subprocess.CompletedProcess[str], str]:
        block = self._extract_conda_block()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            calls = root / "conda_calls.log"
            env_file = root / "envs.txt"
            env_file.write_text(conda_output, encoding="utf-8")
            script = (
                "set -euo pipefail\n"
                f'CONDA_ENV_NAME="{env_name}"\n'
                "conda() {\n"
                '    if [ "$1" = "env" ] && [ "$2" = "list" ]; then\n'
                f'        cat "{env_file}"\n'
                f"        return {conda_rc}\n"
                "    fi\n"
                f'    printf "%s\\n" "$*" >> "{calls}"\n'
                "}\n"
                + block
            )
            result = subprocess.run(
                [BASH, "-c", script],
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            log = calls.read_text(encoding="utf-8") if calls.exists() else ""
            return result, log

    def test_existing_env_with_large_listing_skips_conda_create(self) -> None:
        lines = [
            "# conda environments:",
            "terminal-runner-py312  /opt/conda/envs/terminal-runner-py312",
        ]
        lines.extend(
            f"other-env-{idx:04d}       /opt/conda/envs/other-env-{idx:04d}"
            for idx in range(3000)
        )
        result, log = self._run_block("terminal-runner-py312", "\n".join(lines) + "\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(log, "", f"must not recreate existing env, got: {log!r}")

    def test_env_name_regex_metacharacters_match_literally(self) -> None:
        listing = (
            "# conda environments:\n"
            "myXenv  /opt/conda/envs/myXenv\n"
        )
        result, log = self._run_block("my.env", listing)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("create -y -n my.env python=3.12", log)

    def test_conda_env_list_failure_aborts_instead_of_creating(self) -> None:
        result, log = self._run_block("terminal-runner-py312", "", conda_rc=7)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(log, "", f"must not call conda create on list failure: {log!r}")



    def test_numeric_env_names_compare_as_strings(self) -> None:
        listing = (
            "# conda environments:\n"
            "1  /opt/conda/envs/1\n"
            "3.1  /opt/conda/envs/3.1\n"
        )
        for requested, expect_create in (
            ("01", True),
            ("3.10", True),
            ("1.0", True),
            ("00", True),
            ("1", False),
            ("3.1", False),
        ):
            with self.subTest(requested=requested):
                result, log = self._run_block(requested, listing)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                if expect_create:
                    self.assertIn(f"create -y -n {requested} python=3.12", log)
                else:
                    self.assertEqual(log, "", f"must reuse exact numeric env, got: {log!r}")


if __name__ == "__main__":
    unittest.main()
