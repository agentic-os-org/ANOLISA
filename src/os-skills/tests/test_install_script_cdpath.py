#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for invoking OpenClaw and QwenPaw scripts with CDPATH set."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SKILLS_AI = Path(__file__).resolve().parents[1] / "ai"
OPENCLAW_DIR = SKILLS_AI / "install-openclaw"
QWENPAW_DIR = SKILLS_AI / "install-qwenpaw"


def _write_stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\nset -eu\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)


class InstallScriptCdpathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_openclaw_relative_invocation_ignores_cdpath(self) -> None:
        for cdpath in (".", f".{os.pathsep}/"):
            with self.subTest(cdpath=cdpath):
                env = dict(os.environ)
                env["CDPATH"] = cdpath
                result = subprocess.run(
                    [
                        self.bash,
                        "scripts/install-openclaw.sh",
                        "--precheck-only",
                        "--skip-install-openclaw",
                        "--skip-gateway",
                    ],
                    cwd=OPENCLAW_DIR,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Dependency precheck passed.", result.stdout)

    def test_qwenpaw_relative_invocation_ignores_cdpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "fixture home"
            local_bin = home / ".qwenpaw/bin"
            local_bin.mkdir(parents=True)
            stubs = root / "stub-bin"
            stubs.mkdir()
            log = root / "events"
            log.touch()

            _write_stub(stubs / "pgrep", "exit 1")
            _write_stub(stubs / "sleep", "exit 0")
            _write_stub(
                stubs / "curl",
                'if [ "${!#}" = "http://localhost:8088/" ]; then echo 200; else exit 1; fi',
            )
            _write_stub(stubs / "nohup", '"$@"; echo launch-finished >> "$EVENT_LOG"')
            _write_stub(
                stubs / "uv",
                'if [ "$*" = "--version" ]; then echo uv-fixture; exit 0; fi; exit 1',
            )
            _write_stub(
                local_bin / "qwenpaw",
                'echo "local:$1" >> "$EVENT_LOG"\n'
                '[ "$1" != --version ] || echo qwenpaw-fixture',
            )

            env = {
                "HOME": str(home),
                "PATH": f"{stubs}:/usr/bin:/bin",
                "EVENT_LOG": str(log),
                "CDPATH": ".",
            }
            result = subprocess.run(
                [
                    self.bash,
                    "scripts/setup.sh",
                    "sk-fixture",
                    "fixture-id",
                    "fixture-value",
                ],
                cwd=QWENPAW_DIR,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((home / ".qwenpaw/config.json").is_file())
            events: list[str] = []
            for _ in range(100):
                events = log.read_text(encoding="utf-8").splitlines()
                if "launch-finished" in events:
                    break
                time.sleep(0.01)
            self.assertIn("launch-finished", events)


class InstallScriptWrapperMissingValueCdpathTests(unittest.TestCase):
    """Missing wrapper values stay clean errors when the script runs by relative path."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_relative_invocation_reports_missing_values_cleanly(self) -> None:
        for flag in ("--apikey", "--provider"):
            with self.subTest(flag=flag):
                env = dict(os.environ)
                env["CDPATH"] = "."
                result = subprocess.run(
                    [self.bash, "scripts/install-openclaw.sh", flag],
                    cwd=str(OPENCLAW_DIR),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr.strip(), f"missing value for {flag}")
                self.assertNotIn("install-openclaw.sh: line", result.stderr)

    def test_relative_invocation_with_values_is_not_rejected_as_missing(self) -> None:
        env = dict(os.environ)
        env["CDPATH"] = "."
        result = subprocess.run(
            [self.bash, "scripts/install-openclaw.sh", "--provider", "aliyun", "--help"],
            cwd=str(OPENCLAW_DIR),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertNotIn("missing value for --provider", result.stderr)


if __name__ == "__main__":
    unittest.main()
