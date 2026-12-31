#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Closed stdout must report an error and exit 1 instead of a shutdown traceback."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "others" / "anolisa-guide" / "scripts"
CHECK_DOCS = SCRIPTS / "check_docs.py"
COSH_VALIDATE = ROOT / "others" / "cosh-guide" / "scripts" / "validate-docs.py"
JSON_GET = ROOT / "system-admin" / "backup-restore" / "scripts" / "json_get.py"
PAGE_COUNT = 13


def _write_reference_pages(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for index in range(PAGE_COUNT):
        (directory / f"page_{index:02d}.md").write_text(
            f"# Page {index}\n\n**爬取时间**: {stamp}\n", encoding="utf-8"
        )


@unittest.skipIf(os.name == "nt", "pipe semantics differ on Windows")
class SkillCliClosedStdoutTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.root = Path(tmpdir.name)

    def run_closed_stdout(self, script, args=(), payload=None, env=None, cwd=None):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        kwargs = {"stdin": subprocess.DEVNULL} if payload is None else {"input": payload}
        try:
            return subprocess.run(
                [sys.executable, "-B", str(script), *args],
                stdout=write_fd,
                stderr=subprocess.PIPE,
                env=env,
                cwd=cwd,
                timeout=30,
                **kwargs,
            )
        finally:
            os.close(write_fd)

    def assert_reported(self, result, expected):
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, stderr)
        self.assertIn("error: cannot write " + expected, stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn("Exception ignored", stderr)

    def test_check_docs_selection_write_failure_exits_one(self):
        skill = self.root / "skill"
        shutil.copytree(SCRIPTS, skill / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        _write_reference_pages(skill / "reference")
        home = self.root / "home"
        home.mkdir()
        env = dict(os.environ, HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
        result = self.run_closed_stdout(skill / "scripts" / "check_docs.py", env=env, cwd=home)
        self.assert_reported(result, "docs selection")

    def test_check_docs_help_write_failure_exits_one(self):
        result = self.run_closed_stdout(CHECK_DOCS, ("--help",))
        self.assert_reported(result, "docs selection")

    def test_check_docs_help_with_closed_fd_keeps_usage_and_exit_zero(self):
        def close_stdout():
            os.close(1)

        result = subprocess.run(
            [sys.executable, "-B", str(CHECK_DOCS), "--help"],
            stderr=subprocess.PIPE,
            preexec_fn=close_stdout,
            timeout=30,
        )
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 0, stderr)
        self.assertIn("usage: check_docs.py", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_cosh_validate_write_failure_exits_one(self):
        skill = self.root / "cosh"
        (skill / "scripts").mkdir(parents=True)
        shutil.copy2(COSH_VALIDATE, skill / "scripts" / "validate-docs.py")
        reference = skill / "reference"
        reference.mkdir()
        (reference / "commands.md").write_text("# Commands\n", encoding="utf-8")
        (reference / "configuration.md").write_text("# Configuration\n", encoding="utf-8")
        (reference / "features.md").write_text(
            "# Features\n\nLocale file: ~/.copilot-shell/locales/es.js\n", encoding="utf-8"
        )
        result = self.run_closed_stdout(skill / "scripts" / "validate-docs.py")
        self.assert_reported(result, "cosh-guide validation result")

    def test_json_get_help_write_failure_exits_one(self):
        result = self.run_closed_stdout(JSON_GET, ("-h",), payload=b"")
        self.assert_reported(result, "usage text")

    def test_json_get_value_write_failure_exits_one(self):
        result = self.run_closed_stdout(JSON_GET, ("a",), payload=b'{"a": 1}')
        self.assert_reported(result, "JSON value")


if __name__ == "__main__":
    unittest.main()
