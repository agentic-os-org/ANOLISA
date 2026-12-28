"""Offline npm rerun checks for the Claude Code installer."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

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
                 '  "prefix -g") echo "$HOME/$PREFIX";;\n'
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

    def _run_system_prefix_case(self, system_prefix, install_rc, bashrc_content=None):
        with tempfile.TemporaryDirectory() as tmp:
            root, home, tools = Path(tmp), Path(tmp) / "home", Path(tmp) / "bin"
            for directory in (home, tools):
                directory.mkdir()
            if bashrc_content is not None:
                (home / ".bashrc").write_text(bashrc_content, encoding="utf-8")
            for cmd in ("bash", "cut", "sed", "dirname", "env", "grep", "mkdir", "rmdir", "chmod"):
                (tools / cmd).symlink_to(shutil.which(cmd))
            for tool, body in (("git", "exit 0"), ("tar", "exit 0"), ("gzip", "exit 0"), ("rpm", "exit 0"), ("curl", "exit 1"), ("node", "echo v22.0.0")):
                stub_path = tools / tool
                stub_path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
                stub_path.chmod(0o755)
            npm = tools / "npm"
            npm.write_text(
                '#!/bin/bash\necho "$*|UPPER=${NPM_CONFIG_PREFIX-}|LOWER=${npm_config_prefix-}" >> "$HOME/npm.log"\n'
                f'case "$*" in\n  "prefix -g") echo "{system_prefix}";;\n  "config set prefix "*) echo "prefix=$4" > "$HOME/.npmrc";;\n'
                f'  "install -g @anthropic-ai/claude-code") [ {install_rc} -eq 0 ] && {{ mkdir -p "$NPM_CONFIG_PREFIX/bin"; printf "#!/bin/bash\\necho 1.0\\n" > "$NPM_CONFIG_PREFIX/bin/claude"; chmod +x "$NPM_CONFIG_PREFIX/bin/claude"; }}; exit {install_rc};;\n'
                '  *) exit 91;;\nesac\n', encoding="utf-8",
            )
            npm.chmod(0o755)
            res = subprocess.run([str(tools / "bash"), str(INSTALLER), "--skip-tokenless"], cwd=root, env={"HOME": str(home), "PATH": str(tools), "npm_config_prefix": "/usr"}, text=True, capture_output=True, timeout=15)
            bashrc_text = (home / ".bashrc").read_text(encoding="utf-8") if (home / ".bashrc").is_file() else None
            return res, (home / "npm.log").read_text(encoding="utf-8").splitlines(), (home / ".npmrc").exists(), (home / ".bashrc").exists(), (home / ".npm-global").exists(), bashrc_text

    def test_system_prefix_persists_only_after_successful_install(self):
        res, log, has_npmrc, has_bashrc, _, _ = self._run_system_prefix_case("/usr/local", 0)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(has_npmrc and has_bashrc)
        install_idx = next(i for i, line in enumerate(log) if line.startswith("install -g "))
        set_idx = next(i for i, line in enumerate(log) if line.startswith("config set prefix "))
        self.assertLess(install_idx, set_idx)
        self.assertTrue(log[install_idx].endswith("|LOWER="))
        self.assertIn("--location=user", log[set_idx])
        self.assertIn("--workspaces=false", log[set_idx])

    def test_failed_system_prefix_install_leaves_npmrc_and_bashrc_untouched(self):
        res, log, has_npmrc, has_bashrc, has_dir, _ = self._run_system_prefix_case("/usr", 1)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(any(line.startswith("config set prefix ") for line in log))
        self.assertFalse(has_npmrc or has_bashrc or has_dir)

    def test_system_prefix_appends_after_unterminated_bashrc(self):
        res, log, has_npmrc, has_bashrc, _, bashrc_text = self._run_system_prefix_case(
            "/usr", 0, bashrc_content="alias ll='ls -l'"
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(has_npmrc and has_bashrc)
        self.assertTrue(bashrc_text.startswith("alias ll='ls -l'\nexport PATH="), bashrc_text)
        self.assertEqual(bashrc_text.count("export PATH="), 1)

    def test_system_prefix_respects_home_relative_bashrc_entry(self):
        cases = (
            ("double_quoted", 'export PATH="$HOME/.npm-global/bin:$PATH"\n'),
            ("braced", 'export PATH="${HOME}/.npm-global/bin:$PATH"\n'),
            ("tilde", "export PATH=~/.npm-global/bin:$PATH\n"),
        )
        for label, content in cases:
            with self.subTest(case=label):
                res, log, has_npmrc, has_bashrc, _, bashrc_text = self._run_system_prefix_case(
                    "/usr", 0, bashrc_content=content
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertTrue(has_npmrc)
                self.assertTrue(has_bashrc)
                self.assertEqual(bashrc_text, content)

    def test_system_prefix_appends_for_quoted_home_literal(self):
        content = "export PATH='$HOME/.npm-global/bin:$PATH'\n"
        res, log, has_npmrc, has_bashrc, _, bashrc_text = self._run_system_prefix_case(
            "/usr", 0, bashrc_content=content
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(has_npmrc and has_bashrc)
        self.assertTrue(bashrc_text.startswith(content), bashrc_text)
        self.assertEqual(bashrc_text.count("export PATH="), 2)


if __name__ == "__main__":
    unittest.main()
