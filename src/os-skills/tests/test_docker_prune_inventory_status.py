#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Bounded Docker inventory listings must keep Docker's failure status.

`docker system df -v | head -80` and `docker image ls ... | head -50` end in
`head`, so a failing listing still exits 0 and an `sh -e` script continues
with an incomplete inventory. The planner and its docs bound the output with
`sed` under `bash -o pipefail` instead: Docker's status propagates and `sed`
drains long output so Docker never dies from SIGPIPE.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "devops" / "docker-admin"
SCRIPT = SKILL_DIR / "scripts" / "docker_prune_plan.py"
DOCS = (
    SKILL_DIR / "SKILL.md",
    SKILL_DIR / "references" / "cleanup-safety-checklist.md",
    SKILL_DIR / "references" / "diagnostics-quickref.md",
)
BOUNDED_LISTINGS = (
    ("docker system df -v", 80),
    ("docker image ls", 50),
)


def _load_planner():
    spec = importlib.util.spec_from_file_location("docker_prune_plan", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(shutil.which("bash") and shutil.which("sed"), "requires bash and sed")
class BoundedInventoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.planner = _load_planner()
        cls.shell = shutil.which("sh") or "/bin/sh"

    def _bounded_commands(self):
        commands = []
        for prefix, limit in BOUNDED_LISTINGS:
            matches = [line for line in self.planner.INVENTORY_COMMANDS if prefix in line]
            self.assertEqual(len(matches), 1, (prefix, self.planner.INVENTORY_COMMANDS))
            commands.append((prefix, limit, matches[0]))
        return commands

    def _run_line(self, line: str, body: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            docker = Path(tmp) / "docker"
            docker.write_text("#!/bin/sh\n" + body, encoding="utf-8")
            docker.chmod(0o700)
            env = {"PATH": tmp + os.pathsep + os.defpath}
            return subprocess.run(
                [self.shell, "-ec", line + "\necho continued"],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_failed_listing_fails_the_pipeline(self) -> None:
        for prefix, _limit, line in self._bounded_commands():
            with self.subTest(command=prefix):
                result = self._run_line(
                    line, 'echo "listing failed" >&2\nexit 7\n'
                )
                self.assertEqual(result.returncode, 7, (line, result.stdout, result.stderr))
                self.assertNotIn("continued", result.stdout)
                self.assertIn("listing failed", result.stderr)

    def test_large_listing_is_bounded_without_sigpipe(self) -> None:
        for prefix, limit, line in self._bounded_commands():
            with self.subTest(command=prefix):
                body = "i=0\nwhile [ $i -lt 500 ]; do echo \"line$i\"; i=$((i + 1)); done\n"
                result = self._run_line(line, body)
                self.assertEqual(result.returncode, 0, (line, result.stderr))
                lines = result.stdout.splitlines()
                self.assertEqual(lines[-1], "continued")
                self.assertEqual(lines[:-1], ["line%d" % i for i in range(limit)])

    def test_empty_listing_succeeds(self) -> None:
        for prefix, _limit, line in self._bounded_commands():
            with self.subTest(command=prefix):
                result = self._run_line(line, "exit 0\n")
                self.assertEqual(result.returncode, 0, (line, result.stderr))
                self.assertEqual(result.stdout.splitlines(), ["continued"])

    def test_inventory_commands_bound_output_with_pipefail(self) -> None:
        for prefix, _limit, line in self._bounded_commands():
            with self.subTest(command=prefix):
                self.assertNotIn("| head", line)
                self.assertIn("pipefail", line)
                self.assertIn("sed -n 1,%dp" % _limit, line)

    def test_docs_use_the_bounded_pipefail_commands(self) -> None:
        skill = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        for _prefix, _limit, line in self._bounded_commands():
            with self.subTest(command=line):
                self.assertIn(line, skill)
        for path in DOCS:
            text = path.read_text(encoding="utf-8")
            with self.subTest(doc=path.name):
                self.assertNotIn("docker system df -v | head -80", text)
                self.assertNotIn("docker system df -v \\| head -80", text)
                self.assertNotIn("| head -50", text)
                self.assertIn("pipefail", text)
        checklist = (SKILL_DIR / "references" / "cleanup-safety-checklist.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("sed -n 1,80p", checklist)
        quickref = (SKILL_DIR / "references" / "diagnostics-quickref.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("sed -n 1,80p", quickref)


if __name__ == "__main__":
    unittest.main()
