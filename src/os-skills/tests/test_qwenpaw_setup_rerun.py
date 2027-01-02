#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""QwenPaw setup reuses the executable in its documented local bin directory."""

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SETUP_SCRIPT = (
    Path(__file__).resolve().parents[1] / "ai/install-qwenpaw/scripts/setup.sh"
)


def write_stub(path, body):
    path.write_text("#!/bin/bash\nset -eu\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)


class QwenPawSetupRerunTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name)
        self.home = root / "fixture home"
        self.local_bin = self.home / ".qwenpaw/bin"
        self.local_bin.mkdir(parents=True)
        self.stubs = root / "stub-bin"
        self.stubs.mkdir()
        self.log = root / "events"
        self.log.touch()
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "EVENT_LOG": str(self.log),
            "FIXTURE_BIN": str(self.stubs),
        }
        write_stub(self.stubs / "pgrep", "exit 1")
        write_stub(self.stubs / "sleep", "exit 0")
        write_stub(
            self.stubs / "curl",
            'if [ "${!#}" = "http://localhost:8088/" ]; then echo 200; else\n'
            '  echo unexpected-download >> "$EVENT_LOG"; exit 1\n'
            'fi',
        )
        # The background launch executes only the fixture, never a daemon.
        write_stub(self.stubs / "nohup", '"$@"; echo launch-finished >> "$EVENT_LOG"')
        write_stub(
            self.stubs / "uv",
            'if [ "$*" = "--version" ]; then echo uv-fixture; exit 0; fi\n'
            'echo package-install >> "$EVENT_LOG"\n'
            '[ "${ALLOW_INSTALL:-}" = 1 ] || exit 1\n'
            'cp "$FIXTURE_BIN/qwenpaw-fixture" "$HOME/.qwenpaw/bin/qwenpaw"\n'
            'chmod 755 "$HOME/.qwenpaw/bin/qwenpaw"',
        )
        self.make_qwenpaw(self.stubs / "qwenpaw-fixture", "local")

    def make_qwenpaw(self, path, label):
        write_stub(
            path,
            f'echo "{label}:$1" >> "$EVENT_LOG"\n'
            '[ "$1" != --version ] || echo qwenpaw-fixture',
        )

    def invoke_setup(self):
        return subprocess.run(
            ["/bin/bash", str(SETUP_SCRIPT), "sk-fixture", "fixture-id", "fixture-value"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def run_setup(self):
        result = self.invoke_setup()
        events = self.log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + str(events))
        self.assertTrue((self.home / ".qwenpaw/config.json").is_file())
        for _ in range(100):
            events = self.log.read_text(encoding="utf-8").splitlines()
            if "launch-finished" in events:
                return events
            time.sleep(0.01)
        self.fail(f"fixture did not complete: {events}")

    def assert_other_profile_rejected(self, source):
        self.make_qwenpaw(self.local_bin / "qwenpaw", "local")
        write_stub(self.stubs / "uv", 'echo uv >> "$EVENT_LOG"; echo uv-fixture')
        config = self.home / ".qwenpaw/config.json"
        config.write_bytes(b'{"previous": true}')

        result = self.invoke_setup()

        self.assertEqual(result.returncode, 1)
        self.assertIn(source, result.stderr)
        self.assertEqual(self.log.read_bytes(), b"")
        self.assertEqual(config.read_bytes(), b'{"previous": true}')
        self.assertFalse((self.home / ".qwenpaw.secret").exists())

    def test_custom_workspace_stops_before_install(self):
        other = self.home / "team data"
        self.env["QWENPAW_WORKING_DIR"] = str(other)
        self.assert_other_profile_rejected("QWENPAW_WORKING_DIR")
        self.assertFalse(other.exists())

    def test_custom_provider_directory_stops_before_install(self):
        other = self.home / "team providers"
        self.env["QWENPAW_SECRET_DIR"] = str(other)
        self.assert_other_profile_rejected("QWENPAW_SECRET_DIR")
        self.assertFalse(other.exists())

    def test_empty_provider_directory_selects_the_current_directory(self):
        self.env["QWENPAW_SECRET_DIR"] = ""
        self.assert_other_profile_rejected("QWENPAW_SECRET_DIR")

    def test_legacy_workspace_precedes_the_default(self):
        (self.home / ".copaw").mkdir()
        self.assert_other_profile_rejected(".copaw")

    def test_explicit_default_workspace_precedes_legacy(self):
        (self.home / ".copaw").mkdir()
        self.env["QWENPAW_WORKING_DIR"] = str(self.home / ".qwenpaw") + "/"
        self.env["QWENPAW_SECRET_DIR"] = "~/.qwenpaw.secret"
        self.make_qwenpaw(self.local_bin / "qwenpaw", "local")
        self.assertIn("local:app", self.run_setup())

    def test_non_login_rerun_reuses_installed_qwenpaw(self):
        self.make_qwenpaw(self.local_bin / "qwenpaw", "local")
        rc_file = self.home / ".bashrc"
        rc_text = 'export PATH="$HOME/.qwenpaw/bin:$PATH"\n'
        rc_file.write_text(rc_text, encoding="utf-8")

        events = self.run_setup()
        self.assertIn("local:--version", events)
        self.assertIn("local:app", events)
        self.assertNotIn("package-install", events)
        self.assertNotIn("unexpected-download", events)
        self.assertEqual(rc_file.read_text(encoding="utf-8"), rc_text)

    def test_unusable_path_launcher_falls_back_to_local_copy(self) -> None:
        self.make_qwenpaw(self.local_bin / "qwenpaw", "local")
        rc_file = self.home / ".bashrc"
        rc_file.write_bytes(b"# keep local settings\n")
        for probe in ("exit 127", "echo stale; exit 1", "printf '  \\t\\n'"):
            with self.subTest(probe=probe):
                self.log.write_text("", encoding="utf-8")
                write_stub(
                    self.stubs / "qwenpaw",
                    'echo "stale:$1" >> "$EVENT_LOG"\n' + probe,
                )
                events = self.run_setup()
                self.assertIn("stale:--version", events)
                self.assertIn("local:--version", events)
                self.assertIn("local:app", events)
                self.assertNotIn("stale:app", events)
                self.assertNotIn("package-install", events)
                self.assertNotIn("unexpected-download", events)
                self.assertEqual(rc_file.read_bytes(), b"# keep local settings\n")

    def test_explicit_path_executable_keeps_precedence(self):
        self.make_qwenpaw(self.local_bin / "qwenpaw", "local")
        self.make_qwenpaw(self.stubs / "qwenpaw", "custom")

        events = self.run_setup()
        self.assertIn("custom:--version", events)
        self.assertIn("custom:app", events)
        self.assertNotIn("local:--version", events)
        self.assertNotIn("package-install", events)

    def test_non_executable_local_file_does_not_skip_install(self):
        (self.local_bin / "qwenpaw").touch()
        self.env["ALLOW_INSTALL"] = "1"
        events = self.run_setup()
        self.assertIn("package-install", events)
        self.assertIn("local:app", events)

    def test_fresh_install_branch_still_runs(self):
        self.env["ALLOW_INSTALL"] = "1"
        events = self.run_setup()
        self.assertIn("package-install", events)
        self.assertIn("local:app", events)
        self.assertTrue((self.home / ".bashrc").is_file())

    def test_rerun_records_pid_file_without_invoking_pgrep(self):
        self.make_qwenpaw(self.local_bin / "qwenpaw", "local")
        write_stub(self.stubs / "pgrep", 'echo unexpected-pgrep >> "$EVENT_LOG"; exit 0')
        pid_file = self.home / ".qwenpaw/qwenpaw.pid"
        for _ in range(2):
            self.log.write_text("", encoding="utf-8")
            events = self.run_setup()
            self.assertNotIn("unexpected-pgrep", events)
            self.assertTrue(pid_file.is_file() and not pid_file.is_symlink())
            self.assertGreater(int(pid_file.read_text(encoding="utf-8").strip()), 1)

    def test_help_and_malformed_args_leave_existing_rerun_state_untouched(self):
        self.make_qwenpaw(self.local_bin / "qwenpaw", "local")
        rc_file = self.home / ".bashrc"
        rc_text = 'export PATH="$HOME/.qwenpaw/bin:$PATH"\n'
        rc_file.write_text(rc_text, encoding="utf-8")
        self.run_setup()
        config_path, pid_path = self.home / ".qwenpaw/config.json", self.home / ".qwenpaw/qwenpaw.pid"
        config_before, pid_before = config_path.read_bytes(), pid_path.read_bytes()
        for args, expected_rc in (
            (["--help"], 0),
            (["sk-", "fixture-id", "fixture-value"], 1),
            (["sk-fixture", "   ", "fixture-value"], 1),
            (["sk-fixture", "fixture-id", "bad\nsecret"], 1),
        ):
            with self.subTest(args=args):
                self.log.write_text("", encoding="utf-8")
                res = subprocess.run(["/bin/bash", str(SETUP_SCRIPT), *args], env=self.env, capture_output=True, text=True, timeout=10)
                self.assertEqual(res.returncode, expected_rc, res.stdout + res.stderr)
                self.assertEqual((self.log.read_text(encoding="utf-8"), config_path.read_bytes(), pid_path.read_bytes(), rc_file.read_text(encoding="utf-8")), ("", config_before, pid_before, rc_text))


if __name__ == "__main__":
    unittest.main()
