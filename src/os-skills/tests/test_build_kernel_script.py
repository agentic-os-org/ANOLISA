#!/usr/bin/env python3
"""Regression tests for devops/kernel-dev/scripts/build-kernel.sh.

Covers:
1. `get_latest_kernel()` emits only the bare version string on stdout (both
   online and offline fallback) and writes ANSI status logs to stderr so
   `kernel_ver=$(get_latest_kernel)` never corrupts paths or wget URLs.
2. `build_upstream()` with `KERNEL_VERSION=latest` downloads a clean URL and
   propagates `make` failures through the backgrounded `| tee` pipeline.
3. `install_kernel` resolves `latest` or an explicit version argument rather
   than looking up `linux-upstream` or `linux-latest`.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "build-kernel.sh"
)


@unittest.skipUnless(os.name == "posix", "POSIX bash is required")
class BuildKernelScriptTestCase(unittest.TestCase):
    def _run_bash(self, body: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", body],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_get_latest_kernel_stdout_is_clean_version_online_and_offline(self):
        online = self._run_bash(
            f"""
            set -eo pipefail
            source "{SCRIPT}"
            curl() {{ echo '<a href="linux-6.13.4.tar.xz">6.13.4</a>'; }}
            get_latest_kernel
            """
        )
        self.assertEqual(online.returncode, 0, msg=online.stderr)
        self.assertEqual(online.stdout, "6.13.4\n")
        self.assertNotIn("\x1b", online.stdout)
        self.assertIn("Latest stable kernel: 6.13.4", online.stderr)

        offline = self._run_bash(
            f"""
            set -eo pipefail
            source "{SCRIPT}"
            curl() {{ return 1; }}
            get_latest_kernel
            """
        )
        self.assertEqual(offline.returncode, 0, msg=offline.stderr)
        self.assertEqual(offline.stdout, "6.12.9\n")
        self.assertNotIn("\x1b", offline.stdout)
        self.assertIn("using fallback: 6.12.9", offline.stderr)

    def test_latest_kernel_ignores_a_partial_transfer(self):
        result = self._run_bash(
            f"""
            source "{SCRIPT}"
            curl() {{ echo linux-5.10.1.tar.xz; return 18; }}
            get_latest_kernel
            """
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "6.12.9\n")
        self.assertIn("using fallback", result.stderr)

    def test_latest_kernel_drains_long_release_lists(self):
        result = self._run_bash(
            f"""
            source "{SCRIPT}"
            curl() {{ echo linux-6.14.3.tar.xz; printf 'linux-6.12.%s.tar.xz\\n' {{1..5000}}; }}
            get_latest_kernel
            """
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "6.14.3\n")

    def test_cli_rejects_unknown_config_type_before_starting_build(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            marker = tmp / "invoked.log"
            res = self._run_bash(
                f"""
                set -eo pipefail
                source "{SCRIPT}" upstream 6.13.4 2 bogusconfig
                install_deps() {{ echo install-deps >> "{marker}"; }}
                build_upstream() {{ echo build-upstream >> "{marker}"; }}
                install_kernel() {{ echo install-kernel >> "{marker}"; }}
                main
                """
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Unknown config type: bogusconfig", res.stderr)
            self.assertFalse(marker.exists())

    def test_build_upstream_rejects_unknown_config_before_download_or_make(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            marker = tmp / "invoked.log"
            res = self._run_bash(
                f"""
                set -eo pipefail
                source "{SCRIPT}"
                WORK_DIR="{tmp}/work"
                LOG_FILE="{tmp}/build.log"
                CONFIG_TYPE="bogusconfig"
                get_latest_kernel() {{ echo latest-called >> "{marker}"; }}
                wget() {{ echo wget-called >> "{marker}"; }}
                make() {{ echo make-called >> "{marker}"; }}
                build_upstream
                """
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Unknown config type: bogusconfig", res.stderr)
            self.assertFalse(marker.exists())
            self.assertFalse((tmp / "work").exists())

    def test_validate_config_type_accepts_all_documented_values(self):
        for config_type in ("defconfig", "tinyconfig", "menuconfig", "current"):
            with self.subTest(config_type=config_type):
                res = self._run_bash(
                    f'source "{SCRIPT}"; validate_config_type "{config_type}"'
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_build_upstream_uses_clean_url_and_propagates_make_failure(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            url_record = tmp / "wget_url.txt"
            log_file = tmp / "build.log"
            res = self._run_bash(
                f"""
                set -eo pipefail
                source "{SCRIPT}"
                WORK_DIR="{tmp}/work"
                LOG_FILE="{log_file}"
                KERNEL_VERSION="latest"
                PARALLEL_JOBS="2"
                CONFIG_TYPE="defconfig"
                IMAGE_TARGET="bzImage"
                IMAGE_PATH="arch/x86/boot/bzImage"
                curl() {{ echo "linux-6.13.4.tar.xz"; }}
                wget() {{
                    printf '%s' "$2" > "{url_record}"
                    printf 'archive' > linux-6.13.4.tar.xz
                }}
                tar() {{ mkdir -p linux-6.13.4; touch linux-6.13.4/Makefile; }}
                command() {{
                    if [ "$1" = "-v" ] && [ "$2" = "ccache" ]; then return 1; fi
                    builtin command "$@"
                }}
                make() {{
                    if [ "$1" = "defconfig" ]; then return 0; fi
                    echo "simulated compile error"
                    return 2
                }}
                build_upstream
                """
            )
            self.assertNotEqual(
                res.returncode,
                0,
                msg="build_upstream must fail when make fails inside the | tee pipeline",
            )
            self.assertIn("simulated compile error", res.stdout)
            self.assertEqual(
                url_record.read_text(encoding="utf-8"),
                "https://cdn.kernel.org/pub/linux/kernel/v6.x/linux-6.13.4.tar.xz",
            )

    def test_install_kernel_resolves_latest_and_explicit_version(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "work" / "linux-6.13.4").mkdir(parents=True)
            (tmp / "work" / "linux-6.14.1").mkdir(parents=True)
            pwd_log = tmp / "install_dirs.txt"

            res = self._run_bash(
                f"""
                set -eo pipefail
                source "{SCRIPT}"
                WORK_DIR="{tmp}/work"
                LOG_FILE="{tmp}/install.log"
                SUDO_CMD=""
                KERNEL_VERSION="upstream"
                curl() {{ echo "linux-6.13.4.tar.xz"; }}
                make() {{
                    if [ "$1" = "modules_install" ]; then pwd >> "{pwd_log}"; fi
                    return 0
                }}
                grub2-mkconfig() {{ return 0; }}
                install_kernel "upstream" "latest"
                install_kernel "upstream" "6.14.1"
                """
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            recorded = pwd_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                recorded,
                [f"{tmp}/work/linux-6.13.4", f"{tmp}/work/linux-6.14.1"],
            )

    def test_install_kernel_rejects_unknown_method_and_missing_upstream_dir(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            marker = tmp / "invoked.log"
            common = (
                f'set -eo pipefail; nproc() {{ echo 2; }}; source "{SCRIPT}"; WORK_DIR="{tmp}/work"; '
                f'LOG_FILE="{tmp}/install.log"; SUDO_CMD=""; '
                f'rpm() {{ echo "rpm $*" >> "{marker}"; }}; '
                f'make() {{ echo "make $*" >> "{marker}"; }}; '
                f'grub2-mkconfig() {{ echo "grub2 $*" >> "{marker}"; }}; '
            )
            bad = self._run_bash(common + 'install_kernel "invalid"')
            bad_out = bad.stdout + bad.stderr
            self.assertEqual(bad.returncode, 1, msg=bad_out)
            self.assertIn("Unknown install method: invalid", bad_out)
            self.assertIn("Usage:", bad.stdout)
            self.assertFalse(marker.exists())

            missing = self._run_bash(common + 'install_kernel "upstream" "6.14.9"')
            missing_out = missing.stdout + missing.stderr
            self.assertEqual(missing.returncode, 1, msg=missing_out)
            self.assertIn(f"Kernel source directory not found: {tmp / 'work' / 'linux-6.14.9'}", missing_out)
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
