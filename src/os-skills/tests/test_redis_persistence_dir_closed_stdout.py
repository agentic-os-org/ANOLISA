#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""A failed stdout write must report an error and exit 1 instead of a traceback."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops/redis-admin/scripts/redis_persistence_dir.py"
)
CLI_STUB = """#!/bin/sh
printf 'dir\\n/srv/redis data\\n'
"""


@unittest.skipIf(os.name == "nt", "pipe semantics differ on Windows")
class RedisPersistenceStdoutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name)
        cli = self.bin / "redis-cli"
        cli.write_text(CLI_STUB, encoding="utf-8")
        cli.chmod(0o755)
        self.env = dict(
            os.environ,
            PATH=str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            PYTHONDONTWRITEBYTECODE="1",
        )

    def run_closed_stdout(self, *args, close_fd=False):
        command = [sys.executable, "-B", str(SCRIPT), *args]
        if close_fd:
            return subprocess.run(
                command,
                stderr=subprocess.PIPE,
                env=self.env,
                preexec_fn=lambda: os.close(1),
                timeout=30,
            )
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            return subprocess.run(
                command,
                stdout=write_fd,
                stderr=subprocess.PIPE,
                env=self.env,
                timeout=30,
            )
        finally:
            os.close(write_fd)

    def assert_reported(self, result):
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, stderr)
        self.assertIn("error: cannot write persistence directory", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn("Exception ignored", stderr)

    def test_broken_stdout_pipe_exits_one(self):
        self.assert_reported(self.run_closed_stdout())

    def test_broken_stdout_pipe_for_remote_host_exits_one(self):
        result = self.run_closed_stdout("--for-df", "-h", "cache.example")
        self.assert_reported(result)
        self.assertNotIn(b"remote host", result.stderr)

    def test_closed_stdout_fd_exits_one(self):
        self.assert_reported(self.run_closed_stdout("--for-df", close_fd=True))

    def test_closed_fd_with_live_stdout_exits_one(self):
        driver = (
            "import importlib.util, os, sys\n"
            "spec = importlib.util.spec_from_file_location('redis_persistence_dir', sys.argv[1])\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "os.close(1)\n"
            "sys.exit(module.main(['--for-df']))\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", driver, str(SCRIPT)],
            stderr=subprocess.PIPE,
            env=self.env,
            timeout=30,
        )
        self.assert_reported(result)


if __name__ == "__main__":
    unittest.main()
