# SPDX-License-Identifier: Apache-2.0
"""Verify --hermes-home propagates to default checkout resolution and child tools."""

import fcntl
import os
import pty
import shutil
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")


def _attach_controlling_tty() -> None:
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


@unittest.skipUnless(BASH, "requires Bash")
class HermesHomePropagationTests(unittest.TestCase):
    def _extract_functions(self, *names: str) -> str:
        source = SCRIPT.read_text(encoding="utf-8")
        chunks = [source[: source.index("# Helper functions")]]
        for name in names:
            start = source.index(f"{name}() {{")
            chunks.append(source[start : source.index("\n}", start) + 2])
        return "\n".join(chunks) + "\n"

    def test_setup_wizard_inherits_exported_hermes_home_and_derived_checkout(self) -> None:
        script = self._extract_functions("can_use_tty", "run_setup_wizard") + (
            'log_info() { :; }; log_success() { :; }\n'
            'PYTHON_PATH="$HOME/managed python/python3"\nrun_setup_wizard\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            expected_home = root / "isolated hermes data"
            expected_checkout = expected_home / "hermes-agent"
            record = root / "wizard_env.txt"
            for rel_path, label in (("managed python/python3", "managed"), ("isolated hermes data/hermes-agent/venv/bin/python", "venv")):
                _write_exec(root / rel_path, f'#!/bin/sh\n[ -t 0 ] || exit 11\nprintf "%s|%s|%s\\n" "{label}" "${{HERMES_HOME:-UNSET}}" "$PWD" > "{record}"\n')
            for label, extra_args in (("venv", []), ("managed", ["--no-venv"])):
                with self.subTest(mode=label):
                    record.unlink(missing_ok=True)
                    master, slave = pty.openpty()
                    try:
                        result = subprocess.run(
                            [BASH, "-c", script, "install.sh", "--with-setup", "--hermes-home", "isolated hermes data", *extra_args],
                            cwd=root, env={"HOME": str(root), "PATH": "/usr/local/bin:/usr/bin:/bin"},
                            stdin=slave, preexec_fn=_attach_controlling_tty, capture_output=True, text=True, timeout=10,
                        )
                    finally:
                        os.close(slave)
                        os.close(master)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    observed_mode, observed_home, observed_pwd = record.read_text(encoding="utf-8").strip().split("|", 2)
                    self.assertEqual(observed_mode, label)
                    self.assertEqual(Path(observed_home).resolve(), expected_home)
                    self.assertEqual(Path(observed_pwd).resolve(), expected_checkout)

    def test_maybe_start_gateway_exports_hermes_home_to_cli_subcommands(self) -> None:
        script = self._extract_functions(
            "is_termux",
            "get_command_link_dir",
            "get_hermes_command_path",
            "_read_env_value",
            "_is_env_enabled",
            "maybe_start_gateway",
        ) + (
            'log_info() { :; }; log_success() { :; }; log_warn() { :; }\n'
            'can_use_tty() { return 0; }; prompt_yes_no() { return 0; }\n'
            'IS_INTERACTIVE=true; DISTRO=ubuntu; cd "$INSTALL_DIR"; maybe_start_gateway; wait 2>/dev/null || true\n'
        )
        for has_systemctl, expected_cmds in ((True, ["whatsapp", "gateway install", "gateway start"]), (False, ["whatsapp", "gateway"])):
            with self.subTest(systemctl=has_systemctl), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                selected_home = root / "custom gateway home"
                (selected_home / "logs").mkdir(parents=True)
                (selected_home / "hermes-agent").mkdir(parents=True)
                (selected_home / ".env").write_text("TELEGRAM_BOT_TOKEN=real-token\nWHATSAPP_ENABLED=true\n", encoding="utf-8")
                calls_log = root / "hermes_calls.log"
                _write_exec(root / ".local" / "bin" / "hermes", f'#!/bin/sh\nprintf "%s|%s\\n" "$*" "${{HERMES_HOME:-UNSET}}" >> "{calls_log}"\n')
                stub_path = root / "stub-bin"
                stub_path.mkdir()
                for tool in ("grep", "cut", "nohup"):
                    located = shutil.which(tool)
                    if located:
                        os.symlink(located, stub_path / tool)
                if has_systemctl:
                    _write_exec(stub_path / "systemctl", "#!/bin/sh\nexit 0\n")
                result = subprocess.run(
                    [BASH, "-c", script, "install.sh", "--hermes-home", "custom gateway home"],
                    cwd=root, env={"HOME": str(root), "PATH": str(stub_path)}, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                deadline, lines = time.monotonic() + 3.0, []
                while time.monotonic() < deadline:
                    if calls_log.exists():
                        lines = [line for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                        if len(lines) >= len(expected_cmds):
                            break
                    time.sleep(0.05)
                self.assertEqual([line.split("|", 1)[0] for line in lines], expected_cmds)
                for line in lines:
                    self.assertEqual(Path(line.split("|", 1)[1]).resolve(), selected_home)

    def test_hermes_home_flag_overrides_stale_environment_for_plugin_and_checkout(self) -> None:
        script = self._extract_functions("find_tokenless_adapter_dir", "install_tokenless_plugin") + (
            'log_info() { :; }; log_success() { :; }; log_warn() { :; }\ncd "$INSTALL_DIR"\ninstall_tokenless_plugin\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            selected_home = root / "fresh home"
            (selected_home / "hermes-agent").mkdir(parents=True)
            adapter_dir = root / "adapter"
            marker = root / "plugin_home.txt"
            _write_exec(adapter_dir / "hermes" / "scripts" / "install.sh", f'printf "%s|%s" "${{HERMES_HOME:-UNSET}}" "$PWD" > "{marker}"\n')
            (adapter_dir / "manifest.json").write_text("{}\n", encoding="utf-8")
            result = subprocess.run(
                [BASH, "-c", script, "install.sh", "--hermes-home", "fresh home"], cwd=root,
                env={"HOME": str(root), "PATH": os.environ["PATH"], "HERMES_HOME": str(root / "stale env home"), "ANOLISA_TOKENLESS_ADAPTER_DIR": str(adapter_dir)},
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            observed_home, observed_pwd = marker.read_text(encoding="utf-8").split("|", 1)
            self.assertEqual(Path(observed_home).resolve(), selected_home)
            self.assertEqual(Path(observed_pwd).resolve(), selected_home / "hermes-agent")
