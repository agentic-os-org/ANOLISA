#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""QwenPaw setup reuses the executable in its documented local bin directory."""

import os
import shutil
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

    def run_setup(self, script=SETUP_SCRIPT, cwd=None):
        result = subprocess.run(
            ["/bin/bash", str(script), "sk-fixture", "fixture-id", "fixture-value"],
            cwd=cwd,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        events = self.log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + str(events))
        self.assertTrue((self.home / ".qwenpaw/config.json").is_file())
        for _ in range(100):
            events = self.log.read_text(encoding="utf-8").splitlines()
            if "launch-finished" in events:
                return events
            time.sleep(0.01)
        self.fail(f"fixture did not complete: {events}")

    def test_relative_setup_ignores_cdpath(self):
        self.make_qwenpaw(self.local_bin / "qwenpaw", "local")
        self.env["CDPATH"] = "."
        root = SETUP_SCRIPT.parents[1]
        events = self.run_setup(SETUP_SCRIPT.relative_to(root), cwd=root)
        self.assertNotIn("package-install", events)

    def test_relative_setup_ignores_decoy_cdpath_and_preserves_caller_env(self):
        self.make_qwenpaw(self.local_bin / "qwenpaw", "local")
        write_stub(
            self.stubs / "qwenpaw",
            'echo "cdpath:${CDPATH:-}" >> "$EVENT_LOG"\n'
            'echo "local:$1" >> "$EVENT_LOG"\n'
            '[ "$1" != --version ] || echo qwenpaw-fixture',
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decoy_root = root / "decoy root"
            decoy_scripts = decoy_root / "scripts"
            decoy_scripts.mkdir(parents=True)
            (decoy_scripts / "setup.sh").write_text("#!/bin/bash\nexit 99\n", encoding="utf-8")

            skill_root = root / "qwenpaw skill"
            real_scripts = skill_root / "scripts"
            real_scripts.mkdir(parents=True)
            shutil.copy2(SETUP_SCRIPT, real_scripts / "setup.sh")
            shutil.copytree(SETUP_SCRIPT.parents[1] / "reference", skill_root / "reference")

            for cdpath in (
                f"{decoy_root}{os.pathsep}.",
                f"{root / 'missing'}{os.pathsep}{decoy_root}{os.pathsep}",
                f"{os.pathsep}{decoy_root}{os.sep}",
            ):
                with self.subTest(cdpath=cdpath):
                    self.log.write_text("", encoding="utf-8")
                    self.env["CDPATH"] = cdpath
                    events = self.run_setup("scripts/setup.sh", cwd=skill_root)
                    self.assertNotIn("package-install", events)
                    self.assertIn(f"cdpath:{cdpath}", events)
                    self.assertIn("local:app", events)

    def test_relative_setup_from_sibling_dir_with_cdpath_and_spaces(self):
        self.make_qwenpaw(self.local_bin / "qwenpaw", "local")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decoy_root = root / "decoy"
            (decoy_root / "scripts").mkdir(parents=True)
            skill_root = root / "qwenpaw copy"
            real_scripts = skill_root / "scripts"
            real_scripts.mkdir(parents=True)
            shutil.copy2(SETUP_SCRIPT, real_scripts / "setup.sh")
            shutil.copytree(SETUP_SCRIPT.parents[1] / "reference", skill_root / "reference")
            sibling = root / "caller dir"
            sibling.mkdir()

            self.env["CDPATH"] = f"{decoy_root}{os.pathsep}{skill_root}"
            events = self.run_setup("../qwenpaw copy/scripts/setup.sh", cwd=sibling)
            self.assertNotIn("package-install", events)
            self.assertIn("local:app", events)

    def test_relative_setup_prefers_real_template_over_decoy_cdpath(self):
        self.make_qwenpaw(self.local_bin / "qwenpaw", "local")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            decoy_root = root / "decoy-template-root"
            (decoy_root / "scripts").mkdir(parents=True)
            (decoy_root / "reference").mkdir(parents=True)
            (decoy_root / "reference/config.json.example").write_text(
                '{"decoy": true}\n', encoding="utf-8"
            )
            skill_root = root / "real-qwenpaw"
            (skill_root / "scripts").mkdir(parents=True)
            shutil.copy2(SETUP_SCRIPT, skill_root / "scripts/setup.sh")
            shutil.copytree(SETUP_SCRIPT.parents[1] / "reference", skill_root / "reference")

            self.env["CDPATH"] = str(decoy_root)
            events = self.run_setup("scripts/setup.sh", cwd=skill_root)
            self.assertNotIn("package-install", events)
            self.assertIn("local:app", events)
            cfg = (self.home / ".qwenpaw/config.json").read_text(encoding="utf-8")
            self.assertNotIn("decoy", cfg)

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


if __name__ == "__main__":
    unittest.main()
