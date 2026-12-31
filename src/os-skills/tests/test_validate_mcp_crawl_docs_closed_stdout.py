#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Closed stdout must not crash at shutdown or skip the real work."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VALIDATE_MCP = ROOT / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"
CRAWL_DOCS = ROOT / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"

CASES = (
    (VALIDATE_MCP, (), "MCP validation result"),
    (CRAWL_DOCS, ("--help",), "guide crawl progress"),
)


@unittest.skipIf(os.name == "nt", "pipe semantics differ on Windows")
class ValidateMcpCrawlDocsClosedStdoutTests(unittest.TestCase):
    def assert_reported(self, result, expected):
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, stderr)
        self.assertIn("error: cannot write " + expected, stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn("Exception ignored", stderr)

    def run_closed_pipe(self, script, args):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            return subprocess.run(
                [sys.executable, "-B", str(script), *args],
                stdin=subprocess.DEVNULL,
                stdout=write_fd,
                stderr=subprocess.PIPE,
                timeout=30,
            )
        finally:
            os.close(write_fd)

    def test_closed_stdout_pipe_exits_one(self):
        for script, args, expected in CASES:
            with self.subTest(script=script.name):
                self.assert_reported(self.run_closed_pipe(script, args), expected)

    def run_preclosed(self, script, args):
        return subprocess.run(
            [sys.executable, "-B", str(script), *args],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            preexec_fn=lambda: os.close(1),
            timeout=30,
        )

    def test_preclosed_stdout_fd_keeps_base_semantics(self):
        # Like check_docs.py, a stdout that is missing from startup does not
        # turn the run into a write failure: usage still exits 1 and --help
        # still exits 0, with no cannot-write diagnostic either way.
        result = self.run_preclosed(VALIDATE_MCP, ())
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, stderr)
        self.assertNotIn("error: cannot write", stderr)

        result = self.run_preclosed(CRAWL_DOCS, ("--help",))
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 0, stderr)
        self.assertIn("usage:", stderr)
        self.assertNotIn("error: cannot write", stderr)

    def test_preclosed_stdout_merge_still_writes_target(self):
        payload = json.dumps(
            {"mcpServers": {"new": {"url": "https://mcp.example.com/v1"}}}
        )
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "settings.json"
            result = self.run_preclosed(
                VALIDATE_MCP, (payload, "--merge", str(target))
            )
            stderr = result.stderr.decode("utf-8", "replace")
            self.assertEqual(result.returncode, 0, stderr)
            self.assertIn("Written to:", stderr)
            written = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(
                written["mcpServers"]["new"]["url"],
                "https://mcp.example.com/v1",
            )

    def test_stdout_fd_closed_after_startup_exits_one(self):
        driver = (
            "import os, runpy, sys\n"
            "script, args = sys.argv[1], sys.argv[2:]\n"
            "sys.argv = [script, *args]\n"
            "os.close(1)\n"
            "try:\n"
            "    runpy.run_path(script, run_name='__main__')\n"
            "except SystemExit as error:\n"
            "    sys.exit(error.code if isinstance(error.code, int) else 1)\n"
        )
        for script, args, expected in CASES:
            with self.subTest(script=script.name):
                # Give the child a pipe on fd 1 so the close does not depend
                # on how the test runner's own stdout is backed.
                result = subprocess.run(
                    [sys.executable, "-B", "-c", driver, str(script), *args],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=30,
                )
                self.assert_reported(result, expected)


if __name__ == "__main__":
    unittest.main()
