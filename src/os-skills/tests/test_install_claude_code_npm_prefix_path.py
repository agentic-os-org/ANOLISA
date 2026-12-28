#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for PATH persistence of user-configured npm prefixes.

try_npm_install() only persisted the script's own ~/.npm-global prefix, so a
claude binary installed under another configured prefix or found through the
~/.local/bin fallback was never added to PATH or ~/.bashrc.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = (
    Path(__file__).resolve().parents[1]
    / "ai/install-claude-code/scripts/install-claude-code.sh"
)
TOOLS = (
    "bash", "cat", "chmod", "cut", "date", "dirname", "env", "grep",
    "head", "mkdir", "mv", "rm", "rmdir", "sed", "tr",
)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "bash required")
class NpmPrefixPathTests(unittest.TestCase):
    def run_install(self, prefix, *, npm_creates=True, existing_cli=False,
                    fallback_cli=False, failed_query=False, project_prefix=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home, tools = root / "home", root / "bin"
        for directory in (home, tools):
            directory.mkdir()
        for name in TOOLS:
            resolved = shutil.which(name)
            if resolved:
                (tools / name).symlink_to(resolved)

        def stub(path, body):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
            path.chmod(0o755)

        for name in ("git", "tar", "gzip", "rpm"):
            stub(tools / name, "exit 0")
        stub(tools / "curl", "exit 1")
        stub(tools / "node", "echo v22.0.0")
        install_body = "exit 0"
        if npm_creates:
            install_body = (
                'mkdir -p "$PREFIX_DIR/bin"\n'
                'printf \'#!/bin/bash\\necho "managed:$*" >> "$HOME/calls"\\n'
                'echo "2.1.0 (Claude Code)"\\n\''
                ' > "$PREFIX_DIR/bin/claude"\n'
                'chmod +x "$PREFIX_DIR/bin/claude"\n'
                "exit 0"
            )
        query = 'printf "%s\\n" "$PREFIX_DIR"'
        if failed_query:
            stub(home / "old/bin/claude", 'echo "stale:$*" >> "$HOME/calls"')
            query = 'printf "%s\\n" "$HOME/old"; exit 7'
        local_query = query
        if project_prefix:
            stub(root / "project/bin/claude", 'echo "project:$*" >> "$HOME/calls"')
            local_query = 'printf "%s\\n" "$PWD/project"'
        stub(
            tools / "npm",
            'case "$*" in\n'
            '  "config get prefix") ' + local_query + ";;\n"
            '  "prefix -g") ' + query + ";;\n"
            '  "install -g @anthropic-ai/claude-code") ' + install_body + ";;\n"
            "  *) exit 91;;\n"
            "esac",
        )
        if fallback_cli:
            stub(home / ".local/bin/claude", 'echo "managed:$*" >> "$HOME/calls"')
        if existing_cli:
            stub(tools / "claude", 'echo "existing:$*" >> "$HOME/calls"')
        rc = home / ".bashrc"
        env = {
            "HOME": str(home),
            "PATH": str(tools),
            "PREFIX_DIR": prefix.replace("$HOME", str(home)).replace("$ROOT", str(root)),
            "LC_ALL": "C",
        }
        result = subprocess.run(
            [str(tools / "bash"), str(INSTALLER), "--skip-tokenless"],
            cwd=root, env=env, text=True, capture_output=True, timeout=30,
        )
        calls = home / "calls"
        return (
            result,
            root,
            home,
            rc.read_text(encoding="utf-8") if rc.is_file() else None,
            calls.read_text(encoding="utf-8").splitlines() if calls.is_file() else [],
        )

    def new_shell(self, home):
        tools = home.parent / "bin"
        return subprocess.run(
            [str(tools / "bash"), "-c", 'source "$HOME/.bashrc"; command -v claude'],
            env={"HOME": str(home), "PATH": str(tools), "LC_ALL": "C"},
            text=True, capture_output=True, timeout=15,
        )

    def test_local_prefix_persists_path_for_new_shells(self):
        result, _, home, bashrc, calls = self.run_install("$HOME/.local")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(bashrc, 'export PATH="%s/.local/bin:$PATH"\n' % home)
        self.assertIn("managed:--version", calls)
        shell = self.new_shell(home)
        self.assertEqual(shell.stdout.strip(), str(home / ".local/bin/claude"), shell.stderr)

    def test_project_prefix_does_not_override_global_install(self) -> None:
        result, _, home, bashrc, calls = self.run_install(
            "$HOME/global tools", project_prefix=True
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls, ["managed:--version"])
        self.assertIn("2.1.0 (Claude Code)", result.stdout)
        self.assertEqual(bashrc, 'export PATH="%s/global tools/bin:$PATH"\n' % home)
        shell = self.new_shell(home)
        self.assertEqual(shell.returncode, 0, shell.stderr)
        self.assertEqual(shell.stdout.strip(), str(home / "global tools/bin/claude"))

    def test_failed_query_cannot_select_a_stale_cli(self) -> None:
        result, _, home, bashrc, calls = self.run_install(
            "$HOME/.local", failed_query=True
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("npm prefix -g", result.stdout + result.stderr)
        self.assertEqual(calls, ["managed:--version"])
        self.assertEqual(bashrc, 'export PATH="%s/.local/bin:$PATH"\n' % home)
        shell = self.new_shell(home)
        self.assertEqual(shell.returncode, 0, shell.stderr)
        self.assertEqual(shell.stdout.strip(), str(home / ".local/bin/claude"))

    def test_failed_query_without_fallback_leaves_bashrc_alone(self) -> None:
        result, _, _, bashrc, calls = self.run_install(
            "$HOME/.local", npm_creates=False, failed_query=True
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(bashrc)
        self.assertEqual(calls, [])

    def test_absolute_prefix_persists_path(self):
        result, root, home, bashrc, calls = self.run_install("$ROOT/opt-node")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(bashrc, 'export PATH="%s/opt-node/bin:$PATH"\n' % root)
        self.assertIn("managed:--version", calls)

    def test_existing_cli_keeps_precedence_without_bashrc(self):
        result, _, _, bashrc, calls = self.run_install("$HOME/.local", existing_cli=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(bashrc)
        self.assertEqual(calls, ["existing:--version"])

    def test_prefix_without_binary_does_not_write_bashrc(self):
        result, _, _, bashrc, calls = self.run_install("$HOME/.local", npm_creates=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(bashrc)
        self.assertEqual(calls, [])

    def test_fallback_local_bin_claude_is_added_to_path(self):
        result, _, home, bashrc, calls = self.run_install(
            "$ROOT/opt-node", npm_creates=False, fallback_cli=True
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual(bashrc, 'export PATH="%s/.local/bin:$PATH"\n' % home)
        self.assertIn("managed:--version", calls)
        self.assertIn("claude found at:", output)

    def test_fallback_not_triggered_when_claude_on_path(self):
        result, _, _, bashrc, calls = self.run_install(
            "$ROOT/opt-node", existing_cli=True, fallback_cli=True
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(bashrc)
        self.assertEqual(calls, ["existing:--version"])

    def test_unsafe_or_relative_prefix_is_not_written_to_bashrc(self):
        for prefix in ('$ROOT/bad"$(id)', "relative-prefix"):
            with self.subTest(prefix=prefix):
                result, _, _, bashrc, _ = self.run_install(prefix)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertIsNone(bashrc)
                self.assertIn("Refusing to add", output)


if __name__ == "__main__":
    unittest.main()
