#!/usr/bin/env python3
"""Offline verification tests for the Claude Code installer."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = (
    Path(__file__).resolve().parents[1] / "ai" / "install-claude-code"
    / "scripts" / "install-claude-code.sh"
)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "bash required")
class ClaudeCodeVerificationTests(unittest.TestCase):
    def install(self, name, status, *, native_ok=False):
        with tempfile.TemporaryDirectory(prefix="claude-verify-") as tmp:
            root = Path(tmp)
            home = root / "test home"
            home.mkdir()
            bindir = root / "bin"
            bindir.mkdir()
            for tool in ("bash", "cut", "env", "sed", "which"):
                (bindir / tool).symlink_to(shutil.which(tool))

            def stub(path, text):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("#!/usr/bin/env bash\n" + text, encoding="utf-8")
                path.chmod(0o755)

            for tool in ("git", "tar", "gzip", "rpm"):
                stub(bindir / tool, "exit 0\n")
            # The download can succeed without leaving a usable launcher.
            stub(bindir / "curl", "exit 0\n" if native_ok else "exit 1\n")
            stub(bindir / "node", '[[ "$*" == "--version" ]] || exit 91\necho v22.0.0\n')
            stub(
                bindir / "npm",
                'case "$*" in\n'
                '  "config get prefix") printf "%s/.local\\n" "$HOME";;\n'
                '  "install -g @anthropic-ai/claude-code") exit 0;;\n'
                '  *) exit 92;;\nesac\n',
            )
            marker = home / "version-called"
            executable = bindir / "claude" if name == "path" else home / ".local/bin/claude"
            if name == "directory":
                executable.mkdir(parents=True)
            else:
                if name == "symlink":
                    executable.parent.mkdir(parents=True)
                    executable.symlink_to(home / "launcher")
                stub(
                    executable.resolve(),
                    '[[ "$*" == "--version" ]] || exit 93\n'
                    ': > "$HOME/version-called"\n'
                    'echo "2.0.30 (Claude Code)"\n'
                    f'exit {status}\n',
                )
            result = subprocess.run(
                [str(bindir / "bash"), str(INSTALLER), "--skip-tokenless"],
                env={"HOME": str(home), "PATH": str(bindir), "LC_ALL": "C"},
                cwd=root,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if name == "directory":
                self.assertFalse((home / ".bashrc").exists(), result.stdout)
            return result, marker.is_file()

    def test_directory_does_not_claim_native_success_or_count_as_a_cli(self) -> None:
        for native_ok in (True, False):
            with self.subTest(native_ok=native_ok):
                result, invoked = self.install("directory", 0, native_ok=native_ok)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(invoked)
                self.assertIn("Attempting npm global install", result.stdout)
                self.assertIn("claude binary not found", result.stdout)
                self.assertNotIn("claude found at:", result.stdout)
                self.assertNotIn("Version check failed", result.stdout)

    def test_native_symlink_to_executable_still_works(self) -> None:
        result, invoked = self.install("symlink", 0, native_ok=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(invoked, result.stdout)
        self.assertNotIn("Attempting npm global install", result.stdout)

    def test_verification_uses_known_absolute_fallback(self):
        result, invoked = self.install("fallback", 0)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(invoked, result.stdout)
        self.assertIn("Version check passed.", result.stdout)

    def test_verified_path_cli_keeps_happy_path(self):
        result, invoked = self.install("path", 0)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(invoked)
        self.assertIn("Version check passed.", result.stdout)
        self.assertNotIn("Version check failed", result.stdout)

    def test_path_cli_failure_warns_without_changing_install_exit_status(self):
        result, invoked = self.install("path", 42)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(invoked)
        self.assertIn("Version check failed (exit 42)", result.stdout)
        self.assertNotIn("Version check passed.", result.stdout)


if __name__ == "__main__":
    unittest.main()
