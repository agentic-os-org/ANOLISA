#!/usr/bin/env python3
"""Regression tests for build-kernel.sh source fetch and SRPM version resolution.

Covers:
1. `build_srpm()` resolves `KERNEL_VERSION=latest` (the script's default when
   no version argument is given) and empty `KERNEL_VERSION` to `$(uname -r)`
   instead of literal `"latest"`, while preserving explicit versions.
2. `build_upstream()` derives the `cdn.kernel.org` major-version directory
   (`v5.x`, `v6.x`, `v7.x`, ...) from `$kernel_ver` instead of hardcoding
   `v6.x`, and rejects non-numeric major versions before calling `wget`.
3. `build_upstream()` removes partial tarballs on `wget` failure, re-downloads
   stale 0-byte tarballs, handles `WORK_DIR` paths containing spaces, and
   cleans up partial source directories on `tar -xf` failure.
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
class BuildKernelSourceFetchTestCase(unittest.TestCase):
    def _run_bash(self, body: str) -> subprocess.CompletedProcess[str]:
        prelude = "nproc() { echo 2; }\n"
        return subprocess.run(
            ["bash", "-c", prelude + body],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_build_srpm_resolves_default_latest_to_running_kernel(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out_dir = tmp / "rpmbuild"
            (out_dir / "SRPMS").mkdir(parents=True)
            (out_dir / "SPECS").mkdir(parents=True)
            # Pre-seed the SRPM for the running kernel so yumdownloader must be skipped.
            srpm = out_dir / "SRPMS" / "kernel-6.6.102-5.2.alnx4.x86_64.src.rpm"
            srpm.write_bytes(b"stub-srpm")
            yd_marker = tmp / "yumdownloader_called"

            res = self._run_bash(
                f"""
                set -eo pipefail
                source "{SCRIPT}"
                OUTPUT_DIR="{out_dir}"
                LOG_FILE="{tmp}/srpm.log"
                KERNEL_VERSION="latest"
                PARALLEL_JOBS="2"
                uname() {{ echo "6.6.102-5.2.alnx4.x86_64"; }}
                yumdownloader() {{ touch "{yd_marker}"; return 0; }}
                rpm() {{ return 0; }}
                rpmbuild() {{ return 0; }}
                build_srpm
                """
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("Building kernel: 6.6.102-5.2.alnx4.x86_64", res.stdout)
            self.assertNotIn("Building kernel: latest", res.stdout)
            self.assertFalse(
                yd_marker.exists(),
                "cached SRPM for running kernel should be reused without calling yumdownloader",
            )

            # Explicit SRPM version must be preserved verbatim.
            explicit_srpm = out_dir / "SRPMS" / "kernel-6.6.99-1.alnx4.x86_64.src.rpm"
            explicit_srpm.write_bytes(b"stub-srpm-explicit")
            res_explicit = self._run_bash(
                f"""
                set -eo pipefail
                source "{SCRIPT}"
                OUTPUT_DIR="{out_dir}"
                LOG_FILE="{tmp}/srpm_explicit.log"
                KERNEL_VERSION="6.6.99-1.alnx4.x86_64"
                PARALLEL_JOBS="2"
                uname() {{ echo "6.6.102-5.2.alnx4.x86_64"; }}
                yumdownloader() {{ touch "{yd_marker}"; return 0; }}
                rpm() {{ return 0; }}
                rpmbuild() {{ return 0; }}
                build_srpm
                """
            )
            self.assertEqual(res_explicit.returncode, 0, msg=res_explicit.stdout + res_explicit.stderr)
            self.assertIn("Building kernel: 6.6.99-1.alnx4.x86_64", res_explicit.stdout)
            self.assertFalse(yd_marker.exists())

    def test_build_upstream_derives_major_version_series_url(self):
        for version, expected_series in (("5.15.160", "v5.x"), ("7.0.2", "v7.x")):
            with self.subTest(version=version):
                with tempfile.TemporaryDirectory() as td:
                    tmp = Path(td)
                    url_record = tmp / "wget_url.txt"
                    work_dir = tmp / "work with spaces"
                    res = self._run_bash(
                        f"""
                        set -eo pipefail
                        source "{SCRIPT}"
                        WORK_DIR="{work_dir}"
                        LOG_FILE="{tmp}/build.log"
                        KERNEL_VERSION="{version}"
                        PARALLEL_JOBS="2"
                        CONFIG_TYPE="defconfig"
                        IMAGE_TARGET="bzImage"
                        IMAGE_PATH="arch/x86/boot/bzImage"
                        wget() {{
                            printf '%s' "$2" > "{url_record}"
                            printf 'archive-bytes' > "$WORK_DIR/linux-{version}.tar.xz"
                        }}
                        tar() {{ mkdir -p "$WORK_DIR/linux-{version}"; }}
                        command() {{
                            if [ "$1" = "-v" ] && [ "$2" = "ccache" ]; then return 1; fi
                            builtin command "$@"
                        }}
                        make() {{ return 0; }}
                        build_upstream
                        """
                    )
                    self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
                    self.assertEqual(
                        url_record.read_text(encoding="utf-8"),
                        f"https://cdn.kernel.org/pub/linux/kernel/{expected_series}/linux-{version}.tar.xz",
                    )

    def test_build_upstream_cleans_partial_tarball_and_redownloads_zero_byte_file(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            work_dir = tmp / "work"
            work_dir.mkdir()
            tarball = work_dir / "linux-6.13.4.tar.xz"

            # Part 1: Failed wget leaves a partial file -> must be deleted before exiting.
            res_fail = self._run_bash(
                f"""
                set -eo pipefail
                source "{SCRIPT}"
                WORK_DIR="{work_dir}"
                LOG_FILE="{tmp}/build.log"
                KERNEL_VERSION="6.13.4"
                PARALLEL_JOBS="2"
                CONFIG_TYPE="defconfig"
                IMAGE_TARGET="bzImage"
                IMAGE_PATH="arch/x86/boot/bzImage"
                wget() {{
                    printf 'partial-corrupt' > "{tarball}"
                    return 4
                }}
                build_upstream
                """
            )
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertFalse(
                tarball.exists(),
                "partial tarball left by failed wget must be cleaned up",
            )

            # Part 2: Pre-existing 0-byte tarball must trigger a fresh download.
            tarball.write_bytes(b"")
            wget_called = tmp / "wget_called"
            res_retry = self._run_bash(
                f"""
                set -eo pipefail
                source "{SCRIPT}"
                WORK_DIR="{work_dir}"
                LOG_FILE="{tmp}/build2.log"
                KERNEL_VERSION="6.13.4"
                PARALLEL_JOBS="2"
                CONFIG_TYPE="defconfig"
                IMAGE_TARGET="bzImage"
                IMAGE_PATH="arch/x86/boot/bzImage"
                wget() {{
                    touch "{wget_called}"
                    printf 'valid-bytes' > "{tarball}"
                }}
                tar() {{ mkdir -p "$WORK_DIR/linux-6.13.4"; }}
                command() {{
                    if [ "$1" = "-v" ] && [ "$2" = "ccache" ]; then return 1; fi
                    builtin command "$@"
                }}
                make() {{ return 0; }}
                build_upstream
                """
            )
            self.assertEqual(res_retry.returncode, 0, msg=res_retry.stdout + res_retry.stderr)
            self.assertTrue(
                wget_called.exists(),
                "zero-byte tarball must be re-downloaded instead of reused",
            )

    def test_build_upstream_cleans_partial_source_dir_on_extract_failure(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            work_dir = tmp / "work"
            work_dir.mkdir()
            tarball = work_dir / "linux-6.13.4.tar.xz"
            tarball.write_bytes(b"corrupt-archive")
            src_dir = work_dir / "linux-6.13.4"

            res = self._run_bash(
                f"""
                set -eo pipefail
                source "{SCRIPT}"
                WORK_DIR="{work_dir}"
                LOG_FILE="{tmp}/build.log"
                KERNEL_VERSION="6.13.4"
                PARALLEL_JOBS="2"
                CONFIG_TYPE="defconfig"
                IMAGE_TARGET="bzImage"
                IMAGE_PATH="arch/x86/boot/bzImage"
                tar() {{
                    mkdir -p "{src_dir}"
                    echo "partial" > "{src_dir}/broken"
                    return 2
                }}
                build_upstream
                """
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(
                src_dir.exists(),
                "half-extracted source directory must be removed when tar fails",
            )

    def test_build_upstream_rejects_invalid_kernel_version_before_download(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            wget_called = tmp / "wget_called"
            res = self._run_bash(
                f"""
                set -eo pipefail
                source "{SCRIPT}"
                WORK_DIR="{tmp}/work"
                LOG_FILE="{tmp}/build.log"
                KERNEL_VERSION="not-a-version"
                PARALLEL_JOBS="2"
                CONFIG_TYPE="defconfig"
                IMAGE_TARGET="bzImage"
                IMAGE_PATH="arch/x86/boot/bzImage"
                wget() {{ touch "{wget_called}"; return 0; }}
                build_upstream
                """
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Invalid kernel version", res.stdout + res.stderr)
            self.assertFalse(wget_called.exists())


if __name__ == "__main__":
    unittest.main()
