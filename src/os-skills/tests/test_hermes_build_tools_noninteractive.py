# SPDX-License-Identifier: Apache-2.0
"""Verify Hermes build-tools sudo handling across interactive, TTY, and headless modes."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

sys.dont_write_bytecode = True

if os.name == "posix":
    import fcntl
    import pty
    import termios

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash") or "/bin/bash"
MANUAL_HINT = "sudo apt-get update && sudo apt-get install -y build-essential python3-dev libffi-dev"
APT_UPDATE = "apt-get update -qq"
APT_INSTALL = "apt-get install -y -qq build-essential python3-dev libffi-dev"


def _extract_function(source: str, name: str) -> str:
    start = source.index(f"{name}() {{")
    return source[start : source.index("\n}", start) + 2]


@unittest.skipUnless(os.name == "posix" and Path(BASH).exists(), "POSIX bash required")
class HermesBuildToolsNonInteractiveTests(unittest.TestCase):
    def _build_script(
        self, root: Path, *, is_interactive: str, include_can_use_tty: bool = True,
        can_use_tty_stub: Optional[str] = None, real_prompt: bool = False,
        prompt_rc: int = 0, invoke_line: str = "install_python_packages",
    ) -> Tuple[str, Path, Path]:
        source = SCRIPT.read_text(encoding="utf-8")
        sudo_log, prompt_log = root / "sudo.log", root / "prompt.log"
        parts = [
            "set -e",
            'log_info() { printf "INFO:%s\\n" "$*"; }',
            'log_warn() { printf "WARN:%s\\n" "$*"; }',
            'log_success() { printf "SUCCESS:%s\\n" "$*"; }',
            'log_error() { printf "ERROR:%s\\n" "$*"; }',
            "dpkg() { return 1; }",
            'id() { if [ "$1" = "-u" ]; then echo 1000; else builtin command id "$@"; fi; }',
            'command() { if [ "$1" = "-v" ] && [ "$2" = "sudo" ]; then return 0; fi; builtin command "$@"; }',
            "uv_stub() { return 0; }",
            (
                'sudo() {\n'
                f'    if [ "$1" = "-n" ]; then printf "probe|%s\\n" "$*" >> {shlex.quote(str(sudo_log))}; return "$SUDO_N_RC"; fi\n'
                '    local tty_state="notty"\n'
                '    if [ -t 0 ]; then tty_state="tty"; fi\n'
                f'    printf "%s|%s\\n" "$tty_state" "$*" >> {shlex.quote(str(sudo_log))}\n'
                '    return "$APT_RC"\n}'
            ),
        ]
        if can_use_tty_stub is not None:
            parts.append(f"can_use_tty() {{ {can_use_tty_stub}; }}")
        elif include_can_use_tty:
            parts.append(_extract_function(source, "can_use_tty"))
        if real_prompt:
            parts.append(_extract_function(source, "prompt_yes_no"))
        else:
            parts.append(f'prompt_yes_no() {{ printf "%s\\n" "$*" >> {shlex.quote(str(prompt_log))}; return {prompt_rc}; }}')
        parts.extend((_extract_function(source, "install_python_packages"), f"IS_INTERACTIVE={is_interactive}", invoke_line))
        return "\n".join(parts) + "\n", sudo_log, prompt_log

    def _base_env(self, root: Path, project: Path, *, sudo_n_rc: int, apt_rc: int = 0) -> dict:
        return {
            "HOME": str(root), "PATH": os.environ["PATH"], "INSTALL_DIR": str(project),
            "INSTALL_MINIMAL": "true", "DISTRO": "debian", "USE_VENV": "false",
            "PYTHON_PATH": "python3", "UV_CMD": "uv_stub",
            "SUDO_N_RC": str(sudo_n_rc), "APT_RC": str(apt_rc), "LC_ALL": "C",
        }

    def _run_case(
        self, *, is_interactive: str, sudo_n_rc: int, apt_rc: int = 0,
        include_can_use_tty: bool = True, can_use_tty_stub: Optional[str] = None,
        prompt_rc: int = 0, detached: bool = False,
    ) -> Tuple[subprocess.CompletedProcess, List[str], List[str]]:
        with tempfile.TemporaryDirectory() as directory:
            root, project = Path(directory), Path(directory) / "app"
            project.mkdir()
            script, sudo_log, prompt_log = self._build_script(
                root, is_interactive=is_interactive, include_can_use_tty=include_can_use_tty,
                can_use_tty_stub=can_use_tty_stub, prompt_rc=prompt_rc,
            )
            result = subprocess.run(
                [BASH, "-c", script], cwd=str(project),
                env=self._base_env(root, project, sudo_n_rc=sudo_n_rc, apt_rc=apt_rc),
                stdin=subprocess.DEVNULL if (detached or is_interactive == "false") else None,
                start_new_session=detached, capture_output=True, text=True, timeout=10, check=False,
            )
            sudo_calls = sudo_log.read_text(encoding="utf-8").splitlines() if sudo_log.exists() else []
            prompts = prompt_log.read_text(encoding="utf-8").splitlines() if prompt_log.exists() else []
            return result, sudo_calls, prompts

    def _run_piped_with_pty(self, answer: bytes) -> Tuple[subprocess.CompletedProcess, List[str]]:
        with tempfile.TemporaryDirectory() as directory:
            root, project = Path(directory), Path(directory) / "app"
            project.mkdir()
            script, sudo_log, _ = self._build_script(
                root, is_interactive="false", include_can_use_tty=True,
                real_prompt=True, invoke_line="install_python_packages < /dev/null",
            )
            driver = root / "driver.sh"
            driver.write_text(script, encoding="utf-8")
            master, slave = pty.openpty()
            try:
                if answer:
                    os.write(master, answer)
                result = subprocess.run(
                    [BASH, str(driver)], cwd=str(project),
                    env=self._base_env(root, project, sudo_n_rc=1, apt_rc=0),
                    stdin=slave, capture_output=True, text=True, start_new_session=True,
                    preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0), timeout=10, check=False,
                )
            finally:
                os.close(slave)
                os.close(master)
            return result, (sudo_log.read_text(encoding="utf-8").splitlines() if sudo_log.exists() else [])

    def test_headless_noninteractive_skips_sudo_and_prints_manual_hint(self) -> None:
        cases = (
            ("stubbed_no_tty", dict(can_use_tty_stub="return 1", detached=False)),
            ("detached_real_can_use_tty", dict(include_can_use_tty=True, detached=True)),
            ("missing_can_use_tty_helper", dict(include_can_use_tty=False, detached=True)),
        )
        for label, opts in cases:
            with self.subTest(case=label):
                result, sudo_calls, prompts = self._run_case(is_interactive="false", sudo_n_rc=1, **opts)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(sudo_calls, ["probe|-n true"])
                self.assertEqual(prompts, [])
                self.assertIn("WARN:Non-interactive mode and no terminal available", result.stdout)
                self.assertIn(MANUAL_HINT, result.stdout)
                self.assertNotIn("SUCCESS:Build tools installed", result.stdout)
                self.assertIn("SUCCESS:Main package installed", result.stdout)

    def test_interactive_mode_honors_prompt_yes_and_no(self) -> None:
        for label, prompt_rc, apt_rc in (("yes_ok", 0, 0), ("yes_fail", 0, 1), ("no_skip", 1, 0)):
            with self.subTest(case=label):
                result, sudo_calls, prompts = self._run_case(
                    is_interactive="true", sudo_n_rc=1, apt_rc=apt_rc, prompt_rc=prompt_rc
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(prompts, ["Install build tools? yes"])
                if prompt_rc == 1:
                    self.assertEqual(sudo_calls, ["probe|-n true"])
                    self.assertNotIn("SUCCESS:Build tools installed", result.stdout)
                elif apt_rc == 0:
                    self.assertTrue(any(APT_UPDATE in line for line in sudo_calls), sudo_calls)
                    self.assertTrue(any(APT_INSTALL in line for line in sudo_calls), sudo_calls)
                    self.assertIn("SUCCESS:Build tools installed", result.stdout)
                else:
                    self.assertIn("WARN:Failed to install build tools", result.stdout)
                    self.assertNotIn("SUCCESS:Build tools installed", result.stdout)

    def test_piped_with_controlling_tty_redirects_sudo_stdin_from_dev_tty(self) -> None:
        with self.subTest(answer="yes"):
            result, sudo_calls = self._run_piped_with_pty(b"y\n")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stderr, "")
            non_probe = [line for line in sudo_calls if not line.startswith("probe|")]
            self.assertEqual(len(non_probe), 2, sudo_calls)
            self.assertTrue(all(line.startswith("tty|") for line in non_probe), non_probe)
            self.assertIn(APT_UPDATE, non_probe[0])
            self.assertIn(APT_INSTALL, non_probe[1])
            self.assertIn("SUCCESS:Build tools installed", result.stdout)

        with self.subTest(answer="no"):
            result, sudo_calls = self._run_piped_with_pty(b"n\n")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertEqual(sudo_calls, ["probe|-n true"])
            self.assertNotIn("SUCCESS:Build tools installed", result.stdout)

    def test_passwordless_sudo_unchanged_without_tty(self) -> None:
        result, sudo_calls, prompts = self._run_case(
            is_interactive="false", sudo_n_rc=0, can_use_tty_stub="return 1", detached=True
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(prompts, [])
        self.assertTrue(any(APT_UPDATE in line for line in sudo_calls), sudo_calls)
        self.assertTrue(any(APT_INSTALL in line for line in sudo_calls), sudo_calls)
        self.assertIn("SUCCESS:Build tools installed", result.stdout)


if __name__ == "__main__":
    unittest.main()
