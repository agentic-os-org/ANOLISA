# SPDX-License-Identifier: Apache-2.0
"""Verify pip self-upgrade uses the Aliyun mirror and never aborts fallback installs."""

import sys

sys.dont_write_bytecode = True

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
ALIYUN_MIRROR = "https://mirrors.aliyun.com/pypi/simple/"
UPGRADE_CMD = f"PY -m pip install --upgrade pip setuptools wheel -i {ALIYUN_MIRROR} -q"
UPGRADE_WARN = "WARN: Could not upgrade pip/setuptools/wheel; continuing with existing versions..."


class HermesPipUpgradeFallbackTest(unittest.TestCase):
    def _run_install_packages(
        self, *, distro: str = "test", use_venv: bool = True, install_minimal: bool = True,
        upgrade_rc: int = 0, extras_rc: int = 0, base_rc: int = 0, upgrade_stderr: str = "",
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_python_packages() {")
        function = source[start : source.index("\n}", start) + 2]
        with tempfile.TemporaryDirectory() as directory:
            root, install_dir = Path(directory), Path(directory) / "hermes-agent"
            install_dir.mkdir()
            calls_log = root / "calls.log"
            calls_log.write_text("", encoding="utf-8")
            python_path = (install_dir / "venv/bin/python") if use_venv else (root / "sys-python")
            python_path.parent.mkdir(parents=True, exist_ok=True)
            python_path.write_text(
                '#!/bin/sh\nprintf "PY %s\\n" "$*" >> "$CALLS_LOG"\ncase "$*" in\n'
                '  "-m pip install --upgrade "*) [ -n "$UPGRADE_STDERR" ] && printf "%s\\n" '
                '"$UPGRADE_STDERR" >&2; exit "$UPGRADE_RC" ;;\n'
                '  "-m pip install -e .[all] "*|"-m pip install -e .[termux] "*)'
                ' exit "$EXTRAS_RC" ;;\n'
                '  "-m pip install -e . "*) exit "$BASE_RC" ;;\n  *) exit 19 ;;\nesac\n',
                encoding="utf-8",
            )
            python_path.chmod(0o755)
            script = (
                "set -e\n"
                'log_info() { echo "INFO: $*"; }\nlog_warn() { echo "WARN: $*"; }\n'
                'log_success() { echo "SUCCESS: $*"; }\nlog_error() { echo "ERROR: $*"; }\n'
                'dpkg() { return 0; }\ngetprop() { echo "24"; }\n'
                'uv_stub() { printf "UV %s\\n" "$*" >> "$CALLS_LOG"; return 1; }\n'
                f"{function}\ninstall_python_packages\n"
            )
            env = {
                "HOME": directory, "PATH": os.environ["PATH"], "INSTALL_DIR": str(install_dir),
                "INSTALL_MINIMAL": str(install_minimal).lower(), "DISTRO": distro,
                "USE_VENV": str(use_venv).lower(), "PYTHON_PATH": str(python_path),
                "UV_CMD": "uv_stub", "CALLS_LOG": str(calls_log),
                "UPGRADE_RC": str(upgrade_rc), "EXTRAS_RC": str(extras_rc),
                "BASE_RC": str(base_rc), "UPGRADE_STDERR": upgrade_stderr,
            }
            result = subprocess.run(
                ["bash", "-c", script], cwd=install_dir, env=env,
                text=True, capture_output=True, timeout=10, check=False,
            )
            return result, calls_log.read_text(encoding="utf-8").splitlines()

    def test_non_termux_upgrade_uses_aliyun_mirror_on_uv_fallback(self) -> None:
        result, calls = self._run_install_packages(upgrade_rc=0, base_rc=0)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(calls), 3, calls)
        self.assertTrue(calls[0].startswith("UV pip install -e ."))
        self.assertEqual(calls[1], UPGRADE_CMD)
        self.assertEqual(calls[2], f"PY -m pip install -e . -i {ALIYUN_MIRROR}")
        self.assertNotIn(UPGRADE_WARN, result.stdout)
        self.assertIn("SUCCESS: Main package installed", result.stdout)

    def test_non_termux_upgrade_failure_continues_to_extras_install(self) -> None:
        result, calls = self._run_install_packages(
            install_minimal=False, upgrade_rc=1, extras_rc=0, upgrade_stderr="externally-managed"
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(UPGRADE_WARN, result.stdout)
        self.assertIn("externally-managed", result.stderr)
        self.assertEqual(calls[1], UPGRADE_CMD)
        self.assertEqual(calls[2], f"PY -m pip install -e .[all] -i {ALIYUN_MIRROR}")
        self.assertIn("SUCCESS: Main package installed", result.stdout)

    def test_non_termux_upgrade_failure_still_falls_back_from_extras_to_base(self) -> None:
        result, calls = self._run_install_packages(
            install_minimal=False, upgrade_rc=1, extras_rc=1, base_rc=0
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(UPGRADE_WARN, result.stdout)
        self.assertIn("WARN: Install with extras failed, trying base install...", result.stdout)
        self.assertEqual(calls[2], f"PY -m pip install -e .[all] -i {ALIYUN_MIRROR}")
        self.assertEqual(calls[3], f"PY -m pip install -e . -i {ALIYUN_MIRROR}")

    def test_non_termux_upgrade_failure_reaches_error_guidance_when_all_fail(self) -> None:
        result, calls = self._run_install_packages(
            install_minimal=False, upgrade_rc=1, extras_rc=1, base_rc=1
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(UPGRADE_WARN, result.stdout)
        self.assertIn("ERROR: Package installation failed.", result.stdout)
        self.assertIn(f"pip install -e '.' -i {ALIYUN_MIRROR}", result.stdout)
        self.assertNotIn("SUCCESS: Main package installed", result.stdout)
        self.assertEqual(len(calls), 4, calls)

    def test_non_termux_without_venv_guards_python_path_upgrade(self) -> None:
        result, calls = self._run_install_packages(use_venv=False, upgrade_rc=1, base_rc=0)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(UPGRADE_WARN, result.stdout)
        self.assertEqual(calls[1], UPGRADE_CMD)
        self.assertEqual(calls[2], f"PY -m pip install -e . -i {ALIYUN_MIRROR}")

    def test_termux_upgrade_failure_continues_to_extras_and_base_installs(self) -> None:
        for extras_rc, expected_last in (
            (0, "PY -m pip install -e .[termux] -c constraints-termux.txt"),
            (1, "PY -m pip install -e . -c constraints-termux.txt"),
        ):
            with self.subTest(extras_rc=extras_rc):
                result, calls = self._run_install_packages(
                    distro="termux", upgrade_rc=1, extras_rc=extras_rc, base_rc=0
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(UPGRADE_WARN, result.stdout)
                self.assertEqual(calls[0], "PY -m pip install --upgrade pip setuptools wheel")
                self.assertEqual(calls[-1], expected_last)
                self.assertIn("SUCCESS: Main package installed", result.stdout)

    def test_termux_upgrade_failure_reaches_guidance_when_all_installs_fail(self) -> None:
        result, calls = self._run_install_packages(
            distro="termux", upgrade_rc=1, extras_rc=1, base_rc=1
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(UPGRADE_WARN, result.stdout)
        self.assertIn("ERROR: Package installation failed on Termux.", result.stdout)
        self.assertIn("pkg install clang rust make pkg-config libffi openssl", result.stdout)
        self.assertEqual(len(calls), 3, calls)


if __name__ == "__main__":
    unittest.main()
