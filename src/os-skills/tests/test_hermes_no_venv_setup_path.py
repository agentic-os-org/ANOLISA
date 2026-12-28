# SPDX-License-Identifier: Apache-2.0
"""Verify setup_path discovers hermes outside PATH under --no-venv without relying on which."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")


def _write_exec(path: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _extract_setup_path_harness() -> str:
    source = SCRIPT.read_text(encoding="utf-8")
    helpers = source[source.index("is_termux() {") : source.index("\n# ============================================================================\n# System detection")]
    setup_start = source.index("setup_path() {")
    setup_fn = source[setup_start : source.index("\n}", setup_start) + 2]
    return (
        'set -e\nlog_info() { printf "INFO: %s\\n" "$*"; }\n'
        'log_warn() { printf "WARN: %s\\n" "$*"; }\nlog_success() { printf "SUCCESS: %s\\n" "$*"; }\n'
        + helpers + "\n" + setup_fn + "\n"
    )


@unittest.skipUnless(BASH, "requires Bash")
class HermesNoVenvSetupPathTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.bashrc = self.home / ".bashrc"
        self.bashrc.parent.mkdir(parents=True, exist_ok=True)
        self.bashrc.write_text("# existing bashrc\n", encoding="utf-8")
        self.tool_bin = self.root / "minimal-tools"
        self.tool_bin.mkdir(parents=True, exist_ok=True)
        for utility in ("dirname", "mkdir", "ln", "tr", "grep", "basename", "touch"):
            resolved = shutil.which(utility)
            self.assertIsNotNone(resolved, f"Required core utility missing from host PATH: {utility}")
            os.symlink(resolved, self.tool_bin / utility)
        self.assertIsNone(shutil.which("which", path=str(self.tool_bin)), "minimal tool_bin must omit which")

    def _run_setup_path(
        self, *, path_value: str, use_venv: bool = False, python_path: str = "",
        distro: str = "ubuntu", extra_env: dict[str, str] | None = None, preamble: str = "",
    ) -> tuple[subprocess.CompletedProcess[str], str, str]:
        script = _extract_setup_path_harness() + preamble + '\nsetup_path\nprintf "__EXPORTED_PATH__=%s\\n__RESOLVED_HERMES_BIN__=%s\\n" "$PATH" "${HERMES_BIN:-}"\n'
        env = {"HOME": str(self.home), "SHELL": "/bin/bash", "PATH": path_value, "INSTALL_DIR": str(self.home / "hermes-agent"), "USE_VENV": "true" if use_venv else "false", "DISTRO": distro, **({"PYTHON_PATH": python_path} if python_path else {}), **(extra_env or {})}
        result = subprocess.run([BASH, "-c", script], cwd=self.home, env=env, text=True, capture_output=True, timeout=10, check=False)
        exported = next((line.split("=", 1)[1] for line in result.stdout.splitlines() if line.startswith("__EXPORTED_PATH__=")), "")
        resolved = next((line.split("=", 1)[1] for line in result.stdout.splitlines() if line.startswith("__RESOLVED_HERMES_BIN__=")), "")
        return result, exported, resolved

    def _assert_linked_and_exported(self, target: Path, exported_path: str, resolved_bin: str) -> None:
        link_path = self.home / ".local" / "bin" / "hermes"
        self.assertEqual(Path(resolved_bin).resolve(), target)
        self.assertTrue(link_path.is_symlink() and link_path.resolve() == target)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', self.bashrc.read_text(encoding="utf-8"))
        self.assertEqual(exported_path.split(":")[0], str(self.home / ".local" / "bin"))

    def test_no_venv_discovers_hermes_next_to_python_path_without_which(self) -> None:
        python_bin = _write_exec(self.root / "uv managed" / "bin" / "python3.11")
        hermes_sibling = _write_exec(self.root / "uv managed" / "bin" / "hermes")
        result, exported_path, resolved_bin = self._run_setup_path(path_value=str(self.tool_bin), python_path=str(python_bin))
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_linked_and_exported(hermes_sibling, exported_path, resolved_bin)

    def test_no_venv_resolves_relative_command_v_path_before_linking(self) -> None:
        relative_tool = _write_exec(
            self.root / "tool bin" / "hermes", "#!/bin/sh\necho hermes-stub\n"
        )
        result, exported_path, resolved_bin = self._run_setup_path(
            path_value=f"../tool bin:{self.tool_bin}"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_linked_and_exported(relative_tool, exported_path, resolved_bin)
        self.assertTrue(Path(resolved_bin).is_absolute())
        self.assertEqual(resolved_bin, str(relative_tool))
        link_path = self.home / ".local" / "bin" / "hermes"
        probe = subprocess.run(
            [str(link_path)],
            cwd=str(self.root),
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(probe.stdout.strip(), "hermes-stub")

    def test_no_venv_falls_back_to_sysconfig_scripts_dir_when_absent_beside_python(self) -> None:
        scripts_dir = self.root / "custom scripts" / "bin"
        hermes_script = _write_exec(scripts_dir / "hermes")
        (self.root / "py-wrapper" / "bin" / "hermes").mkdir(parents=True)
        python_stub = _write_exec(self.root / "py-wrapper" / "bin" / "python3", f'#!/bin/sh\nif [ "$1" = "-c" ]; then printf "%s\\n" "{scripts_dir}"; exit 0; fi\nexit 1\n')
        result, exported_path, resolved_bin = self._run_setup_path(path_value=str(self.tool_bin), python_path=str(python_stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_linked_and_exported(hermes_script, exported_path, resolved_bin)

    def test_no_venv_finds_existing_binary_in_command_link_dir_without_overwriting(self) -> None:
        existing_hermes = _write_exec(self.home / ".local" / "bin" / "hermes")
        python_stub = _write_exec(self.root / "empty-py" / "bin" / "python3", "#!/bin/sh\nexit 1\n")
        result, exported_path, resolved_bin = self._run_setup_path(path_value=str(self.tool_bin), python_path=str(python_stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(resolved_bin).resolve(), existing_hermes)
        self.assertFalse(existing_hermes.is_symlink())
        self.assertIn("hermes is already available at ~/.local/bin/hermes", result.stdout)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', self.bashrc.read_text(encoding="utf-8"))
        self.assertEqual(exported_path.split(":")[0], str(self.home / ".local" / "bin"))
        termux_prefix = self.root / "data" / "com.termux" / "files" / "usr"
        termux_hermes = _write_exec(termux_prefix / "bin" / "hermes")
        termux_res, termux_path, termux_resolved = self._run_setup_path(path_value=str(self.tool_bin), python_path=str(python_stub), distro="termux", extra_env={"TERMUX_VERSION": "0.118.0", "PREFIX": str(termux_prefix)})
        self.assertEqual(termux_res.returncode, 0, termux_res.stderr)
        self.assertEqual(Path(termux_resolved).resolve(), termux_hermes)
        self.assertEqual(termux_path.split(":")[0], str(termux_prefix / "bin"))

    def test_no_venv_uses_command_v_on_path_and_ignores_shell_function_shadowing(self) -> None:
        on_path_hermes = _write_exec(self.root / "extra-bin" / "hermes")
        result, exported_path, resolved_bin = self._run_setup_path(path_value=f"{self.root / 'extra-bin'}:{self.tool_bin}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_linked_and_exported(on_path_hermes, exported_path, resolved_bin)
        python_bin = _write_exec(self.root / "fallback-py" / "bin" / "python3")
        sibling_hermes = _write_exec(self.root / "fallback-py" / "bin" / "hermes")
        shadow_res, _, shadow_resolved = self._run_setup_path(path_value=str(self.tool_bin), python_path=str(python_bin), preamble="hermes() { echo fn; }\n")
        self.assertEqual(shadow_res.returncode, 0, shadow_res.stderr)
        self.assertEqual(Path(shadow_resolved).resolve(), sibling_hermes)

    def test_no_venv_warns_cleanly_without_dangling_symlink_when_hermes_absent(self) -> None:
        non_exec_file = _write_exec(self.root / "scripts-nonexec" / "hermes")
        non_exec_file.chmod(0o644)
        (self.root / "py-missing" / "bin" / "hermes").mkdir(parents=True)
        python_stub = _write_exec(self.root / "py-missing" / "bin" / "python3", f'#!/bin/sh\nprintf "%s\\n" "{non_exec_file.parent}"\n')
        result, _, resolved_bin = self._run_setup_path(path_value=str(self.tool_bin), python_path=str(python_stub))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(resolved_bin, "")
        self.assertIn("WARN: hermes not found on PATH after install", result.stdout)
        self.assertFalse(os.path.lexists(self.home / ".local" / "bin" / "hermes"))
        self.assertEqual(self.bashrc.read_text(encoding="utf-8"), "# existing bashrc\n")

    def test_use_venv_true_still_resolves_venv_bin_hermes_unchanged(self) -> None:
        venv_hermes = _write_exec(self.home / "hermes-agent" / "venv" / "bin" / "hermes")
        decoy_python = _write_exec(self.root / "decoy-py" / "bin" / "python3")
        _write_exec(self.root / "decoy-py" / "bin" / "hermes")
        _write_exec(self.root / "decoy-path" / "hermes")
        result, exported_path, resolved_bin = self._run_setup_path(path_value=f"{self.root / 'decoy-path'}:{self.tool_bin}", use_venv=True, python_path=str(decoy_python))
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_linked_and_exported(venv_hermes, exported_path, resolved_bin)
        venv_hermes.unlink()
        missing_res, _, _ = self._run_setup_path(path_value=f"{self.root / 'decoy-path'}:{self.tool_bin}", use_venv=True, python_path=str(decoy_python))
        self.assertEqual(missing_res.returncode, 0, missing_res.stderr)
        self.assertIn("WARN: hermes entry point not found at", missing_res.stdout)


if __name__ == "__main__":
    unittest.main()
