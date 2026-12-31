#!/usr/bin/env python3
"""Regression tests for try_nvm_install() in install-claude-code.sh."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)

BASE_STUBS = {
    "rpm": "#!/usr/bin/env bash\nexit 0\n",
    "sudo": "#!/usr/bin/env bash\nexit 0\n",
    "dnf": "#!/usr/bin/env bash\nexit 0\n",
}

# Minimal tools needed by install-claude-code.sh on POSIX hosts without pulling
# in system curl, wget, node, npm, or claude from /usr/bin or /usr/local/bin.
ESSENTIAL_TOOLS = (
    "bash",
    "cat",
    "chmod",
    "cut",
    "dirname",
    "env",
    "grep",
    "mkdir",
    "printf",
    "rm",
    "sed",
    "sh",
    "uname",
    "which",
)


@unittest.skipUnless(os.name == "posix", "POSIX bash is required")
@unittest.skipUnless(shutil.which("bash"), "bash is required to run the installer")
class ClaudeCodeNvmFallbackTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.stub_dir = self.root / "stubs"
        self.stub_dir.mkdir()
        self.sys_bin = self.root / "sysbin"
        self.sys_bin.mkdir()

        for tool in ESSENTIAL_TOOLS:
            resolved = shutil.which(tool)
            if resolved:
                (self.sys_bin / tool).symlink_to(resolved)

        for name, body in BASE_STUBS.items():
            self._write_stub(name, body)

    def _write_stub(self, name: str, body: str) -> Path:
        path = self.stub_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def _run_installer(self, extra_env=None) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home),
            "PATH": os.pathsep.join([str(self.stub_dir), str(self.sys_bin)]),
            "LC_ALL": "C",
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(INSTALLER), "--skip-tokenless"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def _write_fake_nvm_sh(
        self,
        nvm_dir: Path,
        *,
        install_rc: int = 0,
        use_rc: int = 0,
        npm_log: Path | None = None,
        probe_unset: bool = True,
    ) -> None:
        nvm_dir.mkdir(parents=True, exist_ok=True)
        nvm_bin = nvm_dir / "node-lts" / "bin"
        nvm_bin.mkdir(parents=True, exist_ok=True)
        log_stmt = f'printf "%s\\n" "$*" >> "{npm_log}"\n' if npm_log else ""
        npm_stub = nvm_bin / "npm"
        npm_stub.write_text(
            "#!/usr/bin/env bash\n"
            f"{log_stmt}"
            f'cat > "{nvm_bin}/claude" <<\'EOF\'\n'
            "#!/usr/bin/env bash\n"
            'echo "9.9.9-stub"\n'
            "EOF\n"
            f'chmod 755 "{nvm_bin}/claude"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        npm_stub.chmod(0o755)
        source_probe = ': "$NVM_UNSET_SOURCE_PROBE"\n' if probe_unset else ""
        call_probe = '  : "$NVM_UNSET_CALL_PROBE"\n' if probe_unset else ""
        (nvm_dir / "nvm.sh").write_text(
            "# Simulated nvm.sh\n"
            f"{source_probe}"
            "nvm() {\n"
            f"{call_probe}"
            '  case "${1:-}" in\n'
            f'    install) return {install_rc} ;;\n'
            f'    use)\n'
            f'      if [ {use_rc} -ne 0 ]; then return {use_rc}; fi\n'
            f'      export PATH="{nvm_bin}:$PATH"\n'
            "      return 0\n"
            "      ;;\n"
            "  esac\n"
            "  return 0\n"
            "}\n",
            encoding="utf-8",
        )

    def test_wget_only_host_installs_via_nvm_without_curl(self):
        # No curl on PATH: try_native_install skips, try_npm_install skips (no node),
        # and try_nvm_install must download nvm using wget.
        wget_log = self.root / "wget.log"
        nvm_installer = self.root / "fake_nvm_install.sh"
        nvm_bin = self.home / ".nvm" / "node-lts" / "bin"
        nvm_installer.write_text(
            "#!/usr/bin/env bash\n"
            'mkdir -p "$NVM_DIR/node-lts/bin"\n'
            'cat > "$NVM_DIR/node-lts/bin/npm" <<\'NPMEOF\'\n'
            "#!/usr/bin/env bash\n"
            f'printf \'#!/usr/bin/env bash\\necho "9.9.9-stub"\\n\' > "{nvm_bin}/claude"\n'
            f'chmod 755 "{nvm_bin}/claude"\n'
            "exit 0\n"
            "NPMEOF\n"
            'chmod 755 "$NVM_DIR/node-lts/bin/npm"\n'
            'cat > "$NVM_DIR/nvm.sh" <<\'NVMEOF\'\n'
            ': "$NVM_UNSET_SOURCE_PROBE"\n'
            "nvm() {\n"
            '  : "$NVM_UNSET_CALL_PROBE"\n'
            '  if [ "${1:-}" = "use" ]; then\n'
            '    export PATH="$NVM_DIR/node-lts/bin:$PATH"\n'
            "  fi\n"
            "  return 0\n"
            "}\n"
            "NVMEOF\n",
            encoding="utf-8",
        )
        self._write_stub(
            "wget",
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" > "{wget_log}"\n'
            f'cat "{nvm_installer}"\n',
        )

        res = self._run_installer()
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 0, msg=output)
        self.assertIn("Claude Code installed via nvm + npm.", output)
        self.assertTrue(wget_log.is_file())
        self.assertIn("nvm-sh/nvm/v0.40.3/install.sh", wget_log.read_text(encoding="utf-8"))

    def test_existing_nvm_sh_with_unset_vars_loads_under_nounset(self):
        # Native curl fails; pre-existing nvm.sh references unset variables.
        self._write_stub("curl", "#!/usr/bin/env bash\nexit 22\n")
        npm_log = self.root / "npm.log"
        self._write_fake_nvm_sh(self.home / ".nvm", npm_log=npm_log)

        res = self._run_installer()
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 0, msg=output)
        self.assertIn("Claude Code installed via nvm + npm.", output)
        self.assertIn("install -g @anthropic-ai/claude-code", npm_log.read_text(encoding="utf-8"))

    def test_empty_nvm_dir_still_runs_nvm_installer(self):
        # A leftover empty ~/.nvm directory must not skip downloading nvm.sh.
        (self.home / ".nvm").mkdir()
        curl_log = self.root / "curl.log"
        nvm_bin = self.home / ".nvm" / "node-lts" / "bin"
        self._write_stub(
            "curl",
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{curl_log}"\n'
            'case "$*" in\n'
            "  *claude.ai*) exit 22 ;;\n"
            "  *nvm-sh/nvm*)\n"
            "    cat <<'INSTEOF'\n"
            'mkdir -p "$NVM_DIR/node-lts/bin"\n'
            f'printf \'#!/usr/bin/env bash\\nprintf "#!/usr/bin/env bash\\\\necho 9.9.9\\\\n" > "{nvm_bin}/claude"\\nchmod 755 "{nvm_bin}/claude"\\n\' > "{nvm_bin}/npm"\n'
            f'chmod 755 "{nvm_bin}/npm"\n'
            'cat > "$NVM_DIR/nvm.sh" <<\'NVMEOF\'\n'
            'nvm() { [ "${1:-}" = "use" ] && export PATH="$NVM_DIR/node-lts/bin:$PATH"; return 0; }\n'
            "NVMEOF\n"
            "INSTEOF\n"
            "    exit 0\n"
            "    ;;\n"
            "esac\n"
            "exit 1\n",
        )

        res = self._run_installer()
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 0, msg=output)
        self.assertIn("Claude Code installed via nvm + npm.", output)
        recorded = curl_log.read_text(encoding="utf-8")
        self.assertIn("-fsSL", recorded)
        self.assertIn("nvm-sh/nvm/v0.40.3/install.sh", recorded)

    def test_curl_uses_fail_flag_and_aborts_on_http_error(self):
        # Without -f, curl exits 0 on HTTP errors and pipes error content to bash.
        executed_marker = self.root / "bad_payload_ran"
        curl_log = self.root / "curl_fail.log"
        self._write_stub(
            "curl",
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{curl_log}"\n'
            'case "$*" in\n'
            "  *claude.ai*) exit 22 ;;\n"
            "  *nvm-sh/nvm*)\n"
            "    has_f=false\n"
            '    for arg in "$@"; do\n'
            '      case "$arg" in -*f*|--fail) has_f=true ;; esac\n'
            "    done\n"
            '    if [ "$has_f" = true ]; then\n'
            "      exit 22\n"
            "    fi\n"
            f'    printf \': > "%s"\\n\' "{executed_marker}"\n'
            "    exit 0\n"
            "    ;;\n"
            "esac\n"
            "exit 1\n",
        )

        res = self._run_installer()
        output = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, msg=output)
        self.assertFalse(
            executed_marker.exists(),
            msg="curl without -f piped a failing HTTP payload into bash",
        )
        self.assertIn("nvm installer download or execution failed.", output)

    def test_nvm_install_or_use_failure_stops_before_npm_install(self):
        for label, install_rc, use_rc in (
            ("nvm_install_fails", 1, 0),
            ("nvm_use_fails", 0, 1),
        ):
            with self.subTest(case=label):
                self._write_stub("curl", "#!/usr/bin/env bash\nexit 22\n")
                npm_log = self.root / f"npm_{label}.log"
                if npm_log.exists():
                    npm_log.unlink()
                # Also put a system npm on PATH so pre-fix fallthrough is observable.
                self._write_stub(
                    "npm",
                    f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{npm_log}"\nexit 0\n',
                )
                self._write_fake_nvm_sh(
                    self.home / ".nvm",
                    install_rc=install_rc,
                    use_rc=use_rc,
                    npm_log=npm_log,
                    probe_unset=False,
                )

                res = self._run_installer()
                output = res.stdout + res.stderr
                self.assertNotEqual(res.returncode, 0, msg=output)
                self.assertFalse(
                    npm_log.exists(),
                    msg=f"npm install -g ran despite {label}",
                )
                self.assertIn("nvm failed to install or activate Node.js LTS.", output)


    def test_nvm_fallback_clears_conflicting_npmrc_and_env_prefix_without_system_npm(self):
        """Verify Method C clears stale prefix env vars and private ~/.npmrc prefix= without system npm."""
        self._write_stub("curl", "#!/usr/bin/env bash\nexit 22\n")
        npmrc = self.home / ".npmrc"
        npmrc.write_text('registry=https://registry.npmmirror.com/\nprefix = "/opt/custom-npm"\n', encoding="utf-8")
        npmrc.chmod(0o600)
        nvm_dir, npm_log = self.home / ".nvm", self.root / "npm_clean.log"
        self._write_fake_nvm_sh(nvm_dir, npm_log=npm_log, probe_unset=False)
        prefix_guard = (
            'if [ -n "${NPM_CONFIG_PREFIX:-}" ] || [ -n "${npm_config_prefix:-}" ]; then exit 11; fi\n'
            'if [ -f "$HOME/.npmrc" ] && grep -iEq "^[[:space:]]*prefix[[:space:]]*=" "$HOME/.npmrc"; then exit 11; fi\n'
        )
        (nvm_dir / "nvm.sh").write_text(prefix_guard + (nvm_dir / "nvm.sh").read_text(encoding="utf-8"), encoding="utf-8")

        res = self._run_installer(extra_env={"NPM_CONFIG_PREFIX": "/opt/env-upper", "npm_config_prefix": "/opt/env-lower"})
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 0, msg=output)
        self.assertIn("Claude Code installed via nvm + npm.", output)
        remaining = npmrc.read_text(encoding="utf-8")
        self.assertIn("registry=https://registry.npmmirror.com/", remaining)
        self.assertNotIn("prefix", remaining.lower())
        self.assertEqual(npmrc.stat().st_mode & 0o777, 0o600)
        self.assertIn("install -g @anthropic-ai/claude-code", npm_log.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
