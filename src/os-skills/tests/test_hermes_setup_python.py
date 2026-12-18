# SPDX-License-Identifier: Apache-2.0
"""Check the Hermes setup interpreter without downloading or installing."""

import fcntl
import os
import pty
import subprocess
import tempfile
import termios
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


def attach_terminal():
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


class HermesSetupPythonTest(unittest.TestCase):
    def wizard(self, *options, shadow=False, tty=True):
        source = SCRIPT.read_text(encoding="utf-8")
        # Retain the actual option parser, Python selection, tty gate and wizard.
        script = source[: source.index("# Helper functions")]
        for name in ("can_use_tty", "check_python", "run_setup_wizard"):
            start = source.index(f"{name}() {{")
            script += source[start : source.index("\n}", start) + 2] + "\n"
        script += r"""
log_info() { :; }
log_success() { :; }
uv() {
    [[ "$*" == "python find 3.11" ]] || exit 12
    echo "$HOME/managed runtime/python3"
}
UV_CMD=uv
check_python
run_setup_wizard
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = {"managed runtime/python3": "managed", "venv/bin/python": "venv"}
            if shadow:
                paths["python"] = "unrelated"
            for path, marker in paths.items():
                interpreter = root / path
                interpreter.parent.mkdir(parents=True, exist_ok=True)
                interpreter.write_text(
                    "#!/bin/sh\n"
                    'if [ "$1" = "--version" ]; then echo "Python 3.11"; exit 0; fi\n'
                    '[ -t 0 ] || exit 11\n'
                    f'echo "{marker} $*"\n',
                    encoding="utf-8",
                )
                interpreter.chmod(0o755)

            master, slave = pty.openpty()
            try:
                result = subprocess.run(
                    ["/bin/bash", "-c", script, "install.sh", *options],
                    cwd=root,
                    env={"HOME": directory, "HERMES_INSTALL_DIR": directory,
                         "PATH": directory, "DISTRO": "test"},
                    stdin=slave if tty else subprocess.DEVNULL,
                    start_new_session=not tty,
                    preexec_fn=attach_terminal if tty else None,
                    capture_output=True, text=True, timeout=5,
                )
            finally:
                os.close(slave)
                os.close(master)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

    def test_without_python_alias(self):
        self.assertEqual(self.wizard("--no-venv", "--with-setup"),
                         "managed -m hermes_cli.main setup")

    def test_unrelated_python_on_path(self):
        self.assertEqual(self.wizard("--no-venv", "--with-setup", shadow=True),
                         "managed -m hermes_cli.main setup")

    def test_venv(self):
        self.assertEqual(self.wizard("--with-setup", shadow=True),
                         "venv -m hermes_cli.main setup")

    def test_default_skips_wizard(self):
        self.assertEqual(self.wizard("--no-venv"), "")

    def test_no_controlling_terminal(self):
        self.assertEqual(self.wizard("--no-venv", "--with-setup", tty=False), "")
