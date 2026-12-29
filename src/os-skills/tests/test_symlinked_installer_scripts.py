#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for installer scripts invoked through symlinks."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLAUDE = ROOT / "ai/install-claude-code/scripts/install-claude-code.sh"
QWENPAW = ROOT / "ai/install-qwenpaw/scripts/setup.sh"


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash") and shutil.which("readlink"),
    "requires POSIX symlinks, bash, and readlink",
)
class SymlinkedInstallerScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bash = shutil.which("bash") or "bash"

    def symlink_chain(self, name: str, target: Path) -> Path:
        entry = self.root / "entry"
        entry.symlink_to(target)
        link = self.bin / name
        link.symlink_to("../entry")
        return link

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def env(self, path: str | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env["PATH"] = path or f"{self.bin}:/usr/bin:/bin"
        return env

    def test_claude_code_finds_tokenless_adapter_through_symlink(self) -> None:
        self.stub("bash", "exit 0")
        self.stub("curl", "exit 0")
        self.stub("git", "exit 0")
        self.stub("tar", "exit 0")
        self.stub("gzip", "exit 0")
        self.stub("sudo", "exit 0")
        self.stub("dpkg", "echo amd64")
        self.stub("dpkg-query", "echo 'ok installed'")
        self.stub("apt-get", "exit 0")
        self.stub("node", "echo v20.0.0")
        self.stub(
            "npm",
            'case "$1" in prefix) echo /usr/local ;; *) exit 0 ;; esac',
        )
        npm_bin = self.home / ".npm-global/bin"
        npm_bin.mkdir(parents=True)
        claude = npm_bin / "claude"
        claude.write_text("#!/bin/sh\necho 2.0.0\n", encoding="utf-8")
        claude.chmod(0o755)

        layout = self.root / "repo"
        script = layout / "src/os-skills/ai/install-claude-code/scripts/install-claude-code.sh"
        script.parent.mkdir(parents=True)
        script.write_text(CLAUDE.read_text(encoding="utf-8"), encoding="utf-8")
        script.chmod(0o755)
        adapter = layout / "src/tokenless/adapters/tokenless"
        (adapter / "claude-code/scripts").mkdir(parents=True)
        (adapter / "manifest.json").write_text("{}", encoding="utf-8")
        (adapter / "claude-code/scripts/install.sh").write_text(
            "#!/bin/sh\nexit 0\n", encoding="utf-8"
        )

        link = self.symlink_chain("install-claude-code", script)
        result = subprocess.run(
            [self.bash, str(link)],
            cwd=self.root,
            env=self.env(),
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("tokenless Claude Code plugin installed", result.stdout)
        self.assertNotIn("tokenless adapter not found", result.stdout)

    def test_qwenpaw_finds_reference_templates_through_symlink(self) -> None:
        self.stub("uv", 'echo "uv 0.9.4"')
        self.stub(
            "qwenpaw",
            'case "$1" in --version) echo "qwenpaw 1.0" ;; *) exit 0 ;; esac',
        )
        self.stub("curl", "echo 200")
        self.stub("sleep", "exit 0")
        self.stub("nohup", "exit 0")

        link = self.symlink_chain("setup.sh", QWENPAW)
        result = subprocess.run(
            [self.bash, str(link), "sk-test", "ding-id", "ding-secret"],
            cwd=self.root,
            env=self.env(),
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("部署完成", result.stdout)
        self.assertNotIn("找不到参考文件", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
