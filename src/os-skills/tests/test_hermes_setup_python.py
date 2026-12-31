# SPDX-License-Identifier: Apache-2.0
"""Check the Hermes setup interpreter without downloading or installing."""

import fcntl
import os
import pty
import shutil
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
                    'if [ "$1" = "-c" ]; then exit 0; fi\n'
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

    def _run_uv_to_python_chain(self, *, curl_rc: int, install_uv_binary: bool) -> subprocess.CompletedProcess[str]:
        source = SCRIPT.read_text(encoding="utf-8")
        functions = "".join(source[s : source.index("\n}", s) + 2] + "\n" for n in ("install_uv", "check_python") for s in (source.index(f"{n}() {{"),))
        with tempfile.TemporaryDirectory() as directory:
            root, home, bindir = Path(directory), Path(directory) / "home", Path(directory) / "bin"
            home.mkdir()
            bindir.mkdir()
            for tool in ("sh", "mkdir", "chmod", "cat"):
                if resolved := shutil.which(tool):
                    (bindir / tool).symlink_to(resolved)
            managed_py = home / "managed-python3"
            managed_py.write_text('#!/bin/sh\necho "Python 3.11.9"\n', encoding="utf-8")
            managed_py.chmod(0o755)
            curl_stub = bindir / "curl"
            curl_body = (
                '#!/bin/sh\ncat <<"EOF"\nmkdir -p "$HOME/.local/bin"\ncat <<\'UVEOF\' > "$HOME/.local/bin/uv"\n#!/bin/sh\n'
                'if [ "$1" = "--version" ]; then echo "uv 0.9.1"; exit 0; fi\n'
                'if [ "$*" = "python find 3.11" ]; then echo "$HOME/managed-python3"; exit 0; fi\n'
                f'exit 17\nUVEOF\nchmod +x "$HOME/.local/bin/uv"\nEOF\nexit {curl_rc}\n'
            ) if install_uv_binary else f'#!/bin/sh\necho "curl: ({curl_rc}) simulated download error" >&2\nexit {curl_rc}\n'
            curl_stub.write_text(curl_body, encoding="utf-8")
            curl_stub.chmod(0o755)
            script = (
                'set -e\nDISTRO=linux\nPYTHON_VERSION=3.11\nlog_info() { echo "INFO: $*"; }\nlog_success() { echo "SUCCESS: $*"; }\n'
                f'log_warn() {{ echo "WARN: $*"; }}\nlog_error() {{ echo "ERROR: $*"; }}\n{functions}install_uv\necho "BEFORE_CHECK_PYTHON UV_CMD=$UV_CMD"\ncheck_python\n'
            )
            return subprocess.run(["/bin/bash", "-c", script], cwd=root, env={"HOME": str(home), "PATH": str(bindir), "LC_ALL": "C"}, capture_output=True, text=True, timeout=10, check=False)

    def test_failed_uv_download_stops_before_check_python(self):
        result = self._run_uv_to_python_chain(curl_rc=22, install_uv_binary=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ERROR: Failed to install uv", result.stdout)
        self.assertIn("https://docs.astral.sh/uv/getting-started/installation/", result.stdout)
        self.assertNotIn("uv installed but not found on PATH", result.stdout)
        self.assertNotIn("BEFORE_CHECK_PYTHON", result.stdout)

    def test_installed_uv_flows_into_check_python(self):
        result = self._run_uv_to_python_chain(curl_rc=0, install_uv_binary=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SUCCESS: uv installed (uv 0.9.1)", result.stdout)
        self.assertIn("BEFORE_CHECK_PYTHON", result.stdout)
        self.assertIn("SUCCESS: Python found: Python 3.11.9", result.stdout)

    def test_broken_found_python_recovers_via_uv_install_before_setup_wizard(self):
        source = SCRIPT.read_text(encoding="utf-8")
        script = source[: source.index("# Helper functions")] + "".join(source[s : source.index("\n}", s) + 2] + "\n" for n in ("can_use_tty", "check_python", "run_setup_wizard") for s in (source.index(f"{n}() {{"),))
        script += 'log_info() { :; }; log_warn() { printf "WARN: %s\\n" "$*"; }; log_success() { :; }; log_error() { printf "ERROR: %s\\n" "$*"; }\nuv() { if [ "$1" = "python" ] && [ "$2" = "find" ]; then [ -f "$HOME/.inst" ] && printf "%s\\r\\n" "$HOME/recovered runtime/python3" || printf "%s\\n" "$HOME/broken-py"; return 0; fi; [ "$1" = "python" ] && [ "$2" = "install" ] && : > "$HOME/.inst" && return 0; return 12; }\nUV_CMD=uv; check_python; run_setup_wizard\n'
        with tempfile.TemporaryDirectory() as directory:
            root, broken, recovered = Path(directory), Path(directory) / "broken-py", Path(directory) / "recovered runtime" / "python3"
            broken.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8"); broken.chmod(0o755)
            recovered.parent.mkdir(parents=True, exist_ok=True)
            recovered.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "Python 3.11.12"; exit 0; fi\n[ -t 0 ] || exit 11\necho "WIZARD:$*"\n', encoding="utf-8"); recovered.chmod(0o755)
            master, slave = pty.openpty()
            try:
                res = subprocess.run(["/bin/bash", "-c", script, "install.sh", "--no-venv", "--with-setup"], cwd=root, env={"HOME": directory, "HERMES_INSTALL_DIR": directory, "PATH": directory, "DISTRO": "test"}, stdin=slave, preexec_fn=attach_terminal, capture_output=True, text=True, timeout=5)
            finally:
                os.close(slave); os.close(master)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("WARN: Python candidate at", res.stdout)
            self.assertIn("WIZARD:-m hermes_cli.main setup", res.stdout)
