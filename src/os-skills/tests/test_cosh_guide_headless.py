#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Run the cosh-guide file input example with two offline client stubs."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

FEATURES = Path(__file__).resolve().parents[1] / "others/cosh-guide/reference/features.md"


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires POSIX and Bash")
class HeadlessFileInputTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.request = self.root / "request"
        self.script = FEATURES.read_text(encoding="utf-8").split("# File input\n", 1)[1].split("```", 1)[0]
        for name in ("co", "cosh"):
            cli = self.root / name
            cli.write_text('#!/bin/sh\necho "${0##*/} $*" > request\ncat >> request\nexit 23\n', encoding="utf-8")
            cli.chmod(0o755)

    def run_example(self, client):
        self.request.unlink(missing_ok=True)
        script = self.script if client == "co" else self.script.replace("# client=(", "client=(")
        return subprocess.run(
            ["bash", "-c", script], cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
            env={"PATH": f"{self.root}:/usr/bin:/bin", "HOME": str(self.root)},
        )

    def test_bad_input_never_starts_a_client(self) -> None:
        for content in (None, "", "  \n", "partial"):
            if content is not None:
                (self.root / "README.md").write_text(content, encoding="utf-8")
            if content == "partial":
                cat = self.root / "cat"
                cat.write_text("#!/bin/sh\necho partial\nexit 1\n", encoding="utf-8")
                cat.chmod(0o755)
            for client in ("co", "cosh"):
                with self.subTest(client=client, content=content):
                    self.assertNotEqual(self.run_example(client).returncode, 0)
                    self.assertFalse(self.request.exists())

    def test_both_clients_receive_text_and_propagate_failure(self) -> None:
        text = "text $5\nsecond line"
        (self.root / "README.md").write_text(text, encoding="utf-8")
        for command in ("co --output-format json", "cosh --headless --output json -"):
            with self.subTest(command=command):
                result = self.run_example(command.split()[0])
                self.assertEqual(result.returncode, 23, result.stderr)
                args, prompt = self.request.read_text(encoding="utf-8").split("\n", 1)
                self.assertEqual(args, command)
                self.assertIn("Summarize", prompt)
                self.assertIn(text, prompt)
