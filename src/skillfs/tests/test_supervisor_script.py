#!/usr/bin/env python3
"""Regression tests for the SkillFS sidecar supervisor script."""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


SUPERVISOR = Path(__file__).resolve().parents[1] / "container" / "supervisor.sh"


@unittest.skipUnless(os.name == "posix", "SkillFS supervisor is Linux-only")
class SupervisorScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.probe = self.root / "probe"
        self.probe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.probe.chmod(0o755)
        self.preflight_marker = self.root / "preflight-ran"
        self.preflight = self.root / "preflight"
        self.preflight.write_text(
            "#!/bin/sh\n"
            'if [ "${1:-}" = "--cleanup-only" ]; then exit 0; fi\n'
            f'touch "{self.preflight_marker}"\n'
            "sleep 0.5\n"
            "exit 1\n",
            encoding="utf-8",
        )
        self.preflight.chmod(0o755)

    def _env(self, **overrides):
        env = {
            **os.environ,
            "SKILLFS_SUPERVISOR_PROBE_BIN": str(self.probe),
            "SKILLFS_SUPERVISOR_PREFLIGHT_BIN": str(self.preflight),
            "SKILLFS_SUPERVISOR_MAX_FAILED_ATTEMPTS": "1",
            "SKILLFS_SUPERVISOR_BACKOFF_INITIAL_SECONDS": "0.01",
            "SKILLFS_SUPERVISOR_BACKOFF_MAX_SECONDS": "0.01",
            "SKILLFS_SUPERVISOR_PROBE_INTERVAL_SECONDS": "0.1",
            "SKILLFS_SUPERVISOR_STOP_TIMEOUT_SECONDS": "1",
        }
        env.update(overrides)
        return env

    def _run(self, *args, **env_overrides):
        return subprocess.run(
            ["bash", str(SUPERVISOR), *args],
            env=self._env(**env_overrides),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def test_rejects_directory_helper_before_preflight_or_mount(self) -> None:
        helper_dir = self.root / "helper-dir"
        helper_dir.mkdir()
        helper_dir.chmod(0o755)

        result = self._run(
            "sleep", "60", SKILLFS_SUPERVISOR_PROBE_BIN=str(helper_dir)
        )

        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertIn("FAIL:", result.stderr)
        self.assertFalse(self.preflight_marker.exists())

    def test_rejects_executable_fifo_helper(self) -> None:
        fifo = self.root / "helper-fifo"
        try:
            os.mkfifo(fifo)
            fifo.chmod(0o755)
        except (AttributeError, NotImplementedError, OSError) as error:
            self.skipTest(f"FIFO creation unavailable: {error}")

        result = self._run(
            "sleep", "60", SKILLFS_SUPERVISOR_PREFLIGHT_BIN=str(fifo)
        )

        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertIn("FAIL:", result.stderr)

    def test_sigterm_during_failing_preflight_shuts_down_gracefully(self) -> None:
        process = subprocess.Popen(
            ["bash", str(SUPERVISOR), "sleep", "60"],
            env=self._env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5
            while not self.preflight_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(
                self.preflight_marker.exists(),
                "supervisor did not start preflight",
            )
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertIn("shutdown complete after SIGTERM", stderr)
        self.assertNotIn("FAIL: exhausted", stderr)


if __name__ == "__main__":
    unittest.main()
