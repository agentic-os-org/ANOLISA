# SPDX-License-Identifier: Apache-2.0
"""Verify install-hermes requires installed dpkg status for Debian build tools."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesDebianBuildDepsTest(unittest.TestCase):
    def _run_install_deps(self, pkg_statuses: dict[str, str | None]) -> list[str]:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_deps() {")
        func_body = source[start : source.index("\n}", start) + 2]

        driver = "\n".join(
            [
                "#!/bin/bash",
                "set -e",
                "VENV_DEPS_OK=false",
                "INSTALL_MINIMAL=true",
                "USE_VENV=true",
                'DISTRO="ubuntu"',
                'UV_CMD="uv"',
                'INSTALL_DIR="$PWD"',
                "log_info() { :; }",
                "log_warn() { :; }",
                "log_success() { :; }",
                "log_error() { :; }",
                "prompt_yes_no() { return 0; }",
                func_body,
                "install_deps",
            ]
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            log_file = root / "calls.log"

            # Stub dpkg -s to always exit 0 (simulating residual config-files records)
            dpkg_stub = bin_dir / "dpkg"
            dpkg_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            dpkg_stub.chmod(stat.S_IRWXU)

            # Stub dpkg-query to return the configured status for each package
            cases = []
            for pkg, status in pkg_statuses.items():
                if status is None:
                    cases.append(f'  "{pkg}") exit 1 ;;')
                else:
                    cases.append(f'  "{pkg}") printf "%s\\n" "{status}"; exit 0 ;;')
            dpkg_query_stub = bin_dir / "dpkg-query"
            dpkg_query_stub.write_text(
                "#!/bin/sh\n"
                'pkg=""\n'
                'for arg in "$@"; do pkg="$arg"; done\n'
                'case "$pkg" in\n'
                + "\n".join(cases)
                + "\n  *) exit 1 ;;\nesac\n",
                encoding="utf-8",
            )
            dpkg_query_stub.chmod(stat.S_IRWXU)

            sudo_stub = bin_dir / "sudo"
            sudo_stub.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "-n" ] && [ "$2" = "true" ]; then exit 0; fi\n'
                f'printf "%s\\n" "$*" >> "{log_file}"\n'
                "exit 0\n",
                encoding="utf-8",
            )
            sudo_stub.chmod(stat.S_IRWXU)

            uv_stub = bin_dir / "uv"
            uv_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            uv_stub.chmod(stat.S_IRWXU)

            env = {
                "HOME": directory,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            }
            result = subprocess.run(
                ["/bin/bash", "-c", driver],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            if not log_file.exists():
                return []
            return log_file.read_text(encoding="utf-8").splitlines()

    def test_residual_config_files_package_triggers_build_tools_install(self) -> None:
        calls = self._run_install_deps(
            {
                "gcc": "install ok installed",
                "python3-dev": "install ok installed",
                "libffi-dev": "deinstall ok config-files",
            }
        )
        self.assertTrue(
            any("apt-get install" in line and "libffi-dev" in line for line in calls),
            f"Expected apt-get install call, got: {calls}",
        )

    def test_missing_package_triggers_build_tools_install(self) -> None:
        calls = self._run_install_deps(
            {
                "gcc": "install ok installed",
                "python3-dev": None,
                "libffi-dev": "install ok installed",
            }
        )
        self.assertTrue(
            any("apt-get install" in line and "build-essential" in line for line in calls),
            f"Expected apt-get install call, got: {calls}",
        )

    def test_all_installed_packages_skip_build_tools_install(self) -> None:
        calls = self._run_install_deps(
            {
                "gcc": "install ok installed",
                "python3-dev": "install ok installed",
                "libffi-dev": "install ok installed",
            }
        )
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
