#!/usr/bin/env python3
"""Regression tests for OpenClaw adapter detect/install/uninstall scripts."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = (
    Path(__file__).resolve().parents[1]
    / "adapters"
    / "agent-memory"
    / "openclaw"
    / "scripts"
)
DETECT_SH = SCRIPTS_DIR / "detect.sh"
INSTALL_SH = SCRIPTS_DIR / "install.sh"
UNINSTALL_SH = SCRIPTS_DIR / "uninstall.sh"


@unittest.skipUnless(os.name == "posix" and Path("/bin/bash").is_file(), "bash required")
class OpenClawAdapterScriptsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="memory-openclaw-scripts-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.adapter_dir = self.root / "adapter"
        (self.adapter_dir / "openclaw" / "dist").mkdir(parents=True)
        (self.adapter_dir / "openclaw" / "dist" / "index.js").write_text(
            "export default {};\n", encoding="utf-8"
        )
        self.custom_cli = self.root / "custom-openclaw"
        self.custom_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.custom_cli.chmod(0o755)

    def _base_env(self) -> dict[str, str]:
        return {"PATH": "/usr/bin:/bin"}

    def test_detect_respects_openclaw_bin_override(self) -> None:
        missing_state = self.root / "no-such-state"
        empty_path = self.root / "empty-bin"
        empty_path.mkdir()
        env = {
            "PATH": str(empty_path),
            "HOME": str(self.root / "empty-home"),
            "OPENCLAW_STATE_DIR": str(missing_state),
            "OPENCLAW_BIN": str(self.custom_cli),
        }
        proc = subprocess.run(
            ["/bin/bash", str(DETECT_SH)],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"detected openclaw binary ({self.custom_cli})", proc.stdout)

    def test_detect_handles_unset_home_without_unbound_variable(self) -> None:
        env = {
            **self._base_env(),
            "OPENCLAW_BIN": str(self.custom_cli),
        }
        proc = subprocess.run(
            ["/bin/bash", str(DETECT_SH)],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("unbound variable", proc.stderr)

        env_absent = {
            **self._base_env(),
            "OPENCLAW_BIN": str(self.root / "missing-openclaw"),
        }
        proc_absent = subprocess.run(
            ["/bin/bash", str(DETECT_SH)],
            env=env_absent,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc_absent.returncode, 1, proc_absent.stdout + proc_absent.stderr)
        self.assertNotIn("unbound variable", proc_absent.stderr)
        self.assertIn("not detected", proc_absent.stderr)

    def test_install_and_uninstall_accept_openclaw_state_dir_with_unset_home(self) -> None:
        state_dir = self.root / "state"
        state_dir.mkdir()
        env = {
            **self._base_env(),
            "ANOLISA_ADAPTER_DIR": str(self.adapter_dir),
            "ANOLISA_DRY_RUN": "1",
            "OPENCLAW_STATE_DIR": str(state_dir),
            "OPENCLAW_BIN": str(self.root / "missing-openclaw"),
        }
        for script in (INSTALL_SH, UNINSTALL_SH):
            with self.subTest(script=script.name):
                proc = subprocess.run(
                    ["/bin/bash", str(script)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertNotIn("unbound variable", proc.stderr)
                self.assertIn("DRY-RUN:", proc.stdout)

    def test_install_validates_consent_before_unset_home_guard(self) -> None:
        env = {
            **self._base_env(),
            "ANOLISA_ADAPTER_DIR": str(self.adapter_dir),
            "AGENT_MEMORY_ACCEPT_CAPABILITIES": "maybe",
        }
        proc = subprocess.run(
            ["/bin/bash", str(INSTALL_SH)],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("AGENT_MEMORY_ACCEPT_CAPABILITIES", proc.stderr)

    def test_install_reports_tee_capture_failure_when_consent_withheld(self) -> None:
        state_dir = self.root / "state"
        state_dir.mkdir()
        stub_bin = self.root / "stub-bin"
        stub_bin.mkdir()
        for tool in ("env", "grep", "mktemp", "rm", "tr", "dirname"):
            real = shutil.which(tool)
            if real:
                (stub_bin / tool).symlink_to(real)

        # Stub tee to fail without writing to the log file.
        failing_tee = stub_bin / "tee"
        failing_tee.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        failing_tee.chmod(0o755)

        argv_log = self.root / "openclaw-argv.log"
        openclaw = stub_bin / "openclaw"
        openclaw.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$TEST_ARGV_LOG"\n'
            'if [ "$1" = plugins ] && [ "$2" = install ] && [ "$3" = --help ]; then\n'
            '  echo "  --accept-capabilities  Accept capabilities"\n'
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = plugins ] && [ "$2" = install ]; then\n'
            '  if [ "${TEST_INSTALL_RC:-0}" != "0" ]; then\n'
            '    echo "Plugin requires capability consent" >&2\n'
            '    exit "$TEST_INSTALL_RC"\n'
            "  fi\n"
            "  exit 0\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        openclaw.chmod(0o755)

        base_env = {
            "PATH": str(stub_bin),
            "HOME": str(self.root),
            "OPENCLAW_STATE_DIR": str(state_dir),
            "OPENCLAW_BIN": str(openclaw),
            "ANOLISA_ADAPTER_DIR": str(self.adapter_dir),
            "AGENT_MEMORY_ACCEPT_CAPABILITIES": "0",
            "TEST_ARGV_LOG": str(argv_log),
        }

        # Case A: openclaw install exits 0, tee exits 1 -> must still complete
        # allowConversationAccess post-install config, then report capture failure.
        proc_ok = subprocess.run(
            ["/bin/bash", str(INSTALL_SH)],
            env={**base_env, "TEST_INSTALL_RC": "0"},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
        self.assertIn("capture", proc_ok.stderr.lower())
        recorded_calls = argv_log.read_text(encoding="utf-8")
        self.assertIn(
            "config set plugins.entries.memory-anolisa.hooks.allowConversationAccess true",
            recorded_calls,
        )

        # Case B: openclaw install fails with consent rejection, tee exits 1 ->
        # must report log-capture failure rather than claiming it wasn't consent rejection.
        proc_fail = subprocess.run(
            ["/bin/bash", str(INSTALL_SH)],
            env={**base_env, "TEST_INSTALL_RC": "1"},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(proc_fail.returncode, 0, proc_fail.stdout + proc_fail.stderr)
        self.assertNotIn("does not look like a consent rejection", proc_fail.stderr)
        self.assertIn("capture", proc_fail.stderr.lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
