#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""A launcher outside the checkout must still use the installer's own assets."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

AI = Path(__file__).resolve().parents[1] / "ai"


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
class LinkedInstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "CDPATH": str(self.root),
        }

    def launch(self, script, *args):
        # Resolve the relative hop from its parent even when cwd is elsewhere.
        (self.root / "second hop").symlink_to(script)
        entry = self.bin / "launcher"
        entry.symlink_to("../second hop")
        return subprocess.run(
            ["bash", str(entry), *args],
            cwd=self.home,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_claude_prefers_repository_to_launcher_directory(self):
        script = Path("install-claude-code/scripts/install-claude-code.sh")
        src = self.root / "source tree/src"
        probe = src / "os-skills/ai" / script
        probe.parent.mkdir(parents=True)
        code = (AI / script).read_text(encoding="utf-8")
        # Exercise the real lookup without running any package management.
        code = code.replace(
            "/usr/share/anolisa/adapters/tokenless", str(self.root / "empty")
        )
        definitions, main, _ = code.rpartition('main "$@"')
        self.assertTrue(main)
        probe.write_text(definitions + "find_tokenless_adapter_dir\n", encoding="utf-8")
        adapter = src / "tokenless/adapters/tokenless"
        installer = adapter / "claude-code/scripts/install.sh"
        installer.parent.mkdir(parents=True)
        installer.touch()
        (adapter / "manifest.json").write_text("{}", encoding="utf-8")
        result = self.launch(probe)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()).resolve(), adapter)

    def test_qwenpaw_uses_templates_from_real_script(self):
        stubs = {
            "uv": "echo 'uv 0.9.4'",
            "qwenpaw": "echo 'qwenpaw 1.0'",
            "pgrep": "exit 1",
            "sleep": "exit 0",
            "curl": "echo 200",
            "nohup": "exit 0",
        }
        for name, command in stubs.items():
            stub = self.bin / name
            stub.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8")
            stub.chmod(0o755)
        skill = AI / "install-qwenpaw"
        result = self.launch(
            skill / "scripts/setup.sh", "sk-fixture", "fixture-id", "fixture-secret"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.home / ".qwenpaw/AGENTS.md").read_bytes(),
            (skill / "reference/AGENTS.md").read_bytes(),
        )
