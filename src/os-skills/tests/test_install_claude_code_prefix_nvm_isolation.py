#!/usr/bin/env python3
"""Regression tests isolating npm prefix overrides from nvm fallback in install-claude-code.sh."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Dict, Optional
import unittest

sys.dont_write_bytecode = True

INSTALLER = Path(__file__).resolve().parents[1] / "ai/install-claude-code/scripts/install-claude-code.sh"
ESSENTIAL_TOOLS = ("bash", "cat", "chmod", "cut", "dirname", "env", "grep", "mkdir", "mv", "printf", "rm", "rmdir", "sed", "sh", "uname")


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class ClaudeCodePrefixNvmIsolationTests(unittest.TestCase):
    """Verify Method B prefix overrides never trigger nvm_die_on_prefix (exit 11) in Method C."""

    def _prepare_env(self, root: Path, system_prefix: str) -> Dict[str, str]:
        home, stubs, sysbin = root / "home", root / "stubs", root / "sysbin"
        for directory in (home, stubs, sysbin):
            directory.mkdir()
        for tool in ESSENTIAL_TOOLS:
            resolved = shutil.which(tool)
            if resolved:
                (sysbin / tool).symlink_to(resolved)

        def write_stub(path: Path, body: str) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8")
            path.chmod(0o755)

        for name, body in (("git", "exit 0"), ("tar", "exit 0"), ("gzip", "exit 0"), ("rpm", "exit 0"), ("sudo", "exit 0"), ("dnf", "exit 0"), ("curl", "exit 22"), ("node", 'echo "v22.12.0"')):
            write_stub(stubs / name, body)
        write_stub(
            stubs / "npm",
            'printf "%s|UPPER=%s|LOWER=%s\\n" "$*" "${NPM_CONFIG_PREFIX-}" "${npm_config_prefix-}" >> "$HOME/sys_npm.log"\n'
            f'case "$*" in\n  "prefix -g") echo "{system_prefix}" ;;\n'
            '  "config set prefix "*) printf "prefix=%s\\n" "${4:-}" >> "$HOME/.npmrc" ;;\n'
            '  "config delete prefix"*) [ -f "$HOME/.npmrc" ] && { grep -iEv "^[[:space:]]*prefix[[:space:]]*=" "$HOME/.npmrc" > "$HOME/.npmrc.del" || true; mv -f "$HOME/.npmrc.del" "$HOME/.npmrc"; } ;;\n'
            '  "install -g @anthropic-ai/claude-code") exit 1 ;;\n  *) exit 91 ;;\nesac',
        )
        nvm_dir, nvm_bin = home / ".nvm", home / ".nvm/versions/node/v22.12.0/bin"
        write_stub(
            nvm_bin / "npm",
            'printf "%s|UPPER=%s|LOWER=%s\\n" "$*" "${NPM_CONFIG_PREFIX-}" "${npm_config_prefix-}" >> "$HOME/nvm_npm.log"\n'
            f'printf \'#!/usr/bin/env bash\\necho "1.0.99-nvm"\\n\' > "{nvm_bin}/claude"\nchmod 755 "{nvm_bin}/claude"\nexit 0',
        )
        (nvm_dir / "nvm.sh").write_text(
            'nvm_die_on_prefix() {\n'
            '  if [ -n "${NPM_CONFIG_PREFIX:-}" ] || [ -n "${npm_config_prefix:-}" ]; then echo "nvm is not compatible with npm config prefix" >&2; return 11; fi\n'
            '  if [ -f "$HOME/.npmrc" ] && grep -iEq "^[[:space:]]*prefix[[:space:]]*=" "$HOME/.npmrc"; then\n'
            '    local p; p=$(sed -nE "s/^[[:space:]]*[Pp][Rr][Ee][Ff][Ii][Xx][[:space:]]*=[[:space:]]*//p" "$HOME/.npmrc")\n'
            '    case "$p" in "$NVM_DIR"/*) ;; *) echo "nvm_die_on_prefix: $p" >&2; return 11 ;; esac\n  fi\n  return 0\n}\n'
            f'nvm_die_on_prefix || return $?\nnvm() {{ nvm_die_on_prefix || return $?; [ "${{1:-}}" = "use" ] && export PATH="{nvm_bin}:$PATH"; return 0; }}\n',
            encoding="utf-8",
        )
        return {"HOME": str(home), "PATH": os.pathsep.join([str(stubs), str(sysbin)]), "LC_ALL": "C"}

    def _run(self, env: Dict[str, str], extra: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
        return subprocess.run([str(shutil.which("bash")), str(INSTALLER), "--skip-tokenless"], env={**env, **(extra or {})}, capture_output=True, text=True, timeout=30)

    def test_failed_system_prefix_npm_install_falls_back_to_nvm_without_exit_11(self) -> None:
        for system_prefix in ("/usr", "/usr/local"):
            with self.subTest(system_prefix=system_prefix), tempfile.TemporaryDirectory() as tmp:
                env = self._prepare_env(Path(tmp), system_prefix)
                home = Path(env["HOME"])
                res = self._run(env)
                out = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, msg=out)
                self.assertIn("Claude Code installed via nvm + npm.", out)
                sys_log = (home / "sys_npm.log").read_text(encoding="utf-8")
                self.assertIn(f"install -g @anthropic-ai/claude-code|UPPER={home / '.npm-global'}|LOWER=", sys_log)
                self.assertNotIn("config set prefix", sys_log)
                self.assertFalse((home / ".npmrc").exists() or (home / ".bashrc").exists() or (home / ".npm-global").exists())

    def test_env_prefix_override_and_stale_npmrc_do_not_abort_nvm_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = self._prepare_env(Path(tmp), "/usr/local")
            home = Path(env["HOME"])
            npmrc = home / ".npmrc"
            npmrc.write_text("registry=https://registry.npmmirror.com/\nprefix=/tmp/legacy-npm\n", encoding="utf-8")
            res = self._run(env, {"NPM_CONFIG_PREFIX": "/usr/local", "npm_config_prefix": "/usr"})
            out = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, msg=out)
            self.assertIn("Claude Code installed via nvm + npm.", out)
            updated_npmrc = npmrc.read_text(encoding="utf-8")
            self.assertIn("registry=https://registry.npmmirror.com/", updated_npmrc)
            self.assertNotIn("prefix=", updated_npmrc)
            log = (home / "sys_npm.log").read_text(encoding="utf-8").splitlines()
            delete = next(line for line in log if line.startswith("config delete prefix"))
            self.assertIn("--location=user", delete)
            self.assertIn("--workspaces=false", delete)
            self.assertIn("install -g @anthropic-ai/claude-code|UPPER=|LOWER=", (home / "nvm_npm.log").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
