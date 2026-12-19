"""Offline npm rerun checks for the Claude Code installer."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

INSTALLER = Path(__file__).resolve().parents[1] / "ai/install-claude-code/scripts/install-claude-code.sh"


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "bash required")
class NpmPrefixTests(unittest.TestCase):
    def run_install(self, prefix, existing=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "test home"
            tools = root / "bin"
            tools.mkdir()
            for cmd in ("bash", "cut", "sed", "dirname"):
                (tools / cmd).symlink_to(shutil.which(cmd))

            def stub(path, body):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
                path.chmod(0o755)

            for tool in ("git", "tar", "gzip", "rpm"):
                stub(tools / tool, "exit 0")
            stub(tools / "curl", "exit 1")
            stub(tools / "node", "echo v22.0.0")
            stub(tools / "npm", 'case "$*" in\n'
                 '  "config get prefix") echo "$HOME/$PREFIX";;\n'
                 '  "install -g @anthropic-ai/claude-code") exit 0;;\n'
                 '  *) exit 91;;\nesac')
            stub(home / ".npm-global/bin/claude", 'echo "managed:$*" >> "$HOME/calls"')
            if existing:
                stub(tools / "claude", 'echo "existing:$*" >> "$HOME/calls"')
            adapter = root / "adapter"
            stub(adapter / "claude-code/scripts/install.sh", "claude plugin")
            (adapter / "manifest.json").write_text("{}", encoding="utf-8")
            result = subprocess.run(
                [str(tools / "bash"), str(INSTALLER)], cwd=root,
                env={"HOME": str(home), "PATH": str(tools), "PREFIX": prefix,
                     "ANOLISA_TOKENLESS_ADAPTER_DIR": str(adapter)},
                text=True, capture_output=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((home / ".bashrc").exists())
            calls = home / "calls"
            return calls.read_text().splitlines() if calls.exists() else []

    def test_reused_prefix_reaches_verification_and_plugin(self):
        self.assertEqual(self.run_install(".npm-global"), ["managed:--version", "managed:plugin"])

    def test_existing_cli_keeps_precedence(self):
        self.assertEqual(self.run_install(".npm-global", True), ["existing:--version", "existing:plugin"])

    def test_unrelated_prefix_does_not_activate_stale_cli(self):
        self.assertEqual(self.run_install("other"), [])


if __name__ == "__main__":
    unittest.main()
